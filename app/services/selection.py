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
    return (max(0.0, centre - half), min(1.0, centre + half))


def wilson_lower(successes: float, n: float, z: float = Z) -> float:
    """The Wilson lower bound: the rate the evidence supports at worst."""
    return wilson_interval(successes, n, z)[0]


def wilson_upper(successes: float, n: float, z: float = Z) -> float:
    """The Wilson upper bound: the rate the evidence cannot rule out."""
    return wilson_interval(successes, n, z)[1]
