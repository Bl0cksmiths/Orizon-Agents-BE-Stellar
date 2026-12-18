"""Scoring every agent into its roles, and the `shortlists` facade (S2-13).

`shortlists(agents, reps)` is what S2-24 calls with two positional arguments,
so every other argument has a default. Each agent is judged once against the
gates, in order — routing, price, admission, reachability, evidence, floor —
and the first that holds is its exclusion. Built-ins are the treasury's and
carry `admission="built_in"`; an external is scored even when it is excluded,
so the report can show what it would have scored.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.agents import roles
from app.config import settings
from app.schemas import Agent
from app.seed import _SEED
from app.services import platform_treasury, reputation_svc, selection
from app.services.admission import AdmissionRecord
from app.services.agent_metrics import AgentMetrics

NOW = datetime(2027, 1, 8, 12, tzinfo=UTC).timestamp()
DAY = date(2027, 1, 8)
OWNER = "G" + "B" * 55


def _built_ins() -> list[Agent]:
    return [
        Agent(id=i, name=n, skills=sk, price=p, rep=r, status=st, runs=ru, real=re)
        for i, n, sk, p, r, st, ru, re in _SEED
    ]


def _ext(agent_id: str, skills: list[str], *, price: float = 0.01, owner: str | None = OWNER) -> Agent:
    return Agent(
        id=agent_id,
        name=agent_id,
        skills=skills,
        price=price,
        rep=0.0,
        status="online",
        runs=0,
        owner=owner,
        source="onchain",
        bound=True,
    )


def _rep(
    agent_id: str,
    lower: int = 5677,
    smoothed: int = 7000,
    *,
    degraded: bool = False,
    stale: bool = False,
    superseded: bool = False,
) -> reputation_svc.RepInfo:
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


def _reps(agents: list[Agent], **overrides: reputation_svc.RepInfo) -> dict[str, reputation_svc.RepInfo]:
    reps = {a.id: _rep(a.id) for a in agents}
    reps.update(overrides)
    return reps


def _row(agent_id: str, state: str, *, steps_today: int = 0, day: date | None = None) -> AdmissionRecord:
    return AdmissionRecord(
        agent_id=agent_id, state=state, since=NOW - 3600, canary_steps_today=steps_today, canary_day=day
    )


def _one(by_role: dict[str, list[selection.Candidate]], agent_id: str) -> selection.Candidate:
    found = [c for cands in by_role.values() for c in cands if c.agent_id == agent_id]
    assert found, agent_id
    return found[0]


@pytest.fixture
def routing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "planner_route_external", True)


@pytest.fixture
def admission_on(monkeypatch: pytest.MonkeyPatch, routing_on: None) -> None:
    monkeypatch.setattr(settings, "admission_enabled", True)


# ── the facade ──────────────────────────────────────────────────────────────


def test_shortlists_takes_the_registry_and_reps_positionally() -> None:
    agents = _built_ins()

    result = selection.shortlists(agents, _reps(agents))

    assert set(result) == set(roles.ROLES)
    for role, sl in result.items():
        (only,) = sl.shortlisted
        assert roles.BUILT_IN_ROLE[only.agent_id] == role
        assert (only.rank, only.admission, only.eligible) == (1, "built_in", True)
        assert sl.excluded == ()


def test_roles_come_in_vocabulary_order_then_general() -> None:
    agents = [*_built_ins(), _ext("ext_misc", ["poetry"])]

    assert list(selection.score_all(agents, _reps(agents), now=NOW)) == [*roles.ROLES, roles.GENERAL_ROLE]


def test_built_ins_belong_to_the_treasury() -> None:
    agents = _built_ins()

    by_role = selection.score_all(agents, _reps(agents), now=NOW)

    assert {c.owner for cands in by_role.values() for c in cands} == {platform_treasury.treasury_address()}


@pytest.mark.parametrize("treasury", [None, platform_treasury.TreasuryError("two treasuries")])
def test_no_single_treasury_still_groups_the_built_ins(
    monkeypatch: pytest.MonkeyPatch, treasury: str | Exception | None
) -> None:
    def address() -> str | None:
        if isinstance(treasury, Exception):
            raise treasury
        return treasury

    monkeypatch.setattr(platform_treasury, "treasury_address", address)
    agents = _built_ins()

    by_role = selection.score_all(agents, _reps(agents), now=NOW)

    assert {c.owner for cands in by_role.values() for c in cands} == {selection.TREASURY_OWNER}


def test_an_external_with_no_owner_shares_one_bucket() -> None:
    agents = [_ext("ext_a", ["copy"], owner=None)]

    assert _one(selection.score_all(agents, _reps(agents), now=NOW), "ext_a").owner == selection.UNKNOWN_OWNER


def test_an_external_in_two_roles_is_a_candidate_in_both() -> None:
    agents = [_ext("ext_two", ["seo", "research"])]

    by_role = selection.score_all(agents, _reps(agents), now=NOW)

    assert [r for r, cands in by_role.items() if any(c.agent_id == "ext_two" for c in cands)] == [
        "research",
        "brand_brief",
    ]


def test_book_is_each_agents_best_score_across_its_roles() -> None:
    agents = [*_built_ins(), _ext("ext_two", ["seo", "research"], price=0.001)]
    by_role = selection.score_all(agents, _reps(agents), now=NOW)

    book = selection.book(by_role)

    assert set(book) == {a.id for a in agents}
    ext_scores = [c.score_bps for cands in by_role.values() for c in cands if c.agent_id == "ext_two"]
    assert book["ext_two"] == max(s for s in ext_scores if s is not None)
    assert selection.scores_for(agents, _reps(agents), now=NOW) == book


def test_metrics_lift_a_proven_agent() -> None:
    agents = _built_ins()
    proven = AgentMetrics(
        agent_id="agt_01h8",
        window_days=30,
        dispatches=40,
        delivered=40,
        fail_by_class={},
        p90_ms=8_000,
        upheld_disputes=0,
        disputes=0,
        settled_jobs=30,
        settled_stroops=3_600_000,
        last_seen_at=None,
        last_claim_at=None,
        updated_at=NOW,
    )

    plain = selection.scores_for(agents, _reps(agents), now=NOW)
    lifted = selection.scores_for(
        agents, _reps(agents), selection.SelectionInputs(metrics={"agt_01h8": proven}), now=NOW
    )

    assert lifted["agt_01h8"] > plain["agt_01h8"] == selection.prior_score_bps()
    assert {k: v for k, v in lifted.items() if k != "agt_01h8"} == {k: v for k, v in plain.items() if k != "agt_01h8"}


# ── the gates, in order ─────────────────────────────────────────────────────


def test_an_external_is_routing_off_while_external_routing_is_off_and_still_scored() -> None:
    agents = [_ext("ext_a", ["copy"])]

    c = _one(selection.score_all(agents, _reps(agents), now=NOW), "ext_a")

    assert (c.exclusion, c.eligible) == ("routing_off", False)
    assert c.score_bps is not None


def test_routing_off_comes_before_evidence_unavailable() -> None:
    agents = [_ext("ext_a", ["copy"])]
    reps = _reps(agents, ext_a=_rep("ext_a", degraded=True))

    assert _one(selection.score_all(agents, reps, now=NOW), "ext_a").exclusion == "routing_off"


def test_with_routing_on_and_admission_off_an_external_competes(routing_on: None) -> None:
    agents = [_ext("ext_a", ["copy"])]

    c = _one(selection.score_all(agents, _reps(agents), now=NOW), "ext_a")

    assert (c.eligible, c.admission) == (True, "off")


def test_an_unpriced_agent_is_excluded_with_no_value(routing_on: None) -> None:
    agents = [_ext("ext_bad", ["copy"], price=-1.0)]

    c = _one(selection.score_all(agents, _reps(agents), now=NOW), "ext_bad")

    assert (c.exclusion, c.metrics.value_bps) == ("unpriced", 0)


@pytest.mark.parametrize(
    ("row", "exclusion", "label"),
    [
        (None, "not_admitted", "bound"),
        (_row("ext_a", "bound"), "not_admitted", "bound"),
        (_row("ext_a", "probing"), "not_admitted", "probing"),
        (_row("ext_a", "demoted"), "demoted", "demoted"),
        (_row("ext_a", "admitted"), None, "admitted"),
        (_row("ext_a", "canary", steps_today=0, day=DAY), None, "canary"),
        (_row("ext_a", "canary", steps_today=3, day=DAY), "canary_cap", "canary"),
        (_row("ext_a", "canary", steps_today=3, day=date(2027, 1, 7)), None, "canary"),
        # A day AHEAD of ours (the other instance's clock, or the deploy
        # overlap's) is still spent: S2-11 counts the day monotonically.
        (_row("ext_a", "canary", steps_today=3, day=date(2027, 1, 9)), "canary_cap", "canary"),
        (_row("ext_a", "canary", steps_today=3, day=None), None, "canary"),
    ],
)
def test_admission_gates_an_external(
    admission_on: None, row: AdmissionRecord | None, exclusion: str | None, label: str
) -> None:
    agents = [_ext("ext_a", ["copy"])]
    inputs = selection.SelectionInputs(admission={} if row is None else {"ext_a": row})

    c = _one(selection.score_all(agents, _reps(agents), inputs, now=NOW, day=DAY), "ext_a")

    assert (c.exclusion, c.admission) == (exclusion, label)


def test_a_failed_admission_read_fails_closed(admission_on: None) -> None:
    agents = [*_built_ins(), _ext("ext_a", ["copy"])]
    inputs = selection.SelectionInputs(admission=None)

    by_role = selection.score_all(agents, _reps(agents), inputs, now=NOW, day=DAY)

    ext = _one(by_role, "ext_a")
    assert (ext.exclusion, ext.admission) == ("not_admitted", "unknown")
    assert _one(by_role, "agt_01h8").eligible


def test_built_ins_never_pass_the_admission_gate(admission_on: None) -> None:
    agents = _built_ins()

    by_role = selection.score_all(agents, _reps(agents), selection.SelectionInputs(admission={}), now=NOW)

    assert all(c.eligible for cands in by_role.values() for c in cands)


def test_an_unreachable_agent_is_excluded(routing_on: None) -> None:
    agents = [_ext("ext_a", ["copy"])]
    inputs = selection.SelectionInputs(unreachable=frozenset({"ext_a"}))

    assert _one(selection.score_all(agents, _reps(agents), inputs, now=NOW), "ext_a").exclusion == "unreachable"


def test_a_degraded_external_has_no_evidence(routing_on: None) -> None:
    agents = [_ext("ext_a", ["copy"])]
    reps = _reps(agents, ext_a=_rep("ext_a", degraded=True))

    c = _one(selection.score_all(agents, reps, now=NOW), "ext_a")

    assert (c.exclusion, c.score_bps, c.lower_bound_bps, c.metrics.verdict) == (
        "evidence_unavailable",
        None,
        None,
        "unavailable",
    )
    assert c.metrics.quality_lb_bps is None


def test_a_degraded_built_in_is_scored_on_the_prior() -> None:
    agents = _built_ins()
    reps = _reps(agents, agt_01h8=_rep("agt_01h8", degraded=True))

    c = _one(selection.score_all(agents, reps, now=NOW), "agt_01h8")

    assert (c.eligible, c.metrics.verdict, c.score_bps) == (True, "prior", selection.prior_score_bps())


def test_a_superseded_built_in_fails_the_floor_and_an_external_has_no_evidence(routing_on: None) -> None:
    agents = [*_built_ins(), _ext("ext_a", ["copy"])]
    reps = _reps(
        agents,
        agt_01h8=_rep("agt_01h8", 9000, 9000, superseded=True),
        ext_a=_rep("ext_a", 9000, 9000, superseded=True),
    )

    by_role = selection.score_all(agents, reps, now=NOW)

    built_in = _one(by_role, "agt_01h8")
    assert (built_in.exclusion, built_in.metrics.verdict) == ("below_floor", "superseded")
    assert _one(by_role, "ext_a").exclusion == "evidence_unavailable"


def test_a_stale_read_is_real_evidence() -> None:
    agents = _built_ins()
    reps = _reps(agents, agt_01h8=_rep("agt_01h8", 6000, 7400, stale=True))

    c = _one(selection.score_all(agents, reps, now=NOW), "agt_01h8")

    assert (c.eligible, c.metrics.verdict, c.lower_bound_bps, c.smoothed_bps) == (True, "stale", 6000, 7400)


def test_below_the_floor_is_excluded_and_still_scored() -> None:
    agents = _built_ins()
    reps = _reps(agents, agt_01h8=_rep("agt_01h8", 5400, 6700))

    c = _one(selection.score_all(agents, reps, now=NOW), "agt_01h8")

    assert (c.exclusion, c.lower_bound_bps) == ("below_floor", 5400)
    assert c.score_bps is not None


# ── value anchoring (amended 18 Dec) ────────────────────────────────────────


def test_a_cheaper_agent_below_the_floor_does_not_lower_anyones_value(routing_on: None) -> None:
    agents = [*_built_ins(), _ext("ext_cheap", ["copy"], price=0.0001)]
    reps = _reps(agents, ext_cheap=_rep("ext_cheap", 5000, 6000))

    by_role = selection.score_all(agents, reps, now=NOW)

    assert _one(by_role, "agt_01h8").metrics.value_bps == 10_000
    assert _one(by_role, "ext_cheap").metrics.value_bps == 10_000  # capped at 1, never above


def test_a_cheaper_floor_clearing_agent_sets_the_role_minimum(routing_on: None) -> None:
    agents = [*_built_ins(), _ext("ext_cheap", ["copy"], price=0.0001)]

    by_role = selection.score_all(agents, _reps(agents), now=NOW)

    expected = selection.value_term(1_000, 1_000), selection.value_term(120_000, 1_000)
    assert (_one(by_role, "ext_cheap").metrics.value_bps, _one(by_role, "agt_01h8").metrics.value_bps) == tuple(
        round(v * 10_000) for v in expected
    )


def test_a_routing_off_external_never_sets_the_role_minimum() -> None:
    """The report scores externals that the decompose never sees; they must not
    move a built-in's score there, or the report and the plan would disagree."""
    agents = [*_built_ins(), _ext("ext_cheap", ["copy"], price=0.0001)]

    assert _one(selection.score_all(agents, _reps(agents), now=NOW), "agt_01h8").metrics.value_bps == 10_000


def test_the_day_defaults_to_the_utc_day_of_now(admission_on: None) -> None:
    agents = [_ext("ext_a", ["copy"])]
    inputs = selection.SelectionInputs(admission={"ext_a": _row("ext_a", "canary", steps_today=3, day=DAY)})

    assert _one(selection.score_all(agents, _reps(agents), inputs, now=NOW), "ext_a").exclusion == "canary_cap"
