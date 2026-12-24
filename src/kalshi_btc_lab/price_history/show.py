"""Prints one game as a table, so that a person can check what was known at each moment.

    python -m kalshi_btc_lab.price_history.show [TICKER] [--changes] [--result]
"""
from __future__ import annotations

import argparse
from contextlib import closing
import gzip
from pathlib import Path
import sqlite3
import sys

COLUMNS = [("sec", "elapsed", "{:d}"), ("left", "left", "{:d}"), ("target", "target", "{:,.2f}"), ("bitcoin", "price", "{:,.2f}"),
           ("gap $", "gap", "{:+,.2f}"), ("gap %", "gap_percent", "{:+.4f}"), ("up buy", "up_buy", "{:.4g}"), ("up sell", "up_sell", "{:.4g}"),
           ("down buy", "down_buy", "{:.4g}"), ("down sell", "down_sell", "{:.4g}"), ("up odds", "up_odds_quote", "{:.2f}%"),
           ("down odds", "down_odds_quote", "{:.2f}%"), ("last trade", "up_odds_trade", "{:.4g}%"), ("quotes", "quotes", "{}"),
           ("age s", "quote_age", "{:.2f}"), ("pause s", "pause_so_far", "{:.2f}")]


def ask(path, question, args=()):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        return db.execute(question, args).fetchall()


def table(rows):
    lines = [[title for title, *_ in COLUMNS]] + [["-" if row[name] is None else style.format(row[name]) for _, name, style in COLUMNS] for row in rows]
    widths = [max(map(len, column)) for column in zip(*lines)]
    return "\n".join("  ".join(cell.rjust(width) for cell, width in zip(line, widths)) for line in lines)


def main(args=None):
    parser = argparse.ArgumentParser(prog="show", description="Print the saved prices and odds of one game.")
    parser.add_argument("ticker", nargs="?", help="Kalshi's name for the game. Without it: the newest saved game")
    parser.add_argument("--changes", action="store_true", help="every price change instead of every 30 seconds")
    parser.add_argument("--result", action="store_true", help="also how the game ended")
    parser.add_argument("--home", type=Path, default=Path("/price-history"), help="the folder with the saved files")
    wanted = parser.parse_args(args)
    samples = wanted.home / "samples.sqlite3"
    if not samples.is_file():
        sys.exit("No game is saved yet.")
    found = (ask(samples, "SELECT * FROM games WHERE ticker=?", (wanted.ticker,)) if wanted.ticker else
             ask(samples, "SELECT * FROM games WHERE state IN ('clean','gaps','damaged') ORDER BY open DESC LIMIT 1"))
    if not found:
        sys.exit("This game is not saved." if wanted.ticker else "No game is saved yet.")
    game = found[0]
    print(f"{game['ticker']}  {game['open'][:16].replace('T', ' ')} to {game['close'][11:16]} UTC  {game['state']}")
    if game["state"] == "no_recording":
        sys.exit("No order book was recorded, so there are no prices.")
    known = "never known" if game["target"] is None else f"{game['target']:,.2f}, known {game['target_known_after']:.1f} s after the opening"
    print(f"Price to beat {known}. Longest pause {game['longest_pause']:.1f} s, breaks {game['breaks']}, new connections {game['reconnects']}, late {game['late_updates']}.")
    if wanted.changes:
        path = wanted.home / "changes" / f"date={game['open'][:10]}" / f"{game['ticker']}.csv.gz"
        with gzip.open(path, "rt", encoding="utf-8") as file:
            sys.stdout.writelines(file)
    else:
        print("Prices in cents per contract. Odds from the quotes, and from the last trade for Up. A dash is unknown.")
        print(table(ask(samples, "SELECT * FROM samples WHERE ticker=? ORDER BY elapsed", (game["ticker"],))))
    if wanted.result:
        ended = ask(wanted.home / "results.sqlite3", "SELECT * FROM results WHERE ticker=?", (game["ticker"],))
        if ended:
            value = ended[0]["settlement_value"]
            print(f"Winner: {ended[0]['result']}. Final average {'unknown' if value is None else format(value, ',.2f')}, settled {ended[0]['settled_at'] or 'at an unknown time'}.")
        else:
            print("No official result yet.")


if __name__ == "__main__":
    main()
