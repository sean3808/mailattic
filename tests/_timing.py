"""Shared in-process relative-timing helpers for performance guard tests.

Timing is compared inside one process (growth between two input sizes, or
against a linear control), never against an absolute number of seconds: a
hosted runner or coverage tracing generally slows both sides alike, reducing
the effect of load on the ratio (#104, #114).
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

import pytest

# Doubling the input costs ~2x when linear and ~4x when quadratic; 3.0 sits
# between the two. A quadratic term trips it once it costs about twice the
# linear work at the larger size.
DOUBLING_MAX_RATIO = 3.0
_REPEATS = 5
_ROUNDS = 3


def report(request: pytest.FixtureRequest, message: str) -> None:
    """Print once into the run output even when pytest captures stdout (E4)."""
    reporter = request.config.pluginmanager.getplugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(message)
    else:
        print(message)


def _seconds(fn: Callable[[], object]) -> float:
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start


def _round_ratio(
    subject: Callable[[], object], baseline: Callable[[], object]
) -> float:
    best_subject = best_baseline = float("inf")
    for _ in range(_REPEATS):
        best_subject = min(best_subject, _seconds(subject))
        best_baseline = min(best_baseline, _seconds(baseline))
    return best_subject / max(best_baseline, 1e-9)


def time_ratio(
    subject: Callable[[], object],
    baseline: Callable[[], object],
    *,
    max_ratio: float = DOUBLING_MAX_RATIO,
) -> float:
    """Return the lowest ratio from up to ``_ROUNDS`` independent rounds.

    The two sides are timed alternately, so a slow stretch on a shared runner
    hits both; each side's minimum filters the remaining scheduler noise.
    Retry only when a round exceeds the limit. A quadratic term is structural
    and present in every round, so re-measuring cannot remove it; runner noise
    only occasionally pushes a single round over the limit. The same applies
    to guard-versus-control comparisons. A ratio marginally above the limit
    does have more chances to pass. Collecting once up front and pausing
    the collector for the whole loop (as ``timeit`` does) keeps a full
    collection from landing inside one side of the ratio.
    """
    gc.collect()
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        best_ratio = float("inf")
        for _ in range(_ROUNDS):
            best_ratio = min(best_ratio, _round_ratio(subject, baseline))
            if best_ratio <= max_ratio:
                break
    finally:
        if was_enabled:
            gc.enable()
    return best_ratio
