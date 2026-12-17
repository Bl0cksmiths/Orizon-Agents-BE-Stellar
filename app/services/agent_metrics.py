"""Selection metrics: the dispatch records, the chain events and the per-agent numbers (S2-12).

Selection needs measured signals — delivery success, p90 delivery time,
upheld disputes, liveness and settled value — that come "only from dispatch
records and escrow receipts, never from what an agent declares" (SOW §7.1).
Until now none of it was stored: failure streaks lived in process memory and
earnings were re-scanned from an RPC that forgets after about seven days.

Four tables, created on first use (no migration tool, like every store here):

  - `chain_events`: every event of the watched contracts, one row per
    (contract, RPC event id), filed under its contract's kind (R-14, R-15);
  - `chain_cursor`: how far the ingester has read each contract;
  - `dispatch_outcomes`: one row per step actually sent to an agent, with its
    outcome, failure class and latency; pruned after 90 days;
  - `agent_metrics`: one row per agent, derived from the two above over a
    30-day window. It is a cache; the two tables above are the truth.

Neon: nothing here runs on a timer. Rows are written when a run dispatches a
step, when the ingester has new events to store, and when either of those
asks for an agent's row to be refreshed — all of them activity.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ..config import settings
from .pg_schema import create_schema
from .store_errors import outage_boundary

if TYPE_CHECKING:
    # Annotations only: the ingester imports this module to store its rows, so
    # a runtime import back would be a cycle.
    from .chain_ingest import ChainEventRow

logger = logging.getLogger(__name__)

# How this store is named when its database cannot be reached (store_errors).
STORE_NAME = "selection metrics"

# The metric window: a row counts what happened in the last 30 days.
WINDOW_DAYS = 30
WINDOW_SECONDS = WINDOW_DAYS * 86_400.0

# Dispatch outcomes are kept for 90 days, three windows, and pruned on the
# write path at most once an hour: never on a timer of their own.
OUTCOME_RETENTION_SECONDS = 90 * 86_400.0
PRUNE_INTERVAL_SECONDS = 3_600.0

# A dispatch outcome's failure class: `execution_svc._FAILURE_CLASS_RE`'s
# vocabulary, enforced again by the table.
FAILURE_CLASS_PATTERN = "^[a-z][a-z0-9_]{0,31}$"

Outcome = Literal["delivered", "failed"]
Executor = Literal["built_in", "external"]
Transport = Literal["push", "pull"]


@dataclass(frozen=True)
class DispatchOutcome:
    """One step this platform sent to an agent, and how it ended.

    Only dispatched steps: a step refused at execute, one whose agent could not
    be resolved and one that could not be attempted were never asked of the
    agent, and are never recorded (ADR 0005 D5).
    """

    agent_id: str
    task_id: str | None
    plan_id: str | None
    step_index: int | None
    at: float  # epoch seconds, when the step ended
    outcome: Outcome
    failure_class: str | None  # None exactly when delivered
    latency_ms: int
    deadline_ms: int
    executor: Executor
    transport: Transport = "push"


@dataclass(frozen=True)
class AgentMetrics:
    """One agent's measured signals over the last `window_days`.

    `updated_at` is when they were last derived; 0.0 means never (a row made
    by `ensure_rows` or by a liveness touch), which every reader treats as
    stale. `settled_stroops` is an exact integer, never a float.
    """

    agent_id: str
    window_days: int
    dispatches: int
    delivered: int
    fail_by_class: dict[str, int]
    p90_ms: int | None
    upheld_disputes: int
    disputes: int
    settled_jobs: int
    settled_stroops: int
    last_seen_at: float | None
    last_claim_at: float | None
    updated_at: float


@dataclass(frozen=True)
class StoredCursor:
    """How far the ingester has stored one contract."""

    contract: str
    last_ledger: int
    paging_token: str | None
    updated_at: float


class MetricsStore(Protocol):
    """The four tables, in Postgres or in memory."""

    async def load_cursors(self) -> dict[str, StoredCursor]:
        """Every stored cursor, by contract."""
        ...

    async def append_events(
        self, rows: Sequence[ChainEventRow], *, contract: str, last_ledger: int, paging_token: str | None
    ) -> int:
        """Store `rows` (each once) and move `contract`'s cursor, in one transaction.

        Returns how many rows were new. The cursor never moves backwards.
        """
        ...

    async def put_cursor(self, contract: str, last_ledger: int, paging_token: str | None) -> None:
        """Move a cursor with no rows (an idle checkpoint); never backwards."""
        ...

    async def count_events(self, contract: str) -> int: ...

    async def record_outcomes(self, outcomes: Sequence[DispatchOutcome]) -> None:
        """Append dispatch outcomes, pruning those past 90 days at most hourly."""
        ...

    async def count_outcomes(self, agent_id: str) -> int: ...

    async def upsert_metrics(self, metrics: AgentMetrics) -> AgentMetrics:
        """Write one derived row and return it as stored.

        `last_seen_at` only ever moves forward, and `last_claim_at` (the pull
        lane's) is never touched by a derivation.
        """
        ...

    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AgentMetrics]:
        """The rows that exist for `agent_ids`; a missing agent is simply absent."""
        ...

    async def ensure_rows(self, agent_ids: Sequence[str]) -> int:
        """Add a never-computed row for each agent that has none; returns how many.

        Never overwrites or deletes a row.
        """
        ...

    async def close(self) -> None: ...


# Caps for the in-memory store: a DB-less demo or test run must not grow
# without bound. Sized from a busy testnet month: a few hundred events, a few
# thousand dispatches, the whole agent registry.
_MAX_MEMORY_EVENTS = 20_000
_MAX_MEMORY_OUTCOMES = 20_000
_MAX_MEMORY_AGENTS = 2_000


class InMemoryMetricsStore:
    """The four tables in process memory, for the hermetic suite and a DB-less demo.

    Same contract as the Postgres store, bounded: past a cap the oldest event,
    outcome or least recently written row goes. Nothing here survives a
    restart, and the boot line says so (`get_metrics_store`).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        max_events: int = _MAX_MEMORY_EVENTS,
        max_outcomes: int = _MAX_MEMORY_OUTCOMES,
        max_agents: int = _MAX_MEMORY_AGENTS,
    ) -> None:
        self._clock = clock
        self._max_events = max_events
        self._max_agents = max_agents
        self.events: OrderedDict[tuple[str, str], ChainEventRow] = OrderedDict()
        self.cursors: dict[str, StoredCursor] = {}
        self.outcomes: deque[DispatchOutcome] = deque(maxlen=max_outcomes)
        self.metrics: OrderedDict[str, AgentMetrics] = OrderedDict()
        self._pruned_at: float | None = None

    async def load_cursors(self) -> dict[str, StoredCursor]:
        return dict(self.cursors)

    async def append_events(
        self, rows: Sequence[ChainEventRow], *, contract: str, last_ledger: int, paging_token: str | None
    ) -> int:
        added = 0
        for row in rows:
            key = (row.contract, row.event_id)
            if key in self.events:
                continue
            self.events[key] = row
            added += 1
            while len(self.events) > self._max_events:
                self.events.popitem(last=False)
        self._move_cursor(contract, last_ledger, paging_token)
        return added

    async def put_cursor(self, contract: str, last_ledger: int, paging_token: str | None) -> None:
        self._move_cursor(contract, last_ledger, paging_token)

    def _move_cursor(self, contract: str, last_ledger: int, paging_token: str | None) -> None:
        current = self.cursors.get(contract)
        if current is not None and current.last_ledger > last_ledger:
            self.cursors[contract] = replace(current, updated_at=self._clock())
            return
        self.cursors[contract] = StoredCursor(contract, last_ledger, paging_token, self._clock())

    async def count_events(self, contract: str) -> int:
        return sum(1 for c, _ in self.events if c == contract)

    async def record_outcomes(self, outcomes: Sequence[DispatchOutcome]) -> None:
        now = self._clock()
        if self._pruned_at is None or now - self._pruned_at >= PRUNE_INTERVAL_SECONDS:
            self._pruned_at = now
            cutoff = now - OUTCOME_RETENTION_SECONDS
            kept = [o for o in self.outcomes if o.at >= cutoff]
            self.outcomes.clear()
            self.outcomes.extend(kept)
        self.outcomes.extend(outcomes)

    async def count_outcomes(self, agent_id: str) -> int:
        return sum(1 for o in self.outcomes if o.agent_id == agent_id)

    async def upsert_metrics(self, metrics: AgentMetrics) -> AgentMetrics:
        current = self.metrics.get(metrics.agent_id)
        stored = replace(
            metrics,
            last_seen_at=_later(current.last_seen_at if current else None, metrics.last_seen_at),
            last_claim_at=current.last_claim_at if current else None,
        )
        self._put_row(stored)
        return stored

    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AgentMetrics]:
        return {a: self.metrics[a] for a in agent_ids if a in self.metrics}

    async def ensure_rows(self, agent_ids: Sequence[str]) -> int:
        added = 0
        for agent_id in dict.fromkeys(agent_ids):
            if agent_id not in self.metrics:
                self._put_row(_never_computed(agent_id))
                added += 1
        return added

    def _put_row(self, row: AgentMetrics) -> None:
        self.metrics[row.agent_id] = row
        self.metrics.move_to_end(row.agent_id)
        while len(self.metrics) > self._max_agents:
            self.metrics.popitem(last=False)

    async def close(self) -> None:
        """Nothing to hand back: there is no pool, and the rows are the store."""


def _later(a: float | None, b: float | None) -> float | None:
    """Postgres GREATEST: the larger of two, ignoring a missing one."""
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _never_computed(agent_id: str) -> AgentMetrics:
    """A zero row dated at the epoch: present, and stale to every reader."""
    return AgentMetrics(
        agent_id=agent_id,
        window_days=WINDOW_DAYS,
        dispatches=0,
        delivered=0,
        fail_by_class={},
        p90_ms=None,
        upheld_disputes=0,
        disputes=0,
        settled_jobs=0,
        settled_stroops=0,
        last_seen_at=None,
        last_claim_at=None,
        updated_at=0.0,
    )


# Pool sizing, from binding_store and dispute_store for their reasons. min_size=0
# so an idle process holds no connection (and a woken one no dead socket);
# max_size=2 because this pool is shared by the ingester, the outcome writer
# and the refreshes, and the whole service has one small connection budget.
# Every wait is bounded, the acquire longer than the command it waits on.
# Idle connections close after 60 s: whether Neon counts an open idle
# connection as activity is not documented, so none is left open for long.
_POOL_MIN_SIZE = 0
_POOL_MAX_SIZE = 2
_POOL_CONNECT_TIMEOUT = 10.0
_POOL_COMMAND_TIMEOUT = 10.0
_POOL_ACQUIRE_TIMEOUT = 15.0
_POOL_MAX_INACTIVE_SECONDS = 60.0

# Created on first use, in one transaction under this store's DDL lock
# (pg_schema). Departures from CANON §4, decided in OD-B7:
#   - `chain_events` is keyed by (contract, RPC event id), not (contract,
#     tx_hash, topic, ledger), which would drop the second of two payouts to
#     one agent in one settle (R-14);
#   - `kind` files each row under the setting that named its contract, so
#     same-topic events of the ledger and the escrow never mix (R-15) and a
#     rotated contract id keeps its rows' kind; `agent_id` is the agent the
#     event names, for the per-agent reads;
#   - `dispatch_outcomes` is the per-dispatch source `agent_metrics` is
#     derived from: a 30-day window and a p90 cannot be kept in one row.
# `chain_events` keeps every row indefinitely: outliving the RPC's window is
# the point, and it is a few thousand rows a month.
_CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS chain_events (
    id        BIGSERIAL PRIMARY KEY,
    contract  TEXT NOT NULL,
    kind      TEXT NOT NULL CHECK (kind IN ('escrow_v2', 'ledger_v2', 'escrow_v3', 'escrow_v3_usdc', 'ledger_v3')),
    event_id  TEXT NOT NULL,
    ledger    INT NOT NULL,
    tx_hash   TEXT NOT NULL,
    topic     TEXT[] NOT NULL,
    data      JSONB NOT NULL,
    at        DOUBLE PRECISION NOT NULL,
    agent_id  TEXT,
    UNIQUE (contract, event_id)
);
CREATE INDEX IF NOT EXISTS chain_events_agent_idx
    ON chain_events (kind, agent_id, at) WHERE agent_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS chain_events_contract_ledger_idx ON chain_events (contract, ledger);
CREATE INDEX IF NOT EXISTS chain_events_authd_idx
    ON chain_events (contract, (data->>0)) WHERE topic[1] = 'authd';

CREATE TABLE IF NOT EXISTS chain_cursor (
    contract      TEXT PRIMARY KEY,
    last_ledger   INT NOT NULL,
    paging_token  TEXT,
    updated_at    DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatch_outcomes (
    id             BIGSERIAL PRIMARY KEY,
    agent_id       TEXT NOT NULL,
    task_id        TEXT,
    plan_id        TEXT,
    step_index     INT,
    at             DOUBLE PRECISION NOT NULL,
    outcome        TEXT NOT NULL CHECK (outcome IN ('delivered', 'failed')),
    failure_class  TEXT CHECK (failure_class ~ '^[a-z][a-z0-9_]{0,31}$'),
    latency_ms     INT NOT NULL CHECK (latency_ms >= 0),
    deadline_ms    INT NOT NULL CHECK (deadline_ms > 0),
    executor       TEXT NOT NULL CHECK (executor IN ('built_in', 'external')),
    transport      TEXT NOT NULL DEFAULT 'push' CHECK (transport IN ('push', 'pull')),
    CHECK ((outcome = 'delivered') = (failure_class IS NULL))
);
CREATE INDEX IF NOT EXISTS dispatch_outcomes_agent_at_idx ON dispatch_outcomes (agent_id, at DESC);
CREATE INDEX IF NOT EXISTS dispatch_outcomes_at_idx ON dispatch_outcomes (at);

CREATE TABLE IF NOT EXISTS agent_metrics (
    agent_id         TEXT PRIMARY KEY,
    window_days      INT NOT NULL,
    dispatches       INT NOT NULL DEFAULT 0,
    delivered        INT NOT NULL DEFAULT 0,
    fail_by_class    JSONB NOT NULL DEFAULT '{}'::jsonb,
    p90_ms           INT,
    upheld_disputes  INT NOT NULL DEFAULT 0,
    disputes         INT NOT NULL DEFAULT 0,
    settled_jobs     INT NOT NULL DEFAULT 0,
    settled_stroops  NUMERIC(39, 0) NOT NULL DEFAULT 0,
    last_seen_at     DOUBLE PRECISION,
    last_claim_at    DOUBLE PRECISION,
    updated_at       DOUBLE PRECISION NOT NULL
);
"""

# One statement for a whole page: the rows travel as one JSON array, so a
# 5,000-row flush is one round trip. A re-read page conflicts and is skipped.
_INSERT_EVENTS_SQL = """
INSERT INTO chain_events (contract, kind, event_id, ledger, tx_hash, topic, data, at, agent_id)
SELECT r.contract, r.kind, r.event_id, r.ledger, r.tx_hash,
       ARRAY(SELECT jsonb_array_elements_text(r.topic)), r.data, r.at, r.agent_id
FROM jsonb_to_recordset($1::jsonb) AS r(
    contract TEXT, kind TEXT, event_id TEXT, ledger INT, tx_hash TEXT,
    topic JSONB, data JSONB, at DOUBLE PRECISION, agent_id TEXT
)
ON CONFLICT (contract, event_id) DO NOTHING
"""

# Never backwards: across a deploy two processes ingest for a minute, and the
# one behind must not drag the stored cursor back. The token follows the ledger.
_UPSERT_CURSOR_SQL = """
INSERT INTO chain_cursor (contract, last_ledger, paging_token, updated_at)
VALUES ($1, $2, $3, $4)
ON CONFLICT (contract) DO UPDATE SET
    paging_token = CASE WHEN EXCLUDED.last_ledger >= chain_cursor.last_ledger
                        THEN EXCLUDED.paging_token ELSE chain_cursor.paging_token END,
    last_ledger = GREATEST(chain_cursor.last_ledger, EXCLUDED.last_ledger),
    updated_at = EXCLUDED.updated_at
"""

_INSERT_OUTCOMES_SQL = """
INSERT INTO dispatch_outcomes (agent_id, task_id, plan_id, step_index, at, outcome, failure_class,
                               latency_ms, deadline_ms, executor, transport)
SELECT r.agent_id, r.task_id, r.plan_id, r.step_index, r.at, r.outcome, r.failure_class,
       r.latency_ms, r.deadline_ms, r.executor, r.transport
FROM jsonb_to_recordset($1::jsonb) AS r(
    agent_id TEXT, task_id TEXT, plan_id TEXT, step_index INT, at DOUBLE PRECISION, outcome TEXT,
    failure_class TEXT, latency_ms INT, deadline_ms INT, executor TEXT, transport TEXT
)
"""

# The only DELETE this ticket issues: dispatch outcomes past their 90 days.
_PRUNE_OUTCOMES_SQL = "DELETE FROM dispatch_outcomes WHERE at < $1"

# A derived row. `last_seen_at` only moves forward and `last_claim_at`, the
# pull lane's, is never named, so a derivation can lower neither.
_UPSERT_METRICS_SQL = """
INSERT INTO agent_metrics (agent_id, window_days, dispatches, delivered, fail_by_class, p90_ms,
                           upheld_disputes, disputes, settled_jobs, settled_stroops, last_seen_at, updated_at)
VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, $10, $11, $12)
ON CONFLICT (agent_id) DO UPDATE SET
    window_days = EXCLUDED.window_days,
    dispatches = EXCLUDED.dispatches,
    delivered = EXCLUDED.delivered,
    fail_by_class = EXCLUDED.fail_by_class,
    p90_ms = EXCLUDED.p90_ms,
    upheld_disputes = EXCLUDED.upheld_disputes,
    disputes = EXCLUDED.disputes,
    settled_jobs = EXCLUDED.settled_jobs,
    settled_stroops = EXCLUDED.settled_stroops,
    last_seen_at = GREATEST(agent_metrics.last_seen_at, EXCLUDED.last_seen_at),
    updated_at = EXCLUDED.updated_at
RETURNING *
"""

# A missing agent gets a zero row dated at the epoch; an existing row is left
# exactly as it is. Nothing in this module deletes a metrics row.
_ENSURE_ROWS_SQL = """
INSERT INTO agent_metrics (agent_id, window_days, updated_at)
SELECT DISTINCT a, $2::int, 0 FROM unnest($1::text[]) AS a
ON CONFLICT (agent_id) DO NOTHING
"""

_SELECT_METRICS_SQL = "SELECT * FROM agent_metrics WHERE agent_id = ANY($1::text[])"
_SELECT_CURSORS_SQL = "SELECT contract, last_ledger, paging_token, updated_at FROM chain_cursor"
_COUNT_EVENTS_SQL = "SELECT count(*) FROM chain_events WHERE contract = $1"
_COUNT_OUTCOMES_SQL = "SELECT count(*) FROM dispatch_outcomes WHERE agent_id = $1"


def _import_asyncpg() -> Any:
    """Import the driver at first Postgres use, never at module import (binding_store's reason)."""
    try:
        import asyncpg
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "DATABASE_URL is set but asyncpg is not installed, so selection metrics cannot be "
            "stored. Install it (`pip install -r requirements.txt`) or clear DATABASE_URL to "
            "fall back to the in-memory store."
        ) from exc
    return asyncpg


def _affected(status: str) -> int:
    """The row count of an asyncpg command status such as `INSERT 0 3`."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except ValueError:
        return 0


class PostgresMetricsStore:
    """The four tables in Postgres. The pool and the tables are made lazily, so
    constructing the store, booting and importing all stay offline."""

    def __init__(self, dsn: str, *, clock: Callable[[], float] = time.time) -> None:
        self._dsn = dsn
        self._clock = clock
        self._pool: Any | None = None
        self._ready = False
        self._lock = asyncio.Lock()
        self._pruned_at: float | None = None

    async def _ready_pool(self) -> Any:
        if self._ready and self._pool is not None:
            return self._pool
        async with self._lock:
            if self._pool is None:
                self._pool = await _import_asyncpg().create_pool(
                    dsn=self._dsn,
                    min_size=_POOL_MIN_SIZE,
                    max_size=_POOL_MAX_SIZE,
                    timeout=_POOL_CONNECT_TIMEOUT,
                    command_timeout=_POOL_COMMAND_TIMEOUT,
                    max_inactive_connection_lifetime=_POOL_MAX_INACTIVE_SECONDS,
                )
            if not self._ready:
                await create_schema(
                    self._pool,
                    "agent_metrics",
                    _CREATE_TABLES_SQL,
                    timeout=_POOL_COMMAND_TIMEOUT,
                    acquire_timeout=_POOL_ACQUIRE_TIMEOUT,
                )
                self._ready = True
        return self._pool

    @contextlib.asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        pool = await self._ready_pool()
        async with pool.acquire(timeout=_POOL_ACQUIRE_TIMEOUT) as conn:
            yield conn

    @outage_boundary(STORE_NAME)
    async def load_cursors(self) -> dict[str, StoredCursor]:
        async with self._connection() as conn:
            rows = await conn.fetch(_SELECT_CURSORS_SQL)
        return {
            r["contract"]: StoredCursor(r["contract"], r["last_ledger"], r["paging_token"], r["updated_at"])
            for r in rows
        }

    @outage_boundary(STORE_NAME)
    async def append_events(
        self, rows: Sequence[ChainEventRow], *, contract: str, last_ledger: int, paging_token: str | None
    ) -> int:
        payload = json.dumps([_event_json(r) for r in rows])
        async with self._connection() as conn, conn.transaction():
            added = _affected(await conn.execute(_INSERT_EVENTS_SQL, payload)) if rows else 0
            await conn.execute(_UPSERT_CURSOR_SQL, contract, last_ledger, paging_token, self._clock())
        return added

    @outage_boundary(STORE_NAME)
    async def put_cursor(self, contract: str, last_ledger: int, paging_token: str | None) -> None:
        async with self._connection() as conn:
            await conn.execute(_UPSERT_CURSOR_SQL, contract, last_ledger, paging_token, self._clock())

    @outage_boundary(STORE_NAME)
    async def count_events(self, contract: str) -> int:
        async with self._connection() as conn:
            return int(await conn.fetchval(_COUNT_EVENTS_SQL, contract))

    @outage_boundary(STORE_NAME)
    async def record_outcomes(self, outcomes: Sequence[DispatchOutcome]) -> None:
        now = self._clock()
        prune = self._pruned_at is None or now - self._pruned_at >= PRUNE_INTERVAL_SECONDS
        async with self._connection() as conn, conn.transaction():
            if prune:
                await conn.execute(_PRUNE_OUTCOMES_SQL, now - OUTCOME_RETENTION_SECONDS)
            if outcomes:
                await conn.execute(_INSERT_OUTCOMES_SQL, json.dumps([asdict(o) for o in outcomes]))
        if prune:
            self._pruned_at = now

    @outage_boundary(STORE_NAME)
    async def count_outcomes(self, agent_id: str) -> int:
        async with self._connection() as conn:
            return int(await conn.fetchval(_COUNT_OUTCOMES_SQL, agent_id))

    @outage_boundary(STORE_NAME)
    async def upsert_metrics(self, metrics: AgentMetrics) -> AgentMetrics:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                _UPSERT_METRICS_SQL,
                metrics.agent_id,
                metrics.window_days,
                metrics.dispatches,
                metrics.delivered,
                json.dumps(metrics.fail_by_class),
                metrics.p90_ms,
                metrics.upheld_disputes,
                metrics.disputes,
                metrics.settled_jobs,
                Decimal(metrics.settled_stroops),
                metrics.last_seen_at,
                metrics.updated_at,
            )
        return _metrics_from(row)

    @outage_boundary(STORE_NAME)
    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AgentMetrics]:
        if not agent_ids:
            return {}
        async with self._connection() as conn:
            rows = await conn.fetch(_SELECT_METRICS_SQL, list(agent_ids))
        return {r["agent_id"]: _metrics_from(r) for r in rows}

    @outage_boundary(STORE_NAME)
    async def ensure_rows(self, agent_ids: Sequence[str]) -> int:
        if not agent_ids:
            return 0
        async with self._connection() as conn:
            return _affected(await conn.execute(_ENSURE_ROWS_SQL, list(agent_ids), WINDOW_DAYS))

    async def close(self) -> None:
        # Cleared before the await, so a close racing a call cannot hand out
        # the pool being torn down, and a second close is a no-op.
        pool, self._pool = self._pool, None
        self._ready = False
        if pool is not None:
            await pool.close()


def _event_json(row: ChainEventRow) -> dict[str, Any]:
    return {
        "contract": row.contract,
        "kind": row.kind,
        "event_id": row.event_id,
        "ledger": row.ledger,
        "tx_hash": row.tx_hash,
        "topic": list(row.topic),
        "data": row.data,
        "at": row.at,
        "agent_id": row.agent_id,
    }


def _metrics_from(row: Any) -> AgentMetrics:
    """One `agent_metrics` record; NUMERIC comes back as an exact int, JSONB as a dict."""
    fail_by_class = row["fail_by_class"]
    return AgentMetrics(
        agent_id=row["agent_id"],
        window_days=row["window_days"],
        dispatches=row["dispatches"],
        delivered=row["delivered"],
        fail_by_class={str(k): int(v) for k, v in json.loads(fail_by_class).items()},
        p90_ms=row["p90_ms"],
        upheld_disputes=row["upheld_disputes"],
        disputes=row["disputes"],
        settled_jobs=row["settled_jobs"],
        settled_stroops=int(row["settled_stroops"]),
        last_seen_at=row["last_seen_at"],
        last_claim_at=row["last_claim_at"],
        updated_at=row["updated_at"],
    )


# The process's store: an explicit singleton, never lru_cache, so a
# DATABASE_URL set after import is honoured and close_metrics_store() can clear
# it (binding_store's reasoning).
_store: MetricsStore | None = None


def get_metrics_store() -> MetricsStore:
    """The process's metrics store, chosen on first use from `database_url`."""
    global _store
    if _store is None:
        dsn = settings.database_url.strip()
        if dsn:
            _store = PostgresMetricsStore(dsn)
            logger.info("selection metrics store: postgres (DATABASE_URL is set)")
        else:
            _store = InMemoryMetricsStore()
            logger.info(
                "selection metrics store: in-memory (DATABASE_URL is unset) — chain events, dispatch outcomes "
                "and metrics are LOST on restart"
            )
    return _store


async def close_metrics_store() -> None:
    """Release the store at shutdown, and forget it; safe to call twice."""
    global _store
    store, _store = _store, None
    if store is not None:
        await store.close()


# ── dispatch outcomes: recorded from the run loop, written in batches ─────
#
# `record_dispatch` is called on the run's own path, so it never awaits the
# database and never raises: it queues. One writer task drains the queue in
# batches and exits once it has had nothing to write for
# OUTCOME_WRITER_IDLE_SECONDS, so an idle process holds no timer and touches
# no database (CANON §0); the next dispatch starts it again.

OUTCOME_QUEUE_MAX = 1_000
OUTCOME_BATCH_MAX = 200
OUTCOME_WRITER_IDLE_SECONDS = 60.0

# S2-11's hooks: the external agent ids of each stored batch of outcomes.
RecordedCallback = Callable[[frozenset[str]], Awaitable[None]]

_outcomes: deque[DispatchOutcome] = deque()
_writer: asyncio.Task[None] | None = None
_wake: asyncio.Event | None = None
_writing = False
_dropped = 0
_write_failing = False
_recorded_callbacks: list[RecordedCallback] = []


def record_dispatch(outcome: DispatchOutcome) -> None:
    """Queue one dispatched step's outcome for the writer. Never raises, never awaits."""
    try:
        _enqueue(outcome)
    except Exception:
        logger.exception("could not queue a dispatch outcome for %s; the run carries on", outcome.agent_id)


def _enqueue(outcome: DispatchOutcome) -> None:
    global _dropped
    if len(_outcomes) >= OUTCOME_QUEUE_MAX:
        _outcomes.popleft()
        _dropped += 1
        if _dropped == 1:
            logger.warning(
                "dispatch outcome queue is full (%d): the oldest are dropped until the writer catches up — "
                "said once until it does",
                OUTCOME_QUEUE_MAX,
            )
    _outcomes.append(outcome)
    _ensure_writer()


def _ensure_writer() -> None:
    """Start the writer if it is not running in this loop; otherwise wake it."""
    global _writer, _wake
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop: the outcome waits in the queue for the next dispatch
    if _writer is not None and not _writer.done() and _writer.get_loop() is loop:
        if _wake is not None:
            _wake.set()
        return
    _wake = None  # the new task makes its own, on its own loop
    _writer = loop.create_task(_write_outcomes(), name="dispatch-outcome-writer")


async def _write_outcomes() -> None:
    global _wake, _writing, _dropped
    wake = _wake = asyncio.Event()
    while True:
        if not _outcomes:
            wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), timeout=OUTCOME_WRITER_IDLE_SECONDS)
            except TimeoutError:
                if not _outcomes:
                    return
            continue
        batch = [_outcomes.popleft() for _ in range(min(len(_outcomes), OUTCOME_BATCH_MAX))]
        if _dropped:
            logger.info("dispatch outcome queue caught up after dropping %d", _dropped)
            _dropped = 0
        _writing = True
        try:
            written = await _write_batch(batch)
        finally:
            _writing = False
        if written:
            await _announce(batch)


async def _write_batch(batch: list[DispatchOutcome]) -> bool:
    """Store one batch; whether it landed. A failure drops it: outcomes are best effort."""
    global _write_failing
    try:
        await get_metrics_store().record_outcomes(batch)
    except Exception as e:
        if not _write_failing:
            logger.warning(
                "could not store %d dispatch outcomes (%s); they are dropped, and selection metrics miss them — "
                "said once per outage",
                len(batch),
                type(e).__name__,
            )
        _write_failing = True
        return False
    if _write_failing:
        logger.info("dispatch outcomes are stored again")
    _write_failing = False
    return True


async def _announce(batch: list[DispatchOutcome]) -> None:
    """Await each callback, in registration order, with the batch's external agent ids (S2-11)."""
    external = frozenset(o.agent_id for o in batch if o.executor == "external")
    if not external:
        return
    for callback in list(_recorded_callbacks):
        try:
            await callback(external)
        except Exception:
            logger.exception("a dispatch outcome callback failed; the writer and the next callback carry on")


def on_recorded(callback: RecordedCallback) -> None:
    """Await `callback` with the external agent ids of each stored batch of outcomes."""
    if callback not in _recorded_callbacks:
        _recorded_callbacks.append(callback)


def writer_running() -> bool:
    """Whether the outcome writer task is alive (it exits when idle)."""
    return _writer is not None and not _writer.done()


async def drain_outcomes(timeout: float = 5.0) -> None:
    """Wait until every queued outcome has been written (or dropped); at shutdown, and in tests."""
    if _outcomes:
        _ensure_writer()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (_outcomes or _writing) and writer_running() and loop.time() < deadline:
        await asyncio.sleep(0.005)
    if _outcomes or _writing:
        logger.warning("dispatch outcomes: %d still queued at the drain deadline", len(_outcomes))


def reset() -> None:
    """Forget the queue, the writer, the listeners and the store (tests)."""
    global _writer, _wake, _writing, _dropped, _write_failing, _store
    _outcomes.clear()
    _writer = None
    _wake = None
    _writing = False
    _dropped = 0
    _write_failing = False
    _recorded_callbacks.clear()
    _store = None
