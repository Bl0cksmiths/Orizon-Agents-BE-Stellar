# ADR 0018 — Admission, canary, metrics and selection

- **Status:** Accepted in part, 2026-12-18. This record grows over Sprint 2
  Week 1: S2-10 writes "Admission gate", and S2-12, S2-11 and S2-13 each fill
  their own section in their own PR.
- **Deciders:** Danielle (lead). Owner decisions of 18 Dec 2026: OD-B1, OD-B2,
  OD-B8, OD-B9, OD-B10, OD-B11, OD-B12, OD-B13 and the S2-10 hardening row.
- **Builds on** ADR 0003 (endpoint binding and its SSRF policy), ADR 0004
  (signed dispatch), PR #128 (store outage boundary) and CANON §7 (the
  admission state machine).

## Admission gate

### Context

Binding proves a wallet owns an agent id and approved an endpoint URL. It does
not prove the endpoint is an agent: a parked domain answers 200 with a web
page (F-033), and readiness called that "reachable". Before external agents
are routed (Week 2), something has to check that a bound endpoint speaks the
operator contract, answers inside its deadline, and is served from a domain
its owner controls.

### Decision

**States.** CANON §7: `registered → bound → probing → canary → admitted`, and
`→ demoted`. Only `canary` and `admitted` are routable. One row per agent in
`agent_admission`, one row per probe in `admission_probes` (the newest 50 kept
per agent; 20 in memory). Every state change is one compare-and-set
(`UPDATE … WHERE state = expected`), so two instances in the deploy overlap
cannot both apply one. A probe is recorded whether or not its CAS wins (D-8).
Rows are additive: nothing here deletes, delists or edits a registered agent,
and `GET /api/agents` is unchanged.

**The probe** (`POST /api/agents/{id}/admission/probe`), in order (OD-B8, D-15):

1. an un-judged warm-up GET of the endpoint (45 s), so a free-tier host that
   sleeps when idle is awake for the timed part;
2. the signed probe: envelope v2 with `"probe": true`, signed like a paid
   dispatch, sent through the paid dispatch path itself (`ExternalHttpWorker`:
   the SSRF pin, 1 MiB cap, identity encoding only, no redirects), 30 s;
3. only if it got an answer, the forged-signature probe: the same body signed
   by a random key that names our real signer, 10 s. Advisory in Week 1
   (OD-B2): reference agent v1 accepts unsigned dispatch until its operator
   pins our signer;
4. the SEP-1 proof (OD-B10): the owner's G-address is listed in `ACCOUNTS` of
   `https://{endpoint host}/.well-known/stellar.toml`, fetched over the same
   pin, no redirects, identity only, at most 100 KiB (D-6), under ONE 5 s
   deadline over request, read and close (D-7);

all under one 100 s deadline, inside Vercel's 120 s proxy limit. A probe cut
off by it is still recorded, as failed (`probe_deadline`), and its row leaves
`probing`.

**Gating checks:** `signed_probe`, `envelope`, `timeout_ms`, `size_bytes`,
`stellar_toml`. Two more keys ride along: `signature_enforced` (advisory) and
`meta` (trigger, warm-up status, elapsed time). Checks carry rules, statuses,
sizes and ids, never a URL or a byte of the reply, and the probe logs nothing
that names the endpoint.

**Verdicts.** `probing` + pass → `canary` (the endpoint's sha256 is stamped,
so a later rebind to another URL takes it back to `bound`). `probing` + fail →
`bound`. A failure from `canary` or `admitted`: a lost stellar.toml proof
demotes at once; any other failure, a changed owner included, demotes on the
third in a row (OD-B13: never from `bound`, so an operator still setting up is
not locked out for S2-11's 24 h). A failed re-probe of a `demoted` agent stays
`demoted`, and re-stamps `last_demoted_at`, so S2-11's 24 h starts again.

**Who may probe.** The owner, with a wallet signature over a single-use
challenge (`orizon-admission:v1:{agent_id}:{nonce}`, its own budget of 100 in
the challenge table, so `MAX_CHALLENGES` is 700); or the operator, with the
operator key, fail closed. Order: the key if sent (401 `invalid_api_key`),
else a signature is required (401 `not_agent_owner`), then the flag (503
`admission_disabled`), then the signature's shape, the cooldown, the owner
from the chain and the signature (E1, E3). One probe per agent at a time; 60 s
between owner or operator probes (429 `probe_cooldown` with Retry-After); at
most 4 probes in flight per process. Rate limits: 6 a minute per client and
60 overall on the probe and challenge, 30/600 on the status read. The probe is
keyed through the origin lock for the operator; the owner-signed call goes
through orizons.xyz.

**Bind and unbind.** A bind creates the `bound` row (or takes `canary`/
`admitted` back to `bound` when the URL changed) and probes the agent in the
background (OD-B9); the bind probe stamps the cooldown. An unbind returns the
row to `registered`. Neither clears `last_demoted_at`, so unbind-and-rebind
cannot skip S2-11's 24 h guard. Both hooks never raise: an admission outage
cannot fail a bind.

**The mirror (R-06).** `admission.state_of(id)` and `routable_state(id)` are
synchronous and read memory only, for the readiness step now and the planner
in Week 2. The mirror loads at boot with one SELECT, in the background, and is
kept current by every write this process makes. A failed load is retried by
the next request that reads it, never on a timer, so an idle API never wakes
Neon. An agent with no row reads `bound` if the binding set says so and
`registered` otherwise, including while that set is unloaded, so an unknown
agent is never routable. A `probing` row older than 120 s reads `bound`.

**`on_probe_done`** (for S2-12 and S2-23):

```python
ProbeListener = Callable[[str, bool, float], None]   # (agent_id, ok, at_epoch_seconds)
def on_probe_done(listener: ProbeListener) -> None    # idempotent for the same callable
def clear_probe_listeners() -> None                   # tests
```

Listeners are synchronous and are called once per probe, after the probe is
persisted and the mirror updated — for passing and failing probes and for a
probe whose CAS lost. A probe whose record could not be written calls none.
Each listener's exception is logged and swallowed; it never changes the probe.
Registration happens in the `app/main.py` lifespan, never at import.

**Readiness.** `reachable` is `done` for a 2xx only when it is an agent's
health answer, `{"ok": true, …}` as JSON within 16 KiB, and `failed` with
`not_an_agent` for anything else (F-033), or `endpoint_mismatch` when the
answer names another URL. A non-2xx keeps its own reading, so a POST-only
agent's 405 is still up (OD-B11). This change is live, not behind the flag.
While the flag is on, `routable` is `todo` for an external agent that has not
passed admission. `/readiness` gains `admission: {enabled, states,
probes_last_hour}`, read from memory only.

**The flag.** `ADMISSION_ENABLED`, default off. On, boot refuses without a
well-formed `ORIZON_DISPATCH_SIGNING_KEY` and the message never echoes it. Off,
nothing builds the store, reads the chain for admission or probes anything;
the routes answer 503 `admission_disabled` and the status read says
`enabled: false`.

### Consequences

- An operator can see why their agent is not routable, check by check, and fix
  it without asking us.
- The readiness change could fail a working agent with no health answer. At
  most the 8 bound agents; the operator guide documents the health answer.
  Undo: revert that commit.
- With the flag on, every bound external agent reads `routable: todo` until it
  is probed. External routing stays off (`PLANNER_ROUTE_EXTERNAL=false`, since
  replaced by `ROUTING_MODE=off`, ADR 0019), so nothing is routed differently
  in Week 1.
- Reference agent v1 cannot pass yet: it answers health JSON on every GET path,
  so its stellar.toml is invalid (OD-B4).
- Cooldown, single-flight and the probe counter are per process and reset on a
  restart; the SQL CAS keeps the state consistent across instances.
- The 100 s bound starts when a probe gets one of the 4 slots. A fifth
  concurrent probe waits for a slot first and can outlast Vercel's 120 s; it
  is still recorded, and the caller can read the verdict from the status.

## Metrics and ingest

This section builds on ADR 0005 ("did not deliver" and "could not be asked"
are different facts), ADR 0014 (task durability) and the store conventions
of #128 (`store_errors.outage_boundary`, `StoreUnavailable`).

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
  outcome. The lifespan registers it
  through `admission.on_probe_done`.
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

## Canary and demotion

### Context

Admission proves an endpoint speaks the contract once. It says nothing about
how the agent does on paid work. A new agent's first steps need a ceiling, so
one bad operator cannot fail many buyers' plans in a day. An agent whose paid
steps keep failing must leave routing without anyone watching. And an agent
that delivers must graduate without anyone signing it off. CANON §7 names the
states; this section fixes the numbers and the rules it left open.

### Decision

**Settings.** `CANARY_STEPS_PER_DAY` (3, 1–50), `CANARY_STEPS_PER_PLAN` (1,
1–the daily cap) and `DEMOTE_FAIL_RATE` (0.5, strictly between 0 and 1). Boot
refuses a value outside its range. `GET …/admission` shows both caps in its
`canary` block.

**The daily cap, at execute.** `admission.execute_gate(agent_id, built_in=…)`
runs for every step after its worker resolves and before anything is sent.
Built-ins, and every step while `ADMISSION_ENABLED` is off, pass with no I/O.
An external step passes when its row is `admitted`, or `canary` with a slot
left today (UTC). The slot is ONE conditional `UPDATE … RETURNING`, monotone in
the day, so concurrent runs and the deploy overlap's two instances cannot take
more than `CANARY_STEPS_PER_DAY` between them. The in-memory store has no
`await` between its read and its write. Entering `canary` resets the counters.
Anything else is refused, fail closed, with a sentence that names the agent id
and nothing the operator sent: not admitted, over its canary limit, record
unreadable (store outage), check failed (any other error), or admission
changed while checked (two reads disagreed). A refused step follows ADR 0005
D5: not dispatched, not billed, not rated, not a failure and no
`dispatch_outcomes` row.

**The per-plan cap, at the clamp (S11-D).** Each decompose reads the admission
rows of the externals it may offer, plus every bound agent the mirror shows in
`canary`, `admitted` or `demoted`, in one SELECT started beside the reputation
read. An empty id set costs no query. `_clamp` keeps at most
`CANARY_STEPS_PER_PLAN` steps per `canary` agent (`_canary_room`, after the
dedupe) and logs each step it holds back. A failed read fails closed: every
offered external the mirror does not show `admitted` is capped. The kit path
uses each substitute once, so it never exceeds the cap. S2-23 calls
`_canary_room` for the new planner.

**Demotion on the fail rate.** After each batch S2-12's outcome writer stores,
every external agent in the batch that is `canary` or `admitted` is judged on
its newest `DEMOTE_WINDOW` (10) counted dispatches. A dispatch older than
`DEMOTE_LOOKBACK_SECONDS` (7 days), or from before the agent's last demotion,
is not judged. Counted means delivered, or failed in `COUNTED_FAILURES`: the
dispatch vocabulary plus the run loop's `step_timeout`, `not_a_dict` and
`unusable_output`. `unclassified` may be our own bug, so it is on neither side.
The class filter is applied before the limit. At least
`DEMOTE_MIN_DISPATCHES` (4) counted and more than `DEMOTE_FAIL_RATE` of them
failed demotes, with reason `fail_rate` ("N of M recent dispatches failed.").
Exactly the rate stays (2 of 4). The window does not restart on promotion, so
an agent failing half its steps does not get a clean slate when its cap lifts.
The record is `dispatch_outcomes`, never an in-memory streak a deploy erases.
S2-13 reads `DEMOTE_MIN_DISPATCHES` and `COUNTED_FAILURES`.

**Promotion (S11-C, S11-F).** After each per-agent metrics refresh, a `canary`
agent with `PROMOTE_AFTER_SETTLED_JOBS` (3) clean jobs moves to `admitted`,
reason `settled_3`. A job is a distinct escrow v2 job with a `charged` event
for the agent and an `authd` naming its payer. It is counted from the later of
entering `canary` and the agent's last upheld dispute. The payer is neither
the owner (OD-B6, self-pay) nor any wallet on the team register (S11-F: the
team's own buyers count in the metrics, never toward graduation). An unread
payer is not counted, and with no registry owner nothing is. The owner comes
from the registry mirror, never an RPC read. `settled_jobs` on the row is
written only when it changes.

**Both moves** are one CAS plus a mirror update in the same process (`_move`),
so the planner never routes on a state the database has left. A lost CAS
leaves the mirror alone. The callbacks are registered in the lifespan,
idempotently, and go quiet once `admission.stop()` has run: shutdown closes
the admission store before the writer's last drain, and a late batch must not
build a pool nobody closes. Such a batch is judged with the next one.

**The 24 h after a demotion.** A demoted agent cannot be probed until
`DEMOTION_COOLDOWN_SECONDS` (24 h) after `last_demoted_at`. The wait is keyed
on that stamp, not on the state, so an unbind and a rebind (`registered`, then
`bound`) do not skip it; a `canary` or `admitted` row is exempt. That applies to
its owner (409 `demoted_recently` with Retry-After, checked before the
challenge nonce is spent), to a bind (the background probe is refused and
logged; the bind itself succeeds) and to the lazy re-probe. A refused probe
records nothing and starts no cooldown. A failed re-probe re-stamps
`last_demoted_at`, so the wait restarts (owner ruling). The operator key
bypasses the wait (S11-G): logged at WARNING and recorded on the probe as
`meta.override = "operator_override"`.

**The lazy re-probe (D8).** After each decompose's admission read,
`refresh_due` probes in the background, with trigger `reprobe`:

- every read `demoted` agent past its 24 h;
- every `canary` or `admitted` agent whose last probe is missing or 24 h old.

Each agent is re-probed at most once an hour per process, in a bounded record
(4,096). The tasks are held with the bind probes, so shutdown cancels them.
There is no timer: an idle API never wakes Neon (PR #128).

**Listing.** None of this deletes, delists, resets or reorders a registered
agent. `tests/test_demotion_listing.py` holds `GET /api/agents` byte-identical
across a demotion.

### Consequences

- **Turning it off:** `ADMISSION_ENABLED=false` stops the gate, the caps,
  demotion, promotion and re-probes at once. Rows stay as they are.
- **v2 only.** Promotion counts escrow v2 jobs. v3 has no settled read yet
  (OD-S12-B deferred it to S2-30/S2-33), so R-11's v3 half is a seam:
  `settled_since` is the one place to extend.
- **No hold for the dispute window.** v2 jobs count at `charged`. A v2 dispute
  upheld after a promotion does not undo it. The fail-rate rule and S2-13's
  dispute bound still act on the agent.
- **Slow to demote under the cap.** Four counted dispatches are needed, and a
  canary gets three a day, so a canary failing every step is demoted on its
  second day at the earliest.
- **Platform blips count.** `no_connection` and `transport_error` are in the
  vocabulary, so an outage on our side counts against operators. The undo is
  an operator-key re-probe (S11-G) or turning the flag off.
- **The deliverable gap.** The output rule's `delivers_work` and
  `reputation_svc._carries_checkable_work` are two predicates and may drift.
  They are not merged here. A refused reply is a failed step, rated 20 before
  the predicate is read, and every reply the rule passes also passes
  `_carries_checkable_work`, so the gap changes no rating today.

## Selection

### Context

The floor says whether an agent may be routed to. It says nothing about which
of the agents that clear it to prefer. Every ranking site ranked by smoothed
reputation alone, so an agent's delivery record, its disputes, its speed and
its price never counted. S2-12 now stores per-agent metrics. S2-23's planner
and S2-24's router need one score and one shortlist per role to choose from.
Week 1 builds both and changes the ranking only: which agents a plan may use
is unchanged.

### Decision

**The score** (`app/services/selection.py`), in bps, over five terms:

| term | weight | source |
|---|---|---|
| quality | 0.40 | the reputation lower bound (`lower_bound_bps`) |
| reliability | 0.25 | Wilson lower bound of delivered over counted dispatches, prior (3, 1) |
| disputes | 0.15 | 1 − Wilson upper bound of upheld disputes over settled jobs, prior (0.5, 9.5) |
| speed | 0.10 | p90 against a 100 s reference, shrunk to 0 by `delivered/(delivered+4)` |
| value | 0.10 | `min(1, (role_min + 100k) / (price + 100k))`, stroops |

The Wilson bounds use `reputation_svc.WILSON_Z` (1.0), so both bounds in the
score are equally conservative. Counted dispatches use S2-11's
`COUNTED_FAILURES`, so demotion and selection count the same failures. An
agent with no metrics row scores on the priors (5,768 bps for a cold start).
The value term's `role_min` is the cheapest price among the role's candidates
that pass every gate, the floor included. A cheap agent below the floor, or
one the decompose never sees, cannot lower anyone else's value. Value is
capped at 1, so being cheaper than the cheapest earns nothing more.

**Roles.** The 12 roles of S2-23 (`app/agents/roles.py`), plus `general` for
an agent whose skills match none. A built-in agent has exactly one role. An
external agent takes every role its declared skills match. A skill
longer than 32 characters (never a registry Symbol) is ignored.

**Gates**, in order; the first that holds is the candidate's exclusion:
`routing_off` (external while `ROUTING_MODE` is `off`; it replaced
`PLANNER_ROUTE_EXTERNAL`, ADR 0019), `unpriced`,
`not_admitted`, `demoted`, `canary_cap` (no canary slot left today, UTC, from
the decompose's admission read), `unreachable`, `evidence_unavailable`,
`below_floor`. An excluded candidate is still scored, so the report can show
what it would have scored.

**The shortlist**, per role: the eligible candidates ranked by
`(-score, -smoothed, id)`, at most `SHORTLIST_N` (6). No owner holds more than
`OWNER_SHARE_CAP` (0.34) of the places, rounded down and at least one; the
built-ins share the treasury as owner. `EXPLORATION_SLOTS` (1) further places
go to canary agents with fewer than `DEMOTE_MIN_DISPATCHES` counted
dispatches, chosen by a hash of role, agent and UTC day, so they rotate daily
and never depend on registry order. The rest are `owner_cap` or
`not_shortlisted`. The same inputs on the same day give the same lists.

**Evidence when the reputation read fails (OD-B5, amended).** Only the last
quality verdict is cached: the lower bound and the smoothed score, for 24 h,
at most 2,048 agents, filled in id order. A candidate is never cached, so
admission and eligibility are judged again every time. The cache is written
from fresh or stale reads only, and used only for a degraded read. A
superseded read is neither scored nor cached, and is checked before the
stale flag (it is always stale). A landed rating evicts the agent's verdict
(`reputation_svc.on_change`, registered once at import). With no cached
verdict, an external fails closed (`evidence_unavailable`) and a built-in
takes the prior, so an RPC blip does not empty every plan.

**Ranking.** All five orchestrator sites rank by `_backstop_rank`, now
`(-score, -smoothed, id)`: the prompt cap, both starvation backstops, the kit
floor substitute and the fallback agent. Each decompose computes one score
book (`_select`) and passes it to every site. The book comes from one bounded
metrics read (2 s) started beside the reputation and admission reads. The
admission rows are waited on for no longer than that; a later answer counts
as a failed read for selection, while the canary cap still waits for it in
full. A store that fails or is slow means the plan ranks on the priors. It is
never refused. In a registry with no evidence every score ties, and the order
is the old one.

**Upkeep and coverage.** After its read, a decompose asks S2-12 to refresh,
in the background, any row that is missing, never derived or a day old. A
failed read asks for nothing: it says nothing about the rows, and rebuilding
them would only hammer a store that is down. It then records coverage in
memory. `/readiness` reports the coverage under
`selection` from memory, as counts with no agent ids: routable, with
metrics, ranked, roles shortlisted and exclusions by reason. Nothing runs on
a timer.

**The report.** `scripts/selection_report.py --api URL` prints every role's
shortlist for a deployment, under the API's floor, over the listed agents
that are built-in or bound. Its metrics come from one
bare SELECT on its own read-only connection. It never builds the app's store,
so it runs no DDL and writes nothing. A database fault, or no
`agent_metrics` table, exits 2. Reachability, the worker policy and
admission are reported as not evaluated offline.

**Listing.** Selection never deletes, delists, resets or rewrites a
registered agent. `tests/test_selection_listing_neutral.py` holds
`GET /api/agents` unchanged across scoring, shortlisting and a decompose.

### Consequences

- **Ranking only, this week.** The shortlists are computed and reported but
  not yet routed on. The offered set is still the floor's. S2-23 and S2-24
  consume `shortlists(registry.routable, reps)`.
- **The floor and the score can disagree on a degraded read.** The floor
  still judges a degraded read on the prior, while the score uses the cached
  verdict. A degraded external with no cached verdict has no score and ranks
  as 0. Ties fall to the degraded smoothed value. This needs the owner's
  review before S2-24 routes on shortlists. Ruled in Week 2 (W2-D1, ADR
  0019): the score decides for outside agents at every site, and the floor
  keeps deciding for built-ins.
- **Speed is one reference for every role.** A slow role, such as a build,
  is held to the same 100 s as a fast one. The term is 0.10 of the score and
  shrinks to 0 without evidence.
- **Value across roles.** An external agent in several roles gets its best
  score across them in the book (`book`). A cheap agent can therefore rank
  well at a site that does not care which role it fills.
