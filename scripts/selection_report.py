#!/usr/bin/env python3
"""Every role's selection shortlist for a running deployment, computed offline (S2-13).

    python scripts/selection_report.py --api URL [--dsn DSN | --no-metrics] [--json PATH]

Reads the registry the API lists (`/api/agents`) and the reputation batch it
serves (`/api/stellar/reputation`), reads the agents' `agent_metrics` rows,
and scores them into each role's shortlist with the decompose's own code:
rank, score, lower bound, every signal, and why each excluded agent is out.

Read-only by construction. The metrics are one bare SELECT on a connection of
the report's own, opened with `default_transaction_read_only`; the app's
metrics store is never built, so no DDL runs and no row is written, refreshed
or upkept. It wakes the database once, so run it by hand, never on a timer.

Loud, never empty: a database that cannot be reached, or one with no
`agent_metrics` table, exits 2 — a shortlist scored on no metrics would read as
real evidence. `--no-metrics` scores on the priors, and says so.

A decompose scores `registry.routable`. Offline, the report can apply two of
its filters, listed (not delisted) and bound (or built-in), and it prints the
rest as not evaluated: endpoint reachability, the worker policy (simulated or
Claude-only built-ins) and admission rows. An external is `routing_off` while
this machine's PLANNER_ROUTE_EXTERNAL is off, as it ships. The floor is the
API's. A superseded read does not cross the API, so it scores as stale here.

The DSN defaults to DATABASE_URL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The repo root on sys.path so the `app` package resolves without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402  (after the sys.path bootstrap above)
from app.schemas import Agent  # noqa: E402
from app.services import platform_treasury, reputation_svc, selection  # noqa: E402
from app.services.agent_metrics import AgentMetrics, _metrics_from  # noqa: E402

USER_AGENT = "orizon-selection-report/1.0"
HTTP_TIMEOUT_SECONDS = 30
TABLE = "agent_metrics"
_SELECT_SQL = "SELECT * FROM agent_metrics WHERE agent_id = ANY($1::text[])"
NO_METRICS = "not read (--no-metrics)"


class ReportError(RuntimeError):
    """The report could not be made: say so, never print an empty one."""


async def read_metrics(dsn: str, agent_ids: Sequence[str]) -> dict[str, AgentMetrics]:
    """The agents' metrics rows: one bare SELECT on a read-only connection of the report's own.

    Raises ReportError when the table does not exist (nothing has derived a row
    here), and lets every database error through: the caller exits 2.
    """
    import asyncpg

    conn = await asyncpg.connect(dsn, server_settings={"default_transaction_read_only": "on"}, timeout=10)
    try:
        if await conn.fetchval("SELECT to_regclass($1)", TABLE) is None:
            raise ReportError(f"table {TABLE} does not exist: no metrics have been derived in this database")
        rows = await conn.fetch(_SELECT_SQL, sorted(set(agent_ids)))
    finally:
        await conn.close()
    return {r["agent_id"]: _metrics_from(r) for r in rows}


def fetch_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310 - an operator's URL
        return json.load(response)


@dataclass(frozen=True)
class Built:
    lists: dict[str, selection.RoleShortlist]
    floor_bps: int
    agents: int
    candidates: int
    metrics_rows: int | None  # None: not read
    computed_at: float


def build(
    agents_json: Sequence[Mapping[str, Any]],
    batch: Mapping[str, Any],
    rows: Mapping[str, AgentMetrics] | None,
    *,
    now: float,
) -> Built:
    """Score the listed agents into every role's shortlist, under the API's floor."""
    agents = [Agent.model_validate(a) for a in agents_json]
    # The halves of `registry.routable` that can be read off the listing: not
    # delisted (`status` offline is `set_active(false)`), and built-in or bound.
    candidates = [a for a in agents if a.status != "offline" and (platform_treasury.is_built_in(a.id) or a.bound)]
    reps = {agent_id: reputation_svc.RepInfo.model_validate(info) for agent_id, info in batch["reputations"].items()}
    floor = int(batch["floor_bps"])
    # The deployment's floor, not this machine's: the shortlist is the API's.
    saved = settings.reputation_floor_bps
    settings.reputation_floor_bps = floor
    try:
        inputs = selection.SelectionInputs(metrics=dict(rows or {}), admission=None)
        lists = selection.shortlists(candidates, reps, inputs, now=now)
    finally:
        settings.reputation_floor_bps = saved
    return Built(lists, floor, len(agents), len(candidates), None if rows is None else len(rows), now)


def render(built: Built) -> str:
    lines = [
        f"selection report: {built.agents} listed agents, {built.candidates} listed and bound, "
        f"floor_bps={built.floor_bps}",
        f"settings: planner_route_external={settings.planner_route_external} "
        f"admission_enabled={settings.admission_enabled} exploration_slots={settings.exploration_slots} "
        f"owner_share_cap={settings.owner_share_cap}",
        "metrics: " + (NO_METRICS if built.metrics_rows is None else f"{built.metrics_rows} rows"),
        "reachability: not evaluated offline",
        "not evaluated offline: reachability, worker policy, admission",
    ]
    for role, sl in built.lists.items():
        lines.append(f"{role}: {len(sl.shortlisted)} shortlisted, {len(sl.excluded)} excluded")
        for c in sl.shortlisted:
            mark = " (exploration)" if c.exploration else ""
            lines.append(
                f"  #{c.rank} {c.agent_id} score={c.score_bps} lb={c.lower_bound_bps} "
                f"verdict={c.metrics.verdict} dispatches={c.metrics.dispatches}{mark}"
            )
        reasons: dict[str, int] = {}
        for c in sl.excluded:
            reasons[c.exclusion or "?"] = reasons.get(c.exclusion or "?", 0) + 1
        if reasons:
            lines.append("  excluded: " + " ".join(f"{r}={n}" for r, n in reasons.items()))
    return "\n".join(lines)


def records(built: Built) -> dict[str, Any]:
    return {
        "computed_at": built.computed_at,
        "floor_bps": built.floor_bps,
        "agents": built.agents,
        "candidates": built.candidates,
        "metrics": NO_METRICS if built.metrics_rows is None else built.metrics_rows,
        "reachability": "not evaluated offline",
        "roles": {
            role: {
                "shortlisted": [c.to_record() for c in sl.shortlisted],
                "excluded": [c.to_record() for c in sl.excluded],
            }
            for role, sl in built.lists.items()
        },
    }


def main(
    argv: list[str] | None = None,
    *,
    fetch: Callable[[str], Any] = fetch_json,
    now: float | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    parser.add_argument("--api", required=True, help="the API's base URL")
    parser.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--no-metrics", action="store_true", help="score on the priors; read no database")
    parser.add_argument("--json", type=Path, help="also write every candidate record here")
    args = parser.parse_args(argv)
    if not args.no_metrics and not args.dsn:
        print("selection report: no database: pass --dsn, set DATABASE_URL, or say --no-metrics", file=sys.stderr)
        return 2
    base = args.api.rstrip("/")
    try:
        agents = fetch(f"{base}/api/agents")
        batch = fetch(f"{base}/api/stellar/reputation")
        rows = None
        if not args.no_metrics:
            rows = asyncio.run(read_metrics(args.dsn, [a["id"] for a in agents]))
        built = build(agents, batch, rows, now=time.time() if now is None else now)
    except Exception as e:  # loud: any fault is the exit code and its message, never an empty report
        print(f"selection report: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(render(built))
    if args.json is not None:
        args.json.write_text(json.dumps(records(built), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
