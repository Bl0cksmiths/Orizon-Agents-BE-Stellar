"""The escrow v3 hold mirror and the dispute reason stash, on both stores (S2-30).

`escrow_holds` is the one mutable table the dispute store keeps: a cache of
chain state the chain itself serializes, keyed on (escrow, hold_id) because a
hold id does not name its escrow and the same id can exist on both v3
instances. Every check runs on the in-memory store and, where a Postgres is
available, on the real SQL (`pg_dsn`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest

from app.services import dispute_store
from app.services.dispute_store import HoldRow, InMemoryDisputeStore, PostgresDisputeStore

XLM = "CESCROWV3TESTESCROWV3TESTESCROWV3TESTESCROWV3TESTESCROW3"
USDC = "CESCROWV3USDCESCROWV3USDCESCROWV3USDCESCROWV3USDCESCROWU"
TASK = "task-v3"
JOB = "cd" * 16
AUTH = "ab" * 32
PAYER = "GBUYERAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
OWNER = "GOWNERAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NOW = 1_800_000_000.0


def a_hold(index: int = 0, **overrides: Any) -> HoldRow:
    base: dict[str, Any] = {
        "escrow": XLM,
        "hold_id_hex": f"{index:02x}" * 32,
        "auth_id_hex": AUTH,
        "job_id_hex": JOB,
        "task_id": TASK,
        "step_index": index,
        "hold_index": index,
        "agent_id": f"agt_{index}",
        "owner": OWNER,
        "payer": PAYER,
        "amount_stroops": 120_000 + index,
        "release_after": 1_800_086_400 + index,
        "release_after_estimated": False,
        "state": "held",
        "settle_tx": "aa" * 32,
        "updated_at": NOW,
    }
    base.update(overrides)
    return HoldRow(**base)


Check = Callable[[dispute_store.DisputeStore], Awaitable[None]]


def on_memory(check: Check) -> None:
    asyncio.run(check(InMemoryDisputeStore()))


def on_postgres(check: Check, dsn: str) -> None:
    async def run() -> None:
        store = PostgresDisputeStore(dsn)
        try:
            await check(store)
        finally:
            await store.close()

    asyncio.run(run())


async def _record_and_read(store: dispute_store.DisputeStore) -> None:
    rows = [a_hold(0), a_hold(1)]
    await store.record_holds(rows)
    await store.record_holds(rows)  # a late record of the same holds is a no-op
    assert await store.get_hold(XLM, rows[0].hold_id_hex) == rows[0]
    assert await store.get_hold(USDC, rows[0].hold_id_hex) is None
    assert await store.hold_for_step(JOB, 1) == rows[1]
    assert await store.hold_for_step(JOB, 7) is None
    assert await store.holds_for_task(TASK) == (rows[0], rows[1])
    assert await store.holds_for_task("other") == ()
    stored = await store.get_hold(XLM, rows[1].hold_id_hex)
    assert stored is not None
    assert isinstance(stored.amount_stroops, int)
    assert isinstance(stored.release_after, int)


async def _same_id_on_two_escrows(store: dispute_store.DisputeStore) -> None:
    xlm, usdc = a_hold(0), a_hold(0, escrow=USDC, task_id="task-usdc", job_id_hex="ef" * 16)
    await store.record_holds([xlm, usdc])
    assert await store.get_hold(XLM, xlm.hold_id_hex) == xlm
    assert await store.get_hold(USDC, usdc.hold_id_hex) == usdc


async def _cas(store: dispute_store.DisputeStore) -> None:
    row = a_hold(0)
    await store.record_holds([row])
    released = await store.cas_hold_state(
        XLM, row.hold_id_hex, expected=("held",), new="released", release_tx="bb" * 32, updated_at=NOW + 5
    )
    assert released == replace(row, state="released", release_tx="bb" * 32, updated_at=NOW + 5)
    # The second writer loses: the row is no longer in a state it expected.
    assert await store.cas_hold_state(XLM, row.hold_id_hex, expected=("held",), new="released") is None
    assert await store.cas_hold_state(USDC, row.hold_id_hex, expected=("released",), new="released") is None


async def _cas_keeps_unnamed_fields(store: dispute_store.DisputeStore) -> None:
    row = a_hold(0)
    await store.record_holds([row])
    disputed = await store.cas_hold_state(
        XLM, row.hold_id_hex, expected=("held",), new="disputed", dispute_tx="dd" * 32, reason_hash_hex="ee" * 32
    )
    assert disputed is not None
    resolved = await store.cas_hold_state(
        XLM,
        row.hold_id_hex,
        expected=("disputed",),
        new="resolved",
        resolve_tx="ff" * 32,
        refund_bps=10_000,
        refund_stroops=120_000,
        paid_stroops=0,
    )
    assert resolved is not None
    assert (resolved.dispute_tx, resolved.reason_hash_hex) == ("dd" * 32, "ee" * 32)
    assert (resolved.refund_bps, resolved.refund_stroops, resolved.paid_stroops) == (10_000, 120_000, 0)
    assert isinstance(resolved.refund_stroops, int)


async def _attempts_and_window(store: dispute_store.DisputeStore) -> None:
    row = a_hold(0, release_after_estimated=True)
    await store.record_holds([row])
    noted = await store.cas_hold_state(
        XLM,
        row.hold_id_hex,
        expected=("held",),
        new="held",
        release_attempts=2,
        last_error="transfer_failed",
        release_after=1_800_090_000,
        release_after_estimated=False,
    )
    assert noted is not None
    assert (noted.release_attempts, noted.last_error, noted.release_after) == (2, "transfer_failed", 1_800_090_000)
    assert noted.release_after_estimated is False


async def _open_holds(store: dispute_store.DisputeStore) -> None:
    rows = [a_hold(i) for i in range(4)]
    await store.record_holds(rows)
    await store.cas_hold_state(XLM, rows[1].hold_id_hex, expected=("held",), new="disputed")
    await store.cas_hold_state(XLM, rows[2].hold_id_hex, expected=("held",), new="released")
    await store.cas_hold_state(XLM, rows[3].hold_id_hex, expected=("held",), new="disputed")
    await store.cas_hold_state(XLM, rows[3].hold_id_hex, expected=("disputed",), new="resolved")
    open_ = await store.open_holds()
    assert [(h.hold_id_hex, h.state) for h in open_] == [
        (rows[0].hold_id_hex, "held"),
        (rows[1].hold_id_hex, "disputed"),
    ]


async def _reasons(store: dispute_store.DisputeStore) -> None:
    await store.stash_reason(XLM, "01" * 32, "aa" * 32, PAYER, "wrong language", created_at=NOW)
    await store.stash_reason(XLM, "01" * 32, "aa" * 32, PAYER, "wrong language", created_at=NOW + 1)
    assert await store.reason_for(XLM, "01" * 32, "aa" * 32) == "wrong language"
    assert await store.reason_for(USDC, "01" * 32, "aa" * 32) is None
    assert await store.reason_for(XLM, "01" * 32, "bb" * 32) is None


async def _resolving_stamps_no_verdict_time(store: dispute_store.DisputeStore) -> None:
    # `resolved_at` is the verdict's time: `resolving` (a resolve in flight)
    # and a reopen are not verdicts, and only the final status stamps it.
    opened = await store.open_dispute(
        dispute_store.DisputeRecord(
            id="dsp_v3store",
            job_id_hex=JOB,
            task_id=TASK,
            step_index=0,
            agent_id="agt_a",
            payer=PAYER,
            reason="wrong language",
            status="open",
            charged_usdc=0.12,
            creditable_usdc=0.12,
            opened_at=NOW,
        )
    )
    resolving = await store.append_status(opened.id, "resolving", note="n", expected_status="open")
    assert resolving is not None and resolving.resolved_at is None
    reopened = await store.append_status(opened.id, "open", expected_status="resolving")
    assert reopened is not None and reopened.resolved_at is None
    await store.append_status(opened.id, "resolving", note="n", expected_status="open")
    refunded = await store.append_status(opened.id, "refunded", expected_status="resolving")
    assert refunded is not None and refunded.resolved_at is not None


CHECKS = [
    _record_and_read,
    _same_id_on_two_escrows,
    _cas,
    _cas_keeps_unnamed_fields,
    _attempts_and_window,
    _open_holds,
    _reasons,
    _resolving_stamps_no_verdict_time,
]


@pytest.mark.parametrize("check", CHECKS, ids=lambda c: c.__name__.strip("_"))
def test_hold_store_in_memory(check: Check) -> None:
    on_memory(check)


@pytest.mark.parametrize("check", CHECKS, ids=lambda c: c.__name__.strip("_"))
def test_hold_store_on_postgres(check: Check, pg_dsn: str) -> None:
    on_postgres(check, pg_dsn)


def test_hold_row_refuses_an_unknown_state() -> None:
    with pytest.raises(ValueError, match="hold state"):
        a_hold(0, state="pending")


def test_holds_ddl_keys_on_escrow_and_hold_and_indexes_open_states() -> None:
    ddl = dispute_store._CREATE_ESCROW_HOLDS_SQL
    assert "PRIMARY KEY (escrow, hold_id_hex)" in ddl
    assert "WHERE state IN ('held', 'disputed')" in ddl
    assert "amount_stroops   BIGINT NOT NULL" in ddl
    assert "PRIMARY KEY (escrow, hold_id_hex, reason_hash_hex)" in dispute_store._CREATE_DISPUTE_REASONS_SQL


def test_v3_dispute_statuses_exist_and_resolving_is_unfinished() -> None:
    assert {"resolving", "refunded"} <= set(dispute_store.DisputeStatus.__args__)
    assert "resolving" in dispute_store._UNFINISHED
    assert "refunded" not in dispute_store._UNFINISHED
