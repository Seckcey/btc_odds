"""A single SQLite writer owns four allocations and all shared market accounting."""

from decimal import Decimal as D, ROUND_DOWN
import json
import sqlite3

from kalshi_btc_lab.time_utils import utc_iso
from .exchange import amount, check
from .recipes import RECIPES

SLOTS = (1, 2, 3, 4)


def initial(slot):
    return dict(
        slot=slot,
        rev=0,
        recipe="original",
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
    )


def reserve(pending):
    if not pending or pending["reason"] != "buy":
        return D(0)
    return D(pending.get("reserve", pending["payload"]["count"]))


def exposure(pos):
    return max(D(0), amount(pos["cost"]) - amount(pos["proceeds"], signed=True)) if pos else D(0)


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
        self.cap_rev = 0
        for i, raw in self.db.execute("SELECT id, body FROM account"):
            data = json.loads(raw)
            if i == 0:
                self.cap = data["cap"]
                self.cap_rev = data.get("rev", 0)
                continue
            # Slot 1 is the original row. Never discard a legacy receipt, position or cash.
            if "slot" not in data and data["funded"]:
                data.update(basis="100", budget="100")
            if "results" not in data:
                data["results"] = {"original": {k: data[k] for k in ("net", "fees", "trades", "wins")}}
            self.slots[i].update(data)
            s = self.slots[i]
            check(s["slot"] == i and s["recipe"] in RECIPES and 1 <= s["quantity"] <= 100)
            if s["owner_key"]:
                check(self.client and self.client.key_id == s["owner_key"], "Use the original account key.")
            self.validate(s)
        self.statuses = {
            i: "Checking the price feed." if s["running"] else "Trading stopped."
            for i, s in self.slots.items()
        }
        self.version = 0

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

    def commit(self, changes, *, new_cap=False, cap=None):
        """Caller holds the desk lock. A group settlement or global stop is indivisible."""
        updated = {}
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
                                recipe="original",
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
        self.slots.update(updated)
        if new_cap:
            self.cap = cap
            self.cap_rev += 1
        self.version += 1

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
                public = {k: v for k, v in s.items() if k not in ("pending", "owner_key")}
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
                        pending=bool(pending),
                        status=self.statuses[i],
                        order_ref=pending["payload"]["client_order_id"] if pending else None,
                        receipt=pending.get("order_id") if pending else None,
                        pending_ticker=pending["payload"]["ticker"] if pending else None,
                        pending_at=pending["at"] if pending else None,
                        pending_side=pending["outcome"] if pending else None,
                        pending_qty=pending["payload"]["count"] if pending else None,
                        exposure=risk,
                        reserved=held,
                    )
                )
            history = [
                json.loads(r[0])
                for r in self.db.execute("SELECT body FROM history ORDER BY id DESC LIMIT 60")
            ]
            return dict(
                slots[0],
                slots=slots,
                totals=totals,
                connected=self.client is not None,
                history=history,
                cap=self.cap,
                cap_rev=self.cap_rev,
                balance=self.balance,
                version=self.version,
            )
