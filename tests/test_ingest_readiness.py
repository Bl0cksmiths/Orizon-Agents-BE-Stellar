"""The `ingest` block of `/readiness` (S2-12): the ingester's position, from memory.

The probe is unauthenticated and hit by uptime checks, so it must never wake
a serverless Postgres: with a database configured it still reads nothing but
this process's memory.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import chain_ingest, store_errors
from app.services.agent_metrics import InMemoryMetricsStore
from app.services.chain_ingest import ChainIngester, Watched, _Cursor

ESCROW = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"


@pytest.fixture
def following(monkeypatch: pytest.MonkeyPatch) -> ChainIngester:
    """An ingester that has read escrow v2 to ledger 6,284,731, after a gap."""
    monkeypatch.setattr(settings, "chain_ingest_enabled", True)
    monkeypatch.setattr(settings, "stellar_payment_escrow", ESCROW)
    monkeypatch.setattr(settings, "stellar_reputation_ledger", "")
    ingester = ChainIngester(InMemoryMetricsStore())
    ingester.last_tick_at = 1_797_447_309.0
    ingester._cursors[ESCROW] = _Cursor(
        Watched(ESCROW, "escrow_v2"),
        last_ledger=6_284_731,
        paging_token="x",
        stored_ledger=6_284_700,
        baseline=6_284_700,
        gap=(6_100_000, 6_163_832),
        lag_ledgers=0,
        last_event_at=1_797_447_000.0,
    )
    monkeypatch.setattr(chain_ingest, "_ingester", ingester)
    return ingester


def test_readiness_shows_each_contracts_position(following: ChainIngester) -> None:
    body = TestClient(app).get("/readiness").json()

    assert body["ingest"] == {
        "enabled": True,
        "running": False,
        "last_tick_at": 1_797_447_309.0,
        "buffered": 0,
        "store": "memory",
        "available": True,
        "unavailable_since": None,
        "cause": None,
        "contracts": [
            {
                "contract": ESCROW,
                "kind": "escrow_v2",
                "last_ledger": 6_284_731,
                "stored_ledger": 6_284_700,
                "lag_ledgers": 0,
                "gap": {"from": 6_100_000, "to": 6_163_832},
                "last_event_at": 1_797_447_000.0,
                "buffered": 0,
            }
        ],
    }


def test_readiness_reads_no_database(following: ChainIngester, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncpg

    def no_database(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("/readiness touched the database")

    monkeypatch.setattr(asyncpg, "connect", no_database)
    monkeypatch.setattr(asyncpg, "create_pool", no_database)
    monkeypatch.setattr(settings, "database_url", "postgresql://orizon@127.0.0.1:1/never")
    monkeypatch.setattr(store_errors, "_health", {})  # what this process has seen: nothing yet

    body = TestClient(app).get("/readiness").json()

    assert body["ingest"]["store"] == "postgres"
    assert body["ingest"]["available"] is None  # never used in this process: unknown, not a guess
    assert body["ingest"]["contracts"][0]["last_ledger"] == 6_284_731
