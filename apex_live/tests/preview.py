"""Serve a synthetic browser fixture on isolated loopback. No exchange, disk key or worker."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from waitress import serve
from apex_live.desk import Desk
from apex_live.tests.test_desk import Fake, NOW, TICKER, quote
from apex_live.web import create_app
from apex_live.recipes import ALL


def preview(home):
    feed = home / "quote.json"
    feed.write_text(json.dumps(quote()))
    desk = Desk(home, feed, Fake(), lambda: NOW)
    app = create_app(desk)
    scores = {
        key: dict(net="9.71", start="100", trades=12, wins=9, days=2, as_of="2026-12-18T10:00:00Z")
        for key in ALL
    }
    (home / "scores.json").write_text(json.dumps(scores))
    started = int(time.time() * 1000) - 420000

    @app.before_request
    def fixture():
        now = int(time.time() * 1000)
        data = dict(
            now=now,
            market=dict(open=started, close=started + 900000, target=97000, ticker=TICKER),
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
