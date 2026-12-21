"""The live side of Five-Minute Favorites, driven second by second with a fake clock."""
from contextlib import closing
from decimal import Decimal as D
import json

import pytest

from kalshi_btc_lab import quiet_worker
from kalshi_btc_lab.favorites import worker
from kalshi_btc_lab.favorites.forward import Forward, near_cutoff
from kalshi_btc_lab.favorites.history import History
from kalshi_btc_lab.favorites.ledger import Ledger
from kalshi_btc_lab.favorites.recipes import RECIPES
from kalshi_btc_lab.favorites.report import Publisher, coverage
from kalshi_btc_lab.time_utils import utc_iso
from test_favorites import NOW, World, at, finish, frame, index, market, rows

LIVE = dict(status="active", result=None, settlement_ts=None, floor_strike_text="100000")


class Live:
    """A collector that keeps recording and a worker that can stop and start."""

    def __init__(self, folder, monkeypatch):
        self.folder, self.now = folder, at(0, -60)
        self.world = World(folder / "input")
        self.ledger = self.forward = None
        monkeypatch.setattr(quiet_worker, "utc_now", lambda: self.now)

    def start(self, boundary=at(0, 0)):
        self.stop()
        self.ledger = Ledger(self.folder / "forward.db", "forward", boundary, self.now)
        self.forward = Forward(self.world.root, self.ledger, clock=lambda: self.now, gap_file=self.folder / "gap.json")

    def stop(self):
        if self.ledger:
            self.forward.close()
            self.ledger.close()

    def open(self, i=0, **changes):
        """The collector knows the market, but the outcome is still open."""
        row = market(i, **(LIVE | changes))
        self.world.save(row)
        self.world.write(i, row["ticker"], "orderbook_rest", [dict(received_at_utc=utc_iso(at(i, 60)), market_floor_strike="100000")])
        self.world.ticks(i, [index(i, 599, "100200"), index(i, 600, "1", .05)])
        return row

    def record(self, row, i, seconds):
        self.world.write(i, row["ticker"], "orderbook_ws", [frame(row, i, s) for s in seconds])

    def run(self, row, i, first, last):
        for second in range(first, last):
            self.record(row, i, [second])
            self.now = at(i, second + .05)
            self.forward.step()

    def wait(self, i, *seconds):
        """Time passes and the feed says nothing."""
        for second in seconds:
            self.now = at(i, second)
            self.forward.step()


@pytest.fixture
def live(tmp_path, monkeypatch):
    live = Live(tmp_path, monkeypatch)
    live.start()
    yield live
    live.stop()


def test_forward_buys_once_and_holds_to_the_official_result(live):
    row = live.open()
    live.run(row, 0, 590, 602)
    # The order is final only when everything known at the cutoff and at arrival is on disk.
    assert not live.ledger.has(row["ticker"]) and live.forward.state == "Watching the current game"
    live.run(row, 0, 602, 603)
    entry, = rows(live.ledger, "gap200_pct100")
    assert (entry["state"], entry["quantity"], entry["cost"]) == ("open", "123", "99.7776")
    assert live.ledger.cash["gap200_pct100"] == D("0.2224") and len(live.ledger.entries()) == 10
    # A restart in the same game keeps the position and cannot buy again.
    live.start()
    live.run(row, 0, 603, 640)
    assert len(live.ledger.entries()) == 10 and live.ledger.cash["gap200_pct100"] == D("0.2224")
    # A provisional result pays nothing.
    live.world.save(row | dict(status="determined", result="yes"))
    live.now = at(0, 960)
    live.forward.step()
    assert live.ledger.open_tickers() == [row["ticker"]]
    live.world.save(market(0))
    live.now = at(0, 980)
    live.forward.step()
    assert live.ledger.cash["gap200_pct100"] == D("123.2224") and not live.ledger.open_tickers()
    assert rows(live.ledger, "gap200_pct100")[0]["settled"] == utc_iso(at(0, 905))


def test_a_quiet_book_is_bought_only_after_the_feed_proves_it_was_running(live):
    row = live.open()
    live.run(row, 0, 590, 598)
    live.wait(0, 599, 601, 602, 603)
    assert not live.ledger.has(row["ticker"])
    live.record(row, 0, [604])
    live.wait(0, 604.05)
    entry, = rows(live.ledger, "gap200_pct100")
    assert (entry["state"], entry["quantity"], entry["cost"]) == ("open", "123", "99.7776")


def test_a_feed_that_stays_silent_past_the_deadline_is_a_miss(live):
    row = live.open()
    live.run(row, 0, 590, 601)
    live.wait(0, 601, 603, 604.9)
    assert not live.ledger.has(row["ticker"])
    live.wait(0, 605.1)
    assert {(e["state"], e["reason"]) for e in live.ledger.entries()} == {("missed", "book_unconfirmed")}
    assert set(live.ledger.cash.values()) == {D(100)}


def test_a_settlement_time_before_the_close_pays_only_once_the_result_is_seen_after_it(live):
    row = live.open()
    live.run(row, 0, 590, 603)
    live.world.save(market(0, settlement_ts=utc_iso(at(0, 610))))
    live.wait(0, 700, 899)
    assert live.ledger.open_tickers() == [row["ticker"]] and live.ledger.cash["gap200_pct100"] == D("0.2224")
    live.wait(0, 960)
    assert live.ledger.cash["gap200_pct100"] == D("123.2224")
    assert rows(live.ledger, "gap200_pct100")[0]["settled"] == utc_iso(at(0, 960))


def test_a_cutoff_missed_while_offline_is_counted_and_never_traded(live):
    row = live.open()
    live.run(row, 0, 590, 598)
    live.stop()
    live.record(row, 0, range(598, 620))
    live.now = at(0, 600.5)
    live.start()
    live.forward.step()
    assert live.forward.watch is None
    live.now = at(0, 620)
    live.forward.step()
    entries = live.ledger.entries()
    assert len(entries) == 10 and {(e["state"], e["reason"]) for e in entries} == {("missed", "offline")}
    assert set(live.ledger.cash.values()) == {D(100)}


def test_a_stalled_worker_misses_the_deadline(live):
    row = live.open()
    live.run(row, 0, 590, 598)
    live.record(row, 0, range(598, 607))
    live.now = at(0, 606)
    live.forward.step()
    assert {e["reason"] for e in live.ledger.entries()} == {"late"}
    assert set(live.ledger.cash.values()) == {D(100)} and live.forward.watch is None


def test_a_strike_published_after_the_cutoff_is_not_used(live):
    row = live.open(floor_strike_text=None)
    live.run(row, 0, 590, 601)
    live.world.save(row | dict(floor_strike_text="100000"))
    live.run(row, 0, 601, 604)
    assert not live.ledger.entries() and coverage(live.ledger)["excluded_reasons"] == {"strike": 1}


def test_no_book_recording_is_a_miss(live):
    row = live.open()
    for second in (590, 599, 602, 606):
        live.now = at(0, second)
        live.forward.step()
    assert {e["reason"] for e in live.ledger.entries()} == {"book_missing"} and live.ledger.has(row["ticker"])


def test_a_long_absence_without_index_prices_is_excluded(live):
    live.open()
    live.world.sql("DELETE FROM brti_observations")
    live.now = at(30, 0)
    live.forward.step()
    assert coverage(live.ledger)["excluded_reasons"] == {"offline": 1}


def test_a_game_in_progress_at_deployment_belongs_to_history(live, tmp_path):
    live.stop()
    (tmp_path / "forward.db").unlink()
    live.start(boundary=at(1, 0))
    row = live.open()
    live.run(row, 0, 590, 640)
    assert not coverage(live.ledger)["games"]
    second = live.open(1)
    live.run(second, 1, 590, 604)
    assert [e["ticker"] for e in rows(live.ledger, "gap200_pct5")] == [second["ticker"]]
    # History replays only the earlier game, in its own wallets.
    folder = tmp_path / "input/raw" / f"date={at(0, 0).date()}" / f"market={row['ticker']}"
    plain = (folder / "orderbook_ws.jsonl").read_text()
    (folder / "orderbook_ws.jsonl").unlink()
    live.world.write(0, row["ticker"], "orderbook_ws", [json.loads(line) for line in plain.splitlines()], sealed=True)
    live.world.save(market(0))
    live.world.save(market(1))
    cash = dict(live.ledger.cash)
    with closing(Ledger(tmp_path / "history.db", "history", live.ledger.boundary, NOW)) as past:
        finish(History(live.world.root, past))
        assert [e["ticker"] for e in rows(past, "gap200_pct5")] == [row["ticker"]]
        assert past.cash["gap200_pct100"] == D("123.2224")
    assert live.ledger.cash == cash and {r.key for r in RECIPES} == set(cash)


def test_replay_and_live_agree_on_the_same_recording(live, tmp_path):
    row = live.open()
    live.run(row, 0, 590, 605)
    copy = World(tmp_path / "copy")
    copy.game(frames=[frame(row, 0, s) for s in range(590, 605)])
    with closing(Ledger(tmp_path / "history.db", "history", at(1, 0), NOW)) as past:
        finish(History(copy.root, past))
        same = ("recipe", "side", "budget", "limit_price", "requested", "quantity", "cost", "fees", "fills")
        assert [[e[k] for k in same] for e in live.ledger.entries()] == [[e[k] for k in same] for e in past.entries()]


def test_history_gives_way_to_the_live_cutoff(live, tmp_path, monkeypatch):
    (tmp_path / "report").mkdir()
    pace = worker.Pace(tmp_path, Publisher(live.ledger, tmp_path / "report"))
    monkeypatch.setattr(worker.os, "getloadavg", lambda: (0, 0, 0))
    monkeypatch.setattr(worker.shutil, "disk_usage", lambda path: type("Usage", (), dict(free=2**40)))
    for second, busy in ((500, False), (560, True), (600, True), (611, True), (620, False)):
        monkeypatch.setattr(worker, "utc_now", lambda: at(0, second))
        assert bool(pace.obstacle()) is busy
    monkeypatch.setattr(worker.os, "getloadavg", lambda: (4, 0, 0))
    assert pace.obstacle() == "Yielding to other work"
    (tmp_path / "PAUSE").touch()
    assert pace.obstacle() == "Paused by operator"
    assert near_cutoff(at(0, 600)) and not near_cutoff(at(0, 594)) and not near_cutoff(at(0, 611))
