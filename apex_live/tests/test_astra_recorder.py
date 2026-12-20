"""Recorder persistence and settlement use synthetic Desk samples only."""

from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from apex_live.astra_recorder import LIMIT, Recorder
from apex_live.tests.astra_round_fixture import Simulation
from apex_live.tests.test_desk import NOW, desk


@pytest.fixture
def sim(desk):
    desk.control("cap", cap=D("10"))
    for n, recipe, qty, budget in ((1, "settle", 6, "60"), (2, "lower_settle", 4, "40")):
        desk.control("start", slot=n, recipe=recipe, quantity=qty, budget=budget)
    return Simulation(desk, int(NOW.timestamp()))


def value(row, name, scope="desk"):
    return row["scopes"][scope]["values"][name][1]


def observe(recorder, sim, when, view=None):
    return recorder.observe(sim.desk.view() if view is None else view, sim.quote(when), when)


def begin(recorder, sim):
    observe(recorder, sim, sim.start, sim.initial)
    return observe(recorder, sim, sim.end - 1)[1]


def test_join_mid_round_never_guesses_opening_or_calls_purchase_a_loss(sim, tmp_path):
    recorder = Recorder(tmp_path)
    previous, current = observe(recorder, sim, sim.start + 400)
    assert previous is None
    assert value(current, "Started with") is None
    assert value(current, "Round gain / loss") is None
    assert D(value(current, "At risk")) == D("9.07")
    assert not (tmp_path / "archive.json").exists()
    sim.close(True)
    assert observe(recorder, sim, sim.end) == (None, None)
    row = recorder.history[-1]
    assert D(value(row, "Ended with")) == D("99.35")
    assert value(row, "Round gain / loss") is None
    assert row["scopes"]["desk"]["state"] == "Not comparable"


def test_terminal_settlement_preserves_preclose_prices_picks_and_sample_time(sim, tmp_path):
    recorder = Recorder(tmp_path)
    before = begin(recorder, sim)
    sim.close(True)
    assert observe(recorder, sim, sim.end) == (None, None)
    row = recorder.history[-1]
    assert D(value(row, "Ended with")) == D("99.35")
    assert D(value(row, "Round gain / loss")) == D(".93")
    assert D(value(row, "Round fees")) == D(".07")
    assert D(value(row, "Before fees")) == 1
    for scope, label in (("1", "Contracts bought"), ("1", "Pick"), ("1", "Average buy"),
                         ("desk", "At risk"), ("desk", "Free cash"), ("market", "Bitcoin price")):
        assert value(row, label, scope) == value(before, label, scope)
    assert value(row, "Contracts bought", "1") == "6"
    assert row["sampled"] == sim.end - 1 and row["settled_at"] == sim.end
    assert value(row, "Account cash") is None


def test_delayed_settlement_repairs_next_opening_only_after_verification(sim, tmp_path):
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    old_close, old_ticker = sim.end, sim.ticker
    sim.open(old_close, [])
    previous, current = observe(recorder, sim, sim.start)
    assert previous["scopes"]["desk"]["state"] == "Waiting"
    assert value(previous, "Ended with") is None
    assert value(current, "Started with") is None
    sim.desk.settle(old_ticker, D(10))
    previous, current = observe(recorder, sim, sim.start + 5)
    assert D(value(previous, "Ended with")) == D("99.35")
    assert D(value(current, "Started with")) == D("99.35")
    assert value(current, "Round gain / loss") is None


def test_restart_restores_opening_and_unsettled_previous_without_raw_data(sim, tmp_path):
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    end, ticker = sim.end, sim.ticker
    sim.open(end, [])
    observe(recorder, sim, sim.start)
    restored = Recorder(tmp_path)
    assert len(restored.history) == len(restored.waiting) == 1
    sim.desk.settle(ticker, D(10))
    previous, current = observe(restored, sim, sim.start + 2)
    assert D(value(previous, "Round gain / loss")) == D(".93")
    assert D(value(current, "Started with")) == D("99.35")


def test_missing_rounds_and_stale_samples_are_not_fabricated(sim, tmp_path):
    recorder = Recorder(tmp_path)
    observe(recorder, sim, sim.start, sim.initial)
    observe(recorder, sim, sim.start + 400)
    sim.tick(sim.end + 1800)
    previous, current = observe(recorder, sim, sim.start + 1)
    assert previous is None
    assert len(recorder.history) == 1
    assert value(current, "Started with") is None
    old = recorder.history[0]
    assert value(old, "Bitcoin price", "market") is None
    assert value(old, "At risk") is None
    assert D(value(old, "Ended with")) == D("99.35")


def test_allocation_change_retires_unresolvable_waiting_state(sim, tmp_path):
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    view = sim.desk.view()
    view["slots"][0]["basis"] = "999"
    observe(recorder, sim, sim.end, view)
    assert not recorder.waiting
    assert recorder.history[-1]["scopes"]["desk"]["state"] == "Not comparable"
    assert value(recorder.history[-1], "Ended with") is None


def test_new_round_purchase_is_not_used_as_previous_final_cash(sim, tmp_path):
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    sim.close(True)
    sim.open(sim.end, [(1, 6, ".92", ".04")])
    previous, current = observe(recorder, sim, sim.start + 300)
    assert value(previous, "Ended with") is None
    assert value(current, "Started with") is None
    assert value(previous, "Round gain / loss") is None
    assert recorder.waiting


def test_expired_buy_releases_reserve_without_a_loss_or_stuck_round(sim, tmp_path):
    sim.close(True)
    sim.open(sim.end, [(2,4,".87",".03")], waiting=True)
    recorder = Recorder(tmp_path)
    before = begin(recorder, sim)
    assert D(value(before, "Pending buys")) > 0
    sim.open(sim.end, [])
    previous, current = observe(recorder, sim, sim.start)
    assert previous["scopes"]["desk"]["state"] == "Waiting"
    assert value(current, "Started with") is None
    # A confirmed no-fill releases the reserve without changing ledger cash.
    sim.desk.save(dict(sim.desk.slots[2], pending=None), None)
    previous, current = observe(Recorder(tmp_path), sim, sim.start + 4)
    assert previous["scopes"]["desk"]["state"] == "No trades"
    assert D(value(previous, "Round gain / loss")) == 0
    assert D(value(previous, "Ended with")) == D(value(current, "Started with")) == D("99.35")
    assert value(previous, "Free cash") == value(before, "Free cash")


def test_no_trade_round_has_verified_zero_change(sim, tmp_path):
    sim.close(True)
    sim.open(sim.end, [])
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    observe(recorder, sim, sim.end)
    row = recorder.history[-1]
    assert row["scopes"]["desk"]["state"] == "No trades"
    assert D(value(row, "Round gain / loss")) == D(value(row, "Round fees")) == 0


def test_unresolved_order_cannot_grow_the_checkpoint_forever(sim, tmp_path):
    sim.close(True)
    sim.open(sim.end, [(2,4,".87",".03")], waiting=True)
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    for _ in range(8):
        sim.open(sim.end, [])
        observe(recorder, sim, sim.start)
        assert 1 <= len(recorder.waiting) <= 4
        recorder = Recorder(tmp_path)
    old = recorder.history[0]
    assert old["scopes"]["desk"]["state"] == "Not comparable"
    assert value(old, "Ended with") is None
    assert len(recorder.waiting) == 4


def test_unfunded_desk_never_waits_for_a_settlement(sim, tmp_path):
    recorder = Recorder(tmp_path)
    empty = dict(sim.initial, slots=[])
    observe(recorder, sim, sim.start, empty)
    observe(recorder, sim, sim.end, empty)
    assert not recorder.waiting
    assert recorder.history[-1]["scopes"]["desk"]["state"] == "Not comparable"


def test_archive_written_only_on_change_and_history_bounded(sim, tmp_path, monkeypatch):
    from apex_live import astra_recorder
    writes = []
    write = astra_recorder.atomic_json

    def track(path, data):
        writes.append(path.name)
        write(path, data)

    monkeypatch.setattr(astra_recorder, "atomic_json", track)
    recorder = Recorder(tmp_path)
    begin(recorder, sim)
    sim.close(True)
    observe(recorder, sim, sim.end)
    observe(recorder, sim, sim.end + 1)
    assert writes.count("archive.json") == 1
    template = recorder.history[-1]
    for i in range(LIMIT + 2):
        row = deepcopy(template)
        row["close"] += (i + 1) * 900
        recorder._archive(row)
    assert len(recorder.history) == LIMIT
    assert recorder.history[0]["close"] == template["close"] + 3 * 900


@pytest.mark.parametrize("market", [None, {}, {"market": {}}, {"market": {"open": "bad"}}])
def test_invalid_market_never_creates_round(sim, tmp_path, market):
    recorder = Recorder(tmp_path)
    assert recorder.observe(sim.desk.view(), market, sim.start) == (None, None)
    assert recorder.history == [] and recorder.active is None


def test_corrupt_persistence_and_private_input_fields(sim, tmp_path):
    (tmp_path / "archive.json").write_text("{")
    (tmp_path / "checkpoint.json").write_text("{")
    recorder = Recorder(tmp_path)
    view = sim.desk.view()
    view.update(owner_key="PRIVATE_SENTINEL", balance="PRIVATE_SENTINEL")
    for slot in view["slots"]:
        slot.update(order_ref="PRIVATE_SENTINEL", receipt="PRIVATE_SENTINEL", status="PRIVATE_SENTINEL")
    before = deepcopy(view)
    observe(recorder, sim, sim.end - 1, view)
    assert view == before
    sim.close(True)
    observe(recorder, sim, sim.end)
    for path in (tmp_path / "archive.json", tmp_path / "checkpoint.json"):
        body = path.read_text(encoding="utf-8")
        json.loads(body)
        for private in ("PRIVATE_SENTINEL", sim.ticker, "order_ref", "owner_key", "payload", "receipt"):
            assert private not in body
