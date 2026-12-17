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

import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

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
