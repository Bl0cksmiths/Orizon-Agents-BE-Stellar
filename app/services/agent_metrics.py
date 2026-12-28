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
import math
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ..agents.registry import get_worker
from ..config import settings
from ..state import state
from . import platform_treasury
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


@dataclass(frozen=True)
class SettledSince:
    """A canary agent's paid jobs toward promotion (S2-11), and its last upheld dispute.

    `jobs` counts only jobs after `last_upheld_at` (when there is one), so a
    dispute upheld during canary needs three clean jobs after it.
    """

    jobs: int
    last_upheld_at: float | None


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

    async def ledger_v3_agents(self) -> set[str]:
        """Every agent a stored ledger v3 event names (S2-33, OD-S33-A).

        Read once at boot, so the merged reputation read skips the v3 RPC for
        agents with no v3 evidence; one indexed SELECT DISTINCT.
        """
        ...

    async def record_outcomes(self, outcomes: Sequence[DispatchOutcome]) -> None:
        """Append dispatch outcomes, pruning those past 90 days at most hourly."""
        ...

    async def count_outcomes(self, agent_id: str) -> int: ...

    async def recent_counted(
        self, agent_id: str, *, since: float, classes: Iterable[str], limit: int
    ) -> list[tuple[str, str | None]]:
        """An external agent's newest `limit` counted outcomes from `since`, newest first (S2-11).

        Counted means delivered, or failed with a class in `classes`; anything
        else (`unclassified`) is filtered out BEFORE the limit, so the limit
        is of counted outcomes. Built-in rows are never returned. Each item is
        (outcome, failure_class).
        """
        ...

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

    async def touch_liveness(
        self, agent_id: str, *, last_claim_at: float | None = None, last_seen_at: float | None = None
    ) -> None:
        """Move an agent's liveness forward, making a never-computed row if it has none.

        Each time only ever moves forward; the derived signals are untouched.
        """
        ...

    async def derive(self, agent_id: str, *, since: float, owner: str | None, now: float) -> AgentMetrics:
        """One agent's signals from `since`, as of `now`; nothing is written.

        Settled work counts only charges whose `authd` names a payer other than
        `owner`, and v3 holds paid out whose `held` does (OD-E18); with no
        `owner`, none (self-pay cannot be ruled out).
        """
        ...

    async def settled_since(self, agent_id: str, *, since: float, excluded_payers: frozenset[str]) -> SettledSince:
        """An agent's distinct paid jobs from `since` and after its last upheld dispute (S2-11).

        A v2 job counts at its `charged`, a v3 one when a hold of it is paid out
        (OD-E18). Either counts only when its payer was read (`authd`, `held`)
        and is outside `excluded_payers`; an unread payer is not counted (fail
        closed). A v3 refund is an upheld dispute, as a v2 `dispute` rating is.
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

    async def ledger_v3_agents(self) -> set[str]:
        return {row.agent_id for row in self.events.values() if row.kind == "ledger_v3" and row.agent_id is not None}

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

    async def recent_counted(
        self, agent_id: str, *, since: float, classes: Iterable[str], limit: int
    ) -> list[tuple[str, str | None]]:
        counted = frozenset(classes)
        mine = [
            o
            for o in self.outcomes
            if o.agent_id == agent_id
            and o.executor == "external"
            and o.at >= since
            and (o.outcome == "delivered" or o.failure_class in counted)
        ]
        mine.sort(key=lambda o: o.at, reverse=True)
        return [(o.outcome, o.failure_class) for o in mine[:limit]]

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

    async def derive(self, agent_id: str, *, since: float, owner: str | None, now: float) -> AgentMetrics:
        mine = [o for o in self.outcomes if o.agent_id == agent_id and o.at >= since]
        delivered = [o for o in mine if o.outcome == "delivered"]
        latencies = sorted(o.latency_ms for o in delivered)
        fail_by_class: dict[str, int] = {}
        for o in mine:
            if o.failure_class is not None:
                fail_by_class[o.failure_class] = fail_by_class.get(o.failure_class, 0) + 1
        events = [e for e in self.events.values() if e.agent_id == agent_id and e.at >= since]
        jobs: set[str] = set()
        stroops = 0
        if owner is not None:
            for c in events:
                if c.kind == "escrow_v2" and c.topic[0] == "charged" and self._paid_by_other(c, owner):
                    jobs.add(_text(c.data[3]))
                    stroops += int(c.data[2])
                elif _v3_paid_out(c):
                    hold = self._held_for(c)
                    if hold is not None and _v3_payer_counts(hold, frozenset({owner})):
                        jobs.add(_text(hold.data[2]))
                        stroops += int(c.data[2])
        refunded_holds = {
            _text(e.data[0])
            for e in self.events.values()
            if e.agent_id == agent_id and e.kind != "ledger_v2" and _upheld(e)
        }
        ledger_v3_disputed = sum(1 for e in events if _ledger_v3_disputed(e) and _text(e.data[0]) not in refunded_holds)
        upheld = sum(1 for e in events if _upheld(e)) + ledger_v3_disputed
        disputes = sum(1 for e in events if _dispute_seen(e)) + ledger_v3_disputed
        return AgentMetrics(
            agent_id=agent_id,
            window_days=WINDOW_DAYS,
            dispatches=len(mine),
            delivered=len(delivered),
            fail_by_class=fail_by_class,
            # percentile_disc(0.9): the smallest value with at least 90% at or below it.
            p90_ms=latencies[math.ceil(0.9 * len(latencies)) - 1] if latencies else None,
            upheld_disputes=upheld,
            disputes=disputes,
            settled_jobs=len(jobs),
            settled_stroops=stroops,
            last_seen_at=max((o.at for o in delivered), default=None),
            last_claim_at=None,
            updated_at=now,
        )

    async def settled_since(self, agent_id: str, *, since: float, excluded_payers: frozenset[str]) -> SettledSince:
        mine = [e for e in self.events.values() if e.agent_id == agent_id]
        upheld = [e.at for e in mine if _upheld(e)]
        last_upheld = max(upheld) if upheld else None
        jobs: set[str] = set()
        for c in mine:
            if c.at < since or (last_upheld is not None and c.at <= last_upheld):
                continue
            if c.kind == "escrow_v2" and c.topic[0] == "charged" and self._paid_by_none_of(c, excluded_payers):
                jobs.add(_text(c.data[3]))
            elif _v3_paid_out(c):
                hold = self._held_for(c)
                if hold is not None and _v3_payer_counts(hold, excluded_payers):
                    jobs.add(_text(hold.data[2]))
        return SettledSince(jobs=len(jobs), last_upheld_at=last_upheld)

    async def touch_liveness(
        self, agent_id: str, *, last_claim_at: float | None = None, last_seen_at: float | None = None
    ) -> None:
        current = self.metrics.get(agent_id) or _never_computed(agent_id)
        self._put_row(
            replace(
                current,
                last_claim_at=_later(current.last_claim_at, last_claim_at),
                last_seen_at=_later(current.last_seen_at, last_seen_at),
            )
        )

    def _paid_by_other(self, charge: ChainEventRow, owner: str) -> bool:
        """Whether `charge`'s authorization was read and names a payer other than `owner`."""
        payers = {
            _text(a.data[1])
            for a in self.events.values()
            if a.contract == charge.contract and a.topic[0] == "authd" and _text(a.data[0]) == _text(charge.data[1])
        }
        return bool(payers) and owner not in payers

    def _paid_by_none_of(self, charge: ChainEventRow, excluded: frozenset[str]) -> bool:
        """Whether `charge`'s authorization was read and names a payer outside `excluded`."""
        payers = {
            _text(a.data[1])
            for a in self.events.values()
            if a.contract == charge.contract and a.topic[0] == "authd" and _text(a.data[0]) == _text(charge.data[1])
        }
        return bool(payers) and not payers & excluded

    def _held_for(self, paid: ChainEventRow) -> ChainEventRow | None:
        """The `held` of the hold `paid` pays out, read on the same escrow for the same agent, or None."""
        return next(
            (
                h
                for h in self.events.values()
                if h.contract == paid.contract
                and h.agent_id == paid.agent_id
                and h.topic[:2] == ("v3", "held")
                and _text(h.data[0]) == _text(paid.data[0])
            ),
            None,
        )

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


# The two escrow v3 kinds the ingester files events under (XLM and USDC).
_ESCROW_V3_KINDS = frozenset({"escrow_v3", "escrow_v3_usdc"})


def _v3_event(e: ChainEventRow, name: str) -> bool:
    return e.kind in _ESCROW_V3_KINDS and e.topic[:2] == ("v3", name)


def _v3_paid_out(e: ChainEventRow) -> bool:
    """A v3 `released`, or a `resolved` that paid the operator something: both carry the paid amount at data[2]."""
    return _v3_event(e, "released") or (_v3_event(e, "resolved") and _positive(e.data[2]))


def _v3_payer_counts(hold: ChainEventRow, excluded: frozenset[str]) -> bool:
    """Whether a `held`'s payer (data[4]) is outside `excluded` and is not the owner it records (data[3])."""
    payer = _text(hold.data[4])
    return payer not in excluded and payer != _text(hold.data[3])


def _upheld(e: ChainEventRow) -> bool:
    """A v2 `dispute` rating, or a v3 `resolved` that refunded the payer anything (data[1])."""
    if e.kind == "ledger_v2":
        return e.topic[0] == "rated" and _text(e.data[3]) == "dispute"
    return _v3_event(e, "resolved") and _positive(e.data[1])


def _dispute_seen(e: ChainEventRow) -> bool:
    """A v2 `dispute` rating (only upheld ones reach the chain), or a v3 `disputed`."""
    return (e.kind == "ledger_v2" and _upheld(e)) or _v3_event(e, "disputed")


def _ledger_v3_disputed(e: ChainEventRow) -> bool:
    """A ledger v3 `disputed`: recorded only for a refunded dispute (OD-E10), so an upheld one."""
    return e.kind == "ledger_v3" and e.topic[:2] == ("v3", "disputed")


def _positive(value: Any) -> bool:
    """Postgres `data->n > '0'::jsonb` for the number the contract always writes there: above zero."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _text(value: Any) -> str:
    """Postgres `->>`: a JSON string as itself, anything else as its JSON text."""
    return value if isinstance(value, str) else json.dumps(value)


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

# Liveness only (S2-10's probe, S2-40's claims): GREATEST ignores a NULL, so
# a time not given leaves the stored one, and neither ever moves backwards.
_TOUCH_LIVENESS_SQL = """
INSERT INTO agent_metrics (agent_id, window_days, last_claim_at, last_seen_at, updated_at)
VALUES ($1, $2, $3, $4, 0)
ON CONFLICT (agent_id) DO UPDATE SET
    last_claim_at = GREATEST(agent_metrics.last_claim_at, EXCLUDED.last_claim_at),
    last_seen_at = GREATEST(agent_metrics.last_seen_at, EXCLUDED.last_seen_at)
"""

# The derivation, over one agent's window ($2 = its start). p90 is of the
# DELIVERED latencies: a failure's latency says how it failed, not how fast.
_DERIVE_DISPATCHES_SQL = """
SELECT count(*) AS dispatches,
       count(*) FILTER (WHERE outcome = 'delivered') AS delivered,
       percentile_disc(0.9) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE outcome = 'delivered') AS p90_ms,
       max(at) FILTER (WHERE outcome = 'delivered') AS last_seen_at
  FROM dispatch_outcomes WHERE agent_id = $1 AND at >= $2
"""
_DERIVE_FAILURES_SQL = """
SELECT COALESCE(jsonb_object_agg(failure_class, n), '{}'::jsonb)::text
  FROM (SELECT failure_class, count(*) AS n FROM dispatch_outcomes
         WHERE agent_id = $1 AND at >= $2 AND outcome = 'failed' GROUP BY failure_class) f
"""


# Escrow v3 paid work (OD-E18): a hold paid out to its operator, either a
# `released` (data: hold, owner, amount) or a `resolved` (data: hold, refund,
# paid, reason hash) that paid anything; both carry the paid amount at
# data[2]. Its job and payer come from the hold's `held` (data: hold, auth,
# job, owner, payer, amount, release_after), read on the same escrow for the
# same agent: one hold id can exist on both v3 escrows. A payout whose `held`
# was never read has an unknown payer and is not counted (fail closed), nor is
# one whose payer is the owner the hold itself records, nor one whose payer
# `payer_excluded` names. Amounts are compared as JSON (`data->2 >
# '0'::jsonb`), never cast in a WHERE, so a row of another shape can never
# fail the statement. Rows: (job, stroops, at); the caller applies its window.
def _v3_paid_out_sql(payer_excluded: str) -> str:
    return f"""
    SELECT h.data->>2 AS job, (c.data->>2)::numeric AS stroops, c.at
      FROM chain_events c
      JOIN chain_events h
        ON h.contract = c.contract AND h.kind = c.kind AND h.agent_id = c.agent_id
       AND h.topic[1] = 'v3' AND h.topic[2] = 'held' AND h.data->>0 = c.data->>0
     WHERE c.kind IN ('escrow_v3', 'escrow_v3_usdc') AND c.agent_id = $1 AND c.topic[1] = 'v3'
       AND (c.topic[2] = 'released' OR (c.topic[2] = 'resolved' AND c.data->2 > '0'::jsonb))
       AND h.data->>4 <> h.data->>3 AND NOT ({payer_excluded})"""


# Settled work (OD-B6), v2 and v3 together. A v2 `charged` (data: receipt,
# auth id, amount, job) counts only when an `authd` for its auth id (data:
# auth id, payer, amount) was read on the same contract and names a payer
# other than the owner. A charge whose authd was never read is not counted:
# fail closed. A v3 payout counts by the rule above, against the same owner.
_DERIVE_SETTLED_SQL = f"""
WITH paid AS (
    SELECT c.data->>3 AS job, (c.data->>2)::numeric AS stroops
      FROM chain_events c
     WHERE c.kind = 'escrow_v2' AND c.agent_id = $1 AND c.topic[1] = 'charged' AND c.at >= $2
       AND EXISTS (SELECT 1 FROM chain_events a
                    WHERE a.contract = c.contract AND a.topic[1] = 'authd' AND a.data->>0 = c.data->>1)
       AND NOT EXISTS (SELECT 1 FROM chain_events a
                        WHERE a.contract = c.contract AND a.topic[1] = 'authd' AND a.data->>0 = c.data->>1
                          AND a.data->>1 = $3)
    UNION ALL
    SELECT v3.job, v3.stroops FROM ({_v3_paid_out_sql("h.data->>4 = $3")}) v3 WHERE v3.at >= $2
)
SELECT count(DISTINCT job) AS jobs, COALESCE(sum(stroops), 0) AS stroops FROM paid
"""
# An upheld dispute. v2 disputes are off-chain; only an upheld one reaches the
# ledger, as a `rated` (data: score, amount, job, kind) of kind `dispute`. A
# v3 dispute is upheld when its `resolved` refunded the payer anything
# (data[1]); a rejected one (0 bps) is not. Ledger v3 events are S2-33's.
_UPHELD_EVENT_SQL = """
    ((kind = 'ledger_v2' AND topic[1] = 'rated' AND data->>3 = 'dispute')
     OR (kind IN ('escrow_v3', 'escrow_v3_usdc') AND topic[1] = 'v3' AND topic[2] = 'resolved'
         AND data->1 > '0'::jsonb))"""
# Disputes seen and upheld. On v2 every dispute seen is upheld (only those
# reach the chain); a v3 dispute is seen at its `disputed`.
_DERIVE_DISPUTES_SQL = f"""
SELECT count(*) FILTER (WHERE {_UPHELD_EVENT_SQL}) AS upheld,
       count(*) FILTER (WHERE kind = 'ledger_v2' OR topic[2] = 'disputed') AS disputes
  FROM chain_events
 WHERE agent_id = $1 AND at >= $2
   AND ({_UPHELD_EVENT_SQL}
        OR (kind IN ('escrow_v3', 'escrow_v3_usdc') AND topic[1] = 'v3' AND topic[2] = 'disputed'))
"""
# Ledger v3's side of OD-E18 (S2-33), apart from the escrow SQL above. The
# backend records a dispute on ledger v3 only when the resolve refunded
# something (OD-E10), so a ledger v3 `disputed` (data: hold, job, payer) is an
# upheld dispute. It counts only when no escrow v3 `resolved` that refunded
# the same hold was read for the agent: that one is already counted above, and
# the two are one dispute.
_LEDGER_V3_DISPUTED_SQL = """
SELECT count(*) FROM chain_events l
 WHERE l.kind = 'ledger_v3' AND l.agent_id = $1 AND l.at >= $2 AND l.topic[1] = 'v3' AND l.topic[2] = 'disputed'
   AND NOT EXISTS (SELECT 1 FROM chain_events r
                    WHERE r.kind IN ('escrow_v3', 'escrow_v3_usdc') AND r.agent_id = l.agent_id
                      AND r.topic[1] = 'v3' AND r.topic[2] = 'resolved' AND r.data->1 > '0'::jsonb
                      AND r.data->>0 = l.data->>0)
"""
# Promotion (S2-11): distinct jobs paid to the agent from $2 and after its
# last upheld dispute, v2 and v3 alike, each paid by a payer outside $3 — the
# owner and the team register. Same fail-closed payer rules as
# _DERIVE_SETTLED_SQL, with a set of excluded payers rather than one and no
# 30-day window: promotion counts from entering canary. A v3 job counts once a
# hold of it is paid out, so after its 24 h dispute window (OD-E18).
_SETTLED_SINCE_SQL = f"""
WITH upheld AS (
    SELECT max(at) AS at FROM chain_events WHERE agent_id = $1 AND {_UPHELD_EVENT_SQL}
), paid AS (
    SELECT c.data->>3 AS job, c.at
      FROM chain_events c
     WHERE c.kind = 'escrow_v2' AND c.agent_id = $1 AND c.topic[1] = 'charged'
       AND EXISTS (SELECT 1 FROM chain_events a
                    WHERE a.contract = c.contract AND a.topic[1] = 'authd' AND a.data->>0 = c.data->>1)
       AND NOT EXISTS (SELECT 1 FROM chain_events a
                        WHERE a.contract = c.contract AND a.topic[1] = 'authd' AND a.data->>0 = c.data->>1
                          AND a.data->>1 = ANY($3::text[]))
    UNION ALL
    SELECT v3.job, v3.at FROM ({_v3_paid_out_sql("h.data->>4 = ANY($3::text[])")}) v3
)
SELECT (SELECT at FROM upheld) AS last_upheld_at,
       (SELECT count(DISTINCT job) FROM paid
         WHERE at >= $2 AND at > COALESCE((SELECT at FROM upheld), '-Infinity'::double precision)) AS jobs
"""
_SELECT_CURSORS_SQL = "SELECT contract, last_ledger, paging_token, updated_at FROM chain_cursor"
_COUNT_EVENTS_SQL = "SELECT count(*) FROM chain_events WHERE contract = $1"
# Served by chain_events_agent_idx (kind, agent_id, at).
_LEDGER_V3_AGENTS_SQL = "SELECT DISTINCT agent_id FROM chain_events WHERE kind = 'ledger_v3' AND agent_id IS NOT NULL"
_COUNT_OUTCOMES_SQL = "SELECT count(*) FROM dispatch_outcomes WHERE agent_id = $1"
# S2-11's demotion read: the class filter sits in the WHERE, before the
# LIMIT, so "the newest 10" are the newest 10 COUNTED. Served by
# dispatch_outcomes_agent_at_idx (agent_id, at DESC); `id` breaks ties in
# insertion order.
_RECENT_COUNTED_SQL = """
SELECT outcome, failure_class FROM dispatch_outcomes
 WHERE agent_id = $1 AND executor = 'external' AND at >= $2
   AND (outcome = 'delivered' OR failure_class = ANY($3::text[]))
 ORDER BY at DESC, id DESC
 LIMIT $4
"""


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
    async def ledger_v3_agents(self) -> set[str]:
        async with self._connection() as conn:
            return {str(row["agent_id"]) for row in await conn.fetch(_LEDGER_V3_AGENTS_SQL)}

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
    async def recent_counted(
        self, agent_id: str, *, since: float, classes: Iterable[str], limit: int
    ) -> list[tuple[str, str | None]]:
        async with self._connection() as conn:
            rows = await conn.fetch(_RECENT_COUNTED_SQL, agent_id, since, sorted(classes), limit)
        return [(r["outcome"], r["failure_class"]) for r in rows]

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

    @outage_boundary(STORE_NAME)
    async def touch_liveness(
        self, agent_id: str, *, last_claim_at: float | None = None, last_seen_at: float | None = None
    ) -> None:
        async with self._connection() as conn:
            await conn.execute(_TOUCH_LIVENESS_SQL, agent_id, WINDOW_DAYS, last_claim_at, last_seen_at)

    @outage_boundary(STORE_NAME)
    async def derive(self, agent_id: str, *, since: float, owner: str | None, now: float) -> AgentMetrics:
        async with self._connection() as conn:
            dispatch = await conn.fetchrow(_DERIVE_DISPATCHES_SQL, agent_id, since)
            failures = await conn.fetchval(_DERIVE_FAILURES_SQL, agent_id, since)
            settled = await conn.fetchrow(_DERIVE_SETTLED_SQL, agent_id, since, owner) if owner else None
            disputes = await conn.fetchrow(_DERIVE_DISPUTES_SQL, agent_id, since)
            ledger_v3_disputed = int(await conn.fetchval(_LEDGER_V3_DISPUTED_SQL, agent_id, since))
        return AgentMetrics(
            agent_id=agent_id,
            window_days=WINDOW_DAYS,
            dispatches=dispatch["dispatches"],
            delivered=dispatch["delivered"],
            fail_by_class={str(k): int(v) for k, v in json.loads(failures).items()},
            p90_ms=dispatch["p90_ms"],
            upheld_disputes=int(disputes["upheld"]) + ledger_v3_disputed,
            disputes=int(disputes["disputes"]) + ledger_v3_disputed,
            settled_jobs=settled["jobs"] if settled else 0,
            settled_stroops=int(settled["stroops"]) if settled else 0,
            last_seen_at=dispatch["last_seen_at"],
            last_claim_at=None,
            updated_at=now,
        )

    @outage_boundary(STORE_NAME)
    async def settled_since(self, agent_id: str, *, since: float, excluded_payers: frozenset[str]) -> SettledSince:
        async with self._connection() as conn:
            row = await conn.fetchrow(_SETTLED_SINCE_SQL, agent_id, since, sorted(excluded_payers))
        last = row["last_upheld_at"]
        return SettledSince(jobs=int(row["jobs"]), last_upheld_at=None if last is None else float(last))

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
    """Stop the background work, then release the store and forget it; safe to call twice.

    A refresh or liveness write still pending would otherwise run after the
    close and open a new store (on Postgres, a pool nothing closes). Drain the
    outcome writer before this: queued outcomes are dropped here.
    """
    global _store
    for task in (_refresher, _liveness_writer, _writer):
        if task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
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
            request_refresh(o.agent_id for o in batch)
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
    _reset_refresh()
    _reset_liveness()


# ── derivation: one agent's row, refreshed on activity ────────────────────
#
# Nothing here runs on a timer. A refresh is requested after a batch of
# outcomes is stored and after ingested events name an agent, and S2-13
# requests one for a stale row during a decompose; requests for one agent are
# coalesced to at most one refresh per REFRESH_COALESCE_SECONDS (with one
# trailing refresh, so the last activity is never missed). The refresher task
# exits as soon as nothing is due.

REFRESH_COALESCE_SECONDS = 10.0
# S2-13 schedules a refresh for a row older than this.
STALE_AFTER_SECONDS = 86_400.0

RefreshedCallback = Callable[[AgentMetrics], Awaitable[None]]

_refreshed_callbacks: list[RefreshedCallback] = []
_dirty: dict[str, None] = {}  # an ordered set
_last_refresh: dict[str, float] = {}  # monotonic, per agent, pruned past the coalescing window
_refresher: asyncio.Task[None] | None = None
_refresh_wake: asyncio.Event | None = None
_refresh_failing = False


def _owner_of(agent_id: str) -> str | None:
    """Who may not pay an agent and have it count: its owner, or the treasury for a built-in.

    None when that cannot be known (an agent not in the mirror, no treasury
    declared, a register naming two), and then no settled work counts.
    """
    if get_worker(agent_id) is not None:
        try:
            return platform_treasury.treasury_address()
        except platform_treasury.TreasuryError as e:
            logger.warning("selection metrics: no treasury to compare built-in payers with (%s)", e)
            return None
    agent = state.agents.get(agent_id)
    owner = getattr(agent, "owner", None) if agent is not None else None
    return owner if isinstance(owner, str) and owner else None


async def refresh(agent_id: str, *, owner: str | None = None, now: float | None = None) -> AgentMetrics:
    """Derive `agent_id`'s row from the last WINDOW_DAYS, store it and return it as stored.

    `owner` defaults to the registry's (or the treasury, for a built-in).
    Raises StoreUnavailable when the store cannot be reached.
    """
    at = time.time() if now is None else now
    whose = owner if owner is not None else _owner_of(agent_id)
    store = get_metrics_store()
    derived = await store.derive(agent_id, since=at - WINDOW_SECONDS, owner=whose, now=at)
    stored = await store.upsert_metrics(derived)
    for callback in list(_refreshed_callbacks):
        try:
            await callback(stored)
        except Exception:
            logger.exception("a selection metrics callback failed; the next one still runs")
    return stored


async def refresh_many(agent_ids: Iterable[str]) -> None:
    """Refresh each agent once, in order."""
    for agent_id in dict.fromkeys(agent_ids):
        await refresh(agent_id)


async def get_many(agent_ids: Sequence[str]) -> dict[str, AgentMetrics]:
    """The stored rows for `agent_ids`, in one read; a missing agent is absent."""
    return await get_metrics_store().get_many(agent_ids)


async def ensure_rows(agent_ids: Sequence[str]) -> int:
    """A never-computed row for each agent without one; never overwrites or deletes."""
    return await get_metrics_store().ensure_rows(agent_ids)


async def promotion_jobs(agent_id: str, *, since: float) -> SettledSince | None:
    """A canary agent's jobs toward promotion since `since` (S2-11); None when its owner is unknown.

    Excludes its owner's payments (OD-B6) and every wallet on the team
    register (S11-F): the team's own buyers count in the metrics, never toward
    an outside agent's graduation. The owner comes from the registry mirror,
    as the metrics' does, never from an RPC read; with none, self-pay cannot
    be ruled out and nothing is counted. The register is imported lazily, as
    platform_treasury does: the adoption service imports the registry mirror.
    """
    owner = _owner_of(agent_id)
    if owner is None:
        return None
    from . import adoption_svc

    excluded = frozenset({owner, *(w.address for w in adoption_svc.TEAM_REGISTER)})
    return await get_metrics_store().settled_since(agent_id, since=since, excluded_payers=excluded)


def on_refreshed(callback: RefreshedCallback) -> None:
    """Await `callback` with each row a refresh stores (S2-11)."""
    if callback not in _refreshed_callbacks:
        _refreshed_callbacks.append(callback)


def request_refresh(agent_ids: Iterable[str]) -> None:
    """Ask for these agents' rows to be refreshed soon; coalesced, never raises."""
    global _refresher, _refresh_wake
    try:
        for agent_id in agent_ids:
            _dirty[agent_id] = None
        if not _dirty:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: the request waits for the next one
        if _refresher is not None and not _refresher.done() and _refresher.get_loop() is loop:
            if _refresh_wake is not None:
                _refresh_wake.set()
            return
        _refresh_wake = None
        _refresher = loop.create_task(_refresh_dirty(), name="selection-metrics-refresh")
    except Exception:
        logger.exception("could not request a selection metrics refresh")


async def _refresh_dirty() -> None:
    global _refresh_wake, _refresh_failing
    wake = _refresh_wake = asyncio.Event()
    while _dirty:
        now = time.monotonic()
        due = [a for a in _dirty if now - _last_refresh.get(a, -math.inf) >= REFRESH_COALESCE_SECONDS]
        if not due:
            next_due = min(_last_refresh[a] for a in _dirty) + REFRESH_COALESCE_SECONDS
            wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=max(next_due - now, 0.001))
            continue
        for agent_id in due:
            _dirty.pop(agent_id, None)
            _last_refresh[agent_id] = time.monotonic()
            try:
                await refresh(agent_id)
            except Exception as e:
                if not _refresh_failing:
                    logger.warning(
                        "could not refresh selection metrics for %s (%s); rows stay as they were until the next "
                        "activity — said once per outage",
                        agent_id,
                        type(e).__name__,
                    )
                _refresh_failing = True
            else:
                if _refresh_failing:
                    logger.info("selection metrics refresh works again")
                _refresh_failing = False
        cutoff = time.monotonic() - REFRESH_COALESCE_SECONDS
        for agent_id in [a for a, t in _last_refresh.items() if t < cutoff and a not in _dirty]:
            del _last_refresh[agent_id]


async def drain_refreshes(timeout: float = 5.0) -> None:
    """Wait for every requested refresh to run; at shutdown, and in tests."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _refresher is not None and not _refresher.done() and loop.time() < deadline:
        await asyncio.sleep(0.005)


def _reset_refresh() -> None:
    global _refresher, _refresh_wake, _refresh_failing
    _refreshed_callbacks.clear()
    _dirty.clear()
    _last_refresh.clear()
    _refresher = None
    _refresh_wake = None
    _refresh_failing = False


# ── liveness hooks: S2-10's probe and S2-40's pull lane ───────────────────


async def touch_liveness(agent_id: str, last_claim_at: float | None = None, last_seen_at: float | None = None) -> None:
    """Move `agent_id`'s claim and seen times forward (S2-40's write-behind flush).

    Makes a never-computed row for an agent without one; never moves a time
    backwards; never touches the derived signals. Raises StoreUnavailable.
    """
    if last_claim_at is None and last_seen_at is None:
        return
    await get_metrics_store().touch_liveness(agent_id, last_claim_at=last_claim_at, last_seen_at=last_seen_at)


_seen: dict[str, float] = {}  # agent -> latest passing probe, waiting to be written
_liveness_writer: asyncio.Task[None] | None = None
_liveness_failing = False


def note_seen(agent_id: str, ok: bool, at: float) -> None:
    """S2-10's probe listener: a passing probe marks the agent seen at `at`.

    Never raises, never awaits: the time is queued and written by a task that
    exits once there is nothing left. A probe is not a dispatch outcome, and a
    failed one says nothing about when the agent was last seen.
    """
    global _liveness_writer
    try:
        if not ok:
            return
        _seen[agent_id] = max(at, _seen.get(agent_id, at))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: written with the next probe
        if _liveness_writer is None or _liveness_writer.done() or _liveness_writer.get_loop() is not loop:
            _liveness_writer = loop.create_task(_write_seen(), name="selection-metrics-liveness")
    except Exception:
        logger.exception("could not note a passing probe for %s", agent_id)


async def _write_seen() -> None:
    global _liveness_failing
    while _seen:
        agent_id = next(iter(_seen))
        at = _seen.pop(agent_id)
        try:
            await touch_liveness(agent_id, last_seen_at=at)
        except Exception as e:
            if not _liveness_failing:
                logger.warning(
                    "could not store an agent's liveness (%s); it is dropped, and the next probe tries again — "
                    "said once per outage",
                    type(e).__name__,
                )
            _liveness_failing = True
        else:
            if _liveness_failing:
                logger.info("agent liveness is stored again")
            _liveness_failing = False


async def drain_liveness(timeout: float = 5.0) -> None:
    """Wait for every noted probe to be written; at shutdown, and in tests."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while _liveness_writer is not None and not _liveness_writer.done() and loop.time() < deadline:
        await asyncio.sleep(0.005)


def _reset_liveness() -> None:
    global _liveness_writer, _liveness_failing
    _seen.clear()
    _liveness_writer = None
    _liveness_failing = False
