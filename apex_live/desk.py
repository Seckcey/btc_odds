"""One owner, one original recipe, one finite allocation. Real fills only."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
import uuid

import httpx

from kalshi_btc_lab.economics import net_buy_cost, walk_book_to_sell, snap_price_to_grid
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.quiet import ORIGINAL
from kalshi_btc_lab.time_utils import parse_utc, utc_iso, utc_now
from kalshi_btc_lab.walk_forward import _evaluate_spec_entry, _side_entry_audit

from .exchange import Exchange, MARKET, Review, amount, check


class FeedUnavailable(Review):
    """The last saved price could not be read. Do not change the operator's mode."""


def fresh(q, now):
    if not q or q.get("gap"):
        return False
    ts = parse_utc(q["stamp"])
    start, end = parse_utc(q["open"]), parse_utc(q["close"])
    return (MARKET.fullmatch(q["ticker"]) and ts and start and end and start <= ts <= now < end
            and end - start == timedelta(minutes=15) and (now-ts).total_seconds() <= 1.5
            and -.25 <= now.timestamp() - q["exchange_ms"] / 1000 <= 1.5 and amount(q["fee"]) == 1)


def recheck_entry(quote, market):
    """Rebuild the buy from the most recent ladder and the original recipe before submitting."""
    side = quote["entry"]["side"]
    book = OrderBookState.from_rest_payload(
        quote["ticker"], {"orderbook_fp": {s + "_dollars": quote["bids"][s] for s in ("yes", "no")}},
        received_at_utc=quote["stamp"],
    )
    check(book.is_usable and not book.crossed_book and not book.invalid_levels_count)
    row = dict(quote["features"])
    check(all(type(v) in (int, float) and math.isfinite(v) for v in row.values()))
    ts = parse_utc(quote["stamp"])
    row.update(sec_elapsed=(ts - parse_utc(market["open_time"])).total_seconds(),
               sec_to_close=(parse_utc(market["close_time"]) - ts).total_seconds(),
               yes={"eligible": False}, no={"eligible": False})
    row[side] = _side_entry_audit(book, side, ORIGINAL.contracts, market["price_ranges"])
    candidate = _evaluate_spec_entry(ORIGINAL, row)
    return bool(candidate and candidate[:2] == (side, amount(quote["entry"]["limit"])))


def intent(ticker, outcome, count, limit, reason, close, now):
    """V2 always quotes YES, including the complement for a NO trade."""
    check(MARKET.fullmatch(ticker) and outcome in ("yes", "no"))
    check(0 < count <= ORIGINAL.contracts and count == count.quantize(D(".01")))
    check(0 < limit < 1 and limit == limit.quantize(D(".0001")))
    sell = reason != "buy"
    payload = {
        "ticker": ticker, "client_order_id": str(uuid.uuid4()),
        "side": "bid" if (outcome == "yes") != sell else "ask",
        "count": f"{count:.2f}", "price": f"{(limit if outcome == 'yes' else 1-limit):.4f}",
        "time_in_force": "immediate_or_cancel", "reduce_only": sell,
        "self_trade_prevention_type": "taker_at_cross", "subaccount": 0,
    }
    return {"payload": payload, "outcome": outcome, "limit": str(limit), "reason": reason,
            "close": close, "at": utc_iso(now)}


def exit_plan(q, position, now):
    bids = [(amount(p), amount(n)) for p,n in q["bids"][position["side"]]]
    check(all(0 < p < 1 and n > 0 for p,n in bids))
    check(all(a[0] > b[0] for a,b in zip(bids,bids[1:])))
    remaining = amount(position["qty"])
    sale = walk_book_to_sell(bids, remaining)
    if not sale.fillable_qty:
        return None
    proceeds, cost = amount(position["proceeds"]), amount(position["cost"])
    net = (proceeds + sale.net_cash_usd - cost) / cost
    deadline = min(parse_utc(position["at"]) + timedelta(seconds=ORIGINAL.max_hold_seconds),
                   parse_utc(position["close"]) - timedelta(seconds=ORIGINAL.close_buffer_seconds))
    if position.get("exit_trigger") in ("loss", "time"):
        reason = position["exit_trigger"]
    elif sale.fully_fillable and net >= ORIGINAL.target_roi:
        reason = "target"
    elif sale.fully_fillable and net <= ORIGINAL.loss_stop_net_roi:
        reason = "loss"
    elif now >= deadline:
        reason = "time"
    else:
        return None
    return intent(q["ticker"], position["side"], remaining, sale.worst_fill_price, reason, q["close"], now)


class Desk:
    def __init__(self, home: Path, feed: Path, client: Exchange | None = None, clock=utc_now):
        self.lock = threading.RLock()
        self.home, self.feed, self.clock = home, feed, clock
        self.db = sqlite3.connect(home / "ledger.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        row = self.db.execute("SELECT body FROM account WHERE id=1").fetchone()
        self.s = json.loads(row[0]) if row else dict(
            running=False, funded=False, cash="0", position=None, pending=None, last_market=None,
            net="0", fees="0", trades=0, wins=0, owner_key=None, since=None,
        )
        self.client = client
        self.s.setdefault("exits_only", False)
        self.status = "Stopped. No new orders."
        self.balance = None
        self.next_check = 0.0
        self.generation = 0
        if not client and (home/"connection.json").exists():
            record = json.loads((home/"connection.json").read_text())
            self.client = Exchange(record["id"], record["pem"].encode())
        if self.s["owner_key"]:
            check(self.client and self.client.key_id == self.s["owner_key"], "Use the original account key.")
        if self.s["running"]:
            self.status = "Checking the price feed."

    def _save(self, state, event):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO account VALUES(1,?)", (json.dumps(state),))
            self.db.execute("INSERT INTO history(body) VALUES(?)", (json.dumps({"time":utc_iso(self.clock()), **event}),))
        self.s = state

    def view(self):
        with self.lock:
            public = {k:v for k,v in self.s.items() if k not in ("pending","owner_key")}
            pending = self.s["pending"]
            pos = self.s["position"]
            return {**public, "pending": bool(self.s["pending"]), "connected": self.client is not None,
                    "order_ref": pending["payload"]["client_order_id"] if pending else None,
                    "receipt": pending.get("order_id") if pending else None,
                    "pending_at": pending["at"] if pending else None,
                    "pending_ticker": pending["payload"]["ticker"] if pending else None,
                    "exposure": max(D(0),amount(pos["cost"])-amount(pos["proceeds"])) if pos else D(0),
                    "status": self.status, "balance": self.balance,
                    "history":[json.loads(r[0]) for r in self.db.execute("SELECT body FROM history ORDER BY id DESC LIMIT 12")]}

    def connect(self, key_id, pem):
        with self.lock:
            check(not self.s["running"] and not self.s["pending"] and not self.s["funded"],
                  "The funded recipe is linked to its original account.")
            api = Exchange(key_id, pem)
            balance = api.balance()
            tmp = self.home/"connection.tmp"
            tmp.write_text(json.dumps(dict(id=key_id,pem=pem.decode())))
            tmp.chmod(0o600)
            tmp.replace(self.home/"connection.json")
            self.client, self.balance = api, str(balance)
            self.status = "Connected. Trading is stopped."

    def control(self, action, *, reference=None, receipt=None):
        if action == "recheck":
            check(reference, "Refresh and select a pending order.")
            return self.reconcile(reference, receipt)
        if action == "refresh":
            with self.lock:
                client, baseline = self.client, self.s
                check(client is not None, "Connect a trading key first.")
            balance = str(client.balance())
            with self.lock:
                if self.s is baseline and self.client is client:
                    self.balance = balance
            return
        with self.lock:
            if action == "stop":
                self._save({**self.s,"running":False,"exits_only":False}, {"action":"Stopped"})
                self.generation += 1
                self.status = "Stopped. Check Kalshi for any position you still own."
                return
            check(self.client is not None, "Connect a trading key first.")
            if action == "pause_buys":
                check(self.s["running"] and (self.s["position"] or self.s["pending"]))
                self._save({**self.s,"exits_only":True}, {"action":"Paused buys. Managing this trade only."})
                self.generation += 1
                self.status = "No new purchases. Managing the current trade until it finishes."
                return
            if action == "resume_sales":
                pos = self.s["position"]
                check(not self.s["running"] and not self.s["pending"] and pos and pos["ticker"] == reference,
                      "Refresh and check the open trade before resuming sales.")
                check(self.clock() < parse_utc(pos["close"]), "This round has ended. Waiting for the result.")
                self._save({**self.s, "running":True, "exits_only":True},
                           {"action":"Resumed sales only", "ticker":reference})
                self.generation += 1
                self.next_check = 0
                self.status = "Managing this trade only. No new purchases."
                return
            if action == "sync_close":
                pos = self.s["position"]
                check(not self.s["running"] and not self.s["pending"] and pos and pos["ticker"] == reference,
                      "Stop all orders first and check this is the same open trade.")
                rows = self._recorded(reference)
                fill = self.client.verified_manual_exit(pos, rows)
                check(amount(fill["qty"]) == amount(pos["qty"]))
                proceeds = amount(fill["gross"])-amount(fill["fees"])
                state = {**self.s, "cash":str(amount(self.s["cash"])+proceeds),
                         "fees":str(amount(self.s["fees"])+amount(fill["fees"])),
                         "position":{**pos, "proceeds":str(amount(pos["proceeds"])+proceeds)}}
                self.finish(state)
                self._save(state, {"action":"Verified outside sale","ticker":reference, **fill})
                self.balance = None
                self.status = "Sale verified with Kalshi. Trading is still stopped."
                return
            check(action == "start" and not self.s["running"] and not self.s["pending"],
                  "Wait for the current order check to finish.")
            check(fresh(self.read_quote(),self.clock()), "Waiting for a fresh price. Try again shortly.")
            self.balance = str(self.client.balance())
            first = not self.s["funded"]
            if first:
                check(D(self.balance) >= 100, "Add funds on Kalshi first. This recipe needs $100 available.")
            state = {**self.s,"running":True,"exits_only":False,"funded":True,"owner_key":self.client.key_id,
                     "cash":"100" if first else self.s["cash"],"since":utc_iso(self.clock())}
            self._save(state, {"action":"Started with $100" if first else "Resumed with the remaining cash"})
            self.generation += 1
            self.status = "Watching for the original Quiet Theta signal."

    def read_quote(self):
        try:
            return json.loads(self.feed.read_bytes())
        except (OSError, ValueError):
            raise FeedUnavailable("Waiting for a readable price. No orders until a fresh price arrives.") from None

    def _recorded(self, ticker):
        return [json.loads(row[0]) for row in self.db.execute(
            "SELECT body FROM history WHERE json_extract(body,'$.ticker')=? "
            "AND json_extract(body,'$.action') IN ('Bought','Sold')", (ticker,))]

    def reconcile(self, reference=None, receipt=None):
        # _save always replaces the state. An overlapping stop, receipt check or
        # settlement therefore invalidates an outstanding read without delaying Stop.
        with self.lock:
            baseline = self.s
            pending = deepcopy(baseline["pending"])
            if reference is not None:
                check(pending and pending["payload"]["client_order_id"] == reference,
                      "That order is no longer pending. Refresh to see its status.")
            if not pending:
                return
            if receipt:
                check(not pending.get("order_id"), "This order already has a receipt.")
                pending["order_id"] = receipt.strip()
            pos = baseline["position"]
            closed_exit = (pos and pending["reason"] != "buy" and not pending.get("order_id")
                           and self.clock() >= parse_utc(pos["close"]))
            if closed_exit:
                recorded = self._recorded(pos["ticker"])
        fill = self.client.resolve(pending)
        payout = None
        if fill is None and closed_exit:
            payout = self.client.verified_unsent_exit(pos, pending, recorded)
        with self.lock:
            if self.s is not baseline:
                return
            if payout is not None:
                self._apply_settlement(baseline, payout, missing=pending)
            elif fill and fill.get("waiting"):
                if not baseline["pending"].get("order_id"):
                    verified = {**pending, "order_id":fill["order_id"]}
                    self._save({**baseline, "pending":verified}, {"action":"Matched receipt",
                               "ticker":pending["payload"]["ticker"], "order_id":fill["order_id"]})
                self.status = "Receipt matched. Waiting for the complete fill record."
            else:
                self._apply_fill(baseline, fill)

    def _apply_fill(self, state, fill):
        pending = state["pending"]
        if fill is None:
            self.status = "Awaiting a confirmed order result. Check Kalshi. This order will not be sent again."
            return
        n, gross, fees = (amount(fill[k]) for k in ("qty","gross","fees"))
        ticker = pending["payload"]["ticker"]
        changed = {**state,"pending":None,"fees":str(amount(state["fees"])+fees)}
        action = "No contracts filled"
        if n:
            if pending["reason"] == "buy":
                debit = gross + fees
                check(debit <= amount(state["cash"]) and not state["position"])
                changed["cash"] = str(amount(state["cash"])-debit)
                changed["position"] = dict(ticker=ticker, side=pending["outcome"], qty=str(n), cost=str(debit),
                                           proceeds="0", at=pending["at"], close=pending["close"])
                action = "Bought"
            else:
                pos = state["position"]
                check(pos and pos["ticker"] == ticker and n <= amount(pos["qty"]))
                left = amount(pos["qty"])-n
                changed["cash"] = str(amount(state["cash"])+gross-fees)
                changed["position"] = {**pos, "qty":str(left), "exit_trigger":pending["reason"],
                                       "proceeds":str(amount(pos["proceeds"])+gross-fees)}
                action = "Sold"
                if left == 0:
                    self.finish(changed)
        if changed["exits_only"] and not changed["position"]:
            changed.update(exits_only=False, running=False)
        self._save(changed, {"action":action, "ticker":ticker,"side":pending["outcome"],**fill})
        self.status = action + "."
        self.balance = None

    @staticmethod
    def finish(state):
        pos = state["position"]
        gain = amount(pos["proceeds"])-amount(pos["cost"])
        state.update(position=None, net=str(D(state["net"])+gain), trades=state["trades"]+1,
                     wins=state["wins"]+int(gain>0))
        if state.get("exits_only"):
            state.update(exits_only=False, running=False)
        check(amount(state["cash"]) == 100 + D(state["net"]))

    def _apply_settlement(self, state, payout, *, missing=None):
        pos = state["position"]
        if payout is None:
            self.status = "Waiting for Kalshi to confirm the result."
            return
        changed = {**state, "cash":str(amount(state["cash"])+payout),
                   "position":{**pos,"proceeds":str(amount(pos["proceeds"])+payout)}}
        self.finish(changed)
        event = {"action":"Kalshi settled the round", "ticker":pos["ticker"], "gross":str(payout)}
        if missing:
            changed.update(pending=None, running=False, exits_only=False)
            event.update(action="Verified settlement without a sale. Stopped.",
                         client_order_id=missing["payload"]["client_order_id"], quantity=pos["qty"])
            self.generation += 1
        self._save(changed, event)
        self.balance = None
        self.status = "Settlement verified. Trading stopped." if missing else "Kalshi confirmed the result."

    def _notice(self, state, text):
        with self.lock:
            if self.s is state:
                self.status = text

    def step(self):
        with self.lock:
            state, generation = self.s, self.generation
            now = self.clock()
        if state["pending"]:
            self.next_check = time.monotonic()+2
            self.reconcile()
            return
        pos = state["position"]
        if pos and now >= parse_utc(pos["close"]):
            self.next_check = time.monotonic()+10
            payout = self.client.settlement(pos)
            with self.lock:
                if self.s is state:
                    self._apply_settlement(state, payout)
            return
        if not state["running"] or (state["exits_only"] and not pos):
            return
        quote = self.read_quote()
        if not fresh(quote, now) or parse_utc(quote["stamp"]) < parse_utc(state["since"]):
            self._notice(state, "Waiting for a fresh price.")
            return
        ticker = quote["ticker"]
        if pos:
            if pos["ticker"] != ticker or pos["close"] != quote["close"]:
                self._notice(state, "Waiting for the current position to finish.")
                return
            req = exit_plan(quote, pos, now)
            if not req:
                self._notice(state, "Holding. Watching for a sale price or a time limit.")
                return
            expected = amount(pos["qty"]) * (1 if pos["side"] == "yes" else -1)
        else:
            if state["last_market"] == ticker:
                self._notice(state, "This round is done. Waiting for the next one.")
                return
            candidate = quote["entry"]
            elapsed = (now - parse_utc(quote["open"])).total_seconds()
            left = (parse_utc(quote["close"])-now).total_seconds()
            if (not candidate or elapsed < ORIGINAL.min_seconds_elapsed or left < ORIGINAL.min_seconds_to_close):
                self._notice(state, "Waiting for a calm market in minutes 3–14.")
                return
            side, limit = candidate["side"], amount(candidate["limit"])
            check(side in ("yes","no") and D(str(ORIGINAL.min_ask)) <= limit < 1)
            # Reserve the worst allowed debit and a cent for rounding over fractional matches.
            needed = net_buy_cost(limit, ORIGINAL.contracts) + D(".01")
            if needed > amount(state["cash"]):
                self._notice(state, "The remaining budget cannot pay for 100 contracts at this price.")
                return
            self.next_check = time.monotonic()+1.1
            available = self.client.balance()
            if available < needed:
                self._notice(state, "There is too little cash available on Kalshi.")
                return
            market = self.client.market(ticker)
            check(parse_utc(market["close_time"]) == parse_utc(quote["close"]) and
                  parse_utc(market["open_time"]) == parse_utc(quote["open"]))
            check(snap_price_to_grid(limit,market["price_ranges"]))
            req = intent(ticker,side,ORIGINAL.contracts,limit,"buy",quote["close"],now)
            expected = D(0)

        self.client.check_position(ticker,expected)
        with self.lock:
            if self.s is not state or generation != self.generation or not self.s["running"]:
                return
            # Discard a signal that disappeared during the account checks.
            latest, now = self.read_quote(), self.clock()
            if (not fresh(latest,now) or latest["ticker"] != ticker or latest["close"] != quote["close"]
                    or latest["open"] != quote["open"] or parse_utc(latest["stamp"]) < parse_utc(quote["stamp"])):
                return
            if pos:
                updated = exit_plan(latest,pos,now)
                if not updated:
                    return
                req = updated
            elif (latest["entry"] != candidate or
                  (parse_utc(latest["close"])-now).total_seconds() < ORIGINAL.min_seconds_to_close
                  or not recheck_entry(latest,market)):
                return
            req["at"] = utc_iso(now)
            self._save({**self.s, "pending":req, "last_market":ticker},
                       {"action":"Sending order", "ticker":ticker,"request":req})
            self.next_check = time.monotonic()+.5
            try:
                result = self.client.submit(req["payload"])
            except httpx.HTTPStatusError as exc:
                # A conflict, timeout or server error can have an unknown outcome.
                if exc.response.status_code in (400,401,403,404,422):
                    self._save({**self.s,"pending":None,"running":False,"exits_only":False},
                               {"action":"Order rejected. Stopped.","ticker":ticker,"code":exc.response.status_code})
                    self.status = "Kalshi rejected the order. Check your account and key permissions."
                    return
                raise
            check(result.get("client_order_id",req["payload"]["client_order_id"]) == req["payload"]["client_order_id"])
            check(amount(result["remaining_count"]) == 0 and result["order_id"])
            self._save({**self.s,"pending":{**req,"order_id":result["order_id"]}},
                       {"action":"Checking fills", "ticker":ticker,"order_id":result["order_id"]})
            self.status = "Checking the order with Kalshi."

    def tick(self):
        with self.lock:
            generation = self.generation
        try:
            self.step()
        except Exception as exc:
            with self.lock:
                if self.generation != generation:
                    return
                if isinstance(exc, FeedUnavailable):
                    self.status = str(exc)
                    self.next_check = time.monotonic()+.25
                    return
                if isinstance(exc, (httpx.HTTPError, OSError)):
                    self.status = ("Order not yet confirmed. Checking with Kalshi. No repeat order." if self.s["pending"]
                                   else "Connection interrupted. Waiting for Kalshi.")
                    self.next_check = time.monotonic()+5
                    return
                self.status = str(exc) if isinstance(exc,Review) else "Stopped. Could not verify exchange data."
                self.next_check = time.monotonic()+10
                if self.s["running"]:
                    self._save({**self.s,"running":False,"exits_only":False},{"action":"Stopped for review"})

    def run(self):
        while True:
            time.sleep(.15)
            if time.monotonic() >= self.next_check:
                self.tick()
