"""The admission conformance suite (S2-10): what each fake endpoint gets, check by check.

Every row of the handoff's conformance matrix is a test here, asserting the
check that fails AND the rule it names, because the rule is what an operator
is told to fix. The endpoints are fakes on `httpx.MockTransport`, but they sit
UNDER the real `_PinnedAddressTransport` (only DNS is stubbed), so the probe
goes through the exact SSRF pin, size cap, coding refusal and redirect rule a
paid dispatch does. This file's JUnit report is the W1 "conformance-suite test
record" (SOW §5.1).

Hermetic: no socket is opened and no name is really resolved. Fixture ids and
keys are made up here; no live agent, owner or signer appears in this file.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from stellar_sdk import Keypair
from stellar_sdk.exceptions import BadSignatureError

from app.agents.workers import external_http as eh
from app.services import admission
from app.services import dispatch_signing as ds

AGENT = "agt_op1"
SECRET = "s3cr3t-probe-token"
URL = f"https://agent.example/run?token={SECRET}"
PUBLIC_V4 = "93.184.216.34"

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


@pytest.fixture
def platform_key(hermetic_settings, monkeypatch) -> Keypair:
    """A dispatch key for this test only: the probe refuses to run unsigned."""
    kp = Keypair.random()
    monkeypatch.setattr(hermetic_settings, "orizon_dispatch_signing_key", kp.secret)
    return kp


@pytest.fixture(autouse=True)
def pinned_dns(monkeypatch) -> list[str]:
    """Answer the pin's resolve-and-check with one public address, and record the hosts asked."""
    asked: list[str] = []

    async def _resolve(host: str) -> tuple[str, ...]:
        asked.append(host)
        return (PUBLIC_V4,)

    monkeypatch.setattr(eh, "resolve_checked_addresses", _resolve)
    return asked


class Endpoint:
    """A fake agent endpoint behind the real pin, recording every request it receives."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.handler(request)
        if isinstance(answer, Awaitable):
            answer = await answer
        return answer

    def transport(self) -> admission.PushProbeTransport:
        client = httpx.AsyncClient(
            transport=eh._PinnedAddressTransport(httpx.MockTransport(self)), follow_redirects=False
        )
        return admission.PushProbeTransport(client=client)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def _checks(endpoint: Endpoint, url: str = URL) -> dict[str, Any]:
    return asyncio.run(admission._dispatch_checks(AGENT, url, endpoint.transport()))


def _good(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"summary": "conformance ok"})


def _verifies_ours(request: httpx.Request) -> httpx.Response:
    """A good agent that also refuses a signature it cannot verify, like a pinned reference agent."""
    signer = request.headers.get(ds.SIGNER_HEADER, "")
    signature = base64.b64decode(request.headers.get(ds.SIGNATURE_HEADER, ""))
    try:
        Keypair.from_public_key(signer).verify_message(ds.dispatch_message(URL, request.content), signature)
    except Exception:
        return httpx.Response(401, json={"error": "bad signature"})
    return httpx.Response(200, json={"summary": "conformance ok"})


# ── a good agent ────────────────────────────────────────────────


def test_a_good_agent_passes_every_dispatch_check(platform_key):
    checks = _checks(Endpoint(_verifies_ours))

    assert checks["signed_probe"]["ok"] is True
    assert checks["signed_probe"]["rule"] is None
    assert checks["signed_probe"]["status"] == 200
    assert checks["signed_probe"]["signed"] is True
    assert checks["envelope"] == {
        "ok": True,
        "rule": None,
        "content_type": "application/json",
        "echoed_dispatch_id": None,
    }
    assert checks["timeout_ms"]["ok"] is True
    assert checks["timeout_ms"]["limit_ms"] == 30_000
    assert checks["size_bytes"] == {
        "ok": True,
        "bytes": len(b'{"summary":"conformance ok"}'),
        "limit": eh.MAX_RESPONSE_BYTES,
    }
    assert checks["signature_enforced"] == {"ok": True, "advisory": True, "status": 401}


def test_the_probe_envelope_carries_probe_true_and_a_30s_deadline(platform_key):
    endpoint = Endpoint(_good)

    checks = _checks(endpoint)

    signed = endpoint.bodies()[0]
    assert signed["v"] == 2
    assert signed["probe"] is True
    assert signed["deadline_ms"] == 30_000
    assert signed["agent_id"] == AGENT
    assert signed["context"] == {}
    assert signed["dispatch_id"] == checks["signed_probe"]["dispatch_id"]
    assert endpoint.requests[0].headers["Idempotency-Key"] == signed["dispatch_id"]
    # A probe carries no buyer, no payment and no prior agent's output.
    assert signed["intent"] == admission.PROBE_INTENT
    assert signed["rationale"] == admission.PROBE_RATIONALE


def test_the_signed_probe_verifies_against_the_bound_url(platform_key):
    endpoint = Endpoint(_good)

    _checks(endpoint)

    request = endpoint.requests[0]
    assert request.headers[ds.SIGNER_HEADER] == platform_key.public_key
    signature = base64.b64decode(request.headers[ds.SIGNATURE_HEADER])
    platform_key.verify_message(ds.dispatch_message(URL, request.content), signature)


def test_the_probe_goes_through_the_pin_to_the_checked_address(platform_key, pinned_dns):
    endpoint = Endpoint(_good)

    _checks(endpoint)

    assert pinned_dns[0] == "agent.example"
    assert endpoint.requests[0].url.host == PUBLIC_V4
    assert endpoint.requests[0].headers["Host"] == "agent.example"


def test_a_correct_dispatch_id_echo_passes_and_is_recorded(platform_key):
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"summary": "ok", "dispatch_id": json.loads(request.content)["dispatch_id"]})

    checks = _checks(Endpoint(echo))

    assert checks["envelope"]["ok"] is True
    assert checks["envelope"]["echoed_dispatch_id"] is True


# ── the conformance matrix, one row per test ────────────────────


def test_a_parked_html_page_fails_the_envelope_check(platform_key):
    # F-033: a parked domain answers 200 with a web page.
    page = httpx.Response(200, text="<html><body>This domain is for sale</body></html>")
    page.headers["content-type"] = "text/html; charset=utf-8"

    checks = _checks(Endpoint(lambda _r: page))

    assert checks["envelope"]["ok"] is False
    assert checks["envelope"]["rule"] == "not_json"
    assert checks["envelope"]["content_type"] == "text/html; charset=utf-8"
    # An answer arrived, so the signed probe itself got through.
    assert checks["signed_probe"]["ok"] is True


@pytest.mark.parametrize("status", [405, 404])
def test_a_405_fails_signed_probe_with_error_status(platform_key, status):
    checks = _checks(Endpoint(lambda _r: httpx.Response(status)))

    assert checks["signed_probe"]["ok"] is False
    assert checks["signed_probe"]["rule"] == "error_status"
    assert checks["signed_probe"]["status"] == status
    # Not judged: there was no reply body to judge.
    assert checks["envelope"]["ok"] is None


def test_a_redirect_is_not_followed(platform_key):
    endpoint = Endpoint(lambda _r: httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"}))

    checks = _checks(endpoint)

    assert checks["signed_probe"]["ok"] is False
    assert checks["signed_probe"]["rule"] == "error_status"
    assert checks["signed_probe"]["status"] == 302
    # Only the probe itself reached the endpoint; the target was never asked.
    assert len(endpoint.requests) == 1
    assert endpoint.requests[0].headers["Host"] == "agent.example"


def test_an_oversize_reply_fails_size_bytes(platform_key):
    checks = _checks(Endpoint(lambda _r: httpx.Response(200, content=b"x" * (eh.MAX_RESPONSE_BYTES + 1))))

    assert checks["size_bytes"]["ok"] is False
    assert checks["size_bytes"]["bytes"] > eh.MAX_RESPONSE_BYTES
    assert checks["signed_probe"]["ok"] is False
    assert checks["signed_probe"]["rule"] == "oversize_response"


def test_a_slow_reply_fails_timeout(platform_key, monkeypatch):
    monkeypatch.setattr(admission, "PROBE_DEADLINE_SECONDS", 0.2)

    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"summary": "too late"})

    checks = _checks(Endpoint(slow))

    assert checks["timeout_ms"]["ok"] is False
    assert checks["timeout_ms"]["limit_ms"] == 200
    assert checks["timeout_ms"]["elapsed_ms"] < 2_000
    assert checks["signed_probe"]["ok"] is False
    assert checks["signed_probe"]["rule"] == "response_timeout"


def test_a_gzip_reply_is_refused(platform_key):
    body = gzip.compress(json.dumps({"summary": "compressed"}).encode())

    checks = _checks(Endpoint(lambda _r: httpx.Response(200, content=body, headers={"Content-Encoding": "gzip"})))

    assert checks["envelope"]["ok"] is False
    assert checks["envelope"]["rule"] == "content_coding"


def test_a_reply_without_summary_fails_envelope(platform_key):
    checks = _checks(Endpoint(lambda _r: httpx.Response(200, json={"answer": 1})))

    assert checks["envelope"]["ok"] is False
    assert checks["envelope"]["rule"] == "summary_missing"


def test_a_reply_that_is_not_an_object_fails_envelope(platform_key):
    checks = _checks(Endpoint(lambda _r: httpx.Response(200, json=["summary"])))

    assert (checks["envelope"]["ok"], checks["envelope"]["rule"]) == (False, "not_an_object")


def test_a_wrong_dispatch_id_echo_fails_envelope(platform_key):
    checks = _checks(Endpoint(lambda _r: httpx.Response(200, json={"summary": "ok", "dispatch_id": "f" * 16})))

    assert checks["envelope"]["ok"] is False
    assert checks["envelope"]["rule"] == "dispatch_id_mismatch"
    assert checks["envelope"]["echoed_dispatch_id"] is False


def test_no_dispatch_key_fails_closed(hermetic_settings):
    # sign_dispatch returns {} without a key; a probe that went out unsigned
    # must never be recorded as a passed signed probe. Nothing is sent at all.
    hermetic_settings.orizon_dispatch_signing_key = ""
    endpoint = Endpoint(_good)

    checks = _checks(endpoint)

    assert endpoint.requests == []
    for name in ("signed_probe", "envelope", "timeout_ms", "size_bytes"):
        assert checks[name]["ok"] is False, name
        assert checks[name]["rule"] == "platform_unsigned", name
    assert checks["signed_probe"]["signed"] is False
    assert checks["signature_enforced"]["ok"] is None


def test_an_endpoint_resolving_privately_is_refused_before_a_socket(platform_key, monkeypatch):
    from app.services.endpoint_policy import EndpointPolicyError

    async def _private(host: str) -> tuple[str, ...]:
        raise EndpointPolicyError("non_public_address", f"{host} points at non-public address 10.0.0.5")

    monkeypatch.setattr(eh, "resolve_checked_addresses", _private)
    endpoint = Endpoint(_good)

    checks = _checks(endpoint)

    assert endpoint.requests == []
    assert (checks["signed_probe"]["ok"], checks["signed_probe"]["rule"]) == (False, "endpoint_refused")


# ── the forged-signature probe (advisory, OD-B2) ────────────────


def test_forged_signature_refused_means_enforced(platform_key):
    endpoint = Endpoint(_verifies_ours)

    checks = _checks(endpoint)

    assert checks["signature_enforced"] == {"ok": True, "advisory": True, "status": 401}
    forged = endpoint.requests[1]
    # It names our real signer, with a signature that is not ours over it.
    assert forged.headers[ds.SIGNER_HEADER] == platform_key.public_key
    signature = base64.b64decode(forged.headers[ds.SIGNATURE_HEADER])
    with pytest.raises(BadSignatureError):
        platform_key.verify_message(ds.dispatch_message(URL, forged.content), signature)
    # A fresh dispatch id, the same probe shape, and the shorter deadline.
    bodies = endpoint.bodies()
    assert bodies[1]["dispatch_id"] != bodies[0]["dispatch_id"]
    assert bodies[1]["probe"] is True
    assert bodies[1]["deadline_ms"] == 10_000


def test_forged_signature_accepted_is_advisory_only(platform_key):
    # An unpinned reference agent v1 accepts any signature: recorded, but it
    # does not fail the probe this week (SIGNATURE_CHECK_GATES is False).
    checks = _checks(Endpoint(_good))

    assert checks["signature_enforced"] == {"ok": False, "advisory": True, "status": 200}
    assert admission.SIGNATURE_CHECK_GATES is False


@pytest.mark.parametrize("status", [500, 503, 429])
def test_a_forged_probe_answered_with_a_server_error_proves_nothing(platform_key, status):
    def handler(request: httpx.Request) -> httpx.Response:
        first = not hasattr(handler, "seen")
        handler.seen = True  # type: ignore[attr-defined]
        return _good(request) if first else httpx.Response(status)

    checks = _checks(Endpoint(handler))

    assert checks["signature_enforced"] == {"ok": None, "advisory": True, "status": status}


def test_a_forged_probe_that_times_out_proves_nothing(platform_key, monkeypatch):
    monkeypatch.setattr(admission, "FORGED_PROBE_DEADLINE_SECONDS", 0.2)
    calls: list[int] = []

    async def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) > 1:
            await asyncio.sleep(5)
        return httpx.Response(200, json={"summary": "ok"})

    checks = _checks(Endpoint(handler))

    assert checks["signature_enforced"] == {"ok": None, "advisory": True, "status": None}


def test_the_forged_probe_is_not_sent_after_a_failed_signed_probe(platform_key):
    # A dead endpoint is not called twice.
    endpoint = Endpoint(lambda _r: httpx.Response(503))

    checks = _checks(endpoint)

    assert len(endpoint.requests) == 1
    assert checks["signature_enforced"] == {"ok": None, "advisory": True, "status": None}


# ── what is stored and logged ───────────────────────────────────


def test_no_url_or_body_bytes_are_stored(platform_key):
    reply = "PRIVATE-REPLY-TEXT"

    checks = _checks(Endpoint(lambda _r: httpx.Response(200, json={"summary": reply})))

    text = json.dumps(checks)
    assert SECRET not in text
    assert "/run" not in text
    assert "agent.example" not in text
    assert reply not in text


def test_the_dispatch_checks_log_nothing_that_names_the_endpoint(platform_key, caplog):
    with caplog.at_level("DEBUG"):
        _checks(Endpoint(lambda _r: httpx.Response(200, text="<html>parked</html>")))
        _checks(Endpoint(lambda _r: httpx.Response(302, headers={"Location": "https://elsewhere.example/"})))

    assert SECRET not in caplog.text
    assert "/run" not in caplog.text
