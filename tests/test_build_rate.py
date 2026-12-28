"""The buyer's signed rating: the build refusals and the route (S2-33, OD-E12).

The service refuses whatever the ledger would refuse, or OD-E12 rules out,
before the wallet is asked to sign; the route renders the service's answer.
The store is the in-memory one and the XDR build is a fake.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from app.config import settings
from app.services import rating_v3
from app.services.dispute_store import InMemoryDisputeStore
from tests.test_dispute_store_v3 import OWNER, PAYER, XLM, a_hold

LEDGER_V3 = "C" + "L" * 55
HOLD = a_hold(0).hold_id_hex


@pytest.fixture
def store(monkeypatch) -> InMemoryDisputeStore:
    store = InMemoryDisputeStore()
    built: list[tuple[str, str, str, int]] = []

    def build(payer: str, escrow: str, hold_id_hex: str, rating: int) -> str:
        built.append((payer, escrow, hold_id_hex, rating))
        return "AAAA-unsigned"

    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "buyer_rating_enabled", True)
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    monkeypatch.setattr(rating_v3, "get_dispute_store", lambda: store)
    monkeypatch.setattr(rating_v3, "build_rate_xdr", build)
    store.built = built  # type: ignore[attr-defined]
    return store


def _record(store: InMemoryDisputeStore, **overrides: Any) -> None:
    asyncio.run(store.record_holds([replace(a_hold(0), **overrides)]))


def _build(payer: str = PAYER, escrow: str = XLM, rating: int = 80) -> rating_v3.RateBuild:
    return asyncio.run(rating_v3.build_rate(payer=payer, escrow=escrow, hold_id_hex=HOLD, rating=rating))


def test_a_payer_gets_the_rate_build(store):
    _record(store)
    built = _build()
    assert built == rating_v3.RateBuild("AAAA-unsigned", LEDGER_V3, XLM, HOLD, 80)
    assert store.built == [(PAYER, XLM, HOLD, 80)]  # type: ignore[attr-defined]


@pytest.mark.parametrize("state", ["released", "resolved"])
def test_released_and_resolved_with_a_charge_are_rateable(store, state):
    _record(store, state=state, paid_stroops=60_000 if state == "resolved" else None)
    assert _build().rating == 80


@pytest.mark.parametrize(
    ("setup", "call", "code", "status"),
    [
        ({"setting": ("buyer_rating_enabled", False)}, {}, "ratings_unavailable", 503),
        ({"setting": ("reputation_ledger_v3", "")}, {}, "ratings_unavailable", 503),
        ({"setting": ("reputation_enabled", False)}, {}, "ratings_unavailable", 503),
        ({"skip": True}, {}, "unknown_hold", 404),
        ({}, {"escrow": "C" + "U" * 55}, "unknown_hold", 404),
        ({}, {"payer": "G" + "X" * 55}, "not_the_payer", 403),
        ({"hold": {"payer": OWNER}}, {"payer": OWNER}, "own_agent", 409),
        ({"hold": {"state": "disputed"}}, {}, "rating_after_resolution", 409),
        ({"hold": {"state": "resolved", "paid_stroops": 0, "refund_bps": 10_000}}, {}, "nothing_to_rate", 409),
        ({"rated": True}, {}, "already_rated", 409),
    ],
)
def test_refusals(store, monkeypatch, setup, call, code, status):
    if "setting" in setup:
        monkeypatch.setattr(settings, *setup["setting"])
    if not setup.get("skip"):
        _record(store, **setup.get("hold", {}))
    if setup.get("rated"):
        asyncio.run(store.set_hold_rating(XLM, HOLD, kind="buyer", rating=60, tx="bb" * 32))
    with pytest.raises(rating_v3.RatingRefusal) as refused:
        _build(**call)
    assert (refused.value.code, refused.value.status_code) == (code, status)
    assert store.built == []  # type: ignore[attr-defined]


def test_an_auto_rating_does_not_stop_the_buyer(store):
    _record(store)
    asyncio.run(store.set_hold_rating(XLM, HOLD, kind="auto", rating=95, tx="aa" * 32))
    assert _build().rating == 80
