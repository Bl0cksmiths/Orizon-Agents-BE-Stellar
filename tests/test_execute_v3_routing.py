"""The escrow chosen per authorization (S2-30): the auth id's width is its version.

16 bytes (32 hex) is v2, 32 bytes (64 hex) is v3, whatever
`ESCROW_VERSION_FOR_NEW_RUNS` says: that flag steers only which escrow a NEW
authorization is built on. A v3 authorization is read on the configured v3
instance, and only once its cached roles prove it is a v3 escrow holding this
deployment's asset with this backend as its settler (D-5).
"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any

import pytest
from escrow_fakes import AUTH, ESCROW, make_plan, record
from fastapi.testclient import TestClient
from stellar_sdk import Keypair, scval

from app.config import settings
from app.routers import orchestrator as orchestrator_router
from app.schemas import ExecuteRequest, StoredPlan, Task
from app.services import authorization_guard as guard
from app.services import escrow_v3, execution_svc
from app.state import state
from app.stellar import client as sc

V3 = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
TOKEN = "CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC"
SETTLER = Keypair.from_raw_ed25519_seed(bytes([7]) * 32)
ARBITER = "GBBON62B6ZGBV5WFA3GGCNL3CNVJNWASQD5YSUWWUAGUBC7LBX5UVOUG"
AUTH3 = "69674817df02349835cafafe3a53ff863ae97c1e0a59806f640afd69d919f958"
# Real strkeys: the v3 authorize builds `sc.addr(payer)`, which parses them.
PAYER = "GA7AI5TAJEZA27I666DSJC4MUJYBEWUYNNZWPU7R2ONA7IZQVO6R5OQV"
OTHER = Keypair.from_raw_ed25519_seed(bytes([9]) * 32).public_key
PLAN_ID = "pln_0a1b2c3d"


def v3_record(**overrides: Any) -> dict[str, Any]:
    base = record(now=time.time(), payer=PAYER)
    base.pop("agent_id")
    base.update(label=PLAN_ID, holds=0)
    base.update(overrides)
    return base


class Chain:
    """Answers `simulate_read` for the v2 escrow and the v3 instance, and counts every read."""

    def __init__(self, **v3: Any) -> None:
        self.v2: dict[str, Any] = {"version": 2, "authorization": record(now=time.time(), payer=PAYER)}
        self.v3: dict[str, Any] = {
            "version": 3,
            "token": TOKEN,
            "settler": SETTLER.public_key,
            "arbiter": ARBITER,
            "authorization": v3_record(),
        }
        self.v3.update(v3)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, contract_id: str, fn: str, args: list[Any] | None = None, *_: Any, **__: Any) -> Any:
        self.calls.append((contract_id, fn))
        answer = (self.v3 if contract_id == V3 else self.v2)[fn]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def reads(self, contract: str) -> list[str]:
        return [fn for c, fn in self.calls if c == contract]


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch) -> Chain:
    fake = Chain()
    ids = sc.ContractIds(
        agent_registry="", reputation_ledger="", payment_escrow=ESCROW, attestation_registry="", asset_sac=TOKEN
    )
    monkeypatch.setattr(sc, "contract_ids", lambda: ids)
    monkeypatch.setattr(sc, "simulate_read", fake)
    monkeypatch.setattr(sc, "escrow_version", lambda contract: fake(contract, "version"))
    monkeypatch.setattr(sc, "signer_public_key", lambda: SETTLER.public_key)
    monkeypatch.setattr(settings, "escrow_v3_contract", V3)
    monkeypatch.setattr(settings, "escrow_version_for_new_runs", 2)
    guard.forget_versions()
    guard.forget_claims()
    escrow_v3.forget_roles()
    yield fake
    guard.forget_versions()
    guard.forget_claims()
    escrow_v3.forget_roles()
    state.plans.pop(PLAN_ID, None)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    calls: list[tuple[str, str | None]] = []

    async def execute_plan(plan: StoredPlan, *, auth_id_hex: str | None = None, payer: str | None = None) -> str:
        calls.append((plan.id, auth_id_hex))
        task_id = f"tsk_{len(calls):016x}"
        state.add_task(Task(id=task_id, intent=plan.intent, agents=1, spent=0.0, status="running"))
        return task_id

    monkeypatch.setattr(orchestrator_router, "execute_plan", execute_plan)
    return calls


def live_plan() -> StoredPlan:
    plan = make_plan(PLAN_ID, created_at=time.time())
    state.plans[plan.id] = plan
    return plan


def execute(client: TestClient, auth: str) -> Any:
    return client.post("/api/orchestrator/execute", json={"plan_id": PLAN_ID, "auth_id_hex": auth, "payer": PAYER})


# ── build_authorize and the network flag ────────────────────────────────


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, list[Any]]]:
    calls: list[tuple[str, str, list[Any]]] = []

    def build(contract_id: str, fn: str, args: list[Any], source: str) -> str:
        calls.append((contract_id, fn, args))
        return "AAAA"

    monkeypatch.setattr(sc, "build_invoke_xdr", build)
    return calls


def test_flag_3_builds_v3_authorize_with_nonce_and_returns_auth_id(
    client: TestClient, chain: Chain, built: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "escrow_version_for_new_runs", 3)
    r = client.post(
        "/api/stellar/build/authorize", json={"payer": PAYER, "agent_id": PLAN_ID, "max_amount_stroops": 420_000}
    )
    assert r.status_code == 200, r.text
    ((contract, fn, args),) = built
    assert (contract, fn) == (V3, "authorize")
    payer, nonce, label, amount, expires = (scval.to_native(a) for a in args)
    assert (payer.address, label, amount) == (PAYER, PLAN_ID, 420_000)
    assert isinstance(nonce, bytes) and len(nonce) == 16
    body = r.json()
    assert body["escrow_version"] == 3
    assert body["escrow_contract"] == V3
    assert body["auth_id_hex"] == escrow_v3.auth_id_for(PAYER, nonce).hex()
    assert body["expires_at"] == expires


def test_two_v3_builds_draw_fresh_nonces(
    client: TestClient, chain: Chain, built: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "escrow_version_for_new_runs", 3)
    body = {"payer": PAYER, "agent_id": PLAN_ID, "max_amount_stroops": 420_000}
    first = client.post("/api/stellar/build/authorize", json=body).json()["auth_id_hex"]
    second = client.post("/api/stellar/build/authorize", json=body).json()["auth_id_hex"]
    assert first != second


def test_flag_2_builds_v2_authorize_and_says_so(client: TestClient, chain: Chain, built: list[Any]) -> None:
    r = client.post(
        "/api/stellar/build/authorize", json={"payer": PAYER, "agent_id": PLAN_ID, "max_amount_stroops": 420_000}
    )
    assert r.status_code == 200, r.text
    ((contract, fn, args),) = built
    assert (contract, fn, len(args)) == (ESCROW, "authorize", 4)
    body = r.json()
    assert body["escrow_version"] == 2
    assert body.get("auth_id_hex") is None and body.get("escrow_contract") is None


@pytest.mark.parametrize("flag", [2, 3])
def test_network_reports_the_flag_at_the_top_level(
    client: TestClient, chain: Chain, monkeypatch: pytest.MonkeyPatch, flag: int
) -> None:
    monkeypatch.setattr(settings, "escrow_version_for_new_runs", flag)
    body = client.get("/api/stellar/network").json()
    assert body["escrow_version_for_new_runs"] == flag
    assert "payment_escrow_v3" not in body["contracts"]  # R-01: the book's names only


# ── execute: the escrow its id names ────────────────────────────────────


def test_execute_request_accepts_both_widths_and_nothing_else() -> None:
    assert ExecuteRequest(plan_id=PLAN_ID, auth_id_hex=AUTH).auth_id_hex == AUTH
    assert ExecuteRequest(plan_id=PLAN_ID, auth_id_hex=AUTH3.upper()).auth_id_hex == AUTH3.upper()
    for bad in ("ab" * 24, "ab" * 33, "zz" * 32):
        with pytest.raises(ValueError):
            ExecuteRequest(plan_id=PLAN_ID, auth_id_hex=bad)


def test_v2_auth_executes_on_v2_while_flag_is_3(
    client: TestClient, chain: Chain, runs: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "escrow_version_for_new_runs", 3)
    live_plan()
    r = execute(client, AUTH)
    assert r.status_code == 200, r.text
    assert runs == [(PLAN_ID, AUTH)]
    assert chain.reads(V3) == []
    assert chain.reads(ESCROW) == ["version"]
    assert guard.claimed_by(AUTH) is not None


def test_v3_auth_executes_while_flag_is_back_to_2(client: TestClient, chain: Chain, runs: list[Any]) -> None:
    live_plan()
    r = execute(client, AUTH3)
    assert r.status_code == 200, r.text
    assert runs == [(PLAN_ID, AUTH3)]
    assert chain.reads(ESCROW) == []
    assert sorted(chain.reads(V3)) == ["arbiter", "settler", "token", "version"]
    assert guard.claimed_by(AUTH3) is not None


def test_v3_roles_are_read_once_per_contract(client: TestClient, chain: Chain, runs: list[Any]) -> None:
    live_plan()
    execute(client, AUTH3)
    guard.forget_claims()
    execute(client, AUTH3[:-2] + "00")
    assert chain.reads(V3).count("version") == 1


def test_v3_auth_refused_503_when_contract_unset_or_version_not_3(
    client: TestClient, chain: Chain, runs: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    live_plan()
    monkeypatch.setattr(settings, "escrow_v3_contract", "")
    r = execute(client, AUTH3)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "escrow_v3_misconfigured")
    monkeypatch.setattr(settings, "escrow_v3_contract", V3)
    chain.v3["version"] = 2
    r = execute(client, AUTH3)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "escrow_v3_misconfigured")
    assert runs == []
    assert guard.claimed_by(AUTH3) is None


@pytest.mark.parametrize(("role", "value"), [("token", OTHER), ("settler", OTHER)])
def test_v3_misconfigured_token_is_503(
    client: TestClient, chain: Chain, runs: list[Any], role: str, value: str
) -> None:
    live_plan()
    chain.v3[role] = value
    r = execute(client, AUTH3)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "escrow_v3_misconfigured")
    assert value not in r.text  # never the values
    assert runs == []


def test_unreadable_v3_roles_are_503_and_not_cached(client: TestClient, chain: Chain, runs: list[Any]) -> None:
    live_plan()
    chain.v3["version"] = RuntimeError("simulate failed: rpc down")
    r = execute(client, AUTH3)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "authorization_unreadable")
    chain.v3["version"] = 3
    assert execute(client, AUTH3).status_code == 200


# ── execute_plan's own check, on v3 ─────────────────────────────────────


def _authorize(chain: Chain, **overrides: Any) -> int | None:
    chain.v3["authorization"] = v3_record(**overrides)
    plan = make_plan(PLAN_ID, created_at=time.time())
    return asyncio.run(execution_svc._authorize_for_execute(plan, AUTH3, PAYER))


def test_v3_authorization_pays_for_its_plan(chain: Chain) -> None:
    assert _authorize(chain) == 420_000
    assert chain.reads(ESCROW) == []


@pytest.mark.parametrize(
    ("overrides", "status", "code"),
    [
        ({"label": "pln_ffffffff"}, 409, "authorization_plan_mismatch"),
        ({"payer": OTHER}, 403, "authorization_payer_mismatch"),
        ({"settled": True}, 409, "authorization_spent"),
        ({"revoked": True}, 409, "authorization_spent"),
        ({"max_amount": 1}, 409, "authorization_insufficient"),
        ({"expires_at": 1}, 409, "authorization_expiring"),
    ],
)
def test_label_mismatch_on_v3_is_authorization_plan_mismatch(
    chain: Chain, overrides: dict[str, Any], status: int, code: str
) -> None:
    with pytest.raises(execution_svc.AuthorizationRefusedError) as info:
        _authorize(chain, **overrides)
    assert (info.value.status_code, info.value.detail) == (status, code)


def test_v3_authorization_not_found_and_unreadable(chain: Chain) -> None:
    chain.v3["authorization"] = RuntimeError("simulate failed: HostError: Error(Contract, #2)")
    with pytest.raises(execution_svc.AuthorizationRefusedError) as info:
        asyncio.run(execution_svc._authorize_for_execute(make_plan(PLAN_ID), AUTH3, PAYER))
    assert info.value.detail == "authorization_not_found"
    chain.v3["authorization"] = RuntimeError("simulate failed: rpc down")
    with pytest.raises(execution_svc.AuthorizationRefusedError) as info:
        asyncio.run(execution_svc._authorize_for_execute(make_plan(PLAN_ID), AUTH3, PAYER))
    assert info.value.detail == "authorization_unreadable"


def test_guard_ownership_reads_the_v3_label(chain: Chain) -> None:
    verified = asyncio.run(guard.verify_ownership(AUTH3, PAYER, PLAN_ID))
    assert verified.escrow_version == 3 and verified.authorization is not None
    chain.v3["authorization"] = v3_record(label="pln_ffffffff")
    with pytest.raises(guard.AuthorizationRefused) as info:
        asyncio.run(guard.verify_ownership(AUTH3, PAYER, PLAN_ID))
    assert info.value.code == "authorization_plan_mismatch"


# ── custody back to the payer ───────────────────────────────────────────


def test_release_authorization_v3_branch_and_frozen_signature(chain: Chain, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (
        str(inspect.signature(execution_svc.release_authorization))
        == "(auth_id_hex: 'str', *, reason: 'str') -> 'str | None'"
    )
    monkeypatch.setattr(settings, "stellar_signing_key", SETTLER.secret)
    settles: list[tuple[str, bytes, bytes, list[Any]]] = []

    async def settle(contract: str, auth_id: bytes, job_id: bytes, payouts: list[Any]) -> dict[str, Any]:
        settles.append((contract, auth_id, job_id, payouts))
        return {"hash": "ab" * 32, "status": "SUCCESS", "ledger": 9, "result": []}

    monkeypatch.setattr(escrow_v3, "settle", settle)
    assert asyncio.run(execution_svc.release_authorization(AUTH3, reason="plan_unknown")) == "ab" * 32
    ((contract, auth_id, job_id, payouts),) = settles
    assert (contract, auth_id.hex(), len(job_id), payouts) == (V3, AUTH3, 16, [])
    assert chain.reads(ESCROW) == []  # the v2 escrow's version is never asked


@pytest.mark.parametrize(
    "outcome",
    [
        sc.ContractError("prepare failed: HostError: Error(Contract, #7)", 7),
        sc.InFlightError("poll failed", "cd" * 32),
        {"hash": "cd" * 32, "status": "FAILED"},
        {"hash": "cd" * 32, "status": "timeout"},
    ],
    ids=["refused", "in_flight", "failed", "timeout"],
)
def test_release_authorization_v3_answers_none_unless_confirmed(
    chain: Chain, monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    monkeypatch.setattr(settings, "stellar_signing_key", SETTLER.secret)

    async def settle(*_: Any) -> dict[str, Any]:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(escrow_v3, "settle", settle)
    assert asyncio.run(execution_svc.release_authorization(AUTH3, reason="capacity_exhausted")) is None


def test_release_authorization_v3_without_a_contract_sends_nothing(
    chain: Chain, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "stellar_signing_key", SETTLER.secret)
    monkeypatch.setattr(settings, "escrow_v3_contract", "")

    async def settle(*_: Any) -> dict[str, Any]:
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(escrow_v3, "settle", settle)
    assert asyncio.run(execution_svc.release_authorization(AUTH3, reason="plan_unknown")) is None


# ── reclaim ─────────────────────────────────────────────────────────────


def test_reclaim_builds_on_v3_for_a_64_hex_id(client: TestClient, chain: Chain, built: list[Any]) -> None:
    chain.v3["authorization"] = v3_record(expires_at=int(time.time()) - 60)
    r = client.post("/api/stellar/build/reclaim", json={"payer": PAYER, "auth_id_hex": AUTH3})
    assert r.status_code == 200, r.text
    ((contract, fn, args),) = built
    assert (contract, fn) == (V3, "reclaim")
    assert scval.to_native(args[1]).hex() == AUTH3


def test_reclaim_on_v3_refuses_a_settled_authorization(client: TestClient, chain: Chain, built: list[Any]) -> None:
    chain.v3["authorization"] = v3_record(settled=True)
    r = client.post("/api/stellar/build/reclaim", json={"payer": PAYER, "auth_id_hex": AUTH3})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "authorization_settled")
    assert built == []


def test_reclaim_refuses_an_uppercase_or_odd_width_id(client: TestClient, chain: Chain) -> None:
    for bad in (AUTH3.upper(), "ab" * 24):
        r = client.post("/api/stellar/build/reclaim", json={"payer": PAYER, "auth_id_hex": bad})
        assert r.status_code == 422
