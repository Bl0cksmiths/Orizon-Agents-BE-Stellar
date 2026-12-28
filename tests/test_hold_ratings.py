"""Each hold's ledger v3 ratings on `escrow_holds`, on both stores (S2-33).

The seven additive columns mirror what landed on ReputationLedger v3 for one
hold: the automatic rating, the buyer's, a recorded dispute and the last
automatic failure. Every check runs on the in-memory store and, where a
Postgres is available, on the real SQL.
"""

from __future__ import annotations

import pytest

from app.services import dispute_store
from app.services.dispute_store import HoldRating, InMemoryDisputeStore
from tests.test_dispute_store_v3 import USDC, XLM, a_hold, on_memory, on_postgres


async def _round_trip(store: dispute_store.DisputeStore) -> None:
    rows = [a_hold(0), a_hold(1)]
    await store.record_holds(rows)
    first, second = ((XLM, r.hold_id_hex) for r in rows)
    unknown = (USDC, rows[0].hold_id_hex)
    assert await store.hold_ratings([]) == {}
    assert await store.hold_ratings([first, unknown]) == {first: HoldRating(*first)}

    await store.set_rating_error(*first, "rpc", tx="ee" * 32)
    await store.set_hold_rating(*first, kind="auto", rating=82, tx="aa" * 32)
    await store.set_rating_error(*first, "NotAllowed")  # a landed rating is not overwritten by a failure
    await store.set_hold_rating(*first, kind="buyer", rating=80, tx="bb" * 32, at=1_800_000_100.0)
    await store.set_dispute_recorded(*first, "cc" * 32)
    await store.set_rating_error(*second, "NotAllowed")
    await store.set_hold_rating(*unknown, kind="auto", rating=50, tx="dd" * 32)  # unknown: a no-op

    got = await store.hold_ratings([first, second, unknown])
    assert got == {
        first: HoldRating(*first, 82, "aa" * 32, 80, "bb" * 32, 1_800_000_100.0, "cc" * 32, None),
        second: HoldRating(*second, rating_error="NotAllowed"),
    }


def test_hold_rating_columns_round_trip_in_memory() -> None:
    on_memory(_round_trip)


@pytest.mark.postgres
def test_hold_rating_columns_round_trip_on_postgres(pg_dsn: str) -> None:
    on_postgres(_round_trip, pg_dsn)


@pytest.mark.parametrize("rating", [-1, 101, True])
def test_a_rating_off_the_scale_is_refused(rating: object) -> None:
    async def check(store: dispute_store.DisputeStore) -> None:
        await store.record_holds([a_hold(0)])
        with pytest.raises(ValueError, match="0 to 100"):
            await store.set_hold_rating(XLM, a_hold(0).hold_id_hex, kind="auto", rating=rating, tx="aa" * 32)  # type: ignore[arg-type]

    on_memory(check)


def test_ratings_leave_with_their_hold_in_memory() -> None:
    async def check(store: InMemoryDisputeStore) -> None:
        hold = a_hold(0, state="released")
        await store.record_holds([hold, a_hold(1)])
        await store.set_hold_rating(XLM, hold.hold_id_hex, kind="auto", rating=70, tx="aa" * 32)
        store._drop_job(hold.job_id_hex, "job")
        await store.set_hold_rating(XLM, a_hold(1).hold_id_hex, kind="auto", rating=70, tx="aa" * 32)
        assert list(store._hold_ratings) == [(XLM, a_hold(1).hold_id_hex)]

    on_memory(check)  # type: ignore[arg-type]


def test_the_alter_statements_are_additive_and_idempotent() -> None:
    sql = dispute_store._ALTER_ESCROW_HOLDS_RATINGS_SQL
    statements = [line for line in sql.strip().splitlines() if line]
    assert len(statements) == 7
    assert all(line.startswith("ALTER TABLE escrow_holds ADD COLUMN IF NOT EXISTS ") for line in statements)
