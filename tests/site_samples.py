"""Made-up reports for the website previews. Nothing here is a real result."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json
from math import erf, sqrt
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from kalshi_btc_lab.lab_plan import PERIOD, RULES, atomic, boundary, catalog, freeze
from kalshi_btc_lab.lab_worker import Session
from kalshi_btc_lab.quiet import RECIPES, Account
from kalshi_btc_lab.economics import net_buy_cost
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.quiet_trials import TRIALS, TrialAccount
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from kalshi_btc_lab.favorites.execution import View
from kalshi_btc_lab.favorites.recipes import RECIPES as FAVORITES
from kalshi_btc_lab.favorites.report import detail, score
from kalshi_btc_lab.value.execution import attempt
from kalshi_btc_lab.value.facts import CHECKS, REASONS, Facts, blend, fee
from kalshi_btc_lab.value.ledger import Ledger
from kalshi_btc_lab.value.recipes import MINUTES, RECIPES as VALUE, to_buy
from kalshi_btc_lab.value.report import Publisher
from site_recorder import SWING, Bitcoin


def two(value):
    return format(D(value).quantize(D(".01")), "f")


def ticker(close):
    return f"KXBTC15M-{close.strftime('%y%b%d%H%M').upper()}-{close.minute:02d}"


def practice(data, now, dice):
    """The four always-on accounts, shaped by the real scoreboards and filled with invented totals."""
    def invent(row):
        r = Random(row["key"])
        trades = r.randint(18, 64)
        nets = [D(r.choice([3, 3, 3, 4, 2, -9, -14])) for _ in range(trades)]
        net = sum(nets, D(0))
        fees = D(trades) * D(".61")
        reasons = ["market_settlement"] if row["hold"] else ["target_3pct", "time_deadline"]
        recent = [dict(closed=utc_iso(now - timedelta(minutes=25 + 47 * i)), side=r.choice(["yes", "no"]), size="100",
                       cost="94.00", reason=r.choice(reasons), net=two(n), fees=".61") for i, n in enumerate(reversed(nets[-10:]))]
        row.update(state=r.choice(["watching", "closed", "holding", "waiting"]), cash=two(D(row["start"]) + net), available=two(D(row["start"]) + net),
                   attempts=trades + 5, unfilled=5, trades=trades, wins=sum(n > 0 for n in nets), losses=sum(n < 0 for n in nets),
                   days=3, net=two(net), fees=two(fees), drawdown=two(abs(min(nets)) * 2), recent=recent, cash_skips=r.randint(0, 3))
        return row

    with TemporaryDirectory() as folder:
        store = OperationalStore(Path(folder) / "shape.sqlite3")
        since = now - timedelta(days=3)
        first = [invent(Account(r, store, since).scoreboard()) for r in RECIPES]
        rest = [invent(TrialAccount(r, store, since).scoreboard()) for r in TRIALS]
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
    atomic(data / "comparisons/results.json", dict(base, accounts=rest))
    windows = {"6": 2, "24": 8, "168": 10}
    recent = {row["key"]: {h: dict(count=n, net=two(sum(D(t["net"]) for t in row["recent"][:n])), known=True) for h, n in windows.items()} for row in (*first, *rest)}
    return dict(at=utc_iso(now), through=utc_iso(boundary(now)), rows=recent)


def fair_run(home, now, *, finished, days, slots, created):
    """One saved Fair test. The wallets and tables come from the real worker."""
    plan = freeze(dict(budget="100.00", size=5, cap="12.00", slots=slots, days=days, baseline="no_stop", challenger="settle"), created)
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


def before_the_update(folder, *, old="no_stop", gone="lower_settle"):
    """Make a finished test look like one from an older version, with a recipe that the app no longer has."""
    for path in folder.rglob("*.json"):
        path.write_text(path.read_text().replace(f'"{old}"', f'"{gone}"'))
        if path.stem == old:
            path.rename(path.with_stem(gone))


def fair(data, now):
    home = data / "fair-home"
    for name in ("report", "inbox"):
        (home / name).mkdir(parents=True)
    for link, name in (("lab", "report"), ("lab-inbox", "inbox")):
        (data / link).symlink_to(home / name)
    one = [dict(key="settle", cash="100.00", size=5)]
    four = [dict(key=k, cash="25.00", size=3) for k in ("settle", "no_stop", "hold", "later_hold")]
    old, _ = fair_run(home, now, finished=True, days=7, slots=four, created=now - timedelta(days=9))
    day, status = fair_run(home, now, finished=True, days=1, slots=one, created=now - timedelta(days=2))
    # The oldest one was played before the recipes changed.
    last, _ = fair_run(home, now - timedelta(days=9), finished=True, days=1, slots=four[:2], created=now - timedelta(days=12))
    saved = home / "report" / last["id"]
    before_the_update(saved)
    last = json.loads((saved / "plan.json").read_text())
    atomic(home / "report/status.json", dict(status, at=utc_iso(now), rules=RULES, runs=[day, old, last], catalog=catalog()))
    atomic(home / "inbox/plan.json", day)


def favorites(data, now):
    """The five-minute favorites. Their games are invented. The totals and balance lines follow from those games."""
    price = D(".93")
    for mode, games in (("history", 150), ("forward", 60)):
        folder, board, first = data / "favorites" / mode, [], boundary(now) - games * PERIOD
        folder.mkdir(parents=True)
        for r in FAVORITES:
            cash, entries = D(100), []
            for number in range(games):
                dice, opened = Random(f"{mode}{number}"), first + number * PERIOD
                gap, side, won = dice.randint(20, 420), dice.choice(("yes", "no")), dice.random() < .97
                if gap < r.gap:
                    continue
                closed, budget = opened + PERIOD, two(cash * r.percent / 100)
                entry = dict(dict.fromkeys(("limit_price", "requested", "quantity", "cost", "fees", "payout", "settled", "fills")), ticker=ticker(closed), opened=utc_iso(opened),
                             closed=utc_iso(closed), side=side, budget=budget, signal=json.dumps(dict(price=str(87000 + (gap if side == "yes" else -gap)), strike="87000", gap=str(gap))))
                count = int(D(budget) / net_buy_cost(price, D(1)))
                if number % 11 == 7 or not count:
                    entries.append(dict(entry, state="missed", reason="no_fill" if count else "budget_too_small"))
                    continue
                cost, payout = net_buy_cost(price, D(count)), D(count if won else 0)
                cash += payout - cost
                entries.append(dict(entry, state="settled", reason=None, limit_price=str(price), requested=str(count), quantity=str(count), cost=str(cost), fees=str(cost - price * count),
                                    payout=str(payout), settled=utc_iso(closed + timedelta(seconds=5))))
            board.append(score(r, entries, cash))
            atomic(folder / f"{r.key}.json", detail(r, entries, mode))
        atomic(folder.with_suffix(".json"), dict(
            mode=mode, state="Watching the current game", at=utc_iso(now), computed_at=utc_iso(now), boundary=utc_iso(first),
            recipes=board, next_cutoff=utc_iso(boundary(now) + timedelta(minutes=10)),
            coverage=dict(first=utc_iso(first), last=utc_iso(boundary(now)), expected=games + 20, missing=3, games=games + 17, evaluated=games,
                          unpriced=9, excluded=8, unpriced_reasons={"book_gap": 9}, excluded_reasons={"brti": 6, "strike": 2})))


def maker(data, now):
    (data / "maker").mkdir(parents=True)
    arm = lambda net, fees, filled, wins: dict(net=net, fees=fees, filled=filled, partial=1, wins=wins)
    both = dict(signals=40, compared=37, pending=1, excluded=2, now=arm("2.36", "1.12", 37, 35), wait=arm("2.81", "0.00", 29, 28), missed_wins=7, avoided_losses=1, delta="0.45")
    latest = dict(ticker=ticker(boundary(now)), side="yes", at=utc_iso(now - timedelta(minutes=20)), state="settled",
                  now=dict(qty="7", fee=".05", net=".31"), wait=dict(qty="0", fee="0.00", net="0.00"), reason="The waiting order never filled.")
    atomic(data / "maker/results.json", dict(
        mode="practice", as_of=utc_iso(now), started=utc_iso(now - timedelta(days=2)), state="ready", ticker=ticker(boundary(now) + PERIOD),
        rows=[dict(both, key="settle", name="Wait for the result", quantity=7, latest=latest)],
        totals=dict(both, rounds=37, mean="0.0122", exclusions={"Missing price data": 2})))


def believe(game, minute, past):
    """Invented facts about one minute. The app is a little too sure of the leader here, so some of its buys lose."""
    dice, second = Random(f"{game.ticker}{minute}"), 60 * minute - 1
    lead = game.path[second] - game.target
    side, lead = ("yes" if lead >= 0 else "no"), abs(lead)
    fair, chance = (.5 * (1 + erf(lead / (SWING * calm * sqrt(870 - second)) / sqrt(2))) for calm in (1, .82))
    mid = min(max(fair - max(0, dice.gauss(-.01, .035)), .5), .98)
    bid = D(int(100 * mid)) / 100
    ask = bid + D(".01")
    edge, cautious = (blend(float(mid), chance, share) - float(ask) - fee(float(ask)) for share in (.7, .85))
    discount = chance - float(ask) - fee(float(ask))
    value = minute <= 9 and D(".80") <= ask <= D(".985") and (edge >= .005 or discount >= .03)
    reasons = tuple(k for k in REASONS if (discount >= .07 if k == "big_discount" else dice.random() < .4))
    return Facts(minute=minute, side=side, bid=bid, ask=ask, mid=bid + D(".005"), index=game.path[second], strike=game.target, lead=round(lead, 2),
                 chance=round(chance, 4), second=round(min(chance + dice.gauss(0, .01), .999), 4), edge=round(edge, 4), cautious=round(cautious, 4), discount=round(discount, 4),
                 clock=1.0, weekend=game.opened.weekday() >= 5, tight=True, value=value, again=any(f.value and f.side == side for m, f in past.items() if m <= minute - 2),
                 reasons=reasons, checks=tuple(k for k in CHECKS if dice.random() < .55))


def standing(game, facts):
    """An invented order book with this price, thin enough that a big order fills only partly."""
    book = OrderBookState(game.ticker)
    own, other = [[str(facts.bid), "900"]], [[str(1 - facts.ask), "140"], [str(1 - facts.ask - D(".01")), "300"]]
    at = game.opened + timedelta(minutes=facts.minute)
    book.apply_ws_snapshot(dict(market_ticker=game.ticker, **{f"{facts.side}_dollars_fp": own, f"{'no' if facts.side == 'yes' else 'yes'}_dollars_fp": other}),
                           seq=1, received_at_utc=utc_iso(at))
    return View(book, D(1), None)


def value(data, now, games=240):
    """The seventeen cheap leaders. The games and beliefs are invented. The rules, wallets and reports are the real ones."""
    home = data / "value-home"
    (home / "report").mkdir(parents=True)
    (data / "value").symlink_to(home / "report")
    first = boundary(now) - games * PERIOD
    with closing(Ledger(home / "wallets.db", first, first)) as ledger:
        ledger.db.execute("PRAGMA synchronous=OFF")
        publisher = Publisher(ledger, home / "report")
        for number in range(games + 1):
            game, past = Bitcoin(first + number * PERIOD), {}
            market = dict(ticker=game.ticker, open_time=utc_iso(game.opened), close_time=utc_iso(game.close))
            if number % 40 == 17:
                continue  # The recorder was off.
            for minute in MINUTES:
                at = game.opened + timedelta(minutes=minute)
                if at > now:
                    break
                if Random(f"{game.ticker}{minute} seen").random() < .03:
                    ledger.record(game.ticker, game.opened, minute, at, reason="book_stale")
                    continue
                facts = past[minute] = believe(game, minute, past)
                wants = {r.key: share for r in VALUE if (share := r.wants(facts))}
                chosen = [(r, share) for r in VALUE if r.key in wants and (share := to_buy(r, wants[r.key], minute, facts.side, ledger.bought(r.key, game.ticker)))]
                # Now and then the price moves away before the order arrives.
                moved = replace(facts, ask=facts.ask + D(".02")) if facts.ask < D(".95") and Random(f"{game.ticker}{minute} moved").random() < .05 else facts
                ledger.record(game.ticker, game.opened, minute, at, facts=facts, entries=[
                    attempt(r, share, market, facts, at, ledger.cash[r.key], ledger.worth(r.key), standing(game, facts), standing(game, moved)) for r, share in chosen])
                if game.close > now:
                    publisher.tell(row=market, minute=minute, at=at, now=at, facts=facts, reason=None, wanted=wants)
            if game.close + timedelta(seconds=20) <= now:
                ledger.settle(game.ticker, game.result, game.close + timedelta(seconds=20))
        publisher.publish("Watching the current game", now)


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
    value(data, now)
    maker(data, now)
    failures(data, now)
    price_history(data, now)
