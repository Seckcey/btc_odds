# Start here if you are an AI agent

Apex Odds Paper records Kalshi's 15-minute Bitcoin games (`KXBTC15M`) and tests buying rules on them with pretend money. It runs in Docker on the owner's own Linux computer. It never places an order.

## Pick your job

First look whether a copy already runs on the computer. This lists every recorder and changes nothing. A folder that ends in `/app/compose.yaml` is a private copy. `/srv/kalshi-btc-lab` is a server install.

```bash
docker ps -a --filter label=com.docker.compose.service=collector --format '{{.Names}}  {{.Status}}  {{.Label "com.docker.compose.project.config_files"}}'
```

Then open one guide and follow it from top to bottom. You don't need to read the rest of the repository.

| The owner wants… | Follow |
|---|---|
| Their own copy that keeps running | [Run your own copy](docs/practice/launch.md). 10 minutes, then one full game to prove that it records. |
| Their copy on the newest version | [Update a copy](docs/practice/update.md). 15 minutes. Data and running tests stay. |
| To know whether their copy works | `python3 check.py` in the copy's folder, then [problems and fixes](docs/practice/operations.md#routine-checks-and-recovery). No `check.py` there? [Add it](docs/practice/operations.md#routine-checks-and-recovery). That changes nothing else. On a server, use [this block](deploy/proxmox-vm/README.md#does-it-work). |
| To look around without a Kalshi account | [Try it offline](docs/practice/rehearsal.md) |
| A new Ubuntu server with its own web address | [The server installer](deploy/proxmox-vm/README.md) |
| To know what the pages and numbers mean | [Every page](docs/practice/dashboard.md) |
| You to test a recipe or read results | [From a script](docs/practice/script.md) |
| Prices and odds of past games, for a study of their own | [Price history](docs/practice/price-history.md) |
| A careful experiment | [Research workflow](docs/practice/research.md) |
| AI analysts that comment on the results | [Analysts](docs/practice/analysts.md). They cost real money. |
| A change to the code | [If you change the code](#if-you-change-the-code) |

## Run a block by its name

Work with the guides as files. A web page tool can shorten or change a block.

```bash
git clone --depth 1 https://github.com/Seckcey/btc_odds.git ~/apex-guides
```

Every block in the guides starts with its name, such as `# step: settings`. Some are very long. This shows a guide without what is inside them, which is all you need to follow it:

```bash
sed '/^# step: /,/^```$/{//!d}' ~/apex-guides/docs/practice/launch.md
```

Don't retype a block. This prints its name and runs it straight from its guide. If it prints nothing, the name or the guide is wrong.

```bash
cd ~/apex-guides && GUIDE=docs/practice/launch.md STEP=host && grep -x "# step: $STEP" "$GUIDE" &&
  bash <(sed -n "/^# step: $STEP\$/,/^\`\`\`\$/p" "$GUIDE" | sed '$d')
```

- **Give every block 15 minutes.** Building and starting take a few minutes, and many agent tools stop a command after two. Raise that limit, or run the block in the background. An update that is cut off halfway leaves the copy switched off.
- **This folder is only for reading,** so never start Docker in it. Is it already there from last time? Run `git -C ~/apex-guides pull` first.

## Ask the owner

For a new copy, you need only these things from them. Ask for all of them at once, and install the rest while you wait for the key. An update needs none of them.

1. **Which computer?** Linux, always on, 4 cores, 8 GB of memory and 100 GB of free disk space.
2. **Which time zone** should the pages show?
3. **A read-only Kalshi key** for this copy alone. They make it and [put it in place themselves](docs/practice/launch.md#5-add-the-kalshi-key). Send them the two commands for that as soon as step 3 has made the folder. Without a key, nothing useful is recorded.
4. **How will they open the pages?** On that computer, through SSH (then ask for the user name and address they sign in with), or at their own web address.

## Rules

1. **Paper only.** `apex_live/` is a separate app that trades real money. Don't start, copy or connect it unless the owner's task is Apex Live itself.
2. **Don't run `docker compose up` in a clone of this repository.** It uses fixed names, which can replace another copy, and gives the recorder too little memory. The guides give each copy its own names, ports and folders.
3. **Keep secrets out of sight.** Never print, paste or commit `runtime.env`, `first-login`, `owner-login`, `private-feed/`, `analyst-setup/`, or the full output of `docker compose config` or `docker inspect`. Never ask for a key or password in a chat.
4. **Leave the sign-in on and the ports private.** Both ports belong to `127.0.0.1`. For access from elsewhere, use SSH or an HTTPS proxy.
5. **Leave the AI analysts off** unless the owner asks for them and pays for them.
6. **One recorder for each data folder.** Every restart costs at least one game, so restart only for a reason.
7. **Never delete or edit a database, recording or lock file to make something start.** They are the owner's history. Find the cause.
8. **Never fill in missing prices.** A game with a gap is not counted. That is correct.
9. **Touch only this copy's containers.** No `docker system prune`, and no changes to other programs.
10. **Pretend results are not advice.** Say so when you report them. A good result never switches on real trading.

## Finished means

- [ ] `python3 check.py` ends with `Everything works.` It says that only after a full game came back clean. Programs that say `healthy` don't prove it.
- [ ] Every page opens after signing in.
- [ ] After an update, the running studies show the same codes and start times as before.
- [ ] The owner knows the folder, the version, how to open the pages, where a new copy's first password is, how long the disk will last, and what is still missing.

If something is not finished, say so plainly. Don't report `healthy` as success.

## If you change the code

- Python 3.12, no build step. [How to run the tests](docs/practice/maintenance.md). Pull requests run the same tests. Work on a branch and never test on a running copy.
- **Some files are the rules of running studies.** Changing one, even a comment, ends those studies on every copy that updates. The lists are in `rules_digest()` in [lab_plan.py](src/kalshi_btc_lab/lab_plan.py) and [recipe_tests/plan.py](src/kalshi_btc_lab/recipe_tests/plan.py), `VERSION` in [discovery/design.py](src/kalshi_btc_lab/discovery/design.py) and `MODULES` in [favorites/rules.py](src/kalshi_btc_lab/favorites/rules.py) and [value/rules.py](src/kalshi_btc_lab/value/rules.py). Compare the codes before and after your change.
- **Apex Live shows and uses the same recipes.** It reads them from the same files, so a new or changed recipe needs a look at both apps. [How Live follows](apex_live/README.md).
- Use invented prices and accounts in tests. This repository is public, so no real results, server names or keys.
- **Keep the guides true.** Other agents install from them. A new program, folder, port or setting goes into the settings step of [launch.md](docs/practice/launch.md#3-settings). [update.md](docs/practice/update.md) takes that step from the new version, so keep its name. Add a line to [What changed](docs/practice/update.md#what-changed) with every release.
