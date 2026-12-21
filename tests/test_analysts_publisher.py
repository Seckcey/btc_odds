"""The fact sheet accepts what the real statistics worker publishes. Synthetic rounds only, no providers.

The hand-built summary in test_analysts.py is convenient but could drift from the publisher.
These tests write the summary with discovery's own worker, reader screen, queue and validation.
"""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3

import pytest

from kalshi_btc_lab.analysts import facts, findings, ideas
from kalshi_btc_lab.discovery import design, evidence, execution, queue, worker
from kalshi_btc_lab.lab_plan import PERIOD, boundary, read
from kalshi_btc_lab.time_utils import parse_utc, utc_iso
from test_analysts import good
from test_discovery import M, NOW, OPEN, PLAN, root  # noqa: F401

CLEAN = dict(samples=250, gaps=0, pause=1, partial=0, delayed=0, reconnects=0)
PAUSED = dict(pause=6)
# Changes for (first reader, second reader) by position in the latest 96 markets. None leaves no record.
# Position 0 is missing from the calendar altogether.
TROUBLE = {
    1: (PAUSED, PAUSED), 2: (PAUSED, PAUSED), 3: (PAUSED, PAUSED), 4: (dict(partial=1, gaps=2), {}), 5: ({}, None),
    6: (dict(samples=0), {}), 7: (dict(delayed=2), {}), 8: ({}, dict(delayed=1))}
QUALITY = {
    "quality.clean": (89, 96), "quality.shared": (3, 96), "quality.delayed": (2, 96), "quality.missing": (2, None),
    "quality.partial": (1, None), "quality.gap": (1, None), "quality.pause": (6, None),
    "quality.first_reader": (6, None), "quality.second_reader": (4, None)}


class Study:
    """The real worker and queue. Only the clock and the host load checks are replaced."""

    def __init__(self, home, root, db, patch):
        self.root, self.db, self.now, self.last = root, db, NOW, None
        patch(queue, "utc_now", lambda: self.now)
        patch(worker, "utc_now", lambda: self.now)
        patch(worker, "utc_iso", lambda at=None: utc_iso(at or self.now))
        self.task = worker.Worker(home, root, db)
        patch(self.task, "checkpoint", lambda *args: None)

    def readers(self):
        """Record the latest 96 closed markets the way the collector and both readers do."""
        start = boundary(self.now) - 96 * PERIOD
        markets, rows = [], dict(quiet=[], trials=[])
        for i in range(1, 96):
            opened = start + i * PERIOD
            ticker = f"KXBTC15M-{opened:%y%b%d%H%M}-00".upper()
            markets.append((ticker, utc_iso(opened), utc_iso(opened + PERIOD)))
            for group, change in zip(rows, TROUBLE.get(i, ({}, {})), strict=True):
                if change is not None:
                    rows[group].append(CLEAN | change | dict(ticker=ticker))
        with closing(sqlite3.connect(self.root / "state/kalshi_lab.sqlite3")) as db, db:
            db.execute("DELETE FROM markets WHERE ticker!=?", (M["ticker"],))
            db.executemany("INSERT INTO markets(ticker,open_time,close_time) VALUES(?,?,?)", markets)
        for group, found in rows.items():
            with closing(sqlite3.connect(self.root / group / "observations.sqlite3")) as db, db:
                db.execute("DELETE FROM rounds WHERE ticker!=?", (M["ticker"],))
                db.executemany("INSERT INTO rounds VALUES(:ticker,:samples,:gaps,:pause,:partial,:delayed,:reconnects)", found)

    def process(self, count, record=None):
        """Save rounds for the current stage. The first is a shared pause and only the last can be usable."""
        c = queue.cohort(self.db, self.now)
        stage, done, opened = queue.position(self.db, c)
        rows = []
        for i in range(count):
            at = utc_iso(opened + i * PERIOD)
            item = dict(open=at, market={}, stats={}, shared=False, first_delay=None, reasons=["Missing or ambiguous market"])
            if i == 0:
                item.update(shared=True, first_delay=6.5, reasons=["quiet pause ≥5s", "trials pause ≥5s"])
            elif record and i == count - 1:
                item.update(record, reasons=[])
            rows.append((c["id"], stage, done + i, at, queue.pack(item)))
        with self.db:
            self.db.executemany("INSERT INTO rounds VALUES(?,?,?,?,?)", rows)

    def sheet(self, phase):
        """Publish with the real worker, freeze the result and check every figure against it."""
        self.readers()
        self.task.boundary = None  # Compute now instead of at the next quarter hour.
        self.task.step()
        summary = read(self.task.path)
        research = summary["research"]
        assert research["phase"] == phase and not facts.awaiting_readers(summary)
        sheet = facts.freeze(summary, self.now, self.last)
        values = {f["id"]: (f["value"], f["of"]) for f in sheet["facts"]}
        assert QUALITY.items() <= values.items()
        assert values["study.usable"] == (research["usable"], research["processed"])
        assert values["study.late"] == (research["late"], research["diagnosed"])
        assert values["study.backlog"] == (research["backlog"], None)
        assert values["day.usable"] == (research["day"][1], research["day"][0])
        assert values.get("study.progress") == ((research["count"], research["target"]) if research["target"] else None)
        # A complete answer to this sheet passes, and nothing private is on it.
        findings.check(sheet, json.dumps(good(sheet)))
        assert findings.conclusion(sheet) and findings.fact_table(sheet)
        text = json.dumps(sheet)
        assert not any(private in text for private in ("KXBTC", "ambiguous", "slots", "equity", "rationale"))
        self.last = sheet
        return summary, sheet, values


@pytest.fixture
def study(tmp_path, root, monkeypatch):  # noqa: F811
    with closing(queue.connect(tmp_path)) as db:
        yield Study(tmp_path, root, db, monkeypatch.setattr)


def test_a_new_study_is_accepted_while_the_worker_replays(study):
    """The worker processes one real replay and then one exclusion."""
    _, sheet, values = study.sheet("discovery")
    assert values["study.usable"] == (1, 1) and sheet["verdict"] == "none_yet" and sheet["last_finished"] is None
    _, _, values = study.sheet("discovery")
    assert values["study.usable"] == (1, 2) and values["study.progress"] == (2, design.TRAIN)


def test_every_stage_through_a_finished_study_is_accepted(study, monkeypatch):
    monkeypatch.setattr(worker, "advance", lambda *args: False)  # This test advances the queue itself.
    record = execution.replay(study.root, M, design.scenarios(PLAN, OPEN, OPEN, {}), lambda: None)
    net = facts.dollars(str(evidence.gain(record["results"]["100"])))

    study.process(100)
    _, _, values = study.sheet("discovery")
    assert values["study.progress"] == (100, 144) and values["study.late"] == (1, 1)
    study.process(44)
    _, _, values = study.sheet("freeze")
    assert "study.progress" not in values
    assert queue.advance(study.db, study.root, study.now, lambda: None)
    study.process(48, record)
    summary, sheet, values = study.sheet("forward")
    assert values["history.clean"] == (1, 48) and "history.delta" in values
    assert sheet["verdict"] == "none_yet" and "forward.rounds" not in values
    assert set(facts.known_plans(summary, ideas.identify).values()) == {"The fixed benchmark", "The current challenger"}

    first = parse_utc(queue.cohort(study.db, study.now)["forward"])
    study.process(90, record)
    study.now = first + 92 * PERIOD
    summary, sheet, values = study.sheet("forward")
    arms = summary["research"]["forward_results"]["arms"]
    assert sheet["verdict"] == "collecting" and sheet["last_finished"] is None
    assert values["forward.rounds"] == (90, design.FORWARD) and values["forward.clean"] == (1, 90)
    # The last historical round closed 15 minutes inside the trailing day and is usable too.
    # The publisher counts every stage in the day's rounds but only new evidence in the day's net.
    # The historical result is the same nonzero amount, so counting it would double the net.
    assert values["forward.stress_observed"] == (1, 1) and values["day.usable"] == (2, 91)
    assert values["forward.net"][0] == values["day.net"][0] == net != "0.00"
    assert values["forward.buys"][0] == arms["100"]["trades"] and values["forward.benchmark_buys"][0] == arms["benchmark"]["trades"]
    assert values["forward.benchmark_net"][0] == facts.dollars(arms["benchmark"]["net"])

    study.process(design.FORWARD - 90)
    study.now = first + (design.FORWARD + 2) * PERIOD
    _, sheet, _ = study.sheet("complete")
    assert sheet["study"] == 1 and sheet["verdict"] == "insufficient" and sheet["last_finished"] is None

    # The finished study must not block the next one.
    assert queue.advance(study.db, study.root, study.now, lambda: None)
    summary, sheet, _ = study.sheet("discovery")
    assert sheet["study"] == 2 and sheet["verdict"] == "none_yet" and sheet["last_finished"] == "insufficient"
    assert "A finished study" in facts.known_plans(summary, ideas.identify).values()


def test_a_summary_ages_out_with_its_reader_checks(study):
    study.sheet("discovery")
    summary = read(study.task.path)
    with pytest.raises(facts.Unavailable) as error:
        facts.freeze(summary, study.now + timedelta(minutes=31))
    assert error.value.reason == "stale"
