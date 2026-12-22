"""Plain words for the analysts' fixed sentences. Their saved answers and prompts stay exactly as they were."""
from __future__ import annotations

import re

from ..analysts import catalog as c

FIELDS = {
    "quality.clean": "Games with clean prices", "quality.shared": "Games where both price readers paused 5 seconds or more",
    "quality.delayed": "Games with a slow price", "quality.missing": "Missing records", "quality.partial": "Games only partly recorded",
    "quality.gap": "Games with lost prices", "quality.pause": "Pauses of 5 seconds or more", "quality.first_reader": "Problems the first reader saw",
    "quality.second_reader": "Problems the second reader saw", "day.processed": "Games checked", "day.usable": "Games that could be used",
    "day.net": "The new idea, after fees", "study.progress": "Games checked in this step", "study.backlog": "Games waiting to be checked",
    "study.usable": "Games that could be used", "study.late": "Pauses that came from a late start", "history.clean": "Games both sides could play",
    "history.delta": "New idea minus simple recipe", "forward.rounds": "New games checked", "forward.clean": "New games both sides could play",
    "forward.net": "The new idea, after fees", "forward.benchmark_net": "The simple recipe, after fees", "forward.delta": "New idea minus simple recipe",
    "forward.buys": "Times the new idea bought", "forward.benchmark_buys": "Times the simple recipe bought", "forward.fees": "Fees the new idea paid",
    "forward.drawdown": "The new idea's worst drop", "forward.stress_net": "The new idea with harder orders, after fees",
    "forward.stress_observed": "Games played with harder orders",
}
WINDOWS = {"latest_96_markets": "last 96 games", "trailing_24h": "last day", "current_stage": "this step", "study_to_date": "this study",
           "forward_to_date": "new games", "historical_48": "saved games"}
ARMS = {"both_readers": "both price readers", "quiet_reader": "first reader", "trials_reader": "second reader", "research_worker": "research",
        "challenger": "the new idea", "benchmark": "the simple recipe", "stress": "harder orders"}
CLAIMS = {
    "shared_feed_pause": ("Both price readers paused together", "The price feed, the network or the server could have paused."),
    "late_first_frame": ("Some games started slowly", "The first price came late. Moving to a new game may be slow."),
    "reader_gap": ("Some prices were lost", "A price reader missed part of the feed. That does not prove prices were really lost."),
    "missing_records": ("Some games have no full record", "The game list or a price reader may have been down."),
    "partial_rounds": ("Some games were only partly recorded", "A price reader joined late or lost prices. A restart could do that."),
    "one_reader": ("One reader sees more trouble", "The two price readers do not agree, so one of them may have its own problem."),
    "slow_samples": ("Some prices came late", "The server or the network may have been busy. A late price alone does not rule a game out."),
    "worker_behind": ("Research is behind", "Finished games are waiting to be checked, so some numbers are a little old."),
    "replay_exclusions": ("Some games could not be used", "Late starts, lost prices or a missing result could be why."),
    "no_new_evidence": ("Nothing new yet", "So far it has only looked at old games."),
    "too_early": ("The test is not finished", "Being ahead or behind now does not settle it."),
    "low_coverage": ("Too many games are missing", "At least 90 of every 100 games must count. The missing ones could be different."),
    "few_buys": ("Not many buys", "Each side needs at least 50."),
    "no_lead": ("The new idea is not ahead", "It is even with the simple recipe or behind it."),
    "stress_missing": ("The harder-orders check is not complete", "Without it, the new idea cannot win."),
    "stress_not_positive": ("It loses money with harder orders", "With slower orders and half as much for sale, it has not made money."),
    "large_drop": ("The ride was rough", "Its worst drop is bigger than what it made."),
    "recording_quality": ("Fewer than 90 of every 100 games were clean", "Research only covers the clean ones."),
    "related_days": ("Days can be alike", "Similar days in a row can make a result look stronger than it is."),
}
CHECKS = {
    "check_feed_log": "See if the price feed reconnected during those games.", "check_host_load": "See how busy the server was then.",
    "check_market_handover": "See when the first price came in each game.", "compare_readers": "See which price reader recorded those games.",
    "check_market_calendar": "Look for missing or repeated games.", "check_restarts": "See if anything restarted around then.",
    "check_backlog": "Wait until research catches up, then look again.", "check_exclusions": "Read why those games were left out.",
    "keep_collecting": "Let the study run to its planned end.", "read_result": "Read the result before the next study starts.",
}
VERDICTS = {"none_yet": ("No answer yet", "The study has nothing new to show."), "collecting": ("No answer yet", "It is still playing new games."),
            "insufficient": ("Not enough to go on", "The test ended without a clear answer."), "no_advantage": ("The new idea did not do better", "The test ended and it did not pass."),
            "paper_signal": ("The new idea did better", "It needs another test before it means more.")}
IDEAS = {
    "avoid_exit_fees": "Waiting for the result skips the second fee.", "lower_entry": "Paying less leaves more room for profit.",
    "mixed_entries": "Different prices could fit different games.", "limit_losses": "Selling sooner could make losses smaller.",
    "reuse_cash": "Selling sooner frees money for the next game.", "later_entry": "Waiting longer shows more of the game first.",
    "higher_net": "more money after fees than the simple recipe", "smaller_drop": "a smaller worst drop than the simple recipe",
    "stronger_stress": "a profit even with harder orders",
}
WRONG = {"higher_net": "it makes no more than the simple recipe by the end", "smaller_drop": "its worst drop is no smaller by the end",
         "stronger_stress": "it loses money with harder orders"}
EXTRAS = {"time_of_day": "It wants to trade only at some hours, which the app cannot test.", "volatility_filter": "It wants a different calm check, which the app cannot test.",
          "adaptive_size": "It wants to change its size after wins or losses, which the app cannot test.", "other_market": "It wants to bet on something else. This app only plays 15-minute Bitcoin games."}
DECISIONS = {"approve": "Saved for a later version", "park": "Later", "reject": "No"}
REASONS = {"distinct_and_testable": "It is new, and the app can test it", "needs_evidence": "It needs more proof first", "needs_protocol": "It needs a new kind of test",
           "already_covered": "Another recipe does this", "weak_mechanism": "The idea is not convincing", "too_similar": "Its slots are too much alike",
           "unsupported": "The app cannot test it"}

EXACT = {}
for code, field in c.FIELDS.items():
    # Two facts can share a label and differ by where they look, and both then share the plain one too.
    EXACT[field.label] = FIELDS[code]
for old, new in ((c.WINDOWS, WINDOWS), (c.ARMS, ARMS), (c.CHECKS, CHECKS), (c.MECHANISMS, IDEAS), (c.EXPECTATIONS, IDEAS), (c.FALSIFIERS, WRONG), (c.DECISIONS, DECISIONS)):
    EXACT.update({text: new[code] for code, text in old.items()})
EXACT.update({text: EXTRAS[code] for code, text in c.EXTRAS.items() if text})
EXACT.update({text: REASONS[code] for reasons in c.REVIEW_REASONS.values() for code, text in reasons.items()})
for code, claim in {**c.CAUSES, **c.LIMITS}.items():
    EXACT[claim.title], EXACT[claim.text] = CLAIMS[code]
for code, (title, text) in VERDICTS.items():
    EXACT[c.VERDICT_LABELS[code]], EXACT[c.VERDICTS[code]] = title, text
# What became of one request, and why, in the analyst worker's own words.
EXACT.update({
    "Queued": "Waiting its turn", "One retry scheduled": "Trying once more", "Valid": "It answered", "Rejected by checks": "The answer did not match the numbers",
    "Failed": "It did not work", "Late": "It was too late", "Setup needed": "It needs setup", "Switched off or paused before publication": "It was turned off first",
    "Weekly ideas were turned off": "Weekly ideas were turned off", "The fact sheet was too old before this request could be sent": "The numbers were too old by then",
    "The switches or settings could not be read in time": "Its settings could not be read", "The provider credential became unavailable": "Its key was missing",
})
SWAPS = ((r"\bmarkets\b", "games"), (r"\bmarket\b", "game"), (r"\brounds\b", "games"), (r"\bround\b", "game"), (r"\bchallenger\b", "new idea"),
         (r"\bsettlement benchmark\b", "simple recipe"), (r"\bbenchmark\b", "simple recipe"), (r"\bnet\b", "money"), (r"\btemplate\b", "fixed rules"), (r"\bNo earlier figure to compare\b", "New"))


def plain(text):
    if not text:
        return ""
    if text in EXACT:
        return EXACT[text]
    parts = text.split(" · ")
    if len(parts) == 3 and parts[0] in EXACT and parts[2] in EXACT:
        return f"{EXACT[parts[0]]}: {parts[1]} ({EXACT[parts[2]]})"
    for old, new in SWAPS:
        text = re.sub(old, new, text)
    return text.replace(" · ", ", ")
