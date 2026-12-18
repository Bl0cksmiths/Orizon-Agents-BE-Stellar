"""Demotion affects routing only: the public listing is byte-identical before and after (S2-11).

The ~1.7k registered agents are the owner's traction. A demotion on the fail
rate, a promotion, a canary slot or a re-probe writes one `agent_admission`
row and the mirror; none of them may delete, delist, reset or reorder a
listed agent, or change one byte of `GET /api/agents`.
"""

from __future__ import annotations

import asyncio
import time

from stellar_sdk import Keypair

from app.services import admission, agent_metrics, registry_sync
from app.services.agent_metrics import DispatchOutcome
from app.state import state

IDS = ["agt_dlist1", "agt_dlist2"]


def _outcome(agent_id: str, at: float) -> DispatchOutcome:
    return DispatchOutcome(
        agent_id=agent_id,
        task_id="tsk_dl",
        plan_id="pln_dl",
        step_index=0,
        at=at,
        outcome="failed",
        failure_class="error_status",
        latency_ms=10,
        deadline_ms=100_000,
        executor="external",
    )


def test_demotion_never_changes_the_public_listing(client, hermetic_settings, monkeypatch):
    for n, agent_id in enumerate(IDS):
        record = {
            "id": agent_id,
            "name": f"Demotion listing {n}",
            "skills": ["research"],
            "price": 500_000,
            "active": True,
            "owner": Keypair.random().public_key,
        }
        state.add_agent(registry_sync._to_agent(record))
    try:
        before = client.get("/api/agents")
        monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
        now = time.time()

        async def demote() -> list[bool]:
            store = admission.get_admission_store()
            moved = []
            for agent_id in IDS:
                await store.ensure(agent_id, "canary", now - 60)
                admission._set_mirror(agent_id, "canary", now - 60, None)
                await agent_metrics.get_metrics_store().record_outcomes([_outcome(agent_id, now - i) for i in range(4)])
                moved.append(await admission.evaluate_demotion(agent_id, now=now))
            return moved

        assert asyncio.run(demote()) == [True, True]
        assert [admission.state_of(a) for a in IDS] == ["demoted", "demoted"]
        after = client.get("/api/agents")
    finally:
        for agent_id in IDS:
            state.agents.pop(agent_id, None)

    assert before.status_code == after.status_code == 200
    assert after.content == before.content
    assert after.headers["X-Registry-Count"] == before.headers["X-Registry-Count"]
    assert {a["id"] for a in after.json()} >= set(IDS)
