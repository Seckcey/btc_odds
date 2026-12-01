#!/usr/bin/env python3
"""Discrete Gaussian final-average diagnostic; not a calibrated trading model.

Pure standard library. No networking, credentials, order API, or trading.
Run `python candidate_model.py --self-test` for mathematical sanity checks.

The caller supplies the effective comparison threshold. Exchange decimal
rounding, data gaps, jumps, calibration, and execution are deliberately not
invented here. See RESEARCH_DESIGN.md for model assumptions and derivation.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import math
from statistics import NormalDist
from typing import Sequence


@dataclass(frozen=True)
class AverageDiagnostic:
    observed_count: int
    remaining_count: int
    conditional_mean: float
    conditional_std: float
    probability_at_least_threshold: float
    probability_strictly_above_threshold: float
    required_remaining_average: float | None


def gaussian_average_diagnostic(
    observed_samples: Sequence[float],
    current_benchmark: float,
    future_sample_offsets_seconds: Sequence[float],
    effective_threshold: float,
    sigma_dollars_per_sqrt_second: float,
    drift_dollars_per_second: float = 0.0,
    total_samples: int = 60,
) -> AverageDiagnostic:
    """Condition an equally weighted final average on known samples.

    Future sample j has value current + drift*t_j + sigma*W(t_j).
    Offsets are measured from the current observation/decision, strictly
    positive and increasing. Irregular spacing is supported. Sigma is the
    volatility of Brownian increments, not standard deviation of price levels.

    An effective threshold must be supplied after independently verifying any
    contract rounding transformation. Returned probabilities are raw Gaussian
    diagnostics; they are not empirical confidence or proof of calibration.
    """
    if isinstance(total_samples, bool) or not isinstance(total_samples, int):
        raise ValueError("total_samples must be a positive integer")
    if total_samples <= 0:
        raise ValueError("total_samples must be a positive integer")
    observed = tuple(float(x) for x in observed_samples)
    future = tuple(float(t) for t in future_sample_offsets_seconds)
    current = float(current_benchmark)
    threshold = float(effective_threshold)
    sigma = float(sigma_dollars_per_sqrt_second)
    drift = float(drift_dollars_per_second)
    if not all(math.isfinite(x) for x in (*observed, *future, current, threshold, sigma, drift)):
        raise ValueError("all numerical inputs must be finite")
    if sigma < 0:
        raise ValueError("sigma must be nonnegative")
    if len(observed) + len(future) != total_samples:
        raise ValueError("observed and future sample counts must sum to total_samples")
    if any(t <= 0 for t in future):
        raise ValueError("future sample offsets must be strictly positive")
    if any(b <= a for a, b in zip(future, future[1:])):
        raise ValueError("future sample offsets must be strictly increasing")

    remaining = len(future)
    observed_sum = math.fsum(observed)
    mean = (observed_sum + remaining * current + drift * math.fsum(future)) / total_samples
    increments = tuple(b - a for a, b in zip((0.0, *future[:-1]), future))
    variance_weight = math.fsum(
        (remaining - j) ** 2 * delta for j, delta in enumerate(increments)
    )
    standard_deviation = sigma * math.sqrt(variance_weight) / total_samples
    if standard_deviation == 0:
        probability_ge = float(mean >= threshold)
        probability_gt = float(mean > threshold)
    else:
        probability_ge = NormalDist().cdf((mean - threshold) / standard_deviation)
        probability_gt = probability_ge  # A continuous Gaussian has no atom at equality.
    required = (
        (total_samples * threshold - observed_sum) / remaining
        if remaining else None
    )
    return AverageDiagnostic(
        observed_count=len(observed),
        remaining_count=remaining,
        conditional_mean=mean,
        conditional_std=standard_deviation,
        probability_at_least_threshold=probability_ge,
        probability_strictly_above_threshold=probability_gt,
        required_remaining_average=required,
    )


def run_sanity_checks() -> None:
    # All observations known: equality differs for >= and >.
    settled = gaussian_average_diagnostic([100.0] * 60, 100.0, [], 100.0, 10.0)
    assert settled.conditional_std == 0
    assert settled.probability_at_least_threshold == 1
    assert settled.probability_strictly_above_threshold == 0

    # Unobserved, symmetric, zero drift: probability is exactly one half.
    symmetric = gaussian_average_diagnostic([], 100.0, range(1, 61), 100.0, 2.0)
    assert symmetric.probability_at_least_threshold == 0.5
    expected_variance = 4.0 * 60 * 61 * 121 / (6 * 60**2)
    assert math.isclose(symmetric.conditional_std**2, expected_variance, rel_tol=1e-12)

    # Independent-increment and covariance formulations must agree.
    offsets = (0.25, 1.75, 4.0)
    irregular = gaussian_average_diagnostic([100.0], 100.0, offsets, 100.0, 3.0, total_samples=4)
    covariance_variance = 9.0 * sum(min(a, b) for a in offsets for b in offsets) / 16.0
    assert math.isclose(irregular.conditional_std**2, covariance_variance, rel_tol=1e-12)

    # Required-remaining-average example from the research design.
    partial = gaussian_average_diagnostic([100100.0] * 40, 100000.0, range(1, 21), 100000.0, 20.0)
    assert math.isclose(partial.required_remaining_average, 99800.0)
    assert partial.probability_at_least_threshold > 0.5

    # More volatility need not mean a better YES bet: fixed positive distance
    # with greater uncertainty moves the diagnostic probability toward 0.5.
    more_volatile = gaussian_average_diagnostic([100100.0] * 40, 100000.0, range(1, 21), 100000.0, 40.0)
    assert 0.5 < more_volatile.probability_at_least_threshold < partial.probability_at_least_threshold

    # Positive drift changes the mean by drift * sum(future offsets) / N.
    drifting = gaussian_average_diagnostic([], 100.0, range(1, 61), 100.0, 2.0, 0.1)
    assert math.isclose(drifting.conditional_mean - symmetric.conditional_mean, 3.05)

    # Reject data states that could quietly generate misleading probabilities.
    invalid_cases = [
        dict(observed_samples=[100.0] * 59, future_sample_offsets_seconds=[0.0]),
        dict(observed_samples=[100.0] * 58, future_sample_offsets_seconds=[2.0, 1.0]),
        dict(observed_samples=[100.0] * 59, future_sample_offsets_seconds=[]),
        dict(observed_samples=[100.0] * 59, future_sample_offsets_seconds=[float("nan")]),
    ]
    for case in invalid_cases:
        try:
            gaussian_average_diagnostic(
                current_benchmark=100.0,
                effective_threshold=100.0,
                sigma_dollars_per_sqrt_second=2.0,
                **case,
            )
        except ValueError:
            pass
        else:
            raise AssertionError("invalid sample state was accepted")
    print("Passed: deterministic ties, symmetry, regular/irregular covariance, partial average, volatility effect, drift, invalid inputs.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run mathematical sanity checks")
    args = parser.parse_args()
    if args.self_test:
        run_sanity_checks()
        return
    example = gaussian_average_diagnostic(
        observed_samples=[100100.0] * 40,
        current_benchmark=100000.0,
        future_sample_offsets_seconds=range(1, 21),
        effective_threshold=100000.0,
        sigma_dollars_per_sqrt_second=20.0,
    )
    print(json.dumps({
        "status": "Synthetic diagnostic only; no fitted model, live data, or trade.",
        "example": asdict(example),
    }, indent=2))


if __name__ == "__main__":
    main()
