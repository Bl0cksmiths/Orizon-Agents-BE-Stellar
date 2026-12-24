"""How plan steps' agents were selected (S2-24): per plan, and per agent for its operator.

Two public reads. A plan's record is what its steps already carry inline
(`PlanStep.selection`), answered from the plan in memory or, once that is
gone (a stored plan lives a day), from the 90-day `selection_records` table.
An agent's summary is counts and codes only: how often it was weighed,
chosen, passed over or left out, and why — never a plan id, a reason text or
an owner.

Both are bounded, so a pinger cannot keep Neon awake: rate limited
(`rate_limit.POLICIES`, `selection_read`), and answered from an in-process
cache for 60 s. An agent id the registry does not list gets a 404 with no
database read.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field

from ..schemas import AGENT_ID_PATTERN, SelectionCandidate, StepSelection
from ..security import ErrorEnvelope
from ..services import selection_store
from ..services.selection_store import STORE_NAME, WINDOW_DAYS_DEFAULT, WINDOW_DAYS_MAX, SelectionRow
from ..services.store_errors import with_store_outage
from ..state import state

router = APIRouter(tags=["selection"])

PLAN_ID_PATTERN = r"^pln_[0-9a-f]{8}$"
# How long an answer is served from memory, and what the response tells a cache.
CACHE_TTL_SECONDS = 60.0
CACHE_CONTROL = "public, max-age=60"
# Answers held at once, per route, oldest dropped first.
CACHE_MAX = 512

# key -> (expires, answer), oldest first. Only answers are cached: a 404 may
# become a 200 once a queued write lands, and an outage is never replayed.
_plan_cache: OrderedDict[str, tuple[float, PlanSelection]] = OrderedDict()
_agent_cache: OrderedDict[tuple[str, int], tuple[float, AgentSelectionSummary]] = OrderedDict()


class PlanSelectionStep(BaseModel):
    step_index: int = Field(ge=0, description="0-based position in the served plan")
    agent_id: str
    selection: StepSelection


class PlanSelection(BaseModel):
    plan_id: str
    steps: list[PlanSelectionStep]


class AgentSelectionSummary(BaseModel):
    """How often an agent was weighed for a plan step over the window, and with what outcome.

    `shortlisted` is `chosen + not_chosen`: the steps it was offered for.
    `excluded` counts the steps it was weighed for but not offered, by
    selection code in `exclusion_reasons` (`not_shortlisted` and `owner_cap`
    included). `not_chosen_reasons` uses `outscored`, `fit` and `exploration`.
    """

    agent_id: str
    window_days: int
    shortlisted: int
    chosen: int
    not_chosen: int
    excluded: int
    not_chosen_reasons: dict[str, int] | None = None
    exclusion_reasons: dict[str, int] | None = None


def clear_caches() -> None:
    """Forget every cached answer. For tests."""
    _plan_cache.clear()
    _agent_cache.clear()


def _cached(cache: OrderedDict[Any, tuple[float, Any]], key: Any) -> Any | None:
    hit = cache.get(key)
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]
    return None


def _keep(cache: OrderedDict[Any, tuple[float, Any]], key: Any, answer: Any) -> None:
    cache[key] = (time.monotonic() + CACHE_TTL_SECONDS, answer)
    cache.move_to_end(key)
    while len(cache) > CACHE_MAX:
        cache.popitem(last=False)


def _from_memory(plan_id: str) -> PlanSelection | None:
    plan = state.plans.get(plan_id)
    if plan is None:
        return None
    steps = [
        PlanSelectionStep(step_index=i, agent_id=s.agent_id, selection=s.selection)
        for i, s in enumerate(plan.plan.steps)
        if s.selection is not None
    ]
    return PlanSelection(plan_id=plan_id, steps=steps) if steps else None


def _wire_candidate(stored: dict[str, Any]) -> SelectionCandidate:
    """A stored candidate as the plan step lists it: the owner left out, the agent's name put back."""
    agent = state.agents.get(str(stored.get("agent_id")))
    fields = {k: v for k, v in stored.items() if k != "owner"}
    return SelectionCandidate.model_validate({**fields, "agent_name": agent.name if agent else stored["agent_id"]})


def _from_row(row: SelectionRow) -> PlanSelectionStep:
    selection = StepSelection.model_validate(
        {
            "role": row.role,
            "reason": row.reason,
            "path": row.path,
            "exploration": row.exploration,
            "candidates": [_wire_candidate(c) for c in row.candidates],
            "excluded_more": row.excluded_more,
        }
    )
    return PlanSelectionStep(step_index=row.step_index, agent_id=row.chosen, selection=selection)


@router.get(
    "/plans/{plan_id}/selection",
    summary="How each step of a plan got its agent",
    responses=with_store_outage(
        {404: {"model": ErrorEnvelope, "description": "`plan_selection_not_found` — no record of this plan."}},
        STORE_NAME,
    ),
)
async def plan_selection(response: Response, plan_id: Annotated[str, Path(pattern=PLAN_ID_PATTERN)]) -> PlanSelection:
    """Public: each step's role, reason, path and the candidates weighed for it — never an owner.

    From the plan in memory while it is (a stored plan lives a day), then
    from the 90-day table. A plan whose rows have not landed yet (its write
    is retried with the next plan's) reads 404 until they do.
    """
    response.headers["Cache-Control"] = CACHE_CONTROL
    answer = _cached(_plan_cache, plan_id) or _from_memory(plan_id)
    if answer is None:
        rows = await selection_store.get_selection_store().plan_rows(plan_id)
        if not rows:
            raise HTTPException(404, "plan_selection_not_found")
        answer = PlanSelection(plan_id=plan_id, steps=[_from_row(r) for r in rows])
    _keep(_plan_cache, plan_id, answer)
    return answer


@router.get(
    "/agents/{agent_id}/selection",
    summary="How often an agent was weighed, chosen or left out, and why",
    responses=with_store_outage(
        {404: {"model": ErrorEnvelope, "description": "`agent_not_found` — the registry does not list this agent."}},
        STORE_NAME,
    ),
)
async def agent_selection(
    response: Response,
    agent_id: Annotated[str, Path(pattern=AGENT_ID_PATTERN)],
    window_days: Annotated[int, Query(ge=1, le=WINDOW_DAYS_MAX)] = WINDOW_DAYS_DEFAULT,
) -> AgentSelectionSummary:
    """Public: counts and codes only, over the last `window_days` (1–90, default 30)."""
    if agent_id not in state.agents:
        raise HTTPException(404, "agent_not_found")
    response.headers["Cache-Control"] = CACHE_CONTROL
    key = (agent_id, window_days)
    answer = _cached(_agent_cache, key)
    if answer is None:
        since = time.time() - window_days * 86_400.0
        seen = await selection_store.get_selection_store().appearances(agent_id, since=since)
        summary = selection_store.summarize(agent_id, window_days, seen)
        answer = AgentSelectionSummary(
            agent_id=summary.agent_id,
            window_days=summary.window_days,
            shortlisted=summary.shortlisted,
            chosen=summary.chosen,
            not_chosen=summary.not_chosen,
            excluded=summary.excluded,
            not_chosen_reasons=summary.not_chosen_reasons,
            exclusion_reasons=summary.exclusion_reasons,
        )
        _keep(_agent_cache, key, answer)
    return answer
