"""Observed round history; no exchange calls or reconstruction from recent receipts.

The checkpoint contains a small allowlist of comparison facts, never a Desk view.
Unknown openings stay unknown. A late close is accepted only while the desk is
flat, allocations agree and completed-trade counters explain every old holding.
New-round activity can therefore leave an old result unavailable rather than
misattribute it. Call observe with a coherent, fresh Desk.view() sample.
"""

from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
import re

from .astra_rounds import book, capture
from .astra_watch import atomic_json, seconds

LIMIT = 673
MAX_WAIT = 4 * 900  # A late settlement has up to four more rounds to arrive.


def _facts(view):
    result = {}
    for key, slot in book(view).items():
        pos = slot["position"]
        # An unfilled buy reserves available money without changing ledger
        # cash. Keep the full cash for settlement checks and show the reserve
        # separately in the recorded pre-close display.
        result[key] = dict(recipe=slot["recipe"], basis=str(slot["basis"]),
                           cash=str(slot["cash"]), net=str(slot["net"]),
                           fees=str(slot["fees"]), trades=slot["trades"], wins=slot["wins"],
                           held=(seconds(pos["close"]) or -1) if pos else None,
                           pending=bool(slot["pending"]))
    return result


def _flat(facts):
    return bool(facts) and all(not (s["held"] or s["pending"]) for s in facts.values())


def _view(facts, cap):
    """Adapt flat accounting facts to capture's public input contract."""
    return dict(cap=cap, history=[], slots=[dict(
        slot=int(key), recipe=s["recipe"], basis=s["basis"], available=s["cash"],
        net=s["net"], fees=s["fees"], trades=s["trades"], wins=s["wins"],
        budget=s["basis"], funded=True, running=False, position=None,
        pending=False, selling=False, pending_side=None, pending_qty=None, exposure="0", reserved="0", quantity=0
    ) for key, s in facts.items()])


def _read(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


class Recorder:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        archive = _read(self.directory / "archive.json", {})
        history = archive.get("history", []) if isinstance(archive, dict) else []
        self.history = [r for r in history if self._row(r)][-LIMIT:] if isinstance(history, list) else []
        saved = _read(self.directory / "checkpoint.json", {})
        self.active = None
        self.waiting = []
        self.boundary = None
        if isinstance(saved, dict) and saved.get("version") == 1:
            self.active = self._restore(saved.get("active"))
            self.waiting = [s for item in saved.get("waiting", [])[-LIMIT:]
                            if (s := self._restore(item)) is not None]
            boundary = saved.get("boundary")
            if isinstance(boundary, dict) and isinstance(boundary.get("close"), int) and isinstance(boundary.get("facts"), dict):
                self.boundary = boundary
        self.last_seen = max([0, *[r.get("settled_at", r.get("sampled", 0)) for r in self.history],
                              self.active["seen"] if self.active else 0])
        self._archive_dirty = False
        self._checkpoint_written = None

    @staticmethod
    def _row(row):
        if not isinstance(row, dict) or not isinstance(row.get("scopes"), dict):
            return False
        desk = row["scopes"].get("desk")
        return isinstance(row.get("close"), int) and isinstance(desk, dict) and isinstance(desk.get("values"), dict)

    @classmethod
    def _restore(cls, state):
        if not isinstance(state, dict) or not cls._row(state.get("row")):
            return None
        if not all(isinstance(state.get(k), dict) for k in ("opening", "last")):
            return None
        if not all(isinstance(state.get(k), int) for k in ("open", "close", "seen")):
            return None
        return state if state["close"] - state["open"] == 900 else None

    def _save(self):
        if self._archive_dirty:
            atomic_json(self.directory / "archive.json", dict(history=self.history))
            self._archive_dirty = False
        saved = dict(version=1, active=self.active, waiting=self.waiting[-LIMIT:], boundary=self.boundary)
        if saved != self._checkpoint_written:
            atomic_json(self.directory / "checkpoint.json", saved)
            self._checkpoint_written = deepcopy(saved)

    def _archive(self, row):
        records = {r["close"]: r for r in self.history}
        records[row["close"]] = deepcopy(row)
        self.history = [records[k] for k in sorted(records)[-LIMIT:]]
        self._archive_dirty = True

    @staticmethod
    def _finish(state, facts, now):
        """Counters and allocation identity must attribute every change to this round."""
        old = state["last"]
        if not _flat(facts) or set(old) != set(facts):
            return None
        for key, before in old.items():
            after = facts[key]
            if (before["held"] not in (None, state["close"])
                    or before["recipe"] != after["recipe"] or D(before["basis"]) != D(after["basis"])
                    or after["trades"] != before["trades"] + int(before["held"] is not None)
                    or D(after["cash"]) != D(after["basis"]) + D(after["net"])):
                return None
            if not before["held"] and any(D(after[k]) != D(before[k]) for k in ("net", "fees", "cash", "wins")):
                return None
        # Prices and exposure from a pre-close sample are not final balances.
        market = dict(market=dict(open=state["open"]*1000, close=state["close"]*1000,
                                  ticker="", target=None))
        cap = state["row"]["scopes"]["desk"]["values"]["Round limit"][1]
        final = _view(facts, cap)
        result = capture(_view(state["opening"], cap), final, market, state["close"]-1, settled=final)
        row = deepcopy(state["row"])
        row["settled_at"] = now
        for key, scope in row["scopes"].items():
            scope["state"] = result["scopes"][key]["state"]
            for label in ("Ended with", "Round gain / loss", "Round fees", "Before fees", "Closed profit",
                          "Fees paid", "Finished trades", "Wins", "Losses or ties", "Win rate"):
                if label in result["scopes"][key]["values"]:
                    scope["values"][label] = result["scopes"][key]["values"][label]
        return row

    def observe(self, view, market, now):
        """Return (adjacent previous, current); invalid/terminal markets return no current."""
        if type(now) is not int or now < self.last_seen:
            return None, None
        self.last_seen = now
        try:
            m = market["market"]
            start, end = m["open"] // 1000, m["close"] // 1000
            valid = (type(now) is int and type(start) is int and type(end) is int
                     and end - start == 900 and start <= now < end and bool(m["ticker"]))
        except (KeyError, TypeError):
            valid = False
        facts = _facts(view)
        # A terminal quote may linger after close; it can confirm settlement but
        # cannot create another current snapshot of the expired market.
        if self.active and now >= self.active["close"]:
            state = self.active
            self.active = None
            for scope in state["row"]["scopes"].values():
                scope["state"] = "Waiting"
            if state["close"] - state["seen"] > 15:
                # No near-close observation: keep the timestamp and accounting,
                # but do not present earlier quotes/exposure as a pre-close sample.
                for key, scope in state["row"]["scopes"].items():
                    for label, value in scope["values"].items():
                        if key == "market" or label in (
                            "Free cash", "At risk", "Pending buys", "Risk + pending", "Account cash",
                            "Up exposure", "Down exposure", "Up slots", "Down slots", "Open trades",
                            "Pending orders", "Contracts held", "Pick", "Waiting to buy", "Waiting to sell"
                        ):
                            value[1] = None
            self._archive(state["row"])
            self.waiting.append(state)
        for state in list(self.waiting):
            final = self._finish(state, facts, now)
            if final is not None:
                self._archive(final)
                self.waiting.remove(state)
                if self.boundary is None or state["close"] > self.boundary["close"]:
                    self.boundary = dict(close=state["close"], facts=deepcopy(facts))
            elif not state["last"] or now - state["close"] >= MAX_WAIT or self._impossible(state, facts):
                for scope in state["row"]["scopes"].values():
                    scope["state"] = "Not comparable"
                self._archive(state["row"])
                self.waiting.remove(state)
        self.waiting = self.waiting[-LIMIT:]
        if not valid:
            self._save()
            return None, None
        if self.active and (self.active["close"] != end or now < self.active["seen"]):
            # Ignore a regressed or inconsistent feed; never rewrite a newer round.
            return None, None
        previous = next((r for r in reversed(self.history) if r["close"] == start), None)
        if self.active is None:
            opening = facts if now == start and _flat(facts) else {}
            self.active = dict(open=start, close=end, opening=deepcopy(opening), last={}, seen=now, row={})
        state = self.active
        if (not state["opening"] and previous and _flat(facts) and self.boundary
                and self.boundary["close"] == start and self.boundary["facts"] == facts):
            # Repair a delayed opening only if the just-observed settled balances
            # and counters still equal the adjacent round's verified ending.
            state["opening"] = deepcopy(facts)
        # This is the desk's last checked cash, never an inferred portfolio value.
        # The desk clears it after a fill or settlement. Never request a refresh.
        last_balance = str(view.get("balance"))
        checked_cash = last_balance if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",last_balance) else None
        current = capture(_view(state["opening"], view["cap"]), view, market, now,
                          account_cash=checked_cash)
        state.update(last=facts, seen=now, row=current)
        self._save()
        return deepcopy(previous), deepcopy(current)

    @staticmethod
    def _impossible(state, facts):
        old = state["last"]
        return set(old) != set(facts) or any(
            s["recipe"] != facts[key]["recipe"] or D(s["basis"]) != D(facts[key]["basis"])
            or s["held"] not in (None, state["close"])
            or facts[key]["trades"] > s["trades"] + int(bool(s["held"]))
            for key, s in old.items()
        )
