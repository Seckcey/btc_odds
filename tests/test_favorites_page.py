"""The dashboard, container and analyst boundaries of Five-Minute Favorites. No worker, network or real data."""
from datetime import timedelta
import json
from pathlib import Path
import re
import sys

import pytest

from kalshi_btc_lab.analysts import catalog, engine, facts, findings, ideas
from kalshi_btc_lab.favorites import api, evidence
from kalshi_btc_lab.favorites.recipes import RECIPES
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from test_auth_and_security import _extract_csrf, _make_auth_app

ROOT = Path(__file__).parents[1]
MANIFESTS = ["compose.yaml", "deploy/proxmox-vm/compose.public.yaml"]


def report(mode, **changes):
    """What the worker publishes, plus one private field that must never be passed on in an evidence pack."""
    now = utc_iso(utc_now())
    row = dict(status="active", bankrupt=False, bankrupt_since=None, start="100.0000", balance="101.0000", available="101.0000", at_risk="0.0000", net="1.0000", roi_percent=1.0,
               settled=2, wins=2, losses=0, win_rate_percent=100.0, average_win="0.5000", average_loss=None,
               largest_loss=None, max_drawdown="0.0000", max_drawdown_percent=0.0, fees="0.0100", qualified=2, entered=2,
               open=0, partial=0, missed=0, missed_reasons={}, budget_too_small=0, private="PRIVATE-TEXT")
    cover = dict(first=now, last=now, expected=4, missing=1, games=3, evaluated=2, unpriced=1, excluded=0,
                 unpriced_reasons={"book_gap": 1}, excluded_reasons={})
    return dict(mode=mode, state="Up to date", at=now, computed_at=now, boundary=now, created=now, rules="r", coverage=cover,
                recipes=[dict(row, key=r.key, name=r.name, gap=r.gap, percent=r.percent) for r in RECIPES]) | changes


def save(folder, mode, **changes):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{mode}.json").write_text(json.dumps(report(mode, **changes)), encoding="utf-8")


def service(name, which):
    text = (ROOT / name).read_text(encoding="utf-8")
    return text.split(f"\n  {which}:\n", 1)[1].split("\n\n", 1)[0]


def test_every_route_needs_sign_in_and_only_reads(tmp_path):
    config, store, app = _make_auth_app(tmp_path)
    try:
        client = app.test_client()
        paths = [api.ROUTE, api.ROUTE + "/evidence", api.ROUTE + "/history/gap200_pct25"]
        assert [client.get(p).status_code for p in paths] == [401, 401, 401]
        assert client.get("/static/favorites.js").status_code == 302
        csrf = _extract_csrf(client.get("/login").data)
        client.post("/login", data={"username": "admin", "password": "correct-horse-battery-staple-99", "csrf_token": csrf})

        empty = client.get(api.ROUTE)
        assert empty.status_code == 200 and empty.json["history"] is empty.json["forward"] is None
        assert [client.get(p).status_code for p in paths[1:]] == [503, 503]
        save(config.data_dir / "favorites", "history")
        shown = client.get(api.ROUTE)
        assert shown.headers["Cache-Control"] == "no-store" and shown.json["history"]["online"] is True
        assert len(shown.json["history"]["recipes"]) == 20 and shown.json["forward"] is None
        assert client.get(paths[1]).status_code == 200
        for rule in app.url_map.iter_rules():
            if rule.rule.startswith(api.ROUTE):
                assert rule.methods == {"GET", "HEAD", "OPTIONS"}

        # One menu link and one hidden section. The research view and its panels stay where they were.
        page = client.get("/").text
        menu = re.search(r'<nav class="page-nav".*?</nav>', page, re.S).group()
        assert menu.count('href="#favorites"') == 1 and menu.count('href="#research"') == 1
        section = re.search(r'<section id="favorites".*?\n</section>', page, re.S).group()
        assert " hidden>" in section and "style=" not in section and "<script" not in section
        assert page.count('id="research-body"') == 1
        ids = re.findall(r'\sid="([^"]+)"', page)
        assert all(ids.count(i) == 1 for i in ids if i.startswith("favorites"))
    finally:
        store.close()


def test_an_old_report_is_marked_and_a_damaged_one_is_missing(tmp_path):
    save(tmp_path, "history")
    assert api.overview(tmp_path, utc_now())["history"]["online"] is True
    assert api.overview(tmp_path, utc_now() + timedelta(seconds=101))["history"]["online"] is False
    for damaged in (b"", b"[]", b"{", b'{"net": NaN}', b" " * (api.MAX_REPORT + 1)):
        (tmp_path / "history.json").write_bytes(damaged)
        assert api.overview(tmp_path, utc_now())["history"] is None


def test_the_evidence_pack_holds_named_figures_only(tmp_path, monkeypatch, capsys):
    save(tmp_path, "history", secret="PRIVATE-TEXT")
    save(tmp_path, "forward")
    now = utc_now()
    data = api.overview(tmp_path, now)
    pack = evidence.build(data, now)
    assert "PRIVATE" not in evidence.text(data, now) and "KXBTC" not in evidence.text(data, now)
    assert len(pack["history"]["combinations"]) == len(pack["forward"]["combinations"]) == 20
    assert set(pack["history"]["combinations"][0]) == set(evidence.FIELDS)
    assert pack["history"]["combinations"][0]["average_loss"] is None
    # The starting balance and bankruptcy are stated outright, so no reader has to work them out.
    assert all(c["start"] == "100.0000" and c["bankrupt"] is False for c in pack["forward"]["combinations"])
    assert "bankrupt_since" in pack["forward"]["combinations"][0] and pack["protocol"]["start"] == "100"
    # The same figures give the same digest at any time, and a changed figure gives another.
    assert evidence.build(data, now + timedelta(hours=1))["digest"] == pack["digest"]
    save(tmp_path, "forward", recipes=[])
    assert evidence.build(api.overview(tmp_path, now), now)["digest"] != pack["digest"]
    # The analyst container prints the same pack from its read-only folder.
    evidence.main([str(tmp_path)])
    assert evidence.INSTRUCTIONS in capsys.readouterr().out
    with pytest.raises(SystemExit):
        evidence.main([str(tmp_path / "nothing")])


def test_the_scheduled_analysts_never_read_this_experiment():
    """Their prompts, fact fields, scores and spending stay exactly as they were."""
    package = Path(engine.__file__).parent
    assert not [p.name for p in package.glob("*.py") if "favorites" in p.read_text(encoding="utf-8")]
    assert set(engine.TASKS) == {"daily", "ideas"}
    assert not any("favorite" in text.lower() for text in (findings.INSTRUCTIONS, ideas.INSTRUCTIONS, facts.SCHEMA, *catalog.FIELDS))
    # Building the pack cannot reach a provider, because it imports no client and no analyst module.
    source = Path(sys.modules[evidence.__name__].__file__).read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import) .*(analysts|httpx|requests|urllib|socket)", source, re.M)


@pytest.mark.parametrize("name", MANIFESTS)
def test_the_service_is_networkless_and_writes_only_its_own_folder(name):
    text = service(name, "favorites")
    for line in ('command: ["python", "-m", "kalshi_btc_lab.favorites.worker"]', "network_mode: none", "read_only: true",
                 "cap_drop: [ALL]", "security_opt: [no-new-privileges:true]", 'user: "1000:1000"', "restart: unless-stopped",
                 "/favorites/report/forward.json"):
        assert line in text
    assert not any(word in text for word in ("ports:", "env_file", "environment:", "networks:", "secrets", "profiles:"))
    mounts = re.findall(r"^      - \S*/(\S+?):(/\S+)$", text, re.M)
    assert mounts == [("raw", "/input/raw:ro"), ("state", "/input/state:ro"), ("favorites", "/favorites")]


@pytest.mark.parametrize("name", MANIFESTS)
def test_other_services_see_only_the_report_folder_read_only(name):
    everything = (ROOT / name).read_text(encoding="utf-8")
    assert "/favorites/report:/data/favorites:ro" in service(name, "collector")
    assert "/favorites/report:/input/favorites:ro" in service(name, "analysts")
    assert "/favorites/report:/data/favorites:ro" in service(name, "site")
    assert len(re.findall(r"^      - .*/favorites", everything, re.M)) == 4
    for other in ("recipe-tests", "discovery", "lab", "maker", "comparisons", "quiet"):
        assert "favorites" not in service(name, other)
