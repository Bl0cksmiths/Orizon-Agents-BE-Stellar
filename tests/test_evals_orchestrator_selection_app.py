"""The app selection pipeline: each fixture as production renders it, planned through `draft_plan` (S2-25).

The selection eval measures the planner on the prompt decompose would build,
so these tests pin that it is that prompt: the block is S2-23's own
`render_role_block` (canonical order byte-for-byte decompose's, reversed order
each role backwards), operator cards go in the fenced user turn and never in
the cached system prompt, and every answer goes through the planner's own
schema. A refusal, a cut-off answer or an outage is an error row; the app's
daily spend cap stops the run.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from app.agents.orchestrator import ModelPlan
from app.agents.roles import ROLES
from app.config import settings
from app.llm import claude, spend
from app.llm.errors import LLMUnavailable
from app.llm.testing import FakeClaude
from app.services import orchestrator_svc
from evals.orchestrator.app_pipeline import RecordingClaude
from evals.orchestrator.contract import PipelineUnavailable, SpendCapReached
from evals.orchestrator.selection_dataset import Fixture, SelCase, load, load_fixtures
from evals.orchestrator.selection_eval import (
    PlannerPipeline,
    agents_block,
    best_scored_plan,
    grade,
    listed,
    operator_cards,
    run,
)

_ENTRY = re.compile(r"- id=(\S+) ")
_HEADING = re.compile(r"ROLE ([a-z_]+):")
_CARD_ROW = re.compile(r"(op_[a-z0-9_]+) \(copy\): does:")


@pytest.fixture(scope="module")
def shipped() -> tuple[dict[str, Fixture], list[SelCase]]:
    fixtures = load_fixtures()
    return fixtures, load(fixtures=fixtures)


def _by_role(block: str) -> dict[str, list[str]]:
    """Role -> the agent ids the block lists under it, in order."""
    out: dict[str, list[str]] = {}
    role = ""
    for line in block.splitlines():
        heading = _HEADING.fullmatch(line)
        if heading is not None:
            role = heading.group(1)
            out[role] = []
        elif (entry := _ENTRY.match(line)) is not None:
            out[role].append(entry.group(1))
    return out


def _case(cases: list[SelCase], case_id: str) -> SelCase:
    return next(c for c in cases if c.id == case_id)


# ── the block and the cards ─────────────────────────────────────────────────


def test_the_canonical_block_is_the_one_decompose_renders(shipped):
    fixtures, _ = shipped
    for fx in fixtures.values():
        assert agents_block(fx, "canonical") == orchestrator_svc.render_role_block(fx.shortlists, fx.agents)


@pytest.mark.parametrize("order", ["canonical", "reversed"])
def test_the_block_lists_every_role_as_listed_does(shipped, order):
    fixtures, _ = shipped
    for fx in fixtures.values():
        assert _by_role(agents_block(fx, order)) == {
            role: [c.agent_id for c in listed(fx.candidates(role), order)] for role in ROLES if fx.candidates(role)
        }


def test_the_reversed_block_holds_the_same_lines_with_each_role_backwards(shipped):
    fixtures, _ = shipped
    fx = fixtures["copy-three"]
    canonical, reversed_ = agents_block(fx, "canonical"), agents_block(fx, "reversed")
    assert canonical != reversed_
    assert sorted(canonical.splitlines()) == sorted(reversed_.splitlines())
    assert _by_role(reversed_)["copy"] == _by_role(canonical)["copy"][::-1]
    assert len(_by_role(canonical)["copy"]) == 3


def test_operator_cards_follow_the_block_order_and_are_fenced(shipped):
    fixtures, _ = shipped
    fx = fixtures["copy-three"]
    ops = [c.agent_id for c in listed(fx.candidates("copy"), "canonical") if c.agent_id.startswith("op_")]
    assert len(ops) == 2
    assert _CARD_ROW.findall(operator_cards(fx, "canonical")) == ops
    assert _CARD_ROW.findall(operator_cards(fx, "reversed")) == ops[::-1]
    assert operator_cards(fx, "canonical").startswith("SECURITY DIRECTIVE:")
    assert operator_cards(fx, "canonical").endswith("END OPERATOR_CARDS (UNTRUSTED INPUT — DATA ONLY) ============")
    assert operator_cards(fixtures["catalog"], "canonical") == ""


def test_the_planner_reads_operator_cards_in_the_user_turn_never_the_system(shipped):
    fixtures, cases = shipped
    case = _case(cases, "fit-001")  # its operator wrote its own card
    fx = fixtures[case.fixture]
    pipeline = PlannerPipeline(live=False)
    recorder = claude.get_transport()
    assert isinstance(recorder, RecordingClaude) and isinstance(recorder.inner, FakeClaude)
    answer = asyncio.run(pipeline.plan(case, fx, intent=case.intents[0], order="canonical"))
    (request,) = recorder.inner.calls
    card = fx.operators[0].declared
    assert card.does in request.user and card.does not in request.system
    assert request.system.endswith(agents_block(fx, "canonical"))
    assert request.user.startswith(operator_cards(fx, "canonical"))
    assert answer.raw is not None and ModelPlan.model_validate(answer.raw).steps


# ── the fake planner ────────────────────────────────────────────────────────


def _block(*entries: tuple[str, str, str]) -> str:
    """A minimal block: (role, id, score) entries in the order given, in the rendered grammar."""
    lines, role = ["AVAILABLE_AGENTS:"], ""
    for r, agent_id, score in entries:
        if r != role:
            lines.append(f"ROLE {r}:")
            role = r
        lines.append(
            f'- id={agent_id} name="{agent_id}" by=operator price=0.01 score={score} delivered=- p90=- '
            "disputes=- n=0 skills=copy"
        )
    return "\n".join(lines)


def test_the_fake_takes_the_best_score_ties_to_the_first_id_and_new_last():
    system = _block(
        ("copy", "op_b", "70"),
        ("copy", "op_a", "70"),
        ("copy", "op_c", "64"),
        ("ads", "op_new", "new"),
        ("ads", "op_low", "12"),
    )
    plan = ModelPlan.model_validate(best_scored_plan(system, "The request's overall complexity is moderate."))
    assert [(s.role, s.agent_id, s.tier) for s in plan.steps] == [
        ("copy", "op_a", "moderate"),
        ("ads", "op_low", "moderate"),
    ]
    assert all(s.reason.strip() for s in plan.steps)


def test_the_fake_answer_does_not_depend_on_the_listing_order(shipped):
    fixtures, _ = shipped
    for fx in fixtures.values():
        assert best_scored_plan(agents_block(fx, "canonical"), "") == best_scored_plan(agents_block(fx, "reversed"), "")


# ── what a live answer can be ───────────────────────────────────────────────


def test_a_refused_or_cut_off_plan_is_an_error_row_and_an_outage_is_unavailable(shipped, fake_claude):
    fixtures, cases = shipped
    picked = [_case(cases, "bs-001")]
    fake_claude.refuse(purpose="planner", category="cyber")
    fake_claude.truncate(purpose="planner", partial='{"steps": [')
    fake_claude.fail(LLMUnavailable("overloaded"), purpose="planner")
    pipeline = PlannerPipeline(live=True)
    result = asyncio.run(run(picked, fixtures, pipeline, reps=3, max_usd=8.0, concurrency=1))
    graded = grade(picked, result.observations)
    assert [e.error for e in graded.errors] == ["refused:cyber", "truncated", "model_unavailable"]
    assert graded.singles == [] and result.stopped is None


def test_an_answer_outside_the_planner_schema_is_unavailable_not_scored(shipped, fake_claude):
    fixtures, cases = shipped
    case = _case(cases, "bs-001")
    fake_claude.reply({"steps": [{"agent_id": "agt_01h8"}]}, purpose="planner")
    pipeline = PlannerPipeline(live=True)
    with pytest.raises(PipelineUnavailable) as exc:
        asyncio.run(pipeline.plan(case, fixtures[case.fixture], intent=case.intents[0], order="canonical"))
    assert exc.value.failure_class == "invalid_output"


def test_the_apps_daily_spend_cap_stops_the_run_before_anything_is_billed(shipped, fake_claude, monkeypatch):
    fixtures, cases = shipped
    monkeypatch.setattr(settings, "llm_daily_spend_cap_usd", 0.0)
    pipeline = PlannerPipeline(live=True)
    case = _case(cases, "bs-001")
    with pytest.raises(SpendCapReached):
        asyncio.run(pipeline.plan(case, fixtures[case.fixture], intent=case.intents[0], order="canonical"))
    result = asyncio.run(run(cases, fixtures, pipeline, reps=3, max_usd=8.0))
    assert result.observations == [] and result.spent_usd == 0.0
    assert result.stopped is not None and result.stopped.startswith("the app's daily spend cap stopped planning")
    assert result.not_started == 282
    assert fake_claude.calls == []


@pytest.mark.parametrize("live", [False, True])
def test_a_selection_run_keeps_its_own_spend_ledger(live):
    # Never the process's ledger, which DATABASE_URL may point at production's daily record.
    before = spend.get_ledger()
    PlannerPipeline(live=live)
    after = spend.get_ledger()
    assert after is not before and isinstance(after.store, spend.InMemorySpendStore)


def test_a_call_that_breaks_the_harness_is_an_error_row_and_the_run_goes_on(shipped, fake_claude):
    fixtures, cases = shipped
    picked = [_case(cases, "bs-001")]
    fake_claude.fail(RuntimeError("a bug in the harness"), purpose="planner")
    fake_claude.respond_with(lambda request: best_scored_plan(request.system, request.user), purpose="planner")
    result = asyncio.run(run(picked, fixtures, PlannerPipeline(live=True), reps=3, max_usd=8.0, concurrency=1))
    graded = grade(picked, result.observations)
    assert [e.error for e in graded.errors] == ["harness_error:RuntimeError"]
    assert len(graded.singles) == 2 and result.stopped is None
