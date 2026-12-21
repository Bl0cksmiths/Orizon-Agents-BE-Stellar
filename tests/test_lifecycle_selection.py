"""The lifecycle harness's selection checks: `--expect-selection` and `--expect-external-chosen` (S2-25).

With routing on, every plan step carries a selection record (S2-24): its
role, the planner's reason, and the candidates it was chosen from, exactly
one marked chosen. The two-operator run on testnet proves routing by reading
that record before anything is signed. A plan whose record is missing, names
another agent, or is not what `GET /api/plans/{id}/selection` stored stops
with exit 10, and no authorization is ever built.

Driven through `scripts.lifecycle.cli.main` against `FakeWorld`, exactly as
`test_lifecycle_multi_agent.py` drives it. The checks are opt-in: without the
flags a plan with no record runs as it always has.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.routers.selection import PlanSelection
from app.schemas import SelectionCandidate, StepSelection
from scripts.lifecycle.cli import main
from scripts.lifecycle.config import EXIT_OK, EXIT_SELECTION_MISSING, Budgets
from scripts.lifecycle.fakes import AGENT, AGENT_2, API, SEEDED, FakeWorld

BUDGETS = Budgets(warmup=30, task=60, poll_interval=4, tx_observe=4, refund=30, refund_interval=5)
NOTHING_SIGNED = ("/api/stellar/build/authorize", "/api/stellar/submit", "/api/orchestrator/execute")


@dataclass
class Outcome:
    code: int
    out: str
    dir: Path

    def rows(self) -> list[dict[str, Any]]:
        path = self.dir / "lifecycle.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def row(self, event: str) -> dict[str, Any]:
        return next(r for r in self.rows() if r["event"] == event)

    def events(self) -> list[str]:
        return [r["event"] for r in self.rows()]


@pytest.fixture
def buyer() -> Keypair:
    return Keypair.random()


def run(world: FakeWorld, buyer: Keypair, directory: Path, *flags: str, agents: tuple[str, ...] = (AGENT,)) -> Outcome:
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    stream = io.StringIO()
    argv = [
        "--api",
        API,
        *[arg for agent in agents for arg in ("--agent", agent)],
        "--buyer-secret-env",
        "BUYER_1_SECRET",
        "--evidence-dir",
        str(directory),
        "--intent",
        "build me a landing page and review it",
        "--until",
        "decompose",
        *flags,
    ]
    code = main(
        argv,
        transport=world.transport(),
        environ={"BUYER_1_SECRET": buyer.secret},
        stream=stream,
        sleep=sleep,
        clock=lambda: clock[0],
        budgets=BUDGETS,
    )
    return Outcome(code, stream.getvalue(), directory)


def assert_nothing_signed(world: FakeWorld) -> None:
    for path in NOTHING_SIGNED:
        assert world.call_log(path) == [], path


# ── the happy path ──────────────────────────────────────────────────────────
def test_a_plan_whose_every_step_carries_its_record_passes_and_is_evidenced(buyer: Keypair, tmp_path: Path) -> None:
    world = FakeWorld(buyer=buyer.public_key)

    result = run(world, buyer, tmp_path, "--expect-selection", "--expect-external-chosen", "1")

    assert result.code == EXIT_OK, result.out
    row = result.row("selection")
    assert row["stage"] == "decompose"
    assert row["detail"]["external_chosen"] == 1
    steps = row["detail"]["steps"]
    assert [(s["step_index"], s["agent_id"], s["executor"]) for s in steps] == [
        (0, AGENT, "external"),
        (1, SEEDED, "built_in"),
    ]
    assert all(s["role"] and s["reason"] and s["candidates"] == 2 for s in steps)
    assert world.call_log("/api/plans/pln_0a1b2c3d/selection")
    # the stored plan state is the one every later stage reads, untouched
    assert set(result.row("plan")["detail"]["plan"]["steps"][0]) == {"agent_id", "agent_name", "est_price_usdc"}


def test_two_outside_agents_satisfy_expect_external_chosen_2(buyer: Keypair, tmp_path: Path) -> None:
    world = FakeWorld(buyer=buyer.public_key, second_agent=True)

    result = run(world, buyer, tmp_path, "--expect-external-chosen", "2", agents=(AGENT, AGENT_2))

    assert result.code == EXIT_OK, result.out
    assert result.row("selection")["detail"]["external_chosen"] == 2


def test_without_the_flags_a_plan_with_no_record_runs_as_before(buyer: Keypair, tmp_path: Path) -> None:
    world = FakeWorld(buyer=buyer.public_key, selection_mode="absent")

    result = run(world, buyer, tmp_path)

    assert result.code == EXIT_OK, result.out
    assert "selection" not in result.events()
    assert world.call_log("/api/plans/pln_0a1b2c3d/selection") == []


# ── refusals: exit 10, nothing signed ───────────────────────────────────────
@pytest.mark.parametrize(
    ("mode", "flags", "said"),
    [
        ("absent", ("--expect-selection",), "step 0 (ext_agent): no selection record"),
        ("mismatch", ("--expect-selection",), f"step 0 ({AGENT}): the record chose agt_runner_up"),
        ("unstored", ("--expect-selection",), "holds 1 step(s), the plan 2"),
        ("not_found", ("--expect-selection",), "answered 404 plan_selection_not_found"),
        ("recorded", ("--expect-external-chosen", "2"), "1 step(s) chosen from outside agents, not the 2"),
    ],
    ids=["no-record", "chosen-mismatch", "fewer-stored", "route-404", "too-few-external"],
)
def test_a_record_that_does_not_hold_stops_with_exit_10_and_signs_nothing(
    buyer: Keypair, tmp_path: Path, mode: str, flags: tuple[str, ...], said: str
) -> None:
    world = FakeWorld(buyer=buyer.public_key, selection_mode=mode)

    result = run(world, buyer, tmp_path, *flags)

    assert result.code == EXIT_SELECTION_MISSING, result.out
    assert said in result.out and "nothing was signed" in result.out
    assert said in result.row("selection_missing")["detail"]["summary"]
    assert "plan" not in result.events() and "balances_before" not in result.events()
    assert_nothing_signed(world)


def test_routing_off_stops_an_expected_external_choice_before_anything_is_planned(
    buyer: Keypair, tmp_path: Path
) -> None:
    world = FakeWorld(buyer=buyer.public_key, routing_mode="off")

    result = run(world, buyer, tmp_path, "--expect-external-chosen", "1")

    assert result.code == EXIT_SELECTION_MISSING, result.out
    assert "ROUTING_MODE is 'off' on this backend" in result.out and "nothing was planned or signed" in result.out
    assert world.call_log("/api/orchestrator/decompose") == []
    assert_nothing_signed(world)


def test_the_dry_run_names_routing_off_as_a_blocker(buyer: Keypair, tmp_path: Path) -> None:
    world = FakeWorld(buyer=buyer.public_key, routing_mode="off")

    result = run(world, buyer, tmp_path, "--expect-external-chosen", "1", "--dry-run")

    assert "ROUTING_MODE is 'off' on this backend" in result.out
    assert f"a real run stops before decompose (exit {EXIT_SELECTION_MISSING})" in result.out
    assert_nothing_signed(world)


@pytest.mark.parametrize(
    ("routing_mode", "reachable", "flags"),
    [
        (None, True, ("--expect-external-chosen", "1")),  # an older backend reports no mode
        ("admitted", False, ("--expect-external-chosen", "1")),  # /readiness behind the frontend's proxy
        ("off", True, ("--expect-selection",)),  # no outside choice expected: the mode is not asked
    ],
    ids=["mode-unreported", "readiness-unreachable", "no-external-expected"],
)
def test_an_unknown_or_unasked_routing_mode_leaves_the_decision_to_the_record(
    buyer: Keypair, tmp_path: Path, routing_mode: str | None, reachable: bool, flags: tuple[str, ...]
) -> None:
    world = FakeWorld(buyer=buyer.public_key, routing_mode=routing_mode, readiness_reachable=reachable)

    result = run(world, buyer, tmp_path, *flags)

    assert result.code == EXIT_OK, result.out
    assert result.row("selection")["detail"]["external_chosen"] == 1


@pytest.mark.parametrize("value", ["-1", "two"])
def test_expect_external_chosen_takes_a_whole_number_of_steps(buyer: Keypair, tmp_path: Path, value: str) -> None:
    with pytest.raises(SystemExit) as exc:
        run(FakeWorld(buyer=buyer.public_key), buyer, tmp_path, "--expect-external-chosen", value)
    assert exc.value.code == 2


def test_the_dry_run_names_the_selection_check(buyer: Keypair, tmp_path: Path) -> None:
    world = FakeWorld(buyer=buyer.public_key)

    result = run(world, buyer, tmp_path, "--expect-selection", "--dry-run")

    assert result.code == EXIT_OK, result.out
    assert "GET /api/plans/{plan_id}/selection" in result.out and f"exit {EXIT_SELECTION_MISSING}" in result.out
    assert_nothing_signed(world)


# ── the fakes hold to the backend's own schema ──────────────────────────────
# The harness may not import `app`; its tests may. So the records the fakes
# serve are held here to S2-24's models, and a field S2-24 adds, renames or
# drops turns this red before a testnet run finds out.


def _served(world: FakeWorld) -> tuple[dict[str, Any], dict[str, Any]]:
    """The fake decompose's plan, and the fake GET /api/plans/{id}/selection for it."""
    plan = world.decompose({"intent": "build and review a page"}).json()
    return plan, world.plan_selection(plan["plan_id"]).json()


def test_every_fake_step_record_is_a_step_selection_with_exactly_the_api_fields(buyer: Keypair) -> None:
    plan, _ = _served(FakeWorld(buyer=buyer.public_key, second_agent=True))
    assert len(plan["steps"]) == 3
    for step in plan["steps"]:
        record = StepSelection.model_validate(step["selection"])
        assert set(step["selection"]) == set(StepSelection.model_fields)
        assert all(set(c) == set(SelectionCandidate.model_fields) for c in step["selection"]["candidates"])
        assert "owner" not in SelectionCandidate.model_fields
        assert step["role"] == record.role


def test_the_fake_plan_selection_route_answers_in_the_routes_own_shape(buyer: Keypair) -> None:
    plan, stored = _served(FakeWorld(buyer=buyer.public_key, second_agent=True))
    answer = PlanSelection.model_validate(stored)
    assert answer.plan_id == plan["plan_id"]
    assert [(s.step_index, s.agent_id) for s in answer.steps] == list(enumerate(s["agent_id"] for s in plan["steps"]))


def test_the_fake_route_404s_with_the_routes_own_code(buyer: Keypair) -> None:
    world = FakeWorld(buyer=buyer.public_key, selection_mode="not_found")
    plan = world.decompose({"intent": "build a page"}).json()
    assert world.plan_selection(plan["plan_id"]).json()["error"]["code"] == "plan_selection_not_found"
