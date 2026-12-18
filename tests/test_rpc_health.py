"""`sc.get_health` — the ledger range the chain ingester clamps its cursor to.

The ingester reads the node's `oldestLedger` and `latestLedger` once per tick.
`getLatestLedger` would answer the second, but on RPC 30 it also ships the
whole ledger header and metadata XDR, about 600 KB a call; `getHealth` is about
200 B and answers both. The answer below is the shape testnet RPC 30.0.1 sent
on 2026-12-17, served through the real SDK on a scripted wire (`rpc_wire`).
"""

from __future__ import annotations

from typing import Any

import pydantic
import pytest
from rpc_wire import WireServer

from app.stellar import client as sc

HEALTH = {
    "status": "healthy",
    "latestLedger": 6_284_731,
    "latestLedgerCloseTime": "1797447309",
    "oldestLedger": 6_163_772,
    "oldestLedgerCloseTime": "1796842510",
    "ledgerRetentionWindow": 120_960,
}


def _serve(monkeypatch: pytest.MonkeyPatch, result: dict[str, Any]) -> list[tuple[str, Any]]:
    seen: list[tuple[str, Any]] = []

    def answer(method: str, params: dict[str, Any]) -> dict[str, Any]:
        seen.append((method, params))
        return dict(result)

    server = WireServer(answer)

    def fake_server(**kw: Any) -> WireServer:
        seen.append(("_server", kw))
        return server

    monkeypatch.setattr(sc, "_server", fake_server)
    return seen


def test_the_health_read_gives_the_nodes_ledger_range(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, HEALTH)

    health = sc.get_health()

    assert health.status == "healthy"
    assert (health.oldest_ledger, health.latest_ledger) == (6_163_772, 6_284_731)
    assert health.ledger_retention_window == 120_960


def test_the_health_read_is_one_gethealth_on_the_read_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read profile (no `submit=True`), and getHealth alone: never the
    ~600 KB getLatestLedger."""
    seen = _serve(monkeypatch, HEALTH)

    sc.get_health()

    assert seen == [("_server", {}), ("getHealth", {})]


@pytest.mark.parametrize("field", ["latestLedger", "oldestLedger"])
def test_a_health_answer_without_its_ledger_range_is_refused(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    """The clamp has nothing to clamp to without both ends of the range, so a
    node that omits one fails the read instead of handing back a guess."""
    _serve(monkeypatch, {k: v for k, v in HEALTH.items() if k != field})

    with pytest.raises(pydantic.ValidationError, match=field):
        sc.get_health()
