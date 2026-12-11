"""Causal point-in-time feature extraction shared across live decisions and deterministic replay."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import math
from typing import Any, Sequence

from .economics import ONE, ZERO, audit_entry_friction, to_decimal
from .orderbook import OrderBookState
from .time_utils import parse_utc


def verified_prior_outcome_streak(
    prior_settled_markets: Sequence[dict[str, Any]],
    *,
    decision_utc: str,
) -> dict[str, Any]:
    """Compute consecutive prior YES/NO outcome streak using ONLY settlements completed by decision_utc."""
    dec_dt = parse_utc(decision_utc)
    if dec_dt is None:
        return {"streak": 0, "verified_count": 0, "excluded_unsettled": 0}

    eligible: list[tuple[Any, str]] = []
    excluded = 0
    for mkt in prior_settled_markets:
        close_dt = parse_utc(mkt.get("close_time"))
        settle_dt = parse_utc(mkt.get("settlement_ts"))
        result = str(mkt.get("result") or "").strip().lower()
        if close_dt is None or close_dt > dec_dt:
            continue
        if result not in ("yes", "no") or settle_dt is None or settle_dt > dec_dt:
            excluded += 1
            continue
        eligible.append((close_dt, result))

    eligible.sort(key=lambda item: item[0])
    if not eligible:
        return {"streak": 0, "verified_count": 0, "excluded_unsettled": excluded}

    last_res = eligible[-1][1]
    run = 0
    for _, res in reversed(eligible):
        if res == last_res:
            run += 1
        else:
            break
    signed_streak = run if last_res == "yes" else -run
    return {
        "streak": signed_streak,
        "verified_count": len(eligible),
        "excluded_unsettled": excluded,
    }


def _top_k_depth(levels: Sequence[tuple[Decimal, Decimal]], k: int = 3) -> Decimal:
    return sum((sz for _, sz in levels[:k]), ZERO)


def _book_mid_yes(book: OrderBookState) -> float | None:
    yb = book.bids_descending("yes")
    ya = book.asks_ascending("yes")
    if not yb or not ya:
        return None
    return float((yb[0][0] + ya[0][0]) / Decimal("2"))


def compute_1s_resampled_quote_dynamics(
    *,
    resampled_60: dict[int, float],
    resampled_30: dict[int, float],
    mid_now: float | None,
) -> dict[str, float | int]:
    """Compute fixed-clock 1-second quote density, 30s drift, gap-normalized 1s vol, and 60s dip from resampled buckets."""
    keys_30 = sorted(resampled_30.keys())
    keys_60 = sorted(resampled_60.keys())
    mids_30 = [resampled_30[k] for k in keys_30]
    mids_60 = [resampled_60[k] for k in keys_60]
    usable_books_60s = len(mids_60)

    quote_mid_delta_30s = (mid_now - mids_30[0]) if (mid_now is not None and mids_30) else 0.0
    quote_mid_vol_60s = 0.0
    if len(keys_60) >= 2:
        # Normalize step differences by sqrt(dt_seconds) so multi-second poll intervals and 1s WS streams share the exact 1s scale
        scaled_diffs = [
            (resampled_60[kb] - resampled_60[ka]) / math.sqrt(max(1, kb - ka))
            for ka, kb in zip(keys_60, keys_60[1:])
        ]
        mean_d = sum(scaled_diffs) / len(scaled_diffs)
        quote_mid_vol_60s = math.sqrt(sum((d - mean_d) ** 2 for d in scaled_diffs) / len(scaled_diffs))

    max_yes_mid_60s = max(mids_60) if mids_60 else mid_now
    min_yes_mid_60s = min(mids_60) if mids_60 else mid_now
    dip_from_60s_high_yes = (
        max(0.0, max_yes_mid_60s - mid_now)
        if (mid_now is not None and max_yes_mid_60s is not None)
        else 0.0
    )
    dip_from_60s_high_no = (
        max(0.0, mid_now - min_yes_mid_60s)
        if (mid_now is not None and min_yes_mid_60s is not None)
        else 0.0
    )
    return {
        "usable_books_60s": usable_books_60s,
        "quote_mid_delta_30s": quote_mid_delta_30s,
        "quote_mid_vol_60s": quote_mid_vol_60s,
        "dip_from_60s_high_yes": dip_from_60s_high_yes,
        "dip_from_60s_high_no": dip_from_60s_high_no,
    }


class PointInTimeFeatureBuilder:
    """Builds strictly causal within-window features at decision_utc."""

    @staticmethod
    def extract(
        *,
        market_meta: dict[str, Any],
        current_book: OrderBookState,
        decision_utc: str,
        book_history: Sequence[tuple[str, OrderBookState]] = (),
        recent_trades: Sequence[dict[str, Any]] = (),
        prior_settled_markets: Sequence[dict[str, Any]] = (),
        contracts: Decimal = Decimal("100"),
        balance_precision: Decimal = Decimal("0.0001"),
        fee_multiplier: Decimal = ONE,
        target_roi: Decimal | None = Decimal("0.03"),
        brti_fair_value: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dec_dt = parse_utc(decision_utc)
        open_dt = parse_utc(market_meta.get("open_time"))
        close_dt = parse_utc(market_meta.get("close_time"))
        if dec_dt is None or open_dt is None or close_dt is None:
            raise ValueError("market_meta open_time/close_time and decision_utc must be valid timestamps")

        seconds_elapsed = max(0.0, (dec_dt - open_dt).total_seconds())
        seconds_to_close = (close_dt - dec_dt).total_seconds()

        yes_bids = current_book.bids_descending("yes")
        yes_asks = current_book.asks_ascending("yes")
        no_bids = current_book.bids_descending("no")
        no_asks = current_book.asks_ascending("no")

        top3_yes = _top_k_depth(yes_bids, 3)
        top3_no = _top_k_depth(no_bids, 3)
        top3_yes_ask = _top_k_depth(yes_asks, 3)
        top3_no_ask = _top_k_depth(no_asks, 3)
        top3_denom = top3_yes + top3_no
        top3_imbalance_yes = float((top3_yes - top3_no) / top3_denom) if top3_denom > ZERO else 0.0

        tot_yes = sum((sz for _, sz in yes_bids), ZERO)
        tot_no = sum((sz for _, sz in no_bids), ZERO)
        tot_denom = tot_yes + tot_no
        total_imbalance_yes = float((tot_yes - tot_no) / tot_denom) if tot_denom > ZERO else 0.0

        # Causal trailing quote dynamics resampled onto a 1-second fixed clock so 1,010/s WS bursts never collapse vol
        mid_now = _book_mid_yes(current_book)
        cutoff_30 = dec_dt - timedelta(seconds=30)
        cutoff_60 = dec_dt - timedelta(seconds=60)
        resampled_30: dict[int, float] = {}
        resampled_60: dict[int, float] = {}
        max_yes_bid_window = float(yes_bids[0][0]) if (current_book.is_usable and not current_book.crossed_book and yes_bids) else 0.0
        max_no_bid_window = float(no_bids[0][0]) if (current_book.is_usable and not current_book.crossed_book and no_bids) else 0.0
        best_yes_bid_now = yes_bids[0][0] if yes_bids else None
        best_no_bid_now = no_bids[0][0] if no_bids else None
        same_yes_bid_since = dec_dt
        same_no_bid_since = dec_dt

        causal_hist = []
        for ts_str, hist_book in book_history:
            ts_dt = parse_utc(ts_str)
            if ts_dt is None or ts_dt > dec_dt:
                continue
            causal_hist.append((ts_dt, hist_book))
        causal_hist.sort(key=lambda item: item[0])

        for ts_dt, hist_book in causal_hist:
            hist_clean = hist_book.is_usable and not hist_book.crossed_book
            if hist_clean:
                hyb = hist_book.bids_descending("yes")
                hnb = hist_book.bids_descending("no")
                if hyb:
                    max_yes_bid_window = max(max_yes_bid_window, float(hyb[0][0]))
                if hnb:
                    max_no_bid_window = max(max_no_bid_window, float(hnb[0][0]))
            m = _book_mid_yes(hist_book)
            if m is not None and hist_clean:
                sec_bucket = int(ts_dt.timestamp())
                if ts_dt >= cutoff_30:
                    resampled_30[sec_bucket] = m
                if ts_dt >= cutoff_60:
                    resampled_60[sec_bucket] = m

        dyn = compute_1s_resampled_quote_dynamics(
            resampled_60=resampled_60,
            resampled_30=resampled_30,
            mid_now=mid_now,
        )
        usable_books_60s = int(dyn["usable_books_60s"])
        quote_mid_delta_30s = float(dyn["quote_mid_delta_30s"])
        quote_mid_vol_60s = float(dyn["quote_mid_vol_60s"])
        dip_from_60s_high_yes = float(dyn["dip_from_60s_high_yes"])
        dip_from_60s_high_no = float(dyn["dip_from_60s_high_no"])

        if best_yes_bid_now is not None:
            for ts_dt, hist_book in reversed(causal_hist):
                hb = hist_book.bids_descending("yes")
                if hb and hb[0][0] == best_yes_bid_now:
                    same_yes_bid_since = ts_dt
                else:
                    break
        if best_no_bid_now is not None:
            for ts_dt, hist_book in reversed(causal_hist):
                hb_n = hist_book.bids_descending("no")
                if hb_n and hb_n[0][0] == best_no_bid_now:
                    same_no_bid_since = ts_dt
                else:
                    break
        seconds_at_best_bid_yes = max(0.0, (dec_dt - same_yes_bid_since).total_seconds())
        seconds_at_best_bid_no = max(0.0, (dec_dt - same_no_bid_since).total_seconds())

        # Causal trailing trade flow (strictly received_at_utc <= dec_dt and created_time >= cutoff_30)
        trade_vol_30s = ZERO
        signed_yes_flow_30s = ZERO
        trade_count_30s = 0
        for t in recent_trades:
            recv_dt = parse_utc(t.get("received_at_utc") or t.get("created_time"))
            if recv_dt is None or recv_dt > dec_dt:
                continue
            created_dt = parse_utc(t.get("created_time")) or recv_dt
            if created_dt > dec_dt or created_dt < cutoff_30:
                continue
            qty = to_decimal(t.get("count_fp") or "0")
            trade_vol_30s += qty
            trade_count_30s += 1
            if t.get("taker_side") == "yes":
                signed_yes_flow_30s += qty
            elif t.get("taker_side") == "no":
                signed_yes_flow_30s -= qty

        price_ranges = market_meta.get("price_ranges")
        friction_yes = audit_entry_friction(
            side="yes",
            asks_ascending=yes_asks,
            bids_descending=yes_bids,
            contracts=contracts,
            price_ranges=price_ranges,
            precision=balance_precision,
            multiplier=fee_multiplier,
            target_roi=target_roi,
        )
        friction_no = audit_entry_friction(
            side="no",
            asks_ascending=no_asks,
            bids_descending=no_bids,
            contracts=contracts,
            price_ranges=price_ranges,
            precision=balance_precision,
            multiplier=fee_multiplier,
            target_roi=target_roi,
        )

        streak_info = verified_prior_outcome_streak(prior_settled_markets, decision_utc=decision_utc)
        summary = current_book.summary_dict()

        return {
            "ticker": current_book.ticker,
            "decision_utc": decision_utc,
            "seconds_elapsed": round(seconds_elapsed, 3),
            "seconds_to_close": round(seconds_to_close, 3),
            "usable": current_book.is_usable,
            "crossed_book": current_book.crossed_book,
            "yes_bid": summary["yes"]["bid_dollars"],
            "yes_ask": summary["yes"]["ask_dollars"],
            "no_bid": summary["no"]["bid_dollars"],
            "no_ask": summary["no"]["ask_dollars"],
            "spread_yes": summary["yes"]["spread_dollars"],
            "spread_no": summary["no"]["spread_dollars"],
            "yes_mid": round(mid_now, 6) if mid_now is not None else None,
            "top3_bid_depth_yes": float(top3_yes),
            "top3_bid_depth_no": float(top3_no),
            "top3_ask_depth_yes": float(top3_yes_ask),
            "top3_ask_depth_no": float(top3_no_ask),
            "top3_imbalance_yes": round(top3_imbalance_yes, 6),
            "total_depth_imbalance_yes": round(total_imbalance_yes, 6),
            "quote_mid_delta_30s": round(quote_mid_delta_30s, 6),
            "quote_mid_vol_60s": round(quote_mid_vol_60s, 6),
            "usable_books_60s": usable_books_60s,
            "dip_from_60s_high_yes": round(dip_from_60s_high_yes, 6),
            "dip_from_60s_high_no": round(dip_from_60s_high_no, 6),
            "max_yes_bid_window": round(max_yes_bid_window, 6),
            "max_no_bid_window": round(max_no_bid_window, 6),
            "seconds_at_current_best_bid": round(seconds_at_best_bid_yes, 3),
            "seconds_at_current_best_bid_yes": round(seconds_at_best_bid_yes, 3),
            "seconds_at_current_best_bid_no": round(seconds_at_best_bid_no, 3),
            "trade_volume_30s": format(trade_vol_30s, "f"),
            "signed_taker_yes_flow_30s": format(signed_yes_flow_30s, "f"),
            "trade_count_30s": trade_count_30s,
            "verified_prior_streak": streak_info["streak"],
            "excluded_unsettled_prior_markets": streak_info["excluded_unsettled"],
            "friction_yes": friction_yes,
            "friction_no": friction_no,
            "brti_fair_value": brti_fair_value,
        }
