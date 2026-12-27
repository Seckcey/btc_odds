# Update a copy

[Start page for AI agents](../../AGENTS.md) · [Run your own copy](launch.md) · [Fix a problem](operations.md#routine-checks-and-recovery) · [Handbook](README.md)

This moves a private copy to the newest version. It works for every copy made with this repository's launch guide, whatever its age. Recordings, practice accounts, tests, the sign-in and the Kalshi key all stay.

The old version keeps recording while the new one is built. The switch takes about two minutes and costs one or two games. Plan 15 minutes, plus one full game to prove that it records.

- **Installed with the server installer?** If the files are in `/srv/kalshi-btc-lab`, use [Update a server](../../deploy/proxmox-vm/README.md#update-a-server) instead.
- **No copy yet?** Use [Run your own copy](launch.md).
- **An offline rehearsal?** Don't update it. [Make a new one](rehearsal.md).
- **Started with `docker compose up` in a clone of this repository?** Make a new private copy, and [move the old data into it](operations.md#backup-and-restore).

Run the blocks in order, exactly as they are, in Bash. An agent can [run a block by its name](../../AGENTS.md#run-a-block-by-its-name) instead of retyping it. Each one stands alone and stops at the first error. If the copy uses another place than `~/paper-work`, run `export PAPER_PARENT=FOLDER` before every block.

### 1. Find the copy

```bash
# step: find
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
docker info > /dev/null
PARENT=${PAPER_PARENT:-$HOME/paper-work}
mkdir -p "$PARENT"
PARENT=$(realpath "$PARENT")
if [ ! -e "$PARENT/current" ]; then
  mapfile -t FOUND < <(docker ps -a --filter label=com.docker.compose.service=collector --filter label=com.docker.compose.oneoff=False \
    --format '{{.Label "com.docker.compose.project.config_files"}}\t{{.Status}}' | sed -n 's|/app/compose.yaml[^\t]*||p')
  HERE=()
  for copy in "${FOUND[@]}"; do if [[ "$copy" == "$PARENT"/* ]]; then HERE+=("$copy"); fi; done
  if [ "${#HERE[@]}" -gt 0 ]; then FOUND=("${HERE[@]}"); fi
  # One copy is clear, unless you named a folder and it is somewhere else.
  if [ "${#FOUND[@]}" -ne 1 ] || { [ -n "${PAPER_PARENT:-}" ] && [ "${#HERE[@]}" -eq 0 ]; }; then
    printf '%s\n' "Private copies on this computer: ${#FOUND[@]}" "${FOUND[@]}"
    stop "Ask the owner which one to update. Then run: ln -s FOLDER $PARENT/current"
  fi
  ln -s "${FOUND[0]%%$'\t'*}" "$PARENT/current"
fi
cd "$(realpath "$PARENT/current")"
[ -O . ] || stop "This copy belongs to $(stat -c %U .). Run every block as that user."
echo "Folder   $PWD"
[ ! -d previous ] || stop "Its last update is still open. Do step 4. If the copy works, go on to step 6. If not, do step 5."
PROJECT=$(basename "$PWD" | tr '[:upper:]' '[:lower:]')
for need in app/compose.yaml own.yaml revision runtime.env data/state/kalshi_lab.sqlite3; do
  [ -s "$need" ] || stop "This folder is not a full copy. Missing: $PWD/$need"
done
[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$PROJECT-collector")" = "$PROJECT" ] ||
  stop "The recorder is not named after this folder. Someone changed this copy by hand, so stop here."
[ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$PROJECT-collector")" != none ] ||
  stop "This is an offline rehearsal. Make a new one instead."
WRITES=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data/state"}}{{.Source}}{{end}}{{end}}' "$PROJECT-collector")
[ "$(realpath "$WRITES")" = "$PWD/data/state" ] ||
  stop "The recorder writes to $WRITES, not to this folder. Find out which folder is the real copy."
echo "Version  $(cat revision)"
echo "Newest   $(git ls-remote https://github.com/Seckcey/btc_odds.git refs/heads/main | cut -f1)"
echo "Programs $(docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Label "com.docker.compose.service"}}' | sort | xargs)"
echo "Clock    in step: $(timedatectl show -p NTPSynchronized --value 2> /dev/null || echo unknown)"
echo "Memory   $(awk '/^MemTotal/ {printf "%.0f GB", $2 / 1000000}' /proc/meminfo), disk $(df --output=avail -h . | tail -1 | tr -d ' ') free"
)
```

If both versions are the same, there is nothing to do.

- **Memory.** The new settings let the recorder use up to 4 GB. The computer should have 8 GB. If it has less, ask the owner to add some first.
- **Clock.** It must say `yes`. If not, run `sudo timedatectl set-ntp true` or ask the owner to. A wrong clock ruins every game.
- **Your own changes.** The update writes a new `own.yaml` with the images, the container name, the key folder and the recorder's limits. Step 2 tells you if anything else is in there, such as another network. Then look at those lines and put the same settings into a file called `local.yaml` beside it, together with the lines that they belong to. Leave out a line that mounts the Kalshi key at `/run/market`, because the new file already does that. If no other line is left, write only `services: {}`. No update touches `local.yaml`. For example:

  ```yaml
  services:
    collector:
      networks: [default, my-network]
  networks:
    my-network: {external: true}
  ```

### 2. Prepare the new version

The old version keeps recording during this step. The step also compares the rules of every study, so that no running one gets lost without the owner's OK.

```bash
# step: prepare
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
umask 077
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
PROJECT=$(basename "$PWD" | tr '[:upper:]' '[:lower:]')
exec 9> .lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
[ ! -d previous ] || stop "The last update is still open. Do step 4. If the copy works, go on to step 6. If not, do step 5."

KEY=$(sed -n 's/^KALSHI_PRIVATE_KEY_PATH=//p' runtime.env | tr -d "\"'")
if [ -n "$KEY" ] && ! { [ "$KEY" = "/run/market/${KEY##*/}" ] && [ -s "private-feed/${KEY##*/}" ]; }; then
  echo "The Kalshi key is not where the new version looks for it. Copy it to private-feed/reader.pem"
  stop "and set KALSHI_PRIVATE_KEY_PATH=/run/market/reader.pem in runtime.env. Then run this again."
fi
BACKUP_KB=$(du -skL --exclude=raw data | cut -f1)
[ "$(df --output=avail -k . | tail -1)" -ge $((BACKUP_KB + 8000000)) ] ||
  stop "Not enough free disk space for the new version and a backup of $((BACKUP_KB / 1000000)) GB."

if [ ! -d source/.git ]; then
  git init -q source
  git -C source remote add origin https://github.com/Seckcey/btc_odds.git
fi
git -C source fetch -q --depth 1 origin main
NEW=$(git -C source rev-parse FETCH_HEAD)
if [ "$NEW" = "$(cat revision)" ]; then echo "This copy already has the newest version."; exit 0; fi
rm -rf next
mkdir -p next/app
git -C source -c core.autocrlf=false archive "$NEW" \
  Dockerfile .dockerignore requirements.lock.txt pyproject.toml compose.yaml \
  .env.example src tests deploy/proxmox-vm/analyst_setup.py | tar -x -C next/app
# The new version's own settings step, taken from its launch guide.
git -C source show "$NEW:docs/practice/launch.md" | sed -n '/^# step: settings$/,/^```$/p' | sed '$d' > next/settings.sh
bash -n next/settings.sh
grep -q '^cat > own.yaml' next/settings.sh

# A copy from an older guide has no helpers yet. Going back needs them too, so it gets them now.
helper() { sed -n "/^cat > $1 <<'$2'\$/,/^$2\$/p" next/settings.sh | sed '1d;$d'; }
[ -s shell.sh ] || helper shell.sh EOF > shell.sh
helper check.py PY > check.py
helper own.yaml EOF > next/own.yaml

bash -c 'set -eu; source ./shell.sh; pc config -q'

# The update replaces own.yaml. Lines there that no guide wrote are the owner's. This shows only their numbers.
# A mount of this copy's key folder doesn't count, also with its full path. The new own.yaml mounts the whole folder.
HERE=$(sed 's/[][\.*^$+?(){}|#]/\\&/g' <<< "$PWD")  # As a pattern, so that a dot is only a dot.
IMAGE="\"?($PROJECT:[0-9a-f]+|\\\$\{PAPER_IMAGE[^}]*\})\"?"
MINE=$(grep -nvxFf <(cat next/own.yaml; git -C source show "$(cat revision):docs/practice/launch.md" 2> /dev/null) own.yaml |
  grep -vE "^[0-9]+:( *(#.*)?|services:| +[a-z_-]+:| +[a-z-]+: *\{image: *$IMAGE\}| +image: *$IMAGE| +container_name: *\"?$PROJECT-collector\"?| +- *[\"']?(\./\.\.|$HERE)/private-feed[/:].*)$" |
  cut -d: -f1 | paste -sd ' ' - || true)
if [ -n "$MINE" ] && [ ! -f local.yaml ]; then
  stop "Lines $MINE in own.yaml are your own, and the update drops them. Put the same into local.yaml, as step 1 says. Then run this again."
fi
(  # Do the new files fit together, also with local.yaml?
  source ./shell.sh
  export PAPER_IMAGE="$PROJECT:${NEW:0:12}"
  FILES=(-f next/app/compose.yaml -f next/own.yaml)
  if [ -f local.yaml ]; then FILES+=(-f local.yaml); fi
  docker compose --env-file /dev/null -p "$PROJECT" "${FILES[@]}" config -q
)

docker build -t "$PROJECT:${NEW:0:12}" next/app
python3 check.py --fits "$PROJECT:${NEW:0:12}" || {
  [ $? -eq 3 ] || exit 1
  [ "${STUDIES_MAY_END:-}" = "${NEW:0:12}" ] || stop "Only if the owner lets them end: export STUDIES_MAY_END=${NEW:0:12} and run this again."
}

echo "$NEW" > next/revision
docker image inspect -f '{{.Id}}' "$PROJECT:${NEW:0:12}" > next/image-id
if [ -n "$MINE" ]; then echo "Lines $MINE in own.yaml are your own. From now on they come from local.yaml, so make sure that they are all in there."; fi
echo "Ready to switch to $NEW"
)
```

**It says `STOP`?** Then the new version has other rules for the studies that it names, and nothing was changed. **Every copy on `1c1fbbd` or older gets this once,** because the version after it has a new list of recipes. Going on means:

- **Fair test and recipe tests:** a running one ends for good. Its results so far stay on its page.
- **Research:** the study in progress closes as interrupted, and a new one begins. Its games stay on record.
- **Five-minute favorites and Cheap leaders:** the program refuses to start, so its accounts stand still. The version after `1c1fbbd` knows the older favorites and goes on with them, so it doesn't name them.

Read [What changed](#what-changed), tell the owner which studies would end, and ask. Only with their OK, do what its last line says.

### 3. Switch

Start this in the first two minutes after a quarter hour (12:00, 12:15 and so on). Then only the game that has just begun is lost. Run `python3 check.py` in the copy's folder a few minutes before. If it shows a study that `starts` with that game, wait for a later one.

Did step 1 list `analysts` among the programs? Then look in Settings whether the AI analysts are paused. If not, press **Pause all calls** and wait until none of them is working. An interrupted call may still cost money, and it is never repeated. After step 4, let them go on only if they were not paused before.

```bash
# step: switch
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
umask 077
PAPER_PARENT=$(realpath "${PAPER_PARENT:-$HOME/paper-work}")
cd "$(realpath "$PAPER_PARENT/current")"
PROJECT=$(basename "$PWD" | tr '[:upper:]' '[:lower:]')
exec 9> .lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
[ ! -d previous ] || stop "An earlier switch is still open. Do step 4. If the copy works, go on to step 6. If not, do step 5."
[ -s next/image-id ] && [ -d next/app ] || stop "Do step 2 first."
[ "$(docker image inspect -f '{{.Id}}' "$PROJECT:$(cut -c1-12 next/revision)")" = "$(cat next/image-id)" ] ||
  stop "The new image is not the one from step 2. Do step 2 again."
WRITES=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data/state"}}{{.Source}}{{end}}{{end}}' "$PROJECT-collector")
[ "$(realpath "$WRITES")" = "$PWD/data/state" ] || stop "The recorder writes to $WRITES, not to this folder."
python3 check.py > before.txt || true
grep -qE '^(Everything works|Good so far|Look at)' before.txt || stop "The check could not read this copy. Nothing was changed."

# Everything that going back needs.
rm -rf previous.new last-backup
mkdir previous.new
docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Label "com.docker.compose.service"}}' > previous.new/running
grep -qx collector previous.new/running || stop "The recorder is off. Start this copy first."
for part in own.yaml revision site-port shell.sh check.py paper.py; do
  if [ -e "$part" ]; then cp -p "$part" previous.new/; fi
done
docker inspect -f '{{.Image}}' "$PROJECT-collector" > previous.new/image-id
date +%s > previous.new/stopped
mv previous.new previous

trap 'echo "The switch stopped halfway. Go back with step 5."' ERR
# By its name alone. So no other Compose file can get in the way.
(cd / && env -u COMPOSE_FILE -u COMPOSE_PROFILES docker compose -p "$PROJECT" down --timeout 90)
mv app previous/
mv next/app .
cp next/revision next/image-id .
PAPER_PARENT=$PAPER_PARENT bash next/settings.sh
# Everything except the recordings, before the new version touches it.
rm -f backup-*.part
FILE="backup-$(date -u +%Y%m%d-%H%M%S).tar"
SUM=$(tar -h --exclude=data/raw -cf - data -C previous revision | tee "$FILE.part" | sha256sum)
mv "$FILE.part" "$FILE"
echo "${SUM%% *}  $FILE" > last-backup  # With its checksum, which shows later whether it is still the same.
source ./shell.sh
EXTRA=()
if grep -qx analysts previous/running; then EXTRA=(--profile analysts); fi
pc "${EXTRA[@]}" up -d --no-build --wait --wait-timeout 300 ||
  stop "Not everything is healthy yet. Wait two minutes and run the start step of the install guide. Then do step 4."
pc ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'
echo "Website port $(cat site-port)"
)
```

Expect eleven services, all `healthy`. `value` is new after `1c1fbbd`, and `price-history` after `8c73ded`. A busy computer can need longer. The block then tells you to run [the start step](launch.md#6-start). That is no reason to go back.

**The pages may have moved.** In versions before `000e71e`, the recorder showed the pages on the port in the `port` file. Now the website has its own port, in the `site-port` file. Point the tunnel, bookmark or proxy at that one. The username and password are the same, and everyone signs in once more.

### 4. Check it

Wait one minute, then:

```bash
# step: check
(
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
python3 check.py | tee after.txt || true
GOOD=yes
grep -qE '^(Everything works|Good so far)' after.txt || GOOD=no
studies() { sed -n '/^Studies/,/^$/p' "$1" | sed '/none is running$/d; s/ starts / since /g'; }
echo
if diff <(studies before.txt) <(studies after.txt); then echo "Every study goes on as before."; else
  echo "Lines with < are from before the switch, lines with > from now. Tell the owner."
  GOOD=no
fi
if [ -s previous/stopped ]; then
  AGAIN=$(docker inspect -f '{{.Created}}' "$(basename "$PWD" | tr '[:upper:]' '[:lower:]')-collector")
  echo "Games that the switch cut short: $(($(date -d "$AGAIN" +%s) / 900 - $(cat previous/stopped) / 900 + 1))"
fi
[ "$GOOD" = yes ]
)
```

- [ ] No line says `PROBLEM`. If a program is still `starting` or `unhealthy`, wait three minutes and check again.
- [ ] It says `Every study goes on as before.` If it shows lines instead, a study has started, ended or changed since the switch. Find out which, and tell the owner. After a `STOP` in step 2 it always shows some. Coming from `1c1fbbd` or older, these are right:
  - **Research** has another code and the next study number. It still shows the old ones until its program has had a turn. That takes a few minutes, or longer on a busy computer.
  - **Favorites** has another code and still the old start.
  - **Cheap leaders** is new.
  - A **Fair test** or **recipe test** that ran before is gone from the list.
- [ ] Every page opens. `python3 paper.py` in the copy's folder signs in and opens them all. It takes the password from the file `first-login` or `owner-login`. A copy from an older guide can have neither. Then the owner runs it in a terminal and types the password, or looks at the pages in a browser.
- [ ] The first game that started after the switch comes back `clean`. Wait until three minutes after it ends and check again. Only when it says `Everything works.` is the update finished.

**Late prices at first.** If something is missing or does not add up when the recorder starts, such as a lost trade file, it reads all of them again. A young copy needs a few seconds for that. A copy with months of history can need over 20 minutes, and prices can be late until it ends. If the first game is not clean, wait for the second or third before you decide that something is wrong. The line `games` counts these too.

**To test more,** [read the results](script.md#read-the-results) with a script. With the owner's OK, also [start a small recipe test](script.md#start-a-test) and stop it again.

Then tell the owner the old and new version, the check result, whether the studies went on, how many games were cut short or not clean, and the website port.

### 5. Go back

Only if the switch stopped halfway, or if the new version does not work and [the list of problems](operations.md#routine-checks-and-recovery) does not help. Save the messages first with `pc logs --tail 200 > logs.txt`, after `source ./shell.sh`. They are private. If the AI analysts are on, pause them first, as in step 3. Before they go on, look at the chosen models in Settings. A version before `f976816` doesn't know Opus 5.6.

```bash
# step: back
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
cd "$(realpath "${PAPER_PARENT:-$HOME/paper-work}/current")"
PROJECT=$(basename "$PWD" | tr '[:upper:]' '[:lower:]')
exec 9> .lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
[ -d previous ] || stop "There is no earlier version to go back to."
if [ "$(docker inspect -f '{{.Image}}' "$PROJECT-collector" 2> /dev/null || true)" != "$(cat previous/image-id)" ]; then
  # Research never goes on with a study from other rules. If the newer version began one, the folder from before the switch comes back.
  study() {  # The rules of the newest study in a folder. Nothing if there is no study yet, and an error if its file is damaged.
    [ ! -e "$1/research.db" ] || python3 -c 'import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]: sys.exit("This database is damaged: " + sys.argv[1])
begun = db.execute("SELECT 1 FROM sqlite_master WHERE name=?", ("cohorts",)).fetchone()
print(*(begun and db.execute("SELECT version FROM cohorts ORDER BY id DESC").fetchone() or ()))' "$1/research.db"
  }
  rm -rf data.new
  mkdir data.new
  if [ -s last-backup ]; then  # Without a backup the new version never started.
    BACKUP=$(awk '{print $NF}' last-backup)
    { [ "$(wc -w < last-backup)" = 1 ] || sha256sum --status -c last-backup > /dev/null; } &&  # An older switch noted only the name.
      NAMES=$(tar -tf "$BACKUP") &&
      { ! grep -q '^data/discovery/' <<< "$NAMES" || tar --no-same-owner -C data.new -xf "$BACKUP" data/discovery; } &&
      EARLIER=$(study data.new/data/discovery) ||
      { rm -rf data.new; stop "Nothing was changed. Research's folder from before the switch can't be read from $BACKUP. Is the file still there, and is there enough free disk space? If you can't solve it, ask the owner."; }
  fi
  (cd / && env -u COMPOSE_FILE -u COMPOSE_PROFILES docker compose -p "$PROJECT" down --timeout 90)
  if [ -d data.new/data/discovery ] && { ! NOW=$(study data/discovery) || [ "$NOW" != "$EARLIER" ]; }; then
    if [ -d data/discovery ]; then
      ASIDE=discovery-$(date -u +%Y%m%d-%H%M%S)
      mv data/discovery "$ASIDE"
      echo "Research is back where it was before the switch. What it did since then is in $ASIDE"
    fi
    mv data.new/data/discovery data/
  fi
  rm -rf data.new
fi
if [ -d previous/app ]; then
  if [ -d app ]; then mkdir -p next; rm -rf next/app; mv app next/; fi
  mv previous/app .
fi
for part in own.yaml revision image-id site-port shell.sh check.py paper.py; do
  if [ -e "previous/$part" ]; then cp -p "previous/$part" .; fi
done
# An old version without a website must not keep its port. Its pages are the recorder's, and paper.py can't open those.
for part in site-port paper.py; do [ -e "previous/$part" ] || rm -f "$part"; done
# An old version may see only the key file it started with. This shows it the whole folder, in case the key is a new one.
HERE=$(sed 's/[][\.*^$+?(){}|#]/\\&/g' <<< "$PWD")  # As a pattern, so that a dot is only a dot.
sed -i -E "s#^( *- *)[\"']?(\./\.\.|$HERE)/private-feed/[^:]+:/run/market/[^:]+:ro[\"']?\$#\1./../private-feed:/run/market:ro#" own.yaml
# With only 1 GB its recorder ran out of memory again and again. So it keeps the new limits.
grep -qE '^ +(mem_limit|memswap_limit|cpus|deploy):' own.yaml ||
  sed -i -E 's/^( +)container_name: .*-collector.*$/&\n\1mem_limit: 4096m\n\1memswap_limit: 4096m\n\1cpus: 2.0/' own.yaml
source ./shell.sh
docker tag "$(cat previous/image-id)" "$PAPER_IMAGE"
mapfile -t RAN < previous/running  # Only these start again.
pc up -d --no-build --no-deps --wait --wait-timeout 300 "${RAN[@]}" ||
  stop "Not everything is healthy yet. Wait two minutes and run this block again."
[ "$(docker inspect -f '{{.Image}}' "$PROJECT-collector")" = "$(cat previous/image-id)" ] || stop "The recorder does not run the old version. Ask the owner."
rm -r previous
pc ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'
)
```

Then do step 4 again. The recorder keeps its new memory limit. Any other problem that the old version had is back, and `before.txt` shows it. The data stays as it is, so nothing recorded since the update is lost. Only Research can get its earlier folder back, and it catches up from the recordings. A Fair test or recipe test that the update ended stays ended. To try the update again, repeat step 3.

Does the old version have no `site` program? Then its pages are back on the port in the `port` file, and there is no `paper.py`. So the owner looks at them in a browser. It also has no recipe tests, so any that you started meanwhile stand still.

Does it have no `price-history` or no `value`? Then that program is gone, and what it saved stays in its folder in `data`. The next update goes on from there. `price-history` catches up from the recordings. For Cheap leaders, the games in between count as missing.

**Only if a database does not open** on the old version either, and only after the owner agrees, put back the data from just before the switch. Everything recorded since then stays in a folder of its own, but the copy no longer uses it.

```bash
# step: old-data
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
umask 077
exec 9> .lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
[ -s last-backup ] || stop "The last switch stopped before its backup, so it never touched the data."
FILE=$(awk '{print $NF}' last-backup)
# An older switch noted only the name, without a checksum.
[ "$(wc -w < last-backup)" = 1 ] || sha256sum --status -c last-backup > /dev/null || stop "$FILE is damaged or gone. Don't use it."
rm -rf data.new
[ "$(tar -xOf "$FILE" revision)" = "$(cat revision)" ] || stop "$FILE is from another version."
[ "$(df --output=avail -B1 . | tail -1)" -gt "$(stat -c %s "$FILE")" ] || stop "Not enough free disk space."
# Unpack it beside the data and check it, while the copy still runs.
mkdir data.new
tar --no-same-owner --strip-components=1 -C data.new -xf "$FILE" data
python3 check.py --databases data.new
pc --profile analysts down --timeout 90
ASIDE=data-$(date -u +%Y%m%d-%H%M%S)
mkdir "$ASIDE"
echo "The data from before this step goes to $ASIDE"
find data -mindepth 1 -maxdepth 1 ! -name raw -exec mv -t "$ASIDE" {} +
find data.new -mindepth 1 -maxdepth 1 -exec mv -t data {} +
rmdir data.new
pc up -d --no-build --wait --wait-timeout 300
echo "The copy uses $FILE"
)
```

### 6. Tidy up

After a good day, remove the old version. This refuses as long as the check finds a problem. If step 4 showed a difference in the studies, ask the owner first. Keep the backup until they say it can go.

```bash
# step: tidy
(
set -euo pipefail
stop() { echo "$*"; exit 1; }
source "${PAPER_PARENT:-$HOME/paper-work}/current/shell.sh"
exec 9> .lock && flock -n 9 || stop "Another step is still running here. Wait until it has ended."
if [ -d previous ] && cmp -s revision previous/revision; then stop "The switch never got to the new version. Do step 5, then step 3 again."; fi
python3 check.py > after.txt || stop "The check finds a problem. Keep the old version until it is solved."
grep -q '^Everything works' after.txt || stop "No full game was clean yet. Keep the old version until then."
rm -rf previous next
# Only this copy's own images, without the one it runs on.
docker images "$PROJECT" --format '{{.Repository}}:{{.Tag}}' | { grep -vxF "$PAPER_IMAGE" || true; } | xargs -r docker image rm
ls -lh backup-*.tar
)
```

## What changed

All of these except the one after `1c1fbbd` keep running studies going. "Version" is the start of the commit in your `revision` file.

| Version | Released | What is new | What it means for a copy |
|---|---|---|---|
| `3197a0c` | Dec 21, 2026 | First launch guide | |
| `701d6cb`, `1cee5e5` | Dec 21 | A new game is picked up sooner. Failed games come with a reason. | More clean games |
| `c5f54f6` | Dec 21 | Five-minute favorites | One more program, `favorites` |
| `f976816` | Dec 21 | Opus 5.6 as an analyst | Only matters if the AI analysts are on |
| `000e71e` | Dec 21 | Five new pages, and [your own recipe tests](dashboard.md#test-a-recipe--testsnew) | Two more programs, `site` and `recipe-tests`. The pages move to their own port. |
| `a43f566`, `9c02724` | Dec 22 | The recorder no longer counts every saved trade again for each new one | Far fewer late prices. Uses up to 128 MB more memory. |
| `3cdec63` | Dec 22 | **Compare → Everything** lists every account | |
| After `26088f6` | Dec 22 | [A start page for AI agents](../../AGENTS.md) and new guides. The program is the same. | The recorder may use 4 GB instead of 1 GB, which stops its crashes. New helpers `shell.sh`, `check.py` and `paper.py`. |
| After `40526a2` | Dec 23 | The update accepts a key mount with a full path, and `paper.py` also finds the password in `owner-login`. The program is the same. | Nothing. A copy on `40526a2` doesn't need an update for this. |
| After `41e7941` | Dec 23 | `quiet`, `comparisons` and `lab` no longer end when SQLite wrongly calls the recorder's database read-only. They ask again. | Fewer lost games. From then on, a game that such an error would have spoiled counts in the running studies too. These three need the Compose file and the image of the same version. Both update guides switch them together. |
| After `749a0ad` | Dec 23 | `recipe-tests` asks again too after this error, as Apex Live now does. | A game that such an error would have spoiled counts in running recipe tests from then on. `recipe-tests` also needs the Compose file and the image of the same version. On a server it has an image of its own, `recipe-tests-1`. Both update guides switch everything together. If you release one part at a time, switch that image first and the Compose file after it. |
| After `8fb62e7` | Dec 23 | The recorder pauses for less time while it archives a finished game. A restart reads every old archive again only if something is missing or does not add up. | Should mean more clean games. While the recorder runs its fair-value strategy, which needs a Kalshi key, the replay and walk-forward reports no longer refresh by themselves. [Two commands](interfaces.md#command-line) still make them. |
| After `01fbb43` | Dec 23 | The home page no longer loses the price to beat for a second when SQLite wrongly calls the recorder's database read-only. It asks again too, and so does **Compare**. | Only what these pages show. It can wait for your next update. |
| After `8c73ded` | Dec 24 | [Price history](price-history.md): the prices, odds and distance from the target of every game, in 30-second steps, for your own studies | One more program, `price-history`, and one more folder, `data/price-history`. The settings step makes the folder. It also works through the recordings that you already have, when the computer has time. It only reads what the recorder saved. On a server it has an image of its own, `price-history-1`, and [can be added](../../deploy/proxmox-vm/README.md#add-price-history) without restarting anything else. |
| After `1c1fbbd` | Dec 2026 | A new list of [33 recipes](recipes.md). 17 are new, the [Cheap leaders](recipes.md#cheap-leaders). 16 stay, and 41 are gone. | **Step 2 says `STOP`.** Running Fair tests and recipe tests end, and Research begins a new study. The 16 keep their money, their trades and their start. The records of the other 41 stay in their files, but no page shows them. One more program, `value`, and one more folder, `data/value`. Your own tests and the Fair test can use the [four recipes for calm prices](recipes.md#when-prices-are-calm). |
| After `a1f8559` | Dec 26 | Only [Apex Live](../../apex_live/README.md) is new: a slot's results start with its recipe, you can set them to zero, and the desk shows how much money is left for a slot. | Nothing. A copy doesn't need an update for this. |
