"""Serve a synthetic browser fixture on isolated loopback. No exchange, disk key or worker."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

from waitress import serve
from apex_live.desk import Desk
from apex_live.tests.test_desk import Fake, NOW, TICKER, quote
from apex_live.web import create_app
from apex_live.recipes import RECIPES
from apex_live.orders import intent


def add_picks(desk, started):
    """Fixed, fake receipts only. This module is excluded from the release image."""
    for i, key in enumerate(("settle", "build_up", "no_stop", "hold"), 1):
        desk.control("start", slot=i, recipe=key, quantity=(7, 3, 5, 1)[i-1], budget="25")
    end = datetime.fromtimestamp((started + 900000) / 1000, UTC)
    # Slot 2 buys twice, two minutes apart.
    for i, qty, price, fee, minute in [
        (1, 7, ".915", ".0382", 0), (2, 2, ".87", ".0159", 3), (2, 1, ".90", ".0063", 5), (3, 5, ".92", "0", 0)
    ]:
        at = end - timedelta(seconds=898 - 60 * minute if minute else 585 - i * 23)
        desk.clock = lambda: at + timedelta(seconds=2)
        req = intent(TICKER, "yes" if "--up" in sys.argv else "no", D(qty), D(price), "buy", end.isoformat(), at)
        more = {}
        if minute:
            req.update(minute=minute, share=".0075")
            earlier = desk.slots[i]["round"]
            more = dict(round=dict(ticker=TICKER, recipe="build_up", minute=minute, buys=earlier["buys"] if earlier else []))
        desk.save(dict(desk.slots[i], last_market=TICKER, pending=req, **more), None)
        if i < 3:
            desk.apply_fill(desk.slots[i], dict(qty=str(qty), gross=str(qty * D(price)), fees=fee))
        else:
            desk.statuses[i] = "Waiting for confirmation."
    desk.clock = lambda: NOW


def preview(home):
    feed = home / "quote.json"
    feed.write_text(json.dumps(quote()))
    desk = Desk(home, feed, Fake(), lambda: NOW)
    app = create_app(desk)
    scores = {
        key: dict(net="9.71", start="100", trades=12, wins=9, days=2, as_of="2026-12-18T10:00:00Z")
        for key in RECIPES
    }
    (home / "scores.json").write_text(json.dumps(scores))
    started = int(time.time() * 1000) - 420000
    if "--picks" in sys.argv:
        add_picks(desk, started)

    @app.before_request
    def fixture():
        now = int(time.time() * 1000)
        data = dict(
            now=now,
            market=dict(open=started, close=started + 900000, target=97000, ticker=TICKER, strike_type="greater_or_equal"),
            asks=dict(at=now, yes=92, no=8.1),
            price=dict(at=now, value=97150, average=97105),
            points=[[started + i * 1000, 96940 + i / 2 + (i % 29 - 14) * 0.7] for i in range(421)],
        )
        (home / "round.json").write_text(json.dumps(data))

    from hashlib import sha256

    (home / "pairing").write_text(f"{int(time.time())} {sha256(b'fixture').hexdigest()}")
    serve(app, host="127.0.0.1", port=14516)


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        preview(Path(root))
