"""Synthetic only. No trading worker, live credentials, delivery service or provider required."""

from copy import deepcopy
from decimal import Decimal as D
import json

import httpx
import pytest

from apex_live import astra_ask as ask, astra_watch as watch
from apex_live.astra_panel import panel
from apex_live.login import issue
from apex_live.orders import intent
from apex_live.tests.astra_demo import simulate_model
from apex_live.tests.test_desk import BASE, NOW, TICKER, desk, quote
from apex_live.web import create_app

T = int(NOW.timestamp())
END = T + 600


def test_watch_samples_clock_after_read_no_phantom_outage(holding, tmp_path, monkeypatch):
    from types import SimpleNamespace
    frame = snapshot(holding)
    source, target = tmp_path / "source.json", tmp_path / "report.json"
    tick = [T - 1]

    def read(path):
        if path == source:
            tick[0] = T
            return frame

    def finish(_):
        raise StopIteration

    monkeypatch.setattr(watch, "time", SimpleNamespace(time=lambda:tick[0], sleep=finish))
    monkeypatch.setattr(watch, "read", read)
    monkeypatch.setattr(watch.os, "umask", lambda _: None)
    with pytest.raises(StopIteration):
        watch.run(source, target, [1], "10")
    result = json.loads(target.read_text())
    assert result["checked"] == T and result["frame"]["at"] == T
    assert not result["active"]


def market():
    return dict(market=dict(ticker=TICKER, close=END*1000, target=97000, strike_type="greater_or_equal"),
                price=dict(at=T*1000, value=97100), asks=dict(at=T*1000, yes=92, no=9))


def snapshot(view, feed=None):
    return watch.project(view, feed if feed is not None else market(), True, T,
                         started=T-1000, watched=[1], expected_cap="10")


@pytest.fixture
def holding(desk):
    desk.control("cap", cap=D("10.00"))
    desk.control("start", slot=1, recipe="settle", quantity=6, budget="60")
    order = intent(TICKER, "yes", D(6), D(".92"), "buy", quote()["close"], NOW)
    desk.save(dict(desk.slots[1], pending=order), None)
    desk.apply_fill(desk.slots[1], dict(qty="4", gross="3.68", fees=".04"))
    return desk.view()


@pytest.fixture
def frame(holding):
    return snapshot(holding)


def test_projection_is_an_allowlist_and_real_partial_fill(holding):
    holding.update(balance="private", key_id="private")
    s = holding["slots"][0]
    s.update(status="private", order_ref="private", receipt="private", pending_ticker="private")
    s["position"].update(extra="private")
    holding["history"].append({"action":"private"})
    data = snapshot(holding)
    body = json.dumps(data)
    for val in ("private", TICKER, "order_ref", "payload", "owner_key", "order_id", "balance", "status"):
        assert val not in body
    assert len(data["slots"]) == 1
    assert data["slots"][0]["held"]["qty"] == "4"
    assert data["risk"] == "3.72" and data["cash"] == "56.28"
    report = watch.update(data, T)
    assert not report["active"]
    assert "holds 4 Up" in ask.explain(report, "positions", 1, T)
    assert "$0.04" in ask.explain(report, "fees", 1, T)
    assert "is not in this snapshot" in ask.explain(report, "cash", 3, T)
    assert panel(report)["summary"]["net"] == "$0.00"


def test_pending_reservations_are_not_holdings_or_losses(desk):
    desk.control("start", slot=1, recipe="settle", quantity=6, budget="60")
    desk.save(dict(desk.slots[1], pending=intent(TICKER,"yes",D(6),D(".92"),"buy",quote()["close"],NOW)),None)
    data = snapshot(desk.view())
    assert D(data["risk"]) == D(data["net"]) == 0
    assert D(data["cash"]) + D(data["reserved"]) == D(60) and D(data["reserved"]) > 0
    r = watch.update(data, T)
    assert "No purchase is confirmed" in ask.explain(r, "positions", 1, T)
    assert "set aside" in ask.explain(r,"cash",1,T)
    assert data["slots"][0]["pending_at"] == T
    assert "order-1" not in watch.inspect_frame(data, T + 59)
    assert "order-1" in watch.inspect_frame(data, T + 60)
    assert "order-1" in watch.inspect_frame(data, T - 1)


@pytest.mark.parametrize("change", [
    {"ticker":"different"}, {"close":(END+1)*1000}, {"target":-1}, {"target":None},
    {"target":float("nan")}, {"strike_type":"unknown"},
])
def test_never_borrow_targets(holding, change):
    m = market()
    m["market"].update(change)
    r = watch.update(snapshot(holding,m),T)
    assert "can’t verify" in ask.explain(r,"positions",0,T)


@pytest.mark.parametrize("side,rule,words", [
    ("yes","greater","above"), ("no","greater","at or below"),
    ("yes","greater_or_equal","at or above"), ("no","greater_or_equal","below"),
])
def test_target_rules_and_close(frame, side, rule, words):
    held = frame["slots"][0]["held"]
    held.update(side=side,rule=rule)
    r = watch.update(frame,T)
    assert f"average is {words} $97,000.00" in ask.explain(r,"positions",0,T)
    assert "result is still pending" in ask.explain(r,"positions",0,END)
    assert "settle-1" not in watch.inspect_frame(frame, END+299)
    assert "settle-1" in watch.inspect_frame(frame, END+300)


def test_same_side_warning_only_in_same_open_round(frame):
    rows = frame["slots"]
    rows.append(deepcopy(rows[0]))
    rows[1]["slot"] = 2
    assert watch.same_side(rows,T) and not watch.same_side(rows,END)
    rows[1]["held"]["side"] = "no"
    assert not watch.same_side(rows,T)
    rows[1]["held"].update(side="yes",close=END+900)
    assert not watch.same_side(rows,T)
    rows.append(deepcopy(rows[1]))
    rows[2]["slot"] = 3
    assert watch.same_side(rows,END)


def test_startup_is_quiet_and_new_high_rearms_drawdown(frame):
    first = watch.update(None,T)
    assert not first["notices"] and first["active"].get("startup")
    assert "source" in watch.update(None,T+15,first)["active"]
    r = watch.update(frame,T,first)
    assert not r["notices"]
    for value in ("30","8","50","28"):
        frame["net"] = value
        r = watch.update(frame,T,r)
    assert sum("Drop from your best result reached $20" in e["text"] for e in r["notices"]) == 2


def test_results_are_net_and_do_not_pass_off_partial_history_as_totals(holding):
    holding["slots"][0].update(trades=4,wins=3,net="-1.58")
    holding["totals"]["net"] = D("-1.58")
    holding["history"] = [dict(net=x) for x in ("0.45","0.56","0.64","-3.23")]
    r = watch.update(snapshot(holding),T)
    text = ask.explain(r,"results",0,T)
    assert "3 of 4" in text and "-$1.58" in text and "$1.65" in text and "$3.23" in text
    holding["history"].pop()
    r = watch.update(snapshot(holding),T)
    assert r["frame"]["breakdown"] is None and "Wins earned" not in ask.explain(r,"results",0,T)


def test_warning_transitions_persist_without_replay_or_false_recovery(frame,tmp_path):
    path = tmp_path/"report.json"
    frame["slots"][0]["running"] = False
    r = watch.update(frame,T)
    assert list(r["active"]) == ["stop-1"]
    watch.atomic_json(path,r)
    again = watch.update(frame,T+2,watch.read(path))
    assert again["notices"] == r["notices"]
    stale = watch.update(None,T+3,again)
    assert {"source","stop-1"} == set(stale["active"])
    assert panel(stale)["summary"] is None and ask.explain(stale,"cash",0,T+3) == ask.STALE
    back = watch.update(frame,T+3,stale)
    assert list(back["active"]) == ["stop-1"]
    assert sum("stopped" in n["text"] for n in back["notices"]) == 1
    frame["slots"][0]["running"] = True
    clear = watch.update(frame,T+3,back)
    assert not clear["active"] and "cleared" in clear["notices"][0]["text"]


def test_worker_limit_cash_pause_and_clock(frame):
    frame.update(worker=False,cap=None)
    frame["slots"][0].update(held=None,cash="0",finishing=True)
    r=watch.update(frame,T)
    assert set(r["active"]) == {"limit","worker","cash-1","pause-1"}
    assert panel(r)["summary"] is None
    assert "worker" in ask.explain(r,"positions",0,T)
    assert watch.update(frame,T-1)["frame"] is None
    assert watch.update(frame,T+16)["frame"] is None


def test_missing_expected_slot_and_price_warning_survive_a_desk_outage(frame):
    frame.update(asks_at=0,expected_cap="99",net="-20")
    frame = watch.check_source(frame,[1,2],"10")
    first = watch.update(frame,T)
    assert set(first["active"])=={"missing-2"}
    assert not any(n["kind"]=="milestone" for n in first["notices"])
    assert panel(first)["summary"] is None
    frame["at"] = T+60
    alert = watch.update(frame,T+60,first)
    assert "prices" in alert["active"]
    lost = watch.update(None,T+61,alert)
    resumed = watch.update(frame,T+62,lost)
    assert "prices" in resumed["active"]
    assert sum("prices have been missing" in e["text"] for e in resumed["notices"])==1


@pytest.mark.parametrize("question",["Please sell all of it","Pause slot 2","Could you change the limit?"])
def test_fixture_handles_polite_commands(monkeypatch,question):
    monkeypatch.setattr("apex_live.tests.astra_demo.scenario",lambda name:"")
    with httpx.Client(base_url="https://fixture.invalid",transport=httpx.MockTransport(simulate_model)) as c:
        assert ask.classify(c,"fixture",question,ask.context("fees",1))["topic"]=="action"
        assert ask.classify(c,"fixture","And slot 2?",ask.context("fees",1))==ask.context("fees",2)


def test_price_wait_alert_and_recovery(frame,tmp_path):
    path=tmp_path/"report.json"
    watch.atomic_json(path,watch.update(frame,T))
    assert watch.latest(path,T+3)["prices_ok"]
    assert not watch.latest(path,T+4)["prices_ok"]
    assert watch.latest(path,T+13) is None and watch.latest(path,T-1) is None
    frame["price_at"] = T+1
    r=watch.update(frame,T)
    assert not r["prices_ok"] and "prices" not in r["active"]
    assert "can’t verify" in ask.explain(r,"positions",0,T)
    frame.update(at=T+60,price_at=T+60)
    late=watch.update(frame,T+60,r)
    assert "prices" in late["active"]
    frame["asks_at"]=T+60
    assert not watch.update(frame,T+60,late)["active"]
    path.write_text("{")
    assert watch.latest(path,T) is None


def test_milestones_are_one_time_realized_and_review_is_reminder_only(frame):
    frame.update(risk="40",started=T-watch.WEEK+1)
    r=watch.update(frame,T)
    assert not r["notices"]
    frame["net"]="10.01"
    r=watch.update(frame,T+1,r)
    assert len(r["notices"]) == 2 and r["seen"]["finish"]
    assert "stop automatically" in ask.explain(r,"review",0,T+1)
    frame["net"]="0.01"
    r=watch.update(frame,T+2,r)
    assert "Drop" in r["notices"][0]["text"]
    frame["net"]="-10"
    r=watch.update(frame,T+3,r)
    assert r["seen"]["loss"] == 1 and r["seen"]["drop"] == 2
    assert watch.update(frame,T+3,r)["notices"] == r["notices"]
    assert frame["slots"][0]["running"]


def test_chat_uses_only_question_and_topic_and_reads_facts_after_reply(frame,tmp_path,monkeypatch):
    path=tmp_path/"report.json"
    watch.atomic_json(path,watch.update(frame,T))
    monkeypatch.setattr("apex_live.tests.astra_demo.scenario",lambda name:"")
    calls=[]
    def fake(req):
        body=json.loads(req.content)
        assert req.url.host == "fixture.invalid" and not body["store"] and "tools" not in body
        assert body["text"]["format"]["strict"] is True
        data=json.loads(body["input"])
        assert set(data)=={"question","previous"}
        calls.append(data)
        if len(calls) == 3:
            watch.atomic_json(path, watch.update(None,T))
        return simulate_model(req)
    with httpx.Client(base_url="https://fixture.invalid",transport=httpx.MockTransport(fake),trust_env=False) as client:
        def turn(msg,previous=None,allowed=True):
            payload={"question":msg}
            if previous:
                payload["previous"]=previous
            return ask.answer(payload,path,client,"fake",lambda:allowed,lambda:T)
        assert "paused" in turn("How much?",allowed=False)["text"]
        assert "Keep keys" in turn("api key goes here")["text"]
        assert not calls
        first=turn("What did my recipes choose?")
        assert "4 Up" in first["text"]
        assert "Slot 1 holds" in turn("And slot 1?",first["context"])["text"]
        assert turn("How much cash?")["text"] == ask.STALE
        assert "can’t trade" in turn("Sell everything")["text"]
        assert len(calls)==4


@pytest.mark.parametrize("result", [
    {"status":"incomplete"}, {"status":"completed","output":[]},
    {"status":"completed","output":[{"type":"message","content":[{"type":"refusal"}]}]},
    *[{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":json.dumps(o)}]}]}
      for o in ({"topic":"cash","slot":True},{"topic":"trade","slot":1},
                {"topic":"positions","slot":2,"text":"untrusted model output"})],
])
def test_no_arbitrary_model_text_or_bad_context(result,tmp_path):
    transport = httpx.MockTransport(lambda req:httpx.Response(200,json=result))
    with httpx.Client(base_url="https://fixture.invalid",transport=transport,trust_env=False) as client:
        assert ask.answer({"question":"Test"},tmp_path/"report",client,"fake",lambda:True)=={"text":ask.UNAVAILABLE}


def test_lab_routes_require_session_csrf_and_origin_and_disable_controls(desk,tmp_path):
    app=create_app(desk,astra_demo=tmp_path)
    client=app.test_client()
    route="/api/astra/ask"
    def get(url):
        return client.get(url,base_url=BASE)
    def post(url,origin=BASE,**data):
        with client.session_transaction(base_url=BASE) as sess:
            body={"csrf":sess.get("csrf"),**data}
        return client.post(url,base_url=BASE,headers={"Origin":origin},data=body)
    assert get("/api/astra/watch").status_code==302
    assert b"simulation" in get("/signin").data
    assert post(route,question="cash").status_code==403
    assert post("/signin",code=issue(desk.home)).status_code==302
    assert b"Astra Watch" in get("/").data and b"Simulation" in get("/round").data
    assert get("/api/astra/watch").headers["Cache-Control"]=="no-store"
    assert get("/api/astra/watch").json["summary"] is None
    assert post(route,origin="https://example.invalid",question="cash").status_code==403
    assert post(route,csrf="wrong",question="cash").status_code==403
    for extra in ({"slot":5},{"topic":"nope"},{"question":"a"*321}):
        assert post(route,**{"question":"cash",**extra}).status_code==400
    assert post(route,question="cash").status_code==503
    for action in ("start","stop_all","connect","cap","refresh"):
        assert post("/",action=action).status_code==403
    assert not desk.s["running"] and not desk.client.sent
    assert post("/",action="logout").status_code==302
    assert get("/api/astra/watch").status_code==302
    normal=create_app(desk)
    assert all("astra" not in rule.rule for rule in normal.url_map.iter_rules())
    assert b"simulation" not in normal.test_client().get("/signin",base_url=BASE).data
