"""The channel account pool (S2-22): leases, quarantine and the readiness snapshot.

One transaction per channel at a time, held from the build through the poll; a
channel whose transaction may still land is kept out until it provably cannot;
a channel the network reports occupied is backed off and another is leased.
Pure asyncio: nothing here builds, signs or sends a transaction.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.config import settings
from app.stellar import channels
from app.stellar import client as sc


def _keypair(n: int) -> Keypair:
    return Keypair.from_raw_ed25519_seed(bytes([n]) * 32)


PLATFORM = _keypair(1)
CHANNEL_KEYS = [_keypair(n) for n in (11, 12, 13, 14)]


def _short(public_key: str) -> str:
    return f"{public_key[:6]}…{public_key[-4:]}"


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Keypair:
    monkeypatch.setattr(settings, "stellar_signing_key", PLATFORM.secret)
    sc._signer_keypair.cache_clear()
    yield PLATFORM
    sc._signer_keypair.cache_clear()


def _pool(monkeypatch: pytest.MonkeyPatch, size: int) -> channels.ChannelPool:
    monkeypatch.setattr(settings, "channel_account_secrets", ",".join(kp.secret for kp in CHANNEL_KEYS[:size]))
    return channels.ChannelPool.from_settings()


class _Clock:
    """`time.time` as the channels module reads it, moved by hand."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1_800_000_000.0
        monkeypatch.setattr(channels.time, "time", lambda: self.now)


def _soon(seconds: float = 5.0) -> float:
    return time.monotonic() + seconds


# ── one transaction per channel ─────────────────────────────────


def test_one_lease_per_channel_at_a_time(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    pool = _pool(monkeypatch, 2)
    busy: set[str] = set()
    most = 0

    async def submit() -> None:
        nonlocal most
        async with pool.lease(_soon()) as ch:
            assert ch.public_key not in busy
            busy.add(ch.public_key)
            most = max(most, len(busy))
            await asyncio.sleep(0.01)
            busy.discard(ch.public_key)

    async def go() -> None:
        await asyncio.gather(*(submit() for _ in range(5)))

    asyncio.run(go())

    assert most == 2
    assert [ch.state for ch in pool.channels] == ["free", "free"]


def test_leases_rotate_across_the_channels(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    pool = _pool(monkeypatch, 3)
    used: list[str] = []

    async def go() -> None:
        for _ in range(4):
            async with pool.lease(_soon()) as ch:
                used.append(ch.public_key)

    asyncio.run(go())

    keys = [kp.public_key for kp in CHANNEL_KEYS[:3]]
    assert used == [*keys, keys[0]]


def test_lease_waits_on_the_loop_not_in_a_thread(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    pool = _pool(monkeypatch, 1)

    async def no_thread(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a lease waited in a worker thread")

    monkeypatch.setattr(asyncio, "to_thread", no_thread)
    order: list[str] = []

    async def holder(held: asyncio.Event) -> None:
        async with pool.lease(_soon()):
            held.set()
            await asyncio.sleep(0.02)
            order.append("first released")

    async def waiter() -> None:
        async with pool.lease(_soon()):
            order.append("second leased")

    async def go() -> None:
        held = asyncio.Event()
        first = asyncio.create_task(holder(held))
        await held.wait()
        await waiter()
        await first

    asyncio.run(go())

    assert order == ["first released", "second leased"]


def test_lease_gives_up_with_channel_busy_error_after_the_wait(
    monkeypatch: pytest.MonkeyPatch, platform: Keypair
) -> None:
    pool = _pool(monkeypatch, 1)

    async def go() -> None:
        async with pool.lease(_soon()):
            await pool.lease(time.monotonic() + 0.05).__aenter__()

    with pytest.raises(channels.ChannelBusyError) as caught:
        asyncio.run(go())

    # Raised before anything is built: a caller treats it as nothing sent.
    assert isinstance(caught.value, sc.NotSubmittedError)
    assert pool.channels[0].state == "free"


def test_the_lease_wait_covers_more_than_two_full_submits() -> None:
    # A submit and its poll hold a channel for at most about 35 s; the wait
    # must outlast two of them, or a burst turns into refusals.
    assert channels.LEASE_WAIT_SECONDS >= 2 * (channels.INNER_TIMEOUT_SECONDS + 5)


# ── quarantine and back-off ─────────────────────────────────────


def test_a_timed_out_channel_is_skipped_until_its_transaction_cannot_land(
    monkeypatch: pytest.MonkeyPatch, platform: Keypair
) -> None:
    clock = _Clock(monkeypatch)
    pool = _pool(monkeypatch, 2)
    first, second = pool.channels
    first.next_seq = 42
    built_at = clock.now

    pool.quarantine(first, built_at)

    async def lease_once() -> channels.Channel:
        async with pool.lease(_soon()) as ch:
            return ch

    assert asyncio.run(lease_once()) is second
    clock.now = built_at + channels.INNER_TIMEOUT_SECONDS + channels.QUARANTINE_MARGIN_SECONDS - 1
    assert asyncio.run(lease_once()) is second
    clock.now = built_at + channels.INNER_TIMEOUT_SECONDS + channels.QUARANTINE_MARGIN_SECONDS + 1
    assert asyncio.run(lease_once()) is first
    # Its sequence is re-read from the ledger on its next build.
    assert first.next_seq is None


def test_an_occupied_channel_is_backed_off_for_ten_seconds(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    clock = _Clock(monkeypatch)
    pool = _pool(monkeypatch, 2)
    first = pool.channels[0]
    first.next_seq = 7

    pool.back_off(first)

    assert channels.OCCUPIED_BACKOFF_SECONDS == 10.0
    assert first.state == "quarantined"
    assert first.quarantined_until == clock.now + 10.0
    assert first.next_seq is None
    assert pool.snapshot()["quarantined"] == 1
    clock.now += 10.5
    assert pool.snapshot()["quarantined"] == 0
    assert pool.snapshot()["free"] == 2


def test_every_channel_backed_off_waits_on_the_loop_then_leases(
    monkeypatch: pytest.MonkeyPatch, platform: Keypair
) -> None:
    monkeypatch.setattr(channels, "OCCUPIED_BACKOFF_SECONDS", 0.05)
    pool = _pool(monkeypatch, 1)
    pool.back_off(pool.channels[0])

    async def go() -> float:
        started = time.monotonic()
        async with pool.lease(_soon()) as ch:
            assert ch is pool.channels[0]
        return time.monotonic() - started

    waited = asyncio.run(go())

    assert 0.03 <= waited < 1.0


def test_a_backed_off_channel_comes_back_after_the_lease_moved_on(
    monkeypatch: pytest.MonkeyPatch, platform: Keypair
) -> None:
    monkeypatch.setattr(channels, "OCCUPIED_BACKOFF_SECONDS", 0.05)
    pool = _pool(monkeypatch, 2)
    used: list[channels.Channel] = []

    async def go() -> None:
        async with pool.lease(_soon()) as ch:
            used.append(ch)
            pool.back_off(ch)
        async with pool.lease(_soon()) as ch:
            used.append(ch)
        await asyncio.sleep(0.06)
        async with pool.lease(_soon()) as ch:
            used.append(ch)

    asyncio.run(go())

    assert used == [pool.channels[0], pool.channels[1], pool.channels[0]]
    assert [ch.state for ch in pool.channels] == ["free", "free"]


def test_a_channel_held_by_an_abandoned_send_waits_for_it(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    # A cancelled caller leaves its send running in a worker thread: the
    # channel is held until that send returns, then quarantined from then on.
    clock = _Clock(monkeypatch)
    pool = _pool(monkeypatch, 1)
    ch = pool.channels[0]

    async def go() -> None:
        send: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        async with pool.lease(_soon()):
            pool.hold_until_done(ch, send)
        assert ch.state == "quarantined"
        assert pool.snapshot()["quarantined"] == 1
        clock.now += 3600
        assert pool.snapshot()["quarantined"] == 1  # still held, however long the send takes
        send.set_exception(ConnectionError("the send it was waiting on failed"))
        await asyncio.sleep(0)

    asyncio.run(go())

    assert ch.quarantined_until == clock.now + channels.INNER_TIMEOUT_SECONDS + channels.QUARANTINE_MARGIN_SECONDS
    assert ch.next_seq is None


def test_every_channel_disabled_refuses_at_once(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    pool = _pool(monkeypatch, 2)
    for ch in pool.channels:
        ch.state = "disabled"

    async def go() -> None:
        async with pool.lease(_soon(60)):
            pass

    started = time.monotonic()
    with pytest.raises(channels.ChannelBusyError, match="disabled"):
        asyncio.run(go())
    assert time.monotonic() - started < 1.0


# ── single mode ─────────────────────────────────────────────────


def test_empty_secrets_is_single_mode_without_fee_bump(platform: Keypair) -> None:
    pool = channels.ChannelPool.from_settings()

    assert pool.fee_bump is False
    assert len(pool.channels) == 1
    assert pool.snapshot() == {
        "mode": "single",
        "size": 1,
        "free": 1,
        "busy": 0,
        "quarantined": 0,
        "resyncs_total": 0,
        "switches_total": 0,
        "accounts": [_short(PLATFORM.public_key)],
    }


def test_single_mode_without_a_signing_key_lists_no_account() -> None:
    assert channels.ChannelPool.from_settings().snapshot()["accounts"] == []


def test_single_mode_still_admits_one_submit_at_a_time(platform: Keypair) -> None:
    pool = channels.ChannelPool.from_settings()
    inside = 0
    most = 0

    async def submit() -> None:
        nonlocal inside, most
        async with pool.lease(_soon()):
            inside += 1
            most = max(most, inside)
            await asyncio.sleep(0.005)
            inside -= 1

    async def go() -> None:
        await asyncio.gather(*(submit() for _ in range(4)))

    asyncio.run(go())

    assert most == 1


# ── the snapshot and the module's pool ──────────────────────────


def test_snapshot_counts_states(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    clock = _Clock(monkeypatch)
    pool = _pool(monkeypatch, 4)
    busy, held, disabled, free = pool.channels
    busy.state = "busy"
    pool.quarantine(held, clock.now)
    disabled.state = "disabled"
    free.resyncs = 2
    busy.resyncs = 1
    pool.switches = 3

    assert pool.snapshot() == {
        "mode": "pool",
        "size": 4,
        "free": 1,
        "busy": 1,
        "quarantined": 1,
        "resyncs_total": 3,
        "switches_total": 3,
        "accounts": [_short(kp.public_key) for kp in CHANNEL_KEYS],
    }


def test_the_module_snapshot_never_builds_the_pool(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    _pool(monkeypatch, 2)

    assert channels.snapshot()["mode"] == "pool"
    assert channels._pool is None


def test_one_pool_per_event_loop(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    _pool(monkeypatch, 2)

    async def twice() -> tuple[channels.ChannelPool, channels.ChannelPool]:
        return channels.get_pool(), channels.get_pool()

    first, again = asyncio.run(twice())
    other, _ = asyncio.run(twice())

    assert first is again
    assert other is not first
    assert channels.snapshot() == other.snapshot()


# ── the boot check ──────────────────────────────────────────────


class _Ledger:
    """The read server's `load_account`: accounts that exist, are missing, or fail."""

    def __init__(
        self,
        *,
        missing: set[str] = frozenset(),
        failing: set[str] = frozenset(),
        hung: threading.Event | None = None,
    ):
        self.missing = missing
        self.failing = failing
        # Set: every read hangs until the event is released.
        self.hung = hung
        self.read: list[str] = []

    def load_account(self, account_id: str) -> Any:
        from stellar_sdk import Account
        from stellar_sdk.exceptions import AccountNotFoundException

        self.read.append(account_id)
        if self.hung is not None:
            self.hung.wait(timeout=10)
        if account_id in self.missing:
            raise AccountNotFoundException(account_id)
        if account_id in self.failing:
            raise ConnectionError("rpc unreachable")
        return Account(account_id, 1)


def _boot_check(monkeypatch: pytest.MonkeyPatch, ledger: _Ledger) -> channels.ChannelPool:
    def server(*, submit: bool = False) -> _Ledger:
        assert not submit, "the boot check is a read"
        return ledger

    monkeypatch.setattr(sc, "_server", server)

    async def go() -> channels.ChannelPool:
        await channels.verify_on_ledger()
        return channels.get_pool()

    return asyncio.run(go())


def test_boot_check_disables_a_channel_the_ledger_does_not_hold(
    monkeypatch: pytest.MonkeyPatch, platform: Keypair, caplog: pytest.LogCaptureFixture
) -> None:
    _pool(monkeypatch, 3)
    gone = CHANNEL_KEYS[1].public_key
    ledger = _Ledger(missing={gone})

    with caplog.at_level("WARNING", logger="app.stellar.channels"):
        pool = _boot_check(monkeypatch, ledger)

    assert ledger.read == [kp.public_key for kp in CHANNEL_KEYS[:3]]
    assert [ch.state for ch in pool.channels] == ["free", "disabled", "free"]
    [line] = [r.getMessage() for r in caplog.records]
    assert _short(gone) in line
    assert "disabled" in line


def test_boot_check_leaves_an_unreadable_channel_in_the_pool(
    monkeypatch: pytest.MonkeyPatch, platform: Keypair, caplog: pytest.LogCaptureFixture
) -> None:
    _pool(monkeypatch, 2)

    with caplog.at_level("WARNING", logger="app.stellar.channels"):
        pool = _boot_check(monkeypatch, _Ledger(failing={CHANNEL_KEYS[0].public_key}))

    assert [ch.state for ch in pool.channels] == ["free", "free"]
    assert [_short(CHANNEL_KEYS[0].public_key) in r.getMessage() for r in caplog.records] == [True]


def test_boot_check_is_bounded_per_channel(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    """A read that never answers costs its channel the timeout, no more: the
    check moves on with the read still hanging, and leaves the channel in."""
    monkeypatch.setattr(channels, "VERIFY_TIMEOUT_SECONDS", 0.01)
    _pool(monkeypatch, 2)
    hung = threading.Event()
    ledger = _Ledger(hung=hung)
    monkeypatch.setattr(sc, "_server", lambda *, submit=False: ledger)

    async def go() -> tuple[list[str], list[str]]:
        await channels.verify_on_ledger()
        # Both reads were started and neither has answered, yet the check is done.
        read, states = list(ledger.read), [ch.state for ch in channels.get_pool().channels]
        hung.set()
        return read, states

    read, states = asyncio.run(go())

    assert read == [kp.public_key for kp in CHANNEL_KEYS[:2]]
    assert states == ["free", "free"]


def test_boot_check_reads_nothing_in_single_mode(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    ledger = _Ledger()

    pool = _boot_check(monkeypatch, ledger)

    assert pool.mode == "single"
    assert ledger.read == []


def test_single_mode_with_a_signing_key_that_does_not_parse_lists_no_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def does_not_parse() -> str:
        raise RuntimeError("STELLAR_SIGNING_KEY must be an S… secret")

    monkeypatch.setattr(sc, "signer_public_key", does_not_parse)

    assert channels.ChannelPool.from_settings().snapshot()["accounts"] == []


# ── /readiness ──────────────────────────────────────────────────


def test_readiness_shows_the_pool_from_memory(monkeypatch: pytest.MonkeyPatch, platform: Keypair, client) -> None:
    """Pool mode before any submit: every channel free, keys shortened, and no
    ledger or database read on the probe's path (the boot check is a
    background task and the hermetic suite's RPC refuses it)."""
    _pool(monkeypatch, 4)
    import asyncpg

    def no_database(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("/readiness touched the database")

    monkeypatch.setattr(asyncpg, "connect", no_database)
    monkeypatch.setattr(asyncpg, "create_pool", no_database)

    body = client.get("/readiness").json()

    assert body["channels"] == {
        "mode": "pool",
        "size": 4,
        "free": 4,
        "busy": 0,
        "quarantined": 0,
        "resyncs_total": 0,
        "switches_total": 0,
        "accounts": [_short(kp.public_key) for kp in CHANNEL_KEYS],
    }
    assert all(kp.secret not in str(body) for kp in CHANNEL_KEYS)


def test_boot_starts_the_channel_check_only_with_channels(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    checked: list[str] = []

    async def check() -> None:
        checked.append("checked")

    monkeypatch.setattr(channels, "verify_on_ledger", check)
    with TestClient(app):
        pass
    assert checked == []

    _pool(monkeypatch, 2)
    with TestClient(app):
        pass
    assert checked == ["checked"]
