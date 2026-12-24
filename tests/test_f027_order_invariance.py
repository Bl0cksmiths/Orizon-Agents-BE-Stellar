"""F-027's code side: the same picks, proposed in any order, compose to the same plan (S2-25).

F-027 (docs/operators/friction-log.md) is "the same two-step request with its
steps reordered produced a one-step plan". Its model side, whether the planner
picks the same agents when a request's parts are reordered, is the selection
eval's order-invariance rate, measured every week. Its code side is here: once
the planner has picked, composing the plan must keep every step and every
handoff whatever order the steps were proposed in.

Every proposal order keeps every step, and the critic and the seal land after
what they read. Beyond those handoffs, S2-23's composer breaks every tie in
flow order (`orchestrator_svc._FLOW`, OD-C12), so the served order no longer
depends on the proposal at all: all 24 orders of each shape below come back
as one plan, sealed last.
"""

from __future__ import annotations

import itertools

import pytest

from app.agents.roles import BUILT_IN_ROLE
from app.schemas import PlanStep
from app.services import orchestrator_svc

RESEARCH, COPY, GEN, CRITIC, DEPLOY = "agt_09l5", "agt_01h8", "agt_11c0", "agt_12r0", "agt_08j2"
INTENT = "Research my bakery's local competitors, write the homepage copy, build the site and deploy it."

SITE = (RESEARCH, COPY, GEN, DEPLOY)
REVIEWED = (COPY, GEN, CRITIC, DEPLOY)


def _final(ids: tuple[str, ...]) -> tuple[str, ...]:
    """The served order of `ids` proposed in this order, each kept in its own role as the clamp keeps it."""
    kept = [
        orchestrator_svc._Kept(
            PlanStep(agent_id=a, rationale=f"step on {a}", est_price_usdc=0.01, est_eta_seconds=1.0),
            BUILT_IN_ROLE[a],
            "the best fit listed for this role",
            False,
        )
        for a in ids
    ]
    return tuple(s.agent_id for s in orchestrator_svc._compose(kept, INTENT).steps)


@pytest.mark.parametrize("proposed", list(itertools.permutations(SITE)), ids="-".join)
def test_any_proposal_order_keeps_every_step_and_seals_after_the_build(proposed: tuple[str, ...]) -> None:
    final = _final(proposed)
    assert sorted(final) == sorted(SITE)
    assert final.index(DEPLOY) > final.index(GEN)


@pytest.mark.parametrize("proposed", list(itertools.permutations(REVIEWED)), ids="-".join)
def test_any_proposal_order_reviews_after_the_build_and_seals_after_both(proposed: tuple[str, ...]) -> None:
    final = _final(proposed)
    assert sorted(final) == sorted(REVIEWED)
    assert final.index(GEN) < final.index(CRITIC) < final.index(DEPLOY)


@pytest.mark.parametrize("proposed", [(RESEARCH, COPY), (COPY, RESEARCH)], ids="-".join)
def test_the_f027_two_step_shape_keeps_both_steps_in_either_order(proposed: tuple[str, ...]) -> None:
    assert sorted(_final(proposed)) == sorted(proposed)


@pytest.mark.parametrize("shape", [SITE, REVIEWED], ids=["site", "reviewed"])
def test_every_proposal_order_composes_to_one_final_order_in_flow_order(shape: tuple[str, ...]) -> None:
    assert {_final(p) for p in itertools.permutations(shape)} == {shape}
