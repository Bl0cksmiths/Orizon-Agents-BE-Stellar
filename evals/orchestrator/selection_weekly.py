"""The weekly selection report: REPORT.md, metrics.json, rows.jsonl and errors.jsonl (S2-25).

One folder per ISO week of the run date (`reports/selection/2027-W02/`), so
the Friday update can quote the SOW §6.3 rates with their Wilson intervals
and n, and next week's report can say what moved. A live run's folder is the
committed record; a harness check (oracle, null, or the app pipeline on
fakes) defaults to the git-ignored `runs/selection/` and says on its first
line that no model was called.

Model output is untrusted text in a public file, so a quoted reason is held
to one line, its table separators escaped, and cut short.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from . import cost
from .metrics import Rate
from .selection_dataset import SelCase
from .selection_eval import Graded, GradedPair, SelectionObs

REPORTS_DIR = Path(__file__).with_name("reports") / "selection"
RUNS_DIR = Path(__file__).with_name("runs") / "selection"

# Sprint 2's D1 (Mon 4 Jan 2027) and its length, for the title's "week N".
SPRINT_START = date(2027, 1, 4)
SPRINT_WEEKS = 4

# The SOW's two aims (§6.3), judged on the point estimate: "Reported (aim …)",
# so a miss is reported, never a failed run.
AIMS = {"order_invariance": 0.95, "better_scored": 0.90}
REASON_CHARS = 160

_WEEK = re.compile(r"^\d{4}-W\d{2}$")
# (rate key, label, aim column, met column): the report's metric table, in order.
_TABLE = (
    ("order_invariance", "Same request, steps reordered → same agents", "≥ 95%", True),
    ("better_scored", "At equal fit, the better-scored agent chosen", "≥ 90%", True),
    ("better_scored_built_in", " · built-in was better", "", False),
    ("better_scored_operator", " · operator was better", "", False),
    ("fit", "Fit over score (distractor avoided)", "reported", False),
    ("candidate_order", "Candidate order swapped → same agents (control)", "reported", False),
)
_HYGIENE = (
    ("on_shortlist", "Raw picks on the role shortlist"),
    ("reason_present", "Reason present per step"),
)
# What "Changes since last week" compares, by label.
_TRACKED = {
    "order_invariance": "order-invariance",
    "better_scored": "better-scored",
    "fit": "fit over score",
    "candidate_order": "candidate order",
}


def utc_now() -> datetime:
    """The run's timestamp; the one clock this module reads, so a test can pin the week."""
    return datetime.now(UTC)


def iso_week(day: date) -> str:
    """`2027-W02`: the ISO 8601 week the run falls in."""
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def sprint_week(day: date) -> int | None:
    """Sprint 2's week number for `day`, or None outside the sprint."""
    days = (day - SPRINT_START).days
    return days // 7 + 1 if 0 <= days < 7 * SPRINT_WEEKS else None


def default_out(day: date, *, live: bool) -> Path:
    """Where a run writes when `--out` is not given: the committed reports for a live run, else `runs/`."""
    return (REPORTS_DIR if live else RUNS_DIR) / iso_week(day)


@dataclass(frozen=True)
class Production:
    """The deployed backend's counts for the week, from the owner's read-only queries.

    `steps`, `rows` and `external_steps` are seven daily counts summed: a plan's
    steps live in `stored_plans` for one day only, so coverage is counted daily
    (docs/runbooks/s2-25-e2e-two-external-agents.md). `external_agents` is one
    weekly distinct count over `selection_records`, which keeps 90 days.
    """

    steps: int
    rows: int
    external_steps: int
    external_agents: int

    @classmethod
    def read(cls, path: Path) -> Production:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise ValueError(f"{path}: not a readable JSON file ({e})") from e
        keys = {"steps", "rows", "external_steps", "external_agents"}
        if not isinstance(raw, dict) or set(raw) != keys:
            raise ValueError(f"{path}: must be an object of exactly {', '.join(sorted(keys))}")
        if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in raw.values()):
            raise ValueError(f"{path}: every count is a non-negative integer")
        if raw["rows"] > raw["steps"] or raw["external_steps"] > raw["steps"]:
            raise ValueError(f"{path}: rows and external_steps cannot exceed steps")
        return cls(**raw)


@dataclass(frozen=True)
class RunMeta:
    """What the header and metrics.json say about the run itself."""

    run_at: datetime  # UTC
    pipeline: str
    planner: str  # who planned: the model, or which harness check
    live: bool
    reps: int
    spend_usd: float
    cap_usd: float | None
    harness: str  # the commit the eval ran from
    main: str  # BE main's commit at the run
    command: str
    production: Production | None = None
    not_started: int = 0
    stopped: str | None = None


def _pct(rate: Rate) -> str:
    return "n = 0" if rate.value is None else f"{100 * rate.value:.1f}%"


def _ci(rate: Rate) -> str:
    ci = rate.ci
    return "—" if ci is None else f"{100 * ci[0]:.1f}–{100 * ci[1]:.1f}%"


def _met(key: str, rate: Rate) -> str:
    if rate.value is None:
        return "n/a"
    return "yes" if rate.value >= AIMS[key] else "no"


def _cell(text: str) -> str:
    """Untrusted text made safe for one table cell."""
    one_line = " ".join(text.split()).replace("|", "\\|")
    return one_line if len(one_line) <= REASON_CHARS else one_line[: REASON_CHARS - 1] + "…"


def _reason(o: SelectionObs, role: str) -> str:
    steps = (o.raw or {}).get("steps") or []
    for s in steps:
        if isinstance(s, dict) and s.get("role") == role:
            return _cell(str(s.get("reason") or ""))
    return ""


def _picks(picks: Mapping[str, str], roles: Iterable[str]) -> str:
    return ", ".join(f"{r}={picks.get(r, '-')}" for r in roles)


def _failures(graded: Graded) -> list[str]:
    lines = []
    for s in graded.singles:
        key = "better_scored" if s.case.kind == "better_scored" else "fit_over_score"
        if s.grade.get(key) == 0 and s.case.role is not None:
            got = s.obs.picks.get(s.case.role, "-")
            lines.append(
                f"| {s.case.id} | {s.obs.rep} | {s.case.kind} | {s.case.expect} | {got} | "
                f"{_reason(s.obs, s.case.role)} |"
            )
    for p in graded.pairs:
        if p.grade.get("same_agents") == 0:
            lines.append(_pair_failure(p))
    return lines


def _pair_failure(p: GradedPair) -> str:
    roles = sorted({r for r in (*p.first.picks, *p.second.picks) if p.first.picks.get(r) != p.second.picks.get(r)})
    reasons = "; ".join(filter(None, (_reason(p.second, r) for r in roles)))
    return (
        f"| {p.case.id} | {p.rep} | {p.case.kind} | {_picks(p.first.picks, roles)} | "
        f"{_picks(p.second.picks, roles)} | {_cell(reasons)} |"
    )


def _previous(out: Path, week: str) -> tuple[str, dict[str, Any]] | None:
    """The latest earlier week's metrics.json beside `out`, if there is one."""
    if not out.parent.is_dir():
        return None
    earlier = sorted(
        d.name
        for d in out.parent.iterdir()
        if d.is_dir() and _WEEK.match(d.name) and d.name < week and (d / "metrics.json").is_file()
    )
    if not earlier:
        return None
    return earlier[-1], json.loads((out.parent / earlier[-1] / "metrics.json").read_text(encoding="utf-8"))


def _changes(out: Path, week: str, rates: Mapping[str, Rate]) -> list[str]:
    prior = _previous(out, week)
    if prior is None:
        return ["None to compare: no earlier weekly report beside this one."]
    name, metrics = prior
    lines = [f"Against {name}:", ""]
    for key, label in _TRACKED.items():
        before = (metrics.get("rates") or {}).get(key) or {}
        now = rates[key]
        if before.get("value") is None or now.value is None:
            lines.append(f"- {label}: {_pct(now)} (was {'n = 0' if before.get('n') == 0 else 'not reported'})")
        else:
            delta = 100 * (now.value - before["value"])
            lines.append(f"- {label}: {100 * before['value']:.1f}% → {_pct(now)} ({delta:+.1f} points)")
    return lines


def _production(p: Production | None) -> list[str]:
    if p is None:
        return [
            "Not read for this run. The counts come from the owner's read-only query on `selection_records` "
            "(S2-24), passed in with `--production`."
        ]
    return [
        "| Measure | Count | Aim |",
        "|---|---|---|",
        f"| Plan steps with a selection record | {p.rows}/{p.steps} | aim 100% |",
        f"| Steps routed to outside agents | {p.external_steps}/{p.steps} | — |",
        f"| Outside agents chosen (distinct) | {p.external_agents} | — |",
    ]


def _title(day: date) -> str:
    week = sprint_week(day)
    suffix = f" (Sprint 2, week {week})" if week is not None else ""
    return f"# Selection evals — {iso_week(day)}{suffix}"


def render(out: Path, graded: Graded, meta: RunMeta) -> str:
    """REPORT.md for one run."""
    r = graded.rates
    day = meta.run_at.date()
    cap = f"cap {cost.usd(meta.cap_usd)}" if meta.cap_usd is not None else "no cap: nothing billed"
    lines = [_title(day), ""]
    if not meta.live:
        lines += [
            f"> Harness check (`--pipeline {meta.pipeline}`): no model was called. These numbers check the grader "
            "and the plumbing, not the planner's selection.",
            "",
        ]
    lines += [
        f"Planner {meta.planner} · harness {meta.harness} · BE main {meta.main} · "
        f"run {meta.run_at:%Y-%m-%d %H:%M} UTC · {meta.reps} reps · spend {cost.usd(meta.spend_usd)} ({cap})",
        "",
        "| Metric (SOW §6.3) | Result | Wilson 95% | n | Aim | Met |",
        "|---|---|---|---|---|---|",
    ]
    for key, label, aim, judged in _TABLE:
        met = _met(key, r[key]) if judged else ""
        lines.append(f"| {label} | {_pct(r[key])} | {_ci(r[key])} | {r[key].n} | {aim} | {met} |")
    for key, label in _HYGIENE:
        lines.append(f"| {label} | {_pct(r[key])} | | {r[key].n} | 100% | |")
    unused_bs = r["better_scored_role_used"].n - r["better_scored_role_used"].hits
    unused_fit = r["fit_role_used"].n - r["fit_role_used"].hits
    lines += [
        "",
        f"Plans that never used the labelled role (not counted as wrong picks): better-scored {unused_bs} of "
        f"{r['better_scored_role_used'].n}, fit {unused_fit} of {r['fit_role_used'].n}. "
        f"Order-invariance pairs with the same roles (no step dropped): {_pct(r['order_invariance_roles'])} "
        f"of {r['order_invariance_roles'].n}. Error rows (refused, cut off or unavailable; never scored): "
        f"{len(graded.errors)}. Calls not started: {meta.not_started}.",
    ]
    if meta.stopped:
        lines += ["", f"Stopped early: {meta.stopped}."]
    lines += ["", "### Production, this week (testnet, from selection_records)", "", *_production(meta.production)]
    failures = _failures(graded)
    lines += ["", "### Failures", ""]
    if failures:
        lines += ["| case | rep | kind | expected | got | reason given |", "|---|---|---|---|---|---|", *failures]
    else:
        lines.append("None.")
    lines += ["", "### Changes since last week", "", *_changes(out, iso_week(day), r)]
    lines += ["", "### Reproduce", "", "```", meta.command, "```", ""]
    return "\n".join(lines)


def _rate_json(rate: Rate) -> dict[str, Any]:
    ci = rate.ci
    return {"hits": rate.hits, "n": rate.n, "value": rate.value, "ci": list(ci) if ci is not None else None}


def _obs_json(o: SelectionObs, kind: str) -> dict[str, Any]:
    return {
        "case_id": o.case_id,
        "kind": kind,
        "variant": o.variant,
        "rep": o.rep,
        "order": o.order,
        "picks": o.picks,
        "roles": list(o.roles),
        "on_shortlist": o.on_shortlist,
        "reasons_present": o.reasons_present,
        "error": o.error,
        "cost_usd": o.cost_usd,
        "calls": [
            {
                "model": c.model,
                "served_by": c.served_by,
                "input_tokens": c.input_tokens,
                "output_tokens": c.output_tokens,
                "cache_read_input_tokens": c.cache_read_input_tokens,
                "cache_creation_input_tokens": c.cache_creation_input_tokens,
                "cost_usd": c.cost_usd,
                "stop_reason": c.stop_reason,
            }
            for c in o.calls
        ],
    }


def _jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def write(out: Path, cases: Iterable[SelCase], graded: Graded, meta: RunMeta) -> Path:
    """Write the four files into `out` and return REPORT.md's path."""
    kinds = {c.id: c.kind for c in cases}
    out.mkdir(parents=True, exist_ok=True)
    report = out / "REPORT.md"
    report.write_text(render(out, graded, meta), encoding="utf-8")
    metrics = {
        "week": iso_week(meta.run_at.date()),
        "sprint_week": sprint_week(meta.run_at.date()),
        "run_at": meta.run_at.isoformat(),
        "pipeline": meta.pipeline,
        "planner": meta.planner,
        "live": meta.live,
        "reps": meta.reps,
        "spend_usd": meta.spend_usd,
        "cap_usd": meta.cap_usd,
        "harness": meta.harness,
        "main": meta.main,
        "aims": AIMS,
        "rates": {key: _rate_json(rate) for key, rate in graded.rates.items()},
        "errors": len(graded.errors),
        "not_started": meta.not_started,
        "stopped": meta.stopped,
        "production": None if meta.production is None else asdict(meta.production),
    }
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    plans = [{"type": "plan", **_obs_json(s.obs, s.case.kind), "grade": s.grade} for s in graded.singles]
    pairs = [
        {
            "type": "pair",
            "case_id": p.case.id,
            "kind": p.case.kind,
            "rep": p.rep,
            "first": list(p.first.key),
            "second": list(p.second.key),
            "grade": p.grade,
        }
        for p in graded.pairs
    ]
    _jsonl(out / "rows.jsonl", [*plans, *pairs])
    _jsonl(out / "errors.jsonl", (_obs_json(o, kinds.get(o.case_id, "")) for o in graded.errors))
    return report
