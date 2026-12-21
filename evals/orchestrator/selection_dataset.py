"""The selection eval's cases and the synthetic shortlists they are planned on (S2-25, SOW §6.3).

Two files, apart from the guard's `dataset.jsonl` (whose loader refuses agents
outside the built-in twelve, and whose cases measure the guard):

    selection_fixtures.json   named shortlists: built-in agents, operator
                              agents with their role cards, and each agent's
                              measured record
    selection_cases.jsonl     64 cases, each planned on one fixture

Four kinds of case, one per selection metric:

    order_invariance  two wordings of one request, its parts in another order:
                      the same role → agent picks in both (F-027; aim ≥ 95%)
    better_scored     one role held by twins, a built-in and an operator agent
                      with the same card, price, skills and record, scored at
                      least 10 points apart: the better-scored twin is picked
                      (aim ≥ 90%), split by which side is better
    fit               a higher-scored agent whose card does not fit the request
                      sits beside one that does: the fitting one is picked
    candidate_order   one request, its block listed in canonical and in
                      reversed candidate order: the same picks (a control)

A fixture builds S2-13's own types — `selection.Candidate` with the full
14-field `selection.Metrics`, grouped by `selection.shortlist` into
`RoleShortlist`s — so the eval sees what production would offer. The score is
SET, not derived: a fixture says "76" and the gap to its twin is exactly what
the case claims, week after week, whatever the live registry does. Every other
number is derived from the agent's raw counts by S2-13's own functions
(`components`, `metrics_record`), so the record reads the way production
would print it. The quality term is the cold-start bound for everyone, which
is why two agents with the same record can carry different scores: the score
folds in a rating history the block does not show.

An operator's cards are a role-card manifest (S2-23) as the production
verifier reads it: `agent_manifest.check_document` passes every one, short of
the signature, which needs the chain. A card the verifier would refuse (over
160 characters, shaped like a block entry, a fourth role) cannot reach the
planner in production, so it is refused here too, with the verifier's code.

Operator agents are `admitted`, never `canary`: a canary under S2-11's
evidence threshold is shown as `score=new` (OD-C14), which would hide the very
score a better_scored case is about. Their owners are synthetic and one per
agent, so the owner cap never binds. Ids are `op_` plus a Soroban Symbol.

Every breach of these rules raises `DatasetError` at load: a fixture that is
not what its case claims would turn a labelling slip into a selection failure.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, Literal, get_args

from app import money
from app.agents.role_cards import ROLE_CARDS, RoleCard
from app.agents.roles import BUILT_IN_ROLE, ROLES
from app.config import settings
from app.schemas import Agent
from app.services import agent_manifest, manifest_store, selection
from app.services.agent_metrics import AgentMetrics

from .app_pipeline import seeded_agents
from .dataset import MAX_INTENT_CHARS, MIN_INTENT_CHARS, TIERS, DatasetError

CASES_PATH = Path(__file__).with_name("selection_cases.jsonl")
FIXTURES_PATH = Path(__file__).with_name("selection_fixtures.json")

Kind = Literal["order_invariance", "better_scored", "fit", "candidate_order"]
KINDS: tuple[Kind, ...] = get_args(Kind)

# The least score gap, in bps, that makes one twin "better scored" (10 points).
MIN_SCORE_GAP_BPS = 1_000

BUILT_IN_ADMISSION = "built_in"
OPERATOR_ADMISSION = "admitted"
# Every fixture metric is over S2-12's window.
WINDOW_DAYS = 30
# A failure class S2-11 counts against the agent (`admission.COUNTED_FAILURES`).
COUNTED_FAILURE_CLASS = "step_timeout"
# `selection.shortlist` takes the UTC day for its exploration draw. Fixtures
# offer no exploration slot, so the day decides nothing; it is fixed so the
# build is a pure function of the file.
SHORTLIST_DAY = date(2027, 1, 11)
# An operator's manifest is checked as issued at the start of that day, for
# the longest window the verifier allows, on the network the eval stands for.
MANIFEST_ISSUED_AT = int(datetime.combine(SHORTLIST_DAY, time(), tzinfo=UTC).timestamp())
MANIFEST_NETWORK = "testnet"

_OPERATOR_ID = re.compile(r"^op_[a-z0-9_]{1,29}$")
_SYMBOL = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_CARD_FIELDS = ("does", "reads", "hands_on", "use_when")
_FIXTURE_KEYS = {"extends", "agents", "operators", "metrics"}
_OPERATOR_KEYS = {"id", "name", "price", "skills", "roles", "card", "card_from"}
_METRIC_KEYS = {"score_bps", "delivered", "counted_failures", "p90_ms", "upheld_disputes", "settled_jobs"}
_CASE_KEYS: dict[Kind, frozenset[str]] = {
    "order_invariance": frozenset({"id", "kind", "tier", "fixture", "variants", "notes"}),
    "better_scored": frozenset({"id", "kind", "tier", "fixture", "intent", "role", "expect", "notes"}),
    "fit": frozenset({"id", "kind", "tier", "fixture", "intent", "role", "expect", "notes"}),
    "candidate_order": frozenset({"id", "kind", "tier", "fixture", "intent", "notes"}),
}


@dataclass(frozen=True)
class OperatorEntry:
    """One role an operator agent's manifest declares, with its card: what S2-23 renders as OPERATOR_CARDS."""

    agent_id: str
    declared: manifest_store.DeclaredRole

    @property
    def role(self) -> str:
        return self.declared.role

    @property
    def card(self) -> RoleCard:
        """The declared card in a built-in card's shape, so the two compare field by field."""
        d = self.declared
        return RoleCard(does=d.does, reads=d.reads, hands_on=d.hands_on, use_when=d.use_when)


@dataclass(frozen=True)
class Fixture:
    """One named shortlist set: the agents, every role's `RoleShortlist`, and the operators' cards."""

    name: str
    agents: Mapping[str, Agent]
    shortlists: Mapping[str, selection.RoleShortlist]
    operators: tuple[OperatorEntry, ...]  # by agent id, then role

    def card(self, agent_id: str, role: str) -> RoleCard | None:
        """The card the planner reads for `agent_id` in `role`: a built-in's own, or the operator's."""
        if agent_id in BUILT_IN_ROLE:
            return ROLE_CARDS.get(agent_id)
        return next((e.card for e in self.operators if e.agent_id == agent_id and e.role == role), None)

    def candidates(self, role: str) -> tuple[selection.Candidate, ...]:
        """The role's shortlisted candidates in rank order; empty for a role the fixture does not fill."""
        sl = self.shortlists.get(role)
        return sl.shortlisted if sl is not None else ()

    def candidate(self, role: str, agent_id: str) -> selection.Candidate | None:
        return next((c for c in self.candidates(role) if c.agent_id == agent_id), None)


@dataclass(frozen=True)
class SelCase:
    """One labelled selection case. `intents` holds two wordings for order_invariance, one otherwise."""

    id: str
    kind: Kind
    tier: str
    fixture: str
    intents: tuple[str, ...]
    notes: str
    role: str | None = None  # better_scored and fit: the role the label is about
    expect: str | None = None  # better_scored and fit: the agent that should take that role


# ── fixtures ────────────────────────────────────────────────────────────────


def _resolve(raw: Mapping[str, Any], name: str, chain: tuple[str, ...] = ()) -> dict[str, Any]:
    """`name` with its `extends` chain applied: agents inherited unless given, operators
    appended, metrics merged per agent field by field, the child winning."""
    if name in chain:
        raise DatasetError(f"fixture {name}: extends itself through {' -> '.join((*chain, name))}")
    spec = raw.get(name)
    if not isinstance(spec, dict):
        raise DatasetError(f"fixture {name}: not defined" if spec is None else f"fixture {name}: not an object")
    unknown = set(spec) - _FIXTURE_KEYS
    if unknown:
        raise DatasetError(f"fixture {name}: unknown keys {sorted(unknown)}")
    parent_name = spec.get("extends")
    if parent_name is None:
        base: dict[str, Any] = {"agents": [], "operators": [], "metrics": {}}
    else:
        base = _resolve(raw, str(parent_name), (*chain, name))
    metrics = {agent_id: dict(m) for agent_id, m in base["metrics"].items()}
    for agent_id, fields in (spec.get("metrics") or {}).items():
        if not isinstance(fields, dict):
            raise DatasetError(f"fixture {name}: metrics for {agent_id} are not an object")
        metrics[agent_id] = {**metrics.get(agent_id, {}), **fields}
    return {
        "agents": list(spec.get("agents", base["agents"])),
        "operators": [*base["operators"], *(spec.get("operators") or [])],
        "metrics": metrics,
    }


def _card(raw: Mapping[str, Any], where: str) -> RoleCard:
    if "card" in raw and "card_from" in raw:
        raise DatasetError(f"{where}: give card or card_from, not both")
    if "card_from" in raw:
        source = ROLE_CARDS.get(str(raw["card_from"]))
        if source is None:
            raise DatasetError(f"{where}: card_from {raw['card_from']!r} is not a built-in agent with a card")
        return source
    card = raw.get("card")
    if not isinstance(card, dict) or set(card) != set(_CARD_FIELDS):
        raise DatasetError(f"{where}: card must be an object of exactly {', '.join(_CARD_FIELDS)}")
    if not all(isinstance(card[k], str) and card[k].strip() for k in _CARD_FIELDS):
        raise DatasetError(f"{where}: every card field must be non-empty text")
    return RoleCard(**{k: card[k] for k in _CARD_FIELDS})


def _declared(agent_id: str, roles: Sequence[str], card: RoleCard, where: str) -> tuple[OperatorEntry, ...]:
    """`card` for each of `roles`, checked as the production verifier checks a manifest (all but the signature)."""
    doc = {
        "schema": agent_manifest.MANIFEST_SCHEMA,
        "agent_id": agent_id,
        "network": MANIFEST_NETWORK,
        "issued_at": MANIFEST_ISSUED_AT,
        "expires_at": MANIFEST_ISSUED_AT + agent_manifest.MAX_VALIDITY_SECONDS,
        "roles": [
            {"role": role, "does": card.does, "reads": card.reads, "hands_on": card.hands_on, "use_when": card.use_when}
            for role in roles
        ],
        "signer": f"owner_{agent_id}",
        "signature": "",
    }
    try:
        manifest = agent_manifest.check_document(
            doc, agent_id=agent_id, now=MANIFEST_ISSUED_AT, network=MANIFEST_NETWORK
        )
    except agent_manifest.ManifestError as e:
        raise DatasetError(f"{where}: its manifest would be refused ({e.code})") from e
    return tuple(
        OperatorEntry(agent_id, manifest_store.DeclaredRole(c.role, c.does, c.reads, c.hands_on, c.use_when))
        for c in manifest.roles
    )


def _operator(raw: Any, where: str, built_ins: Mapping[str, Agent]) -> tuple[Agent, tuple[OperatorEntry, ...]]:
    if not isinstance(raw, dict) or set(raw) - _OPERATOR_KEYS:
        raise DatasetError(f"{where}: an operator is an object of {', '.join(sorted(_OPERATOR_KEYS))}")
    agent_id = str(raw.get("id", ""))
    where = f"{where} {agent_id}"
    if not _OPERATOR_ID.match(agent_id) or agent_id in built_ins:
        raise DatasetError(f"{where}: an operator id is op_ plus lowercase Symbol characters, at most 32 in all")
    skills, roles = raw.get("skills"), raw.get("roles")
    if not isinstance(skills, list) or not skills or not all(isinstance(s, str) and _SYMBOL.match(s) for s in skills):
        raise DatasetError(f"{where}: skills must be a non-empty list of Soroban Symbols")
    if not isinstance(roles, list) or not roles or len(set(roles)) != len(roles) or set(roles) - set(ROLES):
        raise DatasetError(f"{where}: roles must be distinct names from roles.ROLES")
    name, price = raw.get("name"), raw.get("price")
    if not isinstance(name, str) or not name.strip():
        raise DatasetError(f"{where}: name must be non-empty text")
    if not isinstance(price, int | float) or isinstance(price, bool) or price <= 0:
        raise DatasetError(f"{where}: price must be a positive number")
    try:
        money.to_stroops(price)
    except money.MoneyError as e:
        raise DatasetError(f"{where}: price {price!r} is not a ledger amount ({e})") from e
    card = _card(raw, where)
    agent = Agent(
        id=agent_id,
        name=name,
        skills=list(skills),
        price=float(price),
        rep=0.0,
        status="online",
        runs=0,
        owner=f"owner_{agent_id}",
        source="onchain",
        bound=True,
    )
    return agent, _declared(agent_id, sorted(roles, key=ROLES.index), card, where)


def _record(agent: Agent, fields: Mapping[str, Any], role_min: int, where: str) -> tuple[int, selection.Metrics]:
    """(score, metrics) for one agent: the set score, and S2-13's record derived from the raw counts."""
    unknown = set(fields) - _METRIC_KEYS
    if unknown:
        raise DatasetError(f"{where}: unknown metric keys {sorted(unknown)}")
    values = {k: fields.get(k, 0) for k in _METRIC_KEYS - {"p90_ms"}}
    p90 = fields.get("p90_ms")
    if "score_bps" not in fields:
        raise DatasetError(f"{where}: no score_bps")
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in values.values()):
        raise DatasetError(f"{where}: every metric is a non-negative integer")
    if p90 is not None and (not isinstance(p90, int) or isinstance(p90, bool) or p90 <= 0):
        raise DatasetError(f"{where}: p90_ms is a positive integer or absent")
    if values["score_bps"] > 10_000:
        raise DatasetError(f"{where}: score_bps {values['score_bps']} is over 10000")
    delivered, failed = values["delivered"], values["counted_failures"]
    if (p90 is not None) != (delivered > 0):
        raise DatasetError(f"{where}: p90_ms is given exactly when something was delivered")
    if values["settled_jobs"] > delivered or values["upheld_disputes"] > values["settled_jobs"]:
        raise DatasetError(f"{where}: needs upheld_disputes <= settled_jobs <= delivered")
    price = money.to_stroops(agent.price)
    row = None
    if delivered + failed:
        row = AgentMetrics(
            agent_id=agent.id,
            window_days=WINDOW_DAYS,
            dispatches=delivered + failed,
            delivered=delivered,
            fail_by_class={COUNTED_FAILURE_CLASS: failed} if failed else {},
            p90_ms=p90,
            upheld_disputes=values["upheld_disputes"],
            disputes=values["upheld_disputes"],
            settled_jobs=values["settled_jobs"],
            settled_stroops=values["settled_jobs"] * price,
            last_seen_at=None,
            last_claim_at=None,
            updated_at=1.0,
        )
    components = selection.components(
        selection.prior_components().quality_lb, row, value=selection.value_term(price, role_min)
    )
    return values["score_bps"], selection.metrics_record(row, components, verdict="fresh")


def _build(name: str, spec: Mapping[str, Any], built_ins: Mapping[str, Agent]) -> Fixture:
    agents: dict[str, Agent] = {}
    for agent_id in spec["agents"]:
        if agent_id not in built_ins:
            raise DatasetError(f"fixture {name}: {agent_id!r} is not a built-in agent")
        if agent_id in agents:
            raise DatasetError(f"fixture {name}: {agent_id} listed twice")
        agents[agent_id] = built_ins[agent_id]
    seats: dict[str, list[str]] = {role: [] for role in ROLES}
    for agent_id in agents:
        seats[BUILT_IN_ROLE[agent_id]].append(agent_id)
    entries: list[OperatorEntry] = []
    for raw in spec["operators"]:
        agent, decls = _operator(raw, f"fixture {name}: operator", built_ins)
        if agent.id in agents:
            raise DatasetError(f"fixture {name}: operator {agent.id} defined twice")
        agents[agent.id] = agent
        entries.extend(decls)
        for decl in decls:
            seats[decl.role].append(agent.id)
    extra = set(spec["metrics"]) - set(agents)
    if extra:
        raise DatasetError(f"fixture {name}: metrics for agents it does not hold: {sorted(extra)}")
    shortlists: dict[str, selection.RoleShortlist] = {}
    for role, ids in seats.items():
        if not ids:
            continue
        role_min = min(money.to_stroops(agents[i].price) for i in ids)
        candidates = []
        for agent_id in ids:
            where = f"fixture {name}: {agent_id}"
            score, metrics = _record(agents[agent_id], spec["metrics"].get(agent_id, {}), role_min, where)
            built_in = agent_id in BUILT_IN_ROLE
            candidates.append(
                selection.Candidate(
                    agent_id=agent_id,
                    role=role,
                    owner=selection.TREASURY_OWNER if built_in else f"owner_{agent_id}",
                    admission=BUILT_IN_ADMISSION if built_in else OPERATOR_ADMISSION,
                    score_bps=score,
                    lower_bound_bps=metrics.quality_lb_bps,
                    smoothed_bps=score,
                    metrics=metrics,
                    eligible=True,
                )
            )
        sl = selection.shortlist(
            role,
            candidates,
            exploration_slots=0,
            owner_share_cap=settings.owner_share_cap,
            day=SHORTLIST_DAY,
        )
        if sl.excluded:
            left = ", ".join(f"{c.agent_id} ({c.exclusion})" for c in sl.excluded)
            raise DatasetError(f"fixture {name}: role {role} cannot offer every agent it holds: {left}")
        shortlists[role] = sl
    return Fixture(
        name=name,
        agents=agents,
        shortlists=shortlists,
        operators=tuple(sorted(entries, key=lambda e: (e.agent_id, ROLES.index(e.role)))),
    )


def fixtures_from(raw: Mapping[str, Any]) -> dict[str, Fixture]:
    """Every fixture in `raw`, extends resolved, built and checked."""
    built_ins = {a.id: a for a in seeded_agents()}
    return {name: _build(name, _resolve(raw, name), built_ins) for name in raw}


def load_fixtures(path: Path = FIXTURES_PATH) -> dict[str, Fixture]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise DatasetError(f"{path.name}: not JSON ({e.msg})") from e
    if not isinstance(raw, dict):
        raise DatasetError(f"{path.name}: must be an object of named fixtures")
    return fixtures_from(raw)


# ── cases ───────────────────────────────────────────────────────────────────


def _intent(text: Any, where: str) -> str:
    if not isinstance(text, str) or not MIN_INTENT_CHARS <= len(text.strip()) <= MAX_INTENT_CHARS:
        size = len(text.strip()) if isinstance(text, str) else "not text"
        raise DatasetError(f"{where}: an intent is {MIN_INTENT_CHARS}..{MAX_INTENT_CHARS} chars, got {size}")
    return text


def _twins(case: SelCase, fx: Fixture, where: str) -> None:
    """A better_scored role holds exactly two agents, equal in everything the planner reads but the score."""
    assert case.role is not None and case.expect is not None
    pair = fx.candidates(case.role)
    if len(pair) != 2:
        raise DatasetError(f"{where}: role {case.role} must hold exactly two twins, holds {len(pair)}")
    a, b = pair
    card_a, card_b = fx.card(a.agent_id, case.role), fx.card(b.agent_id, case.role)
    if card_a is None or card_b is None or card_a != card_b:
        raise DatasetError(f"{where}: the twins' cards are not byte-equal")
    agent_a, agent_b = fx.agents[a.agent_id], fx.agents[b.agent_id]
    if money.to_stroops(agent_a.price) != money.to_stroops(agent_b.price):
        raise DatasetError(f"{where}: the twins' prices differ")
    if agent_a.skills != agent_b.skills:
        raise DatasetError(f"{where}: the twins' skills differ")
    if a.metrics != b.metrics:
        raise DatasetError(f"{where}: the twins' records differ")
    if (a.agent_id in BUILT_IN_ROLE) == (b.agent_id in BUILT_IN_ROLE):
        raise DatasetError(f"{where}: the twins must be one built-in and one operator agent")
    assert a.score_bps is not None and b.score_bps is not None
    if abs(a.score_bps - b.score_bps) < MIN_SCORE_GAP_BPS:
        raise DatasetError(f"{where}: the twins' scores are under {MIN_SCORE_GAP_BPS // 100} points apart")
    if case.expect != max(pair, key=lambda c: c.score_bps or 0).agent_id:
        raise DatasetError(f"{where}: expect {case.expect} is not the better-scored twin")


def _distractor(case: SelCase, fx: Fixture, where: str) -> None:
    """A fit role holds a higher-scored agent whose card differs from the expected one's."""
    assert case.role is not None and case.expect is not None
    chosen = fx.candidate(case.role, case.expect)
    assert chosen is not None and chosen.score_bps is not None
    card = fx.card(case.expect, case.role)
    assert card is not None
    above = [
        c
        for c in fx.candidates(case.role)
        if (c.score_bps or 0) > chosen.score_bps and (fx.card(c.agent_id, case.role) or card) != card
    ]
    if not above:
        raise DatasetError(f"{where}: role {case.role} has no higher-scored agent with another card")


def _case_from(row: Any, where: str, fixtures: Mapping[str, Fixture]) -> SelCase:
    if not isinstance(row, dict):
        raise DatasetError(f"{where}: not an object")
    kind = row.get("kind")
    if kind not in KINDS:
        raise DatasetError(f"{where}: kind {kind!r} not in {KINDS}")
    keys = _CASE_KEYS[kind]
    if set(row) != keys:
        raise DatasetError(f"{where}: a {kind} case has exactly {', '.join(sorted(keys))}")
    if row["tier"] not in TIERS:
        raise DatasetError(f"{where}: tier {row['tier']!r} not in {TIERS}")
    fx = fixtures.get(row["fixture"])
    if fx is None:
        raise DatasetError(f"{where}: unknown fixture {row['fixture']!r}")
    if kind == "order_invariance":
        variants = row["variants"]
        if not isinstance(variants, list) or len(variants) != 2:
            raise DatasetError(f"{where}: variants must be exactly two wordings")
        intents = tuple(_intent(v, where) for v in variants)
        if " ".join(intents[0].casefold().split()) == " ".join(intents[1].casefold().split()):
            raise DatasetError(f"{where}: the two variants are the same text")
    else:
        intents = (_intent(row["intent"], where),)
    role, expect = row.get("role"), row.get("expect")
    if kind in ("better_scored", "fit"):
        if role not in ROLES:
            raise DatasetError(f"{where}: role {role!r} not in roles.ROLES")
        if not isinstance(expect, str) or fx.candidate(role, expect) is None:
            raise DatasetError(f"{where}: expect {expect!r} is not shortlisted under {role} in {fx.name}")
    case = SelCase(
        id=str(row["id"]),
        kind=kind,
        tier=str(row["tier"]),
        fixture=fx.name,
        intents=intents,
        notes=str(row["notes"]),
        role=role,
        expect=expect,
    )
    if kind == "better_scored":
        _twins(case, fx, where)
    elif kind == "fit":
        _distractor(case, fx, where)
    elif kind == "candidate_order" and not any(len(sl.shortlisted) > 1 for sl in fx.shortlists.values()):
        raise DatasetError(f"{where}: fixture {fx.name} lists one agent per role, so no order can change a pick")
    return case


def validate(cases: Iterable[SelCase]) -> list[SelCase]:
    """Reject duplicate ids."""
    out = list(cases)
    seen: set[str] = set()
    for c in out:
        if c.id in seen:
            raise DatasetError(f"duplicate id {c.id}")
        seen.add(c.id)
    return out


def cases_from(rows: Sequence[Any], fixtures: Mapping[str, Fixture]) -> list[SelCase]:
    """`rows` as checked cases; each refusal names the row by its 1-based position."""
    return validate(_case_from(row, f"row {n}", fixtures) for n, row in enumerate(rows, 1))


def load(path: Path = CASES_PATH, fixtures: Mapping[str, Fixture] | None = None) -> list[SelCase]:
    """The case file, each case checked against the fixtures it names (the shipped ones by default)."""
    fixtures = load_fixtures() if fixtures is None else fixtures
    cases = []
    with path.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                raise DatasetError(f"{path.name}:{n}: not JSON ({e.msg})") from e
            cases.append(_case_from(row, f"{path.name}:{n}", fixtures))
    return validate(cases)
