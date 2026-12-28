"""PaymentEscrow v3: ids, reads and writes (S2-30, ADR 0020).

v3 holds each paid step's payout for a dispute window instead of paying the
operator at settle. Its interface is frozen in the contracts repo's
docs/escrow-v3-interface.md (SC #10); this module is the backend's side of it.

Which escrow a run uses is decided by the width of its auth id, never by a
stored field: 16 bytes (32 hex) is v2, 32 bytes (64 hex) is v3. The id is in
every execute, reclaim and settle path already, survives restarts and cannot
drift from the chain.

Outcomes of v3 writes are read back from chain state, never from a contract
error number: the SAC's #11 and #13 collide with WindowClosed and BadState, and
the registry's #2 with NotFound (the SC #10 ruling). `V3_ERRORS` exists for log
labels only.
"""

from __future__ import annotations

import hashlib

from stellar_sdk import scval

from ..config import settings

# An auth id's hex width on v3: 32 bytes.
V3_AUTH_HEX = 64

# The escrow's `Error` enum (CANON numbering, OD-D1). Labels for log lines and
# `last_error` only: a number from a write is never read as its outcome.
V3_ERRORS: dict[int, str] = {
    1: "unauthorized",
    2: "not_found",
    3: "already_exists",
    4: "bad_amount",
    5: "insufficient",
    6: "revoked",
    7: "replay",
    8: "expired",
    9: "locked",
    10: "bad_payouts",
    11: "window_closed",
    12: "window_open",
    13: "bad_state",
    14: "bad_bps",
}


class EscrowV3NotConfigured(RuntimeError):
    """A v3 auth id reached a deployment with no `ESCROW_V3_CONTRACT`."""


def is_v3_auth(auth_id_hex: str) -> bool:
    """True when `auth_id_hex` is a v3 id: 64 hex characters. Width is the version."""
    return len(auth_id_hex) == V3_AUTH_HEX


def v3_contract() -> str:
    """The v3 escrow this deployment settles on: the instance for its own asset."""
    contract = settings.escrow_v3_contract.strip()
    if not contract:
        raise EscrowV3NotConfigured("ESCROW_V3_CONTRACT is unset")
    return contract


def auth_id_for(payer: str, client_nonce: bytes) -> bytes:
    """`auth_id` as the contract derives it: sha256(ScVal::Address(payer) XDR ‖ client_nonce).

    The ScVal-wrapped address, not the bare ScAddress: the golden vector in the
    interface doc pins the 44-byte preimage.
    """
    if len(client_nonce) != 16:
        raise ValueError(f"client_nonce must be 16 bytes, not {len(client_nonce)}")
    return hashlib.sha256(scval.to_address(payer).to_xdr_bytes() + client_nonce).digest()


def hold_id_for(auth_id: bytes, index: int) -> bytes:
    """`hold_id` as the contract derives it: sha256(auth_id ‖ index as a big-endian u32)."""
    if len(auth_id) != 32:
        raise ValueError(f"a v3 auth id is 32 bytes, not {len(auth_id)}")
    if not 0 <= index < 2**32:
        raise ValueError(f"a hold index is a u32, not {index}")
    return hashlib.sha256(auth_id + index.to_bytes(4, "big")).digest()
