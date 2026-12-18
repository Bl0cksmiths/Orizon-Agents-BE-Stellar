"""Automatic demotion (S2-11): an external agent removed from routing on its measured fail rate.

After every stored batch of dispatch outcomes (S2-12's writer), each external
agent in the batch that is `canary` or `admitted` is judged on its newest
counted dispatches: at most 10, none older than 7 days and none from before
its last demotion. With at least 4 counted and more than DEMOTE_FAIL_RATE of
them failed, it is demoted, reason `fail_rate`, and stays out of routing until
a re-probe passes no sooner than 24 h later.

Only the agent's own failures count: a delivered step and a failure in the
dispatch vocabulary (plus the run loop's step_timeout / not_a_dict /
unusable_output). `unclassified` may be our own bug and is left out of both
sides. The record is `dispatch_outcomes`, never the in-memory streak a deploy
erases. Demotion writes only the agent's admission row: the public listing is
untouched (tests/test_demotion_listing.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app.agents.workers.external_http import DISPATCH_RULES
from app.config import settings
from app.services import admission, agent_metrics, execution_svc
from app.services.admission import COUNTED_FAILURES, DemotionVerdict, judge
from app.services.agent_metrics import DispatchOutcome, InMemoryMetricsStore, MetricsStore, PostgresMetricsStore

AGENT = "agt_dem1"
DAY = 86_400.0
NOW = 1_800_000_000.0

D = ("delivered", None)
F = ("failed", "error_status")
U = ("failed", "unclassified")


@pytest.fixture(autouse=True)
def _admission_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "admission_enabled", True)
    monkeypatch.setattr(settings, "database_url", "")
    monkeypatch.setattr(settings, "demote_fail_rate", 0.5)


def _outcome(at: float, outcome: str = "failed", cls: str | None = "error_status", **kw: Any) -> DispatchOutcome:
    return DispatchOutcome(
        agent_id=kw.get("agent_id", AGENT),
        task_id="tsk_dem",
        plan_id="pln_dem",
        step_index=0,
        at=at,
        outcome=outcome,  # type: ignore[arg-type]
        failure_class=None if outcome == "delivered" else cls,
        latency_ms=10,
        deadline_ms=100_000,
        executor=kw.get("executor", "external"),
    )


def _delivered(at: float, **kw: Any) -> DispatchOutcome:
    return _outcome(at, "delivered", None, **kw)


# ── the rule, pure ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("outcomes", "verdict"),
    [
        pytest.param([F, F, D, D], DemotionVerdict(4, 2, False), id="2 of 4 is exactly the rate: stays"),
        pytest.param([F, F, F, D], DemotionVerdict(4, 3, True), id="3 of 4: demoted"),
        pytest.param([F, F, F], DemotionVerdict(3, 3, False), id="3 of 3: fewer than 4 counted, stays"),
        pytest.param([F] * 6 + [D] * 4, DemotionVerdict(10, 6, True), id="6 of 10: demoted"),
        pytest.param([F] * 5 + [D] * 5, DemotionVerdict(10, 5, False), id="5 of 10: stays"),
        pytest.param([U, U, U, F, D, D, D], DemotionVerdict(4, 1, False), id="unclassified is ignored"),
        pytest.param([D] * 10 + [F] * 5, DemotionVerdict(10, 0, False), id="only the newest 10 count"),
        pytest.param([], DemotionVerdict(0, 0, False), id="nothing recorded"),
    ],
)
def test_judge(outcomes, verdict):
    assert judge(outcomes, rate=0.5) == verdict


def test_judge_uses_the_rate_it_is_given():
    assert judge([F, D, D, D], rate=0.2).demote is True
    assert judge([F, F, F, D], rate=0.8).demote is False


def test_the_counted_failures_are_the_dispatch_rules_and_the_run_loops_three():
    # Spelled in admission (execution_svc imports admission for the gate, so
    # the reverse import would be a cycle); this pins the two in step.
    expected = DISPATCH_RULES | {
        execution_svc.STEP_TIMEOUT_FAILURE,
        execution_svc.NOT_A_DICT_FAILURE,
        execution_svc.UNUSABLE_OUTPUT_FAILURE,
    }

    assert expected == COUNTED_FAILURES
    assert execution_svc.UNCLASSIFIED_FAILURE not in COUNTED_FAILURES


def test_the_demotion_constants_s2_13_reads():
    assert admission.DEMOTE_MIN_DISPATCHES == 4
    assert admission.DEMOTE_WINDOW == 10
    assert admission.DEMOTE_LOOKBACK_SECONDS == 7 * DAY


# ── the read: newest counted outcomes, filtered before the limit ──


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def make_metrics(request: pytest.FixtureRequest) -> Callable[[], MetricsStore]:
    if request.param == "memory":
        return lambda: InMemoryMetricsStore(clock=lambda: NOW)
    dsn = request.getfixturevalue("pg_dsn")
    return lambda: PostgresMetricsStore(dsn, clock=lambda: NOW)


def _read(make: Callable[[], MetricsStore], body: Callable[[MetricsStore], Awaitable[Any]]) -> Any:
    async def once() -> Any:
        store = make()
        try:
            return await body(store)
        finally:
            await store.close()

    return asyncio.run(once())


def test_the_class_filter_is_applied_before_the_limit(make_metrics):
    # Ten newest rows are `unclassified`; four older ones are counted
    # failures. "The newest 10 counted" must reach the four.
    async def body(store: MetricsStore):
        rows = [_outcome(NOW - 100 - i) for i in range(4)]
        rows += [_outcome(NOW - i, cls="unclassified") for i in range(10)]
        await store.record_outcomes(rows)
        return await store.recent_counted(AGENT, since=NOW - DAY, classes=COUNTED_FAILURES, limit=10)

    assert _read(make_metrics, body) == [("failed", "error_status")] * 4


def test_the_read_is_newest_first_bounded_and_external_only(make_metrics):
    async def body(store: MetricsStore):
        rows = [_delivered(NOW - 50), _outcome(NOW - 40, cls="response_timeout"), _outcome(NOW - 30)]
        rows += [_outcome(NOW - 10, executor="built_in"), _outcome(NOW - 5, agent_id="agt_other")]
        rows += [_outcome(NOW - 2 * DAY)]  # before `since`
        await store.record_outcomes(rows)
        return await store.recent_counted(AGENT, since=NOW - DAY, classes=COUNTED_FAILURES, limit=2)

    assert _read(make_metrics, body) == [("failed", "error_status"), ("failed", "response_timeout")]


# ── evaluate_demotion ───────────────────────────────────────────


def _admitted(state_name: str = "canary", *, last_demoted_at: float | None = None) -> None:
    async def seed() -> None:
        store = admission.get_admission_store()
        await store.ensure(AGENT, "bound", NOW - 30 * DAY)
        await store.transition(AGENT, "bound", "probing", now=NOW - 30 * DAY)
        if last_demoted_at is not None:
            await store.transition(AGENT, "probing", "demoted", now=last_demoted_at)
            await store.transition(AGENT, "demoted", "probing", now=last_demoted_at + DAY)
        await store.transition(AGENT, "probing", "canary", now=NOW - 2 * DAY)
        if state_name == "admitted":
            await store.transition(AGENT, "canary", "admitted", now=NOW - DAY)

    asyncio.run(seed())


def _record(*outcomes: DispatchOutcome) -> None:
    asyncio.run(agent_metrics.get_metrics_store().record_outcomes(outcomes))


def _evaluate() -> tuple[bool, Any]:
    async def body() -> tuple[bool, Any]:
        moved = await admission.evaluate_demotion(AGENT, now=NOW)
        return moved, await admission.get_admission_store().get(AGENT)

    return asyncio.run(body())


@pytest.mark.parametrize("state_name", ["canary", "admitted"])
def test_an_agent_over_the_rate_is_demoted_with_the_fail_rate_reason(state_name):
    _admitted(state_name)
    _record(_outcome(NOW - 40), _outcome(NOW - 30), _outcome(NOW - 20, cls="response_timeout"), _delivered(NOW - 10))

    moved, row = _evaluate()

    assert moved is True
    assert row.state == "demoted"
    assert row.last_demoted_at == NOW
    assert [(r["code"], r["detail"]) for r in row.reasons] == [("fail_rate", "3 of 4 recent dispatches failed.")]


def test_an_agent_at_the_rate_stays():
    _admitted()
    _record(_outcome(NOW - 40), _outcome(NOW - 30), _delivered(NOW - 20), _delivered(NOW - 10))

    moved, row = _evaluate()

    assert (moved, row.state) == (False, "canary")


def test_rows_older_than_seven_days_are_ignored():
    _admitted()
    _record(*(_outcome(NOW - 8 * DAY - i) for i in range(5)), _delivered(NOW - 10))

    moved, row = _evaluate()

    assert (moved, row.state) == (False, "canary")


def test_a_readmitted_agent_is_not_judged_on_failures_from_before_its_demotion():
    # Demoted three days ago on six failures, re-probed into canary since. Its
    # first new failure must not bring the old six back into the window.
    demoted_at = NOW - 3 * DAY
    _admitted(last_demoted_at=demoted_at)
    _record(*(_outcome(demoted_at - 100 - i) for i in range(6)), _outcome(NOW - 10))

    moved, row = _evaluate()

    assert (moved, row.state) == (False, "canary")


def test_promotion_does_not_clear_the_failure_window():
    # `since` restarts on canary → admitted; the window must not, or an agent
    # failing half its steps would get a clean slate the moment its cap lifts.
    _admitted("admitted")
    _record(_outcome(NOW - 1.5 * DAY), _outcome(NOW - 1.4 * DAY), _delivered(NOW - 1.3 * DAY), _outcome(NOW - 10))

    moved, row = _evaluate()

    assert (moved, row.state) == (True, "demoted")


@pytest.mark.parametrize("state_name", ["bound", "probing", "demoted", "registered"])
def test_only_canary_and_admitted_agents_are_judged(state_name):
    asyncio.run(admission.get_admission_store().ensure(AGENT, state_name, NOW - DAY))
    _record(*(_outcome(NOW - i) for i in range(1, 6)))

    moved, row = _evaluate()

    assert (moved, row.state) == (False, state_name)


def test_an_agent_with_no_admission_row_is_left_alone():
    _record(*(_outcome(NOW - i) for i in range(1, 6)))

    moved, row = _evaluate()

    assert (moved, row) == (False, None)


def test_nothing_is_judged_while_admission_is_disabled(monkeypatch):
    _admitted()
    _record(*(_outcome(NOW - i) for i in range(1, 6)))
    monkeypatch.setattr(settings, "admission_enabled", False)

    moved, row = _evaluate()

    assert (moved, row.state) == (False, "canary")


def test_a_mirror_outside_canary_and_admitted_costs_no_query(monkeypatch):
    # The writer announces every external agent in a batch; one the mirror
    # already knows is not routable is answered from memory.
    admission._mirror_loaded = True
    admission._set_mirror(AGENT, "bound", NOW, None)

    def no_store() -> Any:
        raise AssertionError("the mirror said bound; nothing should have been read")

    monkeypatch.setattr(admission, "get_admission_store", no_store)
    monkeypatch.setattr(agent_metrics, "get_metrics_store", no_store)

    assert asyncio.run(admission.evaluate_demotion(AGENT, now=NOW)) is False


def test_a_demotion_updates_the_mirror_at_once():
    # S2-23/S2-24 route on the mirror; a stale `canary` there would keep
    # routing an agent the database has demoted.
    admission._mirror_loaded = True
    _admitted()
    admission._set_mirror(AGENT, "canary", NOW - 2 * DAY, None)
    _record(*(_outcome(NOW - i) for i in range(1, 5)))

    _evaluate()

    assert admission.state_of(AGENT) == "demoted"
    assert admission.routable_state(AGENT) is False


def test_a_lost_compare_and_set_leaves_the_mirror_alone(monkeypatch):
    # Another instance moved the row first; this one's demotion does not land
    # and must not claim it did.
    admission._mirror_loaded = True
    _admitted()
    admission._set_mirror(AGENT, "canary", NOW - 2 * DAY, None)
    _record(*(_outcome(NOW - i) for i in range(1, 5)))

    async def lost(self: Any, *args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(admission.InMemoryAdmissionStore, "transition", lost)

    moved, _ = _evaluate()

    assert moved is False
    assert admission.state_of(AGENT) == "canary"


# ── end to end through S2-12's writer ───────────────────────────


def test_demotion_happens_after_the_batch_that_crosses_the_line(caplog):
    # The evidence run (`pytest -s`): three failures stay under the minimum
    # of four counted; the fourth batch crosses it and the agent is demoted.
    _admitted()
    admission.register_callbacks()
    now = time.time()

    async def batch(*outcomes: DispatchOutcome) -> str:
        for o in outcomes:
            agent_metrics.record_dispatch(o)
        await agent_metrics.drain_outcomes()
        row = await admission.get_admission_store().get(AGENT)
        assert row is not None
        return row.state

    async def body() -> list[str]:
        first = await batch(_outcome(now - 3), _outcome(now - 2), _outcome(now - 1))
        second = await batch(_outcome(now))
        return [first, second]

    with caplog.at_level(logging.INFO, logger="app.services.admission"):
        states = asyncio.run(body())

    assert states == ["canary", "demoted"]
    assert f"admission: agent_id={AGENT} canary -> demoted (fail_rate: 4 of 4 recent dispatches failed.)" in (
        caplog.text
    )


def test_built_in_rows_never_demote(monkeypatch):
    # A built-in agent never reaches the callback (the writer announces
    # external ids only), and its rows are never read as an external's.
    seen: list[str] = []

    async def spy(agent_id: str, *, now: float | None = None) -> bool:
        seen.append(agent_id)
        return False

    monkeypatch.setattr(admission, "evaluate_demotion", spy)
    admission.register_callbacks()

    async def body() -> None:
        for i in range(5):
            agent_metrics.record_dispatch(_outcome(time.time() + i, agent_id="agt_02k2", executor="built_in"))
        await agent_metrics.drain_outcomes()

    asyncio.run(body())

    assert seen == []


def test_register_callbacks_is_idempotent(monkeypatch):
    calls: list[frozenset[str]] = []

    async def spy(agent_ids: frozenset[str]) -> None:
        calls.append(agent_ids)

    monkeypatch.setattr(admission, "_on_recorded", spy)
    admission.register_callbacks()
    admission.register_callbacks()

    async def body() -> None:
        agent_metrics.record_dispatch(_outcome(time.time()))
        await agent_metrics.drain_outcomes()

    asyncio.run(body())

    assert calls == [frozenset({AGENT})]


def test_the_callbacks_go_quiet_once_admission_has_stopped():
    # Shutdown closes the admission store BEFORE the outcome writer's last
    # drain; a batch landing then must not build a new store nobody closes.
    _admitted()
    _record(*(_outcome(NOW - i) for i in range(1, 5)))
    admission.register_callbacks()
    asyncio.run(admission.stop())

    asyncio.run(admission._on_recorded(frozenset({AGENT})))

    admission.register_callbacks()
    row = asyncio.run(admission.get_admission_store().get(AGENT))
    assert row.state == "canary"


def test_one_agents_failure_to_evaluate_does_not_stop_the_others(monkeypatch, caplog):
    judged: list[str] = []

    async def evaluate(agent_id: str, *, now: float | None = None) -> bool:
        judged.append(agent_id)
        if agent_id == "agt_a":
            raise RuntimeError("boom")
        return False

    monkeypatch.setattr(admission, "evaluate_demotion", evaluate)
    admission.register_callbacks()

    with caplog.at_level(logging.WARNING, logger="app.services.admission"):
        asyncio.run(admission._on_recorded(frozenset({"agt_a", "agt_b"})))

    assert sorted(judged) == ["agt_a", "agt_b"]
    assert "RuntimeError" in caplog.text


def test_the_lifespan_registers_the_admission_callbacks():
    # Registered by the lifespan, never at import (no admission ↔ metrics
    # import cycle), once however many times the app starts.
    from fastapi.testclient import TestClient

    from app.main import app

    assert admission._on_recorded not in agent_metrics._recorded_callbacks

    with TestClient(app):
        pass
    with TestClient(app):
        assert agent_metrics._recorded_callbacks.count(admission._on_recorded) == 1
        assert admission._callbacks_open is True
    assert admission._callbacks_open is False  # the shutdown closed them
