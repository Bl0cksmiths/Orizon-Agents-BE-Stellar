"""Promotion (S2-11): a canary agent graduates to `admitted` after three clean paid jobs.

A job counts when an escrow v2 `charged` names the agent (R-11: v2 jobs count,
so the Week 2 merit run can happen on v2) and its `authd` was read and names a
payer who is neither the agent's owner (OD-B6, self-pay) nor any wallet on the
team register (S11-F: team wallets count in metrics, never toward promotion).
A charge whose authorization was never read has an unknown payer and is not
counted: fail closed. On escrow v3 (OD-E18) a job counts once a hold of it
is paid out — released, or resolved with something paid — and its payer is
read from that hold's `held`; a v3 resolve that refunds anything is an upheld
dispute.

Jobs count from the later of the agent's `since` (entering canary) and its
last upheld dispute (S11-C), so an upheld dispute does not lock the agent in
canary for good; it needs three clean jobs after it. v2 jobs count at
`charged`, with no 24 h hold for the dispute window; a v2 dispute upheld after
a promotion does not undo it (disclosed in ADR 0018; the fail-rate rule and
S2-13's dispute bound still act). Owners come from the registry mirror, never
an RPC read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pg_support import run
from stellar_sdk import Keypair

from app.config import settings
from app.schemas import Agent
from app.services import admission, adoption_svc, agent_metrics, external_binding
from app.services.agent_metrics import InMemoryMetricsStore, MetricsStore, PostgresMetricsStore, SettledSince
from app.services.chain_ingest import ChainEventRow
from app.state import state

ESCROW = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"
LEDGER = "CDCSOBEVZUPQZV5GV4D6KYHZCLNGW2KXY74RUHSZ3EZUXF34DPW422ZT"
ESCROW_V3 = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
# Synthetic wallets: the repo is public, so no real outside wallet goes in a fixture.
BUYER = Keypair.from_raw_ed25519_seed(bytes(range(5, 37))).public_key
OWNER = Keypair.from_raw_ed25519_seed(bytes(range(6, 38))).public_key
TEAM = adoption_svc.TEAM_REGISTER[0].address

NOW = 1_797_500_000.0
DAY = 86_400.0
AGENT = "agt_promo1"
SINCE = NOW - 5 * DAY

_seq = iter(range(1, 1_000_000))


def _event(
    contract: str, kind: str, topic: tuple[str, ...], data: list[Any], at: float, agent: str | None
) -> ChainEventRow:
    n = next(_seq)
    return ChainEventRow(
        contract=contract,
        kind=kind,  # type: ignore[arg-type]
        event_id=f"{(7_000_000 + n) << 32:019d}-{1:010d}",
        ledger=7_000_000 + n,
        tx_hash=f"{n:064x}",
        topic=topic,
        data=data,
        at=at,
        agent_id=agent,
    )


def job(n: int, *, payer: str | None = BUYER, at: float = NOW - DAY, agent: str = AGENT) -> list[ChainEventRow]:
    """One settled v2 job: its authorization (unless `payer` is None, never read) and its charge."""
    auth = f"{n:064x}"
    rows = (
        [] if payer is None else [_event(ESCROW, "escrow_v2", ("authd", "pln_p"), [auth, payer, 4_800_000], at, None)]
    )
    rows.append(_event(ESCROW, "escrow_v2", ("charged", agent), ["00" * 32, auth, 240_000, f"job{n}"], at, agent))
    return rows


def v3_job(
    n: int, *, payer: str | None = BUYER, at: float = NOW - DAY, refund: int | None = None
) -> list[ChainEventRow]:
    """One step paid on escrow v3: its `held` (unless `payer` is None, never read),
    then a `released` at `at`, or a `resolved` refunding `refund` of 240,000."""
    hold = f"{n:064x}"
    rows = []
    if payer is not None:
        data = [hold, "ab" * 32, f"job{n}", OWNER, payer, 240_000, int(at)]
        rows.append(_event(ESCROW_V3, "escrow_v3", ("v3", "held", AGENT), data, at - DAY, AGENT))
    if refund is None:
        rows.append(_event(ESCROW_V3, "escrow_v3", ("v3", "released", AGENT), [hold, OWNER, 240_000], at, AGENT))
    else:
        data = [hold, refund, 240_000 - refund, "cd" * 32]
        rows.append(_event(ESCROW_V3, "escrow_v3", ("v3", "resolved", AGENT), data, at, AGENT))
    return rows


def upheld(at: float, agent: str = AGENT) -> ChainEventRow:
    return _event(LEDGER, "ledger_v2", ("rated", agent), [10, 1_200_000, "ab" * 16, "dispute"], at, agent)


async def put_events(store: MetricsStore, *rows: ChainEventRow) -> None:
    for contract in dict.fromkeys(r.contract for r in rows):
        mine = [r for r in rows if r.contract == contract]
        await store.append_events(
            mine, contract=contract, last_ledger=max(r.ledger for r in mine), paging_token=mine[-1].event_id
        )


# ── the count, on both stores ───────────────────────────────────


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def with_store(request: pytest.FixtureRequest) -> Callable[[Callable[[MetricsStore], Awaitable[Any]]], Any]:
    def go(body: Callable[[MetricsStore], Awaitable[Any]]) -> Any:
        store: MetricsStore
        if request.param == "postgres":
            store = PostgresMetricsStore(request.getfixturevalue("pg_dsn"))
        else:
            store = InMemoryMetricsStore()
        return run(store, body(store))

    return go


def _count(with_store: Any, *rows: ChainEventRow, excluded: frozenset[str] = frozenset({OWNER})) -> SettledSince:
    async def body(store: MetricsStore) -> SettledSince:
        await put_events(store, *rows)
        return await store.settled_since(AGENT, since=SINCE, excluded_payers=excluded)

    return with_store(body)


def test_jobs_paid_by_an_outside_buyer_count(with_store):
    assert _count(with_store, *job(1), *job(2), *job(3)) == SettledSince(jobs=3, last_upheld_at=None)


def test_self_paid_jobs_do_not_count(with_store):
    assert _count(with_store, *job(1, payer=OWNER), *job(2)).jobs == 1


def test_jobs_paid_by_an_excluded_team_wallet_do_not_count(with_store):
    assert _count(with_store, *job(1, payer=TEAM), *job(2), excluded=frozenset({OWNER, TEAM})).jobs == 1


def test_a_charge_whose_payer_was_never_read_does_not_count(with_store):
    assert _count(with_store, *job(1, payer=None), *job(2)).jobs == 1


def test_jobs_before_entering_canary_do_not_count(with_store):
    assert _count(with_store, *job(1, at=SINCE - 10), *job(2)).jobs == 1


def test_two_payouts_in_one_settle_are_one_job(with_store):
    rows = job(1)
    second = _event(ESCROW, "escrow_v2", ("charged", AGENT), ["00" * 32, f"{1:064x}", 240_000, "job1"], NOW, AGENT)

    assert _count(with_store, *rows, second).jobs == 1


def test_other_agents_jobs_do_not_count(with_store):
    assert _count(with_store, *job(1, agent="agt_other"), *job(2)).jobs == 1


def test_only_jobs_after_the_last_upheld_dispute_count(with_store):
    dispute_at = NOW - 2 * DAY
    rows = [*job(1, at=NOW - 3 * DAY), *job(2, at=NOW - 3 * DAY), upheld(dispute_at), *job(3, at=NOW - DAY)]

    assert _count(with_store, *rows) == SettledSince(jobs=1, last_upheld_at=dispute_at)


def test_an_upheld_dispute_before_canary_changes_nothing(with_store):
    rows = [upheld(SINCE - DAY), *job(1), *job(2)]

    assert _count(with_store, *rows) == SettledSince(jobs=2, last_upheld_at=SINCE - DAY)


def test_a_rating_that_is_not_a_dispute_is_not_an_upheld_dispute(with_store):
    rating = _event(LEDGER, "ledger_v2", ("rated", AGENT), [90, 1_200_000, "ab" * 16, "delivery"], NOW - DAY, AGENT)

    assert _count(with_store, *job(1, at=NOW - 2 * DAY), rating).last_upheld_at is None


def test_released_v3_holds_paid_by_an_outside_buyer_count(with_store):
    rows = [*v3_job(1), *v3_job(2, payer=OWNER), *v3_job(3, payer=TEAM), *v3_job(4, payer=None), *job(5)]

    assert _count(with_store, *rows, excluded=frozenset({OWNER, TEAM})) == SettledSince(jobs=2, last_upheld_at=None)


def test_a_rejected_v3_dispute_is_a_paid_job_and_not_upheld(with_store):
    assert _count(with_store, *v3_job(1, refund=0)) == SettledSince(jobs=1, last_upheld_at=None)


def test_a_v3_refund_is_an_upheld_dispute(with_store):
    refund_at = NOW - 2 * DAY
    rows = [*v3_job(1, at=NOW - 3 * DAY), *v3_job(2, at=refund_at, refund=240_000), *v3_job(3, at=NOW - DAY)]

    assert _count(with_store, *rows) == SettledSince(jobs=1, last_upheld_at=refund_at)


# ── evaluate_promotion ──────────────────────────────────────────


@pytest.fixture(autouse=True)
def _admission_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "admission_enabled", True)
    monkeypatch.setattr(settings, "database_url", "")

    async def no_rpc(agent_id: str) -> str:
        raise AssertionError("promotion must read the owner from the registry mirror, never the chain")

    monkeypatch.setattr(external_binding, "resolve_owner", no_rpc)
    state.agents[AGENT] = Agent(
        id=AGENT, name="promo", skills=[], price=0.02, rep=0, status="online", runs=0, owner=OWNER, source="onchain"
    )
    yield
    state.agents.pop(AGENT, None)


def _canary(since: float = SINCE) -> None:
    async def seed() -> None:
        store = admission.get_admission_store()
        await store.ensure(AGENT, "bound", since - 10)
        await store.transition(AGENT, "bound", "probing", now=since - 5)
        await store.transition(AGENT, "probing", "canary", now=since)

    asyncio.run(seed())


def _events(*rows: ChainEventRow) -> None:
    asyncio.run(put_events(agent_metrics.get_metrics_store(), *rows))


def _promote() -> tuple[bool, Any]:
    async def body() -> tuple[bool, Any]:
        moved = await admission.evaluate_promotion(AGENT, now=NOW)
        return moved, await admission.get_admission_store().get(AGENT)

    return asyncio.run(body())


def test_three_settled_v2_jobs_promote():
    _canary()
    _events(*job(1), *job(2), *job(3))

    moved, row = _promote()

    assert moved is True
    assert row.state == "admitted"
    assert row.since == NOW
    assert [r["code"] for r in row.reasons] == ["settled_3"]


def test_two_settled_jobs_do_not_promote_but_are_recorded():
    _canary()
    _events(*job(1), *job(2))

    moved, row = _promote()

    assert (moved, row.state, row.settled_jobs) == (False, "canary", 2)


def test_team_wallet_jobs_do_not_promote():
    # S11-F: the 22 register wallets are the team. A canary agent the team
    # paid three times has proved nothing to an outside buyer.
    _canary()
    _events(*job(1, payer=TEAM), *job(2), *job(3))

    moved, row = _promote()

    assert (moved, row.state, row.settled_jobs) == (False, "canary", 2)


def test_self_paid_jobs_do_not_promote():
    _canary()
    _events(*job(1, payer=OWNER), *job(2, payer=OWNER), *job(3, payer=OWNER))

    moved, row = _promote()

    assert (moved, row.state, row.settled_jobs) == (False, "canary", 0)


def test_jobs_before_canary_do_not_promote():
    # Evidence from before a demotion is not evidence about the agent now.
    _canary()
    _events(*job(1, at=SINCE - DAY), *job(2, at=SINCE - DAY), *job(3))

    moved, row = _promote()

    assert (moved, row.state) == (False, "canary")


def test_an_upheld_dispute_blocks_promotion_until_three_clean_jobs_after_it():
    _canary()
    dispute_at = NOW - 2 * DAY
    _events(*job(1, at=NOW - 3 * DAY), *job(2, at=NOW - 3 * DAY), *job(3, at=NOW - 3 * DAY), upheld(dispute_at))

    assert _promote()[0] is False

    _events(*job(4), *job(5), *job(6))

    moved, row = _promote()
    assert (moved, row.state) == (True, "admitted")


def test_settled_jobs_are_written_only_when_they_change(monkeypatch):
    _canary()
    _events(*job(1))
    writes: list[int] = []
    real = admission.InMemoryAdmissionStore.set_settled_jobs

    async def spy(self: Any, agent_id: str, jobs: int, *, now: float) -> bool:
        writes.append(jobs)
        return await real(self, agent_id, jobs, now=now)

    monkeypatch.setattr(admission.InMemoryAdmissionStore, "set_settled_jobs", spy)

    _promote()
    _promote()

    assert writes == [1]


def test_an_agent_with_no_known_owner_is_not_promoted():
    # Self-pay cannot be ruled out without an owner: fail closed.
    state.agents.pop(AGENT)
    _canary()
    _events(*job(1), *job(2), *job(3))

    moved, row = _promote()

    assert (moved, row.state) == (False, "canary")


@pytest.mark.parametrize("state_name", ["bound", "admitted", "demoted"])
def test_only_a_canary_agent_is_promoted(state_name):
    asyncio.run(admission.get_admission_store().ensure(AGENT, state_name, SINCE))
    _events(*job(1), *job(2), *job(3))

    moved, row = _promote()

    assert (moved, row.state) == (False, state_name)


def test_nothing_is_promoted_while_admission_is_disabled(monkeypatch):
    _canary()
    _events(*job(1), *job(2), *job(3))
    monkeypatch.setattr(settings, "admission_enabled", False)

    moved, row = _promote()

    assert (moved, row.state) == (False, "canary")


def test_a_mirror_outside_canary_costs_no_query(monkeypatch):
    # The refresh callback fires for every refreshed agent, built-ins included.
    admission._mirror_loaded = True

    def no_store() -> Any:
        raise AssertionError("the mirror said not canary; nothing should have been read")

    monkeypatch.setattr(admission, "get_admission_store", no_store)
    monkeypatch.setattr(agent_metrics, "get_metrics_store", no_store)

    assert asyncio.run(admission.evaluate_promotion("agt_02k2", now=NOW)) is False


def test_a_promotion_updates_the_mirror_at_once():
    admission._mirror_loaded = True
    _canary()
    admission._set_mirror(AGENT, "canary", SINCE, None)
    _events(*job(1), *job(2), *job(3))

    _promote()

    assert admission.state_of(AGENT) == "admitted"


def test_a_metrics_refresh_promotes_through_the_callback():
    # End to end: S2-12's refresh hands each stored row to its callbacks.
    _canary(since=NOW - 5 * DAY)
    admission.register_callbacks()
    now = NOW

    async def body() -> Any:
        await put_events(agent_metrics.get_metrics_store(), *job(1), *job(2), *job(3))
        await agent_metrics.refresh(AGENT, now=now)
        return await admission.get_admission_store().get(AGENT)

    row = asyncio.run(body())

    assert row.state == "admitted"


def test_a_failed_promotion_check_is_logged_and_swallowed(monkeypatch, caplog):
    async def boom(agent_id: str, *, now: float | None = None) -> bool:
        raise RuntimeError("down")

    monkeypatch.setattr(admission, "evaluate_promotion", boom)
    admission.register_callbacks()

    with caplog.at_level(logging.WARNING, logger="app.services.admission"):
        asyncio.run(admission._on_refreshed(agent_metrics._never_computed(AGENT)))

    assert f"promotion check failed agent_id={AGENT} error=RuntimeError" in caplog.text


def test_the_refresh_callback_is_quiet_after_shutdown(monkeypatch):
    seen: list[str] = []

    async def spy(agent_id: str, *, now: float | None = None) -> bool:
        seen.append(agent_id)
        return False

    monkeypatch.setattr(admission, "evaluate_promotion", spy)
    admission.register_callbacks()
    asyncio.run(admission.stop())

    asyncio.run(admission._on_refreshed(agent_metrics._never_computed(AGENT)))

    assert seen == []
