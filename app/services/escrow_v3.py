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
import threading
from dataclasses import dataclass
from typing import Any, Literal

from stellar_sdk import Address, Keypair, TransactionBuilder, scval
from stellar_sdk import xdr as stellar_xdr
from stellar_sdk.fee_bump_transaction_envelope import FeeBumpTransactionEnvelope

from ..config import settings
from ..stellar import channels
from ..stellar import client as sc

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


HoldState = Literal["held", "disputed", "released", "resolved"]

# `HoldState` is `#[repr(u32)]`: a plain u32 on the wire, never a vector of the
# variant name. A number this build does not know is refused, never guessed.
_HOLD_STATES: dict[int, HoldState] = {0: "held", 1: "disputed", 2: "released", 3: "resolved"}

# The states a hold can still leave: the sweeper loads these at boot.
OPEN_HOLD_STATES: tuple[HoldState, ...] = ("held", "disputed")


class EscrowV3NotConfigured(RuntimeError):
    """A v3 auth id reached a deployment with no `ESCROW_V3_CONTRACT`."""


class ArbiterNotConfigured(sc.NotSubmittedError):
    """`resolve` was asked for with no usable `ARBITER_SIGNING_KEY`. Nothing was built."""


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


# ── reads ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Hold:
    """`hold(hold_id)` as v3 returns it, plus the id and escrow it was read by.

    The contract's struct has no `hold_id` field; the caller supplies it.
    Amounts are stroops, times are ledger seconds.
    """

    escrow: str
    hold_id: bytes
    auth_id: bytes
    job_id: bytes
    index: int
    agent_id: str
    owner: str
    payer: str
    amount: int
    release_after: int
    settled_at: int
    state: HoldState
    refunded: int

    @property
    def paid(self) -> int:
        """What the operator was paid once the hold is Resolved: amount less the refund."""
        return self.amount - self.refunded


@dataclass(frozen=True)
class V3Authorization:
    """`authorization(auth_id)` as v3 returns it (`AuthorizationV3`)."""

    payer: str
    label: str
    max_amount: int
    spent: int
    expires_at: int
    revoked: bool
    settled: bool
    holds: int


@dataclass(frozen=True)
class Roles:
    """The four role views of one v3 instance, read once per contract id."""

    version: int
    token: str
    settler: str
    arbiter: str


def hold_state(value: Any) -> HoldState:
    """The name of a wire `HoldState`. Raises `ValueError` for anything but 0–3."""
    if isinstance(value, bool) or not isinstance(value, int) or value not in _HOLD_STATES:
        raise ValueError(f"unknown hold state {value!r}")
    return _HOLD_STATES[value]


def _read_or_none(contract: str, function: str, args: list[Any]) -> Any:
    """A view read through `simulate_read`; None when the escrow answers NotFound (#2).

    A read is not a write, so #2 here can only be the escrow's own NotFound.
    """
    try:
        return sc.simulate_read(contract, function, args, load_source=False)
    except RuntimeError as e:
        if sc._contract_error_code(str(e).removeprefix("simulate failed: ")) == 2:
            return None
        raise


def _bytes(value: Any, width: int) -> bytes:
    raw = bytes.fromhex(value) if isinstance(value, str) else bytes(value)
    if len(raw) != width:
        raise ValueError(f"expected {width} bytes, got {len(raw)}")
    return raw


def read_hold(contract: str, hold_id: bytes) -> Hold | None:
    """Read one hold. None on NotFound; raises on anything else, a strange shape included. Blocking."""
    record = _read_or_none(contract, "hold", [sc.bytes32(hold_id)])
    if record is None:
        return None
    if not isinstance(record, dict):
        raise RuntimeError(f"hold() returned {type(record).__name__}, not a record")
    try:
        state = hold_state(record["state"])
    except KeyError as e:
        raise RuntimeError(f"hold() record does not have the v3 shape: {e!r}") from e
    try:
        return Hold(
            escrow=contract,
            hold_id=hold_id,
            auth_id=_bytes(record["auth_id"], 32),
            job_id=_bytes(record["job_id"], 16),
            index=int(record["index"]),
            agent_id=str(record["agent_id"]),
            owner=str(record["owner"]),
            payer=str(record["payer"]),
            amount=int(record["amount"]),
            release_after=int(record["release_after"]),
            settled_at=int(record["settled_at"]),
            state=state,
            refunded=int(record["refunded"]),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"hold() record does not have the v3 shape: {e!r}") from e


def read_authorization(contract: str, auth_id: bytes) -> V3Authorization | None:
    """Read one v3 authorization. None on NotFound; raises on a v2-shaped record. Blocking."""
    record = _read_or_none(contract, "authorization", [sc.bytes32(auth_id)])
    if record is None:
        return None
    if not isinstance(record, dict):
        raise RuntimeError(f"authorization() returned {type(record).__name__}, not a record")
    try:
        return V3Authorization(
            payer=str(record["payer"]),
            label=str(record["label"]),
            max_amount=int(record["max_amount"]),
            spent=int(record["spent"]),
            expires_at=int(record["expires_at"]),
            revoked=bool(record["revoked"]),
            settled=bool(record["settled"]),
            holds=int(record["holds"]),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"authorization() record does not have the v3 shape: {e!r}") from e


def holds_of(contract: str, auth_id: bytes) -> list[bytes]:
    """The hold ids one settle wrote, in settle order; empty when the auth is unknown. Blocking."""
    ids = _read_or_none(contract, "holds_of", [sc.bytes32(auth_id)])
    if ids is None:
        return []
    if not isinstance(ids, list):
        raise RuntimeError(f"holds_of() returned {type(ids).__name__}, not a list")
    return [_bytes(i, 32) for i in ids]


# Contract id -> its roles. A deployed contract's version and token never
# change; a role key changes only by an admin transaction, after which a
# restart re-reads it. An unreadable answer is never cached.
_roles: dict[str, Roles] = {}
_roles_lock = threading.Lock()


def cached_roles(contract: str) -> Roles | None:
    """The roles already read for `contract`, or None. Never reads."""
    with _roles_lock:
        return _roles.get(contract)


def read_roles(contract: str) -> Roles:
    """`version`, `token`, `settler` and `arbiter` of one instance, cached per contract. Blocking."""
    cached = cached_roles(contract)
    if cached is not None:
        return cached
    version = sc.simulate_read(contract, "version", [], load_source=False)
    if isinstance(version, bool) or not isinstance(version, int):
        raise RuntimeError(f"version() returned {version!r}, not an integer")
    roles = Roles(
        version=version,
        token=str(sc.simulate_read(contract, "token", [], load_source=False)),
        settler=str(sc.simulate_read(contract, "settler", [], load_source=False)),
        arbiter=str(sc.simulate_read(contract, "arbiter", [], load_source=False)),
    )
    with _roles_lock:
        _roles[contract] = roles
    return roles


def forget_roles() -> None:
    """Drop every cached role read (tests, and the boot probe's retry)."""
    with _roles_lock:
        _roles.clear()


# ── writes (backend-signed, through the channel pool) ──────────────────
# Channel auth is source-account (S2-22): the role key is the invoke
# operation's source and signs the inner envelope, so no auth entry is signed.
# The platform key is the v3 settler, so `settle` names no other signer;
# `release` needs none; `resolve` names the arbiter, which must exist on the
# ledger to be an operation source.


def arbiter_keypair() -> Keypair:
    """The arbiter's keypair from ARBITER_SIGNING_KEY. Raises `ArbiterNotConfigured`, never quoting the key."""
    secret = settings.arbiter_signing_key.strip()
    if not secret:
        raise ArbiterNotConfigured("ARBITER_SIGNING_KEY is empty")
    try:
        words = secret.split()
        if len(words) >= 12:
            return Keypair.from_mnemonic_phrase(" ".join(words))
        return Keypair.from_secret(secret)
    except Exception:
        raise ArbiterNotConfigured("ARBITER_SIGNING_KEY does not parse (value withheld)") from None


async def settle(contract: str, auth_id: bytes, job_id: bytes, payouts: list[sc.Payout]) -> dict[str, Any]:
    """`settle(settler, auth_id, job_id, payouts)`: one hold per payout, the rest back to the payer.

    An empty `payouts` is a full return. Returns `channels.invoke`'s answer;
    its `result` is the hold ids in payout order (`sc.hold_ids`).
    """
    if len(auth_id) != 32:
        raise ValueError(f"a v3 auth id is 32 bytes, not {len(auth_id)}")
    if len(job_id) != 16:
        raise ValueError(f"a job id is 16 bytes, not {len(job_id)}")
    args = [sc.addr(sc.signer_public_key()), sc.bytes32(auth_id), sc.bytes16(job_id), sc.payouts_vec(payouts)]
    return await channels.invoke(contract, "settle", args)


async def release(contract: str, hold_id: bytes) -> dict[str, Any]:
    """`release(hold_id)`: permissionless, pays the whole hold to its owner once the window has closed."""
    return await channels.invoke(contract, "release", [sc.bytes32(hold_id)])


async def resolve(contract: str, hold_id: bytes, refund_bps: int, reason_hash: bytes) -> dict[str, Any]:
    """`resolve(arbiter, hold_id, refund_bps, reason_hash)`, signed by the arbiter key.

    Its `result` is `(refund, paid)`. A `refund_bps` of 0 rejects the dispute.
    """
    if not 0 <= refund_bps <= 10_000:
        raise ValueError(f"refund_bps must be 0..10000, not {refund_bps}")
    arbiter = arbiter_keypair()
    args = [sc.addr(arbiter.public_key), sc.bytes32(hold_id), sc.u32(refund_bps), sc.bytes32(reason_hash)]
    return await channels.invoke(contract, "resolve", args, auth_signer=arbiter)


def build_open_dispute_xdr(contract: str, payer: str, hold_id: bytes, reason_hash: bytes) -> str:
    """The buyer's unsigned, prepared `open_dispute(payer, hold_id, reason_hash)`, sourced from the payer. Blocking."""
    args = [sc.addr(payer), sc.bytes32(hold_id), sc.bytes32(reason_hash)]
    return sc.build_invoke_xdr(contract, "open_dispute", args, source=payer)


# ── a signed envelope's one contract call ──────────────────────────────


@dataclass(frozen=True)
class Invocation:
    """The single contract call of a signed envelope: what it asked the chain to do.

    `args` are JSON-safe natives (addresses as G…/C… strings, bytes as hex);
    `source` is the operation's source, or the envelope's when it names none —
    the account whose source-account credentials authorized the call.
    """

    contract: str
    function: str
    args: list[Any]
    source: str


def decode_invocation(envelope_xdr: str) -> Invocation | None:
    """The single InvokeContract operation of a plain signed envelope, or None for any other shape.

    A fee bump, two operations, a non-invoke operation or undecodable input is
    None: the submit hooks act on one contract call a buyer signed, and on
    nothing they would have to guess at. Never raises.
    """
    try:
        envelope = TransactionBuilder.from_xdr(envelope_xdr, sc.network_passphrase())
        if isinstance(envelope, FeeBumpTransactionEnvelope):
            return None
        tx = envelope.transaction
        if len(tx.operations) != 1:
            return None
        op = tx.operations[0]
        host_function = getattr(op, "host_function", None)
        if (
            host_function is None
            or host_function.type != stellar_xdr.HostFunctionType.HOST_FUNCTION_TYPE_INVOKE_CONTRACT
        ):
            return None
        call = host_function.invoke_contract
        source = op.source.account_id if op.source is not None else tx.source.account_id
        return Invocation(
            contract=Address.from_xdr_sc_address(call.contract_address).address,
            function=call.function_name.sc_symbol.decode(),
            args=[sc._to_jsonable(scval.to_native(arg)) for arg in call.args],
            source=source,
        )
    except Exception:
        return None
