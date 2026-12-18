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


# ── the probe's verdicts and their records (run_probe) ──────────
#
# The state rules, per OD-B13: three failed probes in a row demote only an
# agent that was routable (canary/admitted). From `bound`, a failure returns to
# `bound` and retries are limited by the 60 s cooldown. Sequence per OD-B8 and
# D-15: an un-judged warm-up GET, the timed dispatch, then the toml fetch,
# under one 100 s deadline.

OWNER = Keypair.random().public_key
NEW_OWNER = Keypair.random().public_key


class Probed:
    """One bound fake agent with a scripted POST, GET and stellar.toml, and every call in order."""

    def __init__(self, monkeypatch, post: Handler = _good, get: Handler | None = None) -> None:
        self.events: list[str] = []
        self.post = post
        self.get = get or (lambda _r: httpx.Response(200, json={"status": "ok"}))
        self.toml: dict[str, Any] = {"ok": True, "rule": None}
        self.owner = OWNER
        self.endpoint = Endpoint(self._answer)
        monkeypatch.setattr(admission.external_binding, "resolve_owner", self._resolve_owner)
        monkeypatch.setattr(admission.stellar_toml, "verify_owner_listed", self._verify)

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        self.events.append(request.method)
        answer = (self.get if request.method == "GET" else self.post)(request)
        if isinstance(answer, Awaitable):
            answer = await answer
        return answer

    async def _resolve_owner(self, agent_id: str) -> str | None:
        return self.owner

    async def _verify(self, endpoint_url: str, owner: str) -> dict[str, Any]:
        self.events.append("toml")
        assert endpoint_url == URL and owner == self.owner
        return dict(self.toml)

    def transport(self) -> admission.PushProbeTransport:
        client = httpx.AsyncClient(
            transport=eh._PinnedAddressTransport(httpx.MockTransport(self.endpoint)), follow_redirects=False
        )
        warmup = eh._PinnedAddressTransport(httpx.MockTransport(self.endpoint))
        return admission.PushProbeTransport(client=client, warmup=warmup)

    async def probe(self, trigger: admission.ProbeTrigger = "owner") -> tuple[admission.ProbeRecord, str]:
        return await admission.run_probe(AGENT, trigger=trigger, transport=self.transport())


@pytest.fixture
def gate(hermetic_settings, monkeypatch, platform_key):
    """The flag on, a dispatch key, no cooldown, and a fresh binding store holding AGENT -> URL."""
    from app.services.binding_store import close_binding_store, get_binding_store

    monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
    monkeypatch.setattr(admission, "PROBE_COOLDOWN_SECONDS", 0.0)
    asyncio.run(close_binding_store())
    asyncio.run(get_binding_store().put(AGENT, URL, OWNER))
    yield hermetic_settings
    asyncio.run(close_binding_store())


def _row(agent_id: str = AGENT) -> admission.AdmissionRecord | None:
    return asyncio.run(admission.get_admission_store().get(agent_id))


def _failing(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(503)


def test_a_passing_probe_moves_bound_to_canary_and_records_it(gate, monkeypatch):
    agent = Probed(monkeypatch, post=_verifies_ours)

    record, state = asyncio.run(agent.probe())

    assert state == "canary"
    assert record.ok is True
    assert record.id is not None
    for name in admission.GATING_CHECKS:
        assert record.checks[name]["ok"] is True, name
    assert record.checks["signature_enforced"]["ok"] is True
    assert record.checks["meta"]["trigger"] == "owner"
    row = _row()
    assert row is not None
    assert (row.state, row.last_probe_ok) == ("canary", True)
    assert row.endpoint_sha256 == admission.endpoint_digest(URL)
    assert admission.state_of(AGENT) == "canary"
    assert admission.routable_state(AGENT) is True
    stored = asyncio.run(admission.get_admission_store().recent_probes(AGENT))
    assert [p.id for p in stored] == [record.id]


def test_the_advisory_signature_check_does_not_decide_the_verdict(gate, monkeypatch):
    # Reference agent v1 accepts a forged signature until its operator pins ours.
    record, state = asyncio.run(Probed(monkeypatch, post=_good).probe())

    assert record.checks["signature_enforced"]["ok"] is False
    assert (record.ok, state) == (True, "canary")


def test_a_failed_probe_from_bound_returns_to_bound(gate, monkeypatch):
    record, state = asyncio.run(Probed(monkeypatch, post=_failing).probe())

    assert record.ok is False
    assert state == "bound"
    row = _row()
    assert row is not None and row.state == "bound" and row.last_probe_ok is False
    assert admission.routable_state(AGENT) is False


def test_three_failed_probes_from_bound_never_demote(gate, monkeypatch):
    # OD-B13: an operator still setting up is not locked out for 24 h.
    agent = Probed(monkeypatch, post=_failing)

    states = [asyncio.run(agent.probe())[1] for _ in range(4)]

    assert states == ["bound"] * 4
    row = _row()
    assert row is not None and row.last_demoted_at is None


def test_three_failed_probes_in_a_row_demote_a_canary_agent(gate, monkeypatch):
    agent = Probed(monkeypatch)
    assert asyncio.run(agent.probe())[1] == "canary"
    agent.post = _failing

    states = [asyncio.run(agent.probe())[1] for _ in range(3)]

    assert states == ["canary", "canary", "demoted"]
    row = _row()
    assert row is not None and row.last_demoted_at is not None
    assert row.reasons[-1]["code"] == "probe_failed_three_times"
    assert admission.routable_state(AGENT) is False


def test_a_pass_breaks_the_failure_streak(gate, monkeypatch):
    agent = Probed(monkeypatch)
    asyncio.run(agent.probe())
    for post in (_failing, _failing, _good, _failing, _failing):
        agent.post = post
        assert asyncio.run(agent.probe())[1] == "canary"


def test_lost_toml_demotes_an_admitted_agent_at_once(gate, monkeypatch):
    agent = Probed(monkeypatch)
    asyncio.run(agent.probe())
    store = admission.get_admission_store()
    assert asyncio.run(store.transition(AGENT, "canary", "admitted", now=1.0))
    agent.toml = {"ok": False, "rule": "owner_not_listed"}

    record, state = asyncio.run(agent.probe())

    assert record.ok is False
    assert record.checks["stellar_toml"] == {"ok": False, "rule": "owner_not_listed"}
    assert state == "demoted"
    row = _row()
    assert row is not None
    assert row.reasons[-1]["code"] == "stellar_toml_lost"
    assert row.last_demoted_at is not None


def test_a_failed_reprobe_of_a_demoted_agent_stays_demoted(gate, monkeypatch):
    # The 24 h wait before a re-probe is tests/test_reprobe.py's subject; here it is waived.
    monkeypatch.setattr(admission, "DEMOTION_COOLDOWN_SECONDS", 0.0)
    agent = Probed(monkeypatch)
    asyncio.run(agent.probe())
    agent.toml = {"ok": False, "rule": "toml_not_found"}
    assert asyncio.run(agent.probe())[1] == "demoted"

    record, state = asyncio.run(agent.probe(trigger="reprobe"))

    assert (record.ok, state) == (False, "demoted")


def test_a_passing_reprobe_of_a_demoted_agent_returns_to_canary(gate, monkeypatch):
    # The 24 h wait before a re-probe is tests/test_reprobe.py's subject; here it is waived.
    monkeypatch.setattr(admission, "DEMOTION_COOLDOWN_SECONDS", 0.0)
    agent = Probed(monkeypatch)
    asyncio.run(agent.probe())
    agent.toml = {"ok": False, "rule": "toml_not_found"}
    asyncio.run(agent.probe())
    agent.toml = {"ok": True, "rule": None}

    assert asyncio.run(agent.probe(trigger="reprobe"))[1] == "canary"


def test_owner_changed_since_bind_fails_without_dispatching(gate, monkeypatch):
    agent = Probed(monkeypatch)
    agent.owner = NEW_OWNER

    record, state = asyncio.run(agent.probe())

    assert agent.events == []
    assert record.ok is False
    assert record.checks["signed_probe"]["rule"] == "owner_changed"
    assert state == "bound"


def test_an_owner_change_on_a_canary_agent_counts_toward_the_streak(gate, monkeypatch):
    # Only a lost stellar.toml demotes at once (handoff); an owner change is a
    # failed probe like any other, so the third in a row demotes.
    agent = Probed(monkeypatch)
    assert asyncio.run(agent.probe())[1] == "canary"
    agent.owner = NEW_OWNER

    states = [asyncio.run(agent.probe())[1] for _ in range(3)]

    assert states == ["canary", "canary", "demoted"]
    assert agent.events.count("POST") == 2  # only the first, passing probe dispatched


def test_the_platform_without_a_key_never_passes_a_probe(gate, monkeypatch):
    gate.orizon_dispatch_signing_key = ""
    agent = Probed(monkeypatch)

    record, state = asyncio.run(agent.probe())

    assert "POST" not in agent.events
    assert record.ok is False
    assert record.checks["signed_probe"]["rule"] == "platform_unsigned"
    assert state == "bound"


def test_a_registered_row_with_a_binding_is_probed(gate, monkeypatch):
    # The bind hook can fail and leave the row behind; the binding store is the truth.
    asyncio.run(admission.get_admission_store().ensure(AGENT, "registered", 1.0))

    assert asyncio.run(Probed(monkeypatch).probe())[1] == "canary"


# ── sequence and deadlines (OD-B8, D-15) ────────────────────────


def test_the_warm_up_get_runs_first_and_toml_after_the_dispatch(gate, monkeypatch):
    agent = Probed(monkeypatch)

    record, _state = asyncio.run(agent.probe())

    assert agent.events == ["GET", "POST", "POST", "toml"]
    assert record.checks["meta"]["warmup_status"] == 200


@pytest.mark.parametrize("status", [404, 405, 500])
def test_the_warm_up_answer_is_never_judged(gate, monkeypatch, status):
    agent = Probed(monkeypatch, get=lambda _r: httpx.Response(status))

    record, state = asyncio.run(agent.probe())

    assert (record.ok, state) == (True, "canary")
    assert record.checks["meta"]["warmup_status"] == status


def test_a_warm_up_that_hangs_is_cut_off_and_the_probe_goes_on(gate, monkeypatch):
    monkeypatch.setattr(admission, "WARMUP_DEADLINE_SECONDS", 0.2)

    async def _hang(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    agent = Probed(monkeypatch, get=_hang)
    record, state = asyncio.run(agent.probe())

    assert state == "canary"
    assert record.checks["meta"]["warmup_status"] is None


def test_the_whole_probe_is_bounded_by_one_deadline(gate, monkeypatch):
    monkeypatch.setattr(admission, "PROBE_TOTAL_SECONDS", 0.3)

    async def _slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"summary": "late"})

    heard: list[tuple[str, bool, float]] = []
    admission.on_probe_done(lambda *args: heard.append(args))
    agent = Probed(monkeypatch, post=_slow)

    record, state = asyncio.run(agent.probe())

    assert record.ok is False
    assert record.checks["meta"]["rule"] == "probe_deadline"
    assert "toml" not in agent.events
    # Recorded, and out of `probing`: a timed-out probe never strands the row.
    assert state == "bound"
    assert _row() is not None and _row().state == "bound"  # type: ignore[union-attr]
    assert heard == [(AGENT, False, record.at)]


def test_the_total_deadline_fits_the_vercel_proxy_limit():
    assert admission.PROBE_TOTAL_SECONDS == 100.0
    assert admission.WARMUP_DEADLINE_SECONDS + admission.PROBE_DEADLINE_SECONDS < admission.PROBE_TOTAL_SECONDS
    assert admission.PROBE_TOTAL_SECONDS < 120


# ── concurrency, cooldown and stale rows ────────────────────────


def test_cooldown_refuses_a_second_owner_probe_within_60s(gate, monkeypatch):
    monkeypatch.setattr(admission, "PROBE_COOLDOWN_SECONDS", 60.0)
    agent = Probed(monkeypatch)
    asyncio.run(agent.probe())

    for trigger in ("owner", "operator"):
        with pytest.raises(admission.ProbeCooldown) as refused:
            asyncio.run(agent.probe(trigger=trigger))  # type: ignore[arg-type]
        assert 0 < refused.value.retry_after <= 60
    # S2-11's lazy re-probe keeps its own clock.
    assert asyncio.run(agent.probe(trigger="reprobe"))[0].ok is True


def test_the_bind_probe_sets_the_cooldown(gate, monkeypatch):
    monkeypatch.setattr(admission, "PROBE_COOLDOWN_SECONDS", 60.0)
    agent = Probed(monkeypatch)
    asyncio.run(agent.probe(trigger="bind"))

    with pytest.raises(admission.ProbeCooldown):
        asyncio.run(agent.probe(trigger="owner"))
    assert admission.cooldown_remaining(AGENT) > 0


def test_one_probe_per_agent_at_a_time(gate, monkeypatch):
    async def _slowish(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return _good(request)

    agent = Probed(monkeypatch, post=_slowish)

    async def both():
        return await asyncio.gather(agent.probe(trigger="reprobe"), agent.probe(trigger="reprobe"))

    (first, _), (second, _) = asyncio.run(both())

    assert first.id == second.id
    assert agent.events.count("GET") == 1
    assert len(asyncio.run(admission.get_admission_store().recent_probes(AGENT))) == 1


def test_at_most_four_probes_run_at_once(gate, monkeypatch):
    from app.services.binding_store import get_binding_store

    agents = [f"agt_op{n}" for n in range(1, 8)]
    for agent_id in agents[1:]:
        asyncio.run(get_binding_store().put(agent_id, URL, OWNER))
    running = 0
    peak = 0

    async def _counted(request: httpx.Request) -> httpx.Response:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return _good(request)

    agent = Probed(monkeypatch, get=_counted)

    async def all_of_them():
        return await asyncio.gather(
            *(admission.run_probe(a, trigger="owner", transport=agent.transport()) for a in agents)
        )

    results = asyncio.run(all_of_them())

    assert admission.MAX_CONCURRENT_PROBES == 4
    assert peak == 4
    assert all(state == "canary" for _record, state in results)


def test_a_stale_probing_row_is_probed_again(gate, monkeypatch):
    import time as clock

    asyncio.run(admission.get_admission_store().ensure(AGENT, "probing", clock.time() - 300))

    assert asyncio.run(Probed(monkeypatch).probe())[1] == "canary"


def test_a_fresh_probing_row_from_another_process_is_not_probed_twice(gate, monkeypatch):
    import time as clock

    asyncio.run(admission.get_admission_store().ensure(AGENT, "probing", clock.time()))
    agent = Probed(monkeypatch)

    with pytest.raises(admission.ProbeCooldown):
        asyncio.run(agent.probe())
    assert agent.events == []


def test_probes_last_hour_counts_recorded_probes(gate, monkeypatch):
    agent = Probed(monkeypatch)
    assert admission.probes_last_hour() == 0

    asyncio.run(agent.probe())
    asyncio.run(agent.probe(trigger="reprobe"))

    assert admission.probes_last_hour() == 2


# ── refusals before any probe ───────────────────────────────────


def test_the_flag_off_refuses_and_builds_no_store(hermetic_settings, monkeypatch):
    agent = Probed(monkeypatch)

    with pytest.raises(admission.AdmissionDisabled):
        asyncio.run(agent.probe())
    assert admission._store is None
    assert agent.events == []


def test_an_agent_not_on_chain_is_refused(gate, monkeypatch):
    agent = Probed(monkeypatch)
    agent.owner = None  # type: ignore[assignment]

    with pytest.raises(admission.AgentNotRegistered):
        asyncio.run(agent.probe())
    assert agent.events == []
    assert admission.cooldown_remaining(AGENT) == 0


def test_an_unbound_agent_is_refused(gate, monkeypatch):
    from app.services.binding_store import get_binding_store

    asyncio.run(get_binding_store().delete(AGENT, OWNER))
    agent = Probed(monkeypatch)

    with pytest.raises(admission.NotBound):
        asyncio.run(agent.probe())
    assert agent.events == []
    assert _row() is None


# ── on_probe_done: after persistence, once per probe ────────────


def test_listeners_hear_a_probe_after_it_is_persisted(gate, monkeypatch):
    heard: list[tuple[str, bool, float, str]] = []
    admission.on_probe_done(lambda a, ok, at: heard.append((a, ok, at, admission.state_of(a))))

    record, _state = asyncio.run(Probed(monkeypatch).probe())

    # The mirror already shows the verdict when the listener runs.
    assert heard == [(AGENT, True, record.at, "canary")]


def test_listeners_hear_failed_probes(gate, monkeypatch):
    heard: list[tuple[str, bool, float]] = []
    admission.on_probe_done(lambda *args: heard.append(args))

    record, _state = asyncio.run(Probed(monkeypatch, post=_failing).probe())

    assert heard == [(AGENT, False, record.at)]


def test_a_probe_that_lost_its_cas_is_still_recorded_and_heard(gate, monkeypatch):
    # D-8: another instance moved the row mid-probe. The probe is evidence
    # either way, so it is kept; only the state change is not applied.
    heard: list[tuple[str, bool, float]] = []
    admission.on_probe_done(lambda *args: heard.append(args))
    agent = Probed(monkeypatch)
    verify = agent._verify

    async def _moved_meanwhile(endpoint_url: str, owner: str) -> dict[str, Any]:
        await admission.get_admission_store().transition(AGENT, "probing", "bound", now=2.0)
        return await verify(endpoint_url, owner)

    monkeypatch.setattr(admission.stellar_toml, "verify_owner_listed", _moved_meanwhile)

    record, state = asyncio.run(agent.probe())

    assert record.ok is True and record.id is not None
    assert state == "bound"
    assert record.checks["meta"]["state_applied"] is False
    assert heard == [(AGENT, True, record.at)]


def test_listeners_are_not_called_when_the_record_fails(gate, monkeypatch):
    from app.services.store_errors import StoreUnavailable

    heard: list[tuple[str, bool, float]] = []
    admission.on_probe_done(lambda *args: heard.append(args))
    store = admission.get_admission_store()

    async def _down(*_args: Any, **_kwargs: Any) -> tuple[int, bool]:
        raise StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError())

    monkeypatch.setattr(store, "record_probe", _down)

    with pytest.raises(StoreUnavailable):
        asyncio.run(Probed(monkeypatch).probe())
    assert heard == []


def test_a_raising_listener_never_changes_the_probe(gate, monkeypatch, caplog):
    def _broken(agent_id: str, ok: bool, at: float) -> None:
        raise RuntimeError("listener bug")

    admission.on_probe_done(_broken)

    record, state = asyncio.run(Probed(monkeypatch).probe())

    assert (record.ok, state) == (True, "canary")
    assert "probe listener failed" in caplog.text


# ── nothing that names the endpoint is recorded or logged ───────


@pytest.mark.parametrize("post", [_good, _failing, lambda _r: httpx.Response(200, text="<html>parked</html>")])
def test_a_probe_records_and_logs_no_url(gate, monkeypatch, caplog, post):
    with caplog.at_level("DEBUG"):
        record, _state = asyncio.run(Probed(monkeypatch, post=post).probe())

    stored = json.dumps(record.checks)
    for text in (stored, caplog.text):
        assert SECRET not in text
        assert "/run" not in text
    row = _row()
    assert row is not None
    assert SECRET not in json.dumps(row.reasons)
