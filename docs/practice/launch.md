# Run your own copy

[Start page for AI agents](../../AGENTS.md) · [Update a copy](update.md) · [Try it offline](rehearsal.md) · [Fix a problem](operations.md#routine-checks-and-recovery) · [Handbook](README.md)

This sets up a private copy of Apex Odds Paper that records Kalshi's 15-minute Bitcoin games and tests recipes on them with pretend money. The setup takes about 10 minutes. Proving that it records takes one more full game.

| If you… | Use |
|---|---|
| already have a copy | [Update a copy](update.md). A second install starts again with no history. |
| have a new, empty Ubuntu 24.04 server and want its own web address with HTTPS | [The server installer](../../deploy/proxmox-vm/README.md) |
| only want to try it, or test an idea without a Kalshi account | [Try it offline](rehearsal.md) |
| want a copy that keeps recording on a Linux computer you can use | This page |

## How to run the blocks

Run the blocks in order, exactly as they are, in Bash. An agent doesn't have to retype them. It can [run a block by its name](../../AGENTS.md#run-a-block-by-its-name). Each block stands alone, so it also works when every command gets a new shell. It stops at the first error. In a terminal of your own, type `bash` before you paste, so that an error can't close the window. No block needs `sudo`, and no block touches anything outside this copy's own folder, containers and two ports.

The copy gets a folder of its own, such as `~/paper-work/apex-paper-Ab12Cd34`. The link `~/paper-work/current` points to it. To use another place, run `export PAPER_PARENT=FOLDER` with its full path before **every** block, here and in the other guides.

## What you need

| Need | Details |
|---|---|
| A Linux computer that stays on | 4 cores and 8 GB of memory. Tested on Ubuntu 24.04 with Intel and AMD processors. On Windows or a Mac, use a Linux virtual machine. |
| Disk space | Recordings grow by about 2.5 GB a day, and nothing deletes old ones. 100 GB lasts about five weeks. |
| Docker with Compose | Docker Engine on that computer, not Docker Desktop and not rootless Docker |
| A normal account | User number and group number 1000, allowed to run `docker` |
| A clock that is kept in step | Prices that look more than a second or two old are thrown out, so a wrong clock ruins every game. |
| From the owner | Their time zone, how they want to open the pages, and a [read-only Kalshi key](#5-add-the-kalshi-key) |

The AI analysts are optional and cost real money. Leave them out unless the owner asks for them.

### 1. Check the computer

```bash
# step: host
check() { local name=$1; shift; if "$@" >/dev/null 2>&1; then echo "ok       $name"; else echo "PROBLEM  $name"; fi; }
check "Linux" test "$(uname -s)" = Linux
check "user and group 1000" test "$(id -u):$(id -g)" = 1000:1000
for tool in git python3 openssl curl; do check "$tool" command -v "$tool"; done
check "Docker works without sudo" docker info
check "Docker runs on this computer" test "$(docker context inspect --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock
check "Docker Compose" docker compose version
check "4 cores" test "$(nproc)" -ge 4
check "8 GB of memory" test "$(awk '/^MemTotal/ {print $2}' /proc/meminfo)" -ge 7000000
check "100 GB free" test "$(df --output=avail -BG "$HOME" | tail -1 | tr -dc 0-9)" -ge 100
check "clock in step" test "$(timedatectl show -p NTPSynchronized --value)" = yes
check "no copy here yet" test -z "$(docker ps -aq --filter label=com.docker.compose.service=collector)"
check "Kalshi answers" curl -fsS --max-time 15 https://external-api.kalshi.com/trade-api/v2/series/KXBTC15M
```

Fix every line that says `PROBLEM` before you go on.

- **No copy here yet.** This computer already has one. If it is the owner's, [update it](update.md) instead. Go on only if they want another one, or for an [offline try-out](rehearsal.md). If `~/paper-work/current` exists already, give the new copy its own `PAPER_PARENT`.
- **User and group 1000.** The programs run as this number and must own their files. On a new server you may be signed in as `root`. Look for the account with `id 1000`. If there is one, such as `ubuntu`, run `usermod -aG docker ubuntu` as root and then `su - ubuntu`. If there is none, run `useradd --create-home --user-group --uid 1000 --shell /bin/bash paper` first and use `paper` instead.
- **Docker.** Follow [Docker's own steps](https://docs.docker.com/engine/install/).
- **Clock.** Run `sudo timedatectl set-ntp true` and check again after a minute.
- **Kalshi.** The computer must reach `external-api.kalshi.com` and `external-api-ws.kalshi.com` on port 443.
- **Less disk or memory.** It can start with less. Tell the owner how long the disk will last.

### 2. Get the code

```bash
# step: workspace
(
set -euo pipefail
umask 077
PARENT=${PAPER_PARENT:-$HOME/paper-work}
mkdir -p "$PARENT"
PARENT=$(realpath "$PARENT")
if [ -e "$PARENT/current" ]; then
  echo "There is already a copy in $(realpath "$PARENT/current"). Update that one, or set PAPER_PARENT to another folder."
  exit 1
fi
RUN=$(mktemp -d "$PARENT/apex-paper-XXXXXXXX")
cd "$RUN"
git init -q source
git -C source remote add origin https://github.com/Seckcey/btc_odds.git
git -C source fetch -q --depth 1 origin "${PAPER_VERSION:-main}"
git -C source rev-parse FETCH_HEAD > revision
mkdir app
git -C source -c core.autocrlf=false archive FETCH_HEAD \
  Dockerfile .dockerignore requirements.lock.txt pyproject.toml compose.yaml \
  .env.example src tests deploy/proxmox-vm/analyst_setup.py | tar -x -C app
ln -s "$RUN" "$PARENT/current"
echo "Folder $RUN"
echo "Version $(cat revision)"
)
```

Write down the folder and the version. `app` holds only the files that Paper needs. The real-money app is not among them.

### 3. Settings

This gives the copy its own names, folders and ports, so it can never replace another program on this computer. It also writes three helpers. `shell.sh` loads the settings into a shell. `check.py` tells you whether the copy works. `paper.py` signs in to the pages. Running this block again is safe. It keeps the ports, the sign-in and all data.

The website gets the port in the file `site-port`. The one in `port` belongs to the recorder's old pages, which nobody needs.

```bash
# step: settings
(
set -euo pipefail
umask 077
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
RUN=$PWD
PROJECT=$(basename "$RUN" | tr '[:upper:]' '[:lower:]')
grep -q '^  recipe-tests:' app/compose.yaml || { echo "This version is too old for these steps. They need 000e71e or a newer one."; exit 1; }

mkdir -p data/{raw,state,parquet,logs,quiet/prices,quiet-comparisons/report,maker/report,lab/report,lab/inbox}
mkdir -p data/{discovery/report,favorites/report,value/report,analysts/control,analysts/worker/report,recipe-tests/report,recipe-tests/inbox,price-history/report,site}
mkdir -p research analyst-setup private-feed
touch runtime.env

# Two free ports on this computer only. The website uses the second.
python3 - <<'PY'
import socket
from pathlib import Path
taken = {Path(n).read_text().strip() for n in ("port", "site-port") if Path(n).is_file()}
def free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return str(port) not in taken
ports = (p for p in range(14415, 14999) if free(p))
for name in ("port", "site-port"):
    if not Path(name).is_file():
        Path(name).write_text(f"{next(ports)}\n")
PY

cat > shell.sh <<'EOF'
# Loads the settings of the copy in this folder. In Bash: source FOLDER/shell.sh
RUN=$(realpath "$(dirname "${BASH_SOURCE[0]}")")
PROJECT=$(basename "$RUN" | tr '[:upper:]' '[:lower:]')
export RUN PROJECT
cd "$RUN"
export KALSHI_DATA_ROOT="$RUN/data" KALSHI_RESEARCH_ROOT="$RUN/research"
export KALSHI_ENV_FILE="$RUN/runtime.env" KALSHI_ANALYST_SETUP="$RUN/analyst-setup"
export KALSHI_BIND_ADDR="127.0.0.1:$(cat port)"
if [ -f site-port ]; then export KALSHI_SITE_BIND_ADDR="127.0.0.1:$(cat site-port)"; fi
export PAPER_IMAGE="$PROJECT:$(cut -c1-12 revision)"
unset COMPOSE_PROFILES COMPOSE_FILE COMPOSE_PROJECT_NAME
# Docker Compose for this copy and nothing else. local.yaml is for your own changes.
pc() {
  local files=(-f "$RUN/app/compose.yaml" -f "$RUN/own.yaml") extra
  for extra in local.yaml rehearsal.yaml; do
    if [ -f "$RUN/$extra" ]; then files+=(-f "$RUN/$extra"); fi
  done
  docker compose --env-file /dev/null -p "$PROJECT" "${files[@]}" "$@"
}
EOF

cat > own.yaml <<'EOF'
# This copy's own names and limits. shell.sh fills in the blanks. An update replaces this file.
# Put your own changes in local.yaml, in the same form.
x-program: &program
  image: "${PAPER_IMAGE:?Load shell.sh first}"
  healthcheck: {start_period: 180s, timeout: 60s}  # Patience for a busy computer.
services:
  collector:
    <<: *program
    container_name: "${PROJECT:?Load shell.sh first}-collector"
    mem_limit: 4096m
    memswap_limit: 4096m
    cpus: 2.0
    volumes:
      - ./../private-feed:/run/market:ro
  quiet: *program
  comparisons: *program
  lab: *program
  maker: *program
  discovery: *program
  favorites: *program
  value: *program
  recipe-tests: *program
  price-history: *program
  site: *program
  analysts: *program
EOF
# An older version, such as the one of a backup, doesn't have these. Naming one anyway would add a broken program.
for name in price-history value; do
  grep -q "^  $name:" app/compose.yaml || sed -i "/^  $name:/d" own.yaml
done

cat > check.py <<'PY'
"""Does this copy work, and does it record? It only reads. Run it with: python3 check.py"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener
from zoneinfo import ZoneInfo

RUN = Path(__file__).resolve().parent
SERVER = (RUN / "secrets").is_dir()  # The server installer uses other names.
SETTINGS = RUN / ("secrets/runtime.env" if SERVER else "runtime.env")
COMPOSE = RUN / ("app/deploy/proxmox-vm/compose.public.yaml" if SERVER else "app/compose.yaml")
NAME, DATA, GAME = RUN.name.lower(), RUN / "data", timedelta(minutes=15)
# Every program that runs a study, and where its rules have their code.
RULES = (("lab", "lab_plan", "RULES"), ("discovery", "discovery.design", "VERSION"), ("favorites", "favorites.rules", "RULES"),
         ("recipe-tests", "recipe_tests.plan", "RULES"), ("value", "value.rules", "RULES"))
MINE = ("--filter", f"label=com.docker.compose.project={NAME}{'-public' if SERVER else ''}", "--filter", "label=com.docker.compose.oneoff=False")
problems, proven = [], False
try:
    ZONE = ZoneInfo(re.search(r"""^DISPLAY_TIMEZONE=['"]?([^'"\s]+)""", SETTINGS.read_text(), re.M).group(1))
except (OSError, AttributeError, KeyError, ValueError):
    ZONE = timezone.utc


def say(name, text, ok=True):
    print("ok      " if ok else "PROBLEM ", f"{name:<14}", text)
    if not ok:
        problems.append(name)


def run(*words):
    """The lines that a command prints. An empty list if it fails."""
    try:
        return subprocess.run(words, capture_output=True, text=True, check=True).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        return []


def report(name):
    try:
        return json.loads((DATA / name).read_bytes())
    except (OSError, ValueError):
        return {}


def now():
    return datetime.now(timezone.utc)


def when(text):
    return datetime.fromisoformat(text[:19] + "+00:00")


def local(at, form="%H:%M %Z"):
    return at.astimezone(ZONE).strftime(form)


def since(text):
    return ("since " if when(text) <= now() else "starts ") + local(when(text), "%Y-%m-%d %H:%M %Z")


def age(stream):
    """Seconds since the recorder last wrote to one kind of price file."""
    newest = 0
    for day in sorted(DATA.glob("raw/date=*"))[-2:]:
        for path in day.glob(f"market=*/{stream}.jsonl"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                pass  # The recorder just packed it away.
    return time.time() - newest if newest else None


def research():
    """The study that Research works on. Its report leaves it out while it waits, so then its own file tells."""
    study, file = report("discovery/report/brief.json").get("research"), DATA / "discovery/research.db"
    if study or not file.is_file():
        return study
    try:
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
            last = db.execute("SELECT id, version, start, verdict FROM cohorts ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return {"version": "unreadable"}
    return dict(zip(("id", "version", "start"), last)) if last and not last[3] else None


def studies():
    """The name of each study, the code of its rules, and what is running now. In the order of RULES."""
    fair, late, tests, cheap = (report(n) for n in ("lab/report/status.json", "favorites/report/forward.json",
                                                    "recipe-tests/report/status.json", "value/report/results.json"))
    plans = [r for r in fair.get("runs", []) if r["id"] == fair["id"] and not fair["finished"]]
    study = research()
    mine = [t["plan"] for t in tests.get("tests", []) if not t["finished"]]
    return [("Fair test", fair.get("rules"), [f"{p['id']} {since(p['start'])}" for p in plans]),
            ("Research", study and study["version"], [f"study {study['id']} {since(study['start'])}" if "id" in study else "its file can not be read now"] if study else []),
            ("Favorites", late.get("rules"), [since(late["boundary"])] if late.get("boundary") else []),
            ("Recipe tests", tests.get("rules"), sorted(f"{p['id']} {since(p['start'])}" for p in mine)),
            ("Cheap leaders", cheap.get("rules"), [since(cheap["boundary"])] if cheap.get("boundary") else [])]


def codes(image):
    """The code of each rule set in an image, then older codes that it goes on with. Only "-" for a study that it doesn't have."""
    ask = ("from importlib import import_module as get\n"
           f"for _, name, code in {RULES}:\n"
           "    try: rules = get('kalshi_btc_lab.' + name)\n"
           "    except ImportError: print('-')\n"
           "    else: print(getattr(rules, code), *getattr(rules, 'EARLIER', ()))")
    found = [line.split() for line in run("docker", "run", "--rm", "--network", "none", image, "python", "-c", ask)]
    return found if len(found) == len(RULES) else sys.exit(f"The rules in {image} could not be read.")


def fits(image):
    """Can every study go on with the program in this image? Only if it knows the codes of the rules that are here now.

    The old codes come from the programs that are here now and from the reports. A report alone can be missing for a moment."""
    new, here = codes(image), {}
    for line in run("docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.service"}} {{.Image}}', *run("docker", "ps", "-aq", *MINE)):
        service, its = line.split()
        here[service] = its
    known, ends, none = {}, [], []
    for i, (title, code, running) in enumerate(studies()):
        service = RULES[i][0]
        old = {code}
        if service in here:
            if here[service] not in known:
                known[here[service]] = codes(here[service])
            old = (old | {known[here[service]][i][0]}) - {"unreadable"}
        old -= {None, "-"}
        if any(c[:12] not in [n[:12] for n in new[i]] for c in old):
            ends.append(title + (f" ({', '.join(running)})" if running else ""))
        elif not old and service != "discovery" and any(p.suffix in (".db", ".sqlite3") for p in (DATA / service).glob("*")):
            ends.append(f"{title} (nothing says which rules it had)")
        elif not old:
            none.append(title)
    if ends:
        print(f"STOP. {image} has other rules for: {', '.join(ends)}. A study that runs there now could not go on. Ask the owner first.")
        sys.exit(3)
    print("Every study can go on with this version." + (f" New to this copy: {', '.join(none)}." if none else ""))


def databases(folder):
    """Stops unless the main database is in this folder and every database in it is whole."""
    files = [p for p in sorted(Path(folder).resolve().rglob("*")) if p.suffix in (".db", ".sqlite", ".sqlite3")]
    if "kalshi_lab.sqlite3" not in [p.name for p in files]:
        sys.exit("The main database is missing")
    for file in files:
        try:
            with closing(sqlite3.connect(file.as_uri() + "?mode=rw", uri=True)) as db:
                whole = db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                empty = file.name == "kalshi_lab.sqlite3" and not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'markets'").fetchone()
        except sqlite3.Error:
            whole = empty = False
        if not whole or empty:
            sys.exit(f"This database is {'empty' if empty else 'damaged'}: {file}")
    print(len(files), "databases are fine")


def signed_out():
    """The answer for someone who did not sign in. It must be 401."""
    if SERVER:  # The website's port is only open inside Docker.
        ask = ("import urllib.request as r\ntry: print(r.urlopen('http://127.0.0.1:8000/api/game', timeout=20).status)\n"
               "except r.HTTPError as error: print(error.code)")
        return int((run("docker", "exec", f"{NAME}-public-site-1", "python", "-c", ask) or [0])[0])
    try:
        return build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{(RUN / 'site-port').read_text().strip()}/api/game", timeout=20).status
    except HTTPError as error:
        return error.code
    except OSError:
        return 0


if len(sys.argv) > 2:
    {"--fits": fits, "--databases": databases}[sys.argv[1]](sys.argv[2])
    sys.exit()

if not run("docker", "version", "--format", "{{.Server.Version}}"):
    sys.exit("Docker does not answer. Is it running, and may this account use it?")
rows = run("docker", "ps", "-a", *MINE, "--format", '{{.Label "com.docker.compose.service"}}\t{{.Status}}\t{{.Image}}')
seen = {name: (status, image.split(":")[-1]) for name, status, image in (row.split("\t") for row in rows)}
services = next(part for part in re.split(r"^(?=\S)", COMPOSE.read_text(), flags=re.M) if part.startswith("services:"))
needed = set(re.findall(r"^  ([a-z-]+):$", services, re.M)) - {"analysts"}
version = "" if SERVER else (RUN / "revision").read_text()[:12]
for name in sorted(needed | {n for n, (status, _) in seen.items() if not status.startswith("Exited")}):  # Analysts may be off.
    status, tag = seen.get(name, ("not running", ""))
    other = bool(version and tag and tag != version and name in needed)
    say(name, status + (f", version {tag}" if tag else "") + (f" instead of {version}" if other else ""),
        status.startswith("Up") and not re.search("unhealthy|starting|Paused", status) and not other)

started = None
for line in run("docker", "inspect", "-f", "{{.State.StartedAt}}\t{{.RestartCount}}\t{{.HostConfig.Memory}}", f"{NAME}-collector"):
    at, restarts, limit = line.split("\t")
    started = when(at)
    used = (run("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", f"{NAME}-collector") or ["unknown"])[0]
    say("memory", f"recorder uses {used}, {restarts} crashes", int(restarts) < 3 and (int(limit) == 0 or int(limit) >= 4 * 1024**3))

if "site" in needed and (SERVER or (RUN / "site-port").is_file()):
    code = signed_out()
    say("sign-in", {401: "needed" if SERVER else f"needed at http://127.0.0.1:{(RUN / 'site-port').read_text().strip()}",
                    200: "OFF. Anyone who reaches the website can use it. Set AUTH_ENABLED=true in its settings",
                    0: "the website does not answer"}.get(code, f"the website answers with error {code}"), code == 401)

for title, stream in (("order book", "orderbook_ws"), ("Bitcoin index", "brti_ws")):
    old = age(stream)
    say(title, "never recorded" if old is None else f"last recorded {old:.0f} seconds ago", old is not None and old < 15)

games = report("discovery/report/rounds.json")
if games.get("state") != "ready":
    say("games", "no report yet. Look again in two minutes", bool(started) and now() - started < 2 * GAME)
elif not -10 <= (now() - when(games["at"])).total_seconds() <= 300 or games.get("failed", len(games["rounds"])) != len(games["rounds"]):
    say("games", f"the report from {local(when(games['at']))} is old or wrong. Read the messages of the program discovery", False)
elif started:
    end = when(games["end"])
    first = max(started + timedelta(seconds=-started.timestamp() % 900), end - 8 * GAME)  # A game counts if it was recorded from its start.
    full = int((end - first) / GAME)
    if full < 1:
        say("games", f"the first full game ends at {local(first + GAME)}. Look again 3 minutes later")
    else:
        bad = [g for g in games["rounds"] if when(g["open"]) >= first]
        text = f"{full - len(bad)} of {full} clean since {local(first)}, {games['clean']} of {games['count']} in the last 24 hours"
        if bad:
            why = bad[0]["cause"] or ", ".join(sorted({i for r in bad[0]["readers"] for i in r["issues"]})) or "no market"
            text += f". Last bad one {local(when(bad[0]['open']))}, {why.replace('_', ' ')}"
        proven = len(bad) * 2 < full
        say("games", text, proven)

free = shutil.disk_usage(DATA).free / 1e9
say("disk", f"{free:.0f} GB free, about {free / 2.5:.0f} days", free > 10)
clock = (run("timedatectl", "show", "-p", "NTPSynchronized", "--value") or ["unknown"])[0]
say("clock", "in step" if clock == "yes" else "not kept in step", clock == "yes")

shut = report("recipe-tests/report/status.json").get("unopened", [])
if shut and "recipe-tests" in needed:
    say("recipe tests", f"{', '.join(shut)} can not be opened. Read the messages of the program recipe-tests", False)

print("\nStudies, with the code of their rules")
for title, code, running in studies():
    if running and title == "Recipe tests" and "recipe-tests" not in needed:
        running.append("standing still, because this version has no recipe tests")
    print(f"  {title:<13}", (code or "-")[:12], ", ".join(running) or "none is running")

try:
    with sqlite3.connect(f"file:{DATA}/state/kalshi_lab.sqlite3?mode=ro", uri=True) as db:
        found = db.execute("SELECT created_at_utc, message FROM data_health_events WHERE source IN ('kalshi_ws', 'kalshi_open_markets') "
                           "AND severity IN ('warning', 'error') AND created_at_utc > strftime('%Y-%m-%dT%H:%M:%S', 'now', '-10 minutes') "
                           "ORDER BY id DESC LIMIT 3").fetchall()
except sqlite3.Error:
    found = []
if found:
    print("\nConnection problems in the last 10 minutes")
    for at, message in found:
        print(" ", local(when(at)), message[:200])

print("\nLook at: " + ", ".join(problems) if problems else "\nEverything works." if proven else
      "\nGood so far. One full game must finish before you can say that it works.")
sys.exit(bool(problems))
PY

cat > paper.py <<'PY'
"""Signs in to this copy's website. Alone it opens every page once. In a script of your own: from paper import sign_in"""
from getpass import getpass
from http.cookiejar import CookieJar, DefaultCookiePolicy
import json
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

RUN = Path(__file__).resolve().parent
SITE = "http://127.0.0.1:" + (RUN / "site-port").read_text().strip()
PAGES = ("/", "/tests/new", "/compare", "/compare/everything", "/compare/value", "/compare/fair", "/compare/favorites", "/compare/wait",
         "/games", "/research", "/settings", "/round")


class Paper:
    def __init__(self, user, password):
        jar = CookieJar(DefaultCookiePolicy(secure_protocols=("http", "https")))  # This port is only on this computer.
        self.web = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar))
        form = dict(username=user, password=password, csrf_token=self.token(self.page("/login")))
        try:
            self.csrf = self.token(self.web.open(SITE + "/login", urlencode(form).encode(), timeout=20).read().decode())
        except HTTPError as error:
            raise SystemExit(f"Sign-in failed with {error.code}. After 8 wrong tries, wait 15 minutes.")

    @staticmethod
    def token(html):
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    def page(self, path):
        answer = self.web.open(SITE + path, timeout=20)
        if path != "/login" and urlsplit(answer.url).path == "/login":
            raise SystemExit(f"{path} asked for the password again.")
        return answer.read().decode()

    def get(self, path):
        return json.loads(self.page(path))

    def send(self, path, body):
        headers = {"Content-Type": "application/json", "X-Practice-CSRF": self.csrf}
        try:
            return json.load(self.web.open(Request(SITE + path, json.dumps(body).encode(), headers), timeout=20))
        except HTTPError as error:
            raise SystemExit(f"{error.code} {error.read().decode()}")

    def leave(self):
        self.web.open(SITE + "/logout", urlencode(dict(csrf_token=self.csrf)).encode(), timeout=20)


def sign_in():
    try:
        build_opener(ProxyHandler({})).open(SITE + "/api/game", timeout=20)
        raise SystemExit("The sign-in is off. Set AUTH_ENABLED=true in runtime.env and start the website again.")
    except HTTPError as error:
        if error.code != 401:
            raise SystemExit(f"The website answers with error {error.code}. Run check.py.")
    except OSError as error:
        raise SystemExit(f"The website at {SITE} does not answer. Run check.py. {error}")
    user = re.search(r"""^DASHBOARD_USERNAME=['"]?([^'"\n]+)""", (RUN / "runtime.env").read_text(), re.M).group(1)
    for name in ("first-login", "owner-login"):  # Some older copies have the second one.
        if (RUN / name).is_file():
            return Paper(user, (RUN / name).read_text().strip())
    try:
        open("/dev/tty").close()
    except OSError:
        raise SystemExit(f"There is no {RUN / 'first-login'}. The owner can run this in a terminal and type the password.")
    return Paper(user, getpass(f"Password for {user}: "))


if __name__ == "__main__":
    paper = sign_in()
    links = paper.page("/compare")
    for path in PAGES:
        if path in ("/compare/everything", "/compare/value") and f'"{path}"' not in links:
            continue  # An older version doesn't have it.
        paper.page(path)
        print("ok ", path)
    paper.leave()
PY
source ./shell.sh
pc config -q
pc config --services | sort | xargs echo "Services"
echo "Website port $(cat site-port)"
)
```

Expect eleven services: `collector comparisons discovery favorites lab maker price-history quiet recipe-tests site value`. The `collector` is the recorder, and `value` runs the [Cheap leaders](recipes.md#cheap-leaders). Versions up to `1c1fbbd` have no `value`, and versions up to `8c73ded` no `price-history` either.

### 4. Build it and make the sign-in

The first build downloads about 200 MB. Set the owner's time zone first, in the same shell. For example, `export PAPER_TIMEZONE=Europe/Paris`. Any [name from this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) works.

```bash
# step: build
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
umask 077
[ -s runtime.env ] || [ -n "${PAPER_TIMEZONE:-}" ] || { echo "Set the owner's time zone first, such as: export PAPER_TIMEZONE=Europe/Paris"; exit 1; }
pc build collector
docker image inspect "$PAPER_IMAGE" --format '{{.Id}}' > image-id
if [ -s runtime.env ]; then echo "This copy already has a sign-in. It was not changed."; exit 0; fi
docker run --rm --network none "$PAPER_IMAGE" python -c 'import sys, zoneinfo; zoneinfo.ZoneInfo(sys.argv[1])' "$PAPER_TIMEZONE" 2> /dev/null ||
  { echo "There is no time zone called $PAPER_TIMEZONE"; exit 1; }
openssl rand -hex 16 > first-login
HASH=$(docker run --rm -i --network none "$PAPER_IMAGE" python -m kalshi_btc_lab.cli hash-password --stdin < first-login)
SESSION=$(docker run --rm --network none "$PAPER_IMAGE" python -m kalshi_btc_lab.cli generate-secret)
cat > runtime.env <<EOF
EXECUTION_MODE=paper_readonly
KALSHI_SERIES_TICKER=KXBTC15M
DISPLAY_TIMEZONE=$PAPER_TIMEZONE
AUTH_ENABLED=true
DASHBOARD_USERNAME=researcher
DASHBOARD_PASSWORD_HASH='$HASH'
DASHBOARD_SESSION_SECRET='$SESSION'
COOKIE_SECURE=false
TRUSTED_PROXY_COUNT=0
DATA_DIR=/data
RESEARCH_DIR=/data/research/kalshi_research
HTTP_HOST=0.0.0.0
HTTP_PORT=8000
EOF
echo "The username is researcher. The password is in $RUN/first-login"
)
```

Don't print the password or paste it into a chat. Tell the owner where the file is. They can keep it in a password manager, [choose a new one](operations.md#change-the-password) and then delete the file.

### 5. Add the Kalshi key

Without a key the pages open, but the recorder gets only slow public prices. No recipe can use those, so nothing trades and no study fills. The key is only for reading prices. Paper has no way to place an order.

**The owner does this part.** An agent never needs to see the key.

1. Sign in at [kalshi.com](https://kalshi.com/account/profile), open **Profile Settings**, then **API Keys**, and create a key for this copy alone. Both kinds work, RSA and Ed25519. If the page offers a choice of access, choose read only.
2. Kalshi shows the private key once. Save it as `kalshi-key.txt`.
3. Put that file and the key ID in the copy's `private-feed` folder. An agent gives the owner these two commands with the real user, computer and folder filled in. `FOLDER` is the one from step 2. They run on the owner's own computer, in the folder that holds the file, in PowerShell too. The second one asks for the key ID. Run it only after the first has worked:

   ```bash
   scp kalshi-key.txt "USER@COMPUTER:FOLDER/private-feed/new-key.pem"
   ssh -t USER@COMPUTER 'read -rp ID: id; echo $id > "FOLDER/private-feed/new-key-id"'
   ```

   Does the owner work on the copy's own computer? Then this does the same:

   ```bash
   install -m 600 kalshi-key.txt "FOLDER/private-feed/new-key.pem" &&
     read -rp ID: id && echo "$id" > "FOLDER/private-feed/new-key-id"
   ```

Then switch it on. This first checks that the key can be read and used to sign. It sends nothing. If the key is no good, nothing changes.

```bash
# step: key
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
umask 077
exec 9> .lock
if ! flock -n 9; then echo "Another step is still running here. Wait until it has ended."; exit 1; fi
for file in new-key.pem new-key-id; do
  if [ ! -s "private-feed/$file" ]; then echo "Missing: $RUN/private-feed/$file"; exit 1; fi
done
KEY_ID=$(tr -d '[:space:]' < private-feed/new-key-id)
if ! [[ "$KEY_ID" =~ ^[A-Za-z0-9-]+$ ]]; then echo "private-feed/new-key-id must hold only the key ID"; exit 1; fi
# Every key has its own file with its ID in the name. So the running recorder keeps its pair, and the old key can come back.
now() { sed -n "s/^$1=//p" runtime.env | tr -d "\"'"; }
OLD_ID=$(now KALSHI_API_KEY_ID) OLD=private-feed/$(basename "$(now KALSHI_PRIVATE_KEY_PATH)")
if [ -n "$OLD_ID" ] && [ -f "$OLD" ] && [ ! -e "private-feed/key-$OLD_ID.pem" ]; then cp -p "$OLD" "private-feed/key-$OLD_ID.pem"; fi
if [ -e "private-feed/key-$KEY_ID.pem" ] && ! cmp -s private-feed/new-key.pem "private-feed/key-$KEY_ID.pem"; then
  echo "This copy already has a different file for that key ID. A new key has an ID of its own. Nothing was changed."; exit 1
fi
chmod 600 private-feed/new-key.pem private-feed/new-key-id
pc run --rm --no-deps -T -e "KALSHI_API_KEY_ID=$KEY_ID" -e KALSHI_PRIVATE_KEY_PATH=/run/market/new-key.pem collector python - <<'PY'
from kalshi_btc_lab.collectors.ws_adapter import sign_ws_handshake
from kalshi_btc_lab.config import LabConfig
c = LabConfig.from_env()
if not c.credentials_configured:
    raise SystemExit("The recorder cannot see the key file. Nothing was changed.")
try:
    sign_ws_handshake(api_key_id=c.kalshi_api_key_id, private_key_pem=c.kalshi_private_key_path.read_bytes(), ws_url=c.kalshi_ws_url)
except Exception as error:
    raise SystemExit(f"This file is not a usable private key. Nothing was changed. {type(error).__name__}")
print("The key can be used")
PY
mv private-feed/new-key.pem "private-feed/key-$KEY_ID.pem"
rm private-feed/new-key-id
grep -vE '^KALSHI_(API_KEY_ID|PRIVATE_KEY_PATH)=' runtime.env > runtime.env.new
printf 'KALSHI_API_KEY_ID=%s\nKALSHI_PRIVATE_KEY_PATH=/run/market/key-%s.pem\n' "$KEY_ID" "$KEY_ID" >> runtime.env.new
mv runtime.env.new runtime.env
echo "The recorder uses it from its next start"
)
```

No key yet? Skip this step and tell the owner what is missing. Come back to it later, then run step 6 again.

### 6. Start

```bash
# step: start
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
exec 9> .lock
if ! flock -n 9; then echo "Another step is still running here. Wait until it has ended."; exit 1; fi
EXTRA=()
if grep -qs -- '-analysts-' .running; then EXTRA=(--profile analysts); fi  # They ran before a backup that was cut off.
pc config -q
pc "${EXTRA[@]}" up -d --no-build --wait --wait-timeout 300
rm -f .running
pc ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'
)
```

Expect a line that says `healthy` for each of the eleven services. The ports must start with `127.0.0.1`, which means that only this computer can reach them. The copy starts again by itself after a reboot.

Does it stop with `is unhealthy`? Most often the computer was just too busy. Wait two minutes and run the block again. It starts only what is missing. If the same program fails again, [read its messages](operations.md#routine-checks-and-recovery).

### 7. Check that it records

Wait one minute, then run this. Use it again whenever you want to know how the copy is doing.

```bash
# step: check
python3 "${PAPER_PARENT:-$HOME/paper-work}/current/check.py"
```

`healthy` only means that a program runs. The lines that prove recording are **order book**, **Bitcoin index** and **games**.

| What you see | What to do |
|---|---|
| Order book and Bitcoin index `never recorded` or minutes old, with `HTTP 401` below | Kalshi refused the key. Check that the ID belongs to this key file and that the clock is in step. |
| Both `never recorded` or minutes old, and no connection problem | There is no key yet. Do step 5, then step 6. |
| Bitcoin index is fresh, order book is old | No game is open right now. Kalshi pauses trading at times. Check again after the next quarter hour. |
| Order book is fresh, Bitcoin index is not | The key may not cover the index. Ask the owner to check it with Kalshi. |
| `memory` is a problem | The recorder needs its 4 GB limit from step 3. With less, it runs out and restarts all day. |
| A program is `starting` or `unhealthy` right after a start | Wait two minutes and check again. |
| Something else | [Problems and fixes](operations.md#routine-checks-and-recovery) |

**Games.** A new game starts every quarter hour. The game in progress when you started does not count, so the proof is the next one. The check says when that game ends. Run it again three minutes after that. Until then it says `Good so far.` That means every part runs and only the proof is missing. When it says `Everything works.`, you are done.

The **Studies** lines matter only for updates. A study can go on only as long as its code stays the same.

Most games should be clean, but a few bad ones a day are normal. So the check looks at the last two hours and wants more than half of those games to be clean. The count for the last 24 hours starts near 0 on a new copy and needs a day to fill up.

**Pages.** This signs in with the saved password and opens every page once. It changes nothing.

```bash
# step: pages
python3 "${PAPER_PARENT:-$HOME/paper-work}/current/paper.py"
```

### 8. Open the pages

The pages are only on this computer. In a browser here, open `http://127.0.0.1:SITE_PORT/`, with the number from the `site-port` file.

From another computer, open a tunnel first and keep it running. Fill in that number, and your own name and address.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18416:127.0.0.1:SITE_PORT USER@COMPUTER
```

Then open `http://127.0.0.1:18416/` there. Either way, sign in as `researcher`. [What each page shows](dashboard.md).

**Give these pages a browser profile of their own,** or a private window. A browser sends its cookies to every port of `127.0.0.1`. In your normal profile, another program that you open there would get the key to this sign-in.

To open the pages from anywhere, put an HTTPS proxy in front of the site port. Never publish the port itself. See [HTTPS in front of a private copy](operations.md#https-in-front-of-a-private-copy).

### 9. Tell the owner

- The folder and the version.
- How to open the pages, with the tunnel command from step 8 filled in, the address and the username, and why they need a browser profile of their own.
- The result of the check, with how many games were clean.
- Where the first password is, and that they should change it.
- How long the disk will last.
- What is still missing, such as the key.

## What to expect

| When | What happens |
|---|---|
| First minute | Prices arrive. **My tests** shows the current game. |
| Next quarter hour | The 33 practice accounts can start to buy. Many games end with no purchase, because the recipes are picky. |
| 5 minutes before that game closes | **Five-minute favorites** makes its first decision. |
| About 3 minutes after it closes | **Games** says whether it was clean. |
| Up to about 5 minutes after it closes | Its prices and odds are in the [price history](price-history.md). |
| About 3¼ hours later | **Cheap leaders** makes its first decision. It needs the Bitcoin prices of the last hours first. Until then its page says so for every minute. |
| First day | **Compare** stays thin. Trades are rare. |
| First weeks | **Research** needs many clean games before it can say anything. "No advantage" is a normal answer. |

You can [test your own recipe](dashboard.md#test-a-recipe--testsnew) right away, in the browser or [from a script](script.md).

## Look after it

| Job | How |
|---|---|
| Every day | Run the check. Look at the clean games and the free disk space. |
| New version | [Update a copy](update.md) |
| Backup | [Backup and restore](operations.md#backup-and-restore) |
| New password | [Change the password](operations.md#change-the-password) |
| Other time zone | Change `DISPLAY_TIMEZONE` in `runtime.env`. Then load `shell.sh` and run `pc up -d --no-build --no-deps --wait site`. |
| AI analysts | [Set them up](analysts.md#provisioning-a-separate-instance), only if the owner wants them and pays for them |
| New Kalshi key | Steps 5, 6 and 7. The old key stays in `private-feed` as `key-ID.pem`. To go back, copy that file to `new-key.pem`, write its ID into `new-key-id` and repeat the steps. Once the new key works, delete the old file. |
| Stop | `source shell.sh` in the copy's folder, then `pc --profile analysts stop`. All data stays. |
| Start again | Step 6. If the AI analysts were on, also run `pc --profile analysts up -d --no-build --wait analysts`. |

Every restart of the recorder costs at least one game, so don't restart it without a reason. Never run two recorders on one data folder, and never delete a database to make a program start.
