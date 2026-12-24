"""Price history from finished recordings. Every price is invented.

The numbers are checked against a second calculation in this file. It is slow and simple on purpose: for each moment it goes
through the whole list again and leaves out everything that was received later.
"""
from contextlib import closing
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import gzip
import json
import os
from pathlib import Path
import random
import shutil
import signal
import sqlite3
from statistics import stdev
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from kalshi_btc_lab.economics import walk_book_to_buy
from kalshi_btc_lab.favorites import source
from kalshi_btc_lab.lab_plan import PERIOD, boundary
from kalshi_btc_lab.price_history.game import build
from kalshi_btc_lab.price_history.worker import Worker
from kalshi_btc_lab.time_utils import parse_utc, utc_iso, utc_now
from price_history_recorder import BOOK, INDEX, REST_BOOK, REST_TRADES, TRADES, Story, World
from test_start_reader import FALSE_ALARMS, RECORDER

ROOT = Path(__file__).parents[1]
# For a program of its own: the computer that runs the tests can have a small disk.
ROOMY = "import shutil, types; shutil.disk_usage = lambda path: types.SimpleNamespace(free=2**40)"
OPEN = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
MOMENTS = list(range(0, 901, 30))
SIDES, ORDERS = ("up", "down"), (1, 10, 50, 100)
FROM_TARGET = ("target", "target_received_at", "gap", "gap_abs", "gap_percent", "seconds_up", "seconds_down", "crossings", "settle_gap")
QUOTED = ("up_buy", "up_sell", "down_buy", "down_sell", "up_buy_size", "up_sell_size", "down_buy_size", "down_sell_size", "spread",
          "up_odds_quote", "down_odds_quote", *(f"{s}_depth_{c}c" for s in SIDES for c in (1, 5, 10)),
          *(f"{s}_{what}_{n}" for s in SIDES for what in ("fill", "slippage", "fee") for n in ORDERS))
TRADED = ("last_trade", "last_trade_at", "up_odds_trade", "down_odds_trade",
          *(f"{what}_{s}s" for s in (30, 60) for what in ("trades", "contracts", "up_contracts", "down_contracts")))
TIMES = ("at", "target_received_at", "price_at", "price_received_at", "quote_at", "quote_received_at", "last_trade_at")
SAMPLE = {"ticker", "elapsed", "left", *TIMES, *FROM_TARGET, *QUOTED, *TRADED, "price", "price_age", "average_60s", "average_60s_count",
          "settle_average", "settle_count", "high", "low", "price_change_30s", "price_change_60s", "volatility_60s", "quotes", "quote_age",
          "quote_changes_30s", "quote_changes_60s", "pause_so_far", "breaks_so_far", "reconnects_so_far", "late_so_far"}
GAME = {"open", "close", "ticker", "state", "version", "made_at", "strike_type", "target", "target_known_at", "target_known_after", "first_quote_after",
        "longest_pause", "breaks", "reconnects", "late_updates", "updates", "quote_changes", "index_updates", "longest_index_pause", "trades",
        "contracts", "readers", "readers_clean", "readers_reasons"}


# The second calculation

def book_until(game, second):
    """Every good quote up to a moment, a None where the book was lost, and what went wrong during the game."""
    found, count = [], dict(breaks=0, reconnects=0, late=0)
    offers = who = last = fee = None
    for e in game.of(BOOK):
        if e.second > second:
            break
        body, extra, inside = e.body, e.extra, e.second >= 0
        now = (e.session, body["sid"], extra["l2_clear_gen"])
        refused = extra.get("sid_seq_rejected") or extra.get("batch_post_degraded") or not extra["ticker_active"]
        if body["type"] == "orderbook_snapshot" and not refused:
            if who and now != who:
                count["reconnects"] += inside
                found.append(None)
            offers = {s: {D(p): D(q) for p, q in body["msg"][f"{s}_dollars_fp"]} for s in ("yes", "no")}
            who, fee = now, None
        elif offers and (refused or now != who or body["seq"] != last + 1):
            offers = None
            count["breaks"] += inside
            found.append(None)
        elif offers:
            side, price = offers[body["msg"]["side"]], D(body["msg"]["price_dollars"])
            side[price] = side.get(price, D(0)) + D(body["msg"]["delta_fp"])
            if not side[price]:
                del side[price]
        last = body["seq"]
        if not offers or not extra["batch_eval_boundary"]:
            continue
        if "eval_fee_confirmed" in extra:
            fee = extra["eval_fee_multiplier"] if extra["eval_fee_confirmed"] else None
        if offers["yes"] and offers["no"] and max(offers["yes"]) + max(offers["no"]) > 1:
            continue
        sent = body.get("sending_ts_ms") or body["msg"]["ts_ms"]
        lag = round(e.second * 1000) - (sent - game.ms(0))
        if not -250 <= lag <= 1500:
            count["late"] += lag > 1500 and inside
            continue
        found.append(dict(second=e.second, sent=sent, fee=fee, bids={s: dict(b) for s, b in offers.items()}))
    return found, count


def prices(quote):
    """What Up and Down cost to buy and to sell, in cents."""
    yes, no = (max(quote["bids"][s], default=None) for s in ("yes", "no"))
    cents = lambda p: None if p is None else float(p * 100)
    other = lambda p: None if p is None else float(100 - p * 100)
    return other(no), cents(yes), other(yes), cents(no)


def trades_until(game, second):
    """Every trade once, from the first time that it was received. Private blocks do not count."""
    known = {}
    for e in game.events:
        for t in ([e.body["msg"]] if e.stream == TRADES else e.body["trades"] if e.stream == REST_TRADES else ()):
            made = t["ts_ms"] if e.stream == TRADES else round(parse_utc(t["created_time"]).timestamp() * 1000)
            row = (e.second, (made - game.ms(0)) / 1000, float(t["yes_price_dollars"]) * 100, float(t["count_fp"]), t["taker_side"] == "yes", t["is_block_trade"])
            known[t["trade_id"]] = min(known.get(t["trade_id"], row), row)
    return sorted((t for t in known.values() if t[0] <= second and not t[5]), key=lambda t: (t[1], t[0]))


def index_until(game, second):
    """Index prices received by a moment, by the index's own clock. One that comes after a newer or equal one does not count."""
    found = {}
    for e in game.of(INDEX):
        data = json.loads(e.body["msg"]["data"])
        own = (data["time"] - game.ms(0)) / 1000
        if e.second <= second and own <= second and own > max(found, default=-999):
            found[own] = (e.second, float(data["value"]), e.body["msg"])
    return found


def expected(game, second):
    row = dict.fromkeys(SAMPLE) | dict(ticker=game.ticker, elapsed=second, left=900 - second, at=game.at(second))
    # The price to beat
    for e in game.of(REST_BOOK):
        if e.second <= second and (strike := e.body["market_floor_strike"]) and strike != row["target"]:
            row.update(target=strike, target_received_at=game.at(e.second))
    # Bitcoin
    index = index_until(game, second)
    newest = max(index, default=None)
    if newest is not None and second - newest < 5:
        received, price, msg = index[newest]
        row.update(price=price, price_at=game.at(newest), price_received_at=game.at(received), price_age=second - newest,
                   average_60s=float(msg["avg_60s_data"]["value"]), average_60s_count=msg["avg_60s_data"]["window_size"])
        if newest > 840 and (final := msg.get("last_60s_windowed_average_15min")):
            row.update(settle_average=float(final["value"]), settle_count=final["window_size"])
        for back in (30, 60):
            before = max((s for s in index if s <= newest - back), default=None)
            if before is not None and newest - back - before < 5:
                row[f"price_change_{back}s"] = price - index[before][1]
        changes = [index[s][1] - index[s - 1][1] for s in index if s - 1 >= newest - 60 and s - 1 in index]
        if len(changes) >= 50:
            row["volatility_60s"] = stdev(changes)
    path = [index[s][1] for s in sorted(index) if s >= 0]
    if path:
        row.update(high=max(path), low=min(path))
    if row["target"]:
        up, spent = [p >= row["target"] for p in path], {True: 0, False: 0}
        ticks = sorted((received, own, price) for own, (received, price, _) in index.items())
        for tick, following in zip(ticks, [*ticks[1:], (second,)]):
            spent[tick[2] >= row["target"]] += max(0, min(following[0], tick[1] + 5, second) - max(tick[0], 0))
        row.update(seconds_up=spent[True], seconds_down=spent[False], crossings=sum(a != b for a, b in zip(up, up[1:])))
        if row["price"]:
            gap = row["price"] - row["target"]
            row.update(gap=gap, gap_abs=abs(gap), gap_percent=100 * gap / row["target"])
        if row["settle_average"]:
            row["settle_gap"] = row["settle_average"] - row["target"]
    # Offers
    found, count = book_until(game, second)
    good = [q for q in found if q]
    row.update({f"{k}_so_far": v for k, v in count.items()})
    marks = [0, *(q["second"] for q in good if q["second"] >= 0), second]
    row["pause_so_far"] = max(b - a for a, b in zip(marks, marks[1:]))
    row["quotes"] = "missing"
    if found and found[-1] and second - found[-1]["second"] < 5:
        row.update(offers(found[-1]), quote_at=found[-1]["sent"], quote_received_at=game.at(found[-1]["second"]), quote_age=second - found[-1]["second"])
    for back in (30, 60):
        row[f"quote_changes_{back}s"] = sum(b["second"] > second - back and prices(a) != prices(b) for a, b in zip(good, good[1:]))
    # Trades
    trades = trades_until(game, second)
    if trades:
        row.update(last_trade=trades[-1][2], last_trade_at=game.at(trades[-1][1]), up_odds_trade=trades[-1][2], down_odds_trade=100 - trades[-1][2])
    for back in (30, 60):
        recent = [t for t in trades if t[1] > second - back]
        row.update({f"trades_{back}s": len(recent), f"contracts_{back}s": sum(t[3] for t in recent),
                    f"up_contracts_{back}s": sum(t[3] for t in recent if t[4]), f"down_contracts_{back}s": sum(t[3] for t in recent if not t[4])})
    return row


def offers(quote):
    bids = quote["bids"]
    row = dict(quotes="ok" if bids["yes"] and bids["no"] else "one_sided" if bids["yes"] or bids["no"] else "empty")
    row.update(zip(("up_buy", "up_sell", "down_buy", "down_sell"), prices(quote)))
    for side, own, other in (("up", "yes", "no"), ("down", "no", "yes")):
        if bids[own]:
            row[f"{side}_sell_size"] = float(bids[own][max(bids[own])])
        asks = sorted((1 - p, q) for p, q in bids[other].items())
        for cents in (1, 5, 10):
            row[f"{side}_depth_{cents}c"] = float(sum(q for p, q in asks if p <= asks[0][0] + D(cents) / 100))
        if not asks:
            continue
        row[f"{side}_buy_size"] = float(asks[0][1])
        for n in ORDERS:
            left, paid = D(n), D(0)
            for p, q in asks:
                paid, left = paid + min(left, q) * p, left - min(left, q)
            if left:
                continue
            row[f"{side}_fill_{n}"], row[f"{side}_slippage_{n}"] = float(paid / n * 100), float((paid / n - asks[0][0]) * 100)
            if quote["fee"]:
                row[f"{side}_fee_{n}"] = float(walk_book_to_buy(asks, n, multiplier=quote["fee"]).total_fee_usd)
    if row["quotes"] == "ok":
        row.update(spread=row["up_buy"] - row["up_sell"], up_odds_quote=(row["up_buy"] + row["up_sell"]) / 2)
        row["down_odds_quote"] = 100 - row["up_odds_quote"]
    return row


# Comparing

def moment(value):
    """A time in any of the ways it can be written."""
    return value if value is None or isinstance(value, datetime) else parse_utc(value)


def same(name, got, want):
    if name in TIMES:
        return moment(got) == moment(want)
    if name in ("ticker", "quotes") or got is None or want is None:
        # Nothing for sale is 0 contracts, or nothing to say. Both are true.
        return got == want or "_depth_" in name and not got and not want
    return abs(float(got) - float(want)) <= (2e-5 if "_fee_" in name else .0011)


def compare(game, built):
    assert [s["elapsed"] for s in built.samples] == MOMENTS
    wrong = {}
    for s in built.samples:
        want = expected(game, s["elapsed"])
        for name in sorted(SAMPLE):
            if not same(name, s[name], want[name]):
                wrong.setdefault(name, []).append((s["elapsed"], s[name], want[name]))
    assert not wrong, "\n" + "\n".join(f"{name}: {len(rows)} wrong, first (second, got, wanted) {rows[0]}" for name, rows in wrong.items())


def at(built, second):
    return next(s for s in built.samples if s["elapsed"] == second)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "input")


def made(world, game, **options):
    world.play(game, **options)
    return build(world.root, source.game(world.root, game.ticker))


# One game

def test_a_normal_game_matches_the_second_calculation(world):
    game = Story(OPEN)
    built = made(world, game)
    compare(game, built)
    assert set(built.samples[0]) == SAMPLE and set(built.record) == GAME
    r, book, trades = built.record, [e for e in game.of(BOOK) if 0 <= e.second < 900], [t for t in trades_until(game, 9999) if t[1] < 900]
    assert (r["ticker"], r["state"], r["breaks"], r["reconnects"], r["late_updates"], r["strike_type"]) == (game.ticker, "clean", 0, 0, 0, "greater_or_equal")
    assert (moment(r["open"]), moment(r["close"]), float(r["target"]), r["made_at"]) == (game.opened, game.close, game.target, None)
    assert float(r["target_known_after"]) == pytest.approx(4.15) and moment(r["target_known_at"]) == game.at(4.15)
    good = [0, *(q["second"] for q in book_until(game, 900)[0] if q["second"] >= 0), 900]
    assert float(r["first_quote_after"]) == pytest.approx(good[1], abs=.0011)
    assert float(r["longest_pause"]) == pytest.approx(max(b - a for a, b in zip(good, good[1:])), abs=.0011)
    assert len(book) <= r["updates"] <= len(game.of(BOOK)) and 900 <= r["index_updates"] <= 973 and 1 < float(r["longest_index_pause"]) < 1.2
    assert (r["trades"], float(r["contracts"])) == (len(trades), pytest.approx(sum(t[3] for t in trades), abs=.01))
    assert (r["readers_clean"], json.loads(r["readers_reasons"])) == (1, [])
    assert set(json.loads(r["readers"])) == {"quiet", "trials"}


def number(value):
    return None if value in (None, "") else float(value)


def change_rows(rows):
    return [(moment(r[0]), r[1], *map(number, r[2:])) for r in rows]


def test_the_list_of_changes_says_the_same_as_the_samples(world):
    game = Story(OPEN)
    game.cut(403)
    last = game.of(BOOK)[-1].second
    game.rebuild(450)
    built = made(world, game)
    rows = change_rows(built.changes)
    assert rows[0][0] == game.opened and rows[-1][0] <= game.close
    assert all(a[0] < b[0] and a[1:] != b[1:] for a, b in zip(rows, rows[1:]))
    for s in built.samples:
        row = [r for r in rows if r[0] <= game.at(s["elapsed"])][-1]
        assert row[1:] == (s["quotes"], *(pytest.approx(number(s[k])) for k in ("up_buy", "up_sell", "down_buy", "down_sell", "last_trade")))
    gone = next(r for r in rows if r[1] == "missing")
    assert gone[0] == game.at(last + 5) and gone[2:6] == (None,) * 4
    assert next(r for r in rows if r[0] > gone[0] and r[1] == "ok")[0] == game.at(450)
    # Every change of a price has its own row, not only those near a sample.
    good = [q for q in book_until(game, 900)[0] if q and q["second"] > 0]
    moved = {game.at(b["second"]) for a, b in zip(good, good[1:]) if prices(a) != prices(b)}
    assert moved <= {r[0] for r in rows}


@pytest.mark.parametrize("target_at", [100.1, None])
def test_a_late_target_leaves_only_its_own_columns_empty(world, target_at):
    game = Story(OPEN, pace=1, target_at=target_at)
    built = made(world, game)
    compare(game, built)
    for s in built.samples:
        known = target_at is not None and s["elapsed"] >= 120
        assert all((s[k] is not None) == known for k in FROM_TARGET if k != "settle_gap") and s["quotes"] == "ok" and s["price"]
    assert built.record["target_known_after"] == (pytest.approx(100.15) if target_at else None)


def test_the_target_of_a_sample_is_the_one_known_by_then(world):
    """A price to beat that Kalshi corrected during the game."""
    game = Story(OPEN, pace=1)
    for e in game.of(REST_BOOK):
        if e.second > 301 and e.body["market_floor_strike"]:
            e.body["market_floor_strike"] = round(game.target + 7.5, 2)
    built = made(world, game)
    compare(game, built)
    assert [float(at(built, s)["target"]) for s in (300, 330)] == [game.target, round(game.target + 7.5, 2)]


def test_an_empty_side_has_no_price(world):
    game = Story(OPEN, pace=1)
    whole = game.ladder
    game.ladder = lambda s: whole(s) if s >= 560 else dict(yes={}, no={}) if s >= 500 else whole(s) | dict(yes={})
    game.cut(290)
    game.rebuild(290, 498)
    for second in range(500, 560, 3):  # An empty book that the recorder asks for again.
        game.events.append(game.snapshot(second))
    game.rebuild(560)
    built = made(world, game)
    compare(game, built)
    assert [at(built, s)["quotes"] for s in (270, 300, 480, 510, 540, 570)] == ["ok", "one_sided", "one_sided", "empty", "empty", "ok"]
    s = at(built, 330)
    assert s["up_buy"] and s["down_sell"] and all(s[k] is None for k in ("up_sell", "down_buy", "spread", "up_odds_quote", "down_odds_quote", "down_fill_1"))


@pytest.mark.parametrize("last,shown", [(295.0, False), (295.001, True)])
def test_a_quote_is_too_old_at_exactly_five_seconds(world, last, shown):
    game = Story(OPEN)
    game.pause(last, 301)
    built = made(world, game)
    compare(game, built)
    s = at(built, 300)
    assert (s["quotes"], s["up_buy"] is not None, s["quote_age"] is not None) == (("ok", True, True) if shown else ("missing", False, False))
    assert built.record["state"] == "gaps" and float(built.record["longest_pause"]) == pytest.approx(301 - last)


@pytest.mark.parametrize("end,state", [(300.499, "clean"), (300.5, "gaps")])
def test_a_pause_of_exactly_five_seconds_counts(world, end, state):
    game = Story(OPEN)
    game.pause(295.5, end)
    built = made(world, game)
    assert (built.record["state"], built.record["breaks"]) == (state, 0)
    assert float(built.record["longest_pause"]) == pytest.approx(end - 295.5)


def index_time(game, e):
    return json.loads(e.body["msg"]["data"])["time"] - game.ms(0)


@pytest.mark.parametrize("newer,shown", [(0, False), (1, True)])
def test_an_index_price_is_too_old_at_exactly_five_seconds(world, newer, shown):
    game = Story(OPEN, pace=1)
    game.events = [e for e in game.events if e.stream != INDEX or not 295_000 < index_time(game, e) < 301_000]
    last = next(e for e in game.of(INDEX) if index_time(game, e) == 295_000)
    last.body["msg"]["data"] = json.dumps(json.loads(last.body["msg"]["data"]) | dict(time=game.ms(295) + newer))
    built = made(world, game)
    compare(game, built)
    s, names = at(built, 300), ("price", "price_at", "price_age", "gap", "gap_abs", "gap_percent", "average_60s")
    assert [s[k] is not None for k in names] == [shown] * len(names)
    assert s["quotes"] == "ok" and s["target"] and float(built.record["longest_index_pause"]) > 5


def test_an_index_price_that_was_overtaken_does_not_count(world):
    game = Story(OPEN, pace=1)
    slow = next(e for e in game.of(INDEX) if index_time(game, e) == 298_000)
    slow.second = 299.8  # After the price for 299.
    slow.body["msg"]["data"] = json.dumps(json.loads(slow.body["msg"]["data"]) | dict(value="1.00"))
    built = made(world, game)
    compare(game, built)
    assert float(at(built, 300)["price"]) == game.path[299] and float(at(built, 330)["low"]) > 1


@pytest.mark.parametrize("second,counts", [(300, True), (300.001, False)])
def test_what_arrives_exactly_at_the_moment_of_a_sample_counts(world, second, counts):
    game = Story(OPEN)
    game.cut(300)
    game.events.append(game.snapshot(second, dict(yes={D("0.20"): D(50)}, no={D("0.70"): D(50)})))
    game.rebuild(300.5)
    next(e for e in game.of(INDEX) if index_time(game, e) == 299_000).second = second
    game.events.append(game.deal(dict(id="on time", second=299.9, price=D("0.33"), count=D("11"), up=True, block=False), late=second - 299.9))
    target = next(e for e in game.of(REST_BOOK) if e.second > 300)
    target.second = second
    target.body |= dict(received_at_utc=utc_iso(game.at(second)), market_floor_strike=12_345.0)
    built = made(world, game)
    compare(game, built)
    s = at(built, 300)
    assert (float(s["up_buy"]) == 30, float(s["price"]) == game.path[299], float(s["last_trade"]) == 33, float(s["target"]) == 12_345) == (counts,) * 4


def lose(game, how):
    """Break the book shortly before the sample at 300. A new full book comes at 302."""
    e = [e for e in game.of(BOOK) if e.second < 299.9 and not e.extra["batch_eval_boundary"]][-1]
    if how == "lost message":
        game.events.remove(e)
    elif how == "another connection":
        e.extra["l2_clear_gen"] += 1
    else:
        e.extra[how] = how != "ticker_active"
    game.rebuild(302)


@pytest.mark.parametrize("how", ["lost message", "another connection", "sid_seq_rejected", "batch_post_degraded", "ticker_active"])
def test_a_broken_book_shows_nothing_until_a_new_full_one(world, how):
    game = Story(OPEN)
    lose(game, how)
    built = made(world, game)
    compare(game, built)
    assert at(built, 300)["quotes"] == "missing" and at(built, 330)["quotes"] == "ok"
    assert (built.record["state"], built.record["breaks"]) == ("gaps", 1)


def test_a_new_connection_with_a_full_book_goes_on_at_once(world):
    game = Story(OPEN)
    game.seq, game.sid, game.generation, game.session = 0, 9, 1, "another"
    game.rebuild(299.5)
    built = made(world, game)
    compare(game, built)
    assert at(built, 300)["quotes"] == "ok"
    assert (built.record["state"], built.record["breaks"], built.record["reconnects"]) == ("clean", 0, 1)


@pytest.mark.parametrize("late,counts,named", [(1.5, True, 0), (1.501, False, 1), (-.25, True, 0), (-.251, False, None)])
def test_an_update_that_was_too_long_on_its_way_is_no_quote(world, late, counts, named):
    game = Story(OPEN)
    game.cut(299.9)
    game.events.append(game.snapshot(299.9, dict(yes={D("0.20"): D(50)}, no={D("0.70"): D(50)}), late=late))
    game.rebuild(301)
    built = made(world, game)
    if named is not None:  # Whether a message from the future is "late" is a matter of words.
        compare(game, built)
        assert built.record["late_updates"] == named
    s = at(built, 300)
    assert s["quotes"] == "ok" and (float(s["up_buy"]) == 30 and float(s["up_sell"]) == 20) == counts


def test_a_half_finished_batch_is_never_a_quote(world):
    """The recorder receives one batch around the sample moment. Halfway, the offers cross."""
    game = Story(OPEN)
    game.cut(299.6)
    before = prices(book_until(game, 299.9)[0][-1])
    game.events += game.update(300.002, dict(yes={D("0.97"): D(5), D("0.96"): D(5)}, no={D("0.02"): D(5)}), crossing=True, spread=.02)
    game.rebuild(301)
    built = made(world, game)
    halfway = [e for e in game.of(BOOK) if 299.9 < e.second <= 300]
    assert len(halfway) > 3 and not any(e.extra["batch_eval_boundary"] for e in halfway)
    compare(game, built)
    assert tuple(float(at(built, 300)[k]) for k in ("up_buy", "up_sell", "down_buy", "down_sell")) == pytest.approx(before)
    assert built.record["state"] == "clean"


def test_offers_that_cross_at_the_end_of_a_batch_are_no_quote(world):
    game = Story(OPEN)
    game.cut(299.95)
    game.events.append(game.snapshot(299.95, dict(yes={D("0.60"): D(5)}, no={D("0.50"): D(5)}), fee=None))
    game.rebuild(300.4)
    built = made(world, game)
    compare(game, built)
    assert at(built, 300)["quotes"] == "ok" and float(at(built, 300)["spread"]) > 0


def test_an_unknown_fee_leaves_only_the_fee_empty(world):
    game = Story(OPEN)
    for e in game.of(BOOK):
        if e.second >= 299 and "eval_fee_confirmed" in e.extra:
            e.extra["eval_fee_confirmed"] = False
    built = made(world, game)
    compare(game, built)
    s = at(built, 330)
    assert s["quotes"] == "ok" and s["up_fill_1"] and s["up_slippage_1"] is not None and s["up_fee_1"] is None and at(built, 270)["up_fee_1"]


def test_a_new_full_book_needs_its_own_word_about_the_fee(world):
    game = Story(OPEN)
    game.rebuild(299.9, fee=None)
    built = made(world, game)
    compare(game, built)
    s = at(built, 300)
    assert s["quotes"] == "ok" and s["up_fill_1"] and s["up_fee_1"] is None and at(built, 330)["up_fee_1"]


@pytest.mark.parametrize("second", [7.3, 300, 444.4, 870])
@pytest.mark.parametrize("then", ["nothing more", "something else"])
def test_what_comes_later_never_changes_an_earlier_sample(tmp_path, second, then):
    whole, other, changed = Story(OPEN, pace=1), Story(OPEN, pace=1, luck="other"), Story(OPEN, pace=1)
    changed.events = [e for e in whole.events if e.second <= second]
    if then == "something else":
        changed.events += [e for e in other.events if e.second > second]
    changed.result, changed.average = ("no", 1.0) if whole.result == "yes" else ("yes", 200_000.0)
    first, again = (made(World(tmp_path / name), game) for name, game in (("whole", whole), ("changed", changed)))
    early = [s for s in MOMENTS if s <= second]
    assert [at(again, s) for s in early] == [at(first, s) for s in early]
    if then == "something else" and second < 870:
        assert at(again, 870) != at(first, 870)
    until = lambda built: [r for r in built.changes if moment(r[0]) <= whole.at(second)]
    assert until(again) == until(first)


def test_a_trade_counts_once_from_the_first_time_it_was_received(world):
    game = Story(OPEN)
    trade = dict(id="seen in both", second=299.1, price=D("0.33"), count=D("11"), up=True, block=False)
    block = dict(id="private", second=299.5, price=D("0.99"), count=D("5000"), up=True, block=True)
    after = dict(id="only later", second=299.6, price=D("0.44"), count=D("22"), up=False, block=False)
    older = dict(id="told late", second=298.0, price=D("0.77"), count=D("7"), up=True, block=False)
    end = dict(id="told after the close", second=899.5, price=D("0.55"), count=D("33"), up=False, block=False)
    game.events += [game.rest_deals(299.9, [trade]), game.deal(trade, late=2), game.deal(block), game.rest_deals(299.95, [older, block]), game.rest_deals(300.3, [after]),
                    game.rest_deals(900.4, [end])]
    built = made(world, game)
    compare(game, built)
    s = at(built, 300)
    assert (float(s["last_trade"]), moment(s["last_trade_at"]), float(s["up_odds_trade"]), float(s["down_odds_trade"])) == (33, game.at(299.1), 33, 67)
    assert float(at(built, 900)["last_trade"]) != 55
    assert built.record["trades"] == len({t["id"] for t in game.trades if not t["block"]}) + 4


def test_no_file_with_trades_means_unknown_and_not_zero(world):
    game = Story(OPEN, pace=1)
    game.events = [e for e in game.events if e.stream not in (TRADES, REST_TRADES)]
    built = made(world, game)
    assert all(s[k] is None for s in built.samples for k in TRADED) and built.samples[5]["quotes"] == "ok"
    assert not any(r[6] for r in built.changes)


@pytest.mark.parametrize("opened", [OPEN.replace(hour=0) + timedelta(days=1), OPEN.replace(hour=23, minute=45)])
def test_a_game_that_touches_midnight_uses_both_days(world, opened):
    """What was received before midnight is in the other day's folder. A game at 00:00 begins with it."""
    game = Story(opened)
    built = made(world, game)
    compare(game, built)
    assert len(list((world.root / "raw").glob(f"date=*/market={game.ticker}/orderbook_ws.jsonl.gz"))) == 2
    assert built.record["state"] == "clean"
    assert built.samples[0]["quotes"] == "ok" and built.samples[0]["price"]


def test_a_game_without_a_recording_has_no_samples(world):
    game = Story(OPEN)
    game.events = game.of(INDEX)
    built = made(world, game)
    assert (built.record["state"], built.samples, built.changes, built.record["ticker"]) == ("no_recording", [], [], game.ticker)


@pytest.mark.parametrize("stream", [BOOK, TRADES, REST_TRADES, REST_BOOK, INDEX])
@pytest.mark.parametrize("how", ["cut", "changed"])
def test_a_damaged_file_is_named_and_never_filled_in(world, stream, how):
    game = Story(OPEN.replace(day=13, hour=23, minute=30), pace=1)
    world.play(game)
    world.writer().compress_prior_global_files("2026-12-14")  # The next day, so the index file is packed too.
    path = world.file(game, stream)
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) // 2] if how == "cut" else raw[:len(raw) // 2] + bytes(200) + raw[len(raw) // 2 + 200:])
    built = build(world.root, source.game(world.root, game.ticker))
    assert path.suffix == ".gz" and built.record["state"] == "damaged" and len(built.samples) == 31
    s = built.samples[-1]
    assert (s["quotes"], s["up_buy"] is None) == (("missing", True) if stream == BOOK else ("ok", False))
    assert (s["price"] is None) == (stream == INDEX)
    if stream in (TRADES, REST_TRADES):
        assert all(s[k] is None for s in built.samples for k in TRADED)
    if stream == BOOK:  # What was read before the damage is still true.
        want = expected(game, 30)
        assert all(same(k, at(built, 30)[k], want[k]) for k in SAMPLE)


def test_a_half_written_last_line_of_the_open_index_file_is_left_alone(world):
    game = Story(OPEN, pace=1)
    world.play(game)
    with world.file(game, INDEX).open("a") as f:
        f.write('{"schema_version":1,"session_id":"sam')
    built = build(world.root, source.game(world.root, game.ticker))
    compare(game, built)
    assert built.record["state"] == "clean"


def test_the_readers_notes_are_copied_and_may_be_absent(world):
    game = world.play(Story(OPEN, pace=1), readers=False)
    row = source.game(world.root, game.ticker)
    world.observed(game, "quiet", gaps=1)
    world.observed(game, "trials", pause=6.2)
    r = build(world.root, row).record
    assert r["readers_clean"] == 0 and json.loads(r["readers_reasons"]) == ["quiet gap", "trials pause ≥5s"]
    assert json.loads(r["readers"])["quiet"]["gaps"] == 1
    for group in ("quiet", "trials"):
        (world.root / group / "observations.sqlite3").unlink()
    r = build(world.root, row).record
    assert (r["readers_clean"], r["state"]) == (None, "clean")


def test_the_result_never_reaches_the_samples(tmp_path):
    """The same game with the opposite result. Only the results file may differ."""
    found = []
    for result, average in (("yes", 1234567.89), ("no", 7654321.98)):
        world, game = World(tmp_path / result), Story(OPEN, pace=1)
        game.result, game.average = result, average
        built = made(world, game)
        found.append((built.record, built.samples, built.changes))
    assert found[0] == found[1]
    assert not any(text in json.dumps(found, default=str) for text in ("1234567", "7654321", "settlement", "result"))


def test_it_can_be_interrupted_while_it_reads_a_game(world):
    game = world.play(Story(OPEN))

    class Stop(Exception):
        """Something more important came up."""

    calls = []

    def checkpoint():
        calls.append(1)
        if len(calls) == 2:
            raise Stop
    with pytest.raises(Stop):
        build(world.root, source.game(world.root, game.ticker), checkpoint)


# The program

SOON, MINUTE, HOUR = timedelta(minutes=3), timedelta(minutes=1), timedelta(hours=1)


def finish(worker, now, most=600):
    """Go on until three looks in a row find nothing to do."""
    saves = idle = 0
    for _ in range(most):
        saved = worker.step(now)
        saves, idle = saves + bool(saved), 0 if saved else idle + 1
        if idle == 3:
            return saves
    raise AssertionError("The program never comes to an end")


def rows(path, table, where="1"):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            return []
        return [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE {where}")]


def small(hours=0, minutes=0):
    return Story(OPEN + timedelta(hours=hours, minutes=minutes), pace=2)


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "price-history"
    path.mkdir()
    return path


@pytest.fixture(autouse=True)
def calm(monkeypatch):
    """The computer that runs the tests may be busy or have a small disk."""
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=2**40))


def recorded(home):
    """The recorded games that are saved."""
    return {r["ticker"] for r in rows(home / "samples.sqlite3", "games") if r["state"] not in ("no_market", "no_recording")}


def order(worker, home, now, count):
    """In which order the program saves games until it has this many."""
    seen = sorted(recorded(home))
    for _ in range(600):
        worker.step(now)
        seen += sorted(recorded(home) - set(seen))
        if len(seen) >= count:
            return seen
    raise AssertionError("Not every game was saved")


def quarter_hours(until):
    """Every quarter hour since the first day that closed an hour before."""
    day, found = OPEN.replace(hour=0), []
    while day + PERIOD <= until - HOUR:
        found.append(day)
        day += PERIOD
    return found


def test_it_saves_a_game_the_way_build_gives_it(world, home):
    game = world.play(Story(OPEN))
    with closing(Worker(home, world.root)) as worker:
        assert finish(worker, game.close + SOON) >= 1
        assert finish(worker, game.close + SOON) == 0
    built = build(world.root, source.game(world.root, game.ticker))
    saved = rows(home / "samples.sqlite3", "samples", "1 ORDER BY elapsed")
    assert len(saved) == 31 and all(set(a) == SAMPLE and all(same(k, a[k], b[k]) for k in SAMPLE) for a, b in zip(saved, built.samples))
    [row] = rows(home / "samples.sqlite3", "games", f"ticker='{game.ticker}'")
    assert set(row) == GAME and row["state"] == "clean" and moment(row["open"]) == game.opened and moment(row["made_at"]) == game.close + SOON
    with gzip.open(home / f"changes/date={game.opened.date()}/{game.ticker}.csv.gz", "rt") as f:
        table = list(csv.reader(f))
    assert table[0] == "at,quotes,up_buy,up_sell,down_buy,down_sell,last_trade".split(",")
    assert change_rows(table[1:]) == change_rows(built.changes)


def test_every_column_is_explained(world, home):
    game = world.play(small())
    with closing(Worker(home, world.root)) as worker:
        finish(worker, game.close + SOON)
    for name in ("samples", "results"):
        path = home / f"{name}.sqlite3"
        explained = rows(path, "columns")
        with closing(sqlite3.connect(path)) as db:
            tables = [t for t, in db.execute("SELECT name FROM sqlite_master WHERE type='table'") if t != "columns"]
            columns = {(t, c[1]) for t in tables for c in db.execute(f"PRAGMA table_info({t})")}
        assert {(r["table_name"], r["name"]) for r in explained} == columns and len(explained) == len(columns)
        assert all(r["meaning"] and r["unit"] is not None for r in explained)


def test_every_quarter_hour_has_one_row(world, home):
    """From the first day with a recording: games, an unrecorded market, and hours without any market."""
    first, second, unrecorded = world.play(small()), small(1), small(minutes=30)
    world.market(unrecorded, "finalized")
    world.play(second)
    with closing(Worker(home, world.root)) as worker:
        finish(worker, second.close + SOON)
        games = rows(home / "samples.sqlite3", "games", "1 ORDER BY open")
        assert [moment(r["open"]) for r in games] == [*quarter_hours(second.close + SOON), second.opened]
        now = second.close + 2 * HOUR + SOON
        finish(worker, now)
    games = rows(home / "samples.sqlite3", "games", "1 ORDER BY open")
    assert [moment(r["open"]) for r in games] == quarter_hours(now)
    states = {moment(r["open"]): (r["state"], r["ticker"]) for r in games}
    known = {first.opened: ("clean", first.ticker), second.opened: ("clean", second.ticker), unrecorded.opened: ("no_recording", unrecorded.ticker)}
    assert {k: states[k] for k in known} == known
    assert {v for k, v in states.items() if k not in known} == {("no_market", None)}
    assert {s["ticker"] for s in rows(home / "samples.sqlite3", "samples")} == {first.ticker, second.ticker}


def test_an_unfinished_recording_waits_a_day_at_most(world, home):
    slow, never = world.play(small(-1), sealed=False), world.play(small(), sealed=False)
    with closing(Worker(home, world.root)) as worker:
        for wait in (SOON, HOUR, 20 * HOUR):
            finish(worker, never.close + wait)
            assert not [r for r in rows(home / "samples.sqlite3", "games") if moment(r["open"]) in (slow.opened, never.opened)]
        world.writer().compress_market_raw_files(slow.ticker)
        finish(worker, never.close + 21 * HOUR)
        assert recorded(home) == {slow.ticker}
        finish(worker, never.close + 24 * HOUR + SOON)
    assert recorded(home) == {slow.ticker, never.ticker}


def test_new_games_come_first_and_older_ones_from_new_to_old(world, home):
    old = [world.play(small(h)) for h in (-60, -40, -20)]
    with closing(Worker(home, world.root)) as worker:
        assert order(worker, home, OPEN - 10 * HOUR, 1) == [old[2].ticker]
        new = world.play(small())
        assert order(worker, home, new.close + SOON, 4) == [g.ticker for g in (old[2], new, old[1], old[0])]


def test_older_recordings_wait_while_the_computer_is_busy(world, home, monkeypatch):
    old = [world.play(small(h)) for h in (-60, -40)]
    with closing(Worker(home, world.root)) as worker:
        order(worker, home, OPEN - 30 * HOUR, 1)
        monkeypatch.setattr(os, "getloadavg", lambda: (3.5, 0, 0))
        new = world.play(small())
        finish(worker, new.close + SOON)
        assert recorded(home) == {old[1].ticker, new.ticker}
        monkeypatch.setattr(os, "getloadavg", lambda: (3.49, 9, 9))
        finish(worker, new.close + SOON)
    assert recorded(home) == {g.ticker for g in (*old, new)}


def test_a_restart_goes_on_where_it_stopped(world, home):
    games = [world.play(small(h)) for h in (-20, -10, 0)]
    kept, idle = {}, 0
    for _ in range(600):
        with closing(Worker(home, world.root)) as worker:  # A new program for every step.
            idle = 0 if worker.step(games[-1].close + SOON) else idle + 1
        found = {r["open"]: r for r in rows(home / "samples.sqlite3", "games")}
        assert len(found) == len(rows(home / "samples.sqlite3", "games")) and all(found[k] == v for k, v in kept.items())
        kept = found
        if idle == 3:
            break
    assert recorded(home) == {g.ticker for g in games}
    assert len(rows(home / "samples.sqlite3", "samples")) == 93 and len(rows(home / "results.sqlite3", "results")) == 3


def test_a_sudden_end_leaves_no_half_game(world, home, tmp_path):
    """Killed again and again, it still ends with the same files as a program that was left alone."""
    games = [world.play(small(h)) for h in (-3, -2, -1, 0)]
    now = games[-1].close + SOON
    run = ("import os,sys; from datetime import datetime; from pathlib import Path; from kalshi_btc_lab.price_history.worker import Worker\n"
           f"{ROOMY}\nos.getloadavg = lambda: (0, 0, 0)\nworker, idle = Worker(Path(sys.argv[1]), Path(sys.argv[2])), 0\nprint('ready', flush=True)\n"
           "while idle < 3:\n    idle = 0 if worker.step(datetime.fromisoformat(sys.argv[3])) else idle + 1\nworker.close()")
    dice = random.Random(5)
    for turn in range(12):
        with subprocess.Popen([sys.executable, "-c", run, str(home), str(world.root), now.isoformat()],
                              env=os.environ | dict(PYTHONPATH=str(ROOT / "src")), stdout=subprocess.PIPE, text=True) as program:
            assert program.stdout.readline() == "ready\n"
            if turn < 11:
                time.sleep(dice.uniform(0, .5))
                program.send_signal(signal.SIGKILL)
            else:
                assert program.wait(120) == 0
    alone = tmp_path / "alone"
    alone.mkdir()
    with closing(Worker(alone, world.root)) as worker:
        finish(worker, now)
    for name, table, key in (("samples", "games", "open"), ("samples", "samples", "ticker,elapsed"), ("results", "results", "ticker"), ("results", "returns", "ticker,elapsed")):
        a, b = (rows(folder / f"{name}.sqlite3", table, f"1 ORDER BY {key}") for folder in (home, alone))
        assert a == b and a
    files = lambda p: {f.relative_to(p): gzip.decompress(f.read_bytes()) for f in (p / "changes").rglob("*") if f.is_file()}
    assert files(home) == files(alone) and len(files(home)) == 4


def fixed():
    """Offers that never change, so the costs can be checked by hand."""
    game = Story(OPEN, pace=2)
    for e in game.of(BOOK):
        e.body = dict(type="orderbook_snapshot", sid=1, seq=e.body["seq"], sending_ts_ms=game.ms(e.second - .05), msg=dict(
            market_ticker=game.ticker, yes_dollars_fp=[["0.4000", "500.00"]], no_dollars_fp=[["0.5700", "200.00"], ["0.5800", "30.00"]]))
        if e.extra["batch_eval_boundary"]:
            e.extra |= dict(eval_outcome="evaluated", eval_fee_confirmed=True, eval_fee_multiplier="1")
    game.result, game.average = "yes", round(game.target + 12.34, 2)
    return game


def test_results_come_after_the_settlement_in_their_own_file(world, home):
    game = world.play(fixed(), settled=False)
    now = game.close + SOON
    with closing(Worker(home, world.root)) as worker:
        finish(worker, now)
        assert recorded(home) == {game.ticker} and not rows(home / "results.sqlite3", "results") and not rows(home / "results.sqlite3", "returns")
        with closing(sqlite3.connect(world.path)) as db, db:  # A result that is not final yet.
            db.execute("UPDATE markets SET status='determined',result='yes'")
        finish(worker, now + MINUTE)
        assert not rows(home / "results.sqlite3", "results")
        before = rows(home / "samples.sqlite3", "games"), rows(home / "samples.sqlite3", "samples")
        world.settle(game, volume="4321.50")
        later = now + 5 * MINUTE
        finish(worker, later)
        assert (rows(home / "samples.sqlite3", "games"), rows(home / "samples.sqlite3", "samples")) == before
    [row] = rows(home / "results.sqlite3", "results")
    assert (row["ticker"], row["result"], float(row["settlement_value"]), float(row["volume"])) == (game.ticker, "up", game.average, 4321.5)
    assert (moment(row["settled_at"]), moment(row["seen_at"])) == (game.close + timedelta(seconds=20), later)
    with closing(sqlite3.connect(home / "samples.sqlite3")) as db:
        text = "\n".join(db.iterdump())
    assert f"{game.average:.2f}" not in text and "4321.5" not in text


def test_the_return_after_fees_by_hand(world, home):
    """Up is offered at 42 cents (30 contracts) and 43 cents (200). Down is offered at 60 cents.

    The fee is 7% of contracts x price x (1 - price). The exchange rounds the money to a hundredth of a cent, against the buyer.
    10 Up:   4.20 + .17052 = 4.37052, paid 4.3706. Up wins 10.00, so 5.6294 is left.
    50 Up:   30 x .42 + .51156 = 13.11156, paid 13.1116. 20 x .43 + .34314 = 8.94314, paid 8.9432, and one of the two
             roundings comes back (.0001). Together 22.0547, so 27.9453 is left.
    10 Down: 6.00 + .168 = 6.168, all lost.
    """
    game = world.play(fixed())
    with closing(Worker(home, world.root)) as worker:
        finish(worker, game.close + SOON)
    [sample] = rows(home / "samples.sqlite3", "samples", "elapsed=300")
    assert [float(sample[k]) for k in ("up_buy", "up_fill_10", "up_fill_50", "up_slippage_50", "down_buy")] == pytest.approx([42, 42, 42.4, .4, 60])
    assert [float(sample[k]) for k in ("up_fee_10", "up_fee_50", "down_fee_10")] == pytest.approx([.1706, .8547, .168], abs=1e-6)
    found = {r["elapsed"]: r for r in rows(home / "results.sqlite3", "returns")}
    assert sorted(found) == MOMENTS[:-1]  # Nothing can be bought at the close.
    assert [float(found[300][k]) for k in ("up_10", "up_50", "down_10")] == pytest.approx([5.6294, 27.9453, -6.168], abs=1e-6)


def test_the_return_of_an_order_that_did_not_fit_is_unknown(world, home):
    game = world.play(small())
    with closing(Worker(home, world.root)) as worker:
        finish(worker, game.close + SOON)
    samples, seen = {s["elapsed"]: s for s in rows(home / "samples.sqlite3", "samples")}, set()
    for r in rows(home / "results.sqlite3", "returns"):
        for side in SIDES:
            for n in ORDERS:
                fill, fee = (samples[r["elapsed"]][f"{side}_{what}_{n}"] for what in ("fill", "fee"))
                known = fill is not None and fee is not None
                assert (r[f"{side}_{n}"] is not None) == known
                seen.add(known)
                if known:
                    won = n if (side == "up") == (game.result == "yes") else 0
                    assert float(r[f"{side}_{n}"]) == pytest.approx(won - n * float(fill) / 100 - float(fee), abs=1e-5)
    assert seen == {True, False}


def test_a_pause_file_stops_it_until_it_is_gone(world, home):
    game = world.play(small())
    (home / "PAUSE").touch()
    with closing(Worker(home, world.root)) as worker:
        assert finish(worker, game.close + SOON) == 0 and not rows(home / "samples.sqlite3", "games")
        (home / "PAUSE").unlink()
        finish(worker, game.close + SOON)
    assert recorded(home) == {game.ticker}


def test_it_stops_while_the_disk_is_almost_full(world, home, monkeypatch):
    game = world.play(small())
    with closing(Worker(home, world.root)) as worker:
        with monkeypatch.context() as patch:
            patch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=2**31 - 1))
            assert not worker.step(game.close + SOON) and "2 GB" in worker.state
        assert recorded(home) == set()
        finish(worker, game.close + SOON)
    assert recorded(home) == {game.ticker}


@pytest.mark.parametrize("paused", [False, True])
def test_the_program_itself_says_how_far_it_is(world, home, paused):
    """Started the way Compose does, on a game that ended a few minutes ago by the real clock."""
    game = world.play(Story(boundary(utc_now()) - 2 * PERIOD, pace=2))
    if paused:
        (home / "PAUSE").touch()
    start = f"import sys; from pathlib import Path; from kalshi_btc_lab.price_history.worker import run; {ROOMY}; run(Path(sys.argv[1]), Path(sys.argv[2]))"
    status, until = {}, time.monotonic() + 60
    with subprocess.Popen([sys.executable, "-c", start, str(home), str(world.root)], env=os.environ | dict(PYTHONPATH=str(ROOT / "src"))) as program:
        while time.monotonic() < until and not ("pause" in status.get("state", "").lower() or status.get("saved") and status.get("newest")):
            time.sleep(.1)
            path = home / "report/status.json"
            status = json.loads(path.read_text()) if path.exists() else {}
        program.terminate()
        assert program.wait(10) == 0
    assert set(status) == {"at", "state", "saved", "waiting", "newest", "oldest"}
    assert abs((utc_now() - moment(status["at"])).total_seconds()) < 60
    if paused:
        assert "pause" in status["state"].lower() and status["saved"] == 0 and not recorded(home)
    else:
        assert recorded(home) == {game.ticker} and moment(status["newest"]) == game.opened and moment(status["oldest"]) <= game.opened


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_about_the_recorders_database_passes(world, home, monkeypatch, state, name):
    """It must wait and ask again. Saving a game as unknown because of it would be wrong for good."""
    game = world.play(small())
    now, connect, sleeps = game.close + 2 * HOUR, sqlite3.connect, []

    def sleep(seconds):
        sleeps.append(seconds)
        assert len(sleeps) < 500, "It never stops asking"
    monkeypatch.setattr(sqlite3, "connect", lambda to, *a, **k: connect(f"{to}&readonly_shm=1" if str(to).endswith("kalshi_lab.sqlite3?mode=ro") else to, *a, **k))
    monkeypatch.setattr(time, "sleep", sleep)
    with subprocess.Popen([sys.executable, "-c", RECORDER, str(world.path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as recorder:
        def leave(state):
            recorder.stdin.write(state + "\n")
            recorder.stdin.flush()
            assert recorder.stdout.readline() == "done\n"
        leave("whole")
        with closing(Worker(home, world.root)) as worker:
            leave(state)
            with pytest.raises(sqlite3.OperationalError) as alarm:  # The alarm is real.
                source.game(world.root, game.ticker)
            assert alarm.value.sqlite_errorname == name
            for i in range(5):
                worker.step(now + i * MINUTE)
            assert not rows(home / "samples.sqlite3", "games")
            leave("whole")
            finish(worker, now + 10 * MINUTE)
        recorder.stdin.close()
    assert recorded(home) == {game.ticker}


def test_somebody_reading_the_samples_only_delays_it(world, home, monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **k | dict(timeout=.2)))  # It waits 30 seconds for real.
    games = [world.play(small(-1))]
    with closing(Worker(home, world.root)) as worker:
        finish(worker, games[0].close + SOON)
        games.append(world.play(small()))
        with closing(sqlite3.connect(home / "samples.sqlite3", isolation_level=None)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM samples").fetchone()
            for i in range(2):
                assert not worker.step(games[1].close + SOON + i * MINUTE)
            reader.execute("ROLLBACK")
        assert recorded(home) == {games[0].ticker} and len(rows(home / "samples.sqlite3", "samples")) == 31
        finish(worker, games[1].close + SOON + 10 * MINUTE)
    assert recorded(home) == {g.ticker for g in games}


def test_a_failed_game_ends_the_step(world, home, monkeypatch):
    """While somebody holds the file open, every try takes 30 seconds. A step with all of them would not see PAUSE for hours."""
    game, tried = world.play(small()), []
    with closing(Worker(home, world.root)) as worker:
        def locked(store, game):
            tried.append(game.record["open"])
            raise sqlite3.OperationalError("database is locked")
        with monkeypatch.context() as patch:
            patch.setattr("kalshi_btc_lab.price_history.store.Store.save", locked)
            for tries in (1, 2, 3):
                assert not worker.step(game.close + 2 * HOUR)
                assert len(set(tried)) == len(tried) == tries and "problem" in worker.state
        finish(worker, game.close + 3 * HOUR)
    assert recorded(home) == {game.ticker}


def test_the_saved_files_need_no_helper_files(world, home):
    """So they open anywhere, also where nothing may be written."""
    game = world.play(small())
    with closing(Worker(home, world.root)) as worker:
        finish(worker, game.close + SOON)
        for name in ("samples", "results"):
            with closing(sqlite3.connect(f"file:{home / name}.sqlite3?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert not [p for p in home.rglob("*") if p.name.endswith(("-wal", "-shm", "-journal"))]


def test_it_changes_nothing_in_the_recorders_folder(world, home):
    game = world.play(small())
    look = lambda: {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in world.root.rglob("*") if p.is_file() and not p.name.endswith(("-shm", "-wal"))}
    before = look()
    with closing(Worker(home, world.root)) as worker:
        finish(worker, game.close + SOON)
    assert look() == before


def show(home, *args):
    done = subprocess.run([sys.executable, "-m", "kalshi_btc_lab.price_history.show", *args, "--home", str(home)],
                          env=os.environ | dict(PYTHONPATH=str(ROOT / "src")), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_show_prints_a_game(world, home):
    old, new = world.play(small(-1)), world.play(fixed())
    with closing(Worker(home, world.root)) as worker:
        finish(worker, new.close + SOON)
    plain = lambda text: text.replace(",", "")
    text = show(home)
    assert new.ticker in text and old.ticker not in text and len(text.splitlines()) >= 32 and "42" in text
    assert f"{new.average:.2f}" not in plain(text)
    assert old.ticker in show(home, old.ticker)
    assert f"{new.average:.2f}" in plain(show(home, new.ticker, "--result"))
    assert len(show(home, old.ticker, "--changes").splitlines()) > 100
