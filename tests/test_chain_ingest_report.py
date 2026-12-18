"""scripts/chain_ingest_report.py: counts only, read-only, loud when there is nothing to read (S2-12)."""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any

import pytest
from pg_support import run
from stellar_sdk import Keypair

from app.services.agent_metrics import PostgresMetricsStore
from app.services.chain_ingest import ChainEventRow
from scripts import chain_ingest_report as report

ESCROW = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"
LEDGER = "CDCSOBEVZUPQZV5GV4D6KYHZCLNGW2KXY74RUHSZ3EZUXF34DPW422ZT"
PAYER = Keypair.from_raw_ed25519_seed(bytes(range(32))).public_key


def row(
    contract: str, kind: str, ledger: int, topic: tuple[str, ...], data: list[Any], agent: str | None
) -> ChainEventRow:
    return ChainEventRow(
        contract=contract,
        kind=kind,  # type: ignore[arg-type]
        event_id=f"{ledger << 32:019d}-0000000001",
        ledger=ledger,
        tx_hash=f"{ledger:064x}",
        topic=topic,
        data=data,
        at=1_797_000_000.0 + ledger,
        agent_id=agent,
    )


def seed(dsn: str) -> None:
    store = PostgresMetricsStore(dsn)
    escrow = [
        row(ESCROW, "escrow_v2", 100, ("authd", "pln_a"), ["a1", PAYER, 1], None),
        row(ESCROW, "escrow_v2", 101, ("charged", "agt_secret"), ["00", "a1", 240_000, "j1"], "agt_secret"),
        row(ESCROW, "escrow_v2", 300, ("charged", "agt_secret"), ["00", "a_unread", 9, "j2"], "agt_secret"),
    ]
    ledger = [row(LEDGER, "ledger_v2", 200, ("rated", "agt_secret"), [10, 1, "j1", "dispute"], "agt_secret")]

    async def body() -> None:
        await store.append_events(escrow, contract=ESCROW, last_ledger=300, paging_token="t1")
        await store.append_events(ledger, contract=LEDGER, last_ledger=250, paging_token="t2")

    run(store, body())


@pytest.mark.postgres
def test_report_counts_by_kind_and_event_and_what_outlives_the_rpc(pg_dsn: str) -> None:
    seed(pg_dsn)

    got = asyncio.run(report.collect(pg_dsn, rpc_oldest_ledger=150))

    assert [(n.kind, n.name, n.rows, n.min_ledger, n.max_ledger) for n in got.by_name] == [
        ("escrow_v2", "authd", 1, 100, 100),
        ("escrow_v2", "charged", 2, 101, 300),
        ("ledger_v2", "rated", 1, 200, 200),
    ]
    assert got.total == 4
    assert [(c, ledger) for c, ledger, _ in got.cursors] == sorted([(ESCROW, 300), (LEDGER, 250)])
    assert got.older_than_rpc == 2  # ledgers 100 and 101: kept beyond what the RPC still has
    assert got.payer_unknown == 1


@pytest.mark.postgres
def test_report_prints_counts_only(pg_dsn: str) -> None:
    seed(pg_dsn)

    text = report.render(asyncio.run(report.collect(pg_dsn, rpc_oldest_ledger=150)))

    assert "agt_secret" not in text and PAYER not in text and "240000" not in text
    assert "rows older than the rpc keeps: 2" in text
    assert "payer_unknown, never counted): 1" in text


@pytest.mark.postgres
def test_report_fails_loudly_without_the_tables(pg_dsn: str) -> None:
    with pytest.raises(report.ReportError, match="chain_events does not exist"):
        asyncio.run(report.collect(pg_dsn, rpc_oldest_ledger=None))


@pytest.mark.postgres
def test_report_connection_is_read_only(pg_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every statement it runs could not write if it tried."""
    import asyncpg

    seed(pg_dsn)
    real = asyncpg.connect
    tried: list[str] = []

    async def connect(*args: Any, **kwargs: Any) -> Any:
        conn = await real(*args, **kwargs)
        try:
            await conn.execute("DELETE FROM chain_events")
        except asyncpg.ReadOnlySQLTransactionError:
            tried.append("refused")
        return conn

    with monkeypatch.context() as patched:  # undone before pg_dsn's own teardown connects
        patched.setattr(asyncpg, "connect", connect)
        got = asyncio.run(report.collect(pg_dsn, rpc_oldest_ledger=None))

    assert tried == ["refused"] and got.total == 4


def test_the_rpc_read_is_one_get_health_with_its_own_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    def urlopen(request: Any, timeout: float) -> io.BytesIO:
        sent.append(request)
        return io.BytesIO(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"oldestLedger": 6_163_772}}).encode())

    monkeypatch.setattr(report.urllib.request, "urlopen", urlopen)

    assert report.rpc_oldest_ledger("https://rpc.example") == 6_163_772
    (request,) = sent
    assert json.loads(request.data)["method"] == "getHealth"
    assert request.get_header("User-agent") == report.USER_AGENT


def test_an_rpc_error_is_a_report_error(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "down"}}).encode()
    monkeypatch.setattr(report.urllib.request, "urlopen", lambda request, timeout: io.BytesIO(body))

    with pytest.raises(report.ReportError, match="getHealth failed"):
        report.rpc_oldest_ledger("https://rpc.example")


def test_without_a_database_it_says_so(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert report.main(["--dsn", "", "--no-rpc"]) == 2
    assert "no database" in capsys.readouterr().err
