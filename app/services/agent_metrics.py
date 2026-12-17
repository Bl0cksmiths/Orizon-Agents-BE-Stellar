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
from collections.abc import Sequence
from dataclasses import dataclass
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
