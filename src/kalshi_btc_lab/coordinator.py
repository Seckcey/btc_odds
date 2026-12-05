"""Deterministic, versioned Phase C coordinator enforcing fixed +3% exits and selective entries."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from .economics import ONE, ZERO
from .features import PointInTimeFeatureBuilder
from .models import BookFlowMicroModel, MatchedPathTableModel, SettlementContextModel
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso

COORDINATOR_VERSION = "0.3.0-phase-c-walkforward"
EXP_SINGLE_ENTRY = "exp_001_fixed_single_entry_3pct_baseline"
EXP_MULTI_ROUNDTRIP = "exp_002_multi_roundtrip_cooldown_candidate"
EXP_SUBPENNY_CALM_THETA = "exp_003_subpenny_calm_theta_late_selective"


@dataclass(frozen=True)
class CoordinatorPolicy:
    """Registered immutable policy thresholds for shadow evaluation."""

    experiment_id: str
    contracts: Decimal = Decimal("100")
    target_roi: Decimal = Decimal("0.03")
    loss_stop_net_roi: Decimal = Decimal("-0.14")
    max_entry_drag: Decimal = Decimal("0.095")
    max_hold_seconds: int = 240
    close_buffer_seconds: int = 45
    min_seconds_remaining_to_enter: int = 120
    max_seconds_remaining_to_enter: float | None = None
    min_seconds_elapsed: float = 0.0
    min_entry_ask: Decimal | None = None
    max_entry_ask: Decimal | None = None
    max_spread_dollars: Decimal | None = None
    min_top3_bid_depth: float | None = None
    max_quote_vol_60s: float | None = None
    min_usable_books_60s: int = 0
    max_dip_60s: float | None = None
    min_signed_mid_delta_30s: float | None = None
    max_prior_window_side_bid: float | None = None
    ev_confidence_level: float = 0.95
    use_empirical_ev: bool = False
    stale_after_seconds: float = 5.0
    min_historical_markets: int = 50
    min_edge_buffer: float = 0.0025
    allow_reentry: bool = False
    reentry_cooldown_seconds: int = 90
    safety_gate_blocked: bool = False
    safety_gate_reason: str | None = None

    def __post_init__(self) -> None:
        if self.loss_stop_net_roi >= ZERO:
            raise ValueError("loss_stop_net_roi must be negative")
        if self.max_entry_drag >= abs(self.loss_stop_net_roi) - Decimal("0.01"):
            raise ValueError(
                f"max_entry_drag ({self.max_entry_drag}) violates >=1% buffer before loss_stop_net_roi ({self.loss_stop_net_roi})"
            )


CALM_THETA_SELECTIVE_POLICY = CoordinatorPolicy(
    experiment_id=EXP_SUBPENNY_CALM_THETA,
    contracts=Decimal("100"),
    target_roi=Decimal("0.03"),
    loss_stop_net_roi=Decimal("-0.20"),
    max_entry_drag=Decimal("0.045"),
    max_hold_seconds=840,
    close_buffer_seconds=15,
    min_seconds_remaining_to_enter=60,
    max_seconds_remaining_to_enter=420.0,
    min_seconds_elapsed=480.0,
    min_entry_ask=Decimal("0.9050"),
    max_entry_ask=Decimal("0.9580"),
    max_spread_dollars=Decimal("0.0050"),
    min_top3_bid_depth=400.0,
    max_quote_vol_60s=0.012,
    min_usable_books_60s=12,
    max_dip_60s=0.010,
    min_signed_mid_delta_30s=0.0,
    max_prior_window_side_bid=0.960,
    ev_confidence_level=0.68,
    use_empirical_ev=True,
    min_historical_markets=20,
    min_edge_buffer=0.001,
    allow_reentry=False,
)


class StrategyCoordinator:
    """Deterministic WAIT/ENTER/HOLD/EXIT coordinator running in paper/shadow mode."""

    def __init__(
        self,
        *,
        store: OperationalStore,
        policy: CoordinatorPolicy | None = None,
        path_model: MatchedPathTableModel | None = None,
        initial_cash_usd: Decimal = Decimal("2000.0000"),
        execution_latency_ms: int = 250,
    ) -> None:
        self.store = store
        self.policy = policy or CoordinatorPolicy(experiment_id=EXP_SINGLE_ENTRY)
        self.path_model = path_model or MatchedPathTableModel()
        self.flow_model = BookFlowMicroModel(weight=0.0)
        self.instance_tag = uuid.uuid4().hex[:8]
        self.broker = PaperBroker(
            experiment_id=self.policy.experiment_id,
            initial_cash_usd=initial_cash_usd,
            execution_latency_ms=execution_latency_ms,
            order_timeout_ms=max(3000, execution_latency_ms * 3),
            depth_haircut_fraction=ONE,
            target_roi=self.policy.target_roi,
            store=store,
            persist_to_store=True,
        )
        self._cal_lock = threading.RLock()
        self._book_history: dict[str, list[tuple[str, OrderBookState]]] = {}
        self._window_peak_bids: dict[str, list[float]] = {}
        self._window_episode_counts: dict[str, int] = store.get_episode_counts_by_ticker()
        self._last_exit_state: dict[str, tuple[str, str | None]] = {}
        self._order_seq = 0
        self._last_persisted_sig: tuple[str, str, str | None] | None = None
        self._last_persisted_mono: float = 0.0
        self.latest_decision: dict[str, Any] | None = None
        self.calibration_summary: dict[str, Any] | None = None

        self._sync_experiment_registrations()

    def _sync_experiment_registrations(self) -> None:
        self.store.register_experiment(
            experiment_id=EXP_SINGLE_ENTRY,
            name="Phase C Fixed-Size Single-Entry 3% Net Baseline",
            phase="Phase C",
            status="active_shadow" if self.policy.experiment_id == EXP_SINGLE_ENTRY else "registered",
            config_dict={
                "contracts": format(self.policy.contracts, "f"),
                "target_roi": format(self.policy.target_roi, "f"),
                "loss_stop_net_roi": "-0.14",
                "max_entry_drag": "0.095",
                "max_hold_seconds": 240,
                "close_buffer_seconds": 45,
                "min_historical_markets": 50,
                "allow_reentry": False,
            },
            notes="Baseline one-entry-per-window shadow control; requires >=50 prior L2 markets before live shadow entries.",
        )
        self.store.register_experiment(
            experiment_id=EXP_MULTI_ROUNDTRIP,
            name="Phase C Multi-Roundtrip With Cooldown & Signal-Reset Guard",
            phase="Phase C",
            status="active_shadow" if self.policy.experiment_id == EXP_MULTI_ROUNDTRIP else "registered",
            config_dict={"allow_reentry": True, "reentry_cooldown_seconds": 90},
            notes="Separately registered multi-roundtrip policy requiring flat prior position, cooldown, and changed quote/signal state.",
        )
        exp3_status = "registered"
        if self.policy.experiment_id == EXP_SUBPENNY_CALM_THETA:
            exp3_status = "safety_hold" if self.policy.safety_gate_blocked else "active_shadow"
        self.store.register_experiment(
            experiment_id=EXP_SUBPENNY_CALM_THETA,
            name="Phase C Sub-Penny Quiet-Moment Late-Window Theta Selective (+3% Net)",
            phase="Phase C",
            status=exp3_status,
            config_dict={
                "entry_ask_band": ["0.9050", "0.9580"],
                "seconds_to_close_band": [60, 420],
                "max_spread_dollars": "0.0050",
                "min_top3_bid_depth": 400,
                "max_quote_vol_60s": 0.012,
                "min_usable_books_60s": 12,
                "max_dip_60s": 0.010,
                "loss_stop_net_roi": "-0.20",
                "close_buffer_seconds": 15,
                "allow_reentry": False,
            },
            notes="Selective sub-penny ($0.001 tick) low-volatility late-window policy validated via chronological walk-forward + holdout.",
        )

    def refresh_walk_forward_calibration(
        self,
        *,
        raw_dir: Path,
        cache_dir: Path | None = None,
        min_trades_for_gate: int = 25,
    ) -> dict[str, Any]:
        """Fit MatchedPathTableModel on recorded settled L2 windows and enforce OOS shadow activation gate."""
        from .walk_forward import run_walk_forward_study

        wf = run_walk_forward_study(
            store=self.store,
            raw_dir=raw_dir,
            cache_dir=cache_dir,
            min_trades_for_gate=min_trades_for_gate,
        )
        gate = wf["shadow_activation_gate"]
        new_model = MatchedPathTableModel(wf.get("analogue_records", ()))

        with self._cal_lock:
            self.path_model = new_model
            has_open_ep = any(m["state"] == "open" for m in self.broker.episode_meta.values())
            if not has_open_ep:
                if gate["passed"]:
                    self.policy = replace(
                        CALM_THETA_SELECTIVE_POLICY,
                        min_historical_markets=min(
                            CALM_THETA_SELECTIVE_POLICY.min_historical_markets,
                            max(1, int(min_trades_for_gate)),
                        ),
                    )
                else:
                    self.policy = CoordinatorPolicy(
                        experiment_id=EXP_SUBPENNY_CALM_THETA,
                        loss_stop_net_roi=Decimal("-0.20"),
                        max_entry_drag=Decimal("0.045"),
                        safety_gate_blocked=True,
                        safety_gate_reason=str(gate.get("reason") or "walk_forward_safety_gate_blocked"),
                    )
                self.broker.experiment_id = self.policy.experiment_id
                self.broker.target_roi = self.policy.target_roi
                self._sync_experiment_registrations()

            self.calibration_summary = {
                "calibrated_at_utc": wf["generated_at_utc"],
                "settled_l2_markets": wf["total_settled_l2_markets"],
                "analogue_unique_markets": new_model.unique_market_count,
                "gate_passed": bool(gate["passed"]),
                "gate_reason": gate.get("reason"),
                "active_experiment_id": self.policy.experiment_id,
                "oos_hit_rate": gate.get("oos_hit_rate"),
                "oos_net_pnl_usd": gate.get("oos_net_pnl_usd"),
                "break_even_hit_rate": gate.get("break_even_hit_rate"),
            }
            return dict(self.calibration_summary)

    def settle_market(self, ticker: str, *, outcome_yes: bool, settled_at_utc: str) -> list[str]:
        with self._cal_lock:
            return self.broker.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)

    def _next_id(self, prefix: str) -> str:
        self._order_seq += 1
        return f"{self.policy.experiment_id}:{prefix}:{self.instance_tag}:{self._order_seq}"

    def _record_decision(self, decision: dict[str, Any], *, force_persist: bool = False) -> dict[str, Any]:
        self.latest_decision = decision
        sig = (decision["ticker"], decision["action"], decision.get("skip_reason"))
        now_m = time.monotonic()
        if force_persist or sig != self._last_persisted_sig or (now_m - self._last_persisted_mono) >= 60.0:
            self.store.insert_coordinator_decision(
                {
                    "experiment_id": self.policy.experiment_id,
                    "coordinator_version": COORDINATOR_VERSION,
                    "ticker": decision["ticker"],
                    "decision_utc": decision["decision_utc"],
                    "action": decision["action"],
                    "side": decision.get("side"),
                    "skip_reason": decision.get("skip_reason"),
                    "p_target": decision.get("p_target"),
                    "expected_net_return": decision.get("expected_net_return"),
                    "details": decision,
                }
            )
            self._last_persisted_sig = sig
            self._last_persisted_mono = now_m
        return decision

    def evaluate_live_tick(
        self,
        *,
        market_meta: dict[str, Any],
        book: OrderBookState,
        decision_utc: str,
        poll_latency_ms: float | None = None,
        settlement_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one causal evaluation tick, update PaperBroker, and return decision record."""
        with self._cal_lock:
            return self._evaluate_live_tick_locked(
                market_meta=market_meta,
                book=book,
                decision_utc=decision_utc,
                poll_latency_ms=poll_latency_ms,
                settlement_context=settlement_context,
            )

    def _evaluate_live_tick_locked(
        self,
        *,
        market_meta: dict[str, Any],
        book: OrderBookState,
        decision_utc: str,
        poll_latency_ms: float | None = None,
        settlement_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ticker = market_meta["ticker"]
        self.store.increment_counter("model_evaluations", 1)

        peaks = self._window_peak_bids.setdefault(ticker, [0.0, 0.0])
        if book.is_usable and not book.crossed_book:
            yb = book.bids_descending("yes")
            nb = book.bids_descending("no")
            if yb:
                peaks[0] = max(peaks[0], float(yb[0][0]))
            if nb:
                peaks[1] = max(peaks[1], float(nb[0][0]))

        hist = self._book_history.setdefault(ticker, [])
        hist.append((decision_utc, book))
        if len(hist) > 600:
            self._book_history[ticker] = hist[-600:]
        if len(self._book_history) > 10:
            for old_t in list(self._book_history.keys())[:-5]:
                if old_t != ticker:
                    self._book_history.pop(old_t, None)
                    self._window_peak_bids.pop(old_t, None)

        self.broker.on_book_arrival(book, decision_utc)

        recent_trades = self.store.get_recent_trades(ticker=ticker, limit=200)
        prior_settled = self.store.get_recent_settled_for_features(decision_utc, limit=20)
        features = PointInTimeFeatureBuilder.extract(
            market_meta=market_meta,
            current_book=book,
            decision_utc=decision_utc,
            book_history=self._book_history[ticker],
            recent_trades=recent_trades,
            prior_settled_markets=prior_settled,
            contracts=self.policy.contracts,
        )
        brti_ctx = SettlementContextModel.evaluate(settlement_context)
        dec_dt = parse_utc(decision_utc)
        close_dt = parse_utc(market_meta.get("close_time"))
        assert dec_dt is not None and close_dt is not None
        seconds_to_close = (close_dt - dec_dt).total_seconds()

        open_ep = self.broker.open_episode_for_ticker(ticker)
        if open_ep is not None:
            pending = self.broker.active_orders_for_episode(open_ep.episode_id)
            if pending or open_ep.open_quantity <= ZERO:
                return self._record_decision(
                    {
                        "coordinator_version": COORDINATOR_VERSION,
                        "experiment_id": self.policy.experiment_id,
                        "ticker": ticker,
                        "decision_utc": decision_utc,
                        "action": "HOLD",
                        "side": open_ep.side,
                        "skip_reason": "pending_order_reconciliation",
                        "p_target": None,
                        "expected_net_return": None,
                        "brti_context": brti_ctx,
                    }
                )

            if not book.is_usable or book.crossed_book:
                return self._record_decision(
                    {
                        "coordinator_version": COORDINATOR_VERSION,
                        "experiment_id": self.policy.experiment_id,
                        "ticker": ticker,
                        "decision_utc": decision_utc,
                        "action": "HOLD",
                        "side": open_ep.side,
                        "skip_reason": "unusable_or_crossed_book_holding",
                        "p_target": None,
                        "expected_net_return": None,
                        "brti_context": brti_ctx,
                    }
                )

            side_bids = book.bids_descending(open_ep.side)
            if not side_bids:
                return self._record_decision(
                    {
                        "coordinator_version": COORDINATOR_VERSION,
                        "experiment_id": self.policy.experiment_id,
                        "ticker": ticker,
                        "decision_utc": decision_utc,
                        "action": "HOLD",
                        "side": open_ep.side,
                        "skip_reason": "no_bid_liquidity_holding",
                        "p_target": None,
                        "expected_net_return": None,
                        "brti_context": brti_ctx,
                    }
                )

            eval_res = open_ep.evaluate_liquidation(side_bids)
            net_ret = Decimal(eval_res["net_return"])
            ep_meta = self.broker.episode_meta[open_ep.episode_id]
            opened_dt = parse_utc(ep_meta["opened_at_utc"]) or dec_dt
            held_seconds = (dec_dt - opened_dt).total_seconds()

            exit_reason: str | None = None
            if eval_res["target_met"]:
                exit_reason = "mechanical_3pct_net_target"
            elif net_ret <= self.policy.loss_stop_net_roi:
                exit_reason = "loss_budget_breached"
            elif held_seconds >= self.policy.max_hold_seconds or seconds_to_close <= self.policy.close_buffer_seconds:
                exit_reason = "time_deadline"
            elif open_ep.total_sold_qty > ZERO and ep_meta.get("pending_exit_reason"):
                exit_reason = str(ep_meta["pending_exit_reason"])

            if exit_reason is not None:
                self.broker.submit_order_intent(
                    intent_id=self._next_id("exit"),
                    episode_id=open_ep.episode_id,
                    ticker=ticker,
                    side=open_ep.side,
                    side_action="sell",
                    quantity=open_ep.open_quantity,
                    submitted_at_utc=decision_utc,
                    reason=exit_reason,
                )
                self._last_exit_state[ticker] = (decision_utc, open_ep.side, features.get(f"{open_ep.side}_ask"))
                return self._record_decision(
                    {
                        "coordinator_version": COORDINATOR_VERSION,
                        "experiment_id": self.policy.experiment_id,
                        "ticker": ticker,
                        "decision_utc": decision_utc,
                        "action": "EXIT",
                        "side": open_ep.side,
                        "skip_reason": exit_reason,
                        "net_return_at_trigger": eval_res["net_return"],
                        "p_target": None,
                        "expected_net_return": float(net_ret),
                        "brti_context": brti_ctx,
                    },
                    force_persist=True,
                )

            return self._record_decision(
                {
                    "coordinator_version": COORDINATOR_VERSION,
                    "experiment_id": self.policy.experiment_id,
                    "ticker": ticker,
                    "decision_utc": decision_utc,
                    "action": "HOLD",
                    "side": open_ep.side,
                    "skip_reason": "monitoring_open_episode",
                    "net_return_current": eval_res["net_return"],
                    "held_seconds": round(held_seconds, 1),
                    "p_target": None,
                    "expected_net_return": None,
                    "brti_context": brti_ctx,
                }
            )

        # Flat position: run deterministic entry gates
        seconds_elapsed = float(features.get("seconds_elapsed") or 0.0)
        usable_books_60s = int(features.get("usable_books_60s") or 0)
        quote_vol_60s = float(features.get("quote_mid_vol_60s") or 0.0)

        skip_reason: str | None = None
        if self.policy.safety_gate_blocked:
            skip_reason = f"holding_cash_safety_gate ({self.policy.safety_gate_reason})"
        elif not book.is_usable or book.crossed_book:
            skip_reason = "unusable_or_crossed_book"
        elif poll_latency_ms is not None and poll_latency_ms > self.policy.stale_after_seconds * 1000.0:
            skip_reason = "slow_poll_stale_risk"
        elif seconds_elapsed < self.policy.min_seconds_elapsed:
            skip_reason = f"waiting_for_late_window ({int(seconds_elapsed)}s<{int(self.policy.min_seconds_elapsed)}s)"
        elif seconds_to_close < self.policy.min_seconds_remaining_to_enter:
            skip_reason = "insufficient_time_remaining_before_close_buffer"
        elif (
            self.policy.max_seconds_remaining_to_enter is not None
            and seconds_to_close > self.policy.max_seconds_remaining_to_enter
        ):
            skip_reason = f"waiting_for_theta_zone ({int(seconds_to_close)}s>{int(self.policy.max_seconds_remaining_to_enter)}s_left)"
        elif self._window_episode_counts.get(ticker, 0) >= 1 and not self.policy.allow_reentry:
            skip_reason = "single_entry_per_window_baseline_limit"
        elif ticker in self._last_exit_state and self.policy.allow_reentry:
            last_exit_utc, _, _ = self._last_exit_state[ticker]
            last_dt = parse_utc(last_exit_utc)
            if last_dt is not None and (dec_dt - last_dt).total_seconds() < self.policy.reentry_cooldown_seconds:
                skip_reason = "reentry_cooldown_active"
        elif self.policy.min_usable_books_60s > 0 and usable_books_60s < self.policy.min_usable_books_60s:
            skip_reason = f"insufficient_60s_book_density ({usable_books_60s}/{self.policy.min_usable_books_60s})"
        elif self.policy.max_quote_vol_60s is not None and quote_vol_60s > self.policy.max_quote_vol_60s + 1e-9:
            skip_reason = f"quote_vol_60s_exceeds_calm_limit ({quote_vol_60s:.4f}>{self.policy.max_quote_vol_60s})"

        if skip_reason is not None:
            return self._record_decision(
                {
                    "coordinator_version": COORDINATOR_VERSION,
                    "experiment_id": self.policy.experiment_id,
                    "ticker": ticker,
                    "decision_utc": decision_utc,
                    "action": "WAIT",
                    "side": None,
                    "skip_reason": skip_reason,
                    "p_target": None,
                    "expected_net_return": None,
                    "brti_context": brti_ctx,
                }
            )

        # Evaluate both YES and NO candidate friction + matched-path models
        best_candidate: dict[str, Any] | None = None
        structural_reject_reason: str | None = None
        reentry_reject_reason: str | None = None
        model_stage_reject_reason: str | None = None
        best_estimate_meta: dict[str, Any] | None = None

        for side_key in ("yes", "no"):
            fr = features[f"friction_{side_key}"]
            if not fr["eligible_for_study_entry"]:
                structural_reject_reason = structural_reject_reason or fr["ineligible_reasons"][0]
                continue
            ask_dec = Decimal(fr["best_ask_dollars"])
            if self.policy.min_entry_ask is not None and ask_dec < self.policy.min_entry_ask:
                structural_reject_reason = (
                    structural_reject_reason
                    or f"entry_ask_outside_selective_band ({ask_dec}<{self.policy.min_entry_ask})"
                )
                continue
            if self.policy.max_entry_ask is not None and ask_dec > self.policy.max_entry_ask:
                structural_reject_reason = (
                    structural_reject_reason
                    or f"entry_ask_outside_selective_band ({ask_dec}>{self.policy.max_entry_ask})"
                )
                continue
            spread_dec = Decimal(fr["spread_dollars"])
            if self.policy.max_spread_dollars is not None and spread_dec > self.policy.max_spread_dollars:
                structural_reject_reason = (
                    structural_reject_reason
                    or f"spread_{spread_dec}_exceeds_max_{self.policy.max_spread_dollars}"
                )
                continue
            top3_bid = float(features.get(f"top3_bid_depth_{side_key}") or 0.0)
            if self.policy.min_top3_bid_depth is not None and top3_bid < self.policy.min_top3_bid_depth:
                structural_reject_reason = (
                    structural_reject_reason
                    or f"top3_bid_depth_{int(top3_bid)}_below_{int(self.policy.min_top3_bid_depth)}"
                )
                continue
            sgn = 1.0 if side_key == "yes" else -1.0
            signed_d30 = float(features.get("quote_mid_delta_30s") or 0.0) * sgn
            if self.policy.min_signed_mid_delta_30s is not None and signed_d30 < self.policy.min_signed_mid_delta_30s - 1e-9:
                structural_reject_reason = (
                    structural_reject_reason or f"adverse_30s_quote_drift ({signed_d30:.4f})"
                )
                continue
            dip_60 = float(features.get(f"dip_from_60s_high_{side_key}") or 0.0)
            if self.policy.max_dip_60s is not None and dip_60 > self.policy.max_dip_60s + 1e-9:
                structural_reject_reason = (
                    structural_reject_reason or f"dip_from_60s_high_{dip_60:.4f}_exceeds_{self.policy.max_dip_60s}"
                )
                continue
            tracked_peak = peaks[0] if side_key == "yes" else peaks[1]
            peak_bid = max(tracked_peak, float(features.get(f"max_{side_key}_bid_window") or 0.0))
            if self.policy.max_prior_window_side_bid is not None and peak_bid >= self.policy.max_prior_window_side_bid:
                structural_reject_reason = (
                    structural_reject_reason or f"falling_knife_from_peak_bid ({peak_bid:.4f}>={self.policy.max_prior_window_side_bid})"
                )
                continue

            drag = Decimal(fr["immediate_liquidation_drag"])
            if drag > self.policy.max_entry_drag:
                structural_reject_reason = (
                    structural_reject_reason or f"entry_drag_{drag:.4f}_exceeds_max_{self.policy.max_entry_drag}"
                )
                continue

            if ticker in self._last_exit_state and self.policy.allow_reentry:
                _, last_side, last_ask = self._last_exit_state[ticker]
                if side_key == last_side and last_ask is not None and fr["best_ask_dollars"] == last_ask:
                    reentry_reject_reason = "reentry_blocked_unchanged_signal"
                    continue

            est = self.path_model.predict(
                features=features,
                side=side_key,
                target_open_time_utc=market_meta.get("open_time"),
                confidence=self.policy.ev_confidence_level,
            )
            flow_diag = self.flow_model.score(features, side_key)
            gate_ev = (
                est.empirical_expected_net_return
                if self.policy.use_empirical_ev
                else est.conservative_expected_net_return
            )
            cand_meta = {
                "side": side_key,
                "n_unique_markets": est.n_unique_markets,
                "p_target": est.p_target,
                "p_target_wilson_lower": est.p_target_wilson_lower,
                "conservative_ev": gate_ev,
                "target_bid": fr["first_qualifying_grid_bid"],
                "entry_drag": fr["immediate_liquidation_drag"],
                "flow_diag": flow_diag,
            }
            if best_estimate_meta is None or (
                cand_meta["conservative_ev"] is not None
                and (
                    best_estimate_meta["conservative_ev"] is None
                    or cand_meta["conservative_ev"] > best_estimate_meta["conservative_ev"]
                )
            ):
                best_estimate_meta = cand_meta

            if est.n_unique_markets < self.policy.min_historical_markets:
                model_stage_reject_reason = (
                    f"warming_up_l2_analogues ({est.n_unique_markets}/{self.policy.min_historical_markets} markets)"
                )
                continue

            if gate_ev is None or gate_ev <= self.policy.min_edge_buffer:
                model_stage_reject_reason = f"insufficient_conservative_net_ev ({gate_ev})"
                continue

            if best_candidate is None or gate_ev > best_candidate["expected_net_return"]:
                best_candidate = {
                    "side": side_key,
                    "friction": fr,
                    "estimate": est,
                    "expected_net_return": gate_ev,
                    "p_target": est.p_target,
                    "p_target_wilson_lower": est.p_target_wilson_lower,
                }

        if best_candidate is None:
            reject_reason = (
                model_stage_reject_reason
                or reentry_reject_reason
                or structural_reject_reason
                or "no_eligible_side"
            )
            return self._record_decision(
                {
                    "coordinator_version": COORDINATOR_VERSION,
                    "experiment_id": self.policy.experiment_id,
                    "ticker": ticker,
                    "decision_utc": decision_utc,
                    "action": "WAIT",
                    "side": best_estimate_meta["side"] if best_estimate_meta else None,
                    "skip_reason": reject_reason,
                    "p_target": best_estimate_meta["p_target"] if best_estimate_meta else None,
                    "expected_net_return": best_estimate_meta["conservative_ev"] if best_estimate_meta else None,
                    "target_exit_price": best_estimate_meta["target_bid"] if best_estimate_meta else None,
                    "n_analogue_markets": best_estimate_meta["n_unique_markets"] if best_estimate_meta else 0,
                    "brti_context": brti_ctx,
                }
            )

        chosen_side = best_candidate["side"]
        chosen_fr = best_candidate["friction"]
        ep_num = self._window_episode_counts.get(ticker, 0) + 1
        self._window_episode_counts[ticker] = ep_num
        ep_id = f"{self.policy.experiment_id}:{ticker}:{self.instance_tag}:{ep_num}"

        self.broker.submit_order_intent(
            intent_id=self._next_id("entry"),
            episode_id=ep_id,
            ticker=ticker,
            side=chosen_side,
            side_action="buy",
            quantity=self.policy.contracts,
            submitted_at_utc=decision_utc,
            limit_price=chosen_fr["entry_quote"]["worst_fill_price"],
            reason="coordinator_calibrated_3pct_entry",
        )
        return self._record_decision(
            {
                "coordinator_version": COORDINATOR_VERSION,
                "experiment_id": self.policy.experiment_id,
                "ticker": ticker,
                "decision_utc": decision_utc,
                "action": "ENTER",
                "side": chosen_side,
                "skip_reason": None,
                "p_target": best_candidate["p_target"],
                "p_target_wilson_lower": best_candidate["p_target_wilson_lower"],
                "expected_net_return": best_candidate["expected_net_return"],
                "target_exit_price": chosen_fr["first_qualifying_grid_bid"],
                "committed_cash_C_usd": chosen_fr["committed_cash_C_usd"],
                "loss_stop_net_roi": format(self.policy.loss_stop_net_roi, "f"),
                "max_hold_seconds": self.policy.max_hold_seconds,
                "brti_context": brti_ctx,
            },
            force_persist=True,
        )

    def status_dict(self) -> dict[str, Any]:
        with self._cal_lock:
            pol = self.policy
            exp_id = pol.experiment_id
            cal = dict(self.calibration_summary) if self.calibration_summary else None
            latest = self.latest_decision
            cash_bal = format(self.broker.cash_balance_usd, "f")
            res_cash = format(self.broker.reserved_cash_usd, "f")
            avail_cash = format(self.broker.available_cash_usd, "f")
            open_eps = sum(1 for m in self.broker.episode_meta.values() if m["state"] == "open")

        return {
            "coordinator_version": COORDINATOR_VERSION,
            "experiment_id": exp_id,
            "policy": {
                "contracts": format(pol.contracts, "f"),
                "target_roi": format(pol.target_roi, "f"),
                "loss_stop_net_roi": format(pol.loss_stop_net_roi, "f"),
                "max_entry_drag": format(pol.max_entry_drag, "f"),
                "max_hold_seconds": pol.max_hold_seconds,
                "close_buffer_seconds": pol.close_buffer_seconds,
                "min_historical_markets": pol.min_historical_markets,
                "allow_reentry": pol.allow_reentry,
                "min_entry_ask": format(pol.min_entry_ask, "f") if pol.min_entry_ask else None,
                "max_entry_ask": format(pol.max_entry_ask, "f") if pol.max_entry_ask else None,
                "max_quote_vol_60s": pol.max_quote_vol_60s,
                "safety_gate_blocked": pol.safety_gate_blocked,
                "safety_gate_reason": pol.safety_gate_reason,
            },
            "calibration": cal,
            "paper_account": {
                "cash_balance_usd": cash_bal,
                "reserved_cash_usd": res_cash,
                "available_cash_usd": avail_cash,
                "open_episodes_count": open_eps,
            },
            "latest_decision": latest,
            "recent_decisions": self.store.get_recent_coordinator_decisions(limit=12),
            "recent_paper_episodes": self.store.get_recent_paper_episodes(limit=12),
        }
