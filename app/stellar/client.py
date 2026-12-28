"""
Thin wrapper around stellar-sdk for talking to the four Orizon contracts.

Design: everything reads via Soroban RPC (no signing). For *writes* we expose
two helpers:

  - `build_invoke_xdr(...)` → returns an unsigned base64 XDR that the frontend
    hands to Freighter for the user to sign. The user's wallet is the payer.

  - `invoke_with_server_key(...)` → signs with the backend's STELLAR_SIGNING_KEY
    (the `settler` / `sealer` / `scorer` role). Used for charge / seal / rate.

All amounts are i128 with Stellar's 7-decimal convention (0.012 USDC → 120000).
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from pydantic import Field
from stellar_sdk import (
    Account,
    Address,
    Durability,
    Keypair,
    MuxedAccount,
    Network,
    SorobanServer,
    StrKey,
    TransactionBuilder,
    scval,
)
from stellar_sdk import xdr as stellar_xdr
from stellar_sdk.base_soroban_server import _generate_unique_request_id
from stellar_sdk.client.requests_client import RequestsClient
from stellar_sdk.exceptions import PrepareTransactionException
from stellar_sdk.soroban_rpc import (
    EventFilter,
    EventInfo,
    GetEventsRequest,
    GetEventsResponse,
    GetHealthResponse,
    GetLedgerEntriesResponse,
    GetTransactionStatus,
    PaginationOptions,
    Request,
    SendTransactionStatus,
)
from stellar_sdk.xdr import SCVal, SCValType

from ..config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContractIds:
    agent_registry: str
    reputation_ledger: str
    payment_escrow: str
    attestation_registry: str
    asset_sac: str


@lru_cache(maxsize=1)
def contract_ids() -> ContractIds:
    return ContractIds(
        agent_registry=settings.stellar_agent_registry,
        reputation_ledger=settings.stellar_reputation_ledger,
        payment_escrow=settings.stellar_payment_escrow,
        attestation_registry=settings.stellar_attestation_registry,
        asset_sac=settings.stellar_asset_sac,
    )


@lru_cache(maxsize=1)
def network_passphrase() -> str:
    return settings.stellar_network_passphrase or Network.TESTNET_NETWORK_PASSPHRASE


def explorer_network() -> str:
    """stellar.expert network segment for the network this process SIGNS for.

    From the passphrase (`Settings.is_mainnet`), never from STELLAR_NETWORK
    (D-074): the label is a name somebody typed, and it used to send `pubnet`
    to a `/explorer/pubnet/` page that does not exist and a `testnet` label
    over the mainnet passphrase to the testnet explorer for a real transfer.
    Stellar Expert says `public` where this config says `mainnet`; anything
    that is not the mainnet passphrase is testnet here.
    """
    return "public" if settings.is_mainnet() else "testnet"


# ── observability ───────────────────────────────────────────────────────
# Every Soroban round-trip is timed and emitted in the same shape as
# `app/pdax/observability.py` — operation, target, latency, outcome — so a
# "the app is slow" report resolves to a specific call instead of a shrug.
#
# LEVEL POLICY (deliberately asymmetric between the traffic classes):
#
#   reads    A dashboard metrics poll fans out up to twelve `simulate_read`
#            calls at once, each of which is TWO sequential RPC hops, so an
#            INFO line per success would bury every other record. Successes
#            therefore log at DEBUG (off in production, one env var away when
#            you need them) and are already aggregated: one line per read
#            carrying both hops' timings, not one per hop.
#            A read over SLOW_READ_MS logs at WARNING — that is the signal
#            that the rate-limited SDF public RPC (see render.yaml) is
#            throttling us, and it is the precursor to the bounded 8-thread
#            executor in app/main.py saturating and stalling unrelated
#            routes. Rare by construction, so a line each is affordable.
#            Failures log at ERROR: every one of them is a 4xx/5xx a user saw.
#
#   submits  Rare, on the money path, and each one moves value on-chain, so
#            successes are worth an INFO line (`notable=True`). Slow/failed
#            submits follow the same WARNING/ERROR rule against the larger
#            SLOW_SUBMIT_MS budget.
#
#   polls    Duration is dominated by ledger close time (~5s), not by RPC
#            health, so they get their own much larger threshold: warning at
#            SLOW_POLL_MS means "this transaction is taking abnormally long
#            to confirm", not "the RPC is slow".
#
# Module-level constants, not settings: these are diagnostic thresholds tuned
# to the timeout profiles in `_server()`, not per-deployment knobs.
SLOW_READ_MS = 1_500.0
SLOW_SUBMIT_MS = 5_000.0
SLOW_POLL_MS = 20_000.0


def _ms_since(started: float) -> float:
    return (time.monotonic() - started) * 1000.0


def _short(value: str) -> str:
    """Abbreviate a 56-char Stellar id/address to something greppable."""
    return f"{value[:6]}…{value[-4:]}" if len(value) > 14 else value


def _contract_label(contract_id: str) -> str:
    """Friendly name for one of our four contracts; abbreviated id otherwise."""
    try:
        ids = contract_ids()
    except Exception:  # config not loaded (shouldn't happen) — don't break logging
        return _short(contract_id)
    for name, value in vars(ids).items():
        if value == contract_id:
            return name
    return _short(contract_id)


def _log_rpc(
    op: str,
    target: str,
    latency_ms: float,
    span: dict[str, Any],
    *,
    slow_ms: float,
    notable: bool = False,
    error: str | None = None,
) -> None:
    """Emit exactly one structured line for a Soroban RPC interaction."""
    detail = " ".join(f"{k}={v}" for k, v in span.items())
    tail = f" · {detail}" if detail else ""
    if error is not None:
        logger.error("[stellar.rpc] %s %s failed in %.0fms%s: %s", op, target, latency_ms, tail, error)
    elif latency_ms >= slow_ms:
        logger.warning("[stellar.rpc] %s %s slow: %.0fms%s", op, target, latency_ms, tail)
    else:
        logger.log(
            logging.INFO if notable else logging.DEBUG,
            "[stellar.rpc] %s %s ok in %.0fms%s",
            op,
            target,
            latency_ms,
            tail,
        )


@contextmanager
def _rpc_span(op: str, target: str, *, slow_ms: float, notable: bool = False) -> Iterator[dict[str, Any]]:
    """Time one RPC interaction and log its outcome, exactly once, either way.

    Yields a mutable dict the body annotates (`stage=`, `tx=`, per-hop
    timings); its items are appended to the line as `k=v` pairs, so a failure
    says how far the call got before it died.
    """
    span: dict[str, Any] = {}
    started = time.monotonic()
    try:
        yield span
    except Exception as e:
        _log_rpc(op, target, _ms_since(started), span, slow_ms=slow_ms, error=f"{type(e).__name__}: {e}")
        raise
    _log_rpc(op, target, _ms_since(started), span, slow_ms=slow_ms, notable=notable)


_thread_local = threading.local()


def _server(*, submit: bool = False) -> SorobanServer:
    """Return this thread's cached SorobanServer for the given traffic class.

    stellar-sdk 13.x's SorobanServer defaults to RequestsClient, which holds a
    requests.Session — and requests does not guarantee Session thread safety
    (response cookie-jar updates are unsynchronized). Sharing one instance
    across worker threads is therefore unsafe, so we cache one per thread:
    asyncio.to_thread reuses a small executor pool, so each thread still keeps
    its TCP+TLS connections alive across calls.

    Two timeout profiles (the SDK default — post_timeout 33s × 3 retries
    ≈ 99s worst case — can pin asyncio.to_thread workers for minutes):

      - read (default): simulate/load_account view calls sit on the hot
        request path, often twelve-wide behind a ~2.5s caller deadline. Cap
        hard at 5s with no retry so a misbehaving RPC fails fast instead of
        holding a worker thread ~60s.
      - submit: transaction submission is rarer and worth patience — 15s cap
        with a single retry.
    """
    attr = "submit_server" if submit else "read_server"
    server = getattr(_thread_local, attr, None)
    if server is None:
        client = (
            RequestsClient(request_timeout=8, post_timeout=15, num_retries=1)
            if submit
            else RequestsClient(request_timeout=5, post_timeout=5, num_retries=0)
        )
        server = SorobanServer(settings.stellar_rpc_url, client=client)
        setattr(_thread_local, attr, server)
    return server


# ── reads ──────────────────────────────────────────────────────────────
class _LenientEventInfo(EventInfo):
    """stellar-sdk's `EventInfo` without the success flag that RPC 30 dropped.

    stellar-sdk 13.2.1 declares `inSuccessfulContractCall` required. Testnet
    RPC 30.0.1 no longer sends it, so the SDK's own `get_events` fails
    validation on every page that holds an event. Only that field changes
    here: absent means unknown (None), never a guessed True. Every other field,
    `txHash` included, is inherited unchanged and stays as required as the SDK
    makes it.
    """

    in_successful_contract_call: bool | None = Field(  # type: ignore[assignment]
        default=None, alias="inSuccessfulContractCall"
    )


class _LenientGetEventsResponse(GetEventsResponse):
    """`GetEventsResponse` whose events parse as `_LenientEventInfo`."""

    events: list[_LenientEventInfo] = Field(alias="events")  # type: ignore[assignment]


def get_events_page(
    *,
    start_ledger: int | None = None,
    end_ledger: int | None = None,
    filters: Sequence[EventFilter] | None = None,
    cursor: str | None = None,
    limit: int | None = None,
) -> GetEventsResponse:
    """One getEvents page: `SorobanServer.get_events`, minus the removed flag.

    Takes the same arguments and sends the same JSON-RPC request through this
    thread's read server (`_server()`: 5 s, no retry, the SDK's User-Agent), so
    timeouts, transport errors and `SorobanRpcErrorResponse` behave exactly as
    they do for `get_events`. Only the response model differs
    (`_LenientGetEventsResponse`). An empty page reads identically either way.

    Every getEvents read goes through here; the SDK's own `get_events` fails on
    every page a node running RPC 30 or later returns with an event in it.
    """
    request = Request[GetEventsRequest](
        id=_generate_unique_request_id(),
        method="getEvents",
        params=GetEventsRequest(
            startLedger=start_ledger,
            endLedger=end_ledger,
            filters=filters,
            pagination=PaginationOptions(cursor=cursor, limit=limit),
        ),
    )
    return _server()._post(request, _LenientGetEventsResponse)


def get_health() -> GetHealthResponse:
    """The node's `getHealth`: its status and the ledger range it can serve.

    The chain ingester's clamp reads `oldestLedger` and `latestLedger` here
    rather than from `getLatestLedger`, which on RPC 30 carries the whole
    ledger header and metadata XDR: about 600 KB per call for one integer,
    where this answer is about 200 B. Same thread-local read server as every
    other read (5 s, no retry), so a slow node fails fast.
    """
    return _server().get_health()


def simulate_read(
    contract_id: str,
    function_name: str,
    args: list[Any] | None = None,
    source: str | None = None,
    *,
    load_source: bool = True,
) -> Any:
    """
    Simulate a view-style call — no signature, no fees, no state change.

    `args` must be stellar_sdk.scval values (built via `scval.to_*`).

    `load_source=False` skips the `load_account` round trip and builds the
    envelope from the source at sequence 0. simulateTransaction never checks
    the envelope's sequence number or the source's existence for a read — it
    only executes the invocation against current ledger state — so for a pure
    view call that hop is a whole RPC round trip spent learning a number the
    simulation ignores. Proven read-only on testnet (ReputationLedger.rep_state
    for five agents, 2026-09-27): the admin at its loaded sequence, the admin
    at sequence 0 and a freshly generated, never-funded account at sequence 0
    returned byte-identical state, and the skipped hop cost 0.28–0.82 s. Opt-in
    rather than the default, because it is only sound for a call whose result
    is read and thrown away — never for an envelope that is signed and sent.
    """
    server = _server()
    src_addr = source or settings.stellar_admin_address
    if not src_addr:
        raise RuntimeError("no source address; set STELLAR_ADMIN_ADDRESS")

    # One span for the whole read, annotated with the per-hop split: this call
    # is two sequential blocking round-trips, and when it goes slow the split
    # is what says whether the RPC is throttling us on load_account or on
    # simulate_transaction.
    with _rpc_span("read", f"{_contract_label(contract_id)}.{function_name}", slow_ms=SLOW_READ_MS) as span:
        span["src"] = _short(src_addr)
        if load_source:
            span["stage"] = "load_account"
            hop = time.monotonic()
            account = server.load_account(src_addr)
            span["load_ms"] = f"{_ms_since(hop):.0f}"
        else:
            account = Account(src_addr, 0)

        tx = (
            TransactionBuilder(
                source_account=account,
                network_passphrase=network_passphrase(),
                base_fee=100,
            )
            .append_invoke_contract_function_op(
                contract_id=contract_id,
                function_name=function_name,
                parameters=args or [],
            )
            .set_timeout(30)
            .build()
        )
        span["stage"] = "simulate"
        hop = time.monotonic()
        sim = server.simulate_transaction(tx)
        span["sim_ms"] = f"{_ms_since(hop):.0f}"
        if sim.error:
            raise RuntimeError(f"simulate failed: {sim.error}")
        span["stage"] = "ok"
    # Latest successful result is in `results[0].xdr` (base64). For convenience,
    # decode with scval helpers at the call site.
    if not sim.results:
        return None
    return _to_jsonable(scval.to_native(sim.results[0].xdr))


def _to_jsonable(value: Any) -> Any:
    """Recursively convert scval natives to JSON-safe values.

    `scval.to_native` yields stellar_sdk `Address` objects and raw `bytes`
    (BytesN fields) — neither survives FastAPI's JSON encoding, which happens
    outside router try/except blocks and so used to surface as a bare 500.
    """
    if isinstance(value, Address):
        return value.address
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    return value


# `DataKey::Scorer` as ReputationLedger writes it into instance storage: a
# `#[contracttype]` unit variant encodes as a one-element vec holding the
# variant's name as a symbol (contract/reputation-ledger/src/lib.rs).
_SCORER_STORAGE_KEY = scval.to_vec([scval.to_symbol("Scorer")])


def _instance_storage_address(entry_xdr: str, key: SCVal) -> str | None:
    """The address stored under `key` in a contract-instance ledger entry.

    `entry_xdr` is the base64 `LedgerEntryData` that getLedgerEntries returns
    for a contract's instance key. None when the instance's storage holds no
    such key — a definite answer, read off the chain. Anything that is not a
    contract instance, or a value under `key` that is not an address, raises
    ValueError instead: an entry this cannot decode must never read as "no
    value stored".
    """
    from stellar_sdk import xdr as _xdr

    data = _xdr.LedgerEntryData.from_xdr(entry_xdr)
    contract_data = data.contract_data
    if contract_data is None or contract_data.val.instance is None:
        raise ValueError("ledger entry is not a contract instance")
    storage = contract_data.val.instance.storage
    for item in storage.sc_map if storage is not None else []:
        if item.key == key:
            return scval.from_address(item.val).address
    return None


def ledger_scorer(ledger_id: str) -> str | None:
    """The address ReputationLedger `ledger_id` stores as its Scorer.

    `submit` accepts a rating only from that address, and the contract has no
    view that returns it, so it is read straight off the contract's instance
    ledger entry: one getLedgerEntries round trip on the read profile (5 s, no
    retry) — no source account, no simulation, nothing signed.

    None means the chain answered and holds no Scorer: no contract instance
    lives at `ledger_id` on this network, or its storage has no Scorer key.
    Anything else raises — an RPC failure, or an entry that does not decode —
    because "could not read" must never be mistaken for "read, and absent".
    """
    server = _server()
    with _rpc_span("read", f"{_contract_label(ledger_id)}.Scorer", slow_ms=SLOW_READ_MS) as span:
        span["stage"] = "get_ledger_entries"
        entry = server.get_contract_data(
            ledger_id,
            SCVal(SCValType.SCV_LEDGER_KEY_CONTRACT_INSTANCE),
            Durability.PERSISTENT,
        )
        span["stage"] = "decode"
        scorer = None if entry is None else _instance_storage_address(entry.xdr, _SCORER_STORAGE_KEY)
        span["stage"] = "ok"
    return scorer


# getLedgerEntries answers at most this many keys per request (stellar-rpc's cap).
LEDGER_ENTRIES_PER_REQUEST = 200


def _agent_record_key(registry_id: str, agent_id: str) -> stellar_xdr.LedgerKey:
    """`DataKey::Agent(id)` in AgentRegistry's persistent storage. A
    `#[contracttype]` tuple variant encodes as a vec of the variant's name and
    its field (contract/agent-registry/src/lib.rs)."""
    return stellar_xdr.LedgerKey(
        type=stellar_xdr.LedgerEntryType.CONTRACT_DATA,
        contract_data=stellar_xdr.LedgerKeyContractData(
            contract=Address(registry_id).to_xdr_sc_address(),
            key=scval.to_vec([scval.to_symbol("Agent"), scval.to_symbol(agent_id)]),
            durability=stellar_xdr.ContractDataDurability.PERSISTENT,
        ),
    )


def _agent_record(entry_xdr: str, wanted: set[str]) -> tuple[str, dict[str, Any]] | None:
    """(id, record) from one ledger entry, or None when it is not the stored
    record of an id in `wanted` — which the caller then reads with `get`."""
    data = stellar_xdr.LedgerEntryData.from_xdr(entry_xdr).contract_data
    if data is None:
        return None
    key = scval.to_native(data.key)
    if not isinstance(key, list) or len(key) != 2 or key[0] != "Agent" or key[1] not in wanted:
        return None
    record = _to_jsonable(scval.to_native(data.val))
    if not isinstance(record, dict) or record.get("id") != key[1]:
        return None
    return key[1], record


def _agent_entries(
    server: SorobanServer, label: str, keys: list[stellar_xdr.LedgerKey]
) -> GetLedgerEntriesResponse | None:
    """One getLedgerEntries for `keys`, asked at most twice; None when both attempts failed.

    Asked twice: the read profile does not retry, and a batch that is
    dropped once would otherwise send 200 ids down the slow path.
    """
    for attempt in (1, 2):
        try:
            with _rpc_span("read", label, slow_ms=SLOW_READ_MS) as span:
                span["keys"] = len(keys)
                span["attempt"] = attempt
                span["stage"] = "get_ledger_entries"
                response = server.get_ledger_entries(keys)
                span["entries"] = len(response.entries or [])
                span["stage"] = "ok"
            return response
        except Exception:
            continue  # logged by the span
    return None


def _agent_records_in(response: GetLedgerEntriesResponse, wanted: set[str]) -> dict[str, dict[str, Any]]:
    """Every record in one getLedgerEntries answer that vouches for an id in `wanted`.

    An entry that will not decode is logged and skipped; it costs only itself.
    """
    records: dict[str, dict[str, Any]] = {}
    for entry in response.entries or []:
        try:
            decoded = _agent_record(entry.xdr, wanted)
        except Exception as e:
            logger.warning("[stellar.rpc] undecodable agent record entry: %s: %s", type(e).__name__, e)
            continue
        if decoded is not None:
            records[decoded[0]] = decoded[1]
    return records


def read_agent_records(registry_id: str, agent_ids: list[str]) -> dict[str, dict[str, Any]]:
    """AgentRegistry records for `agent_ids`, read straight from its storage. Blocking.

    What `get(id)` returns, without simulating it: `get` is a plain read of
    `DataKey::Agent(id)`, so the stored entry IS its answer — and reading
    entries costs one getLedgerEntries round trip per 200 ids, where a
    simulated `get` costs two per id (the source account, then the
    simulation). On a registry of 1,000 agents that is 5 requests instead of
    2,000, which is what took the mirror's first pass ~29 minutes.

    Each record is decoded into exactly the shape `simulate_read` gives `get`.
    An id is ABSENT from the result whenever this cannot vouch for it: no
    entry (never registered, or archived out of the live state), an entry that
    is not that id's record, or a request that failed (logged, like every
    read). Absent never means "not registered" — a caller reads those ids
    with `get`, which says so authoritatively.
    """
    wanted = set(agent_ids)
    records: dict[str, dict[str, Any]] = {}
    if not agent_ids:
        return records
    try:
        server = _server()
    except Exception as e:
        logger.warning("[stellar.rpc] agent records unreadable: %s: %s", type(e).__name__, e)
        return records
    label = f"{_contract_label(registry_id)}.records"
    for start in range(0, len(agent_ids), LEDGER_ENTRIES_PER_REQUEST):
        chunk = agent_ids[start : start + LEDGER_ENTRIES_PER_REQUEST]
        keys = [_agent_record_key(registry_id, i) for i in chunk]
        response = _agent_entries(server, label, keys)
        if response is None:
            continue  # these ids fall back to `get`
        records.update(_agent_records_in(response, wanted))
    return records


@lru_cache(maxsize=1)
def _signer_keypair() -> Keypair:
    """
    Build a Keypair from STELLAR_SIGNING_KEY, accepting either:
      - an S… secret key (56 chars), OR
      - a 12/24-word BIP-39 mnemonic seed phrase (words separated by spaces).

    Memoized: the signing key is immutable at runtime, so we derive once.
    (lru_cache does not cache exceptions, so an unset key keeps raising.)
    A key that will not parse is a `NotSubmittedError`: nothing can be signed,
    so nothing was sent.
    """
    secret = settings.stellar_signing_key or ""
    secret = secret.strip()
    if not secret:
        raise NotSubmittedError("STELLAR_SIGNING_KEY is empty")

    words = secret.split()
    if len(words) >= 12:
        try:
            return Keypair.from_mnemonic_phrase(" ".join(words))
        except Exception as e:
            raise NotSubmittedError(f"STELLAR_SIGNING_KEY looks like a mnemonic but is invalid: {e}") from e
    try:
        return Keypair.from_secret(secret)
    except Exception as e:
        raise NotSubmittedError(f"STELLAR_SIGNING_KEY must be an S… secret or a 12/24-word mnemonic ({e})") from e


def signer_public_key() -> str:
    """Public key (G…) of the backend signing keypair, from the cached Keypair."""
    return _signer_keypair().public_key


# ── writes (backend-signed) ─────────────────────────────────────────────
# Submit/poll budget: same ~30s total as the old 30 × 1s loop, but the async
# poll waits with mild exponential backoff (1s → 2s → 4s capped).
_POLL_BUDGET_SECONDS = 30.0
_POLL_MAX_DELAY_SECONDS = 4.0

# The head of a simulation error when the invoked contract itself returned
# one of its `#[contracterror]` values: "HostError: Error(Contract, #7)",
# followed by the diagnostic event log. Anchored to the head on purpose — the
# event log below it can quote other errors, and only the head is the one the
# call failed with.
_CONTRACT_ERROR_HEAD = re.compile(r"\s*HostError: Error\(Contract, #(\d+)\)")


class NotSubmittedError(RuntimeError):
    """A write that failed BEFORE any transaction reached the network.

    Raised where the submit path fails ahead of `sendTransaction` — the signer
    key, the source account, the build, the simulation that prepares it, the
    signature — and where the RPC answers the send by refusing it outright
    (`ERROR`, `TRY_AGAIN_LATER`). Nothing is in flight after one of these, so
    nothing can land later: the cause has to be fixed, and a retry as things
    stand is refused the same way.

    Anything that can fail AFTER the send was attempted is NOT this — a send
    that raised, a poll that lost track — because the transaction may be on
    its way; those stay plain exceptions and a caller must keep treating them
    as "may still land". A `DUPLICATE` answer is no failure at all: the same
    bytes are already pending, and the hash is polled as after `PENDING`.

    Still a RuntimeError, so every existing `except` keeps catching it.
    """


class ContractError(NotSubmittedError):
    """A backend-signed call the contract itself rejected, with its error code.

    The code is the discriminant of the contract's own `Error` enum, carried
    as data so a caller can name the rejection (ReputationLedger's 1 is
    `Unauthorized`, 7 is `Replay`) without parsing — or echoing — the
    simulation's error text, which runs to the whole diagnostic event log.
    Still a RuntimeError, so every existing `except` keeps catching it.
    """

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


class InFlightError(RuntimeError):
    """A backend-signed write that failed AFTER it may have reached the network.

    The opposite of `NotSubmittedError`, and raised only once the transaction
    is signed: the send raised (the request may have reached the RPC before
    the connection dropped), or the status poll itself raised. Either may
    still land, so a caller must keep treating it as in flight. (A `DUPLICATE`
    send is not one of these: its hash is polled to an outcome.)

    What it adds over a bare exception is `tx_hash`, the hash of the signed
    transaction. It is known the moment the envelope is signed, and it is the
    one fact a reconciliation needs to ask the ledger what happened — without
    it, all that is left is to scan the signer's history for a match by amount.
    The original exception is its `__cause__`.

    Still a RuntimeError, so every existing `except` keeps catching it.
    """

    def __init__(self, message: str, tx_hash: str) -> None:
        super().__init__(message)
        self.tx_hash = tx_hash


def _contract_error_code(simulation_error: str | None) -> int | None:
    """The contract error code heading a simulation error, or None."""
    match = _CONTRACT_ERROR_HEAD.match(simulation_error or "")
    return int(match.group(1)) if match else None


@contextmanager
def _before_send(stage: str) -> Iterator[None]:
    """Mark a stage of the submit path that runs before anything is sent.

    Whatever it raises becomes a `NotSubmittedError` naming the stage, so a
    caller can tell "refused before it existed" from "lost after it was sent"
    by type rather than by guessing. A `NotSubmittedError` (a `ContractError`
    included) passes through untouched.
    """
    try:
        yield
    except NotSubmittedError:
        raise
    except Exception as e:
        raise NotSubmittedError(f"{stage} failed: {e}") from e


# The send answers that leave the transaction with the RPC, to be polled by its
# hash. `DUPLICATE` says these exact bytes are already pending: another send of
# the same envelope got there first (a retried request, or a second process
# that built the identical transaction on the same source and sequence). Same
# bytes, same hash, so its outcome is that hash's, polled like `PENDING`;
# nothing is rebuilt, re-signed or re-fee'd. The other two answers, `ERROR` and
# `TRY_AGAIN_LATER`, are refusals: the RPC holds nothing of the transaction.
_SEND_ACCEPTED = frozenset({SendTransactionStatus.PENDING, SendTransactionStatus.DUPLICATE})


def _prepare_or_contract_error(server: SorobanServer, tx: Any) -> Any:
    """Simulate and prepare `tx` for sending: its resources, fee and auth.

    Nothing is sent, so every failure is a `NotSubmittedError`, and a contract
    that rejected the call is a `ContractError` carrying the contract's own
    error code. Shared by every backend-signed submit path.
    """
    with _before_send("prepare"):
        try:
            return server.prepare_transaction(tx)
        except PrepareTransactionException as e:
            detail = e.simulate_transaction_response.error
            code = _contract_error_code(detail)
            if code is not None:
                raise ContractError(f"prepare failed: {detail}", code) from e
            raise NotSubmittedError(f"prepare failed: {detail}") from e


def _send_server_signed(
    contract_id: str,
    function_name: str,
    args: list[Any],
    *,
    op_signer: Keypair | None = None,
) -> str:
    """Build, prepare, sign (backend key) and send; returns the pending tx hash.

    `op_signer`, when given and not the backend key itself, is the invoke
    operation's source and signs the envelope too, so a contract's
    `require_auth` on that key is met by source-account credentials (S2-30's
    arbiter). The backend key stays the transaction's source and fee payer.
    """
    kp = _signer_keypair()
    if op_signer is not None and op_signer.public_key == kp.public_key:
        op_signer = None  # one signature per key: a second is refused
    server = _server(submit=True)
    label = f"{_contract_label(contract_id)}.{function_name}"

    with _rpc_span("submit", label, slow_ms=SLOW_SUBMIT_MS, notable=True) as span:
        span["signer"] = _short(kp.public_key)
        # Everything up to the send is `_before_send`: a failure there means
        # no transaction exists anywhere but this process.
        span["stage"] = "load_account"
        with _before_send("load_account"):
            account = server.load_account(kp.public_key)

        span["stage"] = "build"
        with _before_send("build"):
            tx = (
                TransactionBuilder(
                    source_account=account,
                    network_passphrase=network_passphrase(),
                    base_fee=100,
                )
                .append_invoke_contract_function_op(
                    contract_id=contract_id,
                    function_name=function_name,
                    parameters=args,
                    source=op_signer.public_key if op_signer is not None else None,
                )
                .set_timeout(30)
                .build()
            )
        span["stage"] = "prepare"
        tx = _prepare_or_contract_error(server, tx)
        span["stage"] = "sign"
        with _before_send("sign"):
            tx.sign(kp)
            if op_signer is not None:
                tx.sign(op_signer)
            # Known from here on, and carried on every failure after the send
            # (`InFlightError`), so a transaction that may still land never
            # leaves this function without the hash that identifies it.
            tx_hash = tx.hash_hex()

        span["stage"] = "send"
        # A send that RAISES is not `_before_send`: the request may have
        # reached the RPC, so the transaction may be on its way.
        try:
            sent = server.send_transaction(tx)
        except Exception as e:
            raise InFlightError(f"send failed: {e}", tx_hash) from e
        if sent.status not in _SEND_ACCEPTED:
            raise NotSubmittedError(f"submit failed: {sent.error_result_xdr}")
        if sent.status == SendTransactionStatus.DUPLICATE:
            span["duplicate"] = True
        span["stage"] = "pending"
        span["tx"] = sent.hash
    return sent.hash


def _get_transaction(tx_hash: str) -> Any:
    return _server(submit=True).get_transaction(tx_hash)


def _finalize_invoke(status: Any, tx_hash: str) -> dict[str, Any]:
    rv = _extract_return_value(status.result_meta_xdr)
    if isinstance(rv, (bytes, bytearray)):
        rv = rv.hex()
    return {
        "hash": tx_hash,
        "status": status.status.value,
        "ledger": status.ledger,
        "result": rv,
    }


def _log_poll(tx_hash: str, started: float, polls: int, outcome: str, *, timed_out: bool = False) -> None:
    """One line per settled/abandoned transaction — see the level policy above."""
    span = {"polls": polls, "status": outcome}
    _log_rpc(
        "poll",
        _short(tx_hash),
        _ms_since(started),
        span,
        slow_ms=SLOW_POLL_MS,
        notable=True,
        # A timeout means we submitted value on-chain and then lost track of
        # it — the one polling outcome that always deserves an ERROR.
        error=f"unconfirmed after {_POLL_BUDGET_SECONDS:.0f}s" if timed_out else None,
    )


def _poll_final_sync(tx_hash: str, finalize: Any) -> dict[str, Any]:
    """Blocking poll for final tx status (sync callers only — pins a thread)."""
    started = time.monotonic()
    for polls in range(1, int(_POLL_BUDGET_SECONDS) + 1):
        status = _get_transaction(tx_hash)
        if status.status in (GetTransactionStatus.SUCCESS, GetTransactionStatus.FAILED):
            _log_poll(tx_hash, started, polls, status.status.value)
            return finalize(status, tx_hash)
        time.sleep(1)
    _log_poll(tx_hash, started, int(_POLL_BUDGET_SECONDS), "timeout", timed_out=True)
    return {"hash": tx_hash, "status": "timeout"}


async def _poll_final(tx_hash: str, finalize: Any) -> dict[str, Any]:
    """Poll for final tx status with the WAIT on the event loop.

    Each get_transaction RPC runs in a worker thread, but the sleeps between
    polls are `await asyncio.sleep` — no thread is pinned across the ~30s
    budget.
    """
    started = time.monotonic()
    deadline = started + _POLL_BUDGET_SECONDS
    delay = 1.0
    polls = 0
    while True:
        status = await asyncio.to_thread(_get_transaction, tx_hash)
        polls += 1
        if status.status in (GetTransactionStatus.SUCCESS, GetTransactionStatus.FAILED):
            _log_poll(tx_hash, started, polls, status.status.value)
            return finalize(status, tx_hash)
        if time.monotonic() + delay > deadline:
            _log_poll(tx_hash, started, polls, "timeout", timed_out=True)
            return {"hash": tx_hash, "status": "timeout"}
        await asyncio.sleep(delay)
        delay = min(delay * 2.0, _POLL_MAX_DELAY_SECONDS)


# The sync variant's submits, one at a time from send to the end of the poll:
# they all come from the one platform account, and two at once collide on its
# sequence number.
_SYNC_SUBMIT_LOCK = threading.Lock()


def invoke_with_server_key(
    contract_id: str,
    function_name: str,
    args: list[Any],
) -> dict[str, Any]:
    """Sign + submit a contract invocation with the backend's STELLAR_SIGNING_KEY.

    Sync variant — polls with time.sleep. On the event loop prefer
    `invoke_with_server_key_async`, which waits between polls on the loop.
    Scripts only: it always sends from the platform account itself (never a
    channel), so it must not run against a production signing key while the
    API is live, which would be sending from the same account.
    """
    with _SYNC_SUBMIT_LOCK:
        tx_hash = _send_server_signed(contract_id, function_name, args)
        try:
            return _poll_final_sync(tx_hash, _finalize_invoke)
        except Exception as e:
            raise InFlightError(f"poll failed: {e}", tx_hash) from e


async def invoke_with_server_key_async(
    contract_id: str,
    function_name: str,
    args: list[Any],
) -> dict[str, Any]:
    """Async invoke_with_server_key: submit in a worker thread, wait on the loop.

    Through the channel account pool (`channels.invoke`, S2-22): with
    CHANNEL_ACCOUNT_SECRETS set, from a leased channel inside a fee bump the
    platform key pays, whose outer hash is the one returned and raised; empty,
    from the platform account one submit at a time. Same return shape and
    exception types either way.
    """
    # Imported here: channels imports this module at its top.
    from . import channels

    return await channels.invoke(contract_id, function_name, args)


def _submit_rating_args(
    agent_id: str,
    job_id: bytes,
    rating_0_to_100: int,
    weight_stroops: int,
    payer: str,
    kind: str,
) -> list[Any]:
    # Built before any transaction exists: an argument that will not encode (a
    # payer that is not an address, an unset signer) is refused every time.
    with _before_send("args"):
        return [
            addr(signer_public_key()),
            sym(agent_id),
            bytes16(job_id),
            u32(rating_0_to_100),
            i128(weight_stroops),
            addr(payer),
            sym(kind),
        ]


def submit_rating(
    agent_id: str,
    job_id: bytes,
    rating_0_to_100: int,
    weight_stroops: int,
    payer: str,
    kind: str = "auto",
) -> dict[str, Any]:
    """ReputationLedger.submit signed by the backend scorer key.

    Sync variant — polls with time.sleep. On the event loop prefer
    `submit_rating_async`, which waits between polls on the loop.
    """
    return invoke_with_server_key(
        contract_ids().reputation_ledger,
        "submit",
        _submit_rating_args(agent_id, job_id, rating_0_to_100, weight_stroops, payer, kind),
    )


async def submit_rating_async(
    agent_id: str,
    job_id: bytes,
    rating_0_to_100: int,
    weight_stroops: int,
    payer: str,
    kind: str = "auto",
) -> dict[str, Any]:
    """Async submit_rating: submit in a worker thread, wait on the loop.

    Same call and return shape as `submit_rating`, but built on
    `invoke_with_server_key_async` so the ~30s status poll never pins an
    executor thread.
    """
    return await invoke_with_server_key_async(
        contract_ids().reputation_ledger,
        "submit",
        _submit_rating_args(agent_id, job_id, rating_0_to_100, weight_stroops, payer, kind),
    )


# ── writes (user-signed via Freighter) ──────────────────────────────────
def build_invoke_xdr(
    contract_id: str,
    function_name: str,
    args: list[Any],
    source: str,
) -> str:
    """
    Build an UNSIGNED, prepared transaction XDR for the frontend to hand to
    Freighter. After Freighter returns the signed XDR, submit it with
    `submit_signed_xdr(signed_xdr)`.
    """
    server = _server(submit=True)
    label = f"{_contract_label(contract_id)}.{function_name}"
    # Two round-trips like a read, but user-initiated and one-per-click, so
    # successes are worth an INFO line.
    with _rpc_span("build", label, slow_ms=SLOW_SUBMIT_MS, notable=True) as span:
        span["src"] = _short(source)
        span["stage"] = "load_account"
        account = server.load_account(source)
        tx = (
            TransactionBuilder(
                source_account=account,
                network_passphrase=network_passphrase(),
                base_fee=100,
            )
            .append_invoke_contract_function_op(
                contract_id=contract_id,
                function_name=function_name,
                parameters=args,
            )
            .set_timeout(300)
            .build()
        )
        span["stage"] = "prepare"
        prepared = server.prepare_transaction(tx)
        span["stage"] = "ok"
    return prepared.to_xdr()


def envelope_identity(signed_xdr: str) -> tuple[str, str]:
    """Secret-free identifiers for a signed envelope: (tx_hash, source G… address).

    Never raises, so it is safe to call purely to label a log line. Returns
    only these two *derived, public* values — never any slice of the XDR
    itself, which carries the user's signature material. Undecodable input
    yields placeholders rather than an exception.
    """
    try:
        from stellar_sdk import TransactionEnvelope

        env = TransactionEnvelope.from_xdr(signed_xdr, network_passphrase())
        return env.hash_hex(), env.transaction.source.account_id
    except Exception:
        return "unparseable", "unknown"


def _send_signed_xdr(signed_xdr: str) -> str:
    """Decode + broadcast a user-signed envelope; returns the pending tx hash."""
    from stellar_sdk import TransactionEnvelope

    server = _server(submit=True)
    try:
        env = TransactionEnvelope.from_xdr(signed_xdr, network_passphrase())
    except Exception as e:
        logger.warning("[stellar.submit] bad XDR: %s", e)
        raise NotSubmittedError(f"bad signed XDR (likely wrong networkPassphrase or malformed): {e}") from e

    # The envelope's own hash and source account identify the transaction; the
    # XDR itself is never logged (it carries the user's signature payload).
    # Derived defensively — a label must never turn a good submit into a 400.
    tx_hash, src = envelope_identity(signed_xdr)
    with _rpc_span("submit-signed", _short(tx_hash), slow_ms=SLOW_SUBMIT_MS, notable=True) as span:
        span["src"] = _short(src)
        sent = server.send_transaction(env)
        if sent.status not in _SEND_ACCEPTED:
            detail = f"status={sent.status} error={getattr(sent, 'error_result_xdr', None)} hash={sent.hash}"
            logger.error("[stellar.submit] send failed: %s", detail)
            raise NotSubmittedError(f"submit failed ({detail})")
        if sent.status == SendTransactionStatus.DUPLICATE:
            span["duplicate"] = True
        span["stage"] = "pending"
    return sent.hash


def _finalize_submit(status: Any, tx_hash: str) -> dict[str, Any]:
    rv = _extract_return_value(status.result_meta_xdr)
    if isinstance(rv, (bytes, bytearray)):
        rv = rv.hex()
    diag = _extract_diagnostics(status)
    if status.status == GetTransactionStatus.FAILED:
        logger.error("[stellar.submit] tx %s FAILED · %s", tx_hash, diag)
    return {
        "hash": tx_hash,
        "status": status.status.value,
        "ledger": status.ledger,
        "return_value": rv,
        "diagnostic": diag,
        "explorer": f"https://stellar.expert/explorer/{explorer_network()}/tx/{tx_hash}",
    }


def submit_signed_xdr(signed_xdr: str) -> dict[str, Any]:
    """Submit a user-signed (via Freighter) prepared transaction.

    Sync variant — polls with time.sleep. On the event loop prefer
    `submit_signed_xdr_async`, which waits between polls on the loop.
    """
    tx_hash = _send_signed_xdr(signed_xdr)
    return _poll_final_sync(tx_hash, _finalize_submit)


async def submit_signed_xdr_async(signed_xdr: str) -> dict[str, Any]:
    """Async submit_signed_xdr: broadcast in a worker thread, wait on the loop."""
    tx_hash = await asyncio.to_thread(_send_signed_xdr, signed_xdr)
    return await _poll_final(tx_hash, _finalize_submit)


def _extract_diagnostics(status: Any) -> str:
    """Summarize failure reasons from diagnostic events + result xdr."""
    bits: list[str] = []
    undecodable = 0
    try:
        from stellar_sdk import xdr as _xdr

        for ev_xdr in getattr(status, "diagnostic_events_xdr", None) or []:
            try:
                ev = _xdr.DiagnosticEvent.from_xdr(ev_xdr)
                # Re-stringify the interesting parts without crashing on exotic shapes.
                s = str(ev)
                # Keep the message terse — drop internal whitespace.
                s = " ".join(s.split())
                if "Error(" in s or "error" in s.lower():
                    bits.append(s[:360])
            except Exception as e:
                # Diagnostics-of-diagnostics: one exotic event must not hide the
                # rest, but it must not vanish either. The per-event reason goes
                # to DEBUG (it repeats per event and is rarely actionable); the
                # COUNT is folded into the returned summary, which the caller
                # logs at ERROR and returns to the client — so a systematically
                # undecodable event stream is always visible.
                undecodable += 1
                logger.debug("[stellar.submit] diagnostic event decode failed: %s", e)
                continue
        if undecodable:
            bits.append(f"{undecodable} undecodable diagnostic event(s)")
        if not bits:
            rxdr = getattr(status, "result_xdr", None)
            if rxdr:
                bits.append(f"result_xdr={rxdr[:120]}")
    except Exception as e:
        bits.append(f"(diag parse: {e})")
    return " | ".join(bits) if bits else "no diagnostic events"


def _extract_return_value(result_meta_xdr: str | None) -> Any:
    """Pull the Soroban contract return value out of a transaction's meta XDR.

    stellar-sdk 13.x no longer exposes `GetTransactionResponse.return_value`;
    we parse `result_meta_xdr` ourselves.
    """
    if not result_meta_xdr:
        return None
    try:
        from stellar_sdk import xdr as _xdr

        meta = _xdr.TransactionMeta.from_xdr(result_meta_xdr)
        # TransactionMetaV3 has a `soroban_meta.return_value`; v4 has a similar field.
        for attr in ("v3", "v4"):
            v = getattr(meta, attr, None)
            if v is None:
                continue
            soroban = getattr(v, "soroban_meta", None)
            if soroban and getattr(soroban, "return_value", None) is not None:
                return scval.to_native(soroban.return_value)
    except Exception as e:
        logger.warning("[stellar.submit] meta decode failed: %s", e)
    return None


# ── helpers for arg encoding ────────────────────────────────────────────
def sym(s: str) -> SCVal:
    return scval.to_symbol(s)


def addr(a: str) -> SCVal:
    return scval.to_address(Address(a))


def muxed_addr(account: str, muxed_id: int) -> SCVal:
    """`account` (a G address) with `muxed_id` attached: an M address, as an SCVal.

    For the one argument that accepts it since protocol 23 (CAP-67): the `to`
    of a Stellar Asset Contract `transfer`. The SAC credits the underlying G
    account — a muxed address has no balance of its own — and publishes the id
    as `to_muxed_id` in the transfer event, so a payment carries a 64-bit tag
    the ledger keeps. Proven read-only on testnet (protocol 28, 2026-09-27):
    the simulated event named the plain G in its `to` topic and `{amount,
    to_muxed_id}` as its data.

    Raises `ValueError` for anything but a G address and an unsigned 64-bit id:
    a contract (C) address cannot be muxed, and an M address already carries
    an id this would silently replace.
    """
    if not StrKey.is_valid_ed25519_public_key(account):
        raise ValueError(f"only a G address can be muxed, not {account!r}")
    if not 0 <= muxed_id < 2**64:
        raise ValueError(f"a muxed id is an unsigned 64-bit integer, not {muxed_id}")
    muxed = MuxedAccount(account, muxed_id).account_muxed
    if muxed is None:  # the SDK answers None only for an account without an id
        raise ValueError(f"no muxed address for {account!r} with id {muxed_id}")
    return scval.to_address(Address(muxed))


def i128(v: int) -> SCVal:
    return scval.to_int128(v)


def u64(v: int) -> SCVal:
    return scval.to_uint64(v)


def u32(v: int) -> SCVal:
    return scval.to_uint32(v)


def bytes16(b: bytes) -> SCVal:
    assert len(b) == 16
    return scval.to_bytes(b)


def bytes32(b: bytes) -> SCVal:
    assert len(b) == 32
    return scval.to_bytes(b)


def usdc_to_i128(amount_usdc: float) -> int:
    """0.012 → 120_000 (Stellar uses 7 decimals) — `money.to_stroops`, the one rule.

    The name is historical: the amount is in whatever asset the escrow's SAC
    wraps (native XLM on testnet). Raises `ValueError` for an amount the ledger
    cannot hold — non-finite, negative, past i128 — rather than rounding it.
    """
    from .. import money

    return money.to_stroops(amount_usdc)


# ── read-only transaction lookup (the refund reconcile sweep) ───────────
@dataclass(frozen=True)
class LedgerTransaction:
    """What the RPC answers about one transaction hash, and the window it answers for.

    `status` is the RPC's own word — `SUCCESS`, `FAILED` or `NOT_FOUND` — and
    NOT_FOUND is only as good as the window beside it: the RPC keeps a limited
    stretch of history (`oldest_ledger` … `latest_ledger`), so a hash it cannot
    find may simply be older than it remembers, or newer than it has ingested.
    Both ends of that window are carried, with their ledgers' CLOSE TIMES, so a
    caller can tell "never landed" from "outside what this RPC can see" by the
    ledger's clock rather than its own.

    `envelope_xdr` is the transaction as signed, present when it was found; a
    caller that needs to know what the transaction DID reads it from there
    rather than trusting its own record of what it meant to send.
    """

    tx_hash: str
    status: str
    latest_ledger: int
    latest_ledger_close_time: int
    oldest_ledger: int
    oldest_ledger_close_time: int
    ledger: int | None
    envelope_xdr: str | None


def get_transaction(tx_hash: str) -> LedgerTransaction:
    """Ask the RPC about `tx_hash`. Read-only: nothing is built, signed or sent.

    Blocking, so an async caller runs it through `asyncio.to_thread`. It uses
    the READ profile of `_server()` — 5 s, no retry — so a slow RPC costs one
    worker thread for at most that long, never the event loop and never the
    submit profile's minute and a half. Raises whatever the RPC raises: a
    failed lookup is not an answer, and a caller must not read it as one.
    """
    with _rpc_span("get_transaction", _short(tx_hash), slow_ms=SLOW_READ_MS) as span:
        answer = _server().get_transaction(tx_hash)
        span["status"] = answer.status.value
    return LedgerTransaction(
        tx_hash=tx_hash,
        status=answer.status.value,
        latest_ledger=int(answer.latest_ledger),
        latest_ledger_close_time=int(answer.latest_ledger_close_time),
        oldest_ledger=int(answer.oldest_ledger),
        oldest_ledger_close_time=int(answer.oldest_ledger_close_time),
        # NOT_FOUND answers `ledger: 0`, which is no ledger at all.
        ledger=int(answer.ledger) if answer.ledger else None,
        envelope_xdr=answer.envelope_xdr,
    )


# ── PaymentEscrow v2 (custody + per-step settle) ────────────────────────
# v2 takes the payer's funds into custody at `authorize` and pays each
# delivered step's operator at `settle`; `charge` and `revoke` are gone. The
# frozen interface is the contracts repo's docs/escrow-v2-interface.md, and
# ADR 0010 is the backend's side of it. Everything below is additive: the v1
# helpers above are untouched, and a v1 deployment never reaches these.

# The most payouts one `settle` accepts (`BadPayouts` past it).
MAX_SETTLE_PAYOUTS = 16

# What the host answers when a contract has no such function: the head of the
# simulation error, and the diagnostic line that names the cause. Proven
# read-only against the v1 escrow on testnet (CBJPTM…25PI, 2026-09-28):
#   HostError: Error(WasmVm, MissingValue) … "trying to invoke non-existent
#   contract function", version
# Both are required, because `MissingValue` alone is a broader host error.
_MISSING_FUNCTION_HEAD = re.compile(r"\s*HostError: Error\(WasmVm, MissingValue\)")
_MISSING_FUNCTION_CAUSE = "non-existent contract function"

# Contract id -> the version its `version()` answered (1 when it has none).
# Immutable for the life of a contract id: a new escrow is a new id, never an
# upgrade in place, so a definite answer is cached for the life of the
# process. An unreadable answer is never cached.
_escrow_versions: dict[str, int] = {}
_escrow_versions_lock = threading.Lock()


@dataclass(frozen=True)
class Payout:
    """One entry of `settle`'s `payouts`: pay `owner_of(agent_id)` `amount` stroops."""

    agent_id: str
    amount: int


def payouts_vec(payouts: list[Payout]) -> SCVal:
    """`Vec<Payout>` as the contract decodes it.

    A `#[contracttype]` struct is a map keyed by its field names as symbols,
    in sorted order — `agent_id` before `amount` — which is written out here
    rather than left to `scval.to_struct`, which the SDK marks experimental.
    """
    return scval.to_vec(
        [scval.to_map({sym("agent_id"): sym(p.agent_id), sym("amount"): i128(p.amount)}) for p in payouts]
    )


def _simulate_view(contract_id: str, function_name: str, args: list[Any]) -> Any:
    """Simulate a view call and return the RAW `SimulateTransactionResponse`.

    `simulate_read` raises on any simulation error and logs it at ERROR,
    which is right for a read that should succeed. The version probe has one
    error that is an ANSWER — the function does not exist — so it needs the
    response itself. Same envelope as `simulate_read(load_source=False)`: a
    pure view, so the source's sequence is never checked.
    """
    src_addr = settings.stellar_admin_address
    if not src_addr:
        raise RuntimeError("no source address; set STELLAR_ADMIN_ADDRESS")
    tx = (
        TransactionBuilder(source_account=Account(src_addr, 0), network_passphrase=network_passphrase(), base_fee=100)
        .append_invoke_contract_function_op(contract_id=contract_id, function_name=function_name, parameters=args)
        .set_timeout(30)
        .build()
    )
    return _server().simulate_transaction(tx)


def _is_missing_function(simulation_error: str | None) -> bool:
    text = simulation_error or ""
    return bool(_MISSING_FUNCTION_HEAD.match(text)) and _MISSING_FUNCTION_CAUSE in text


def cached_escrow_version(contract_id: str) -> int | None:
    """The version already read for `contract_id`, or None. Never reads."""
    with _escrow_versions_lock:
        return _escrow_versions.get(contract_id)


def escrow_version(contract_id: str) -> int:
    """PaymentEscrow `contract_id`'s `version()`; 1 when it has no such function.

    v1 never had `version()`, so the host's "non-existent contract function"
    is the definite answer 1. Every definite answer is cached per contract id.
    Anything else — an RPC failure, a simulation error that is not a missing
    function, a result that is not a positive integer — raises and is NOT
    cached: "could not read" must never be remembered as "v1". Blocking.
    """
    cached = cached_escrow_version(contract_id)
    if cached is not None:
        return cached
    with _rpc_span("read", f"{_contract_label(contract_id)}.version", slow_ms=SLOW_READ_MS) as span:
        span["stage"] = "simulate"
        sim = _simulate_view(contract_id, "version", [])
        if sim.error:
            if not _is_missing_function(sim.error):
                raise RuntimeError(f"simulate failed: {sim.error}")
            version = 1
        else:
            value = scval.to_native(sim.results[0].xdr) if sim.results else None
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise RuntimeError(f"version() returned {value!r}, not a positive integer")
            version = value
        span["version"] = version
    with _escrow_versions_lock:
        _escrow_versions[contract_id] = version
    return version


def forget_escrow_versions() -> None:
    """Drop every cached escrow version (tests; a process never needs it)."""
    with _escrow_versions_lock:
        _escrow_versions.clear()


@dataclass(frozen=True)
class EscrowAuthorization:
    """`authorization(auth_id)` as v2 returns it. Amounts are stroops, time is epoch seconds."""

    payer: str
    agent_id: str
    max_amount: int
    spent: int
    expires_at: int
    revoked: bool
    settled: bool


def escrow_authorization(contract_id: str, auth_id: bytes) -> EscrowAuthorization | None:
    """Read one v2 authorization. None when the escrow answers `NotFound` (#2).

    Raises on anything else, a v1-shaped record (no `settled` field) included:
    a caller deciding whether a run can be paid must not guess at a field.
    Blocking.
    """
    try:
        record = simulate_read(contract_id, "authorization", [bytes16(auth_id)], load_source=False)
    except RuntimeError as e:
        if _contract_error_code(str(e).removeprefix("simulate failed: ")) == 2:
            return None
        raise
    if not isinstance(record, dict):
        raise RuntimeError(f"authorization() returned {type(record).__name__}, not a record")
    try:
        return EscrowAuthorization(
            payer=str(record["payer"]),
            agent_id=str(record["agent_id"]),
            max_amount=int(record["max_amount"]),
            spent=int(record["spent"]),
            expires_at=int(record["expires_at"]),
            revoked=bool(record["revoked"]),
            settled=bool(record["settled"]),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"authorization() record does not have the v2 shape: {e!r}") from e


def receipt_ids(result: Any) -> list[bytes] | None:
    """The `Vec<BytesN<16>>` `settle` returned, from `_finalize_invoke`'s `result`.

    `_finalize_invoke` hex-encodes only a top-level bytes value, so a vec
    arrives as a list of raw bytes; hex strings are accepted as well. None
    when the value is not a list of 16-byte ids — never a partial list.
    """
    if not isinstance(result, (list, tuple)):
        return None
    ids: list[bytes] = []
    for item in result:
        if isinstance(item, str):
            try:
                item = bytes.fromhex(item)
            except ValueError:
                return None
        if not isinstance(item, (bytes, bytearray)) or len(item) != 16:
            return None
        ids.append(bytes(item))
    return ids


def hold_ids(result: Any) -> list[bytes] | None:
    """The `Vec<BytesN<32>>` a v3 `settle` returned, from `_finalize_invoke`'s `result`.

    `receipt_ids`'s twin for escrow v3 (S2-30), kept apart so neither width is
    ever read as the other. Raw bytes and hex strings are accepted; None when
    the value is not a list of 32-byte ids — never a partial list. An empty
    list is an answer: a full return writes no hold.
    """
    if not isinstance(result, (list, tuple)):
        return None
    ids: list[bytes] = []
    for item in result:
        if isinstance(item, str):
            try:
                item = bytes.fromhex(item)
            except ValueError:
                return None
        if not isinstance(item, (bytes, bytearray)) or len(item) != 32:
            return None
        ids.append(bytes(item))
    return ids
