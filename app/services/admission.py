"""The admission gate (S2-10, ADR 0018): is this external agent safe to put in a buyer's plan?

Before an outside agent is given buyer work, the platform sends it a signed
test dispatch, checks it answers in the documented shape, in time and within
size, and checks that the agent's own web domain names the agent's owner
wallet in its SEP-1 `stellar.toml`. Every run is stored, and the agent moves
through the CANON §7 state machine:

    registered → bound → probing → canary → admitted, and → demoted

Passing the gate puts an agent in `canary`. Under `ROUTING_MODE=admitted` a
canary or admitted agent may be planned (S2-24), read from this module's
in-memory mirror (`routable_state`); under `off`, the default, none is.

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
import base64
import hashlib
import json
import logging
import math
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, Literal, NamedTuple, Protocol

import httpx
from stellar_sdk import Keypair

from ..agents.workers.external_http import (
    DISPATCH_RULES,
    MAX_RESPONSE_BYTES,
    ExternalDispatchError,
    ExternalHttpWorker,
    ReplyMeta,
    _PinnedAddressTransport,
)
from ..config import settings
from . import agent_metrics, binding_registry, external_binding, stellar_toml
from .binding_store import get_binding_store
from .dispatch_signing import (
    DISPATCH_SIG_VERSION,
    SIGNATURE_HEADER,
    SIGNER_HEADER,
    VERSION_HEADER,
    dispatch_message,
    dispatch_signer_address,
    sign_dispatch,
)
from .pg_schema import create_schema
from .store_errors import StoreUnavailable, outage_boundary

logger = logging.getLogger(__name__)

AdmissionState = Literal["registered", "bound", "probing", "canary", "admitted", "demoted"]
ADMISSION_STATES: tuple[AdmissionState, ...] = ("registered", "bound", "probing", "canary", "admitted", "demoted")
Transport = Literal["push", "pull"]

# The states a buyer's plan may route to (S2-24, Week 2). Everything else is
# a step on the way or a step back.
ROUTABLE_STATES: frozenset[AdmissionState] = frozenset({"canary", "admitted"})

# CANON §7 as a table, with the OD-B13 ruling applied: a failed probe from
# `bound` returns to `bound`, so three failures in a row demote only an agent
# that was routable (canary/admitted) — an operator still setting up is
# limited by the probe cooldown, never locked out for a day. Every edge back
# to `registered` is an unbind; `→ bound` from canary/admitted is a rebind to
# a different URL. Only a probe reaches `canary`, and only `canary` graduates
# (S2-11). A rebind never lifts a demotion; a probe after the cooldown does.
TRANSITIONS: dict[AdmissionState, frozenset[AdmissionState]] = {
    "registered": frozenset({"bound"}),
    "bound": frozenset({"probing", "registered"}),
    "probing": frozenset({"canary", "bound", "demoted", "registered"}),
    "canary": frozenset({"admitted", "demoted", "bound", "registered"}),
    "admitted": frozenset({"demoted", "bound", "registered"}),
    "demoted": frozenset({"probing", "registered"}),
}


class IllegalTransition(ValueError):
    """A move the state machine does not have. Raised before anything is written."""

    def __init__(self, old: str, new: str) -> None:
        super().__init__(f"admission: {old} -> {new} is not a transition")
        self.old = old
        self.new = new


def check_transition(old: AdmissionState, new: AdmissionState) -> None:
    """Refuse `old → new` unless TRANSITIONS has it."""
    if new not in TRANSITIONS.get(old, frozenset()):
        raise IllegalTransition(old, new)


def endpoint_digest(endpoint_url: str) -> str:
    """sha256 of the endpoint URL: what a row stores instead of the URL itself (ADR 0003)."""
    return hashlib.sha256(endpoint_url.encode("utf-8")).hexdigest()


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
# One decompose's read (S2-11): every row it needs in one round trip.
_SELECT_ROWS_SQL = f"SELECT {_ROW_COLUMNS} FROM agent_admission WHERE agent_id = ANY($1::text[])"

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
# rebinding cannot clear it. Every move INTO `canary` starts the canary
# counters again (S2-11): an agent re-admitted after a demotion begins with a
# fresh daily allowance and no settled jobs carried from before. Both entry
# paths — `transition` and the probe's in-transaction move — run this.
_CAS_SQL = """
UPDATE agent_admission
   SET state = $3,
       since = $4,
       reasons = $5::jsonb,
       endpoint_sha256 = COALESCE($6, endpoint_sha256),
       last_demoted_at = CASE WHEN $3 = 'demoted' THEN $4 ELSE last_demoted_at END,
       canary_steps_today = CASE WHEN $3 = 'canary' THEN 0 ELSE canary_steps_today END,
       canary_day = CASE WHEN $3 = 'canary' THEN NULL ELSE canary_day END,
       settled_jobs = CASE WHEN $3 = 'canary' THEN 0 ELSE settled_jobs END,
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

# One canary slot (S2-11): ONE conditional UPDATE, so under Read Committed a
# second taker blocked on the row lock re-evaluates the WHERE against the
# committed count and cannot take a slot the first one just used — across
# concurrent runs and across the deploy overlap's two instances alike. Never
# run it inside a REPEATABLE READ or SERIALIZABLE transaction: there the
# blocked taker raises a serialization failure instead.
#
# The day is MONOTONE ($2 is the caller's UTC date). A row whose day is
# behind the caller's starts a new count at 1; a caller whose day is behind
# the row's (the other instance, around UTC midnight) is held to the row's
# newer count and never moves the day back — the conservative reading. The
# naive `canary_day IS DISTINCT FROM $2` would let the two instances reset
# each other and hand out extra slots.
_TAKE_SLOT_SQL = """
UPDATE agent_admission
   SET canary_steps_today = CASE WHEN canary_day IS NULL OR canary_day < $2 THEN 1
                                 ELSE canary_steps_today + 1 END,
       canary_day = GREATEST(COALESCE(canary_day, $2), $2),
       updated_at = $4
 WHERE agent_id = $1
   AND state = 'canary'
   AND (canary_day IS NULL OR canary_day < $2 OR canary_steps_today < $3)
RETURNING canary_steps_today
"""

# The settled-jobs counter a canary agent's status shows (S2-11). Written only
# when the count moved and only while the row is still `canary`, so a metrics
# refresh of an unchanged agent writes nothing.
_SET_SETTLED_SQL = """
UPDATE agent_admission SET settled_jobs = $2, updated_at = $3
 WHERE agent_id = $1 AND state = 'canary' AND settled_jobs <> $2
RETURNING agent_id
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

    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AdmissionRecord]:
        """The rows that exist for `agent_ids`, in one read; an agent with no row is absent."""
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

    async def set_settled_jobs(self, agent_id: str, jobs: int, *, now: float) -> bool:
        """Record a canary agent's settled-job count; True only when a `canary` row's count changed."""
        ...

    async def take_canary_slot(self, agent_id: str, *, today: date, per_day: int, now: float) -> int | None:
        """Take one of a `canary` agent's `per_day` steps for the UTC day `today`, atomically.

        Returns the day's count including this step, or None when there is no
        slot: the row is not `canary` (or absent), or the day's cap is used.
        """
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

    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AdmissionRecord]:
        return {a: self._rows[a] for a in agent_ids if a in self._rows}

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
        moved = replace(
            current,
            state=new,
            since=now,
            reasons=tuple(dict(r) for r in reasons),
            endpoint_sha256=endpoint_sha256 if endpoint_sha256 is not None else current.endpoint_sha256,
            last_demoted_at=now if new == "demoted" else current.last_demoted_at,
            updated_at=now,
        )
        if new == "canary":
            moved = replace(moved, canary_steps_today=0, canary_day=None, settled_jobs=0)
        self._store(moved)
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
        check_transition(expected, new)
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
        if expected is not None and new is not None:
            check_transition(expected, new)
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

    async def set_settled_jobs(self, agent_id: str, jobs: int, *, now: float) -> bool:
        current = self._rows.get(agent_id)
        if current is None or current.state != "canary" or current.settled_jobs == jobs:
            return False
        self._store(replace(current, settled_jobs=jobs, updated_at=now))
        return True

    async def take_canary_slot(self, agent_id: str, *, today: date, per_day: int, now: float) -> int | None:
        """The Postgres statement's rule, atomic because nothing in it awaits.

        asyncio runs one coroutine at a time, so a read and a write with no
        `await` between them cannot interleave with another taker's
        (tests/test_canary_slot.py pins that this body never awaits).
        """
        current = self._rows.get(agent_id)
        if current is None or current.state != "canary":
            return None
        fresh = current.canary_day is None or current.canary_day < today
        if not fresh and current.canary_steps_today >= per_day:
            return None
        taken = 1 if fresh else current.canary_steps_today + 1
        day = today if current.canary_day is None else max(current.canary_day, today)
        self._store(replace(current, canary_steps_today=taken, canary_day=day, updated_at=now))
        return taken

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
    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AdmissionRecord]:
        if not agent_ids:
            return {}
        pool = await self._ready_pool()
        rows = await pool.fetch(_SELECT_ROWS_SQL, list(dict.fromkeys(agent_ids)))
        return {row["agent_id"]: self._to_record(row) for row in rows}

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
        check_transition(expected, new)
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
        if expected is not None and new is not None:
            check_transition(expected, new)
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
    async def set_settled_jobs(self, agent_id: str, jobs: int, *, now: float) -> bool:
        pool = await self._ready_pool()
        return await pool.fetchrow(_SET_SETTLED_SQL, agent_id, jobs, now) is not None

    @outage_boundary(STORE_NAME)
    async def take_canary_slot(self, agent_id: str, *, today: date, per_day: int, now: float) -> int | None:
        pool = await self._ready_pool()
        taken = await pool.fetchval(_TAKE_SLOT_SQL, agent_id, today, per_day, now)
        return None if taken is None else int(taken)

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


# ── the canary slot (S2-11) ─────────────────────────────────────

# What taking a slot found: a step granted, the day's cap used, or an agent
# that is not in `canary` at all (admitted, demoted, or no row).
CanaryVerdict = Literal["not_canary", "granted", "capped"]


def _today() -> date:
    """The UTC date a canary slot is counted against. The one place the day is read, so tests can pin it."""
    return datetime.now(UTC).date()


async def take_canary_slot(agent_id: str, *, today: date | None = None) -> CanaryVerdict:
    """Spend one of a canary agent's CANARY_STEPS_PER_DAY steps for today, atomically.

    The slot is spent when the step is cleared to dispatch: a step that then
    times out has used its exposure, which is the point of a cap. A miss is
    told apart by one read: still `canary` means the cap is used, anything
    else means the agent is not in canary. Raises StoreUnavailable.
    """
    store = get_admission_store()
    taken = await store.take_canary_slot(
        agent_id, today=today or _today(), per_day=settings.canary_steps_per_day, now=time.time()
    )
    if taken is not None:
        return "granted"
    record = await store.get(agent_id)
    return "capped" if record is not None and record.state == "canary" else "not_canary"


# ── one decompose's admission read (S2-11) ──────────────────────
#
# The planner reads the rows of the external agents a plan may use, and of
# every bound external the mirror shows in canary, admitted or demoted (so the
# lazy re-probe reaches demoted agents no plan routes to, D8). One SELECT,
# started beside the reputation read so it adds no latency, and skipped
# outright when the set is empty — which is every decompose while external
# routing is off and nobody is admitted. S2-13 reads the same rows (canary
# capacity, `last_demoted_at`) through `states_for`.

# The mirror states whose agents a decompose reads even when no plan offers them.
WATCHED_STATES: frozenset[AdmissionState] = frozenset({"canary", "admitted", "demoted"})


def watched_ids() -> list[str]:
    """The bound agents the mirror shows in canary, admitted or demoted, sorted. Memory only."""
    return sorted(
        agent_id
        for agent_id, row in _mirror.items()
        if row.state in WATCHED_STATES and binding_registry.is_bound(agent_id) is True
    )


async def states_for(agent_ids: Sequence[str]) -> dict[str, AdmissionRecord]:
    """The admission rows of `agent_ids`, in one read. Raises StoreUnavailable."""
    if not agent_ids:
        return {}
    return await get_admission_store().get_many(agent_ids)


async def plan_states(agent_ids: Sequence[str]) -> dict[str, AdmissionRecord] | None:
    """`states_for` for a decompose: never raises, and no I/O at all when there is nothing to read.

    {} while ADMISSION_ENABLED is off or `agent_ids` is empty. None when the
    read failed, so the caller can fail closed rather than read "no rows" as
    "no canary agents".
    """
    if not settings.admission_enabled or not agent_ids:
        return {}
    try:
        rows = await states_for(agent_ids)
    except Exception as exc:
        logger.warning("admission: decompose read failed (%s) — canary caps applied fail-closed", type(exc).__name__)
        return None
    refresh_due(rows)
    return rows


# ── the execute gate (S2-11) ────────────────────────────────────


async def execute_gate(agent_id: str, *, built_in: bool) -> str | None:
    """Why this step must not be dispatched on admission grounds, or None to dispatch it.

    None, with no I/O at all, for a built-in step and while ADMISSION_ENABLED
    is off. For an external agent: `admitted` passes; `canary` passes when it
    takes one of today's slots; every other state is refused. The sentence is
    the buyer's trace line — it names the rule and the agent id, never
    operator data — and the caller appends "not dispatched, not charged".

    NEVER raises. The gate runs outside the run loop's per-step try, so an
    exception here would fail the whole workflow and release the buyer's
    authorization. Any failure refuses THIS step, fail closed: an agent whose
    admission cannot be read is not one to send a buyer's step to.
    """
    if built_in or not settings.admission_enabled:
        return None
    try:
        return await _gate(agent_id)
    except StoreUnavailable:
        logger.warning("admission gate: agent_id=%s store_unavailable — step refused", agent_id)
        return f"{agent_id}'s admission record could not be read"
    except Exception:
        logger.exception("admission gate: agent_id=%s could not be checked — step refused", agent_id)
        return f"{agent_id}'s admission could not be checked"


async def _gate(agent_id: str) -> str | None:
    """The gate's rule. Two passes at most: a `canary` row whose slot says "not canary" moved
    in between (promoted, demoted, unbound) and is read once more; it is never a loop."""
    store = get_admission_store()
    for _ in range(2):
        record = await store.get(agent_id)
        # No row: bound (the step resolved to a worker) but never admitted.
        state: AdmissionState = record.state if record is not None else "bound"
        if state not in ROUTABLE_STATES:
            return f"{agent_id} is not admitted ({state})"
        if state == "admitted":
            return None
        verdict = await take_canary_slot(agent_id)
        if verdict == "granted":
            return None
        if verdict == "capped":
            return f"{agent_id} reached its canary limit of {settings.canary_steps_per_day} steps today"
    logger.warning("admission gate: agent_id=%s state changed during the check twice — step refused", agent_id)
    return f"{agent_id}'s admission changed while its step was checked"


# ── demotion on the measured fail rate (S2-11) ──────────────────
#
# CANON §5 gives "DEMOTE_FAIL_RATE over ≥4 dispatches" with no window. Fixed
# here, and recorded in ADR 0018: the newest DEMOTE_WINDOW counted dispatches,
# none older than DEMOTE_LOOKBACK_SECONDS and none from before the agent's last
# demotion — so an agent re-admitted after a demotion is judged on what it
# did since, not demoted again on its first new outcome by the old failures.
# Not bounded by `since`, which restarts on canary → admitted: an agent failing
# half its steps must not get a clean slate the moment its cap lifts.
#
# S2-13 reads DEMOTE_MIN_DISPATCHES and COUNTED_FAILURES for its exploration
# rule; they are this module's to change.
DEMOTE_WINDOW = 10
DEMOTE_MIN_DISPATCHES = 4
DEMOTE_LOOKBACK_SECONDS = 7 * 86_400.0

# The failures that are the agent's own: the dispatch vocabulary, and the run
# loop's three classes for a step that raised nothing (execution_svc's
# STEP_TIMEOUT_FAILURE, NOT_A_DICT_FAILURE, UNUSABLE_OUTPUT_FAILURE). Spelled
# here, not imported, because execution_svc imports this module for the
# execute gate; tests/test_demotion.py pins the two in step. `unclassified`
# is left out of both sides of the ratio: it may be our own bug.
COUNTED_FAILURES: frozenset[str] = DISPATCH_RULES | frozenset({"step_timeout", "not_a_dict", "unusable_output"})


@dataclass(frozen=True)
class DemotionVerdict:
    """What the newest counted dispatches say: how many counted, how many failed, and the call."""

    counted: int
    failed: int
    demote: bool


def judge(outcomes: Sequence[tuple[str, str | None]], *, rate: float) -> DemotionVerdict:
    """Demote when at least DEMOTE_MIN_DISPATCHES counted and more than `rate` of them failed. Pure.

    `outcomes` are (outcome, failure_class), newest first. Only the newest
    DEMOTE_WINDOW COUNTED ones are read: an uncounted class is skipped, and
    does not use up the window. Exactly `rate` stays (2 of 4 at 0.5).
    """
    counted = failed = 0
    for outcome, failure_class in outcomes:
        if counted >= DEMOTE_WINDOW:
            break
        if outcome == "delivered":
            counted += 1
        elif failure_class in COUNTED_FAILURES:
            counted += 1
            failed += 1
    return DemotionVerdict(counted, failed, counted >= DEMOTE_MIN_DISPATCHES and failed > rate * counted)


async def evaluate_demotion(agent_id: str, *, now: float | None = None) -> bool:
    """Demote a canary or admitted external agent whose newest counted dispatches fail too often.

    True when this call demoted it. Free for an agent the loaded mirror
    already shows outside canary/admitted, and a no-op while ADMISSION_ENABLED
    is off. Raises what the stores raise; the writer's callback catches it.
    """
    if not settings.admission_enabled:
        return False
    if mirror_loaded() and state_of(agent_id) not in ROUTABLE_STATES:
        return False
    at = time.time() if now is None else now
    record = await get_admission_store().get(agent_id)
    if record is None or record.state not in ROUTABLE_STATES:
        return False
    since = max(at - DEMOTE_LOOKBACK_SECONDS, record.last_demoted_at or 0.0)
    outcomes = await agent_metrics.get_metrics_store().recent_counted(
        agent_id, since=since, classes=COUNTED_FAILURES, limit=DEMOTE_WINDOW
    )
    verdict = judge(outcomes, rate=settings.demote_fail_rate)
    if not verdict.demote:
        return False
    detail = f"{verdict.failed} of {verdict.counted} recent dispatches failed."
    return await _move(record, "demoted", _reason("fail_rate", detail, at), at)


# ── promotion after settled jobs (S2-11) ────────────────────────
#
# CANON §7: canary → admitted after 3 settled jobs and no upheld dispute.
# Applied (S11-C, S11-F, R-11; ADR 0018): escrow v2 jobs count at `charged`,
# with no hold for the 24 h dispute window, so the Week 2 merit run can happen
# on v2; a dispute upheld after a promotion does not undo it (the fail-rate
# rule and S2-13's dispute bound still act). Jobs count from the later of
# entering canary and the last upheld dispute, paid by anyone but the owner and
# the team register. v3 jobs join when S2-30/S2-33 add their settled read.
PROMOTE_AFTER_SETTLED_JOBS = 3


async def evaluate_promotion(agent_id: str, *, now: float | None = None) -> bool:
    """Promote a canary agent with PROMOTE_AFTER_SETTLED_JOBS clean paid jobs to `admitted`.

    True when this call promoted it. Free for an agent the loaded mirror
    already shows outside canary (every built-in, every refresh of an agent
    nobody admitted), and a no-op while ADMISSION_ENABLED is off. Records the
    count on the row only when it moved. Raises what the stores raise; the
    refresh callback catches it.
    """
    if not settings.admission_enabled:
        return False
    if mirror_loaded() and state_of(agent_id) != "canary":
        return False
    record = await get_admission_store().get(agent_id)
    if record is None or record.state != "canary":
        return False
    settled = await agent_metrics.promotion_jobs(agent_id, since=record.since)
    if settled is None:
        logger.info("admission: agent_id=%s not promoted — no registry owner to rule out self-pay", agent_id)
        return False
    at = time.time() if now is None else now
    if settled.jobs != record.settled_jobs:
        await get_admission_store().set_settled_jobs(agent_id, settled.jobs, now=at)
    if settled.jobs < PROMOTE_AFTER_SETTLED_JOBS:
        return False
    detail = f"Settled {settled.jobs} paid jobs with no upheld dispute since."
    return await _move(record, "admitted", _reason("settled_3", detail, at), at)


async def _on_refreshed(metrics: agent_metrics.AgentMetrics) -> None:
    """S2-12's refresh callback: a refreshed canary agent may have earned its promotion. Never raises."""
    if not _callbacks_open:
        return
    try:
        await evaluate_promotion(metrics.agent_id)
    except Exception as exc:
        logger.warning("admission: promotion check failed agent_id=%s error=%s", metrics.agent_id, type(exc).__name__)


# Whether the metrics callbacks may act. Opened by `register_callbacks` from
# the lifespan, closed by `stop()` at the top of the shutdown: the admission
# store is closed BEFORE the outcome writer's last drain, so a batch landing
# then must not build a new store (and a pool nobody closes). Such a batch is
# judged with the next one, in the next process.
_callbacks_open = False


async def _on_recorded(agent_ids: frozenset[str]) -> None:
    """S2-12's writer callback: judge each external agent of a stored batch. Never raises."""
    if not _callbacks_open:
        return
    for agent_id in sorted(agent_ids):
        try:
            await evaluate_demotion(agent_id)
        except Exception as exc:
            logger.warning("admission: demotion check failed agent_id=%s error=%s", agent_id, type(exc).__name__)


def register_callbacks() -> None:
    """Hook demotion and promotion onto S2-12's metrics. From the lifespan (and tests), never at import; idempotent."""
    global _callbacks_open, _closing
    _callbacks_open = True
    _closing = False
    agent_metrics.on_recorded(_on_recorded)
    agent_metrics.on_refreshed(_on_refreshed)


# ── the bind and unbind hooks ───────────────────────────────────


def _reason(code: str, detail: str, at: float) -> dict[str, Any]:
    """One entry of a row's `reasons`: a code and a fixed sentence, never operator bytes."""
    return {"code": code, "detail": detail, "at": at}


async def _apply_bound(agent_id: str, endpoint_url: str) -> None:
    store = get_admission_store()
    now = time.time()
    record = await store.get(agent_id)
    if record is None:
        await store.ensure(agent_id, "bound", now)
        return
    if record.state == "registered":
        await store.transition(agent_id, "registered", "bound", now=now)
    elif record.state in ROUTABLE_STATES and record.endpoint_sha256 != endpoint_digest(endpoint_url):
        # What the probe proved was the OLD url. A rebind keeps the binding's
        # owner proof but not the admission, or the new host would inherit
        # an admission it never earned (F-035).
        reason = _reason("endpoint_changed", "Rebound to a different endpoint; probe it again to be admitted.", now)
        await store.transition(agent_id, record.state, "bound", reasons=(reason,), now=now)


async def _apply_unbound(agent_id: str) -> None:
    store = get_admission_store()
    record = await store.get(agent_id)
    if record is None or record.state == "registered":
        return
    # last_demoted_at is untouched: the 24 h cooldown after a demotion
    # survives an unbind and a rebind (S2-11 keys on it).
    reason = _reason("unbound", "The endpoint was unbound.", time.time())
    await store.transition(agent_id, record.state, "registered", reasons=(reason,), now=time.time())


async def on_bound(agent_id: str, endpoint_url: str) -> None:
    """After a binding is stored: make sure the agent has a `bound` row. Never raises.

    A no-op while ADMISSION_ENABLED is off — no store, no DDL, no Postgres. On,
    any failure is logged and swallowed: the binding is already stored, and an
    admission outage must not turn a successful bind into a 503.
    """
    if not settings.admission_enabled:
        return
    try:
        await _apply_bound(agent_id, endpoint_url)
        await _mirror_from_store(agent_id)
    except Exception as exc:
        # The class only: the endpoint URL can carry a credential (ADR 0003).
        logger.warning("admission hook failed: agent_id=%s op=bind error=%s", agent_id, type(exc).__name__)
        # Fail safe: whatever the row says, this process will not call the
        # agent routable until a probe or a reload says so.
        _set_mirror(agent_id, "bound", time.time(), None)


async def on_unbound(agent_id: str) -> None:
    """After an unbind: the agent goes back to `registered`. Never raises; a no-op while the flag is off."""
    if not settings.admission_enabled:
        return
    try:
        await _apply_unbound(agent_id)
        await _mirror_from_store(agent_id)
    except Exception as exc:
        logger.warning("admission hook failed: agent_id=%s op=unbind error=%s", agent_id, type(exc).__name__)
        _set_mirror(agent_id, "registered", time.time(), None)


# ── the in-process mirror (R-06) ────────────────────────────────
#
# A synchronous answer to "what admission state is this agent in?", for the
# callers that cannot await a database: the readiness check's routable step
# now, and S2-23/S2-24's planner in Week 2. `/readiness` reads its counts from
# here too, so the probe pingers hit never touches Postgres.
#
# Loaded once at boot with one SELECT (only while the flag is on), then kept
# current by every write this process makes: the hooks above and every probe.
# A failed load is retried LAZILY, by the next request that reads the mirror,
# and never on a timer: a retry loop would wake a suspended Neon compute while
# the API is idle, which is exactly what PR #128 stopped. The deploy overlap's
# other instance can move a row without this one hearing; the SQL CAS is the
# truth, and this process re-reads at its next boot.

# A `probing` row older than this is a probe whose process died: read it as
# `bound`, so the agent can be probed again rather than stuck.
STALE_PROBING_SECONDS = 120.0
# The least time between two lazy load attempts after a failure.
MIRROR_RETRY_SECONDS = 30.0

_mirror: dict[str, MirrorRow] = {}
_mirror_loaded = False
_mirror_last_attempt = -math.inf
_mirror_tasks: set[asyncio.Task[bool]] = set()


def _set_mirror(agent_id: str, state: AdmissionState, since: float, endpoint_sha256: str | None) -> None:
    _mirror[agent_id] = MirrorRow(agent_id, state, since, endpoint_sha256)


async def _mirror_from_store(agent_id: str) -> None:
    """Copy one row into the mirror after a write, whoever won the CAS."""
    record = await get_admission_store().get(agent_id)
    if record is None:
        _mirror.pop(agent_id, None)
    else:
        _set_mirror(agent_id, record.state, record.since, record.endpoint_sha256)


async def _move(record: AdmissionRecord, new: AdmissionState, reason: dict[str, Any], now: float) -> bool:
    """CAS `record`'s state to `new` and, when it lands, the mirror with it (S2-11, D9).

    For the moves this process decides on its own — demotion and promotion —
    which no probe or hook follows with a mirror refresh. Without this the
    planner (S2-23/S2-24) would keep routing an agent the database has just
    demoted. A lost CAS (another instance moved the row first) leaves the
    mirror alone: the winner's process holds the truth, and this one re-reads
    at its next boot. Raises what the store raises.
    """
    moved = await get_admission_store().transition(record.agent_id, record.state, new, reasons=(reason,), now=now)
    if moved:
        _set_mirror(record.agent_id, new, now, record.endpoint_sha256)
        logger.info(
            "admission: agent_id=%s %s -> %s (%s: %s)",
            record.agent_id,
            record.state,
            new,
            reason["code"],
            reason["detail"],
        )
    return moved


def state_of(agent_id: str) -> AdmissionState:
    """The agent's admission state, from memory. Never touches a database.

    An agent with no row reads `bound` if the planner's binding set says so and
    `registered` otherwise — including while that set is not loaded yet (None),
    so an unknown agent is never routable.
    """
    ensure_mirror_loaded()
    row = _mirror.get(agent_id)
    if row is None:
        return "bound" if binding_registry.is_bound(agent_id) is True else "registered"
    if row.state == "probing" and time.time() - row.since > STALE_PROBING_SECONDS:
        return "bound"
    return row.state


def routable_state(agent_id: str) -> bool:
    """Whether the agent's admission state is one a plan may route to (canary or admitted)."""
    return state_of(agent_id) in ROUTABLE_STATES


def has_row(agent_id: str) -> bool:
    """Whether the mirror holds a row for this agent. Memory only; meaningful once `mirror_loaded()`."""
    return agent_id in _mirror


def mirror_loaded() -> bool:
    return _mirror_loaded


def counts() -> dict[str, int]:
    """Agents per state, from memory, for `/readiness`. Only states with a row are listed.

    Never starts a mirror load, unlike `state_of`: `/readiness` is what uptime
    pingers hit while the API is otherwise idle, and a load from there would
    wake a suspended Neon compute every few minutes (PR #128).
    """
    now = time.time()
    tally: dict[str, int] = {}
    for row in list(_mirror.values()):
        state: AdmissionState = row.state
        if state == "probing" and now - row.since > STALE_PROBING_SECONDS:
            state = "bound"
        tally[state] = tally.get(state, 0) + 1
    return tally


async def _reconcile(row: MirrorRow) -> MirrorRow:
    """A canary/admitted row whose binding changed while nothing was listening goes back (D-10).

    The flag may have been off while the operator rebound or unbound, so no
    hook ran. Only the routable rows are checked — a handful — one binding
    read each.
    """
    binding = await get_binding_store().get(row.agent_id)
    now = time.time()
    if binding is None:
        new: AdmissionState = "registered"
        reason = _reason("unbound", "The endpoint was unbound.", now)
    elif endpoint_digest(binding.endpoint_url) != row.endpoint_sha256:
        new = "bound"
        reason = _reason("endpoint_changed", "Rebound to a different endpoint; probe it again to be admitted.", now)
    else:
        return row
    await get_admission_store().transition(row.agent_id, row.state, new, reasons=(reason,), now=now)
    logger.info("admission: agent_id=%s %s -> %s at mirror load (%s)", row.agent_id, row.state, new, reason["code"])
    return MirrorRow(row.agent_id, new, now, row.endpoint_sha256)


async def load_mirror() -> bool:
    """Read every row into the mirror. True when loaded; never raises.

    An entry a hook or a probe wrote while this read was in flight is newer
    than the row read, so it is kept.
    """
    global _mirror_loaded, _mirror_last_attempt
    _mirror_last_attempt = time.monotonic()
    try:
        rows = await get_admission_store().mirror_rows()
        loaded: list[MirrorRow] = []
        for row in rows:
            if row.state in ROUTABLE_STATES:
                try:
                    row = await _reconcile(row)
                except Exception as exc:
                    logger.warning(
                        "admission: agent_id=%s not reconciled at mirror load (%s) — held as bound",
                        row.agent_id,
                        type(exc).__name__,
                    )
                    row = MirrorRow(row.agent_id, "bound", row.since, row.endpoint_sha256)
            loaded.append(row)
    except Exception as exc:
        logger.warning(
            "admission mirror did not load (%s) — every external agent reads as not admitted until the next "
            "request retries it",
            type(exc).__name__,
        )
        return False
    for row in loaded:
        _mirror.setdefault(row.agent_id, row)
    _mirror_loaded = True
    logger.info("admission mirror loaded: %d row(s)", len(loaded))
    return True


def ensure_mirror_loaded() -> None:
    """Start a mirror load if one is owed: the flag on, not loaded, none in flight, spacing passed.

    Called from the request paths that read the mirror; it never waits, and
    outside a running event loop it does nothing.
    """
    if not settings.admission_enabled or _mirror_loaded or any(not t.done() for t in _mirror_tasks):
        return
    if time.monotonic() - _mirror_last_attempt < MIRROR_RETRY_SECONDS:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(load_mirror(), name="admission-mirror-load")
    _mirror_tasks.add(task)
    task.add_done_callback(_mirror_tasks.discard)


# ── on_probe_done: who wants to hear that a probe finished ──────
#
# S2-12 registers `agent_metrics.note_seen` here and S2-23 its well-known
# manifest fetch, so neither edits `run_probe`. The contract:
#   - a listener is SYNC and called as listener(agent_id, ok, at_epoch_seconds);
#   - it is called once per probe, after the probe's verdict is persisted;
#   - its exceptions are caught and logged, and never change the probe result
#     or stop the other listeners;
#   - registration happens from app/main.py's lifespan, never at import.

ProbeListener = Callable[[str, bool, float], None]  # (agent_id, ok, at_epoch_seconds)

_listeners: list[ProbeListener] = []


def on_probe_done(listener: ProbeListener) -> None:
    """Register `listener` for every finished probe. Idempotent for the same callable."""
    if listener not in _listeners:
        _listeners.append(listener)


def clear_probe_listeners() -> None:
    """Drop every listener. For tests, and for a lifespan that re-registers."""
    _listeners.clear()


def _notify_probe_done(agent_id: str, ok: bool, at: float) -> None:
    for listener in list(_listeners):
        try:
            listener(agent_id, ok, at)
        except Exception:
            logger.exception("admission: probe listener failed: agent_id=%s listener=%r", agent_id, listener)


def reset_all() -> None:
    """Forget every piece of this module's process state. Tests only (conftest `fresh_admission`)."""
    global _store, _mirror_loaded, _mirror_last_attempt, _callbacks_open
    _store = None
    _callbacks_open = False
    _mirror.clear()
    _mirror_loaded = False
    _mirror_last_attempt = -math.inf
    _mirror_tasks.clear()
    _listeners.clear()
    _reset_probe_state()


# ── the probe's dispatch checks ─────────────────────────────────
#
# The probe goes through `ExternalHttpWorker` — the same envelope, signing,
# SSRF pin, 1 MiB cap, identity-only encoding and no-redirect rule as a paid
# step — so "passed admission" and "can be dispatched to" cannot disagree. A
# separate HTTP client would drift from it.

# OD-B8: the timed probe's deadline. The paid step keeps its 100 s; a probe is
# a one-line answer, and the whole probe must fit Vercel's 120 s proxy limit.
PROBE_DEADLINE_SECONDS = 30.0
# D-14: the forged probe runs only after a passing signed probe, so the agent
# is warm, and its answer is advisory; 10 s is ample and keeps the total down.
FORGED_PROBE_DEADLINE_SECONDS = 10.0
# What the probe asks. Tiny, because an agent that does not check signatures
# will run the forged probe as real work on its operator's model bill.
PROBE_INTENT = (
    "Orizon admission probe. Answer with the documented operator response: "
    "a JSON object with a non-empty string `summary`."
)
PROBE_RATIONALE = "Conformance check. No buyer, no payment."
# OD-B2: whether refusing a forged signature is part of passing. Advisory in
# Week 1, because reference agent v1 accepts unsigned dispatch until its
# operator pins our signer; a gate from Week 4 (S2-42).
SIGNATURE_CHECK_GATES = False

# The dispatch failures that mean an answer DID arrive, so the signed probe
# itself got through and the envelope check is what failed.
_ENVELOPE_RULES = frozenset({"invalid_response"})
# The checks whose `ok` decides a probe. `signature_enforced` joins them only
# when SIGNATURE_CHECK_GATES is on.
GATING_CHECKS: tuple[str, ...] = ("signed_probe", "envelope", "timeout_ms", "size_bytes", "stellar_toml")

SendResult = tuple[dict[str, Any] | None, ReplyMeta | None, ExternalDispatchError | None, float]


class ProbeTransport(Protocol):
    """How a probe envelope reaches the agent. Push (HTTP POST) now; S2-40 adds pull."""

    async def warm_up(self, endpoint_url: str, deadline_seconds: float) -> int | None:
        """Wake the agent before the timed probe; the status it answered with, or None. Never raises."""
        ...

    def worker_for(self, agent_id: str, endpoint_url: str) -> ExternalHttpWorker:
        """The worker that builds the envelope (and, for push, sends it)."""
        ...

    async def send(
        self,
        worker: ExternalHttpWorker,
        body: bytes,
        headers: dict[str, str],
        dispatch_id: str,
        deadline_seconds: float,
    ) -> SendResult:
        """(parsed output or None, reply meta, the dispatch error or None, elapsed seconds)."""
        ...


class PushProbeTransport:
    """The probe over the paid dispatch path itself: `ExternalHttpWorker._dispatch`.

    `client` is for tests, which put a fake endpoint under the REAL pin
    (`_PinnedAddressTransport` over `httpx.MockTransport`). Production passes
    none, and the worker builds the pinned client a paid step gets.
    """

    def __init__(self, client: httpx.AsyncClient | None = None, warmup: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = client
        self._warmup = warmup

    async def warm_up(self, endpoint_url: str, deadline_seconds: float) -> int | None:
        """One un-judged GET of the endpoint, to wake a host that sleeps when idle (D-15). Never raises.

        Over the bare pinned transport, never an `httpx.AsyncClient`: the
        client logs every request's full URL at INFO, follows no pin of ours
        through a proxy, and would read a body nobody needs. Only the status
        comes back; the body is never read.
        """
        transport = self._warmup or _PinnedAddressTransport(httpx.AsyncHTTPTransport())

        async def _get() -> int:
            request = httpx.Request(
                "GET", endpoint_url, headers={"User-Agent": "orizon-admission/1", "Accept-Encoding": "identity"}
            )
            response = await transport.handle_async_request(request)
            try:
                return response.status_code
            finally:
                await response.aclose()

        try:
            return await asyncio.wait_for(_get(), deadline_seconds)
        except Exception as exc:
            # The class only: the endpoint URL can carry a credential.
            logger.info("admission: warm-up GET got no answer error=%s", type(exc).__name__)
            return None
        finally:
            if self._warmup is None:
                await transport.aclose()

    def worker_for(self, agent_id: str, endpoint_url: str) -> ExternalHttpWorker:
        return ExternalHttpWorker(agent_id, f"external.{agent_id}", endpoint_url, client=self._client)

    async def send(
        self,
        worker: ExternalHttpWorker,
        body: bytes,
        headers: dict[str, str],
        dispatch_id: str,
        deadline_seconds: float,
    ) -> SendResult:
        started = time.monotonic()
        try:
            output = await worker._dispatch(body, headers, dispatch_id, deadline_seconds=deadline_seconds)
        except ExternalDispatchError as err:
            return None, worker.last_reply, err, time.monotonic() - started
        return output, worker.last_reply, None, time.monotonic() - started


def _unsigned_checks() -> dict[str, Any]:
    """Every dispatch check failed `platform_unsigned`: this deployment has no usable dispatch key.

    Fail closed, and send nothing: an unsigned probe must never be recorded as
    a passed signed one.
    """
    failed = {"ok": False, "rule": "platform_unsigned"}
    return {
        "signed_probe": {**failed, "status": None, "signed": False, "dispatch_id": None},
        "envelope": {**failed, "content_type": None, "echoed_dispatch_id": None},
        "timeout_ms": {**failed, "elapsed_ms": 0, "limit_ms": int(PROBE_DEADLINE_SECONDS * 1000)},
        "size_bytes": {**failed, "bytes": None, "limit": MAX_RESPONSE_BYTES},
        "signature_enforced": {"ok": None, "advisory": not SIGNATURE_CHECK_GATES, "status": None},
    }


def _envelope_check(
    output: dict[str, Any] | None, meta: ReplyMeta | None, err: ExternalDispatchError | None
) -> dict[str, Any]:
    """Whether the reply was the documented operator response.

    `ok` is None — not judged — when no reply body arrived at all (the signed
    probe already names why). An `invalid_response` names the contract's own
    finer rule (`not_json`, `content_coding`, `summary_missing`, …). A reply
    that echoed a `dispatch_id` must echo ours; one that echoed none passes,
    because reference agent v1 does not echo it.
    """
    check: dict[str, Any] = {
        "ok": None,
        "rule": None,
        "content_type": meta.content_type if meta else None,
        "echoed_dispatch_id": meta.echoed_dispatch_id if meta else None,
    }
    if err is not None:
        if err.rule in _ENVELOPE_RULES:
            check.update(ok=False, rule=err.inner_rule or err.rule)
        return check
    if output is None:  # pragma: no cover — a dispatch returns output or raises
        return check
    if check["echoed_dispatch_id"] is False:
        check.update(ok=False, rule="dispatch_id_mismatch")
        return check
    check["ok"] = True
    return check


async def _forged_signature_check(
    worker: ExternalHttpWorker, endpoint_url: str, transport: ProbeTransport
) -> dict[str, Any]:
    """Send the probe again, signed by a random key while naming our real signer (D-14).

    A 401 or 403 means the agent verified the signature: `ok` True. Any
    answer it accepted (2xx, even a malformed one) means it took a forgery:
    `ok` False. A 5xx, a 429, a timeout or a dead connection proves neither:
    `ok` None. Advisory while SIGNATURE_CHECK_GATES is off (OD-B2).
    """
    dispatch_id = secrets.token_hex(8)
    body = worker.build_envelope(
        PROBE_INTENT,
        PROBE_RATIONALE,
        {},
        dispatch_id=dispatch_id,
        deadline_seconds=FORGED_PROBE_DEADLINE_SECONDS,
        probe=True,
    )
    forged = Keypair.random().sign_message(dispatch_message(endpoint_url, body))
    headers = {
        **worker.base_headers(dispatch_id),
        SIGNATURE_HEADER: base64.b64encode(forged).decode("ascii"),
        VERSION_HEADER: DISPATCH_SIG_VERSION,
        SIGNER_HEADER: dispatch_signer_address() or "",
    }
    _output, meta, err, _elapsed = await transport.send(
        worker, body, headers, dispatch_id, FORGED_PROBE_DEADLINE_SECONDS
    )
    status = meta.status if meta else None
    ok: bool | None
    if err is None or err.rule in {"invalid_response", "oversize_response"}:
        ok = False
    elif err.rule == "error_status" and status in (401, 403):
        ok = True
    else:
        ok = None
    return {"ok": ok, "advisory": not SIGNATURE_CHECK_GATES, "status": status}


async def _dispatch_checks(agent_id: str, endpoint_url: str, transport: ProbeTransport) -> dict[str, Any]:
    """The signed probe, then (only if it got through) the forged one. Never raises for an agent's failure.

    Returns the `signed_probe`, `envelope`, `timeout_ms`, `size_bytes` and
    `signature_enforced` checks: rules, statuses, sizes and ids — never a URL,
    a header value of ours or a byte of the reply.
    """
    worker = transport.worker_for(agent_id, endpoint_url)
    dispatch_id = secrets.token_hex(8)
    body = worker.build_envelope(
        PROBE_INTENT,
        PROBE_RATIONALE,
        {},
        dispatch_id=dispatch_id,
        deadline_seconds=PROBE_DEADLINE_SECONDS,
        probe=True,
    )
    signature = sign_dispatch(endpoint_url, body)
    if not signature:
        return _unsigned_checks()
    headers = {**worker.base_headers(dispatch_id), **signature}
    output, meta, err, elapsed = await transport.send(worker, body, headers, dispatch_id, PROBE_DEADLINE_SECONDS)
    rule = err.rule if err else None
    answered = rule is None or rule in _ENVELOPE_RULES
    checks: dict[str, Any] = {
        "signed_probe": {
            "ok": answered,
            "rule": None if answered else rule,
            "status": meta.status if meta else None,
            "signed": True,
            "dispatch_id": dispatch_id,
        },
        "envelope": _envelope_check(output, meta, err),
        "timeout_ms": {
            "ok": rule != "response_timeout",
            "elapsed_ms": round(elapsed * 1000),
            "limit_ms": int(PROBE_DEADLINE_SECONDS * 1000),
        },
        "size_bytes": {
            "ok": rule != "oversize_response",
            "bytes": meta.size_bytes if meta else None,
            "limit": MAX_RESPONSE_BYTES,
        },
    }
    if answered:
        checks["signature_enforced"] = await _forged_signature_check(worker, endpoint_url, transport)
    else:
        checks["signature_enforced"] = {"ok": None, "advisory": not SIGNATURE_CHECK_GATES, "status": None}
    return checks


# ── run_probe: one probe, recorded, and the state moved on its verdict ──

# OD-B8 / D-15: an un-judged warm-up GET (Render's free tier takes about a
# minute to wake), the 30 s timed probe, the 10 s forged probe and the 5 s toml
# fetch, all under one deadline that fits Vercel's 120 s proxy limit.
WARMUP_DEADLINE_SECONDS = 45.0
PROBE_TOTAL_SECONDS = 100.0
# Between two owner or operator probes of one agent. Any probe sets it, the
# bind auto-probe included (OD-B9). Per process; it resets on a restart, and
# the per-client rate limit still holds.
PROBE_COOLDOWN_SECONDS = 60.0
MAX_CONCURRENT_PROBES = 4
# OD-B13: this many failed probes in a row demote a canary or admitted agent.
# A `bound` agent is never demoted by them: it is not routable anyway, and a
# demotion would lock an operator who is still setting up out for 24 h.
DEMOTE_AFTER_FAILURES = 3

ProbeTrigger = Literal["owner", "operator", "bind", "reprobe"]
_COOLDOWN_TRIGGERS: frozenset[str] = frozenset({"owner", "operator"})


class AdmissionDisabled(Exception):
    """ADMISSION_ENABLED is off: no probe runs and no store is built."""


class AgentNotRegistered(Exception):
    """The agent is not on chain, so it has no owner to prove anything."""


class NotBound(Exception):
    """The agent has no endpoint binding to probe."""


class ProbeCooldown(Exception):
    """Too soon after this agent's last probe, or another instance is probing it now."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("probe_cooldown")
        self.retry_after = max(1, math.ceil(retry_after))


class DemotedRecently(Exception):
    """An agent probed sooner than DEMOTION_COOLDOWN_SECONDS after its last demotion (S2-11)."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("demoted_recently")
        self.retry_after = max(1, math.ceil(retry_after))


# A demoted agent's wait before any probe but the operator's (CANON §7),
# rebound or not. A failed re-probe moves probing -> demoted, which re-stamps
# last_demoted_at (the CAS), so the wait restarts (owner ruling).
DEMOTION_COOLDOWN_SECONDS = 86_400.0


def demotion_wait(record: AdmissionRecord | None, now: float) -> float:
    """Seconds until an agent demoted under 24 h ago may be probed again; 0 when it may now. Pure.

    Keyed on `last_demoted_at`, not on the state: an unbind and a rebind take
    a demoted row to `registered` and then `bound` but keep the stamp, and
    must not skip the wait. A `canary` or `admitted` row is exempt: it has
    already been re-admitted, and its daily re-probe must run.
    """
    if record is None or record.state in ROUTABLE_STATES or record.last_demoted_at is None:
        return 0.0
    return max(0.0, DEMOTION_COOLDOWN_SECONDS - (now - record.last_demoted_at))


async def demoted_recently(agent_id: str) -> float:
    """`demotion_wait` for the agent's stored row. The probe route's pre-check, so a 409 spends no nonce."""
    return demotion_wait(await get_admission_store().get(agent_id), time.time())


_in_flight: dict[str, asyncio.Task[tuple[ProbeRecord, AdmissionState]]] = {}
_last_started: dict[str, float] = {}
_probe_times: deque[float] = deque()
# Created lazily, per loop: an asyncio.Semaphore binds to the first loop that
# contends it, and the suite runs one loop per asyncio.run.
_semaphore: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _probe_slots() -> asyncio.Semaphore:
    global _semaphore
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore[0] is not loop:
        _semaphore = (loop, asyncio.Semaphore(MAX_CONCURRENT_PROBES))
    return _semaphore[1]


def cooldown_remaining(agent_id: str) -> float:
    """Seconds until this agent may be probed again by its owner or operator; 0 if now."""
    started = _last_started.get(agent_id)
    if started is None:
        return 0.0
    return max(0.0, PROBE_COOLDOWN_SECONDS - (time.monotonic() - started))


def probes_last_hour() -> int:
    """Probes this process recorded in the last hour, for `/readiness`. Memory only."""
    horizon = time.monotonic() - 3600
    while _probe_times and _probe_times[0] < horizon:
        _probe_times.popleft()
    return len(_probe_times)


def _not_judged() -> dict[str, Any]:
    return {"ok": None, "rule": None}


def _owner_changed_checks() -> dict[str, Any]:
    """The chain owner is no longer the wallet that bound the endpoint: fail without calling the agent."""
    checks: dict[str, Any] = {name: _not_judged() for name in GATING_CHECKS}
    checks["signed_probe"] = {"ok": False, "rule": "owner_changed", "status": None, "signed": False}
    checks["signature_enforced"] = {"ok": None, "advisory": not SIGNATURE_CHECK_GATES, "status": None}
    return checks


def _verdict(checks: dict[str, Any]) -> bool:
    gating = GATING_CHECKS + (("signature_enforced",) if SIGNATURE_CHECK_GATES else ())
    return all(checks.get(name, {}).get("ok") is True for name in gating)


async def _run_checks(
    agent_id: str, endpoint_url: str, owner: str, transport: ProbeTransport, checks: dict[str, Any]
) -> None:
    """Warm-up, the dispatch checks, then the toml proof, filling `checks` as each finishes.

    Filled in place so a probe cut off by the total deadline still records
    what it learned before the cut.
    """
    checks["meta"]["warmup_status"] = await transport.warm_up(endpoint_url, WARMUP_DEADLINE_SECONDS)
    checks.update(await _dispatch_checks(agent_id, endpoint_url, transport))
    # After the dispatch, so the host is warm (D-15).
    checks["stellar_toml"] = await stellar_toml.verify_owner_listed(endpoint_url, owner)


async def _next_state(
    store: AdmissionStore, agent_id: str, before: AdmissionState, working: AdmissionState, checks: dict[str, Any]
) -> tuple[AdmissionState | None, tuple[dict[str, Any], ...]]:
    """(the state to move to, or None to stay; its reasons). Reads the failure streak from the store."""
    now = time.time()
    ok = _verdict(checks)
    if working == "probing":
        if ok:
            return "canary", (_reason("probe_passed", "Passed the admission probe.", now),)
        if before == "demoted":
            return "demoted", (_reason("probe_failed", "Failed the re-probe; still demoted.", now),)
        return "bound", (_reason("probe_failed", "Failed the admission probe; fix it and probe again.", now),)
    # canary / admitted: routable now, so a failure can cost the agent its place.
    if ok:
        return None, ()
    if checks.get("stellar_toml", {}).get("ok") is False:
        detail = "The stellar.toml no longer lists the owner."
        return "demoted", (_reason("stellar_toml_lost", detail, now),)
    earlier = await store.recent_probes(agent_id, limit=DEMOTE_AFTER_FAILURES - 1)
    if len(earlier) == DEMOTE_AFTER_FAILURES - 1 and not any(p.ok for p in earlier):
        detail = "Failed three admission probes in a row."
        return "demoted", (_reason("probe_failed_three_times", detail, now),)
    return None, ()


async def _probe(
    agent_id: str, owner: str, binding_owner: str, endpoint_url: str, trigger: ProbeTrigger, transport: ProbeTransport
) -> tuple[ProbeRecord, AdmissionState]:
    async with _probe_slots():
        store = get_admission_store()
        now = time.time()
        record = await store.get(agent_id) or await store.ensure(agent_id, "bound", now)
        override = False
        if (wait := demotion_wait(record, now)) > 0:
            if trigger != "operator":
                raise DemotedRecently(wait)
            # S11-G: the platform's own key may re-admit at once — say so.
            override = True
            logger.warning("admission: probe agent_id=%s operator_override of the demotion wait", agent_id)
        before: AdmissionState = record.state
        if before == "registered":
            # The binding store says bound; a bind hook that failed left this row behind.
            await store.transition(agent_id, "registered", "bound", now=now)
            before = "bound"
        if before == "probing":
            age = now - record.since
            if age <= STALE_PROBING_SECONDS:
                # Another instance (the deploy overlap) is probing it right now.
                raise ProbeCooldown(STALE_PROBING_SECONDS - age)
            before = "bound"  # its process died mid-probe
            working: AdmissionState = "probing"
        elif before in ("bound", "demoted"):
            if not await store.transition(agent_id, before, "probing", now=now):
                raise ProbeCooldown(1)
            working = "probing"
        else:
            working = before
        _set_mirror(agent_id, working, now, record.endpoint_sha256)

        started = time.monotonic()
        checks: dict[str, Any] = {"meta": {"trigger": trigger, "warmup_status": None, "rule": None}}
        if override:
            checks["meta"]["override"] = "operator_override"
        if binding_owner != owner:
            checks.update(_owner_changed_checks())
        else:
            try:
                await asyncio.wait_for(
                    _run_checks(agent_id, endpoint_url, owner, transport, checks), PROBE_TOTAL_SECONDS
                )
            except TimeoutError:
                checks["meta"]["rule"] = "probe_deadline"
                for name in GATING_CHECKS:
                    if checks.get(name, {}).get("ok") is not True:
                        checks[name] = {**checks.get(name, {}), "ok": False, "rule": "probe_deadline"}
        checks["meta"]["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        ok = _verdict(checks)

        new, reasons = await _next_state(store, agent_id, before, working, checks)
        at = time.time()
        expected = working if new is not None else None
        digest = endpoint_digest(endpoint_url) if new == "canary" else None
        probe = ProbeRecord(agent_id=agent_id, at=at, ok=ok, checks=checks)
        # D-8: the probe is recorded whether or not the CAS wins.
        probe_id, applied = await store.record_probe(
            agent_id, probe, expected=expected, new=new, reasons=reasons, endpoint_sha256=digest
        )
        # Whether the state change landed is known only after the write, so it
        # rides on the returned record, not the stored one.
        meta = {**checks["meta"], "state_applied": applied if new is not None else None}
        recorded = replace(probe, id=probe_id, checks={**checks, "meta": meta})
        _probe_times.append(time.monotonic())
        try:
            await _mirror_from_store(agent_id)
        except Exception as exc:
            logger.warning(
                "admission: mirror refresh failed after a probe agent_id=%s error=%s", agent_id, type(exc).__name__
            )
            _set_mirror(
                agent_id, new if (new and applied) else ("bound" if working == "probing" else working), at, None
            )
        state = state_of(agent_id)
        logger.info(
            "admission: probe agent_id=%s trigger=%s ok=%s state=%s applied=%s", agent_id, trigger, ok, state, applied
        )
        _notify_probe_done(agent_id, ok, at)
        return recorded, state


async def run_probe(
    agent_id: str, *, trigger: ProbeTrigger, transport: ProbeTransport | None = None
) -> tuple[ProbeRecord, AdmissionState]:
    """Probe one bound agent, record the probe, and move its state on the verdict.

    Raises AdmissionDisabled (flag off), ProbeCooldown (too soon, or being
    probed elsewhere), DemotedRecently (demoted under 24 h ago; never for the
    operator trigger), AgentNotRegistered, NotBound, OwnerLookupError (chain
    unreadable) and StoreUnavailable. An agent's own failure never raises: it
    is a recorded probe with `ok` false. One probe per agent at a time: a
    second caller while one runs gets the same result.
    """
    if not settings.admission_enabled:
        raise AdmissionDisabled()
    running = _in_flight.get(agent_id)
    if running is not None and trigger not in _COOLDOWN_TRIGGERS:
        return await asyncio.shield(running)
    if trigger in _COOLDOWN_TRIGGERS and (wait := cooldown_remaining(agent_id)) > 0:
        raise ProbeCooldown(wait)
    if running is not None:
        return await asyncio.shield(running)
    owner = await external_binding.resolve_owner(agent_id)
    if owner is None:
        raise AgentNotRegistered(agent_id)
    binding = await get_binding_store().get(agent_id)
    if binding is None:
        raise NotBound(agent_id)
    running = _in_flight.get(agent_id)  # another caller may have started one while we read the chain
    if running is not None:
        return await asyncio.shield(running)
    _last_started[agent_id] = time.monotonic()
    task = asyncio.ensure_future(
        _probe(agent_id, owner, binding.owner, binding.endpoint_url, trigger, transport or PushProbeTransport())
    )
    _in_flight[agent_id] = task
    task.add_done_callback(lambda _t: _in_flight.pop(agent_id, None))
    # Shielded: a caller that hangs up does not cancel a probe half-recorded.
    try:
        return await asyncio.shield(task)
    except DemotedRecently:
        # No probe ran, so none starts the owner's minute.
        _last_started.pop(agent_id, None)
        raise


# The bind auto-probes still running, held so they are not collected mid-run
# and so shutdown can stop them.
_auto_tasks: set[asyncio.Task[None]] = set()


async def _auto_probe(agent_id: str) -> None:
    try:
        await run_probe(agent_id, trigger="bind")
    except Exception as exc:
        # The class only: nothing about the endpoint reaches the log.
        logger.info("admission: bind probe skipped agent_id=%s reason=%s", agent_id, type(exc).__name__)


def auto_probe(agent_id: str) -> None:
    """Probe a just-bound agent in the background (OD-B9). Never raises, never waits.

    Only with OD-B13's rule, under which a failure from `bound` stays `bound`:
    binding before the agent or its stellar.toml is up costs nothing but a
    recorded failed probe. The probe stamps the cooldown, so the owner's next
    probe waits the usual minute. A no-op while the flag is off, outside a
    running loop, and while this agent is already being probed.
    """
    if not settings.admission_enabled or agent_id in _in_flight:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_auto_probe(agent_id), name="admission-bind-probe")
    _auto_tasks.add(task)
    task.add_done_callback(_auto_tasks.discard)


# ── the lazy re-probe (S2-11, D8) ───────────────────────────────
#
# After each decompose's admission read, never on a timer: a timer would wake
# a suspended Neon compute while the API is idle (PR #128). A demoted agent is
# re-probed once its 24 h are up, and a canary or admitted one once its last
# probe is 24 h old, so an endpoint that went bad between plans is caught
# without a buyer's step. Each agent at most once per REPROBE_SPACING_SECONDS
# by this process, so a busy planner does not probe one agent per request
# while its probe is failing to land.
REPROBE_AFTER_SECONDS = 86_400.0
REPROBE_SPACING_SECONDS = 3_600.0
# The attempt record is bounded: past this many agents, the oldest attempts
# are forgotten (they are at worst retried an hour early).
MAX_REPROBE_ATTEMPTS = 4_096

_reprobe_attempts: dict[str, float] = {}
# Set by `stop()`, so a decompose finishing during shutdown starts no probe
# the shutdown would not cancel; cleared by the next start.
_closing = False


def _reprobe_is_due(record: AdmissionRecord, now: float) -> bool:
    if record.state == "demoted":
        return record.last_demoted_at is not None and demotion_wait(record, now) == 0.0
    if record.state in ROUTABLE_STATES:
        return record.last_probe_at is None or now - record.last_probe_at >= REPROBE_AFTER_SECONDS
    return False


async def _reprobe(agent_id: str) -> None:
    try:
        await run_probe(agent_id, trigger="reprobe")
    except Exception as exc:
        # The class only: nothing about the endpoint reaches the log.
        logger.info("admission: re-probe skipped agent_id=%s reason=%s", agent_id, type(exc).__name__)


def refresh_due(rows: Mapping[str, AdmissionRecord], now: float | None = None) -> list[str]:
    """Start a background re-probe of every agent in `rows` that is due one; the ids started, sorted.

    Never raises, never waits, and starts nothing while the flag is off,
    after shutdown, or outside a running loop. The probes are held in
    `_auto_tasks`, so `stop()` cancels them.
    """
    if not settings.admission_enabled or _closing:
        return []
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return []
    at = time.time() if now is None else now
    started: list[str] = []
    for agent_id in sorted(rows):
        if not _reprobe_is_due(rows[agent_id], at) or agent_id in _in_flight:
            continue
        last = _reprobe_attempts.get(agent_id)
        if last is not None and at - last < REPROBE_SPACING_SECONDS:
            continue
        _reprobe_attempts.pop(agent_id, None)
        _reprobe_attempts[agent_id] = at
        while len(_reprobe_attempts) > MAX_REPROBE_ATTEMPTS:
            del _reprobe_attempts[next(iter(_reprobe_attempts))]
        task = loop.create_task(_reprobe(agent_id), name="admission-reprobe")
        _auto_tasks.add(task)
        task.add_done_callback(_auto_tasks.discard)
        started.append(agent_id)
    return started


async def stop() -> None:
    """Cancel every probe and lazy mirror load still running. Lifespan shutdown, before the store closes.

    A probe cut off here leaves its row in `probing`, which reads as `bound`
    once STALE_PROBING_SECONDS pass: the next process can probe it again.
    """
    global _callbacks_open, _closing
    _callbacks_open = False
    _closing = True
    tasks: list[asyncio.Task[Any]] = [t for t in (*_auto_tasks, *_in_flight.values(), *_mirror_tasks) if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=5)


def _reset_probe_state() -> None:
    global _semaphore, _closing
    _auto_tasks.clear()
    _reprobe_attempts.clear()
    _closing = False
    _in_flight.clear()
    _last_started.clear()
    _probe_times.clear()
    _semaphore = None
