"""Outside agents follow the selection score on every plan path (W2-D1, OD-1).

Selection decides which outside agents a plan may use; the old floor keeps
deciding for built-ins. Each site that draws from the routable set rather
than from a role shortlist — the legacy planner's offered list and its
starvation backstop, the kit floor substitute, the fallback — may add a
built-in, never an outside agent selection did not shortlist.

The case this exists for: an outside agent whose reputation read failed is
scored by the floor on the prior, which clears it, while selection judges it
on its last real reading (OD-B5). Below the floor on that reading, selection
holds it out — and so must every other site. The plan card says why, with no
reputation number (`reputation_unavailable`), since the only numbers on hand
are the prior's. Built-ins on the same failed read keep the prior and stay.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from planned import planned

from app.agents.orchestrator import ModelPlan
from app.agents.roles import roles_for
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, DecomposeResponse, Plan, PlanStep
from app.seed import seed_registry
from app.services import binding_registry, orchestrator_svc, reputation_svc, selection
from app.services.prompt_improver import SpecDraft
from app.services.reputation_svc import RepInfo
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")

HELD = "ext_held"  # its last real reading was below the floor; the read now fails
FRESH = "ext_fresh"  # read fine, well above the floor
NEVER_READ = "ext_unread"  # the read fails and there is no reading on hand
BUILT_IN = "agt_11c0"  # code.gen, on the same failed read as HELD

INTENT = "build a landing page for my bakery with opening hours"
KIT_INTENT = "make me a tetris game"


class _Store:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _bind(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> None:
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Store(*agent_ids))
    asyncio.run(binding_registry.refresh_bound_ids())


def _onchain(agent_id: str) -> Agent:
    return Agent(
        id=agent_id,
        name=f"operator.{agent_id}",
        skills=["code", "html", "ui", "tokens"],
        price=0.001,
        rep=5.0,
        status="online",
        runs=900,
        source="onchain",
    )


def _read(agent_id: str, bps: int) -> RepInfo:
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


def _failed(agent_id: str) -> RepInfo:
    margin = reputation_svc.cold_start_margin()
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=settings.reputation_prior_bps,
        lower_bound_bps=margin.lower_bound_bps,
        avg_bps=0,
        count=0,
        weight=0,
        disputed=0,
        dispute_rate_bps=0,
        source="prior",
        degraded=True,
    )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Seeded catalog plus three bound outside agents; HELD's last real reading was below the floor."""
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    for agent_id in (HELD, FRESH, NEVER_READ):
        state.add_agent(_onchain(agent_id))
    _bind(monkeypatch, HELD, FRESH, NEVER_READ)

    # The reading a real read gave HELD an hour ago: below the floor.
    selection.score_all(
        [state.agents[HELD]],
        {HELD: _read(HELD, settings.reputation_floor_bps - 600)},
        now=time.time() - 3_600,
    )
    assert reputation_svc.passes_floor(_failed(HELD)), "the prior must clear the floor for this case to mean anything"

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {
            a: _failed(a) if a in (HELD, NEVER_READ, BUILT_IN) else _read(a, 9_000 if a == FRESH else 8_000)
            for a in agent_ids
        }

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)

    async def _no_pause() -> None:
        return None

    monkeypatch.setattr(orchestrator_svc, "_kit_thinking", _no_pause)
    yield
    _bind(monkeypatch)
    state.agents.clear()
    state.agents.update(saved)


def _legacy(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> tuple[DecomposeResponse, list[str]]:
    """Run the legacy planner; it proposes `agent_ids`. Returns the plan and the prompt it was given."""
    prompts: list[str] = []

    async def arun(prompt: str) -> Any:
        prompts.append(prompt)
        steps = [
            PlanStep(agent_id=a, rationale=f"part {i}", est_price_usdc=0.05, est_eta_seconds=1.0)
            for i, a in enumerate(agent_ids)
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)
    return asyncio.run(orchestrator_svc.decompose(INTENT)), prompts


def _held_notices(resp: DecomposeResponse) -> list[tuple[str | None, str, str, int | None]]:
    return [
        (n.agent_id, n.kind, n.reason_code, n.lower_bound_bps) for n in resp.notices if n.agent_id in (HELD, NEVER_READ)
    ]


def test_the_legacy_planner_is_never_offered_an_agent_selection_held_out(registry, monkeypatch):
    resp, (prompt,) = _legacy(monkeypatch, FRESH)

    assert FRESH in prompt
    assert HELD not in prompt
    assert NEVER_READ not in prompt
    assert BUILT_IN in prompt  # the same failed read, judged on the prior: built-ins keep the floor
    assert [s.agent_id for s in resp.steps] == [FRESH]


def test_a_proposed_held_agent_is_dropped_at_the_clamp(registry, monkeypatch):
    resp, _ = _legacy(monkeypatch, HELD, FRESH)

    assert [s.agent_id for s in resp.steps] == [FRESH]


def test_each_held_agent_is_named_once_with_no_reputation_number(registry, monkeypatch):
    resp, _ = _legacy(monkeypatch, FRESH)

    assert _held_notices(resp) == [
        (HELD, "excluded", "reputation_unavailable", None),
        (NEVER_READ, "excluded", "reputation_unavailable", None),
    ]
    by_id = {n.agent_id: n for n in resp.notices}
    assert "last reading" in by_id[HELD].reason
    assert "no recent reading" in by_id[NEVER_READ].reason
    assert all(n.count is None and n.dispute_rate_bps is None for n in resp.notices if n.agent_id == HELD)


def test_a_held_agent_is_never_called_unbound(registry, monkeypatch):
    resp, _ = _legacy(monkeypatch, FRESH)

    assert not [n for n in resp.notices if n.reason_code == "unbound_endpoint" and n.agent_id in (HELD, NEVER_READ)]


def test_the_fallback_never_lands_on_a_held_agent(registry, monkeypatch):
    # The planner proposes nothing usable: the fallback picks from the offered set.
    resp, _ = _legacy(monkeypatch, "agt_nope")

    assert [s.agent_id for s in resp.steps] != []
    assert not {s.agent_id for s in resp.steps} & {HELD, NEVER_READ}


def test_a_sub_floor_kit_agent_is_never_stood_in_for_by_a_held_agent(registry, monkeypatch):
    # Every kit agent below the floor: the substitute pool is the bound
    # outside agents, and only FRESH passed selection.
    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {
            a: _failed(a)
            if a in (HELD, NEVER_READ)
            else _read(a, 9_000 if a == FRESH else settings.reputation_floor_bps - 900)
            for a in agent_ids
        }

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)

    resp = asyncio.run(orchestrator_svc.decompose(KIT_INTENT))

    used = {s.agent_id for s in resp.steps}
    assert not used & {HELD, NEVER_READ}
    assert [n.reason_code for n in resp.notices if n.agent_id in (HELD, NEVER_READ)] == [
        "reputation_unavailable",
        "reputation_unavailable",
    ]


def test_with_routing_off_nothing_is_held_and_one_policy_notice_stands(registry, monkeypatch):
    monkeypatch.setattr(settings, "routing_mode", "off")

    resp, (prompt,) = _legacy(monkeypatch, FRESH)

    assert FRESH not in prompt
    assert _held_notices(resp) == []
    assert [n.reason_code for n in resp.notices].count("external_not_routed") == 1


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
            goal="A landing page for a bakery",
            deliverable="a page",
            constraints=[],
            done_criteria=["it is delivered"],
            summary="You want a landing page for your bakery.",
        ),
        purpose="improve.spec",
    )
    fake_jev.answer({"injection": 0.02, "harmful": 0.01, "severity": score(0)}, purpose="guard.spec")
    fake_jev.answer({"same_request": 0.92}, purpose="guard.spec.same")
    fake_claude.reply(plan, purpose="planner")


def test_the_claude_planner_names_each_held_agent_once_and_never_offers_it(registry, claude_on, fake_claude, fake_jev):
    role = roles_for(state.agents[FRESH])[0]
    _answers(fake_claude, fake_jev, ModelPlan(steps=[planned(FRESH, "build the page", role=role)]))

    resp = asyncio.run(orchestrator_svc.decompose(INTENT))

    (call,) = fake_claude.calls_for("planner")
    offered = set(re.findall(r"^- id=(\S+) ", call.system, re.MULTILINE))
    assert FRESH in offered
    assert not offered & {HELD, NEVER_READ}
    assert [s.agent_id for s in resp.steps] == [FRESH]
    assert _held_notices(resp) == [
        (HELD, "excluded", "reputation_unavailable", None),
        (NEVER_READ, "excluded", "reputation_unavailable", None),
    ]
