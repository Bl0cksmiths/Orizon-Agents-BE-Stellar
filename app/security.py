"""
Lightweight, dependency-free hardening primitives.

- `require_api_key` — optional FastAPI dependency. When `settings.api_key`
  is unset (the default for the public demo) it is a no-op; when set, the
  request must carry a matching `X-API-Key` header or it is rejected 401.
- `require_adjudicator` — the same header, but FAILING CLOSED: the refund
  routes it guards spend the platform's own balance, so an unset key is a
  503 rather than an open door. Its docstring is where that divergence from
  the testnet-open posture above is argued.
- `client_key` — resolves who a request belongs to from the X-Forwarded-For
  chain, with the proxy trust boundary set by `TRUSTED_PROXY_HOPS`. Both the
  limiter and the access log key on it, so its docstring is where the
  consequences of getting that boundary wrong are written down.
- `RateLimitMiddleware` — sliding-window rate limiter over that key, as a
  pure ASGI middleware (no external deps). Window/limit come from settings;
  liveness paths and CORS preflights are exempt. Rate-limited responses
  carry `X-RateLimit-Limit` / `X-RateLimit-Remaining` headers.
- `BodyLimitMiddleware` — pure ASGI request-body size cap. Rejects declared
  Content-Length over the limit up front and counts streamed (chunked)
  bodies as the app reads them, answering 413 either way. Per-path
  overrides tighten the budget for routes that buffer the whole body.
- `RequestContextMiddleware` — pure ASGI request-id propagation + one-line
  INFO access log per request (method, path, status, duration, id). Also
  drives `ForwardedChainSampler`, a bounded once-per-process dump of the raw
  proxy chain that exists so `TRUSTED_PROXY_HOPS` can be read off production.
"""

from __future__ import annotations

import contextvars
import ipaddress
import json
import logging
import math
import re
import secrets
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Annotated, Any, Final

from fastapi import Header, HTTPException, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from .config import settings

logger = logging.getLogger(__name__)

# Paths that must never be throttled (probes + root ping), and that stay out
# of the access log. `/api/health` is the SAME liveness probe re-served under
# the frontend proxy's `/api` prefix (routers/health.py): it must be exempt
# identically, or an uptime monitor polling through the proxy would burn the
# shared per-IP budget — every browser behind that egress IP pays for it —
# and would flood the log with probe noise.
EXEMPT_PATHS = frozenset({"/", "/health", "/readiness", "/api/health"})

# Current request's id — set by RequestContextMiddleware, readable from any
# code running in the request's task context (error handlers, log records).
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


class ErrorBody(BaseModel):
    """Structured half of the unified error envelope."""

    code: str
    message: str
    request_id: str
    # Only on a refusal about an on-chain object: its public state (S2-30).
    state: str | None = None


class ErrorEnvelope(BaseModel):
    """Every error response body: the legacy FastAPI "detail" (string or
    validation-error list) plus the structured "error" object.

    Declared here rather than in `app/main.py`, which assembles it: a router
    that wants to document a status of its own has to NAME this model in its
    `responses=`, and `main` imports the routers, so it cannot be the one to
    hold it. The schema name is what reaches the spec, so moving it changed
    nothing a client can see.
    """

    detail: Any
    error: ErrorBody


class CodedHTTPException(HTTPException):
    """An HTTPException that carries its own human message beside its code.

    `app/main.py`'s handler derives `error.message` from the detail: a snake
    token becomes the code and the message is that token with its underscores
    swapped for spaces. That is right for almost everything, and wrong for a
    handful of refusals whose message says something the code cannot — the
    time a dispute window closed, what to do next. Raising one of these keeps
    the stable code AND the written sentence, instead of forcing a choice.

    It is raised only where the message has been read and found safe to
    disclose to whoever is being refused. A message that quotes configured
    limits, or facts about state the caller has not proved they may know, goes
    out as a bare code like everything else — see `routers/disputes._refuse`,
    which is the only place in this service that makes that judgement.

    Lives here, in a module of hardening primitives, for `request_id_var`'s
    reason: both are halves of the error envelope that `main` assembles, and
    `main` imports the routers, so the routers cannot import it back.
    """

    def __init__(self, status_code: int, code: str, message: str, *, state: str | None = None) -> None:
        super().__init__(status_code=status_code, detail=code)
        self.message = message
        # The public state of the on-chain object the refusal is about (a v3
        # hold's `held`/`disputed`/`released`/`resolved`, or `missing`),
        # rendered as `error.state` so a client can tell its cases apart.
        self.state = state


# Credential-bearing query values (the SSE routes take `?token=`) must not
# reach the access log; only the parameter name survives.
_TOKEN_QUERY_RE = re.compile(r"(^|&)([^&=]*token)=[^&]*")


def _redacted_target(scope: dict) -> str:
    """Path plus query string, with any `*token=` values masked for logging."""
    path = scope.get("path", "-")
    query = (scope.get("query_string") or b"").decode("latin-1")
    if not query:
        return str(path)
    return f"{path}?{_TOKEN_QUERY_RE.sub(r'\1\2=***', query)}"


class RequestIdLogFilter(logging.Filter):
    """Stamp every LogRecord with the current request id ("-" outside a
    request) so formatters can correlate service logs with access lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


# Token shapes that are secret wherever they appear, whatever logged them.
# A shape catches what the configured-value pass cannot: a key that is not
# this deployment's own (a provider echoing back a rejected key, a pasted
# seed in an exception message). Both are anchored to whole tokens so a
# public key, a contract id or a transaction hash is never mistaken for one —
# Stellar public keys start with G and contract ids with C, and only a
# secret seed is an S followed by exactly 55 base32 characters.
_SECRET_SHAPES: tuple[re.Pattern[str], ...] = (
    # OpenAI-style API keys, whole or as a provider echoes them back `*`-masked
    # ("sk-proj-abc*****wxyz") — the unmasked tail is still part of the key.
    re.compile(r"\bsk-[A-Za-z0-9_*\-]{8,}"),
    re.compile(r"\bS[A-Z2-7]{55}\b"),  # Stellar secret seeds (StrKey "S…")
)

# Below this length a configured value is not masked by exact match: a short
# string is more likely to be an ordinary word than a credential, and masking
# every occurrence of it would shred unrelated log text. Every real secret
# this service holds is far longer; a short one is a config mistake the
# validators and the startup lines exist to report, not something to hide.
_MIN_MASKED_SECRET_CHARS = 8


def _configured_secrets() -> tuple[str, ...]:
    """This deployment's own secret values, longest first.

    Read on every call rather than captured at import: tests and hot config
    reloads change `settings`, and a mask built from yesterday's values
    protects nothing. Longest first so a secret that contains another (a
    database URL embedding its password) is masked whole, not in pieces.

    `database_url` is in the list for its password; the URL as a whole is
    masked because a password cannot be cut out of an arbitrary DSN safely.
    `stellar_signing_key` may be a 12/24-word mnemonic, which no token shape
    recognises — only the exact-value pass can catch it.
    `channel_account_secrets` is a comma-joined list: masked whole, and each
    entry on its own, since a channel's secret is logged without its neighbours.
    `arbiter_signing_key` (S2-30) may be a mnemonic too.
    """
    values = (
        settings.openai_api_key,
        settings.api_key,
        settings.database_url,
        settings.orizon_dispatch_signing_key,
        settings.stellar_signing_key,
        settings.channel_account_secrets,
        *settings.channel_secret_list(),
        settings.arbiter_signing_key,
        settings.pdax_password,
        settings.pdax_otp_secret,
        settings.pdax_webhook_secret,
        settings.frontend_proxy_token,
    )
    unique = {v.strip() for v in values if v and len(v.strip()) >= _MIN_MASKED_SECRET_CHARS}
    return tuple(sorted(unique, key=len, reverse=True))


REDACTED = "[redacted]"


def redact_secrets(text: str) -> str:
    """`text` with every configured secret and secret-shaped token masked.

    Exact values first, then shapes: a configured key is masked even when it
    has no recognisable shape, and a foreign key is masked even when it is not
    ours. Pure and cheap enough to run on every log record.
    """
    for secret in _configured_secrets():
        text = text.replace(secret, REDACTED)
    for shape in _SECRET_SHAPES:
        text = shape.sub(REDACTED, text)
    return text


# Only for `formatException`, which is formatter-independent; never formats a
# whole record, so it cannot disagree with the handler's own formatter.
_EXCEPTION_FORMATTER = logging.Formatter()


class SecretRedactionLogFilter(logging.Filter):
    """Mask secrets in every record before any handler formats it.

    Call-site redaction (`orchestrator_svc._loggable`, `_redacted_target`)
    covers the text this codebase writes; it cannot cover a library that logs
    a provider's error verbatim, and agno does exactly that at ERROR. A
    handler filter is the one place every record passes through.

    The message is rendered here (`getMessage`, args interpolated) because a
    secret can arrive in an argument as easily as in the format string, and
    the record is only rewritten when something was masked, so the common
    case leaves `msg`/`args` untouched for any downstream consumer.

    A traceback is where a secret is most likely to hide — an exception built
    from a connection string, a rejected key echoed in a provider error — and
    formatters render it from `exc_info` after filters run. So it is rendered
    and masked here too, and when masking changed it, folded into the message
    with `exc_info` cleared: exactly how `JsonLogFormatter` already presents a
    traceback, so the line is unchanged apart from the mask.

    It never drops a record: `filter` returns the record to log, which since
    Python 3.12 is the record handlers go on to format. It is the very record
    it was given, masked in place, so a logger or handler further along sees
    the same masked object either way.
    """

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            # A malformed record is logging's to report, not ours to drop.
            return record
        masked = redact_secrets(message)
        if record.exc_info:
            trace = _EXCEPTION_FORMATTER.formatException(record.exc_info)
            masked_trace = redact_secrets(trace)
            if masked_trace != trace:
                masked = f"{masked}\n{masked_trace}"
                record.exc_info = None
                record.exc_text = None
        if masked != message:
            record.msg = masked
            record.args = None
        return record


# Resolved key for a forwarded chain that is too short to contain a client
# entry once the trusted hops are removed. A literal, never an address: it
# cannot collide with a real client, and seeing it as `client=` in the access
# log is itself the signal that TRUSTED_PROXY_HOPS is set higher than the
# number of entries this edge actually appends.
CHAIN_TOO_SHORT_KEY = "forwarded-chain-too-short"


def _trusted_hops() -> int:
    """Configured trailing-hop count, floored at 0 (a negative value would
    index back into the caller-controlled end of the chain)."""
    return max(0, settings.trusted_proxy_hops)


def client_key(scope: dict, hops: int | None = None) -> str:
    """Resolve the client key used for rate limiting and access logs.

    X-Forwarded-For is append-only: each proxy adds the address of the peer it
    received the request from, so the chain reads

        <anything the caller sent>, <caller's address>, <our edge>, <...>

    and only the RIGHTMOST entries were written by infrastructure we control.
    `TRUSTED_PROXY_HOPS` says how many of those trailing entries are ours; they
    are dropped, and the next entry to the left is the client.

    The count cannot be guessed — it is a property of the deployment (Vercel's
    rewrite proxy and Render's edge both rewrite this header, and how many
    entries each contributes is not observable from outside) — and BOTH ways of
    getting it wrong are silent:

    * **Too few hops trusted.** The resolved entry is one our own edge wrote,
      which is the same value for every visitor. `rate_limit_per_minute` then
      behaves as a single budget for the WHOLE service rather than per visitor
      — a handful of open dashboard tabs can 429 everyone — and `client=` is a
      constant in every access line, so abuse cannot be attributed during an
      incident.
    * **Too many hops trusted.** The resolved entry is one the CALLER wrote.
      Anyone can then mint a fresh bucket per request by rotating a header
      value: the limiter stops limiting, and the bucket table grows with
      attacker-chosen keys.

    The default of 0 reproduces the original behaviour exactly — the last entry,
    whatever it is — so deploying this changes nothing until the hop count is
    tuned against a chain actually observed from production (the sampler below
    logs one; see FORWARDED_CHAIN_SAMPLES).

    Two degenerate chains are handled deliberately rather than by clamping:

    * Fewer entries than the configured hop count leaves no client entry at
      all. That resolves to CHAIN_TOO_SHORT_KEY, NOT to the leftmost entry —
      the leftmost is precisely the one the caller controls, so clamping there
      would turn a too-high setting into a limiter bypass instead of a loud,
      visible misconfiguration.
    * Empty entries (a stray `,` or a trailing comma) are dropped before
      indexing. Falling through to `scope["client"]` on that input would be
      unsafe here: uvicorn runs with `--proxy-headers --forwarded-allow-ips='*'`
      (render.yaml), and its ProxyHeadersMiddleware then overwrites
      scope["client"] with the LEFTMOST X-Forwarded-For entry — caller-supplied.
      The scope fallback below is therefore reached only when the header is
      absent entirely (local runs, tests), never on the deployed path.
    """
    headers = dict(scope.get("headers") or [])
    fwd = headers.get(b"x-forwarded-for")
    if fwd:
        chain = [entry.strip() for entry in fwd.decode("latin-1").split(",")]
        chain = [entry for entry in chain if entry]
        if chain:
            skip = _trusted_hops() if hops is None else max(0, hops)
            index = len(chain) - 1 - skip
            return chain[index] if index >= 0 else CHAIN_TOO_SHORT_KEY
    client = scope.get("client")
    return client[0] if client else "unknown"


# ── rate-limit identity ─────────────────────────────────────────

# Cloudflare's published edge ranges (https://www.cloudflare.com/ips/). Render
# serves every *.onrender.com service through Cloudflare, so the hop Render's
# proxy appends to X-Forwarded-For is a Cloudflare edge. They change rarely;
# a missing range degrades to "no identity" (see below), never to a spoofable one.
#
# Hard-coded on purpose: these are public, vendor-published network ranges used
# only to RECOGNISE an edge hop, never addresses we connect to, so there is no
# host to make configurable. Last checked 2026-10-15 against
# https://www.cloudflare.com/ips-v4 and https://www.cloudflare.com/ips-v6
# (15 IPv4 + 7 IPv6 CIDRs, identical to the list below).
_CLOUDFLARE_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = tuple(
    ipaddress.ip_network(net)
    for net in (
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)

FRONTEND_TOKEN_HEADER = b"x-frontend-proxy-token"
FRONTEND_CLIENT_IP_HEADER = b"x-orizon-client-ip"


def _ip(entry: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(entry.strip())
    except ValueError:
        return None


def _is_cloudflare(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip in net for net in _CLOUDFLARE_NETWORKS if net.version == ip.version)


def _visitor(ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> str | None:
    """`ip` as an identity if it can be a visitor: public, and not a Cloudflare edge."""
    if ip is None or not ip.is_global or _is_cloudflare(ip):
        return None
    return str(ip)


def is_frontend(scope: dict) -> bool:
    """Whether the request carries our frontend's FRONTEND_PROXY_TOKEN. Constant time.

    False whenever no token is configured, so an empty header can never match.
    The token itself is never logged (and is masked by the redaction filter
    if anything ever tries).
    """
    expected = settings.frontend_proxy_token
    if not expected:
        return False
    supplied = dict(scope.get("headers") or []).get(FRONTEND_TOKEN_HEADER)
    return header_secret_matches(supplied.decode("latin-1") if supplied is not None else None, expected)


def client_identity(scope: dict) -> str | None:
    """The client a request's rate-limit budgets belong to, or None when nobody trustworthy is named.

    Unlike `client_key` (the access log's view, governed by TRUSTED_PROXY_HOPS),
    this needs no hop count, so no stale or mistuned value can make it read an
    entry the caller wrote:

      1. Our frontend (`is_frontend`) names the visitor in X-Orizon-Client-Ip;
         Vercel's egress addresses are shared and unpublished, so without this
         every visitor of the console would be one client. No usable address
         there — a cached read serving everyone — is no identity.
      2. Otherwise X-Forwarded-For is read from the RIGHT: entries that are not
         publicly routable (Render's internal hops) are skipped, then at most
         ONE Cloudflare edge (the hop Render appends). The next entry was
         written by Cloudflare itself — the address it accepted the connection
         from — and is the caller. Everything further left is the caller's own
         writing and is never read.
      3. No forwarded header at all (a local run, a test) is the socket peer.

    None — a chain of infrastructure only, an unparseable entry, a second
    Cloudflare hop (a Cloudflare Worker calling us, which could put anything
    to its left), or the frontend reading on nobody's behalf — means the
    caller cannot be told apart. Limiters then apply no per-client budget:
    lumping such requests into one bucket would let any one of them starve the
    rest, so per-wallet budgets and service-wide ceilings hold them instead.
    """
    headers = dict(scope.get("headers") or [])
    if is_frontend(scope):
        named = headers.get(FRONTEND_CLIENT_IP_HEADER)
        return _visitor(_ip(named.decode("latin-1"))) if named is not None else None
    raw = headers.get(b"x-forwarded-for")
    chain = [entry.strip() for entry in raw.decode("latin-1").split(",")] if raw else []
    chain = [entry for entry in chain if entry]
    if not raw:
        peer = scope.get("client")
        return peer[0] if peer else None
    return _forwarded_caller(chain)


def _forwarded_caller(chain: list[str]) -> str | None:
    """The caller a forwarded chain names, read from the RIGHT: past the
    entries that are not publicly routable, then past at most one Cloudflare
    edge. None when no entry is left, or the one left cannot be a visitor
    (see `client_identity`)."""
    index = len(chain) - 1
    while index >= 0:
        ip = _ip(chain[index])
        if ip is None or ip.is_global:
            break
        index -= 1
    if index >= 0:
        ip = _ip(chain[index])
        if ip is not None and _is_cloudflare(ip):
            index -= 1
    return _visitor(_ip(chain[index])) if index >= 0 else None


class ForwardedChainSampler:
    """Log the first N forwarded chains a process sees, then go quiet.

    `TRUSTED_PROXY_HOPS` can only be set correctly by someone who has SEEN a
    real chain from this deployment's edge — Vercel's rewrite proxy and
    Render's edge both rewrite X-Forwarded-For, and how many entries each
    contributes is not observable from outside. This makes exactly that
    visible, in Render's log stream, without becoming a new attack surface:

    * **Not a route.** A diagnostic endpoint returning the chain would be an
      unauthenticated disclosure of visitors' IP addresses on every deployment
      whose API_KEY is empty (the public-demo default), and would stay
      reachable long after the hop count was settled. Logs are already an
      operator-only sink behind Render's dashboard auth, and already carry one
      client address per request in the access line — this adds the rest of
      the chain, for a handful of requests, to a stream that shape of data is
      already in.
    * **Not per request.** The budget is spent within the first few requests
      after a deploy; from then on the cost is one integer comparison. That
      matters on a 512 MB shared-CPU instance, and it keeps client addresses
      from accumulating in the log for traffic that is not being diagnosed.
    * **Not on the probe paths.** EXEMPT_PATHS requests come from Render's own
      health checker and from uptime monitors, whose chains do not look like a
      browser's; sampling them would burn the budget on unrepresentative data
      before a real visitor ever arrives.

    Re-arming needs no code change: every env var edit on Render restarts the
    service, so setting FORWARDED_CHAIN_SAMPLES takes a fresh sample.
    """

    def __init__(self, budget: int | None = None) -> None:
        self.reset(budget)

    def reset(self, budget: int | None = None) -> None:
        """Re-arm the sample. Production re-arms by restarting; tests call it."""
        self.budget = max(0, settings.forwarded_chain_samples if budget is None else budget)
        self.remaining = self.budget

    def sample(self, scope: dict) -> None:
        if self.remaining <= 0:
            return
        self.remaining -= 1
        headers = dict(scope.get("headers") or [])
        raw = (headers.get(b"x-forwarded-for") or b"").decode("latin-1")
        chain = [entry.strip() for entry in raw.split(",") if entry.strip()]
        peer = scope.get("client")
        logger.info(
            "forwarded chain sample %d/%d on %s %s: entries=%d chain=%s peer=%s "
            "TRUSTED_PROXY_HOPS=%d resolves client=%s identity=%s — the rate limiters key on identity "
            "(our hops skipped by address); client= is the access log's view, tuned by TRUSTED_PROXY_HOPS",
            self.budget - self.remaining,
            self.budget,
            scope.get("method", "-"),
            scope.get("path", "-"),
            len(chain),
            chain,
            peer[0] if peer else "-",
            _trusted_hops(),
            client_key(scope),
            client_identity(scope) or "-",
        )


# Armed at import, i.e. once per worker process.
forwarded_chain_sampler = ForwardedChainSampler()


def header_secret_matches(supplied: str | None, expected: str) -> bool:
    """Constant-time comparison of a HEADER value against a configured secret.

    The comparison is on the bytes that crossed the wire, which is the only
    comparison that can succeed. Starlette decodes header bytes as LATIN-1, so
    the str a dependency receives is the wire bytes one-to-one; re-encoding it
    latin-1 recovers them exactly. The previous `encode("utf-8", "ignore")`
    re-encoded that decoding as UTF-8 instead, which is the identity only while
    every byte is ASCII: a key holding one non-ASCII character was mangled into
    something the configured value could never equal, so a deployment whose
    API_KEY contained an accent answered 401 to its own operator forever —
    indistinguishable, in the log and in the body, from an attacker. `replace`
    rather than `strict` because nothing may raise here: a str outside latin-1
    cannot have come off a header, and a caller who contrives one gets a
    mismatch rather than a 500.

    Both sides are stripped of ASCII whitespace — the OWS an HTTP parser is
    allowed to leave on a header value, which h11 and httptools do not treat
    identically, and the padding an operator's copy-paste leaves on an env var.
    `bytes.strip()` touches only ASCII whitespace, so it cannot eat a
    continuation byte of a multi-byte character the way `str.strip()` can (it
    considers U+00A0 whitespace, and that is a valid UTF-8 continuation byte).
    `config` refuses to boot on a padded key; this is the wire half, and it
    also holds for the tests that set `settings.api_key` past the validators.

    False for an absent header and for an unset secret, so no caller can match
    "no key configured" by sending nothing.
    """
    if supplied is None or not expected:
        return False
    return secrets.compare_digest(
        supplied.encode("latin-1", "replace").strip(),
        expected.encode("utf-8").strip(),
    )


async def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """No-op unless API_KEY is configured; then enforce the X-API-Key header."""
    expected = settings.api_key
    if not expected:
        return
    if not header_secret_matches(x_api_key, expected):
        raise HTTPException(status_code=401, detail="invalid_api_key")


# The operator key, declared as a SECURITY SCHEME rather than as an ordinary
# optional header. The spec advertises the production server, so what it says
# about the two routes that spend the platform's balance is read as an
# instruction: as a bare header they looked optional, and a generated client
# would have omitted it and got a 401 it had no way to anticipate. With a
# scheme the operations carry a security requirement, /docs grows an
# Authorize box, and a generator emits the credential.
#
# `auto_error=False` so this returns None for an absent header instead of
# raising FastAPI's own 403 — the refusals below are this module's to give,
# in this service's error vocabulary, and a 403 is not in it.
_operator_key_scheme = APIKeyHeader(
    name="X-API-Key",
    scheme_name="OperatorApiKey",
    auto_error=False,
    description=(
        "The operator's API_KEY. Required by the adjudication routes, which spend the platform's "
        "own settler balance — they fail CLOSED, so a deployment with no key configured refuses "
        "them outright rather than serving them openly."
    ),
)


def check_operator_key(supplied: str | None, *, unconfigured: str, log_unconfigured: str | None) -> None:
    """The operator key, FAIL CLOSED — the one key check both operator guards make.

    Shared by `require_adjudicator` and `routers/stellar.require_operator_key`
    so the two cannot come to disagree about who the operator is. In order:

      1. a key IS configured and the header does not match it -> 401
         `invalid_api_key`. Missing and wrong are one answer, so the route is
         no oracle for which it was;
      2. NO key is configured -> 503 with the caller's own `unconfigured`
         code, and never a fall-through to "allow". Logged at ERROR with
         `log_unconfigured` when the caller passes one — a caller for whom an
         unset key is merely the demo's shape passes None, so an anonymous
         probe cannot fill the log.

    Every refusal here is decided by the key alone, before any switch is read:
    a caller who does not hold the key learns nothing about how the
    deployment is configured beyond it (D-052).
    """
    expected = settings.api_key
    if expected:
        if not header_secret_matches(supplied, expected):
            raise HTTPException(status_code=401, detail="invalid_api_key")
        return
    if log_unconfigured is not None:
        logger.error(log_unconfigured)
    raise HTTPException(status_code=503, detail=unconfigured)


async def require_seal_key(
    x_api_key: Annotated[str | None, Security(_operator_key_scheme)] = None,
) -> None:
    """The operator key for /api/stellar/server/seal — FAIL CLOSED unless opted out.

    A seal makes the platform's sealer sign an attestation with whatever the
    caller sends, so an anonymous seal is a record written under our
    signature by anyone. `require_api_key`'s open-while-unset posture is
    therefore wrong here, as it is for the adjudication routes: with API_KEY
    empty the route answers 503 `operator_key_not_configured`, unless a local
    or CI testnet run sets ALLOW_KEYLESS_SERVER_SEAL (which config refuses on
    mainnet). With a key configured the opt-out changes nothing.
    """
    if not settings.api_key and settings.allow_keyless_server_seal:
        return
    check_operator_key(
        x_api_key,
        unconfigured="operator_key_not_configured",
        log_unconfigured=(
            "server seal refused: API_KEY is empty, so /api/stellar/server/seal stays closed; set API_KEY, "
            "or ALLOW_KEYLESS_SERVER_SEAL=true on a local or CI testnet run"
        ),
    )


async def require_adjudicator(
    x_api_key: Annotated[str | None, Security(_operator_key_scheme)] = None,
) -> None:
    """The operator key, enforced — the adjudication routes FAIL CLOSED.

    `require_api_key` above is deliberately a no-op while API_KEY is empty,
    because the public demo runs open and everything behind that guard either
    moves play money or spends an allowance the payer already authorised
    on-chain. `config._money_capable_config_requires_api_key` is what keeps
    that trade honest: the process refuses to boot if it holds credentials
    that could move real value anonymously.

    This dependency cannot inherit either half of that posture.

    An upheld dispute is different in KIND, not in degree. It transfers the
    PLATFORM's own settler balance to the payer's address on an adjudicator's
    say-so, with no prior on-chain authorisation to bound it — no allowance,
    no escrow, no signature from the party being debited. Anonymous, that is
    not a demo affordance, it is a drain of the settler wallet, on testnet as
    surely as on mainnet. `settings.max_refund_usdc` caps ONE payout; it does
    not cap how many an open route can be asked for.

    Nor is the boot validator a sufficient backstop here, though it is a
    better one than this paragraph used to claim: since story 4.03
    `_money_capable_config_requires_api_key` fires on `dispute_refunds_enabled`
    ALONE, so a deployment cannot boot with the switch on and API_KEY empty.
    What it cannot do is answer the question this dependency asks. It proves a
    key EXISTS at boot; only a per-request check can say whether the caller
    holds it — and the value it checked is mutable afterwards (tests set it,
    and a reload would reread it), so a route that signs must not authorise
    anyone on the strength of something that was true at import. The second
    refusal below is therefore unreachable on a correctly booted process, and
    it stays: an unset key on a payout route is answered, never waved through,
    whatever is supposed to have stopped it getting here.

    The three refusals, in the order a caller meets them — the KEY FIRST
    (D-052). The switch used to be read first, so an anonymous caller was told
    503 `dispute_refunds_disabled` with it off and 401 with it on: the state
    of the refund path, free to anyone. Now nobody without the key learns it.

    * a key is configured and the header is missing or wrong -> 401
      `invalid_api_key`, the same token `require_api_key` answers with, so a
      client needs one mapping, not two;
    * no key is configured -> 503 `adjudication_not_configured`, whatever the
      switch says, and NEVER a fall-through to "allow". Logged at ERROR only
      while the switch is on: a live refund switch with no credential behind
      it is a misconfiguration someone has to see, while a keyless demo with
      refunds off is the shipped shape and an anonymous probe must not fill
      the log with it;
    * the key matched, and the switch is off -> 503 `dispute_refunds_disabled`.
      Nothing is adjudicable on this deployment; the operator is told so.

    The key checks are `check_operator_key`, shared with the reputation
    invalidation route. The key itself is never logged, and no refusal names
    whether a key was supplied at all: an adjudication endpoint that
    distinguishes "no key" from "wrong key" in its body is an oracle.
    """
    check_operator_key(
        x_api_key,
        unconfigured="adjudication_not_configured",
        log_unconfigured=(
            "adjudication refused: DISPUTE_REFUNDS_ENABLED is on but API_KEY is empty, "
            "so the refund routes have no credential to check and stay closed"
        )
        if settings.dispute_refunds_enabled
        else None,
    )
    if not settings.dispute_refunds_enabled:
        raise HTTPException(status_code=503, detail="dispute_refunds_disabled")


async def require_arbiter(
    x_api_key: Annotated[str | None, Security(_operator_key_scheme)] = None,
) -> None:
    """The operator key, then the escrow v3 arbiter key — the resolve route FAILS CLOSED.

    A v3 resolve pays a disputed hold out on chain, split between the buyer
    and the operator, signed by ARBITER_SIGNING_KEY. It moves no platform
    money, so the v2 refund switch does not gate it (OD-E5): the contract
    bounds the refund by the hold. What gates it is the same key check as
    `require_adjudicator`, KEY FIRST (D-052), and then whether this deployment
    can sign as the arbiter at all:

    * a key is configured and the header is missing or wrong -> 401
      `invalid_api_key`;
    * no key is configured -> 503 `adjudication_not_configured`;
    * the key matched and ARBITER_SIGNING_KEY is unset -> 503
      `arbiter_not_configured`.
    """
    check_operator_key(x_api_key, unconfigured="adjudication_not_configured", log_unconfigured=None)
    if not settings.arbiter_signing_key:
        raise HTTPException(status_code=503, detail="arbiter_not_configured")


# ── CORS origins ────────────────────────────────────────────────

# An exact origin: https with a host (and optional port), or plain http to the
# loopback only, for local development. No path, no wildcard, no `null`.
#
# The `http://` below is deliberate and safe: it matches only localhost and
# 127.0.0.1, an origin that is a page on the visitor's OWN machine, whose
# traffic never crosses a network that could read or rewrite it. Every other
# plain-http origin is dropped, and the Vercel origin regex in app/main.py is
# https-only, so no public origin is ever admitted over plain http.
_SECURE_ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:\d{1,5})?")
_LOOPBACK_ORIGIN = re.compile(r"http://(localhost|127\.0\.0\.1)(:\d{1,5})?")


def strict_cors_origins(origins: list[str]) -> list[str]:
    """The configured CORS origins, less any that would widen who may call us.

    `*` would admit every site, `null` admits sandboxed frames and `file:`
    pages, a plain-http public origin can be spoofed on the wire, and a value
    with a path never matches a browser's Origin header at all, so it is a
    typo that silently allows nothing. Each is dropped with a warning naming
    it — an origin is configuration, not a secret — so a mistyped
    CORS_ORIGINS shows up in the boot log instead of as a wide-open API.
    """
    kept: list[str] = []
    for origin in origins:
        if _SECURE_ORIGIN.fullmatch(origin) or _LOOPBACK_ORIGIN.fullmatch(origin):
            kept.append(origin)
        else:
            logger.warning("CORS_ORIGINS entry %r dropped: not an exact https (or loopback http) origin", origin)
    return kept


# ── hardening headers ───────────────────────────────────────────

# On every response. HSTS is ours to send: Render's edge does not add it (a
# live response from the deployment carried none, 2026-10-06), and a browser
# ignores it over plain http, so local runs are unaffected. Two years with
# subdomains is the preload-list floor.
_BASE_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"strict-transport-security", b"max-age=63072000; includeSubDomains"),
)
# The ASGI message that carries a response's status and headers.
_RESPONSE_START = "http.response.start"
# This API renders nothing, so nothing in a response may load, run or frame:
# a body a browser is tricked into rendering stays inert text.
_API_CSP = b"default-src 'none'; frame-ancestors 'none'"
# Swagger UI and ReDoc are pages that load their own scripts and styles, so
# they keep only the framing ban.
_DOCS_CSP = b"frame-ancestors 'none'"
_DOCS_PREFIXES = ("/docs", "/redoc")


def security_headers(path: str) -> list[tuple[bytes, bytes]]:
    """The hardening headers for a response to `path`."""
    csp = _DOCS_CSP if path.startswith(_DOCS_PREFIXES) else _API_CSP
    return [*_BASE_SECURITY_HEADERS, (b"content-security-policy", csp)]


class SecurityHeadersMiddleware:
    """Pure-ASGI middleware stamping the hardening headers on every response.

    Registered outside the limiters and the body cap, so their short-circuit
    429s and 413s carry the headers too. The 500 handler runs outside every
    middleware and stamps the same set itself, from `security_headers`.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        extra = security_headers(scope.get("path", ""))

        async def send_with_headers(message: dict) -> None:
            if message["type"] == _RESPONSE_START:
                message["headers"] = list(message.get("headers") or []) + extra
            await send(message)

        await self.app(scope, receive, send_with_headers)


# A caller-supplied X-Request-ID is kept only in this shape (see below).
_REQUEST_ID_SHAPE = re.compile(r"[A-Za-z0-9._:-]{1,64}")


class RequestContextMiddleware:
    """Request-id + access-log middleware (pure ASGI, no external deps).

    Takes the caller's `X-Request-ID` (or generates a short one), echoes it
    on the response so clients can quote it, and logs one INFO line per
    request — method, path, status, duration, id — so any response can be
    correlated with server logs. Probe paths (EXEMPT_PATHS) still get the
    header but are not logged, to keep the log free of health-check noise.

    Being the outermost layer but for CORS (app/main.py), this is also where
    the forwarded-chain sample is taken (see ForwardedChainSampler): the
    sample line and the access line for the same request carry the same
    request id, so the raw chain and the key it resolved to can be read side
    by side. A CORS preflight is answered before it reaches this layer, so it
    gets no request id, no access line and no sample.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        # Taken from the caller only when it is a plain token. The id is echoed
        # in a header, stamped on every log line of the request and quoted in
        # every error body, so anything else — markup, spaces, encoded CRLF,
        # non-ASCII, or a value longer than the cap — is replaced outright
        # rather than trimmed into something that still carries part of it.
        supplied = (headers.get(b"x-request-id") or b"").decode("latin-1").strip()
        request_id = supplied if _REQUEST_ID_SHAPE.fullmatch(supplied) else uuid.uuid4().hex[:16]

        # Deliberately never reset: the 500 handler runs on the outermost
        # ServerErrorMiddleware layer AFTER this frame has unwound, so a
        # finally-reset would erase the id before that handler reads it.
        # Each request runs in its own task context, so nothing leaks across
        # requests.
        request_id_var.set(request_id)
        # Also visible to route handlers as request.state.request_id.
        scope.setdefault("state", {})["request_id"] = request_id

        method = scope.get("method", "-")
        path = scope.get("path", "-")

        # Bounded, once-per-process: the first few real requests after a
        # restart print the raw forwarded chain so TRUSTED_PROXY_HOPS can be
        # read off production instead of guessed. Sampled here, before the
        # request is dispatched, so a 429 or a 500 is sampled too; probe paths
        # are skipped so they cannot spend the budget on chains that do not
        # look like a browser's.
        if path not in EXEMPT_PATHS:
            forwarded_chain_sampler.sample(scope)

        started = time.monotonic()

        async def send_with_context(message: dict) -> None:
            if message["type"] == _RESPONSE_START:
                message["headers"] = list(message.get("headers") or []) + [
                    (b"x-request-id", request_id.encode("latin-1")),
                ]
                if path not in EXEMPT_PATHS:
                    duration_ms = (time.monotonic() - started) * 1000.0
                    # Path + query with token values masked: SSE auth tokens
                    # ride in the query string and must not be recoverable
                    # from logs.
                    target = _redacted_target(scope)
                    # Same key the rate limiter buckets on, so a 429 in the
                    # log can be traced to the client that caused it.
                    client = client_key(scope)
                    logger.info(
                        "%s %s -> %s in %.1fms [%s] client=%s",
                        method,
                        target,
                        message.get("status"),
                        duration_ms,
                        request_id,
                        client,
                        # The same facts as data, for a log platform to filter
                        # on; the JSON formatter emits them under "http".
                        extra={
                            "http": {
                                "method": method,
                                "target": target,
                                "status": message.get("status"),
                                "duration_ms": round(duration_ms, 1),
                                "client": client,
                                "identity": client_identity(scope) or "-",
                            }
                        },
                    )
            await send(message)

        await self.app(scope, receive, send_with_context)


class _BodyTooLarge(Exception):
    """Internal signal: a streamed request body crossed the size limit."""


class BodyLimitMiddleware:
    """Cap request-body size (pure ASGI, no deps). Nothing else in the stack
    limits bodies — uvicorn and Starlette accept arbitrarily large uploads —
    so without this a single request can exhaust worker memory (the PDAX
    webhook route, for one, buffers the whole body before its HMAC check).

    A declared Content-Length above the limit is refused immediately with
    413; chunked/streamed bodies are counted as the app reads them and
    aborted at the limit. 413 bodies use the app's unified error envelope.
    """

    DEFAULT_LIMIT = 1_048_576  # 1 MiB — comfortably above any legitimate payload
    # Routes that buffer the entire body up front get a tighter budget. The
    # default for `path_limits`; an explicit `path_limits` replaces it whole.
    DEFAULT_PATH_LIMITS: dict[str, int] = {"/api/pdax/webhooks/receive": 65_536}

    def __init__(
        self,
        app: Any,
        limit: int | None = None,
        path_limits: dict[str, int] | None = None,
    ) -> None:
        self.app = app
        self.limit = self.DEFAULT_LIMIT if limit is None else limit
        self.path_limits = dict(self.DEFAULT_PATH_LIMITS) if path_limits is None else path_limits

    @staticmethod
    async def _send_413(send: Any) -> None:
        body = json.dumps(
            {
                # Same envelope the app's exception handlers emit.
                "detail": "request_too_large",
                "error": {
                    "code": "request_too_large",
                    "message": "request body exceeds the size limit",
                    "request_id": request_id_var.get(),
                },
            }
        ).encode()
        await send(
            {
                "type": _RESPONSE_START,
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _declares_over(scope: dict, limit: int) -> bool:
        """Whether the request's Content-Length declares more than `limit`."""
        declared = dict(scope.get("headers") or []).get(b"content-length")
        if declared is None:
            return False
        try:
            return int(declared) > limit
        except ValueError:
            return False  # malformed length — the server rejects it downstream

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self.path_limits.get(scope.get("path", ""), self.limit)
        if self._declares_over(scope, limit):
            await self._send_413(send)
            return

        # Chunked (or lying) bodies: meter the bytes the app actually reads.
        received = 0
        response_started = False

        async def receive_limited() -> dict:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge  # unwinds the endpoint mid-read
            return message

        async def send_tracking(message: dict) -> None:
            nonlocal response_started
            if message["type"] == _RESPONSE_START:
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive_limited, send_tracking)
        except _BodyTooLarge:
            if response_started:
                raise  # too late for a 413 — let the server drop the connection
            await self._send_413(send)


# The global limiter's bucket for requests `client_identity` cannot attribute.
# Not an address, so no real client can collide with it.
UNIDENTIFIED_KEY = "unidentified"


class RateLimitMiddleware:
    """Sliding-window limiter, keyed by client_identity(). In-process (1 worker).

    Timestamps per key live in a dict of deques; old entries are pruned on
    each hit and the whole table is swept periodically so idle keys don't
    accumulate. All mutation happens synchronously between awaits, so it is
    safe under a single asyncio event loop without locks.

    Per visitor: `client_identity` finds the caller behind Render's proxies
    and our frontend. Requests it cannot attribute share one bucket,
    UNIDENTIFIED_KEY, at the same limit — a service-wide ceiling for them
    alone, which no identified visitor's budget is ever spent on.
    """

    _SWEEP_EVERY = 1024  # requests between full-table sweeps

    def __init__(
        self,
        app: Any,
        limit: int | None = None,
        window_seconds: float = 60.0,
    ) -> None:
        self.app = app
        self.limit = settings.rate_limit_per_minute if limit is None else limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._since_sweep = 0

    def _sweep(self, now: float) -> None:
        cutoff = now - self.window
        stale = [ip for ip, dq in self._hits.items() if not dq or dq[-1] < cutoff]
        for ip in stale:
            del self._hits[ip]

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if (
            scope["type"] != "http"
            or self.limit <= 0
            or scope.get("method") == "OPTIONS"
            or scope.get("path") in EXEMPT_PATHS
        ):
            await self.app(scope, receive, send)
            return

        now = time.monotonic()
        key = client_identity(scope) or UNIDENTIFIED_KEY
        dq = self._hits.setdefault(key, deque())
        cutoff = now - self.window
        while dq and dq[0] <= cutoff:
            dq.popleft()

        self._since_sweep += 1
        if self._since_sweep >= self._SWEEP_EVERY:
            self._since_sweep = 0
            self._sweep(now)

        limit_header = str(self.limit).encode()

        if len(dq) >= self.limit:
            retry_after = max(1, math.ceil(dq[0] + self.window - now))
            body = json.dumps(
                {
                    # Same envelope the app's exception handlers emit: legacy
                    # "detail" plus the structured "error" object.
                    "detail": "rate_limited",
                    "error": {
                        "code": "rate_limited",
                        "message": "too many requests",
                        "request_id": request_id_var.get(),
                    },
                }
            ).encode()
            await send(
                {
                    "type": _RESPONSE_START,
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"retry-after", str(retry_after).encode()),
                        (b"x-ratelimit-limit", limit_header),
                        (b"x-ratelimit-remaining", b"0"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        dq.append(now)
        # Quota headers reflect the window as admitted — the budget left
        # after counting this request.
        remaining = str(max(0, self.limit - len(dq))).encode()

        async def send_with_quota(message: dict) -> None:
            if message["type"] == _RESPONSE_START:
                message["headers"] = list(message.get("headers") or []) + [
                    (b"x-ratelimit-limit", limit_header),
                    (b"x-ratelimit-remaining", remaining),
                ]
            await send(message)

        await self.app(scope, receive, send_with_quota)


class KeyedRateLimiter:
    """A sliding-window budget per client key, for ONE route's own limit.

    `RateLimitMiddleware` spends one budget on every route alike, sized for
    dashboard polling. That is the wrong budget for a route whose every call
    buys an LLM completion: 1200 cheap reads a minute is a usable console, 1200
    planner calls a minute is a bill. A route that costs real money takes one
    of these on top, keyed by the same `client_identity()` so "per client" means
    exactly what it means for the global limiter.

    `limit` is read on every hit, so a deployment or a test can tune it
    without rebuilding the limiter; 0 or less switches it off. Same
    single-event-loop, lock-free reasoning as the middleware.
    """

    _SWEEP_EVERY = 1024

    def __init__(self, limit: Callable[[], int], window_seconds: float = 60.0) -> None:
        self._limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._since_sweep = 0

    def hit(self, key: str | None, now: float | None = None) -> int | None:
        """Spend one unit of `key`'s budget: None if admitted, else the Retry-After seconds.

        A None key — `client_identity` could not attribute the caller — is
        admitted: there is no client to hold to a budget, and one shared bucket
        would let any such caller starve the rest. The route's own ceiling
        (a concurrency gate, a capped challenge budget) still holds them.
        """
        limit = self._limit()
        if limit <= 0 or key is None:
            return None
        now = time.monotonic() if now is None else now
        cutoff = now - self.window
        self._since_sweep += 1
        if self._since_sweep >= self._SWEEP_EVERY:
            self._since_sweep = 0
            for stale in [k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff]:
                del self._hits[stale]
        dq = self._hits.setdefault(key, deque())
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return max(1, math.ceil(dq[0] + self.window - now))
        dq.append(now)
        return None
