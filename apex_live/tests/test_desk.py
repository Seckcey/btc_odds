"""All exchange traffic here is synthetic, including lost acknowledgments."""

from base64 import b64decode
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json

from cryptography.hazmat.primitives.asymmetric import ed25519
import httpx
import pytest

from apex_live.desk import Desk, intent
from apex_live.exchange import Exchange, Review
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
        return {"open_time":quote()["open"], "close_time":quote()["close"],"price_ranges":DEFAULT_TAPERED_PRICE_RANGES}

    def balance(self):
        return self.available

    def check_position(self,ticker,expected):
        assert ticker == TICKER and self.expected == expected

    def submit(self,payload):
        self.sent.append(payload)
        if self.fail:
            raise httpx.ReadTimeout("simulated response loss")
        return dict(remaining_count="0.00",order_id="accepted",client_order_id=payload["client_order_id"])

    def resolve(self,pending):
        return self.result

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
    desk.control("start")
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
                   initial_count_fp="100", fill_count_fp="0", status="canceled")
    api.request = lambda path: {"order": receipt}
    with pytest.raises(Review):
        desk.control("recheck", reference=ref, receipt="abc")
    assert desk.s["pending"] and not desk.view()["receipt"]
    receipt["client_order_id"] = ref
    desk.control("recheck", reference=ref, receipt="abc")
    assert not desk.s["pending"] and not desk.s["running"] and len(desk.client.sent) == 1


def test_resume_sales_only_never_restarts_buys_and_obeys_stop(desk):
    desk.control("start")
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
    assert api.resolve(pending) is None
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
    ("yes","buy","bid","0.9200"),("yes","loss","ask","0.9200"),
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
    desk.control("start")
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
    desk.client.expected = D(100)
    desk.feed.write_text(json.dumps(quote(bid=".65")))
    desk.step()
    assert desk.s["pending"]["reason"]=="loss"
    fill(desk,100,65,"1.5925")
    desk.control("stop")
    desk.control("start")
    desk.feed.write_text(json.dumps(dict(quote(),ticker="KXBTC15M-26DEC182130-30")))
    desk.step()
    assert D(desk.s["cash"])==D("70.8923") and len(desk.client.sent)==2


def test_position_check_and_signal_disappearing_before_submit(desk):
    desk.control("start")
    desk.client.check_position=lambda *args: desk.feed.write_text(json.dumps(dict(quote(),entry=None)))
    desk.step()
    assert not desk.client.sent


def test_only_original_recipe_with_rechecked_ladder_can_send(desk):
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
    assert post("/",action="start",recipe="original").status_code==303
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
                "initial_count_fp":"100.00","fill_count_fp":"12.50"}]})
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
