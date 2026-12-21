"""PUT and GET /api/agents/{agent_id}/manifest: an owner publishes its agent's role cards (S2-23).

Driven through the app, so the body cap, the status codes and the store are
the ones production serves. The owner is faked (`resolve_owner`); keys are
throwaway. Every refusal leaves the store as it was.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.config import settings
from app.services import external_binding, manifest_store
from app.services.agent_manifest import MAX_MANIFEST_BYTES, manifest_digest
from app.services.external_binding import OwnerLookupError

AGENT = "op_copy_ace"
URL = f"/api/agents/{AGENT}/manifest"
OWNER = Keypair.random()
DAY = 86_400


@pytest.fixture(autouse=True)
def owned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The chain names OWNER as AGENT's owner; every lookup is recorded."""
    monkeypatch.setattr(settings, "stellar_network", "testnet")
    return _owner_is(monkeypatch, OWNER.public_key)


def _owner_is(monkeypatch: pytest.MonkeyPatch, owner: str | None, *, fail: bool = False) -> list[str]:
    calls: list[str] = []

    async def resolve_owner(agent_id: str) -> str | None:
        calls.append(agent_id)
        if fail:
            raise OwnerLookupError("rpc down")
        return owner

    monkeypatch.setattr(external_binding, "resolve_owner", resolve_owner)
    return calls


def _manifest(*, issued_at: int | None = None, role: str = "copy", key: Keypair = OWNER, **fields: Any) -> bytes:
    issued = int(time.time()) - 60 if issued_at is None else issued_at
    doc: dict[str, Any] = {
        "schema": "orizon-agent-manifest/v1",
        "agent_id": AGENT,
        "network": "testnet",
        "issued_at": issued,
        "expires_at": issued + 90 * DAY,
        "roles": [
            {
                "role": role,
                "does": "writes short marketing copy: headlines, taglines, product blurbs",
                "reads": "the request, brand_brief's brand and keywords, research findings",
                "hands_on": "copy that design, the build roles and translate can use",
                "use_when": "short copy in English or Tagalog is needed",
            }
        ],
        "signer": key.public_key,
        **fields,
    }
    message = external_binding.manifest_message(AGENT, manifest_digest(doc))
    doc["signature"] = base64.b64encode(key.sign_message(message)).decode("ascii")
    return json.dumps(doc).encode("utf-8")


def _put(client, body: bytes):
    return client.put(URL, content=body, headers={"content-type": "application/json"})


def _stored() -> manifest_store.StoredManifest | None:
    return asyncio.run(manifest_store.get_manifest_store().get(AGENT))


def test_a_signed_manifest_is_stored_and_read_back(client) -> None:
    body = _manifest()

    put = _put(client, body)
    got = client.get(URL)

    assert put.status_code == 200, put.text
    assert got.status_code == 200
    assert got.json() == put.json()
    answer = put.json()
    assert answer["agent_id"] == AGENT
    assert answer["source"] == "upload"
    assert answer["signer"] == OWNER.public_key
    assert [r["role"] for r in answer["roles"]] == ["copy"]
    assert answer["sha256"] == manifest_digest(json.loads(body))
    assert answer["manifest"] == json.loads(body)
    # Planning sees it at once, through the mirror.
    assert [r.role for r in manifest_store.declared_roles(AGENT, OWNER.public_key)] == ["copy"]


def test_a_newer_manifest_replaces_the_stored_one(client) -> None:
    now = int(time.time())
    _put(client, _manifest(issued_at=now - 120))

    newer = _put(client, _manifest(issued_at=now - 60, role="translate"))

    assert newer.status_code == 200
    assert [r["role"] for r in client.get(URL).json()["roles"]] == ["translate"]


def test_a_replayed_older_manifest_is_stale_and_changes_nothing(client) -> None:
    now = int(time.time())
    older = _manifest(issued_at=now - 120)
    _put(client, older)
    _put(client, _manifest(issued_at=now - 60, role="translate"))
    before = _stored()

    replay = _put(client, older)

    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "manifest_stale"
    assert _stored() == before


def test_the_same_manifest_again_is_a_200(client) -> None:
    body = _manifest()

    assert [_put(client, body).status_code for _ in range(2)] == [200, 200]


@pytest.mark.parametrize("forgery", ["stranger", "tampered"])
def test_a_wrong_owner_and_a_bad_signature_answer_the_same_401(client, forgery: str) -> None:
    if forgery == "stranger":
        body = _manifest(key=Keypair.random())
    else:
        doc = json.loads(_manifest())
        doc["roles"][0]["does"] = "writes long-form copy"
        body = json.dumps(doc).encode()

    response = _put(client, body)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "manifest_not_owner"
    assert _stored() is None


def test_an_owner_lookup_outage_is_a_503_and_stores_nothing(client, monkeypatch: pytest.MonkeyPatch) -> None:
    _owner_is(monkeypatch, OWNER.public_key, fail=True)

    response = _put(client, _manifest())

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "registry_unavailable"
    assert _stored() is None


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"not json", "manifest_malformed"),
        (_manifest(role="general"), "manifest_unknown_role"),
        (_manifest(network="mainnet"), "manifest_wrong_network"),
        (_manifest(issued_at=1_000_000_000), "manifest_expired"),
    ],
    ids=["malformed", "unknown-role", "wrong-network", "expired"],
)
def test_any_other_refusal_is_a_422_with_its_code(client, owned: list[str], body: bytes, code: str) -> None:
    response = _put(client, body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == code
    assert _stored() is None
    # Refused before the chain was asked.
    assert owned == []


def test_another_agents_manifest_is_refused(client) -> None:
    response = client.put("/api/agents/op_other/manifest", content=_manifest())

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "manifest_wrong_agent"


def test_the_body_cap_holds_before_any_parse(client, owned: list[str]) -> None:
    # Nine KiB of anything: refused on size, never parsed, never a chain read.
    response = _put(client, b"{" + b" " * (MAX_MANIFEST_BYTES + 1024))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "manifest_too_large"
    assert owned == []
    assert _stored() is None


def test_an_agent_with_no_manifest_is_a_404(client) -> None:
    response = client.get(URL)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "manifest_not_found"


def test_a_bad_agent_id_is_refused_by_the_path(client) -> None:
    assert client.put("/api/agents/has space/manifest", content=_manifest()).status_code == 422
