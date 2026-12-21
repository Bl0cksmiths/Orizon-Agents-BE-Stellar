"""Routing policy: what a plan may use at all, before the floor or the model judge it.

Two rules, enforced in code (`orchestrator_svc.plannable`), on every planning
path — the Claude planner, the legacy planner and the curated kits:

  * a built-in agent whose worker only SIMULATES its output is never planned,
    since a buyer must never be charged for simulated work — and it is named
    on the plan card under `simulated_worker`;
  * an external operator agent is planned only under `ROUTING_MODE=admitted`,
    and then only while its admission state is canary or admitted (S2-24).
    Off (the default, owner decision 2026-10-06), it is named on the card under
    `external_not_routed` however good its reputation; admitted, it competes
    under the floor and the selection score. tests/test_routing_mode.py covers
    the admission states; here every bound agent reads as admitted.

The simulated agent here is installed by the test rather than taken from the
seeded catalog, so these tests keep meaning the same thing as the catalog's
simulated agents get real workers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from planned import planned

from app.agents import registry as worker_registry
from app.agents.orchestrator import ModelPlan
from app.agents.workers.claude_only import ClaudeOnlyWorker
from app.agents.workers.mock import MockWorker
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, DecomposeResponse, Plan, PlanStep
from app.seed import seed_registry
from app.services import admission, binding_registry, orchestrator_svc, reputation_svc
from app.services.plan_notices import EXTERNAL_POLICY_ID
from app.services.prompt_improver import SpecDraft
from app.services.reputation_svc import RepInfo
from app.state import state

EXTERNAL = "ext_star"  # bound, healthy, the best reputation in the registry
UNBOUND = "ext_idle"  # registered on-chain, nothing bound
SIMULATED = "agt_sim1"  # a built-in agent whose worker only simulates

INTENT = "build a landing page for my bakery with opening hours"
KIT_INTENT = "make me a tetris game"


class _Store:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _load_bound(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> None:
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Store(*agent_ids))
    asyncio.run(binding_registry.refresh_bound_ids())


def _rep(agent_id: str, bps: int) -> RepInfo:
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=bps,
        lower_bound_bps=bps,
        avg_bps=bps,
        count=40,
        weight=40 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


def _onchain(agent_id: str) -> Agent:
    return Agent(
        id=agent_id,
        name=f"operator.{agent_id}",
        skills=["code", "html", "ui", "tokens"],
        price=0.001,  # cheaper than every built-in agent, too
        rep=5.0,
        status="online",
        runs=900,
        source="onchain",
    )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[str]]]:
    """Seeded catalog + a top-rated bound external + an unbound one + a simulated
    built-in agent. Yields the agent-id lists each reputation read asked for."""
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(_onchain(EXTERNAL))
    state.add_agent(_onchain(UNBOUND))
    state.add_agent(
        Agent(id=SIMULATED, name="sim.agent", skills=["copy"], price=0.005, rep=5.0, status="online", runs=1)
    )
    monkeypatch.setitem(worker_registry.WORKERS, SIMULATED, MockWorker(SIMULATED, "sim.agent"))
    _load_bound(monkeypatch, EXTERNAL)

    asked: list[list[str]] = []

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        asked.append(list(agent_ids))
        # The external agent outscores every built-in agent by a distance.
        return {a: _rep(a, 9900 if a == EXTERNAL else 8000) for a in agent_ids}

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)

    async def _no_pause() -> None:
        return None

    monkeypatch.setattr(orchestrator_svc, "_kit_thinking", _no_pause)
    yield asked
    _load_bound(monkeypatch)
    state.agents.clear()
    state.agents.update(saved)


@pytest.fixture
def claude_on(monkeypatch: pytest.MonkeyPatch, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")


def _screened(fake_claude: FakeClaude, fake_jev: FakeJev, planner: Any) -> None:
    """A clean guard, improver and re-check; `planner` answers the planning call."""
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
            goal="Get a landing page for a bakery",
            deliverable="a single-page HTML landing page",
            constraints=["shows opening hours"],
            done_criteria=["the opening hours are visible"],
            summary="A one-page bakery website that shows its opening hours.",
        ),
        purpose="improve.spec",
    )
    fake_jev.answer({"injection": 0.02, "harmful": 0.01, "severity": score(0)}, purpose="guard.spec")
    fake_jev.answer({"same_request": 0.92}, purpose="guard.spec.same")
    if callable(planner):
        fake_claude.respond_with(planner, purpose="planner")
    else:
        fake_claude.reply(planner, purpose="planner")


# The roles the planner names for the agents that are not built in: the
# external is listed under build_web (and design), the simulated agent under copy.
_ROLES = {EXTERNAL: "build_web", UNBOUND: "build_web", SIMULATED: "copy"}


def _plan(*agent_ids: str) -> ModelPlan:
    return ModelPlan(steps=[planned(a, f"step for {a}", role=_ROLES.get(a)) for a in agent_ids])


def _decompose(intent: str = INTENT) -> DecomposeResponse:
    return asyncio.run(orchestrator_svc.decompose(intent))


def _codes(resp: DecomposeResponse) -> dict[str, str]:
    return {n.agent_id: n.reason_code for n in resp.notices}


def _admit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ROUTING_MODE=admitted`, every bound outside agent read as admitted (the `admitted_routing` fixture)."""
    monkeypatch.setattr(settings, "routing_mode", "admitted")
    monkeypatch.setattr(admission, "routable_state", lambda agent_id: True)


# ── ROUTING_MODE off (the default) ─────────────────────────────


def test_the_switch_defaults_off() -> None:
    assert type(settings).model_fields["routing_mode"].default == "off"


def test_a_top_rated_external_agent_is_never_offered_or_planned(
    registry: list[list[str]], claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    # The model names the external agent anyway — first, as the best-rated and
    # cheapest builder in the marketplace.
    _screened(fake_claude, fake_jev, _plan(EXTERNAL, "agt_11c0", "agt_12r0"))

    resp = _decompose()

    (call,) = fake_claude.calls_for("planner")
    assert f"id={EXTERNAL} " not in call.system
    assert f"id={UNBOUND} " not in call.system
    assert [s.agent_id for s in resp.steps] == ["agt_11c0", "agt_12r0"]
    assert all(s.executor == "built_in" for s in resp.steps)
    # The card says why ONCE, in the policy's own words, naming no outside
    # agent — not one notice per agent, and not as an endpoint problem.
    external = [n for n in resp.notices if n.reason_code == "external_not_routed"]
    assert [(n.agent_id, n.agent_name) for n in external] == [(EXTERNAL_POLICY_ID, None)]
    assert EXTERNAL not in _codes(resp)
    assert UNBOUND not in _codes(resp)
    assert "unbound_endpoint" not in _codes(resp).values()
    # And its reputation was never even read: nothing could have used it.
    assert all(EXTERNAL not in ids for ids in registry)


def test_a_plan_of_only_external_steps_falls_back_to_a_built_in_agent(
    registry: list[list[str]], claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _screened(fake_claude, fake_jev, _plan(EXTERNAL))

    resp = _decompose()

    assert resp.planner_fallback is True
    assert [s.agent_id for s in resp.steps] == ["agt_01h8"]


def test_the_clamp_holds_the_policy_if_the_switch_turns_off_mid_plan(
    registry: list[list[str]],
    claude_on: None,
    fake_claude: FakeClaude,
    fake_jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Offered under `admitted`; the mode is `off` by the time the plan comes
    # back. The clamp asks again at the point of use.
    _admit(monkeypatch)

    def planner(request: Any) -> ModelPlan:
        assert f"id={EXTERNAL} " in request.system
        monkeypatch.setattr(settings, "routing_mode", "off")
        return _plan(EXTERNAL, "agt_11c0")

    _screened(fake_claude, fake_jev, planner)
    resp = _decompose()

    assert [s.agent_id for s in resp.steps] == ["agt_11c0"]


def test_the_legacy_planner_holds_the_same_policy(registry: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "orchestrator_provider", "openai")
    seen: list[str] = []

    async def arun(prompt: str) -> SimpleNamespace:
        seen.append(prompt)
        steps = [
            PlanStep(agent_id=a, rationale="model step", est_price_usdc=0.0, est_eta_seconds=1.0)
            for a in (EXTERNAL, SIMULATED, "agt_11c0")
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)

    resp = _decompose("write a haiku about databases")

    assert f"id={EXTERNAL} " not in seen[0]
    assert f"id={SIMULATED} " not in seen[0]
    assert [s.agent_id for s in resp.steps] == ["agt_11c0"]
    assert _codes(resp)[EXTERNAL_POLICY_ID] == "external_not_routed"
    assert _codes(resp)[SIMULATED] == "simulated_worker"


def test_a_kit_never_promotes_an_external_agent_into_a_slot(
    registry: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # code.gen falls below the floor; the external agent shares its skills and
    # clears it, so under `admitted` it would stand in (the end of this test).
    monkeypatch.setattr(settings, "orchestrator_provider", "openai")

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {a: _rep(a, 100 if a == "agt_11c0" else 9900 if a == EXTERNAL else 8000) for a in agent_ids}

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)

    resp = _decompose(KIT_INTENT)

    assert EXTERNAL not in [s.agent_id for s in resp.steps]
    assert all(n.replacement_id != EXTERNAL for n in resp.notices)
    assert _codes(resp)[EXTERNAL_POLICY_ID] == "external_not_routed"

    _admit(monkeypatch)
    resp = _decompose(KIT_INTENT)

    assert EXTERNAL in [s.agent_id for s in resp.steps]


def test_a_kit_holds_the_policy_if_the_switch_turns_off_during_its_pause(
    registry: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Snapshot taken under `admitted`, so the external agent is in the
    # substitute pool; the mode goes `off` during the kit's thinking pause,
    # and the point-of-use check keeps it out of code.gen's slot.
    monkeypatch.setattr(settings, "orchestrator_provider", "openai")
    _admit(monkeypatch)

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {a: _rep(a, 100 if a == "agt_11c0" else 9900 if a == EXTERNAL else 8000) for a in agent_ids}

    async def switch_off() -> None:
        settings.routing_mode = "off"

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)
    monkeypatch.setattr(orchestrator_svc, "_kit_thinking", switch_off)

    resp = _decompose(KIT_INTENT)

    assert EXTERNAL not in [s.agent_id for s in resp.steps]


def test_one_policy_notice_however_many_outside_agents_are_listed(
    registry: list[list[str]], caplog: pytest.LogCaptureFixture
) -> None:
    for i in range(40):
        state.add_agent(_onchain(f"ext_crowd{i:02d}"))
    try:
        with caplog.at_level("INFO", logger="app.services.orchestrator_svc"):
            shortlist = orchestrator_svc._routable_registry({a.id: _rep(a.id, 8000) for a in state.list_agents()})
    finally:
        for i in range(40):
            state.agents.pop(f"ext_crowd{i:02d}", None)

    external = [n for n in shortlist.notices if n.reason_code == "external_not_routed"]
    assert len(external) == 1
    assert external[0].agent_id == EXTERNAL_POLICY_ID
    assert all(not n.agent_id.startswith("ext_") for n in shortlist.notices)
    # The per-agent detail is in the server log, not on the card.
    assert any("ext_crowd00" in r.getMessage() and EXTERNAL in r.getMessage() for r in caplog.records)


def test_no_policy_notice_when_no_outside_agent_is_listed(registry: list[list[str]]) -> None:
    state.agents.pop(EXTERNAL)
    state.agents.pop(UNBOUND)

    shortlist = orchestrator_svc._routable_registry({a.id: _rep(a.id, 8000) for a in state.list_agents()})

    assert all(n.reason_code != "external_not_routed" for n in shortlist.notices)


# ── ROUTING_MODE admitted: outside agents compete on merit ─────


def test_with_the_switch_on_an_external_agent_competes_on_merit(
    registry: list[list[str]],
    claude_on: None,
    fake_claude: FakeClaude,
    fake_jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _admit(monkeypatch)
    _screened(fake_claude, fake_jev, _plan("agt_01h8", EXTERNAL))

    resp = _decompose()

    (call,) = fake_claude.calls_for("planner")
    assert f"id={EXTERNAL} " in call.system
    assert f"id={UNBOUND} " not in call.system
    assert [s.agent_id for s in resp.steps] == ["agt_01h8", EXTERNAL]
    assert resp.steps[1].executor == "external"
    codes = _codes(resp)
    assert EXTERNAL not in codes
    assert codes[UNBOUND] == "unbound_endpoint"
    assert "external_not_routed" not in codes.values()
    assert any(EXTERNAL in ids for ids in registry)


def test_with_the_switch_on_the_floor_still_judges_an_external_agent(
    registry: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _admit(monkeypatch)
    reps = {a.id: _rep(a.id, 8000) for a in state.list_agents()}
    reps[EXTERNAL] = _rep(EXTERNAL, 0)

    shortlist = orchestrator_svc._routable_registry(reps)

    assert EXTERNAL not in shortlist.offered
    assert {n.agent_id: n.reason_code for n in shortlist.notices}[EXTERNAL] == "below_floor"


# ── simulated workers: never planned, whatever the mode ────────


@pytest.mark.parametrize("admitted", [False, True])
def test_a_simulated_agent_is_never_offered_or_planned(
    registry: list[list[str]],
    claude_on: None,
    fake_claude: FakeClaude,
    fake_jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
    admitted: bool,
) -> None:
    if admitted:
        _admit(monkeypatch)
    _screened(fake_claude, fake_jev, _plan(SIMULATED, "agt_01h8"))

    resp = _decompose()

    (call,) = fake_claude.calls_for("planner")
    assert f"id={SIMULATED} " not in call.system
    assert [s.agent_id for s in resp.steps] == ["agt_01h8"]
    assert _codes(resp)[SIMULATED] == "simulated_worker"
    assert all(SIMULATED not in ids for ids in registry)


def test_a_simulated_agent_is_never_a_floor_substitute(registry: list[list[str]]) -> None:
    # design.figma below the floor; the simulated agent shares its "figma"
    # skill and clears the floor, and nothing else off the kit pipeline that
    # may be planned shares a skill with it.
    designated = state.agents["agt_02k2"]
    state.agents[SIMULATED] = state.agents[SIMULATED].model_copy(update={"skills": ["figma"]})
    reps = {a.id: _rep(a.id, 8000) for a in state.list_agents()}
    reps[designated.id] = _rep(designated.id, 0)
    reps[SIMULATED] = _rep(SIMULATED, 9999)

    assert orchestrator_svc._floor_substitute(designated, reps, taken=set()) is None


def test_the_seeded_catalog_is_offered_exactly_where_a_real_worker_stands(registry: list[list[str]]) -> None:
    # True of whatever the catalog holds today: an agent becomes plannable the
    # moment its real worker replaces the simulation, with no planner change.
    seeded = [a for a in state.list_agents() if a.source == "seeded" and a.id != SIMULATED]

    for agent in seeded:
        worker = worker_registry.get_worker(agent.id)
        assert worker is not None
        assert orchestrator_svc.plannable(agent, on_claude=True) is (worker.real is True), agent.id


# ── Claude-only workers while the workers are off Claude ───────

CLAUDE_ONLY = [aid for aid, w in worker_registry.WORKERS.items() if isinstance(w, ClaudeOnlyWorker)]


def test_the_claude_only_workers_are_the_four_new_agents() -> None:
    assert sorted(CLAUDE_ONLY) == ["agt_03d9", "agt_06q4", "agt_07w3", "agt_10b6"]


def test_off_claude_the_claude_only_agents_are_not_offered_and_the_card_says_why(
    registry: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "orchestrator_provider", "openai")
    seen: list[str] = []

    async def arun(prompt: str) -> SimpleNamespace:
        seen.append(prompt)
        steps = [
            PlanStep(agent_id=a, rationale="model step", est_price_usdc=0.0, est_eta_seconds=1.0)
            for a in ("agt_07w3", "agt_10b6", "agt_01h8")
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)

    resp = _decompose("write ads for my bakery in Spanish")

    assert all(f"id={aid} " not in seen[0] for aid in CLAUDE_ONLY)
    assert [s.agent_id for s in resp.steps] == ["agt_01h8"]
    assert {aid: _codes(resp).get(aid) for aid in CLAUDE_ONLY} == dict.fromkeys(CLAUDE_ONLY, "provider_unavailable")
    assert all(aid not in ids for ids in registry for aid in CLAUDE_ONLY)


def test_on_claude_the_claude_only_agents_are_offered(
    registry: list[list[str]], claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _screened(fake_claude, fake_jev, _plan("agt_09l5", "agt_01h8", "agt_07w3"))

    resp = _decompose()

    (call,) = fake_claude.calls_for("planner")
    assert all(f"id={aid} " in call.system for aid in CLAUDE_ONLY)
    assert [s.agent_id for s in resp.steps] == ["agt_09l5", "agt_01h8", "agt_07w3"]
    assert "provider_unavailable" not in _codes(resp).values()


def test_off_claude_a_kit_never_substitutes_a_claude_only_agent(
    registry: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # code.gen below the floor; code.next shares its "code"-adjacent role on
    # Claude, but off Claude nothing that runs on Claude only may stand in.
    monkeypatch.setattr(settings, "orchestrator_provider", "openai")
    designated = state.agents["agt_02k2"]
    state.agents["agt_03d9"] = state.agents["agt_03d9"].model_copy(update={"skills": ["figma"]})
    reps = {a.id: _rep(a.id, 8000) for a in state.list_agents()}
    reps[designated.id] = _rep(designated.id, 0)
    reps["agt_03d9"] = _rep("agt_03d9", 9999)

    assert orchestrator_svc._floor_substitute(designated, reps, taken=set()) is None
    assert orchestrator_svc.plannable(state.agents["agt_03d9"], on_claude=True)
