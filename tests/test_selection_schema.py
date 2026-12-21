"""The selection record on a plan step: S2-13's candidate record, as the plan card reads it (S2-24).

`SelectionCandidate` is `Candidate.to_record()` less `owner` (an operator's
wallet, which nothing on the card needs) plus four facts the card does need:
whether the agent was on its role's shortlist, whether it got the step, who
runs it, and its name. Its metrics keep `verdict`, so a card can say a score
stood on a cached or prior reading. Money stays a decimal string.

A plan stored before the record existed has neither `role` nor `selection`,
and still validates.
"""

from __future__ import annotations

import time

import pytest
from pydantic import ValidationError

from app.schemas import Agent, PlanStep, SelectionCandidate, StepSelection
from app.services import reputation_svc, selection

EXTRAS = {"shortlisted", "chosen", "executor", "agent_name"}


def _record() -> dict[str, object]:
    agent = Agent(
        id="agt_11c0",
        name="code.gen",
        skills=["code", "html", "js", "build"],
        price=0.054,
        rep=4.89,
        status="online",
        runs=3021,
    )
    rep = reputation_svc.RepInfo(
        agent_id=agent.id,
        smoothed_bps=8100,
        lower_bound_bps=7600,
        avg_bps=8200,
        count=30,
        weight=30 * 10_000_000,
        disputed=0,
        dispute_rate_bps=0,
        source="onchain",
    )
    (candidate, *_) = next(iter(selection.score_all([agent], {agent.id: rep}, now=time.time()).values()))
    return candidate.to_record()


def _wire(record: dict[str, object], **extras: object) -> dict[str, object]:
    return {
        **record,
        "shortlisted": True,
        "chosen": True,
        "executor": "built_in",
        "agent_name": "code.gen",
        **extras,
    }


def test_the_candidate_is_s2_13s_record_less_owner_plus_four_facts() -> None:
    record = _record()

    candidate = SelectionCandidate.model_validate(_wire(record))

    assert set(candidate.model_dump()) == (set(record) - {"owner"}) | EXTRAS


def test_the_owner_never_reaches_the_card() -> None:
    candidate = SelectionCandidate.model_validate(_wire(_record()))

    assert "owner" not in SelectionCandidate.model_fields
    assert "owner" not in candidate.model_dump()


def test_the_metrics_keep_every_field_and_the_verdict() -> None:
    record = _record()

    candidate = SelectionCandidate.model_validate(_wire(record))

    assert candidate.model_dump()["metrics"] == record["metrics"]
    assert candidate.metrics.verdict == "fresh"


def test_settled_money_is_a_decimal_string() -> None:
    record = _record()
    record["metrics"] = {**record["metrics"], "settled_stroops": "123456789012345678901"}  # type: ignore[dict-item]

    candidate = SelectionCandidate.model_validate(_wire(record))

    assert candidate.metrics.settled_stroops == "123456789012345678901"
    with pytest.raises(ValidationError):
        SelectionCandidate.model_validate(_wire({**record, "metrics": {**record["metrics"], "settled_stroops": "1.5"}}))  # type: ignore[dict-item]


@pytest.mark.parametrize("executor", ["builtin", "", None])
def test_the_executor_is_one_of_two(executor: object) -> None:
    with pytest.raises(ValidationError):
        SelectionCandidate.model_validate(_wire(_record(), executor=executor))


def _selection(**overrides: object) -> dict[str, object]:
    return {
        "role": "build_web",
        "reason": "the best-scored builder for a landing page",
        "path": "planner",
        "exploration": False,
        "candidates": [_wire(_record())],
        "excluded_more": 0,
        **overrides,
    }


@pytest.mark.parametrize("path", ["planner", "kit", "fallback", "legacy"])
def test_the_four_paths(path: str) -> None:
    assert StepSelection.model_validate(_selection(path=path)).path == path


@pytest.mark.parametrize("bad", [{"path": "model"}, {"excluded_more": -1}, {"candidates": None}])
def test_a_malformed_selection_is_refused(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        StepSelection.model_validate(_selection(**bad))


def test_a_step_carries_its_role_and_selection() -> None:
    step = PlanStep.model_validate(
        {
            "agent_id": "agt_11c0",
            "rationale": "build it",
            "price_stroops": 540_000,
            "est_eta_seconds": 1.0,
            "role": "build_web",
            "selection": _selection(),
        }
    )

    assert step.role == "build_web"
    assert step.selection is not None
    assert [c.agent_id for c in step.selection.candidates] == ["agt_11c0"]


def test_a_step_stored_before_the_record_still_validates() -> None:
    step = PlanStep.model_validate(
        {"agent_id": "agt_11c0", "rationale": "build it", "price_stroops": 540_000, "est_eta_seconds": 1.0}
    )

    assert (step.role, step.selection) == (None, None)
