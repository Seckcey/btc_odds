"""Round comparisons use synthetic Desk balances and locally confirmed receipts only."""

from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from apex_live.astra_rounds import capture, compare, format_value, round_summary
from apex_live.orders import intent
from apex_live.tests.astra_round_fixture import Simulation, utc
from apex_live.tests.test_desk import NOW, desk


@pytest.fixture
def simulation(desk):
    desk.control("cap", cap=D("10.00"))
    for slot, recipe, quantity, budget in (
        (1, "settle", 6, "60"), (2, "lower_settle", 4, "40")
    ):
        desk.control("start", slot=slot, recipe=recipe, quantity=quantity, budget=budget)
    return Simulation(desk, int(NOW.timestamp()))


def current(simulation):
    now = simulation.start + 360
    return simulation.record(simulation.desk.view(), simulation.quote(now), now)


def raw(record, label, scope="desk"):
    return record["scopes"][scope]["values"][label][1]


def number(record, label, scope="desk"):
    return D(raw(record, label, scope))


def rows(result):
    return {label: (before, after, delta) for label, before, after, delta in result["rows"]}


def test_current_previous_and_older_rounds_use_observed_balances(simulation):
    records = [*simulation.history, current(simulation)]
    assert [number(r, "Started with") for r in records] == list(map(D, (
        "100", "100.45", "97.22", "97.22", "97.86", "98.42"
    )))
    assert [number(r, "Ended with") for r in simulation.history] == list(map(D, (
        "100.45", "97.22", "97.22", "97.86", "98.42"
    )))
    latest = compare(records)
    assert latest["latest"] and latest["state"] == "Open"
    assert latest["prior"]["end"] == "$98.42"
    assert latest["selected"]["start"] == "$98.42"
    assert latest["selected"]["end"] == "\u2014"
    older = compare(records, end=simulation.history[1]["close"])
    assert not older["latest"]
    assert older["prior"]["end"] == "$100.45"
    assert older["selected"]["end"] == "$97.22"
    assert older["selected"]["gain"] == "\u2212$3.23"
    assert list(latest["ends"]) == [str(r["close"]) for r in reversed(records)]
    assert compare([], scope="desk") is None
    assert compare(records, end=1) is None


def test_no_trade_round_preserves_cash_and_does_not_invent_win_rate(simulation):
    record = simulation.history[2]
    assert record["scopes"]["desk"]["state"] == "No trades"
    assert number(record, "Started with") == number(record, "Ended with") == D("97.22")
    assert number(record, "Round gain / loss") == number(record, "Round fees") == 0
    assert number(record, "Finished trades") == 2
    assert number(record, "Win rate") == 50
    first = simulation.history[0]
    assert raw(first, "Win rate", "2") is None


def test_fees_and_percentages_are_deltas_not_double_counted(simulation):
    record = current(simulation)
    assert number(record, "Fees paid") == D(".22")
    assert number(record, "Round fees") == D(".07")
    assert number(record, "Closed profit") == D("-1.58")
    assert number(record, "Win rate") == 75
    assert number(record, "Finished trades") == 4
    assert number(record, "Losses or ties") == 1
    result = rows(compare(simulation.history, end=simulation.history[1]["close"]))
    assert result["Win rate"] == ("100.0%", "50.0%", "\u221250.0 pts")
    assert result["Round fees"] == ("$0.03", "$0.03", "$0.00")
    assert result["Before fees"] == ("+$0.48", "−$3.20", "−$3.68")
    assert raw(record, "Before fees") is None
    assert format_value("money", ".0001") == "$0.0001"


def test_slot_and_market_values_describe_actual_purchases(simulation):
    record = current(simulation)
    assert set(record["scopes"]) == {"desk", "1", "2", "market"}
    assert number(record, "Free cash") == D("89.35")
    assert number(record, "At risk") == D("9.07")
    assert number(record, "Account cash") == D("114.35")
    assert number(record, "Assigned budget") == 100
    assert number(record, "Round limit") == 10
    assert number(record, "Up exposure") == D("9.07")
    assert number(record, "Up slots") == 2
    assert number(record, "Down exposure") == 0
    assert number(record, "Contracts held") == 10
    assert raw(record, "Pick", "1") == "Up"
    assert number(record, "Contracts bought", "1") == 6
    assert number(record, "Average buy", "1") == 92
    assert number(record, "Cost with fees", "1") == D("5.56")
    assert number(record, "Confirmed", "1") - number(record, "Order sent", "1") == 2
    assert number(record, "Above / below", "market") == 150
    assert number(record, "Seconds left", "market") == 540
    assert number(record, "Up ask", "market") == 92
    assert number(record, "Down ask", "market") == D("8.1")


@pytest.mark.parametrize("age,price_present,asks_present", [
    (-1, False, False), (3, True, True), (4, True, False), (5, False, False)
])
def test_quote_freshness_boundaries(simulation, age, price_present, asks_present):
    now = simulation.start + 360
    market = simulation.quote(now)
    for key in ("price", "asks"):
        market[key]["at"] = (now - age) * 1000
    record = simulation.record(simulation.desk.view(), market, now)
    for label in ("Bitcoin price", "Above / below", "60s average", "Last BTC update"):
        assert (raw(record, label, "market") is not None) == price_present
    for label in ("Up ask", "Down ask"):
        assert (raw(record, label, "market") is not None) == asks_present


def test_missing_quotes_and_target_remain_missing(simulation):
    now = simulation.start + 360
    market = simulation.quote(now)
    market.update(price=None, asks=None)
    market["market"]["target"] = None
    record = simulation.record(simulation.desk.view(), market, now)
    assert all(value[1] is None for label, value in record["scopes"]["market"]["values"].items()
               if label != "Seconds left")
    assert raw(capture(simulation.initial, simulation.desk.view(), market, now), "Account cash") is None


def test_duplicate_samples_group_by_round_and_missing_adjacent_round_is_not_skipped(simulation):
    live = current(simulation)
    duplicate = deepcopy(live)
    duplicate["scopes"]["desk"]["values"]["Account cash"] = ["money", "123"]
    result = compare([*simulation.history, live, duplicate])
    assert len(result["ends"]) == 6
    assert rows(result)["Account cash"][1] == "$123.00"
    gap = [simulation.history[0], live]
    assert compare(gap)["prior"] is None
    assert round_summary(gap)["desk"]["previous"] is None
    summary = round_summary([*simulation.history, live])
    assert set(summary) == {"desk", "1", "2"}
    assert {key: D(value) for key, value in summary["desk"].items()} == {
        "start": D("98.42"), "previous": D("98.42"), "gain": D(".56"),
        "fees": D(".04"), "gross": D(".60")
    }


def test_pending_buy_is_neither_confirmed_purchase_nor_loss(simulation):
    simulation.tick(simulation.end)
    slot = simulation.desk.slots[1]
    order = intent(simulation.ticker, "yes", D(6), D(".92"), "buy",
                   utc(simulation.end).isoformat(), utc(simulation.start + 1))
    simulation.desk.save(dict(slot, pending=order), None)
    live = simulation.desk.view()
    record = current(simulation)
    assert number(record, "Pending buys") > 0
    assert number(record, "At risk") == number(record, "Contracts held") == 0
    assert number(record, "Waiting to buy", "1") == 6
    assert raw(record, "Contracts bought", "1") is None
    assert raw(record, "Average buy", "1") is None
    assert raw(record, "Round gain / loss") is None
    now = simulation.end - 1
    waiting = simulation.record(live, simulation.quote(now), now, settled=live)
    assert waiting["scopes"]["desk"]["state"] == "Waiting"
    assert raw(waiting, "Ended with") is None


def test_late_settlement_replaces_waiting_without_reconstructing_opening_cash(simulation):
    now = simulation.end - 1
    before_settlement = simulation.desk.view()
    waiting = simulation.record(before_settlement, simulation.quote(now), now, before_settlement)
    assert waiting["scopes"]["desk"]["state"] == "Waiting"
    assert raw(waiting, "Round gain / loss") is None
    simulation.close(True)
    settled = simulation.history[-1]
    assert settled["scopes"]["desk"]["state"] == "Settled"
    assert number(settled, "Started with") == D("98.42")
    assert number(settled, "Ended with") == D("99.35")
    assert number(settled, "Round gain / loss") == D(".93")
    result = compare([waiting, settled])
    assert len(result["ends"]) == 1 and result["state"] == "Settled"


@pytest.mark.parametrize("change", ["basis", "recipe", "cash", "new_slot", "old_holding"])
def test_noncomparable_allocations_never_become_trading_profit(simulation, change):
    simulation.tick(simulation.end)
    start, live = deepcopy(simulation.initial), simulation.desk.view()
    if change == "basis":
        live["slots"][0]["basis"] = "999"
    elif change == "recipe":
        live["slots"][0]["recipe"] = "lower_settle"
    elif change == "cash":
        live["slots"][0]["available"] += 1
    elif change == "new_slot":
        live["slots"][2].update(funded=True, running=True, available=D(5), basis="5")
    else:
        start["slots"][0]["position"] = {"qty": "1", "side": "yes"}
    now = simulation.start + 10
    record = capture(start, live, simulation.quote(now), now, settled=live)
    assert record["scopes"]["desk"]["state"] == "Not comparable"
    assert raw(record, "Round gain / loss") is None


def test_purchase_lookup_ignores_other_slot_market_and_action(simulation):
    now = simulation.start + 360
    live = simulation.desk.view()
    bought = next(h for h in live["history"] if h["action"] == "Bought" and h["slot"] == 1)
    unrelated = [dict(bought, slot=2, qty="999"), dict(bought, ticker="OTHER", qty="999"),
                 dict(bought, action="Sold", qty="999")]
    live["history"] = unrelated + live["history"]
    record = simulation.record(live, simulation.quote(now), now)
    assert number(record, "Contracts bought", "1") == 6
    live["history"] = unrelated
    record = simulation.record(live, simulation.quote(now), now)
    assert raw(record, "Contracts bought", "1") is None
    assert raw(record, "Cost with fees", "1") is None


def test_round_output_does_not_leak_private_fields(simulation):
    live = simulation.desk.view()
    live.update(balance="PRIVATE_SENTINEL", owner_key="PRIVATE_SENTINEL")
    for slot in live["slots"]:
        slot.update(status="PRIVATE_SENTINEL", order_ref="PRIVATE_SENTINEL", receipt="PRIVATE_SENTINEL")
    live["history"].append({"action": "PRIVATE_SENTINEL", "payload": "PRIVATE_SENTINEL"})
    now = simulation.start + 360
    record = simulation.record(live, simulation.quote(now), now)
    serialized = json.dumps([record, compare([record]), round_summary([record])])
    for private in ("PRIVATE_SENTINEL", simulation.ticker, "order_ref", "owner_key", "payload"):
        assert private not in serialized


def test_capture_boundaries_and_rollover_preserve_each_round(simulation):
    for now in (simulation.start - 1, simulation.end):
        with pytest.raises(ValueError, match="outside this round"):
            simulation.record(simulation.desk.view(), simulation.quote(now), now)
    simulation.record(simulation.initial, simulation.quote(simulation.start), simulation.start)
    previous_end = simulation.end
    market = simulation.tick(previous_end + 900)
    assert len(simulation.history) == 7
    assert simulation.start == previous_end + 900
    assert simulation.history[-1]["scopes"]["desk"]["state"] == "No trades"
    assert market["market"]["open"] == simulation.start * 1000
    assert simulation.history[-2]["close"] == previous_end
    assert number(simulation.history[-2], "Ended with") == D("99.35")
