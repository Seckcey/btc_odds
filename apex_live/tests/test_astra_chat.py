"""Synthetic chat regressions; no model, account or exchange calls."""

import json

import httpx
import pytest

from apex_live import astra_ask as ask, astra_watch as watch

NOW = 1800000000


@pytest.fixture
def report():
    slot = dict(slot=1, running=True, finishing=False, pending=False,
                held=dict(side="yes", qty="4", sent=None, close=NOW + 10,
                          target="98000", rule="greater_or_equal"))
    return dict(checked=NOW, prices_ok=True, active={}, frame=dict(
        at=NOW, worker=True, market_ends=NOW + 10, price_at=NOW, asks_at=NOW,
        slots=[slot], rounds={"1": dict(gain="-.004", previous="98.42", start="98.42"),
                                "desk": dict(gain=".0001", previous="100.0001", start="100.0001")}))


@pytest.mark.parametrize("amount, expected", [
    ("0", "$0.00"), ("-0.00", "$0.00"), ("98.4200", "$98.42"),
    ("-.004", "-$0.0040"), (".0001", "$0.0001"), ("-1.5800", "-$1.58"),
    ("98000", "$98,000.00"), ("-.00001", "-$0.00001"),
])
def test_money_preserves_small_amounts(amount, expected):
    assert ask.money(amount) == expected


def test_decimal_target_and_missing_watched_slot(report):
    report["frame"]["slots"][0]["held"]["target"] = 97000.1
    assert "$97,000.10." in ask.explain(report,"positions",0,NOW)
    report["active"]["missing-2"] = "Slot 2 is missing."
    for topic in ("positions","cash","results","rounds","fees"):
        assert "watched slot is missing" in ask.explain(report,topic,0,NOW)
    assert "$97,000.10." in ask.explain(report,"positions",1,NOW)


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-Infinity"])
def test_money_rejects_nonfinite_values(amount):
    with pytest.raises(ValueError):
        ask.money(amount)


@pytest.mark.parametrize("running,finishing,words", [
    (True, False, "Slot 1 is running."),
    (False, False, "Slot 1 is stopped."),
    (True, True, "Slot 1 has paused new purchases."),
])
def test_held_position_retains_slot_state(report, running, finishing, words):
    report["frame"]["slots"][0].update(running=running, finishing=finishing)
    for topic in ("positions", "health"):
        text = ask.explain(report, topic, 1, NOW)
        assert words in text
    assert "holds 4 Up" in ask.explain(report, "positions", 1, NOW)


def test_health_includes_scope_and_global_warnings(report):
    report["active"] = {"limit": "The shared limit changed.",
                        "stop-2": "Slot 2 is stopped."}
    text = ask.explain(report, "health", 1, NOW)
    assert "Slot 1 is running." in text
    assert "The shared limit changed." in text and "Slot 2 is stopped." in text
    assert "No checks need" not in text


def test_health_does_not_clear_missing_slot_worker_or_prices(report):
    text = ask.explain(report, "health", 4, NOW)
    assert "Slot 4 is not in this snapshot" in text and "No checks need" not in text
    report["frame"]["worker"] = False
    report["prices_ok"] = False
    text = ask.explain(report, "health", 1, NOW)
    assert "worker is not responding" in text and "Waiting for fresh" in text
    assert ask.explain(None, "health", 1, NOW) == ask.STALE


def test_round_comparison_preserves_precision_and_expires_at_close(report):
    text = ask.explain(report, "rounds", 1, NOW)
    assert "lost $0.0040" in text and "This round began with $98.42" in text
    assert "gained $0.0001" in ask.explain(report, "rounds", 0, NOW)
    for now in (NOW + 10, NOW + 11):
        text = ask.explain(report, "rounds", 1, now)
        assert "recorded round has ended" in text
        assert "This round" not in text and "$98.42" not in text


def classification(choice=None):
    return dict(status="completed", output=[dict(type="message", role="assistant",
        content=[dict(type="output_text", text=json.dumps(choice or dict(topic="health", slot=1)))])])


@pytest.mark.parametrize("response", [
    None, [], {"status": "completed", "output": {}},
    {"status": "completed", "output": [None]},
    {"status": "completed", "output": [{"type": "function_call"}]},
    {"status": "completed", "output": [{"type": "message", "content": "x"}]},
    {"status": "completed", "output": [{"type": "message", "content": [None]}]},
    {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": {}}]}]},
    classification(dict(topic="cash", slot=True)),
    classification(dict(topic="rounds", slot=5)),
    classification(dict(topic="health", slot=1, text="untrusted reply")),
])
def test_malformed_provider_response_fails_closed(response, tmp_path):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=json.dumps(response)))
    with httpx.Client(base_url="https://fixture.invalid", transport=transport, trust_env=False) as client:
        result = ask.answer({"question": "Slot 1 status?"}, tmp_path / "report", client,
                            "fixture", lambda: True, lambda: NOW)
    assert result == {"text": ask.UNAVAILABLE}


def test_stale_health_is_not_all_clear(report, tmp_path):
    path = tmp_path / "report.json"
    watch.atomic_json(path, report)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=classification()))
    with httpx.Client(base_url="https://fixture.invalid", transport=transport, trust_env=False) as client:
        result = ask.answer({"question": "Slot 1 status?"}, path, client,
                            "fixture", lambda: True, lambda: NOW + watch.STALE_WATCH + 1)
    assert result["text"] == ask.STALE


@pytest.mark.parametrize("question,topic,slot", [
    ("Is slot 1 okay?", "health", 1),
    ("How much did fees cost?", "fees", 0),
    ("How are my recipes doing after fees?", "results", 0),
    ("What did slot 2 pay in fees last round?", "rounds", 2),
    ("What was my previous round balance?", "rounds", 0),
    ("How much money is left?", "cash", 0),
    ("What did my recipes choose?", "positions", 0),
    ("Please stop slot 1", "action", 1),
    ("Could you buy more?", "action", 0),
    ("And slot 2?", "fees", 2),
    ("And that one?", "fees", 1),
    ("Slot 8 status", "help", 0),
    ("Tell me a joke", "help", 0),
])
def test_local_and_simulated_routing_are_identical(question, topic, slot, monkeypatch):
    from apex_live.tests.astra_demo import simulate_model
    monkeypatch.setattr("apex_live.tests.astra_demo.scenario", lambda name: "")
    previous = ask.context("fees", 1)
    expected = ask.context(topic, slot)
    assert ask.classify_local(question, previous) == expected
    with httpx.Client(base_url="https://fixture.invalid", trust_env=False,
                      transport=httpx.MockTransport(simulate_model)) as client:
        assert ask.classify(client, "fixture", question, previous) == expected


def test_answer_checks_time_after_reading_a_new_report(report, tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    watch.atomic_json(path, report)
    tick = [NOW - 1]
    original = type(path).read_text

    def read_then_tick(source, *args, **kwargs):
        result = original(source, *args, **kwargs)
        if source == path:
            tick[0] = NOW
        return result

    monkeypatch.setattr(type(path), "read_text", read_then_tick)
    result = ask.answer({"question":"Slot 1 status"}, path, clock=lambda: tick[0])
    assert result["checked"] == NOW


def test_local_answer_never_uses_model_or_credit_allowance(report, tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    watch.atomic_json(path, report)
    def unexpected(*args, **kwargs):
        pytest.fail("Local answers must not contact a model or check model credits")
    monkeypatch.setattr(ask, "classify", unexpected)
    result = ask.answer({"question": "Slot 1 status"}, path, allowed=unexpected, clock=lambda: NOW)
    assert result["context"] == ask.context("health", 1)
    assert "Slot 1 is running" in result["text"] and result["checked"] == NOW
    ended = ask.answer({"question": "Slot 1 last round"}, path, clock=lambda: NOW + 10)
    assert "recorded round has ended" in ended["text"]
    stale = ask.answer({"question": "Slot 1 status"}, path, clock=lambda: NOW + 30)
    assert stale["text"] == ask.STALE and stale["checked"] is None


def test_network_transport_is_rejected_before_request(tmp_path, monkeypatch):
    with httpx.Client(base_url="https://fixture.invalid", trust_env=False) as client:
        def unexpected(*args, **kwargs):
            pytest.fail("Real HTTP transport must never be called")
        monkeypatch.setattr(client, "post", unexpected)
        with pytest.raises(ValueError, match="lab-only"):
            ask.classify(client, "fixture", "status", ask.context("help", 0))
        result = ask.answer({"question": "status"}, tmp_path / "report", client,
                            "fixture", lambda: True)
        assert result == {"text": ask.UNAVAILABLE}


def test_cli_uses_local_mode_and_private_umask(tmp_path, monkeypatch):
    masks, served = [], []
    monkeypatch.setattr(ask.os, "umask", lambda mask: masks.append(mask))
    monkeypatch.setattr(ask, "serve", lambda path, respond: served.append((path, respond)))
    path = tmp_path / "ask" / "astra.sock"
    ask.main([str(path), str(tmp_path / "watch" / "report.json")])
    assert masks == [0o007] and path.parent.is_dir()
    assert served[0][0] == path
    assert served[0][1]({"question": "status"})["text"] == ask.STALE


def test_socket_will_not_replace_regular_file(tmp_path):
    path = tmp_path / "astra.sock"
    path.write_text("keep")
    with pytest.raises(FileExistsError):
        ask.serve(path, lambda request: {})
    assert path.read_text() == "keep"
