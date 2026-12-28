# ADR 0020 — Settlement, release and disputes on escrow v3

- **Status:** Accepted, 2026-12-28, for Sprint 2 Week 3 (S2-30). Ships dark:
  `ESCROW_VERSION_FOR_NEW_RUNS` stays 2 until S2-30 and S2-31 are live, one
  dev v3 run has settled and the v3 settled-work SQL is in (OD-E1).
- **Deciders:** Danielle (lead). Week 3 rulings D-1 to D-12 and owner
  decisions OD-E1, OD-E2, OD-E3, OD-E5, OD-E6, OD-E15, OD-E16, OD-E18 and
  OD-E20.
- **Builds on** ADR 0010 (escrow v2 settlement), ADR 0015 (exact pricing),
  ADR 0016 (platform treasury) and ADR 0019 (escrow v3, channel accounts).

## Context

Escrow v3 (ADR 0019) holds each paid step for a dispute window instead of
paying it at once: `settle` writes one hold per payout and returns the rest
to the buyer, `open_dispute` is signed by the buyer inside the window,
`resolve(refund_bps)` is signed by the arbiter, and `release` is
permissionless once the window has passed. The backend settled only on v2,
and its dispute refunds were platform-funded credits (`refund_svc`).

## Decision

### Which escrow a run uses

- **Chosen once, at `build_authorize`,** by `ESCROW_VERSION_FOR_NEW_RUNS`
  (2 or 3, default 2). After that **the auth id's width is its version**:
  16 bytes is v2, 32 bytes is v3. Stateless, so a restart or a flag flip
  never strands a run, and every v2 run finishes on v2.
- A v3 escrow is used only when its roles read right: version 3, the
  configured token, and this deployment's key as settler. Otherwise
  `/execute` answers 503 `escrow_v3_misconfigured`.

### Settle

- **One payout, one hold, one step.** v3 payouts are never merged per agent
  (`_payout_plan(merge=False)`): a hold is what a buyer disputes, so a run
  with more paid steps than one settle accepts (16) is refused whole and its
  custody released.
- **Outcomes come from the chain.** After any settle that is not SUCCESS,
  `authorization(auth)` is read: `settled` adopts the holds as read back,
  `revoked` means the buyer reclaimed first, neither means nothing moved and
  the custody is released. A contract error number is never trusted alone:
  the token's #11 and #13 collide with v3's WindowClosed and BadState.
- **Channel auth is the source account.** `settle` and `release` are sent
  from a channel with no separate auth signer; `resolve` is signed by the
  arbiter.
- A busy channel pool is retried at +60 s, +5 min and +30 min, then the
  custody is released. An unconfirmed settle is re-read at the same times
  and its holds recorded if it landed. A late landing, or one read back
  after an answer that was not SUCCESS, is recorded, told to the run and
  sealed exactly once, like an on-time one; a seal answered AlreadyExists
  is done.
- The seal names each hold by its first 16 bytes (OD-E3).

### The hold mirror

- **`escrow_holds`**, keyed on (escrow, hold id), money in BIGINT stroops:
  one row per hold, mutable by compare-and-set because the chain itself
  serializes every transition (a second one is BadState). The settlement's
  dispute deadline is the earliest `release_after`, the chain's own.
- **`dispute_reasons`**: the buyer's words, keyed by (escrow, hold, sha256),
  stashed when the `open_dispute` XDR is built; only the hash goes on chain.
- **No columns are added to `dispute_events` or `workflow_settlements`.**
  Both stay append-only and unchanged: the version is the auth id's width,
  and every on-chain fact of a v3 dispute (its hashes, bps and amounts) is
  on the step's hold row. A v3 resolve is recorded on `dispute_events` as
  `refund_tx` = the resolve's hash, `note` = the arbiter's note and
  `credited_usdc` = the refund.

### Release

- **An in-process sweeper** releases each held hold at `release_after` plus
  `RELEASE_SWEEP_GRACE_SECONDS`, event-driven, reading the hold first. Off
  unless `RELEASE_SWEEPER_ENABLED`.
- **Neon stays idle (OD-E20):** release is an RPC call; the sweeper reads
  Postgres once at boot and writes only while the API is in use, holding
  writes in memory otherwise — not even `stop()` writes while idle.
- **A GitHub Actions job** (`release-sweep.yml`, hourly at :17, OD-E2) is the
  backstop: it pages the escrows' `held` events and releases what is due,
  signed by a TTL-keeper key with no other role.

### Disputes

- **The buyer opens on chain.** `build_open_dispute` refuses, in order, a
  bad reason, an unknown job, a v2 run (`dispute_offchain`), anyone but the
  payer, a duplicate, a step with no hold, a hold that is not Held, and the
  last 60 s of the window (OD-E15). The dispute is recorded when the chain
  reads Disputed: by the submit relay's hook, or by the sweeper.
- **The arbiter resolves on chain**: `POST /api/disputes/{id}/resolve`
  with `refund_bps` and a required note whose sha256 is the reason hash
  (OD-E6), behind the operator key and `ARBITER_SIGNING_KEY`. The outcome is
  read from the hold: Resolved records `refunded` or `rejected`, still
  Disputed reopens the dispute, unreadable leaves it `resolving`.
- **v2 routes on a v3 dispute:** the signed-message dispute and its
  challenge answer 409 `dispute_onchain`, uphold answers 409 `use_resolve`,
  and reject is `resolve(0)` with its note. `DISPUTE_REFUNDS_ENABLED` and
  `MAX_REFUND_USDC` do not gate v3 (OD-E5): the refund comes out of the
  hold, never the platform's wallet. `refund_svc` stays for v2 history.
- A disputed hold older than 48 h is counted on `/readiness` and logged
  (OD-E16).

## Consequences

- Two new tables, no ALTERs. Four new settings:
  `ESCROW_VERSION_FOR_NEW_RUNS`, `ARBITER_SIGNING_KEY`,
  `RELEASE_SWEEPER_ENABLED`, `RELEASE_SWEEP_GRACE_SECONDS`.
- A v3 run's operator is paid a day later than on v2, and a disputed step
  may be paid in part.
- Turning the flag back to 2 stops new v3 runs; runs already on v3 still
  settle, release and resolve there.
