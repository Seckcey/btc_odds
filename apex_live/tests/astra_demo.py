"""Lab only. No keys, external network, production mounts, sent mail or live worker."""

from decimal import Decimal as D
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time

import httpx

from apex_live.astra_ask import answer, classify_local, serve
from apex_live.astra_rounds import round_summary
from apex_live.astra_watch import atomic_json, project

ROOT = Path("/demo")
SOURCE = ROOT / "in/desk.json"
REPORT = ROOT / "watch/report.json"
SOCKET = ROOT / "ask/astra.sock"


def scenario(name):
    try:
        return (ROOT / "scenarios" / name).read_text().strip()
    except FileNotFoundError:
        return ""


def simulate_model(req):
    """Local stand-in for one structured-output Responses call. No client can send it outside."""
    data = json.loads(req.content)
    assert req.url.path == "/v1/responses" and not data["store"] and "tools" not in data
    if scenario("chat") == "unavailable":
        return httpx.Response(503)
    message = json.loads(data["input"])
    choice = classify_local(message["question"], message["previous"])
    return httpx.Response(200, json=dict(status="completed", output=[
        dict(type="message", role="assistant", content=[dict(type="output_text", text=json.dumps(choice))])
    ]))


def ask_server():
    with httpx.Client(base_url="https://simulation.invalid", transport=httpx.MockTransport(simulate_model),
                      timeout=1, trust_env=False) as client:
        serve(SOCKET, lambda req: answer(req, REPORT, client, "local-fixture",
                                       lambda: scenario("chat") not in ("expired", "exhausted", "unknown")))


def demo_desk(home):
    from waitress import serve as serve_web
    from apex_live.desk import Desk
    from apex_live.tests.astra_round_fixture import Simulation, utc
    from apex_live.tests.test_desk import Fake, NOW, quote
    from apex_live.web import create_app
    feed = home / "quote.json"
    feed.write_text(json.dumps(quote()))
    desk = Desk(home, feed, Fake(), lambda: NOW)
    desk.control("cap", cap=D("10.00"))
    for n, key, qty, cash in [(1,"settle",6,"60"), (2,"hold",4,"40")]:
        desk.control("start", slot=n, recipe=key, quantity=qty, budget=cash)
    simulation = Simulation(desk,int(time.time()),scenario=scenario("desk"))
    (home / "pairing").write_text(f"{int(time.time())} {sha256(b'fixture').hexdigest()}")
    app = create_app(desk, astra_demo=ROOT)

    def publish():
        while True:
            now = int(time.time())
            case = scenario("desk")
            with desk.lock:
                market = simulation.tick(now)
                view = desk.view()
            if case == "quotes":
                market["asks"] = None
            atomic_json(home / "round.json", market)
            if case == "pending":
                view["slots"][1].update(pending=True,selling=True,pending_side="yes",pending_qty="4",
                                        pending_at=utc(now-95).isoformat())
            if case == "stopped":
                view["slots"][1]["running"] = False
            frame = project(view,market,case!="worker",now,started=simulation.first,
                            watched=(1,2),expected_cap="10.00")
            if case == "stale":
                frame["at"] -= 90
            if case == "review":
                frame["started"] = now - 7 * 86400
            if case != "pause":
                current = simulation.record(view,market,now)
                history = [*simulation.history,current]
                frame["rounds"] = round_summary(history)
                atomic_json(SOURCE.with_name("rounds.json"),dict(at=frame["at"],history=history))
                atomic_json(SOURCE, frame)
            time.sleep(1)

    threading.Thread(target=publish,daemon=True).start()
    serve_web(app,host="127.0.0.1",port=14516)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["ask"]:
        ask_server()
    elif sys.argv[1:] == ["desk"]:
        with TemporaryDirectory() as tmp:
            demo_desk(Path(tmp))
    else:
        raise SystemExit("Choose desk or ask.")
