"""
/api/stellar/* — surfaces the deployed Soroban contracts to the frontend.

Read routes simulate RPC calls (no signing).
Write routes have two shapes:
  - build-*   → returns unsigned XDR for Freighter to sign
  - submit    → takes Freighter-signed XDR and broadcasts it
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from .. import http_cache, money
from ..config import settings
from ..schemas import AGENT_ID_PATTERN
from ..security import (
    CodedHTTPException,
    ErrorEnvelope,
    _operator_key_scheme,
    check_operator_key,
    require_api_key,
    require_seal_key,
)
from ..services import (
    authorization_guard,
    dispute_svc,
    escrow_v3,
    rating_v3,
    registry_sync,
    reputation_svc,
    settlement_svc,
    snapshots,
    task_persistence,
)
from ..services.dispatch_signing import dispatch_signer_address
from ..services.dispute_store import STORE_NAME as DISPUTE_STORE_NAME
from ..services.snapshots import KeepWarm, SnapshotCell
from ..services.store_errors import StoreUnavailable, with_store_outage
from ..state import state
from ..stellar import cache as rcache
from ..stellar import client as sc
from .disputes import DuplicateDisputeResponse, duplicate_envelope, refuse_buyer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/stellar", tags=["stellar"])


# ── response models (shapes match the existing payloads exactly) ──
class NetworkInfo(BaseModel):
    network: str
    rpc_url: str
    network_passphrase: str
    admin: str
    # The key that signs OUTBOUND dispatch envelopes, so an operator can verify
    # a request really came from Orizon. Deliberately its own field and NOT an
    # alias of `admin`: those are independent settings, and USING_CONTRACTS.md
    # plans to split the on-chain roles onto separate keys — an operator who
    # pinned `admin` would then see every signature turn into a forgery.
    # None when unconfigured; dispatch is unsigned rather than failing.
    dispatch_signer: str | None = None
    asset: str
    asset_sac: str
    # The SAC of Circle's testnet USDC, which the escrow v3 USDC instance holds
    # (S2-21). Reported beside `asset_sac` under the address book's name; None
    # until configured.
    usdc_sac: str | None = None
    # Which escrow NEW authorizations are built on (S2-30), 2 or 3. Top level,
    # not an address-book key (R-01): a run already authorized finishes on the
    # escrow its auth id names whatever this says.
    escrow_version_for_new_runs: int = 2
    # The address-book names. The escrow v3 instances (`payment_escrow_v3_xlm`,
    # `payment_escrow_v3_usdc`) and `reputation_ledger_v3` are present only once
    # configured, so a live parity check reads their absence as a rollout still
    # pending.
    contracts: dict[str, str]


class AgentRead(BaseModel):
    agent: Any


class ReputationInfo(BaseModel):
    """Smoothed reputation for one agent (mirror of reputation_svc.RepInfo)."""

    agent_id: str
    smoothed_bps: int  # prior-smoothed mean, 0..10_000
    lower_bound_bps: int  # conservative bound used for the routing floor
    avg_bps: int  # unsmoothed decayed on-chain mean (0 = no evidence)
    count: int  # lifetime rating count
    weight: int  # decayed evidence mass, stroops
    disputed: int  # lifetime dispute count
    dispute_rate_bps: int  # disputed / count, in bps
    source: Literal["onchain", "prior"]
    # Whether this score is an OUTAGE fallback rather than a genuine cold start.
    # Both report source="prior", and without this a client cannot tell "no
    # ratings yet" from "we could not read the ledger" — during which
    # passes_floor fails OPEN, so every agent reads as comfortably routable.
    # reputation_svc.RepInfo has carried this flag since the degradation work;
    # this mirror model silently dropped it, so it never reached a client.
    degraded: bool = False
    # Whether these numbers are the agent's LAST KNOWN on-chain read, served
    # because a fresh read did not answer in time — real evidence the routing
    # floor is still applied to, as opposed to a degraded prior. Never true
    # together with `degraded`.
    stale: bool = False
    # Seconds since that read was taken from the ledger; null unless `stale`.
    stale_age_seconds: float | None = None


class ReputationBatch(BaseModel):
    """Reputation for every registered agent + the routing constants."""

    reputations: dict[str, ReputationInfo]
    floor_bps: int
    prior_bps: int


class ReputationParams(BaseModel):
    """Full parameter set of the reputation system — routing constants applied
    by the backend plus the deployed ledger's on-chain decay constants."""

    enabled: bool
    prior_bps: int  # Bayesian prior mean, bps of the 0-100 scale
    prior_weight_usdc: float  # evidence mass of the prior, USDC
    floor_bps: int  # routing floor on the Wilson lower bound
    # The per-rating weight cap IN FORCE: min(ratio x prior weight, absolute
    # cap) — 12 USDC with the shipped numbers, not the 100 USDC outer bound.
    max_rating_weight_usdc: float
    max_rating_to_prior_ratio: float  # that cap as a multiple of the prior's weight
    read_ttl_seconds: float  # cache TTL for on-chain rep_state reads
    wilson_z: float  # z of the one-sided lower confidence bound
    epoch_seconds: int  # on-chain decay epoch length
    decay_bps_per_epoch: int  # evidence retained per epoch, bps
    max_decay_epochs: int  # full-forget horizon
    contract_id: str  # deployed ReputationLedger id ("" if unset)
    network: str


class AttestationRead(BaseModel):
    attestation: Any


class SettlementEntry(BaseModel):
    """One on-chain `charged` event (mirror of settlement_svc.SettlementEntry)."""

    job_id: str  # hex, 16 bytes
    auth_id: str  # hex, 16 bytes
    amount_stroops: int  # 7-decimal units of the enclosing payload's `asset`
    ledger: int  # the ledger that closed the charge
    # hex, 32 bytes — the transaction the charge settled in, which is what a
    # client turns into an explorer link. NULL when the node's `txHash` was not
    # a usable hash, and a null here means render NO link: a link that does not
    # resolve reads as evidence and is not, which is worse than an entry that
    # plainly offers nothing to open.
    tx_hash: str | None
    at: str | None  # ISO-8601 ledger close time
    payer: str  # G… address, or "unknown" when the authorization was unreadable
    # True when this is not third-party revenue: the agent's own owner paid, the
    # platform's settler paid, or the payer could not be established at all.
    self_payment: bool
    # WHICH of those four it was — "payer_unreadable" · "owner" · "settler" ·
    # "settler_unreadable" — or None when the charge IS revenue. None if and
    # only if `self_payment` is False. The client needs this because the four
    # are not interchangeable sentences: "you funded this yourself" is not "the
    # platform funded this", and neither is "we could not check who did".
    # Deliberately NOT re-declared as a literal here, unlike ReputationInfo's
    # two-value `source`: this set is the frontend's copy deck keyed by value,
    # and a silent drift between the two lists would relabel real charges.
    exclusion: settlement_svc.Exclusion | None


class SettlementEvidence(BaseModel):
    """What the chain says one agent has been paid, and the limits of the look.

    Mirror of settlement_svc.SettlementEvidence. Three fields are load-bearing
    and must not be dropped by a client: `window_days` (an empty `entries` only
    ever means "nothing in this window", never "never paid"), `unavailable`
    (set when no scan happened, which is a different fact from zero earnings),
    and `self_payment_stroops` (charges excluded from the total because the
    platform — or an unidentifiable payer — funded them).
    """

    agent_id: str
    asset: str  # what the escrow's SAC wraps; "native" (XLM) on testnet
    window_days: float
    scanned_ledgers: int
    entries: list[SettlementEntry]
    total_stroops: int  # sum of entries with self_payment False
    self_payment_stroops: int  # sum of the excluded ones: reported, not hidden
    truncated: bool
    unavailable: str | None


class XdrResponse(BaseModel):
    xdr: str


class AuthorizeXdrResponse(BaseModel):
    xdr: str
    expires_at: int
    # The escrow this authorization is built on (S2-30): 2 or 3, from
    # ESCROW_VERSION_FOR_NEW_RUNS at build time.
    escrow_version: Literal[2, 3] = 2
    # v3 only: the instance, and the 64-hex auth id the contract will derive
    # from this payer and the nonce in the XDR, so the client can check the
    # confirmed return value against it. None on v2, whose id the chain mints.
    escrow_contract: str | None = None
    auth_id_hex: str | None = None


class NewIdResponse(BaseModel):
    id_hex: str


# FE polls the read routes; identical simulate calls within this window are
# served from a tiny in-process cache instead of re-hitting Soroban RPC.
READ_TTL_SECONDS = 3.0


# ── meta ────────────────────────────────────────────────────────
def _sac_name(asset: money.AssetInfo) -> str:
    """`asset` as the SAC's own `name()` spells it: "native", or "CODE:ISSUER"."""
    if asset == money.NATIVE:
        return "native"
    if asset.issuer is None:
        return asset.code.lower()  # "unknown": the SAC could not be read
    return f"{asset.code}:{asset.issuer}"


@router.get("/network")
async def network() -> NetworkInfo:
    ids = sc.contract_ids()
    v3 = {
        "payment_escrow_v3_xlm": settings.escrow_v3_contract.strip(),
        "payment_escrow_v3_usdc": settings.escrow_v3_usdc_contract.strip(),
        "reputation_ledger_v3": settings.reputation_ledger_v3.strip(),
    }
    return NetworkInfo(
        network=settings.stellar_network,
        rpc_url=settings.stellar_rpc_url,
        network_passphrase=sc.network_passphrase(),
        admin=settings.stellar_admin_address,
        dispatch_signer=dispatch_signer_address(),
        asset=_sac_name(await money.current_asset()),
        asset_sac=ids.asset_sac,
        usdc_sac=settings.stellar_usdc_sac.strip() or None,
        escrow_version_for_new_runs=settings.escrow_version_for_new_runs,
        contracts={
            "agent_registry": ids.agent_registry,
            "reputation_ledger": ids.reputation_ledger,
            "payment_escrow": ids.payment_escrow,
            "attestation_registry": ids.attestation_registry,
            **{name: contract for name, contract in v3.items() if contract},
        },
    )


# AGENT_ID_PATTERN now lives in app/schemas.py — the binding router bounds an
# agent id with the same rule, and an SSRF-adjacent charset must have one owner.

# Job, auth and receipt ids are 16-byte BytesN rendered hex — exactly 32 hex
# chars. Same reasoning as AGENT_ID_PATTERN: bound the id at the router edge so
# a malformed one is a 422 with no RPC round-trip and no stack trace.
ID16_HEX_PATTERN = r"^[0-9a-fA-F]{32}$"

# A Stellar account (G…) address, StrKey-encoded: 56 base32 chars.
STELLAR_ADDRESS_PATTERN = r"^G[A-Z2-7]{55}$"


# ── reads ───────────────────────────────────────────────────────
@router.get(
    "/agent/{agent_id}",
    responses={
        404: {
            "model": ErrorEnvelope,
            "description": "`agent_read_failed` — no such agent, or the registry read failed.",
        }
    },
)
async def read_agent(agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> AgentRead:
    """Read an Agent from AgentRegistry.get(id)."""
    try:

        async def _fetch() -> Any:
            return await asyncio.to_thread(
                sc.simulate_read,
                sc.contract_ids().agent_registry,
                "get",
                [sc.sym(agent_id)],
            )

        result = await rcache.get_or_set(f"agent:{agent_id}", READ_TTL_SECONDS, _fetch)
        return AgentRead(agent=result)
    except Exception as e:
        # Routine outcome for unknown ids (the simulate errors) — not a stack
        # trace event. Genuinely unexpected failures still surface via the 404
        # cause chain and RPC-layer logging.
        logger.warning("agent read failed for %s: %s", agent_id, e)
        raise HTTPException(404, "agent_read_failed") from e


class SyncResponse(BaseModel):
    synced: int


@router.post(
    "/agents/sync",
    responses={
        503: {
            "model": ErrorEnvelope,
            "description": "`registry_sync_failed` — the sync pass failed; keep polling /api/agents.",
        }
    },
)
async def trigger_registry_sync() -> SyncResponse:
    """Run one registry-sync pass now — the FE's post-registration fast path.

    Advisory and idempotent (single-flight inside the service); the periodic
    loop remains the source of truth. Failure is a real answer here — the
    caller falls back to polling /api/agents until the next interval lands.
    """
    try:
        synced = await registry_sync.sync_once()
    except Exception as e:
        logger.warning("triggered registry sync failed: %s", e)
        raise HTTPException(503, "registry_sync_failed") from e
    return SyncResponse(synced=synced)


class AgentIdAvailability(BaseModel):
    available: bool
    # Stable strings — story 1.04's form maps them to field errors and the
    # 5.03 guide documents them: id_malformed · id_reserved · id_taken.
    reason: str | None = None
    message: str | None = None
    owner: str | None = None


# Ids that name a ROUTE rather than an agent. `/reputation/params` is declared
# ahead of `/reputation/{agent_id}`, so an agent registered as `params` would be
# unreachable there: its own reputation lookup answers with the system's config.
# Reserved at registration, like the seeded `agt_` namespace, rather than by
# moving the route — the frontend reads `/reputation/params` by that path.
RESERVED_AGENT_IDS = frozenset({"params"})


def _reserved_id_message(agent_id: str) -> str | None:
    """Why an operator cannot register `agent_id`, or None if nothing reserves it."""
    if agent_id.startswith("agt_"):
        return "agt_ ids belong to the seeded catalog"
    if agent_id in RESERVED_AGENT_IDS:
        return f"{agent_id} is a reserved route name"
    return None


@router.get("/agent-id-available/{agent_id}")
async def agent_id_available(agent_id: str = Path(..., max_length=64)) -> AgentIdAvailability:
    """Advisory pre-signature check for the registration form (id blur).

    Deliberately loose on the path param so a malformed id gets a friendly
    200 + reason instead of a bare 422 — the form shows the message inline.
    The check is advisory only: the contract's AlreadyExists is the final
    answer, and a race between this and submit is accepted (story 1.03).
    """
    if not re.fullmatch(AGENT_ID_PATTERN, agent_id):
        return AgentIdAvailability(
            available=False,
            reason="id_malformed",
            message="allowed: letters, digits and underscore, 1-32 chars",
        )
    reserved = _reserved_id_message(agent_id)
    if reserved is not None:
        return AgentIdAvailability(available=False, reason="id_reserved", message=reserved)

    async def _resolve() -> AgentIdAvailability:
        # The same AgentRegistry.get read as read_agent, but under its own cache
        # key and with a never-raises contract: an unknown id (simulate errors)
        # and a transient read failure both mean "advisory: available" — the
        # chain's AlreadyExists is the real guard. Returning a value rather than
        # raising lets get_or_set positively cache BOTH outcomes, so repeated
        # blur checks of the same id — taken or free — and any concurrent burst
        # collapse to one Soroban read within the window (story 1.09).
        try:
            found = await asyncio.to_thread(
                sc.simulate_read,
                sc.contract_ids().agent_registry,
                "get",
                [sc.sym(agent_id)],
            )
        except Exception:
            return AgentIdAvailability(available=True)
        owner = found.get("owner") if isinstance(found, dict) else None
        return AgentIdAvailability(
            available=False,
            reason="id_taken",
            owner=owner if isinstance(owner, str) else None,
        )

    return await rcache.get_or_set(f"agentavail:{agent_id}", READ_TTL_SECONDS, _resolve)


# ── the reputation batch, as a snapshot ──────────────────────────
# Every agent's reputation is one ledger read per agent under the batch
# deadline, so answered on the request it cost the deadline whenever any read
# had expired — 2.5 s on most polls of a ~600 agent registry. Built behind the
# request instead (app/services/snapshots.py): fresh for the read TTL, served
# at once past it while one rebuild runs, and retired the moment a rating lands
# (`reputation_svc.on_change`), so the read after a dispute waits — bounded by
# that same deadline — for a batch that includes it rather than being shown
# the pre-rating score.

# How long a shared cache may serve an expired batch while it fetches the next.
# Short, because a landed rating is retired here at once but a CDN's copy is
# only replaced on its own schedule.
REPUTATION_STALE_WHILE_REVALIDATE_SECONDS = 15

# Rebuilt at least this often while the process is up, and when the registry
# mirror completes a pass (new agents).
REPUTATION_KEEP_WARM_SECONDS = 60.0


@dataclass(frozen=True)
class _BatchBuild:
    """A batch and when it was read; the timestamp stays out of the body,
    whose shape the frontend parses as it stands."""

    batch: ReputationBatch
    generated_at: float


async def build_reputation_batch() -> _BatchBuild:
    """Every registered agent's reputation, under the batch deadline. Never
    raises: an agent whose read fails is served stale or as the prior, and
    says so in its own row."""
    generated_at = time.time()
    infos = await reputation_svc.fetch_reps([a.id for a in state.list_agents()])
    batch = ReputationBatch(
        reputations={aid: ReputationInfo(**info.model_dump()) for aid, info in infos.items()},
        floor_bps=settings.reputation_floor_bps,
        prior_bps=settings.reputation_prior_bps,
    )
    return _BatchBuild(batch=batch, generated_at=generated_at)


reputation_cell: SnapshotCell[_BatchBuild] = SnapshotCell(
    "reputation",
    lambda: build_reputation_batch(),
    lambda build: build.batch.model_dump_json().encode(),
    lambda build: build.generated_at,
    fresh_seconds=settings.reputation_read_ttl_seconds,
    # The oldest a row may be and still be judged (reputation_svc._stale_info).
    max_serve_seconds=settings.reputation_read_ttl_seconds + settings.reputation_stale_grace_seconds,
    # The build is bounded by the batch deadline; this is the backstop.
    build_timeout_seconds=max(30.0, settings.reputation_batch_timeout_seconds * 4),
    retry_after_failure_seconds=5.0,
)
snapshots.keep_warm(
    KeepWarm(
        cell=reputation_cell,
        every_seconds=REPUTATION_KEEP_WARM_SECONDS,
        fingerprint=lambda: registry_sync.status().last_full_sync_at,
        min_change_rebuild_seconds=settings.reputation_read_ttl_seconds,
    )
)
reputation_svc.on_change(lambda _agent_id: reputation_cell.invalidate())


@router.get(
    "/reputation",
    response_model=ReputationBatch,
    responses={
        304: {"description": "Not modified: the `If-None-Match` ETag is current."},
        503: {"model": ErrorEnvelope, "description": "`reputation_unavailable` — no reputation batch could be built."},
    },
)
async def read_reputations(request: Request) -> Response:
    """Smoothed reputation for every registered agent, plus the routing
    floor and prior. Never fails: agents without on-chain evidence (or with
    the chain unreachable) come back as the prior, marked source="prior".

    Served from a snapshot rebuilt in the background — fresh for the read TTL,
    and a just-expired one is served while the next is built — so it is dated
    by `Last-Modified` and `X-Snapshot-Age`, revalidates with `ETag` /
    `If-None-Match`, and may be held by a shared cache for its remaining
    freshness. A rating that lands retires the snapshot at once.
    """
    snap = await reputation_cell.get(wait_seconds=None)
    if snap is None:
        # build_reputation_batch does not raise, so this is a bug; it is still
        # an answer we do not have, and a fabricated batch would be worse.
        logger.error("reputation batch unavailable: %s", reputation_cell.status().last_error)
        raise HTTPException(503, "reputation_unavailable")
    return http_cache.snapshot_response(
        request,
        snap,
        fresh_seconds=reputation_cell.fresh_seconds,
        stale_while_revalidate=REPUTATION_STALE_WHILE_REVALIDATE_SECONDS,
    )


def _snapshot_row(agent_id: str) -> ReputationInfo | None:
    """The agent's row from a FRESH batch snapshot, when it is a clean read.

    Fresh means inside the read TTL and not retired by a landed rating — the
    same window in which the read cache would answer this agent without the
    ledger. A row that was degraded or stale when the batch was built is not
    reused: a read of this one agent may do better than the batch deadline did.
    """
    snap = reputation_cell.current()
    if snap is None or not reputation_cell.is_fresh(snap):
        return None
    row = snap.value.batch.reputations.get(agent_id)
    if row is None or row.degraded or row.stale:
        return None
    return row


# Declared BEFORE the dynamic /reputation/{agent_id} route — FastAPI matches
# routes in declaration order, so this must come first or "params" would be
# read as an agent id. That makes `params` unusable AS an agent id, so it is
# reserved at registration (RESERVED_AGENT_IDS).
@router.get("/reputation/params")
async def reputation_params() -> ReputationParams:
    """The reputation system's parameter set — pure config, no RPC call."""
    return ReputationParams(
        enabled=settings.reputation_enabled,
        prior_bps=settings.reputation_prior_bps,
        prior_weight_usdc=settings.reputation_prior_weight_usdc,
        floor_bps=settings.reputation_floor_bps,
        max_rating_weight_usdc=reputation_svc.max_rating_weight_usdc(),
        max_rating_to_prior_ratio=settings.reputation_max_rating_to_prior_ratio,
        read_ttl_seconds=settings.reputation_read_ttl_seconds,
        wilson_z=reputation_svc.WILSON_Z,
        epoch_seconds=reputation_svc.EPOCH_SECONDS,
        decay_bps_per_epoch=reputation_svc.DECAY_BPS_PER_EPOCH,
        max_decay_epochs=reputation_svc.MAX_DECAY_EPOCHS,
        contract_id=settings.stellar_reputation_ledger,
        network=settings.stellar_network,
    )


@router.get(
    "/reputation/{agent_id}",
    responses={
        404: {"model": ErrorEnvelope, "description": "`unknown_agent` — the registry does not hold this agent id."}
    },
)
async def read_reputation(
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
) -> ReputationInfo:
    """Smoothed reputation for one REGISTERED agent — cached
    ReputationLedger.rep_state read with Bayesian prior smoothing; stale or
    prior fallback on a failed read. Answered from the batch snapshot when it
    holds a clean read of this agent taken inside the read TTL (and no rating
    has landed since), which is the same answer the read cache would give.

    404 `unknown_agent` for an id the registry does not hold, answered before
    any RPC. The route used to read the chain for any id matching the
    pattern: every unregistered id was a cache miss, so each one cost a
    Soroban round trip, and a stream of them queued enough reads to push the
    real registry batch past its deadline (120 unknown ids degraded all 23
    agents) — an unauthenticated way to switch the routing floor off for
    everyone. 404 rather than the prior with no RPC: the prior would tell the
    caller an id nobody registered is a routable newcomer, which is a claim,
    not an absence; the frontend already treats 404 on this route as "no such
    agent". An agent registered on-chain but not yet indexed by the registry
    sync reads 404 until the next pass — it has no ratings to show yet anyway.
    """
    if agent_id not in state.agents:
        raise HTTPException(404, "unknown_agent")
    row = _snapshot_row(agent_id)
    if row is not None:
        return row
    info = await reputation_svc.fetch_rep(agent_id)
    return ReputationInfo(**info.model_dump())


# ── operator: drop one agent's cached score (D-066) ──────────────
async def require_operator_key(
    x_api_key: Annotated[str | None, Security(_operator_key_scheme)] = None,
) -> None:
    """The operator key, FAIL CLOSED: with API_KEY empty nobody is admitted.

    `require_adjudicator`'s key half — `security.check_operator_key`, the
    one both call — without its refund switch. That switch
    says whether THIS process may pay a credit, and the operator script pays
    credits in its own process precisely so the deployment can keep it off —
    so a route the script calls afterwards must not be closed by it. The key
    rules are the adjudicator's own: an empty API_KEY refuses everyone (503,
    logged at ERROR, never a fall-through to "allow"), and a missing or wrong
    key is one 401, so the route is no oracle for which of the two it was.
    """
    check_operator_key(
        x_api_key,
        unconfigured="operator_key_not_configured",
        log_unconfigured="reputation invalidation refused: API_KEY is empty, so the operator route stays closed",
    )


class _InvalidationBudget:
    """At most `limit` admitted invalidations per `window` seconds, process-wide.

    An invalidation is cheap here and expensive one step later: it sends the
    agent's next read to the ReputationLedger instead of the cache, so a leaked
    key looping on this route would turn the read cache off and spend RPC on
    every plan. One rating lands per upheld dispute, so an honest operator
    needs a handful a minute. Counted AFTER the key check, so callers without
    the key cannot spend the operator's budget; their guesses are bounded by
    the service-wide RateLimitMiddleware instead.
    """

    def __init__(self, limit: int = 30, window: float = 60.0) -> None:
        self.limit = limit
        self.window = window
        self._hits: deque[float] = deque()

    def __call__(self) -> None:
        now = time.monotonic()
        while self._hits and self._hits[0] <= now - self.window:
            self._hits.popleft()
        if len(self._hits) >= self.limit:
            raise HTTPException(status_code=429, detail="rate_limited")
        self._hits.append(now)

    def reset(self) -> None:
        self._hits.clear()


invalidation_budget = _InvalidationBudget()


class InvalidatedReputation(BaseModel):
    agent_id: str
    invalidated: bool  # always true: the entry is gone, whether or not one was cached
    read_ttl_seconds: float  # how long a stale score could otherwise have been served


@router.post(
    "/reputation/{agent_id}/invalidate",
    summary="Drop one agent's cached reputation (operator only)",
    dependencies=[Depends(require_operator_key), Depends(invalidation_budget)],
)
async def invalidate_reputation(
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
) -> InvalidatedReputation:
    """Forget this process's cached rep_state for one agent, so its next read
    — a plan's routing, its stamp, this router's GET — comes from the ledger.

    For a rating that landed from OUTSIDE this process: the uphold script
    rates in its own process, and `reputation_svc.invalidate_rep` there drops
    only that process's cache, so without this the server kept serving the
    pre-dispute score for up to `reputation_read_ttl_seconds` (D-066). The
    adjudication route needs none of this — it invalidates in-process.

    Per PROCESS, by construction: the cache is a module dict. The deployment
    runs one uvicorn worker (render.yaml `--workers 1`), so this process is the
    whole service. A multi-worker deployment would reach one worker per call
    and must replace this with a shared invalidation (a shared cache, or a
    broadcast) before it scales out.
    """
    reputation_svc.invalidate_rep(agent_id)
    logger.info("reputation cache invalidated for %s by the operator", agent_id)
    return InvalidatedReputation(
        agent_id=agent_id,
        invalidated=True,
        read_ttl_seconds=settings.reputation_read_ttl_seconds,
    )


@router.get(
    "/attestation/{job_id_hex}",
    responses={
        400: {
            "model": ErrorEnvelope,
            "description": "`attestation_read_failed` — nothing is sealed for this job id, or the read failed.",
        }
    },
)
async def read_attestation(job_id_hex: str = Path(..., pattern=ID16_HEX_PATTERN)) -> AttestationRead:
    """Read an on-chain Attestation by hex-encoded 16-byte job_id."""
    try:
        # The path pattern already guarantees 32 hex chars, so this decode
        # cannot fail and always yields exactly 16 bytes.
        jid = bytes.fromhex(job_id_hex)

        async def _fetch() -> Any:
            return await asyncio.to_thread(
                sc.simulate_read,
                sc.contract_ids().attestation_registry,
                "get",
                [sc.bytes16(jid)],
            )

        result = await rcache.get_or_set(f"attestation:{job_id_hex}", READ_TTL_SECONDS, _fetch)
        return AttestationRead(attestation=result)
    except Exception as e:
        # Same reasoning as read_agent: an unsealed job id is a routine miss,
        # not a stack-trace event — full tracebacks here bury the real errors.
        # The RPC layer logs the underlying failure with its own timing.
        logger.warning("attestation read failed for %s: %s", job_id_hex, e)
        raise HTTPException(400, "attestation_read_failed") from e


@router.get("/settlement/{agent_id}")
async def read_settlement(agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> SettlementEvidence:
    """On-chain settlement evidence for one agent: every `charged` event Soroban
    RPC still holds for it, with the platform's own payments separated out.

    Deliberately never 5xx, unlike the reads above. A scan that could not run
    answers 200 with `unavailable` set and no entries, because the dashboard
    has to be able to say WHY it is showing nothing — a 404 or a 503 here would
    leave it with an empty state indistinguishable from "this agent has never
    been paid". For the same reason an empty `entries` with `unavailable` null
    means "nothing inside `window_days`", and `total_stroops` counts only
    charges proven to have come from someone other than us.
    """
    evidence = await settlement_svc.fetch_settlement(agent_id)
    return SettlementEvidence(**evidence.model_dump())


# ── writes (user signs via Freighter) ───────────────────────────
# The 400 every owner-signed agent build answers.
_OWNER_BUILD_FAILED: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": "`owner_account_unfunded` — the owner's account is not on-chain yet; or `build_failed`.",
}


class RegisterAgentReq(BaseModel):
    owner: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN, description="G... address of the agent owner")
    # Soroban Symbol charset — anything outside it would only fail on-chain,
    # AFTER the user has already signed. Reject it at the API instead.
    agent_id: str = Field(..., pattern=AGENT_ID_PATTERN)
    name: str = Field(..., min_length=1, max_length=100)
    skills: list[Annotated[str, Field(pattern=AGENT_ID_PATTERN)]] = Field(default_factory=list, max_length=16)
    price_usdc: float = Field(..., gt=0, le=10_000, allow_inf_nan=False)


@router.post(
    "/build/register-agent",
    responses={
        400: _OWNER_BUILD_FAILED,
        409: {
            "model": ErrorEnvelope,
            "description": "`id_reserved` — a seeded or route name; or `id_taken` — already registered.",
        },
    },
)
async def build_register_agent(req: RegisterAgentReq) -> XdrResponse:
    """Build unsigned XDR for AgentRegistry.register. Owner signs via Freighter."""
    from stellar_sdk.exceptions import AccountNotFoundException

    # The seeded catalog owns the agt_ namespace (seed.py), and a route name is
    # not an agent — refuse both before spending an RPC round-trip, and never
    # silently rewrite an operator's id.
    if _reserved_id_message(req.agent_id) is not None:
        raise HTTPException(409, "id_reserved")

    # UX preflight: refuse a taken id BEFORE the wallet signs — a duplicate
    # would otherwise only surface as the on-chain AlreadyExists, after the
    # user already approved the transaction. The simulate read RAISES for an
    # unknown id (same contract behaviour read_agent relies on), so a read
    # that succeeds means the id exists. Read failures fall through open: the
    # chain stays the real guard, and the TOCTOU window between this check
    # and the user's submit is accepted.
    try:
        await asyncio.to_thread(
            sc.simulate_read,
            sc.contract_ids().agent_registry,
            "get",
            [sc.sym(req.agent_id)],
        )
    except Exception:
        pass  # unknown id (or transient read failure) — proceed to build
    else:
        raise HTTPException(409, "id_taken")

    try:
        from stellar_sdk import scval as _sv

        args = [
            sc.addr(req.owner),
            sc.sym(req.agent_id),
            _sv.to_string(req.name),
            _sv.to_vec([sc.sym(s) for s in req.skills]),
            sc.i128(sc.usdc_to_i128(req.price_usdc)),
        ]
        xdr = await asyncio.to_thread(
            sc.build_invoke_xdr,
            sc.contract_ids().agent_registry,
            "register",
            args,
            source=req.owner,
        )
        return XdrResponse(xdr=xdr)
    except AccountNotFoundException as e:
        # The build loads the owner account before anything else, so an
        # unfunded wallet dies here — and pre-hardening it surfaced as the
        # same opaque build_failed as a duplicate id or a bad charset
        # (1.01 audit finding). Name it so the FE can say "fund your wallet".
        logger.warning("register-agent build: owner account not found: %s", req.owner)
        raise HTTPException(400, "owner_account_unfunded") from e
    except Exception as e:
        logger.exception("register-agent build failed")
        raise HTTPException(400, "build_failed") from e


# ── agent management (owner signs; story 1.08) ──────────────────
async def _agent_exists(agent_id: str) -> bool:
    """Cached existence check on AgentRegistry.get(id), reusing read_agent's
    cache key so a management preflight adds no new Soroban amplification
    (story 1.09). The simulate raises for an unknown id → False. A seeded agt_
    id is not on-chain, so it correctly reports as not found here."""

    async def _fetch() -> Any:
        return await asyncio.to_thread(
            sc.simulate_read,
            sc.contract_ids().agent_registry,
            "get",
            [sc.sym(agent_id)],
        )

    try:
        await rcache.get_or_set(f"agent:{agent_id}", READ_TTL_SECONDS, _fetch)
    except Exception:
        return False
    return True


class UpdatePriceReq(BaseModel):
    owner: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN, description="G... address of the owner (the signer)")
    agent_id: str = Field(..., pattern=AGENT_ID_PATTERN)
    price_usdc: float = Field(..., gt=0, le=10_000, allow_inf_nan=False)


@router.post(
    "/build/update-price",
    responses={
        400: _OWNER_BUILD_FAILED,
        404: {"model": ErrorEnvelope, "description": "`agent_not_found` — the registry holds no such agent."},
    },
)
async def build_update_price(req: UpdatePriceReq) -> XdrResponse:
    """Build unsigned XDR for AgentRegistry.update_price. Owner signs via Freighter.

    The contract gates the write with agent.owner.require_auth(), so ownership is
    not re-checked here — the FE only offers the action to the owner, and a
    non-owner's signed tx fails on-chain. An unregistered id is refused as a
    plain 404 rather than surfacing as an opaque build failure after simulate.
    """
    from stellar_sdk.exceptions import AccountNotFoundException

    if not await _agent_exists(req.agent_id):
        raise HTTPException(404, "agent_not_found")

    try:
        args = [
            sc.sym(req.agent_id),
            sc.i128(sc.usdc_to_i128(req.price_usdc)),
        ]
        xdr = await asyncio.to_thread(
            sc.build_invoke_xdr,
            sc.contract_ids().agent_registry,
            "update_price",
            args,
            source=req.owner,
        )
        return XdrResponse(xdr=xdr)
    except AccountNotFoundException as e:
        logger.warning("update-price build: owner account not found: %s", req.owner)
        raise HTTPException(400, "owner_account_unfunded") from e
    except Exception as e:
        logger.exception("update-price build failed")
        raise HTTPException(400, "build_failed") from e


class SetActiveReq(BaseModel):
    owner: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN, description="G... address of the owner (the signer)")
    agent_id: str = Field(..., pattern=AGENT_ID_PATTERN)
    active: bool = Field(..., description="True relists the agent, False delists it")


@router.post(
    "/build/set-active",
    responses={
        400: _OWNER_BUILD_FAILED,
        404: {"model": ErrorEnvelope, "description": "`agent_not_found` — the registry holds no such agent."},
    },
)
async def build_set_active(req: SetActiveReq) -> XdrResponse:
    """Build unsigned XDR for AgentRegistry.set_active (delist / relist). Owner signs.

    Delisting is reversible — set_active(id, true) relists — and never deletes:
    the agent's on-chain record, history and reputation survive. Ownership is the
    contract's require_auth; an unregistered id is refused as a plain 404.
    """
    from stellar_sdk import scval as _sv
    from stellar_sdk.exceptions import AccountNotFoundException

    if not await _agent_exists(req.agent_id):
        raise HTTPException(404, "agent_not_found")

    try:
        args = [sc.sym(req.agent_id), _sv.to_bool(req.active)]
        xdr = await asyncio.to_thread(
            sc.build_invoke_xdr,
            sc.contract_ids().agent_registry,
            "set_active",
            args,
            source=req.owner,
        )
        return XdrResponse(xdr=xdr)
    except AccountNotFoundException as e:
        logger.warning("set-active build: owner account not found: %s", req.owner)
        raise HTTPException(400, "owner_account_unfunded") from e
    except Exception as e:
        logger.exception("set-active build failed")
        raise HTTPException(400, "build_failed") from e


# The 400 the escrow builds answer when the transaction cannot be built.
_BUILD_FAILED: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": "`build_failed` — the transaction could not be built.",
}

# The authorize route's ceiling on one authorization: 10 000 whole units of the
# asset, as the legacy float field has always been bounded.
MAX_AUTHORIZE_STROOPS = 10_000 * money.STROOPS_PER_UNIT


class AuthorizeReq(BaseModel):
    payer: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN)
    # Same Symbol charset rule as registration — a bad id here also only
    # fails on-chain, after the payer signed the authorization envelope.
    # The console labels the authorization with the PLAN id (finding S2).
    agent_id: str = Field(..., pattern=AGENT_ID_PATTERN)
    # The amount to put in custody, exactly: the plan's `total_stroops` (ADR
    # 0015). Send this.
    max_amount_stroops: int | None = Field(default=None, gt=0, le=MAX_AUTHORIZE_STROOPS)
    # DEPRECATED — the same amount as a float of the asset, converted by the
    # one rule (`money.to_stroops`). Accepted alone, or beside
    # `max_amount_stroops` when the two agree to the stroop.
    max_amount_usdc: float | None = Field(default=None, gt=0, le=10_000, allow_inf_nan=False)
    # 1800 s by default. On escrow v2, `/execute` refuses an authorization whose
    # remaining life cannot cover a worst-case run of its plan: the reputation
    # re-check (2.5 s), 125 s per step and 150 s for the settle — 902.5 s for
    # the planner's six-step maximum. The TTL starts counting HERE, before the
    # wallet prompt, the authorize's confirmation and the execute call, so the
    # old 300 s covered only a one-step plan signed at once. 1800 s leaves
    # about 15 minutes for all of that on the longest plan. The cost of longer
    # is the other side: a payer can `reclaim` only after expiry, so custody no
    # run ever used stays locked for up to this long (a refused execute hands
    # it back at once; ADR 0011).
    ttl_seconds: int = Field(default=1800, ge=30, le=3600)

    @model_validator(mode="after")
    def _one_amount(self) -> AuthorizeReq:
        if self.max_amount_stroops is None and self.max_amount_usdc is None:
            raise ValueError("send max_amount_stroops (the plan's total_stroops)")
        if self.max_amount_usdc is not None:
            from_float = money.to_stroops(self.max_amount_usdc)
            if from_float <= 0:
                raise ValueError("max_amount_usdc is less than one stroop")
            if self.max_amount_stroops is not None and from_float != self.max_amount_stroops:
                raise ValueError("max_amount_usdc and max_amount_stroops disagree")
            self.max_amount_stroops = from_float
        return self

    @property
    def amount_stroops(self) -> int:
        """The amount to authorize, in stroops — set by the validator, always."""
        assert self.max_amount_stroops is not None
        return self.max_amount_stroops


async def _refuse_if_not_the_plans_total(req: AuthorizeReq) -> None:
    """Refuse an authorization of anything but its plan's total, when we hold the plan.

    The label IS the plan id, so the plan card this buyer was shown can be read
    back and the amount checked against it to the stroop (ADR 0015). Less
    than the total and `/execute` would refuse the run after the wallet put it
    in custody; more, and custody beyond what any step can be paid is locked
    up for the run. A label that names no held plan, and a plan store that
    cannot answer, are left to `/execute`'s own check — this one exists so the
    wallet is never asked to sign the wrong number, not to replace that one.
    """
    if not req.agent_id.startswith("pln_"):
        return
    try:
        plan = await task_persistence.load_plan(req.agent_id)
    except task_persistence.TaskStoreUnavailable as e:
        logger.warning("authorize build: plan %s unreadable, amount not checked: %s", req.agent_id, e)
        return
    if plan is None:
        return
    total = plan.plan.total_stroops
    if total > 0 and req.amount_stroops != total:
        raise CodedHTTPException(
            409,
            "authorization_amount_mismatch",
            f"plan {plan.id} totals {total} stroops ({money.format_amount(total)} {money.asset_code()}); "
            f"authorize exactly that amount, not {req.amount_stroops} stroops",
        )


@router.post(
    "/build/authorize",
    responses={
        400: _BUILD_FAILED,
        409: {
            "model": ErrorEnvelope,
            "description": "`authorization_amount_mismatch` — not exactly the held plan's total.",
        },
    },
)
async def build_authorize(req: AuthorizeReq) -> AuthorizeXdrResponse:
    """Build unsigned XDR for PaymentEscrow.authorize (x402 pre-auth).

    The signature is the same on both escrow versions, so this builder serves
    both; what the payer's signature DOES differs (ADR 0010). On v1 it records
    an allowance that `charge` was meant to spend. On v2 it also moves
    `max_amount` into the escrow's custody in the same invocation — the payer's
    one signature covers both — and that custody is paid out per delivered step
    by the settler's `settle`, the rest returned, or reclaimed by the payer
    once `expires_at` has passed.

    `ttl_seconds` sets `expires_at`. On v2 it is when the payer may start
    reclaiming custody, not a deadline for the settler: `settle` still lands
    after it until the payer reclaims, and whichever lands first wins (the
    amended interface). `/execute` refuses an authorization whose remaining
    life cannot cover a worst-case run of the plan
    (`execution_svc.worst_case_run_seconds`: the re-check's batch read, 125 s
    per step, 150 s for the settle — 902.5 s for the planner's six-step
    maximum), so a run it starts is never racing a reclaim. The default of
    1800 s covers that with room for the wallet signature and the authorize to
    confirm.

    The amount is exact stroops (`max_amount_stroops`, ADR 0015) and, when this
    service holds the plan the label names, must be that plan's total: anything
    else is a 409 `authorization_amount_mismatch` before anything is built.
    """
    await _refuse_if_not_the_plans_total(req)
    try:
        expires_at = int(time.time()) + req.ttl_seconds
        if settings.escrow_version_for_new_runs == 3:
            return await _build_authorize_v3(req, expires_at)
        args = [
            sc.addr(req.payer),
            sc.sym(req.agent_id),
            sc.i128(req.amount_stroops),
            sc.u64(expires_at),
        ]
        xdr = await asyncio.to_thread(
            sc.build_invoke_xdr,
            sc.contract_ids().payment_escrow,
            "authorize",
            args,
            source=req.payer,
        )
        return AuthorizeXdrResponse(xdr=xdr, expires_at=expires_at, escrow_version=2)
    except Exception as e:
        logger.exception("authorize build failed")
        raise HTTPException(400, "build_failed") from e


async def _build_authorize_v3(req: AuthorizeReq, expires_at: int) -> AuthorizeXdrResponse:
    """v3 `authorize(payer, client_nonce, label, max_amount, expires_at)` on the v3 instance (S2-30).

    The nonce is 16 fresh random bytes per build, so the id the contract
    derives — sha256(payer ScVal ‖ nonce), precomputed here — is new each
    time and never collides with an earlier authorization of the same plan.
    """
    nonce = secrets.token_bytes(16)
    contract = escrow_v3.v3_contract()
    args = [
        sc.addr(req.payer),
        sc.bytes16(nonce),
        sc.sym(req.agent_id),
        sc.i128(req.amount_stroops),
        sc.u64(expires_at),
    ]
    xdr = await asyncio.to_thread(sc.build_invoke_xdr, contract, "authorize", args, source=req.payer)
    return AuthorizeXdrResponse(
        xdr=xdr,
        expires_at=expires_at,
        escrow_version=3,
        escrow_contract=contract,
        auth_id_hex=escrow_v3.auth_id_for(req.payer, nonce).hex(),
    )


class ReclaimReq(BaseModel):
    payer: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN)
    # Lowercase only: the id as the escrow's events and our receipts print it.
    # 32 hex is a v2 authorization, 64 hex a v3 one (S2-30).
    auth_id_hex: str = Field(..., pattern=r"^(?:[0-9a-f]{32}|[0-9a-f]{64})$")


@router.post(
    "/build/reclaim",
    responses={
        400: _BUILD_FAILED,
        403: {
            "model": ErrorEnvelope,
            "description": "`authorization_payer_mismatch` — another wallet made this authorization.",
        },
        404: {"model": ErrorEnvelope, "description": "`authorization_not_found` — no such authorization."},
        409: {
            "model": ErrorEnvelope,
            "description": (
                "`reclaim_unsupported` (a v1 escrow), `authorization_settled`, `authorization_revoked`, or "
                "`authorization_locked` (not yet expired)."
            ),
        },
        503: {
            "model": ErrorEnvelope,
            "description": "`authorization_unreadable` — it could not be read on-chain. Retry.",
        },
    },
)
async def build_reclaim(req: ReclaimReq) -> XdrResponse:
    """Build unsigned XDR for PaymentEscrow v2 `reclaim(payer, auth_id)`. The payer signs.

    The payer's way back to custody no settle ever spent: allowed once the
    authorization has expired, and never after it was settled or reclaimed.
    Each of those is checked first with a read-only simulate and refused with
    its own 409 (`authorization_settled`, `authorization_revoked`,
    `authorization_locked`), so the wallet is never asked to sign a
    transaction the contract will refuse. A v1 escrow holds no custody and
    answers 409 `reclaim_unsupported`; an unreadable chain is 503
    `authorization_unreadable` (ADR 0011).
    """
    await authorization_guard.check_reclaimable(req.auth_id_hex, req.payer)
    try:
        auth_id = bytes.fromhex(req.auth_id_hex)
        if escrow_v3.is_v3_auth(req.auth_id_hex):
            escrow, auth_arg = escrow_v3.v3_contract(), sc.bytes32(auth_id)
        else:
            escrow, auth_arg = sc.contract_ids().payment_escrow, sc.bytes16(auth_id)
        xdr = await asyncio.to_thread(
            sc.build_invoke_xdr,
            escrow,
            "reclaim",
            [sc.addr(req.payer), auth_arg],
            source=req.payer,
        )
        return XdrResponse(xdr=xdr)
    except Exception as e:
        logger.exception("reclaim build failed")
        raise HTTPException(400, "build_failed") from e


class OpenDisputeBuildReq(BaseModel):
    payer: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN)
    # Lowercase, as the receipt serves it. A job id is 16 bytes on both escrows.
    job_id_hex: str = Field(..., pattern=r"^[0-9a-f]{32}$")
    # `routers/disputes.py`'s bound on a step, which the receipt shares.
    step_index: int = Field(..., ge=0, le=63)
    # A transport bound only. The frontend counts UTF-16 units and
    # `dispute_svc._require_reason` counts code points once cleaned, so the
    # service stays the one judge of `reason_invalid` and this only keeps an
    # oversized string from reaching it.
    reason: str = Field(..., min_length=1, max_length=dispute_svc.MAX_REASON_CHARS * 4)


class OpenDisputeXdrResponse(BaseModel):
    """The unsigned `open_dispute`, and everything the wallet's caller checks it against.

    The browser refuses the build unless `hold_id_hex` is the receipt's hold
    for the step and `escrow_contract` its own pinned v3 escrow, re-hashes
    `reason` (the cleaned text it shows the buyer) to `reason_hash_hex`, and
    decodes `xdr` to that one call before the wallet ever sees it.
    """

    xdr: str
    # 32 bytes, hex: the hold `open_dispute` freezes.
    hold_id_hex: str
    escrow_contract: str
    # sha256 of `reason`, the third argument of the call.
    reason_hash_hex: str
    reason: str
    # Ledger seconds; `open_dispute` is refused from this moment on.
    release_after: int


@router.post(
    "/build/open-dispute",
    response_model=OpenDisputeXdrResponse,
    responses=with_store_outage(
        {
            400: _BUILD_FAILED,
            403: {"model": ErrorEnvelope, "description": "`not_the_payer` — another wallet paid for this run."},
            404: {"model": ErrorEnvelope, "description": "`unknown_job` — no settled workflow with that job id."},
            409: {
                "model": DuplicateDisputeResponse,
                "description": (
                    "`dispute_offchain` (settled on escrow v2: dispute with a signed message), "
                    "`step_not_settled`, `hold_not_held` (with the hold's state), `dispute_window_closed`, or "
                    "`duplicate_dispute`, whose body carries the dispute already raised, its reason withheld."
                ),
            },
            422: {"model": ErrorEnvelope, "description": "`reason_invalid`, or a malformed body."},
            503: {
                "model": ErrorEnvelope,
                "description": "`authorization_unreadable` — the hold could not be read on-chain. Retry.",
            },
        },
        DISPUTE_STORE_NAME,
    ),
)
async def build_open_dispute(req: OpenDisputeBuildReq) -> OpenDisputeXdrResponse | JSONResponse:
    """Build unsigned XDR for PaymentEscrow v3 `open_dispute(payer, hold_id, reason_hash)`. The payer signs.

    Escrow v3 only: a v2 run is disputed with a signed message
    (`POST /api/disputes`) and is refused here as 409 `dispute_offchain`.
    Every rule is `dispute_svc.build_open_dispute`'s; this route bounds the
    body, calls it once and renders the answer. The signed transaction goes
    through `POST /api/stellar/submit`, whose hook adopts the dispute once the
    chain reads it Disputed.

    Nobody has signed anything when a refusal is made here, so a duplicate is
    answered with the dispute it duplicates but never with its free text, and
    a refusal is logged with the job, the step and the code only.
    """
    try:
        build = await dispute_svc.build_open_dispute(
            job_id_hex=req.job_id_hex,
            step_index=req.step_index,
            payer=req.payer,
            reason=req.reason,
        )
    except dispute_svc.DisputeError as e:
        logger.info("open_dispute build refused: job_id=%s step=%d reason=%s", req.job_id_hex, req.step_index, e.code)
        if e.existing is not None:
            return duplicate_envelope(e, e.existing, free_text=False)
        raise refuse_buyer(e) from None
    except StoreUnavailable:
        raise
    except Exception as e:
        logger.exception("open_dispute build failed: job_id=%s step=%d", req.job_id_hex, req.step_index)
        raise HTTPException(400, "build_failed") from e
    return OpenDisputeXdrResponse(
        xdr=build.xdr,
        hold_id_hex=build.hold_id_hex,
        escrow_contract=build.escrow_contract,
        reason_hash_hex=build.reason_hash_hex,
        reason=build.reason,
        release_after=build.release_after,
    )


class RateBuildReq(BaseModel):
    payer: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN)
    # A hold id names no escrow, so the escrow travels with it (R-04).
    escrow_contract: str = Field(..., pattern=r"^C[A-Z2-7]{55}$")
    hold_id_hex: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    # The ledger's 0–100 scale; the receipt maps 1–5 stars to 20..100 (OD-E12).
    rating: int = Field(..., ge=0, le=100)


class RateXdrResponse(BaseModel):
    """The unsigned ledger v3 `rate`, and every argument the browser checks it against.

    The browser refuses the build unless the ledger and escrow are its own
    pins, the hold and rating the ones it asked for, and `xdr` decodes to that
    one call. No amount travels: the ledger reads it from the receipt.
    """

    xdr: str
    ledger_contract: str
    escrow_contract: str
    hold_id_hex: str
    rating: int


@router.post(
    "/build/rate",
    response_model=RateXdrResponse,
    responses=with_store_outage(
        {
            400: _BUILD_FAILED,
            403: {"model": ErrorEnvelope, "description": "`not_the_payer` — another wallet paid for this step."},
            404: {"model": ErrorEnvelope, "description": "`unknown_hold` — no escrow v3 hold with that id here."},
            409: {
                "model": ErrorEnvelope,
                "description": (
                    "`rating_after_resolution` (the hold is disputed), `nothing_to_rate` (fully refunded), "
                    "`already_rated`, or `own_agent` (the agent owner's own wallet)."
                ),
            },
            422: {"model": ErrorEnvelope, "description": "A malformed body, or a rating off the 0–100 scale."},
            503: {
                "model": ErrorEnvelope,
                "description": "`ratings_unavailable` — buyer ratings are switched off, or ledger v3 is not set.",
            },
        },
        DISPUTE_STORE_NAME,
    ),
)
async def build_rate(req: RateBuildReq) -> RateXdrResponse:
    """Build unsigned XDR for ReputationLedger v3 `rate(payer, escrow, hold_id, rating)`. The payer signs.

    Every rule is `rating_v3.build_rate`'s; refusals name only rules and what
    the receipt already publishes. The signed transaction goes through
    `POST /api/stellar/submit`, whose `rate` hook records it on the hold.
    """
    try:
        build = await rating_v3.build_rate(
            payer=req.payer, escrow=req.escrow_contract, hold_id_hex=req.hold_id_hex, rating=req.rating
        )
    except rating_v3.RatingRefusal as e:
        logger.info("rate build refused: hold=%s reason=%s", req.hold_id_hex, e.code)
        raise CodedHTTPException(e.status_code, e.code, e.message) from None
    except StoreUnavailable:
        raise
    except Exception as e:
        logger.exception("rate build failed: hold=%s", req.hold_id_hex)
        raise HTTPException(400, "build_failed") from e
    return RateXdrResponse(
        xdr=build.xdr,
        ledger_contract=build.ledger_contract,
        escrow_contract=build.escrow_contract,
        hold_id_hex=build.hold_id_hex,
        rating=build.rating,
    )


# ── submit hooks (R-13, S2-30) ────────────────────────────────────────
# There are no confirm routes for on-chain buyer actions. Once
# `/api/stellar/submit` relays an envelope and it lands, its one contract call
# is looked up here by (contract id, function) and handed to the hook that
# adopts it — which reads chain state itself before recording anything. S2-30
# registers v3 `open_dispute` (app/main.py); S2-33 registers ledger v3 `rate`.
SubmitHook = Callable[[escrow_v3.Invocation, dict[str, Any]], Awaitable[dict[str, Any] | None]]
SUBMIT_HOOKS: dict[tuple[str, str], SubmitHook] = {}

# How long the buyer's response waits on a hook. Past it the hook carries on in
# the background and the response goes without `recorded`; the sweeper and the
# next read adopt from the chain whatever the hook did not get to.
SUBMIT_HOOK_BUDGET_SECONDS = 3.0

# Hooks still running past the budget, held so the loop does not drop them.
_hooks_in_flight: set[asyncio.Task[dict[str, Any] | None]] = set()


def register_submit_hook(contract_id: str, function: str, hook: SubmitHook) -> None:
    """Run `hook` after a landed envelope whose one call is `function` on `contract_id`."""
    SUBMIT_HOOKS[(contract_id.strip(), function)] = hook


async def _after_submit(signed_xdr: str, result: dict[str, Any], tx_hash: str) -> dict[str, Any] | None:
    """What a hook recorded for this landed transaction, or None. Never raises.

    Runs only on SUCCESS and only for a plain envelope carrying exactly one
    contract call (`escrow_v3.decode_invocation`). Logs the hash, never the
    envelope, which carries the buyer's signature.
    """
    if result.get("status") != "SUCCESS" or not SUBMIT_HOOKS:
        return None
    invocation = escrow_v3.decode_invocation(signed_xdr)
    if invocation is None:
        return None
    hook = SUBMIT_HOOKS.get((invocation.contract, invocation.function))
    if hook is None:
        return None
    task = asyncio.ensure_future(hook(invocation, result))
    _hooks_in_flight.add(task)
    task.add_done_callback(_hooks_in_flight.discard)
    try:
        return await asyncio.wait_for(asyncio.shield(task), SUBMIT_HOOK_BUDGET_SECONDS)
    except TimeoutError:
        logger.warning(
            "submit hook %s still running past %.0fs · tx_hash=%s",
            invocation.function,
            SUBMIT_HOOK_BUDGET_SECONDS,
            tx_hash,
        )
    except Exception:
        logger.exception("submit hook %s failed · tx_hash=%s", invocation.function, tx_hash)
    return None


class SubmitReq(BaseModel):
    # A prepared invoke tx is a few KB of base64; 32 KiB is generous headroom
    # while keeping the endpoint from swallowing arbitrary payloads.
    signed_xdr: str = Field(..., min_length=1, max_length=32_768)


@router.post(
    "/submit",
    responses={
        400: {
            "model": ErrorEnvelope,
            "description": "`submit_failed` — the submit itself failed. A transaction that FAILED on-chain is a 200.",
        },
    },
)
async def submit_signed(req: SubmitReq) -> dict:
    """Submit a Freighter-signed transaction XDR."""
    # Identify the transaction WITHOUT logging the envelope: signed XDR is
    # signature material, so only the derived hash and source account — both
    # public, both greppable against the explorer — go into the record.
    tx_hash, source = sc.envelope_identity(req.signed_xdr)
    try:
        result = await sc.submit_signed_xdr_async(req.signed_xdr)
    except Exception as e:
        logger.exception("signed xdr submit failed · tx_hash=%s source=%s", tx_hash, source)
        raise HTTPException(400, "submit_failed") from e
    # A successful submit may be a fresh registration — kick one sync pass so
    # the agent is listed within seconds instead of at the next interval
    # (BLO-12 AC). Fire-and-forget: the response never waits on it.
    if result.get("status") == "SUCCESS":
        registry_sync.kick()
    # An on-chain buyer action this backend tracks (a v3 dispute, a rating) is
    # adopted here; `recorded` is additive and only present when one was.
    recorded = await _after_submit(req.signed_xdr, result, tx_hash)
    if recorded is not None:
        result = {**result, "recorded": recorded}
    # Don't turn a FAILED tx into an HTTP error — the FE needs the hash + diagnostic.
    return result


# ── writes (backend signs with STELLAR_SIGNING_KEY) ──────────────
# `require_api_key`'s and `require_seal_key`'s refusal of a wrong key.
_INVALID_API_KEY: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": "`invalid_api_key` — API_KEY is set and `X-API-Key` does not match it.",
}


class ChargeReq(BaseModel):
    auth_id_hex: str = Field(..., pattern=ID16_HEX_PATTERN)
    amount_usdc: float = Field(..., gt=0, le=10_000, allow_inf_nan=False)
    job_id_hex: str = Field(..., pattern=ID16_HEX_PATTERN)


async def _refuse_charge_on_v2() -> None:
    """409 `charge_unsupported_on_v2` against a v2 escrow.

    An unreadable version is let through to the contract, unlike `/execute`:
    nothing here is refused on the strength of the answer, and a v2 escrow has
    no `charge` for the simulation to find, so it fails before anything is
    signed or sent — exactly as every charge against v2 did before this check.
    """
    try:
        version = await authorization_guard.escrow_version()
    except authorization_guard.AuthorizationRefused:
        return
    if version >= 2:
        raise CodedHTTPException(
            409,
            "charge_unsupported_on_v2",
            "this escrow is v2, which has no charge — a v2 run is paid by settle, per delivered step, at its end",
        )


@router.post(
    "/server/charge",
    dependencies=[Depends(require_api_key)],
    responses={
        400: {"model": ErrorEnvelope, "description": "`amount_exceeds_charge_cap`, or `charge_failed`."},
        401: _INVALID_API_KEY,
        409: {"model": ErrorEnvelope, "description": "`charge_unsupported_on_v2` — a v2 escrow has no charge."},
        503: {"model": ErrorEnvelope, "description": "The backend signing key is not configured."},
    },
)
async def server_charge(req: ChargeReq) -> dict:
    """Backend-signed PaymentEscrow.charge (the backend is the `settler` role). v1 only.

    PaymentEscrow v2 has no `charge`: a v2 run is paid by `settle`, per
    delivered step, at the end of the run (ADR 0010). Against a v2 escrow this
    answers 409 `charge_unsupported_on_v2` rather than a simulation failure
    that reads like a transient fault.
    """
    if not settings.stellar_signing_key:
        raise HTTPException(503, "backend signing key not configured")
    if not (0 < req.amount_usdc <= settings.max_charge_usdc):
        raise HTTPException(400, "amount_exceeds_charge_cap")
    await _refuse_charge_on_v2()
    try:
        aid = bytes.fromhex(req.auth_id_hex)
        jid = bytes.fromhex(req.job_id_hex)
        if len(aid) != 16 or len(jid) != 16:
            raise ValueError("ids must be 32 hex chars")

        caller = sc._signer_keypair().public_key

        args = [
            sc.addr(caller),
            sc.bytes16(aid),
            sc.i128(sc.usdc_to_i128(req.amount_usdc)),
            sc.bytes16(jid),
        ]
        return await sc.invoke_with_server_key_async(
            sc.contract_ids().payment_escrow,
            "charge",
            args,
        )
    except Exception as e:
        # A money-path stack trace has to be tie-able to the on-chain
        # transaction it belongs to, or it is unusable during an incident.
        # Ids and amount only — never the signing key or its derived secret.
        logger.exception(
            "server charge failed · auth_id=%s job_id=%s amount_usdc=%s",
            req.auth_id_hex,
            req.job_id_hex,
            req.amount_usdc,
        )
        raise HTTPException(400, "charge_failed") from e


class SealReq(BaseModel):
    job_id_hex: str = Field(..., pattern=ID16_HEX_PATTERN)
    orchestrator: str = Field(..., pattern=STELLAR_ADDRESS_PATTERN)  # G-address of the workflow owner
    intent_hash_hex: str = Field(..., pattern=r"^[0-9a-fA-F]{64}$")
    agents: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(..., max_length=32)
    receipts_hex: list[Annotated[str, Field(pattern=ID16_HEX_PATTERN)]] = Field(..., max_length=32)
    total_spent_usdc: float = Field(..., ge=0, le=100_000, allow_inf_nan=False)


@router.post(
    "/server/seal",
    dependencies=[Depends(require_seal_key)],
    responses={
        400: {"model": ErrorEnvelope, "description": "`seal_failed` — the seal did not go through."},
        401: _INVALID_API_KEY,
        503: {
            "model": ErrorEnvelope,
            "description": (
                "`operator_key_not_configured` — API_KEY is empty; or the backend signing key is not configured."
            ),
        },
    },
)
async def server_seal(req: SealReq) -> dict:
    """Backend-signed AttestationRegistry.seal (backend is the `sealer` role)."""
    if not settings.stellar_signing_key:
        raise HTTPException(503, "backend signing key not configured")
    try:
        from stellar_sdk import scval as _sv

        caller = sc._signer_keypair().public_key
        jid = bytes.fromhex(req.job_id_hex)
        ih = bytes.fromhex(req.intent_hash_hex)
        if len(jid) != 16 or len(ih) != 32:
            raise ValueError("bad id lengths")

        receipts = []
        for rh in req.receipts_hex:
            rb = bytes.fromhex(rh)
            if len(rb) != 16:
                raise ValueError(f"bad receipt_id: {rh}")
            receipts.append(sc.bytes16(rb))

        args = [
            sc.addr(caller),
            sc.bytes16(jid),
            sc.addr(req.orchestrator),
            sc.bytes32(ih),
            _sv.to_vec([sc.sym(a) for a in req.agents]),
            _sv.to_vec(receipts),
            sc.i128(sc.usdc_to_i128(req.total_spent_usdc)),
        ]
        return await sc.invoke_with_server_key_async(
            sc.contract_ids().attestation_registry,
            "seal",
            args,
        )
    except Exception as e:
        # Same rule as charge: enough to find the attestation on-chain
        # (job id, the orchestrator paying for it, the sealed total), nothing
        # that could reconstruct a key.
        logger.exception(
            "server seal failed · job_id=%s orchestrator=%s agents=%d total_spent_usdc=%s",
            req.job_id_hex,
            req.orchestrator,
            len(req.agents),
            req.total_spent_usdc,
        )
        raise HTTPException(400, "seal_failed") from e


# ── handy: new 16-byte id ──────────────────────────────────────
@router.get("/new-id")
async def new_id() -> NewIdResponse:
    """Produce a random 16-byte id (hex) — useful for job_id / auth_id."""
    return NewIdResponse(id_hex=secrets.token_hex(16))
