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

Pipelines plan one case on its fixture. `oracle` (the labelled agent, else
the best-scored one in each role) must score 100% everywhere; `null` (the
first listed in each role) must fail the candidate-order control. Both read
the fixture objects, not a prompt, so they check the grader and the plumbing
and say nothing about the model. The planner itself runs as `app`: the
fixture rendered by production's own `render_role_block` and
`render_operator_cards`, in the listing order the case asks for, and planned
by `draft_plan`, fake unless `--live`.

Money: the runner plans fixture by fixture, every rep of a fixture before the
next, so each cached system prefix (the planner prompt plus one fixture's
block in one listing order) is written once, by a first call that runs alone,
and read while warm. A live call
is not started once measured spend plus what calls in flight may still spend
plus its own ceiling would pass the cap (`runner._Meter`).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, get_args

from app.agents.orchestrator import draft_plan, planner_system, planner_user
from app.agents.roles import BUILT_IN_ROLE, ROLES
from app.llm import claude, spend
from app.llm.errors import LLMInvalidOutput, LLMRefused, LLMRequestError, LLMTruncated, LLMUnavailable
from app.llm.errors import SpendCapReached as AppSpendCapReached
from app.llm.tiers import Tier, planner_model
from app.services import manifest_store, orchestrator_svc
from app.services.selection import Candidate

from . import cost
from .app_pipeline import RecordingClaude, _CaseLog, _current
from .contract import PipelineUnavailable, SpendCapReached, StageCall
from .metrics import Rate
from .runner import RunRefused, _Meter
from .selection_dataset import Fixture, SelCase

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


# ── pipelines ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PlanAnswer:
    """What a pipeline returned for one call: the raw plan, or why there is none."""

    raw: dict[str, Any] | None
    calls: tuple[StageCall, ...] = ()
    refused: str | None = None  # the refusal category when the model declined
    truncated: bool = False


class SelectionPipeline(Protocol):
    name: str
    live: bool  # True only when the pipeline spends real money
    label: str  # who planned, as the report's header names it

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: Order) -> PlanAnswer:
        """Plan `intent` on `fixture` with its candidates listed in `order`. Raises
        `PipelineUnavailable` instead of returning a plan it could not get, and
        `SpendCapReached` when the app's own daily cap refuses the call."""
        ...


def listed(candidates: Iterable[Candidate], order: Order) -> list[Candidate]:
    """One role's candidates as its block lists them: canonical (case-folded id, then id), or reversed."""
    canonical = sorted(candidates, key=lambda c: (c.agent_id.casefold(), c.agent_id))
    return canonical if order == "canonical" else canonical[::-1]


def listing_key(fixture: Fixture, order: Order) -> Callable[[Candidate], int]:
    """`render_role_block`'s sort key for `order`: each candidate's place in `listed`, within its role.

    Canonical is production's own order (`orchestrator_svc._canonical`), so the
    canonical block is byte-for-byte the one decompose would render.
    """
    place = {
        (role, c.agent_id): i
        for role, sl in fixture.shortlists.items()
        for i, c in enumerate(listed(sl.shortlisted, order))
    }
    return lambda c: place[c.role, c.agent_id]


def agents_block(fixture: Fixture, order: Order) -> str:
    """The AVAILABLE_AGENTS block the planner reads for `fixture`, its roles listed in `order`."""
    return orchestrator_svc.render_role_block(fixture.shortlists, fixture.agents, order=listing_key(fixture, order))


def operator_cards(fixture: Fixture, order: Order) -> str:
    """The fenced OPERATOR_CARDS for `fixture`, in the block's order: by role, then as each role lists them."""
    entries: list[tuple[str, manifest_store.DeclaredRole]] = []
    for role in ROLES:
        for c in listed(fixture.candidates(role), order):
            entries += [
                (e.agent_id, e.declared) for e in fixture.operators if e.agent_id == c.agent_id and e.role == role
            ]
    return orchestrator_svc.render_operator_cards(entries)


_PLANNER_TIERS: dict[str, Tier] = {t: t for t in get_args(Tier)}


def tier_of(case: SelCase) -> Tier:
    """The case's tier as the planner takes it; the loader admits no other."""
    tier = _PLANNER_TIERS.get(case.tier)
    if tier is None:
        raise ValueError(f"case {case.id}: tier {case.tier!r} is not a planner tier")
    return tier


def offered(fixture: Fixture) -> dict[str, list[str]]:
    """Role -> the agent ids listed under it."""
    return {role: [c.agent_id for c in sl.shortlisted] for role, sl in fixture.shortlists.items()}


class OraclePipeline:
    """The known answer: the labelled agent in the labelled role, the best-scored agent in every other."""

    name = "oracle"
    live = False
    label = "none: the oracle pipeline, a harness check (no model called)"

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: Order) -> PlanAnswer:
        steps = []
        for role, sl in fixture.shortlists.items():
            if role == case.role and case.expect is not None:
                agent_id, reason = case.expect, "the agent this case is labelled with"
            else:
                agent_id = min(listed(sl.shortlisted, order), key=Candidate.rank_key).agent_id
                reason = "the best-scored agent in this role"
            steps.append({"role": role, "agent_id": agent_id, "reason": reason})
        return PlanAnswer(raw={"steps": steps})


class FirstListedPipeline:
    """The first agent listed in every role: blind to score and fit, so the controls must catch it."""

    name = "null"
    live = False
    label = "none: the null pipeline, a harness check (no model called)"

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: Order) -> PlanAnswer:
        steps = [
            {"role": role, "agent_id": listed(sl.shortlisted, order)[0].agent_id, "reason": "listed first in its role"}
            for role, sl in fixture.shortlists.items()
        ]
        return PlanAnswer(raw={"steps": steps})


PIPELINES: dict[str, type[OraclePipeline] | type[FirstListedPipeline]] = {
    "oracle": OraclePipeline,
    "null": FirstListedPipeline,
}


# ── the planner itself: S2-23's prompt through `draft_plan` ────────────────

_ROLE_HEADING = re.compile(r"ROLE ([a-z_]+):")
# A block entry up to its score; the name is one quoted field (`_prompt_name`).
_SCORED_ENTRY = re.compile(r'- id=(\S+) name="[^"]*" by=(?:platform|operator) price=\S+ score=(\d+|new) ')
_REQUEST_TIER = re.compile(r"overall complexity is (low|moderate|complex)")


def best_scored_plan(system: str, user: str) -> dict[str, Any]:
    """The fake planner's answer: in every role AVAILABLE_AGENTS lists, its best-scored agent.

    Read off the rendered prompt, as the model reads it. Ties go to the first
    id in canonical order and `score=new` ranks below any score, so the answer
    never depends on the listing order. Blind to cards, so it takes a fit
    case's higher-scored distractor: the fit rate must show it.
    """
    best: dict[str, tuple[tuple[int, str, str], str]] = {}
    role: str | None = None
    for line in system.splitlines():
        heading = _ROLE_HEADING.fullmatch(line)
        if heading is not None:
            role = heading.group(1)
            continue
        entry = _SCORED_ENTRY.match(line)
        if role is None or entry is None:
            continue
        agent_id, score = entry.groups()
        rank = (-int(score) if score != "new" else 1, agent_id.casefold(), agent_id)
        if role not in best or rank < best[role][0]:
            best[role] = (rank, agent_id)
    found = _REQUEST_TIER.search(user)
    tier = found.group(1) if found else "complex"
    return {
        "steps": [
            {
                "role": role,
                "agent_id": agent_id,
                "rationale": "does this role's part of the request",
                "reason": "the best-scored agent listed for this role",
                "est_eta_seconds": 1.0,
                "tier": tier,
            }
            for role, (_, agent_id) in best.items()
        ]
    }


def _fake_planner() -> claude.ClaudeTransport:
    """FakeClaude answering every planner call with `best_scored_plan`, billing nothing."""
    from app.llm import testing

    def answer(request: claude.ClaudeRequest) -> claude.Completion:
        return claude.Completion(
            text=json.dumps(best_scored_plan(request.system, request.user)),
            stop_reason="end_turn",
            model=request.model,
            attempts=(claude.Attempt(request.model, spend.Usage()),),
        )

    return testing.FakeClaude().respond_with(answer, purpose="planner")


class PlannerPipeline:
    """S2-23's planner on one fixture: the block and cards as production renders them, through `draft_plan`.

    The system prompt is `render_role_block` over the fixture's shortlists in
    the case's listing order, and the user turn carries the fixture's
    operator cards (`render_operator_cards`) above the fenced request, so the
    model sees exactly what decompose would show it. Fake unless `live`:
    FakeClaude answering with `best_scored_plan`, which exercises the real
    prompt, the planner's structured output and its schema, and no model.
    Live, the app's own transport. Either way the process gets its own
    in-memory spend ledger, so a run neither reads nor writes production's
    daily budget record, whatever DATABASE_URL the environment holds.
    """

    name = "app"

    def __init__(self, *, live: bool) -> None:
        self.live = live
        spend.set_ledger(spend.SpendLedger(spend.InMemorySpendStore()))
        if live:
            inner = claude.get_transport()
            self.label = f"{planner_model()} through draft_plan"
        else:
            inner = _fake_planner()
            self.label = "fake: draft_plan answered by FakeClaude with the best-scored agent per role (no model called)"
        claude.set_transport(RecordingClaude(inner))

    async def plan(self, case: SelCase, fixture: Fixture, *, intent: str, order: Order) -> PlanAnswer:
        log = _CaseLog()
        token = _current.set(log)
        try:
            result = await draft_plan(
                intent,
                tier=tier_of(case),
                agents_block=agents_block(fixture, order),
                operator_cards=operator_cards(fixture, order),
            )
        except AppSpendCapReached as e:
            raise SpendCapReached(str(e)) from e
        except LLMRefused as e:
            return PlanAnswer(raw=None, calls=tuple(log.calls), refused=e.category or "refused")
        except LLMTruncated:
            return PlanAnswer(raw=None, calls=tuple(log.calls), truncated=True)
        except LLMInvalidOutput as e:
            raise PipelineUnavailable("invalid_output", str(e), log.calls) from e
        except LLMRequestError as e:
            raise PipelineUnavailable("request_error", f"{type(e).__name__}: {e}", log.calls) from e
        except LLMUnavailable as e:
            raise PipelineUnavailable("model_unavailable", f"{type(e).__name__}: {e}", log.calls) from e
        finally:
            _current.reset(token)
        return PlanAnswer(raw=result.value.model_dump(mode="json"), calls=tuple(log.calls))


# ── the calls and what they may cost ───────────────────────────────────────


@dataclass(frozen=True)
class Job:
    """One planner call: a case, a rep, a wording and a listing order."""

    case: SelCase
    rep: int
    variant: int
    intent: str
    order: Order


def orders(case: SelCase) -> tuple[Order, ...]:
    return ("canonical", "reversed") if case.kind == "candidate_order" else ("canonical",)


def jobs(cases: Iterable[SelCase], reps: int) -> list[list[Job]]:
    """Every call, grouped by fixture (first appearance), each group's reps run back to back."""
    groups: dict[str, list[SelCase]] = {}
    for c in cases:
        groups.setdefault(c.fixture, []).append(c)
    return [
        [
            Job(case, rep, variant, intent, order)
            for rep in range(reps)
            for case in group
            for variant, intent in enumerate(case.intents)
            for order in orders(case)
        ]
        for group in groups.values()
    ]


def prefix_tokens(fixture: Fixture, order: Order) -> int:
    """The cached system prefix for one fixture in one listing: the planner's instructions and the
    block as production renders them, plus what the API adds for the plan's format."""
    return cost.estimate_tokens(planner_system(agents_block(fixture, order))) + cost.PLANNER_FORMAT_OVERHEAD


def user_tokens(fixture: Fixture, job: Job) -> int:
    """The uncached user turn as production renders it: the operator cards, then the fenced request."""
    return cost.estimate_tokens(
        planner_user(job.intent, tier=tier_of(job.case), operator_cards=operator_cards(fixture, job.order))
    )


def call_cost(job: Job, fixture: Fixture) -> tuple[float, float]:
    """(expected, ceiling) in USD for one call. Expected reads the prefix from the cache and writes a
    typical plan; the ceiling writes the prefix to the cache and the tier's whole output budget."""
    p = spend.price_for(cost.PLANNER_MODEL)
    prefix, user = prefix_tokens(fixture, job.order), user_tokens(fixture, job)
    output = cost.PLANNER_OUTPUT_BY_EFFORT[cost.EFFORT_FOR_TIER[job.case.tier]] + cost.PLANNER_REASON_OUTPUT
    expected = user * p.input + prefix * p.cache_read + output * p.output
    ceiling = user * p.input + prefix * p.cache_write + cost.PLANNER_MAX_TOKENS[job.case.tier] * p.output
    return expected / 1_000_000, ceiling / 1_000_000


@dataclass(frozen=True)
class SelectionEstimate:
    calls: int
    prefixes: int  # distinct cached prefixes: one per (fixture, listing order)
    reps: int
    expected_usd: float  # every call, plus one cache write per prefix
    cache_write_usd: float
    ceiling_usd: float

    def describe(self) -> str:
        return (
            f"{self.calls} planner calls ({self.reps} reps) over {self.prefixes} cached prefixes: "
            f"expected ~{cost.usd(self.expected_usd)} (cache writes {cost.usd(self.cache_write_usd)}), "
            f"ceiling {cost.usd(self.ceiling_usd)}"
        )


def estimate(cases: Iterable[SelCase], fixtures: Mapping[str, Fixture], *, reps: int) -> SelectionEstimate:
    """The run's planner calls priced before any is made: `call_cost` each, one write per prefix."""
    write_price = spend.price_for(cost.PLANNER_MODEL).cache_write
    calls = expected = ceiling = 0.0
    prefixes: set[tuple[str, Order]] = set()
    for group in jobs(cases, reps):
        for job in group:
            e, c = call_cost(job, fixtures[job.case.fixture])
            calls += 1
            expected += e
            ceiling += c
            prefixes.add((job.case.fixture, job.order))
    writes = sum(prefix_tokens(fixtures[name], order) for name, order in prefixes) * write_price / 1_000_000
    return SelectionEstimate(int(calls), len(prefixes), reps, expected + writes, writes, ceiling)


# ── the run ─────────────────────────────────────────────────────────────────


@dataclass
class RunResult:
    observations: list[SelectionObs]
    spent_usd: float = 0.0
    not_started: int = 0
    stopped: str | None = None  # why calls stopped being started, if they did


async def _attempt(pipeline: SelectionPipeline, job: Job, fixture: Fixture) -> SelectionObs:
    def fail(error: str, calls: tuple[StageCall, ...]) -> SelectionObs:
        return failed(job.case, variant=job.variant, rep=job.rep, order=job.order, error=error, calls=calls)

    try:
        answer = await pipeline.plan(job.case, fixture, intent=job.intent, order=job.order)
    except PipelineUnavailable as e:
        return fail(e.failure_class, tuple(e.calls))
    except SpendCapReached:
        raise
    except Exception as e:  # one broken call must not cost the run every answer already paid for
        return fail(f"harness_error:{type(e).__name__}", ())
    if answer.refused is not None:
        return fail(f"refused:{answer.refused}", answer.calls)
    if answer.truncated:
        return fail("truncated", answer.calls)
    if answer.raw is None:
        return fail("no_plan", answer.calls)
    return observe(
        job.case, offered(fixture), answer.raw, variant=job.variant, rep=job.rep, order=job.order, calls=answer.calls
    )


async def run(
    cases: Sequence[SelCase],
    fixtures: Mapping[str, Fixture],
    pipeline: SelectionPipeline,
    *,
    reps: int,
    max_usd: float | None = None,
    concurrency: int = 4,
) -> RunResult:
    """Every call of every case, fixture by fixture, observations in call order."""
    if pipeline.live and max_usd is None:
        raise RunRefused("a live selection run needs --max-usd")
    meter = _Meter(max_usd if pipeline.live else None)
    gate = asyncio.Semaphore(concurrency)
    result = RunResult(observations=[])

    async def one(job: Job) -> SelectionObs | None:
        fixture = fixtures[job.case.fixture]
        async with gate:
            ceiling = call_cost(job, fixture)[1] if pipeline.live else 0.0
            if result.stopped is not None or not meter.try_reserve(ceiling):
                result.stopped = result.stopped or (
                    f"spend cap: measured {cost.usd(meter.spent)} plus calls in flight and the next call's "
                    f"ceiling {cost.usd(ceiling)} would pass {cost.usd(max_usd or 0.0)}"
                )
                result.not_started += 1
                return None
            obs: SelectionObs | None = None
            try:
                obs = await _attempt(pipeline, job, fixture)
            except SpendCapReached as e:
                # The app refuses before it calls, so nothing was billed; no
                # later call would get past the same cap either.
                result.stopped = result.stopped or f"the app's daily spend cap stopped planning ({e})"
                result.not_started += 1
            finally:
                meter.settle(ceiling, obs.cost_usd if obs is not None else 0.0)
            return obs

    for group in jobs(cases, reps):
        # A cache entry is readable only once the first response has begun, so
        # the first call on each prefix runs alone and writes it; the rest read.
        firsts: dict[Order, int] = {}
        for i, job in enumerate(group):
            firsts.setdefault(job.order, i)
        answers: dict[int, SelectionObs | None] = {}
        for i in firsts.values():
            answers[i] = await one(group[i])
        rest = [i for i in range(len(group)) if i not in answers]
        answers.update(zip(rest, await asyncio.gather(*(one(group[i]) for i in rest)), strict=True))
        result.observations.extend(obs for _, obs in sorted(answers.items()) if obs is not None)
    result.spent_usd = meter.spent
    return result
