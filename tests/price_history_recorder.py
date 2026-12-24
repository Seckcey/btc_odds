"""A stand-in that leaves finished recordings behind, in the collector's own raw format. Every price is invented.

A game is first a plain list of things the recorder received. A test can drop, delay or change them, and then save the list.
The collector's own writer puts it in the files and seals them, so the format cannot drift away from the real one.
"""
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal as D
import json
from random import Random
import sqlite3

from kalshi_btc_lab.practice_health import PracticeHealth
from kalshi_btc_lab.storage import RawEventWriter
from kalshi_btc_lab.time_utils import utc_iso
from site_recorder import Bitcoin, Recorder

BOOK, TRADES, REST_TRADES, REST_BOOK, INDEX = "orderbook_ws", "trades_ws", "trades_rest", "orderbook_rest", "brti_ws"
STEPS, SIZES = (0, 1, 3, 6, 12), ("7", "12.5", "31", "48", "60")  # Cents below the best price, and contracts.


@dataclass
class Event:
    """One line of a recording."""
    second: float  # When it was received, in seconds after the opening.
    stream: str
    body: dict
    extra: dict = field(default_factory=dict)  # What the recorder adds to a WebSocket message.
    session: str = "sample"


class Story(Bitcoin):
    """One invented game with everything the recorder saves about it."""

    def __init__(self, opened, *, pace=.4, target_at=3.2, luck=None):
        super().__init__(opened)
        self.dice = Random(f"{self.ticker} {luck}")
        if luck is not None:  # Another course of the same game.
            price, self.path = self.path[0], []
            for _ in range(900):
                self.path.append(round(price, 2))
                price += self.dice.gauss(0, 7)
            self.average = round(sum(self.path[-60:]) / 60, 2)
            self.result = "yes" if self.average >= self.target else "no"
        self.pace, self.target_at, self.offers, self.trades = pace, target_at, dict(yes={}, no={}), []
        self.seq = self.batch = self.proc = self.generation = 0
        self.sid, self.session = 1, "sample"
        self.events = [*self.index_updates(), *self.rest_books(), *self.books(), *self.deals()]

    # Times

    def at(self, second):
        return self.opened + timedelta(microseconds=round(second * 1_000_000))

    def ms(self, second):
        return round(self.at(second).timestamp() * 1000)

    def of(self, stream):
        return sorted((e for e in self.events if e.stream == stream), key=lambda e: e.second)

    # The order book

    def ladder(self, second):
        """What people offer for Up and for Down at this moment, as price and size."""
        inside = min(max(second, 0), 899)
        bid, ask = self.quote(inside)
        slot = int(second // 5)
        sides = {}
        for side, best in (("yes", bid), ("no", 1 - ask)):
            shift = slot + (side == "no") * 2
            scale = D("0.5") if (slot // 6) % 3 == 1 else 1
            sides[side] = {best - D(s) / 100: D(SIZES[(shift + i) % 5]) * scale for i, s in enumerate(STEPS) if best - D(s) / 100 > 0}
        return sides

    def message(self, second, kind, msg, *, late=.05, last=False, fee="1", **extra):
        """One message of the order book, the way the recorder saves it. `late` is how long it was on its way."""
        self.seq, self.proc = self.seq + 1, self.proc + 1
        clock = 1_000_000_000_000 + round(second * 1_000_000_000)
        added = dict(batch_eval_boundary=last, adapter_proc_seq=self.proc, adapter_mono_ns=clock, eval_schema_version=2, ticker_active=True,
                     batch_post_degraded=False, l2_clear_gen=self.generation, l2_batch_id=self.batch)
        if last and fee and self.batch % 4 != 3:
            added.update(eval_gate_mono_ns=clock + 1000, eval_completed_mono_ns=clock + 9000, eval_outcome="evaluated",
                         eval_fee_confirmed=fee != "unknown", eval_fee_multiplier=fee if fee != "unknown" else "1")
        elif last:  # The recorder does not look at every batch. Then it says nothing about the fee.
            added.update(eval_gate_mono_ns=clock + 1000, eval_outcome="coalesced_skip")
        sent = self.ms(second - late)
        body = dict(type=f"orderbook_{kind}", sid=self.sid, seq=self.seq, msg=dict(market_ticker=self.ticker, **msg))
        if kind == "snapshot":
            body["sending_ts_ms"] = sent
        else:
            body["msg"]["ts_ms"] = sent
        return Event(second, BOOK, body, added | extra, self.session)

    def snapshot(self, second, offers=None, **options):
        """A full book. With no offers given, it repeats the invented ones."""
        self.batch += 1
        self.offers = {s: dict(b) for s, b in (offers or self.ladder(second)).items()}
        levels = {f"{s}_dollars_fp": [[f"{p:.4f}", f"{q:.2f}"] for p, q in sorted(b.items())] for s, b in self.offers.items()}
        return self.message(second, "snapshot", levels, last=True, **options)

    def update(self, second, offers=None, *, spread=.004, crossing=False, **options):
        """One batch that turns the book into the wanted one. `crossing` adds new offers before it takes old ones away."""
        self.batch += 1
        wanted = {s: dict(b) for s, b in (offers or self.ladder(second)).items()}
        changes = [(s, p, wanted[s].get(p, D(0)) - self.offers[s].get(p, D(0))) for s in ("yes", "no") for p in sorted({*wanted[s], *self.offers[s]})]
        changes = [c for c in changes if c[2]]
        if not changes:  # Something always moves deep in the book.
            side = "yes" if wanted["yes"] else "no"
            price = min(wanted[side])
            wanted[side][price] += 1
            changes = [(side, price, D(1))]
        changes.sort(key=lambda c: -c[2] if crossing else c[2])
        self.offers = wanted
        times = [second - spread * (len(changes) - 1 - i) / len(changes) for i in range(len(changes))]
        return [self.message(times[i], "delta", dict(side=s, price_dollars=f"{p:.4f}", delta_fp=f"{d:.2f}"), last=i == len(changes) - 1, **options)
                for i, (s, p, d) in enumerate(changes)]

    def books(self):
        """From a little before the opening until just after the close. At most every fifth batch crosses halfway."""
        found = [self.snapshot(-20)]
        second = -20 + self.pace
        while second < 903:
            found += self.update(round(second + self.dice.uniform(-.1, .1) * self.pace, 3), crossing=self.batch % 5 == 2,
                                 late=round(self.dice.uniform(.02, .12), 3))
            second += self.pace
        return found

    def rebuild(self, start, end=903, **options):
        """Record the book again from this moment, as after a new connection. Returns the new events."""
        self.events = [e for e in self.events if e.stream != BOOK or not start <= e.second <= end]
        found = [self.snapshot(start, **options)]
        second = start + self.pace
        while second < end:
            found += self.update(round(second, 3))
            second += self.pace
        self.events += found
        return found

    def cut(self, second):
        """Forget the book from this moment on. What is recorded next follows without a gap in the numbers."""
        first = next(e for e in self.of(BOOK) if e.second >= second)
        self.events = [e for e in self.events if e.stream != BOOK or e.extra["l2_batch_id"] < first.extra["l2_batch_id"]]
        book = self.of(BOOK)
        self.seq, self.batch, self.offers = book[-1].body["seq"], book[-1].extra["l2_batch_id"], held(book)

    def pause(self, start, end):
        """The exchange sends nothing about this book between two moments, both kept. Nothing is lost."""
        self.cut(start)
        self.events += self.update(start, spread=0)
        second = end
        while second < 903:
            self.events += self.update(round(second, 3), spread=0 if second == end else .004)
            second += self.pace

    # The other streams

    def bitcoin(self, second):
        """The index each second. It also exists before the opening, with one absurd price that no column may use."""
        if second < 0:
            return 99_999.0 if second == -65 else round(self.path[0] + 3 * ((second * 7) % 5 - 2), 2)
        return self.path[second] if second < 900 else self.path[-1] + 500

    def index_updates(self):
        found = []
        for n, second in enumerate(range(-70, 903)):
            last = [self.bitcoin(s) for s in range(max(second - 59, -64), second + 1) if s != -65] or [self.bitcoin(second)]
            msg = dict(index_id="BRTI", data=json.dumps(dict(type="value", id="BRTI", time=self.ms(second), value=f"{self.bitcoin(second):.2f}")),
                       avg_60s_data=dict(value=f"{sum(last) / len(last):.8f}", window_size=len(last)))
            window = self.path[841:second + 1] if 840 < second < 900 else [55_555.0] * 60 if -60 < second < 40 else []
            if window:  # In the last minute. For a while after the opening, the feed still repeats the previous game's average.
                msg["last_60s_windowed_average_15min"] = dict(value=f"{sum(window) / len(window):.8f}", window_size=len(window))
            received = round(second + .25 + self.dice.random() * .15, 3)
            found.append(Event(received, INDEX, dict(type="cfbenchmarks_value", sid=3, seq=n + 1, msg=msg), dict(
                batch_eval_boundary=True, adapter_proc_seq=n + 1, adapter_mono_ns=n + 1, eval_schema_version=2, l2_clear_gen=0, brti_eval_decisions={})))
        return found

    def rest_books(self):
        found = []
        for n, second in enumerate(range(-4, 904, 2)):
            offers = self.ladder(second)
            asked, got = second + .02, second + .15
            found.append(Event(got, REST_BOOK, dict(
                poll_sequence=n + 1, requested_at_utc=utc_iso(self.at(asked)), received_at_utc=utc_iso(self.at(got)), latency_ms=130.0,
                http_headers={"Date": "invented"}, seconds_to_close=900 - got, market_floor_strike=self.target if self.target_at is not None and got >= self.target_at else None,
                data=dict(orderbook_fp={f"{s}_dollars": [[f"{p:.4f}", f"{q:.2f}"] for p, q in sorted(b.items())] for s, b in offers.items()}))))
        return found

    def deals(self):
        """Trades come on the live feed and again in the next REST answer. The feed misses some, and some are private blocks.

        None happens close to a half minute, so a count over 30 seconds does not depend on whose clock is used.
        """
        found, second, n = [], 1.2, 0
        while second < 897:
            if 1 <= second % 30 <= 27:
                n += 1
                bid, ask = self.quote(second)
                up = self.dice.random() < .5
                price, block = (ask if up else bid), n % 60 == 7
                if block:
                    price = D("0.99") if price < D("0.5") else D("0.01")
                self.trades.append(dict(id=f"invented-{n}", second=second, price=price, count=D("900") if block else D(self.dice.randint(1, 4000)) / 100,
                                        up=up, block=block, missed=n % 25 == 3))
            second = round(second + self.dice.uniform(.5, 1.6), 3)
        for n, t in enumerate(self.trades):
            if not t["missed"]:
                found.append(self.deal(t, n + 1))
        for poll in range(0, 904, 2):
            new = [t for t in self.trades if poll - 2 <= t["second"] < poll]
            if new:
                found.append(self.rest_deals(poll + .15, new))
        return found

    def deal(self, t, seq=1, late=.06):
        return Event(round(t["second"] + late, 3), TRADES, dict(type="trade", sid=2, seq=seq, msg=dict(
            trade_id=t["id"], market_ticker=self.ticker, yes_price_dollars=f"{t['price']:.4f}", no_price_dollars=f"{1 - t['price']:.4f}", count_fp=f"{t['count']:.2f}",
            taker_side="yes" if t["up"] else "no", taker_outcome_side="yes" if t["up"] else "no", taker_book_side="bid" if t["up"] else "ask",
            ts=int(self.ms(t["second"]) / 1000), ts_ms=self.ms(t["second"]), is_block_trade=t["block"])))

    def rest_deals(self, second, trades):
        return Event(second, REST_TRADES, dict(requested_at_utc=utc_iso(self.at(second - .1)), received_at_utc=utc_iso(self.at(second)), trades=[dict(
            trade_id=t["id"], ticker=self.ticker, created_time=utc_iso(self.at(t["second"])), count_fp=f"{t['count']:.2f}",
            yes_price_dollars=f"{t['price']:.4f}", no_price_dollars=f"{1 - t['price']:.4f}", taker_side="yes" if t["up"] else "no", is_block_trade=t["block"])
            for t in reversed(trades)]))


def held(book):
    """The offers left at the end of a list of book messages."""
    offers = dict(yes={}, no={})
    for e in book:
        msg = e.body["msg"]
        if e.body["type"] == "orderbook_snapshot":
            offers = {s: {D(p): D(q) for p, q in msg[f"{s}_dollars_fp"]} for s in ("yes", "no")}
        else:
            side, price = offers[msg["side"]], D(msg["price_dollars"])
            side[price] = side.get(price, D(0)) + D(msg["delta_fp"])
            if not side[price]:
                del side[price]
    return offers


class World(Recorder):
    """The collector's folder, with the notes of the two practice readers beside it."""

    def __init__(self, root):
        super().__init__(root)
        self.writers = {}
        for group in ("quiet", "trials"):
            (root / group).mkdir(exist_ok=True)
            health = PracticeHealth(root / group)
            health._open()
            health.close()

    def writer(self, session="sample"):
        if session not in self.writers:
            self.writers[session] = RawEventWriter(self.root / "raw", session)
        return self.writers[session]

    def write(self, game, events=None):
        """Save the lines in the order in which they were received."""
        for e in sorted(game.events if events is None else events, key=lambda e: e.second):
            stamp = utc_iso(game.at(e.second))
            folder = None if e.stream == INDEX else game.ticker
            clock = 1_000_000_000_000 + round(e.second * 1_000_000_000)
            if e.stream in (REST_BOOK, REST_TRADES):
                self.writer(e.session).append(stream=e.stream, ticker=folder, payload=e.body, received_at_utc=stamp, monotonic_ns_override=clock)
            else:
                self.writer(e.session).append_raw_ws_json(stream=e.stream, ticker=folder, raw_json_text=json.dumps(e.body, separators=(",", ":")),
                                                         received_at_utc=stamp, monotonic_ns_override=clock, **e.extra)

    def seal(self, game):
        """What the collector does about 20 seconds after the close. The index file of the day stays open until midnight."""
        writer = self.writer()
        writer.compress_market_raw_files(game.ticker)
        writer.compress_prior_global_files(str(game.close.date()))

    def settle(self, game, average=None, volume="12345.00"):
        self.market(game, "finalized")
        self.note(game, average, volume)

    def note(self, game, average=None, volume=None):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("UPDATE markets SET expiration_value_text=?,volume_fp=?,source_kind='live_collector' WHERE ticker=?",
                       (average or (f"{game.average:.2f}" if volume else None), volume, game.ticker))

    def observed(self, game, group, **changes):
        """What one practice reader wrote down about this game."""
        row = dict(ticker=game.ticker, first_seen=utc_iso(game.opened), samples=2000, gaps=0, delayed=0, reconnects=0, pause=.9, partial=0) | changes
        with closing(sqlite3.connect(self.root / group / "observations.sqlite3")) as db, db:
            db.execute(f"INSERT OR REPLACE INTO rounds({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))

    def play(self, game, *, settled=True, sealed=True, readers=True):
        """One finished game with everything that is normally there."""
        self.write(game)
        self.market(game)
        self.note(game)
        if settled:
            self.settle(game)
        if readers:
            for group in ("quiet", "trials"):
                self.observed(game, group)
        if sealed:
            self.seal(game)
        return game

    def file(self, game, stream, day=None):
        folder = "_global" if stream == INDEX else game.ticker
        base = self.root / f"raw/date={day or game.opened.date()}/market={folder}/{stream}.jsonl"
        packed = base.with_suffix(".jsonl.gz")
        return packed if packed.exists() else base
