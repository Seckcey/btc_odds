"""The parts of the guides that decide something about a copy. Other agents run these blocks exactly as they stand."""
from contextlib import closing
import hashlib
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


def spoil_last_page(path):
    """The study can still be read, but another table can't."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE games(number)")
        db.executemany("INSERT INTO games VALUES(?)", [(n,) for n in range(9999)])
    whole = path.read_bytes()
    path.write_bytes(whole[:-4096] + b"\xff" * 4096)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version FROM cohorts").fetchone() == ("old",)


WAYS_BACK = pytest.mark.parametrize("guide, where", [("update", "."), ("../../deploy/proxmox-vm/README", "app")], ids=["copy", "server"])


def flip(archive, note):
    """One wrong letter in the name of the study. The archive and every page of the database still look fine."""
    whole = archive.read_bytes()
    at = whole.rindex(b"old")
    archive.write_bytes(whole[:at] + b"odd" + whole[at + 3:])


def go_back(tmp_path, guide, where, before, now, spoil=lambda archive, note: None):
    """Make the backup and run the part about Research, with a stand-in for Docker.

    `before` and `now` are the studies in its folder, or a word for something else.
    """
    home, server = tmp_path / "a copy", "server-" if where == "app" else ""
    for folder in (home / "app", home / "previous", home / "data/state", home / "data/raw"):
        folder.mkdir(parents=True)
    (home / "previous/revision").write_text("c5f54f613d46\n")
    (home / "data/raw/prices").write_text("huge")
    for name, what in (("before", before), ("now", now)):
        shutil.rmtree(home / "data/discovery", ignore_errors=True)
        if isinstance(what, list):
            studies(home / "data/discovery", *what)
        elif what != "no folder":
            (home / "data/discovery").mkdir()
            if what == "damaged":
                (home / "data/discovery/research.db").write_text("This is no database." * 99)
            if what == "one bad page":
                shutil.rmtree(home / "data/discovery")
                studies(home / "data/discovery", "old")
                spoil_last_page(home / "data/discovery/research.db")
        if name == "before" and what != "no backup":
            lines = between(block(guide, server + "switch"), "$SUDO rm -f ../backup-*.part" if server else "rm -f backup-*.part", "git merge --quiet" if server else "source ./shell.sh")
            made = bash("SUDO=\n" + lines, home / where)
            assert made.returncode == 0, made.stderr
            archive, = home.glob("backup-*.tar")
            names = subprocess.run(["tar", "-tf", archive], capture_output=True, text=True, check=True).stdout.split()
            assert "revision" in names and "data/state/" in names and "data/raw/prices" not in names
            note = home / ("previous/backup" if server else "last-backup")
            assert note.read_text().split() == [hashlib.sha256(archive.read_bytes()).hexdigest(), f"../{archive.name}" if server else archive.name]
            (home / "backup-0.tar").write_text("An older one lies there too.")
            spoil(archive, note)
    script = between(block(guide, server + "back"), "  # Research never goes on", "\nfi\n")
    done = bash(f"SUDO= PROJECT=x\nenv() {{ touch '{home}/stopped'; }}\nlab() {{ env; }}\n{script}", home / where)
    assert not (home / "data.new").exists(), done.stdout + done.stderr
    return home, done


@WAYS_BACK
@pytest.mark.parametrize("before, now, back", [
    (["old"], ["old", "new"], True), (["old"], ["old"], False), (["old", "old"], "damaged", True), (["old"], "one bad page", True), (["old"], "no folder", True),
    # A young copy whose Research had not begun a study before the update.
    ([], ["new"], True), ("no study", ["new"], True), ([], [], False), ("no study", "no study", False),
    # Without a backup the new version never ran. Without the folder in it, the old version has no Research.
    ("no backup", ["old", "new"], False), ("no folder", ["old", "new"], False)])
def test_going_back_gives_research_its_earlier_study(tmp_path, guide, where, before, now, back):
    """An older version refuses a study that a newer one began. So only then does it get its folder from the backup back."""
    home, done = go_back(tmp_path, guide, where, before, now)
    assert done.returncode == 0, done.stderr
    assert (home / "stopped").exists()
    aside = list(home.glob("discovery-*"))
    assert len(aside) == ("back where it was" in done.stdout) == (back and now != "no folder")
    here = home / "data/discovery/research.db"
    if (left := before if back else now) == "no study":
        assert here.parent.is_dir() and not here.exists()
    else:
        with closing(sqlite3.connect(here)) as db:
            assert [v for v, in db.execute("SELECT version FROM cohorts ORDER BY id")] == left
    if aside and isinstance(now, list):
        with closing(sqlite3.connect(aside[0] / "research.db")) as db:
            assert db.execute("SELECT count(*) FROM cohorts").fetchone()[0] == len(now)


@WAYS_BACK
@pytest.mark.parametrize("before, spoil", [
    (["old"], lambda archive, note: archive.unlink()), (["old"], lambda archive, note: archive.write_bytes(archive.read_bytes()[:-13000])), (["old"], flip),
    ("damaged", lambda archive, note: None), ("one bad page", lambda archive, note: None)], ids=["backup gone", "backup cut off", "one wrong letter", "study damaged", "one bad page"])
def test_going_back_stops_before_it_changes_anything_if_the_earlier_study_cannot_be_read(tmp_path, guide, where, before, spoil):
    home, done = go_back(tmp_path, guide, where, before, ["old", "new"], spoil)
    assert done.returncode == 1 and done.stdout.startswith("Nothing was changed. Research's folder")
    assert not (home / "stopped").exists() and not list(home.glob("discovery-*"))
    with closing(sqlite3.connect(home / "data/discovery/research.db")) as db:
        assert db.execute("SELECT count(*) FROM cohorts").fetchone()[0] == 2


@WAYS_BACK
def test_a_backup_from_before_the_checksums_still_counts(tmp_path, guide, where):
    home, done = go_back(tmp_path, guide, where, ["old"], ["old", "new"], lambda archive, note: note.write_text(note.read_text().split()[-1] + "\n"))
    assert done.returncode == 0 and "back where it was" in done.stdout


def test_a_changed_backup_never_replaces_the_data(tmp_path):
    (tmp_path / "backup-1.tar").write_text("the data")
    check = between(block("update", "old-data"), "FILE=$(awk", "rm -rf data.new") + '\necho "$FILE"'
    for note in ("backup-1.tar\n", hashlib.sha256(b"the data").hexdigest() + "  backup-1.tar\n"):
        (tmp_path / "last-backup").write_text(note)
        assert bash(check, tmp_path).stdout == "backup-1.tar\n"
    for spoil in (lambda file: file.write_text("the date"), Path.unlink):
        spoil(tmp_path / "backup-1.tar")
        done = bash(check, tmp_path)
        assert done.returncode == 1 and done.stdout.startswith("backup-1.tar is damaged or gone.")


def test_the_server_remembers_the_backup_that_going_back_needs():
    switch = block("../../deploy/proxmox-vm/README", "server-switch")
    assert switch.index("mv ../previous.new ../previous") < switch.index('$FILE" > ../previous/backup') < switch.index("git merge --quiet")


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
