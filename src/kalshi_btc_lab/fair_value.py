"""Causal [T-60s, T) BRTI settlement fair-value bounds, shock guards, and anytime-valid qualification gate."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import threading
from typing import Any, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .time_utils import UTC, parse_utc

SUPPORTED_STRIKE_TYPES = frozenset({"greater", "greater_or_equal", "less", "less_or_equal"})
MAX_SOURCE_RECEIPT_SKEW_MS = 30_000


class _EasternFallbackTz(tzinfo):
    """Pure-stdlib US Eastern (EST/EDT) fallback when tzdata is absent on Windows."""

    def _is_dst(self, dt: datetime) -> bool:
        naive = dt.replace(tzinfo=None)
        mar1 = datetime(naive.year, 3, 1)
        mar_sun1 = mar1 + timedelta(days=(6 - mar1.weekday()) % 7)
        dst_start_local = mar_sun1 + timedelta(days=7, hours=2)

        nov1 = datetime(naive.year, 11, 1)
        nov_sun1 = nov1 + timedelta(days=(6 - nov1.weekday()) % 7)
        dst_end_local = nov_sun1 + timedelta(hours=2)
        return dst_start_local <= naive < dst_end_local

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(hours=-5)
        return timedelta(hours=-4 if self._is_dst(dt) else -5)

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        return timedelta(hours=1 if self._is_dst(dt) else 0)

    def tzname(self, dt: datetime | None) -> str:
        if dt is None:
            return "EST"
        return "EDT" if self._is_dst(dt) else "EST"


def _eastern_tz() -> tzinfo:
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return _EasternFallbackTz()


_EASTERN_TZ = _eastern_tz()


def normal_cdf(z: float) -> float:
    """Standard Gaussian cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def unit_student_t3_cdf(z: float) -> float:
    """Exact closed-form CDF of a unit-variance Student-t(nu=3) random variable X = T_3 / sqrt(3)."""
    val = 0.5 + (1.0 / math.pi) * ((z / (1.0 + z * z)) + math.atan(z))
    return max(0.0, min(1.0, val))


def is_macro_blackout_utc(decision_utc: str | datetime) -> bool:
    """Return True if decision_utc falls within a weekday US macro release blackout window in ET."""
    dt = parse_utc(decision_utc) if isinstance(decision_utc, str) else decision_utc.astimezone(UTC)
    if dt is None:
        return True
    et = dt.astimezone(_EASTERN_TZ)
    if et.weekday() >= 5:
        return False
    hm = et.hour * 60 + et.minute
    # 08:25–08:35 ET (CPI/NFP/PPI/GDP/Claims), 09:55–10:05 ET (ISM/UMich/JOLTS), 13:55–14:40 ET (FOMC)
    return (505 <= hm <= 515) or (595 <= hm <= 605) or (835 <= hm <= 880)


def _parse_optional_positive_finite(raw: float | str | None) -> tuple[bool, float | None]:
    if raw is None or raw == "":
        return True, None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return False, None
    if not math.isfinite(val) or val <= 0.0:
        return False, None
    return True, val


def _parse_optional_nonneg_int(raw: object) -> tuple[bool, int | None]:
    if raw is None or raw == "":
        return True, None
    if isinstance(raw, bool):
        return False, None
    if isinstance(raw, int):
        return (True, raw) if raw >= 0 else (False, None)
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer() or raw < 0.0:
            return False, None
        return True, int(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return True, None
        if not s.isdigit():
            return False, None
        return True, int(s)
    return False, None


@dataclass(frozen=True)
class BrtiTick:
    """Immutable 1-second BRTI observation carrying both source clock and local socket-receipt clock."""

    source_ts_ms: int
    received_at_utc: str
    received_dt: datetime
    value: float
    avg_60s_value: float | None = None
    avg_60s_window_size: int | None = None
    final_15m_avg_value: float | None = None
    final_15m_window_size: int | None = None


class BrtiRingBuffer:
    """Thread-safe bounded BRTI ring buffer enforcing dual-clock receipt causality and clock-skew rejection."""

    def __init__(self, max_seconds: int = 2400, max_skew_ms: int = MAX_SOURCE_RECEIPT_SKEW_MS) -> None:
        self.max_seconds = max(120, int(max_seconds))
        self.max_skew_ms = max(2_000, int(max_skew_ms))
        self._lock = threading.RLock()
        self._ticks: list[BrtiTick] = []
        self._source_keys: list[int] = []

    def __len__(self) -> int:
        with self._lock:
            return len(self._ticks)

    def append(
        self,
        *,
        source_ts_ms: int | None,
        received_at_utc: str,
        value: float | str,
        avg_60s_value: float | str | None = None,
        avg_60s_window_size: int | None = None,
        final_15m_avg_value: float | str | None = None,
        final_15m_window_size: int | None = None,
    ) -> bool:
        """Insert one validated BRTI tick sorted by source_ts_ms; reject corrupt fields or implausible clock skew."""
        if source_ts_ms is None:
            return False
        if isinstance(source_ts_ms, bool) or (isinstance(source_ts_ms, float) and not source_ts_ms.is_integer()):
            return False
        try:
            src_ms = int(source_ts_ms)
        except (TypeError, ValueError):
            return False
        if src_ms <= 0:
            return False
        recv_dt = parse_utc(received_at_utc)
        if recv_dt is None:
            return False
        recv_ms = int(round(recv_dt.timestamp() * 1000.0))
        if abs(src_ms - recv_ms) > self.max_skew_ms:
            return False

        ok_v, v_f = _parse_optional_positive_finite(value)
        if not ok_v or v_f is None:
            return False
        ok_a60, a60 = _parse_optional_positive_finite(avg_60s_value)
        ok_f15, f15 = _parse_optional_positive_finite(final_15m_avg_value)
        ok_w60, w60 = _parse_optional_nonneg_int(avg_60s_window_size)
        ok_w15, w15 = _parse_optional_nonneg_int(final_15m_window_size)
        if not (ok_a60 and ok_f15 and ok_w60 and ok_w15):
            return False

        tick = BrtiTick(
            source_ts_ms=src_ms,
            received_at_utc=received_at_utc,
            received_dt=recv_dt,
            value=v_f,
            avg_60s_value=a60,
            avg_60s_window_size=w60,
            final_15m_avg_value=f15,
            final_15m_window_size=w15,
        )

        with self._lock:
            if not self._ticks or src_ms > self._source_keys[-1]:
                self._ticks.append(tick)
                self._source_keys.append(src_ms)
            else:
                pos = bisect_left(self._source_keys, src_ms)
                if pos < len(self._source_keys) and self._source_keys[pos] == src_ms:
                    return True
                self._ticks.insert(pos, tick)
                self._source_keys.insert(pos, src_ms)

            cutoff_ms = self._source_keys[-1] - self.max_seconds * 1000
            if self._source_keys[0] < cutoff_ms:
                cut_idx = bisect_left(self._source_keys, cutoff_ms)
                if cut_idx > 0:
                    del self._ticks[:cut_idx]
                    del self._source_keys[:cut_idx]
        return True

    def causal_ticks_as_of(self, decision_utc: str) -> list[BrtiTick]:
        """Return ticks ordered by source_ts_ms whose local socket receipt was <= decision_utc."""
        dec_dt = parse_utc(decision_utc)
        if dec_dt is None:
            return []
        with self._lock:
            return [t for t in self._ticks if t.received_dt <= dec_dt]


def _contiguous_1s_sigma(ticks: Sequence[BrtiTick], newest_ms: int, window_seconds: int) -> float:
    cutoff = newest_ms - window_seconds * 1000
    diffs: list[float] = []
    for prev_t, cur_t in zip(ticks, ticks[1:]):
        if cur_t.source_ts_ms < cutoff:
            continue
        dt_ms = cur_t.source_ts_ms - prev_t.source_ts_ms
        if 800 <= dt_ms <= 1200:
            diffs.append(cur_t.value - prev_t.value)
    if len(diffs) < 5:
        return 0.0
    mean_d = sum(diffs) / len(diffs)
    return math.hypot(*((d - mean_d) for d in diffs)) / math.sqrt(len(diffs))


def _conservative_lower_prob(z: float, stress_sigma_mult: float = 1.5) -> float:
    """Registered lower probability bound p_lo(z) for all z in R."""
    if not math.isfinite(z):
        return 0.0
    if z >= 0.0:
        p_g = normal_cdf(z / stress_sigma_mult)
    else:
        p_g = normal_cdf(z * stress_sigma_mult)
    p_t3 = unit_student_t3_cdf(z)
    return max(0.0, min(1.0, min(p_g, p_t3)))


def _optimistic_upper_prob(z: float, stress_sigma_mult: float = 1.5) -> float:
    """Registered upper probability bound p_hi(z) = 1 - p_lo(-z) preserving binary complement duality for all z."""
    if not math.isfinite(z):
        return 1.0
    return max(0.0, min(1.0, 1.0 - _conservative_lower_prob(-z, stress_sigma_mult=stress_sigma_mult)))


def _evaluate_decimal_comparator(settled_dec: Decimal, strike_dec: Decimal, strike_type: str) -> bool:
    if strike_type == "greater_or_equal":
        return settled_dec >= strike_dec
    if strike_type == "greater":
        return settled_dec > strike_dec
    if strike_type == "less_or_equal":
        return settled_dec <= strike_dec
    if strike_type == "less":
        return settled_dec < strike_dec
    raise ValueError(f"Unsupported strike_type: {strike_type!r}")


def compute_settlement_fair_value(
    *,
    ring: BrtiRingBuffer,
    decision_utc: str,
    close_time_utc: str,
    floor_strike: float,
    strike_type: str = "greater_or_equal",
    round_digits: int = 2,
    vr_factor: float = 1.25,
    annualized_vol_floor: float = 0.60,
    max_brti_age_seconds: float = 1.5,
    max_avg60_discrepancy_usd: float = 2.50,
    jump_shock_sigma_mult: float = 4.0,
) -> dict[str, Any]:
    """Compute strictly causal [T-60s, T) settlement accumulator state and tail-robust p_lo / p_hi bounds."""
    if strike_type not in SUPPORTED_STRIKE_TYPES:
        return {"eligible_data": False, "reason": f"unsupported_strike_type ({strike_type})"}
    try:
        strike_val = float(floor_strike)
        r_digits = int(round_digits)
    except (TypeError, ValueError):
        return {"eligible_data": False, "reason": "invalid_timestamps_or_strike"}
    if not math.isfinite(strike_val) or strike_val <= 0.0 or not (0 <= r_digits <= 6):
        return {"eligible_data": False, "reason": "invalid_timestamps_or_strike"}

    dec_dt = parse_utc(decision_utc)
    close_dt = parse_utc(close_time_utc)
    if dec_dt is None or close_dt is None:
        return {"eligible_data": False, "reason": "invalid_timestamps_or_strike"}

    sec_to_close = (close_dt - dec_dt).total_seconds()
    if sec_to_close <= 0.0:
        return {"eligible_data": False, "reason": "market_already_closed", "seconds_to_close": sec_to_close}

    ticks = ring.causal_ticks_as_of(decision_utc)
    if len(ticks) < 10:
        return {"eligible_data": False, "reason": "insufficient_brti_warmup_ticks", "ticks_count": len(ticks)}

    latest = ticks[-1]
    dec_ms = dec_dt.timestamp() * 1000.0
    source_age_s = (dec_ms - latest.source_ts_ms) / 1000.0
    receipt_age_s = (dec_dt - latest.received_dt).total_seconds()
    if source_age_s > max_brti_age_seconds or receipt_age_s > max_brti_age_seconds or source_age_s < -2.0:
        return {
            "eligible_data": False,
            "reason": f"stale_or_skewed_brti_tick (source_age={source_age_s:.2f}s)",
            "source_age_seconds": round(source_age_s, 3),
        }

    sig_60 = _contiguous_1s_sigma(ticks, latest.source_ts_ms, 60)
    sig_300 = _contiguous_1s_sigma(ticks, latest.source_ts_ms, 300)
    sig_1800 = _contiguous_1s_sigma(ticks, latest.source_ts_ms, 1800)
    seconds_per_year = 365.25 * 86400.0
    sig_floor = latest.value * (annualized_vol_floor / math.sqrt(seconds_per_year))
    sig_raw = max(sig_60, sig_300, sig_1800, sig_floor)
    sig_eff = math.sqrt(max(1.0, vr_factor)) * sig_raw

    # Check 1-second and exact 5-second (closest tick within 5000ms ± 500ms) jump shock circuit breaker
    dt_1s = latest.source_ts_ms - ticks[-2].source_ts_ms
    jump_1s = abs(latest.value - ticks[-2].value) if (0 < dt_1s <= 1500) else 0.0
    best_ref_5s: BrtiTick | None = None
    best_err_5s = 10_000
    for prev_t in reversed(ticks[:-1]):
        dt_5 = latest.source_ts_ms - prev_t.source_ts_ms
        if dt_5 < 4500:
            continue
        if dt_5 > 5500:
            break
        err_5 = abs(dt_5 - 5000)
        if err_5 < best_err_5s:
            best_err_5s = err_5
            best_ref_5s = prev_t

    jump_5s = abs(latest.value - best_ref_5s.value) if best_ref_5s is not None else 0.0
    dt_5s_seconds = ((latest.source_ts_ms - best_ref_5s.source_ts_ms) / 1000.0) if best_ref_5s is not None else 5.0
    jump_shock = (jump_1s > jump_shock_sigma_mult * sig_eff) or (
        best_ref_5s is not None and jump_5s > jump_shock_sigma_mult * math.sqrt(max(1.0, dt_5s_seconds)) * sig_eff
    )

    # Cross-check own [source_ts_ms - 60,000, source_ts_ms) 60-slot average against Kalshi avg_60s_value
    avg60_start_ms = latest.source_ts_ms - 60_000
    avg60_slots: dict[int, float] = {}
    for t in ticks:
        if avg60_start_ms <= t.source_ts_ms < latest.source_ts_ms:
            s_idx = int((t.source_ts_ms - avg60_start_ms) // 1000)
            if 0 <= s_idx < 60:
                avg60_slots[s_idx] = t.value
    avg60_cov = len(avg60_slots)
    avg60_discrepancy: float | None = None
    avg60_verified = False
    if latest.avg_60s_value is not None and latest.avg_60s_window_size == 60:
        ring_span_ms = latest.source_ts_ms - ticks[0].source_ts_ms
        if ring_span_ms >= 60_000 and avg60_cov < 60:
            return {
                "eligible_data": False,
                "reason": f"incomplete_avg60_ring_coverage ({avg60_cov}/60)",
                "avg60_coverage_slots": avg60_cov,
                "avg60_verified": False,
            }
        if avg60_cov == 60:
            own_60 = sum(avg60_slots.values()) / 60.0
            avg60_discrepancy = abs(own_60 - latest.avg_60s_value)
            if avg60_discrepancy > max_avg60_discrepancy_usd:
                return {
                    "eligible_data": False,
                    "reason": f"avg60_consistency_mismatch (${avg60_discrepancy:.2f})",
                    "avg60_discrepancy_usd": round(avg60_discrepancy, 4),
                    "avg60_coverage_slots": avg60_cov,
                    "avg60_verified": False,
                }
            avg60_verified = True

    # Exact Kalshi settlement accumulator over half-open [T - 60,000 ms, T)
    close_ms = int(round(close_dt.timestamp() * 1000.0))
    win_start_ms = close_ms - 60_000
    slot_map: dict[int, float] = {}
    for t in ticks:
        if win_start_ms <= t.source_ts_ms < close_ms:
            slot_idx = int((t.source_ts_ms - win_start_ms) // 1000)
            if 0 <= slot_idx < 60:
                slot_map[slot_idx] = t.value

    k_locked = len(slot_map)
    m_rem = 60 - k_locked
    locked_sum = sum(slot_map.values())

    if latest.source_ts_ms >= win_start_ms:
        expected_slots = min(60, int((min(latest.source_ts_ms, close_ms - 1) - win_start_ms) // 1000) + 1)
    else:
        expected_slots = 0
    missing_slots = max(0, expected_slots - k_locked)

    quantum_dec = Decimal(10) ** (-r_digits)
    try:
        strike_dec = Decimal(str(strike_val)).quantize(quantum_dec, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return {"eligible_data": False, "reason": "invalid_decimal_quantization"}
    quantized_strike_val = float(strike_dec)
    half_q = 0.5 * (10.0 ** (-r_digits))
    if strike_type == "greater_or_equal":
        eff_threshold = quantized_strike_val - half_q
    elif strike_type == "greater":
        eff_threshold = quantized_strike_val + half_q
    elif strike_type == "less_or_equal":
        eff_threshold = quantized_strike_val + half_q
    else:  # "less"
        eff_threshold = quantized_strike_val - half_q

    # Deterministic fully-locked settlement when all 60 slots in [T-60s, T) are causally known
    if k_locked == 60 and m_rem == 0 and missing_slots == 0:
        try:
            settled_dec = (
                sum((Decimal(str(v)) for v in slot_map.values()), Decimal(0)) / Decimal(60)
            ).quantize(quantum_dec, rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return {"eligible_data": False, "reason": "invalid_decimal_quantization"}
        yes_wins = _evaluate_decimal_comparator(settled_dec, strike_dec, strike_type)
        proj_avg = float(settled_dec)
        p_y_lo = 1.0 if yes_wins else 0.0
        p_y_hi = p_y_lo
        p_n_lo = 0.0 if yes_wins else 1.0
        p_n_hi = p_n_lo
        gap_signed = (proj_avg - eff_threshold) if strike_type.startswith("greater") else (eff_threshold - proj_avg)
        return {
            "eligible_data": True,
            "reason": None,
            "fully_locked_deterministic": True,
            "flip_impossible": True,
            "spot": round(latest.value, 4),
            "source_ts_ms": latest.source_ts_ms,
            "source_age_seconds": round(source_age_s, 3),
            "seconds_to_close": round(sec_to_close, 3),
            "locked_ticks_count": 60,
            "remaining_ticks_count": 0,
            "missing_locked_slots": 0,
            "projected_settlement_avg": proj_avg,
            "effective_strike_threshold": eff_threshold,
            "required_remaining_mean": eff_threshold,
            "required_flip_move_usd": None,
            "abs_projected_gap_usd": abs(proj_avg - eff_threshold),
            "sigma_1s_60": round(sig_60, 4),
            "sigma_1s_300": round(sig_300, 4),
            "sigma_1s_1800": round(sig_1800, 4),
            "sigma_1s_floor": round(sig_floor, 4),
            "sigma_1s_effective": round(sig_eff, 4),
            "settlement_std_usd": 0.0,
            "z_yes": 100.0 if yes_wins else -100.0,
            "z_no": -100.0 if yes_wins else 100.0,
            "p_yes_lower": p_y_lo,
            "p_yes_upper": p_y_hi,
            "p_no_lower": p_n_lo,
            "p_no_upper": p_n_hi,
            "jump_shock_detected": jump_shock,
            "jump_5s_coverage_ok": best_ref_5s is not None,
            "macro_blackout_active": is_macro_blackout_utc(dec_dt),
            "avg60_verified": avg60_verified,
            "avg60_discrepancy_usd": round(avg60_discrepancy, 4) if avg60_discrepancy is not None else None,
            "avg60_coverage_slots": avg60_cov,
            "signed_clearance_yes_usd": gap_signed,
        }

    if sec_to_close <= 60.0 and m_rem > 0:
        proj_avg = (locked_sum + m_rem * latest.value) / 60.0
        req_rem_mean = (60.0 * eff_threshold - locked_sum) / m_rem
        req_flip_move = abs(req_rem_mean - latest.value)
        var_avg = (sig_eff ** 2) * ((m_rem * (m_rem + 1) * (2 * m_rem + 1)) / (6.0 * 3600.0))
        if missing_slots > 0:
            var_avg += (sig_eff ** 2) * missing_slots
    else:
        proj_avg = latest.value
        req_rem_mean = eff_threshold
        req_flip_move = abs(latest.value - eff_threshold)
        h_steps = max(61.0, math.ceil(sec_to_close))
        var_avg = (sig_eff ** 2) * ((h_steps - 60.0) + (60.0 * 61.0 * 121.0) / (6.0 * 3600.0))

    std_avg = max(0.05, math.sqrt(var_avg))
    if strike_type in ("less", "less_or_equal"):
        gap_yes = eff_threshold - proj_avg
    else:
        gap_yes = proj_avg - eff_threshold

    z_yes = gap_yes / std_avg
    z_no = -z_yes

    return {
        "eligible_data": True,
        "reason": None,
        "fully_locked_deterministic": False,
        "flip_impossible": False,
        "spot": round(latest.value, 4),
        "source_ts_ms": latest.source_ts_ms,
        "source_age_seconds": round(source_age_s, 3),
        "seconds_to_close": round(sec_to_close, 3),
        "locked_ticks_count": k_locked,
        "remaining_ticks_count": m_rem,
        "missing_locked_slots": missing_slots,
        "projected_settlement_avg": proj_avg,
        "effective_strike_threshold": eff_threshold,
        "required_remaining_mean": req_rem_mean,
        "required_flip_move_usd": req_flip_move,
        "abs_projected_gap_usd": abs(proj_avg - eff_threshold),
        "sigma_1s_60": round(sig_60, 4),
        "sigma_1s_300": round(sig_300, 4),
        "sigma_1s_1800": round(sig_1800, 4),
        "sigma_1s_floor": round(sig_floor, 4),
        "sigma_1s_effective": round(sig_eff, 4),
        "settlement_std_usd": std_avg,
        "z_yes": z_yes,
        "z_no": z_no,
        "p_yes_lower": _conservative_lower_prob(z_yes),
        "p_yes_upper": _optimistic_upper_prob(z_yes),
        "p_no_lower": _conservative_lower_prob(z_no),
        "p_no_upper": _optimistic_upper_prob(z_no),
        "jump_shock_detected": jump_shock,
        "jump_5s_coverage_ok": best_ref_5s is not None,
        "macro_blackout_active": is_macro_blackout_utc(dec_dt),
        "avg60_verified": avg60_verified,
        "avg60_discrepancy_usd": round(avg60_discrepancy, 4) if avg60_discrepancy is not None else None,
        "avg60_coverage_slots": avg60_cov,
        "signed_clearance_yes_usd": gap_yes,
    }


def _clopper_pearson_upper_loss_bound(losses: int, total: int, alpha: float = 0.05) -> float:
    """Exact fixed-sample one-sided (1 - alpha) Clopper-Pearson upper bound (diagnostic companion)."""
    if total <= 0:
        return 1.0
    if losses >= total:
        return 1.0
    if losses == 0:
        return 1.0 - (alpha ** (1.0 / total))

    def cdf_le(q: float) -> float:
        if q <= 0.0:
            return 1.0
        if q >= 1.0:
            return 0.0
        log1m = math.log(1.0 - q)
        logq = math.log(q)
        s = 0.0
        for j in range(losses + 1):
            log_pmf = (
                math.lgamma(total + 1)
                - math.lgamma(j + 1)
                - math.lgamma(total - j + 1)
                + j * logq
                + (total - j) * log1m
            )
            s += math.exp(log_pmf)
        return s

    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if cdf_le(mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def _anytime_ville_upper_loss_bound(losses: int, total: int, alpha: float = 0.05) -> float:
    """Time-uniform (1 - alpha) upper confidence sequence on Bernoulli loss rate via 3-point Ville mixture."""
    if total <= 0 or losses >= total:
        return 1.0
    target_log = math.log(1.0 / max(1e-12, alpha))
    c_grid = (0.05, 0.25, 0.50)

    def log_mixture_e(q0: float) -> float:
        if q0 <= 0.0:
            return -math.inf
        if q0 >= 1.0:
            return math.inf
        log1m_q0 = math.log(1.0 - q0)
        logs: list[float] = []
        for c in c_grid:
            term = (losses * math.log(c) if losses > 0 else 0.0) + (total - losses) * (
                math.log(1.0 - c * q0) - log1m_q0
            )
            logs.append(term)
        m_max = max(logs)
        return m_max + math.log(sum(math.exp(x - m_max) for x in logs) / len(c_grid))

    lo = losses / total
    hi = 1.0 - 1e-12
    if log_mixture_e(hi) < target_log:
        return 1.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if log_mixture_e(mid) < target_log:
            lo = mid
        else:
            hi = mid
    return hi


def evaluate_qualification_gate(
    episodes: Sequence[dict[str, Any]],
    *,
    num_registered_policies: int = 1,
    alpha: float = 0.05,
    min_distinct_utc_days: int = 30,
    max_single_day_share: float = 0.20,
    min_margin_per_contract: float = 0.002,
    max_harm_losses_first_100: int = 3,
    latched_harm_stop: bool = False,
    experiment_first_100_losses: int | None = None,
) -> dict[str, Any]:
    """Evaluate forward-only statistical qualification using continuous-shortfall supermartingale, log e-process & Ville CS."""
    n = len(episodes)
    if n == 0:
        eff_first_100_0 = int(experiment_first_100_losses) if experiment_first_100_losses is not None else 0
        harm_stop_0 = bool(latched_harm_stop or (eff_first_100_0 >= max_harm_losses_first_100))
        return {
            "qualified": False,
            "reason": f"harm_stop_triggered ({eff_first_100_0}_losses_in_first_100)" if harm_stop_0 else "no_forward_episodes",
            "episodes": 0,
            "wins": 0,
            "losses": 0,
            "flat": 0,
            "first_100_losses": eff_first_100_0,
            "distinct_utc_days": 0,
            "max_single_day_share": 0.0,
            "total_net_pnl_usd": 0.0,
            "avg_win_usd": None,
            "avg_loss_usd": None,
            "max_drawdown_usd": 0.0,
            "supermartingale_surplus_usd": -417.0,
            "log_e_process": 0.0,
            "e_process_value": 1.0,
            "anytime_loss_upper_95": 1.0,
            "clopper_pearson_loss_upper_95": 1.0,
            "one_more_loss_surplus_usd": 0.0,
            "harm_stop_triggered": harm_stop_0,
            "auto_promote_live": False,
        }

    def _ep_utc_key(raw_ts: object) -> tuple[int, datetime, str]:
        s = str(raw_ts or "")
        dt = parse_utc(s)
        if dt is not None:
            return (0, dt, "")
        return (1, datetime.max.replace(tzinfo=UTC), s)

    # Order strictly by completion_ordinal, preserving legacy unnumbered completion slots ahead of numbered ordinals > 1
    numbered_items = sorted(
        [(idx, ep) for idx, ep in enumerate(episodes) if ep.get("completion_ordinal") is not None],
        key=lambda item: (
            int(item[1]["completion_ordinal"]),
            _ep_utc_key(item[1].get("closed_at_utc") or item[1].get("opened_at_utc")),
            str(item[1].get("episode_id") or ""),
            item[0],
        ),
    )
    unnumbered_items = sorted(
        [(idx, ep) for idx, ep in enumerate(episodes) if ep.get("completion_ordinal") is None],
        key=lambda item: (
            _ep_utc_key(item[1].get("closed_at_utc") or item[1].get("opened_at_utc")),
            _ep_utc_key(item[1].get("opened_at_utc")),
            str(item[1].get("episode_id") or ""),
            item[0],
        ),
    )
    if numbered_items and unnumbered_items:
        lead_slots = max(0, int(numbered_items[0][1]["completion_ordinal"]) - 1)
        ordered = unnumbered_items[:lead_slots] + numbered_items + unnumbered_items[lead_slots:]
    elif numbered_items:
        ordered = numbered_items
    else:
        ordered = unnumbered_items

    def _round4_dec(val: Decimal) -> float:
        return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))

    m_face = max(100.0, max(float(ep.get("filled_qty") or 100.0) for _, ep in ordered))
    total_pnl_dec = Decimal("0")
    peak_pnl_dec = Decimal("0")
    max_drawdown_dec = Decimal("0")
    gross_margin_sum = 0.0
    shortfall_units_sum = 0.0
    wins_count = 0
    losses_count = 0
    first_100_losses = 0
    max_catastrophe_dec = Decimal("0")
    wins_sum_dec = Decimal("0")
    losses_abs_sum_dec = Decimal("0")
    day_counts: dict[str, int] = {}
    log_e = 0.0

    for comp_idx, (_, ep) in enumerate(ordered):
        q_face = float(ep.get("filled_qty") or 100.0)
        c_in_dec = Decimal(str(ep.get("committed_cash_usd") if ep.get("committed_cash_usd") is not None else "0"))
        pnl_dec = Decimal(str(ep.get("net_pnl_usd") if ep.get("net_pnl_usd") is not None else "0"))
        c_in = float(c_in_dec)
        pnl = float(pnl_dec)
        realized_proceeds = (
            float(Decimal(str(ep["realized_net_proceeds_usd"])))
            if ep.get("realized_net_proceeds_usd") is not None
            else float(c_in_dec + pnl_dec)
        )
        day = str(ep.get("opened_at_utc") or "")[:10]
        if day:
            day_counts[day] = day_counts.get(day, 0) + 1

        total_pnl_dec += pnl_dec
        if total_pnl_dec > peak_pnl_dec:
            peak_pnl_dec = total_pnl_dec
        dd_dec = peak_pnl_dec - total_pnl_dec
        if dd_dec > max_drawdown_dec:
            max_drawdown_dec = dd_dec
        gross_margin_sum += q_face - c_in - min_margin_per_contract * q_face
        # Continuous bounded shortfall X_i = (Q_i - R_i) / M_face in [0, 1]: exact for both settlement holds and early exits!
        x_i = max(0.0, min(1.0, (q_face - realized_proceeds) / m_face))
        shortfall_units_sum += x_i
        cat_dec = max(c_in_dec, abs(pnl_dec) if pnl_dec < Decimal("0") else Decimal("0"))
        if cat_dec > max_catastrophe_dec:
            max_catastrophe_dec = cat_dec

        if pnl_dec < Decimal("0"):
            losses_count += 1
            if comp_idx < 100:
                first_100_losses += 1
            losses_abs_sum_dec += abs(pnl_dec)
        elif pnl_dec > Decimal("0"):
            wins_count += 1
            wins_sum_dec += pnl_dec

        hurdle_i = min_margin_per_contract * q_face
        denom_i = c_in + hurdle_i
        if c_in > 0.0 and denom_i > 0.0:
            # Null-exact predictable exposure D_i = C_i + H_i keeps worst loss r_i == -1.0 identically without clipping!
            excess_ret_i = (pnl - hurdle_i) / denom_i
            step_mult = 1.0 + 0.50 * excess_ret_i
            log_e += math.log(step_mult) if step_mult > 0.0 else float("-inf")

    m_pol = max(1, int(num_registered_policies))
    lambdas = (0.25, 1.0, 4.0)
    u_bound = min(
        (math.log((3.0 * m_pol) / alpha) + lam * shortfall_units_sum) / (1.0 - math.exp(-lam))
        for lam in lambdas
    )
    supermartingale_surplus = gross_margin_sum - m_face * u_bound
    one_more_loss_surplus_dec = total_pnl_dec - max_catastrophe_dec

    avg_w_dec = (wins_sum_dec / Decimal(wins_count)) if wins_count > 0 else None
    avg_l_dec = (losses_abs_sum_dec / Decimal(losses_count)) if losses_count > 0 else None
    avg_w = float(avg_w_dec) if avg_w_dec is not None else 1.50
    avg_l = float(avg_l_dec) if avg_l_dec is not None else max(float(max_catastrophe_dec), 95.0)
    q_star = avg_w / (avg_w + avg_l) if (avg_w + avg_l) > 0.0 else 0.0
    q_upper_anytime = _anytime_ville_upper_loss_bound(losses_count, n, alpha=(alpha / m_pol))
    q_upper_cp = _clopper_pearson_upper_loss_bound(losses_count, n, alpha=alpha)

    distinct_days = len(day_counts)
    max_day_frac = (max(day_counts.values()) / n) if day_counts else 1.0
    eff_first_100_losses = (
        int(experiment_first_100_losses)
        if experiment_first_100_losses is not None
        else first_100_losses
    )
    harm_stop = bool(latched_harm_stop or (eff_first_100_losses >= max_harm_losses_first_100))
    target_log_e = math.log(m_pol / alpha)
    e_val_finite = math.exp(min(log_e, 700.0))

    reasons: list[str] = []
    if harm_stop:
        reasons.append(f"harm_stop_triggered ({eff_first_100_losses}_losses_in_first_100)")
    if supermartingale_surplus <= 0.0:
        reasons.append(f"supermartingale_surplus_non_positive ({supermartingale_surplus:.2f})")
    if log_e < target_log_e:
        reasons.append(f"e_process_below_threshold ({e_val_finite:.2f}<{m_pol / alpha:.1f})")
    if q_upper_anytime >= 0.80 * q_star:
        reasons.append(f"anytime_loss_bound_too_high ({q_upper_anytime:.4f}>={0.80 * q_star:.4f})")
    if one_more_loss_surplus_dec <= Decimal("0"):
        reasons.append(f"fails_one_more_loss_test ({_round4_dec(one_more_loss_surplus_dec):.2f})")
    if distinct_days < min_distinct_utc_days:
        reasons.append(f"insufficient_distinct_utc_days ({distinct_days}/{min_distinct_utc_days})")
    if max_day_frac > max_single_day_share:
        reasons.append(f"single_day_concentration_exceeds_20pct ({max_day_frac:.2%})")

    return {
        "qualified": len(reasons) == 0,
        "reason": "passed_all_time_uniform_qualification_gates" if not reasons else "; ".join(reasons),
        "episodes": n,
        "wins": wins_count,
        "losses": losses_count,
        "flat": max(0, n - wins_count - losses_count),
        "first_100_losses": eff_first_100_losses,
        "harm_stop_triggered": harm_stop,
        "distinct_utc_days": distinct_days,
        "max_single_day_share": round(max_day_frac, 4),
        "total_net_pnl_usd": _round4_dec(total_pnl_dec),
        "avg_win_usd": _round4_dec(avg_w_dec) if avg_w_dec is not None else None,
        "avg_loss_usd": _round4_dec(avg_l_dec) if avg_l_dec is not None else None,
        "max_drawdown_usd": _round4_dec(max_drawdown_dec),
        "supermartingale_upper_loss_units": round(u_bound, 4),
        "supermartingale_surplus_usd": round(supermartingale_surplus, 4),
        "log_e_process": log_e if math.isfinite(log_e) else -1e9,
        "e_process_value": e_val_finite,
        "e_process_capped": log_e > 700.0,
        "break_even_loss_rate_q_star": round(q_star, 6),
        "anytime_loss_upper_95": round(q_upper_anytime, 6),
        "clopper_pearson_loss_upper_95": round(q_upper_cp, 6),
        "one_more_loss_surplus_usd": _round4_dec(one_more_loss_surplus_dec),
        "auto_promote_live": False,
    }
