"""The owner's key wizard and the one early first run. Synthetic keys and mock providers only."""
from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

import httpx
import pytest

from kalshi_btc_lab.analysts import engine as engine_module
from kalshi_btc_lab.analysts import facts, provision
from kalshi_btc_lab.analysts.catalog import MODELS
from kalshi_btc_lab.time_utils import utc_iso
from test_analysts import ASTRA, CARBON, FABLE, NEON, OPUS, SOL, START, Lab, Stuck, envelope, good, one_idea, summary

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "proxmox-vm" / "analyst_setup.py"
FILL = "synthetic0" * 4
OPENAI, ANTHROPIC, GOOGLE = "sk-" + "proj-" + FILL, "sk-" + "ant-api03-" + FILL, "AQ." + FILL
FILES = ("openai.key", "anthropic.key", "google.key")


def wait(lab, seconds=61, **changes):
    """Let time pass with a fresh summary, then run one worker pass."""
    lab.now += timedelta(seconds=seconds)
    lab.publish(**changes)
    lab.engine.step()


def tasks(lab):
    return Counter((model, work["task"]) for model, _, work in lab.calls)


# --- The first run ---

@pytest.fixture
def first(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, begin=False, weekly_ideas=True, first_on_connection=True)
    lab.now = START + timedelta(hours=3)
    yield lab
    lab.engine.close()


@pytest.mark.parametrize("hours", [-2, 0, 3])
def test_first_run_starts_once_and_the_schedule_resumes_tomorrow(first, hours):
    lab = first
    lab.now = START + timedelta(hours=hours)
    wait(lab, 0)
    assert lab.index()["days"] == [] and lab.index()["next"] is None and lab.index()["waiting"] == engine_module.FIRST_RUN
    for model in MODELS:  # The switches arrive one by one while the worker is running.
        lab.switch(model, True)
        wait(lab, 15)
    assert not lab.calls
    wait(lab)
    begun = utc_iso(lab.now)
    wait(lab, 2)
    assert len(lab.calls) == 12 and set(tasks(lab).values()) == {1} and {m for m, _ in tasks(lab)} == set(MODELS)
    assert lab.day()["planned"] == lab.day()["cutoff"] == begun
    assert lab.index()["next"] == utc_iso(START + timedelta(days=1)) and lab.index()["waiting"] is None
    # Neither a restart nor the usual time that day repeats it.
    lab.engine.close()
    lab.engine = lab.open()
    lab.now = max(lab.now, START)
    for _ in range(3):
        wait(lab)
    assert len(lab.calls) == 12 and [d["day"] for d in lab.index()["days"]] == ["2026-12-21"]
    assert {r[0] for r in lab.engine.db.execute("SELECT status FROM jobs")} == {"valid"}
    lab.morning(1)
    lab.engine.step()
    assert len(lab.calls) == 18 and lab.day(1)["planned"] == utc_iso(START + timedelta(days=1))


def test_first_run_waits_for_a_key_a_switch_and_a_current_summary(first):
    lab = first
    for name in FILES:
        (lab.setup / name).unlink()
    for model in (ASTRA, OPUS):
        lab.switch(model, True)
    for _ in range(3):
        wait(lab)
    lab.private("openai.key", OPENAI)
    lab.switch("all", False)
    for _ in range(3):
        wait(lab)
    assert not lab.calls and lab.index()["days"] == [] and lab.index()["state"] == "Paused"
    lab.switch("all", True)
    # The summary is stale across the whole normal window of the next morning.
    for minutes in (-10, 1, 31):
        lab.now = START + timedelta(days=1, minutes=minutes)
        lab.engine.step()
    assert not lab.calls and lab.index()["days"] == [] and lab.index()["waiting"] == facts.UNAVAILABLE["stale"]
    wait(lab)
    assert [c[0] for c in lab.calls] == [ASTRA]
    assert (lab.status(ASTRA, 1), lab.status(OPUS, 1)) == ("valid", "setup")
    # A key or switch that arrives later joins another morning, with no missed days to list.
    lab.private("anthropic.key", ANTHROPIC)
    lab.switch(SOL, True)
    for _ in range(3):
        wait(lab)
    assert len(lab.calls) == 1 and [d["day"] for d in lab.index()["days"]] == ["2026-12-22"]
    lab.morning(2)
    assert len(lab.calls) == 4


def pending(lab, seconds):
    """Let time pass with a fresh summary that still waits for the readers, then run one worker pass."""
    lab.now += timedelta(seconds=seconds)
    data = summary(lab.now)
    data["quality"]["awaiting_readers"] = True
    (lab.data / "discovery" / "brief.json").write_text(json.dumps(data))
    lab.engine.step()


def waits_for_readers(lab):
    return not lab.calls and lab.index()["days"] == [] and lab.index()["waiting"] == facts.UNAVAILABLE["readers"]


def test_first_run_gives_the_readers_their_grace(first):
    lab = first
    lab.switch(ASTRA, True)
    for seconds in (0, 61, 480):
        pending(lab, seconds)
    assert waits_for_readers(lab)
    pending(lab, 60)
    assert len(lab.calls) == 1


@pytest.mark.parametrize("before", ["missing", "stale"])
def test_the_grace_starts_with_the_first_usable_summary(first, before):
    lab = first
    if before == "missing":
        (lab.data / "discovery" / "brief.json").unlink()
    for model in MODELS:
        lab.switch(model, True)
    lab.engine.step()
    assert lab.index()["waiting"] == facts.UNAVAILABLE[before]
    pending(lab, 621)  # Longer than the whole grace, but this is the first summary anyone could use.
    assert waits_for_readers(lab)
    wait(lab, 16, clean=95)
    assert len(lab.calls) == 6 and {m for m, _ in tasks(lab)} == set(MODELS)
    for _, _, work in lab.calls:  # Everyone receives the corrected figures.
        assert [f["value"] for f in work["fact_sheet"]["facts"] if f["id"] == "quality.clean"] == [95]
    for _ in range(3):
        wait(lab, 2)
    assert len(lab.calls) == 12 and set(tasks(lab).values()) == {1}


def test_newer_unfinished_summaries_do_not_extend_the_grace(first):
    lab = first
    lab.switch(ASTRA, True)
    lab.engine.step()
    pending(lab, 621)
    for _ in range(39):
        pending(lab, 15)
        assert waits_for_readers(lab)
    pending(lab, 15)
    assert len(lab.calls) == 1
    for _ in range(3):
        pending(lab, 15)
    assert set(tasks(lab).values()) == {1} and len(lab.calls) == 2 and len(lab.index()["days"]) == 1


def test_a_complete_summary_ends_the_wait_once_the_switches_settle(first):
    lab = first
    lab.switch(ASTRA, True)
    for seconds in (0, 30):
        pending(lab, seconds)
    wait(lab, 15)
    assert not lab.calls and lab.index()["waiting"] == engine_module.FIRST_RUN
    pending(lab, 30)  # The minute is over, but the next round is not finished yet.
    assert waits_for_readers(lab)
    wait(lab, 15)
    assert len(lab.calls) == 1


@pytest.mark.parametrize("event", ["member", "pause", "stale", "settings", "switches"])
def test_the_grace_starts_over_after_an_interruption(first, event):
    lab = first
    lab.switch(ASTRA, True)
    for seconds in (0, 300):
        pending(lab, seconds)
    if event == "member":
        lab.switch(OPUS, True)
    elif event == "pause":
        lab.switch("all", False)
        pending(lab, 15)
        lab.switch("all", True)
    elif event == "stale":
        lab.now += timedelta(minutes=45)
        lab.engine.step()
    else:
        path = lab.setup / "settings.json" if event == "settings" else lab.folder / "control.db"
        saved = path.read_bytes()
        path.write_bytes(b"{" * 4096)
        pending(lab, 15)
        path.write_bytes(saved)
    pending(lab, 310)
    assert waits_for_readers(lab)
    pending(lab, 599)
    assert waits_for_readers(lab)
    pending(lab, 1)
    assert {m for m, _ in tasks(lab)} == ({ASTRA, OPUS} if event == "member" else {ASTRA})


def summary_from_half_past(lab, awaiting=False):
    data = summary(START + timedelta(minutes=25))  # Published at 15:30:00 UTC with the period that ends then.
    data["quality"]["awaiting_readers"] = awaiting
    assert data["period"] == data["computed_at"] == "2026-12-21T15:30:00.000000Z"
    (lab.data / "discovery" / "brief.json").write_text(json.dumps(data))


@pytest.mark.parametrize("armed,settled,awaiting", [
    ((58, 57), (59, 58), False),  # Two seconds before the sheet expires.
    ((54, 0), (55, 1), False),  # Enough for the daily requests, but not for the weekly ones behind a slow reply.
    ((46, 1), (56, 2), True),  # The readers' grace has just ended.
    ((50, 0), (55, 1), True)])  # The sheet runs short while the readers are still pending.
def test_first_run_never_spends_the_day_on_an_expiring_summary(first, armed, settled, awaiting):
    lab, hour = first, START - timedelta(minutes=5)
    summary_from_half_past(lab, awaiting)
    lab.now = hour + timedelta(minutes=armed[0], seconds=armed[1])
    for model in MODELS:
        lab.switch(model, True)
    lab.engine.step()
    lab.now = hour + timedelta(minutes=settled[0], seconds=settled[1])
    lab.engine.step()
    for table in ("batches", "jobs", "attempts"):
        assert lab.engine.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    index = lab.index()
    assert not lab.calls and index["days"] == [] and index["next"] is None
    assert index["waiting"] == engine_module.WAITING["expiring"]
    lab.now = hour + timedelta(minutes=60, seconds=14)
    wait(lab, 0)
    wait(lab, 2)
    assert len(lab.calls) == 12 and set(tasks(lab).values()) == {1} and {m for m, _ in tasks(lab)} == set(MODELS)
    assert [r[0] for r in lab.engine.db.execute("SELECT status FROM jobs")] == ["valid"] * 12
    assert lab.index()["waiting"] is None and lab.index()["next"] == utc_iso(START + timedelta(days=1))


def test_an_accepted_first_summary_outlasts_a_slow_daily_reply(first):
    lab = first
    lab.pool = lab.engine.pool = Stuck()
    summary_from_half_past(lab)
    lab.now = START + timedelta(minutes=48)
    for model in MODELS:
        lab.switch(model, True)
    lab.engine.step()
    lab.now = START + timedelta(minutes=49, seconds=50)  # 15:54:50, with little more than the required room.
    lab.engine.step()
    assert len(lab.pool.waiting) == 6
    for start, seconds in ((0, 240), (6, 2)):
        sent = [(future, call()) for future, call in lab.pool.waiting[start:]]
        lab.now += timedelta(seconds=seconds)
        for future, reply in sent:
            future.set_result(reply)
        lab.engine.step()
    assert len(lab.calls) == len(lab.pool.waiting) == 12
    assert [r[0] for r in lab.engine.db.execute("SELECT status FROM jobs")] == ["valid"] * 12


def test_pausing_the_first_run_sends_nothing_later(first):
    lab = first
    lab.pool = lab.engine.pool = Stuck()
    lab.switch(ASTRA, True)
    wait(lab, 0)
    wait(lab)
    (future, call), = lab.pool.waiting
    lab.switch("all", False)
    future.set_result(call())
    wait(lab, 2)
    lab.switch("all", True)
    for _ in range(3):
        wait(lab)
    assert not lab.calls and len(lab.pool.waiting) == 1 and lab.engine.committed("2026-12") == 0
    assert {r[0] for r in lab.engine.db.execute("SELECT status FROM jobs")} == {"cancelled"}


@pytest.mark.parametrize("event,status", [("restart", "failed"), ("late", "late")])
def test_an_interrupted_first_run_is_never_repeated(first, event, status):
    lab = first
    lab.settings["weekly_ideas"] = False
    lab.configure()
    lab.pool = lab.engine.pool = Stuck()
    lab.switch(ASTRA, True)
    wait(lab, 0)
    wait(lab)
    (future, call), = lab.pool.waiting
    if event == "restart":
        lab.engine.close()
        lab.engine = lab.open()
    else:
        reply = call()
        lab.now += engine_module.DEADLINE
        future.set_result(reply)
    for _ in range(3):
        wait(lab)
    assert lab.status(ASTRA) == status and len(lab.pool.waiting) == 1 and lab.engine.committed("2026-12") > 0


def test_a_ledger_with_any_run_keeps_its_schedule(tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr)
    assert provision.load(lab.setup).first is False
    lab.morning()  # Recorded with every analyst off.
    lab.settings["first_on_connection"] = True
    lab.configure()
    lab.switch(ASTRA, True)
    for _ in range(3):
        wait(lab)
    assert not lab.calls and lab.index()["next"] == utc_iso(START + timedelta(days=1))
    lab.settings["first_on_connection"] = 1
    lab.configure()
    assert provision.load(lab.setup).error
    lab.engine.close()


# --- Cache writes ---

def names(value):
    """Every field name at any depth of a request."""
    if isinstance(value, dict):
        return [*value, *(n for v in value.values() for n in names(v))]
    return [n for v in value for n in names(v)] if isinstance(value, list) else []


def test_no_request_asks_for_or_allows_a_cache_write(first):
    lab = first
    for model in MODELS:
        lab.switch(model, True)
    for seconds in (0, 61, 2):
        wait(lab, seconds)
    assert len(lab.calls) == 12
    top = {"openai": {"model", "instructions", "input", "max_output_tokens", "store", "prompt_cache_options", "text"},
           "anthropic": {"model", "system", "max_tokens", "messages", "output_config"},
           "google": {"systemInstruction", "contents", "cacheControl", "generationConfig"}}
    cache = {"openai": {"prompt_cache_options": {"mode": "explicit"}}, "anthropic": {}, "google": {"cacheControl": {"mode": "OFF"}}}
    for model, request, _ in lab.calls:
        body, provider = json.loads(request.content), MODELS[model].provider
        assert set(body) == top[provider] and {k: body[k] for k in cache[provider]} == cache[provider]
        # The switch at the top is the only cache field, so there is no breakpoint anywhere below it.
        assert [n for n in names(body) if "cache" in n.lower()] == list(cache[provider])
        assert provider != "openai" or (body["store"] is False and isinstance(body["input"], str))


@pytest.mark.parametrize("model,usage", [
    (ASTRA, dict(input_tokens_details=dict(cache_write_tokens=5))), (OPUS, dict(cache_creation_input_tokens=5))])
def test_an_unexpected_cache_write_still_holds_the_full_reserve(first, model, usage):
    lab = first

    def respond(model, task, sheet):
        data = json.loads(envelope(model, good(sheet) if task == "daily_briefing" else one_idea(sheet)).content)
        data["usage"].update(usage)
        return httpx.Response(200, json=data)
    lab.respond = respond
    lab.switch(model, True)
    for seconds in (0, 61, 2):
        wait(lab, seconds)
    account = lab.index()["models"][model]
    assert len(lab.calls) == account["unpriced"] == 2 and D(account["spent"]) == 0
    assert lab.engine.committed("2026-12") == D(account["reserved"]) > 0


# --- The wizard's decisions ---

@pytest.fixture
def tool(tmp_path):
    # The image carries the tests but not the operator script.
    if os.name != "posix" or not SCRIPT.exists():
        pytest.skip("The operator script runs on the server only")
    spec = importlib.util.spec_from_file_location("analyst_setup", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SETUP, module.OWNER = str(tmp_path / "setup"), os.getuid()
    return module


class Script:
    """Answers each prompt in order. A callable answer first does something else."""
    def __init__(self, answers):
        self.answers, self.text = list(answers), ""

    def say(self, text="", end="\n"):
        self.text += text + end

    def ask(self, prompt):
        self.say(prompt)
        answer = self.answers.pop(0)
        return answer() if callable(answer) else answer

    def hold(self):
        assert self.answers == []


def wizard(tool, *answers):
    terminal = Script(answers)
    with tool.open_folder() as folder:
        tool.run(terminal, folder)
    assert not any(key in terminal.text for key in (OPENAI, ANTHROPIC, GOOGLE, FILL))
    return terminal.text


def contents(tool):
    return {p.name: p.read_bytes() for p in Path(tool.SETUP).iterdir()}


def stop():
    raise KeyboardInterrupt


def test_first_setup_writes_private_files_and_the_exact_settings(tool):
    text = wizard(tool, OPENAI, ANTHROPIC, GOOGLE, "yes")
    folder = Path(tool.SETUP)
    assert folder.stat().st_mode & 0o777 == 0o700 and {p.name for p in folder.iterdir()} == {*FILES, "settings.json"}
    assert all(p.stat().st_mode & 0o777 == 0o600 and p.stat().st_nlink == 1 for p in folder.iterdir())
    assert [provision.secret(folder / name) for name in FILES] == [OPENAI, ANTHROPIC, GOOGLE]
    assert all(p.url in text and p.analysts in text for p in tool.PROVIDERS)
    assert text.count("Access is not checked here.") == 3 and "verified by the first actual reply" in text
    rules = provision.load(folder)
    assert (rules.error, rules.shadow, rules.weekly, rules.first, rules.hour, rules.minute, rules.max_output, rules.limit) == (
        None, False, True, True, 7, 5, 6000, D(15))
    rates = {ASTRA: ("8", "40", ".4"), SOL: ("2", "10", ".1"), OPUS: ("4", "20", ".2"),
             FABLE: ("8", "40", ".2"), NEON: ("3", "15", ".15"), CARBON: ("4", "20", ".2")}
    assert set(rates) == set(MODELS)
    for model, expected in rates.items():
        link = rules.connections[model]
        assert rules.problem(model) is None and (link.limit, link.reasoning, link.verified_on) == (D(15), "low", "2026-12-21")
        assert tuple(link.rates[k] for k in (*provision.RATES, "cached_input_usd_per_million")) == tuple(map(D, expected))


def test_later_visits_only_touch_the_new_key(tool):
    wizard(tool, OPENAI, "", "", "yes")  # One provider is enough to begin.
    settings = Path(tool.SETUP) / "settings.json"
    settings.write_text('{"edited": "by hand"}')
    before = contents(tool)
    assert "Nothing was changed" in wizard(tool, "", "", "") and contents(tool) == before
    rotated = OPENAI + "2"
    text = wizard(tool, rotated, ANTHROPIC, "", "", "maybe", "yes")
    assert "not changed" in text and contents(tool) == {
        **before, "openai.key": rotated.encode(), "anthropic.key": ANTHROPIC.encode()}


def test_a_later_visit_keeps_settings_from_before_an_upgrade(tool):
    wizard(tool, "", ANTHROPIC, "", "yes")
    settings = Path(tool.SETUP) / "settings.json"
    data = json.loads(settings.read_text())
    data["models"]["claude-opus-5-5"] = dict(data["models"].pop(OPUS), monthly_limit_usd="3.00")
    settings.write_text(json.dumps(data))
    before = settings.read_bytes()
    text = wizard(tool, OPENAI, "", "", "yes")
    assert "Anthropic runs Opus 5.6 and Fable 5.2." in text and "not changed" in text and settings.read_bytes() == before
    rules = provision.load(tool.SETUP)
    assert rules.error is None and rules.problem(OPUS) is None and rules.connections[OPUS].limit == 3


def test_no_key_means_no_settings(tool):
    wizard(tool, "", "", "")
    assert contents(tool) == {}


@pytest.mark.parametrize("answers", [(stop,), (OPENAI, stop), (OPENAI, ANTHROPIC, GOOGLE, stop)])
def test_cancelling_saves_nothing(tool, answers):
    with pytest.raises(KeyboardInterrupt):
        wizard(tool, *answers)
    assert contents(tool) == {}


@pytest.mark.parametrize("number,entry", [
    (0, ANTHROPIC), (0, GOOGLE), (1, OPENAI), (1, GOOGLE), (2, OPENAI), (2, ANTHROPIC), (0, OPENAI + " "), (0, " " + OPENAI),
    (0, OPENAI[:20] + "\t" + OPENAI[20:]), (0, "sk-short"), (0, "sk-admin-" + FILL), (1, "sk-ant-oat01-" + FILL),
    (1, "sk-ant-admin01-" + FILL), (2, "AIza"), (0, "sk-" + "x" * 600), (0, OPENAI + "\ufffd"), (0, "password"), (0, "'" + OPENAI)])
def test_wrong_entries_are_refused_without_repeating_them(tool, number, entry):
    text = wizard(tool, *[""] * number, entry, *[""] * (3 - number))
    assert "It was not kept" in text and entry.strip() not in text and contents(tool) == {}


@pytest.mark.parametrize("entry", ["AIza" + FILL[:35], "AQ." + FILL, "AQab_-" + FILL])
def test_both_kinds_of_google_key_are_accepted(tool, entry):
    wizard(tool, "", "", entry, "yes")
    assert provision.secret(Path(tool.SETUP) / "google.key") == entry


@pytest.mark.parametrize("name,answers", [("openai.key", ("", "")), ("settings.json", (ANTHROPIC, GOOGLE))])
def test_files_that_appear_meanwhile_are_never_replaced(tool, name, answers):
    def meddle():
        path = Path(tool.SETUP) / name
        path.write_text("made by hand")
        path.chmod(0o600)
        return "yes"
    with pytest.raises(tool.Stop, match="Nothing was saved"):
        wizard(tool, OPENAI, *answers, meddle)
    assert contents(tool) == {name: b"made by hand"}


def test_an_unsafe_folder_or_file_is_refused(tool, tmp_path):
    folder = Path(tool.SETUP)
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    with pytest.raises(tool.Stop, match="mode 700"):
        wizard(tool)
    folder.chmod(0o700)
    with tool.open_folder(), pytest.raises(tool.Stop, match="Another"):
        wizard(tool)
    key = folder / "openai.key"
    key.write_text(OPENAI)
    key.chmod(0o640)
    with pytest.raises(tool.Stop, match="mode 600"):
        wizard(tool)
    key.rename(tmp_path / "elsewhere")
    key.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(tool.Stop, match="regular"):
        wizard(tool)
    key.unlink()
    folder.rmdir()
    (tmp_path / "real").mkdir(mode=0o700)
    folder.symlink_to(tmp_path / "real")
    with pytest.raises(tool.Stop, match="safely"):
        wizard(tool)
    assert list((tmp_path / "real").iterdir()) == []


def test_a_failed_save_keeps_the_old_key_and_leaves_no_draft(tool, monkeypatch):
    wizard(tool, OPENAI, "", "", "yes")
    before = contents(tool)

    def full(*args, **kwargs):
        raise OSError(28, "full")
    with monkeypatch.context() as patch:
        patch.setattr(tool.os, "replace", full)
        with pytest.raises(tool.Stop, match="No new key was confirmed"):
            wizard(tool, OPENAI + "2", ANTHROPIC, "", "yes")
    assert contents(tool) == before


def test_only_a_confirmed_save_removes_only_its_own_drafts(tool, tmp_path, monkeypatch):
    wizard(tool, OPENAI, "", "", "yes")
    folder, outside = Path(tool.SETUP), tmp_path / "outside"

    def write(path, mode=0o600):
        path.write_text("synthetic")
        path.chmod(mode)
    write(outside)
    draft = folder / (".setup-" + "0a" * 8)
    write(draft)
    for name in ("notes", "left-by-a-power-loss", "0a" * 7, "0a" * 9, "0A" * 8, "0a" * 8 + ".bak", "0a" * 8 + "\n"):
        write(folder / (".setup-" + name))
    write(folder / (".setup-" + "1b" * 8), 0o640)
    (folder / (".setup-" + "2c" * 8)).symlink_to(outside)
    (folder / (".setup-" + "3d" * 8)).mkdir(mode=0o700)
    before = set(os.listdir(folder))

    # Leaving early or entering nothing changes no file at all.
    with pytest.raises(KeyboardInterrupt):
        wizard(tool, "", ANTHROPIC, stop)
    assert "Nothing was changed" in wizard(tool, "", "", "") and set(os.listdir(folder)) == before
    with tool.open_folder() as opened, monkeypatch.context() as patch:
        patch.setattr(tool, "OWNER", tool.OWNER + 1)  # Every file now belongs to somebody else.
        assert opened.clear_drafts() == 0 and draft.exists()

    assert "unfinished draft" in wizard(tool, "", ANTHROPIC, "", "yes")
    assert set(os.listdir(folder)) == before - {draft.name} | {"anthropic.key"}
    assert (folder / (".setup-" + "2c" * 8)).is_symlink() and outside.read_text() == "synthetic"


# --- The wizard in a real terminal ---

DRIVER = """
import fcntl, importlib.util, os, sys, termios
if os.isatty(0):
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
spec = importlib.util.spec_from_file_location("analyst_setup", sys.argv[1])
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
tool.SETUP, tool.HOST, tool.OWNER = sys.argv[2], os.uname().nodename.split(".")[0], os.getuid()
exec(sys.argv[3])
sys.argv[1:] = sys.argv[4:]
sys.exit(tool.main())
"""


class Console:
    """A private pseudo terminal around the real script."""
    def __init__(self, tool, change="", *arguments):
        import pty
        self.master, self.slave = pty.openpty()
        self.seen, self.mark = b"", 0
        self.process = subprocess.Popen([sys.executable, "-I", "-B", "-c", DRIVER, str(SCRIPT), tool.SETUP, change, *arguments],
                                        stdin=self.slave, stdout=self.slave, stderr=self.slave, start_new_session=True)

    def read(self, seconds):
        if not select.select([self.master], [], [], max(0, seconds))[0]:
            return False
        self.seen += os.read(self.master, 4096)
        return True

    def until(self, text):
        end = time.monotonic() + 20
        while (found := self.seen.find(text.encode(), self.mark)) < 0:
            assert self.read(end - time.monotonic()), f"The wizard never said {text!r}"
        self.mark = found + len(text)

    def type(self, text):
        os.write(self.master, text.encode())

    def echoes(self):
        import termios
        return bool(termios.tcgetattr(self.slave)[3] & termios.ECHO)

    def finish(self):
        code = self.process.wait(20)
        while self.read(0.2):
            pass
        return code

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        os.close(self.master)
        os.close(self.slave)


@pytest.fixture
def console(tool):
    opened = []

    def start(*args):
        opened.append(Console(tool, *args))
        return opened[-1]
    yield start
    for item in opened:
        item.close()


def test_keys_are_never_echoed(tool, console):
    screen = console()
    screen.until("OpenAI key, or Enter to skip > ")
    assert not screen.echoes()
    screen.type(OPENAI + "\n" + ANTHROPIC + "\n")  # The second pasted line must not answer the next prompt.
    screen.until("Anthropic key, or Enter to skip > ")
    time.sleep(0.2)
    screen.type("\n")
    screen.until("Google Gemini key, or Enter to skip > ")
    screen.type(GOOGLE + "\n")
    screen.until("to cancel > ")
    screen.type("\n")
    screen.until("to cancel > ")
    screen.type("yes\n")
    assert screen.finish() == 0 and screen.echoes()
    assert FILL.encode() not in screen.seen and b"Saved." in screen.seen
    assert set(contents(tool)) == {"openai.key", "google.key", "settings.json"}


@pytest.mark.parametrize("how", ["\x03", "\x04", signal.SIGTERM, signal.SIGQUIT])
def test_every_way_out_restores_the_terminal(tool, console, how):
    screen = console()
    screen.until("OpenAI key, or Enter to skip > ")
    screen.type(OPENAI + "\n")
    screen.until("Anthropic key, or Enter to skip > ")
    screen.type(how) if isinstance(how, str) else screen.process.send_signal(how)
    assert screen.finish() == 1 and screen.echoes() and contents(tool) == {}
    assert b"Cancelled. Nothing was saved." in screen.seen and FILL.encode() not in screen.seen and b"Traceback" not in screen.seen


@pytest.mark.parametrize("change", ["termios.tcsetattr = lambda *a: None", "os.tcgetpgrp = lambda fd: 0", "tool.HOST = 'elsewhere'",
                                    "tool.OWNER += 1"])
def test_no_prompt_without_hidden_entry_in_the_right_place(tool, console, change):
    screen = console(change)
    assert screen.finish() == 1
    assert b"key, or Enter" not in screen.seen and b"Traceback" not in screen.seen
    assert not Path(tool.SETUP).exists() or contents(tool) == {}


def test_keys_are_refused_from_a_pipe_or_the_command_line(tool, console):
    piped = subprocess.run([sys.executable, "-I", "-B", "-c", DRIVER, str(SCRIPT), tool.SETUP, ""], input=(OPENAI + "\n").encode(),
                           capture_output=True, timeout=20)
    screen = console("", OPENAI)
    assert piped.returncode == screen.finish() == 1 and not Path(tool.SETUP).exists()
    assert b"ssh -t" in piped.stderr and b"takes no options" in screen.seen
    assert FILL.encode() not in piped.stdout + piped.stderr + screen.seen


# --- Setup and worker together ---

def fresh_install(lab, tool):
    """The production state before setup. The worker may already run, without any settings."""
    for path in lab.setup.iterdir():
        path.unlink()
    lab.setup.chmod(0o700)
    lab.now = START + timedelta(hours=3)
    for model in MODELS:
        lab.switch(model, True)


def test_all_six_run_once_after_the_wizard(tool, tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, begin=False)
    fresh_install(lab, tool)

    def during(answer):
        def act():
            wait(lab)
            assert not lab.calls and lab.index()["setup"]
            return answer
        return act
    wizard(tool, *(during(answer) for answer in (OPENAI, ANTHROPIC, GOOGLE, "yes")))
    wait(lab)
    assert not lab.calls and not lab.index()["setup"]
    wait(lab)
    wait(lab, 2)
    assert len(lab.calls) == 12 and set(tasks(lab).values()) == {1} and {m for m, _ in tasks(lab)} == set(MODELS)
    assert {r[0] for r in lab.engine.db.execute("SELECT status FROM jobs")} == {"valid"}
    headers = {"openai": "authorization", "anthropic": "x-api-key", "google": "x-goog-api-key"}
    keys = {"openai": "Bearer " + OPENAI, "anthropic": ANTHROPIC, "google": GOOGLE}
    for model, request, _ in lab.calls:
        provider = MODELS[model].provider
        assert request.headers[headers[provider]] == keys[provider]
    # Rotating a key the same day starts nothing.
    wizard(tool, OPENAI + "2", "", "", "yes")
    for _ in range(3):
        wait(lab)
    assert len(lab.calls) == 12 and lab.index()["limit"] == "15.00"
    lab.engine.close()
    saved = b"".join(p.read_bytes() for p in lab.home.rglob("*") if p.is_file())
    assert FILL.encode() not in saved


def test_the_six_share_one_fifteen_dollar_month(tool, tmp_path, monkeypatch):
    lab = Lab(tmp_path, monkeypatch.setattr, begin=False)
    fresh_install(lab, tool)
    wizard(tool, OPENAI, ANTHROPIC, GOOGLE, "yes")
    lab.respond = lambda model, task, sheet: good(sheet) if lab.now < START + timedelta(days=1) else httpx.Response(500)
    for seconds in (0, 61, 2, 2):
        wait(lab, seconds)
    # Leave fifty cents of the shared month. Every ceiling per analyst still has far more room.
    with lab.engine.db:
        lab.engine.db.execute("UPDATE attempts SET cost='0'")
        lab.engine.db.execute("UPDATE attempts SET cost='2.90' WHERE id<=5")
    assert lab.engine.committed("2026-12") == D("14.50")
    lab.morning(1)
    for _ in range(8):
        lab.engine.step()
    entries = lab.day(1)["entries"]
    assert D("14.50") < lab.engine.committed("2026-12") <= 15
    assert Counter(e["status"] for e in entries).keys() == {"failed", "skipped"}
    assert {e["reason"] for e in entries if e["status"] == "skipped"} == {engine_module.SHARED_LIMIT}
    lab.engine.close()
