"""Synthetic maker comparison economics; no collector, network, or account writes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from kalshi_btc_lab import maker
from kalshi_btc_lab.maker_tape import TapeUnavailable
from kalshi_btc_lab.orderbook import OrderBookState
from kalshi_btc_lab.time_utils import utc_iso

NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
TICKER = "KXBTC15M-TEST-00"
ARRIVAL = NOW + maker.DELAY
DEADLINE = NOW + maker.WINDOW


def book(side="yes", bids=((".50", "2"),), asks=((".60", "20"),)):
    """Build complementary L2 ladders in the selected outcome's price space."""
    result = OrderBookState(TICKER)
    own = {D(p): D(n) for p, n in bids}
    opposite = {1 - D(p): D(n) for p, n in asks}
    result.yes_bids, result.no_bids = (own, opposite) if side == "yes" else (opposite, own)
    return result


def print_at(side="yes", seconds=1, price=".50", qty="1", *, taking=None):
    return (NOW + timedelta(seconds=seconds), taking or ("no" if side == "yes" else "yes"),
            D(price) if side == "yes" else 1 - D(price), D(qty))


def signal(side="yes", key="settle", close=None):
    return dict(at=utc_iso(NOW), opened=utc_iso(NOW - timedelta(minutes=10)),
                close=utc_iso(close or NOW + timedelta(minutes=5)), ticker=TICKER,
                side=side, key=key, limit_price=".80")


@pytest.mark.parametrize("side", ["yes", "no"])
def test_buy_now_walks_visible_depth_up_to_limit_and_size(side):
    ladder = book(side, asks=((".60", "2"), (".61", "3"), (".62", "99")))
    purchase = maker.buy_now(ladder, side, D(7), D(".61"))
    assert purchase.qty == 5
    assert purchase.gross == D("3.03")
    capped = maker.buy_now(ladder, side, D(4), D(".80"))
    assert capped.qty == 4
    assert capped.gross == D("2.42")
    assert maker.buy_now(ladder, side, D(4), D(".59")).qty == 0


@pytest.mark.parametrize("side", ["yes", "no"])
def test_visible_queue_requires_observed_aggressor_sales(side):
    trades = [print_at(side, qty="2"), print_at(side, seconds=2, qty="10", taking=side),
              print_at(side, seconds=3, price=".51", qty="10")]
    waiting, reason = maker.buy_wait(book(side), side, D(7), D(".5"), trades, ARRIVAL, DEADLINE)
    assert waiting.qty == waiting.gross == waiting.fee == 0
    assert "No purchase" in reason
    assert "2 contracts ahead" in reason


@pytest.mark.parametrize("side", ["yes", "no"])
def test_queue_then_partial_fill_preserves_limit_price(side):
    trades = [print_at(side, qty="1"), print_at(side, seconds=2, qty="3.5")]
    waiting, reason = maker.buy_wait(book(side), side, D(7), D(".5"), trades, ARRIVAL, DEADLINE)
    assert waiting.qty == D("2.5")
    assert waiting.gross == D("1.25")
    assert waiting.fee == 0
    assert "rest expired" in reason


@pytest.mark.parametrize("side", ["yes", "no"])
def test_trade_through_clears_queue_but_only_observed_volume_fills(side):
    ladder = book(side, bids=((".50", "100"),))
    waiting, _ = maker.buy_wait(ladder, side, D(7), D(".5"),
                               [print_at(side, price=".49", qty="1")], ARRIVAL, DEADLINE)
    assert waiting.qty == 1
    assert waiting.gross == D(".50")


def test_wait_interval_is_open_at_arrival_closed_at_deadline_and_size_capped():
    trades = [print_at(seconds=.25, qty="99"), print_at(seconds=10, qty="4"),
              print_at(seconds=10.001, qty="99")]
    waiting, _ = maker.buy_wait(book(bids=()), "yes", D(7), D(".5"), trades, ARRIVAL, DEADLINE)
    assert waiting.qty == 4
    full, _ = maker.buy_wait(book(bids=()), "yes", D(3), D(".5"), trades, ARRIVAL, DEADLINE)
    assert full.qty == 3


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("ask", [".49", ".50"])
def test_wait_rejects_crossing_or_touching_at_arrival(side, ask):
    waiting, reason = maker.buy_wait(book(side, asks=((ask, "20"),)), side, D(7), D(".50"),
                                   [print_at(side, qty="99")], ARRIVAL, DEADLINE)
    assert waiting.qty == 0
    assert "rejected" in reason


def test_no_prints_never_fabricate_a_fill():
    waiting, _ = maker.buy_wait(book(bids=()), "yes", D(7), D(".50"), [], ARRIVAL, DEADLINE)
    assert waiting.recorded() == dict(qty="0", gross="0", fee="0", net=None)


def test_taker_fee_and_maker_fee_are_distinct_and_settlement_includes_fees():
    # Seven at .50: 0.07 * 7 * .5 * .5 = .1225 taker fee.
    now = maker.buy_now(book(asks=((".50", "7"),)), "yes", D(7), D(".50"))
    wait, _ = maker.buy_wait(book(bids=()), "yes", D(7), D(".50"),
                             [print_at(qty="7")], ARRIVAL, DEADLINE)
    assert now.fee == D(".1225") and wait.fee == 0
    pair = dict(now=now.recorded(), wait=wait.recorded())
    assert pair["now"]["net"] is None
    won = maker.settled(deepcopy(pair), "yes", "yes")
    lost = maker.settled(deepcopy(pair), "yes", "no")
    assert D(won["now"]["net"]) == D("3.3775")
    assert D(won["wait"]["net"]) == D("3.5")
    assert D(lost["now"]["net"]) == D("-3.6225")
    assert D(lost["wait"]["net"]) == D("-3.5")
    with pytest.raises(ValueError):
        maker.settled(pair, "yes", None)


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("key,size", [("settle", 7), ("lower_settle", 3)])
def test_compare_respects_original_ceiling_and_bid(monkeypatch, tmp_path, side, key, size):
    before = book(side, asks=((".60", "7"), (".80", "100")))
    standing = book(side, asks=((".60", "2"), (".61", "100")))
    seen = []
    def observe(*args, queue_side):
        assert queue_side == side
        seen.append(args)
        return before, standing, [print_at(side, qty="100")], []
    monkeypatch.setattr(maker, "observe", observe)
    pair = maker.compare(tmp_path, signal(side, key))
    assert D(pair["limit"]) == D(".80")
    assert D(pair["bid"]) == D(".50")
    assert D(pair["now"]["qty"]) == size
    assert D(pair["now"]["gross"]) == D("1.2") + (size - 2) * D(".61")
    assert D(pair["wait"]["qty"]) == size
    assert pair["now"]["net"] is pair["wait"]["net"] is None
    assert seen[0][0:2] == (tmp_path, TICKER)
    assert seen[0][-3:] == (NOW, ARRIVAL, DEADLINE)


def test_compare_rejects_late_signal_before_observing(monkeypatch, tmp_path):
    def unexpected(*args):
        pytest.fail("A too-late signal must not read tapes")
    monkeypatch.setattr(maker, "observe", unexpected)
    with pytest.raises(TapeUnavailable, match="Too little time"):
        maker.compare(tmp_path, signal(close=NOW + timedelta(seconds=60.25)))


def test_compare_shortens_wait_at_final_minute(monkeypatch, tmp_path):
    monkeypatch.setattr(maker, "observe", lambda *args, **kwargs: (book(), book(), [], []))
    pair = maker.compare(tmp_path, signal(close=NOW + timedelta(seconds=65)))
    assert pair["deadline"] == utc_iso(NOW + timedelta(seconds=5))
    assert "ended early" in pair["reason"]


def test_compare_excludes_missing_depth_and_propagates_tape_exclusion(monkeypatch, tmp_path):
    monkeypatch.setattr(maker, "observe", lambda *args, **kwargs: (book(asks=((".6", "1"),)), book(), [], []))
    with pytest.raises(TapeUnavailable, match="do not confirm"):
        maker.compare(tmp_path, signal())
    def unavailable(*args, **kwargs):
        raise TapeUnavailable("Missing trade evidence")
    monkeypatch.setattr(maker, "observe", unavailable)
    with pytest.raises(TapeUnavailable, match="Missing trade evidence"):
        maker.compare(tmp_path, signal())


def record(key="settle", state="settled", qty="7", net="1", wait_qty="0", wait_net="0", at=NOW):
    return dict(key=key, state=state, at=utc_iso(at), ticker=TICKER, side="yes", reason="synthetic",
                now=dict(qty=qty, gross="4", fee=".1", net=net),
                wait=dict(qty=wait_qty, gross="0", fee=".02", net=wait_net))


def test_summary_separates_pending_excluded_missed_wins_avoided_losses_and_partials():
    records = [record(net="2"), record(net="-3"),
               record(key="lower_settle", qty="2", net=".8", wait_qty="1", wait_net=".4"),
               record(state="pending", net=None, wait_net=None),
               dict(key="settle", state="excluded")]
    original = deepcopy(records)
    result = maker.summary(records)
    assert (result["signals"], result["compared"], result["pending"], result["excluded"]) == (5, 3, 1, 1)
    assert result["missed_wins"] == result["avoided_losses"] == 1
    assert result["now"] == dict(net="-0.2", fees="0.3", filled=3, partial=1, wins=2)
    assert result["wait"] == dict(net="0.4", fees="0.06", filled=1, partial=1, wins=1)
    assert D(result["delta"]) == D(".6")
    assert result["rounds"] == 1 and D(result["mean"]) == D(".2")
    assert result["exclusions"] == {"Unknown": 1}
    assert records == original


def test_report_groups_recipes_and_shows_latest_pending_without_counting_as_settled():
    records = [record(), record(key="lower_settle", qty="3", net="-1"),
               record(state="pending", net=None, wait_net=None, at=NOW + timedelta(seconds=1))]
    report = maker.report(records, started=utc_iso(NOW), now=NOW, ticker=TICKER, state="running")
    rows = {row["key"]: row for row in report["rows"]}
    assert set(rows) == {"settle", "lower_settle"}
    assert rows["settle"]["quantity"] == 7 and rows["lower_settle"]["quantity"] == 3
    assert rows["settle"]["latest"]["state"] == "pending"
    assert rows["settle"]["compared"] == rows["settle"]["pending"] == 1
    assert report["mode"] == "practice" and report["totals"]["compared"] == 2
    empty = maker.report([], started=None, now=NOW, ticker=None, state="waiting")
    assert all(row["latest"] is None for row in empty["rows"])
    assert empty["totals"]["signals"] == 0


@pytest.mark.parametrize("side", ["yes", "no"])
def test_cancellations_and_crossing_sellers_do_not_double_count(side):
    t = NOW + timedelta(seconds=1)
    later = t + timedelta(milliseconds=1)
    changes = [(t, D(1), D(".61"), D(20)), (later, D(6), D(".62"), D(10))]
    fill, _ = maker.buy_wait(book(side), side, D(7), D(".50"),
                             [print_at(side, seconds=2, qty="3")], ARRIVAL, DEADLINE, changes)
    assert fill.qty == 2
    changes = [(t, D(0), D(".50"), D(2)), (later, D(0), D(".49"), D(2))]
    fill, reason = maker.buy_wait(book(side), side, D(7), D(".50"),
                                  [print_at(side, seconds=2, qty="1")], ARRIVAL, DEADLINE, changes)
    assert fill.qty == 2 and "seller" in reason
    # Print and corresponding depth change at the same ms refer to a single trade.
    fill, _ = maker.buy_wait(book(side), side, D(7), D(".50"),
                             [print_at(side, qty="2")], ARRIVAL, DEADLINE,
                             [(t, D(0), D(".60"), D(5))])
    assert fill.qty == 0
