"""Discovery only. Solo fills form a screening approximation, never validation evidence."""
from collections import Counter
from decimal import Decimal as D

from ..time_utils import parse_utc
from .design import BASE, TRAIN, digest, proposals, signal_group, wallet


def screen_plan(plan, rows):
    state = wallet(plan, 100)
    cash = state["slots"]
    net = high = drawdown = D(0)
    buys = crowding = missed = 0
    for row in rows:
        if "results" not in row:
            continue
        attempts = []
        for i, (key, size) in enumerate(plan["slots"]):
            event = row["results"][f"{key}/{size}"]["events"][0]
            if event.get("at"):
                attempts.append((parse_utc(event["at"]), i, event))
        crowding += max(0, len(attempts) - 1)
        side = busy = None
        spent = D(0)
        for at, i, event in sorted(attempts):
            cost = D(event["cost"])
            need = max(cost, D(event["reserved"])) + D(".01") + event["size"] * D(".0001")
            if (need > cash[i] or spent + need > plan["cap"] or (side and side != event["side"])
                    or (busy and (at - busy).total_seconds() < .25)):
                missed += 1
                continue
            busy = at
            if cost:
                side = event["side"]
                buys += 1
                spent += cost
                gain = D(event["net"])
                cash[i] += gain
                net += gain
        high = max(high, net)
        drawdown = max(drawdown, high - net)
    entries = Counter(signal_group(k) for k, _ in plan["slots"])
    clones = sum(n - 1 for n in entries.values())
    score = net - drawdown - D(".05") * crowding - D(".25") * clones
    return dict(net=net, buys=buys, crowding=crowding, blocked=missed, similar=clones,
                drawdown=drawdown, score=score)


def search(rows, number):
    if len(rows) != TRAIN:
        raise ValueError("Training calendar incomplete")
    trials = {digest(p): p for p in proposals(number)}
    trials[digest(BASE)] = BASE
    history = []
    for stop in (TRAIN // 2, TRAIN * 3 // 4, TRAIN):
        ranking = []
        for key, plan in trials.items():
            metrics = screen_plan(plan, rows[:stop])
            ranking.append(dict(id=key, plan=plan, **metrics))
        ranking.sort(key=lambda r: (-r["score"], r["id"]))
        eligible = [r for r in ranking if r["buys"] >= 3 and r["plan"] != BASE]
        # Even an unprofitable challenger is a hypothesis, not an instruction to use it.
        winner = eligible[0] if eligible else None
        fold = dict(through=stop, observed=sum("results" in r for r in rows[:stop]),
                    ranking=ranking, winner=winner and winner["id"], cash_score=0)
        if winner and stop < TRAIN:
            test = rows[stop:stop + TRAIN // 4]
            fold["next_observed"] = sum("results" in r for r in test)
            if fold["next_observed"]:
                fold["next"] = screen_plan(winner["plan"], test)
        history.append(fold)
    if winner and fold["observed"] >= 24:
        return history, winner["plan"], "Highest discovery score" if winner["score"] > 0 else "Below cash after penalties"
    # A fixed comparison keeps collecting while the training sample is sparse.
    return history, dict(slots=[["lower_settle", 7]], cap=7, allocation=100), "Insufficient training data · preset comparison"
