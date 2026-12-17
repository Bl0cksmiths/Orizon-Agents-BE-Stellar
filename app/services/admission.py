"""The admission gate (S2-10, ADR 0018): is this external agent safe to put in a buyer's plan?

Before an outside agent is given buyer work, the platform sends it a signed
test dispatch, checks it answers in the documented shape, in time and within
size, and checks that the agent's own web domain names the agent's owner
wallet in its SEP-1 `stellar.toml`. Every run is stored, and the agent moves
through the CANON §7 state machine:

    registered → bound → probing → canary → admitted, and → demoted

Passing the gate puts an agent in `canary`. Nothing routes on it this week:
`PLANNER_ROUTE_EXTERNAL` still decides whether any external agent is planned,
and S2-24 makes canary/admitted agents routable in Week 2.

This module holds the two durable tables and their stores. The state is
ADDITIVE: no row here ever deletes, delists or resets a registered agent, and
the public listing never reads it.

Storage follows the binding store's shape (app/services/binding_store.py), and
for its reasons: a Protocol, a Postgres store when DATABASE_URL is set and a
bounded in-memory one when it is not, the driver imported lazily, the pool and
the DDL created on first use, and every Postgres method behind
`outage_boundary` so an unreachable database answers 503 `store_unavailable`
rather than 500. Nothing here is touched while ADMISSION_ENABLED is off.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Literal, NamedTuple, Protocol

from ..config import settings
from .pg_schema import create_schema
from .store_errors import outage_boundary

logger = logging.getLogger(__name__)

AdmissionState = Literal["registered", "bound", "probing", "canary", "admitted", "demoted"]
ADMISSION_STATES: tuple[AdmissionState, ...] = ("registered", "bound", "probing", "canary", "admitted", "demoted")
Transport = Literal["push", "pull"]

# How this store is named when its database cannot be reached — the 503's
# message, and `with_store_outage`'s description on the routes.
STORE_NAME = "admission record"

# In-memory retention, sized like binding_store's 500: an agent with a row is
# one that was bound or probed, so 500 is far above anything one process sees.
MEMORY_MAX_AGENTS = 500
MEMORY_MAX_PROBES_PER_AGENT = 20

# Postgres keeps the newest 50 probes per agent. A probe row is ~1.5 KB of
# JSON, and only agents somebody probes have any, so this bounds the table at
# tens of kilobytes per agent however often an operator retries.
PROBES_KEPT_PER_AGENT = 50

# Pool sizing, on binding_store's reasoning: min_size=0 so an idle instance (and
# a suspended Neon compute) holds no connection, and a small max because the
# whole service shares one connection budget. Admission is low traffic — a
# probe is a handful of statements — so 2 is enough; the stores total 18.
_POOL_MIN_SIZE = 0
_POOL_MAX_SIZE = 2
_POOL_CONNECT_TIMEOUT = 10.0
_POOL_COMMAND_TIMEOUT = 10.0

# Created on first use, idempotently, under the `orizon.schema.admission`
# advisory lock (pg_schema.create_schema), so a deploy overlap's two instances
# cannot race each other's CREATE.
#
# Two columns depart from CANON §4, both ruled in OD-B10 and recorded in ADR
# 0018: `endpoint_sha256` (a rebind to a different URL must not keep the
# admission the old URL earned, F-035) and `last_demoted_at` (the 24 h
# cooldown after a demotion survives unbind and rebind). `canary_*` and
# `settled_jobs` are written by S2-11.
_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS agent_admission (
    agent_id            TEXT PRIMARY KEY,
    state               TEXT NOT NULL
        CHECK (state IN ('registered','bound','probing','canary','admitted','demoted')),
    since               DOUBLE PRECISION NOT NULL,
    last_probe_at       DOUBLE PRECISION,
    last_probe_ok       BOOLEAN,
    reasons             JSONB NOT NULL DEFAULT '[]'::jsonb,
    canary_steps_today  INT NOT NULL DEFAULT 0,
    canary_day          DATE,
    settled_jobs        INT NOT NULL DEFAULT 0,
    endpoint_sha256     TEXT,
    last_demoted_at     DOUBLE PRECISION,
    updated_at          DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_admission_state_idx ON agent_admission (state);
CREATE TABLE IF NOT EXISTS admission_probes (
    id         BIGSERIAL PRIMARY KEY,
    agent_id   TEXT NOT NULL,
    at         DOUBLE PRECISION NOT NULL,
    ok         BOOLEAN NOT NULL,
    checks     JSONB NOT NULL,
    transport  TEXT NOT NULL DEFAULT 'push' CHECK (transport IN ('push','pull'))
);
CREATE INDEX IF NOT EXISTS admission_probes_agent_idx ON admission_probes (agent_id, id DESC);
"""

_ROW_COLUMNS = (
    "agent_id, state, since, last_probe_at, last_probe_ok, reasons, canary_steps_today, canary_day, "
    "settled_jobs, endpoint_sha256, last_demoted_at, updated_at"
)

_SELECT_ROW_SQL = f"SELECT {_ROW_COLUMNS} FROM agent_admission WHERE agent_id = $1"

# Insert-if-absent, then read whatever is there: one round trip, and a second
# `ensure` racing the first finds the row and writes nothing.
_ENSURE_SQL = f"""
WITH inserted AS (
    INSERT INTO agent_admission (agent_id, state, since, updated_at)
    VALUES ($1, $2, $3, $3)
    ON CONFLICT (agent_id) DO NOTHING
    RETURNING {_ROW_COLUMNS}
)
SELECT {_ROW_COLUMNS} FROM inserted
UNION ALL
SELECT {_ROW_COLUMNS} FROM agent_admission WHERE agent_id = $1 AND NOT EXISTS (SELECT 1 FROM inserted)
"""

# The compare-and-set: ONE statement, so two probes — the old and the new
# instance during a deploy overlap — cannot both win. `last_demoted_at` is
# stamped by every move into `demoted` and by nothing else, so unbinding and
# rebinding cannot clear it.
_CAS_SQL = """
UPDATE agent_admission
   SET state = $3,
       since = $4,
       reasons = $5::jsonb,
       endpoint_sha256 = COALESCE($6, endpoint_sha256),
       last_demoted_at = CASE WHEN $3 = 'demoted' THEN $4 ELSE last_demoted_at END,
       updated_at = $4
 WHERE agent_id = $1 AND state = $2
RETURNING agent_id
"""

_INSERT_PROBE_SQL = """
INSERT INTO admission_probes (agent_id, at, ok, checks, transport)
VALUES ($1, $2, $3, $4::jsonb, $5)
RETURNING id
"""

_NOTE_PROBE_SQL = """
UPDATE agent_admission SET last_probe_at = $2, last_probe_ok = $3, updated_at = $2 WHERE agent_id = $1
"""

# Everything past the newest PROBES_KEPT_PER_AGENT for one agent. The
# (agent_id, id DESC) index serves both halves.
_PRUNE_SQL = """
DELETE FROM admission_probes
 WHERE agent_id = $1
   AND id < (SELECT min(id) FROM (
        SELECT id FROM admission_probes WHERE agent_id = $1 ORDER BY id DESC LIMIT $2
   ) AS kept)
"""

_RECENT_PROBES_SQL = """
SELECT id, agent_id, at, ok, checks, transport
  FROM admission_probes
 WHERE agent_id = $1
 ORDER BY id DESC
 LIMIT $2
"""

# The boot read behind the in-process mirror: one SELECT, a handful of rows
# (only agents someone bound or probed have one).
_MIRROR_ROWS_SQL = "SELECT agent_id, state, since, endpoint_sha256 FROM agent_admission"


@dataclass(frozen=True)
class AdmissionRecord:
    """One `agent_admission` row as stored. Frozen: a record is a reading, not state to mutate."""

    agent_id: str
    state: AdmissionState
    # Epoch seconds the current state was entered.
    since: float
    last_probe_at: float | None = None
    last_probe_ok: bool | None = None
    # [{code, detail, at}] — short codes and fixed sentences, never operator bytes.
    reasons: tuple[dict[str, Any], ...] = ()
    canary_steps_today: int = 0
    canary_day: date | None = None
    settled_jobs: int = 0
    # sha256 of the endpoint URL the last passing probe proved; never the URL.
    endpoint_sha256: str | None = None
    last_demoted_at: float | None = None
    updated_at: float = 0.0


@dataclass(frozen=True)
class ProbeRecord:
    """One admission probe, as recorded. `checks` holds hosts and hashes only — never a URL or a reply byte."""

    agent_id: str
    at: float
    ok: bool
    checks: dict[str, Any] = field(default_factory=dict)
    transport: Transport = "push"
    # Assigned by the store; None until recorded.
    id: int | None = None


class MirrorRow(NamedTuple):
    """What the in-process mirror needs of a row: its state, since when, and what it proved."""

    agent_id: str
    state: AdmissionState
    since: float
    endpoint_sha256: str | None


class AdmissionStore(Protocol):
    """The seam between the gate and wherever its rows live. Narrow, and awaitable throughout."""

    async def get(self, agent_id: str) -> AdmissionRecord | None:
        """The row for `agent_id`, or None if nothing has ever bound or probed it."""
        ...

    async def ensure(self, agent_id: str, state: AdmissionState, now: float) -> AdmissionRecord:
        """The row, created in `state` at `now` if there is none. Never changes an existing row."""
        ...

    async def transition(
        self,
        agent_id: str,
        expected: AdmissionState,
        new: AdmissionState,
        *,
        reasons: Sequence[dict[str, Any]] = (),
        now: float,
        endpoint_sha256: str | None = None,
    ) -> bool:
        """Compare-and-set the state. False when the row is not in `expected` (or absent)."""
        ...

    async def record_probe(
        self,
        agent_id: str,
        probe: ProbeRecord,
        *,
        expected: AdmissionState | None,
        new: AdmissionState | None,
        reasons: Sequence[dict[str, Any]] = (),
        endpoint_sha256: str | None = None,
    ) -> tuple[int, bool]:
        """Record `probe` and, when `new` is given, CAS `expected` → `new`, in one transaction.

        Returns (probe id, whether the state moved). The probe is recorded and
        `last_probe_*` updated even when the CAS loses (D-8): a probe that ran
        is evidence whatever happened to the state meanwhile.
        """
        ...

    async def recent_probes(self, agent_id: str, limit: int = 5) -> list[ProbeRecord]:
        """The newest `limit` probes for `agent_id`, newest first."""
        ...

    async def mirror_rows(self) -> list[MirrorRow]:
        """Every row's mirror fields: the boot read behind `state_of`."""
        ...

    async def close(self) -> None:
        """Release anything held; safe to call twice."""
        ...


class InMemoryAdmissionStore:
    """Rows for the life of the process — the DATABASE_URL-less default, bounded.

    Insertion-ordered with a hard cap, the oldest agent (least recently
    written) evicted with its probes and logged at WARNING; at most
    MEMORY_MAX_PROBES_PER_AGENT probes per agent.
    """

    def __init__(self, max_agents: int = MEMORY_MAX_AGENTS) -> None:
        self._max_agents = max_agents
        self._rows: OrderedDict[str, AdmissionRecord] = OrderedDict()
        self._probes: dict[str, deque[ProbeRecord]] = {}
        self._next_probe_id = 1

    async def get(self, agent_id: str) -> AdmissionRecord | None:
        return self._rows.get(agent_id)

    async def ensure(self, agent_id: str, state: AdmissionState, now: float) -> AdmissionRecord:
        existing = self._rows.get(agent_id)
        if existing is not None:
            return existing
        if len(self._rows) >= self._max_agents:
            self._evict_one()
        record = AdmissionRecord(agent_id=agent_id, state=state, since=now, updated_at=now)
        self._rows[agent_id] = record
        return record

    def _evict_one(self) -> None:
        victim, evicted = self._rows.popitem(last=False)
        self._probes.pop(victim, None)
        logger.warning(
            "evicted in-memory admission row at cap: agent_id=%s state=%s cap=%d "
            "(set DATABASE_URL to keep admission records durably)",
            victim,
            evicted.state,
            self._max_agents,
        )

    def _store(self, record: AdmissionRecord) -> None:
        self._rows[record.agent_id] = record
        self._rows.move_to_end(record.agent_id)

    def _cas(
        self,
        agent_id: str,
        expected: AdmissionState,
        new: AdmissionState,
        reasons: Sequence[dict[str, Any]],
        now: float,
        endpoint_sha256: str | None,
    ) -> bool:
        current = self._rows.get(agent_id)
        if current is None or current.state != expected:
            return False
        self._store(
            replace(
                current,
                state=new,
                since=now,
                reasons=tuple(dict(r) for r in reasons),
                endpoint_sha256=endpoint_sha256 if endpoint_sha256 is not None else current.endpoint_sha256,
                last_demoted_at=now if new == "demoted" else current.last_demoted_at,
                updated_at=now,
            )
        )
        return True

    async def transition(
        self,
        agent_id: str,
        expected: AdmissionState,
        new: AdmissionState,
        *,
        reasons: Sequence[dict[str, Any]] = (),
        now: float,
        endpoint_sha256: str | None = None,
    ) -> bool:
        return self._cas(agent_id, expected, new, reasons, now, endpoint_sha256)

    async def record_probe(
        self,
        agent_id: str,
        probe: ProbeRecord,
        *,
        expected: AdmissionState | None,
        new: AdmissionState | None,
        reasons: Sequence[dict[str, Any]] = (),
        endpoint_sha256: str | None = None,
    ) -> tuple[int, bool]:
        probe_id = self._next_probe_id
        self._next_probe_id += 1
        kept = self._probes.setdefault(agent_id, deque(maxlen=MEMORY_MAX_PROBES_PER_AGENT))
        kept.appendleft(replace(probe, agent_id=agent_id, checks=json.loads(json.dumps(probe.checks)), id=probe_id))
        current = self._rows.get(agent_id)
        if current is not None:
            self._store(replace(current, last_probe_at=probe.at, last_probe_ok=probe.ok, updated_at=probe.at))
        applied = False
        if expected is not None and new is not None:
            applied = self._cas(agent_id, expected, new, reasons, probe.at, endpoint_sha256)
        return probe_id, applied

    async def recent_probes(self, agent_id: str, limit: int = 5) -> list[ProbeRecord]:
        return list(self._probes.get(agent_id, ()))[:limit]

    async def mirror_rows(self) -> list[MirrorRow]:
        return [MirrorRow(r.agent_id, r.state, r.since, r.endpoint_sha256) for r in self._rows.values()]

    async def close(self) -> None:
        """Forget everything, so close() means the same on both stores."""
        self._rows.clear()
        self._probes.clear()


def _import_asyncpg() -> Any:
    """The driver at first Postgres use, never at import (binding_store's reasoning)."""
    try:
        import asyncpg
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "DATABASE_URL is set but asyncpg is not installed, so admission records cannot be stored "
            "durably. Install it (`pip install -r requirements.txt`) or clear DATABASE_URL."
        ) from exc
    return asyncpg


def _reasons_json(reasons: Sequence[dict[str, Any]]) -> str:
    return json.dumps([dict(r) for r in reasons], separators=(",", ":"))


def _loads(value: Any) -> Any:
    """asyncpg hands JSONB back as text unless a codec is set; this store sets none."""
    return json.loads(value) if isinstance(value, str) else value


class PostgresAdmissionStore:
    """agent_admission and admission_probes in Postgres. Pool and DDL created lazily."""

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
                await create_schema(self._pool, "admission", _CREATE_SQL, timeout=_POOL_COMMAND_TIMEOUT)
                self._ready = True
        return self._pool

    @staticmethod
    def _to_record(row: Any) -> AdmissionRecord:
        return AdmissionRecord(
            agent_id=row["agent_id"],
            state=row["state"],
            since=float(row["since"]),
            last_probe_at=None if row["last_probe_at"] is None else float(row["last_probe_at"]),
            last_probe_ok=row["last_probe_ok"],
            reasons=tuple(_loads(row["reasons"]) or ()),
            canary_steps_today=int(row["canary_steps_today"]),
            canary_day=row["canary_day"],
            settled_jobs=int(row["settled_jobs"]),
            endpoint_sha256=row["endpoint_sha256"],
            last_demoted_at=None if row["last_demoted_at"] is None else float(row["last_demoted_at"]),
            updated_at=float(row["updated_at"]),
        )

    @outage_boundary(STORE_NAME)
    async def get(self, agent_id: str) -> AdmissionRecord | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_ROW_SQL, agent_id)
        return None if row is None else self._to_record(row)

    @outage_boundary(STORE_NAME)
    async def ensure(self, agent_id: str, state: AdmissionState, now: float) -> AdmissionRecord:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_ENSURE_SQL, agent_id, state, now)
        if row is None:  # pragma: no cover — the UNION always yields the inserted or the existing row
            raise RuntimeError(f"admission ensure returned no row for agent_id={agent_id}")
        return self._to_record(row)

    @outage_boundary(STORE_NAME)
    async def transition(
        self,
        agent_id: str,
        expected: AdmissionState,
        new: AdmissionState,
        *,
        reasons: Sequence[dict[str, Any]] = (),
        now: float,
        endpoint_sha256: str | None = None,
    ) -> bool:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_CAS_SQL, agent_id, expected, new, now, _reasons_json(reasons), endpoint_sha256)
        return row is not None

    @outage_boundary(STORE_NAME)
    async def record_probe(
        self,
        agent_id: str,
        probe: ProbeRecord,
        *,
        expected: AdmissionState | None,
        new: AdmissionState | None,
        reasons: Sequence[dict[str, Any]] = (),
        endpoint_sha256: str | None = None,
    ) -> tuple[int, bool]:
        pool = await self._ready_pool()
        checks = json.dumps(probe.checks, separators=(",", ":"))
        async with pool.acquire() as conn, conn.transaction():
            probe_id = await conn.fetchval(_INSERT_PROBE_SQL, agent_id, probe.at, probe.ok, checks, probe.transport)
            await conn.execute(_NOTE_PROBE_SQL, agent_id, probe.at, probe.ok)
            applied = False
            if expected is not None and new is not None:
                moved = await conn.fetchrow(
                    _CAS_SQL, agent_id, expected, new, probe.at, _reasons_json(reasons), endpoint_sha256
                )
                applied = moved is not None
            await conn.execute(_PRUNE_SQL, agent_id, PROBES_KEPT_PER_AGENT)
        return int(probe_id), applied

    @outage_boundary(STORE_NAME)
    async def recent_probes(self, agent_id: str, limit: int = 5) -> list[ProbeRecord]:
        pool = await self._ready_pool()
        rows = await pool.fetch(_RECENT_PROBES_SQL, agent_id, limit)
        return [
            ProbeRecord(
                agent_id=row["agent_id"],
                at=float(row["at"]),
                ok=row["ok"],
                checks=_loads(row["checks"]),
                transport=row["transport"],
                id=int(row["id"]),
            )
            for row in rows
        ]

    @outage_boundary(STORE_NAME)
    async def mirror_rows(self) -> list[MirrorRow]:
        pool = await self._ready_pool()
        rows = await pool.fetch(_MIRROR_ROWS_SQL)
        return [MirrorRow(r["agent_id"], r["state"], float(r["since"]), r["endpoint_sha256"]) for r in rows]

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        self._ready = False
        if pool is not None:
            await pool.close()


# The process-wide store: an explicit singleton, never lru_cache, so a
# DATABASE_URL set after import is read (binding_store's reasoning).
_store: AdmissionStore | None = None


def get_admission_store() -> AdmissionStore:
    """The process's admission store, built on first use from `database_url`."""
    global _store
    if _store is None:
        dsn = settings.database_url.strip()
        if dsn:
            _store = PostgresAdmissionStore(dsn)
            logger.info("admission store: postgres (DATABASE_URL is set)")
        else:
            _store = InMemoryAdmissionStore()
            logger.info("admission store: in-memory (DATABASE_URL is unset) — admission records are LOST on restart")
    return _store


async def close_admission_store() -> None:
    """Release the store at lifespan shutdown; safe to call twice. Clears the singleton too."""
    global _store
    store, _store = _store, None
    if store is not None:
        await store.close()
