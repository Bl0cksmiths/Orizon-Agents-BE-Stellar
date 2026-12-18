"""The selection score's statistics (S2-13, ADR 0018).

Reliability and disputes are judged on Wilson score bounds (Wilson 1927; the
interval NIST/SEMATECH e-Handbook §7.2.4.1 recommends) over prior-augmented
pseudo-counts, at the same z as the routing floor. The reference values were
recomputed independently in the Week 1 review (`s2_13_stats_check.py`).
"""

from __future__ import annotations

import itertools
import math

import pytest

from app.services import reputation_svc, selection


@pytest.mark.parametrize(
    ("successes", "n", "expected"),
    [(3, 4, 0.5000), (13, 14, 0.8276), (8, 14, 0.4388), (103, 104, 0.9751)],
)
def test_wilson_lower_bound_matches_the_reference_values(successes: float, n: float, expected: float) -> None:
    assert selection.wilson_lower(successes, n) == pytest.approx(expected, abs=5e-5)


@pytest.mark.parametrize(
    ("successes", "n", "expected"),
    [(0.5, 10, 0.1683), (0.5, 20, 0.0885), (1.5, 13, 0.2326), (0.5, 110, 0.0168)],
)
def test_wilson_upper_bound_matches_the_reference_values(successes: float, n: float, expected: float) -> None:
    assert selection.wilson_upper(successes, n) == pytest.approx(expected, abs=5e-5)


def test_the_bounds_use_the_floors_z() -> None:
    """One confidence level across the whole score: the floor's (≈84 % one-sided)."""
    assert selection.Z == reputation_svc.WILSON_Z


def test_no_trials_says_nothing() -> None:
    assert selection.wilson_interval(0, 0) == (0.0, 1.0)


def test_more_successes_than_trials_is_clamped_not_a_crash() -> None:
    """An upheld dispute can stay in the 30-day window after its settle has
    left it, so successes > n is real data, not a bug. Unclamped, the square
    root goes negative (math domain error)."""
    assert selection.wilson_interval(12.5, 12) == selection.wilson_interval(12, 12)
    assert selection.wilson_upper(12.5, 12) == 1.0


def test_negative_successes_are_clamped_to_none() -> None:
    assert selection.wilson_interval(-1, 10) == selection.wilson_interval(0, 10)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_a_non_finite_count_is_refused(bad: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        selection.wilson_interval(bad, 10)
    with pytest.raises(ValueError, match="finite"):
        selection.wilson_interval(1, bad)


def test_the_bounds_bracket_the_observed_rate_and_stay_in_unit_range() -> None:
    for s, n in itertools.product([0, 0.5, 1, 3, 7.5, 13, 50], [1, 4, 10, 14, 50, 104]):
        if s > n:
            continue
        lo, hi = selection.wilson_interval(s, n)
        assert 0.0 <= lo <= s / n <= hi <= 1.0
