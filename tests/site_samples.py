"""Made-up reports for the website previews. Nothing here is a real result."""
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from kalshi_btc_lab.lab_plan import PERIOD, RULES, atomic, boundary, catalog, freeze
from kalshi_btc_lab.lab_worker import Session
from kalshi_btc_lab.quiet import RECIPES, Account
from kalshi_btc_lab.quiet_trials import EXECUTION_TRIALS, TRIALS, TrialAccount, comparison
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from kalshi_btc_lab.favorites.recipes import RECIPES as FAVORITES


def two(value):
    return format(D(value).quantize(D(".01")), "f")


def ticker(close):
    return f"KXBTC15M-{close.strftime('%y%b%d%H%M').upper()}-{close.minute:02d}"


def practice(data, now, dice):
    """The 37 always-on accounts, shaped by the real scoreboards and filled with invented totals."""
    def invent(row, seed):
        r = Random(seed)
        size = int(row.get("quantity", 100))
        trades = r.randint(18, 64)
        nets = [D(r.choice([3, 3, 3, 4, 2, -9, -14])) * size / 100 for _ in range(trades)]
        net = sum(nets, D(0))
        fees = D(trades) * size * D(".0061")
        recent = [dict(closed=utc_iso(now - timedelta(minutes=25 + 47 * i)), side=r.choice(["yes", "no"]), size=str(size),
                       cost=two(D(".94") * size), reason=r.choice(["target_3pct", "market_settlement", "loss_stop", "time_deadline"]),
                       net=two(n), fees=two(D(".0061") * size)) for i, n in enumerate(reversed(nets[-10:]))]
        row.update(state=r.choice(["watching", "closed", "holding", "waiting"]), cash=two(D(row["start"]) + net), available=two(D(row["start"]) + net),
                   attempts=trades + 5, unfilled=5, trades=trades, wins=sum(n > 0 for n in nets), losses=sum(n < 0 for n in nets),
                   days=3, net=two(net), fees=two(fees), drawdown=two(abs(min(nets)) * 2), recent=recent, cash_skips=r.randint(0, 3))
        if "worst" in row:
            row.update(worst=two(min(nets)), hits=None if row["target"] is None else row["wins"])
        if row.get("immediate"):
            row["recheck_skips"] = r.randint(1, 9)
        return row

    with TemporaryDirectory() as folder:
        store = OperationalStore(Path(folder) / "shape.sqlite3")
        since = now - timedelta(days=3)
        first = [invent(Account(r, store, since).scoreboard(), r.key) for r in RECIPES]
        accounts = [TrialAccount(r, store, since) for r in (*TRIALS, *EXECUTION_TRIALS)]
        rest = [invent(row, row["key"]) for row in comparison(accounts)]
        store.close()
    current = ticker(boundary(now) + PERIOD)
    quality = dict(since=utc_iso(now - timedelta(days=3)), samples=1850, gaps=0, delayed=2, reconnects=0, longest_pause=1.2,
                   partial=False, recent_rounds=96, affected=31, recent_pause=22.4)
    base = dict(mode="practice", as_of=utc_iso(now), ticker=current, last_quote=utc_iso(now), samples=1850, gaps=0, quality=quality)
    for name in ("quiet", "comparisons"):
        (data / name).mkdir(parents=True, exist_ok=True)
    for name in ("quiet/results.json", "recipe-tests/report/accounts.json"):  # The second is the copy the website reads.
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        atomic(data / name, dict(base, accounts=first))
    atomic(data / "comparisons/results.json", dict(base, execution_version=2, accounts=rest[:len(TRIALS)], execution=rest[len(TRIALS):]))
    windows = {"6": 2, "24": 8, "168": 10}
    recent = {row["key"]: {h: dict(count=n, net=two(sum(D(t["net"]) for t in row["recent"][:n])), known=True) for h, n in windows.items()} for row in (*first, *rest)}
    return dict(at=utc_iso(now), through=utc_iso(boundary(now)), rows=recent)


def fair_run(home, now, *, finished, days, slots, created):
    """One saved Fair test. The wallets and tables come from the real worker."""
    plan = freeze(dict(budget="100.00", size=5, cap="12.00", slots=slots, days=days, baseline="goal_3", challenger="settle"), created)
    if finished:
        plan["end"] = utc_iso(boundary(now) - 4 * PERIOD)
        plan["start"] = utc_iso(parse_utc(plan["end"]) - timedelta(days=days))
    session = Session(home, plan, parse_utc(plan["start"]))
    through = min(parse_utc(plan["end"]), boundary(now))
    rounds = min(700, max(0, (through - parse_utc(plan["start"])) // PERIOD))
    for account in session.accounts:
        r = Random(plan["start"] + account.key)
        good = r.uniform(.93, .985)
        for i in range(rounds):
            close = through - i * PERIOD
            pick = r.random()
            if pick > .55:
                session.events[account.key][ticker(close)] = dict(state=r.choice(["skip"] * 6 + ["cash", "cap", "goal"]), signal=None, end=utc_iso(close), gap=i % 9 == 4)
                continue
            won = r.random() < good
            session.events[account.key][ticker(close)] = dict(
                end=utc_iso(close), state="closed", side=r.choice(["yes", "no"]), qty="5", cost="4.72", fee=".02", price=".94", limit=".94",
                filled=utc_iso(close - timedelta(minutes=6)), received="5.00" if won else "3.60", reason="market_settlement",
                at=utc_iso(close - timedelta(minutes=6)), closed=utc_iso(close), net=".28" if won else "-1.12", gap=i % 9 == 4)
        session.dirty.add(account.key)
    session.publish(through, finished, now, parse_utc(plan["end"]))
    status = session.status()
    session.close()
    return plan, status


def fair(data, now):
    home = data / "fair-home"
    for name in ("report", "inbox"):
        (home / name).mkdir(parents=True)
    for link, name in (("lab", "report"), ("lab-inbox", "inbox")):
        (data / link).symlink_to(home / name)
    one = [dict(key="settle", cash="100.00", size=5)]
    four = [dict(key=k, cash="25.00", size=3) for k in ("settle", "goal_3", "lower_3", "stop_only")]
    old, _ = fair_run(home, now, finished=True, days=7, slots=four, created=now - timedelta(days=9))
    day, status = fair_run(home, now, finished=True, days=1, slots=one, created=now - timedelta(days=2))
    atomic(home / "report/status.json", dict(status, at=utc_iso(now), rules=RULES, runs=[day, old], catalog=catalog()))
    atomic(home / "inbox/plan.json", day)


def favorites(data, now):
    for mode, games in (("history", 150), ("forward", 41)):
        folder = data / "favorites" / mode
        folder.mkdir(parents=True)
        rows = []
        for r in FAVORITES:
            dice = Random(mode + r.key)
            n = max(3, int(games * (.62 - r.gap / 600)))
            wins = round(n * dice.uniform(.9, .99))
            net = D(wins) * r.percent / 60 - D(n - wins) * r.percent * D(".7")
            net = max(D("-99.40"), net)
            rows.append(dict(
                key=r.key, name=r.name, gap=r.gap, percent=r.percent, start="100.0000", balance=two(100 + net), available=two(100 + net), at_risk="0.0000",
                net=two(net), roi_percent=float(net), settled=n, wins=wins, losses=n - wins, win_rate_percent=round(100 * wins / n, 2),
                average_win="1.10", average_loss=two(-D(r.percent) * D(".7")), largest_loss=two(-D(r.percent)), max_drawdown=two(D(r.percent) * D("1.4")),
                max_drawdown_percent=round(r.percent * 1.4, 2), fees=two(D(n) * D(".04")), qualified=n + 4, entered=n, open=0, partial=1, missed=4,
                missed_reasons={"no_fill": 3, "book_gap": 1}, budget_too_small=0, bankrupt=False, bankrupt_since=None,
                status="budget_too_small" if net < -99 else "active"))
            last = [dict(ticker=ticker(boundary(now) - i * PERIOD), opened=utc_iso(boundary(now) - (i + 1) * PERIOD), closed=utc_iso(boundary(now) - i * PERIOD),
                         state="missed" if i == 2 else "settled", reason="no_fill" if i == 2 else None, side="yes" if i % 3 else "no", budget="25.0000",
                         limit_price=None if i == 2 else "0.93", requested="20", quantity=None if i == 2 else "20", cost=None if i == 2 else "18.6912", fees=None if i == 2 else ".0912",
                         payout=None if i == 2 else "20", settled=utc_iso(boundary(now) - i * PERIOD + timedelta(seconds=5)), net=None if i == 2 else "1.3088",
                         price="87200.10", strike="87000.00", gap="200.10", fills=[]) for i in range(n + 4)]
            atomic(folder / f"{r.key}.json", dict(mode=mode, key=r.key, name=r.name, start="100.0000", total=n + 4, rows=last,
                                                  curve=[[utc_iso(now - timedelta(hours=20 - k)), two(100 + net * k / 20)] for k in range(21)]))
        atomic(folder.with_suffix(".json"), dict(
            mode=mode, state="Watching the current game", at=utc_iso(now), computed_at=utc_iso(now), boundary=utc_iso(boundary(now) - timedelta(hours=11)),
            recipes=rows, next_cutoff=utc_iso(boundary(now) + timedelta(minutes=10)),
            coverage=dict(first=utc_iso(now - timedelta(days=2)), last=utc_iso(boundary(now)), expected=games + 20, missing=3, games=games + 17, evaluated=games,
                          unpriced=9, excluded=8, unpriced_reasons={"book_gap": 9}, excluded_reasons={"brti": 6, "strike": 2})))


def maker(data, now):
    (data / "maker").mkdir(parents=True)
    arm = lambda net, fees, filled, wins: dict(net=net, fees=fees, filled=filled, partial=1, wins=wins)
    rows = [dict(key=k, name=n, quantity=q, signals=s, compared=s - 3, pending=1, excluded=2, now=arm(a, "1.12", s - 3, s - 5), wait=arm(b, "0.00", s - 11, s - 12),
                 missed_wins=7, avoided_losses=1, delta=two(D(b) - D(a)),
                 latest=dict(ticker=ticker(boundary(now)), side="yes", at=utc_iso(now - timedelta(minutes=20)), state="settled",
                             now=dict(qty=str(q), fee=".05", net=".31"), wait=dict(qty="0", fee="0.00", net="0.00"), reason="The waiting order never filled."))
            for k, n, q, s, a, b in (("settle", "Wait for the result", 7, 40, "3.20", "2.45"), ("lower_settle", "Lower price · Wait for the result", 3, 22, "-0.84", "0.36"))]
    total = dict(signals=62, compared=56, pending=2, excluded=4, now=arm("2.36", "2.24", 56, 52), wait=arm("2.81", "0.00", 40, 38), delta="0.45", missed_wins=14,
                 avoided_losses=2, rounds=51, mean="0.0088", exclusions={"Missing price data": 4})
    atomic(data / "maker/results.json", dict(mode="practice", as_of=utc_iso(now), started=utc_iso(now - timedelta(days=2)), state="ready",
                                             ticker=ticker(boundary(now) + PERIOD), rows=rows, totals=total))


def failures(data, now):
    (data / "discovery").mkdir(parents=True, exist_ok=True)
    end = boundary(now)
    codes = [("late_first_book", 5.8), ("other_pause", .4), (None, None), ("one_reader", None), ("unknown", None), ("other_unmeasured", None)]
    rounds = []
    for i in range(14):
        cause, first = codes[i % len(codes)]
        both = cause in ("late_first_book", "other_pause", "unknown")
        def reader(name, bad, code="pause"):
            pause = 7.25 + i if bad and code == "pause" else None if code == "missing" and bad else 1.1
            return dict(reader=name, issues=[code] if bad else [], pause=pause, samples=1700, gaps=2 if code == "gap" and bad else 0, delayed=1, reconnects=0)
        if cause is None:
            pair = [reader("quiet", True, "gap"), reader("trials", False)]
        elif cause == "other_unmeasured":
            pair = [reader("quiet", True), reader("trials", True, "missing")]
        else:
            pair = [reader("quiet", True), reader("trials", both)]
        close = end - (i * 5 + 1) * PERIOD
        rounds.append(dict(open=utc_iso(close - PERIOD), close=utc_iso(close), market=True, cause=cause, first_book=first, readers=pair))
    atomic(data / "discovery/rounds.json", dict(state="ready", missing=[], awaiting=False, at=utc_iso(now), start=utc_iso(end - 96 * PERIOD), end=utc_iso(end),
                                                count=96, clean=82, failed=14, limit=5, rounds=rounds))


def price_history(data, now):
    (data / "price-history").mkdir(parents=True)
    atomic(data / "price-history/status.json", dict(at=utc_iso(now), state="Working through older recordings", saved=1204, waiting=96,
                                                    newest=utc_iso(boundary(now) - PERIOD), oldest=utc_iso(boundary(now) - 1204 * PERIOD)))


def legacy(data, now):
    """Everything the current services publish, except the research briefing and analysts."""
    dice = Random(1221)
    data.mkdir(parents=True, exist_ok=True)
    recent = practice(data, now, dice)
    fair(data, now)
    atomic(data / "lab/recent.json", recent)
    favorites(data, now)
    maker(data, now)
    failures(data, now)
    price_history(data, now)
