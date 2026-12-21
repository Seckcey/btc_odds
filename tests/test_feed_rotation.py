"""Switch rounds on time with synthetic markets and clocks. No network access."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import gzip
from importlib.util import find_spec
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from kalshi_btc_lab.analytics import ParquetAnalytics
from kalshi_btc_lab.collectors import kalshi_http, public_poller, rollover
from kalshi_btc_lab.collectors.kalshi_http import KalshiPublicClient, allowed_kalshi_url, retry_after_seconds
from kalshi_btc_lab.collectors.public_poller import PublicRestCollector, choose_active_market
from kalshi_btc_lab.collectors.rollover import (
    ACTIVE, REJECTED, ROUND, UNKNOWN, WAITING, RoundRollover, find_open_round, find_upcoming, read_round,
    usable_price_ranges,
)
from kalshi_btc_lab.config import LabConfig
from kalshi_btc_lab.economics import DEFAULT_TAPERED_PRICE_RANGES
from kalshi_btc_lab.fair_value import BrtiRingBuffer
from kalshi_btc_lab.round_view import round_snapshot
from kalshi_btc_lab.storage import OperationalStore, RawEventWriter
from kalshi_btc_lab.time_utils import utc_iso

posix = pytest.mark.skipif(find_spec("fcntl") is None, reason="The practice readers need POSIX file locks")
OLD = datetime(2026, 12, 19, 5, tzinfo=UTC)
NEW = OLD + ROUND
LATER = NEW + ROUND


def name(opened):
    closed = opened + ROUND
    return f"KXBTC15M-26DEC19{closed:%H%M}-{closed:%M}"


def market(opened, status="initialized", **changes):
    return dict(ticker=name(opened), event_ticker=name(opened)[:-3], status=status, floor_strike="100000",
                open_time=utc_iso(opened), close_time=utc_iso(opened + ROUND),
                price_ranges=DEFAULT_TAPERED_PRICE_RANGES) | changes


class Clock:
    def __init__(self, at):
        self.at = at

    def now(self):
        return self.at

    def mono(self):
        return (self.at - OLD).total_seconds()

    def move(self, seconds):
        self.at += timedelta(seconds=seconds)


class Client:
    """Answers only what a test sets up. An integer stands for that HTTP error."""

    def __init__(self, clock):
        self.clock = clock
        self.lists = {"open": [], "unopened": [], "settled": [], "window": []}
        self.direct = {}
        self.headers = {}
        self.calls = []

    def reply(self, answer, key):
        at, failed = utc_iso(self.clock.now()), isinstance(answer, int)
        return dict(ok=not failed, http_status=answer if failed else 200, http_headers=self.headers, latency_ms=5.0,
                    requested_at_utc=at, received_at_utc=at, error="synthetic" if failed else None,
                    data=None if failed else {key: answer})

    async def get_markets(self, *, status="open", limit=100, max_retries=1):
        self.calls.append(status)
        return self.reply(self.lists[status], "markets")

    async def get_markets_closing(self, closes_at, *, max_retries=0):
        assert max_retries == 0
        self.calls.append("window")
        return self.reply(self.lists["window"], "markets")

    async def get_market(self, ticker, *, max_retries=1):
        self.calls.append(ticker)
        return self.reply(self.direct.get(ticker, 404), "market")

    async def get_series(self):
        return self.reply({"ticker": "KXBTC15M", "fee_multiplier": 1}, "series")

    async def get_orderbook(self, ticker, *, depth=0):
        return self.reply({"yes_dollars": [["0.5400", "200"]], "no_dollars": [["0.4400", "120"]]}, "orderbook_fp")

    async def get_trades(self, ticker, *, limit=100):
        return self.reply([], "trades")


def switcher(at, first=None):
    clock = Clock(at)
    client, picked = Client(clock), [first] if first else []

    async def activate(found):
        picked.append(found)

    return clock, client, picked, RoundRollover(
        lambda: client, current=lambda now: choose_active_market(picked[-1:], now), activate=activate,
        now=clock.now, monotonic=clock.mono)


def steps(clock, switch, seconds):
    async def go():
        end = clock.at + timedelta(seconds=seconds)
        while clock.at < end:
            clock.move(max(.05, await switch.step()))
    asyncio.run(go())


# --- Choosing the next market ---

def test_only_one_exact_unopened_round_qualifies():
    assert find_upcoming({"markets": [market(LATER), market(NEW)]}, NEW) == name(NEW)
    assert find_upcoming({"markets": [market(NEW), market(NEW)]}, NEW) == name(NEW)


@pytest.mark.parametrize("data", [
    None, [], {}, {"markets": None}, {"markets": [None, "x"]}, {"markets": [market(LATER)]},
    {"markets": [market(NEW), market(NEW, ticker="KXBTC15M-26DEC19OTHER-30")]},
    {"markets": [market(NEW), market(NEW, "active")]},
    {"markets": [market(NEW, "active")]},
    {"markets": [market(NEW, "inactive")]},
    {"markets": [market(NEW, close_time=utc_iso(NEW + 2 * ROUND))]},
    {"markets": [market(NEW, close_time=None)]},
    {"markets": [market(NEW, ticker="KXETH15M-26DEC190530-30")]},
    {"markets": [market(NEW, ticker=7)]},
    {"markets": [market(NEW, event_ticker="KXETH15M-26DEC190530")]},
    {"markets": [market(NEW, series_ticker="KXETH15M")]},
    {"markets": [market(NEW, open_time=utc_iso(NEW + timedelta(seconds=1)))]},
])
def test_ambiguous_or_malformed_lists_offer_nothing(data):
    assert find_upcoming(data, NEW) is None


def test_open_round_needs_one_exact_active_market():
    one = market(NEW, "active", floor_strike=None)
    # A strike can be published later. Everything the readers need to start must be there.
    assert find_open_round({"markets": [one]}, NEW, NEW) is one
    for data in (None, [], {}, {"markets": []}, {"markets": [None]}, {"markets": [market(NEW)]},
                 {"markets": [market(NEW, "inactive")]}, {"markets": [market(LATER, "active")]},
                 {"markets": [one, market(NEW, "active", ticker="KXBTC15M-26DEC19OTHER-30")]},
                 {"markets": [one, market(LATER, "active")]},
                 {"markets": [market(NEW, "active", price_ranges=None)]},
                 {"markets": [market(NEW, "active", ticker="KXETH15M-26DEC190530-30")]}):
        assert find_open_round(data, NEW, NEW) is None
    assert find_open_round({"markets": [one]}, NEW, NEW - timedelta(milliseconds=1)) is None
    assert find_open_round({"markets": [one]}, NEW, LATER) is None


@pytest.mark.parametrize("ranges", [
    None, [], "x", {}, [None], [{}], [{"start": "0", "end": "1", "step": "0"}], [{"start": "0", "end": "1", "step": "1e-9"}],
    [{"start": "1", "end": "0", "step": ".01"}], [{"start": "0", "end": "2", "step": ".01"}],
    [{"start": "0", "end": "1", "step": "nan"}], [{"start": "0", "end": "1", "step": ".01"}] * 21,
])
def test_broken_price_grid_is_refused(ranges):
    assert not usable_price_ranges(ranges)
    assert usable_price_ranges(list(DEFAULT_TAPERED_PRICE_RANGES))


@pytest.mark.parametrize("answer,second,expected", [
    (market(NEW, "active"), 0, ACTIVE),
    (market(NEW, "active", floor_strike=None), 0, ACTIVE),
    (market(NEW, "active"), 899.999, ACTIVE),
    (market(NEW, "active"), -.001, WAITING),
    (market(NEW, "active"), 900, WAITING),
    (market(NEW), 1, WAITING),
    (market(NEW, "inactive"), 1, WAITING),
    (market(LATER, "active"), 1, REJECTED),
    (market(NEW, "active", close_time=utc_iso(LATER + ROUND)), 1, REJECTED),
    (market(NEW, "active", open_time=utc_iso(OLD)), 1, REJECTED),
    (market(NEW, "active", price_ranges=None), 1, UNKNOWN),
    ([], 1, UNKNOWN),
    (503, 1, UNKNOWN),
])
def test_direct_lookup_needs_the_exact_active_round(answer, second, expected):
    reply = Client(Clock(NEW)).reply(answer, "market")
    verdict, found = read_round(reply, name(NEW), NEW, NEW + timedelta(seconds=second))
    assert verdict == expected and (found is not None) == (expected == ACTIVE)


@pytest.mark.parametrize("reply", [None, [], {}, {"ok": 1, "data": {"market": market(NEW, "active")}}, {"ok": True, "data": 3}])
def test_malformed_replies_prove_nothing(reply):
    assert read_round(reply, name(NEW), NEW, NEW) == (UNKNOWN, None)


# --- The switch itself ---

def test_prepares_early_and_switches_only_once_active():
    async def go():
        clock, client, picked, switch = switcher(NEW - timedelta(seconds=60), market(OLD, "active"))
        client.lists["unopened"] = [market(LATER), market(NEW)]
        await switch.step()
        assert switch.candidates == {NEW: name(NEW)}
        clock.move(1)
        await switch.step()
        # Knowing the next round is not the same as starting it.
        assert client.calls == ["unopened"] and len(picked) == 1
        clock.at = NEW
        client.direct[name(NEW)] = market(NEW)
        assert await switch.step() == .5 and len(picked) == 1
        clock.move(.5)
        client.direct[name(NEW)] = market(NEW, "active", floor_strike="123")
        await switch.step()
        # Fresh details from the direct reply, not the candidate seen earlier.
        assert picked[-1]["floor_strike"] == "123"
        assert client.calls == ["unopened", name(NEW), name(NEW)]
        clock.move(1)
        await switch.step()
        assert len(client.calls) == 3
    asyncio.run(go())


def test_the_wait_never_runs_past_the_boundary():
    async def go():
        clock, client, _, switch = switcher(NEW - timedelta(seconds=1.2), market(OLD, "active"))
        client.lists["unopened"] = [market(NEW)]
        assert await switch.step() == pytest.approx(1.2)
    asyncio.run(go())


def test_no_request_in_the_quiet_part_of_a_round():
    clock, client, _, switch = switcher(OLD, market(OLD, "active"))
    steps(clock, switch, 700)
    assert client.calls == []


@pytest.mark.parametrize("second", [0, 30, 500, 850])
def test_restart_or_failed_preparation_asks_for_the_exact_window(second):
    async def go():
        _, client, picked, switch = switcher(NEW + timedelta(seconds=second))
        client.lists["window"] = [market(NEW, "active")]
        await switch.step()
        assert [m["ticker"] for m in picked] == [name(NEW)]
        # The round is already open, so the unopened list is not asked again.
        assert client.calls == ["window"]
    asyncio.run(go())


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("answer", [404, 503])
def test_failures_stay_bounded_and_select_nothing(known, answer):
    clock, client, picked, switch = switcher(NEW)
    client.direct[name(NEW)] = client.lists["window"] = answer
    if known:
        switch.candidates = {NEW: name(NEW)}
    steps(clock, switch, 120)
    assert not picked and 10 < len(client.calls) <= 65
    # A ticker the exchange does not know is replaced by the filtered lookup.
    assert client.calls.count(name(NEW)) == (0 if not known else 1 if answer == 404 else len(client.calls))
    before = len(client.calls)
    steps(clock, switch, 300)
    assert len(client.calls) - before <= 21


def test_still_prepares_the_next_round_when_this_one_never_confirms():
    clock, client, picked, switch = switcher(NEW + timedelta(seconds=700))
    client.lists["window"], client.lists["unopened"] = 503, [market(LATER)]
    steps(clock, switch, 100)
    assert not picked and switch.candidates == {LATER: name(LATER)} and client.calls.count("unopened") == 1


@pytest.mark.parametrize("header", ["Retry-After", "retry-after", "RETRY-AFTER"])
def test_rate_limit_is_respected(header):
    async def go():
        clock, client, picked, switch = switcher(NEW)
        switch.candidates, client.headers = {NEW: name(NEW)}, {header: "7"}
        client.direct[name(NEW)] = 429
        await switch.step()
        for _ in range(3):
            clock.move(2)
            await switch.step()
        assert len(client.calls) == 1 and switch.held() == pytest.approx(1)
        clock.move(1.1)
        client.direct[name(NEW)] = market(NEW, "active")
        await switch.step()
        assert len(client.calls) == 2 and len(picked) == 1
    asyncio.run(go())


def test_rate_limit_values():
    for value, expected in (("3", 3), (4, 4), ("0", 0), ("nan", 2), ("inf", 2), ("-1", 2), ("Wed, 21 Oct 2026", 2), (None, 2)):
        assert retry_after_seconds({"http_headers": {"retry-after": value}}) == expected
    for reply in (None, [], {}, {"http_headers": None}, {"http_headers": {"Age": "9"}}):
        assert retry_after_seconds(reply) == 2


def test_unanswered_request_cannot_block_the_switch():
    async def go():
        clock, client, picked, switch = switcher(NEW)
        switch.candidates, switch.REQUEST_SECONDS = {NEW: name(NEW)}, .01

        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        answer, client.get_market = client.get_market, hang
        assert await switch.step() == .5
        clock.move(.5)
        client.get_market, client.direct[name(NEW)] = answer, market(NEW, "active")
        await switch.step()
        assert len(picked) == 1
    asyncio.run(asyncio.wait_for(go(), 4))


def test_mismatched_candidate_stays_out_for_the_round():
    async def go():
        clock, client, picked, switch = switcher(NEW)
        wrong = "KXBTC15M-26DEC19OTHER-30"
        switch.candidates = {NEW: wrong}
        client.direct[wrong] = market(LATER, "active", ticker=wrong)
        await switch.step()
        assert not switch.candidates and switch.rejected == {wrong} and not picked
        client.lists["window"] = [market(NEW, "active", ticker=wrong)]
        clock.move(1)
        await switch.step()
        switch.requeue(wrong, NEW)
        assert not picked and not switch.candidates
        client.lists["window"] = [market(NEW, "active")]
        clock.move(1)
        await switch.step()
        assert picked[-1]["ticker"] == name(NEW) and client.calls == [wrong, "window", "window"]
    asyncio.run(go())


def test_paused_or_delayed_round_waits():
    clock, client, picked, switch = switcher(NEW)
    switch.candidates = {NEW: name(NEW)}
    client.direct[name(NEW)] = market(NEW, "inactive")
    steps(clock, switch, 30)
    assert not picked and switch.candidates
    client.direct[name(NEW)] = market(NEW, "active")
    steps(clock, switch, 4)
    assert len(picked) == 1


def test_a_failed_check_does_not_end_the_task():
    async def go():
        switch, seen, done = switcher(NEW)[-1], [], asyncio.Event()
        switch.IDLE_SECONDS = 0

        async def step():
            seen.append(1)
            if len(seen) == 1:
                raise RuntimeError("synthetic")
            done.set()
            return 3600

        switch.step = step
        task = asyncio.create_task(switch.run())
        await asyncio.wait_for(done.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())


# --- The collector around it ---

@pytest.fixture
def feed(tmp_path, monkeypatch):
    clock = Clock(NEW - timedelta(seconds=60))
    client = Client(clock)
    for module in (public_poller, rollover):
        monkeypatch.setattr(module, "utc_now", clock.now)
    config = LabConfig(data_dir=tmp_path / "data", research_dir=None, auth_enabled=False)
    config.ensure_directories()
    store, raw = OperationalStore(config.db_path), RawEventWriter(config.raw_dir, "test")
    events, record, scored = [], store.record_health_event, []

    def remember(**event):
        events.append(event)
        return record(**event)

    monkeypatch.setattr(store, "record_health_event", remember)
    collector = PublicRestCollector(
        config=config, store=store, raw_writer=raw, client=client, session_id="test",
        parquet_analytics=ParquetAnalytics(config.parquet_dir),
        coordinator=SimpleNamespace(evaluate_live_tick=lambda **tick: scored.append(tick["market_meta"]["ticker"])))
    collector.rollover._monotonic = clock.mono
    collector._last_parquet_refresh = time.monotonic()  # Background exports are not part of these tests.
    client.lists["open"] = [market(OLD, "active")]

    async def poll():
        collector._last_open_markets_mono = float("-inf")
        return await collector.poll_once()

    def tickers(table):
        with closing(sqlite3.connect(config.db_path)) as db:
            return [row[0] for row in db.execute(f"SELECT ticker FROM {table}")]

    async def switch(**changes):
        """Poll the old round, then start the new one while the open list still shows the old one."""
        await poll()
        clock.at = NEW + timedelta(seconds=1)
        client.direct[name(NEW)] = market(NEW, "active", **changes)
        collector.rollover.candidates = {NEW: name(NEW)}
        await collector.rollover.step()

    def hold_books(only):
        """Keep replies for one ticker waiting until the returned event is set."""
        gate, asked, answer = asyncio.Event(), [], client.get_orderbook

        async def slow(ticker, *, depth=0):
            asked.append(ticker)
            if ticker == only:
                await gate.wait()
            return await answer(ticker, depth=depth)

        client.get_orderbook = slow
        return gate, asked

    yield SimpleNamespace(clock=clock, client=client, collector=collector, events=events, poll=poll, switch=switch,
                          tickers=tickers, store=store, scored=scored, hold_books=hold_books,
                          raw=config.raw_dir / "date=2026-12-19")
    raw.close()
    store.close()


async def settle():
    for _ in range(50):
        await asyncio.sleep(0)


def test_candidate_stays_private_until_it_opens(feed):
    async def go():
        await feed.poll()
        feed.client.lists["unopened"] = [market(NEW)]
        await feed.collector.rollover.step()
        assert feed.collector.rollover.candidates == {NEW: name(NEW)}
        assert feed.collector.active_ticker == name(OLD)
        assert set(feed.tickers("markets")) == set(feed.tickers("observed_markets")) == {name(OLD)}
    asyncio.run(go())


def test_stale_open_list_cannot_undo_the_switch(feed):
    async def go():
        await feed.switch()
        assert feed.collector.active_ticker == name(NEW)
        # The readers need both the active status and a recorded book.
        assert name(NEW) in feed.tickers("markets") and name(NEW) in feed.tickers("observed_markets")
        for _ in range(3):
            feed.clock.move(13)
            result = await feed.poll()
            assert result["active_ticker"] == name(NEW) and result["book_usable"]
            assert feed.collector.active_market["ticker"] == name(NEW)
        feed.client.lists["open"] = [market(NEW, "active", floor_strike="101000")]
        await feed.poll()
        assert feed.collector.active_market["floor_strike"] == "101000"
        kinds = [e["event_type"] for e in feed.events]
        assert kinds.count("market_rotation") == kinds.count("round_confirmed_directly") == 1
        assert "no_active_market" not in kinds
        [confirmed] = [e for e in feed.events if e["event_type"] == "round_confirmed_directly"]
        assert confirmed["details"] == {"seconds_after_open": 1.0}
    asyncio.run(go())


@pytest.mark.parametrize("answer,kept", [
    (market(NEW, "active"), True), (503, True), (market(NEW, "inactive"), False),
    (market(NEW, "active", close_time=utc_iso(LATER + ROUND)), False),
])
def test_missing_from_a_fresh_list_is_checked_directly(feed, answer, kept):
    async def go():
        await feed.switch()
        feed.client.direct[name(NEW)] = answer
        await feed.poll()
        collector = feed.collector
        assert (collector.active_market is not None) == (collector.live_market is not None) == kept
        assert (collector.latest_book_summary is not None) == (collector.live_ticker is not None) == kept
    asyncio.run(go())


def test_paused_round_recovers_even_if_every_list_is_stale(feed):
    async def go():
        await feed.switch()
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        await feed.poll()
        # The list now shows the round again, but only a direct answer can bring it back.
        feed.client.lists["open"] = [market(NEW, "active", floor_strike="999")]
        scored = len(feed.scored)
        await feed.poll()
        await feed.collector.poll_once()
        assert feed.collector.live_market is None and feed.collector.live_ticker is None and len(feed.scored) == scored
        assert feed.store.get_market(name(NEW))["floor_strike_text"] == "100000"
        assert feed.collector.rollover.candidates == {NEW: name(NEW)}
        feed.clock.move(1)
        await feed.collector.rollover.step()
        assert feed.collector.live_market is None
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.clock.move(1)
        await feed.collector.rollover.step()
        assert feed.collector.live_ticker == feed.collector.live_market["ticker"] == name(NEW)
        assert feed.collector.latest_book_summary["ticker"] == name(NEW)
        assert not {"window", "unopened"} & set(feed.client.calls)
        # It can pause and recover again.
        feed.client.lists["open"] = []
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        await feed.poll()
        assert feed.collector.live_market is None
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.clock.move(1)
        await feed.collector.rollover.step()
        assert feed.collector.live_market is not None
    asyncio.run(go())


def test_mismatched_timeline_never_revives_from_a_list(feed):
    async def go():
        await feed.switch()
        feed.client.direct[name(NEW)] = market(NEW, "active", close_time=utc_iso(LATER + ROUND))
        await feed.poll()
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.client.lists["open"] = feed.client.lists["window"] = [market(NEW, "active")]
        for _ in range(3):
            feed.clock.move(5)
            await feed.collector.rollover.step()
            await feed.poll()
            assert feed.collector.live_market is None and feed.collector.live_ticker is None
    asyncio.run(go())


def test_confirmed_round_expires_with_its_window(feed):
    async def go():
        await feed.switch()
        feed.clock.at = LATER
        # Nothing is live from the first moment after the close, before any poll notices.
        assert feed.collector.live_market is None and feed.collector.live_ticker == name(NEW)
        await feed.poll()
        assert feed.collector.active_market is None and feed.collector._direct_market is None
        assert feed.collector.latest_book_summary is None and feed.collector.latest_friction_yes is None
    asyncio.run(go())


def test_old_list_rows_never_overwrite_confirmed_or_settled_ones(feed):
    async def go():
        await feed.switch()
        feed.store.upsert_markets([dict(ticker=name(OLD), status="finalized", result="yes")])
        feed.client.lists["open"] = [market(OLD, "active"), market(NEW, floor_strike="999")]
        await feed.poll()
        assert feed.store.get_market(name(OLD))["status"] == "finalized"
        saved = feed.store.get_market(name(NEW))
        assert saved["status"] == "active" and saved["floor_strike_text"] == "100000"
    asyncio.run(go())


def test_round_starts_without_a_strike_and_fills_it_in_later(feed):
    async def go():
        await feed.switch(floor_strike=None)
        assert feed.collector.live_market["floor_strike"] is None and feed.collector.latest_book_summary["usable"]
        saved = feed.store.get_market(name(NEW))
        assert saved["floor_strike_text"] is None and saved["price_ranges"]
        # It looks again sooner than usual, but not on every poll.
        feed.client.lists["open"] = [market(NEW, "active", floor_strike="101000")]
        feed.collector._last_open_markets_mono = time.monotonic()
        await feed.collector.poll_once()
        assert feed.collector.live_market["floor_strike"] is None
        feed.collector._last_open_markets_mono = time.monotonic() - 6
        await feed.collector.poll_once()
        assert feed.collector.live_market["floor_strike"] == "101000"
        # A later reply without the strike does not erase it.
        feed.client.lists["open"] = []
        await feed.poll()
        assert feed.collector.live_market["floor_strike"] == "101000"
        assert feed.store.get_market(name(NEW))["floor_strike_text"] == "101000"
    asyncio.run(go())


@pytest.mark.parametrize("poll_first", [True, False])
def test_poll_and_early_switch_share_one_first_book(feed, poll_first):
    async def go():
        await feed.poll()
        feed.scored.clear()
        feed.clock.at = NEW + timedelta(seconds=1)
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.client.lists["open"] = [market(NEW, "active")]
        feed.collector.rollover.candidates = {NEW: name(NEW)}
        gate, asked = feed.hold_books(name(NEW))
        work = [feed.poll, feed.collector.rollover.step]
        tasks = [asyncio.create_task(one()) for one in (work if poll_first else reversed(work))]
        await settle()
        gate.set()
        await asyncio.gather(*tasks)
        assert asked == feed.scored == [name(NEW)]
        assert feed.tickers("book_observations").count(name(NEW)) == 1
        # The next poll records a new book as usual.
        await feed.poll()
        assert feed.tickers("book_observations").count(name(NEW)) == 2 and not feed.collector._captures
    asyncio.run(asyncio.wait_for(go(), 10))


def test_late_old_book_is_recorded_but_never_current(feed):
    async def go():
        await feed.poll()
        gate, _ = feed.hold_books(name(OLD))
        late = asyncio.create_task(feed.collector._capture_round(market(OLD, "active"), 9))
        await settle()
        feed.clock.at = NEW + timedelta(seconds=1)
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.collector.rollover.candidates = {NEW: name(NEW)}
        await feed.collector.rollover.step()
        current, stamp = feed.collector.latest_book_summary, feed.collector.last_valid_book_utc
        assert current["ticker"] == name(NEW)
        feed.scored.clear()
        feed.clock.move(1)
        gate.set()
        summary, _ = await late
        assert summary["usable"] and summary["ticker"] == name(OLD) and feed.scored == []
        assert feed.collector.latest_book_summary is current and feed.collector.last_valid_book_utc == stamp
    asyncio.run(asyncio.wait_for(go(), 10))


def test_book_that_arrives_after_the_close_is_never_scored(feed):
    async def go():
        await feed.poll()
        before, stamp = feed.collector.latest_book_summary, feed.collector.last_valid_book_utc
        feed.scored.clear()
        gate, _ = feed.hold_books(name(OLD))
        late = asyncio.create_task(feed.collector._capture_round(market(OLD, "active"), 9))
        await settle()
        feed.clock.at = NEW + timedelta(milliseconds=1)
        gate.set()
        await late
        # The next round is not confirmed yet, so the old ticker is still the last one known.
        assert feed.collector.active_ticker == name(OLD) and feed.scored == []
        assert feed.collector.latest_book_summary is before and feed.collector.last_valid_book_utc == stamp
        assert feed.tickers("book_observations").count(name(OLD)) == 2
    asyncio.run(asyncio.wait_for(go(), 10))


def test_rate_limit_on_the_normal_poll_also_holds_the_switch(feed):
    async def go():
        await feed.poll()
        feed.clock.at = NEW + timedelta(seconds=1)
        feed.collector.rollover.candidates = {NEW: name(NEW)}
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.client.headers, feed.client.lists["open"] = {"retry-after": "9"}, 429
        await feed.poll()
        calls = len(feed.client.calls)
        assert await feed.collector.rollover.step() == pytest.approx(9)
        feed.clock.move(8.9)
        await feed.collector.rollover.step()
        assert len(feed.client.calls) == calls
        feed.clock.move(.2)
        await feed.collector.rollover.step()
        assert feed.collector.live_ticker == name(NEW)
    asyncio.run(go())


@pytest.mark.parametrize("running", [True, False])
def test_old_tape_is_sealed_after_the_readers_finish(feed, running):
    async def go():
        tape = feed.raw / f"market={name(OLD)}" / "orderbook_rest.jsonl"
        feed.collector.running = running
        await feed.switch()
        await feed.poll()
        assert tape.exists() == running
        if running:
            feed.collector._retired[name(OLD)] = 0.0
            await feed.poll()
        assert not tape.exists() and tape.with_suffix(".jsonl.gz").exists()
        assert not feed.collector._retired
    asyncio.run(go())


# --- One rate limit for every request ---

def watch(client):
    """List every request from now on, whichever method sends it."""
    sent = []
    for method in ("get_markets", "get_markets_closing", "get_market", "get_series", "get_orderbook", "get_trades"):
        def call(*args, _send=getattr(client, method), _name=method, **kwargs):
            sent.append(_name)
            return _send(*args, **kwargs)
        setattr(client, method, call)
    return sent


def limit(feed, seconds):
    feed.collector.rollover.note({"http_status": 429, "http_headers": {"retry-after": str(seconds)}})


@pytest.mark.parametrize("headers,wait", [({"retry-after": "9"}, 9), ({"Retry-After": "9"}, 9), ({}, 2)])
def test_rate_limit_on_the_switch_also_holds_the_normal_poll(feed, headers, wait):
    async def go():
        await feed.poll()
        switch, expired = feed.collector.rollover, []
        feed.collector.coordinator.expire_stale_orders = expired.append
        feed.clock.at = NEW + timedelta(seconds=.05)
        switch.candidates = {NEW: name(NEW)}
        feed.client.direct[name(NEW)], feed.client.headers = 429, headers
        await switch.step()
        sent = watch(feed.client)
        feed.clock.move(.45)
        for polls in (1, 2):
            assert (await feed.poll())["book_usable"] is False
            # Resting orders still expire, and the closed round is not used again.
            assert len(expired) == polls and sent == []
            assert switch.held() == pytest.approx(wait - .45)
            assert feed.collector.active_market is None and feed.collector.latest_book_summary is None
        assert "no_active_market" not in [e["event_type"] for e in feed.events]
        feed.client.lists["open"] = [market(NEW, "active")]
        feed.clock.move(wait - .4)
        await feed.poll()
        assert feed.collector.live_ticker == name(NEW) and feed.collector.latest_book_summary["ticker"] == name(NEW)
        assert sent[0] == "get_markets" and {"get_orderbook", "get_trades"} <= set(sent)
    asyncio.run(go())


def test_a_reply_during_another_request_holds_the_next_one_at_once(feed):
    async def go():
        await feed.poll()
        gate, _ = feed.hold_books(name(OLD))

        async def refused(ticker, *, limit=100):
            return feed.client.reply(429, "trades")

        feed.client.get_trades, feed.client.headers = refused, {"retry-after": "7"}
        polling = asyncio.create_task(feed.poll())
        await settle()
        # The book request is still waiting.
        assert not polling.done() and feed.collector.rollover.held() == pytest.approx(7)
        sent = watch(feed.client)
        await feed.collector.rollover.step()  # Preparing the next round is due, but not allowed yet.
        gate.set()
        assert (await polling)["book_usable"] and sent == []
    asyncio.run(asyncio.wait_for(go(), 10))


def test_rate_limited_list_keeps_an_open_round_but_never_a_closed_one(feed):
    async def go():
        feed.clock.at = NEW - timedelta(seconds=5)
        await feed.poll()
        feed.client.lists["open"], feed.client.headers = 429, {"retry-after": "30"}
        await feed.poll()
        assert feed.collector.live_market["ticker"] == name(OLD)
        sent = watch(feed.client)
        await feed.poll()
        assert feed.collector.live_market["ticker"] == name(OLD)
        feed.clock.at = NEW + timedelta(seconds=1)
        await feed.poll()
        assert feed.collector.active_market is None and sent == []
        # Another failure of the list is not a rate limit, and holds nothing.
        feed.clock.move(30)
        feed.client.lists["open"] = 503
        await feed.poll()
        assert sent == ["get_markets"] and feed.collector.rollover.held() == 0
    asyncio.run(go())


def test_results_due_during_a_rate_limit_are_asked_for_afterwards(feed):
    async def go():
        await feed.switch()
        limit(feed, 3)
        before = feed.client.calls.count("settled")
        await feed.poll()
        await feed.poll()
        assert feed.client.calls.count("settled") == before
        feed.clock.move(3.1)
        await feed.poll()
        await feed.poll()
        assert feed.client.calls.count("settled") == before + 1
    asyncio.run(go())


def test_the_loop_keeps_its_pace_during_a_rate_limit(feed):
    async def go():
        collector, stop, polls = feed.collector, asyncio.Event(), []

        async def poll_once():
            polls.append(1)
            if len(polls) == 4:
                stop.set()

        collector.config, collector.poll_once = SimpleNamespace(poll_interval_seconds=.1), poll_once
        collector.rollover.held, collector.consecutive_errors = lambda: 60.0, 4
        await asyncio.wait_for(collector.run_forever(stop), 3)
        assert len(polls) == 4 and feed.client.calls == []
    asyncio.run(go())


@pytest.mark.parametrize("statuses,limited,sent", [
    ([429, 200], False, 1),  # The collector waits it out, not the transport.
    ([503, 200], False, 2),
    ([503, 200], True, 1),  # Another request was rate limited while this one waited to retry.
    ([429, 200], None, 2),  # Without a collector nothing changes.
])
def test_transport_retries_respect_the_shared_limit(monkeypatch, statuses, limited, sent):
    seen, held = [], [0.0]

    def answer(request):
        seen.append(request.url.path)
        return httpx.Response(statuses[len(seen) - 1], headers={"retry-after": "9"}, json={})

    async def sleep(seconds):
        held[0] = 9.0 if limited else 0.0

    async def go():
        client = KalshiPublicClient(transport=httpx.MockTransport(answer))
        if limited is not None:
            client.held = lambda: held[0]
        monkeypatch.setattr(kalshi_http.asyncio, "sleep", sleep)
        try:
            return await client.get_series()
        finally:
            await client.aclose()

    reply = asyncio.run(go())
    assert len(seen) == sent and reply["http_status"] == statuses[sent - 1]


def test_the_collector_gives_its_own_client_the_shared_limit(feed):
    async def go():
        client = KalshiPublicClient(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
        old = feed.collector
        made = PublicRestCollector(config=old.config, store=feed.store, raw_writer=old.raw_writer, client=client,
                                   session_id="other", parquet_analytics=old.parquet_analytics)
        assert client.held() == 0
        made.rollover.note({"http_status": 429, "http_headers": {}})
        # Limits belong to one collector.
        assert 1 < client.held() <= 2 and old.rollover.held() == 0
        await client.aclose()
    asyncio.run(go())


# --- A paused or rejected round drives nothing ---

WRONG = market(NEW, "active", close_time=utc_iso(LATER + ROUND), floor_strike="999", price_ranges=None)


def reader_choice(feed):
    """What the practice readers' own query selects from this store right now."""
    from kalshi_btc_lab import quiet_worker

    with closing(quiet_worker.open_reader(feed.store.db_path.parents[1])) as db:
        found = quiet_worker.current_market(db, feed.clock.now())
    return found and found["ticker"]


@posix
@pytest.mark.parametrize("answer", [market(NEW, "inactive"), WRONG])
def test_practice_readers_drop_a_paused_or_rejected_round(feed, answer):
    async def go():
        await feed.switch()
        assert reader_choice(feed) == name(NEW)
        feed.client.direct[name(NEW)] = answer
        await feed.poll()
        assert feed.collector.live_market is None and reader_choice(feed) is None
        feed.client.lists["open"] = [market(NEW, "active", floor_strike="999")]
        await feed.poll()
        assert reader_choice(feed) is None
        # Only a direct answer brings a paused round back. A rejected one stays out.
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.clock.move(1)
        await feed.collector.rollover.step()
        assert reader_choice(feed) == (None if answer is WRONG else name(NEW))
    asyncio.run(go())


@pytest.mark.parametrize("answer,status", [
    (market(NEW, "inactive"), "inactive"), (market(NEW, "closed", floor_strike="999"), "closed"), (WRONG, "unconfirmed"),
])
def test_only_the_saved_status_changes(feed, answer, status):
    async def go():
        await feed.switch()
        paused, before = [], feed.store.get_market(name(NEW))
        feed.collector.ws_adapter = SimpleNamespace(pause=paused.append)
        feed.client.direct[name(NEW)] = answer
        await feed.poll()
        feed.client.lists["open"] = [market(NEW, "active", floor_strike="999")]
        await feed.poll()
        after = feed.store.get_market(name(NEW))
        assert {k for k in after if after[k] != before[k]} - {"updated_at_utc"} == {"status"}
        assert after["status"] == status and paused == [name(NEW)]
    asyncio.run(go())


def test_a_settled_round_is_never_reopened_or_downgraded(feed):
    async def go():
        await feed.switch()
        feed.store.upsert_markets([dict(ticker=name(NEW), status="finalized", result="yes")])
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        await feed.poll()
        saved = feed.store.get_market(name(NEW))
        assert (saved["status"], saved["result"]) == ("finalized", "yes") and feed.collector.live_market is None
    asyncio.run(go())


@pytest.mark.parametrize("known", [True, False])
def test_a_round_left_active_by_an_earlier_run_is_corrected(feed, known):
    async def go():
        await feed.poll()
        feed.collector._store_live_market(market(NEW, "active"))
        feed.clock.at = NEW + timedelta(seconds=1)
        switch = feed.collector.rollover
        switch.candidates = {NEW: name(NEW)} if known else {}

        async def answer(status):
            feed.client.direct[name(NEW)], feed.client.lists["window"] = market(NEW, status), [market(NEW, status)]
            await switch.step()
            feed.clock.move(1)
            return feed.store.get_market(name(NEW))["status"]

        # Not opened yet is older news than the active status on record.
        assert await answer("initialized") == "active"
        assert await answer("inactive") == await answer("inactive") == "inactive"
        assert [e["event_type"] for e in feed.events].count("round_suspended") == 1
        assert await answer("active") == "active" and feed.collector.live_ticker == name(NEW)
    asyncio.run(go())


def test_a_direct_pause_beats_a_list_that_arrived_first(feed):
    async def go():
        await feed.poll()
        feed.clock.at = NEW + timedelta(seconds=1)
        feed.collector.rollover.candidates = {NEW: name(NEW)}
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        gate, answer = asyncio.Event(), feed.client.get_market

        async def slow(ticker, *, max_retries=1):
            await gate.wait()
            return await answer(ticker)

        feed.client.get_market = slow
        asking = asyncio.create_task(feed.collector.rollover.step())
        await settle()
        feed.client.lists["open"] = [market(NEW, "active")]
        await feed.poll()
        assert feed.collector.live_ticker == name(NEW)
        gate.set()
        await asking
        assert feed.collector.live_ticker is None and feed.store.get_market(name(NEW))["status"] == "inactive"
    asyncio.run(asyncio.wait_for(go(), 10))


def test_a_book_requested_before_a_pause_is_not_current_after_it(feed):
    async def go():
        await feed.switch()
        answer = feed.client.get_orderbook
        gate, _ = feed.hold_books(name(NEW))
        late = asyncio.create_task(feed.collector._capture_round(feed.collector.live_market, 9))
        await settle()
        feed.client.get_orderbook = answer
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        await feed.poll()
        feed.client.direct[name(NEW)] = market(NEW, "active")
        feed.clock.move(1)
        await feed.collector.rollover.step()
        current = feed.collector.latest_book_summary
        assert current["ticker"] == name(NEW)
        feed.scored.clear()
        gate.set()
        summary, _ = await late
        assert summary["usable"] and feed.collector.latest_book_summary is current and feed.scored == []
        assert not feed.collector._captures
    asyncio.run(asyncio.wait_for(go(), 10))


@pytest.mark.parametrize("answer,status", [
    (market(NEW, "inactive"), "inactive"), (market(NEW, "closed"), "closed"),
    (market(NEW, close_time=utc_iso(LATER + ROUND)), "unconfirmed"),
])
def test_late_not_opened_news_cannot_undo_a_direct_confirmation(feed, answer, status):
    async def go():
        collector, paused = feed.collector, []
        collector.ws_adapter = SimpleNamespace(pause=paused.append)
        await feed.poll()
        feed.clock.at = NEW + timedelta(seconds=1)
        collector.rollover.candidates = {NEW: name(NEW)}
        # Before any confirmation, the same answer starts nothing.
        feed.client.direct[name(NEW)] = market(NEW)
        await collector.rollover.step()
        assert collector.live_market is None and collector.active_ticker == name(OLD)
        assert name(NEW) not in feed.tickers("markets")
        feed.clock.move(1)
        feed.client.direct[name(NEW)] = market(NEW, "active")
        await collector.rollover.step()
        feed.client.direct[name(NEW)] = market(NEW, floor_strike="999")
        for listed in ([market(OLD, "active")], [market(OLD, "active"), market(NEW, floor_strike="999")]):
            feed.clock.move(5)
            feed.client.lists["open"], asked = listed, feed.client.calls.count(name(NEW))
            assert (await feed.poll())["book_usable"]
            assert feed.client.calls.count(name(NEW)) == asked + 1
            assert collector.live_ticker == collector.live_market["ticker"] == name(NEW)
            assert (collector.live_market["status"], collector.live_market["floor_strike"]) == ("active", "100000")
            saved = feed.store.get_market(name(NEW))
            assert (saved["status"], saved["floor_strike_text"]) == ("active", "100000")
        assert paused == [] and "round_suspended" not in [e["event_type"] for e in feed.events]
        # A real pause or a contradiction still stops the round, and the late answer cannot restart it.
        feed.client.direct[name(NEW)] = answer
        await feed.poll()
        feed.client.direct[name(NEW)] = market(NEW)
        feed.clock.move(1)
        await collector.rollover.step()
        await feed.poll()
        assert collector.live_market is None and collector.live_ticker is None and paused == [name(NEW)]
        assert feed.store.get_market(name(NEW))["status"] == status
    asyncio.run(go())


def test_late_not_opened_news_cannot_extend_a_round_past_its_close(feed):
    async def go():
        await feed.switch()
        feed.client.direct[name(NEW)], answer = market(NEW), feed.client.get_market

        async def crossing(ticker, *, max_retries=1):
            feed.clock.at = LATER
            return await answer(ticker)

        feed.client.get_market = crossing
        await feed.poll()
        assert feed.collector.live_market is None and feed.collector.active_market is None
        # Without a pause, the old connection stays until the next round is confirmed.
        await feed.poll()
        assert feed.collector.live_ticker == name(NEW) and not feed.collector._suppressed
    asyncio.run(go())


def test_a_pause_outlasts_the_close_until_the_next_round(feed):
    async def go():
        collector, paused, settled = feed.collector, [], []
        await feed.switch()
        collector.ws_adapter = SimpleNamespace(pause=paused.append)
        collector.coordinator.settle_market = lambda ticker, **result: settled.append(ticker)
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        await feed.poll()
        feed.clock.at = NEW + timedelta(seconds=901)
        for listed in ([], [market(NEW, "active", floor_strike="999")], [market(OLD, "active")]):
            feed.client.lists["open"] = listed
            await feed.poll()
            assert collector.active_ticker == name(NEW)
            assert collector.live_market is None and collector.live_ticker is None
            assert set(collector._suppressed) == {name(NEW)}
            saved = feed.store.get_market(name(NEW))
            assert (saved["status"], saved["floor_strike_text"]) == ("inactive", "100000")
            feed.clock.move(5)
        assert settled == []
        collector.rollover.candidates = {LATER: name(LATER)}
        feed.client.direct[name(LATER)] = market(LATER, "active")
        await collector.rollover.step()
        assert collector.live_ticker == collector.live_market["ticker"] == name(LATER)
        # Once replaced, the paused round is forgotten here, and its result is saved as usual.
        feed.client.lists["settled"] = [market(NEW, "finalized", result="yes")]
        await feed.poll()
        assert not collector._suppressed and collector.live_ticker == name(LATER)
        saved = feed.store.get_market(name(NEW))
        assert (saved["status"], saved["result"], saved["floor_strike_text"]) == ("finalized", "yes", "100000")
        assert settled == [name(NEW)] and paused == [name(NEW)]
    asyncio.run(go())


@posix
def test_practice_readers_follow_late_news_a_pause_and_the_next_round(feed):
    async def go():
        await feed.switch()
        feed.client.direct[name(NEW)] = market(NEW)
        await feed.poll()
        assert reader_choice(feed) == name(NEW)
        feed.client.direct[name(NEW)] = market(NEW, "inactive")
        await feed.poll()
        assert reader_choice(feed) is None
        feed.clock.at = NEW + timedelta(seconds=901)
        feed.client.lists["open"] = [market(NEW, "active")]
        await feed.poll()
        assert reader_choice(feed) is None
        feed.collector.rollover.candidates = {LATER: name(LATER)}
        feed.client.direct[name(LATER)] = market(LATER, "active")
        await feed.collector.rollover.step()
        assert reader_choice(feed) == name(LATER)
    asyncio.run(go())


# --- Quotes without a price to beat, an unknown old round, and a restart ---

@posix
def test_quotes_are_recorded_before_the_price_to_beat_is_known(feed):
    from kalshi_btc_lab.quiet_worker import Round, current_market, open_reader

    async def go():
        await feed.switch(floor_strike=None)
        with closing(open_reader(feed.store.db_path.parents[1])) as db:
            reader = Round(current_market(db, feed.clock.now()), [], started_at=NEW - timedelta(seconds=10))
        for second in range(1, 31):
            feed.clock.at = at = NEW + timedelta(seconds=second)
            message = {"type": "orderbook_snapshot", "sid": 1, "seq": second, "msg": {
                "market_ticker": name(NEW), "ts_ms": round(at.timestamp() * 1000),
                "yes_dollars_fp": [["0.5000", "50"]], "no_dollars_fp": [["0.4000", "50"]]}}
            reader.consume(dict(received_at_utc=utc_iso(at), session_id="test", l2_clear_gen=0, ticker_active=True,
                                batch_eval_boundary=True, eval_fee_confirmed=True, eval_fee_multiplier="1",
                                ws_message=message), at)
        assert (reader.samples, reader.gaps, reader.longest_pause) == (30, 0, 1.0) and reader.complete
        adapter = SimpleNamespace(is_connected=True, books={name(NEW): reader.book}, brti_ring=BrtiRingBuffer(),
                                  latest_brti=None)
        view = round_snapshot(feed.collector, adapter, feed.clock.now())
        assert view["market"]["target"] is None and (view["asks"]["yes"], view["asks"]["no"]) == (60, 50)
        # The target arrives later and changes nothing about the book.
        feed.client.lists["open"], book = [market(NEW, "active", floor_strike="101000")], reader.book.immutable_copy()
        await feed.poll()
        later = round_snapshot(feed.collector, adapter, feed.clock.now())
        assert later["market"]["target"] == 101000 and later["asks"] == view["asks"] and reader.book == book
    asyncio.run(go())


def test_an_old_round_this_store_never_saw_is_harmless(feed):
    async def go():
        feed.clock.at = NEW + timedelta(seconds=1)
        assert feed.store.get_market(name(OLD)) is None
        result = await feed.poll()  # The list still shows the round that just closed.
        assert result["active_ticker"] is None and not result["book_usable"]
        assert feed.tickers("markets") == [name(OLD)] and feed.tickers("observed_markets") == []
    asyncio.run(go())


def test_a_restart_right_after_a_switch_still_seals_the_old_tape(feed, monkeypatch):
    async def go():
        old, new = (feed.raw / f"market={name(at)}" / "orderbook_rest.jsonl" for at in (OLD, NEW))
        first = feed.collector
        first.running = True
        await feed.switch()
        assert first._retired and old.exists()
        recorded, running = old.read_bytes(), new.read_bytes()
        monkeypatch.setattr(public_poller, "run_recorded_l2_replay", lambda **kwargs: None)
        raw = RawEventWriter(first.config.raw_dir, "second")
        second = PublicRestCollector(
            config=first.config, store=feed.store, raw_writer=raw, client=feed.client, session_id="second",
            parquet_analytics=SimpleNamespace(export_all=lambda store: None))
        assert not second._retired
        feed.clock.at = NEW + timedelta(seconds=119)
        await second._run_maintenance_async()
        assert old.exists()
        feed.clock.at = NEW + timedelta(seconds=121)
        await second._run_maintenance_async()
        assert not old.exists() and gzip.decompress(old.with_suffix(".jsonl.gz").read_bytes()) == recorded
        assert new.read_bytes() == running and not new.with_suffix(".jsonl.gz").exists()
        assert "background_maintenance_error" not in [e["event_type"] for e in feed.events]
        raw.close()
    asyncio.run(go())


# --- Transport limits ---

BASE = "https://external-api.kalshi.com/trade-api/v2/markets?limit=100&"


def test_only_narrow_read_only_lists_are_allowed():
    end = int(LATER.timestamp())
    allowed = [f"series_ticker=KXBTC15M&min_close_ts={end - 1}&max_close_ts={end + 1}", "series_ticker=KXBTC15M&status=unopened"]
    assert all(allowed_kalshi_url(BASE + query) for query in allowed)
    for query in (
        "series_ticker=KXETH15M&status=unopened", "status=unopened", "series_ticker=KXBTC15M&status=initialized",
        "series_ticker=KXBTC15M&status=unopened&status=open",
        f"series_ticker=KXETH15M&min_close_ts={end - 1}&max_close_ts={end + 1}",
        f"series_ticker=KXBTC15M&min_close_ts={end - 1}", f"series_ticker=KXBTC15M&max_close_ts={end + 1}",
        f"series_ticker=KXBTC15M&min_close_ts={end - 900}&max_close_ts={end + 1}",
        f"series_ticker=KXBTC15M&min_close_ts={end + 1}&max_close_ts={end - 1}",
        f"series_ticker=KXBTC15M&min_close_ts={end}&min_close_ts=0&max_close_ts={end + 1}",
        "series_ticker=KXBTC15M&min_close_ts=&max_close_ts=", "series_ticker=KXBTC15M&min_close_ts=x&max_close_ts=y",
    ):
        assert not allowed_kalshi_url(BASE + query)


def test_requests_match_the_documented_filters_and_skip_retries():
    seen, end = [], int(LATER.timestamp())

    def answer(request):
        seen.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(503)

    async def go():
        client = KalshiPublicClient(transport=httpx.MockTransport(answer))
        replies = [await client.get_markets(status="unopened", max_retries=0), await client.get_markets_closing(LATER)]
        await client.aclose()
        assert not any(reply["ok"] for reply in replies)
    asyncio.run(go())
    assert seen == [
        ("GET", "/trade-api/v2/markets", {"series_ticker": "KXBTC15M", "status": "unopened", "limit": "100"}),
        ("GET", "/trade-api/v2/markets",
         {"series_ticker": "KXBTC15M", "min_close_ts": str(end - 1), "max_close_ts": str(end + 1), "limit": "100"}),
    ]
