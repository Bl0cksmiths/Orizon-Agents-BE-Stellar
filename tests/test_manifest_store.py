"""The manifest store and its mirror (S2-23).

The store keeps one manifest per agent, the newest by `issued_at`; a replay of
an older one changes nothing. Every behaviour runs against the in-memory store
and against the Postgres one on a real Postgres 16 (`pg_dsn`), whose
newest-wins rule lives in the upsert's SQL.

The mirror is what planning reads: synchronous, loaded once at boot and
updated by every write, and it only counts a manifest that is unexpired and
signed by the agent's owner now.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app.services import manifest_store
from app.services.manifest_store import (
    DeclaredRole,
    InMemoryManifestStore,
    ManifestStore,
    PostgresManifestStore,
    StoredManifest,
    declared_roles,
)
from app.services.store_errors import StoreUnavailable

AGENT = "op_copy_ace"
OWNER = "GOWNER"
NEW_OWNER = "GNEWOWNER"
NOW = 1_766_400_000
DAY = 86_400


def _manifest(
    *, issued_at: int = NOW, expires_at: int = NOW + 90 * DAY, roles: tuple[str, ...] = ("copy",), sha: str = "a"
) -> StoredManifest:
    cards = [
        {"role": r, "does": f"does {r}", "reads": "the request", "hands_on": "text", "use_when": "asked"} for r in roles
    ]
    return StoredManifest(
        agent_id=AGENT,
        document={
            "schema": "orizon-agent-manifest/v1",
            "agent_id": AGENT,
            "network": "testnet",
            "issued_at": issued_at,
            "expires_at": expires_at,
            "roles": cards,
            "signer": OWNER,
            "signature": "c2ln",
        },
        signer=OWNER,
        issued_at=issued_at,
        expires_at=expires_at,
        source="upload",
        sha256=sha * 64,
        verified_at=float(issued_at + 5),
    )


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def make_store(request: pytest.FixtureRequest) -> Callable[[], ManifestStore]:
    """A factory for a fresh store of either kind; the Postgres one in a schema of its own."""
    if request.param == "memory":
        return InMemoryManifestStore
    dsn = request.getfixturevalue("pg_dsn")
    return lambda: PostgresManifestStore(dsn)


def _run(make: Callable[[], ManifestStore], body: Callable[[ManifestStore], Awaitable[Any]]) -> Any:
    async def once() -> Any:
        store = make()
        try:
            return await body(store)
        finally:
            await store.close()

    return asyncio.run(once())


# ── the store ──────────────────────────────────────────────────


def test_a_stored_manifest_reads_back_as_signed(make_store):
    first = _manifest(roles=("copy", "translate"))

    async def body(store: ManifestStore):
        return await store.put(first), await store.get(AGENT), await store.all()

    stored, read, everything = _run(make_store, body)

    assert stored is True
    assert read == first
    assert read.roles == (
        DeclaredRole("copy", "does copy", "the request", "text", "asked"),
        DeclaredRole("translate", "does translate", "the request", "text", "asked"),
    )
    assert everything == [first]


def test_the_newest_manifest_wins(make_store):
    async def body(store: ManifestStore):
        await store.put(_manifest(issued_at=NOW, sha="a"))
        replaced = await store.put(_manifest(issued_at=NOW + 10, roles=("translate",), sha="b"))
        return replaced, await store.get(AGENT)

    replaced, read = _run(make_store, body)

    assert replaced is True
    assert read.issued_at == NOW + 10
    assert [r.role for r in read.roles] == ["translate"]


def test_a_replayed_older_manifest_changes_nothing(make_store):
    newer = _manifest(issued_at=NOW + 10, sha="b")

    async def body(store: ManifestStore):
        await store.put(newer)
        older = await store.put(_manifest(issued_at=NOW, sha="a"))
        rival = await store.put(_manifest(issued_at=NOW + 10, roles=("ads",), sha="c"))
        return older, rival, await store.get(AGENT)

    older, rival, read = _run(make_store, body)

    assert older is False
    # Same issued_at, different bytes: which one did the owner mean? The first stays.
    assert rival is False
    assert read == newer


def test_the_same_manifest_again_is_stored(make_store):
    same = _manifest()

    async def body(store: ManifestStore):
        return await store.put(same), await store.put(same)

    assert _run(make_store, body) == (True, True)


def test_the_memory_store_is_bounded():
    store = InMemoryManifestStore(max_agents=2)

    async def body() -> list[str]:
        for agent_id in ("op_a", "op_b", "op_c"):
            m = _manifest()
            await store.put(StoredManifest(**{**m.__dict__, "agent_id": agent_id}))
        return [m.agent_id for m in await store.all()]

    assert asyncio.run(body()) == ["op_b", "op_c"]


def test_an_unreachable_database_is_store_unavailable():
    store = PostgresManifestStore("postgresql://nobody@127.0.0.1:1/none")

    with pytest.raises(StoreUnavailable) as info:
        _run(lambda: store, lambda s: s.get(AGENT))

    assert info.value.store == manifest_store.STORE_NAME


def test_get_manifest_store_picks_by_database(hermetic_settings, monkeypatch):
    monkeypatch.setattr(hermetic_settings, "database_url", "")
    assert isinstance(manifest_store.get_manifest_store(), InMemoryManifestStore)
    asyncio.run(manifest_store.close_manifest_store())

    monkeypatch.setattr(hermetic_settings, "database_url", "postgresql://u@db.example/orizon")
    assert isinstance(manifest_store.get_manifest_store(), PostgresManifestStore)
    asyncio.run(manifest_store.close_manifest_store())
    assert manifest_store._store is None


# ── the mirror ─────────────────────────────────────────────────


def _save(m: StoredManifest) -> bool:
    return asyncio.run(manifest_store.save(m))


def test_the_mirror_follows_writes() -> None:
    assert declared_roles(AGENT, OWNER, now=NOW) == ()

    assert _save(_manifest(roles=("copy",), sha="a")) is True
    assert [r.role for r in declared_roles(AGENT, OWNER, now=NOW)] == ["copy"]

    assert _save(_manifest(issued_at=NOW + 10, roles=("translate",), sha="b")) is True
    assert [r.role for r in declared_roles(AGENT, OWNER, now=NOW + 20)] == ["translate"]

    # A stale write leaves the mirror as it was.
    assert _save(_manifest(issued_at=NOW, roles=("ads",), sha="c")) is False
    assert [r.role for r in declared_roles(AGENT, OWNER, now=NOW + 20)] == ["translate"]


def test_an_expired_manifest_declares_nothing() -> None:
    _save(_manifest(expires_at=NOW + DAY))

    assert declared_roles(AGENT, OWNER, now=NOW + DAY - 1)
    assert declared_roles(AGENT, OWNER, now=NOW + DAY) == ()


def test_an_agent_that_changed_hands_loses_its_manifest() -> None:
    _save(_manifest())

    assert declared_roles(AGENT, NEW_OWNER, now=NOW) == ()
    assert declared_roles(AGENT, None, now=NOW) == ()
    # The row is kept for audit.
    assert asyncio.run(manifest_store.get_manifest_store().get(AGENT)) is not None


def test_without_a_database_the_mirror_needs_no_load() -> None:
    assert manifest_store._mirror_loaded is False

    declared_roles(AGENT, OWNER, now=NOW)

    assert manifest_store._mirror_loaded is True
    assert manifest_store._mirror_tasks == set()


def test_the_boot_load_fills_the_mirror_and_keeps_newer_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = InMemoryManifestStore()
    monkeypatch.setattr(manifest_store, "_store", stored)
    asyncio.run(stored.put(_manifest(roles=("copy",), sha="a")))
    asyncio.run(stored.put(StoredManifest(**{**_manifest().__dict__, "agent_id": "op_other"})))
    # A write this process made while the boot read was in flight is newer.
    manifest_store._remember(_manifest(issued_at=NOW + 10, roles=("ads",), sha="b"))

    assert asyncio.run(manifest_store.load_mirror()) is True

    assert manifest_store._mirror_loaded is True
    assert [r.role for r in declared_roles(AGENT, OWNER, now=NOW + 20)] == ["ads"]
    assert [r.role for r in declared_roles("op_other", OWNER, now=NOW)] == ["copy"]


def test_a_failed_load_is_retried_lazily_and_spaced(monkeypatch: pytest.MonkeyPatch, hermetic_settings) -> None:
    monkeypatch.setattr(hermetic_settings, "database_url", "postgresql://u@db.example/orizon")
    loads: list[str] = []

    class _Down(InMemoryManifestStore):
        async def all(self) -> list[StoredManifest]:
            loads.append("load")
            raise StoreUnavailable(manifest_store.STORE_NAME)

    monkeypatch.setattr(manifest_store, "_store", _Down())

    async def body() -> None:
        assert await manifest_store.load_mirror() is False
        # Within the spacing: no second read, whatever the read path asks.
        declared_roles(AGENT, OWNER, now=NOW)
        await asyncio.sleep(0)
        monkeypatch.setattr(manifest_store, "_mirror_last_attempt", -manifest_store.MIRROR_RETRY_SECONDS)
        declared_roles(AGENT, OWNER, now=NOW)
        declared_roles(AGENT, OWNER, now=NOW)  # one load in flight at a time
        await asyncio.gather(*manifest_store._mirror_tasks)

    asyncio.run(body())

    assert loads == ["load", "load"]
    assert manifest_store._mirror_loaded is False


def test_outside_a_running_loop_the_read_never_loads(monkeypatch: pytest.MonkeyPatch, hermetic_settings) -> None:
    monkeypatch.setattr(hermetic_settings, "database_url", "postgresql://u@db.example/orizon")

    assert declared_roles(AGENT, OWNER, now=NOW) == ()
    assert manifest_store._mirror_tasks == set()


# ── boot and shutdown ──────────────────────────────────────────


def test_boot_loads_the_mirror_and_shutdown_closes_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    stored = InMemoryManifestStore()
    asyncio.run(stored.put(_manifest()))
    closed: list[bool] = []

    async def close() -> None:
        closed.append(True)

    monkeypatch.setattr(stored, "close", close)
    monkeypatch.setattr(manifest_store, "_store", stored)

    with TestClient(app):
        for _ in range(100):
            if manifest_store._mirror_loaded:
                break
            time.sleep(0.01)
        assert manifest_store._mirror_loaded is True
        assert [r.role for r in declared_roles(AGENT, OWNER, now=NOW)] == ["copy"]

    assert closed == [True]
    assert manifest_store._store is None
