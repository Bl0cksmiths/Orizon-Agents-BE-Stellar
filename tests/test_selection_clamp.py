"""The clamp holds each step to its role's shortlist and requires a reason (S2-23).

The Claude planner is offered agents under ROLE headings, and each step names
its role and gives a reason. The clamp is the last gate before a plan is
stored: an agent named outside the roles it was listed under, or a pick with
no reason, is dropped and logged once as `selection_rejected` — with the role
and agent, never the reason, which can echo the request. What is kept carries
its role, reason and exploration slot for S2-24 to record. The legacy planner
keeps its flat list: its steps are held to it alone and carry LEGACY_REASON.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import MappingProxyType, SimpleNamespace

import pytest
from planned import planned

from app.agents.orchestrator import PlannedStep
from app.seed import seed_registry
from app.services import selection
from app.services.orchestrator_svc import LEGACY_REASON, _clamp, _Kept, _Rejected, _Shortlist
from app.state import state

pytestmark = pytest.mark.usefixtures("pre_pipeline_routing")

SECRET = "my landlord Jane Roe at 12 Elm Street owes me rent"


@pytest.fixture(autouse=True)
def seeded() -> Iterator[None]:
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    yield
    state.agents.clear()
    state.agents.update(saved)


def _candidate(agent_id: str, role: str, *, exploration: bool = False) -> selection.Candidate:
    return selection.Candidate(
        agent_id=agent_id,
        role=role,
        owner="treasury",
        admission="built_in",
        score_bps=7_000,
        lower_bound_bps=6_000,
        smoothed_bps=7_000,
        metrics=selection.metrics_record(None, selection.prior_components(), verdict="fresh"),
        eligible=True,
        exploration=exploration,
    )


# agt_01h8 is listed under copy and under translate here, as an outside agent
# with both skills would be; agt_10b6 holds translate's exploration slot.
BY_ROLE = {
    "copy": frozenset({"agt_01h8"}),
    "translate": frozenset({"agt_01h8", "agt_10b6"}),
    "build_web": frozenset({"agt_11c0"}),
    "deploy": frozenset({"agt_08j2"}),
}


def _shortlist() -> _Shortlist:
    roles = {
        role: selection.RoleShortlist(
            role=role,
            shortlisted=tuple(_candidate(a, role, exploration=a == "agt_10b6") for a in sorted(ids)),
            excluded=(),
        )
        for role, ids in BY_ROLE.items()
    }
    return _Shortlist(
        "",
        [],
        frozenset().union(*BY_ROLE.values()),
        roles=MappingProxyType(roles),
        offered_by_role=MappingProxyType(BY_ROLE),
    )


def _rejected(steps: list[PlannedStep]) -> list[_Rejected]:
    return list(_clamp(steps, _shortlist(), {}).rejected)


def test_a_step_in_its_role_is_kept_with_its_role_and_reason() -> None:
    clamped = _clamp(
        [planned("agt_11c0", "build the page", reason="the only build_web agent, score 70")], _shortlist(), {}
    )

    (kept,) = clamped.kept
    assert kept == _Kept(clamped.steps[0], "build_web", "the only build_web agent, score 70", False)
    assert clamped.rejected == ()


def test_a_pick_off_the_shortlist_is_dropped_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    # agt_09l5 is a real, routable agent; it just was not offered.
    with caplog.at_level(logging.INFO, logger="app.services.orchestrator_svc"):
        clamped = _clamp([planned("agt_09l5", "research it"), planned("agt_11c0", "build it")], _shortlist(), {})

    assert [s.agent_id for s in clamped.steps] == ["agt_11c0"]
    assert clamped.rejected == (_Rejected("agt_09l5", "research", "off_shortlist"),)
    assert "selection_rejected plan_role=research agent=agt_09l5 why=off_shortlist" in caplog.text


def test_a_pick_under_the_wrong_role_is_dropped() -> None:
    # Offered, but as a copywriter: it may not take the build.
    assert _rejected([planned("agt_01h8", "build the page", role="build_web")]) == [
        _Rejected("agt_01h8", "build_web", "off_role")
    ]


def test_a_role_nobody_is_listed_under_is_off_role() -> None:
    assert _rejected([planned("agt_11c0", "build it", role="general")]) == [
        _Rejected("agt_11c0", "general", "off_role")
    ]


def test_a_blank_role_is_read_as_the_agents_only_offered_role() -> None:
    clamped = _clamp([planned("agt_08j2", "seal it", role=" ")], _shortlist(), {})

    assert [k.role for k in clamped.kept] == ["deploy"]


def test_a_blank_role_is_never_guessed_between_two() -> None:
    # agt_01h8 is listed under copy and translate: which one the step is in
    # decides what it hands on, so the clamp will not pick for the planner.
    assert _rejected([planned("agt_01h8", "write it", role="")]) == [_Rejected("agt_01h8", "", "off_role")]


def test_an_agent_in_two_roles_takes_either() -> None:
    clamped = _clamp(
        [planned("agt_01h8", "write it", role="copy"), planned("agt_01h8", "translate it", role="translate")],
        _shortlist(),
        {},
    )

    assert [k.role for k in clamped.kept] == ["copy", "translate"]


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
def test_a_blank_reason_is_dropped(reason: str) -> None:
    assert _rejected([planned("agt_11c0", "build it", reason=reason)]) == [
        _Rejected("agt_11c0", "build_web", "no_reason")
    ]


def test_the_exploration_slot_is_recorded() -> None:
    clamped = _clamp(
        [planned("agt_10b6", "translate it"), planned("agt_01h8", "write it", role="copy")], _shortlist(), {}
    )

    assert [(k.step.agent_id, k.exploration) for k in clamped.kept] == [("agt_10b6", True), ("agt_01h8", False)]


def test_every_other_drop_is_recorded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import reachability

    state.agents["agt_08j2"] = state.agents["agt_08j2"].model_copy(update={"status": "offline"})
    monkeypatch.setattr(reachability, "is_failing", lambda agent_id: agent_id == "agt_10b6")

    rejected = _rejected(
        [
            planned("agt_11c0", "build it"),
            planned("agt_11c0", "Build it "),
            planned("agt_08j2", "seal it"),
            planned("agt_10b6", "translate it"),
        ]
    )

    assert rejected == [
        _Rejected("agt_11c0", "build_web", "duplicate"),
        _Rejected("agt_08j2", "deploy", "not_routable"),
        _Rejected("agt_10b6", "translate", "unreachable"),
    ]


def test_the_reason_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    steps = [
        planned("agt_09l5", "research it", reason=SECRET),
        planned("agt_01h8", "build it", role="build_web", reason=SECRET),
        planned("agt_11c0", "build it", reason=SECRET),
        planned("agt_11c0", "build it", reason=SECRET),
    ]

    with caplog.at_level(logging.DEBUG):
        clamped = _clamp(steps, _shortlist(), {})

    assert len(clamped.rejected) == 3
    assert caplog.text.count("selection_rejected") == 3
    assert "Jane Roe" not in caplog.text
    assert "Elm Street" not in caplog.text


def test_a_legacy_plan_gets_the_legacy_reason() -> None:
    # The legacy (OpenAI) planner's steps name no role and give no reason, and
    # its shortlist is one flat list: held to that list alone, each step is
    # recorded in its agent's own role with LEGACY_REASON.
    legacy = _Shortlist("", [], frozenset({"agt_01h8", "agt_11c0"}))
    proposed = [
        SimpleNamespace(agent_id=a, rationale=f"part {a}", est_eta_seconds=1.0, tier=None)
        for a in ("agt_01h8", "agt_11c0", "agt_09l5")
    ]

    clamped = _clamp(proposed, legacy, {})

    assert [(k.step.agent_id, k.role, k.reason) for k in clamped.kept] == [
        ("agt_01h8", "copy", LEGACY_REASON),
        ("agt_11c0", "build_web", LEGACY_REASON),
    ]
    assert clamped.rejected == (_Rejected("agt_09l5", "", "off_shortlist"),)
