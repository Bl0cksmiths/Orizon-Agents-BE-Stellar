"""The closed role vocabulary (S2-13, OD-C1): `app/agents/roles.py`.

S2-23 renders these names verbatim in the planner prompt and S2-24 stores them
on every step's selection record, so the vocabulary, its order and the
built-in map are pinned here exactly as S2-23's design §1 states them.
"""

from __future__ import annotations

import re

import pytest

from app.agents import roles
from app.schemas import Agent
from app.seed import _SEED
from app.services import manifest_store

S2_23_ROLES = (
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

# Each built-in's worker name (its seeded name) and the role that replaces it.
WORKER_ROLE = {
    "research.pro": "research",
    "seo.brief": "brand_brief",
    "copywrite.v3": "copy",
    "design.figma": "design",
    "code.gen": "build_web",
    "code.next": "build_react",
    "code.critic": "code_review",
    "deploy.v0": "deploy",
    "sol-audit": "contract_audit",
    "vision.ocr": "image_text",
    "ads.meta": "ads",
    "translate.42": "translate",
}


def _agent(agent_id: str, skills: list[str], *, name: str = "ext.agent") -> Agent:
    return Agent(
        id=agent_id,
        name=name,
        skills=skills,
        price=0.01,
        rep=0.0,
        status="online",
        runs=0,
        source="onchain",
        owner="G" + "A" * 55,
    )


def test_the_vocabulary_is_s2_23s_twelve_roles_in_its_order() -> None:
    assert roles.ROLES == S2_23_ROLES
    assert len(set(roles.ROLES)) == 12


def test_every_role_is_a_plain_lowercase_token() -> None:
    """S2-23 finds role names in its recipes with `\\b[a-z]+_[a-z]+\\b` or a bare token."""
    for role in roles.ROLES:
        assert re.fullmatch(r"[a-z]+(_[a-z]+)?", role), role


def test_general_is_a_report_only_bucket_outside_the_vocabulary() -> None:
    assert roles.GENERAL_ROLE == "general"
    assert roles.GENERAL_ROLE not in roles.ROLES


def test_each_built_in_has_exactly_one_role_and_each_role_one_built_in() -> None:
    seeded = {agent_id: name for agent_id, name, *_ in _SEED}

    assert set(roles.BUILT_IN_ROLE) == set(seeded)
    assert sorted(roles.BUILT_IN_ROLE.values()) == sorted(roles.ROLES)
    assert {seeded[a]: r for a, r in roles.BUILT_IN_ROLE.items()} == WORKER_ROLE


def test_the_build_roles_are_the_two_builders() -> None:
    assert roles.BUILD_ROLES == frozenset({"build_web", "build_react"})
    assert roles.BUILD_ROLES <= set(roles.ROLES)


def test_the_skill_map_covers_every_role_with_clean_skills() -> None:
    assert set(roles.ROLE_SKILLS) == set(roles.ROLES)
    for role, skills in roles.ROLE_SKILLS.items():
        assert skills, role
        for skill in skills:
            assert skill == skill.strip().lower() and 0 < len(skill) <= roles.MAX_SKILL_LENGTH, (role, skill)


@pytest.mark.parametrize(("agent_id", "name", "skills"), [(a, n, s) for a, n, s, *_ in _SEED])
def test_each_built_in_has_its_role_as_its_only_role(agent_id: str, name: str, skills: list[str]) -> None:
    """Even where its skills would match other roles (copywrite.v3 lists `seo`)."""
    built_in = Agent(id=agent_id, name=name, skills=skills, price=0.01, rep=0.0, status="online", runs=0)

    assert roles.roles_for(built_in) == (roles.BUILT_IN_ROLE[agent_id],)


def test_an_external_with_two_role_skills_is_in_both_in_vocabulary_order() -> None:
    assert roles.roles_for(_agent("ext_seo", ["seo", "research"])) == ("research", "brand_brief")
    assert roles.roles_for(_agent("ext_seo", ["research", "seo"])) == ("research", "brand_brief")


def test_an_external_without_a_matching_skill_is_general() -> None:
    assert roles.roles_for(_agent("ext_misc", ["poetry", "42 langs"])) == (roles.GENERAL_ROLE,)
    assert roles.roles_for(_agent("ext_none", [])) == (roles.GENERAL_ROLE,)


def test_skill_match_is_case_and_space_insensitive() -> None:
    assert roles.roles_for(_agent("ext_seo", ["  SEO ", "Research"])) == ("research", "brand_brief")


def test_a_skill_longer_than_a_soroban_symbol_is_ignored() -> None:
    """Skills are self-declared and untrusted; anything past the 32-character
    Symbol limit is not a skill this registry could have stored."""
    padded = "research" + " " * 30
    long = "research-" + "x" * 30

    assert roles.roles_for(_agent("ext_long", [long])) == (roles.GENERAL_ROLE,)
    assert roles.roles_for(_agent("ext_pad", [padded])) == ("research",)


def test_a_name_that_looks_like_a_worker_does_not_make_a_built_in() -> None:
    """Only the id decides: an outside agent named after a worker is still placed by its skills."""
    impostor = _agent("ext_impostor", ["ads"], name="research.pro")

    assert roles.roles_for(impostor) == ("ads",)


# ── a signed manifest comes first (S2-23) ──────────────────────

OWNER = "G" + "A" * 55


def _declare(agent_id: str, *declared: str, signer: str = OWNER, expires_at: int = 4_000_000_000) -> None:
    """A verified manifest for `agent_id` in the store's mirror, as the upload route leaves it."""
    cards = [{"role": r, "does": "d", "reads": "r", "hands_on": "h", "use_when": "u"} for r in declared]
    manifest_store._remember(
        manifest_store.StoredManifest(
            agent_id=agent_id,
            document={"roles": cards},
            signer=signer,
            issued_at=1_766_400_000,
            expires_at=expires_at,
            source="upload",
            sha256="0" * 64,
            verified_at=1_766_400_000.0,
        )
    )


def test_manifest_roles_come_before_skills() -> None:
    _declare("ext_declared", "translate", "copy")

    # In vocabulary order, and the `code` skill no longer places it in build_web.
    assert roles.roles_for(_agent("ext_declared", ["code"])) == ("copy", "translate")


def test_a_manifest_places_an_agent_its_skills_would_leave_in_general() -> None:
    _declare("ext_misc", "research")

    assert roles.roles_for(_agent("ext_misc", ["haiku"])) == ("research",)


def test_an_expired_manifest_falls_back_to_skills() -> None:
    _declare("ext_expired", "translate", expires_at=1)

    assert roles.roles_for(_agent("ext_expired", ["code"])) == ("build_web",)


def test_an_agent_that_changed_hands_falls_back_to_skills() -> None:
    # Signed by its previous owner: the registry now names `OWNER`.
    _declare("ext_sold", "translate", signer="G" + "B" * 55)

    assert roles.roles_for(_agent("ext_sold", ["code"])) == ("build_web",)


def test_a_manifest_never_moves_a_built_in() -> None:
    _declare("agt_01h8", "build_web")

    assert roles.roles_for(_agent("agt_01h8", ["copy"])) == ("copy",)
