"""Heavy-load check: a made-up game as busy as a real one, at real speed, for the services in the public Compose file.

    python tests/site_load.py record DATA [MESSAGES]     Write prices like the recorder does. Never stops by itself.
    python tests/site_load.py recorder DATA [MESSAGES]   The same, and serve the old pages like the recorder does today.
    python tests/site_load.py fair DATA                  Start a Fair test at the next game.
    python tests/site_load.py ask DATA                   Start three four-slot recipe tests at the next game.
    python tests/site_load.py watch DATA MARKET GAMES    Measure the next whole games and print one line for each.
    python tests/site_load.py visit ADDRESS PEOPLE       Keep opening pages. Signs in as the sample user.

The recorder starts with the index prices of the five hours before, so the cheap leaders judge the first game already.
"""
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

from kalshi_btc_lab import lab_plan
from kalshi_btc_lab.lab_plan import PERIOD, boundary, read
from kalshi_btc_lab.recipe_tests import plan as rules
from kalshi_btc_lab.time_utils import parse_utc, utc_iso, utc_now
from kalshi_btc_lab.value.recipes import MINUTES
from site_recorder import Bitcoin, Recorder

DEPTH, TICK = 20, .02
MIXES = (("settle", "no_stop", "hold", "later_hold"), ("no_stop", "later_hold", "settle", "hold"), ("hold", "settle", "later_hold", "no_stop"))


class Busy(Bitcoin):
    """The same invented game with a full book that changes hundreds of times a second."""

    def __init__(self, opened, messages):
        super().__init__(opened)
        self.books, self.seq, self.sent = dict(yes={}, no={}), 0, 0
        # Busy and quiet stretches. The average over the game is exact.
        pace = [.4 + 1.2 * ((i * 37) % 11) / 10 + (2.5 if i % 45 in (0, 1) else 0) for i in range(900)]
        total, done, self.due = sum(pace), 0, [0]
        for p in pace:
            done += p
            self.due.append(round(messages * done / total))

    def allowed(self, into):
        second = min(int(into), 899)
        return self.due[second] + (self.due[second + 1] - self.due[second]) * min(into - second, 1)

    def wanted(self, into):
        bid, ask = self.quote(into)
        top = dict(yes=max(int(bid * 100), 1), no=min(100 - int(ask * 100), 99))  # In whole cents, and never without offers.
        return {side: {best - i for i in range(DEPTH) if best - i > 0} for side, best in top.items()}

    def wrap(self, now, kind, msg, last):
        self.seq += 1
        rec = dict(session_id="load", received_at_utc=utc_iso(now), batch_eval_boundary=last, l2_clear_gen=1, ticker_active=True,
                   ws_message=dict(type=kind, sid=1, seq=self.seq, sending_ts_ms=int(now.timestamp() * 1000), msg=dict(market_ticker=self.ticker, **msg)))
        if last:
            rec.update(eval_fee_confirmed=True, eval_fee_multiplier="1")
        return json.dumps(rec) + "\n"

    def lines(self, now, into):
        """Everything that happened since the last tick."""
        if not self.seq:
            self.books = {side: {p: 400 for p in prices} for side, prices in self.wanted(into).items()}
            self.sent = self.allowed(into)
            return [self.wrap(now, "orderbook_snapshot", {f"{s}_dollars_fp": [[f"{p / 100:.2f}", str(q)] for p, q in b.items()] for s, b in self.books.items()}, True)]
        changes = []
        for side, prices in self.wanted(into).items():
            book = self.books[side]
            changes += [(side, p, -book.pop(p)) for p in set(book) - prices]
            for p in prices - set(book):
                book[p] = 400
                changes.append((side, p, 400))
        changes.sort(key=lambda c: c[2])  # Take old prices away first, so the two sides never cross.
        count = int(self.allowed(into) - self.sent)
        while len(changes) < count:
            side = "yes" if (self.seq + len(changes)) % 2 else "no"
            prices = sorted(self.books[side])
            p = prices[(self.seq * 7 + len(changes) * 3) % len(prices)]
            step = 25 if self.books[side][p] < 400 else -25
            self.books[side][p] += step
            changes.append((side, p, step))
        self.sent += len(changes)
        return [self.wrap(now, "orderbook_delta", dict(side=s, price_dollars=f"{p / 100:.2f}", delta_fp=str(d)), i == len(changes) - 1) for i, (s, p, d) in enumerate(changes)]


def record(data, messages=605_000):
    recorder, game, handle, second, old = Recorder(data), None, None, 0, []
    for n in range(20, 0, -1):
        past = Bitcoin(boundary(utc_now()) - n * PERIOD)
        recorder.market(past, "finalized")
        recorder.index(past, range(900))
    while True:
        now = utc_now()
        opened = boundary(now)
        if game is None or game.opened != opened:
            if game:
                handle.close()
                old.append(game)
                print(f"{game.ticker} {game.seq} messages", flush=True)
            game, second = Busy(opened, messages), int((now - opened).total_seconds())
            folder = data / f"raw/date={opened.date()}/market={game.ticker}"
            folder.mkdir(parents=True, exist_ok=True)
            handle = (folder / "orderbook_ws.jsonl").open("a")
            recorder.market(game)
        into = (now - opened).total_seconds()
        handle.write("".join(game.lines(now, into)))
        handle.flush()
        if into >= second + .35 and second < 900:
            recorder.index(game, [second])
            second += 1
        for done in [g for g in old if (now - g.close).total_seconds() > 20]:
            recorder.market(done, "finalized")
            old.remove(done)
        time.sleep(max(0, TICK - (utc_now() - now).total_seconds()))


def recorder(data, messages=605_000):
    """The stand-in for the real recorder service, old pages included. It cannot reach Kalshi."""
    from waitress import serve
    from kalshi_btc_lab.analytics import ParquetAnalytics
    from kalshi_btc_lab.config import LabConfig
    from kalshi_btc_lab.http_common import DynamicTrustedProxyMiddleware
    from kalshi_btc_lab.storage import OperationalStore
    from kalshi_btc_lab.web import create_app
    config = LabConfig.from_env()
    store = OperationalStore(config.db_path)
    app = create_app(config=config, store=store, parquet_analytics=ParquetAnalytics(config.parquet_dir), proxy_normalized_by_server=True)
    app.wsgi_app = DynamicTrustedProxyMiddleware(app.wsgi_app, trusted_proxy="caddy", trusted_proxy_count=1, trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"})
    threading.Thread(target=serve, args=(app,), kwargs=dict(host="0.0.0.0", port=8000, threads=4, clear_untrusted_proxy_headers=False), daemon=True).start()
    record(data, messages)


def ask(data):
    folder = data / "recipe-tests"
    for i, keys in enumerate(MIXES):
        made = rules.request_start(folder / "inbox", folder / "report", f"{i + 1:x}" * 24, dict(slots=[dict(key=k, cash="250", size=5) for k in keys], cap="20", days=1))
        print("Recipe test starts", made["start"])


def ask_fair(data):
    fair = lab_plan.request_test(data / "lab/inbox", data / "lab/report", dict(
        budget="100.00", size=5, cap="12.00", days=1, baseline="no_stop", challenger="settle", slots=[dict(key=k, cash="25.00", size=3) for k in MIXES[0]]))
    print("Fair test starts", fair["start"])


def watch(data, market, games):
    """Live's own price file, twenty times a second, plus the quality both practice readers wrote down."""
    for _ in range(games):
        now = utc_now()
        opened = boundary(now) + PERIOD if (now - boundary(now)).total_seconds() > 5 else boundary(now)
        time.sleep(max(0, (opened - utc_now()).total_seconds()))
        name, ages, bad, worst, seen, cheap = Bitcoin(opened).ticker, [], 0, Counter(), 0, {}
        own = []
        while utc_now() < opened + PERIOD - timedelta(seconds=1):
            now = utc_now()
            quote = read(market / "quote.json") or {}
            if quote.get("ticker") == name:
                ages.append(now.timestamp() - quote["exchange_ms"] / 1000)
            elif (now - opened).total_seconds() > 3:
                bad += 1
            # When the cheap leaders had decided, and when somebody else could read it. Saving the decision lies in between.
            told = read(data / "value/report/now.json") or {}
            if told.get("ticker") == name and told["minute"] not in cheap:
                cheap[told["minute"]] = [(when - parse_utc(told["at"])).total_seconds() for when in (parse_utc(told["told"]), utc_now())] + [told["reason"]]
            seen += 1
            if seen % 20 == 0:
                for folder in ("quiet", "quiet-comparisons/report"):
                    report = read(data / folder / "results.json") or {}
                    if report.get("ticker") == name:
                        q = report["quality"]
                        worst[folder.split("/")[0]] = dict(samples=report["samples"], gaps=report["gaps"], late=q["delayed"], longest=round(q["longest_pause"], 2))
                board = read(data / "recipe-tests/report/game.json") or {}
                if board.get("quote"):
                    own.append(now.timestamp() * 1000 - board["quote"]["at"])
            time.sleep(max(0, .05 - (utc_now() - now).total_seconds()))
        ages.sort()
        at = lambda part: round(ages[min(len(ages) - 1, int(len(ages) * part))], 3) if ages else None
        print(json.dumps(dict(game=name, looks=seen, gap_looks=bad, age=dict(median=at(.5), p95=at(.95), p99=at(.99), most=at(1)), over_1s=sum(a > 1 for a in ages), over_3s=sum(a > 3 for a in ages),
                              readers=dict(worst), site_quote_ms=sorted(own)[len(own) // 2] if own else None,
                              # Apex Live can use a decision for five seconds after the end of its minute. This looks 20 times a second, so it sees one a moment late.
                              cheap=dict(decided=max((c[0] for c in cheap.values()), default=None), readable=max((round(c[1], 2) for c in cheap.values()), default=None),
                                         seen_late=sum(c[1] > 5 for c in cheap.values()), never=[m for m in MINUTES if m not in cheap],
                                         skipped=Counter(c[2] for c in cheap.values() if c[2])))), flush=True)


def visit(address, people):
    from site_demo import PASSWORD, USER
    took, wrong = [], Counter()

    def person():
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        page = opener.open(address + "/login", timeout=20).read().decode()
        token = re.search(r'name="csrf_token"\s+value="([a-f0-9]+)"', page).group(1)
        opener.open(address + "/login", urllib.parse.urlencode(dict(username=USER, password=PASSWORD, csrf_token=token)).encode(), timeout=20).read()
        while True:
            for path in ("/", "/api/game", "/tests/" + "1" * 24, "/compare", "/compare/everything", "/api/game", "/compare/fair", "/compare/value",
                         "/compare/value/yardstick", "/compare/favorites", "/compare/wait", "/games", "/api/game", "/research", "/settings"):
                started = time.monotonic()
                try:
                    opener.open(address + path, timeout=20).read()
                except OSError as error:
                    wrong[f"{path} {error}"] += 1
                took.append(time.monotonic() - started)
                time.sleep(.25)
    for _ in range(people):
        threading.Thread(target=person, daemon=True).start()
    while True:
        time.sleep(60)
        now = sorted(took)
        took.clear()
        if now:
            print(json.dumps(dict(pages=len(now), median=round(now[len(now) // 2], 3), p95=round(now[int(len(now) * .95)], 3), most=round(now[-1], 3), wrong=dict(wrong))), flush=True)


if __name__ == "__main__":
    what, first, *rest = sys.argv[1:]
    if what == "record":
        record(Path(first), *map(int, rest))
    elif what == "recorder":
        recorder(Path(first), *map(int, rest))
    elif what == "ask":
        ask(Path(first))
    elif what == "fair":
        ask_fair(Path(first))
    elif what == "watch":
        watch(Path(first), Path(rest[0]), int(rest[1]))
    else:
        visit(first.rstrip("/"), int(rest[0]))
