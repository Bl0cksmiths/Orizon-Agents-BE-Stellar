"""The metrics stores: chain events, cursors, dispatch outcomes and metric rows (S2-12).

Every behaviour is run against both stores through one fixture: the in-memory
store the hermetic suite and a DB-less demo use, and the Postgres store on a
real Postgres 16 (`pg_dsn`). The Postgres variant carries the `postgres`
marker, so CI's required mode refuses to let it skip.

What the stores promise:
  - an event is stored once per (contract, event id), however often a page is
    re-read, and two same-topic events of one transaction are both kept (R-14);
  - the cursor moves with its rows in one transaction, and never backwards;
  - outcomes older than 90 days are pruned on the write path, at most hourly;
  - `ensure_rows` adds missing rows and never overwrites or deletes one;
  - money is an exact integer end to end.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from pg_support import fetch, run

from app.config import settings
from app.services import agent_metrics
from app.services.agent_metrics import (
    AgentMetrics,
    DispatchOutcome,
    InMemoryMetricsStore,
    MetricsStore,
    PostgresMetricsStore,
)
from app.services.chain_ingest import ChainEventRow
from app.services.store_errors import StoreUnavailable

ESCROW = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"
LEDGER = "CDCSOBEVZUPQZV5GV4D6KYHZCLNGW2KXY74RUHSZ3EZUXF34DPW422ZT"
NOW = 1_797_500_000.0
DAY = 86_400.0


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


Body = Callable[[MetricsStore], Awaitable[None]]


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_store(kind: str, clock: Clock, request: pytest.FixtureRequest) -> Iterator[Callable[[], MetricsStore]]:
    """A factory for the store under test; every store it makes shares one database."""
    dsn = request.getfixturevalue("pg_dsn") if kind == "postgres" else None
    memory = InMemoryMetricsStore(clock=clock)

    def make() -> MetricsStore:
        return PostgresMetricsStore(dsn, clock=clock) if dsn else memory

    yield make


def _run(make: Callable[[], MetricsStore], body: Body) -> None:
    store = make()
    run(store, body(store))


def _row(
    event_id: str,
    *,
    contract: str = ESCROW,
    kind: Any = "escrow_v2",
    topic: tuple[str, ...] = ("charged", "agt_09l5"),
    data: Any = None,
    ledger: int = 6_198_014,
    tx_hash: str = "ab" * 32,
    at: float = NOW - DAY,
    agent_id: str | None = "agt_09l5",
) -> ChainEventRow:
    return ChainEventRow(
        contract=contract,
        kind=kind,
        event_id=event_id,
        ledger=ledger,
        tx_hash=tx_hash,
        topic=topic,
        data=data if data is not None else ["aa", "bb", 240_000, "cc"],
        at=at,
        agent_id=agent_id,
    )


def _outcome(agent_id: str = "agt_09l5", *, at: float = NOW, failure: str | None = None) -> DispatchOutcome:
    return DispatchOutcome(
        agent_id=agent_id,
        task_id="tsk_1",
        plan_id="pln_1",
        step_index=0,
        at=at,
        outcome="failed" if failure else "delivered",
        failure_class=failure,
        latency_ms=1_234,
        deadline_ms=120_000,
        executor="built_in",
    )


# ── chain events and the cursor ────────────────────────────────────────────


def test_the_same_page_twice_stores_once(make_store: Callable[[], MetricsStore]) -> None:
    rows = [_row("0026620267430187008-0000000001"), _row("0026620267430187008-0000000002")]

    async def body(store: MetricsStore) -> None:
        assert await store.append_events(rows, contract=ESCROW, last_ledger=6_200_000, paging_token="t1") == 2
        assert await store.append_events(rows, contract=ESCROW, last_ledger=6_200_000, paging_token="t1") == 0
        assert await store.count_events(ESCROW) == 2

    _run(make_store, body)


def test_ledger_v3_agents_are_the_agents_its_events_name(make_store: Callable[[], MetricsStore]) -> None:
    ledger_v3 = "CLEDGERV3"
    rows = [
        _row("e-1", contract=ledger_v3, kind="ledger_v3", topic=("v3", "rated", "agt_a"), agent_id="agt_a"),
        _row("e-2", contract=ledger_v3, kind="ledger_v3", topic=("v3", "disputed", "agt_b"), agent_id="agt_b"),
        _row("e-3", contract=ledger_v3, kind="ledger_v3", topic=("v3", "rated", "agt_a"), agent_id="agt_a"),
        _row("e-4", contract=ledger_v3, kind="ledger_v3", topic=("v3", "allow"), agent_id=None),
        _row("e-5"),
    ]

    async def body(store: MetricsStore) -> None:
        assert await store.ledger_v3_agents() == set()
        await store.append_events(rows, contract=ledger_v3, last_ledger=6_200_000, paging_token="t1")
        assert await store.ledger_v3_agents() == {"agt_a", "agt_b"}

    _run(make_store, body)


def test_two_same_topic_events_in_one_tx_are_both_kept(make_store: Callable[[], MetricsStore]) -> None:
    """One agent serving two steps of one settle: two `charged` events with the
    same contract, transaction, topic and ledger. Only the event id differs."""
    first = _row("0026620267430187008-0000000001")
    second = _row("0026620267430187008-0000000002")

    async def body(store: MetricsStore) -> None:
        assert await store.append_events([first, second], contract=ESCROW, last_ledger=1, paging_token=None) == 2

    _run(make_store, body)


def test_the_same_event_id_on_two_contracts_is_two_rows(make_store: Callable[[], MetricsStore]) -> None:
    async def body(store: MetricsStore) -> None:
        await store.append_events([_row("e-1")], contract=ESCROW, last_ledger=1, paging_token=None)
        added = await store.append_events(
            [_row("e-1", contract=LEDGER, kind="ledger_v2", topic=("rated", "agt_09l5"))],
            contract=LEDGER,
            last_ledger=1,
            paging_token=None,
        )
        assert added == 1

    _run(make_store, body)


def test_rows_and_their_cursor_land_together(make_store: Callable[[], MetricsStore], clock: Clock) -> None:
    async def body(store: MetricsStore) -> None:
        await store.append_events([_row("e-1")], contract=ESCROW, last_ledger=6_200_000, paging_token="tok-1")
        cursors = await store.load_cursors()
        assert set(cursors) == {ESCROW}
        stored = cursors[ESCROW]
        assert (stored.last_ledger, stored.paging_token, stored.updated_at) == (6_200_000, "tok-1", NOW)

    _run(make_store, body)


def test_the_cursor_never_moves_backwards(make_store: Callable[[], MetricsStore]) -> None:
    """Two processes overlap for a minute at every deploy: the slower one's
    older cursor must not drag the stored one back (it would only re-read,
    but a stored cursor that regresses past retention records a false gap)."""

    async def body(store: MetricsStore) -> None:
        await store.put_cursor(ESCROW, 6_200_000, "tok-new")
        await store.put_cursor(ESCROW, 6_100_000, "tok-old")
        await store.append_events([_row("e-1")], contract=ESCROW, last_ledger=6_150_000, paging_token="tok-mid")
        stored = (await store.load_cursors())[ESCROW]
        assert (stored.last_ledger, stored.paging_token) == (6_200_000, "tok-new")

    _run(make_store, body)


def test_a_checkpoint_stores_the_cursor_alone(make_store: Callable[[], MetricsStore]) -> None:
    async def body(store: MetricsStore) -> None:
        await store.put_cursor(LEDGER, 6_250_000, None)
        assert (await store.load_cursors())[LEDGER].last_ledger == 6_250_000
        assert await store.count_events(LEDGER) == 0

    _run(make_store, body)


def test_no_stored_cursor_reads_as_none(make_store: Callable[[], MetricsStore]) -> None:
    async def body(store: MetricsStore) -> None:
        assert await store.load_cursors() == {}

    _run(make_store, body)


def test_stored_rows_keep_every_field_exactly(pg_dsn: str, clock: Clock) -> None:
    huge = 2**100 + 7
    row = _row("e-1", data=["aa", "bb", huge, "cc"], topic=("charged", "agt_09l5"))
    store = PostgresMetricsStore(pg_dsn, clock=clock)

    run(store, store.append_events([row], contract=ESCROW, last_ledger=1, paging_token=None))

    (stored,) = asyncio.run(fetch(pg_dsn, "SELECT * FROM chain_events"))
    assert stored["contract"] == ESCROW and stored["kind"] == "escrow_v2"
    assert stored["event_id"] == "e-1" and stored["ledger"] == 6_198_014
    assert stored["topic"] == ["charged", "agt_09l5"]
    assert stored["agent_id"] == "agt_09l5" and stored["at"] == NOW - DAY
    assert '"cc"' in stored["data"] and str(huge) in stored["data"]  # JSONB keeps the integer exactly


def test_a_kind_outside_the_five_is_refused_by_the_table(pg_dsn: str) -> None:
    store = PostgresMetricsStore(pg_dsn)

    with pytest.raises(Exception, match="kind"):
        run(
            store,
            store.append_events([_row("e-1", kind="escrow_v9")], contract=ESCROW, last_ledger=1, paging_token=None),
        )


# ── dispatch outcomes ──────────────────────────────────────────────────────


def test_outcomes_are_recorded(make_store: Callable[[], MetricsStore]) -> None:
    async def body(store: MetricsStore) -> None:
        await store.record_outcomes([_outcome(), _outcome(failure="step_timeout")])
        assert await store.count_outcomes("agt_09l5") == 2

    _run(make_store, body)


def test_outcomes_past_90_days_are_pruned_on_the_write_path_at_most_hourly(
    make_store: Callable[[], MetricsStore], clock: Clock
) -> None:
    async def body(store: MetricsStore) -> None:
        await store.record_outcomes([_outcome(at=NOW - 91 * DAY), _outcome(at=NOW - 10 * DAY)])
        # The first write pruned before inserting, so the old row was not there yet.
        assert await store.count_outcomes("agt_09l5") == 2
        clock.now += 1_800  # half an hour: no prune yet
        await store.record_outcomes([_outcome(at=clock.now)])
        assert await store.count_outcomes("agt_09l5") == 3
        clock.now += 1_801  # past the hour since the last prune
        await store.record_outcomes([_outcome(at=clock.now)])
        assert await store.count_outcomes("agt_09l5") == 3  # the 91-day row went, the new one came

    _run(make_store, body)


@pytest.mark.parametrize("bad", ["Not-A-Class", "x" * 40])
def test_a_failure_class_outside_the_vocabulary_is_refused(pg_dsn: str, bad: str) -> None:
    store = PostgresMetricsStore(pg_dsn)

    with pytest.raises(Exception, match="failure_class"):
        run(store, store.record_outcomes([_outcome(failure=bad)]))


# ── metric rows ────────────────────────────────────────────────────────────


def test_ensure_rows_creates_zero_rows_and_never_overwrites(make_store: Callable[[], MetricsStore]) -> None:
    async def body(store: MetricsStore) -> None:
        assert await store.ensure_rows(["agt_a", "agt_b"]) == 2
        assert await store.ensure_rows(["agt_a", "agt_b", "agt_c"]) == 1
        rows = await store.get_many(["agt_a", "agt_b", "agt_c", "agt_unknown"])
        assert set(rows) == {"agt_a", "agt_b", "agt_c"}
        row = rows["agt_a"]
        assert (row.dispatches, row.delivered, row.fail_by_class, row.p90_ms) == (0, 0, {}, None)
        assert (row.settled_jobs, row.settled_stroops, row.disputes, row.upheld_disputes) == (0, 0, 0, 0)
        assert row.window_days == agent_metrics.WINDOW_DAYS
        # Never computed: dated at the epoch, so a reader sees it as stale at once.
        assert row.updated_at == 0.0

    _run(make_store, body)


def test_get_many_of_nothing_reads_nothing(make_store: Callable[[], MetricsStore]) -> None:
    async def body(store: MetricsStore) -> None:
        assert await store.get_many([]) == {}
        assert await store.ensure_rows([]) == 0

    _run(make_store, body)


def test_settled_stroops_round_trips_as_int(make_store: Callable[[], MetricsStore]) -> None:
    huge = 10**30 + 1
    metrics = AgentMetrics(
        agent_id="agt_a",
        window_days=30,
        dispatches=3,
        delivered=2,
        fail_by_class={"step_timeout": 1},
        p90_ms=900,
        upheld_disputes=0,
        disputes=0,
        settled_jobs=2,
        settled_stroops=huge,
        last_seen_at=NOW,
        last_claim_at=None,
        updated_at=NOW,
    )

    async def body(store: MetricsStore) -> None:
        await store.upsert_metrics(metrics)
        got = (await store.get_many(["agt_a"]))["agt_a"]
        assert got.settled_stroops == huge and type(got.settled_stroops) is int
        assert got == metrics

    _run(make_store, body)


# ── the store as a dependency ──────────────────────────────────────────────


def test_an_unreachable_database_is_store_unavailable() -> None:
    store = PostgresMetricsStore("postgresql://nobody@127.0.0.1:1/none")

    with pytest.raises(StoreUnavailable) as caught:
        run(store, store.load_cursors())

    assert caught.value.store == agent_metrics.STORE_NAME


def test_the_schema_is_created_once_and_twice_is_harmless(pg_dsn: str) -> None:
    async def both() -> None:
        first, second = PostgresMetricsStore(pg_dsn), PostgresMetricsStore(pg_dsn)
        try:
            await asyncio.gather(first.load_cursors(), second.load_cursors())
        finally:
            await first.close()
            await second.close()

    asyncio.run(both())
    tables = asyncio.run(
        fetch(pg_dsn, "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
    )
    assert {"chain_events", "chain_cursor", "dispatch_outcomes", "agent_metrics"} <= {t["table_name"] for t in tables}


def test_the_in_memory_store_is_bounded() -> None:
    store = InMemoryMetricsStore(max_events=3, max_outcomes=2, max_agents=2)

    async def body() -> None:
        await store.append_events([_row(f"e-{i}") for i in range(5)], contract=ESCROW, last_ledger=1, paging_token=None)
        await store.record_outcomes([_outcome() for _ in range(4)])
        await store.ensure_rows(["agt_a", "agt_b", "agt_c"])
        assert await store.count_events(ESCROW) == 3
        assert await store.count_outcomes("agt_09l5") == 2
        assert len(await store.get_many(["agt_a", "agt_b", "agt_c"])) == 2

    asyncio.run(body())


def test_the_process_store_follows_the_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        monkeypatch.setattr(settings, "database_url", "")
        assert isinstance(agent_metrics.get_metrics_store(), InMemoryMetricsStore)
        assert agent_metrics.get_metrics_store() is agent_metrics.get_metrics_store()
        await agent_metrics.close_metrics_store()
        monkeypatch.setattr(settings, "database_url", "postgresql://nobody@127.0.0.1:1/none")
        assert isinstance(agent_metrics.get_metrics_store(), PostgresMetricsStore)
        await agent_metrics.close_metrics_store()
        await agent_metrics.close_metrics_store()  # twice is harmless

    asyncio.run(body())
