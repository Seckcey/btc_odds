import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from kalshi_btc_lab.maker_tape import TapeUnavailable, observe
from kalshi_btc_lab.time_utils import utc_iso

TICKER = "KXBTC15M-TEST-00"
OPEN = datetime(2026, 12, 20, tzinfo=timezone.utc)


def book(second, seq, *, snapshot=False, boundary=True, **overrides):
    at = OPEN + timedelta(seconds=second)
    msg = dict(market_ticker=TICKER)
    if snapshot:
        msg.update(yes_dollars_fp=[[".5", "10"]], no_dollars_fp=[[".4", "10"]])
    else:
        msg.update(side="yes", price_dollars=".5", delta_fp="1")
    row = dict(session_id="s", received_at_utc=utc_iso(at), adapter_proc_seq=seq,
               adapter_mono_ns=seq * 100, l2_clear_gen=1, ticker_active=True,
               batch_eval_boundary=boundary, batch_post_degraded=False,
               eval_fee_confirmed=True, eval_fee_multiplier="1", eval_schema_version=2,
               eval_outcome="evaluated", eval_gate_mono_ns=seq * 100 + 1,
               eval_completed_mono_ns=seq * 100 + 2,
               ws_message=dict(type="orderbook_snapshot" if snapshot else "orderbook_delta",
                               sid=1, seq=seq, sending_ts_ms=int(at.timestamp() * 1000), msg=msg))
    row.update(overrides)
    return row


def trade(second=3, trade_id="one", **overrides):
    at = OPEN + timedelta(seconds=second)
    msg = dict(market_ticker=TICKER, trade_id=trade_id, ts_ms=int(at.timestamp()*1000),
               taker_outcome_side="no", yes_price_dollars=".5", no_price_dollars=".5",
               count_fp="2", is_block_trade=False)
    msg.update(overrides)
    return dict(session_id="s", received_at_utc=utc_iso(at), ws_message=dict(type="trade", sid=2, seq=1, msg=msg))


def write_fixture(root, books=None, trades=None, compressed=False):
    """Write a small raw fixture, also usable by practice integration tests."""
    directory = root / "date=2026-12-20" / f"market={TICKER}"
    directory.mkdir(parents=True, exist_ok=True)
    trades = [trade()] if trades is None else trades
    if trades:
        trades = sorted([trade(0, "coverage-start"), *trades, trade(14, "coverage-end")],
                        key=lambda row: row["ws_message"]["msg"]["ts_ms"])
        for seq, row in enumerate(trades, 1):
            row["ws_message"]["seq"] = seq
    for name, rows in (("orderbook_ws", books if books is not None else
                        [book(0, 1, snapshot=True), book(1, 2), book(1.5, 3, boundary=False), book(12.01, 4)]),
                       ("trades_ws", trades)):
        data = "".join(json.dumps(row) + "\n" for row in rows).encode()
        if compressed:
            (directory / f"{name}.jsonl.gz").write_bytes(gzip.compress(data))
        else:
            (directory / f"{name}.jsonl").write_bytes(data)
    return directory


def run(root):
    return observe(root, TICKER, OPEN, OPEN + timedelta(seconds=1),
                   OPEN + timedelta(seconds=2), OPEN + timedelta(seconds=12))


@pytest.mark.parametrize("compressed", [False, True])
def test_detached_arrival_uses_intrabatch_latest_and_quiet_rest(tmp_path, compressed):
    write_fixture(tmp_path, compressed=compressed)
    signal, arrival, prints = run(tmp_path)
    assert signal.yes_bids[Decimal(".5")] == 11
    assert arrival.yes_bids[Decimal(".5")] == 12
    assert prints == [(OPEN + timedelta(seconds=3), "no", Decimal(".5"), Decimal("2"))]


def test_trade_filters_and_duplicate_ids(tmp_path):
    write_fixture(tmp_path, trades=[trade(), trade(), trade(2, "at-arrival"), trade(13, "after"),
                                  trade(4, "block", is_block_trade=True)])
    assert len(run(tmp_path)[2]) == 1


@pytest.mark.parametrize("missing", [False, True])
def test_absent_trade_evidence_excludes(tmp_path, missing):
    directory = write_fixture(tmp_path, trades=[])
    if missing:
        (directory / "trades_ws.jsonl").unlink()
    with pytest.raises(TapeUnavailable, match="Missing trade evidence"):
        run(tmp_path)


def test_valid_trade_outside_window_is_zero(tmp_path):
    write_fixture(tmp_path, trades=[trade(.5)])
    assert run(tmp_path)[2] == []


@pytest.mark.parametrize("change", ["gap", "session", "fee", "future", "degraded", "boundary", "coverage"])
def test_bad_evidence_excludes(tmp_path, change):
    rows = [book(0, 1, snapshot=True), book(1, 2), book(1.5, 3), book(12.01, 4)]
    if change == "gap": rows[2]["ws_message"]["seq"] = 5
    if change == "session": rows[2]["session_id"] = "other"
    if change == "fee": rows[1]["eval_fee_multiplier"] = "2"
    if change == "future": rows[1]["ws_message"]["sending_ts_ms"] += 1000
    if change == "degraded": rows[2]["batch_post_degraded"] = True
    if change == "boundary": rows[1]["batch_eval_boundary"] = False
    if change == "coverage": rows.pop()
    write_fixture(tmp_path, books=rows)
    with pytest.raises(TapeUnavailable):
        run(tmp_path)


def test_coalesced_boundary_carries_confirmed_fee(tmp_path):
    rows = [book(0, 1, snapshot=True), book(1, 2, eval_outcome="coalesced_skip"), book(12.01, 3)]
    for key in ("eval_fee_confirmed", "eval_fee_multiplier", "eval_completed_mono_ns"):
        rows[1].pop(key)
    write_fixture(tmp_path, books=rows)
    assert run(tmp_path)[0].last_seq == 2


def test_broken_history_before_applicable_snapshot_is_ignored(tmp_path):
    rows = [book(-2, 10, snapshot=True, batch_post_degraded=True), book(0, 1, snapshot=True),
            book(1, 2), book(12.01, 3)]
    write_fixture(tmp_path, books=rows)
    assert run(tmp_path)[0].last_seq == 2


def test_crossed_arrival_and_stale_arrival_exclude(tmp_path):
    crossed = book(1.5, 3, boundary=False)
    crossed["ws_message"]["msg"].update(price_dollars=".7", delta_fp="1")
    write_fixture(tmp_path, books=[book(0, 1, snapshot=True), book(1, 2), crossed, book(12.01, 4)])
    with pytest.raises(TapeUnavailable, match="Crossed"):
        run(tmp_path)
    write_fixture(tmp_path, books=[book(0, 1, snapshot=True), book(1, 2), book(12.01, 3)])
    with pytest.raises(TapeUnavailable, match="Stale"):
        observe(tmp_path, TICKER, OPEN, OPEN + timedelta(seconds=1),
                OPEN + timedelta(seconds=3), OPEN + timedelta(seconds=12))


def test_previous_day_snapshot_and_partial_current_tail(tmp_path):
    directory = write_fixture(tmp_path, books=[book(1, 2), book(12.01, 3)])
    prior = tmp_path / "date=2026-12-19" / f"market={TICKER}"
    prior.mkdir(parents=True)
    (prior / "orderbook_ws.jsonl").write_text(json.dumps(book(-.5, 1, snapshot=True)) + "\n")
    with (directory / "orderbook_ws.jsonl").open("ab") as target:
        target.write(b'{"unfinished":')
    assert run(tmp_path)[0].last_seq == 2


@pytest.mark.parametrize("fault", ["session", "gap", "late", "misordered", "missing-time"])
def test_trade_continuity_faults_exclude(tmp_path, fault):
    directory = write_fixture(tmp_path)
    path = directory / "trades_ws.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    row = rows[1]
    if fault == "session": row["session_id"] = "other"
    if fault == "gap": row["ws_message"]["seq"] += 1
    if fault == "late": row["received_at_utc"] = utc_iso(OPEN + timedelta(seconds=8))
    if fault == "misordered": row["ws_message"]["msg"]["ts_ms"] = int((OPEN - timedelta(seconds=1)).timestamp() * 1000)
    if fault == "missing-time": row["ws_message"]["msg"].pop("ts_ms")
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(TapeUnavailable):
        run(tmp_path)


def test_single_pre_window_print_is_not_coverage(tmp_path):
    directory = write_fixture(tmp_path)
    (directory / "trades_ws.jsonl").write_text(json.dumps(trade(0)) + "\n")
    with pytest.raises(TapeUnavailable, match="Incomplete trade coverage"):
        run(tmp_path)


def test_fee_confirmation_cannot_erase_sequence_gap(tmp_path):
    rows = [book(0, 1, snapshot=True), book(.5, 3, eval_fee_confirmed=False), book(1, 4), book(12.01, 5)]
    write_fixture(tmp_path, books=rows)
    with pytest.raises(TapeUnavailable, match="sequence"):
        run(tmp_path)


def test_queue_changes_and_arrival_use_exchange_time(tmp_path):
    delayed = book(2.2, 3, boundary=False)
    delayed["ws_message"]["msg"]["ts_ms"] = int((OPEN + timedelta(seconds=1.8)).timestamp() * 1000)
    changed = book(3.2, 4, eval_outcome="not_scheduled")
    changed["ws_message"]["msg"].update(ts_ms=int((OPEN + timedelta(seconds=3)).timestamp() * 1000), delta_fp="-4")
    write_fixture(tmp_path, books=[book(0, 1, snapshot=True), book(1, 2), delayed, changed, book(12, 5), book(12.01, 6)])
    before, arrival, _, changes = observe(tmp_path, TICKER, OPEN, OPEN + timedelta(seconds=1),
                                         OPEN + timedelta(seconds=2), OPEN + timedelta(seconds=12), queue_side="yes")
    assert arrival.yes_bids[Decimal(".5")] == 12
    assert before.yes_bids[Decimal(".5")] == 11
    assert changes[0] == (OPEN + timedelta(seconds=3), Decimal(8), Decimal(".6"), Decimal(10))
    assert changes[-1][0] == OPEN + timedelta(seconds=12)
