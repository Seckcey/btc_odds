"""What price history costs on games as busy as real ones. Every price is made up. This is a measurement, not a test.

    python tests/price_history_load.py measure FOLDER [GAMES] [MESSAGES]
        Write finished games as fast as it goes, save them with the real program, and print time, memory and size for each game.
    python tests/price_history_load.py beside FOLDER [MINUTES] [TURNS]
        Play a game at real speed for the practice reader. The program works on finished games in every second turn.
        Prints how old the reader's prices were with and without it. Uses the games that `measure` left in FOLDER.

FOLDER must be empty or left by an earlier run. Never point it at a real copy.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from kalshi_btc_lab.lab_plan import PERIOD, boundary, read
from kalshi_btc_lab.time_utils import utc_iso, utc_now
from price_history_recorder import BOOK, INDEX, REST_TRADES, TRADES, Story, World
from site_load import TICK, Busy

FIRST = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
MESSAGES, DEALS = 605_000, 10  # Book messages in a busy game, and how many times the stand-in's 740 trades.
ENV = os.environ | dict(PYTHONPATH=os.pathsep.join([str(Path(__file__).parents[1] / "src"), str(Path(__file__).parent)]))

SAVE = """
import json, re, sys, time
from datetime import datetime
from pathlib import Path
from kalshi_btc_lab.price_history.worker import Worker
home, root, now = Path(sys.argv[1]), Path(sys.argv[2]), datetime.fromisoformat(sys.argv[3])
size = lambda: {n: sum(f.stat().st_size for f in home.rglob(n + "*") if f.is_file()) for n in ("samples.sqlite3", "results.sqlite3")}
worker, idle, took = Worker(home, root), 0, []
while idle < 3:
    files, started = len(list(home.rglob("*.csv.gz"))), time.monotonic()
    saved = worker.step(now)
    idle = 0 if saved else idle + 1
    if len(list(home.rglob("*.csv.gz"))) > files:
        took.append(dict(seconds=round(time.monotonic() - started, 2), **size()))
worker.close()
print(json.dumps(dict(games=took, end=size(), memory_mb=round(int(re.search(r"VmHWM:\\s+(\\d+)", Path("/proc/self/status").read_text())[1]) / 1024),
                      processor_seconds=round(time.process_time(), 1), changes=[f.stat().st_size for f in home.rglob("*.csv.gz")])))
"""

READ = """
import sys
from pathlib import Path
from kalshi_btc_lab import quiet_worker, start_reader
quiet_worker.INPUT, quiet_worker.OUTPUT = Path(sys.argv[1]), Path(sys.argv[1]) / "quiet"
start_reader.main(["quiet_worker"])
"""

AGAIN = """
import os, shutil, sys
from datetime import datetime
from pathlib import Path
from kalshi_btc_lab.price_history.worker import Worker
home, root, now = Path(sys.argv[1]), Path(sys.argv[2]), datetime.fromisoformat(sys.argv[3])
os.nice(15)  # As the program itself does.
while True:
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir()
    worker = Worker(home, root)
    while worker.step(now):
        pass
    worker.close()
"""


class Full(Busy):
    """The busy game with every field that the recorder adds, because reading them takes time too."""

    def wrap(self, now, kind, msg, last):
        self.seq += 1
        clock, sent = 1_000_000_000_000 + self.seq, int(now.timestamp() * 1000) - 40
        extra = dict(batch_eval_boundary=last, adapter_proc_seq=self.seq, adapter_mono_ns=clock)
        if last and self.seq % 3:
            extra |= dict(eval_gate_mono_ns=clock, eval_outcome="coalesced_skip")
        elif last:
            extra |= dict(eval_gate_mono_ns=clock, eval_completed_mono_ns=clock, eval_outcome="evaluated", eval_fee_confirmed=True, eval_fee_multiplier="1")
        extra |= dict(eval_schema_version=2, ticker_active=True, batch_post_degraded=False, l2_clear_gen=1, l2_batch_id=self.seq)
        body = dict(type=kind, sid=1, seq=self.seq, msg=dict(market_ticker=self.ticker, **msg))
        body |= dict(sending_ts_ms=sent) if kind == "orderbook_snapshot" else {}
        if kind == "orderbook_delta":
            body["msg"]["ts_ms"] = sent
        return json.dumps(dict(schema_version=1, session_id="load", received_at_utc=utc_iso(now), monotonic_ns=clock, **extra, ws_message=body), separators=(",", ":")) + "\n"


def write(world, opened, messages):
    """One finished game. Its other streams are the stand-in's, with more trades."""
    game, rest = Full(opened, messages), Story(opened, pace=300)
    path = world.root / f"raw/date={opened.date()}/market={game.ticker}/{BOOK}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for i in range(round(900 / TICK)):
            f.write("".join(game.lines(opened + timedelta(seconds=i * TICK), i * TICK)))
    events = [e for e in rest.events if e.stream != BOOK and (e.stream != INDEX or 0 <= e.second < 900)]
    deals = [e for e in events if e.stream in (TRADES, REST_TRADES)]
    for n in range(1, DEALS):
        for e in deals:
            body = json.loads(json.dumps(e.body))
            for trade in body.get("trades") or [body["msg"]]:
                trade["trade_id"] += f"-{n}"
            events.append(type(e)(e.second, e.stream, body, e.extra, e.session))
    world.write(rest, events)
    world.market(rest)
    world.settle(rest)
    for group in ("quiet", "trials"):
        world.observed(rest, group)
    raw = path.stat().st_size
    world.seal(rest)
    print(f"{game.ticker}: {game.seq} book messages, {raw / 1e6:.0f} MB, packed {world.file(rest, BOOK).stat().st_size / 1e6:.0f} MB", flush=True)
    return rest


def index(world, days=2):
    """The index file has every second of a day, and a game at the start of a day needs two of them."""
    for day in range(days):
        path = world.root / f"raw/date={(FIRST - timedelta(days=day)).date()}/market=_global/{INDEX}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        start = (FIRST - timedelta(days=day)).replace(hour=0)
        with path.open("w") as f:
            for second in range(int((FIRST - start).total_seconds()) if day == 0 else 86_400):
                own = start + timedelta(seconds=second)
                average = dict(value=f"{87_000 + second % 97:.8f}", window_size=60)
                f.write(json.dumps(dict(
                    schema_version=1, session_id="load", received_at_utc=utc_iso(own + timedelta(milliseconds=300)), monotonic_ns=second, batch_eval_boundary=True,
                    adapter_proc_seq=second, adapter_mono_ns=second, eval_schema_version=2, l2_clear_gen=1, brti_eval_decisions={}, ws_message=dict(
                        type="cfbenchmarks_value", sid=3, seq=second, msg=dict(index_id="BRTI", data=json.dumps(dict(
                            type="value", id="BRTI", time=int(own.timestamp() * 1000), value=f"{87_000 + second % 101}.12")),
                            avg_60s_data=average, last_60s_windowed_average_15min=average))), separators=(",", ":")) + "\n")


def games_in(folder):
    return len(list((folder / "finished/raw").glob(f"date=*/market=K*/{BOOK}.jsonl.gz")))


def soon(count):
    """Three minutes after the last of these games closed, in their own time."""
    return (FIRST + count * PERIOD + timedelta(minutes=3)).isoformat()


def measure(folder, games=3, messages=MESSAGES):
    world = World(folder / "finished")
    if not games_in(folder):
        index(world)
    for i in range(games_in(folder), games):
        write(world, FIRST + i * PERIOD, messages)
    home, count = folder / "saved", games_in(folder)
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir()
    done = subprocess.run([sys.executable, "-c", SAVE, str(home), str(world.root), soon(count)], env=ENV, stdout=subprocess.PIPE, text=True, check=True)
    found = json.loads(done.stdout)
    first, last = found["games"][0], found["games"][-1]
    each = lambda name: round((last[name] - first[name]) / max(count - 1, 1))
    print(json.dumps(dict(games=count, seconds=[g["seconds"] for g in found["games"]], processor_seconds=found["processor_seconds"], memory_mb=found["memory_mb"],
                          samples_bytes=each("samples.sqlite3"), results_bytes=round(found["end"]["results.sqlite3"] / count),
                          changes_bytes=round(sum(found["changes"]) / count))))


def look(data, seconds):
    """Twenty looks a second at the reader's newest price, like Live does."""
    ages, stamps, missing, until = [], [], 0, time.monotonic() + seconds
    while time.monotonic() < until:
        quote = read(data / "quiet/prices/quote.json") or {}
        if "exchange_ms" in quote:
            ages.append(utc_now().timestamp() - quote["exchange_ms"] / 1000)
            if not stamps or stamps[-1] != quote["exchange_ms"]:
                stamps.append(quote["exchange_ms"])
        else:
            missing += 1
        time.sleep(.05)
    ages.sort()
    at = lambda part: round(ages[min(len(ages) - 1, int(len(ages) * part))], 3) if ages else None
    return dict(looks=len(ages) + missing, missing=missing, median=at(.5), p95=at(.95), p99=at(.99), most=at(1),
                longest_pause=round(max((b - a for a, b in zip(stamps, stamps[1:])), default=0) / 1000, 3))


def beside(folder, minutes=3.0, turns=2):
    if not games_in(folder):
        raise SystemExit("Run `measure` first. It writes the finished games.")
    data, needed = folder / "live", timedelta(minutes=minutes * turns * 2, seconds=45)
    shutil.rmtree(data, ignore_errors=True)
    now = utc_now()
    if now + needed > boundary(now) + PERIOD:
        wait = (boundary(now) + PERIOD - now).total_seconds() + 1
        print(f"Waiting {wait:.0f} seconds for the next game", flush=True)
        time.sleep(wait)
    started = [subprocess.Popen([sys.executable, str(Path(__file__).with_name("site_load.py")), "record", str(data)], env=ENV)]
    try:
        while not (data / "state/kalshi_lab.sqlite3").exists() or not list(data.glob("raw/*/*/*.jsonl")):
            time.sleep(.2)
        started.append(subprocess.Popen([sys.executable, "-c", READ, str(data)], env=ENV))
        time.sleep(20)
        for turn in range(turns):
            for busy in (False, True):
                if busy:
                    started.append(subprocess.Popen([sys.executable, "-c", AGAIN, str(folder / "again"), str(folder / "finished"), soon(games_in(folder))], env=ENV))
                found = look(data, minutes * 60)
                if busy:
                    own = started.pop()
                    assert own.poll() is None, "The program stopped"
                    own.kill()
                    own.wait()
                print(json.dumps(dict(turn=turn + 1, price_history=busy, load=round(os.getloadavg()[0], 1)) | found), flush=True)
        quality = (read(data / "quiet/results.json") or {}).get("quality")
        print(json.dumps(dict(reader=quality)))
    finally:
        for program in started:
            program.terminate()
        for program in started:
            program.wait()


if __name__ == "__main__":
    what, where, *rest = sys.argv[1:]
    if what == "measure":
        measure(Path(where), *map(int, rest))
    elif what == "beside":
        beside(Path(where), *(kind(value) for kind, value in zip((float, int), rest)))
    else:
        raise SystemExit(__doc__)
