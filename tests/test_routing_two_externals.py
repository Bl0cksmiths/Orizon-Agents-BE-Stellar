"""Two outside agents, routed on merit end to end under ROUTING_MODE=admitted (S2-25, SOW §5.1 W2).

The suites beside this one each pin one rule: the canary clamp and the
execute gate (S2-11), the role shortlists and operator cards (S2-23), the
routing mode, the selection record and its routes (S2-24). This one drives
the whole path the two-operator E2E takes on testnet, with nothing patched
between the rules: real admission (on, the mirror loaded, both agents
admitted), the Claude pipeline planning from the role shortlists, the
served plan's selection record, its stored rows and its public read, and
the execute loop dispatching both outside agents through the gate.

Kept to what no other suite covers (S2-25 review D-4): both agents planned,
recorded and dispatched in one plan; routing off never offering them; and a
demotion between two decomposes taking the agent off the next plan.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from planned import planned

from app.agents.orchestrator import ModelPlan
from app.agents.workers import external_http as eh
from app.agents.workers.mock import MockWorker
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.main import app
from app.schemas import Agent, DecomposeResponse, StoredPlan, Task
from app.seed import seed_registry
from app.services import (
    admission,
    agent_metrics,
    binding_registry,
    execution_svc,
    orchestrator_svc,
    reputation_svc,
    selection_store,
)
from app.services.agent_metrics import InMemoryMetricsStore
from app.services.prompt_improver import SpecDraft
from app.services.reputation_svc import RepInfo
from app.state import state

OP_COPY, OP_ADS = "ext_e2e_copy", "ext_e2e_ads"
OWNERS = {OP_COPY: "G" + "D" * 55, OP_ADS: "G" + "E" * 55}
BRIEF = "agt_05x7"  # the built-in brand_brief agent the plan opens with
INTENT = "write the brand brief, the homepage copy and the launch ads for my bakery"
DELIVERABLE = {"summary": "done", "artifact": {"title": "text", "files": [{"path": "a.md", "content": "words"}]}}


class _Bindings:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _bind(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> None:
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Bindings(*agent_ids))
    asyncio.run(binding_registry.refresh_bound_ids())


def _operator(agent_id: str, skill: str) -> Agent:
    return Agent(
        id=agent_id,
        name=f"operator {skill}",
        skills=[skill],
        price=0.01,
        rep=4.9,
        status="online",
        runs=0,
        source="onchain",
        owner=OWNERS[agent_id],
    )


def _admit(agent_id: str, admission_state: str) -> None:
    asyncio.run(admission.get_admission_store().ensure(agent_id, admission_state, 1.0))  # type: ignore[arg-type]
    admission._set_mirror(agent_id, admission_state, time.time(), None)  # type: ignore[arg-type]


@pytest.fixture
def two_operators(fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The seeded catalog plus two bound outside agents, both admitted, under the deployed W2 flags."""
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")
    monkeypatch.setattr(settings, "admission_enabled", True)
    monkeypatch.setattr(settings, "routing_mode", "admitted")
    monkeypatch.setattr(settings, "database_url", "")
    # The read's lazy re-probe is tests/test_reprobe.py's subject.
    monkeypatch.setattr(admission, "refresh_due", lambda rows, now=None: [])
    # The seeded catalog's simulated workers count as real, as on the deploy.
    monkeypatch.setattr(MockWorker, "real", True)
    monkeypatch.setattr(orchestrator_svc, "claude_workers", lambda: True)

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {
            a: RepInfo(
                agent_id=a,
                smoothed_bps=7_500,
                lower_bound_bps=7_000,
                avg_bps=7_500,
                count=40,
                weight=40 * 10_000_000,
                disputed=0,
                dispute_rate_bps=0,
                source="onchain",
            )
            for a in agent_ids
        }

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(_operator(OP_COPY, "copy"))
    state.add_agent(_operator(OP_ADS, "ads"))
    _bind(monkeypatch, OP_COPY, OP_ADS)
    monkeypatch.setattr(admission, "_mirror_loaded", True)
    for agent_id in OWNERS:
        _admit(agent_id, "admitted")
    yield
    for agent_id in OWNERS:
        admission._mirror.pop(agent_id, None)
    _bind(monkeypatch)
    state.agents.clear()
    state.agents.update(saved)


def _decompose(fake_claude: FakeClaude, fake_jev: FakeJev) -> DecomposeResponse:
    """One Claude-pipeline decompose whose planner picks the brief, then both outside agents in their roles."""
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
            goal="A brand brief, homepage copy and launch ads for a bakery",
            deliverable="a brief, page copy and ads",
            constraints=[],
            done_criteria=["all three are delivered"],
            summary="You want a brand brief, homepage copy and launch ads for your bakery.",
        ),
        purpose="improve.spec",
    )
    fake_jev.answer({"injection": 0.02, "harmful": 0.01, "severity": score(0)}, purpose="guard.spec")
    fake_jev.answer({"same_request": 0.92}, purpose="guard.spec.same")
    plan = ModelPlan(
        steps=[
            planned(BRIEF, "write the brand brief"),
            planned(OP_COPY, "write the homepage copy", role="copy"),
            planned(OP_ADS, "write the launch ads", role="ads"),
        ]
    )
    fake_claude.reply(plan, purpose="planner")
    return asyncio.run(orchestrator_svc.decompose(INTENT))


def _planner_system(fake_claude: FakeClaude) -> str:
    return fake_claude.calls_for("planner")[-1].system


def _stored_rows(plan_id: str) -> list[selection_store.SelectionRow]:
    async def go() -> list[selection_store.SelectionRow]:
        await selection_store.flush()
        return await selection_store.get_selection_store().plan_rows(plan_id)

    return asyncio.run(go())


def _chosen(row: selection_store.SelectionRow) -> dict[str, Any]:
    (chosen,) = [c for c in row.candidates if c["chosen"]]
    return chosen


class _Local:
    """The built-in step's worker: delivers without a model."""

    name = "w.brief"
    real = True

    async def run(self, intent: str, rationale: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"summary": "the brief", "artifact": {"title": "brief", "preview_html": "<p>brief</p>"}}


def _external(agent_id: str, calls: list[str]) -> eh.ExternalHttpWorker:
    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(agent_id)
        return httpx.Response(200, json=DELIVERABLE)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return eh.ExternalHttpWorker(agent_id, f"external.{agent_id}", f"https://{agent_id}.example/run", client=client)


def _execute(monkeypatch: pytest.MonkeyPatch, plan: StoredPlan, calls: list[str]) -> Task:
    """The served plan through the run loop, both outside agents answering over HTTP."""
    workers: dict[str, Any] = {BRIEF: _Local(), OP_COPY: _external(OP_COPY, calls), OP_ADS: _external(OP_ADS, calls)}

    async def resolve(agent_id: str) -> Any:
        return workers.get(agent_id)

    monkeypatch.setattr(execution_svc, "resolve_worker", resolve)
    monkeypatch.setattr(execution_svc, "get_worker", lambda a: workers[a] if a == BRIEF else None)
    task_id = "tsk_two_externals"
    state.add_task(Task(id=task_id, intent=INTENT, agents=len(workers), spent=0.0, status="running"))

    async def body() -> None:
        await execution_svc._run(plan, task_id)
        await agent_metrics.drain_outcomes()

    try:
        asyncio.run(body())
        return state.tasks[task_id]
    finally:
        state.tasks.pop(task_id, None)
        state.traces.pop(task_id, None)


# ── both planned, recorded and dispatched ──────────────────────────────────


def test_two_admitted_outside_agents_are_planned_recorded_and_dispatched(
    two_operators, fake_claude, fake_jev, monkeypatch
):
    resp = _decompose(fake_claude, fake_jev)

    # Planned: both outside agents, each in the role the planner named, beside the built-in.
    by_id = {s.agent_id: s for s in resp.steps}
    assert set(by_id) == {BRIEF, OP_COPY, OP_ADS}
    assert (by_id[OP_COPY].role, by_id[OP_ADS].role) == ("copy", "ads")
    for agent_id in OWNERS:
        record = by_id[agent_id].selection
        assert record is not None and record.path == "planner" and not record.exploration
        (chosen,) = [c for c in record.candidates if c.chosen]
        assert (chosen.agent_id, chosen.executor, chosen.admission) == (agent_id, "external", "admitted")

    # Recorded: one row per served step, each knowing the plan's size, and the
    # stored candidates keep the owner and the executor but not the name.
    rows = _stored_rows(resp.plan_id)
    assert [r.step_index for r in rows] == list(range(len(resp.steps)))
    assert {r.plan_steps for r in rows} == {len(resp.steps)}
    external = {r.chosen: _chosen(r) for r in rows if _chosen(r)["executor"] == "external"}
    assert set(external) == set(OWNERS)
    assert {a: (c["owner"], "agent_name" in c) for a, c in external.items()} == {
        a: (o, False) for a, o in OWNERS.items()
    }

    # Read back in public: every step, each candidate named, no owner anywhere.
    answer = TestClient(app).get(f"/api/plans/{resp.plan_id}/selection")
    assert answer.status_code == 200
    body = answer.json()
    assert [s["agent_id"] for s in body["steps"]] == [s.agent_id for s in resp.steps]
    assert all(c["agent_name"] for s in body["steps"] for c in s["selection"]["candidates"])
    assert not any(owner in json.dumps(body) for owner in OWNERS.values())
    assert "owner" not in json.dumps(body)

    # Dispatched: the execute gate lets both admitted agents through, and each delivers.
    calls: list[str] = []
    task = _execute(monkeypatch, state.plans[resp.plan_id], calls)
    assert sorted(calls) == sorted(OWNERS)
    store = agent_metrics.get_metrics_store()
    assert isinstance(store, InMemoryMetricsStore)
    assert {(o.agent_id, o.outcome) for o in store.outcomes if o.agent_id in OWNERS} == {
        (OP_COPY, "delivered"),
        (OP_ADS, "delivered"),
    }
    assert task.status != "failed"


# ── routing off ──────────────────────────────────────────────────────────────


def test_with_routing_off_neither_outside_agent_is_offered_planned_or_recorded(
    two_operators, fake_claude, fake_jev, monkeypatch
):
    monkeypatch.setattr(settings, "routing_mode", "off")

    resp = _decompose(fake_claude, fake_jev)

    system = _planner_system(fake_claude)
    assert not any(f"- id={a} " in system for a in OWNERS)
    assert not {s.agent_id for s in resp.steps} & set(OWNERS)
    rows = _stored_rows(resp.plan_id)
    assert rows and {_chosen(r)["executor"] for r in rows} == {"built_in"}


# ── a demotion between two plans ─────────────────────────────────────────────


def test_an_agent_demoted_after_one_plan_is_not_offered_on_the_next(two_operators, fake_claude, fake_jev):
    first = _decompose(fake_claude, fake_jev)
    assert OP_ADS in {s.agent_id for s in first.steps}
    assert f"- id={OP_ADS} " in _planner_system(fake_claude)

    _admit(OP_ADS, "demoted")
    second = _decompose(fake_claude, fake_jev)

    assert f"- id={OP_ADS} " not in _planner_system(fake_claude)
    assert f"- id={OP_COPY} " in _planner_system(fake_claude)
    assert OP_ADS not in {s.agent_id for s in second.steps}
    assert OP_COPY in {s.agent_id for s in second.steps}
    assert [n.agent_id for n in second.notices if n.reason_code == "not_admitted"] == [OP_ADS]
