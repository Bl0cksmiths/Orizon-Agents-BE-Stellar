"""Disputes on escrow v3 (S2-30): the buyer opens on chain, the arbiter resolves on chain.

The chain is faked at `escrow_v3` (reads and the resolve write); the store is
the in-memory one. Outcomes come from the hold read back, never from a
contract error number (D-4). v3 refunds are not gated by the v2 refund switch
(OD-E5), every resolve carries a note (OD-E6) and the dispute window closes 60 s
before `release_after` (OD-E15).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import replace
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.services import dispute_store, dispute_svc, escrow_v3
from app.services.dispute_store import HoldRow, SettlementRecord, SettlementStep
from app.services.dispute_svc import DisputeError

ESCROW = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
ARBITER = Keypair.random()
PAYER = Keypair.random().public_key
OWNER = Keypair.random().public_key
JOB = "cd" * 16
TASK = "task-v3"
AUTH = bytes(range(32))
HOLD = escrow_v3.hold_id_for(AUTH, 0)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch):
    dispute_store._store = None
    monkeypatch.setattr(dispute_svc, "ON_RESOLVED", [])
    monkeypatch.setattr(escrow_v3.settings, "arbiter_signing_key", ARBITER.secret)
    monkeypatch.setattr(escrow_v3.settings, "dispute_refunds_enabled", False)
    escrow_v3.forget_roles()
    yield
    dispute_store._store = None
    escrow_v3.forget_roles()


def chain_hold(state: escrow_v3.HoldState = "held", **overrides: Any) -> escrow_v3.Hold:
    base: dict[str, Any] = {
        "escrow": ESCROW,
        "hold_id": HOLD,
        "auth_id": AUTH,
        "job_id": bytes.fromhex(JOB),
        "index": 0,
        "agent_id": "agt_a",
        "owner": OWNER,
        "payer": PAYER,
        "amount": 1_200_000,
        "release_after": int(time.time()) + 3_600,
        "settled_at": int(time.time()),
        "state": state,
        "refunded": 0,
    }
    base.update(overrides)
    return escrow_v3.Hold(**base)


class Chain:
    """The escrow as the backend sees it: one hold, its roles, and a resolve that moves it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, hold: escrow_v3.Hold) -> None:
        self.hold: escrow_v3.Hold | None = hold
        self.read_error: Exception | None = None
        self.resolves: list[tuple[int, bytes]] = []
        self.resolve_outcome: Any = "land"
        self.arbiter = ARBITER.public_key
        self.built: list[tuple[str, str, bytes, bytes]] = []
        monkeypatch.setattr(escrow_v3, "read_hold", self.read_hold)
        monkeypatch.setattr(escrow_v3, "resolve", self.resolve)
        monkeypatch.setattr(escrow_v3, "read_roles", self.read_roles)
        monkeypatch.setattr(escrow_v3, "build_open_dispute_xdr", self.build)

    def read_hold(self, contract: str, hold_id: bytes) -> escrow_v3.Hold | None:
        if self.read_error is not None:
            raise self.read_error
        return self.hold

    def read_roles(self, contract: str) -> escrow_v3.Roles:
        return escrow_v3.Roles(version=3, token="CTOKEN", settler="GSETTLER", arbiter=self.arbiter)

    def build(self, contract: str, payer: str, hold_id: bytes, reason_hash: bytes) -> str:
        self.built.append((contract, payer, hold_id, reason_hash))
        return "XDR"

    async def resolve(self, contract: str, hold_id: bytes, bps: int, reason_hash: bytes) -> dict[str, Any]:
        self.resolves.append((bps, reason_hash))
        if self.resolve_outcome == "land":
            assert self.hold is not None
            refund = self.hold.amount * bps // 10_000
            self.hold = replace(self.hold, state="resolved", refunded=refund)
            return {"hash": "ee" * 32, "status": "SUCCESS", "result": [refund, self.hold.amount - refund]}
        if isinstance(self.resolve_outcome, Exception):
            raise self.resolve_outcome
        return {"hash": "ee" * 32, "status": "FAILED", "result": None}


def seed(*, v3: bool = True, hold_state: str = "held") -> HoldRow:
    store = dispute_store.get_dispute_store()
    now = time.time()
    steps = (SettlementStep(step_index=0, agent_id="agt_a", agent_name="A", price_usdc=0.12, delivered=True),)
    record = SettlementRecord(
        task_id=TASK,
        payer=PAYER,
        auth_id_hex=AUTH.hex() if v3 else "ab" * 16,
        job_id_hex=JOB,
        charge_tx="aa" * 32,
        proof_tx=None,
        settled_usdc=0.12,
        steps=steps,
        settled_at=now,
        window_closes_at=now + 3_600,
    )
    row = HoldRow(
        escrow=ESCROW,
        hold_id_hex=HOLD.hex(),
        auth_id_hex=AUTH.hex(),
        job_id_hex=JOB,
        task_id=TASK,
        step_index=0,
        hold_index=0,
        agent_id="agt_a",
        owner=OWNER,
        payer=PAYER,
        amount_stroops=1_200_000,
        release_after=int(now) + 3_600,
        release_after_estimated=False,
        state=hold_state,  # type: ignore[arg-type]
        settle_tx="aa" * 32,
        updated_at=now,
    )

    async def go() -> None:
        await store.record_settlement(record)
        if v3:
            await store.record_holds([row])

    asyncio.run(go())
    return row


def build(reason: str = "The translation was in the wrong language.", payer: str = PAYER) -> Any:
    return asyncio.run(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=payer, reason=reason))


def open_v3(chain: Chain) -> dispute_store.DisputeRecord:
    built = build()
    chain.hold = replace(chain.hold, state="disputed")  # type: ignore[arg-type]
    inv = escrow_v3.Invocation(ESCROW, "open_dispute", [PAYER, HOLD.hex(), built.reason_hash_hex], PAYER)
    recorded = asyncio.run(dispute_svc.adopt_submitted_dispute(inv, {"hash": "dd" * 32, "status": "SUCCESS"}))
    assert recorded is not None
    dispute = asyncio.run(dispute_store.get_dispute_store().get_dispute(str(recorded["dispute_id"])))
    assert dispute is not None
    return dispute


def refused(coro: Any) -> DisputeError:
    with pytest.raises(DisputeError) as info:
        asyncio.run(coro)
    return info.value


# ── build ─────────────────────────────────────────────────────────────


def test_reason_hash_is_sha256_of_cleaned_text_and_stashed(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    built = build("  wrong\\x00 language ")
    assert built.xdr == "XDR" and built.hold_id_hex == HOLD.hex() and built.escrow_contract == ESCROW
    assert built.reason_hash_hex == hashlib.sha256(built.reason.encode()).hexdigest()
    assert chain.built[0][3].hex() == built.reason_hash_hex
    stored = asyncio.run(dispute_store.get_dispute_store().reason_for(ESCROW, HOLD.hex(), built.reason_hash_hex))
    assert stored == built.reason


def test_build_order_reason_before_settlement(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def get_settlement(job: str) -> None:
        calls.append(job)

    monkeypatch.setattr(dispute_store.get_dispute_store(), "get_settlement", get_settlement)
    assert refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason=" ")).code
    assert calls == []


def test_build_refuses_v2_job_as_dispute_offchain(monkeypatch: pytest.MonkeyPatch) -> None:
    seed(v3=False)
    Chain(monkeypatch, chain_hold())
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason="bad"))
    assert (error.code, error.status_code) == ("dispute_offchain", 409)


def test_build_refuses_not_the_payer(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    Chain(monkeypatch, chain_hold())
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=OWNER, reason="bad"))
    assert (error.code, error.status_code) == ("not_the_payer", 403)


@pytest.mark.parametrize("state", ["disputed", "released", "resolved"])
def test_build_refuses_hold_not_held_with_its_state(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    # The state is public on chain; the FE needs "disputed" to tell a dispute
    # that landed while its submit answer was lost (D-15) from a closed hold.
    seed()
    Chain(monkeypatch, chain_hold(state))  # type: ignore[arg-type]
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason="x"))
    assert (error.code, error.status_code, error.state) == ("hold_not_held", 409, state)


def test_build_refuses_a_missing_hold_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    chain.hold = None
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason="x"))
    assert (error.code, error.state) == ("hold_not_held", "missing")


def test_other_refusals_carry_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    seed(v3=False)
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason="x"))
    assert error.code == "dispute_offchain" and error.state is None


def test_dispute_window_closed_inside_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    Chain(monkeypatch, chain_hold(release_after=int(time.time()) + dispute_svc.OPEN_DISPUTE_MARGIN_SECONDS - 5))
    assert dispute_svc.OPEN_DISPUTE_MARGIN_SECONDS == 60
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason="x"))
    assert error.code == "dispute_window_closed"


def test_build_refuses_a_duplicate_with_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    first = open_v3(chain)
    error = refused(dispute_svc.build_open_dispute(job_id_hex=JOB, step_index=0, payer=PAYER, reason="again"))
    assert error.code == "duplicate_dispute" and error.existing == first


# ── adopt ─────────────────────────────────────────────────────────────


def test_submit_hook_adopts_dispute_only_when_hold_reads_disputed(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    built = build()
    inv = escrow_v3.Invocation(ESCROW, "open_dispute", [PAYER, HOLD.hex(), built.reason_hash_hex], PAYER)
    assert asyncio.run(dispute_svc.adopt_submitted_dispute(inv, {"hash": "dd" * 32})) is None

    chain.hold = replace(chain.hold, state="disputed")  # type: ignore[arg-type]
    recorded = asyncio.run(dispute_svc.adopt_submitted_dispute(inv, {"hash": "dd" * 32}))
    assert recorded is not None and recorded["kind"] == "dispute"
    store = dispute_store.get_dispute_store()
    dispute = asyncio.run(store.get_dispute(str(recorded["dispute_id"])))
    assert dispute is not None and dispute.status == "open" and dispute.reason == built.reason
    row = asyncio.run(store.get_hold(ESCROW, HOLD.hex()))
    assert row is not None
    assert (row.state, row.dispute_tx, row.reason_hash_hex) == ("disputed", "dd" * 32, built.reason_hash_hex)
    # Adopting again (the sweeper) answers with the same dispute.
    again = asyncio.run(dispute_svc.adopt_onchain_dispute(chain.hold))
    assert again is not None and again.id == dispute.id


def test_adopt_without_a_stash_records_reason_not_received(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    Chain(monkeypatch, chain_hold("disputed"))
    dispute = asyncio.run(dispute_svc.adopt_onchain_dispute(chain_hold("disputed")))
    assert dispute is not None and dispute.reason == dispute_svc.REASON_NOT_RECEIVED


def test_submit_hook_ignores_a_call_signed_by_someone_else(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    Chain(monkeypatch, chain_hold("disputed"))
    inv = escrow_v3.Invocation(ESCROW, "open_dispute", [PAYER, HOLD.hex(), "00" * 32], OWNER)
    assert asyncio.run(dispute_svc.adopt_submitted_dispute(inv, {"hash": "dd" * 32})) is None


# ── resolve ───────────────────────────────────────────────────────────


def test_resolve_full_refund_records_refunded_and_amounts(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    seen: list[tuple[str, int]] = []

    async def hook(d: dispute_store.DisputeRecord, row: HoldRow, bps: int) -> None:
        seen.append((d.status, bps))

    dispute_svc.ON_RESOLVED.append(hook)
    note = "The translation was in the wrong language."
    resolved = asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=10_000, note=note))
    assert (resolved.status, resolved.refund_tx, resolved.note) == ("refunded", "ee" * 32, note)
    assert chain.resolves == [(10_000, hashlib.sha256(note.encode()).digest())]
    row = asyncio.run(dispute_store.get_dispute_store().get_hold(ESCROW, HOLD.hex()))
    assert row is not None
    assert (row.state, row.refund_bps, row.refund_stroops, row.paid_stroops) == ("resolved", 10_000, 1_200_000, 0)
    assert seen == [("refunded", 10_000)]


def test_resolve_zero_bps_records_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    resolved = asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=0, note="The work matched the brief."))
    assert resolved.status == "rejected"
    row = asyncio.run(dispute_store.get_dispute_store().get_hold(ESCROW, HOLD.hex()))
    assert row is not None and (row.refund_stroops, row.paid_stroops) == (0, 1_200_000)


def test_resolve_open_with_refunds_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    assert not escrow_v3.settings.dispute_refunds_enabled
    assert asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=5_000, note="half")).status == "refunded"


def test_resolve_failed_status_without_code_reconciles_from_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    chain.resolve_outcome = "failed"
    error = refused(dispute_svc.resolve(dispute.id, refund_bps=10_000, note="refund"))
    assert error.code == "resolve_failed"
    current = asyncio.run(dispute_store.get_dispute_store().get_dispute(dispute.id))
    assert current is not None and current.status == "open"


def test_resolve_bad_state_reconciles_from_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    # The resolve raised (a #13 that may be the SAC's), but the hold reads Resolved: recorded.
    from app.stellar import client as sc

    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)

    async def landed_then_raised(contract: str, hold_id: bytes, bps: int, reason_hash: bytes) -> dict[str, Any]:
        assert chain.hold is not None
        chain.hold = replace(chain.hold, state="resolved", refunded=chain.hold.amount)
        raise sc.ContractError("prepare failed: HostError: Error(Contract, #13)", 13)

    monkeypatch.setattr(escrow_v3, "resolve", landed_then_raised)
    resolved = asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=10_000, note="refund"))
    assert resolved.status == "refunded" and resolved.refund_tx is None


def test_resolve_inflight_stays_resolving(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.stellar import client as sc

    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    chain.resolve_outcome = sc.InFlightError("poll failed", "ee" * 32)
    chain.read_error = RuntimeError("rpc down")
    error = refused(dispute_svc.resolve(dispute.id, refund_bps=10_000, note="refund"))
    assert (error.code, error.status_code) == ("resolve_unconfirmed", 504)
    current = asyncio.run(dispute_store.get_dispute_store().get_dispute(dispute.id))
    assert current is not None and current.status == "resolving"
    # Later the hold reads Resolved: the next resolve call finishes it rather than sending again.
    chain.read_error = None
    assert chain.hold is not None
    chain.hold = replace(chain.hold, state="resolved", refunded=chain.hold.amount)
    error = refused(dispute_svc.resolve(dispute.id, refund_bps=10_000, note="refund"))
    assert error.code == "already_adjudicated" and error.existing is not None
    assert error.existing.status == "refunded"
    assert len(chain.resolves) == 1


def test_resolve_requires_the_arbiter_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    monkeypatch.setattr(escrow_v3.settings, "arbiter_signing_key", "")
    error = refused(dispute_svc.resolve(dispute.id, refund_bps=0, note="no"))
    assert (error.code, error.status_code) == ("arbiter_not_configured", 503)


def test_resolve_refuses_an_arbiter_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    chain.arbiter = Keypair.random().public_key
    error = refused(dispute_svc.resolve(dispute.id, refund_bps=0, note="no"))
    assert (error.code, error.status_code) == ("arbiter_mismatch", 503)
    assert chain.resolves == []


@pytest.mark.parametrize("bps", [-1, 10_001])
def test_resolve_refuses_bps_out_of_range(monkeypatch: pytest.MonkeyPatch, bps: int) -> None:
    assert refused(dispute_svc.resolve("dsp_x", refund_bps=bps, note="n")).code == "bad_refund_bps"


def test_resolve_requires_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    assert refused(dispute_svc.resolve("dsp_x", refund_bps=0, note="  ")).code == "resolve_note_required"


def test_resolve_on_v2_is_use_uphold(monkeypatch: pytest.MonkeyPatch) -> None:
    seed(v3=False)
    store = dispute_store.get_dispute_store()
    record = dispute_store.DisputeRecord(
        id="dsp_v2",
        job_id_hex=JOB,
        task_id=TASK,
        step_index=0,
        agent_id="agt_a",
        payer=PAYER,
        reason="r",
        status="open",
        charged_usdc=0.12,
        creditable_usdc=0.12,
        opened_at=time.time(),
    )
    asyncio.run(store.open_dispute(record))
    assert refused(dispute_svc.resolve("dsp_v2", refund_bps=0, note="n")).code == "use_uphold"


# ── the v2 routes on a v3 job ─────────────────────────────────────────


def test_uphold_on_v3_is_use_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    monkeypatch.setattr(escrow_v3.settings, "dispute_refunds_enabled", True)
    assert refused(dispute_svc.uphold(dispute.id)).code == "use_resolve"


def test_reject_on_v3_with_refunds_disabled_resolves_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    rejected = asyncio.run(dispute_svc.reject(dispute.id, note="The work matched the brief."))
    assert rejected.status == "rejected"
    assert chain.resolves[0][0] == 0


def test_signed_message_dispute_on_v3_is_dispute_onchain(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    error = refused(dispute_svc.issue_dispute_challenge(JOB, 0))
    assert (error.code, error.status_code) == ("dispute_onchain", 409)
    error = refused(
        dispute_svc.open_dispute(
            job_id_hex=JOB, step_index=0, reason="r", payer=PAYER, nonce="0" * 32, signature_b64=""
        )
    )
    assert error.code == "dispute_onchain"


def test_reconcile_resolved_finishes_an_open_dispute(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    finished = asyncio.run(dispute_svc.reconcile_resolved(chain_hold("resolved", refunded=600_000)))
    assert finished is not None and finished.id == dispute.id and finished.status == "refunded"


def test_submit_hook_twice_for_one_hash_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    # A DUPLICATE send is polled to its outcome, so a double /submit of one
    # envelope runs the hook on both requests: the second must change nothing.
    seed()
    chain = Chain(monkeypatch, chain_hold())
    built = build()
    chain.hold = replace(chain.hold, state="disputed")  # type: ignore[arg-type]
    inv = escrow_v3.Invocation(ESCROW, "open_dispute", [PAYER, HOLD.hex(), built.reason_hash_hex], PAYER)
    result = {"hash": "dd" * 32, "status": "SUCCESS"}
    store = dispute_store.get_dispute_store()

    first = asyncio.run(dispute_svc.adopt_submitted_dispute(inv, result))
    row_after_first = asyncio.run(store.get_hold(ESCROW, HOLD.hex()))
    second = asyncio.run(dispute_svc.adopt_submitted_dispute(inv, result))
    row_after_second = asyncio.run(store.get_hold(ESCROW, HOLD.hex()))

    assert first is not None and first == second
    assert len(asyncio.run(store.list_disputes_for_task(TASK))) == 1
    assert row_after_first is not None and row_after_second is not None
    # Not even its timestamp moves: no second transition.
    assert row_after_second == row_after_first


def test_the_sweeper_counts_a_dispute_until_it_is_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import release_sweeper

    release_sweeper._reset_for_tests()
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    assert (ESCROW, HOLD.hex()) in release_sweeper._state.disputed
    asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=0, note="matched the brief"))
    assert (ESCROW, HOLD.hex()) not in release_sweeper._state.disputed
    release_sweeper._reset_for_tests()


def test_a_second_finish_of_one_resolve_runs_no_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    # Two callers that both saw `resolving` (a double-clicked resolve) both read
    # the hold Resolved: only the first records the verdict and runs the hooks.
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    calls: list[str] = []

    async def hook(d: dispute_store.DisputeRecord, row: HoldRow, bps: int) -> None:
        calls.append(d.status)

    dispute_svc.ON_RESOLVED.append(hook)
    store = dispute_store.get_dispute_store()
    stale = asyncio.run(store.append_status(dispute.id, "resolving", note="n", expected_status="open"))
    assert stale is not None
    row = asyncio.run(store.get_hold(ESCROW, HOLD.hex()))
    assert row is not None
    landed = chain_hold("resolved", refunded=1_200_000)
    first = asyncio.run(dispute_svc._finish_resolved(stale, row, landed, refund_bps=None, resolve_tx=None, note=None))
    second = asyncio.run(dispute_svc._finish_resolved(stale, row, landed, refund_bps=None, resolve_tx=None, note=None))
    assert first.status == second.status == "refunded"
    assert calls == ["refunded"]


def test_an_unconfirmed_resolve_records_the_bps_the_hold_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    # The resolve raised, but an earlier one (a different split) is what landed.
    from app.stellar import client as sc

    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)

    async def earlier_landed(contract: str, hold_id: bytes, bps: int, reason_hash: bytes) -> dict[str, Any]:
        assert chain.hold is not None
        chain.hold = replace(chain.hold, state="resolved", refunded=chain.hold.amount // 4)
        raise sc.InFlightError("poll timed out", "ee" * 32)

    monkeypatch.setattr(escrow_v3, "resolve", earlier_landed)
    asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=10_000, note="refund"))
    row = asyncio.run(dispute_store.get_dispute_store().get_hold(ESCROW, HOLD.hex()))
    assert row is not None and row.refund_bps == 2_500
