"""The server helper, with a pretend Docker that only writes down what it was asked to do."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import sys

import pytest

from kalshi_btc_lab.auth import hash_password

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy/proxmox-vm/kalshi-lab"
MANIFESTS = ["compose.yaml", "deploy/proxmox-vm/compose.public.yaml"]
STUDIES = ("quiet", "comparisons", "maker", "lab", "favorites", "value", "discovery")
pytestmark = pytest.mark.skipif(not shutil.which("bash") or os.name == "nt", reason="Runs on the Linux server")


@pytest.fixture
def server(tmp_path):
    home, log = tmp_path / "srv", tmp_path / "docker.log"
    for folder in (home / "secrets", home / "caddy", home / "app/deploy/proxmox-vm"):
        folder.mkdir(parents=True)
    (home / "app/deploy/proxmox-vm/Caddyfile.example").write_text("reverse_proxy site:8000\n")
    (home / "caddy/Caddyfile").write_text("old\n")
    saved = hash_password("a-brand-new-password")
    # Trouble named "once" goes away after the first try, so the old key works again.
    works = f"works() {{ if [ -e '{home}/'$1-once ]; then rm '{home}/'$1-once; return 1; fi; [ ! -e '{home}/'$1 ]; }}; "
    # A shell function, because some test folders do not allow programs to run from them.
    docker = "() { " + works + f"echo \"$*\" >> '{log}'; case \"$*\" in *hash-password*) cat >/dev/null; echo '{saved}';; " \
             f"*generate-secret*) echo $RANDOM$RANDOM$RANDOM | sha256sum | cut -c1-64;; *sign_ws_handshake*) cat >/dev/null;; " \
             f"*images.yaml*'config --images'*) grep -oE 'kalshi-btc-lab:analysts-[0-9]+' '{home}/images.yaml' || echo kalshi-btc-lab:0.2.0;; " \
             f"*'config --images'*) echo kalshi-btc-lab:0.2.0;; *orderbook_ws*) if [ -e '{home}/hangup' ]; then rm '{home}/hangup'; kill -HUP $$; return 0; fi; works silent;; *'collector'*) works refuse;; esac; }}"
    for name in ("runtime.env", "site.env"):
        (home / "secrets" / name).write_text(f"AUTH_ENABLED=true\nDASHBOARD_USERNAME=owner\nDASHBOARD_PASSWORD_HASH='old'\nWHO={name}\n")

    def call(*args, typed=""):
        log.unlink(missing_ok=True)
        done = subprocess.run(["bash", str(HELPER), *args], input=typed, text=True, capture_output=True, timeout=30,
                              env={**os.environ, "KALSHI_LAB_HOME": str(home), "BASH_FUNC_docker%%": docker, "BASH_FUNC_sudo%%": '() { "$@"; }'})
        asked = [line for line in (log.read_text().splitlines() if log.exists() else []) if line != "info"]
        return done, asked
    call.home, call.saved = home, saved
    return call


@pytest.mark.parametrize("name", ["site", "recipe-tests", "price-history", "caddy"])
@pytest.mark.parametrize("action", ["start", "restart"])
def test_safe_services_start_alone_from_the_image_they_have(server, action, name):
    done, asked = server(action, name)
    assert done.returncode == 0, done.stderr
    assert len(asked) == 1 and asked[0].endswith(name)
    assert all(flag in asked[0] for flag in ("up -d", "--no-deps", "--no-build", "--pull never"))


@pytest.mark.parametrize("args", [("start",), ("stop",), ("restart",), ("update",), ("start", "collector"), ("restart", "site", "collector"), ("stop", "collector"),
                                  ("replay",), ("set-kalshi-key", "abc"), ("start", "nonsense"), ("start", "analysts"), ("update", "--live-is-stopped"),
                                  *[(a, s) for a in ("start", "stop", "restart") for s in STUDIES], *[("restart", s, "--live-is-stopped") for s in STUDIES]])
def test_anything_that_could_disturb_live_or_a_study_is_refused(server, args):
    done, asked = server(*args)
    assert done.returncode != 0 and "ERROR" in done.stderr
    assert asked == []


def test_the_recorder_moves_only_once_live_is_stopped(server):
    done, asked = server("restart", "collector", "--live-is-stopped")
    assert done.returncode == 0 and len(asked) == 1 and asked[0].endswith("--force-recreate collector") and "--no-deps" in asked[0]


def test_analysts_need_their_pinned_image(server):
    (server.home / "images.yaml").write_text("services:\n  analysts:\n    image: kalshi-btc-lab:analysts-2\n")
    done, asked = server("start", "analysts")
    assert done.returncode == 0 and "analysts-2" in done.stdout and f"-f {server.home}/images.yaml" in asked[-1] and asked[-1].endswith("analysts")
    # Naming the analysts is not enough. Without an image of its own the shared one would run.
    (server.home / "images.yaml").write_text("services:\n  analysts:\n    environment:\n      LOG_LEVEL: DEBUG\n")
    done, asked = server("restart", "analysts")
    assert done.returncode != 0 and "no pinned image" in done.stderr and not any(" up " in line for line in asked)


@pytest.fixture
def key(server, tmp_path):
    path = tmp_path / "new.pem"
    path.write_text("not a real key\n")
    settings = server.home / "secrets/runtime.env"
    settings.write_text(settings.read_text() + "KALSHI_API_KEY_ID=old\nKALSHI_PRIVATE_KEY_PATH=/run/kalshi-keys/kalshi_readonly.pem\n")
    (server.home / "keys").mkdir()
    (server.home / "keys/kalshi_readonly.pem").write_text("the working key")
    return lambda: server("set-kalshi-key", "new", str(path), "--live-is-stopped"), settings


@pytest.mark.skipif(os.name == "nt" or os.geteuid() not in (0, 1000), reason="The helper gives the key to user 1000")
@pytest.mark.parametrize("trouble", [None, "refuse-once", "silent-once", "refuse", "silent"])  # It does not start, or it starts and Kalshi refuses the key.
def test_a_new_key_and_its_id_switch_together_or_not_at_all(server, key, trouble):
    install, settings = key
    before, starts = settings.read_text(), not trouble
    if trouble:
        (server.home / trouble).touch()
    done, asked = install()
    assert starts or sum("--force-recreate" in line for line in asked) == 2  # The old pair is running again.
    names = sorted(p.name for p in (server.home / "keys").iterdir())
    assert (server.home / "keys/kalshi_readonly.pem").read_text() == "the working key" and len(names) == 2
    assert not (server.home / "secrets/runtime.env.before-key").exists()
    if starts:
        assert done.returncode == 0, done.stderr
        saved = dict(line.split("=", 1) for line in settings.read_text().splitlines())
        assert saved["KALSHI_API_KEY_ID"] == "new" and saved["KALSHI_PRIVATE_KEY_PATH"].split("/")[-1] in names and saved["KALSHI_PRIVATE_KEY_PATH"] != "/run/kalshi-keys/kalshi_readonly.pem"
    else:
        assert done.returncode != 0 and "put back" in done.stderr and settings.read_text() == before
        said = {"refuse": "DOES NOT START", "silent": "STILL NOT GETTING"}.get(trouble, "the recorder works")
        assert said in done.stderr


@pytest.mark.skipif(os.name == "nt" or os.geteuid() not in (0, 1000), reason="The helper gives the key to user 1000")
@pytest.mark.parametrize("trouble", [None, "silent-once"])
def test_a_key_change_that_was_cut_off_never_loses_the_working_key(server, key, trouble):
    install, settings = key
    working = settings.read_text()
    # The power went out after the switch, before any prices came.
    settings.with_name("runtime.env.before-key").write_text(working)
    settings.write_text(working.replace("KALSHI_API_KEY_ID=old", "KALSHI_API_KEY_ID=unproven").replace("'old'", "'newer'"))
    if trouble:
        (server.home / trouble).touch()
    done, _ = install()
    lines = settings.read_text().splitlines()
    assert "never finished" in done.stdout and "unproven" not in settings.read_text()
    # The password was changed after the cut. Only the key and its ID go back.
    assert "DASHBOARD_PASSWORD_HASH='newer'" in lines and "DASHBOARD_PASSWORD_HASH='old'" not in lines
    assert ("KALSHI_API_KEY_ID=old" in lines and "KALSHI_PRIVATE_KEY_PATH=/run/kalshi-keys/kalshi_readonly.pem" in lines) == bool(trouble)
    assert sum(line.startswith("KALSHI_") for line in lines) == 2 and not settings.with_name("runtime.env.before-key").exists()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() not in (0, 1000), reason="The helper gives the key to user 1000")
@pytest.mark.parametrize("empty", ["", "KALSHI_API_KEY_ID=\nKALSHI_PRIVATE_KEY_PATH=\n"])
def test_a_first_key_that_fails_never_sounds_like_success(server, key, empty):
    install, settings = key
    settings.write_text("AUTH_ENABLED=true\n" + empty)
    (server.home / "silent").touch()
    done, _ = install()
    assert done.returncode != 0 and "WITHOUT signed-in prices" in done.stderr and "the recorder works" not in done.stderr
    assert settings.read_text() == "AUTH_ENABLED=true\nKALSHI_API_KEY_ID=\nKALSHI_PRIVATE_KEY_PATH=\n"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() not in (0, 1000), reason="The helper gives the key to user 1000")
def test_a_lost_connection_puts_the_working_key_back(server, key):
    install, settings = key
    working = settings.read_text()
    (server.home / "hangup").touch()
    done, _ = install()
    assert done.returncode != 0 and settings.read_text() == working and not settings.with_name("runtime.env.before-key").exists()


def test_a_new_password_is_saved_twice_and_only_the_site_restarts(server):
    done, asked = server("reset-password", typed="frank\na-brand-new-password\na-brand-new-password\n")
    assert done.returncode == 0, done.stderr
    marks = []
    for name in ("runtime.env", "site.env"):
        path = server.home / "secrets" / name
        *lines, mark = path.read_text().splitlines()
        assert lines == ["AUTH_ENABLED=true", f"WHO={name}", "DASHBOARD_USERNAME=frank", f"DASHBOARD_PASSWORD_HASH='{server.saved}'"]
        assert re.fullmatch(r"DASHBOARD_SESSION_SECRET=[a-f0-9]{64}", mark) and path.stat().st_mode & 0o777 == 0o600
        marks.append(mark.split("=")[1])
    # New and separate, so every open session ends and neither set of pages can open the other's.
    assert marks[0] != marks[1] and not any(m in " ".join(asked) + done.stdout + done.stderr for m in marks)
    assert all("--network none" in line for line in asked[:3]) and len(asked) == 4 and asked[3].endswith("--force-recreate site")
    assert "restart collector --live-is-stopped" in done.stdout
    assert "a-brand-new-password" not in " ".join(asked) + done.stdout + done.stderr
    assert server.saved not in " ".join(asked) + done.stdout + done.stderr


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="Root can write anywhere")
def test_a_reset_that_cannot_save_both_files_changes_neither(server):
    names = ("runtime.env", "site.env")
    before = [(server.home / "secrets" / n).read_text() for n in names]
    # The second file's place is taken, so its new copy cannot be prepared.
    (server.home / "secrets/site.env.new").mkdir()
    done, asked = server("reset-password", typed="frank\na-brand-new-password\na-brand-new-password\n")
    assert done.returncode != 0 and not any("--force-recreate" in line for line in asked)
    assert before == [(server.home / "secrets" / n).read_text() for n in names]


def test_a_switch_that_fails_halfway_is_undone(tmp_path):
    code = HELPER.read_text(encoding="utf-8").split('"${writer[@]}" -c \'', 1)[1].split("\n' \"$@\"", 1)[0]
    paths = [tmp_path / n for n in ("one.env", "two.env")]
    for path in paths:
        path.write_text("NAME=old\nKEEP=1\n")
    fail = "import os\nreal=os.replace\ndef once(a, b):\n    if str(a).endswith('two.env.new'): raise OSError('full')\n    real(a, b)\nos.replace=once\n"
    run = lambda start: subprocess.run([sys.executable, "-c", start + code, *map(str, paths)], input="NAME=new\n1:MARK=a\n2:MARK=b\n", text=True, capture_output=True)
    assert run(fail).returncode != 0 and [p.read_text() for p in paths] == ["NAME=old\nKEEP=1\n"] * 2
    assert run("").returncode == 0 and [p.read_text() for p in paths] == [f"KEEP=1\nNAME=new\nMARK={m}\n" for m in "ab"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["one.env", "two.env"]


@pytest.mark.parametrize("typed", ["frank\nshort\nshort\n", "frank\nlong-enough-password\nsomething-else-here\n", "bad name\nlong-enough-password\nlong-enough-password\n"])
def test_a_refused_password_changes_nothing(server, typed):
    before = [(server.home / "secrets" / n).read_text() for n in ("runtime.env", "site.env")]
    done, asked = server("reset-password", typed=typed)
    assert done.returncode != 0 and asked == []
    assert before == [(server.home / "secrets" / n).read_text() for n in ("runtime.env", "site.env")]


def test_a_missing_sign_in_file_stops_the_reset_first(server):
    (server.home / "secrets/site.env").unlink()
    done, asked = server("reset-password", typed="frank\na-brand-new-password\na-brand-new-password\n")
    assert done.returncode != 0 and "Nothing was changed" in done.stderr and asked == []


def test_a_new_domain_keeps_the_open_file_and_restarts_only_caddy(server):
    path = server.home / "caddy/Caddyfile"
    same = path.stat().st_ino
    done, asked = server("set-domain", "paper.example.com")
    assert done.returncode == 0 and path.stat().st_ino == same and "site:8000" in path.read_text()
    assert len(asked) == 1 and asked[0].endswith("--force-recreate caddy")


def test_setup_installs_the_same_helper_and_gives_the_site_no_key():
    text = (ROOT / "deploy/proxmox-vm/bootstrap-ubuntu-vm.sh").read_text(encoding="utf-8")
    assert 'install -m 755 "${APP_DIR}/deploy/proxmox-vm/kalshi-lab" /usr/local/bin/kalshi-lab' in text and "HELPER" not in text
    assert "pytest" not in text  # The image has no Live code or deployment files, and tests belong on another computer.
    copied = text.split("grep -E '^(", 1)[1].split(")=", 1)[0]
    assert "KALSHI" not in copied and "SECRET" not in copied


BOOTSTRAP = ROOT / "deploy/proxmox-vm/bootstrap-ubuntu-vm.sh"


def test_setup_makes_every_folder_the_services_use():
    made = subprocess.run(["bash", "-c", "DATA_DIR=/d; echo " + re.search(r'"\$\{DATA_DIR\}"/(\{\S+\})', BOOTSTRAP.read_text(encoding="utf-8")).group(0)],
                          text=True, capture_output=True, check=True).stdout.split()
    folders = set(re.findall(r"/srv/kalshi-btc-lab/data/([\w/-]+):", (ROOT / MANIFESTS[1]).read_text(encoding="utf-8")))
    assert len(folders) > 15
    # Docker would make a missing one as root, and the services could not write there.
    assert [f for f in sorted(folders) if not any(m == f"/d/{f}" or m.startswith(f"/d/{f}/") for m in made)] == []


@pytest.mark.parametrize("here,there", [("nothing", False), ("database", True), ("containers", True)])
def test_setup_refuses_a_machine_that_has_the_lab(tmp_path, here, there):
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert text.index("if already_installed") < min(text.index(word) for word in ("apt-get", "git clone", "docker build", "ufw"))
    check = "already_installed() {" + text.split("already_installed() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    if here == "database":
        (tmp_path / "state").mkdir()
        (tmp_path / "state/kalshi_lab.sqlite3").touch()
    docker = "docker() { " + ("echo abc123" if here == "containers" else ":") + "; }\n"
    done = subprocess.run(["bash", "-c", f"set -euo pipefail\nSUDO=''\nDATA_DIR='{tmp_path}'\n{docker}{check}if already_installed; then echo yes; else echo no; fi"], text=True, capture_output=True)
    assert done.stdout.strip() == ("yes" if there else "no"), done.stderr


def service(name, which):
    return (ROOT / name).read_text(encoding="utf-8").split(f"\n  {which}:\n", 1)[1].split("\n\n", 1)[0]


@pytest.mark.parametrize("name", MANIFESTS)
def test_the_new_services_reach_only_what_they_need(name):
    site, tests, history = (service(name, which) for which in ("site", "recipe-tests", "price-history"))
    for text in (site, tests, history):
        for line in ("read_only: true", "cap_drop: [ALL]", "security_opt: [no-new-privileges:true]", 'user: "1000:1000"', "cpu_shares: 128", "restart: unless-stopped"):
            assert line in text
        assert "keys" not in text and "depends_on" not in text and "container_name" not in text
    writes = lambda text: [target for _, target in re.findall(r"^      - (\S+?):(/\S+)$", text, re.M) if not target.endswith(":ro")]
    assert writes(site) == ["/data/site", "/data/recipe-tests/inbox", "/data/lab-inbox", "/data/analysts-control"]
    assert writes(tests) == ["/recipe-tests"]
    assert writes(history) == ["/price-history"]
    assert "/price-history/report:/data/price-history:ro\n" in site
    assert not re.search(r"/state|/raw|/quiet:", site)
    for text in (tests, history):
        assert "network_mode: none" in text and not any(word in text for word in ("env_file", "environment:", "ports:", "networks:", "secrets"))
    assert 'command: ["python", "-m", "kalshi_btc_lab.price_history.worker"]' in history and "'/price-history/report/status.json').st_mtime < 120" in history
    images = re.findall(r"^    image: (\S+)$", (ROOT / name).read_text(encoding="utf-8"), re.M)
    if name == "compose.yaml":  # A local copy builds once and every service shares that image.
        assert len(set(images)) == 1
    else:  # On the server each new service moves by itself.
        own = ["site-1", "recipe-tests-1", "price-history-1"]
        assert [images.count(f"kalshi-btc-lab:{tag}") for tag in own] == [1, 1, 1]
        # The installer and the update give each of them its image. Without it, that program would not start.
        assert f"for name in {' '.join(own)}; do" in BOOTSTRAP.read_text(encoding="utf-8")
        guide = (ROOT / "deploy/proxmox-vm/README.md").read_text(encoding="utf-8")
        assert f"for name in 0.2.0 {' '.join(own)}; do docker tag" in guide and f"for name in 0.2.0 {' '.join(own)} analysts-1; do" in guide


@pytest.mark.parametrize("name", MANIFESTS)
def test_cheap_leaders_only_read_the_recordings_and_publish_a_report(name):
    value, site, recorder = (service(name, which) for which in ("value", "site", "collector"))
    for line in ("read_only: true", "cap_drop: [ALL]", "security_opt: [no-new-privileges:true]", 'user: "1000:1000"', "restart: unless-stopped", "network_mode: none"):
        assert line in value
    assert not any(word in value for word in ("env_file", "environment:", "ports:", "networks:", "secrets", "keys", "container_name"))
    mounts = re.findall(r"^      - (\S+?):(/\S+)$", value, re.M)
    assert [target for _, target in mounts if not target.endswith(":ro")] == ["/value"]
    assert 'command: ["python", "-m", "kalshi_btc_lab.value.worker"]' in value and "'/value/report/results.json').st_mtime < 45" in value
    # The pages see the report and never the wallets.
    for text in (site, recorder):
        assert "/value/report:/data/value:ro\n" in text and "/value:/" not in text


def test_caddy_points_at_the_site():
    text = (ROOT / "deploy/proxmox-vm/Caddyfile.example").read_text(encoding="utf-8")
    assert "reverse_proxy site:8000" in text and "collector" not in text
