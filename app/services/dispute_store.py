"""Where a settlement and its disputes live — durably (story 4.02, ADR 0002).

A dispute window is a promise made to a buyer at settlement time: *you may
dispute this work until 14:32 tomorrow*. Everything the promise rests on has to
outlive the process that made it, and nothing in `app/state.py` does. That store
holds 200 tasks, **evicts finished ones first** — which is exactly the set a
buyer disputes — and loses all of it on restart, which Render's free tier does
whenever the service idles. A window measured in hours cannot live there.

Nor can the facts a dispute is judged against be recovered afterwards: the
`job_id` is a local in `_settle_onchain`, the payer is a parameter of `_run`, and
there has never been a per-step charged amount or a settlement timestamp
anywhere. So settlement is recorded here, once, at the moment it happens.

The shape follows `binding_store.py` deliberately, down to the lazy driver
import and the append-only tables: same seam, same failure modes, one pattern to
learn. Timestamps are epoch seconds from our own clock, never the database's, so
no timezone conversion sits between what was promised and what is later read.

Durably, that is three tables. `workflow_settlements` holds one row per settled
workflow, the step breakdown in a single JSON column; `dispute_events` holds one
row per status transition, so a dispute's current state is its newest row and
its history is the audit trail a chargeback is answered with. One dispute per
(job_id_hex, step_index) is enforced by a partial UNIQUE INDEX rather than by a
read in Python, because two requests for the same step arrive at once and only
the database can settle which of them opened it.

`refund_claims` is the odd one out and the most important (story 4.03): one row
per dispute currently being paid, and the only table here that is not evidence.
It is a mutex, held across a transfer that moves platform money to a buyer and
cannot be undone, and it is written and dropped by the same statements that
move the dispute in and out of `crediting` so the lock and the status cannot
disagree. What is left in it is the queue a human reconciles.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol, TypeVar

from ..config import settings
from .pg_schema import create_schema
from .store_errors import outage_boundary

logger = logging.getLogger(__name__)

# A dispute's lifecycle. `open` is all story 4.02 ever writes; 4.03 adjudicates
# (`upheld` or `rejected`) and pays the credit (`credited`), and 4.04 records
# the on-chain rating.
#
# `crediting` is not a state anybody adjudicates INTO — it is the refund claim
# itself, made durable. A payout has a window between "we decided to pay" and
# "we know whether the transfer landed", and on the far side of that window a
# timed-out submission may still settle. Parking the dispute in `crediting`
# for the duration is what stops a retry paying twice: the claim is the lock,
# and it outlives the process that took it.
#
# Escrow v3 (S2-30) adds two: `resolving` while the arbiter's `resolve` is on
# its way and its outcome unknown — reconciled by reading the hold, never by
# guessing — and `refunded` once the chain paid any refund back to the buyer.
# A v3 dispute goes open → resolving → refunded | rejected; `upheld`,
# `crediting` and `credited` stay v2's platform-credit path.
DisputeStatus = Literal["open", "upheld", "crediting", "credited", "rejected", "resolving", "refunded"]

# How this store is named when its database cannot be reached: in the 503's
# message, in the outage log line and as its key in `store_errors.store_health`.
# Generic on purpose — it says which records are out of reach, never where they
# live.
STORE_NAME = "dispute record"

# Retention for the in-memory fallback ONLY — the store that runs when
# DATABASE_URL is unset (local dev and the hermetic test suite). Postgres keeps
# everything; this cap exists so a long-lived local process cannot grow without
# bound, and it is logged when it bites so nobody mistakes a dropped record for
# a bug in the window arithmetic.
#
# It counts SETTLEMENTS, and there is deliberately no cap of its own on
# disputes. A dispute is the record that a step was already contested — and
# perhaps already paid back — so forgetting one while its settlement is still
# held would leave that step looking undisputed. A settlement and the disputes
# filed under it therefore leave together or not at all. Disputes are bounded
# through their settlement instead: one per step (the duplicate rule), and only
# for a step the settlement actually has (`dispute_svc` refuses any other).
# Disputes filed against a job with no settlement held — which the service
# never does — are bounded by the same number of jobs.
#
# The cap is soft in one direction only: a job with an unfinished dispute is
# never shed, and if every job over the cap has one the store grows and logs
# at ERROR rather than forget what is still owed.
_MAX_IN_MEMORY = 500

# Seconds in a UTC day: epoch seconds divided by this, floored, is the UTC
# calendar day a settlement landed on (`count_settled_by_day`).
SECONDS_PER_DAY = 86_400

# The dispute states that still owe something, and so pin their settlement in
# the in-memory store past its cap (see `InMemoryDisputeStore._is_pinned`).
# `resolving` is one: a resolve whose outcome is not yet read from the chain.
# Statuses that are not a verdict, so they never stamp `resolved_at`: a
# dispute opened, or reopened after a resolve that did not land, and a v3
# resolve still in flight (S2-30).
_NOT_VERDICTS: frozenset[str] = frozenset({"open", "resolving"})
_UNFINISHED: frozenset[DisputeStatus] = frozenset({"open", "upheld", "crediting", "resolving"})


# Pool sizing for the Postgres store, taken from binding_store for the reasons
# it gives there rather than by habit.
#
# min_size=0 is the load-bearing one. A free Render instance idles, is spun
# down, and its TCP sockets die with it; a pool that insists on keeping a live
# connection wakes up holding a dead one and hands it to the first request. At
# zero the pool holds nothing while nothing is happening and dials on demand,
# which is also what a serverless Postgres (Neon) wants.
#
# max_size is small because uvicorn runs --workers 1 (render.yaml): this is the
# whole service's connection budget rather than one worker's share of it, and it
# is spent alongside the binding store's own pool, so five here is five more
# connections than that one already holds.
_POOL_MIN_SIZE = 0
_POOL_MAX_SIZE = 5

# Timeouts, because a pool without them turns a database that is merely slow
# into a service that is merely stopped — and this pool is five connections
# wide for the whole process.
#
# asyncpg's defaults are not enough on their own. A connect attempt is bounded
# at 60 seconds, which is a hang as far as an HTTP request is concerned, and a
# COMMAND has no bound at all: a statement that never comes back holds its
# connection for as long as the socket stays open. Five of those and every
# later call waits on `acquire()`, which is also unbounded by default — so one
# unreachable database stops answering disputes, settlements and the routes
# above them, all of which had another answer available.
#
# So each of the three is named. `command_timeout` is the one that matters
# most: it is what guarantees a connection comes back to the pool, which is
# what makes waiting for one finite. The acquire timeout is longer than it on
# purpose — a waiter must not be cut off before the holder it is waiting for
# has been — and the whole worst case is a bounded error instead of a request
# that never returns. They are seconds, and generous ones: every statement here
# is a single indexed row or a table that holds the payouts currently in
# flight, so anything near these numbers is a database in trouble rather than a
# query that needs longer.
_POOL_CONNECT_TIMEOUT = 10.0
_POOL_COMMAND_TIMEOUT = 10.0
_POOL_ACQUIRE_TIMEOUT = 15.0


def _import_asyncpg() -> Any:
    """Import the driver at first Postgres use, never at module import.

    This module is imported on every boot — by the settlement path, and so by
    the hermetic suite and by any checkout that installed only the dev
    requirements. asyncpg is needed solely when DATABASE_URL is set, so
    importing it at module scope would turn an optional dependency into a
    mandatory one and break test collection wherever it is absent. Deferring it
    means a missing driver surfaces here, at the moment something actually
    wanted a database, with the fix in the message instead of as an ImportError
    from an unrelated module three imports away.
    """
    try:
        import asyncpg
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "DATABASE_URL is set but asyncpg is not installed, so settlements and disputes cannot be "
            "stored durably. Install it (`pip install -r requirements.txt`, asyncpg>=0.30,<1) or clear "
            "DATABASE_URL to fall back to the in-memory store."
        ) from exc
    return asyncpg


# The schema, created on first use with CREATE TABLE IF NOT EXISTS. There is no
# migration tooling in this repo and three tables do not justify introducing any:
# the DDL is idempotent, so every boot and every redeploy converges on the same
# schema with no migration step that could fail a deploy at 3am.
#
# `workflow_settlements` is one row per settled workflow and it is APPEND-ONLY,
# like everything durable in this service. Nothing updates a settlement:
# `window_closes_at` is the closing time the buyer was promised and
# `settled_usdc` is what actually moved on-chain, so a row that can be rewritten
# is a row that can quietly move a deadline or raise a credit ceiling after the
# fact. A workflow that somehow settles twice appends a second row and the
# newest one wins (id DESC) — which also means a retried settlement write can
# never fail the path that has just moved money.
#
# `steps` is the whole breakdown in ONE JSONB column (steps_to_json /
# steps_from_json). A child table would cost a join and a transaction for a
# value that is only ever read whole, with the settlement it belongs to. JSONB
# rather than TEXT so the database rejects a malformed breakdown at write time
# instead of a dispute discovering it a day later; asyncpg's default codec for
# jsonb is `str` in both directions, so those two helpers remain the whole of
# the conversion.
#
# Timestamps are DOUBLE PRECISION epoch seconds written from OUR clock — never
# SQL now() — matching SettlementRecord exactly, so no timezone conversion sits
# between what was promised and what is later read.
#
# Both indexes are (key, id DESC) rather than (key): every read here wants the
# NEWEST row for a key, and ordering is by the surrogate `id` rather than by a
# timestamp because two writes landing in the same clock tick must still have a
# defined newest, which a float cannot promise.
_CREATE_SETTLEMENTS_SQL = """
CREATE TABLE IF NOT EXISTS workflow_settlements (
    id               BIGSERIAL PRIMARY KEY,
    task_id          TEXT NOT NULL,
    payer            TEXT NOT NULL,
    auth_id_hex      TEXT NOT NULL,
    job_id_hex       TEXT NOT NULL,
    charge_tx        TEXT,
    proof_tx         TEXT,
    settled_usdc     DOUBLE PRECISION NOT NULL,
    steps            JSONB NOT NULL,
    settled_at       DOUBLE PRECISION NOT NULL,
    window_closes_at DOUBLE PRECISION NOT NULL,
    authorized_stroops NUMERIC(39, 0)
);
-- ADR 0015, on a table live since 4.02: NULLABLE, so every row already
-- written reads "not recorded", never an authorization of zero. NUMERIC
-- because the escrow's amount is an i128, which no BIGINT can hold.
ALTER TABLE workflow_settlements ADD COLUMN IF NOT EXISTS authorized_stroops NUMERIC(39, 0);
CREATE INDEX IF NOT EXISTS workflow_settlements_job_idx
    ON workflow_settlements (job_id_hex, id DESC);
CREATE INDEX IF NOT EXISTS workflow_settlements_task_idx
    ON workflow_settlements (task_id, id DESC);
"""


# `dispute_events` is APPEND-ONLY in the strong sense: a dispute is never
# updated, every status transition INSERTs another row, and the NEWEST row for
# a dispute_id IS that dispute's current state. Story 4.03 pays an upheld
# dispute its credit and 4.04 records the on-chain rating; both go through
# append_status, and neither can overwrite what the buyer was told when the
# dispute was opened. The history is the audit trail — who disputed what, when
# it was upheld, which transaction paid it — and that trail is the evidence the
# marketplace answers a chargeback with, so trading it for an UPDATE would be
# trading away the point of the feature.
#
# Every row carries the WHOLE record rather than a delta, for binding_store's
# tombstone reason: a history row that has to be read alongside its neighbours
# to mean anything is a worse audit record than one that states what happened
# on its own line. It also makes the current state one indexed row rather than
# a fold over a history.
#
# `opening` marks the row that CREATED the dispute (append_status writes FALSE)
# and exists for one purpose: it is the predicate of the partial unique index
# that makes the duplicate rule a database constraint.
#
#   One dispute per (job_id_hex, step_index) is a product rule, and two clicks
#   on "dispute this step" — or a retried request — arrive concurrently. A read
#   in Python cannot enforce it: both requests find nothing and both insert.
#   Neither can a read-then-insert inside one transaction, which is the tempting
#   fix and is NOT a fix at READ COMMITTED (the default, and asyncpg's): both
#   transactions take their snapshot before either has committed, both see no
#   dispute, and both insert. Only SERIALIZABLE or an explicit lock would save
#   it, and both cost every unrelated write in the table.
#
#   A UNIQUE INDEX costs nothing, needs no isolation level and cannot be
#   bypassed by a future caller who forgets the rule. It is PARTIAL — `WHERE
#   opening` — because the table is append-only: the second, third and fourth
#   rows of a dispute repeat its (job_id_hex, step_index) and a total unique
#   index would reject every status transition. Scoping it to the one row that
#   opened the dispute says exactly the rule and nothing more, and it keeps
#   holding after a dispute is resolved, so a rejected dispute cannot be
#   re-opened as a second dispute of the same step.
#
# `note` arrives with story 4.03's adjudication, and `dispute_events` already
# exists wherever 4.02 ran — so the column needs the ALTER as well as its place
# in the CREATE. CREATE TABLE IF NOT EXISTS does nothing whatever to a table
# that is already there, and the first INSERT naming a column the deployed
# table lacks would fail every dispute write on the service. ADD COLUMN IF NOT
# EXISTS keeps the whole block idempotent, which is the property this schema is
# maintained by in place of a migration tool.
#
# `credited_usdc`, `updated_at` and `rating_confirmed` arrive with story 4.06's
# receipt and take the same road for the same reason: the table they join has
# been live since 4.02. All three are NULLABLE, and that is the migration rather
# than laxity — ADD COLUMN gives every row already written a NULL, and NULL is
# exactly what DisputeRecord promises a reader for a row from before 4.06:
# "not known", never a zero credit or a 1970 timestamp.
#
# `inflight_usdc` arrives with the reconcile sweep, by the same road and for
# the same reason. It is the amount of the transfer named by `refund_tx`
# WHILE that transfer's outcome is unknown: written beside the in-flight hash
# when a submission times out, and never read as money that landed. That is
# `credited_usdc`'s job, and the receipt reads that one alone — a buyer shown
# an amount that may never arrive would be shown a promise dressed as a
# payment. It exists because a timed-out row otherwise records a hash and no
# amount, so a sweep that later finds the transfer landed would have to
# re-derive what it was for. NULLABLE, like the receipt's three: every row
# written before it, and every row with no transfer in flight, says "none".
#
# The three read indexes carry (key..., id DESC) so "the newest row for this
# dispute / this step / this task" is served from the index without a sort.
_CREATE_DISPUTES_SQL = """
CREATE TABLE IF NOT EXISTS dispute_events (
    id              BIGSERIAL PRIMARY KEY,
    dispute_id      TEXT NOT NULL,
    job_id_hex      TEXT NOT NULL,
    task_id         TEXT NOT NULL,
    step_index      INTEGER NOT NULL,
    agent_id        TEXT NOT NULL,
    payer           TEXT NOT NULL,
    reason          TEXT NOT NULL,
    status          TEXT NOT NULL,
    charged_usdc    DOUBLE PRECISION NOT NULL,
    creditable_usdc DOUBLE PRECISION NOT NULL,
    opened_at       DOUBLE PRECISION NOT NULL,
    resolved_at     DOUBLE PRECISION,
    refund_tx       TEXT,
    rating_tx       TEXT,
    note            TEXT,
    credited_usdc   DOUBLE PRECISION,
    updated_at      DOUBLE PRECISION,
    rating_confirmed BOOLEAN,
    inflight_usdc   DOUBLE PRECISION,
    opening         BOOLEAN NOT NULL DEFAULT FALSE
);
ALTER TABLE dispute_events ADD COLUMN IF NOT EXISTS note TEXT;
ALTER TABLE dispute_events ADD COLUMN IF NOT EXISTS credited_usdc DOUBLE PRECISION;
ALTER TABLE dispute_events ADD COLUMN IF NOT EXISTS updated_at DOUBLE PRECISION;
ALTER TABLE dispute_events ADD COLUMN IF NOT EXISTS rating_confirmed BOOLEAN;
ALTER TABLE dispute_events ADD COLUMN IF NOT EXISTS inflight_usdc DOUBLE PRECISION;
CREATE UNIQUE INDEX IF NOT EXISTS dispute_events_one_per_step_idx
    ON dispute_events (job_id_hex, step_index) WHERE opening;
CREATE INDEX IF NOT EXISTS dispute_events_dispute_idx
    ON dispute_events (dispute_id, id DESC);
CREATE INDEX IF NOT EXISTS dispute_events_step_idx
    ON dispute_events (job_id_hex, step_index, id DESC);
CREATE INDEX IF NOT EXISTS dispute_events_task_idx
    ON dispute_events (task_id, dispute_id, id DESC);
"""

# The refund mutex (story 4.03). One row per dispute that is mid-payout, and
# the PRIMARY KEY is the whole mechanism: `INSERT ... ON CONFLICT DO NOTHING`
# is atomic in a single statement, so exactly one of any number of concurrent
# claimants inserts and the rest come back empty.
#
# A separate table rather than a partial unique index over `dispute_events`,
# for two reasons. That table is append-only, so a uniqueness rule scoped to
# "is crediting" would forbid the SECOND claim after a failed transfer was
# released — and a buyer who was not paid must stay payable. And an advisory
# lock would not work here either: this store issues one statement per call,
# and every CTE in a statement shares the snapshot taken before the lock could
# be acquired, so the lock would guard nothing.
#
# Rows are deleted on release and on completion, always by the same statement
# that writes the status the transition implies — so a row that outlives its
# payout is a dispute genuinely stuck mid-flight, which is exactly what an
# operator needs to find during reconciliation. `list_refund_claims` is that
# read, and it is why the claim time is stored.
#
# Where the two failure modes cannot both be closed, this table BLOCKS rather
# than forgets, and that is a decision rather than an accident. A claim that
# evaporates lets a buyer be paid twice out of the platform wallet, and nothing
# takes the second transfer back; a claim that outlives its payout only delays
# one, and the delay is visible in the queue. So a claim held over a dispute
# that is NOT `crediting` — which no path here can produce, but a hand-written
# row or a hand-edited status could — refuses every later claim, and cannot be
# released either, because dropping a claim that another payer may still be
# signing against is the double payment this table exists to prevent. The way
# out is deliberately the slow one: establish from the chain whether the buyer
# was paid, then record that decision with append_status, which drops the claim
# in the same statement.
_CREATE_REFUND_CLAIMS_SQL = """
CREATE TABLE IF NOT EXISTS refund_claims (
    dispute_id  TEXT PRIMARY KEY,
    claimed_at  DOUBLE PRECISION NOT NULL
);
"""

# Escrow v3's holds (S2-30, ADR 0020): one row per paid step a v3 `settle`
# wrote, mirroring `hold(hold_id)` on chain.
#
# The one MUTABLE table in this store, and deliberately so. `dispute_events`
# and `workflow_settlements` are evidence and never change; a hold is a cache
# of chain state that the chain itself serializes — every second move out of a
# state is BadState on chain — so a compare-and-set UPDATE on `state` is safe,
# and a receipt needs one indexed row per step rather than a fold over events.
# The audit trail of a hold is the chain's own events, which the ingester
# copies into `chain_events`.
#
# Keyed on (escrow, hold_id_hex): a hold id is sha256(auth ‖ index) and names
# no escrow, so the same id can exist on both v3 instances (R-04's finding).
# Money is BIGINT stroops — a hold is at most one step's price — and time is
# the ledger's seconds, as the contract stores it. `release_after_estimated`
# marks a window the backend could not read back at settle (a failed hold
# read): the sweeper re-reads the hold before it releases anything.
#
# `release_attempts` and `last_error` are the sweeper's bookkeeping; while the
# API is idle it keeps them in memory and writes them on the next activity
# (OD-E20), so they can lag the chain and are never read as its state.
#
# The partial index serves the sweeper's one boot read, the holds that can
# still move (held or disputed); the other two serve the receipt.
_CREATE_ESCROW_HOLDS_SQL = """
CREATE TABLE IF NOT EXISTS escrow_holds (
    escrow           TEXT NOT NULL,
    hold_id_hex      TEXT NOT NULL,
    auth_id_hex      TEXT NOT NULL,
    job_id_hex       TEXT NOT NULL,
    task_id          TEXT NOT NULL,
    step_index       INTEGER NOT NULL,
    hold_index       INTEGER NOT NULL,
    agent_id         TEXT NOT NULL,
    owner            TEXT NOT NULL,
    payer            TEXT NOT NULL,
    amount_stroops   BIGINT NOT NULL CHECK (amount_stroops > 0),
    release_after    BIGINT NOT NULL,
    release_after_estimated BOOLEAN NOT NULL DEFAULT FALSE,
    state            TEXT NOT NULL CHECK (state IN ('held', 'disputed', 'released', 'resolved')),
    settle_tx        TEXT NOT NULL,
    dispute_tx       TEXT,
    reason_hash_hex  TEXT,
    resolve_tx       TEXT,
    refund_bps       INTEGER CHECK (refund_bps BETWEEN 0 AND 10000),
    refund_stroops   BIGINT,
    paid_stroops     BIGINT,
    release_tx       TEXT,
    release_attempts INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    updated_at       DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (escrow, hold_id_hex)
);
CREATE INDEX IF NOT EXISTS escrow_holds_open_idx
    ON escrow_holds (release_after) WHERE state IN ('held', 'disputed');
CREATE INDEX IF NOT EXISTS escrow_holds_job_idx
    ON escrow_holds (job_id_hex, step_index);
CREATE INDEX IF NOT EXISTS escrow_holds_task_idx
    ON escrow_holds (task_id, step_index);
"""

# The text behind an on-chain `reason_hash` (S2-30). The buyer's reason never
# goes on chain, only its sha256; this keeps the words, stashed when the
# open_dispute transaction is BUILT, and read when the chain says the hold is
# Disputed. A stash alone opens nothing. Keyed by the hash as well as the
# hold, so a rebuilt transaction with other words never overwrites the words
# a landed one committed to; a second identical stash is a no-op.
_CREATE_DISPUTE_REASONS_SQL = """
CREATE TABLE IF NOT EXISTS dispute_reasons (
    escrow          TEXT NOT NULL,
    hold_id_hex     TEXT NOT NULL,
    reason_hash_hex TEXT NOT NULL,
    payer           TEXT NOT NULL,
    reason          TEXT NOT NULL,
    created_at      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (escrow, hold_id_hex, reason_hash_hex)
);
"""

# Each hold's ratings on ReputationLedger v3 (S2-33), beside the hold they are
# bound to. The ledger keys a rating on (escrow, hold_id, kind) (R-04), so one
# row holds at most one automatic and one buyer rating and one recorded
# dispute. These columns mirror what landed, for the receipt; the ledger is the
# truth for scores. `rating_error` is the last automatic write's failure: a
# LEDGER_V3_ERRORS name, or `rpc` for one that may still have landed, with its
# hash in `auto_rating_tx`. `dispute_recorded_tx` is `replay` when the ledger
# answered that the dispute was recorded by an earlier attempt. Additive and
# idempotent, so it runs on every boot beside the table it alters.
_ALTER_ESCROW_HOLDS_RATINGS_SQL = """
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS auto_rating INTEGER CHECK (auto_rating BETWEEN 0 AND 100);
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS auto_rating_tx TEXT;
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS buyer_rating INTEGER CHECK (buyer_rating BETWEEN 0 AND 100);
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS buyer_rating_tx TEXT;
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS buyer_rated_at DOUBLE PRECISION;
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS dispute_recorded_tx TEXT;
ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS rating_error TEXT;
"""


# The reconciliation queue, oldest claim first — every payout that started and
# has not finished, which on this path means every buyer who may be waiting on
# a transfer nobody is going to retry for them.
#
# `dispute_id` breaks a tie between two claims taken in the same clock tick, so
# two reads of an unchanged table cannot come back in different orders. No
# LIMIT: a queue with enough rows to need paging is an incident, and truncating
# it would hide exactly the row that made it one.
_SELECT_REFUND_CLAIMS_SQL = """
SELECT dispute_id, claimed_at
FROM refund_claims
ORDER BY claimed_at, dispute_id
"""


# The newest settlement for one job, and for one task.
#
# `ORDER BY id DESC LIMIT 1` rather than a unique key on job_id_hex, because
# the table is append-only: if a workflow ever settles twice — a retried
# charge, a replayed callback — the second row is the truth and the first is
# history. Both reads are served straight off the (key, id DESC) indexes.
#
# `steps::text` rather than `steps`: the column is JSONB, and rendering it as
# text guarantees the value asyncpg hands back is the string steps_from_json
# parses, whatever json codec a future caller may set on the pool.
_SELECT_SETTLEMENT_BY_JOB_SQL = """
SELECT task_id, payer, auth_id_hex, job_id_hex, charge_tx, proof_tx,
       settled_usdc, steps::text AS steps, settled_at, window_closes_at, authorized_stroops
FROM workflow_settlements
WHERE job_id_hex = $1
ORDER BY id DESC
LIMIT 1
"""

_SELECT_SETTLEMENT_BY_TASK_SQL = """
SELECT task_id, payer, auth_id_hex, job_id_hex, charge_tx, proof_tx,
       settled_usdc, steps::text AS steps, settled_at, window_closes_at, authorized_stroops
FROM workflow_settlements
WHERE task_id = $1
ORDER BY id DESC
LIMIT 1
"""


# Settled workflows per UTC day, for the dashboard overview. One workflow is one
# job: a job that wrote a second row (the seal's proof_tx) is still one
# settlement, so the newest row per job is taken first — the same "newest row
# wins" every other read here applies, served by workflow_settlements_job_idx.
# `settled_at` is epoch seconds and epoch days are UTC days (POSIX time has no
# leap seconds), so `floor(settled_at / 86400)` is the UTC calendar day with no
# timezone in the database involved. One row per day that saw a settlement:
# the result grows by at most one row a day, never with the table.
_COUNT_SETTLED_BY_DAY_SQL = """
SELECT floor(settled_at / 86400)::bigint AS day, count(*) AS settled
FROM (
    SELECT DISTINCT ON (job_id_hex) settled_at
    FROM workflow_settlements
    ORDER BY job_id_hex, id DESC
) AS jobs
GROUP BY day
ORDER BY day
"""


# Record a settlement. A plain INSERT with no RETURNING: the caller already
# holds the record it handed us — settled_at and window_closes_at included,
# both stamped by the execution path's own clock — so there is nothing to read
# back, and nothing here is derived from the row.
#
# `$8::jsonb` states the cast rather than leaving it to inference, so the
# breakdown is validated as JSON by the database on the way in.
_INSERT_SETTLEMENT_SQL = """
INSERT INTO workflow_settlements (
    task_id, payer, auth_id_hex, job_id_hex, charge_tx, proof_tx,
    settled_usdc, steps, settled_at, window_closes_at, authorized_stroops
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11)
"""


# A dispute's current state is its NEWEST event row, so every read here is the
# same shape: filter, `ORDER BY id DESC`, take one. No fold over the history and
# no join, because each row already carries the whole record.
_SELECT_DISPUTE_SQL = """
SELECT dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
       charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
       credited_usdc, updated_at, rating_confirmed, inflight_usdc
FROM dispute_events
WHERE dispute_id = $1
ORDER BY id DESC
LIMIT 1
"""

# The dispute of one step, which is how a second "dispute this step" request
# finds the first one to answer with. Safe as a LIMIT 1 precisely because of the
# partial unique index: a (job_id_hex, step_index) pair can only ever have had
# one dispute opened against it, so its newest event row is that dispute's
# current state rather than one of several disputes' states.
_SELECT_DISPUTE_BY_STEP_SQL = """
SELECT dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
       charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
       credited_usdc, updated_at, rating_confirmed, inflight_usdc
FROM dispute_events
WHERE job_id_hex = $1 AND step_index = $2
ORDER BY id DESC
LIMIT 1
"""

# Every dispute of one task, each collapsed to its current state. DISTINCT ON
# (dispute_id) with ORDER BY dispute_id, id DESC keeps the newest row per
# dispute — the (task_id, dispute_id, id DESC) index serves that ordering
# directly — and the outer ORDER BY re-sorts them the way a human reads a
# receipt: oldest dispute first, and a stable tiebreak by step for two opened in
# the same clock tick. A caller listing a task's disputes must not see them
# shuffle between two identical requests.
_SELECT_DISPUTES_FOR_TASK_SQL = """
SELECT dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
       charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
       credited_usdc, updated_at, rating_confirmed, inflight_usdc
FROM (
    SELECT DISTINCT ON (dispute_id) *
    FROM dispute_events
    WHERE task_id = $1
    ORDER BY dispute_id, id DESC
) AS latest
ORDER BY opened_at, step_index
"""


# Open a dispute — the statement the duplicate rule is enforced by.
#
# `opening` is TRUE, so this row (and only this row) is covered by
# dispute_events_one_per_step_idx. Two concurrent requests for the same step
# therefore cannot both land: the second blocks until the first commits and is
# then refused by the index, whatever isolation level either of them runs at.
#
# ON CONFLICT ... DO NOTHING rather than catching a unique violation, for two
# reasons. It keeps a loser on the ordinary return path instead of an exception
# whose class would have to be imported from asyncpg — the one import this
# module goes out of its way not to make at module scope — and DO NOTHING is
# the only ON CONFLICT clause that does not modify the conflicting row, so the
# append-only rule still holds (DO UPDATE would be an UPDATE wearing a hat).
# The conflict target repeats the index predicate, `WHERE opening`, because
# that is how Postgres infers a PARTIAL index; without it the statement would
# not match this index at all.
#
# RETURNING is how the caller learns which it was: a row means this insert won
# the step, no row means another dispute already owns it and open_dispute reads
# that one back to hand to DuplicateDisputeError.
#
# `updated_at` ($17) is the opening moment itself — open_dispute passes
# `opened_at` — because opening IS the dispute's first change of state, and a
# receipt reading "last changed: never" beside "opened at 14:32" would be
# answering a question it has the answer to.
_INSERT_DISPUTE_SQL = """
INSERT INTO dispute_events (
    dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
    charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
    credited_usdc, updated_at, rating_confirmed, inflight_usdc, opening
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, TRUE)
ON CONFLICT (job_id_hex, step_index) WHERE opening DO NOTHING
RETURNING dispute_id
"""


# The per-dispute mutex every append queues on, taken in its own statement
# immediately before _APPEND_STATUS_SQL and inside the same transaction, so the
# two run as one.
#
# Its own statement, and that is the whole reason it works. `FOR UPDATE` on the
# `latest` CTE is legal and looks like the fix, but at READ COMMITTED a
# statement that WAITS on a row lock does not re-take its snapshot when it
# wakes: the row it was blocked on is re-checked, and a row another transaction
# INSERTED while it waited stays invisible. The blocked appender would take the
# lock and then copy forward the very row it read before it waited, which is
# the lost update again with a lock in front of it. A new command in the same
# transaction DOES take a new snapshot — that is what READ COMMITTED means —
# so the statement that reads `latest` has to be the one AFTER the lock.
#
# The OPENING row is the thing locked, not the newest one, and the difference
# is not cosmetic. A dispute's newest row changes with every transition, so two
# appenders can end up holding locks on two different rows and neither waits
# for the other. The opening row is written once, exists for every dispute, and
# is never superseded, so every appender for one dispute queues on the same
# row. The lock is released when the transaction ends, which is what holds the
# lock and the append together.
#
# It also answers whether the dispute exists at all: no opening row, no
# dispute, and RETURNING can then be empty for only one reason.
_LOCK_DISPUTE_SQL = """
SELECT 1
FROM dispute_events
WHERE dispute_id = $1 AND opening
FOR UPDATE
"""


# Move a dispute to a new status by APPENDING its next event row — the whole of
# what stories 4.03 (credited) and 4.04 (rated) do to a dispute.
#
# One statement, so the row this appends and the mutex it drops cannot come
# apart — but NOT, as this comment claimed until the window was found, because
# the `latest` CTE and the INSERT share a snapshot. They do share one, and that
# buys nothing whatever against a concurrent caller: a snapshot is shared
# WITHIN a statement, and at READ COMMITTED — asyncpg's isolation level and
# Postgres's default — two statements running at once each take their own at
# their own start. This one takes no lock and has no unique index to block on
# (`opening` is FALSE on every row it writes), so both appends read the same
# `latest`, both COALESCE against it, and the second supersedes the first. That
# is a textbook lost update, and what it loses is evidence: the note that
# explains a rejection to the buyer, or the refund_tx and credited_usdc pair
# that records that they were paid — the module's own example of "a credit and
# a rating landing together" is exactly the case it gets wrong.
#
# What closes that window is _LOCK_DISPUTE_SQL, taken by `append_status` in the
# same transaction immediately before this statement.
#
# The immutable half of the record is copied forward from `latest` rather than
# re-supplied by the caller. A caller that had to restate the payer, the reason
# and the charged amount on every transition is a caller that can restate them
# WRONGLY, and this table is evidence.
#
# COALESCE is what makes a partial update mean "leave the rest alone": a
# transition that names only a refund_tx keeps the rating_tx and the
# adjudicator's note already recorded. The note is carried exactly that way and
# for the same reason: it is the explanation the buyer was given for a
# rejection, and a later transition that blanked it would leave their receipt
# saying "rejected" with no reason, which is the one thing 4.06 made a
# rejection unable to say.
# `resolved_at` falls through three values in order — the one the caller gave,
# the one already on the record, then $7, this process's clock — so the moment a
# dispute was first resolved is stamped once and never moved by a later event.
# The casts are explicit because an untyped NULL parameter inside COALESCE is
# ambiguous to the planner.
#
# Story 4.06's receipt adds three columns, and they split the same way.
# `credited_usdc` ($8) and `rating_confirmed` ($9) are facts a transition may
# or may not know, so they are COALESCEd like the hashes: the rating that lands
# after a credit names no amount, and must not blank the one the buyer was
# paid. COALESCE is also what lets a rating move from unconfirmed to confirmed.
# It returns its first NON-NULL argument, and FALSE is not NULL — so a caller
# naming TRUE replaces a recorded FALSE, while a caller naming nothing passes
# NULL and keeps it. The argument order is the whole of that: written the other
# way round, COALESCE(latest.rating_confirmed, $9) would make the first answer
# permanent, and a rating that timed out would read "unconfirmed" forever after
# the ledger vouched for it.
#
# What COALESCE alone got WRONG is the other direction, and for the same
# reason: FALSE is not NULL, so a caller naming FALSE replaced a recorded TRUE.
# Story 4.04 writes exactly that pair when a submission times out — a fresh
# hash beside `rating_confirmed=False` — so a rating the ledger had already
# vouched for was downgraded to "in flight" by a later attempt, and the receipt
# went on to deny something that had happened. A confirmation is therefore
# MONOTONIC: once TRUE it stays TRUE, whatever a later transition says. NULL
# still means "this transition does not say", and a rating that was never
# submitted stays NULL rather than becoming FALSE — which is the distinction
# DisputeRecord promises a reader of a receipt.
#
# `inflight_usdc` ($11) is COALESCEd like the hash it describes: the row that
# records a timed-out submission names both, and a later transition that
# names neither keeps them. It is never cleared here, because nothing written
# by this statement proves a transfer did not land; the two statements that
# DO say "nothing landed" (the claim and the release) clear it with the hash.
#
# `updated_at` is $7 outright and never COALESCEd, because it is the one column
# every transition exists to move. It is the same reading of the clock as the
# `resolved_at` fallback, so the transition that first resolves a dispute
# records the two as equal, and every later one moves only `updated_at`.
#
# `opening` is FALSE, and that is load-bearing rather than cosmetic: a
# transition row that claimed to be an opening would collide with its own
# dispute's opening row in the partial unique index, and every resolution in
# the system would fail.
#
# `expected_status` ($10) is the PRECONDITION, and it is what makes a
# transition safe to compute from a read taken a round trip earlier. A caller
# reads the dispute, decides, and appends; between those two the dispute can be
# claimed, credited or adjudicated by somebody else, and an unconditional
# append writes the stale decision anyway — dragging `credited` back to
# `upheld`, where it is claimed and paid a SECOND time out of the platform
# wallet, or `rejected` to `upheld`, paying a dispute that was adjudicated
# against the buyer's claim. Naming the status the decision was made from
# refuses the write instead: the INSERT selects from `latest` only while its
# status still matches, so nothing is written and RETURNING comes back empty.
#
# `expected_refund_tx` ($12) narrows the same precondition to ONE transfer,
# and it exists for the reconcile sweep. A sweep decides from the chain's
# answer about the hash it read; between that read and this write the dispute
# can be released and claimed again, and it is then `crediting` over a NEW
# transfer the sweep knows nothing about. The status alone would match, and a
# verdict about the old transfer would close the dispute over the new one.
# Naming the hash refuses that: the write lands only while the dispute is
# still waiting on the transaction the decision was made about. A NULL hash on
# record never equals anything, so a claim that has not yet been handed a
# transfer is refused too.
#
# NULL means unconditional, and that is a decision rather than a default nobody
# made. The reconciliation writes in docs/disputes.md are made by a person who
# has read the chain and is correcting the record ON PURPOSE — the one caller
# whose write has to land whatever the dispute currently says.
#
# `finished` drops the refund mutex when this transition ends the dispute, in
# the same statement rather than in a second call after it. A dispute that has
# been credited or rejected is not mid-payout, and a claim row that outlived
# the credit it was taken for would leave `refund_claims` holding a lock over a
# dispute that is already paid — which costs nobody money but makes the
# reconciliation queue lie, and a queue that lists finished work is a queue
# operators learn to ignore. The rule lives in the SQL and not in an `if` above
# the call, so a future transition cannot forget it.
#
# It is gated on the transition this statement is actually WRITING, and that is
# load-bearing rather than tidy: a data-modifying CTE is executed whether or
# not the INSERT beside it produces a row, so conditioned on the new status
# alone — which is all it was — the DELETE fired for a transition the
# precondition had just refused. A `reject` computed from a stale read of an
# `open` dispute is refused by the precondition and yet still dropped the claim
# row protecting a transfer that was already on the network; the buyer waiting
# on it then vanished from `list_refund_claims()`, which is the only queue a
# human reconciles from, and another payer could take the claim and sign a
# second transfer. The EXISTS repeats the precondition so the mutex moves only
# when the trail does. It also stops firing for a dispute that has no history
# at all, which used to drop a stray claim silently — this table blocks rather
# than forgets, and a row nobody can account for is exactly the row an operator
# has to see.
#
# `resolved_at` is the verdict's time, stamped once: `open` (a reopen) and
# `resolving` (a v3 resolve in flight) are not verdicts and never stamp it
# (S2-30; `_NOT_VERDICTS` is the in-memory twin).
_APPEND_STATUS_SQL = """
WITH latest AS (
    SELECT *
    FROM dispute_events
    WHERE dispute_id = $1
    ORDER BY id DESC
    LIMIT 1
),
finished AS (
    DELETE FROM refund_claims
    WHERE dispute_id = $1
      AND $2 IN ('credited', 'rejected')
      AND EXISTS (
          SELECT 1
          FROM latest
          WHERE ($10::text IS NULL OR latest.status = $10::text)
            AND ($12::text IS NULL OR latest.refund_tx = $12::text)
      )
    RETURNING dispute_id
)
INSERT INTO dispute_events (
    dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
    charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
    credited_usdc, updated_at, rating_confirmed, inflight_usdc, opening
)
SELECT latest.dispute_id, latest.job_id_hex, latest.task_id, latest.step_index,
       latest.agent_id, latest.payer, latest.reason, $2,
       latest.charged_usdc, latest.creditable_usdc, latest.opened_at,
       CASE WHEN $2 IN ('open', 'resolving')
            THEN COALESCE($6::double precision, latest.resolved_at)
            ELSE COALESCE($6::double precision, latest.resolved_at, $7::double precision)
       END,
       COALESCE($3::text, latest.refund_tx),
       COALESCE($4::text, latest.rating_tx),
       COALESCE($5::text, latest.note),
       COALESCE($8::double precision, latest.credited_usdc),
       $7::double precision,
       CASE
           WHEN latest.rating_confirmed THEN TRUE
           ELSE COALESCE($9::boolean, latest.rating_confirmed)
       END,
       COALESCE($11::double precision, latest.inflight_usdc),
       FALSE
FROM latest
WHERE ($10::text IS NULL OR latest.status = $10::text)
  AND ($12::text IS NULL OR latest.refund_tx = $12::text)
RETURNING dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
          charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
          credited_usdc, updated_at, rating_confirmed, inflight_usdc
"""


# Appending a transition row that changes ONLY the status: every other column
# is copied from `latest` verbatim. Both refund-mutex transitions are that
# shape and differ in a single clause — what gates the row — so they share one
# statement instead of spelling the eighteen-column list out twice more, where
# a column added later would go missing from one of them without failing
# anything.
#
# `updated_at` ($2) is the one exception, and it is not a fact about the
# dispute but about this row: the moment the status changed, which is what a
# claim and a release both do. A buyer whose refund has sat in `crediting`
# since this morning is owed that time on their receipt, and a row that
# carried the previous transition's forward would tell them it happened
# whenever the dispute was upheld. For a claim, $2 is the same reading of the
# clock that dates the mutex row, so the queue and the trail agree to the
# instant on when the payout began.
#
# `resolved_at` is carried forward rather than stamped, and that is the
# load-bearing difference from _APPEND_STATUS_SQL. Neither `crediting` nor the
# `upheld` a release restores is a RESOLUTION: a dispute mid-payout has not
# been resolved, and one handed back has been resolved even less. Stamping the
# claim would date the dispute from the moment a payout was ATTEMPTED — and
# since COALESCE keeps the first value forever, the row that finally credits
# the buyer would report that moment instead of its own.
#
# `refund_tx` is the one fact deliberately NOT carried: both rows written here
# are written when no refund has landed. A claim starts a payout that has no
# transaction yet, and a release happens only when nothing landed — a cap
# refusal, a definitive FAILED, a timed-out hash reconciled as never settled.
# Copying the last hash forward put a transaction that FAILED on the buyer's
# receipt as the refund "in flight" for the whole of the next attempt (found
# in story 4.06). The dead hash is not lost: the append-only trail still holds
# it on the row that recorded it. `inflight_usdc` goes with it, because it is
# the amount of the transfer that hash names: an amount left behind would
# describe a transfer the dispute no longer has.
_APPEND_UNRESOLVED_ROW = """
INSERT INTO dispute_events (
    dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
    charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
    credited_usdc, updated_at, rating_confirmed, inflight_usdc, opening
)
SELECT latest.dispute_id, latest.job_id_hex, latest.task_id, latest.step_index,
       latest.agent_id, latest.payer, latest.reason, '{status}',
       latest.charged_usdc, latest.creditable_usdc, latest.opened_at,
       latest.resolved_at, NULL::text, latest.rating_tx, latest.note,
       latest.credited_usdc, $2::double precision, latest.rating_confirmed,
       NULL::double precision,
       FALSE
FROM latest {gate}
RETURNING dispute_id, job_id_hex, task_id, step_index, agent_id, payer, reason, status,
          charged_usdc, creditable_usdc, opened_at, resolved_at, refund_tx, rating_tx, note,
          credited_usdc, updated_at, rating_confirmed, inflight_usdc
"""


# Take the mutex AND move the dispute to `crediting`, in ONE statement.
#
# Two statements cannot do this safely, and the version that tried is worth
# naming: insert the claim, read the status back, append `crediting`. The gap
# between the insert and the append is a window the process can die in — Render
# spins a free instance down whenever it idles — and what it leaves behind is a
# claim row over a dispute still reading `upheld`. Nothing can pay that buyer
# afterwards: the claim refuses every later claimant, and a release refuses
# because the dispute is not `crediting`. They are owed money that no code path
# can send them.
#
# One statement has no such window. A single statement is its own transaction,
# so either the claim row and the `crediting` row are both there or neither is,
# whatever happens to the process between them.
#
# `claim` is where concurrency is settled, and it is settled by the PRIMARY KEY
# and not by the status it reads. Both CTEs share one snapshot, taken before
# either ran, so two claimants racing each other BOTH see `upheld` — a status
# can rule a claim out, never arbitrate between two. The unique index is not
# snapshot-based: exactly one insert lands, the loser's ON CONFLICT DO NOTHING
# returns nothing, and the main INSERT selects through `claim`, so the loser
# writes no event row either.
_CLAIM_REFUND_CTES = """
WITH latest AS (
    SELECT *
    FROM dispute_events
    WHERE dispute_id = $1
    ORDER BY id DESC
    LIMIT 1
),
claim AS (
    INSERT INTO refund_claims (dispute_id, claimed_at)
    SELECT $1, $2 FROM latest WHERE latest.status = 'upheld'
    ON CONFLICT (dispute_id) DO NOTHING
    RETURNING dispute_id
)"""

_CLAIM_REFUND_SQL = _CLAIM_REFUND_CTES + _APPEND_UNRESOLVED_ROW.format(
    status="crediting",
    gate="JOIN claim ON claim.dispute_id = latest.dispute_id",
)

# Give the mutex back AND put the dispute back to `upheld`, in ONE statement,
# for the reason the claim is one: the two are the same fact recorded twice and
# must not be able to come apart. Dropping the mutex first would let another
# payer claim a dispute still reading `crediting`, which then refuses the
# credit a buyer is owed; writing the status first and dying before the DELETE
# would leave a claim row over an `upheld` dispute, which is the wedge
# _CLAIM_REFUND_SQL describes and which nothing can undo.
#
# The gate is the STATUS rather than the claim row, deliberately. A dispute
# that somehow reached `crediting` without a mutex row would be stuck forever
# if a release refused to act without one, and `append_status` is public enough
# that "somehow" is not hypothetical. Gating on the status makes this call
# REPAIR that state instead of preserving it: the dispute goes back to `upheld`
# where it can be claimed again, and the DELETE is a no-op.
#
# $3 is the reconcile sweep's hash precondition, `_APPEND_STATUS_SQL`'s $12
# and for its reason: a release decided from the chain's answer about one
# transfer must not release a claim that has since been taken again over
# another. NULL, which every other caller passes, leaves the gate as it was.
_RELEASE_REFUND_CLAIM_CTES = """
WITH latest AS (
    SELECT *
    FROM dispute_events
    WHERE dispute_id = $1
    ORDER BY id DESC
    LIMIT 1
),
released AS (
    DELETE FROM refund_claims
    WHERE dispute_id = $1 AND EXISTS (
        SELECT 1
        FROM latest
        WHERE latest.status = 'crediting' AND ($3::text IS NULL OR latest.refund_tx = $3::text)
    )
    RETURNING dispute_id
)"""

_RELEASE_REFUND_CLAIM_SQL = _RELEASE_REFUND_CLAIM_CTES + _APPEND_UNRESOLVED_ROW.format(
    status="upheld",
    gate="WHERE latest.status = 'crediting' AND ($3::text IS NULL OR latest.refund_tx = $3::text)",
)


# Ceiling on `SettlementStep.output_summary`. The summary is untrusted — an
# external agent's own words — and the summarizer bounds only one of its two
# branches, so the store states the limit a writer must clean to rather than
# trusting whatever arrives. Long enough for the one line a buyer reads to
# recognise the step; short enough that a hostile endpoint cannot turn a
# settlement row into a dumping ground.
#
# It bounds the CONTENT, not the stored length: `sanitize_untrusted` cuts at
# this many characters and then appends its ` …[truncated]` marker, so a cut
# summary is stored a few characters longer, deliberately, because a reader
# must be able to tell a summary that was cut from one that simply ended.
# The dispute reason no longer makes this trade: a reason past its limit is
# refused, never cut, because the buyer's own words are the record.
OUTPUT_SUMMARY_MAX_CHARS = 280


@dataclass(frozen=True)
class SettlementStep:
    """One step of a settled workflow, as it was charged.

    `price_usdc` is the step's own price — the number a credit for this step is
    computed from. `delivered` is whether the step actually produced output: a
    step that failed was never part of what the buyer paid for, so it cannot be
    disputed (there is nothing to credit).
    """

    step_index: int
    agent_id: str
    agent_name: str | None
    price_usdc: float
    delivered: bool
    # What the step produced, in the one line the trace already showed for it
    # (story 4.05). Kept HERE because the trace is not: it lives in memory, is
    # evicted and is lost on restart, while a buyer has the whole window to
    # dispute — and "what did this step give me" is the evidence a dispute is
    # about. None for a step that delivered nothing, and for every settlement
    # recorded before this field existed.
    output_summary: str | None = None
    # What PaymentEscrow v2's `settle` paid this step's operator, and the
    # receipt that payout minted (ADR 0010). v2 pays per step, so on a v2
    # record a DELIVERED step's `price_usdc` IS this amount — the credit basis
    # the docstring promises — and 0.0 for a delivered step nobody could be
    # paid for (free, or an agent with no on-chain owner), which no dispute can
    # then credit. An undelivered v2 step keeps the plan's quote and 0.0. None on
    # every v1 record: v1 moved one total for the run and minted one receipt,
    # so no step had an amount or a receipt of its own. Kept inside the JSONB
    # `steps` column, so the table's shape does not change.
    paid_usdc: float | None = None
    receipt_id_hex: str | None = None
    # Why a DELIVERED v2 step was paid nothing, so the receipt can say so:
    # "free", "no_onchain_owner" (the seeded catalogue has no on-chain owner,
    # and a payout naming one reverts the whole settle), "owner_unreadable",
    # or "over_authorized_cap". None for a paid step, an undelivered one, and
    # every v1 record.
    unpaid_reason: str | None = None
    # The step's price as the PLAN froze it, in stroops (ADR 0015): what the
    # buyer authorized for this step, whether or not it was then paid. Kept
    # because `price_usdc` above is the credit basis — on a v2 record it is
    # what was PAID, 0.0 for a delivered step nobody could be paid for — so
    # the planned figure, and with it what was returned, would otherwise be
    # lost. None on every record written before it existed.
    planned_stroops: int | None = None
    # The account escrow v2's `settle` paid this step to — `owner_of` its agent,
    # read before the settle and unchangeable after it (the registry has no
    # transfer). The platform treasury for a built-in agent (ADR 0016), the
    # operator's wallet otherwise. None for a step that was not paid, and on
    # every record written before ADR 0016.
    payee: str | None = None


@dataclass(frozen=True)
class SettlementRecord:
    """What a paid workflow settled as, and until when it can be disputed.

    Frozen because a record is evidence, not state. `settled_usdc` is the amount
    that actually moved on-chain, not the sum of the plan's estimates — the
    charge floors its total to dust, and a credit computed from an estimate
    could exceed what was ever paid.

    `window_closes_at` is stamped here rather than recomputed on read: the buyer
    was told a closing time, and tuning `DISPUTE_WINDOW_SECONDS` afterwards must
    not move the deadline for work already done.
    """

    task_id: str
    payer: str
    auth_id_hex: str
    job_id_hex: str
    charge_tx: str | None
    proof_tx: str | None
    settled_usdc: float
    steps: tuple[SettlementStep, ...]
    settled_at: float
    window_closes_at: float
    # The authorization's `max_amount` the settle spent from, in stroops (ADR
    # 0015): with the payouts it proves settled + returned = authorized, and
    # anything above the plan's total is the surplus the settle returned. None
    # on a v1 record and on every record written before it existed.
    authorized_stroops: int | None = None

    def step(self, step_index: int) -> SettlementStep | None:
        """The settled step at `step_index`, or None if this job has no such step."""
        return next((s for s in self.steps if s.step_index == step_index), None)


@dataclass(frozen=True)
class DisputeRecord:
    """One buyer's dispute of one settled step.

    `charged_usdc` is what that step cost and `creditable_usdc` what an upheld
    dispute would credit back under the policy in force when it was opened —
    both frozen at opening time so a later policy change cannot rewrite what the
    buyer was shown.

    `note` is the adjudicator's answer TO THE BUYER: why their dispute was
    rejected, written for them and shown to them on their receipt (story 4.06)
    — so it is written in words the buyer can read, never in the platform's
    internal shorthand or about anybody else's dispute. Every rejection carries
    one, because `dispute_svc.reject` refuses to record a rejection without it:
    a rejection with no explanation is worse than no dispute system. The
    buyer's side is durable from the moment they open it (`reason`, frozen
    there), and an upheld dispute leaves an amount and a transaction hash
    behind — a refusal that said nothing would make the outcome most likely to
    be contested the one with nothing to contest. None on a dispute that was
    never rejected. It is kept EXACTLY as given: bounding and sanitising
    untrusted text is the caller's job, and a store that edited evidence on its
    way in would be a worse store.
    """

    id: str
    job_id_hex: str
    task_id: str
    step_index: int
    agent_id: str
    payer: str
    reason: str
    status: DisputeStatus
    charged_usdc: float
    creditable_usdc: float
    opened_at: float
    resolved_at: float | None = None
    refund_tx: str | None = None
    rating_tx: str | None = None
    note: str | None = None
    # What the refund ACTUALLY transferred, recorded when the dispute is
    # credited (story 4.06). Not `creditable_usdc`: that is the promise frozen
    # at opening, and the transfer is the minimum of it, the step price at the
    # fraction now in force, and what the charge moved (ADR 0008 D4) — so the
    # two can differ, and a receipt that printed the promise beside a Stellar
    # Expert link showing another amount would contradict its own evidence.
    # None until credited, and for every dispute credited before 4.06.
    credited_usdc: float | None = None
    # When this dispute last changed state, in epoch seconds on our own clock
    # (story 4.06). `resolved_at` is stamped once, at the first decision, so a
    # refund that timed out and was reconciled hours later has no other record
    # of when it was credited — and the buyer is owed the time of the step they
    # are actually looking at. None only for records read from before 4.06.
    updated_at: float | None = None
    # Whether `rating_tx` is known to have LANDED (story 4.06). The hash alone
    # cannot say: story 4.04 records it on a SUCCESS and also on a TIMEOUT, so
    # the evidence exists the moment it does — which means a receipt reading
    # the hash as "the agent was rated" could claim a consequence that never
    # happened. True once the ledger has vouched for it (a SUCCESS, or a
    # replay confirming an earlier attempt); False while it is only in flight;
    # None when no rating was ever submitted, or for records from before 4.06.
    rating_confirmed: bool | None = None
    # The amount of the transfer `refund_tx` names while that transfer's fate
    # is UNKNOWN — recorded beside the in-flight hash when a submission times
    # out, so the reconcile sweep can check what it finds on the chain against
    # what was sent. Never money that landed: that is `credited_usdc`, and it
    # is the only one of the two a receipt reads. None whenever no transfer is
    # in flight, and on every row written before the sweep existed.
    inflight_usdc: float | None = None


@dataclass(frozen=True)
class RefundClaim:
    """One payout that started and has not finished.

    A claim is taken before anything is signed and dropped when the dispute is
    credited or rejected, so a claim that is still held is a refund that began
    and did not end: a transfer that timed out and by D3 is never retried
    automatically, a process that died mid-payout, a buyer still waiting.

    `claimed_at` is how long they have been waiting, which is the number that
    decides whether this one needs a human now.
    """

    dispute_id: str
    claimed_at: float


HoldState = Literal["held", "disputed", "released", "resolved"]
_HOLD_STATES: frozenset[str] = frozenset({"held", "disputed", "released", "resolved"})

# The columns a hold row carries, in the order every hold statement names them.
_HOLD_COLUMNS = (
    "escrow",
    "hold_id_hex",
    "auth_id_hex",
    "job_id_hex",
    "task_id",
    "step_index",
    "hold_index",
    "agent_id",
    "owner",
    "payer",
    "amount_stroops",
    "release_after",
    "release_after_estimated",
    "state",
    "settle_tx",
    "dispute_tx",
    "reason_hash_hex",
    "resolve_tx",
    "refund_bps",
    "refund_stroops",
    "paid_stroops",
    "release_tx",
    "release_attempts",
    "last_error",
    "updated_at",
)

# The fields `cas_hold_state` may change beside the state. Named, never `**`
# anything: the identity of a hold (its escrow, id, step, owner and amount) is
# what the chain wrote at settle and never changes.
_HOLD_MUTABLE = (
    "release_after",
    "release_after_estimated",
    "dispute_tx",
    "reason_hash_hex",
    "resolve_tx",
    "refund_bps",
    "refund_stroops",
    "paid_stroops",
    "release_tx",
    "release_attempts",
    "last_error",
)


@dataclass(frozen=True)
class HoldRow:
    """One escrow v3 hold as `escrow_holds` mirrors it (S2-30).

    `state` is the chain's as last read — lowercase, the BE's mapping of the
    contract's u32 — and never ahead of it: every move is written after the
    chain confirmed it. Money is int stroops and `release_after` the ledger's
    seconds. `refund_bps`, `refund_stroops` and `paid_stroops` are set once a
    disputed hold is resolved, from the hold read back after the resolve.
    """

    escrow: str
    hold_id_hex: str
    auth_id_hex: str
    job_id_hex: str
    task_id: str
    step_index: int
    hold_index: int
    agent_id: str
    owner: str
    payer: str
    amount_stroops: int
    release_after: int
    release_after_estimated: bool
    state: HoldState
    settle_tx: str
    updated_at: float
    dispute_tx: str | None = None
    reason_hash_hex: str | None = None
    resolve_tx: str | None = None
    refund_bps: int | None = None
    refund_stroops: int | None = None
    paid_stroops: int | None = None
    release_tx: str | None = None
    release_attempts: int = 0
    last_error: str | None = None

    def __post_init__(self) -> None:
        if self.state not in _HOLD_STATES:
            raise ValueError(f"unknown hold state {self.state!r}")

    def values(self) -> tuple[Any, ...]:
        """The row's values in `_HOLD_COLUMNS` order."""
        return tuple(getattr(self, column) for column in _HOLD_COLUMNS)


def _hold_from_row(row: Any) -> HoldRow:
    """A `HoldRow` from a database row. BIGINT and INTEGER arrive as int already."""

    def maybe_int(value: Any) -> int | None:
        return None if value is None else int(value)

    return HoldRow(
        escrow=row["escrow"],
        hold_id_hex=row["hold_id_hex"],
        auth_id_hex=row["auth_id_hex"],
        job_id_hex=row["job_id_hex"],
        task_id=row["task_id"],
        step_index=int(row["step_index"]),
        hold_index=int(row["hold_index"]),
        agent_id=row["agent_id"],
        owner=row["owner"],
        payer=row["payer"],
        amount_stroops=int(row["amount_stroops"]),
        release_after=int(row["release_after"]),
        release_after_estimated=bool(row["release_after_estimated"]),
        state=row["state"],
        settle_tx=row["settle_tx"],
        updated_at=float(row["updated_at"]),
        dispute_tx=row["dispute_tx"],
        reason_hash_hex=row["reason_hash_hex"],
        resolve_tx=row["resolve_tx"],
        refund_bps=maybe_int(row["refund_bps"]),
        refund_stroops=maybe_int(row["refund_stroops"]),
        paid_stroops=maybe_int(row["paid_stroops"]),
        release_tx=row["release_tx"],
        release_attempts=int(row["release_attempts"]),
        last_error=row["last_error"],
    )


_HOLD_SELECT = "SELECT " + ", ".join(_HOLD_COLUMNS) + " FROM escrow_holds"

# A late record of the same hold (a reconciled settle, a second process) is a
# no-op: the first row stays, and the chain decides its state from there.
_INSERT_HOLD_SQL = (
    "INSERT INTO escrow_holds ("
    + ", ".join(_HOLD_COLUMNS)
    + ") VALUES ("
    + ", ".join(f"${i}" for i in range(1, len(_HOLD_COLUMNS) + 1))
    + ") ON CONFLICT (escrow, hold_id_hex) DO NOTHING"
)
_SELECT_HOLD_SQL = _HOLD_SELECT + " WHERE escrow = $1 AND hold_id_hex = $2"
# One step has at most one hold: one payout per paid step is the v3 rule
# (`_payout_plan(merge=False)`), so the step's newest row is its hold.
_SELECT_HOLD_FOR_STEP_SQL = _HOLD_SELECT + " WHERE job_id_hex = $1 AND step_index = $2 ORDER BY updated_at DESC LIMIT 1"
_SELECT_HOLDS_FOR_TASK_SQL = _HOLD_SELECT + " WHERE task_id = $1 ORDER BY step_index, escrow"
_SELECT_OPEN_HOLDS_SQL = _HOLD_SELECT + " WHERE state IN ('held', 'disputed') ORDER BY release_after, hold_id_hex"

# The compare-and-set every hold move goes through. `$3` is the states the
# caller read; a row no longer in one of them is someone else's move, and
# RETURNING nothing tells the caller so. Each mutable field is written only
# when named (`$k` NULL keeps the column), so a move never erases what an
# earlier one recorded — the dispute's hash survives the resolve.
_CAS_HOLD_SQL = (
    "UPDATE escrow_holds SET state = $4, updated_at = $5, "
    + ", ".join(f"{column} = COALESCE(${i}, {column})" for i, column in enumerate(_HOLD_MUTABLE, start=6))
    + " WHERE escrow = $1 AND hold_id_hex = $2 AND state = ANY($3::text[]) RETURNING "
    + ", ".join(_HOLD_COLUMNS)
)

_INSERT_REASON_SQL = """
INSERT INTO dispute_reasons (escrow, hold_id_hex, reason_hash_hex, payer, reason, created_at)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (escrow, hold_id_hex, reason_hash_hex) DO NOTHING
"""
_SELECT_REASON_SQL = """
SELECT reason FROM dispute_reasons WHERE escrow = $1 AND hold_id_hex = $2 AND reason_hash_hex = $3
"""

RatingKind = Literal["auto", "buyer"]
# The `dispute_recorded_tx` of a dispute the ledger reported as already
# recorded (`Replay`) by an attempt whose hash this row never got.
DISPUTE_RECORDED_EARLIER = "replay"


@dataclass(frozen=True)
class HoldRating:
    """A hold's ratings on ReputationLedger v3, as `escrow_holds` mirrors them (S2-33)."""

    escrow: str
    hold_id_hex: str
    auto_rating: int | None = None
    auto_rating_tx: str | None = None
    buyer_rating: int | None = None
    buyer_rating_tx: str | None = None
    buyer_rated_at: float | None = None
    dispute_recorded_tx: str | None = None
    rating_error: str | None = None


_RATING_COLUMNS = (
    "escrow",
    "hold_id_hex",
    "auto_rating",
    "auto_rating_tx",
    "buyer_rating",
    "buyer_rating_tx",
    "buyer_rated_at",
    "dispute_recorded_tx",
    "rating_error",
)
_SELECT_HOLD_RATINGS_SQL = (
    "SELECT "
    + ", ".join(_RATING_COLUMNS)
    + " FROM escrow_holds WHERE (escrow, hold_id_hex) IN (SELECT * FROM unnest($1::text[], $2::text[]))"
)
# A landed automatic rating clears the failure an earlier attempt left.
_SET_AUTO_RATING_SQL = (
    "UPDATE escrow_holds SET auto_rating = $3, auto_rating_tx = $4, rating_error = NULL"
    " WHERE escrow = $1 AND hold_id_hex = $2"
)
_SET_BUYER_RATING_SQL = (
    "UPDATE escrow_holds SET buyer_rating = $3, buyer_rating_tx = $4, buyer_rated_at = $5"
    " WHERE escrow = $1 AND hold_id_hex = $2"
)
_SET_RATING_ERROR_SQL = (
    "UPDATE escrow_holds SET rating_error = $3, auto_rating_tx = COALESCE($4, auto_rating_tx)"
    " WHERE escrow = $1 AND hold_id_hex = $2 AND auto_rating IS NULL"
)
_SET_DISPUTE_RECORDED_SQL = "UPDATE escrow_holds SET dispute_recorded_tx = $3 WHERE escrow = $1 AND hold_id_hex = $2"


def _check_rating(rating: int) -> None:
    if isinstance(rating, bool) or not isinstance(rating, int) or not 0 <= rating <= 100:
        raise ValueError("a rating is a whole number from 0 to 100")


def new_dispute_id() -> str:
    """A dispute id: 128 random bits, so `GET /api/disputes/{id}` needs no account.

    The id is a BEARER CAPABILITY and the only thing between a stranger and a
    buyer's dispute — their verbatim reason, what they were charged, and the
    adjudicator's answer to them — so it is sized like one rather than like an
    identifier. 16 bytes from `secrets`, written as 32 hex characters.

    Eight bytes was the first version and is a different kind of secret: 64
    bits is small enough that guessing is a budget question rather than an
    impossibility, and this route answers unauthenticated. Widening costs
    nothing anywhere — both columns are TEXT, every route bounds the path at 64
    characters and `dsp_` + 32 leaves 28 spare — and ids already issued keep
    working, because the value is stored and never derived from its length.
    """
    return f"dsp_{secrets.token_hex(16)}"


class DuplicateDisputeError(Exception):
    """This step already has a dispute. Carries it, so the caller can return it.

    One dispute per `(job_id, step)` is a product rule, not a database detail:
    the second attempt is answered with the first dispute unchanged rather than
    an error the buyer cannot act on.
    """

    def __init__(self, existing: DisputeRecord) -> None:
        super().__init__(f"step {existing.step_index} of job {existing.job_id_hex} is already disputed")
        self.existing = existing


class DisputeStore(Protocol):
    """The seam between the dispute rules and wherever the records actually live.

    Every method is awaitable even in the in-memory implementation that needs
    none of it, so moving to Postgres is a configuration change rather than a
    rewrite of every call site.
    """

    async def record_settlement(self, record: SettlementRecord) -> None: ...

    async def get_settlement(self, job_id_hex: str) -> SettlementRecord | None: ...

    async def get_settlement_by_task(self, task_id: str) -> SettlementRecord | None: ...

    async def count_settled_by_day(self) -> dict[int, int]:
        """Settled workflows (distinct jobs) per UTC day, keyed by epoch day
        (`settled_at // SECONDS_PER_DAY`). Days with none are absent."""
        ...

    async def open_dispute(self, record: DisputeRecord) -> DisputeRecord: ...

    async def get_dispute(self, dispute_id: str) -> DisputeRecord | None: ...

    async def find_dispute(self, job_id_hex: str, step_index: int) -> DisputeRecord | None: ...

    async def list_disputes_for_task(self, task_id: str) -> tuple[DisputeRecord, ...]: ...

    async def append_status(
        self,
        dispute_id: str,
        status: DisputeStatus,
        *,
        refund_tx: str | None = None,
        rating_tx: str | None = None,
        note: str | None = None,
        resolved_at: float | None = None,
        credited_usdc: float | None = None,
        rating_confirmed: bool | None = None,
        inflight_usdc: float | None = None,
        expected_status: DisputeStatus | None = None,
        expected_refund_tx: str | None = None,
    ) -> DisputeRecord | None: ...

    async def claim_refund(self, dispute_id: str) -> DisputeRecord | None: ...

    async def release_refund_claim(
        self, dispute_id: str, *, expected_refund_tx: str | None = None
    ) -> DisputeRecord | None: ...

    async def list_refund_claims(self) -> tuple[RefundClaim, ...]: ...

    async def record_holds(self, rows: Sequence[HoldRow]) -> None:
        """Mirror the holds one v3 settle wrote. A hold already recorded is kept as it is."""
        ...

    async def get_hold(self, escrow: str, hold_id_hex: str) -> HoldRow | None: ...

    async def hold_for_step(self, job_id_hex: str, step_index: int) -> HoldRow | None: ...

    async def holds_for_task(self, task_id: str) -> tuple[HoldRow, ...]: ...

    async def open_holds(self) -> tuple[HoldRow, ...]:
        """Every hold still `held` or `disputed`, soonest due first: the sweeper's boot read."""
        ...

    async def cas_hold_state(
        self,
        escrow: str,
        hold_id_hex: str,
        *,
        expected: tuple[HoldState, ...],
        new: HoldState,
        updated_at: float | None = None,
        **fields: Any,
    ) -> HoldRow | None:
        """Move a hold from one of `expected` to `new`, setting the named `_HOLD_MUTABLE` fields.

        None when the hold is unknown or no longer in an expected state. A
        field named None keeps its value.
        """
        ...

    async def stash_reason(
        self, escrow: str, hold_id_hex: str, reason_hash_hex: str, payer: str, reason: str, *, created_at: float
    ) -> None: ...

    async def reason_for(self, escrow: str, hold_id_hex: str, reason_hash_hex: str) -> str | None: ...

    async def hold_ratings(self, holds: Sequence[tuple[str, str]]) -> dict[tuple[str, str], HoldRating]:
        """The ledger v3 ratings of each known (escrow, hold_id_hex); an unknown hold is absent (S2-33)."""
        ...

    async def set_hold_rating(
        self, escrow: str, hold_id_hex: str, *, kind: RatingKind, rating: int, tx: str, at: float | None = None
    ) -> None:
        """Record a landed rating of `kind` on a known hold; an unknown hold is a no-op."""
        ...

    async def set_rating_error(self, escrow: str, hold_id_hex: str, error: str, *, tx: str | None = None) -> None:
        """Record why a hold's automatic rating did not land, unless one already has."""
        ...

    async def set_dispute_recorded(self, escrow: str, hold_id_hex: str, tx: str) -> None:
        """Record that the hold's refunded dispute is on ledger v3."""
        ...

    async def close(self) -> None: ...


_T = TypeVar("_T")


def _named_or_kept(named: _T | None, kept: _T) -> _T:
    """What a transition names, or what the dispute already held when it names None.

    `is not None`, never truthiness: False and 0.0 are answers to record.
    """
    return named if named is not None else kept


def _hold_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """The `_HOLD_MUTABLE` values a hold move names, all of them, None for the unnamed.

    A name outside the list is a programming error and raises, rather than
    being dropped by one store and written by the other.
    """
    unknown = set(fields) - set(_HOLD_MUTABLE)
    if unknown:
        raise TypeError(f"not a mutable hold field: {sorted(unknown)}")
    return {column: fields.get(column) for column in _HOLD_MUTABLE}


class InMemoryDisputeStore:
    """The fallback when DATABASE_URL is unset: local dev and the test suite.

    Bounded and insertion-ordered. It is NOT durable, and says so at the one
    moment that matters — when a record it was given is dropped — because a
    dispute that silently evaporates is worse than a feature that was never
    offered.

    What it drops is a whole job: a settlement and every dispute filed under
    it, in one operation. A dispute is never dropped on its own while its
    settlement is kept, so a step that was disputed stays disputed for as long
    as it can be disputed at all. And a job is never dropped while one of its
    disputes is unfinished (`_is_pinned`).
    """

    def __init__(self) -> None:
        self._settlements: OrderedDict[str, SettlementRecord] = OrderedDict()
        self._disputes: dict[str, DisputeRecord] = {}
        # Every dispute id, filed by job and then by step: the index the
        # duplicate rule is read from, and the unit a job is dropped as. In the
        # order each job was first disputed.
        self._disputes_by_job: OrderedDict[str, dict[int, str]] = OrderedDict()
        # `refund_claims`, modelled rather than inferred from the status. The
        # status alone would be enough to make this store behave correctly, and
        # that is the trap: the two implementations would then differ in what
        # they HOLD, and a case that only one of them gets right is a case the
        # hermetic suite cannot find. Insertion order is claim order, which is
        # the order a reconciliation queue is read in.
        self._refund_claims: dict[str, float] = {}
        # Escrow v3's hold mirror and reason stash (S2-30), keyed as their
        # tables are. A job's finished holds leave with the job (`_drop_job`);
        # an open one is chain money still moving and is kept.
        self._holds: dict[tuple[str, str], HoldRow] = {}
        self._reasons: dict[tuple[str, str, str], str] = {}
        # Their ledger v3 ratings (S2-33): only ever for a hold still mirrored,
        # and pruned with it, so the map is bounded by `_holds`.
        self._hold_ratings: dict[tuple[str, str], HoldRating] = {}

    def _drop_job(self, job_id_hex: str, what: str) -> None:
        """Forget a job's disputes — and the refund claims over them — at once.

        The one place a dispute is ever removed. A claim goes with its dispute:
        a claim over a dispute that no longer exists would sit in the queue as
        a payout nobody can look up.
        """
        dropped = sorted(self._disputes_by_job.pop(job_id_hex, {}).values())
        for dispute_id in dropped:
            self._disputes.pop(dispute_id, None)
            self._refund_claims.pop(dispute_id, None)
        for key, hold in list(self._holds.items()):
            if hold.job_id_hex == job_id_hex and hold.state not in ("held", "disputed"):
                del self._holds[key]
        logger.warning(
            "in-memory dispute store full (%d): dropped %s %s with its disputes %s —"
            " its window can no longer be honoured; set DATABASE_URL to persist settlements and disputes",
            _MAX_IN_MEMORY,
            what,
            job_id_hex,
            dropped,
        )

    def _is_pinned(self, job_id_hex: str) -> bool:
        """Whether this job still carries something the platform owes.

        An `open` dispute is owed an adjudication, an `upheld` one a payment,
        and a `crediting` one a reconciliation — a transfer whose outcome may
        not be known yet. Dropping any of them would lose an obligation, not
        just history, so a job holding one is never shed. `credited` and
        `rejected` are finished and pin nothing.
        """
        return any(
            (dispute := self._disputes.get(dispute_id)) is not None and dispute.status in _UNFINISHED
            for dispute_id in self._disputes_by_job.get(job_id_hex, {}).values()
        )

    def _shed_from(self, jobs: list[str], what: str, spare: str | None) -> int:
        """Drop the oldest unpinned of `jobs` until at most the cap remain.

        `spare` is the job whose insertion called this, and it is never the
        one dropped for it: a settlement recorded while everything older is
        pinned would otherwise be forgotten the moment it arrived, and the
        store would claim to be within its cap by discarding a charge that
        just moved money. It can still be shed by a later insertion.

        Returns how far over the cap `jobs` still are: nonzero only when every
        job that could have gone is pinned, and the store grows rather than
        forget an obligation.
        """
        over = len(jobs) - _MAX_IN_MEMORY
        if over <= 0:
            return 0
        for job_id_hex in [job for job in jobs if job != spare and not self._is_pinned(job)][:over]:
            self._settlements.pop(job_id_hex, None)
            self._drop_job(job_id_hex, what)
            over -= 1
        return over

    def _shed(self, spare: str) -> None:
        """Bring the store back within its cap, oldest unpinned job first."""
        still_over = self._shed_from(list(self._settlements), "settlement", spare)
        still_over += self._shed_from(
            [job for job in self._disputes_by_job if job not in self._settlements], "unsettled job", spare
        )
        if still_over:
            logger.error(
                "in-memory dispute store is %d over its cap of %d: every job it could drop has an unfinished"
                " dispute (open, upheld or crediting) — an adjudication, payment or reconciliation still owed —"
                " so it is growing rather than forget one; resolve them, and set DATABASE_URL to persist disputes",
                still_over,
                _MAX_IN_MEMORY,
            )

    async def record_settlement(self, record: SettlementRecord) -> None:
        self._settlements[record.job_id_hex] = record
        self._settlements.move_to_end(record.job_id_hex)
        self._shed(spare=record.job_id_hex)

    async def get_settlement(self, job_id_hex: str) -> SettlementRecord | None:
        return self._settlements.get(job_id_hex)

    async def get_settlement_by_task(self, task_id: str) -> SettlementRecord | None:
        return next(
            (r for r in reversed(self._settlements.values()) if r.task_id == task_id),
            None,
        )

    async def count_settled_by_day(self) -> dict[int, int]:
        """What this store still holds — a floor once the cap has shed a job.

        Keyed by job already, so a job that recorded its seal in a second write
        is counted once, as Postgres counts it.
        """
        days: dict[int, int] = {}
        for record in self._settlements.values():
            day = int(record.settled_at // SECONDS_PER_DAY)
            days[day] = days.get(day, 0) + 1
        return days

    async def open_dispute(self, record: DisputeRecord) -> DisputeRecord:
        existing = await self.find_dispute(record.job_id_hex, record.step_index)
        if existing is not None:
            raise DuplicateDisputeError(existing)
        # Opening is the dispute's first change of state, so it is stamped with
        # the moment it was opened — the rule _INSERT_DISPUTE_SQL writes.
        record = replace(record, updated_at=record.opened_at)
        self._disputes_by_job.setdefault(record.job_id_hex, {})[record.step_index] = record.id
        self._disputes[record.id] = record
        self._shed(spare=record.job_id_hex)
        return record

    async def get_dispute(self, dispute_id: str) -> DisputeRecord | None:
        return self._disputes.get(dispute_id)

    async def find_dispute(self, job_id_hex: str, step_index: int) -> DisputeRecord | None:
        dispute_id = self._disputes_by_job.get(job_id_hex, {}).get(step_index)
        return self._disputes.get(dispute_id) if dispute_id is not None else None

    async def list_disputes_for_task(self, task_id: str) -> tuple[DisputeRecord, ...]:
        # Ordered the way _SELECT_DISPUTES_FOR_TASK_SQL orders: oldest dispute
        # first, tiebroken by step so two opened in the same clock tick still
        # have a defined order.
        #
        # Insertion order is not that. It is the order THIS PROCESS happened to
        # see them, which a restart, an eviction or a dispute opened against an
        # older settlement all change — and it is the order every test in this
        # suite sees, because they all run against this store. A receipt that
        # listed a task's disputes one way here and another way in production
        # would have nothing in the hermetic suite to catch it.
        return tuple(
            sorted(
                (d for d in self._disputes.values() if d.task_id == task_id),
                key=lambda d: (d.opened_at, d.step_index),
            )
        )

    async def append_status(
        self,
        dispute_id: str,
        status: DisputeStatus,
        *,
        refund_tx: str | None = None,
        rating_tx: str | None = None,
        note: str | None = None,
        resolved_at: float | None = None,
        credited_usdc: float | None = None,
        rating_confirmed: bool | None = None,
        inflight_usdc: float | None = None,
        expected_status: DisputeStatus | None = None,
        expected_refund_tx: str | None = None,
    ) -> DisputeRecord | None:
        """Append the transition and return the dispute, or None if refused.

        `expected_status` is the precondition _APPEND_STATUS_SQL states as a
        WHERE clause, and it means the same here: name the status the decision
        was computed from and a dispute that has moved since refuses the write
        rather than taking it. None at both ends — no precondition asked for,
        and no transition written — never overlap, because an unconditional
        append over a dispute that exists always lands.

        KeyError stays what it always was: an id this store has never held is a
        bug in the caller, not a dispute that moved underneath one.
        """
        current = self._disputes.get(dispute_id)
        if current is None:
            raise KeyError(dispute_id)
        if expected_status is not None and current.status != expected_status:
            # The decision was made against a dispute that no longer reads that
            # way. Refusing is the whole point: what the caller was about to
            # record is a verdict on a state somebody else has already left.
            return None
        if expected_refund_tx is not None and current.refund_tx != expected_refund_tx:
            # The same refusal narrowed to one transfer: the dispute has moved
            # on to another (or to none), and a verdict about this one is not
            # a verdict about that.
            return None
        # One reading of the clock for both timestamps, as _APPEND_STATUS_SQL
        # reads $7 once: the transition that first resolves a dispute must
        # record the same moment as its resolution and as its last change.
        now = time.time()
        # `is not None` throughout, never truthiness, and it is the rule
        # rather than style in both directions. For rating_confirmed, False is
        # an answer to record and only None means "this transition does not
        # say". For resolved_at, 0.0 is a moment — COALESCE keeps it in
        # Postgres, and reading it as falsey here re-stamped it with today's
        # clock, so the two stores disagreed about when a dispute was resolved.
        updated = replace(
            current,
            status=status,
            refund_tx=_named_or_kept(refund_tx, current.refund_tx),
            rating_tx=_named_or_kept(rating_tx, current.rating_tx),
            note=_named_or_kept(note, current.note),
            # `_APPEND_STATUS_SQL`'s CASE: only a verdict stamps the time.
            resolved_at=_named_or_kept(
                resolved_at,
                current.resolved_at if status in _NOT_VERDICTS else _named_or_kept(current.resolved_at, now),
            ),
            credited_usdc=_named_or_kept(credited_usdc, current.credited_usdc),
            inflight_usdc=_named_or_kept(inflight_usdc, current.inflight_usdc),
            updated_at=now,
            # Monotonic, as the CASE in _APPEND_STATUS_SQL is: a rating the
            # ledger has vouched for cannot be taken back by a later attempt
            # that timed out. `is True` rather than truthiness, because NULL
            # and FALSE are different answers here and only one of them is a
            # confirmation.
            rating_confirmed=(
                True if current.rating_confirmed is True else _named_or_kept(rating_confirmed, current.rating_confirmed)
            ),
        )
        self._disputes[dispute_id] = updated
        if status in ("credited", "rejected"):
            # A dispute that has finished is not mid-payout. Postgres drops the
            # mutex inside the statement that writes this row; here there is no
            # statement to be inside, but the rule is the same one — including
            # that a REFUSED transition must not touch the mutex, which this
            # side gets from the early return above rather than from a repeated
            # condition, where the SQL has to spell it out because its DELETE
            # is a CTE that runs whatever the INSERT beside it does.
            self._refund_claims.pop(dispute_id, None)
        return updated

    async def claim_refund(self, dispute_id: str) -> DisputeRecord | None:
        """Take the exclusive right to pay this dispute, or return None.

        The claim is the whole of story 4.03's idempotency, so it is a
        CONDITIONAL transition and never a read followed by a write: only a
        dispute sitting in `upheld` and held by nobody can be claimed, and
        claiming moves it to `crediting` in the same step. A second caller — a
        retry, a double click, a duplicate webhook — gets None, which is the
        signal to return the existing record rather than pay again.

        Atomic for free, where Postgres buys the same guarantee with a PRIMARY
        KEY: there is no await between reading the status and writing it, so
        no second caller can be running in between.

        None is deliberately not an error and does not say why: already
        claimed, already credited, still open and never adjudicated, or
        rejected all mean the same thing to a payer, which is *do not sign
        anything*. The caller reads the record back if it needs to explain.
        """
        current = self._disputes.get(dispute_id)
        if current is None or current.status != "upheld" or dispute_id in self._refund_claims:
            return None
        # One reading of the clock dates both the claim and the transition, as
        # _CLAIM_REFUND_SQL's $2 does.
        now = time.time()
        self._refund_claims[dispute_id] = now
        # No refund hash on a claim: this payout has no transaction yet, and the
        # Postgres statement clears it the same way (see _APPEND_UNRESOLVED_ROW).
        claimed = replace(current, status="crediting", updated_at=now, refund_tx=None, inflight_usdc=None)
        self._disputes[dispute_id] = claimed
        return claimed

    async def release_refund_claim(
        self, dispute_id: str, *, expected_refund_tx: str | None = None
    ) -> DisputeRecord | None:
        """Hand the claim back, so an unpaid dispute can be paid later.

        Released ONLY when the caller knows with certainty that nothing was
        signed, or that what was signed definitively failed on-chain — a cap
        refusal, a rejected submission, a transfer that came back FAILED. In
        those cases the buyer is still owed, and leaving the dispute stuck in
        `crediting` would make a retry impossible.

        A submission that TIMED OUT is the case this must not be used for: the
        transaction may still settle, so the claim stays held and the dispute
        stays in `crediting` until a human reconciles it. Paying that buyer
        twice is a worse failure than paying them late.

        `expected_refund_tx` is for the reconcile sweep, which releases only
        what the chain has shown moved nothing: named, the release lands only
        while the dispute still waits on that very transfer, and None comes
        back when it has since been claimed again over another.
        """
        current = self._disputes.get(dispute_id)
        if current is None or current.status != "crediting":
            return None
        if expected_refund_tx is not None and current.refund_tx != expected_refund_tx:
            # The claim is over another transfer now — see
            # _RELEASE_REFUND_CLAIM_SQL's $3.
            return None
        # Gated on the STATUS and never on the claim, so a dispute somehow left
        # in `crediting` without one is repaired rather than stranded — the
        # rule _RELEASE_REFUND_CLAIM_SQL follows, and for the same reason.
        self._refund_claims.pop(dispute_id, None)
        # Released only when nothing landed, so the hash of the attempt that
        # failed must not follow the dispute into its next one.
        released = replace(current, status="upheld", updated_at=time.time(), refund_tx=None, inflight_usdc=None)
        self._disputes[dispute_id] = released
        return released

    async def list_refund_claims(self) -> tuple[RefundClaim, ...]:
        """Every payout still in flight, oldest first.

        Insertion order is claim order, so the dict needs no sorting to read
        the way the Postgres queue does.
        """
        return tuple(
            RefundClaim(dispute_id=dispute_id, claimed_at=at) for dispute_id, at in self._refund_claims.items()
        )

    async def record_holds(self, rows: Sequence[HoldRow]) -> None:
        for row in rows:
            self._holds.setdefault((row.escrow, row.hold_id_hex), row)

    async def get_hold(self, escrow: str, hold_id_hex: str) -> HoldRow | None:
        return self._holds.get((escrow, hold_id_hex))

    async def hold_for_step(self, job_id_hex: str, step_index: int) -> HoldRow | None:
        found = [h for h in self._holds.values() if h.job_id_hex == job_id_hex and h.step_index == step_index]
        return max(found, key=lambda h: h.updated_at) if found else None

    async def holds_for_task(self, task_id: str) -> tuple[HoldRow, ...]:
        return tuple(
            sorted((h for h in self._holds.values() if h.task_id == task_id), key=lambda h: (h.step_index, h.escrow))
        )

    async def open_holds(self) -> tuple[HoldRow, ...]:
        return tuple(
            sorted(
                (h for h in self._holds.values() if h.state in ("held", "disputed")),
                key=lambda h: (h.release_after, h.hold_id_hex),
            )
        )

    async def cas_hold_state(
        self,
        escrow: str,
        hold_id_hex: str,
        *,
        expected: tuple[HoldState, ...],
        new: HoldState,
        updated_at: float | None = None,
        **fields: Any,
    ) -> HoldRow | None:
        named = _hold_fields(fields)
        current = self._holds.get((escrow, hold_id_hex))
        if current is None or current.state not in expected:
            return None
        moved = replace(
            current,
            state=new,
            updated_at=time.time() if updated_at is None else updated_at,
            **{k: v for k, v in named.items() if v is not None},
        )
        self._holds[(escrow, hold_id_hex)] = moved
        return moved

    async def stash_reason(
        self, escrow: str, hold_id_hex: str, reason_hash_hex: str, payer: str, reason: str, *, created_at: float
    ) -> None:
        self._reasons.setdefault((escrow, hold_id_hex, reason_hash_hex), reason)

    async def reason_for(self, escrow: str, hold_id_hex: str, reason_hash_hex: str) -> str | None:
        return self._reasons.get((escrow, hold_id_hex, reason_hash_hex))

    async def hold_ratings(self, holds: Sequence[tuple[str, str]]) -> dict[tuple[str, str], HoldRating]:
        return {key: self._hold_ratings.get(key, HoldRating(*key)) for key in holds if key in self._holds}

    def _rate(self, escrow: str, hold_id_hex: str, **fields: Any) -> None:
        key = (escrow, hold_id_hex)
        for gone in [k for k in self._hold_ratings if k not in self._holds]:
            del self._hold_ratings[gone]
        if key in self._holds:
            self._hold_ratings[key] = replace(self._hold_ratings.get(key, HoldRating(*key)), **fields)

    async def set_hold_rating(
        self, escrow: str, hold_id_hex: str, *, kind: RatingKind, rating: int, tx: str, at: float | None = None
    ) -> None:
        _check_rating(rating)
        if kind == "auto":
            self._rate(escrow, hold_id_hex, auto_rating=rating, auto_rating_tx=tx, rating_error=None)
        else:
            self._rate(escrow, hold_id_hex, buyer_rating=rating, buyer_rating_tx=tx, buyer_rated_at=at or time.time())

    async def set_rating_error(self, escrow: str, hold_id_hex: str, error: str, *, tx: str | None = None) -> None:
        current = self._hold_ratings.get((escrow, hold_id_hex), HoldRating(escrow, hold_id_hex))
        if current.auto_rating is None:
            self._rate(escrow, hold_id_hex, rating_error=error, auto_rating_tx=tx or current.auto_rating_tx)

    async def set_dispute_recorded(self, escrow: str, hold_id_hex: str, tx: str) -> None:
        self._rate(escrow, hold_id_hex, dispute_recorded_tx=tx)

    async def close(self) -> None:
        """Nothing to release — kept so the seam is one shape, not two."""
        return None


# The characters `jsonb` refuses however well-formed the JSON around them is.
# Postgres cannot convert a NUL to text at all, and a lone surrogate is not a
# character — it is half of one. `json.dumps` emits both quite happily, as
# `\u0000` and `\ud800`, and Python's own json parser reads them back, so a
# round trip in the test suite proves nothing about what the database will take.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")


def _storable(text: str | None) -> str | None:
    """`text` with the characters `jsonb` will not store removed.

    None stays None — an agent with no display name is not an agent with an
    empty one, and the same holds for a step that produced no summary.
    """
    return None if text is None else _UNSTORABLE_TEXT.sub("", text)


def steps_to_json(steps: tuple[SettlementStep, ...]) -> str:
    """The step breakdown as the one JSON column Postgres stores it in.

    A child table would need a join and a transaction for a value that is only
    ever read whole, with the settlement it belongs to.

    It is also the last place a settlement can be stopped from being LOST, and
    that is why it does more than call `json.dumps`. Anything `jsonb` refuses
    makes the INSERT raise inside `_record_settlement`'s best-effort `try`,
    where it is logged at ERROR and swallowed — and by then the buyer has paid.
    A settlement with no row is a buyer with no dispute window at all: nothing
    downstream can find what they were charged, or until when they could
    contest it. The window is the promise this module exists to keep, so a
    breakdown that cannot be stored must not be allowed to cost it.

    The two kinds of trouble are answered differently, on purpose.

    TEXT is cleaned. `agent_id` and `agent_name` arrive from a plan and are
    sanitised nowhere on the way here; `output_summary` has been through
    `sanitize_untrusted`, which strips control characters — including the NUL —
    but not lone surrogates, so it is cleaned too rather than trusted on a
    technicality. Dropping those characters costs the record nothing anybody
    chose and keeps the window open.

    A non-finite PRICE is refused. `PlanStep.est_price_usdc` is validated `ge=0`
    and `float("inf") >= 0` is True, so an infinite price reaches here from an
    ordinary plan — and it is the number a credit for the step is computed
    from. There is no honest value to substitute, so this raises with the step
    named rather than storing a settlement that promises a refund of infinity.
    """
    for step in steps:
        if not math.isfinite(step.price_usdc):
            raise ValueError(
                f"settlement step {step.step_index} ({step.agent_id}) has a non-finite price "
                f"({step.price_usdc!r}), which cannot be stored or credited"
            )
    return json.dumps(
        [
            {
                "step_index": s.step_index,
                "agent_id": _storable(s.agent_id),
                "agent_name": _storable(s.agent_name),
                "price_usdc": s.price_usdc,
                "delivered": s.delivered,
                "output_summary": _storable(s.output_summary),
                "paid_usdc": s.paid_usdc,
                "receipt_id_hex": s.receipt_id_hex,
                "unpaid_reason": s.unpaid_reason,
                "planned_stroops": s.planned_stroops,
                "payee": s.payee,
            }
            for s in steps
        ],
        separators=(",", ":"),
        # The backstop for a number the loop above cannot see — a future field,
        # or one reached through a subclass. NaN and Infinity are not JSON, and
        # a jsonb column is the wrong place to find that out.
        allow_nan=False,
    )


def steps_from_json(raw: str) -> tuple[SettlementStep, ...]:
    """Inverse of `steps_to_json`, tolerant of a row written by an older build."""
    return tuple(
        SettlementStep(
            step_index=int(s["step_index"]),
            agent_id=str(s["agent_id"]),
            agent_name=s.get("agent_name"),
            price_usdc=float(s["price_usdc"]),
            delivered=bool(s["delivered"]),
            # `.get`, not `[...]`: every row written before story 4.05 lacks the
            # key, and those settlements are still inside their windows.
            output_summary=s.get("output_summary"),
            # `.get` for the same reason: every row written before ADR 0010,
            # and every v1 row after it, has no per-step payment.
            paid_usdc=None if s.get("paid_usdc") is None else float(s["paid_usdc"]),
            receipt_id_hex=s.get("receipt_id_hex"),
            unpaid_reason=s.get("unpaid_reason"),
            # `.get` again: absent on every row written before ADR 0015.
            planned_stroops=None if s.get("planned_stroops") is None else int(s["planned_stroops"]),
            # `.get` again: absent on every row written before ADR 0016.
            payee=s.get("payee"),
        )
        for s in json.loads(raw)
    )


class PostgresDisputeStore:
    """The durable half of story 4.02: a dispute window that outlives the process.

    Deliberately thin — asyncpg, a handful of SQL constants, no ORM and no
    migration framework — because there are two tables, and a dependency that
    has to be understood before a deploy can be debugged is worse than the SQL
    it replaces.

    The pool and the schema are both created LAZILY, on the first call that
    needs them, so constructing the store never does I/O: importing this module,
    resolving the singleton and booting the app all stay offline, and a database
    that is briefly unreachable at boot costs a failed request rather than a
    failed deploy.

    `pool` is injectable for exactly one reason, stated rather than disguised:
    the test suite is hermetic and has no database, so it passes a fake pool and
    asserts the SQL this class actually sends.
    """

    def __init__(self, dsn: str, *, pool: Any | None = None) -> None:
        self._dsn = dsn
        self._pool: Any | None = pool
        # Whether the DDL has been run against THIS pool. Separate from the pool
        # itself so close() can reset both and a later call rebuilds them.
        self._ready = False
        # Serializes first use: a burst of concurrent settlements on a cold
        # process must create one pool and run the DDL once, not one per call.
        self._lock = asyncio.Lock()

    async def _ready_pool(self) -> Any:
        """The pool, dialled and with the DDL run, as a LOCAL.

        Every read of `self._pool` after the first is a chance for a concurrent
        `close()` to have cleared it, and the DDL below spans three awaits: a
        shutdown landing between two of them used to turn the next line into
        `None.execute(...)`, which reaches the caller as a 500 on a request
        that had a database. Holding the pool in a local means this call works
        with the pool it actually dialled, whatever happens to the attribute —
        at worst against a pool that is closing, which raises something that
        names the problem.
        """
        pool = self._pool
        if self._ready and pool is not None:
            return pool
        async with self._lock:
            pool = self._pool
            if pool is None:
                pool = await self._create_pool()
                self._pool = pool
            if not self._ready:
                # Two statements rather than one string, so each table keeps its
                # own rationale above it. asyncpg runs argument-less queries
                # through the simple protocol, which is what lets one execute()
                # carry a table and its indexes together.
                # All of them in one transaction under the DDL lock, so a deploy's
                # old and new process cannot race each other's CREATEs.
                await create_schema(
                    pool,
                    "dispute_store",
                    _CREATE_SETTLEMENTS_SQL,
                    _CREATE_DISPUTES_SQL,
                    _CREATE_REFUND_CLAIMS_SQL,
                    _CREATE_ESCROW_HOLDS_SQL,
                    _CREATE_DISPUTE_REASONS_SQL,
                    _ALTER_ESCROW_HOLDS_RATINGS_SQL,
                    timeout=_POOL_COMMAND_TIMEOUT,
                    acquire_timeout=_POOL_ACQUIRE_TIMEOUT,
                )
                self._ready = True
            return pool

    async def _create_pool(self) -> Any:
        asyncpg = _import_asyncpg()
        return await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=_POOL_MIN_SIZE,
            max_size=_POOL_MAX_SIZE,
            timeout=_POOL_CONNECT_TIMEOUT,
            command_timeout=_POOL_COMMAND_TIMEOUT,
        )

    @outage_boundary(STORE_NAME)
    async def record_settlement(self, record: SettlementRecord) -> None:
        pool = await self._ready_pool()
        # Every value written is the record's own. In particular `settled_at`
        # and `window_closes_at` are NOT re-derived here: the window closes when
        # the buyer was told it closes, which is a fact about the moment the
        # workflow settled, not about the moment this row reached the database.
        await pool.execute(
            _INSERT_SETTLEMENT_SQL,
            record.task_id,
            record.payer,
            record.auth_id_hex,
            record.job_id_hex,
            record.charge_tx,
            record.proof_tx,
            record.settled_usdc,
            steps_to_json(record.steps),
            record.settled_at,
            record.window_closes_at,
            record.authorized_stroops,
            timeout=_POOL_COMMAND_TIMEOUT,
        )

    @outage_boundary(STORE_NAME)
    async def get_settlement(self, job_id_hex: str) -> SettlementRecord | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_SETTLEMENT_BY_JOB_SQL, job_id_hex, timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else self._to_settlement(row)

    @outage_boundary(STORE_NAME)
    async def get_settlement_by_task(self, task_id: str) -> SettlementRecord | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_SETTLEMENT_BY_TASK_SQL, task_id, timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else self._to_settlement(row)

    @outage_boundary(STORE_NAME)
    async def count_settled_by_day(self) -> dict[int, int]:
        pool = await self._ready_pool()
        rows = await pool.fetch(_COUNT_SETTLED_BY_DAY_SQL, timeout=_POOL_COMMAND_TIMEOUT)
        return {int(row["day"]): int(row["settled"]) for row in rows}

    @staticmethod
    def _to_settlement(row: Any) -> SettlementRecord:
        """Map one asyncpg Record back to the record that was stored.

        The floats are coerced explicitly because a DOUBLE PRECISION column can
        come back as a Decimal through a proxy or a rewritten query, and money
        that is sometimes a float and sometimes a Decimal is a subtraction that
        raises in the middle of a refund.
        """
        return SettlementRecord(
            task_id=row["task_id"],
            payer=row["payer"],
            auth_id_hex=row["auth_id_hex"],
            job_id_hex=row["job_id_hex"],
            charge_tx=row["charge_tx"],
            proof_tx=row["proof_tx"],
            settled_usdc=float(row["settled_usdc"]),
            steps=steps_from_json(row["steps"]),
            settled_at=float(row["settled_at"]),
            window_closes_at=float(row["window_closes_at"]),
            # NUMERIC comes back as a Decimal: whole stroops, made an int.
            authorized_stroops=None if row["authorized_stroops"] is None else int(row["authorized_stroops"]),
        )

    @outage_boundary(STORE_NAME)
    async def get_dispute(self, dispute_id: str) -> DisputeRecord | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_DISPUTE_SQL, dispute_id, timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else self._to_dispute(row)

    @outage_boundary(STORE_NAME)
    async def find_dispute(self, job_id_hex: str, step_index: int) -> DisputeRecord | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_DISPUTE_BY_STEP_SQL, job_id_hex, step_index, timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else self._to_dispute(row)

    @outage_boundary(STORE_NAME)
    async def list_disputes_for_task(self, task_id: str) -> tuple[DisputeRecord, ...]:
        pool = await self._ready_pool()
        rows = await pool.fetch(_SELECT_DISPUTES_FOR_TASK_SQL, task_id, timeout=_POOL_COMMAND_TIMEOUT)
        return tuple(self._to_dispute(row) for row in rows)

    @staticmethod
    def _to_dispute(row: Any) -> DisputeRecord:
        """Map one event row back to the dispute it is the current state of.

        `resolved_at` stays None rather than becoming 0.0 when the column is
        NULL: an open dispute has not been resolved, and an epoch-zero timestamp
        would read as "resolved in 1970" to every caller that only checks
        whether the value is set. The receipt's three columns follow the same
        rule for the reason they are nullable at all — a row written before 4.06
        says "not known", and a receipt that turned that into a credit of 0.0 or
        an unconfirmed rating would state a fact nobody recorded.
        """
        return DisputeRecord(
            id=row["dispute_id"],
            job_id_hex=row["job_id_hex"],
            task_id=row["task_id"],
            step_index=int(row["step_index"]),
            agent_id=row["agent_id"],
            payer=row["payer"],
            reason=row["reason"],
            status=row["status"],
            charged_usdc=float(row["charged_usdc"]),
            creditable_usdc=float(row["creditable_usdc"]),
            opened_at=float(row["opened_at"]),
            resolved_at=None if row["resolved_at"] is None else float(row["resolved_at"]),
            refund_tx=row["refund_tx"],
            rating_tx=row["rating_tx"],
            note=row["note"],
            credited_usdc=None if row["credited_usdc"] is None else float(row["credited_usdc"]),
            updated_at=None if row["updated_at"] is None else float(row["updated_at"]),
            rating_confirmed=None if row["rating_confirmed"] is None else bool(row["rating_confirmed"]),
            inflight_usdc=None if row["inflight_usdc"] is None else float(row["inflight_usdc"]),
        )

    @outage_boundary(STORE_NAME)
    async def open_dispute(self, record: DisputeRecord) -> DisputeRecord:
        """Insert the dispute, or raise DuplicateDisputeError with the one that
        beat it to this step.

        The record is returned as written, which is the record given with
        `updated_at` stamped from its own `opened_at`: nothing about it is
        assigned by the database, so there is still no row to read back. The
        loser's branch costs one extra read and only ever runs on a genuine
        collision — a double click, a retried POST, two tabs — which is the
        moment worth spending a round trip on.
        """
        pool = await self._ready_pool()
        record = replace(record, updated_at=record.opened_at)
        won = await pool.fetchrow(
            _INSERT_DISPUTE_SQL,
            record.id,
            record.job_id_hex,
            record.task_id,
            record.step_index,
            record.agent_id,
            record.payer,
            record.reason,
            record.status,
            record.charged_usdc,
            record.creditable_usdc,
            record.opened_at,
            record.resolved_at,
            record.refund_tx,
            record.rating_tx,
            record.note,
            record.credited_usdc,
            record.updated_at,
            record.rating_confirmed,
            record.inflight_usdc,
            timeout=_POOL_COMMAND_TIMEOUT,
        )
        if won is not None:
            return record
        # The index refused the row, so this step already has a dispute. Read it
        # and hand it to the caller inside the error: the product rule is that
        # the second attempt is answered with the first dispute, not with a
        # failure the buyer cannot act on.
        existing = await self.find_dispute(record.job_id_hex, record.step_index)
        if existing is None:  # pragma: no cover — the conflicting row is committed by now
            raise RuntimeError(
                f"dispute insert for job {record.job_id_hex} step {record.step_index} conflicted "
                "with a row that cannot be read back"
            )
        raise DuplicateDisputeError(existing)

    @outage_boundary(STORE_NAME)
    async def append_status(
        self,
        dispute_id: str,
        status: DisputeStatus,
        *,
        refund_tx: str | None = None,
        rating_tx: str | None = None,
        note: str | None = None,
        resolved_at: float | None = None,
        credited_usdc: float | None = None,
        rating_confirmed: bool | None = None,
        inflight_usdc: float | None = None,
        expected_status: DisputeStatus | None = None,
        expected_refund_tx: str | None = None,
    ) -> DisputeRecord | None:
        """Append the transition and return the dispute as it now stands.

        Returning the updated record is what lets 4.03 and 4.04 credit or rate a
        dispute without reading it back, so the value they act on is the row
        that was written rather than a second read that a concurrent transition
        could have moved underneath them.

        Every keyword is "leave it as recorded" at None, and only at None: the
        receipt's `credited_usdc` and `rating_confirmed` are carried forward
        exactly as the hashes are, and a `rating_confirmed=False` is written as
        the answer it is. `updated_at` is not a keyword at all — every row this
        appends is stamped with the moment it was appended.

        `expected_status` is the precondition, checked inside the statement
        that writes: the transition lands only while the dispute still reads
        the status the decision was computed from, and None comes back when it
        does not. Callers that adjudicate pass the status they read; the
        reconciliation writes of docs/disputes.md pass nothing and land
        unconditionally, which is what they are for.

        Two statements on one connection, in one transaction, and that shape
        is the fix for a lost update rather than a flourish — see
        _LOCK_DISPUTE_SQL. The lock serializes every append for this dispute;
        the statement after it reads `latest` under a fresh snapshot, which at
        READ COMMITTED is the only way to see what the appender ahead just
        wrote. Nothing else in this store holds a connection across statements,
        because nothing else has two that have to agree.

        KeyError for an unknown id, matching InMemoryDisputeStore, and it is
        kept apart from the refusal on purpose: the lock statement is what
        answers it, so an empty RETURNING afterwards can only mean the
        precondition refused. A dispute id that does not exist is a bug in the
        caller; one that moved is the concurrency the precondition exists to
        answer, and a caller cannot handle them the same way.
        """
        pool = await self._ready_pool()
        async with pool.acquire(timeout=_POOL_ACQUIRE_TIMEOUT) as conn, conn.transaction():
            # Nothing may be read about this dispute until the appends ahead of
            # this one have finished, so the lock comes before the clock as
            # well as before the read.
            if await conn.fetchrow(_LOCK_DISPUTE_SQL, dispute_id, timeout=_POOL_COMMAND_TIMEOUT) is None:
                raise KeyError(dispute_id)
            # Our own clock, in epoch seconds, for the reason every other
            # timestamp here is: the record handed back must be the row that was
            # stored, not a value the database rendered in whatever timezone it
            # happens to run in. Read AFTER the lock, so a transition that
            # waited is dated when it was written rather than when it queued.
            # It is always the row's `updated_at`, and its `resolved_at` only
            # when neither the caller nor the record already has a resolution
            # time — see COALESCE in _APPEND_STATUS_SQL.
            now = time.time()
            # The statement also drops the refund mutex when `status` finishes
            # the dispute, so what remains in `refund_claims` is exactly the set
            # of payouts still in flight rather than a pile of spent locks.
            row = await conn.fetchrow(
                _APPEND_STATUS_SQL,
                dispute_id,
                status,
                refund_tx,
                rating_tx,
                note,
                resolved_at,
                now,
                credited_usdc,
                rating_confirmed,
                expected_status,
                inflight_usdc,
                expected_refund_tx,
                timeout=_POOL_COMMAND_TIMEOUT,
            )
        # Empty RETURNING with the dispute known to exist means one thing: the
        # precondition refused the write.
        return None if row is None else self._to_dispute(row)

    @outage_boundary(STORE_NAME)
    async def claim_refund(self, dispute_id: str) -> DisputeRecord | None:
        """Take the exclusive right to pay this dispute, or return None.

        One statement does all of it — win the mutex, check the dispute is
        still `upheld`, move it to `crediting` — so a process that dies
        mid-call leaves a dispute that is either fully claimed or untouched,
        never a claim row stranded over a dispute nobody can pay.

        None is deliberately not an error and does not say why: already
        claimed, already credited, still open and never adjudicated, or
        rejected all mean the same thing to a payer, which is *do not sign
        anything*. The caller reads the record back if it needs to explain.
        """
        pool = await self._ready_pool()
        row = await pool.fetchrow(_CLAIM_REFUND_SQL, dispute_id, time.time(), timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else self._to_dispute(row)

    @outage_boundary(STORE_NAME)
    async def release_refund_claim(
        self, dispute_id: str, *, expected_refund_tx: str | None = None
    ) -> DisputeRecord | None:
        """Put a still-unpaid dispute back where another attempt can find it.

        One statement drops the mutex and restores `upheld` together, so no
        ordering of the two can strand a dispute: there is no moment at which
        the claim is gone while the status still says a payout is in flight,
        and none at which the status is back while the claim still blocks it.

        Released ONLY when the caller knows with certainty that nothing was
        signed, or that what was signed definitively FAILED on-chain — a cap
        refusal, a rejected submission, a transfer that came back FAILED. In
        those cases the buyer is still owed, and leaving the dispute stuck in
        `crediting` would make a retry impossible.

        A submission that TIMED OUT is the case this must not be used for: the
        transaction may still settle, so the claim stays held and the dispute
        stays in `crediting` until a human reconciles it. Paying that buyer
        twice is a worse failure than paying them late.

        `expected_refund_tx` is for the reconcile sweep, which releases only
        what the chain has shown moved nothing: named, the release lands only
        while the dispute still waits on that very transfer, and None comes
        back when it has since been claimed again over another.
        """
        pool = await self._ready_pool()
        # Our own clock for the row's `updated_at`, never the database's.
        row = await pool.fetchrow(
            _RELEASE_REFUND_CLAIM_SQL, dispute_id, time.time(), expected_refund_tx, timeout=_POOL_COMMAND_TIMEOUT
        )
        return None if row is None else self._to_dispute(row)

    @outage_boundary(STORE_NAME)
    async def list_refund_claims(self) -> tuple[RefundClaim, ...]:
        """Every payout still in flight, oldest first.

        The mutex doubles as the reconciliation queue, and this is the read
        that makes that true rather than aspirational. D3 forbids retrying a
        timed-out transfer, so the ONLY way a buyer whose refund hung gets
        paid is a human finding them — and a lock nobody can list is a buyer
        nobody can find.
        """
        pool = await self._ready_pool()
        rows = await pool.fetch(_SELECT_REFUND_CLAIMS_SQL, timeout=_POOL_COMMAND_TIMEOUT)
        return tuple(RefundClaim(dispute_id=row["dispute_id"], claimed_at=float(row["claimed_at"])) for row in rows)

    @outage_boundary(STORE_NAME)
    async def record_holds(self, rows: Sequence[HoldRow]) -> None:
        if not rows:
            return
        pool = await self._ready_pool()
        await pool.executemany(_INSERT_HOLD_SQL, [row.values() for row in rows], timeout=_POOL_COMMAND_TIMEOUT)

    @outage_boundary(STORE_NAME)
    async def get_hold(self, escrow: str, hold_id_hex: str) -> HoldRow | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_HOLD_SQL, escrow, hold_id_hex, timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else _hold_from_row(row)

    @outage_boundary(STORE_NAME)
    async def hold_for_step(self, job_id_hex: str, step_index: int) -> HoldRow | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(_SELECT_HOLD_FOR_STEP_SQL, job_id_hex, step_index, timeout=_POOL_COMMAND_TIMEOUT)
        return None if row is None else _hold_from_row(row)

    @outage_boundary(STORE_NAME)
    async def holds_for_task(self, task_id: str) -> tuple[HoldRow, ...]:
        pool = await self._ready_pool()
        rows = await pool.fetch(_SELECT_HOLDS_FOR_TASK_SQL, task_id, timeout=_POOL_COMMAND_TIMEOUT)
        return tuple(_hold_from_row(row) for row in rows)

    @outage_boundary(STORE_NAME)
    async def open_holds(self) -> tuple[HoldRow, ...]:
        pool = await self._ready_pool()
        rows = await pool.fetch(_SELECT_OPEN_HOLDS_SQL, timeout=_POOL_COMMAND_TIMEOUT)
        return tuple(_hold_from_row(row) for row in rows)

    @outage_boundary(STORE_NAME)
    async def cas_hold_state(
        self,
        escrow: str,
        hold_id_hex: str,
        *,
        expected: tuple[HoldState, ...],
        new: HoldState,
        updated_at: float | None = None,
        **fields: Any,
    ) -> HoldRow | None:
        named = _hold_fields(fields)
        pool = await self._ready_pool()
        row = await pool.fetchrow(
            _CAS_HOLD_SQL,
            escrow,
            hold_id_hex,
            list(expected),
            new,
            time.time() if updated_at is None else updated_at,
            *named.values(),
            timeout=_POOL_COMMAND_TIMEOUT,
        )
        return None if row is None else _hold_from_row(row)

    @outage_boundary(STORE_NAME)
    async def stash_reason(
        self, escrow: str, hold_id_hex: str, reason_hash_hex: str, payer: str, reason: str, *, created_at: float
    ) -> None:
        pool = await self._ready_pool()
        await pool.execute(
            _INSERT_REASON_SQL,
            escrow,
            hold_id_hex,
            reason_hash_hex,
            payer,
            _storable(reason),
            created_at,
            timeout=_POOL_COMMAND_TIMEOUT,
        )

    @outage_boundary(STORE_NAME)
    async def reason_for(self, escrow: str, hold_id_hex: str, reason_hash_hex: str) -> str | None:
        pool = await self._ready_pool()
        row = await pool.fetchrow(
            _SELECT_REASON_SQL, escrow, hold_id_hex, reason_hash_hex, timeout=_POOL_COMMAND_TIMEOUT
        )
        return None if row is None else str(row["reason"])

    @outage_boundary(STORE_NAME)
    async def hold_ratings(self, holds: Sequence[tuple[str, str]]) -> dict[tuple[str, str], HoldRating]:
        if not holds:
            return {}
        pool = await self._ready_pool()
        rows = await pool.fetch(
            _SELECT_HOLD_RATINGS_SQL,
            [escrow for escrow, _ in holds],
            [hold for _, hold in holds],
            timeout=_POOL_COMMAND_TIMEOUT,
        )
        return {(row["escrow"], row["hold_id_hex"]): HoldRating(**{c: row[c] for c in _RATING_COLUMNS}) for row in rows}

    @outage_boundary(STORE_NAME)
    async def set_hold_rating(
        self, escrow: str, hold_id_hex: str, *, kind: RatingKind, rating: int, tx: str, at: float | None = None
    ) -> None:
        _check_rating(rating)
        pool = await self._ready_pool()
        if kind == "auto":
            await pool.execute(_SET_AUTO_RATING_SQL, escrow, hold_id_hex, rating, tx, timeout=_POOL_COMMAND_TIMEOUT)
        else:
            await pool.execute(
                _SET_BUYER_RATING_SQL,
                escrow,
                hold_id_hex,
                rating,
                tx,
                at or time.time(),
                timeout=_POOL_COMMAND_TIMEOUT,
            )

    @outage_boundary(STORE_NAME)
    async def set_rating_error(self, escrow: str, hold_id_hex: str, error: str, *, tx: str | None = None) -> None:
        pool = await self._ready_pool()
        await pool.execute(_SET_RATING_ERROR_SQL, escrow, hold_id_hex, error, tx, timeout=_POOL_COMMAND_TIMEOUT)

    @outage_boundary(STORE_NAME)
    async def set_dispute_recorded(self, escrow: str, hold_id_hex: str, tx: str) -> None:
        pool = await self._ready_pool()
        await pool.execute(_SET_DISPUTE_RECORDED_SQL, escrow, hold_id_hex, tx, timeout=_POOL_COMMAND_TIMEOUT)

    async def close(self) -> None:
        # Under the SAME lock that creates the pool, because the two race. A
        # shutdown landing while the first request is still dialling used to
        # find `self._pool` empty, close nothing, and leave that dial to assign
        # a live pool afterwards — five sockets held open by a store nobody
        # will call again. Waiting for the dial means the pool that was made is
        # the pool that is closed.
        async with self._lock:
            # Cleared before the await so a close racing a request cannot hand
            # out the pool that is being torn down, and so a second close is a
            # no-op.
            pool, self._pool = self._pool, None
            self._ready = False
            if pool is not None:
                await pool.close()


_store: DisputeStore | None = None


def get_dispute_store() -> DisputeStore:
    """The process's dispute store, built on first use from `database_url`.

    Resolved lazily — at the first call, not at import — so what is read is the
    configuration the process is actually running with, and picking Postgres
    dials nothing until something needs it.

    A module-level singleton rather than `@lru_cache`, for binding_store's
    reason: a cached resolver would pin whichever store the FIRST import
    happened to resolve, so a DATABASE_URL that arrived later would be silently
    ignored and the service would keep writing dispute windows to memory while
    reporting success — precisely the failure this seam exists to prevent.
    Tests reset it by assigning `_store = None`.
    """
    global _store
    if _store is None:
        dsn = settings.database_url.strip()
        if dsn:
            _store = PostgresDisputeStore(dsn)
            # The DSN carries the database password: report the choice, never
            # the value.
            logger.info("dispute store: postgres (DATABASE_URL is set) — settlements and disputes survive a restart")
        else:
            _store = InMemoryDisputeStore()
            # The in-memory path cannot honour a window that outlives the
            # process, so a deployment running it has to be able to find that
            # out from its own log rather than from a lost dispute — at
            # WARNING, because on this path records of money that moved are
            # not kept.
            logger.warning(
                "dispute store: in-memory (DATABASE_URL is unset) — dispute and settlement records are held in"
                " memory only and are LOST on restart and at the cap of %d settlements;"
                " set DATABASE_URL to persist them",
                _MAX_IN_MEMORY,
            )
    return _store


async def close_dispute_store() -> None:
    """Close the store and clear the singleton, so the next call rebuilds it."""
    global _store
    if _store is not None:
        await _store.close()
        _store = None
