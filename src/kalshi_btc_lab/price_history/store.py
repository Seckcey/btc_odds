"""Two databases and one small file per game. The results have a database of their own, so nobody sees them by accident."""
from __future__ import annotations

import csv
import gzip
import io
import os
import sqlite3
import tempfile

from .layout import CHANGES, GAMES, LENGTH, RESULTS, RETURNS, SAMPLES, SIDES, SIZES, create


def _insert(db, table, columns, rows):
    names = [name for name, *_ in columns]
    db.executemany(f"INSERT OR REPLACE INTO {table}({','.join(names)}) VALUES({','.join('?' * len(names))})", ([row[n] for n in names] for row in rows))


def _open(path, tables):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    with db:
        for name, (columns, key) in tables.items():
            db.execute(create(name, columns, key))
        db.execute("CREATE TABLE IF NOT EXISTS columns(table_name TEXT, name TEXT, unit TEXT, meaning TEXT, PRIMARY KEY(table_name, name))")
        db.executemany("INSERT OR REPLACE INTO columns VALUES(?,?,?,?)",
                       [(table, name, unit, meaning) for table, (columns, _) in tables.items() for name, _, unit, meaning in columns])
    return db


def returned(sample, up_won):
    """What each order size made in the end, bought from the offers of this sample. Unknown stays unknown."""
    row = dict(ticker=sample["ticker"], elapsed=sample["elapsed"])
    for side in SIDES:
        for size in SIZES:
            fill, fee = sample[f"{side}_fill_{size}"], sample[f"{side}_fee_{size}"]
            paid = size if (side == "up") == up_won else 0
            row[f"{side}_{size}"] = None if fill is None or fee is None else round(paid - size * fill / 100 - fee, 6)
    return row


class Store:
    def __init__(self, home):
        self.home = home
        self.samples = _open(home / "samples.sqlite3", dict(games=(GAMES, "open"), samples=(SAMPLES, "ticker, elapsed")))
        self.results = _open(home / "results.sqlite3", dict(results=(RESULTS, "ticker"), returns=(RETURNS, "ticker, elapsed")))
        self.games = {row["open"]: row["ticker"] for row in self.samples.execute("SELECT open,ticker FROM games")}
        known = {row["ticker"] for row in self.results.execute("SELECT ticker FROM results")}
        self.unsettled = {ticker: opened for opened, ticker in self.games.items() if ticker and ticker not in known}

    def close(self):
        self.samples.close()
        self.results.close()

    def save(self, game):
        """The database comes last. If the computer stops before that, the game is simply done again."""
        opened, ticker = game.record["open"], game.record["ticker"]
        if game.samples:
            self._changes(opened, ticker, game.changes)
        with self.samples:
            _insert(self.samples, "samples", SAMPLES, game.samples)
            _insert(self.samples, "games", GAMES, [game.record])
        self.games[opened] = ticker
        if ticker:
            self.unsettled[ticker] = opened

    def _changes(self, opened, ticker, rows):
        folder = self.home / "changes" / f"date={opened[:10]}"
        folder.mkdir(parents=True, exist_ok=True)
        text = io.StringIO()
        writer = csv.writer(text, lineterminator="\n")
        writer.writerow(CHANGES)
        writer.writerows([at, state, *("" if price is None else f"{price:.10g}" for price in prices)] for at, state, *prices in rows)
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".", delete=False) as file:
            file.write(gzip.compress(text.getvalue().encode(), 6, mtime=0))
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, folder / f"{ticker}.csv.gz")

    def settle(self, results):
        returns = [returned(sample, row["result"] == "up") for row in results for sample in
                   self.samples.execute("SELECT * FROM samples WHERE ticker=? AND elapsed<? ORDER BY elapsed", (row["ticker"], LENGTH))]
        with self.results:
            _insert(self.results, "results", RESULTS, results)
            _insert(self.results, "returns", RETURNS, returns)
        for row in results:
            del self.unsettled[row["ticker"]]
