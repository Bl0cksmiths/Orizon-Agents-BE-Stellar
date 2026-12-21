"""Reputation-floor notices — the one place a floor action becomes a payload.

Story 3.02 (BLO-24) promises the buyer an honest account of what the routing
floor did to their plan, and the orchestrator has TWO planning paths that have
to keep that promise the same way: the curated demo-kit pipeline and the
free-form LLM plan. Building the payload inline in both is how the same
exclusion ends up reading "below routing floor" on one path and something
else on the other, and a client switching on `reason_code` then has two
vocabularies to learn for one event. So every notice either path emits is
constructed here, which makes acceptance criterion 6 — identical shape,
identical vocabulary, whichever path planned — true by construction instead of
true for as long as both paths are edited together.

Two properties keep that from rotting:

  * Nothing here takes the floor as an argument. Each builder reads
    `settings.reputation_floor_bps` itself, so the number stamped on a notice
    cannot disagree with the number the floor was actually applied with, and a
    caller cannot hand in a stale one it cached earlier in the request.
  * Everything here is pure — no I/O, no clock, no registry lookup. A notice is
    a function of its agent, its reputation entry and settings. The kit path is
    the demo safety net and must render the same plan card twice from the same
    reputation snapshot; a notice builder that read anything live would be the
    one thing in that path that could not promise it.

`kind` (what happened to the plan) and `reason_code` (why) are orthogonal, and
every construction site below sets both explicitly rather than leaning on the
schema default — see `PlanFloorNotice` for why the pair exists at all.
"""

from __future__ import annotations

from collections.abc import Iterable

from ..config import settings
from ..schemas import Agent, PlanFloorNotice
from .reputation_svc import RepInfo

# How many unbound agents a single plan will name before it stops listing them.
#
# The registry is permissionless: anyone can index an agent on-chain, and most
# of them will never be bound to an endpoint, so the unbound set grows without
# limit while the number of agents a plan actually wanted stays around six.
# Listing all of them would bury the two or three notices the buyer needs to
# read — the exact signal this story exists to create — under a roll-call of
# agents they never asked for, and would grow the /decompose payload with it.
# Eight is the compromise: comfortably more than one plan's worth of genuine
# near-misses, few enough to stay scannable on the plan card.
UNBOUND_REPORT_CAP: int = 8

# Deliberately not phrased as a failure. An unbound agent is never dispatched
# to in the first place, so it has failed nothing — the same distinction the
# executor already makes when it refuses to rate an undispatched step ("did not
# deliver" and "was never asked" are different facts, ADR 0005 D5). Wording
# that blamed the agent here would put a slur on a plan card for an operator
# whose only omission is a bind that has not happened yet.
_UNBOUND_REASON = (
    "registered on-chain but no endpoint bound (nothing to dispatch a step to, so the planner passed it over)"
)


_UNREACHABLE_REASON = (
    "its bound endpoint failed its latest health check (nothing would answer the step, so the planner passed it "
    "over until it answers again)"
)


# Routing policy, not a verdict on the agent, so neither sentence blames it.
_SIMULATED_REASON = (
    "its built-in worker only simulates this agent's output so far (a buyer is never charged for simulated "
    "work, so the planner passed it over)"
)

_EXTERNAL_REASON = "Plans currently use Orizon's built-in agents only; outside operators' agents aren't routed."


_NO_IMAGE_REASON = (
    "the plan asked it to read an image, but the request has no image or https image link (nothing to read, so "
    "the step was left out)"
)


# Not a verdict on the agent either: admission has not let it through yet.
_NOT_ADMITTED_REASON = (
    "its admission state is {state}, not canary or admitted, so plans do not route to it yet (an operator agent "
    "becomes routable once it passes the admission probe)"
)
# The decompose's admission read failed or was late: outside agents fail
# closed for this plan, whatever state they are really in.
_ADMISSION_UNREAD_REASON = (
    "its admission state could not be read just now, so it was held out of this plan rather than routed unchecked"
)


# The selection score's verdict on an outside agent whose reputation read
# failed (OD-B5, W2-D1). The read served the prior, which clears the floor, so
# the floor's numbers would claim a pass the plan did not act on: no number
# is stamped, and the sentence says which reading the verdict stood on.
_REPUTATION_CACHED_REASON = (
    "its reputation could not be read just now, and its last reading (under a day old) was below the routing "
    "floor, so it was held out of this plan rather than routed on an estimate"
)
_REPUTATION_MISSING_REASON = (
    "its reputation could not be read just now and no recent reading was on hand, so it was held out of this "
    "plan rather than routed on an estimate"
)


_PROVIDER_REASON = (
    "it runs on Claude only, and the platform's AI work is not running on Claude right now (so the planner "
    "passed it over)"
)


def _floor_reason(info: RepInfo | None) -> str:
    """Why the floor acted on an agent, with the deciding lower-bound bps.

    Carried over verbatim from the wording `orchestrator_svc` already ships,
    including the 0 it prints when there is no reputation entry. A frontend and
    a test suite both assert on this exact sentence, so it is a compatibility
    surface rather than prose to improve — a better sentence here breaks them
    silently, at read time, in a plan card nobody is watching.

    In practice the None case never reaches this function: an agent with no
    entry PASSES the floor (`reputation_svc.passes_floor`), so it is never the
    subject of a below-floor notice. The parameter stays optional only because
    the callers hold `dict.get` results and should not have to narrow them.
    """
    lb = info.lower_bound_bps if info is not None else 0
    if info is not None and info.superseded:
        # Not below the floor on these numbers — refused because they predate
        # a rating that has since landed (`reputation_svc.passes_floor`), so
        # "below routing floor (7042 < 5500 bps)" would state a false
        # inequality. A new sentence for a new case: every sentence above is
        # unchanged, and `reason_code` stays `below_floor`, the floor's verdict.
        return (
            f"rated since its last reputation read ({lb} bps), so held off routing until a fresh read answers "
            f"(floor {settings.reputation_floor_bps} bps)"
        )
    return f"below routing floor ({lb} < {settings.reputation_floor_bps} bps)"


def _lower_bound(info: RepInfo | None) -> int | None:
    """The deciding bound as data — None, never 0, when there is no rep entry.

    "This agent has no reputation entry" and "this agent's lower bound is zero"
    are different facts, and they do not even carry the same verdict: a missing
    entry passes the floor, a zero bound fails it under any sane config. A 0
    substituted here would therefore render as the worst possible score beside
    an agent the planner happily routed to, and the buyer has no way to tell
    that apart from a genuinely terrible agent.

    The prose from `_floor_reason` is stuck with its historical 0; this field
    is new (story 3.02) and is not, so it tells the truth.
    """
    return None if info is None else info.lower_bound_bps


def _count(info: RepInfo | None) -> int | None:
    """How many ratings the deciding bound rests on — None with no rep entry.

    With `_dispute_rate`, the evidence behind a floor verdict: "below routing
    floor" reads the same for an agent sunk by upheld disputes and for one that
    is new and unlucky, and these two numbers are what tell them apart. The
    designated agent's on a substitution, for the reason `lower_bound_bps` is.
    Reported only — they change no verdict.
    """
    return None if info is None else info.count


def _dispute_rate(info: RepInfo | None) -> int | None:
    """What share of those ratings were disputes, in bps — None with no rep entry."""
    return None if info is None else info.dispute_rate_bps


def _awaiting_fresh_read(info: RepInfo | None) -> bool:
    """Whether the floor acted on numbers a newer rating has superseded."""
    return info is not None and info.superseded


def below_floor_exclusion(agent: Agent, info: RepInfo | None) -> PlanFloorNotice:
    """A sub-floor agent dropped from the plan outright, with no stand-in."""
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_floor_reason(info),
        reason_code="below_floor",
        lower_bound_bps=_lower_bound(info),
        floor_bps=settings.reputation_floor_bps,
        count=_count(info),
        dispute_rate_bps=_dispute_rate(info),
        awaiting_fresh_read=_awaiting_fresh_read(info),
    )


def unbound_exclusion(agent: Agent) -> PlanFloorNotice:
    """An agent left out because there is no endpoint to dispatch a step to.

    Not a reputation verdict, which is the whole reason `reason_code` exists
    separately from `kind`: an on-chain indexed agent is marketplace-visible
    from the moment it registers but only routable once an operator binds it an
    endpoint (story 2.01). Its reputation may be excellent and irrelevant, so
    `lower_bound_bps` stays None — there is no deciding number to show.

    `floor_bps` is stamped anyway, as on every other notice, because it states
    the threshold THIS PLAN was built under rather than anything about this
    agent; a renderer that wants to print the floor should not have to branch
    on reason_code to find out whether the field is populated.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_UNBOUND_REASON,
        reason_code="unbound_endpoint",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def unreachable_exclusion(agent: Agent) -> PlanFloorNotice:
    """A bound agent left out because its endpoint failed its latest health check (D-084).

    Like `unbound_exclusion`, not a reputation verdict, so `lower_bound_bps`
    stays None. Unlike it, the agent HAS failed something — the probe — and the
    sentence says so plainly, because a buyer comparing the marketplace with
    the plan should be able to tell "not set up yet" from "set up and down".
    The probe's own detail (status code, rule) stays on the operator's
    readiness check: it is about their infrastructure, not the buyer's plan.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_UNREACHABLE_REASON,
        reason_code="unreachable_endpoint",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def simulated_exclusion(agent: Agent) -> PlanFloorNotice:
    """A built-in agent left out because its worker would only simulate the step.

    The platform's own catalog lists agents ahead of their workers, and a
    simulated step is still a paid step: the buyer would be charged for
    placeholder output. Not a reputation verdict, so `lower_bound_bps` stays
    None, as on the endpoint notices.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_SIMULATED_REASON,
        reason_code="simulated_worker",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


# The one `external_not_routed` notice's `agent_id`. Not a Soroban Symbol
# (`*` is outside [A-Za-z0-9_]), so no registered agent can ever share it, and
# a client tells the aggregate apart by `reason_code` without parsing it.
EXTERNAL_POLICY_ID = "*external"


def external_policy_notice() -> PlanFloorNotice:
    """ONE notice that outside operators' agents are not routed, naming none of them.

    The owner's routing policy (`ROUTING_MODE=off`). The external set
    is the permissionless registry — potentially thousands of agents — so a
    notice per agent would bury the plan card in names the buyer never asked
    about, and would publish operators' ids on every plan. The card says the
    policy once; which agents it covered goes to the server log only
    (`orchestrator_svc._registry_notices`).
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=EXTERNAL_POLICY_ID,
        agent_name=None,
        reason=_EXTERNAL_REASON,
        reason_code="external_not_routed",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def not_admitted_exclusion(agent: Agent, state: str) -> PlanFloorNotice:
    """A bound outside agent left out under `ROUTING_MODE=admitted`: its admission state is not routable (S2-24).

    `state` is the admission state the routing read (`registered`, `bound`,
    `probing` or `demoted`), named in the sentence so the operator knows the
    next step; `unknown` (selection's label for a failed admission read) says
    the read failed instead. Not a reputation verdict, so `lower_bound_bps`
    stays None, as on the endpoint notices.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_ADMISSION_UNREAD_REASON if state == "unknown" else _NOT_ADMITTED_REASON.format(state=state),
        reason_code="not_admitted",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def reputation_unavailable_exclusion(agent: Agent, *, last_reading_below_floor: bool) -> PlanFloorNotice:
    """An outside agent held out while its reputation read failed (S2-24, W2-D1).

    The selection score judges a failed read on the agent's last verdict from
    a real read (under a day old) and, with none, holds an outside agent out
    rather than score it on the prior (OD-B5). The floor, judging the prior,
    would have passed it — so `lower_bound_bps`, `count` and the dispute rate
    stay None: the only numbers on hand are the prior's, and printing them
    beside this notice would state a pass that did not decide anything.
    `last_reading_below_floor` picks the sentence.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_REPUTATION_CACHED_REASON if last_reading_below_floor else _REPUTATION_MISSING_REASON,
        reason_code="reputation_unavailable",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def provider_exclusion(agent: Agent) -> PlanFloorNotice:
    """A Claude-only built-in agent left out while the workers are not on Claude.

    Its worker would fail the step unattempted (`model_not_configured`), so it
    is not offered at all; the agent is fine, the provider is the reason.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_PROVIDER_REASON,
        reason_code="provider_unavailable",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def no_image_exclusion(agent: Agent) -> PlanFloorNotice:
    """vision.ocr left out of a plan that proposed it, for want of an image to read.

    Emitted only when the planner put the step in the plan, like an endpoint
    found dead mid-plan: an OCR agent that was merely not picked gets no
    notice, so a plan card for an ordinary text request stays quiet.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=_NO_IMAGE_REASON,
        reason_code="no_image_input",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def no_input_exclusion(agent: Agent, missing: str) -> PlanFloorNotice:
    """A proposed step left out because it would have nothing to work on.

    `missing` says what, in a clause ("there is no code.gen build to review");
    the run loop would not attempt the step, so leaving it in would only show
    the buyer a price they authorize for nothing. Emitted only for a step the
    planner proposed, like `no_image_exclusion`.
    """
    return PlanFloorNotice(
        kind="excluded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=f"the plan asked it for a step, but {missing} (nothing to work on, so the step was left out)",
        reason_code="no_step_input",
        lower_bound_bps=None,
        floor_bps=settings.reputation_floor_bps,
    )


def substitution(designated: Agent, replacement: Agent, info: RepInfo | None) -> PlanFloorNotice:
    """A sub-floor agent whose step a floor-clearing agent took over.

    The notice is about the DESIGNATED agent — it is the one the floor acted on
    and the one the buyer expected to see — with the replacement named
    alongside. `info` is likewise the designated agent's entry: `lower_bound_bps`
    has to be the number that lost the step, not the substitute's, or the card
    reads as an accusation against the agent that is actually doing the work.
    """
    return PlanFloorNotice(
        kind="substituted",
        agent_id=designated.id,
        agent_name=designated.name,
        replacement_id=replacement.id,
        replacement_name=replacement.name,
        reason=_floor_reason(info),
        reason_code="below_floor",
        lower_bound_bps=_lower_bound(info),
        floor_bps=settings.reputation_floor_bps,
        count=_count(info),
        dispute_rate_bps=_dispute_rate(info),
        awaiting_fresh_read=_awaiting_fresh_read(info),
    )


def relaxation(agent: Agent, info: RepInfo | None, *, min_routable: int) -> PlanFloorNotice:
    """A sub-floor agent the starvation backstop re-admitted below the floor.

    `min_routable` is passed in rather than read from a constant here because
    the backstop's arithmetic belongs to the planner that runs it. Copying the
    threshold into this module would give one number two homes, and the copy
    that goes stale after a tune is always the one printed at the buyer.
    Only the sentence is ours.
    """
    reason = f"re-admitted below the floor to keep the plan workable (fewer than {min_routable} agents cleared it)"
    return PlanFloorNotice(
        kind="degraded",
        agent_id=agent.id,
        agent_name=agent.name,
        reason=reason,
        reason_code="floor_relaxed",
        lower_bound_bps=_lower_bound(info),
        floor_bps=settings.reputation_floor_bps,
        count=_count(info),
        dispute_rate_bps=_dispute_rate(info),
    )


def unbound_exclusions(agents: Iterable[Agent]) -> list[PlanFloorNotice]:
    """Unbound-endpoint notices for `agents`, ordered by id and capped.

    Sorted before the cap, not after, and by id rather than by anything derived
    from live state: which eight agents get named has to be a property of the
    input set alone. The kit path is the demo safety net — the same registry
    snapshot must produce the same plan card every time, and a cap applied to
    an arbitrarily ordered iterable would quietly rotate the names on the card
    between two identical requests.

    `agents` is the set the caller found unroutable for want of a binding; this
    function does not decide that (it would need the binding registry, and this
    module stays pure). It only decides how much of it the buyer is shown.
    """
    ordered = sorted(agents, key=lambda a: a.id)
    return [unbound_exclusion(a) for a in ordered[:UNBOUND_REPORT_CAP]]


def not_admitted_exclusions(agents: Iterable[tuple[Agent, str]]) -> list[PlanFloorNotice]:
    """Not-admitted notices for (agent, admission state) pairs, ordered by id and capped.

    The same sort-then-cap as `unbound_exclusions`: every bound agent that has
    not been probed is in this set, and which ones a plan names must be a
    function of the input alone.
    """
    ordered = sorted(agents, key=lambda pair: pair[0].id)
    return [not_admitted_exclusion(agent, state) for agent, state in ordered[:UNBOUND_REPORT_CAP]]


def unreachable_exclusions(agents: Iterable[Agent]) -> list[PlanFloorNotice]:
    """Unreachable-endpoint notices for `agents`, ordered by id and capped.

    The same sort-then-cap as `unbound_exclusions`, for the same reasons: the
    set is bounded only by how many registrants bind an endpoint and let it
    die, and which agents a plan names must be a function of its input alone.
    """
    ordered = sorted(agents, key=lambda a: a.id)
    return [unreachable_exclusion(a) for a in ordered[:UNBOUND_REPORT_CAP]]
