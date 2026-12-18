"""The admission gate's routes (S2-10): challenge, probe and status.

An agent bound to an endpoint is not routable until it passes the admission
probe (CANON §7). Two callers may run the probe:

  * the agent's OWNER, with a wallet signature over a single-use challenge
    (`orizon-admission:v1:{agent_id}:{nonce}`), the same proof as bind;
  * the OPERATOR, with the operator key, fail closed — for the testnet QA and
    for an operator helping an outside builder.

The order of checks in `probe` is load-bearing; see its docstring. Everything
here sits behind ADMISSION_ENABLED. While it is off the probe and challenge
answer 503 `admission_disabled` and the status read says `enabled: false`;
nothing builds the store, reads the chain or calls an agent.
"""

from __future__ import annotations

import base64
import logging
import time
from collections import OrderedDict
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Security
from pydantic import BaseModel, Field

from ..config import settings
from ..schemas import AGENT_ID_PATTERN
from ..security import ErrorEnvelope, _operator_key_scheme, check_operator_key
from ..services import admission, external_binding
from ..services.admission import STORE_NAME, AdmissionState
from ..services.external_binding import OwnerLookupError
from ..services.store_errors import with_store_outage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["admission"])

_SIGNATURE_BYTES = 64
# How long a status read is served from memory. Short: an operator who just
# probed polls this, and a stale "bound" for ten seconds is the most it costs.
STATUS_TTL_SECONDS = 10.0
# Probes shown in the status read, newest first.
STATUS_PROBES = 5
# Agents whose status is held at once. Only agents with a row get here, so
# this bounds memory against a caller walking every agent id.
STATUS_CACHE_MAX = 512
# agent_id -> (expires, view), oldest first. Its own, not `stellar.cache`:
# that cache replays a failure by rebuilding the exception from its message,
# which would turn a store outage's 503 into a 500. A failure here is not
# cached at all.
_status_cache: OrderedDict[str, tuple[float, AdmissionView]] = OrderedDict()

_OWNER_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorEnvelope, "description": "`agent_not_found` — the registry names no owner for this agent id."},
}


class AdmissionChallengeResponse(BaseModel):
    agent_id: str
    nonce: str
    message: str
    expires_at: float
    ttl_seconds: int


class AdmissionProbeReq(BaseModel):
    signature: str | None = Field(
        None,
        min_length=1,
        max_length=256,
        description="base64 ed25519 signature over the admission challenge; omit when sending X-API-Key",
    )


class AdmissionProbeResponse(BaseModel):
    agent_id: str
    probe_id: int | None
    at: float
    ok: bool
    state: AdmissionState
    # Rules, statuses, sizes and ids per check — never a URL or a reply byte.
    checks: dict[str, Any]


class ProbeView(BaseModel):
    id: int | None
    at: float
    ok: bool
    transport: str
    checks: dict[str, Any]


class CanaryView(BaseModel):
    """The canary counters and the caps they are held to (S2-11, D-17).

    `steps_today` counts the steps taken on `day` (UTC); a step on a later day
    starts the count again. The caps are this deployment's settings, so the
    status read proves the configuration the gate enforces.
    """

    steps_today: int
    day: date | None
    per_day: int
    per_plan: int


class AdmissionView(BaseModel):
    agent_id: str
    enabled: bool
    state: AdmissionState | None
    routable: bool
    since: float | None = None
    last_probe_at: float | None = None
    last_probe_ok: bool | None = None
    reasons: list[dict[str, Any]] = Field(default_factory=list)
    probes: list[ProbeView] = Field(default_factory=list)
    canary: CanaryView | None = None


def _require_enabled() -> None:
    if not settings.admission_enabled:
        raise HTTPException(503, "admission_disabled")


async def _require_owner(agent_id: str) -> str:
    """The agent's on-chain owner, fail closed: an unreadable chain is 503, never "proceed"."""
    try:
        owner = await external_binding.resolve_owner(agent_id)
    except OwnerLookupError:
        logger.warning("admission refused: agent_id=%s reason=registry_unavailable", agent_id)
        raise HTTPException(503, "registry_unavailable") from None
    if owner is None:
        raise HTTPException(404, "agent_not_found")
    return owner


def _too_soon(retry_after: int) -> HTTPException:
    return HTTPException(429, "probe_cooldown", headers={"Retry-After": str(retry_after)})


def _demoted_recently(retry_after: int) -> HTTPException:
    return HTTPException(409, "demoted_recently", headers={"Retry-After": str(retry_after)})


def _cooldown(agent_id: str) -> None:
    wait = admission.cooldown_remaining(agent_id)
    if wait > 0:
        raise _too_soon(admission.ProbeCooldown(wait).retry_after)


@router.post(
    "/{agent_id}/admission/challenge",
    summary="Mint an admission-probe challenge to sign",
    responses={
        **_OWNER_RESPONSES,
        503: {
            "model": ErrorEnvelope,
            "description": (
                "`admission_disabled` — the gate is off; `registry_unavailable` — the owner could not be read "
                "on-chain; or `challenge_capacity_admission` — every admission challenge slot is live. Retry."
            ),
        },
    },
)
async def admission_challenge(agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> AdmissionChallengeResponse:
    """Issue the nonce and the exact message the agent's owner signs to run a probe.

    The flag first, so a deployment with the gate off reads no chain for
    anyone; then the owner read, so the bounded challenge table only ever
    holds real agent ids.
    """
    _require_enabled()
    await _require_owner(agent_id)
    nonce, expires_at = external_binding.issue_admission_challenge(agent_id)
    logger.info("admission challenge issued: agent_id=%s", agent_id)
    return AdmissionChallengeResponse(
        agent_id=agent_id,
        nonce=nonce,
        message=external_binding.admission_message(agent_id, nonce),
        expires_at=expires_at,
        ttl_seconds=external_binding.CHALLENGE_TTL_SECONDS,
    )


@router.post(
    "/{agent_id}/admission/probe",
    summary="Run the admission probe against the agent's bound endpoint",
    responses=with_store_outage(
        {
            **_OWNER_RESPONSES,
            401: {
                "model": ErrorEnvelope,
                "description": (
                    "`invalid_api_key` — an X-API-Key that does not match; or `not_agent_owner` — no key, and "
                    "no live challenge signed by the owner."
                ),
            },
            409: {
                "model": ErrorEnvelope,
                "description": (
                    "`not_bound` — the agent has no endpoint to probe; or `demoted_recently` — demoted less than "
                    "24 h ago, see Retry-After (the operator key is exempt)."
                ),
            },
            422: {"model": ErrorEnvelope, "description": "`signature_malformed`, or invalid input."},
            429: {
                "model": ErrorEnvelope,
                "description": "`probe_cooldown` — probed less than a minute ago, or being probed; see Retry-After.",
            },
            503: {
                "model": ErrorEnvelope,
                "description": (
                    "`admission_disabled` — the gate is off; `registry_unavailable` — the owner could not be read "
                    "on-chain; or `operator_key_not_configured` — a key was sent to a deployment without one."
                ),
            },
        },
        STORE_NAME,
    ),
)
async def admission_probe(
    body: AdmissionProbeReq,
    agent_id: str = Path(..., pattern=AGENT_ID_PATTERN),
    x_api_key: Annotated[str | None, Security(_operator_key_scheme)] = None,
) -> AdmissionProbeResponse:
    """Probe the bound endpoint, record the probe, and move the agent's state on its verdict.

    A failed probe is a 200 with `ok: false` and the failing check's rule: the
    probe ran, and what it found is the answer. The order below is the
    security property, not house style (E1, E3):

    1. **The operator key, if one was sent** — a wrong key is 401 whatever
       else the request holds, and a deployment with no key is 503.
    2. **Otherwise a signature is required** — 401 `not_agent_owner` before
       the flag is read or the chain touched.
    3. **The flag** — 503 `admission_disabled`, before any chain read.
    4. **Signature shape** — a pure decode.
    5. **The cooldowns** — the minute between probes, then the 24 h after a
       demotion (S2-11), both before the owner's nonce is consumed, so a 429
       or a 409 never costs them their challenge.
    6. **Owner from the chain**, fail closed; then the signature, which
       consumes the nonce on success only.
    7. **The probe** — up to 100 s, inside Vercel's 120 s proxy limit.
    """
    if x_api_key is not None:
        check_operator_key(x_api_key, unconfigured="operator_key_not_configured", log_unconfigured=None)
        trigger: admission.ProbeTrigger = "operator"
    elif body.signature is None:
        raise HTTPException(401, "not_agent_owner")
    else:
        trigger = "owner"
    _require_enabled()

    if trigger == "owner":
        assert body.signature is not None
        try:
            raw = base64.b64decode(body.signature, validate=True)
        except ValueError:
            raise HTTPException(422, "signature_malformed") from None
        if len(raw) != _SIGNATURE_BYTES:
            raise HTTPException(422, "signature_malformed")
        _cooldown(agent_id)
        if (wait := await admission.demoted_recently(agent_id)) > 0:
            raise _demoted_recently(admission.DemotedRecently(wait).retry_after)
        owner = await _require_owner(agent_id)
        if not external_binding.verify_admission_challenge(agent_id, owner, body.signature):
            logger.warning("admission probe refused: agent_id=%s reason=not_agent_owner", agent_id)
            raise HTTPException(401, "not_agent_owner")

    try:
        record, state = await admission.run_probe(agent_id, trigger=trigger)
    except admission.ProbeCooldown as err:
        raise _too_soon(err.retry_after) from None
    except admission.DemotedRecently as err:
        raise _demoted_recently(err.retry_after) from None
    except admission.NotBound:
        raise HTTPException(409, "not_bound") from None
    except admission.AgentNotRegistered:
        raise HTTPException(404, "agent_not_found") from None
    except admission.AdmissionDisabled:  # pragma: no cover — the flag was read above
        raise HTTPException(503, "admission_disabled") from None
    except OwnerLookupError:
        logger.warning("admission probe refused: agent_id=%s reason=registry_unavailable", agent_id)
        raise HTTPException(503, "registry_unavailable") from None
    _status_cache.pop(agent_id, None)
    return AdmissionProbeResponse(
        agent_id=agent_id, probe_id=record.id, at=record.at, ok=record.ok, state=state, checks=record.checks
    )


def clear_status_cache() -> None:
    """Forget every cached status read. For tests."""
    _status_cache.clear()


async def _read_status(agent_id: str) -> AdmissionView:
    store = admission.get_admission_store()
    row = await store.get(agent_id)
    state = admission.state_of(agent_id)
    if row is None:
        return AdmissionView(agent_id=agent_id, enabled=True, state=state, routable=admission.routable_state(agent_id))
    probes = await store.recent_probes(agent_id, limit=STATUS_PROBES)
    return AdmissionView(
        agent_id=agent_id,
        enabled=True,
        state=state,
        routable=admission.routable_state(agent_id),
        since=row.since,
        last_probe_at=row.last_probe_at,
        last_probe_ok=row.last_probe_ok,
        reasons=list(row.reasons),
        probes=[ProbeView(id=p.id, at=p.at, ok=p.ok, transport=p.transport, checks=p.checks) for p in probes],
        canary=CanaryView(
            steps_today=row.canary_steps_today,
            day=row.canary_day,
            per_day=settings.canary_steps_per_day,
            per_plan=settings.canary_steps_per_plan,
        ),
    )


@router.get(
    "/{agent_id}/admission",
    summary="An agent's admission state and its recent probes",
    responses=with_store_outage({}, STORE_NAME),
)
async def admission_status(agent_id: str = Path(..., pattern=AGENT_ID_PATTERN)) -> AdmissionView:
    """Public: the state, why, and the last few probes' checks. Never the endpoint.

    An agent the mirror holds no row for is answered from memory with no
    database read at all — that is every agent nobody has bound or probed.
    The rest are cached for STATUS_TTL_SECONDS, so a polling page reads the
    store at most once in that window.
    """
    if not settings.admission_enabled:
        return AdmissionView(agent_id=agent_id, enabled=False, state=None, routable=False)
    admission.ensure_mirror_loaded()
    if admission.mirror_loaded() and not admission.has_row(agent_id):
        state = admission.state_of(agent_id)
        return AdmissionView(agent_id=agent_id, enabled=True, state=state, routable=admission.routable_state(agent_id))
    now = time.monotonic()
    hit = _status_cache.get(agent_id)
    if hit is not None and hit[0] > now:
        return hit[1]
    view = await _read_status(agent_id)
    _status_cache[agent_id] = (now + STATUS_TTL_SECONDS, view)
    _status_cache.move_to_end(agent_id)
    while len(_status_cache) > STATUS_CACHE_MAX:
        _status_cache.popitem(last=False)
    return view
