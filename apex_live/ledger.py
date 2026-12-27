"""A single SQLite writer owns four allocations and all shared market accounting."""

from __future__ import annotations

from decimal import Decimal as D, ROUND_DOWN, ROUND_FLOOR
import json
import sqlite3

from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from .exchange import amount, check
from .recipes import RECIPES, shortfall

SLOTS = (1, 2, 3, 4)
REMOVED = "This slot’s recipe is no longer in the app. Choose another one."


# What the owner asked of a slot, and how a slot can stop without being asked.
ASKED = ("Started", "Resumed", "Stopped", "Paused buys", "Resumed exits only", "Released allocation")
BY_ITSELF = (
    "Stopped for review", "Order rejected. Stopped.", "Recipe removed. Stopped.",
    "Verified no purchase after settlement. Stopped.", "Verified settlement without a sale. Stopped.",
)


# What the page shows of a row. Each is one word, number or time.
LISTED = ("time", "slot", "code", "amount", "reason", "limit", "side", "net", "qty", "recipe", "fees", "gross", "ticker")


def shown(body):
    """One row for the activity list. A damaged one must not take the page and its stop buttons away."""
    try:
        row = json.loads(body)
    except (TypeError, ValueError):
        row = None
    if (not isinstance(row, dict) or not isinstance(row.get("action"), str)
            or any(isinstance(row.get(name), (dict, list)) for name in LISTED)):
        return dict(slot="All", action="This entry can’t be read")
    return row


def initial(slot):
    return dict(
        slot=slot,
        rev=0,
        recipe="hold",
        quantity=100,
        budget="0",
        running=False,
        funded=False,
        cash="0",
        position=None,
        pending=None,
        last_market=None,
        net="0",
        fees="0",
        trades=0,
        wins=0,
        owner_key=None,
        since=None,
        exits_only=False,
        basis="0",
        results={},
        # What a recipe that can buy more than once did in its last round.
        round=None,
        # Where the page began to count. Nothing else reads it, and an older version ignores it.
        mark=None,
    )


def mark(state, cash, now):
    """The totals of a slot at this moment. The page counts from here, and the totals go on as they are."""
    return dict(time=utc_iso(now), recipe=state["recipe"], cash=str(cash), **{k: state[k] for k in ("net", "fees", "trades", "wins")})


def counted(state):
    """What a slot did since its mark, or without one what its recipe did, and what it did before that.

    An older version keeps a mark but does not move it when it changes the recipe or the cash. Such a mark no longer
    fits the slot, so it is left aside, as a damaged one is.
    """
    def since(start):
        return dict({k: D(state[k]) - D(start[k]) for k in ("net", "fees")}, **{k: state[k] - start[k] for k in ("trades", "wins")})

    def before(did):
        return dict(net=D(state["net"]) - did["net"], trades=state["trades"] - did["trades"], wins=state["wins"] - did["wins"])

    try:
        at = state["mark"]
        if at and at["recipe"] == state["recipe"]:
            cash, did = D(at["cash"]), since(at)
            if not state["funded"] or cash - D(at["net"]) == D(state["basis"]):
                return dict(did, since=at["time"], cash=cash, before=before(did))
    except (ArithmeticError, LookupError, TypeError):
        pass
    own = state["results"].get(state["recipe"], dict(net="0", fees="0", trades=0, wins=0))
    did = dict(own, net=D(own["net"]), fees=D(own["fees"]))
    return dict(did, since=None, cash=None, before=before(did))


def reserve(pending):
    if not pending or pending["reason"] != "buy":
        return D(0)
    return D(pending.get("reserve", pending["payload"]["count"]))


def exposure(pos):
    return max(D(0), amount(pos["cost"]) - amount(pos["proceeds"], signed=True)) if pos else D(0)


def entered(state, ticker):
    """What this slot did in a round so far, or None if its recipe may not buy in it again.

    A recipe that looks once a minute may go on in its own round. Another recipe in this slot, or a position that is
    gone, ends the round for the slot.
    """
    if state["last_market"] != ticker:
        return dict(minute=0, buys=[])
    now = state["round"]
    if not now or (now["ticker"], now["recipe"]) != (ticker, state["recipe"]):
        return None
    return now if bool(now["buys"]) == bool(state["position"]) else None


def purchases(history, slot, ticker, pos=None):
    """The confirmed purchases of a slot in one round, added up, or None if the history does not show all of them."""
    rows = [h for h in history if h.get("slot", 1) == slot and h.get("ticker") == ticker and h.get("action") == "Bought"]
    if not rows:
        return None
    total = {k: sum((D(h[k]) for h in rows), D(0)) for k in ("qty", "gross", "fees")}
    if pos and total["gross"] + total["fees"] != D(pos["cost"]):
        return None  # The history ends after the last events, so an earlier purchase can be missing.
    return dict(total, count=len(rows), time=rows[0]["time"], first=rows[-1]["time"])


def finish(state):
    pos = state["position"]
    gain = amount(pos["proceeds"], signed=True) - amount(pos["cost"])
    state.update(
        position=None,
        net=str(D(state["net"]) + gain),
        trades=state["trades"] + 1,
        wins=state["wins"] + int(gain > 0),
    )
    if state["exits_only"]:
        state.update(exits_only=False, running=False)
    check(amount(state["cash"], signed=True) == D(state["basis"]) + D(state["net"]))
    return str(gain)


def split(total, positions):
    """Allocate a verified outside sale proportionally, preserving every unit."""
    qty = sum(amount(pos["qty"]) for pos in positions.values())
    left = total
    result = {}
    for slot, pos in positions.items():
        share = (total * amount(pos["qty"]) / qty).quantize(D(".000001"), rounding=ROUND_DOWN)
        result[slot] = share
        left -= share
    result[max(result, key=result.get)] += left
    return result


class Ledger:
    def load(self):
        self.db = sqlite3.connect(self.home / "ledger.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        self.slots = {i: initial(i) for i in SLOTS}
        self.cap = None
        self.cap_rev = self.version = 0
        for i, raw in self.db.execute("SELECT id, body FROM account"):
            data = json.loads(raw)
            if i == 0:
                self.cap = data["cap"]
                self.cap_rev = data.get("rev", 0)
                continue
            # The first version had one slot and one recipe. Never discard a receipt, position, cash or total of its row.
            if "slot" not in data:
                data.update(recipe="removed", results=dict(removed={k: data[k] for k in ("net", "fees", "trades", "wins")}))
                if data["funded"]:
                    data.update(basis="100", budget="100")
            self.slots[i].update(data)
            s = self.slots[i]
            check(s["slot"] == i and 1 <= s["quantity"] <= 100)
            if s["owner_key"]:
                check(self.client and self.client.key_id == s["owner_key"], "Use the original account key.")
            self.validate(s)
        # The slots share the activity list, so a busy slot can push out what matters for another one. Keep that apart.
        self.asked, self.halted, self.bought, self.skipped = ({i: None for i in SLOTS} for _ in range(4))
        marks = ("Bought", *ASKED, *BY_ITSELF)
        self.note(self.db.execute(
            "SELECT body FROM history WHERE CASE WHEN json_valid(body) THEN json_extract(body,'$.action') END "
            f"IN ({','.join('?' * len(marks))}) ORDER BY id", marks
        ))
        # Nobody can say any more when a removed recipe would buy or sell. Its slot keeps its money and history, and
        # an open trade waits for the result.
        stop = [s for s in self.slots.values() if s["running"] and s["recipe"] not in RECIPES]
        if stop:
            self.commit([(dict(s, running=False, exits_only=False), dict(action="Recipe removed. Stopped.")) for s in stop])
        self.statuses = {
            i: REMOVED if s["recipe"] not in RECIPES else
            "Checking the price feed." if s["running"] else "Trading stopped."
            for i, s in self.slots.items()
        }

    @property
    def s(self):
        return self.slots[1]

    @staticmethod
    def validate(s):
        pos = s["position"]
        cost = amount(pos["cost"]) - amount(pos["proceeds"], signed=True) if pos else D(0)
        check(amount(s["cash"], signed=True) + cost == D(s["basis"]) + D(s["net"]))
        check(not s["running"] or s["funded"])
        check(not s["exits_only"] or s["running"])

    def note(self, rows):
        """These notes are only for the page. A row that is damaged must never stop the desk or an order."""
        rows = iter(rows)
        while True:
            try:
                row = next(rows)
                self.remember(row if isinstance(row, dict) else json.loads(row[0]))
            except StopIteration:
                return
            except (ArithmeticError, LookupError, TypeError, ValueError):
                continue
            except sqlite3.Error:
                return

    def remember(self, row):
        """For the page only: who stopped a slot, when it last bought, and that its last missed chance is over."""
        i, action = row.get("slot", 1), row["action"]
        if action in ASKED:
            self.asked[i], self.halted[i] = action, None
        elif action in BY_ITSELF and self.asked.get(i) != "Stopped":
            self.halted[i] = row
        elif action == "Bought":
            self.bought[i] = row["time"]
        if action in ("Bought", "Started", "Resumed"):
            self.skipped[i] = None

    def commit(self, changes, *, new_cap=False, cap=None):
        """Caller holds the desk lock. A group settlement or global stop is indivisible."""
        updated, rows = {}, []
        with self.db:
            if new_cap:
                self.db.execute(
                    "INSERT OR REPLACE INTO account VALUES(0,?)",
                    (json.dumps({"cap": cap, "rev": self.cap_rev + 1}),),
                )
                self.db.execute(
                    "INSERT INTO history(body) VALUES(?)",
                    (
                        json.dumps(
                            dict(
                                action="Round limit changed",
                                time=utc_iso(self.clock()),
                                slot="All",
                                limit=cap,
                            )
                        ),
                    ),
                )
            for state, event in changes:
                i = state["slot"]
                self.validate(state)
                check(i not in updated)
                previous = self.slots[i]
                updated[i] = {**state, "rev": previous["rev"] + 1}
                # Reconfiguring a stopped slot never attributes an earlier recipe's profit to the new one.
                key = state["recipe"]
                totals = state["results"].get(key, dict(net="0", fees="0", trades=0, wins=0))
                stats = {k: str(D(totals[k]) + D(state[k]) - D(previous[k])) for k in ("net", "fees")}
                for k in ("trades", "wins"):
                    stats[k] = totals[k] + state[k] - previous[k]
                updated[i]["results"] = {**state["results"], key: stats}
                self.db.execute("INSERT OR REPLACE INTO account VALUES(?,?)", (i, json.dumps(updated[i])))
                if event:
                    row = dict(time=utc_iso(self.clock()), slot=i, recipe=state["recipe"], **event)
                    self.db.execute("INSERT INTO history(body) VALUES(?)", (json.dumps(row),))
                    rows.append(row)
        self.slots.update(updated)
        if new_cap:
            self.cap = cap
            self.cap_rev += 1
        self.version += 1
        self.note(rows)

    def save(self, state, event):
        self.commit([(state, event)])

    def recorded(self, ticker):
        rows = []
        for (raw,) in self.db.execute(
            "SELECT body FROM history WHERE json_extract(body,'$.ticker')=? "
            "AND json_extract(body,'$.action') IN ('Bought','Sold','Verified outside sale')",
            (ticker,),
        ):
            row = json.loads(raw)
            if row["action"] == "Verified outside sale":
                # Actual exchange orders are stored once, not once per allocated share.
                rows.extend(row.get("orders", []))
            else:
                rows.append(row)
        return rows

    def positions(self, ticker):
        return {
            i: s["position"]
            for i, s in self.slots.items()
            if s["position"] and s["position"]["ticker"] == ticker
        }

    def aggregate(self, ticker):
        positions = self.positions(ticker)
        first = next(iter(positions.values()))
        check(all(p["side"] == first["side"] and p["close"] == first["close"] for p in positions.values()))
        return {**first, "qty": str(sum(amount(p["qty"]) for p in positions.values()))}

    def busy(self, ticker):
        return any(s["pending"] and s["pending"]["payload"]["ticker"] == ticker for s in self.slots.values())

    def spent(self, ticker):
        return sum(
            (
                amount(r["gross"]) + amount(r["fees"])
                for r in self.recorded(ticker)
                if r["action"] == "Bought"
            ),
            D(0),
        )

    def assigned(self, leave_out=None):
        """The cash that the slots hold together. A slot that owes money gives none to another one."""
        return sum((max(D(0), amount(s["cash"], signed=True)) for i, s in self.slots.items() if i != leave_out), D(0))

    def unsettled(self):
        """True while the balance at Kalshi can already include an order or a payout that the slots don't know yet."""
        now = self.clock()
        ends = [parse_utc(s["position"].get("close")) for s in self.slots.values() if s["position"]]
        return any(s["pending"] for s in self.slots.values()) or any(not end or end <= now for end in ends)

    def left(self):
        """What the owner can still give to a slot, or None while nobody can say. Rounded down, and the three amounts add up."""
        if self.balance is None or self.unsettled():
            return None
        exact, balance = (x.quantize(D(".01"), rounding=ROUND_FLOOR) for x in (D(self.balance) - self.assigned(), D(self.balance)))
        return dict(amount=exact, balance=balance, slots=balance - exact)

    def view(self):
        with self.lock:
            totals = dict(
                cash=D(0),
                budget=D(0),
                net=D(0),
                fees=D(0),
                reserved=D(0),
                yes=D(0),
                no=D(0),
                up=0,
                down=0,
                running=0,
            )
            slots = []
            for i, s in self.slots.items():
                pending, pos = s["pending"], s["position"]
                risk = exposure(pos)
                held = reserve(pending)
                public = {k: v for k, v in s.items() if k not in ("pending", "owner_key", "mark")}
                for k in ("net", "fees", "cash", "budget"):
                    totals[k] += D(s[k])
                totals["reserved"] += held
                totals["cash"] -= held
                public["available"] = D(s["cash"]) - held
                totals["running"] += int(s["running"])
                if pos or held:
                    side = pos["side"] if pos else pending["outcome"]
                    totals[side] += risk + held
                    totals["up" if side == "yes" else "down"] += 1
                slots.append(
                    dict(
                        public,
                        # The totals above cover every recipe of the slot. This is what its card shows.
                        count=counted(s),
                        pending=bool(pending),
                        selling=bool(pending) and pending["reason"] != "buy",
                        status=self.statuses[i],
                        order_ref=pending["payload"]["client_order_id"] if pending else None,
                        receipt=pending.get("order_id") if pending else None,
                        pending_ticker=pending["payload"]["ticker"] if pending else None,
                        pending_at=pending.get("at") if pending else None,
                        pending_side=pending["outcome"] if pending else None,
                        pending_qty=pending["payload"]["count"] if pending else None,
                        exposure=risk,
                        reserved=held,
                        # A slot that still finishes a trade or an order has its cash in there.
                        short=shortfall(s["recipe"], s["quantity"], amount(s["cash"], signed=True))
                        if s["running"] and not (pos or pending) else None,
                        halted=self.halted[i] if not s["running"] else None,
                        bought=self.bought[i],
                        skipped=self.skipped[i],
                    )
                )
            history = [shown(r[0]) for r in self.db.execute("SELECT body FROM history ORDER BY id DESC LIMIT 60")]
            return dict(
                slots[0],
                slots=slots,
                totals=totals,
                connected=self.client is not None,
                history=history,
                cap=self.cap,
                cap_rev=self.cap_rev,
                balance=self.balance,
                balance_at=self.balance_at,
                unread=self.unread,
                unsettled=self.unsettled(),
                left=self.left(),
                version=self.version,
            )
