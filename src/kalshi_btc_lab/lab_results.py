"""Score settled decisions by market close. Never extrapolate missing observations."""
from collections import Counter
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
from itertools import combinations
import sqlite3

from .lab_plan import ALL, PERIOD, boundary
from .time_utils import parse_utc, utc_iso

PENDING = {"pending", "held"}


def reliable(event):
    return event["state"] not in PENDING | {"unknown"} and not (event.get("gap") or event.get("unknown"))


def measure(rows, count):
    trades = [e for e in rows if e["state"] == "closed"]
    gains = [D(e["net"]) for e in trades]
    states = Counter(e["state"] for e in rows)
    total = high = drop = D(0)
    for gain in gains:
        total += gain
        high = max(high, total)
        drop = max(drop, high - total)
    good = sum(map(reliable, rows))
    pending = sum(states[s] for s in PENDING)
    top = sorted((n for n in gains if n > 0), reverse=True)[:3]
    cost = sum((D(t["cost"]) for t in trades), D(0))
    fees = sum((D(t["fee"]) for t in trades), D(0))
    qty = sum((D(t["qty"]) for t in trades), D(0))
    locked = sum((max(D(0), D(t["cost"]) - D(t["received"])) for t in rows
                  if t.get("reason") == "unconfirmed_result"), D(0))
    return dict(net=str(total), trades=len(trades), wins=sum(n > 0 for n in gains), drop=str(drop),
                worst=str(min(gains)) if gains else None, cost=str(cost), fees=str(fees), qty=str(qty),
                minus_three=str(total - sum(top)) if len(top) == 3 and len(trades) > 3 else None,
                penny=str(total - qty / 100), known=good, rounds=count,
                missing=max(0, count - good - pending), pending=pending, states=dict(states),
                clean_trades=sum(map(reliable, trades)), locked=str(locked),
                clean_net=str(sum((D(e["net"]) for e in trades if reliable(e)), D(0))))


def compare(left, right):
    """All mutually known rounds, including cash restrictions, intentional skips and misses."""
    result = Counter()
    delta = worst = D(0)
    for t in left.keys() & right.keys():
        a, b = left[t], right[t]
        if not reliable(a) or not reliable(b):
            continue
        result["known"] += 1
        x, y = D(a.get("net") or 0), D(b.get("net") or 0)
        delta += y - x
        bought = a["state"] == "closed", b["state"] == "closed"
        if all(bought):
            result["both"] += 1
            result["same" if a["side"] == b["side"] else "opposite"] += 1
            result["both_lost"] += int(x < 0 and y < 0)
            worst = min(worst, x + y)
        else:
            result["left" if bought[0] else "right" if bought[1] else "neither"] += 1
    return dict(**result, delta=str(delta), worst=str(worst))


def scores(events, plan, through):
    start = parse_utc(plan["start"])
    n = max(0, (through - start) // PERIOD)
    by_key = {}
    for key, history in events.items():
        # The worker emits at most one row per account per round.
        rows = sorted(history.values(), key=lambda r: r["end"])
        stats = {"all": measure(rows, n)}
        for label, a, b in (("week", 672, 0), ("day", 96, 0), ("prior", 192, 96), ("preview", 24, 0)):
            lo, hi = utc_iso(through - a * PERIOD), utc_iso(through - b * PERIOD)
            stats[label] = measure([r for r in rows if lo < r["end"] <= hi], max(0, min(a, n) - b))
        by_key[key] = stats
    best = compare(events[plan["baseline"]], events[plan["challenger"]])
    pairs = [dict(a=a, b=b, **compare(events[a], events[b]))
             for a, b in combinations([s for s in events if s.startswith("slot")], 2)]
    return dict(through=utc_iso(through), rounds=n, scores=by_key, challenge=best, pairs=pairs)


def old_totals(root, markets, now):
    """Descriptive recent results from original practice ledgers. Never open them for writing."""
    end = boundary(now)
    start = end - timedelta(days=7)
    # ISO forms with and without fractional seconds are both accepted.
    closes = {t: parse_utc(stamp) for t, stamp in markets.execute(
        "SELECT ticker,close_time FROM markets WHERE close_time >= ?", (start.date().isoformat(),))}
    keys = {r.experiment_id: k for k, r in ALL.items()}
    collected = {k: [] for k in keys.values()}
    known = {}
    observations = {}
    for group in ("quiet","trials"):
        # A no-trade zero needs observations across the selected window.
        path = (root / group / "observations.sqlite3").as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(path, uri=True, timeout=.2)) as db:
                observations[group] = {t:closes[t] for t, in db.execute(
                    "SELECT ticker FROM rounds WHERE partial=0 AND samples>0 AND gaps=0 AND pause<5"
                ) if t in closes and closes[t] and start < closes[t] <= end}
        except sqlite3.Error:
            observations[group] = {}
    for filename in ("quiet/practice", "trials/trials", "trials/execution_v2"):
        path = (root / (filename + ".sqlite3")).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True, timeout=.2)) as db:
            db.execute("PRAGMA query_only=ON")
            records = observations[filename.split("/")[0]]
            if records:
                starts = dict(db.execute("SELECT experiment_id,forward_start_utc FROM experiment_cohort_starts"))
                blocked = set(db.execute("SELECT experiment_id,ticker FROM paper_episodes WHERE state='open' "
                                         "OR exit_reason='unobserved_entry'"))
                for eid, stamp in starts.items():
                    if eid not in keys or not parse_utc(stamp):
                        continue
                    since = parse_utc(stamp) + PERIOD
                    known[keys[eid]] = {v for t, v in records.items()
                                        if since <= v and (eid, t) not in blocked}
            for eid, ticker, spent, back in db.execute(
                "SELECT experiment_id,ticker,committed_cash_usd,realized_net_proceeds_usd "
                "FROM paper_episodes WHERE state='closed' AND exit_reason IS NOT 'unobserved_entry' "
                "AND closed_at_utc >= ?", (start.date().isoformat(),)
            ):
                stamp = closes.get(ticker)
                if stamp and start < stamp <= end and eid in keys:
                    collected[keys[eid]].append((stamp, D(back) - D(spent)))
    def recent(key, rows, hours):
        values = [value for at, value in rows if end - timedelta(hours=hours) < at]
        observed = sum(at > end - timedelta(hours=hours) for at in known.get(key, ()))
        return dict(count=len(values), net=str(sum(values, D(0))),
                    known=bool(values) or observed >= .9 * hours * 4)
    return dict(at=utc_iso(now), through=utc_iso(end), rows={
        k: {str(h): recent(k, rows, h) for h in (6, 24, 168)} for k, rows in collected.items()
    })
