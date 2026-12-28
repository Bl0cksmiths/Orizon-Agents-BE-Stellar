"""Each v3 receipt step's ratings (S2-33): the automatic one, the buyer's, and `rateable`.

`rateable` is what `POST /api/stellar/build/rate` would build for the hold's
payer: buyer ratings on, ledger v3 set, not the owner's own wallet, not under
dispute, something charged, not rated by the buyer already. A pre-v3 step
carries `rating: null`.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from app.config import settings
from app.routers.disputes import SettlementView
from app.services import dispute_store
from app.services.dispute_store import HoldRating
from tests.test_dispute_receipt_v3 import ESCROW, OWNER, TASK, hold, settlement

LEDGER_V3 = "C" + "L" * 55


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    dispute_store._store = None
    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "buyer_rating_enabled", True)
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    yield
    dispute_store._store = None


def _rating(row, rated: HoldRating | None = None) -> dict | None:
    ratings = {} if rated is None else {(row.escrow, row.hold_id_hex): rated}
    view = SettlementView.of(settlement(), holds=[row], ratings=ratings)
    got = view.steps[0].rating
    return None if got is None else got.model_dump()


def test_step_rating_fields() -> None:
    row = hold(0, "released")
    rated = HoldRating(
        ESCROW, row.hold_id_hex, auto_rating=82, auto_rating_tx="aa" * 32, buyer_rating=80, buyer_rating_tx="bb" * 32
    )
    assert _rating(row, rated) == {
        "auto": {"rating": 82, "tx": "aa" * 32},
        "buyer": {"rating": 80, "tx": "bb" * 32},
        "rateable": False,
    }


@pytest.mark.parametrize("state", ["held", "released"])
def test_a_paid_undisputed_unrated_hold_is_rateable(state) -> None:
    assert _rating(hold(0, state)) == {"auto": None, "buyer": None, "rateable": True}


def test_an_auto_rating_leaves_it_rateable() -> None:
    row = hold(0, "released")
    rated = HoldRating(ESCROW, row.hold_id_hex, auto_rating=95, auto_rating_tx="aa" * 32)
    assert _rating(row, rated)["rateable"] is True


def test_a_rating_error_alone_shows_no_mark() -> None:
    row = hold(0, "released")
    rated = HoldRating(ESCROW, row.hold_id_hex, rating_error="rpc", auto_rating_tx="dd" * 32)
    assert _rating(row, rated) == {"auto": None, "buyer": None, "rateable": True}


@pytest.mark.parametrize(
    ("row", "setting"),
    [
        (hold(0, "disputed"), None),
        (hold(0, "resolved", refund_bps=10_000, refund_stroops=1_200_000, paid_stroops=0), None),
        (hold(0, "released"), ("buyer_rating_enabled", False)),
        (hold(0, "released"), ("reputation_ledger_v3", "")),
        (hold(0, "released"), ("reputation_enabled", False)),
    ],
)
def test_not_rateable(monkeypatch, row, setting) -> None:
    if setting is not None:
        monkeypatch.setattr(settings, *setting)
    assert _rating(row)["rateable"] is False


def test_the_owners_own_wallet_is_not_offered_a_rating() -> None:
    assert _rating(replace(hold(0, "released"), payer=OWNER))["rateable"] is False


def test_a_partly_refunded_hold_is_rateable() -> None:
    row = hold(0, "resolved", refund_bps=5_000, refund_stroops=600_000, paid_stroops=600_000)
    assert _rating(row)["rateable"] is True


def test_v2_steps_carry_no_rating() -> None:
    view = SettlementView.of(settlement(v3=False))
    assert [s.rating for s in view.steps] == [None, None]


def test_the_listing_route_reads_the_ratings(client) -> None:
    store = dispute_store.get_dispute_store()
    row = hold(0, "released", release_tx="bb" * 32)

    async def seed() -> None:
        await store.record_settlement(settlement())
        await store.record_holds([row])
        await store.set_hold_rating(ESCROW, row.hold_id_hex, kind="auto", rating=82, tx="aa" * 32)

    asyncio.run(seed())
    steps = client.get(f"/api/tasks/{TASK}/disputes").json()["settlement"]["steps"]
    assert steps[0]["rating"] == {"auto": {"rating": 82, "tx": "aa" * 32}, "buyer": None, "rateable": True}
    assert steps[1]["rating"] is None
