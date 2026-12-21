"""Planner steps for tests, as the Claude planner proposes them: with a role and a reason (S2-23).

The planner names the ROLE heading its agent is listed under and gives the
buyer's reason for the choice, and the clamp holds every step to both. A test
that is about something else builds its steps here, so each one carries a
role and a reason without restating them: a built-in agent's role is its own
(`roles.BUILT_IN_ROLE`); an outside agent's, or a deliberately wrong one, is
passed in.
"""

from __future__ import annotations

from app.agents.orchestrator import PlannedStep
from app.agents.roles import BUILT_IN_ROLE
from app.llm.tiers import Tier

REASON = "the best fit listed for this role"


def planned(
    agent_id: str,
    rationale: str = "does its part of the request",
    *,
    role: str | None = None,
    reason: str = REASON,
    est_eta_seconds: float = 1.0,
    tier: Tier = "moderate",
) -> PlannedStep:
    """One proposed step on `agent_id`; the role defaults to a built-in's own, else blank."""
    return PlannedStep(
        role=BUILT_IN_ROLE.get(agent_id, "") if role is None else role,
        agent_id=agent_id,
        rationale=rationale,
        reason=reason,
        est_eta_seconds=est_eta_seconds,
        tier=tier,
    )
