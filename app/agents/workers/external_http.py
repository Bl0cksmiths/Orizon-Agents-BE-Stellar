"""External-agent execution over HTTP — the story-1.06 dispatch prototype.

Candidate A of the 1.06 spike (off-chain endpoint binding): an externally
registered agent is executed by POSTing its step to an operator-hosted URL and
mapping the JSON response back into the worker-output dict the orchestrator
already consumes. This implements the existing `Worker` interface, so it drops
straight into `execution_svc._run` at the `get_worker` seam — the exact point
where an unknown agent is skipped today — with no change to the run loop.

Envelope (frozen by this spike; see docs/decisions/0001-external-agent-execution.md):

    Request   POST {endpoint}
              headers  Content-Type: application/json
                       Idempotency-Key: {dispatch_id}
                       User-Agent: orizon-orchestrator/1
                       Accept-Encoding: identity   (see Size cap — a compressed
                                                    reply is refused, not decoded)
                       X-Orizon-Signature          (base64 ed25519, SEP-53)
                       X-Orizon-Signature-Version  (orizon-dispatch:v1)
                       X-Orizon-Signer             (G..., a hint — operators
                                                    MUST pin the key instead)
                       — the three signature headers are absent, not empty,
                       when no dispatch key is configured.
              body     {"v": 2, "agent_id", "intent", "rationale",
                        "context", "dispatch_id", "ts", "network",
                        "deadline_ms"}
                       Serialized ONCE with separators=(",", ":") and
                       ensure_ascii=False; those exact bytes are what the
                       signature covers and what goes on the wire.

    Response  200, application/json, body = the worker-output object:
              {"summary": str (required, non-empty),
               "artifact"?, "critic_violations"?, "critic_notes"?,
               "preview_url"?, "source"?}

    Deadline  DISPATCH_DEADLINE_SECONDS (100 s), measured on a monotonic clock
              across connect + stream + parse and covering the retry, so a slow
              operator is judged HERE as a failed step rather than by the run
              loop's ambiguous outer ceiling (STEP_TIMEOUT_SECONDS, 120 s), with
              headroom left for settlement afterwards.
              The httpx timeouts below it are a floor, not the ceiling: httpx
              has NO total-request timeout, and its `read` value is only the
              idle gap between reads — an operator trickling one byte at a time
              satisfies it forever. Story 2.02 fixed that; before it, this
              docstring described a guarantee the code did not provide.
    Retry     at most once, and ONLY when the connection never established
              (ConnectError / ConnectTimeout): the operator never received the
              step, so a retry cannot double-run committed work, and the
              unchanged Idempotency-Key lets it dedupe anyway. A returned status
              — even 5xx — is never retried: the operator answered.
    Size cap  response body streamed and capped at MAX_RESPONSE_BYTES; an
              oversize body fails the step before it is buffered. The cap is
              on the bytes ON THE WIRE, which is only the same thing as the
              bytes we keep because the dispatch asks for `identity` and
              refuses any other content-coding. Both halves are load-bearing:
              httpx offers gzip by default and caps only what it has ALREADY
              decoded, so a ~200 KB gzip body expanding to 200 MiB was refused
              as `oversize_response` — after a measured 142 MiB traced peak
              over a real socket, on a 512 MB instance, which is enough to take
              out other buyers' in-flight settlements. Asking for identity
              stops an honest operator compressing; refusing a coding we did
              not ask for is what makes it hold against one who is not.
    Endpoint  validated before every dispatch against the SSRF rules, which now
              live in `app.services.endpoint_policy` because the bind API needs
              the same ones: https only, no private / loopback / link-local /
              reserved / multicast address literals, no loopback or cloud
              metadata hostnames. Redirects are never followed.
              The URL check is the half that does no I/O; the other half runs
              inside the transport (`_PinnedAddressTransport`), which resolves
              the host, refuses it unless EVERY address is dispatchable, and
              then connects to the address it checked. A bind-time check alone
              answers only for the DNS answer of that moment — see that class
              for the rebinding attack it exists to stop.
    Failure   every failure leaves this module as an ExternalDispatchError
              carrying a `rule` from DISPATCH_RULES: endpoint_refused,
              no_connection, response_timeout, transport_error, error_status,
              oversize_response, invalid_response. Before story 2.03 the
              sentence here claimed that unconditionally and the code did not
              deliver it — `_dispatch` caught asyncio.TimeoutError,
              ConnectError and ConnectTimeout and NOTHING else, so
              RemoteProtocolError, DecodingError, ReadTimeout, ReadError,
              PoolTimeout, WriteTimeout and TooManyRedirects came out as raw
              httpx errors, which execution_svc cannot classify and no
              per-agent failure count can see. Twelve failure modes also
              rendered to the buyer as one trace line; the rule is what makes
              them three different lines and a groupable log.
    Refusals  name the HOST and the rule, never the URL — ADR 0003's logging
              rule, which the dispatch path now follows too. An operator
              endpoint can carry a credential in its query string, and an
              ExternalDispatchError message is logged verbatim upstream.

execution_svc catches ExternalDispatchError exactly like a raising local
worker: the step is skipped, not billed, and the workflow degrades rather than
crashing. It reads the class duck-typed — `getattr(e, "rule", None)` — so the
run loop never imports a worker's module to classify a failure.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.agents.workers.external_contract import (
    ExternalOutputError,
    check_deliverable,
    check_output,
    parse_operator_output,
)
from app.config import settings
from app.services.dispatch_signing import sign_dispatch
from app.services.endpoint_policy import EndpointPolicyError, resolve_checked_addresses
from app.services.endpoint_policy import validate_endpoint_url as _validate_endpoint_policy

from .base import Worker

logger = logging.getLogger(__name__)

ENVELOPE_VERSION = 2
CONNECT_TIMEOUT_SECONDS = 5.0
# Under execution_svc.STEP_TIMEOUT_SECONDS (120 s) on purpose — see module docstring.
TOTAL_TIMEOUT_SECONDS = 110.0
MAX_RESPONSE_BYTES = 1_048_576  # 1 MiB — headroom over the ~10-60 KiB artifacts
# The REAL ceiling on one dispatch, measured on a monotonic clock across connect
# + stream + parse. httpx has no total-request timeout: httpx.Timeout(110.0,
# connect=5.0) resolves to read/write/pool=110, each of which is only an IDLE GAP
# between reads. An operator trickling one byte every 109 s therefore never trips
# it and runs until execution_svc's 120 s step ceiling — exactly the "ambiguous
# outer timeout" this module's docstring claims cannot happen. Enforced here so
# the promise is true, with headroom left for _settle_onchain afterwards.
DISPATCH_DEADLINE_SECONDS = 100.0
_USER_AGENT = "orizon-orchestrator/1"


# The closed vocabulary of dispatch failure classes. Closed on purpose:
# ExternalDispatchError rejects anything outside it, so a typo at a raise site
# fails loudly here rather than travelling to the trace as a class nothing
# handles. Same shape, deliberately, as `endpoint_policy.ENDPOINT_RULES` and
# `external_contract.OUTPUT_RULES`: three vocabularies that behaved differently
# would be three things to learn.
#
# COARSE on purpose. A dispatch has a dozen distinct ways to fail, but a class
# earns an entry here only if an operator would do something DIFFERENT about
# it, so each one below is one remedy: rebind the endpoint, come up, answer
# faster, fix the HTTP stack, stop answering non-2xx, send less, send the
# documented shape. The specific cause — a wrapped `EndpointPolicyError.rule`
# or `ExternalOutputError.rule`, or the httpx exception's own type name — stays
# in the prose, where whoever debugs one dispatch will look; the class is what
# groups a week of them.
DISPATCH_RULES: frozenset[str] = frozenset(
    {
        # The URL failed the SSRF policy, so nothing was dispatched at all.
        "endpoint_refused",
        # No connection was ever established, retry included: the operator
        # never received the step.
        "no_connection",
        # Time ran out: the request was committed to the wire (or is still
        # waiting on a connection from our own pool) and no usable response
        # came back inside the dispatch deadline. Never retried.
        "response_timeout",
        # The connection existed and the HTTP conversation itself broke.
        "transport_error",
        # The operator answered, with something that is not a usable 2xx.
        "error_status",
        # The response body exceeded the size cap and was cut off unread.
        "oversize_response",
        # The response is not the documented shape — either the body
        # arrived whole and is not it, or the framing said up front that it
        # would not be (a content-coding the request did not accept).
        "invalid_response",
    }
)


class ExternalDispatchError(RuntimeError):
    """A step dispatched to an operator endpoint did not produce a usable
    result. Raised so execution_svc treats the step as failed — identical to a
    raising local worker: skipped, unbilled, the workflow degrades.

    `rule` is one of `DISPATCH_RULES`; the constructor refuses any other value
    so the vocabulary cannot quietly grow a synonym. The rule — not the prose —
    is the machine-readable part: it is what the buyer's trace line names, what
    an operator log groups on and what a test asserts on, which leaves the
    message free to say something useful to a human without a test pinning its
    wording.

    RuntimeError, not the ValueError its two sibling vocabularies use: this is
    not bad input to a function, it is a remote party failing to hold up its
    end, and execution_svc's per-step handler already catches it as such.
    """

    def __init__(self, rule: str, message: str, *, inner_rule: str | None = None) -> None:
        if rule not in DISPATCH_RULES:
            raise ValueError(f"unknown dispatch rule {rule!r}")
        super().__init__(message)
        self.rule = rule
        # The finer reason inside an `invalid_response`: the contract's own
        # rule (`external_contract.OUTPUT_RULES`), `not_json`, or
        # `content_coding`. None for every other class. Read by the admission
        # probe, which names the failing rule; the paid path ignores it.
        self.inner_rule = inner_rule


@dataclass(frozen=True)
class ReplyMeta:
    """What the last dispatch's answer looked like, without a byte of its body.

    Kept on the worker (`last_reply`) for the admission probe, which reports
    status, size and type per check. The paid path never reads it.
    """

    status: int
    # Bytes as received; for a refused oversize reply, how far the count got.
    size_bytes: int
    # The operator's header, bounded: it is stored in a probe record.
    content_type: str
    # None: the reply carried no `dispatch_id`. True/False: it did, and it
    # matched ours or did not.
    echoed_dispatch_id: bool | None = None


# How much of an operator's Content-Type header a ReplyMeta keeps.
_CONTENT_TYPE_MAX = 128


def _refusal_host(url: str) -> str:
    """The host of `url`, for a line someone will read in a log.

    `app.routers.binding._host` for the dispatch path, and deliberately the same
    shape: a refusal names the host, never the URL.
    """
    try:
        return urlsplit(url).hostname or "-"
    except ValueError:  # malformed IPv6 bracket, non-numeric port, …
        return "-"


def _without_url(url: str, message: str) -> str:
    """`message` with the endpoint URL cut down to its host.

    Every `EndpointPolicyError` message embeds `{url!r}`, which is right there —
    the bind API answers the operator who typed the URL, so quoting it back is
    the useful thing to do. A dispatch refusal has a different audience: it
    becomes the `ExternalDispatchError` that `execution_svc` logs verbatim, so
    the same prose writes the WHOLE endpoint into our server log, credentials
    and all. `https://op.example/dispatch?token=SECRET` is an ordinary way to
    write an operator endpoint and the token belongs in no log line of ours.

    So the URL comes out and the host goes in, which is exactly what the bind
    path's refusals carry (ADR 0003: host and rule, never the URL). The prose
    around it survives — "points at non-public address 169.254.169.254" is the
    part that explains the refusal, and it names nothing secret.

    Belt and braces: if the URL is still in the message afterwards — prose that
    quoted it in some shape this does not know how to redact — the prose is
    dropped rather than the guarantee.
    """
    host = _refusal_host(url)
    safe = message.replace(repr(url), f"for host {host!r}")
    try:
        query = urlsplit(url).query
    except ValueError:
        query = ""
    if (url and url in safe) or (query and query in safe):
        return f"endpoint for host {host!r} refused"
    return safe


def _unacceptable_coding(header: str) -> str | None:
    """The first content-coding in a `Content-Encoding` header that we did not
    ask for, or None if the body is being sent as-is.

    The dispatch sends `Accept-Encoding: identity`, so identity — or no header
    at all — is the only answer that is in scope, and RFC 9110 makes anything
    else a response the client said it would not take. We hold the operator to
    that instead of decoding it, because decoding is the whole vulnerability:
    the size cap can only count bytes it has been handed, and a decoder hands
    over as many as the compressed body asks for. 1 MiB of gzip is up to a
    gibibyte of output, and the cap fires after that gibibyte exists.

    So the ONLY safe cap is one on the bytes as received, which is a cap we can
    enforce only if nothing expands them afterwards. Note that capping the raw
    stream alone would not have been enough either: an operator can send raw
    bytes that decode to nothing at all (deflate empty stored blocks are five
    bytes of input for zero bytes of output), and a decoded-byte loop that
    never yields never reaches its own check.

    A multi-coding header ("gzip, br") is judged on its first non-identity
    entry — naming one is enough to explain the refusal.
    """
    for coding in header.split(","):
        name = coding.strip().lower()
        if name and name != "identity":
            return name
    return None


def validate_endpoint_url(url: str) -> None:
    """Reject an operator endpoint that is not safe to dispatch to (SSRF).

    The rules themselves are `app.services.endpoint_policy.validate_endpoint_url`
    — one block-list, shared with the bind API, because a second copy is a copy
    that drifts. This wrapper exists to keep the dispatch path's error type:
    `EndpointPolicyError` becomes `ExternalDispatchError`, so a bad binding fails
    its step like any other dispatch failure rather than surfacing a ValueError
    the run loop has no handling for.

    The message is rewritten on the way through, not passed along: the URL is
    redacted to its host (see `_without_url`) and the policy's own `rule` is
    appended, so the coarse class reaches the trace while the specific reason
    the endpoint was refused stays readable in the log.
    """
    try:
        _validate_endpoint_policy(url)
    except EndpointPolicyError as e:
        raise ExternalDispatchError("endpoint_refused", f"{_without_url(url, str(e))} (rule: {e.rule})") from e


class _PinnedAddressTransport(httpx.AsyncBaseTransport):
    """Resolves the endpoint host, judges every address it gets back, and then
    dials the address it judged. The dispatch path's answer to DNS rebinding.

    `validate_endpoint_url` reads the URL as written, so `evil.example` walks
    through it whatever its A record says. The bind API closes that with
    `resolve_and_check`, but a bind-time check is a check against a bind-time
    ANSWER: an operator can register the endpoint while it points somewhere
    public, then drop the TTL to a second and repoint it at 169.254.169.254 or
    at a 10/8 neighbour. Every dispatch from then on carries a signed envelope
    — the buyer's intent and every prior agent's output — to that address, from
    INSIDE our network, which is where the metadata service, the database and
    this process' own admin surface live. Nothing available at bind time can
    see that coming, so the address check has to run per dispatch.

    Per dispatch is necessary and not sufficient. Resolving in the worker and
    then handing httpx a HOSTNAME leaves the transport to resolve it a second
    time, independently, and a rebind landing in that window is dialled without
    ever having been checked. The window is small but it is entirely
    attacker-chosen: a one-second TTL and a resolver that alternates answers is
    the whole attack. So the check and the connect are welded together here —
    the address that passed `resolve_checked_addresses` is written into the
    request URL, and httpcore dials an IP literal with no name left to look up.

    Two details keep the pin from breaking TLS or the operator's vhosting:
      * the `Host` header is built when the request is created, from the URL as
        written, and we rewrite the URL AFTER that — so the operator's front
        end still routes on the hostname it was bound under;
      * `sni_hostname` carries that hostname into the handshake, so SNI and
        certificate verification are still performed against the NAME. Pinning
        the address never weakens the certificate check: an attacker who
        repoints DNS at a host they control still has to present a certificate
        for the bound name.

    What the pin costs: one address instead of the resolver's whole list, so
    the happy-eyeballs failover httpx would have done across a dual-stack
    operator is gone. `resolve_checked_addresses` returns them in resolver
    order and we take the first, which is the address getaddrinfo already sorted
    to the front by local reachability (RFC 6724) — i.e. the one an unpinned
    connect would have tried first anyway. A dead first address therefore costs
    a ConnectError, which is the one failure this module already retries, and
    the retry re-enters here and resolves afresh.

    This wraps the real transport rather than living in `_dispatch` because the
    check is only meaningful where a socket is about to be opened. A worker
    built with an injected client gets that caller's transport untouched: an
    ASGI or mock transport resolves nothing, so there is nothing to pin and a
    DNS query would buy no safety while making a test suite non-hermetic.
    Production never injects — `binding_registry.resolve_worker` constructs the
    worker with no client, so this is the only transport a real dispatch has.

    Refusals leave as `EndpointPolicyError` and `_dispatch` maps them to
    `endpoint_refused`. They name the host and never a URL, which is precisely
    what lets that mapping log them (ADR 0003).
    """

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # raw_host, not host: it is the ASCII/punycode form, which is what the
        # resolver and the SNI extension both want. `.host` hands back the
        # unicode spelling of an IDNA name, which neither of them accepts.
        host = request.url.raw_host.decode("ascii").rstrip(".")
        addresses = await resolve_checked_addresses(host)
        # Order matters: extensions first, then the URL. Reading raw_host after
        # the rewrite would pin the SNI name to the IP literal and hand the
        # handshake a certificate check nothing can satisfy.
        request.extensions = {**request.extensions, "sni_hostname": host}
        request.url = request.url.copy_with(host=addresses[0])
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class ExternalHttpWorker(Worker):
    """Dispatches a plan step to an operator-hosted HTTP endpoint.

    `client` is injectable so a test can drive an in-process ASGI endpoint via
    httpx.ASGITransport; in production the worker owns a short-lived client per
    dispatch, configured with the envelope timeouts.
    """

    real = True

    def __init__(
        self,
        agent_id: str,
        name: str,
        endpoint_url: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.id = agent_id
        self.name = name
        self.endpoint_url = endpoint_url
        self._client = client
        # The answer to this worker's most recent dispatch, or None before one
        # arrived. Safe as instance state: workers are built per resolution.
        self.last_reply: ReplyMeta | None = None

    def build_envelope(
        self,
        intent: str,
        rationale: str,
        context: dict[str, Any] | None,
        *,
        dispatch_id: str,
        deadline_seconds: float | None = None,
        probe: bool = False,
    ) -> bytes:
        """The envelope v2 bytes for one dispatch: what is signed and what is sent.

        Shared by the paid step (`run`) and the admission probe
        (`app/services/admission.py`), so "passed admission" and "can be
        dispatched to" are judged on the same envelope. `probe` adds
        `"probe": true` and nothing else, and only when set: a paid envelope is
        byte-identical to the one before this split (pinned in
        tests/test_external_http_dispatch_hardening.py). `deadline_seconds`
        defaults to DISPATCH_DEADLINE_SECONDS, read at call time.
        """
        if deadline_seconds is None:
            deadline_seconds = DISPATCH_DEADLINE_SECONDS
        payload: dict[str, Any] = {
            "v": ENVELOPE_VERSION,
            "agent_id": self.id,
            "intent": intent,
            "rationale": rationale,
            "context": context or {},
            "dispatch_id": dispatch_id,
            # Freshness and deployment, both inside the signed bytes. SEP-53's
            # preimage carries no network id — unlike Stellar transaction
            # signing — so without `network` a testnet dispatch is byte-identical
            # in framing to a mainnet one and could be replayed across them.
            "ts": int(time.time()),
            "network": settings.stellar_network,
            # The operator's budget, in RELATIVE milliseconds. Relative, not an
            # absolute deadline, because the operator doc tells verifiers to
            # tolerate ±300 s of clock skew — three times this whole budget —
            # so an absolute timestamp could not be turned into a usable one.
            # Emitted from the deadline actually enforced, so the wire value can
            # never drift from it. NOTE it is conservative by design: our clock
            # starts BEFORE connect, so an operator timing from receipt always
            # has less real budget than this number, never more.
            "deadline_ms": int(deadline_seconds * 1000),
        }
        if probe:
            # Unknown keys are ignored by the reference agent's envelope check,
            # so an agent that does not know the flag still answers the probe.
            payload["probe"] = True
        # Serialized ONCE, here, and those exact bytes are what we sign and what
        # we send. httpx's `json=` encodes with separators=(",", ":") and
        # ensure_ascii=False, which differs from json.dumps() defaults — so
        # signing json.dumps(payload) while sending json=payload would sign
        # bytes the operator never receives. That breaks only when the payload
        # contains non-ASCII, i.e. it passes every ASCII test and fails in
        # production on the first accented character.
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def base_headers(self, dispatch_id: str) -> dict[str, str]:
        """The request headers every dispatch carries, before its signature."""
        return {
            "Content-Type": "application/json",
            "Idempotency-Key": dispatch_id,
            "User-Agent": _USER_AGENT,
            # Overrides httpx's default "gzip, deflate, br, zstd". Not part of
            # the envelope and not covered by the signature — it is a transport
            # header, and changing it cannot change a byte an operator verifies
            # — but it is what keeps a compressed reply off the happy path at
            # all, so it is spelled here beside the rest of the request rather
            # than hidden in the client. Costs bandwidth on a 10-60 KiB
            # artifact that would have gzipped well; see `_once` for why that
            # is the cheaper side of the trade.
            "Accept-Encoding": "identity",
        }

    async def run(
        self,
        intent: str,
        rationale: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dispatch_id = secrets.token_hex(8)
        body = self.build_envelope(intent, rationale, context, dispatch_id=dispatch_id)
        headers = self.base_headers(dispatch_id)
        # Signed over the destination URL AND these bytes, so a signature
        # captured by one operator cannot be replayed at another — the verifier
        # has to supply their own endpoint URL to rebuild the message. Empty
        # when no dispatch key is configured: an unsigned dispatch is a trust
        # gap the OPERATOR is positioned to enforce (they can reject it), not a
        # reason for us to fail a step.
        headers.update(sign_dispatch(self.endpoint_url, body))
        output = await self._dispatch(body, headers, dispatch_id)
        # A paid step must deliver work (S2-11, OD-B3): checked here, on the
        # paid path only, because the admission probe shares `_dispatch` and
        # buys none. Refused like any invalid reply: failed, unbilled, unrated.
        try:
            check_deliverable(output)
        except ExternalOutputError as e:
            raise ExternalDispatchError(
                "invalid_response",
                f"external dispatch {dispatch_id} to {self.id}: {e} (rule: {e.rule})",
                inner_rule=e.rule,
            ) from e
        return output

    async def _dispatch(
        self,
        body: bytes,
        headers: dict[str, str],
        dispatch_id: str,
        *,
        deadline_seconds: float | None = None,
    ) -> dict[str, Any]:
        # Validated HERE, per dispatch, rather than in __init__, for two reasons.
        # (1) Blast radius: execution_svc._run calls get_worker OUTSIDE its
        #     per-step try/except, so a worker that raised at construction would
        #     take down the whole workflow; raising on the dispatch path fails
        #     just this step, unbilled, like every other ExternalDispatchError.
        # (2) Coverage: endpoint_url is a plain attribute, so a URL rebound
        #     after construction (an operator re-binding, a mutated registry
        #     row) is re-checked on every attempt instead of trusting a
        #     one-time check from whenever the worker happened to be built.
        # Both reasons apply just as hard to the resolver half of the check,
        # which is why that one also runs per dispatch — inside the transport,
        # where it can pin what it checked. See `_PinnedAddressTransport`.
        self.last_reply = None
        try:
            validate_endpoint_url(self.endpoint_url)
        except ExternalDispatchError as e:
            # Re-raised with the module's prefix so the refusal correlates
            # with the rest of this dispatch's log lines, and with the wrapped
            # class carried through: a refusal is still an endpoint refusal
            # once this dispatch's prefix is on the front of it.
            raise ExternalDispatchError(e.rule, f"external dispatch {dispatch_id} to {self.id}: {e}") from e

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(TOTAL_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            # httpx does not follow redirects by default; spelled out because the
            # validation above only covers the URL WE dispatch to. A followed 30x
            # would let an operator bounce us to 169.254.169.254 unchecked, so
            # this must stay False.
            follow_redirects=False,
            # The URL check above judges the URL as written; this judges what the
            # name RESOLVES to, immediately before the connect and against the
            # address it then dials. See `_PinnedAddressTransport` — without it a
            # bound endpoint can be repointed at the metadata service after the
            # bind check has passed, and every later dispatch follows it there.
            transport=_PinnedAddressTransport(httpx.AsyncHTTPTransport()),
        )
        try:
            # One deadline for the whole dispatch, retry included — a monotonic
            # clock so a wall-clock adjustment mid-dispatch cannot extend it.
            # The paid step's 100 s unless the caller set its own (the
            # admission probe's 30 s); read at call time, not bound at import.
            if deadline_seconds is None:
                deadline_seconds = DISPATCH_DEADLINE_SECONDS
            deadline = time.monotonic() + deadline_seconds
            attempts = 0
            while True:
                attempts += 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExternalDispatchError(
                        "response_timeout",
                        f"external dispatch {dispatch_id} to {self.id}: "
                        f"exceeded the {deadline_seconds:.0f}s dispatch deadline",
                    )
                result = await self._attempt(
                    client, body, headers, dispatch_id, remaining, attempts, deadline_seconds=deadline_seconds
                )
                if result is not None:
                    return result
        finally:
            if owns_client:
                await client.aclose()

    async def _attempt(
        self,
        client: httpx.AsyncClient,
        body: bytes,
        headers: dict[str, str],
        dispatch_id: str,
        remaining: float,
        attempts: int,
        *,
        deadline_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """One send of the dispatch within `remaining` seconds: the operator's
        answer, or None when a first attempt could not connect and is retried.
        Any other failure is raised as ExternalDispatchError."""
        try:
            return await asyncio.wait_for(self._once(client, body, headers, dispatch_id), timeout=remaining)
        except asyncio.TimeoutError as e:
            # A slow-but-alive operator: judged HERE, as a failed step,
            # rather than by execution_svc's outer ceiling. Never
            # retried — the request was on the wire and may have run.
            raise ExternalDispatchError(
                "response_timeout",
                f"external dispatch {dispatch_id} to {self.id}: no response within "
                f"{DISPATCH_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds:.0f}s",
            ) from e
        except EndpointPolicyError as e:
            # The host resolved into a blocked range at CONNECT time —
            # `_PinnedAddressTransport` refused before a socket was
            # opened, so nothing of the envelope reached the address.
            # Classed with the URL refusal above rather than getting a
            # rule of its own: the operator's remedy is identical, and
            # `DISPATCH_RULES` is coarse on purpose (one class, one
            # remedy). Which check refused, and which address did it,
            # stay in the prose. Never retried — a rebind answers
            # whatever it likes on the second query.
            raise ExternalDispatchError(
                "endpoint_refused",
                f"external dispatch {dispatch_id} to {self.id}: "
                f"{_without_url(self.endpoint_url, str(e))} (rule: {e.rule})",
            ) from e
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # The connection never established, so the operator never
            # received the step: a single retry cannot double-run work.
            if attempts >= 2:
                raise ExternalDispatchError(
                    "no_connection",
                    f"external dispatch {dispatch_id} to {self.id}: no connection after retry ({type(e).__name__})",
                ) from e
            logger.warning(
                "external dispatch %s to %s: connection failed (%s) — retrying once",
                dispatch_id,
                self.id,
                type(e).__name__,
            )
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as e:
            # The other three httpx timeouts, none of which the clause
            # above catches (ConnectTimeout is a sibling, not a base).
            # None is retried, and only ConnectTimeout ever could be:
            # a read timeout means the request reached the operator and
            # may be running right now, and a write timeout means part
            # of it did — retrying either is exactly the double-run the
            # module's "no retry on a step that may have executed" rule
            # exists to prevent. PoolTimeout never left this process at
            # all, so a retry would be SAFE, but it would queue for the
            # same exhausted pool inside the same deadline; it is
            # grouped here because what an operator sees is a dispatch
            # that ran out of time.
            raise ExternalDispatchError(
                "response_timeout",
                f"external dispatch {dispatch_id} to {self.id}: no usable response ({type(e).__name__})",
            ) from e
        except httpx.TooManyRedirects as e:
            # Unreachable while follow_redirects stays False — a 30x is
            # a non-2xx and fails as `error_status` in _once — but an
            # injected client can be built with redirects on, so it is
            # classed the same way: the operator answered, with a chain
            # of statuses we will not use.
            raise ExternalDispatchError(
                "error_status",
                f"external dispatch {dispatch_id} to {self.id}: too many redirects ({type(e).__name__})",
            ) from e
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as e:
            # EVERYTHING else httpx can raise, so the docstring's "any
            # failure is raised as ExternalDispatchError" is true rather
            # than aspirational: RemoteProtocolError (the operator spoke
            # malformed HTTP or hung up mid-body), DecodingError (their
            # Content-Encoding does not match their bytes), ReadError /
            # WriteError / CloseError, ProxyError, UnsupportedProtocol,
            # LocalProtocolError. Before this clause each of those left
            # the module as a raw httpx error, which execution_svc
            # cannot classify and the failure tracker cannot count.
            #
            # Not retried: RemoteProtocolError and ReadError both follow
            # a request that was fully sent, so the step may have run.
            #
            # The httpx TYPE goes in the message, never its str(): an
            # httpx error's text can quote the request URL, which is the
            # one thing no message leaving this module may carry.
            raise ExternalDispatchError(
                "transport_error",
                f"external dispatch {dispatch_id} to {self.id}: transport failure ({type(e).__name__})",
            ) from e
        return None

    async def _once(
        self, client: httpx.AsyncClient, body: bytes, headers: dict[str, str], dispatch_id: str
    ) -> dict[str, Any]:
        # `content=` not `json=`: these are the bytes the signature covers.
        async with client.stream("POST", self.endpoint_url, content=body, headers=headers) as resp:
            self.last_reply = ReplyMeta(
                status=resp.status_code,
                size_bytes=0,
                content_type=resp.headers.get("content-type", "")[:_CONTENT_TYPE_MAX],
            )
            if resp.status_code // 100 != 2:
                raise ExternalDispatchError(
                    "error_status", f"external dispatch {dispatch_id} to {self.id}: HTTP {resp.status_code}"
                )
            # Judged before a byte of the body is read, so a compressed
            # reply costs us the headers and nothing else. See
            # `_unacceptable_coding`: we asked for identity, and honouring a
            # coding we refused to accept is what re-opens the size cap.
            coding = _unacceptable_coding(resp.headers.get("content-encoding", ""))
            if coding is not None:
                raise ExternalDispatchError(
                    "invalid_response",
                    f"external dispatch {dispatch_id} to {self.id}: response is {coding}-encoded "
                    "but the request accepted identity only",
                    inner_rule="content_coding",
                )
            total = 0
            chunks: list[bytes] = []
            # Count the bytes AS RECEIVED, not the bytes httpx hands back after
            # decoding them: a cap on decoded bytes is a cap whose denominator
            # the sender picks. With the coding refused above the two are the
            # same stream, so this is belt and braces — but it is the belt, and
            # it is what still bounds one dispatch's allocation if the check
            # above is ever relaxed.
            #
            # aiter_raw refuses a response whose stream is already consumed,
            # which an in-memory httpx.Response (MockTransport, throughout this
            # suite) is from the moment it is constructed — its aiter_bytes
            # replays the buffer instead, and there is no socket behind it to
            # protect. A response off a socket is always a live stream, so
            # production always takes the raw path.
            body_stream = resp.aiter_bytes() if resp.is_stream_consumed else resp.aiter_raw()
            async for chunk in body_stream:
                total += len(chunk)
                self.last_reply = replace(self.last_reply, size_bytes=total)
                if total > MAX_RESPONSE_BYTES:
                    raise ExternalDispatchError(
                        "oversize_response",
                        f"external dispatch {dispatch_id} to {self.id}: response exceeds {MAX_RESPONSE_BYTES}-byte cap",
                    )
                chunks.append(chunk)
        return self._parse(b"".join(chunks), dispatch_id)

    def _parse(self, body: bytes, dispatch_id: str) -> dict[str, Any]:
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise ExternalDispatchError(
                "invalid_response",
                f"external dispatch {dispatch_id} to {self.id}: response was not valid JSON",
                inner_rule="not_json",
            ) from e
        except RecursionError as e:
            # ~1 MiB of "[[[[..." is ~500k deep and blows CPython's recursive
            # scanner. RecursionError subclasses RuntimeError, so neither the
            # tuple above nor a ValueError catch holds it — without this it
            # escapes as a RUN failure instead of a step failure, taking the
            # whole workflow (and everyone else's settlement) with it.
            raise ExternalDispatchError(
                "invalid_response",
                f"external dispatch {dispatch_id} to {self.id}: response nesting too deep",
                inner_rule="not_json",
            ) from e

        # Whether the operator echoed our dispatch id, read off the raw reply
        # before the contract below drops every key it does not know. The
        # admission probe holds an echo to match; a missing one is allowed.
        if isinstance(data, dict) and "dispatch_id" in data and self.last_reply is not None:
            self.last_reply = replace(self.last_reply, echoed_dispatch_id=data["dispatch_id"] == dispatch_id)

        # Everything past here is the operator's shape, not ours: allowlisted,
        # type-checked and clamped into a NEW dict by the contract, so no
        # operator-chosen key ever reaches context, the trace, or a later
        # operator. See ADR 0004 D1.
        try:
            output = parse_operator_output(data)
            # S2-11: the parsed output's size and strict shape, before our
            # provenance stamp below joins it.
            check_output(output)
        except ExternalOutputError as e:
            raise ExternalDispatchError(
                "invalid_response",
                f"external dispatch {dispatch_id} to {self.id}: {e} (rule: {e.rule})",
                inner_rule=e.rule,
            ) from e

        # Provenance is stamped by US, never claimed by the operator. The
        # contract drops any `source` they send, because synthetic_rating awards
        # 95/100 for source == "baked" — a one-word self-award. This value is
        # our assertion about where the output came from, so it means something
        # theirs never could.
        output["source"] = "external"
        return output
