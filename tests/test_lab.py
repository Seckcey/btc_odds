"""Synthetic forward tests, no exchange and no running ledgers."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import re
import secrets
import sqlite3

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.auth import hash_password
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.lab_plan import RULES, atomic, catalog, freeze, settings, request_test, read
from kalshi_btc_lab.lab_worker import Session
from kalshi_btc_lab.lab_results import compare, measure, old_totals
from kalshi_btc_lab import maker
from kalshi_btc_lab.quiet_trial_worker import TrialRound
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso
from kalshi_btc_lab.web import create_app

from test_quiet_trials import OPEN, MARKET, send, warm

T = MARKET["ticker"]
END = OPEN + timedelta(minutes=15)
PLAN = dict(budget="80", size=5, cap="7", days=7, baseline="settle", challenger="no_stop",
            slots=[dict(key=k, cash="40", size=5) for k in ("settle", "no_stop")])


@pytest.mark.parametrize("change", [dict(budget="79.99"), dict(size=True), dict(size=0), dict(days=2),
    dict(budget="NaN"), dict(cap="-3"), dict(slots=[]), dict(slots=PLAN["slots"] * 3),
    dict(slots=[dict(key="lower_settle", cash="1", size=1)]), dict(baseline="lower_settle"), dict(foo=1),
    dict(slots=[dict(key="hold", cash="0.001", size=1)]), dict(baseline="no_stop")])
def test_validate(change):
    with pytest.raises(ValueError):
        settings({**PLAN, **change})


def test_finish_uses_time_inside_shared_mailbox_lock(tmp_path, monkeypatch):
    import fcntl
    from kalshi_btc_lab import lab_plan
    plan = freeze(PLAN, OPEN - timedelta(minutes=1))
    atomic(tmp_path / "plan.json", plan)
    atomic(tmp_path / "status.json", dict(at=utc_iso(OPEN), rules=RULES, id=plan["id"], finished=False))
    calls = []
    original = fcntl.flock

    def acquire(handle, mode):
        original(handle, mode)
        calls.append((handle.name, mode))

    monkeypatch.setattr(fcntl, "flock", acquire)
    monkeypatch.setattr(lab_plan, "utc_now", lambda: OPEN if calls else OPEN-timedelta(seconds=1))
    stop = request_test(tmp_path, tmp_path, {"finish": plan["id"]})
    assert stop["end"] == utc_iso(END)
    assert lab_plan.round_end(tmp_path, plan) == END
    assert calls == [(str(tmp_path / "submit.lock"), mode) for mode in (fcntl.LOCK_EX, fcntl.LOCK_SH)]


def test_locked_plan_and_early_finish(tmp_path):
    now = OPEN - timedelta(seconds=15)
    def submit(data):
        return request_test(tmp_path, tmp_path, data, now)
    def status(id=None, finished=False):
        atomic(tmp_path / "status.json", dict(at=utc_iso(now+timedelta(milliseconds=50)), rules=RULES, id=id, finished=finished))
    with pytest.raises(RuntimeError):
        submit(PLAN)
    status()
    plan = submit(PLAN)
    assert plan["start"] == utc_iso(OPEN)
    assert plan["end"] == utc_iso(OPEN + timedelta(days=7))
    with pytest.raises(RuntimeError):
        submit(PLAN)
    status(plan["id"])
    early = submit(dict(finish=plan["id"]))
    assert early["end"] == utc_iso(OPEN)
    assert submit(dict(finish=plan["id"])) == early
    assert read(tmp_path / "plan.json") == plan
    status(plan["id"], True)
    with pytest.raises(RuntimeError, match="already finished"):
        submit(dict(finish=plan["id"]))
    assert submit(PLAN)["id"] != plan["id"]


@pytest.fixture
def lab(tmp_path):
    (tmp_path / "report").mkdir()
    (tmp_path / "inbox").mkdir()
    plan = freeze(PLAN, OPEN - timedelta(minutes=1))
    with closing(Session(tmp_path, plan, OPEN)) as s:
        yield s, {a.key: a for a in s.accounts}, TrialRound(MARKET, s.accounts, started_at=OPEN)


def test_budget_limit_entry_exit_and_restart(lab):
    s, a, r = lab
    assert list(a) == ["hold", "later_hold", "settle", "no_stop", "slot1", "slot2"]
    assert len({x.id for x in a.values()}) == len(a)
    assert sum(x.recipe.start for x in a.values() if x.desk) == 80
    assert all(x.recipe.start == 80 and x.recipe.entry.contracts == 5 for x in a.values() if not x.desk)
    warm(r)
    send(r, 181.25)
    assert a["slot1"].event(T)["state"] == "pending"
    assert a["slot2"].event(T)["state"] == "busy"
    send(r, 181.50)
    a["slot2"].state = "no_room"
    send(r, 182)
    assert a["slot1"].event(T)["state"] == "held"
    assert a["slot2"].event(T)["state"] == "cap"
    assert a["slot1"].event(T)["qty"] == "5"
    assert D(a["settle"].event(T)["price"]) == D(".92")
    assert not r.failed
    assert a["slot1"].broker.available_cash_usd < 40
    send(r, 183, bid=".97", ask=".971")
    send(r, 183.25, bid=".97", ask=".971")
    assert a["no_stop"].event(T)["state"] == "closed"
    assert D(a["no_stop"].event(T)["net"]) > 0
    assert a["slot1"].event(T)["state"] == "held"
    assert a["slot1"]._checked(OPEN, ("no", D(".92"))) is False
    assert a["slot1"].block == "opposite"
    s.collect(T, END, r)
    s.publish(END, False, END, END)
    with closing(Session(s.home, s.plan, END)) as restarted:
        assert T in restarted.pending
        assert restarted.accounts[-2].event(T)["qty"] == "5"
        assert restarted.accounts[-2].broker.available_cash_usd == a["slot1"].broker.available_cash_usd


def test_original_scan_does_not_block_tape(lab, monkeypatch):
    from threading import Event, get_ident
    from kalshi_btc_lab import lab_worker
    s, _, _ = lab
    main = get_ident()
    started, drained = Event(), Event()
    atomic(s.home / "inbox/plan.json", s.plan)
    monkeypatch.setattr(lab_worker, "open_reader", lambda root: sqlite3.connect(":memory:"))

    def scan(root, db, now):
        assert get_ident() != main
        db.execute("SELECT 1")
        started.set()
        assert drained.wait(3)
        return {"ok": True}

    def drain(root):
        assert get_ident() == main and started.wait(3)
        drained.set()
        raise StopIteration

    monkeypatch.setattr(lab_worker, "old_totals", scan)
    monkeypatch.setattr(lab_worker, "Session", lambda *args: s)
    monkeypatch.setattr(s, "step", lambda *args: None)
    monkeypatch.setattr(s, "close", lambda: None)
    monkeypatch.setattr(s, "drain", drain)
    with pytest.raises(StopIteration):
        lab_worker.run(s.home, s.home)
    assert read(s.home / "report/recent.json") == {"ok": True}


def test_slow_report_still_reads_prices(lab, monkeypatch):
    from threading import Event, get_ident
    s, _, s_round = lab
    s.current = s_round
    main = get_ident()
    drained = Event()

    def slow_publish(*args):
        assert drained.wait(3)
        raise OSError("write failed")

    def drain(root):
        assert get_ident() == main
        drained.set()

    monkeypatch.setattr(s, "publish", slow_publish)
    monkeypatch.setattr(s, "drain", drain)
    with pytest.raises(OSError, match="write failed"):
        s.publish_while_reading(s.home, END, False, END, END)
    assert drained.is_set()


def test_missing_episode_and_incremental_publication(lab, monkeypatch):
    from kalshi_btc_lab import lab_worker
    s, accounts, r = lab
    s.events["slot1"][T] = dict(state="held", end=utc_iso(END), gap=False)
    s.publish(END, False, END, END)
    writes = []
    monkeypatch.setattr(lab_worker, "atomic", lambda path, data: writes.append(path.name))
    s.collect(T, END)
    assert s.events["slot1"][T]["state"] == "unknown"
    s.publish(END, False, END, END)
    assert writes == ["slot1.json", "scores.json"]


def test_partial_fill_then_gap_and_unknown(lab):
    s, a, r = lab
    warm(r)
    send(r, 181.25)
    send(r, 181.50, size="2")
    assert D(a["slot1"].event(T)["qty"]) == 2
    assert not a["slot1"].broker.has_active_orders
    r.gap(OPEN + timedelta(seconds=181.6))
    s.collect(T, END, r)
    assert s.events["slot1"][T]["gap"]


def test_unknown_arrival_is_not_no_trade(lab):
    s, a, r = lab
    warm(r)
    send(r, 181.25)
    r.gap(OPEN + timedelta(seconds=181.35))
    e = a["settle"].event(T)
    assert e["state"] == "unknown" and measure([e], 1)["missing"] == 1
    assert a["settle"].broker.available_cash_usd == 80
    assert a["settle"].broker.episode_meta[f"{a['settle'].id}:{T}"]["state"] == "cancelled_unfilled"


def test_no_double_count_or_missing_profit():
    rows = [dict(state="closed", net=str(n), qty="1", cost="1", fee=".01", side="yes") for n in (2, 2, 2, -5)]
    rows += [dict(state="skip"), dict(state="cash"), dict(state="unknown"), dict(state="held")]
    s = measure(rows, 10)
    assert (s["net"], s["drop"], s["minus_three"], s["penny"]) == ("1", "5", "-5", "0.96")
    assert s["known"] == 6 and s["missing"] == 3 and s["pending"] == 1
    pairs = compare(dict(enumerate(rows)), dict(enumerate(reversed(rows))))
    assert pairs["known"] == 4 and not pairs.get("both")
    assert pairs["delta"] == "0" and pairs["left"] == pairs["right"] == 2


@pytest.mark.parametrize("auth", [True, False])
def test_lab_api(tmp_path, auth):
    password = secrets.token_hex(20)
    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=auth,
                    dashboard_username="tester", dashboard_password_hash=hash_password(password),
                    cookie_secure=False,
                    dashboard_session_secret=secrets.token_hex(32))
    cfg.ensure_directories()
    with closing(OperationalStore(cfg.db_path)) as store:
        api = create_app(config=cfg, store=store, parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        path = "/api/practice/lab"
        token = "dev"
        if auth:
            assert api.get(path + "/status").status_code == api.post(path, json=PLAN).status_code == 401
            from test_auth_and_security import _extract_csrf
            login = _extract_csrf(api.get("/login").data)
            assert api.post("/login",data=dict(username="tester",password=password,csrf_token=login)).status_code == 302
            token = re.search(r'data-token="([a-f0-9]+)"', api.get("/").get_data(as_text=True)).group(1)
            assert api.post(path, headers={"X-Practice-CSRF":"wrong"}, json=PLAN).status_code == 403
        assert api.post(path, json=PLAN).status_code == 403
        assert api.get(path + "/status").status_code == 503
        assert api.get(path + "/invalid/foo").status_code == 404
        (tmp_path / "lab").mkdir()
        (tmp_path / "lab-inbox").mkdir()
        atomic(tmp_path / "lab/status.json", dict(at=utc_iso(), rules=RULES, id=None, finished=True))
        headers = {"X-Practice-CSRF": token}
        assert api.post(path, headers=headers, json=PLAN).status_code == 202
        assert api.post(path, headers=headers, json=PLAN).status_code == 409
        assert api.get(path + "/status").cache_control.no_store
        assert "Fair tests" in api.get("/").get_data(as_text=True)


def test_pending_settlement_and_early_finish_publish_once(lab):
    s, a, r = lab
    warm(r)
    send(r, 181.25)
    send(r, 181.50)
    s.current = r
    atomic(s.home / "inbox/finish.json", {"id": s.plan["id"], "end": utc_iso(END)})
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
        db.execute("INSERT INTO markets VALUES(?,?,?,?,?)", (T, "active", MARKET["close_time"], None, None))
        s.step(db, s.home, END + timedelta(seconds=5))
        assert not s.finish and s.pending == {T}
        assert read(s.output)["scores"]["slot1"]["all"]["pending"] == 1
        db.execute("UPDATE markets SET status='finalized',result='yes',settlement_ts=?", (utc_iso(END + timedelta(seconds=20)),))
        s.step(db, s.home, END + timedelta(seconds=16))
        assert not s.finish
        s.step(db, s.home, END + timedelta(seconds=21))
        assert s.finish and not s.pending
        board = read(s.output)
        assert board["rounds"] == 1 and board["scores"]["slot1"]["all"]["trades"] == 1
        assert board["scores"]["slot1"]["all"]["missing"] == 1  # missing last minutes of tape
        assert board["scores"]["slot2"]["all"]["states"]["cap"] == 1
        assert a["slot1"].broker.cash_balance_usd > 40
        s.step(db, s.home, END + timedelta(seconds=60))
        assert read(s.output) == board


def test_old_views_use_market_close_and_never_charge_fees_twice(tmp_path):
    from kalshi_btc_lab.quiet import RECIPES
    key = RECIPES[0]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE markets(ticker,close_time)")
        for t, offset in [(T, 0), ("past", -7), ("future", 1)]:
            db.execute("INSERT INTO markets VALUES(?,?)", (t, utc_iso(END+timedelta(days=offset))))
        for path in ["quiet/practice", "trials/trials"]:
            f = tmp_path / (path + ".sqlite3")
            f.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(f)) as ledger:
                ledger.execute("CREATE TABLE paper_episodes(experiment_id,ticker,committed_cash_usd,"
                               "realized_net_proceeds_usd,state,closed_at_utc,exit_reason)")
                if path == "quiet/practice":
                    for t in [T, "past", "future"]:
                        ledger.execute("INSERT INTO paper_episodes VALUES(?,?,?,?,?,?,NULL)",
                                       (key.experiment_id,t,"2.9","3","closed",utc_iso(END)))
                    ledger.execute("INSERT INTO paper_episodes VALUES(?,?,?,?,?,?,?)",
                                   (RECIPES[-1].experiment_id,T,"0","0","closed",utc_iso(END),"unobserved_entry"))
                ledger.commit()
        result = old_totals(tmp_path,db,END)
        assert list(result["rows"]) == ["hold", "later_hold", "settle", "no_stop"]
        assert result["rows"][key.key]["168"] == {"net":"0.1","count":1,"known":True}
        assert not result["rows"]["later_hold"]["24"]["known"]


def test_fee_wait_windows_share_same_denominator(monkeypatch,tmp_path):
    from test_maker import book, print_at, signal, NOW
    def observe(*args,**kw):
        return (book(),book(),[print_at(seconds=2,qty="1"),print_at(seconds=6,qty="5")],
                [(NOW+timedelta(seconds=1),D(0),None,D(0))])
    monkeypatch.setattr(maker,"observe",observe)
    fresh = dict(signal(), **maker.compare(tmp_path,signal()), state="settled")
    maker.settled(fresh,"yes","yes")
    old = {k:v for k,v in fresh.items() if k!="scenarios"}
    report = maker.summary([old,fresh])
    assert report["compared"] == 2
    assert {r["compared"] for r in report["sensitivity"].values()} == {1}
    assert report["sensitivity"]["3_visible"]["wait"]["partial"] == 1
    assert report["sensitivity"]["3_keep"]["missed_wins"] == 1
    assert fresh["scenarios"]["10_visible"] == fresh["wait"]
    assert D(fresh["scenarios"]["10_visible"]["qty"]) > D(fresh["scenarios"]["3_visible"]["qty"])
    # Older code may have settled only the original pair during a rollback.
    fresh["scenarios"]["3_keep"]["net"] = None
    assert {r["compared"] for r in maker.summary([fresh])["sensitivity"].values()} == {0}
    short = signal(close=NOW+timedelta(seconds=65))
    replay = dict(short, **maker.compare(tmp_path,short), state="settled")
    maker.settled(replay,"yes","yes")
    assert not replay["scenarios"] and maker.summary([replay])["compared"] == 1


def test_near_boundary_and_cancellation(lab):
    assert freeze(PLAN, OPEN - timedelta(seconds=1))["start"] == utc_iso(END)
    assert settings(dict(PLAN,cap=".50"))["cap"] == "0.50"
    s, _, _ = lab
    atomic(s.home / "inbox/finish.json", dict(id=s.plan["id"],end=utc_iso(OPEN)))
    s.step(None,s.home,OPEN-timedelta(seconds=10))
    assert read(s.output)["finished"]
    assert read(s.output)["rounds"] == 0


@pytest.mark.parametrize("closed", [True,False])
def test_rule_change_never_reopens_old_broker(lab,closed):
    s,_,_=lab
    s.publish(END,closed,END,END+timedelta(days=1))
    original = read(s.output)
    obsolete = dict(s.plan,rules="old")
    with closing(Session(s.home,obsolete,END)) as old:
        assert old.status()["finished"] and not old.store
        if closed:
            assert read(s.output) == original
        else:
            assert read(s.output)["interrupted"]
            assert read(s.output)["actual_end"] == original["through"]
        atomic(s.home/"inbox/plan.json",obsolete)
        atomic(s.home/"report/status.json",dict(old.status(),at=utc_iso(END),rules=RULES))
        assert request_test(s.home/"inbox",s.home/"report",PLAN,END)["id"] != s.plan["id"]


@pytest.mark.parametrize("lost_market", [True,False])
def test_no_result_never_becomes_a_loss_or_locks_lab(lab, lost_market):
    s,a,r=lab
    warm(r)
    send(r,181.25)
    send(r,181.50)
    s.current=r
    atomic(s.home / "inbox/finish.json",dict(id=s.plan["id"],end=utc_iso(END)))
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory=sqlite3.Row
        db.execute("CREATE TABLE markets(ticker,status,close_time,settlement_ts,result)")
        if not lost_market:
            db.execute("INSERT INTO markets VALUES(?,?,?,?,?)",(T,"active",utc_iso(END),None,None))
        s.step(db,s.home,END+timedelta(seconds=30))
        assert not s.finish
        s.step(db,s.home,END+timedelta(days=1))
        assert s.finish and s.events["slot1"][T]["state"] == "unknown"
        assert read(s.output)["scores"]["slot1"]["all"]["trades"] == 0
        assert a["slot1"].broker.cash_balance_usd < 40
        assert D(read(s.output)["scores"]["slot1"]["all"]["locked"]) > 0
        assert not a["slot1"].previous_position()
        a["slot1"].last_seen = "new-round"
        assert not a["slot1"].previous_position()
        a["slot1"].settle(dict(MARKET,status="finalized",result="yes"),END+timedelta(days=2))
        assert a["slot1"].broker.cash_balance_usd < 40


def test_busy_is_not_a_false_signal_and_goal_survives(lab):
    from kalshi_btc_lab.quiet_worker import rotate_accounts
    s,a,r=lab
    a["slot2"].screen = a["later_hold"].screen
    warm(r,bid=".957",ask=".958",multiplier="5")  # A fee this high leaves no room for a 3% goal.
    send(r,181.25,bid=".957",ask=".958",multiplier="5")
    assert a["slot1"].event(T)["state"] == "pending"
    assert a["slot2"].event(T)["state"] == "skip"
    rotate_accounts(s.accounts,END,None)
    assert a["no_stop"].event(T)["state"] == "goal"
    info = {r["key"]: (r["hold"],r["minute"],r["entry_goal"],r["goal"],r["minutes"],r["low"],r["high"]) for r in catalog()}
    assert info == dict(hold=(True,3,3,None,None,90.5,95.8), later_hold=(True,8,3,None,None,90.5,95.8),
                        settle=(True,3,None,None,None,90.5,95.8), no_stop=(False,3,None,3,5,90.5,95.8))


def test_restart_timestamp_does_not_predate_buys(lab):
    s,a,r=lab
    warm(r)
    send(r,181.25)
    restart = OPEN+timedelta(minutes=4)
    with closing(Session(s.home,s.plan,restart)) as reopened:
        m = reopened.accounts[-2].event(T)
        assert m["state"] == "unknown" and m["closed"] == utc_iso(restart)
        assert reopened.accounts[-2].start == OPEN


def test_last_round_finish_is_a_clear_conflict(tmp_path):
    plan = freeze(PLAN,OPEN-timedelta(seconds=30))
    now = OPEN + timedelta(days=7,minutes=-6)
    atomic(tmp_path / "status.json",dict(id=plan["id"],at=utc_iso(now),rules=RULES,finished=False))
    atomic(tmp_path / "plan.json",plan)
    with pytest.raises(RuntimeError,match="last round"):
        request_test(tmp_path,tmp_path,dict(finish=plan["id"]),now)
    assert not (tmp_path/"finish.json").exists()


def test_frozen_simulation_covers_local_dependencies():
    import ast
    from pathlib import Path
    from kalshi_btc_lab import lab_plan
    for module in lab_plan.RULE_MODULES:
        path = Path(lab_plan.__file__).with_name(module + ".py")
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.ImportFrom) and node.level and node.module:
                assert node.module in lab_plan.RULE_MODULES, (module, node.module)


@pytest.mark.parametrize("cash,cap,reason", [("1","7","cash"), ("40","2","cap")])
def test_busy_slot_still_checks_budget(tmp_path, cash, cap, reason):
    (tmp_path / "report").mkdir()
    slots = [dict(key="settle", cash="40", size=1), dict(key="no_stop", cash=cash, size=5)]
    plan = freeze(dict(PLAN, slots=slots, cap=cap), OPEN-timedelta(seconds=30))
    with closing(Session(tmp_path, plan, OPEN)) as s:
        r = TrialRound(MARKET, s.accounts, started_at=OPEN)
        warm(r)
        send(r, 181.25)
        assert not r.failed
        assert s.accounts[-2].event(T)["state"] == "pending"
        assert s.accounts[-1].event(T)["state"] == reason


def test_busy_requires_reachable_target(tmp_path):
    (tmp_path / "report").mkdir()
    plan = freeze(dict(PLAN,slots=[dict(key=k,cash="40",size=5) for k in ("settle","no_stop")]),OPEN-timedelta(seconds=30))
    with closing(Session(tmp_path,plan,OPEN)) as s:
        r=TrialRound(MARKET,s.accounts,started_at=OPEN)
        warm(r,bid=".957",ask=".958",multiplier="5")
        send(r,181.25,bid=".957",ask=".958",multiplier="5")
        assert not r.failed
        assert s.accounts[-2].event(T)["state"] == "pending"
        assert s.accounts[-1].event(T)["state"] == "goal"


def test_original_zero_requires_actual_observations(tmp_path):
    from kalshi_btc_lab.quiet import RECIPES
    key = RECIPES[0]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE markets(ticker,close_time)")
        db.execute("INSERT INTO markets VALUES(?,?)",(T,utc_iso(END)))
        for filename in ["quiet/practice","trials/trials"]:
            with closing(OperationalStore(tmp_path/(filename+".sqlite3"))) as ledger:
                if filename=="quiet/practice":
                    ledger.get_or_init_cohort_forward_start(key.experiment_id,key.digest,utc_iso(END-timedelta(hours=6)))
        with closing(sqlite3.connect(tmp_path/"quiet/observations.sqlite3")) as counts:
            counts.execute("CREATE TABLE rounds(ticker,samples,partial,gaps,pause)")
            counts.execute("INSERT INTO rounds VALUES(?,250,0,0,1)",(T,))
            counts.commit()
        result=old_totals(tmp_path,db,END)
        assert not result["rows"][key.key]["24"]["known"]
        with closing(sqlite3.connect(tmp_path/"quiet/observations.sqlite3")) as counts:
            for i in range(1, 24):
                db.execute("INSERT INTO markets VALUES(?,?)", (str(i), utc_iso(END-timedelta(minutes=15*i))))
                counts.execute("INSERT INTO rounds VALUES(?,250,0,0,1)", (str(i),))
            counts.commit()
        rows = old_totals(tmp_path, db, END)["rows"][key.key]
        assert rows["6"] == dict(net="0", known=True, count=0)
        assert not rows["24"]["known"] and not rows["168"]["known"]
