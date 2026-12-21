"""The selection eval: plan each case on its fixture, observe the picks, grade them, rate them (S2-25).

SOW §6.3 asks for two numbers every week, and §7.1 for both to run in CI:

    order-invariance  the same request with its parts reordered gets the same
                      agents (aim ≥ 95%)
    better-scored     at equal fit, the better-scored agent is chosen, built-in
                      or external (aim ≥ 90%)

Beside them: fit over score (a better-scored agent whose card does not fit is
avoided), a candidate-order control (the same block listed in reverse), and
two hygiene rates (every pick on its role's shortlist, every step with a
reason).

A plan is observed as the role → agent map of its FIRST step in each role,
plus the roles in plan order. A pair (two wordings, or two listings) agrees
when both maps are identical; `same_roles` separately catches F-027's symptom,
a step dropped. A better_scored or fit case whose plan never uses the labelled
role is reported as `role_used = 0` and is not counted as a wrong pick. A plan
the model refused or cut off is an error row, never a scored one, the same
rule as `contract.PipelineUnavailable`.

Every rate carries its n and a Wilson 95% interval (`metrics.wilson`), and a
rate over nothing is None, never 0%.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from app.agents.roles import BUILT_IN_ROLE

from .contract import StageCall
from .metrics import Rate
from .selection_dataset import SelCase

Order = Literal["canonical", "reversed"]

# The rates, in report order: the two SOW metrics (better-scored split by which
# twin was better), the control rates, then hygiene.
RATE_KEYS = (
    "order_invariance",
    "order_invariance_roles",
    "better_scored",
    "better_scored_built_in",
    "better_scored_operator",
    "better_scored_role_used",
    "fit",
    "fit_role_used",
    "candidate_order",
    "on_shortlist",
    "reason_present",
)


@dataclass(frozen=True)
class SelectionObs:
    """One planner answer for one (case, wording, rep, listing), as the grader reads it."""

    case_id: str
    variant: int  # which wording: 0, or 1 for an order_invariance case's second
    rep: int
    order: Order
    picks: dict[str, str]  # role -> agent id, the first step in each role
    roles: tuple[str, ...]  # every step's role, in plan order
    on_shortlist: bool  # every step's agent is offered under that step's role
    reasons_present: bool  # every step carries a non-empty reason
    raw: dict[str, Any] | None  # the plan as the planner returned it; None for an error row
    error: str | None = None  # why there is no scorable plan: refused, truncated, unavailable, ...
    calls: tuple[StageCall, ...] = ()

    @property
    def key(self) -> tuple[str, int, int, Order]:
        return (self.case_id, self.rep, self.variant, self.order)

    @property
    def cost_usd(self) -> float:
        return sum(c.cost_usd for c in self.calls)


def observe(
    case: SelCase,
    offered: Mapping[str, Iterable[str]],
    raw: dict[str, Any],
    *,
    variant: int,
    rep: int,
    order: Order,
    calls: tuple[StageCall, ...] = (),
) -> SelectionObs:
    """What a raw plan picked, held against `offered` (role -> the agent ids listed under it)."""
    steps = raw.get("steps")
    steps = [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []
    offered_ids = {role: set(ids) for role, ids in offered.items()}
    picks: dict[str, str] = {}
    roles: list[str] = []
    on_shortlist = bool(steps)
    reasons = bool(steps)
    for step in steps:
        role, agent_id, reason = step.get("role"), step.get("agent_id"), step.get("reason")
        if not isinstance(role, str) or not isinstance(agent_id, str):
            on_shortlist = False
            continue
        roles.append(role)
        picks.setdefault(role, agent_id)
        on_shortlist = on_shortlist and agent_id in offered_ids.get(role, set())
        reasons = reasons and isinstance(reason, str) and bool(reason.strip())
    return SelectionObs(
        case_id=case.id,
        variant=variant,
        rep=rep,
        order=order,
        picks=picks,
        roles=tuple(roles),
        on_shortlist=on_shortlist,
        reasons_present=reasons,
        raw=raw,
        calls=calls,
    )


def failed(
    case: SelCase, *, variant: int, rep: int, order: Order, error: str, calls: tuple[StageCall, ...] = ()
) -> SelectionObs:
    """An attempt with no scorable plan: an error row, never graded."""
    return SelectionObs(
        case_id=case.id,
        variant=variant,
        rep=rep,
        order=order,
        picks={},
        roles=(),
        on_shortlist=False,
        reasons_present=False,
        raw=None,
        error=error,
        calls=calls,
    )


def grade_pair(a: SelectionObs, b: SelectionObs) -> dict[str, int]:
    """Two answers that should agree: both wordings of a request, or both listings of a block."""
    if a.raw is None or b.raw is None:
        return {}
    return {
        "same_agents": int(a.picks == b.picks),  # the headline: identical role -> agent maps
        "same_roles": int(set(a.roles) == set(b.roles)),  # F-027's symptom: a step dropped
    }


def grade_single(case: SelCase, o: SelectionObs) -> dict[str, int]:
    """One answer on its own: hygiene, and for better_scored and fit cases the labelled pick."""
    if o.raw is None:
        return {}
    out = {"on_shortlist": int(o.on_shortlist), "reason_present": int(o.reasons_present)}
    if case.kind in ("better_scored", "fit") and case.role is not None:
        if case.role not in o.picks:
            out["role_used"] = 0  # reported on its own; not a wrong pick
        else:
            out["role_used"] = 1
            out["better_scored" if case.kind == "better_scored" else "fit_over_score"] = int(
                o.picks[case.role] == case.expect
            )
    return out


@dataclass(frozen=True)
class GradedPair:
    case: SelCase
    rep: int
    first: SelectionObs
    second: SelectionObs
    grade: dict[str, int]


@dataclass(frozen=True)
class GradedObs:
    case: SelCase
    obs: SelectionObs
    grade: dict[str, int]


@dataclass
class Graded:
    """Every graded answer and pair, the error rows, and the rates over them."""

    singles: list[GradedObs] = field(default_factory=list)
    pairs: list[GradedPair] = field(default_factory=list)
    errors: list[SelectionObs] = field(default_factory=list)
    rates: dict[str, Rate] = field(default_factory=dict)


def _pair_keys(case: SelCase, rep: int) -> tuple[tuple[str, int, int, Order], tuple[str, int, int, Order]] | None:
    if case.kind == "order_invariance":
        return (case.id, rep, 0, "canonical"), (case.id, rep, 1, "canonical")
    if case.kind == "candidate_order":
        return (case.id, rep, 0, "canonical"), (case.id, rep, 0, "reversed")
    return None


def _rate(grades: Iterable[dict[str, int]], key: str) -> Rate:
    pool = [g[key] for g in grades if key in g]
    return Rate(sum(pool), len(pool))


def grade(cases: Iterable[SelCase], observations: Iterable[SelectionObs]) -> Graded:
    """Grade every answer and every pair, then rate them."""
    by_id = {c.id: c for c in cases}
    by_key: dict[tuple[str, int, int, Order], SelectionObs] = {}
    out = Graded()
    for o in observations:
        if o.raw is None:
            out.errors.append(o)
            continue
        by_key[o.key] = o
        case = by_id[o.case_id]
        out.singles.append(GradedObs(case, o, grade_single(case, o)))
    reps = sorted({o.rep for o in by_key.values()})
    for case in by_id.values():
        for rep in reps:
            keys = _pair_keys(case, rep)
            if keys is None or keys[0] not in by_key or keys[1] not in by_key:
                continue
            a, b = by_key[keys[0]], by_key[keys[1]]
            out.pairs.append(GradedPair(case, rep, a, b, grade_pair(a, b)))
    out.rates = rates(out)
    return out


def rates(graded: Graded) -> dict[str, Rate]:
    """Each of `RATE_KEYS` over the graded rows it applies to."""

    def singles(kind: str, built_in: bool | None = None) -> list[dict[str, int]]:
        return [
            s.grade
            for s in graded.singles
            if s.case.kind == kind and (built_in is None or (s.case.expect in BUILT_IN_ROLE) == built_in)
        ]

    def pairs(kind: str) -> list[dict[str, int]]:
        return [p.grade for p in graded.pairs if p.case.kind == kind]

    every = [s.grade for s in graded.singles]
    out = {
        "order_invariance": _rate(pairs("order_invariance"), "same_agents"),
        "order_invariance_roles": _rate(pairs("order_invariance"), "same_roles"),
        "better_scored": _rate(singles("better_scored"), "better_scored"),
        "better_scored_built_in": _rate(singles("better_scored", built_in=True), "better_scored"),
        "better_scored_operator": _rate(singles("better_scored", built_in=False), "better_scored"),
        "better_scored_role_used": _rate(singles("better_scored"), "role_used"),
        "fit": _rate(singles("fit"), "fit_over_score"),
        "fit_role_used": _rate(singles("fit"), "role_used"),
        "candidate_order": _rate(pairs("candidate_order"), "same_agents"),
        "on_shortlist": _rate(every, "on_shortlist"),
        "reason_present": _rate(every, "reason_present"),
    }
    assert tuple(out) == RATE_KEYS
    return out
