"""The arbiter's routes (S2-30): `POST /api/disputes/{id}/resolve` and a v3 reject.

`require_arbiter` is the operator key, fail closed, then ARBITER_SIGNING_KEY:
the key first, so an anonymous caller learns nothing about how the deployment
is configured (D-052). The v2 refund switch does not gate v3 (OD-E5): a v3
dispute can be rejected with DISPUTE_REFUNDS_ENABLED off, a v2 one cannot.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from stellar_sdk import Keypair

from app import origin_lock
from app.config import settings
from app.security import require_arbiter
from app.services import dispute_svc
from app.services.dispute_store import DisputeRecord

RESOLVE = "/api/disputes/dsp_0000000000000000/resolve"
REJECT = "/api/disputes/dsp_0000000000000000/reject"
KEY = {"X-API-Key": "secret-key"}


def guard(supplied: str | None) -> HTTPException | None:
    try:
        asyncio.run(require_arbiter(supplied))
    except HTTPException as e:
        return e
    return None


def test_require_arbiter_key_first(hermetic_settings) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = ""
    refused = guard(None)
    assert refused is not None and (refused.status_code, refused.detail) == (401, "invalid_api_key")


def test_require_arbiter_without_api_key_is_503(hermetic_settings) -> None:
    hermetic_settings.arbiter_signing_key = Keypair.random().secret
    refused = guard("anything")
    assert refused is not None and (refused.status_code, refused.detail) == (503, "adjudication_not_configured")


def test_require_arbiter_without_arbiter_key_is_503(hermetic_settings) -> None:
    hermetic_settings.api_key = "secret-key"
    refused = guard("secret-key")
    assert refused is not None and (refused.status_code, refused.detail) == (503, "arbiter_not_configured")


def test_require_arbiter_admits_with_both(hermetic_settings) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = Keypair.random().secret
    assert guard("secret-key") is None


def test_require_arbiter_ignores_the_refund_switch(hermetic_settings, monkeypatch) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = Keypair.random().secret
    monkeypatch.setattr(settings, "dispute_refunds_enabled", False)
    assert guard("secret-key") is None


def test_resolve_is_origin_lock_exempt_with_the_key() -> None:
    assert ("POST", "/api/disputes/{dispute_id}/resolve") in {
        (e.method, e.template) for e in origin_lock.EXEMPTIONS if e.keyed
    }


def test_resolve_route_requires_the_key(client, hermetic_settings) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = Keypair.random().secret
    resp = client.post(RESOLVE, json={"refund_bps": 0, "note": "n"})
    assert resp.status_code == 401


def test_resolve_route_passes_bps_and_note(client, hermetic_settings, monkeypatch) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = Keypair.random().secret
    seen: list[tuple[str, int, str]] = []

    async def resolve(dispute_id: str, *, refund_bps: int, note: str) -> DisputeRecord:
        seen.append((dispute_id, refund_bps, note))
        return DisputeRecord(
            id=dispute_id,
            job_id_hex="cd" * 16,
            task_id="t",
            step_index=0,
            agent_id="agt_a",
            payer=Keypair.random().public_key,
            reason="r",
            status="refunded",
            charged_usdc=0.12,
            creditable_usdc=0.12,
            opened_at=1.0,
            refund_tx="ee" * 32,
            note=note,
            credited_usdc=0.06,
        )

    monkeypatch.setattr(dispute_svc, "resolve", resolve)
    resp = client.post(RESOLVE, json={"refund_bps": 5000, "note": "half"}, headers=KEY)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "refunded"
    assert seen == [("dsp_0000000000000000", 5000, "half")]


@pytest.mark.parametrize(
    "body", [{"refund_bps": 10_001, "note": "n"}, {"refund_bps": 0}, {"refund_bps": 0, "note": ""}]
)
def test_resolve_route_validates_the_body(client, hermetic_settings, body) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = Keypair.random().secret
    assert client.post(RESOLVE, json=body, headers=KEY).status_code == 422


def test_resolve_route_maps_refusals(client, hermetic_settings, monkeypatch) -> None:
    hermetic_settings.api_key = "secret-key"
    hermetic_settings.arbiter_signing_key = Keypair.random().secret

    async def resolve(dispute_id: str, *, refund_bps: int, note: str) -> DisputeRecord:
        raise dispute_svc.DisputeError("use_uphold", "v2", 409)

    monkeypatch.setattr(dispute_svc, "resolve", resolve)
    resp = client.post(RESOLVE, json={"refund_bps": 0, "note": "n"}, headers=KEY)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "use_uphold"


def test_v3_reject_passes_with_refunds_off(client, hermetic_settings, monkeypatch) -> None:
    hermetic_settings.api_key = "secret-key"
    monkeypatch.setattr(settings, "dispute_refunds_enabled", False)

    async def is_v3(dispute_id: str) -> bool:
        return True

    called: list[str] = []

    async def reject(dispute_id: str, *, note: str) -> DisputeRecord:
        called.append(note)
        raise dispute_svc.DisputeError("arbiter_not_configured", "no key", 503)

    monkeypatch.setattr(dispute_svc, "is_v3_dispute_id", is_v3)
    monkeypatch.setattr(dispute_svc, "reject", reject)
    resp = client.post(REJECT, json={"note": "fine"}, headers=KEY)
    assert called == ["fine"]
    assert resp.json()["error"]["code"] == "arbiter_not_configured"


def test_v2_reject_still_refused_with_refunds_off(client, hermetic_settings, monkeypatch) -> None:
    hermetic_settings.api_key = "secret-key"
    monkeypatch.setattr(settings, "dispute_refunds_enabled", False)
    resp = client.post(REJECT, json={"note": "fine"}, headers=KEY)
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "dispute_refunds_disabled"
