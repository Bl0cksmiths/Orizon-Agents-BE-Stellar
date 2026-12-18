"""The chain ingester in the app's lifespan (S2-12).

Off, it costs nothing: no task, no RPC call, which is what keeps the hermetic
suite offline. On, it runs for the life of the process and stops with it, and
the metrics store it writes to is released after it at shutdown.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from rpc_wire import WireServer

from app.config import settings
from app.main import app
from app.services import agent_metrics, chain_ingest
from app.stellar import client as sc

ESCROW = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"


class QuietNode(WireServer):
    """A node with nothing on it, that counts what it is asked."""

    def __init__(self) -> None:
        super().__init__()
        self.methods: list[str] = []

    def answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.methods.append(method)
        if method == "getHealth":
            return {
                "status": "healthy",
                "latestLedger": 1_120_959,
                "latestLedgerCloseTime": "1797447309",
                "oldestLedger": 1_000_000,
                "oldestLedgerCloseTime": "1796842510",
                "ledgerRetentionWindow": 120_960,
            }
        return {
            "events": [],
            "cursor": f"{(1_120_959 << 32) | 0xFFFFFFFF:019d}-4294967295",
            "latestLedger": 1_120_959,
            "oldestLedger": 1_000_000,
            "latestLedgerCloseTime": "1797447309",
            "oldestLedgerCloseTime": "1796842510",
        }


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> QuietNode:
    server = QuietNode()
    monkeypatch.setattr(sc, "_server", lambda **kw: server)
    return server


def test_the_app_boots_without_the_ingester_by_default(node: QuietNode, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_payment_escrow", ESCROW)

    with TestClient(app):
        assert chain_ingest.status().running is False

    assert "getEvents" not in node.methods and "getHealth" not in node.methods


def test_the_lifespan_runs_the_ingester_and_stops_it(node: QuietNode, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "chain_ingest_enabled", True)
    monkeypatch.setattr(settings, "stellar_payment_escrow", ESCROW)
    monkeypatch.setattr(settings, "database_url", "")

    with TestClient(app) as client:
        assert chain_ingest.status().running is True
        assert client.get("/health").status_code == 200

    assert chain_ingest.status().running is False


def test_shutdown_releases_the_metrics_store(node: QuietNode, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "database_url", "")

    with TestClient(app):
        store = agent_metrics.get_metrics_store()

    assert agent_metrics.get_metrics_store() is not store  # closed and forgotten: the next use re-reads the setting


def test_the_lifespan_registers_probe_results_with_the_selection_metrics(node: QuietNode) -> None:
    """S2-10's probe calls its listeners with (agent_id, ok, at); a passing probe
    is how an admitted agent is first seen. Registered by the lifespan, not at
    import, and once however many times the app starts."""
    from app.services import admission

    assert agent_metrics.note_seen not in admission._listeners  # importing the app registers nothing

    with TestClient(app):
        pass
    with TestClient(app):
        assert admission._listeners.count(agent_metrics.note_seen) == 1
