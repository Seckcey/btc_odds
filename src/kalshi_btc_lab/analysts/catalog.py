"""The complete vocabulary shared by the analysts, the validator and the page.

A model can only pick codes from here. Every sentence the owner reads is written
in this file, and every number comes from the frozen fact sheet.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    provider: str
    before: tuple[Model, ...] = ()  # Retired models that held this analyst's switch and budget.


# Exact public IDs. There is no alias, default or substitute.
MODELS = {m.id: m for m in (
    Model("gpt-6.3-astra", "Astra 6.3", "openai"),
    Model("gpt-6.2-sol", "Sol 6.2", "openai"),
    Model("claude-opus-5-6", "Opus 5.6", "anthropic", (Model("claude-opus-5-5", "Opus 5.5", "anthropic"),)),
    Model("gemini-4-neon", "Gemini Neon", "google"),
    Model("gemini-4-carbon", "Gemini Carbon", "google"),
    Model("claude-fable-5-2", "Fable 5.2", "anthropic"),
)}
# Kept only to read saved records. Nothing here can be turned on, configured anew, called or scored.
RETIRED = {old.id: old for m in MODELS.values() for old in m.before}
# Only for a page opened before an upgrade, whose Off must still reach the analyst that took over. Never for On.
SUCCESSOR = {old.id: m.id for m in MODELS.values() for old in m.before}
NAMES = {m.id: m.name for m in (*MODELS.values(), *RETIRED.values())}


def seat(model):
    """Every ID whose saved switch and spending belong to this current analyst. Answers and scores never carry over."""
    return model, *(old.id for old in MODELS[model].before)


WINDOWS = {
    "latest_96_markets": "latest 96 closed markets",
    "trailing_24h": "closes processed in the trailing day",
    "current_stage": "current study stage",
    "study_to_date": "this study so far",
    "forward_to_date": "new evidence so far",
    "historical_48": "historical check",
}
ARMS = {
    "both_readers": "both readers",
    "quiet_reader": "first reader",
    "trials_reader": "second reader",
    "research_worker": "research worker",
    "challenger": "$100 challenger",
    "benchmark": "settlement benchmark",
    "stress": "stress copy",
}
COMPARATORS = {
    "none": "no comparison",
    "markets_checked": "markets checked",
    "rounds_processed": "rounds processed",
    "rounds_planned": "rounds planned",
    "shared_pauses_inspected": "shared pauses inspected",
    "paired_rounds": "paired rounds",
    "idle_cash": "idle cash",
    "benchmark": "settlement benchmark",
}


@dataclass(frozen=True)
class Field:
    label: str
    window: str
    arm: str
    comparator: str = "none"
    unit: str = "count"


FIELDS = {
    "quality.clean": Field("Markets passing both reader checks", "latest_96_markets", "both_readers", "markets_checked"),
    "quality.shared": Field("Markets where both readers paused for at least five seconds", "latest_96_markets", "both_readers", "markets_checked"),
    "quality.delayed": Field("Markets with a delayed sample", "latest_96_markets", "both_readers", "markets_checked"),
    "quality.missing": Field("Missing market or reader records", "latest_96_markets", "both_readers"),
    "quality.partial": Field("Partly recorded reader rounds", "latest_96_markets", "both_readers"),
    "quality.gap": Field("Reader rounds flagged with a gap", "latest_96_markets", "both_readers"),
    "quality.pause": Field("Reader rounds with a pause of at least five seconds", "latest_96_markets", "both_readers"),
    "quality.first_reader": Field("Problems flagged by the first reader", "latest_96_markets", "quiet_reader"),
    "quality.second_reader": Field("Problems flagged by the second reader", "latest_96_markets", "trials_reader"),
    "day.processed": Field("Rounds processed", "trailing_24h", "research_worker"),
    "day.usable": Field("Usable rounds", "trailing_24h", "research_worker", "rounds_processed"),
    "day.net": Field("Challenger net after fees", "trailing_24h", "challenger", "idle_cash", "usd"),
    "study.progress": Field("Rounds processed in this stage", "current_stage", "research_worker", "rounds_planned"),
    "study.backlog": Field("Rounds waiting for review", "current_stage", "research_worker"),
    "study.usable": Field("Usable rounds", "study_to_date", "research_worker", "rounds_processed"),
    "study.late": Field("Shared pauses with a late first frame", "study_to_date", "both_readers", "shared_pauses_inspected"),
    "history.clean": Field("Paired rounds", "historical_48", "challenger", "rounds_processed"),
    "history.delta": Field("Net difference from the benchmark", "historical_48", "challenger", "benchmark", "usd"),
    "forward.rounds": Field("New rounds processed", "forward_to_date", "research_worker", "rounds_planned"),
    "forward.clean": Field("Paired new rounds", "forward_to_date", "challenger", "rounds_processed"),
    "forward.net": Field("Challenger net after fees", "forward_to_date", "challenger", "idle_cash", "usd"),
    "forward.benchmark_net": Field("Benchmark net after fees", "forward_to_date", "benchmark", "idle_cash", "usd"),
    "forward.delta": Field("Net difference from the benchmark", "forward_to_date", "challenger", "benchmark", "usd"),
    "forward.buys": Field("Challenger purchases", "forward_to_date", "challenger"),
    "forward.benchmark_buys": Field("Benchmark purchases", "forward_to_date", "benchmark"),
    "forward.fees": Field("Challenger fees", "forward_to_date", "challenger", "none", "usd"),
    "forward.drawdown": Field("Challenger worst drop", "forward_to_date", "challenger", "none", "usd"),
    "forward.stress_net": Field("Stress copy net after fees", "forward_to_date", "stress", "idle_cash", "usd"),
    "forward.stress_observed": Field("Stress copy rounds observed", "forward_to_date", "stress", "paired_rounds"),
}

PHASES = {
    "discovery": "Screening recorded rounds",
    "freeze": "Choosing the challenger",
    "holdout": "Historical check",
    "forward": "Collecting new evidence",
    "complete": "Finishing the study",
}

# Exact strings published by the statistics engine. An unknown string stops the freeze.
ENGINE_VERDICTS = {
    "Provisional · collecting new rounds": "collecting",
    "Insufficient evidence": "insufficient",
    "Rejected · no demonstrated advantage": "no_advantage",
    "Paper signal only · repeat independently": "paper_signal",
}
# The engine's own words, shown unchanged above every explanation.
VERDICT_LABELS = {"none_yet": "No verdict yet", **{code: label for label, code in ENGINE_VERDICTS.items()}}
VERDICTS = {
    "none_yet": "The study has not produced new evidence.",
    "collecting": "New rounds are still being collected.",
    "insufficient": "The planned test ended without enough support for a conclusion.",
    "no_advantage": "The planned test ended and the challenger did not pass.",
    "paper_signal": "It needs an independent repeat before it means more.",
}

CHECKS = {
    "check_feed_log": "Compare the affected rounds with reconnects in the price feed history.",
    "check_host_load": "Check processor load and disk activity around the affected rounds.",
    "check_market_handover": "Check when the first price arrived after each new round opened.",
    "compare_readers": "Open the affected rounds in both readers and see which one recorded them.",
    "check_market_calendar": "Look for missing or duplicate markets in the recorded calendar.",
    "check_restarts": "Compare the affected rounds with recent service restarts.",
    "check_backlog": "Wait for the backlog to clear, then compare the same closes again.",
    "check_exclusions": "Read the exclusion reasons listed under the daily briefing.",
    "keep_collecting": "Let the study run to its planned end.",
    "read_result": "Read the finished verdict and its limits before the next study.",
}


@dataclass(frozen=True)
class Claim:
    """One allowed explanation. Each fact it may cite has a test that must hold today.

    `together` names facts that only make sense as a pair, such as a comparison.
    Tests receive the output of `facts.numbers`, where "of:<fact>" is a denominator.
    """
    title: str
    text: str
    evidence: dict[str, Callable[[dict], bool]]
    checks: tuple[str, ...] = ()
    together: tuple[str, ...] = ()

    def support(self, values):
        """The facts that support this claim today. Empty means it may not be made."""
        found = tuple(k for k, holds in self.evidence.items() if k in values and holds(values))
        return found if set(self.together) <= set(found) else ()


def _positive(key):
    return {key: lambda v: v[key] > 0}


def _short(key):
    """Some of the planned or processed rounds are missing from this count."""
    return {key: lambda v: v[key] < v["of:" + key]}


def _below_90(key):
    return {key: lambda v: 10 * v[key] < 9 * v["of:" + key]}


def _not_ahead(key):
    return {key: lambda v: v[key] <= 0}


def _few(key):
    return {key: lambda v: v[key] < 50}


def _readers_differ(v):
    return v["quality.first_reader"] != v["quality.second_reader"]


CAUSES = {
    "shared_feed_pause": Claim(
        "A pause shared by both readers",
        "Both readers paused in the same rounds. A shared source such as the feed, the network or the host could explain that.",
        _positive("quality.shared"), ("check_feed_log", "check_host_load")),
    "late_first_frame": Claim(
        "A slow start to some rounds",
        "Some shared pauses came with a late first frame. The move to a new market could be slow.",
        _positive("study.late"), ("check_market_handover", "check_feed_log")),
    "reader_gap": Claim(
        "Interrupted price records",
        "A reader could not follow part of the recorded price stream. A break in the feed, a rejected message or a damaged "
        "record could explain that. The flag alone does not show that updates were lost.",
        _positive("quality.gap"), ("check_feed_log", "compare_readers")),
    "missing_records": Claim(
        "Rounds without a complete record",
        "Some market or reader records are absent. The calendar or one reader could have been unavailable.",
        _positive("quality.missing"), ("check_market_calendar", "compare_readers")),
    "partial_rounds": Claim(
        "Rounds recorded only in part",
        "A reader joined some rounds late or lost usable prices for at least five seconds. A restart or a feed interruption could explain that.",
        _positive("quality.partial"), ("check_restarts", "compare_readers")),
    "one_reader": Claim(
        "One reader sees more trouble",
        "The two readers flagged different totals. A problem local to one reader could explain the difference.",
        {"quality.first_reader": _readers_differ, "quality.second_reader": _readers_differ},
        ("compare_readers", "check_restarts"), together=("quality.first_reader", "quality.second_reader")),
    "slow_samples": Claim(
        "Samples arriving late",
        "Some samples arrived behind schedule. Load on the host or the network could explain that. A delay alone does not remove a round.",
        _positive("quality.delayed"), ("check_host_load", "check_feed_log")),
    "worker_behind": Claim(
        "The research worker is behind",
        "Closed rounds are waiting for review. The trailing-day figures can describe older closes than the latest-96 check.",
        _positive("study.backlog"), ("check_backlog",)),
    "replay_exclusions": Claim(
        "Rounds excluded during review",
        "Some processed rounds did not give a usable replay. Late frames, gaps or missing settlements could explain that.",
        {**_short("day.usable"), **_short("study.usable")}, ("check_exclusions", "check_feed_log")),
}

LIMITS = {
    "no_new_evidence": Claim(
        "No new evidence yet", "Selection results describe past rounds only.",
        {"study.progress": lambda v: "forward.rounds" not in v}),
    "too_early": Claim(
        "The test is not finished", "An interim lead or loss cannot settle the question.", _short("forward.rounds")),
    "low_coverage": Claim(
        "Too many unpaired rounds", "The test needs at least 90% paired coverage. The missing rounds could differ from the rest.",
        _below_90("forward.clean")),
    "few_buys": Claim(
        "Few purchases", "Each side needs at least 50 confirmed purchases.",
        {**_few("forward.buys"), **_few("forward.benchmark_buys")}),
    "no_lead": Claim(
        "No lead over the benchmark", "The challenger is level with or behind the settlement benchmark.",
        _not_ahead("forward.delta")),
    "stress_missing": Claim(
        "Stress results are incomplete", "A missing stress result rules out a positive verdict.", _short("forward.stress_observed")),
    "stress_not_positive": Claim(
        "The stress copy is not ahead", "The copy with slower orders and half the depth has not earned a profit.",
        _not_ahead("forward.stress_net")),
    "large_drop": Claim(
        "The worst drop exceeds the gain", "The path to this result was rough compared with what it earned.",
        {"forward.drawdown": lambda v: v["forward.drawdown"] > max(0, v["forward.net"])}),
    "recording_quality": Claim(
        "Recording quality is below 90%", "Research describes only the rounds that recorded cleanly.", _below_90("quality.clean")),
    "related_days": Claim(
        "Days can move together", "Related market days can make the evidence look stronger than it is.", _positive("forward.rounds")),
}

DIRECTIONS = {"up": "rose", "down": "fell", "same": "did not change", "new": "is new to this comparison"}
CONFIDENCE = {"low": "Weak clue", "medium": "Worth checking first"}

# Research drafts. The recipe parts come from the discovery search space.
MECHANISMS = {
    "avoid_exit_fees": "Holding until settlement avoids paying a second fee.",
    "lower_entry": "A lower purchase price leaves more room above costs.",
    "mixed_entries": "Different entry bands could act on different rounds.",
    "limit_losses": "An earlier exit could reduce the size of a loss.",
    "reuse_cash": "Shorter holding could free slot cash sooner.",
    "later_entry": "A later entry sees more of the round before buying.",
}
# What a recipe must contain before a mechanism can describe it. `ideas.FITS` enforces these.
MECHANISM_NEEDS = {
    "avoid_exit_fees": "a slot that holds to settlement",
    "lower_entry": "a slot that can buy below the benchmark's price band",
    "mixed_entries": "two slots with different price bands",
    "limit_losses": "a slot with a loss exit",
    "reuse_cash": "a slot with a profit goal or a time limit",
    "later_entry": "a slot that starts later than the benchmark",
}
EXPECTATIONS = {
    "higher_net": "Higher net after fees than the benchmark on matched rounds.",
    "smaller_drop": "A smaller worst drop than the benchmark on matched rounds.",
    "stronger_stress": "A positive net after fees in the stress copy.",
}
FALSIFIERS = {
    "higher_net": "Matched net after fees is no higher than the benchmark at the planned end.",
    "smaller_drop": "The worst drop is no smaller than the benchmark at the planned end.",
    "stronger_stress": "The stress copy does not finish above zero.",
}
EXTRAS = {
    "none": None,
    "time_of_day": "Asks for a time-of-day filter. The replay does not support it.",
    "volatility_filter": "Asks for a different volatility filter. The replay does not support it.",
    "adaptive_size": "Asks for a size that changes with results. The replay does not support it.",
    "other_market": "Asks for another market. This lab covers one market only.",
}

DECISIONS = {"approve": "Approved for a catalogue release", "park": "Set aside for later", "reject": "Rejected"}
REVIEW_REASONS = {
    "approve": {"distinct_and_testable": "Distinct and testable as written"},
    "park": {"needs_evidence": "Needs more evidence first", "needs_protocol": "Needs a new test protocol"},
    "reject": {"already_covered": "Already covered by another recipe", "weak_mechanism": "The mechanism is not convincing",
               "too_similar": "The slots are too similar", "unsupported": "The replay cannot test it"},
}
