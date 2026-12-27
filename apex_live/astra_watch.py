"""Independent read-only watchdog. The only input is a small, explicitly projected feed."""

from decimal import Decimal as D
import argparse
import json
import math
import os
from pathlib import Path
import time

from kalshi_btc_lab.time_utils import parse_utc

FROM_DESK = 15
STALE_WATCH = 12
SLOTS = (1, 2, 3, 4)


def atomic_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def seconds(value):
    when = parse_utc(value)
    return int(when.timestamp()) if when else None


def valid_quote(x):
    return type(x) in (int, float) and math.isfinite(x) and x > 0


def feeds_fresh(frame, now):
    return (0 <= now - frame["price_at"] <= 4 and 0 <= now - frame["asks_at"] <= 3
            and now < frame["market_ends"])


def same_side(rows, now):
    groups = set()
    for s in rows:
        held = s["held"]
        if held and held["close"] and held["close"] > now:
            key = (held["close"],held["side"])
            if key in groups:
                return True
            groups.add(key)
    return False


def project(view, market, worker_ok, now):
    """Export only these fields. Never export a raw ledger, receipt, order, or status string."""
    m = market.get("market") or {}
    price = market.get("price") or {}
    asks = market.get("asks") or {}
    totals = view["totals"]
    cap = view["cap"]
    closed = [D(h["net"]) for h in view["history"] if h.get("net") is not None]
    slots = []
    for s in view["slots"]:
        if not (s["funded"] or s["running"] or s["position"] or s["pending"] or s["trades"] or s["halted"]):
            continue
        # One slot shows the numbers of its card. The totals of the desk below cover everything.
        count, before = s["count"], s["count"]["before"]
        item = dict(slot=s["slot"], running=bool(s["running"]), finishing=bool(s["exits_only"]),
                    halted=bool(s["halted"]), short=bool(s["short"]), net=str(count["net"]), wins=count["wins"], trades=count["trades"],
                    since=seconds(count["since"]), before=dict(before, net=str(before["net"])),
                    risk=str(s["exposure"]), cash=str(s["available"]), fees=str(count["fees"]),
                    reserved=str(s["reserved"]), pending=bool(s["pending"]), selling=bool(s["selling"]),
                    pending_at=seconds(s["pending_at"]), held=None)
        pos = s["position"]
        if pos:
            close = seconds(pos["close"])
            matching = (m.get("ticker") == pos["ticker"] and close and m.get("close") == close * 1000
                        and valid_quote(m.get("target")))
            item["held"] = dict(side=pos["side"], qty=pos["qty"], close=close, sent=seconds(pos["at"]),
                                target=m.get("target") if matching else None,
                                rule=m.get("strike_type") if matching else None)
        slots.append(item)
    # The last 60 events need not cover all closed trades. Never present a subset as a lifetime total.
    count = sum(s["trades"] for s in view["slots"])
    breakdown = None
    if count == len(closed) and sum(closed, D(0)) == totals["net"]:
        breakdown = [str(sum((n for n in closed if n > 0), D(0))),
                     str(-sum((n for n in closed if n < 0), D(0)))]
    return dict(at=now, listed=[s["slot"] for s in view["slots"]], worker=bool(worker_ok),
                price_at=(price.get("at") or 0) // 1000 if valid_quote(price.get("value")) else 0,
                asks_at=(asks.get("at") or 0) // 1000 if any(valid_quote(asks.get(k)) for k in ("yes","no")) else 0,
                market_ends=(m.get("close") or 0) // 1000, cap=cap,
                cash=str(totals["cash"]), net=str(totals["net"]), fees=str(totals["fees"]),
                reserved=str(totals["reserved"]), risk=str(sum((D(s["risk"]) for s in slots), D(0))),
                wins=sum(s["wins"] for s in view["slots"]), trades=count, breakdown=breakdown, slots=slots)


def inspect_frame(frame, now):
    """What needs the owner. A stop, a pause or a limit of their own never does."""
    issues = {}
    for n in sorted(set(SLOTS) - set(frame["listed"])):
        issues[f"missing-{n}"] = f"Slot {n} is missing from the desk update. Its status is unknown."
    if not frame["worker"]:
        issues["worker"] = "The trading worker is not responding. Check Kalshi for open orders."
    for s in frame["slots"]:
        n = s["slot"]
        if s["pending"] and (not s["pending_at"] or not 0 <= now - s["pending_at"] < 60):
            issues[f"order-{n}"] = f"Slot {n} is waiting for order confirmation. Check Kalshi before trying again."
        held = s["held"]
        if held and held["close"] and now - held["close"] >= 300:
            issues[f"settle-{n}"] = f"Slot {n} is still waiting for a result five minutes after close."
        if s["halted"]:
            issues[f"stop-{n}"] = f"Slot {n} stopped itself. Recent activity shows why."
        if s["running"] and not held and not s["pending"] and s["short"]:
            issues[f"cash-{n}"] = f"Slot {n} can’t buy. Its cash is too low."
    return issues


def update(frame, now, before=None):
    """One poll. Persist condition changes with their history so restarts do not repeat notices."""
    before = before or {}
    current = {}
    first_wait = None
    if not frame or not 0 <= now - frame["at"] <= FROM_DESK:
        frame = None
        if not before or before.get("first_wait") is not None:
            first_wait = before.get("first_wait",now)
        if first_wait is not None and now - first_wait < FROM_DESK:
            current["startup"] = "Waiting for the first desk update."
        else:
            current["source"] = "No fresh desk update. Check the app before relying on these numbers."
    else:
        current = inspect_frame(frame, now)
    prices_ok = bool(frame and feeds_fresh(frame, now))
    gap = before.get("gap")
    if prices_ok:
        gap = None
    elif frame and gap is None:
        gap = now
    if frame and gap is not None and now - gap >= 60:
        current["prices"] = "Bitcoin or contract prices have been missing for a minute. Check the Bitcoin tile."
    active = before.get("active", {})
    notices = list(before.get("notices", []))
    seen = dict(before.get("seen", {}))
    for code, note in current.items():
        if code not in active and code != "startup":
            notices.insert(0, dict(at=now, kind="warning", text=note))
    if frame:
        if "source" in active:
            notices.insert(0, dict(at=now, kind="clear", text="Desk updates have resumed."))
        if not current and active.keys() - {"source","startup"}:
            notices.insert(0, dict(at=now, kind="clear", text="All previously flagged checks have cleared."))
        # Only the signed-in owner can change the limit. Note it once, also when it changed during an outage.
        if seen.get("cap", frame["cap"]) != frame["cap"]:
            was, now_is = (f"${D(cap):,.2f}" if cap else "no limit" for cap in (seen["cap"], frame["cap"]))
            notices.insert(0, dict(at=now, kind="note", text=f"The round limit changed from {was} to {now_is}."))
        seen["cap"] = frame["cap"]
        if frame["worker"] and not any(k.startswith("missing-") for k in current):
            # Milestones use realized results only. Open trade costs do not count as losses.
            net = D(frame["net"])
            peak = D(seen.get("peak","0"))
            if net > peak:
                peak = net
                seen["drop"] = 0
            seen["peak"] = str(peak)
            for key, amount, phrase in (("gain", net, "All-time profit reached"), ("loss", -net, "All-time net loss reached"),
                                        ("drop", peak - net, "Drop from your best result reached")):
                step = int(amount // 10)
                if step > seen.get(key, 0) and (key != "drop" or peak > 0):
                    seen[key] = step
                    notices.insert(0, dict(at=now, kind="milestone", text=f"{phrase} ${step * 10} after fees."))
    else:
        # Keep existing warnings latched through an outage. No false recovery messages.
        current = {**{k:v for k,v in active.items() if k!="startup"}, **current}
    return dict(checked=now, frame=frame, prices_ok=prices_ok, gap=gap, active=current, first_wait=first_wait,
                notices=notices[:30], seen=seen)


def read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def latest(path, now):
    return fresh_report(read(path), now)


def read_latest(path, clock=time.time):
    # An atomic rename can publish the next second's report during a read.
    report = read(path)
    now = int(clock())
    return fresh_report(report, now), now


def fresh_report(report, now):
    if not report or type(report.get("checked")) is not int or not 0 <= now - report["checked"] <= STALE_WATCH:
        return None
    frame = report.get("frame")
    if frame and (not isinstance(frame, dict) or type(frame.get("at")) is not int
                  or not 0 <= now - frame["at"] <= FROM_DESK):
        return None
    if frame:
        try:
            report["prices_ok"] = report["prices_ok"] and feeds_fresh(frame, now)
        except (KeyError, TypeError, ArithmeticError):
            return None
    return report


def run(source, output):
    os.umask(0o077)
    previous = read(output)
    while True:
        try:
            report = update(read(source), int(time.time()), previous)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            report = update(None, int(time.time()), previous)
        atomic_json(output, report)
        previous = report
        time.sleep(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.source, args.output)
