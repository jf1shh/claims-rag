"""Small statistics for evaluation runs (stdlib only, deterministic).

The golden set is a few dozen questions scored by a language model, so a mean on its own
says little: two runs of the same system differ. These helpers put an interval on a mean
and on the difference between two runs, by resampling the questions (a percentile
bootstrap). The seed is fixed, so the same results file always gives the same interval.

What an interval here does and does not cover: it reflects which questions happen to be in
the set. It does not cover judge noise on a single question (see `spread`, which needs
repeated judging) or questions the set does not contain.
"""
from __future__ import annotations

import random
import statistics
from typing import Iterable, Sequence

SEED = 20261204
RESAMPLES = 2000


def numbers(values: Iterable) -> list[float]:
    """The scored values: real numbers only (a failed judging is None, never 0)."""
    return [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]


def mean(values: Iterable, digits: int = 3):
    scored = numbers(values)
    return round(statistics.fmean(scored), digits) if scored else None


def bootstrap_ci(values: Iterable, *, level: float = 0.95, resamples: int = RESAMPLES, seed: int = SEED,
                 digits: int = 3):
    """Percentile bootstrap interval for the mean of `values`, as `[low, high]`.

    None with fewer than two scored values: one value has no spread to resample."""
    scored = numbers(values)
    if len(scored) < 2:
        return None
    rng = random.Random(seed)
    size = len(scored)
    means = sorted(statistics.fmean(rng.choices(scored, k=size)) for _ in range(resamples))
    tail = (1.0 - level) / 2.0
    low = means[int(tail * (resamples - 1))]
    high = means[int(round((1.0 - tail) * (resamples - 1)))]
    return [round(low, digits) + 0.0, round(high, digits) + 0.0]


def spread(runs: Sequence, digits: int = 3):
    """Sample standard deviation of repeated scores of one answer; None with fewer than two."""
    scored = numbers(runs)
    return round(statistics.stdev(scored), digits) if len(scored) >= 2 else None


def paired(old_rows: Iterable[dict], new_rows: Iterable[dict], metric: str) -> list[tuple[str, float, float]]:
    """`(id, old, new)` for every question scored on `metric` in both runs, in the old run's order."""
    new_by_id = {row.get("id"): row for row in new_rows}
    pairs = []
    for row in old_rows:
        other = new_by_id.get(row.get("id"))
        if other is None:
            continue
        old_value, new_value = numbers([row.get(metric)]), numbers([other.get(metric)])
        if old_value and new_value:
            pairs.append((row["id"], old_value[0], new_value[0]))
    return pairs


def paired_difference(pairs: Sequence[tuple[str, float, float]], *, level: float = 0.95,
                      resamples: int = RESAMPLES, seed: int = SEED, digits: int = 3) -> dict:
    """Mean of `new - old` over the same questions, with a bootstrap interval.

    `verdict` is `higher` or `lower` only when the whole interval is on one side of zero,
    `no_detectable_change` when it contains zero, and `too_few` under five pairs."""
    differences = [new - old for _id, old, new in pairs]
    result = {"n": len(differences), "mean_difference": None, "ci95": None, "verdict": "too_few"}
    if not differences:
        return result
    result["mean_difference"] = round(statistics.fmean(differences), digits) + 0.0  # never "-0.0"
    if len(differences) < 5:
        return result
    interval = bootstrap_ci(differences, level=level, resamples=resamples, seed=seed, digits=digits)
    result["ci95"] = interval
    if interval[0] > 0:
        result["verdict"] = "higher"
    elif interval[1] < 0:
        result["verdict"] = "lower"
    else:
        result["verdict"] = "no_detectable_change"
    return result
