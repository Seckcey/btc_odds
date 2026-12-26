"""End-to-end synthetic receipts. Never use a real account, network, or host ledger."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import gzip
import json
import secrets
import sqlite3

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.auth import hash_password
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.discovery import brief, design, evidence, execution, queue, selection, source, worker
from kalshi_btc_lab.lab_plan import PERIOD, atomic, read
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from kalshi_btc_lab.web import create_app
from test_quiet_trials import MARKET, OPEN, snapshot

END = OPEN + PERIOD
M = dict(MARKET, status="settled", result="yes", settlement_ts=utc_iso(END + timedelta(seconds=5)),
         price_ranges_json=json.dumps(MARKET["price_ranges"]))
PLAN = dict(slots=[["settle", 7], ["hold", 7]], cap=7, allocation=80)
NOW = OPEN + (design.TRAIN + design.HOLD + 1) * PERIOD


def tape():
    for second in sorted({*range(0, 900, 4), *range(155, 185), 181.25, 181.5, 899}):
        row = snapshot(second, size="2" if second == 181.5 else "500")
        yield dict(row, eval_gate_mono_ns=15, adapter_mono_ns=10)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "input"
    for path in ("quiet", "state", "trials/report"):
        (root / path).mkdir(parents=True)
    with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as db, db:
        db.execute("CREATE TABLE markets(ticker,open_time,close_time,status,result,settlement_ts,price_ranges_json)")
        db.execute("INSERT INTO markets VALUES(:ticker,:open_time,:close_time,:status,:result,:settlement_ts,:price_ranges_json)", M)
    for group in ("quiet", "trials"):
        with closing(sqlite3.connect(root / group / "observations.sqlite3")) as db, db:
            db.execute("CREATE TABLE rounds(ticker,samples,gaps,pause,partial,delayed,reconnects)")
            db.execute("INSERT INTO rounds VALUES(?,250,0,4,0,2,0)", (M["ticker"],))
    folder = root / "raw" / f"date={OPEN.date()}" / ("market=" + M["ticker"])
    folder.mkdir(parents=True)
    with gzip.open(folder / "orderbook_ws.jsonl.gz", "wt") as f:
        for row in tape():
            f.write(json.dumps(row) + "\n")
    return root


def test_replay_and_stress(root):
    specs = design.scenarios(PLAN, OPEN, OPEN, {})
    record = execution.replay(root, M, specs, lambda: None)
    assert record["audit"]["closing"] == 1
    result = record["results"]
    assert set(str(n) for n in design.BUDGETS) <= result.keys()
    a, b = result["100"]["events"]
    assert a["partial"] == a["cancelled"] == 1 and D(a["qty"]) == 2
    assert a["reserved"] > 0 and a["spread"] > 0 and a["fee"] != "0"
    assert b["state"] == "cap"
    assert result["stress"]["events"][0]["qty"] != a["qty"]
    assert D(a["net"]) == sum(result["100"]["wallet"]["slots"]) - 80
    assert result["100"]["wallet"]["idle"] == 20
    assert result["benchmark"]["events"][0]["key"] == "settle"
    report = evidence.validation([dict(record, open=utc_iso(OPEN), reasons=[])], .025, prospective=True)
    assert report["clean"] == 1 and report["arms"]["100"]["trades"] == 1
    assert report["arms"]["100"]["equity"] == 100 + D(a["net"])
    assert report["arms"]["100"]["peak_reserved"] > 0


def test_stress_gap_does_not_censor_primary_pair(root, tmp_path, monkeypatch):
    def quiet(*args):
        for row in tape():
            at = (parse_utc(row["received_at_utc"]) - OPEN).total_seconds()
            if 181.25 < at < 183:
                continue
            if at == 181.25:
                row["ws_message"]["sending_ts_ms"] -= 50
            yield row
    monkeypatch.setattr(execution, "records", quiet)
    specs = design.scenarios(PLAN, OPEN, OPEN, {})
    row = dict(execution.replay(root, M, specs, lambda: None), open=utc_iso(OPEN), reasons=[])
    assert "stress" in row["arm_exclusions"] and "stress" not in row["results"]
    report = evidence.validation([row], .025, prospective=True)
    assert report["clean"] == 1 and report["arms"]["100"]["observed"] == 1
    assert report["arms"]["stress"] is None
    with closing(queue.connect(tmp_path)) as db, db:
        db.execute("INSERT INTO rounds VALUES(1,'forward',0,?,?)", (utc_iso(OPEN - PERIOD),
                   queue.pack(dict(results={"stress":dict(wallet={"slots":["15"]})}))))
        db.execute("INSERT INTO rounds VALUES(1,'forward',1,?,?)", (utc_iso(OPEN), queue.pack(row)))
        prior = queue.previous(db, {"id":1}, "forward")
        assert prior["stress"]["slots"] == ["15"] and prior["100"]["slots"] != ["15"]


@pytest.mark.parametrize("stage", ["setup", "settle"])
def test_ledger_fault_is_local_to_auxiliary(root, monkeypatch, stage):
    specs = design.scenarios(PLAN, OPEN, OPEN, {})
    target = "stress"
    def fail():
        raise sqlite3.OperationalError("synthetic ledger issue")
    if stage == "setup":
        original = execution.make_desk
        def build(store, market, i, name, spec, state):
            return fail() if name == target else original(store, market, i, name, spec, state)
        monkeypatch.setattr(execution, "make_desk", build)
    else:
        original = execution.Account.settle
        def settle(self, market, now):
            if self.key == "r" + str(list(specs).index(target)) + "_0":
                fail()
            return original(self, market, now)
        monkeypatch.setattr(execution.Account, "settle", settle)
    result = execution.replay(root, M, specs, lambda: None)
    assert {"benchmark", "100"} <= result["results"].keys()
    assert set(result["arm_exclusions"]) == {"stress"}
    target = "100"
    with pytest.raises(source.Unusable, match="Wallet"):
        execution.replay(root, M, specs, lambda: None)


def test_no_cash_slot_can_skip_and_recover(root):
    plan = dict(PLAN, allocation=100)
    start = OPEN - timedelta(days=4)
    specs = design.scenarios(plan, start, OPEN, {})
    assert specs["shortage"][1]["slots"] == [0, 25]
    result = execution.replay(root, M, specs, lambda: None)
    shortage = result["results"]["shortage"]
    assert shortage["events"][0]["state"] == "cash"
    assert shortage["wallet"]["slots"][0] == 0
    restored = design.scenarios(plan, start, OPEN + timedelta(days=4), {"shortage": shortage["wallet"]})
    assert restored["shortage"][1]["slots"][0] == 50


@pytest.mark.parametrize("field,value", [("status", "open"), ("result", None), ("settlement_ts", utc_iso(END + PERIOD))])
def test_no_future_settlement(root, field, value):
    with pytest.raises(source.Unusable, match="settlement"):
        execution.replay(root, dict(M, **{field:value}), {}, lambda: None)


@pytest.mark.parametrize("fault", ["start", "end", "fee", "clock", "gap", "stale", "cross", "latency"])
def test_no_silent_fills(fault):
    rows = list(tape())
    if fault == "start":
        rows = rows[2:]
    if fault == "end":
        rows = rows[:-2]
    if fault == "fee":
        for row in rows[1:]:
            del row["eval_fee_confirmed"]
    if fault == "clock":
        del rows[0]["adapter_mono_ns"]
    if fault == "gap":
        rows[2]["sid_seq_rejected"] = True
    if fault == "stale":
        rows[2]["ws_message"]["sending_ts_ms"] -= 4000
    if fault == "cross":
        rows[2]["ws_message"]["msg"]["yes_dollars_fp"][0][0] = ".99"
    if fault == "latency":
        rows[2]["eval_gate_mono_ns"] += 2_000_000_000
    with pytest.raises(source.Unusable):
        execution.consume(execution.Replay(MARKET, []), rows, lambda: None)


def test_read_only_screen_failures(root):
    clean, missing = source.screen(root, OPEN, 2)
    assert clean["reasons"] == [] and missing["reasons"]
    for k in source.READERS:
        path = root / k / "observations.sqlite3"
        with closing(source.reader(path)) as db, pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM rounds")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE rounds SET pause=5")
    failed = source.screen(root, OPEN, 1)[0]
    assert failed["shared"] and len(failed["reasons"]) == 2
    assert source.first_delay(root, failed) == 0
    assert brief.quality(root, END)["clean"] == 0


def test_recover_before_commit_and_no_duplicate(tmp_path, root):
    def crash():
        raise worker.YieldWork("pause")
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}
    with closing(queue.connect(tmp_path)) as db:
        with pytest.raises(worker.YieldWork):
            queue.advance(db, root, NOW, crash)
        assert queue.history(db, {"id": 1}, "discovery") == []
    with closing(queue.connect(tmp_path)) as db:
        assert queue.advance(db, root, NOW, lambda: None)
        assert queue.advance(db, root, NOW, lambda: None)
        c = queue.cohort(db, NOW)
        r, missing = queue.history(db, c, "discovery")
        assert len(r["results"]) == 3 * len(design.FAMILIES)
        assert missing["reasons"] and "results" not in missing
        assert queue.position(db, c) == ("discovery", 2, OPEN + 2 * PERIOD)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO rounds SELECT cohort,stage,99,opened,payload FROM rounds LIMIT 1")
        assert brief.brief(db, NOW)["usable"] == 1
    assert before == {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}


def test_archive_failure_is_diagnostic_only(tmp_path, root, monkeypatch):
    import zlib
    for k in source.READERS:
        with closing(sqlite3.connect(root / k / "observations.sqlite3")) as db, db:
            db.execute("UPDATE rounds SET pause=6")
    def corrupt(*args):
        raise zlib.error("invalid archive")
    monkeypatch.setattr(source, "records", corrupt)
    with closing(queue.connect(tmp_path)) as db:
        assert queue.advance(db, root, NOW, lambda: None)
        item, = queue.history(db, {"id":1}, "discovery")
        assert item["first_delay"] is None and item["shared"] and "results" not in item


def test_ambiguous_calendar_and_timeout_advance(tmp_path, root, monkeypatch):
    def timeout():
        raise source.Unusable("Replay exceeded 10 minutes")
    monkeypatch.setattr(queue, "replay", lambda *args: dict(results={}, audit={"opening": 3}))
    with closing(queue.connect(tmp_path)) as db:
        assert queue.advance(db, root, NOW, timeout)
        item, = queue.history(db, {"id":1}, "discovery")
        assert "results" not in item and "10 minutes" in item["reasons"][0]
        assert "audit" not in item and brief.brief(db, NOW)["peak"] == {}
        with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as data, data:
            for _ in range(5):
                data.execute("INSERT INTO markets VALUES(:ticker,:open_time,:close_time,:status,:result,:settlement_ts,:price_ranges_json)",
                             dict(M, open_time=utc_iso(END), close_time=utc_iso(END + PERIOD)))
        assert not source.screen(root, OPEN, 2)[0]["reasons"]
        assert queue.advance(db, root, NOW, lambda: None)
        assert "ambiguous" in queue.history(db, {"id":1}, "discovery")[1]["reasons"][0]


def test_conflict_counts_once():
    event = dict(state="busy", busy=True, partial=0, orders=0, cancelled=0, changed=False,
                 spread=None, depth=None, reserved=0)
    result = dict(events=[event], wallet=design.wallet(design.BASE, 100))
    counts = evidence.summarize([dict(results={"100": result})], "100")["counts"]
    assert counts["busy"] == counts["state_busy"] == 1


def test_calendar_freeze(tmp_path, root, monkeypatch):
    monkeypatch.setattr(queue, "utc_now", lambda: NOW)
    with closing(queue.connect(tmp_path)) as db:
        c = queue.cohort(db, NOW)
        with db:
            for i in range(design.TRAIN):
                db.execute("INSERT INTO rounds VALUES(1,'discovery',?,?,?)",
                           (i, utc_iso(OPEN + PERIOD * i), queue.pack({"reasons": ["missing"]})))
        assert queue.position(db, c)[0] == "freeze"
        queue.advance(db, root, NOW, lambda: None)
        frozen = queue.cohort(db, NOW)
        assert parse_utc(frozen["forward"]) > NOW
        assert queue.position(db, frozen) == ("holdout", 0, OPEN + design.TRAIN * PERIOD)
        assert "Insufficient" in frozen["rationale"]
        assert len(queue.unpack(frozen["trials"])) == 3
        assert queue.cohort(db, NOW) == frozen  # The plan stands until its last game.


@pytest.mark.parametrize("games", [0, 5, design.TRAIN])
def test_an_update_ends_the_study_and_the_next_one_uses_only_later_games(tmp_path, root, monkeypatch, games):
    monkeypatch.setattr(queue, "utc_now", lambda: NOW)
    with closing(queue.connect(tmp_path)) as db:
        queue.cohort(db, NOW)
        with db:
            for i in range(games):
                db.execute("INSERT INTO rounds VALUES(1,'discovery',?,?,?)",
                           (i, utc_iso(OPEN + PERIOD * i), queue.pack({"reasons": ["missing"]})))
        if games == design.TRAIN:
            queue.advance(db, root, NOW, lambda: None)  # The plan was chosen and its test had begun.
        saved, first = db.execute("SELECT * FROM rounds").fetchall(), queue.cohort(db, NOW)
        monkeypatch.setattr(queue, "VERSION", "other")
        for _ in range(2):  # A restart does not begin a third.
            fresh = queue.cohort(db, NOW)
            assert (fresh["id"], fresh["version"], fresh["plan"]) == (2, "other", None)
            assert queue.position(db, fresh) == ("discovery", 0, OPEN + games * PERIOD)
        assert db.execute("SELECT * FROM rounds").fetchall() == saved
        report = brief.brief(db, NOW)
        assert report["completed"] == [] and report["interrupted"] == [dict(id=1, start=first["forward"] or first["start"])]
        ended = dict(db.execute("SELECT * FROM cohorts WHERE id=1").fetchone())
        assert ended.pop("verdict") and first.pop("verdict") is None and ended == first


def test_nonoverlap_and_new_wallet_at_prospective_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "utc_now", lambda: NOW)
    with closing(queue.connect(tmp_path)) as db:
        c = queue.cohort(db, NOW)
        with db:
            for i in range(design.TRAIN):
                db.execute("INSERT INTO rounds VALUES(1,'discovery',?,?,?)",
                           (i, utc_iso(OPEN + PERIOD * i), queue.pack({"reasons": ["missing"]})))
        queue.advance(db, tmp_path, NOW, lambda: None)
        c = queue.cohort(db, NOW)
        first = parse_utc(c["forward"])
        hold = OPEN + design.TRAIN * PERIOD
        with db:
            for i in range(design.HOLD):
                db.execute("INSERT INTO rounds VALUES(1,'holdout',?,?,?)", (i, utc_iso(hold + PERIOD * i),
                    queue.pack({"results":{"100":{"wallet":{"slots":["7"]}}}})))
        assert queue.position(db, c) == ("forward", 0, first)
        assert not queue.advance(db, tmp_path, first + PERIOD, lambda: None)
        assert queue.previous(db, c, "forward") == {}
        assert queue.previous(db, c, "holdout")["100"]["slots"] == ["7"]
        with db:
            for i in range(design.FORWARD):
                db.execute("INSERT INTO rounds VALUES(1,'forward',?,?,?)",
                           (i, utc_iso(first + PERIOD * i), queue.pack({"reasons": ["missing"]})))
        end = first + PERIOD * design.FORWARD
        assert queue.advance(db, tmp_path, end + PERIOD, lambda: None)
        next_cohort = queue.cohort(db, end + PERIOD)
        assert next_cohort["id"] == 2 and queue.position(db, next_cohort) == ("discovery", 0, end)
        assert not queue.advance(db, tmp_path, end + PERIOD, lambda: None)
        assert brief.brief(db, end + PERIOD)["completed"][0]["verdict"] == "Insufficient evidence"


def test_cash_scenarios_and_recovery():
    start = design.JANUARY - timedelta(days=5)
    initial = design.scenarios(PLAN, start, start, {})
    assert all(v[1]["flows"] == 0 for v in initial.values())
    prior = {k:v[1] for k, v in initial.items()}
    for _ in range(2):
        charged = design.scenarios(PLAN, start, design.JANUARY, prior)
        assert charged["deposit"][1]["idle"] == 520
        assert charged["deposit"][0] == PLAN
        assert sum(charged["shortage"][1]["slots"]) == 25
        assert charged["shortage"][1]["flows"] == -75
    returned = design.scenarios(PLAN, start, start + timedelta(days=8), prior)
    assert returned["shortage"][1]["flows"] == 0
    assert returned["shortage"][1]["slots"] == [40, 40]
    assert returned["100"][1]["slots"] == [40, 40]
    tiny = design.wallet(PLAN, 50)
    design.cashflow(tiny, D(-51), "too much")
    assert tiny["flows"] == 0 and tiny["applied"] == ["too much refused"]


def test_search_is_reproducible_and_past_only():
    candidates = list(design.proposals(5))
    assert candidates == list(design.proposals(5))
    assert design.FAMILIES == ("hold", "later_hold", "settle", "no_stop")
    assert {len(p["slots"]) for p in candidates} == {1, 2, 3, 4}
    assert all(len(set(k for k, _ in p["slots"])) == len(p["slots"]) for p in candidates)
    row = dict(results={k:dict(events=[dict(at=utc_iso(OPEN), side="yes", size=3, reserved="3",
                                             cost="2.75", net=".25")]) for k, _ in design.singles()})
    later = {"reasons": ["missing"]}
    a, plan, _ = selection.search([row] * 80 + [later] * 64, 5)
    b, _, _ = selection.search([row] * 72 + [later] * 72, 5)
    assert a[0]["ranking"] == b[0]["ranking"] and a[0]["winner"] == b[0]["winner"]
    assert a[0]["next_observed"] == 8 and not b[0]["next_observed"]
    assert a[-1]["winner"] == design.digest(plan)
    assert selection.screen_plan(PLAN, [row])["blocked"] == 1
    with pytest.raises(ValueError):
        selection.search([row] * 145, 5)


def test_no_peeking_or_counting_missing_rounds():
    def arm(i, cents):
        event = dict(net=str(D(cents) / 100), qty=1, reserved=1, spread=None, depth=None,
                     state="closed", partial=0, orders=1, cancelled=0, busy=False, changed=False)
        return dict(wallet=dict(design.wallet(design.BASE, 100), slots=[100 + (i + 1) * D(cents) / 100]),
                    events=[event])
    rows = [dict(open=utc_iso(OPEN + PERIOD * i), reasons=[], results={
        "100": arm(i, 2), "benchmark": arm(i, 1), "stress": arm(i, 1)}) for i in range(design.FORWARD)]
    assert "vs_fixed" not in evidence.validation(rows[:-1], .025, prospective=True)
    assert "vs_fixed" not in evidence.validation(rows, .025, prospective=False)
    report = evidence.validation(rows, .025, prospective=True)
    assert report["vs_fixed"]["wins"] == 14 and report["verdict"].startswith("Paper signal")
    for number, minimum in [(4, 10), (5, 11), (20, 15)]:
        assert evidence.validation([], design.protocol(number)["alpha"], prospective=True)["min_untied"] == minimum
    assert design.protocol(19)["forward"] == 14 * 96
    assert design.protocol(20)["forward"] == 15 * 96
    assert "vs_fixed" not in evidence.validation(rows, .025, prospective=True, target=15 * 96)
    assert evidence.validation(rows, design.protocol(20)["alpha"], prospective=True)["verdict"] == "Insufficient evidence"
    assert evidence.sign_test([0, 0, -1, 1]) == dict(wins=1, untied=2, p=.75)
    insufficient = rows[:500] + [dict(reasons=["missing"])] * (len(rows) - 500)
    assert evidence.validation(insufficient, .025, prospective=True)["verdict"] == "Insufficient evidence"
    empty = evidence.validation([dict(reasons=["gap"])], .025, prospective=True)
    assert "arms" not in empty and empty["verdict"].startswith("Provisional")
    rows[-1]["results"].pop("stress")
    rows[-1]["arm_exclusions"] = {"stress":"missing"}
    assert evidence.validation(rows, .025, prospective=True)["verdict"] == "Insufficient evidence"


def test_pressure_and_pause(tmp_path, root):
    for name in ("quiet/results.json", "trials/report/results.json"):
        atomic(root / name, dict(as_of=utc_iso(OPEN)))
    assert source.pressure(root, tmp_path, OPEN) is None
    assert source.pressure(root, tmp_path, END)
    (tmp_path / "PAUSE").touch()
    assert "Paused" in source.pressure(root, tmp_path, OPEN)


def test_worker_rechecks_missing_newest_round(tmp_path, root, monkeypatch):
    with closing(queue.connect(tmp_path)) as db:
        task = worker.Worker(tmp_path, root, db)
        monkeypatch.setattr(worker, "utc_now", lambda: END)
        monkeypatch.setattr(task, "checkpoint", lambda force: None)
        monkeypatch.setattr(worker, "advance", lambda *args: False)
        with closing(sqlite3.connect(root / "quiet/observations.sqlite3")) as reader:
            with reader:
                reader.execute("DELETE FROM rounds")
            task.step()
            assert read(task.path)["quality"]["clean"] == 0
            with reader:
                reader.execute("INSERT INTO rounds VALUES(?,250,0,4,0,2,0)", (M["ticker"],))
        task.step()
        assert read(task.path)["quality"]["clean"] == 1


def test_worker_atomic_publish_and_yield(tmp_path, root, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(worker, "utc_now", lambda: NOW)
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda path: SimpleNamespace(free=3 * 2**30))
    monkeypatch.setattr(worker.os, "getloadavg", lambda: (0, 0, 0))
    for name in ("quiet/results.json", "trials/report/results.json"):
        atomic(root / name, dict(as_of=utc_iso(NOW)))
    with closing(queue.connect(tmp_path)) as db:
        task = worker.Worker(tmp_path, root, db)
        task.step()
        report = read(task.path)
        assert report["research"]["processed"] == 1 and report["api_cost"] == 0
        assert M["ticker"] not in json.dumps(report)
        (tmp_path / "PAUSE").touch()
        with pytest.raises(worker.YieldWork):
            task.step()
        monkeypatch.setattr(worker, "utc_now", lambda: NOW + PERIOD * 8)
        task.publish("Paused by operator")
        assert read(task.path)["computed_at"] == utc_iso(NOW)
        (tmp_path / "PAUSE").unlink()
        with monkeypatch.context() as context:
            def stop_again(*args):
                task.publish("Replaying a closed round")
                raise worker.YieldWork("pause")
            context.setattr(worker, "advance", stop_again)
            context.setattr(worker, "pressure", lambda *args: None)
            with pytest.raises(worker.YieldWork):
                task.step()
            assert read(task.path)["computed_at"] == utc_iso(NOW + PERIOD * 8)
        monkeypatch.setattr(worker, "utc_now", lambda: NOW)
        task.step()
        assert read(task.path)["research"]["processed"] == 2
        monkeypatch.setattr(worker.shutil, "disk_usage", lambda path: SimpleNamespace(free=123))
        with pytest.raises(worker.YieldWork, match="Storage limit"):
            task.step()
        monkeypatch.setattr(worker.shutil, "disk_usage", lambda path: SimpleNamespace(free=3 * 2**30))
        monkeypatch.setattr(worker.os, "getloadavg", lambda: (4, 0, 0))
        with pytest.raises(worker.YieldWork):
            task.step()


def test_brief_auth_and_no_control(tmp_path):
    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=True, cookie_secure=False,
                    dashboard_username="tester", dashboard_password_hash=hash_password("secret-test-only"),
                    dashboard_session_secret=secrets.token_hex(32))
    cfg.ensure_directories()
    with closing(OperationalStore(cfg.db_path)) as db:
        api = create_app(config=cfg, store=db, parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        url = "/api/practice/research"
        assert api.get(url).status_code == 401
        from test_auth_and_security import _extract_csrf
        login = _extract_csrf(api.get("/login").data)
        assert api.post("/login", data=dict(username="tester", password="secret-test-only", csrf_token=login)).status_code == 302
        assert api.get(url).status_code == 503
        (tmp_path / "discovery").mkdir()
        atomic(tmp_path / "discovery/brief.json", {"state": "ready"})
        assert api.get(url).json == {"state": "ready"}
        assert api.get(url).headers["Cache-Control"] == "no-store"
        assert api.post(url).status_code == 405
        assert b'href="#research"' in api.get("/").data
