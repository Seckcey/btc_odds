# Verify and maintain Practice

[Handbook](README.md) · [Run your own copy](launch.md) · [Data and recovery](operations.md)

## Which checks to run

| Question | Evidence |
|---|---|
| Did I get the intended source and image? | Record the full Git commit, image ID, overlay files and service image identities from the [install guide](launch.md#2-get-the-code). A tag or branch name alone can move. |
| Does a clean install work? | Run the [offline rehearsal](rehearsal.md). It signs in, runs a [Fair test](rehearsal.md#2-prove-that-the-controls-work), reproduces the [fixture](rehearsal.md#3-run-a-first-experiment) and checks the saved hashes. |
| Do the engines still behave as expected? | Run the Practice suite below, including the discovery, analyst, order, fee, account, API and recovery tests. |
| Can the browser complete the task? | Use the signed-in synthetic fixtures and Chromium/WebKit checks below. Also inspect keyboard use, selected state, wrapping, zoom and narrow layouts. |
| Can I recover my experiment? | Verify the [backup and restore](operations.md#backup-and-restore), snapshot replay and saved ledger identities before a release. |
| Did GitHub verify my exact revision? | Inspect both the pull request run and the default-branch run. The [workflow](../../.github/workflows/ci.yml) also tests a separate application and validates Compose manifests. Those checks do not deploy an image. |
| Is the connected system collecting useful evidence? | Verify the authorized source, sample times, fees, shared complete rounds and settlement joins. Synthetic tests cannot answer this question. |

## Full Practice suite

Use an [offline copy](rehearsal.md), never one that records. The [image](../../Dockerfile) contains Python 3.12, the locked packages, `src` and `tests`. The setup wizard under `deploy` and both Compose manifests live outside the image. Mount them read-only to test setup and verify that the collector and research service see the intended folders. `apex_live` lives outside the image too, and a test that needs Live fails without it instead of skipping. `live_match` plays the same prices through Live's own reader and rules and through a recipe test. `live_reader` plays a game to Live's price reader while the recorder's database gives errors. Run the suite on a separate computer, never on the production server. JavaScript arithmetic tests need Node on the container PATH. Before the command, set `NODEBIN` to the absolute path of a trusted Linux Node executable compatible with the image and CPU. The binary must be self-contained apart from libraries in the Python image. Verify its origin and version. A distro wrapper that needs a separate host `libnode` will fail. No dashboard, API key or live data is required.

```bash
# step: suite
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
test -x "$NODEBIN"
# The launch export leaves out what only the tests need.
git -C "$RUN/source" -c core.autocrlf=false archive "$(cat "$RUN/revision")" deploy apex_live | tar -x -C "$RUN/app"
test -f "$RUN/app/deploy/proxmox-vm/analyst_setup.py"
test -f "$RUN/app/apex_live/reader.py"
test -f "$RUN/app/compose.yaml"
test -f "$RUN/app/deploy/proxmox-vm/compose.public.yaml"
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=800m \
  --memory 2400m --cpus 2 --pids-limit 240 \
  -v "$NODEBIN:/usr/local/bin/node:ro" -v "$RUN/app/deploy:/app/deploy:ro" \
  -v "$RUN/app/apex_live:/app/apex_live:ro" -e PYTHONPATH=/app/src:/app \
  -v "$RUN/app/compose.yaml:/app/compose.yaml:ro" \
  "$PAPER_IMAGE" python -m pytest -q -rs -p no:cacheprovider --disable-warnings tests \
  | tee "$RUN/practice-tests.log"
)
```

Compare the exit status and final summary with GitHub's own run of the same commit. At [26088f6](https://github.com/Seckcey/btc_odds/commit/26088f6), that run passed 1,696 tests and skipped 11, with Apex Live's own tests included. The full import is always skipped, because the large historical archives are not in Git. The archive path is a separate qualification. The public repository is sufficient for the synthetic experiment. Do not create an empty file to defeat the skip. If a test fails, keep its exact name, revision, exit code and sanitized trace. Reproduce the single failure with the same environment before expanding the run.

## Browser fixtures

Use a trusted, prebuilt Linux browser image with Node, the `playwright` module on the Node resolution path and matching Chromium and WebKit executables and OS libraries. Set `BROWSER_IMAGE` to its local pinned tag or digest. Verify `node -e "require('playwright')"` inside that image. Browser downloads must already be complete. These checks run on synthetic localhost fixtures with no published ports. The browser shares **only** its temporary fixture's network namespace. The tests may save synthetic artifacts to a new private output directory. Run with the isolated machine's normal Docker permissions.

- `analysts_preview.py` uses ports 8108 and 8109 for an authenticated owner and a sign-in-disabled demonstration. It supplies fake providers, briefings, Settings and rating cases.
- `lab_preview.py` serves the lab, research and favorites scripts at 8107. The fee test has its own `maker_preview.py` on 8107. Use separate namespaces or run them one at a time.
- `site_demo.py` runs the whole new site at 8110 with the real recipe tests, website and analyst worker on invented prices. Sign in as `tester` with `sample-only-password`. `site_browser.cjs` checks it. See [the Paper site](#check-the-paper-site).
- Each fixture is removed by its own container ID. A failure should leave the earlier research instance unchanged.

```bash
# step: browser
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
docker image inspect "$BROWSER_IMAGE" --format '{{.Id}}'
preview_check() (
  set -euo pipefail
  local test_name="$1" engine="$2" fixture="$1" port=8107
  case "$test_name" in
    research|favorites) fixture=lab ;;
    analysts) port=8108 ;;
    maker|lab) ;;
    *) exit 2 ;;
  esac
  local name="$PROJECT-qa-$test_name-$engine" cid
  cid=$(docker run -d --network none --read-only --tmpfs /tmp:rw,nosuid,size=512m \
    --name "$name" --memory 1024m --cpus 1 --pids-limit 96 \
    "$PAPER_IMAGE" python -u "tests/${fixture}_preview.py")
  trap 'docker container rm -f "$cid" >/dev/null' EXIT
  for n in $(seq 1 40); do
    if docker exec "$cid" python -c \
      "import socket; socket.create_connection(('127.0.0.1',$port),2).close()" 2>/dev/null
    then break; fi
    test "$n" -lt 40 || exit 1
    sleep 1
  done
  local out
  out=$(mktemp -d "$RUN/$test_name-$engine-XXXXXXXX")
  docker run --rm --name "$name-browser" --network "container:$cid" \
    --shm-size 512m --memory 1800m --cpus 2 --pids-limit 320 \
    -v "$RUN/app/tests:/tests:ro" -v "$out:/out" --entrypoint node "$BROWSER_IMAGE" \
    "/tests/${test_name}_browser.cjs" "$engine"
)
for fixture in analysts lab research favorites; do
  for engine in chromium webkit; do preview_check "$fixture" "$engine"; done
done
preview_check maker chromium
)
```

### Check the Paper site

This opens every page in both browsers, sizes and looks. Then it does what a first-time visitor would: follow an old bookmark, start and cancel a test by keyboard, read a result, find a failed game, flip an analyst switch, open a saved Fair test and sort the whole list. Pictures land in the output folder.

```bash
# step: site
(
set -euo pipefail
source "${PAPER_PARENT:-$HOME/paper-rehearsal}/current/shell.sh"
site_check() (
  set -euo pipefail
  local name="$PROJECT-qa-site" cid out
  out=$(mktemp -d "$RUN/site-XXXXXXXX")
  cid=$(docker run -d --network none --read-only --tmpfs /tmp:rw,nosuid,size=1g \
    --name "$name" --memory 1500m --cpus 2 --pids-limit 128 -e PYTHONPATH=/app/src:/app/tests:/app \
    "$PAPER_IMAGE" python -u tests/site_demo.py /tmp/demo)
  trap 'docker container rm -f "$cid" >/dev/null' EXIT
  for n in $(seq 1 120); do
    docker logs "$cid" 2>&1 | grep 'Serving the Paper' > /dev/null && break
    test "$n" -lt 120 || exit 1
    sleep 1
  done
  look() {
    docker run --rm --network "container:$cid" --shm-size 512m --memory 1800m --cpus 2 --pids-limit 320 \
      -v "$RUN/app/tests:/tests:ro" -v "$out:/out" --entrypoint node "$BROWSER_IMAGE" /tests/site_browser.cjs "$@"
  }
  for engine in chromium webkit; do
    for size in desktop phone; do
      look "$engine" pages "$size" light
      look "$engine" pages "$size" dark
      look "$engine" tasks "$size"
    done
  done
)
site_check
)
```

`site_load.py` checks the load. It plays a made-up game as big as a real busy one, about 605,000 price messages, at real speed. Compare the quote age and pauses with and without `value`, `recipe-tests`, `site` and visitors. For [cheap leaders](dashboard.md#cheap-leaders) it also shows how long after the end of its minute a decision could be read. Run it only on an isolated host.

`price_history_load.py` does the same for [price history](price-history.md). `measure` writes finished games of that size and prints the time, memory and disk space for each one. `beside` compares the age of the recorder's quotes with and without the program at work.

For a manual check, verify sign-in, Settings, pause/resume and an individual saved selection, stale-window behavior, the Research view, no disclosure before rating, a Fair test start/finish and the **Buy now or wait** page. Exercise only disposable data. Record browser versions, viewport, unexpected console messages and observed failures separately. A mobile-width screenshot does not establish keyboard or screen-reader behavior.

## Where to change or investigate behavior

Paths in this table are relative to [the Practice package](../../src/kalshi_btc_lab/). Test names are file suffixes in [tests](../../tests/) after `test_` and before `.py`. Each row gives an entry point and the most relevant checks.

| Responsibility | Source | Tests |
|---|---|---|
| Process startup, limits, configuration and CLI | [cli.py](../../src/kalshi_btc_lab/cli.py), `config.py`, `time_utils.py` | `importer_and_api`, `auth_and_security` |
| Scheduled REST collection, [changing games](quote-coverage.md), WebSocket sequencing, restart and tape | [collectors/](../../src/kalshi_btc_lab/collectors/), `orderbook.py`, `models.py` | `feed_rotation`, `orderbook_and_guards`, `quiet_feed`, `ws_replay_and_diagnostics` |
| Closed-round coverage and failure explanations | [feed_quality.py](../../src/kalshi_btc_lab/feed_quality.py), [discovery/source.py](../../src/kalshi_btc_lab/discovery/source.py) and [research.js](../../src/kalshi_btc_lab/static/research.js) | `feed_quality`, `discovery`, Research browser fixture |
| Storage, export manifests and import validation | [storage.py](../../src/kalshi_btc_lab/storage.py), [collector archive cleanup](../../src/kalshi_btc_lab/collectors/archive_store.py), `analytics.py`, `importer.py` | `collector_archive`, `storage_scaling`, `importer_and_api` |
| Price grids, fees, broker reservations and outcomes | [economics.py](../../src/kalshi_btc_lab/economics.py), `paper_broker.py` | `economics_and_targets`, `replay_and_paper_broker` |
| Original paper engine, final-minute policy, features and latches | [coordinator.py](../../src/kalshi_btc_lab/coordinator.py), `fair_value.py`, `features.py` | `coordinator`, `p0_hardening_and_exp004_fair_value` |
| Historical simulated outcomes, walk-forward analysis and diagnostics | [ws_replay.py](../../src/kalshi_btc_lab/ws_replay.py), `replay.py`, `walk_forward.py` | `ws_replay_and_diagnostics`, `walk_forward_and_selective_policy` |
| The four accounts for calm prices | [quiet.py](../../src/kalshi_btc_lab/quiet.py), `quiet_worker.py`, `quiet_trials.py`, `quiet_trial_worker.py`, `practice_health.py` | `quiet`, `quiet_feed`, `quiet_trials` |
| Fair test registration, slots, outcomes, reporting | [lab_plan.py](../../src/kalshi_btc_lab/lab_plan.py), `lab_accounts.py`, `lab_worker.py`, `lab_results.py`, `lab_view.py` | `lab` |
| How `quiet`, `comparisons`, `lab` and `recipe-tests` start, and the second look after a false SQLite error | [start_reader.py](../../src/kalshi_btc_lab/start_reader.py). No study's code covers this file, so ask the owner before a change to it reaches a running study. Apex Live's price reader asks again through it too, and there a change reaches real money. Recipe tests must ask again the same way as Live. | `start_reader`, `live_reader` |
| Maker queue assumptions and fee experiment | [maker.py](../../src/kalshi_btc_lab/maker.py), `maker_tape.py`, `maker_worker.py` | `maker`, `maker_tape`, `maker_worker` |
| Statistical research and recovery | [discovery/](../../src/kalshi_btc_lab/discovery/) contains `design`, `source`, `execution`, `queue`, `selection`, `evidence`, `brief` and `worker` | `discovery` |
| Five-Minute Favorites rules, wallets, replay, live test, reports and page | [favorites/](../../src/kalshi_btc_lab/favorites/) contains `recipes`, `rules`, `source`, `execution`, `ledger`, `history`, `forward`, `worker`, `report`, `api`, `evidence` and `page`, with [favorites.js](../../src/kalshi_btc_lab/static/favorites.js). `rules` also freezes shared broker, fee, order book and reader code | `favorites`, `favorites_worker`, `favorites_page`, Favorites browser fixture |
| Cheap leaders: estimate, reasons, recipes, wallets, live decisions and reports | [value/](../../src/kalshi_btc_lab/value/) contains `model`, `facts`, `recipes`, `watch`, `execution`, `ledger`, `forward`, `worker`, `report`, `words` and `rules`. Apex Live reads `report/now.json` and uses the same `recipes` and `words`. | `value`, `value_worker`, `live_match`, Paper site browser check |
| Analyst setup, provider calls, costs and scheduling | [analysts/](../../src/kalshi_btc_lab/analysts/) contains `catalog`, `provision`, `providers`, `engine` and `worker`. The [interactive wizard](../../deploy/proxmox-vm/analyst_setup.py) targets the dedicated public host. | `analysts_activation`, `analysts` |
| AI input restrictions, proposals, blind feedback and controls | `analysts/facts.py`, `findings.py`, `ideas.py`, `scores.py`, `control.py`, `routes.py` and `page.py` in the same package | `analysts_rules`, `analysts_publisher`, `analysts` |
| The five Paper pages, their words, numbers and buttons | [site/](../../src/kalshi_btc_lab/site/) contains `app`, `data`, `views`, `words`, `plain` and `serve`. Shared addresses are in `practice_api.py` and `http_common.py`. | `site`, Paper site browser check |
| Your own recipe tests, the current game and comparison totals | [recipe_tests/](../../src/kalshi_btc_lab/recipe_tests/) contains `plan`, `engine`, `game`, `worker` and `compare` | `recipe_tests`, `recipe_reports`, `live_match`, `beside_fair_test` |
| Price history of finished games | [price_history/](../../src/kalshi_btc_lab/price_history/) contains `layout`, `recordings`, `game`, `store`, `worker` and `show`. It reads the recordings and changes no study. | `price_history` |
| What the guides' own blocks and helpers decide | [launch.md](launch.md), [update.md](update.md) and [operations.md](operations.md) | `guides`. Only in a full checkout, because the image has no guides |
| The server's `kalshi-lab` command | [kalshi-lab](../../deploy/proxmox-vm/kalshi-lab) | `server_helper` |
| The recorder's old pages | [web.py](../../src/kalshi_btc_lab/web.py), `auth.py`, `round_view.py` and [static assets](../../src/kalshi_btc_lab/static/) | `auth_and_security`, `round_view`, `importer_and_api`, browser fixtures |

### Maintaining a reproducible history

Preserve the old recipe and protocol identifiers when they describe historical results. Record a new version for changed assumptions. Check that the dashboard can read old run files, compare only compatible cohorts and preserve each setting across recreation. Test late and missing facts, just-below and just-above thresholds, reversed outcomes, a partially filled order, an interrupted write and an unknown charge. Keep fixtures synthetic. Update the affected chapter, examples and expected outputs in the same review. Explain any change to a reference digest.
