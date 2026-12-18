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


# ── the state machine (CANON §7) ────────────────────────────────


def test_every_state_has_its_transitions_declared():
    assert set(admission.TRANSITIONS) == set(admission.ADMISSION_STATES)
    assert admission.ROUTABLE_STATES == frozenset({"canary", "admitted"})
    # Nothing jumps straight into routing: only a probe reaches canary, and only
    # canary graduates to admitted (S2-11).
    into_canary = {old for old, news in admission.TRANSITIONS.items() if "canary" in news}
    into_admitted = {old for old, news in admission.TRANSITIONS.items() if "admitted" in news}
    assert into_canary == {"probing"}
    assert into_admitted == {"canary"}


def test_transition_is_compare_and_set(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        wins = await asyncio.gather(
            store.transition(AGENT, "bound", "probing", now=2.0),
            store.transition(AGENT, "bound", "probing", now=3.0),
        )
        return wins, await store.get(AGENT)

    wins, row = _run(make_store, body)

    assert sorted(wins) == [False, True]
    assert row.state == "probing"


def test_a_transition_from_the_wrong_state_or_no_row_does_nothing(make_store):
    async def body(store: AdmissionStore):
        absent = await store.transition(AGENT, "bound", "probing", now=2.0)
        await store.ensure(AGENT, "registered", 1.0)
        wrong = await store.transition(AGENT, "bound", "probing", now=2.0)
        return absent, wrong, await store.get(AGENT)

    absent, wrong, row = _run(make_store, body)

    assert (absent, wrong, row.state, row.since) == (False, False, "registered", 1.0)


def test_illegal_transition_raises(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "registered", 1.0)
        with pytest.raises(admission.IllegalTransition, match="registered -> canary"):
            await store.transition(AGENT, "registered", "canary", now=2.0)
        with pytest.raises(admission.IllegalTransition):
            await store.record_probe(AGENT, _probe(3.0), expected="bound", new="admitted")
        return await store.get(AGENT), await store.recent_probes(AGENT, 5)

    row, probes = _run(make_store, body)

    # Refused before anything was written.
    assert row.state == "registered"
    assert probes == []


# ── the bind and unbind hooks ───────────────────────────────────

URL = "https://agent.example/run?token=s3cr3t"
OTHER_URL = "https://agent.example/v2/run"


@pytest.fixture
def admission_on(hermetic_settings, monkeypatch):
    monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
    return hermetic_settings


@pytest.fixture
def fresh_bindings():
    """The binding store is a process singleton too; the reconcile tests write to it."""
    from app.services.binding_store import close_binding_store

    asyncio.run(close_binding_store())
    yield
    asyncio.run(close_binding_store())


def _row(agent_id: str = AGENT):
    return asyncio.run(admission.get_admission_store().get(agent_id))


def test_hooks_do_nothing_while_the_flag_is_off(hermetic_settings):
    asyncio.run(admission.on_bound(AGENT, URL))
    asyncio.run(admission.on_unbound(AGENT))

    # Not even the store was built: flag off means no admission I/O at all.
    assert admission._store is None
    assert admission.state_of(AGENT) == "registered"


def test_a_first_bind_creates_a_bound_row(admission_on):
    asyncio.run(admission.on_bound(AGENT, URL))

    row = _row()
    assert row.state == "bound"
    # The URL is never stored, nor its hash until a probe proves it.
    assert row.endpoint_sha256 is None


def test_a_bind_moves_a_registered_row_to_bound(admission_on):
    asyncio.run(admission.get_admission_store().ensure(AGENT, "registered", 1.0))

    asyncio.run(admission.on_bound(AGENT, URL))

    assert _row().state == "bound"


@pytest.mark.parametrize("state", ["canary", "admitted"])
def test_a_rebind_to_a_different_url_takes_the_admission_back_to_bound(admission_on, state):
    async def seed():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "probing", 1.0)
        await store.transition(AGENT, "probing", "canary", now=2.0, endpoint_sha256=admission.endpoint_digest(URL))
        if state == "admitted":
            await store.transition(AGENT, "canary", "admitted", now=3.0)

    asyncio.run(seed())
    asyncio.run(admission.on_bound(AGENT, OTHER_URL))

    row = _row()
    assert row.state == "bound"
    assert [r["code"] for r in row.reasons] == ["endpoint_changed"]


def test_a_rebind_to_the_same_url_keeps_the_admission(admission_on):
    async def seed():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "probing", 1.0)
        await store.transition(AGENT, "probing", "canary", now=2.0, endpoint_sha256=admission.endpoint_digest(URL))

    asyncio.run(seed())
    asyncio.run(admission.on_bound(AGENT, URL))

    assert _row().state == "canary"


def test_a_rebind_does_not_lift_a_demotion(admission_on):
    async def seed():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "probing", 1.0)
        await store.transition(AGENT, "probing", "demoted", now=5.0)

    asyncio.run(seed())
    asyncio.run(admission.on_bound(AGENT, OTHER_URL))

    row = _row()
    assert (row.state, row.last_demoted_at) == ("demoted", 5.0)


def test_an_unbind_returns_the_agent_to_registered_and_keeps_last_demoted_at(admission_on):
    async def seed():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "probing", 1.0)
        await store.transition(AGENT, "probing", "demoted", now=5.0)

    asyncio.run(seed())
    asyncio.run(admission.on_unbound(AGENT))
    asyncio.run(admission.on_bound(AGENT, URL))

    row = _row()
    assert row.state == "bound"
    # Unbind-and-rebind cannot skip the 24 h cooldown S2-11 keys on this.
    assert row.last_demoted_at == 5.0


def test_an_unbind_of_an_agent_with_no_row_writes_nothing(admission_on):
    asyncio.run(admission.on_unbound(AGENT))

    assert _row() is None


class _BrokenStore(InMemoryAdmissionStore):
    async def get(self, agent_id):
        raise StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError())


def test_a_hook_failure_is_swallowed_logged_and_fails_safe(admission_on, monkeypatch, caplog):
    # The binding is already stored when the hook runs, so an admission outage
    # must never turn a successful bind into a 503 — and it must not leave the
    # mirror claiming a routable state either.
    admission._set_mirror(AGENT, "canary", 1.0, admission.endpoint_digest(URL))
    monkeypatch.setattr(admission, "_store", _BrokenStore())

    with caplog.at_level("WARNING", logger="app.services.admission"):
        asyncio.run(admission.on_bound(AGENT, OTHER_URL))

    assert admission.state_of(AGENT) == "bound"
    assert not admission.routable_state(AGENT)
    lines = [r.getMessage() for r in caplog.records if "admission hook failed" in r.getMessage()]
    assert lines == [f"admission hook failed: agent_id={AGENT} op=bind error=StoreUnavailable"]
    assert "agent.example" not in caplog.text


# ── the in-process mirror (R-06) ────────────────────────────────


@pytest.mark.parametrize(("bound", "expected"), [(True, "bound"), (False, "registered"), (None, "registered")])
def test_an_agent_with_no_row_reads_from_the_binding_set(monkeypatch, bound, expected):
    from app.services import binding_registry

    monkeypatch.setattr(binding_registry, "is_bound", lambda _id: bound)

    assert admission.state_of(AGENT) == expected
    # Not loaded or not bound is never routable: unknown fails closed.
    assert admission.routable_state(AGENT) is False


@pytest.mark.parametrize("state", admission.ADMISSION_STATES)
def test_only_canary_and_admitted_are_routable(state):
    admission._set_mirror(AGENT, state, 1e12, None)

    assert admission.state_of(AGENT) == state
    assert admission.routable_state(AGENT) is (state in {"canary", "admitted"})


def test_a_stale_probing_row_reads_as_bound(monkeypatch):
    # A process that died mid-probe left `probing` behind; past 120 s it is
    # read as `bound` so the agent can be probed again.
    admission._set_mirror(AGENT, "probing", 1_000.0, None)
    monkeypatch.setattr(admission.time, "time", lambda: 1_000.0 + admission.STALE_PROBING_SECONDS + 1)

    assert admission.state_of(AGENT) == "bound"


def test_the_hooks_keep_the_mirror_in_step(admission_on):
    asyncio.run(admission.on_bound(AGENT, URL))
    assert admission.state_of(AGENT) == "bound"

    asyncio.run(admission.on_unbound(AGENT))
    assert admission.state_of(AGENT) == "registered"


def test_load_mirror_reads_every_row_in_one_select(admission_on):
    async def seed():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "bound", 1.0)
        await store.ensure(OTHER, "probing", 2.0)
        await store.transition(OTHER, "probing", "demoted", now=3.0)

    asyncio.run(seed())
    admission._mirror.clear()

    assert asyncio.run(admission.load_mirror()) is True
    assert admission.mirror_loaded()
    assert (admission.state_of(AGENT), admission.state_of(OTHER)) == ("bound", "demoted")
    assert admission.counts() == {"bound": 1, "demoted": 1}


def test_load_mirror_takes_back_an_admission_whose_endpoint_changed_while_off(admission_on, fresh_bindings):
    # D-10: the flag was off while the operator rebound, so no hook ran. The
    # load compares what the canary proved with what is bound now.
    from app.services.binding_store import get_binding_store

    async def seed():
        store = admission.get_admission_store()
        await store.ensure(AGENT, "probing", 1.0)
        await store.transition(AGENT, "probing", "canary", now=2.0, endpoint_sha256=admission.endpoint_digest(URL))
        await store.ensure(OTHER, "probing", 1.0)
        await store.transition(OTHER, "probing", "canary", now=2.0, endpoint_sha256=admission.endpoint_digest(URL))
        await get_binding_store().put(AGENT, OTHER_URL, "GOWNER")
        await get_binding_store().put(OTHER, URL, "GOWNER")

    asyncio.run(seed())
    asyncio.run(admission.load_mirror())

    assert admission.state_of(AGENT) == "bound"
    assert admission.state_of(OTHER) == "canary"
    assert _row(AGENT).state == "bound"


def test_a_failed_mirror_load_is_retried_lazily_never_on_a_timer(admission_on, monkeypatch, fresh_bindings):
    from app.services.binding_store import get_binding_store

    calls: list[int] = []

    async def flaky() -> list[admission.MirrorRow]:
        calls.append(1)
        if len(calls) == 1:
            raise StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError())
        return [admission.MirrorRow(AGENT, "canary", 1.0, admission.endpoint_digest(URL))]

    store = InMemoryAdmissionStore()
    monkeypatch.setattr(store, "mirror_rows", flaky)
    monkeypatch.setattr(admission, "_store", store)

    async def scenario():
        await get_binding_store().put(AGENT, URL, "GOWNER")
        assert await admission.load_mirror() is False
        assert not admission.mirror_loaded()
        # Nothing retries by itself...
        await asyncio.sleep(0)
        assert len(calls) == 1
        # ...until a request asks, past the retry spacing.
        monkeypatch.setattr(admission, "MIRROR_RETRY_SECONDS", 0.0)
        admission.ensure_mirror_loaded()
        await asyncio.gather(*admission._mirror_tasks)

    asyncio.run(scenario())

    assert len(calls) == 2
    assert admission.mirror_loaded()
    assert admission.state_of(AGENT) == "canary"


def test_ensure_mirror_loaded_does_nothing_while_the_flag_is_off(hermetic_settings):
    async def scenario():
        admission.ensure_mirror_loaded()
        return set(admission._mirror_tasks)

    assert asyncio.run(scenario()) == set()
    assert admission._store is None


# ── on_probe_done: the listener registry S2-12 and S2-23 hook into ─


def test_on_probe_done_registration_is_idempotent_for_the_same_callable():
    seen: list[tuple[str, bool, float]] = []

    def listener(agent_id: str, ok: bool, at: float) -> None:
        seen.append((agent_id, ok, at))

    admission.on_probe_done(listener)
    admission.on_probe_done(listener)
    admission._notify_probe_done(AGENT, True, 5.0)

    assert seen == [(AGENT, True, 5.0)]


def test_a_raising_listener_is_logged_and_the_others_still_run(caplog):
    seen: list[str] = []

    def broken(agent_id: str, ok: bool, at: float) -> None:
        raise RuntimeError("listener bug")

    admission.on_probe_done(broken)
    admission.on_probe_done(lambda agent_id, ok, at: seen.append(agent_id))

    with caplog.at_level("ERROR", logger="app.services.admission"):
        admission._notify_probe_done(AGENT, False, 5.0)

    assert seen == [AGENT]
    assert "probe listener failed" in caplog.text


def test_clear_probe_listeners_empties_the_registry():
    seen: list[str] = []
    admission.on_probe_done(lambda agent_id, ok, at: seen.append(agent_id))

    admission.clear_probe_listeners()
    admission._notify_probe_done(AGENT, True, 5.0)

    assert seen == []


def test_nothing_registers_a_listener_at_import():
    # Registration belongs in the app's lifespan. Checked in a fresh
    # interpreter that imports the whole app, so a module that registered at
    # import anywhere in it would show here (and reloading this module in the
    # suite would swap its classes out from under every other test).
    import os
    import subprocess
    import sys

    code = "import app.main; from app.services import admission; print(len(admission._listeners))"
    env = {**os.environ, "OPENAI_API_KEY": "sk-test"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)

    assert out.stdout.strip().splitlines()[-1] == "0"


# ── S2-11: one decompose's read, and the settled-jobs counter ───


def test_get_many_reads_the_rows_that_exist_in_one_call(make_store):
    async def body(store: AdmissionStore):
        await store.ensure("agt_many1", "canary", 1.0)
        await store.ensure("agt_many2", "admitted", 2.0)
        return (
            await store.get_many(["agt_many1", "agt_many2", "agt_missing", "agt_many1"]),
            await store.get_many([]),
        )

    rows, empty = _run(make_store, body)

    assert sorted(rows) == ["agt_many1", "agt_many2"]
    assert (rows["agt_many1"].state, rows["agt_many2"].state) == ("canary", "admitted")
    assert empty == {}


def test_settled_jobs_are_written_for_a_canary_row_only_when_they_change(make_store):
    async def body(store: AdmissionStore):
        await store.ensure(AGENT, "bound", 1.0)
        await store.transition(AGENT, "bound", "probing", now=2.0)
        await store.transition(AGENT, "probing", "canary", now=3.0)
        await store.ensure("agt_adm_done", "admitted", 1.0)
        writes = [
            await store.set_settled_jobs(AGENT, 2, now=4.0),
            await store.set_settled_jobs(AGENT, 2, now=5.0),
            await store.set_settled_jobs(AGENT, 3, now=6.0),
            await store.set_settled_jobs("agt_adm_done", 1, now=7.0),
            await store.set_settled_jobs("agt_missing", 1, now=8.0),
        ]
        return writes, await store.get(AGENT), await store.get("agt_adm_done")

    writes, canary, admitted = _run(make_store, body)

    assert writes == [True, False, True, False, False]
    assert (canary.settled_jobs, canary.updated_at) == (3, 6.0)
    assert admitted.settled_jobs == 0
