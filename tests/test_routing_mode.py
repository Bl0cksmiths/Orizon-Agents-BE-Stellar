"""ROUTING_MODE: which outside agents a plan may route to (S2-24, CANON §5).

`off` plans with the platform's built-in agents only. `admitted` lets a bound
outside agent in while its admission state is canary or admitted, read from
the admission mirror in memory; registered, bound, probing and demoted agents
stay out, and the plan card names each one under `not_admitted`. The mode
changes routing only: the public agent listing never reads it, and nothing
here writes the registry, a binding or an admission row.

The boot validator (`admitted` needs ADMISSION_ENABLED) is pinned in
tests/test_config_routing_mode.py; the switch's planning behaviour on the
seeded catalog in tests/test_routing_policy.py.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import RETIRED_ROUTING_KEY, _warn_on_retired_routing_key, app
from app.schemas import Agent, Plan, PlanFloorNotice, PlanStep
from app.seed import seed_registry
from app.services import admission, binding_registry, orchestrator_svc, plan_notices, reputation_svc
from app.services.reputation_svc import RepInfo
from app.state import state


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == "app.main"]


# ── the retired switch ─────────────────────────────────────────


def test_the_retired_key_is_ignored_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(RETIRED_ROUTING_KEY, "true")

    with caplog.at_level(logging.WARNING, logger="app.main"):
        _warn_on_retired_routing_key()

    (warning,) = _warnings(caplog)
    assert RETIRED_ROUTING_KEY in warning
    assert "ROUTING_MODE=off" in warning
    # The leftover value changes nothing, and is never echoed.
    assert settings.routing_mode == "off"
    assert "true" not in warning


def test_no_warning_without_the_retired_key(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv(RETIRED_ROUTING_KEY, raising=False)

    with caplog.at_level(logging.WARNING, logger="app.main"):
        _warn_on_retired_routing_key()

    assert _warnings(caplog) == []


def test_the_retired_key_warns_once_per_boot(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv(RETIRED_ROUTING_KEY, "false")

    with caplog.at_level(logging.WARNING, logger="app.main"), TestClient(app):
        pass

    assert len([w for w in _warnings(caplog) if RETIRED_ROUTING_KEY in w]) == 1


# ── admission decides, under `admitted` ────────────────────────


class _Bindings:
    def __init__(self, *agent_ids: str) -> None:
        self._ids = frozenset(agent_ids)

    async def list_agent_ids(self) -> frozenset[str]:
        return self._ids


def _bind(monkeypatch: pytest.MonkeyPatch, *agent_ids: str) -> None:
    monkeypatch.setattr(binding_registry, "get_binding_store", lambda: _Bindings(*agent_ids))
    asyncio.run(binding_registry.refresh_bound_ids())


def _outside(agent_id: str) -> Agent:
    return Agent(
        id=agent_id,
        name=f"operator.{agent_id}",
        skills=["code", "html"],
        price=0.01,
        rep=4.9,
        status="online",
        runs=0,
        source="onchain",
        owner="G" + "B" * 55,
    )


# Ten bound outside agents, more than one plan names, in a scrambled order;
# the first is admitted and the rest are in every other state.
STATES = {
    "ext_rm09": "admitted",
    "ext_rm03": "bound",
    "ext_rm07": "probing",
    "ext_rm01": "demoted",
    "ext_rm05": "registered",
    "ext_rm08": "bound",
    "ext_rm02": "bound",
    "ext_rm06": "demoted",
    "ext_rm04": "bound",
    "ext_rm10": "bound",
}
UNBOUND = "ext_rm00"


@pytest.fixture
def outside(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The seeded catalog plus STATES's agents, all bound, and one unbound; admission on, mirror loaded."""
    monkeypatch.setattr(settings, "admission_enabled", True)
    monkeypatch.setattr(settings, "routing_mode", "admitted")
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    for agent_id in (*STATES, UNBOUND):
        state.add_agent(_outside(agent_id))
    _bind(monkeypatch, *STATES)
    monkeypatch.setattr(admission, "_mirror_loaded", True)
    for agent_id, admission_state in STATES.items():
        if admission_state != "bound":
            admission._set_mirror(agent_id, admission_state, time.time(), None)  # type: ignore[arg-type]
    yield
    for agent_id in STATES:
        admission._mirror.pop(agent_id, None)
    _bind(monkeypatch)
    state.agents.clear()
    state.agents.update(saved)


def _notices() -> list[PlanFloorNotice]:
    return orchestrator_svc._registry_notices(orchestrator_svc._snapshot_registry())


def test_only_a_routable_admission_state_is_planned(outside: None) -> None:
    registry = orchestrator_svc._snapshot_registry()

    planned_outside = {a.id for a in registry.routable if a.id in STATES}

    assert planned_outside == {"ext_rm09"}


def test_each_held_out_agent_is_named_not_admitted_by_id_and_capped(outside: None) -> None:
    named = [n for n in _notices() if n.reason_code == "not_admitted"]

    held = sorted(a for a, s in STATES.items() if s != "admitted")
    assert [n.agent_id for n in named] == held[: plan_notices.UNBOUND_REPORT_CAP]
    assert {(n.kind, n.lower_bound_bps, n.count, n.dispute_rate_bps) for n in named} == {("excluded", None, None, None)}
    by_id = {n.agent_id: n.reason for n in named}
    assert "its admission state is demoted" in by_id["ext_rm01"]
    assert "its admission state is probing" in by_id["ext_rm07"]


def test_a_held_out_agent_is_never_called_unbound(outside: None) -> None:
    unbound = [n.agent_id for n in _notices() if n.reason_code == "unbound_endpoint"]

    assert unbound == [UNBOUND]


def test_nothing_is_named_not_admitted_before_the_mirror_loads(outside: None, monkeypatch: pytest.MonkeyPatch) -> None:
    for agent_id in STATES:
        admission._mirror.pop(agent_id, None)
    monkeypatch.setattr(admission, "_mirror_loaded", False)
    monkeypatch.setattr(admission, "ensure_mirror_loaded", lambda: None)

    notices = _notices()
    registry = orchestrator_svc._snapshot_registry()

    assert [n for n in notices if n.reason_code == "not_admitted"] == []
    # Still held out (fail closed), and still not called unbound.
    assert not {a.id for a in registry.routable} & set(STATES)
    assert [n.agent_id for n in notices if n.reason_code == "unbound_endpoint"] == [UNBOUND]


def test_with_routing_off_no_agent_is_named_not_admitted(outside: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "routing_mode", "off")

    codes = [n.reason_code for n in _notices()]

    assert "not_admitted" not in codes
    assert codes.count("external_not_routed") == 1


def test_the_routing_mode_never_changes_the_agent_listing(outside: None, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)
    monkeypatch.setattr(settings, "routing_mode", "off")
    before = client.get("/api/agents")
    monkeypatch.setattr(settings, "routing_mode", "admitted")
    after = client.get("/api/agents")

    assert before.status_code == after.status_code == 200
    assert after.content == before.content
    assert after.headers["X-Registry-Count"] == before.headers["X-Registry-Count"]
    assert {a["id"] for a in after.json()} >= {*STATES, UNBOUND}


def test_readiness_names_the_mode_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)
    off = client.get("/readiness").json()["selection"]["routing_mode"]
    monkeypatch.setattr(settings, "routing_mode", "admitted")
    admitted = client.get("/readiness").json()["selection"]["routing_mode"]

    assert (off, admitted) == ("off", "admitted")


def test_a_demotion_mid_plan_drops_the_step_at_the_clamp(outside: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "database_url", "")
    # The read's lazy re-probe is tests/test_reprobe.py's subject.
    monkeypatch.setattr(admission, "refresh_due", lambda rows, now=None: [])
    asyncio.run(admission.get_admission_store().ensure("ext_rm09", "admitted", 1.0))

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
    offered: list[bool] = []

    async def arun(prompt: str) -> Any:
        offered.append("ext_rm09" in prompt)
        # Demoted by another request while the planner runs.
        admission._set_mirror("ext_rm09", "demoted", time.time(), None)
        steps = [
            PlanStep(agent_id=a, rationale=f"part {i}", est_price_usdc=0.05, est_eta_seconds=1.0)
            for i, a in enumerate(("ext_rm09", "agt_11c0"))
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)

    resp = asyncio.run(orchestrator_svc.decompose("build a landing page for my bakery"))

    assert offered == [True]
    assert [s.agent_id for s in resp.steps] == ["agt_11c0"]
