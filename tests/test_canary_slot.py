"""The canary slot (S2-11): a canary agent's buyer steps per UTC day, taken at execute.

A plan is built long before it runs and a buyer may hold several, so the cap
is counted where a step is actually dispatched, in ONE conditional UPDATE: the
only check that holds across concurrent runs and across the deploy overlap's
two instances. Every behaviour runs against the in-memory store and against
the Postgres store on a real Postgres 16, which is the one production runs.

The day is monotone: a caller whose clock is still on the previous UTC day
(the other instance during a deploy around midnight) is judged against the
newer day's count and never resets it.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest

from app.services import admission
from app.services.admission import AdmissionStore, InMemoryAdmissionStore, PostgresAdmissionStore, ProbeRecord

AGENT = "agt_canary1"
DAY = date(2027, 1, 7)
NEXT_DAY = date(2027, 1, 8)
PER_DAY = 3


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def make_store(request: pytest.FixtureRequest) -> Callable[[], AdmissionStore]:
    if request.param == "memory":
        return InMemoryAdmissionStore
    dsn = request.getfixturevalue("pg_dsn")
    return lambda: PostgresAdmissionStore(dsn)


def _run(make: Callable[[], AdmissionStore], body: Callable[[AdmissionStore], Awaitable[Any]]) -> Any:
    async def once() -> Any:
        store = make()
        try:
            return await body(store)
        finally:
            await store.close()

    return asyncio.run(once())


async def _canary(store: AdmissionStore, agent_id: str = AGENT) -> None:
    """An agent that passed its probe: bound → probing → canary."""
    await store.ensure(agent_id, "bound", 1.0)
    await store.transition(agent_id, "bound", "probing", now=2.0)
    await store.transition(agent_id, "probing", "canary", now=3.0)


async def _take(store: AdmissionStore, day: date = DAY, *, agent_id: str = AGENT) -> int | None:
    return await store.take_canary_slot(agent_id, today=day, per_day=PER_DAY, now=10.0)


# ── the store's conditional update ──────────────────────────────


def test_three_slots_then_capped(make_store):
    async def body(store: AdmissionStore):
        await _canary(store)
        taken = [await _take(store) for _ in range(5)]
        return taken, await store.get(AGENT)

    taken, row = _run(make_store, body)

    assert taken == [1, 2, 3, None, None]
    assert (row.canary_steps_today, row.canary_day) == (3, DAY)


def test_new_utc_day_resets_the_count(make_store):
    async def body(store: AdmissionStore):
        await _canary(store)
        for _ in range(PER_DAY):
            await _take(store)
        return await _take(store, NEXT_DAY), await store.get(AGENT)

    taken, row = _run(make_store, body)

    assert taken == 1
    assert (row.canary_steps_today, row.canary_day) == (1, NEXT_DAY)


def test_older_day_never_resets_a_newer_counter(make_store):
    # Around UTC midnight during a deploy overlap one instance is on the new
    # day and the other still on the old one. The old-day caller must not
    # reset the new day's count and win itself a fresh allowance.
    async def body(store: AdmissionStore):
        await _canary(store)
        for _ in range(PER_DAY):
            await _take(store, NEXT_DAY)
        return await _take(store, DAY), await store.get(AGENT)

    taken, row = _run(make_store, body)

    assert taken is None
    assert (row.canary_steps_today, row.canary_day) == (3, NEXT_DAY)


def test_an_older_day_caller_counts_against_the_newer_day(make_store):
    async def body(store: AdmissionStore):
        await _canary(store)
        await _take(store, NEXT_DAY)
        return await _take(store, DAY), await store.get(AGENT)

    taken, row = _run(make_store, body)

    assert taken == 2
    assert (row.canary_steps_today, row.canary_day) == (2, NEXT_DAY)


@pytest.mark.parametrize("state", ["bound", "probing", "admitted", "demoted", "registered"])
def test_only_a_canary_row_gives_a_slot(make_store, state):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, state, 1.0)
        return await _take(store), await store.get(AGENT)

    taken, row = _run(make_store, body)

    assert taken is None
    assert (row.canary_steps_today, row.canary_day) == (0, None)


def test_an_agent_with_no_row_gets_no_slot(make_store):
    assert _run(make_store, _take) is None


def test_ten_concurrent_takers_on_a_fresh_day_get_exactly_three(make_store):
    async def body(store: AdmissionStore):
        await _canary(store)
        return await asyncio.gather(*(_take(store) for _ in range(10)))

    taken = _run(make_store, body)

    assert sorted(t for t in taken if t is not None) == [1, 2, 3]
    assert sum(t is None for t in taken) == 7


def test_slots_are_per_agent(make_store):
    async def body(store: AdmissionStore):
        await _canary(store)
        await _canary(store, "agt_canary2")
        for _ in range(PER_DAY):
            await _take(store)
        return await _take(store, agent_id="agt_canary2")

    assert _run(make_store, body) == 1


# ── entering canary starts the counters again ───────────────────


def test_entering_canary_through_transition_resets_the_counters(make_store):
    # canary → demoted → probing → canary: the agent earned a fresh start.
    async def body(store: AdmissionStore):
        await _canary(store)
        await _take(store)
        await _take(store)
        await store.transition(AGENT, "canary", "demoted", now=20.0)
        await store.transition(AGENT, "demoted", "probing", now=30.0)
        await store.transition(AGENT, "probing", "canary", now=40.0)
        return await store.get(AGENT)

    row = _run(make_store, body)

    assert (row.canary_steps_today, row.canary_day, row.settled_jobs) == (0, None, 0)


def test_entering_canary_through_a_probe_resets_the_counters(make_store):
    # A passing probe moves probing → canary inside record_probe's own
    # transaction, not through `transition`: both paths must reset.
    async def body(store: AdmissionStore):
        await _canary(store)
        await _take(store)
        await store.transition(AGENT, "canary", "demoted", now=20.0)
        await store.transition(AGENT, "demoted", "probing", now=30.0)
        probe = ProbeRecord(agent_id=AGENT, at=40.0, ok=True, checks={"signed_probe": {"ok": True}})
        _, applied = await store.record_probe(AGENT, probe, expected="probing", new="canary")
        return applied, await store.get(AGENT)

    applied, row = _run(make_store, body)

    assert applied is True
    assert (row.state, row.canary_steps_today, row.canary_day) == ("canary", 0, None)


def test_leaving_canary_keeps_the_counters_for_the_record(make_store):
    async def body(store: AdmissionStore):
        await _canary(store)
        await _take(store)
        await store.transition(AGENT, "canary", "admitted", now=20.0)
        return await store.get(AGENT)

    row = _run(make_store, body)

    assert (row.state, row.canary_steps_today, row.canary_day) == ("admitted", 1, DAY)


# ── the race, proved on real row locks ──────────────────────────


@pytest.mark.postgres
def test_a_blocked_taker_sees_the_committed_count_and_gets_no_slot(pg_dsn):
    # Under Read Committed a second UPDATE on a locked row waits, then
    # re-evaluates its WHERE against the committed version. Ten takers through
    # a two-connection pool queue at the pool and never meet the lock; this
    # holds the row open on one connection and shows the other blocked on it.
    import asyncpg

    async def body() -> tuple[int | None, bool, int | None, Any]:
        store = PostgresAdmissionStore(pg_dsn)
        try:
            await _canary(store)
            await _take(store)
            await _take(store)
        finally:
            await store.close()
        a = await asyncpg.connect(pg_dsn)
        b = await asyncpg.connect(pg_dsn)
        try:
            tx = a.transaction()
            await tx.start()
            third = await a.fetchval(admission._TAKE_SLOT_SQL, AGENT, DAY, PER_DAY, 10.0)
            waiting = asyncio.ensure_future(b.fetchval(admission._TAKE_SLOT_SQL, AGENT, DAY, PER_DAY, 10.0))
            # asyncio.wait, never wait_for: a timeout must not cancel B's query.
            done, _ = await asyncio.wait({waiting}, timeout=0.3)
            blocked = not done
            await tx.commit()
            fourth = await waiting
            row = await a.fetchrow(
                "SELECT canary_steps_today, canary_day FROM agent_admission WHERE agent_id = $1", AGENT
            )
            return third, blocked, fourth, row
        finally:
            await a.close()
            await b.close()

    third, blocked, fourth, row = asyncio.run(body())

    assert third == 3
    assert blocked is True
    assert fourth is None
    assert (row["canary_steps_today"], row["canary_day"]) == (3, DAY)


def test_the_memory_slot_has_no_await_between_its_read_and_its_write():
    # asyncio is single-threaded, so the in-memory slot is atomic exactly as
    # long as nothing in it yields. A gather of takers against it would pass
    # either way; this pins the property itself.
    source = inspect.getsource(InMemoryAdmissionStore.take_canary_slot)
    body = source.split(":", 1)[1].split('"""')[-1]

    assert "await" not in body


# ── the verdict the gate reads ──────────────────────────────────


def test_the_verdict_is_granted_then_capped():
    async def body():
        await _canary(admission.get_admission_store())
        return [await admission.take_canary_slot(AGENT, today=DAY) for _ in range(4)]

    assert asyncio.run(body()) == ["granted", "granted", "granted", "capped"]


def test_the_verdict_is_not_canary_for_an_admitted_or_unknown_agent():
    async def body():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "admitted", 1.0)
        return await admission.take_canary_slot(AGENT, today=DAY), await admission.take_canary_slot(
            "agt_none", today=DAY
        )

    assert asyncio.run(body()) == ("not_canary", "not_canary")


def test_the_verdict_uses_the_configured_daily_cap(monkeypatch):
    monkeypatch.setattr(admission.settings, "canary_steps_per_day", 1)

    async def body():
        await _canary(admission.get_admission_store())
        return [await admission.take_canary_slot(AGENT, today=DAY) for _ in range(2)]

    assert asyncio.run(body()) == ["granted", "capped"]


def test_the_day_is_the_utc_date():
    assert admission._today() == datetime.now(UTC).date()


def test_the_verdict_defaults_to_today(monkeypatch):
    monkeypatch.setattr(admission, "_today", lambda: NEXT_DAY)

    async def body():
        store = admission.get_admission_store()
        await _canary(store)
        await admission.take_canary_slot(AGENT)
        return await store.get(AGENT)

    assert asyncio.run(body()).canary_day == NEXT_DAY
