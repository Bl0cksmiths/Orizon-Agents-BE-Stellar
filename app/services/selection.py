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

import math
from dataclasses import asdict, dataclass, fields
from typing import Any, Literal

from . import reputation_svc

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
