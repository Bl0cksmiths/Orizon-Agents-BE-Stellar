"""POST /api/stellar/build/rate (S2-33): the buyer's unsigned ledger v3 `rate`.

A thin route on `rating_v3.build_rate`: it bounds the body, calls the service
once and renders what comes back. The rules are the service's
(tests/test_build_rate.py); these check the body bounds, the 200 shape the
frontend's decoder reads and each refusal in the buyer's envelope.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from stellar_sdk import Keypair, StrKey

from app.services import rating_v3
from app.services.store_errors import StoreUnavailable

PATH = "/api/stellar/build/rate"
PAYER = Keypair.from_raw_ed25519_seed(bytes(range(32))).public_key
ESCROW = StrKey.encode_contract(bytes(range(32, 64)))
LEDGER = StrKey.encode_contract(bytes(range(64, 96)))
HOLD = "ab" * 32


def body(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"payer": PAYER, "escrow_contract": ESCROW, "hold_id_hex": HOLD, "rating": 80}
    fields.update(overrides)
    return fields


def builds_with(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def service(**kwargs: Any) -> rating_v3.RateBuild:
        calls.append(kwargs)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(rating_v3, "build_rate", service)
    return calls


def test_a_build_answers_the_unsigned_xdr_and_what_it_commits_to(client: TestClient, monkeypatch) -> None:
    calls = builds_with(monkeypatch, rating_v3.RateBuild("AAAA-rate", LEDGER, ESCROW, HOLD, 80))
    r = client.post(PATH, json=body())
    assert r.status_code == 200, r.text
    assert r.json() == {
        "xdr": "AAAA-rate",
        "ledger_contract": LEDGER,
        "escrow_contract": ESCROW,
        "hold_id_hex": HOLD,
        "rating": 80,
    }
    assert calls == [{"payer": PAYER, "escrow": ESCROW, "hold_id_hex": HOLD, "rating": 80}]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("ratings_unavailable", 503),
        ("unknown_hold", 404),
        ("not_the_payer", 403),
        ("rating_after_resolution", 409),
        ("nothing_to_rate", 409),
        ("already_rated", 409),
        ("own_agent", 409),
    ],
)
def test_each_refusal_is_the_buyer_envelope(client: TestClient, monkeypatch, code: str, status: int) -> None:
    builds_with(monkeypatch, rating_v3.RatingRefusal(code, f"message for {code}", status))
    r = client.post(PATH, json=body())
    assert r.status_code == status
    assert r.json()["error"]["code"] == code
    assert r.json()["error"]["message"] == f"message for {code}"


@pytest.mark.parametrize(
    "bad",
    [
        {"rating": 101},
        {"rating": -1},
        {"hold_id_hex": "AB" * 32},
        {"hold_id_hex": "ab" * 16},
        {"escrow_contract": PAYER},
        {"payer": "not-an-address"},
    ],
)
def test_a_malformed_body_is_422_and_never_reaches_the_service(client: TestClient, monkeypatch, bad) -> None:
    calls = builds_with(monkeypatch, AssertionError("unreachable"))
    assert client.post(PATH, json=body(**bad)).status_code == 422
    assert calls == []


def test_a_failed_build_is_400(client: TestClient, monkeypatch) -> None:
    builds_with(monkeypatch, RuntimeError("simulation failed: details"))
    r = client.post(PATH, json=body())
    assert r.status_code == 400
    assert "simulation" not in r.text


def test_a_store_outage_is_the_outage_envelope(client: TestClient, monkeypatch) -> None:
    builds_with(monkeypatch, StoreUnavailable("disputes", OSError("down")))
    assert client.post(PATH, json=body()).status_code == 503
