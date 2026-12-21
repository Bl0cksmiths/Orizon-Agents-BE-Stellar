"""The Claude planner is offered selection's role shortlists, and nothing else (S2-23, W2-D1).

One rule decides who the planner may route to: selection's per-role shortlist,
which floors and ranks on one statistic. The old reputation floor stays only
as the starvation backstop, and that backstop may add built-ins only: an
outside agent never reaches a plan without passing selection. Driven end to
end through `decompose` on the Claude pipeline, so the block the planner was
shown, the set the clamp holds it to and the notices the buyer reads are the
ones production builds.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator

import pytest
from planned import planned

from app.agents.orchestrator import ModelPlan
from app.agents.roles import BUILT_IN_ROLE
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, DecomposeResponse
from app.seed import seed_registry
from app.services import binding_registry, orchestrator_svc, reputation_svc
from app.services.prompt_improver import SpecDraft
from app.services.reputation_svc import RepInfo
from app.state import state

INTENT = "write a tagline and a landing page for my bakery"
COPY_OP = "op_copy_ace"  # an outside copywriter
MISC_OP = "op_misc"  # an outside agent whose skills name no role


class _FakeBindings:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _outside(agent_id: str, skills: list[str]) -> Agent:
    return Agent(
        id=agent_id,
        name=f"operator {agent_id}",
        skills=skills,
        price=0.01,
        rep=5.0,
        status="online",
        runs=0,
        source="onchain",
        owner=f"owner-of-{agent_id}",
    )


def _rep(agent_id: str, *, lower: int) -> RepInfo:
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=lower + 1_000,
        lower_bound_bps=lower,
        avg_bps=lower + 1_000,
        count=40,
        weight=40 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


@pytest.fixture
def claude_on(fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The Claude pipeline over the seeded catalog plus two bound outside agents, external routing on."""
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")
    monkeypatch.setattr(settings, "planner_route_external", True)
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(_outside(COPY_OP, ["copy"]))
    state.add_agent(_outside(MISC_OP, ["haiku", "poems"]))
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _FakeBindings(COPY_OP, MISC_OP))
    asyncio.run(binding_registry.refresh_bound_ids())
    yield
    state.agents.clear()
    state.agents.update(saved)


def _reps(monkeypatch: pytest.MonkeyPatch, lower: dict[str, int], default: int = 7_000) -> None:
    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {a: _rep(a, lower=lower.get(a, default)) for a in agent_ids}

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)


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


def _decompose() -> DecomposeResponse:
    return asyncio.run(orchestrator_svc.decompose(INTENT))


def _listed(system: str) -> set[str]:
    return set(re.findall(r"^- id=(\S+) ", system, re.MULTILINE))


def _told(resp: DecomposeResponse, code: str) -> set[str]:
    return {n.agent_id for n in resp.notices if n.reason_code == code}


def test_the_planner_is_offered_exactly_the_role_shortlists(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reps(monkeypatch, {})
    _answers(fake_claude, fake_jev, ModelPlan(steps=[planned(COPY_OP, "write it", role="copy")]))

    resp = _decompose()

    (call,) = fake_claude.calls_for("planner")
    # Every built-in in its role, the outside copywriter under copy, and
    # nobody in no role.
    assert _listed(call.system) == {*BUILT_IN_ROLE, COPY_OP}
    assert MISC_OP not in call.system
    assert "ROLE general" not in call.system
    assert [s.agent_id for s in resp.steps] == [COPY_OP]


def test_an_agent_in_no_role_is_counted_in_the_log_and_never_offered(
    claude_on: None,
    fake_claude: FakeClaude,
    fake_jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _reps(monkeypatch, {})
    _answers(fake_claude, fake_jev, ModelPlan(steps=[planned(MISC_OP, "write it", role="copy")]))

    with caplog.at_level(logging.INFO, logger="app.services.orchestrator_svc"):
        resp = _decompose()

    assert MISC_OP not in [s.agent_id for s in resp.steps]
    assert "1 outside agent(s) declare no role and were not offered" in caplog.text


def test_a_starved_plan_is_topped_up_with_built_ins_and_told_so(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every agent below the floor: selection shortlists nobody, so the backstop
    # lists the best three built-ins — never the outside agents, however well
    # their own reputation reads — and each one it adds is a `floor_relaxed`.
    lower = {a: 100 + i for i, a in enumerate(sorted(BUILT_IN_ROLE))}
    lower |= {COPY_OP: 5_400, MISC_OP: 5_400}
    _reps(monkeypatch, lower)
    _answers(fake_claude, fake_jev, ModelPlan(steps=[planned("agt_11c0", "build it")]))

    resp = _decompose()

    (call,) = fake_claude.calls_for("planner")
    offered = _listed(call.system)
    assert offered == {"agt_10b6", "agt_11c0", "agt_12r0"}
    assert _told(resp, "floor_relaxed") == offered
    assert not _told(resp, "below_floor") & offered
    assert COPY_OP in _told(resp, "below_floor")
    # The block lists each added built-in under its own role, with its real score.
    assert "ROLE translate:\n- id=agt_10b6 " in call.system


def test_no_offered_agent_carries_a_below_floor_notice(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A mix of cleared and sub-floor agents; the planner names every one of them.
    _reps(monkeypatch, {"agt_01h8": 100, "agt_09l5": 200, COPY_OP: 6_500})
    everyone = [*BUILT_IN_ROLE, COPY_OP]
    plan = ModelPlan(steps=[planned(a, f"part {a}", role="copy" if a == COPY_OP else None) for a in everyone])
    _answers(fake_claude, fake_jev, plan)

    resp = _decompose()

    excluded = _told(resp, "below_floor")
    assert excluded == {"agt_01h8", "agt_09l5"}
    assert not excluded & {s.agent_id for s in resp.steps}
    (call,) = fake_claude.calls_for("planner")
    assert not excluded & _listed(call.system)


def test_the_prompt_cap_holds_on_the_union_a_rank_at_a_time(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Three places under a cap of three: one each for the first three roles in
    # role order, each role's best, and no role past them.
    monkeypatch.setattr(settings, "decompose_prompt_max_agents", 3)
    _reps(monkeypatch, {})
    _answers(fake_claude, fake_jev, ModelPlan(steps=[planned("agt_09l5", "research it")]))

    _decompose()

    (call,) = fake_claude.calls_for("planner")
    block = call.system[call.system.index("AVAILABLE_AGENTS:\n") :]
    assert re.findall(r"^ROLE (\w+):", block, re.MULTILINE) == ["research", "brand_brief", "copy"]
    assert len(_listed(block)) == 3
