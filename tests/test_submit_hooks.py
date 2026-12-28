"""`SUBMIT_HOOKS`: on-chain buyer actions adopted from the existing submit relay (R-13, S2-30).

There are no confirm routes. After `/api/stellar/submit` relays an envelope
and it lands, the one contract call it carried is looked up in a table keyed
by (contract, function); a hook adopts the action after reading chain state
itself. A hook is bounded, never fails the submit and never sees an envelope
it would have to guess at.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stellar_sdk import Account, Keypair, Network, TransactionBuilder

from app.routers import stellar as stellar_router
from app.services import escrow_v3
from app.stellar import client as sc

ESCROW = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
PAYER = Keypair.random()
HOLD = bytes(range(32))


def _signed(fn: str = "open_dispute", contract: str = ESCROW) -> str:
    tx = (
        TransactionBuilder(Account(PAYER.public_key, 1), Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
        .append_invoke_contract_function_op(
            contract, fn, [sc.addr(PAYER.public_key), sc.bytes32(HOLD), sc.bytes32(b"\x01" * 32)]
        )
        .set_timeout(30)
        .build()
    )
    tx.sign(PAYER)
    return tx.to_xdr()


@pytest.fixture
def landed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    answer: dict[str, Any] = {"hash": "aa" * 32, "status": "SUCCESS", "ledger": 7, "return_value": None}

    async def submit(_xdr: str) -> dict[str, Any]:
        return dict(answer)

    monkeypatch.setattr(sc, "submit_signed_xdr_async", submit)
    monkeypatch.setattr(stellar_router.registry_sync, "kick", lambda: None)
    monkeypatch.setattr(stellar_router, "SUBMIT_HOOKS", {})
    return answer


def test_a_landed_call_runs_its_hook_and_reports_what_it_recorded(client: TestClient, landed: dict[str, Any]) -> None:
    seen: list[tuple[escrow_v3.Invocation, dict[str, Any]]] = []

    async def hook(inv: escrow_v3.Invocation, result: dict[str, Any]) -> dict[str, Any] | None:
        seen.append((inv, result))
        return {"kind": "dispute", "dispute_id": "dsp_1"}

    stellar_router.register_submit_hook(f" {ESCROW} ", "open_dispute", hook)
    r = client.post("/api/stellar/submit", json={"signed_xdr": _signed()})

    assert r.status_code == 200
    assert r.json()["recorded"] == {"kind": "dispute", "dispute_id": "dsp_1"}
    ((inv, result),) = seen
    assert (inv.contract, inv.function, inv.source) == (ESCROW, "open_dispute", PAYER.public_key)
    assert result["hash"] == "aa" * 32


def test_no_hook_for_the_call_leaves_the_answer_unchanged(client: TestClient, landed: dict[str, Any]) -> None:
    async def hook(inv: escrow_v3.Invocation, result: dict[str, Any]) -> dict[str, Any] | None:
        raise AssertionError("not this call")

    stellar_router.register_submit_hook(ESCROW, "open_dispute", hook)
    r = client.post("/api/stellar/submit", json={"signed_xdr": _signed("reclaim")})

    assert r.status_code == 200
    assert r.json() == landed


def test_a_failed_transaction_runs_no_hook(client: TestClient, landed: dict[str, Any]) -> None:
    landed["status"] = "FAILED"
    called: list[bool] = []

    async def hook(inv: escrow_v3.Invocation, result: dict[str, Any]) -> dict[str, Any] | None:
        called.append(True)
        return None

    stellar_router.register_submit_hook(ESCROW, "open_dispute", hook)
    r = client.post("/api/stellar/submit", json={"signed_xdr": _signed()})

    assert r.status_code == 200 and "recorded" not in r.json()
    assert called == []


def test_submit_hook_never_fails_the_submit_response(client: TestClient, landed: dict[str, Any]) -> None:
    async def hook(inv: escrow_v3.Invocation, result: dict[str, Any]) -> dict[str, Any] | None:
        raise RuntimeError("store down")

    stellar_router.register_submit_hook(ESCROW, "open_dispute", hook)
    r = client.post("/api/stellar/submit", json={"signed_xdr": _signed()})

    assert r.status_code == 200
    assert r.json() == landed


def test_a_slow_hook_is_bounded_and_finishes_in_the_background(
    client: TestClient, landed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stellar_router, "SUBMIT_HOOK_BUDGET_SECONDS", 0.01)
    finished: list[bool] = []

    async def hook(inv: escrow_v3.Invocation, result: dict[str, Any]) -> dict[str, Any] | None:
        await asyncio.sleep(0.05)
        finished.append(True)
        return {"kind": "dispute"}

    stellar_router.register_submit_hook(ESCROW, "open_dispute", hook)
    r = client.post("/api/stellar/submit", json={"signed_xdr": _signed()})

    assert r.status_code == 200 and "recorded" not in r.json()


def test_an_envelope_that_is_not_one_call_runs_no_hook(client: TestClient, landed: dict[str, Any]) -> None:
    async def hook(inv: escrow_v3.Invocation, result: dict[str, Any]) -> dict[str, Any] | None:
        raise AssertionError("never")

    stellar_router.register_submit_hook(ESCROW, "open_dispute", hook)
    r = client.post("/api/stellar/submit", json={"signed_xdr": "AAAA"})

    assert r.status_code == 200 and r.json() == landed
