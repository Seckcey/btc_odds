"""All exchange traffic here is synthetic, including lost acknowledgments."""

from base64 import b64decode
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json
from threading import Event, Thread

from cryptography.hazmat.primitives.asymmetric import ed25519
import httpx
import pytest

from apex_live.desk import Desk, intent
from apex_live.exchange import Exchange, Review, time_left
from apex_live.login import issue
from apex_live.web import create_app
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES
from kalshi_btc_lab.time_utils import utc_iso

TICKER = "KXBTC15M-26DEC182115-15"
OPEN = datetime(2026,12,19,2,tzinfo=UTC)
NOW = OPEN + timedelta(minutes=5)
BASE = "http://127.0.0.1:14516"


def quote(now=NOW, bid=".919"):
    return {"ticker":TICKER,"open":utc_iso(OPEN),"close":utc_iso(OPEN+timedelta(minutes=15)),
            "stamp":utc_iso(now),"exchange_ms":int(now.timestamp()*1000),"fee":"1",
            "features":{"max_yes_bid":.919,"max_no_bid":.08,"delta_30_yes":0,"vol_60":0,
                        "dip_yes":0,"dip_no":0,"usable_books_60s":25},
            "entry":{"side":"yes","limit":".920"},"bids":{"yes":[[bid,"500"]],"no":[[".08","250"]] }}


class Fake:
    key_id = "synthetic"
    available = D(125)
    payout = None
    fail = False
    expected = D(0)
    result = None

    def __init__(self):
        self.sent = []

    def market(self,ticker):
        return {"open_time":quote()["open"], "close_time":quote()["close"],"price_ranges":DEFAULT_TAPERED_PRICE_RANGES,
                "floor_strike":97000, "strike_type":"greater_or_equal"}

    def balance(self):
        return self.available

    def check_position(self,ticker,expected):
        assert ticker == TICKER and self.expected == expected

    def submit(self,payload):
        time_left()
        self.sent.append(payload)
        if self.fail:
            raise httpx.ReadTimeout("simulated response loss")
        return dict(remaining_count="0.00",order_id="accepted",client_order_id=payload["client_order_id"])

    def resolve(self,pending):
        return self.result

    def verified_unsent_buy(self, pos, pending, rows):
        return False

    def settlement(self,position):
        return self.payout


@pytest.fixture
def desk(tmp_path):
    path=tmp_path/"quote.json"
    path.write_text(json.dumps(quote()))
    desk = Desk(tmp_path,path,Fake(),lambda:NOW)
    yield desk
    desk.db.close()


def fill(desk,n,gross,fees):
    desk.client.result = dict(qty=str(n),gross=str(gross),fees=str(fees),order_id="synthetic")
    desk.step()
    desk.client.result = None


def test_pause_buys_recovers_after_feed_outage_and_finishes_stopped(desk):
    desk.control("start", recipe="no_stop")
    desk.step()
    fill(desk,100,92,.52)
    desk.client.expected = D(100)
    desk.control("pause_buys")
    desk.feed.unlink()
    desk.tick()
    assert desk.s["running"] and desk.s["exits_only"] and len(desk.client.sent) == 1
    restored = Desk(desk.home, desk.feed, desk.client, lambda:NOW)
    try:
        assert restored.view()["exposure"] == D("92.52")
        desk.feed.write_text(json.dumps(quote(bid=".97")))
        restored.step()
        assert restored.client.sent[-1]["reduce_only"]
        fill(restored,100,97,.21)
        assert not restored.s["running"] and not restored.s["position"]
        assert D(restored.s["cash"]) == D("104.27")
    finally:
        restored.db.close()


def test_missing_order_cannot_clear_even_on_explicit_recheck(desk):
    desk.control("start")
    desk.step()
    ref = desk.view()["order_ref"]
    desk.control("stop")
    desk.clock = lambda: NOW + timedelta(hours=1)
    desk.control("recheck", reference=ref)
    assert desk.s["pending"] and len(desk.client.sent) == 1 and not desk.s["running"]
    with pytest.raises(Review):
        desk.control("recheck", reference="different")
    desk.client.result = dict(qty="0",gross="0",fees="0",order_id="accepted")
    desk.control("recheck", reference=ref)
    assert not desk.s["pending"] and not desk.s["running"] and len(desk.client.sent) == 1


def test_receipt_hint_must_be_verified_and_cannot_replace_pending(desk):
    desk.control("start")
    desk.client.fail = True
    desk.tick()
    desk.control("stop")
    ref = desk.view()["order_ref"]
    api = object.__new__(Exchange)
    api.pages = lambda *a, **kw: []
    desk.client.resolve = api.resolve
    receipt = dict(order_id="abc", ticker=TICKER, client_order_id="other", book_side="bid",
                   initial_count_fp="100", fill_count_fp="0", remaining_count_fp="0", status="canceled")
    api.request = lambda path: {"order": receipt}
    with pytest.raises(Review):
        desk.control("recheck", reference=ref, receipt="abc")
    assert desk.s["pending"] and not desk.view()["receipt"]
    receipt["client_order_id"] = ref
    desk.control("recheck", reference=ref, receipt="abc")
    assert not desk.s["pending"] and not desk.s["running"] and len(desk.client.sent) == 1


def test_resume_sales_only_never_restarts_buys_and_obeys_stop(desk):
    desk.control("start", recipe="no_stop")
    desk.step()
    fill(desk, 100, 92, .52)
    desk.control("stop")
    with pytest.raises(Review):
        desk.control("resume_sales", reference="different")
    desk.control("resume_sales", reference=TICKER)
    desk.client.expected = D(100)
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.control("stop")
    desk.step()
    assert len(desk.client.sent) == 1
    desk.control("resume_sales", reference=TICKER)
    desk.step()
    assert desk.client.sent[-1]["reduce_only"]
    fill(desk, 100, 97, .21)
    assert not desk.s["running"] and not desk.s["exits_only"]
    with pytest.raises(Review):
        desk.control("resume_sales", reference=TICKER)


def test_exact_receipt_is_checked_and_404_is_not_a_rejection():
    pending=intent(TICKER,"yes",D(100),D(".92"),"buy",quote()["close"],NOW)
    pending["order_id"]="ref-123"
    api = object.__new__(Exchange)
    api.pages = lambda *a,**kw: []
    def missing(path):
        assert path == "/portfolio/orders/ref-123"
        httpx.Response(404,request=httpx.Request("GET","https://example.invalid")).raise_for_status()
    api.request=missing
    assert api.resolve(pending) is None
    row=dict(order_id="ref-123",ticker=TICKER,client_order_id="wrong",book_side="bid",
             initial_count_fp="100",fill_count_fp="0",status="canceled")
    api.request=lambda *a,**kw: {"order":row}
    with pytest.raises(Review):
        api.resolve(pending)
    row["client_order_id"]=pending["payload"]["client_order_id"]
    row["remaining_count_fp"]="1"
    assert api.resolve(pending) == {"waiting": True, "order_id":"ref-123"}
    row["remaining_count_fp"]="0"
    assert api.resolve(pending)["qty"]=="0"


def test_manual_sale_requires_all_fills_flat_and_stopped(desk):
    desk.control("start")
    desk.step()
    fill(desk,100,92,.52)
    with pytest.raises(Review):
        desk.control("sync_close",reference=TICKER)
    desk.control("stop")
    api=object.__new__(Exchange)
    fills=[dict(fill_id="1",order_id="synthetic",book_side="bid",count_fp="100",
                yes_price_dollars=".92",fee_cost=".52"),
           dict(fill_id="2",order_id="outside",book_side="ask",count_fp="99",
                yes_price_dollars=".85",fee_cost=".90")]
    positions=[]
    api.pages=lambda resource,*a,**kw: {"positions":positions,"orders":[],"fills":fills}[resource]
    desk.client.verified_manual_exit=api.verified_manual_exit
    with pytest.raises(Review):
        desk.control("sync_close",reference=TICKER)
    assert desk.s["position"] and not desk.s["running"]
    fills[-1]["count_fp"]="100"
    positions.append(dict(position_fp="1"))
    with pytest.raises(Review):
        desk.control("sync_close",reference=TICKER)
    positions.clear()
    desk.control("sync_close",reference=TICKER)
    assert not desk.s["position"] and D(desk.s["cash"])==D("91.58")
    assert not desk.s["running"] and len(desk.client.sent)==1
    with pytest.raises(Review):
        desk.control("sync_close",reference=TICKER)


@pytest.mark.parametrize("outcome,reason,side,price",[
    ("yes","buy","bid","0.9200"),("yes","time","ask","0.9200"),
    ("no","buy","ask","0.0800"),("no","target","bid","0.0800")])
def test_v2_directions_and_no_inversion(outcome,reason,side,price):
    req=intent(TICKER,outcome,D("30.25"),D(".92"),reason,quote()["close"],NOW)["payload"]
    assert req["side"]==side and req["price"]==price and req["count"]=="30.25"
    assert req["reduce_only"] == (reason!="buy")
    assert req["time_in_force"]=="immediate_or_cancel"


def test_no_order_without_manual_start_limit_and_stop(desk):
    desk.step()
    assert desk.client.sent==[] and not desk.s["running"]
    desk.client.available = D("99.99")
    with pytest.raises(Review):
        desk.control("start")
    desk.client.available = D(200)
    desk.control("start", recipe="no_stop")
    desk.control("stop")
    desk.step()
    assert desk.client.sent==[]
    desk.control("start")
    desk.step()
    assert len(desk.client.sent)==1
    fill(desk,100,"92",".5152")
    assert D(desk.s["cash"])==D("7.4848")
    desk.client.expected=D(100)
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.step()
    assert desk.client.sent[-1]["reduce_only"]
    fill(desk,80,"77.6",".1629")
    assert desk.s["position"]["qty"]=="20"
    desk.client.expected=D(20)
    desk.step()
    assert desk.client.sent[-1]["count"]=="20.00"
    fill(desk,20,"19.4",".0408")
    assert desk.s["trades"]==1 and desk.s["wins"]==1
    assert D(desk.s["cash"])==D("104.2811")
    desk.control("stop")
    desk.control("start")
    desk.step()
    assert D(desk.s["cash"])==D("104.2811") and len(desk.client.sent)==3


def test_lost_response_no_replay_after_restart_even_when_stopped(desk):
    desk.control("start")
    desk.client.fail=True
    with pytest.raises(httpx.ReadTimeout):
        desk.step()
    second=Desk(desk.home,desk.feed,desk.client,lambda:NOW)
    try:
        assert second.s["pending"]["payload"]==desk.client.sent[0]
        second.step()
        second.control("stop")
        second.step()
        assert len(desk.client.sent)==1
        fill(second,"5.50","5.0600",".0284")
        assert second.s["position"]["qty"]=="5.50"
        second.clock=lambda:NOW+timedelta(minutes=11)
        second.step()
        assert second.s["position"]
        second.client.payout=D("5.50")
        second.step()
        second.step()
        assert second.s["position"] is None and second.s["trades"]==1 and not second.s["running"]
        assert D(second.s["cash"])==D("100.4116")
    finally:
        second.db.close()


def test_no_repeat_unfilled_and_stale_or_missing_market(desk):
    desk.control("start")
    for q in (quote(NOW-timedelta(seconds=4)),dict(quote(),entry=None),dict(quote(),fee="2"),
              dict(quote(),ticker="ANOTHER-MARKET"),dict(quote(),open=utc_iso(NOW))):
        desk.feed.write_text(json.dumps(q))
        desk.step()
    assert not desk.client.sent
    desk.feed.write_text(json.dumps(quote()))
    desk.step()
    fill(desk,0,0,0)
    desk.step()
    assert not desk.s["position"] and len(desk.client.sent)==1 and desk.s["cash"]=="100"


def test_after_loss_no_refill_no_new_entry_without_cash(desk):
    desk.control("start")
    desk.step()
    fill(desk,100,92,".5152")
    desk.clock=lambda:OPEN+timedelta(minutes=16)
    desk.client.payout=D(0)
    desk.step()
    assert desk.s["trades"]==1 and not desk.s["wins"]
    desk.clock=lambda:NOW
    desk.feed.write_text(json.dumps(dict(quote(),ticker="KXBTC15M-26DEC182130-30")))
    desk.step()
    assert D(desk.s["cash"])==D("7.4848") and len(desk.client.sent)==1
    assert desk.statuses[1]=="Not enough slot cash for this size."
    desk.control("stop")
    with pytest.raises(Review, match="Not enough cash to buy"):
        desk.control("start")


def test_position_check_and_signal_disappearing_before_submit(desk):
    desk.control("start")
    desk.client.check_position=lambda *args: desk.feed.write_text(json.dumps(dict(quote(),entry=None)))
    desk.step()
    assert not desk.client.sent


def test_only_a_rechecked_ladder_can_send(desk):
    desk.control("start")
    for changed in ({"gap":True}, {"entry":{"side":"yes","limit":".97"}},
                    {"features":{**quote()["features"],"max_yes_bid":.96}},
                    {"features":{**quote()["features"],"vol_60":.02}},
                    {"bids":{"yes":[[".919","120"]],"no":[[".08","250"]]}}):
        desk.feed.write_text(json.dumps({**quote(),**changed}))
        desk.step()
    assert not desk.client.sent and desk.s["cash"]=="100"


def test_no_trade_after_stop_during_price_checks(desk):
    desk.control("start")
    desk.client.check_position=lambda *args: desk.control("stop")
    desk.step()
    assert not desk.s["running"] and not desk.client.sent


def test_authenticated_dashboard_pair_once_only_and_csrf(desk):
    app=create_app(desk)
    c=app.test_client()
    def post(path,**form):
        with c.session_transaction(base_url=BASE) as session:
            csrf=session["csrf"]
        return c.post(path,base_url=BASE,headers={"Origin":BASE},data={"csrf":csrf,**form})
    assert c.get("/",base_url=BASE).status_code==302
    assert c.get("/signin").status_code==403
    assert c.get("/signin",base_url=BASE).status_code==200
    code=issue(desk.home)
    assert post("/signin",code=code).status_code==302
    assert c.get("/",base_url=BASE).status_code==200
    assert c.post("/",base_url=BASE,data={"action":"start"}).status_code==403
    assert post("/",action="start",recipe="other").status_code==400
    assert not desk.s["running"]
    assert post("/",action="start",recipe="hold",slot="1",quantity="100",budget="100",rev="0").status_code==303
    assert desk.s["running"] and not desk.client.sent
    assert post("/",action="stop").status_code==303
    assert not desk.s["running"]
    post("/",action="logout")
    c.get("/signin",base_url=BASE)
    assert post("/signin",code=code).status_code==403


def test_actual_adapter_signs_and_reconciles_fixed_point_fills():
    key=ed25519.Ed25519PrivateKey.generate()
    request=intent(TICKER,"no",D(100),D(".92"),"buy",quote()["close"],NOW)
    entries=[]
    def handle(r):
        assert r.url.host=="external-api.kalshi.com"
        headers=r.headers
        key.public_key().verify(b64decode(headers["KALSHI-ACCESS-SIGNATURE"]),
                                (headers["KALSHI-ACCESS-TIMESTAMP"]+r.method+r.url.path).encode())
        path=r.url.path.replace("/trade-api/v2","")
        if path=="/series/KXBTC15M":
            return httpx.Response(200,json={"series":{"ticker":"KXBTC15M","exchange_index":2,
                                                       "fee_type":"quadratic","fee_multiplier":1}})
        if path=="/portfolio/balance":
            assert r.url.params["exchange_index"]=="2" and r.url.params["subaccount"]=="0"
            return httpx.Response(200,json={"balance_dollars":"112.4050"})
        if path=="/portfolio/events/orders":
            entries.append(json.loads(r.content))
            return httpx.Response(201,json={"order_id":"A1","remaining_count":"0.00"})
        if path=="/portfolio/orders":
            return httpx.Response(200,json={"orders":[{"ticker":TICKER,"order_id":"A1","book_side":"ask",
                "client_order_id":request["payload"]["client_order_id"],"status":"canceled","subaccount_number":0,
                "initial_count_fp":"100.00","fill_count_fp":"12.50","remaining_count_fp":"0.00"}]})
        if path=="/portfolio/fills":
            return httpx.Response(200,json={"fills":[{"ticker":TICKER,"order_id":"A1","fill_id":"f1",
                "count_fp":"12.50","book_side":"ask","no_price_dollars":"0.9180","fee_cost":"0.0659"}]})
        raise AssertionError(path)
    from cryptography.hazmat.primitives import serialization
    raw=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
    client=Exchange("test-identity",raw,transport=httpx.MockTransport(handle))
    assert client.balance()==D("112.4050")
    assert client.submit(request["payload"])["order_id"]=="A1"
    assert entries==[request["payload"]]
    assert D(client.resolve(request)["gross"])==D("11.475")


def test_stop_takes_effect_while_order_lookup_waits(desk):
    desk.control("start")
    desk.step()
    started, release, stopped = Event(), Event(), Event()

    def slow(pending):
        started.set()
        release.wait(3)
        return dict(qty="100", gross="92", fees=".52", order_id="accepted")

    desk.client.resolve = slow
    worker = Thread(target=desk.step)
    worker.start()
    assert started.wait(1)
    stop = Thread(target=lambda: (desk.control("stop"), stopped.set()))
    stop.start()
    try:
        assert stopped.wait(1)
    finally:
        release.set()
        worker.join(3)
        stop.join(3)
    assert not desk.s["running"] and desk.s["pending"]
    desk.step()
    assert not desk.s["running"] and not desk.s["pending"] and desk.s["position"]
    assert len(desk.client.sent) == 1


def test_verified_receipt_survives_fill_delay_and_restart(desk):
    desk.control("start")
    desk.client.fail = True
    desk.tick()
    desk.control("pause_buys")
    ref = desk.view()["order_ref"]
    api = object.__new__(Exchange)
    api.key_id = "synthetic"
    row = dict(ticker=TICKER,client_order_id=ref,order_id="delayed",book_side="bid",status="executed",
               initial_count_fp="100",fill_count_fp="100",remaining_count_fp="0")
    api.pages = lambda *args,**kwargs: []
    api.request = lambda path: {"order":row}
    desk.client = api
    desk.control("recheck", reference=ref, receipt="delayed")
    assert desk.view()["receipt"] == "delayed" and desk.s["exits_only"]
    restored = Desk(desk.home, desk.feed, api, lambda: NOW)
    try:
        assert restored.view()["receipt"] == "delayed"
        fills = [dict(order_id="delayed",book_side="bid",fill_id="f1",count_fp="100",
                      yes_price_dollars=".92",fee_cost=".52")]
        api.pages = lambda resource,*a,**kw: fills if resource == "fills" else []
        restored.step()
        assert D(restored.s["cash"]) == D("7.48") and restored.s["exits_only"]
        assert not restored.s["pending"]
    finally:
        restored.db.close()


def test_partial_target_cannot_chase_a_lower_bid_but_deadline_still_applies(desk):
    desk.control("start", recipe="no_stop")
    desk.step()
    fill(desk,100,"92",".52")
    desk.client.expected = D(100)
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.step()
    fill(desk,10,"9.70",".03")
    desk.client.expected = D(90)
    desk.feed.write_text(json.dumps(quote(bid=".88")))
    desk.step()
    assert len(desk.client.sent) == 2 and desk.s["position"]["exit_trigger"] == "target"
    desk.clock = lambda: NOW + timedelta(minutes=5)
    desk.feed.write_text(json.dumps(quote(desk.clock(),bid=".88")))
    desk.step()
    assert desk.s["pending"]["reason"] == "time" and desk.client.sent[-1]["count"] == "90.00"


def portfolio(side="yes", winner="yes", sold=0):
    """Documented V2 field names, synthetic values. No network or account."""
    api = object.__new__(Exchange)
    api.key_id = "synthetic"
    qty = 100 - sold
    buying = "bid" if side == "yes" else "ask"
    orders, fills = [], []
    for key, n, direction, price, fee in [
        ("synthetic",100,buying,".92",".52"),
        ("sale",sold,"ask" if buying == "bid" else "bid",".97",".03"),
    ]:
        if not n:
            continue
        orders.append(dict(ticker=TICKER, order_id=key, client_order_id="client-"+key, book_side=direction,
                           initial_count_fp="100", remaining_count_fp="0", fill_count_fp=str(n),
                           status="executed" if n == 100 else "canceled", subaccount_number=0))
        fills.append(dict(ticker=TICKER, order_id=key, fill_id="fill-"+key, book_side=direction,
                          count_fp=str(n), fee_cost=fee, **{side+"_price_dollars":price}))
    result = dict(ticker=TICKER, market_result=winner, settled_time=utc_iso(OPEN+timedelta(minutes=16)),
                  yes_count_fp=str(qty if side == "yes" else 0), no_count_fp=str(qty if side == "no" else 0),
                  revenue_dollars=str(qty if side == winner else 0), fee_cost=".55" if sold else ".52")
    data = dict(orders=orders, fills=fills, settlements=[result], market_positions=[
        dict(ticker=TICKER,position_fp="0.00",total_traded_dollars="92.00")])
    market = dict(ticker=TICKER,status="active",open_time=quote()["open"],close_time=quote()["close"])

    def request(path, *, params=None):
        if path == "/markets/" + TICKER:
            return {"market":market}
        assert params["ticker"] == TICKER and params["subaccount"] == 0
        name = path.split("/")[-1]
        name = "market_positions" if name == "positions" else name
        rows = data[name]
        if params.get("status"):
            rows = [row for row in rows if row["status"] == params["status"]]
        if params.get("order_id"):
            rows = [row for row in rows if row["order_id"] == params["order_id"]]
        return {name:rows, "cursor":""}

    api.request = request
    return api, data, market


@pytest.mark.parametrize("side,winner", [("yes","yes"),("yes","no"),("no","yes"),("no","no")])
def test_adapter_market_position_and_remaining_payout(side, winner):
    api, data, market = portfolio(side, winner, sold=10)
    assert api.market(TICKER)["open_time"] == quote()["open"]
    market["status"] = "settled"
    with pytest.raises(Review):
        api.market(TICKER)
    p = data["market_positions"][0]
    signed = 90 if side == "yes" else -90
    p["position_fp"] = str(signed)
    api.check_position(TICKER,D(signed))
    with pytest.raises(Review):
        api.check_position(TICKER,D(-signed))
    p["position_fp"] = "0"
    pos = dict(ticker=TICKER,side=side,qty="90",close=quote()["close"])
    pending = intent(TICKER,side,D("90"),D(".97"),"target",pos["close"],NOW)
    recorded = [dict(order_id="synthetic",action="Bought",qty="100",gross="92",fees=".52"),
                dict(order_id="sale",action="Sold",qty="10",gross="9.70",fees=".03")]
    assert api.verified_unsent_exit(pos,pending,recorded) == (90 if side == winner else 0)
    p["subaccount_number"] = 1
    with pytest.raises(Review):
        api.verified_unsent_exit(pos,pending,recorded)


@pytest.mark.parametrize("winner", ["yes","no"])
def test_unacknowledged_sale_after_restart_settles_only_with_consistent_evidence(desk, winner):
    desk.control("start", recipe="no_stop")
    desk.step()
    fill(desk,100,"92",".52")
    desk.client.expected = D(100)
    desk.feed.write_text(json.dumps(quote(bid=".97")))
    desk.client.fail = True
    desk.tick()
    sent = desk.client.sent
    ref = desk.view()["order_ref"]
    assert ref and not desk.view()["receipt"] and len(sent) == 2
    api, data, _ = portfolio(winner=winner)
    result = data["settlements"].pop()
    restored = Desk(desk.home,desk.feed,api,lambda: OPEN + timedelta(minutes=17))
    try:
        restored.step()
        assert restored.s["pending"]
        data["settlements"].append(result)
        for field, changes in [
            ("settlements",dict(yes_count_fp="99")), ("settlements",dict(no_count_fp="1")),
            ("settlements",dict(revenue_dollars="1")), ("settlements",dict(settled_time=utc_iso(NOW))),
            ("settlements",dict(market_result="void")), ("market_positions",dict(position_fp="1")),
            ("orders",dict(status="resting")), ("fills",dict(fee_cost=".53")),
        ]:
            prior = data[field][0]
            data[field][0] = {**prior,**changes}
            with pytest.raises(Review):
                restored.step()
            data[field][0] = prior
        for key in ("orders","fills","settlements"):
            data[key].append(data[key][0].copy())
            with pytest.raises(Review):
                restored.step()
            data[key].pop()
        assert restored.s["pending"] and restored.s["trades"] == 0
        restored.step()
        restored.step()
        state = restored.view()
        assert not state["running"] and not state["pending"] and not state["position"]
        assert state["trades"] == 1 and len(sent) == 2
        assert state["history"][0]["client_order_id"] == ref
        assert D(state["cash"]) == 100 + D(state["net"]) == (D("107.48") if winner == "yes" else D("7.48"))
    finally:
        restored.db.close()

def test_public_login_and_controls(desk):
    from apex_live.public_login import provision, HOST
    base = "https://" + HOST
    app = create_app(desk, public=True)
    c = app.test_client()
    assert c.get("/signin", base_url="http://" + HOST).status_code == 403
    def post(path, **form):
        with c.session_transaction(base_url=base) as state:
            csrf = state["csrf"]
        return c.post(path, base_url=base, headers={"Origin":base}, data={"csrf":csrf, **form})
    assert c.get("/signin", base_url=BASE).status_code == 403
    for path in ("/", "/round", "/api/current-round"):
        assert c.get(path, base_url=base).location == "/signin"
    page = c.get("/signin", base_url=base)
    assert b'current-password' in page.data and b'one-time-code' not in page.data
    credentials = dict(username="tester", password="synthetic-password-only")
    assert post("/signin", **credentials).status_code == 403
    provision(desk.home, **credentials)
    assert post("/signin", code=issue(desk.home)).status_code == 403
    assert post("/signin", username="wrong", password=credentials["password"]).status_code == 403
    signed = post("/signin", **credentials)
    assert signed.status_code == 302
    cookie = signed.headers["Set-Cookie"]
    assert all(k in cookie for k in ("__Host-aplive=", "Secure", "HttpOnly", "SameSite=Strict"))
    assert b"Bitcoin trading desk" in c.get("/", base_url=base).data
    assert post("/", action="connect").status_code == 403
    assert c.post("/", base_url=base, data={"action":"start"}).status_code == 403
    assert post("/", action="start",recipe="hold",slot="1",quantity="100",budget="100",rev="0").status_code == 303
    assert desk.s["running"] and not desk.client.sent
    assert post("/", action="stop").status_code == 303
    assert not desk.s["running"]
    old = c.get_cookie("__Host-aplive",domain=HOST).value
    assert post("/", action="logout").status_code == 302
    c.set_cookie("__Host-aplive",old,domain=HOST)
    assert c.get("/",base_url=base).location == "/signin"
    c.get("/signin",base_url=base)
    assert post("/signin", **credentials).status_code == 302
    provision(desk.home, "tester", "changed-synthetic-password")
    assert c.get("/",base_url=base).location == "/signin"
