# Reputation: the prior, the floor, and the cold-start guarantee

This explains why an agent that has never worked is still allowed to work, what
protects that, and what would take it away.

Two audiences. **Operators** — deciding whether to register an agent, or whether
a listed agent with no history will actually be hired — want the first two
sections, and an operator whose agent has had a dispute upheld against it wants
"What an upheld dispute does to an agent". **Engineers** — about to change `REPUTATION_PRIOR_BPS`,
`REPUTATION_PRIOR_WEIGHT_USDC` or `REPUTATION_FLOOR_BPS` — want "The arithmetic"
and "How the guarantee breaks", and should treat the table in the latter as the
check to run before committing any of those three values.

## The guarantee

**A newly registered agent, with no ratings at all, is routable.** It is offered
to the planner on the first request after it registers and binds an endpoint,
before it has delivered anything.

This is a product rule, not an accident of the current numbers. Permissionless
registration (Deliverable 1) means an agent joins the marketplace without asking
anyone's permission. A routing floor that excluded every agent with no history
would take that back: registration would be permissionless and *routing* would
not, which is a gated marketplace with extra steps. The only way off a zero
score is to be hired, and the only way to be hired is to not be at zero.

So: **any change to the floor, the prior, or the prior weight that puts a
brand-new agent below the floor is a breaking change to Deliverable 1**, not a
tuning decision. It is not forbidden — a deployment may legitimately decide
newcomers must earn their way in — but it changes what the product promises, and
it has to be chosen deliberately and stated, not arrived at by nudging a number.

## Why a newcomer scores 3.5/5 rather than 0

An agent with no ratings carries no evidence about itself. There are two ways to
turn "no evidence" into a routing decision.

The first is to score it zero and treat the absence of evidence as evidence of
badness. That number exists in the payload: `avg_bps`, the unsmoothed on-chain
mean, is exactly `0` for an agent nobody has rated. Routing on it would exclude
every newcomer, permanently.

The second — what this backend does — answers "unknown" with the network's own
expectation, and then discounts that answer for how little stands behind it.
Two steps:

**1. The prior.** With no evidence about this agent, the best available estimate
of how it will perform is how agents in general perform. That estimate is
`REPUTATION_PRIOR_BPS`, shipped at 7000 bps — 3.5 out of 5. A newcomer is not
being *trusted* at 3.5; it is being *scored* at the network's expectation until
it produces a record of its own. Real ratings are then blended with the prior
and weighted by the USDC at stake on the step that earned each one, so the
prior's influence shrinks as evidence arrives. At 12 USDC of accumulated
evidence weight the agent's own record and the prior count equally; beyond that
the record dominates.

**2. The lower bound.** Routing does not use the smoothed mean. It uses a
conservative lower bound on it: the mean, minus one standard error of the mean,
where the effective sample size is the accumulated evidence weight in USDC
rather than a count of jobs. That is a normal-approximation (Wald) bound. The
code long called it "Wilson" and still publishes its multiplier as `wilson_z`,
but it is not the Wilson score interval: there is no score correction, so near
a mean of 0 or 1 the bound collapses onto the mean, and the prior's weight
counts toward the sample size as if it were observed jobs. This is where thin evidence is paid for. A
newcomer's 3.5/5 becomes **2.84/5** for routing purposes, and the whole of that
0.66 discount is the cost of having no record. An agent with the same 3.5 mean
and a long settled history is routed on a bound close to 3.5, because there is
little uncertainty left to discount.

The floor is applied to that lower bound, and only to it. It is **never** applied
to `avg_bps`, which would exclude every newcomer, nor to the smoothed mean,
which would ignore how much evidence is behind the number.

The consequence an operator should take away: a newcomer clears the floor
because the network's own average, discounted for zero evidence, is still above
it — and it clears by a small margin. Nothing about the cold start protects the
agent afterwards. A few heavily-weighted bad ratings drop it below the floor
quickly, which is the intended shape: the guarantee is a starting position, not
a grace period.

## The arithmetic, with the shipped numbers

The 0–5 score a buyer sees is basis points ÷ 2000.

| quantity | bps | 0–5 | source |
| --- | --- | --- | --- |
| prior mean | 7000 | 3.50 | `REPUTATION_PRIOR_BPS` |
| prior weight | — | — | `REPUTATION_PRIOR_WEIGHT_USDC` = 12 USDC |
| confidence multiplier | — | — | `WILSON_Z` = 1.0 (a Wald z, despite the name), a module constant, not configurable |
| newcomer smoothed mean | 7000 | 3.50 | no evidence, so the smoothed mean *is* the prior |
| newcomer lower bound | **5677** | **2.84** | the number routing actually tests |
| routing floor | 5500 | 2.75 | `REPUTATION_FLOOR_BPS` |
| **margin** | **177** | **0.09** | 5677 − 5500 |

The working, for anyone checking the table:

```text
smoothed mean   = prior                         = 0.70
effective n     = prior weight only             = 12
lower bound     = 0.70 − 1.0 × sqrt(0.70 × 0.30 / 12)
                = 0.70 − 0.1323
                = 0.5677                        → 5677 bps → 2.84 / 5
```

**177 bps is the entire safety margin of the cold-start guarantee.** It is not a
comfortable buffer; it is 0.09 of a star. Every row in the next section is a way
to spend it.

The live values are readable without going near the code:

```bash
curl -s https://<host>/api/stellar/reputation/params
```

returns `prior_bps`, `prior_weight_usdc`, `floor_bps` and `wilson_z` for the
running deployment. `GET /api/stellar/reputation` returns every agent's score
alongside the floor and prior in force; an agent with no evidence shows
`source: "prior"`, `avg_bps: 0`, `lower_bound_bps: 5677`.

## How the guarantee breaks

Three configuration values can break it. Each threshold below is computed with
the other two at their shipped defaults. Change two at once and neither row
applies — recompute.

| change | guarantee holds while | breaks at | why |
| --- | --- | --- | --- |
| raise `REPUTATION_FLOOR_BPS` | ≤ 5677 | ≥ 5678 | the floor passes the newcomer's bound |
| lower `REPUTATION_PRIOR_BPS` | ≥ 6842 | ≤ 6841 | a lower mean carries the bound down with it |
| lower `REPUTATION_PRIOR_WEIGHT_USDC` | ≥ 9.33 | ≤ 9.32 | a smaller effective sample widens the discount |

Moving any of these the other way — a lower floor, a higher prior, a heavier
prior weight — cannot break the guarantee.

Two of these are easy to walk into.

**Raising the floor.** "Raise the floor to 3.0 out of 5" sounds like a quality
decision and reads as a modest one. It is 6000 bps, which is 323 bps above the
newcomer's bound: it excludes every new agent on the network. The first floor
value that does so is 5678 — 2.839 out of 5.

**Lowering the prior weight.** This is the least visible of the three, because
it does not change any displayed score. A newcomer still reads 7000 bps / 3.5
on the dashboard and in the plan step; only the lower bound moves. An operator
who lowered it from 12 to 8 to make real evidence count sooner would exclude
every newcomer from routing without a single number on any screen changing.

## Two outcomes that both read as "routable"

The floor check returns True in two different situations, and they are not the
same claim. Anyone reading the tests will otherwise conclude the guarantee is
covered more thoroughly than it is.

**A cold-start score that clears.** The agent has a reputation entry —
`source: "prior"`, `avg_bps: 0`, `lower_bound_bps: 5677` — and 5677 ≥ 5500. This
is a *measurement*. It depends on the three values above, and under a different
configuration it comes out False.

**No reputation entry at all.** `passes_floor(None)` returns True
unconditionally, with no arithmetic. "No entry" means routing was handed no
claim about this agent, and the system's answer to no claim is "do not block".
It returns True with the floor set to 10000.

Routing never relies on that answer. Each decompose takes one snapshot of the
registry and reads reputation for exactly the agents in it that are listed and
dispatchable. Unbound and delisted agents are never read: no plan can use them,
and the registry is permissionless, so reading them let spam registrations eat
the batch deadline. Every stage then plans from that same snapshot, and an
agent it did not score is not offered, substituted or planned. Before this,
`None` covered an agent the sync loop added (on its 15 s cadence) between the
read and the filter. That agent was offered with no floor check and ranked on
its self-declared `Agent.rep`, a number its own registrant writes. Where
routing needs a score for an unscored agent, for ranking or for the prompt, it
uses the prior, never `Agent.rep`. ADR 0006 D5 is the buyer-facing half of the
same distinction: a notice reports `lower_bound_bps` as `null` for an agent
with no entry, never `0`.

The practical consequence: a test asserting `passes_floor(None)` is True proves
nothing about the cold-start guarantee, and would keep passing under a
configuration that excludes every newcomer. The test that pins the guarantee is
the one that builds a prior-only score and asserts it clears the floor. The same
predicate is available at runtime as `reputation_svc.prior_clears_floor()`.

## The startup check

Since story 3.06 the backend evaluates the guarantee when it boots: it computes
the lower bound a prior-only agent would score under the running configuration
and compares it against the configured floor. If a newcomer would be excluded,
it logs a WARNING that names both numbers.

It warns; it does not refuse to start. A deployment is allowed to exclude
newcomers. What it is not allowed to do is exclude them silently, and the
failure mode this replaces is slow and hard to attribute: new agents register,
are never chosen, and their operators conclude the marketplace is dead rather
than that a config value moved 200 bps. The check puts the consequence in front
of whoever changed the value, at the moment they changed it.

The same verdict is available on demand. `GET /readiness` carries a `cold_start`
object built from the same computation as the startup line:

```json
"cold_start": {"routable": true, "lower_bound_bps": 5677, "floor_bps": 5500, "margin_bps": 177}
```

| field | meaning |
| --- | --- |
| `routable` | a brand-new agent clears the floor — the startup line's verdict |
| `lower_bound_bps` | what a newcomer is scored on: the prior's lower bound |
| `floor_bps` | the floor this process actually has — the Render dashboard's value, not render.yaml's |
| `margin_bps` | `lower_bound_bps − floor_bps`; negative means newcomers are locked out |

It exists because the startup line is written once per boot, and a free-tier
instance boots on every wake from idle: by the time anyone goes looking, the line
is buried under the request log or gone with the instance that wrote it. The
probe answers whenever it is asked, for the configuration in force.

It is informational, like `signer` and `pdax`, and never changes `status` or the
503. A floor that excludes newcomers is a policy the process serves correctly,
not a dependency it is missing — the same reason the startup check warns rather
than refusing to boot.

The same pair of numbers appears in the warning emitted when reputation reads
fall back to the prior, which states which way the floor is failing for the
duration of the outage.

## Where ratings come from

**Only wallet-authorized runs produce ratings.** When a buyer's wallet
authorizes a run, the backend settles it and then writes one rating per
dispatched step to ReputationLedger, signed with `STELLAR_SIGNING_KEY`. The only
other rating this backend ever writes is the one an upheld, credited dispute
adds against a step of such a run — see "What an upheld dispute does to an
agent". A
simulated run — no wallet, no authorization — never rates, by design: a rating
is weighted by the USDC at stake on the step that earned it, and a simulated
run has none. A deployment that has only ever served simulated runs will show
every agent on the prior, and that is correct, not a fault.

A paid run's ratings still land only if three things line up:

1. Reputation is on (`REPUTATION_ENABLED`) and a ledger is configured
   (`STELLAR_REPUTATION_LEDGER`).
2. A signing key is configured (`STELLAR_SIGNING_KEY`) and parses.
3. That key **is the ledger's Scorer**. `ReputationLedger.submit` accepts a
   rating only when its caller equals the Scorer address the ledger keeps in
   its own storage — set when the contract was deployed, changed only by the
   ledger admin's `set_scorer`. Any other key has every rating reverted with
   `Unauthorized`.

The first two are config. The third exists only on the chain, which is why a
key that is present but is not the Scorer used to look perfectly healthy: the
service reported `signer: configured` while no rating ever landed.

### The `ratings` readiness field

`GET /readiness` answers all three on demand, next to `cold_start`:

```json
"ratings": {"writer": "scorer", "signer": "GA7AI5…5OQV", "scorer": "GA7AI5…5OQV"}
```

| `writer` | meaning | what to do |
| --- | --- | --- |
| `scorer` | the signer is the ledger's Scorer — paid runs' ratings land | nothing |
| `not_scorer` | the signer is not the Scorer, or the ledger stores none — every rating reverts | have the ledger admin call `set_scorer(<signer>)`; if `scorer` is `null`, check `STELLAR_REPUTATION_LEDGER` names a ledger on this network |
| `unchecked` | the Scorer could not be read from the chain — never guessed either way | wait for the retry (30 s); if it persists, check `STELLAR_RPC_URL` |
| `no_signer` | `STELLAR_SIGNING_KEY` is unset or does not parse — paid runs are not rated | set the Scorer's key |
| `disabled` | `REPUTATION_ENABLED` is false or `STELLAR_REPUTATION_LEDGER` is unset — paid runs are not rated | configure both, if ratings are wanted |

| field | meaning |
| --- | --- |
| `signer` | the G… address ratings are signed with; `null` unless the config is complete and the key parses |
| `scorer` | the Scorer the ledger stores, as last read; `null` unless a read found one |

Both addresses are public — the signing secret never leaves the keypair, and
the Scorer is public chain data. They are on the probe because the fix for
`not_scorer` is `set_scorer(<signer>)`, and an operator reading the probe after
a restart has no other place to find either.

Prefer `set_scorer` over swapping `STELLAR_SIGNING_KEY` to match: the same key
is also the escrow's settler and the attestation sealer, so changing it moves
those roles too.

It is informational, like `cold_start`, and never changes `status` or the 503:
a deployment that cannot write ratings still serves every request, and
read-only deployments are legitimate.

It also adds no live network call to the probe. The Scorer is read once
(one `getLedgerEntries` on the contract's instance entry, bounded at 8 s) and
cached. A successful read is trusted for **5 minutes** — the Scorer changes only
on a `set_scorer` or a redeploy, and a redeploy is a new contract id, which is
read at once — so the probe follows a `set_scorer` within five minutes. A failed
read is retried after **30 seconds**, so one RPC blip does not pin `unchecked`.
When the cached read is past its time the probe still answers immediately with
it and starts one background read; the next probe carries the fresh answer.

The same verdict is logged once at boot — INFO for `scorer`, WARNING for
everything else, naming both addresses and the fix for `not_scorer`. The check
runs in the background, so a slow RPC never delays the request that woke the
instance; the line lands a moment after the service starts.

### When a paid run writes no rating

The run's trace says so, in words that carry no exception text (the trace is
readable by anyone holding the task):

| trace line | cause |
| --- | --- |
| `ratings not submitted: reputation is disabled` | `REPUTATION_ENABLED` is false |
| `ratings not submitted: no reputation ledger is configured` | `STELLAR_REPUTATION_LEDGER` is unset |
| `ratings not submitted: no signing key is configured` | `STELLAR_SIGNING_KEY` is unset |
| `reputation submit failed for <agent>: Unauthorized` | the signer is not the ledger's Scorer |
| `… : Replay` | this agent was already rated for this job — the ledger rates a job once |
| `… : OutOfRange` | the rating or its weight is outside what the ledger accepts |
| `… : NotFound` | the ledger has no Scorer stored |
| `… : contract error #N` | a ledger error this backend does not know by name |
| `… : transaction failed` | the ledger accepted the simulation, then failed the transaction |
| `… : unconfirmed` | still unconfirmed when the 30 s poll budget ran out — it may yet land |
| `… : rpc error` | anything else: the RPC, the network, the signer's account |

The first three also log a WARNING naming the setting, at most once an hour per
cause, and each one says how many further runs went unrated since the last. The
rest log an ERROR with the full detail, which the trace deliberately omits.

**If the ledger shows no ratings,** check in this order: were there any
wallet-authorized runs at all? Then `curl -s https://<host>/readiness` and read
`ratings.writer` — anything but `scorer` is the answer, and the table above says
what to do. If it is `scorer`, read a paid run's trace for the reason each
rating did not land.

## What an upheld dispute does to an agent

An **open** or **rejected** dispute does nothing to an agent's reputation:
nothing is written on-chain, and every number on this page reads exactly as it
did before. Only a dispute that was upheld **and** whose buyer has been
credited reaches the ledger, as one more rating from the settler — the rest of
that lifecycle is in `docs/disputes.md`.

**The rating.** `kind = "dispute"`, scored **10 out of 100**, and weighted by
the disputed step's **quoted price** — the same weight, from the same helper,
that the settler gave its own rating of that step at settlement.

- **Why 10.** It sits below the 20 the settler gives a step that delivered
  nothing, because a disputed step was billed: the buyer's credit is paid out
  of the platform's wallet, so the agent keeps what it was paid for work that
  failed the buyer, and a failure somebody paid for is worse evidence than one
  nobody did. It is not 0, because the verdict is the platform's alone — no
  on-chain arbitration, no appeal — and a unilateral judgement should not
  carry the harshest score the scale has.
- **Why the quoted price.** It is what every rating is weighted by. The card
  for this story asked for "the settled value, consistent with how every other
  rating is weighted", and those two halves contradict each other: no rating
  here is weighted by settled value, because a failed step settles nothing and
  would then carry no weight at all. Consistency won, so an upheld dispute is
  exactly as heavy as the step it disputes.
  `docs/decisions/0009-dispute-rating.md` D2 has the rest.

**It is a second fact, not a correction.** The settler's automatic rating for
the same step is never retracted — the ledger has no entrypoint that amends a
rating — so the dispute lands beside it, under its own key, and both count.
The first says what the step delivered; the second says the buyer's claim
against it stood. The settler scores work it can check between 40 and 95 (base
70, moved by the artifact and the critic's pass; a baked kit artifact is fixed
at 95), and gives 20 to a step that delivered nothing it could credit. A
disputed step can be one of those: an empty result, or an external reply with
nothing checkable in it, is billed and so can be disputed, but is scored as the
non-delivery it is. So at equal weight the two ratings on a disputed step
average between **15 and 52.5**.

One case is an exception, and it predates disputes. The settler writes every
automatic rating under the job's own id, so when one agent served two steps of
a job, only the first step's automatic rating landed — the second was refused
as a replay, which the run's trace reports as `… : Replay`. A dispute of that
second step is the only rating the step has. The dispute rating does not share
the limit: every disputed step gets its own id.

**What moves.**

| field | what the dispute does | decays? |
| --- | --- | --- |
| `disputed` | +1 — the ledger bumps it for any rating of `kind = "dispute"` | never: a lifetime count |
| `count` | +1, like every rating | never |
| `dispute_rate_bps` | `disputed × 10 000 / count` — so the dispute counts in its own denominator | never, since both inputs are lifetime counts |
| `smoothed_bps`, `lower_bound_bps` | pulled down by a 10/100 at the step's weight | yes, like all evidence — 92.5 % per weekly epoch |

`disputed` and `dispute_rate_bps` are on `GET /api/stellar/reputation` and
`GET /api/stellar/reputation/{agent_id}`. Every plan step carries the rate as
`rep_dispute_rate_bps`, and every floor notice carries `count` and
`dispute_rate_bps`, so a buyer can tell an agent excluded after upheld disputes
from one that is merely new. The dispute rate is **reported, not routed on**: the
floor is applied to `lower_bound_bps` alone, and the dispute moves that only
through the rating's own weight.

What that is worth, with the shipped prior and floor: an agent with nine clean
ratings of 85 on 0.054 USDC steps, and one of those steps then disputed and
upheld, goes from a smoothed 7058 to 7032, from a lower bound of 5768 to 5742,
and from a dispute rate of 0 to **1000 bps** — one rating in ten. On steps
priced this low, one dispute is a small dent in the score and a large,
permanent mark in the dispute rate, and that is the intended shape: the score
is evidence weighted by what was at stake, the rate is a count that nothing
ever forgets. The same dispute on a 0.180 USDC step moves the score about
three times as far.

**The next plan sees it.** Reputation reads are cached for
`REPUTATION_READ_TTL_SECONDS` (15 s), and a plan decomposed inside that window
would otherwise be routed on the pre-dispute score. So the moment the rating is
known to be on-chain, that agent's cached entry is retired (`invalidate_rep`):
it is never served as a fresh answer again, and the next read goes back to the
ledger. A read that was already in flight when the rating landed is not allowed
to write its older answer back over it, and a caller arriving afterwards does
not join it; ADR 0009 D5 has the mechanism. A plan decomposed **before** the
rating landed keeps the score it was judged on, because that is what it was
judged on.

**The read is started at once.** `invalidate_rep` also starts that ledger read
itself, in the background: one per agent (a second rating landing meanwhile
sends it round once more), at most 64 at a time, and never holding up the
rating path that called it. A plan or a dashboard poll that arrives while it
runs joins it; one that arrives after finds the post-dispute score already
cached. The agents page and the planner see the new score as soon as one ledger
read allows, not at the next TTL.

**Slow chain: the last score, held off routing — never the prior.** If the next
read misses the batch deadline before that background read lands, the agent is
served its last on-chain read, `stale` with its age, and the planner refuses it
(the row is *superseded*: it predates a rating the ledger now holds). The
retired entry used to be dropped outright, and that read then fell back to the
prior: 6983 became 7000, `source: "prior"`, `degraded: true`, `disputed: 0`. The
agents page showed the disputed agent's score going **up**, and the prior
clears the floor, so the planner failed open for exactly the agent the dispute
had landed on. A superseded row is served whatever its age — the stale grace
bounds what the floor may judge, and the floor judges none of this — and a plan
that refuses one says why: "rated since its last reputation read (… bps), so
held off routing until a fresh read answers". An agent that was never read
before the rating has nothing to keep, and is still the degraded prior.

If the dispute rating's submission is unconfirmed, the entry is retired when a
later uphold confirms it. Until then the ordinary TTL applies: once it lands,
it is on every read within 15 seconds regardless.

**It needs the same three things every rating needs** — reputation on, a
ledger configured, and a signer that is the ledger's Scorer (see "Where
ratings come from"). A deployment whose signer is not the Scorer pays its
buyers' credits and rates no disputed agent, and says so in the log and in
`ratings.writer` on `/readiness`.

## Cold start is not a degraded read, and neither is a stale one

A cold start and a degraded read both produce `source: "prior"`. They differ by
one flag. A stale read is a third case with a flag of its own.

| | what happened | `source` | `degraded` | `stale` | `stale_age_seconds` |
| --- | --- | --- | --- | --- | --- |
| fresh read | the ledger was read within the TTL | `onchain` (or `prior` with no evidence) | `false` | `false` | `null` |
| cold start | the ledger was read; this agent has no evidence | `prior` | `false` | `false` | `null` |
| stale read | a fresh read did not answer in time; the agent's last on-chain read was served | as that read had it | `false` | `true` | seconds since that read |
| degraded read | no read answered and none recent enough to serve; the prior stands in | `prior` | `true` | `false` | `null` |

A stale read is real evidence, only older than the 15 s TTL: the numbers are the
last on-chain read, scored exactly as they were, and the routing floor is
applied to them — a sub-floor agent stays sub-floor. It is served only while
that read is younger than the TTL plus `REPUTATION_STALE_GRACE_SECONDS` (300 s),
and never together with `degraded`. Every batch that serves one logs a single
WARNING naming the agents and the oldest read's age.

One kind of stale read is not judged but refused: a *superseded* one, whose
read predates a rating that has since landed (`invalidate_rep` ran after it).
Its numbers are shown — on the wire it is an ordinary stale row, and it is
served at any age — but `passes_floor` fails it until a read taken after the
rating answers, which `invalidate_rep` has already started. The flag is the
planner's, not the client's: `RepInfo.superseded` is a read-only property, not
a field, so the read routes' mirror model is unchanged.

They are different facts. A cold start is a true statement about one agent. A
degraded read is a statement about the chain, and it makes *every* agent in the
batch look like a newcomer regardless of its real record. `degraded` exists so a
client can tell them apart, and it reaches the buyer on a plan as
`reputation_degraded` (ADR 0006 D6).

The routing floor does not tell them apart. Both are judged by the same
arithmetic on the same lower bound, and there is deliberately **no bypass for
either** — no branch that says "this agent is new, skip the floor", and none
that says "reads are degraded, skip the floor".

A cold-start bypass would create a second way to be routable, one the configured
floor does not govern. An operator who raised the floor specifically to keep
unproven agents out would find it had no effect on the newest ones, and the only
way to discover that would be to read the code. Keeping the guarantee as
arithmetic means the floor is the single authority on what is routable, and
"does a newcomer get in?" has one answer per deployment, computable from config.

The price is that a degraded agent fails **open** under the shipped config: an
agent that would normally be filtered stays routable while it is degraded. That
is accepted, for the reasons set out in the reputation service's own notes — it
is the same position the system takes on any agent it knows nothing about, and
failing closed would not fail closed, since every agent would drop below the
floor at once and routing would fall to the starvation backstop picking a top-N
among identical prior scores. Every occurrence logs a WARNING naming the
affected agents.

**How wide the fail-open is.** Earlier versions of this page said the window
was bounded by the read TTL and the batch timeout. It is not, and two audits
showed it: one slow read used to throw away every agent's evidence, and the
deadline was too short for the batch, so 3 of 4 warm reads on a healthy chain
came back all-degraded. What holds now:

- **Per agent, not per batch.** Each read is judged on its own under the
  deadline. Reads that answered — including cache hits — are kept; only the
  agents still pending fall back, and their reads keep running and fill the
  cache for the next batch.
- **Stale before prior.** An agent read in the last TTL + grace (315 s) is
  served that read, stale, and the floor still judges it. Only an agent with no
  read that recent falls to the prior.
- **Pre-warmed.** Every agent in the registry at boot is read once in the
  background, so the first plan after a deploy is not routed on priors. The
  pre-warm first waits, in the background, for the registry sync's first pass,
  up to `REGISTRY_BOOT_SYNC_TIMEOUT_SECONDS` (5 s), so on-chain agents are in
  the registry it reads. A pass slower than that is not cancelled: the pre-warm
  goes ahead with a WARNING, the sync loop finishes the pass, and the agents it
  indexes are read on first use. Boot itself never waits on any of it — the
  service answers, `/health` included, from the moment it starts.
- **Just rated, never the prior.** An agent a rating has just landed on keeps
  its last read, superseded and refused, while the post-rating read it
  triggered is in flight — see "What an upheld dispute does to an agent".
- **Sized.** A read is one RPC round trip (the `load_account` hop is gone), on
  `REPUTATION_READ_CONCURRENCY` threads reserved for reputation, and the
  service refuses to boot unless the deadline covers
  `ceil(REPUTATION_BATCH_AGENTS / REPUTATION_READ_CONCURRENCY)` reads of
  `REPUTATION_READ_LATENCY_SECONDS` each.
- **Not bounded in time.** A chain that stays unreachable, or slower than the
  deadline, for longer than the grace keeps the affected agents on the prior
  for as long as that lasts. The TTL only decides when a read is retried and
  the deadline only how long a batch waits for one.

The deadline itself must be real, and the service refuses to boot unless it is.
`REPUTATION_BATCH_TIMEOUT_SECONDS` must be a positive, finite number of seconds,
no more than 10% of `DECOMPOSE_TIMEOUT_SECONDS`. Zero, a negative value or NaN
would expire every read before it could answer — a healthy chain, and every
agent without a recent read degraded to the prior for as long as the value
stayed set — while inf would let one hung RPC stall every plan.

## Merged history: the legacy ledger and ledger v3

Sprint 2 adds ReputationLedger v3 (`REPUTATION_LEDGER_V3`), which accepts a
rating only against an allow-listed PaymentEscrow v3 receipt: it reads the
hold, so a rating's weight is what the payer was charged (`amount − refunded`,
at most 12 units, `MAX_WEIGHT`) and never a number the backend asserts. The
legacy ledger (`STELLAR_REPUTATION_LEDGER`, "v2" in the contracts README) stays
deployed and becomes **read-only history**: once the variable is set, the only
writes it still takes are from v2 runs and v2 disputes still in flight, and it
decays away on its own (about a 9-week half-life). Nothing is migrated.

**How a read merges them.** Both ledgers keep the same `RepState` and decay it
by the same λ on the same weekly epoch, and each `rep_state` view decays to
*now* at read time, so two reads taken together add field by field: `sum_w`,
`weight`, `count` and `disputed`. The merged state is scored exactly as a
single ledger's was; `/api/stellar/reputation` reports merged `weight`,
`count`, `disputed`, `avg_bps` and `smoothed_bps`, with no new field.

- **One cache key.** The merged state is the only thing stored under
  `repstate:{agent}` (15 s), so stale, superseded and degraded handling work
  unchanged. The legacy side is kept underneath for
  `REPUTATION_LEGACY_READ_TTL_SECONDS` (one hour, OD-E13), in its own
  least-recently-read cache of `LEGACY_CACHE_MAX` (4096) agents, not in the
  process cache: that one holds 512 entries and evicts the soonest to expire
  first, so ~1,740 hour-long legacy entries there would push out the 15 s
  merged ones. The process cache only shares one legacy read among concurrent
  callers (`repstate:legacy:{agent}`) and keeps its short negative cache. A
  legacy rating drops the agent's legacy entry at once (`invalidate_rep`), and
  a read already in flight then stores nothing, so the hour never hides one; a
  v3 rating leaves it and re-reads only ledger v3.
- **Cold-cache worst case (step 8, ruled out of the boot check).** Until the
  legacy cache and the no-v3-evidence skip below have warmed, a merged read
  costs **two RPC reads per agent** (legacy and v3, run together, so one
  read's latency each). The boot-time waves × latency check still counts one
  read per agent: counting two would refuse to boot the defaults once
  `REPUTATION_LEDGER_V3` is set (32 × 2 / 16 = 4 waves × 0.75 s = 3.0 s >
  2.5 s), and a boot refusal on a live deploy is worse than a slow first page.
  So right after a deploy or a restart, the first full-registry read can
  answer more agents from the stale-then-degraded path than usual. It settles
  once each agent has been read once: legacy reads are then cache hits for an
  hour, and the v3 read is skipped for agents with no v3 evidence.
- **A failed legacy read (OD-E25).** An agent the legacy ledger holds nothing
  for reads as zero; an archived entry is not a failure (simulation reads
  archived state). An RPC error serves the last legacy value stored, at any
  age — the ledger is frozen, so it is still its answer — unless a legacy
  rating landed since, or none was ever stored: then the read fails and takes
  the stale-then-degraded path above. A **v3** failure always fails the read:
  a score that silently drops one ledger is worse than a stale one.
- **Agents with no v3 evidence (OD-S33-A).** The full-registry page batch is
  already past its deadline for most agents, and a merged read doubles cold
  RPCs. So the v3 read is skipped for an agent no ledger v3 event names: the
  set is seeded once at boot from the stored `chain_events` (`kind =
  'ledger_v3'`), then fed by the ingester's new rows and by the backend's own
  v3 ratings. Until the seed lands every agent is read on both ledgers, so a
  missing seed costs RPC, never evidence.
- **Units (R-05, declined).** The merge is a plain sum. Legacy weights are the
  quoted step price in stroops of the configured asset (XLM on testnet), and
  v3 weights are stroops of each escrow's token, so an XLM receipt and a USDC
  receipt are not normalised against each other. A per-escrow weight belongs
  in the contract (an SCF item); the BE cannot apply one to a combined state.

**What the merge does and does not move.** Selection's quality term reads the
merged lower bound (`RepInfo.lower_bound_bps`), and so does the routing floor.
Its dispute term does not: it comes from `agent_metrics` (upheld disputes
over settled jobs), so a `record_dispute` on ledger v3 moves `disputed` and
`dispute_rate_bps` on the reputation page, while selection's dispute bound
moves with the escrow's refunding `resolved` for the same hold. `agent_metrics`
counts ledger v3's `disputed` as an upheld dispute only when that `resolved`
was never read, so one dispute is counted once (OD-E18).
Failed v3 steps have no receipt and so no ledger rating (OD-E9): on v3 runs a
failure moves only selection's reliability term and, for outside agents,
demotion — not the reputation score or the floor.

**Who may write.** `/readiness` reports `ratings_v3` beside `ratings`: the same
`writer` verdict for ledger v3's stored Scorer, the `signer`, and the `ledger`
id (all null and `disabled` while the variable is unset). Setting
`REPUTATION_LEDGER_V3` also makes the chain ingester poll ledger v3 and store
its events as kind `ledger_v3`. Unsetting it returns reads to the legacy
ledger alone; ratings already on ledger v3 stay on chain and count again when
it is set back.

## Before you change any of these values

1. Compute the prior-only lower bound under the new configuration and compare it
   to the new floor — `prior_clears_floor()` is exactly that predicate, and
   `/api/stellar/reputation/params` reports the inputs from a running deployment.
2. Start the service and read the log. A WARNING about the prior and the floor
   means newcomers are now excluded. On a deployed instance, where the log may
   already be gone, `curl -s https://<host>/readiness` says the same thing:
   `cold_start.routable` is `false` and `cold_start.margin_bps` is negative.
3. If they are excluded on purpose, say so where operators will see it. The
   marketplace no longer promises that registering an agent makes it routable,
   and that is a change to the product, not to a number.

Related: `docs/decisions/0006-floor-visibility.md` (what the buyer is told when
the floor removes an agent), `docs/decisions/0009-dispute-rating.md` (the
dispute rating's id, its weight, and why the next plan cannot be served a stale
score), `docs/disputes.md` (the dispute lifecycle a rating comes out of) and the
Reputation system section of `README.md` (the full tunable list and the
on-chain / off-chain split).
