"""Live wiring with synthetic desk snapshots only. No orders reach an exchange."""

from decimal import Decimal as D
import json
import threading
import time

import pytest

from apex_live import astra_panel
from apex_live.astra_publisher import snapshot, write_update
from apex_live.astra_recorder import Recorder
from apex_live.astra_watch import atomic_json, read, read_policy, update
from apex_live.login import issue
from apex_live.tests.test_desk import BASE, NOW, desk
from apex_live.web import create_app


def test_live_routes_keep_desk_controls_and_require_owner(desk, tmp_path, monkeypatch):
    client = create_app(desk, astra_root=tmp_path).test_client()

    def get(path):
        return client.get(path, base_url=BASE)

    def post(path, **form):
        with client.session_transaction(base_url=BASE) as session:
            csrf = session["csrf"]
        return client.post(path, base_url=BASE, headers={"Origin":BASE}, data={"csrf":csrf, **form})

    for name in ("watch", "rounds"):
        assert get("/api/astra/"+name).location == "/signin"
    assert b"Sign in to trade" in get("/signin").data
    assert post("/api/astra/ask", question="fees").status_code == 403
    assert post("/signin", code=issue(desk.home)).status_code == 302
    for path in ["/", "/?update=1"]:
        html = get(path).get_data(as_text=True)
        for phrase in ["Astra Watch","Local answers","Real money","Primary account","Stop all trading"]:
            assert phrase in html
        assert "Simulated trades" not in html and "Simulated AI" not in html
        assert 'class="real">Real money' in html
    assert b"Astra Watch" not in get("/round").data
    assert get("/api/astra/watch").json["summary"] is None
    assert get("/api/astra/rounds").json["comparison"] is None
    assert post("/api/astra/ask",question="stop all",csrf="bad").status_code == 403
    assert post("/api/astra/ask",question="stop all").status_code == 503
    assert post("/",action="start",recipe="settle",slot="1",quantity="6",budget="60",rev="0").status_code==303
    assert desk.s["running"]
    monkeypatch.setattr(astra_panel,"query",lambda *a:{"text":"Read only", "action":"stop_all"})
    assert post("/api/astra/ask",question="stop all").json == {"text":"Read only"}
    assert desk.s["running"] and not desk.client.sent
    assert post("/",action="stop_all").status_code==303
    assert not desk.s["running"]
    assert post("/",action="logout").status_code==302
    assert get("/api/astra/watch").location == "/signin"
    with pytest.raises(ValueError):
        create_app(desk,astra_demo=tmp_path,astra_root=tmp_path)


def test_publisher_skips_busy_ledger(desk):
    result=[]
    with desk.lock:
        t=threading.Thread(target=lambda:result.append(snapshot(desk)))
        t.start()
        t.join(timeout=2)
    assert not t.is_alive() and result==[None]


def test_publish_uses_only_frame_and_preserves_watch_if_comparison_fails(desk,tmp_path):
    desk.control("cap",cap=D("10.00"))
    desk.control("start",slot=1,recipe="settle",quantity=6,budget="60")
    policy=dict(started=int(NOW.timestamp()),slots=[1],cap="10")
    path=tmp_path/"config.json"
    atomic_json(path,policy)
    assert read_policy(path)==policy
    now=policy["started"]
    view=snapshot(desk)
    view["slots"][0]["receipt"]="NEVER_EXPORT"
    view["slots"][0]["status"]="NEVER_EXPORT"
    quote=dict(now=now*1000,market=dict(open=now*1000,close=(now+900)*1000,ticker="SYNTHETIC",target=97000.1,
               strike_type="greater"),price=dict(at=now*1000,value=97100.5),asks=dict(at=now*1000,yes=91))
    recorder=Recorder(tmp_path)
    write_update(tmp_path,recorder,policy,view,quote,True,now)
    frame=read(tmp_path/"desk.json")
    assert update(frame,now)["prices_ok"]
    assert D(frame["rounds"]["desk"]["start"])==60
    assert read(tmp_path/"rounds.json")["history"][0]["close"]==now+900
    assert all("NEVER_EXPORT" not in f.read_text() for f in tmp_path.glob("*.json"))
    write_update(tmp_path,recorder,policy,view,quote,True,now+10)
    assert not read(tmp_path/"desk.json")["market_ends"]
    assert not read(tmp_path/"rounds.json")["history"]
    class Unavailable:
        def observe(self,*args):
            raise OSError("synthetic failure")
    with pytest.raises(OSError):
        write_update(tmp_path,Unavailable(),policy,view,quote,True,now+1)
    frame=read(tmp_path/"desk.json")
    assert frame["at"]==now+1 and "rounds" not in frame
    assert not desk.client.sent


def test_archive_cache_tracks_atomic_replacement_and_removal(tmp_path, monkeypatch):
    path = tmp_path / "archive.json"
    counts = []

    def count_reads(file):
        counts.append(file)
        return read(file)

    monkeypatch.setattr(astra_panel, "read", count_reads)
    load = astra_panel.archive_reader(path)
    assert not load()
    for close in (100, 200):
        atomic_json(path, {"history":[{"close":close}]})
        assert load() == ({"close":close},)
        assert load() is load()
    assert counts == [path, path]
    path.unlink()
    assert not load()


@pytest.mark.parametrize("override",[{"slots":[]},{"slots":[1,1]},{"slots":[5]},{"slots":[True]},
                                    {"started":1800000000000},
                                    {"cap":"0"},{"cap":"Infinity"},{"started":None}])
def test_invalid_expectations(tmp_path,override):
    path=tmp_path/"watch.json"
    atomic_json(path,dict(dict(slots=[1,2],cap="10.00",started=int(time.time())),**override))
    with pytest.raises(ValueError):
        read_policy(path)
