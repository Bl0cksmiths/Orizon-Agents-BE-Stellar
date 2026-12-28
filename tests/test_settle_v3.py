"""Settlement on escrow v3 (S2-30): one hold per paid step, mirrored and scheduled for release.

The escrow is faked at `escrow_v3` (settle and the reads), the registry and
the attestation registry by `test_settle_v2._Chain`, and the sweeper by
recording what it was handed. Pinned: the payouts (never merged on v3, so each
step keeps its own hold), the settlement and hold rows, the dispute window
taken from the chain's `release_after`, the seal's 16-byte hold prefixes
(OD-E3), and that every outcome that is not SUCCESS is read back from
`authorization()` rather than guessed from an error number (D-4).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from stellar_sdk import scval
from test_settle_v2 import PAYER, SEAL_TX, _add_task, _Chain, _install, _plan

from app.config import settings
from app.services import activity, dispute_store, dispute_svc, escrow_v3, execution_svc, release_sweeper
from app.services.dispute_store import HoldRow, InMemoryDisputeStore
from app.state import state
from app.stellar import channels
from app.stellar import client as sc

TASK = "tsk_v3_settle"
CONTRACT = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
AUTH = bytes(range(32))
AUTH_HEX = AUTH.hex()
SETTLE_TX = "3e" * 32
RELEASE_AFTER = int(time.time()) + 86_400


@pytest.fixture(autouse=True)
def _task() -> Any:
    _add_task(TASK)
    yield
    state.tasks.pop(TASK, None)
    state.traces.pop(TASK, None)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> InMemoryDisputeStore:
    fresh = InMemoryDisputeStore()
    monkeypatch.setattr(dispute_store, "_store", fresh)
    return fresh


class Escrow:
    """Escrow v3 as `execution_svc` sees it, plus what the sweeper was handed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settle_answer: Any = None
        self.settles: list[tuple[str, bytes, bytes, list[sc.Payout]]] = []
        self.auth: escrow_v3.V3Authorization | None | Exception = None
        self.hold_read_error: Exception | None = None
        self.written: list[bytes] = []
        self.payouts: list[sc.Payout] = []
        self.last_job = b"\x00" * 16
        self.scheduled: list[HoldRow] = []
        self.checks: list[tuple[str, str, str, Any]] = []
        self.retries: list[tuple[str, Any, Any]] = []
        self.released: list[str] = []
        monkeypatch.setattr(settings, "escrow_v3_contract", CONTRACT)
        monkeypatch.setattr(escrow_v3, "settle", self.settle)
        monkeypatch.setattr(escrow_v3, "read_hold", self.read_hold)
        monkeypatch.setattr(escrow_v3, "read_authorization", self.read_authorization)
        monkeypatch.setattr(escrow_v3, "holds_of", lambda contract, auth_id: list(self.written))
        monkeypatch.setattr(release_sweeper, "schedule", lambda rows: self.scheduled.extend(rows))
        monkeypatch.setattr(release_sweeper, "check_settle_later", self.check_settle_later)
        monkeypatch.setattr(release_sweeper, "retry_later", self.retry_later)

        async def release(auth_id_hex: str, *, reason: str) -> str | None:
            self.released.append(reason)
            return "ee" * 32

        monkeypatch.setattr(execution_svc, "release_authorization", release)

    async def settle(self, contract: str, auth_id: bytes, job_id: bytes, payouts: list[sc.Payout]) -> dict[str, Any]:
        self.settles.append((contract, auth_id, job_id, payouts))
        self.last_job = job_id
        if isinstance(self.settle_answer, BaseException):
            raise self.settle_answer
        if self.settle_answer is not None:
            return self.settle_answer
        self.payouts = payouts
        self.written = [escrow_v3.hold_id_for(auth_id, i) for i in range(len(payouts))]
        return {"hash": SETTLE_TX, "status": "SUCCESS", "ledger": 9, "result": list(self.written)}

    def hold(self, index: int) -> escrow_v3.Hold:
        payout = self.payouts[index]
        return escrow_v3.Hold(
            escrow=CONTRACT,
            hold_id=self.written[index],
            auth_id=AUTH,
            job_id=self.last_job,
            index=index,
            agent_id=payout.agent_id,
            owner="GOWNER",
            payer=PAYER,
            amount=payout.amount,
            release_after=RELEASE_AFTER + index,
            settled_at=int(time.time()),
            state="held",
            refunded=0,
        )

    def read_hold(self, contract: str, hold_id: bytes) -> escrow_v3.Hold | None:
        if self.hold_read_error is not None:
            raise self.hold_read_error
        return self.hold(self.written.index(hold_id))

    def read_authorization(self, contract: str, auth_id: bytes) -> escrow_v3.V3Authorization | None:
        if isinstance(self.auth, Exception):
            raise self.auth
        return self.auth

    def check_settle_later(self, contract: str, auth_id_hex: str, task_id: str, on_settled: Any, **_: Any) -> None:
        self.checks.append((contract, auth_id_hex, task_id, on_settled))

    def retry_later(self, name: str, attempt: Any, give_up: Any, **_: Any) -> None:
        self.retries.append((name, attempt, give_up))

    def landed(self, *amounts: tuple[str, int]) -> None:
        """The chain shows a settle this process did not see confirm."""
        self.payouts = [sc.Payout(agent, amount) for agent, amount in amounts]
        self.written = [escrow_v3.hold_id_for(AUTH, i) for i in range(len(amounts))]


def seal_once(monkeypatch: pytest.MonkeyPatch, chain: _Chain) -> None:
    """The attestation registry refuses a second seal of one job (`AlreadyExists`, #3)."""
    invoke = chain.invoke

    async def guarded(contract_id: str, function_name: str, args: list[Any]) -> dict[str, Any]:
        if function_name == "seal" and chain.named("seal"):
            chain.calls.append((function_name, args))
            raise sc.ContractError("prepare failed: HostError: Error(Contract, #3)", 3)
        return await invoke(contract_id, function_name, args)

    monkeypatch.setattr(sc, "invoke_with_server_key_async", guarded)


def v3_auth(**overrides: Any) -> escrow_v3.V3Authorization:
    base: dict[str, Any] = {
        "payer": PAYER,
        "label": "pln_v2",
        "max_amount": 10_000_000,
        "spent": 0,
        "expires_at": int(time.time()) + 3_600,
        "revoked": False,
        "settled": False,
        "holds": 0,
    }
    base.update(overrides)
    return escrow_v3.V3Authorization(**base)


def run(
    prices: tuple[float, ...], delivered: frozenset[int], moved: list[tuple[str, int]] | None = None
) -> tuple[str | None, str | None, bytes | None]:
    told = moved if moved is not None else []
    return asyncio.run(
        execution_svc._settle_and_record(
            TASK,
            time.monotonic(),
            _plan(prices),
            payer=PAYER,
            auth_id_hex=AUTH_HEX,
            total_usdc=sum(prices),
            delivered_steps=delivered,
            output_summaries={},
            authorized_max=10_000_000,
            on_money_moved=lambda tx, stroops: told.append((tx, stroops)),
        )
    )


def settlements() -> list[str | None]:
    return [line.settlement for line in state.traces.get(TASK, []) if line.settlement is not None]


def bytes_in(args: list[Any]) -> list[bytes]:
    found: list[bytes] = []

    def walk(value: Any) -> None:
        if isinstance(value, bytes):
            found.append(value)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v)
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)

    for arg in args:
        walk(scval.to_native(arg))
    return found


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch) -> _Chain:
    chain = _install(monkeypatch, _Chain())

    async def no_v2_version() -> int:
        raise AssertionError("a v3 auth id must not read the v2 escrow's version")

    monkeypatch.setattr(execution_svc, "_escrow_version", no_v2_version)
    return chain


def test_settle_writes_one_hold_per_step_and_records_them(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    moved: list[tuple[str, int]] = []
    settle_tx, proof_tx, job_id = run((0.01, 0.02), frozenset({0, 1}), moved)

    assert (settle_tx, proof_tx) == (SETTLE_TX, SEAL_TX) and job_id is not None
    [(contract, auth_id, sent_job, payouts)] = escrow.settles
    assert (contract, auth_id, sent_job) == (CONTRACT, AUTH, job_id)
    assert [(p.agent_id, p.amount) for p in payouts] == [("agt_0", 100_000), ("agt_1", 200_000)]
    assert moved == [(SETTLE_TX, 300_000)]
    # Held for the dispute window, not paid yet.
    [held] = [line.msg for line in state.traces[TASK] if line.settlement == "settled"]
    assert held.startswith(f"x402 settle → {execution_svc._amount(300_000)} held for 2 steps until the window closes")

    record = asyncio.run(store.get_settlement(job_id.hex()))
    assert record is not None and record.auth_id_hex == AUTH_HEX
    assert [s.receipt_id_hex for s in record.steps] == [h.hex() for h in escrow.written]
    # The dispute window is the chain's, not the v2 setting's.
    assert record.window_closes_at == RELEASE_AFTER

    rows = asyncio.run(store.holds_for_task(TASK))
    assert [(r.step_index, r.hold_index, r.state, r.amount_stroops, r.release_after_estimated) for r in rows] == [
        (0, 0, "held", 100_000, False),
        (1, 1, "held", 200_000, False),
    ]
    assert [r.hold_id_hex for r in escrow.scheduled] == [r.hold_id_hex for r in rows]

    # OD-E3: the seal names each hold by its first 16 bytes.
    [seal] = chain.named("seal")
    sealed = bytes_in(seal)
    assert all(h[:16] in sealed for h in escrow.written)


def test_payouts_are_never_merged_on_v3(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    assert run(tuple(0.01 for _ in range(17)), frozenset(range(17))) == (None, None, None)
    assert escrow.settles == []
    assert escrow.released == ["settle_refused"]


def test_payout_plan_merge_false_refuses_past_the_limit() -> None:
    plan = _plan(tuple(0.01 for _ in range(17)), tuple("agt_a" for _ in range(17)))
    assert len(execution_svc._payout_plan(plan, frozenset(range(17)), {}).payouts) == 1
    with pytest.raises(execution_svc._PayoutRefused):
        execution_svc._payout_plan(plan, frozenset(range(17)), {}, merge=False)


def test_unreadable_hold_estimates_release_after(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.hold_read_error = RuntimeError("rpc down")
    _, _, job_id = run((0.01,), frozenset({0}))
    [row] = asyncio.run(store.holds_for_task(TASK))
    assert row.release_after_estimated is True
    assert row.release_after >= int(time.time()) + settings.dispute_window_seconds - 5
    assert job_id is not None
    record = asyncio.run(store.get_settlement(job_id.hex()))
    assert record is not None and record.window_closes_at == row.release_after


def test_failed_status_but_settled_on_chain_is_adopted(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.settle_answer = {"hash": SETTLE_TX, "status": "FAILED", "ledger": 9, "result": None}
    escrow.landed(("agt_0", 100_000))
    escrow.auth = v3_auth(settled=True, holds=1)
    moved: list[tuple[str | None, int]] = []
    settle_tx, proof_tx, job_id = run((0.01,), frozenset({0}), moved)  # type: ignore[arg-type]
    # The FAILED transaction is not the one that settled, so no hash is claimed
    # for it; the money still moved, and the run is sealed like an on-time one.
    assert (settle_tx, proof_tx) == (None, SEAL_TX) and job_id is not None
    assert moved == [(None, 100_000)]
    assert len(chain.named("seal")) == 1
    [row] = asyncio.run(store.holds_for_task(TASK))
    assert (row.state, row.settle_tx) == ("held", "") and escrow.released == []
    assert settlements()[-1] == "settled"


def test_raised_and_revoked_is_reclaimed_and_nothing_recorded(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.settle_answer = sc.ContractError("prepare failed: HostError: Error(Contract, #11)", 11)
    escrow.auth = v3_auth(revoked=True)
    assert run((0.01,), frozenset({0})) == (None, None, None)
    assert not asyncio.run(store.holds_for_task(TASK))
    assert escrow.released == []
    assert settlements()[-1] == "failed"


def test_raised_and_still_open_releases_custody(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.settle_answer = sc.ContractError("prepare failed: HostError: Error(Contract, #13)", 13)
    escrow.auth = v3_auth()
    assert run((0.01,), frozenset({0})) == (None, None, None)
    assert escrow.released == ["settle_not_submitted"]
    assert settlements()[-1] == "failed"


def test_unreadable_outcome_is_checked_later(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.settle_answer = {"hash": SETTLE_TX, "status": "FAILED", "ledger": 9, "result": None}
    escrow.auth = RuntimeError("rpc down")
    assert run((0.01,), frozenset({0})) == (None, None, None)
    assert len(escrow.checks) == 1 and escrow.released == []


def test_in_flight_is_checked_later_and_recorded_when_it_lands(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.settle_answer = sc.InFlightError("poll timed out", SETTLE_TX)
    moved: list[tuple[str, int]] = []
    assert run((0.01,), frozenset({0}), moved) == (None, None, None)
    assert moved == []
    [(contract, auth_hex, task_id, on_settled)] = escrow.checks
    assert (contract, auth_hex, task_id) == (CONTRACT, AUTH_HEX, TASK)
    assert settlements()[-1] == "unconfirmed"
    # The chain later shows the settle: its holds are recorded, the run gets
    # its window, the money is told once and the run is sealed.
    escrow.landed(("agt_0", 100_000))
    seal_once(monkeypatch, chain)
    asyncio.run(on_settled([escrow.hold(0)]))
    [row] = asyncio.run(store.holds_for_task(TASK))
    assert row.hold_id_hex == escrow.written[0].hex() and row.settle_tx == SETTLE_TX
    record = asyncio.run(dispute_svc.settlement_for_task(TASK))
    assert record is not None and record.window_closes_at == RELEASE_AFTER
    assert record.proof_tx == SEAL_TX
    assert moved == [(SETTLE_TX, 100_000)]
    # Delivered twice (a double adopt): the second seal is AlreadyExists, which
    # is done, and nothing is told, recorded or sealed again.
    asyncio.run(on_settled([escrow.hold(0)]))
    assert moved == [(SETTLE_TX, 100_000)]
    assert len(asyncio.run(store.holds_for_task(TASK))) == 1
    assert state.tasks[TASK].seal == "sealed"


def test_channel_busy_retries_then_releases(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    escrow.settle_answer = channels.ChannelBusyError("every channel is busy")
    moved: list[tuple[str, int]] = []
    assert run((0.01,), frozenset({0}), moved) == (None, None, None)
    [(name, attempt, give_up)] = escrow.retries
    assert TASK in name
    # Still busy: not done, try again later.
    assert asyncio.run(attempt()) is False
    # Free again: the settle goes out with the same job id and is recorded
    # (the API is in use, so the sweeper's write buffer writes at once).
    monkeypatch.setattr(activity, "idle", lambda: False)
    escrow.settle_answer = None
    assert asyncio.run(attempt()) is True
    assert len({job for _, _, job, _ in escrow.settles}) == 1
    assert len(asyncio.run(store.holds_for_task(TASK))) == 1
    # Landed late, sealed and told exactly as an on-time settle.
    assert moved == [(SETTLE_TX, 100_000)]
    assert len(chain.named("seal")) == 1
    record = asyncio.run(dispute_svc.settlement_for_task(TASK))
    assert record is not None and record.proof_tx == SEAL_TX
    asyncio.run(give_up())
    assert escrow.released == ["settle_busy"]


def test_nothing_delivered_on_v3_releases_custody(chain, store, monkeypatch) -> None:
    escrow = Escrow(monkeypatch)
    run_state = execution_svc._RunState(context={})
    job_id = asyncio.run(
        execution_svc._settle_paid_run(
            TASK,
            time.monotonic(),
            _plan((0.01,)),
            run_state,
            "failed",
            [],
            auth_id_hex=AUTH_HEX,
            payer=PAYER,
            authorized_max=None,
        )
    )
    assert job_id == execution_svc.unsettled_job_id(TASK)
    assert escrow.released == ["nothing_delivered"] and escrow.settles == []
    assert run_state.settle_attempted
    assert settlements() == ["released"]


def test_a_seal_answered_already_exists_is_done(chain, store, monkeypatch) -> None:
    # The job is attested already (a seal that landed unseen): sealed, nothing to reconcile.
    Escrow(monkeypatch)

    async def attested(contract_id: str, function_name: str, args: list[Any]) -> dict[str, Any]:
        if function_name == "seal":
            raise sc.ContractError("prepare failed: HostError: Error(Contract, #3)", 3)
        return await chain.invoke(contract_id, function_name, args)

    monkeypatch.setattr(sc, "invoke_with_server_key_async", attested)
    pending: list[Any] = []
    settle_tx, proof_tx, _ = asyncio.run(
        execution_svc._settle_and_record(
            TASK,
            time.monotonic(),
            _plan((0.01,)),
            payer=PAYER,
            auth_id_hex=AUTH_HEX,
            total_usdc=0.01,
            delivered_steps=frozenset({0}),
            output_summaries={},
            authorized_max=10_000_000,
            on_seal_pending=pending.append,
        )
    )
    assert (settle_tx, proof_tx) == (SETTLE_TX, None)
    assert pending == [] and state.tasks[TASK].seal == "sealed"
