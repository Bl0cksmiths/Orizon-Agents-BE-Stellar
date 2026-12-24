"""Channel accounts: one sequence source per in-flight backend-signed transaction (S2-22).

Every backend-signed transaction (settle, release, seal, rating, refund) used
to take its sequence number from the one platform account, so two submits at
once read the same number and the network refused one of them. With
CHANNEL_ACCOUNT_SECRETS set, each transaction instead leases a channel account
of its own for its sequence number, from the build until its poll ends.

The shape of one transaction: the channel is the inner transaction's source
(it supplies the sequence number); the invoke operation's source stays the
platform key (or `auth_signer`), so a contract's `require_auth` on it is met by
source-account credentials and no auth entry is signed; both keys sign the
inner envelope, and the platform key wraps it in a fee bump it pays and signs.
The canonical hash is the OUTER fee bump's: it is what `sendTransaction`
returns, what `getTransaction` and Stellar Expert resolve, and what every
receipt, `InFlightError` and reconciler carries. The inner hash is logged at
DEBUG only.

Leases live in this process's memory (OD-S22-1). Nothing is written to
Postgres per transaction; a second process that shares a channel is met by the
network's own queue rule, which the submit path treats as "occupied" and
answers by leasing another channel.

States: `free`; `busy` while leased; `quarantined` while a transaction of
ours may still land on it (its validity window plus a margin) or while the
network reports it occupied (a short back-off); `disabled` when the ledger
does not hold the account. With CHANNEL_ACCOUNT_SECRETS empty the pool is one
slot standing for the platform account itself: single mode, today's submit
path admitted one transaction at a time.

Operating rules. One environment, one set of channel secrets: the channels are
accounts of their own, never the signing key, the dispatch signer or the
arbiter, and their secrets are never shared with another deployment. Operator
scripts that sign (`uphold_dispute.py`, `prototype_refund.py`) run with
CHANNEL_ACCOUNT_SECRETS unset, so they send from the platform account, which a
deployment in pool mode never uses as a transaction source. The load test
(`scripts/channel_load_test.py`) leases the channels from a second process and
is run only while the deployment has no channel secrets. Rollback is clearing
the variable and restarting: single mode, no migration.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

from stellar_sdk import Account, Keypair, TransactionBuilder
from stellar_sdk import xdr as stellar_xdr
from stellar_sdk.exceptions import AccountNotFoundException
from stellar_sdk.fee_bump_transaction_envelope import FeeBumpTransactionEnvelope
from stellar_sdk.soroban_rpc import SendTransactionStatus
from stellar_sdk.transaction_envelope import TransactionEnvelope

from ..config import settings
from . import client as sc

logger = logging.getLogger(__name__)

# How long a submit waits for a channel before it is refused. More than two
# full submits (build, prepare, send, and a poll of up to 30 s, about 35 s in
# all), so a burst queues instead of failing.
LEASE_WAIT_SECONDS = 90.0
# The inner transaction's validity window. The refund and seal reconcilers
# reason about the same 30 s, and tests hold the three numbers together.
INNER_TIMEOUT_SECONDS = 30
# How far past a transaction's last valid moment its channel stays out, so a
# timed-out transaction has provably expired before the channel builds again.
QUARANTINE_MARGIN_SECONDS = 15.0
# How long a channel the network reports occupied is left alone. The other
# transaction lands within a ledger or two, or expires within its own window.
OCCUPIED_BACKOFF_SECONDS = 10.0
# How long the boot check waits for one channel's account.
VERIFY_TIMEOUT_SECONDS = 10.0
# Rebuilds on one channel after the network says its sequence number is stale.
MAX_SEQ_RETRIES = 2
# The fee bump's inclusion fee per operation, which the network's base fee is.
# Fixed: a fee bump at ten times a queued transaction's fee REPLACES it, and
# the queued one may be another process's settle on the same channel.
FEE_BUMP_BASE_FEE = 100

ChannelState = Literal["free", "busy", "quarantined", "disabled"]

T = TypeVar("T")


class ChannelBusyError(sc.NotSubmittedError):
    """No channel account came free in time. Raised before anything is built."""


class _Occupied(sc.NotSubmittedError):
    """The network holds another transaction from this channel, or is in surge.

    Internal: `invoke` backs the channel off and leases another, and a caller
    only ever sees the plain `NotSubmittedError` it has always seen.
    """


@dataclass(eq=False)
class Channel:
    """One sequence source. `keypair` is None for single mode's slot, which
    stands for the platform account `client._send_server_signed` loads and
    signs for itself."""

    keypair: Keypair | None
    state: ChannelState = "free"
    # The sequence number this channel's next transaction carries; None until
    # it is read from the ledger, and again whenever it may be stale.
    next_seq: int | None = None
    # Wall-clock time a quarantined channel may be leased again.
    quarantined_until: float = 0.0
    resyncs: int = 0

    @property
    def public_key(self) -> str:
        return self.keypair.public_key if self.keypair is not None else sc.signer_public_key()


@dataclass(eq=False)
class ChannelPool:
    """The channels, their leases and their counters, for one event loop.

    Every method runs on the loop and none awaits between reading a state and
    writing it, so no lock is needed; a lease waits on the loop, never in a
    worker thread.
    """

    channels: list[Channel]
    fee_bump: bool  # False: single mode
    switches: int = 0  # times a submit moved to another channel
    _next: int = 0  # where the next lease starts looking, so leases rotate
    _waiters: set[asyncio.Future[None]] = field(default_factory=set)

    @classmethod
    def from_settings(cls) -> ChannelPool:
        secrets = settings.channel_secret_list()
        if not secrets:
            return cls([Channel(None)], fee_bump=False)
        return cls([Channel(Keypair.from_secret(secret)) for secret in secrets], fee_bump=True)

    @property
    def mode(self) -> Literal["pool", "single"]:
        return "pool" if self.fee_bump else "single"

    @property
    def max_switches(self) -> int:
        """How often one submit may move to another channel: once past every
        channel, and once more for a channel that freed up meanwhile."""
        return len(self.channels) + 1

    def _take(self, now: float) -> Channel | None:
        """The next free channel in rotation, or None; a quarantine that has run out frees its channel."""
        count = len(self.channels)
        for step in range(count):
            index = (self._next + step) % count
            ch = self.channels[index]
            if ch.state == "quarantined" and ch.quarantined_until <= now:
                ch.state = "free"
            if ch.state == "free":
                self._next = index + 1
                return ch
        return None

    def _until_a_quarantine_ends(self, now: float) -> float:
        ends = [ch.quarantined_until - now for ch in self.channels if ch.state == "quarantined"]
        return max(min(ends), 0.0) if ends else math.inf

    def _wake(self) -> None:
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def _acquire(self, deadline: float) -> Channel:
        while True:
            now = time.time()
            ch = self._take(now)
            if ch is not None:
                ch.state = "busy"
                return ch
            if all(c.state == "disabled" for c in self.channels):
                raise ChannelBusyError("every channel account is disabled")
            left = deadline - time.monotonic()
            if left <= 0:
                raise ChannelBusyError(f"no channel account came free within {LEASE_WAIT_SECONDS:.0f} s")
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiters.add(waiter)
            try:
                await asyncio.wait_for(waiter, timeout=min(left, self._until_a_quarantine_ends(now)))
            except TimeoutError:
                pass
            finally:
                self._waiters.discard(waiter)

    @asynccontextmanager
    async def lease(self, deadline: float) -> AsyncIterator[Channel]:
        """Hold one channel until the block ends; ChannelBusyError at `deadline` (monotonic)."""
        ch = await self._acquire(deadline)
        try:
            yield ch
        finally:
            if ch.state == "busy":
                ch.state = "free"
            self._wake()

    def quarantine(self, ch: Channel, built_at: float) -> None:
        """Keep `ch` out until a transaction built at `built_at` can no longer land."""
        ch.state = "quarantined"
        ch.next_seq = None
        ch.quarantined_until = built_at + INNER_TIMEOUT_SECONDS + QUARANTINE_MARGIN_SECONDS

    def back_off(self, ch: Channel) -> None:
        """Leave `ch` alone for a while: the network holds another transaction from it."""
        ch.state = "quarantined"
        ch.next_seq = None
        ch.quarantined_until = time.time() + OCCUPIED_BACKOFF_SECONDS

    def hold_until_done(self, ch: Channel, send: asyncio.Future[Any]) -> None:
        """Keep `ch` out while an abandoned send still runs in its worker thread.

        Its caller was cancelled, but the thread cannot be: it may still build
        and send on this channel. Once it returns, the channel is quarantined
        from then (pool mode: what it sent may land), or freed (single mode,
        which never quarantines).
        """
        ch.state = "quarantined"
        ch.next_seq = None
        ch.quarantined_until = math.inf

        def done(finished: asyncio.Future[Any]) -> None:
            if not finished.cancelled():
                finished.exception()  # retrieved: the caller that wanted it is gone
            if self.fee_bump:
                self.quarantine(ch, time.time())
            else:
                ch.state = "free"
            self._wake()

        send.add_done_callback(done)

    def _accounts(self) -> list[str]:
        try:
            return [sc._short(ch.public_key) for ch in self.channels]
        except Exception:  # single mode with no usable signing key: readiness never fails on it
            return []

    def snapshot(self) -> dict[str, Any]:
        """Counts for `/readiness`, from memory: public keys only, shortened."""
        now = time.time()
        states = ["free" if c.state == "quarantined" and c.quarantined_until <= now else c.state for c in self.channels]
        return {
            "mode": self.mode,
            "size": len(self.channels),
            "free": states.count("free"),
            "busy": states.count("busy"),
            "quarantined": states.count("quarantined"),
            "resyncs_total": sum(c.resyncs for c in self.channels),
            "switches_total": self.switches,
            "accounts": self._accounts(),
        }


def _build_inner(
    channel: str, sequence: int, contract_id: str, function_name: str, args: list[Any], op_source: str
) -> TransactionEnvelope:
    """The unprepared inner transaction: `channel` at `sequence`, invoking as `op_source`.

    The operation's source is always set. Left unset it would default to the
    channel, and every `require_auth` on the platform key would then need a
    signed address-credential auth entry instead (and about 75 times the
    resource fee).
    """
    return (
        TransactionBuilder(
            source_account=Account(channel, sequence - 1),  # the builder takes the next number
            network_passphrase=sc.network_passphrase(),
            base_fee=100,
        )
        .append_invoke_contract_function_op(
            contract_id=contract_id,
            function_name=function_name,
            parameters=args,
            source=op_source,
        )
        .set_timeout(INNER_TIMEOUT_SECONDS)
        .build()
    )


def _fee_bumped(
    inner: TransactionEnvelope, channel: Keypair, signer: Keypair, platform: Keypair
) -> FeeBumpTransactionEnvelope:
    """`inner` signed by its channel and its operation's source, inside a fee bump the platform pays and signs."""
    inner.sign(channel)
    inner.sign(signer)
    envelope = TransactionBuilder.build_fee_bump_transaction(
        fee_source=platform.public_key,
        base_fee=FEE_BUMP_BASE_FEE,
        inner_transaction_envelope=inner,
        network_passphrase=sc.network_passphrase(),
    )
    envelope.sign(platform)
    return envelope


def send_on_channel(
    ch: Channel,
    contract_id: str,
    function_name: str,
    args: list[Any],
    *,
    op_signer: Keypair | None = None,
    retry: Literal["occupied"] | None = None,
) -> tuple[str, float]:
    """Build, prepare, sign, fee-bump and send one call on the leased channel `ch`.

    Blocking; runs in a worker thread while the caller holds the lease.
    Returns (the outer hash, when the inner transaction was built). Raises as
    `client._send_server_signed` does, with the same meaning:
    `NotSubmittedError` (a `ContractError` included) when nothing reached the
    network, `InFlightError` carrying the outer hash when it may have.
    `op_signer` is the operation's source and second inner signer; None is
    the platform key. `retry` marks the span of a rebuild on another channel.
    """
    assert ch.keypair is not None, "single mode sends through client._send_server_signed"
    platform = sc._signer_keypair()
    signer = op_signer or platform
    server = sc._server(submit=True)
    label = f"{sc._contract_label(contract_id)}.{function_name}"

    with sc._rpc_span("submit", label, slow_ms=sc.SLOW_SUBMIT_MS, notable=True) as span:
        span["signer"] = sc._short(signer.public_key)
        span["channel"] = sc._short(ch.keypair.public_key)
        if retry is not None:
            span["retry"] = retry
        resyncs_left = MAX_SEQ_RETRIES
        while True:
            if ch.next_seq is None:
                span["stage"] = "load_account"
                with sc._before_send("load_account"):
                    ch.next_seq = server.load_account(ch.keypair.public_key).sequence + 1
            span["stage"] = "build"
            built_at = time.time()
            with sc._before_send("build"):
                inner = _build_inner(
                    ch.keypair.public_key, ch.next_seq, contract_id, function_name, args, signer.public_key
                )
            span["stage"] = "prepare"
            inner = sc._prepare_or_contract_error(server, inner)
            span["stage"] = "sign"
            with sc._before_send("sign"):
                envelope = _fee_bumped(inner, ch.keypair, signer, platform)
                tx_hash = envelope.hash_hex()
            logger.debug("[stellar.rpc] submit %s · tx=%s inner=%s", label, tx_hash, inner.hash_hex())

            span["stage"] = "send"
            try:
                sent = server.send_transaction(envelope)
            except Exception as e:
                raise sc.InFlightError(f"send failed: {e}", tx_hash) from e
            if sent.status == SendTransactionStatus.PENDING:
                ch.next_seq += 1  # consumed once it is included, landed or failed
                span["stage"] = "pending"
                span["tx"] = sent.hash
                return sent.hash, built_at
            if sent.status not in sc._SEND_REFUSED:
                raise sc.InFlightError(f"submit failed: {sent.error_result_xdr}", tx_hash)
            # Refused: the network holds nothing of it, so rebuilding is safe.
            refusal = _refusal(sent.status, sent.error_result_xdr)
            if refusal == "occupied":
                raise _Occupied(f"submit failed: {sent.error_result_xdr}")
            if refusal == "bad_seq":
                ch.next_seq = None
                if resyncs_left:
                    resyncs_left -= 1
                    ch.resyncs += 1
                    span["retry"] = "bad_seq"
                    continue
            raise sc.NotSubmittedError(f"submit failed: {sent.error_result_xdr}")


def _refusal(status: SendTransactionStatus, result_xdr: str | None) -> Literal["bad_seq", "occupied", "final"]:
    """What a refused send says about the channel (stellar-core v30's queue rules).

    `occupied`: `TRY_AGAIN_LATER`, which carries no result, or
    `txINSUFFICIENT_FEE`. The network queues one transaction per inner source,
    and a channel with another process's transaction pending answers one of
    those two (the second when the rebuild reuses the queued sequence number);
    surge pricing answers them too. Back the channel off and lease another;
    never raise the fee, which would replace the queued transaction.
    `bad_seq`: our sequence number is stale and nothing of the channel's is
    queued, so a resync and a rebuild are safe.
    `final`: anything else, an unreadable answer included; not retried.
    A fee bump reports its inner transaction's code under
    `txFEE_BUMP_INNER_FAILED`, so both codes are read.
    """
    if status == SendTransactionStatus.TRY_AGAIN_LATER:
        return "occupied"
    try:
        result = stellar_xdr.TransactionResult.from_xdr(result_xdr or "").result
    except Exception:
        return "final"
    codes = {result.code}
    if result.code == stellar_xdr.TransactionResultCode.txFEE_BUMP_INNER_FAILED and result.inner_result_pair:
        codes.add(result.inner_result_pair.result.result.code)
    if stellar_xdr.TransactionResultCode.txBAD_SEQ in codes:
        return "bad_seq"
    if stellar_xdr.TransactionResultCode.txINSUFFICIENT_FEE in codes:
        return "occupied"
    return "final"


async def invoke(
    contract_id: str,
    function_name: str,
    args: list[Any],
    *,
    auth_signer: Keypair | None = None,
) -> dict[str, Any]:
    """Submit one backend-signed contract call and wait for its outcome (R-02).

    The one entry point for every backend-signed write, with the return shape
    (`hash`, `status`, `ledger`, `result`) and the exception types of
    `client.invoke_with_server_key_async`: `NotSubmittedError` (a
    `ContractError` or a `ChannelBusyError` included) when nothing reached the
    network, `InFlightError` with the outer hash when it may have. A poll that
    runs out answers `status: "timeout"`, as before.

    `auth_signer` is the key the call's `require_auth` names when that is not
    the platform key (S2-30's arbiter): the invoke operation's source and an
    inner signer. The platform key pays the fee either way.

    Pool mode leases a channel from before the build until the poll ends; a
    channel whose transaction may still land (a timeout, a lost send or poll,
    a cancelled caller) is quarantined until it cannot, and a channel the
    network reports occupied is backed off for another, at most
    `pool.max_switches` times. Single mode sends
    today's envelope from the platform account, one submit at a time.
    """
    pool = get_pool()
    deadline = time.monotonic() + LEASE_WAIT_SECONDS
    if not pool.fee_bump:
        return await _invoke_single(pool, deadline, contract_id, function_name, args, auth_signer)
    switches = 0
    retry: Literal["occupied"] | None = None
    while True:
        async with pool.lease(deadline) as ch:
            send = asyncio.ensure_future(
                asyncio.to_thread(
                    send_on_channel, ch, contract_id, function_name, args, op_signer=auth_signer, retry=retry
                )
            )
            try:
                tx_hash, built_at = await _sent(pool, ch, send)
            except _Occupied as e:
                # Nothing of ours is held: back this channel off and try another,
                # inside the same lease deadline.
                pool.back_off(ch)
                if switches == pool.max_switches:
                    raise sc.NotSubmittedError(str(e)) from e
                switches += 1
                pool.switches += 1
                retry = "occupied"
                continue
            except sc.InFlightError:
                pool.quarantine(ch, time.time())  # built before now, so this outlasts it
                raise
            try:
                result = await sc._poll_final(tx_hash, sc._finalize_invoke)
            except asyncio.CancelledError:
                pool.quarantine(ch, built_at)
                raise
            except Exception as e:
                pool.quarantine(ch, built_at)
                raise sc.InFlightError(f"poll failed: {e}", tx_hash) from e
            if result.get("status") == "timeout":
                pool.quarantine(ch, built_at)
            return result


async def _invoke_single(
    pool: ChannelPool,
    deadline: float,
    contract_id: str,
    function_name: str,
    args: list[Any],
    auth_signer: Keypair | None,
) -> dict[str, Any]:
    """Single mode: `client._send_server_signed` and its poll, unchanged, one submit at a time."""
    async with pool.lease(deadline) as slot:
        send = asyncio.ensure_future(
            asyncio.to_thread(sc._send_server_signed, contract_id, function_name, args, op_signer=auth_signer)
        )
        tx_hash = await _sent(pool, slot, send)
        try:
            return await sc._poll_final(tx_hash, sc._finalize_invoke)
        except Exception as e:
            # Sent and PENDING, then the poll raised: the transaction may land.
            raise sc.InFlightError(f"poll failed: {e}", tx_hash) from e


async def _sent(pool: ChannelPool, ch: Channel, send: asyncio.Future[T]) -> T:
    """The answer of a send running in a worker thread.

    If the caller is cancelled meanwhile, the thread still runs and may still
    send on `ch`, so the channel is held until it returns.
    """
    try:
        return await asyncio.shield(send)
    except asyncio.CancelledError:
        pool.hold_until_done(ch, send)
        raise


# The pool for the running event loop: built on first use, and again for a new
# loop, since a lease's waiters are futures of the loop that made them.
_pool: ChannelPool | None = None
_pool_loop: asyncio.AbstractEventLoop | None = None


def get_pool() -> ChannelPool:
    """This loop's pool, built from the settings on first use."""
    global _pool, _pool_loop
    loop = asyncio.get_running_loop()
    if _pool is None or _pool_loop is not loop:
        _pool, _pool_loop = ChannelPool.from_settings(), loop
    return _pool


def snapshot() -> dict[str, Any]:
    """The pool's counts for `/readiness`. Builds no pool: before the first
    submit it describes the one the settings would build, all free."""
    return (_pool or ChannelPool.from_settings()).snapshot()


async def verify_on_ledger() -> None:
    """Read each channel's account once, at boot: one the ledger does not hold is disabled.

    A background task of the lifespan; never on `/readiness`, never Postgres.
    One read per channel on the read profile, each bounded. A channel that
    could not be read stays in the pool (its first submit reads it again); a
    missing one is disabled, with a WARNING naming it, until the next boot.
    Single mode reads nothing.
    """
    pool = get_pool()
    if not pool.fee_bump:
        return
    for ch in pool.channels:
        key = ch.public_key
        try:
            await asyncio.wait_for(asyncio.to_thread(_load_account, key), VERIFY_TIMEOUT_SECONDS)
        except AccountNotFoundException:
            ch.state = "disabled"
            logger.warning(
                "channel account %s does not exist on the ledger: disabled until the next boot", sc._short(key)
            )
        except Exception as e:
            logger.warning(
                "channel account %s could not be checked at boot (%s: %s); left in the pool",
                sc._short(key),
                type(e).__name__,
                e,
            )


def _load_account(public_key: str) -> Account:
    return sc._server().load_account(public_key)


def _reset_for_tests() -> None:
    global _pool, _pool_loop
    _pool, _pool_loop = None, None
