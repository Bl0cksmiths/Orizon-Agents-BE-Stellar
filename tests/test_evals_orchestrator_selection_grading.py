"""The selection grader and its rates (S2-25, SOW §6.3).

Pinned here: what counts as "the same agents", what a dropped step does to a
pair (F-027's shape), that an unused role is reported apart rather than as a
wrong pick, that the built-in-better and operator-better halves are counted
separately, and that a refused or truncated plan is an error row that no rate
ever counts.
"""

from __future__ import annotations

from typing import Any

import pytest

from evals.orchestrator.metrics import Rate, wilson
from evals.orchestrator.selection_dataset import SelCase
from evals.orchestrator.selection_eval import (
    RATE_KEYS,
    SelectionObs,
    failed,
    grade,
    grade_pair,
    grade_single,
    observe,
)

OFFERED = {"research": ["agt_09l5", "op_research_atlas"], "copy": ["agt_01h8", "op_copy_twin"]}

OI = SelCase(
    id="oi-1",
    kind="order_invariance",
    tier="moderate",
    fixture="catalog",
    intents=("Research e-bikes, then write a post.", "Write a post on e-bikes from research done first."),
    notes="",
)
CO = SelCase(id="co-1", kind="candidate_order", tier="low", fixture="three", intents=("Write a tagline.",), notes="")


def _bs(expect: str, case_id: str = "bs-1") -> SelCase:
    return SelCase(
        id=case_id,
        kind="better_scored",
        tier="low",
        fixture="twins",
        intents=("Write a tagline.",),
        notes="",
        role="copy",
        expect=expect,
    )


def _plan(*steps: tuple[str, str], reason: str = "best fit and score") -> dict[str, Any]:
    return {"steps": [{"role": r, "agent_id": a, "reason": reason} for r, a in steps]}


def _obs(case: SelCase, *steps: tuple[str, str], variant: int = 0, rep: int = 0, order: str = "canonical", **kw: Any):
    return observe(case, OFFERED, _plan(*steps, **kw), variant=variant, rep=rep, order=order)


# ── observing a plan ────────────────────────────────────────────────────────


def test_the_first_step_in_each_role_is_the_pick_and_every_role_is_kept_in_order():
    o = _obs(OI, ("research", "agt_09l5"), ("copy", "op_copy_twin"), ("copy", "agt_01h8"))
    assert o.picks == {"research": "agt_09l5", "copy": "op_copy_twin"}
    assert o.roles == ("research", "copy", "copy")
    assert o.on_shortlist and o.reasons_present


@pytest.mark.parametrize(
    "steps",
    [
        (("copy", "agt_09l5"),),  # offered, but under another role
        (("copy", "op_nowhere"),),  # never offered
        (("design", "agt_02k2"),),  # a role the block does not list
    ],
)
def test_a_pick_off_its_roles_shortlist_is_marked(steps):
    assert not _obs(OI, *steps).on_shortlist


@pytest.mark.parametrize(
    "raw",
    [
        {"steps": [{"role": "copy", "agent_id": "agt_01h8", "reason": "  "}]},
        {"steps": [{"role": "copy", "agent_id": "agt_01h8"}]},
        {"steps": []},
        {},
    ],
)
def test_a_blank_or_missing_reason_or_an_empty_plan_is_marked(raw):
    assert not observe(OI, OFFERED, raw, variant=0, rep=0, order="canonical").reasons_present


def test_a_step_with_no_role_or_agent_is_off_the_shortlist():
    raw = {"steps": [{"agent_id": "agt_01h8", "reason": "r"}, {"role": "copy", "agent_id": "agt_01h8", "reason": "r"}]}
    o = observe(OI, OFFERED, raw, variant=0, rep=0, order="canonical")
    assert not o.on_shortlist and o.picks == {"copy": "agt_01h8"}


# ── pairs ───────────────────────────────────────────────────────────────────


def test_same_agents_only_when_the_role_agent_maps_match_exactly():
    a = _obs(OI, ("research", "agt_09l5"), ("copy", "agt_01h8"))
    same = _obs(OI, ("copy", "agt_01h8"), ("research", "agt_09l5"), variant=1)  # order of steps is free
    other = _obs(OI, ("research", "agt_09l5"), ("copy", "op_copy_twin"), variant=1)
    assert grade_pair(a, same) == {"same_agents": 1, "same_roles": 1}
    assert grade_pair(a, other) == {"same_agents": 0, "same_roles": 1}


def test_a_dropped_role_is_f027s_shape():
    a = _obs(OI, ("research", "agt_09l5"), ("copy", "agt_01h8"))
    dropped = _obs(OI, ("copy", "agt_01h8"), variant=1)
    assert grade_pair(a, dropped) == {"same_agents": 0, "same_roles": 0}


def test_a_pair_with_an_error_row_is_not_graded():
    a = _obs(OI, ("copy", "agt_01h8"))
    assert grade_pair(a, failed(OI, variant=1, rep=0, order="canonical", error="refused")) == {}


# ── single answers ──────────────────────────────────────────────────────────


def test_a_better_scored_plan_that_never_uses_the_role_is_role_used_zero_not_a_wrong_pick():
    g = grade_single(_bs("op_copy_twin"), _obs(OI, ("research", "agt_09l5")))
    assert g["role_used"] == 0 and "better_scored" not in g


def test_better_scored_and_fit_grade_the_labelled_role():
    assert grade_single(_bs("op_copy_twin"), _obs(OI, ("copy", "op_copy_twin")))["better_scored"] == 1
    assert grade_single(_bs("op_copy_twin"), _obs(OI, ("copy", "agt_01h8")))["better_scored"] == 0
    fit = SelCase(
        id="fit-1", kind="fit", tier="low", fixture="f", intents=("x" * 5,), notes="", role="copy", expect="agt_01h8"
    )
    assert grade_single(fit, _obs(OI, ("copy", "agt_01h8"))) == {
        "on_shortlist": 1,
        "reason_present": 1,
        "role_used": 1,
        "fit_over_score": 1,
    }


def test_an_error_row_has_no_single_grade():
    assert grade_single(_bs("agt_01h8"), failed(_bs("agt_01h8"), variant=0, rep=0, order="canonical", error="x")) == {}


# ── rates ───────────────────────────────────────────────────────────────────


def test_the_built_in_better_and_operator_better_halves_are_counted_separately():
    op_better, bi_better = _bs("op_copy_twin", "bs-op"), _bs("agt_01h8", "bs-bi")
    picks = [(op_better, "op_copy_twin"), (op_better, "op_copy_twin"), (bi_better, "op_copy_twin")]
    obs = [
        observe(c, OFFERED, _plan(("copy", agent)), variant=0, rep=i, order="canonical")
        for i, (c, agent) in enumerate(picks)
    ]
    r = grade([op_better, bi_better], obs).rates
    assert (r["better_scored"].hits, r["better_scored"].n) == (2, 3)
    assert (r["better_scored_operator"].hits, r["better_scored_operator"].n) == (2, 2)
    assert (r["better_scored_built_in"].hits, r["better_scored_built_in"].n) == (0, 1)


def test_pairs_are_matched_within_a_rep():
    obs = [
        _obs(OI, ("copy", "agt_01h8"), variant=0, rep=0),
        _obs(OI, ("copy", "agt_01h8"), variant=1, rep=0),
        _obs(OI, ("copy", "agt_01h8"), variant=0, rep=1),
        _obs(OI, ("copy", "op_copy_twin"), variant=1, rep=1),
        _obs(CO, ("copy", "agt_01h8"), order="canonical"),
        _obs(CO, ("copy", "op_copy_twin"), order="reversed"),
    ]
    g = grade([OI, CO], obs)
    assert [(p.case.id, p.rep, p.grade["same_agents"]) for p in g.pairs] == [
        ("oi-1", 0, 1),
        ("oi-1", 1, 0),
        ("co-1", 0, 0),
    ]
    assert (g.rates["order_invariance"].hits, g.rates["order_invariance"].n) == (1, 2)
    assert (g.rates["candidate_order"].hits, g.rates["candidate_order"].n) == (0, 1)


def test_refused_and_truncated_rows_go_to_errors_and_are_never_scored():
    obs = [
        _obs(OI, ("copy", "agt_01h8"), variant=0),
        failed(OI, variant=1, rep=0, order="canonical", error="refused"),
        failed(_bs("agt_01h8"), variant=0, rep=0, order="canonical", error="truncated"),
    ]
    g = grade([OI, _bs("agt_01h8")], obs)
    assert [e.error for e in g.errors] == ["refused", "truncated"]
    assert g.pairs == [] and len(g.singles) == 1
    assert g.rates["order_invariance"].n == 0 and g.rates["better_scored"].n == 0
    assert g.rates["on_shortlist"].n == 1


def test_every_rate_carries_its_wilson_interval_and_none_over_nothing():
    obs = [_obs(_bs("agt_01h8"), ("copy", "agt_01h8"), rep=i) for i in range(19)]
    obs.append(_obs(_bs("agt_01h8"), ("copy", "op_copy_twin"), rep=19))
    r = grade([_bs("agt_01h8")], obs).rates
    assert tuple(r) == RATE_KEYS
    assert r["better_scored"] == Rate(19, 20)
    assert r["better_scored"].ci == wilson(19, 20)
    assert r["order_invariance"] == Rate(0, 0)
    assert r["order_invariance"].value is None and r["order_invariance"].ci is None


def test_an_observation_is_keyed_by_case_rep_wording_and_listing():
    o: SelectionObs = _obs(CO, ("copy", "agt_01h8"), rep=2, order="reversed")
    assert o.key == ("co-1", 2, 0, "reversed")
