# Launch an independent Practice lab

[Handbook](README.md) · [Research workflow](research.md) · [Operating and recovering the lab](operations.md)

This path builds the actual Practice image and starts nine services with an empty private data root. It exercises sign-in, a real test submission and the deterministic replay engine. **No exchange account, AI account, production data or real money is required.** A synthetic win proves a piece of arithmetic. It supplies no evidence about market performance.

For an ongoing study, read [Collecting new evidence](#collecting-new-evidence) before starting a **second fresh** instance. A networkless test has no new market tape. A REST-only instance still lacks the WebSocket receipts needed for most experiments.

## Before starting

Use Bash on a dedicated Linux host with Git, Python 3, OpenSSL, Docker Engine and recent Docker Compose with `--wait`, `env_file.required` and `!reset` support. Use a trusted Docker daemon on that host. The commands assume the shell user and group are 1000, matching the image. Have the host administrator prepare ownership if different. Leave space for the build, the database, raw receipts and backups. The build fetches the base image and locked packages. The nine running containers below have no external network. Host setup and release procedures for the public deployment are [separate](../../deploy/proxmox-vm/README.md).

Choose a private parent directory. The default is `$HOME/paper-work`. On a managed host, verify the host, read its local testing rules and set `PAPER_PARENT` to the approved isolated directory. Use only synthetic inputs in shared test environments. Keep this shell throughout. Do not run these commands in a production checkout. Never run a public bootstrap installer to launch a test.

### 1. Take a clean snapshot

```bash
# step: workspace
set -euo pipefail
umask 077
test "$(id -u):$(id -g)" = 1000:1000
PARENT=${PAPER_PARENT:-$HOME/paper-work}
mkdir -p "$PARENT"
PARENT=$(realpath "$PARENT")
test -d "$PARENT"
test "$(docker context inspect "$(docker context show)" --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock
docker info --format 'Docker host {{.Name}}'
docker compose version
RUN=$(mktemp -d "$PARENT/apex-paper-XXXXXXXX")
PROJECT=$(basename "$RUN" | tr '[:upper:]' '[:lower:]')
printf 'Workspace %s\nProject %s\n' "$RUN" "$PROJECT"
cd "$RUN"
git clone --depth 1 --filter=blob:none --no-checkout --branch main \
  https://github.com/Seckcey/btc_odds.git source
git -C source rev-parse HEAD > revision
mkdir app
git -C source -c core.autocrlf=false archive HEAD \
  Dockerfile .dockerignore requirements.lock.txt pyproject.toml compose.yaml \
  .env.example src tests deploy/proxmox-vm/analyst_setup.py | tar -x -C app
cat revision
```

Record the printed directory, project and full commit in your private research log. The archive exports only the files needed to build and test Practice. If reproducing a published experiment, first fetch its recorded commit into the clean clone and substitute that verified SHA for `HEAD` in **both** the revision and archive commands. Do not use someone else's working tree or reuse a runtime folder.

### 2. Scope every shared resource

The base manifest pins `name`, `container_name` and the image tag. Changing only the port or only `-p` can still replace another researcher's container or image. The following files live beside the export. Even the optional analyst directory points inside this instance.

```bash
# step: scope
cd "$RUN"
export KALSHI_DATA_ROOT="$RUN/data" KALSHI_RESEARCH_ROOT="$RUN/research"
export KALSHI_ENV_FILE="$RUN/runtime.env" KALSHI_ANALYST_SETUP="$RUN/analyst-setup"
export KALSHI_BIND_ADDR=127.0.0.1:14415
export PAPER_IMAGE="$PROJECT:$(cut -c1-12 revision)"
unset COMPOSE_PROFILES COMPOSE_FILE COMPOSE_PROJECT_NAME
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
test -z "$(docker ps -aq --filter "name=^/${PROJECT}-collector$")"
if docker image inspect "$PAPER_IMAGE" >/dev/null 2>&1; then exit 1; fi
mkdir -p data/{raw,state,parquet,logs,quiet/prices,quiet-comparisons/report,maker/report}
mkdir -p data/{lab/report,lab/inbox,discovery/report,favorites/report,analysts/control,analysts/worker/report}
mkdir -p data/{site,recipe-tests/report,recipe-tests/inbox}
mkdir research analyst-setup
touch runtime.env
cat > own.yaml <<EOF
services:
  collector:
    image: "$PAPER_IMAGE"
    container_name: "$PROJECT-collector"
  quiet: {image: "$PAPER_IMAGE"}
  comparisons: {image: "$PAPER_IMAGE"}
  lab: {image: "$PAPER_IMAGE"}
  maker: {image: "$PAPER_IMAGE"}
  discovery: {image: "$PAPER_IMAGE"}
  favorites: {image: "$PAPER_IMAGE"}
  recipe-tests: {image: "$PAPER_IMAGE"}
  site: {image: "$PAPER_IMAGE"}
  analysts: {image: "$PAPER_IMAGE"}
EOF
cat > offline.yaml <<'EOF'
services:
  collector:
    network_mode: none
    ports: !reset []
  site:
    network_mode: none
    ports: !reset []
EOF
pc() {
  docker compose --env-file /dev/null -p "$PROJECT" \
    -f "$RUN/app/compose.yaml" -f "$RUN/own.yaml" -f "$RUN/offline.yaml" "$@"
}
pc config -q
pc config --services
pc build collector
docker image inspect "$PAPER_IMAGE" --format '{{.Id}}' > image-id
```

Expect `collector`, `quiet`, `comparisons`, `lab`, `maker`, `discovery`, `favorites`, `recipe-tests` and `site`. Only `collector` defines a build. The others use that exact image. The optional analyst profile is absent. Avoid printing expanded Compose configuration once credentials exist.

### 3. Create the local owner and start

Use a random disposable login for this isolated rehearsal. The plaintext file exists for the smoke test only. For a real installation use the [private interactive method](operations.md#owner-access) instead. The quotes around the hash protect dollar signs from Compose expansion.

```bash
# step: start
cd "$RUN"
openssl rand -hex 24 > rehearsal-login
HASH=$(docker run --rm -i --network none "$PAPER_IMAGE" \
  python -m kalshi_btc_lab.cli hash-password --stdin < rehearsal-login)
SESSION=$(docker run --rm --network none "$PAPER_IMAGE" \
  python -m kalshi_btc_lab.cli generate-secret)
cat > runtime.env <<EOF
EXECUTION_MODE=paper_readonly
KALSHI_SERIES_TICKER=KXBTC15M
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
unset HASH SESSION
chmod 600 runtime.env rehearsal-login
pc config -q
pc up -d --no-build --wait --wait-timeout 180 collector quiet comparisons lab maker discovery favorites recipe-tests site
pc ps
test "$(pc ps -q | wc -l)" -eq 9
for id in $(pc ps -q); do
  test "$(docker inspect -f '{{.Image}}' "$id")" = "$(cat image-id)"
  test "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$id")" = none
  test "$(docker inspect -f '{{.State.Health.Status}}' "$id")" = healthy
done
```

Expect **nine healthy services and no published ports**. The collector's connection errors are expected in this rehearsal. Health means the process can publish or answer. It cannot establish that a recording is usable. The dashboard listens on the container's internal loopback as well as its internal interfaces. Its cookie setting here is for isolated HTTP. Use secure cookies with HTTPS.

### 4. Sign in and prove the controls work

Run once on this **new, disposable, offline** instance. This sends one practice plan and an early finish. It leaves a saved test. Keep all output local and omit credentials, cookies and form tokens from reports.

```bash
# step: smoke
cd "$RUN"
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
pc exec -T site python -c "$(cat rehearsal.py)" < rehearsal-login
```

Expect 37 solo accounts plus two wallet slots, a version digest, a 24-character run identifier and a finish boundary. Queuing returns 202. The worker picks up the request asynchronously. A scheduled test cancels at its start. If the first round has begun, it ends after that round and waits for any settlements. An early finish has no winner. Never replay a POST after a timeout without checking the run list.

### 5. Run a reproducible first experiment

This small experiment asks whether an arriving order can partially fill, consume the cap and leave a later slot unable to trade. Use an entirely separate container without any runtime mounts. It uses the repository's synthetic market fixture and tests the actual simulator. The fixture's private Python interface is pinned to the checkout. Recheck it on upgrades.

```bash
# step: replay
cd "$RUN"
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
```

In the pinned example the normal fill is 2 contracts, the fee is $0.010400 and net is +$0.1496. The stress copy fills 7 because it arrives later at a different book. Slower execution can improve an individual fill. The tape supplies only two contracts at the normal arrival time. A partial fill and cancellation, a second slot limited by the round cap and a different stressed quantity should appear together. Read [the fixture and assertions](../../tests/test_discovery.py) before changing any parameter. The two slots in this fixture are deliberately different from the manual plan above. A test failure or a gap is an investigation, never proof of a loss or profit.

Run [the eight-case depth study](first-study.md) now to reproduce a complete small investigation, including its losing outcomes, before you stop. It is also safe to run later with the same image and shell variables.

### 6. Stop and preserve

```bash
# step: stop
cd "$RUN"
pc down
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
sha256sum -c evidence.sha256
```

This leaves the private data directory, credentials, project manifests, evidence and unique image in place. Protect the directory. Remove a disposable copy only after checking ownership, resolving the exact path and keeping the approved evidence. Never prune a shared daemon. For an ongoing private study use [backup and restore](operations.md#backup-and-restore).

## Collecting new evidence

Use a dedicated research host and a new project for **authorized** ongoing collection. Keep the shared synthetic development environment offline. There are three different inputs.

| Source | What becomes possible | What stays unknown |
|---|---|---|
| Offline fixture above | Repeatable smoke test, replay and stress checks | Market profitability and actual fill probability |
| Public HTTPS REST | Current market metadata, settled results, public books and trades as available | Full receipt order, continuous depth and authenticated BRTI |
| Authorized Practice WebSocket plus REST | Continuous book and trade observations and BRTI when entitled, plus official results | Queue priority, private fills, unobserved liquidity and future outcomes |

Run steps 1 and 2 in a fresh directory. Replace the function after step 2 with the version below, leaving out the offline overlay **only for this new project**. The version below picks two unused host loopback ports. Ask the operator to provide a new private [runtime file](operations.md#owner-access) and, for WebSocket research, a dedicated read-only feed credential. Use the container's path for the key. Never copy a production environment or a Live account key. Public REST alone is a useful wiring check. Treat absent WebSocket evidence as missing.

```bash
# step: connected-definition
# Two free ports at once, so they can never be the same one. The first is the recorder's, the second is the website's.
read -r PORT SITE_PORT < <(python3 -c 'import socket; a,b=socket.socket(),socket.socket(); a.bind(("127.0.0.1",0)); b.bind(("127.0.0.1",0)); print(a.getsockname()[1],b.getsockname()[1])')
export KALSHI_BIND_ADDR="127.0.0.1:$PORT" KALSHI_SITE_BIND_ADDR="127.0.0.1:$SITE_PORT"
printf '%s\n' "$PORT" > "$RUN/port"
printf '%s\n' "$SITE_PORT" > "$RUN/site-port"
pc() {
  docker compose --env-file /dev/null -p "$PROJECT" \
    -f "$RUN/app/compose.yaml" -f "$RUN/own.yaml" "$@"
}
```

For an authorized key, add the following to the **existing collector mapping** in `own.yaml`, alongside `image` and `container_name`. Put the owner-supplied file outside the checkout and build context, readable by UID 1000. The other workers have no use for it.

```yaml
    volumes:
      - ./../private-feed/reader.pem:/run/market/reader.pem:ro
```

Compose resolves this relative path from the first manifest in `$RUN/app`. The file is therefore `$RUN/private-feed/reader.pem`. Set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH=/run/market/reader.pem` in the private runtime file. For REST only omit this mount and leave both variables empty.

```bash
# step: connected-start
test -s "$KALSHI_ENV_FILE"
pc config -q
pc up -d --no-build --wait --wait-timeout 180 collector quiet comparisons lab maker discovery favorites recipe-tests site
pc ps
pc port site 8000
```

Expect only `127.0.0.1` on the website's port. If another process claimed the port in the meantime, choose a new one and record it. From the operator's computer forward a free local port to the website's port, for example `ssh -N -L 127.0.0.1:18415:127.0.0.1:SITE_PORT user@research-host` after replacing both placeholders. Open `http://127.0.0.1:18415/` using a separate browser profile. Cookies are scoped to a host, so separate ports alone do not isolate sessions. Use TLS and secure cookies on any public installation.

Check **Settings → System check** for a fresh recorder and fresh Up and Down prices. Then check **Games** for closed rounds that failed. Wait for shared clean observations, record the warm-up period and [register the experiment](research.md). The statistics worker automatically begins screening history. A new instance needs time to build its own tape. A manual Fair test is a separate choice. Never import a result summary as raw evidence.

To reopen a shell, restore `RUN` to the exact recorded absolute path, `cd "$RUN"`, set `PROJECT=$(basename "$RUN" | tr '[:upper:]' '[:lower:]')`, restore the exports and unset command from step 2, then redefine only the appropriate `pc` function. For connected mode also restore `export KALSHI_BIND_ADDR="127.0.0.1:$(cat port)" KALSHI_SITE_BIND_ADDR="127.0.0.1:$(cat site-port)"`. Check `pc ps`, `revision` and `image-id` before any change. Do not rerun directory creation, login generation or the rehearsal plan on an existing study.
