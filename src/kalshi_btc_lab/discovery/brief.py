"""Small, display-only summaries. Never expose raw order books or account records."""
from collections import Counter
from datetime import timedelta
import json

from ..lab_plan import ALL, PERIOD, boundary
from ..time_utils import parse_utc, utc_iso
from .design import BASE, FAMILIES
from .evidence import gain, validation
from .queue import INTERRUPTED, calendar, history, position, unpack
from .source import screen


def quality(root, now):
    sample = screen(root, boundary(now) - 96 * PERIOD, 96)
    return dict(awaiting_readers=len(sample[-1]["stats"]) < 2, count=len(sample), clean=sum(not r["reasons"] for r in sample),
                shared=sum(r["shared"] for r in sample),
                delayed=sum(any((v["delayed"] or 0) > 0 for v in r["stats"].values()) for r in sample),
                reasons=dict(Counter(reason for r in sample for reason in r["reasons"])))


def brief(db, now):
    c = dict(db.execute("SELECT * FROM cohorts ORDER BY id DESC LIMIT 1").fetchone())
    phase, n, opened = position(db, c)
    lengths = calendar(c)
    completed, interrupted = [], []
    for row in db.execute("SELECT id,start,forward,plan,verdict FROM cohorts WHERE verdict IS NOT NULL ORDER BY id DESC"):
        ended = json.loads(row["verdict"])
        if ended["verdict"] == INTERRUPTED:
            interrupted.append(dict(id=row["id"], start=row["forward"] or row["start"]))
        else:
            completed.append(dict(id=row["id"], start=row["forward"], plan=json.loads(row["plan"]), **ended))
    result = dict(id=c["id"], version=c["version"][:12], start=c["start"], frozen=c["frozen"],
                  forward=c["forward"], phase=phase, count=n, target=lengths.get(phase),
                  next_open=utc_iso(opened) if opened else None, families=len(FAMILIES),
                  backlog=max(0, min(lengths[phase] - n, (now - opened) // PERIOD - 1)) if opened else 0,
                  completed=completed[:5], interrupted=interrupted[:5], baseline=BASE)
    if c["plan"]:
        trials = unpack(c["trials"])
        result.update(names={k: ALL[k].name for k in FAMILIES}, plan=json.loads(c["plan"]), rationale=c["rationale"], trials=len(trials[-1]["ranking"]),
                      folds=[{k: fold.get(k) for k in ("through", "observed", "next", "next_observed")}
                             for fold in trials[:-1]])
    reasons = Counter()
    late = observations = usable = diagnostic = 0
    peak = {}
    day = [0, 0]
    daily_net = []
    cutoff = now - timedelta(days=1)
    for stage in lengths:
        rows = history(db, c, stage)
        if stage != "discovery" and rows:
            result[stage + "_results"] = validation(rows, json.loads(c["protocol"])["alpha"],
                                                    prospective=stage == "forward", target=lengths[stage])
        for row in rows:
            observations += 1
            reasons.update(row["reasons"])
            usable += "results" in row
            if row["first_delay"] is not None:
                diagnostic += 1
                late += row["first_delay"] >= 5
            if parse_utc(row["open"]) + PERIOD > cutoff:
                day[0] += 1
                day[1] += "results" in row
                if stage == "forward" and "results" in row:
                    daily_net.append(gain(row["results"]["100"]))
            for k, v in row.get("audit", {}).items():
                if isinstance(v, (float, int)):
                    peak[k] = max(peak.get(k, 0), v)
    result.update(processed=observations, usable=usable, excluded=dict(reasons), late=late,
                  diagnosed=diagnostic, peak=peak, day=day, daily_net=sum(daily_net) if daily_net else None)
    return result
