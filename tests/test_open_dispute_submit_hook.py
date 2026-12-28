"""A wallet-signed escrow v3 `open_dispute`, end to end over HTTP (S2-31 on S2-30's hooks, R-13).

The build route answers the unsigned call, the buyer's wallet (faked) signs
it, `/api/stellar/submit` relays it, and the `open_dispute` entry S2-30 wires
at boot (`main.wire_escrow_v3`) adopts the dispute once the hold reads
Disputed, with the buyer's words from the stash the build made. The table's
entries are pinned in test_escrow_v3_wiring.py and the hook's own rules in
test_dispute_v3.py; this file pins that the pieces meet.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stellar_sdk import Account, Network, TransactionBuilder
from test_dispute_v3 import ESCROW, HOLD, JOB, PAYER, Chain, chain_hold, seed

from app.config import settings
from app.main import app
from app.routers import stellar as stellar_router
from app.services import dispute_store
from app.stellar import client as sc

TX_HASH = "ee" * 32


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    dispute_store._store = None
    monkeypatch.setattr(stellar_router, "SUBMIT_HOOKS", {})
    monkeypatch.setattr(settings, "escrow_v3_contract", ESCROW)
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    yield
    dispute_store._store = None


def _open_dispute_envelope(reason_hash_hex: str) -> str:
    """The buyer's transaction as their wallet returns it: one `open_dispute`, the buyer as source."""
    tx = (
        TransactionBuilder(Account(PAYER, 1), Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
        .append_invoke_contract_function_op(
            ESCROW,
            "open_dispute",
            [sc.addr(PAYER), sc.bytes32(HOLD), sc.bytes32(bytes.fromhex(reason_hash_hex))],
        )
        .set_timeout(30)
        .build()
    )
    return tx.to_xdr()


def test_a_wallet_signed_open_dispute_is_built_relayed_and_adopted(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    # Held on to: the app's shutdown lets go of the store this run wrote to.
    store = dispute_store.get_dispute_store()
    chain = Chain(monkeypatch, chain_hold())
    monkeypatch.setattr(stellar_router.registry_sync, "kick", lambda: None)

    async def lands(_xdr: str) -> dict[str, Any]:
        # The wallet signed and the network took it: the hold now reads Disputed.
        assert chain.hold is not None
        chain.hold = replace(chain.hold, state="disputed")
        return {"hash": TX_HASH, "status": "SUCCESS", "ledger": 7, "return_value": None}

    monkeypatch.setattr(sc, "submit_signed_xdr_async", lands)

    with TestClient(app) as client:
        built = client.post(
            "/api/stellar/build/open-dispute",
            json={"payer": PAYER, "job_id_hex": JOB, "step_index": 0, "reason": "  The wrong language.  "},
        )
        assert built.status_code == 200, built.text
        assert built.json()["reason"] == "The wrong language."
        relayed = client.post(
            "/api/stellar/submit", json={"signed_xdr": _open_dispute_envelope(built.json()["reason_hash_hex"])}
        )

    assert relayed.status_code == 200
    recorded = relayed.json()["recorded"]
    assert recorded["kind"] == "dispute"
    dispute = asyncio.run(store.get_dispute(recorded["dispute_id"]))
    assert dispute is not None
    # The buyer's words, from the stash the build made, matched by the hash
    # the wallet signed.
    assert (dispute.status, dispute.reason, dispute.step_index) == ("open", "The wrong language.", 0)
    row = asyncio.run(store.get_hold(ESCROW, HOLD.hex()))
    assert row is not None and (row.state, row.dispute_tx) == ("disputed", TX_HASH)
