"""Deterministic, versioned Phase C/D coordinator supporting +3% benchmarks and BRTI fair-value settlement."""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from datetime import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from .economics import (
    DIRECT_PRECISION,
    ONE,
    ZERO,
    net_buy_cost,
    validate_precision,
    validate_quantity,
    walk_book_to_sell,
)
from .fair_value import (
    SUPPORTED_STRIKE_TYPES,
    BrtiRingBuffer,
    compute_settlement_fair_value,
    evaluate_qualification_gate,
)
from .features import PointInTimeFeatureBuilder
from .models import BookFlowMicroModel, MatchedPathTableModel, SettlementContextModel
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import OperationalStore
from .time_utils import UTC, parse_utc

COORDINATOR_VERSION = "0.4.1-phase-d-fairvalue"
EXP_SINGLE_ENTRY = "exp_001_fixed_single_entry_3pct_baseline"
EXP_MULTI_ROUNDTRIP = "exp_002_multi_roundtrip_cooldown_candidate"
EXP_SUBPENNY_CALM_THETA = "exp_003_subpenny_calm_theta_late_selective"
EXP_BRTI_FAIR_VALUE_SETTLEMENT = "exp_004_brti_fair_value_settlement_hold"

_MUTABLE_LATCH_FIELDS = frozenset({"safety_gate_blocked", "safety_gate_reason"})


@dataclass(frozen=True)
class CoordinatorPolicy:
    """Registered immutable policy thresholds for shadow evaluation."""

    experiment_id: str
    contracts: Decimal = Decimal("100")
    target_roi: Decimal | None = Decimal("0.03")
    loss_stop_net_roi: Decimal | None = Decimal("-0.14")
    exit_mode: str = "fixed_roi"
    time_in_force: str = "gtc"
    max_entry_drag: Decimal | None = Decimal("0.095")
    max_hold_seconds: int = 240
    close_buffer_seconds: int = 45
    min_seconds_remaining_to_enter: float = 120.0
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
    # Phase D BRTI [T-60s, T) fair-value & settlement-lock parameters
    require_brti_fair_value: bool = False
    min_locked_settlement_ticks: int = 15
    max_locked_settlement_ticks: int = 57
    min_fair_value_edge: float = 0.0040
    fair_value_exit_margin: float = 0.0020
    min_projected_gap_usd: float = 5.0
    min_required_flip_move_usd: float = 50.0
    max_book_age_seconds: float = 1.5
    enforce_macro_blackout: bool = True
    max_harm_losses_first_100: int = 3

    def __post_init__(self) -> None:
        if self.exit_mode not in ("fixed_roi", "fair_value_or_settle"):
            raise ValueError(f"Unsupported exit_mode: {self.exit_mode!r}")
        if self.loss_stop_net_roi is not None:
            if self.loss_stop_net_roi >= ZERO:
                raise ValueError("loss_stop_net_roi must be negative when set")
            if self.max_entry_drag is not None and self.max_entry_drag >= abs(self.loss_stop_net_roi) - Decimal("0.01"):
                raise ValueError(
                    f"max_entry_drag ({self.max_entry_drag}) violates >=1% buffer before loss_stop_net_roi ({self.loss_stop_net_roi})"
                )

    def spec_hash(self) -> str:
        """Hash only frozen economic/decision specification fields, excluding operational safety-latch state."""
        spec_items = []
        for f in fields(self):
            if f.name in _MUTABLE_LATCH_FIELDS:
                continue
            val = getattr(self, f.name)
            rendered = f"Decimal('{_canonical_decimal_str(val)}')" if isinstance(val, Decimal) else repr(val)
            spec_items.append(f"{f.name}={rendered}")
        return hashlib.sha256("|".join(spec_items).encode("utf-8")).hexdigest()[:16]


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

FAIR_VALUE_SETTLEMENT_POLICY = CoordinatorPolicy(
    experiment_id=EXP_BRTI_FAIR_VALUE_SETTLEMENT,
    contracts=Decimal("100"),
    target_roi=None,
    loss_stop_net_roi=None,
    exit_mode="fair_value_or_settle",
    time_in_force="ioc",
    max_entry_drag=None,
    max_hold_seconds=900,
    close_buffer_seconds=0,
    min_seconds_remaining_to_enter=2.5,
    max_seconds_remaining_to_enter=46.0,
    min_seconds_elapsed=840.0,
    min_entry_ask=Decimal("0.5500"),
    max_entry_ask=Decimal("0.9850"),
    max_spread_dollars=Decimal("0.0060"),
    min_top3_bid_depth=None,
    min_historical_markets=0,
    allow_reentry=False,
    require_brti_fair_value=True,
    min_locked_settlement_ticks=15,
    max_locked_settlement_ticks=57,
    min_fair_value_edge=0.0040,
    fair_value_exit_margin=0.0020,
    min_projected_gap_usd=5.0,
    min_required_flip_move_usd=50.0,
    max_book_age_seconds=1.5,
    enforce_macro_blackout=True,
    max_harm_losses_first_100=3,
)


PHASE_D_PROTOCOL_FREEZE_UTC = "2026-12-10T00:00:00Z"
COHORT_EXECUTION_VERSION = "phase_d_exec_v7"


def _utc_instant_sort_key(ts_str: str | None) -> tuple[int, datetime, str]:
    dt = parse_utc(ts_str)
    if dt is not None:
        return (0, dt, "")
    return (1, datetime.max.replace(tzinfo=UTC), str(ts_str or ""))


def _canonical_decimal_str(val: Decimal) -> str:
    norm = val.normalize()
    return "0" if norm == ZERO else format(norm, "f")


def _extract_market_strike_and_digits(market_meta: dict[str, Any]) -> tuple[bool, str, float, int]:
    """Extract and validate comparator, appropriate floor/cap strike, and round_digits (fail closed on missing strike_type)."""
    raw_st = market_meta.get("strike_type")
    if raw_st is None or str(raw_st).strip() == "":
        return False, "missing_strike_type", 0.0, 2
    strike_type = str(raw_st).strip()
    if strike_type not in SUPPORTED_STRIKE_TYPES:
        return False, f"unsupported_strike_type ({strike_type})", 0.0, 2

    if strike_type in ("less", "less_or_equal"):
        strike_raw = market_meta.get("cap_strike")
        if strike_raw is None:
            strike_raw = market_meta.get("cap_strike_text")
        if strike_raw is None:
            return False, "missing_cap_strike_for_less_comparator", 0.0, 2
    else:
        strike_raw = market_meta.get("floor_strike")
        if strike_raw is None:
            strike_raw = market_meta.get("floor_strike_text")
        if strike_raw is None:
            return False, "missing_floor_strike", 0.0, 2

    try:
        strike_val = float(strike_raw)
    except (TypeError, ValueError):
        return False, "invalid_strike_value", 0.0, 2

    custom = market_meta.get("custom_strike")
    if custom is None and market_meta.get("custom_strike_json"):
        try:
            custom = json.loads(market_meta["custom_strike_json"])
        except Exception:
            custom = None
    round_digits = 2
    if isinstance(custom, dict) and custom.get("round_digits") is not None:
        try:
            round_digits = int(custom["round_digits"])
        except (TypeError, ValueError):
            return False, "invalid_round_digits", 0.0, 2
    return True, strike_type, strike_val, round_digits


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
        balance_precision: Decimal = DIRECT_PRECISION,
        fee_multiplier: Decimal = ONE,
        require_confirmed_fee_multiplier: bool = False,
    ) -> None:
        self.store = store
        self._explicit_fair_value_arm = (
            policy is not None and policy.experiment_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT
        )
        self.policy = policy or CoordinatorPolicy(experiment_id=EXP_SINGLE_ENTRY)
        self.path_model = path_model or MatchedPathTableModel()
        self.flow_model = BookFlowMicroModel(weight=0.0)
        self.instance_tag = uuid.uuid4().hex[:8]
        self.balance_precision = balance_precision
        self.fee_multiplier = validate_quantity(fee_multiplier)
        self._fee_multiplier_confirmed = not bool(require_confirmed_fee_multiplier)
        self.execution_latency_ms = int(execution_latency_ms)
        self._cal_lock = threading.RLock()
        self.broker = PaperBroker(
            experiment_id=self.policy.experiment_id,
            initial_cash_usd=initial_cash_usd,
            execution_latency_ms=self.execution_latency_ms,
            order_timeout_ms=max(3000, self.execution_latency_ms * 3),
            depth_haircut_fraction=ONE,
            balance_precision=balance_precision,
            fee_multiplier=self.fee_multiplier,
            fee_terms_confirmed=self._fee_multiplier_confirmed,
            target_roi=self.policy.target_roi,
            spec_hash=self.cohort_spec_hash(),
            store=store,
            persist_to_store=True,
        )
        self._book_history: dict[str, list[tuple[str, OrderBookState]]] = {}
        self._book_history_last_sec: dict[str, int] = {}
        self._window_peak_bids: dict[str, list[float]] = {}
        self._window_episode_counts: dict[str, int] = store.get_episode_counts_by_ticker(self.policy.experiment_id)
        self._last_exit_state: dict[str, tuple[str, str, str | None]] = {}
        self._order_seq = 0
        self._last_persisted_sig: tuple[str, str, str | None] | None = None
        self._last_persisted_mono: float = 0.0
        self._harm_stop_latched = False
        self._cohort_forward_start_utc = self._resolve_cohort_forward_start_locked()
        self.latest_decision: dict[str, Any] | None = None
        self.calibration_summary: dict[str, Any] | None = None

        persisted_latch = (
            self.store.get_safety_latch(self.policy.experiment_id)
            if hasattr(self.store, "get_safety_latch")
            else None
        )
        if persisted_latch is not None:
            self._harm_stop_latched = True
            self.policy = replace(
                self.policy,
                safety_gate_blocked=True,
                safety_gate_reason=str(persisted_latch.get("reason") or "harm_stop_latched"),
            )
        elif self.policy.experiment_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT:
            q_init = self._compute_qualification_status_locked()
            if q_init["harm_stop_triggered"]:
                self._latch_harm_stop_locked(f"harm_stop_{q_init['first_100_losses']}_losses_in_first_100")

        self._sync_experiment_registrations()

    def _resolve_cohort_forward_start_locked(self) -> str:
        c_hash = self.cohort_spec_hash()
        if hasattr(self.store, "get_or_init_cohort_forward_start"):
            persisted = self.store.get_or_init_cohort_forward_start(
                self.policy.experiment_id,
                c_hash,
                default_start_utc=PHASE_D_PROTOCOL_FREEZE_UTC,
            )
            freeze_dt = parse_utc(PHASE_D_PROTOCOL_FREEZE_UTC)
            persisted_dt = parse_utc(persisted)
            if freeze_dt is not None and persisted_dt is not None:
                return persisted if persisted_dt >= freeze_dt else PHASE_D_PROTOCOL_FREEZE_UTC
            return max(PHASE_D_PROTOCOL_FREEZE_UTC, persisted)
        return PHASE_D_PROTOCOL_FREEZE_UTC

    def _latch_harm_stop_locked(self, reason: str) -> None:
        self._harm_stop_latched = True
        if hasattr(self.store, "set_safety_latch"):
            self.store.set_safety_latch(self.policy.experiment_id, reason)
        if not self.policy.safety_gate_blocked:
            self.policy = replace(
                self.policy,
                safety_gate_blocked=True,
                safety_gate_reason=reason,
            )

    def cohort_spec_hash(self) -> str:
        """Return versioned frozen cohort hash combining execution engine version, policy spec_hash, WS rule, latency, precision, and fee multiplier."""
        prec_s = _canonical_decimal_str(validate_precision(self.balance_precision))
        mult_s = _canonical_decimal_str(validate_quantity(self.fee_multiplier))
        raw = (
            f"{COHORT_EXECUTION_VERSION}|{self.policy.spec_hash()}"
            f"|ws_only={int(self.policy.require_brti_fair_value)}"
            f"|lat={self.execution_latency_ms}|prec={prec_s}|mult={mult_s}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def set_fee_multiplier(self, multiplier: object) -> None:
        """Confirm and update series fee_multiplier atomically across paper broker first, then coordinator cohort state."""
        mult_dec = validate_quantity(multiplier)
        with self._cal_lock:
            self.broker.set_fee_multiplier(mult_dec)
            self.fee_multiplier = mult_dec
            self._fee_multiplier_confirmed = True
            self.broker.spec_hash = self.cohort_spec_hash()
            self._cohort_forward_start_utc = self._resolve_cohort_forward_start_locked()

    @property
    def fee_multiplier_confirmed(self) -> bool:
        return self._fee_multiplier_confirmed

    def clear_fee_multiplier_confirmation(self) -> None:
        """Clear series fee confirmation when a refresh omits or invalidates fee_multiplier so new entries fail closed."""
        with self._cal_lock:
            self._fee_multiplier_confirmed = False
            self.broker.fee_terms_confirmed = False

    def _sync_experiment_registrations(self) -> None:
        self.store.register_experiment(
            experiment_id=EXP_SINGLE_ENTRY,
            name="Phase C Fixed-Size Single-Entry 3% Net Baseline",
            phase="Phase C",
            status="active_shadow" if self.policy.experiment_id == EXP_SINGLE_ENTRY else "frozen_benchmark",
            config_dict={
                "contracts": "100",
                "target_roi": "0.03",
                "loss_stop_net_roi": "-0.14",
                "max_entry_drag": "0.095",
                "max_hold_seconds": 240,
                "close_buffer_seconds": 45,
                "min_historical_markets": 50,
                "allow_reentry": False,
            },
            notes="Frozen Phase C single-entry +3% control arm.",
        )
        self.store.register_experiment(
            experiment_id=EXP_MULTI_ROUNDTRIP,
            name="Phase C Multi-Roundtrip With Cooldown & Signal-Reset Guard",
            phase="Phase C",
            status="active_shadow" if self.policy.experiment_id == EXP_MULTI_ROUNDTRIP else "registered",
            config_dict={"allow_reentry": True, "reentry_cooldown_seconds": 90},
            notes="Separately registered multi-roundtrip policy requiring flat prior position, cooldown, and changed quote/signal state.",
        )
        exp3_status = "frozen_safety_hold"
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
                "loss_stop_net_roi": "-0.20",
                "close_buffer_seconds": 15,
            },
            notes="Historical Phase C sub-penny +3% control arm retained for benchmark attribution.",
        )
        exp4_status = "registered"
        if self.policy.experiment_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT:
            exp4_status = "safety_hold" if self.policy.safety_gate_blocked else "active_forward_shadow"
        self.store.register_experiment(
            experiment_id=EXP_BRTI_FAIR_VALUE_SETTLEMENT,
            name="Phase D BRTI [T-60s, T) Locked-Accumulator Fair-Value Hold-to-Settlement",
            phase="Phase D",
            status=exp4_status,
            config_dict={
                "spec_hash": FAIR_VALUE_SETTLEMENT_POLICY.spec_hash(),
                "cohort_spec_hash": self.cohort_spec_hash() if self.policy.experiment_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT else FAIR_VALUE_SETTLEMENT_POLICY.spec_hash(),
                "protocol_doc": "FAIR_VALUE_SETTLEMENT_PROTOCOL.md",
                "exit_mode": "fair_value_or_settle",
                "time_in_force": "ioc",
                "entry_ask_band": ["0.5500", "0.9850"],
                "max_spread_dollars": "0.0060",
                "locked_ticks_band": [15, 57],
                "min_fair_value_edge": 0.0040,
                "fair_value_exit_margin": 0.0020,
                "min_required_flip_move_usd": 50.0,
                "vr_factor": 1.25,
                "annualized_vol_floor": 0.60,
                "max_harm_losses_first_100": 3,
                "auto_promote_live": False,
            },
            notes="Forward-only shadow paper arm under FAIR_VALUE_SETTLEMENT_PROTOCOL.md; manual promotion only.",
        )

    def refresh_walk_forward_calibration(
        self,
        *,
        raw_dir: Path,
        cache_dir: Path | None = None,
        min_trades_for_gate: int = 25,
    ) -> dict[str, Any]:
        """Refresh historical Phase C walk-forward telemetry without hijacking frozen Phase D exp_004."""
        from .walk_forward import run_walk_forward_study

        wf = run_walk_forward_study(
            store=self.store,
            raw_dir=raw_dir,
            cache_dir=cache_dir,
            min_trades_for_gate=min_trades_for_gate,
            balance_precision=self.balance_precision,
        )
        gate = wf["shadow_activation_gate"]
        new_model = MatchedPathTableModel(wf.get("analogue_records", ()))

        with self._cal_lock:
            self.path_model = new_model
            has_open_ep = any(m["state"] == "open" for m in self.broker.episode_meta.values())
            if not has_open_ep and not self._explicit_fair_value_arm and self.policy.experiment_id != EXP_BRTI_FAIR_VALUE_SETTLEMENT:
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
                exp_changed = self.broker.experiment_id != self.policy.experiment_id
                self.broker.experiment_id = self.policy.experiment_id
                self.broker.target_roi = self.policy.target_roi
                self.broker.spec_hash = self.cohort_spec_hash()
                self._cohort_forward_start_utc = self._resolve_cohort_forward_start_locked()
                if exp_changed:
                    self.broker.reload_from_store()
                self._window_episode_counts = self.store.get_episode_counts_by_ticker(self.policy.experiment_id)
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

    def _compute_qualification_status_locked(self) -> dict[str, Any]:
        expected_hash = self.cohort_spec_hash()
        forward_start = self._cohort_forward_start_utc
        freeze_dt = parse_utc(PHASE_D_PROTOCOL_FREEZE_UTC)
        forward_start_dt = parse_utc(forward_start)
        closed_eps: list[dict[str, Any]] = []
        numbered_post_freeze: list[tuple[int, tuple[int, datetime, str], int, bool]] = []
        unnumbered_post_freeze: list[tuple[tuple[int, datetime, str], tuple[int, datetime, str], int, bool]] = []
        for idx_ep, (ep_id, ledger) in enumerate(self.broker.episodes.items()):
            meta = self.broker.episode_meta.get(ep_id) or {}
            if meta.get("state") == "closed" and ledger.total_bought_qty > ZERO:
                opened_utc = str(meta.get("opened_at_utc") or "")
                opened_dt = parse_utc(opened_utc)
                closed_utc = str(meta.get("closed_at_utc") or opened_utc)
                pnl_dec = ledger.realized_net_proceeds_usd - ledger.committed_cash_usd
                if opened_dt is not None and freeze_dt is not None and opened_dt >= freeze_dt:
                    comp_ord = meta.get("completion_ordinal")
                    if comp_ord is not None:
                        numbered_post_freeze.append(
                            (int(comp_ord), _utc_instant_sort_key(closed_utc), str(ep_id), pnl_dec < ZERO)
                        )
                    else:
                        unnumbered_post_freeze.append(
                            (_utc_instant_sort_key(closed_utc), _utc_instant_sort_key(opened_utc), str(ep_id), pnl_dec < ZERO)
                        )
                ep_hash = meta.get("spec_hash")
                # Require exact versioned cohort_spec_hash (never unhashed or policy-only legacy rows) + forward_start_utc!
                if ep_hash != expected_hash:
                    continue
                if opened_dt is None or forward_start_dt is None or opened_dt < forward_start_dt:
                    continue
                closed_eps.append(
                    {
                        "episode_id": str(ep_id),
                        "opened_at_utc": opened_utc,
                        "closed_at_utc": meta.get("closed_at_utc"),
                        "completion_ordinal": meta.get("completion_ordinal"),
                        "filled_qty": format(ledger.total_bought_qty, "f"),
                        "committed_cash_usd": format(ledger.committed_cash_usd, "f"),
                        "realized_net_proceeds_usd": format(ledger.realized_net_proceeds_usd, "f"),
                        "net_pnl_usd": format(pnl_dec, "f"),
                        "won": pnl_dec > ZERO,
                    }
                )
        numbered_post_freeze.sort(key=lambda item: (item[0], item[1], item[2]))
        unnumbered_post_freeze.sort(key=lambda item: (item[0], item[1], item[2]))
        if numbered_post_freeze and unnumbered_post_freeze:
            min_ord = numbered_post_freeze[0][0]
            lead_slots = max(0, min_ord - 1)
            ordered_losses = (
                [u[3] for u in unnumbered_post_freeze[:lead_slots]]
                + [n[3] for n in numbered_post_freeze]
                + [u[3] for u in unnumbered_post_freeze[lead_slots:]]
            )
        elif numbered_post_freeze:
            ordered_losses = [n[3] for n in numbered_post_freeze]
        else:
            ordered_losses = [u[3] for u in unnumbered_post_freeze]
        exp_first_100_losses = sum(1 for is_loss in ordered_losses[:100] if is_loss)
        return evaluate_qualification_gate(
            closed_eps,
            num_registered_policies=1,
            max_harm_losses_first_100=self.policy.max_harm_losses_first_100,
            latched_harm_stop=self._harm_stop_latched,
            experiment_first_100_losses=exp_first_100_losses,
        )

    def expire_stale_orders(self, now_utc: str) -> list[dict[str, Any]]:
        """Expire stale or post-close paper orders independently of WS/REST book cadence."""
        with self._cal_lock:
            return self.broker.expire_stale_orders(now_utc)

    def process_book_arrival_only(self, book: OrderBookState, arrival_utc: str) -> list[dict[str, Any]]:
        """Fast <0.05ms execution check for due pending orders between coalesced 250ms scoring ticks."""
        with self._cal_lock:
            self.broker.expire_stale_orders(arrival_utc)
            snap_book = book.immutable_copy()
            arr_dt = parse_utc(arrival_utc)
            if self.policy.require_brti_fair_value:
                if snap_book.source_mode != "ws_stream" or arr_dt is None:
                    return []
                if self._effective_book_age_seconds(snap_book, arr_dt) > self.policy.max_book_age_seconds:
                    return []
            return self.broker.on_book_arrival(snap_book, snap_book.local_received_at_utc or arrival_utc)

    def reload_and_settle_market(self, ticker: str, *, outcome_yes: bool, settled_at_utc: str) -> list[str]:
        """Atomically reload broker state from SQLite and settle `ticker` under `_cal_lock`."""
        with self._cal_lock:
            self.broker.reload_from_store()
            return self.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)

    def settle_market(self, ticker: str, *, outcome_yes: bool, settled_at_utc: str) -> list[str]:
        with self._cal_lock:
            settled = self.broker.settle_market(ticker, outcome_yes=outcome_yes, settled_at_utc=settled_at_utc)
            if settled and self.policy.experiment_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT:
                q_gate = self._compute_qualification_status_locked()
                if q_gate["harm_stop_triggered"]:
                    self._latch_harm_stop_locked(f"harm_stop_{q_gate['first_100_losses']}_losses_in_first_100")
                    self._sync_experiment_registrations()
            return settled

    def _next_id(self, prefix: str) -> str:
        self._order_seq += 1
        return f"{self.policy.experiment_id}:{prefix}:{self.instance_tag}:{self._order_seq}"

    def _record_decision(self, decision: dict[str, Any], *, force_persist: bool = False) -> dict[str, Any]:
        self.latest_decision = decision
        raw_reason = decision.get("skip_reason")
        norm_reason = str(raw_reason).split(" (")[0] if raw_reason else None
        sig = (decision["ticker"], decision["action"], norm_reason)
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
                    "skip_reason": raw_reason,
                    "p_target": decision.get("p_target"),
                    "expected_net_return": decision.get("expected_net_return"),
                    "details": decision,
                }
            )
            self._last_persisted_sig = sig
            self._last_persisted_mono = now_m
        return decision

    @staticmethod
    def _effective_book_age_seconds(book: OrderBookState, dec_dt: Any) -> float:
        book_recv_dt = parse_utc(book.local_received_at_utc)
        if book_recv_dt is None:
            return float("inf")
        age_s = max(0.0, (dec_dt - book_recv_dt).total_seconds())
        if book.exchange_ts_ms is not None and book.exchange_ts_ms > 0:
            exch_delta_s = (dec_dt.timestamp() * 1000.0 - float(book.exchange_ts_ms)) / 1000.0
            if exch_delta_s < -5.0:
                return float("inf")
            age_s = max(age_s, max(0.0, exch_delta_s))
        return age_s

    def evaluate_live_tick(
        self,
        *,
        market_meta: dict[str, Any],
        book: OrderBookState,
        decision_utc: str,
        poll_latency_ms: float | None = None,
        settlement_context: dict[str, Any] | None = None,
        brti_ring: BrtiRingBuffer | None = None,
        is_book_event: bool = True,
    ) -> dict[str, Any]:
        """Run one causal evaluation tick, update PaperBroker on genuine fresh book arrivals, and return decision."""
        with self._cal_lock:
            return self._evaluate_live_tick_locked(
                market_meta=market_meta,
                book=book,
                decision_utc=decision_utc,
                poll_latency_ms=poll_latency_ms,
                settlement_context=settlement_context,
                brti_ring=brti_ring,
                is_book_event=is_book_event,
            )

    def _evaluate_live_tick_locked(
        self,
        *,
        market_meta: dict[str, Any],
        book: OrderBookState,
        decision_utc: str,
        poll_latency_ms: float | None = None,
        settlement_context: dict[str, Any] | None = None,
        brti_ring: BrtiRingBuffer | None = None,
        is_book_event: bool = True,
    ) -> dict[str, Any]:
        ticker = market_meta["ticker"]
        self.store.increment_counter("model_evaluations", 1)

        snap_book = book.immutable_copy()
        dec_dt = parse_utc(decision_utc)
        close_dt = parse_utc(market_meta.get("close_time"))
        assert dec_dt is not None and close_dt is not None
        seconds_to_close = (close_dt - dec_dt).total_seconds()
        is_ws_book = snap_book.source_mode == "ws_stream"
        book_age_s = self._effective_book_age_seconds(snap_book, dec_dt)
        book_fresh_for_exec = (not self.policy.require_brti_fair_value) or (
            is_ws_book and book_age_s <= self.policy.max_book_age_seconds
        )

        # Always expire stale orders at decision_utc; ONLY record book history and execute fills on real fresh L2 events!
        self.broker.expire_stale_orders(decision_utc)
        peaks = self._window_peak_bids.setdefault(ticker, [0.0, 0.0])
        hist = self._book_history.setdefault(ticker, [])
        if is_book_event:
            if snap_book.is_usable and not snap_book.crossed_book:
                yb = snap_book.bids_descending("yes")
                nb = snap_book.bids_descending("no")
                if yb:
                    peaks[0] = max(peaks[0], float(yb[0][0]))
                if nb:
                    peaks[1] = max(peaks[1], float(nb[0][0]))

            book_ts_str = snap_book.local_received_at_utc or decision_utc
            book_ts_dt = parse_utc(book_ts_str) or dec_dt
            sec_key = int(book_ts_dt.timestamp())
            if hist and self._book_history_last_sec.get(ticker) == sec_key:
                hist[-1] = (book_ts_str, snap_book)
            else:
                hist.append((book_ts_str, snap_book))
                self._book_history_last_sec[ticker] = sec_key
            if len(hist) > 600:
                self._book_history[ticker] = hist[-600:]
            if len(self._book_history) > 10:
                for old_t in list(self._book_history.keys())[:-5]:
                    if old_t != ticker:
                        self._book_history.pop(old_t, None)
                        self._book_history_last_sec.pop(old_t, None)
                        self._window_peak_bids.pop(old_t, None)

            if book_fresh_for_exec:
                self.broker.on_book_arrival(snap_book, book_ts_str)

        fv_info: dict[str, Any] | None = None
        if brti_ring is not None:
            ok_strike, strike_type_or_err, strike_val, round_digits = _extract_market_strike_and_digits(market_meta)
            if not ok_strike:
                fv_info = {"eligible_data": False, "reason": strike_type_or_err}
            else:
                fv_info = compute_settlement_fair_value(
                    ring=brti_ring,
                    decision_utc=decision_utc,
                    close_time_utc=str(market_meta["close_time"]),
                    floor_strike=strike_val,
                    strike_type=strike_type_or_err,
                    round_digits=round_digits,
                )

        recent_trades = self.store.get_recent_trades(ticker=ticker, limit=200)
        prior_settled = self.store.get_recent_settled_for_features(decision_utc, limit=20)
        features = PointInTimeFeatureBuilder.extract(
            market_meta=market_meta,
            current_book=snap_book,
            decision_utc=decision_utc,
            book_history=self._book_history[ticker],
            recent_trades=recent_trades,
            prior_settled_markets=prior_settled,
            contracts=self.policy.contracts,
            balance_precision=self.balance_precision,
            fee_multiplier=self.fee_multiplier,
            target_roi=self.policy.target_roi,
            brti_fair_value=fv_info,
        )
        brti_ctx = SettlementContextModel.evaluate(settlement_context)
        if fv_info is not None:
            brti_ctx = {**brti_ctx, "fair_value": fv_info}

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

            if not snap_book.is_usable or snap_book.crossed_book:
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

            side_bids = snap_book.bids_descending(open_ep.side)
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
            exit_limit_price: Decimal | None = None
            exit_min_net_per_c: Decimal | None = None
            min_arrival_sec = (self.broker.execution_latency_ms / 1000.0) + 0.5
            if self.policy.exit_mode == "fair_value_or_settle":
                if (
                    book_fresh_for_exec
                    and seconds_to_close > min_arrival_sec
                    and eval_res["fully_fillable"]
                    and fv_info is not None
                    and fv_info.get("eligible_data")
                    and fv_info.get("missing_locked_slots", 0) == 0
                ):
                    rem_liq = float(eval_res["remaining_liquidation_net_usd"])
                    open_q_f = float(open_ep.open_quantity)
                    net_bid_per_c = rem_liq / open_q_f if open_q_f > 0 else 0.0
                    p_hi = float(fv_info[f"p_{open_ep.side}_upper"])
                    min_req_net = p_hi + self.policy.fair_value_exit_margin
                    if net_bid_per_c > min_req_net:
                        eff_sell_prec = open_ep.balance_precision
                        eff_sell_mult = (
                            open_ep.fee_multiplier
                            if ep_meta.get("fee_terms_explicit")
                            else self.fee_multiplier
                        )
                        sell_quote = walk_book_to_sell(
                            side_bids,
                            open_ep.open_quantity,
                            precision=eff_sell_prec,
                            multiplier=eff_sell_mult,
                        )
                        if sell_quote.fully_fillable and sell_quote.worst_fill_price is not None:
                            exit_reason = "fair_value_overpriced_bid_exit"
                            exit_limit_price = sell_quote.worst_fill_price
                            exit_min_net_per_c = Decimal(str(p_hi)) + Decimal(str(self.policy.fair_value_exit_margin))
            else:
                if eval_res["target_met"]:
                    exit_reason = "mechanical_3pct_net_target"
                elif (
                    self.policy.loss_stop_net_roi is not None
                    and eval_res["fully_fillable"]
                    and net_ret <= self.policy.loss_stop_net_roi
                ):
                    exit_reason = "loss_budget_breached"
                elif (
                    held_seconds >= self.policy.max_hold_seconds
                    or (self.policy.close_buffer_seconds > 0 and seconds_to_close <= self.policy.close_buffer_seconds)
                ):
                    exit_reason = "time_deadline"
                elif open_ep.total_sold_qty > ZERO and ep_meta.get("pending_exit_reason"):
                    exit_reason = str(ep_meta["pending_exit_reason"])

            if exit_reason is not None and seconds_to_close > min_arrival_sec:
                self.broker.submit_order_intent(
                    intent_id=self._next_id("exit"),
                    episode_id=open_ep.episode_id,
                    ticker=ticker,
                    side=open_ep.side,
                    side_action="sell",
                    quantity=open_ep.open_quantity,
                    submitted_at_utc=decision_utc,
                    limit_price=exit_limit_price,
                    min_net_proceeds_per_contract=exit_min_net_per_c,
                    reason=exit_reason,
                    time_in_force=self.policy.time_in_force,
                    market_close_utc=market_meta.get("close_time"),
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
                    "skip_reason": "holding_for_settlement_or_overpriced_bid"
                    if self.policy.exit_mode == "fair_value_or_settle"
                    else "monitoring_open_episode",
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
        min_safe_close_s = max(
            float(self.policy.min_seconds_remaining_to_enter),
            (self.broker.execution_latency_ms / 1000.0) + 2.0,
        )

        if self.policy.experiment_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT and not self.policy.safety_gate_blocked:
            q_check = self._compute_qualification_status_locked()
            if q_check["harm_stop_triggered"]:
                self._latch_harm_stop_locked(f"harm_stop_{q_check['first_100_losses']}_losses_in_first_100")
                self._sync_experiment_registrations()

        skip_reason: str | None = None
        if self.policy.safety_gate_blocked:
            skip_reason = f"holding_cash_safety_gate ({self.policy.safety_gate_reason})"
        elif self.policy.require_brti_fair_value and not self._fee_multiplier_confirmed:
            skip_reason = "fee_multiplier_not_loaded"
        elif self.policy.require_brti_fair_value and not is_ws_book:
            skip_reason = "rest_fallback_book_ineligible_for_ws_only_policy"
        elif not snap_book.is_usable or snap_book.crossed_book:
            skip_reason = "unusable_or_crossed_book"
        elif poll_latency_ms is not None and poll_latency_ms > self.policy.stale_after_seconds * 1000.0:
            skip_reason = "slow_poll_stale_risk"
        elif self.policy.require_brti_fair_value and not book_fresh_for_exec:
            skip_reason = f"stale_orderbook_age ({book_age_s:.2f}s>{self.policy.max_book_age_seconds}s)"
        elif seconds_elapsed < self.policy.min_seconds_elapsed:
            skip_reason = f"waiting_for_late_window ({int(seconds_elapsed)}s<{int(self.policy.min_seconds_elapsed)}s)"
        elif seconds_to_close < min_safe_close_s:
            skip_reason = "insufficient_time_remaining_before_close_cutoff"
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
        elif self.policy.max_quote_vol_60s is not None and usable_books_60s < 2:
            skip_reason = "insufficient_1s_samples_for_quote_vol"
        elif self.policy.max_quote_vol_60s is not None and quote_vol_60s > self.policy.max_quote_vol_60s + 1e-9:
            skip_reason = f"quote_vol_60s_exceeds_calm_limit ({quote_vol_60s:.4f}>{self.policy.max_quote_vol_60s})"

        if skip_reason is None and self.policy.require_brti_fair_value:
            if fv_info is None or not fv_info.get("eligible_data"):
                skip_reason = f"brti_fair_value_unavailable ({(fv_info or {}).get('reason', 'missing_ring')})"
            elif self.policy.enforce_macro_blackout and fv_info.get("macro_blackout_active"):
                skip_reason = "scheduled_macro_release_blackout"
            elif not fv_info.get("jump_5s_coverage_ok", True):
                skip_reason = "missing_5s_brti_jump_shock_reference"
            elif not fv_info.get("avg60_verified", False) or int(fv_info.get("avg60_coverage_slots") or 0) < 60:
                skip_reason = f"unverified_brti_trailing_avg60 (cov={fv_info.get('avg60_coverage_slots', 0)}/60)"
            elif fv_info.get("jump_shock_detected"):
                skip_reason = "brti_jump_shock_circuit_breaker"
            elif fv_info.get("missing_locked_slots", 0) > 0:
                skip_reason = f"missing_locked_brti_slots ({fv_info['missing_locked_slots']})"
            elif not (
                self.policy.min_locked_settlement_ticks
                <= int(fv_info["locked_ticks_count"])
                <= self.policy.max_locked_settlement_ticks
            ):
                skip_reason = (
                    f"locked_ticks_outside_band ({fv_info['locked_ticks_count']} not in "
                    f"[{self.policy.min_locked_settlement_ticks},{self.policy.max_locked_settlement_ticks}])"
                )
            elif float(fv_info["abs_projected_gap_usd"]) < self.policy.min_projected_gap_usd:
                skip_reason = f"projected_gap_below_min (${fv_info['abs_projected_gap_usd']:.2f})"
            elif fv_info.get("required_flip_move_usd") is not None and float(fv_info["required_flip_move_usd"]) < self.policy.min_required_flip_move_usd:
                skip_reason = f"required_flip_move_below_min (${fv_info['required_flip_move_usd']:.2f})"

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

        best_candidate: dict[str, Any] | None = None
        structural_reject_reason: str | None = None
        reentry_reject_reason: str | None = None
        model_stage_reject_reason: str | None = None
        best_estimate_meta: dict[str, Any] | None = None
        side_reject_reasons: dict[str, str] = {}

        if self.policy.require_brti_fair_value and fv_info is not None:
            p_yes_lo_hint = float(fv_info.get("p_yes_lower") or 0.0)
            p_no_lo_hint = float(fv_info.get("p_no_lower") or 0.0)
            signed_gap_hint = float(fv_info.get("signed_clearance_yes_usd") or 0.0)
            no_favored = (p_no_lo_hint > p_yes_lo_hint) or (p_no_lo_hint == p_yes_lo_hint and signed_gap_hint < 0.0)
            has_clear_fv_favorite = (p_no_lo_hint != p_yes_lo_hint) or (signed_gap_hint != 0.0)
            candidate_sides = ("no", "yes") if no_favored else ("yes", "no")
        else:
            has_clear_fv_favorite = False
            candidate_sides = ("yes", "no")

        for side_key in candidate_sides:
            fr = features[f"friction_{side_key}"]
            if not fr["eligible_for_study_entry"]:
                reason_i = str(fr["ineligible_reasons"][0])
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            ask_dec = Decimal(fr["best_ask_dollars"])
            worst_fill_dec = Decimal(fr["entry_quote"]["worst_fill_price"])
            if self.policy.min_entry_ask is not None and ask_dec < self.policy.min_entry_ask:
                reason_i = f"entry_ask_outside_selective_band ({ask_dec}<{self.policy.min_entry_ask})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            if self.policy.max_entry_ask is not None and (
                ask_dec > self.policy.max_entry_ask or worst_fill_dec > self.policy.max_entry_ask
            ):
                reason_i = f"entry_worst_fill_above_cap ({worst_fill_dec}>{self.policy.max_entry_ask})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            spread_dec = Decimal(fr["spread_dollars"])
            if self.policy.max_spread_dollars is not None and spread_dec > self.policy.max_spread_dollars:
                reason_i = f"spread_exceeds_max ({spread_dec}>{self.policy.max_spread_dollars})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            top3_bid = float(features.get(f"top3_bid_depth_{side_key}") or 0.0)
            if self.policy.min_top3_bid_depth is not None and top3_bid < self.policy.min_top3_bid_depth:
                reason_i = f"top3_bid_depth_below_min ({int(top3_bid)}<{int(self.policy.min_top3_bid_depth)})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            sgn = 1.0 if side_key == "yes" else -1.0
            signed_d30 = float(features.get("quote_mid_delta_30s") or 0.0) * sgn
            if self.policy.min_signed_mid_delta_30s is not None and signed_d30 < self.policy.min_signed_mid_delta_30s - 1e-9:
                reason_i = f"adverse_30s_quote_drift ({signed_d30:.4f})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            dip_60 = float(features.get(f"dip_from_60s_high_{side_key}") or 0.0)
            if self.policy.max_dip_60s is not None and dip_60 > self.policy.max_dip_60s + 1e-9:
                reason_i = f"dip_from_60s_high_exceeds_max ({dip_60:.4f}>{self.policy.max_dip_60s})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue
            tracked_peak = peaks[0] if side_key == "yes" else peaks[1]
            peak_bid = max(tracked_peak, float(features.get(f"max_{side_key}_bid_window") or 0.0))
            if self.policy.max_prior_window_side_bid is not None and peak_bid >= self.policy.max_prior_window_side_bid:
                reason_i = f"falling_knife_from_peak_bid ({peak_bid:.4f}>={self.policy.max_prior_window_side_bid})"
                side_reject_reasons[side_key] = reason_i
                structural_reject_reason = structural_reject_reason or reason_i
                continue

            if self.policy.max_entry_drag is not None:
                if fr["immediate_liquidation_drag"] is None:
                    reason_i = "insufficient_bid_depth_for_immediate_exit"
                    side_reject_reasons[side_key] = reason_i
                    structural_reject_reason = structural_reject_reason or reason_i
                    continue
                drag = Decimal(fr["immediate_liquidation_drag"])
                if drag > self.policy.max_entry_drag:
                    reason_i = f"entry_drag_exceeds_max ({drag:.4f}>{self.policy.max_entry_drag})"
                    side_reject_reasons[side_key] = reason_i
                    structural_reject_reason = structural_reject_reason or reason_i
                    continue

            if ticker in self._last_exit_state and self.policy.allow_reentry:
                _, last_side, last_ask = self._last_exit_state[ticker]
                if side_key == last_side and last_ask is not None and fr["best_ask_dollars"] == last_ask:
                    reentry_reject_reason = "reentry_blocked_unchanged_signal"
                    side_reject_reasons[side_key] = reentry_reject_reason
                    continue

            if self.policy.require_brti_fair_value:
                assert fv_info is not None
                p_lo = float(fv_info[f"p_{side_key}_lower"])
                cost_per_c = float(Decimal(fr["committed_cash_C_usd"]) / self.policy.contracts)
                net_edge = p_lo - cost_per_c
                cand_meta = {
                    "side": side_key,
                    "n_unique_markets": 0,
                    "p_target": p_lo,
                    "p_target_wilson_lower": p_lo,
                    "conservative_ev": round(net_edge, 6),
                    "target_bid": "$1.00_settlement",
                    "entry_drag": fr["immediate_liquidation_drag"],
                }
                if (not has_clear_fv_favorite or side_key == candidate_sides[0]) and (
                    best_estimate_meta is None or cand_meta["conservative_ev"] > best_estimate_meta["conservative_ev"]
                ):
                    best_estimate_meta = cand_meta
                if net_edge < self.policy.min_fair_value_edge:
                    reason_i = (
                        f"insufficient_brti_fair_value_edge (p_lo={p_lo:.4f}-c={cost_per_c:.4f}={net_edge:.4f}<{self.policy.min_fair_value_edge})"
                    )
                    side_reject_reasons[side_key] = reason_i
                    model_stage_reject_reason = model_stage_reject_reason or reason_i
                    continue
                if best_candidate is None or net_edge > best_candidate["expected_net_return"]:
                    best_candidate = {
                        "side": side_key,
                        "friction": fr,
                        "expected_net_return": round(net_edge, 6),
                        "p_target": p_lo,
                        "p_target_wilson_lower": p_lo,
                        "max_net_cost_per_contract": Decimal(str(p_lo)) - Decimal(str(self.policy.min_fair_value_edge)),
                    }
                continue

            unseen_loss_default = float(self.policy.loss_stop_net_roi) if self.policy.loss_stop_net_roi is not None else -1.0
            est = self.path_model.predict(
                features=features,
                side=side_key,
                target_open_time_utc=market_meta.get("open_time"),
                confidence=self.policy.ev_confidence_level,
                default_unseen_loss_return=unseen_loss_default,
                target_roi=self.policy.target_roi,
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
                    "max_net_cost_per_contract": None,
                }

        if best_candidate is None:
            if (
                self.policy.require_brti_fair_value
                and has_clear_fv_favorite
                and candidate_sides[0] in side_reject_reasons
            ):
                reject_reason = side_reject_reasons[candidate_sides[0]]
            else:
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
        worst_fill_limit = Decimal(chosen_fr["entry_quote"]["worst_fill_price"])
        required_reserve = net_buy_cost(
            worst_fill_limit,
            self.policy.contracts,
            precision=self.balance_precision,
            multiplier=self.fee_multiplier,
        )
        if required_reserve > self.broker.available_cash_usd:
            return self._record_decision(
                {
                    "coordinator_version": COORDINATOR_VERSION,
                    "experiment_id": self.policy.experiment_id,
                    "ticker": ticker,
                    "decision_utc": decision_utc,
                    "action": "WAIT",
                    "side": chosen_side,
                    "skip_reason": f"insufficient_available_paper_cash (${self.broker.available_cash_usd}<${required_reserve})",
                    "p_target": best_candidate["p_target"],
                    "expected_net_return": best_candidate["expected_net_return"],
                    "brti_context": brti_ctx,
                }
            )

        ep_num = self._window_episode_counts.get(ticker, 0) + 1
        ep_id = f"{self.policy.experiment_id}:{ticker}:{self.instance_tag}:{ep_num}"

        entry_reason = (
            "coordinator_brti_fair_value_settlement_entry"
            if self.policy.require_brti_fair_value
            else "coordinator_calibrated_3pct_entry"
        )
        self.broker.submit_order_intent(
            intent_id=self._next_id("entry"),
            episode_id=ep_id,
            ticker=ticker,
            side=chosen_side,
            side_action="buy",
            quantity=self.policy.contracts,
            submitted_at_utc=decision_utc,
            limit_price=worst_fill_limit,
            max_net_cost_per_contract=best_candidate.get("max_net_cost_per_contract"),
            reason=entry_reason,
            time_in_force=self.policy.time_in_force,
            market_close_utc=market_meta.get("close_time"),
            spec_hash=self.cohort_spec_hash(),
        )
        # Advance per-window attempt counter ONLY after submit_order_intent commits durably!
        self._window_episode_counts[ticker] = ep_num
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
                "target_exit_price": chosen_fr["first_qualifying_grid_bid"] or "1.0000_settlement",
                "committed_cash_C_usd": chosen_fr["committed_cash_C_usd"],
                "loss_stop_net_roi": (
                    format(self.policy.loss_stop_net_roi, "f")
                    if self.policy.loss_stop_net_roi is not None
                    else "none_hold_to_settlement"
                ),
                "max_hold_seconds": self.policy.max_hold_seconds,
                "brti_context": brti_ctx,
            },
            force_persist=True,
        )

    def status_dict(self) -> dict[str, Any]:
        with self._cal_lock:
            pol = self.policy
            exp_id = pol.experiment_id
            c_hash = self.cohort_spec_hash()
            cal = dict(self.calibration_summary) if self.calibration_summary else None
            latest = self.latest_decision
            init_cash = format(self.broker.initial_cash_usd, "f")
            cash_bal = format(self.broker.cash_balance_usd, "f")
            res_cash = format(self.broker.reserved_cash_usd, "f")
            avail_cash = format(self.broker.available_cash_usd, "f")
            fwd_dt = parse_utc(self._cohort_forward_start_utc)
            open_eps = 0
            entry_attempts = 0
            filled_entries = 0
            unfilled_attempts = 0
            pending_entries = 0
            closed_eps_cnt = 0
            for ep_id, m in self.broker.episode_meta.items():
                if exp_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT:
                    if m.get("spec_hash") != c_hash:
                        continue
                    op_dt = parse_utc(str(m.get("opened_at_utc") or ""))
                    if op_dt is None or fwd_dt is None or op_dt < fwd_dt:
                        continue
                led = self.broker.episodes.get(ep_id)
                entry_attempts += 1
                bought = (led.total_bought_qty > ZERO) if led is not None else False
                has_open_qty = (led.open_quantity > ZERO) if led is not None else False
                if m.get("state") == "open" and has_open_qty:
                    open_eps += 1
                if bought:
                    filled_entries += 1
                    if m.get("state") == "closed":
                        closed_eps_cnt += 1
                elif m.get("state") == "cancelled_unfilled":
                    unfilled_attempts += 1
                else:
                    pending_entries += 1
            dec_tkr = str(latest.get("ticker") or "") if isinstance(latest, dict) else ""
            dec_tkr_state: dict[str, Any] | None = None
            if dec_tkr:
                t_open_pos = False
                t_pending_entry = False
                t_pending_exit = False
                t_last_ep_state: str | None = None
                t_last_ep_bought = False
                t_last_ep_exit_reason: str | None = None
                t_open_qty = ZERO
                t_sold_qty = ZERO
                t_pos_side: str | None = None
                t_last_sell_state: str | None = None
                t_last_sell_filled_qty = ZERO
                for ord_i in self.broker.orders.values():
                    if ord_i.ticker == dec_tkr:
                        if ord_i.side_action == "sell":
                            t_last_sell_state = str(ord_i.state)
                            t_last_sell_filled_qty = ord_i.filled_qty
                        if ord_i.is_active:
                            if ord_i.side_action == "buy":
                                t_pending_entry = True
                            elif ord_i.side_action == "sell":
                                t_pending_exit = True
                for ep_id, m in self.broker.episode_meta.items():
                    led = self.broker.episodes.get(ep_id)
                    if led is None or getattr(led, "ticker", None) != dec_tkr:
                        continue
                    if exp_id == EXP_BRTI_FAIR_VALUE_SETTLEMENT:
                        if m.get("spec_hash") != c_hash:
                            continue
                        op_dt = parse_utc(str(m.get("opened_at_utc") or ""))
                        if op_dt is None or fwd_dt is None or op_dt < fwd_dt:
                            continue
                    st_name = str(m.get("state") or "")
                    bought_q = led.total_bought_qty > ZERO
                    if st_name == "open" and led.open_quantity > ZERO:
                        t_open_pos = True
                    t_last_ep_state = st_name
                    t_last_ep_bought = bought_q
                    t_last_ep_exit_reason = str(m.get("exit_reason")) if m.get("exit_reason") else None
                    t_open_qty = led.open_quantity
                    t_sold_qty = led.total_sold_qty
                    t_pos_side = str(led.side) if getattr(led, "side", None) else t_pos_side
                dec_tkr_state = {
                    "ticker": dec_tkr,
                    "has_open_position": t_open_pos,
                    "has_pending_entry": t_pending_entry,
                    "has_pending_exit": t_pending_exit,
                    "last_episode_state": t_last_ep_state,
                    "last_episode_filled": t_last_ep_bought,
                    "last_episode_exit_reason": t_last_ep_exit_reason,
                    "open_quantity": format(t_open_qty, "f"),
                    "total_sold_quantity": format(t_sold_qty, "f"),
                    "position_side": t_pos_side,
                    "last_sell_order_state": t_last_sell_state,
                    "last_sell_filled_quantity": format(t_last_sell_filled_qty, "f"),
                }
            qual = self._compute_qualification_status_locked()

        return {
            "coordinator_version": COORDINATOR_VERSION,
            "experiment_id": exp_id,
            "policy": {
                "spec_hash": pol.spec_hash(),
                "cohort_spec_hash": c_hash,
                "exit_mode": pol.exit_mode,
                "time_in_force": pol.time_in_force,
                "contracts": format(pol.contracts, "f"),
                "target_roi": format(pol.target_roi, "f") if pol.target_roi is not None else "hold_to_settlement",
                "loss_stop_net_roi": (
                    format(pol.loss_stop_net_roi, "f") if pol.loss_stop_net_roi is not None else "none"
                ),
                "max_entry_drag": format(pol.max_entry_drag, "f") if pol.max_entry_drag is not None else "none",
                "max_hold_seconds": pol.max_hold_seconds,
                "close_buffer_seconds": pol.close_buffer_seconds,
                "min_historical_markets": pol.min_historical_markets,
                "allow_reentry": pol.allow_reentry,
                "min_entry_ask": format(pol.min_entry_ask, "f") if pol.min_entry_ask else None,
                "max_entry_ask": format(pol.max_entry_ask, "f") if pol.max_entry_ask else None,
                "max_quote_vol_60s": pol.max_quote_vol_60s,
                "require_brti_fair_value": pol.require_brti_fair_value,
                "min_locked_settlement_ticks": pol.min_locked_settlement_ticks,
                "max_locked_settlement_ticks": pol.max_locked_settlement_ticks,
                "min_fair_value_edge": pol.min_fair_value_edge,
                "max_harm_losses_first_100": pol.max_harm_losses_first_100,
                "safety_gate_blocked": pol.safety_gate_blocked,
                "safety_gate_reason": pol.safety_gate_reason,
            },
            "calibration": cal,
            "qualification_gate": qual,
            "paper_account": {
                "initial_cash_usd": init_cash,
                "cash_balance_usd": cash_bal,
                "reserved_cash_usd": res_cash,
                "available_cash_usd": avail_cash,
                "open_episodes_count": open_eps,
                "entry_attempts_count": entry_attempts,
                "filled_entries_count": filled_entries,
                "unfilled_attempts_count": unfilled_attempts,
                "pending_entries_count": pending_entries,
                "closed_episodes_count": closed_eps_cnt,
                "decision_ticker_state": dec_tkr_state,
            },
            "latest_decision": latest,
            "recent_decisions": self.store.get_recent_coordinator_decisions(limit=12),
            "recent_paper_episodes": self.store.get_recent_paper_episodes(limit=12),
        }
