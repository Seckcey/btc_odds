"""Reads what the workers publish. A missing, damaged or half-written file is simply not there yet."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal as D
import json
import re
import threading
from zoneinfo import ZoneInfo

from ..recipe_tests.plan import gone
from ..time_utils import parse_utc, utc_now

MOST = 60_000_000
FIRST = "recipe-tests/report/accounts.json"  # A copy, so the site never sees that folder's ledger or prices.
EASTERN = ZoneInfo("America/New_York")  # Kalshi names each game by its closing time in New York.
RUN = re.compile(r"[a-f0-9]{24}")


def ticker_for(close):
    local = close.astimezone(EASTERN)
    return f"KXBTC15M-{local.strftime('%y%b%d%H%M').upper()}-{local.minute:02d}"


def close_of(ticker):
    try:
        found = datetime.strptime(ticker.split("-")[1].title(), "%y%b%d%H%M").replace(tzinfo=EASTERN).astimezone(ZoneInfo("UTC"))
    except (ValueError, IndexError):
        return None
    # The hour that repeats when the clocks go back has two readings. The later one is as good a guess as the first.
    return found if ticker_for(found) == ticker else None


class Files:
    """Keeps the newest copy of each file, so a page that refreshes does not read the same bytes again."""

    def __init__(self, root):
        self.root, self.kept, self.lock = root, {}, threading.Lock()

    def read(self, *parts):
        path = self.root.joinpath(*parts)
        try:
            stat = path.stat()
            mark = stat.st_mtime_ns, stat.st_size, stat.st_ino
            with self.lock:
                kept = self.kept.get(path)
            if kept and kept[0] == mark:
                return kept[1]
            if stat.st_size > MOST:
                return None
            data = json.loads(path.read_bytes(), parse_constant=lambda _: None)
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(data, dict):
            return None
        with self.lock:
            if len(self.kept) > 160:
                self.kept.clear()
            self.kept[path] = mark, data
        return data

    def fresh(self, data, seconds, key="at"):
        stamp = parse_utc((data or {}).get(key))
        return bool(stamp and timedelta(seconds=-10) <= utc_now() - stamp < timedelta(seconds=seconds))

    # Recipe tests

    def tests(self):
        """Every test, newest first, with its live state while the worker runs and its saved result after."""
        status = self.read("recipe-tests/report/status.json")
        online = self.fresh(status, 45)
        found = {}
        for row in (status or {}).get("tests", []):
            found[row["id"]] = dict(row, online=online)
        stuck = set((status or {}).get("unopened", [])) if online else set()
        for path in sorted((self.root / "recipe-tests/inbox").glob("*.json")) if (self.root / "recipe-tests/inbox").is_dir() else []:
            if RUN.fullmatch(path.stem) and path.stem not in found:
                plan = self.read("recipe-tests/inbox", path.name)
                if plan:
                    # Just saved. The worker picks it up within a second or two, or says that it cannot open it.
                    found[path.stem] = dict(id=path.stem, plan=plan, state="unopened" if path.stem in stuck else "scheduled", finished=False, slots=None, end=plan["end"], online=online)
        rows = []
        for test in found.values():
            test["result"] = self.read("recipe-tests/report", test["id"], "result.json")
            test["stop"] = self.read("recipe-tests/inbox", test["id"] + ".stop")
            if test["stop"] and test["state"] == "running":
                test["state"] = "stopping"
            test["free"] = test["finished"] or test["state"] == "unopened" and gone(test["plan"], test["stop"], utc_now())
            rows.append(test)
        rows.sort(key=lambda t: (t["plan"]["created"], t["id"]), reverse=True)
        return rows, online

    def games(self, key, day=None):
        """A test's games, newest first."""
        folder = self.root / "recipe-tests/report" / key
        names = [f"games-{day}.json"] if day else sorted((p.name for p in folder.glob("games-*.json")), reverse=True)
        found = [dict(g, ticker=t) for name in names for t, g in (self.read("recipe-tests/report", key, name) or {}).items()]
        return sorted(found, key=lambda g: g["end"], reverse=True)

    # Current game

    def game(self):
        data = self.read("recipe-tests/report/game.json")
        now = utc_now()
        if not self.fresh(data, 10):
            return dict(online=False, now=int(now.timestamp() * 1000), at=(data or {}).get("at"), market=None, points=[], price=None, quote=None)
        market = data["market"]
        if market and not market["open"] <= now.timestamp() * 1000 < market["close"]:
            data = dict(data, market=None, points=[], price=None, quote=None)
        return dict(data, online=True, now=int(now.timestamp() * 1000))


def sum_net(slots):
    """Money made or lost so far across a test's slots, from finished trades only."""
    return sum((D(s["net"]) for s in slots), D(0))
