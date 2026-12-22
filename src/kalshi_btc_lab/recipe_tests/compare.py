"""Which recipe made the most, using only games that every ranked recipe could see. Reads the accounts, never writes them."""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal as D
import os
import sqlite3

from ..lab_plan import ALL, PERIOD, STRESS, boundary
from ..quiet_worker import open_reader
from ..time_utils import parse_utc, utc_iso
from .game import original

LEDGERS = ("quiet/practice", "trials/trials", "trials/execution_v2")
WINDOWS = dict(day=96, week=672, all=None)
BAR = dict(day=10, week=50, all=50)  # Finished trades a recipe needs before it can be ranked.


class Unreadable(OSError):
    pass


def checked_copy(path):
    """Read a small database without ever holding a lock on it.

    Its writer gives up for a full minute if it meets a lock. So read the bytes, then prove that no write was under way:
    no rollback journal and the same size, time and change counter before and after.
    """
    def journal():
        return path.with_name(path.name + "-journal").exists() or path.with_name(path.name + "-wal").exists()

    with path.open("rb", buffering=0) as handle:
        for _ in range(20):
            before = os.fstat(handle.fileno())
            if not journal():
                handle.seek(0)
                data = bytearray()
                while chunk := handle.read(1 << 20):
                    data += chunk
                after = os.fstat(handle.fileno())
                handle.seek(24)
                same = handle.read(4) == bytes(data[24:28])
                if (same and not journal() and len(data) == before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns):
                    return bytes(data)
        raise Unreadable(f"{path.name} was busy")


def clean_games(path):
    """Games this reader saw from start to end without a break."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(checked_copy(path))
        return {ticker for ticker, in db.execute("SELECT ticker FROM rounds WHERE partial=0 AND samples>0 AND gaps=0 AND pause<5")}


def _accounts(root):
    keys = {r.experiment_id: k for k, r in ALL.items()}
    found = {}
    for name in LEDGERS:
        path = (root / (name + ".sqlite3")).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True, timeout=.2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for eid, stamp in db.execute("SELECT experiment_id,forward_start_utc FROM experiment_cohort_starts"):
                if eid in keys:
                    found[keys[eid]] = dict(start=parse_utc(stamp), games={}, unknown=set())
            for eid, ticker, state, reason, spent, back, side in db.execute(
                "SELECT experiment_id,ticker,state,exit_reason,committed_cash_usd,realized_net_proceeds_usd,side FROM paper_episodes"):
                row = found.get(keys.get(eid))
                if row is None:
                    continue
                if state == "open" or reason == "unobserved_entry":
                    row["unknown"].add(ticker)
                elif state == "closed":
                    row["games"][ticker] = (D(back) - D(spent), side)
            # An order nobody saw arrive leaves its game unknown, even when the rest of that trade later settled.
            for eid, ticker in db.execute("SELECT DISTINCT experiment_id,ticker FROM paper_orders WHERE state='cancelled_unobserved'"):
                if keys.get(eid) in found:
                    found[keys[eid]]["unknown"].add(ticker)
    return found


def groups():
    """Recipes are ranked only against others that started with the same money and buy the same way."""
    lists = {}
    for key, recipe in ALL.items():
        if key not in STRESS:
            kind = "timing" if key.startswith("exec_") else "recipes"
            lists.setdefault((kind, int(getattr(recipe, "start", 2000))), []).append(key)
    # Two extra accounts ask how the first recipe would do with slow orders, or with half as much for sale.
    lists["stress", 2000] = ["original", *sorted(STRESS)]
    return lists


def rank(accounts, keys, closes, clean, end, games):
    """Every listed recipe over the same games. A game unknown to one is left out for all."""
    missing = [k for k in keys if k not in accounts]
    rows = [accounts[k] for k in keys if k in accounts]
    if not rows:
        return None
    since = boundary(max(r["start"] for r in rows)) + PERIOD
    start = max(since, end - games * PERIOD) if games else since
    unknown = set().union(*(r["unknown"] for r in rows))
    window = {t for t, close in closes.items() if start < close <= end}
    counted = {t for t in window if t in clean and t not in unknown}
    results = []
    for key in keys:
        if key not in accounts:
            continue
        mine = {t: v for t, v in accounts[key]["games"].items() if t in counted}
        gains = [net for net, _ in mine.values()]
        results.append(dict(key=key, net=str(sum(gains, D(0))), trades=len(gains), wins=sum(g > 0 for g in gains),
                            worst=str(min(gains)) if gains else None))
    results.sort(key=lambda r: D(r["net"]), reverse=True)
    return dict(start=utc_iso(start), games=max(0, (end - start) // PERIOD), counted=len(counted), missing=missing, rows=results)


def compare(root, now):
    end = boundary(now)
    with closing(open_reader(root)) as db:
        closes = {t: parse_utc(c) for t, c in db.execute("SELECT ticker,close_time FROM markets WHERE ticker LIKE 'KXBTC15M-%'") if c}
    clean = clean_games(root / "quiet/observations.sqlite3") & clean_games(root / "trials/observations.sqlite3")
    accounts = _accounts(root)
    lists = []
    for (kind, money), keys in groups().items():
        lists.append(dict(kind=kind, money=money, windows={
            name: rank(accounts, keys, closes, clean, end, games) for name, games in WINDOWS.items()}))
    return dict(at=utc_iso(now), through=utc_iso(end), bar=BAR, lists=lists, original=original(root))
