"""Every served step carries how its agent was selected (S2-24, CANON §4).

The record is read from the decompose's own selection (`_select`), never
scored again: its role, the reason the planner (or the kit, or the fallback)
gave, the path, and the candidates selection weighed for that role — the
shortlist in selection's order, the chosen agent exactly once, then the
excluded ones, capped. Stamped after the clamp and the flow order, so it sits
on the step it explains, and stored with the plan as served.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from planned import REASON, planned

from app.agents.orchestrator import ModelPlan
from app.agents.roles import BUILT_IN_ROLE, roles_for
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, DecomposeResponse, Plan, PlanStep
from app.seed import seed_registry
from app.services import binding_registry, orchestrator_svc, reputation_svc, selection, selection_store
from app.services.orchestrator_svc import LEGACY_REASON, SELECTION_EXCLUDED_CAP
from app.services.prompt_improver import SpecDraft
from app.services.reputation_svc import RepInfo
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")

OUTSIDE = "ext_copy1"  # an outside copywriter, bound and well rated
OWNER = "G" + "C" * 55
INTENT = "write a tagline and a landing page for my bakery"
KIT_INTENT = "make me a tetris game"


class _Bindings:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _rep(agent_id: str, lower: int) -> RepInfo:
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=lower + 500,
        lower_bound_bps=lower,
        avg_bps=lower + 500,
        count=40,
        weight=40 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, int]]:
    """The seeded catalog and one bound outside copywriter. Yields the lower bounds to read, by id (default 7 000)."""
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(
        Agent(
            id=OUTSIDE,
            name="operator copy",
            skills=["copy"],
            price=0.01,
            rep=5.0,
            status="online",
            runs=0,
            source="onchain",
            owner=OWNER,
        )
    )
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Bindings(OUTSIDE))
    asyncio.run(binding_registry.refresh_bound_ids())
    lower: dict[str, int] = {}

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {a: _rep(a, lower.get(a, 7_000)) for a in agent_ids}

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)

    async def _no_pause() -> None:
        return None

    monkeypatch.setattr(orchestrator_svc, "_kit_thinking", _no_pause)
    yield lower
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Bindings())
    asyncio.run(binding_registry.refresh_bound_ids())
    state.agents.clear()
    state.agents.update(saved)


def _legacy(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> DecomposeResponse:
    async def arun(prompt: str) -> Any:
        steps = [
            PlanStep(agent_id=a, rationale=f"part {i}", est_price_usdc=0.05, est_eta_seconds=1.0)
            for i, a in enumerate(agent_ids)
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)
    return asyncio.run(orchestrator_svc.decompose(INTENT))


def _assert_well_formed(step: PlanStep) -> None:
    record = step.selection
    assert record is not None
    assert step.role == record.role
    chosen = [c for c in record.candidates if c.chosen]
    assert [c.agent_id for c in chosen] == [step.agent_id]
    assert len({c.agent_id for c in record.candidates}) == len(record.candidates)
    # Shortlisted first, then the chosen one if it was not on the list, then the excluded.
    flags = [c.shortlisted for c in record.candidates if not (c.chosen and not c.shortlisted)]
    assert flags == sorted(flags, reverse=True)
    assert all(c.agent_name == state.agents[c.agent_id].name for c in record.candidates)
    assert all(c.executor == ("external" if c.agent_id.startswith("ext_") else "built_in") for c in record.candidates)


# ── the legacy planner ─────────────────────────────────────────


def test_every_legacy_step_is_recorded(registry, monkeypatch):
    resp = _legacy(monkeypatch, OUTSIDE, "agt_11c0")

    assert [s.agent_id for s in resp.steps] == [OUTSIDE, "agt_11c0"]
    for step in resp.steps:
        _assert_well_formed(step)
        assert step.selection is not None
        assert (step.selection.path, step.selection.reason) == ("legacy", LEGACY_REASON)
        assert step.role == roles_for(state.agents[step.agent_id])[0]


def test_the_record_lists_the_roles_shortlist_in_selections_order(registry, monkeypatch):
    resp = _legacy(monkeypatch, OUTSIDE)

    (step,) = resp.steps
    assert step.selection is not None
    lists = selection.shortlists(
        [a for a in state.agents.values() if a.id in {c.agent_id for c in step.selection.candidates}],
        {c.agent_id: _rep(c.agent_id, 7_000) for c in step.selection.candidates},
    )
    expected = [c.agent_id for c in lists[step.role].shortlisted]
    assert [c.agent_id for c in step.selection.candidates if c.shortlisted] == expected


def test_no_record_names_an_owner(registry, monkeypatch):
    resp = _legacy(monkeypatch, OUTSIDE, "agt_11c0")

    body = resp.model_dump_json()
    assert '"owner"' not in body
    assert OWNER not in body


def test_the_stored_plan_holds_the_record_as_served(registry, monkeypatch):
    resp = _legacy(monkeypatch, OUTSIDE, "agt_11c0")

    stored = state.plans[resp.plan_id]
    assert [s.selection for s in stored.plan.steps] == [s.selection for s in resp.steps]


def test_a_fallback_step_is_recorded_as_the_fallback(registry, monkeypatch):
    resp = _legacy(monkeypatch, "agt_nope")

    (step,) = resp.steps
    _assert_well_formed(step)
    assert step.selection is not None
    assert step.selection.path == "fallback"
    assert step.selection.reason == orchestrator_svc._FALLBACK_REASON


# ── the kit ────────────────────────────────────────────────────


def test_every_kit_step_is_recorded_in_its_kit_role(registry):
    resp = asyncio.run(orchestrator_svc.decompose(KIT_INTENT))

    assert resp.steps
    for step in resp.steps:
        _assert_well_formed(step)
        assert step.selection is not None
        assert step.selection.path == "kit"
        assert step.role == BUILT_IN_ROLE[step.agent_id]
        assert step.selection.reason == orchestrator_svc._KIT_REASON


def test_a_kit_substitute_is_recorded_in_the_role_it_fills(registry):
    # seo.brief below the floor: copywrite.v3, off the pipeline, shares `seo`
    # and stands in. It is scored in its own role (copy), not seo.brief's.
    registry["agt_05x7"] = settings.reputation_floor_bps - 1_000

    resp = asyncio.run(orchestrator_svc.decompose(KIT_INTENT))

    (sub,) = [s for s in resp.steps if s.substituted_for == "agt_05x7"]
    assert sub.agent_id == "agt_01h8"
    _assert_well_formed(sub)
    assert sub.selection is not None
    assert sub.role == BUILT_IN_ROLE["agt_05x7"]
    assert sub.selection.reason == orchestrator_svc._SUBSTITUTE_REASON
    (chosen,) = [c for c in sub.selection.candidates if c.chosen]
    assert chosen.role == BUILT_IN_ROLE["agt_01h8"] != sub.role


# ── the Claude planner ─────────────────────────────────────────


@pytest.fixture
def claude_on(fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")


def _answers(fake_claude: FakeClaude, fake_jev: FakeJev, plan: ModelPlan) -> None:
    fake_jev.answer(
        {
            "injection": 0.02,
            "harmful": 0.01,
            "severity": score(0),
            "real_request": 0.96,
            "complexity": choice("complex", confidence=0.9),
        },
        purpose="guard.intent",
    )
    fake_claude.reply(
        SpecDraft(
            goal="A tagline and a landing page for a bakery",
            deliverable="a tagline and a page",
            constraints=[],
            done_criteria=["both are delivered"],
            summary="You want a tagline and a landing page for your bakery.",
        ),
        purpose="improve.spec",
    )
    fake_jev.answer({"injection": 0.02, "harmful": 0.01, "severity": score(0)}, purpose="guard.spec")
    fake_jev.answer({"same_request": 0.92}, purpose="guard.spec.same")
    fake_claude.reply(plan, purpose="planner")


def test_a_planner_step_carries_the_planners_reason(registry, claude_on, fake_claude, fake_jev):
    _answers(
        fake_claude,
        fake_jev,
        ModelPlan(steps=[planned(OUTSIDE, "write the tagline", role="copy"), planned("agt_11c0", "build the page")]),
    )

    resp = asyncio.run(orchestrator_svc.decompose(INTENT))

    assert {s.agent_id for s in resp.steps} == {OUTSIDE, "agt_11c0"}
    for step in resp.steps:
        _assert_well_formed(step)
        assert step.selection is not None
        assert (step.selection.path, step.selection.reason) == ("planner", REASON)
    by_id = {s.agent_id: s for s in resp.steps}
    assert by_id[OUTSIDE].role == "copy"
    assert by_id["agt_11c0"].role == BUILT_IN_ROLE["agt_11c0"]


# ── the cap ────────────────────────────────────────────────────


def _candidate(agent_id: str, *, exclusion: str | None, rank: int | None) -> selection.Candidate:
    metrics = selection.Metrics(
        dispatches=0,
        delivered=0,
        counted_failures=0,
        delivered_bps=None,
        p90_ms=None,
        upheld_disputes=0,
        settled_jobs=0,
        settled_stroops=0,
        dispute_ub_bps=0,
        quality_lb_bps=None,
        reliability_lb_bps=0,
        speed_bps=0,
        value_bps=0,
        verdict="unavailable",
    )
    return selection.Candidate(
        agent_id=agent_id,
        role="copy",
        owner=OWNER,
        admission="admitted",
        score_bps=None,
        lower_bound_bps=None,
        smoothed_bps=None,
        metrics=metrics,
        eligible=exclusion is None,
        exclusion=exclusion,  # type: ignore[arg-type]
        exploration=False,
        rank=rank,
    )


def test_the_excluded_are_capped_and_the_chosen_never_cut(registry):
    excluded = tuple(_candidate(f"ext_x{n:02d}", exclusion="below_floor", rank=None) for n in range(20))
    for c in excluded:
        state.agents.setdefault(c.agent_id, state.agents[OUTSIDE].model_copy(update={"id": c.agent_id}))
    roles = {"copy": selection.RoleShortlist("copy", (_candidate(OUTSIDE, exclusion=None, rank=1),), excluded)}
    chosen = excluded[18].agent_id
    step = PlanStep(agent_id=chosen, rationale="x", price_stroops=1, est_eta_seconds=1.0)

    stamped = orchestrator_svc._with_selection(
        step, role="copy", reason="r", path="planner", exploration=False, roles=roles
    )

    record = stamped.selection
    assert record is not None
    ids = [c.agent_id for c in record.candidates]
    assert ids[:2] == [OUTSIDE, chosen]
    assert len(ids) == 2 + SELECTION_EXCLUDED_CAP
    assert record.excluded_more == 19 - SELECTION_EXCLUDED_CAP
    assert ids.count(chosen) == 1


def test_the_record_round_trips_through_json(registry, monkeypatch):
    resp = _legacy(monkeypatch, OUTSIDE)

    again = DecomposeResponse.model_validate(json.loads(resp.model_dump_json()))

    assert again.steps[0].selection == resp.steps[0].selection


# ── the 90-day table ───────────────────────────────────────────


def _stored_rows(plan_id: str) -> list[selection_store.SelectionRow]:
    async def go() -> list[selection_store.SelectionRow]:
        await selection_store.flush()
        return await selection_store.get_selection_store().plan_rows(plan_id)

    return asyncio.run(go())


def test_every_served_step_gets_a_row(registry, monkeypatch):
    resp = _legacy(monkeypatch, OUTSIDE, "agt_11c0")

    rows = _stored_rows(resp.plan_id)

    assert [(r.step_index, r.plan_steps, r.chosen, r.path) for r in rows] == [
        (0, 2, OUTSIDE, "legacy"),
        (1, 2, "agt_11c0", "legacy"),
    ]
    (outside,) = [c for c in rows[0].candidates if c["agent_id"] == OUTSIDE]
    assert (outside["owner"], outside["executor"], "agent_name" in outside) == (OWNER, "external", False)


def test_every_kit_step_gets_a_row(registry):
    resp = asyncio.run(orchestrator_svc.decompose(KIT_INTENT))

    rows = _stored_rows(resp.plan_id)

    assert [r.chosen for r in rows] == [s.agent_id for s in resp.steps]
    assert {r.path for r in rows} == {"kit"}
