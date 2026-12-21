"""Paired validation on fixed 24-hour blocks. No discovery ranks or optional stopping."""
from collections import Counter, defaultdict
from decimal import Decimal as D
from math import ceil, comb, log2
from statistics import stdev

from .design import FORWARD


def gain(result):
    return sum((D(e.get("net") or 0) for e in result["events"]), D(0))


def summarize(rows, name):
    net = peak = drop = fees = committed = reserve = D(0)
    trades = losing = streak = 0
    counts = Counter()
    wallet = None
    observed = 0
    spreads, depths = [], []
    for row in rows:
        if name not in row.get("results", {}):
            losing = 0
            continue
        observed += 1
        result = row["results"][name]
        wallet = result["wallet"]
        delta = gain(result)
        net += delta
        peak = max(peak, net)
        drop = max(drop, peak - net)
        losing = losing + 1 if delta < 0 else 0
        streak = max(streak, losing)
        for e in result["events"]:
            trades += D(e.get("qty", 0)) > 0
            fees += D(e.get("fee", 0))
            committed += D(e.get("cost", 0))
            reserve = max(reserve, D(e["reserved"]))
            if e["spread"] is not None:
                spreads.append(D(e["spread"]))
            if e["depth"] is not None:
                depths.append(D(e["depth"]))
            counts["state_" + e["state"]] += 1
            for key in ("partial", "cancelled", "orders", "busy", "changed"):
                counts[key] += int(e[key])
    if not wallet:
        return None
    available = sum(map(D, wallet["slots"]))
    equity = available + D(wallet["idle"])
    if equity != D(wallet["starting"]) + D(wallet["flows"]) + net:
        raise ValueError("Wallet does not reconcile")
    return dict(observed=observed, net=net, trades=trades, drawdown=drop, loss_streak=streak, fees=fees, counts=dict(counts),
                committed=committed, peak_reserved=reserve, available=available, idle=wallet["idle"],
                flows=wallet["flows"], equity=equity, actions=wallet["applied"], starting=wallet["starting"],
                max_spread=max(spreads, default=None), min_depth=min(depths, default=None))


def sign_test(days):
    # Exact one-sided sign test conditional on untied, independent, equally likely signs.
    n = sum(d != 0 for d in days)
    wins = sum(d > 0 for d in days)
    return dict(wins=wins, untied=n, p=sum(comb(n, k) for k in range(wins, n + 1)) / 2 ** n)


def validation(rows, alpha, *, prospective, target=FORWARD):
    clean = [r for r in rows if "results" in r]
    report = dict(target=target, min_untied=max(10, ceil(log2(2 / alpha))),
                  rounds=len(rows), clean=len(clean), verdict="Insufficient evidence",
                  excluded=dict(Counter(reason for r in rows for reason in r["reasons"])))
    if not prospective:
        report["verdict"] = "Historical check only"
    elif len(rows) < target:
        report["verdict"] = "Provisional · collecting new rounds"
    if not clean:
        return report
    names = sorted({k for r in clean for k in (*r["results"], *r.get("arm_exclusions", {}))})
    arms = report["arms"] = {k: summarize(rows, k) for k in names}
    primary, fixed = arms["100"], arms["benchmark"]
    daily, vs_cash = defaultdict(int), defaultdict(int)
    regimes = defaultdict(list)
    for i, row in enumerate(rows):
        if "results" not in row:
            continue
        value = gain(row["results"]["100"])
        difference = value - gain(row["results"]["benchmark"])
        daily[i // 96] += difference
        vs_cash[i // 96] += value
        # Predetermined UTC time strata. No hindsight grouping by winning trade.
        regimes[int(row["open"][11:13]) // 6 * 6].append(difference)
    report.update(delta=primary["net"] - fixed["net"],
                  regimes={k: dict(n=len(v), delta=sum(v)) for k, v in regimes.items()},
                  day_sd=round(stdev(daily.values()), 4) if len(daily) > 1 else None)
    if (prospective and len(rows) == target and len(clean) >= target * .90 and
          min(primary["trades"], fixed["trades"]) >= 50 and len(daily) == target // 96):
        fixed_test, cash_test = sign_test(daily.values()), sign_test(vs_cash.values())
        report.update(vs_fixed=fixed_test, vs_cash=cash_test, cutoff=alpha / 2)
        if min(fixed_test["untied"], cash_test["untied"]) < report["min_untied"]:
            return report
        if not arms.get("stress") or arms["stress"]["observed"] != len(clean):
            return report
        if (max(fixed_test["p"], cash_test["p"]) <= alpha / 2 and
                primary["net"] > max(0, fixed["net"]) and arms["stress"]["net"] > 0):
            report["verdict"] = "Paper signal only · repeat independently"
        else:
            report["verdict"] = "Rejected · no demonstrated advantage"
    return report
