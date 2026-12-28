"""Per-agent selection metrics, derived from dispatch records and chain events (S2-12).

Every signal is measured, never declared (SOW §7.1): dispatches and their
outcomes from `dispatch_outcomes`; settled work and upheld disputes from the
escrow and ReputationLedger events in `chain_events`, over the last 30 days.

Self-pay never counts as settled work (OD-B6): a charge is counted only when
its `authd` has been read and names a payer other than the agent's owner. A
charge whose authorization was never read is not counted either: an unknown
payer could be the owner (fail closed; it is reported as `payer_unknown`).

Every test runs against the in-memory store and, with a test database, against
Postgres; they must agree.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from pg_support import run
from stellar_sdk import Keypair

from app.services import agent_metrics
from app.services.agent_metrics import (
    WINDOW_SECONDS,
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
ESCROW_V3 = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
ESCROW_V3_USDC = "CBU27OISDX3ESU7QZ576BOX5L7NTES4EBA34GXDI4P7NVAD5LXQJTUUX"
LEDGER_V3 = "CBQGCYTDMRSWMZ3INFVGW3DNNZXXA4LSON2HK5TXPB4XU634PV7H6F3W"
# Synthetic wallets: the repo is public, so no real outside wallet goes in a fixture.
PAYER = Keypair.from_raw_ed25519_seed(bytes(range(32))).public_key
OWNER = Keypair.from_raw_ed25519_seed(bytes(range(1, 33))).public_key
TREASURY = Keypair.from_raw_ed25519_seed(bytes(range(2, 34))).public_key

NOW = 1_797_500_000.0
DAY = 86_400.0
AGENT = "agt_ext1"


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def with_store(
    kind: str, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Callable[[MetricsStore], Awaitable[Any]]], Any]:
    """Run `body(store)` in one loop, with `store` as the process's metrics store."""

    def go(body: Callable[[MetricsStore], Awaitable[Any]]) -> Any:
        store: MetricsStore
        if kind == "postgres":
            store = PostgresMetricsStore(request.getfixturevalue("pg_dsn"))
        else:
            store = InMemoryMetricsStore()
        monkeypatch.setattr(agent_metrics, "_store", store)
        return run(store, body(store))

    return go


def outcome(
    at: float,
    *,
    agent: str = AGENT,
    delivered: bool = True,
    latency_ms: int = 1_000,
    failure: str = "error_status",
) -> DispatchOutcome:
    return DispatchOutcome(
        agent_id=agent,
        task_id="tsk_m",
        plan_id="pln_m",
        step_index=0,
        at=at,
        outcome="delivered" if delivered else "failed",
        failure_class=None if delivered else failure,
        latency_ms=latency_ms,
        deadline_ms=100_000,
        executor="external",
    )


_seq = iter(range(1, 1_000_000))


def _event(
    contract: str, kind: str, topic: tuple[str, ...], data: list[Any], at: float, agent: str | None
) -> ChainEventRow:
    n = next(_seq)
    return ChainEventRow(
        contract=contract,
        kind=kind,  # type: ignore[arg-type]
        event_id=f"{(6_000_000 + n) << 32:019d}-{1:010d}",
        ledger=6_000_000 + n,
        tx_hash=f"{n:064x}",
        topic=topic,
        data=data,
        at=at,
        agent_id=agent,
    )


def authd(auth: str, payer: str, at: float = NOW - DAY) -> ChainEventRow:
    return _event(ESCROW, "escrow_v2", ("authd", "pln_m"), [auth, payer, 4_800_000], at, None)


def charged(auth: str, job: str, amount: int, at: float = NOW - DAY, agent: str = AGENT) -> ChainEventRow:
    return _event(ESCROW, "escrow_v2", ("charged", agent), ["00" * 32, auth, amount, job], at, agent)


def rated(kind_: str, at: float = NOW - DAY, agent: str = AGENT) -> ChainEventRow:
    return _event(LEDGER, "ledger_v2", ("rated", agent), [10, 1_200_000, "ab" * 16, kind_], at, agent)


def held(
    hold: int,
    job: str,
    amount: int,
    payer: str = PAYER,
    *,
    owner: str = OWNER,
    at: float = NOW - 2 * DAY,
    contract: str = ESCROW_V3,
    agent: str = AGENT,
) -> ChainEventRow:
    """A v3 `held`: (hold, auth, job, owner, payer, amount, release_after), as SC #10 publishes it."""
    kind = "escrow_v3_usdc" if contract == ESCROW_V3_USDC else "escrow_v3"
    data = [f"{hold:064x}", "ab" * 32, job, owner, payer, amount, int(at + DAY)]
    return _event(contract, kind, ("v3", "held", agent), data, at, agent)


def released(
    hold: int, amount: int, *, at: float = NOW - DAY, contract: str = ESCROW_V3, agent: str = AGENT
) -> ChainEventRow:
    """A v3 `released`: (hold, owner, amount)."""
    kind = "escrow_v3_usdc" if contract == ESCROW_V3_USDC else "escrow_v3"
    return _event(contract, kind, ("v3", "released", agent), [f"{hold:064x}", OWNER, amount], at, agent)


def resolved(hold: int, refund: int, paid: int, *, at: float = NOW - DAY, agent: str = AGENT) -> ChainEventRow:
    """A v3 `resolved`: (hold, refund, paid, reason hash)."""
    data = [f"{hold:064x}", refund, paid, "cd" * 32]
    return _event(ESCROW_V3, "escrow_v3", ("v3", "resolved", agent), data, at, agent)


def disputed(hold: int, *, at: float = NOW - DAY - 60, agent: str = AGENT) -> ChainEventRow:
    """A v3 `disputed`: (hold, payer, reason hash)."""
    return _event(ESCROW_V3, "escrow_v3", ("v3", "disputed", agent), [f"{hold:064x}", PAYER, "ef" * 32], at, agent)


async def put_events(store: MetricsStore, *rows: ChainEventRow) -> None:
    for contract in dict.fromkeys(r.contract for r in rows):
        mine = [r for r in rows if r.contract == contract]
        await store.append_events(
            mine, contract=contract, last_ledger=max(r.ledger for r in mine), paging_token=mine[-1].event_id
        )


# ── the dispatch half ──────────────────────────────────────────────────────


def test_p90_and_fail_by_class_over_the_window(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        latencies = [100 * n for n in range(1, 11)]  # 100 … 1,000 ms
        await store.record_outcomes([outcome(NOW - DAY, latency_ms=ms) for ms in latencies])
        await store.record_outcomes(
            [
                outcome(NOW - DAY, delivered=False, failure="error_status", latency_ms=99_999),
                outcome(NOW - DAY, delivered=False, failure="error_status"),
                outcome(NOW - DAY, delivered=False, failure="response_timeout"),
            ]
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.dispatches, m.delivered) == (13, 10)
    assert m.p90_ms == 900  # percentile_disc(0.9) over the DELIVERED latencies only
    assert m.fail_by_class == {"error_status": 2, "response_timeout": 1}
    assert m.window_days == 30
    assert m.updated_at == NOW
    assert m.last_seen_at == NOW - DAY


def test_rows_older_than_30_days_are_excluded(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        await store.record_outcomes(
            [
                outcome(NOW - WINDOW_SECONDS - 1, latency_ms=50_000),
                outcome(NOW - WINDOW_SECONDS - 1, delivered=False),
                outcome(NOW - WINDOW_SECONDS + 1, latency_ms=700),
            ]
        )
        await put_events(
            store,
            authd("a1", PAYER, at=NOW - WINDOW_SECONDS - 10),
            charged("a1", "j1", 240_000, at=NOW - WINDOW_SECONDS - 1),
            rated("dispute", at=NOW - WINDOW_SECONDS - 1),
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.dispatches, m.delivered, m.p90_ms, m.fail_by_class) == (1, 1, 700, {})
    assert (m.settled_jobs, m.settled_stroops, m.disputes, m.upheld_disputes) == (0, 0, 0, 0)


def test_an_agent_with_nothing_recorded_has_a_zero_row(with_store: Any) -> None:
    m = with_store(lambda store: agent_metrics.refresh(AGENT, owner=OWNER, now=NOW))

    assert (m.dispatches, m.delivered, m.p90_ms, m.fail_by_class) == (0, 0, None, {})
    assert (m.settled_jobs, m.settled_stroops, m.last_seen_at, m.last_claim_at) == (0, 0, None, None)


def test_other_agents_rows_are_not_counted(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        await store.record_outcomes([outcome(NOW - DAY, agent="agt_other")])
        await put_events(store, authd("a1", PAYER), charged("a1", "j1", 240_000, agent="agt_other"))
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.dispatches, m.settled_jobs) == (0, 0)


# ── the chain half (v2) ────────────────────────────────────────────────────


def test_v2_settled_counts_jobs_and_stroops_and_excludes_self_pay(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(
            store,
            authd("a_buyer", PAYER),
            authd("a_self", OWNER),
            charged("a_buyer", "j1", 240_000),
            charged("a_buyer", "j1", 360_000),  # the same job, a second step: one job, both amounts
            charged("a_buyer", "j2", 10**24 + 7),  # exact, far past a float's precision
            charged("a_self", "j3", 999_999),  # the owner paying itself never counts
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert m.settled_jobs == 2
    assert m.settled_stroops == 240_000 + 360_000 + 10**24 + 7
    assert isinstance(m.settled_stroops, int)


def test_charge_without_its_authd_is_not_counted(with_store: Any) -> None:
    """Its authorization predates the backfill: the payer is unknown, and could be the owner."""

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(store, charged("a_unread", "j1", 240_000))
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.settled_jobs, m.settled_stroops) == (0, 0)


def test_an_authd_on_another_contract_does_not_vouch_for_a_charge(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        elsewhere = _event(LEDGER, "ledger_v2", ("authd", "pln_m"), ["a1", PAYER, 1], NOW - DAY, None)
        await put_events(store, elsewhere, charged("a1", "j1", 240_000))
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    assert with_store(body).settled_jobs == 0


def test_an_unknown_owner_counts_no_settled_work(with_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an owner to compare against, self-pay cannot be ruled out: fail closed."""
    monkeypatch.setattr(agent_metrics, "_owner_of", lambda agent_id: None)

    async def body(store: MetricsStore) -> AgentMetrics:
        await store.record_outcomes([outcome(NOW - DAY)])
        await put_events(store, authd("a1", PAYER), charged("a1", "j1", 240_000))
        return await agent_metrics.refresh(AGENT, now=NOW)

    m = with_store(body)

    assert (m.settled_jobs, m.settled_stroops) == (0, 0)
    assert m.dispatches == 1  # the rest of the row is still measured


def test_v2_dispute_rating_counts_as_upheld(with_store: Any) -> None:
    """v2 disputes are off-chain; only an upheld one reaches the ledger, as a
    `rated` event of kind `dispute`. So on v2 every dispute seen is upheld."""

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(store, rated("dispute"), rated("dispute"), rated("settlement"), rated("buyer"))
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.disputes, m.upheld_disputes) == (2, 2)


# ── the chain half (escrow v3, OD-E18) ────────────────────────────────────


def test_v3_released_and_resolved_paid_count_as_settled(with_store: Any) -> None:
    """A hold is paid work when it is released, or resolved with something paid to
    the operator; its job and payer come from its `held` on the same escrow."""

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(
            store,
            held(1, "j1" * 16, 240_000),
            released(1, 240_000),
            held(2, "j1" * 16, 360_000),  # the same job, a second step: one job, both amounts
            resolved(2, 0, 360_000),  # a rejected dispute: the operator is paid in full
            held(3, "j2" * 16, 100_000),
            resolved(3, 40_000, 60_000),  # a partial refund: the paid part counts
            held(4, "j3" * 16, 100_000),
            resolved(4, 100_000, 0),  # a full refund: nothing was paid
            held(5, "j4" * 16, 500_000),  # still held: not paid yet
            held(6, "j5" * 16, 10**24 + 7, contract=ESCROW_V3_USDC),
            released(6, 10**24 + 7, contract=ESCROW_V3_USDC),  # exact, on the USDC escrow too
            authd("a_buyer", PAYER),
            charged("a_buyer", "j9", 30_000),  # v2 work still counts beside it
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert m.settled_jobs == 4
    assert m.settled_stroops == 240_000 + 360_000 + 60_000 + 10**24 + 7 + 30_000
    assert isinstance(m.settled_stroops, int)


def test_v3_payment_without_an_outside_payer_is_not_counted(with_store: Any) -> None:
    """The same fail-closed rule as v2: the payer must be read, and be neither the
    agent's owner nor the owner the hold itself records."""
    other = Keypair.from_raw_ed25519_seed(bytes(range(3, 35))).public_key

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(
            store,
            held(1, "j1" * 16, 240_000, payer=OWNER),
            released(1, 240_000),  # the owner paying itself
            released(2, 240_000),  # its held was never read: the payer is unknown
            held(3, "j3" * 16, 240_000, contract=ESCROW_V3_USDC),
            released(3, 240_000),  # the same hold id, but held on the other escrow
            held(4, "j4" * 16, 240_000, payer=other, owner=other),
            released(4, 240_000),  # the payer is the owner the hold records
            held(5, "j5" * 16, 240_000, at=NOW - WINDOW_SECONDS - DAY),
            released(5, 240_000, at=NOW - WINDOW_SECONDS - 1),  # paid before the window
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.settled_jobs, m.settled_stroops) == (0, 0)


def test_resolved_with_refund_is_an_upheld_dispute(with_store: Any) -> None:
    """A v3 dispute is seen when it opens; it is upheld when its resolve refunds
    anything. A rejected one (0 bps) is not upheld."""

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(
            store,
            disputed(1),
            resolved(1, 240_000, 0),  # refunded in full: upheld
            disputed(2),
            resolved(2, 0, 240_000),  # rejected: not upheld
            disputed(3),
            resolved(3, 1, 239_999),  # any refund at all: upheld
            disputed(4),  # still open
            resolved(5, 240_000, 0, at=NOW - WINDOW_SECONDS - 1),  # before the window
            rated("dispute"),  # a v2 upheld dispute counts beside them
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.disputes, m.upheld_disputes) == (5, 3)


def ledger_v3_disputed(hold: int, *, at: float = NOW - DAY + 60, agent: str = AGENT) -> ChainEventRow:
    """A ledger v3 `disputed`: (hold, job, payer), recorded only for a refunded dispute (OD-E10)."""
    return _event(LEDGER_V3, "ledger_v3", ("v3", "disputed", agent), [f"{hold:064x}", "ab" * 16, PAYER], at, agent)


def test_a_ledger_v3_dispute_counts_once_beside_its_escrow_resolve(with_store: Any) -> None:
    """Ledger v3's side of OD-E18 (S2-33): a `disputed` on ledger v3 is an
    upheld dispute, counted once. When the escrow's refunding `resolved` for
    the same hold was read, that already counts it; otherwise the ledger's
    event does. The ledger's topics match the escrow's, so its kind decides."""

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(
            store,
            disputed(1),
            resolved(1, 240_000, 0),
            ledger_v3_disputed(1),  # the same dispute: counted by the resolve
            ledger_v3_disputed(2),  # the escrow's events for it were never read
            ledger_v3_disputed(3, at=NOW - WINDOW_SECONDS - 1),  # before the window
            ledger_v3_disputed(4, agent="agt_other"),
        )
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert (m.disputes, m.upheld_disputes) == (2, 2)


# ── owners ─────────────────────────────────────────────────────────────────


def test_an_external_agents_owner_is_read_from_the_registry(with_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_metrics, "get_worker", lambda agent_id: None)
    monkeypatch.setattr(agent_metrics.state, "agents", {AGENT: SimpleNamespace(owner=PAYER)})

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(store, authd("a1", PAYER), charged("a1", "j1", 240_000))
        return await agent_metrics.refresh(AGENT, now=NOW)

    assert with_store(body).settled_jobs == 0  # the payer is its owner


def test_a_built_in_agents_owner_is_the_treasury(with_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_metrics, "get_worker", lambda agent_id: object())
    monkeypatch.setattr(agent_metrics.platform_treasury, "treasury_address", lambda: TREASURY)

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(
            store,
            authd("a_team", TREASURY),
            authd("a_buyer", PAYER),
            charged("a_team", "j1", 240_000),
            charged("a_buyer", "j2", 360_000),
        )
        return await agent_metrics.refresh(AGENT, now=NOW)

    m = with_store(body)

    assert (m.settled_jobs, m.settled_stroops) == (1, 360_000)


def test_a_treasury_that_cannot_be_read_fails_closed(with_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> str:
        raise agent_metrics.platform_treasury.TreasuryError("two treasuries")

    monkeypatch.setattr(agent_metrics, "get_worker", lambda agent_id: object())
    monkeypatch.setattr(agent_metrics.platform_treasury, "treasury_address", broken)

    async def body(store: MetricsStore) -> AgentMetrics:
        await put_events(store, authd("a1", PAYER), charged("a1", "j1", 240_000))
        return await agent_metrics.refresh(AGENT, now=NOW)

    assert with_store(body).settled_jobs == 0


# ── the row ────────────────────────────────────────────────────────────────


def test_refresh_never_lowers_last_seen_at_and_never_touches_last_claim_at(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        await agent_metrics.touch_liveness(AGENT, last_claim_at=NOW - 5, last_seen_at=NOW - 10)
        await store.record_outcomes([outcome(NOW - DAY)])  # older than the liveness touch
        return await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)

    m = with_store(body)

    assert m.last_seen_at == NOW - 10
    assert m.last_claim_at == NOW - 5


def test_refresh_is_stored_and_read_back(with_store: Any) -> None:
    async def body(store: MetricsStore) -> tuple[AgentMetrics, dict[str, AgentMetrics]]:
        await put_events(store, authd("a1", PAYER), charged("a1", "j1", 10**24))
        m = await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)
        return m, await agent_metrics.get_many([AGENT, "agt_none"])

    m, got = with_store(body)

    assert got == {AGENT: m}
    assert got[AGENT].settled_stroops == 10**24


def test_ensure_rows_creates_zero_rows_for_every_routable_agent(with_store: Any) -> None:
    async def body(store: MetricsStore) -> tuple[int, dict[str, AgentMetrics]]:
        await store.record_outcomes([outcome(NOW - DAY)])
        await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)
        added = await agent_metrics.ensure_rows([AGENT, "agt_new1", "agt_new2"])
        return added, await agent_metrics.get_many([AGENT, "agt_new1", "agt_new2"])

    added, got = with_store(body)

    assert added == 2
    assert got[AGENT].dispatches == 1  # an existing row is never overwritten
    assert got["agt_new1"].dispatches == 0 and got["agt_new1"].updated_at == 0.0  # never computed: stale


# ── refresh on activity, coalesced ─────────────────────────────────────────


def test_an_outcome_batch_refreshes_its_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")

    async def body() -> dict[str, AgentMetrics]:
        agent_metrics.record_dispatch(outcome(NOW - DAY))
        await agent_metrics.drain_outcomes()
        await agent_metrics.drain_refreshes()
        return await agent_metrics.get_many([AGENT])

    got = asyncio.run(body())

    assert got[AGENT].dispatches == 1 and got[AGENT].updated_at > 0


def test_refresh_is_coalesced_per_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A burst of activity for one agent is one refresh now and one trailing
    refresh after REFRESH_COALESCE_SECONDS, never one per event."""
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")
    monkeypatch.setattr(agent_metrics, "REFRESH_COALESCE_SECONDS", 0.05)
    calls: list[str] = []
    real = agent_metrics.refresh

    async def counted(agent_id: str, **kw: Any) -> AgentMetrics:
        calls.append(agent_id)
        return await real(agent_id, **kw)

    monkeypatch.setattr(agent_metrics, "refresh", counted)

    async def body() -> None:
        for _ in range(20):
            agent_metrics.request_refresh([AGENT, "agt_two"])
            await asyncio.sleep(0)
        await agent_metrics.drain_refreshes()

    asyncio.run(body())

    assert sorted(calls) == [AGENT, AGENT, "agt_two", "agt_two"]


def test_refreshed_callbacks_are_awaited_and_one_that_fails_stops_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")
    seen: list[tuple[str, str]] = []

    async def first(m: AgentMetrics) -> None:
        seen.append(("first", m.agent_id))
        raise RuntimeError("a callback's bug")

    async def second(m: AgentMetrics) -> None:
        seen.append(("second", m.agent_id))

    agent_metrics.on_refreshed(first)
    agent_metrics.on_refreshed(second)

    asyncio.run(agent_metrics.refresh(AGENT, owner=OWNER, now=NOW))

    assert seen == [("first", AGENT), ("second", AGENT)]


def test_a_store_outage_during_a_background_refresh_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")

    async def down(self: InMemoryMetricsStore, *a: Any, **k: Any) -> Any:
        raise StoreUnavailable(agent_metrics.STORE_NAME, OSError("refused"))

    monkeypatch.setattr(InMemoryMetricsStore, "derive", down)

    async def body() -> None:
        agent_metrics.request_refresh(["agt_a", "agt_b", "agt_c"])
        await agent_metrics.drain_refreshes()

    with caplog.at_level(logging.WARNING, logger="app.services.agent_metrics"):
        asyncio.run(body())

    assert len([r for r in caplog.records if "refresh" in r.getMessage()]) == 1


def test_refresh_many_refreshes_each_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")

    async def body() -> dict[str, AgentMetrics]:
        await agent_metrics.refresh_many(["agt_a", "agt_b", "agt_a"])
        return await agent_metrics.get_many(["agt_a", "agt_b"])

    got = asyncio.run(body())

    assert set(got) == {"agt_a", "agt_b"} and all(m.updated_at > 0 for m in got.values())


# ── liveness: the admission probe (S2-10) and the pull lane (S2-40) ────────


def test_touch_liveness_makes_a_never_computed_row(with_store: Any) -> None:
    async def body(store: MetricsStore) -> dict[str, AgentMetrics]:
        await agent_metrics.touch_liveness("agt_pull1", last_claim_at=NOW)
        return await agent_metrics.get_many(["agt_pull1"])

    got = with_store(body)["agt_pull1"]

    assert (got.last_claim_at, got.last_seen_at, got.updated_at, got.dispatches) == (NOW, None, 0.0, 0)


def test_touch_liveness_only_moves_forward(with_store: Any) -> None:
    async def body(store: MetricsStore) -> dict[str, AgentMetrics]:
        await agent_metrics.touch_liveness(AGENT, last_claim_at=NOW, last_seen_at=NOW)
        await agent_metrics.touch_liveness(AGENT, last_claim_at=NOW - 60, last_seen_at=NOW + 5)
        await agent_metrics.touch_liveness(AGENT)  # nothing to say: nothing changes
        return await agent_metrics.get_many([AGENT])

    got = with_store(body)[AGENT]

    assert (got.last_claim_at, got.last_seen_at) == (NOW, NOW + 5)


def test_touch_liveness_keeps_the_derived_signals(with_store: Any) -> None:
    async def body(store: MetricsStore) -> AgentMetrics:
        await store.record_outcomes([outcome(NOW - DAY)])
        await agent_metrics.refresh(AGENT, owner=OWNER, now=NOW)
        await agent_metrics.touch_liveness(AGENT, last_claim_at=NOW + 1)
        return (await agent_metrics.get_many([AGENT]))[AGENT]

    got = with_store(body)

    assert (got.dispatches, got.updated_at, got.last_claim_at) == (1, NOW, NOW + 1)


def test_a_passing_probe_marks_the_agent_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """S2-10's probe listener: (agent_id, ok, at). A probe is not a dispatch
    outcome, so it writes no `dispatch_outcomes` row; a failed probe writes nothing."""
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")

    async def body() -> tuple[dict[str, AgentMetrics], int]:
        agent_metrics.note_seen("agt_probed", True, NOW)
        agent_metrics.note_seen("agt_probed", True, NOW - 30)  # an older probe finishing late
        agent_metrics.note_seen("agt_failed", False, NOW)
        await agent_metrics.drain_liveness()
        store = agent_metrics.get_metrics_store()
        return await agent_metrics.get_many(["agt_probed", "agt_failed"]), await store.count_outcomes("agt_probed")

    got, outcomes = asyncio.run(body())

    assert set(got) == {"agt_probed"}
    assert got["agt_probed"].last_seen_at == NOW
    assert outcomes == 0


def test_note_seen_matches_the_probe_listener_signature() -> None:
    """S2-10 registers it as a `ProbeListener = Callable[[str, bool, float], None]`."""
    listener: Callable[[str, bool, float], None] = agent_metrics.note_seen

    assert listener("agt_x", False, NOW) is None


def test_note_seen_never_raises_on_a_store_outage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")

    async def down(self: InMemoryMetricsStore, *a: Any, **k: Any) -> None:
        raise StoreUnavailable(agent_metrics.STORE_NAME, OSError("refused"))

    monkeypatch.setattr(InMemoryMetricsStore, "touch_liveness", down)

    async def body() -> None:
        for n in range(3):
            agent_metrics.note_seen(f"agt_{n}", True, NOW)
        await agent_metrics.drain_liveness()

    with caplog.at_level(logging.WARNING, logger="app.services.agent_metrics"):
        asyncio.run(body())

    assert len([r for r in caplog.records if "liveness" in r.getMessage()]) == 1


def test_closing_the_store_stops_its_background_work_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """At shutdown the last outcome batch has just requested refreshes. A
    trailing refresh that ran after the close would open a new store (on
    Postgres, a new pool) that nothing closes."""
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")
    monkeypatch.setattr(agent_metrics, "REFRESH_COALESCE_SECONDS", 0.05)

    async def body() -> None:
        agent_metrics.request_refresh(["agt_a"])
        await asyncio.sleep(0.01)  # refreshed at once
        agent_metrics.request_refresh(["agt_a"])  # the trailing refresh, due in 0.05 s
        await agent_metrics.close_metrics_store()
        await asyncio.sleep(0.1)
        assert agent_metrics._store is None  # not reopened by a straggler

    asyncio.run(body())

    assert agent_metrics._refresher is not None and agent_metrics._refresher.done()


def test_a_failed_probe_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """S2-10 calls every listener once per probe, failed ones too (`ok=False`,
    owner-changed and lost-CAS probes included). Only a pass says the agent was
    seen: a failure writes nothing, moves nothing and starts no task."""
    monkeypatch.setattr(agent_metrics.settings, "database_url", "")

    async def body() -> dict[str, AgentMetrics]:
        agent_metrics.note_seen("agt_probed", True, NOW)
        await agent_metrics.drain_liveness()
        agent_metrics.note_seen("agt_probed", False, NOW + 60)
        agent_metrics.note_seen("agt_never_passed", False, NOW + 60)
        assert agent_metrics._seen == {}
        assert agent_metrics._liveness_writer is not None and agent_metrics._liveness_writer.done()
        return await agent_metrics.get_many(["agt_probed", "agt_never_passed"])

    got = asyncio.run(body())

    assert set(got) == {"agt_probed"}
    assert got["agt_probed"].last_seen_at == NOW
