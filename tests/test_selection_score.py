"""The selection score's statistics (S2-13, ADR 0018).

Reliability and disputes are judged on Wilson score bounds (Wilson 1927; the
interval NIST/SEMATECH e-Handbook §7.2.4.1 recommends) over prior-augmented
pseudo-counts, at the same z as the routing floor. The reference values were
recomputed independently in the Week 1 review (`s2_13_stats_check.py`).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable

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


# ── The composite score ─────────────────────────────────────────────────────
# Speed shrinks toward 0 and every executor is timed against one 100 s
# reference (WEEK1 decisions, 18 Dec), so these are the speed-prior-0 rows of
# `s2_13_speed_prior0.out`. Row 3 has a p90: five deliveries always do.


def _rep(lower_bound_bps: int, *, smoothed_bps: int = 7000) -> reputation_svc.RepInfo:
    return reputation_svc.RepInfo(
        agent_id="agt_fixture",
        smoothed_bps=smoothed_bps,
        lower_bound_bps=lower_bound_bps,
        avg_bps=smoothed_bps,
        count=10,
        weight=10 * reputation_svc.STROOPS_PER_USDC,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


def _components(
    rep: reputation_svc.RepInfo | None = None,
    *,
    delivered: int = 0,
    failed: int = 0,
    upheld: int = 0,
    settled: int = 0,
    p90_ms: int | None = None,
    value: float = 1.0,
) -> selection.Components:
    return selection.Components(
        quality_lb=selection.quality_lb(rep),
        reliability_lb=selection.reliability_lb(delivered, failed),
        dispute_ub=selection.dispute_ub(upheld, settled),
        speed=selection.speed_term(delivered, p90_ms),
        value=value,
    )


REFERENCE_ROWS = [
    pytest.param({}, (0.5677, 0.5000, 0.1683, 0.0000), 5768, id="no_evidence"),
    pytest.param(
        {"delivered": 10, "settled": 10, "p90_ms": 20_000},
        (0.5677, 0.8276, 0.0885, 0.5714),
        7279,
        id="10_of_10_p90_20pct_0_of_10_disputed",
    ),
    pytest.param(
        {"delivered": 5, "failed": 5, "p90_ms": 50_000},
        (0.5677, 0.4388, 0.1683, 0.2778),
        5893,
        id="5_of_10_p90_50pct",
    ),
    pytest.param(
        {"rep": 8000, "delivered": 100, "settled": 100, "p90_ms": 10_000},
        (0.8000, 0.9751, 0.0168, 0.8654),
        8978,
        id="100_of_100_q80_p90_10pct",
    ),
    pytest.param({"upheld": 1, "settled": 3}, (0.5677, 0.5000, 0.2326, 0.0000), 5672, id="1_upheld_of_3"),
]


@pytest.mark.parametrize(("case", "expected_components", "expected_score"), REFERENCE_ROWS)
def test_reference_rows_score_exactly(
    case: dict[str, int], expected_components: tuple[float, float, float, float], expected_score: int
) -> None:
    case = dict(case)
    lower = case.pop("rep", None)
    c = _components(_rep(lower) if lower is not None else None, **case)

    assert (c.quality_lb, c.reliability_lb, c.dispute_ub, c.speed) == pytest.approx(expected_components, abs=5e-5)
    assert c.value == 1.0
    assert selection.score_bps(c) == expected_score


def test_the_weights_are_canons_and_sum_to_one() -> None:
    w = selection.WEIGHTS
    assert (w.quality, w.reliability, w.dispute, w.speed, w.value) == (0.40, 0.25, 0.15, 0.10, 0.10)
    assert math.fsum((w.quality, w.reliability, w.dispute, w.speed, w.value)) == pytest.approx(1.0)


def test_the_score_is_rounded_once_from_the_unrounded_terms() -> None:
    """Row 2 sits 0.022 bps above a rounding boundary (7278.522): rounding any
    term first would move it, so only the total is rounded."""
    c = _components(delivered=10, settled=10, p90_ms=20_000)
    raw = (
        0.40 * c.quality_lb + 0.25 * c.reliability_lb + 0.15 * (1 - c.dispute_ub) + 0.10 * c.speed + 0.10 * c.value
    ) * 10_000
    assert raw == pytest.approx(7278.522, abs=1e-3)
    assert selection.score_bps(c) == round(raw)


def test_quality_is_the_floor_statistic() -> None:
    """OD-B1: the score's quality term is the routing floor's own number."""
    for lower in (0, 4999, 5500, 5677, 5867, 8000, 10_000):
        rep = _rep(lower)
        assert round(selection.quality_lb(rep) * 10_000) == rep.lower_bound_bps


def test_cold_start_quality_is_the_cold_start_bound_not_the_prior_counted_twice() -> None:
    expected = reputation_svc.cold_start_margin().lower_bound_bps
    doubled = reputation_svc.lower_bound_bps(
        reputation_svc.settings.reputation_prior_bps, reputation_svc.prior_weight_stroops()
    )

    assert round(selection.quality_lb(None) * 10_000) == expected == 5677
    assert doubled == 6065  # what passing the prior weight as evidence would give


def test_cold_start_quality_follows_the_live_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reputation_svc.settings, "reputation_prior_bps", 8000)

    assert round(selection.quality_lb(None) * 10_000) == reputation_svc.cold_start_margin().lower_bound_bps != 5677


def test_no_evidence_never_outranks_a_proven_agent() -> None:
    proven = selection.score_bps(_components(delivered=10, settled=10, p90_ms=20_000))

    assert selection.prior_score_bps() == 5768 < proven


def test_the_prior_score_is_the_no_evidence_row() -> None:
    assert selection.prior_components() == _components()
    assert selection.prior_score_bps() == selection.score_bps(_components())


def test_speed_is_timed_against_one_reference_for_every_executor() -> None:
    assert selection.SPEED_REFERENCE_MS == 100_000
    assert selection.speed_term(10, 100_000) == 0.0
    assert selection.speed_term(10, 250_000) == 0.0
    assert selection.speed_term(10, 0) == pytest.approx(10 / 14)


def test_no_delivery_or_no_p90_is_no_speed_evidence() -> None:
    assert selection.speed_term(0, None) == 0.0
    assert selection.speed_term(0, 10_000) == 0.0
    assert selection.speed_term(5, None) == 0.0


def test_value_is_one_for_the_cheapest_and_never_above_one() -> None:
    assert selection.value_term(540_000, 540_000) == 1.0
    assert selection.value_term(540_000, 10_000) == pytest.approx(110_000 / 640_000)
    # A role minimum above the agent's own price (the cheaper agent missed the
    # floor that defines the minimum) is still worth no more than 1.
    assert selection.value_term(10_000, 540_000) == 1.0


def test_the_score_is_an_int_in_0_10000() -> None:
    worst = selection.Components(quality_lb=0.0, reliability_lb=0.0, dispute_ub=1.0, speed=0.0, value=0.0)
    best = selection.Components(quality_lb=1.0, reliability_lb=1.0, dispute_ub=0.0, speed=1.0, value=1.0)

    assert selection.score_bps(worst) == 0
    assert selection.score_bps(best) == 10_000
    assert isinstance(selection.score_bps(_components()), int)


@pytest.mark.parametrize("field", ["quality_lb", "reliability_lb", "dispute_ub", "speed", "value"])
@pytest.mark.parametrize("bad", [-0.01, 1.01, math.nan, math.inf])
def test_a_component_outside_the_unit_range_is_refused(field: str, bad: float) -> None:
    terms = {"quality_lb": 0.5, "reliability_lb": 0.5, "dispute_ub": 0.5, "speed": 0.5, "value": 0.5}
    terms[field] = bad

    with pytest.raises(ValueError, match=field):
        selection.Components(**terms)


@pytest.mark.parametrize(
    "call",
    [
        lambda: selection.reliability_lb(-1, 0),
        lambda: selection.reliability_lb(0, -1),
        lambda: selection.dispute_ub(-1, 0),
        lambda: selection.dispute_ub(0, -1),
        lambda: selection.speed_term(-1, 1_000),
        lambda: selection.speed_term(1, -1),
        lambda: selection.value_term(-1, 0),
        lambda: selection.value_term(0, -1),
    ],
)
def test_a_negative_count_is_refused(call: Callable[[], object]) -> None:
    with pytest.raises(ValueError, match="negative"):
        call()


# ── Evidence never moves the score the wrong way ────────────────────────────
# With speed shrunk toward 0.5 instead of 0, one more slow delivery lowered the
# score in 69 cases (Week 1 review §2.5). These sweeps pin that it never does.

_SPEEDS = (None, 0, 10_000, 50_000, 60_000, 90_000, 100_000, 150_000)


def test_one_more_delivery_never_lowers_the_score() -> None:
    for delivered, failed, p90 in itertools.product(range(60), range(20), _SPEEDS):
        before = selection.score_bps(_components(delivered=delivered, failed=failed, p90_ms=p90))
        after = selection.score_bps(_components(delivered=delivered + 1, failed=failed, p90_ms=p90))
        assert after >= before, (delivered, failed, p90)


def test_one_more_counted_failure_never_raises_the_score() -> None:
    for delivered, failed, p90 in itertools.product(range(60), range(20), _SPEEDS):
        before = selection.score_bps(_components(delivered=delivered, failed=failed, p90_ms=p90))
        after = selection.score_bps(_components(delivered=delivered, failed=failed + 1, p90_ms=p90))
        assert after <= before, (delivered, failed, p90)


def test_one_more_upheld_dispute_never_raises_the_score() -> None:
    for upheld, settled in itertools.product(range(15), range(60)):
        before = selection.score_bps(_components(upheld=upheld, settled=settled))
        after = selection.score_bps(_components(upheld=upheld + 1, settled=settled))
        assert after <= before, (upheld, settled)


def test_one_more_clean_settle_never_raises_the_dispute_bound() -> None:
    for upheld, settled in itertools.product(range(15), range(60)):
        assert selection.dispute_ub(upheld, settled + 1) <= selection.dispute_ub(upheld, settled), (upheld, settled)


def test_a_slower_p90_never_raises_the_score() -> None:
    for delivered in range(1, 60):
        scores = [selection.score_bps(_components(delivered=delivered, p90_ms=p90)) for p90 in range(0, 120_001, 5_000)]
        assert scores == sorted(scores, reverse=True), delivered


def test_upheld_beyond_settled_counts_in_full_and_is_clamped_only_past_the_trials() -> None:
    """The clamp is inside the bound (s <= n over the pseudo-counts, WEEK1
    decisions). An upheld count that outlived its settles in the window is
    counted in full, never first cut down to the settled count (which would
    give 0.346 here instead of 0.600), and is clamped only once it exceeds the
    trials, instead of failing with a math domain error."""
    assert selection.dispute_ub(5, 2) == selection.wilson_upper(5.5, 12) > selection.wilson_upper(2.5, 12)
    assert selection.dispute_ub(12, 2) == 1.0


def test_the_bounds_are_exact_at_the_edges() -> None:
    """All successes has an upper bound of exactly 1 and none a lower bound of
    exactly 0, so float noise cannot rank two such records differently."""
    for n in range(1, 200):
        assert selection.wilson_upper(n, n) == 1.0
        assert selection.wilson_lower(0, n) == 0.0
        assert selection.wilson_upper(n + 0.5, n) == 1.0
