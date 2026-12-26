"""A stand-in for the recorder and price reader. Every price is invented. It writes the same files, so the real workers can run on them."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal as D
import json
from math import erf, sqrt
from random import Random
import sqlite3
import time

from kalshi_btc_lab.lab_plan import PERIOD, atomic, boundary
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES
from kalshi_btc_lab.site.data import ticker_for
from kalshi_btc_lab.storage import OperationalStore
from kalshi_btc_lab.time_utils import utc_iso, utc_now

SWING = 5.2  # Dollars Bitcoin typically moves in a second, before the square root of time.


def steps(best, size):
    """Three prices deep, as fine as the exchange allows there."""
    step = D(".001") if best > D(".9") or best < D(".1") else D(".01")
    return [[str(best - i * step), size] for i in range(3) if best - i * step > 0]


class Bitcoin:
    """One game's invented prices, the same every time for the same game."""

    def __init__(self, opened):
        self.opened, self.close, self.ticker = opened, opened + PERIOD, ticker_for(opened + PERIOD)
        dice = Random(self.ticker)
        self.target = round(87_000 + 900 * dice.random(), 2)
        price, self.path = self.target + dice.uniform(-25, 25), []
        for _ in range(900):
            price += dice.gauss(0, SWING)
            self.path.append(round(price, 2))
        self.average = round(sum(self.path[-60:]) / 60, 2)
        self.result = "yes" if self.average >= self.target else "no"

    def quote(self, second):
        """What Up costs to sell and to buy, from how far Bitcoin is and how long is left."""
        left = max(900 - second, 1)
        # Offers follow the last 20 seconds, so they move more calmly than Bitcoin does.
        last = self.path[max(int(second) - 19, 0):int(second) + 1]
        gap = sum(last) / len(last) - self.target
        chance = .5 * (1 + erf(gap / (SWING * 1.1 * sqrt(left)) / sqrt(2)))
        if .1 <= chance <= .9:
            bid = D(int(chance * 100)) / 100
            return bid, bid + D(".01")
        # Near the ends the exchange quotes in tenths of a cent, and the recipes only buy where both prices are that close.
        bid = D(min(max(int(chance * 1000), 1), 990)) / 1000
        return bid, bid + D(".003") if chance > .5 else min(bid + D(".003"), D(".1"))

    def frame(self, second, seq, size="400"):
        at = self.opened + timedelta(seconds=second)
        bid, ask = self.quote(second)
        return dict(session_id="sample", received_at_utc=utc_iso(at), batch_eval_boundary=True, l2_clear_gen=1, ticker_active=True,
                    eval_fee_confirmed=True, eval_fee_multiplier="1", ws_message=dict(
                        type="orderbook_snapshot", sid=1, seq=seq, sending_ts_ms=int(at.timestamp() * 1000),
                        msg=dict(market_ticker=self.ticker, yes_dollars_fp=steps(bid, size), no_dollars_fp=steps(1 - ask, size))))


class Recorder:
    def __init__(self, root):
        self.root, self.path = root, root / "state/kalshi_lab.sqlite3"
        for name in ("state", "raw", "quiet/prices"):
            (root / name).mkdir(parents=True, exist_ok=True)
        OperationalStore(self.path).close()

    def market(self, game, status="active", target=True):
        stamp = lambda when: utc_iso(when).split(".")[0] + "Z"
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            for table, known in (("markets", dict(
                    ticker=game.ticker, series_ticker="KXBTC15M", event_ticker=game.ticker, status=status, open_time=stamp(game.opened), close_time=stamp(game.close),
                    result=game.result if status == "finalized" else None, settlement_ts=stamp(game.close + timedelta(seconds=20)) if status == "finalized" else None,
                    price_ranges_json=json.dumps(DEFAULT_TAPERED_PRICE_RANGES), floor_strike_text=str(game.target) if target else None,
                    strike_type="greater_or_equal")), ("observed_markets", dict(ticker=game.ticker))):
                columns = db.execute(f"PRAGMA table_info({table})").fetchall()
                row = {c[1]: 0 if c[2] in ("INTEGER", "REAL") else "" for c in columns if c[3] and c[4] is None}
                row.update({k: v for k, v in known.items() if k in {c[1] for c in columns}})
                db.execute(f"INSERT OR REPLACE INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))

    def index(self, game, seconds):
        rows = []
        for second in seconds:
            at, price = game.opened + timedelta(seconds=second), str(game.path[second])
            sent = int(at.timestamp() * 1000)
            told = dict(type="cfbenchmarks_value", msg=dict(index_id="BRTI", data=json.dumps(dict(value=price, time=sent))))
            rows.append((sent, utc_iso(at + timedelta(seconds=.3)), price, json.dumps(told)))
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.executemany("INSERT OR IGNORE INTO brti_observations(index_id,source_ts_ms,received_at_utc,value,avg_60s_value,avg_60s_window_size,channel,raw_json) "
                           "VALUES('BRTI',?,?,?,NULL,0,'cfbenchmarks_value',?)", rows)

    def run(self, stop, paused=lambda: False):
        """Record at real speed until told to stop."""
        game = handle = None
        seq = second = 0
        finished = []
        while not stop.is_set():
            now = utc_now()
            opened = boundary(now)
            if game is None or game.opened != opened:
                if game:
                    finished.append(game)
                    handle.close()
                game, second = Bitcoin(opened), 0
                folder = self.root / f"raw/date={opened.date()}/market={game.ticker}"
                folder.mkdir(parents=True, exist_ok=True)
                handle = (folder / "orderbook_ws.jsonl").open("a")
                self.market(game, target=False)
                if (now - opened).total_seconds() > 5:
                    self.index(game, range(int((now - opened).total_seconds())))
                    second = int((now - opened).total_seconds())
                posted = False
            into = (now - opened).total_seconds()
            if into >= 3 and not posted:
                self.market(game)
                posted = True
            for old in [g for g in finished if (now - g.close).total_seconds() > 20]:
                self.market(old, "finalized")
                finished.remove(old)
            if into >= second + .35 and second < 900:
                self.index(game, [second])
                second += 1
            if not paused():
                seq += 1
                frame = game.frame(into, seq)
                handle.write(json.dumps(frame) + "\n")
                handle.flush()
                bid, ask = game.quote(into)
                atomic(self.root / "quiet/prices/quote.json", dict(
                    ticker=game.ticker, open=utc_iso(game.opened), close=utc_iso(game.close), stamp=frame["received_at_utc"],
                    exchange_ms=frame["ws_message"]["sending_ts_ms"], fee="1", bids=dict(yes=[[str(bid), "400"]], no=[[str(1 - ask), "400"]])))
            time.sleep(.25)
