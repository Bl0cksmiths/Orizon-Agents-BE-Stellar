"""Off-chain endpoint binding — challenge, authority, and proof (ADR 0003).

Binding an operator URL to an on-chain agent id must cost nothing but a
signature from the wallet that owns the agent — no password, email, or API key
(SOW Deliverable 1's whole premise). The flow:

  1. issue_challenge(agent_id, endpoint_url) -> (nonce, expires_at). A random,
     short-lived value stored against the PAIR, and returned as-is while it is
     still live so a re-issue cannot cancel a bind already in progress.
  2. The operator signs binding_message(agent_id, endpoint_url, nonce) with the
     secret key of the agent's on-chain owner — e.g. via StellarWalletsKit
     signMessage — and base64-encodes the signature.
  3. resolve_owner(agent_id) reads that owner from the LIVE AgentRegistry, and
     verify_challenge(agent_id, endpoint_url, owner, signature_b64) checks the
     signature against it, consuming the nonce only on success. The caller then
     records the (agent_id -> endpoint_url) binding.

UNBINDING runs the same three steps against the same machinery — one table, one
eviction policy, one nonce lifecycle, one signature verifier — differing only in
the key it occupies (`UNBIND_SUBJECT` instead of the endpoint) and the message it
requires (`unbinding_message`, domain-separated from the bind one so neither
signature can be replayed as the other). That reuse is the point: a second way
to prove ownership of an agent is a second way to get ownership wrong.

DISPUTING a settled step (story 4.02, ADR 0002) is the third purpose, and the
first whose signer is not an agent owner: the buyer proves themselves with a
wallet signature over `dispute_message(job_id_hex, step_index, nonce)`, checked
against the payer the SETTLEMENT RECORD names. It occupies the key
(job_id_hex, `dispute_subject(step)`) in the same table, with the same TTL, the
same eviction policy and the same single-use consumption — `app/services/
dispute_svc.py` holds the rules about when a dispute is allowed, and this module
holds only the proof that it is the buyer asking. The in-memory task token would
have been the easy credential and is the wrong one: it dies with the process,
while the window it would be guarding is 24 h and has to survive a restart.

What 1.06 left to "Epic 2" is now here: the owner is confirmed against the live
registry (`resolve_owner`), and the bind API endpoint calls into this module.
Three things about it are load-bearing rather than incidental:

  - The SIGNED MESSAGE COVERS THE ENDPOINT, not just the nonce. The prototype
    signed the nonce alone, so a signature captured inside its five-minute
    window could be replayed to bind a different url (D3). The unbind message
    deliberately does not — `unbinding_message` says why at length.
  - The OWNER READ FAILS CLOSED, inverting this repo's usual convention,
    because here the read is the authorization and nothing downstream re-checks
    it (D2). See `resolve_owner` for the full reasoning.
  - The NONCE TABLE IS BOUNDED. Every challenge route is public and
    unauthenticated by design, and the key is caller-supplied, so an unbounded
    table is memory exhaustion on a free instance.

The table is still process-local, so a proof in progress does not survive a
restart. What it authorises does: a BINDING is `binding_store`'s job, and a
dispute WINDOW is `dispute_store`'s. A caller who was mid-signature simply asks
for a new challenge.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable

from stellar_sdk import Keypair

from ..config import settings
from ..stellar import cache as rcache
from ..stellar import client as sc

logger = logging.getLogger(__name__)

CHALLENGE_TTL_SECONDS = 300

# Domain separator and format version for the signed message. Domain-separated
# so an Orizon binding signature can never also be a valid signature for another
# protocol, and versioned so the format can move without a v1 signature silently
# still being accepted — a v1 signature simply stops verifying under a v2
# message.
BINDING_MESSAGE_PREFIX = "orizon-bind:v1"

# The same idea for the other direction. A SEPARATE domain, not a flag inside
# the bind message, and that is the single most load-bearing decision in the
# unbind flow: a captured bind signature must not be usable as an unbind, and a
# captured unbind signature must not be usable as a bind. Two distinct prefixes
# make the two messages different byte strings, so an ed25519 signature over one
# simply does not verify against the other — the property is enforced by the
# maths, not by a check somebody could forget to write.
UNBINDING_MESSAGE_PREFIX = "orizon-unbind:v1"

# The second half of the challenge key for an UNBIND, where a bind uses the
# endpoint URL. The table is keyed by (agent_id, subject) so the two flows share
# one bounded store, one eviction policy and one nonce lifecycle, while living
# in key spaces that cannot overlap: this value is not a URL — it has no scheme
# `endpoint_policy` accepts — and every endpoint that reaches `issue_challenge`
# has already passed `validate_endpoint_url`. tests/test_unbind_challenge.py
# asserts that rather than leaving it as a claim.
#
# Keying an unbind by the agent id alone would be the obvious worry, since that
# is exactly what ADR 0003 rejected for binds: any anonymous caller could ask
# for a challenge and destroy the honest owner's outstanding nonce. It is safe
# here for a reason that arrived later — `issue_challenge` returns a LIVE
# challenge as-is instead of replacing it — so a flood of anonymous requests for
# the same agent all get handed the same nonce they cannot sign. There is also
# nothing to disambiguate: an unbind has exactly one meaning per agent.
UNBIND_SUBJECT = UNBINDING_MESSAGE_PREFIX

# The THIRD purpose, and the first whose signer is not an agent owner: the buyer
# disputing a step of a workflow they paid for (story 4.02, ADR 0002). The payer
# proves themselves with a wallet signature for the same reason the operator
# does — it is the only credential this service can check without holding an
# account for them — and, specifically here, because the alternative (the
# in-memory task token) dies with the process, while the dispute window it would
# be guarding is measured in hours and must survive a restart.
#
# A separate domain again, for `UNBINDING_MESSAGE_PREFIX`'s reasons applied to a
# third pair: a captured bind or unbind signature must not open a dispute, and a
# captured dispute signature must not bind or revoke anything. Three distinct
# prefixes make three different byte strings, so the separation is ed25519's to
# enforce rather than a check a later change could forget.
DISPUTE_MESSAGE_PREFIX = "orizon-dispute:v1"

# The FOURTH purpose (D-067): the payer proving who they are in order to READ
# the free text on their own disputes — their reason, and the platform's reason
# for rejecting it — from a tab that never held the task's read token. Same
# signer as a dispute (the settlement's payer), same wallet `signMessage` path,
# and deliberately a different domain, for the reasons above applied once more:
# a read signature must never open a dispute, and a dispute signature must
# never be spent as a read. `orizon-dispute-read:v1` and `orizon-dispute:v1`
# part company at their fifteenth character (`-` against `:`), so neither
# prefix is a prefix of the other and no message of one purpose is ever a
# message of the other.
#
# It is also the SUBJECT the read challenge occupies in the shared table, with
# the TASK id as its scope: one outstanding read challenge per settled task.
# Per task rather than per step or per dispute, because what it unlocks — every
# dispute on the task — is per task, and because a read is a thing to do again
# at will rather than a one-shot decision the key has to pin.
DISPUTE_READ_MESSAGE_PREFIX = "orizon-dispute-read:v1"
DISPUTE_READ_SUBJECT = DISPUTE_READ_MESSAGE_PREFIX

# The domain for the owner's proof that they asked for an admission probe
# (S2-10), and the SUBJECT that challenge occupies in the shared table, scoped
# by agent id: one outstanding probe challenge per agent. Its own prefix, so a
# bind, unbind or dispute signature can never run a probe and a probe
# signature can never bind, unbind or dispute anything.
ADMISSION_MESSAGE_PREFIX = "orizon-admission:v1"
ADMISSION_SUBJECT = ADMISSION_MESSAGE_PREFIX

# The domain for an owner's signed role-card manifest (S2-23). Not a challenge:
# no nonce and no row in the challenge table, because the manifest carries its
# own validity window and a replay of an older one is refused by its store.
# Its own prefix for the same reason as the others: a manifest signature can
# never bind, unbind, dispute or start a probe, and none of theirs can ever
# vouch for a manifest.
MANIFEST_MESSAGE_PREFIX = "orizon-manifest:v1"

# Retention budget for outstanding challenges, PER PURPOSE. The three public
# mint routes share one table but not one allowance, because a shared allowance
# is a shared weapon: any caller who could fill the table displaced whatever was
# in it, whoever it belonged to and whatever it was for.
#
# The bind budget is the one an attacker can spend at will. A bind key is
# (agent_id, endpoint_url) and the URL is caller-supplied and unbounded, so one
# real agent id — every one of them public in the marketplace — plus a few
# hundred URLs an attacker owns filled the whole table. The unbind and dispute
# key spaces cannot be inflated that way: an unbind is keyed by agent id alone
# and a dispute by a (job, step) the settlement store must already hold, and
# both routes refuse to mint for anything else. So bind gets the smallest share
# it can work in, and the two that cannot be conjured get the room.
#
# `dispute_read` (D-067) is the fourth budget and cannot be conjured either:
# its key is (task_id, DISPUTE_READ_SUBJECT) and the route mints only for a task
# the settlement store already holds, so a flood needs as many settled tasks as
# it wants slots. It gets its OWN allowance rather than a share of `dispute`'s,
# because reading must never cost a buyer the ability to dispute: with one
# budget between them, a flood of read challenges — or just a busy afternoon of
# payers re-opening receipts — would refuse the dispute mint inside a window
# that does not come back. 100, half the dispute budget, because a read is one
# key per task where a dispute is one per (job, step), and a refused read is
# retried in five minutes at no cost to anybody.
#
# It is ADDED to the total rather than carved out of the others, which puts the
# cap at 600 where it was 500. That is the defensible way round: bind's 150 was
# already the smallest share it could work in, and taking from unbind or
# dispute would shrink a purpose that cannot be conjured to pay for another
# that cannot be conjured either. The memory argument is about boundedness, not
# about the number: an entry is two short strings and a float, a few hundred
# bytes with the dict's overhead, so 600 of them is well under a megabyte on a
# 512 MB instance — and the bound is still a hard one.
#
# `admission` (S2-10) is the fifth, and ADDED for the same reason: its key is
# (agent_id, ADMISSION_SUBJECT), the route mints only for an agent the chain
# names an owner for, and a probe is rate limited to 6 a minute per client, so
# 100 is ample. The cap moves to 700.
CHALLENGE_BUDGETS: dict[str, int] = {
    "bind": 150,
    "unbind": 150,
    "dispute": 200,
    "dispute_read": 100,
    "admission": 100,
}

# Retention cap for outstanding challenges across all four purposes. Matches
# ramp_store._MAX_RAMPS in spirit, and for the same reason with sharper teeth: the
# challenge route is a PUBLIC, unauthenticated POST whose key is entirely
# caller-supplied, and the prototype's plain dict was swept only when a verify
# happened to hit that exact key — i.e. never, for keys an attacker never
# verifies. That is unbounded growth on a 512 MB free instance.
MAX_CHALLENGES = sum(CHALLENGE_BUDGETS.values())


class ChallengeBudgetExhausted(Exception):
    """No room to mint a challenge for this purpose, and nothing live to take.

    Raised INSTEAD of displacing somebody's outstanding nonce. The table used
    to fall back to evicting the oldest entry overall once nothing in it had
    expired, which meant a caller who filled it took a live challenge out of
    the hands of whoever held it — an operator mid-signature, or a buyer
    partway through signing a dispute inside a 24-hour window they cannot get
    back. Refusing the NEW mint moves that cost onto the caller asking for
    more, who can retry, and off the party who already has what they need.

    `purpose` is which budget is full, for the log and for the handler. It is
    one of CHALLENGE_BUDGETS' keys — never caller text.

    Carried up to `app/main.py`, which has the handler that turns it into the
    error envelope, so all three mint routes answer it identically without any
    of them importing this module's exceptions.
    """

    def __init__(self, purpose: str) -> None:
        self.purpose = purpose
        super().__init__(f"no challenge capacity for {purpose}")


# (agent_id, subject) -> (nonce_hex, expires_at), where `subject` is the endpoint
# URL for a bind and UNBIND_SUBJECT for an unbind. Keyed by the PAIR, not by the
# agent id alone: a bind challenge authorizes exactly one endpoint, and keying it
# by agent id let any anonymous caller destroy the honest owner's outstanding
# nonce simply by requesting a challenge for a URL they control.
_challenges: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()

# Purposes currently refusing new mints — flips the exhaustion log from WARNING
# (first) to DEBUG (consecutive), the registry_sync._failing discipline: a flood
# that keeps a budget full must be visible once without the warning itself
# becoming the flood. Cleared per purpose as soon as one admits a mint again.
_exhausted: set[str] = set()


def binding_message(agent_id: str, endpoint_url: str, nonce: str) -> str:
    """The exact UTF-8 string the agent's owner signs to prove a binding:

        orizon-bind:v1:{agent_id}:{endpoint_url}:{nonce}

    The endpoint is IN the signed bytes (ADR 0003 D3). The 1.06 prototype signed
    the nonce alone, so a signature captured inside its five-minute window could
    be replayed to bind a DIFFERENT url: the nonce proved "the owner signed
    something recently", never "the owner approved THIS endpoint".
    """
    return f"{BINDING_MESSAGE_PREFIX}:{agent_id}:{endpoint_url}:{nonce}"


def unbinding_message(agent_id: str, nonce: str) -> str:
    """The exact UTF-8 string the agent's owner signs to revoke a binding:

        orizon-unbind:v1:{agent_id}:{nonce}

    NO ENDPOINT, and that is deliberate rather than an omission. Three reasons,
    in order of weight:

      1. An unbind is unconditional. It revokes whatever is currently bound, so
         there is nothing for a URL to select between; including one would
         invite the reading that it does, and a caller who named the wrong URL
         would reasonably expect nothing to be revoked.
      2. The operator frequently cannot supply it. This flow exists for a host
         that has been compromised or decommissioned, and the only way to read a
         binding back without the operator API key is `GET /{id}/binding`, which
         discloses the HOST alone — never the path. Requiring the full URL would
         make revocation hardest in exactly the situation it is for.
      3. It would weaken the proof rather than strengthen it. The endpoint is in
         the BIND message because a bind signature authorizes one specific
         destination for the buyer's traffic, and a captured signature must not
         be reusable against a different one (ADR 0003 D3). A revocation
         authorizes no destination at all — the worst a "replayed" unbind can do
         is stop dispatch the owner had already asked to stop.

    What still pins the signature is the domain, the agent id, and the nonce:
    the message cannot be mistaken for another protocol's, cannot be moved to a
    different agent, and cannot be used twice.
    """
    return f"{UNBINDING_MESSAGE_PREFIX}:{agent_id}:{nonce}"


def dispute_message(job_id_hex: str, step_index: int, nonce: str) -> str:
    """The exact UTF-8 string the BUYER signs to open a dispute:

        orizon-dispute:v1:{job_id_hex}:{step_index}:{nonce}

    The STEP is in the signed bytes, on `binding_message`'s reasoning rather
    than `unbinding_message`'s: a dispute is not unconditional. It names one
    step of one settled workflow, and that step decides how much is credited
    (`SettlementStep.price_usdc`) and which agent the 4.04 rating lands on. A
    signature that named only the job could therefore be replayed against a
    different — more expensive, or differently owned — step of the same job,
    which is exactly the D3 replay the bind message exists to stop.

    The job id is the settled job's, as hex, so the message pins the workflow
    the dispute is about. It is not a secret: the settled job id is already
    public in the escrow's `charged` event. The secret is the nonce, and the
    authority is the signature over all of it.
    """
    return f"{DISPUTE_MESSAGE_PREFIX}:{job_id_hex}:{step_index}:{nonce}"


def dispute_subject(step_index: int) -> str:
    """The second half of the challenge key for a dispute of `step_index`.

    A bind occupies (agent_id, endpoint_url), an unbind (agent_id,
    UNBIND_SUBJECT), a dispute (job_id_hex, "orizon-dispute:v1:{step}"). All
    three live in the ONE bounded table, so what matters is that no two key
    spaces can overlap, and none of these can:

      - it is not a URL, so no bind challenge can be aimed at it — the value has
        no scheme `endpoint_policy` accepts, and every endpoint that reaches
        `issue_challenge` has already passed `validate_endpoint_url`;
      - it is not `UNBIND_SUBJECT`, which is a different domain prefix with
        nothing appended, so a dispute subject can never equal it;
      - it carries the step, so two disputes of the same job do not share a
        nonce and one cannot cancel the other. Per STEP rather than per job for
        the same reason a bind is keyed per endpoint: the challenge authorises
        exactly what the message names.

    `step_index` is an int, so nothing caller-shaped reaches the key text.
    """
    return f"{DISPUTE_MESSAGE_PREFIX}:{step_index}"


def issue_challenge(scope: str, subject: str, ttl_seconds: int = CHALLENGE_TTL_SECONDS) -> tuple[str, float]:
    """Mint and store a challenge for the (scope, subject) key.

    Deliberately neutral parameter names: this is the shared machinery every
    purpose goes through, and it now serves three. `scope` is the thing being
    proved about — the agent id for a bind or an unbind, the JOB id for a
    dispute — and `subject` is what within that scope the proof authorises: the
    endpoint url for a bind, `UNBIND_SUBJECT` for an unbind,
    `dispute_subject(step_index)` for a dispute. The wrappers keep the domain
    vocabulary; only the table and the lifecycle are generic.

    Returns (nonce, expires_at); the caller needs the expiry to tell the signer
    how long the challenge has left to be signed.

    Near-idempotent inside the window: a live, unexpired challenge for the same
    pair is returned AS IS, with whatever TTL it has left, rather than replaced.
    The route is public, so without this any anonymous caller could loop it and
    permanently grief the honest owner — every request minted a fresh nonce and
    invalidated the one the owner was in the middle of signing, so the owner's
    signature always arrived against a nonce that no longer existed. Re-issuing
    also cannot be used to extend a challenge's life past its original expiry.
    It is also what keeps the budget below from being spent by a flood aimed at
    a pair somebody already holds: that costs no slot at all.

    Bounded PER PURPOSE, sweep-on-insert, and NEVER at a live entry's expense
    — see `_make_room`. Raises `ChallengeBudgetExhausted` when the purpose's
    budget is full of challenges that are all still live.
    """
    key = (scope, subject)
    live = _challenges.get(key)
    if live is not None and live[1] > time.time():
        return live
    if key not in _challenges:
        _make_room(_purpose_of(subject))
    nonce = secrets.token_hex(16)
    expires_at = time.time() + ttl_seconds
    _challenges[key] = (nonce, expires_at)
    _challenges.move_to_end(key)  # a replacement is a fresh insert for eviction order
    return nonce, expires_at


def issue_unbind_challenge(agent_id: str, ttl_seconds: int = CHALLENGE_TTL_SECONDS) -> tuple[str, float]:
    """Mint and store a challenge authorizing an UNBIND of `agent_id`.

    A thin call into `issue_challenge` against the unbind key space rather than
    a second issuer, on purpose: a parallel path to prove ownership is a second
    path to get wrong, and everything that matters here — the bounded table, the
    sweep-on-insert eviction, the idempotency inside the window, the single-use
    nonce — is policy nobody should have to re-derive and keep in step.
    """
    return issue_challenge(agent_id, UNBIND_SUBJECT, ttl_seconds)


def issue_dispute_challenge(
    job_id_hex: str, step_index: int, ttl_seconds: int = CHALLENGE_TTL_SECONDS
) -> tuple[str, float]:
    """Mint and store a challenge authorizing a DISPUTE of one settled step.

    `issue_unbind_challenge`'s reasoning, a third time: one issuer, so the
    bounded table, the sweep-on-insert eviction, the idempotency inside the
    window and the single-use nonce are policy that exists once. A dispute
    inherits the lot, including the property that makes the public route safe —
    a live challenge is returned AS IS, so an anonymous flood hands everybody
    the same nonce they cannot sign instead of destroying the buyer's.

    The TTL is the shared five minutes, which is the time to SIGN, not the time
    to dispute: the 24 h dispute window is a separate promise stamped on the
    settlement record, and a buyer whose challenge expires simply asks for
    another while that window is open.
    """
    return issue_challenge(job_id_hex, dispute_subject(step_index), ttl_seconds)


def _purpose_of(subject: str) -> str:
    """Which budget a (scope, subject) key spends: bind, unbind, dispute or dispute_read.

    Read off the SUBJECT, because the subject is what the three key spaces are
    already separated by and `dispute_subject` documents why they cannot
    overlap: an unbind's subject is exactly UNBIND_SUBJECT, a dispute's is that
    prefix plus a step, and a bind's is an endpoint URL that has passed
    `validate_endpoint_url` and therefore has a scheme neither of the others
    can have. Derived rather than passed in, so no caller can name a budget
    that is not its own.
    """
    if subject == UNBIND_SUBJECT:
        return "unbind"
    # Exact equality, and before the bind fallback: an admission subject has no
    # URL scheme, so it would otherwise be counted against bind's budget.
    if subject == ADMISSION_SUBJECT:
        return "admission"
    # Exact equality, and asked BEFORE the dispute prefix. The two prefixes
    # cannot be confused (see DISPUTE_READ_MESSAGE_PREFIX), so the order is not
    # what keeps them apart — it is what keeps the next reader from having to
    # check that.
    if subject == DISPUTE_READ_SUBJECT:
        return "dispute_read"
    if subject.startswith(DISPUTE_MESSAGE_PREFIX):
        return "dispute"
    return "bind"


def _make_room(purpose: str) -> None:
    """Free a slot in `purpose`'s budget, or refuse the mint.

    Two steps, and there is no third. Sweep every EXPIRED challenge of this
    purpose — all of them, not one, because they are dead weight and the TTL is
    five minutes, so a budget under real load drains continuously and this
    almost always ends here. Then, if the budget is still full, every entry in
    it is live and belongs to somebody: raise, rather than take one.

    THE FALLBACK THAT USED TO BE HERE WAS THE BUG. It evicted the oldest entry
    overall once nothing had expired, which made a full table a way to cancel
    other people's outstanding nonces — across purposes, since the budget was
    shared. A few hundred anonymous bind-challenge mints, one public agent id
    and as many URLs as the attacker cared to invent, took a buyer's live
    dispute challenge out of the table and made their signed dispute come back
    `challenge_expired`. Inside a 24-hour window, repeatable for all of it.

    The refusal costs the caller who is asking for MORE, which is the right
    party: they can ask again in five minutes, and nothing they held is gone.
    """
    budget = CHALLENGE_BUDGETS[purpose]
    held = [k for k in _challenges if _purpose_of(k[1]) == purpose]
    if len(held) < budget:
        _exhausted.discard(purpose)
        return
    now = time.time()
    expired = [k for k in held if _challenges[k][1] <= now]
    for key in expired:
        del _challenges[key]
    if len(held) - len(expired) < budget:
        _exhausted.discard(purpose)
        return
    # Every slot is live. The nonces are never logged — each is a single-use
    # credential for its window — and consecutive refusals coalesce to DEBUG so
    # a flood is visible once without the warning becoming the flood.
    if purpose in _exhausted:
        logger.debug("challenge budget still exhausted: purpose=%s", purpose)
    else:
        _exhausted.add(purpose)
        logger.warning(
            "challenge budget for %s is full at %d and every entry is still live — new mints are "
            "REFUSED rather than displacing an outstanding nonce (coalescing to DEBUG until it clears)",
            purpose,
            CHALLENGE_BUDGETS[purpose],
        )
    raise ChallengeBudgetExhausted(purpose)


# The owner lookup gets its OWN cache namespace, `agentowner:{agent_id}`. It must
# NEVER share `agent:{agent_id}` with read_agent/_agent_exists: that key is
# fail-OPEN and publicly pollable through GET /api/stellar/agent/{id}, so sharing
# it would let an attacker pre-warm the very cache this authorization decision
# reads from. 3 s, not the 15 s the marketplace reads use, because within the TTL
# a FORMER owner could still bind: the deployed AgentRegistry has no
# ownership-transfer entrypoint so that is unreachable today, and the short TTL
# is what stops the code from depending on that staying true (ADR 0003 D2).
OWNER_CACHE_TTL_SECONDS = 3.0

# Marks the RuntimeError sc.simulate_read raises when the CHAIN ANSWERED and the
# host function failed — `owner_of` panics on an id the registry does not hold.
# Every other exception (transport error, timeout, unloadable source account, no
# source address configured) means no answer came back at all, which is a very
# different thing and must not be read as "no such agent".
_SIMULATE_ERROR_PREFIX = "simulate failed:"


class OwnerLookupError(RuntimeError):
    """The chain could not be read — NOT "this agent has no owner".

    The router turns this into 503 `registry_unavailable`, never 404 and never
    "unknown owner, allow": "chain unreachable" and "no such agent" are
    different facts and the API has to say which one happened.
    """


def _describe(e: BaseException) -> str:
    """Compact "Type: message" description (registry_sync's helper) — bare type
    when there is no message, as asyncio.TimeoutError carries none."""
    text = str(e)
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


async def resolve_owner(agent_id: str) -> str | None:
    """The agent's owner G-address, read from the LIVE AgentRegistry. Returns
    None only when the agent genuinely is not on chain; raises OwnerLookupError
    when the chain could not be read.

    One single-agent `AgentRegistry.owner_of` read — never a `list_ids` scan.

    FAIL CLOSED, and note that this deliberately INVERTS this repo's convention.
    Every other registry read here fails OPEN: `_agent_exists`
    (app/routers/stellar.py:387-405) returns False on any exception, and
    `agent_id_available` says outright that "the chain's AlreadyExists is the
    real guard". That is correct THERE, because in each of those cases the chain
    still guards the operation downstream, so a wrong answer only buys a
    friendlier error message before a transaction fails. A binding has no
    downstream chain guard at all: nothing is submitted, nothing is signed by
    us, no contract re-checks anything — THIS READ IS THE AUTHORIZATION. Failing
    open here would read "RPC degrades, therefore anyone may bind any agent to
    any endpoint they control".

    `state.agents[agent_id].owner` is deliberately NOT used, even though it is
    already in memory and free. It is exactly the cached owner list AC-1 rules
    out: up to 15 s stale by design, stale INDEFINITELY through an RPC outage
    (the sync loop fails open and never dies), and None for seeded agents.
    Reading it would be an authorization bug, not an optimization.
    """
    # Read the setting LIVE rather than through the lru_cached sc.contract_ids():
    # that helper pins whatever id (or blank) it saw first for the life of the
    # process, the reason registry_sync.py:18-22 already records. The hermetic
    # suite forces this to "" (tests/conftest.py:44) — and with no registry
    # there is nothing to authorize against, so an unset id is a closed failure
    # rather than a free pass.
    contract_id = settings.stellar_agent_registry
    if not contract_id:
        raise OwnerLookupError("AgentRegistry is not configured (STELLAR_AGENT_REGISTRY is unset)")

    async def _fetch() -> str | None:
        try:
            owner = await asyncio.to_thread(sc.simulate_read, contract_id, "owner_of", [sc.sym(agent_id)])
        except Exception as e:
            if isinstance(e, RuntimeError) and str(e).startswith(_SIMULATE_ERROR_PREFIX):
                return None  # the chain answered and owner_of failed: no such agent
            raise OwnerLookupError(f"AgentRegistry.owner_of failed: {_describe(e)}") from e
        if isinstance(owner, str) and owner:
            return owner
        # The read succeeded but produced no address. That is not an answer we
        # can authorize against, so refuse rather than guess.
        raise OwnerLookupError(f"AgentRegistry.owner_of returned no address (got {type(owner).__name__})")

    try:
        result = await rcache.get_or_set(f"agentowner:{agent_id}", OWNER_CACHE_TTL_SECONDS, _fetch)
    except OwnerLookupError:
        raise
    except Exception as e:
        # Whatever else the cache layer surfaces — including a negative-cache
        # hit whose exception class could not be rebuilt — still means the
        # owner is unknown, and unknown is a refusal.
        raise OwnerLookupError(f"owner lookup failed: {_describe(e)}") from e
    return result if isinstance(result, str) else None


def signature_matches(owner: str, message: str, signature_b64: str) -> bool:
    """True if `signature_b64` is `owner`'s ed25519 signature over `message` in
    EITHER of the two encodings real wallets produce.

    Wallets do not agree on what "sign a message" means. Some sign the raw UTF-8
    bytes; Freighter — which is what StellarWalletsKit's `signMessage` delegates
    to in the console — implements SEP-53 and signs
    `sha256(b"Stellar Signed Message:\\n" + message)` instead. Verifying only the
    raw form would make every real bind fail, and fail looking like "wrong
    owner" rather than the encoding mismatch it actually is.

    Accepting both is an INTEROPERABILITY widening, not a trust widening. The
    two payloads are derived deterministically from the SAME domain-separated
    message, which already pins the protocol, version, agent id, endpoint URL
    and nonce — so there is no message an attacker can get signed under one
    encoding that becomes a DIFFERENT authorization under the other. It must not
    be generalized any further: exactly these two, never a loop over candidate
    prefixes.

    `Keypair.verify_message` is the SDK's own SEP-53 implementation. Calling it
    rather than re-deriving the prefixed hash here keeps this in step with the
    spec instead of forking a second copy of the framing that can drift from it.
    """
    try:
        keypair = Keypair.from_public_key(owner)
        signature = base64.b64decode(signature_b64, validate=True)
    except ValueError:
        # Malformed owner address or non-base64 signature — nothing to verify.
        return False
    try:
        keypair.verify(message.encode("utf-8"), signature)  # raw UTF-8 bytes
        return True
    except ValueError:
        pass
    try:
        keypair.verify_message(message, signature)  # SEP-53 prefixed + hashed
        return True
    except ValueError:
        return False


# The name the challenge checks were written against; `signature_matches` is
# public so a signed document outside the challenge table (a manifest) is
# verified by the same two-encoding rule rather than a copy of it.
_signature_matches = signature_matches


def _verify(scope: str, subject: str, signer: str, signature_b64: str, message_for: Callable[[str], str]) -> bool:
    """Nonce lifecycle plus signature check for one (scope, subject) key.

    The shared body of `verify_challenge`, `verify_unbind_challenge` and
    `verify_dispute_challenge`. Only the message differs between them, so only
    the message is a parameter: `message_for` receives the stored nonce and
    returns the exact bytes that must have been signed. Everything a reviewer
    has to trust — the expiry, the consume-only-on-success rule, the
    leave-the-nonce-alone-on-failure rule — exists once, so the three flows
    cannot drift apart.

    `signer` is whoever the purpose says must have signed: the agent's on-chain
    owner for a bind or an unbind, the settlement's recorded payer for a
    dispute. This function never decides who that is — the caller resolves it —
    which is what keeps the authority question in one place per purpose.

    Returns False on any failure: no or expired nonce, malformed signer address
    or signature, or a signature that does not verify.
    """
    key = (scope, subject)
    entry = _challenges.get(key)
    if entry is None:
        return False
    nonce, expires_at = entry
    if time.time() > expires_at:
        del _challenges[key]
        return False
    if not _signature_matches(signer, message_for(nonce), signature_b64):
        return False
    del _challenges[key]  # single use — a proven nonce never verifies twice
    return True


def verify_challenge(agent_id: str, endpoint_url: str, owner: str, signature_b64: str) -> bool:
    """Verify a base64 ed25519 signature over `binding_message(...)` against
    `owner` (a Stellar G-address). Consumes the nonce on success.

    Pure crypto and nonce lifecycle — NO chain I/O. `owner` is supplied by the
    caller, which must have resolved it from the live registry; keeping the two
    halves apart is what lets the hermetic suite test each without the other.

    Returns False on any failure — no or expired nonce, malformed owner or
    signature, or a signature that does not verify. Every failure mode
    (BadSignatureError, Ed25519PublicKeyInvalidError, binascii.Error) is a
    ValueError subclass, so one handler covers them without masking real bugs.
    A failed verification leaves the nonce ALONE: only a proven signature
    consumes it, so a bad guess cannot cancel the real owner's pending bind.
    """
    return _verify(
        agent_id,
        endpoint_url,
        owner,
        signature_b64,
        lambda nonce: binding_message(agent_id, endpoint_url, nonce),
    )


def verify_unbind_challenge(agent_id: str, owner: str, signature_b64: str) -> bool:
    """Verify a base64 ed25519 signature over `unbinding_message(...)` — the
    proof that `owner` authorised REVOKING this agent's binding.

    A BIND SIGNATURE CANNOT REACH THIS, and it is worth being explicit about why,
    because "the code path is different" would not be a reason. Three independent
    barriers, any one of which is sufficient:

      1. The bytes differ. The unbind message opens `orizon-unbind:v1` and
         carries no endpoint, so a signature over `orizon-bind:v1:...` verifies
         against it only if ed25519 is broken. This is the barrier that holds
         even against a captured signature and an attacker who controls
         everything else.
      2. The nonces differ. Bind and unbind challenges live under different keys
         in the table, so the nonce this looks up is one the owner never saw
         inside a bind message — it cannot appear in a captured bind signature
         even by coincidence.
      3. A successful bind already consumed its nonce, so the message that
         signature covers can never be re-derived from the table at all.

    The reverse replay is closed by (1) as well: an unbind signature names no
    endpoint, so it cannot authorise one.
    """
    return _verify(
        agent_id,
        UNBIND_SUBJECT,
        owner,
        signature_b64,
        lambda nonce: unbinding_message(agent_id, nonce),
    )


def dispute_challenge_is_live(job_id_hex: str, step_index: int, nonce: str) -> bool:
    """True while `nonce` IS the outstanding, unexpired dispute challenge for
    this (job, step). Does NOT consume it and does NOT look at any signature.

    Only the dispute flow needs this, and only because its API answers a
    missing or stale challenge with its own code (`challenge_expired`, 400)
    rather than folding it into "that signature did not verify". A buyer who
    spent thirty seconds in a wallet dialog and came back past the TTL has to be
    told to ask for another challenge — "not the payer" would send them looking
    for a problem with their wallet. Bind and unbind have no such distinction to
    draw, so they keep the single boolean and nothing about them changes.

    Split out rather than folded into `verify_dispute_challenge` so that the
    single-use consumption stays where it belongs: this predicate can be called
    as often as a caller likes without burning the nonce, and the only thing
    that ever deletes one is a proven signature (or its expiry).

    `compare_digest` because the nonce is a live credential for its window —
    the comparison is cheap, and leaving a timing oracle on a secret we mint
    ourselves would be a gift.
    """
    entry = _challenges.get((job_id_hex, dispute_subject(step_index)))
    if entry is None:
        return False
    stored, expires_at = entry
    if time.time() > expires_at:
        return False
    if not nonce.isascii():
        # `compare_digest` raises TypeError on a str holding non-ASCII
        # characters, and this one is caller-supplied off a public route. Every
        # nonce we mint is hex, so anything outside ASCII is simply not the
        # outstanding challenge — refused here rather than allowed to become a
        # 500 in a caller that reasonably expects a bool.
        return False
    return secrets.compare_digest(stored, nonce)


def verify_dispute_challenge(job_id_hex: str, step_index: int, payer: str, signature_b64: str) -> bool:
    """Verify a base64 ed25519 signature over `dispute_message(...)` — the proof
    that `payer` opened this dispute. Consumes the nonce on success.

    `payer` is the address the SETTLEMENT RECORD names as having paid for the
    workflow, read by the caller from the dispute store and never taken from the
    request. That is the whole authority model for a dispute: the only party who
    may dispute a step is the party whose money moved, and the record of whose
    money moved was written at settlement time, before any dispute existed.

    A BIND OR UNBIND SIGNATURE CANNOT REACH THIS, and neither can a dispute
    signature reach those, for `verify_unbind_challenge`'s three reasons applied
    to a third domain: the bytes differ (`orizon-dispute:v1` and a step index no
    other message carries), the nonces live under keys neither of the others can
    name, and a consumed nonce cannot be re-derived from the table at all. There
    is a fourth here: the signer is a different party — a bind is proved by the
    agent's owner, a dispute by the buyer — so even a forged domain would be
    checked against the wrong key.

    Returns False on any failure: no, stale or mismatched nonce, malformed payer
    address or signature, or a signature that does not verify. A failed attempt
    leaves the challenge alone, so a guess cannot cancel the real buyer's.
    """
    return _verify(
        job_id_hex,
        dispute_subject(step_index),
        payer,
        signature_b64,
        lambda nonce: dispute_message(job_id_hex, step_index, nonce),
    )


def dispute_read_message(task_id: str, nonce: str) -> str:
    """The exact UTF-8 string the PAYER signs to read their own disputes' free text:

        orizon-dispute-read:v1:{task_id}:{nonce}

    The TASK is in the signed bytes, because the task is what the proof buys
    access to: every dispute raised on it. A signature that named only the
    nonce could be carried to another task this payer also paid for — harmless
    as it happens, since it would be their own text, but a proof that says less
    than it authorises is the D3 shape this module exists to refuse.

    No job id and no step: the reader is proving who they are, not selecting a
    step, and the task id is what both read routes are scoped by.
    """
    return f"{DISPUTE_READ_MESSAGE_PREFIX}:{task_id}:{nonce}"


def issue_dispute_read_challenge(task_id: str, ttl_seconds: int = CHALLENGE_TTL_SECONDS) -> tuple[str, float]:
    """Mint and store a challenge the payer signs to READ `task_id`'s disputes.

    `issue_dispute_challenge`'s reasoning a fourth time: one issuer, so the
    bounded table, the sweep, the idempotency inside the window and the
    single-use nonce exist once. It spends the `dispute_read` budget — never the
    `dispute` one — which is what keeps reading from crowding out disputing.

    The caller must have established that `task_id` has a settlement first; the
    table may only hold keys that could really be proved against.
    """
    return issue_challenge(task_id, DISPUTE_READ_SUBJECT, ttl_seconds)


def dispute_read_challenge_state(task_id: str, nonce: str) -> str:
    """Where `nonce` stands as the read challenge for `task_id`, WITHOUT consuming it.

    One of three answers, because the read-grant route answers two of them with
    different codes and the third with a signature check:

      - "live": it is the outstanding, unexpired challenge for this task;
      - "expired": it was that challenge, and its time is up — ask for another;
      - "unknown": it is not, and never was as far as the table knows. A nonce
        already spent by a proof lands here, which is what makes a replay a
        409 rather than a second grant.

    `dispute_challenge_is_live`'s rules for the comparison: constant-time, and a
    non-ASCII nonce is simply not ours rather than a TypeError out of
    `compare_digest`.
    """
    entry = _challenges.get((task_id, DISPUTE_READ_SUBJECT))
    if entry is None or not nonce.isascii():
        return "unknown"
    stored, expires_at = entry
    if not secrets.compare_digest(stored, nonce):
        return "unknown"
    return "expired" if time.time() > expires_at else "live"


def verify_dispute_read_challenge(task_id: str, payer: str, signature_b64: str) -> bool:
    """Verify a base64 ed25519 signature over `dispute_read_message(...)` — the
    proof that `payer` is asking to read `task_id`'s disputes. Consumes the
    READ nonce on success, and only that one.

    It cannot touch a dispute challenge: the key it looks up is (task_id,
    DISPUTE_READ_SUBJECT), which no dispute key can equal, so opening a dispute
    and reading one never spend each other's nonces. And the signature schemes
    are the dispute flow's exactly — raw bytes or SEP-53, through
    `_signature_matches` — so the frontend signs with the `signMessage` path it
    already has.

    A DISPUTE SIGNATURE CANNOT REACH THIS, nor a read signature a dispute, for
    `verify_dispute_challenge`'s reasons: different prefixes, so different bytes
    for ed25519 to refuse; different keys, so different nonces.

    `payer` is the settlement's, read by the caller from the store — never the
    request's.
    """
    return _verify(
        task_id,
        DISPUTE_READ_SUBJECT,
        payer,
        signature_b64,
        lambda nonce: dispute_read_message(task_id, nonce),
    )


def manifest_message(agent_id: str, sha256_hex: str) -> str:
    """The exact UTF-8 string the agent's owner signs to vouch for a manifest:

        orizon-manifest:v1:{agent_id}:{sha256_hex}

    `sha256_hex` is the lowercase hex digest of the manifest's canonical bytes
    (`agent_manifest.canonical_payload`), so the signature covers every field
    but itself and its signer, and the agent id pins it to one agent.
    """
    return f"{MANIFEST_MESSAGE_PREFIX}:{agent_id}:{sha256_hex}"


def admission_message(agent_id: str, nonce: str) -> str:
    """The exact UTF-8 string the agent's owner signs to ask for an admission probe:

        orizon-admission:v1:{agent_id}:{nonce}

    No endpoint: the probe runs against whatever the binding store holds, which
    the owner already proved at bind time. The agent id pins the proof to one
    agent and the nonce makes it single use.
    """
    return f"{ADMISSION_MESSAGE_PREFIX}:{agent_id}:{nonce}"


def issue_admission_challenge(agent_id: str, ttl_seconds: int = CHALLENGE_TTL_SECONDS) -> tuple[str, float]:
    """Mint and store a challenge the owner signs to run an admission probe of `agent_id`.

    The one issuer again, spending the `admission` budget only. The caller
    must have read the agent's owner from the chain first, so the table only
    ever holds keys that could really be proved against.
    """
    return issue_challenge(agent_id, ADMISSION_SUBJECT, ttl_seconds)


def verify_admission_challenge(agent_id: str, owner: str, signature_b64: str) -> bool:
    """Verify a base64 ed25519 signature over `admission_message(...)`; consumes the nonce on success only.

    `owner` is the chain's, read by the caller — never the request's. A bind,
    unbind or dispute signature cannot reach this: different prefix, so
    different bytes, and a different key in the table, so a different nonce.
    """
    return _verify(
        agent_id,
        ADMISSION_SUBJECT,
        owner,
        signature_b64,
        lambda nonce: admission_message(agent_id, nonce),
    )
