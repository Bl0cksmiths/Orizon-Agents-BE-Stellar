"""The execute gate (S2-11): a step an agent's admission does not allow is never dispatched.

With ADMISSION_ENABLED on, an external agent's step runs only if the agent is
`admitted`, or `canary` with a slot left today. Anything else is refused the
way `_execute_refusal` refuses a step (ADR 0005 D5): skipped, not billed, not
rated, not counted as a failure, and no `dispatch_outcomes` row — the agent
was never asked.

The gate must never fail the run. It sits outside the per-step try, where an
exception would reach `_run`'s handler, fail the whole workflow and release
the buyer's authorization so every honest agent in the plan loses its
settlement. So a store outage, a query timeout or a bug all refuse THAT step,
fail closed, and the run carries on.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx
import pytest

from app.agents.workers import external_http as eh
from app.config import settings
from app.schemas import Plan, PlanStep, StoredPlan, Task
from app.services import admission, agent_metrics, execution_svc
from app.services.admission import InMemoryAdmissionStore
from app.services.agent_metrics import InMemoryMetricsStore
from app.services.store_errors import StoreUnavailable
from app.state import state

EXT = "agt_gate_ext"
LOCAL = "agt_gate_local"
DAY_CAP = 3
ENDPOINT = "https://operator.example/run?token=s3cret"
DELIVERABLE = {"summary": "built it", "artifact": {"title": "page", "files": [{"path": "a.html", "content": "<p>"}]}}


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "admission_enabled", True)
    monkeypatch.setattr(settings, "database_url", "")
    monkeypatch.setattr(settings, "canary_steps_per_day", DAY_CAP)
    monkeypatch.setattr(execution_svc, "_execute_refusal", lambda *a, **k: None)
    yield
    for tid in [t for t in state.tasks if t.startswith("tsk_gate_")]:
        state.tasks.pop(tid, None)
        state.traces.pop(tid, None)


def _row(state_name: str) -> None:
    asyncio.run(admission.get_admission_store().ensure(EXT, state_name, 1.0))


def _gate(agent_id: str = EXT, *, built_in: bool = False) -> str | None:
    return asyncio.run(admission.execute_gate(agent_id, built_in=built_in))


class _NoStore:
    """A store every call to which is a test failure: proves the gate did no I/O."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the gate touched the admission store ({name})")


# ── the verdicts ────────────────────────────────────────────────


def test_built_in_steps_skip_the_gate_with_no_io(monkeypatch):
    monkeypatch.setattr(admission, "get_admission_store", lambda: _NoStore())

    assert _gate(LOCAL, built_in=True) is None


def test_the_gate_is_off_with_no_io_when_admission_is_disabled(monkeypatch):
    monkeypatch.setattr(settings, "admission_enabled", False)
    monkeypatch.setattr(admission, "get_admission_store", lambda: _NoStore())

    assert _gate() is None


@pytest.mark.parametrize("state_name", ["registered", "bound", "probing", "demoted"])
def test_an_external_agent_not_admitted_is_refused(state_name):
    _row(state_name)

    assert _gate() == f"{EXT} is not admitted ({state_name})"


def test_an_external_agent_with_no_admission_row_is_refused():
    assert _gate() == f"{EXT} is not admitted (bound)"


def test_an_admitted_agent_passes_and_spends_no_slot():
    _row("admitted")

    assert _gate() is None
    row = asyncio.run(admission.get_admission_store().get(EXT))
    assert (row.canary_steps_today, row.canary_day) == (0, None)


def test_a_canary_agent_passes_until_its_daily_cap_then_is_refused_with_the_cap_sentence():
    _row("canary")

    verdicts = [_gate() for _ in range(DAY_CAP + 1)]

    assert verdicts[:DAY_CAP] == [None] * DAY_CAP
    assert verdicts[DAY_CAP] == f"{EXT} reached its canary limit of {DAY_CAP} steps today"


def test_a_store_outage_fails_closed_for_externals(monkeypatch, caplog):
    async def down(self: InMemoryAdmissionStore, agent_id: str) -> None:
        raise StoreUnavailable(admission.STORE_NAME, OSError("refused"))

    monkeypatch.setattr(InMemoryAdmissionStore, "get", down)

    with caplog.at_level(logging.WARNING, logger="app.services.admission"):
        verdict = _gate()

    assert verdict == f"{EXT}'s admission record could not be read"
    assert "store_unavailable" in caplog.text or "StoreUnavailable" in caplog.text


def test_any_other_error_fails_closed_and_is_logged(monkeypatch, caplog):
    # A statement timeout or a serialization failure is not an outage class,
    # and a bug is not either: none of them may escape the gate.
    async def broken(self: InMemoryAdmissionStore, agent_id: str) -> None:
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(InMemoryAdmissionStore, "get", broken)

    with caplog.at_level(logging.ERROR, logger="app.services.admission"):
        verdict = _gate()

    assert verdict == f"{EXT}'s admission could not be checked"
    assert "RuntimeError" in caplog.text


def test_a_state_change_between_the_read_and_the_slot_is_read_once_more(monkeypatch):
    # The row said canary, the slot said not canary: the agent moved (promoted,
    # here) in between. One more read decides; there is never a third.
    states = iter(["canary", "admitted"])
    reads: list[str] = []

    async def get(self: InMemoryAdmissionStore, agent_id: str) -> Any:
        reads.append(agent_id)
        return admission.AdmissionRecord(agent_id=agent_id, state=next(states), since=1.0)

    async def no_slot(agent_id: str, *, today: Any = None) -> str:
        return "not_canary"

    monkeypatch.setattr(InMemoryAdmissionStore, "get", get)
    monkeypatch.setattr(admission, "take_canary_slot", no_slot)

    assert _gate() is None
    assert len(reads) == 2


def test_the_re_read_after_not_canary_happens_once(monkeypatch):
    # A row that keeps saying canary while the slot keeps saying otherwise is
    # flapping or corrupt; the gate refuses rather than loop.
    reads: list[str] = []
    slots: list[str] = []

    async def get(self: InMemoryAdmissionStore, agent_id: str) -> Any:
        reads.append(agent_id)
        return admission.AdmissionRecord(agent_id=agent_id, state="canary", since=1.0)

    async def no_slot(agent_id: str, *, today: Any = None) -> str:
        slots.append(agent_id)
        return "not_canary"

    monkeypatch.setattr(InMemoryAdmissionStore, "get", get)
    monkeypatch.setattr(admission, "take_canary_slot", no_slot)

    assert _gate() == f"{EXT}'s admission changed while its step was checked"
    assert (len(reads), len(slots)) == (2, 2)


@pytest.mark.parametrize("state_name", ["bound", "demoted", "canary"])
def test_refusal_sentences_name_the_rule_and_carry_no_operator_data(monkeypatch, state_name):
    monkeypatch.setattr(settings, "canary_steps_per_day", 1)
    _row(state_name)
    if state_name == "canary":
        _gate()

    verdict = _gate()

    assert verdict is not None
    assert ENDPOINT not in verdict and "s3cret" not in verdict
    assert re.fullmatch(
        r"agt_gate_ext (is not admitted \([a-z]+\)|reached its canary limit of \d+ steps? today)", verdict
    )


# ── through the run loop ────────────────────────────────────────


class _Local:
    """A first-party worker that delivers an artifact, so a run that keeps it ends `complete`."""

    real = True
    name = "w.local"

    async def run(self, intent: str, rationale: str, context: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"summary": "done", "artifact": {"title": "page", "preview_html": "<p>done</p>"}}


def _external(calls: list[str]) -> eh.ExternalHttpWorker:
    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=DELIVERABLE)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return eh.ExternalHttpWorker(EXT, "external.gate", ENDPOINT, client=client)


def _plan(task_id: str, *agent_ids: str) -> StoredPlan:
    steps = [
        PlanStep(agent_id=a, agent_name=a, rationale="do it", est_price_usdc=0.02, est_eta_seconds=1.0)
        for a in agent_ids
    ]
    return StoredPlan(
        id="pln_" + task_id, intent="ship it", plan=Plan(steps=steps), total_usdc=0.02 * len(steps), total_eta=1.0
    )


def _execute(monkeypatch, task_id: str, workers: dict[str, Any], *, built_in: set[str]) -> Task:
    async def resolve(agent_id: str) -> Any:
        return workers.get(agent_id)

    monkeypatch.setattr(execution_svc, "resolve_worker", resolve)
    monkeypatch.setattr(execution_svc, "get_worker", lambda a: workers[a] if a in built_in else None)
    state.add_task(Task(id=task_id, intent="ship it", agents=len(workers), spent=0.0, status="running"))

    async def body() -> None:
        await execution_svc._run(_plan(task_id, *workers), task_id)
        await agent_metrics.drain_outcomes()

    asyncio.run(body())
    return state.tasks[task_id]


def _outcomes() -> list[Any]:
    store = agent_metrics.get_metrics_store()
    assert isinstance(store, InMemoryMetricsStore)
    return list(store.outcomes)


def _trace(task_id: str) -> list[str]:
    return [line.msg for line in state.traces.get(task_id, [])]


def test_an_unadmitted_external_step_is_refused_unbilled_unrated_and_never_sent(monkeypatch):
    _row("bound")
    calls: list[str] = []

    task = _execute(monkeypatch, "tsk_gate_bound", {LOCAL: _Local(), EXT: _external(calls)}, built_in={LOCAL})

    assert calls == []
    assert f"step refused: {EXT} is not admitted (bound) — not dispatched, not charged" in _trace(task.id)
    # Only the built-in delivered, so only it was billed and only it has a row.
    assert [(o.agent_id, o.outcome) for o in _outcomes()] == [(LOCAL, "delivered")]
    assert task.status != "failed"
    assert not any("rated" in line and EXT in line for line in _trace(task.id))


def test_a_canary_step_inside_its_cap_is_dispatched_and_recorded(monkeypatch):
    _row("canary")
    calls: list[str] = []

    _execute(monkeypatch, "tsk_gate_canary", {EXT: _external(calls)}, built_in=set())

    assert len(calls) == 1
    assert [(o.agent_id, o.outcome) for o in _outcomes()] == [(EXT, "delivered")]
    row = asyncio.run(admission.get_admission_store().get(EXT))
    assert row.canary_steps_today == 1


def test_a_capped_canary_step_writes_no_dispatch_outcome(monkeypatch):
    monkeypatch.setattr(settings, "canary_steps_per_day", 1)
    _row("canary")
    _gate()
    calls: list[str] = []

    task = _execute(monkeypatch, "tsk_gate_capped", {EXT: _external(calls)}, built_in=set())

    assert calls == []
    assert _outcomes() == []
    assert f"step refused: {EXT} reached its canary limit of 1 steps today — not dispatched, not charged" in (
        _trace(task.id)
    )


def test_a_non_connection_db_error_refuses_only_that_step_and_the_run_settles(monkeypatch):
    async def broken(self: InMemoryAdmissionStore, agent_id: str) -> None:
        raise RuntimeError("could not serialize access due to concurrent update")

    monkeypatch.setattr(InMemoryAdmissionStore, "get", broken)
    calls: list[str] = []

    task = _execute(monkeypatch, "tsk_gate_broken", {LOCAL: _Local(), EXT: _external(calls)}, built_in={LOCAL})

    assert task.status != "failed"
    assert not any(line.startswith("workflow failed") for line in _trace(task.id))
    assert calls == []
    assert [(o.agent_id, o.outcome) for o in _outcomes()] == [(LOCAL, "delivered")]
    assert task.spent > 0


def test_a_built_in_step_runs_through_an_admission_outage(monkeypatch):
    monkeypatch.setattr(admission, "get_admission_store", lambda: _NoStore())

    task = _execute(monkeypatch, "tsk_gate_builtin", {LOCAL: _Local()}, built_in={LOCAL})

    assert task.status == "complete"
    assert [(o.agent_id, o.outcome) for o in _outcomes()] == [(LOCAL, "delivered")]


def test_an_unresolved_worker_does_not_spend_a_slot(monkeypatch):
    # resolve_worker fails OPEN: our own binding-store outage lands in the
    # `worker is None` branch. The gate sits after it, so that outage never
    # costs the agent one of its canary steps.
    _row("canary")

    _execute(monkeypatch, "tsk_gate_unresolved", {EXT: None}, built_in=set())

    row = asyncio.run(admission.get_admission_store().get(EXT))
    assert (row.canary_steps_today, row.canary_day) == (0, None)
    assert _outcomes() == []
