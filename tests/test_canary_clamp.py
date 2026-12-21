"""The per-plan canary cap (S2-11, S11-D): a canary agent gets at most CANARY_STEPS_PER_PLAN steps in a plan.

The clamp is the last gate before a plan is stored, and both planners go
through it, so the cap lives there. Which offered agents are canary comes from
one admission read per decompose, taken beside the reputation read; a failed
read caps every offered external the mirror does not show admitted (fail
closed). On a planner's own decompose that read also feeds selection, which
holds every outside agent out of the plan when it fails (W2-D1), so the cap's
fail-closed rule is a backstop there. The per-day cap is the execute gate's
(tests/test_execute_gate.py).

The kit path is not capped here: it uses each substitute at most once
(`taken`), so a canary agent never holds more than one kit step anyway.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from planned import planned

from app.agents.orchestrator import ModelPlan
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, Plan, PlanStep
from app.seed import seed_registry
from app.services import admission, binding_registry, orchestrator_svc
from app.services.orchestrator_svc import _clamp, _Shortlist
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")

CANARY = "ext_canary1"
ADMITTED = "ext_admitted1"
INTENT = "write a haiku about databases"


class _FakeBindings:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _external(agent_id: str) -> Agent:
    return Agent(
        id=agent_id,
        name=f"indexed.{agent_id}",
        skills=["code", "html"],
        price=0.02,
        rep=4.99,
        status="online",
        runs=0,
        source="onchain",
    )


@pytest.fixture
def externals(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Two bound external agents, one in canary and one admitted, with admission on."""
    monkeypatch.setattr(settings, "admission_enabled", True)
    monkeypatch.setattr(settings, "database_url", "")
    # The read's lazy re-probe is tests/test_reprobe.py's subject; here it
    # would start probes of the seeded rows, which never had one.
    monkeypatch.setattr(admission, "refresh_due", lambda rows, now=None: [])
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(_external(CANARY))
    state.add_agent(_external(ADMITTED))
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _FakeBindings(CANARY, ADMITTED))
    asyncio.run(binding_registry.refresh_bound_ids())

    async def seed() -> None:
        store = admission.get_admission_store()
        await store.ensure(CANARY, "canary", 1.0)
        await store.ensure(ADMITTED, "admitted", 1.0)

    asyncio.run(seed())
    admission._mirror_loaded = True
    admission._set_mirror(CANARY, "canary", 1.0, None)
    admission._set_mirror(ADMITTED, "admitted", 1.0, None)
    yield
    state.agents.clear()
    state.agents.update(saved)
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _FakeBindings())
    asyncio.run(binding_registry.refresh_bound_ids())


def _proposed(*agent_ids: str) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(agent_id=a, rationale=f"part {i}", est_eta_seconds=1.0, tier=None)
        for i, a in enumerate(agent_ids)
    ]


def _shortlist(*, canary: frozenset[str] = frozenset()) -> _Shortlist:
    return _Shortlist("", [], frozenset({CANARY, ADMITTED, "agt_11c0"}), canary=canary)


# ── the clamp ───────────────────────────────────────────────────


def test_a_canary_agent_keeps_one_step_a_plan_by_default(externals):
    clamped = _clamp(_proposed(CANARY, CANARY, "agt_11c0", CANARY), _shortlist(canary=frozenset({CANARY})), {})

    assert [s.agent_id for s in clamped.steps] == [CANARY, "agt_11c0"]


def test_the_per_plan_cap_is_the_setting(externals, monkeypatch):
    monkeypatch.setattr(settings, "canary_steps_per_plan", 2)

    clamped = _clamp(_proposed(CANARY, CANARY, CANARY), _shortlist(canary=frozenset({CANARY})), {})

    assert [s.agent_id for s in clamped.steps] == [CANARY, CANARY]


def test_admitted_and_built_in_agents_are_not_capped(externals):
    clamped = _clamp(_proposed(ADMITTED, ADMITTED, "agt_11c0", "agt_11c0"), _shortlist(canary=frozenset({CANARY})), {})

    assert [s.agent_id for s in clamped.steps] == [ADMITTED, ADMITTED, "agt_11c0", "agt_11c0"]


def test_a_shortlist_without_canary_agents_caps_nothing(externals):
    clamped = _clamp(_proposed(CANARY, CANARY), _shortlist(), {})

    assert [s.agent_id for s in clamped.steps] == [CANARY, CANARY]


def test_a_dropped_step_does_not_use_the_canary_room(externals):
    # A repeated (agent, rationale) pair is dropped by the dedupe BEFORE the
    # cap is consulted, so it cannot hold back the agent's next real step.
    steps = [
        SimpleNamespace(agent_id=CANARY, rationale="same", est_eta_seconds=1.0, tier=None),
        SimpleNamespace(agent_id=CANARY, rationale="same", est_eta_seconds=1.0, tier=None),
    ]

    clamped = _clamp(steps, _shortlist(canary=frozenset({CANARY})), {})

    assert [s.agent_id for s in clamped.steps] == [CANARY]


def test_a_held_step_is_logged(externals, caplog):
    with caplog.at_level(logging.INFO, logger="app.services.orchestrator_svc"):
        _clamp(_proposed(CANARY, CANARY), _shortlist(canary=frozenset({CANARY})), {})

    assert f"held a canary step: agent_id={CANARY}" in caplog.text


# ── the decompose read ──────────────────────────────────────────


def _plan_returning(*agent_ids: str):
    async def arun(prompt):
        steps = [
            PlanStep(agent_id=a, rationale=f"part {i}", est_price_usdc=0.05, est_eta_seconds=1.0)
            for i, a in enumerate(agent_ids)
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    return arun


def _legacy(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> list[str]:
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_returning(*agent_ids))
    resp = asyncio.run(orchestrator_svc.decompose(INTENT))
    # The served order is the flow order (`_handoff_order`): both externals are
    # in build_web, so by id, `ext_admitted1` first.
    return [s.agent_id for s in resp.steps]


def test_the_legacy_planner_caps_a_canary_agent(externals, monkeypatch):
    assert _legacy(monkeypatch, CANARY, CANARY, ADMITTED, ADMITTED) == [ADMITTED, ADMITTED, CANARY]


def test_the_cap_follows_the_database_not_a_stale_mirror(externals, monkeypatch):
    # The mirror lags another instance's promotion; the decompose read is the
    # fresher truth and wins.
    asyncio.run(admission.get_admission_store().transition(CANARY, "canary", "admitted", now=2.0))

    assert _legacy(monkeypatch, CANARY, CANARY) == [CANARY, CANARY]


def test_a_failed_read_caps_every_offered_external_the_mirror_does_not_show_admitted(externals):
    # The backstop on its own: selection holds outside agents out on a failed
    # read before any shortlist reaches the cap.
    marked = orchestrator_svc._with_canary(_shortlist(), None)

    assert marked.canary == frozenset({CANARY})


def test_a_failed_read_with_the_mirror_unloaded_caps_every_offered_external(externals, monkeypatch):
    admission._mirror.clear()
    admission._mirror_loaded = False
    monkeypatch.setattr(admission, "ensure_mirror_loaded", lambda: None)

    marked = orchestrator_svc._with_canary(_shortlist(), None)

    assert marked.canary == frozenset({CANARY, ADMITTED})


def _failed_read_plan(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> Any:
    async def down(agent_ids: Any) -> None:
        return None

    monkeypatch.setattr(admission, "plan_states", down)
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", _plan_returning(*agent_ids))
    return asyncio.run(orchestrator_svc.decompose(INTENT))


def test_a_failed_read_holds_every_external_out_of_the_legacy_plan(externals, monkeypatch):
    resp = _failed_read_plan(monkeypatch, CANARY, CANARY, ADMITTED, ADMITTED)

    assert {s.agent_id for s in resp.steps}.isdisjoint({CANARY, ADMITTED})
    held = [n for n in resp.notices if n.agent_id in (CANARY, ADMITTED)]
    assert [(n.agent_id, n.kind, n.reason_code, n.lower_bound_bps) for n in held] == [
        (ADMITTED, "excluded", "not_admitted", None),
        (CANARY, "excluded", "not_admitted", None),
    ]
    assert all("could not be read" in n.reason for n in held)


def test_a_failed_read_with_the_mirror_unloaded_holds_every_external_out(externals, monkeypatch):
    admission._mirror.clear()
    admission._mirror_loaded = False
    monkeypatch.setattr(admission, "ensure_mirror_loaded", lambda: None)

    resp = _failed_read_plan(monkeypatch, CANARY, CANARY, ADMITTED, ADMITTED)

    assert {s.agent_id for s in resp.steps}.isdisjoint({CANARY, ADMITTED})


def test_nothing_is_read_or_capped_while_admission_is_disabled(externals, monkeypatch):
    monkeypatch.setattr(settings, "admission_enabled", False)

    def no_store() -> Any:
        raise AssertionError("admission is off; the decompose must not read it")

    monkeypatch.setattr(admission, "get_admission_store", no_store)

    assert _legacy(monkeypatch, CANARY, CANARY) == [CANARY, CANARY]


def test_a_plan_with_no_external_agents_in_reach_reads_nothing(externals, monkeypatch):
    # External routing off and no watched mirror rows: the id set is empty,
    # and an empty set costs no query.
    monkeypatch.setattr(settings, "routing_mode", "off")
    admission._mirror.clear()
    asked: list[Any] = []
    real = admission.plan_states

    async def spy(agent_ids: Any) -> Any:
        asked.append(list(agent_ids))
        return await real(agent_ids)

    monkeypatch.setattr(admission, "plan_states", spy)

    def no_store() -> Any:
        raise AssertionError("nothing to read")

    monkeypatch.setattr(admission, "get_admission_store", no_store)

    assert _legacy(monkeypatch, "agt_11c0") == ["agt_11c0"]
    assert asked in ([], [[]])


def test_the_read_covers_offered_externals_and_watched_bound_ones(externals, monkeypatch):
    # A demoted bound agent no plan can route to is still read, so the lazy
    # re-probe reaches it (D8); a watched id that is no longer bound is not.
    admission._set_mirror("ext_demoted1", "demoted", 1.0, None)
    admission._set_mirror("ext_gone1", "canary", 1.0, None)
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _FakeBindings(CANARY, ADMITTED, "ext_demoted1"))
    asyncio.run(binding_registry.refresh_bound_ids())
    asked: list[list[str]] = []

    async def spy(agent_ids: Any) -> dict[str, Any]:
        asked.append(list(agent_ids))
        return {}

    monkeypatch.setattr(admission, "plan_states", spy)

    _legacy(monkeypatch, "agt_11c0")

    assert asked == [sorted({CANARY, ADMITTED, "ext_demoted1"})]


@pytest.fixture
def claude_on(fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")


def test_the_claude_planner_caps_a_canary_agent(externals, claude_on, fake_claude, fake_jev):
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
    from app.services.prompt_improver import SpecDraft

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
            # Both externals list `code` and `html`, so selection places them in build_web.
            planned(a, f"part {i}", role="build_web")
            for i, a in enumerate([CANARY, CANARY, ADMITTED])
        ]
    )
    fake_claude.reply(plan, purpose="planner")

    resp = asyncio.run(orchestrator_svc.decompose(INTENT))

    assert [s.agent_id for s in resp.steps] == [ADMITTED, CANARY]


def test_a_failed_read_is_none_and_logged(externals, monkeypatch, caplog):
    class _Down:
        async def get_many(self, agent_ids: Any) -> Any:
            raise admission.StoreUnavailable(admission.STORE_NAME, OSError("down"))

    monkeypatch.setattr(admission, "get_admission_store", lambda: _Down())

    with caplog.at_level(logging.WARNING, logger="app.services.admission"):
        assert asyncio.run(admission.plan_states([CANARY])) is None

    assert "decompose read failed (StoreUnavailable)" in caplog.text


def test_states_for_nothing_reads_nothing(externals, monkeypatch):
    def no_store() -> Any:
        raise AssertionError("nothing to read")

    monkeypatch.setattr(admission, "get_admission_store", no_store)

    assert asyncio.run(admission.states_for([])) == {}
