# Use a copy from a script

[Start page for AI agents](../../AGENTS.md) · [Every page](dashboard.md) · [Recipe keys](recipes.md) · [All settings and addresses](interfaces.md)

This page is for an agent or a script on the computer where the copy runs. Reading results needs no sign-in. Starting and stopping a test goes through the website. For that, `paper.py` in the copy's folder signs in with the password from `first-login`, or from `owner-login` on some older copies.

A server made with the [installer](../../deploy/proxmox-vm/README.md) keeps the same reports in `/srv/kalshi-btc-lab/data`. It has no `paper.py`, so start tests there in the browser.

- **Read the report files, never the databases.** A script that holds a database open can stop a practice account for a minute. Only the [price history](price-history.md) is made to be read that way. Never write anything into `data`.
- Money is text, such as `"100.00"`, so nothing gets rounded. Times in the files are UTC.
- A missing field or `null` means **unknown**, not zero.
- Report wins and losses together, with the number of trades and of games that were not counted. A few trades prove nothing.

## Read the results

This shows every recipe test, and the best practice accounts of each group.

```bash
# step: results
(
set -euo pipefail
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
python3 - <<'PY'
import json
from pathlib import Path

def report(name):
    path = Path("data") / name
    return json.loads(path.read_bytes()) if path.is_file() else {}

def money(amount):
    return f"${float(amount):,.2f}".replace("$-", "-$")

status = report("recipe-tests/report/status.json")
tests, shut = status.get("tests", []), status.get("unopened", [])
waiting = {p.stem for p in Path("data/recipe-tests/inbox").glob("*.json")} - {t["id"] for t in tests}
print("My tests" if tests or waiting else "My tests: none")
works = "\n  recipe-tests:" in Path("app/compose.yaml").read_text()
if (tests or waiting) and not works:
    print("  This version has no recipe tests, so all of these stand still")
for key in sorted(waiting):
    print(" ", key, "waits" if not works else "can not be opened. Read the messages of the program recipe-tests" if key in shut else "accepted, but not on the list yet. Look again in a minute")
for test in tests:
    print(" ", test["id"], test["state"], "planned until", test["plan"]["end"][:16], "UTC")
    result = report(f"recipe-tests/report/{test['id']}/result.json")
    for s in result.get("slots", []):
        print(f"    {s['key']}: made {money(s['net'])} after fees, {s['buys']} buys, {s['wins']} won, {s['losses']} lost, {s['pending']} open")
    if result:
        print(f"    {result['counted']} of {result['expected']} games counted")

compare = report("recipe-tests/report/compare.json")
week = compare.get("windows", {}).get("week")
print("The four accounts for calm prices in the last 7 days")
if week:
    ready = [r for r in week["rows"] if r["trades"] >= compare["bar"]["week"]]
    print(f"  {week['counted']} of {week['games']} games counted. Each one started with $2,000")
    if len(ready) < 2:
        print(f"    Too early to compare. {len(ready)} of {len(week['rows'])} have the {compare['bar']['week']} trades that a ranking needs")
    else:
        for r in ready:
            print(f"    {r['key']}: made {money(r['net'])} in {r['trades']} trades")

for title, name, start in (("Five-minute favorites", "favorites/report/forward.json", "$100"), ("Cheap leaders", "value/report/results.json", "$2,000")):
    found = report(name)
    print(title, "since", (found.get("boundary") or "-")[:16], f"UTC. Each one started with {start}")
    for r in sorted(found.get("recipes", []), key=lambda r: -float(r["net"]))[:3]:
        print(f"    {r['key']}: made {money(r['net'])} in {r['settled']} trades")
PY
)
```

A test is `scheduled`, `running`, `stopping` or `settling`. After its end it is `finished`, `stopped`, `cancelled` or `interrupted`. Compare accounts only within one group, because the groups started at different times and with different money.

| More reports in `data/` | What they hold |
|---|---|
| `recipe-tests/report/<id>/games-<day>.json` | Every game of one test, with the reason for each buy or skip |
| `recipe-tests/report/game.json` | The current game |
| `discovery/report/rounds.json` | Clean and failed games of the last day. [What the reasons mean](quote-coverage.md) |
| `discovery/report/brief.json` | The automatic study. [How it decides](research.md) |
| `favorites/report/forward.json` | The 12 five-minute favorites on new games |
| `value/report/results.json` | The 17 [cheap leaders](recipes.md#cheap-leaders), and how many minutes could not be judged |
| `value/report/recipes/<key>.json` | The last games of one cheap leader, with every purchase and its reasons |
| `value/report/now.json` | What the app thought of the current game after its last full minute |
| `price-history/report/status.json` | How many games the [price history](price-history.md) has saved, for a study of your own on past prices and odds |
| `lab/report/status.json` | Fair tests. [Their other files](operations.md#file-and-database-map) |

## Start a test

Pretend money only. Still, ask the owner first. Only three tests can run at once, and every test stays in their list for good, even a cancelled one.

Choose one of the [four recipes for calm prices](recipes.md#when-prices-are-calm) (`hold`, `later_hold`, `settle` or `no_stop`), the money, the number of contracts to buy per game (1 to 100) and the days (1, 7 or 30) first, in the same shell. For example, `export RECIPE=later_hold CASH=250.00 SIZE=10 DAYS=7`. Without that, it starts the values below. A contract costs less than $1 and pays $1 if it wins, so 10 contracts risk up to $10 in every game.

```bash
# step: start-test
(
RECIPE=${RECIPE:-settle} CASH=${CASH:-100.00} SIZE=${SIZE:-5} DAYS=${DAYS:-7}
ID=${RETRY:-$(openssl rand -hex 12)}
set -euo pipefail
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
echo "Test $ID"
python3 - "$RECIPE" "$CASH" "$SIZE" "$DAYS" "$ID" <<'PY'
import json
from pathlib import Path
import sys
from paper import sign_in

recipe, cash, size, days, key = sys.argv[1:]
plan = {"slots": [{"key": recipe, "cash": cash, "size": int(size)}], "cap": None, "days": int(days)}
paper = sign_in()
for slot in paper.send("/api/tests/preview", plan)["slots"]:
    print(slot["rule"], slot["lead"], slot["outcome"])
paper.send("/api/tests", {"id": key, **plan})
print("Started. Its first game begins at", json.loads(Path(f"data/recipe-tests/inbox/{key}.json").read_bytes())["start"][:16], "UTC")
paper.leave()
PY
)
```

**After an error or a timeout,** run `export RETRY=` with the ID it printed, and then the block again with the same values. The website knows the ID, so the test can't start twice. Before you start another test, run `unset RETRY`.

The test begins with the game that the block names. It shows up in the results after a few seconds. The owner sees it on **My tests**, the first page. One test can hold up to [four recipes with a shared limit](interfaces.md#the-paper-site).

## Stop a test

First run `export TEST=` with the test's ID, in the same shell.

```bash
# step: stop-test
(
TEST=${TEST:?Set TEST to the ID of the test}
set -euo pipefail
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
python3 - "$TEST" <<'PY'
import sys
from paper import sign_in

paper = sign_in()
print("It ends at", paper.send(f"/api/tests/{sys.argv[1]}/stop", {})["end"][:16], "UTC")
paper.leave()
PY
)
```

A test that has not begun is cancelled at once. A running one plays the current game to its end.

## Everything else on the website

```python
from paper import sign_in      # Run this in the copy's folder.
paper = sign_in()
paper.get("/api/game")         # Any address that answers with JSON
paper.send("/api/tests/preview", plan)   # A POST, with the page's token already added
paper.page("/games")           # A page as HTML
paper.leave()                  # Signs out
```

[Every address](interfaces.md#the-paper-site) · [Fair test requests](interfaces.md#fair-test-requests) · [Analyst switches](interfaces.md#analyst-requests)
