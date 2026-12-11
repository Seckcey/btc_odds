"""Chronological walk-forward & holdout evaluation engine for Kalshi KXBTC15M L2 strategies."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Sequence

from .coordinator import (
    EXP_SINGLE_ENTRY,
    EXP_SUBPENNY_CALM_THETA,
)
from .economics import (
    DEFAULT_TAPERED_PRICE_RANGES,
    ONE,
    ZERO,
    is_realized_target_hit,
    minimum_exit_grid_bid,
    walk_book_to_buy,
    walk_book_to_sell,
)
from .features import compute_1s_resampled_quote_dynamics
from .models import wilson_lower_bound
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .replay import (
    _raw_files_signature,
    _utc_day_cluster_bootstrap,
    load_raw_l2_observations,
)
from .storage import (
    OperationalStore,
    is_terminal_settled_market_row,
    normalized_terminal_market_result,
)
from .time_utils import parse_utc, utc_iso

EXP_ALL_WINDOW_SUBPENNY = "exp_002_subpenny_calm_theta_all_window"
WALK_FORWARD_ENGINE_VERSION = "wf_v4"


@dataclass(frozen=True)
class WalkForwardPolicySpec:
    """Immutable specification of a causal L2 candidate policy for chronological walk-forward tests."""

    policy_id: str
    label: str
    contracts: Decimal = Decimal("100")
    target_roi: Decimal | None = Decimal("0.03")
    loss_stop_net_roi: Decimal | None = Decimal("-0.14")
    max_entry_drag: float = 0.095
    max_hold_seconds: int = 240
    close_buffer_seconds: int = 45
    min_seconds_elapsed: float = 0.0
    min_seconds_to_close: float = 120.0
    max_seconds_to_close: float | None = None
    min_ask: float | None = None
    max_ask: float | None = None
    max_spread: float | None = None
    min_top3_bid_depth: float | None = None
    max_vol_60s: float | None = None
    min_usable_books_60s: int = 0
    max_dip_60s: float | None = None
    min_signed_d30: float | None = None
    max_prior_side_bid: float | None = None


REGISTERED_WALK_FORWARD_POLICIES: tuple[WalkForwardPolicySpec, ...] = (
    WalkForwardPolicySpec(
        policy_id=EXP_SINGLE_ENTRY,
        label="Naive Tick-1 Baseline (All Prices)",
        loss_stop_net_roi=Decimal("-0.14"),
        max_entry_drag=0.095,
        max_hold_seconds=240,
        close_buffer_seconds=45,
        min_seconds_to_close=120.0,
    ),
    WalkForwardPolicySpec(
        policy_id=EXP_ALL_WINDOW_SUBPENNY,
        label="Sub-Penny Quiet Theta (3m–14m Window)",
        loss_stop_net_roi=Decimal("-0.20"),
        max_entry_drag=0.045,
        max_hold_seconds=300,
        close_buffer_seconds=15,
        min_seconds_elapsed=180.0,
        min_seconds_to_close=60.0,
        min_ask=0.905,
        max_ask=0.958,
        max_spread=0.008,
        min_top3_bid_depth=250.0,
        max_vol_60s=0.012,
        min_usable_books_60s=12,
        max_dip_60s=0.010,
        min_signed_d30=0.0,
        max_prior_side_bid=0.960,
    ),
    WalkForwardPolicySpec(
        policy_id=EXP_SUBPENNY_CALM_THETA,
        label="Sub-Penny Quiet Theta (Final 7m + Deep Book >=400)",
        loss_stop_net_roi=Decimal("-0.20"),
        max_entry_drag=0.045,
        max_hold_seconds=840,
        close_buffer_seconds=15,
        min_seconds_elapsed=480.0,
        min_seconds_to_close=60.0,
        max_seconds_to_close=420.0,
        min_ask=0.905,
        max_ask=0.958,
        max_spread=0.005,
        min_top3_bid_depth=400.0,
        max_vol_60s=0.012,
        min_usable_books_60s=12,
        max_dip_60s=0.010,
        min_signed_d30=0.0,
        max_prior_side_bid=0.960,
    ),
)

ZONE_DIAGNOSTIC_SPECS: tuple[WalkForwardPolicySpec, ...] = (
    WalkForwardPolicySpec(
        policy_id="zone_coinflip_045_065",
        label="$0.45–$0.65 Near-50/50 Zone (High Quadratic Fee Drag)",
        loss_stop_net_roi=Decimal("-0.14"),
        max_entry_drag=0.095,
        max_hold_seconds=240,
        close_buffer_seconds=45,
        min_seconds_elapsed=120.0,
        min_seconds_to_close=120.0,
        min_ask=0.450,
        max_ask=0.650,
        max_spread=0.010,
    ),
    WalkForwardPolicySpec(
        policy_id="zone_cent_fav_070_089",
        label="$0.70–$0.89 Cent-Grid Favorites (1c Tick Friction)",
        loss_stop_net_roi=Decimal("-0.16"),
        max_entry_drag=0.065,
        max_hold_seconds=240,
        close_buffer_seconds=30,
        min_seconds_elapsed=120.0,
        min_seconds_to_close=90.0,
        min_ask=0.700,
        max_ask=0.890,
        max_spread=0.010,
    ),
    WalkForwardPolicySpec(
        policy_id="zone_subpenny_unfiltered_0905_0958",
        label="$0.905–$0.958 Sub-Penny All Regimes (Including Whippy)",
        loss_stop_net_roi=Decimal("-0.20"),
        max_entry_drag=0.045,
        max_hold_seconds=300,
        close_buffer_seconds=15,
        min_seconds_elapsed=120.0,
        min_seconds_to_close=60.0,
        min_ask=0.905,
        max_ask=0.958,
        max_spread=0.010,
    ),
)


_WF_CACHE_LOCK = threading.RLock()


def _specs_digest(specs: Sequence[WalkForwardPolicySpec]) -> str:
    raw = "|".join(repr(s) for s in specs)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _atomic_write_json(path: Path, payload: dict[str, Any], *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}")
    serialized = json.dumps(payload, separators=(",", ":")) if compact else json.dumps(payload, indent=2)
    tmp.write_text(serialized, encoding="utf-8")
    os.replace(tmp, path)


def _side_entry_audit(
    book: OrderBookState,
    side: str,
    contracts: Decimal,
    price_ranges: Sequence[dict[str, str]] | None,
    fee_multiplier: Decimal = ONE,
    balance_precision: Decimal = Decimal("0.0001"),
    require_3pct_interior_bid: bool = True,
) -> dict[str, Any]:
    asks = book.asks_ascending(side)
    bids = book.bids_descending(side)
    if not asks or not bids:
        return {"eligible": False}
    best_ask = asks[0][0]
    best_bid = bids[0][0]
    if best_bid > best_ask:
        return {"eligible": False}
    eq = walk_book_to_buy(asks, contracts, precision=balance_precision, multiplier=fee_multiplier)
    xq = walk_book_to_sell(bids, contracts, precision=balance_precision, multiplier=fee_multiplier)
    if not eq.fully_fillable or not xq.fully_fillable or eq.net_cash_usd <= ZERO or eq.net_cash_usd >= contracts:
        return {"eligible": False}
    committed_c = eq.net_cash_usd
    reachable_3pct = False
    if contracts >= committed_c * Decimal("1.03"):
        target_bid = minimum_exit_grid_bid(
            committed_c,
            contracts,
            precision=balance_precision,
            multiplier=fee_multiplier,
            price_ranges=price_ranges or DEFAULT_TAPERED_PRICE_RANGES,
        )
        reachable_3pct = target_bid is not None
    if require_3pct_interior_bid and not reachable_3pct:
        return {"eligible": False}
    drag_dec = (committed_c - xq.net_cash_usd) / committed_c
    top3_bid = float(sum((sz for _, sz in bids[:3]), ZERO))
    return {
        "eligible": True,
        "reachable_3pct": reachable_3pct,
        "committed_c": committed_c,
        "best_ask": float(best_ask),
        "best_bid": float(best_bid),
        "worst_fill_ask": eq.worst_fill_price,
        "spread": float(best_ask - best_bid),
        "drag": float(drag_dec),
        "drag_dec": drag_dec,
        "top3_bid_depth": top3_bid,
    }


def build_causal_window_ticks(
    market_meta: dict[str, Any],
    snapshots: Sequence[tuple[str, OrderBookState]],
    contracts: Decimal = Decimal("100"),
    balance_precision: Decimal = Decimal("0.0001"),
) -> list[dict[str, Any]]:
    """Precompute O(N) strictly causal tick features for one 15-minute L2 window."""
    open_dt = parse_utc(market_meta.get("open_time"))
    close_dt = parse_utc(market_meta.get("close_time"))
    if open_dt is None or close_dt is None:
        return []
    price_ranges = market_meta.get("price_ranges")
    if price_ranges is None and market_meta.get("price_ranges_json"):
        try:
            price_ranges = json.loads(market_meta["price_ranges_json"])
        except Exception:
            price_ranges = None
    fee_mult = Decimal(str(market_meta.get("fee_multiplier") or "1"))

    resampled_30_dt: dict[int, tuple[datetime, float]] = {}
    resampled_60_dt: dict[int, tuple[datetime, float]] = {}
    max_yes_bid = 0.0
    max_no_bid = 0.0
    rows: list[dict[str, Any]] = []

    for snap_idx, (ts_utc, book) in enumerate(snapshots):
        if snap_idx > 0 and snap_idx % 100 == 0:
            time.sleep(0.001)
        ts_dt = parse_utc(ts_utc)
        if ts_dt is None or ts_dt >= close_dt:
            continue
        sec_elapsed = max(0.0, (ts_dt - open_dt).total_seconds())
        sec_to_close = (close_dt - ts_dt).total_seconds()
        clean = book.is_usable and not book.crossed_book

        yb = book.bids_descending("yes")
        ya = book.asks_ascending("yes")
        nb = book.bids_descending("no")
        mid_yes = float((yb[0][0] + ya[0][0]) / Decimal("2")) if (clean and yb and ya) else None

        sec_bucket = int(ts_dt.timestamp())
        if clean:
            if yb:
                max_yes_bid = max(max_yes_bid, float(yb[0][0]))
            if nb:
                max_no_bid = max(max_no_bid, float(nb[0][0]))
            if mid_yes is not None:
                resampled_30_dt[sec_bucket] = (ts_dt, mid_yes)
                resampled_60_dt[sec_bucket] = (ts_dt, mid_yes)

        cutoff_30 = ts_dt - timedelta(seconds=30)
        cutoff_60 = ts_dt - timedelta(seconds=60)
        for old_k in [k for k, (b_dt, _) in resampled_30_dt.items() if b_dt < cutoff_30]:
            del resampled_30_dt[old_k]
        for old_k in [k for k, (b_dt, _) in resampled_60_dt.items() if b_dt < cutoff_60]:
            del resampled_60_dt[old_k]

        resampled_30 = {k: v for k, (_, v) in resampled_30_dt.items()}
        resampled_60 = {k: v for k, (_, v) in resampled_60_dt.items()}
        dyn = compute_1s_resampled_quote_dynamics(
            resampled_60=resampled_60,
            resampled_30=resampled_30,
            mid_now=mid_yes,
        )
        delta_30 = float(dyn["quote_mid_delta_30s"])
        vol_60 = float(dyn["quote_mid_vol_60s"])
        dip_yes = float(dyn["dip_from_60s_high_yes"])
        dip_no = float(dyn["dip_from_60s_high_no"])
        usable_books_60s = int(dyn["usable_books_60s"])

        aud_yes = (
            _side_entry_audit(
                book,
                "yes",
                contracts,
                price_ranges,
                fee_multiplier=fee_mult,
                balance_precision=balance_precision,
                require_3pct_interior_bid=False,
            )
            if clean
            else {"eligible": False}
        )
        aud_no = (
            _side_entry_audit(
                book,
                "no",
                contracts,
                price_ranges,
                fee_multiplier=fee_mult,
                balance_precision=balance_precision,
                require_3pct_interior_bid=False,
            )
            if clean
            else {"eligible": False}
        )

        rows.append(
            {
                "ts_utc": ts_utc,
                "ts_dt": ts_dt,
                "book": book,
                "clean": clean,
                "sec_elapsed": round(sec_elapsed, 3),
                "sec_to_close": round(sec_to_close, 3),
                "usable_books_60s": usable_books_60s,
                "delta_30_yes": round(delta_30, 6),
                "vol_60": round(vol_60, 6),
                "dip_yes": round(dip_yes, 6),
                "dip_no": round(dip_no, 6),
                "max_yes_bid": round(max_yes_bid, 6),
                "max_no_bid": round(max_no_bid, 6),
                "yes": aud_yes,
                "no": aud_no,
            }
        )
    return rows


def _evaluate_spec_entry(spec: WalkForwardPolicySpec, row: dict[str, Any]) -> tuple[str, Decimal, dict[str, Any]] | None:
    if row["sec_elapsed"] < spec.min_seconds_elapsed:
        return None
    if row["sec_to_close"] < spec.min_seconds_to_close:
        return None
    if spec.max_seconds_to_close is not None and row["sec_to_close"] > spec.max_seconds_to_close:
        return None
    if spec.min_usable_books_60s > 0 and row["usable_books_60s"] < spec.min_usable_books_60s:
        return None
    if spec.max_vol_60s is not None and row["vol_60"] > spec.max_vol_60s + 1e-9:
        return None

    max_drag_dec = Decimal(str(spec.max_entry_drag))
    best: tuple[Decimal, str, Decimal, dict[str, Any]] | None = None
    for side in ("yes", "no"):
        s = row[side]
        if not s["eligible"]:
            continue
        if spec.target_roi == Decimal("0.03") and not s.get("reachable_3pct", True):
            continue
        if spec.target_roi is not None and spec.contracts < s["committed_c"] * (ONE + spec.target_roi):
            continue
        ask = s["best_ask"]
        if spec.min_ask is not None and ask < spec.min_ask - 1e-9:
            continue
        if spec.max_ask is not None and ask > spec.max_ask + 1e-9:
            continue
        if spec.max_spread is not None and s["spread"] > spec.max_spread + 1e-6:
            continue
        if spec.min_top3_bid_depth is not None and s["top3_bid_depth"] < spec.min_top3_bid_depth:
            continue
        if s["drag_dec"] > max_drag_dec:
            continue

        sgn = 1.0 if side == "yes" else -1.0
        d30 = row["delta_30_yes"] * sgn
        if spec.min_signed_d30 is not None and d30 < spec.min_signed_d30 - 1e-9:
            continue
        dip = row["dip_yes"] if side == "yes" else row["dip_no"]
        if spec.max_dip_60s is not None and dip > spec.max_dip_60s + 1e-9:
            continue
        peak = row["max_yes_bid"] if side == "yes" else row["max_no_bid"]
        if spec.max_prior_side_bid is not None and peak >= spec.max_prior_side_bid:
            continue

        if best is None or s["drag_dec"] < best[0]:
            best = (s["drag_dec"], side, s["worst_fill_ask"], s)

    if best is None:
        return None
    return (best[1], best[2], best[3])


def replay_spec_on_window(
    *,
    market_meta: dict[str, Any],
    tick_rows: Sequence[dict[str, Any]],
    spec: WalkForwardPolicySpec,
    latency_ms: int = 250,
    balance_precision: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """Run deterministic L2 PaperBroker execution for one WalkForwardPolicySpec on one settled window."""
    ticker = market_meta["ticker"]
    close_dt = parse_utc(market_meta.get("close_time"))
    norm_result = normalized_terminal_market_result(market_meta)
    if close_dt is None or norm_result is None or len(tick_rows) < 5:
        return {"ticker": ticker, "completed": False, "unfilled_entry": False}

    fee_mult = Decimal(str(market_meta.get("fee_multiplier") or "1"))
    close_utc_str = str(market_meta["close_time"])
    broker = PaperBroker(
        experiment_id=f"{spec.policy_id}_{latency_ms}ms",
        initial_cash_usd=Decimal("10000.0000"),
        execution_latency_ms=latency_ms,
        order_timeout_ms=max(4500, latency_ms * 3),
        depth_haircut_fraction=ONE,
        balance_precision=balance_precision,
        fee_multiplier=fee_mult,
        target_roi=spec.target_roi,
        persist_to_store=False,
    )
    ep_id = f"{spec.policy_id}:{latency_ms}:{ticker}"
    entered = False
    exit_attempts = 0
    last_exit_reason: str | None = None
    first_submitted_exit_reason: str | None = None
    target_triggered = False
    deadline_dt: datetime | None = None
    entry_bucket_key: list[str] | None = None

    for row in tick_rows:
        ts_utc = row["ts_utc"]
        ts_dt = row["ts_dt"]
        if ts_dt >= close_dt:
            broker.expire_stale_orders(ts_utc)
            continue
        book = row["book"]
        broker.on_book_arrival(book, ts_utc)
        ep = broker.episodes.get(ep_id)
        ep_meta = broker.episode_meta.get(ep_id)

        if not entered:
            if not row["clean"]:
                continue
            if ts_dt + timedelta(milliseconds=latency_ms) >= close_dt:
                continue
            chosen = _evaluate_spec_entry(spec, row)
            if chosen is not None:
                side_key, worst_ask, s_info = chosen
                broker.submit_order_intent(
                    intent_id=f"{ep_id}:entry",
                    episode_id=ep_id,
                    ticker=ticker,
                    side=side_key,
                    side_action="buy",
                    quantity=spec.contracts,
                    submitted_at_utc=ts_utc,
                    limit_price=worst_ask,
                    reason=spec.policy_id,
                    market_close_utc=close_utc_str,
                )
                entered = True
                deadline_dt = min(
                    ts_dt + timedelta(seconds=spec.max_hold_seconds),
                    close_dt - timedelta(seconds=spec.close_buffer_seconds),
                )
                if s_info["best_ask"] >= 0.905:
                    entry_bucket_key = [
                        "late_lt420" if row["sec_to_close"] <= 420.0 else "early_gt420",
                        "subpenny_0905_0958" if s_info["best_ask"] <= 0.9585 else "subpenny_gt0958",
                        "tight_le005" if s_info["spread"] <= 0.0051 else "wide_gt005",
                        "calm_le012" if row["vol_60"] <= 0.012 else "whippy_gt012",
                    ]
                else:
                    entry_bucket_key = ["early_600p", "center_045_060", "tight_le01", "flat"]
            continue

        if ep is not None and ep_meta is not None and ep_meta["state"] == "open" and ep.open_quantity > ZERO:
            if broker.active_orders_for_episode(ep_id) or not row["clean"]:
                continue
            side_bids = book.bids_descending(ep.side)
            if not side_bids:
                continue
            eval_res = ep.evaluate_liquidation(side_bids)
            net_ret = Decimal(eval_res["net_return"])
            exit_reason: str | None = None
            if eval_res["target_met"]:
                exit_reason = "target_3pct"
            elif (
                spec.loss_stop_net_roi is not None
                and eval_res["fully_fillable"]
                and net_ret <= spec.loss_stop_net_roi
            ):
                exit_reason = "loss_stop"
            elif deadline_dt is not None and ts_dt >= deadline_dt:
                exit_reason = "time_deadline"
            elif ep.total_sold_qty > ZERO and last_exit_reason is not None:
                exit_reason = last_exit_reason

            if exit_reason is not None and (ts_dt + timedelta(milliseconds=latency_ms)) < close_dt:
                exit_attempts += 1
                last_exit_reason = exit_reason
                if first_submitted_exit_reason is None:
                    first_submitted_exit_reason = exit_reason
                if exit_reason in ("target_3pct", "mechanical_3pct_net_target"):
                    target_triggered = True
                broker.submit_order_intent(
                    intent_id=f"{ep_id}:exit:{exit_attempts}",
                    episode_id=ep_id,
                    ticker=ticker,
                    side=ep.side,
                    side_action="sell",
                    quantity=ep.open_quantity,
                    submitted_at_utc=ts_utc,
                    reason=exit_reason,
                    market_close_utc=close_utc_str,
                )

    broker.settle_market(
        ticker,
        outcome_yes=(norm_result == "yes"),
        settled_at_utc=market_meta.get("settlement_ts") or market_meta["close_time"],
    )
    ep = broker.episodes.get(ep_id)
    ep_meta = broker.episode_meta.get(ep_id)
    if not entered or ep is None or ep_meta is None or ep.total_bought_qty == ZERO:
        return {"ticker": ticker, "completed": False, "unfilled_entry": entered}

    net_pnl = ep.realized_net_proceeds_usd - ep.committed_cash_usd
    net_ret = net_pnl / ep.committed_cash_usd
    return {
        "ticker": ticker,
        "completed": True,
        "unfilled_entry": False,
        "side": ep.side,
        "opened_at_utc": ep_meta["opened_at_utc"],
        "closed_at_utc": ep_meta["closed_at_utc"],
        "close_time_utc": market_meta["close_time"],
        "settlement_ts_utc": market_meta.get("settlement_ts") or market_meta["close_time"],
        "exit_reason": ep_meta["exit_reason"],
        "trigger_exit_reason": first_submitted_exit_reason or ep_meta["exit_reason"],
        "target_triggered": target_triggered,
        "target_hit": is_realized_target_hit(ep_meta["exit_reason"], net_ret, spec.target_roi),
        "committed_cash_usd": format(ep.committed_cash_usd, "f"),
        "net_pnl_usd": format(net_pnl, "f"),
        "total_fees_usd": format(ep.total_fees_usd, "f"),
        "net_return": format(net_ret, "f"),
        "bucket_key": entry_bucket_key,
    }


def _summarize_outcomes(
    outcomes: Sequence[dict[str, Any]],
    *,
    has_stop: bool = True,
    target_roi: Decimal | None = Decimal("0.03"),
) -> dict[str, Any]:
    comp = [o for o in outcomes if o.get("completed")]
    unfilled = sum(1 for o in outcomes if o.get("unfilled_entry"))
    n_c = len(comp)
    if n_c == 0:
        return {
            "markets": len(outcomes),
            "completed_trades": 0,
            "unfilled_entries": unfilled,
            "target_hits": 0,
            "target_triggers": 0,
            "loss_stops": 0,
            "time_deadlines": 0,
            "settlements": 0,
            "target_hit_rate": None,
            "realized_win_rate": None,
            "wilson_lower_95": None,
            "total_committed_cash_usd": "0.0000",
            "total_net_pnl_usd": "0.0000",
            "total_fees_usd": "0.0000",
            "mean_net_return": None,
            "worst_tail_return": None,
            "break_even_hit_rate": None,
            "utc_day_cluster_bootstrap": {"status": "no_trades"},
        }

    hits = [
        o
        for o in comp
        if is_realized_target_hit(o.get("exit_reason"), o["net_return"], target_roi)
    ]
    triggers = [
        o
        for o in comp
        if o.get("target_triggered")
        or o.get("trigger_exit_reason") in ("target_3pct", "mechanical_3pct_net_target")
        or o.get("exit_reason") in ("target_3pct", "mechanical_3pct_net_target")
    ]
    stops = [o for o in comp if o["exit_reason"] == "loss_stop"]
    touts = [o for o in comp if o["exit_reason"] == "time_deadline"]
    setts = [o for o in comp if o["exit_reason"] == "market_settlement"]

    tot_comm = sum((Decimal(o["committed_cash_usd"]) for o in comp), ZERO)
    tot_pnl = sum((Decimal(o["net_pnl_usd"]) for o in comp), ZERO)
    tot_fees = sum((Decimal(o["total_fees_usd"]) for o in comp), ZERO)
    rets = [float(o["net_return"]) for o in comp]

    wins_pos = [float(o["net_return"]) for o in comp if float(o["net_pnl_usd"]) > 0]
    losses_neg = [abs(float(o["net_return"])) for o in comp if float(o["net_pnl_usd"]) <= 0]
    avg_w = (sum(wins_pos) / len(wins_pos)) if wins_pos else 0.032
    avg_l = (sum(losses_neg) / len(losses_neg)) if losses_neg else (0.200 if has_stop else 1.000)
    be_rate = round(avg_l / (avg_w + avg_l), 4) if (avg_w + avg_l) > 0 else None
    win_count = len(wins_pos)

    return {
        "markets": len(outcomes),
        "completed_trades": n_c,
        "unfilled_entries": unfilled,
        "target_hits": len(hits),
        "target_triggers": len(triggers),
        "loss_stops": len(stops),
        "time_deadlines": len(touts),
        "settlements": len(setts),
        "target_hit_rate": round(len(hits) / n_c, 4),
        "realized_win_rate": round(win_count / n_c, 4),
        "wilson_lower_95": round(wilson_lower_bound(win_count, n_c) or 0.0, 4),
        "total_committed_cash_usd": f"{tot_comm:.4f}",
        "total_net_pnl_usd": f"{tot_pnl:.4f}",
        "total_fees_usd": f"{tot_fees:.4f}",
        "mean_net_return": round(sum(rets) / n_c, 6),
        "worst_tail_return": round(min(rets), 6),
        "break_even_hit_rate": be_rate,
        "utc_day_cluster_bootstrap": _utc_day_cluster_bootstrap(comp),
    }


def run_walk_forward_study(
    *,
    store: OperationalStore,
    raw_dir: Path,
    cache_dir: Path | None = None,
    min_trades_for_gate: int = 25,
    balance_precision: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """Evaluate chronological 60/20/20 splits across registered policies and compute shadow safety gate."""
    with _WF_CACHE_LOCK:
        return _run_walk_forward_study_unlocked(
            store=store,
            raw_dir=raw_dir,
            cache_dir=cache_dir,
            min_trades_for_gate=min_trades_for_gate,
            balance_precision=balance_precision,
        )


def _run_walk_forward_study_unlocked(
    *,
    store: OperationalStore,
    raw_dir: Path,
    cache_dir: Path | None = None,
    min_trades_for_gate: int = 25,
    balance_precision: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    observed = store.get_observed_market_tickers()
    settled_mkts: list[tuple[str, dict[str, Any], str]] = []
    for ticker in observed:
        mkt = store.get_market(ticker)
        if not is_terminal_settled_market_row(mkt):
            continue
        assert mkt is not None
        sig = _raw_files_signature(raw_dir, ticker)
        if not sig:
            continue
        fee_sig = str(mkt.get("fee_multiplier") or "1")
        close_sig = str(mkt.get("close_time") or "")
        pr_sig = json.dumps(mkt.get("price_ranges"), sort_keys=True) if mkt.get("price_ranges") else str(mkt.get("price_ranges_json") or "")
        settled_mkts.append((ticker, mkt, f"{sig}|fm={fee_sig}|ct={close_sig}|pr={pr_sig}|bp={balance_precision}"))

    settled_mkts.sort(
        key=lambda item: (
            parse_utc(item[1].get("open_time")) or datetime.min.replace(tzinfo=parse_utc("2026-01-01T00:00:00Z").tzinfo),  # type: ignore[union-attr]
            item[0],
        )
    )

    wf_cache: dict[str, Any] = {}
    cache_path = (cache_dir / "walk_forward_cache.json") if cache_dir else None
    summary_path = (cache_dir / "walk_forward_summary.json") if cache_dir else None
    if cache_path and cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                wf_cache = loaded
        except (OSError, ValueError):
            wf_cache = {}

    all_specs = REGISTERED_WALK_FORWARD_POLICIES + ZONE_DIAGNOSTIC_SPECS
    specs_hash = _specs_digest(all_specs)
    latencies = (250, 1500)
    cache_dirty = False
    valid_tickers: list[tuple[str, dict[str, Any], str]] = []

    uncached_wf = 0
    for ticker, mkt, raw_sig in settled_mkts:
        res_str = normalized_terminal_market_result(mkt) or ""
        settle_ts = mkt.get("settlement_ts") or ""
        base_key = f"{WALK_FORWARD_ENGINE_VERSION}:{specs_hash}|{ticker}|{res_str}|{settle_ts}|{raw_sig}"
        cached_entry = wf_cache.get(base_key)
        if cached_entry is None:
            if uncached_wf > 0:
                time.sleep(0.002)
            uncached_wf += 1
            snaps = load_raw_l2_observations(raw_dir, ticker)
            usable_n = sum(1 for _, b in snaps if b.is_usable)
            if usable_n < 5:
                wf_cache[base_key] = {"_ineligible": True}
                cache_dirty = True
                continue
            tick_rows = build_causal_window_ticks(mkt, snaps, balance_precision=balance_precision)
            per_spec: dict[str, Any] = {}
            for sp in all_specs:
                per_spec[sp.policy_id] = {}
                for lat in latencies:
                    if sp in ZONE_DIAGNOSTIC_SPECS and lat != 250:
                        continue
                    per_spec[sp.policy_id][f"{lat}ms"] = replay_spec_on_window(
                        market_meta=mkt,
                        tick_rows=tick_rows,
                        spec=sp,
                        latency_ms=lat,
                        balance_precision=balance_precision,
                    )
            cached_entry = {"outcomes": per_spec}
            wf_cache[base_key] = cached_entry
            cache_dirty = True
        if cached_entry.get("_ineligible"):
            continue
        valid_tickers.append((ticker, mkt, base_key))

    n_total = len(valid_tickers)
    n_train = int(n_total * 0.60)
    n_val = int(n_total * 0.80) - n_train
    train_slice = valid_tickers[:n_train]
    val_slice = valid_tickers[n_train : n_train + n_val]
    holdout_slice = valid_tickers[n_train + n_val :]
    oos_slice = val_slice + holdout_slice

    def _split_meta(items: Sequence[tuple[str, dict[str, Any], str]]) -> dict[str, Any]:
        if not items:
            return {"count": 0, "first_open_utc": None, "last_close_utc": None}
        return {
            "count": len(items),
            "first_open_utc": items[0][1].get("open_time"),
            "last_close_utc": items[-1][1].get("close_time"),
        }

    splits_info = {
        "train": _split_meta(train_slice),
        "val": _split_meta(val_slice),
        "holdout": _split_meta(holdout_slice),
        "oos_combined": _split_meta(oos_slice),
    }

    named_slices = (
        ("train", train_slice),
        ("val", val_slice),
        ("holdout", holdout_slice),
        ("oos_combined", oos_slice),
        ("all", valid_tickers),
    )

    policies_out: dict[str, Any] = {}
    for sp in REGISTERED_WALK_FORWARD_POLICIES:
        sp_dict: dict[str, Any] = {"label": sp.label}
        for s_name, s_items in named_slices:
            sp_dict[s_name] = {}
            for lat in latencies:
                lat_key = f"{lat}ms"
                outs = [wf_cache[bkey]["outcomes"][sp.policy_id][lat_key] for _, _, bkey in s_items]
                sp_dict[s_name][lat_key] = _summarize_outcomes(
                    outs,
                    has_stop=(sp.loss_stop_net_roi is not None),
                    target_roi=sp.target_roi,
                )
        policies_out[sp.policy_id] = sp_dict

    zone_diag_out: list[dict[str, Any]] = []
    for zsp in ZONE_DIAGNOSTIC_SPECS + (REGISTERED_WALK_FORWARD_POLICIES[-1],):
        outs_all = [wf_cache[bkey]["outcomes"][zsp.policy_id]["250ms"] for _, _, bkey in valid_tickers]
        zone_diag_out.append(
            {
                "zone_id": zsp.policy_id,
                "label": zsp.label,
                "summary_250ms": _summarize_outcomes(
                    outs_all,
                    has_stop=(zsp.loss_stop_net_roi is not None),
                    target_roi=zsp.target_roi,
                ),
            }
        )

    # Extract causal MatchedPathTableModel analogue records from selective + all-window sub-penny runs
    analogue_records: list[dict[str, Any]] = []
    for _, _, bkey in valid_tickers:
        sel_out = wf_cache[bkey]["outcomes"][EXP_SUBPENNY_CALM_THETA]["250ms"]
        if sel_out.get("completed") and sel_out.get("bucket_key"):
            analogue_records.append(
                {
                    "ticker": sel_out["ticker"],
                    "close_time_utc": sel_out["close_time_utc"],
                    "settlement_ts_utc": sel_out.get("settlement_ts_utc"),
                    "closed_at_utc": sel_out.get("closed_at_utc"),
                    "bucket_key": tuple(sel_out["bucket_key"]),
                    "exit_reason": sel_out["exit_reason"],
                    "net_return": float(sel_out["net_return"]),
                }
            )

    # Compute Live Shadow Activation Safety Gate
    sel_train = policies_out[EXP_SUBPENNY_CALM_THETA]["train"]["250ms"]
    sel_oos = policies_out[EXP_SUBPENNY_CALM_THETA]["oos_combined"]["250ms"]
    sel_holdout = policies_out[EXP_SUBPENNY_CALM_THETA]["holdout"]["250ms"]
    sel_all = policies_out[EXP_SUBPENNY_CALM_THETA]["all"]["250ms"]

    total_trades = int(sel_all["completed_trades"])
    holdout_trades = int(sel_holdout["completed_trades"])
    train_pnl = float(sel_train["total_net_pnl_usd"])
    oos_pnl = float(sel_oos["total_net_pnl_usd"])
    holdout_pnl = float(sel_holdout["total_net_pnl_usd"])

    gate_passed = (
        total_trades >= min_trades_for_gate
        and holdout_trades >= 1
        and train_pnl > 0.0
        and oos_pnl > 0.0
        and holdout_pnl >= 0.0
    )
    if total_trades < min_trades_for_gate:
        gate_reason = f"insufficient_total_selective_trades ({total_trades}/{min_trades_for_gate})"
    elif holdout_trades < 1:
        gate_reason = "no_holdout_trades_executed"
    elif train_pnl <= 0.0:
        gate_reason = f"non_positive_train_net_pnl ({train_pnl:.2f})"
    elif oos_pnl <= 0.0:
        gate_reason = f"non_positive_oos_net_pnl ({oos_pnl:.2f})"
    elif holdout_pnl < 0.0:
        gate_reason = f"negative_holdout_net_pnl ({holdout_pnl:.2f})"
    else:
        gate_reason = "passed_chronological_train_oos_and_holdout_gates"

    gate_info = {
        "passed": gate_passed,
        "candidate_policy_id": EXP_SUBPENNY_CALM_THETA,
        "reason": gate_reason,
        "min_trades_required": min_trades_for_gate,
        "total_completed_trades": total_trades,
        "train_net_pnl_usd": sel_train["total_net_pnl_usd"],
        "oos_net_pnl_usd": sel_oos["total_net_pnl_usd"],
        "holdout_net_pnl_usd": sel_holdout["total_net_pnl_usd"],
        "oos_hit_rate": sel_oos["target_hit_rate"],
        "all_hit_rate": sel_all["target_hit_rate"],
        "break_even_hit_rate": sel_all["break_even_hit_rate"],
    }

    public_summary = {
        "generated_at_utc": utc_iso(),
        "engine_version": WALK_FORWARD_ENGINE_VERSION,
        "balance_precision": str(balance_precision),
        "minute_candles_excluded": True,
        "total_settled_l2_markets": n_total,
        "do_nothing_control": {"net_pnl_usd": "0.0000", "fees_usd": "0.0000"},
        "splits": splits_info,
        "shadow_activation_gate": gate_info,
        "policies": policies_out,
        "zone_diagnostics": zone_diag_out,
    }

    if cache_path and summary_path:
        if cache_dirty or not cache_path.exists():
            _atomic_write_json(cache_path, wf_cache, compact=True)
        _atomic_write_json(summary_path, public_summary)

    return {**public_summary, "analogue_records": analogue_records}


def get_cached_or_run_walk_forward(
    *,
    store: OperationalStore,
    raw_dir: Path,
    cache_dir: Path,
    max_age_seconds: float = 600.0,
    balance_precision: Decimal = Decimal("0.0001"),
    allow_compute: bool = True,
) -> dict[str, Any]:
    """Serve cached walk_forward_summary.json instantaneously when fresh; otherwise compute incrementally."""
    summary_path = cache_dir / "walk_forward_summary.json"
    if not allow_compute:
        if summary_path.exists():
            try:
                cached = json.loads(summary_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict):
                    gen_dt = parse_utc(cached.get("generated_at_utc"))
                    now_dt = parse_utc(utc_iso())
                    is_fresh = (
                        gen_dt is not None
                        and now_dt is not None
                        and cached.get("engine_version") == WALK_FORWARD_ENGINE_VERSION
                        and str(cached.get("balance_precision")) == str(balance_precision)
                        and (now_dt - gen_dt).total_seconds() <= max_age_seconds
                    )
                    return cached if is_fresh else {**cached, "stale": True}
            except (OSError, ValueError):
                pass
        if int(store.get_counters().get("distinct_markets_observed", 0)) <= 10:
            if _WF_CACHE_LOCK.acquire(blocking=False):
                try:
                    res = run_walk_forward_study(
                        store=store,
                        raw_dir=raw_dir,
                        cache_dir=cache_dir,
                        balance_precision=balance_precision,
                    )
                    res.pop("analogue_records", None)
                    return res
                finally:
                    _WF_CACHE_LOCK.release()
        return {
            "generated_at_utc": utc_iso(),
            "engine_version": WALK_FORWARD_ENGINE_VERSION,
            "balance_precision": str(balance_precision),
            "minute_candles_excluded": True,
            "total_settled_l2_markets": 0,
            "do_nothing_control": {"net_pnl_usd": "0.0000", "fees_usd": "0.0000"},
            "splits": {},
            "shadow_activation_gate": {
                "passed": False,
                "candidate_policy_id": EXP_SUBPENNY_CALM_THETA,
                "reason": "warming_up_background_calibration",
                "min_trades_required": 25,
                "total_completed_trades": 0,
            },
            "policies": {},
            "zone_diagnostics": [],
            "warming_up": True,
        }
    with _WF_CACHE_LOCK:
        if summary_path.exists():
            try:
                cached = json.loads(summary_path.read_text(encoding="utf-8"))
                gen_dt = parse_utc(cached.get("generated_at_utc"))
                if (
                    gen_dt is not None
                    and cached.get("engine_version") == WALK_FORWARD_ENGINE_VERSION
                    and str(cached.get("balance_precision")) == str(balance_precision)
                ):
                    now_dt = parse_utc(utc_iso())
                    if now_dt is not None and (now_dt - gen_dt).total_seconds() <= max_age_seconds:
                        return cached
            except (OSError, ValueError):
                pass
        res = run_walk_forward_study(
            store=store,
            raw_dir=raw_dir,
            cache_dir=cache_dir,
            balance_precision=balance_precision,
        )
        res.pop("analogue_records", None)
        return res
