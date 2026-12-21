"""Verified role-card manifests, stored, and the sync mirror planning reads (S2-23).

A manifest reaches this store only after `agent_manifest.verify_manifest`
accepted it. The store keeps one per agent, the NEWEST by `issued_at`: an
older one arriving later (a replay, or a stale copy) changes nothing, and the
same one arriving again is a no-op that still counts as stored. Postgres when
DATABASE_URL is set, else memory for the life of the process.

Planning is synchronous and never awaits a store, so it reads the MIRROR: a
dict of every stored manifest's signer, expiry and cards, loaded with one
SELECT at boot (`load_mirror`, never on a timer) and updated on every write
this process makes. A load that failed is retried lazily from the read path,
at most every MIRROR_RETRY_SECONDS. With no database there is nothing to load:
every manifest this process holds was written through `save`.

`declared_roles(agent_id, owner)` is the read: the cards of an unexpired
manifest whose signer is the agent's owner NOW, else nothing. So a manifest
stops counting the moment it expires or the agent changes hands, and the row
stays for audit. The module holds plain data only and imports nothing from
`agents.roles` or `agent_manifest`, so `roles.roles_for` can read it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Protocol

from ..config import settings
from .pg_schema import create_schema
from .store_errors import outage_boundary

logger = logging.getLogger(__name__)

STORE_NAME = "agent manifest"

ManifestSource = Literal["upload", "well_known"]

# In-memory retention. Every row needs the agent's on-chain owner's signature,
# so the rows are bounded by real registered agents; the cap only bounds a
# DATABASE_URL-less process, binding_store's 500 again.
MEMORY_MAX_AGENTS = 500

# One connection is enough: a boot SELECT and an owner's occasional upload.
_POOL_MIN_SIZE = 0
_POOL_MAX_SIZE = 1
_POOL_CONNECT_TIMEOUT = 10.0
_POOL_COMMAND_TIMEOUT = 10.0

# `well_known` is kept in the CHECK for the fetch S2-42 adds, so that change
# needs no migration.
_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS agent_manifests (
    agent_id    TEXT PRIMARY KEY,
    manifest    JSONB NOT NULL,
    signer      TEXT NOT NULL,
    issued_at   BIGINT NOT NULL,
    expires_at  BIGINT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('upload', 'well_known')),
    sha256      TEXT NOT NULL,
    verified_at DOUBLE PRECISION NOT NULL
)
"""

_COLUMNS = "agent_id, manifest, signer, issued_at, expires_at, source, sha256, verified_at"

# Newest wins: a row is replaced only by a later `issued_at`, or rewritten by
# the very same manifest. RETURNING says which happened: no row back is stale.
_UPSERT_SQL = f"""
INSERT INTO agent_manifests AS m ({_COLUMNS})
VALUES ($1, $2::jsonb, $3, $4, $5, $6, $7, $8)
ON CONFLICT (agent_id) DO UPDATE SET
    manifest = EXCLUDED.manifest, signer = EXCLUDED.signer, issued_at = EXCLUDED.issued_at,
    expires_at = EXCLUDED.expires_at, source = EXCLUDED.source, sha256 = EXCLUDED.sha256,
    verified_at = EXCLUDED.verified_at
WHERE m.issued_at < EXCLUDED.issued_at OR (m.issued_at = EXCLUDED.issued_at AND m.sha256 = EXCLUDED.sha256)
RETURNING agent_id
"""

_SELECT_SQL = f"SELECT {_COLUMNS} FROM agent_manifests WHERE agent_id = $1"
_ALL_SQL = f"SELECT {_COLUMNS} FROM agent_manifests"


class DeclaredRole(NamedTuple):
    """One role a manifest declares, with the operator's card for it."""

    role: str
    does: str
    reads: str
    hands_on: str
    use_when: str


@dataclass(frozen=True)
class StoredManifest:
    agent_id: str
    # The document as its owner signed it.
    document: dict[str, Any]
    signer: str
    issued_at: int
    expires_at: int
    source: ManifestSource
    sha256: str
    verified_at: float

    @property
    def roles(self) -> tuple[DeclaredRole, ...]:
        return tuple(
            DeclaredRole(c["role"], c["does"], c["reads"], c["hands_on"], c["use_when"]) for c in self.document["roles"]
        )


class ManifestStore(Protocol):
    async def put(self, manifest: StoredManifest) -> bool:
        """Store `manifest` unless a newer one is stored; True when it is stored now."""
        ...

    async def get(self, agent_id: str) -> StoredManifest | None: ...

    async def all(self) -> list[StoredManifest]: ...

    async def close(self) -> None: ...


def _newer(candidate: StoredManifest, stored: StoredManifest | None) -> bool:
    """The upsert's WHERE, for the in-memory store."""
    if stored is None or stored.issued_at < candidate.issued_at:
        return True
    return stored.issued_at == candidate.issued_at and stored.sha256 == candidate.sha256


class InMemoryManifestStore:
    """Manifests for the life of the process — the DATABASE_URL-less default, bounded.

    At the cap, the agent least recently written is evicted, from the mirror
    too, and logged at WARNING.
    """

    def __init__(self, max_agents: int = MEMORY_MAX_AGENTS) -> None:
        self._max_agents = max_agents
        self._rows: OrderedDict[str, StoredManifest] = OrderedDict()

    async def put(self, manifest: StoredManifest) -> bool:
        if not _newer(manifest, self._rows.get(manifest.agent_id)):
            return False
        self._rows.pop(manifest.agent_id, None)
        if len(self._rows) >= self._max_agents:
            victim, _ = self._rows.popitem(last=False)
            _mirror.pop(victim, None)
            logger.warning(
                "evicted in-memory manifest at cap: agent_id=%s cap=%d (set DATABASE_URL to keep manifests durably)",
                victim,
                self._max_agents,
            )
        self._rows[manifest.agent_id] = manifest
        return True

    async def get(self, agent_id: str) -> StoredManifest | None:
        return self._rows.get(agent_id)

    async def all(self) -> list[StoredManifest]:
        return list(self._rows.values())

    async def close(self) -> None:
        self._rows.clear()


def _import_asyncpg() -> Any:
    """The driver at first Postgres use, never at import (binding_store's reasoning)."""
    try:
        import asyncpg
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "DATABASE_URL is set but asyncpg is not installed, so agent manifests cannot be stored durably. "
            "Install it (`pip install -r requirements.txt`) or clear DATABASE_URL."
        ) from exc
    return asyncpg


def _loads(value: Any) -> Any:
    """asyncpg hands JSONB back as text unless a codec is set; this store sets none."""
    return json.loads(value) if isinstance(value, str) else value


class PostgresManifestStore:
    """agent_manifests in Postgres. Pool and DDL created lazily."""

    def __init__(self, dsn: str, *, pool: Any | None = None) -> None:
        self._dsn = dsn
        self._pool: Any | None = pool
        self._ready = False
        self._lock = asyncio.Lock()

    async def _ready_pool(self) -> Any:
        if self._ready and self._pool is not None:
            return self._pool
        async with self._lock:
            if self._pool is None:
                asyncpg = _import_asyncpg()
                self._pool = await asyncpg.create_pool(
                    dsn=self._dsn,
                    min_size=_POOL_MIN_SIZE,
                    max_size=_POOL_MAX_SIZE,
                    timeout=_POOL_CONNECT_TIMEOUT,
                    command_timeout=_POOL_COMMAND_TIMEOUT,
                    # Connections idle a minute are closed, so a quiet process
                    # holds nothing a suspended Neon compute would keep alive for.
                    max_inactive_connection_lifetime=60.0,
                )
            if not self._ready:
                await create_schema(self._pool, "manifests", _CREATE_SQL, timeout=_POOL_COMMAND_TIMEOUT)
                self._ready = True
        return self._pool

    @staticmethod
    def _to_manifest(row: Any) -> StoredManifest:
        return StoredManifest(
            agent_id=row["agent_id"],
            document=_loads(row["manifest"]),
            signer=row["signer"],
            issued_at=int(row["issued_at"]),
            expires_at=int(row["expires_at"]),
            source=row["source"],
            sha256=row["sha256"],
            verified_at=float(row["verified_at"]),
        )

    @outage_boundary(STORE_NAME)
    async def put(self, manifest: StoredManifest) -> bool:
        pool = await self._ready_pool()
        row = await pool.fetchrow(
            _UPSERT_SQL,
            manifest.agent_id,
            json.dumps(manifest.document, ensure_ascii=False, separators=(",", ":")),
            manifest.signer,
            manifest.issued_at,
            manifest.expires_at,
            manifest.source,
            manifest.sha256,
            manifest.verified_at,
        )
        return row is not None

    @outage_boundary(STORE_NAME)
    async def get(self, agent_id: str) -> StoredManifest | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_SQL, agent_id)
        return None if row is None else self._to_manifest(row)

    @outage_boundary(STORE_NAME)
    async def all(self) -> list[StoredManifest]:
        pool = await self._ready_pool()
        return [self._to_manifest(row) for row in await pool.fetch(_ALL_SQL)]

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        self._ready = False
        if pool is not None:
            await pool.close()


# The process-wide store: an explicit singleton, never lru_cache, so a
# DATABASE_URL set after import is read (binding_store's reasoning).
_store: ManifestStore | None = None


def get_manifest_store() -> ManifestStore:
    """The process's manifest store, built on first use from `database_url`."""
    global _store
    if _store is None:
        dsn = settings.database_url.strip()
        if dsn:
            _store = PostgresManifestStore(dsn)
            logger.info("manifest store: postgres (DATABASE_URL is set)")
        else:
            _store = InMemoryManifestStore()
            logger.info("manifest store: in-memory (DATABASE_URL is unset) — manifests are LOST on restart")
    return _store


async def close_manifest_store() -> None:
    """Release the store at lifespan shutdown; safe to call twice. Clears the singleton too."""
    global _store
    store, _store = _store, None
    if store is not None:
        await store.close()


# ── the mirror ─────────────────────────────────────────────────


class MirrorEntry(NamedTuple):
    signer: str
    expires_at: int
    roles: tuple[DeclaredRole, ...]


# The least time between two lazy load attempts after a failure.
MIRROR_RETRY_SECONDS = 30.0

_mirror: dict[str, MirrorEntry] = {}
_mirror_loaded = False
_mirror_last_attempt = -math.inf
_mirror_tasks: set[asyncio.Task[bool]] = set()


def _remember(manifest: StoredManifest) -> None:
    _mirror[manifest.agent_id] = MirrorEntry(manifest.signer, manifest.expires_at, manifest.roles)


async def save(manifest: StoredManifest) -> bool:
    """Store `manifest` and mirror it; False when a newer one is stored (nothing changes)."""
    stored = await get_manifest_store().put(manifest)
    if stored:
        _remember(manifest)
    return stored


async def load_mirror() -> bool:
    """Read every stored manifest into the mirror. True when loaded; never raises.

    An entry a write made while this read was in flight is newer than the
    row read, so it is kept.
    """
    global _mirror_loaded, _mirror_last_attempt
    _mirror_last_attempt = time.monotonic()
    try:
        rows = await get_manifest_store().all()
    except Exception as exc:
        logger.warning(
            "manifest mirror did not load (%s) — outside agents are placed by their skills until the next "
            "decompose retries it",
            type(exc).__name__,
        )
        return False
    for row in rows:
        _mirror.setdefault(row.agent_id, MirrorEntry(row.signer, row.expires_at, row.roles))
    _mirror_loaded = True
    logger.info("manifest mirror loaded: %d manifest(s)", len(rows))
    return True


def ensure_mirror_loaded() -> None:
    """Start a mirror load if one is owed: not loaded, none in flight, spacing passed.

    Called from the read path; it never waits, and outside a running event
    loop it does nothing. With no database the mirror is whole by
    construction (every manifest went through `save`), so it is marked loaded.
    """
    global _mirror_loaded
    if _mirror_loaded or any(not t.done() for t in _mirror_tasks):
        return
    if not settings.database_url.strip():
        _mirror_loaded = True
        return
    if time.monotonic() - _mirror_last_attempt < MIRROR_RETRY_SECONDS:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(load_mirror(), name="manifest-mirror-load")
    _mirror_tasks.add(task)
    task.add_done_callback(_mirror_tasks.discard)


def declared_roles(agent_id: str, owner: str | None, *, now: float | None = None) -> tuple[DeclaredRole, ...]:
    """The roles and cards `agent_id`'s manifest declares, when it counts now; else ().

    It counts while it is unexpired and its signer is `owner`, the owner the
    registry names now: an agent that changed hands loses its manifest at
    once, and the new owner signs their own. Never touches a database.
    """
    ensure_mirror_loaded()
    entry = _mirror.get(agent_id)
    if entry is None or owner is None or entry.signer != owner:
        return ()
    if entry.expires_at <= (time.time() if now is None else now):
        return ()
    return entry.roles


def reset_all() -> None:
    """Forget the store and the mirror; tests only (conftest `fresh_manifests`)."""
    global _store, _mirror_loaded, _mirror_last_attempt
    _store = None
    _mirror.clear()
    _mirror_loaded = False
    _mirror_last_attempt = -math.inf
    _mirror_tasks.clear()
