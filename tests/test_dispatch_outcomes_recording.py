"""Every dispatched step leaves one `dispatch_outcomes` row (S2-12).

Selection reads its signals "only from dispatch records and escrow receipts,
never from what an agent declares" (SOW §7.1). The run loop is where a
dispatch is seen, so each of its outcome paths records one row: delivered,
timed out, raised, or delivered something unusable. A step the agent was
never asked to do — refused at execute, whose agent could not be resolved,
or that could not be attempted (our budget, our provider) — records nothing,
for the reason it is neither rated nor counted (ADR 0005 D5).

Recording is best effort: a store that is down must never fail a run, and the
writer holds no timer once there is nothing to write.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.agents.workers import external_http as eh
from app.config import settings
from app.schemas import Plan, PlanStep, StoredPlan, Task
from app.services import agent_metrics, execution_svc
from app.services import failure_tracker as ft
from app.services.agent_metrics import DispatchOutcome, InMemoryMetricsStore
from app.services.store_errors import StoreUnavailable
from app.state import state

INTENT = "ship the launch page"
PRICE = 0.02


@pytest.fixture(autouse=True)
def _cleared(monkeypatch: pytest.MonkeyPatch):
    """Every step is cleared at execute, the store is in memory, streaks start empty."""
    monkeypatch.setattr(execution_svc, "_execute_refusal", lambda *a, **k: None)
    monkeypatch.setattr(settings, "database_url", "")
    ft._streaks.clear()
    yield
    ft._streaks.clear()
    for tid in [t for t in state.tasks if t.startswith("tsk_outcome_")]:
        state.tasks.pop(tid, None)
        state.traces.pop(tid, None)


class _Local:
    """A first-party worker that answers, hangs or raises as a test needs."""

    real = True

    def __init__(self, output: object = None, *, hangs: bool = False, raises: Exception | None = None) -> None:
        self.name = "w.local"
        self._output = output
        self._hangs = hangs
        self._raises = raises

    async def run(self, intent: str, rationale: str, context: dict[str, Any] | None = None) -> object:
        if self._hangs:
            await asyncio.sleep(5)
        if self._raises is not None:
            raise self._raises
        return self._output


class _Rule(Exception):
    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


def _external(status: int, body: object = None) -> eh.ExternalHttpWorker:
    """The real HTTP worker, in front of an in-process responder."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(status, json=body)))
    return eh.ExternalHttpWorker("agt_ext", "external.demo", "https://operator.example/run", client=client)


def _plan(task_id: str, *agent_ids: str) -> StoredPlan:
    steps = [
        PlanStep(agent_id=a, agent_name=a, rationale="do it", est_price_usdc=PRICE, est_eta_seconds=1.0)
        for a in agent_ids
    ]
    return StoredPlan(
        id="pln_" + task_id,
        intent=INTENT,
        plan=Plan(steps=steps),
        total_usdc=PRICE * len(steps),
        total_eta=1.0,
    )


def _run(
    monkeypatch: pytest.MonkeyPatch,
    task_id: str,
    workers: dict[str, Any],
    *,
    built_in: set[str] = frozenset(),  # type: ignore[assignment]
    before: Callable[[], None] | None = None,
) -> list[DispatchOutcome]:
    """Run a plan with one step per worker; what the store holds once the writer has drained."""

    async def _resolve(agent_id: str) -> Any:
        return workers.get(agent_id)

    monkeypatch.setattr(execution_svc, "resolve_worker", _resolve)
    monkeypatch.setattr(
        execution_svc, "get_worker", lambda agent_id: workers[agent_id] if agent_id in built_in else None
    )
    plan = _plan(task_id, *workers)
    state.add_task(Task(id=task_id, intent=INTENT, agents=len(workers), spent=0.0, status="running"))

    async def body() -> None:
        if before is not None:
            before()
        await execution_svc._run(plan, task_id)
        await agent_metrics.drain_outcomes()

    asyncio.run(body())
    store = agent_metrics.get_metrics_store()
    assert isinstance(store, InMemoryMetricsStore)
    return list(store.outcomes)


def test_delivered_step_writes_one_delivered_row_with_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    (row,) = _run(monkeypatch, "tsk_outcome_ok", {"agt_a": _Local({"summary": "done"})}, built_in={"agt_a"})

    assert (row.agent_id, row.outcome, row.failure_class) == ("agt_a", "delivered", None)
    assert (row.task_id, row.plan_id, row.step_index) == ("tsk_outcome_ok", "pln_tsk_outcome_ok", 0)
    assert row.transport == "push"
    assert 0 <= row.latency_ms < 5_000
    assert row.at > 1_700_000_000


def test_timeout_writes_step_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_svc, "STEP_TIMEOUT_SECONDS", 0.05)

    (row,) = _run(monkeypatch, "tsk_outcome_slow", {"agt_a": _Local(hangs=True)}, built_in={"agt_a"})

    assert (row.outcome, row.failure_class) == ("failed", "step_timeout")
    assert row.latency_ms >= 50


def test_external_dispatch_error_writes_its_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    (row,) = _run(monkeypatch, "tsk_outcome_500", {"agt_ext": _external(500)})

    assert (row.agent_id, row.outcome, row.failure_class) == ("agt_ext", "failed", "error_status")
    assert row.executor == "external"


def test_a_built_in_step_that_raised_writes_its_class(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _run(
        monkeypatch,
        "tsk_outcome_raised",
        {"agt_a": _Local(raises=_Rule("bad_gateway")), "agt_b": _Local(raises=RuntimeError("no rule"))},
        built_in={"agt_a", "agt_b"},
    )

    assert [(r.agent_id, r.failure_class) for r in rows] == [("agt_a", "bad_gateway"), ("agt_b", "unclassified")]


def test_unusable_output_writes_unusable_output(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _run(
        monkeypatch,
        "tsk_outcome_shape",
        {"agt_a": _Local({"summary": "ok", "artifact": "boom"}), "agt_b": _Local("not a dict")},
        built_in={"agt_a", "agt_b"},
    )

    assert [(r.agent_id, r.outcome, r.failure_class) for r in rows] == [
        ("agt_a", "failed", "unusable_output"),
        ("agt_b", "failed", "not_a_dict"),
    ]


def test_refused_unknown_and_not_attempted_steps_write_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """None of these agents was asked to deliver anything."""
    monkeypatch.setattr(
        execution_svc, "_execute_refusal", lambda step, info: "withdrawn" if step.agent_id == "agt_r" else None
    )
    workers: dict[str, Any] = {
        "agt_r": _Local({"summary": "never asked"}),
        "agt_gone": None,  # resolves to nobody
        "agt_cap": _Local(raises=_Rule("spend_cap_reached")),
    }

    rows = _run(monkeypatch, "tsk_outcome_none", workers, built_in={"agt_r", "agt_cap"})

    assert rows == []


def test_built_in_and_external_are_both_recorded_with_their_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _run(
        monkeypatch,
        "tsk_outcome_both",
        {
            "agt_a": _Local({"summary": "done"}),
            "agt_ext": _external(200, {"summary": "built it", "critic_violations": []}),
        },
        built_in={"agt_a"},
    )

    assert [(r.agent_id, r.executor, r.deadline_ms, r.outcome) for r in rows] == [
        ("agt_a", "built_in", 120_000, "delivered"),
        ("agt_ext", "external", 100_000, "delivered"),
    ]
    assert execution_svc.STEP_TIMEOUT_SECONDS * 1000 == 120_000
    assert eh.DISPATCH_DEADLINE_SECONDS * 1000 == 100_000


def test_store_failure_never_fails_the_run(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    async def down(self: InMemoryMetricsStore, outcomes: list[DispatchOutcome]) -> int:
        raise StoreUnavailable(agent_metrics.STORE_NAME, OSError("refused"))

    monkeypatch.setattr(InMemoryMetricsStore, "record_outcomes", down)

    with caplog.at_level(logging.WARNING, logger="app.services.agent_metrics"):
        rows = _run(monkeypatch, "tsk_outcome_down", {"agt_a": _Local({"summary": "done"})}, built_in={"agt_a"})

    assert rows == []
    assert state.tasks["tsk_outcome_down"].status == "complete"
    assert any("dispatch outcome" in r.getMessage() for r in caplog.records)


def test_recording_never_raises_into_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(outcome: DispatchOutcome) -> None:
        raise RuntimeError("a bug in the recorder")

    monkeypatch.setattr(agent_metrics, "_enqueue", broken)

    _run(monkeypatch, "tsk_outcome_bug", {"agt_a": _Local({"summary": "done"})}, built_in={"agt_a"})

    assert state.tasks["tsk_outcome_bug"].status == "complete"


def test_writer_exits_when_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    """No task left alive once there is nothing to write: an idle process holds no timer."""
    monkeypatch.setattr(agent_metrics, "OUTCOME_WRITER_IDLE_SECONDS", 0.05)

    async def body() -> None:
        agent_metrics.record_dispatch(_outcome("agt_a"))
        await agent_metrics.drain_outcomes()
        assert agent_metrics.writer_running() is True  # waiting, briefly, for more
        await asyncio.sleep(0.2)
        assert agent_metrics.writer_running() is False
        agent_metrics.record_dispatch(_outcome("agt_b"))  # and a later dispatch starts it again
        await agent_metrics.drain_outcomes()

    asyncio.run(body())

    store = agent_metrics.get_metrics_store()
    assert isinstance(store, InMemoryMetricsStore)
    assert [o.agent_id for o in store.outcomes] == ["agt_a", "agt_b"]


def test_a_full_queue_drops_the_oldest_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(agent_metrics, "OUTCOME_QUEUE_MAX", 3)

    async def body() -> None:
        with caplog.at_level(logging.WARNING, logger="app.services.agent_metrics"):
            for n in range(6):  # queued before the writer has a turn
                agent_metrics.record_dispatch(_outcome(f"agt_{n}"))
        await agent_metrics.drain_outcomes()

    asyncio.run(body())

    store = agent_metrics.get_metrics_store()
    assert isinstance(store, InMemoryMetricsStore)
    assert [o.agent_id for o in store.outcomes] == ["agt_3", "agt_4", "agt_5"]
    assert len([r for r in caplog.records if "dropped" in r.getMessage()]) == 1


def test_external_ids_are_announced_after_each_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """S2-11 re-judges an external agent from its recorded outcomes: its
    callbacks are awaited in order, and one that raises stops neither the
    writer nor the next callback."""
    seen: list[tuple[str, frozenset[str]]] = []

    async def first(ids: frozenset[str]) -> None:
        seen.append(("first", ids))
        raise RuntimeError("a listener's bug")

    async def second(ids: frozenset[str]) -> None:
        seen.append(("second", ids))

    agent_metrics.on_recorded(first)
    agent_metrics.on_recorded(second)

    async def body() -> None:
        agent_metrics.record_dispatch(_outcome("agt_a", executor="built_in"))
        agent_metrics.record_dispatch(_outcome("agt_ext"))
        agent_metrics.record_dispatch(_outcome("agt_ext"))
        await agent_metrics.drain_outcomes()
        agent_metrics.record_dispatch(_outcome("agt_a", executor="built_in"))  # nothing external: no call
        await agent_metrics.drain_outcomes()

    asyncio.run(body())

    assert seen == [("first", frozenset({"agt_ext"})), ("second", frozenset({"agt_ext"}))]


def _outcome(agent_id: str, *, executor: str = "external") -> DispatchOutcome:
    return DispatchOutcome(
        agent_id=agent_id,
        task_id="tsk_outcome_direct",
        plan_id="pln_outcome_direct",
        step_index=0,
        at=1_797_500_000.0,
        outcome="delivered",
        failure_class=None,
        latency_ms=12,
        deadline_ms=100_000,
        executor=executor,  # type: ignore[arg-type]
    )
