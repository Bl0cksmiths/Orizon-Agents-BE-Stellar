"""Order invariance: the shortlist is a function of the candidate SET (CANON §8 eval).

CANON aims for 95 % of shortlists unchanged under reordering; here it is a
hard property over 1,000 seeded permutations, with ties on score forced
(every no-evidence agent scores alike) so the smoothed and id keys are
exercised, and with owners, canaries and gated-out candidates mixed in.
"""

from __future__ import annotations

import random
from datetime import date

import pytest

from app.config import settings
from app.schemas import Agent
from app.seed import _SEED
from app.services import reputation_svc, selection

DAY = date(2027, 1, 8)
NOW = 1_799_409_600.0
ROLE = "copy"


def _metrics(counted: int) -> selection.Metrics:
    return selection.Metrics(
        dispatches=counted,
        delivered=counted,
        counted_failures=0,
        delivered_bps=10_000 if counted else None,
        p90_ms=None,
        upheld_disputes=0,
        settled_jobs=0,
        settled_stroops=0,
        dispute_ub_bps=1683,
        quality_lb_bps=5677,
        reliability_lb_bps=5000,
        speed_bps=0,
        value_bps=10_000,
        verdict="fresh",
    )


def _catalog(rnd: random.Random) -> list[selection.Candidate]:
    out = []
    for i in range(rnd.randint(3, 40)):
        gated = rnd.random() < 0.15
        out.append(
            selection.Candidate(
                agent_id=f"agt_{i:03d}",
                role=ROLE,
                owner=rnd.choice("ABCD"),
                admission=rnd.choice(["admitted", "canary", "built_in"]),
                score_bps=rnd.choice([5768, 5768, 6100, rnd.randint(5000, 9000)]),
                lower_bound_bps=5677,
                smoothed_bps=rnd.choice([7000, 7000, 7133]),
                metrics=_metrics(rnd.randint(0, 6)),
                eligible=not gated,
                exclusion=rnd.choice(["below_floor", "routing_off"]) if gated else None,
            )
        )
    return out


def _records(sl: selection.RoleShortlist) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
    return tuple(c.to_record() for c in sl.shortlisted), tuple(c.to_record() for c in sl.excluded)


def test_shortlist_is_invariant_under_1000_random_permutations() -> None:
    rnd = random.Random(213)
    checked = 0
    for _ in range(50):
        cands = _catalog(rnd)
        slots = rnd.randint(0, 2)
        reference = _records(selection.shortlist(ROLE, cands, exploration_slots=slots, owner_share_cap=0.34, day=DAY))
        for _ in range(20):
            rnd.shuffle(cands)
            got = selection.shortlist(ROLE, cands, exploration_slots=slots, owner_share_cap=0.34, day=DAY)
            assert _records(got) == reference
            checked += 1
    assert checked == 1000


def test_forced_ties_are_broken_by_smoothed_then_id_whatever_the_order() -> None:
    rnd = random.Random(7)
    cands = [
        selection.Candidate(
            agent_id=f"agt_{i:02d}",
            role=ROLE,
            owner=f"G{i}",
            admission="built_in",
            score_bps=5768,
            lower_bound_bps=5677,
            smoothed_bps=7133 if i % 3 == 0 else 7000,
            metrics=_metrics(0),
            eligible=True,
        )
        for i in range(12)
    ]
    expected = sorted(cands, key=lambda c: (-c.smoothed_bps if c.smoothed_bps else 0, c.agent_id))[:6]
    for _ in range(100):
        rnd.shuffle(cands)
        sl = selection.shortlist(ROLE, cands, exploration_slots=0, owner_share_cap=1.0, day=DAY)
        assert [c.agent_id for c in sl.shortlisted] == [c.agent_id for c in expected]


@pytest.fixture
def routing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "planner_route_external", True)


def _agents(rnd: random.Random) -> list[Agent]:
    built_ins = [
        Agent(id=i, name=n, skills=sk, price=p, rep=r, status=st, runs=ru, real=re)
        for i, n, sk, p, r, st, ru, re in _SEED
    ]
    skills = ["copy", "seo", "research", "ui", "react", "ads", "poetry", "review"]
    externals = [
        Agent(
            id=f"ext_{i:03d}",
            name=f"ext_{i}",
            skills=rnd.sample(skills, rnd.randint(0, 3)),
            price=rnd.choice([0.001, 0.012, 0.05]),
            rep=0.0,
            status="online",
            runs=0,
            owner=rnd.choice(["GA", "GB", "GC"]),
            source="onchain",
            bound=True,
        )
        for i in range(30)
    ]
    return built_ins + externals


def _rep(agent_id: str, rnd: random.Random) -> reputation_svc.RepInfo:
    lower = rnd.choice([5677, 5677, 5400, 6000])
    return reputation_svc.RepInfo(
        agent_id=agent_id,
        smoothed_bps=rnd.choice([7000, 7133]),
        lower_bound_bps=lower,
        avg_bps=0,
        count=0,
        weight=0,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


def test_shortlists_are_invariant_to_registry_order(routing_on: None) -> None:
    rnd = random.Random(42)
    agents = _agents(rnd)
    reps = {a.id: _rep(a.id, rnd) for a in agents}

    def snapshot(order: list[Agent]) -> dict[str, object]:
        return {role: _records(sl) for role, sl in selection.shortlists(order, reps, now=NOW, day=DAY).items()}

    reference = snapshot(agents)
    for _ in range(50):
        rnd.shuffle(agents)
        assert snapshot(agents) == reference
        assert list(selection.shortlists(agents, reps, now=NOW, day=DAY)) == list(reference)
