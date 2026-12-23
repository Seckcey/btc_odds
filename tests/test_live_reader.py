"""Live's price reader must keep its prices through SQLite's false alarm about a read-only database. Every price is invented.

This plays one game to the reader's own loop. As in a busy game, the full order book comes once and then only changes to it. A
second process holds the recorder's database and stops halfway through a save on request, so SQLite itself raises the error.
Only the reader's code runs here. It has no key, no account and no way to order. A missing Live fails the run, as in
test_live_match.
"""
from datetime import timedelta
import json
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from apex_live import reader
from apex_live.desk import fresh
from kalshi_btc_lab import quiet_worker
from site_recorder import Recorder
from test_start_reader import FALSE_ALARMS, GAME, RECORDER, GameOver


class Live:
    """Plays one game to Live's reader. One second passes each time it sleeps."""

    def __init__(self, root, market, recorder):
        self.recorder, self.feed = recorder, market / "quote.json"
        self.tape = root / f"raw/date={GAME.opened.date()}/market={GAME.ticker}/orderbook_ws.jsonl"
        self.tape.parent.mkdir(parents=True)
        self.leave("whole")  # Answers as soon as the recorder has the database open.

    def leave(self, state):
        self.recorder.stdin.write(state + "\n")
        self.recorder.stdin.flush()
        assert self.recorder.stdout.readline() == "done\n"
        self.state = state

    def now(self):
        return GAME.opened + timedelta(seconds=self.second)

    def message(self):
        """The full order book, or one more contract wanted at a cent."""
        frame = GAME.frame(self.second, self.second)
        if self.second in self.books:
            offers = dict(yes_dollars_fp=[[".919", "500"]], no_dollars_fp=[[".08", "500"]])
        else:
            frame["ws_message"]["type"] = "orderbook_delta"
            offers = dict(side="yes", price_dollars=".01", delta_fp="1")
        frame["ws_message"]["msg"] = dict(market_ticker=GAME.ticker, **offers)
        return json.dumps(frame) + "\n"

    def go_on(self):
        """The recorder finishes its save while the reader waits."""
        if self.state in ("header", "marks") and self.second >= self.until:
            self.leave("whole")

    def pause(self, _):
        self.asked_again += 1
        assert self.asked_again < 200, "The reader never stops asking"
        self.go_on()

    def sleep(self, _):
        self.quotes.append(json.loads(self.feed.read_bytes()))
        self.go_on()
        self.second += 1
        if self.second == 900:
            raise GameOver
        with self.tape.open("a") as tape:
            tape.write(self.message())
        if self.second == self.at:
            self.leave(self.stops)

    def play(self, stops=None, *, at=300, until=300, books=(1,)):
        """What the desk finds in the price file, second by second. At one second the recorder stops halfway through a save."""
        self.stops, self.at, self.until, self.books = stops, at if stops else None, until, books
        self.second, self.asked_again, self.quotes = 0, 0, []
        self.tape.unlink(missing_ok=True)
        with pytest.raises(GameOver):
            reader.run()
        return self.quotes


def priced(quotes):
    """The seconds with a price that Live's desk would trade on."""
    return [s for s, quote in enumerate(quotes) if fresh(quote, GAME.opened + timedelta(seconds=s))]


@pytest.fixture
def live(tmp_path, monkeypatch):
    root, market = tmp_path / "input", tmp_path / "market"
    market.mkdir()
    Recorder(root).market(GAME)
    connect = sqlite3.connect
    # Live's reader gets the recorder's folder read-only. This makes SQLite treat its -shm file as if that were so here.
    monkeypatch.setattr(sqlite3, "connect", lambda to, *a, **k: connect(f"{to}&readonly_shm=1" if str(to).endswith("?mode=ro") else to, *a, **k))
    with subprocess.Popen([sys.executable, "-c", RECORDER, str(root / "state/kalshi_lab.sqlite3")],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as recorder:
        live = Live(root, market, recorder)
        monkeypatch.setattr(reader, "INPUT", root)
        monkeypatch.setattr(reader, "OUT", market)
        monkeypatch.setattr(reader, "utc_now", live.now)
        monkeypatch.setattr(reader, "scores", lambda _: {})  # Practice results have no part in this.
        monkeypatch.setattr(reader.LiveRound.learn, "__defaults__", (live.now,))
        monkeypatch.setattr(reader, "time", SimpleNamespace(monotonic=lambda: 1000 + live.second, sleep=live.sleep))
        monkeypatch.setattr(quiet_worker, "utc_now", live.now)
        monkeypatch.setattr(time, "sleep", live.pause)  # Only a reader that asks again still sleeps here.
        yield live


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_false_alarm_changes_no_price_in_live(live, caplog, state, name):
    calm = live.play()
    assert priced(calm) == list(range(1, 900)) and live.asked_again == 0
    assert calm[300]["entry"] == dict(side="yes", limit="0.92")  # A recipe could buy at that very moment.
    quotes = live.play(state)
    assert priced(quotes) == list(range(1, 900)) and live.asked_again == 1
    assert quotes == calm
    assert caplog.text.count(f"({name}). Asking again.") == 1


@pytest.mark.parametrize("state,name", FALSE_ALARMS)
def test_a_lasting_error_withdraws_the_price_as_before(live, state, name):
    """The recorder needs 20 seconds. The price is back with its next full order book, but not what most recipes need to buy."""
    quotes = live.play(state, until=320, books=(1, 340))
    assert quotes[300] == {"gap": True}
    assert priced(quotes) == [*range(1, 300), *range(340, 900)]
    assert quotes[299]["entry"] and not any(q["entry"] or q["features"] for q in quotes[340:])


def test_another_error_withdraws_the_price_at_once_as_before(live):
    quotes = live.play("no table", books=(1, 340))
    assert quotes[300] == {"gap": True} and live.asked_again == 0
    assert priced(quotes) == list(range(1, 300))
