"""The Stellar RPC getEvents ingester: our own copy of the escrow and ledger events (S2-12).

Selection needs signals that come "only from dispatch records and escrow
receipts, never from what an agent declares" (SOW §7.1), and the RPC keeps
events for about seven days (120,960 ledgers). This module copies every event
of the contracts we watch into `chain_events`, so settled jobs, disputes and
receipts outlive that window.

This part decodes. An RPC event arrives as base64 XDR; a row is plain JSON:
bytes as lowercase hex, addresses as strkeys, integers exact (i128 amounts
included: JSONB numbers and Python ints are both arbitrary precision, and
nothing here ever passes one through a float). The RPC event id is kept
verbatim as the row's identity: `UNIQUE(contract, event_id)` (R-14), because
two payouts to one agent in one settle share their contract, transaction,
topic and ledger, and only the id tells them apart.

Each row carries its contract's KIND, taken from the setting that named the
contract rather than from the event: the ledger's ("v3","disputed",agent) and
the escrow's share their topics (R-15), and a contract id that is later
rotated keeps the kind its rows were stored under.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from stellar_sdk import Address, scval
from stellar_sdk.soroban_rpc import EventInfo

from ..config import settings

logger = logging.getLogger(__name__)

ContractKind = Literal["escrow_v2", "ledger_v2", "escrow_v3", "escrow_v3_usdc", "ledger_v3"]

# Setting → kind, in the order a contract id set twice keeps its first kind
# (the settings refuse that at boot; this is the backstop for a patched one).
_WATCHED_SETTINGS: tuple[tuple[str, ContractKind], ...] = (
    ("stellar_payment_escrow", "escrow_v2"),
    ("stellar_reputation_ledger", "ledger_v2"),
    ("escrow_v3_contract", "escrow_v3"),
    ("escrow_v3_usdc_contract", "escrow_v3_usdc"),
    ("reputation_ledger_v3", "ledger_v3"),
)

# The events that name an agent, per kind: where in the topic its id sits and
# which event names carry one. v2 topics are (name, subject); v3 topics are
# ("v3", name, subject). An `authd` subject is a plan's label, not an agent.
_AGENT_EVENTS: dict[ContractKind, tuple[int, frozenset[str]]] = {
    "escrow_v2": (1, frozenset({"charged"})),
    "ledger_v2": (1, frozenset({"rated"})),
    "escrow_v3": (2, frozenset({"held", "disputed", "resolved", "released"})),
    "escrow_v3_usdc": (2, frozenset({"held", "disputed", "resolved", "released"})),
    "ledger_v3": (2, frozenset({"rated", "disputed"})),
}

# Postgres refuses U+0000 in TEXT and JSONB. One such string from a stranger
# (`authorize` is permissionless) would fail every insert of its page, so it
# is replaced rather than stored or skipped.
_NUL = "\x00"
_REPLACEMENT = "�"


@dataclass(frozen=True)
class Watched:
    """One contract the ingester follows, and the kind its rows are stored under."""

    contract: str
    kind: ContractKind


@dataclass(frozen=True)
class ChainEventRow:
    """One decoded event, as `chain_events` stores it."""

    contract: str
    kind: ContractKind
    event_id: str
    ledger: int
    tx_hash: str
    topic: tuple[str, ...]
    data: Any
    at: float  # the ledger's close time, epoch seconds
    agent_id: str | None

    @property
    def name(self) -> str:
        """The event's name: the first topic of a v2 event, the second of a v3 one."""
        if len(self.topic) > 1 and self.topic[0] == "v3":
            return self.topic[1]
        return self.topic[0] if self.topic else ""


def watched_contracts() -> tuple[Watched, ...]:
    """Every configured contract, once each, in setting order; unset ids are skipped.

    v2 is today's STELLAR_PAYMENT_ESCROW and STELLAR_REPUTATION_LEDGER; the v3
    ids join when S2-21 and S2-32 set them, each with its own cursor.
    """
    seen: set[str] = set()
    watched: list[Watched] = []
    for name, kind in _WATCHED_SETTINGS:
        contract = str(getattr(settings, name, "") or "").strip()
        if contract and contract not in seen:
            seen.add(contract)
            watched.append(Watched(contract, kind))
    return tuple(watched)


# (contract, reason) pairs already warned about: an event that cannot be
# decoded is said once per contract and reason, not once per page re-read.
_warned: set[tuple[str, str]] = set()


def reset() -> None:
    """Forget what this process has warned about (tests)."""
    _warned.clear()


def _warn_once(contract: str, reason: str, detail: str) -> None:
    if (contract, reason) in _warned:
        logger.debug("chain ingest: %s skipped again (%s): %s", contract, reason, detail)
        return
    _warned.add((contract, reason))
    logger.warning("chain ingest: skipped an event of %s (%s): %s — said once per contract", contract, reason, detail)


def decode_event(watched: Watched, event: EventInfo) -> ChainEventRow | None:
    """The row for `event`, or None (warned once per contract and reason) when it cannot be one.

    Skipped: an event of another contract than the one watched, a transaction
    hash that is not 32 bytes of hex (`settlement_svc._tx_hash`'s rule), XDR
    that does not decode, and a topic that is not all text.
    """
    if event.contract_id != watched.contract:
        _warn_once(watched.contract, "contract", f"event {event.id} came from {event.contract_id}")
        return None
    tx_hash = _hex32(event.transaction_hash)
    if tx_hash is None:
        _warn_once(watched.contract, "tx_hash", f"event {event.id} has no transaction hash")
        return None
    try:
        topic = tuple(_jsonable(scval.to_native(t)) for t in event.topic)
        data = _jsonable(scval.to_native(event.value))
    except Exception as e:  # malformed XDR raises from deep inside the SDK, as several types
        _warn_once(watched.contract, "xdr", f"event {event.id}: {type(e).__name__}")
        return None
    if not topic or not all(isinstance(t, str) for t in topic):
        _warn_once(watched.contract, "topic", f"event {event.id} has a topic that is not text")
        return None
    return ChainEventRow(
        contract=watched.contract,
        kind=watched.kind,
        event_id=event.id,
        ledger=event.ledger,
        tx_hash=tx_hash,
        topic=topic,
        data=data,
        at=event.ledger_close_at.timestamp(),
        agent_id=_agent_named(watched.kind, topic),
    )


def _agent_named(kind: ContractKind, topic: tuple[str, ...]) -> str | None:
    """The agent id an event names, where its kind and name say it names one."""
    index, names = _AGENT_EVENTS[kind]
    if len(topic) <= index:
        return None
    name = topic[1] if index == 2 else topic[0]
    if index == 2 and topic[0] != "v3":
        return None
    return topic[index] if name in names else None


def _hex32(value: str) -> str | None:
    """`value` as lowercase hex when it is exactly 32 bytes of hex, else None."""
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        return None
    return raw.hex() if len(raw) == 32 else None


def _jsonable(value: Any) -> Any:
    """A decoded SCVal as plain JSON: bytes → lowercase hex, Address → strkey,
    int/bool/None as they are, list → list, map → {str(key): value}, and any
    type the SDK leaves undecoded → its base64 XDR. Strings lose any NUL."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return value.replace(_NUL, _REPLACEMENT)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, Address):
        return value.address
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(_jsonable(k)): _jsonable(v) for k, v in value.items()}
    to_xdr = getattr(value, "to_xdr", None)
    return str(to_xdr()) if callable(to_xdr) else str(value).replace(_NUL, _REPLACEMENT)
