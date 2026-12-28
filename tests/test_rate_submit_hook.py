"""The ledger v3 `rate` submit hook (S2-33, OD-E12): a landed buyer rating goes on its hold.

`/api/stellar/submit` relays the buyer's signed `rate`; once it lands the hook
writes the rating and its hash to the hold and drops the agent's cached score.
A double `/submit` of one envelope runs the hook twice (fix/s2-22): the second
run answers the same and writes nothing. The store is the in-memory one and
the chain is never called.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from stellar_sdk import Account, Keypair, Network, StrKey, TransactionBuilder

from app.config import settings
from app.main import app
from app.routers import stellar as stellar_router
from app.services import dispute_store, dispute_svc, rating_v3, reputation_svc
from app.services.dispute_store import InMemoryDisputeStore
from app.services.escrow_v3 import Invocation
from app.stellar import client as sc
from tests.test_dispute_store_v3 import a_hold

PAYER = Keypair.from_raw_ed25519_seed(bytes(range(32))).public_key
OTHER = Keypair.from_raw_ed25519_seed(bytes(range(1, 33))).public_key
ESCROW = StrKey.encode_contract(bytes(range(32, 64)))
LEDGER = StrKey.encode_contract(bytes(range(64, 96)))
HOLD = a_hold(0).hold_id_hex
TX = "ee" * 32
LANDED: dict[str, object] = {"hash": TX, "status": "SUCCESS", "ledger": 7}
RECORDED = {"kind": "rating", "escrow_contract": ESCROW, "hold_id_hex": HOLD}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryDisputeStore]:
    store = InMemoryDisputeStore()
    asyncio.run(store.record_holds([replace(a_hold(0), escrow=ESCROW, payer=PAYER)]))
    invalidated: list[tuple[str, str]] = []
    monkeypatch.setattr(rating_v3, "get_dispute_store", lambda: store)
    monkeypatch.setattr(
        reputation_svc, "invalidate_rep", lambda agent, *, ledger="legacy": invalidated.append((agent, ledger))
    )
    store.invalidated = invalidated  # type: ignore[attr-defined]
    yield store


def _rate(payer: str = PAYER, hold: str = HOLD, rating: Any = 80, source: str = PAYER) -> Invocation:
    return Invocation(contract=LEDGER, function="rate", args=[payer, ESCROW, hold, rating], source=source)


def _rating(store: InMemoryDisputeStore) -> Any:
    return asyncio.run(store.hold_ratings([(ESCROW, HOLD)]))[(ESCROW, HOLD)]


def test_a_landed_rating_is_recorded_on_its_hold(store) -> None:
    assert asyncio.run(rating_v3.adopt_submitted_rating(_rate(), LANDED)) == RECORDED
    got = _rating(store)
    assert (got.buyer_rating, got.buyer_rating_tx) == (80, TX)
    assert got.buyer_rated_at is not None
    assert store.invalidated == [(a_hold(0).agent_id, "v3")]


def test_the_hook_run_twice_for_one_hash_answers_the_same_and_writes_once(store, monkeypatch) -> None:
    first = asyncio.run(rating_v3.adopt_submitted_rating(_rate(), LANDED))
    stamped = _rating(store).buyer_rated_at
    writes: list[Any] = []
    monkeypatch.setattr(store, "set_hold_rating", lambda *a, **k: writes.append(a))
    second = asyncio.run(rating_v3.adopt_submitted_rating(_rate(), LANDED))
    assert first == second == RECORDED
    assert writes == []
    assert _rating(store).buyer_rated_at == stamped
    assert len(store.invalidated) == 1


@pytest.mark.parametrize(
    "invocation",
    [
        _rate(source=OTHER),
        _rate(payer=OTHER, source=OTHER),
        _rate(hold="11" * 32),
        _rate(hold="not-a-hold"),
        _rate(rating="80"),
        Invocation(contract=LEDGER, function="rate", args=[PAYER, ESCROW, HOLD], source=PAYER),
    ],
)
def test_a_call_that_is_not_this_payer_rating_a_known_hold_records_nothing(store, invocation) -> None:
    assert asyncio.run(rating_v3.adopt_submitted_rating(invocation, LANDED)) is None
    assert _rating(store).buyer_rating is None
    assert store.invalidated == []


def test_no_hash_records_nothing(store) -> None:
    assert asyncio.run(rating_v3.adopt_submitted_rating(_rate(), {"status": "SUCCESS"})) is None


def _rate_envelope() -> str:
    tx = (
        TransactionBuilder(Account(PAYER, 1), Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
        .append_invoke_contract_function_op(
            LEDGER, "rate", [sc.addr(PAYER), sc.addr(ESCROW), sc.bytes32(bytes.fromhex(HOLD)), sc.u32(80)]
        )
        .set_timeout(30)
        .build()
    )
    return tx.to_xdr()


def test_a_double_submit_of_one_envelope_records_one_rating(store, monkeypatch) -> None:
    monkeypatch.setattr(sc, "network_passphrase", lambda: Network.TESTNET_NETWORK_PASSPHRASE)
    monkeypatch.setattr(stellar_router, "SUBMIT_HOOKS", {})
    stellar_router.register_submit_hook(LEDGER, "rate", rating_v3.adopt_submitted_rating)
    envelope = _rate_envelope()
    answers = [asyncio.run(stellar_router._after_submit(envelope, dict(LANDED), TX)) for _ in range(2)]
    assert answers == [RECORDED, RECORDED]
    assert (_rating(store).buyer_rating, _rating(store).buyer_rating_tx) == (80, TX)
    assert len(store.invalidated) == 1


@pytest.fixture
def booted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    dispute_store._store = None
    monkeypatch.setattr(stellar_router, "SUBMIT_HOOKS", {})
    monkeypatch.setattr(dispute_svc, "ON_RESOLVED", [])
    monkeypatch.setattr(settings, "escrow_v3_contract", "")
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    yield
    dispute_store._store = None


def test_boot_registers_rate_on_ledger_v3(booted, monkeypatch) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER)
    with TestClient(app):
        hooks = dict(stellar_router.SUBMIT_HOOKS)
    assert hooks == {(LEDGER, "rate"): rating_v3.adopt_submitted_rating}


def test_no_ledger_v3_registers_no_rate_hook(booted, monkeypatch) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")
    with TestClient(app):
        assert dict(stellar_router.SUBMIT_HOOKS) == {}
