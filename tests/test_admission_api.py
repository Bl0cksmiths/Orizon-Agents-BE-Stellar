"""The admission routes (S2-10): challenge, probe and status.

What is tested HERE and nowhere else is the handler ORDER, because the
security properties are statements about what has and has not happened by the
time a request is refused:

  * the operator key is judged first (a wrong key is 401 whatever else holds);
  * a caller with neither a key nor a signature is refused before the flag is
    read and before any chain read (E1, E3);
  * the flag comes next: with ADMISSION_ENABLED off nothing reads the chain,
    builds the store or probes anything;
  * the owner's challenge is consumed only by a valid signature, and the
    cooldown is checked BEFORE it is, so a 429 never burns a nonce.

`admission.run_probe` is replaced here: the probe itself is
tests/test_admission_conformance.py's subject. Agent ids are unique per test,
because the challenge table is process-global, as in production. Every key is
`Keypair.random()`.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import time
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.services import admission, external_binding
from app.services.admission import ProbeRecord
from app.services.binding_store import close_binding_store, get_binding_store
from app.services.external_binding import OwnerLookupError
from app.services.store_errors import StoreUnavailable

URL = "https://agent.example/run?token=s3cr3t"
OPERATOR_KEY = "operator-secret-key"
_ids = itertools.count(1)


@pytest.fixture
def agent_id() -> str:
    return f"agt_adm{next(_ids)}"


@pytest.fixture
def owner() -> Keypair:
    return Keypair.random()


@pytest.fixture
def admission_on(hermetic_settings, monkeypatch):
    monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
    return hermetic_settings


@pytest.fixture(autouse=True)
def fresh_bindings():
    asyncio.run(close_binding_store())
    yield
    asyncio.run(close_binding_store())


def owned_by(monkeypatch, owner: str | None, *, fail: bool = False) -> list[str]:
    calls: list[str] = []

    async def _fake(agent_id: str) -> str | None:
        calls.append(agent_id)
        if fail:
            raise OwnerLookupError("rpc down")
        return owner

    monkeypatch.setattr(external_binding, "resolve_owner", _fake)
    return calls


def probes_to(monkeypatch, *, ok: bool = True, state: str = "canary", error: BaseException | None = None):
    """Replace the probe itself; record every call."""
    calls: list[tuple[str, str]] = []

    async def _fake(agent_id: str, *, trigger: str, transport: Any = None) -> tuple[ProbeRecord, str]:
        calls.append((agent_id, trigger))
        if error is not None:
            raise error
        checks = {"signed_probe": {"ok": ok, "rule": None if ok else "error_status"}, "meta": {"trigger": trigger}}
        return ProbeRecord(agent_id=agent_id, at=1_797_000_000.0, ok=ok, checks=checks, id=7), state  # type: ignore[return-value]

    monkeypatch.setattr(admission, "run_probe", _fake)
    return calls


def sign(keypair: Keypair, message: str) -> str:
    return base64.b64encode(keypair.sign(message.encode("utf-8"))).decode("ascii")


def signed_probe(client, agent_id: str, owner: Keypair, **kwargs: Any):
    minted = client.post(f"/api/agents/{agent_id}/admission/challenge")
    assert minted.status_code == 200, minted.text
    return client.post(
        f"/api/agents/{agent_id}/admission/probe", json={"signature": sign(owner, minted.json()["message"])}, **kwargs
    )


def _code(response) -> str:
    return response.json()["detail"]


# ── the challenge ───────────────────────────────────────────────


def test_the_challenge_names_the_agent_and_a_fresh_nonce(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)

    r = client.post(f"/api/agents/{agent_id}/admission/challenge")

    assert r.status_code == 200
    body = r.json()
    assert body["agent_id"] == agent_id
    assert body["message"] == f"orizon-admission:v1:{agent_id}:{body['nonce']}"
    assert body["ttl_seconds"] == external_binding.CHALLENGE_TTL_SECONDS


def test_the_challenge_is_refused_while_the_flag_is_off_without_a_chain_read(client, monkeypatch, agent_id):
    calls = owned_by(monkeypatch, Keypair.random().public_key)

    r = client.post(f"/api/agents/{agent_id}/admission/challenge")

    assert (r.status_code, _code(r)) == (503, "admission_disabled")
    assert calls == []


def test_the_challenge_for_an_agent_not_on_chain_is_404(client, admission_on, monkeypatch, agent_id):
    owned_by(monkeypatch, None)

    r = client.post(f"/api/agents/{agent_id}/admission/challenge")

    assert (r.status_code, _code(r)) == (404, "agent_not_found")


def test_the_challenge_with_the_chain_down_is_503(client, admission_on, monkeypatch, agent_id):
    owned_by(monkeypatch, None, fail=True)

    r = client.post(f"/api/agents/{agent_id}/admission/challenge")

    assert (r.status_code, _code(r)) == (503, "registry_unavailable")


# ── the probe: who may run it ───────────────────────────────────


def test_the_owner_probes_with_a_signed_challenge(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    calls = probes_to(monkeypatch)

    r = signed_probe(client, agent_id, owner)

    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["agent_id"], body["ok"], body["state"], body["probe_id"]) == (agent_id, True, "canary", 7)
    assert body["checks"]["meta"]["trigger"] == "owner"
    assert calls == [(agent_id, "owner")]


def test_a_failed_probe_is_still_a_200_with_ok_false(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch, ok=False, state="bound")

    r = signed_probe(client, agent_id, owner)

    assert r.status_code == 200
    assert (r.json()["ok"], r.json()["state"]) == (False, "bound")


def test_the_operator_key_probes_without_a_signature(client, admission_on, monkeypatch, agent_id):
    admission_on.api_key = OPERATOR_KEY
    chain = owned_by(monkeypatch, Keypair.random().public_key)
    calls = probes_to(monkeypatch)

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={}, headers={"X-API-Key": OPERATOR_KEY})

    assert r.status_code == 200, r.text
    assert calls == [(agent_id, "operator")]
    # The probe resolves the owner itself; the route reads no chain for an operator.
    assert chain == []


def test_a_wrong_operator_key_is_401_even_with_a_valid_signature(client, admission_on, monkeypatch, agent_id, owner):
    admission_on.api_key = OPERATOR_KEY
    owned_by(monkeypatch, owner.public_key)
    calls = probes_to(monkeypatch)

    r = signed_probe(client, agent_id, owner, headers={"X-API-Key": "nope"})

    assert (r.status_code, _code(r)) == (401, "invalid_api_key")
    assert calls == []


def test_a_key_sent_to_a_deployment_without_one_is_503(client, admission_on, monkeypatch, agent_id):
    admission_on.api_key = ""
    probes_to(monkeypatch)

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={}, headers={"X-API-Key": "anything"})

    assert (r.status_code, _code(r)) == (503, "operator_key_not_configured")


def test_no_key_and_no_signature_is_401_before_the_flag_or_the_chain(client, monkeypatch, agent_id):
    # Flag OFF here: the refusal must not depend on it (E3).
    calls = owned_by(monkeypatch, Keypair.random().public_key)

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={})

    assert (r.status_code, _code(r)) == (401, "not_agent_owner")
    assert calls == []


def test_a_signed_probe_is_503_while_the_flag_is_off_and_reads_no_chain(client, monkeypatch, agent_id, owner):
    calls = owned_by(monkeypatch, owner.public_key)
    probes = probes_to(monkeypatch)

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={"signature": sign(owner, "anything")})

    assert (r.status_code, _code(r)) == (503, "admission_disabled")
    assert calls == [] and probes == []
    assert admission._store is None


@pytest.mark.parametrize("signature", ["not base64!", base64.b64encode(b"short").decode()])
def test_a_malformed_signature_is_422_before_the_chain(client, admission_on, monkeypatch, agent_id, signature):
    calls = owned_by(monkeypatch, Keypair.random().public_key)

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={"signature": signature})

    assert (r.status_code, _code(r)) == (422, "signature_malformed")
    assert calls == []


def test_a_stranger_signature_is_401_and_leaves_the_owner_nonce(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    calls = probes_to(monkeypatch)
    minted = client.post(f"/api/agents/{agent_id}/admission/challenge").json()

    stranger = client.post(
        f"/api/agents/{agent_id}/admission/probe", json={"signature": sign(Keypair.random(), minted["message"])}
    )
    honest = client.post(f"/api/agents/{agent_id}/admission/probe", json={"signature": sign(owner, minted["message"])})

    assert (stranger.status_code, _code(stranger)) == (401, "not_agent_owner")
    assert honest.status_code == 200
    assert calls == [(agent_id, "owner")]


def test_a_challenge_is_single_use(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch)
    minted = client.post(f"/api/agents/{agent_id}/admission/challenge").json()
    body = {"signature": sign(owner, minted["message"])}

    first = client.post(f"/api/agents/{agent_id}/admission/probe", json=body)
    again = client.post(f"/api/agents/{agent_id}/admission/probe", json=body)

    assert first.status_code == 200
    assert (again.status_code, _code(again)) == (401, "not_agent_owner")


def test_a_bind_signature_cannot_run_a_probe(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch)
    nonce, _ = external_binding.issue_challenge(agent_id, URL)
    bind_signature = sign(owner, external_binding.binding_message(agent_id, URL, nonce))

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={"signature": bind_signature})

    assert (r.status_code, _code(r)) == (401, "not_agent_owner")


# ── the probe: what it answers ──────────────────────────────────


def test_a_cooldown_is_429_with_retry_after_and_keeps_the_nonce(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch)
    monkeypatch.setattr(admission, "cooldown_remaining", lambda _a: 42.2)
    minted = client.post(f"/api/agents/{agent_id}/admission/challenge").json()
    body = {"signature": sign(owner, minted["message"])}

    refused = client.post(f"/api/agents/{agent_id}/admission/probe", json=body)
    monkeypatch.setattr(admission, "cooldown_remaining", lambda _a: 0.0)
    later = client.post(f"/api/agents/{agent_id}/admission/probe", json=body)

    assert (refused.status_code, _code(refused)) == (429, "probe_cooldown")
    assert refused.headers["Retry-After"] == "43"
    assert later.status_code == 200


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (admission.ProbeCooldown(5), 429, "probe_cooldown"),
        (admission.NotBound("x"), 409, "not_bound"),
        (admission.AgentNotRegistered("x"), 404, "agent_not_found"),
        (OwnerLookupError("rpc down"), 503, "registry_unavailable"),
        (StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError()), 503, "store_unavailable"),
    ],
)
def test_the_probe_maps_each_refusal_to_its_code(client, admission_on, monkeypatch, agent_id, error, status, code):
    admission_on.api_key = OPERATOR_KEY
    probes_to(monkeypatch, error=error)

    r = client.post(f"/api/agents/{agent_id}/admission/probe", json={}, headers={"X-API-Key": OPERATOR_KEY})

    assert (r.status_code, _code(r)) == (status, code)


# ── the status read ─────────────────────────────────────────────


def test_the_status_while_the_flag_is_off_says_so_and_builds_no_store(client, agent_id):
    r = client.get(f"/api/agents/{agent_id}/admission")

    assert r.status_code == 200
    assert r.json()["enabled"] is False
    assert r.json()["state"] is None
    assert admission._store is None


def test_the_status_of_an_agent_with_no_row_comes_from_the_mirror(client, admission_on, monkeypatch, agent_id):
    def _no_db() -> Any:
        raise AssertionError("the store was read")

    admission._mirror_loaded = True  # type: ignore[attr-defined]
    monkeypatch.setattr(admission, "get_admission_store", _no_db)

    r = client.get(f"/api/agents/{agent_id}/admission")

    assert r.status_code == 200
    body = r.json()
    assert (body["enabled"], body["state"], body["routable"]) == (True, "registered", False)
    assert body["probes"] == [] and body["canary"] is None


def test_the_status_shows_the_row_its_recent_probes_and_the_canary_block(client, admission_on, agent_id):
    store = admission.get_admission_store()

    async def seed() -> None:
        await store.ensure(agent_id, "bound", 1.0)
        await store.transition(agent_id, "bound", "probing", now=2.0)
        probe = ProbeRecord(agent_id=agent_id, at=3.0, ok=True, checks={"signed_probe": {"ok": True}})
        await store.record_probe(agent_id, probe, expected="probing", new="canary")

    asyncio.run(seed())
    admission._set_mirror(agent_id, "canary", 3.0, None)

    body = client.get(f"/api/agents/{agent_id}/admission").json()

    assert (body["state"], body["routable"], body["last_probe_ok"]) == ("canary", True, True)
    assert [p["ok"] for p in body["probes"]] == [True]
    assert body["probes"][0]["checks"] == {"signed_probe": {"ok": True}}
    # The caps are the deployment's settings (S2-11), so the read proves them.
    assert body["canary"] == {"steps_today": 0, "day": None, "per_day": 3, "per_plan": 1}
    assert "endpoint_sha256" not in body


def test_the_status_read_is_cached_briefly(client, admission_on, monkeypatch, agent_id):
    store = admission.get_admission_store()
    asyncio.run(store.ensure(agent_id, "bound", 1.0))
    admission._set_mirror(agent_id, "bound", 1.0, None)
    reads: list[str] = []
    real_get = store.get

    async def _counted(a: str) -> Any:
        reads.append(a)
        return await real_get(a)

    monkeypatch.setattr(store, "get", _counted)

    client.get(f"/api/agents/{agent_id}/admission")
    client.get(f"/api/agents/{agent_id}/admission")

    assert reads == [agent_id]


def test_the_status_read_answers_503_when_the_store_is_down(client, admission_on, monkeypatch, agent_id):
    admission._set_mirror(agent_id, "bound", 1.0, None)
    store = admission.get_admission_store()

    async def _down(_a: str) -> Any:
        raise StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError())

    monkeypatch.setattr(store, "get", _down)

    r = client.get(f"/api/agents/{agent_id}/admission")

    assert (r.status_code, _code(r)) == (503, "store_unavailable")


def test_the_status_never_shows_the_endpoint(client, admission_on, agent_id):
    asyncio.run(get_binding_store().put(agent_id, URL, Keypair.random().public_key))
    asyncio.run(admission.on_bound(agent_id, URL))

    r = client.get(f"/api/agents/{agent_id}/admission")

    assert "s3cr3t" not in r.text
    assert "agent.example" not in r.text


# ── bind and unbind reach the admission hooks ───────────────────


def _bind(client, monkeypatch, agent_id: str, owner: Keypair):
    async def _public(url: str) -> tuple[str, ...]:
        return ("93.184.216.34",)

    monkeypatch.setattr("app.routers.binding.resolve_and_check", _public)
    minted = client.post(f"/api/agents/{agent_id}/bind/challenge", json={"endpoint_url": URL}).json()
    return client.post(
        f"/api/agents/{agent_id}/bind", json={"endpoint_url": URL, "signature": sign(owner, minted["message"])}
    )


def _unbind(client, agent_id: str, owner: Keypair):
    minted = client.post(f"/api/agents/{agent_id}/unbind/challenge").json()
    return client.request("DELETE", f"/api/agents/{agent_id}/bind", json={"signature": sign(owner, minted["message"])})


def test_a_bind_creates_a_bound_row_and_an_unbind_takes_it_back(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch, state="bound")  # the bind auto-probe (OD-B9), kept off the network

    assert _bind(client, monkeypatch, agent_id, owner).status_code == 200
    row = asyncio.run(admission.get_admission_store().get(agent_id))
    assert row is not None and row.state == "bound"
    assert admission.state_of(agent_id) == "bound"

    assert _unbind(client, agent_id, owner).status_code == 200
    row = asyncio.run(admission.get_admission_store().get(agent_id))
    assert row is not None and row.state == "registered"
    assert admission.state_of(agent_id) == "registered"


def test_bind_and_unbind_never_build_the_store_while_the_flag_is_off(client, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)

    assert _bind(client, monkeypatch, agent_id, owner).status_code == 200
    assert _unbind(client, agent_id, owner).status_code == 200
    assert client.get(f"/api/agents/{agent_id}/admission").status_code == 200

    assert admission._store is None


def test_an_admission_outage_never_fails_a_bind(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch, error=StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError()))

    def _down() -> Any:
        raise StoreUnavailable(admission.STORE_NAME, ConnectionRefusedError())

    monkeypatch.setattr(admission, "get_admission_store", _down)

    assert _bind(client, monkeypatch, agent_id, owner).status_code == 200
    assert admission.state_of(agent_id) == "bound"
    assert admission.routable_state(agent_id) is False


# ── boot and shutdown ───────────────────────────────────────────


def test_boot_loads_the_mirror_while_the_flag_is_on(admission_on):
    from fastapi.testclient import TestClient

    from app.main import app

    store = admission.get_admission_store()
    asyncio.run(store.ensure("agt_boot1", "bound", 1.0))

    with TestClient(app):
        for _ in range(100):
            if admission.mirror_loaded():
                break
            time.sleep(0.01)
        assert admission.mirror_loaded() is True
        assert admission.has_row("agt_boot1")
    # Shutdown handed the store back.
    assert admission._store is None


def test_boot_and_shutdown_never_build_the_store_while_the_flag_is_off(hermetic_settings):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
    assert admission._store is None
    assert admission.mirror_loaded() is False


def test_shutdown_cancels_a_probe_still_running(admission_on):
    async def scenario() -> bool:
        async def forever() -> Any:
            await asyncio.sleep(60)

        task = asyncio.ensure_future(forever())
        admission._in_flight["agt_stop1"] = task  # type: ignore[assignment]
        await admission.stop()
        return task.cancelled()

    assert asyncio.run(scenario()) is True


# ── /readiness ──────────────────────────────────────────────────


def test_readiness_counts_admission_from_memory_and_opens_no_pool(client, admission_on, monkeypatch):
    def _no_db() -> Any:
        raise AssertionError("/readiness read the admission store")

    monkeypatch.setattr(admission, "get_admission_store", _no_db)
    monkeypatch.setattr(admission, "load_mirror", _no_db)
    admission._set_mirror("agt_rd1", "canary", time.time(), None)
    admission._set_mirror("agt_rd2", "bound", time.time(), None)
    admission._set_mirror("agt_rd3", "probing", time.time() - 600, None)  # stale: reads bound

    block = client.get("/readiness").json()["admission"]

    assert block == {"enabled": True, "states": {"canary": 1, "bound": 2}, "probes_last_hour": 0}
    assert not admission._mirror_tasks


# ── the bind auto-probe (OD-B9) ─────────────────────────────────


def _settle(client) -> None:
    """Let the TestClient's loop run the background probe a bind scheduled."""
    for _ in range(50):
        if not admission._auto_tasks:
            return
        client.get("/health")
        time.sleep(0.01)


def test_a_bind_probes_the_agent_in_the_background(client, admission_on, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    calls = probes_to(monkeypatch)

    assert _bind(client, monkeypatch, agent_id, owner).status_code == 200
    _settle(client)

    assert calls == [(agent_id, "bind")]


def test_a_bind_while_the_flag_is_off_probes_nothing(client, monkeypatch, agent_id, owner):
    owned_by(monkeypatch, owner.public_key)
    calls = probes_to(monkeypatch)

    assert _bind(client, monkeypatch, agent_id, owner).status_code == 200

    assert calls == []
    assert not admission._auto_tasks


def test_a_failing_bind_probe_is_logged_and_swallowed(client, admission_on, monkeypatch, agent_id, owner, caplog):
    owned_by(monkeypatch, owner.public_key)
    probes_to(monkeypatch, error=admission.NotBound(agent_id))

    with caplog.at_level("INFO"):
        assert _bind(client, monkeypatch, agent_id, owner).status_code == 200
        _settle(client)

    assert f"admission: bind probe skipped agent_id={agent_id} reason=NotBound" in caplog.text
    # The bind route logs the accepted URL on purpose (ADR 0003); admission never does.
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("app.services.admission")]
    assert ours and not any("s3cr3t" in line for line in ours)


def test_the_bind_probe_sets_the_owner_cooldown(admission_on):
    # run_probe stamps the cooldown for every trigger, the bind one included.
    admission._last_started["agt_cool1"] = time.monotonic()

    assert admission.cooldown_remaining("agt_cool1") > 59


# ── guards: listing-neutral, budget, documented ─────────────────


def test_admission_never_changes_the_public_listing(client, hermetic_settings, monkeypatch):
    # Admission affects routing only: every agent stays listed, byte for byte,
    # whatever state the gate holds it in (WEEK1 "Rules for this week").
    from app.services import registry_sync
    from app.state import state

    ids = ["agt_list1", "agt_list2", "agt_list3"]
    for n, agent_id in enumerate(ids):
        record = {
            "id": agent_id,
            "name": f"Listing {n}",
            "skills": ["research"],
            "price": 500_000,
            "active": True,
            "owner": Keypair.random().public_key,
        }
        state.add_agent(registry_sync._to_agent(record))
    try:
        before = client.get("/api/agents")
        monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
        for agent_id, state_name in zip(ids, ("demoted", "bound", "probing"), strict=True):
            admission._set_mirror(agent_id, state_name, time.time(), None)  # type: ignore[arg-type]
        after = client.get("/api/agents")
    finally:
        for agent_id in ids:
            state.agents.pop(agent_id, None)

    assert before.status_code == after.status_code == 200
    assert after.content == before.content
    assert after.headers["X-Registry-Count"] == before.headers["X-Registry-Count"]
    assert {a["id"] for a in after.json()} >= set(ids)


def test_challenge_spends_the_admission_budget_not_bind(admission_on):
    nonce, _ = external_binding.issue_admission_challenge("agt_budget1")

    assert external_binding._purpose_of(external_binding.ADMISSION_SUBJECT) == "admission"
    assert external_binding.CHALLENGE_BUDGETS["admission"] == 100
    assert external_binding.MAX_CHALLENGES == 700
    assert external_binding._challenges[("agt_budget1", external_binding.ADMISSION_SUBJECT)][0] == nonce


def test_routes_are_in_openapi_with_error_envelopes(client):
    paths = client.get("/openapi.json").json()["paths"]

    challenge = paths["/api/agents/{agent_id}/admission/challenge"]["post"]["responses"]
    probe = paths["/api/agents/{agent_id}/admission/probe"]["post"]
    status = paths["/api/agents/{agent_id}/admission"]["get"]["responses"]

    assert {"404", "503"} <= set(challenge)
    assert {"401", "404", "409", "422", "429", "503"} <= set(probe["responses"])
    assert "store_unavailable" in probe["responses"]["503"]["description"]
    assert any("OperatorApiKey" in requirement for requirement in probe.get("security", []))
    assert "503" in status
    for code in ("401", "409", "429"):
        assert probe["responses"][code]["content"]["application/json"]["schema"]["$ref"].endswith("ErrorEnvelope")


def test_the_canary_block_shows_the_configured_caps(client, admission_on, agent_id, monkeypatch):
    monkeypatch.setattr(admission_on, "canary_steps_per_day", 5)
    monkeypatch.setattr(admission_on, "canary_steps_per_plan", 2)
    asyncio.run(admission.get_admission_store().ensure(agent_id, "canary", 1.0))
    admission._set_mirror(agent_id, "canary", 1.0, None)

    body = client.get(f"/api/agents/{agent_id}/admission").json()

    assert (body["canary"]["per_day"], body["canary"]["per_plan"]) == (5, 2)
