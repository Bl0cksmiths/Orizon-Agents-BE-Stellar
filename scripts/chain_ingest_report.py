#!/usr/bin/env python3
"""What the chain ingester has stored, and what it keeps beyond the RPC's retention (S2-12).

    python scripts/chain_ingest_report.py [--dsn DSN] [--rpc URL | --no-rpc]

Prints, per contract kind and event name, how many rows `chain_events` holds
and their ledger range; each watched contract's stored cursor; the RPC's
current oldest ledger (one `getHealth`, about 200 B) and how many stored rows
are older than it, which is the evidence that history now outlives the RPC's
seven-day window; and how many v2 charges have no `authd` read for them
(`payer_unknown`: never counted as settled work, OD-B6).

Counts only: no agent id, payer or amount is printed, so the output can be
pasted into a ticket.

Read-only by construction: its own connection, opened with
`default_transaction_read_only`, and bare SELECTs. It wakes the database once,
so run it by hand, never on a timer. A missing table is a failure (exit 2),
not an empty report: the ingester has never written here.

The DSN defaults to DATABASE_URL and the RPC to STELLAR_RPC_URL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.request
from dataclasses import dataclass, field
from typing import Any

TABLES = ("chain_events", "chain_cursor")
USER_AGENT = "orizon-chain-ingest-report/1.0"
RPC_TIMEOUT_SECONDS = 10

_BY_NAME_SQL = """
SELECT kind,
       CASE WHEN topic[1] = 'v3' THEN topic[2] ELSE topic[1] END AS name,
       count(*) AS rows, min(ledger) AS min_ledger, max(ledger) AS max_ledger
  FROM chain_events GROUP BY 1, 2 ORDER BY 1, 2
"""
_CURSORS_SQL = "SELECT contract, last_ledger, updated_at FROM chain_cursor ORDER BY contract"
_OLDER_THAN_SQL = "SELECT count(*) FROM chain_events WHERE ledger < $1"
_PAYER_UNKNOWN_SQL = """
SELECT count(*) FROM chain_events c
 WHERE c.kind = 'escrow_v2' AND c.topic[1] = 'charged'
   AND NOT EXISTS (SELECT 1 FROM chain_events a
                    WHERE a.contract = c.contract AND a.topic[1] = 'authd' AND a.data->>0 = c.data->>1)
"""


class ReportError(RuntimeError):
    """The report could not be made: say so, never print an empty one."""


@dataclass(frozen=True)
class NameCount:
    kind: str
    name: str
    rows: int
    min_ledger: int
    max_ledger: int


@dataclass(frozen=True)
class Report:
    by_name: list[NameCount]
    cursors: list[tuple[str, int, float]]
    payer_unknown: int
    rpc_oldest_ledger: int | None = None
    older_than_rpc: int | None = None
    total: int = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "total", sum(n.rows for n in self.by_name))


async def collect(dsn: str, *, rpc_oldest_ledger: int | None) -> Report:
    """Read the counts on a read-only connection of the report's own."""
    import asyncpg

    conn = await asyncpg.connect(dsn, server_settings={"default_transaction_read_only": "on"}, timeout=10)
    try:
        for table in TABLES:
            if await conn.fetchval("SELECT to_regclass($1)", table) is None:
                raise ReportError(f"table {table} does not exist: the ingester has never written to this database")
        by_name = [
            NameCount(r["kind"], r["name"], r["rows"], r["min_ledger"], r["max_ledger"])
            for r in await conn.fetch(_BY_NAME_SQL)
        ]
        cursors = [(r["contract"], r["last_ledger"], r["updated_at"]) for r in await conn.fetch(_CURSORS_SQL)]
        payer_unknown = int(await conn.fetchval(_PAYER_UNKNOWN_SQL))
        older = None
        if rpc_oldest_ledger is not None:
            older = int(await conn.fetchval(_OLDER_THAN_SQL, rpc_oldest_ledger))
    finally:
        await conn.close()
    return Report(by_name, cursors, payer_unknown, rpc_oldest_ledger, older)


def rpc_oldest_ledger(rpc_url: str) -> int:
    """The RPC's oldest retained ledger, from one getHealth."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getHealth"}).encode()
    request = urllib.request.Request(
        rpc_url, data=body, headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(request, timeout=RPC_TIMEOUT_SECONDS) as response:  # noqa: S310 - an operator's URL
        answer: dict[str, Any] = json.load(response)
    if "error" in answer:
        raise ReportError(f"getHealth failed: {answer['error']}")
    return int(answer["result"]["oldestLedger"])


def render(report: Report) -> str:
    lines = [f"chain_events: {report.total} rows"]
    lines += [
        f"  {n.kind:<15} {n.name:<10} {n.rows:>7} rows  ledgers {n.min_ledger}-{n.max_ledger}" for n in report.by_name
    ]
    lines.append(f"cursors: {len(report.cursors)}")
    lines += [f"  {contract} through ledger {ledger}" for contract, ledger, _ in report.cursors]
    if report.rpc_oldest_ledger is None:
        lines.append("rpc oldest ledger: not read (--no-rpc)")
    else:
        lines.append(f"rpc oldest ledger: {report.rpc_oldest_ledger}")
        lines.append(f"rows older than the rpc keeps: {report.older_than_rpc}")
    lines.append(f"v2 charges with no authd read (payer_unknown, never counted): {report.payer_unknown}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--rpc", default=os.environ.get("STELLAR_RPC_URL", "https://soroban-testnet.stellar.org"))
    parser.add_argument("--no-rpc", action="store_true", help="skip the getHealth read")
    args = parser.parse_args(argv)
    if not args.dsn:
        print("no database: pass --dsn or set DATABASE_URL", file=sys.stderr)
        return 2
    try:
        oldest = None if args.no_rpc else rpc_oldest_ledger(args.rpc)
        report = asyncio.run(collect(args.dsn, rpc_oldest_ledger=oldest))
    except ReportError as e:
        print(f"chain ingest report: {e}", file=sys.stderr)
        return 2
    print(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
