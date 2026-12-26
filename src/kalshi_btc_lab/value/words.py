"""What the value recipes do and why, in plain words. The website and the live app share them. Nothing is decided here."""
from __future__ import annotations

from .recipes import KEYS

IDEA = ("When a minute ends, the app works out how likely the leading side is to win and compares that with its price. "
        "From minute 1 to 9, a leader that costs 80¢ to 98.5¢ is cheap when it is worth at least half a cent more than "
        "its price and the fee, or when both of the app's own estimates are at least 3¢ above the price. No recipe buys "
        "while the buying and the selling price are more than 2¢ apart.")
OPINION = "The app mixes two opinions for this. The market's price counts for 70% and the app's own estimate for 30%."
WAITS = "It buys one side per game and waits for the result."

DOES = {
    "second_opinion": "From minute 1 to 9, it buys a leader that costs 80¢ to 98.5¢ and is worth at least 1¢ more than its price and the fee.",
    "big_discount": "From minute 1 to 8, it buys a leader that costs 80¢ to 98.5¢ when both of the app's estimates are at least 7¢ above the price.",
    "paused_price": "It buys a cheap leader whose price stopped rising in the last minute, if Bitcoin built most of its lead in this game.",
    "cheap_and_paused": "It buys a leader that was already cheap two or more minutes ago, is still cheap, and stopped rising in the last minute.",
    "still_cheap": "It buys a leader that was already cheap two or more minutes ago and is still cheap, if Bitcoin built most of its lead in this game.",
    "cautious_opinion": "It trusts the app less, so the market's price counts for 85%. From minute 1 to 9, it buys a leader that costs 80¢ to 98.5¢ and is still worth more than its price and the fee.",
    "four_reasons": "It buys a cheap leader when at least four of the six reasons agree.",
    "five_reasons": "It buys a cheap leader when at least five of the six reasons agree.",
    "build_up": "It buys a little of a cheap leader when two of the six reasons agree, and more when more of them agree.",
    "in_thirds": "It buys a cheap leader if Bitcoin built most of its lead in this game, and buys again if it stays cheap.",
    "near_sure": "From minute 3 to 9, it buys a leader that costs 90.1¢ to 98.5¢ and is worth its price and the fee now and two minutes ago, if Bitcoin built most of its lead in this game.",
    "calm_leader": "From minute 3 to 9, it buys a leader that costs 90.1¢ to 98.5¢, is worth its price and the fee, and did not jump in the last two minutes.",
    "yardstick": "It buys every cheap leader and checks nothing else. The other recipes have to beat it.",
    "eight_checks": "From minute 3 to 13, it buys a leader that costs 80¢ to 98.5¢ when at least six of the eight checks pass.",
    "weekend_shift": "It plays on weekends only, New York time. It buys a cheap leader that was worth its price two minutes ago or stopped rising in the last minute.",
    "off_guard": "It buys a cheap leader when the market may be off guard, if Bitcoin built most of its lead in this game. The leader was worth its price two minutes ago or stopped rising in the last minute.",
    "seventies": "From minute 1 to 9, it buys a leader that costs 70¢ to 79.99¢ if it is a clear bargain and at least three of the six reasons agree.",
}

# A short name and what it means.
REASONS = {
    "held": ("Good for two minutes", "It was already worth its price and the fee two minutes ago."),
    "paused": ("Stopped rising", "Its price is no higher than a minute ago."),
    "own_lead": ("New lead", "Bitcoin built most of its lead in this game."),
    "off_guard": ("Market off guard", "It is a weekend or a busy time, a strong leader just lost, or Bitcoin turned quiet after a jump."),
    "big_discount": ("Big discount", "Both of the app's estimates are at least 5¢ above its price."),
    "calm": ("No jump", "Its price did not jump in the last two to four minutes."),
}
CHECKS = {
    "calm": ("No jump", "Its price did not jump in the last two minutes."),
    "chance": ("Good chance", "The app's own estimate is at least as high as the price."),
    "quiet_time": ("Quiet time", "Bitcoin usually moves little at this time of the day."),
    "beats_last_hour": ("Beats the last hour", "The lead is as large as any move of the last hour that took as long as the time left."),
    "far_enough": ("Far enough", "The lead is large for the speed Bitcoin had in the last 5, 15 and 60 minutes."),
    "never_weak": ("Never weak", "It has been bid at 60¢ or more since minute 1."),
    "picking_up": ("Picking up", "Bitcoin moves faster than in the last hour."),
    "overpriced": ("Too much expected", "In the last games, Bitcoin moved no more than the prices expected."),
}

# These recipes count checks instead of reasons.
CHECKED = ("calm_leader", "eight_checks")

SKIPS = {
    # The minute cannot be judged.
    "strike": "The price to beat was not known in time",
    "strike_type": "This game has unusual rules",
    "brti": "No fresh Bitcoin price",
    "index_history": "Not enough Bitcoin prices from the last hours",
    "no_prices": "One side had no buyers",
    "book_missing": "Up and Down prices were not recorded",
    "book_gap": "A break in the Up and Down prices",
    "book_invalid": "The Up and Down prices did not fit together",
    "book_stale": "Up and Down prices arrived too late",
    "book_unconfirmed": "Nothing shows that Up and Down prices were still coming in",
    "fee_unconfirmed": "The fee was not confirmed",
    "late": "The app was too late",
    # The recipe wanted to buy but could not.
    "fee_changed": "The fee changed before the order arrived",
    "budget_too_small": "Too little money for one contract",
    "no_fill": "Sold out before the order arrived",
}


def percent(share):
    return f"{(100 * share).normalize():f}%"


def spends(key):
    """How much of its money a recipe puts into a game, taken from the rules themselves."""
    r = KEYS[key]
    if r.steps:
        return (f"It holds {percent(next(s for s in r.steps if s))} to {percent(max(r.steps))} of its money per game, "
                f"in up to {r.buys} buys.")
    if r.buys > 1:
        return (f"It spends {percent(r.share)} of its money each time, up to {r.buys} times per game and at least "
                f"{r.apart} minutes apart.")
    return f"It spends {percent(r.share)} of its money per game."


def rule(key):
    return f"{DOES[key]} {spends(key)} {WAITS}"
