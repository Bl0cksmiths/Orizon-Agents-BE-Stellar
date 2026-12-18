"""scripts/selection_report.py: every role's shortlist, offline, read-only, loud on a database fault (S2-13).

The report scores the registry the API lists on the reputation batch the API
serves, with the metrics rows read by a bare SELECT on a read-only connection
of its own — never through the app's metrics store, which would run DDL on
first use. A missing table or an unreachable database is a failure, never an
empty report: a shortlist built on no metrics would look like real evidence.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pg_support import run

from app.agents import roles
from app.seed import _SEED
from app.services import agent_metrics
from app.services.agent_metrics import AgentMetrics, PostgresMetricsStore
from scripts import selection_report as report

NOW = 1_799_409_600.0


def _agents() -> list[dict[str, Any]]:
    built_ins = [
        {"id": i, "name": n, "skills": sk, "price": p, "rep": r, "status": st, "runs": ru, "real": re}
        for i, n, sk, p, r, st, ru, re in _SEED
    ]
    external = {
        "id": "ext_seo1",
        "name": "seo.ext",
        "skills": ["seo"],
        "price": 0.001,
        "rep": 0.0,
        "status": "online",
        "runs": 0,
        "owner": "G" + "C" * 55,
        "source": "onchain",
        "bound": True,
    }
    return [*built_ins, external]


def _batch(agents: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "reputations": {
            a["id"]: {
                "agent_id": a["id"],
                "smoothed_bps": 7000,
                "lower_bound_bps": 5677,
                "avg_bps": 0,
                "count": 0,
                "weight": 0,
                "disputed": 0,
                "dispute_rate_bps": 0,
                "source": "prior",
            }
            for a in agents
        },
        "floor_bps": 5500,
        "prior_bps": 7000,
    }


def _row(agent_id: str) -> AgentMetrics:
    return AgentMetrics(
        agent_id=agent_id,
        window_days=30,
        dispatches=12,
        delivered=11,
        fail_by_class={"endpoint_5xx": 1},
        p90_ms=9_000,
        upheld_disputes=0,
        disputes=0,
        settled_jobs=10,
        settled_stroops=1_200_000,
        last_seen_at=None,
        last_claim_at=None,
        updated_at=NOW,
    )


# ── the read ────────────────────────────────────────────────────────────────


@pytest.mark.postgres
def test_metrics_are_read_with_a_bare_select(pg_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    store = PostgresMetricsStore(pg_dsn)
    run(store, store.upsert_metrics(_row("agt_01h8")))

    def no_store() -> Any:
        raise AssertionError("the report must never build the app's metrics store")

    monkeypatch.setattr(agent_metrics, "get_metrics_store", no_store)

    rows = asyncio.run(report.read_metrics(pg_dsn, ["agt_01h8", "agt_02k2"]))

    assert rows == {"agt_01h8": _row("agt_01h8")}


@pytest.mark.postgres
def test_a_database_with_no_metrics_table_fails_and_creates_nothing(pg_dsn: str) -> None:
    with pytest.raises(report.ReportError, match="agent_metrics does not exist"):
        asyncio.run(report.read_metrics(pg_dsn, ["agt_01h8"]))

    async def still_missing() -> object:
        import asyncpg

        conn = await asyncpg.connect(pg_dsn)
        try:
            return await conn.fetchval("SELECT to_regclass('agent_metrics')")
        finally:
            await conn.close()

    assert asyncio.run(still_missing()) is None


def test_an_unreachable_database_fails_loudly(capsys: pytest.CaptureFixture[str]) -> None:
    code = report.main(
        ["--api", "http://api.invalid", "--dsn", "postgresql://nobody@127.0.0.1:1/none"],
        fetch=lambda url: _agents() if url.endswith("/api/agents") else _batch(_agents()),
    )

    assert code == 2
    assert "selection report:" in capsys.readouterr().err


def test_no_database_is_refused_unless_metrics_are_skipped_on_purpose(capsys: pytest.CaptureFixture[str]) -> None:
    assert report.main(["--api", "http://api.invalid", "--dsn", ""], fetch=lambda url: {}) == 2
    assert "--no-metrics" in capsys.readouterr().err


# ── the report ──────────────────────────────────────────────────────────────


def test_every_role_is_reported_with_its_shortlist() -> None:
    agents = _agents()

    built = report.build(agents, _batch(agents), {"agt_01h8": _row("agt_01h8")}, now=NOW)
    text = report.render(built)

    assert list(built.lists) == [*roles.ROLES]
    copy = built.lists["copy"]
    assert [c.agent_id for c in copy.shortlisted] == ["agt_01h8"]
    assert copy.shortlisted[0].metrics.dispatches == 12
    assert "reachability: not evaluated offline" in text
    assert "planner_route_external=False" in text
    assert "floor_bps=5500" in text


def test_externals_are_scored_and_shown_routing_off() -> None:
    agents = _agents()

    built = report.build(agents, _batch(agents), {}, now=NOW)

    (ext,) = [c for c in built.lists["brand_brief"].excluded if c.agent_id == "ext_seo1"]
    assert (ext.exclusion, ext.eligible) == ("routing_off", False)
    assert ext.score_bps is not None
    assert "routing_off=1" in report.render(built)


def test_the_floor_is_the_apis_not_the_local_settings() -> None:
    agents = _agents()
    batch = _batch(agents)
    batch["floor_bps"] = 6000

    built = report.build(agents, batch, {}, now=NOW)

    assert all(
        c.exclusion == "below_floor" for sl in built.lists.values() for c in sl.excluded if c.agent_id[:4] == "agt_"
    )
    assert all(not sl.shortlisted for sl in built.lists.values())


def test_json_writes_every_candidate_record(tmp_path: Path) -> None:
    agents = _agents()
    out = tmp_path / "selection.json"

    code = report.main(
        ["--api", "http://api.example", "--no-metrics", "--json", str(out)],
        fetch=lambda url: agents if url.endswith("/api/agents") else _batch(agents),
        now=NOW,
    )

    assert code == 0
    written = json.loads(out.read_text())
    assert set(written["roles"]) == set(roles.ROLES)
    copy = written["roles"]["copy"]
    assert copy["shortlisted"][0]["agent_id"] == "agt_01h8"
    assert set(copy["shortlisted"][0]) >= {"score", "lower_bound", "rank", "exclusion", "metrics"}
    assert written["metrics"] == "not read (--no-metrics)"


def test_the_report_fetches_the_listing_and_the_reputation_batch() -> None:
    agents = _agents()
    asked: list[str] = []

    def fetch(url: str) -> Any:
        asked.append(url)
        return agents if url.endswith("/api/agents") else _batch(agents)

    assert report.main(["--api", "http://api.example/", "--no-metrics"], fetch=fetch, now=NOW) == 0
    assert asked == ["http://api.example/api/agents", "http://api.example/api/stellar/reputation"]


def test_only_listed_and_bound_agents_are_candidates() -> None:
    """The decompose routes `registry.routable`; offline the report can apply its
    listing and binding halves, and says which halves it cannot."""
    agents = _agents()
    delisted = {**agents[-1], "id": "ext_gone1", "status": "offline"}
    unbound = {**agents[-1], "id": "ext_unbound1", "bound": False}
    listed = [*agents, delisted, unbound]

    built = report.build(listed, _batch(listed), {}, now=NOW)

    ids = {c.agent_id for sl in built.lists.values() for c in (*sl.shortlisted, *sl.excluded)}
    assert "ext_seo1" in ids
    assert not ids & {"ext_gone1", "ext_unbound1"}
    text = report.render(built)
    assert f"selection report: {len(listed)} listed agents, {len(agents)} listed and bound" in text
    assert "not evaluated offline: reachability, worker policy, admission" in text
