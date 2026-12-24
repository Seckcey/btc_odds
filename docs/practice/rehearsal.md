# Try it offline

[Start page for AI agents](../../AGENTS.md) · [Run your own copy](launch.md) · [Research workflow](research.md) · [Handbook](README.md)

This starts a throwaway copy with **no network, no Kalshi account and no real prices**. Use it to see that everything starts, to try the controls, or to test an idea on invented data. It cannot record games. For that, [run your own copy](launch.md).

A win on invented data proves a piece of arithmetic. It says nothing about the market.

## Make the copy

Keep it away from a real copy by giving it another parent folder. Set this in every shell, before every block on this page and in the launch guide:

```bash
export PAPER_PARENT="$HOME/paper-rehearsal"
```

Then run steps [1 to 4 of the launch guide](launch.md#1-check-the-computer): check the computer, get the code, settings, and build. Less disk space is fine here. Skip the Kalshi key.

To repeat a published experiment, use its own version. Run `export PAPER_VERSION=` with the full commit, 40 characters, before the step that gets the code. This works for versions from `000e71e` on. For an older one, follow the launch guide of that version.

### 1. Start without a network

```bash
# step: rehearsal-start
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
if grep -q '^KALSHI_API_KEY_ID=.' runtime.env; then echo "This copy has a Kalshi key. Use a new one."; exit 1; fi
cat > rehearsal.yaml <<'EOF'
services:
  collector:
    network_mode: none
    ports: !reset []
  site:
    network_mode: none
    ports: !reset []
EOF
pc config -q
pc up -d --no-build --wait --wait-timeout 300
pc ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'
test "$(pc ps -q | wc -l)" -eq "$(pc config --services | wc -l)"
for id in $(pc ps -q); do
  test "$(docker inspect -f '{{.Image}}' "$id")" = "$(cat image-id)"
  test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$id")" = none
  test "$(docker inspect -f '{{.State.Health.Status}}' "$id")" = healthy
done
echo "$(pc ps -q | wc -l) healthy services, no network, no open ports"
)
```

The recorder keeps trying to connect and reports errors. That is expected here. `check.py` shows problems with the sign-in and the prices, because there is no port and there are no prices.

### 2. Prove that the controls work

Run this once, and only on a throwaway copy. It signs in, checks that a request without the page's token is refused, starts a [Fair test](dashboard.md#fair-test) and stops it again.

```bash
# step: smoke
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
test -f rehearsal.yaml
cat > rehearsal.py <<'PY'
import re, sys, time
import httpx

def token(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False,
                  follow_redirects=True, timeout=10) as c:
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/api/practice/research").status_code == 401
    login = c.get("/login")
    page = c.post("/login", data={"username": "researcher",
        "password": sys.stdin.read().strip(), "csrf_token": token(login.text)})
    page.raise_for_status()
    assert page.url.path == "/"
    csrf = token(page.text)
    headers = {"X-Practice-CSRF": csrf}
    def get(path):
        return c.get("/api/practice" + path).raise_for_status().json()
    assert len(get("")["accounts"]) == 5
    comparison = get("/comparisons")
    assert len(comparison["accounts"]) == 25 and len(comparison["execution"]) == 7
    assert len(get("/lab/status")["catalog"]) == 37
    assert len(get("/analysts")["models"]) == 6
    assert not get("/analysts")["online"]
    favorites = get("/favorites")
    assert favorites["mode"] == "paper" and len(favorites["recipes"]) == 20 and favorites["forward"]["online"]
    for path in ("/research", "/maker"):
        assert isinstance(get(path), dict)
    endpoint = "/api/practice/lab"
    plan = dict(budget="100.00", size=7, cap="7.00", days=7,
        baseline="settle", challenger="lower_settle",
        slots=[dict(key="settle", cash="50.00", size=7),
               dict(key="lower_settle", cash="50.00", size=7)])
    assert c.post(endpoint, json=plan).status_code == 403
    res = c.post(endpoint, json=plan, headers=headers)
    assert res.status_code == 202, res.status_code
    run = res.json()["id"]
    assert c.post(endpoint, json=plan, headers=headers).status_code == 409
    def wait_for(check):
        for _ in range(60):
            status = get("/lab/status")
            if status["id"] == run and check(status):
                return status
            time.sleep(1)
        raise RuntimeError("Check the lab worker, report permissions and rules digest")
    state = wait_for(lambda s: len(s.get("current", {})) == 39)
    done = c.post(endpoint, json={"finish": run}, headers=headers)
    assert done.status_code == 202
    print("Version", state["rules"], "accounts", len(state["current"]))
    print("Practice test", run, "finish boundary", done.json()["end"])
    c.post("/logout", data={"csrf_token": csrf}).raise_for_status()
    assert c.get("/api/practice/lab/status").status_code == 401
PY
pc exec -T site python -c "$(cat rehearsal.py)" < first-login
)
```

Expect a rules code, 39 accounts (37 recipe copies and two shared slots), the test's ID and its end. A test that has not begun is cancelled. If the first game has begun, the test ends after that game. A test that ends early never has a winner. After a timeout, look at the list of tests before you send anything twice.

### 3. Run a first experiment

This asks whether an order can fill in part, use up the game's spending limit and leave the next slot with nothing. It runs the real simulator on the repository's invented market, in a container of its own.

```bash
# step: replay
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=256m \
  -e PYTHONPATH=/app/src:/app/tests -i "$PAPER_IMAGE" python - <<'PY' | tee synthetic.json
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from test_discovery import root, design, execution, PLAN, OPEN, M
with TemporaryDirectory() as tmp:
    inputs = root.__wrapped__(Path(tmp))
    specs = design.scenarios(PLAN, OPEN, OPEN, {})
    r = execution.replay(inputs, M, specs, lambda: None)
    a, b = r["results"]["100"]["events"]
    stress = r["results"]["stress"]["events"][0]
    assert a["partial"] and a["cancelled"] and float(a["qty"]) == 2
    assert b["state"] == "cap" and stress["qty"] != a["qty"]
    print(json.dumps(dict(synthetic=True, plan=PLAN, filled=a["qty"],
          fee=a["fee"], net=a["net"], next_slot=b["state"],
          stress_filled=stress["qty"]), indent=2, default=str))
PY
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=256m \
  "$PAPER_IMAGE" python -m pytest -q -p no:cacheprovider \
  tests/test_discovery.py::test_replay_and_stress \
  tests/test_discovery.py::test_recover_before_commit_and_no_duplicate \
  tests/test_discovery.py::test_no_peeking_or_counting_missing_rounds
sha256sum revision image-id synthetic.json > evidence.sha256
sha256sum -c evidence.sha256
)
```

The normal order fills 2 contracts, pays a $0.010400 fee and nets +$0.1496. The stress copy fills 7, because it arrives later at a different order book. Slower orders can sometimes do better. A partial fill, a second slot stopped by the limit and a different stressed quantity should all appear together. Read [the fixture and its checks](../../tests/test_discovery.py) before you change a number. A failed check means that something needs a look. It never proves a loss or a profit.

Next, run [the eight-case depth study](first-study.md). It is a complete small investigation, including the cases that lose.

### 4. Stop

```bash
# step: rehearsal-stop
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
pc down
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
echo "Stopped. The files are still in $RUN"
)
```

The folder and its image stay. When you no longer need them, check that `$RUN` is the rehearsal's folder, then remove that folder, the `current` link and the image named in `$PAPER_IMAGE`. Never use a Docker command that cleans up everything on a shared computer.
