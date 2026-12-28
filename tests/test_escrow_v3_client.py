"""Escrow v3 view reads, faked at `sc.simulate_read` (no network).

`simulate_read` already turns addresses into G… strings and bytes into hex, so
the fakes answer in that JSON-safe shape, exactly as the RPC path would.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import escrow_v3
from app.stellar import client as sc

ESCROW = "CESCROWV3TESTESCROWV3TESTESCROWV3TESTESCROWV3TESTESCROW3"
AUTH = bytes.fromhex("69674817df02349835cafafe3a53ff863ae97c1e0a59806f640afd69d919f958")
HOLD = escrow_v3.hold_id_for(AUTH, 0)
OWNER = "GOWNERAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
PAYER = "GBUYERAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NOT_FOUND = "simulate failed: HostError: Error(Contract, #2)\nEvent log: ..."


def hold_record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "auth_id": AUTH.hex(),
        "job_id": "cd" * 16,
        "index": 0,
        "agent_id": "agt_a",
        "owner": OWNER,
        "payer": PAYER,
        "amount": 120_000,
        "release_after": 1_800_086_400,
        "settled_at": 1_800_000_000,
        "state": 0,
        "refunded": 0,
    }
    base.update(overrides)
    return base


def auth_record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "payer": PAYER,
        "label": "pln_0a1b2c3d",
        "max_amount": 420_000,
        "spent": 120_000,
        "expires_at": 1_800_003_600,
        "revoked": False,
        "settled": True,
        "holds": 1,
    }
    base.update(overrides)
    return base


def fake_reads(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def simulate_read(contract_id: str, fn: str, args: list[Any] | None = None, *_: Any, **__: Any) -> Any:
        calls.append((contract_id, fn))
        answer = answers[fn]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(sc, "simulate_read", simulate_read)
    return calls


@pytest.mark.parametrize(("wire", "name"), [(0, "held"), (1, "disputed"), (2, "released"), (3, "resolved")])
def test_read_hold_maps_u32_states(monkeypatch: pytest.MonkeyPatch, wire: int, name: str) -> None:
    fake_reads(monkeypatch, {"hold": hold_record(state=wire)})
    hold = escrow_v3.read_hold(ESCROW, HOLD)
    assert hold is not None
    assert hold.state == name
    assert hold.hold_id == HOLD
    assert hold.escrow == ESCROW


def test_read_hold_maps_u32_states_and_rejects_4(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"hold": hold_record(state=4)})
    with pytest.raises(ValueError, match="hold state 4"):
        escrow_v3.read_hold(ESCROW, HOLD)


def test_read_hold_rejects_the_enum_vector_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"hold": hold_record(state=["Held"])})
    with pytest.raises(ValueError, match="hold state"):
        escrow_v3.read_hold(ESCROW, HOLD)


def test_read_hold_carries_settled_at_and_refunded(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"hold": hold_record(state=3, refunded=60_000)})
    hold = escrow_v3.read_hold(ESCROW, HOLD)
    assert hold is not None
    assert (hold.settled_at, hold.refunded, hold.paid) == (1_800_000_000, 60_000, 60_000)
    assert (hold.owner, hold.payer, hold.job_id.hex(), hold.index) == (OWNER, PAYER, "cd" * 16, 0)
    assert isinstance(hold.amount, int)


def test_read_hold_not_found_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"hold": RuntimeError(NOT_FOUND)})
    assert escrow_v3.read_hold(ESCROW, HOLD) is None


def test_read_hold_other_errors_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"hold": RuntimeError("simulate failed: timeout")})
    with pytest.raises(RuntimeError, match="timeout"):
        escrow_v3.read_hold(ESCROW, HOLD)


def test_read_hold_refuses_a_record_missing_a_field(monkeypatch: pytest.MonkeyPatch) -> None:
    record = hold_record()
    del record["refunded"]
    fake_reads(monkeypatch, {"hold": record})
    with pytest.raises(RuntimeError, match="v3 shape"):
        escrow_v3.read_hold(ESCROW, HOLD)


def test_read_authorization_has_spent_and_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"authorization": auth_record()})
    auth = escrow_v3.read_authorization(ESCROW, AUTH)
    assert auth == escrow_v3.V3Authorization(
        payer=PAYER,
        label="pln_0a1b2c3d",
        max_amount=420_000,
        spent=120_000,
        expires_at=1_800_003_600,
        revoked=False,
        settled=True,
        holds=1,
    )


def test_read_authorization_not_found_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"authorization": RuntimeError(NOT_FOUND)})
    assert escrow_v3.read_authorization(ESCROW, AUTH) is None


def test_read_authorization_refuses_the_v2_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    record = auth_record()
    del record["holds"]
    fake_reads(monkeypatch, {"authorization": record})
    with pytest.raises(RuntimeError, match="v3 shape"):
        escrow_v3.read_authorization(ESCROW, AUTH)


def test_holds_of_parses_hex_ids_in_settle_order(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [escrow_v3.hold_id_for(AUTH, i) for i in range(3)]
    fake_reads(monkeypatch, {"holds_of": [i.hex() for i in ids]})
    assert escrow_v3.holds_of(ESCROW, AUTH) == ids


def test_holds_of_unknown_auth_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reads(monkeypatch, {"holds_of": RuntimeError(NOT_FOUND)})
    assert escrow_v3.holds_of(ESCROW, AUTH) == []


def test_read_roles_is_cached_per_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    escrow_v3.forget_roles()
    calls = fake_reads(
        monkeypatch,
        {"version": 3, "token": "CTOKEN", "settler": "GSETTLER", "arbiter": "GARBITER"},
    )
    first = escrow_v3.read_roles(ESCROW)
    second = escrow_v3.read_roles(ESCROW)
    assert first == second == escrow_v3.Roles(version=3, token="CTOKEN", settler="GSETTLER", arbiter="GARBITER")
    assert len(calls) == 4
    assert escrow_v3.cached_roles(ESCROW) == first
    escrow_v3.forget_roles()
    assert escrow_v3.cached_roles(ESCROW) is None


def test_read_roles_failure_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    escrow_v3.forget_roles()
    fake_reads(monkeypatch, {"version": RuntimeError("simulate failed: rpc down")})
    with pytest.raises(RuntimeError):
        escrow_v3.read_roles(ESCROW)
    assert escrow_v3.cached_roles(ESCROW) is None


def test_hold_ids_parses_a_settle_result() -> None:
    ids = [escrow_v3.hold_id_for(AUTH, i) for i in range(2)]
    assert sc.hold_ids(ids) == ids
    assert sc.hold_ids([i.hex() for i in ids]) == ids
    assert sc.hold_ids([]) == []
    assert sc.hold_ids([b"\x00" * 16]) is None
    assert sc.hold_ids("ab" * 32) is None
    assert sc.hold_ids(["zz"]) is None
