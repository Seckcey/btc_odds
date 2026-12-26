"""End-to-end practice observer checks with small, entirely invented tapes."""

from contextlib import closing
from datetime import timedelta
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import secrets
import sqlite3

import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.auth import hash_password
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.maker import RECIPES
from kalshi_btc_lab.maker_worker import Replay, initialize, open_reader, tick, trial_reader
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso
from kalshi_btc_lab.web import create_app
from test_maker_tape import OPEN, TICKER, trade, write_fixture


# A recipe that took part until December 2026. Its old orders and results stay in the files, and nothing counts them.
REMOVED = "trial_lower_settle_d63884ce25bbfc77"


def stamp(seconds):
    return utc_iso(OPEN + timedelta(seconds=seconds))


def setup(root):
    (root / "trials/report").mkdir(parents=True)
    (root / "state").mkdir()
    with closing(sqlite3.connect(root / "trials/trials.sqlite3")) as orders, orders:
        orders.execute("CREATE TABLE paper_orders(intent_id,experiment_id,ticker,side,side_action,submitted_at_utc,limit_price)")
        for recipe in (*RECIPES, REMOVED):
            for i, action in enumerate(("sell", "buy", "buy")):
                orders.execute("INSERT INTO paper_orders VALUES(?,?,?,?,?,?,?)",
                               (i, recipe, TICKER, "yes", action, stamp(i), "0.60"))
        orders.execute("INSERT INTO paper_orders VALUES(1,'another',?,'no','buy',?,'.1')", (TICKER, stamp(1)))
    with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as markets, markets:
        markets.execute("CREATE TABLE markets(ticker,open_time,close_time,fee_multiplier,status,result,settlement_ts)")
        markets.execute("INSERT INTO markets VALUES(?,?,?,'1','active','yes',?)",
                        (TICKER, stamp(0), stamp(900), stamp(905)))
    write_fixture(root / "raw", trades=[trade(count_fp="13")])


def observe_at(db, root, home, seconds, *, fresh=True):
    if fresh:
        (root / "trials/report/results.json").write_text(json.dumps(
            dict(as_of=stamp(seconds), ticker=TICKER, last_quote=stamp(seconds))))
    tick(db, root, home, OPEN + timedelta(seconds=seconds))
    return json.loads((home / "report/results.json").read_text())


def test_worker_lifecycle_and_recovery(tmp_path):
    root, home = tmp_path / "input", tmp_path / "maker"
    setup(root)
    assert set(RECIPES) == {"trial_settle_19e521f5babcd6f5"}
    with closing(initialize(home, OPEN)) as db:
        first = observe_at(db, root, home, 2)
        assert first["totals"]["pending"] == 1
        assert all(r["latest"]["state"] == "watching" for r in first["rows"])
        result = observe_at(db, root, home, 15)
        assert all(r["latest"]["state"] == "settling" for r in result["rows"])
        for r in result["rows"]:
            assert float(r["latest"]["wait"]["qty"]) == 2
            assert float(r["latest"]["now"]["qty"]) == r["quantity"]
        assert result["totals"]["compared"] == 0
        assert observe_at(db, root, home, 920, fresh=False)["state"] == "delayed"
    # The first snapshot of execution stands even if the raw data later changes.
    write_fixture(root / "raw", trades=[trade(count_fp="77")])
    with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as markets, markets:
        markets.execute("UPDATE markets SET status='finalized'")
    with closing(initialize(home, OPEN + timedelta(seconds=900))) as db:
        assert observe_at(db, root, home, 903)["totals"]["compared"] == 0
        later = observe_at(db, root, home, 930)
        assert later["started"] == first["started"]
        assert later["totals"]["compared"] == 1
        assert later["totals"]["wait"]["partial"] == 1
        assert later["totals"]["signals"] == 1
        assert later["totals"] == observe_at(db, root, home, 935)["totals"]
        (root / "trials/trials.sqlite3").rename(root / "trials/offline")
        lost = observe_at(db, root, home, 940)
        assert lost["state"] == "delayed" and lost["totals"] == later["totals"]


def test_partial_first_round_and_read_only_inputs(tmp_path):
    root = tmp_path / "input"
    setup(root)
    home = tmp_path / "maker"
    for reader in (open_reader, trial_reader):
        with closing(reader(root)) as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("CREATE TABLE unexpected(value)")
    with closing(initialize(home, OPEN + timedelta(milliseconds=1))) as db:
        assert observe_at(db, root, home, 24)["totals"]["signals"] == 0


def test_missing_evidence_is_never_scored_as_a_miss(tmp_path):
    root, home = tmp_path / "input", tmp_path / "maker"
    setup(root)
    write_fixture(root / "raw", trades=[])
    with closing(initialize(home, OPEN)) as db:
        assert observe_at(db, root, home, 15)["totals"]["pending"] == 1
        assert observe_at(db, root, home, 60)["totals"]["pending"] == 1
        result = observe_at(db, root, home, 935)
        assert result["totals"]["excluded"] == 1
        assert result["totals"]["exclusions"] == {"Missing trade evidence": 1}
        assert result["totals"]["compared"] == result["totals"]["missed_wins"] == 0


def test_results_of_a_removed_recipe_stay_saved_and_uncounted(tmp_path):
    root, home = tmp_path / "input", tmp_path / "maker"
    setup(root)
    old = [("lower_settle", TICKER, "settled", '{"key": "lower_settle"}'),
           ("lower_settle", "KXBTC15M-26JUL182000-00", "watching", '{"key": "lower_settle"}')]
    with closing(initialize(home, OPEN)) as db:
        with db:
            db.executemany("INSERT INTO pairs VALUES(?,?,?,?)", old)
        observe_at(db, root, home, 15)
        result = observe_at(db, root, home, 60)
        assert [r["key"] for r in result["rows"]] == ["settle"] and result["totals"]["signals"] == 1
        assert sorted(db.execute("SELECT * FROM pairs WHERE recipe='lower_settle'")) == sorted(old)


def test_replay_keeps_publishing_and_survives_a_bad_pair(tmp_path, monkeypatch):
    root, home = tmp_path / "input", tmp_path / "maker"
    setup(root)
    from kalshi_btc_lab import maker_worker
    gate = Event()

    def injected(raw, pair):
        assert gate.wait(5)
        raise ValueError("synthetic failure")

    monkeypatch.setattr(maker_worker, "compare", injected)
    with closing(initialize(home, OPEN)) as db, ThreadPoolExecutor(max_workers=1) as pool:
        replay, cache = Replay(pool), {}
        def poll(second):
            tick(db, root, home, OPEN + timedelta(seconds=second), replay=replay, cache=cache)
            return json.loads((home / "report/results.json").read_text())
        assert poll(15)["totals"]["pending"] == 1
        assert poll(17)["as_of"] == stamp(17)
        gate.set()
        for second in range(18, 23):
            if replay.job:
                assert not replay.job.running() or gate.is_set()
                replay.job.exception(timeout=5)
            current = poll(second)
        assert current["totals"]["excluded"] == 1
        assert [r["latest"]["state"] for r in current["rows"]] == ["excluded"]


@pytest.mark.parametrize("auth", [False, True])
def test_maker_dashboard_read_only(tmp_path, auth):
    cfg = LabConfig(data_dir=tmp_path, research_dir=None, auth_enabled=auth,
                    dashboard_username="tester", dashboard_password_hash=hash_password(secrets.token_hex(20)),
                    dashboard_session_secret=secrets.token_hex(32))
    cfg.ensure_directories()
    with closing(OperationalStore(cfg.db_path)) as store:
        api = create_app(config=cfg, store=store, parquet_analytics=ParquetAnalytics(cfg.parquet_dir)).test_client()
        path = "/api/practice/maker"
        if auth:
            assert api.get(path).status_code == 401
            return
        assert api.get(path).json["state"] == "offline"
        (tmp_path / "maker").mkdir()
        (tmp_path / "maker/results.json").write_text('{"mode":"practice","state":"ready","rows":[]}')
        assert api.get(path).json["state"] == "ready"
        assert api.get(path).cache_control.no_store
        assert api.post(path).status_code == 405
        page = api.get("/").get_data(as_text=True)
        assert 'href="#maker-test"' in page and 'id="maker-test"' in page
        assert page.index("practice.js") < page.index("maker.js")
        assert "maker.js" not in api.get("/round").get_data(as_text=True)
