"""Selection changes routing only: the agent listing is never touched (S2-13).

The registered agents are the marketplace's public record. Selection reads
them to rank and shortlist, and nothing it does — scoring, excluding a
below-floor or routing-off agent, shortlisting, caching a verdict, a
decompose that runs it all — may delete, delist, reset or rewrite one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.schemas import Agent, Plan, PlanStep
from app.seed import seed_registry
from app.services import orchestrator_svc, selection
from app.services.reputation_svc import RepInfo
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")


def _info(agent_id: str, lower: int) -> RepInfo:
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=7000,
        lower_bound_bps=lower,
        avg_bps=7000,
        count=3,
        weight=5 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


@pytest.fixture
def registry() -> Iterator[None]:
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(
        Agent(
            id="ext_listed1",
            name="listed.ext",
            skills=["seo"],
            price=0.001,
            rep=4.9,
            status="online",
            runs=7,
            owner="G" + "D" * 55,
            source="onchain",
        )
    )
    yield
    state.agents.clear()
    state.agents.update(saved)


def _listing(client: Any) -> list[dict[str, Any]]:
    r = client.get("/api/agents")
    assert r.status_code == 200
    return list(r.json())


def test_selection_never_changes_the_agent_listing(
    registry: None, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _listing(client)
    agents_before = [a.model_dump() for a in state.list_agents()]
    # Half the registry below the floor, so selection excludes as well as ranks.
    reps = {a.id: _info(a.id, 5000 if i % 2 else 6500) for i, a in enumerate(state.list_agents())}

    selection.shortlists(state.list_agents(), reps)
    selection.score_all(state.list_agents(), reps, selection.SelectionInputs(admission=None))

    async def fetch(_ids: object, *_a: object, **_k: object) -> dict[str, RepInfo]:
        return reps

    async def arun(_prompt: str) -> object:
        step = PlanStep(agent_id="agt_11c0", rationale="step", est_price_usdc=0.05, est_eta_seconds=1.0)
        return SimpleNamespace(content=Plan(steps=[step]))

    monkeypatch.setattr(orchestrator_svc.reputation_svc, "fetch_reps", fetch)
    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)
    asyncio.run(orchestrator_svc.decompose("write a haiku about databases"))

    assert [a.model_dump() for a in state.list_agents()] == agents_before
    assert _listing(client) == before
    assert len(before) == 13
