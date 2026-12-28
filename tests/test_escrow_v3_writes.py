"""Escrow v3 writes and the signed-envelope decode (S2-30), faked at `channels.invoke`.

Every write goes through `channels.invoke` (R-02). Channel auth is
source-account: the role key is the invoke operation's source, so `settle` and
`release` pass no `auth_signer` (the platform key is the v3 settler, and
`release` needs no auth) and only `resolve` names the arbiter.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from stellar_sdk import Account, Asset, Keypair, Network, TransactionBuilder, scval

from app.services import escrow_v3
from app.stellar import channels
from app.stellar import client as sc

ESCROW = "CDLGVMX3XB5S7CJ4SQSWYY4Y3D3RYTYJMDEDVH6NP25WQAIEMF4CB2NY"
SETTLER = Keypair.random()
ARBITER = Keypair.random()
PAYER = Keypair.random()
AUTH = bytes.fromhex("69674817df02349835cafafe3a53ff863ae97c1e0a59806f640afd69d919f958")
HOLD = escrow_v3.hold_id_for(AUTH, 0)


@pytest.fixture
def invoked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def invoke(contract_id: str, fn: str, args: list[Any], *, auth_signer: Keypair | None = None) -> Any:
        calls.append({"contract": contract_id, "fn": fn, "args": args, "auth_signer": auth_signer})
        return {"hash": "aa" * 32, "status": "SUCCESS", "ledger": 1, "result": None}

    monkeypatch.setattr(channels, "invoke", invoke)
    monkeypatch.setattr(sc, "_signer_keypair", lambda: SETTLER)
    monkeypatch.setattr(escrow_v3.settings, "arbiter_signing_key", ARBITER.secret)
    return calls


def native(arg: Any) -> Any:
    return scval.to_native(arg)


def test_settle_is_signed_by_source_account_with_no_auth_signer(invoked: list[dict[str, Any]]) -> None:
    asyncio.run(escrow_v3.settle(ESCROW, AUTH, b"\x01" * 16, [sc.Payout(agent_id="agt_a", amount=120_000)]))
    (call,) = invoked
    assert (call["fn"], call["auth_signer"]) == ("settle", None)
    assert native(call["args"][0]).address == SETTLER.public_key
    assert native(call["args"][1]) == AUTH
    assert native(call["args"][2]) == b"\x01" * 16


def test_settle_refuses_a_v2_width_auth_id(invoked: list[dict[str, Any]]) -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        asyncio.run(escrow_v3.settle(ESCROW, b"\x00" * 16, b"\x01" * 16, []))
    assert invoked == []


def test_release_needs_no_signer(invoked: list[dict[str, Any]]) -> None:
    asyncio.run(escrow_v3.release(ESCROW, HOLD))
    (call,) = invoked
    assert (call["fn"], call["auth_signer"], native(call["args"][0])) == ("release", None, HOLD)


def test_resolve_is_signed_by_the_arbiter(invoked: list[dict[str, Any]]) -> None:
    asyncio.run(escrow_v3.resolve(ESCROW, HOLD, 10_000, b"\x02" * 32))
    (call,) = invoked
    assert call["fn"] == "resolve"
    assert call["auth_signer"].public_key == ARBITER.public_key
    assert native(call["args"][0]).address == ARBITER.public_key
    assert [native(a) for a in call["args"][1:]] == [HOLD, 10_000, b"\x02" * 32]


def test_resolve_without_the_arbiter_key_sends_nothing(
    invoked: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(escrow_v3.settings, "arbiter_signing_key", "")
    with pytest.raises(escrow_v3.ArbiterNotConfigured):
        asyncio.run(escrow_v3.resolve(ESCROW, HOLD, 0, b"\x02" * 32))
    assert invoked == []


@pytest.mark.parametrize("bps", [-1, 10_001])
def test_resolve_refuses_bps_out_of_range(invoked: list[dict[str, Any]], bps: int) -> None:
    with pytest.raises(ValueError, match="refund_bps"):
        asyncio.run(escrow_v3.resolve(ESCROW, HOLD, bps, b"\x02" * 32))
    assert invoked == []


def test_build_open_dispute_is_sourced_from_the_payer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def build(contract_id: str, fn: str, args: list[Any], source: str) -> str:
        seen.update(contract=contract_id, fn=fn, args=args, source=source)
        return "XDR"

    monkeypatch.setattr(sc, "build_invoke_xdr", build)
    assert escrow_v3.build_open_dispute_xdr(ESCROW, PAYER.public_key, HOLD, b"\x03" * 32) == "XDR"
    assert (seen["contract"], seen["fn"], seen["source"]) == (ESCROW, "open_dispute", PAYER.public_key)
    assert native(seen["args"][0]).address == PAYER.public_key
    assert [native(a) for a in seen["args"][1:]] == [HOLD, b"\x03" * 32]


def _envelope(*ops: tuple[str, list[Any]], source: Keypair = PAYER, op_source: str | None = None) -> str:
    builder = TransactionBuilder(Account(source.public_key, 1), Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
    for fn, args in ops:
        if fn == "payment":
            builder.append_payment_op(destination=ARBITER.public_key, asset=Asset.native(), amount="1")
        else:
            builder.append_invoke_contract_function_op(ESCROW, fn, args, source=op_source)
    tx = builder.set_timeout(30).build()
    tx.sign(source)
    return tx.to_xdr()


def _dispute_args() -> list[Any]:
    return [sc.addr(PAYER.public_key), sc.bytes32(HOLD), sc.bytes32(b"\x03" * 32)]


def test_decode_invocation_reads_the_single_contract_call() -> None:
    inv = escrow_v3.decode_invocation(_envelope(("open_dispute", _dispute_args())))
    assert inv is not None
    assert (inv.contract, inv.function, inv.source) == (ESCROW, "open_dispute", PAYER.public_key)
    assert inv.args == [PAYER.public_key, HOLD.hex(), "03" * 32]


def test_decode_invocation_takes_the_operation_source_over_the_envelope() -> None:
    inv = escrow_v3.decode_invocation(_envelope(("open_dispute", _dispute_args()), op_source=ARBITER.public_key))
    assert inv is not None and inv.source == ARBITER.public_key


@pytest.mark.parametrize(
    "xdr",
    [
        _envelope(("open_dispute", _dispute_args()), ("open_dispute", _dispute_args())),
        _envelope(("payment", [])),
        "not-xdr",
    ],
    ids=["two_ops", "not_an_invoke", "garbage"],
)
def test_decode_invocation_single_call_only(xdr: str) -> None:
    assert escrow_v3.decode_invocation(xdr) is None


def test_decode_invocation_refuses_a_fee_bump() -> None:
    inner = TransactionBuilder(Account(PAYER.public_key, 1), Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100)
    tx = inner.append_invoke_contract_function_op(ESCROW, "open_dispute", _dispute_args()).set_timeout(30).build()
    tx.sign(PAYER)
    bump = TransactionBuilder.build_fee_bump_transaction(
        ARBITER.public_key, 200, tx, Network.TESTNET_NETWORK_PASSPHRASE
    )
    bump.sign(ARBITER)
    assert escrow_v3.decode_invocation(bump.to_xdr()) is None
