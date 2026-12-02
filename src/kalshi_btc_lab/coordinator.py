"""Deterministic, versioned Phase C coordinator enforcing fixed +3% exits and selective entries."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import time
from typing import Any

from .economics import ONE, ZERO
from .features import PointInTimeFeatureBuilder
from .models import BookFlowMicroModel, MatchedPathTableModel, SettlementContextModel
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import OperationalStore
from .time_utils import parse_utc, utc_iso

COORDINATOR_VERSION = "0.2.0-phase-c-shadow"
EXP_SINGLE_ENTRY = "exp_001_fixed_single_entry_3pct_baseline"
EXP_MULTI_ROUNDTRIP = "exp_002_multi_roundtrip_cooldown_candidate"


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
    stale_after_seconds: float = 5.0
    min_historical_markets: int = 50
    min_edge_buffer: float = 0.0025
    allow_reentry: bool = False
    reentry_cooldown_seconds: int = 90

    def __post_init__(self) -> None:
        if self.loss_stop_net_roi >= ZERO:
            raise ValueError("loss_stop_net_roi must be negative")
        if self.max_entry_drag >= abs(self.loss_stop_net_roi) - Decimal("0.01"):
            raise ValueError(
                f"max_entry_drag ({self.max_entry_drag}) violates >=1% buffer before loss_stop_net_roi ({self.loss_stop_net_roi})"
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
        self.broker = PaperBroker(
            experiment_id=self.policy.experiment_id,
            initial_cash_usd=initial_cash_usd,
            execution_latency_ms=execution_latency_ms,
            depth_haircut_fraction=ONE,
            target_roi=self.policy.target_roi,
            store=store,
            persist_to_store=True,
        )
        self._book_history: dict[str, list[tuple[str, OrderBookState]]] = {}
        self._window_episode_counts: dict[str, int] = {}
        self._last_exit_state: dict[str, tuple[str, str | None]] = {}
        self._order_seq = 0
        self._last_persisted_sig: tuple[str, str, str | None] | None = None
        self._last_persisted_mono: float = 0.0
        self.latest_decision: dict[str, Any] | None = None

        self.store.register_experiment(
            experiment_id=EXP_SINGLE_ENTRY,
            name="Phase C Fixed-Size Single-Entry 3% Net Baseline",
            phase="Phase C",
            status="active_shadow" if self.policy.experiment_id == EXP_SINGLE_ENTRY else "registered",
            config_dict={
                "contracts": format(self.policy.contracts, "f"),
                "target_roi": format(self.policy.target_roi, "f"),
                "loss_stop_net_roi": format(self.policy.loss_stop_net_roi, "f"),
                "max_entry_drag": format(self.policy.max_entry_drag, "f"),
                "max_hold_seconds": self.policy.max_hold_seconds,
                "close_buffer_seconds": self.policy.close_buffer_seconds,
                "min_historical_markets": self.policy.min_historical_markets,
                "allow_reentry": False,
            },
            notes="Baseline one-entry-per-window shadow control; requires >=50 prior L2 markets before live shadow entries.",
        )
        self.store.register_experiment(
            experiment_id=EXP_MULTI_ROUNDTRIP,
            name="Phase C Multi-Roundtrip With Cooldown & Signal-Reset Guard",
            phase="Phase C",
            status="active_shadow" if self.policy.experiment_id == EXP_MULTI_ROUNDTRIP else "registered",
            config_dict={"allow_reentry": True, "reentry_cooldown_seconds": self.policy.reentry_cooldown_seconds},
            notes="Separately registered multi-roundtrip policy requiring flat prior position, cooldown, and changed quote/signal state.",
        )

    def _next_id(self, prefix: str) -> str:
        self._order_seq += 1
        return f"{self.policy.experiment_id}:{prefix}:{self._order_seq}"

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
        ticker = market_meta["ticker"]
        self.store.increment_counter("model_evaluations", 1)

        hist = self._book_history.setdefault(ticker, [])
        hist.append((decision_utc, book))
        if len(hist) > 600:
            self._book_history[ticker] = hist[-600:]
        if len(self._book_history) > 10:
            for old_t in list(self._book_history.keys())[:-5]:
                if old_t != ticker:
                    self._book_history.pop(old_t, None)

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

            eval_res = open_ep.evaluate_liquidation(book.bids_descending(open_ep.side))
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
        skip_reason: str | None = None
        if not book.is_usable or book.crossed_book:
            skip_reason = "unusable_or_crossed_book"
        elif poll_latency_ms is not None and poll_latency_ms > self.policy.stale_after_seconds * 1000.0:
            skip_reason = "slow_poll_stale_risk"
        elif seconds_to_close < self.policy.min_seconds_remaining_to_enter:
            skip_reason = "insufficient_time_remaining_before_close_buffer"
        elif self._window_episode_counts.get(ticker, 0) >= 1 and not self.policy.allow_reentry:
            skip_reason = "single_entry_per_window_baseline_limit"
        elif ticker in self._last_exit_state and self.policy.allow_reentry:
            last_exit_utc, _, _ = self._last_exit_state[ticker]
            last_dt = parse_utc(last_exit_utc)
            if last_dt is not None and (dec_dt - last_dt).total_seconds() < self.policy.reentry_cooldown_seconds:
                skip_reason = "reentry_cooldown_active"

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
            )
            flow_diag = self.flow_model.score(features, side_key)
            cand_meta = {
                "side": side_key,
                "n_unique_markets": est.n_unique_markets,
                "p_target": est.p_target,
                "p_target_wilson_lower": est.p_target_wilson_lower,
                "conservative_ev": est.conservative_expected_net_return,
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

            cons_ev = est.conservative_expected_net_return
            if cons_ev is None or cons_ev <= self.policy.min_edge_buffer:
                model_stage_reject_reason = f"insufficient_conservative_net_ev ({cons_ev})"
                continue

            if best_candidate is None or cons_ev > best_candidate["expected_net_return"]:
                best_candidate = {
                    "side": side_key,
                    "friction": fr,
                    "estimate": est,
                    "expected_net_return": cons_ev,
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
        ep_id = f"{self.policy.experiment_id}:{ticker}:{ep_num}"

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
        return {
            "coordinator_version": COORDINATOR_VERSION,
            "experiment_id": self.policy.experiment_id,
            "policy": {
                "contracts": format(self.policy.contracts, "f"),
                "target_roi": format(self.policy.target_roi, "f"),
                "loss_stop_net_roi": format(self.policy.loss_stop_net_roi, "f"),
                "max_entry_drag": format(self.policy.max_entry_drag, "f"),
                "max_hold_seconds": self.policy.max_hold_seconds,
                "close_buffer_seconds": self.policy.close_buffer_seconds,
                "min_historical_markets": self.policy.min_historical_markets,
                "allow_reentry": self.policy.allow_reentry,
            },
            "paper_account": {
                "cash_balance_usd": format(self.broker.cash_balance_usd, "f"),
                "reserved_cash_usd": format(self.broker.reserved_cash_usd, "f"),
                "available_cash_usd": format(self.broker.available_cash_usd, "f"),
                "open_episodes_count": sum(
                    1 for m in self.broker.episode_meta.values() if m["state"] == "open"
                ),
            },
            "latest_decision": self.latest_decision,
            "recent_decisions": self.store.get_recent_coordinator_decisions(limit=12),
            "recent_paper_episodes": self.store.get_recent_paper_episodes(limit=12),
        }
