"""Escrow v3 ids, against the contract's own golden vector (SC #10, docs/escrow-v3-interface.md "Ids").

The vector is asserted in Rust by `auth_and_hold_ids_match_the_golden_vector`;
reproducing it here proves the backend derives the same 32-byte ids the
contract does, so a hold id computed before a settle lands names the hold the
chain wrote.
"""

from __future__ import annotations

import pytest

from app.services import escrow_v3

PAYER = "GA7AI5TAJEZA27I666DSJC4MUJYBEWUYNNZWPU7R2ONA7IZQVO6R5OQV"
NONCE = bytes([0x11]) * 16
AUTH = "69674817df02349835cafafe3a53ff863ae97c1e0a59806f640afd69d919f958"


def test_auth_id_matches_contract_vector() -> None:
    assert escrow_v3.auth_id_for(PAYER, NONCE).hex() == AUTH


@pytest.mark.parametrize(
    ("index", "expected"),
    [
        (0, "0f7b02617ee4b59856059046456fe1d2ab2826ed01e9eefa8edc52371511685f"),
        (15, "548b68fa147a3bf8b9542fe322e8482e98815793e561791b5ccf36580fbfe795"),
    ],
)
def test_hold_id_is_sha256_auth_and_be_u32(index: int, expected: str) -> None:
    assert escrow_v3.hold_id_for(bytes.fromhex(AUTH), index).hex() == expected


def test_auth_id_refuses_a_nonce_that_is_not_16_bytes() -> None:
    with pytest.raises(ValueError, match="16 bytes"):
        escrow_v3.auth_id_for(PAYER, b"\x11" * 15)


def test_hold_id_refuses_a_v2_width_auth_id_and_a_negative_index() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        escrow_v3.hold_id_for(b"\x00" * 16, 0)
    with pytest.raises(ValueError, match="u32"):
        escrow_v3.hold_id_for(bytes.fromhex(AUTH), -1)


@pytest.mark.parametrize(
    ("auth_id_hex", "v3"),
    [("ab" * 16, False), ("ab" * 32, True), ("ab" * 24, False), ("", False), ("AB" * 32, True)],
)
def test_is_v3_auth_by_width(auth_id_hex: str, v3: bool) -> None:
    assert escrow_v3.is_v3_auth(auth_id_hex) is v3


def test_v3_errors_are_labels_for_every_canon_code() -> None:
    assert sorted(escrow_v3.V3_ERRORS) == list(range(1, 15))
    assert escrow_v3.V3_ERRORS[13] == "bad_state"


def test_v3_contract_refuses_an_unset_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(escrow_v3.settings, "escrow_v3_contract", "  ")
    with pytest.raises(escrow_v3.EscrowV3NotConfigured, match="ESCROW_V3_CONTRACT"):
        escrow_v3.v3_contract()
