"""Everything that price history saves, in one place. These lists make the tables and explain them to whoever opens the file."""
from __future__ import annotations

VERSION = 1  # Raise this when a number changes its meaning. Every game keeps the version that made it.
LENGTH, EVERY = 900, 30  # A game and the time between two samples, in seconds.
TIMES = range(0, LENGTH + 1, EVERY)
TOO_OLD = 5  # Seconds. The same limit that decides whether a game counts anywhere else in Paper.
SIZES = (1, 10, 50, 100)  # Contracts in one order.
REACH = (1, 5, 10)  # Cents above the best price.
WINDOWS = (30, 60)
SIDES = ("up", "down")
CHANGES = ("at", "quotes", "up_buy", "up_sell", "down_buy", "down_sell", "last_trade")

TIME, NUMBER, COUNT = "TEXT", "REAL", "INTEGER"

GAMES = [
    ("open", TIME, "UTC", "When the game opened. Every quarter hour since the first recording has one row, also a failed one"),
    ("close", TIME, "UTC", "When it closed"),
    ("ticker", TIME, "", "Kalshi's name for the game. Empty if no single market is on record"),
    ("state", TIME, "", "clean: prices without a break or a pause of 5 seconds. gaps: with one. no_recording: no order book was saved. "
                        "damaged: a file cannot be read. no_market: no single 15-minute market is on record"),
    ("version", COUNT, "", "Which version of the calculation made this row"),
    ("made_at", TIME, "UTC", "When this row was made"),
    ("strike_type", TIME, "", "How Kalshi compares the final average with the price to beat"),
    ("target", NUMBER, "dollars", "The last price to beat that was known in the game"),
    ("target_known_at", TIME, "UTC", "When the recorder first had a price to beat. It asks every 2 seconds, so Kalshi can have shown it a little earlier"),
    ("target_known_after", NUMBER, "seconds", "The same, counted from the opening"),
    ("first_quote_after", NUMBER, "seconds", "From the opening to the first usable quote"),
    ("longest_pause", NUMBER, "seconds", "Longest time without a new usable quote, including the start and the end"),
    ("breaks", COUNT, "", "How often the order book broke off, such as after a lost message"),
    ("reconnects", COUNT, "", "How often a new connection or subscription started a new order book"),
    ("late_updates", COUNT, "", "Order book updates that took longer than 1.5 seconds to arrive, or whose time was ahead of the recorder's clock. They are not used as a quote"),
    ("updates", COUNT, "", "All order book messages of the game"),
    ("quote_changes", COUNT, "", "How often a price to buy or sell changed"),
    ("index_updates", COUNT, "", "Bitcoin prices received during the game"),
    ("longest_index_pause", NUMBER, "seconds", "Longest time without a new Bitcoin price, including the start and the end"),
    ("trades", COUNT, "", "Trades recorded, without block trades"),
    ("contracts", NUMBER, "contracts", "Contracts in these trades"),
    ("readers", TIME, "JSON", "What the two practice readers wrote down about their own coverage"),
    ("readers_clean", COUNT, "0 or 1", "1 if both readers' coverage passes Paper's own screen. Empty if it is unknown"),
    ("readers_reasons", TIME, "JSON", "Why it does not pass"),
]

SAMPLES = [
    ("ticker", TIME, "", "Kalshi's name for the game"),
    ("elapsed", COUNT, "seconds", "Time since the opening. Everything in the row was known to the recorder by then"),
    ("left", COUNT, "seconds", "Time until the close"),
    ("at", TIME, "UTC", "The moment of the sample"),
    ("target", NUMBER, "dollars", "The price to beat"),
    ("target_received_at", TIME, "UTC", "When the recorder first had this price to beat"),
    ("price", NUMBER, "dollars", "Bitcoin's price in the index that settles the game (BRTI)"),
    ("price_at", TIME, "UTC", "The index's own time of that price"),
    ("price_received_at", TIME, "UTC", "When the recorder received it"),
    ("price_age", NUMBER, "seconds", "Age of the price by the index's own time"),
    ("gap", NUMBER, "dollars", "Price minus price to beat"),
    ("gap_abs", NUMBER, "dollars", "The same without its sign"),
    ("gap_percent", NUMBER, "percent", "Gap as a share of the price to beat"),
    ("average_60s", NUMBER, "dollars", "The index's average over its last minute, as sent with the price"),
    ("average_60s_count", COUNT, "", "How many prices are in that average"),
    ("settle_average", NUMBER, "dollars", "The average that decides the game, so far. Only in the last minute"),
    ("settle_count", COUNT, "", "How many prices are in it. The full average has 60"),
    ("settle_gap", NUMBER, "dollars", "That average minus the price to beat"),
    ("high", NUMBER, "dollars", "Highest price since the opening"),
    ("low", NUMBER, "dollars", "Lowest price since the opening"),
    *[(f"price_change_{w}s", NUMBER, "dollars", f"Price now minus the price {w} seconds before it. Empty if there was none within 5 seconds") for w in WINDOWS],
    ("volatility_60s", NUMBER, "dollars", "Standard deviation of the one-second price changes in the last minute. Empty if more than 10 of the 60 are missing"),
    ("seconds_up", NUMBER, "seconds", "Time since the opening that Bitcoin spent on Up's side of the price to beat"),
    ("seconds_down", NUMBER, "seconds", "The same for Down's side. Time without a fresh price is in neither"),
    ("crossings", COUNT, "", "How often the price changed sides since the opening"),
    ("quotes", TIME, "", "ok: both sides have offers. one_sided: only one can be bought. empty: a working order book without offers. "
                         "missing: no quote that is less than 5 seconds old"),
    ("quote_at", TIME, "UTC", "The exchange's own time of the quote"),
    ("quote_received_at", TIME, "UTC", "When the recorder received it"),
    ("quote_age", NUMBER, "seconds", "Time since the recorder received it"),
    ("up_buy", NUMBER, "cents", "What one Up contract costs"),
    ("up_sell", NUMBER, "cents", "What selling one Up contract brings"),
    ("down_buy", NUMBER, "cents", "What one Down contract costs"),
    ("down_sell", NUMBER, "cents", "What selling one Down contract brings"),
    *[(f"{side}_{act}_size", NUMBER, "contracts", f"Contracts at that price for {'buying' if act == 'buy' else 'selling'} {side.title()}")
      for side in SIDES for act in ("buy", "sell")],
    ("spread", NUMBER, "cents", "Price to buy minus price to sell. It is the same for Up and Down"),
    *[(f"{side}_odds_quote", NUMBER, "percent", f"Odds of {side.title()} from the quotes: the middle between its prices to buy and to sell") for side in SIDES],
    *[(f"{side}_odds_trade", NUMBER, "percent", f"Odds of {side.title()} from the last trade: the price that was paid") for side in SIDES],
    ("last_trade", NUMBER, "cents", "Price of Up in the last trade, however long ago"),
    ("last_trade_at", TIME, "UTC", "The exchange's own time of that trade"),
    *[(f"{side}_depth_{cents}c", NUMBER, "contracts", f"{side.title()} contracts for sale within {cents} cent{'s' * (cents > 1)} of the best price. "
       "As many can be sold on the other side") for side in SIDES for cents in REACH],
    *[column for side in SIDES for size in SIZES for column in (
        (f"{side}_fill_{size}", NUMBER, "cents", f"Average price for buying {size} {side.title()} at once from the offers shown. Empty if they are not enough"),
        (f"{side}_slippage_{size}", NUMBER, "cents", "That average minus the best price"),
        (f"{side}_fee_{size}", NUMBER, "dollars", "Kalshi's fee for the whole order. Empty while the recorder had not confirmed the fee"))],
    *[column for w in WINDOWS for column in (
        (f"trades_{w}s", COUNT, "", f"Trades in the last {w} seconds, without block trades"),
        (f"contracts_{w}s", NUMBER, "contracts", "Contracts in them"),
        (f"up_contracts_{w}s", NUMBER, "contracts", "Contracts where the one who took the offer went for Up"),
        (f"down_contracts_{w}s", NUMBER, "contracts", "Contracts where the one who took the offer went for Down"),
        (f"quote_changes_{w}s", COUNT, "", "How often a price to buy or sell changed"))],
    ("pause_so_far", NUMBER, "seconds", "Longest time without a new usable quote since the opening, including the one going on now"),
    ("breaks_so_far", COUNT, "", "Breaks in the order book since the opening"),
    ("reconnects_so_far", COUNT, "", "New order books after a new connection or subscription"),
    ("late_so_far", COUNT, "", "Order book updates that arrived too late"),
]

RESULTS = [
    ("ticker", TIME, "", "Kalshi's name for the game"),
    ("result", TIME, "", "up or down"),
    ("settlement_value", NUMBER, "dollars", "The final average that Kalshi used"),
    ("settled_at", TIME, "UTC", "When Kalshi settled the game"),
    ("seen_at", TIME, "UTC", "When this program first saw the result"),
    ("volume", NUMBER, "contracts", "All contracts by Kalshi's own count. Compare it with contracts in games"),
]

RETURNS = [
    ("ticker", TIME, "", "Kalshi's name for the game"),
    ("elapsed", COUNT, "seconds", "The sample in which the order would have been placed. There is none at the close"),
    *[(f"{side}_{size}", NUMBER, "dollars", f"Won or lost after fees with {size} {side.title()}, bought at once from the offers shown and held to the end")
      for side in SIDES for size in SIZES],
]


def create(table, columns, key):
    return f"CREATE TABLE IF NOT EXISTS {table}({', '.join(f'{name} {kind}' for name, kind, _, _ in columns)}, PRIMARY KEY({key}))"
