"""The receipt on escrow v3 (S2-30): each step's hold, as `GET /api/tasks/{id}/disputes` reads it.

The ticket's acceptance: the receipt shows each step's `hold_id_hex`,
`hold_state` and `release_after`. A `held` hold past `release_after` reads
`release_due` (the sweeper has not released it yet), so a deferred release
never shows a wrong state. A v2 settlement carries none of it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time

import pytest
from stellar_sdk import Keypair

from app.routers.disputes import SettlementView
from app.services import dispute_store, dispute_svc, escrow_v3
from app.services.dispute_store import HoldRow, SettlementRecord, SettlementStep

ESCROW = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
PAYER = Keypair.random().public_key
OWNER = Keypair.random().public_key
AUTH = bytes(range(32))
JOB = "cd" * 16
TASK = "task-receipt-v3"


@pytest.fixture(autouse=True)
def _fresh():
    dispute_store._store = None
    yield
    dispute_store._store = None


def settlement(*, v3: bool = True) -> SettlementRecord:
    now = time.time()
    return SettlementRecord(
        task_id=TASK,
        payer=PAYER,
        auth_id_hex=AUTH.hex() if v3 else "ab" * 16,
        job_id_hex=JOB,
        charge_tx="aa" * 32,
        proof_tx=None,
        settled_usdc=0.24,
        steps=(
            SettlementStep(step_index=0, agent_id="agt_a", agent_name="A", price_usdc=0.12, delivered=True),
            SettlementStep(step_index=1, agent_id="agt_b", agent_name="B", price_usdc=0.12, delivered=True),
        ),
        settled_at=now,
        window_closes_at=now + 3_600,
    )


def hold(step: int, state: str = "held", release_after: int | None = None, **fields) -> HoldRow:
    return HoldRow(
        escrow=ESCROW,
        hold_id_hex=escrow_v3.hold_id_for(AUTH, step).hex(),
        auth_id_hex=AUTH.hex(),
        job_id_hex=JOB,
        task_id=TASK,
        step_index=step,
        hold_index=step,
        agent_id="agt_a",
        owner=OWNER,
        payer=PAYER,
        amount_stroops=1_200_000,
        release_after=release_after if release_after is not None else int(time.time()) + 3_600,
        release_after_estimated=False,
        state=state,  # type: ignore[arg-type]
        settle_tx="aa" * 32,
        updated_at=time.time(),
        **fields,
    )


def test_v3_view_carries_each_step_hold() -> None:
    rows = [hold(0), hold(1, "resolved", refund_bps=5_000, refund_stroops=600_000, paid_stroops=600_000)]
    view = SettlementView.of(settlement(), holds=rows)
    assert view.escrow_version == 3
    assert view.escrow_contract == ESCROW
    first, second = view.steps
    assert (first.hold_id_hex, first.hold_state, first.release_after) == (
        rows[0].hold_id_hex,
        "held",
        rows[0].release_after,
    )
    assert second.hold_state == "resolved" and second.refund_bps == 5_000
    assert second.held is not None and second.held.stroops == 1_200_000
    assert second.refund is not None and second.refund.stroops == 600_000
    assert second.paid_out is not None and second.paid_out.stroops == 600_000


def test_held_past_release_after_reads_release_due() -> None:
    view = SettlementView.of(settlement(), holds=[hold(0, release_after=int(time.time()) - 5)])
    assert view.steps[0].hold_state == "release_due"
    assert view.steps[1].hold_id_hex is None


def test_v2_view_has_no_hold_fields() -> None:
    view = SettlementView.of(settlement(v3=False))
    assert view.escrow_version is None
    assert view.escrow_contract is None
    assert all(s.hold_id_hex is None and s.hold_state is None for s in view.steps)


def test_holds_on_two_escrows_name_no_escrow() -> None:
    # One authorize, one escrow: a mirror that disagrees must not point the
    # buyer's wallet at either contract.
    other = dataclasses.replace(hold(1), escrow="CBU27OISDX3ESU7QZ576BOX5L7NTES4EBA34GXDI4P7NVAD5LXQJTUUX")
    view = SettlementView.of(settlement(), holds=[hold(0), other])
    assert view.escrow_contract is None


def test_listing_route_reads_the_holds(client) -> None:
    store = dispute_store.get_dispute_store()

    async def seed() -> None:
        await store.record_settlement(settlement())
        await store.record_holds([hold(0, "released", release_tx="bb" * 32)])

    asyncio.run(seed())
    body = client.get(f"/api/tasks/{TASK}/disputes").json()
    step = body["settlement"]["steps"][0]
    assert body["settlement"]["escrow_version"] == 3
    assert (step["hold_state"], step["release_tx"]) == ("released", "bb" * 32)


def test_holds_for_settlement_skips_v2_without_a_read(monkeypatch) -> None:
    async def boom(task_id: str) -> list[HoldRow]:
        raise AssertionError("a v2 settlement must not read escrow_holds")

    monkeypatch.setattr(dispute_store.get_dispute_store(), "holds_for_task", boom)
    assert asyncio.run(dispute_svc.holds_for_settlement(settlement(v3=False))) == []
