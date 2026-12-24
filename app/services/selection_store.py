"""Selection records: how each served plan step's agent was selected, kept 90 days (S2-24, CANON §4).

Every plan a decompose serves carries its selection record inline, on each
step (`PlanStep.selection`); a stored plan lives one day. This table keeps one
row per served step for 90 days, so an operator can ask how often their agent
was weighed, chosen or left out, and why — and so S2-25 can check that every
served step was recorded (`plan_steps`: each plan should have that many rows).

Created on first use (no migration tool, like every store here). Departures
from CANON §4's `selection_records`:
  - `at` (when the plan was served, epoch seconds), `path` (planner, kit,
    fallback or legacy), `plan_steps` (the plan's step count) and
    `excluded_more` (excluded candidates past the per-step cap) are columns;
  - each stored candidate is S2-13's `Candidate.to_record()` plus
    `shortlisted`, `chosen` and `executor`. `owner` stays here, where only
    this service reads it; `agent_name` does not (the registry has it).

Writes never block or fail a decompose. `record_soon` queues the plan's rows
in a bounded buffer and one task writes them; a batch the database could not
take stays queued and is retried by the NEXT plan's write, never on a timer,
so an idle process never wakes Neon (PR #128). Retention rides the same path:
rows past 90 days are pruned at most hourly, the first write after boot
included (S2-12's rule, `agent_metrics.PRUNE_INTERVAL_SECONDS`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from ..config import settings
from ..schemas import PlanStep
from .pg_schema import create_schema
from .store_errors import StoreUnavailable, outage_boundary

logger = logging.getLogger(__name__)

# How this store is named when its database cannot be reached (store_errors).
STORE_NAME = "selection record"

RETENTION_DAYS = 90
RETENTION_SECONDS = RETENTION_DAYS * 86_400.0
PRUNE_INTERVAL_SECONDS = 3_600.0

# The most rows waiting for the database; past it the oldest are dropped.
PENDING_MAX = 500

# The operator summary's window, in days.
WINDOW_DAYS_DEFAULT = 30
WINDOW_DAYS_MAX = RETENTION_DAYS

# Why a shortlisted agent was not the one chosen (closed):
#   exploration — the step went to its role's newcomer slot;
#   outscored  — the chosen agent had the higher score;
#   fit        — the planner judged the chosen agent the better fit at an
#                equal or lower score (or one of the two had none).
NOT_CHOSEN_REASONS = ("outscored", "fit", "exploration")


@dataclass(frozen=True, slots=True)
class SelectionRow:
    """One served step's record, as stored."""

    plan_id: str
    step_index: int
    plan_steps: int
    role: str
    chosen: str
    reason: str
    exploration: bool
    path: str
    excluded_more: int
    candidates: list[dict[str, Any]]
    at: float


@dataclass(frozen=True, slots=True)
class Appearance:
    """One step an agent was weighed for: its stored candidate, the chosen agent's score, and the step's slot."""

    candidate: Mapping[str, Any]
    chosen_score: int | None
    step_exploration: bool


@dataclass(frozen=True, slots=True)
class AgentSummary:
    """How often an agent was weighed over a window, and with what outcome. Counts and codes only."""

    agent_id: str
    window_days: int
    shortlisted: int
    chosen: int
    not_chosen: int
    excluded: int
    not_chosen_reasons: dict[str, int] = field(default_factory=dict)
    exclusion_reasons: dict[str, int] = field(default_factory=dict)


def _not_chosen_reason(a: Appearance) -> str:
    if a.step_exploration:
        return "exploration"
    score = a.candidate.get("score")
    if a.chosen_score is not None and isinstance(score, int) and a.chosen_score > score:
        return "outscored"
    return "fit"


def summarize(agent_id: str, window_days: int, appearances: Sequence[Appearance]) -> AgentSummary:
    """Fold an agent's appearances into the operator's counts; one rule for both stores.

    Chosen when the step went to it; not chosen when it was on its role's
    shortlist (offered) and another got the step; excluded otherwise, under
    its selection code (`not_shortlisted` and `owner_cap` included).
    `shortlisted` is chosen + not chosen, the contract the card reads.
    """
    chosen = not_chosen = excluded = 0
    not_chosen_reasons: Counter[str] = Counter()
    exclusion_reasons: Counter[str] = Counter()
    for a in appearances:
        if a.candidate.get("chosen"):
            chosen += 1
        elif a.candidate.get("shortlisted"):
            not_chosen += 1
            not_chosen_reasons[_not_chosen_reason(a)] += 1
        else:
            excluded += 1
            exclusion_reasons[str(a.candidate.get("exclusion") or "not_shortlisted")] += 1
    return AgentSummary(
        agent_id=agent_id,
        window_days=window_days,
        shortlisted=chosen + not_chosen,
        chosen=chosen,
        not_chosen=not_chosen,
        excluded=excluded,
        not_chosen_reasons=dict(sorted(not_chosen_reasons.items())),
        exclusion_reasons=dict(sorted(exclusion_reasons.items())),
    )


# ── rows from a served plan ────────────────────────────────────────────────

# Postgres refuses NUL in text and lone surrogates anywhere (task_store's
# reason for TEXT bodies). The reason is planner text and names come from a
# permissionless registry, so either can carry them; one bad string would fail
# the whole batch.
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return _LONE_SURROGATE.sub("\ufffd", value.replace("\x00", ""))
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def rows_for(plan_id: str, steps: Sequence[PlanStep], owners: Mapping[str, str], *, at: float) -> list[SelectionRow]:
    """The stored rows for a served plan's steps: one per step that carries a record.

    A stored candidate is the step's candidate less `agent_name`, plus its
    `owner` from `owners` (selection's own record of it).
    """
    rows: list[SelectionRow] = []
    for index, step in enumerate(steps):
        record = step.selection
        if record is None:
            continue
        candidates = []
        for c in record.candidates:
            stored = c.model_dump(exclude={"agent_name"})
            stored["owner"] = owners.get(c.agent_id)
            candidates.append(_clean(stored))
        rows.append(
            SelectionRow(
                plan_id=plan_id,
                step_index=index,
                plan_steps=len(steps),
                role=_clean(record.role),
                chosen=step.agent_id,
                reason=_clean(record.reason),
                exploration=record.exploration,
                path=record.path,
                excluded_more=record.excluded_more,
                candidates=candidates,
                at=at,
            )
        )
    return rows


# ── the stores ──────────────────────────────────────────────────────────────


class SelectionStore(Protocol):
    async def record(self, rows: Sequence[SelectionRow]) -> None:
        """Insert `rows`, keeping any (plan, step) already stored; prune past retention at most hourly."""

    async def plan_rows(self, plan_id: str) -> list[SelectionRow]:
        """The plan's rows by step index; [] when none are stored."""

    async def appearances(self, agent_id: str, *, since: float) -> list[Appearance]:
        """Every step since `since` that weighed `agent_id`."""

    async def close(self) -> None: ...


# The in-memory store's bound: about a week of a busy testnet.
_MAX_MEMORY_ROWS = 20_000


def _chosen_score(row: SelectionRow) -> int | None:
    for c in row.candidates:
        if c.get("chosen"):
            score = c.get("score")
            return score if isinstance(score, int) else None
    return None


class InMemorySelectionStore:
    """The rows in process memory, oldest dropped past a bound. Lost on restart."""

    def __init__(self, *, clock: Callable[[], float] = time.time, max_rows: int = _MAX_MEMORY_ROWS) -> None:
        self._clock = clock
        self._max_rows = max_rows
        self._rows: OrderedDict[tuple[str, int], SelectionRow] = OrderedDict()
        self._pruned_at: float | None = None

    async def record(self, rows: Sequence[SelectionRow]) -> None:
        now = self._clock()
        if self._pruned_at is None or now - self._pruned_at >= PRUNE_INTERVAL_SECONDS:
            cutoff = now - RETENTION_SECONDS
            for key in [k for k, r in self._rows.items() if r.at < cutoff]:
                del self._rows[key]
            self._pruned_at = now
        for row in rows:
            self._rows.setdefault((row.plan_id, row.step_index), row)
        while len(self._rows) > self._max_rows:
            self._rows.popitem(last=False)

    async def plan_rows(self, plan_id: str) -> list[SelectionRow]:
        return sorted((r for r in self._rows.values() if r.plan_id == plan_id), key=lambda r: r.step_index)

    async def appearances(self, agent_id: str, *, since: float) -> list[Appearance]:
        return [
            Appearance(c, _chosen_score(row), row.exploration)
            for row in self._rows.values()
            if row.at >= since
            for c in row.candidates
            if c.get("agent_id") == agent_id
        ]

    async def close(self) -> None:
        return None


# The pool, as every store here sizes it (agent_metrics' reasoning): small,
# every wait bounded, the acquire longer than the command it waits on, idle
# connections closed after 60 s.
_POOL_MIN_SIZE = 0
_POOL_MAX_SIZE = 2
_POOL_CONNECT_TIMEOUT = 10.0
_POOL_COMMAND_TIMEOUT = 10.0
_POOL_ACQUIRE_TIMEOUT = 15.0
_POOL_MAX_INACTIVE_SECONDS = 60.0

# No GIN index on `candidates`: the operator read is bounded by `at` and the
# table holds a few rows per plan for 90 days.
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS selection_records (
    plan_id       TEXT NOT NULL,
    step_index    INT NOT NULL CHECK (step_index >= 0),
    plan_steps    INT NOT NULL CHECK (plan_steps > step_index),
    role          TEXT NOT NULL,
    candidates    JSONB NOT NULL,
    chosen        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    exploration   BOOLEAN NOT NULL DEFAULT FALSE,
    path          TEXT NOT NULL CHECK (path IN ('planner', 'kit', 'fallback', 'legacy')),
    excluded_more INT NOT NULL DEFAULT 0 CHECK (excluded_more >= 0),
    at            DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (plan_id, step_index)
);
CREATE INDEX IF NOT EXISTS selection_records_at_idx ON selection_records (at);
CREATE INDEX IF NOT EXISTS selection_records_chosen_at_idx ON selection_records (chosen, at);
"""

# A plan is written once: a retried batch that landed before its error keeps the first copy.
_INSERT_SQL = """
INSERT INTO selection_records (plan_id, step_index, plan_steps, role, candidates, chosen, reason,
                               exploration, path, excluded_more, at)
SELECT r.plan_id, r.step_index, r.plan_steps, r.role, r.candidates, r.chosen, r.reason,
       r.exploration, r.path, r.excluded_more, r.at
FROM jsonb_to_recordset($1::jsonb) AS r(
    plan_id TEXT, step_index INT, plan_steps INT, role TEXT, candidates JSONB, chosen TEXT, reason TEXT,
    exploration BOOLEAN, path TEXT, excluded_more INT, at DOUBLE PRECISION
)
ON CONFLICT (plan_id, step_index) DO NOTHING
"""

# The only DELETE this store issues: rows past their 90 days.
_PRUNE_SQL = "DELETE FROM selection_records WHERE at < $1"

_PLAN_ROWS_SQL = """
SELECT plan_id, step_index, plan_steps, role, candidates, chosen, reason, exploration, path, excluded_more, at
  FROM selection_records
 WHERE plan_id = $1
 ORDER BY step_index
"""

_APPEARANCES_SQL = """
SELECT c AS candidate,
       r.exploration,
       (SELECT (x->>'score')::int FROM jsonb_array_elements(r.candidates) x
         WHERE (x->>'chosen')::boolean LIMIT 1) AS chosen_score
  FROM selection_records r, jsonb_array_elements(r.candidates) c
 WHERE r.at >= $2
   AND r.candidates @> jsonb_build_array(jsonb_build_object('agent_id', $1::text))
   AND c->>'agent_id' = $1
"""


def _import_asyncpg() -> Any:
    """Import the driver at first Postgres use, never at module import (binding_store's reason)."""
    try:
        import asyncpg
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "DATABASE_URL is set but asyncpg is not installed, so selection records cannot be "
            "stored. Install it (`pip install -r requirements.txt`) or clear DATABASE_URL to "
            "fall back to the in-memory store."
        ) from exc
    return asyncpg


def _row_from(record: Any) -> SelectionRow:
    return SelectionRow(
        plan_id=record["plan_id"],
        step_index=record["step_index"],
        plan_steps=record["plan_steps"],
        role=record["role"],
        chosen=record["chosen"],
        reason=record["reason"],
        exploration=record["exploration"],
        path=record["path"],
        excluded_more=record["excluded_more"],
        candidates=json.loads(record["candidates"]),
        at=record["at"],
    )


class PostgresSelectionStore:
    """`selection_records` in Postgres. The pool and the table are made lazily, so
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
                    "selection_records",
                    _CREATE_TABLE_SQL,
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
    async def record(self, rows: Sequence[SelectionRow]) -> None:
        now = self._clock()
        prune = self._pruned_at is None or now - self._pruned_at >= PRUNE_INTERVAL_SECONDS
        async with self._connection() as conn, conn.transaction():
            if prune:
                await conn.execute(_PRUNE_SQL, now - RETENTION_SECONDS)
            if rows:
                await conn.execute(_INSERT_SQL, json.dumps([asdict(r) for r in rows]))
        if prune:
            self._pruned_at = now

    @outage_boundary(STORE_NAME)
    async def plan_rows(self, plan_id: str) -> list[SelectionRow]:
        async with self._connection() as conn:
            return [_row_from(r) for r in await conn.fetch(_PLAN_ROWS_SQL, plan_id)]

    @outage_boundary(STORE_NAME)
    async def appearances(self, agent_id: str, *, since: float) -> list[Appearance]:
        async with self._connection() as conn:
            rows = await conn.fetch(_APPEARANCES_SQL, agent_id, since)
        return [Appearance(json.loads(r["candidate"]), r["chosen_score"], r["exploration"]) for r in rows]

    async def close(self) -> None:
        # Cleared before the await, so a close racing a call cannot hand out
        # the pool being torn down, and a second close is a no-op.
        pool, self._pool = self._pool, None
        self._ready = False
        if pool is not None:
            await pool.close()


# The process's store: an explicit singleton, never lru_cache, so a
# DATABASE_URL set after import is honoured and close_selection_store() can
# clear it (binding_store's reasoning).
_store: SelectionStore | None = None


def get_selection_store() -> SelectionStore:
    """The process's selection store, chosen on first use from `database_url`."""
    global _store
    if _store is None:
        dsn = settings.database_url.strip()
        if dsn:
            _store = PostgresSelectionStore(dsn)
            logger.info("selection record store: postgres (DATABASE_URL is set)")
        else:
            _store = InMemorySelectionStore()
            logger.info("selection record store: in-memory (DATABASE_URL is unset) — records are LOST on restart")
    return _store


# ── the write path: queued by a decompose, written by one task ────────────

_pending: deque[SelectionRow] = deque()
_writer: asyncio.Task[None] | None = None
_dropped = 0
_write_failing = False


def record_soon(plan_id: str, steps: Sequence[PlanStep], owners: Mapping[str, str], *, at: float) -> None:
    """Queue a served plan's rows and start the writer. Never raises, never awaits.

    Also the retry: rows a failed write left queued go out with these.
    """
    try:
        _queue(rows_for(plan_id, steps, owners, at=at))
        _ensure_writer()
    except Exception:
        logger.exception("could not queue the selection records of %s; the plan is served regardless", plan_id)


def _queue(rows: Sequence[SelectionRow]) -> None:
    global _dropped
    for row in rows:
        if len(_pending) >= PENDING_MAX:
            _pending.popleft()
            _dropped += 1
            if _dropped == 1:
                logger.warning(
                    "selection record buffer is full (%d): the oldest rows are dropped until a write lands — "
                    "said once until one does",
                    PENDING_MAX,
                )
        _pending.append(row)


def _ensure_writer() -> None:
    """Start the writer unless one is already running in this loop (it picks the new rows up)."""
    global _writer
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop: the rows wait for the next plan's write
    if _writer is not None and not _writer.done() and _writer.get_loop() is loop:
        return
    _writer = loop.create_task(_write_pending(), name="selection-record-writer")


async def _write_pending() -> None:
    """Write queued rows until none are left or a write fails; a failed batch goes back to the front."""
    global _dropped, _write_failing
    while _pending:
        batch = list(_pending)
        _pending.clear()
        written = False
        try:
            await get_selection_store().record(batch)
            written = True
        except StoreUnavailable as e:
            if not _write_failing:
                logger.warning(
                    "could not store %d selection record(s) (%s); they stay queued for the next plan's write — "
                    "said once per outage",
                    len(batch),
                    type(e.cause).__name__,
                )
            _write_failing = True
            return
        except Exception:
            # Not an outage: a row the table refuses would be refused on every
            # retry, and would hold the buffer for everything queued behind it.
            logger.exception("selection records refused by the store; %d row(s) dropped", len(batch))
            written = True
        finally:
            if not written:
                # Back in front of anything queued meanwhile, the oldest dropped past the bound.
                _pending.extendleft(reversed(batch))
                while len(_pending) > PENDING_MAX:
                    _pending.popleft()
                    _dropped += 1
        if _write_failing:
            logger.info("selection records are stored again")
        _write_failing = False
        if _dropped:
            logger.info("selection record buffer caught up after dropping %d row(s)", _dropped)
            _dropped = 0


def pending_count() -> int:
    """Rows queued and not yet stored."""
    return len(_pending)


async def flush(timeout: float = 5.0) -> None:
    """Start the writer and wait for it to finish this round; rows a failed write left stay queued (tests)."""
    _ensure_writer()
    if _writer is not None and not _writer.done() and _writer.get_loop() is asyncio.get_running_loop():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(_writer), timeout)


async def close_selection_store() -> None:
    """Stop the writer, log what it never stored, then release the store; safe to call twice."""
    global _store, _writer
    task, _writer = _writer, None
    if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    if _pending:
        logger.warning("selection records: %d row(s) still queued at shutdown are lost", len(_pending))
    _pending.clear()
    store, _store = _store, None
    if store is not None:
        await store.close()


def reset() -> None:
    """Forget the queue, the writer and the store (tests)."""
    global _writer, _dropped, _write_failing, _store
    _pending.clear()
    _writer = None
    _dropped = 0
    _write_failing = False
    _store = None
