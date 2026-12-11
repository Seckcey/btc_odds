"""Transparent Phase C statistical baselines and BRTI settlement context adapter."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
from math import sqrt
from statistics import NormalDist
from typing import Any, Sequence

from .economics import DEFAULT_TARGET_ROI, is_realized_target_hit
from .time_utils import parse_utc


def wilson_lower_bound(wins: int, total: int, confidence: float = 0.95) -> float | None:
    """Two-sided Wilson lower confidence bound for empirical hit rate."""
    if total <= 0:
        return None
    z = NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)
    p = wins / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    radius = (z * sqrt((p * (1.0 - p)) / total + (z * z) / (4.0 * total * total))) / denom
    return max(0.0, center - radius)


def _time_bin(seconds_to_close: float) -> str:
    if seconds_to_close >= 600:
        return "early_600p"
    if seconds_to_close >= 300:
        return "mid_300_599"
    return "late_lt300"


def _price_bin(ask_str: str | None) -> str:
    if ask_str is None:
        return "unknown"
    p = float(ask_str)
    if p < 0.25:
        return "low_lt025"
    if p < 0.45:
        return "midlow_025_045"
    if p < 0.60:
        return "center_045_060"
    if p < 0.80:
        return "midhigh_060_080"
    if p < 0.905:
        return "high_080p"
    if p <= 0.9585:
        return "subpenny_0905_0958"
    return "subpenny_gt0958"


def _spread_bin(spread_str: str | None) -> str:
    if spread_str is None:
        return "unknown"
    s = float(spread_str)
    return "tight_le01" if s <= 0.0101 else "wide_gt01"


def _flow_sign(flow_str: str | None) -> str:
    if flow_str is None:
        return "flat"
    val = float(flow_str)
    if val > 10.0:
        return "buy_flow"
    if val < -10.0:
        return "sell_flow"
    return "flat"


@dataclass(frozen=True)
class MatchedPathEstimate:
    """Calibrated conditional target/loss/timeout estimate from earlier comparable states."""

    bucket_key: tuple[str, str, str, str]
    n_analogues: int
    n_unique_markets: int
    target_hits: int
    loss_exits: int
    timeout_exits: int
    p_target: float | None
    p_target_wilson_lower: float | None
    p_loss: float | None
    p_timeout: float | None
    avg_win_return: float | None
    avg_loss_return: float | None
    avg_timeout_return: float | None
    conservative_expected_net_return: float | None
    empirical_expected_net_return: float | None = None


class MatchedPathTableModel:
    """Empirical conditional lookup table grouped strictly by chronological prior markets."""

    def __init__(self, prior_records: Sequence[dict[str, Any]] = ()) -> None:
        self._buckets: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
        self._all_records: list[dict[str, Any]] = []
        self._unique_tickers: set[str] = set()
        for rec in prior_records:
            self.add_record(rec)

    @property
    def unique_market_count(self) -> int:
        return len(self._unique_tickers)

    @staticmethod
    def make_bucket_key(features: dict[str, Any], side: str) -> tuple[str, str, str, str]:
        ask_str = features.get(f"{side}_ask")
        p_bin = _price_bin(ask_str)
        sec_to_close = float(features.get("seconds_to_close") or 0.0)
        spread_str = features.get(f"spread_{side}")
        if p_bin.startswith("subpenny_"):
            t_bin = "late_lt420" if sec_to_close <= 420.0 else "early_gt420"
            s_val = float(spread_str) if spread_str is not None else 1.0
            s_bin = "tight_le005" if s_val <= 0.0051 else "wide_gt005"
            v_val = float(features.get("quote_mid_vol_60s") or 0.0)
            v_bin = "calm_le012" if v_val <= 0.012 else "whippy_gt012"
            return (t_bin, p_bin, s_bin, v_bin)
        return (
            _time_bin(sec_to_close),
            p_bin,
            _spread_bin(spread_str),
            _flow_sign(features.get("signed_taker_yes_flow_30s")),
        )

    def add_record(self, rec: dict[str, Any]) -> None:
        key = tuple(rec["bucket_key"])
        self._buckets[key].append(rec)  # type: ignore[index]
        self._all_records.append(rec)
        if rec.get("ticker"):
            self._unique_tickers.add(str(rec["ticker"]))

    def predict(
        self,
        *,
        features: dict[str, Any],
        side: str,
        target_open_time_utc: str | None = None,
        confidence: float = 0.95,
        default_unseen_loss_return: float | None = None,
        target_roi: Decimal | float | None = DEFAULT_TARGET_ROI,
    ) -> MatchedPathEstimate:
        key = self.make_bucket_key(features, side)
        raw = self._buckets.get(key, [])
        if not raw and not key[1].startswith("subpenny_"):
            raw = self._all_records

        if target_open_time_utc is not None:
            target_open_dt = parse_utc(target_open_time_utc)
            if target_open_dt is None:
                causal = []
            else:
                dec_dt = parse_utc(features.get("decision_utc"))
                causal = []
                for r in raw:
                    c_dt = parse_utc(r.get("close_time_utc"))
                    if c_dt is None or c_dt > target_open_dt:
                        continue
                    s_dt = parse_utc(r.get("settlement_ts_utc"))
                    if s_dt is not None and dec_dt is not None and s_dt > dec_dt:
                        continue
                    causal.append(r)
        else:
            causal = list(raw)

        # Preserve one deterministic, total-ordered, input-order-independent observation weight per unique market
        causal.sort(
            key=lambda item: (
                parse_utc(item.get("close_time_utc")) or parse_utc("1970-01-01T00:00:00Z"),
                str(item.get("ticker") or ""),
                str(item.get("closed_at_utc") or ""),
                str(item.get("exit_reason") or ""),
                float(item.get("net_return") or 0.0),
                json.dumps(item, sort_keys=True, default=str),
            )
        )
        by_market: dict[str, dict[str, Any]] = {}
        for r in causal:
            tkr = str(r["ticker"])
            if tkr not in by_market:
                by_market[tkr] = r
        unique_rows = list(by_market.values())
        n_mkt = len(unique_rows)
        n_obs = len(causal)

        if n_mkt == 0:
            return MatchedPathEstimate(
                bucket_key=key,
                n_analogues=0,
                n_unique_markets=0,
                target_hits=0,
                loss_exits=0,
                timeout_exits=0,
                p_target=None,
                p_target_wilson_lower=None,
                p_loss=None,
                p_timeout=None,
                avg_win_return=None,
                avg_loss_return=None,
                avg_timeout_return=None,
                conservative_expected_net_return=None,
            )

        loss_reasons = ("loss_stop", "loss_budget_breached")
        wins = [
            r
            for r in unique_rows
            if is_realized_target_hit(r.get("exit_reason"), r["net_return"], target_roi)
        ]
        losses = [
            r
            for r in unique_rows
            if r["exit_reason"] in loss_reasons
            or (
                r["exit_reason"] in ("market_settlement", "fair_value_overpriced_bid_exit")
                and float(r["net_return"]) <= 0.0
            )
        ]
        timeouts = [
            r
            for r in unique_rows
            if r not in wins and r not in losses
        ]

        p_t = len(wins) / n_mkt
        p_t_lo = wilson_lower_bound(len(wins), n_mkt, confidence=confidence)
        p_l = len(losses) / n_mkt
        p_to = len(timeouts) / n_mkt

        if default_unseen_loss_return is not None:
            default_unseen_loss = float(default_unseen_loss_return)
        else:
            is_settlement_bucket = key[1] == "subpenny_gt0958"
            default_unseen_loss = -1.00 if is_settlement_bucket else (-0.20 if key[1].startswith("subpenny_") else -0.14)
        avg_w = sum(float(r["net_return"]) for r in wins) / len(wins) if wins else float(DEFAULT_TARGET_ROI)
        avg_l = sum(float(r["net_return"]) for r in losses) / len(losses) if losses else default_unseen_loss
        avg_to = sum(float(r["net_return"]) for r in timeouts) / len(timeouts) if timeouts else -0.04

        emp_ev = p_t * avg_w + p_l * avg_l + p_to * avg_to
        assert p_t_lo is not None
        non_win_mass = max(0.0, 1.0 - p_t_lo)
        if losses or timeouts:
            loss_share = len(losses) / (len(losses) + len(timeouts))
            cons_non_win = loss_share * avg_l + (1.0 - loss_share) * avg_to
        else:
            cons_non_win = default_unseen_loss
        cons_ev = p_t_lo * avg_w + non_win_mass * cons_non_win

        return MatchedPathEstimate(
            bucket_key=key,
            n_analogues=n_obs,
            n_unique_markets=n_mkt,
            target_hits=len(wins),
            loss_exits=len(losses),
            timeout_exits=len(timeouts),
            p_target=round(p_t, 6),
            p_target_wilson_lower=round(p_t_lo, 6),
            p_loss=round(p_l, 6),
            p_timeout=round(p_to, 6),
            avg_win_return=round(avg_w, 6),
            avg_loss_return=round(avg_l, 6),
            avg_timeout_return=round(avg_to, 6),
            conservative_expected_net_return=round(cons_ev, 6),
            empirical_expected_net_return=round(emp_ev, 6),
        )


class BookFlowMicroModel:
    """Diagnostic short-term order-book/flow imbalance score (zero ensemble weight until calibrated OOS)."""

    def __init__(self, weight: float = 0.0) -> None:
        self.weight = float(weight)

    def score(self, features: dict[str, Any], side: str) -> dict[str, Any]:
        imb = float(features.get("top3_imbalance_yes") or 0.0)
        if side == "no":
            imb = -imb
        flow = float(features.get("signed_taker_yes_flow_30s") or 0.0)
        if side == "no":
            flow = -flow
        return {
            "imbalance_signed": round(imb, 6),
            "flow_30s_signed": round(flow, 3),
            "out_of_sample_weight": self.weight,
            "active_in_coordinator": self.weight > 0.0,
        }


class SettlementContextModel:
    """Wraps Kalshi BRTI settlement context when authenticated BRTI stream is active."""

    @staticmethod
    def evaluate(latest_brti: dict[str, Any] | None) -> dict[str, Any]:
        if not latest_brti:
            return {
                "available": False,
                "reason": "brti_stream_not_connected",
            }
        return {
            "available": True,
            "index_id": latest_brti.get("index_id"),
            "value": latest_brti.get("value"),
            "avg_60s_value": latest_brti.get("avg_60s_value"),
            "final_15m_avg_value": latest_brti.get("final_15m_avg_value"),
        }
