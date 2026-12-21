"""Channel accounts: one sequence source per in-flight backend-signed transaction (S2-22).

Every backend-signed transaction (settle, release, seal, rating, refund) used
to take its sequence number from the one platform account, so two submits at
once read the same number and the network refused one of them. With
CHANNEL_ACCOUNT_SECRETS set, each transaction instead leases a channel account
of its own for its sequence number, from the build until its poll ends.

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
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from stellar_sdk import Keypair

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

ChannelState = Literal["free", "busy", "quarantined", "disabled"]


class ChannelBusyError(sc.NotSubmittedError):
    """No channel account came free in time. Raised before anything is built."""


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
        except sc.NotSubmittedError:  # single mode with no usable signing key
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


def _reset_for_tests() -> None:
    global _pool, _pool_loop
    _pool, _pool_loop = None, None
