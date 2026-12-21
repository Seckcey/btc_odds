"""Regressions for evidence, frozen requests, recovery, blind scoring and cost. Synthetic providers only."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json
import os
from pathlib import Path
import re
import sqlite3

import httpx
import pytest

from kalshi_btc_lab.analysts import control as control_module
from kalshi_btc_lab.analysts import engine as engine_module
from kalshi_btc_lab.analysts import facts, findings, ideas, providers, provision, routes
from kalshi_btc_lab.analysts.catalog import CAUSES, ENGINE_VERDICTS, FIELDS, LIMITS, MODELS
from kalshi_btc_lab.analysts.control import ControlError
from kalshi_btc_lab.discovery import evidence, source
from kalshi_btc_lab.discovery.design import FAMILIES
from kalshi_btc_lab.time_utils import utc_iso
from test_analysts import (ASTRA, CARBON, FABLE, OPUS, ROUTE, SOL, START, Lab, Stuck, envelope, frozen, good, lab, one_idea,  # noqa: F401
                           owner, reference, summary)

URL = ROUTE + "/day/2026-12-21"


def sheet_from(change):
    data = summary(START)
    change(data)
    return facts.freeze(data, START)


def cause(sheet, name, *keys):
    return dict(cause=name, check=CAUSES[name].checks[0], confidence="low", evidence=[reference(sheet, k) for k in keys])


def problems(sheet, causes=(), limits=(), next_check=None):
    """Check an otherwise empty answer and return its problem codes."""
    answer = dict(abstain=False, verdict=sheet["verdict"], focus=reference(sheet, "quality.clean"), changes=[],
                  causes=list(causes), limits=[dict(limit=k, evidence=reference(sheet, e)) for k, e in limits],
                  next_check=next_check or findings.default_step(sheet))
    try:
        findings.check(sheet, json.dumps(answer))
    except findings.Invalid as exc:
        return exc.audit["problems"]
    return []


def finish(lab, number=0):
    """Let one held request run and return."""
    future, call = lab.pool.waiting[number]
    future.set_result(call())


def ideas_job(lab):
    return tuple(lab.engine.db.execute("SELECT status,reason FROM jobs WHERE batch LIKE 'ideas:%'").fetchone())


# --- Evidence ---

def test_claims_need_facts_that_show_the_problem():
    def one_side(s):
        arms = s["research"]["forward_results"]["arms"]
        arms["100"]["trades"], arms["benchmark"]["trades"] = 80, 40
    sheet = sheet_from(one_side)
    assert problems(sheet, limits=[("few_buys", "forward.benchmark_buys")]) == []
    assert problems(sheet, limits=[("few_buys", "forward.buys")]) == ["unsupported"]

    sheet = sheet_from(lambda s: s["research"].update(day=[84, 84]))  # Only older rounds were excluded.
    assert problems(sheet, [cause(sheet, "replay_exclusions", "study.usable")]) == []
    assert problems(sheet, [cause(sheet, "replay_exclusions", "day.usable")]) == ["unsupported"]
    assert problems(sheet, [cause(sheet, "replay_exclusions", "study.usable", "day.usable")]) == ["unsupported"]

    sheet = frozen()
    assert problems(sheet, [cause(sheet, "shared_feed_pause", "quality.shared")]) == []
    assert problems(sheet, [cause(sheet, "shared_feed_pause", "quality.pause")]) == ["unsupported"]
    assert problems(sheet, [cause(sheet, "one_reader", "quality.first_reader", "quality.second_reader")]) == []
    assert problems(sheet, [cause(sheet, "one_reader", "quality.first_reader")]) == ["unsupported"]


def test_template_follows_the_same_evidence_rules():
    changes = (lambda s: None, lambda s: s["research"].update(day=[84, 84], late=0, backlog=0),
               lambda s: s["research"]["forward_results"]["arms"]["benchmark"].update(trades=10),
               lambda s: s["research"].pop("forward_results"))
    for change in changes:
        sheet = sheet_from(change)
        answer, _ = findings.check(sheet, json.dumps(good(sheet)))
        assert answer == findings.template(sheet)


def test_next_step_fits_the_day():
    sheet = sheet_from(lambda s: s["research"].update(backlog=0))
    assert "check_backlog" in findings.next_steps(frozen()) and "check_backlog" not in findings.next_steps(sheet)
    assert problems(sheet, next_check="check_backlog") == ["next"]
    assert not any("waiting for review" in line for line in findings.conclusion(sheet))

    def ended(s):
        s["research"].update(phase="complete", count=0, target=None, backlog=0,
                             completed=[dict(id=1, verdict="Insufficient evidence")])
        s["research"]["forward_results"].update(verdict="Insufficient evidence")
    sheet = sheet_from(ended)
    assert problems(sheet, next_check="keep_collecting") == ["next"] and problems(sheet, next_check="read_result") == []
    assert sheet["last_finished"] is None  # The study that just ended is the one on screen.
    assert "previous study" not in " ".join(findings.conclusion(sheet))


def test_verdict_labels_are_the_engines_own_words():
    assert findings.conclusion(frozen())[0] == "Provisional · collecting new rounds"
    sheet = sheet_from(lambda s: s["research"].update(id=2, completed=[dict(id=1, verdict="Rejected · no demonstrated advantage")]))
    assert any("“Rejected · no demonstrated advantage”" in line for line in findings.conclusion(sheet))
    text = Path(evidence.__file__).read_text(encoding="utf8")
    published = set(re.findall(r'verdict"?\]?\s*=\s*"([^"]+)"', text)) - {"Historical check only"}
    assert published == set(ENGINE_VERDICTS)
    # The reader flags match wording from the real screen.
    screen = Path(source.__file__).read_text(encoding="utf8")
    for wording in (" missing", " partial", " gap", " pause ≥5s", " no samples", "Missing or ambiguous market"):
        assert f'"{wording}"' in screen


def test_wording_claims_no_more_than_the_flags_show():
    words = " ".join([f.label for f in FIELDS.values()] + [c.title + " " + c.text for c in (*CAUSES.values(), *LIMITS.values())])
    assert "sequence" not in words and "dropped" not in words
    assert "can make the evidence look stronger" in LIMITS["related_days"].text


def test_requests_match_the_documented_contents():
    sheet = frozen()
    assert set(sheet) == {"schema", "cutoff", "quality_through", "study", "protocol", "phase", "verdict", "last_finished",
                          "compared_with", "facts"}
    assert set(sheet["facts"][0]) == {"id", "window", "arm", "comparator", "unit", "value", "of", "previous"}
    assert set(json.loads(ideas.assignment(sheet))) == {"task", "fact_sheet"}
    assert all(f"\n- {family} | buy " in ideas.INSTRUCTIONS for family in FAMILIES)


@pytest.mark.parametrize("family,mechanism,fits", [
    ("settle", "avoid_exit_fees", True), ("settle", "mixed_entries", False), ("settle", "limit_losses", False),
    ("settle", "lower_entry", False), ("settle", "reuse_cash", False), ("settle", "later_entry", False),
    ("lower_settle", "lower_entry", True), ("timer_1", "avoid_exit_fees", False), ("timer_1", "reuse_cash", True)])
def test_mechanism_must_describe_the_recipe(family, mechanism, fits):
    answer = one_idea(None, family=family)
    answer["ideas"][0]["mechanism"] = mechanism
    if fits:
        assert ideas.check(None, json.dumps(answer))[0]["ideas"][0]["mechanism"] == mechanism
        return
    with pytest.raises(findings.Invalid) as error:
        ideas.check(None, json.dumps(answer))
    assert error.value.audit["problems"] == ["mechanism"]


# --- Usage, versions and credentials ---

@pytest.mark.parametrize("model,change,output", [
    (ASTRA, lambda d: d["usage"].pop("output_tokens"), None),
    (ASTRA, lambda d: d["usage"].update(output_tokens=None), None),
    (ASTRA, lambda d: d["usage"].update(input_tokens="3000"), None),
    (ASTRA, lambda d: d.pop("usage"), None),
    (OPUS, lambda d: d["usage"].pop("output_tokens"), None),
    (OPUS, lambda d: d["usage"].pop("input_tokens"), None),
    (OPUS, lambda d: d["usage"].update(cache_read_input_tokens=None), 500),
    (CARBON, lambda d: d["usageMetadata"].pop("thoughtsTokenCount"), None),
    (CARBON, lambda d: d["usageMetadata"].pop("candidatesTokenCount"), None),
    (CARBON, lambda d: d["usageMetadata"].update(totalTokenCount=3100), None),
    (CARBON, lambda d: (d["usageMetadata"].pop("thoughtsTokenCount"), d["usageMetadata"].update(totalTokenCount=3900)), 900)])
def test_incomplete_usage_is_unknown(model, change, output):
    data = json.loads(envelope(model, "{}").content)
    change(data)
    usage = providers.read_reply(model, json.dumps(data).encode()).usage
    assert usage is None if output is None else usage["output"] == output


def test_unknown_usage_keeps_the_full_reserve(lab):
    lab.switch(ASTRA, True)

    def respond(model, task, sheet):
        data = json.loads(envelope(model, good(sheet)).content)
        del data["usage"]["output_tokens"]
        return httpx.Response(200, json=data)
    lab.respond = respond
    lab.morning()
    account = lab.index()["models"][ASTRA]
    assert lab.status(ASTRA) == "valid" and D(account["spent"]) == 0 and account["unpriced"] == 1
    assert lab.engine.committed("2026-12") == D(account["reserved"]) > 0


def test_only_confirmed_refusals_are_free():
    def ask(model, status):
        return providers.send(model, "synthetic", b"{}", transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    for model, status, kind, free in ((ASTRA, 429, "retry", True), (OPUS, 529, "retry", True), (ASTRA, 529, "unknown", False),
                                      (ASTRA, 503, "unknown", False), (CARBON, 502, "unknown", False), (ASTRA, 401, "failed", True)):
        reply = ask(model, status)
        assert (reply.kind, reply.free) == (kind, free), (model, status)


def test_accepted_versions_cannot_name_another_model(lab):
    for version, allowed in ((SOL, False), (ASTRA + "-mini", False), ("other", False), (ASTRA + "-001", True), (ASTRA + "-preview", True)):
        lab.settings["models"][ASTRA]["accepted_versions"] = [version]
        lab.configure()
        assert (provision.load(lab.setup).problem(ASTRA) is None) == allowed, version
        reply = providers.read_reply(ASTRA, envelope(ASTRA, "{}", version).content, accepted=(version,))
        assert (reply.kind == "answer") == allowed and (reply.version == version) == allowed
    assert providers.read_reply(ASTRA, envelope(ASTRA, "{}", ASTRA + "-001").content).kind == "failed"
    assert providers.read_reply(ASTRA, envelope(ASTRA, "{}", ASTRA + "-2026-11-01").content).kind == "answer"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Named pipes need a POSIX system")
def test_a_pipe_cannot_block_the_worker(tmp_path):
    for name in ("settings.json", "openai.key"):
        os.mkfifo(tmp_path / name, 0o600)
    assert provision.secret(tmp_path / "openai.key") is None and provision.load(tmp_path).error


def test_reserve_covers_the_dearer_input_rate():
    rates = dict(input_usd_per_million=D(2), cached_input_usd_per_million=D(9), output_usd_per_million=D(10))
    link = provision.Connection(ASTRA, None, rates)
    assert link.reserve(1000, 100) >= link.cost(dict(input=0, cached=2000, cache_write=0, output=100)) == D("0.019")
    assert provision.Connection(ASTRA).reserve(1000, 100) is None


# --- Frozen requests ---

def withdraw(settings):
    settings["models"][ASTRA]["approved"] = False


@pytest.mark.parametrize("change,daily", [
    (lambda s: s.update(weekly_ideas=False), "valid"), (lambda s: s.update(shadow=True), "cancelled"),
    (lambda s: s.update(max_output_tokens=5000), "cancelled"), (withdraw, "cancelled")])
def test_settings_changed_mid_run_stop_waiting_work_and_keep_the_cost(tmp_path, monkeypatch, change, daily):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck(), weekly_ideas=True)
    lab.switch(ASTRA, True)
    lab.morning()
    assert ideas_job(lab)[0] == "queued"
    future, call = lab.pool.waiting[0]
    reply = call()  # The daily request leaves before the operator edits the settings.
    change(lab.settings)
    lab.configure()
    future.set_result(reply)
    for _ in range(3):
        lab.engine.step()
    assert len(lab.pool.waiting) == len(lab.calls) == 1
    assert lab.status(ASTRA) == daily and ideas_job(lab)[0] == "cancelled"
    assert (lab.day()["entries"][0]["brief"] is None) == (daily == "cancelled")
    assert lab.index()["models"][ASTRA]["spent"] == "0.011000" and lab.index()["queue"] == []
    lab.engine.close()


@pytest.mark.parametrize("part", ["setting", "prompt"])
def test_a_retry_never_sends_a_different_request(lab, monkeypatch, part):
    lab.switch(CARBON, True)
    lab.respond = lambda model, task, sheet: httpx.Response(429)
    lab.morning()
    assert lab.status(CARBON) == "retry"
    if part == "setting":
        lab.settings["models"][CARBON]["reasoning"] = "high"
        lab.configure()
    else:
        monkeypatch.setattr(findings, "INSTRUCTIONS", "A prompt from newer code")
    lab.now += timedelta(seconds=31)
    lab.engine.step()
    entry, = lab.day()["entries"]
    assert len(lab.calls) == 1 and entry["status"] == "cancelled" and "changed" in entry["reason"]


def test_a_retry_survives_a_restart_once(lab):
    lab.switch(CARBON, True)
    lab.respond = lambda model, task, sheet: httpx.Response(429) if len(lab.calls) == 1 else good(sheet)
    lab.morning()
    lab.engine.close()
    lab.engine = lab.open()
    lab.now += timedelta(seconds=31)
    for _ in range(3):
        lab.engine.step()
    assert len(lab.calls) == 2 and lab.status(CARBON) == "valid"


def test_a_distant_retry_is_not_scheduled(lab):
    lab.switch(CARBON, True)
    lab.respond = lambda model, task, sheet: httpx.Response(429, headers={"retry-after": "3000"})
    lab.morning()
    assert lab.status(CARBON) == "failed"
    lab.now += timedelta(minutes=55)
    lab.engine.step()
    assert len(lab.calls) == 1


def test_weekly_work_never_uses_a_sheet_that_aged_out(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck(), weekly_ideas=True)
    lab.switch(ASTRA, True)
    lab.now = START + timedelta(minutes=8)
    # The summary is acceptable at 7:13 but its reader checks end at 6:45.
    (lab.data / "discovery" / "brief.json").write_text(json.dumps(summary(START - timedelta(minutes=19))))
    lab.engine.step()
    finish(lab)
    lab.now += timedelta(minutes=3)
    for _ in range(2):
        lab.engine.step()
    assert lab.status(ASTRA) == "valid" and len(lab.pool.waiting) == 1
    assert ideas_job(lab) == ("skipped", engine_module.TOO_OLD)
    lab.engine.close()


@pytest.mark.parametrize("change", ["off", "unreadable", "settings"])
def test_the_last_check_runs_right_before_sending(tmp_path, monkeypatch, change):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    saved = lab.control.path.read_bytes()
    if change == "off":
        lab.switch(ASTRA, False)
    elif change == "unreadable":
        lab.control.path.write_bytes(b"not a database" * 100)
    else:
        lab.settings["shadow"] = True
        lab.configure()
    finish(lab)
    if change == "unreadable":
        lab.control.path.write_bytes(saved)
    lab.engine.step()
    assert not lab.calls and lab.status(ASTRA) == "cancelled" and lab.engine.committed("2026-12") == 0
    assert lab.engine.db.execute("SELECT outcome FROM attempts").fetchone()[0] == "withheld"
    lab.engine.close()


def edit_astra(**changes):
    return lambda lab: lab.settings["models"][ASTRA].update(changes)


NEW_KEY = "rotated-key-" + "y" * 20


@pytest.mark.parametrize("change,reason", [
    (lambda lab: (lab.setup / "openai.key").unlink(), engine_module.KEY_GONE),
    (lambda lab: (lab.setup / "openai.key").chmod(0o644), engine_module.KEY_GONE),
    (lambda lab: lab.private("openai.key", NEW_KEY), engine_module.KEY_CHANGED),
    (lambda lab: lab.settings.update(monthly_limit_usd="0.0001"), engine_module.TERMS_CHANGED),
    (edit_astra(monthly_limit_usd="0.0001"), engine_module.TERMS_CHANGED),
    (edit_astra(input_usd_per_million="9000"), engine_module.TERMS_CHANGED),
    (edit_astra(output_usd_per_million="9000"), engine_module.TERMS_CHANGED),
    (edit_astra(cached_input_usd_per_million="9000"), engine_module.TERMS_CHANGED),
    (edit_astra(accepted_versions=[ASTRA + "-001"]), engine_module.TERMS_CHANGED)])
def test_nothing_is_sent_after_the_reserved_terms_change(tmp_path, monkeypatch, change, reason):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    assert lab.status(ASTRA) == "sending" and lab.engine.committed("2026-12") > 0
    change(lab)
    lab.configure()
    finish(lab)
    for _ in range(2):
        lab.engine.step()
    entry, = lab.day()["entries"]
    assert not lab.calls and (entry["status"], entry["reason"]) == ("cancelled", reason)
    assert lab.engine.committed("2026-12") == 0  # The reserve is free again.
    assert [tuple(r) for r in lab.engine.db.execute("SELECT outcome,cost FROM attempts")] == [("withheld", "0")]
    lab.engine.close()


def test_a_rotated_key_is_used_from_the_next_request(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    lab.private("openai.key", NEW_KEY)
    finish(lab)
    lab.engine.step()
    lab.morning(1)
    finish(lab, 1)
    lab.engine.step()
    (_, request, _), = lab.calls
    assert lab.status(ASTRA, 1) == "valid" and request.headers["authorization"] == "Bearer " + NEW_KEY
    lab.engine.close()
    # Neither credential reaches the ledger or a report, not even after a change was noticed.
    saved = b"".join(p.read_bytes() for p in lab.home.rglob("*") if p.is_file())
    assert b"withheld" in saved and b"rotated-key" not in saved and b"synthetic-key" not in saved


def test_unrelated_or_equal_settings_do_not_stop_a_request(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    lab.settings["models"][SOL]["output_usd_per_million"] = "9000"
    lab.settings["models"][ASTRA]["monthly_limit_usd"] = "20.00"
    lab.configure()
    lab.private("anthropic.key", NEW_KEY)
    finish(lab)
    lab.engine.step()
    assert len(lab.calls) == 1 and lab.status(ASTRA) == "valid"
    lab.engine.close()


@pytest.mark.parametrize("change", [
    edit_astra(output_usd_per_million="9000"), edit_astra(monthly_limit_usd="0.0001"),
    lambda lab: lab.settings.update(monthly_limit_usd="0.0001"), lambda lab: lab.private("openai.key", NEW_KEY)])
def test_a_change_after_sending_keeps_the_answer_and_its_reserved_rates(tmp_path, monkeypatch, change):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    future, call = lab.pool.waiting[0]
    reply = call()
    change(lab)
    lab.configure()
    future.set_result(reply)
    lab.engine.step()
    assert lab.status(ASTRA) == "valid" and lab.index()["models"][ASTRA]["spent"] == "0.011000"
    lab.engine.close()


def test_a_paid_answer_waits_for_readable_switches(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    finish(lab)
    saved = lab.control.path.read_bytes()
    lab.control.path.write_bytes(b"not a database" * 100)
    lab.engine.step()
    assert lab.engine.db.execute("SELECT status FROM jobs").fetchone()[0] == "sending"
    assert lab.engine.committed("2026-12") == D("0.011")  # The charge is recorded at once.
    lab.control.path.write_bytes(saved)
    lab.engine.step()
    assert lab.status(ASTRA) == "valid"
    lab.engine.close()


def test_switch_cycle_before_a_delayed_freeze_cancels(lab):
    lab.switch(ASTRA, True)
    lab.now = START + timedelta(minutes=1)
    lab.engine.step()  # The summary is still stale, so the sheet waits.
    for minute, on in ((2, False), (3, True)):
        lab.now = START + timedelta(minutes=minute)
        lab.switch(ASTRA, on)
    lab.now = START + timedelta(minutes=4)
    lab.publish()
    lab.engine.step()
    assert lab.status(ASTRA) == "cancelled" and not lab.calls


# --- Replies the ledger could not save at first ---

def test_a_failed_save_holds_one_reply_and_nothing_else(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck(), weekly_ideas=True)
    for model in (ASTRA, OPUS):
        lab.switch(model, True)
    lab.morning()
    for number in range(2):
        finish(lab, number)
    save, broken = lab.engine._finish, [True]

    def unreliable(key, *args, **values):
        if broken and key == f"daily:2026-12-21|{ASTRA}":
            raise sqlite3.OperationalError("database is locked")
        save(key, *args, **values)
    monkeypatch.setattr(lab.engine, "_finish", unreliable)
    lab.engine.step()
    assert (lab.status(ASTRA), lab.status(OPUS), lab.day()["pending"]) == ("sending", "valid", 1)
    assert len(lab.pool.waiting) == 3  # The other analyst's weekly request went out meanwhile.

    broken.clear()
    lab.engine.step()
    assert (lab.status(ASTRA), lab.status(OPUS), lab.day()["pending"]) == ("valid", "valid", 0)
    # Two daily and two weekly requests, one attempt each, and one charge per daily reply.
    assert tuple(lab.engine.db.execute("SELECT count(*),count(DISTINCT job) FROM attempts").fetchone()) == (4, 4)
    charges = [D(r[0]) for r in lab.engine.db.execute("SELECT cost FROM attempts WHERE outcome='answer'")]
    assert charges == [D("0.011")] * 2 and len(lab.calls) == 2 and len(lab.engine.inflight) == 2
    lab.engine.close()


def test_a_locked_ledger_delays_charges_and_retries_without_repeating_them(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    for model in (OPUS, CARBON):
        lab.switch(model, True)
    refused = []

    def respond(model, task, sheet):
        if model == CARBON and not refused:
            refused.append(model)
            return httpx.Response(429)
        return good(sheet)
    lab.respond = respond
    lab.morning()
    for number in range(2):
        finish(lab, number)

    def attempts():
        return sorted(r[0] for r in lab.engine.db.execute("SELECT outcome FROM attempts"))
    lab.engine.db.execute("PRAGMA busy_timeout=0")  # Fail at once instead of after two seconds.
    with closing(sqlite3.connect(lab.home / "state" / "analysts.db", isolation_level=None)) as backup:
        backup.execute("BEGIN")
        backup.execute("SELECT count(*) FROM jobs").fetchone()
        lab.engine.step()
        assert attempts() == ["sending", "sending"] and lab.day()["pending"] == 2
    lab.engine.step()
    assert attempts() == ["answer", "retry"] and lab.engine.committed("2026-12") == D("0.011")
    assert (lab.status(OPUS), lab.status(CARBON)) == ("valid", "retry") and len(lab.pool.waiting) == 2

    lab.now += timedelta(seconds=31)
    lab.engine.step()
    finish(lab, 2)
    for _ in range(2):
        lab.engine.step()
    assert lab.status(CARBON) == "valid" and len(lab.calls) == len(lab.pool.waiting) == 3
    assert lab.engine.committed("2026-12") == D("0.022") and not lab.engine.inflight
    lab.engine.close()


def test_a_reply_that_can_never_be_checked_ends_at_its_deadline(tmp_path, monkeypatch, caplog):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    finish(lab)

    def broken(*args):
        raise RuntimeError("private detail")
    monkeypatch.setattr(findings, "check", broken)
    for _ in range(3):
        lab.engine.step()
    assert lab.status(ASTRA) == "sending" and lab.index()["models"][ASTRA]["spent"] == "0.011000"
    logged = [r.getMessage() for r in caplog.records if r.name == engine_module.LOG.name]
    assert logged == ["Analyst reply not saved yet (RuntimeError)"]
    lab.now += timedelta(minutes=40)
    lab.engine.step()
    assert lab.status(ASTRA) == "late" and lab.day()["pending"] == 0 and not lab.engine.inflight
    assert lab.index()["models"][ASTRA]["spent"] == "0.011000" and len(lab.calls) == 1
    lab.engine.close()


# --- Recovering the control log ---

def journal_of(path):
    return path.with_name(path.name + "-journal")


def cut_off_a_save(path):
    """Leave the files as they are when the dashboard is killed while it writes."""
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA cache_size=10")  # A tiny cache pushes unsaved pages into the file early.
        db.execute("BEGIN IMMEDIATE")
        for statement in control_module.SCHEMA:
            db.execute(statement)
        db.executemany("INSERT INTO reviews(at,recipe,decision,reason) VALUES('x',?,'x','x')", [("r" * 3000,)] * 200)
        torn, journal = path.read_bytes(), journal_of(path).read_bytes()
        db.execute("ROLLBACK")
    path.write_bytes(torn)
    journal_of(path).write_bytes(journal)


@pytest.mark.parametrize("saved", [False, True])
def test_opening_the_page_recovers_a_save_that_was_cut_off(lab, owner, saved):
    if saved:
        lab.switch(ASTRA, True)
    cut_off_a_save(lab.control.path)
    torn = lab.control.path.read_bytes()
    lab.now = START + timedelta(minutes=1)
    lab.publish()
    lab.engine.step()
    # The worker sends nothing and leaves both files alone.
    assert not lab.calls and "could not be read" in lab.index()["state"]
    assert lab.control.path.read_bytes() == torn and journal_of(lab.control.path).exists()

    reply = owner.get(ROUTE)
    assert reply.status_code == 200 and reply.json["revision"] == int(saved)
    assert [m["id"] for m in reply.json["models"] if m["on"]] == ([ASTRA] if saved else [])
    assert not journal_of(lab.control.path).exists() and lab.control.feedback() == ({}, {}, set())
    lab.engine.step()
    assert len(lab.calls) == int(saved)
    assert owner.send("/switch", dict(target=SOL, on=True, revision=int(saved))).status_code == 200


def test_a_stale_first_click_leaves_a_usable_log(lab, owner):
    assert owner.send("/switch", dict(target=ASTRA, on=True, revision=1)).status_code == 409
    assert lab.control.state().revision == 0
    reply = owner.get(ROUTE)
    assert reply.status_code == 200 and [m["on"] for m in reply.json["models"]] == [False] * 6
    assert owner.send("/switch", dict(target=ASTRA, on=True, revision=0)).status_code == 200
    assert lab.control.state().on(ASTRA)


def test_an_empty_log_reads_as_new_and_reads_never_fill_it(lab, owner):
    lab.control.path.touch()
    reply = owner.get(ROUTE)
    lab.morning()
    assert reply.status_code == 200 and reply.json["revision"] == 0 and lab.index()["state"] == "Ready"
    assert not lab.calls and lab.control.path.stat().st_size == 0
    assert owner.send("/switch", dict(target=ASTRA, on=True, revision=0)).status_code == 200
    assert lab.control.state().on(ASTRA)


def edit_log(*statements):
    def damage(path):
        with closing(sqlite3.connect(path)) as db, db:
            for statement in statements:
                db.execute(statement)
    return damage


# Written out here on purpose. A table or column that leaves the module's own list must fail these tests.
LOST_TABLES = {f"no {table}": edit_log(f"DROP TABLE {table}") for table in ("changes", "reviews", "ratings", "reveals")}
LOST_COLUMNS = {f"no {table}.{column}": edit_log(f"ALTER TABLE {table} RENAME COLUMN {column} TO lost") for table, columns in dict(
    changes="revision at target value", reviews="id at recipe decision reason", ratings="label at day score",
    reveals="day at").items() for column in columns.split()}
DAMAGE = LOST_TABLES | LOST_COLUMNS | {
    "garbage": lambda path: path.write_bytes(b"not a database" * 100),
    "zeroed": lambda path: path.write_bytes(bytes(4096)),
    "malformed schema": edit_log("PRAGMA writable_schema=ON",
                                 "UPDATE sqlite_master SET sql='CREATE TABLE ratings(' WHERE type='table' AND name='ratings'")}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE)
def test_a_damaged_log_is_never_taken_for_a_new_one(lab, owner, damage):
    lab.switch(ASTRA, True)
    damage(lab.control.path)
    before = lab.control.path.read_bytes()
    assert owner.get(ROUTE).status_code == 503
    for target, on, revision in ((ASTRA, True, 0), (ASTRA, False, 0), (SOL, True, 1), ("all", False, 1)):
        assert owner.send("/switch", dict(target=target, on=on, revision=revision)).status_code == 503
    # No operation may depend on which table was lost.
    control = lab.control
    for use in (control.state, control.feedback, lambda: control.switch(SOL, True, 1), lambda: control.reveal("2026-12-21"),
                lambda: control.review("x", "park", "needs_evidence", 0), lambda: control.rate("2026-12-21", "x", 3)):
        with pytest.raises(ControlError):
            use()
    for day in range(2):
        lab.now = START + timedelta(days=day, minutes=1)
        lab.publish()
        lab.engine.step()
        assert not lab.calls and "could not be read" in lab.index()["state"]
    assert lab.engine.db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
    assert control.path.read_bytes() == before and not journal_of(control.path).exists()


@pytest.mark.parametrize("damage", LOST_TABLES.values(), ids=LOST_TABLES)
def test_a_table_lost_after_dispatch_still_stops_the_request(tmp_path, monkeypatch, damage):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    saved = lab.control.path.read_bytes()
    damage(lab.control.path)
    finish(lab)  # The final check runs here, on the pool's side.
    lab.control.path.write_bytes(saved)
    lab.engine.step()
    entry, = lab.day()["entries"]
    assert not lab.calls and (entry["status"], entry["reason"]) == ("cancelled", engine_module.UNREADABLE)
    assert lab.engine.committed("2026-12") == 0
    lab.engine.close()


def test_damage_deep_in_the_feedback_is_found_before_any_request(lab, owner):
    """The tables all look fine here. Only reading the whole history shows the damage."""
    lab.switch(ASTRA, True)
    with closing(sqlite3.connect(lab.control.path)) as db, db:
        db.executemany("INSERT INTO reviews(at,recipe,decision,reason) VALUES('x','x','x',?)", [("r" * 3000,)] * 50)
        size = db.execute("PRAGMA page_size").fetchone()[0]
    # Each review fills a page, so the last page of the file holds the last review.
    lab.control.path.write_bytes(lab.control.path.read_bytes()[:-size] + bytes(size))
    assert lab.control.state().on(ASTRA) and owner.get(ROUTE).status_code == 503
    lab.now = START + timedelta(minutes=1)
    lab.publish()
    lab.engine.step()
    assert not lab.calls and "could not be read" in lab.index()["state"]


# --- Unreadable settings ---

def test_unreadable_settings_never_run_on_the_placeholder_schedule(lab):
    lab.switch(ASTRA, True)
    lab.private("settings.json", "{")
    for minutes in (1, 25):  # The placeholder hour is 7:05. The operator wants 10:05.
        lab.now = START + timedelta(minutes=minutes)
        lab.publish()
        lab.engine.step()
        index = lab.index()
        assert index["days"] == [] and index["setup"]
        assert index["next"] is index["shadow"] is index["weekly"] is None
    lab.settings["hour_pacific"] = 10
    lab.configure()
    lab.now = START + timedelta(minutes=27)
    lab.publish()
    lab.engine.step()
    assert not lab.calls and lab.index()["days"] == []
    assert lab.index()["next"] == utc_iso(START + timedelta(hours=3)) and lab.index()["shadow"] is False
    lab.now = START + timedelta(hours=3, minutes=1)
    lab.publish()
    lab.engine.step()
    assert len(lab.calls) == 1 and lab.status(ASTRA) == "valid"
    assert lab.day()["planned"] == utc_iso(START + timedelta(hours=3)) and not lab.day()["shadow"]


def test_mornings_missed_without_settings_are_skipped_once_they_return(lab):
    lab.switch(ASTRA, True)
    lab.private("settings.json", "{")
    for day in range(2):
        lab.now = START + timedelta(days=day, minutes=1)
        lab.publish()
        lab.engine.step()
    assert lab.index()["days"] == []
    lab.configure()
    lab.now = START + timedelta(days=1, hours=2)
    lab.publish()
    lab.engine.step()
    for day in range(2):
        assert lab.status(ASTRA, day) == "skipped" and "could not read" in lab.day(day)["reason"]
        assert not lab.day(day)["shadow"]
    assert not lab.calls
    lab.morning(2)
    assert lab.status(ASTRA, 2) == "valid" and len(lab.calls) == 1


def test_first_settings_after_the_planned_time_start_tomorrow(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, begin=False)
    lab.switch(ASTRA, True)
    (lab.setup / "settings.json").unlink()
    for minutes in (-60, 1):
        lab.now = START + timedelta(minutes=minutes)
        lab.publish()
        lab.engine.step()
        assert lab.engine.db.execute("SELECT count(*) FROM meta").fetchone()[0] == 0
    lab.configure()
    lab.now = START + timedelta(minutes=10)
    lab.publish()
    lab.engine.step()
    assert not lab.calls and lab.index()["days"] == []
    lab.morning(1)
    assert len(lab.calls) == 1 and lab.status(ASTRA, 1) == "valid" and len(lab.index()["days"]) == 1
    lab.engine.close()


# --- Limits and estimates ---

def test_dispatch_order_rotates_every_day(lab):
    for model in MODELS:
        lab.switch(model, True)
    first = []
    for day in range(6):
        before = len(lab.calls)
        lab.morning(day)
        first.append(lab.calls[before][0])
    assert set(first) == set(MODELS)


def test_combined_limit_skips_only_what_cannot_fit(lab):
    for model in MODELS:
        lab.switch(model, True)
    lab.respond = lambda *args: httpx.Response(500)
    lab.morning()
    reserves = [D(r[0]) for r in lab.engine.db.execute("SELECT reserve FROM attempts")]
    assert len(reserves) == 6 and lab.engine.committed("2026-12") == sum(reserves)
    lab.settings["monthly_limit_usd"] = f"{sum(reserves) + max(reserves) * D('3.5'):.6f}"
    lab.configure()
    lab.morning(1)
    lab.engine.step()
    entries = lab.day(1)["entries"]
    assert len(lab.calls) == 9 and sorted(e["status"] for e in entries) == ["failed"] * 3 + ["skipped"] * 3
    assert all("combined monthly limit" in e["reason"] for e in entries if e["status"] == "skipped")


def test_combined_limit_waits_for_replies_in_flight(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    reserve = D(lab.engine.db.execute("SELECT reserve FROM attempts").fetchone()[0])
    finish(lab)
    lab.engine.step()
    lab.settings["monthly_limit_usd"] = f"{lab.engine.committed('2026-12') + reserve * D('1.5'):.6f}"
    lab.configure()
    lab.switch(FABLE, True)
    lab.morning(1)
    assert sorted(e["status"] for e in lab.day(1)["entries"]) == ["queued", "sending"]
    finish(lab, 1)
    lab.engine.step()
    finish(lab, 2)
    lab.engine.step()
    assert [e["status"] for e in lab.day(1)["entries"]] == ["valid", "valid"]
    lab.engine.close()


def test_estimate_uses_the_approved_illustration(lab):
    account = lab.index()["models"][ASTRA]
    assert (account["estimate"], account["basis"]) == ("0.79", "illustrative use")  # 37.5 calls of 6000 in and 900 out.
    lab.settings["weekly_ideas"] = True
    lab.configure()
    lab.engine.step()
    assert lab.index()["models"][ASTRA]["estimate"] == "1.03"  # Plus 5 calls of 12000 in and 2500 out.


def test_refused_calls_do_not_lower_the_estimate(lab):
    lab.switch(ASTRA, True)
    lab.respond = lambda *args: httpx.Response(401)
    for day in range(5):
        lab.morning(day)
    account = lab.index()["models"][ASTRA]
    assert len(lab.calls) == 5 and (account["estimate"], account["basis"]) == ("0.79", "illustrative use")


def test_estimate_follows_real_answers_and_todays_rates(lab):
    lab.switch(ASTRA, True)
    for day in range(5):
        lab.morning(day)
    account = lab.index()["models"][ASTRA]
    assert (account["estimate"], account["basis"]) == ("0.41", "recent answers")
    lab.settings["models"][ASTRA]["input_usd_per_million"] = "4"
    lab.configure()
    lab.engine.step()
    assert lab.index()["models"][ASTRA]["estimate"] == "0.64"
    # Each attempt keeps the settings and rates it was priced with.
    saved = json.loads(lab.engine.db.execute("SELECT settings FROM attempts").fetchone()[0])
    assert saved == dict(reasoning=None, max_output=6000, verified_on="2026-12-20",
                         rates=dict(input_usd_per_million="2", output_usd_per_million="10"))
    assert lab.index()["models"][ASTRA]["verified_on"] == "2026-12-20"


# --- Blind scoring ---

def test_an_early_answer_never_shows_its_author(lab, owner):
    lab.pool = lab.engine.pool = Stuck()
    for model in (ASTRA, OPUS):
        lab.switch(model, True)
    lab.morning()
    finish(lab)
    lab.engine.step()
    early = owner.get(URL)
    assert early.json["pending"] == 1 and not early.json["named"]
    assert all(m.encode() not in early.data for m in MODELS) and not any(e["brief"] for e in early.json["entries"])
    label = next(e["label"] for e in lab.day()["entries"] if e["label"])
    assert owner.send("/rate", dict(day="2026-12-21", label=label, score=4)).status_code == 409
    assert owner.send("/reveal", dict(day="2026-12-21")).status_code == 409

    finish(lab, 1)
    lab.engine.step()
    hidden = owner.get(URL)
    labels = [e["label"] for e in hidden.json["entries"]]
    assert not hidden.json["named"] and len(labels) == 2 and all(m.encode() not in hidden.data for m in MODELS)

    def quality(model):
        return lab.index()["scores"]["models"][model]["quality"]
    assert owner.send("/rate", dict(day="2026-12-21", label=labels[0], score=4)).status_code == 200
    lab.engine.step()
    # One score must not point at its author through the comparison table.
    assert [quality(m)["ratings"] for m in (ASTRA, OPUS)] == [quality(m)["answered"] for m in (ASTRA, OPUS)] == [0, 0]
    assert lab.index()["scores"]["held"] == 1 and lab.index()["scores"]["models"][ASTRA]["reliability"]["valid"] == 1
    assert owner.send("/rate", dict(day="2026-12-21", label=labels[1], score=2)).status_code == 200
    lab.engine.step()
    assert [quality(m)["ratings"] for m in (ASTRA, OPUS)] == [quality(m)["answered"] for m in (ASTRA, OPUS)] == [1, 1]
    assert owner.get(URL).json["named"] and lab.index()["scores"]["held"] == 0


def test_unscored_accuracy_joins_after_a_week_without_partial_scores(lab):
    for model in (ASTRA, OPUS):
        lab.switch(model, True)
    lab.morning()
    label = next(e["label"] for e in lab.day()["entries"] if e["model"] == ASTRA)
    lab.control.rate("2026-12-21", label, 5)
    lab.morning(8)
    result = lab.index()["scores"]
    assert result["models"][ASTRA]["quality"]["answered"] == 1 and result["held"] == 1
    assert result["models"][ASTRA]["quality"]["ratings"] == 0


def test_drafts_give_no_hint_of_their_author(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, weekly_ideas=True)
    for model in (ASTRA, OPUS, FABLE):
        lab.switch(model, True)
    lab.morning()
    for _ in range(3):
        lab.engine.step()
    index = lab.index()
    item, = index["queue"]
    order = [r[0] for r in lab.engine.db.execute("SELECT model FROM proposals ORDER BY label")]
    assert [p["model"] for p in item["proposers"]] == order and len(order) == 3
    assert index["ideas_waiting"] == 1 and all(row["submitted"] == 0 for row in index["ideas"].values())
    hidden, = routes.blind_queue(index["queue"], {})
    assert all(p["model"] is p["version"] is p["created"] is None for p in hidden["proposers"])
    lab.control.review(item["recipe"], "park", "needs_evidence", 0)
    lab.engine.step()
    assert lab.index()["ideas_waiting"] == 0 and lab.index()["ideas"][FABLE]["submitted"] == 1
    lab.engine.close()


def test_group_comparison_waits_for_the_current_switches(lab, owner):
    for model in (ASTRA, OPUS):
        lab.switch(model, True)
    lab.morning()
    now = owner.get(ROUTE).json
    assert now["scores_current"] and set(now["scores"]["everyone"]["models"]) == {ASTRA, OPUS}
    assert owner.send("/switch", dict(target=OPUS, on=False, revision=now["revision"])).status_code == 200
    changed = owner.get(ROUTE).json
    assert not changed["scores_current"] and changed["scores"]["everyone"] is None and changed["scores"]["pairs"]
    lab.engine.step()
    assert owner.get(ROUTE).json["scores_current"]


# --- Saved reports ---

def test_every_listed_morning_has_a_file(lab, owner):
    lab.switch(ASTRA, True)
    lab.morning()
    lab.now = START + timedelta(days=3, minutes=1)
    lab.publish()
    lab.engine.step()
    days = [d["day"] for d in lab.index()["days"]]
    assert len(days) == 4
    assert all(owner.get(f"{ROUTE}/day/{day}").status_code == 200 for day in days)


def test_open_calls_are_closed_in_older_reports(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, pool=Stuck())
    lab.switch(ASTRA, True)
    lab.morning()
    finish(lab)
    lab.now = START + timedelta(days=4, minutes=1)
    lab.publish()
    lab.engine.step()
    assert lab.status(ASTRA) == "late" and lab.day()["pending"] == 0
    lab.engine.close()


def test_saved_wording_survives_new_code(lab, monkeypatch):
    lab.switch(ASTRA, True)
    before = lab.morning()

    def rewritten(*args):
        raise AssertionError("Saved evidence must not be explained again")
    for name in ("explain", "conclusion", "fact_table"):
        monkeypatch.setattr(findings, name, rewritten)
    (lab.home / "report" / "day-2026-12-21.json").unlink()
    lab.engine.close()
    lab.engine = lab.open()
    lab.engine.step()
    assert lab.day() == before and before["entries"][0]["brief"]


def test_report_copies_stay_bounded(lab, monkeypatch):
    monkeypatch.setattr(engine_module, "HISTORY_DAYS", 2)
    for day in range(4):
        lab.morning(day)
    listed = {f"day-{d['day']}.json" for d in lab.index()["days"]}
    assert len(listed) == 2 and {p.name for p in (lab.home / "report").glob("day-*.json")} == listed
    assert lab.engine.db.execute("SELECT count(*) FROM batches").fetchone()[0] == 4
