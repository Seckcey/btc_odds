"""The parts of the guides that decide something about a copy. Other agents run these blocks exactly as they stand."""
from contextlib import closing
import importlib.util
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ROOT / "docs/practice"
pytestmark = pytest.mark.skipif(not (ROOT / "AGENTS.md").is_file() or not shutil.which("bash") or os.name == "nt",
                                reason="Needs Bash and a full checkout, because the image has no guides")
OLD = """services:
  collector:
    image: "{name}:c5f54f613d46"
    container_name: "{name}-collector"
    volumes:
      - {mount}
  quiet: {{image: "{name}:3197a0c000aa"}}
"""


def block(guide, step):
    text = (GUIDES / f"{guide}.md").read_text(encoding="utf-8")
    return re.search(rf"^# step: {step}\n(.*?)^```$", text, re.M | re.S).group(1)


def between(text, start, end):
    return text[text.index(start):text.index(end, text.index(start))]


def helper(name, mark):
    """A file that the settings step writes into the copy."""
    return re.search(rf"^cat > {re.escape(name)} <<'{mark}'\n(.*?)^{mark}$", block("launch", "settings"), re.M | re.S).group(1)


def bash(script, folder, **more):
    return subprocess.run(["bash", "-c", "set -euo pipefail\nstop() { echo \"$*\"; exit 1; }\n" + script],
                          cwd=folder, text=True, capture_output=True, timeout=30, **more)


@pytest.fixture(params=["apex-paper-Ab12Cd34", "a+b (new) [1]/apex-paper-Ab12Cd34"])
def copy(tmp_path, request):
    folder = tmp_path.resolve() / request.param
    (folder / "next").mkdir(parents=True)
    (folder / "next/own.yaml").write_text(helper("own.yaml", "EOF"))
    (folder / "revision").write_text("c5f54f613d46\n")
    return folder


def own_lines(copy, mount, more=""):
    """What step 2 of the update says about an own.yaml with this mount."""
    (copy / "own.yaml").write_text(OLD.format(name=copy.name.lower(), mount=mount) + more)
    check = between(block("update", "prepare"), "# The update replaces own.yaml.", "(  # Do the new files fit together")
    return bash(f"PROJECT={copy.name.lower()}\n{check}", copy)


@pytest.mark.parametrize("mount", ["./../private-feed/reader.pem:/run/market/reader.pem:ro", "{copy}/private-feed/reader.pem:/run/market/reader.pem:ro",
                                   '"{copy}/private-feed/reader.pem:/run/market/reader.pem:ro"', "'{copy}/private-feed:/run/market:ro'"])
def test_an_update_does_not_ask_about_the_key_folder_that_it_mounts_itself(copy, mount):
    done = own_lines(copy, mount.format(copy=copy))
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


@pytest.mark.parametrize("mount", ["/srv/keys/reader.pem:/run/market/reader.pem:ro", "{copy}-old/private-feed/reader.pem:/run/market/reader.pem:ro",
                                   "{copy}/private-feed-old/reader.pem:/run/market/reader.pem:ro", "./../private-feed-old/reader.pem:/run/market/reader.pem:ro"])
def test_an_update_still_asks_about_a_key_from_another_folder(copy, mount):
    done = own_lines(copy, mount.format(copy=copy))
    assert done.returncode == 1 and done.stdout.startswith("Lines 6 in own.yaml are your own")


def test_an_update_still_asks_about_the_owners_other_settings(copy):
    done = own_lines(copy, f"{copy}/private-feed/reader.pem:/run/market/reader.pem:ro", "networks:\n  my-network: {external: true}\n")
    assert done.returncode == 1 and done.stdout.startswith("Lines 8 9 in own.yaml are your own")


@pytest.mark.parametrize("mount", ["./../private-feed/reader.pem:/run/market/reader.pem:ro", '"{copy}/private-feed/reader.pem:/run/market/reader.pem:ro"'])
def test_an_old_version_that_comes_back_sees_the_whole_key_folder(copy, mount):
    (copy / "own.yaml").write_text(OLD.format(name="x", mount=mount.format(copy=copy)))
    done = bash(between(block("update", "back"), "# An old version may see only the key file", "# With only 1 GB"), copy)
    assert done.returncode == 0, done.stderr
    assert (copy / "own.yaml").read_text() == OLD.format(name="x", mount="./../private-feed:/run/market:ro")


@pytest.mark.parametrize("has", [("price-history", "value"), ("price-history",), ()])
def test_a_copy_names_only_the_programs_that_its_version_has(tmp_path, has):
    """A backup of an older version gets the newest settings step. A service without a command would try to start a second recorder."""
    (tmp_path / "app").mkdir()
    (tmp_path / "app/compose.yaml").write_text("services:\n  recipe-tests:\n" + "".join(f"  {name}:\n" for name in has))
    done = bash(between(block("launch", "settings"), "cat > own.yaml", "cat > check.py"), tmp_path)
    assert done.returncode == 0, done.stderr
    own = helper("own.yaml", "EOF")
    for name in ("price-history", "value"):
        line = f"  {name}: *program\n"
        assert own.count(line) == 1
        own = own if name in has else own.replace(line, "")
    assert (tmp_path / "own.yaml").read_text() == own


def studies(folder, *versions):
    folder.mkdir(parents=True)
    with closing(sqlite3.connect(folder / "research.db")) as db, db:
        db.execute("CREATE TABLE cohorts(id INTEGER PRIMARY KEY, version TEXT)")
        db.executemany("INSERT INTO cohorts(version) VALUES(?)", [(version,) for version in versions])


WAYS_BACK = [("update", "back", ".", "last-backup"), ("../../deploy/proxmox-vm/README", "server-back", "app", "previous/backup")]


@pytest.mark.parametrize("guide, step, where, note", WAYS_BACK, ids=["copy", "server"])
@pytest.mark.parametrize("before, now, back", [
    (["old"], ["old", "new"], True), (["old"], ["old"], False), (["old", "old"], None, True), (None, ["old", "new"], False), ("no backup", ["old", "new"], False)])
def test_going_back_gives_research_its_earlier_study(tmp_path, guide, step, where, note, before, now, back):
    """An older version refuses a study that a newer one began. So only then does it get its folder from the backup back."""
    home = tmp_path / "a copy"
    (home / "app").mkdir(parents=True)
    (home / "previous").mkdir()
    (home / "data/state").mkdir(parents=True)
    if before != "no backup":
        if before:
            studies(home / "data/discovery", *before)
        subprocess.run(["tar", "-cf", "backup-1.tar", "data"], cwd=home, check=True)
        (home / note).write_text("../backup-1.tar\n" if where == "app" else "backup-1.tar\n")
    shutil.rmtree(home / "data/discovery", ignore_errors=True)
    if now:
        studies(home / "data/discovery", *now)
    else:
        (home / "data/discovery").mkdir()
        (home / "data/discovery/research.db").write_text("damaged")
    script = between(block(guide, step), "  # Research never goes on", "\nfi\n")
    done = bash("SUDO=\n" + script, home / where)
    assert done.returncode == 0, done.stderr
    aside = list(home.glob("discovery-*"))
    assert len(aside) == back and ("Research goes on" in done.stdout) == back
    assert not list(home.glob("data.new"))
    with closing(sqlite3.connect(home / "data/discovery/research.db")) as db:
        assert [v for v, in db.execute("SELECT version FROM cohorts ORDER BY id")] == (before if back else now)
    if back and now:
        with closing(sqlite3.connect(aside[0] / "research.db")) as db:
            assert db.execute("SELECT count(*) FROM cohorts").fetchone()[0] == len(now)


def test_the_server_remembers_the_backup_that_going_back_needs():
    switch = block("../../deploy/proxmox-vm/README", "server-switch")
    assert switch.index("mv ../previous.new ../previous") < switch.index('echo "$FILE" > ../previous/backup') < switch.index("git merge --quiet")


@pytest.fixture
def paper(tmp_path, monkeypatch):
    """The copy's own paper.py, with a website that wants a sign-in and nobody at a keyboard."""
    (tmp_path / "paper.py").write_text(helper("paper.py", "PY"))
    (tmp_path / "site-port").write_text("14416\n")
    (tmp_path / "runtime.env").write_text("DASHBOARD_USERNAME=researcher\n")
    spec = importlib.util.spec_from_file_location("paper_of_a_copy", tmp_path / "paper.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class Locked:
        def open(self, url, timeout):
            raise HTTPError(url, 401, "Sign in", None, None)

    def no_keyboard(path, *args):
        assert path == "/dev/tty"
        raise OSError

    monkeypatch.setattr(module, "build_opener", lambda *handlers: Locked())
    monkeypatch.setattr(module, "Paper", lambda user, password: (user, password))
    monkeypatch.setattr(module, "open", no_keyboard, raising=False)
    module.folder = tmp_path
    return module


@pytest.mark.parametrize("saved, used", [({"first-login": "new"}, "new"), ({"owner-login": "old"}, "old"), ({"first-login": "new", "owner-login": "old"}, "new")])
def test_a_script_signs_in_with_the_saved_password(paper, saved, used):
    for name, password in saved.items():
        (paper.folder / name).write_text(password + "\n")
    assert paper.sign_in() == ("researcher", used)


def test_a_script_without_a_saved_password_says_what_to_do(paper):
    with pytest.raises(SystemExit, match="There is no .*/first-login. The owner can run this in a terminal"):
        paper.sign_in()


@pytest.mark.parametrize("typed", [None, "a-new-long-password"])
@pytest.mark.parametrize("linked", [False, True])
def test_a_new_password_leaves_no_file_with_the_old_one(tmp_path, typed, linked):
    if not shutil.which("flock"):
        pytest.skip("Needs flock")
    parent = tmp_path / "paper-work"
    copy = parent / "apex-paper-Ab12Cd34"
    copy.mkdir(parents=True)
    (parent / "current").symlink_to(copy)
    for name, text in {"shell.sh": helper("shell.sh", "EOF"), "port": "14415\n", "site-port": "14416\n", "revision": "40526a2f4973\n",
                       "runtime.env": "DASHBOARD_USERNAME=researcher\nDASHBOARD_PASSWORD_HASH='old'\nDASHBOARD_SESSION_SECRET='old'\n", "owner-login": "old\n"}.items():
        (copy / name).write_text(text)
    if linked:
        (copy / "first-login").symlink_to("owner-login")
    docker = '() { case "$*" in *hash-password*) echo "hash of $(cat)";; *generate-secret*) echo secret;; *"config --services"*) echo site;; esac; }'
    env = {**os.environ, "PAPER_PARENT": str(parent), "BASH_FUNC_docker%%": docker}
    script = "openssl() { echo a-random-password; }\n" + block("operations", "password")
    if typed is None:
        done = bash(script, tmp_path, env=env, stdin=subprocess.DEVNULL)
        assert (done.returncode, done.stderr) == (0, "")
    else:
        import pty
        ours, theirs = pty.openpty()
        os.write(ours, typed.encode() + b"\n")
        done = bash(script, tmp_path, env=env, stdin=theirs)
        os.close(ours)
        os.close(theirs)
        assert done.returncode == 0, done.stderr
    left = {p.name: p.read_text() for p in copy.glob("*-login*")}
    assert left == ({} if typed else {"first-login": "a-random-password\n"}) and not (copy / "first-login").is_symlink()
    assert f"DASHBOARD_PASSWORD_HASH='hash of {typed or 'a-random-password'}'" in (copy / "runtime.env").read_text()
