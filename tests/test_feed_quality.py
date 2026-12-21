"""Explain failed rounds from synthetic records only. Never use a host ledger or a real account."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
import gzip
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

from kalshi_btc_lab import discovery, feed_quality
from kalshi_btc_lab.feed_quality import (
    MAX_REPORT_BYTES, REPORT_SECONDS, RETRY_SECONDS, FeedQuality, Reporter, describe, read_report,
)
from kalshi_btc_lab.lab_plan import PERIOD
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from test_auth_and_security import _extract_csrf, _make_auth_app

posix = pytest.mark.skipif(find_spec("fcntl") is None, reason="The practice readers need POSIX file locks")
READERS = ("quiet", "trials")
OPEN = datetime(2026, 12, 19, 5, tzinfo=UTC)
END = OPEN + 96 * PERIOD
NOW = END + timedelta(seconds=40)
GOOD = dict(samples=250, gaps=0, pause=2.0, partial=0, delayed=1, reconnects=0)
ABSENT = {"state": "unavailable", "missing": []}
ROUTE = "/api/practice/research/rounds"


def ticker(i):
    return f"KXBTC15M-26DEC19{i + 1:04d}-15"


def opened(i):
    return utc_iso(OPEN + i * PERIOD)


def make(root, changes=None, first=None, no_market=()):
    """Write rounds -1 to 95. `changes` maps (round, reader) to new values, or None for no record."""
    rounds = range(-1, 96)
    (root / "state").mkdir(parents=True)
    with closing(sqlite3.connect(root / "state/kalshi_lab.sqlite3")) as db, db:
        db.execute("CREATE TABLE markets(ticker,open_time,close_time,status,result,settlement_ts,price_ranges_json)")
        db.executemany("INSERT INTO markets VALUES(?,?,?,'settled','yes',NULL,'[]')",
                       [(ticker(i), opened(i), opened(i + 1)) for i in rounds if i not in no_market])
    for reader in READERS:
        (root / reader).mkdir()
        with closing(sqlite3.connect(root / reader / "observations.sqlite3")) as db, db:
            db.execute("CREATE TABLE rounds(ticker,samples,gaps,pause,partial,delayed,reconnects)")
            for i in rounds:
                change = (changes or {}).get((i, reader), {})
                if change is not None:
                    db.execute("INSERT INTO rounds VALUES(:ticker,:samples,:gaps,:pause,:partial,:delayed,:reconnects)",
                               GOOD | change | {"ticker": ticker(i)})
    for i, delay in (first or {}).items():
        save_book(root, i, delay)
    return root


def save_book(root, i, delay):
    at = OPEN + i * PERIOD
    folder = root / "raw" / f"date={at.date()}" / f"market={ticker(i)}"
    folder.mkdir(parents=True)
    with gzip.open(folder / "orderbook_ws.jsonl.gz", "wt") as stream:
        stream.write(json.dumps({"received_at_utc": utc_iso(at + timedelta(seconds=delay))}) + "\n")


def both(i, pause):
    return {(i, reader): {"pause": pause} for reader in READERS}


def ready(at=NOW, **changes):
    """A valid report with one failed round."""
    item = dict(open=opened(3), shared=True, stats={r: GOOD | {"pause": 6} for r in READERS},
                reasons=["quiet pause ≥5s", "trials pause ≥5s"])
    return dict(state="ready", missing=[], awaiting=False, at=utc_iso(at), start=opened(0), end=opened(96), count=96,
                clean=95, failed=1, limit=5, rounds=[describe(item, timedelta(seconds=.5), READERS)]) | changes


# --- Building the summary ---

@posix
def test_reasons_are_measured_and_newest_first(tmp_path):
    changes = {**both(0, 5.0), **both(1, 4.999), **both(2, 12.3456), **both(3, 7), (4, "quiet"): {"pause": 6},
               (5, "quiet"): {"gaps": 2, "partial": 1}, (6, "trials"): None, (8, "quiet"): {"samples": 0},
               (9, "quiet"): {"pause": 6}, (9, "trials"): None}
    report = FeedQuality(make(tmp_path / "input", changes, {0: 5.0, 2: .4}, no_market={7})).report(NOW)
    assert (report["state"], report["count"], report["clean"], report["failed"]) == ("ready", 96, 87, 9)
    assert report["start"] == opened(0) and report["end"] == opened(96) and not report["awaiting"]
    assert [r["open"] for r in report["rounds"]] == [opened(i) for i in (9, 8, 7, 6, 5, 4, 3, 2, 0)]
    rounds = {r["open"]: r for r in report["rounds"]}
    assert rounds[opened(0)]["close"] == opened(1)

    def cause(i):
        return rounds[opened(i)]["cause"], rounds[opened(i)]["first_book"]

    def reader(i, which):
        return next(r for r in rounds[opened(i)]["readers"] if r["reader"] == which)

    assert cause(0) == ("late_first_book", 5.0)
    assert reader(0, "quiet")["issues"] == ["pause"] and reader(0, "quiet")["pause"] == 5.0
    assert cause(2) == ("other_pause", .4) and reader(2, "trials")["pause"] == 12.345
    # No saved book means no claim about the start.
    assert cause(3) == ("unknown", None)
    assert cause(4) == ("one_reader", None) and reader(4, "trials")["issues"] == []
    assert cause(5) == (None, None) and reader(5, "quiet")["issues"] == ["partial", "gap"]
    assert reader(5, "quiet")["gaps"] == 2
    assert reader(6, "trials")["issues"] == ["missing"] and reader(6, "trials")["pause"] is None
    assert rounds[opened(7)]["market"] is False and cause(7) == (None, None)
    assert reader(8, "quiet")["issues"] == ["no_samples"]
    # A missing reader does not show that its prices kept flowing.
    assert cause(9) == ("other_unmeasured", None)
    # No tickers, folders, results or raw books.
    text = json.dumps(report, allow_nan=False)
    assert "KXBTC" not in text and str(tmp_path) not in text and "settled" not in text and len(text) < 8000


@posix
@pytest.mark.parametrize("delay,cause,shown", [
    (4.9999, "other_pause", 4.999), (4.9995, "other_pause", 4.999), (5.0, "late_first_book", 5.0), (-.25, "other_pause", -.25),
])
def test_first_book_is_judged_by_its_exact_time(tmp_path, delay, cause, shown):
    [found] = FeedQuality(make(tmp_path / "input", both(0, 6), {0: delay})).report(NOW)["rounds"]
    assert (found["cause"], found["first_book"]) == (cause, shown)


@posix
@pytest.mark.parametrize("second,late_record,awaiting", [
    (0, False, True), (29, False, True), (31, False, False), (31, True, True), (179, True, True), (181, True, False),
])
def test_the_newest_round_waits_for_both_readers(tmp_path, second, late_record, awaiting):
    root = make(tmp_path / "input", {(95, "trials"): None} if late_record else {})
    report = FeedQuality(root).report(END + timedelta(seconds=second))
    assert report["awaiting"] == awaiting and report["count"] == 96
    assert (report["start"], report["end"]) == ((opened(-1), opened(95)) if awaiting else (opened(0), opened(96)))
    # While it is still being recorded, the round counts neither as clean nor as failed.
    assert [r["open"] for r in report["rounds"]] == ([opened(95)] if late_record and not awaiting else [])


@posix
def test_each_first_book_is_read_once(tmp_path, monkeypatch):
    root, read, delay = make(tmp_path / "input", {**both(0, 6), **both(1, 6)}, {0: 5.5}), [], feed_quality.first_book_delay

    def count(root, item):
        read.append(item["open"])
        return delay(root, item)

    monkeypatch.setattr(feed_quality, "first_book_delay", count)
    quality = FeedQuality(root)
    assert [r["cause"] for r in quality.report(NOW)["rounds"]] == ["unknown", "late_first_book"]
    save_book(root, 1, .1)  # The collector seals this round's book later.
    assert [r["cause"] for r in quality.report(NOW)["rounds"]] == ["other_pause", "late_first_book"]
    assert read.count(opened(0)) == 1


@posix
def test_damaged_records_are_reported_as_unknown_or_unavailable(tmp_path):
    root, path = make(tmp_path / "input", both(0, 6), {0: 6}), tmp_path / "rounds.json"
    next(root.rglob("*.gz")).write_bytes(b"not gzip")
    assert FeedQuality(root).report(NOW)["rounds"][0]["cause"] == "unknown"
    (root / "quiet/observations.sqlite3").write_bytes(b"not a database" * 100)
    assert Reporter(root, path).step() == RETRY_SECONDS and read_report(path) == ABSENT


@pytest.mark.parametrize("pause,shown,issue", [
    (4.9996, 4.999, []), (5, 5.0, ["pause"]), (5.0009, 5.0, ["pause"]), (-1, -1.0, ["invalid_pause"]),
    (float("inf"), None, ["invalid_pause"]),
])
def test_pause_is_never_rounded_across_the_limit(pause, shown, issue):
    failed = not 0 <= pause < 5
    item = dict(open=opened(0), shared=False, stats={"quiet": GOOD | {"pause": pause}},
                reasons=["trials missing"] + (["quiet pause ≥5s"] if failed else []))
    found = describe(item, None, READERS)
    quiet, trials = found["readers"]
    assert quiet["pause"] == shown and quiet["issues"] == issue
    assert trials["issues"] == ["missing"]
    assert found["cause"] == ("other_unmeasured" if issue == ["pause"] else None)


# --- Writing it beside the research worker ---

def reporter(path, report, missing=()):
    made = Reporter(path.parent / "input", path)
    made.quality = SimpleNamespace(report=report, missing=lambda: list(missing))
    return made


def fail(*args):
    raise sqlite3.OperationalError("PRIVATE-TEXT /input/state")


def test_waits_for_the_workers_folder_and_creates_nothing(tmp_path):
    assert Reporter(tmp_path / "input", tmp_path / "report" / "rounds.json").step() == 2
    assert list(tmp_path.iterdir()) == []


def test_new_install_names_only_what_is_missing(tmp_path, caplog):
    path = tmp_path / "rounds.json"
    assert Reporter(tmp_path / "input", path).step() == RETRY_SECONDS
    assert read_report(path) == {"state": "unavailable", "missing": ["calendar", "quiet", "trials"]}
    assert str(tmp_path) not in caplog.text and [p.name for p in tmp_path.iterdir()] == ["rounds.json"]


def test_a_failure_keeps_the_last_good_summary_until_it_ages(tmp_path, monkeypatch, caplog):
    path = tmp_path / "rounds.json"
    monkeypatch.setattr(feed_quality, "utc_now", lambda: NOW)
    made = reporter(path, ready)
    assert made.step() == REPORT_SECONDS
    good = path.read_bytes()
    made.quality.report = fail
    assert made.step() == RETRY_SECONDS and path.read_bytes() == good and "PRIVATE" not in caplog.text
    later = read_report(path, NOW + timedelta(seconds=181))
    assert later["stale"] and later["age"] == 181 and later["failed"] == 1
    made.quality.report = ready
    assert made.step() == REPORT_SECONDS


def test_retries_sooner_while_waiting_or_when_the_disk_refuses(tmp_path, monkeypatch):
    path = tmp_path / "rounds.json"
    assert reporter(path, lambda now: ready(now, awaiting=True)).step() == RETRY_SECONDS
    monkeypatch.setattr(feed_quality, "atomic", fail)
    assert reporter(path, ready).step() == RETRY_SECONDS


def test_the_research_worker_runs_whatever_the_summary_does(tmp_path, monkeypatch):
    home, root, ran, priority = tmp_path / "research", tmp_path / "input", [], []
    (home / "report").mkdir(parents=True)

    def run(*args):
        ran.append(args)
        end = time.monotonic() + 5
        while not (home / "report/rounds.json").exists() and time.monotonic() < end:
            time.sleep(.01)

    worker = SimpleNamespace(run=run)
    monkeypatch.setitem(sys.modules, "kalshi_btc_lab.discovery.worker", worker)
    monkeypatch.setattr(discovery, "worker", worker, raising=False)
    monkeypatch.setattr(feed_quality.os, "nice", priority.append, raising=False)
    feed_quality.main(home, root)  # There are no inputs, so the summary fails.
    assert ran == [(home, root)] and priority == [15]
    assert read_report(home / "report/rounds.json")["missing"] == ["calendar", "quiet", "trials"]


# --- Reading it in the dashboard ---

@pytest.mark.parametrize("second,stale", [(0, False), (180, False), (181, True), (-5, False), (-60, True)])
def test_age_decides_what_is_stale(tmp_path, second, stale):
    path = tmp_path / "rounds.json"
    path.write_text(json.dumps(ready()), encoding="utf-8")
    report = read_report(path, NOW + timedelta(seconds=second))
    assert report["state"] == "ready" and report["stale"] == stale and report["age"] == max(0, second)


def altered(**changes):
    """The one failed round of a valid report, with some fields replaced."""
    return {"rounds": [ready()["rounds"][0] | changes]}


QUIET, TRIALS = ready()["rounds"][0]["readers"]
DAMAGED = [
    None, b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 50_000, b" " * (MAX_REPORT_BYTES + 1), b"{}",
    # The totals must match each other and the failed rounds listed.
    *(json.dumps(ready() | bad).encode() for bad in (
        {"failed": 0}, {"failed": 0, "clean": 96}, {"clean": 96}, {"clean": 94}, {"count": 95, "clean": 94}, {"rounds": []},
        {"clean": 94, "failed": 2}, {"clean": 94, "failed": 2, "rounds": ready()["rounds"] * 2},
        # Each reader appears exactly once.
        altered(readers=[]), altered(readers=[QUIET]), altered(readers=[QUIET, QUIET]),
        altered(readers=[QUIET, TRIALS, TRIALS]), altered(readers=None),
        # A cause based on the first book needs its time, on the right side of the limit.
        altered(cause="late_first_book", first_book=None), altered(cause="late_first_book", first_book=4.999),
        altered(cause="other_pause", first_book=None), altered(cause="other_pause", first_book=5),
        altered(cause="unknown"), altered(cause=None),
    )),
    *(json.dumps(ready() | bad).encode() for bad in (
        {"at": "never"}, {"at": 5}, {"count": "96"}, {"count": 97}, {"failed": -1}, {"limit": 6}, {"rounds": None},
        {"rounds": [{}]}, {"rounds": ready()["rounds"] * 97}, {"rounds": [ready()["rounds"][0] | {"cause": "PRIVATE-TEXT"}]},
        {"rounds": [ready()["rounds"][0] | {"first_book": float("nan")}]},
        {"rounds": [ready()["rounds"][0] | {"readers": [{"reader": "PRIVATE-TEXT"}]}]},
    )),
]


@pytest.mark.parametrize("content", DAMAGED, ids=[str(i) for i in range(len(DAMAGED))])
def test_absent_or_damaged_files_are_unavailable(tmp_path, content):
    path = tmp_path / "rounds.json"
    if content is not None:
        path.write_bytes(content)
    assert read_report(path) == ABSENT


@pytest.mark.parametrize("reasons,stats,first,cause", [
    (["Missing or ambiguous market"], {r: GOOD for r in READERS}, None, None),
    (["quiet missing", "trials missing"], {}, None, None),
    (["quiet pause ≥5s", "trials pause ≥5s"], {r: GOOD | {"pause": 6} for r in READERS}, None, "unknown"),
    (["quiet pause ≥5s", "trials pause ≥5s"], {r: GOOD | {"pause": 6} for r in READERS}, 5, "late_first_book"),
    (["quiet pause ≥5s", "trials pause ≥5s"], {r: GOOD | {"pause": 6} for r in READERS}, -.25, "other_pause"),
])
def test_missing_evidence_and_market_failures_are_still_shown(tmp_path, reasons, stats, first, cause):
    item = dict(open=opened(3), shared=len(stats) == 2 and cause is not None, stats=stats, reasons=reasons)
    row = describe(item, None if first is None else timedelta(seconds=first), READERS)
    path = tmp_path / "rounds.json"
    path.write_text(json.dumps(ready() | {"rounds": [row]}), encoding="utf-8")
    shown = read_report(path, NOW)
    assert shown["state"] == "ready" and shown["rounds"] == [row] and row["cause"] == cause
    path.write_text(json.dumps(ready() | {"clean": 96, "failed": 0, "rounds": []}), encoding="utf-8")
    assert read_report(path, NOW)["state"] == "ready"


def test_only_known_fields_are_passed_on(tmp_path):
    path, report = tmp_path / "rounds.json", ready(error="PRIVATE-TEXT", results={"net": "PRIVATE-TEXT"})
    report["rounds"][0] |= {"ticker": "PRIVATE-TEXT"}
    report["rounds"][0]["readers"][0] |= {"path": "PRIVATE-TEXT"}
    path.write_text(json.dumps(report), encoding="utf-8")
    shown = read_report(path, NOW)
    assert "PRIVATE" not in json.dumps(shown)
    assert shown == ready() | {"age": 0, "stale": False}
    path.write_text(json.dumps({"state": "unavailable", "missing": ["PRIVATE-TEXT", "quiet"], "error": "PRIVATE-TEXT"}))
    assert read_report(path) == {"state": "unavailable", "missing": ["quiet"]}


def sign_in(app):
    client = app.test_client()
    assert client.get(ROUTE).status_code == 401
    csrf = _extract_csrf(client.get("/login").data)
    client.post("/login", data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": csrf})
    return client


def test_endpoint_needs_sign_in_and_is_read_only(tmp_path):
    config, store, app = _make_auth_app(tmp_path)
    try:
        client = sign_in(app)
        reply = client.get(ROUTE + "?root=/etc")
        assert reply.status_code == 200 and reply.headers["Cache-Control"] == "no-store" and reply.get_json() == ABSENT
        (config.data_dir / "discovery").mkdir()
        (config.data_dir / "discovery/rounds.json").write_text(json.dumps(ready(utc_now())), encoding="utf-8")
        shown = client.get(ROUTE).get_json()
        assert shown["state"] == "ready" and not shown["stale"] and shown["rounds"] == ready()["rounds"]
        [rule] = [r for r in app.url_map.iter_rules() if r.rule == ROUTE]
        assert rule.methods == {"GET", "HEAD", "OPTIONS"}
    finally:
        store.close()


@posix
def test_works_with_the_folders_each_container_sees(tmp_path, monkeypatch):
    """The research service sees every input. The dashboard sees only its report folder."""
    root, home = make(tmp_path / "input", {(3, "trials"): {"gaps": 1}}), tmp_path / "research"
    (home / "report").mkdir(parents=True)
    config, store, app = _make_auth_app(tmp_path)
    try:
        (config.data_dir / "discovery").symlink_to(home / "report", target_is_directory=True)
        monkeypatch.setattr(feed_quality, "utc_now", lambda: NOW)
        assert Reporter(root, home / "report/rounds.json").step() == REPORT_SECONDS
        shown = sign_in(app).get(ROUTE).get_json()
        assert (shown["state"], shown["stale"], shown["failed"]) == ("ready", False, 1)
        assert shown["rounds"][0]["open"] == opened(3)
        assert not list(config.data_dir.rglob("observations.sqlite3"))
    finally:
        store.close()


@pytest.mark.parametrize("name", ["compose.yaml", "deploy/proxmox-vm/compose.public.yaml"])
def test_research_service_runs_the_summary_without_new_access(name):
    text = (Path(__file__).parents[1] / name).read_text(encoding="utf-8")

    def service(which):
        return text.split(f"\n  {which}:\n", 1)[1].split("\n\n", 1)[0]

    research, dashboard = service("discovery"), service("collector")
    assert 'command: ["python", "-m", "kalshi_btc_lab.feed_quality"]' in research and "network_mode: none" in research
    for mount in ("/raw:/input/raw:ro", "/state:/input/state:ro", "/quiet:/input/quiet:ro",
                  "/quiet-comparisons:/input/trials:ro", "/discovery:/research"):
        assert mount in research
    assert "/discovery/report:/data/discovery:ro" in dashboard and "/quiet-comparisons:" not in dashboard
