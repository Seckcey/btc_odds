"""Drive the real receive pump with synthetic clocks, without network access."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from kalshi_btc_lab.collectors import ws_adapter as ws
from kalshi_btc_lab.time_utils import utc_iso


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
