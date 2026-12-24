"""`invoke_with_server_key_async` keeps its contract through the channel pool (S2-22).

Every production backend-signed write (settle, release, seal, rating, refund)
calls it, and none of them changes: the same return shape, the same exception
types, the same hash semantics (the hash of what was sent, now the outer fee
bump's in pool mode). What changes is underneath: in pool mode each call leases
a channel; in single mode the calls go one at a time instead of colliding.
The sync variant, used by scripts only, is serialized too.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest
from stellar_sdk import Keypair
from stellar_sdk.soroban_rpc import GetTransactionStatus
from test_channels_submit import ARGS, CONTRACT, LEDGER_SEQ, FakeRpc

from app.config import settings
from app.stellar import channels
from app.stellar import client as sc


def _keypair(n: int) -> Keypair:
    return Keypair.from_raw_ed25519_seed(bytes([n]) * 32)


PLATFORM = _keypair(1)
CHANNEL_KEYS = [_keypair(n) for n in (11, 12, 13, 14)]


class _Landed:
    status = GetTransactionStatus.SUCCESS
    ledger = 9
    result_meta_xdr = None


class _Missing:
    status = GetTransactionStatus.NOT_FOUND


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Keypair:
    monkeypatch.setattr(settings, "stellar_signing_key", PLATFORM.secret)
    sc._signer_keypair.cache_clear()
    yield PLATFORM
    sc._signer_keypair.cache_clear()


@pytest.fixture
def pool_mode(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> None:
    monkeypatch.setattr(settings, "channel_account_secrets", ",".join(kp.secret for kp in CHANNEL_KEYS))


def _rpc(monkeypatch: pytest.MonkeyPatch, rpc: FakeRpc | None = None, *, lookup: Any = _Landed) -> FakeRpc:
    rpc = rpc or FakeRpc()
    monkeypatch.setattr(sc, "_server", lambda *, submit=False: rpc)
    monkeypatch.setattr(sc, "_get_transaction", lambda tx_hash: lookup())
    return rpc


def _invoke() -> dict[str, Any]:
    return asyncio.run(sc.invoke_with_server_key_async(CONTRACT, "transfer", ARGS))


def test_return_shape_is_unchanged_in_single_mode(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch)

    result = _invoke()

    assert result == {"hash": rpc.sent[0].hash_hex(), "status": "SUCCESS", "ledger": 9, "result": None}


def test_return_shape_is_unchanged_in_pool_mode_with_the_outer_hash(monkeypatch, pool_mode) -> None:
    rpc = _rpc(monkeypatch)

    result = _invoke()

    assert result == {"hash": rpc.sent[0].hash_hex(), "status": "SUCCESS", "ledger": 9, "result": None}
    assert result["hash"] != rpc.sent[0].transaction.inner_transaction_envelope.hash_hex()


def test_poll_timeout_returns_timeout_and_quarantines(monkeypatch, pool_mode) -> None:
    monkeypatch.setattr(sc, "_POLL_BUDGET_SECONDS", 0.05)
    rpc = _rpc(monkeypatch, lookup=_Missing)

    async def go() -> tuple[dict[str, Any], channels.ChannelPool]:
        result = await sc.invoke_with_server_key_async(CONTRACT, "transfer", ARGS)
        return result, channels.get_pool()

    result, pool = asyncio.run(go())

    assert result == {"hash": rpc.sent[0].hash_hex(), "status": "timeout"}
    assert pool.snapshot()["quarantined"] == 1


def test_poll_exception_raises_in_flight_with_outer_hash(monkeypatch, pool_mode) -> None:
    def lost(tx_hash: str) -> Any:
        raise ConnectionError("rpc gone mid-poll")

    rpc = _rpc(monkeypatch)
    monkeypatch.setattr(sc, "_get_transaction", lost)

    with pytest.raises(sc.InFlightError) as caught:
        _invoke()

    assert caught.value.tx_hash == rpc.sent[0].hash_hex()


def test_a_refused_submit_is_still_not_submitted(monkeypatch, platform) -> None:
    _rpc(monkeypatch, FakeRpc(reject="HostError: Error(Contract, #7)\n\nEvent log"))

    with pytest.raises(sc.ContractError) as caught:
        _invoke()

    assert caught.value.code == 7


def test_twelve_concurrent_invokes_on_four_channels_never_share_a_sequence(monkeypatch, pool_mode) -> None:
    rpc = _rpc(monkeypatch)

    def landing(tx_hash: str) -> Any:
        time.sleep(0.01)  # a ledger's worth of overlap, scaled down
        return _Landed()

    monkeypatch.setattr(sc, "_get_transaction", landing)

    async def go() -> list[dict[str, Any]]:
        return await asyncio.gather(*(sc.invoke_with_server_key_async(CONTRACT, "transfer", ARGS) for _ in range(12)))

    results = asyncio.run(go())

    assert [r["status"] for r in results] == ["SUCCESS"] * 12
    pairs = [
        (
            e.transaction.inner_transaction_envelope.transaction.source.account_id,
            e.transaction.inner_transaction_envelope.transaction.sequence,
        )
        for e in rpc.sent
    ]
    assert len(pairs) == 12
    assert len(set(pairs)) == 12
    assert {source for source, _ in pairs} == {kp.public_key for kp in CHANNEL_KEYS}
    # One ledger read per channel; every later sequence came from the cache.
    assert sorted(rpc.loads) == sorted(kp.public_key for kp in CHANNEL_KEYS)
    assert {seq for _, seq in pairs} == {LEDGER_SEQ + n for n in (1, 2, 3)}


class _CountingRpc(FakeRpc):
    """Counts the submits between a send and the end of its poll."""

    def __init__(self) -> None:
        super().__init__()
        self.lock = threading.Lock()
        self.open = 0
        self.most = 0

    def send_transaction(self, envelope: Any) -> Any:
        with self.lock:
            self.open += 1
            self.most = max(self.most, self.open)
        return super().send_transaction(envelope)

    def landed(self, tx_hash: str) -> Any:
        time.sleep(0.005)
        with self.lock:
            self.open -= 1
        return _Landed()


def test_single_mode_serializes_send_and_poll(monkeypatch, platform) -> None:
    rpc = _CountingRpc()
    _rpc(monkeypatch, rpc)
    monkeypatch.setattr(sc, "_get_transaction", rpc.landed)

    async def go() -> list[dict[str, Any]]:
        return await asyncio.gather(*(sc.invoke_with_server_key_async(CONTRACT, "transfer", ARGS) for _ in range(4)))

    results = asyncio.run(go())

    assert [r["status"] for r in results] == ["SUCCESS"] * 4
    assert rpc.most == 1


def test_single_mode_still_loads_the_account_every_submit(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch)

    for _ in range(3):
        _invoke()

    assert rpc.loads == [PLATFORM.public_key] * 3
    # No fee bump, no channel: the platform account's own envelope.
    assert {e.transaction.source.account_id for e in rpc.sent} == {PLATFORM.public_key}


def test_the_sync_variant_runs_one_submit_at_a_time(monkeypatch, platform) -> None:
    rpc = _CountingRpc()
    _rpc(monkeypatch, rpc)
    monkeypatch.setattr(sc, "_get_transaction", rpc.landed)
    results: list[dict[str, Any]] = []

    def submit() -> None:
        results.append(sc.invoke_with_server_key(CONTRACT, "transfer", ARGS))

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert [r["status"] for r in results] == ["SUCCESS"] * 4
    assert rpc.most == 1
