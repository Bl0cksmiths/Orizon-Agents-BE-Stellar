"""The closed role vocabulary: what kind of work a plan step is (S2-13, OD-C1).

Selection ranks agents within a role, the planner prompt is grouped by role
(S2-23) and every step's selection record names one (S2-24). These twelve
names are the whole vocabulary; S2-23 renders them verbatim.

A built-in agent has exactly one role, by id. An outside agent is placed by
the skills it lists: every role one of its skills names. Skills are
self-declared and untrusted, but they only decide which list an agent
competes in; its rank there comes from measured evidence (SOW §7.1). S2-23's
signed role-card manifest comes before the skill map for agents that publish
one. An outside agent whose skills name no role is in `GENERAL_ROLE`, a
report-only bucket outside `ROLES`: it is scored and reported, and S2-23's
prompt never renders it.

Nothing here reads or writes the registry.
"""

from __future__ import annotations

from collections.abc import Iterable

from ..schemas import Agent

ROLES: tuple[str, ...] = (
    "research",
    "brand_brief",
    "copy",
    "design",
    "build_web",
    "build_react",
    "code_review",
    "deploy",
    "contract_audit",
    "image_text",
    "ads",
    "translate",
)

GENERAL_ROLE = "general"

# Each built-in agent's one role, replacing its worker name (`workers/context.py`).
BUILT_IN_ROLE: dict[str, str] = {
    "agt_09l5": "research",  # research.pro
    "agt_05x7": "brand_brief",  # seo.brief
    "agt_01h8": "copy",  # copywrite.v3
    "agt_02k2": "design",  # design.figma
    "agt_11c0": "build_web",  # code.gen
    "agt_03d9": "build_react",  # code.next
    "agt_12r0": "code_review",  # code.critic
    "agt_08j2": "deploy",  # deploy.v0
    "agt_04m1": "contract_audit",  # sol-audit
    "agt_06q4": "image_text",  # vision.ocr
    "agt_07w3": "ads",  # ads.meta
    "agt_10b6": "translate",  # translate.42
}

# The roles whose output is a build: S2-23 treats an outside agent's step in
# one of these as a build when composing a plan.
BUILD_ROLES: frozenset[str] = frozenset({"build_web", "build_react"})

# The skills that place an outside agent in each role, lowercase.
ROLE_SKILLS: dict[str, frozenset[str]] = {
    "research": frozenset({"research", "citations"}),
    "brand_brief": frozenset({"seo", "keywords", "brand"}),
    "copy": frozenset({"copy", "copywriting", "content"}),
    "design": frozenset({"ui", "figma", "tokens", "design"}),
    "build_web": frozenset({"code", "html", "js", "build"}),
    "build_react": frozenset({"next", "react", "ts"}),
    "code_review": frozenset({"review", "a11y", "polish"}),
    "deploy": frozenset({"deploy", "ci", "seal"}),
    "contract_audit": frozenset({"solidity", "security", "audit"}),
    "image_text": frozenset({"vision", "ocr"}),
    "ads": frozenset({"ads", "meta", "marketing"}),
    "translate": frozenset({"i18n", "translate", "translation"}),
}

# A registry skill is a Soroban Symbol: never longer than this. Anything
# longer did not come from the registry and is ignored.
MAX_SKILL_LENGTH = 32


def _clean_skills(skills: Iterable[str]) -> frozenset[str]:
    cleaned = (s.strip().lower() for s in skills if isinstance(s, str))
    return frozenset(s for s in cleaned if 0 < len(s) <= MAX_SKILL_LENGTH)


def roles_for(agent: Agent) -> tuple[str, ...]:
    """The roles `agent` competes in, in `ROLES` order; `(GENERAL_ROLE,)` when none.

    A built-in has exactly its own role, whatever its skills say. An outside
    agent has every role one of its skills names.
    """
    built_in = BUILT_IN_ROLE.get(agent.id)
    if built_in is not None:
        return (built_in,)
    skills = _clean_skills(agent.skills)
    matched = tuple(role for role in ROLES if skills & ROLE_SKILLS[role])
    return matched or (GENERAL_ROLE,)
