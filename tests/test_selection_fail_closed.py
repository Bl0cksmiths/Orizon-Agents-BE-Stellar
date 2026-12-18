"""The last quality verdict on an RPC miss, and failing closed for externals (OD-B5, amended).

Only the quality verdict is kept — the floor's lower bound and the smoothed
mean, with when they were read — never a whole candidate: admission,
eligibility and rank are judged afresh every decompose, so a cached verdict
can never keep a demoted agent eligible. It is written from real evidence
only (fresh or stale reads), served only for a degraded read, and never for
a superseded one: a rating landed after that read, so its number is exactly
the one a dispute was meant to change. A landed rating evicts it outright.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.config import settings
from app.schemas import Agent
from app.services import reputation_svc, selection
from app.services.admission import AdmissionRecord

NOW = datetime(2027, 1, 8, 12, tzinfo=UTC).timestamp()
DAY = date(2027, 1, 8)
HOUR = 3_600.0


@pytest.fixture(autouse=True)
def routing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "planner_route_external", True)


def _ext(agent_id: str = "ext_a") -> Agent:
    return Agent(
        id=agent_id,
        name=agent_id,
        skills=["copy"],
        price=0.01,
        rep=0.0,
        status="online",
        runs=0,
        owner="G" + "B" * 55,
        source="onchain",
        bound=True,
    )


def _built_in() -> Agent:
    return Agent(id="agt_01h8", name="copywrite.v3", skills=["copy"], price=0.012, rep=0.0, status="online", runs=0)


def _rep(
    agent_id: str,
    lower: int = 6400,
    smoothed: int = 7400,
    *,
    degraded: bool = False,
    stale: bool = False,
    superseded: bool = False,
) -> reputation_svc.RepInfo:
    if degraded:
        lower, smoothed = reputation_svc.cold_start_margin().lower_bound_bps, settings.reputation_prior_bps
    info = reputation_svc.RepInfo(
        agent_id=agent_id,
        smoothed_bps=smoothed,
        lower_bound_bps=lower,
        avg_bps=0,
        count=0,
        weight=0,
        disputed=0,
        dispute_rate_bps=0,
        source="prior" if degraded else "onchain",
        degraded=degraded,
        stale=stale or superseded,
        stale_age_seconds=30.0 if stale or superseded else None,
    )
    info._superseded = superseded
    return info


def _judge(agent: Agent, rep: reputation_svc.RepInfo, *, at: float, **inputs: object) -> selection.Candidate:
    by_role = selection.score_all([agent], {agent.id: rep}, selection.SelectionInputs(**inputs), now=at, day=DAY)
    return by_role["copy"][0]


def test_degraded_read_uses_a_cached_verdict_under_24h() -> None:
    _judge(_ext(), _rep("ext_a"), at=NOW)

    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + 23 * HOUR)

    assert (c.eligible, c.metrics.verdict, c.lower_bound_bps, c.smoothed_bps) == (True, "cached", 6400, 7400)


def test_a_cached_verdict_is_judged_by_the_floor() -> None:
    _judge(_ext(), _rep("ext_a", 5400, 6600), at=NOW)

    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + HOUR)

    assert (c.exclusion, c.metrics.verdict) == ("below_floor", "cached")


def test_cached_verdict_expires() -> None:
    _judge(_ext(), _rep("ext_a"), at=NOW)

    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + selection.VERDICT_TTL_SECONDS + 1)

    assert (c.exclusion, c.metrics.verdict) == ("evidence_unavailable", "unavailable")


def test_external_without_cache_is_evidence_unavailable() -> None:
    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW)

    assert (c.exclusion, c.score_bps) == ("evidence_unavailable", None)


def test_built_in_without_cache_keeps_the_prior() -> None:
    c = _judge(_built_in(), _rep("agt_01h8", degraded=True), at=NOW)

    assert (c.eligible, c.metrics.verdict) == (True, "prior")


def test_a_built_in_with_a_cached_verdict_uses_it_over_the_prior() -> None:
    _judge(_built_in(), _rep("agt_01h8", 6900, 7700), at=NOW)

    c = _judge(_built_in(), _rep("agt_01h8", degraded=True), at=NOW + HOUR)

    assert (c.metrics.verdict, c.lower_bound_bps) == ("cached", 6900)


def test_superseded_read_is_never_served_from_the_cache() -> None:
    """Superseded is tested before stale (it is always stale), and before the cache."""
    _judge(_ext(), _rep("ext_a", 9000, 9000), at=NOW)

    c = _judge(_ext(), _rep("ext_a", 9000, 9000, superseded=True), at=NOW + 60)

    assert (c.exclusion, c.metrics.verdict) == ("evidence_unavailable", "unavailable")


def test_superseded_read_is_never_cached() -> None:
    _judge(_ext(), _rep("ext_a", 9000, 9000, superseded=True), at=NOW)

    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + 60)

    assert c.exclusion == "evidence_unavailable"


def test_a_degraded_read_is_never_cached() -> None:
    _judge(_built_in(), _rep("agt_01h8", degraded=True), at=NOW)

    assert selection.cached_verdict("agt_01h8", now=NOW) is None


def test_a_stale_read_is_real_evidence_and_is_cached() -> None:
    _judge(_ext(), _rep("ext_a", 6100, 7200, stale=True), at=NOW)

    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + HOUR)

    assert (c.metrics.verdict, c.lower_bound_bps) == ("cached", 6100)


def test_the_cache_keeps_quality_only_never_eligibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cached while admitted; demoted since. The verdict survives, the eligibility does not."""
    monkeypatch.setattr(settings, "admission_enabled", True)
    admitted = AdmissionRecord(agent_id="ext_a", state="admitted", since=NOW - HOUR)
    demoted = AdmissionRecord(agent_id="ext_a", state="demoted", since=NOW)
    _judge(_ext(), _rep("ext_a"), at=NOW, admission={"ext_a": admitted})

    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + HOUR, admission={"ext_a": demoted})

    assert (c.exclusion, c.metrics.verdict) == ("demoted", "cached")


def test_a_landed_rating_evicts_the_cached_verdict() -> None:
    """Rating then outage must not serve the pre-rating bound for up to a day."""
    _judge(_ext(), _rep("ext_a", 9000, 9000), at=NOW)

    reputation_svc.invalidate_rep("ext_a")
    c = _judge(_ext(), _rep("ext_a", degraded=True), at=NOW + 60)

    assert c.exclusion == "evidence_unavailable"


def test_the_eviction_listener_is_registered_once() -> None:
    assert reputation_svc._change_listeners.count(selection.evict_verdict) == 1


def test_the_cache_is_bounded_and_filled_in_id_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Permissionless registration cannot grow it, and which entries survive
    depends on the agent set, never on registry order."""
    monkeypatch.setattr(selection, "VERDICT_CACHE_MAX", 3)
    agents = [_ext(f"ext_{c}") for c in "edcba"]

    selection.score_all(agents, {a.id: _rep(a.id) for a in agents}, now=NOW)

    kept = [a.id for a in agents if selection.cached_verdict(a.id, now=NOW) is not None]
    assert sorted(kept) == ["ext_c", "ext_d", "ext_e"]


def test_clear_verdicts_forgets_everything() -> None:
    _judge(_ext(), _rep("ext_a"), at=NOW)

    selection.clear_verdicts()

    assert selection.cached_verdict("ext_a", now=NOW) is None
