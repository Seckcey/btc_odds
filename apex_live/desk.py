"""One order writer, up to four independently controlled BTC15 recipes."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
import json
import threading
import time

import httpx

from kalshi_btc_lab.time_utils import parse_utc, utc_iso, utc_now
from kalshi_btc_lab.value.recipes import Bought

from .exchange import Exchange, Expired, MARKET, Review, amount, check, within
from .ledger import Ledger, REMOVED, SLOTS, entered, exposure, finish, mark, split
from .picks import cannot
from .orders import intent, exit_plan
from .recipes import (
    FAVORITES, LATE, NOTES, POOR, QUIET, RECIPES, SELLS, VALUE, candidate, cheap_leader, dollars, five_minute, moment,
    most_it_can_cost, same_target, share_cost, shortfall,
)


class FeedUnavailable(Exception):
    """No readable price. Never change an operator setting on a feed interruption."""


def fresh(q, now):
    if not q or q.get("gap"):
        return False
    ts = parse_utc(q["stamp"])
    start, end = parse_utc(q["open"]), parse_utc(q["close"])
    return (
        MARKET.fullmatch(q["ticker"])
        and ts
        and start
        and end
        and start <= ts <= now < end
        and end - start == timedelta(minutes=15)
        and (now - ts).total_seconds() <= 1.5
        and -0.25 <= now.timestamp() - q["exchange_ms"] / 1000 <= 1.5
        and amount(q["fee"]) == 1
    )


class Desk(Ledger):
    def __init__(self, home, feed, client=None, clock=utc_now):
        self.lock = threading.RLock()
        self.writer = threading.Lock()
        self.home, self.feed, self.clock = home, feed, clock
        self.client = client
        if not client and (home / "connection.json").exists():
            record = json.loads((home / "connection.json").read_text())
            self.client = Exchange(record["id"], record["pem"].encode())
        self.load()
        # The last answer of Kalshi and its time. `unread` says that the last try in the background failed.
        self.balance = self.balance_at = None
        self.reading = self.unread = False
        self.retry = 0
        self.heartbeat = None
        self.cursor = 0
        self.due = dict.fromkeys(SLOTS, 0)
        # Most recipes decide at a fixed moment. The slot must have been running, with its cash known, by then.
        self.ready = dict.fromkeys(SLOTS, clock())

    def worker_ok(self):
        return not hasattr(self, "worker") or (
            self.worker.is_alive() and (self.heartbeat is None or time.monotonic() - self.heartbeat < 45)
        )

    def read_quote(self):
        try:
            return json.loads(self.feed.read_bytes())
        except (OSError, ValueError):
            raise FeedUnavailable("Waiting for a fresh price.") from None

    def know(self, balance):
        self.balance, self.balance_at, self.unread = str(balance), utc_iso(self.clock()), False

    def freshen(self):
        """The open page asks for a new balance when it is unknown or a minute old. This never waits for Kalshi."""
        with self.lock:
            age = (self.clock() - parse_utc(self.balance_at)).total_seconds() if self.balance is not None else None
            if (self.reading or not self.client or self.unsettled() or time.monotonic() < self.retry
                    or age is not None and 0 <= age < 60):
                return
            self.reading = True
            try:
                threading.Thread(target=self.read_balance, args=(self.client, self.version), name="balance", daemon=True).start()
            except RuntimeError:
                self.reading = False

    def read_balance(self, client, version):
        """In the background, without the lock while Kalshi answers. An answer from before any change of the slots is dropped."""
        try:
            balance = client.balance()
        except Exception:
            balance = None
        with self.lock:
            self.reading = False
            if balance is None:
                self.unread, self.retry = True, time.monotonic() + 15
            elif version == self.version and client is self.client:
                self.know(balance)

    def connect(self, key_id, pem):
        api = Exchange(key_id, pem)
        balance = api.balance()
        with self.lock:
            check(
                not any(s["owner_key"] or s["funded"] or s["pending"] for s in self.slots.values()),
                "This desk is linked to its original account.",
            )
            tmp = self.home / "connection.tmp"
            tmp.write_text(json.dumps(dict(id=key_id, pem=pem.decode())))
            tmp.chmod(0o600)
            tmp.replace(self.home / "connection.json")
            self.client = api
            self.know(balance)
            self.version += 1

    def control(
        self,
        action,
        *,
        slot=1,
        reference=None,
        receipt=None,
        recipe=None,
        quantity=None,
        budget=None,
        revision=None,
        cap=None,
    ):
        check(slot in SLOTS)
        if action == "recheck":
            check(reference, "Refresh and select a pending order.")
            with self.writer:
                return self.reconcile(slot, reference, receipt)
        if action == "sync_close":
            with self.writer:
                return self.manual(slot, reference)
        if action == "keep_stopped":
            with self.writer:
                return self.keep_stopped(slot, revision)
        if action == "zero":
            with self.writer:
                return self.zero(slot, revision)
        with self.lock:
            state = self.slots[slot]
            if action in ("stop", "stop_all"):
                items = SLOTS if action == "stop_all" else (slot,)
                self.commit(
                    [
                        ({**self.slots[i], "running": False, "exits_only": False}, {"action": "Stopped"})
                        for i in items
                    ]
                )
                for i in items:
                    self.statuses[i] = "Stopped. Check Kalshi for any position you still own."
                return
            if action == "cap":
                check(revision is None or revision == self.cap_rev, "The limit changed. Review it first.")
                check(
                    cap is None or (cap.is_finite() and 0 < cap <= 999999999),
                    "Choose a positive limit or leave it blank.",
                )
                self.commit([], new_cap=True, cap=str(cap) if cap else None)
                return
            if revision is not None:
                check(state["rev"] == revision, "This slot changed. Check the latest details and try again.")
            client, version = self.client, self.version
            check(client is not None, "Connect a trading key first.")
            pos = state["position"]
            if action == "pause_buys":
                check(state["running"] and (pos or state["pending"]))
                self.save({**state, "exits_only": True}, {"action": "Paused buys"})
                self.statuses[slot] = "Managing this trade only. No new purchases."
                return
            if action == "resume_sales":
                check(self.worker_ok(), "Order worker unavailable. Check Kalshi.")
                check(
                    not state["running"] and not state["pending"] and pos and pos["ticker"] == reference,
                    "Refresh and check the open trade before resuming sales.",
                )
                check(self.clock() < parse_utc(pos["close"]), "Waiting for settlement.")
                check(state["recipe"] in RECIPES, REMOVED)
                self.save(
                    {**state, "running": True, "exits_only": True},
                    {"action": "Resumed exits only", "ticker": reference},
                )
                self.statuses[slot] = "Managing this trade only."
                self.due[slot] = 0
                return
            if action != "refresh":
                check(
                    not state["running"] and not state["pending"] and not pos,
                    "Finish the current trade before changing this slot.",
                )
                if action == "release":
                    check(state["funded"])
                    self.save(
                        {
                            **state,
                            "funded": False,
                            "cash": "0",
                            "budget": "0",
                            "basis": str(-D(state["net"])),
                        },
                        {"action": "Released allocation", "amount": state["cash"]},
                    )
                    self.statuses[slot] = "Allocation released. No funds moved."
                    return
                check(action == "start")
                check(self.worker_ok(), "Order worker unavailable. Check Kalshi.")
                key = recipe or state["recipe"]
                check(key in RECIPES, "Choose a recipe.")
                size = state["quantity"] if quantity is None else quantity
                check(type(size) is int and 1 <= size <= 100, "Choose 1 to 100 contracts.")
                first = not state["funded"]
                if first:
                    check(budget is not None or revision is None, "Enter the new budget.")
                    cash = amount("100" if budget is None else budget)
                    check(0 < cash <= 999999999 and cash == cash.quantize(D(".01")), "Check the slot budget.")
                else:
                    check(budget is None, "Release the old allocation before assigning new cash.")
                    cash = amount(state["cash"], signed=True)
                    check(cash > 0, "No cash left. Release the allocation before starting again.")
                short = shortfall(key, size, cash)
                if short and not short["quantity"]:
                    raise Review(cannot(short))
                if short:
                    least, has = dollars(short["need"], up=True), dollars(cash)
                    raise Review(
                        f"Not enough cash to buy. {size} contract{'s' if size > 1 else ''} cost{'s' if size == 1 else ''} "
                        f"{least} or more. This slot has {has}. "
                        + (f"Choose {short['fits']} contract{'s' if short['fits'] > 1 else ''} or fewer, or give it more cash."
                           if short["fits"] else "That is too little cash for this recipe.")
                    )
        available = client.balance()
        with self.lock:
            check(
                version == self.version and client is self.client, "Account changed. Review the latest state."
            )
            self.know(available)
            if action == "refresh":
                return
            check(fresh(self.read_quote(), self.clock()), "Waiting for a fresh price. Try again shortly.")
            left = available - self.assigned(slot)
            if left < cash:
                if self.unsettled():
                    raise Review("Not enough cash at Kalshi right now. An order or a result is still being confirmed. Try again after that.")
                if not first:
                    raise Review(f"The slots hold {dollars(cash - left, up=True)} more than your Kalshi account. "
                                 "Add money at Kalshi, or free up a slot’s cash.")
                raise Review(f"Only {dollars(left)} is left to give. Choose a smaller budget, or free up another slot’s cash."
                             if left >= D(".01") else "Nothing is left to give. Free up another slot’s cash, or add money at Kalshi.")
            next_state = dict(
                state,
                running=True,
                exits_only=False,
                funded=True,
                owner_key=client.key_id,
                recipe=key,
                quantity=size,
                cash=str(cash),
                since=utc_iso(self.clock()),
            )
            if first:
                next_state.update(budget=str(cash), basis=str(cash - D(state["net"])))
            if first or key != state["recipe"]:
                next_state["mark"] = mark(next_state, cash, self.clock())
            self.save(
                next_state, {"action": "Started" if first else "Resumed", "amount": str(cash), "qty": size}
            )
            self.statuses[slot] = "Watching for a qualifying price."
            self.due[slot] = 0

    def manual(self, slot, ticker):
        with self.lock:
            positions = self.positions(ticker)
            check(
                slot in positions
                and not self.busy(ticker)
                and all(not self.slots[i]["running"] for i in positions),
                "Stop all slots holding this round before verifying a full outside sale.",
            )
            pos, rows, version = self.aggregate(ticker), self.recorded(ticker), self.version
        fill = self.client.verified_manual_exit(pos, rows)
        check(amount(fill["qty"]) == amount(pos["qty"]))
        fees, gross = split(amount(fill["fees"]), positions), split(amount(fill["gross"]), positions)
        with self.lock:
            check(self.version == version, "Account changed. Check the sale again.")
            changes = []
            for i, p in positions.items():
                state = self.slots[i]
                proceeds = gross[i] - fees[i]
                updated = dict(
                    state,
                    cash=str(amount(state["cash"], signed=True) + proceeds),
                    fees=str(amount(state["fees"]) + fees[i]),
                    position=dict(p, proceeds=str(amount(p["proceeds"], signed=True) + proceeds)),
                )
                changes.append(
                    (
                        updated,
                        dict(
                            action="Verified outside sale",
                            side=p["side"],
                            qty=p["qty"],
                            orders=fill.get("orders", []) if i == next(iter(positions)) else [],
                            ticker=ticker,
                            net=finish(updated),
                            gross=str(gross[i]),
                            fees=str(fees[i]),
                            order_ids=fill["order_ids"],
                        ),
                    )
                )
            self.commit(changes)
            self.balance = None
            for i in positions:
                self.statuses[i] = "Sale verified. Trading is still stopped."

    def reconcile(self, slot=1, reference=None, receipt=None):
        with self.lock:
            state = self.slots[slot]
            pending = deepcopy(state["pending"])
            if reference is not None:
                check(
                    pending and pending["payload"]["client_order_id"] == reference,
                    "That order is no longer pending.",
                )
            if not pending:
                return
            if receipt:
                check(not pending.get("order_id"))
                pending["order_id"] = receipt.strip()
            ticker = pending["payload"]["ticker"]
            closed_exit = (
                state["position"]
                and pending["reason"] != "buy"
                and not pending.get("order_id")
                and self.clock() >= parse_utc(pending["close"])
            )
            closed_buy = (
                pending["reason"] == "buy"
                and not pending.get("order_id")
                and self.clock() >= parse_utc(pending["close"])
            )
            if closed_exit or closed_buy:
                aggregate = self.aggregate(ticker) if self.positions(ticker) else None
                rows = self.recorded(ticker)
        fill = self.client.resolve(pending)
        missing_buy = (
            fill is None and closed_buy and self.client.verified_unsent_buy(aggregate, pending, rows)
        )
        payout = None
        if fill is None and closed_exit:
            payout = self.client.verified_unsent_exit(aggregate, pending, rows)
        with self.lock:
            if self.slots[slot] is not state:
                return
            if missing_buy:
                self.save(
                    dict(state, pending=None, running=False, exits_only=False),
                    dict(
                        action="Verified no purchase after settlement. Stopped.",
                        ticker=ticker,
                        client_order_id=pending["payload"]["client_order_id"],
                    ),
                )
                self.statuses[slot] = "No purchase confirmed after settlement. Trading stopped."
            elif payout is not None:
                self.settle(ticker, payout, missing=pending)
            elif fill and fill.get("waiting"):
                if not state["pending"].get("order_id"):
                    self.save(
                        dict(state, pending=dict(pending, order_id=fill["order_id"])),
                        dict(action="Matched receipt", ticker=ticker, order_id=fill["order_id"]),
                    )
                self.statuses[slot] = "Waiting for complete fills."
            elif fill is None:
                self.statuses[slot] = "Awaiting confirmation. This order will not be sent again."
            else:
                self.apply_fill(state, fill)
                self.due[slot] = 0

    def apply_fill(self, state, fill):
        pending = state["pending"]
        n, gross, fees = (amount(fill[k]) for k in ("qty", "gross", "fees"))
        ticker = pending["payload"]["ticker"]
        check(n <= amount(pending["payload"]["count"]) and (n or not (fees or gross)))
        changed = dict(state, pending=None, fees=str(amount(state["fees"]) + fees))
        event = dict(action="No contracts filled", ticker=ticker, side=pending["outcome"], **fill)
        if n:
            if pending["reason"] == "buy":
                debit = gross + fees
                pos = state["position"]
                # The authenticated fill is authoritative even if its final fees
                # exceeded the reservation. Carry the shortfall in this slot alone.
                changed["cash"] = str(amount(state["cash"], signed=True) - debit)
                if "share" in pending:
                    # This recipe may buy more later, and what it bought so far decides how much.
                    now = state["round"]
                    check(now["ticker"] == ticker and now["minute"] == pending["minute"] and bool(now["buys"]) == bool(pos))
                    buy = dict(minute=pending["minute"], side=pending["outcome"], share=pending["share"])
                    changed["round"] = dict(now, buys=[*now["buys"], buy])
                else:
                    check(not pos)
                if pos:
                    check((pos["ticker"], pos["side"], pos["close"]) == (ticker, pending["outcome"], pending["close"]))
                    changed["position"] = dict(
                        pos, qty=str(amount(pos["qty"]) + n), cost=str(amount(pos["cost"]) + debit)
                    )
                else:
                    changed["position"] = dict(
                        ticker=ticker,
                        side=pending["outcome"],
                        qty=str(n),
                        cost=str(debit),
                        proceeds="0",
                        at=pending["at"],
                        close=pending["close"],
                    )
                event["action"] = "Bought"
            else:
                pos = state["position"]
                check(pos and pos["ticker"] == ticker and n <= amount(pos["qty"]))
                left = amount(pos["qty"]) - n
                changed["cash"] = str(amount(state["cash"], signed=True) + gross - fees)
                changed["position"] = dict(
                    pos,
                    qty=str(left),
                    exit_trigger=pending["reason"],
                    proceeds=str(amount(pos["proceeds"], signed=True) + gross - fees),
                )
                event["action"] = "Sold"
                if left == 0:
                    event["net"] = finish(changed)
        if changed["exits_only"] and not changed["position"]:
            changed.update(exits_only=False, running=False)
        self.save(changed, event)
        self.ready[state["slot"]] = self.clock()
        self.statuses[state["slot"]] = event["action"] + "."
        self.balance = None

    def settle(self, ticker, payout, missing=None):
        positions = self.positions(ticker)
        check(payout == 0 or payout == amount(self.aggregate(ticker)["qty"]))
        changes = []
        for i, pos in positions.items():
            state = self.slots[i]
            credit = amount(pos["qty"]) if payout else D(0)
            changed = dict(
                state,
                cash=str(amount(state["cash"], signed=True) + credit),
                position=dict(pos, proceeds=str(amount(pos["proceeds"], signed=True) + credit)),
            )
            event = dict(
                action="Kalshi settled the round",
                ticker=ticker,
                side=pos["side"],
                qty=pos["qty"],
                gross=str(credit),
                net=finish(changed),
            )
            if missing and state["pending"]:
                check(state["pending"] == missing)
                changed.update(pending=None, running=False, exits_only=False)
                event.update(
                    action="Verified settlement without a sale. Stopped.",
                    client_order_id=missing["payload"]["client_order_id"],
                    quantity=pos["qty"],
                )
            changes.append((changed, event))
        self.commit(changes)
        self.balance = None
        for i in positions:
            self.statuses[i] = "Settlement verified."
            self.ready[i] = self.clock()
            if self.slots[i]["recipe"] not in RECIPES:
                self.statuses[i] = REMOVED

    def notice(self, state, message):
        with self.lock:
            if self.slots[state["slot"]] is state:
                self.statuses[state["slot"]] = message

    def keep_stopped(self, slot, revision):
        """The owner's answer to a slot that stopped by itself. The caller holds the writer, because a change in the middle
        of a step would make the worker drop another slot's order. From an old page it must not stop a slot that runs again."""
        with self.lock:
            state = self.slots[slot]
            check((revision is None or state["rev"] == revision) and not state["running"] and self.halted[slot],
                  "This slot changed. Check the latest details and try again.")
            self.save(state, {"action": "Stopped"})
            self.statuses[slot] = "Stopped. Check Kalshi for any position you still own."

    def zero(self, slot, revision):
        """Count this slot's results from now on. Only the page changes. The caller holds the writer, as for `keep_stopped`."""
        with self.lock:
            state = self.slots[slot]
            check(revision is None or state["rev"] == revision, "This slot changed. Check the latest details and try again.")
            check(not state["position"] and not state["pending"], "Wait until this trade is finished. Then set the results to zero.")
            self.save(dict(state, mark=mark(state, state["cash"], self.clock())), {"action": "Results set to zero"})

    def missed(self, state, reason, now):
        """The price fits, but something else keeps the slot from buying. The status changes again within a moment."""
        with self.lock:
            if self.slots[state["slot"]] is state:
                self.statuses[state["slot"]] = reason
                self.skipped[state["slot"]] = dict(at=utc_iso(now), reason=reason)

    def told(self, state, reason, now):
        """Why a recipe with a fixed moment does not buy now."""
        if reason == POOR:
            self.missed(state, reason, now)
        self.statuses[state["slot"]] = reason

    def timed(self, q, state, now, ranges=None):
        """What a recipe with a fixed moment buys now, or None and the reason."""
        recipe, cash = RECIPES[state["recipe"]], amount(state["cash"], signed=True)
        since = max(parse_utc(state["since"]), self.ready[state["slot"]])
        if recipe.key in FAVORITES:
            return five_minute(q, recipe, now, since, cash, state["quantity"], ranges)
        done = entered(state, q["ticker"])
        bought = [Bought(b["minute"], b["side"], D(b["share"])) for b in done["buys"]]
        return cheap_leader(q, recipe, now, since, cash, cash + exposure(state["position"]), state["quantity"],
                            done["minute"], bought, ranges)

    def _attempt(self, slot):
        with self.lock:
            state, version = self.slots[slot], self.version
            pos, now = state["position"], self.clock()
            if state["pending"]:
                self.due[slot] = time.monotonic() + 2
                pending = True
            else:
                pending = False
            if not pending and pos and now >= parse_utc(pos["close"]):
                if self.busy(pos["ticker"]):
                    return False
                aggregate = self.aggregate(pos["ticker"])
            else:
                aggregate = None
        if pending:
            self.reconcile(slot)
            return True
        if aggregate:
            payout = self.client.settlement(aggregate)
            with self.lock:
                if self.version == version:
                    if payout is None:
                        for i in self.positions(pos["ticker"]):
                            self.due[i] = time.monotonic() + 5
                            self.statuses[i] = "Waiting for settlement."
                    else:
                        self.settle(pos["ticker"], payout)
            return True
        if not state["running"] or (state["exits_only"] and not pos):
            return False
        # The clock comes after the prices, so nothing they say can look as if it came from the future.
        q, now = self.read_quote(), self.clock()
        if not fresh(q, now) or parse_utc(q["stamp"]) < parse_utc(state["since"]):
            self.notice(state, "Waiting for a fresh price.")
            return False
        ticker = q["ticker"]
        recipe = RECIPES[state["recipe"]]
        quantity = D(state["quantity"])
        fixed = recipe.key not in QUIET
        cost = share_cost if fixed else most_it_can_cost
        late = LATE if recipe.key in FAVORITES else NOTES["passed"]

        def left():
            """Seconds until a purchase with a fixed moment may no longer leave."""
            return (deadline - self.clock()).total_seconds()

        def leaving():
            """The same for the order itself. The offers that set its price must still be fresh, and the feed still sound."""
            try:
                newest = self.read_quote()
            except FeedUnavailable:
                return 0
            now = self.clock()
            sound = (fresh(latest, now) and fresh(newest, now) and newest["ticker"] == ticker
                     and newest.get(signals) == q[signals])
            return (deadline - now).total_seconds() if sound else 0

        with self.lock:
            if self.version != version:
                return False
            if self.busy(ticker):
                self.statuses[slot] = "Waiting for another order in this round."
                return False
            held = self.aggregate(ticker) if self.positions(ticker) else None
            expected = amount(held["qty"]) * (1 if held["side"] == "yes" else -1) if held else D(0)
            if pos and (pos["ticker"] != ticker or pos["close"] != q["close"]):
                return False
            # Some recipes look once a minute and can buy more than once in a round.
            begun = entered(state, ticker) if recipe.key in VALUE else None
            more = pos and begun and len(begun["buys"]) < recipe.buys and not state["exits_only"]
            buying = not pos or more
            if not buying:
                if not exit_plan(q, pos, now, recipe.key):
                    self.statuses[slot] = "Watching for an exit." if recipe.key in SELLS else "Holding to settlement."
                    return False
            else:
                if state["last_market"] == ticker and not begun:
                    self.statuses[slot] = "This round is done. Waiting for the next one."
                    return False
                if fixed:
                    signal, reason = self.timed(q, state, now)
                    if not signal:
                        self.told(state, reason, now)
                        if more:
                            self.statuses[slot] = "Holding. It can buy more in this round."
                        return False
                    side, limit, quantity, *share = signal
                    signals, deadline = moment(q, recipe.key)
                else:
                    signal = candidate(q, recipe, quantity)
                    if not signal:
                        self.statuses[slot] = "Watching for an entry."
                        return False
                    side, limit = signal
                rows = self.recorded(ticker)
                if (held and held["side"] != side) or any(r["side"] != side for r in rows):
                    self.missed(state, "Opposite signal. This round already traded the other side.", now)
                    return False
                needed = cost(limit, quantity)
                if needed > amount(state["cash"], signed=True):
                    self.missed(state, "Not enough slot cash for this size.", now)
                    return False
                if self.cap and self.spent(ticker) + needed > D(self.cap):
                    self.missed(state, "Combined round limit reached.", now)
                    return False
                allocated = sum(max(D(0), amount(s["cash"], signed=True)) for s in self.slots.values())
        timed = fixed and buying
        try:
            # Once the purchase can no longer leave, stop asking. Another slot may need to sell.
            with within(left if timed else None):
                if buying:
                    self.due[slot] = time.monotonic() + 1
                    if self.client.balance() < allocated:
                        self.missed(state, "Combined slot cash exceeds available funds. Check balance.", now)
                        return False
                    market = self.client.market(ticker)
                    check(
                        parse_utc(market["close_time"]) == parse_utc(q["close"])
                        and parse_utc(market["open_time"]) == parse_utc(q["open"])
                    )
                    if fixed and not same_target(q[signals], market):
                        self.notice(state, "Kalshi shows another price to beat. Not buying now.")
                        return False
                if buying and rows and not held:
                    # A previous slot finished before this entry. Verify the entire flat round.
                    check(not self.client._remaining_fills(dict(qty="0", ticker=ticker, side=side), rows))
                else:
                    self.client.check_position(ticker, expected)
        except (Expired, httpx.TimeoutException) as exc:
            if not timed or isinstance(exc, httpx.TimeoutException) and left() > 0:
                raise
            self.notice(state, late)
            return False
        with self.lock:
            if self.version != version or self.slots[slot] is not state:
                return False
            latest, now = self.read_quote(), self.clock()
            if (
                not fresh(latest, now)
                or latest["ticker"] != ticker
                or latest["close"] != q["close"]
                or latest["open"] != q["open"]
                or parse_utc(latest["stamp"]) < parse_utc(q["stamp"])
            ):
                return False
            update = {}
            if not buying:
                req = exit_plan(latest, pos, now, recipe.key)
                if not req:
                    return False
            elif fixed:
                # Prices move while the account is checked. Size the order again on the newest offers,
                # inside the same five seconds. The signal must still be the one that was checked.
                signal, reason = self.timed(latest, state, now, market["price_ranges"])
                if not signal or latest.get(signals) != q[signals]:
                    self.told(state, reason or "Waiting for a fresh price.", now)
                    return False
                side, limit, quantity, *share = signal
                needed = cost(limit, quantity)
                if self.cap and self.spent(ticker) + needed > D(self.cap):
                    self.missed(state, "Combined round limit reached.", now)
                    return False
                req = intent(ticker, side, quantity, limit, "buy", q["close"], now)
                req["reserve"] = str(needed)
                if share:
                    # This minute counts as used from here on, whatever happens to the order.
                    minute = q[signals]["minute"]
                    req.update(minute=minute, share=str(share[0]))
                    update = dict(round=dict(ticker=ticker, recipe=recipe.key, minute=minute, buys=begun["buys"]))
            else:
                if (
                    parse_utc(latest["close"]) - now
                ).total_seconds() < recipe.entry.min_seconds_to_close or candidate(
                    latest, recipe, quantity, market["price_ranges"]
                ) != signal:
                    return False
                req = intent(ticker, side, quantity, limit, "buy", q["close"], now)
                req["reserve"] = str(needed)
            self.save(
                dict(state, pending=req, last_market=ticker, **update),
                dict(action="Sending order", ticker=ticker, request=req),
            )
            self.due[slot] = time.monotonic() + 0.25
            try:
                with within(leaving if timed else None):
                    result = self.client.submit(req["payload"])
            except (Expired, httpx.HTTPStatusError, httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if isinstance(exc, Expired) or timed and isinstance(exc, httpx.ConnectTimeout) and left() < 0.1:
                    # Saving, signing or connecting took too long. The order never left, so there is nothing to look up.
                    self.save(
                        dict(self.slots[slot], pending=None),
                        dict(action="Ran out of time. Nothing was sent.", ticker=ticker),
                    )
                    self.statuses[slot] = late
                    return False
                # Connection setup failed before any request, or the server explicitly rejected it.
                code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else "connection"
                if code in ("connection", 400, 401, 403, 404, 422, 429):
                    self.save(
                        dict(self.slots[slot], pending=None, running=False, exits_only=False),
                        dict(action="Order rejected. Stopped.", ticker=ticker, code=code),
                    )
                    self.statuses[slot] = f"Order not accepted ({code}). Slot stopped. Check Kalshi."
                    return True
                raise
            check(
                result.get("client_order_id", req["payload"]["client_order_id"])
                == req["payload"]["client_order_id"]
            )
            check(result["order_id"])
            self.save(
                dict(self.slots[slot], pending=dict(req, order_id=result["order_id"])),
                dict(action="Checking fills", ticker=ticker, order_id=result["order_id"]),
            )
            check(amount(result["remaining_count"]) == 0)
            self.statuses[slot] = "Checking fills."
            return True

    def step(self, *, scheduled=False):
        # One exchange write at a time. Prefer outstanding receipts, then sales,
        # then purchases. Rotate ties so a busy slot cannot starve the others.
        with self.writer:
            with self.lock:
                order = SLOTS[self.cursor :] + SLOTS[: self.cursor]
                work = sorted(
                    order,
                    key=lambda i: (
                        not self.slots[i]["pending"],
                        not (self.slots[i]["position"] and self.slots[i]["recipe"] in SELLS),
                    ),
                )
            for i in work:
                if scheduled and self.due[i] > time.monotonic():
                    continue
                self.cursor = i % len(SLOTS)
                try:
                    if self._attempt(i):
                        return
                except Exception as exc:
                    if not scheduled:
                        raise
                    with self.lock:
                        state = self.slots[i]
                        if isinstance(exc, FeedUnavailable):
                            self.statuses[i] = str(exc)
                            self.due[i] = time.monotonic() + 0.25
                        elif isinstance(exc, (httpx.HTTPError, OSError)):
                            self.statuses[i] = (
                                "Checking an unconfirmed order. No repeat order."
                                if state["pending"]
                                else "Connection interrupted. Waiting for Kalshi."
                            )
                            self.due[i] = time.monotonic() + 3
                        else:
                            self.statuses[i] = (
                                str(exc) if isinstance(exc, Review) else "Could not verify exchange data."
                            )
                            self.due[i] = time.monotonic() + 10
                            if state["running"]:
                                self.save(
                                    dict(state, running=False, exits_only=False),
                                    dict(action="Stopped for review", reason=self.statuses[i]),
                                )
                    return

    def tick(self):
        self.step(scheduled=True)

    def run(self):
        while True:
            time.sleep(0.15)
            self.heartbeat = time.monotonic()
            self.tick()
