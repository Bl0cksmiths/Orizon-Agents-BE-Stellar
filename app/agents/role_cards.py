"""Role cards: what each built-in agent does, what it reads, and what it hands on.

The planner composes agents into a pipeline, and a pipeline is only as good as
its handoffs: each step reads what the steps before it produced
(`workers/context.py`, `CONSUMES`). A name and a skill list do not say that —
"copywrite.v3: copy, seo, en" does not tell the planner that the copy is what
design, code and ads build on, or that code.critic has nothing to do without a
draft before it. So every built-in agent carries a short card, rendered under
its line in AVAILABLE_AGENTS (`orchestrator_svc.render_agents_block`).

Rules for the text, because it is part of the planner's cached prompt prefix:

  * Static and first-party. A card never varies per request or per score, so
    the block stays byte-stable between registry changes and the prefix keeps
    caching. External agents get no card here: their operator's text never
    enters the trusted half of the prompt beyond the sanitized name. An
    operator describes its agent in a signed manifest instead, and that card
    reaches the planner only in the user turn, fenced (S2-23).
  * In role terms. Reads and hands-on name roles (`roles.ROLES`), not agents,
    so the guidance holds whoever fills a role and no card prefers one agent.
    The one exception is code_review, whose worker reads code.gen's artifact
    and nothing else: a card that named a role there would promise a review
    the worker declines.
  * True to the worker. "Reads" is what the worker's handoff actually consumes
    and "hands on" is what it actually returns — written against the workers,
    not against a wish list. A card that promised an input the worker never
    reads would teach the planner a pipeline that does not exist.
  * One line, no `key=value` shapes, so it cannot be mistaken for an agent
    entry or a field of one.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RoleCard:
    does: str
    reads: str
    hands_on: str
    # When to plan it — and, for the agents that need an input to exist, when not to.
    use_when: str

    def render(self) -> str:
        return f"does: {self.does}; reads: {self.reads}; hands on: {self.hands_on}; use when: {self.use_when}"


ROLE_CARDS: dict[str, RoleCard] = {
    "agt_09l5": RoleCard(
        does="researches the subject: findings with confidence, and sources",
        reads="the request, plus any image_text, contract_audit or translate output",
        hands_on="findings that brand_brief, copy, design, the build roles and ads build on",
        use_when="the work needs facts, a feature brief, competitors, an audience or a report",
    ),
    "agt_05x7": RoleCard(
        does="writes the brand and search brief: name, tagline, keywords, audiences",
        reads="research findings, image_text output, translations",
        hands_on="brand, tagline and keywords for copy, design and ads",
        use_when="a site, page, product, campaign or content that people should find or recognise",
    ),
    "agt_01h8": RoleCard(
        does="writes the copy: headline, subtitle and titled sections",
        reads="brand_brief's brand and keywords, research findings, audit findings, image_text output",
        hands_on="page copy that design, the build roles, ads and translate use",
        use_when="anything with words a reader sees: pages, emails, posts, reports, plain-language summaries",
    ),
    "agt_02k2": RoleCard(
        does="sets the design tokens: colour palette and typography",
        reads="brand_brief's brand, copy, research findings",
        hands_on="tokens the build roles style the build with",
        use_when="before any build with a visual interface (site, app, game, tool)",
    ),
    "agt_11c0": RoleCard(
        does="builds a working single-file HTML, CSS and JavaScript app, site, game or tool",
        reads="copy, design tokens, research findings and the brand brief from earlier steps",
        hands_on="the single-file artifact that code_review reviews and deploy seals",
        use_when="the buyer wants something built that runs in a browser",
    ),
    "agt_03d9": RoleCard(
        does="builds a React / Next.js app in TypeScript",
        reads="copy, design tokens, research findings and the brand brief from earlier steps",
        hands_on="a Next.js project that deploy seals (code_review does not review it)",
        use_when="the buyer asks for React, Next.js or TypeScript specifically; never together with another build role",
    ),
    # The one card that names an agent: the worker reviews code.gen's
    # single-file HTML and declines anything else, whoever built it.
    "agt_12r0": RoleCard(
        does="reviews and fixes a code.gen build: accessibility, polish, edge cases",
        reads="the platform's code.gen single-file artifact only, with the copy and tokens it was built from",
        hands_on="the improved artifact, for deploy to seal",
        use_when="right after code.gen; never for a build_react project",
    ),
    "agt_08j2": RoleCard(
        does="seals the finished build and issues a preview link",
        reads="the latest build output (after code_review when it ran), from any build agent",
        hands_on="the sealed build and its preview link, as the last step",
        use_when="a build should be live, shared or deployed; never without a build role before it",
    ),
    "agt_04m1": RoleCard(
        does="audits a Solidity smart contract for security flaws, rated by severity",
        reads="the contract in the request, image_text output, research findings",
        hands_on="findings that copy can explain in plain language or translate can translate",
        use_when="a smart contract is to be audited, reviewed or secured",
    ),
    "agt_06q4": RoleCard(
        does="reads the text and structure out of images",
        reads="images uploaded with the request or linked in it by https URL",
        hands_on="the extracted text and its language for translate, copy or research",
        use_when="the request includes an image or an https image link; never without one",
    ),
    "agt_07w3": RoleCard(
        does="writes a Meta (Facebook and Instagram) ad set: headlines, primary text, call to action",
        reads="copy, brand_brief's brand, research findings, design's tone",
        hands_on="ad variants that translate can localise",
        use_when="ads, a campaign or paid social promotion is asked for",
    ),
    "agt_10b6": RoleCard(
        does="translates earlier steps' text, or text quoted in the request, into the requested languages",
        reads="copy, ad variants, research or audit findings, image_text output, the tagline",
        hands_on="the translations, to a later step or as the deliverable",
        use_when="the output language is not English, several languages are asked for, or text is to be translated",
    ),
}


def card_for(agent_id: str) -> RoleCard | None:
    """The card for a built-in agent, or None (an external agent has none)."""
    return ROLE_CARDS.get(agent_id)
