"""Operator endpoint binding — story 2.01 (see docs/decisions/0003).

Binds an operator-hosted HTTPS endpoint to an on-chain agent id, authorised by
a signature from the wallet the AgentRegistry names as that agent's owner.

Revocation runs the same way in reverse: `DELETE /{agent_id}/bind` takes its own
challenge, its own domain-separated message and its own single-use nonce, so the
operator who bound an endpoint can also stop work being dispatched to it. That
route is the only mechanism there is — `AgentRegistry.set_active(id, false)`
marks an agent offline in the marketplace mirror, and the failure tracker only
logs; neither removes an endpoint from routing.

The wallet signature IS the credential — no API key, no password, no account
(SOW Deliverable 1's premise). That is why the write routes are public:
`require_api_key` guards the routes where the *backend* spends its own key, and
a shared secret cannot express "this caller owns *this* agent" anyway. Gating
them would also be a no-op on the demo, where API_KEY is unset.

The order of checks in `bind` is load-bearing, not stylistic; see its docstring.
`unbind` follows the same order with the endpoint-shaped steps removed.
"""

from __future__ import annotations

import base64
import logging
import secrets
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

from ..config import settings
from ..schemas import AGENT_ID_PATTERN
from ..security import ErrorEnvelope
from ..services import admission, agent_manifest, external_binding, manifest_store, operator_readiness
from ..services.binding_registry import note_bound, note_unbound
from ..services.binding_store import STORE_NAME, get_binding_store
from ..services.endpoint_policy import EndpointPolicyError, resolve_and_check, validate_endpoint_url
from ..services.external_binding import OwnerLookupError
from ..services.store_errors import with_store_outage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["binding"])

# An ed25519 signature is exactly 64 bytes; base64 of that is 88 characters.
# Bounded at the edge so a megabyte of "signature" is rejected before decode.
_SIGNATURE_BYTES = 64

# What `_require_owner` answers, on every route that resolves the agent's owner.
_OWNER_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorEnvelope, "description": "`agent_not_found` — the registry names no owner for this agent id."},
    503: {
        "model": ErrorEnvelope,
        "description": "`registry_unavailable` — the owner could not be read on-chain. Retry.",
    },
}


class BindChallengeReq(BaseModel):
    # The endpoint is part of the signed message (ADR 0003 D3), so it must be
    # supplied when the challenge is minted — not first seen at bind time.
    endpoint_url: str = Field(..., min_length=8, max_length=2048)


class BindChallengeResponse(BaseModel):
    agent_id: str
    nonce: str
    # The exact string the wallet must sign. Returned rather than assembled
    # client-side so the format can version without shipping a new frontend.
    message: str
    expires_at: float
    ttl_seconds: int


class BindReq(BaseModel):
    endpoint_url: str = Field(..., min_length=8, max_length=2048)
    # Upper bound only. A lower bound here would be caught by Pydantic and
    # answered as the generic `validation_error`, which is exactly the code the
    # frontend cannot map to an inline field error — so the *shape* of the
    # signature is settled by the handler instead, which can answer the stable
    # `signature_malformed`. max_length still bounds the decode: 256 chars is
    # ~4x an ed25519 signature's 88, so nothing useful is truncated.
    signature: str = Field(..., min_length=1, max_length=256, description="base64 ed25519 signature")


class BindingResponse(BaseModel):
    agent_id: str
    endpoint_url: str
    owner: str
    bound_at: float
    replaced: bool


class UnbindChallengeResponse(BaseModel):
    """Same shape as BindChallengeResponse, declared separately so the schema
    the console generates names the flow it belongs to — the two messages are
    NOT interchangeable and a shared model would suggest they were."""

    agent_id: str
    nonce: str
    # `orizon-unbind:v1:{agent_id}:{nonce}` — no endpoint; see
    # external_binding.unbinding_message for why.
    message: str
    expires_at: float
    ttl_seconds: int


class UnbindReq(BaseModel):
    # No endpoint_url: an unbind revokes whatever is bound, and the operator of
    # a compromised host may not be able to name it. `BindReq.signature`'s
    # bounds, verbatim and for its reasons.
    signature: str = Field(..., min_length=1, max_length=256, description="base64 ed25519 signature")


class UnbindResponse(BaseModel):
    agent_id: str
    owner: str
    # False when the agent had no binding to revoke. Not an error — see
    # `unbind` — but the operator is told which of the two happened, because
    # "your compromised host is no longer being dispatched to" and "it already
    # was not" are different pieces of news.
    was_bound: bool
    # The tombstone's own timestamp (2.01 AC-6), or None when nothing was
    # revoked. Deliberately not the request's clock: reporting a time for an
    # event that never happened would put a fiction in the operator's audit
    # trail.
    unbound_at: float | None
    # The revoked URL is NOT returned. `read_binding` discloses a full URL only
    # to the operator API key, and adding a second disclosure path behind a
    # different gate is how those two rules drift apart. The accept log records
    # it server-side, which is where the audit trail lives anyway.


class EndpointCheckResponse(BaseModel):
    allowed: bool
    rule: str | None = None
    message: str | None = None


class ReadinessStep(BaseModel):
    key: Literal["registered", "active", "bound", "reachable", "routable", "first_run", "first_settlement"]
    status: Literal["done", "todo", "failed", "unknown"]
    detail: str
    # The concrete next thing to do; always set on `todo` and `failed`.
    action: str | None
    # `registered`: {"explorer"} (the owner's account); `first_settlement`:
    # {"tx_hash", "explorer"}. Null elsewhere. Never an endpoint URL or host.
    evidence: dict[str, str] | None


class ReadinessResponse(BaseModel):
    """Frozen contract (story 5.02): all seven steps, always, in this order."""

    agent_id: str
    # Unix seconds the answer was computed — up to ~30 s before the request,
    # because the answer is cached per agent.
    checked_at: int
    # registered, active, bound, reachable and routable are all `done`.
    ready: bool
    steps: list[ReadinessStep]


def _host(url: str) -> str:
    """Host for a log line. Refusals log the host, never the full URL: the URL
    is attacker-controlled text landing in an operator's log viewer."""
    try:
        return urlsplit(url).hostname or "-"
    except ValueError:
        return "-"


def _is_operator(x_api_key: str | None) -> bool:
    """True for a caller holding the configured operator key.

    Deliberately NOT `require_api_key`: that dependency is a *no-op* while
    API_KEY is unset, which is the public-demo default — using it here would
    make every anonymous caller an operator and disclose every bound URL. With
    no key configured, nobody is privileged and the full URL is simply never
    disclosed.
    """
    expected = settings.api_key
    if not expected or x_api_key is None:
        return False
    return secrets.compare_digest(x_api_key.encode("utf-8", "ignore"), expected.encode("utf-8"))


async def _require_owner(agent_id: str) -> str:
    """The agent's on-chain owner, or the right HTTP error.

    Fail **closed**, inverting this repo's usual convention: `_agent_exists`
    and friends return a soft False on any exception because the chain still
    guards what follows. Nothing guards this — the owner read *is* the
    authorization — so an unreadable chain must be a retryable 503, never a
    404 ("we know it does not exist") and certainly never "owner unknown,
    proceed".
    """
    try:
        owner = await external_binding.resolve_owner(agent_id)
    except OwnerLookupError:
        # "binding" rather than "bind": three routes reach this helper now — the
        # two challenge mints and the unbind — so naming one of them would
        # misattribute the refusal in the log.
        logger.warning("binding refused: agent_id=%s reason=registry_unavailable", agent_id)
        raise HTTPException(503, "registry_unavailable") from None
    if owner is None:
        raise HTTPException(404, "agent_not_found")
    return owner


def _check_policy(agent_id: str, endpoint_url: str, stage: str) -> None:
    """Apply the pure SSRF rules, or 422. Logs the rule, which is what makes
    AC-4's "naming the rule" assertable server-side as well as in the API."""
    try:
        validate_endpoint_url(endpoint_url)
    except EndpointPolicyError as e:
        logger.warning(
            "%s refused: agent_id=%s reason=endpoint_not_allowed rule=%s host=%s",
            stage,
            agent_id,
            e.rule,
            _host(endpoint_url),
        )
        raise HTTPException(422, "endpoint_not_allowed") from None


# Declared before any "/{agent_id}/..." route, and as a three-segment path, so
# it can never be captured as an agent id — `GET /api/agents/{agent_id}` in
# app/routers/agents.py has no pattern constraint and would otherwise swallow
# a two-segment spelling regardless of router registration order.
@router.get("/bind/endpoint-check", summary="Preflight an endpoint URL")
async def endpoint_check(url: Annotated[str, Query(min_length=1, max_length=2048)]) -> EndpointCheckResponse:
    """Advisory: would this URL be accepted? Pure — no DNS, no outbound request.

    Exists so the form can show an inline field error with the reason instead
    of a bare 422, the same trade `agent_id_available` makes for agent ids.
    """
    try:
        validate_endpoint_url(url)
    except EndpointPolicyError as e:
        return EndpointCheckResponse(allowed=False, rule=e.rule, message=str(e))
    return EndpointCheckResponse(allowed=True)


@router.post(
    "/{agent_id}/unbind/challenge",
    summary="Mint an unbind challenge to sign",
    responses={
        **_OWNER_RESPONSES,
        503: {
            "model": ErrorEnvelope,
            "description": (
                "`registry_unavailable` — the owner could not be read on-chain; or `challenge_capacity_unbind` — "
                "every unbind challenge slot is live. Retry."
            ),
        },
    },
)
async def unbind_challenge(
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
) -> UnbindChallengeResponse:
    """Issue the nonce and the exact message the agent's owner must sign to
    revoke the binding.

    No request body: an unbind names no endpoint (see
    `external_binding.unbinding_message`), so there is nothing to supply.

    The chain read comes first for `bind_challenge`'s reason — the bounded
    challenge table may only ever hold real agent ids — and it has a second
    consequence here worth stating: an agent the registry cannot name an owner
    for cannot be unbound, because there is nobody to prove the revocation
    against. The deployed AgentRegistry has no way to remove an agent, so a
    binding cannot be orphaned this way today; if one ever gains it, the removal
    entrypoint has to revoke the binding as part of the same change rather than
    leave an endpoint nobody can detach.
    """
    await _require_owner(agent_id)

    nonce, expires_at = external_binding.issue_unbind_challenge(agent_id)
    # The nonce is a live single-use credential for its whole window: returned
    # to the caller, never written to a log.
    logger.info("unbind challenge issued: agent_id=%s", agent_id)
    return UnbindChallengeResponse(
        agent_id=agent_id,
        nonce=nonce,
        message=external_binding.unbinding_message(agent_id, nonce),
        expires_at=expires_at,
        ttl_seconds=external_binding.CHALLENGE_TTL_SECONDS,
    )


@router.post(
    "/{agent_id}/bind/challenge",
    summary="Mint a binding challenge to sign",
    responses={
        **_OWNER_RESPONSES,
        422: {
            "model": ErrorEnvelope,
            "description": "`endpoint_not_allowed` — the endpoint fails the endpoint policy; or invalid input.",
        },
        503: {
            "model": ErrorEnvelope,
            "description": (
                "`registry_unavailable` — the owner could not be read on-chain; or `challenge_capacity_bind` — "
                "every bind challenge slot is live. Retry."
            ),
        },
    },
)
async def bind_challenge(
    body: BindChallengeReq,
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
) -> BindChallengeResponse:
    """Issue the nonce and the exact message the agent's owner must sign."""
    _check_policy(agent_id, body.endpoint_url, "challenge")
    # Refuse to mint for an id that is not on-chain, so the bounded challenge
    # table can only ever hold real agent ids.
    await _require_owner(agent_id)

    nonce, expires_at = external_binding.issue_challenge(agent_id, body.endpoint_url)
    # The nonce is a live single-use credential for its whole window: it is
    # returned to the caller and never written to a log.
    logger.info("binding challenge issued: agent_id=%s host=%s", agent_id, _host(body.endpoint_url))
    return BindChallengeResponse(
        agent_id=agent_id,
        nonce=nonce,
        message=external_binding.binding_message(agent_id, body.endpoint_url, nonce),
        expires_at=expires_at,
        ttl_seconds=external_binding.CHALLENGE_TTL_SECONDS,
    )


@router.post(
    "/{agent_id}/bind",
    summary="Bind an endpoint to an agent id",
    responses=with_store_outage(
        {
            **_OWNER_RESPONSES,
            401: {
                "model": ErrorEnvelope,
                "description": "`not_agent_owner` — no live challenge, or the signature is not the owner's over it.",
            },
            422: {
                "model": ErrorEnvelope,
                "description": "`endpoint_not_allowed`, `signature_malformed`, or invalid input.",
            },
        },
        STORE_NAME,
    ),
)
async def bind(
    body: BindReq,
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
) -> BindingResponse:
    """Verify ownership and record the binding.

    The order below IS acceptance criteria 2 and 4, not house style:

    1. **Endpoint policy first** — before any chain read, nonce lookup or
       write, so a blocked URL provably never reaches the network and provably
       stores nothing.
    2. **Signature shape** — a pure decode. Cheap, and it keeps a client bug
       from costing an RPC round-trip.
    3. **Owner from the chain**, fail closed (see `_require_owner`).
    4. **Signature** — the nonce is consumed here and *only* on success, so an
       RPC outage can never burn a pending operator's challenge. Note this is
       also why owner resolution comes first: the nonce check happening before
       any chain read would make this a free unauthenticated `owner_of`
       amplifier, and consuming the nonce before the owner is known would let
       an outage grief every pending bind.
    5. **Resolve-and-check DNS** — after authorization, so an anonymous caller
       cannot use this as a free resolver.
    6. **Store.**
    """
    _check_policy(agent_id, body.endpoint_url, "bind")

    try:
        raw_signature = base64.b64decode(body.signature, validate=True)
    except ValueError:  # binascii.Error, which b64decode raises, is a ValueError
        raise HTTPException(422, "signature_malformed") from None
    if len(raw_signature) != _SIGNATURE_BYTES:
        raise HTTPException(422, "signature_malformed")

    owner = await _require_owner(agent_id)

    if not external_binding.verify_challenge(agent_id, body.endpoint_url, owner, body.signature):
        # Deliberately ONE code for "no live challenge", "already used",
        # "expired" and "signature does not verify". Splitting them tells an
        # attacker which half of a captured signature is still live — the same
        # reasoning as require_task_read in app/services/task_auth.py. The
        # claimed signer is not logged: it is attacker-chosen noise, and the
        # request id already ties this line to the access log.
        logger.warning("bind refused: agent_id=%s reason=not_agent_owner", agent_id)
        raise HTTPException(401, "not_agent_owner")

    try:
        await resolve_and_check(body.endpoint_url)
    except EndpointPolicyError as e:
        logger.warning(
            "bind refused: agent_id=%s reason=endpoint_not_allowed rule=%s host=%s",
            agent_id,
            e.rule,
            _host(body.endpoint_url),
        )
        raise HTTPException(422, "endpoint_not_allowed") from None

    record = await get_binding_store().put(agent_id, body.endpoint_url, owner)
    # Make the agent routable to the planner immediately. The dispatch path
    # reads the store directly, but the planner's filter is synchronous and
    # works off an in-memory set, which would otherwise not know about this
    # agent until the next process start.
    note_bound(agent_id)
    # The admission row follows the binding (S2-10): created `bound`, or taken
    # back to `bound` when the endpoint changed from the one a probe proved.
    # A no-op while ADMISSION_ENABLED is off, and it never raises: the binding
    # is stored, and an admission outage must not turn that into a 503.
    await admission.on_bound(agent_id, record.endpoint_url)
    # And probe it in the background (OD-B9): the bind answers now, the
    # verdict lands in the agent's admission status. A no-op while off.
    admission.auto_probe(agent_id)
    replaced = record.previous_endpoint_url is not None
    # The accept path is the one place the full URL is logged — it is now
    # operator-declared configuration, not attacker-controlled text. `replaced`
    # plus the previous host is the AC-6 audit trail.
    logger.info(
        "endpoint bound: agent_id=%s owner=%s url=%s replaced=%s previous_host=%s",
        agent_id,
        owner,
        record.endpoint_url,
        replaced,
        _host(record.previous_endpoint_url) if record.previous_endpoint_url else "-",
    )
    return BindingResponse(
        agent_id=record.agent_id,
        endpoint_url=record.endpoint_url,
        owner=record.owner,
        bound_at=record.bound_at,
        replaced=replaced,
    )


@router.delete(
    "/{agent_id}/bind",
    summary="Revoke an agent's endpoint binding",
    responses=with_store_outage(
        {
            **_OWNER_RESPONSES,
            401: {
                "model": ErrorEnvelope,
                "description": "`not_agent_owner` — no live challenge, or the signature is not the owner's over it.",
            },
            422: {"model": ErrorEnvelope, "description": "`signature_malformed`, or invalid input."},
        },
        STORE_NAME,
    ),
)
async def unbind(
    body: UnbindReq,
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
) -> UnbindResponse:
    """Verify ownership and stop dispatching to the bound endpoint.

    This is the operator's kill switch, and until it existed there was none. An
    operator whose host was compromised or decommissioned could not stop signed
    dispatch envelopes — carrying the buyer's intent, rationale and accumulated
    context — being delivered to it: `set_active(id, false)` only flips the
    mirrored marketplace status, the failure tracker only logs, and rebinding to
    some other host merely redirected the traffic while every step failed
    against the operator's own reputation.

    `bind`'s ordering, minus the two endpoint-shaped steps (there is no URL to
    policy-check and none to resolve):

    1. **Signature shape** — a pure decode, before any chain read.
    2. **Owner from the chain**, fail closed (`_require_owner`). Resolved LIVE,
       never from `state.agents` or the record's own stored `owner`: an agent
       that has changed hands must be revocable by whoever owns it NOW, and a
       cached owner is the one thing an attacker who can wait could outlast.
    3. **Signature** — the nonce is consumed here and only on success, so an RPC
       outage cannot burn a pending operator's challenge.
    4. **Tombstone the store, then forget the id.**

    Status codes match `bind` exactly, including the deliberately
    non-discriminating 401: one `not_agent_owner` covers "no live challenge",
    "already used", "expired" and "signature does not verify", so the route
    cannot be used to probe which agents exist or who owns them.

    REVOKING AN AGENT THAT IS NOT BOUND IS A 200, not a 404. The caller is
    asking for an end state — "nothing is dispatched to this agent" — and that
    end state holds, so the request succeeded. A 404 would report failure for a
    request that achieved exactly what it asked, and would push a client that
    cannot tell a lost response from a lost binding into retrying a revocation
    that already worked. `was_bound` reports which of the two happened, for an
    operator who does need to know. A 204 was the other candidate and loses to
    the same argument: it carries no body, so it could not say.
    """
    try:
        raw_signature = base64.b64decode(body.signature, validate=True)
    except ValueError:  # binascii.Error, which b64decode raises, is a ValueError
        raise HTTPException(422, "signature_malformed") from None
    if len(raw_signature) != _SIGNATURE_BYTES:
        raise HTTPException(422, "signature_malformed")

    owner = await _require_owner(agent_id)

    if not external_binding.verify_unbind_challenge(agent_id, owner, body.signature):
        # `bind`'s single code, for `bind`'s reason. Note this route must also
        # not leak whether the agent HAD a binding, which is why the check
        # happens before the store is touched at all.
        logger.warning("unbind refused: agent_id=%s reason=not_agent_owner", agent_id)
        raise HTTPException(401, "not_agent_owner")

    record = await get_binding_store().delete(agent_id, owner)
    # Unconditional, and deliberately not inside the `if record` below. The
    # planner's synchronous set is a mirror, not the truth, and this is the one
    # moment we know for certain the agent must not be in it — so a `_bound_ids`
    # entry that somehow outlived its store record is repaired here rather than
    # surviving until the next restart. Placed AFTER the store write so a failed
    # write cannot leave the two disagreeing in the dangerous direction: dispatch
    # reads the store, so a set that says "gone" over a store that says "bound"
    # would look revoked while still delivering work.
    note_unbound(agent_id)
    # Back to `registered`, keeping `last_demoted_at`. Same guarantees as bind's hook.
    await admission.on_unbound(agent_id)
    if record is None:
        logger.info("unbind: agent_id=%s owner=%s was_bound=false — already not bound", agent_id, owner)
        return UnbindResponse(agent_id=agent_id, owner=owner, was_bound=False, unbound_at=None)

    # The full URL is logged on the accept path for `bind`'s reason — it is
    # operator-declared configuration, not attacker-controlled text — and here
    # it is the audit record of exactly what stopped receiving dispatch.
    logger.info(
        "endpoint unbound: agent_id=%s owner=%s url=%s unbound_at=%s",
        agent_id,
        owner,
        record.revoked_endpoint_url,
        record.unbound_at,
    )
    return UnbindResponse(agent_id=agent_id, owner=owner, was_bound=True, unbound_at=record.unbound_at)


@router.get(
    "/{agent_id}/binding",
    summary="Read an agent's binding",
    responses=with_store_outage(
        {404: {"model": ErrorEnvelope, "description": "`binding_not_found` — this agent has no live binding."}},
        STORE_NAME,
    ),
)
async def read_binding(
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> BindingResponse:
    """The current binding. AC-6's "replaces the old endpoint" is only
    observable through this route.

    Anonymous callers get the **host only**: the binding is arguably public
    infrastructure, but publishing the full path invites traffic that bypasses
    the orchestrator entirely. A caller holding the operator key gets the
    whole URL.
    """
    record = await get_binding_store().get(agent_id)
    if record is None:
        raise HTTPException(404, "binding_not_found")

    disclosed = record.endpoint_url if _is_operator(x_api_key) else f"https://{_host(record.endpoint_url)}"
    return BindingResponse(
        agent_id=record.agent_id,
        endpoint_url=disclosed,
        owner=record.owner,
        bound_at=record.bound_at,
        replaced=record.previous_endpoint_url is not None,
    )


@router.get(
    "/{agent_id}/readiness",
    summary="Operator readiness self-check: the next thing to fix",
)
async def readiness(agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> ReadinessResponse:
    """Seven steps from registration to first settlement, each `done`, `todo`,
    `failed` or `unknown`, with the next action for anything not done. See
    `app/services/operator_readiness.py` for each step's source.

    Public, like every fact it reports. The one cost it carries — a GET of the
    agent's bound endpoint — is paid at most once per agent per 30 s: the whole
    answer is cached and single-flight. Nothing in the request reaches the
    probe; it only ever fetches the URL already in the binding store, through
    the dispatch path's SSRF guard, and neither the URL nor its host is
    returned. An unknown agent id is a 200 whose `registered` step is `todo`.
    """
    result = await operator_readiness.check_readiness(agent_id)
    return ReadinessResponse(
        agent_id=result.agent_id,
        checked_at=result.checked_at,
        ready=result.ready,
        steps=[
            ReadinessStep(
                key=step.key,
                status=step.status,
                detail=step.detail,
                action=step.action,
                evidence=step.evidence,
            )
            for step in result.steps
        ],
    )


# ── signed role-card manifests (S2-23) ────────────────────────────────────
#
# An outside agent's owner declares the roles it plays and a card for each
# (`app/services/agent_manifest.py`). Like `bind`, the owner's signature is the
# credential: the manifest carries it, checked against the owner the registry
# names live. So the PUT is public, and every PUT costs one `owner_of` read,
# which the `manifest` rate-limit budget bounds.


class ManifestRoleCard(BaseModel):
    role: str
    does: str
    reads: str
    hands_on: str
    use_when: str


class ManifestResponse(BaseModel):
    agent_id: str
    signer: str
    roles: list[ManifestRoleCard]
    issued_at: int
    expires_at: int
    source: Literal["upload", "well_known"]
    # The hex sha256 of the manifest's canonical bytes: what the owner signed.
    sha256: str
    verified_at: float
    # The document exactly as signed, so anyone can verify it again. The
    # cards are public claims; nothing in it is secret.
    manifest: dict[str, Any]


def _manifest_response(stored: manifest_store.StoredManifest) -> ManifestResponse:
    return ManifestResponse(
        agent_id=stored.agent_id,
        signer=stored.signer,
        roles=[ManifestRoleCard(**card._asdict()) for card in stored.roles],
        issued_at=stored.issued_at,
        expires_at=stored.expires_at,
        source=stored.source,
        sha256=stored.sha256,
        verified_at=stored.verified_at,
        manifest=stored.document,
    )


async def _manifest_body(request: Request) -> bytes:
    """The request body, read no further than one byte past the manifest cap.

    Read as a stream, so an oversized upload is refused at 8 KiB + 1 rather
    than buffered whole first (the app-wide body limit is 1 MiB).
    """
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > agent_manifest.MAX_MANIFEST_BYTES:
            raise HTTPException(422, "manifest_too_large")
    return bytes(body)


@router.put(
    "/{agent_id}/manifest",
    summary="Publish an agent's signed role-card manifest",
    openapi_extra={
        "requestBody": {
            "required": True,
            "description": "The signed manifest JSON, at most 8 KiB (docs/operators/manifest.md).",
            "content": {"application/json": {"schema": {"type": "object"}}},
        }
    },
    responses=with_store_outage(
        {
            401: {
                "model": ErrorEnvelope,
                "description": "`manifest_not_owner` — the signer is not the agent's owner on-chain, or the "
                "signature does not verify.",
            },
            409: {
                "model": ErrorEnvelope,
                "description": "`manifest_stale` — a manifest issued later (or a different one issued at the "
                "same time) is already stored.",
            },
            422: {
                "model": ErrorEnvelope,
                "description": "`manifest_too_large`, `manifest_malformed`, `manifest_wrong_agent`, "
                "`manifest_wrong_network`, `manifest_not_yet_valid`, `manifest_expired`, "
                "`manifest_validity_too_long`, `manifest_unknown_role`, `manifest_field_too_long` or "
                "`manifest_field_shape`.",
            },
            503: {
                "model": ErrorEnvelope,
                "description": "`registry_unavailable` — the owner could not be read on-chain. Retry.",
            },
        },
        manifest_store.STORE_NAME,
    ),
)
async def put_manifest(request: Request, agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> ManifestResponse:
    """Verify a manifest against the agent's live owner and store it, newest first.

    Every check that needs no chain read runs before the one that does, so a
    malformed upload costs no RPC. Nothing is stored unless every check
    passes. A wrong owner and a bad signature answer the same 401, as `bind`
    does, so the answer never says which half of a forgery was right.
    """
    raw = await _manifest_body(request)
    try:
        verified = await agent_manifest.verify_manifest(raw, agent_id=agent_id)
    except agent_manifest.ManifestError as e:
        logger.warning("manifest refused: agent_id=%s reason=%s", agent_id, e.code)
        if e.code in ("manifest_not_owner", "manifest_bad_signature"):
            raise HTTPException(401, "manifest_not_owner") from None
        if e.code == "registry_unavailable":
            raise HTTPException(503, "registry_unavailable") from None
        raise HTTPException(422, e.code) from None
    m = verified.manifest
    stored = manifest_store.StoredManifest(
        agent_id=agent_id,
        document=verified.document,
        signer=m.signer,
        issued_at=m.issued_at,
        expires_at=m.expires_at,
        source="upload",
        sha256=verified.sha256,
        verified_at=time.time(),
    )
    if not await manifest_store.save(stored):
        logger.warning("manifest refused: agent_id=%s reason=manifest_stale", agent_id)
        raise HTTPException(409, "manifest_stale")
    logger.info(
        "manifest stored: agent_id=%s signer=%s roles=%s sha256=%s",
        agent_id,
        m.signer,
        ",".join(card.role for card in m.roles),
        verified.sha256,
    )
    return _manifest_response(stored)


@router.get(
    "/{agent_id}/manifest",
    summary="Read an agent's stored manifest",
    responses=with_store_outage(
        {404: {"model": ErrorEnvelope, "description": "`manifest_not_found` — no manifest is stored for this agent."}},
        manifest_store.STORE_NAME,
    ),
)
async def read_manifest(agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> ManifestResponse:
    """The stored manifest, whether or not it counts now: public, like the cards it carries.

    A manifest counts while it is unexpired and its signer still owns the
    agent; one that does not is kept for audit and shown here as stored.
    """
    stored = await manifest_store.get_manifest_store().get(agent_id)
    if stored is None:
        raise HTTPException(404, "manifest_not_found")
    return _manifest_response(stored)
