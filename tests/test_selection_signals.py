"""The score's signals from S2-12's stored metrics (S2-13 row 3).

Only the failures that are the agent's own count (S2-11's `COUNTED_FAILURES`);
`unclassified` may be our bug and is left out of both sides of the ratio.
Prices are integer stroops, and a price the ledger cannot hold is no price.
"""

from __future__ import annotations

import math

import pytest

from app.schemas import Agent
from app.services import admission, selection
from app.services.agent_metrics import AgentMetrics

COUNTED = sorted(admission.COUNTED_FAILURES)


def _row(
    *,
    delivered: int = 0,
    fails: dict[str, int] | None = None,
    p90_ms: int | None = None,
    upheld: int = 0,
    settled: int = 0,
    settled_stroops: int = 0,
    updated_at: float = 1.0,
) -> AgentMetrics:
    fails = fails or {}
    return AgentMetrics(
        agent_id="agt_m",
        window_days=30,
        dispatches=delivered + sum(fails.values()),
        delivered=delivered,
        fail_by_class=fails,
        p90_ms=p90_ms,
        upheld_disputes=upheld,
        disputes=upheld,
        settled_jobs=settled,
        settled_stroops=settled_stroops,
        last_seen_at=None,
        last_claim_at=None,
        updated_at=updated_at,
    )


def _agent(price: float) -> Agent:
    return Agent(id="agt_p", name="p", skills=["copy"], price=price, rep=0.0, status="online", runs=0)


def test_unclassified_failures_do_not_count() -> None:
    row = _row(delivered=3, fails={"unclassified": 7, COUNTED[0]: 2, COUNTED[-1]: 1})

    assert selection.counted_failures(row) == 3


def test_every_class_s2_11_counts_counts() -> None:
    row = _row(fails=dict.fromkeys(COUNTED, 1))

    assert selection.counted_failures(row) == len(admission.COUNTED_FAILURES)


def test_a_failure_class_s2_11_does_not_know_does_not_count() -> None:
    assert selection.counted_failures(_row(fails={"zz_new_class": 4})) == 0


def test_components_from_a_metrics_row_reproduce_the_reference_row() -> None:
    row = _row(delivered=10, p90_ms=20_000, settled=10)

    c = selection.components(selection.quality_lb(None), row, value=1.0)

    assert selection.score_bps(c) == 7279


def test_unclassified_failures_leave_reliability_unchanged() -> None:
    clean = selection.components(0.5677, _row(delivered=5, fails={COUNTED[0]: 5}, p90_ms=50_000), value=1.0)
    noisy = selection.components(
        0.5677, _row(delivered=5, fails={COUNTED[0]: 5, "unclassified": 40}, p90_ms=50_000), value=1.0
    )

    assert noisy == clean
    assert selection.score_bps(clean) == 5893


def test_no_row_and_a_never_derived_row_both_score_as_the_prior() -> None:
    prior = selection.prior_components()

    assert selection.components(selection.quality_lb(None), None, value=1.0) == prior
    assert selection.components(selection.quality_lb(None), _row(updated_at=0.0), value=1.0) == prior


def test_p90_none_scores_the_speed_prior() -> None:
    """No p90 is no evidence of speed: 0, the prior, under speed prior 0."""
    c = selection.components(0.5677, _row(delivered=5, p90_ms=None), value=1.0)

    assert c.speed == 0.0


def test_more_upheld_than_settled_is_scored_not_a_crash() -> None:
    c = selection.components(0.5677, _row(upheld=12, settled=2), value=1.0)

    assert c.dispute_ub == 1.0


@pytest.mark.parametrize(("price", "stroops"), [(0.054, 540_000), (0.0, 0), (0.012, 120_000)])
def test_a_price_is_integer_stroops(price: float, stroops: int) -> None:
    assert selection.price_stroops(_agent(price)) == stroops


@pytest.mark.parametrize("price", [-0.01, math.nan, math.inf, 1e40])
def test_invalid_price_is_no_price(price: float) -> None:
    assert selection.price_stroops(_agent(price)) is None


def test_the_metrics_record_carries_the_counts_and_the_terms_in_bps() -> None:
    row = _row(
        delivered=10,
        fails={COUNTED[0]: 2, "unclassified": 3},
        p90_ms=20_000,
        upheld=1,
        settled=8,
        settled_stroops=4_320_000,
    )
    c = selection.components(0.5677, row, value=0.5)

    m = selection.metrics_record(row, c, verdict="fresh")

    assert (m.dispatches, m.delivered, m.counted_failures, m.delivered_bps) == (15, 10, 2, 8333)
    assert (m.p90_ms, m.upheld_disputes, m.settled_jobs, m.settled_stroops) == (20_000, 1, 8, 4_320_000)
    assert m.quality_lb_bps == 5677
    assert m.reliability_lb_bps == round(c.reliability_lb * 10_000)
    assert m.dispute_ub_bps == round(c.dispute_ub * 10_000)
    assert (m.speed_bps, m.value_bps, m.verdict) == (round(c.speed * 10_000), 5000, "fresh")


def test_the_metrics_record_of_nothing_says_nothing_was_delivered() -> None:
    m = selection.metrics_record(None, selection.prior_components(), verdict="prior")

    assert (m.dispatches, m.delivered_bps, m.p90_ms, m.settled_stroops) == (0, None, None, 0)


def test_the_metrics_record_without_a_quality_verdict_has_no_quality() -> None:
    m = selection.metrics_record(None, selection.prior_components(), verdict="unavailable", quality_known=False)

    assert m.quality_lb_bps is None
