# A server with its own web address

[Start page for AI agents](../../AGENTS.md) · [Run a private copy instead](../../docs/practice/launch.md) · [Running a copy](../../docs/practice/operations.md)

This installer turns a **new, empty Ubuntu 24.04 machine** into a Paper server with a web address, HTTPS and a sign-in. It is made for a virtual machine on Proxmox and works on any Ubuntu 24.04 server.

Use it only when the pages must open from anywhere and the machine has no other job. In every other case [a private copy](../../docs/practice/launch.md) is simpler, touches nothing else on the computer and is easier to update.

## What it changes on the machine

- It **turns on the firewall** and closes every port except 22, 80 and 443. If you use SSH on another port, you will be locked out. Set SSH back to 22 first, or use a private copy.
- It installs Docker, time sync, automatic security updates and a few small tools.
- It puts everything in `/srv/kalshi-btc-lab` and the `kalshi-lab` command in `/usr/local/bin`.
- It refuses to run where Paper is already installed. To move that one to a new version, [update it](#update-a-server).

## Size

| | At least | Better |
|---|---|---|
| System | Ubuntu Server 24.04 LTS | The same |
| Processor | 4 cores | 4 cores, type `host` on Proxmox |
| Memory | 8 GB. The recorder may use up to 4 GB. | 8 GB |
| Disk | 128 GB SSD, about six weeks | 500 GB SSD, about six months |
| Network | Ports 22, 80 and 443 | Port 22 only from your own address |

Recordings grow by about 2.5 GB a day, and nothing deletes old ones. On Proxmox, use VirtIO SCSI with **Discard** and **SSD emulation**.

## Install

1. Point the web address (an `A` record, such as `paper.example.com`) at the server. No address yet? Use `:443`. The pages then open at `https://` plus the server's IP number, with a browser warning.
2. Sign in to the server and download the installer. Read it before you run it.
   ```bash
   curl -fsSL https://raw.githubusercontent.com/Seckcey/btc_odds/main/deploy/proxmox-vm/bootstrap-ubuntu-vm.sh -o bootstrap.sh
   less bootstrap.sh
   ```
3. Run it. It asks for the web address, a username, a password of 12 or more characters, and whether to start.
   ```bash
   bash bootstrap.sh
   ```
   An agent can answer these questions beforehand. This makes a random password and keeps it in a private file:
   ```bash
   [ -s ~/first-login ] || (umask 077; openssl rand -hex 16 > ~/first-login)
   KALSHI_PUBLIC_DOMAIN=paper.example.com DASHBOARD_USERNAME=owner DASHBOARD_PASSWORD="$(cat ~/first-login)" KALSHI_START_NOW=y bash bootstrap.sh
   ```
   Tell the owner where the file is. Don't print the password.
4. Set the owner's time zone. Change `DISPLAY_TIMEZONE` in `runtime.env` and `site.env`, both in `/srv/kalshi-btc-lab/secrets`. Then run `kalshi-lab restart site`. The recorder takes it over in the next step.
5. The owner adds a read-only Kalshi key. [How to make one](../../docs/practice/launch.md#5-add-the-kalshi-key). They copy the key file to the server and run this with their key ID. It restarts the recorder and waits until signed-in prices arrive. If none come, it puts everything back.
   ```bash
   chmod 600 ~/kalshi-key.txt
   kalshi-lab set-kalshi-key --live-is-stopped KEY_ID ~/kalshi-key.txt && rm ~/kalshi-key.txt
   ```
   `--live-is-stopped` is a promise that no Apex Live on this server is trading from these prices. On a server with only Paper, that is always true.
6. Check it with the block under [Does it work?](#does-it-work) Then open the web address and sign in.

The website is the only thing the internet can reach. It has its own sign-in, no Kalshi key and no way to trade. Caddy handles HTTPS. After eight wrong passwords from one address it blocks that address for 15 minutes.

## Does it work?

Wait one minute after a start, then run this. It changes no program and no data. If the server has no `check.py` yet, it takes the newest one from GitHub. It shows every program, how old the prices are, and how many games were clean. When it says `Everything works.`, you are done. That needs one full game. [What the lines mean](../../docs/practice/launch.md#7-check-that-it-records).

```bash
# step: server-check
(
set -euo pipefail
cd /srv/kalshi-btc-lab
SUDO=
if [ "$(id -u)" -ne 0 ]; then SUDO=sudo; fi
if [ ! -s check.py ]; then
  # An older version has no check of its own, so this takes the newest one. It changes nothing else.
  git -C app fetch -q origin main
  git -C app show FETCH_HEAD:docs/practice/launch.md | sed -n "/^cat > check.py <<'PY'\$/,/^PY\$/p" | sed '1d;$d' > check.py
fi
[ -s check.py ] || { echo "Could not get check.py from GitHub"; exit 1; }
$SUDO python3 check.py | tee after.txt || true
GOOD=yes
grep -qE '^(Everything works|Good so far)' after.txt || GOOD=no
if [ -s before.txt ]; then
  studies() { sed -n '/^Studies/,/^$/p' "$1" | sed '/none is running$/d; s/ starts / since /g'; }
  # After going back, a good check compares them for the last time.
  if [ ! -d previous ] && [ "$GOOD" = yes ]; then mv before.txt compared.txt; else cp before.txt compared.txt; fi
  if diff <(studies compared.txt) <(studies after.txt); then echo "Every study goes on as before."; else
    echo "Lines with < are from before the switch, lines with > from now. Tell the owner."
    GOOD=no
  fi
fi
[ "$GOOD" = yes ]
)
```

## Look after it

| Command | What it does |
|---|---|
| `sudo python3 /srv/kalshi-btc-lab/check.py` | Says whether it works and records. The block above puts it there. |
| `kalshi-lab status` | Shows every program and the disk use |
| `kalshi-lab logs collector` | Follows the recorder's messages. Any other program works too. |
| `kalshi-lab restart site recipe-tests` | Restarts only what you name |
| `kalshi-lab reset-password` | Changes the sign-in, signs everyone out and restarts only the website |
| `kalshi-lab set-domain paper.example.com` | Moves to a real web address with a trusted certificate |
| `kalshi-lab set-kalshi-key --live-is-stopped KEY_ID FILE` | Replaces the Kalshi key. The old key file stays until you delete it. |

It refuses anything that could restart the recorder by accident or move a study to another version. [All its rules](../../docs/practice/operations.md#the-server-helper). For problems, use the [same list as for a private copy](../../docs/practice/operations.md#routine-checks-and-recovery). For a backup, stop the programs and save `/srv/kalshi-btc-lab/data`.

## Update a server

This is for a server that runs **only Paper**. If Apex Live runs there too, or `images.yaml` pins anything besides the analysts, stop. Its owner has separate release steps.

Everything recorded stays. The new version is built while the old one records. The switch takes about three minutes and costs one or two games. Run the blocks as the account that installed the server.

**1. Prepare.** This changes no running program. It says `STOP` if the new version has other rules for a study, because a running one would then end. [Every server on `1c1fbbd` or older gets this once](../../docs/practice/update.md#2-prepare-the-new-version). Read there what it means, and ask the owner. Only with their OK, do what its last line says.

Does the [check](#does-it-work) say that `discovery` is starting again and again? Go on. An older installer left out its folders, and the switch adds them.

```bash
# step: server-prepare
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
cd /srv/kalshi-btc-lab/app
SUDO=
if [ "$(id -u)" -ne 0 ]; then SUDO=sudo; fi
exec 9> ../.lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
if docker ps --format '{{.Names}}' | grep -i 'apex-live\|desk' > /dev/null; then stop "Apex Live seems to run here. Stop and ask its owner."; fi
[ ! -d ../previous ] || stop "The last update is still open. Do step 3. If the server works, go on to step 5. If not, do step 4."
if [ -n "$(git status --porcelain)" ]; then git status --short; stop "Someone changed these files. Find out why first."; fi
[ "$(git symbolic-ref --short -q HEAD || true)" = main ] || stop "This server's code is not on its main branch. Ask its owner first."
rm -f ../next-version ../next-image
git fetch -q origin main
NEW=$(git rev-parse FETCH_HEAD)
if [ "$NEW" = "$(git rev-parse HEAD)" ]; then echo "This server already has the newest version."; exit 0; fi
git merge-base --is-ancestor HEAD "$NEW" || stop "This server runs something that is not on the main branch. Ask its owner first."
[ "$(df --output=avail -k . | tail -1)" -ge $(($($SUDO du -skL --exclude=raw ../data | cut -f1) + 8000000)) ] || stop "Not enough free disk space"
git archive "$NEW" | docker build -t kalshi-btc-lab:next -
git show "$NEW:docs/practice/launch.md" | sed -n "/^cat > check.py <<'PY'\$/,/^PY\$/p" | sed '1d;$d' > ../check.py
$SUDO python3 ../check.py --fits kalshi-btc-lab:next || {
  [ $? -eq 3 ] || exit 1
  [ "${STUDIES_MAY_END:-}" = "${NEW:0:12}" ] || stop "Only if the owner lets them end: export STUDIES_MAY_END=${NEW:0:12} and run this again."
}
docker image inspect -f '{{.Id}}' kalshi-btc-lab:next > ../next-image
echo "$NEW" > ../next-version
echo "Ready to switch to $NEW"
)
```

**2. Switch,** in the first two minutes after a quarter hour. If a study `starts` with that game, wait for a later one. The check shows it a few minutes before. Are the AI analysts on, and not paused in Settings? Then press **Pause all calls** there and wait until none of them is working. After step 3, let them go on only if they were not paused before.

```bash
# step: server-switch
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
umask 077
cd /srv/kalshi-btc-lab/app
SUDO=
if [ "$(id -u)" -ne 0 ]; then SUDO=sudo; fi
exec 9> ../.lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
[ ! -d ../previous ] || stop "An earlier switch is still open. Do step 3. If the server works, go on to step 5. If not, do step 4."
[ -s ../next-version ] && [ -s ../next-image ] || stop "Do step 1 first."
[ "$(docker image inspect -f '{{.Id}}' kalshi-btc-lab:next)" = "$(cat ../next-image)" ] || stop "The new image is not the one from step 1. Do step 1 again."
[ -z "$(git status --porcelain)" ] && [ "$(git symbolic-ref --short -q HEAD)" = main ] && git merge-base --is-ancestor HEAD "$(cat ../next-version)" ||
  stop "The code changed since step 1. Do step 1 again."
unset COMPOSE_PROFILES COMPOSE_FILE COMPOSE_PROJECT_NAME
FILES=(-f deploy/proxmox-vm/compose.public.yaml)
if [ -f ../images.yaml ]; then FILES+=(-f ../images.yaml); fi
lab() { docker compose -p kalshi-btc-lab-public "${FILES[@]}" "$@"; }

# Everything that going back needs.
rm -rf ../previous.new
mkdir ../previous.new
$SUDO python3 ../check.py > ../before.txt || true
grep -qE '^(Everything works|Good so far|Look at)' ../before.txt || stop "The check could not read this server. Nothing was changed."
docker ps --filter label=com.docker.compose.project=kalshi-btc-lab-public --format '{{.Label "com.docker.compose.service"}}' > ../previous.new/running
grep -qx collector ../previous.new/running || stop "The recorder is off. Start it first."
grep -qx caddy ../previous.new/running ||
  stop "Caddy is off, so nobody can reach the pages. This step would open them again. Is that fine with the owner? Then run docker start kalshi-btc-lab-caddy first."
docker inspect -f '{{.Image}}' kalshi-btc-lab-collector > ../previous.new/image-id
git rev-parse HEAD > ../previous.new/revision
cp ../caddy/Caddyfile /usr/local/bin/kalshi-lab ../previous.new/
[ -f ../secrets/site.env ] || touch ../previous.new/no-site-env
# The images that really run now, by their own ID.
docker ps -q --filter label=com.docker.compose.project=kalshi-btc-lab-public | xargs -r docker inspect -f '{{.Config.Image}} {{.Image}}' |
  sed -n '/^kalshi-btc-lab:/p' | sort -u > ../previous.new/images
[ -z "$(cut -d' ' -f1 ../previous.new/images | uniq -d)" ] || stop "Programs with one image name run different builds. Ask the owner first."
for name in 0.2.0 site-1 recipe-tests-1 price-history-1 analysts-1; do  # A program that is off now keeps its version too.
  id=$(docker image inspect -f '{{.Id}}' "kalshi-btc-lab:$name" 2> /dev/null || true)
  if [ -n "$id" ] && ! grep -q "^kalshi-btc-lab:$name " ../previous.new/images; then echo "kalshi-btc-lab:$name $id" >> ../previous.new/images; fi
done
while read -r name id; do docker tag "$id" "$name-before"; done < ../previous.new/images
mv ../previous.new ../previous

HALFWAY="The switch stopped halfway. Go back with step 4."
trap 'echo "$HALFWAY"' ERR
lab --profile analysts down --timeout 90 || stop "$HALFWAY"
$SUDO rm -f ../backup-*.part
FILE="../backup-$(date -u +%Y%m%d-%H%M%S).tar"
SUM=$($SUDO tar -h --exclude=data/raw -C .. -cf - data -C previous revision | $SUDO tee "$FILE.part" | sha256sum)
$SUDO mv "$FILE.part" "$FILE"
echo "${SUM%% *}  $FILE" > ../previous/backup  # With its checksum, which shows later whether it is still the same.
git merge --quiet --no-stat --ff-only "$(cat ../next-version)"
for name in 0.2.0 site-1 recipe-tests-1 price-history-1; do docker tag kalshi-btc-lab:next "kalshi-btc-lab:$name"; done
if docker image inspect kalshi-btc-lab:analysts-1 > /dev/null 2>&1; then docker tag kalshi-btc-lab:next kalshi-btc-lab:analysts-1; fi
# Folders that an older installer left out. Docker then made some of them as root, and Research could not start.
$SUDO install -d -o 1000 -g 1000 -m 700 ../data/{discovery,favorites,value,recipe-tests,price-history,analysts/worker}{,/report} \
  ../data/{analysts,analysts/control,recipe-tests/inbox,site}
if [ ! -f ../secrets/site.env ]; then
  # The website gets the same sign-in, its own session secret and no Kalshi key.
  SESSION=$(docker run --rm --network none kalshi-btc-lab:next python -m kalshi_btc_lab.cli generate-secret)
  grep -E '^(AUTH_ENABLED|DASHBOARD_USERNAME|DASHBOARD_PASSWORD_HASH|COOKIE_SECURE|SESSION_TTL_SECONDS|TRUSTED_PROXY_COUNT|DISPLAY_TIMEZONE)=' ../secrets/runtime.env > ../secrets/site.env.new
  printf 'DASHBOARD_SESSION_SECRET=%s\n' "$SESSION" >> ../secrets/site.env.new
  mv ../secrets/site.env.new ../secrets/site.env
fi
sed -i 's/reverse_proxy collector:8000/reverse_proxy site:8000/' ../caddy/Caddyfile
$SUDO install -m 755 deploy/proxmox-vm/kalshi-lab /usr/local/bin/kalshi-lab
EXTRA=()
if grep -qx analysts ../previous/running; then EXTRA=(--profile analysts); fi
start() { lab "${EXTRA[@]}" up -d --no-build --wait --wait-timeout 300; }
start || { echo "Not everything is healthy yet. Trying once more in two minutes."; sleep 120; start; } ||
  stop "Not everything is healthy yet. Do step 3 in two minutes. Go back only if a problem stays."
kalshi-lab status
)
```

**3. Check** with the block under [Does it work?](#does-it-work) After an update it also compares the studies. Open the web address too, and sign in.

**4. Go back,** only if the switch stopped halfway or the new version does not work. The data stays as it is, except that Research gets its folder from before the switch back if the new version began another study. You can run this block again if it fails. If the AI analysts are on, pause them first, as in step 2. Before they go on, look at the chosen models in Settings. A version before `f976816` doesn't know Opus 5.6. Afterwards do step 3 again.

```bash
# step: server-back
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
cd /srv/kalshi-btc-lab/app
SUDO=
if [ "$(id -u)" -ne 0 ]; then SUDO=sudo; fi
exec 9> ../.lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
[ -d ../previous ] || stop "There is no earlier version to go back to."
case "$(git rev-parse HEAD)" in "$(cat ../previous/revision)" | "$(cat ../next-version)") ;; *) stop "Someone changed the code since the switch. Ask the owner first." ;; esac
unset COMPOSE_PROFILES COMPOSE_FILE COMPOSE_PROJECT_NAME
FILES=(-f deploy/proxmox-vm/compose.public.yaml)
if [ -f ../images.yaml ]; then FILES+=(-f ../images.yaml); fi
lab() { docker compose -p kalshi-btc-lab-public "${FILES[@]}" "$@"; }
# Does the recorder run the old version already? Then it keeps running.
if [ "$(docker inspect -f '{{.Image}}' kalshi-btc-lab-collector 2> /dev/null || true)" != "$(cat ../previous/image-id)" ]; then
  # Research never goes on with a study from other rules. If the newer version began one, the folder from before the switch comes back.
  study() {  # The rules of the newest study in a folder. Nothing if there is no study yet, and an error if its file is damaged.
    $SUDO test ! -e "$1/research.db" || $SUDO python3 -c 'import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]: sys.exit("This database is damaged: " + sys.argv[1])
begun = db.execute("SELECT 1 FROM sqlite_master WHERE name=?", ("cohorts",)).fetchone()
print(*(begun and db.execute("SELECT version FROM cohorts ORDER BY id DESC").fetchone() or ()))' "$1/research.db"
  }
  $SUDO rm -rf ../data.new
  $SUDO mkdir ../data.new
  if [ -s ../previous/backup ]; then  # Without a backup the new version never started.
    BACKUP=$(awk '{print $NF}' ../previous/backup)
    { [ "$(wc -w < ../previous/backup)" = 1 ] || $SUDO sha256sum --status -c ../previous/backup > /dev/null; } &&  # An older switch noted only the name.
      NAMES=$($SUDO tar -tf "$BACKUP") &&
      { ! grep -q '^data/discovery/' <<< "$NAMES" || $SUDO tar -C ../data.new -xf "$BACKUP" data/discovery; } &&
      EARLIER=$(study ../data.new/data/discovery) ||
      { $SUDO rm -rf ../data.new; stop "Nothing was changed. Research's folder from before the switch can't be read from $BACKUP. Is the file still there, and is there enough free disk space? If you can't solve it, ask the owner."; }
  fi
  lab --profile analysts down --timeout 90
  if $SUDO test -d ../data.new/data/discovery && { ! NOW=$(study ../data/discovery) || [ "$NOW" != "$EARLIER" ]; }; then
    if $SUDO test -d ../data/discovery; then
      ASIDE=../discovery-$(date -u +%Y%m%d-%H%M%S)
      $SUDO mv ../data/discovery "$ASIDE"
      echo "Research is back where it was before the switch. What it did since then is in $ASIDE"
    fi
    $SUDO mv ../data.new/data/discovery ../data/
  fi
  $SUDO rm -rf ../data.new
fi
git checkout -q -B main "$(cat ../previous/revision)"
while read -r name _; do docker tag "$name-before" "$name"; done < ../previous/images
# Without a website of its own, the old version changes the password in one file only. The next switch makes this one again.
if [ -f ../previous/no-site-env ]; then rm -f ../secrets/site.env; fi
cp ../previous/Caddyfile ../caddy/Caddyfile
$SUDO install -m 755 ../previous/kalshi-lab /usr/local/bin/kalshi-lab
mapfile -t RAN < ../previous/running  # Only these start again.
start() { lab up -d --no-build --no-deps --wait --wait-timeout 300 "${RAN[@]}"; }
start || { echo "Not everything is healthy yet. Trying once more in two minutes."; sleep 120; start; } ||
  stop "Not everything is healthy yet. Wait two minutes and run this block again."
rm -r ../previous
)
```

To try the update again, repeat step 2.

**5. Tidy up,** after a good day. This removes the old version. It refuses as long as the check finds a problem. If step 3 showed a difference in the studies, ask the owner first. Keep the backup until they say it can go.

```bash
# step: server-tidy
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
cd /srv/kalshi-btc-lab
SUDO=
if [ "$(id -u)" -ne 0 ]; then SUDO=sudo; fi
exec 9> .lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
if [ -d previous ] && [ "$(git -C app rev-parse HEAD)" = "$(cat previous/revision)" ]; then
  stop "The switch never got to the new version. Do step 4, then step 2 again."
fi
$SUDO python3 check.py > after.txt || stop "The check finds a problem. Keep the old version until it is solved."
grep -q '^Everything works' after.txt || stop "No full game was clean yet. Keep the old version until then."
for name in $(cut -d' ' -f1 previous/images 2> /dev/null | sed 's/$/-before/') kalshi-btc-lab:next; do
  docker image rm "$name" || true  # A tidy-up that was cut off may have removed it already.
done
rm -rf previous next-version next-image before.txt compared.txt
ls -lh backup-*.tar
)
```

## AI analysts on a server

Optional, and they cost real money. [What they do and what they send](../../docs/practice/analysts.md).

The steps below were written for this project's own server. Their key wizard refuses every machine that is not called `btc-bets`. On your own server, do three things instead:

1. Write the setup files in `/srv/kalshi-btc-lab/analyst-setup` [by hand](../../PAPER_RESEARCH.md#setting-it-up-by-hand).
2. Pin the image in `/srv/kalshi-btc-lab/images.yaml`. The helper refuses to start the analysts without it. `kalshi-btc-lab:analysts-1` is a copy of the image that already runs: `docker tag kalshi-btc-lab:0.2.0 kalshi-btc-lab:analysts-1`.
   ```yaml
   services:
     analysts:
       image: kalshi-btc-lab:analysts-1
   ```
3. Run `kalshi-lab start analysts`, then switch on the chosen ones under **Settings**.

### Optional analysts

**Upgrading an existing Opus installation.** The [Opus 5.6 change](../../PAPER_RESEARCH.md#upgrading-the-opus-analyst) affects both `collector`, which serves Settings, and the isolated `analysts` worker. Updating the worker alone leaves the old model label and controls on the page. Use the established release lock, verify a quiet analyst ledger and preserve the previous image IDs and Compose overrides. Arrange a stop window for any real-money readers of the feed before recreating the collector. Deploy the matching dashboard and worker without changing other services. Keep the read-only discovery and favorites inputs and both persistent analyst directories. Confirm fresh quotes, the same controls and monthly cap, six available analysts, the published 5.6 entry and an unchanged schedule. Keep new work paused if you need to roll back. An older worker cannot interpret new model IDs or later switch changes. Preserve both ledgers, stop the worker and verify compatibility before resuming it.

**Adding the worker to a matching dashboard.** This starts only the isolated `analysts` worker. The collector and every other service keep running unchanged. See the [analyst guide](../../PAPER_RESEARCH.md#optional-analysts) for what is sent, the rates and the first run. The host needs Python 3.12 for the wizard.

**Before the release, on the development VM `8west-lab` only.** Never run this check on the production server `btc-bets` or as part of its release lock. From the root of the reviewed source checkout on `8west-lab`, test the image with that checkout's wizard. The check uses synthetic keys, no network and no app data. The examples in this section call the image `apex-analyst-worker:reviewed-sha`. Replace `reviewed-sha` with the reviewed commit and use the same name in the test and the overlay.

```bash
docker run --rm --name apex-analyst-activation-test --pull never --network none -v "$PWD/deploy/proxmox-vm/analyst_setup.py:/app/deploy/proxmox-vm/analyst_setup.py:ro" apex-analyst-worker:reviewed-sha python -m pytest -rs -p no:cacheprovider tests/test_analysts_activation.py
```

Every test in this one file must pass with zero skipped, including the wizard tests. A skip means the wizard was not checked. The owner does not need to run this. Start the steps below on `btc-bets` only after it passes.

1. Take the application release lock. Load the tested image that includes `first_on_connection` under its own release tag, such as `apex-analyst-worker:reviewed-sha`. A worker-only release can leave the common tag in the manifest unchanged, and this one does. Record the image ID the worker used before, if any.
2. Still under the lock, bring the server's checkout to the exact reviewed commit of that release. The wizard is a host script and is not in the image, so loading the image does not install it. Run the commands in this and the later steps from this folder.
   ```bash
   cd /srv/kalshi-btc-lab/app
   git status --porcelain
   git rev-parse HEAD
   ```
   The status must print nothing. If it lists a change, stop and find out why instead of discarding it. Record the printed commit for rollback, then move forward.
   ```bash
   git fetch origin
   git merge --ff-only <full reviewed commit>
   git rev-parse HEAD
   git status --porcelain
   git ls-files --error-unmatch deploy/proxmox-vm/analyst_setup.py
   ```
   The commit must now equal the reviewed one, the status must again print nothing and the last command must print the wizard's path. Stop if the fast-forward is refused. This changes no running container.
3. As the UID 1000 account, prepare the folders before the worker first starts. Otherwise Docker creates a missing one as root and the wizard refuses it.
   ```bash
   mkdir -p /srv/kalshi-btc-lab/data/analysts/control /srv/kalshi-btc-lab/data/analysts/worker/report
   install -d -m 700 /srv/kalshi-btc-lab/analyst-setup ~/apex-release
   stat -c '%u %a' /srv/kalshi-btc-lab/analyst-setup
   ```
   The last command must print `1000 700`. If this account cannot create the folder, ask the server administrator to prepare it with that owner and mode.
4. Save a private overlay outside the source tree. This guide uses `~/apex-release/analysts-image.yaml` as an example. Another private folder works too if you use its path in the command below. The overlay holds only the exact tested image for this one service. Leave the manifest itself unchanged.
   ```yaml
   services:
     analysts:
       image: apex-analyst-worker:reviewed-sha
   ```
   Apply it each time you start or recreate the worker. Without it, Compose goes back to the common tag.
   ```bash
   docker compose -p kalshi-btc-lab-public --profile analysts -f deploy/proxmox-vm/compose.public.yaml -f ~/apex-release/analysts-image.yaml up -d --no-build --no-deps --pull never --wait analysts
   ```
   Confirm that the running worker has the tested image ID and that no other container was recreated. Without `settings.json` the worker stays healthy and sends nothing.
5. Open the wizard for the owner in a normal terminal window. It checks that the server's own name is `btc-bets` and that the account has UID 1000.
   ```bash
   ssh -t -o StrictHostKeyChecking=yes <user>@btc-bets python3 -I -B /srv/kalshi-btc-lab/app/deploy/proxmox-vm/analyst_setup.py
   ```
6. Turn on the chosen analysts under **Settings** (`/settings`). See [operator controls and connection states](../../docs/practice/analysts.md). Steps 5 and 6 can happen in either order. The first paid calls start about a minute after both are done and the practice summary is current. If that summary is about to expire, the run waits for the next one. If the readers are still finishing a round, it waits for them for up to ten minutes.
7. The wizard checked only the format of each key. Access is verified by the first actual reply, so look at every analyst's status. A first run with a bad key can fail and does not repeat that day. After a later key change, the status still describes earlier replies until the next one arrives. Then check the worker's health, the first results, the recorded cost and a next run on the following morning. Compare the first charges with each provider's usage page.

**Pause all calls** on that page stops new requests. To roll back, stop only `analysts`. Keep `data/analysts` and the setup folder. Never copy key files into a release bundle, backup archive or message.

## Older release notes

These are the steps that single features needed when they first came out, on a server where Apex Live reads the same recorder. **A normal update does not need them.** The newest version already contains all of this. They stay here for owners who release one part at a time. Some page names in them are old. [Where the old pages went](../../docs/practice/dashboard.md#where-the-old-pages-went).

### The first practice accounts

Create `/srv/kalshi-btc-lab/data/quiet/prices` and `/srv/kalshi-btc-lab/data/quiet-comparisons/report` as UID 1000 before the upgrade. Both networkless practice services read `raw` and `state` read-only. The first five accounts and original price snapshot belong to `quiet` in `data/quiet`. The 25 new accounts belong to `comparisons` in `data/quiet-comparisons/trials.sqlite3`. Preserve both databases and their journals. The dashboard mounts only the new report folder read-only. The comparison service has no network, trading credentials or path to the original price file.

Check free space on the mounted filesystem and measure daily growth. Full WebSocket capture can exceed 2 GB per day even after compression. Older storage estimates above may cover only a subset of the feeds. Preserve existing archives and allow for uncompressed open rounds and backups.

When adding the comparisons to an existing five-account installation, choose a window with no open orders or positions. After loading the tested image, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps collector comparisons`. Leave the existing `quiet` service running. Check both health indicators, recent timestamps in `data/quiet/results.json` and `data/quiet-comparisons/report/results.json`, and the groups under **Practice recipes**. An incomplete first round has no new purchases. To roll back the comparisons, stop only `comparisons`, retain its ledger, and restore the previous image and manifest for the collector. Verify the original accounts and prices are current.

### Price handoff and the round coverage report

For this update the affected services are `collector` and `discovery`. The latter writes the new coverage file beside the existing briefing through its existing networkless container. The web service keeps only its read-only view of those reports. Do not give the dashboard a new mount for the Comparisons ledger. There are no new exchange credentials, API billing settings or trading rules to configure.

1. Use the application's release lock. Record exact images, Compose files and overrides for each service separately, including any previously pinned discovery image. Check the new source, test results and the images' actual application files. Compare the manual `lab_plan.RULES` and automatic `discovery.design.VERSION` with the running studies. Resolve any mismatch before resuming a study. Keep all studies, databases, raw files, archive manifests and backups in place.
2. Schedule the shared collector restart only after the real-money operator confirms a safe, stopped and flat interval with no pending orders. Confirm current quotes and check all Practice wallets for open positions and pending orders. Wait for an eligible window early in a game. The restart itself can lose samples and disqualify that game.
3. Pin the tested image and use the established Compose project, files and overrides. Update only `collector` using `up -d --no-build --no-deps --wait collector`. Check health, login, fresh prices on both readers, ledger continuity and the current Fair test. Update `discovery` separately with `up -d --no-build --no-deps --wait discovery`. Keep the other consumer containers running at their original image IDs.
4. Confirm that discovery has no network, its existing cohort still has its expected version and recorded rounds, and both report timestamps advance. A signed-out browser must get HTTP 401 from `/api/practice/research/rounds` on an authenticated installation. In **Research**, check the displayed time range and match the failures to both readers. Follow [quote coverage](../../docs/practice/quote-coverage.md) through an hourly opening and an ordinary quarter-hour change. Keep restart rounds in the audit record.
5. If a regression requires rollback, restore the saved manifest, override and previous image for the affected service in its original project. A collector rollback requires the same safe restart checks. A discovery-only rollback may leave an aging coverage file. Keep every database and study record, then verify the old service, reports, quotes and unrelated container identities. Never recreate the entire stack for this change.

### Add Five-Minute Favorites

This adds one networkless paper service, `favorites`, and a new dashboard page. The collector is recreated once because the page and its read-only mount live there. The collector's recording logic, the discovery command and mounts, every existing ledger and the analyst prompts are unchanged. There is no new key, port, setting or migration.

1. Take the application release lock. Record the image ID of every running service, the manifest and the source revision. Confirm that the new image keeps `lab_plan.RULES` and `discovery.design.VERSION`, so no running study is interrupted. Check free space. The replay reads every recorded game once and yields at a one-minute load of 3.5 or under 2 GiB free.
2. As UID 1000, create the folder **before** anything mounts it. Otherwise Docker creates it as root and the service cannot write.
   ```bash
   mkdir -p /srv/kalshi-btc-lab/data/favorites/report
   stat -c '%u' /srv/kalshi-btc-lab/data/favorites /srv/kalshi-btc-lab/data/favorites/report
   ```
   Both lines must print `1000`.
3. Follow the shared restart checks under [Price handoff](#price-handoff-and-the-round-coverage-report), step 2. The real-money operator must confirm a safe, stopped and flat interval, because the restart interrupts the shared feed. Practice wallets should have no open or pending orders. Use the first minutes of a game.
4. With the tested image tagged, recreate only the collector and start the new service. Use the installation's own project name and overrides.
   ```bash
   docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector
   docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait favorites
   ```
   The live test begins at the next quarter hour and the replay starts beside it. Nothing needs to be switched on. The first start fixes the boundary between the two for good.
5. Check that `favorites` has network mode `none`, that both files in `data/favorites/report` advance and that every other container kept its image ID. Signed out, `/api/practice/favorites` must return 401. Signed in, open **Five-minute favorites** and compare the start time and coverage. After the first cutoff the game must be counted, even if no wallet qualified. Confirm the original accounts, quotes, Fair test and research are current.
6. Leave a running `analysts` container alone. Its new mount only lets an operator [print the evidence pack](../../docs/practice/analysts.md#evaluate-five-minute-favorites). It takes effect the next time that service is recreated for its own reasons, with its own image overlay and outside its morning run.

**Rollback.** Stop only `favorites`. Its paper wallets hold nothing real, and any cutoff missed while it is stopped is recorded as a miss. Then restore the previous collector image and manifest and recreate only `collector`, after the same restart checks. If only the new service is at fault, leave the collector alone. The page then says that its figures are out of date. **Keep `data/favorites`.** Starting the same version again resumes both ledgers. Deleting them would start a different experiment and lose the forward record.

A release that changes the favorites rules cannot open these ledgers, and the service will refuse to start, unless its rules name the older code in `EARLIER`. The shared broker, fees, order book and practice reader are [part of those rules](../../src/kalshi_btc_lab/favorites/README.md#two-experiments). Before a release that touches them, either leave `favorites` on its current image or move to a new folder on purpose and keep the old one. Compare `rules` in `data/favorites/report/forward.json` with `python -c "from kalshi_btc_lab.favorites.rules import RULES; print(RULES)"` in the new image.

### Fair tests upgrade

Under the application release lock, verify the practice source, image, existing account IDs, fresh quotes and empty orders and positions on both desks. Use the early part of a new round. Retain the previous public manifest and immutable collector and maker images. Preserve the original practice and fee ledgers and journals. No existing ledger migration is required.

Create `/srv/kalshi-btc-lab/data/lab` with child directories `inbox` and `report`, all owned by UID 1000 and writable only by the owner. The collector mounts only the inbox for writing and the reports for reading. The new networkless lab service only writes its own directory. It needs read-only access to public price files, market state and both practice ledger directories. Keep the inbox, report and all run databases together for recovery.

With the tested practice image tagged, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector maker lab`. Verify all three health checks, advancing prices and refreshed maker and lab reports. Confirm all 37 accounts and their original ledger fingerprints. The new authenticated routes under `/api/practice/lab` should reject signed-out requests. Signed-in users can inspect **Fair tests** and sort **Practice recipes**. The lab remains idle until a user starts a test. Only a new test creates its own database, never an account connection.

For rollback, stop only `lab`. Keep its files. Restore the previous image tag and public manifest, recreate only `collector maker` with `--no-build --no-deps --wait`, and recheck the original accounts and feeds. Preserve new fee records. Earlier maker code ignores the added queue fields. A subsequent rules change leaves the saved results available and marks any unfinished test interrupted. Start a fresh test to use the new rules.

### Add the practice Fee test

For an existing 37-account installation, use the application release lock and check the collector, practice accounts and private desk for open orders and positions. Use an empty window near the start of a round. Save the previous collector image, public manifest and source revision for rollback. Preserve all existing databases and journals.

Create `/srv/kalshi-btc-lab/data/maker` and its `report` subdirectory as UID 1000. Keep the original `raw`, `state` and `quiet-comparisons` directories readable by UID 1000. With the tested practice image loaded and tagged, run `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector maker`. Leave the other services running. The new networkless process only writes its own ledger and summary. It starts with the next full round and can recover saved practice signals across restarts.

Verify both services are healthy, the original accounts are intact, prices are fresh and `data/maker/report/results.json` shows two recipes. Check the signed-in **Fee test** tab. The first pair may take several rounds. A stale source, missing trade history or unconfirmed result is never a win. Unverifiable observations are excluded after a retry period and missing official results after 24 hours.

To roll back, stop only `maker`, keep its directory, restore the previous collector image tag and manifest, and recreate only `collector` with `--no-deps --no-build --wait`. Check the original dashboard, quotes and service health again.

### Price recovery and execution trials

Use the app release lock for the full change. Check for pending orders or open positions across the collector, practice accounts and private desk. Prefer the beginning of a round before new purchases can start. Save each running image ID and tag it for rollback, including an older `quiet` image if different. Retain both Compose files, all ledgers, journals and cohort starts. Never copy account credentials into a test or a release bundle.

This upgrade changes all three practice services. With the tested images loaded, use `docker compose -f deploy/proxmox-vm/compose.public.yaml up -d --no-build --no-deps --wait collector quiet comparisons` and separately `docker compose -f apex_live/compose.yaml up -d --no-build --no-deps --wait desk`. Leave Caddy untouched. Verify health, fresh quotes, the original 5 and 25 account IDs and history, seven new accounts in `data/quiet-comparisons/execution_v2.sqlite3`, and the desk's previous connection and stop state. Allow for an incomplete first round. Do not start trading as a release test.

Before switching versions ensure all seven older execution accounts are idle. Preserve `execution.sqlite3` and its journals. Version 2 uses new account IDs and a separate file with no balance transfers. Check `execution_version` equals 2, record the UTC changeover and compare the before and after history of the 30 continuing accounts and the seven retired accounts. The collector counts silence and stale refreshes separately from startup. The reader rebuilds recent price history on reconnect. These changes affect which prices are usable across all groups.

Each practice directory has its own `observations.sqlite3` for feed quality and skipped signals. This history starts with the upgrade. If unavailable, the worker retries after a minute and keeps handling prices. On rollback, restore the recorded service images and manifests under the same lock after checking for new positions. Preserve all data, including the new execution and observation files. Earlier versions cannot manage trades opened in the new group or honor the private sales-only mode.

For a collector-only update, use the same checks and specify only `collector`. A healthy container can still fall behind. Check the change in usable price counts, late batches, reconnects and the longest pause during background replay. The collector with WebSocket access limits Python thread slices to a requested 0.1 ms while serving. It fetches up to 200 recent trades per market in one batch when SQLite supports JSON. Only the writer thread already holding the batch lock reuses it for each frame. Other threads still acquire the shared file lock. A reconnect obtains a new snapshot and cannot recover missed intermediate prices.

### Add the Paper site and recipe tests

This adds two services beside a running recorder. It restarts nothing that Live or a study depends on. Go one step at a time and watch four games after each. Stop the newest piece if the load stays at 3.0 for five minutes, or if two games in a row have far more late quotes than usual.

1. Take the release lock. Check that CI passed and that the three study fingerprints match the running studies. Record every container's image and start time.
2. Build the merged commit on another machine. Load the image here early in a game as `kalshi-btc-lab:site-1` and `kalshi-btc-lab:recipe-tests-1`. Don't move any existing tag. Bring the server's checkout to the same commit.
3. Create `data/site`, `data/recipe-tests`, `data/recipe-tests/report` and `data/recipe-tests/inbox`, each owned by UID 1000. Check the owner of `data/recipe-tests` itself, because the wallets go there. Create `secrets/site.env` with mode 600. It holds the same username and password hash as `runtime.env`, the same cookie, session and proxy settings, and its **own** new session secret. It holds no Kalshi key. Don't print the values.
4. Early in a game, run `up -d --no-build --no-deps recipe-tests` and watch. Then do the same for `site`. Neither is public yet.
5. When no analyst work is due, stop the analyst worker. Save a copy of the Caddy file, then write `reverse_proxy site:8000` into the **same** file. Validate and reload it: `docker exec kalshi-btc-lab-caddy caddy validate --config /etc/caddy/Caddyfile`, then `caddy reload` the same way. Read the file inside the container to be sure it changed.
6. Pin the analyst worker's exact image in `/srv/kalshi-btc-lab/images.yaml` and start it. Check its image, switches, spending limit and schedule.
7. Install the new [`kalshi-lab`](kalshi-lab) in `/usr/local/bin`. Older copies can restart the recorder.
8. Check sign-in, fresh prices, and that every other container still has its old start time.

To undo it, see [going back to the old pages](../../docs/practice/operations.md#going-back-to-the-old-pages).

### Add price history

This adds one program without a network, `price-history`, beside a running recorder. [What it saves](../../docs/practice/price-history.md). It reads finished recordings and writes only in its own folder. The recorder, Live and every study keep running, and no rule, key, port or setting changes.

1. Take the release lock and check that CI passed. Write down what runs now:
   ```bash
   docker ps -q | xargs docker inspect -f '{{.Name}} {{.Image}} {{.State.StartedAt}}' | sort > ~/before-price-history
   ```
2. Build the merged commit on another machine, and copy the file to the server. Don't move any existing tag.
   ```bash
   docker build -t kalshi-btc-lab:price-history-1 .
   docker save kalshi-btc-lab:price-history-1 | gzip > price-history-1.tar.gz
   ```
3. On the server, early in a game, load the image. Make the folders **before** anything uses them. Otherwise Docker makes them as root, and the program cannot write.
   ```bash
   docker load -i price-history-1.tar.gz
   sudo install -d -o 1000 -g 1000 -m 700 /srv/kalshi-btc-lab/data/price-history{,/report}
   ```
4. Look at what the new version changes in the shared file. The first command must print nothing. Keep the commit that the second one prints, for the way back.
   ```bash
   cd /srv/kalshi-btc-lab/app
   git status --porcelain
   git rev-parse HEAD
   git fetch origin
   git diff HEAD <full reviewed commit> -- deploy/proxmox-vm/compose.public.yaml
   ```
   Only the new program and one new line under `site` may show. If there is more, stop and release that part first, because every later restart uses this file. Then take the new version and its helper. This restarts nothing.
   ```bash
   git merge --ff-only <full reviewed commit>
   sudo install -m 755 deploy/proxmox-vm/kalshi-lab /usr/local/bin/kalshi-lab
   ```
5. Early in a game, start only this program:
   ```bash
   kalshi-lab start price-history
   ```
6. Check it after two minutes. The first line must say `healthy none`. The second command must show one new line and nothing else, so every other program still has its old image and start time. In the last one, `at` is recent and `saved` grows.
   ```bash
   docker inspect -f '{{.State.Health.Status}} {{.HostConfig.NetworkMode}}' kalshi-btc-lab-public-price-history-1
   docker ps -q | xargs docker inspect -f '{{.Name}} {{.Image}} {{.State.StartedAt}}' | sort | diff ~/before-price-history -
   sudo cat /srv/kalshi-btc-lab/data/price-history/report/status.json
   ```
   About five minutes after the next game ends, this prints that game:
   ```bash
   docker exec kalshi-btc-lab-public-price-history-1 python -m kalshi_btc_lab.price_history.show
   ```
   Watch four games. Stop the program if the load stays at 3.0 for five minutes, or if two games in a row have far more late quotes than usual.
7. Optional: the line **Price history** under **Settings** needs the new website too. This restarts only the website.
   ```bash
   docker tag kalshi-btc-lab:site-1 kalshi-btc-lab:site-1-before
   docker tag kalshi-btc-lab:price-history-1 kalshi-btc-lab:site-1
   kalshi-lab restart site
   ```

**The way back.** `kalshi-lab stop price-history` is enough. No other program needs it. **Keep `data/price-history`.** The program goes on from there when you start it again. If you did step 7, run `docker tag kalshi-btc-lab:site-1-before kalshi-btc-lab:site-1` and `kalshi-lab restart site`. To take the files back too, first run `docker rm kalshi-btc-lab-public-price-history-1`, then `git checkout -B main <the commit from step 4>` in the `app` folder, and install its `kalshi-lab` again as in step 4.
