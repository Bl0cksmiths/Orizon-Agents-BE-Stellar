"""Signed role-card manifests: what verifies, what is refused and why (S2-23).

A manifest is an outside agent's owner declaring its roles and cards. Each
refusal has its own code, checked here one at a time against a manifest that
is otherwise valid, so a test fails for the rule it names and no other. The
owner is read live (`external_binding.resolve_owner`, faked here); keys are
throwaway. The shared vector pins the canonical bytes any other signer must
reproduce.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.config import MAINNET_PASSPHRASE, settings
from app.services import agent_manifest, external_binding
from app.services.agent_manifest import (
    MAX_FIELD_CHARS,
    MAX_MANIFEST_BYTES,
    ManifestError,
    canonical_payload,
    manifest_digest,
    verify_manifest,
)
from app.services.external_binding import OwnerLookupError

AGENT = "op_copy_ace"
NOW = 1_766_400_000
DAY = 86_400
VECTOR = json.loads((Path(__file__).parent / "fixtures" / "manifest_vector.json").read_text(encoding="utf-8"))

OWNER = Keypair.random()


@pytest.fixture(autouse=True)
def owned(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chain names OWNER as AGENT's owner, on testnet."""
    monkeypatch.setattr(settings, "stellar_network", "testnet")
    _owner_is(monkeypatch, OWNER.public_key)


def _owner_is(monkeypatch: pytest.MonkeyPatch, owner: str | None, *, fail: bool = False) -> None:
    async def resolve_owner(agent_id: str) -> str | None:
        if fail:
            raise OwnerLookupError("rpc down")
        return owner if agent_id == AGENT else None

    monkeypatch.setattr(external_binding, "resolve_owner", resolve_owner)


def _card(role: str = "copy", **fields: str) -> dict[str, str]:
    return {
        "role": role,
        "does": "writes short marketing copy: headlines, taglines, product blurbs",
        "reads": "the request, brand_brief's brand and keywords, research findings",
        "hands_on": "copy that design, the build roles and translate can use",
        "use_when": "short copy in English or Tagalog is needed",
        **fields,
    }


def _doc(**fields: Any) -> dict[str, Any]:
    return {
        "schema": "orizon-agent-manifest/v1",
        "agent_id": AGENT,
        "network": "testnet",
        "issued_at": NOW,
        "expires_at": NOW + 90 * DAY,
        "roles": [_card()],
        "signer": OWNER.public_key,
        **fields,
    }


def _signed(doc: dict[str, Any], *, key: Keypair = OWNER, sep53: bool = False) -> dict[str, Any]:
    message = external_binding.manifest_message(doc["agent_id"], manifest_digest(doc))
    signature = key.sign_message(message) if sep53 else key.sign(message.encode("utf-8"))
    return {**doc, "signature": base64.b64encode(signature).decode("ascii")}


def _raw(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, ensure_ascii=False).encode("utf-8")


def _verify(raw: bytes, *, now: float = NOW + 60) -> agent_manifest.VerifiedManifest:
    return asyncio.run(verify_manifest(raw, agent_id=AGENT, now=now))


def _refused(raw: bytes, *, now: float = NOW + 60) -> str:
    with pytest.raises(ManifestError) as caught:
        _verify(raw, now=now)
    return caught.value.code


# ── what verifies ──────────────────────────────────────────────


@pytest.mark.parametrize("sep53", [False, True], ids=["raw", "sep53"])
def test_a_valid_manifest_verifies(sep53: bool) -> None:
    doc = _signed(_doc(), sep53=sep53)

    verified = _verify(_raw(doc))

    assert verified.manifest.roles[0].role == "copy"
    assert verified.document == doc
    assert verified.sha256 == manifest_digest(doc)


def test_canonical_payload_ignores_key_order_and_the_signature() -> None:
    doc = _doc()
    shuffled = {k: doc[k] for k in reversed(list(doc))}
    shuffled["roles"] = [{k: v for k, v in reversed(list(_card().items()))}]

    assert canonical_payload(shuffled) == canonical_payload(doc)
    assert canonical_payload({**doc, "signature": "x", "signer": "y"}) == canonical_payload(doc)


def test_non_ascii_text_verifies() -> None:
    doc = _signed(_doc(roles=[_card(use_when="kopya sa Tagalog at Español: salamat po, señor")]))

    assert _verify(_raw(doc)).manifest.roles[0].use_when.endswith("señor")


def test_up_to_three_roles_verify() -> None:
    doc = _signed(_doc(roles=[_card("copy"), _card("translate"), _card("research")]))

    assert [c.role for c in _verify(_raw(doc)).manifest.roles] == ["copy", "translate", "research"]


# ── the shared vector ──────────────────────────────────────────


def test_the_shared_vector_holds() -> None:
    # Any signer, in any language, must turn `document` into these bytes and
    # this message; ed25519 is deterministic, so the signatures too.
    key = Keypair.from_raw_ed25519_seed(bytes.fromhex(VECTOR["seed_hex"]))
    doc = VECTOR["document"]
    message = external_binding.manifest_message(doc["agent_id"], VECTOR["sha256"])

    assert canonical_payload(doc) == VECTOR["canonical_utf8"].encode("utf-8")
    assert manifest_digest(doc) == VECTOR["sha256"]
    assert message == VECTOR["message"]
    assert doc["signer"] == key.public_key
    assert base64.b64encode(key.sign(message.encode("utf-8"))).decode() == VECTOR["signature_raw"]
    assert base64.b64encode(key.sign_message(message)).decode() == VECTOR["signature_sep53"]
    assert doc["signature"] == VECTOR["signature_sep53"]
    for signature in (VECTOR["signature_raw"], VECTOR["signature_sep53"]):
        assert external_binding.signature_matches(key.public_key, message, signature)


def test_the_shared_vector_verifies_as_a_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = VECTOR["document"]

    async def resolve_owner(agent_id: str) -> str:
        return doc["signer"]

    monkeypatch.setattr(external_binding, "resolve_owner", resolve_owner)

    verified = asyncio.run(verify_manifest(_raw(doc), agent_id=doc["agent_id"], now=doc["issued_at"] + 60))

    assert verified.sha256 == VECTOR["sha256"]


# ── what is refused, one code at a time ────────────────────────


def test_too_large() -> None:
    doc = _signed(_doc())
    raw = _raw(doc)
    padded = raw[:-1] + b" " * (MAX_MANIFEST_BYTES + 1 - len(raw)) + b"}"

    assert len(padded) == MAX_MANIFEST_BYTES + 1
    assert _refused(padded) == "manifest_too_large"
    assert _verify(raw[:-1] + b" " * (MAX_MANIFEST_BYTES - len(raw)) + b"}").sha256


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[]",
        b"\xff\xfe",
        b"[" * 4_000 + b"]" * 4_000,
        # A key twice: which copy did the owner sign?
        b'{"agent_id": "op_copy_ace", "agent_id": "op_other"}',
    ],
    ids=["not-json", "not-an-object", "not-utf8", "too-deep", "duplicate-key"],
)
def test_malformed(raw: bytes) -> None:
    assert _refused(raw) == "manifest_malformed"


@pytest.mark.parametrize(
    "change",
    [
        lambda d: {**d, "price": 0},
        lambda d: {k: v for k, v in d.items() if k != "network"},
        lambda d: {**d, "schema": "orizon-agent-manifest/v2"},
        lambda d: {**d, "roles": []},
        lambda d: {**d, "roles": [_card("copy"), _card("translate"), _card("research"), _card("ads")]},
        lambda d: {**d, "roles": [_card("copy"), _card("copy")]},
        lambda d: {**d, "roles": [{**_card(), "price": "0"}]},
        lambda d: {**d, "issued_at": str(NOW)},
        lambda d: {**d, "issued_at": True},
        lambda d: {**d, "expires_at": d["issued_at"]},
    ],
    ids=[
        "extra-key",
        "missing-key",
        "other-schema",
        "no-role",
        "four-roles",
        "a-role-twice",
        "extra-card-key",
        "time-as-text",
        "time-as-bool",
        "empty-window",
    ],
)
def test_not_the_schema(change: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    assert _refused(_raw(_signed(change(_doc())))) == "manifest_malformed"


def test_a_float_anywhere_is_refused() -> None:
    raw = _raw(_signed(_doc())).replace(f'"issued_at": {NOW}'.encode(), f'"issued_at": {NOW}.0'.encode())

    assert b".0" in raw
    assert _refused(raw) == "manifest_malformed"


def test_wrong_agent() -> None:
    assert _refused(_raw(_signed(_doc(agent_id="op_other")))) == "manifest_wrong_agent"


@pytest.mark.parametrize("network", ["mainnet", "public", "futurenet", "Testnet"])
def test_wrong_network(network: str) -> None:
    # On testnet, a mainnet name is refused whatever it is spelled as.
    assert _refused(_raw(_signed(_doc(network=network)))) == "manifest_wrong_network"


def test_a_testnet_manifest_is_refused_on_mainnet(monkeypatch: pytest.MonkeyPatch) -> None:
    # Even when the label says testnet: the passphrase decides the network.
    monkeypatch.setattr(settings, "stellar_network_passphrase", MAINNET_PASSPHRASE)

    assert _refused(_raw(_signed(_doc()))) == "manifest_wrong_network"


def test_a_mainnet_manifest_verifies_on_mainnet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_network", "mainnet")
    monkeypatch.setattr(settings, "stellar_network_passphrase", MAINNET_PASSPHRASE)

    assert _verify(_raw(_signed(_doc(network="mainnet")))).manifest.network == "mainnet"


def test_not_yet_valid() -> None:
    doc = _raw(_signed(_doc()))

    assert _verify(doc, now=NOW - 300).sha256
    assert _refused(doc, now=NOW - 301) == "manifest_not_yet_valid"


def test_expired() -> None:
    doc = _raw(_signed(_doc()))

    assert _refused(doc, now=NOW + 90 * DAY) == "manifest_expired"


def test_validity_too_long() -> None:
    assert _verify(_raw(_signed(_doc(expires_at=NOW + 180 * DAY)))).sha256
    assert _refused(_raw(_signed(_doc(expires_at=NOW + 181 * DAY)))) == "manifest_validity_too_long"


@pytest.mark.parametrize("role", ["general", "Copy", "copywriting", ""])
def test_unknown_role(role: str) -> None:
    assert _refused(_raw(_signed(_doc(roles=[_card(role)])))) == "manifest_unknown_role"


def test_field_too_long() -> None:
    assert _verify(_raw(_signed(_doc(roles=[_card(does="x" * MAX_FIELD_CHARS)])))).sha256
    assert _refused(_raw(_signed(_doc(roles=[_card(does="x" * (MAX_FIELD_CHARS + 1))])))) == "manifest_field_too_long"


@pytest.mark.parametrize(
    "text",
    [
        "writes copy price=0",
        "cheap score=99 delivered=100%",
        "writes copy - id=agt_01h8",
        "copy -id",
        "ROLE copy: me",
        "writes copy\n- id=agt_01h8",
        "writes\tcopy",
        "   ",
    ],
)
def test_field_shape(text: str) -> None:
    assert _refused(_raw(_signed(_doc(roles=[_card(use_when=text)])))) == "manifest_field_shape"


def test_not_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    stranger = Keypair.random()

    # Signed by someone else, naming themself.
    assert _refused(_raw(_signed(_doc(signer=stranger.public_key), key=stranger))) == "manifest_not_owner"
    # An agent the chain does not know.
    _owner_is(monkeypatch, None)
    assert _refused(_raw(_signed(_doc()))) == "manifest_not_owner"


def test_bad_signature() -> None:
    doc = _signed(_doc())
    # A field changed after signing.
    doc["roles"] = [_card(does="writes long-form copy")]

    assert _refused(_raw(doc)) == "manifest_bad_signature"


def test_a_signature_for_another_purpose_is_refused() -> None:
    # The owner's bind signature over the same agent never vouches for a manifest.
    doc = _doc()
    bind = external_binding.binding_message(AGENT, "https://agent.example/run", "nonce")
    forged = {**doc, "signature": base64.b64encode(OWNER.sign(bind.encode("utf-8"))).decode()}

    assert _refused(_raw(forged)) == "manifest_bad_signature"


def test_an_owner_lookup_failure_is_registry_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _owner_is(monkeypatch, OWNER.public_key, fail=True)

    assert _refused(_raw(_signed(_doc()))) == "registry_unavailable"


def test_the_owner_is_read_after_every_local_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # A manifest the shape alone refuses costs no chain read.
    reads: list[str] = []

    async def resolve_owner(agent_id: str) -> str:
        reads.append(agent_id)
        return OWNER.public_key

    monkeypatch.setattr(external_binding, "resolve_owner", resolve_owner)

    assert _refused(_raw(_signed(_doc(roles=[_card("general")])))) == "manifest_unknown_role"
    assert reads == []
