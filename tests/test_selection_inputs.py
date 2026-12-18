"""Selection's reads and upkeep per decompose, and its coverage reading (S2-13 row 11).

One metrics read per decompose, bounded at two seconds: a cold or failing
store falls back to the priors and never blocks or fails a plan. Upkeep is
separate and decompose-only: it asks S2-12 to refresh missing or day-old rows
in the background, so the offline report (which only reads) can never write.
Coverage is memory only, for `/readiness`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

import pytest

from app.services import agent_metrics, selection
from app.services.agent_metrics import AgentMetrics
from app.services.store_errors import StoreUnavailable

NOW = 1_799_409_600.0


def _row(agent_id: str, *, updated_at: float = NOW) -> AgentMetrics:
    return AgentMetrics(
        agent_id=agent_id,
        window_days=30,
        dispatches=0,
        delivered=0,
        fail_by_class={},
        p90_ms=None,
        upheld_disputes=0,
        disputes=0,
        settled_jobs=0,
        settled_stroops=0,
        last_seen_at=None,
        last_claim_at=None,
        updated_at=updated_at,
    )


class _Store:
    def __init__(
        self, rows: dict[str, AgentMetrics] | None = None, *, fail: Exception | None = None, hang: bool = False
    ):
        self.rows = rows or {}
        self.fail = fail
        self.hang = hang
        self.reads: list[list[str]] = []

    async def get_many(self, agent_ids: Sequence[str]) -> dict[str, AgentMetrics]:
        self.reads.append(list(agent_ids))
        if self.hang:
            await asyncio.sleep(10)
        if self.fail is not None:
            raise self.fail
        return {a: r for a, r in self.rows.items() if a in agent_ids}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store({"agt_01h8": _row("agt_01h8")})
    monkeypatch.setattr(agent_metrics, "get_metrics_store", lambda: s)
    return s


def test_one_read_for_every_agent_of_the_decompose(store: _Store) -> None:
    rows = asyncio.run(selection.load_metrics(["agt_02k2", "agt_01h8"]))

    assert store.reads == [["agt_01h8", "agt_02k2"]]
    assert set(rows) == {"agt_01h8"}


def test_no_agents_no_read(store: _Store) -> None:
    assert asyncio.run(selection.load_metrics([])) == {}
    assert store.reads == []


@pytest.mark.parametrize("error", [StoreUnavailable("selection metrics", OSError("down")), RuntimeError("boom")])
def test_a_failing_store_scores_on_the_priors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    monkeypatch.setattr(agent_metrics, "get_metrics_store", lambda: _Store(fail=error))

    with caplog.at_level(logging.WARNING, logger="app.services.selection"):
        # None, not {}: "the read failed" must not read as "no rows", or the
        # decompose would ask for every agent's row to be rebuilt mid-outage.
        assert asyncio.run(selection.load_metrics(["agt_01h8"])) is None
    assert "priors" in caplog.text


def test_a_slow_store_is_abandoned_at_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_metrics, "get_metrics_store", lambda: _Store(hang=True))

    async def timed() -> tuple[dict[str, AgentMetrics] | None, float]:
        loop = asyncio.get_running_loop()
        start = loop.time()
        rows = await selection.load_metrics(["agt_01h8"], timeout=0.05)
        return rows, loop.time() - start

    rows, took = asyncio.run(timed())
    assert rows is None and took < 1.0


def test_the_read_is_bounded_at_two_seconds_by_default() -> None:
    assert selection.LOAD_TIMEOUT_SECONDS == 2.0


def test_upkeep_refreshes_missing_and_day_old_rows_only(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(agent_metrics, "request_refresh", lambda ids: asked.append(list(ids)))
    rows = {
        "agt_fresh": _row("agt_fresh", updated_at=NOW - 60),
        "agt_old": _row("agt_old", updated_at=NOW - agent_metrics.STALE_AFTER_SECONDS - 1),
        "agt_never": _row("agt_never", updated_at=0.0),
    }

    selection.schedule_upkeep(["agt_missing", "agt_old", "agt_fresh", "agt_never"], rows, now=NOW)

    assert asked == [["agt_missing", "agt_never", "agt_old"]]


def test_upkeep_with_nothing_due_asks_for_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(agent_metrics, "request_refresh", lambda ids: asked.append(list(ids)))

    selection.schedule_upkeep(["agt_fresh"], {"agt_fresh": _row("agt_fresh")}, now=NOW)

    assert asked == []


def test_upkeep_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(ids: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(agent_metrics, "request_refresh", broken)

    selection.schedule_upkeep(["agt_x"], {}, now=NOW)


# ── coverage ────────────────────────────────────────────────────────────────


def _metrics_record() -> selection.Metrics:
    return selection.Metrics(
        dispatches=0,
        delivered=0,
        counted_failures=0,
        delivered_bps=None,
        p90_ms=None,
        upheld_disputes=0,
        settled_jobs=0,
        settled_stroops=0,
        dispute_ub_bps=1683,
        quality_lb_bps=5677,
        reliability_lb_bps=5000,
        speed_bps=0,
        value_bps=10_000,
        verdict="fresh",
    )


def _cand(agent_id: str, role: str, *, rank: int | None, exclusion: selection.SelectionExclusion | None = None):
    return selection.Candidate(
        agent_id=agent_id,
        role=role,
        owner="G",
        admission="built_in",
        score_bps=5768,
        lower_bound_bps=5677,
        smoothed_bps=7000,
        metrics=_metrics_record(),
        eligible=exclusion in (None, "not_shortlisted"),
        exclusion=exclusion,
        rank=rank,
    )


def test_coverage_is_none_until_a_decompose_records_it() -> None:
    assert selection.coverage() is None


def test_coverage_counts_routable_agents_with_metrics_and_a_rank() -> None:
    lists = {
        "copy": selection.RoleShortlist("copy", (_cand("agt_a", "copy", rank=1),), ()),
        "design": selection.RoleShortlist(
            "design",
            (_cand("agt_b", "design", rank=1),),
            (
                _cand("agt_c", "design", rank=None, exclusion="below_floor"),
                _cand("agt_d", "design", rank=2, exclusion="not_shortlisted"),
            ),
        ),
    }
    metrics = {"agt_a": _row("agt_a"), "agt_b": _row("agt_b", updated_at=0.0)}

    selection.record_coverage(lists, ["agt_a", "agt_b", "agt_c", "agt_d"], metrics, now=NOW)

    got = selection.coverage()
    assert got is not None
    assert (got.computed_at, got.routable, got.with_metrics, got.ranked, got.roles) == (NOW, 4, 1, 3, 2)
    assert got.excluded_by_reason == {"below_floor": 1, "not_shortlisted": 1}


def test_reset_forgets_the_coverage() -> None:
    selection.record_coverage({}, [], {}, now=NOW)

    selection.reset()

    assert selection.coverage() is None
