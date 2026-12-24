"""The two selection reads (S2-24): a plan's record, and an agent's counts for its operator.

Public GETs, so what they never say matters as much as what they do: no
owner wallet on either, and no plan id or reason text in an agent's counts.
Both are cached for 60 s in process and rate limited, and an agent id the
registry does not list is refused before any database read, so neither can
be used to keep Neon awake.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import Agent, DecomposeResponse, Plan, PlanStep
from app.seed import seed_registry
from app.services import binding_registry, orchestrator_svc, reputation_svc, selection_store
from app.services.reputation_svc import RepInfo
from app.services.selection_store import Appearance, InMemorySelectionStore, SelectionRow
from app.services.store_errors import StoreUnavailable
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")

OUTSIDE = "ext_copy2"
OWNER = "G" + "E" * 55
INTENT = "write a tagline and a landing page for my bakery"
SUMMARY_KEYS = {
    "agent_id",
    "window_days",
    "shortlisted",
    "chosen",
    "not_chosen",
    "excluded",
    "not_chosen_reasons",
    "exclusion_reasons",
}


class _Bindings:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _rep(agent_id: str) -> RepInfo:
    return RepInfo(
        agent_id=agent_id,
        smoothed_bps=7_500,
        lower_bound_bps=7_000,
        avg_bps=7_500,
        count=40,
        weight=40 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    state.add_agent(
        Agent(
            id=OUTSIDE,
            name="operator copy two",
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

    async def fetch_reps(agent_ids: list[str], timeout_seconds: float | None = None) -> dict[str, RepInfo]:
        return {a: _rep(a) for a in agent_ids}

    monkeypatch.setattr(reputation_svc, "fetch_reps", fetch_reps)
    yield
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Bindings())
    asyncio.run(binding_registry.refresh_bound_ids())
    state.agents.clear()
    state.agents.update(saved)


@pytest.fixture
def client(registry: None) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _plan(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> DecomposeResponse:
    async def arun(prompt: str) -> Any:
        steps = [
            PlanStep(agent_id=a, rationale=f"part {i}", est_price_usdc=0.05, est_eta_seconds=1.0)
            for i, a in enumerate(agent_ids)
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)

    async def go() -> DecomposeResponse:
        resp = await orchestrator_svc.decompose(INTENT)
        await selection_store.flush()
        return resp

    return asyncio.run(go())


def _code(r: Any) -> str:
    return r.json()["error"]["code"]


class _Counting(InMemorySelectionStore):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0
        self.down = False

    def _read(self) -> None:
        self.reads += 1
        if self.down:
            raise StoreUnavailable(selection_store.STORE_NAME, OSError("connection refused"))

    async def plan_rows(self, plan_id: str) -> list[SelectionRow]:
        self._read()
        return await super().plan_rows(plan_id)

    async def appearances(self, agent_id: str, *, since: float) -> list[Appearance]:
        self._read()
        return await super().appearances(agent_id, since=since)

    async def record(self, rows: Sequence[SelectionRow]) -> None:
        await super().record(rows)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Counting:
    counting = _Counting()
    monkeypatch.setattr(selection_store, "_store", counting)
    return counting


# ── a plan's record ────────────────────────────────────────────


def test_a_served_plan_reads_back_its_steps_records(client, store, monkeypatch):
    resp = _plan(monkeypatch, OUTSIDE, "agt_11c0")

    r = client.get(f"/api/plans/{resp.plan_id}/selection")

    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "public, max-age=60"
    body = r.json()
    assert body["plan_id"] == resp.plan_id
    assert [(s["step_index"], s["agent_id"]) for s in body["steps"]] == [(0, OUTSIDE), (1, "agt_11c0")]
    assert [s["selection"] for s in body["steps"]] == [s.model_dump(mode="json")["selection"] for s in resp.steps]
    assert store.reads == 0  # answered from the plan in memory


def test_once_the_plan_is_gone_the_table_answers_the_same(client, store, monkeypatch):
    resp = _plan(monkeypatch, OUTSIDE, "agt_11c0")
    state.plans.pop(resp.plan_id)

    r = client.get(f"/api/plans/{resp.plan_id}/selection")

    assert r.status_code == 200
    assert [s["selection"] for s in r.json()["steps"]] == [s.model_dump(mode="json")["selection"] for s in resp.steps]
    assert OWNER not in r.text
    assert '"owner"' not in r.text


def test_a_plan_read_is_cached(client, store, monkeypatch):
    resp = _plan(monkeypatch, OUTSIDE)
    state.plans.pop(resp.plan_id)

    for _ in range(3):
        assert client.get(f"/api/plans/{resp.plan_id}/selection").status_code == 200

    assert store.reads == 1


def test_an_unknown_plan_is_404(client, store):
    r = client.get("/api/plans/pln_00000000/selection")

    assert (r.status_code, _code(r)) == (404, "plan_selection_not_found")


def test_a_404_is_not_cached(client, store, monkeypatch):
    client.get("/api/plans/pln_00000000/selection")
    client.get("/api/plans/pln_00000000/selection")

    assert store.reads == 2


@pytest.mark.parametrize("plan_id", ["pln_0000000", "pln_0000000G", "task_00000000", "pln_000000000"])
def test_a_malformed_plan_id_is_refused(client, store, plan_id):
    r = client.get(f"/api/plans/{plan_id}/selection")

    assert r.status_code == 422
    assert store.reads == 0


def test_a_store_outage_with_no_plan_in_memory_is_503(client, store):
    store.down = True

    r = client.get("/api/plans/pln_00000000/selection")

    assert (r.status_code, _code(r)) == (503, "store_unavailable")


# ── an agent's counts ──────────────────────────────────────────


def test_an_unlisted_agent_is_404_with_no_database_read(client, store):
    r = client.get("/api/agents/ext_nobody/selection")

    assert (r.status_code, _code(r)) == (404, "agent_not_found")
    assert store.reads == 0


def test_a_listed_agent_never_weighed_reads_zeros(client, store):
    r = client.get(f"/api/agents/{OUTSIDE}/selection")

    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "public, max-age=60"
    assert r.json() == {
        "agent_id": OUTSIDE,
        "window_days": 30,
        "shortlisted": 0,
        "chosen": 0,
        "not_chosen": 0,
        "excluded": 0,
        "not_chosen_reasons": {},
        "exclusion_reasons": {},
    }


def test_the_counts_follow_the_plans(client, store, monkeypatch):
    _plan(monkeypatch, OUTSIDE)
    _plan(monkeypatch, "agt_01h8")

    outside = client.get(f"/api/agents/{OUTSIDE}/selection").json()
    builtin = client.get("/api/agents/agt_01h8/selection").json()

    assert set(outside) == SUMMARY_KEYS
    assert (outside["chosen"], outside["not_chosen"], outside["excluded"]) == (1, 1, 0)
    assert (builtin["chosen"], builtin["not_chosen"], builtin["excluded"]) == (1, 1, 0)
    assert outside["shortlisted"] == outside["chosen"] + outside["not_chosen"]
    assert sum(outside["not_chosen_reasons"].values()) == outside["not_chosen"]
    assert set(outside["not_chosen_reasons"]) <= {"outscored", "fit", "exploration"}


def test_an_agents_counts_name_no_plan_reason_or_owner(client, store, monkeypatch):
    resp = _plan(monkeypatch, OUTSIDE)

    r = client.get(f"/api/agents/{OUTSIDE}/selection")

    assert resp.plan_id not in r.text
    assert OWNER not in r.text
    assert "legacy planner" not in r.text


def test_an_agent_read_is_cached_per_window(client, store):
    for _ in range(3):
        client.get(f"/api/agents/{OUTSIDE}/selection")
    client.get(f"/api/agents/{OUTSIDE}/selection?window_days=7")

    assert store.reads == 2


@pytest.mark.parametrize("days", [0, 91, -1])
def test_the_window_is_one_to_ninety_days(client, store, days):
    r = client.get(f"/api/agents/{OUTSIDE}/selection?window_days={days}")

    assert r.status_code == 422
    assert store.reads == 0


@pytest.mark.parametrize("days", [1, 90])
def test_the_window_bounds_are_accepted(client, store, days):
    r = client.get(f"/api/agents/{OUTSIDE}/selection?window_days={days}")

    assert (r.status_code, r.json()["window_days"]) == (200, days)


def test_an_agent_read_during_an_outage_is_503(client, store):
    store.down = True

    r = client.get(f"/api/agents/{OUTSIDE}/selection")

    assert (r.status_code, _code(r)) == (503, "store_unavailable")


def test_both_reads_are_documented_with_their_errors(client):
    spec = client.get("/openapi.json").json()["paths"]

    plan = spec["/api/plans/{plan_id}/selection"]["get"]["responses"]
    agent = spec["/api/agents/{agent_id}/selection"]["get"]["responses"]
    assert "plan_selection_not_found" in plan["404"]["description"]
    assert "agent_not_found" in agent["404"]["description"]
    assert "store_unavailable" in plan["503"]["description"]
    assert "store_unavailable" in agent["503"]["description"]
