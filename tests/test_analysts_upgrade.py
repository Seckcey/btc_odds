"""Replacing one analyst's model keeps its choice and budget but none of its predecessor's results. Synthetic only.

The history here is made by the real worker running on the catalog as it was before the upgrade.
"""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json

import httpx
import pytest

from kalshi_btc_lab.analysts import engine as engine_module
from kalshi_btc_lab.analysts import providers, provision
from kalshi_btc_lab.analysts.catalog import MODELS, NAMES, RETIRED
from kalshi_btc_lab.analysts.control import Conflict
from test_analysts import (ASTRA, FABLE, OPUS, ROUTE, Inline, Lab, Stuck, envelope, good, lab, sign_in,  # noqa: F401
                           signed_app)

OLD = "claude-opus-5-5"
DAY = "2026-12-21"
MONTH = "2026-12"


@pytest.fixture
def old(tmp_path, monkeypatch):
    """A worker on the previous catalog. `old.upgrade()` restarts it on today's."""
    today = dict(MODELS)

    def use(models):
        # Every module shares this one dictionary.
        MODELS.clear()
        MODELS.update(models)

    def upgrade():
        lab.engine.close()
        use(today)
        lab.engine = lab.open()
    use({m.id: m for new in today.values() for m in (new.before or (new,))})
    try:
        lab = Lab(tmp_path, monkeypatch.setattr)
        lab.upgrade = upgrade
        assert list(lab.settings["models"])[2] == OLD and len(MODELS) == 6
        yield lab
        lab.engine.close()
    finally:
        use(today)


def ledger(lab):
    return {t: [tuple(r) for r in lab.engine.db.execute(f"SELECT * FROM {t} ORDER BY rowid")]
            for t in ("batches", "jobs", "attempts", "proposals")}


def log(lab):
    return lab.control.path.read_bytes() if lab.control.path.exists() else None


def later(lab, seconds=61, times=3):
    for _ in range(times):
        lab.now += timedelta(seconds=seconds)
        lab.publish()
        lab.engine.step()


# --- The catalog and exact IDs ---

def test_the_catalog_lists_exactly_six_current_models():
    assert list(MODELS) == ["gpt-6.3-astra", "gpt-6.2-sol", "claude-opus-5-6", "gemini-4-neon", "gemini-4-carbon", "claude-fable-5-2"]
    assert MODELS[OPUS].name == NAMES[OPUS] == "Opus 5.6" and MODELS[OPUS].provider == "anthropic"
    assert set(RETIRED) == {OLD} and NAMES[OLD] == "Opus 5.5" and not set(RETIRED) & set(MODELS)


def test_a_fresh_install_uses_only_the_new_id(lab):  # noqa: F811
    assert not lab.control.state().on(OPUS)
    lab.switch(OPUS, True)
    entry, = lab.morning()["entries"]
    (_, request, _), = lab.calls
    assert json.loads(request.content)["model"] == OPUS and str(request.url) == providers.ENDPOINTS["anthropic"]
    assert (entry["model"], entry["name"], entry["version"], entry["status"]) == (OPUS, "Opus 5.6", OPUS, "valid")
    assert lab.index()["models"][OPUS]["earlier"] == []
    assert OLD.encode() not in log(lab) + json.dumps(lab.index()).encode()


@pytest.mark.parametrize("version,accepted,valid", [
    (OPUS, (), True), (OPUS + "-20261201", (), True), (OPUS + "-preview", (), False), (OPUS + "-preview", (OPUS + "-preview",), True),
    (OLD, (OLD,), False), (OLD + "-20261101", (OLD + "-20261101",), False), ("claude-opus-5", ("claude-opus-5",), False),
    ("claude-opus-5-60", ("claude-opus-5-60",), False), (OPUS + "-fast", (OPUS + "-fast",), False), (FABLE, (FABLE,), False)])
def test_only_the_new_model_may_answer(version, accepted, valid):
    reply = providers.read_reply(OPUS, envelope(OPUS, "{}", version).content, accepted=accepted)
    assert (reply.kind, reply.version) == (("answer", version) if valid else ("failed", None))


# --- Saved choices ---

@pytest.mark.parametrize("changes,on,running", [
    ([], False, True), ([(OLD, True)], True, True), ([(OLD, True), (OLD, False)], False, True),
    ([(OLD, True), ("all", False)], True, False)])
def test_a_saved_choice_carries_over_without_touching_the_log(old, changes, on, running):
    for target, value in changes:
        old.switch(target, value)
    before = log(old)
    old.upgrade()
    state = old.control.state()
    assert (state.on(OPUS), state.on("all"), state.revision) == (on, running, len(changes))
    assert not state.on(OLD) and state.ticket(OLD) is None
    old.morning()
    assert [c[0] for c in old.calls] == ([OPUS] if on and running else []) and log(old) == before


def test_later_choices_follow_the_same_rules(old):
    old.switch(OLD, True)
    old.upgrade()
    control = old.control
    ticket = control.state().ticket(OPUS)
    control.switch(OPUS, True, 0)  # Already on, so nothing is written.
    for value in (True, False):
        with pytest.raises(ValueError):
            control.switch(OLD, value, 1)
    assert ticket and control.state().revision == 1
    control.switch(OPUS, False, 0)  # Off always wins, even from an old page.
    assert not control.state().on(OPUS) and control.state().ticket(OPUS) is None
    with pytest.raises(Conflict):
        control.switch(OPUS, True, 1)
    control.switch(OPUS, True, 2)
    assert control.state().ticket(OPUS) not in (None, ticket)
    assert [c[2:] for c in control.state().changes] == [(OLD, 1), (OPUS, 0), (OPUS, 1)]


def test_the_page_offers_only_current_analysts(old):
    for model in (ASTRA, OLD):
        old.switch(model, True)
    old.morning()
    old.control.reveal(DAY)
    old.engine.step()
    old.upgrade()  # The restarted worker has not reported yet, so the page still reads the old report.
    store, app = signed_app(old)
    with closing(store):
        owner = sign_in(app)

        def opus():
            page = owner.get(ROUTE).json
            assert [m["id"] for m in page["models"]] == list(MODELS)
            return next(m for m in page["models"] if m["id"] == OPUS)
        row = opus()
        assert row["on"] and (row["name"], row["status"], row["spent"], row["last"]) == ("Opus 5.6", "Unverified", None, None)
        report = owner.get(f"{ROUTE}/day/{DAY}").json
        assert report["named"] and ("Opus 5.5", OLD) in {(e["name"], e["version"]) for e in report["entries"]}
        before = log(old)
        assert owner.send("/switch", dict(target=OLD, on=True, revision=2)).status_code == 400
        assert log(old) == before
        old.engine.step()
        row = opus()
        assert (row["status"], row["spent"], row["last"], row["earlier"]) == ("Unverified", "0.011000", None, ["Opus 5.5"])
        assert owner.get(f"{ROUTE}/day/{DAY}").json == report


def test_off_from_a_page_opened_before_the_upgrade_still_saves(old):
    for model in (ASTRA, OLD):
        old.switch(model, True)
    old.upgrade()
    old.respond = lambda *args: httpx.Response(429)
    old.morning()
    assert (old.status(ASTRA), old.status(OPUS)) == ("retry", "retry")
    before = old.control.state()
    assert before.ticket(OPUS) and before.ticket(OLD) is None
    store, app = signed_app(old)
    with closing(store):
        owner = sign_in(app)
        assert owner.send("/switch", dict(target=OLD, on=False, revision=0)).json == {"saved": True}
        state, saved = old.control.state(), log(old)
        assert [c[2:] for c in state.changes] == [(ASTRA, 1), (OLD, 1), (OPUS, 0)]
        assert not state.on(OPUS) and state.ticket(OPUS) is None and state.ticket(OLD) is None
        assert state.on("all") and state.ticket(ASTRA) == before.ticket(ASTRA)
        assert [m["id"] for m in owner.get(ROUTE).json["models"] if m["on"]] == [ASTRA]
        # A second Off changes nothing, whatever revision the old page still holds.
        for revision in (0, 2, 3):
            assert owner.send("/switch", dict(target=OLD, on=False, revision=revision)).status_code == 200
        # The old name can never turn anything on, not even with the latest revision.
        for revision in (0, 2, 3):
            assert owner.send("/switch", dict(target=OLD, on=True, revision=revision)).status_code == 400
        assert log(old) == saved
    old.respond = lambda model, task, sheet: good(sheet)
    later(old, times=1)
    entry = next(e for e in old.day()["entries"] if e["model"] == OPUS)
    assert (entry["status"], entry["reason"], old.status(ASTRA)) == ("cancelled", engine_module.OFF, "valid")
    assert sorted(c[0] for c in old.calls) == sorted([ASTRA, OPUS, ASTRA])


def test_the_old_name_gets_no_other_way_in(lab):  # noqa: F811
    lab.switch(OPUS, True)
    before, off = log(lab), dict(target=OLD, on=False, revision=1)
    store, app = signed_app(lab)
    with closing(store):
        owner = sign_in(app)
        assert app.test_client().post(ROUTE + "/switch", json=off).status_code == 401
        assert owner.post(ROUTE + "/switch", json=off).status_code == 403
        assert owner.post(ROUTE + "/switch", json=off, headers={"X-Practice-CSRF": "bad"}).status_code == 403
        for target in (OLD + "-20261101", OLD + "-preview", OLD.upper(), " " + OLD, "claude-opus-5-4", "claude-opus-5", "opus",
                       "Opus 5.5", "", None, [OLD]):
            assert owner.send("/switch", dict(off, target=target)).status_code == 400
        for bad in (dict(off, on=0), dict(off, on=None), dict(off, revision="1"), dict(off, revision=True), dict(off, more=1),
                    dict(target=OLD, on=False), [OLD]):
            assert owner.send("/switch", bad).status_code == 400
        assert log(lab) == before and lab.control.state().on(OPUS)


def test_a_report_from_before_the_upgrade_is_not_a_current_comparison(old):
    for model in (ASTRA, OLD):
        old.switch(model, True)
    old.morning()
    old.control.reveal(DAY)
    old.engine.step()
    store, app = signed_app(old)
    with closing(store):
        owner = sign_in(app)
        page = owner.get(ROUTE).json
        assert page["scores_current"] and page["scores"]["everyone"]["paired"] == 1
        assert set(page["scores"]["everyone"]["models"]) == {ASTRA, OLD}
        report, saved = old.day(), old.index()
        old.upgrade()  # Nothing is switched and nothing has reported yet, so the revision still matches.
        page = owner.get(ROUTE).json
        assert old.index() == saved and page["online"] and page["revision"] == saved["revision"] == 2
        assert not page["scores_current"] and page["scores"]["everyone"] is None
        assert OPUS not in page["scores"]["models"] and page["scores"]["models"][ASTRA] == saved["scores"]["models"][ASTRA]
        assert page["days"] == saved["days"]
        old.engine.step()
        page = owner.get(ROUTE).json
        everyone = page["scores"]["everyone"]
        assert page["scores_current"] and page["revision"] == 2
        assert set(everyone["models"]) == {ASTRA, OPUS} and everyone["paired"] == 0
        assert set(page["scores"]["models"]) == set(MODELS) and page["scores"]["models"][OPUS]["quality"]["answered"] == 0
        assert old.day() == report


# --- Settings from before the upgrade ---

def test_an_old_settings_file_keeps_its_overrides_but_not_its_versions(lab):  # noqa: F811
    models = lab.settings["models"]
    models[OLD] = dict(models.pop(OPUS), monthly_limit_usd="3", reasoning="high", accepted_versions=[OLD + "-preview"])
    lab.configure()
    before = (lab.setup / "settings.json").read_bytes()
    rules = provision.load(lab.setup)
    link = rules.connections[OPUS]
    assert rules.error is None and set(rules.connections) == set(MODELS) and not any(rules.problem(m) for m in MODELS)
    assert (link.model, link.limit, link.reasoning, link.versions, link.verified_on) == (OPUS, D(3), "high", (), "2026-12-20")
    for model in MODELS:
        lab.switch(model, True)
    lab.respond = lambda model, task, sheet: envelope(model, good(sheet), OLD + "-preview" if model == OPUS else None)
    lab.morning()
    assert sorted(c[0] for c in lab.calls) == sorted(MODELS)
    assert {m: lab.status(m) for m in MODELS} == {m: "failed" if m == OPUS else "valid" for m in MODELS}
    assert (lab.setup / "settings.json").read_bytes() == before


def both(models):
    models[OLD] = dict(models[OPUS])


def leaked_version(models):
    models[OPUS]["accepted_versions"] = [OLD + "-preview"]


def old_block(**changes):
    def change(models):
        models[OLD] = dict(models.pop(OPUS), **changes)
    return change


@pytest.mark.parametrize("change,reason", [
    (both, "Keep only " + OPUS), (leaked_version, "mistake"), (old_block(approved=False), "not approved"),
    (old_block(accepted_versions=[OPUS]), "mistake"), (old_block(accepted_versions=[OPUS + "-preview"]), "mistake")])
def test_doubtful_opus_settings_stop_only_opus(lab, change, reason):  # noqa: F811
    change(lab.settings["models"])
    lab.configure()
    rules = provision.load(lab.setup)
    assert rules.error is None and reason in rules.problem(OPUS) and not any(rules.problem(m) for m in MODELS if m != OPUS)
    for model in (ASTRA, OPUS):
        lab.switch(model, True)
    lab.morning()
    assert [c[0] for c in lab.calls] == [ASTRA] and lab.status(OPUS) == "setup"


def test_an_id_that_never_existed_here_still_closes_the_file(lab):  # noqa: F811
    lab.settings["models"]["claude-opus-5-4"] = dict(lab.settings["models"][OPUS])
    lab.configure()
    assert provision.load(lab.setup).error


# --- History ---

def test_history_stays_with_the_model_that_answered(old):
    lab = old  # noqa: F811
    lab.settings["weekly_ideas"] = True
    lab.configure()
    for model in (ASTRA, OLD):
        lab.switch(model, True)
    lab.morning()
    for _ in range(3):
        lab.engine.step()
    for entry in lab.day()["entries"]:
        lab.control.rate(DAY, entry["label"], 4)
    item, = lab.index()["queue"]
    lab.control.review(item["recipe"], "park", "needs_evidence", 0)
    lab.engine.step()
    assert lab.index()["scores"]["models"][OLD]["quality"]["ratings"] == lab.index()["ideas"][OLD]["submitted"] == 1
    report, saved, choices = lab.day(), ledger(lab), log(lab)
    assert len(saved["attempts"]) == 4 and len(saved["proposals"]) == 2

    lab.settings["first_on_connection"] = True  # Not even this may start another run for the new model.
    lab.configure()
    lab.upgrade()
    later(lab)
    assert len(lab.calls) == 4 and (lab.day(), ledger(lab), log(lab)) == (report, saved, choices)
    index = lab.index()
    assert set(index["models"]) == set(index["scores"]["models"]) == set(index["ideas"]) == set(MODELS)
    assert ("Opus 5.5", OLD) in {(e["name"], e["version"]) for e in report["entries"]}
    assert {(p["model"], p["name"]) for p in index["queue"][0]["proposers"]} == {(ASTRA, "Astra 6.3"), (OLD, "Opus 5.5")}
    account, score = index["models"][OPUS], index["scores"]["models"][OPUS]
    assert (account["status"], account["last"], account["basis"]) == ("Unverified", None, "illustrative use")
    assert (account["spent"], account["earlier"]) == ("0.022000", ["Opus 5.5"])
    assert (score["histories"], score["since"], score["version"], score["cost"]["known"]) == (0, None, None, "0")
    assert score["reliability"]["scheduled"] == score["quality"]["answered"] == score["quality"]["ratings"] == 0
    assert index["ideas"][OPUS]["submitted"] == 0
    assert (index["ideas"][ASTRA]["submitted"], index["ideas"][ASTRA]["only_here"]) == (1, 0)
    assert next(p for p in index["scores"]["pairs"] if set(p["models"]) == {ASTRA, OPUS})["paired"] == 0

    lab.morning(1)
    assert {c[0] for c in lab.calls[4:]} == {ASTRA, OPUS} and len(lab.calls) == 6
    assert {(e["model"], e["name"]) for e in lab.day(1)["entries"]} == {(ASTRA, "Astra 6.3"), (OPUS, "Opus 5.6")}
    score = lab.index()["scores"]["models"][OPUS]
    assert (score["histories"], score["since"], score["reliability"]["scheduled"]) == (1, "2026-12-22", 1)
    assert lab.day() == report


# --- Work that was open at the upgrade ---

def test_unfinished_and_queued_work_ends_without_another_request(old):
    lab = old  # noqa: F811
    lab.settings["weekly_ideas"] = True
    lab.configure()
    lab.pool = lab.engine.pool = Stuck()
    lab.switch(OLD, True)
    lab.morning()

    def jobs():
        return {r["batch"]: (r["model"], r["status"], r["reason"]) for r in lab.engine.db.execute("SELECT * FROM jobs")}
    assert [j[1] for j in jobs().values()] == ["sending", "queued"]
    reserve, choices = lab.engine.committed(MONTH), log(lab)
    lab.control.path.write_bytes(b"not a database" * 100)  # Closing old work needs no readable switch.
    lab.upgrade()
    ended = jobs()
    assert ended["daily:" + DAY][:2] == (OLD, "failed")
    assert ended["ideas:" + DAY] == (OLD, "cancelled", engine_module.REPLACED)
    lab.control.path.write_bytes(choices)
    later(lab)
    entry, = lab.day()["entries"]
    assert (entry["name"], entry["status"], lab.day()["pending"]) == ("Opus 5.5", "failed", 0)
    assert jobs() == ended and not lab.calls and len(lab.pool.waiting) == 1
    assert lab.engine.committed(MONTH) == lab.engine.committed(MONTH, OPUS) == reserve > 0
    assert lab.index()["models"][OPUS]["status"] == "Unverified" and lab.index()["state"] == "Ready"
    lab.pool = lab.engine.pool = Inline()
    lab.morning(1)
    assert [c[0] for c in lab.calls] == [OPUS] and lab.status(OPUS, 1) == "valid"


def test_a_waiting_retry_is_never_sent_by_either_model(old):
    lab = old  # noqa: F811
    lab.switch(OLD, True)
    lab.respond = lambda *args: httpx.Response(429)
    lab.morning()
    assert lab.status(OLD) == "retry"
    lab.upgrade()
    lab.respond = lambda model, task, sheet: good(sheet)
    later(lab)
    entry, = lab.day()["entries"]
    assert (entry["model"], entry["status"], entry["reason"]) == (OLD, "cancelled", engine_module.REPLACED)
    assert [c[0] for c in lab.calls] == [OLD] and lab.engine.committed(MONTH) == 0
    assert lab.index()["models"][OPUS]["earlier"] == []  # The refused call was free.
    lab.morning(1)
    assert [c[0] for c in lab.calls] == [OLD, OPUS] and lab.status(OPUS, 1) == "valid"


def test_only_a_known_replacement_ends_waiting_work_at_a_restart(old):
    lab, unknown = old, "claude-opus-9-9"  # noqa: F811
    lab.settings["weekly_ideas"] = True
    lab.configure()
    for model in (ASTRA, FABLE, OLD):
        lab.switch(model, True)
    lab.respond = lambda *args: httpx.Response(429)
    lab.morning()
    with lab.engine.db:
        lab.engine.db.execute("UPDATE jobs SET model=? WHERE model=?", (unknown, FABLE))

    def jobs():
        return {(r["model"], r["batch"].split(":")[0]): (r["status"], r["reason"], r["finished"])
                for r in lab.engine.db.execute("SELECT * FROM jobs")}
    waiting = jobs()
    assert {k: v[0] for k, v in waiting.items()} == {
        (m, task): status for m in (ASTRA, OLD, unknown) for task, status in (("daily", "retry"), ("ideas", "queued"))}
    lab.engine.close()
    lab.engine = lab.open()  # While the earlier model is still the current one, a restart ends nothing.
    assert jobs() == waiting
    lab.upgrade()
    after = jobs()
    assert {after[OLD, task][:2] for task in ("daily", "ideas")} == {("cancelled", engine_module.REPLACED)}
    assert {k: v for k, v in after.items() if k[0] != OLD} == {k: v for k, v in waiting.items() if k[0] != OLD}


# --- Budget ---

def test_the_month_keeps_one_opus_allowance_until_it_ends(old):
    lab = old  # noqa: F811
    lab.switch(OLD, True)
    lab.morning()
    lab.respond = lambda *args: httpx.Response(500)
    lab.morning(1)
    held = D(lab.engine.db.execute("SELECT reserve FROM attempts WHERE cost IS NULL").fetchone()[0])
    total = D("0.011") + held
    assert lab.engine.committed(MONTH) == lab.engine.committed(MONTH, OLD) == total
    # Enough for half of another request, and only because the earlier model already used the rest.
    lab.settings["models"][OLD]["monthly_limit_usd"] = f"{total + held / 2:.6f}"
    lab.configure()
    lab.upgrade()
    lab.respond = lambda model, task, sheet: good(sheet)
    lab.morning(2)
    entry, = lab.day(2)["entries"]
    assert (entry["model"], entry["status"], entry["reason"]) == (OPUS, "skipped", engine_module.OWN_LIMIT) and len(lab.calls) == 2
    index = lab.index()
    account = index["models"][OPUS]
    assert (D(account["spent"]), D(account["reserved"]), account["unpriced"]) == (D("0.011"), held, 1)
    assert account["earlier"] == ["Opus 5.5"] and lab.engine.committed(MONTH, OPUS) == total
    assert D(index["committed"]) == sum(D(a["spent"]) + D(a["reserved"]) for a in index["models"].values()) == total

    lab.morning(11)  # The first of January.
    account = lab.index()["models"][OPUS]
    assert lab.status(OPUS, 11) == "valid" and [c[0] for c in lab.calls] == [OLD, OLD, OPUS]
    assert (lab.index()["month"], account["spent"], account["unpriced"], account["earlier"]) == ("2027-01", "0.011000", 0, [])
    assert lab.engine.committed(MONTH) == lab.engine.committed(MONTH, OPUS) == total
