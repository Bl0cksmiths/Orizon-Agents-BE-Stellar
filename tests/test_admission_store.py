"""The admission stores (S2-10): agent_admission and admission_probes.

Every behaviour runs twice, against the in-memory store the suite and local
dev use and against the Postgres store on a real Postgres 16 (`pg_dsn`). The
Postgres half is the one production runs, and its compare-and-set and its
prune live in SQL a fake pool could only restate.

Each test drives one store inside ONE event loop and closes it there, because
an asyncpg pool belongs to the loop that dialled it (tests/pg_support.py).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app.services import admission
from app.services.admission import (
    AdmissionStore,
    InMemoryAdmissionStore,
    PostgresAdmissionStore,
    ProbeRecord,
)
from app.services.store_errors import StoreUnavailable

AGENT = "agt_op1"
OTHER = "agt_op2"


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def make_store(request: pytest.FixtureRequest) -> Callable[[], AdmissionStore]:
    """A factory for a fresh store of either kind; the Postgres one in a schema of its own."""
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


def _probe(at: float, ok: bool = True, *, agent_id: str = AGENT, **checks: Any) -> ProbeRecord:
    return ProbeRecord(agent_id=agent_id, at=at, ok=ok, checks={"signed_probe": {"ok": ok}, **checks})


# ── rows ────────────────────────────────────────────────────────


def test_an_agent_with_no_row_reads_none(make_store):
    assert _run(make_store, lambda s: s.get(AGENT)) is None


def test_ensure_creates_the_row_once_and_then_returns_it_unchanged(make_store):
    async def body(store: AdmissionStore):
        first = await store.ensure(AGENT, "bound", 100.0)
        second = await store.ensure(AGENT, "registered", 200.0)
        return first, second, await store.get(AGENT)

    first, second, read = _run(make_store, body)

    assert first.state == "bound"
    assert first.since == 100.0
    assert first.reasons == ()
    assert first.last_probe_at is None
    assert first.last_probe_ok is None
    assert first.canary_steps_today == 0
    assert first.canary_day is None
    assert first.settled_jobs == 0
    assert first.endpoint_sha256 is None
    assert first.last_demoted_at is None
    # The second ensure found a row and wrote nothing.
    assert second == first
    assert read == first


def test_mirror_rows_lists_every_agent_with_a_row(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 100.0)
        await store.ensure(OTHER, "registered", 101.0)
        return await store.mirror_rows()

    rows = _run(make_store, body)

    assert {(r.agent_id, r.state, r.since, r.endpoint_sha256) for r in rows} == {
        (AGENT, "bound", 100.0, None),
        (OTHER, "registered", 101.0, None),
    }


# ── probe records ───────────────────────────────────────────────


def test_a_probe_is_recorded_and_read_back_newest_first(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        first, _ = await store.record_probe(AGENT, _probe(10.0, ok=False), expected=None, new=None)
        second, _ = await store.record_probe(AGENT, _probe(20.0, ok=True), expected=None, new=None)
        return first, second, await store.recent_probes(AGENT, 5), await store.get(AGENT)

    first, second, probes, row = _run(make_store, body)

    assert second > first
    assert [(p.id, p.at, p.ok) for p in probes] == [(second, 20.0, True), (first, 10.0, False)]
    assert probes[0].checks == {"signed_probe": {"ok": True}}
    assert probes[0].transport == "push"
    # The row carries the latest probe, and its state did not move.
    assert (row.last_probe_at, row.last_probe_ok, row.state) == (20.0, True, "bound")


def test_recent_probes_honours_its_limit_and_other_agents_are_separate(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        await store.ensure(OTHER, "bound", 1.0)
        for at in (1.0, 2.0, 3.0):
            await store.record_probe(AGENT, _probe(at), expected=None, new=None)
        await store.record_probe(OTHER, _probe(9.0, agent_id=OTHER), expected=None, new=None)
        return await store.recent_probes(AGENT, 2), await store.recent_probes(OTHER, 5)

    mine, theirs = _run(make_store, body)

    assert [p.at for p in mine] == [3.0, 2.0]
    assert [p.at for p in theirs] == [9.0]


def test_the_checks_json_round_trips_whole(make_store):
    checks = {
        "signed_probe": {"ok": True, "rule": None, "status": 200, "signed": True, "dispatch_id": "9f2c41aa0b7e13d5"},
        "timeout_ms": {"ok": True, "elapsed_ms": 812, "limit_ms": 30000},
        "meta": {"trigger": "owner", "endpoint_host": "agent.example", "state_applied": True},
    }

    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        await store.record_probe(AGENT, ProbeRecord(AGENT, 5.0, True, checks), expected=None, new=None)
        return (await store.recent_probes(AGENT, 1))[0]

    assert _run(make_store, body).checks == checks


def test_a_pull_probe_keeps_its_transport(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        probe = ProbeRecord(AGENT, 5.0, True, {}, transport="pull")
        await store.record_probe(AGENT, probe, expected=None, new=None)
        return (await store.recent_probes(AGENT, 1))[0].transport

    assert _run(make_store, body) == "pull"


def test_record_probe_with_a_matching_state_moves_it_in_the_same_write(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "probing", 1.0)
        _, applied = await store.record_probe(
            AGENT,
            _probe(50.0),
            expected="probing",
            new="canary",
            reasons=({"code": "probe_passed", "at": 50.0},),
            endpoint_sha256="ab" * 32,
        )
        return applied, await store.get(AGENT)

    applied, row = _run(make_store, body)

    assert applied is True
    assert (row.state, row.since, row.endpoint_sha256) == ("canary", 50.0, "ab" * 32)
    assert row.reasons == ({"code": "probe_passed", "at": 50.0},)
    assert (row.last_probe_at, row.last_probe_ok) == (50.0, True)


def test_a_lost_cas_still_records_the_probe(make_store):
    # D-8: "every probe is recorded" wins over atomicity with the state move.
    # A probe that lost its compare-and-set (an unbind landed mid-probe, or the
    # other instance of a deploy overlap moved the row) is still evidence.
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        probe_id, applied = await store.record_probe(AGENT, _probe(50.0), expected="probing", new="canary")
        return probe_id, applied, await store.get(AGENT), await store.recent_probes(AGENT, 5)

    probe_id, applied, row, probes = _run(make_store, body)

    assert applied is False
    assert row.state == "bound"
    assert row.since == 1.0
    assert [p.id for p in probes] == [probe_id]
    assert (row.last_probe_at, row.last_probe_ok) == (50.0, True)


def test_a_move_to_demoted_stamps_last_demoted_at(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "probing", 1.0)
        await store.record_probe(AGENT, _probe(70.0, ok=False), expected="probing", new="demoted")
        return await store.get(AGENT)

    row = _run(make_store, body)

    assert (row.state, row.last_demoted_at) == ("demoted", 70.0)


# ── retention ───────────────────────────────────────────────────


@pytest.mark.postgres
def test_record_probe_prunes_to_fifty(pg_dsn):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        await store.ensure(OTHER, "bound", 1.0)
        await store.record_probe(OTHER, _probe(0.5, agent_id=OTHER), expected=None, new=None)
        for at in range(55):
            await store.record_probe(AGENT, _probe(float(at)), expected=None, new=None)
        return await store.recent_probes(AGENT, 100), await store.recent_probes(OTHER, 100)

    kept, theirs = _run(lambda: PostgresAdmissionStore(pg_dsn), body)

    assert len(kept) == 50
    assert [p.at for p in kept] == [float(at) for at in range(54, 4, -1)]
    # The prune is per agent: nobody else's history is touched.
    assert len(theirs) == 1


def test_memory_store_caps_probes_per_agent():
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        for at in range(21):
            await store.record_probe(AGENT, _probe(float(at)), expected=None, new=None)
        return await store.recent_probes(AGENT, 100)

    kept = _run(InMemoryAdmissionStore, body)

    assert len(kept) == 20
    assert kept[-1].at == 1.0


def test_memory_store_caps_agents_and_evicts_the_oldest_with_its_probes():
    async def body(store: AdmissionStore):
        await store.ensure("agt_first", "bound", 1.0)
        await store.record_probe("agt_first", _probe(1.0, agent_id="agt_first"), expected=None, new=None)
        for n in range(admission.MEMORY_MAX_AGENTS):
            await store.ensure(f"agt_{n:04d}", "bound", 2.0)
        return await store.get("agt_first"), await store.recent_probes("agt_first", 5), await store.mirror_rows()

    gone, probes, rows = _run(InMemoryAdmissionStore, body)

    assert gone is None
    assert probes == []
    assert len(rows) == admission.MEMORY_MAX_AGENTS


# ── outages and lifecycle ───────────────────────────────────────


def test_an_unreachable_database_is_store_unavailable():
    # Port 1 refuses at once: the outage boundary must turn the connect
    # failure into StoreUnavailable (503 store_unavailable), not a 500.
    store = PostgresAdmissionStore("postgresql://nobody@127.0.0.1:1/none")

    with pytest.raises(StoreUnavailable) as info:
        _run(lambda: store, lambda s: s.get(AGENT))

    assert info.value.store == admission.STORE_NAME


@pytest.mark.postgres
def test_ddl_is_idempotent_under_concurrent_first_use(pg_dsn):
    # Two instances first touching the store together (a Render deploy
    # overlap): both must come up, under the DDL advisory lock.
    async def body() -> list[Any]:
        stores = [PostgresAdmissionStore(pg_dsn), PostgresAdmissionStore(pg_dsn)]
        try:
            return await asyncio.gather(*(s.get(AGENT) for s in stores))
        finally:
            for s in stores:
                await s.close()

    assert asyncio.run(body()) == [None, None]


def test_close_is_safe_twice_and_the_store_still_works_after(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        await store.close()
        await store.close()
        return await store.get(AGENT)

    row = _run(make_store, body)

    # Memory forgets on close; Postgres reopens its pool and reads the row.
    assert row is None or row.state == "bound"


def test_get_admission_store_picks_memory_without_a_database(hermetic_settings, monkeypatch):
    monkeypatch.setattr(hermetic_settings, "database_url", "")

    assert isinstance(admission.get_admission_store(), InMemoryAdmissionStore)
    assert admission.get_admission_store() is admission.get_admission_store()
    asyncio.run(admission.close_admission_store())


def test_get_admission_store_picks_postgres_with_a_database(hermetic_settings, monkeypatch):
    monkeypatch.setattr(hermetic_settings, "database_url", "postgresql://u@db.example/orizon")

    store = admission.get_admission_store()

    assert isinstance(store, PostgresAdmissionStore)
    asyncio.run(admission.close_admission_store())
    assert admission._store is None
