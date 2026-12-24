"""Plan composition: a free-form plan is held to the handoffs its steps depend on.

Run end to end through `decompose` on the Claude pipeline (FakeJev /
FakeClaude), so a rule that is skipped, or applied before the clamp instead of
after it, fails here:

  * code.critic and deploy.v0 work on a code builder's output, so with no
    builder (code.gen / code.next) in the plan they are dropped — they would
    be paid steps on nothing;
  * vision.ocr reads an image the request supplies, so it is dropped when the
    request has none;
  * a step that reads another step's output runs after it: the critic after
    the builders, the seal after the builders and the critic;
  * the served order is the flow order, by role (`_handoff_order`), so it
    never depends on the order the model proposed the steps in (F-027);
  * nothing is ever added.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from planned import planned

from app.agents.orchestrator import ModelPlan
from app.agents.roles import BUILT_IN_ROLE
from app.config import settings
from app.llm.testing import FakeClaude, FakeJev, choice, score
from app.schemas import Agent, DecomposeResponse, Plan, PlanStep
from app.seed import seed_registry
from app.services import orchestrator_svc
from app.services.prompt_improver import SpecDraft
from app.state import state

RESEARCH, SEO, COPY, DESIGN = "agt_09l5", "agt_05x7", "agt_01h8", "agt_02k2"
GEN, NEXT, CRITIC, DEPLOY = "agt_11c0", "agt_03d9", "agt_12r0", "agt_08j2"
OCR, TRANSLATE, ADS, AUDIT = "agt_06q4", "agt_10b6", "agt_07w3", "agt_04m1"

INTENT = "build a landing page for my bakery with opening hours"


@pytest.fixture
def claude_on(fake_claude: FakeClaude, fake_jev: FakeJev, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "orchestrator_provider", "anthropic")
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    yield
    state.agents.clear()
    state.agents.update(saved)


def _plan_of(fake_claude: FakeClaude, fake_jev: FakeJev, *agent_ids: str) -> None:
    fake_jev.answer(
        {
            "injection": 0.02,
            "harmful": 0.01,
            "severity": score(0),
            "real_request": 0.96,
            "complexity": choice("complex", confidence=0.9),
        },
        purpose="guard.intent",
    )
    fake_claude.reply(
        SpecDraft(
            goal="Get what the buyer asked for",
            deliverable="the deliverable",
            constraints=[],
            done_criteria=["it is delivered"],
            summary="What the buyer asked for.",
        ),
        purpose="improve.spec",
    )
    fake_jev.answer({"injection": 0.02, "harmful": 0.01, "severity": score(0)}, purpose="guard.spec")
    fake_jev.answer({"same_request": 0.92}, purpose="guard.spec.same")
    fake_claude.reply(
        ModelPlan(steps=[planned(a, f"step {i} on {a}") for i, a in enumerate(agent_ids)]),
        purpose="planner",
    )


def _decompose(intent: str = INTENT) -> DecomposeResponse:
    return asyncio.run(orchestrator_svc.decompose(intent))


def _ids(resp: DecomposeResponse) -> list[str]:
    return [s.agent_id for s in resp.steps]


def _kept(step: PlanStep, role: str | None = None) -> orchestrator_svc._Kept:
    """`step` as the clamp keeps it: a built-in in its own role unless `role` says otherwise."""
    return orchestrator_svc._Kept(step, role or BUILT_IN_ROLE[step.agent_id], "the best fit", False)


@pytest.mark.parametrize(
    "pipeline",
    [
        [RESEARCH, SEO, COPY, DESIGN, GEN, CRITIC],  # website
        [DESIGN, GEN, CRITIC, DEPLOY],  # web app, shipped
        [DESIGN, NEXT, DEPLOY],  # React / Next.js app
        [RESEARCH, SEO, COPY, ADS, TRANSLATE],  # marketing, localised
        [RESEARCH, COPY, TRANSLATE],  # report, translated
        [AUDIT, RESEARCH, COPY],  # smart contract
        [COPY, DESIGN, TRANSLATE, GEN, CRITIC, DEPLOY],  # website, translated and shipped
        [SEO, COPY],  # short copy
    ],
)
def test_a_pipeline_that_already_flows_forward_is_served_as_planned(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, pipeline: list[str]
) -> None:
    _plan_of(fake_claude, fake_jev, *pipeline)

    # Names target languages, so a translation step has one.
    resp = _decompose(f"{INTENT}, in English and Spanish")

    assert _ids(resp) == pipeline
    assert resp.planner_fallback is False
    assert all(n.reason_code not in ("no_step_input", "no_image_input") for n in resp.notices)


def test_a_review_with_no_build_before_it_is_dropped(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _plan_of(fake_claude, fake_jev, RESEARCH, COPY, CRITIC)

    resp = _decompose()

    assert _ids(resp) == [RESEARCH, COPY]
    assert _dropped(resp) == {CRITIC: "no_step_input"}
    # Nothing is billed for the dropped step: the plan total is its steps'.
    assert resp.total_stroops == sum(s.price_stroops for s in resp.steps)


def test_a_review_of_a_next_project_is_dropped(claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    # code.critic declines a code.next project (unbilled, unreviewed), so the
    # plan never shows the buyer a priced review that cannot happen.
    _plan_of(fake_claude, fake_jev, DESIGN, NEXT, CRITIC, DEPLOY)

    resp = _decompose()

    assert _ids(resp) == [DESIGN, NEXT, DEPLOY]
    assert _dropped(resp) == {CRITIC: "no_step_input"}
    (notice,) = [n for n in resp.notices if n.agent_id == CRITIC]
    assert "no code.gen build to review" in notice.reason


def _dropped(resp: DecomposeResponse) -> dict[str, str]:
    codes = ("no_step_input", "no_image_input")
    return {n.agent_id: n.reason_code for n in resp.notices if n.reason_code in codes}


def test_a_translation_with_no_target_language_is_dropped(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _plan_of(fake_claude, fake_jev, RESEARCH, COPY, TRANSLATE)

    resp = _decompose("write a report on solar panels for homeowners")

    assert _ids(resp) == [RESEARCH, COPY]
    assert _dropped(resp) == {TRANSLATE: "no_step_input"}


@pytest.mark.parametrize(
    "intent",
    [
        "write a report on solar panels for homeowners, in Tagalog",
        "Gumawa ng report tungkol sa solar panels para sa mga may-ari ng bahay",
    ],
)
def test_a_translation_with_a_target_language_is_kept(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, intent: str
) -> None:
    _plan_of(fake_claude, fake_jev, RESEARCH, COPY, TRANSLATE)

    resp = _decompose(intent)

    assert _ids(resp) == [RESEARCH, COPY, TRANSLATE]
    assert _dropped(resp) == {}


def test_a_seal_with_no_build_before_it_is_dropped(claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    _plan_of(fake_claude, fake_jev, COPY, DEPLOY)

    resp = _decompose()

    assert _ids(resp) == [COPY]
    assert _dropped(resp) == {DEPLOY: "no_step_input"}


def test_a_review_and_seal_planned_before_the_build_are_moved_after_it(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _plan_of(fake_claude, fake_jev, DEPLOY, CRITIC, DESIGN, GEN, COPY)

    # The flow order: copy and design before the build, the seal last.
    assert _ids(_decompose()) == [COPY, DESIGN, GEN, CRITIC, DEPLOY]


def test_the_seal_follows_the_review_of_the_build(claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    _plan_of(fake_claude, fake_jev, GEN, DEPLOY, CRITIC)

    assert _ids(_decompose()) == [GEN, CRITIC, DEPLOY]


def test_image_reading_without_an_image_is_dropped(claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    _plan_of(fake_claude, fake_jev, OCR, TRANSLATE)

    resp = _decompose("translate the menu in my photo into Japanese")

    assert _ids(resp) == [TRANSLATE]
    # The buyer is told why the step they might expect is missing.
    assert [(n.agent_id, n.reason_code) for n in resp.notices if n.reason_code == "no_image_input"] == [
        (OCR, "no_image_input")
    ]


@pytest.mark.parametrize("link", ["http://example.com/menu.png", "https://127.0.0.1/menu.png"])
def test_a_link_the_image_fetch_would_refuse_is_no_image(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev, link: str
) -> None:
    _plan_of(fake_claude, fake_jev, OCR, TRANSLATE)

    assert _ids(_decompose(f"translate the menu at {link} into Japanese")) == [TRANSLATE]


def test_a_text_plan_that_never_proposed_ocr_carries_no_image_notice(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _plan_of(fake_claude, fake_jev, COPY)

    assert all(n.reason_code != "no_image_input" for n in _decompose().notices)


def test_image_reading_with_an_image_link_is_kept(claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    _plan_of(fake_claude, fake_jev, OCR, TRANSLATE)

    resp = _decompose("translate the menu at https://example.com/menu.png into Japanese")

    assert _ids(resp) == [OCR, TRANSLATE]
    assert all(n.reason_code != "no_image_input" for n in resp.notices)


def test_a_plan_left_with_nothing_to_do_takes_the_fallback(
    claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev
) -> None:
    _plan_of(fake_claude, fake_jev, CRITIC, DEPLOY)

    resp = _decompose()

    assert resp.planner_fallback is True
    assert _ids(resp) == [COPY]
    assert resp.stages[-1].msg == "None of the planner's steps could be used; a fallback plan was served"


def test_the_stored_plan_is_the_composed_one(claude_on: None, fake_claude: FakeClaude, fake_jev: FakeJev) -> None:
    _plan_of(fake_claude, fake_jev, CRITIC, GEN)

    resp = _decompose()

    assert _ids(resp) == [GEN, CRITIC]
    assert [s.agent_id for s in state.plans[resp.plan_id].plan.steps] == [GEN, CRITIC]


def test_the_legacy_planner_is_held_to_the_same_handoffs(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    monkeypatch.setattr(settings, "orchestrator_provider", "openai")

    async def arun(prompt: str) -> SimpleNamespace:
        steps = [
            PlanStep(agent_id=a, rationale=f"step on {a}", est_price_usdc=0.0, est_eta_seconds=1.0)
            for a in (CRITIC, COPY, GEN, OCR)
        ]
        return SimpleNamespace(content=Plan(steps=steps))

    monkeypatch.setattr(orchestrator_svc.orchestrator_agent, "arun", arun)
    try:
        resp = _decompose("write a launch page for my app")
    finally:
        state.agents.clear()
        state.agents.update(saved)

    assert _ids(resp) == [COPY, GEN, CRITIC]


@pytest.mark.parametrize(
    "proposed",
    [
        [CRITIC, CRITIC, DEPLOY, GEN, NEXT],
        [DEPLOY, OCR, COPY, CRITIC],
        [GEN, CRITIC, GEN, DEPLOY, CRITIC],
        [],
    ],
)
def test_composition_only_drops_or_reorders_never_adds(proposed: list[str]) -> None:
    steps = [
        PlanStep(agent_id=a, rationale=f"r{i}", est_price_usdc=0.01, est_eta_seconds=1.0)
        for i, a in enumerate(proposed)
    ]

    out = orchestrator_svc._compose([_kept(s) for s in steps], "no image here").steps

    kept = [s.rationale for s in out]
    assert len(set(kept)) == len(kept)
    assert set(kept) <= {s.rationale for s in steps}
    # Every review and seal that survives sits after every builder.
    ids = [s.agent_id for s in out]
    builders = [i for i, a in enumerate(ids) if a in (GEN, NEXT)]
    for i, a in enumerate(ids):
        if a in (CRITIC, DEPLOY):
            assert builders
            assert all(b < i for b in builders)
        if a == CRITIC:
            assert GEN in ids  # the critic reviews code.gen's build only
        if a == DEPLOY:
            assert all(c < i for c, x in enumerate(ids) if x == CRITIC)


# ── outside builds, and one order for any proposal order ────────

OP_BUILD, OP_COPY = "op_site_builder", "op_wordsmith"


@pytest.fixture
def outside_agents() -> Iterator[None]:
    """Two outside agents in the registry, so a notice about either can name it."""
    saved = dict(state.agents)
    state.agents.clear()
    seed_registry()
    for agent_id, skills in ((OP_BUILD, ["code", "html"]), (OP_COPY, ["copy"])):
        state.add_agent(
            Agent(
                id=agent_id,
                name=f"operator {agent_id}",
                skills=skills,
                price=0.02,
                rep=5.0,
                status="online",
                runs=0,
                source="onchain",
                owner=f"owner-of-{agent_id}",
            )
        )
    yield
    state.agents.clear()
    state.agents.update(saved)


def _step(agent_id: str) -> PlanStep:
    return PlanStep(agent_id=agent_id, rationale=f"step on {agent_id}", est_price_usdc=0.01, est_eta_seconds=1.0)


def test_an_outside_build_is_sealed_last(outside_agents: None) -> None:
    composed = orchestrator_svc._compose(
        [_kept(_step(DEPLOY)), _kept(_step(OP_BUILD), "build_web"), _kept(_step(COPY))], INTENT
    )

    assert [s.agent_id for s in composed.steps] == [COPY, OP_BUILD, DEPLOY]
    assert composed.notices == []


def test_an_outside_copy_step_is_no_build_to_seal(outside_agents: None) -> None:
    composed = orchestrator_svc._compose([_kept(_step(OP_COPY), "copy"), _kept(_step(DEPLOY))], INTENT)

    assert [s.agent_id for s in composed.steps] == [OP_COPY]
    assert [(n.agent_id, n.reason_code) for n in composed.notices] == [(DEPLOY, "no_step_input")]


def test_the_review_of_only_an_outside_build_is_dropped(outside_agents: None) -> None:
    # The critic reviews code.gen's single-file build only, whoever else built.
    composed = orchestrator_svc._compose(
        [_kept(_step(OP_BUILD), "build_web"), _kept(_step(CRITIC)), _kept(_step(DEPLOY))], INTENT
    )

    assert [s.agent_id for s in composed.steps] == [OP_BUILD, DEPLOY]
    assert [(n.agent_id, n.reason_code) for n in composed.notices] == [(CRITIC, "no_step_input")]


def test_an_outside_step_in_no_role_runs_before_any_build(outside_agents: None) -> None:
    # Only the legacy planner offers an agent in no role; it is content work.
    composed = orchestrator_svc._compose(
        [_kept(_step(GEN)), _kept(_step(OP_COPY), "general"), _kept(_step(DEPLOY))], INTENT
    )

    assert [s.agent_id for s in composed.steps] == [OP_COPY, GEN, DEPLOY]


@pytest.mark.parametrize(
    "recipe",
    [[OCR, RESEARCH], [OCR, COPY], [OCR, TRANSLATE], [OCR, RESEARCH, COPY, TRANSLATE]],
    ids=["research", "copy", "translate", "all-three"],
)
def test_the_image_recipe_runs_as_the_instructions_list_it(recipe: list[str]) -> None:
    # "image_text, then research, copy or translate": served as written.
    intent = "translate the menu at https://example.com/menu.png into Japanese"

    composed = orchestrator_svc._compose([_kept(_step(a)) for a in recipe], intent)

    assert [s.agent_id for s in composed.steps] == recipe


def test_every_proposal_order_is_served_in_one_order() -> None:
    # F-027: all 24 orders of research, copy, build and seal come back as one
    # plan, sealed last.
    steps = [_kept(_step(a)) for a in (RESEARCH, COPY, GEN, DEPLOY)]

    served = {
        tuple(s.agent_id for s in orchestrator_svc._compose(list(order), INTENT).steps)
        for order in itertools.permutations(steps)
    }

    assert served == {(RESEARCH, COPY, GEN, DEPLOY)}


def test_two_agents_in_one_role_are_ordered_by_id_and_one_agent_by_the_plan(outside_agents: None) -> None:
    first, second = PlanStep(**{**_step(COPY).model_dump(), "rationale": "the headline"}), _step(COPY)
    composed = orchestrator_svc._compose([_kept(_step(OP_COPY), "copy"), _kept(first), _kept(second)], INTENT)

    assert [(s.agent_id, s.rationale) for s in composed.steps] == [
        (COPY, "the headline"),
        (COPY, f"step on {COPY}"),
        (OP_COPY, f"step on {OP_COPY}"),
    ]
