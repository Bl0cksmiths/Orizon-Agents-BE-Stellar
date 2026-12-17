# ADR 0018 — Admission and selection

- **Status:** Proposed, 2026-12-18
- **Deciders:** Danielle (lead)
- **Builds on** ADR 0005 (failure semantics: "did not deliver" and "could not
  be asked" are different facts), ADR 0014 (task durability) and the store
  conventions of #128 (`store_errors.outage_boundary`, `StoreUnavailable`).

This record has one section per Sprint 2 lane that feeds selection. Admission
(S2-10) adds its own section beside this one.

## Metrics and ingest (S2-12)

### Context

Selection may only use measured signals, which come "only from dispatch
records and escrow receipts, never from what an agent declares" (SOW §7.1).
Before this change nothing was stored. Failure streaks lived in process
memory, and on-chain earnings were re-scanned from Stellar RPC on every
request, which limited them to the RPC's retention: 120,960 ledgers, about
seven days.

The database is a serverless Postgres that bills for every minute it is awake
(CANON §0). Any timer that touches it keeps it awake.

### Decisions

**D1. A `getEvents` ingester with one cursor per contract.**
`app/services/chain_ingest.py` follows escrow v2, ReputationLedger v2 and,
once their ids are set, escrow v3 (XLM and USDC) and ledger v3. It copies
their events into `chain_events`.

- Each tick makes one `getHealth` call (about 200 B) and never calls
  `getLatestLedger`, which returns about 600 KB on RPC 30 for the same
  integer.
- Each contract is then read from its own cursor, up to 14 pages a tick and
  20 s for the whole tick.
- One call scans 10,000 ledgers, so a full backfill takes 13 calls.

**D2. A cursor outside the node's range is classified, never retried as is.**
The node refuses an out-of-range cursor with `-32600` on both sides. One pure
classifier serves both the pre-call check and the refusal path, judged
against a fresh `getHealth`:

| Where the cursor is | What happens |
| --- | --- |
| Below the oldest ledger, or within 60 ledgers of it | Clamp to `oldest + 60` and record the gap on `/readiness`. |
| Ahead of the latest ledger by up to 720 ledgers | Lag, not a reset: keep the cursor and read again next tick. |
| Further ahead than that | The ledger regressed (a testnet reset): re-read from `oldest + 60`. |
| In range on the fresh read | A plain RPC error: keep the cursor, record no gap. |

**D3. Postgres is written only when there is something new, and in batches
while idle.**

- **Quiet chain:** with no new events the cursor advances in memory. It is
  stored only once it is 51,840 ledgers (about three days) past its stored
  position, so a quiet week cannot age it out of retention.
- **Idle API:** while the API is idle (`activity.idle()`), new rows are held
  in memory. They are written on the first tick after a meaningful request,
  or once the oldest has been held an hour (measured from when it was held,
  not from its ledger).
- **Full buffer:** at most 5,000 rows are held. While idle, a pass that does
  not fit is not taken and its contract's cursor waits, so a burst of
  permissionless events cannot make an idle process write sooner. The RPC
  still has the events.
- **Never ahead of the rows:** a cursor is never stored past a row it has not
  stored. Rows and cursor go in one transaction.
- **No idle retry timer:** a failed cursor read or write is not retried every
  tick while idle; it waits for a request or an hour.
- **Shutdown:** the shutdown checkpoint stores a cursor that is at least
  17,280 ledgers (about a day) ahead, together with what it holds.

**D4. Event identity and kind (R-14, R-15).**

- Rows are keyed `UNIQUE(contract, event_id)`, with the RPC's event id stored
  verbatim. Its lexical order is chain order.
- One agent paid for two steps of one settle emits two events that match on
  contract, transaction, topic and ledger, and both are kept.
- Each row carries the `kind` of the setting that named its contract, so a
  rotated contract id never loses its rows' meaning.
- Each row also carries an `agent_id` derived from the topic, so per-agent
  reads are one index range. This is a departure from the handoff.
- Strings are NUL-sanitised, because `authorize` is permissionless and
  Postgres refuses NUL in JSONB.

**D5. One `dispatch_outcomes` row per dispatched step.**

- **What is recorded:** the run loop records each step that was dispatched —
  delivered, timed out, raised, or returned unusable output — with its
  failure class, its latency and the deadline it ran under (100 s external,
  120 s built-in).
- **What is not recorded:** steps refused at execute, steps whose agent could
  not be resolved, and steps that could not be attempted, for ADR 0005's
  reason.
- **Latency:** measured from just before dispatch, so it includes the
  built-in model-name trace line. That line is negligible.
- **Writing:** the writer is a bounded queue of 1,000 (oldest dropped, one
  warning) drained by one task. The task exits after 60 s with nothing to
  write, so an idle process holds no timer.
- **Best effort:** recording never fails a run. A batch that cannot be stored
  is dropped and logged once per outage.
- **Retention:** outcomes older than 90 days are pruned on the write path at
  most hourly. That prune is the only DELETE in this change.

**D6. `agent_metrics`, one row per agent, derived from both sources over 30
days.**

- **Dispatch signals:** dispatches, deliveries, failures by class, and the
  p90 of delivered latency (`percentile_disc(0.9)`; a failure's latency says
  how it failed, not how fast the agent is).
- **Settled work (OD-B6):** v2 `charged` events count only when the `authd`
  for their auth id has been read on the same contract and names a payer
  other than the agent's owner.
  - The owner is the registry's `owner`, or the treasury for a built-in.
  - A charge whose authorization was never read is not counted, because its
    payer could be the owner. This is fail closed; the report script counts
    these as `payer_unknown`.
  - An agent whose owner cannot be known counts no settled work.
- **Disputes:** v2 disputes are off-chain, and only an upheld one reaches the
  ledger (a `rated` of kind `dispute`). On v2, disputes therefore equal
  upheld disputes.
- **v3 (OD-S12-B):** v3 events are stored and decoded now; their signal SQL
  follows S2-30/S2-33.
- **Refresh:** refresh is activity-driven only — after a batch of outcomes,
  after stored events that name the agent, and from S2-13 for stale rows. It
  is coalesced to one refresh per agent per 10 s.
- **Row rules:**
  - `last_seen_at` only moves forward.
  - A refresh never touches `last_claim_at`.
  - `ensure_rows` adds rows that were never computed and never overwrites or
    deletes one.

**D7. `/readiness` shows the ingester from memory.**

- **Contents:** an `ingest` block shows, per contract, the read-through and
  stored ledgers, lag, gap, last event and held rows, plus the store's last
  known reachability.
- **Database:** it reads nothing from the database, because uptime checks hit
  this probe.
- **Report:** `scripts/chain_ingest_report.py` is the by-hand,
  read-only counterpart. It prints counts only, including the rows kept
  beyond the RPC's retention.

**D8. Hooks for the admission and pull lanes.**

- **Probe:** `note_seen(agent_id, ok, at)` matches S2-10's
  `ProbeListener`. A passing probe moves `last_seen_at` forward and writes no
  outcome. Registering it through `on_probe_done` follows S2-10's merge.
- **Pull lane:** `touch_liveness(agent_id, last_claim_at, last_seen_at)` is
  S2-40's write-behind upsert.

### Consequences

- **Kill switch:** chain ingest ships off (`CHAIN_INGEST_ENABLED=false`). The
  hermetic suite forces it off.
- **Turning it off:** set the flag to false and restart. Stored rows stay and
  are harmless.
- **No flag on outcomes:** dispatch outcomes have no flag; their undo is a
  revert of the recording commit.
- **Gaps:** a gap appears only when the process is down longer than the
  RPC's retention minus the stored cursor's age. Readiness and the log name
  it; nothing fills it.
- **Testnet reset:** a cursor stored before a testnet reset stays at its old
  height, because the stored cursor never moves backwards. The ingester
  re-reads from the node's oldest ledger in memory, and the stored cursor
  moves again once the new network passes it.
