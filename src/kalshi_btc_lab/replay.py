"""Deterministic first-passage replay over recorded L2 order-book ladders (never candles)."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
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
from typing import Any, Sequence

from .economics import ONE, ZERO, audit_entry_friction
from .features import PointInTimeFeatureBuilder
from .orderbook import OrderBookState
from .paper_broker import PaperBroker
from .storage import OperationalStore, _safe_segment
from .time_utils import parse_utc, utc_iso


def assert_not_candle_dataset(records: Sequence[dict[str, Any]]) -> None:
    """Reject descriptive minute candles from being used to certify executable replay fills."""
    for rec in records:
        if rec.get("executable_certifiable") == 0 or "yes_bid_close" in rec or "end_period_ts" in rec:
            raise ValueError(
                "Minute candles are descriptive only and cannot certify executable replay fills"
            )


def load_raw_l2_observations(raw_dir: Path, ticker: str) -> list[tuple[str, OrderBookState]]:
    """Load chronological raw L2 OrderBookState snapshots for one ticker (.jsonl and .jsonl.gz)."""
    safe = _safe_segment(ticker)
    paths = sorted(raw_dir.glob(f"date=*/market={safe}/orderbook_rest.jsonl*"))
    seen_ts: set[str] = set()
    parsed: list[tuple[Any, str, OrderBookState]] = []

    for path in paths:
        opener = gzip.open if path.name.endswith(".gz") else Path.open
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

    parsed.sort(key=lambda item: item[0])
    return [(ts, book) for _, ts, book in parsed]


@dataclass(frozen=True)
class ReplayProtocol:
    """Registered baseline protocol parameters audited against the stop-loss trap."""

    name: str
    contracts: Decimal = Decimal("100")
    target_roi: Decimal = Decimal("0.03")
    loss_stop_net_roi: Decimal = Decimal("-0.14")
    max_hold_seconds: int = 240
    close_buffer_seconds: int = 45
    max_entry_drag: Decimal = Decimal("0.095")
    min_seconds_remaining_to_enter: int = 120
    execution_latency_ms: int = 250
    depth_haircut_fraction: Decimal = ONE

    def __post_init__(self) -> None:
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
) -> dict[str, Any]:
    """Deterministically replay a single settled market under one registered ReplayProtocol."""
    ticker = market_meta["ticker"]
    close_dt = parse_utc(market_meta.get("close_time"))
    result = market_meta.get("result")
    if close_dt is None or result not in ("yes", "no"):
        return {"ticker": ticker, "eligible": False, "skip_reason": "market_not_settled"}

    usable_count = sum(1 for _, b in snapshots if b.is_usable)
    if usable_count < 5:
        return {"ticker": ticker, "eligible": False, "skip_reason": "insufficient_l2_snapshots"}

    broker = PaperBroker(
        experiment_id=f"replay_{protocol.name}",
        initial_cash_usd=Decimal("10000.0000"),
        execution_latency_ms=protocol.execution_latency_ms,
        order_timeout_ms=max(3000, protocol.execution_latency_ms * 3),
        depth_haircut_fraction=protocol.depth_haircut_fraction,
        target_roi=protocol.target_roi,
        persist_to_store=False,
    )

    episode_id = f"{protocol.name}:{ticker}"
    entered = False
    exit_attempts = 0
    last_exit_reason: str | None = None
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

    for idx, (ts_utc, book) in enumerate(snapshots):
        ts_dt = parse_utc(ts_utc)
        assert ts_dt is not None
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
                book_history=snapshots[: idx + 1],
                recent_trades=window_trades,
                prior_settled_markets=prior_settled_markets,
                contracts=protocol.contracts,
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
            elif net_ret <= protocol.loss_stop_net_roi:
                exit_reason = "loss_stop"
            elif deadline_dt is not None and ts_dt >= deadline_dt:
                exit_reason = "time_deadline"
            elif ep.total_sold_qty > ZERO and last_exit_reason is not None:
                exit_reason = last_exit_reason

            if exit_reason is not None:
                exit_attempts += 1
                last_exit_reason = exit_reason
                broker.submit_order_intent(
                    intent_id=f"{episode_id}:exit:{exit_attempts}",
                    episode_id=episode_id,
                    ticker=ticker,
                    side=ep.side,
                    side_action="sell",
                    quantity=ep.open_quantity,
                    submitted_at_utc=ts_utc,
                    reason=exit_reason,
                )

    broker.settle_market(ticker, outcome_yes=(result == "yes"), settled_at_utc=market_meta.get("settlement_ts") or market_meta["close_time"])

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

    target_hits = [o for o in completed if o["exit_reason"] == "target_3pct"]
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
            "target_roi": format(protocol.target_roi, "f"),
            "loss_stop_net_roi": format(protocol.loss_stop_net_roi, "f"),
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


def _protocol_signature(p: ReplayProtocol) -> str:
    return (
        f"v2:{p.name}:{p.contracts}:{p.target_roi}:{p.loss_stop_net_roi}:"
        f"{p.max_hold_seconds}:{p.close_buffer_seconds}:{p.max_entry_drag}:"
        f"{p.min_seconds_remaining_to_enter}:{p.execution_latency_ms}:{p.depth_haircut_fraction}"
    )


def _raw_files_signature(raw_dir: Path, ticker: str) -> str:
    safe = _safe_segment(ticker)
    paths = sorted(raw_dir.glob(f"date=*/market={safe}/orderbook_rest.jsonl*"))
    return "|".join(f"{p.parent.parent.name}/{p.name}:{p.stat().st_size}" for p in paths)


_REPLAY_CACHE_LOCK = threading.Lock()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_market_trades_for_replay(
    store: OperationalStore,
    parquet_dir: Path | None,
    ticker: str,
) -> list[dict[str, Any]]:
    trades = store.iter_market_public_trades(ticker)
    if trades or parquet_dir is None:
        return trades
    trade_part = parquet_dir / "trades_by_market" / f"{_safe_segment(ticker)}.parquet"
    if not trade_part.exists():
        return trades
    try:
        import pyarrow.parquet as pq  # local optional import

        return pq.read_table(trade_part).to_pylist()
    except Exception:
        return trades


def run_recorded_l2_replay(
    *,
    store: OperationalStore,
    raw_dir: Path,
    protocols: Sequence[ReplayProtocol] = DEFAULT_REPLAY_PROTOCOLS,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Run baseline + stress deterministic L2 replay across all recorded settled live windows."""
    observed = store.get_observed_market_tickers()
    settled_candidates: list[tuple[str, dict[str, Any], str]] = []
    all_settled_meta: list[dict[str, Any]] = []

    for ticker in observed:
        mkt = store.get_market(ticker)
        if not mkt or mkt.get("result") not in ("yes", "no"):
            continue
        raw_sig = _raw_files_signature(raw_dir, ticker)
        if not raw_sig:
            continue
        settled_candidates.append((ticker, mkt, raw_sig))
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

    proto_sigs = [_protocol_signature(proto) for proto in protocols]
    loaded_windows: dict[str, tuple[list[tuple[str, OrderBookState]], list[dict[str, Any]]]] = {}
    cache_dirty = False
    active_market_count = 0

    parquet_lookup_dir = cache_dir if cache_dir is not None else (raw_dir.parent / "parquet")
    for ticker, mkt, raw_sig in settled_candidates:
        settle_ts = mkt.get("settlement_ts") or ""
        result = mkt.get("result") or ""
        missing_any = any(
            f"{ps}|{ticker}|{result}|{settle_ts}|{raw_sig}" not in outcomes_cache
            for ps in proto_sigs
        )
        if missing_any:
            snaps = load_raw_l2_observations(raw_dir, ticker)
            trades = _load_market_trades_for_replay(store, parquet_lookup_dir, ticker) if snaps else []
            loaded_windows[ticker] = (snaps, trades)

    results = []
    for proto, ps in zip(protocols, proto_sigs):
        outcomes = []
        valid_markets_for_proto = 0
        for ticker, mkt, raw_sig in settled_candidates:
            cache_key = f"{ps}|{ticker}|{mkt.get('result') or ''}|{mkt.get('settlement_ts') or ''}|{raw_sig}"
            cached = outcomes_cache.get(cache_key)
            if cached is None:
                snaps, trades = loaded_windows[ticker]
                if not snaps:
                    outcomes_cache[cache_key] = {"_empty": True}
                    cache_dirty = True
                    continue
                outcome = replay_market_window(
                    market_meta=mkt,
                    snapshots=snaps,
                    protocol=proto,
                    trades_for_market=trades,
                    prior_settled_markets=all_settled_meta,
                )
                outcomes_cache[cache_key] = outcome
                cache_dirty = True
                cached = outcome
            if cached.get("_empty"):
                continue
            valid_markets_for_proto += 1
            outcomes.append(cached)
        active_market_count = valid_markets_for_proto
        results.append(summarize_replay_outcomes(proto, outcomes))

    summary = {
        "generated_at_utc": utc_iso(),
        "data_source": "recorded_l2_orderbook_rest_snapshots",
        "minute_candles_excluded": True,
        "settled_l2_markets_available": active_market_count,
        "do_nothing_control": {"net_pnl_usd": "0.0000", "fees_usd": "0.0000"},
        "protocols": results,
    }
    if cache_path and summary_path:
        if cache_dirty or not cache_path.exists():
            _atomic_write_json(cache_path, outcomes_cache)
        _atomic_write_json(summary_path, summary)
    return summary


def get_cached_or_run_replay(
    *,
    store: OperationalStore,
    raw_dir: Path,
    cache_dir: Path,
    max_age_seconds: float = 600.0,
    protocols: Sequence[ReplayProtocol] = DEFAULT_REPLAY_PROTOCOLS,
) -> dict[str, Any]:
    """Return cached replay summary instantaneously when fresh, otherwise compute & cache incrementally."""
    summary_path = cache_dir / "replay_summary.json"
    with _REPLAY_CACHE_LOCK:
        if summary_path.exists():
            try:
                cached = json.loads(summary_path.read_text(encoding="utf-8"))
                gen_dt = parse_utc(cached.get("generated_at_utc"))
                if gen_dt is not None:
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
        )
