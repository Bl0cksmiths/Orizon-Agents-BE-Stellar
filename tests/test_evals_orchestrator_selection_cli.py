"""`python -m evals.orchestrator select`: the runs, the spend gate and the weekly report (S2-25).

SOW §7.1 asks for the selection evals to run in CI. These are those runs: the
oracle pipeline must score 100% on every rate, the null pipeline must fail
the candidate-order control, the app pipeline must plan every call through
S2-23's real planner (on FakeClaude), and the report must come out in the
weekly format. Nothing here calls a model: a live run needs `--live
--max-usd`, the gate refuses before any call when the estimate is over the
cap, and the one "live" run below is served by FakeClaude.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from app.llm import spend
from app.llm.testing import DEFAULT_USAGE
from app.llm.tiers import planner_model
from evals.orchestrator import cli, selection_weekly
from evals.orchestrator.cli import EXIT_OK, EXIT_REFUSED, EXIT_USAGE, main
from evals.orchestrator.contract import PipelineUnavailable, StageCall
from evals.orchestrator.runner import RunRefused
from evals.orchestrator.selection_dataset import Fixture, SelCase, load, load_fixtures
from evals.orchestrator.selection_eval import (
    Job,
    PlanAnswer,
    best_scored_plan,
    call_cost,
    estimate,
    grade,
    jobs,
    listed,
    prefix_tokens,
    run,
)

WEEK2 = datetime(2027, 1, 15, 9, 30, tzinfo=UTC)
HEADINGS = [
    "# Selection evals — 2027-W02 (Sprint 2, week 2)",
    "### Production, this week (testnet, from selection_records)",
    "### Failures",
    "### Changes since last week",
    "### Reproduce",
]
TABLE_HEAD = "| Metric (SOW §6.3) | Result | Wilson 95% | n | Aim | Met |"


@pytest.fixture(scope="module")
def shipped() -> tuple[dict[str, Fixture], list[SelCase]]:
    fixtures = load_fixtures()
    return fixtures, load(fixtures=fixtures)


@pytest.fixture
def week2(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr(selection_weekly, "utc_now", lambda: WEEK2)
    return WEEK2


def _select(out: Path, *args: str) -> int:
    return main(["select", "--out", str(out), *args])


def _metrics(out: Path) -> dict[str, Any]:
    return json.loads((out / "metrics.json").read_text())


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


# ── the free runs CI makes ──────────────────────────────────────────────────


def test_the_oracle_run_scores_every_rate_at_100_percent(tmp_path, week2):
    out = tmp_path / "2027-W02"
    assert _select(out, "--pipeline", "oracle") == EXIT_OK
    metrics = _metrics(out)
    assert {k: v["value"] for k, v in metrics["rates"].items()} == dict.fromkeys(metrics["rates"], 1.0)
    assert metrics["rates"]["order_invariance"]["n"] == 60
    assert metrics["rates"]["better_scored"]["n"] == 72
    assert metrics["rates"]["candidate_order"]["n"] == 30
    assert (metrics["reps"], metrics["live"], metrics["spend_usd"], metrics["week"]) == (3, False, 0.0, "2027-W02")
    report = (out / "REPORT.md").read_text()
    assert "### Failures\n\nNone." in report
    rows = _jsonl(out / "rows.jsonl")
    assert sum(r["type"] == "plan" for r in rows) == 282
    assert sum(r["type"] == "pair" for r in rows) == 90
    assert (out / "errors.jsonl").read_text() == ""


def test_the_null_run_fails_the_candidate_order_control(tmp_path, week2):
    out = tmp_path / "2027-W02"
    assert _select(out, "--pipeline", "null") == EXIT_OK
    rates = _metrics(out)["rates"]
    assert rates["candidate_order"]["value"] < 1.0
    assert rates["better_scored_operator"]["value"] < 1.0
    assert "| co-001 | 0 | candidate_order |" in (out / "REPORT.md").read_text()


def test_the_fake_app_run_plans_every_call_through_the_real_planner_and_bills_nothing(tmp_path, week2):
    out = tmp_path / "2027-W02"
    assert _select(out, "--pipeline", "app") == EXIT_OK
    metrics = _metrics(out)
    rates = {k: v["value"] for k, v in metrics["rates"].items()}
    # The fake takes the best score in every role: right on every score and
    # order metric, and blind to the cards, so every fit case is missed.
    assert rates == {**dict.fromkeys(rates, 1.0), "fit": 0.0}
    assert metrics["rates"]["fit"]["n"] == 30
    assert (metrics["live"], metrics["spend_usd"], metrics["errors"]) == (False, 0.0, 0)
    rows = [r for r in _jsonl(out / "rows.jsonl") if r["type"] == "plan"]
    assert len(rows) == 282
    assert all(r["reasons_present"] and r["on_shortlist"] and r["calls"][0]["model"] == planner_model() for r in rows)
    lines = (out / "REPORT.md").read_text().splitlines()
    assert lines[2].startswith("> Harness check (`--pipeline app`): no model was called.")
    assert lines[4].startswith("Planner fake: draft_plan answered by FakeClaude")


def test_the_report_keeps_the_weekly_template(tmp_path, week2):
    out = tmp_path / "2027-W02"
    assert _select(out, "--pipeline", "oracle") == EXIT_OK
    lines = (out / "REPORT.md").read_text().splitlines()
    assert [line for line in lines if line.startswith("#")] == HEADINGS
    assert lines[2].startswith("> Harness check (`--pipeline oracle`): no model was called.")
    header = lines[4]
    assert header.startswith("Planner none: the oracle pipeline, a harness check (no model called) · harness ")
    assert "· run 2027-01-15 09:30 UTC · 3 reps · spend $0.0000 (no cap: nothing billed)" in header
    table = lines[lines.index(TABLE_HEAD) : lines.index(TABLE_HEAD) + 10]
    assert [row.split(" | ")[0] for row in table[2:]] == [
        "| Same request, steps reordered → same agents",
        "| At equal fit, the better-scored agent chosen",
        "|  · built-in was better",
        "|  · operator was better",
        "| Fit over score (distractor avoided)",
        "| Candidate order swapped → same agents (control)",
        "| Raw picks on the role shortlist",
        "| Reason present per step",
    ]
    assert table[2] == "| Same request, steps reordered → same agents | 100.0% | 94.0–100.0% | 60 | ≥ 95% | yes |"
    assert lines[-2] == f"python -m evals.orchestrator select --pipeline oracle --reps 3 --out {out}"


def test_a_run_with_no_out_goes_to_the_git_ignored_runs_folder(tmp_path, week2, monkeypatch):
    monkeypatch.setattr(selection_weekly, "RUNS_DIR", tmp_path / "runs")
    assert main(["select", "--pipeline", "oracle"]) == EXIT_OK
    assert (tmp_path / "runs" / "2027-W02" / "REPORT.md").is_file()
    assert selection_weekly.default_out(date(2027, 1, 15), live=True) == selection_weekly.REPORTS_DIR / "2027-W02"


def test_last_weeks_report_is_compared(tmp_path, monkeypatch):
    monkeypatch.setattr(selection_weekly, "utc_now", lambda: datetime(2027, 1, 8, tzinfo=UTC))
    assert _select(tmp_path / "2027-W01", "--pipeline", "oracle") == EXIT_OK
    monkeypatch.setattr(selection_weekly, "utc_now", lambda: WEEK2)
    assert _select(tmp_path / "2027-W02", "--pipeline", "null") == EXIT_OK
    report = (tmp_path / "2027-W02" / "REPORT.md").read_text()
    assert "Against 2027-W01:" in report
    assert "- candidate order: 100.0% → 0.0% (-100.0 points)" in report
    first = (tmp_path / "2027-W01" / "REPORT.md").read_text()
    assert "None to compare: no earlier weekly report beside this one." in first


def test_production_counts_are_reported_when_given(tmp_path, week2):
    counts = tmp_path / "production.json"
    counts.write_text(json.dumps({"steps": 40, "rows": 40, "external_steps": 3, "external_agents": 2}))
    out = tmp_path / "2027-W02"
    assert _select(out, "--pipeline", "oracle", "--production", str(counts)) == EXIT_OK
    report = (out / "REPORT.md").read_text()
    assert "| Plan steps with a selection record | 40/40 | aim 100% |" in report
    assert "| Steps routed to outside agents | 3/40 | — |" in report
    assert _metrics(out)["production"]["external_agents"] == 2


@pytest.mark.parametrize(
    "body", ['{"steps": 1}', '{"steps": 1, "rows": 2, "external_steps": 0, "external_agents": 0}', "not json"]
)
def test_malformed_production_counts_are_refused(tmp_path, week2, body):
    counts = tmp_path / "production.json"
    counts.write_text(body)
    assert _select(tmp_path / "out", "--pipeline", "oracle", "--production", str(counts)) == EXIT_USAGE
    assert not (tmp_path / "out").exists()


# ── the gates in front of any spend ─────────────────────────────────────────


def test_live_without_max_usd_is_refused(tmp_path, capsys):
    assert _select(tmp_path / "out", "--pipeline", "app", "--live") == EXIT_REFUSED
    assert "--live needs --max-usd" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_live_applies_only_to_the_app_pipeline(tmp_path, capsys):
    assert _select(tmp_path / "out", "--pipeline", "oracle", "--live", "--max-usd", "8") == EXIT_REFUSED
    assert "only applies to --pipeline app" in capsys.readouterr().err


def test_an_estimate_over_the_cap_is_refused_before_any_call(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_keys_present", lambda: [])
    assert _select(tmp_path / "out", "--pipeline", "app", "--live", "--max-usd", "1") == EXIT_REFUSED
    captured = capsys.readouterr()
    assert "is over --max-usd $1.00" in captured.err
    assert captured.out.startswith("[LIVE] estimate: 282 planner calls (3 reps)")
    assert not (tmp_path / "out").exists()


def test_a_live_run_without_the_planner_key_is_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_keys_present", lambda: ["ANTHROPIC_API_KEY", "TYPESAFE_API_KEY"])
    assert _select(tmp_path / "out", "--pipeline", "app", "--live", "--max-usd", "8") == EXIT_REFUSED
    assert "ANTHROPIC_API_KEY not set" in capsys.readouterr().err


def test_a_live_run_needs_only_the_planner_key_and_meters_what_it_bills(
    tmp_path, capsys, monkeypatch, week2, fake_claude
):
    # The guard's key is never used by a planner-only run, so its absence
    # refuses nothing. FakeClaude stands in for the model, billing each call.
    monkeypatch.setattr(cli, "_keys_present", lambda: ["TYPESAFE_API_KEY"])
    fake_claude.respond_with(lambda request: best_scored_plan(request.system, request.user), purpose="planner")
    out = tmp_path / "2027-W02"
    assert _select(out, "--pipeline", "app", "--live", "--max-usd", "8") == EXIT_OK
    assert "not set" not in capsys.readouterr().err
    assert len(fake_claude.calls) == 282
    metrics = _metrics(out)
    assert (metrics["live"], metrics["cap_usd"], metrics["errors"]) == (True, 8.0, 0)
    assert metrics["spend_usd"] == pytest.approx(282 * spend.cost_usd(planner_model(), DEFAULT_USAGE))
    assert metrics["planner"] == f"{planner_model()} through draft_plan"


@pytest.mark.parametrize("reps", ["2", "1", "three"])
def test_fewer_than_three_reps_is_a_usage_error(tmp_path, reps):
    with pytest.raises(SystemExit) as exc:
        _select(tmp_path / "out", "--pipeline", "oracle", "--reps", reps)
    assert exc.value.code == 2


def test_the_estimate_prices_every_call_and_one_write_per_cached_prefix(shipped):
    fixtures, cases = shipped
    est = estimate(cases, fixtures, reps=3)
    assert est.calls == 282 == sum(len(group) for group in jobs(cases, 3))
    assert est.prefixes == len(fixtures) + 5  # every fixture once, plus each candidate-order fixture reversed
    assert 0 < est.cache_write_usd < est.expected_usd <= 8.0 < est.ceiling_usd  # OD-C6's weekly cap


def test_calls_run_fixture_by_fixture_every_rep_of_one_before_the_next(shipped):
    _, cases = shipped
    groups = jobs(cases, 3)
    assert all(len({j.case.fixture for j in g}) == 1 for g in groups)
    assert len({g[0].case.fixture for g in groups}) == len(groups)
    assert all({j.rep for j in g} == {0, 1, 2} for g in groups)


# ── the runner on a pipeline that bills, refuses and fails ──────────────────


class _Billing:
    """A stand-in live pipeline: each call bills, and some refuse, run out or fail."""

    name = "app"
    live = True
    label = "stand-in"

    def __init__(self, cost_usd: float = 0.01) -> None:
        self.cost_usd = cost_usd
        self.calls = 0

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: str) -> PlanAnswer:
        self.calls += 1
        call = (StageCall(stage="plan", model="claude-opus-5-5", cost_usd=self.cost_usd),)
        if case.id == "bs-001":
            return PlanAnswer(raw=None, calls=call, refused="cyber")
        if case.id == "bs-002":
            return PlanAnswer(raw=None, calls=call, truncated=True)
        if case.id == "bs-003":
            raise PipelineUnavailable("model_unavailable", "overloaded", list(call))
        steps = [
            {"role": role, "agent_id": listed(sl.shortlisted, order)[-1].agent_id, "reason": "cheaper |\nand faster"}
            for role, sl in fixture.shortlists.items()
        ]
        return PlanAnswer(raw={"steps": steps}, calls=call)


def test_a_live_run_without_a_cap_is_refused(shipped):
    fixtures, cases = shipped
    with pytest.raises(RunRefused):
        asyncio.run(run(cases, fixtures, _Billing(), reps=3))


def test_refused_truncated_and_unavailable_calls_are_error_rows_and_their_spend_is_counted(shipped):
    fixtures, cases = shipped
    picked = [c for c in cases if c.id in ("bs-001", "bs-002", "bs-003", "bs-004")]
    result = asyncio.run(run(picked, fixtures, _Billing(), reps=3, max_usd=8.0))
    graded = grade(picked, result.observations)
    assert sorted({e.error for e in graded.errors}) == ["model_unavailable", "refused:cyber", "truncated"]
    assert len(graded.errors) == 9 and graded.rates["better_scored"].n == 3
    assert result.spent_usd == pytest.approx(12 * 0.01)
    assert result.stopped is None and result.not_started == 0


def test_the_meter_stops_starting_calls_at_the_cap(shipped):
    fixtures, cases = shipped
    pipeline = _Billing(cost_usd=0.05)  # under a call's ceiling, as a real call always is
    result = asyncio.run(run(cases, fixtures, pipeline, reps=3, max_usd=0.5, concurrency=1))
    assert result.stopped is not None and result.stopped.startswith("spend cap")
    assert result.not_started == 282 - pipeline.calls > 0
    assert 0 < result.spent_usd <= 0.5


class _Cold(_Billing):
    """Counts the calls each cached prefix receives before its first answer is back."""

    def __init__(self) -> None:
        super().__init__()
        self.cold: dict[tuple[str, str], int] = {}
        self.warm: set[tuple[str, str]] = set()

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: str) -> PlanAnswer:
        prefix = (fixture.name, order)
        if prefix not in self.warm:
            self.cold[prefix] = self.cold.get(prefix, 0) + 1
        await asyncio.sleep(0)
        self.warm.add(prefix)
        return await super().plan(case, fixture, intent=intent, order=order)


def test_each_cached_prefix_is_written_by_one_call_before_the_rest_read_it(shipped):
    # A cache entry is readable only once the first response has begun, so the
    # first call on each prefix runs alone; the estimate counts one write each.
    fixtures, cases = shipped
    pipeline = _Cold()
    asyncio.run(run(cases, fixtures, pipeline, reps=3, max_usd=1_000.0, concurrency=4))
    assert len(pipeline.cold) == estimate(cases, fixtures, reps=3).prefixes
    assert set(pipeline.cold.values()) == {1}


class _AtEstimate(_Billing):
    """Bills each call what the estimate expects of it, the first on each prefix its cache write too."""

    def __init__(self) -> None:
        super().__init__()
        self.written: set[tuple[str, str]] = set()

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: str) -> PlanAnswer:
        self.cost_usd = call_cost(Job(case, 0, 0, intent, order), fixture)[0]
        if (fixture.name, order) not in self.written:
            self.written.add((fixture.name, order))
            self.cost_usd += prefix_tokens(fixture, order) * spend.price_for(planner_model()).cache_write / 1_000_000
        return await super().plan(case, fixture, intent=intent, order=order)


def test_a_run_billed_at_its_estimate_finishes_under_the_weekly_cap(shipped):
    # The meter holds back every call in flight at its ceiling, so a run stops
    # short of the cap itself; at the estimate, the whole week still fits.
    fixtures, cases = shipped
    result = asyncio.run(run(cases, fixtures, _AtEstimate(), reps=3, max_usd=8.0, concurrency=4))
    assert result.stopped is None and result.not_started == 0
    assert result.spent_usd == pytest.approx(estimate(cases, fixtures, reps=3).expected_usd)


def test_untrusted_reasons_are_held_to_one_escaped_cell(tmp_path, shipped):
    fixtures, cases = shipped
    picked = [c for c in cases if c.id == "bs-006"]  # the built-in is better; the stand-in picks the twin
    result = asyncio.run(run(picked, fixtures, _Billing(), reps=3, max_usd=8.0))
    meta = selection_weekly.RunMeta(
        run_at=WEEK2,
        pipeline="app",
        planner="stand-in",
        live=True,
        reps=3,
        spend_usd=result.spent_usd,
        cap_usd=8.0,
        harness="abc1234",
        main="def5678",
        command="python -m evals.orchestrator select",
    )
    report = selection_weekly.write(tmp_path, picked, grade(picked, result.observations), meta).read_text()
    assert "| bs-006 | 0 | better_scored | agt_01h8 | op_copy_twin | cheaper \\| and faster |" in report
    assert "> Harness check" not in report and "spend $0.0300 (cap $8.00)" in report


@pytest.mark.parametrize(
    ("day", "week", "sprint"),
    [
        (date(2027, 1, 4), "2027-W01", 1),
        (date(2027, 1, 17), "2027-W02", 2),
        (date(2027, 1, 31), "2027-W04", 4),
        (date(2027, 2, 1), "2027-W05", None),
        (date(2026, 12, 21), "2026-W52", None),
    ],
)
def test_the_week_label_is_the_iso_week_and_the_sprint_week(day, week, sprint):
    assert (selection_weekly.iso_week(day), selection_weekly.sprint_week(day)) == (week, sprint)
