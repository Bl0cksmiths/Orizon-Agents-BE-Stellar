"""The getEvents ingester: cursor, retention gaps, idle-time writes (S2-12).

The node is `Node`, a real `SorobanServer` on a scripted wire (`rpc_wire`) that
behaves as testnet RPC 30 did when probed on 17 and 18 December:
  - one getEvents call scans at most 10,000 ledgers and pages by event `limit`;
  - its `cursor` is a TOID: the last event's id, or the end of the last ledger
    scanned (`<ledger << 32 | 0xFFFFFFFF>-4294967295`), and it is reusable at the tip;
  - a cursor or startLedger outside the node's range is REFUSED with JSON-RPC
    -32600 "startLedger must be within the ledger range: <oldest> - <latest>",
    on both sides: below the oldest ledger and ahead of the latest;
  - getHealth answers the range in about 200 B, where getLatestLedger answers
    about 600 KB, so the ingester must never call the latter.

The store is the in-memory one unless a test says otherwise; the store tests
run both against each other (test_agent_metrics_store.py).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from pg_support import run
from rpc_wire import RpcError, WireServer, wire_event
from stellar_sdk import StrKey, scval

from app.config import settings
from app.services import agent_metrics, chain_ingest, reputation_svc
from app.services.agent_metrics import InMemoryMetricsStore, PostgresMetricsStore
from app.services.chain_ingest import ChainIngester
from app.services.store_errors import StoreUnavailable
from app.stellar import client as sc

ESCROW = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"
LEDGER = "CDCSOBEVZUPQZV5GV4D6KYHZCLNGW2KXY74RUHSZ3EZUXF34DPW422ZT"
ESCROW_V3 = StrKey.encode_contract(bytes([3]) * 32)

OLDEST = 1_000_000
WINDOW = 120_960
LATEST = OLDEST + WINDOW - 1
SAFETY = chain_ingest.RETENTION_SAFETY_LEDGERS
SCAN = 10_000
END = 4_294_967_295

LOGGER = "app.services.chain_ingest"


def end_cursor(ledger: int) -> str:
    return f"{(ledger << 32) | 0xFFFFFFFF:019d}-{END}"


def event_id(ledger: int, tx: int = 1, index: int = 1) -> str:
    return f"{(ledger << 32) | (tx << 12):019d}-{index:010d}"


def cursor_ledger(cursor: str) -> int:
    return int(cursor.split("-")[0]) >> 32


def charged(contract: str, ledger: int, *, agent: str = "agt_09l5", tx: int = 1, index: int = 1) -> dict[str, Any]:
    value = scval.to_vec(
        [
            scval.to_bytes(bytes(32)),
            scval.to_bytes(bytes([1]) * 32),
            sc.i128(240_000),
            scval.to_bytes(bytes([2]) * 16),
        ]
    )
    return wire_event(
        ledger=ledger,
        contract_id=contract,
        event_id=event_id(ledger, tx, index),
        topic=[sc.sym("charged").to_xdr(), sc.sym(agent).to_xdr()],
        value=value.to_xdr(),
        tx_hash=f"{tx:064x}",
    )


class Node(WireServer):
    """Testnet RPC 30, as far as the ingester can tell."""

    def __init__(self, *, oldest: int = OLDEST, latest: int = LATEST) -> None:
        super().__init__()
        self.oldest = oldest
        self.latest = latest
        self.events: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # What getHealth reports, when a test wants it to differ from the
        # range getEvents enforces (a node behind a balancer, a race).
        self.health_range: tuple[int, int] | None = None
        self.fail: Exception | None = None
        self.fail_events: Exception | None = None
        self.on_call: Callable[[str], None] | None = None

    def advance(self, ledgers: int) -> None:
        self.oldest += ledgers
        self.latest += ledgers

    def answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        if self.on_call is not None:
            self.on_call(method)
        if self.fail is not None:
            raise self.fail
        if method == "getHealth":
            oldest, latest = self.health_range or (self.oldest, self.latest)
            return {
                "status": "healthy",
                "latestLedger": latest,
                "latestLedgerCloseTime": "1797447309",
                "oldestLedger": oldest,
                "oldestLedgerCloseTime": "1796842510",
                "ledgerRetentionWindow": WINDOW,
            }
        if method == "getEvents":
            if self.fail_events is not None:
                raise self.fail_events
            return self._events(params)
        raise AssertionError(f"the ingester called {method}")

    def _refuse(self) -> RpcError:
        return RpcError(-32600, f"startLedger must be within the ledger range: {self.oldest} - {self.latest}")

    def _events(self, params: dict[str, Any]) -> dict[str, Any]:
        pagination = params.get("pagination") or {}
        cursor, limit = pagination.get("cursor"), pagination.get("limit") or 100
        start = params.get("startLedger")
        assert not (cursor and start), "cursor and startLedger cannot both be set (-32602)"
        (flt,) = params["filters"]
        contracts = set(flt["contractIds"])
        if cursor:
            at = cursor_ledger(cursor)
            if at < self.oldest or at > self.latest + 1:
                raise self._refuse()
            first = at + 1 if cursor.endswith(f"-{END}") else at
            after = cursor
        else:
            if start < self.oldest or start > self.latest:
                raise self._refuse()
            first, after = start, ""
        last = min(first + SCAN - 1, self.latest)
        found = sorted(
            (
                e
                for e in self.events
                if e["contractId"] in contracts and first <= e["ledger"] <= last and e["id"] > after
            ),
            key=lambda e: e["id"],
        )
        page = found[:limit]
        if len(found) > limit:
            next_cursor = page[-1]["id"]
        elif last >= first:
            next_cursor = end_cursor(last)
        else:
            next_cursor = cursor or end_cursor(first - 1)
        return {
            "events": page,
            "cursor": next_cursor,
            "latestLedger": self.latest,
            "oldestLedger": self.oldest,
            "latestLedgerCloseTime": "1797447309",
            "oldestLedgerCloseTime": "1796842510",
        }

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def event_calls(self) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == "getEvents"]


class Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


class SpyStore:
    """An in-memory store that records every call and can be told to fail."""

    def __init__(self) -> None:
        self.inner = InMemoryMetricsStore()
        self.calls: list[str] = []
        self.failing: set[str] = set()

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.inner, name)

        async def spy(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if name in self.failing:
                raise StoreUnavailable("selection metrics", OSError("refused"))
            return await target(*args, **kwargs)

        return spy

    def writes(self) -> list[str]:
        return [c for c in self.calls if c in {"append_events", "put_cursor"}]


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> Node:
    server = Node()
    monkeypatch.setattr(sc, "_server", lambda **kw: server)
    return server


@pytest.fixture
def watching(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Escrow v2 only, unless a test configures more."""
    monkeypatch.setattr(settings, "stellar_payment_escrow", ESCROW)
    monkeypatch.setattr(settings, "stellar_reputation_ledger", "")
    for name in ("escrow_v3_contract", "escrow_v3_usdc_contract", "reputation_ledger_v3"):
        monkeypatch.setattr(settings, name, "")
    yield


@pytest.fixture
def clock() -> Clock:
    return Clock()


class Idle:
    def __init__(self) -> None:
        self.value = False

    def __call__(self) -> bool:
        return self.value


@pytest.fixture
def idle() -> Idle:
    return Idle()


@pytest.fixture
def make(clock: Clock, idle: Idle, watching: None) -> Callable[..., ChainIngester]:
    def build(store: Any) -> ChainIngester:
        return ChainIngester(store, clock=clock, idle=idle)

    return build


def tick(ingester: ChainIngester, times: int = 1) -> None:
    async def ticks() -> None:
        for _ in range(times):
            await ingester.tick()

    asyncio.run(ticks())


def stored(store: InMemoryMetricsStore, contract: str = ESCROW) -> int | None:
    cursor = store.cursors.get(contract)
    return cursor.last_ledger if cursor else None


# ── backfill and resume ────────────────────────────────────────────────────


def test_first_run_backfills_from_oldest_ledger(node: Node, make: Callable[..., ChainIngester]) -> None:
    node.events = [charged(ESCROW, OLDEST + 70), charged(ESCROW, OLDEST + 64_000), charged(ESCROW, LATEST - 3)]
    store = InMemoryMetricsStore()

    tick(make(store))

    first, *rest = node.event_calls()
    assert first["startLedger"] == OLDEST + SAFETY == max(OLDEST + SAFETY, LATEST - WINDOW + 1)
    assert all(p["startLedger"] is None and p["pagination"]["cursor"] for p in rest)
    assert len(node.event_calls()) <= 13  # one call scans 10,000 ledgers
    assert len(store.events) == 3
    assert stored(store) == LATEST


def test_tick_never_calls_get_latest_ledger(node: Node, make: Callable[..., ChainIngester]) -> None:
    """getLatestLedger is ~600 KB a call on RPC 30; getHealth (~200 B) answers the range."""
    tick(make(InMemoryMetricsStore()), times=3)

    assert set(node.methods()) == {"getHealth", "getEvents"}
    assert node.methods().count("getHealth") == 3


def test_every_call_filters_on_the_one_contract(node: Node, make: Callable[..., ChainIngester]) -> None:
    tick(make(InMemoryMetricsStore()))

    for params in node.event_calls():
        assert params["filters"] == [{"type": "contract", "contractIds": [ESCROW], "topics": None}]
        assert params["pagination"]["limit"] == chain_ingest.PAGE_EVENT_LIMIT


def test_restart_resumes_from_the_stored_cursor(node: Node, make: Callable[..., ChainIngester]) -> None:
    node.events = [charged(ESCROW, LATEST - 10)]
    store = InMemoryMetricsStore()
    tick(make(store))
    node.advance(12)
    node.events.append(charged(ESCROW, LATEST + 5, tx=2))
    node.calls.clear()

    tick(make(store))  # a new process, the same database

    (resumed,) = node.event_calls()
    assert resumed["startLedger"] is None
    assert cursor_ledger(resumed["pagination"]["cursor"]) == LATEST
    assert len(store.events) == 2


def test_restart_resumes_on_postgres(node: Node, make: Callable[..., ChainIngester], pg_dsn: str) -> None:
    node.events = [charged(ESCROW, LATEST - 10)]
    first = PostgresMetricsStore(pg_dsn)
    run(first, make(first).tick())
    node.advance(12)
    node.events.append(charged(ESCROW, LATEST + 5, tx=2))
    node.calls.clear()

    second = PostgresMetricsStore(pg_dsn)
    run(second, make(second).tick())

    (resumed,) = node.event_calls()
    assert resumed["startLedger"] is None
    check = PostgresMetricsStore(pg_dsn)
    assert run(check, check.count_events(ESCROW)) == 2


def test_the_same_page_twice_stores_once(node: Node, make: Callable[..., ChainIngester]) -> None:
    """Two processes overlap at a deploy and both read the same events."""
    node.events = [charged(ESCROW, LATEST - 10), charged(ESCROW, LATEST - 9, tx=2)]
    store = InMemoryMetricsStore()

    tick(make(store))
    tick(make(InMemoryMetricsStore()))  # the other process's view of the chain
    tick(make(store))

    assert len(store.events) == 2


def test_two_same_topic_events_in_one_tx_are_both_kept(node: Node, make: Callable[..., ChainIngester]) -> None:
    """R-14: one agent paid for two steps of one settle — the same contract,
    transaction, topic and ledger; only the event index differs."""
    node.events = [charged(ESCROW, LATEST - 10, index=1), charged(ESCROW, LATEST - 10, index=2)]
    store = InMemoryMetricsStore()

    tick(make(store))

    rows = list(store.events.values())
    assert len(rows) == 2
    assert rows[0].tx_hash == rows[1].tx_hash and rows[0].topic == rows[1].topic
    assert {r.event_id[-1] for r in rows} == {"1", "2"}


def test_an_undecodable_event_is_skipped_and_the_cursor_moves_on(
    node: Node, make: Callable[..., ChainIngester]
) -> None:
    bad = {**charged(ESCROW, LATEST - 10), "txHash": "not-a-hash"}
    node.events = [bad, charged(ESCROW, LATEST - 9, tx=2)]
    store = InMemoryMetricsStore()

    tick(make(store))

    assert len(store.events) == 1 and stored(store) == LATEST


def test_a_page_full_of_events_pages_on_within_its_ledgers(node: Node, make: Callable[..., ChainIngester]) -> None:
    node.events = [charged(ESCROW, LATEST - 10, tx=t) for t in range(1, chain_ingest.PAGE_EVENT_LIMIT + 6)]
    store = InMemoryMetricsStore()

    tick(make(store))

    assert len(store.events) == chain_ingest.PAGE_EVENT_LIMIT + 5


# ── retention, and a cursor on the wrong side of the node ─────────────────


def test_cursor_older_than_retention_is_clamped_and_the_gap_recorded(
    node: Node, make: Callable[..., ChainIngester], caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryMetricsStore()
    asyncio.run(store.put_cursor(ESCROW, OLDEST - 50_000, end_cursor(OLDEST - 50_000)))
    ingester = make(store)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        tick(ingester)

    first = node.event_calls()[0]
    assert first["startLedger"] == OLDEST + SAFETY and first["pagination"]["cursor"] is None
    status = ingester.status().contracts[0]
    assert status.gap == (OLDEST - 50_000, OLDEST + SAFETY)
    assert status.last_ledger == LATEST
    assert any("gap" in r.getMessage() for r in caplog.records if r.name == LOGGER)


def test_a_cursor_just_inside_retention_is_clamped_with_the_safety_margin(
    node: Node, make: Callable[..., ChainIngester]
) -> None:
    """The oldest ledger moves about one ledger in five seconds while we work,
    so a cursor within SAFETY of it would race into -32600."""
    store = InMemoryMetricsStore()
    asyncio.run(store.put_cursor(ESCROW, OLDEST + 10, end_cursor(OLDEST + 10)))

    tick(make(store))

    assert node.event_calls()[0]["startLedger"] == OLDEST + SAFETY


def test_stale_cursor_error_is_never_retried_as_is(node: Node, make: Callable[..., ChainIngester]) -> None:
    """The health read said the cursor was in range, but the node has moved on
    and refuses it with -32600. The ingester re-reads the range, clamps, and
    sends that stale cursor exactly once: never again, this tick or later."""
    stale = end_cursor(OLDEST - 100)
    store = InMemoryMetricsStore()
    asyncio.run(store.put_cursor(ESCROW, OLDEST - 100, stale))
    node.health_range = (OLDEST - 5_000, LATEST)  # an older view of the node
    ingester = make(store)

    def node_moves_on(method: str) -> None:
        if method == "getEvents":
            node.health_range = None  # every later health read is fresh

    node.on_call = node_moves_on

    tick(ingester, times=3)

    sent = [p["pagination"]["cursor"] for p in node.event_calls()]
    assert sent.count(stale) == 1
    retry = node.event_calls()[1]
    assert retry["startLedger"] == OLDEST + SAFETY
    assert ingester.status().contracts[0].gap == (OLDEST - 100, OLDEST + SAFETY)
    assert stored(store) == LATEST


def test_a_cursor_ahead_of_the_node_is_kept_not_reset(node: Node, make: Callable[..., ChainIngester]) -> None:
    """-32600 is two-sided: a node behind a balancer can report a latest ledger
    a little short of where we already read. Within AHEAD_TOLERANCE_LEDGERS
    that is lag, not a reset: the cursor is kept, no gap is recorded, and the
    contract is simply read again next tick."""
    store = InMemoryMetricsStore()
    ahead = LATEST + 100
    asyncio.run(store.put_cursor(ESCROW, ahead, end_cursor(ahead)))
    ingester = make(store)

    tick(ingester)

    assert node.event_calls() == []  # nothing to read yet, and nothing sent to be refused
    status = ingester.status().contracts[0]
    assert (status.last_ledger, status.gap) == (ahead, None)

    node.advance(120)
    tick(ingester)
    (resumed,) = node.event_calls()
    assert resumed["pagination"]["cursor"] == end_cursor(ahead)


def test_a_refusal_for_a_cursor_just_ahead_keeps_it(node: Node, make: Callable[..., ChainIngester]) -> None:
    """The health read put the cursor in range, the node refused it as ahead
    of its range, and a fresh health read agrees it is only a little ahead."""
    store = InMemoryMetricsStore()
    ahead = LATEST + 100
    asyncio.run(store.put_cursor(ESCROW, ahead, end_cursor(ahead)))
    node.health_range = (OLDEST, LATEST + 200)  # one node's view; getEvents lands on a node behind it
    ingester = make(store)

    def lagging_node_answers(method: str) -> None:
        if method == "getEvents":
            node.health_range = None

    node.on_call = lagging_node_answers

    tick(ingester)

    assert len(node.event_calls()) == 1  # refused once, not retried as is, not reset
    status = ingester.status().contracts[0]
    assert (status.last_ledger, status.gap) == (ahead, None)


def test_ledger_regression_resets_to_oldest(
    node: Node, make: Callable[..., ChainIngester], caplog: pytest.LogCaptureFixture
) -> None:
    """A testnet reset: the node's ledgers are far behind our cursor."""
    store = InMemoryMetricsStore()
    far = LATEST + chain_ingest.AHEAD_TOLERANCE_LEDGERS + 1
    asyncio.run(store.put_cursor(ESCROW, far, end_cursor(far)))
    ingester = make(store)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        tick(ingester)

    assert node.event_calls()[0]["startLedger"] == OLDEST + SAFETY
    assert ingester.status().contracts[0].last_ledger == LATEST
    assert any("regress" in r.getMessage() for r in caplog.records if r.name == LOGGER)


def test_rpc_error_keeps_the_cursor_and_logs_once(
    node: Node, make: Callable[..., ChainIngester], caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryMetricsStore()
    ingester = make(store)
    tick(ingester)
    node.advance(20)
    node.fail = ConnectionError("upstream reset")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        tick(ingester, times=3)
        node.fail = None
        tick(ingester)

    ours = [r for r in caplog.records if r.name == LOGGER]
    assert len([r for r in ours if r.levelno == logging.WARNING]) == 1
    assert any("again" in r.getMessage() for r in ours if r.levelno == logging.INFO)
    assert ingester.status().contracts[0].last_ledger == LATEST + 20


def test_a_refused_request_that_is_not_about_the_range_keeps_the_cursor(
    node: Node, make: Callable[..., ChainIngester]
) -> None:
    """-32600 with the cursor in range on a fresh health read is a plain RPC
    error: no clamp, no gap, the same cursor next tick."""
    store = InMemoryMetricsStore()
    ingester = make(store)
    tick(ingester)
    node.advance(20)
    node.fail_events = RpcError(-32600, "invalid request")
    node.calls.clear()

    tick(ingester)

    assert len(node.event_calls()) == 1  # not retried as is within the tick
    status = ingester.status().contracts[0]
    assert status.gap is None and status.last_ledger == LATEST

    node.fail_events = None
    tick(ingester)
    assert ingester.status().contracts[0].last_ledger == LATEST + 20


# ── bounds, and what is watched ────────────────────────────────────────────


def test_tick_is_bounded_by_pages_and_budget(node: Node, make: Callable[..., ChainIngester], clock: Clock) -> None:
    node.events = [charged(ESCROW, LATEST - 100 + t // 50, tx=t) for t in range(1, 5_000)]

    tick(make(InMemoryMetricsStore()))
    assert len(node.event_calls()) == chain_ingest.MAX_PAGES_PER_TICK

    node.calls.clear()

    def slow(method: str) -> None:
        clock.now += 6.0  # each call takes six seconds

    node.on_call = slow
    tick(make(InMemoryMetricsStore()))
    assert len(node.event_calls()) < chain_ingest.MAX_PAGES_PER_TICK
    assert len(node.calls) * 6.0 <= chain_ingest.TICK_BUDGET_SECONDS + 6.0


def test_unset_v3_ids_are_not_watched_and_a_new_id_backfills_independently(
    node: Node, make: Callable[..., ChainIngester], monkeypatch: pytest.MonkeyPatch
) -> None:
    node.events = [charged(ESCROW, LATEST - 10), charged(ESCROW_V3, LATEST - 5, tx=9)]
    store = InMemoryMetricsStore()
    ingester = make(store)
    tick(ingester)
    assert {p["filters"][0]["contractIds"][0] for p in node.event_calls()} == {ESCROW}
    node.advance(12)
    node.calls.clear()

    monkeypatch.setattr(settings, "escrow_v3_contract", ESCROW_V3)
    tick(ingester)

    by_contract: dict[str, dict[str, Any]] = {}
    for params in node.event_calls():
        by_contract.setdefault(params["filters"][0]["contractIds"][0], params)  # each contract's first call
    assert by_contract[ESCROW]["startLedger"] is None  # v2 carries on from its cursor
    assert by_contract[ESCROW_V3]["startLedger"] == OLDEST + 12 + SAFETY  # v3 backfills on its own
    assert {r.kind for r in store.events.values()} == {"escrow_v2", "escrow_v3"}


def test_no_events_issues_no_database_statement(node: Node, make: Callable[..., ChainIngester]) -> None:
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)  # the first tick reads the stored cursors, once
    spy.calls.clear()

    for _ in range(10):
        node.advance(12)
        tick(ingester)

    assert spy.calls == []
    assert ingester.status().contracts[0].last_ledger == LATEST + 120  # advancing, in memory


def test_idle_checkpoint_after_51840_ledgers(node: Node, make: Callable[..., ChainIngester]) -> None:
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    first = spy.writes()

    node.advance(chain_ingest.IDLE_CHECKPOINT_LEDGERS - 1)
    tick(ingester)
    assert spy.writes() == first  # one ledger short

    node.advance(1)
    tick(ingester)
    node.advance(12)
    tick(ingester)

    assert spy.writes() == [*first, "put_cursor"]
    assert stored(spy.inner) == LATEST + chain_ingest.IDLE_CHECKPOINT_LEDGERS


def test_a_failed_write_loses_nothing_and_the_stored_cursor_waits(
    node: Node, make: Callable[..., ChainIngester]
) -> None:
    """StoreUnavailable: the rows stay with the ingester and the stored cursor
    does not move past them; the next tick writes both together."""
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    before = stored(spy.inner)
    node.events = [charged(ESCROW, LATEST + 5)]
    node.advance(12)
    spy.failing = {"append_events"}

    tick(ingester)
    assert stored(spy.inner) == before
    assert ingester.status().buffered == 1

    spy.failing = set()
    tick(ingester)
    assert len(spy.inner.events) == 1
    assert stored(spy.inner) == LATEST + 12
    assert ingester.status().buffered == 0


# ── idle: RPC in memory, Postgres in batches ──────────────────────────────


def test_events_while_idle_are_held_until_a_request_or_the_hour(
    node: Node, make: Callable[..., ChainIngester], idle: Idle, clock: Clock
) -> None:
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    writes = spy.writes()
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5)]

    for _ in range(59):
        node.advance(12)
        clock.now += 60
        tick(ingester)
    assert spy.writes() == writes  # an hour of ticks, nothing written yet
    assert ingester.status().buffered == 1
    assert ingester.status().contracts[0].last_ledger == LATEST + 59 * 12  # the cursor still advances

    node.advance(12)
    clock.now += 180  # the held row is now more than an hour old
    tick(ingester)

    assert spy.writes() == [*writes, "append_events"]
    assert len(spy.inner.events) == 1
    assert ingester.status().buffered == 0


def test_the_hour_counts_from_when_a_row_was_held_not_from_its_ledger(
    node: Node, make: Callable[..., ChainIngester], idle: Idle, clock: Clock
) -> None:
    """A backfilled row closed days ago; it still waits its hour."""
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    writes = spy.writes()
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5)]  # closed 2026-12-11, long before this clock's hour
    node.advance(12)

    tick(ingester)

    assert spy.writes() == writes
    assert ingester.status().buffered == 1


def test_held_rows_go_on_the_first_tick_after_a_request(
    node: Node, make: Callable[..., ChainIngester], idle: Idle
) -> None:
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5)]
    node.advance(12)
    tick(ingester)
    writes = spy.writes()

    idle.value = False  # somebody used the API
    node.advance(12)
    tick(ingester)

    assert spy.writes() == [*writes, "append_events"]
    assert stored(spy.inner) == LATEST + 24


def test_a_full_buffer_stops_the_cursor_while_idle(
    node: Node, make: Callable[..., ChainIngester], idle: Idle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A burst of events while idle (permissionless `authd` spam) must not wake
    the database: a pass that does not fit is not taken, the cursor waits, and
    the RPC, which keeps seven days, still has the events. The first tick after
    a request takes and writes them."""
    monkeypatch.setattr(chain_ingest, "BUFFER_MAX_ROWS", 2)
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    writes = spy.writes()
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5, tx=t) for t in range(1, 4)]
    node.advance(12)

    tick(ingester, times=3)

    status = ingester.status()
    assert spy.writes() == writes  # no database touch while idle
    assert status.buffered == 0  # the pass that does not fit is not taken at all
    assert status.contracts[0].last_ledger == LATEST  # so the cursor waits for it

    idle.value = False  # somebody used the API
    tick(ingester)

    assert spy.writes() == [*writes, "append_events"]
    assert len(spy.inner.events) == 3
    assert ingester.status().contracts[0].last_ledger == LATEST + 12


def test_a_failed_write_while_idle_is_retried_at_most_hourly(
    node: Node, make: Callable[..., ChainIngester], idle: Idle, clock: Clock
) -> None:
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5)]
    node.advance(12)
    tick(ingester)  # held
    spy.failing = {"append_events"}
    clock.now += 3_600  # the held row is due

    for _ in range(30):
        node.advance(12)
        clock.now += 60
        tick(ingester)
    assert spy.writes().count("append_events") == 1  # tried once, then not every tick while idle

    clock.now += 3_600
    spy.failing = set()
    tick(ingester)
    assert spy.writes().count("append_events") == 2 and len(spy.inner.events) == 1


def test_a_failed_cursor_load_while_idle_is_retried_at_most_hourly(
    node: Node, make: Callable[..., ChainIngester], idle: Idle, clock: Clock
) -> None:
    spy = SpyStore()
    spy.failing = {"load_cursors"}
    idle.value = True
    ingester = make(spy)

    for _ in range(30):
        clock.now += 60
        tick(ingester)

    assert spy.calls.count("load_cursors") == 1
    assert node.event_calls() == []  # no reading without knowing where to start

    clock.now += 3_600
    spy.failing = set()
    tick(ingester)
    assert spy.calls.count("load_cursors") == 2 and node.event_calls()


def test_shutdown_checkpoints_a_cursor_a_day_ahead(node: Node, make: Callable[..., ChainIngester], idle: Idle) -> None:
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5)]
    node.advance(chain_ingest.SHUTDOWN_CHECKPOINT_LEDGERS)
    tick(ingester)
    writes = spy.writes()

    asyncio.run(ingester.checkpoint())

    assert spy.writes() == [*writes, "append_events"]  # the held row goes with the cursor, never after it
    assert len(spy.inner.events) == 1
    assert stored(spy.inner) == LATEST + chain_ingest.SHUTDOWN_CHECKPOINT_LEDGERS


def test_shutdown_under_a_day_ahead_writes_nothing(node: Node, make: Callable[..., ChainIngester], idle: Idle) -> None:
    """The held rows are re-read from the stored cursor at the next boot."""
    spy = SpyStore()
    ingester = make(spy)
    tick(ingester)
    idle.value = True
    node.events = [charged(ESCROW, LATEST + 5)]
    node.advance(100)
    tick(ingester)
    writes = spy.writes()

    asyncio.run(ingester.checkpoint())

    assert spy.writes() == writes


# ── the process's ingester ─────────────────────────────────────────────────


def test_start_is_a_noop_when_disabled(node: Node, watching: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        monkeypatch.setattr(settings, "chain_ingest_enabled", False)
        assert chain_ingest.start() is False
        monkeypatch.setattr(settings, "chain_ingest_enabled", True)
        monkeypatch.setattr(settings, "stellar_payment_escrow", "")
        assert chain_ingest.start() is False  # on, but nothing to watch
        assert chain_ingest.status().running is False
        await chain_ingest.stop()

    asyncio.run(body())

    assert node.calls == []


def test_start_runs_the_loop_and_stop_ends_it(node: Node, watching: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "chain_ingest_enabled", True)
    monkeypatch.setattr(settings, "database_url", "")
    monkeypatch.setattr(chain_ingest, "INGEST_POLL_SECONDS", 0.01)

    async def body() -> None:
        assert chain_ingest.start() is True
        assert chain_ingest.start() is True  # already running: still one loop
        for _ in range(100):
            await asyncio.sleep(0.01)
            if node.methods().count("getHealth") >= 2:
                break
        assert chain_ingest.status().running is True
        await chain_ingest.stop()
        assert chain_ingest.status().running is False
        await agent_metrics.close_metrics_store()

    asyncio.run(body())

    assert node.methods().count("getHealth") >= 2


def test_stored_events_ask_for_their_agents_metrics(
    node: Node, make: Callable[..., ChainIngester], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Activity-driven: an event that names an agent refreshes that agent's row; held rows wait."""
    asked: list[str] = []
    monkeypatch.setattr(agent_metrics, "request_refresh", lambda ids: asked.extend(ids))
    node.events = [charged(ESCROW, LATEST - 10, agent="agt_a"), charged(ESCROW, LATEST - 9, agent="agt_b", tx=2)]

    tick(make(InMemoryMetricsStore()))

    assert asked == ["agt_a", "agt_b"]


# ── ledger v3 evidence for the merged reputation read (S2-33, OD-S33-A) ─────

LEDGER_V3 = StrKey.encode_contract(bytes([5]) * 32)


def rated_v3(ledger: int, *, agent: str, tx: int = 1) -> dict[str, Any]:
    value = scval.to_vec([scval.to_bytes(bytes([1]) * 32), scval.to_bytes(bytes([2]) * 16)])
    return wire_event(
        ledger=ledger,
        contract_id=LEDGER_V3,
        event_id=event_id(ledger, tx),
        topic=[sc.sym("v3").to_xdr(), sc.sym("rated").to_xdr(), sc.sym(agent).to_xdr()],
        value=value.to_xdr(),
        tx_hash=f"{tx:064x}",
    )


@pytest.fixture
def evidence() -> Iterator[None]:
    reputation_svc.reset_v3_evidence()
    yield
    reputation_svc.reset_v3_evidence()


def test_boot_seeds_the_v3_evidence_from_the_store_once(
    node: Node, make: Callable[..., ChainIngester], monkeypatch: pytest.MonkeyPatch, evidence: None
) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    spy = SpyStore()
    spy.inner.events[(LEDGER_V3, "e-1")] = chain_ingest.ChainEventRow(
        LEDGER_V3, "ledger_v3", "e-1", 1, "ab" * 32, ("v3", "rated", "agt_old"), [], 1.0, "agt_old"
    )
    ingester = make(spy)
    tick(ingester, times=2)
    assert spy.calls.count("ledger_v3_agents") == 1
    assert reputation_svc._may_hold_v3_evidence("agt_old")
    assert not reputation_svc._may_hold_v3_evidence("agt_new")


def test_no_ledger_v3_watched_reads_no_evidence(node: Node, make: Callable[..., ChainIngester], evidence: None) -> None:
    spy = SpyStore()
    tick(make(spy))
    assert "ledger_v3_agents" not in spy.calls
    assert reputation_svc._may_hold_v3_evidence("agt_any")


def test_a_failed_seed_is_logged_and_reads_every_agent(
    node: Node,
    make: Callable[..., ChainIngester],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    evidence: None,
) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    spy = SpyStore()
    spy.failing.add("ledger_v3_agents")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        tick(make(spy))
    assert "ask ledger v3 about every agent" in caplog.text
    assert reputation_svc._may_hold_v3_evidence("agt_any")


def test_new_ledger_v3_rows_mark_their_agents(
    node: Node, make: Callable[..., ChainIngester], monkeypatch: pytest.MonkeyPatch, evidence: None
) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    node.events = [rated_v3(LATEST - 5, agent="agt_new"), charged(ESCROW, LATEST - 4, tx=2, agent="agt_v2")]
    tick(make(InMemoryMetricsStore()))
    assert reputation_svc._may_hold_v3_evidence("agt_new")
    assert not reputation_svc._may_hold_v3_evidence("agt_v2")
