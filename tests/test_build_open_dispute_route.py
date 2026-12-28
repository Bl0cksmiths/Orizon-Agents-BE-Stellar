"""POST /api/stellar/build/open-dispute (S2-31): the buyer's unsigned escrow v3 `open_dispute`.

A thin route on `dispute_svc.build_open_dispute` (S2-30): it bounds the body,
calls the service once and renders what comes back. Every rule (the reason,
the job, escrow v3 only, the payer, the step's hold, the window, one dispute a
step) is the service's, so these tests stand the service in and check only
what the route owns: the body bounds, the 200 shape the frontend's decoder
reads, each refusal passed through in the buyer's envelope, and a duplicate
answered with the dispute it duplicates, its free text withheld.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from stellar_sdk import Keypair, StrKey

from app import origin_lock
from app.config import settings
from app.main import app
from app.services import dispute_svc
from app.services.dispute_store import DisputeRecord
from app.services.store_errors import StoreUnavailable

PATH = "/api/stellar/build/open-dispute"
PAYER = Keypair.from_raw_ed25519_seed(bytes(range(32))).public_key
ESCROW_V3 = StrKey.encode_contract(bytes(range(32, 64)))
JOB_ID = "00112233445566778899aabbccddeeff"
HOLD_ID = "ab" * 32
REASON_HASH = "cd" * 32


def body(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "payer": PAYER,
        "job_id_hex": JOB_ID,
        "step_index": 1,
        "reason": "the step returned an empty file",
    }
    fields.update(overrides)
    return fields


def built(**overrides: Any) -> dispute_svc.OpenDisputeBuild:
    fields: dict[str, Any] = {
        "xdr": "AAAA-unsigned-open-dispute",
        "hold_id_hex": HOLD_ID,
        "escrow_contract": ESCROW_V3,
        "reason_hash_hex": REASON_HASH,
        "reason": "the step returned an empty file",
        "release_after": 1_800_000_000,
    }
    fields.update(overrides)
    return dispute_svc.OpenDisputeBuild(**fields)


class BuildService:
    """`dispute_svc.build_open_dispute`, answering one way and recording each call."""

    def __init__(self, answer: dispute_svc.OpenDisputeBuild | BaseException) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> dispute_svc.OpenDisputeBuild:
        self.calls.append(kwargs)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def builds_with(monkeypatch: pytest.MonkeyPatch, answer: dispute_svc.OpenDisputeBuild | BaseException) -> BuildService:
    service = BuildService(answer)
    monkeypatch.setattr(dispute_svc, "build_open_dispute", service)
    return service


def stored_dispute(**overrides: Any) -> DisputeRecord:
    fields: dict[str, Any] = {
        "id": "dsp_first",
        "job_id_hex": JOB_ID,
        "task_id": "task-1",
        "step_index": 1,
        "agent_id": "code-agent",
        "payer": PAYER,
        "reason": "the first thing I said",
        "status": "open",
        "charged_usdc": 0.25,
        "creditable_usdc": 0.25,
        "opened_at": 1_700_000_000.0,
    }
    fields.update(overrides)
    return DisputeRecord(**fields)


# ── the build ──────────────────────────────────────────────────


def test_a_build_answers_the_unsigned_xdr_and_what_it_commits_to(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = builds_with(monkeypatch, built())

    r = client.post(PATH, json=body())

    assert r.status_code == 200, r.text
    # Exactly these six, so the frontend's decoder has nothing to guess: it
    # checks the hold and the escrow against the receipt and its own pin,
    # re-hashes `reason` (the cleaned text it shows) and asserts the call.
    assert r.json() == {
        "xdr": "AAAA-unsigned-open-dispute",
        "hold_id_hex": HOLD_ID,
        "escrow_contract": ESCROW_V3,
        "reason_hash_hex": REASON_HASH,
        "reason": "the step returned an empty file",
        "release_after": 1_800_000_000,
    }
    assert service.calls == [
        {"job_id_hex": JOB_ID, "step_index": 1, "payer": PAYER, "reason": "the step returned an empty file"}
    ]


def test_the_reason_reaches_the_service_as_sent(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # The service cleans and judges it (`_require_reason`); the route neither
    # trims nor rewrites, so what was hashed is the service's one reading.
    service = builds_with(monkeypatch, built(reason="tabs\tand bidi"))
    sent = "  tabs\tand bidi\u202e  "

    assert client.post(PATH, json=body(reason=sent)).status_code == 200
    assert service.calls[0]["reason"] == sent


def test_a_reason_past_the_service_bound_but_inside_the_transport_bound_is_the_service_s_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The edge bound is transport only (4 x MAX_REASON_CHARS): the frontend
    # counts UTF-16 units and the service counts code points once cleaned, so
    # a reason the edge cut at 500 could be one the service would accept.
    service = builds_with(monkeypatch, dispute_svc.DisputeError("reason_invalid", dispute_svc.REASON_RULE, 422))

    r = client.post(PATH, json=body(reason="x" * (dispute_svc.MAX_REASON_CHARS + 1)))

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "reason_invalid"
    assert len(service.calls) == 1


# ── refusals ───────────────────────────────────────────────────

# Every code `build_open_dispute` answers with except the duplicate, which
# carries a body of its own (below).
REFUSALS = [
    ("reason_invalid", 422),
    ("unknown_job", 404),
    ("dispute_offchain", 409),
    ("not_the_payer", 403),
    ("step_not_settled", 409),
    ("hold_not_held", 409),
    ("dispute_window_closed", 409),
    ("authorization_unreadable", 503),
]


@pytest.mark.parametrize(("code", "status"), REFUSALS, ids=[c for c, _ in REFUSALS])
def test_each_refusal_passes_through_in_the_buyer_s_envelope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, code: str, status: int
) -> None:
    builds_with(monkeypatch, dispute_svc.DisputeError(code, f"the service's words for {code}", status))

    r = client.post(PATH, json=body())

    assert r.status_code == status
    assert r.json() == {
        "detail": code,
        "error": {
            "code": code,
            # The message too, as on every buyer route (`refuse_buyer`).
            "message": f"the service's words for {code}",
            "request_id": r.headers["x-request-id"],
        },
    }


@pytest.mark.parametrize("state", ["disputed", "released"])
def test_hold_not_held_tells_the_buyer_the_hold_s_state(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    # A dispute that landed but whose submit answer was lost reads Disputed
    # here; the receipt tells that apart from a released payout by this field.
    builds_with(
        monkeypatch,
        dispute_svc.DisputeError("hold_not_held", f"this step's payment is {state}, not held", 409, state=state),
    )

    r = client.post(PATH, json=body())

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "hold_not_held"
    assert r.json()["error"]["state"] == state


def test_a_refusal_is_logged_without_the_claimed_payer_or_the_reason(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    builds_with(monkeypatch, dispute_svc.DisputeError("hold_not_held", "the hold is disputed", 409))

    with caplog.at_level("INFO", logger="app.routers.stellar"):
        client.post(PATH, json=body(reason="a private complaint"))

    assert f"job_id={JOB_ID} step=1 reason=hold_not_held" in caplog.text
    assert PAYER not in caplog.text
    assert "a private complaint" not in caplog.text


def test_a_duplicate_answers_the_first_dispute_with_its_free_text_withheld(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds_with(
        monkeypatch,
        dispute_svc.DisputeError(
            "duplicate_dispute", "step 1 of this workflow was already disputed", 409, existing=stored_dispute()
        ),
    )

    r = client.post(PATH, json=body())

    assert r.status_code == 409
    answer = r.json()
    assert answer["error"] == {
        "code": "duplicate_dispute",
        "message": "step 1 of this workflow was already disputed",
        "request_id": r.headers["x-request-id"],
    }
    assert answer["dispute"]["id"] == "dsp_first"
    assert answer["dispute"]["status"] == "open"
    # Nobody has signed anything here: the payer is claimed, and a payer's
    # address is public. So the buyer's words stay out, as on every public read.
    assert answer["dispute"]["reason"] == ""
    assert answer["dispute"]["reason_withheld"] is True
    assert "the first thing I said" not in r.text


def test_an_unreachable_store_is_a_503_to_retry(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    builds_with(monkeypatch, StoreUnavailable("dispute record", OSError("connection refused")))

    r = client.post(PATH, json=body())

    assert r.status_code == 503
    assert r.json()["error"]["code"] == "store_unavailable"
    assert r.headers["retry-after"]


def test_a_build_that_cannot_be_simulated_is_build_failed(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    builds_with(monkeypatch, RuntimeError("simulation: HostError(Contract, #11)"))

    r = client.post(PATH, json=body())

    assert r.status_code == 400
    assert r.json()["error"]["code"] == "build_failed"
    assert "HostError" not in r.text


# ── the edge ───────────────────────────────────────────────────

MALFORMED = [
    ("job-id-uppercase", {"job_id_hex": JOB_ID.upper()}),
    ("job-id-short", {"job_id_hex": JOB_ID[:-1]}),
    ("job-id-v3-width", {"job_id_hex": JOB_ID * 2}),
    ("job-id-not-hex", {"job_id_hex": "zz" * 16}),
    ("step-negative", {"step_index": -1}),
    ("step-above-cap", {"step_index": 64}),
    ("payer-lowercase", {"payer": PAYER.lower()}),
    ("payer-contract", {"payer": ESCROW_V3}),
    ("reason-empty", {"reason": ""}),
    ("reason-past-transport-bound", {"reason": "x" * (dispute_svc.MAX_REASON_CHARS * 4 + 1)}),
]


@pytest.mark.parametrize(("label", "overrides"), MALFORMED, ids=[label for label, _ in MALFORMED])
def test_a_malformed_body_never_reaches_the_service(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, label: str, overrides: dict[str, Any]
) -> None:
    service = builds_with(monkeypatch, built())

    r = client.post(PATH, json=body(**overrides))

    assert r.status_code == 422, label
    assert r.json()["error"]["code"] == "validation_error"
    assert service.calls == []


@pytest.mark.parametrize("missing", ["payer", "job_id_hex", "step_index", "reason"])
def test_every_field_is_required(client: TestClient, monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    service = builds_with(monkeypatch, built())
    sent = body()
    del sent[missing]

    assert client.post(PATH, json=sent).status_code == 422
    assert service.calls == []


def test_it_spends_the_stellar_build_budget(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    builds_with(monkeypatch, built())

    r = client.post(PATH, json=body())

    assert r.headers.get("x-ratelimit-limit") is not None
    assert r.headers.get("x-ratelimit-remaining") is not None


def test_only_the_frontend_may_call_it_once_the_lock_is_enforced(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A browser route, so no exemption: under `enforce` a direct call is
    # refused before the service is asked, and the proxied one goes through.
    service = builds_with(monkeypatch, built())
    token = "t" * 48
    monkeypatch.setattr(settings, "frontend_proxy_token", token)
    monkeypatch.setattr(settings, "origin_lock_mode", "enforce")
    origin_lock.stats.reset()
    try:
        direct = client.post(PATH, json=body())
        proxied = client.post(PATH, json=body(), headers={"X-Frontend-Proxy-Token": token})
    finally:
        origin_lock.stats.reset()

    assert direct.status_code == 403
    assert direct.json()["error"]["code"] == "origin_forbidden"
    assert proxied.status_code == 200
    assert len(service.calls) == 1


# ── the published contract ─────────────────────────────────────


def test_the_openapi_publishes_the_route_its_refusals_and_its_shapes() -> None:
    spec = app.openapi()
    operation = spec["paths"][PATH]["post"]
    schemas = spec["components"]["schemas"]

    assert set(operation["responses"]) >= {"200", "400", "403", "404", "409", "422", "503"}
    request = schemas["OpenDisputeBuildReq"]
    assert set(request["required"]) == {"payer", "job_id_hex", "step_index", "reason"}
    assert request["properties"]["reason"]["maxLength"] == dispute_svc.MAX_REASON_CHARS * 4
    assert request["properties"]["step_index"]["maximum"] == 63
    response = schemas["OpenDisputeXdrResponse"]
    assert set(response["properties"]) == {
        "xdr",
        "hold_id_hex",
        "escrow_contract",
        "reason_hash_hex",
        "reason",
        "release_after",
    }
