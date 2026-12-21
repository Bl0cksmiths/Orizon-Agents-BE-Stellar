"""Signed role-card manifests: an outside agent's owner says which roles it plays, and how (S2-23).

An outside agent is placed in roles by its skills unless its owner says
otherwise in a manifest: a small JSON document naming up to three roles, each
with a card in the same four fields a built-in's card has (does, reads, hands
on, use when), signed by the agent's on-chain owner. The planner is shown the
cards as the operator's claims, fenced in its user turn, never in the trusted
block (`orchestrator_svc.render_operator_cards`).

    {
      "schema": "orizon-agent-manifest/v1",
      "agent_id": "op_copy_ace",
      "network": "testnet",
      "issued_at": 1766400000,
      "expires_at": 1773000000,
      "roles": [{"role": "copy", "does": "…", "reads": "…", "hands_on": "…", "use_when": "…"}],
      "signer": "G…",
      "signature": "base64 ed25519, raw or SEP-53"
    }

The signature is over `external_binding.manifest_message(agent_id, sha256)`,
where `sha256` is the digest of the canonical bytes: every field but `signer`
and `signature`, as JSON with every object's keys sorted, no whitespace, and
non-ASCII text kept as UTF-8. The shared test vector
(tests/fixtures/manifest_vector.json) pins those bytes for any other signer.

Verification refuses, with one code each: an oversized body, anything that is
not exactly the schema (an extra key, a duplicate key, a float, more than
three roles or one twice), another agent's manifest, another network's, a
window not yet open, closed or longer than 180 days, a role that is not one
of `roles.ROLES`, a field over 160 characters or shaped like a block entry,
and a signer who is not the agent's owner on chain, read live.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, model_validator

from ..agents.roles import ROLES
from ..config import label_names_mainnet, settings
from . import external_binding

MANIFEST_SCHEMA = "orizon-agent-manifest/v1"
MAX_MANIFEST_BYTES = 8_192
MAX_ROLES = 3
MAX_FIELD_CHARS = 160
MAX_VALIDITY_SECONDS = 180 * 86_400
# How far ahead of this clock a manifest's `issued_at` may be: the signer's
# clock and ours need not agree to the second.
CLOCK_SKEW_SECONDS = 300

# Text shaped like the trusted block's grammar: a `key=value` field, a `- id`
# entry or a `ROLE x:` heading. A card is prose; one that reads as block
# syntax is refused rather than escaped, so no card can pass for an entry.
_SHAPE = re.compile(r"(?:\b[a-z_]+=\S)|(?:^|\s)-\s*id\b|\bROLE\s+[a-z_]+:", re.IGNORECASE)
# Control characters, line breaks included: a card field is one line.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")

# The four fields of a card, in the order a card renders them.
CARD_FIELDS: tuple[str, ...] = ("does", "reads", "hands_on", "use_when")


class ManifestError(ValueError):
    """A manifest refused, with the code the API answers."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RoleCard(BaseModel):
    """One declared role and the operator's card for it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: StrictStr
    does: StrictStr
    reads: StrictStr
    hands_on: StrictStr
    use_when: StrictStr


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    # `schema` is a BaseModel attribute, so the field takes another name.
    schema_id: Literal["orizon-agent-manifest/v1"] = Field(alias="schema")
    agent_id: StrictStr
    network: StrictStr
    issued_at: StrictInt
    expires_at: StrictInt
    roles: tuple[RoleCard, ...] = Field(min_length=1, max_length=MAX_ROLES)
    signer: StrictStr
    signature: StrictStr

    @model_validator(mode="after")
    def _one_card_a_role(self) -> Manifest:
        declared = [card.role for card in self.roles]
        if len(set(declared)) != len(declared):
            raise ValueError("a role is declared twice")
        return self


class VerifiedManifest(NamedTuple):
    manifest: Manifest
    # The document as it was signed: what the store keeps and GET returns.
    document: dict[str, Any]
    sha256: str


def canonical_payload(doc: Mapping[str, Any]) -> bytes:
    """The bytes a manifest's signature covers: every field but `signer` and `signature`.

    Keys sorted at every depth, no whitespace, non-ASCII kept as UTF-8 and
    integers as integers. Any signer in any language reproduces these bytes
    from the same document; the shared test vector pins them.
    """
    body = {k: v for k, v in doc.items() if k not in ("signer", "signature")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def manifest_digest(doc: Mapping[str, Any]) -> str:
    """The lowercase hex sha256 of `canonical_payload(doc)`: what the owner's message names."""
    return hashlib.sha256(canonical_payload(doc)).hexdigest()


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ManifestError("manifest_malformed")
    return dict(pairs)


def _no_float(text: str) -> Any:
    raise ManifestError("manifest_malformed")


def parse_document(raw: bytes) -> dict[str, Any]:
    """The manifest JSON as an object, or `manifest_malformed`.

    Strict past what `json.loads` allows: a key twice (which copy did the
    owner sign?), a float or a NaN (which no canonical form fixes) and
    anything but an object at the top are all refused.
    """
    try:
        doc = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_float=_no_float,
            parse_constant=_no_float,
        )
    except ManifestError:
        raise
    except (ValueError, RecursionError) as exc:
        # UnicodeDecodeError is a ValueError; RecursionError is a body nested
        # past the parser's depth, which 8 KiB of brackets can reach.
        raise ManifestError("manifest_malformed") from exc
    if not isinstance(doc, dict):
        raise ManifestError("manifest_malformed")
    return doc


def _check_network(network: str) -> None:
    """The manifest must name this deployment's network (`STELLAR_NETWORK`)...

    ...and that name must agree with the network this process actually signs
    for (`settings.is_mainnet`, keyed on the passphrase): a mainnet
    deployment accepts only a mainnet name and any other refuses one, so a
    manifest signed for testnet is never honoured on mainnet, or the reverse,
    whatever the label says.
    """
    if network != settings.stellar_network or label_names_mainnet(network) != settings.is_mainnet():
        raise ManifestError("manifest_wrong_network")


def _check_times(m: Manifest, now: float) -> None:
    if m.expires_at <= m.issued_at:
        raise ManifestError("manifest_malformed")
    if m.issued_at > now + CLOCK_SKEW_SECONDS:
        raise ManifestError("manifest_not_yet_valid")
    if m.expires_at <= now:
        raise ManifestError("manifest_expired")
    if m.expires_at - m.issued_at > MAX_VALIDITY_SECONDS:
        raise ManifestError("manifest_validity_too_long")


def _check_cards(m: Manifest) -> None:
    for card in m.roles:
        if card.role not in ROLES:
            raise ManifestError("manifest_unknown_role")
        for name in CARD_FIELDS:
            text = getattr(card, name)
            if len(text) > MAX_FIELD_CHARS:
                raise ManifestError("manifest_field_too_long")
            if not text.strip() or _SHAPE.search(text) or _CONTROL.search(text):
                raise ManifestError("manifest_field_shape")


def check_document(
    doc: Mapping[str, Any], *, agent_id: str, now: float | None = None, network: str | None = None
) -> Manifest:
    """Everything about a manifest that needs no chain read, in the order the codes are listed above.

    `network` is the name the manifest must carry; None means this
    deployment's (`_check_network`). The signing script passes the one the
    operator is signing for, which need not be the machine's own.
    """
    try:
        m = Manifest.model_validate(doc)
    except ValidationError as exc:
        raise ManifestError("manifest_malformed") from exc
    if m.agent_id != agent_id:
        raise ManifestError("manifest_wrong_agent")
    if network is None:
        _check_network(m.network)
    elif m.network != network:
        raise ManifestError("manifest_wrong_network")
    _check_times(m, time.time() if now is None else now)
    _check_cards(m)
    return m


async def verify_manifest(raw: bytes, *, agent_id: str, now: float | None = None) -> VerifiedManifest:
    """`raw` checked as `agent_id`'s manifest, signed by its owner on chain now.

    Raises `ManifestError`: one of the codes above, `manifest_not_owner` when
    the signer is not the owner the registry names, `manifest_bad_signature`
    when the signature does not verify, and `registry_unavailable` when the
    owner could not be read. Ownership is read live, never from the registry
    mirror (`external_binding.resolve_owner` says why): this read is the
    whole authorization.
    """
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_too_large")
    doc = parse_document(raw)
    m = check_document(doc, agent_id=agent_id, now=now)
    try:
        owner = await external_binding.resolve_owner(agent_id)
    except external_binding.OwnerLookupError as exc:
        raise ManifestError("registry_unavailable") from exc
    if owner is None or owner != m.signer:
        raise ManifestError("manifest_not_owner")
    digest = manifest_digest(doc)
    if not external_binding.signature_matches(owner, external_binding.manifest_message(agent_id, digest), m.signature):
        raise ManifestError("manifest_bad_signature")
    return VerifiedManifest(manifest=m, document=doc, sha256=digest)
