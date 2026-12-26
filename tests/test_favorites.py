"""Five-Minute Favorites on synthetic recordings only. No network, real account or host ledger."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import gzip
import json
import random
import sqlite3
from types import SimpleNamespace

from flask import Flask
import pytest

from kalshi_btc_lab.favorites import api, execution, ledger as ledger_module, rules, source
from kalshi_btc_lab.favorites.history import History
from kalshi_btc_lab.favorites.ledger import Ledger, RulesChanged
from kalshi_btc_lab.favorites.recipes import KEYS, REASONS, RECIPES, ROUND
from kalshi_btc_lab.favorites.report import Publisher, coverage, grouped, score
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.time_utils import utc_iso

OPEN = datetime(2026, 12, 19, 5, tzinfo=UTC)
NOW = OPEN + timedelta(days=2)
BIDS, ASKS = [(".78", "500")], [(".80", "500")]


def at(i, second):
    return OPEN + i * ROUND + timedelta(seconds=second)


def ms(when):
    return round(when.timestamp() * 1000)


def market(i=0, **changes):
    # The stored strike is deliberately wrong. A replay may only use the one recorded before the cutoff.
    return dict(ticker=f"KXBTC15M-26DEC19{i:04d}-15", open_time=utc_iso(at(i, 0)), close_time=utc_iso(at(i, 900)),
                status="settled", result="yes", settlement_ts=utc_iso(at(i, 905)), floor_strike_text="1",
                strike_type="greater_or_equal", source_kind="live_collector") | changes


def frame(row, i, second, bids=BIDS, asks=ASKS, fee="1", seq=None, delay=0, **changes):
    """One full book, sent `delay` seconds before its receipt. A NO bid is the other side of a YES offer.

    Without a sequence number, the recording gives it the next one.
    """
    when = at(i, second)
    return dict(session_id="test", received_at_utc=utc_iso(when), batch_eval_boundary=True, l2_clear_gen=1,
                ticker_active=True, eval_fee_confirmed=True, eval_fee_multiplier=fee,
                ws_message=dict(type="orderbook_snapshot", sid=1, seq=seq, sending_ts_ms=ms(when) - round(delay * 1000),
                                msg=dict(market_ticker=row["ticker"], yes_dollars_fp=[list(b) for b in bids],
                                         no_dollars_fp=[[str(1 - D(p)), q] for p, q in asks]))) | changes


def index(i, second, price, delay=.2):
    """An index price for one second, received a moment later."""
    return dict(session_id="test", received_at_utc=utc_iso(at(i, second + delay)), ws_message=dict(
        type="cfbenchmarks_value", msg=dict(index_id="BRTI", data=json.dumps(
            dict(value=str(price), time=ms(at(i, second)))))))


class World:
    """The parts of the collector's folder that the experiment reads."""

    def __init__(self, root):
        self.root, self.seq = root, {}
        (root / "state").mkdir(parents=True)
        self.sql("CREATE TABLE markets(ticker PRIMARY KEY,open_time,close_time,status,result,settlement_ts,"
                 "floor_strike_text,strike_type,source_kind)")
        self.sql("CREATE TABLE brti_observations(id INTEGER PRIMARY KEY,index_id,channel,source_ts_ms,"
                 "received_at_utc,value,avg_60s_value,raw_json)")

    def sql(self, statement, args=()):
        with closing(sqlite3.connect(self.root / "state/kalshi_lab.sqlite3")) as db, db:
            db.execute(statement, args)

    def save(self, row):
        self.sql("INSERT OR REPLACE INTO markets VALUES(:ticker,:open_time,:close_time,:status,:result,:settlement_ts,"
                 ":floor_strike_text,:strike_type,:source_kind)", row)

    def write(self, i, folder, stream, rows, sealed=False):
        path = self.root / "raw" / f"date={at(i, 0).date()}" / f"market={folder}" / f"{stream}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        for r in rows if stream == "orderbook_ws" else ():
            message = r["ws_message"]
            if message["seq"] is None:
                message["seq"] = self.seq.get(folder, 0) + 1
            self.seq[folder] = message["seq"]
        text = "".join(json.dumps(r) + "\n" for r in rows)
        with (gzip.open(f"{path}.gz", "at") if sealed else path.open("a")) as f:
            f.write(text)

    def ticks(self, i, rows):
        """Store index prices as the collector does, in the raw file and in the recent table."""
        self.write(i, "_global", "brti_ws", rows)
        for r in rows:
            data = json.loads(r["ws_message"]["msg"]["data"])
            self.sql("INSERT INTO brti_observations(index_id,channel,source_ts_ms,received_at_utc,value,raw_json) "
                     "VALUES('BRTI','cfbenchmarks_value',?,?,?,?)",
                     (data["time"], r["received_at_utc"], data["value"], json.dumps(r["ws_message"])))

    def game(self, i=0, price="100250", strike="100000", frames=None, ticks=None, **changes):
        """A complete recorded game. Prices after the cutoff are absurd, so using one would be obvious."""
        row = market(i, **changes)
        self.save(row)
        self.ticks(i, [index(i, 598, price), index(i, 599, price), index(i, 600, "1", .05)] if ticks is None else ticks)
        self.write(i, row["ticker"], "orderbook_rest",
                   [dict(received_at_utc=utc_iso(at(i, s)), market_floor_strike=v) for s, v in ((100, strike), (601, "1"))])
        if frames is None:
            frames = [frame(row, i, s) for s in range(595, 603)]
        if frames:
            self.write(i, row["ticker"], "orderbook_ws", frames, sealed=True)
        return row


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "input")


@pytest.fixture
def past(tmp_path, world):
    """The history experiment over the first eight quarter hours."""
    with closing(Ledger(tmp_path / "history.db", "history", at(8, 0), NOW)) as ledger:
        yield ledger, History(world.root, ledger)


def finish(history, now=NOW):
    for _ in range(20):
        if not history.step(now):
            return
    raise AssertionError("History never finished")


def rows(ledger, key):
    return [e for e in ledger.entries() if e["recipe"] == key]


def view(asks, why=None, fee="1"):
    book = OrderBookState("KXBTC15M-26DEC190000-15")
    book.apply_ws_snapshot(dict(yes_dollars_fp=[], no_dollars_fp=[[str(1 - D(p)), str(q)] for p, q in asks]),
                           seq=1, received_at_utc=utc_iso(OPEN))
    return execution.View(book, D(fee), why)


def test_twelve_independent_recipes():
    assert len(KEYS) == len(RECIPES) == 12
    assert {(r.gap, r.percent) for r in RECIPES} == {(150, 5), (150, 10), *((g, p) for g in (250, 300) for p in (5, 10, 25, 50, 100))}


def test_win_uses_the_shared_fees_and_official_result(world, past):
    world.game()
    ledger, history = past
    finish(history)
    # 123 contracts at 80 cents cost 98.40 plus 1.3776 in fees. One more would not fit in $100.
    entry, = rows(ledger, "gap250_pct100")
    assert (entry["side"], entry["quantity"], entry["cost"], D(entry["fees"])) == ("yes", "123", "99.7776", D("1.3776"))
    assert entry["settled"] == utc_iso(at(0, 905)) and D(entry["payout"]) == 123
    assert ledger.cash["gap250_pct100"] == D("123.2224")
    # Six contracts fit in $5 with fees.
    assert ledger.cash["gap250_pct5"] == ledger.cash["gap150_pct5"] == D("101.1328")
    # A $250 gap does not reach the larger threshold, and it records no opportunity.
    assert {k for k, v in ledger.cash.items() if v == 100} == {r.key for r in RECIPES if r.gap > 250}
    assert not rows(ledger, "gap300_pct100")


@pytest.mark.parametrize("price,count", [("100149.99", 0), ("100150", 2), ("99850", 2), ("100300", 12), ("99700", 12)])
def test_thresholds_are_inclusive_in_both_directions(world, past, price, count):
    world.game(price=price)
    ledger, history = past
    finish(history)
    entries = ledger.entries()
    assert len(entries) == count
    assert {e["side"] for e in entries} <= {"yes" if D(price) > 100000 else "no"}


def test_below_the_strike_buys_no(world, past):
    row = market()
    book = [frame(row, 0, s, bids=[(".20", "500")], asks=[(".22", "500")]) for s in range(595, 603)]
    world.game(price="99750", frames=book, result="no")
    ledger, history = past
    finish(history)
    entry, = rows(ledger, "gap250_pct100")
    assert entry["side"] == "no" and entry["limit_price"] == "0.80" and ledger.cash["gap250_pct100"] == D("123.2224")


def test_profits_compound_and_losses_are_never_replaced(world, past):
    for i, result in enumerate(("yes", "no", "yes")):
        world.game(i, result=result)
    ledger, history = past
    finish(history)
    assert [e["budget"] for e in rows(ledger, "gap250_pct5")][:2] == ["5.0000", "5.0566"]
    first, second, third = rows(ledger, "gap250_pct100")
    assert second["budget"] == "123.2224" and D(second["payout"]) == 0
    # What is left cannot pay for an 80 cent contract. The wallet waits for a cheaper one and gets no refill.
    assert third["state"] == "missed" and third["reason"] == "budget_too_small"
    assert ledger.cash["gap250_pct100"] == D("123.2224") - D(second["cost"]) < 1
    assert all(cash >= 0 for cash in ledger.cash.values())


def test_unsettled_money_cannot_fund_the_next_game(world, past):
    world.game(0, settlement_ts=utc_iso(at(1, 601)))
    world.game(1)
    ledger, history = past
    finish(history)
    assert rows(ledger, "gap250_pct100")[1]["reason"] == "budget_too_small"
    # 61 contracts cost 49.4832, so half of the remaining 50.5168 was available.
    assert rows(ledger, "gap250_pct50")[1]["budget"] == "25.2584"
    assert not ledger.open_tickers() and ledger.cash["gap250_pct100"] == D("123.2224")


def test_nothing_after_the_cutoff_changes_the_purchase(tmp_path):
    bought = []
    for n, result in enumerate(("yes", "no")):
        world = World(tmp_path / str(n))
        row = market()
        frames = [frame(row, 0, s) for s in range(595, 601)]
        frames += [frame(row, 0, s, asks=[(".99" if n else ".79", "5")]) for s in (600.3, 601, 602)]
        ticks = [index(0, 599, "100250"), index(0, 599.5, "90000" if n else "200000", .51), index(0, 605, "1")]
        world.game(frames=frames, ticks=ticks, result=result)
        with closing(Ledger(tmp_path / f"{n}.db", "history", at(1, 0), NOW)) as ledger:
            finish(History(world.root, ledger))
            bought.append([{k: v for k, v in e.items() if k != "payout"} for e in ledger.entries()])
    assert bought[0] == bought[1] and len(bought[0]) == 7


def test_index_price_is_known_and_fresh_at_the_cutoff():
    cutoff = at(0, 600)

    def tick(source_second, received_second, price=1):
        return source.Tick(ms(at(0, source_second)), at(0, received_second), D(price))

    assert source.choose([tick(600, 600, 5)], cutoff).price == 5
    assert source.choose([tick(597, 597.5, 5)], cutoff).price == 5
    for stale in (tick(599, 600.000001), tick(600.5, 599.9), tick(596.9, 599), tick(597.1, 596.9)):
        assert source.choose([stale], cutoff) is None
    # The newest index second wins, even when an older one arrives after it.
    assert source.choose([tick(599, 599.2, 9), tick(598, 599.9, 8), tick(599, 599.8, 7)], cutoff).price == 9
    assert source.next_cutoff(cutoff) == cutoff and source.next_cutoff(at(0, 600.001)) == at(1, 600)


@pytest.mark.parametrize("asks,quantity,reason", [
    ([(".80", "40"), (".90", "500")], 40, None),
    ([(".85", "500")], None, "no_fill"),
])
def test_arrival_book_decides_the_fill(world, past, asks, quantity, reason):
    row = market()
    world.game(frames=[*(frame(row, 0, s) for s in range(595, 601)), frame(row, 0, 600.2, asks=asks),
                       frame(row, 0, 601)])
    ledger, history = past
    finish(history)
    entry, = rows(ledger, "gap250_pct100")
    assert entry["requested"] == "123" and entry["limit_price"] == "0.80"
    assert (entry["quantity"] and D(entry["quantity"]), entry["reason"]) == (quantity, reason)
    if reason:
        assert ledger.cash["gap250_pct100"] == 100
    else:
        assert score(KEYS["gap250_pct100"], [entry], ledger.cash["gap250_pct100"])["partial"] == 1


@pytest.mark.parametrize("fault,reason", [
    ("gap", "book_gap"), ("arrival", "book_gap"), ("stale", "book_stale"), ("crossed", "book_invalid"),
    ("fee", "fee_unconfirmed"), ("fee_change", "fee_changed"), ("missing", "book_missing"), ("damaged", "book_damaged"),
])
def test_an_unreliable_book_is_a_counted_miss(world, past, fault, reason):
    row = market()
    seconds = range(595, 603)
    frames = [frame(row, 0, s) for s in seconds]
    if fault == "gap":
        frames = [frame(row, 0, s, **({"sid_seq_rejected": True} if s >= 599 else {})) for s in seconds]
    if fault == "arrival":
        frames.insert(6, frame(row, 0, 600.2, sid_seq_rejected=True))
    if fault == "stale":
        frames = [frame(row, 0, s, delay=2) for s in seconds]
    if fault == "crossed":
        frames = [frame(row, 0, s, asks=[(".70", "500")]) for s in seconds]
    if fault == "fee":
        frames = [frame(row, 0, s, eval_fee_confirmed=False) for s in seconds]
    if fault == "fee_change":
        frames.insert(6, frame(row, 0, 600.2, fee="2"))
    if fault in ("missing", "damaged"):
        frames = []
    world.game(frames=frames)
    if fault == "damaged":
        world.write(0, row["ticker"], "orderbook_ws", [])
        path = next(world.root.rglob("orderbook_ws.jsonl"))
        path.unlink()
        with gzip.open(f"{path}.gz", "wt") as f:
            f.write("{not json}\n")
    ledger, history = past
    finish(history)
    entries = ledger.entries()
    assert len(entries) == 7 and {(e["state"], e["reason"]) for e in entries} == {("missed", reason)}
    assert set(ledger.cash.values()) == {D(100)}
    assert coverage(ledger)["unpriced_reasons"] == {reason: 1}


def buy(world, past, frames):
    """Replay one $250 gap and return the entry of the wallet that spends everything."""
    row = market()
    world.game(frames=[frame(row, 0, second, **changes) for second, changes in frames])
    ledger, history = past
    finish(history)
    entry, = rows(ledger, "gap250_pct100")
    return entry


@pytest.mark.parametrize("frames", [
    # Nothing changed for seconds around the cutoff. The next update proves the feed was running, and its much
    # worse prices play no part in the purchase.
    [(590, {}), (597, {}), (603, dict(asks=[(".99", "1")]))],
    [(570, {}), (605, dict(asks=[(".99", "1")]))],
    # The slowest delivery that the practice reader accepts.
    [(597, dict(delay=1.5)), (601, dict(delay=1.5))],
])
def test_a_quiet_book_is_used_once_the_next_update_proves_the_feed_was_running(world, past, frames):
    entry = buy(world, past, frames)
    assert (entry["state"], entry["quantity"], entry["cost"]) == ("settled", "123", "99.7776")


@pytest.mark.parametrize("frames,reason", [
    # The recording stops. An old book looks valid, but nothing shows that it still stood.
    ([(599, {}), (600, {})], "book_unconfirmed"),
    ([(600, {}), (600.1, {})], "book_unconfirmed"),
    # The proof came after the moment when a live decision must be final.
    ([(597, {}), (605.001, {})], "book_unconfirmed"),
    # A number is missing on the same connection.
    ([(597, dict(seq=5)), (601, dict(seq=7))], "book_unconfirmed"),
    # Disconnected, cleared or rejected before the next usable update.
    ([(597, {}), (601, dict(session_id="second"))], "book_gap"),
    ([(597, {}), (601, dict(l2_clear_gen=2))], "book_gap"),
    ([(597, {}), (601, dict(sid_seq_rejected=True)), (602, {})], "book_gap"),
    # Delayed updates, first the standing one and then the one that should prove it.
    ([(597, dict(delay=1.6)), (601, {})], "book_stale"),
    ([(597, dict(delay=-.3)), (601, {})], "book_stale"),
    ([(597, {}), (601, dict(delay=1.6))], "book_stale"),
])
def test_a_silent_or_delayed_feed_never_fills(world, past, frames, reason):
    entry = buy(world, past, frames)
    assert (entry["state"], entry["reason"], entry["cost"]) == ("missed", reason, None)
    assert set(past[0].cash.values()) == {D(100)}


@pytest.mark.parametrize("trouble,reason", [
    ([(600.15, dict(session_id="second")), (600.2, dict(session_id="second")), (601, dict(session_id="second"))], "book_gap"),
    ([(600.15, dict(sid_seq_rejected=True)), (600.2, {}), (601, {})], "book_gap"),
    ([(600.2, dict(seq=50)), (601, {})], "book_unconfirmed"),
    ([(600.15, dict(fee="2")), (600.2, {}), (601, {})], "fee_changed"),
    ([(600.15, dict(eval_fee_confirmed=False)), (600.2, {}), (601, {})], "fee_unconfirmed"),
])
def test_a_break_while_the_order_travels_cancels_it_even_when_repaired_in_time(world, past, trouble, reason):
    # The book at the cutoff is proven by the update at 600.1, so only the trouble after it can cancel the order.
    entry = buy(world, past, [(599, {}), (600, {}), (600.1, {}), *trouble])
    assert (entry["state"], entry["reason"]) == ("missed", reason)


def test_a_delayed_update_inside_the_wait_is_harmless_once_a_prompt_one_follows(world, past):
    assert buy(world, past, [(600, {}), (600.1, {}), (600.15, dict(delay=1.6)), (600.2, {}), (601, {})])["state"] == "settled"


def test_an_update_that_reaches_the_disk_after_its_book_was_kept_is_a_miss():
    row = market()
    watch = execution.Watch(row)
    watch.consume(frame(row, 0, 599, seq=1), at(0, 599.1))
    watch.caught_up(at(0, 603))
    assert not watch.done and watch.signal.why == watch.arrival.why == "book_unconfirmed"
    watch.consume(frame(row, 0, 600.1, seq=2), at(0, 603))
    assert watch.done and watch.signal.why is None and watch.arrival.why == "late"


@pytest.mark.parametrize("changes,reason", [
    (dict(ticks=[]), "brti"), (dict(ticks=[index(0, 590, "100250")]), "brti"), (dict(strike=None), "strike"),
    (dict(strike_type="less"), "strike_type"), (dict(result=None, status="closed"), "unsettled"),
    (dict(settlement_ts=None), "settlement_time"), (dict(settlement_ts=utc_iso(at(0, 899))), "settlement_time"),
    (dict(close_time=utc_iso(at(0, 600))), "schedule"),
])
def test_exclusions_are_recorded_without_guessing(world, past, changes, reason):
    world.game(**changes)
    ledger, history = past
    finish(history)
    assert not ledger.entries() and coverage(ledger)["excluded_reasons"] == {reason: 1}
    assert reason in REASONS


def test_an_imported_market_never_holds_up_the_games_after_it(world, past):
    """Its missing facts cannot arrive any more, even if it closed only minutes ago."""
    package = dict(source_kind="historical_package", status="")
    world.save(market(0, settlement_ts=None, **package))
    world.save(market(1, result=None, settlement_ts=None, **package))
    world.save(market(2, **package))
    world.game(3)
    ledger, history = past
    finish(history, at(4, 60))
    report = coverage(ledger)
    assert report["excluded_reasons"] == {"brti": 1, "settlement_time": 1, "unsettled": 1}
    assert report["evaluated"] == 1 and ledger.cash["gap250_pct100"] == D("123.2224")


@pytest.mark.parametrize("pending", [dict(result=None, status="closed", settlement_ts=None), dict(settlement_ts=None)])
def test_history_waits_for_a_late_result_or_payment_time_before_moving_on(world, past, pending):
    world.game(0, **pending)
    world.game(1)
    ledger, history = past
    assert not history.step(at(3, 0)) and not coverage(ledger)["games"]
    world.save(market(0))
    finish(history, at(3, 0))
    assert [e["opened"] for e in rows(ledger, "gap250_pct5")] == [utc_iso(at(0, 0)), utc_iso(at(1, 0))]


def test_history_waits_while_a_book_is_being_sealed(world, past):
    row = world.game()
    path = next(world.root.rglob("orderbook_ws.jsonl.gz"))
    busy = path.with_name("orderbook_ws.jsonl.sealing.ab.tmp")
    busy.touch()
    ledger, history = past
    assert not history.step(at(2, 0)) and not ledger.has(row["ticker"])
    busy.unlink()
    finish(history, at(2, 0))
    assert ledger.cash["gap250_pct100"] == D("123.2224")


def test_history_stops_where_forward_begins(world, tmp_path):
    for i in range(3):
        world.game(i)
    with closing(Ledger(tmp_path / "history.db", "history", at(2, 0), NOW)) as ledger:
        finish(History(world.root, ledger))
        assert coverage(ledger)["games"] == 2


def test_coverage_counts_slots_without_a_market(world, past):
    world.game(0)
    world.game(3, price="100010")
    ledger, history = past
    finish(history)
    report = coverage(ledger)
    assert (report["expected"], report["missing"], report["evaluated"]) == (4, 2, 2)


def test_restart_repeats_nothing_and_inputs_stay_untouched(world, past, tmp_path):
    row = world.game()
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in world.root.rglob("*") if p.is_file()}
    ledger, history = past
    finish(history)
    saved, cash = ledger.entries(), dict(ledger.cash)
    # A later deployment suggests another boundary. The first one stays in force.
    with closing(Ledger(tmp_path / "history.db", "history", at(20, 0), NOW)) as again:
        assert again.boundary == at(8, 0) and again.cash == cash
        finish(History(world.root, again))
        assert again.entries() == saved
        with pytest.raises(sqlite3.IntegrityError):
            again.record(row, "evaluated", NOW, entries=[dict(recipe="gap150_pct5", state="open", side="yes", cost="1")])
        with pytest.raises(ArithmeticError):
            again.record(market(5), "evaluated", NOW, entries=[dict(recipe="gap150_pct5", state="open", side="yes",
                                                                    cost="500")])
        assert again.cash == cash and again.entries() == saved
    assert before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in world.root.rglob("*") if p.is_file()}


def test_wallets_never_reopen_under_other_rules(past, tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_module, "RULES", "changed")
    with pytest.raises(RulesChanged):
        Ledger(tmp_path / "history.db", "history", at(8, 0), NOW)
    monkeypatch.undo()
    with pytest.raises(RulesChanged):
        Ledger(tmp_path / "history.db", "forward", at(8, 0), NOW)


def test_wallets_go_on_after_other_recipes_were_removed(world, tmp_path, monkeypatch):
    """An update took recipes away. The others keep their money, trades and start, and every old record stays."""
    path, kept, gone = tmp_path / "forward.db", "gap250_pct100", "gap200_pct100"
    monkeypatch.setattr(ledger_module, "RULES", rules.EARLIER[-1])
    with closing(Ledger(path, "forward", at(0, 0), at(0, 0))) as old:
        for i, state in ((0, "settled"), (1, "open")):
            old.record(market(i), "evaluated", at(i, 603), signal=dict(side="yes", price="100250", strike="100000", gap="250"), entries=[dict(recipe=kept, state="open", side="yes", budget="100", requested="50", quantity="50", cost="40.56", fees=".56")])
            with old.db:
                old.db.execute("INSERT INTO entries(recipe,ticker,state,side,budget,requested,quantity,cost,fees,fills) VALUES(?,?,'open','yes','100','90','90','73.01','1.01','[]')",
                               (gone, market(i)["ticker"]))
            if state == "settled":
                old.settle(market(i)["ticker"], "yes", at(i, 905))
        before, start, created = old.entries(), old.boundary, old.created
    monkeypatch.undo()
    assert rules.RULES not in rules.EARLIER
    with closing(Ledger(path, "forward", at(9, 0), at(2, 0))) as new:
        assert new.entries() == before and (new.boundary, new.created) == (start, created)
        assert new.cash.keys() == KEYS.keys() and new.cash[kept] == D(100) - 2 * D("40.56") + 50
        assert {v for k, v in new.cash.items() if k != kept} == {D(100)}
        # The game that was still open pays the recipe that stayed. The removed one's record gets its result too.
        assert new.open_tickers() == [market(1)["ticker"]]
        new.settle(market(1)["ticker"], "no", at(1, 905))
        assert not new.open_tickers() and new.cash[kept] == D(100) - 2 * D("40.56") + 50
        # The pages hold the twelve that are left, with everything they did before.
        folder = tmp_path / "report"
        folder.mkdir()
        Publisher(new, folder).publish("Watching the current game", at(2, 0))
        shown = {r["key"]: r for r in json.loads((folder / "forward.json").read_text())["recipes"]}
        assert shown.keys() == KEYS.keys() and (shown[kept]["settled"], shown[kept]["net"]) == (2, "-31.1200")
        assert not (folder / "forward" / f"{gone}.json").exists()
        # New games only ever trade the twelve.
        world.game(3)
        with closing(Ledger(tmp_path / "history.db", "history", at(8, 0), NOW)) as past:
            finish(History(world.root, past))
            assert {e["recipe"] for e in past.entries()} == {r.key for r in RECIPES if r.gap <= 250}


def test_rules_cover_the_shared_code_but_not_the_wording(tmp_path):
    wording = ("favorites/report", "favorites/page", "favorites/api", "favorites/evidence")
    original = {}
    for name in {*rules.MODULES, *rules.PARTS, *wording}:
        path = tmp_path / f"{name}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        original[name] = (rules.PACKAGE / f"{name}.py").read_bytes().replace(b"\r\n", b"\n")
        path.write_bytes(original[name])

    def same(name, content):
        path = tmp_path / f"{name}.py"
        path.write_bytes(content)
        try:
            return rules.fingerprint(tmp_path) == rules.RULES
        finally:
            path.write_bytes(original[name])

    assert {"economics", "orderbook", "paper_broker", "quiet_worker"} <= set(rules.MODULES)
    for name in rules.MODULES:
        assert same(name, original[name].replace(b"\n", b"\r\n")) and not same(name, original[name] + b"\n# changed\n")
    # The collector, the lab and the page can change around the parts that are used here.
    for name in (*rules.PARTS, *wording):
        assert same(name, original[name] + b"\nUNRELATED = 1\n")
    for name, parts in rules.PARTS.items():
        for part in parts:
            text = original[name].decode()
            changed = text.replace(f"\ndef {part}(", f"\ndef {part}( ", 1).replace(f"\n{part} = ", f"\n{part} =  ", 1)
            assert changed != text and not same(name, changed.encode())


def test_saved_evidence_is_final_and_nothing_pays_before_the_close(world, past):
    row = world.game()
    ledger, history = past
    finish(history)
    saved = ledger.entries()
    for statement in ("UPDATE games SET signal=NULL", "DELETE FROM games", "UPDATE entries SET cost='1'",
                      "UPDATE entries SET payout='500'", "UPDATE entries SET state='open'", "DELETE FROM entries",
                      "UPDATE meta SET value='other'", "DELETE FROM meta"):
        with pytest.raises(sqlite3.IntegrityError), ledger.db:
            ledger.db.execute(statement)
    assert ledger.entries() == saved and ledger.has(row["ticker"])
    held = dict(recipe="gap150_pct5", state="open", side="yes", quantity="1", cost="1")
    ledger.record(market(1), "evaluated", NOW, signal={}, entries=[held])
    cash = dict(ledger.cash)
    with pytest.raises(ValueError):
        ledger.settle(market(1)["ticker"], "yes", at(1, 899))
    assert ledger.cash == cash and ledger.open_tickers() == [market(1)["ticker"]]
    ledger.settle(market(1)["ticker"], "yes", at(1, 900))
    assert ledger.cash["gap150_pct5"] == cash["gap150_pct5"] + 1


@pytest.mark.parametrize("ending,known", [("00Z", True), ("00.000000Z", True), ("00+00:00", True), ("00.000001Z", False),
                                          ("01Z", False)])
def test_the_cutoff_is_exact_in_every_stored_time_format(world, ending, known):
    world.ticks(0, [index(0, 600, "100250", 0) | dict(received_at_utc="2026-12-19T05:10:" + ending)])
    assert len(source.recent_ticks(world.root, at(0, 600))) == known


@pytest.mark.parametrize("ending", ["00Z", "00.000000Z", "00+00:00"])
def test_the_current_game_changes_exactly_at_the_close_in_every_stored_time_format(world, ending):
    world.save(market(0, status="active", open_time="2026-12-19T05:00:" + ending, close_time="2026-12-19T05:15:" + ending))
    assert source.current_game(world.root, at(0, -.001)) is None and source.current_game(world.root, at(0, 900)) is None
    assert source.current_game(world.root, at(0, 0)) and source.current_game(world.root, at(0, 899.999))


def test_orders_stay_inside_the_budget_and_the_displayed_offers():
    pick = random.Random(7)
    row, filled = market(), 0
    for _ in range(400):
        books = []
        for _ in range(2):
            prices = sorted({D(pick.randint(400, 999)) / 1000 for _ in range(pick.randint(1, 60))})
            books.append([(p, D(pick.randint(1, 4000)) / 100) for p in prices])
        cash = D(pick.randint(1, 5_000_000)) / 10000
        recipe = pick.choice(RECIPES)
        entry = execution.attempt(recipe, row, "yes", at(0, 600), cash, view(books[0]), view(books[1]))
        budget = D(entry["budget"])
        assert budget <= cash * recipe.percent / 100
        if entry["state"] == "missed":
            assert entry["reason"] in ("budget_too_small", "no_offers", "no_fill")
            continue
        filled += 1
        limit, quantity = D(entry["limit_price"]), D(entry["quantity"])
        assert D(entry["cost"]) <= budget and D(entry["requested"]) % 1 == 0
        assert quantity <= min(D(entry["requested"]), sum(q for p, q in books[1] if p <= limit))
        assert D(entry["requested"]) <= sum(q for p, q in books[0] if p <= limit)
    assert filled > 50


def test_larger_budgets_walk_the_book():
    order, reason = execution.order_for(view([(".80", "10"), (".90", "500")]).book.asks_ascending("yes"), D(100), D(1))
    # The limit moves to 90 cents only because ten contracts cannot use the budget.
    assert reason is None and order == (D(110), D("0.90"))
    assert execution.order_for([], D(100), D(1)) == (None, "no_offers")
    assert execution.order_for([(D(".5"), D(".4"))], D(100), D(1)) == (None, "no_offers")
    assert execution.order_for([(D(".5"), D(9))], D(".4"), D(1)) == (None, "budget_too_small")


def test_comparison_numbers(world, past):
    for i, result in enumerate(("yes", "no")):
        world.game(i, result=result)
    ledger, history = past
    finish(history)
    row = score(KEYS["gap250_pct5"], rows(ledger, "gap250_pct5"), ledger.cash["gap250_pct5"])
    assert row | dict(start="100.0000", balance="96.2656", available="96.2656", at_risk="0.0000", net="-3.7344",
                      roi_percent=-3.73, settled=2, wins=1, losses=1, win_rate_percent=50.0, average_win="1.1328",
                      average_loss="-4.8672", largest_loss="-4.8672", max_drawdown="4.8672",
                      max_drawdown_percent=4.81, fees="0.1344", qualified=2, entered=2, missed=0, open=0,
                      bankrupt=False, status="active") == row
    # Less than a dollar is left. That money can still buy a cheaper contract, so this is not bankruptcy.
    broke = score(KEYS["gap250_pct100"], rows(ledger, "gap250_pct100"), ledger.cash["gap250_pct100"])
    assert 0 < D(broke["available"]) < 1 and not broke["bankrupt"] and broke["bankrupt_since"] is None
    assert broke["status"] == "active" and broke["budget_too_small"] == 0
    idle = score(KEYS["gap300_pct5"], [], ledger.cash["gap300_pct5"])
    assert idle["win_rate_percent"] is idle["average_loss"] is idle["largest_loss"] is None
    assert idle["net"] == "0.0000" and not idle["bankrupt"]


def test_under_a_dollar_can_still_buy_and_is_reported_as_too_small_only_while_it_cannot(world, past):
    recipe = KEYS["gap250_pct100"]
    world.game(0, result="no")
    world.game(1)
    row = market(2)
    # The leader costs 5 cents here, so 22 cents of cash still buys whole contracts.
    world.game(2, frames=[frame(row, 2, s, bids=[(".03", "500")], asks=[(".05", "500")]) for s in range(595, 603)])
    ledger, history = past

    def stand():
        return score(recipe, rows(ledger, recipe.key), ledger.cash[recipe.key])

    finish(history)
    lost, skipped, bought = rows(ledger, recipe.key)
    assert (lost["state"], skipped["reason"], bought["state"]) == ("settled", "budget_too_small", "settled")
    assert skipped["budget"] == "0.2224" and D(bought["quantity"]) >= 1 and D(bought["cost"]) <= D("0.2224")
    # Judge the label after each game. The skipped game changes it, and the later purchase clears it.
    left = D(100) - D(lost["cost"])
    before = score(recipe, [lost, skipped], left)
    assert before["status"] == "budget_too_small" and before["budget_too_small"] == 1 and not before["bankrupt"]
    assert stand()["status"] == "active" and stand()["budget_too_small"] == 1 and stand()["net"] != before["net"]
    # A later game without a usable book sets no budget, so it does not hide the reason.
    unpriced = dict(skipped, reason="book_gap", budget=None)
    assert score(recipe, [lost, skipped, unpriced], left)["status"] == "budget_too_small"


def test_bankrupt_means_no_cash_and_nothing_left_to_settle():
    recipe = KEYS["gap250_pct100"]
    base = dict(ticker="T", side="yes", reason=None, budget="100.0000", requested="100", quantity="100", cost="100",
                fees="1", payout=None, settled=None)
    held = dict(base, state="open")
    lost = dict(base, state="settled", payout="0", settled=utc_iso(at(0, 905)))
    waiting = score(recipe, [held], D(0))
    assert waiting["status"] == "active" and not waiting["bankrupt"] and waiting["balance"] == "100.0000"
    gone = score(recipe, [lost], D(0))
    assert gone["status"] == "bankrupt" and gone["bankrupt"] and gone["bankrupt_since"] == utc_iso(at(0, 905))
    assert score(recipe, [lost], D("0.0001"))["bankrupt"] is False


def test_the_cutoff_is_exactly_300_seconds_before_the_close(world, past):
    """A frame received at the cutoff counts. One received a microsecond later can only fill the order."""
    row = market()
    quotes = [*((s, ".80") for s in range(595, 600)), (600, ".70"), (600.000001, ".60"), (601, ".60")]
    ticks = [index(0, 599, "100100"), index(0, 600, "100250", 0), index(0, 600, "90000", .000001)]
    world.game(frames=[frame(row, 0, s, bids=[(".50", "500")], asks=[(price, "500")]) for s, price in quotes], ticks=ticks)
    ledger, history = past
    finish(history)
    entry, = rows(ledger, "gap250_pct100")
    signal = json.loads(entry["signal"])
    assert D(signal["price"]) == 100250 and signal["tick_ms"] == ms(at(0, 600)) and signal["tick_received"] == utc_iso(at(0, 600))
    assert entry["limit_price"] == "0.70" and D(entry["quantity"]) == D(entry["requested"])
    assert D(entry["cost"]) < D(entry["requested"]) * D("0.65")


def test_every_recorded_market_is_counted_across_batches_and_days(tmp_path, world):
    """More markets than one batch, over two days. Games with recordings are judged, and none is skipped silently."""
    recorded = {0, 95, 96, 99, 100, 109}
    for i in range(110):
        if i in recorded:
            world.game(i, price="100010")
        else:
            world.save(market(i))
    with closing(Ledger(tmp_path / "all.db", "history", at(110, 0), NOW)) as ledger:
        finish(History(world.root, ledger))
        report = coverage(ledger)
        assert (report["expected"], report["games"], report["missing"]) == (110, 110, 0)
        assert report["evaluated"] == len(recorded) and report["excluded_reasons"] == {"brti": 110 - len(recorded)}


def test_reports_and_routes_keep_the_experiments_apart(world, past, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "utc_now", lambda: NOW + ROUND)
    row = world.game()
    ledger, history = past
    finish(history)
    folder = tmp_path / "favorites"
    folder.mkdir()
    publisher = Publisher(ledger, folder)
    publisher.publish(history.state, NOW)
    app = Flask(__name__)
    api.register(app, SimpleNamespace(data_dir=tmp_path))
    client = app.test_client()
    data = client.get(api.ROUTE).json
    assert data["forward"] is None and data["mode"] == "paper" and len(data["recipes"]) == 12
    assert data["history"]["online"] is False and len(data["history"]["recipes"]) == 12
    # The comparison holds aggregates only, so it can be handed to an analyst as it is.
    assert row["ticker"] not in json.dumps(data)
    assert api.overview(folder, NOW)["history"]["online"] is True
    detail = client.get(api.ROUTE + "/history/gap250_pct100").json
    assert detail["rows"][0]["net"] == "23.2224" and detail["curve"] == [[utc_iso(at(0, 905)), "123.2224"]]
    assert client.get(api.ROUTE + "/forward/gap250_pct100").status_code == 503
    assert client.get(api.ROUTE + "/other/gap250_pct100").status_code == 404
    assert client.get(api.ROUTE + "/history/..%2fhistory").status_code == 404
    # The pack names both experiments, keeps the missing one empty and carries no market ticker.
    reply = client.get(api.ROUTE + "/evidence")
    assert reply.status_code == 200 and reply.mimetype == "text/plain" and "attachment" in reply.headers["Content-Disposition"]
    pack = json.loads(reply.text.split("\nEvidence\n", 1)[1])
    assert pack["forward"] is None and len(pack["history"]["combinations"]) == 12 and row["ticker"] not in reply.text
    assert pack["history"]["coverage"]["evaluated"] == 1 and pack["minimum"] == api.MINIMUM
    assert all(c["start"] == "100.0000" and c["bankrupt"] is False and c["bankrupt_since"] is None
               for c in pack["history"]["combinations"])
    (folder / "forward.json").write_text("{broken")
    assert client.get(api.ROUTE).json["forward"] is None
    assert client.post(api.ROUTE).status_code == 405
    # A heartbeat keeps the results and changes only the time and state.
    publisher.publish("Paused by operator", NOW + ROUND)
    later = json.loads((folder / "history.json").read_text())
    assert later["computed_at"] == utc_iso(NOW) and later["recipes"] == data["history"]["recipes"]
    assert sum(len(g) for g in grouped(ledger).values()) == 7
