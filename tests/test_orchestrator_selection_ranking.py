"""Every orchestrator ranking site sorts by the selection score (S2-13 row 13).

Five places pick one agent over another: the prompt cap, the free-form
starvation backstop, the kit floor substitute, the kit backstop and the
fallback agent. They all used `_backstop_rank` — smoothed reputation, id
breaking ties — and now rank by `(-score, -smoothed, id)`, one rule, from one
score book per decompose. Which agents each site may choose from is
unchanged: the floor, the offered set and the builder-first rule all stand.

A decompose reads selection's inputs once, beside the reputation and
admission reads it already takes: one metrics read, bounded and never
failing the plan.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.orchestrator import ModelPlan, PlannedStep
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, Plan, PlanStep
from app.seed import seed_registry
from app.services import admission, agent_metrics, orchestrator_svc, selection
from app.services.agent_metrics import AgentMetrics
from app.services.reputation_svc import RepInfo
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")

FREE_FORM_INTENT = "write a haiku about databases"
KIT_INTENT = "tetris game in html"


def _info(agent_id: str, *, smoothed: int, lower: int) -> RepInfo:
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=smoothed,
        lower_bound_bps=lower,
        avg_bps=smoothed,
        count=3,
        weight=5 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


def _proven(agent_id: str) -> AgentMetrics:
    return AgentMetrics(
        agent_id=agent_id,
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
        updated_at=1.0,
    )


@pytest.fixture
def seeded() -> Iterator[None]:
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    yield
    state.agents.clear()
    state.agents.update(saved)


def _starved() -> dict[str, RepInfo]:
    """Nobody clears the floor; smoothed fans out by registry position, the bounds all equal."""
    return {a.id: _info(a.id, smoothed=1000 + i * 10, lower=100) for i, a in enumerate(state.list_agents())}


def _clearing(**lifted: tuple[int, int]) -> dict[str, RepInfo]:
    reps = {a.id: _info(a.id, smoothed=8000 + i, lower=6000) for i, a in enumerate(state.list_agents())}
    for agent_id, (lower, smoothed) in lifted.items():
        reps[agent_id] = _info(agent_id, smoothed=smoothed, lower=lower)
    return reps


# ── the rank key ────────────────────────────────────────────────────────────


def test_the_rank_is_score_then_smoothed_then_id(seeded: None) -> None:
    agent = state.agents["agt_06q4"]
    reps = {"agt_06q4": _info("agt_06q4", smoothed=7100, lower=6000)}

    assert orchestrator_svc._backstop_rank(agent, reps, {"agt_06q4": 6400}) == (-6400, -7100, "agt_06q4")


def test_an_agent_with_no_score_ranks_as_zero_never_its_own_claim(seeded: None) -> None:
    agent = state.agents["agt_06q4"]

    assert orchestrator_svc._backstop_rank(agent, {}, {}) == (0, 0, "agt_06q4")


# ── the free-form shortlist ─────────────────────────────────────────────────


def test_the_starvation_backstop_readmits_by_score(seeded: None) -> None:
    """agt_01h8 has the lowest smoothed score but the best lower bound, so the best selection score."""
    reps = _starved()
    reps["agt_01h8"] = _info("agt_01h8", smoothed=500, lower=5400)

    shortlist = orchestrator_svc._routable_registry(reps)

    assert shortlist.offered == {"agt_01h8", "agt_12r0", "agt_11c0"}


def test_with_equal_scores_the_backstop_keeps_the_smoothed_order(seeded: None) -> None:
    """The value term's role minimum is over floor-clearing agents only, so a
    starved registry scores alike and smoothed decides, as it always did."""
    assert orchestrator_svc._routable_registry(_starved()).offered == {"agt_12r0", "agt_11c0", "agt_10b6"}


def test_metrics_reach_the_backstop_through_the_score_book(seeded: None) -> None:
    reps = _starved()
    registry = orchestrator_svc._snapshot_registry()
    inputs = selection.SelectionInputs(metrics={"agt_01h8": _proven("agt_01h8")})
    scores = selection.scores_for(registry.routable, reps, inputs)

    shortlist = orchestrator_svc._routable_registry(reps, registry, scores=scores)

    assert shortlist.offered == {"agt_01h8", "agt_12r0", "agt_11c0"}
    assert shortlist.scores == scores


def test_the_prompt_cap_lists_the_best_scored(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "decompose_prompt_max_agents", 3)
    reps = _clearing(agt_01h8=(9000, 6000))

    shortlist = orchestrator_svc._routable_registry(reps)

    assert shortlist.offered == {"agt_01h8", "agt_12r0", "agt_11c0"}


# ── the kit path ────────────────────────────────────────────────────────────


def _designated() -> Agent:
    """A sub-floor kit role whose skills reach three off-kit agents."""
    return Agent(
        id="agt_09l5",
        name="research.pro",
        skills=["seo", "vision", "ads"],
        price=0.02,
        rep=0.0,
        status="online",
        runs=0,
    )


def test_a_floor_substitute_is_the_best_scored(seeded: None) -> None:
    reps = _clearing(agt_01h8=(6000, 9500))
    scores = {"agt_01h8": 6000, "agt_06q4": 7000, "agt_07w3": 6500}

    sub = orchestrator_svc._floor_substitute(_designated(), reps, set(), scores=scores)

    assert sub is state.agents["agt_06q4"]


def test_a_floor_substitute_without_a_book_scores_the_registry(seeded: None) -> None:
    reps = _clearing(agt_07w3=(9000, 6000))

    assert orchestrator_svc._floor_substitute(_designated(), reps, set()) is state.agents["agt_07w3"]


def test_the_kit_backstop_puts_the_builder_first_then_the_best_scored(seeded: None) -> None:
    reps = _starved()
    dropped = [
        orchestrator_svc._DroppedKitRole(i, state.agents[a], "r", reps[a])
        for i, a in enumerate(["agt_09l5", "agt_05x7", "agt_02k2", "agt_11c0", "agt_12r0"])
    ]
    scores = {"agt_09l5": 5000, "agt_05x7": 5200, "agt_02k2": 4000, "agt_11c0": 1000, "agt_12r0": 4500}

    readmitted, _ = orchestrator_svc._kit_backstop(dropped, 0, reps, lambda _: None, scores=scores)

    assert {step.agent_id for _, step in readmitted} == {"agt_11c0", "agt_05x7", "agt_09l5"}


# ── the fallback agent ──────────────────────────────────────────────────────


def test_the_fallback_is_the_best_scored_offered_agent(seeded: None) -> None:
    reps = _clearing(agt_06q4=(6000, 9900))
    offered = frozenset({"agt_06q4", "agt_07w3"})

    fallback = orchestrator_svc._fallback_agent(offered, reps, scores={"agt_06q4": 6000, "agt_07w3": 7000})

    assert fallback is state.agents["agt_07w3"]


def test_the_fallback_still_prefers_the_copywriter_then_a_floor_clearer(seeded: None) -> None:
    reps = _clearing(agt_07w3=(100, 9900))
    offered = frozenset({"agt_06q4", "agt_07w3"})
    scores = {"agt_06q4": 5000, "agt_07w3": 9000, "agt_01h8": 1}

    assert orchestrator_svc._fallback_agent(offered, reps, scores=scores) is state.agents["agt_06q4"]
    assert orchestrator_svc._fallback_agent(offered | {"agt_01h8"}, reps, scores=scores) is state.agents["agt_01h8"]


# ── one decompose, one read of each ─────────────────────────────────────────


def _plan_naming(*agent_ids: str) -> Any:
    async def arun(_prompt: str) -> object:
        steps = [
            PlanStep(agent_id=a, rationale="model step", est_price_usdc=0.05, est_eta_seconds=1.0) for a in agent_ids
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    return arun


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[list[str]]]:
    """Spy on the decompose's metrics and admission reads; metrics answer `reads["rows"]`."""
    seen: dict[str, Any] = {"metrics": [], "admission": [], "rows": {}}
    real_plan_states = admission.plan_states

    async def load(agent_ids: Any, **_: Any) -> dict[str, AgentMetrics]:
        seen["metrics"].append(sorted(agent_ids))
        return dict(seen["rows"])

    async def plan_states(agent_ids: Any) -> Any:
        seen["admission"].append(list(agent_ids))
        return await real_plan_states(agent_ids)

    monkeypatch.setattr(selection, "load_metrics", load)
    monkeypatch.setattr(admission, "plan_states", plan_states)
    return seen


def _fake_reps(monkeypatch: pytest.MonkeyPatch, reps: dict[str, RepInfo]) -> None:
    async def fetch(_ids: object, *_a: object, **_k: object) -> dict[str, RepInfo]:
        return reps

    monkeypatch.setattr(orchestrator_svc.reputation_svc, "fetch_reps", fetch)


def _routable_ids() -> list[str]:
    return sorted(a.id for a in orchestrator_svc._snapshot_registry().routable)


def test_the_legacy_planner_reads_metrics_and_admission_once(
    seeded: None, monkeypatch: pytest.MonkeyPatch, reads: dict[str, Any]
) -> None:
    _fake_reps(monkeypatch, _clearing())
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_naming("agt_11c0"))

    asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    assert reads["metrics"] == [_routable_ids()]
    assert len(reads["admission"]) == 1


def test_the_kit_path_reads_metrics_once(seeded: None, monkeypatch: pytest.MonkeyPatch, reads: dict[str, Any]) -> None:
    _fake_reps(monkeypatch, _clearing())

    asyncio.run(orchestrator_svc.decompose(KIT_INTENT))

    assert reads["metrics"] == [_routable_ids()]


@pytest.fixture
def claude_on(fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")


def _claude_answers(fake_claude: FakeClaude, fake_jev: FakeJev, *agent_ids: str) -> None:
    from app.services.prompt_improver import SpecDraft

    fake_jev.answer(
        {
            "injection": 0.02,
            "harmful": 0.01,
            "severity": score(0),
            "real_request": 0.96,
            "complexity": choice("moderate", confidence=0.9),
        },
        purpose="guard.intent",
    )
    fake_claude.reply(
        SpecDraft(
            goal="A haiku about databases",
            deliverable="a haiku",
            constraints=[],
            done_criteria=["it is a haiku"],
            summary="You want a haiku about databases.",
        ),
        purpose="improve.spec",
    )
    fake_jev.answer({"injection": 0.02, "harmful": 0.01, "severity": score(0)}, purpose="guard.spec")
    fake_jev.answer({"same_request": 0.92}, purpose="guard.spec.same")
    plan = ModelPlan(
        steps=[
            PlannedStep(agent_id=a, rationale=f"part {i}", est_eta_seconds=1.0, tier="moderate")
            for i, a in enumerate(agent_ids)
        ]
    )
    fake_claude.reply(plan, purpose="planner")


def test_the_claude_planner_reads_metrics_and_admission_once(
    seeded: None,
    claude_on: None,
    fake_claude: FakeClaude,
    fake_jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
    reads: dict[str, Any],
) -> None:
    _fake_reps(monkeypatch, _clearing())
    _claude_answers(fake_claude, fake_jev, "agt_11c0")

    resp = asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    assert [s.agent_id for s in resp.steps] == ["agt_11c0"]
    assert reads["metrics"] == [_routable_ids()]
    assert len(reads["admission"]) == 1


def test_the_fallback_ranks_on_this_decompose_s_metrics(
    seeded: None, monkeypatch: pytest.MonkeyPatch, reads: dict[str, Any]
) -> None:
    """The copywriter is below the floor, the planner names nobody usable: the
    fallback is the best-scored offered agent, and only metrics make it agt_06q4."""
    reps = _clearing(agt_01h8=(100, 9000), agt_06q4=(6000, 6000))
    reads["rows"] = {"agt_06q4": _proven("agt_06q4")}
    _fake_reps(monkeypatch, reps)
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_naming("agt_nope"))

    resp = asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    assert [s.agent_id for s in resp.steps] == ["agt_06q4"]


def test_a_failing_metrics_store_never_fails_the_plan(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def down() -> Any:
        raise RuntimeError("the metrics store is down")

    monkeypatch.setattr(agent_metrics, "get_metrics_store", down)
    _fake_reps(monkeypatch, _clearing())
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_naming("agt_11c0"))

    resp = asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    assert [s.agent_id for s in resp.steps] == ["agt_11c0"]


def test_a_decompose_asks_for_upkeep_of_rows_it_lacks(
    seeded: None, monkeypatch: pytest.MonkeyPatch, reads: dict[str, Any]
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(agent_metrics, "request_refresh", lambda ids: asked.append(list(ids)))
    _fake_reps(monkeypatch, _clearing())
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_naming("agt_11c0"))

    asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    assert asked == [_routable_ids()]


def test_a_decompose_records_selection_coverage(
    seeded: None, monkeypatch: pytest.MonkeyPatch, reads: dict[str, Any]
) -> None:
    _fake_reps(monkeypatch, _clearing())
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_naming("agt_11c0"))

    asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    got = selection.coverage()
    assert got is not None
    assert (got.routable, got.ranked, got.with_metrics) == (len(_routable_ids()), len(_routable_ids()), 0)


def test_a_late_admission_read_scores_fail_closed_and_still_reaches_the_canary_cap(
    seeded: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selection waits for the admission rows only as long as for the metrics; the
    clamp's canary cap still gets the full answer, so the task is never cancelled."""
    monkeypatch.setattr(selection, "LOAD_TIMEOUT_SECONDS", 0.05)
    seen: list[selection.SelectionInputs] = []
    real_shortlists = selection.shortlists

    def spy(agents: Any, reps: Any, inputs: selection.SelectionInputs = selection.EMPTY, **kw: Any) -> Any:
        seen.append(inputs)
        return real_shortlists(agents, reps, inputs, **kw)

    monkeypatch.setattr(selection, "shortlists", spy)

    async def run() -> tuple[bool, Any]:
        async def no_rows() -> dict[str, AgentMetrics]:
            return {}

        async def late_rows() -> dict[str, Any]:
            await asyncio.sleep(0.2)
            return {}

        registry = orchestrator_svc._snapshot_registry()
        admitting = asyncio.create_task(late_rows())
        await orchestrator_svc._select(registry, _clearing(), asyncio.create_task(no_rows()), admitting)
        return admitting.cancelled(), await admitting

    cancelled, rows = asyncio.run(run())

    assert [i.admission for i in seen] == [None]
    assert (cancelled, rows) == (False, {})


def test_a_failed_metrics_read_asks_for_no_upkeep(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that is down is not a store with no rows: rebuilding every routable
    agent's row against it would only hammer it, and wake it, for nothing."""

    def down() -> Any:
        raise RuntimeError("the metrics store is down")

    asked: list[list[str]] = []
    monkeypatch.setattr(agent_metrics, "get_metrics_store", down)
    monkeypatch.setattr(agent_metrics, "request_refresh", lambda ids: asked.append(list(ids)))
    _fake_reps(monkeypatch, _clearing())
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_naming("agt_11c0"))

    resp = asyncio.run(orchestrator_svc.decompose(FREE_FORM_INTENT))

    assert [s.agent_id for s in resp.steps] == ["agt_11c0"]
    assert asked == []
    got = selection.coverage()
    assert got is not None and got.with_metrics == 0
