"""Deterministic first-passage replay over recorded L2 order-book ladders (never candles)."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import gzip
import json
import os
from pathlib import Path
import random
import secrets
import threading
import time
from typing import Any, Sequence

from .analytics import verify_or_promote_parquet_partition
from .economics import ONE, ZERO, audit_entry_friction, is_realized_target_hit
from .features import PointInTimeFeatureBuilder
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import (
    OperationalStore,
    _safe_segment,
    is_terminal_settled_market_row,
    normalized_terminal_market_result,
)
from .time_utils import parse_utc, utc_iso


def assert_not_candle_dataset(records: Sequence[dict[str, Any]]) -> None:
    """Reject descriptive minute candles from being used to certify executable replay fills."""
    for rec in records:
        if rec.get("executable_certifiable") == 0 or "yes_bid_close" in rec or "end_period_ts" in rec:
            raise ValueError(
                "Minute candles are descriptive only and cannot certify executable replay fills"
            )


def load_raw_l2_observations(raw_dir: Path, ticker: str) -> list[tuple[str, OrderBookState]]:
    """Load chronological committed raw L2 OrderBookState snapshots for one ticker (.jsonl and .jsonl.gz only)."""
    safe = _safe_segment(ticker)
    paths = [
        p
        for p in sorted(raw_dir.glob(f"date=*/market={safe}/orderbook_rest.jsonl*"))
        if p.name.endswith((".jsonl", ".jsonl.gz"))
    ]
    seen_ts: set[str] = set()
    parsed: list[tuple[Any, str, OrderBookState]] = []

    for path in paths:
        for _attempt in range(2):
            if not path.exists():
                gz_alt = path.with_name(path.name + ".gz") if path.name.endswith(".jsonl") else None
                if gz_alt is not None and gz_alt.exists():
                    path = gz_alt
                else:
                    break
            opener = gzip.open if path.name.endswith(".gz") else Path.open
            try:
                with opener(path, "rt", encoding="utf-8") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        rec = json.loads(line)
                        data = rec.get("data")
                        recv_utc = rec.get("received_at_utc")
                        if not isinstance(data, dict) or not recv_utc or recv_utc in seen_ts:
                            continue
                        dt = parse_utc(recv_utc)
                        if dt is None:
                            continue
                        seen_ts.add(recv_utc)
                        book = OrderBookState.from_rest_payload(ticker, data, received_at_utc=recv_utc)
                        parsed.append((dt, recv_utc, book))
                break
            except FileNotFoundError:
                continue

    parsed.sort(key=lambda item: item[0])
    return [(ts, book) for _, ts, book in parsed]


@dataclass(frozen=True)
class ReplayProtocol:
    """Registered baseline protocol parameters audited against the stop-loss trap."""

    name: str
    contracts: Decimal = Decimal("100")
    target_roi: Decimal | None = Decimal("0.03")
    loss_stop_net_roi: Decimal | None = Decimal("-0.14")
    max_hold_seconds: int = 240
    close_buffer_seconds: int = 45
    max_entry_drag: Decimal = Decimal("0.095")
    min_seconds_remaining_to_enter: int = 120
    execution_latency_ms: int = 250
    depth_haircut_fraction: Decimal = ONE

    def __post_init__(self) -> None:
        if self.loss_stop_net_roi is not None:
            if self.loss_stop_net_roi >= ZERO:
                raise ValueError("loss_stop_net_roi must be negative")
            if self.max_entry_drag >= abs(self.loss_stop_net_roi) - Decimal("0.01"):
                raise ValueError(
                    f"Invalid protocol {self.name}: max_entry_drag ({self.max_entry_drag}) leaves <1% buffer "
                    f"before loss_stop_net_roi ({self.loss_stop_net_roi}) (stop-loss trap)"
                )


DEFAULT_REPLAY_PROTOCOLS: tuple[ReplayProtocol, ...] = (
    ReplayProtocol(name="baseline_250ms_full_depth", execution_latency_ms=250, depth_haircut_fraction=ONE),
    ReplayProtocol(name="stress_1500ms_latency", execution_latency_ms=1500, depth_haircut_fraction=ONE),
    ReplayProtocol(
        name="stress_2500ms_50pct_depth",
        execution_latency_ms=2500,
        depth_haircut_fraction=Decimal("0.50"),
    ),
)


def _utc_day_cluster_bootstrap(
    trades: Sequence[dict[str, Any]],
    *,
    replicates: int = 1000,
    seed: int = 20261201,
) -> dict[str, Any]:
    by_day: dict[str, list[float]] = {}
    for tr in trades:
        day = str(tr["opened_at_utc"])[:10]
        by_day.setdefault(day, []).append(float(tr["net_return"]))
    if len(by_day) < 2:
        return {
            "status": "insufficient_days_for_cluster_ci",
            "distinct_utc_days": len(by_day),
            "note": "Need >= 2 distinct UTC days with completed trades for cluster bootstrap CIs.",
        }
    days = sorted(by_day.keys())
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(replicates):
        sampled = [rng.choice(days) for _ in days]
        vals = [v for d in sampled for v in by_day[d]]
        means.append(sum(vals) / len(vals))
    means.sort()
    lo = means[int(0.025 * len(means))]
    hi = means[int(0.975 * len(means))]
    return {
        "status": "ok",
        "distinct_utc_days": len(days),
        "replicates": replicates,
        "mean_return_ci_95": [round(lo, 6), round(hi, 6)],
    }


def replay_market_window(
    *,
    market_meta: dict[str, Any],
    snapshots: Sequence[tuple[str, OrderBookState]],
    protocol: ReplayProtocol,
    trades_for_market: Sequence[dict[str, Any]] = (),
    prior_settled_markets: Sequence[dict[str, Any]] = (),
    balance_precision: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """Deterministically replay a single settled market under one registered ReplayProtocol."""
    ticker = market_meta["ticker"]
    close_dt = parse_utc(market_meta.get("close_time"))
    norm_result = normalized_terminal_market_result(market_meta)
    if close_dt is None or norm_result is None:
        return {"ticker": ticker, "eligible": False, "skip_reason": "market_not_settled"}

    usable_count = sum(1 for _, b in snapshots if b.is_usable)
    if usable_count < 5:
        return {"ticker": ticker, "eligible": False, "skip_reason": "insufficient_l2_snapshots"}

    fee_mult = Decimal(str(market_meta.get("fee_multiplier") or "1"))
    close_utc_str = str(market_meta["close_time"])
    broker = PaperBroker(
        experiment_id=f"replay_{protocol.name}",
        initial_cash_usd=Decimal("10000.0000"),
        execution_latency_ms=protocol.execution_latency_ms,
        order_timeout_ms=max(3000, protocol.execution_latency_ms * 3),
        depth_haircut_fraction=protocol.depth_haircut_fraction,
        balance_precision=balance_precision,
        fee_multiplier=fee_mult,
        target_roi=protocol.target_roi,
        persist_to_store=False,
    )

    episode_id = f"{protocol.name}:{ticker}"
    entered = False
    exit_attempts = 0
    last_exit_reason: str | None = None
    first_submitted_exit_reason: str | None = None
    target_triggered = False
    entry_dt = None
    deadline_dt = None
    entry_features = None
    candidate_evaluations = 0
    best_seen_skip_reasons: list[str] = []

    parsed_trades: list[tuple[datetime, dict[str, Any]]] = []
    for t in trades_for_market:
        tdt = parse_utc(t.get("received_at_utc") or t.get("created_time"))
        if tdt is not None:
            parsed_trades.append((tdt, t))
    parsed_trades.sort(key=lambda item: item[0])
    trade_dts = [item[0] for item in parsed_trades]
    trailing_snaps: deque[tuple[str, OrderBookState]] = deque(maxlen=120)

    for snap_idx, (ts_utc, book) in enumerate(snapshots):
        if snap_idx > 0 and snap_idx % 100 == 0:
            time.sleep(0.001)
        ts_dt = parse_utc(ts_utc)
        assert ts_dt is not None
        if ts_dt >= close_dt:
            broker.expire_stale_orders(ts_utc)
            continue
        trailing_snaps.append((ts_utc, book))
        broker.on_book_arrival(book, ts_utc)

        ep = broker.episodes.get(episode_id)
        ep_meta = broker.episode_meta.get(episode_id)

        if not entered:
            sec_to_close = (close_dt - ts_dt).total_seconds()
            if sec_to_close < protocol.min_seconds_remaining_to_enter or not book.is_usable or book.crossed_book:
                continue
            candidate_evaluations += 1
            t_lo = bisect_left(trade_dts, ts_dt - timedelta(seconds=31))
            t_hi = bisect_right(trade_dts, ts_dt)
            window_trades = [item[1] for item in parsed_trades[t_lo:t_hi]]
            feat = PointInTimeFeatureBuilder.extract(
                market_meta=market_meta,
                current_book=book,
                decision_utc=ts_utc,
                book_history=tuple(trailing_snaps),
                recent_trades=window_trades,
                prior_settled_markets=prior_settled_markets,
                contracts=protocol.contracts,
                balance_precision=balance_precision,
                fee_multiplier=fee_mult,
                target_roi=protocol.target_roi,
            )
            # Pick the eligible side with lowest immediate liquidation drag (conservative baseline)
            candidates = []
            for side_key in ("yes", "no"):
                fr = feat[f"friction_{side_key}"]
                if not fr["eligible_for_study_entry"]:
                    best_seen_skip_reasons = fr["ineligible_reasons"]
                    continue
                drag = Decimal(fr["immediate_liquidation_drag"])
                if drag <= protocol.max_entry_drag:
                    candidates.append((drag, side_key, fr))
                else:
                    best_seen_skip_reasons = [f"entry_drag_{drag:.4f}_exceeds_{protocol.max_entry_drag}"]

            if candidates:
                candidates.sort(key=lambda item: item[0])
                _, chosen_side, chosen_fr = candidates[0]
                if ts_dt + timedelta(milliseconds=protocol.execution_latency_ms) >= close_dt:
                    continue
                broker.submit_order_intent(
                    intent_id=f"{episode_id}:entry",
                    episode_id=episode_id,
                    ticker=ticker,
                    side=chosen_side,
                    side_action="buy",
                    quantity=protocol.contracts,
                    submitted_at_utc=ts_utc,
                    limit_price=chosen_fr["entry_quote"]["worst_fill_price"],
                    reason="replay_first_eligible_window_entry",
                    market_close_utc=close_utc_str,
                )
                entered = True
                entry_dt = ts_dt
                entry_features = feat
                max_hold_deadline = ts_dt + timedelta(seconds=protocol.max_hold_seconds)
                close_deadline = close_dt - timedelta(seconds=protocol.close_buffer_seconds)
                deadline_dt = min(max_hold_deadline, close_deadline)
            continue

        # Manage open or filling position
        if ep is not None and ep_meta is not None and ep_meta["state"] == "open" and ep.open_quantity > ZERO:
            if broker.active_orders_for_episode(episode_id):
                continue
            if not book.is_usable or book.crossed_book:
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
                protocol.loss_stop_net_roi is not None
                and eval_res["fully_fillable"]
                and net_ret <= protocol.loss_stop_net_roi
            ):
                exit_reason = "loss_stop"
            elif deadline_dt is not None and ts_dt >= deadline_dt:
                exit_reason = "time_deadline"
            elif ep.total_sold_qty > ZERO and last_exit_reason is not None:
                exit_reason = last_exit_reason

            if exit_reason is not None and (ts_dt + timedelta(milliseconds=protocol.execution_latency_ms)) < close_dt:
                exit_attempts += 1
                last_exit_reason = exit_reason
                if first_submitted_exit_reason is None:
                    first_submitted_exit_reason = exit_reason
                if exit_reason == "target_3pct":
                    target_triggered = True
                broker.submit_order_intent(
                    intent_id=f"{episode_id}:exit:{exit_attempts}",
                    episode_id=episode_id,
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

    ep = broker.episodes.get(episode_id)
    ep_meta = broker.episode_meta.get(episode_id)
    if not entered or ep is None or ep_meta is None or ep.total_bought_qty == ZERO:
        return {
            "ticker": ticker,
            "eligible": entered,
            "completed": False,
            "unfilled_entry": entered,
            "candidate_evaluations": candidate_evaluations,
            "skip_reason": (
                "entry_unfilled_after_latency" if entered else (best_seen_skip_reasons[0] if best_seen_skip_reasons else "no_eligible_entry")
            ),
        }

    net_pnl = ep.realized_net_proceeds_usd - ep.committed_cash_usd
    net_ret = net_pnl / ep.committed_cash_usd
    return {
        "ticker": ticker,
        "eligible": True,
        "completed": True,
        "unfilled_entry": False,
        "candidate_evaluations": candidate_evaluations,
        "side": ep.side,
        "opened_at_utc": ep_meta["opened_at_utc"],
        "closed_at_utc": ep_meta["closed_at_utc"],
        "exit_reason": ep_meta["exit_reason"],
        "trigger_exit_reason": first_submitted_exit_reason or ep_meta["exit_reason"],
        "target_triggered": target_triggered,
        "target_hit": is_realized_target_hit(ep_meta["exit_reason"], net_ret, protocol.target_roi),
        "committed_cash_usd": format(ep.committed_cash_usd, "f"),
        "realized_net_proceeds_usd": format(ep.realized_net_proceeds_usd, "f"),
        "net_pnl_usd": format(net_pnl, "f"),
        "total_fees_usd": format(ep.total_fees_usd, "f"),
        "net_return": format(net_ret, "f"),
        "filled_contracts": format(ep.total_bought_qty, "f"),
        "entry_spread": entry_features[f"spread_{ep.side}"] if entry_features else None,
    }


def summarize_replay_outcomes(protocol: ReplayProtocol, outcomes: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate market-level replay outcomes into an auditable summary with stress metrics."""
    completed = [o for o in outcomes if o.get("completed")]
    unfilled = sum(1 for o in outcomes if o.get("unfilled_entry"))
    total_evals = sum(int(o.get("candidate_evaluations", 0)) for o in outcomes)

    target_triggers = [
        o
        for o in completed
        if o.get("target_triggered")
        or o.get("trigger_exit_reason") == "target_3pct"
        or o.get("exit_reason") == "target_3pct"
    ]
    target_hits = [
        o
        for o in completed
        if is_realized_target_hit(o.get("exit_reason"), o["net_return"], protocol.target_roi)
    ]
    loss_stops = [o for o in completed if o["exit_reason"] == "loss_stop"]
    timeouts = [o for o in completed if o["exit_reason"] == "time_deadline"]
    settlements = [o for o in completed if o["exit_reason"] == "market_settlement"]

    pnls = [Decimal(o["net_pnl_usd"]) for o in completed]
    rets = [Decimal(o["net_return"]) for o in completed]
    committed = sum((Decimal(o["committed_cash_usd"]) for o in completed), ZERO)
    fees = sum((Decimal(o["total_fees_usd"]) for o in completed), ZERO)
    total_pnl = sum(pnls, ZERO)

    # Equity curve drawdown
    cum = ZERO
    peak = ZERO
    max_dd = ZERO
    for p in pnls:
        cum += p
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd

    win_rets = [Decimal(o["net_return"]) for o in completed if Decimal(o["net_pnl_usd"]) > ZERO]
    loss_rets = [Decimal(o["net_return"]) for o in completed if Decimal(o["net_pnl_usd"]) <= ZERO]

    n_comp = len(completed)
    return {
        "protocol": protocol.name,
        "parameters": {
            "contracts": format(protocol.contracts, "f"),
            "target_roi": format(protocol.target_roi, "f") if protocol.target_roi is not None else None,
            "loss_stop_net_roi": format(protocol.loss_stop_net_roi, "f") if protocol.loss_stop_net_roi is not None else None,
            "max_hold_seconds": protocol.max_hold_seconds,
            "close_buffer_seconds": protocol.close_buffer_seconds,
            "max_entry_drag": format(protocol.max_entry_drag, "f"),
            "execution_latency_ms": protocol.execution_latency_ms,
            "depth_haircut_fraction": format(protocol.depth_haircut_fraction, "f"),
        },
        "unique_markets_inspected": len(outcomes),
        "candidate_evaluations": total_evals,
        "unfilled_entries": unfilled,
        "completed_trades": n_comp,
        "target_hits": len(target_hits),
        "target_triggers": len(target_triggers),
        "loss_stops": len(loss_stops),
        "time_deadlines": len(timeouts),
        "settlement_fallbacks": len(settlements),
        "target_hit_rate": round(len(target_hits) / n_comp, 4) if n_comp else None,
        "total_committed_cash_usd": format(committed, "f"),
        "total_net_pnl_usd": format(total_pnl, "f"),
        "total_fees_usd": format(fees, "f"),
        "mean_net_return": format(sum(rets, ZERO) / n_comp, "f") if n_comp else None,
        "avg_win_return": format(sum(win_rets, ZERO) / len(win_rets), "f") if win_rets else None,
        "avg_loss_return": format(sum(loss_rets, ZERO) / len(loss_rets), "f") if loss_rets else None,
        "worst_tail_return": format(min(rets), "f") if rets else None,
        "max_drawdown_usd": format(max_dd, "f"),
        "utc_day_cluster_bootstrap": _utc_day_cluster_bootstrap(completed),
        "trades": completed,
    }


REPLAY_ENGINE_VERSION = "replay_v5"


def _protocol_signature(p: ReplayProtocol, balance_precision: Decimal = Decimal("0.0001")) -> str:
    return (
        f"{REPLAY_ENGINE_VERSION}:{p.name}:{p.contracts}:{p.target_roi}:{p.loss_stop_net_roi}:"
        f"{p.max_hold_seconds}:{p.close_buffer_seconds}:{p.max_entry_drag}:"
        f"{p.min_seconds_remaining_to_enter}:{p.execution_latency_ms}:{p.depth_haircut_fraction}:{balance_precision}"
    )


def _raw_files_signature(raw_dir: Path, ticker: str) -> str:
    safe = _safe_segment(ticker)
    paths = [
        p
        for p in sorted(raw_dir.glob(f"date=*/market={safe}/orderbook_rest.jsonl*"))
        if p.name.endswith((".jsonl", ".jsonl.gz"))
    ]
    return "|".join(f"{p.parent.parent.name}/{p.name}:{p.stat().st_size}" for p in paths)


_REPLAY_CACHE_LOCK = threading.RLock()


def _atomic_write_json(path: Path, payload: dict[str, Any], *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}")
    serialized = json.dumps(payload, separators=(",", ":")) if compact else json.dumps(payload, indent=2)
    tmp.write_text(serialized, encoding="utf-8")
    os.replace(tmp, path)


def _earlier_utc_str_replay(a: str, b: str) -> str:
    if not a:
        return b
    if not b:
        return a
    dt_a = parse_utc(a)
    dt_b = parse_utc(b)
    if dt_a is not None and dt_b is not None:
        return a if dt_a <= dt_b else b
    return a if a <= b else b


def _load_market_trades_for_replay(
    store: OperationalStore,
    parquet_dir: Path | None,
    ticker: str,
    *,
    was_pruned: bool = False,
) -> list[dict[str, Any]]:
    hot_trades = store.iter_market_public_trades(ticker)
    seen_receipts = (
        store.get_first_trade_receipts_for_ticker(ticker)
        if hasattr(store, "get_first_trade_receipts_for_ticker")
        else {}
    )

    def _apply_receipt_overlay(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out_rows: list[dict[str, Any]] = []
        for r in rows:
            raw_recv = r.get("received_at_utc")
            base_recv = "" if raw_recv in (None, "", "1970-01-01T00:00:00Z") else str(raw_recv)
            fallback_ct = str(r.get("created_time") or "")
            ov_raw = seen_receipts.get(str(r["trade_id"]), "") if seen_receipts else ""
            ov_recv = "" if ov_raw in (None, "", "1970-01-01T00:00:00Z") else str(ov_raw)
            chosen = _earlier_utc_str_replay(base_recv or fallback_ct, ov_recv)
            out_rows.append({**r, "received_at_utc": chosen if chosen else raw_recv})
        return out_rows

    dataset_key = f"trades_by_market/{_safe_segment(ticker)}.parquet"
    manifest = store.get_parquet_manifest(dataset_key) if hasattr(store, "get_parquet_manifest") else None
    manifest_rows = int((manifest or {}).get("row_count") or 0)
    if parquet_dir is None:
        if (was_pruned or manifest_rows > 0) and not hot_trades:
            raise RuntimeError(f"Pruned market {ticker} requires parquet_dir to load archived trades")
        return _apply_receipt_overlay(hot_trades)
    trade_part = parquet_dir / "trades_by_market" / f"{_safe_segment(ticker)}.parquet"
    manifest = verify_or_promote_parquet_partition(store, dataset_key, trade_part)
    manifest_rows = int((manifest or {}).get("row_count") or 0)
    if manifest is None and not was_pruned:
        # Ignore unmanifested stray files for unpruned markets so foreign/unverified files never contaminate replay!
        return _apply_receipt_overlay(hot_trades)
    if not trade_part.exists():
        if manifest_rows > 0 or was_pruned:
            raise RuntimeError(f"Archived trade Parquet file missing on disk for pruned market {ticker}: {trade_part}")
        return _apply_receipt_overlay(hot_trades)
    import pyarrow.parquet as pq  # raises cleanly if pruned archive cannot be read instead of silent partial replay

    archived = pq.read_table(trade_part).to_pylist()
    if manifest is not None and manifest_rows > 0 and len(archived) != manifest_rows:
        manifest = verify_or_promote_parquet_partition(store, dataset_key, trade_part)
        manifest_rows = int((manifest or {}).get("row_count") or 0)
        archived = pq.read_table(trade_part).to_pylist()
    if manifest is not None and manifest_rows > 0 and len(archived) != manifest_rows:
        raise RuntimeError(
            f"Archived trade Parquet row-count mismatch for {ticker}: expected {manifest_rows}, got {len(archived)}"
        )
    for ar in archived:
        if str(ar.get("ticker") or "") != ticker:
            raise RuntimeError(
                f"Archived trade Parquet ticker mismatch for {ticker}: found {ar.get('ticker')!r}"
            )
    if not hot_trades:
        return _apply_receipt_overlay(archived)
    merged = {str(r["trade_id"]): r for r in archived}
    for hr in hot_trades:
        tid = str(hr["trade_id"])
        if tid in merged:
            prev = merged[tid]
            earliest = _earlier_utc_str_replay(
                str(prev.get("received_at_utc") or ""),
                str(hr.get("received_at_utc") or ""),
            )
            merged[tid] = {**hr, "received_at_utc": earliest}
        else:
            merged[tid] = hr
    out = _apply_receipt_overlay(list(merged.values()))
    out.sort(key=lambda r: (str(r.get("created_time") or ""), str(r["trade_id"])))
    return out


def run_recorded_l2_replay(
    *,
    store: OperationalStore,
    raw_dir: Path,
    protocols: Sequence[ReplayProtocol] = DEFAULT_REPLAY_PROTOCOLS,
    cache_dir: Path | None = None,
    balance_precision: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """Run baseline + stress deterministic L2 replay across all recorded settled live windows."""
    with _REPLAY_CACHE_LOCK:
        observed = store.get_observed_market_tickers()
        pruned_trade_tickers = store.get_pruned_trade_tickers()
        settled_candidates: list[tuple[str, dict[str, Any], str]] = []
        all_settled_meta: list[dict[str, Any]] = []

        parquet_lookup_dir = cache_dir if cache_dir is not None else (raw_dir.parent / "parquet")
        for ticker in observed:
            mkt = store.get_market(ticker)
            if not is_terminal_settled_market_row(mkt):
                continue
            assert mkt is not None
            raw_sig = _raw_files_signature(raw_dir, ticker)
            if not raw_sig:
                continue
            fee_sig = str(mkt.get("fee_multiplier") or "1")
            close_sig = str(mkt.get("close_time") or "")
            pr_sig = json.dumps(mkt.get("price_ranges"), sort_keys=True) if mkt.get("price_ranges") else str(mkt.get("price_ranges_json") or "")
            hot_t_cnt = len(store.iter_market_public_trades(ticker))
            t_dataset_key = f"trades_by_market/{_safe_segment(ticker)}.parquet"
            t_part = parquet_lookup_dir / "trades_by_market" / f"{_safe_segment(ticker)}.parquet"
            t_manifest = verify_or_promote_parquet_partition(store, t_dataset_key, t_part)
            was_p = int(ticker in pruned_trade_tickers)
            arch_t_sz = t_part.stat().st_size if (t_part.exists() and (t_manifest is not None or was_p)) else 0
            t_msig = f"{(t_manifest or {}).get('sha256', '')}:{(t_manifest or {}).get('row_count', '')}"
            settled_candidates.append(
                (
                    ticker,
                    mkt,
                    f"{raw_sig}|fm={fee_sig}|ct={close_sig}|pr={pr_sig}|ht={hot_t_cnt}|at={arch_t_sz}|tm={t_msig}|wp={was_p}",
                )
            )
            all_settled_meta.append(mkt)

        outcomes_cache: dict[str, Any] = {}
        cache_path = (cache_dir / "replay_outcomes_cache.json") if cache_dir else None
        summary_path = (cache_dir / "replay_summary.json") if cache_dir else None
        if cache_path and cache_path.exists():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    outcomes_cache = loaded
            except (OSError, ValueError):
                outcomes_cache = {}

        proto_sigs = [_protocol_signature(proto, balance_precision=balance_precision) for proto in protocols]
        per_proto_outcomes: list[list[dict[str, Any]]] = [[] for _ in protocols]
        cache_dirty = False
        uncached_processed = 0
        active_market_count = 0

        for idx_sc, (ticker, mkt, raw_sig) in enumerate(settled_candidates):
            settle_ts = mkt.get("settlement_ts") or ""
            result = normalized_terminal_market_result(mkt) or ""
            keys = [f"{ps}|{ticker}|{result}|{settle_ts}|{raw_sig}" for ps in proto_sigs]
            if any(k not in outcomes_cache for k in keys):
                if uncached_processed > 0:
                    time.sleep(0.002)
                snaps = load_raw_l2_observations(raw_dir, ticker)
                trades = (
                    _load_market_trades_for_replay(
                        store,
                        parquet_lookup_dir,
                        ticker,
                        was_pruned=(ticker in pruned_trade_tickers),
                    )
                    if snaps
                    else []
                )
                for proto, cache_key in zip(protocols, keys):
                    if cache_key in outcomes_cache:
                        continue
                    if not snaps:
                        outcomes_cache[cache_key] = {"_empty": True}
                    else:
                        outcomes_cache[cache_key] = replay_market_window(
                            market_meta=mkt,
                            snapshots=snaps,
                            protocol=proto,
                            trades_for_market=trades,
                            prior_settled_markets=all_settled_meta,
                            balance_precision=balance_precision,
                        )
                    cache_dirty = True
                del snaps, trades
                uncached_processed += 1
                if cache_path and cache_dirty and uncached_processed % 50 == 0:
                    _atomic_write_json(cache_path, outcomes_cache, compact=True)

            market_valid = False
            for p_idx, cache_key in enumerate(keys):
                cached = outcomes_cache[cache_key]
                if cached.get("_empty"):
                    continue
                market_valid = True
                per_proto_outcomes[p_idx].append(cached)
            if market_valid:
                active_market_count += 1

        results = [
            summarize_replay_outcomes(proto, outs)
            for proto, outs in zip(protocols, per_proto_outcomes)
        ]

        summary = {
            "generated_at_utc": utc_iso(),
            "engine_version": REPLAY_ENGINE_VERSION,
            "protocol_signatures": proto_sigs,
            "balance_precision": str(balance_precision),
            "data_source": "recorded_l2_orderbook_rest_snapshots",
            "minute_candles_excluded": True,
            "settled_l2_markets_available": active_market_count,
            "do_nothing_control": {"net_pnl_usd": "0.0000", "fees_usd": "0.0000"},
            "protocols": results,
        }
        if cache_path and summary_path:
            if cache_dirty or not cache_path.exists():
                _atomic_write_json(cache_path, outcomes_cache, compact=True)
            _atomic_write_json(summary_path, summary)
        return summary


def get_cached_or_run_replay(
    *,
    store: OperationalStore,
    raw_dir: Path,
    cache_dir: Path,
    max_age_seconds: float = 600.0,
    protocols: Sequence[ReplayProtocol] = DEFAULT_REPLAY_PROTOCOLS,
    balance_precision: Decimal = Decimal("0.0001"),
    allow_compute: bool = True,
) -> dict[str, Any]:
    """Return cached replay summary instantaneously when fresh and matching requested protocols, otherwise compute."""
    summary_path = cache_dir / "replay_summary.json"
    expected_sigs = [_protocol_signature(proto, balance_precision=balance_precision) for proto in protocols]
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
                        and cached.get("engine_version") == REPLAY_ENGINE_VERSION
                        and cached.get("protocol_signatures") == expected_sigs
                        and (now_dt - gen_dt).total_seconds() <= max_age_seconds
                    )
                    return cached if is_fresh else {**cached, "stale": True}
            except (OSError, ValueError):
                pass
        if int(store.get_counters().get("distinct_markets_observed", 0)) <= 10:
            if _REPLAY_CACHE_LOCK.acquire(blocking=False):
                try:
                    return run_recorded_l2_replay(
                        store=store,
                        raw_dir=raw_dir,
                        protocols=protocols,
                        cache_dir=cache_dir,
                        balance_precision=balance_precision,
                    )
                finally:
                    _REPLAY_CACHE_LOCK.release()
        return {
            "generated_at_utc": utc_iso(),
            "engine_version": REPLAY_ENGINE_VERSION,
            "protocol_signatures": expected_sigs,
            "balance_precision": str(balance_precision),
            "data_source": "recorded_l2_orderbook_rest_snapshots",
            "minute_candles_excluded": True,
            "settled_l2_markets_available": 0,
            "do_nothing_control": {"net_pnl_usd": "0.0000", "fees_usd": "0.0000"},
            "protocols": [],
            "warming_up": True,
        }
    with _REPLAY_CACHE_LOCK:
        if summary_path.exists():
            try:
                cached = json.loads(summary_path.read_text(encoding="utf-8"))
                gen_dt = parse_utc(cached.get("generated_at_utc"))
                if (
                    gen_dt is not None
                    and cached.get("engine_version") == REPLAY_ENGINE_VERSION
                    and cached.get("protocol_signatures") == expected_sigs
                ):
                    now_dt = parse_utc(utc_iso())
                    if now_dt is not None and (now_dt - gen_dt).total_seconds() <= max_age_seconds:
                        return cached
            except (OSError, ValueError):
                pass
        return run_recorded_l2_replay(
            store=store,
            raw_dir=raw_dir,
            protocols=protocols,
            cache_dir=cache_dir,
            balance_precision=balance_precision,
        )
