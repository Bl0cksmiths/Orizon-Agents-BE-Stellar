"""Story 4.02 — where a settlement and its disputes live (ADR 0002).

Four things are asserted here, and they are the four that can silently rot:

  1. The duplicate rule — one dispute per (job_id_hex, step_index) — holds even
     when two requests arrive at once, because in Postgres it is a UNIQUE INDEX
     rather than a read in Python. The concurrent case has its own test.
  2. The dispute table is APPEND-ONLY. A status transition INSERTs another row;
     nothing UPDATEs and nothing DELETEs, so the trail a chargeback is answered
     with cannot be rewritten by a later event.
  3. The reads are the ones the dispute rules actually make — by job, by task,
     by (job, step), by dispute id — and each answers with a dispute's CURRENT
     state rather than with some earlier row of its history.
  4. The store is chosen from `database_url` at first USE, not at import, so a
     DATABASE_URL that arrives later is honoured instead of ignored.

Postgres is exercised against a REAL Postgres (conftest `pg_dsn`: a CI service,
or pgserver locally, or a skip that says which to install). Those tests are
marked `postgres`, and each runs in a schema of its own. The SQL is where the
rules above live, so the SQL is what has to run: a fake that answers in Python
can only restate what the SQL was meant to do.

FakePool is kept below for what a fake is actually good for — the Python
AROUND the SQL: which statements the store sends and how many, that every
call names its bound, the pool's lifecycle. Its docstring says so. The async
calls run through `asyncio.run`, the repo's idiom, since pytest-asyncio is not
installed; against a real pool, through `pg_support.run`, which closes the
store inside the loop that dialled it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from typing import Any

import pytest
from pg_support import events, execute, fetch, run, settlements, statuses

from app.services import dispute_store, pg_schema
from app.services.dispute_store import (
    DisputeRecord,
    DisputeStore,
    DuplicateDisputeError,
    InMemoryDisputeStore,
    PostgresDisputeStore,
    SettlementRecord,
    SettlementStep,
)

JOB = "ab" * 32
OTHER_JOB = "cd" * 32
TASK = "task_alpha"
PAYER = "G" + "B" * 55
AGENT = "agt_writer"

STORE_LOGGER = "app.services.dispute_store"

STEPS = (
    SettlementStep(step_index=0, agent_id=AGENT, agent_name="Writer", price_usdc=1.5, delivered=True),
    SettlementStep(step_index=1, agent_id="agt_charts", agent_name=None, price_usdc=2.25, delivered=False),
)


def a_settlement(**overrides: Any) -> SettlementRecord:
    """A settled workflow, as `_settle_onchain` would record one."""
    base = SettlementRecord(
        task_id=TASK,
        payer=PAYER,
        auth_id_hex="a1" * 16,
        job_id_hex=JOB,
        charge_tx="tx_charge",
        proof_tx="tx_proof",
        settled_usdc=3.75,
        steps=STEPS,
        settled_at=1_700_000_000.0,
        window_closes_at=1_700_086_400.0,
    )
    return dataclasses.replace(base, **overrides)


# An adjudicator's note as written, ragged edges and all: the assertions on it
# are equality assertions, so anything the store trimmed or escaped shows up.
NOTE = "  step 0 delivered; the brief did not ask for charts\n"


def a_dispute(**overrides: Any) -> DisputeRecord:
    """A dispute of step 0 of that workflow, as the endpoint would open one."""
    base = DisputeRecord(
        id="dsp_0001",
        job_id_hex=JOB,
        task_id=TASK,
        step_index=0,
        agent_id=AGENT,
        payer=PAYER,
        reason="the summary was empty",
        status="open",
        charged_usdc=1.5,
        creditable_usdc=1.5,
        opened_at=1_700_000_100.0,
    )
    return dataclasses.replace(base, **overrides)


@pytest.fixture(params=["in-memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def store(request: pytest.FixtureRequest) -> DisputeStore:
    """Both implementations, for the rules they share: the in-memory store, and
    the Postgres store over a real database (conftest `pg_dsn`). A rule that
    holds only on the store the hermetic suite happens to run is not a rule."""
    if request.param == "in-memory":
        return InMemoryDisputeStore()
    return PostgresDisputeStore(request.getfixturevalue("pg_dsn"))


@pytest.fixture
def pg(pg_dsn: str) -> PostgresDisputeStore:
    """The Postgres store over a real database, in a schema of this test's own."""
    return PostgresDisputeStore(pg_dsn)


# ── settlements, in memory ────────────────────────────────────────────────


def test_a_settlement_is_read_back_by_job_and_by_task() -> None:
    """Both reads exist because both callers do: the dispute endpoint has a job
    id from the buyer's receipt, the task view has only its own task id."""
    store = InMemoryDisputeStore()

    async def go() -> tuple[SettlementRecord | None, SettlementRecord | None]:
        await store.record_settlement(a_settlement())
        return await store.get_settlement(JOB), await store.get_settlement_by_task(TASK)

    by_job, by_task = asyncio.run(go())

    assert by_job is not None
    assert by_task is not None
    assert by_job == by_task
    assert by_job.window_closes_at == 1_700_086_400.0
    assert by_job.settled_usdc == 3.75


def test_an_unsettled_job_or_task_has_no_settlement() -> None:
    """None, not an exception: a workflow that was never paid for simply has no
    dispute window, and that is an answer rather than a failure."""
    store = InMemoryDisputeStore()

    assert asyncio.run(store.get_settlement(OTHER_JOB)) is None
    assert asyncio.run(store.get_settlement_by_task("task_never")) is None


def test_the_newest_settlement_wins_when_a_task_settles_twice() -> None:
    """A retried charge or a replayed callback must not leave the buyer with the
    window from the attempt that did not stick."""
    store = InMemoryDisputeStore()

    async def go() -> SettlementRecord | None:
        await store.record_settlement(a_settlement())
        await store.record_settlement(a_settlement(job_id_hex=OTHER_JOB, window_closes_at=1_700_172_800.0))
        return await store.get_settlement_by_task(TASK)

    latest = asyncio.run(go())

    assert latest is not None
    assert latest.job_id_hex == OTHER_JOB
    assert latest.window_closes_at == 1_700_172_800.0


def test_the_step_breakdown_is_addressable_by_step_index() -> None:
    """`step(i)` is what turns "dispute step 1" into the price a credit is
    computed from, and what refuses a step that never delivered."""
    store = InMemoryDisputeStore()

    async def go() -> SettlementRecord | None:
        await store.record_settlement(a_settlement())
        return await store.get_settlement(JOB)

    settled = asyncio.run(go())

    assert settled is not None
    assert settled.step(0) is not None
    assert settled.step(0).price_usdc == 1.5  # type: ignore[union-attr]
    assert settled.step(1) is not None
    assert settled.step(1).delivered is False  # type: ignore[union-attr]
    assert settled.step(7) is None


# ── disputes, in memory ───────────────────────────────────────────────────


def test_an_opened_dispute_is_found_by_its_id_and_by_its_step() -> None:
    """Two lookups, two callers: `GET /api/disputes/{id}` has the id the buyer
    was given, and a second "dispute this step" request has only the step."""
    store = InMemoryDisputeStore()

    async def go() -> tuple[DisputeRecord, DisputeRecord | None, DisputeRecord | None]:
        opened = await store.open_dispute(a_dispute())
        return opened, await store.get_dispute(opened.id), await store.find_dispute(JOB, 0)

    opened, by_id, by_step = asyncio.run(go())

    assert opened.status == "open"
    assert by_id == opened
    assert by_step == opened


def test_an_unknown_dispute_is_none_rather_than_an_error() -> None:
    store = InMemoryDisputeStore()

    assert asyncio.run(store.get_dispute("dsp_never")) is None
    assert asyncio.run(store.find_dispute(JOB, 3)) is None


def test_a_second_dispute_of_the_same_step_is_refused_with_the_first() -> None:
    """The product rule: the second attempt is answered WITH the first dispute,
    unchanged, so a double click shows the buyer what they already opened rather
    than an error they cannot act on."""
    store = InMemoryDisputeStore()

    async def go() -> DisputeRecord:
        return await store.open_dispute(a_dispute())

    first = asyncio.run(go())

    second_try = store.open_dispute(a_dispute(id="dsp_0002", reason="a second try"))
    with pytest.raises(DuplicateDisputeError) as excinfo:
        asyncio.run(second_try)

    assert excinfo.value.existing == first
    assert excinfo.value.existing.reason == "the summary was empty"
    # The loser left nothing behind: one dispute, and the id it was given never
    # became a record.
    assert asyncio.run(store.get_dispute("dsp_0002")) is None


def test_a_different_step_or_a_different_job_is_not_a_duplicate() -> None:
    """The identity is the PAIR. One bad step in a five-step workflow must not
    stop the buyer disputing another, and two workflows are never each other's
    duplicate however their steps line up."""
    store = InMemoryDisputeStore()

    async def go() -> tuple[DisputeRecord, DisputeRecord]:
        await store.open_dispute(a_dispute())
        other_step = await store.open_dispute(a_dispute(id="dsp_0002", step_index=1))
        other_job = await store.open_dispute(a_dispute(id="dsp_0003", job_id_hex=OTHER_JOB))
        return other_step, other_job

    other_step, other_job = asyncio.run(go())

    assert other_step.id == "dsp_0002"
    assert other_job.id == "dsp_0003"
    assert len(store._disputes) == 3


def test_every_dispute_of_one_task_is_listed_and_no_other_task_s_is() -> None:
    """What the task view reads. A dispute of another task appearing here would
    show one buyer another buyer's complaint."""
    store = InMemoryDisputeStore()

    async def go() -> tuple[DisputeRecord, ...]:
        await store.open_dispute(a_dispute())
        await store.open_dispute(a_dispute(id="dsp_0002", step_index=1))
        await store.open_dispute(a_dispute(id="dsp_0003", task_id="task_beta", job_id_hex=OTHER_JOB))
        return await store.list_disputes_for_task(TASK)

    listed = asyncio.run(go())

    assert [d.id for d in listed] == ["dsp_0001", "dsp_0002"]
    assert asyncio.run(store.list_disputes_for_task("task_never")) == ()


def test_both_stores_list_a_task_s_disputes_in_the_same_order() -> None:
    """The two stores must not disagree about order, and only this test can
    tell: every other test in this suite runs against the in-memory one, which
    used to answer in INSERTION order while Postgres answers oldest-first.

    Insertion order is the order this process happened to see them — a restart,
    an eviction or a dispute opened against an older settlement all change it —
    so a task view read from memory and a task view read from the database
    listed a buyer's own disputes differently, and nothing hermetic could
    notice. The disputes below are opened NEWEST first, so an implementation
    that returns them as they arrived cannot pass."""

    async def listed(store: DisputeStore) -> list[str]:
        await store.open_dispute(a_dispute(id="dsp_late", step_index=1, opened_at=1_700_000_900.0))
        await store.open_dispute(a_dispute(id="dsp_early", step_index=0, opened_at=1_700_000_100.0))
        return [d.id for d in await store.list_disputes_for_task(TASK)]

    in_memory = asyncio.run(listed(InMemoryDisputeStore()))
    postgres = asyncio.run(listed(_pg(FakePool())))

    assert in_memory == postgres == ["dsp_early", "dsp_late"]


def test_a_dispute_id_is_prefixed_and_unguessable() -> None:
    """The id is the only credential `GET /api/disputes/{id}` has — it is handed
    to the buyer and to nobody else — so it is long random hex rather than a
    counter anyone could walk to read another buyer's complaint.

    128 bits, not 64: an unauthenticated route guarded by a bearer secret is
    guarded by its width, and 8 bytes makes guessing a budget question. It
    fits everywhere it has to — both columns are TEXT and every route bounds
    the path at 64 characters, against the 36 this produces."""
    first, second = dispute_store.new_dispute_id(), dispute_store.new_dispute_id()

    assert first.startswith("dsp_")
    assert len(first) == len("dsp_") + 32
    assert len(first) <= 64
    int(first.removeprefix("dsp_"), 16)  # hex, or this raises
    assert first != second


# ── status transitions, in memory ─────────────────────────────────────────


def test_a_transition_moves_the_status_and_stamps_the_resolution() -> None:
    """What story 4.03 calls when it upholds a dispute. The updated record is
    RETURNED, so the caller acts on what was written rather than on a second
    read."""
    store = InMemoryDisputeStore()

    async def go() -> tuple[DisputeRecord, DisputeRecord | None]:
        opened = await store.open_dispute(a_dispute())
        assert opened.resolved_at is None
        updated = await store.append_status(opened.id, "upheld")
        return updated, await store.get_dispute(opened.id)

    before = time.time()
    updated, stored = asyncio.run(go())
    after = time.time()

    assert updated.status == "upheld"
    assert updated.resolved_at is not None
    assert before <= updated.resolved_at <= after
    assert stored == updated
    # Everything the buyer was told at opening time is still exactly what it was.
    assert updated.reason == "the summary was empty"
    assert updated.creditable_usdc == 1.5
    assert updated.opened_at == 1_700_000_100.0


def test_a_later_transition_keeps_what_an_earlier_one_recorded() -> None:
    """4.03 records the refund transaction and 4.04 the rating one, minutes
    apart. The second must not erase the first, and it must not move the moment
    the dispute was resolved."""
    store = InMemoryDisputeStore()

    async def go() -> tuple[DisputeRecord, DisputeRecord]:
        opened = await store.open_dispute(a_dispute())
        credited = await store.append_status(opened.id, "credited", refund_tx="tx_refund")
        rated = await store.append_status(opened.id, "credited", rating_tx="tx_rating")
        return credited, rated

    credited, rated = asyncio.run(go())

    assert rated.refund_tx == "tx_refund"
    assert rated.rating_tx == "tx_rating"
    assert rated.resolved_at == credited.resolved_at


def test_a_transition_may_name_the_moment_it_resolved() -> None:
    """A caller that already has the on-chain timestamp passes it rather than
    letting the store date the row from when it happened to be written."""
    store = InMemoryDisputeStore()

    async def go() -> DisputeRecord:
        opened = await store.open_dispute(a_dispute())
        return await store.append_status(opened.id, "rejected", resolved_at=1_700_009_999.0)

    assert asyncio.run(go()).resolved_at == 1_700_009_999.0


def test_an_adjudicators_note_is_kept_and_not_erased_by_a_later_transition() -> None:
    """The platform's half of the argument, made as durable as the buyer's.

    A buyer's `reason` is on the record from the moment they open the dispute.
    A rejection recorded only a status and a timestamp, which is backwards —
    rejection is the outcome most likely to be contested — and 4.04's rating
    lands minutes later, so a transition that blanked the note would take it
    off the record almost immediately.
    """
    store = InMemoryDisputeStore()

    async def go() -> tuple[DisputeRecord, DisputeRecord]:
        opened = await store.open_dispute(a_dispute())
        assert opened.note is None
        rejected = await store.append_status(opened.id, "rejected", note=NOTE)
        return rejected, await store.append_status(opened.id, "rejected", rating_tx="tx_rating")

    rejected, rated = asyncio.run(go())

    assert rejected.note == NOTE
    # The rating transition named no note, so the one already recorded stands.
    assert rated.note == NOTE
    assert rated.rating_tx == "tx_rating"
    # And the buyer's side is untouched by the platform's.
    assert rated.reason == "the summary was empty"


def test_an_adjudicators_note_is_stored_exactly_as_given() -> None:
    """Bounding and sanitising untrusted text is the caller's job — the
    adjudication path already does it. A store that trimmed or escaped evidence
    on its way in would quietly change what the platform is on record as having
    said."""
    store = InMemoryDisputeStore()

    async def go() -> DisputeRecord:
        opened = await store.open_dispute(a_dispute())
        return await store.append_status(opened.id, "rejected", note=NOTE)

    assert asyncio.run(go()).note == NOTE


def test_a_transition_on_an_unknown_dispute_is_a_key_error() -> None:
    """Not a silently created record: a dispute id that does not exist is a bug
    in the caller, and a store that invented one would hide it."""
    store = InMemoryDisputeStore()

    transition = store.append_status("dsp_never", "upheld")
    with pytest.raises(KeyError):
        asyncio.run(transition)


def test_a_resolution_stamped_at_epoch_zero_is_still_a_resolution(store: DisputeStore) -> None:
    """`resolved_at` is stamped once and never moved, and 0.0 is a moment like
    any other. COALESCE keeps it in Postgres; read with truthiness rather than
    `is not None` — the rule this file states everywhere else — the in-memory
    store re-stamped it with today's clock, so the two answered differently
    about when a dispute was resolved and only one of them was right."""

    async def go(store: DisputeStore) -> tuple[float | None, float | None]:
        opened = await store.open_dispute(a_dispute())
        upheld = await store.append_status(opened.id, "upheld", resolved_at=0.0)
        credited = await store.append_status(opened.id, "credited", refund_tx="tx_refund")
        assert upheld is not None
        assert credited is not None
        return upheld.resolved_at, credited.resolved_at

    assert run(store, go(store)) == (0.0, 0.0)


# ── the precondition on a transition ──────────────────────────────────────
#
# The compare-and-set every adjudication rests on (`expected_status`), asserted
# on BOTH stores: in memory it is an `if`, in Postgres it is a clause of the
# INSERT's own SELECT, and only running that statement shows the clause works.


def test_a_stale_decision_cannot_drag_a_credited_dispute_back_to_upheld(store: DisputeStore) -> None:
    """The double payment, in four lines.

    A caller reads a dispute, decides, and appends; the append is a round trip
    later, and in between the dispute can be adjudicated, claimed and paid by
    somebody else. An unconditional append writes the stale decision anyway,
    and `credited` dragged back to `upheld` is a dispute that can be claimed
    and paid a SECOND time out of the platform wallet, with nothing on-chain
    to take the second transfer back.

    Naming the status the decision was read from is what refuses it."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None, DisputeRecord | None]:
        opened = await store.open_dispute(a_dispute())
        # What the stale caller read, one round trip ago.
        stale = await store.get_dispute(opened.id)
        assert stale is not None
        assert stale.status == "open"
        # Meanwhile the dispute is upheld, claimed and paid.
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        await store.append_status(opened.id, "credited", refund_tx="tx_paid", credited_usdc=1.5)
        refused = await store.append_status(opened.id, "upheld", expected_status=stale.status)
        return refused, await store.get_dispute(opened.id), await store.claim_refund(opened.id)

    refused, current, second_claim = run(store, go())

    assert refused is None
    # Nothing was written: the dispute still reads as paid, with its hash.
    assert current is not None
    assert current.status == "credited"
    assert current.refund_tx == "tx_paid"
    # And so the second payout cannot even be claimed, let alone signed.
    assert second_claim is None


def test_a_stale_decision_cannot_pay_a_dispute_that_was_rejected(store: DisputeStore) -> None:
    """The other half of the same bug, and the one that pays out money the
    adjudicator refused: `rejected` dragged back to `upheld` is a dispute
    decided AGAINST the buyer becoming claimable and payable."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None]:
        opened = await store.open_dispute(a_dispute())
        await store.append_status(opened.id, "rejected", note=NOTE)
        refused = await store.append_status(opened.id, "upheld", expected_status="open")
        return refused, await store.get_dispute(opened.id)

    refused, current = run(store, go())

    assert refused is None
    assert current is not None
    assert current.status == "rejected"
    # The buyer's explanation is still the one they were given.
    assert current.note == NOTE


def test_a_transition_that_names_no_expectation_still_lands_unconditionally(store: DisputeStore) -> None:
    """The operator's reconciliation write (docs/disputes.md): a person who has
    read the chain is correcting the record ON PURPOSE, and their write has to
    land whatever the dispute currently says. Passing no expectation is how
    that is asked for, so the default cannot be a precondition."""

    async def go() -> DisputeRecord | None:
        opened = await store.open_dispute(a_dispute())
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        return await store.append_status(opened.id, "credited", refund_tx="tx_reconciled", credited_usdc=1.5)

    recorded = run(store, go())

    assert recorded is not None
    assert recorded.status == "credited"
    assert recorded.refund_tx == "tx_reconciled"


def test_a_transition_that_matches_the_expectation_is_written(store: DisputeStore) -> None:
    """The precondition refuses a dispute that MOVED, and nothing else. An
    implementation that refused whenever an expectation was named would break
    every adjudication while passing the two tests above."""

    async def go() -> DisputeRecord | None:
        opened = await store.open_dispute(a_dispute())
        return await store.append_status(opened.id, "upheld", expected_status="open")

    upheld = run(store, go())

    assert upheld is not None
    assert upheld.status == "upheld"


def test_an_unknown_dispute_is_a_key_error_even_with_an_expectation(store: DisputeStore) -> None:
    """None means "this dispute has moved"; KeyError means "there is no such
    dispute". Folding the second into the first would let a caller with a typo
    in an id read it as a lost race and move on."""
    transition = store.append_status("dsp_never", "upheld", expected_status="open")
    with pytest.raises(KeyError):
        run(store, transition)


# ── the in-flight amount ──────────────────────────────────────────────────


def test_an_in_flight_amount_is_kept_beside_its_hash_and_never_read_as_credited(store: DisputeStore) -> None:
    """A timed-out submission records its hash AND the amount it was for, so a
    reconcile that later finds it landed has the figure to check the chain
    against. A later transition naming neither keeps both, as COALESCE keeps
    the hash. And it is never `credited_usdc`: that is money that landed, the
    one a receipt prints, and an in-flight amount may never arrive."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None]:
        opened = await store.open_dispute(a_dispute())
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        timed_out = await store.append_status(
            opened.id, "crediting", refund_tx="tx_inflight", inflight_usdc=1.25, expected_status="crediting"
        )
        noted = await store.append_status(opened.id, "crediting", expected_status="crediting")
        return timed_out, noted

    timed_out, noted = run(store, go())

    assert timed_out is not None
    assert (timed_out.refund_tx, timed_out.inflight_usdc, timed_out.credited_usdc) == ("tx_inflight", 1.25, None)
    assert noted is not None
    assert (noted.refund_tx, noted.inflight_usdc, noted.credited_usdc) == ("tx_inflight", 1.25, None)


def test_a_claim_and_a_release_clear_the_in_flight_amount_with_the_hash(store: DisputeStore) -> None:
    """Both mutex transitions say "no transfer is in flight", so the amount of
    the dead one must not follow the dispute into its next attempt, exactly as
    its hash does not."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None]:
        opened = await store.open_dispute(a_dispute())
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        await store.append_status(opened.id, "crediting", refund_tx="tx_dead", inflight_usdc=1.25)
        released = await store.release_refund_claim(opened.id)
        # A released dispute that somehow still carried an amount would hand it
        # to the claim that follows; claiming clears it on its own account too.
        await store.append_status(opened.id, "upheld", inflight_usdc=0.5)
        return released, await store.claim_refund(opened.id)

    released, reclaimed = run(store, go())

    assert released is not None
    assert (released.refund_tx, released.inflight_usdc) == (None, None)
    assert reclaimed is not None
    assert (reclaimed.refund_tx, reclaimed.inflight_usdc) == (None, None)


def test_the_in_flight_column_is_added_to_a_table_that_already_exists(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """`dispute_events` is live wherever 4.06 ran, without this column, and
    CREATE TABLE IF NOT EXISTS does nothing to a table that is there. The ALTER
    is the whole of the migration: a table as the previous build left it, with
    a dispute already in flight on it, gains the column on the next boot, and
    the old row reads as "no amount recorded" rather than as a zero."""

    async def seed() -> None:
        old = PostgresDisputeStore(pg_dsn)
        try:
            opened = await old.open_dispute(a_dispute())
            await old.append_status(opened.id, "upheld")
            await old.claim_refund(opened.id)
            await old.append_status(opened.id, "crediting", refund_tx="tx_before_the_sweep")
        finally:
            await old.close()
        await execute(pg_dsn, "ALTER TABLE dispute_events DROP COLUMN inflight_usdc")

    asyncio.run(seed())

    async def go() -> tuple[Any, ...]:
        before = await pg.get_dispute("dsp_0001")
        after = await pg.append_status("dsp_0001", "crediting", inflight_usdc=1.5, expected_status="crediting")
        columns = await fetch(
            pg_dsn,
            "SELECT data_type FROM information_schema.columns WHERE table_schema = current_schema()"
            " AND table_name = 'dispute_events' AND column_name = 'inflight_usdc'",
        )
        return before, after, columns

    before, after, columns = run(pg, go())

    assert [c["data_type"] for c in columns] == ["double precision"]
    assert before is not None
    assert before.refund_tx == "tx_before_the_sweep"
    assert before.inflight_usdc is None
    assert after is not None
    assert (after.refund_tx, after.inflight_usdc) == ("tx_before_the_sweep", 1.5)


def test_a_release_naming_a_transfer_refuses_a_claim_taken_again_over_another(store: DisputeStore) -> None:
    """The reconcile sweep's race, in the store. A sweep reads `tx_old` as
    never-landed and decides to release; before it writes, the dispute is
    released by somebody else, claimed again, and a NEW transfer goes out
    (`tx_new`) and times out. The status is `crediting` again, so a release
    gated on the status alone would drop the claim protecting `tx_new` — and the
    next uphold would pay the buyer a second time when it lands. Naming the
    transfer the decision was about refuses it, and leaves the claim held."""

    async def go() -> tuple[Any, ...]:
        opened = await store.open_dispute(a_dispute())
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        await store.append_status(opened.id, "crediting", refund_tx="tx_old", inflight_usdc=1.5)
        await store.release_refund_claim(opened.id)
        await store.claim_refund(opened.id)
        no_hash_yet = await store.release_refund_claim(opened.id, expected_refund_tx="tx_old")
        await store.append_status(opened.id, "crediting", refund_tx="tx_new", inflight_usdc=1.5)
        stale = await store.release_refund_claim(opened.id, expected_refund_tx="tx_old")
        held = [c.dispute_id for c in await store.list_refund_claims()]
        current = await store.release_refund_claim(opened.id, expected_refund_tx="tx_new")
        return no_hash_yet, stale, held, current, await store.list_refund_claims()

    no_hash_yet, stale, held, current, after = run(store, go())

    assert no_hash_yet is None
    assert stale is None
    assert held == ["dsp_0001"]
    assert current is not None
    assert current.status == "upheld"
    assert after == ()


def test_a_credit_naming_a_transfer_refuses_a_dispute_now_waiting_on_another(store: DisputeStore) -> None:
    """The same race on the `credited` side. A verdict that `tx_old` landed is
    not a verdict about `tx_new`, and closing the dispute over it would drop
    the claim protecting a transfer that may still land unrecorded. Refused,
    and the refusal is the WHOLE statement: the mutex stays too."""

    async def go() -> tuple[Any, ...]:
        opened = await store.open_dispute(a_dispute())
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        await store.append_status(opened.id, "crediting", refund_tx="tx_new", inflight_usdc=1.5)
        refused = await store.append_status(
            opened.id,
            "credited",
            refund_tx="tx_old",
            credited_usdc=1.5,
            expected_status="crediting",
            expected_refund_tx="tx_old",
        )
        held = [c.dispute_id for c in await store.list_refund_claims()]
        landed = await store.append_status(
            opened.id,
            "credited",
            refund_tx="tx_new",
            credited_usdc=1.5,
            expected_status="crediting",
            expected_refund_tx="tx_new",
        )
        return refused, held, landed, await store.list_refund_claims()

    refused, held, landed, after = run(store, go())

    assert refused is None
    assert held == ["dsp_0001"]
    assert landed is not None
    assert (landed.status, landed.refund_tx, landed.credited_usdc) == ("credited", "tx_new", 1.5)
    assert after == ()


# ── the bound on the in-memory store ──────────────────────────────────────


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == STORE_LOGGER]


def test_a_dropped_settlement_is_announced_rather_than_lost_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The cap is what keeps a long-lived local process bounded, and dropping a
    settlement silently retires a dispute window a buyer was promised. It is a
    WARNING naming the record and the fix, the way ramp_store's eviction is."""
    monkeypatch.setattr(dispute_store, "_MAX_IN_MEMORY", 2)
    store = InMemoryDisputeStore()

    with caplog.at_level(logging.WARNING, logger=STORE_LOGGER):

        async def go() -> None:
            for n in range(3):
                await store.record_settlement(a_settlement(job_id_hex=f"{n:064x}"))

        asyncio.run(go())

    assert len(store._settlements) == 2
    assert asyncio.run(store.get_settlement(f"{0:064x}")) is None
    lines = _messages(caplog)
    assert any(f"{0:064x}" in m and "DATABASE_URL" in m for m in lines)


def test_a_dropped_dispute_is_announced_too(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A dispute that evaporates is worse than a feature that was never
    offered: the buyer believes a complaint is on file. It only ever goes
    with its settlement, and the warning names both."""
    monkeypatch.setattr(dispute_store, "_MAX_IN_MEMORY", 2)
    store = InMemoryDisputeStore()

    with caplog.at_level(logging.WARNING, logger=STORE_LOGGER):

        async def go() -> None:
            for n in range(3):
                await store.record_settlement(a_settlement(job_id_hex=f"{n:064x}"))
                await store.open_dispute(a_dispute(id=f"dsp_{n}", job_id_hex=f"{n:064x}"))
                await store.append_status(f"dsp_{n}", "rejected", note=NOTE)

        asyncio.run(go())

    assert len(store._disputes) == 2
    assert asyncio.run(store.get_dispute("dsp_0")) is None
    assert asyncio.run(store.get_settlement(f"{0:064x}")) is None
    assert any("dsp_0" in m and f"{0:064x}" in m and "DATABASE_URL" in m for m in _messages(caplog))


def test_closing_the_in_memory_store_is_safe_twice() -> None:
    """There is no pool to release here, but close() must mean the same thing
    on both sides of the Protocol rather than being callable on only one."""
    store = InMemoryDisputeStore()

    async def go() -> None:
        await store.record_settlement(a_settlement())
        await store.close()
        await store.close()

    asyncio.run(go())


# ── the fake pool ─────────────────────────────────────────────────────────

# The INSERT parameter order, named. `$1..$n` of _INSERT_SETTLEMENT_SQL and
# _INSERT_DISPUTE_SQL respectively: reordering either statement without
# reordering these makes the fake store the wrong values, which every read test
# below then fails on.
_SETTLEMENT_COLUMNS = (
    "task_id",
    "payer",
    "auth_id_hex",
    "job_id_hex",
    "charge_tx",
    "proof_tx",
    "settled_usdc",
    "steps",
    "settled_at",
    "window_closes_at",
    "authorized_stroops",
)
_DISPUTE_COLUMNS = (
    "dispute_id",
    "job_id_hex",
    "task_id",
    "step_index",
    "agent_id",
    "payer",
    "reason",
    "status",
    "charged_usdc",
    "creditable_usdc",
    "opened_at",
    "resolved_at",
    "refund_tx",
    "rating_tx",
    "note",
    "credited_usdc",
    "updated_at",
    "rating_confirmed",
    "inflight_usdc",
)


def _newest(rows: list[dict[str, Any]], **where: Any) -> dict[str, Any] | None:
    """`WHERE <where> ORDER BY id DESC LIMIT 1` — list order is `id` order."""
    matching = [r for r in rows if all(r[column] == value for column, value in where.items())]
    return matching[-1] if matching else None


def _coalesce(*values: Any) -> Any:
    """SQL COALESCE: the first value that is not NULL."""
    return next((v for v in values if v is not None), None)


class FakePool:
    """Stands in for an asyncpg pool: records every statement and models the two
    tables just well enough to answer the queries the store sends.

    A MODEL OF THE SQL, NOT THE SQL, and nothing it answers is evidence about
    the SQL. It picks a Python branch by comparing the statement with this
    module's own constant, so a statement edited to do something else still
    matches and the branch still answers as if it were right: ten of eleven
    mutants to the money path's SQL once passed every test that ran here. Every
    behaviour modelled below is therefore asserted against a real Postgres too
    (the `postgres`-marked tests, and tests/test_dispute_store_postgres.py), and
    a new claim about what a statement DOES belongs there, never here alone.

    What it is kept for is what needs no database: the statements the store
    sends and in what order (a claim is ONE statement; an append is the lock
    and then the write), the bound every call names, the lazy one-time DDL and
    the pool's lifecycle — at unit speed, on a machine with no Postgres. The
    modelling itself stays because tests/test_dispute_receipt_fields.py still
    runs its store rules over it.

    Rows are kept in plain lists, and list order IS the BIGSERIAL `id` order the
    real queries sort by — so "the newest row" means the same thing here as it
    does in Postgres, and an implementation that started UPDATEing rows instead
    of appending them would visibly change `disputes`.

    Statements are dispatched by EQUALITY against the module's own constants,
    never by sniffing for a substring. Three of them contain both `INSERT` and
    `dispute_events`, so substring matching would route a status transition into
    the opening branch and the tests would keep passing while asserting the
    wrong thing; equality means a statement this fake has not been taught fails
    loudly here instead.

    Every call awaits before it touches a row. That models what a pool really
    is — each statement atomic, statements interleaved — and it is what lets the
    concurrent test below tell a guard that lives in the index from one that
    lives in Python.
    """

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.settlements: list[dict[str, Any]] = []
        self.disputes: list[dict[str, Any]] = []
        # The refund mutex: dispute_id -> claimed_at, which is the whole of
        # `refund_claims`. A dict rather than a set because the claim time is
        # what makes the table readable as a reconciliation queue.
        self.claims: dict[str, float] = {}
        # Row locks, one per dispute id, taken by _LOCK_DISPUTE_SQL and held
        # until the transaction that took them ends. Postgres locks a row;
        # there are no rows to lock here, so the dispute id stands in for the
        # opening row every appender for that dispute queues on.
        self.row_locks: dict[str, asyncio.Lock] = {}
        # What each call passed as its bound. A pool call that names none can
        # wait forever, so the value is recorded rather than discarded.
        self.timeouts: list[float | None] = []
        self.acquired: list[float | None] = []
        self.closed = 0

    async def execute(self, sql: str, *args: Any, timeout: float | None = None) -> str:
        self.statements.append(sql)
        self.timeouts.append(timeout)
        await asyncio.sleep(0)
        if sql == dispute_store._INSERT_SETTLEMENT_SQL:
            self.settlements.append(dict(zip(_SETTLEMENT_COLUMNS, args, strict=True)))
            return "INSERT 0 1"
        assert sql in (
            pg_schema.DDL_LOCK_SQL,
            dispute_store._CREATE_SETTLEMENTS_SQL,
            dispute_store._CREATE_DISPUTES_SQL,
            dispute_store._CREATE_REFUND_CLAIMS_SQL,
            dispute_store._CREATE_ESCROW_HOLDS_SQL,
            dispute_store._CREATE_DISPUTE_REASONS_SQL,
            dispute_store._ALTER_ESCROW_HOLDS_RATINGS_SQL,
        ), f"unexpected statement: {sql}"
        return "CREATE TABLE"

    async def fetchrow(self, sql: str, *args: Any, timeout: float | None = None) -> dict[str, Any] | None:
        self.statements.append(sql)
        self.timeouts.append(timeout)
        await asyncio.sleep(0)
        if sql == dispute_store._SELECT_SETTLEMENT_BY_JOB_SQL:
            return _newest(self.settlements, job_id_hex=args[0])
        if sql == dispute_store._SELECT_SETTLEMENT_BY_TASK_SQL:
            return _newest(self.settlements, task_id=args[0])
        if sql == dispute_store._INSERT_DISPUTE_SQL:
            return self._open_dispute(args)
        if sql == dispute_store._APPEND_STATUS_SQL:
            return await self._append_status(args)
        if sql == dispute_store._SELECT_DISPUTE_SQL:
            return _newest(self.disputes, dispute_id=args[0])
        if sql == dispute_store._CLAIM_REFUND_SQL:
            return await self._claim_refund(args)
        if sql == dispute_store._RELEASE_REFUND_CLAIM_SQL:
            return await self._release_refund_claim(*args)
        assert sql == dispute_store._SELECT_DISPUTE_BY_STEP_SQL, f"unexpected statement: {sql}"
        return _newest(self.disputes, job_id_hex=args[0], step_index=args[1])

    async def fetch(self, sql: str, *args: Any, timeout: float | None = None) -> list[dict[str, Any]]:
        self.statements.append(sql)
        self.timeouts.append(timeout)
        await asyncio.sleep(0)
        if sql == dispute_store._SELECT_REFUND_CLAIMS_SQL:
            # ORDER BY claimed_at, dispute_id: oldest claim first, and a stable
            # tiebreak for two taken in the same clock tick.
            return [
                {"dispute_id": dispute_id, "claimed_at": at}
                for dispute_id, at in sorted(self.claims.items(), key=lambda claim: (claim[1], claim[0]))
            ]
        assert sql == dispute_store._SELECT_DISPUTES_FOR_TASK_SQL, f"unexpected statement: {sql}"
        # DISTINCT ON (dispute_id) ... ORDER BY dispute_id, id DESC keeps the
        # newest row per dispute; the outer ORDER BY re-sorts them for the
        # reader. A dict comprehension keeps the LAST occurrence, which is the
        # newest row.
        newest = {r["dispute_id"]: r for r in self.disputes if r["task_id"] == args[0]}
        return sorted(newest.values(), key=lambda r: (r["opened_at"], r["step_index"]))

    async def _claim_refund(self, args: tuple[Any, ...]) -> dict[str, Any] | None:
        """_CLAIM_REFUND_SQL: the `latest` CTE, the mutex insert and the event
        insert, as one statement sharing ONE snapshot.

        The snapshot is the part worth modelling. `latest` is read before
        anything is written, and a claim that commits in between is invisible
        to it — so the status this reads can rule a claim out but can never
        separate two claimants. The sleep below IS that window: everything
        after it runs with a status that may already be stale, and the PRIMARY
        KEY is the only thing left to arbitrate. An implementation that
        dropped `refund_claims` and leaned on the status alone would append two
        `crediting` rows here, which is exactly the double credit the table
        exists to prevent.
        """
        dispute_id, claimed_at = args
        latest = _newest(self.disputes, dispute_id=dispute_id)
        await asyncio.sleep(0)
        # `SELECT $1, $2 FROM latest WHERE latest.status = 'upheld'` selects
        # nothing, so the mutex row is not written and the main INSERT — which
        # JOINs `claim` — writes nothing either.
        if latest is None or latest["status"] != "upheld":
            return None
        if dispute_id in self.claims:  # ON CONFLICT (dispute_id) DO NOTHING
            return None
        self.claims[dispute_id] = claimed_at
        # The status changes and the row is dated by the claim's own clock
        # reading; resolved_at, the rating hash and the receipt's facts are
        # copied forward, because `crediting` is not a resolution. The refund
        # hash is cleared: this payout has no transaction yet.
        row = latest | {
            "status": "crediting",
            "updated_at": claimed_at,
            "refund_tx": None,
            "inflight_usdc": None,
            "opening": False,
        }
        self.disputes.append(row)
        return row

    async def _release_refund_claim(
        self, dispute_id: str, now: float, expected_refund_tx: str | None
    ) -> dict[str, Any] | None:
        """_RELEASE_REFUND_CLAIM_SQL: the DELETE and the `upheld` row, one
        statement and one snapshot.

        Both halves are gated on the SAME status from that one snapshot, so
        the mutex and the dispute cannot end up disagreeing about whether a
        payout is in flight — and the DELETE is a no-op rather than a
        precondition, which is what lets a release repair a `crediting`
        dispute whose claim row went missing.
        """
        latest = _newest(self.disputes, dispute_id=dispute_id)
        await asyncio.sleep(0)
        if latest is None or latest["status"] != "crediting":
            return None
        if expected_refund_tx is not None and latest["refund_tx"] != expected_refund_tx:
            return None
        self.claims.pop(dispute_id, None)
        # Released only when nothing landed, so no refund hash goes with it.
        row = latest | {
            "status": "upheld",
            "updated_at": now,
            "refund_tx": None,
            "inflight_usdc": None,
            "opening": False,
        }
        self.disputes.append(row)
        return row

    def _open_dispute(self, args: tuple[Any, ...]) -> dict[str, Any] | None:
        row = dict(zip(_DISPUTE_COLUMNS, args, strict=True)) | {"opening": True}
        # dispute_events_one_per_step_idx: UNIQUE (job_id_hex, step_index) WHERE
        # opening. ON CONFLICT ... DO NOTHING writes nothing and returns nothing.
        if any(
            r["opening"] and r["job_id_hex"] == row["job_id_hex"] and r["step_index"] == row["step_index"]
            for r in self.disputes
        ):
            return None
        self.disputes.append(row)
        return {"dispute_id": row["dispute_id"]}

    async def _append_status(self, args: tuple[Any, ...]) -> dict[str, Any] | None:
        """_APPEND_STATUS_SQL: the `latest` CTE, the mutex DELETE and the event
        insert, as one statement — and ONE snapshot, modelled the way
        `_claim_refund` models its own.

        The sleep below IS that snapshot window. `latest` is read before
        anything is written, and a transition that commits in between is
        invisible to it, so everything after the sleep runs from a row that may
        already be stale. Modelling the append as an atomic read-modify-write
        instead — which this fake did until the window was found — certifies a
        guarantee no database gives: at READ COMMITTED two concurrent
        statements take their own snapshots, and this one blocks on nothing.
        """
        (
            dispute_id,
            status,
            refund_tx,
            rating_tx,
            note,
            resolved_at,
            now,
            credited_usdc,
            rating_confirmed,
            expected_status,
            inflight_usdc,
            expected_refund_tx,
        ) = args
        latest = _newest(self.disputes, dispute_id=dispute_id)
        await asyncio.sleep(0)
        # `finished`: the mutex is dropped by the same statement that ends the
        # dispute. Being a data-modifying CTE it is evaluated whether or not
        # the INSERT beside it writes a row, so it is modelled before the early
        # return rather than after it — and it repeats the precondition, from
        # the same snapshot, because a transition that is refused must leave
        # the mutex where it is.
        holds = latest is not None and (
            (expected_status is None or latest["status"] == expected_status)
            and (expected_refund_tx is None or latest["refund_tx"] == expected_refund_tx)
        )
        if status in ("credited", "rejected") and holds:
            self.claims.pop(dispute_id, None)
        # `INSERT ... SELECT FROM latest`: with no history there is nothing to
        # select, so nothing is written and nothing comes back.
        if latest is None:
            return None
        # `WHERE ($10 IS NULL OR latest.status = $10) AND ($12 IS NULL OR
        # latest.refund_tx = $12)` — the precondition, read from the SAME snapshot the row would be copied
        # from, which is why it is checked on this side of the sleep.
        if not holds:
            return None
        row = latest | {
            "status": status,
            "resolved_at": _coalesce(resolved_at, latest["resolved_at"], now),
            "refund_tx": _coalesce(refund_tx, latest["refund_tx"]),
            "rating_tx": _coalesce(rating_tx, latest["rating_tx"]),
            "note": _coalesce(note, latest["note"]),
            "credited_usdc": _coalesce(credited_usdc, latest["credited_usdc"]),
            "inflight_usdc": _coalesce(inflight_usdc, latest["inflight_usdc"]),
            "updated_at": now,
            # The CASE, not a COALESCE: a confirmation the ledger has already
            # given cannot be undone by a later FALSE.
            "rating_confirmed": (
                True if latest["rating_confirmed"] else _coalesce(rating_confirmed, latest["rating_confirmed"])
            ),
            "opening": False,
        }
        self.disputes.append(row)
        return row

    def acquire(self, *, timeout: float | None = None) -> FakeAcquire:
        """`pool.acquire()`: one connection, as an async context manager.

        Only `append_status` asks for one, and only because its two statements
        have to run on the same connection inside one transaction — the first
        takes a row lock the second is read under.
        """
        self.acquired.append(timeout)
        return FakeAcquire(self)

    async def close(self) -> None:
        self.closed += 1

    @property
    def writes(self) -> list[str]:
        # The lock statement reads one row and locks it. `FOR UPDATE` puts the
        # word in the SQL without making the statement a write, so it is named
        # out rather than matched on.
        return [
            s
            for s in self.statements
            if s != dispute_store._LOCK_DISPUTE_SQL and ("INSERT" in s or "UPDATE" in s or "DELETE" in s)
        ]


class FakeAcquire:
    """What `pool.acquire()` returns: `async with` it for a connection."""

    def __init__(self, pool: FakePool) -> None:
        self._pool = pool

    async def __aenter__(self) -> FakeConnection:
        await asyncio.sleep(0)
        return FakeConnection(self._pool)

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeConnection:
    """One pooled connection: the pool's own statements, plus the two things a
    pool call cannot give — a transaction, and the row locks it holds until
    that transaction ends."""

    def __init__(self, pool: FakePool) -> None:
        self._pool = pool
        self._held: list[asyncio.Lock] = []

    async def execute(self, sql: str, *args: Any, timeout: float | None = None) -> str:
        return await self._pool.execute(sql, *args, timeout=timeout)

    async def fetch(self, sql: str, *args: Any, timeout: float | None = None) -> list[dict[str, Any]]:
        return await self._pool.fetch(sql, *args, timeout=timeout)

    async def fetchrow(self, sql: str, *args: Any, timeout: float | None = None) -> dict[str, Any] | None:
        if sql != dispute_store._LOCK_DISPUTE_SQL:
            return await self._pool.fetchrow(sql, *args, timeout=timeout)
        self._pool.statements.append(sql)
        self._pool.timeouts.append(timeout)
        await asyncio.sleep(0)
        (dispute_id,) = args
        opening = next(
            (row for row in self._pool.disputes if row["opening"] and row["dispute_id"] == dispute_id),
            None,
        )
        # `SELECT ... FOR UPDATE` over no rows locks nothing and returns
        # nothing, which is how the store tells an unknown dispute apart from
        # one whose transition was refused.
        if opening is None:
            return None
        lock = self._pool.row_locks.setdefault(dispute_id, asyncio.Lock())
        # The wait itself. A second appender for this dispute stops here until
        # the first transaction ends, and reads `latest` only afterwards —
        # which is the whole of what the lock buys, and the reason it is a
        # separate statement rather than a FOR UPDATE on the `latest` CTE.
        await lock.acquire()
        self._held.append(lock)
        return {"locked": 1}

    def transaction(self) -> FakeTransaction:
        return FakeTransaction(self)


class FakeTransaction:
    """`conn.transaction()`. A row lock lasts until the transaction ends, and
    that is the half of it that makes the lock a mutex rather than a pause."""

    def __init__(self, conn: FakeConnection) -> None:
        self._conn = conn

    async def __aenter__(self) -> FakeTransaction:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for lock in self._conn._held:
            lock.release()
        self._conn._held.clear()


def _pg(pool: FakePool) -> dispute_store.PostgresDisputeStore:
    return dispute_store.PostgresDisputeStore("postgres://user:pw@example.invalid/db", pool=pool)


# ── the schema, in Postgres ───────────────────────────────────────────────


def test_the_schema_is_created_lazily_and_only_once() -> None:
    """No migration tooling exists in this repo, so the DDL ships with the
    store — but constructing it must not do I/O, and a hot process must not
    re-run the DDL on every settlement."""
    pool = FakePool()
    store = _pg(pool)

    assert pool.statements == []  # construction alone talks to nothing

    async def go() -> None:
        await store.record_settlement(a_settlement())
        await store.open_dispute(a_dispute())
        await store.get_settlement(JOB)

    asyncio.run(go())

    ddl = [s for s in pool.statements if "CREATE TABLE" in s]
    # settlements, dispute events, the refund mutex, escrow v3's holds and
    # the dispute reason stash.
    assert len(ddl) == 5
    assert any("CREATE TABLE IF NOT EXISTS workflow_settlements" in s for s in ddl)
    assert any("CREATE TABLE IF NOT EXISTS dispute_events" in s for s in ddl)
    # On one connection, behind the DDL lock (app/services/pg_schema.py).
    assert pool.statements[:7] == [
        pg_schema.DDL_LOCK_SQL,
        dispute_store._CREATE_SETTLEMENTS_SQL,
        dispute_store._CREATE_DISPUTES_SQL,
        dispute_store._CREATE_REFUND_CLAIMS_SQL,
        dispute_store._CREATE_ESCROW_HOLDS_SQL,
        dispute_store._CREATE_DISPUTE_REASONS_SQL,
        # S2-33's rating columns, after the table they alter.
        dispute_store._ALTER_ESCROW_HOLDS_RATINGS_SQL,
    ]


def test_the_duplicate_rule_is_an_index_and_not_only_a_read() -> None:
    """The constraint itself, asserted on the DDL: two requests racing for one
    step is a thing users do, and only the database can settle it."""
    ddl = dispute_store._CREATE_DISPUTES_SQL

    assert "CREATE UNIQUE INDEX IF NOT EXISTS dispute_events_one_per_step_idx" in ddl
    # PARTIAL — the table is append-only, so a total unique index on the pair
    # would reject every status transition after the opening row.
    assert "ON dispute_events (job_id_hex, step_index) WHERE opening" in ddl


def test_no_sql_in_the_module_mutates_a_dispute_event() -> None:
    """Belt and braces on the constants themselves, so a later edit that adds
    an UPDATE has to delete this test to land. ON CONFLICT DO NOTHING is the one
    conflict clause that leaves the conflicting row alone; DO UPDATE would be an
    UPDATE wearing a hat, and is refused here by name.

    Every `_*_SQL` constant is checked, found by NAME rather than listed one by
    one: a statement added later and forgotten here would be exactly the one
    free to start rewriting the audit trail.

    DELETE is allowed against `refund_claims` and against nothing else. That
    table is a mutex, not a record — it is MEANT to be released, and releasing
    it destroys no evidence — while every row of `dispute_events` is part of
    what a chargeback is answered with."""
    statements = {name: sql for name, sql in vars(dispute_store).items() if name.endswith("_SQL")}

    # The introspection finding nothing would make every assertion below vacuous.
    assert {"_INSERT_DISPUTE_SQL", "_APPEND_STATUS_SQL", "_CLAIM_REFUND_SQL"} <= statements.keys()
    for name, sql in statements.items():
        upper = sql.upper()
        # What is refused is the UPDATE *command*. The bare word proves
        # nothing on its own: `FOR UPDATE` is a row LOCK, which holds a row
        # against concurrent appends and changes none of it, and `updated_at`
        # is a column every transition writes.
        without_lock = upper.replace("FOR UPDATE", "")
        # `escrow_holds` (S2-30) is the one table meant to change: a mirror of
        # chain state the chain serializes, moved by compare-and-set. Its
        # UPDATE is allowed against that table and nothing else.
        without_lock = without_lock.replace("UPDATE ESCROW_HOLDS SET", "")
        assert "UPDATE " not in without_lock, name
        assert "UPDATE\n" not in without_lock, name
        assert "DO UPDATE" not in upper, name
        for after_delete in upper.split("DELETE ")[1:]:
            assert after_delete.startswith("FROM REFUND_CLAIMS"), name


def test_every_statement_that_writes_an_event_names_the_same_columns() -> None:
    """Four statements INSERT into dispute_events — opening a dispute, a status
    transition, and the two refund-mutex transitions — and each spells the
    column list out in full.

    The fake pool below maps this module's INSERT parameters onto those names
    POSITIONALLY, exactly as Postgres does. A column added to one statement and
    forgotten in another would store every value after it under the wrong name,
    which is the kind of drift that reads correctly and pays the wrong amount."""
    inserts = [
        sql
        for name, sql in vars(dispute_store).items()
        if name.endswith("_SQL") and "INSERT INTO dispute_events" in sql
    ]

    assert len(inserts) == 4  # opening, transition, claim, release
    for sql in inserts:
        named = sql.split("INSERT INTO dispute_events (", 1)[1].split(")", 1)[0]
        assert tuple(column.strip() for column in named.split(",")) == _DISPUTE_COLUMNS + ("opening",)


def test_nothing_is_dated_by_the_database() -> None:
    """Every timestamp is epoch seconds from this process's clock. A now() in
    the SQL would date a record in whatever timezone the database runs in, and
    the window a buyer was promised would stop matching the window stored."""
    sql = " ".join(
        (
            dispute_store._CREATE_SETTLEMENTS_SQL,
            dispute_store._CREATE_DISPUTES_SQL,
            dispute_store._INSERT_SETTLEMENT_SQL,
            dispute_store._INSERT_DISPUTE_SQL,
            dispute_store._APPEND_STATUS_SQL,
        )
    ).upper()

    assert "NOW()" not in sql
    assert "CURRENT_TIMESTAMP" not in sql


# ── settlements, in Postgres ──────────────────────────────────────────────
#
# From here to "the pool", every test runs the store's real statements against
# a real Postgres (conftest `pg_dsn`): the behaviour asserted is the SQL's, and
# the rows inspected are the table's. These used to run against FakePool, which
# answers with its own Python model of the SQL — so they checked the model, and
# a mutated statement still passed them.


def test_a_settlement_round_trips_through_the_json_column(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """The step breakdown is stored as one JSON value, so the encode/decode pair
    is the only thing standing between a settled price and the credit computed
    from it a day later."""

    async def go() -> tuple[SettlementRecord | None, list[dict[str, Any]]]:
        await pg.record_settlement(a_settlement())
        return await pg.get_settlement(JOB), await fetch(
            pg_dsn, "SELECT jsonb_typeof(steps) AS t FROM workflow_settlements"
        )

    stored, kinds = run(pg, go())

    assert stored == a_settlement()
    assert stored is not None
    assert stored.steps == STEPS
    # It really went through JSON: the column holds a JSON array, not text.
    assert kinds == [{"t": "array"}]


def test_a_settlement_is_also_read_back_by_task(pg: PostgresDisputeStore) -> None:
    async def go() -> SettlementRecord | None:
        await pg.record_settlement(a_settlement())
        return await pg.get_settlement_by_task(TASK)

    stored = run(pg, go())

    assert stored is not None
    assert stored.job_id_hex == JOB
    assert stored.window_closes_at == 1_700_086_400.0


def test_settling_twice_appends_a_row_and_the_newest_one_wins(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """Append-only, on the money path: the second settlement must not fail on a
    unique key, and the first must stay on the audit trail."""

    async def go() -> tuple[SettlementRecord | None, SettlementRecord | None, list[dict[str, Any]]]:
        await pg.record_settlement(a_settlement())
        await pg.record_settlement(a_settlement(job_id_hex=OTHER_JOB, window_closes_at=1_700_172_800.0))
        await pg.record_settlement(a_settlement(window_closes_at=1_700_259_200.0))
        return await pg.get_settlement_by_task(TASK), await pg.get_settlement(JOB), await settlements(pg_dsn)

    by_task, by_job, rows = run(pg, go())

    # The newest row by `id`, for both keys — not the first one written.
    assert by_task is not None
    assert by_task.job_id_hex == JOB
    assert by_task.window_closes_at == 1_700_259_200.0
    assert by_job == by_task
    assert len(rows) == 3


def test_an_unsettled_job_or_task_reads_as_none_in_postgres(pg: PostgresDisputeStore) -> None:
    async def go() -> tuple[SettlementRecord | None, SettlementRecord | None]:
        return await pg.get_settlement(OTHER_JOB), await pg.get_settlement_by_task("task_never")

    assert run(pg, go()) == (None, None)


# ── disputes, in Postgres ─────────────────────────────────────────────────


def test_an_opened_dispute_is_read_back_by_id_and_by_step(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """Round-tripped exactly as given, save the one field the store assigns:
    opening is the dispute's first change of state, so `updated_at` is the
    moment it was opened (story 4.06)."""

    async def go() -> tuple[DisputeRecord, DisputeRecord | None, DisputeRecord | None, list[dict[str, Any]]]:
        opened = await pg.open_dispute(a_dispute())
        return opened, await pg.get_dispute(opened.id), await pg.find_dispute(JOB, 0), await events(pg_dsn)

    opened, by_id, by_step, rows = run(pg, go())

    assert by_id == opened == a_dispute(updated_at=a_dispute().opened_at)
    assert by_step == opened
    assert len(rows) == 1
    assert rows[0]["opening"] is True


def test_an_unknown_dispute_reads_as_none_in_postgres(pg: PostgresDisputeStore) -> None:
    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None]:
        return await pg.get_dispute("dsp_never"), await pg.find_dispute(JOB, 9)

    assert run(pg, go()) == (None, None)


def test_a_duplicate_dispute_is_refused_by_the_index_and_answered_with_the_first(
    pg: PostgresDisputeStore, pg_dsn: str
) -> None:
    """The second insert conflicts with dispute_events_one_per_step_idx and does
    nothing, so the loser writes NO row — and the caller gets the dispute that
    already exists rather than a failure it cannot explain to the buyer."""

    async def go() -> tuple[DisputeRecord, Any, DisputeRecord | None, list[dict[str, Any]]]:
        first = await pg.open_dispute(a_dispute())
        try:
            await pg.open_dispute(a_dispute(id="dsp_0002", reason="a second try"))
        except DuplicateDisputeError as exc:
            refused: Any = exc
        else:
            refused = None
        return first, refused, await pg.get_dispute("dsp_0002"), await events(pg_dsn)

    first, refused, second, rows = run(pg, go())

    assert isinstance(refused, DuplicateDisputeError)
    assert refused.existing == first
    assert second is None
    assert len(rows) == 1


def test_a_different_step_or_job_is_not_refused_in_postgres(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """The index is on the PAIR — scoping it to the job alone would let one bad
    step block every other dispute of the same workflow."""

    async def go() -> list[dict[str, Any]]:
        await pg.open_dispute(a_dispute())
        await pg.open_dispute(a_dispute(id="dsp_0002", step_index=1))
        await pg.open_dispute(a_dispute(id="dsp_0003", job_id_hex=OTHER_JOB))
        return await events(pg_dsn)

    assert [row["dispute_id"] for row in run(pg, go())] == ["dsp_0001", "dsp_0002", "dsp_0003"]


def test_a_task_s_disputes_are_listed_oldest_first_and_nobody_else_s(pg: PostgresDisputeStore) -> None:
    async def go() -> tuple[tuple[DisputeRecord, ...], tuple[DisputeRecord, ...]]:
        await pg.open_dispute(a_dispute(id="dsp_0002", step_index=1, opened_at=1_700_000_200.0))
        await pg.open_dispute(a_dispute())
        await pg.open_dispute(a_dispute(id="dsp_0003", task_id="task_beta", job_id_hex=OTHER_JOB))
        # A transition on the older one: the list shows each dispute's CURRENT
        # state, once, not a row per event.
        await pg.append_status("dsp_0001", "upheld")
        return await pg.list_disputes_for_task(TASK), await pg.list_disputes_for_task("task_never")

    listed, nobody = run(pg, go())

    # Sorted by the moment each was opened, not by the order the rows landed.
    assert [(d.id, d.status) for d in listed] == [("dsp_0001", "upheld"), ("dsp_0002", "open")]
    assert nobody == ()


def test_two_concurrent_disputes_of_one_step_produce_one_dispute(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """The race the index exists for, run as a race: both inserts are in flight
    on two connections at once. A guard that lived in Python would open two
    disputes here and credit the buyer twice; the guard that lives in the index
    lets exactly one row land and tells the other request which dispute already
    owns the step. (Ten at once is in test_dispute_store_postgres.py.)"""

    async def go() -> tuple[list[Any], DisputeRecord | None, list[dict[str, Any]]]:
        results = await asyncio.gather(
            pg.open_dispute(a_dispute(id="dsp_first", reason="the first reason")),
            pg.open_dispute(a_dispute(id="dsp_second", reason="the second reason")),
            return_exceptions=True,
        )
        return list(results), await pg.find_dispute(JOB, 0), await events(pg_dsn)

    results, found, rows = run(pg, go())

    opened = [r for r in results if isinstance(r, DisputeRecord)]
    refused = [r for r in results if isinstance(r, DuplicateDisputeError)]
    assert len(opened) == 1
    assert len(refused) == 1
    # One row written, and it is the winner's — not a row per request, and not
    # a row whose reason belongs to the request that lost.
    assert [row["dispute_id"] for row in rows] == [opened[0].id]
    assert refused[0].existing == opened[0]
    assert found == opened[0]


# ── status transitions, in Postgres ───────────────────────────────────────


def test_a_transition_appends_a_row_and_leaves_the_opening_one_alone(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """The append-only rule at its most tempting breaking point: the obvious
    implementation of "mark this credited" is an UPDATE, and that would erase
    the evidence of what the dispute said when it was opened."""

    async def go() -> tuple[DisputeRecord | None, list[dict[str, Any]]]:
        opened = await pg.open_dispute(a_dispute())
        credited = await pg.append_status(opened.id, "credited", refund_tx="tx_refund")
        return credited, await events(pg_dsn)

    credited, rows = run(pg, go())

    assert credited is not None
    assert credited.status == "credited"
    assert credited.refund_tx == "tx_refund"
    assert len(rows) == 2
    # The opening row still says exactly what it always said.
    assert rows[0]["status"] == "open"
    assert rows[0]["refund_tx"] is None
    assert rows[0]["opening"] is True
    # And the new row is NOT an opening, or it would collide with its own
    # dispute in the partial unique index.
    assert rows[1]["opening"] is False


def test_the_current_state_is_the_newest_row(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """Every read answers with the latest event, so a resolved dispute never
    reads as open again — and the immutable half of the record is carried
    forward by the SQL rather than restated by the caller."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None, tuple[DisputeRecord, ...], list[str]]:
        opened = await pg.open_dispute(a_dispute())
        await pg.append_status(opened.id, "upheld")
        await pg.append_status(opened.id, "credited", refund_tx="tx_refund")
        await pg.append_status(opened.id, "credited", rating_tx="tx_rating")
        return (
            await pg.get_dispute(opened.id),
            await pg.find_dispute(JOB, 0),
            await pg.list_disputes_for_task(TASK),
            await statuses(pg_dsn, opened.id),
        )

    by_id, by_step, listed, trail = run(pg, go())

    assert by_id is not None
    assert by_id.status == "credited"
    assert by_id.refund_tx == "tx_refund"  # not erased by the transition after it
    assert by_id.rating_tx == "tx_rating"
    assert by_id.reason == "the summary was empty"
    assert by_id.charged_usdc == 1.5
    assert by_step == by_id
    # Four rows, one dispute: the list collapses a history to current states.
    assert trail == ["open", "upheld", "credited", "credited"]
    assert listed == (by_id,)


def test_the_moment_a_dispute_resolved_is_stamped_once_and_never_moved(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """From this process's clock, on the transition that first resolved it. A
    later event re-dating it would rewrite when the buyer was made whole."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None, list[dict[str, Any]]]:
        opened = await pg.open_dispute(a_dispute())
        return (
            await pg.append_status(opened.id, "upheld"),
            await pg.append_status(opened.id, "credited", refund_tx="tx_refund"),
            await events(pg_dsn),
        )

    before = time.time()
    upheld, credited, rows = run(pg, go())
    after = time.time()

    assert upheld is not None
    assert upheld.resolved_at is not None
    assert before <= upheld.resolved_at <= after
    assert credited is not None
    assert credited.resolved_at == upheld.resolved_at
    assert rows[-1]["resolved_at"] == upheld.resolved_at


def test_a_caller_may_supply_the_moment_it_resolved(pg: PostgresDisputeStore) -> None:
    async def go() -> DisputeRecord | None:
        opened = await pg.open_dispute(a_dispute())
        return await pg.append_status(opened.id, "rejected", resolved_at=1_700_009_999.0)

    rejected = run(pg, go())

    assert rejected is not None
    assert rejected.resolved_at == 1_700_009_999.0


def test_an_adjudicators_note_is_appended_and_read_back_in_postgres(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """The column, end to end: written by the transition that names it, carried
    forward by the one that does not, and never written onto the opening row
    the buyer's complaint lives on."""

    async def go() -> tuple[DisputeRecord | None, DisputeRecord | None, list[dict[str, Any]]]:
        opened = await pg.open_dispute(a_dispute())
        rejected = await pg.append_status(opened.id, "rejected", note=NOTE)
        await pg.append_status(opened.id, "rejected", rating_tx="tx_rating")
        return rejected, await pg.get_dispute(opened.id), await events(pg_dsn)

    rejected, stored, rows = run(pg, go())

    assert rejected is not None
    assert rejected.note == NOTE
    assert stored is not None
    assert stored.note == NOTE
    assert stored.rating_tx == "tx_rating"
    assert [row["note"] for row in rows] == [None, NOTE, NOTE]


def test_the_note_column_is_added_to_a_table_that_already_exists() -> None:
    """`dispute_events` predates the note — 4.02 created it — and CREATE TABLE
    IF NOT EXISTS does nothing whatever to a table that is already there. This
    ALTER is the whole of the deploy for this column, since the repo has no
    migration tool, and without it the first INSERT naming `note` would fail
    every dispute write on a service that had already run once. The migration
    itself is run against a 4.02 table in test_dispute_store_postgres.py."""
    ddl = dispute_store._CREATE_DISPUTES_SQL

    assert "ALTER TABLE dispute_events ADD COLUMN IF NOT EXISTS note TEXT" in ddl
    # And in the CREATE as well, so a fresh database gets it without the ALTER.
    assert any(line.strip().startswith("note ") for line in ddl.splitlines())


def test_a_transition_on_an_unknown_dispute_is_a_key_error_in_postgres(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """`INSERT ... SELECT FROM latest` writes nothing when there is no history,
    so the store says so instead of inventing a dispute out of an id."""
    transition = pg.append_status("dsp_never", "upheld")
    with pytest.raises(KeyError):
        run(pg, transition)

    assert asyncio.run(events(pg_dsn)) == []


def test_the_precondition_is_a_clause_of_the_writing_statement() -> None:
    """Asserted on the SQL itself, because a precondition checked in Python
    before the INSERT is not a precondition at all: the dispute can move
    between the read and the write, which is the whole bug. It has to be the
    same statement that does the writing."""
    sql = dispute_store._APPEND_STATUS_SQL

    assert "WHERE ($10::text IS NULL OR latest.status = $10::text)" in sql
    # The reconcile sweep's hash precondition is part of the same clause.
    assert "AND ($12::text IS NULL OR latest.refund_tx = $12::text)" in sql
    # And it gates the INSERT's own SELECT — not the `latest` CTE, which every
    # column of the new row is copied from.
    assert sql.index("FROM latest\nWHERE ($10::text") > sql.index("INSERT INTO dispute_events")


def test_a_stale_transition_writes_no_row_in_postgres(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """The append-only trail is the evidence a chargeback is answered with, so
    a refused transition must leave no trace in it — not a row recording a
    verdict the store declined to accept."""

    async def go() -> tuple[DisputeRecord | None, list[str]]:
        opened = await pg.open_dispute(a_dispute())
        await pg.append_status(opened.id, "rejected", note=NOTE)
        refused = await pg.append_status(opened.id, "upheld", expected_status="open")
        return refused, await statuses(pg_dsn, opened.id)

    refused, trail = run(pg, go())

    assert refused is None
    assert trail == ["open", "rejected"]


def test_a_refused_transition_is_told_apart_from_an_unknown_dispute(pg: PostgresDisputeStore) -> None:
    """RETURNING is empty for both, so the store's lock statement — which finds
    the opening row or does not — is what says which."""

    async def go() -> DisputeRecord | None:
        opened = await pg.open_dispute(a_dispute())
        await pg.append_status(opened.id, "upheld")
        return await pg.append_status(opened.id, "credited", expected_status="open")

    assert run(pg, go()) is None

    transition = pg.append_status("dsp_never", "credited", expected_status="open")
    with pytest.raises(KeyError):
        run(pg, transition)


# ── two transitions at once ───────────────────────────────────────────────


@pytest.mark.parametrize("round_", range(5))
def test_two_concurrent_transitions_do_not_lose_each_other_s_facts(pg: PostgresDisputeStore, round_: int) -> None:
    """The lost update, on the module's own example: a credit and a rating
    landing together, on two connections at once.

    Both statements read the dispute's newest row, and each writes a row
    COALESCEd against what it read. At READ COMMITTED, without a lock, they can
    read the SAME row, and the one that commits second carries forward a record
    that never knew about the first. The buyer's receipt then shows a rating and
    no refund hash, for a refund that was paid.

    What closes it is the row lock, which makes the second append read `latest`
    only after the first has written it. A race is not a proof, so it runs a few
    rounds here; test_dispute_store_postgres.py holds the lock from a second
    transaction to make the same point deterministically."""

    async def go() -> DisputeRecord | None:
        opened = await pg.open_dispute(a_dispute())
        await pg.append_status(opened.id, "upheld")
        await pg.claim_refund(opened.id)
        await asyncio.gather(
            pg.append_status(opened.id, "credited", refund_tx="tx_paid", credited_usdc=1.5),
            pg.append_status(opened.id, "credited", rating_tx="tx_rating", rating_confirmed=True),
        )
        return await pg.get_dispute(opened.id)

    final = run(pg, go())

    assert final is not None
    # Every fact either transition recorded is still on the record.
    assert final.refund_tx == "tx_paid"
    assert final.credited_usdc == 1.5
    assert final.rating_tx == "tx_rating"
    assert final.rating_confirmed is True


def test_two_concurrent_adjudications_produce_exactly_one_verdict(pg: PostgresDisputeStore, pg_dsn: str) -> None:
    """Two adjudicators, one dispute, both deciding from the same `open` read,
    on two connections at once.

    The precondition can only refuse the second if the second READS what the
    first wrote, and at READ COMMITTED a statement that started first never
    will. The lock is what orders them: the loser wakes, reads the verdict
    already recorded, and declines to write over it."""

    async def go() -> tuple[list[DisputeRecord | None], list[str]]:
        opened = await pg.open_dispute(a_dispute())
        results = await asyncio.gather(
            pg.append_status(opened.id, "upheld", expected_status="open"),
            pg.append_status(opened.id, "rejected", note=NOTE, expected_status="open"),
        )
        return list(results), await statuses(pg_dsn, opened.id)

    results, trail = run(pg, go())
    written = [record for record in results if record is not None]

    assert len(written) == 1
    # One verdict on the trail, beside the opening row — not two.
    assert trail == ["open", written[0].status]


# ── the pool ──────────────────────────────────────────────────────────────


def test_close_closes_the_pool_once_and_is_safe_twice() -> None:
    """Lifespan shutdown calls close unconditionally, and a close racing a
    request must not hand out the pool it is tearing down."""
    pool = FakePool()
    store = _pg(pool)

    async def go() -> None:
        await store.record_settlement(a_settlement())
        await store.close()
        await store.close()

    asyncio.run(go())

    assert pool.closed == 1
    assert store._pool is None


def test_a_shutdown_racing_the_first_call_closes_the_pool_that_call_dialled() -> None:
    """Shutdown arrives while the first request is still dialling Postgres.

    `close()` used to run straight through: it found `self._pool` still empty,
    closed nothing, and the dial it did not wait for assigned a live pool
    afterwards — up to five sockets held open by a store nobody will call
    again, on a process that is trying to exit. Taking the creation lock is
    what makes the pool that was dialled the pool that is closed, and the
    caller still gets a pool rather than the None it would otherwise have to
    call a statement on."""
    store = dispute_store.PostgresDisputeStore("postgres://user:pw@example.invalid/db")
    dialled: list[FakePool] = []

    async def slow_create() -> FakePool:
        # The dial, mid-flight when the shutdown lands.
        await asyncio.sleep(0.01)
        pool = FakePool()
        dialled.append(pool)
        return pool

    store._create_pool = slow_create  # type: ignore[method-assign]

    async def go() -> Any:
        first = asyncio.create_task(store._ready_pool())
        await asyncio.sleep(0)
        await store.close()
        return await first

    got = asyncio.run(go())

    assert len(dialled) == 1
    assert dialled[0].closed == 1
    assert got is dialled[0]
    assert store._pool is None


def test_the_pool_is_opened_with_min_size_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """A free Render instance idles and its sockets die with it — a pool that
    insists on a live connection wakes up holding a dead one and hands it to the
    first buyer opening a dispute."""
    captured: dict[str, Any] = {}

    async def fake_create_pool(**kwargs: Any) -> FakePool:
        captured.update(kwargs)
        return FakePool()

    class FakeAsyncpg:
        create_pool = staticmethod(fake_create_pool)

    monkeypatch.setattr(dispute_store, "_import_asyncpg", lambda: FakeAsyncpg)
    store = dispute_store.PostgresDisputeStore("postgres://user:pw@example.invalid/db")

    asyncio.run(store.get_dispute("dsp_never"))

    assert captured["min_size"] == 0
    assert captured["max_size"] == dispute_store._POOL_MAX_SIZE
    assert captured["dsn"] == "postgres://user:pw@example.invalid/db"


def test_the_pool_is_opened_with_a_connect_and_a_command_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without these two, an unreachable database stops the service rather
    than failing its requests. asyncpg bounds a connect at 60 seconds, which
    is a hang as far as an HTTP request goes, and a COMMAND at nothing at
    all — a statement that never returns holds its connection for as long as
    the socket lives, and five of those is the whole pool."""
    captured: dict[str, Any] = {}

    async def fake_create_pool(**kwargs: Any) -> FakePool:
        captured.update(kwargs)
        return FakePool()

    class FakeAsyncpg:
        create_pool = staticmethod(fake_create_pool)

    monkeypatch.setattr(dispute_store, "_import_asyncpg", lambda: FakeAsyncpg)
    store = dispute_store.PostgresDisputeStore("postgres://user:pw@example.invalid/db")

    asyncio.run(store.get_dispute("dsp_never"))

    assert captured["timeout"] == dispute_store._POOL_CONNECT_TIMEOUT
    assert captured["command_timeout"] == dispute_store._POOL_COMMAND_TIMEOUT


def test_every_statement_and_every_acquire_names_its_own_bound() -> None:
    """The pool default is not enough on its own, because `acquire()` does not
    take one: a call that waits for a free connection waits forever unless it
    says otherwise. Every path here is walked, and the one that asks for a
    connection of its own is checked separately — a bound added to the pool
    and forgotten at a call site is the call that hangs."""
    pool = FakePool()
    store = _pg(pool)

    async def go() -> None:
        await store.record_settlement(a_settlement())
        await store.get_settlement(JOB)
        await store.get_settlement_by_task(TASK)
        opened = await store.open_dispute(a_dispute())
        await store.get_dispute(opened.id)
        await store.find_dispute(JOB, 0)
        await store.list_disputes_for_task(TASK)
        await store.append_status(opened.id, "upheld")
        await store.claim_refund(opened.id)
        await store.list_refund_claims()
        await store.release_refund_claim(opened.id)

    asyncio.run(go())

    # Every statement the store sent, the DDL included, named a bound.
    assert pool.statements
    assert None not in pool.timeouts
    assert len(pool.timeouts) == len(pool.statements)
    # And the two calls that take a connection of their own — the DDL and
    # append_status — bounded the wait for it: longer than a command, so a
    # waiter is never cut off before the holder it is waiting for has been.
    assert pool.acquired == [dispute_store._POOL_ACQUIRE_TIMEOUT] * 2
    assert dispute_store._POOL_ACQUIRE_TIMEOUT > dispute_store._POOL_COMMAND_TIMEOUT


def test_a_missing_driver_names_the_fix() -> None:
    """asyncpg is imported at first use, not at module scope, so this suite —
    and any checkout without the driver — imports and collects cleanly."""
    try:
        import asyncpg  # noqa: F401
    except ModuleNotFoundError:
        pass
    else:
        pytest.skip("asyncpg is installed, so the missing-driver path cannot be reached")

    with pytest.raises(RuntimeError) as excinfo:
        dispute_store._import_asyncpg()

    message = str(excinfo.value)
    assert "asyncpg" in message
    assert "DATABASE_URL" in message


# ── get_dispute_store / close_dispute_store ───────────────────────────────

DSN = "postgres://user:sup3rsecret@db.example.invalid/orizon"


@pytest.fixture(autouse=True)
def reset_singleton() -> Any:
    """The resolver is a module-level singleton; no test may inherit another's."""
    dispute_store._store = None
    yield
    dispute_store._store = None


def test_an_empty_database_url_selects_the_in_memory_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default, and what the hermetic suite and local dev run on."""
    monkeypatch.setattr(dispute_store.settings, "database_url", "")

    assert isinstance(dispute_store.get_dispute_store(), InMemoryDisputeStore)


def test_a_database_url_selects_postgres_without_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolving must not do I/O: a database that is briefly unreachable at boot
    has to cost a failed request, not a failed deploy."""
    monkeypatch.setattr(dispute_store.settings, "database_url", DSN)

    store = dispute_store.get_dispute_store()

    assert isinstance(store, dispute_store.PostgresDisputeStore)
    assert store._pool is None  # nothing dialled yet


def test_the_store_is_resolved_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispute_store.settings, "database_url", "")

    assert dispute_store.get_dispute_store() is dispute_store.get_dispute_store()


def test_the_resolver_is_not_lru_cached() -> None:
    """The obvious tidy-up, and wrong in a way that is invisible until
    production: a cached resolver would pin whichever store the first import
    resolved and silently ignore a DATABASE_URL set later, writing dispute
    windows to memory while reporting success."""
    assert not hasattr(dispute_store.get_dispute_store, "cache_clear")
    assert not hasattr(dispute_store.get_dispute_store, "cache_info")


def test_a_database_url_that_arrives_later_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    """The behavioural half of the test above."""
    monkeypatch.setattr(dispute_store.settings, "database_url", "")
    assert isinstance(dispute_store.get_dispute_store(), InMemoryDisputeStore)

    monkeypatch.setattr(dispute_store.settings, "database_url", DSN)
    asyncio.run(dispute_store.close_dispute_store())

    assert isinstance(dispute_store.get_dispute_store(), dispute_store.PostgresDisputeStore)


def test_close_releases_the_store_and_clears_the_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispute_store.settings, "database_url", "")
    first = dispute_store.get_dispute_store()
    asyncio.run(first.record_settlement(a_settlement()))

    asyncio.run(dispute_store.close_dispute_store())
    second = dispute_store.get_dispute_store()

    assert second is not first
    assert asyncio.run(second.get_settlement(JOB)) is None


def test_close_is_a_no_op_when_nothing_was_ever_resolved() -> None:
    """Lifespan shutdown calls this unconditionally, including on a process that
    never settled a workflow."""
    asyncio.run(dispute_store.close_dispute_store())

    assert dispute_store._store is None


def test_the_choice_is_logged_but_the_dsn_never_is(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A DSN carries the database password; the log says which store was chosen
    and nothing else."""
    monkeypatch.setattr(dispute_store.settings, "database_url", DSN)

    with caplog.at_level(logging.INFO, logger=STORE_LOGGER):
        dispute_store.get_dispute_store()

    lines = _messages(caplog)
    assert any("postgres" in m and "survive a restart" in m for m in lines)
    assert not any("sup3rsecret" in m or DSN in m for m in lines)


def test_the_in_memory_default_announces_that_it_loses_disputes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A dispute surviving a restart is false on this path, so a deployment
    running it must be able to find that out from its own startup log rather
    than from a buyer's complaint that vanished."""
    monkeypatch.setattr(dispute_store.settings, "database_url", "")

    with caplog.at_level(logging.INFO, logger=STORE_LOGGER):
        dispute_store.get_dispute_store()

    assert any("in-memory" in m and "LOST on restart" in m for m in _messages(caplog))


def test_choosing_the_in_memory_store_is_a_warning_that_records_are_not_kept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Records of money that moved are not kept on this path, so choosing it is
    not routine news: it is a WARNING, and it says both ways a record goes —
    a restart, and the cap."""
    monkeypatch.setattr(dispute_store.settings, "database_url", "")

    with caplog.at_level(logging.WARNING, logger=STORE_LOGGER):
        dispute_store.get_dispute_store()

    (chosen,) = [r for r in caplog.records if r.name == STORE_LOGGER and "in-memory" in r.getMessage()]
    assert chosen.levelno == logging.WARNING
    message = chosen.getMessage()
    assert "dispute and settlement records are held in memory only" in message
    assert "LOST on restart" in message
    assert f"cap of {dispute_store._MAX_IN_MEMORY}" in message
