"""The ledger v3 client's arguments, error names and Replay rule (S2-33).

`channels.invoke` and the build are fakes: nothing here reaches the network.
The arguments are decoded back from their SCVals, so a wrong type or order —
a weight slipped in, the escrow dropped — fails here rather than on chain.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from stellar_sdk import Keypair, StrKey, scval

from app.config import settings
from app.services import rating_v3
from app.stellar import channels
from app.stellar import client as sc

SCORER = Keypair.random().public_key
PAYER = Keypair.random().public_key
LEDGER_V3 = StrKey.encode_contract(b"\x31" * 32)
ESCROW = StrKey.encode_contract(b"\x32" * 32)
HOLD = "ab" * 32


@pytest.fixture
def invoked(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def invoke(contract_id, function_name, args, *, auth_signer=None):
        calls.append({"contract": contract_id, "fn": function_name, "args": args, "auth_signer": auth_signer})
        return {"hash": "f" * 64, "status": "SUCCESS", "ledger": 7, "result": None}

    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    monkeypatch.setattr(settings, "stellar_signing_key", "S-set")
    monkeypatch.setattr(sc, "signer_public_key", lambda: SCORER)
    monkeypatch.setattr(channels, "invoke", invoke)
    return calls


def _native(args: list[Any]) -> list[Any]:
    out = []
    for arg in args:
        value = scval.to_native(arg)
        out.append(value.address if hasattr(value, "address") else value)
    return out


def test_submit_auto_names_the_hold_and_no_weight(invoked):
    res = asyncio.run(rating_v3.submit_auto(ESCROW, HOLD, 85))
    assert res["status"] == "SUCCESS"
    (call,) = invoked
    assert (call["contract"], call["fn"], call["auth_signer"]) == (LEDGER_V3, "submit_for_receipt", None)
    assert _native(call["args"]) == [SCORER, ESCROW, bytes.fromhex(HOLD), 85, "auto"]
    assert [a.type.name for a in call["args"]] == ["SCV_ADDRESS", "SCV_ADDRESS", "SCV_BYTES", "SCV_U32", "SCV_SYMBOL"]


def test_record_dispute_names_the_hold(invoked):
    asyncio.run(rating_v3.record_dispute(ESCROW, HOLD))
    (call,) = invoked
    assert (call["fn"], call["auth_signer"]) == ("record_dispute", None)
    assert _native(call["args"]) == [SCORER, ESCROW, bytes.fromhex(HOLD)]


def test_replay_on_record_dispute_is_recorded(invoked, monkeypatch):
    async def replay(*_a, **_k):
        raise sc.ContractError("simulation failed", 7)

    monkeypatch.setattr(channels, "invoke", replay)
    res = asyncio.run(rating_v3.record_dispute(ESCROW, HOLD))
    assert res["status"] == "SUCCESS" and res["replayed"] is True and res["hash"] is None


@pytest.mark.parametrize("code", [1, 20, 21, 22])
def test_other_record_dispute_refusals_raise(invoked, monkeypatch, code):
    async def refuse(*_a, **_k):
        raise sc.ContractError("simulation failed", code)

    monkeypatch.setattr(channels, "invoke", refuse)
    with pytest.raises(sc.ContractError):
        asyncio.run(rating_v3.record_dispute(ESCROW, HOLD))


def test_build_rate_xdr_is_sourced_by_the_payer(invoked, monkeypatch):
    built: list[tuple[str, str, list[Any], str]] = []

    def build(contract_id, function_name, args, source):
        built.append((contract_id, function_name, args, source))
        return "AAAA"

    monkeypatch.setattr(sc, "build_invoke_xdr", build)
    assert rating_v3.build_rate_xdr(PAYER, ESCROW, HOLD, 60) == "AAAA"
    ((contract, fn, args, source),) = built
    assert (contract, fn, source) == (LEDGER_V3, "rate", PAYER)
    assert _native(args) == [PAYER, ESCROW, bytes.fromhex(HOLD), 60]


@pytest.mark.parametrize("rating", [-1, 101, True, 50.0])
def test_a_rating_off_the_scale_is_refused_before_any_send(invoked, rating):
    with pytest.raises(ValueError, match="0 to 100"):
        asyncio.run(rating_v3.submit_auto(ESCROW, HOLD, rating))
    assert invoked == []


@pytest.mark.parametrize("hold", ["AB" * 32, "ab" * 31, "zz" * 32])
def test_a_malformed_hold_id_is_refused_before_any_send(invoked, hold):
    with pytest.raises(ValueError, match="64 lowercase hex"):
        asyncio.run(rating_v3.submit_auto(ESCROW, hold, 80))
    assert invoked == []


def test_no_ledger_configured_refuses(invoked, monkeypatch):
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")
    with pytest.raises(RuntimeError, match="REPUTATION_LEDGER_V3 is unset"):
        asyncio.run(rating_v3.submit_auto(ESCROW, HOLD, 80))
    assert rating_v3.config_gap() is not None and rating_v3.config_gap().status == "disabled"


def test_config_gap_follows_the_writer(invoked):
    assert rating_v3.config_gap() is None


@pytest.mark.parametrize(
    ("code", "name"),
    [(1, "Unauthorized"), (7, "Replay"), (20, "NotAllowed"), (21, "ReceiptMismatch"), (22, "NotSettled"), (9, None)],
)
def test_contract_errors_map_to_names(code, name):
    exc = sc.ContractError("simulation failed: secret text", code)
    expected = name or f"contract error #{code}"
    assert rating_v3.failure_reason(exc) == expected
    assert rating_v3.error_token(exc) == expected


def test_anything_else_is_an_rpc_error_with_no_text():
    exc = sc.InFlightError("send failed: details", "a" * 64)
    assert rating_v3.failure_reason(exc) == "rpc error"
    assert rating_v3.error_token(exc) == "rpc"
    assert rating_v3.failure_reason(OSError("boom")) == "rpc error"
