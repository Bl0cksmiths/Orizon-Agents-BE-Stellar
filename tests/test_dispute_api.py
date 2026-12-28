"""HTTP-level tests for the dispute window's four routes (story 4.02).

The rules — who may dispute, whether the window is open, what a step was
charged — belong to `services/dispute_svc.py` and are tested against that
service. What is tested HERE is the wire, and only the wire:

  * a body the service should never see is refused by validation FIRST, so a
    malformed request costs no settlement read;
  * every frozen refusal arrives as the right status with `error.code` set to
    the service's own token, verbatim;
  * `duplicate_dispute` answers with the original dispute — the one acceptance
    criterion the shared error envelope has no room to express;
  * an unsettled task reads as an empty window rather than an error;
  * a settled one carries everything a buyer's FIRST dispute starts from
    (story 4.05) — the job id, the payer, each step's credit priced by the
    refund's own rule, the stated policy and the server's clock;
  * a dispute carries its receipt (story 4.06) — what was actually credited,
    when it last changed, whether its rating landed, and, for a rejection and
    nothing else, the reason — with every one of them null on a record from
    before it existed.

Every test stubs `dispute_svc` at the seam the router imported. That keeps this
file passing without the rules lane's implementation present, and keeps it
passing when that implementation changes: the contract between the two lanes is
the function signature and the exception's attributes, and those are all these
tests touch.
"""

from __future__ import annotations

import base64
import math
import time
from typing import get_args

import pytest

from app.config import settings
from app.routers import disputes as disputes_router
from app.security import KeyedRateLimiter
from app.services import dispute_svc, refund_svc
from app.services.dispute_store import DisputeRecord, DisputeStatus, SettlementRecord, SettlementStep, steps_from_json
from app.state import state

JOB_ID = "1234567890abcdef1234567890abcdef"
PAYER = "GA7AI5TAJEZA27I666DSJC4MUJYBEWUYNNZWPU7R2ONA7IZQVO6R5OQV"
# 64 bytes base64-encoded — the shape an ed25519 signature actually has, so the
# edge bounds are exercised by something the verifier could plausibly be given.
SIGNATURE = base64.b64encode(b"s" * 64).decode("ascii")
NONCE = "0123456789abcdef0123456789abcdef"


def open_body(**overrides: object) -> dict:
    """A well-formed `POST /api/disputes` body, with fields swapped per test."""
    body: dict = {
        "job_id_hex": JOB_ID,
        "step_index": 1,
        "reason": "the step returned an empty file",
        "payer": PAYER,
        "nonce": NONCE,
        "signature_b64": SIGNATURE,
    }
    body.update(overrides)
    return body


def record(**overrides: object) -> DisputeRecord:
    """A stored dispute, as the service would hand one back."""
    fields: dict = {
        "id": "dsp_00112233445566778",
        "job_id_hex": JOB_ID,
        "task_id": "task-1",
        "step_index": 1,
        "agent_id": "code-agent",
        "payer": PAYER,
        "reason": "the step returned an empty file",
        "status": "open",
        "charged_usdc": 0.25,
        "creditable_usdc": 0.25,
        "opened_at": 1_700_000_000.0,
    }
    fields.update(overrides)
    return DisputeRecord(**fields)


def dispute_error(code: str, status: int, *, existing: DisputeRecord | None = None) -> Exception:
    """A `DisputeError` built by ATTRIBUTE, never by constructor.

    The frozen contract between this lane and the rules lane fixes the
    exception's attributes — `.code`, `.message`, `.status_code`, `.existing` —
    and says nothing about its `__init__`. Constructing one positionally here
    would couple these tests to a signature the other lane is free to shape,
    and would fail for a reason that has nothing to do with the routes.
    """
    exc = dispute_svc.DisputeError.__new__(dispute_svc.DisputeError)
    Exception.__init__(exc, code)
    exc.code = code
    exc.message = code.replace("_", " ")
    exc.status_code = status
    exc.existing = existing
    return exc


def never_called(name: str):
    """A stub that fails the test if the route reaches it."""

    async def _fail(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"{name} was called; the request should have been refused before it")

    return _fail


@pytest.fixture(autouse=True)
def fresh_challenge_limiter(monkeypatch):
    """Every test starts with an empty per-client dispute-mint budget.

    Module-global, and every TestClient shares one client key, so without this
    the mints below would accumulate across tests — `conftest`'s planner-limiter
    fixture, for this route's limiter.
    """
    monkeypatch.setattr(
        disputes_router,
        "_challenge_limiter",
        KeyedRateLimiter(lambda: settings.dispute_challenge_rate_limit_per_minute),
    )


@pytest.fixture
def challenge_stub(monkeypatch):
    """Point the challenge mint at a known nonce; record every call."""
    calls: list[tuple[str, int]] = []

    async def _issue(job_id_hex: str, step_index: int) -> tuple[str, float]:
        calls.append((job_id_hex, step_index))
        return NONCE, 1_700_000_300.0

    monkeypatch.setattr(dispute_svc, "issue_dispute_challenge", _issue)
    return calls


# ── the challenge mint ──────────────────────────────────────────


def test_challenge_returns_the_message_the_wallet_must_sign(client, challenge_stub):
    r = client.post("/api/disputes/challenge", json={"job_id_hex": JOB_ID, "step_index": 1})

    assert r.status_code == 200
    body = r.json()
    assert body["nonce"] == NONCE
    # Coarsened to the minute, and never past the real expiry — see
    # `_coarse_expiry`. The nonce itself is exact; only the clock is blurred.
    assert body["expires_at"] == 1_700_000_280.0
    # Derived from the service, not assembled in the router — so the domain
    # separator and the field order can only ever have one definition.
    assert body["message"] == dispute_svc.dispute_message(JOB_ID, 1, NONCE)
    assert body["message"].startswith(dispute_svc.DISPUTE_MESSAGE_PREFIX)
    assert challenge_stub == [(JOB_ID, 1)]


def test_challenge_delegates_the_whole_mint_to_the_service(client, challenge_stub, monkeypatch):
    # Whether a mint is allowed is the service's call — it reads the settlement
    # itself, so its bounded challenge table can only hold pairs that could
    # really be disputed. The route must not form a second opinion by reaching
    # for the settlement or the dispute list on its own.
    monkeypatch.setattr(dispute_svc, "settlement_for_task", never_called("settlement_for_task"))
    monkeypatch.setattr(dispute_svc, "list_for_task", never_called("list_for_task"))
    monkeypatch.setattr(dispute_svc, "open_dispute", never_called("open_dispute"))

    r = client.post("/api/disputes/challenge", json={"job_id_hex": JOB_ID, "step_index": 0})

    assert r.status_code == 200
    assert len(challenge_stub) == 1


def test_challenge_surfaces_a_service_refusal_in_the_envelope(client, monkeypatch):
    # The route checks nothing itself, but if the rules lane ever does refuse a
    # mint, that refusal must arrive as its own code — never as a 500.
    async def _refuse(job_id_hex: str, step_index: int) -> tuple[str, float]:
        raise dispute_error("unknown_job", 404)

    monkeypatch.setattr(dispute_svc, "issue_dispute_challenge", _refuse)

    r = client.post("/api/disputes/challenge", json={"job_id_hex": JOB_ID, "step_index": 0})

    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unknown_job"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("job_id_hex", "nope"),
        ("job_id_hex", "1234567890abcdef1234567890abcde"),  # 31 chars
        ("step_index", -1),
        ("step_index", 64),
    ],
    ids=["job-id-not-hex", "job-id-too-short", "step-negative", "step-above-cap"],
)
def test_challenge_validates_before_minting_anything(client, challenge_stub, field, value):
    body = {"job_id_hex": JOB_ID, "step_index": 1}
    body[field] = value

    r = client.post("/api/disputes/challenge", json=body)

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"
    assert challenge_stub == []


# ── opening a dispute ───────────────────────────────────────────


def opens_with(monkeypatch, result: DisputeRecord | Exception) -> list[dict]:
    """Point the router's `open_dispute` at one outcome; record every call."""
    calls: list[dict] = []

    async def _open(**kwargs: object) -> DisputeRecord:
        calls.append(kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(dispute_svc, "open_dispute", _open)
    return calls


def test_a_successful_dispute_is_200_and_open(client, monkeypatch):
    calls = opens_with(monkeypatch, record())

    r = client.post("/api/disputes", json=open_body())

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "open"
    assert body["id"] == "dsp_00112233445566778"
    assert body["task_id"] == "task-1"
    assert body["charged_usdc"] == 0.25
    assert body["creditable_usdc"] == 0.25
    # Nothing is resolved yet, and the wire says so rather than omitting it.
    assert body["resolved_at"] is None
    assert body["refund_tx"] is None
    # Every field arrives at the service by keyword, unmangled — the router
    # renames nothing, which is what lets the frozen signature be frozen.
    assert calls == [
        {
            "job_id_hex": JOB_ID,
            "step_index": 1,
            "reason": "the step returned an empty file",
            "payer": PAYER,
            "nonce": NONCE,
            "signature_b64": SIGNATURE,
        }
    ]


# Every refusal the rules lane can answer with, and the status it carries. The
# codes are the frozen half of the 4.02 contract: the console maps each one to
# a sentence, so a code that silently changed would surface as an unexplained
# error in the buyer's face.
FROZEN_REFUSALS = [
    ("unknown_job", 404),
    ("not_the_payer", 403),
    ("dispute_window_closed", 409),
    ("step_not_settled", 409),
    ("nothing_was_charged", 409),
    ("signature_malformed", 400),
    ("challenge_expired", 400),
]


@pytest.mark.parametrize(("code", "status"), FROZEN_REFUSALS, ids=[c for c, _ in FROZEN_REFUSALS])
def test_a_refusal_keeps_its_code_and_its_status(client, monkeypatch, code, status):
    opens_with(monkeypatch, dispute_error(code, status))

    r = client.post("/api/disputes", json=open_body())

    assert r.status_code == status
    body = r.json()
    # Verbatim in BOTH halves of the envelope: `error.code` is what the console
    # switches on, `detail` is what the pre-envelope clients still read.
    assert body["error"]["code"] == code
    assert body["detail"] == code
    assert "dispute" not in body


def test_a_duplicate_answers_with_the_original_dispute_unchanged(client, monkeypatch):
    original = record(id="dsp_first", reason="the first thing I said", opened_at=1_699_000_000.0)
    opens_with(monkeypatch, dispute_error("duplicate_dispute", 409, existing=original))

    r = client.post("/api/disputes", json=open_body(reason="a second, different complaint"))

    assert r.status_code == 409
    body = r.json()
    assert body["error"]["code"] == "duplicate_dispute"
    # The FIRST dispute, not the second attempt's text: a repeat must not be
    # able to rewrite what the buyer originally filed.
    assert body["dispute"]["id"] == "dsp_first"
    assert body["dispute"]["reason"] == "the first thing I said"
    assert body["dispute"]["opened_at"] == 1_699_000_000.0
    assert body["dispute"]["status"] == "open"


def test_the_duplicate_body_is_the_error_envelope_plus_the_dispute(client, monkeypatch):
    # `duplicate_envelope` assembles this body by hand because the shared
    # handler in app/main.py cannot carry a payload. Pin the two shapes
    # together here, or they drift the first time the envelope changes.
    opens_with(monkeypatch, dispute_error("unknown_job", 404))
    plain = client.post("/api/disputes", json=open_body()).json()

    opens_with(monkeypatch, dispute_error("duplicate_dispute", 409, existing=record()))
    duplicate = client.post("/api/disputes", json=open_body()).json()

    assert set(duplicate) == set(plain) | {"dispute"}
    assert set(duplicate["error"]) == set(plain["error"])
    assert duplicate["error"]["request_id"]
    assert duplicate["error"]["message"] == "duplicate dispute"


# Bodies the rules lane must never be asked about. Each one is refused by the
# edge, so a malformed request costs no settlement read and no signature
# verification — and the caller gets the field-level `validation_error` list
# rather than a code invented for it here.
MALFORMED_BODIES = [
    ("job-id-not-hex", {"job_id_hex": "zzzz567890abcdef1234567890abcdef"}),
    ("job-id-too-long", {"job_id_hex": JOB_ID + "ab"}),
    ("step-negative", {"step_index": -1}),
    ("step-above-cap", {"step_index": 64}),
    ("payer-not-an-address", {"payer": "not-an-address"}),
    ("payer-wrong-prefix", {"payer": "M" + PAYER[1:]}),
    ("signature-too-long", {"signature_b64": "x" * 257}),
    ("nonce-too-long", {"nonce": "x" * 129}),
]


@pytest.mark.parametrize(("label", "overrides"), MALFORMED_BODIES, ids=[label for label, _ in MALFORMED_BODIES])
def test_a_malformed_body_never_reaches_the_service(client, monkeypatch, label, overrides):
    calls = opens_with(monkeypatch, record())

    r = client.post("/api/disputes", json=open_body(**overrides))

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"
    assert calls == []


# Every way a reason can be unusable, and ONE answer for all of them (D-061):
# 422 `reason_invalid`, from the service's first check, with a message naming
# the bound and not one character of what was sent. The edge used to answer the
# empty and over-long ones itself, as the generic `validation_error` carrying
# the whole reason back in `detail[].input`, while a blank one got
# `reason_required` from the service — three shapes for one mistake.
UNUSABLE_REASONS = [
    ("empty", ""),
    ("blank", "   \t "),
    ("invisible", "\u200b\u202e\u3164"),
    ("one-over", "q" * (dispute_svc.MAX_REASON_CHARS + 1)),
    # The paragraph the old 2,000-character edge let through and the service
    # then cut to its first 500 without a word: refused, never trimmed.
    ("a-paragraph-over", "q" * 1500),
]


@pytest.mark.parametrize(("label", "reason"), UNUSABLE_REASONS, ids=[label for label, _ in UNUSABLE_REASONS])
def test_every_unusable_reason_is_one_code_that_names_the_bound(client, monkeypatch, label, reason):
    def _no_store():
        raise AssertionError("the reason is judged before the settlement is read")

    monkeypatch.setattr(dispute_svc, "get_dispute_store", _no_store)

    r = client.post("/api/disputes", json=open_body(reason=reason))

    assert r.status_code == 422, r.text
    body = r.json()
    assert body["error"]["code"] == "reason_invalid"
    assert body["detail"] == "reason_invalid"
    assert str(dispute_svc.MAX_REASON_CHARS) in body["error"]["message"]
    # Nothing the buyer wrote comes back.
    if reason.strip():
        assert reason not in r.text
        assert "q" * 50 not in r.text


def test_the_published_schema_still_states_the_reason_bound(client):
    schema = client.get("/openapi.json").json()["components"]["schemas"]["OpenDisputeReq"]["properties"]["reason"]
    assert (schema["minLength"], schema["maxLength"]) == (1, dispute_svc.MAX_REASON_CHARS)


def test_a_reason_at_the_service_ceiling_reaches_it_whole(client, monkeypatch):
    # The route passes the reason through untouched, so the longest reason the
    # service accepts reaches it whole, and the buyer is never told "filed"
    # about words that were quietly dropped.
    reason = "x" * dispute_svc.MAX_REASON_CHARS
    calls = opens_with(monkeypatch, record(reason=reason))

    r = client.post("/api/disputes", json=open_body(reason=reason))

    assert r.status_code == 200, r.text
    assert calls[0]["reason"] == reason


def test_a_missing_field_never_reaches_the_service(client, monkeypatch):
    calls = opens_with(monkeypatch, record())
    body = open_body()
    del body["signature_b64"]

    r = client.post("/api/disputes", json=body)

    assert r.status_code == 422
    assert calls == []


# ── reading disputes back ───────────────────────────────────────


def settlement(**overrides: object) -> SettlementRecord:
    """A settled workflow, as the store recorded it at settlement time.

    One step that failed and one that delivered, because the receipt has to
    tell them apart: only the second was billed, so the charge is its price
    alone and only it has anything to credit.
    """
    fields: dict = {
        "task_id": "task-1",
        "payer": PAYER,
        "auth_id_hex": "fedcba0987654321fedcba0987654321",
        "job_id_hex": JOB_ID,
        "charge_tx": "abc123",
        "proof_tx": "def456",
        "settled_usdc": 0.25,
        "steps": (
            SettlementStep(
                step_index=0,
                agent_id="research-agent",
                agent_name="Researcher",
                price_usdc=0.1,
                delivered=False,
            ),
            SettlementStep(
                step_index=1,
                agent_id="code-agent",
                agent_name="Coder",
                price_usdc=0.25,
                delivered=True,
                output_summary="Built a landing page with a signup form",
            ),
        ),
        "settled_at": 1_700_000_000.0,
        "window_closes_at": 1_700_086_400.0,
    }
    fields.update(overrides)
    return SettlementRecord(**fields)


def reads(monkeypatch, *, dispute: DisputeRecord | None = None) -> None:
    """Point `GET /api/disputes/{id}` at one answer."""

    async def _get(dispute_id: str) -> DisputeRecord | None:
        return dispute

    monkeypatch.setattr(dispute_svc, "get_dispute", _get)


# The per-task read token `execute` mints and `lib/task-tokens.ts` remembers.
# Holding it is what buys a caller the buyer's free text on either read route.
TASK_TOKEN = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
PROVEN = {"X-Task-Token": TASK_TOKEN}


@pytest.fixture
def proved():
    """Mint `task-1`'s read token, so a test can present it.

    Straight into the state the dependency reads, rather than through a real
    execute: these tests pin the wire, and a workflow run would drag the whole
    orchestrator in to produce one string.
    """
    state.task_tokens["task-1"] = TASK_TOKEN
    yield PROVEN
    state.task_tokens.pop("task-1", None)


def lists(monkeypatch, *, found: SettlementRecord | None, disputes: tuple[DisputeRecord, ...]) -> None:
    """Point `GET /api/tasks/{id}/disputes` at one settlement and its disputes."""

    async def _settlement(task_id: str) -> SettlementRecord | None:
        return found

    async def _disputes(task_id: str) -> tuple[DisputeRecord, ...]:
        return disputes

    monkeypatch.setattr(dispute_svc, "settlement_for_task", _settlement)
    monkeypatch.setattr(dispute_svc, "list_for_task", _disputes)


def test_reading_a_dispute_returns_it(client, monkeypatch):
    reads(monkeypatch, dispute=record(id="dsp_readable"))

    r = client.get("/api/disputes/dsp_readable")

    assert r.status_code == 200
    assert r.json()["id"] == "dsp_readable"
    assert r.json()["status"] == "open"


def test_reading_an_unknown_dispute_is_404(client, monkeypatch):
    reads(monkeypatch, dispute=None)

    r = client.get("/api/disputes/dsp_nothing_here")

    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unknown_dispute"


def test_a_credited_dispute_carries_its_whole_receipt(client, monkeypatch, proved):
    # Pinned whole, for the settlement test's reason: the frontend's types are
    # frozen to exactly this shape, so a field renamed, dropped or added here
    # breaks them. The credited amount deliberately differs from the
    # creditable one, as it can when the payout is bounded again at payout
    # time, so a mapping that copied the promise into the payout cannot pass;
    # and `updated_at` is later than `resolved_at`, as it is for a credit
    # reconciled after the verdict, so neither can stand in for the other.
    reads(
        monkeypatch,
        dispute=record(
            status="credited",
            resolved_at=1_700_000_500.0,
            refund_tx="3f1b" + "0" * 60,
            rating_tx="9c2e" + "0" * 60,
            credited_usdc=0.2,
            updated_at=1_700_003_600.0,
            rating_confirmed=True,
        ),
    )

    r = client.get("/api/disputes/dsp_00112233445566778", headers=proved)

    assert r.status_code == 200, r.text
    assert r.json() == {
        "id": "dsp_00112233445566778",
        "job_id_hex": JOB_ID,
        "task_id": "task-1",
        "step_index": 1,
        "agent_id": "code-agent",
        "payer": PAYER,
        "reason": "the step returned an empty file",
        "status": "credited",
        "charged_usdc": 0.25,
        "creditable_usdc": 0.25,
        "opened_at": 1_700_000_000.0,
        "resolved_at": 1_700_000_500.0,
        "refund_tx": "3f1b" + "0" * 60,
        "rating_tx": "9c2e" + "0" * 60,
        "credited_usdc": 0.2,
        "updated_at": 1_700_003_600.0,
        "rating_confirmed": True,
        "rejection_reason": None,
        "reason_withheld": False,
    }


# An adjudicator's note, as the record keeps it. Distinctive on purpose: the
# assertions below look for it anywhere in the body, not just under one key.
ADJUDICATOR_NOTE = "the delivered file matched the brief line for line"


def test_a_rejected_dispute_carries_its_reason(client, monkeypatch, proved):
    reads(monkeypatch, dispute=record(status="rejected", resolved_at=1_700_000_500.0, note=ADJUDICATOR_NOTE))

    body = client.get("/api/disputes/dsp_00112233445566778", headers=proved).json()

    assert body["status"] == "rejected"
    assert body["rejection_reason"] == ADJUDICATOR_NOTE
    # Under that one name: the record's own field name never reaches the wire.
    assert "note" not in body


# Every status but `rejected`, read off the type itself, so a status added
# later is covered here without anyone remembering to add it.
NOT_REJECTED = [s for s in get_args(DisputeStatus) if s != "rejected"]


@pytest.mark.parametrize("status", NOT_REJECTED)
def test_a_note_on_any_other_status_is_never_published(client, monkeypatch, status):
    # The note is buyer-facing only as the answer to a rejection. A note on
    # the record under any other status — carried forward, or written by a
    # path that has not been thought about yet — must not surface, under
    # `rejection_reason` or anywhere else in the body.
    reads(monkeypatch, dispute=record(status=status, note=ADJUDICATOR_NOTE))

    r = client.get("/api/disputes/dsp_00112233445566778")

    assert r.status_code == 200, r.text
    assert r.json()["rejection_reason"] is None
    assert ADJUDICATOR_NOTE not in r.text


@pytest.mark.parametrize(
    "legacy",
    [
        record(status="credited", resolved_at=1_700_000_500.0, refund_tx="3f1b" + "0" * 60),
        record(status="rejected", resolved_at=1_700_000_500.0),
    ],
    ids=["credited-before-4.06", "rejected-before-the-note-was-required"],
)
def test_a_record_from_before_the_receipt_fields_reads_them_as_null(client, monkeypatch, legacy):
    # Built without the four, exactly as a row written before 4.06 reads
    # back. Each is present and null rather than omitted, so the frontend's
    # frozen type holds for every dispute ever recorded, and "not known" is
    # never dressed up as an answer: no credited amount is invented from
    # `creditable_usdc`, no time from `resolved_at`, no rating from a hash.
    reads(monkeypatch, dispute=legacy)

    r = client.get("/api/disputes/dsp_00112233445566778")

    assert r.status_code == 200, r.text
    body = r.json()
    for field in ("credited_usdc", "updated_at", "rating_confirmed", "rejection_reason"):
        assert field in body, f"{field} was omitted rather than null"
        assert body[field] is None, f"{field} read {body[field]!r} off a record that never had it"
    assert body["status"] == legacy.status


def test_the_task_listing_returns_the_window_and_what_was_raised(client, monkeypatch):
    lists(monkeypatch, found=settlement(), disputes=(record(id="dsp_a"), record(id="dsp_b", step_index=2)))

    r = client.get("/api/tasks/task-1/disputes")

    assert r.status_code == 200
    body = r.json()
    assert body["task_id"] == "task-1"
    # The deadline the buyer was given, read off the settlement record — not
    # recomputed from DISPUTE_WINDOW_SECONDS, which may since have been retuned.
    assert body["window_closes_at"] == 1_700_086_400.0
    assert [d["id"] for d in body["disputes"]] == ["dsp_a", "dsp_b"]
    assert [d["step_index"] for d in body["disputes"]] == [1, 2]


def test_the_task_listing_answers_with_the_same_rejection_reason(client, monkeypatch, proved):
    # Same projection, same rule: the rejected dispute carries its reason and
    # the open one, note or not, does not. Read with the task token, because
    # the note is the adjudicator's free text and a caller who cannot prove
    # they may read this task no longer gets it — see the group below.
    lists(
        monkeypatch,
        found=settlement(),
        disputes=(
            record(id="dsp_rejected", status="rejected", note=ADJUDICATOR_NOTE),
            record(id="dsp_open", step_index=2, note=ADJUDICATOR_NOTE),
        ),
    )

    r = client.get("/api/tasks/task-1/disputes", headers=proved)

    assert r.status_code == 200, r.text
    assert [(d["id"], d["rejection_reason"]) for d in r.json()["disputes"]] == [
        ("dsp_rejected", ADJUDICATOR_NOTE),
        ("dsp_open", None),
    ]


# ── who may read the buyer's own words ──────────────────────────
# The attacker's path, written as the attacker walks it. Every dispute in this
# service used to be readable, free text and all, by somebody with no
# credential whatever: `GET /api/tasks?limit=200` hands out task ids while
# TASK_AUTH_REQUIRED is off (the shipped default, and how production runs),
# `GET /api/tasks/{id}/disputes` turns one into dispute ids plus the buyer's
# verbatim reason and the adjudicator's answer, and `GET /api/disputes/{id}`
# serves the same text again to whoever holds an id it just published.


def test_an_anonymous_reader_gets_the_money_facts_and_not_the_buyers_words(client, monkeypatch):
    """The whole finding, on the route that leaked it: no credential at all."""
    monkeypatch.setattr(settings, "task_auth_required", False)
    lists(
        monkeypatch,
        found=settlement(),
        disputes=(record(id="dsp_rejected", status="rejected", refund_tx="3f1b" + "0" * 60, note=ADJUDICATOR_NOTE),),
    )

    r = client.get("/api/tasks/task-1/disputes")

    assert r.status_code == 200, r.text
    (dispute,) = r.json()["disputes"]
    # Withheld, and nowhere else in the body either.
    assert dispute["reason"] == ""
    assert dispute["rejection_reason"] is None
    assert dispute["reason_withheld"] is True
    assert ADJUDICATOR_NOTE not in r.text
    assert "the step returned an empty file" not in r.text
    # And the chain-public facts are all still there: the shared trace link
    # this route exists to serve must keep working, and it is the free text
    # that is being withheld, not the receipt.
    assert dispute["status"] == "rejected"
    assert dispute["refund_tx"] == "3f1b" + "0" * 60
    assert (dispute["charged_usdc"], dispute["creditable_usdc"]) == (0.25, 0.25)
    assert dispute["payer"] == PAYER
    assert r.json()["settlement"]["job_id_hex"] == JOB_ID


def test_an_anonymous_reader_of_one_dispute_gets_no_free_text_either(client, monkeypatch):
    """The second half: the id `list_task_disputes` just published opens this.

    `get_dispute`'s "the unguessable id is the capability" argument is void
    while the listing hands the ids out, so this route asks for the same proof
    — against the task the DISPUTE names, since the caller never names one.
    """
    monkeypatch.setattr(settings, "task_auth_required", False)
    reads(monkeypatch, dispute=record(status="rejected", note=ADJUDICATOR_NOTE))

    r = client.get("/api/disputes/dsp_00112233445566778")

    assert r.status_code == 200, r.text
    assert r.json()["reason"] == ""
    assert r.json()["rejection_reason"] is None
    assert r.json()["reason_withheld"] is True
    assert ADJUDICATOR_NOTE not in r.text
    assert r.json()["status"] == "rejected"


@pytest.mark.parametrize(
    "path",
    ["/api/tasks/task-1/disputes", "/api/disputes/dsp_00112233445566778"],
    ids=["per-task", "one-dispute"],
)
def test_the_task_token_buys_the_free_text_on_both_reads(client, monkeypatch, proved, path):
    # The credential the frontend already holds: `lib/task-tokens.ts` remembers
    # the `read_token` from execute and `lib/api.ts` sends it as X-Task-Token.
    # The buyer reading back their own run is unaffected by any of this.
    full = record(status="rejected", note=ADJUDICATOR_NOTE)
    reads(monkeypatch, dispute=full)
    lists(monkeypatch, found=settlement(), disputes=(full,))

    r = client.get(path, headers=proved)

    assert r.status_code == 200, r.text
    dispute = r.json()["disputes"][0] if "disputes" in r.json() else r.json()
    assert dispute["reason"] == "the step returned an empty file"
    assert dispute["rejection_reason"] == ADJUDICATOR_NOTE
    assert dispute["reason_withheld"] is False


@pytest.mark.parametrize(
    "path",
    ["/api/tasks/task-1/disputes", "/api/disputes/dsp_00112233445566778"],
    ids=["per-task", "one-dispute"],
)
def test_the_operator_key_buys_the_free_text_on_both_reads(client, monkeypatch, path):
    # Ops visibility, on the same terms `require_task_read` grants it: the
    # operator holds the key and is the party a dispute is raised against, so
    # they must be able to read the claim in order to answer it.
    monkeypatch.setattr(settings, "api_key", "operator-secret-key")
    full = record(status="rejected", note=ADJUDICATOR_NOTE)
    reads(monkeypatch, dispute=full)
    lists(monkeypatch, found=settlement(), disputes=(full,))

    r = client.get(path, headers={"X-API-Key": "operator-secret-key"})

    assert r.status_code == 200, r.text
    dispute = r.json()["disputes"][0] if "disputes" in r.json() else r.json()
    assert dispute["reason"] == "the step returned an empty file"
    assert dispute["rejection_reason"] == ADJUDICATOR_NOTE
    assert dispute["reason_withheld"] is False


@pytest.mark.parametrize(
    ("label", "headers"),
    [
        ("another-tasks-token", {"X-Task-Token": "ffffffffffffffffffffffffffffffff"}),
        ("empty-token", {"X-Task-Token": ""}),
        ("a-guessed-api-key", {"X-API-Key": "operator-secret-key"}),
    ],
    ids=["another-tasks-token", "empty-token", "a-guessed-api-key"],
)
def test_a_credential_that_is_not_this_tasks_buys_nothing(client, monkeypatch, label, headers):
    # No key is CONFIGURED here, which is the demo's posture — so an X-API-Key
    # header must not admit anyone by matching an unset value, and a token
    # minted for some other task must not travel.
    monkeypatch.setattr(settings, "api_key", "")
    state.task_tokens["some-other-task"] = TASK_TOKEN
    try:
        lists(monkeypatch, found=settlement(), disputes=(record(status="rejected", note=ADJUDICATOR_NOTE),))

        r = client.get("/api/tasks/task-1/disputes", headers=headers)
    finally:
        state.task_tokens.pop("some-other-task", None)

    assert r.status_code == 200, r.text
    (dispute,) = r.json()["disputes"]
    assert dispute["reason"] == "", label
    assert dispute["rejection_reason"] is None, label
    assert dispute["reason_withheld"] is True, label


def test_the_payer_who_just_signed_reads_back_what_they_wrote(client, monkeypatch):
    # `POST /api/disputes` answers a wallet signature this settlement's payer
    # made over this job and step — strictly more proof than a task token —
    # so the reason on the response is the one they just filed.
    opened = record(reason="the delivered zip was empty")

    async def _open(**kwargs: object) -> DisputeRecord:
        return opened

    monkeypatch.setattr(dispute_svc, "open_dispute", _open)

    r = client.post("/api/disputes", json=open_body())

    assert r.status_code == 200, r.text
    assert r.json()["reason"] == "the delivered zip was empty"


def test_the_duplicate_answer_still_carries_the_buyers_reason(client, monkeypatch):
    # `duplicate_dispute` is raised behind the same signature, and answering it
    # with a blanked reason would show a buyer their own complaint erased.
    existing = record(id="dsp_first", reason="the delivered zip was empty")

    async def _open(**kwargs: object) -> DisputeRecord:
        raise dispute_error("duplicate_dispute", 409, existing=existing)

    monkeypatch.setattr(dispute_svc, "open_dispute", _open)

    r = client.post("/api/disputes", json=open_body())

    assert r.status_code == 409
    assert r.json()["dispute"]["reason"] == "the delivered zip was empty"


def test_the_task_listing_carries_the_settlement_a_first_dispute_starts_from(client, monkeypatch):
    # Pinned whole, because the frontend's types are frozen to this shape: a
    # field renamed, dropped or added here breaks them, and an added one may be
    # something the chain and the trace do not already publish.
    monkeypatch.setattr(settings, "dispute_credited_fraction", 1.0)
    lists(monkeypatch, found=settlement(), disputes=())

    r = client.get("/api/tasks/task-1/disputes")

    assert r.status_code == 200
    body = r.json()
    assert body["settlement"] == {
        "job_id_hex": JOB_ID,
        "payer": PAYER,
        "settled_at": 1_700_000_000.0,
        "window_closes_at": 1_700_086_400.0,
        "settled_usdc": 0.25,
        "charge_tx": "abc123",
        "proof_tx": "def456",
        "steps": [
            {
                "step_index": 0,
                "agent_id": "research-agent",
                "agent_name": "Researcher",
                "price_usdc": 0.1,
                "delivered": False,
                "creditable_usdc": 0.0,
                "output_summary": None,
                "paid_usdc": None,
                "receipt_id_hex": None,
                "unpaid_reason": None,
                # ADR 0015: a v1 record moved one total, so no per-step charge or return.
                "planned": {"stroops": 1_000_000, "display": "0.100"},
                "charged": None,
                "returned": None,
                # ADR 0016: a step nobody was paid for has no payee.
                "payee": None,
                "payee_role": None,
                # S2-30: a pre-v3 settlement has no holds.
                "hold_id_hex": None,
                "hold_state": None,
                "release_after": None,
                "release_tx": None,
                "dispute_tx": None,
                "resolve_tx": None,
                "refund_bps": None,
                "held": None,
                "refund": None,
                "paid_out": None,
                "rating": None,
            },
            {
                "step_index": 1,
                "agent_id": "code-agent",
                "agent_name": "Coder",
                "price_usdc": 0.25,
                "delivered": True,
                "creditable_usdc": 0.25,
                "output_summary": "Built a landing page with a signup form",
                "paid_usdc": None,
                "receipt_id_hex": None,
                "unpaid_reason": None,
                "planned": {"stroops": 2_500_000, "display": "0.250"},
                "charged": None,
                "returned": None,
                "payee": None,
                "payee_role": None,
                "hold_id_hex": None,
                "hold_state": None,
                "release_after": None,
                "release_tx": None,
                "dispute_tx": None,
                "resolve_tx": None,
                "refund_bps": None,
                "held": None,
                "refund": None,
                "paid_out": None,
                "rating": None,
            },
        ],
        "policy": {"credited_fraction": 1.0, "funded_by": "platform", "adjudicated_by": "platform"},
        "asset": {"code": "XLM", "issuer": None, "decimals": 7},
        "totals": {
            "authorized": None,
            "planned": {"stroops": 3_500_000, "display": "0.350"},
            "charged": {"stroops": 2_500_000, "display": "0.250"},
            "returned": None,
            "surplus": None,
        },
        "escrow_version": None,
        "escrow_contract": None,
    }
    # Older clients read the deadline at the top level, and it must be the
    # same instant the settlement carries, not a second opinion about it.
    assert body["window_closes_at"] == body["settlement"]["window_closes_at"]


# (fraction configured, the credit on the fixture's 0.25 USDC delivered step).
# A third exercises the 7-decimal rounding, and the out-of-range pair the clamp:
# the receipt must show exactly what an uphold would compute, never its own
# re-derivation of it.
CREDIT_CASES = [
    (1 / 3, 0.0833333),
    (0.5, 0.125),
    (1.5, 0.25),
    (-0.25, 0.0),
]


@pytest.mark.parametrize(
    ("fraction", "credit"), CREDIT_CASES, ids=["a-third-rounded", "half", "above-one-clamped", "negative-clamped"]
)
def test_a_steps_credit_is_the_refunds_own_number(client, monkeypatch, fraction, credit):
    monkeypatch.setattr(settings, "dispute_credited_fraction", fraction)
    lists(monkeypatch, found=settlement(), disputes=())

    steps = client.get("/api/tasks/task-1/disputes").json()["settlement"]["steps"]

    undelivered, delivered = steps
    assert delivered["creditable_usdc"] == refund_svc.credited_amount_usdc(0.25, fraction) == credit
    # Never its price times the fraction: it was not billed, it cannot be
    # disputed, and a receipt that priced a credit for it would promise money
    # nobody can claim.
    assert undelivered["delivered"] is False
    assert undelivered["creditable_usdc"] == 0.0


@pytest.mark.parametrize(
    ("fraction", "stated"),
    [(1 / 3, 0.3333333), (0.5, 0.5), (1.5, 1.0), (-0.25, 0.0)],
    ids=["a-third-rounded", "half", "above-one-clamped", "negative-clamped"],
)
def test_the_policy_states_the_fraction_the_refund_would_apply(client, monkeypatch, fraction, stated):
    # A misconfigured 1.5 is stated as the 1.0 an uphold would really pay, so
    # the policy never promises what the payout would refuse to keep; and who
    # funds and who decides are the trust model, stated with the terms.
    monkeypatch.setattr(settings, "dispute_credited_fraction", fraction)
    lists(monkeypatch, found=settlement(), disputes=())

    policy = client.get("/api/tasks/task-1/disputes").json()["settlement"]["policy"]

    assert policy == {"credited_fraction": stated, "funded_by": "platform", "adjudicated_by": "platform"}


def test_a_v3_settlement_states_the_escrow_funded_arbiter_terms(client, monkeypatch):
    # On escrow v3 the refund comes out of the step's held payout, in the share
    # the arbiter's `resolve` names, up to all of it. No platform credit and no
    # fixed fraction, so the fraction setting has no say here.
    monkeypatch.setattr(settings, "dispute_credited_fraction", 0.5)
    lists(monkeypatch, found=settlement(auth_id_hex="ab" * 32), disputes=())

    policy = client.get("/api/tasks/task-1/disputes").json()["settlement"]["policy"]

    assert policy == {
        "credited_fraction": None,
        "funded_by": "escrow",
        "adjudicated_by": "arbiter",
        "max_refund_bps": 10_000,
    }


def test_the_schema_publishes_both_credit_policies(client):
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    refs = {s["$ref"].rsplit("/", 1)[1] for s in schemas["SettlementView"]["properties"]["policy"]["anyOf"]}

    assert refs == {"CreditPolicy", "EscrowCreditPolicy"}
    escrow = schemas["EscrowCreditPolicy"]["properties"]
    assert escrow["funded_by"]["const"] == "escrow"
    assert escrow["adjudicated_by"]["const"] == "arbiter"


def test_the_task_listing_reports_the_servers_clock(client, monkeypatch):
    # The console corrects its countdown by this, so it must be the real clock
    # read while the request was served — not the settlement time, and not a
    # value cached from an earlier read.
    lists(monkeypatch, found=settlement(), disputes=())

    before = time.time()
    body = client.get("/api/tasks/task-1/disputes").json()
    after = time.time()

    assert before <= body["now"] <= after


def test_a_settlement_recorded_before_summaries_existed_reads_them_as_null(client, monkeypatch):
    # A row written before 4.05 has no `output_summary` key at all, and those
    # settlements are still inside their windows. Read back through the store's
    # own tolerant reader, so this is the row as the route would really get it.
    legacy = steps_from_json(
        '[{"step_index":1,"agent_id":"code-agent","agent_name":"Coder","price_usdc":0.25,"delivered":true}]'
    )
    lists(monkeypatch, found=settlement(steps=legacy), disputes=())

    r = client.get("/api/tasks/task-1/disputes")

    assert r.status_code == 200, r.text
    (step,) = r.json()["settlement"]["steps"]
    # Present and null rather than omitted, so the frontend's frozen type
    # holds for every row — and nothing else about the step is lost with it.
    assert "output_summary" in step
    assert step["output_summary"] is None
    assert step["delivered"] is True
    assert step["creditable_usdc"] == 0.25


@pytest.mark.parametrize("task_id", ["task-unsettled", "task-never-ran"], ids=["unsettled", "unknown"])
def test_the_task_listing_is_an_empty_window_before_settlement(client, monkeypatch, task_id):
    # A running or unpaid task: nothing to dispute, no deadline, and NOT a 404
    # — the console polls this route while the workflow is still going. The
    # store has no settlement for a task it never heard of either, and the
    # route does not try to tell the two apart: both read as the same nothing.
    lists(monkeypatch, found=None, disputes=())

    r = client.get(f"/api/tasks/{task_id}/disputes")

    assert r.status_code == 200
    body = r.json()
    # The clock is present even with nothing to count down to, so the console
    # can take its skew from any read rather than only a settled one.
    assert isinstance(body.pop("now"), float)
    assert body == {
        "task_id": task_id,
        "window_closes_at": None,
        "settlement": None,
        "disputes": [],
        "settlement_state": None,
        "seal": None,
        "seal_kind": None,
        "proof_tx": None,
    }


def test_the_task_read_refusal_never_echoes_the_id_it_refused(client, monkeypatch):
    """The one dispute route that takes caller text and answers about it.

    `require_task_read` refuses with a 404 so task ids stay unenumerable, and
    it used to interpolate the id into the detail. That is not a snake token,
    so `main.http_exception_handler` fell through to its `not_found` fallback
    and copied the caller's own text into `error.message` — on a dependency
    that runs BEFORE the route's `max_length`, so the text was unbounded too.
    """
    monkeypatch.setattr(settings, "task_auth_required", True)
    lists(monkeypatch, found=None, disputes=())
    # No slash anywhere in it: a slash would add a path segment and the router
    # would answer its own 404 before this dependency ever ran.
    hostile = "A" * 4096 + "<script>alert(1)"

    r = client.get(f"/api/tasks/{hostile}/disputes")

    assert r.status_code == 404
    assert r.json()["error"] == {
        "code": "unknown_task",
        "message": "unknown task",
        "request_id": r.headers["x-request-id"],
    }
    # Nowhere in the body, not under `detail` either — the id is already in the
    # path the caller sent and in the access log, joined by that request id.
    assert hostile not in r.text


# ── the challenge mint's expiry is not an activity oracle ───────


def test_the_challenge_expiry_is_coarse_and_never_later_than_the_real_one(client, monkeypatch):
    """A live challenge is handed back AS IS, so its remaining TTL is readable.

    That idempotency is load-bearing — it is what stops an anonymous flood
    cancelling the nonce a buyer is mid-way through signing — so the answer is
    coarsened rather than the behaviour changed. An exact `expires_at` minus a
    five-minute constant is the moment somebody started disputing that step,
    to the second, told to anyone who can name a (job, step).
    """
    real = 1_700_000_000.0 + 293.0  # a live challenge, partway through its TTL

    async def _issue(job_id_hex: str, step_index: int) -> tuple[str, float]:
        return NONCE, real

    monkeypatch.setattr(dispute_svc, "issue_dispute_challenge", _issue)

    body = client.post("/api/disputes/challenge", json={"job_id_hex": JOB_ID, "step_index": 1}).json()

    assert body["expires_at"] % 60 == 0
    # Never later than the truth: the buyer is not told they have longer to
    # sign than they do.
    assert body["expires_at"] <= real
    assert real - body["expires_at"] < 60
    # And the nonce itself is untouched — only the clock is blurred.
    assert body["nonce"] == NONCE


def test_two_reads_of_the_same_live_challenge_report_the_same_expiry(client, monkeypatch):
    # Quantised on the absolute expiry, not on the remaining time, so the
    # answer cannot be sharpened by asking twice and differencing.
    #
    # ONE expiry, as the real idempotent mint returns it: the same live
    # challenge, read twice. The stub used to compute a fresh `time.time()`
    # per call, so the two floors differed whenever a minute boundary fell
    # between the reads — flaky by construction, and not the path described.
    live_expiry = time.time() + 137.0

    async def _issue(job_id_hex: str, step_index: int) -> tuple[str, float]:
        return NONCE, live_expiry

    monkeypatch.setattr(dispute_svc, "issue_dispute_challenge", _issue)
    body = {"job_id_hex": JOB_ID, "step_index": 1}

    first = client.post("/api/disputes/challenge", json=body).json()["expires_at"]
    second = client.post("/api/disputes/challenge", json=body).json()["expires_at"]

    assert first == second == math.floor(live_expiry / 60) * 60


def test_one_client_cannot_mint_past_its_share_of_the_dispute_budget(client, monkeypatch, challenge_stub):
    """Each mint that takes a slot holds it for five minutes out of 200, so one
    client alone could fill the budget and refuse every other buyer. Past the
    per-client limit the answer is 429 with Retry-After, and the service — the
    settlement read and the slot — is never reached."""
    monkeypatch.setattr(settings, "dispute_challenge_rate_limit_per_minute", 3)
    body = {"job_id_hex": JOB_ID, "step_index": 1}

    admitted = [client.post("/api/disputes/challenge", json=body).status_code for _ in range(3)]
    refused = client.post("/api/disputes/challenge", json=body)

    assert admitted == [200, 200, 200]
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "dispute_challenge_rate_limited"
    assert int(refused.headers["retry-after"]) >= 1
    assert len(challenge_stub) == 3


def test_a_refused_mint_still_spends_the_callers_budget(client, monkeypatch):
    """Counted before the service answers, so probing for mintable steps costs
    the prober exactly what minting does."""
    monkeypatch.setattr(settings, "dispute_challenge_rate_limit_per_minute", 2)

    async def _unknown(job_id_hex: str, step_index: int) -> tuple[str, float]:
        raise dispute_error("unknown_job", 404)

    monkeypatch.setattr(dispute_svc, "issue_dispute_challenge", _unknown)
    body = {"job_id_hex": JOB_ID, "step_index": 1}

    codes = [client.post("/api/disputes/challenge", json=body).status_code for _ in range(3)]

    assert codes == [404, 404, 429]


# ── what a refusal SAYS, not just what it is called ─────────────


def test_a_buyers_refusal_carries_the_sentence_the_service_wrote(client, monkeypatch):
    """`dispute_svc` writes a message for the buyer; the envelope used to drop it.

    The handler regenerates `error.message` from the code, which turns
    `dispute_window_closed` into "dispute window closed" and throws away "your
    window closed at ...". Good for disclosure, and it silently falsified the
    docstrings that promise otherwise — `open_dispute`'s "the message says when
    it closed", and the challenge path's "ask for a new one".
    """
    written = "that challenge has expired or was already used — ask for a new one"
    exc = dispute_error("challenge_expired", 400)
    exc.message = written  # type: ignore[attr-defined]

    async def _refuse(**kwargs: object) -> DisputeRecord:
        raise exc

    monkeypatch.setattr(dispute_svc, "open_dispute", _refuse)

    r = client.post("/api/disputes", json=open_body())

    assert r.status_code == 400
    # The stable code is unchanged — no client's mapping moves.
    assert r.json()["error"]["code"] == "challenge_expired"
    assert r.json()["error"]["message"] == written


def test_the_challenge_mint_carries_its_message_too(client, monkeypatch):
    written = "that workflow has no step 9"
    exc = dispute_error("step_not_settled", 409)
    exc.message = written  # type: ignore[attr-defined]

    async def _refuse(job_id_hex: str, step_index: int) -> tuple[str, float]:
        raise exc

    monkeypatch.setattr(dispute_svc, "issue_dispute_challenge", _refuse)

    r = client.post("/api/disputes/challenge", json={"job_id_hex": JOB_ID, "step_index": 9})

    assert r.json()["error"] == {
        "code": "step_not_settled",
        "message": written,
        "request_id": r.headers["x-request-id"],
    }
