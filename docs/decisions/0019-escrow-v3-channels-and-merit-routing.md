# ADR 0019 — Escrow v3, channel accounts and routing on merit

- **Status:** Accepted, 2026-12-21, for Sprint 2 Week 2. The escrow v3
  contract is merged (SC #10) and its testnet deploys follow S2-21; channel
  accounts (#135) and the merit planner (#136) are merged; the routing switch
  and the selection record are S2-24.
- **Deciders:** Danielle (lead). Owner decisions of the Week 2 runbook:
  groups A and B (v3), C (channels: OD-S22-1, OD-S22-2, OD-S22-3, N5), D (the
  planner: W2-D1, OD-23-B, OD-23-C, OD-23-D, OD-C12, OD-C14) and E (records
  and the switch: OD-C5, OD-C7, OD-C8, OD-C11 amended, OD-3, OD-4, N6).
- **Builds on** ADR 0010 (escrow v2 settlement), ADR 0015 (exact pricing),
  ADR 0016 (platform treasury), ADR 0018 (admission, metrics and selection)
  and PR #128 (store outage boundary).

No Week 2 ticket books this record; it is the short docs commit the runbook
assigns to S2-24. Each section records what was decided and where it
departs from CANON, and points at the PR that carries the detail.

## Escrow v3

### Decision

- **A new contract beside v2**, never an upgrade: a deployed Soroban
  contract has no upgrade path, and v2 keeps building to its pinned hash.
  v3 holds a settlement for a dispute window instead of paying at once:
  `hold` on settle, `open_dispute` inside the window, `resolve` by the
  arbiter, and a **permissionless `release`** once the window has passed.
- **Window 86,400 s** (OD-A6). No dispute timeout: the arbiter answers within
  72 h, alerted at 48 h, and a full refund always works, even with the
  owner's account frozen (OD-D3).
- **Error codes are CANON 1–14** (OD-D1); the backend and the app decode by
  contract version. `refunded` and `settled_at` sit on the hold and the
  receipt from the start (OD-D2), since a field cannot be added later.
- **Payouts de-duplicate owners**, with an alert at 2,400 registered agents
  (OD-D4); a plan has at most 6 steps, so a settle pays at most 6 owners.
- **The admin is the existing admin key, permanently** (OD-A5): v3 has no
  `set_admin`. The arbiter is the existing arbiter key (OD-A4).
- **Two deploys**, on the native XLM and the Circle USDC asset contracts. The
  backend refuses to boot with a USDC escrow id and no `STELLAR_USDC_SAC`
  (OD-21c). The v3 wasm hash is kept in the address book and in
  `deployed-wasm-hashes.txt`, cross-checked in CI (OD-21d).
- The seven CANON deviations of the v3 crate are ratified: type names,
  `refunded`/`settled_at`, `holds`, the extra views, `returned` always
  present, the window bounds and owner de-duplication.

### Consequences

- With chain ingest on, the ingester reads both v3 contracts as soon as
  their ids are set; setting them is a To Push, never a silent config edit.
- `release` and a partial `resolve` revert for a frozen or trustline-less
  payee; a 10,000 bps refund still succeeds.

## Channel accounts

### Decision

- **Every backend-signed transaction can go through a pool of channel
  accounts** (`CHANNEL_ACCOUNT_SECRETS`, at most 16), the platform key paying
  through a fee bump. The channel is the inner transaction's source; the
  invoke operation's source stays the platform key, so Soroban auth stays
  source-account. The outer hash is canonical everywhere.
- **Leasing is in process memory (OD-S22-1).** This amends **CANON §4**: the
  `channel_accounts` table is not built. A lease lives from build to the end
  of the poll; a cross-process collision is handled by queue-aware switching
  (an occupied channel answers `TRY_AGAIN_LATER` or `txINSUFFICIENT_FEE`, is
  backed off and another is leased; the fee is never raised), and a bad
  sequence by a resync and rebuild. A table would fall open on an outage
  anyway, cost two Neon writes per transaction and still not cover the
  operator scripts.
- **Single mode** with the setting empty: today's path under one lock, so
  submits go one at a time. Render gets the secrets only after the stage B
  load test (OD-S22-2), so a channel is never shared between the laptop and
  the live service.
- A v2 settle refused as `ChannelBusyError` releases custody (OD-S22-3); the
  v3 retry is S2-30's.

### Consequences

- Undo is configuration: clear `CHANNEL_ACCOUNT_SECRETS` and restart.
- `/readiness.channels` reports the pool from memory only.

## Routing on merit

### Decision

- **One rule decides who a plan may use (W2-D1):** selection's score. The
  Claude planner is offered selection's role shortlists (S2-23). The old
  floor sites — the legacy planner's list and its starvation backstop, the
  kit floor substitute and the fallback — stay only as backstops that may
  add **built-ins**; a starved plan is topped up to 3. An outside agent never
  enters a plan without being shortlisted by selection, whatever the floor
  says of the prior a failed reputation read served. Built-ins keep the
  floor, so an RPC blip does not empty every plan.
- **Roles**: outside agents with no role (`general`) are not offered
  (OD-23-B); a canary with fewer than 4 counted dispatches shows
  `score=new` (OD-C14); the value term keeps the role-minimum price for Week
  2 (OD-23-C). Role cards arrive by signed manifest upload; the well-known
  fetch is S2-42's (OD-23-D).
- **The served order is a function of the plan, not of the proposal
  (OD-C12):** a role-order tie-break in `_handoff_order` places steps by
  flow role, then agent id, then proposal order.

## The routing switch and the selection record

### Decision

- **`ROUTING_MODE`** (`off`, the default, or `admitted`) replaces
  `PLANNER_ROUTE_EXTERNAL` at every site (OD-C7). `admitted` refuses to boot
  without `ADMISSION_ENABLED`; under it an outside agent is planned while its
  admission state, read from the in-memory mirror, is canary or admitted. A
  leftover `PLANNER_ROUTE_EXTERNAL` is ignored with one boot WARNING, never
  refused (a refused boot is an outage). The blueprint sets `"off"` (N6), and
  `/readiness.selection.routing_mode` shows the mode in force.
- **Every held-out agent is accounted for on the plan card.** A bound outside
  agent whose admission state is not routable reads `not_admitted` (sorted by
  id, capped at 8, and only once the mirror has loaded); one selection held
  out on reputation reads `below_floor` with its numbers, or
  `reputation_unavailable` with none when the read failed and the floor
  would have passed it on the prior. None of them is ever called unbound.
- **Every served step carries its selection record** (`PlanStep.role` and
  `.selection`): role, reason, path (`planner`, `kit`, `fallback`,
  `legacy`), the exploration slot, and the candidates — S2-13's record less
  `owner`, plus `shortlisted`, `chosen`, `executor` and `agent_name`; the
  shortlist in selection's order, the chosen agent exactly once, then at
  most 16 excluded, with `excluded_more` counting the rest. Kits stay fixed
  (OD-C5).
- **`selection_records`** keeps one row per served step for 90 days. It
  departs from **CANON §4** with the columns `at`, `path`, `plan_steps` and
  `excluded_more`, and with the candidate extras `role`, `owner`,
  `admission`, `rank`, `shortlisted`, `chosen` and `executor` (never
  `agent_name`). Rows are queued and written by one task with the store's
  normal timeout; a batch the database cannot take waits for the next plan's
  write, never a timer. **Retention (OD-C11 amended):** pruned at most hourly
  on the write path, the first write after boot included; "every 200th
  insert" would never fire, since the counter resets on restart.
- **Two public reads**, rate limited (`selection_read`, 30 a minute per
  client) and cached 60 s in process: `GET /api/plans/{plan_id}/selection`,
  and `GET /api/agents/{agent_id}/selection`, counts and codes only (OD-C8),
  refused with a 404 and no database read for an agent the registry does not
  list.

### Consequences

- **Switching back is not instant (OD-4):** a plan authorised in the last 15
  minutes before `ROUTING_MODE=off` can still dispatch its outside steps,
  each gated again by the execute gate.
- **`admitted` routes nobody until agents are probed:** the bound agents have
  no admission rows yet and read as `bound`.
- **A capped canary step carries no notice** (accepted gap): it is simply not
  in the plan, and the operator sees `canary_cap` in the counts.
- **An operator whose agent was never a candidate** sees an empty state that
  points at the routability checklist (OD-3).
- **Listing is untouched.** No switch, record or read here deletes,
  delists, resets or rewrites a registered agent; the agent listing is the
  same under either mode.
