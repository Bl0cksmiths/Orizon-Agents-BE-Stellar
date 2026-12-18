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
  is probed. External routing stays off (`PLANNER_ROUTE_EXTERNAL=false`), so
  nothing is routed differently in Week 1.
- Reference agent v1 cannot pass yet: it answers health JSON on every GET path,
  so its stellar.toml is invalid (OD-B4).
- Cooldown, single-flight and the probe counter are per process and reset on a
  restart; the SQL CAS keeps the state consistent across instances.
- The 100 s bound starts when a probe gets one of the 4 slots. A fifth
  concurrent probe waits for a slot first and can outlast Vercel's 120 s; it
  is still recorded, and the caller can read the verdict from the status.

## Metrics and ingest

(filled by S2-12)

## Canary and demotion

(filled by S2-11)

## Selection

(filled by S2-13)
