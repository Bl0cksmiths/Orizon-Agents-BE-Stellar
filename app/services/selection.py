"""Selection score and per-role shortlist (S2-13, ADR 0018 "Selection").

Every agent that could take a step gets one score from measured evidence:
its reputation, its delivery record, its upheld disputes, its speed and its
price. Each signal enters as a cautious bound, so an agent with little
evidence cannot outrank a proven one on luck (SOW §7.1: "lower-bound
statistics"), and quality enters as the routing floor's own number, so the
same statistic drives the floor and the rank (CANON §8).

Selection changes routing only. Nothing here writes to the registry, the
agent listing or any agent's record.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, date, datetime
from typing import Any, Literal

from .. import money
from ..agents.roles import GENERAL_ROLE, ROLES, roles_for
from ..config import settings
from ..schemas import Agent
from . import admission, agent_metrics, platform_treasury, reputation_svc
from .admission import AdmissionRecord
from .agent_metrics import AgentMetrics

logger = logging.getLogger(__name__)

# The routing floor's z (≈84 % one-sided), so every bound in the score is
# taken at one confidence level.
Z = reputation_svc.WILSON_Z


def wilson_interval(successes: float, n: float, z: float = Z) -> tuple[float, float]:
    """The Wilson score interval for `successes` out of `n` trials.

    `successes` is clamped into [0, n]: an upheld dispute can stay inside the
    metric window after the settle it disputes has left it, so more successes
    than trials is real data, and unclamped it takes the square root of a
    negative number. No trials says nothing: (0, 1). The bounds are clamped
    to [0, 1] against rounding at the edges.
    """
    if not (math.isfinite(successes) and math.isfinite(n) and math.isfinite(z)):
        raise ValueError("a Wilson bound needs finite counts")
    if n <= 0:
        return (0.0, 1.0)
    s = min(max(successes, 0.0), n)
    p = s / n
    z2 = z * z
    denominator = 1.0 + z2 / n
    centre = (p + z2 / (2.0 * n)) / denominator
    half = z * math.sqrt(p * (1.0 - p) / n + z2 / (4.0 * n * n)) / denominator
    # At p = 0 the lower bound is exactly 0, and at p = 1 the upper bound is
    # exactly 1; computed, either can land one ulp inside, and two equal
    # records would then rank apart on float noise.
    lower = 0.0 if s == 0.0 else max(0.0, centre - half)
    upper = 1.0 if s == n else min(1.0, centre + half)
    return (lower, upper)


def wilson_lower(successes: float, n: float, z: float = Z) -> float:
    """The Wilson lower bound: the rate the evidence supports at worst."""
    return wilson_interval(successes, n, z)[0]


def wilson_upper(successes: float, n: float, z: float = Z) -> float:
    """The Wilson upper bound: the rate the evidence cannot rule out."""
    return wilson_interval(successes, n, z)[1]


# ── The composite score (CANON §8) ──────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Weights:
    quality: float
    reliability: float
    dispute: float
    speed: float
    value: float


# Quality, reliability, freedom from upheld disputes, speed and value.
WEIGHTS = Weights(quality=0.40, reliability=0.25, dispute=0.15, speed=0.10, value=0.10)

# Pseudo-counts that every agent starts with, so a bound is never taken on
# nothing and the first outcome moves it only part of the way. Reliability:
# 3 deliveries of 4 dispatches (lower bound 0.500 with no evidence). Disputes:
# 0.5 upheld of 10 settled jobs (upper bound 0.168 with no evidence).
RELIABILITY_PRIOR = (3.0, 1.0)  # (pseudo-delivered, pseudo-failed)
DISPUTE_PRIOR = (0.5, 9.5)  # (pseudo-upheld, pseudo-clean)

# Speed is timed against one reference deadline for every executor, built-in
# or external (SOW §4.1 D3: no built-in preference), and shrinks toward 0 with
# this many pseudo-deliveries: no evidence of speed is worth nothing, and one
# more delivery never lowers the score.
SPEED_REFERENCE_MS = 100_000
SPEED_PRIOR_SAMPLES = 4.0

# Added to both sides of the price ratio, so a near-free price cannot divide
# every other candidate's value by thousands.
VALUE_FLOOR_STROOPS = 100_000


def _non_negative(name: str, value: int) -> None:
    if value < 0:
        raise ValueError(f"{name} cannot be negative")


@dataclass(frozen=True, slots=True)
class Components:
    """The five signals behind one score, each in [0, 1].

    Kept unrounded: the score is rounded once, from these, so a display copy
    rounded to bps can never move it.
    """

    quality_lb: float  # the routing floor's lower bound (OD-B1), as a rate
    reliability_lb: float  # Wilson lower bound on delivered / counted dispatches
    dispute_ub: float  # Wilson upper bound on upheld disputes / settled jobs
    speed: float  # shrunk 1 - p90 / SPEED_REFERENCE_MS
    value: float  # cheapest floor-clearing price in the role / this price

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if not (math.isfinite(value) and 0.0 <= value <= 1.0):
                raise ValueError(f"{f.name} must be a finite rate in [0, 1]")


def quality_lb(rep: reputation_svc.RepInfo | None) -> float:
    """The routing floor's own statistic, as a rate (OD-B1).

    With no reputation read at all, the cold-start bound a prior-only agent is
    floored on (5677 bps at the shipped settings), read from the live settings
    on every call. Never `lower_bound_bps(prior, prior_weight)`: that counts
    the prior's mass twice and gives 6065.
    """
    if rep is None:
        return reputation_svc.cold_start_margin().lower_bound_bps / 10_000
    return rep.lower_bound_bps / 10_000


def reliability_lb(delivered: int, failed: int) -> float:
    """Lower bound on the share of counted dispatches the agent delivered.

    `failed` counts only the failures that are the agent's to own (S2-11's
    counted classes); the caller leaves the rest out.
    """
    _non_negative("delivered", delivered)
    _non_negative("failed", failed)
    pseudo_delivered, pseudo_failed = RELIABILITY_PRIOR
    return wilson_lower(delivered + pseudo_delivered, delivered + failed + pseudo_delivered + pseudo_failed)


def dispute_ub(upheld: int, settled_jobs: int) -> float:
    """Upper bound on the share of settled jobs with an upheld dispute.

    Upheld can exceed settled inside one window (a settle ages out before its
    dispute does); the Wilson bound clamps it rather than failing.
    """
    _non_negative("upheld", upheld)
    _non_negative("settled_jobs", settled_jobs)
    pseudo_upheld, pseudo_clean = DISPUTE_PRIOR
    return wilson_upper(upheld + pseudo_upheld, settled_jobs + pseudo_upheld + pseudo_clean)


def speed_term(delivered: int, p90_ms: int | None) -> float:
    """1 - p90 / the reference deadline, shrunk toward 0 by the number of deliveries.

    No delivery or no p90 is no evidence of speed: 0, the same as the prior.
    """
    _non_negative("delivered", delivered)
    if p90_ms is None or delivered == 0:
        return 0.0
    _non_negative("p90_ms", p90_ms)
    raw = min(max(1.0 - p90_ms / SPEED_REFERENCE_MS, 0.0), 1.0)
    return delivered * raw / (delivered + SPEED_PRIOR_SAMPLES)


def value_term(price_stroops: int, role_min_stroops: int) -> float:
    """The cheapest floor-clearing price in the role, over this agent's price; at most 1.

    Integer stroops on both sides (never float prices). A role minimum above
    this price, which happens when the cheaper agent is the one that missed the
    floor, is still worth 1.
    """
    _non_negative("price_stroops", price_stroops)
    _non_negative("role_min_stroops", role_min_stroops)
    return min(1.0, (role_min_stroops + VALUE_FLOOR_STROOPS) / (price_stroops + VALUE_FLOOR_STROOPS))


def score_bps(c: Components) -> int:
    """The composite score in bps, an integer in [0, 10 000], rounded once."""
    w = WEIGHTS
    raw = (
        w.quality * c.quality_lb
        + w.reliability * c.reliability_lb
        + w.dispute * (1.0 - c.dispute_ub)
        + w.speed * c.speed
        + w.value * c.value
    )
    return max(0, min(10_000, round(raw * 10_000)))


def prior_components() -> Components:
    """An agent with no evidence of any kind, alone in its role."""
    return Components(
        quality_lb=quality_lb(None),
        reliability_lb=reliability_lb(0, 0),
        dispute_ub=dispute_ub(0, 0),
        speed=speed_term(0, None),
        value=1.0,
    )


def prior_score_bps() -> int:
    """What an agent with no evidence scores (5768 at the shipped settings)."""
    return score_bps(prior_components())


# ── Signals from stored metrics (S2-12) ─────────────────────────────────────


def counted_failures(m: AgentMetrics) -> int:
    """The failures that are the agent's own: S2-11's `COUNTED_FAILURES`, the same set demotion judges.

    `unclassified` (possibly our own bug) and any class S2-11 does not know
    are left out of both sides of the reliability ratio.
    """
    return sum(n for cls, n in m.fail_by_class.items() if cls in admission.COUNTED_FAILURES)


def components(quality: float, m: AgentMetrics | None, *, value: float) -> Components:
    """The five terms for one agent, from its quality rate, its metrics row and its value term.

    No row, or a row never derived (`updated_at == 0`, all zeros), is no
    evidence: the reliability, dispute and speed priors.
    """
    if m is None:
        return Components(quality, reliability_lb(0, 0), dispute_ub(0, 0), speed_term(0, None), value)
    return Components(
        quality_lb=quality,
        reliability_lb=reliability_lb(m.delivered, counted_failures(m)),
        dispute_ub=dispute_ub(m.upheld_disputes, m.settled_jobs),
        speed=speed_term(m.delivered, m.p90_ms),
        value=value,
    )


def price_stroops(agent: Agent) -> int | None:
    """The agent's price as integer stroops; None when the ledger could not hold it (never coerced)."""
    try:
        return money.to_stroops(agent.price)
    except money.MoneyError:
        return None


def _bps(rate: float) -> int:
    return round(rate * 10_000)


def metrics_record(m: AgentMetrics | None, c: Components, *, verdict: Verdict, quality_known: bool = True) -> Metrics:
    """The candidate's measured record: the raw counts, then each term in bps (display copies)."""
    delivered = m.delivered if m is not None else 0
    failed = counted_failures(m) if m is not None else 0
    counted = delivered + failed
    return Metrics(
        dispatches=m.dispatches if m is not None else 0,
        delivered=delivered,
        counted_failures=failed,
        delivered_bps=delivered * 10_000 // counted if counted else None,
        p90_ms=m.p90_ms if m is not None else None,
        upheld_disputes=m.upheld_disputes if m is not None else 0,
        settled_jobs=m.settled_jobs if m is not None else 0,
        settled_stroops=m.settled_stroops if m is not None else 0,
        dispute_ub_bps=_bps(c.dispute_ub),
        quality_lb_bps=_bps(c.quality_lb) if quality_known else None,
        reliability_lb_bps=_bps(c.reliability_lb),
        speed_bps=_bps(c.speed),
        value_bps=_bps(c.value),
        verdict=verdict,
    )


# ── The candidate record (CANON §4 `selection_records.candidates`) ──────────

# Why a candidate is not on its role's shortlist. Gates first, in the order
# they are applied (the first that holds is the reason), then the two the
# shortlist itself decides. `routing_off` comes before every other gate: in
# Week 1 an external agent is scored for the report only (S2-24 swaps it for
# ROUTING_MODE). Named apart from `schemas.ExclusionReason`, the plan card's
# floor vocabulary, which spells its codes differently.
SelectionExclusion = Literal[
    "routing_off",
    "unpriced",
    "not_admitted",
    "demoted",
    "canary_cap",
    "unreachable",
    "evidence_unavailable",
    "below_floor",
    "owner_cap",
    "not_shortlisted",
]
EXCLUSIONS: tuple[SelectionExclusion, ...] = (
    "routing_off",
    "unpriced",
    "not_admitted",
    "demoted",
    "canary_cap",
    "unreachable",
    "evidence_unavailable",
    "below_floor",
    "owner_cap",
    "not_shortlisted",
)

# Where the quality term came from: a fresh read; reputation_svc's own
# last-known read (`stale`, real evidence, scored as fresh); this module's
# last quality verdict for a degraded read (`cached`); the cold-start prior
# for a built-in nobody could read (`prior`); a read a landed rating has made
# obsolete (`superseded`); or nothing usable at all (`unavailable`).
Verdict = Literal["fresh", "stale", "cached", "prior", "superseded", "unavailable"]


@dataclass(frozen=True, slots=True)
class Metrics:
    """The measured record behind one candidate's score, JSON-safe integers.

    The raw counts first (S2-12's `agent_metrics` over its 30-day window),
    then each score term in bps. `delivered_bps` is over counted dispatches,
    the reliability bound's own denominator; None with none. The bps terms
    are display copies, rounded after the score was taken from the unrounded
    rates. `quality_lb_bps` is None when no quality verdict was usable.
    """

    dispatches: int
    delivered: int
    counted_failures: int
    delivered_bps: int | None
    p90_ms: int | None
    upheld_disputes: int
    settled_jobs: int
    settled_stroops: int
    dispute_ub_bps: int
    quality_lb_bps: int | None
    reliability_lb_bps: int
    speed_bps: int
    value_bps: int
    verdict: Verdict


@dataclass(frozen=True, slots=True)
class Candidate:
    """One agent in one role, scored and judged (CANON §4, plus `role`, `owner`, `admission`, `rank`).

    `eligible` means the agent passed every gate and the owner cap, so it could
    be routed to if its role's list had room; `exclusion` says why it is not
    on the list (`not_shortlisted` for an eligible one past the cut). `rank` is
    its place among the role's gate-passing candidates, 1-based, whether
    shortlisted or not; None for one a gate stopped. `score_bps` and
    `lower_bound_bps` are None only when no quality verdict was usable.
    """

    agent_id: str
    role: str
    owner: str
    admission: str  # "built_in", an admission state, "off" or "unknown"
    score_bps: int | None
    lower_bound_bps: int | None
    smoothed_bps: int | None
    metrics: Metrics
    eligible: bool
    exclusion: SelectionExclusion | None = None
    exploration: bool = False
    rank: int | None = None

    def __post_init__(self) -> None:
        if not self.eligible and self.exclusion in (None, "not_shortlisted"):
            raise ValueError(f"{self.agent_id}: an ineligible candidate needs a gate exclusion")
        if self.eligible and self.exclusion not in (None, "not_shortlisted"):
            raise ValueError(f"{self.agent_id}: an eligible candidate cannot carry exclusion {self.exclusion!r}")
        if self.exploration and not self.eligible:
            raise ValueError(f"{self.agent_id}: only an eligible candidate can fill the exploration slot")

    @property
    def counted_dispatches(self) -> int:
        """Dispatches that count toward its record: delivered plus the failures it owns."""
        return self.metrics.delivered + self.metrics.counted_failures

    def rank_key(self) -> tuple[int, int, str]:
        """(-score, -smoothed, id): the one ranking rule, here and at every orchestrator site.

        The smoothed mean breaks score ties, so with no metrics yet the order
        is the one the planner always used; the id makes it total.
        """
        score = -1 if self.score_bps is None else self.score_bps
        smoothed = -1 if self.smoothed_bps is None else self.smoothed_bps
        return (-score, -smoothed, self.agent_id)

    def to_record(self) -> dict[str, Any]:
        """The CANON `candidates` element: `score` and `lower_bound`, money as a decimal string."""
        metrics = asdict(self.metrics)
        metrics["settled_stroops"] = str(self.metrics.settled_stroops)
        return {
            "agent_id": self.agent_id,
            "role": self.role,
            "owner": self.owner,
            "admission": self.admission,
            "score": self.score_bps,
            "lower_bound": self.lower_bound_bps,
            "metrics": metrics,
            "eligible": self.eligible,
            "exclusion": self.exclusion,
            "exploration": self.exploration,
            "rank": self.rank,
        }


# ── The per-role shortlist ──────────────────────────────────────────────────

# The measured places on a role's shortlist; EXPLORATION_SLOTS trial places
# follow them.
SHORTLIST_N = 6


@dataclass(frozen=True, slots=True)
class RoleShortlist:
    """One role's shortlist: who may be offered, in rank order (exploration last), and everyone else."""

    role: str
    shortlisted: tuple[Candidate, ...]
    excluded: tuple[Candidate, ...]  # by exclusion (gate order), then rank key


def exploration_hash(role: str, agent_id: str, day: date) -> str:
    """The exploration draw: deterministic for one day and candidate set, rotating across days."""
    return hashlib.sha256(f"{role}:{agent_id}:{day.isoformat()}".encode()).hexdigest()


def owner_limit(n: int, owner_share_cap: float) -> int:
    """The most places one owner may hold on a list of `n`: the share, rounded down, never under one."""
    return max(1, math.floor(owner_share_cap * n))


def _explores(c: Candidate) -> bool:
    """A canary agent with too little counted evidence for S2-11 to judge it yet."""
    return c.admission == "canary" and c.counted_dispatches < admission.DEMOTE_MIN_DISPATCHES


def shortlist(
    role: str,
    candidates: Iterable[Candidate],
    *,
    n: int = SHORTLIST_N,
    exploration_slots: int,
    owner_share_cap: float,
    day: date,
) -> RoleShortlist:
    """The role's `n` best by `Candidate.rank_key`, one owner capped, then up to `exploration_slots` trials.

    Pure: the result depends on the candidate set alone, never on its order,
    the clock (the UTC day is a parameter) or chance. A candidate a gate
    stopped passes through unranked. Every gate-passing candidate is ranked,
    shortlisted or not. The owner cap is taken greedily in rank order, so an
    owner keeps its best; it binds the exploration slot too. The slot goes to
    canary agents below S2-11's evidence threshold that missed the measured
    places, lowest `exploration_hash` first.
    """
    pool = list(candidates)
    seen: set[str] = set()
    for c in pool:
        if c.role != role:
            raise ValueError(f"{c.agent_id} is a candidate in role {c.role!r}, not {role!r}")
        if c.agent_id in seen:
            raise ValueError(f"{c.agent_id} appears twice in role {role!r}")
        seen.add(c.agent_id)

    gated_out = [c for c in pool if not c.eligible]
    in_order = sorted((c for c in pool if c.eligible), key=Candidate.rank_key)
    ranked = [replace(c, rank=i) for i, c in enumerate(in_order, 1)]

    limit = owner_limit(n, owner_share_cap)
    held: dict[str, int] = {}
    chosen: list[Candidate] = []
    capped: list[Candidate] = []
    rest: list[Candidate] = []
    for c in ranked:
        if len(chosen) >= n:
            rest.append(c)
        elif held.get(c.owner, 0) >= limit:
            capped.append(replace(c, eligible=False, exclusion="owner_cap"))
        else:
            held[c.owner] = held.get(c.owner, 0) + 1
            chosen.append(c)

    explorers: list[Candidate] = []
    draw = sorted((c for c in rest if _explores(c)), key=lambda c: (exploration_hash(role, c.agent_id, day), c.rank))
    for c in draw:
        if len(explorers) >= exploration_slots:
            break
        if held.get(c.owner, 0) >= limit:
            continue
        held[c.owner] = held.get(c.owner, 0) + 1
        explorers.append(replace(c, exploration=True))

    explored = {c.agent_id for c in explorers}
    passed_over = [replace(c, exclusion="not_shortlisted") for c in rest if c.agent_id not in explored]
    excluded = sorted(
        gated_out + capped + passed_over,
        key=lambda c: (EXCLUSIONS.index(c.exclusion) if c.exclusion is not None else len(EXCLUSIONS), c.rank_key()),
    )
    return RoleShortlist(role=role, shortlisted=tuple(chosen + explorers), excluded=tuple(excluded))


# ── Scoring every agent into its roles ──────────────────────────────────────

# The owner a built-in's places count against when the team register names no
# single treasury, and the one every external with no recorded owner shares:
# an owner that cannot be told apart is capped as one, never let through.
TREASURY_OWNER = "treasury"
UNKNOWN_OWNER = "unknown"


@dataclass(frozen=True, slots=True)
class SelectionInputs:
    """What one decompose read for selection, beside the reputation snapshot.

    `metrics`: S2-12's rows by agent (missing = no evidence yet). `admission`:
    S2-11's rows for the externals a plan may use; None when that read failed,
    which fails every external closed. `unreachable`: agents a live check has
    found dead (the decompose's routable set already leaves them out).
    """

    metrics: Mapping[str, AgentMetrics] = field(default_factory=dict)
    admission: Mapping[str, AdmissionRecord] | None = field(default_factory=dict)
    unreachable: frozenset[str] = frozenset()


EMPTY = SelectionInputs()


@dataclass(frozen=True, slots=True)
class _Quality:
    """The quality verdict a candidate is scored and floored on."""

    lower_bound_bps: int
    smoothed_bps: int
    verdict: Verdict

    def clears_floor(self) -> bool:
        # `passes_floor`'s rule: a superseded read never clears, whatever its number.
        return self.verdict != "superseded" and self.lower_bound_bps >= settings.reputation_floor_bps


def _prior_quality() -> _Quality:
    return _Quality(reputation_svc.cold_start_margin().lower_bound_bps, settings.reputation_prior_bps, "prior")


# ── The last quality verdict (OD-B5, amended) ───────────────────────────────
#
# When a reputation read degrades (the RPC missed), an agent is judged on the
# last quality verdict a real read gave it, if that is under a day old. Only
# the verdict is kept — never a candidate — so admission, eligibility and
# rank are judged afresh every time. Written only from fresh or stale reads,
# in sorted-id order (so which entries the bound evicts depends on the agent
# set, never the registry's order), and dropped the moment a rating lands.

VERDICT_TTL_SECONDS = 86_400.0
VERDICT_CACHE_MAX = 2_048


@dataclass(frozen=True, slots=True)
class CachedVerdict:
    lower_bound_bps: int
    smoothed_bps: int
    read_at: float


_last_verdicts: OrderedDict[str, CachedVerdict] = OrderedDict()


def _remember(agent_id: str, q: _Quality, now: float) -> None:
    _last_verdicts.pop(agent_id, None)
    _last_verdicts[agent_id] = CachedVerdict(q.lower_bound_bps, q.smoothed_bps, now)
    while len(_last_verdicts) > VERDICT_CACHE_MAX:
        _last_verdicts.popitem(last=False)


def cached_verdict(agent_id: str, *, now: float) -> CachedVerdict | None:
    """The agent's last quality verdict from a real read, if under VERDICT_TTL_SECONDS old."""
    cached = _last_verdicts.get(agent_id)
    if cached is None or now - cached.read_at > VERDICT_TTL_SECONDS:
        return None
    return cached


def clear_verdicts() -> None:
    """Forget every cached verdict."""
    _last_verdicts.clear()


def evict_verdict(agent_id: str) -> None:
    """Forget one agent's cached verdict: a rating has landed, so it describes an agent the ledger has moved.

    Without this, a rating followed by an RPC outage would judge the agent on
    its pre-rating bound for up to a day. Cheap and non-blocking, as
    `reputation_svc.on_change` requires of a listener.
    """
    _last_verdicts.pop(agent_id, None)


# Registered once, here: `on_change` neither deduplicates nor unsubscribes,
# so a call anywhere else would stack a listener per call.
reputation_svc.on_change(evict_verdict)


def reset() -> None:
    """Drop all of this module's process state (tests): the verdict cache and the coverage reading."""
    global _coverage
    clear_verdicts()
    _coverage = None


def _quality(rep: reputation_svc.RepInfo | None, *, agent_id: str, built_in: bool, now: float) -> _Quality | None:
    """The quality verdict for one read, or None when there is none to stand on (OD-B5).

    Superseded is tested first, before stale and before the cache: a
    superseded read is always stale, and a landed rating (an upheld dispute
    above all) has made its number obsolete, so it is neither scored as
    evidence, nor cached, nor replaced from the cache. A built-in keeps it and
    fails the floor, as `passes_floor` makes it; an external has no evidence.
    A degraded read (or none) takes the cached verdict when there is one; else
    the prior for a built-in, which we run and which must not empty every plan
    during an RPC blip, and no evidence for an external. A stale read is
    reputation_svc's last-known evidence and counts as fresh.
    """
    if rep is not None and rep.superseded:
        return _Quality(rep.lower_bound_bps, rep.smoothed_bps, "superseded") if built_in else None
    if rep is None or rep.degraded:
        cached = cached_verdict(agent_id, now=now)
        if cached is not None:
            return _Quality(cached.lower_bound_bps, cached.smoothed_bps, "cached")
        return _prior_quality() if built_in else None
    q = _Quality(rep.lower_bound_bps, rep.smoothed_bps, "stale" if rep.stale else "fresh")
    _remember(agent_id, q, now)
    return q


def _treasury_owner() -> str:
    try:
        return platform_treasury.treasury_address() or TREASURY_OWNER
    except platform_treasury.TreasuryError:
        return TREASURY_OWNER


def _admission_label(agent_id: str, inputs: SelectionInputs) -> str:
    """An external's admission state for the record: from this decompose's read, never a live lookup."""
    if not settings.admission_enabled:
        return "off"
    if inputs.admission is None:
        return "unknown"
    row = inputs.admission.get(agent_id)
    # No row: bound but never admitted, as S2-11's execute gate reads it.
    return row.state if row is not None else "bound"


def _has_canary_room(row: AdmissionRecord | None, day: date) -> bool:
    """S2-11's rule (`take_canary_slot`): a count from an EARLIER day is spent; one from today or later counts.

    Monotone in the day, never "a different day", so a row another instance
    stamped a day ahead of this clock is not read as a fresh allowance.
    """
    if row is None or row.canary_day is None or row.canary_day < day:
        return True
    return row.canary_steps_today < settings.canary_steps_per_day


@dataclass(frozen=True, slots=True)
class _Judged:
    agent: Agent
    owner: str
    admission: str
    price: int | None
    quality: _Quality | None
    exclusion: SelectionExclusion | None


def _judge(
    agent: Agent,
    rep: reputation_svc.RepInfo | None,
    inputs: SelectionInputs,
    *,
    now: float,
    day: date,
    treasury: str,
) -> _Judged:
    """Run one agent through the gates in `EXCLUSIONS` order; the first that holds is its exclusion."""
    built_in = platform_treasury.is_built_in(agent.id)
    owner = treasury if built_in else (agent.owner or UNKNOWN_OWNER)
    label = "built_in" if built_in else _admission_label(agent.id, inputs)
    price = price_stroops(agent)
    quality = _quality(rep, agent_id=agent.id, built_in=built_in, now=now)

    exclusion: SelectionExclusion | None = None
    if not built_in and not settings.planner_route_external:
        exclusion = "routing_off"
    elif price is None:
        exclusion = "unpriced"
    elif label == "demoted":
        exclusion = "demoted"
    elif label not in ("built_in", "off") and label not in admission.ROUTABLE_STATES:
        exclusion = "not_admitted"
    elif (
        label == "canary" and inputs.admission is not None and not _has_canary_room(inputs.admission.get(agent.id), day)
    ):
        exclusion = "canary_cap"
    elif agent.id in inputs.unreachable:
        exclusion = "unreachable"
    elif quality is None:
        exclusion = "evidence_unavailable"
    elif not quality.clears_floor():
        exclusion = "below_floor"
    return _Judged(agent, owner, label, price, quality, exclusion)


def _utc_day(now: float) -> date:
    return datetime.fromtimestamp(now, UTC).date()


def score_all(
    agents: Iterable[Agent],
    reps: Mapping[str, reputation_svc.RepInfo],
    inputs: SelectionInputs = EMPTY,
    *,
    now: float | None = None,
    day: date | None = None,
) -> dict[str, list[Candidate]]:
    """Every agent as a candidate in each of its roles, scored and gated, before any shortlist.

    Roles in `ROLES` order, then `GENERAL_ROLE`; candidates by id. The value
    term's role minimum is over the role's candidates that passed every gate,
    the floor included (amended 18 Dec), so neither an agent below the floor
    nor one the decompose never sees can rescale everyone else; with none, 1.
    """
    at = time.time() if now is None else now
    today = day or _utc_day(at)
    treasury = _treasury_owner()
    pool = {a.id: a for a in sorted(agents, key=lambda a: a.id)}
    judged = [_judge(a, reps.get(a.id), inputs, now=at, day=today, treasury=treasury) for a in pool.values()]

    role_min: dict[str, int] = {}
    for j in judged:
        if j.exclusion is None and j.price is not None:
            for role in roles_for(j.agent):
                role_min[role] = min(role_min.get(role, j.price), j.price)

    by_role: dict[str, list[Candidate]] = {role: [] for role in (*ROLES, GENERAL_ROLE)}
    for j in judged:
        for role in roles_for(j.agent):
            by_role[role].append(_candidate(j, role, role_min.get(role), inputs))
    return {role: cands for role, cands in by_role.items() if cands}


def _candidate(j: _Judged, role: str, role_min: int | None, inputs: SelectionInputs) -> Candidate:
    if j.price is None:
        value = 0.0
    elif role_min is None:
        value = 1.0
    else:
        value = value_term(j.price, role_min)
    row = inputs.metrics.get(j.agent.id)
    q = j.quality
    c = components(q.lower_bound_bps / 10_000 if q is not None else 0.0, row, value=value)
    return Candidate(
        agent_id=j.agent.id,
        role=role,
        owner=j.owner,
        admission=j.admission,
        score_bps=score_bps(c) if q is not None else None,
        lower_bound_bps=q.lower_bound_bps if q is not None else None,
        smoothed_bps=q.smoothed_bps if q is not None else None,
        metrics=metrics_record(
            row, c, verdict=q.verdict if q is not None else "unavailable", quality_known=q is not None
        ),
        eligible=j.exclusion is None,
        exclusion=j.exclusion,
    )


def book(by_role: Mapping[str, Iterable[Candidate]]) -> dict[str, int]:
    """Each agent's best score across its roles: the one number every orchestrator ranking site sorts by."""
    best: dict[str, int] = {}
    for cands in by_role.values():
        for c in cands:
            if c.score_bps is not None and c.score_bps > best.get(c.agent_id, -1):
                best[c.agent_id] = c.score_bps
    return best


def scores_for(
    agents: Iterable[Agent],
    reps: Mapping[str, reputation_svc.RepInfo],
    inputs: SelectionInputs = EMPTY,
    *,
    now: float | None = None,
) -> dict[str, int]:
    """`book(score_all(...))`: agent id → selection score, for ranking."""
    return book(score_all(agents, reps, inputs, now=now))


def shortlists(
    agents: Iterable[Agent],
    reps: Mapping[str, reputation_svc.RepInfo],
    inputs: SelectionInputs = EMPTY,
    *,
    now: float | None = None,
    day: date | None = None,
) -> dict[str, RoleShortlist]:
    """Every role's shortlist for this registry and reputation snapshot (S2-23, S2-24).

    S2-24 calls it as `shortlists(registry.routable, reps)`, so every other
    argument has a default. A pure function of its arguments, the settings
    and the clock: the same snapshot on the same UTC day gives the same lists.
    """
    at = time.time() if now is None else now
    today = day or _utc_day(at)
    return {
        role: shortlist(
            role,
            cands,
            exploration_slots=settings.exploration_slots,
            owner_share_cap=settings.owner_share_cap,
            day=today,
        )
        for role, cands in score_all(agents, reps, inputs, now=at, day=today).items()
    }


# ── One decompose's reads and upkeep ────────────────────────────────────────

# The metrics read's bound. A cold serverless Postgres can take longer than
# this to wake; the plan then scores on the priors rather than wait for it.
LOAD_TIMEOUT_SECONDS = 2.0


async def load_metrics(
    agent_ids: Sequence[str], *, timeout: float = LOAD_TIMEOUT_SECONDS
) -> dict[str, AgentMetrics] | None:
    """The stored metrics rows for `agent_ids`, in one read; {} when there is nothing to read.

    Reads only, and never raises: a store that fails or does not answer within
    `timeout` gives None, so this decompose scores on the priors, logged, and
    the plan goes ahead. None and not {}: a failed read is not "no rows", and
    must not send every agent to `schedule_upkeep` while the store is down.
    Upkeep is `schedule_upkeep`'s, so a read-only caller writes nothing.
    """
    ids = sorted(set(agent_ids))
    if not ids:
        return {}
    try:
        return await asyncio.wait_for(agent_metrics.get_many(ids), timeout)
    except TimeoutError:
        logger.warning("selection: the metrics read took over %.1fs — this plan scores on the priors", timeout)
    except Exception as exc:
        logger.warning("selection: the metrics read failed (%s) — this plan scores on the priors", type(exc).__name__)
    return None


def schedule_upkeep(agent_ids: Iterable[str], rows: Mapping[str, AgentMetrics], *, now: float) -> None:
    """Ask S2-12 to refresh, in the background, every row missing, never derived or a day old. Never raises.

    Called from a decompose only, so rows are written on activity, never on a
    timer and never from the offline report.
    """
    due = sorted(
        a
        for a in set(agent_ids)
        if (row := rows.get(a)) is None
        or row.updated_at <= 0.0
        or now - row.updated_at > agent_metrics.STALE_AFTER_SECONDS
    )
    if not due:
        return
    try:
        agent_metrics.request_refresh(due)
    except Exception:
        logger.exception("selection: could not schedule a metrics refresh")


# ── Coverage, for /readiness (memory only) ──────────────────────────────────


@dataclass(frozen=True, slots=True)
class Coverage:
    """What the last decompose's selection covered (SOW §5.1: every routable agent has metrics and a rank)."""

    computed_at: float
    routable: int
    with_metrics: int  # routable agents with a derived metrics row
    ranked: int  # routable agents with a rank in at least one role
    roles: int  # roles with at least one shortlisted agent
    excluded_by_reason: dict[str, int]


_coverage: Coverage | None = None


def record_coverage(
    lists: Mapping[str, RoleShortlist],
    routable_ids: Iterable[str],
    rows: Mapping[str, AgentMetrics],
    *,
    now: float,
) -> None:
    """Keep what this decompose's selection covered, for `/readiness`. Memory only."""
    global _coverage
    routable = set(routable_ids)
    ranked: set[str] = set()
    reasons: dict[str, int] = {}
    for sl in lists.values():
        for c in (*sl.shortlisted, *sl.excluded):
            if c.rank is not None and c.agent_id in routable:
                ranked.add(c.agent_id)
            if c.exclusion is not None:
                reasons[c.exclusion] = reasons.get(c.exclusion, 0) + 1
    _coverage = Coverage(
        computed_at=now,
        routable=len(routable),
        with_metrics=sum(1 for a in routable if (row := rows.get(a)) is not None and row.updated_at > 0.0),
        ranked=len(ranked),
        roles=sum(1 for sl in lists.values() if sl.shortlisted),
        excluded_by_reason=dict(sorted(reasons.items())),
    )


def coverage() -> Coverage | None:
    """The last decompose's coverage; None before the first since boot."""
    return _coverage
