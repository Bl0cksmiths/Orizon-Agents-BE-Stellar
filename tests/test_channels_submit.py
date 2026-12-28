"""Fee-bumped submission from a channel account (S2-22).

The inner transaction takes its sequence number from a leased channel and keeps
the platform key as the invoke operation's source; the platform key pays and
signs the fee bump around it. A fake Soroban RPC records every envelope, and
prepares each one the way the SDK assembles a real simulation, so the fee and
signature checks run on the real shapes. Nothing reaches a network.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

import pytest
from stellar_sdk import Account, Keypair, SorobanDataBuilder, StrKey, scval
from stellar_sdk import xdr as stellar_xdr
from stellar_sdk.base_soroban_server import _assemble_transaction
from stellar_sdk.exceptions import PrepareTransactionException
from stellar_sdk.fee_bump_transaction_envelope import FeeBumpTransactionEnvelope
from stellar_sdk.soroban_rpc import SendTransactionStatus, SimulateTransactionResponse

from app.config import settings
from app.stellar import channels
from app.stellar import client as sc


def _keypair(n: int) -> Keypair:
    return Keypair.from_raw_ed25519_seed(bytes([n]) * 32)


PLATFORM = _keypair(1)
ARBITER = _keypair(3)
CHANNEL_KEYS = [_keypair(n) for n in (11, 12, 13, 14)]
CONTRACT = StrKey.encode_contract(b"\x07" * 32)
RESOURCE_FEE = 11_717
LEDGER_SEQ = 4_000_000_000
ARGS = [scval.to_address(PLATFORM.public_key), scval.to_int128(1)]

Code = stellar_xdr.TransactionResultCode


def _result(code: stellar_xdr.TransactionResultCode, *, inner: stellar_xdr.TransactionResultCode | None = None) -> str:
    """A `TransactionResult` XDR as `sendTransaction` returns it on ERROR."""
    pair = None
    if inner is not None:
        pair = stellar_xdr.InnerTransactionResultPair(
            transaction_hash=stellar_xdr.Hash(b"\x00" * 32),
            result=stellar_xdr.InnerTransactionResult(
                fee_charged=stellar_xdr.Int64(100),
                result=stellar_xdr.InnerTransactionResultResult(code=inner),
                ext=stellar_xdr.InnerTransactionResultExt(0),
            ),
        )
    return stellar_xdr.TransactionResult(
        fee_charged=stellar_xdr.Int64(200),
        result=stellar_xdr.TransactionResultResult(code=code, inner_result_pair=pair),
        ext=stellar_xdr.TransactionResultExt(0),
    ).to_xdr()


class _Sent:
    def __init__(self, status: SendTransactionStatus, tx_hash: str, error_result_xdr: str | None) -> None:
        self.status = status
        self.hash = tx_hash
        self.error_result_xdr = error_result_xdr


PENDING = (SendTransactionStatus.PENDING, None)


class FakeRpc:
    """A Soroban RPC for the submit path: ledger sequence numbers per account,
    a simulation that assembles like the SDK's, and scripted send answers."""

    def __init__(self, answers: list[Any] | None = None, *, reject: str | None = None) -> None:
        self.answers = list(answers or [])
        self.reject = reject
        self.ledger_seq: dict[str, int] = {}
        self.loads: list[str] = []
        self.prepared: list[Any] = []
        self.sent: list[FeeBumpTransactionEnvelope] = []

    def load_account(self, account_id: str) -> Account:
        self.loads.append(account_id)
        return Account(account_id, self.ledger_seq.get(account_id, LEDGER_SEQ))

    def prepare_transaction(self, tx: Any) -> Any:
        self.prepared.append(tx)
        if self.reject is not None:
            response = SimulateTransactionResponse.model_validate({"error": self.reject, "latestLedger": 1})
            raise PrepareTransactionException("simulation failed", response)
        simulation = SimulateTransactionResponse.model_validate(
            {
                "transactionData": SorobanDataBuilder().set_resource_fee(RESOURCE_FEE).build().to_xdr(),
                "minResourceFee": RESOURCE_FEE,
                "results": [{"auth": [], "xdr": scval.to_void().to_xdr()}],
                "latestLedger": 1,
            }
        )
        return _assemble_transaction(tx, simulation)

    def send_transaction(self, envelope: FeeBumpTransactionEnvelope) -> _Sent:
        self.sent.append(envelope)
        answer = self.answers.pop(0) if self.answers else PENDING
        if isinstance(answer, Exception):
            raise answer
        status, error = answer
        return _Sent(status, envelope.hash_hex(), error)


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Keypair:
    monkeypatch.setattr(settings, "stellar_signing_key", PLATFORM.secret)
    sc._signer_keypair.cache_clear()
    yield PLATFORM
    sc._signer_keypair.cache_clear()


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch, platform: Keypair) -> channels.ChannelPool:
    monkeypatch.setattr(settings, "channel_account_secrets", ",".join(kp.secret for kp in CHANNEL_KEYS))
    return channels.ChannelPool.from_settings()


def _rpc(monkeypatch: pytest.MonkeyPatch, rpc: FakeRpc) -> FakeRpc:
    monkeypatch.setattr(sc, "_server", lambda *, submit=False: rpc)
    return rpc


def _verifies(kp: Keypair, envelope: Any) -> bool:
    """Whether `envelope` carries a signature by `kp` over its own hash."""
    digest = envelope.hash()
    for sig in envelope.signatures:
        if sig.signature_hint == kp.signature_hint():
            try:
                kp.verify(digest, sig.signature)
                return True
            except Exception:
                continue
    return False


def _send(ch: channels.Channel, **kwargs: Any) -> tuple[str, float]:
    return channels.send_on_channel(ch, CONTRACT, "transfer", ARGS, **kwargs)


# ── the transaction's shape ─────────────────────────────────────


def test_inner_source_is_the_channel_and_op_source_is_the_platform(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    ch = pool.channels[0]

    _send(ch)

    [envelope] = rpc.sent
    inner = envelope.transaction.inner_transaction_envelope.transaction
    assert inner.source.account_id == ch.public_key
    assert inner.sequence == LEDGER_SEQ + 1
    [op] = inner.operations
    assert op.source.account_id == PLATFORM.public_key


def test_op_source_is_always_set_so_auth_stays_source_account(monkeypatch, pool) -> None:
    """With the op source left unset it defaults to the channel, and every
    `require_auth` on the platform then needs a signed address-credential auth
    entry (simulated on testnet: 75 times the resource fee). Checked on what
    was SENT, after prepare, not on the build."""
    rpc = _rpc(monkeypatch, FakeRpc())

    for ch in pool.channels:
        _send(ch)

    for envelope in rpc.sent:
        [op] = envelope.transaction.inner_transaction_envelope.transaction.operations
        assert op.source is not None
        assert op.source.account_id == PLATFORM.public_key


def test_inner_is_signed_by_channel_and_platform_and_outer_by_platform(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    ch = pool.channels[1]

    _send(ch)

    [envelope] = rpc.sent
    inner = envelope.transaction.inner_transaction_envelope
    assert len(inner.signatures) == 2
    assert _verifies(CHANNEL_KEYS[1], inner)
    assert _verifies(PLATFORM, inner)
    assert len(envelope.signatures) == 1
    assert _verifies(PLATFORM, envelope)
    assert envelope.transaction.fee_source.account_id == PLATFORM.public_key


def test_auth_signer_is_op_source_and_inner_signer(monkeypatch, pool) -> None:
    """An arbiter's `resolve` (S2-31): the arbiter is the operation's source
    and signs the inner envelope; the platform still pays and signs the bump."""
    rpc = _rpc(monkeypatch, FakeRpc())

    _send(pool.channels[0], op_signer=ARBITER)

    [envelope] = rpc.sent
    inner = envelope.transaction.inner_transaction_envelope
    [op] = inner.transaction.operations
    assert op.source.account_id == ARBITER.public_key
    assert _verifies(CHANNEL_KEYS[0], inner)
    assert _verifies(ARBITER, inner)
    assert not _verifies(PLATFORM, inner)
    assert _verifies(PLATFORM, envelope)
    assert envelope.transaction.fee_source.account_id == PLATFORM.public_key


def test_outer_fee_is_base_times_two_plus_resource_fee(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())

    _send(pool.channels[0])

    [envelope] = rpc.sent
    assert envelope.transaction.fee == channels.FEE_BUMP_BASE_FEE * 2 + RESOURCE_FEE
    # The inner transaction keeps today's fee: 100 plus the resource fee.
    assert envelope.transaction.inner_transaction_envelope.transaction.fee == 100 + RESOURCE_FEE


def test_fee_bump_base_fee_is_the_network_base_fee() -> None:
    assert channels.FEE_BUMP_BASE_FEE == 100


def test_inner_keeps_the_30_second_validity_window(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())

    _, built_at = _send(pool.channels[0])

    bounds = rpc.sent[0].transaction.inner_transaction_envelope.transaction.preconditions.time_bounds
    assert channels.INNER_TIMEOUT_SECONDS == 30
    # set_timeout truncates the clock to whole seconds, so the last valid
    # moment is never later than built_at + 30 (plus the build's own instant).
    assert built_at + 29 < bounds.max_time <= built_at + 30.5


def test_returned_hash_is_the_fee_bump_hash(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())

    tx_hash, _ = _send(pool.channels[0])

    [envelope] = rpc.sent
    assert tx_hash == envelope.hash_hex()
    assert tx_hash != envelope.transaction.inner_transaction_envelope.hash_hex()


def test_sequence_cache_skips_load_account_on_the_second_submit(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    ch = pool.channels[0]

    _send(ch)
    _send(ch)

    assert rpc.loads == [ch.public_key]
    sequences = [e.transaction.inner_transaction_envelope.transaction.sequence for e in rpc.sent]
    assert sequences == [LEDGER_SEQ + 1, LEDGER_SEQ + 2]
    assert ch.next_seq == LEDGER_SEQ + 3


# ── what may and may not be in flight ───────────────────────────


def test_duplicate_is_already_submitted_with_outer_hash(monkeypatch, pool) -> None:
    """DUPLICATE: these exact bytes are already pending (stage C's twin from a
    second process), so the hash goes back to be polled and the sequence
    number counts as used, as after PENDING."""
    rpc = _rpc(monkeypatch, FakeRpc([(SendTransactionStatus.DUPLICATE, None)]))
    ch = pool.channels[0]

    tx_hash, _ = _send(ch)

    [envelope] = rpc.sent
    assert tx_hash == envelope.hash_hex()
    assert ch.next_seq == LEDGER_SEQ + 2


def test_send_exception_is_in_flight_with_outer_hash(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([ConnectionError("the connection dropped after the send")]))

    with pytest.raises(sc.InFlightError) as caught:
        _send(pool.channels[0])

    assert caught.value.tx_hash == rpc.sent[0].hash_hex()
    assert isinstance(caught.value.__cause__, ConnectionError)


def test_a_refusal_that_is_neither_sequence_nor_occupancy_is_not_retried(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([(SendTransactionStatus.ERROR, _result(Code.txBAD_AUTH))]))

    with pytest.raises(sc.NotSubmittedError):
        _send(pool.channels[0])

    assert len(rpc.sent) == 1


def test_a_load_account_failure_is_not_submitted(monkeypatch, pool) -> None:
    rpc = FakeRpc()

    def unreachable(account_id: str) -> Account:
        raise ConnectionError("rpc unreachable while loading the channel")

    rpc.load_account = unreachable  # type: ignore[method-assign]
    _rpc(monkeypatch, rpc)

    with pytest.raises(sc.NotSubmittedError, match="load_account failed"):
        _send(pool.channels[0])

    assert rpc.sent == []


# ── the simulation's refusals, as `_send_server_signed` maps them ───


def test_contract_error_at_prepare_keeps_the_cached_sequence(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc(reject="HostError: Error(Contract, #7)\n\nEvent log"))
    ch = pool.channels[0]
    ch.next_seq = LEDGER_SEQ + 5

    with pytest.raises(sc.ContractError) as caught:
        _send(ch)

    assert caught.value.code == 7
    assert ch.next_seq == LEDGER_SEQ + 5
    assert rpc.sent == []


def test_a_host_simulation_failure_is_not_submitted_and_not_a_contract_error(monkeypatch, pool) -> None:
    _rpc(monkeypatch, FakeRpc(reject="HostError: Error(Budget, ExceededLimit)"))

    with pytest.raises(sc.NotSubmittedError, match="prepare failed") as caught:
        _send(pool.channels[0])

    assert not isinstance(caught.value, sc.ContractError)


def test_a_contract_code_below_the_head_is_not_the_failure(monkeypatch, pool) -> None:
    _rpc(monkeypatch, FakeRpc(reject="transaction simulation failed; see Error(Contract, #7) in log"))

    with pytest.raises(sc.NotSubmittedError) as caught:
        _send(pool.channels[0])

    assert not isinstance(caught.value, sc.ContractError)


# ── observability ───────────────────────────────────────────────


def test_the_submit_span_names_the_channel_the_signer_and_the_outer_hash(monkeypatch, pool, caplog) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    ch = pool.channels[2]

    with caplog.at_level(logging.DEBUG, logger="app.stellar"):
        tx_hash, _ = _send(ch)

    [line] = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("[stellar.rpc] submit") and "ok" in r.getMessage()
    ]
    assert f"signer={sc._short(PLATFORM.public_key)}" in line
    assert f"channel={sc._short(ch.public_key)}" in line
    assert "stage=pending" in line
    assert f"tx={tx_hash}" in line
    inner = rpc.sent[0].transaction.inner_transaction_envelope.hash_hex()
    assert inner not in line
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG and inner in r.getMessage()]
    assert len(debug) == 1


def test_a_failed_submit_names_the_stage_it_died_in(monkeypatch, pool, caplog) -> None:
    _rpc(monkeypatch, FakeRpc(reject="HostError: Error(Budget, ExceededLimit)"))

    with caplog.at_level(logging.ERROR, logger="app.stellar"), pytest.raises(sc.NotSubmittedError):
        _send(pool.channels[0])

    [line] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "stage=prepare" in line
    assert f"channel={sc._short(pool.channels[0].public_key)}" in line


def test_the_inner_window_is_built_at_send_time_not_lease_time(monkeypatch, pool) -> None:
    # The validity window starts at the build, after any wait for the lease.
    _rpc(monkeypatch, FakeRpc())
    before = time.time()

    _, built_at = _send(pool.channels[0])

    assert before <= built_at <= time.time()


# ── a stale sequence number: resync this channel and rebuild ────


@pytest.mark.parametrize(
    "refusal",
    [_result(Code.txFEE_BUMP_INNER_FAILED, inner=Code.txBAD_SEQ), _result(Code.txBAD_SEQ)],
    ids=["inner", "outer"],
)
def test_bad_seq_resyncs_and_retries_then_succeeds(monkeypatch, pool, refusal, caplog) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([(SendTransactionStatus.ERROR, refusal), PENDING]))
    ch = pool.channels[0]
    ch.next_seq = LEDGER_SEQ - 3  # cached before another process moved the account on
    rpc.ledger_seq[ch.public_key] = LEDGER_SEQ

    with caplog.at_level(logging.INFO, logger="app.stellar"):
        tx_hash, _ = _send(ch)

    assert rpc.loads == [ch.public_key]
    assert ch.resyncs == 1
    sequences = [e.transaction.inner_transaction_envelope.transaction.sequence for e in rpc.sent]
    assert sequences == [LEDGER_SEQ - 3, LEDGER_SEQ + 1]
    assert tx_hash == rpc.sent[1].hash_hex()
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[stellar.rpc] submit")]
    assert "retry=bad_seq" in line


def test_bad_seq_three_times_raises_not_submitted(monkeypatch, pool) -> None:
    bad_seq = (SendTransactionStatus.ERROR, _result(Code.txFEE_BUMP_INNER_FAILED, inner=Code.txBAD_SEQ))
    rpc = _rpc(monkeypatch, FakeRpc([bad_seq] * 3))
    ch = pool.channels[0]

    with pytest.raises(sc.NotSubmittedError, match="submit failed"):
        _send(ch)

    assert len(rpc.sent) == channels.MAX_SEQ_RETRIES + 1
    assert ch.resyncs == channels.MAX_SEQ_RETRIES
    # Re-read from the ledger on the next lease, not trusted.
    assert ch.next_seq is None


def test_an_unreadable_refusal_is_not_retried(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([(SendTransactionStatus.ERROR, "not-xdr")]))

    with pytest.raises(sc.NotSubmittedError):
        _send(pool.channels[0])

    assert len(rpc.sent) == 1
    assert pool.channels[0].resyncs == 0


# ── single mode: the platform account, as `_send_server_signed` sends it ──


def test_single_mode_with_an_auth_signer_sets_the_op_source_and_both_sign(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())

    sc._send_server_signed(CONTRACT, "resolve", ARGS, op_signer=ARBITER)

    [envelope] = rpc.sent
    [op] = envelope.transaction.operations
    assert envelope.transaction.source.account_id == PLATFORM.public_key
    assert op.source.account_id == ARBITER.public_key
    assert len(envelope.signatures) == 2
    assert _verifies(PLATFORM, envelope)
    assert _verifies(ARBITER, envelope)


def test_single_mode_without_an_auth_signer_is_todays_envelope(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())

    sc._send_server_signed(CONTRACT, "transfer", ARGS)

    [envelope] = rpc.sent
    [op] = envelope.transaction.operations
    assert op.source is None
    assert len(envelope.signatures) == 1
    assert _verifies(PLATFORM, envelope)


def test_single_mode_never_signs_twice_with_the_platform_key(monkeypatch, platform) -> None:
    # A duplicate signature is refused by the network (txBAD_AUTH_EXTRA).
    rpc = _rpc(monkeypatch, FakeRpc())

    sc._send_server_signed(CONTRACT, "submit", ARGS, op_signer=PLATFORM)

    [envelope] = rpc.sent
    assert envelope.transaction.operations[0].source is None
    assert len(envelope.signatures) == 1


# ── the entry point: lease, send, poll, and what happens to the channel ──


def _poll(monkeypatch: pytest.MonkeyPatch, outcome: Any = "SUCCESS") -> list[str]:
    """Answer `client._poll_final` with `outcome`: a status, "timeout", or an exception to raise."""
    polled: list[str] = []

    async def fake(tx_hash: str, finalize: Any) -> dict[str, Any]:
        polled.append(tx_hash)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "timeout":
            return {"hash": tx_hash, "status": "timeout"}
        return {"hash": tx_hash, "status": outcome, "ledger": 7, "result": None}

    monkeypatch.setattr(sc, "_poll_final", fake)
    return polled


def _invoke(**kwargs: Any) -> tuple[Any, channels.ChannelPool]:
    """`channels.invoke` once on a fresh loop: (its result or exception, the pool it used)."""

    async def go() -> tuple[Any, channels.ChannelPool]:
        try:
            result: Any = await channels.invoke(CONTRACT, "transfer", ARGS, **kwargs)
        except Exception as e:
            result = e
        return result, channels.get_pool()

    return asyncio.run(go())


def test_invoke_returns_the_polled_result_and_frees_the_channel(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    polled = _poll(monkeypatch)

    result, used = _invoke()

    outer = rpc.sent[0].hash_hex()
    assert result == {"hash": outer, "status": "SUCCESS", "ledger": 7, "result": None}
    assert polled == [outer]
    assert used.mode == "pool"
    assert [ch.state for ch in used.channels] == ["free"] * 4
    assert used.channels[0].next_seq == LEDGER_SEQ + 2


@pytest.mark.parametrize("outcome", ["SUCCESS", "FAILED"])
def test_a_duplicate_is_polled_like_a_pending_send_and_frees_the_channel(monkeypatch, pool, outcome) -> None:
    """Stage C: the twin landed, so this caller answers that hash's outcome.
    One send: no rebuild, no second signature, no other channel, no new fee."""
    rpc = _rpc(monkeypatch, FakeRpc([(SendTransactionStatus.DUPLICATE, None)]))
    polled = _poll(monkeypatch, outcome)

    result, used = _invoke()

    [envelope] = rpc.sent
    outer = envelope.hash_hex()
    assert result == {"hash": outer, "status": outcome, "ledger": 7, "result": None}
    assert polled == [outer]
    assert envelope.transaction.fee == channels.FEE_BUMP_BASE_FEE * 2 + RESOURCE_FEE
    assert used.switches == 0
    assert [ch.state for ch in used.channels] == ["free"] * 4
    assert used.channels[0].next_seq == LEDGER_SEQ + 2


def test_invoke_passes_the_auth_signer_to_the_channel_send(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    _poll(monkeypatch)

    _invoke(auth_signer=ARBITER)

    [op] = rpc.sent[0].transaction.inner_transaction_envelope.transaction.operations
    assert op.source.account_id == ARBITER.public_key


def test_poll_timeout_returns_timeout_and_quarantines(monkeypatch, pool) -> None:
    _rpc(monkeypatch, FakeRpc())
    _poll(monkeypatch, "timeout")
    before = time.time()

    result, used = _invoke()

    assert result["status"] == "timeout"
    ch = used.channels[0]
    assert ch.state == "quarantined"
    assert ch.next_seq is None
    # Until the transaction can no longer land: built + 30 s + the margin.
    held_for = channels.INNER_TIMEOUT_SECONDS + channels.QUARANTINE_MARGIN_SECONDS
    assert before + held_for <= ch.quarantined_until <= time.time() + held_for


def test_poll_exception_raises_in_flight_with_outer_hash_and_quarantines(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    _poll(monkeypatch, ConnectionError("rpc gone mid-poll"))

    result, used = _invoke()

    assert isinstance(result, sc.InFlightError)
    assert result.tx_hash == rpc.sent[0].hash_hex()
    assert used.channels[0].state == "quarantined"


def test_send_exception_is_in_flight_and_quarantines(monkeypatch, pool) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([ConnectionError("the connection dropped after the send")]))
    polled = _poll(monkeypatch)

    result, used = _invoke()

    assert isinstance(result, sc.InFlightError)
    assert result.tx_hash == rpc.sent[0].hash_hex()
    assert polled == []
    assert used.channels[0].state == "quarantined"
    assert used.channels[0].next_seq is None


def test_a_final_refusal_frees_the_channel_at_once(monkeypatch, pool) -> None:
    _rpc(monkeypatch, FakeRpc([(SendTransactionStatus.ERROR, _result(Code.txBAD_AUTH))]))
    polled = _poll(monkeypatch)

    result, used = _invoke()

    assert type(result) is sc.NotSubmittedError
    assert polled == []
    assert [ch.state for ch in used.channels] == ["free"] * 4


def test_a_contract_rejection_reaches_the_caller_as_itself(monkeypatch, pool) -> None:
    _rpc(monkeypatch, FakeRpc(reject="HostError: Error(Contract, #7)\n\nEvent log"))
    _poll(monkeypatch)

    result, used = _invoke()

    assert isinstance(result, sc.ContractError)
    assert result.code == 7
    assert used.channels[0].state == "free"


def test_single_mode_invoke_sends_todays_envelope_from_the_platform(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    polled = _poll(monkeypatch)

    result, used = _invoke()

    [envelope] = rpc.sent
    assert not isinstance(envelope, FeeBumpTransactionEnvelope)
    assert envelope.transaction.source.account_id == PLATFORM.public_key
    assert result["hash"] == envelope.hash_hex() == polled[0]
    assert used.mode == "single"
    assert used.channels[0].state == "free"


def test_single_mode_invoke_passes_the_auth_signer(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    _poll(monkeypatch)

    _invoke(auth_signer=ARBITER)

    [envelope] = rpc.sent
    assert envelope.transaction.operations[0].source.account_id == ARBITER.public_key
    assert _verifies(ARBITER, envelope)


def test_single_mode_poll_failure_is_in_flight_and_never_quarantines(monkeypatch, platform) -> None:
    rpc = _rpc(monkeypatch, FakeRpc())
    _poll(monkeypatch, ConnectionError("rpc gone mid-poll"))

    result, used = _invoke()

    assert isinstance(result, sc.InFlightError)
    assert result.tx_hash == rpc.sent[0].hash_hex()
    assert used.channels[0].state == "free"


class _GatedRpc(FakeRpc):
    """Holds the send until the test opens the gate, as a slow RPC would."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.gate = threading.Event()

    def send_transaction(self, envelope: FeeBumpTransactionEnvelope) -> _Sent:
        self.entered.set()
        self.gate.wait(5)
        return super().send_transaction(envelope)


def test_a_cancelled_invoke_holds_the_channel_until_its_send_returns(monkeypatch, pool) -> None:
    """The caller is gone but its worker thread is not: it may still send on
    the channel, so the channel stays out until it returns, then is
    quarantined, since what it sent may land."""
    rpc = _rpc(monkeypatch, _GatedRpc())
    _poll(monkeypatch)

    async def go() -> channels.Channel:
        task = asyncio.create_task(channels.invoke(CONTRACT, "transfer", ARGS))
        await asyncio.to_thread(rpc.entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        ch = channels.get_pool().channels[0]
        assert ch.state == "quarantined"
        assert ch.quarantined_until == float("inf")
        rpc.gate.set()
        for _ in range(200):
            if ch.quarantined_until != float("inf"):
                break
            await asyncio.sleep(0.01)
        return ch

    ch = asyncio.run(go())

    assert len(rpc.sent) == 1
    assert ch.state == "quarantined"
    assert ch.quarantined_until <= time.time() + channels.INNER_TIMEOUT_SECONDS + channels.QUARANTINE_MARGIN_SECONDS


def test_a_cancelled_poll_quarantines_the_channel(monkeypatch, pool) -> None:
    # Sent and PENDING: whatever the caller does now, the transaction may land.
    _rpc(monkeypatch, FakeRpc())
    polling = threading.Event()

    async def hanging(tx_hash: str, finalize: Any) -> dict[str, Any]:
        polling.set()
        await asyncio.sleep(60)
        raise AssertionError("never answered")

    monkeypatch.setattr(sc, "_poll_final", hanging)

    async def go() -> channels.Channel:
        task = asyncio.create_task(channels.invoke(CONTRACT, "transfer", ARGS))
        await asyncio.to_thread(polling.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return channels.get_pool().channels[0]

    ch = asyncio.run(go())

    assert ch.state == "quarantined"
    assert ch.next_seq is None


# ── an occupied channel: back it off and lease another ──────────
#
# stellar-core queues one transaction per inner source account. A channel that
# another process has a transaction pending on answers TRY_AGAIN_LATER, or
# txINSUFFICIENT_FEE when the rebuild reuses the queued sequence number (a
# replace-by-fee attempt short of the 10x fee). Neither holds anything of ours.

OCCUPIED = [
    (SendTransactionStatus.TRY_AGAIN_LATER, None),
    (SendTransactionStatus.ERROR, _result(Code.txINSUFFICIENT_FEE)),
    (SendTransactionStatus.ERROR, _result(Code.txFEE_BUMP_INNER_FAILED, inner=Code.txINSUFFICIENT_FEE)),
]
OCCUPIED_IDS = ["try_again_later", "insufficient_fee", "inner_insufficient_fee"]


@pytest.fixture
def quick_back_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channels, "OCCUPIED_BACKOFF_SECONDS", 0.01)


def _inner_source(envelope: FeeBumpTransactionEnvelope) -> str:
    return envelope.transaction.inner_transaction_envelope.transaction.source.account_id


@pytest.mark.parametrize("occupied", OCCUPIED, ids=OCCUPIED_IDS)
def test_an_occupied_channel_is_backed_off_and_another_is_leased(monkeypatch, pool, occupied, caplog) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([occupied, PENDING]))
    _poll(monkeypatch)

    with caplog.at_level(logging.INFO, logger="app.stellar"):
        result, used = _invoke()

    first, second = rpc.sent
    assert _inner_source(first) == CHANNEL_KEYS[0].public_key
    assert _inner_source(second) == CHANNEL_KEYS[1].public_key
    assert result["hash"] == second.hash_hex()
    occupied_channel = used.channels[0]
    assert occupied_channel.state == "quarantined"
    assert occupied_channel.next_seq is None
    assert occupied_channel.resyncs == 0
    assert used.switches == 1
    [rebuilt] = [r.getMessage() for r in caplog.records if "stage=pending" in r.getMessage()]
    assert "retry=occupied" in rebuilt


def test_fee_bump_base_fee_is_never_raised(monkeypatch, pool, quick_back_off) -> None:
    """Raising it to 10x the queued fee would REPLACE the queued transaction,
    which may be another process's settle on the same channel."""
    rpc = _rpc(monkeypatch, FakeRpc([OCCUPIED[1], OCCUPIED[0], PENDING]))
    _poll(monkeypatch)

    _invoke()

    assert [e.transaction.fee for e in rpc.sent] == [channels.FEE_BUMP_BASE_FEE * 2 + RESOURCE_FEE] * 3


def test_every_channel_occupied_waits_then_succeeds(monkeypatch, platform, quick_back_off) -> None:
    monkeypatch.setattr(settings, "channel_account_secrets", CHANNEL_KEYS[0].secret)
    rpc = _rpc(monkeypatch, FakeRpc([OCCUPIED[0], PENDING]))
    _poll(monkeypatch)

    result, used = _invoke()

    assert result["status"] == "SUCCESS"
    assert [_inner_source(e) for e in rpc.sent] == [CHANNEL_KEYS[0].public_key] * 2
    assert used.channels[0].state == "free"


def test_switches_are_bounded_and_end_not_submitted(monkeypatch, pool, quick_back_off) -> None:
    rpc = _rpc(monkeypatch, FakeRpc([OCCUPIED[0]] * 20))
    polled = _poll(monkeypatch)

    result, used = _invoke()

    # The refusal a caller has always seen, and nothing in flight.
    assert type(result) is sc.NotSubmittedError
    assert str(result).startswith("submit failed")
    assert len(rpc.sent) == len(CHANNEL_KEYS) + 2  # the first send, then pool size + 1 switches
    assert used.switches == len(CHANNEL_KEYS) + 1
    assert polled == []


def test_a_lease_deadline_bounds_the_switches_too(monkeypatch, pool) -> None:
    # Every channel backed off for longer than the wait: refused at the deadline.
    monkeypatch.setattr(channels, "LEASE_WAIT_SECONDS", 0.2)
    _rpc(monkeypatch, FakeRpc([OCCUPIED[0]] * 20))
    _poll(monkeypatch)

    result, _ = _invoke()

    assert isinstance(result, channels.ChannelBusyError)
