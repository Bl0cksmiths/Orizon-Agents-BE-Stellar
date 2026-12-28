"""A send the RPC answers `DUPLICATE` is already submitted (S2-22, Week 2 stage C).

`DUPLICATE` says these exact bytes are already pending: an earlier send of the
same envelope reached the RPC first. In stage C two processes built identical
transactions on one channel and sequence; one landed, and the other's send was
answered `DUPLICATE`, which surfaced as an error although its transaction
succeeded. Same bytes, same hash: the outcome is that hash's, so a duplicate is
polled exactly as a `PENDING` send is, and nothing is rebuilt, re-signed or
re-fee'd. A fake Soroban RPC stands in for the network.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from stellar_sdk import Account, Keypair, StrKey, TransactionBuilder
from stellar_sdk.soroban_rpc import GetTransactionStatus, SendTransactionStatus

from app.stellar import client as sc

SIGNER = Keypair.from_raw_ed25519_seed(b"\x05" * 32)
CONTRACT = StrKey.encode_contract(b"\x07" * 32)
ACCEPTED = [SendTransactionStatus.PENDING, SendTransactionStatus.DUPLICATE]


class _Sent:
    def __init__(self, status: SendTransactionStatus, tx_hash: str) -> None:
        self.status = status
        self.hash = tx_hash
        self.error_result_xdr = None


class _Final:
    """What `getTransaction` answers once the transaction is in a ledger."""

    def __init__(self, status: GetTransactionStatus) -> None:
        self.status = status
        self.ledger = 7
        self.result_meta_xdr = None
        self.result_xdr = None
        self.diagnostic_events_xdr = None


class _Rpc:
    """Answers every send with `send_status` and every poll with `outcome`,
    recording each call so a test can see nothing ran twice."""

    def __init__(self, send_status: SendTransactionStatus, outcome: GetTransactionStatus) -> None:
        self.send_status = send_status
        self.outcome = outcome
        self.loads = 0
        self.prepared = 0
        self.sent: list[Any] = []
        self.polled: list[str] = []

    def load_account(self, account_id: str) -> Account:
        self.loads += 1
        return Account(account_id, 1)

    def prepare_transaction(self, tx: Any) -> Any:
        self.prepared += 1
        return tx

    def send_transaction(self, envelope: Any) -> _Sent:
        self.sent.append(envelope)
        return _Sent(self.send_status, envelope.hash_hex())

    def get_transaction(self, tx_hash: str) -> _Final:
        self.polled.append(tx_hash)
        return _Final(self.outcome)


def _rpc(
    monkeypatch: pytest.MonkeyPatch,
    send_status: SendTransactionStatus = SendTransactionStatus.DUPLICATE,
    outcome: GetTransactionStatus = GetTransactionStatus.SUCCESS,
) -> _Rpc:
    rpc = _Rpc(send_status, outcome)
    monkeypatch.setattr(sc, "_signer_keypair", lambda: SIGNER)
    monkeypatch.setattr(sc, "_server", lambda *, submit=False: rpc)
    return rpc


def test_every_send_answer_is_either_accepted_or_a_refusal():
    """A send not accepted is treated as refused, and `NotSubmittedError` is
    the promise that nothing can land. That holds while the SDK knows these
    four answers only; a new one must be sorted before it can be trusted."""
    refusals = {SendTransactionStatus.ERROR, SendTransactionStatus.TRY_AGAIN_LATER}
    assert set(SendTransactionStatus) == set(sc._SEND_ACCEPTED) | refusals
    assert not set(sc._SEND_ACCEPTED) & refusals


# ── backend-signed, from the platform account ───────────────────


def test_a_duplicate_send_returns_the_hash_it_signed(monkeypatch):
    rpc = _rpc(monkeypatch)

    tx_hash = sc._send_server_signed(CONTRACT, "submit", [])

    [envelope] = rpc.sent
    assert tx_hash == envelope.hash_hex()
    # Built, prepared and signed once: no rebuild, no second signature, no new fee.
    assert (rpc.loads, rpc.prepared) == (1, 1)
    assert len(envelope.signatures) == 1


@pytest.mark.parametrize("send_status", ACCEPTED)
@pytest.mark.parametrize("outcome", [GetTransactionStatus.SUCCESS, GetTransactionStatus.FAILED])
def test_an_accepted_send_is_polled_to_its_outcome_on_the_loop(monkeypatch, send_status, outcome):
    """A duplicate whose hash reports SUCCESS is a success; one that reports
    FAILED is the same FAILED result a PENDING send gets."""
    rpc = _rpc(monkeypatch, send_status, outcome)

    result = asyncio.run(sc.invoke_with_server_key_async(CONTRACT, "submit", []))

    [envelope] = rpc.sent
    tx_hash = envelope.hash_hex()
    assert result == {"hash": tx_hash, "status": outcome.value, "ledger": 7, "result": None}
    assert rpc.polled == [tx_hash]


@pytest.mark.parametrize("send_status", ACCEPTED)
@pytest.mark.parametrize("outcome", [GetTransactionStatus.SUCCESS, GetTransactionStatus.FAILED])
def test_an_accepted_send_is_polled_to_its_outcome_by_the_script_path(monkeypatch, send_status, outcome):
    rpc = _rpc(monkeypatch, send_status, outcome)

    result = sc.invoke_with_server_key(CONTRACT, "submit", [])

    [envelope] = rpc.sent
    tx_hash = envelope.hash_hex()
    assert result == {"hash": tx_hash, "status": outcome.value, "ledger": 7, "result": None}
    assert rpc.polled == [tx_hash]


def test_a_duplicate_send_is_logged_as_one_not_as_a_failure(monkeypatch, caplog):
    rpc = _rpc(monkeypatch)

    with caplog.at_level(logging.INFO, logger=sc.logger.name):
        sc._send_server_signed(CONTRACT, "submit", [])

    [line] = [r for r in caplog.records if "] submit " in r.getMessage()]
    assert line.levelno == logging.INFO
    assert "duplicate=True" in line.getMessage()
    assert f"tx={rpc.sent[0].hash_hex()}" in line.getMessage()


# ── buyer-signed, through /api/stellar/submit ───────────────────

BUYER = Keypair.from_raw_ed25519_seed(b"\x06" * 32)


def _buyer_signed_xdr() -> str:
    tx = (
        TransactionBuilder(Account(BUYER.public_key, 1), network_passphrase=sc.network_passphrase(), base_fee=100)
        .append_invoke_contract_function_op(contract_id=CONTRACT, function_name="open_dispute", parameters=[])
        .set_timeout(30)
        .build()
    )
    tx.sign(BUYER)
    return tx.to_xdr()


def test_a_duplicate_buyer_send_returns_the_hash_of_the_envelope_as_signed(monkeypatch):
    rpc = _rpc(monkeypatch)
    signed_xdr = _buyer_signed_xdr()

    tx_hash = sc._send_signed_xdr(signed_xdr)

    [envelope] = rpc.sent
    # The buyer's envelope went out once, byte for byte: nothing re-signed it.
    assert envelope.to_xdr() == signed_xdr
    assert tx_hash == envelope.hash_hex()


@pytest.mark.parametrize("send_status", ACCEPTED)
@pytest.mark.parametrize("outcome", [GetTransactionStatus.SUCCESS, GetTransactionStatus.FAILED])
def test_an_accepted_buyer_send_is_polled_to_its_outcome(monkeypatch, send_status, outcome):
    """A double submit of one signed envelope answers its outcome, so the
    route's 200 (and its post-hook on SUCCESS) follows; a FAILED one is the
    route's FAILED 200, never `submit_failed`."""
    rpc = _rpc(monkeypatch, send_status, outcome)
    signed_xdr = _buyer_signed_xdr()

    on_the_loop = asyncio.run(sc.submit_signed_xdr_async(signed_xdr))
    blocking = sc.submit_signed_xdr(signed_xdr)

    tx_hash = rpc.sent[0].hash_hex()
    assert on_the_loop == blocking
    assert (on_the_loop["hash"], on_the_loop["status"], on_the_loop["ledger"]) == (tx_hash, outcome.value, 7)
    assert on_the_loop["explorer"].endswith(f"/tx/{tx_hash}")
    assert rpc.polled == [tx_hash, tx_hash]


def test_a_duplicate_buyer_send_is_not_logged_as_a_failed_send(monkeypatch, caplog):
    _rpc(monkeypatch)

    with caplog.at_level(logging.INFO, logger=sc.logger.name):
        sc._send_signed_xdr(_buyer_signed_xdr())

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    [line] = [r for r in caplog.records if "] submit-signed " in r.getMessage()]
    assert "duplicate=True" in line.getMessage()


@pytest.mark.parametrize("refused", [SendTransactionStatus.ERROR, SendTransactionStatus.TRY_AGAIN_LATER])
def test_a_refused_buyer_send_is_still_not_submitted(monkeypatch, refused):
    """The other side of the line: the RPC holds nothing, nothing is polled."""
    rpc = _rpc(monkeypatch, refused)

    with pytest.raises(sc.NotSubmittedError, match="submit failed"):
        sc._send_signed_xdr(_buyer_signed_xdr())

    assert len(rpc.sent) == 1
    assert rpc.polled == []
