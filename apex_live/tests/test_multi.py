"""Overlapping position and UI checks using synthetic exchange data only."""

from datetime import timedelta
from decimal import Decimal as D
import json
import sqlite3
import pytest

from apex_live.desk import Desk
from apex_live.exchange import Review
from apex_live.login import issue
from apex_live.orders import exit_plan
from apex_live.reader import LiveRound, snapshot
from apex_live.recipes import QUIET, RECIPES, candidate
from apex_live.tests.test_desk import Fake, TICKER, NOW, OPEN, BASE, quote, fill
from apex_live.web import create_app
from kalshi_btc_lab.time_utils import utc_iso


@pytest.fixture
def desk(tmp_path):
    path = tmp_path / "quote.json"
    path.write_text(json.dumps(quote()))
    desk = Desk(tmp_path, path, Fake(), lambda: NOW)
    yield desk
    desk.db.close()


def start(desk, i, key="hold", cash="25", quantity=10):
    desk.control("start", slot=i, recipe=key, budget=cash, quantity=quantity)


def bought(desk, n=10):
    desk.step()
    assert desk.client.sent[-1]["count"] == "10.00"
    fill(desk, n, str(D(str(n)) * D(".92")), ".05")
    desk.client.expected += D(str(n))


def test_four_slots_share_net_but_only_owner_exits(desk):
    for i, key in enumerate(("hold", "no_stop", "settle", "hold"), 1):
        start(desk, i, key)
    for n in (10, 10, 10, 10):
        bought(desk, n)
    assert len(desk.client.sent) == 4
    assert desk.view()["totals"]["yes"] == D(37)
    desk.control("pause_buys", slot=2)
    desk.feed.write_text(json.dumps(quote(bid=".96")))
    desk.step()
    assert desk.slots[2]["pending"] and desk.client.sent[-1]["reduce_only"]
    fill(desk, 4, "3.84", ".01")
    desk.client.expected -= 4
    desk.step()
    assert desk.client.sent[-1]["count"] == "6.00"
    fill(desk, 6, "5.76", ".02")
    assert not desk.slots[2]["running"]
    assert all(desk.slots[i]["position"]["qty"] == "10" for i in (1, 3, 4))
    desk.control("stop_all")
    restored = Desk(desk.home, desk.feed, desk.client, lambda: NOW + timedelta(minutes=11))
    try:
        restored.client.payout = D(10)
        with pytest.raises(Review):
            restored.step()
        assert all(restored.slots[i]["position"] for i in (1, 3, 4))
        restored.client.payout = D(30)
        restored.step()
        restored.step()
        assert all(
            s["trades"] == 1 and not s["running"] and not s["position"] for s in restored.slots.values()
        )
        assert restored.view()["totals"]["net"] == D("2.57")
        assert restored.view()["totals"]["cash"] == D("102.57")
        assert len(desk.client.sent) == 6
    finally:
        restored.db.close()


def test_pending_reserves_cash_blocks_shared_order_and_survives_stop(desk):
    start(desk, 1)
    start(desk, 2)
    desk.client.fail = True
    desk.tick()
    assert desk.view()["totals"]["reserved"] > 9
    desk.tick()
    assert len(desk.client.sent) == 1 and not desk.slots[2]["pending"]
    desk.control("stop_all")
    fill(desk, "3.50", "3.22", ".02")
    assert not desk.s["running"] and desk.s["position"]["qty"] == "3.50"
    assert desk.view()["totals"]["reserved"] == 0
    assert len(desk.client.sent) == 1


def test_explicit_reallocation_and_slot_switch_do_not_refill(desk):
    start(desk, 1)
    bought(desk)
    desk.control("stop")
    for code in ("start", "release"):
        with pytest.raises(Review):
            desk.control(code, slot=1)
    desk.clock = lambda: NOW + timedelta(minutes=12)
    desk.client.payout = D(0)
    desk.step()
    desk.clock = lambda: NOW
    desk.control("start", recipe="settle", quantity=5)
    assert D(desk.s["cash"]) == D("15.75")
    desk.control("stop")
    desk.control("release")
    assert D(desk.s["cash"]) == 0 and D(desk.s["net"]) == D("-9.25")
    start(desk, 1, "no_stop", "11", 5)
    assert D(desk.s["cash"]) == 11 and desk.s["trades"] == 1
    assert desk.s["last_market"] == TICKER
    assert D(desk.s["results"]["hold"]["net"]) == D("-9.25")
    assert desk.s["results"]["no_stop"]["trades"] == 0


def test_combined_cash_limit_and_round_ceiling(desk):
    start(desk, 1, "no_stop")
    with pytest.raises(Review):
        start(desk, 2, cash="100.01")
    start(desk, 2)
    desk.control("cap", cap=D("18.00"))
    bought(desk)
    desk.step()
    assert len(desk.client.sent) == 1
    assert "limit" in desk.statuses[2]
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.step()
    assert desk.client.sent[-1]["reduce_only"]
    fill(desk, 10, "9.7", ".02")
    desk.feed.write_text(json.dumps(quote()))
    desk.step()
    assert len(desk.client.sent) == 2
    assert desk.spent(TICKER) == D("9.25")


def test_opposing_buy_cannot_liquidate_stopped_slot(desk):
    start(desk, 1)
    bought(desk)
    desk.control("stop")
    start(desk, 2)
    q = quote()
    q["bids"] = {"no": [[".919", "500"]], "yes": [[".08", "250"]]}
    q["features"].update(max_no_bid=0.919, max_yes_bid=0.08)
    q["entry"]["side"] = "no"
    desk.feed.write_text(json.dumps(q))
    desk.step()
    assert len(desk.client.sent) == 1
    assert "Opposite" in desk.statuses[2]


def test_only_complete_outside_sale_is_distributed(desk):
    start(desk, 1)
    start(desk, 2)
    bought(desk)
    bought(desk, 5)
    desk.control("stop")
    with pytest.raises(Review):
        desk.control("sync_close", reference=TICKER)
    desk.control("stop_all")
    result = dict(qty="14", gross="13.50", fees=".015", order_ids=["outside"])
    desk.client.verified_manual_exit = lambda pos, rows: result
    with pytest.raises(Review):
        desk.control("sync_close", reference=TICKER)
    result["qty"] = "15"
    desk.control("sync_close", reference=TICKER)
    assert D(desk.s["cash"]) == D("24.74")
    assert D(desk.slots[2]["cash"]) == D("24.845")
    assert desk.view()["totals"]["fees"] == D(".115")
    assert not desk.positions(TICKER)


@pytest.mark.parametrize("key", QUIET)
def test_every_calm_price_rule_rechecks_actual_ladder(key):
    q = quote(OPEN + timedelta(minutes=9))
    recipe = RECIPES[key]
    if key == "later_hold":
        assert not candidate(quote(), recipe, D(10))
    result = candidate(q, recipe, recipe.entry.contracts)
    assert result and result[0] == "yes"
    q["features"]["vol_60"] = 1
    assert candidate(q, recipe, D(5)) is None


@pytest.mark.parametrize(
    "key,price,elapsed,reason",
    [
        ("settle", ".97", 500, None),
        ("hold", ".60", 500, None),
        ("later_hold", ".99", 500, None),
        ("no_stop", ".96", 1, "target"),
        ("no_stop", ".95", 299, None),
        ("no_stop", ".95", 300, "time"),
        ("no_stop", ".50", 10, None),
        ("gap250_pct10", ".99", 500, None),
        ("build_up", ".50", 500, None),
    ],
)
def test_independent_exit_rules(key, price, elapsed, reason):
    p = dict(
        ticker=TICKER,
        side="yes",
        qty="100",
        cost="92.52",
        proceeds="0",
        at=utc_iso(NOW),
        close=quote()["close"],
    )
    req = exit_plan(quote(bid=price), p, NOW + timedelta(seconds=elapsed), key)
    assert (req and req["reason"]) == reason


def test_form_replay_and_unknown_recipes(desk):
    c = create_app(desk).test_client()
    for path in ("/", "/round", "/api/current-round"):
        assert c.get(path, base_url=BASE).status_code == 302
    c.get("/signin", base_url=BASE)

    def post(path, **args):
        with c.session_transaction(base_url=BASE) as sess:
            csrf = sess["csrf"]
        return c.post(path, base_url=BASE, data=dict(csrf=csrf, **args), headers={"Origin": BASE})

    post("/signin", code=issue(desk.home))
    page = c.get("/", base_url=BASE)
    assert page.data.count(b"<option ") == 4 * len(RECIPES) == 132
    assert b"round-tile" in page.data and b"round-tile" in c.get("/round", base_url=BASE).data
    for asset in ("round.js", "round.css"):
        assert c.get("/assets/" + asset, base_url=BASE).status_code == 200
    for key in ("", "gone", "unknown"):
        assert (
            post("/", action="start", recipe=key, slot="2", quantity="10", budget="15", rev="0").status_code
            == 400
        )
    args = dict(action="start", recipe="second_opinion", slot="2", quantity="10", budget="50", rev="0")
    post("/", **args)
    assert desk.slots[2]["running"] and not desk.s["running"]
    post("/", action="stop_all")
    post("/", **args)
    assert not desk.slots[2]["running"] and not desk.client.sent


def test_reader_publishes_observations_and_stale_tile():
    market = dict(Fake().market(TICKER), ticker=TICKER)
    live = LiveRound(market, OPEN)
    late = LiveRound(market, OPEN)
    for sec in range(0, 261):
        ts = OPEN + timedelta(seconds=sec)
        rec = dict(
            session_id="test",
            received_at_utc=utc_iso(ts),
            batch_eval_boundary=True,
            l2_clear_gen=1,
            ticker_active=True,
            eval_fee_confirmed=True,
            eval_fee_multiplier="1",
            ws_message=dict(
                type="orderbook_snapshot",
                sid=1,
                seq=sec,
                sending_ts_ms=int(ts.timestamp() * 1000),
                msg=dict(
                    market_ticker=TICKER, yes_dollars_fp=[[".92", "500"]], no_dollars_fp=[[".073", "500"]]
                ),
            ),
        )
        q = live.consume(rec, ts)
        if sec >= 120:
            delayed = late.consume(rec, ts)
    assert not late.complete and not delayed["features"] and not delayed["entry"]
    assert q["entry"] == dict(side="yes", limit="0.927")
    for key in ("hold", "settle", "no_stop"):
        assert candidate(q, RECIPES[key], D(10)) == ("yes", D(".927"))
    # Two recipes do not need the 3% screen of the others, so they go by the observations alone.
    assert not candidate(dict(q, entry=None), RECIPES["hold"], D(10)) and candidate(dict(q, entry=None), RECIPES["settle"], D(10))
    db = sqlite3.connect(":memory:")
    db.execute("create table markets(ticker, floor_strike_text, strike_type)")
    db.execute("insert into markets values(?,?,?)", (TICKER, "97000", "greater_or_equal"))
    db.execute(
        "create table brti_observations(index_id,channel,source_ts_ms,received_at_utc,value,"
        "avg_60s_value,avg_60s_window_size)"
    )
    db.execute(
        "insert into brti_observations values('BRTI','cfbenchmarks_value',?,?,?,?,?)",
        (int(ts.timestamp() * 1000), utc_iso(ts), "97001", "96998", 60),
    )
    result = snapshot(db, live, ts)
    assert result["price"]["average"] == 96998 and result["asks"]["yes"] == 92.7
    assert result["market"]["target"] == 97000
    assert result["market"]["strike_type"] == "greater_or_equal"
    old = snapshot(db, live, ts + timedelta(seconds=5))
    assert not old["price"] and not old["asks"]
    db.close()
    live.consume(dict(rec, ticker_active=False), ts)
    later = ts + timedelta(seconds=6)
    rec["received_at_utc"] = utc_iso(later)
    rec["ws_message"].update(seq=290, sending_ts_ms=int(later.timestamp() * 1000))
    q = live.consume(rec, later)
    assert q and q["bids"] and not live.complete and not q["features"]
    assert all(candidate(q, r, D(10)) is None for k, r in RECIPES.items() if k in QUIET)


def test_shared_missing_sale_reconciles_only_after_matching_all_purchases(desk):
    from apex_live.exchange import Exchange

    for i in (1, 2):
        start(desk, i, "no_stop" if i == 1 else "hold")
    rows = dict(fills=[], orders=[], market_positions=[], settlements=[])
    for i, n in ((1, 10), (2, 5)):
        desk.step()
        key = "b" + str(i)
        pending = desk.slots[i]["pending"]["payload"]
        rows["fills"].append(
            dict(
                ticker=TICKER,
                order_id=key,
                fill_id="f" + key,
                book_side="bid",
                count_fp=str(n),
                yes_price_dollars=".92",
                fee_cost=".05",
            )
        )
        rows["orders"].append(
            dict(
                ticker=TICKER,
                order_id=key,
                client_order_id=pending["client_order_id"],
                book_side="bid",
                initial_count_fp="10",
                fill_count_fp=str(n),
                status="executed" if n == 10 else "canceled",
                remaining_count_fp="0",
            )
        )
        desk.client.result = dict(qty=str(n), gross=str(D(".92") * n), fees=".05", order_id=key)
        desk.step()
        desk.client.expected += n
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.client.fail = True
    desk.tick()
    assert desk.s["pending"]["payload"]["count"] == "10.00"
    desk.control("stop_all")
    api = object.__new__(Exchange)
    api.key_id = "synthetic"

    def request(path, *, params):
        kind = path.split("/")[-1]
        key = "market_positions" if kind == "positions" else kind
        return {key: [] if params.get("status") == "resting" else rows[key], "cursor": ""}

    api.request = request
    rows["settlements"].append(
        dict(
            ticker=TICKER,
            market_result="yes",
            settled_time=utc_iso(NOW + timedelta(minutes=12)),
            yes_count_fp="15",
            no_count_fp="0",
            revenue_dollars="15",
        )
    )
    restored = Desk(desk.home, desk.feed, api, lambda: NOW + timedelta(minutes=12))
    try:
        missing = rows["fills"].pop()
        with pytest.raises(Review):
            restored.step()
        assert restored.s["pending"] and len(restored.positions(TICKER)) == 2
        rows["fills"].append(missing)
        restored.step()
        assert not restored.positions(TICKER) and not restored.s["pending"]
        assert D(restored.s["cash"]) == D("25.75") and D(restored.slots[2]["cash"]) == D("25.35")
        assert restored.view()["totals"]["net"] == D("1.10")
    finally:
        restored.db.close()


def test_the_first_versions_row_keeps_its_order_and_money_and_asks_for_a_recipe(desk):
    desk.control("start")
    desk.step()
    prior = {
        k: v
        for k, v in desk.s.items()
        if k not in ("slot", "rev", "budget", "quantity", "basis", "recipe", "results")
    }
    prior["pending"].pop("reserve")
    prior.update(cash="112.50", net="12.50", fees="4.40", trades=20, wins=13)
    with desk.db:
        desk.db.execute("update account set body=? where id=1", (json.dumps(prior),))
    restored = Desk(desk.home, desk.feed, desk.client, lambda: NOW)
    try:
        assert restored.s["recipe"] == "removed" and restored.s["budget"] == "100"
        assert restored.view()["totals"]["reserved"] == 100
        assert not any(s["running"] for s in restored.slots.values())
        fill(restored, 10, "9.20", ".05")
        assert D(restored.s["cash"]) == D("103.25") and len(restored.client.sent) == 1
        # What its recipe earned stays with it, under a name nobody can choose.
        assert restored.s["results"] == {"removed": dict(net="12.50", fees="4.45", trades=20, wins=13)}
        assert "removed" not in RECIPES
    finally:
        restored.db.close()


def test_unfunded_setup_upload_preserves_saved_connection(desk, monkeypatch):
    from io import BytesIO

    desk.client = None

    def adapter(key, pem):
        assert key == "synthetic" and pem == b"synthetic-file"
        return Fake()

    monkeypatch.setattr("apex_live.desk.Exchange", adapter)
    c = create_app(desk).test_client()
    c.get("/signin", base_url=BASE)

    def post(path, **values):
        with c.session_transaction(base_url=BASE) as session:
            token = session["csrf"]
        return c.post(path, base_url=BASE, headers={"Origin": BASE}, data=dict(csrf=token, **values))

    post("/signin", code=issue(desk.home))
    assert b'enctype="multipart/form-data"' in c.get("/", base_url=BASE).data
    assert post("/", action="connect", key_id="synthetic").status_code == 303
    assert not desk.client
    post("/", action="connect", key_id="synthetic", key_file=(BytesIO(b"synthetic-file"), "sample.txt"))
    assert desk.view()["connected"] and not desk.client.sent
    restored = Desk(desk.home, desk.feed)
    assert restored.view()["connected"] and restored.view()["totals"]["running"] == 0
    restored.db.close()


def test_unexpected_charge_keeps_position_and_allows_exit(desk):
    start(desk, 1, "no_stop", cash="9.30")
    desk.step()
    fill(desk, 10, "9.20", ".11")
    assert D(desk.s["cash"]) == D("-.01") and desk.s["position"]
    desk.client.expected = D(10)
    desk.feed.write_text(json.dumps(quote(bid=".99")))
    desk.step()
    assert desk.client.sent[-1]["reduce_only"]
    fill(desk, 10, "9.90", ".01")
    assert D(desk.s["cash"]) == D("9.88") and desk.s["trades"] == 1


def test_outside_order_is_counted_once_and_allows_verified_same_round_entry(desk):
    from apex_live.exchange import Exchange

    start(desk, 1)
    bought(desk)
    desk.control("stop")
    api = object.__new__(Exchange)
    fills = [
        dict(
            fill_id="f1",
            order_id="synthetic",
            book_side="bid",
            count_fp="10",
            yes_price_dollars=".92",
            fee_cost=".05",
        ),
        dict(
            fill_id="f2",
            order_id="outside",
            book_side="ask",
            count_fp="10",
            yes_price_dollars=".85",
            fee_cost=".09",
        ),
    ]
    api.pages = lambda path, *a, **kw: fills if path == "fills" else []
    desk.client.verified_manual_exit = api.verified_manual_exit
    desk.client._remaining_fills = api._remaining_fills
    desk.control("sync_close", reference=TICKER)
    assert [r["order_id"] for r in desk.recorded(TICKER)] == ["synthetic", "outside"]
    start(desk, 2)
    desk.step()
    assert desk.slots[2]["pending"] and len(desk.client.sent) == 2


@pytest.mark.parametrize("status", [429, 500, 503, "connect", "timeout"])
def test_rejection_versus_ambiguous_response(desk, status):
    import httpx

    def failed(req):
        if status == "connect":
            raise httpx.ConnectTimeout("before send")
        if status == "timeout":
            raise httpx.ReadTimeout("after send")
        httpx.Response(status, request=httpx.Request("POST", "https://example.invalid")).raise_for_status()

    desk.client.submit = failed
    start(desk, 1)
    desk.tick()
    assert bool(desk.s["pending"]) == (status in (500, 503, "timeout"))
    assert desk.s["last_market"] == TICKER
    if not desk.s["pending"]:
        assert not desk.s["running"]


@pytest.mark.parametrize("held", [False, True])
def test_unknown_buy_waits_for_finalized_unambiguous_market(desk, held):
    from apex_live.exchange import Exchange

    if held:
        start(desk, 1, "hold")
        bought(desk)
    start(desk, 2)
    desk.client.fail = True
    desk.tick()
    assert desk.slots[2]["pending"]
    market = dict(
        ticker=TICKER,
        status="closed",
        result="yes",
        close_time=quote()["close"],
        settlement_ts=utc_iso(NOW + timedelta(minutes=11)),
    )
    data = dict(orders=[], fills=[], settlements=[], market_positions=[])
    if held:
        data["orders"].append(
            dict(
                ticker=TICKER,
                order_id="synthetic",
                client_order_id="other",
                status="executed",
                initial_count_fp="10",
                fill_count_fp="10",
                remaining_count_fp="0",
                book_side="bid",
            )
        )
        data["fills"].append(
            dict(
                ticker=TICKER,
                fill_id="f1",
                order_id="synthetic",
                book_side="bid",
                count_fp="10",
                yes_price_dollars=".92",
                fee_cost=".05",
            )
        )
        data["settlements"].append(
            dict(
                ticker=TICKER,
                market_result="yes",
                settled_time=market["settlement_ts"],
                yes_count_fp="10",
                no_count_fp="0",
                revenue_dollars="10",
            )
        )

    def request(path, *, params=None):
        if path == "/markets/" + TICKER:
            return {"market": market}
        kind = path.split("/")[-1]
        field = "market_positions" if kind == "positions" else kind
        return {field: [] if params.get("status") else data[field], "cursor": ""}

    api = object.__new__(Exchange)
    api.key_id = "synthetic"
    api.request = request
    restored = Desk(desk.home, desk.feed, api, lambda: NOW + timedelta(minutes=12))
    try:
        restored.step()
        assert restored.slots[2]["pending"]
        market["status"] = "finalized"
        data["market_positions"].append(dict(ticker=TICKER, position_fp="2"))
        with pytest.raises(Review):
            restored.step()
        assert restored.slots[2]["pending"]
        data["market_positions"].clear()
        restored.step()
        assert not restored.slots[2]["pending"] and not restored.slots[2]["running"]
        assert D(restored.slots[2]["cash"]) == 25 and restored.slots[2]["trades"] == 0
        if held:
            restored.step()
            assert D(restored.s["cash"]) == D("25.75") and not restored.s["position"]
    finally:
        restored.db.close()


def test_two_simultaneous_starts_cannot_claim_the_same_cash(desk):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)

    def check():
        barrier.wait(timeout=3)
        return D(100)

    desk.client.balance = check

    def allocate(i):
        try:
            start(desk, i, cash="75")
        except Review:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(allocate, [1, 2])) == 1
    assert desk.view()["totals"]["budget"] == 75
    first = desk.s["rev"]
    desk.control("cap", cap=D(50), revision=0)
    assert desk.s["rev"] == first and desk.view()["cap_rev"] == 1
    with pytest.raises(Review):
        desk.control("cap", cap=None, revision=0)


@pytest.mark.parametrize("partial", [True, False])
def test_tiny_sale_with_negative_net_still_reconciles(desk, partial):
    start(desk, 1, "no_stop")
    desk.step()
    fill(desk, "1.01" if partial else ".01", ".9292" if partial else ".0092", ".0001")
    desk.client.expected = D("1.01" if partial else ".01")
    desk.clock = lambda: NOW + timedelta(minutes=5)
    desk.feed.write_text(json.dumps(quote(desk.clock(), bid=".001")))
    desk.step()
    assert desk.s["pending"]["payload"]["reduce_only"]
    fill(desk, ".01", ".00001", ".00011")
    assert not desk.s["pending"]
    if partial:
        assert D(desk.s["position"]["proceeds"]) == D("-.00010")
        assert desk.view()["exposure"] == D(".9294")
        desk.client.expected = D(1)
        desk.step()
        fill(desk, "1", ".001", ".0001")
    assert desk.s["trades"] == 1 and not desk.s["position"]
    assert D(desk.s["cash"]) == 25 + D(desk.s["net"])


def test_worker_failure_requests_process_restart_and_preserves_receipt(desk, monkeypatch):
    from apex_live import web

    start(desk, 1)
    desk.step()
    saved = desk.view()["order_ref"]
    exits = []

    def failure():
        raise sqlite3.OperationalError("synthetic persistent database failure")

    monkeypatch.setattr(desk, "run", failure)
    monkeypatch.setattr(web.os, "_exit", exits.append)
    with pytest.raises(sqlite3.OperationalError):
        web.run_worker(desk)
    assert exits == [1]
    restored = Desk(desk.home, desk.feed, desk.client, lambda: NOW)
    try:
        restored.step()
        assert restored.view()["order_ref"] == saved and len(desk.client.sent) == 1
    finally:
        restored.db.close()


def test_stalled_worker_warns_and_cannot_resume(desk, monkeypatch):
    start(desk, 1)
    bought(desk)
    desk.control("stop")
    monkeypatch.setattr(desk, "worker_ok", lambda: False)
    assert create_app(desk).test_client().get("/health", base_url=BASE).status_code == 503
    with pytest.raises(Review):
        desk.control("resume_sales", reference=TICKER)
    assert not desk.s["running"]
