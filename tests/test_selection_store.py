"""The selection record store (S2-24): rows per served step, a retried write, 90-day retention.

Follows S2-12's store conventions (`agent_metrics`): a small lazy pool, the
table made on first use, connection failures as `StoreUnavailable`, nothing
on a timer. A write the database could not take stays queued and goes out
with the next plan's rows; retention is pruned at most hourly on the write
path, the first write after boot included. The Postgres half runs the real
SQL (tests/conftest.py `pg_dsn`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import pytest

from app.schemas import PlanStep, SelectionCandidate, StepSelection
from app.services import selection_store
from app.services.selection_store import (
    PENDING_MAX,
    PRUNE_INTERVAL_SECONDS,
    RETENTION_SECONDS,
    Appearance,
    InMemorySelectionStore,
    PostgresSelectionStore,
    SelectionRow,
    rows_for,
    summarize,
)
from app.services.store_errors import StoreUnavailable

NOW = 1_800_000_000.0
OWNER = "G" + "D" * 55


def _candidate(agent_id: str, **overrides: Any) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "agent_name": f"name of {agent_id}",
        "role": "copy",
        "admission": "built_in",
        "score": 6_000,
        "lower_bound": 6_500,
        "metrics": {
            "dispatches": 3,
            "delivered": 3,
            "counted_failures": 0,
            "delivered_bps": 10_000,
            "p90_ms": 900,
            "upheld_disputes": 0,
            "settled_jobs": 2,
            "settled_stroops": "1200000",
            "dispute_ub_bps": 1_000,
            "quality_lb_bps": 6_500,
            "reliability_lb_bps": 5_000,
            "speed_bps": 9_000,
            "value_bps": 8_000,
            "verdict": "fresh",
        },
        "eligible": True,
        "exclusion": None,
        "exploration": False,
        "rank": 1,
        "shortlisted": True,
        "chosen": False,
        "executor": "built_in",
        **overrides,
    }


def _step(chosen: str, candidates: Sequence[dict[str, Any]], *, reason: str = "best fit", **sel: Any) -> PlanStep:
    return PlanStep(
        agent_id=chosen,
        rationale="does it",
        price_stroops=100_000,
        est_eta_seconds=1.0,
        role="copy",
        selection=StepSelection(
            role="copy",
            reason=reason,
            path=sel.get("path", "planner"),
            exploration=sel.get("exploration", False),
            candidates=[SelectionCandidate.model_validate(c) for c in candidates],
            excluded_more=sel.get("excluded_more", 0),
        ),
    )


def _row(plan_id: str = "pln_00000001", step_index: int = 0, *, at: float = NOW, **kw: Any) -> SelectionRow:
    candidates = kw.pop("candidates", [{**_candidate("agt_01h8", chosen=True), "owner": OWNER}])
    return SelectionRow(
        plan_id=plan_id,
        step_index=step_index,
        plan_steps=kw.pop("plan_steps", step_index + 1),
        role="copy",
        chosen=kw.pop("chosen", "agt_01h8"),
        reason=kw.pop("reason", "best fit"),
        exploration=kw.pop("exploration", False),
        path=kw.pop("path", "planner"),
        excluded_more=0,
        candidates=candidates,
        at=at,
    )


# ── the operator's counts ──────────────────────────────────────


def test_the_counts_follow_shortlisted_not_eligible() -> None:
    summary = summarize(
        "a",
        30,
        [
            Appearance({"agent_id": "a", "chosen": True, "shortlisted": True}, 6_000, False),
            # Chosen while not on the list (a kit substitute): still chosen.
            Appearance({"agent_id": "a", "chosen": True, "shortlisted": False}, 6_000, False),
            Appearance({"agent_id": "a", "shortlisted": True, "score": 5_000}, 6_000, False),
            Appearance({"agent_id": "a", "shortlisted": True, "score": 6_000}, 6_000, False),
            Appearance({"agent_id": "a", "shortlisted": True, "score": 7_000}, 6_000, True),
            # Eligible, past the cut: excluded, never "not chosen".
            Appearance({"agent_id": "a", "eligible": True, "exclusion": "not_shortlisted"}, 6_000, False),
            Appearance({"agent_id": "a", "eligible": False, "exclusion": "below_floor"}, 6_000, False),
            Appearance({"agent_id": "a", "eligible": False, "exclusion": "below_floor"}, None, False),
        ],
    )

    assert (summary.shortlisted, summary.chosen, summary.not_chosen, summary.excluded) == (5, 2, 3, 3)
    assert summary.not_chosen_reasons == {"exploration": 1, "fit": 1, "outscored": 1}
    assert summary.exclusion_reasons == {"below_floor": 2, "not_shortlisted": 1}


def test_a_score_missing_on_either_side_is_fit_not_outscored() -> None:
    summary = summarize(
        "a",
        30,
        [
            Appearance({"agent_id": "a", "shortlisted": True, "score": None}, 6_000, False),
            Appearance({"agent_id": "a", "shortlisted": True, "score": 5_000}, None, False),
        ],
    )

    assert summary.not_chosen_reasons == {"fit": 2}


def test_nothing_weighed_is_all_zeros() -> None:
    summary = summarize("a", 7, [])

    assert (summary.window_days, summary.shortlisted, summary.chosen, summary.not_chosen, summary.excluded) == (
        7,
        0,
        0,
        0,
        0,
    )
    assert (summary.not_chosen_reasons, summary.exclusion_reasons) == ({}, {})


# ── rows from a served plan ────────────────────────────────────


def test_a_row_per_recorded_step_with_owner_and_without_name() -> None:
    steps = [
        _step("agt_01h8", [_candidate("agt_01h8", chosen=True), _candidate("ext_a", executor="external")]),
        PlanStep(agent_id="agt_11c0", rationale="x", price_stroops=1, est_eta_seconds=1.0),
        _step("ext_a", [_candidate("ext_a", chosen=True, executor="external")], path="fallback"),
    ]

    rows = rows_for("pln_0000000a", steps, {"agt_01h8": "GTREASURY", "ext_a": OWNER}, at=NOW)

    assert [(r.step_index, r.plan_steps, r.chosen, r.path) for r in rows] == [
        (0, 3, "agt_01h8", "planner"),
        (2, 3, "ext_a", "fallback"),
    ]
    first = rows[0].candidates
    assert [c["owner"] for c in first] == ["GTREASURY", OWNER]
    assert all("agent_name" not in c for c in first)
    assert [c["executor"] for c in first] == ["built_in", "external"]
    assert first[0]["metrics"]["settled_stroops"] == "1200000"


def test_text_postgres_refuses_is_cleaned() -> None:
    step = _step("agt_01h8", [_candidate("agt_01h8", chosen=True, exclusion="x\x00y")], reason="a\x00b\ud800c")

    (row,) = rows_for("pln_0000000b", [step], {}, at=NOW)

    assert row.reason == "ab\ufffdc"
    assert row.candidates[0]["exclusion"] == "xy"


# ── the in-memory store ────────────────────────────────────────


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_memory_keeps_the_first_copy_of_a_step() -> None:
    store = InMemorySelectionStore(clock=_Clock(NOW))

    asyncio.run(store.record([_row(reason="first"), _row(step_index=1, plan_steps=2)]))
    asyncio.run(store.record([_row(reason="second")]))

    rows = asyncio.run(store.plan_rows("pln_00000001"))
    assert [(r.step_index, r.reason) for r in rows] == [(0, "first"), (1, "best fit")]


def test_memory_prunes_on_the_first_write_then_at_most_hourly() -> None:
    clock = _Clock(NOW)
    store = InMemorySelectionStore(clock=clock)
    old = NOW - RETENTION_SECONDS - 1

    asyncio.run(store.record([_row("pln_000000aa", at=old)]))
    # The first write pruned before it inserted, so a row already past
    # retention that it brought in itself survives until the next prune.
    assert asyncio.run(store.plan_rows("pln_000000aa"))

    clock.now = NOW + PRUNE_INTERVAL_SECONDS - 1
    asyncio.run(store.record([_row("pln_000000bb")]))
    assert asyncio.run(store.plan_rows("pln_000000aa"))

    clock.now = NOW + PRUNE_INTERVAL_SECONDS
    asyncio.run(store.record([]))
    assert asyncio.run(store.plan_rows("pln_000000aa")) == []
    assert asyncio.run(store.plan_rows("pln_000000bb"))


def test_memory_appearances_are_bounded_by_the_window() -> None:
    store = InMemorySelectionStore(clock=_Clock(NOW))
    candidates = [
        {**_candidate("agt_01h8", chosen=True, score=7_000), "owner": None},
        {**_candidate("ext_a", score=5_000), "owner": OWNER},
    ]
    asyncio.run(
        store.record(
            [
                _row("pln_00000001", candidates=candidates, at=NOW - 10),
                _row("pln_00000002", candidates=candidates, at=NOW - 86_400 * 40, exploration=True),
            ]
        )
    )

    (seen,) = asyncio.run(store.appearances("ext_a", since=NOW - 86_400 * 30))

    assert (seen.candidate["agent_id"], seen.chosen_score, seen.step_exploration) == ("ext_a", 7_000, False)


def test_memory_is_bounded() -> None:
    store = InMemorySelectionStore(clock=_Clock(NOW), max_rows=3)

    asyncio.run(store.record([_row(f"pln_0000000{n}") for n in range(5)]))

    assert [len(asyncio.run(store.plan_rows(f"pln_0000000{n}"))) for n in range(5)] == [0, 0, 1, 1, 1]


# ── the write path ─────────────────────────────────────────────


class _Flaky(InMemorySelectionStore):
    """A store whose database is down until `up` is set, counting every write it was asked for."""

    def __init__(self) -> None:
        super().__init__(clock=_Clock(NOW))
        self.up = False
        self.calls = 0
        self.refuse = False

    async def record(self, rows: Sequence[SelectionRow]) -> None:
        self.calls += 1
        if self.refuse:
            raise ValueError("a value the column refuses")
        if not self.up:
            raise StoreUnavailable(selection_store.STORE_NAME, OSError("connection refused"))
        await super().record(rows)


def _served(plan_id: str) -> list[PlanStep]:
    return [_step("agt_01h8", [_candidate("agt_01h8", chosen=True)])]


@pytest.fixture
def flaky(monkeypatch: pytest.MonkeyPatch) -> _Flaky:
    store = _Flaky()
    monkeypatch.setattr(selection_store, "_store", store)
    return store


def test_a_failed_write_is_retried_by_the_next_plan_not_a_timer(flaky: _Flaky) -> None:
    async def go() -> None:
        selection_store.record_soon("pln_00000001", _served("pln_00000001"), {}, at=NOW)
        await selection_store.flush()
        assert (flaky.calls, selection_store.pending_count()) == (1, 1)
        # Nothing runs until the next plan: the writer has stopped.
        await asyncio.sleep(0.05)
        assert flaky.calls == 1

        flaky.up = True
        selection_store.record_soon("pln_00000002", _served("pln_00000002"), {}, at=NOW)
        await selection_store.flush()

    asyncio.run(go())

    assert selection_store.pending_count() == 0
    assert [len(asyncio.run(flaky.plan_rows(p))) for p in ("pln_00000001", "pln_00000002")] == [1, 1]


def test_the_outage_is_logged_once(flaky: _Flaky, caplog: pytest.LogCaptureFixture) -> None:
    async def go() -> None:
        for n in range(3):
            selection_store.record_soon(f"pln_0000000{n}", _served("x"), {}, at=NOW)
            await selection_store.flush()

    with caplog.at_level(logging.WARNING, logger="app.services.selection_store"):
        asyncio.run(go())

    assert len([r for r in caplog.records if "could not store" in r.getMessage()]) == 1


def test_the_buffer_drops_the_oldest_past_its_bound(flaky: _Flaky) -> None:
    async def go() -> None:
        for n in range(PENDING_MAX + 7):
            selection_store.record_soon(f"pln_{n:08x}", _served("x"), {}, at=NOW)
        await selection_store.flush()

    asyncio.run(go())

    assert selection_store.pending_count() == PENDING_MAX
    assert selection_store._pending[0].plan_id == f"pln_{7:08x}"


def test_rows_the_store_refuses_are_dropped_not_retried_forever(flaky: _Flaky) -> None:
    flaky.refuse = True

    async def go() -> None:
        selection_store.record_soon("pln_00000001", _served("x"), {}, at=NOW)
        await selection_store.flush()

    asyncio.run(go())

    assert selection_store.pending_count() == 0


def test_queuing_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any, **kwargs: Any) -> list[SelectionRow]:
        raise RuntimeError("boom")

    monkeypatch.setattr(selection_store, "rows_for", broken)

    selection_store.record_soon("pln_00000001", [], {}, at=NOW)


def test_close_reports_what_was_never_stored(flaky: _Flaky, caplog: pytest.LogCaptureFixture) -> None:
    async def go() -> None:
        selection_store.record_soon("pln_00000001", _served("x"), {}, at=NOW)
        await selection_store.flush()
        await selection_store.close_selection_store()
        await selection_store.close_selection_store()

    with caplog.at_level(logging.WARNING, logger="app.services.selection_store"):
        asyncio.run(go())

    assert "1 row(s) still queued at shutdown are lost" in caplog.text
    assert selection_store.pending_count() == 0


# ── Postgres ───────────────────────────────────────────────────


def test_postgres_round_trip_conflict_and_text(pg_dsn: str) -> None:
    step = _step(
        "agt_01h8",
        [_candidate("agt_01h8", chosen=True, score=7_000), _candidate("ext_a", executor="external")],
        reason="planner said \x00 \ud83d",
    )
    rows = rows_for("pln_0000000c", [step], {"ext_a": OWNER}, at=NOW)

    async def go() -> tuple[list[SelectionRow], list[Appearance]]:
        store = PostgresSelectionStore(pg_dsn, clock=_Clock(NOW))
        try:
            await store.record(rows)
            await store.record([_row("pln_0000000c", reason="a retry's second copy")])
            return await store.plan_rows("pln_0000000c"), await store.appearances("ext_a", since=NOW - 60)
        finally:
            await store.close()

    stored, seen = asyncio.run(go())

    assert stored == rows
    assert stored[0].reason == "planner said  \ufffd"
    (appearance,) = seen
    assert (appearance.candidate["owner"], appearance.chosen_score, appearance.step_exploration) == (
        OWNER,
        7_000,
        False,
    )


def test_postgres_prunes_on_the_first_write_then_hourly(pg_dsn: str) -> None:
    clock = _Clock(NOW)

    async def go() -> list[int]:
        seed = PostgresSelectionStore(pg_dsn, clock=_Clock(NOW - RETENTION_SECONDS - 10))
        await seed.record([_row("pln_000000aa", at=NOW - RETENTION_SECONDS - 5)])
        await seed.close()
        store = PostgresSelectionStore(pg_dsn, clock=clock)
        counts = []
        try:
            await store.record([_row("pln_000000bb")])  # first write after "boot": prunes
            counts.append(len(await store.plan_rows("pln_000000aa")))
            await store.record([_row("pln_000000cc", at=NOW - RETENTION_SECONDS - 1)])
            clock.now = NOW + PRUNE_INTERVAL_SECONDS - 1
            await store.record([])
            counts.append(len(await store.plan_rows("pln_000000cc")))
            clock.now = NOW + PRUNE_INTERVAL_SECONDS
            await store.record([])
            counts.append(len(await store.plan_rows("pln_000000cc")))
            counts.append(len(await store.plan_rows("pln_000000bb")))
        finally:
            await store.close()
        return counts

    assert asyncio.run(go()) == [0, 1, 0, 1]


def test_postgres_appearances_follow_the_window(pg_dsn: str) -> None:
    candidates = [
        {**_candidate("agt_01h8", chosen=True, score=7_000), "owner": None},
        {**_candidate("ext_a", score=5_000), "owner": OWNER},
    ]

    async def go() -> list[Appearance]:
        store = PostgresSelectionStore(pg_dsn, clock=_Clock(NOW))
        try:
            await store.record(
                [
                    _row("pln_00000001", candidates=candidates, at=NOW - 10, exploration=True),
                    _row("pln_00000002", candidates=candidates, at=NOW - 86_400 * 40),
                    _row("pln_00000003", candidates=candidates[:1], at=NOW - 10),
                ]
            )
            return await store.appearances("ext_a", since=NOW - 86_400 * 30)
        finally:
            await store.close()

    (seen,) = asyncio.run(go())

    assert (seen.candidate["agent_id"], seen.chosen_score, seen.step_exploration) == ("ext_a", 7_000, True)


def test_postgres_refuses_an_unknown_path(pg_dsn: str) -> None:
    async def go() -> None:
        store = PostgresSelectionStore(pg_dsn, clock=_Clock(NOW))
        try:
            await store.record([_row(path="model")])
        finally:
            await store.close()

    with pytest.raises(Exception, match="check"):
        asyncio.run(go())


def test_an_unreachable_postgres_is_store_unavailable() -> None:
    store = PostgresSelectionStore("postgresql://nobody@127.0.0.1:1/none")

    with pytest.raises(StoreUnavailable):
        asyncio.run(store.record([_row()]))
