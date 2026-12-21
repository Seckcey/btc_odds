"""Drive the real receive pump with synthetic clocks, without network access."""

import asyncio
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
import json
from types import SimpleNamespace

import pytest

from kalshi_btc_lab.collectors import ws_adapter as ws
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES
from kalshi_btc_lab.storage import RawEventWriter
from kalshi_btc_lab.time_utils import parse_utc, utc_iso


@pytest.mark.parametrize("silent", [True, False])
def test_l2_recovers_silence_or_queued_prices(tmp_path, monkeypatch, silent):
    ticker = "KXBTC15M-26DEC190015-15"
    events, cleared, connections = [], [], []
    now = datetime(2026, 12, 19, tzinfo=UTC)
    clock = [0.]
    stop = asyncio.Event()
    processed = asyncio.Queue()
    dummy = tmp_path / "dummy"
    dummy.write_bytes(b"test")
    config = SimpleNamespace(credentials_configured=True, kalshi_private_key_path=dummy,
                             kalshi_api_key_id="test", kalshi_ws_url="wss://example.invalid")
    adapter = ws.KalshiWebSocketAdapter(config, SimpleNamespace(
        record_health_event=lambda **kwargs: events.append(kwargs)), None, "synthetic")
    monkeypatch.setattr(ws, "sign_ws_handshake", lambda **kwargs: {})
    monkeypatch.setattr(ws, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ws, "utc_iso", lambda: utc_iso(now + timedelta(seconds=clock[0])))
    monkeypatch.setattr(adapter, "_append_ws_raw", lambda **kw: cleared.append(kw["data"]["reason"]))
    retries = 1 if silent else 6
    sleeps = []
    real_sleep = asyncio.sleep

    async def sleep(delay):
        if delay:
            sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, command):
            pass

        async def recv(self):
            if len(connections) > retries:
                stop.set()
                return "new snapshot"
            if not hasattr(self, "started"):
                self.started = True
                return "first"
            await processed.get()
            if silent:
                clock[0] += adapter.L2_SILENCE_SECONDS + .1
                await stop.wait()
            return "second"

    def connect(url, **kwargs):
        nonlocal processed
        processed = asyncio.Queue()
        connections.append(kwargs)
        return Socket()

    def handle(batch, conn_tag):
        assert conn_tag == "l2" and len(batch) == 1
        _, stamp = batch[0]
        adapter.books[ticker] = object()
        adapter._batch_latest_l2_recv_utc = stamp
        adapter._batch_latest_l2_exchange_ms = int((now.timestamp() + clock[0]) * 1000)
        if len(connections) <= retries:
            if not silent:
                # Fresh on receipt, stale when processing finishes.
                clock[0] += 1.6
            processed.put_nowait(True)
        return []

    monkeypatch.setattr(ws, "_NoRedirectConnect", connect)
    monkeypatch.setattr(adapter, "handle_ws_messages_batch", handle)
    asyncio.run(asyncio.wait_for(adapter._run_l2_loop(stop, lambda: ticker), timeout=4))
    reason = "ws_l2_silence" if silent else "ws_l2_stale_fast_forward"
    assert len(connections) == retries + 1 and connections[0]["close_timeout"] < 1
    assert cleared == [reason] * retries
    assert sleeps == [.15, .3, .6, 1.2, 2.4, 2.4][:retries]
    assert adapter._refresh_counts == {"silence": 1 if silent else 0, "stale": 0 if silent else retries}
    assert [event["event_type"] for event in events] == [reason]
    assert not adapter._last_error


START = datetime(2026, 12, 19, tzinfo=UTC)
FIRST, SECOND = "KXBTC15M-26DEC190015-15", "KXBTC15M-26DEC190030-30"


class Rig:
    """Run the real L2 loop. Its clock moves a quarter second each time the loop asks for the active round."""

    def __init__(self, tmp_path, monkeypatch, plan, seconds, connections=2, real=False):
        # `plan` holds (time, message). A message is "sub" or how late a book is, in seconds.
        # With `real`, messages are exchange JSON and the adapter handles them itself.
        self.clock, self.plan, self.seconds, self.allowed = 0.0, list(plan), seconds, connections
        self.stop, self.active, self.log, self.connections, self.events = asyncio.Event(), FIRST, [], [], []
        self.on_read = self.on_send = lambda value: None
        self.switch = None  # When the active round changes, and to what.
        self.adapter = make_adapter(tmp_path, monkeypatch, self.events)
        self.adapter.L2_WAKE_SECONDS = .005
        self.adapter.FAST_FORWARD_RECONNECT_BACKOFF_SECONDS = 0
        monkeypatch.setattr(ws, "time", SimpleNamespace(monotonic=lambda: self.clock))
        monkeypatch.setattr(ws, "utc_iso", lambda: utc_iso(START + timedelta(seconds=self.clock)))
        monkeypatch.setattr(ws, "_NoRedirectConnect", self.connect)
        monkeypatch.setattr(self.adapter, "_append_ws_raw", lambda **kw: None)
        if not real:
            monkeypatch.setattr(self.adapter, "handle_ws_messages_batch", self.read)

    def connect(self, url, **kwargs):
        self.inbox = asyncio.Queue()
        self.connections.append(self.clock)
        if len(self.connections) >= self.allowed:
            self.stop.set()
        return FakeSocket(self.inbox, self.send)

    def send(self, command):
        self.log.append((self.clock, command))
        self.on_send(command)

    def ticker(self):
        self.clock += .25
        while self.plan and self.plan[0][0] <= self.clock and self.connections:
            self.inbox.put_nowait(self.plan.pop(0)[1])
        if self.clock >= self.seconds:
            self.stop.set()
        if self.switch and self.clock >= self.switch[0]:
            self.active = self.switch[1]
        return self.active

    def read(self, batch, conn_tag):
        adapter, texts = self.adapter, [text for text, _ in batch]
        adapter._batch_latest_l2_exchange_ms = adapter._batch_latest_l2_recv_utc = None
        for text in texts:
            if text == "sub":
                adapter.orderbook_sid = 1
            else:
                adapter.books[FIRST] = object()
                adapter._batch_latest_l2_exchange_ms = round((START.timestamp() + self.clock - float(text)) * 1000)
                adapter._batch_latest_l2_recv_utc = batch[-1][1]
        self.log.append((self.clock, texts))
        self.on_read(texts)
        return []

    def run(self):
        asyncio.run(asyncio.wait_for(self.adapter._run_l2_loop(self.stop, self.ticker), timeout=20))
        assert self.adapter._last_error is None
        return self

    def updates(self):
        return [(at, c["params"]["action"]) for at, c in self.log if isinstance(c, dict) and c["cmd"] == "update_subscription"]


class FakeSocket:
    def __init__(self, inbox, send=lambda command: None):
        self.inbox, self.sent = inbox, send

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def send(self, command):
        self.sent(json.loads(command))

    async def recv(self):
        message = await self.inbox.get()
        if isinstance(message, Exception):
            raise message
        return message


def make_adapter(tmp_path, monkeypatch, events):
    dummy = tmp_path / "dummy"
    dummy.write_bytes(b"test")
    config = SimpleNamespace(credentials_configured=True, kalshi_private_key_path=dummy, ws_enable_brti=False,
                             kalshi_api_key_id="test", kalshi_ws_url="wss://example.invalid")
    monkeypatch.setattr(ws, "sign_ws_handshake", lambda **kwargs: {})
    return ws.KalshiWebSocketAdapter(
        config, SimpleNamespace(record_health_event=lambda **kwargs: events.append(kwargs)), None, "synthetic")


def answer_snapshots(rig, late="0"):
    return lambda c: rig.inbox.put_nowait(late) if c["params"].get("action") == "get_snapshot" else None


def test_silence_asks_for_a_snapshot_before_replacing_the_socket(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (.5, "0")], seconds=20).run()
    fresh = next(at for at, item in rig.log if isinstance(item, list) and "0" in item)
    [(asked, action)] = rig.updates()
    assert action == "get_snapshot" and 2.5 <= asked - fresh <= 3
    [command] = [c for at, c in rig.log if isinstance(c, dict) and at == asked]
    assert command["params"] == {"sid": 1, "action": "get_snapshot", "market_tickers": [FIRST]}
    # The whole recovery starts early enough to leave time for a book within five seconds.
    assert 3.5 <= rig.connections[1] - fresh <= 4.25
    assert rig.adapter._refresh_counts == {"silence": 1, "stale": 0}


def test_answered_snapshots_keep_a_quiet_market_on_one_socket(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (.5, "0")], seconds=20)
    rig.on_send = answer_snapshots(rig)
    rig.run()
    assert len(rig.connections) == 1 and rig.adapter._refresh_counts["silence"] == 0
    assert 5 <= rig.adapter.status_dict()["orderbook_snapshot_requests"] <= 8


def test_no_refresh_between_rounds(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (.5, "0"), (3, "4"), (3.5, "4")], seconds=15)
    # The collector drops its market at the close. The adapter still remembers when that was.
    rig.adapter.get_active_market_meta = lambda: (
        dict(ticker=FIRST, close_time=utc_iso(START + timedelta(seconds=2))) if rig.clock < 2 else None)
    rig.run()
    assert len(rig.connections) == 1 and rig.updates() == []
    assert rig.adapter._refresh_counts == {"silence": 0, "stale": 0}


@pytest.mark.parametrize("late,reconnects", [(["1.6"], 0), (["1.6", "1.6"], 1), (["3.2"], 1)])
def test_one_small_delay_is_tolerated_but_a_severe_one_is_not(tmp_path, monkeypatch, late, reconnects):
    plan = [(0, "sub"), (.5, "0"), *((1 + i, text) for i, text in enumerate(late)), (3, "0")]
    rig = Rig(tmp_path, monkeypatch, plan, seconds=4).run()
    assert rig.adapter._refresh_counts == {"silence": 0, "stale": reconnects}
    assert len(rig.connections) == 1 + reconnects
    if reconnects:
        assert rig.connections[1] <= 2.75


def test_received_frames_are_recorded_before_the_switch(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (.5, "0")], seconds=3)

    def next_round(texts):
        if "0" in texts and rig.active == FIRST:
            rig.active = SECOND
            for _ in range(3):
                rig.inbox.put_nowait("4")

    rig.on_read = next_round
    rig.run()
    kinds = [item if isinstance(item, list) else item["params"].get("action") for _, item in rig.log]
    read = [i for i, item in enumerate(kinds) if isinstance(item, list) and "4" in item]
    assert sum(len(kinds[i]) for i in read) == 3 and max(read) < kinds.index("delete_markets") < kinds.index("add_markets")
    # Late frames from the old round cause no reconnect, and its book is not carried over.
    assert len(rig.connections) == 1 and rig.adapter.active_tickers == {SECOND}
    assert FIRST not in rig.adapter.books and SECOND not in rig.adapter.books


def test_snapshot_waits_for_a_subscription_id(tmp_path, monkeypatch):
    # The request falls due at 3 s, before the exchange has confirmed the subscription.
    rig = Rig(tmp_path, monkeypatch, [(.5, "0"), (3.25, "sub")], seconds=5)
    rig.on_send = answer_snapshots(rig)
    rig.run()
    [(at, action)] = rig.updates()
    assert action == "get_snapshot" and 3.25 < at <= 3.75
    assert len(rig.connections) == 1 and rig.adapter._refresh_counts["silence"] == 0


def test_an_older_book_leaves_less_time(tmp_path, monkeypatch):
    # The book read at 2.5 s was sent at 1.25 s, so the next request is due at 3.75 s and not at 5 s.
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (1, "0"), (2.5, "1.25")], seconds=4.5).run()
    [(at, action)] = rig.updates()
    assert action == "get_snapshot" and 3.5 <= at <= 4


def test_snapshot_requests_are_spaced_out(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (.5, "0")], seconds=12)
    rig.adapter.L2_SNAPSHOT_SECONDS = 1.5
    rig.on_send = answer_snapshots(rig, "1.4")  # Barely fresh, so another is due almost at once.
    times = [at for at, _ in rig.run().updates()]
    assert len(times) > 3 and all(later - earlier >= 1 for earlier, later in zip(times, times[1:]))
    assert len(rig.connections) == 1


def test_a_paused_round_asks_for_nothing(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(0, "sub"), (.5, "0"), (2, "4"), (2.5, "4")], seconds=10)
    rig.switch = (1, None)
    rig.run()
    assert len(rig.connections) == 1 and rig.updates() == []
    assert rig.adapter._refresh_counts == {"silence": 0, "stale": 0}


# The tests below also run the real message handler.

SUBSCRIBED = json.dumps({"type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 1}})


def snapshot(ticker, seq, sent_at):
    return json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": seq, "msg": {
        "market_ticker": ticker, "yes_dollars_fp": [["0.5000", "5"]], "no_dollars_fp": [["0.4000", "5"]],
        "ts_ms": round((START.timestamp() + sent_at) * 1000)}})


@pytest.mark.parametrize("late", [0, 4])
def test_old_round_books_neither_refresh_nor_blame_the_new_round(tmp_path, monkeypatch, late):
    frames = [(2 + i / 4, snapshot(FIRST, 2 + i, 2 + i / 4 - late)) for i in range(16)]
    rig = Rig(tmp_path, monkeypatch, [(0, SUBSCRIBED), (.5, snapshot(FIRST, 1, .5)), *frames], seconds=20, real=True)
    rig.switch = (2, SECOND)
    rig.run()
    assert [action for _, action in rig.updates()] == ["delete_markets", "add_markets", "get_snapshot"]
    asked_at, command = [(at, c) for at, c in rig.log if isinstance(c, dict)][-2]
    assert command["params"] == {"sid": 1, "action": "get_snapshot", "market_tickers": [SECOND]}
    # Both steps count from the switch, however many old books arrived after it.
    assert 4.5 <= asked_at <= 5 and 5.5 <= rig.connections[1] <= 6.25
    assert rig.adapter._refresh_counts == {"silence": 1, "stale": 0}


@pytest.mark.parametrize("switch_at", [2, 5])
def test_a_normal_rollover_is_not_a_pause(tmp_path, monkeypatch, switch_at):
    frames = [(.5 + i / 4, snapshot(FIRST, 1 + i, .5 + i / 4)) for i in range(6)]
    rig = Rig(tmp_path, monkeypatch, [(0, SUBSCRIBED), *frames], seconds=switch_at + 2.25, real=True)
    rig.switch = (switch_at, SECOND)

    def meta():
        """The old round closes at 2 s. The next one can take until 5 s to be confirmed."""
        if rig.clock < 2:
            return dict(ticker=FIRST, close_time=utc_iso(START + timedelta(seconds=2)))
        return dict(ticker=SECOND, close_time=utc_iso(START + timedelta(seconds=900))) if rig.clock >= switch_at else None

    def answer(command):
        if command["params"].get("action") == "add_markets":
            assert command["params"]["market_tickers"] == [SECOND] and SECOND not in rig.adapter.books
            rig.inbox.put_nowait(snapshot(SECOND, 7, rig.clock))

    rig.adapter.get_active_market_meta, rig.on_send = meta, answer
    rig.run()
    assert [action for _, action in rig.updates()] == ["delete_markets", "add_markets"]
    assert len(rig.connections) == 1 and rig.adapter._refresh_counts == {"silence": 0, "stale": 0}
    assert set(rig.adapter.books) == {SECOND} and rig.adapter.books[SECOND].is_usable
    # One socket with the same two channels as before.
    assert [c["params"]["channels"] for _, c in rig.log if isinstance(c, dict) and c["cmd"] == "subscribe"] == [
        ["orderbook_delta", "trade"]]


def delta(ticker, seq, sent_at):
    """Add one contract to the 50-cent YES bid."""
    return json.dumps({"type": "orderbook_delta", "sid": 1, "seq": seq, "msg": {
        "market_ticker": ticker, "side": "yes", "price_dollars": "0.5000", "delta_fp": "1",
        "ts_ms": round((START.timestamp() + sent_at) * 1000)}})


def ack(seq):
    return json.dumps({"type": "ok", "id": 9, "sid": 1, "seq": seq, "msg": {"market_tickers": [FIRST]}})


def tape_of(adapter, monkeypatch):
    """Collect every frame the adapter records, as (stream, sequence, active)."""
    taped = []
    monkeypatch.setattr(adapter, "_append_ws_raw", lambda **kw: taped.append(
        (kw["stream"], kw["data"].get("seq"), kw.get("ticker_active"))))
    return taped


def pause_between(rig, start, end, seen):
    """Report no active round for a while, then the same one again."""
    ask = rig.ticker

    def ticker():
        current = ask()
        if start <= rig.clock < end:
            seen.append(dict(rig.adapter.books))
            return None
        return current

    rig.ticker = ticker


def test_the_same_round_resumes_only_from_a_new_snapshot(tmp_path, monkeypatch):
    plan = [(0, SUBSCRIBED), (.5, snapshot(FIRST, 1, .5)), (2, delta(FIRST, 2, 2)), (3, delta(FIRST, 3, 3))]
    rig, seen = Rig(tmp_path, monkeypatch, plan, seconds=4.5, real=True), []
    taped = tape_of(rig.adapter, monkeypatch)
    pause_between(rig, 1.5, 3, seen)

    def answer(command):
        if command["params"].get("action") == "add_markets":
            assert FIRST not in rig.adapter.books
            for message in (ack(4), snapshot(FIRST, 5, rig.clock)):
                rig.inbox.put_nowait(message)

    rig.on_send = answer
    rig.run()
    # Nothing is sent during the pause, and one request each brings the round back.
    assert [action for _, action in rig.updates()] == ["delete_markets", "add_markets"]
    assert all(at >= 3 for at, _ in rig.updates()) and len(rig.connections) == 1
    # The book is gone from the second look on. Frames from the pause are kept, but marked inactive.
    assert len(seen) > 3 and all(books == {} for books in seen[1:])
    assert [row[1:] for row in taped if row[0] == "orderbook_ws"] == [(1, True), (2, False), (3, True), (5, True)]
    book = rig.adapter.books[FIRST]
    assert book.is_usable and book.last_seq == 5 and [int(size) for _, size in book.bids_descending("yes")] == [5]
    assert rig.adapter._l2_clear_gen == 1


def test_a_round_paused_before_its_subscription_waits_for_the_id(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, [(2, SUBSCRIBED), (2, snapshot(FIRST, 1, 2))], seconds=4, real=True)
    taped = tape_of(rig.adapter, monkeypatch)
    pause_between(rig, .5, 1, [])
    rig.on_send = lambda c: (
        rig.inbox.put_nowait(snapshot(FIRST, 2, rig.clock)) if c["params"].get("action") == "add_markets" else None)
    rig.run()
    assert [action for _, action in rig.updates()] == ["delete_markets", "add_markets"]
    assert [row[1:] for row in taped if row[0] == "orderbook_ws"] == [(1, False), (2, True)]
    assert rig.adapter.books[FIRST].is_usable and len(rig.connections) == 1


def test_a_pause_shorter_than_the_loop_still_needs_a_new_snapshot(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch, [])
    taped = tape_of(adapter, monkeypatch)
    adapter.orderbook_sid, adapter.active_tickers = 1, {FIRST}
    adapter.handle_ws_message(snapshot(FIRST, 1, 1))
    adapter.pause(SECOND)  # Another round's pause leaves this book alone.
    assert adapter.books[FIRST].is_usable
    for _ in range(2):
        adapter.pause(FIRST)
    assert adapter.books == {} and adapter._l2_clear_gen == 1
    # A gap in the numbers during the pause asks for nothing and revives nothing.
    assert adapter.handle_ws_message(delta(FIRST, 7, 2)) is None
    assert adapter.books == {} and taped[-1] == ("orderbook_ws", 7, False)
    adapter.build_rotation_commands(SECOND)
    assert adapter._paused_tickers == set()


def test_acknowledgements_are_never_prices(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch, [])
    taped = tape_of(adapter, monkeypatch)
    adapter.orderbook_sid, adapter.active_tickers = 1, {FIRST}
    adapter.handle_ws_message(snapshot(FIRST, 1, 1), received_at_utc=utc_iso(START + timedelta(seconds=1)))
    before = adapter.books[FIRST].immutable_copy()
    # With or without a sequence number, an acknowledgement neither changes nor refreshes the book.
    for text in (ack(2), json.dumps({"type": "ok", "id": 9, "sid": 1})):
        assert adapter.handle_ws_message(text, received_at_utc=utc_iso(START + timedelta(seconds=3))) is None
        assert adapter.books[FIRST] == before
    # The snapshot replaces the book and keeps the time the exchange gave it, however late it arrives.
    assert adapter.handle_ws_message(snapshot(FIRST, 3, 2), received_at_utc=utc_iso(START + timedelta(seconds=4))) is None
    book = adapter.books[FIRST]
    assert book.exchange_ts_ms == round((START.timestamp() + 2) * 1000)
    assert adapter.handle_ws_message(delta(FIRST, 4, 4)) is None
    assert book.is_usable and [int(size) for _, size in book.bids_descending("yes")] == [6]
    assert taped == [("orderbook_ws", 1, True), ("ws_subscription", 2, None), ("orderbook_ws", 3, True), ("orderbook_ws", 4, True)]


def test_an_acknowledgement_that_skips_a_number_is_a_gap(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch, [])
    tape_of(adapter, monkeypatch)
    adapter.orderbook_sid, adapter.active_tickers = 1, {FIRST}
    adapter.handle_ws_message(snapshot(FIRST, 1, 1))
    commands = adapter.handle_ws_message(ack(3))
    assert [c["params"]["action"] for c in commands] == ["delete_markets", "add_markets"]
    assert not adapter.books[FIRST].is_usable
    adapter.handle_ws_message(snapshot(FIRST, 4, 2))
    assert adapter.books[FIRST].is_usable


@pytest.mark.skipif(find_spec("fcntl") is None, reason="The practice readers need POSIX file locks")
@pytest.mark.parametrize("returned", [False, True])
def test_the_real_reader_never_reuses_a_book_from_before_a_pause(tmp_path, monkeypatch, returned):
    from kalshi_btc_lab.quiet_worker import Round

    adapter = make_adapter(tmp_path, monkeypatch, [])
    adapter.raw_writer = RawEventWriter(tmp_path / "raw", "synthetic")
    adapter.orderbook_sid, adapter.active_tickers = 1, {FIRST}

    def receive(second, text):
        return adapter.handle_ws_message(text, received_at_utc=utc_iso(START + timedelta(seconds=second)))

    receive(1, snapshot(FIRST, 1, 1))
    adapter.pause(FIRST)
    receive(2, delta(FIRST, 2, 2))
    assert [c["params"]["action"] for c in adapter._build_resume_commands(FIRST)] == ["delete_markets", "add_markets"]
    # An update that beats the snapshot has no book to apply to, and asks for nothing more.
    assert receive(3, delta(FIRST, 3, 3)) is None
    receive(4, ack(4))
    receive(5, snapshot(FIRST, 5, 5))
    receive(6, delta(FIRST, 6, 6))
    adapter.raw_writer.close()

    market = dict(ticker=FIRST, open_time=utc_iso(START), close_time=utc_iso(START + timedelta(seconds=900)),
                  price_ranges=DEFAULT_TAPERED_PRICE_RANGES)
    # A reader that left during the pause comes back with a new round and reads the whole tape again.
    reader = Round(market, [], started_at=START + timedelta(seconds=2.5) if returned else None)
    connected = []
    for line in (tmp_path / f"raw/date=2026-12-19/market={FIRST}/orderbook_ws.jsonl").read_text().splitlines():
        record = json.loads(line)
        reader.consume(record, parse_utc(record["received_at_utc"]))
        connected.append(reader.connection is not None)
    assert connected == [True, False, False, True, True]
    assert reader.book.last_seq == 6 and [int(size) for _, size in reader.book.bids_descending("yes")] == [6]
    # A round it only saw part of can never open a new position.
    assert reader.complete == (not returned)


def test_a_leftover_book_never_starts_a_round(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch, [])
    adapter.orderbook_sid, adapter.active_tickers = 1, {FIRST}
    adapter.books = {FIRST: object(), SECOND: object()}
    commands = adapter.build_rotation_commands(SECOND)
    assert [c["params"]["action"] for c in commands] == ["delete_markets", "add_markets"] and adapter.books == {}
