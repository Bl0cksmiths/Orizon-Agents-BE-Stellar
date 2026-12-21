"""The operator's manifest signing script (`scripts/sign_agent_manifest.py`, S2-23).

What it signs must verify by the API's own rules, and the owner's seed must
never leave the environment variable it was read from: not into argv, not
into the output, not into the file. Uploads go through a mocked transport;
keys are throwaway.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
from stellar_sdk import Keypair

from app.config import settings
from app.services import agent_manifest, external_binding
from scripts import sign_agent_manifest as script

AGENT = "op_copy_ace"
NOW = 1_766_400_000.0
OWNER = Keypair.random()
ENV = {"OWNER_SECRET": OWNER.secret}


def _card(tmp_path: Path, role: str = "copy") -> Path:
    path = tmp_path / "card.json"
    path.write_text(
        json.dumps(
            {
                "agent_id": AGENT,
                "roles": [
                    {
                        "role": role,
                        "does": "writes short marketing copy: headlines, taglines, product blurbs",
                        "reads": "the request, brand_brief's brand and keywords, research findings",
                        "hands_on": "copy that design, the build roles and translate can use",
                        "use_when": "short copy in English or Tagalog is needed",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def _run(tmp_path: Path, *extra: str, environ=ENV, transport=None, role: str = "copy") -> tuple[int, str, Path]:
    out = io.StringIO()
    target = tmp_path / "manifest.json"
    argv = ["--secret-env", "OWNER_SECRET", "--in", str(_card(tmp_path, role)), "--out", str(target), *extra]
    code = script.main(argv, environ=environ, transport=transport, clock=lambda: NOW, stream=out)
    return code, out.getvalue(), target


def test_a_signed_manifest_verifies_by_the_apis_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_network", "testnet")

    async def resolve_owner(agent_id: str) -> str:
        return OWNER.public_key

    monkeypatch.setattr(external_binding, "resolve_owner", resolve_owner)

    code, printed, target = _run(tmp_path)

    assert code == script.EXIT_OK
    raw = target.read_bytes()
    verified = asyncio.run(agent_manifest.verify_manifest(raw, agent_id=AGENT, now=NOW + 60))
    assert verified.manifest.signer == OWNER.public_key
    assert verified.manifest.expires_at - verified.manifest.issued_at == 90 * 86_400
    assert f"signed: {target}" in printed


def test_the_seed_never_leaves_the_environment(tmp_path: Path) -> None:
    code, printed, target = _run(tmp_path)

    assert code == script.EXIT_OK
    assert OWNER.secret not in printed
    assert OWNER.secret not in target.read_text(encoding="utf-8")


def test_a_seed_pasted_for_the_name_is_refused_unechoed(tmp_path: Path) -> None:
    out = io.StringIO()
    argv = ["--secret-env", OWNER.secret, "--in", str(_card(tmp_path)), "--out", str(tmp_path / "m.json")]

    code = script.main(argv, environ=ENV, clock=lambda: NOW, stream=out)

    assert code == script.EXIT_REFUSED
    assert OWNER.secret not in out.getvalue()
    assert not (tmp_path / "m.json").exists()


@pytest.mark.parametrize("environ", [{}, {"OWNER_SECRET": "not-a-seed"}], ids=["unset", "not-a-seed"])
def test_a_missing_or_bad_seed_is_refused(tmp_path: Path, environ: dict[str, str]) -> None:
    code, printed, target = _run(tmp_path, environ=environ)

    assert code == script.EXIT_REFUSED
    assert "not-a-seed" not in printed
    assert not target.exists()


def test_a_card_the_api_would_refuse_is_never_signed(tmp_path: Path) -> None:
    code, printed, target = _run(tmp_path, role="general")

    assert code == script.EXIT_REFUSED
    assert "manifest_unknown_role" in printed
    assert not target.exists()


@pytest.mark.parametrize("days", ["0", "181"])
def test_the_window_is_held_to_the_apis_limit(tmp_path: Path, days: str) -> None:
    assert _run(tmp_path, "--days", days)[0] == script.EXIT_REFUSED


def test_upload_puts_the_file_through_the_site(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        doc = json.loads(request.content)
        return httpx.Response(200, json={"roles": doc["roles"], "sha256": agent_manifest.manifest_digest(doc)})

    code, printed, target = _run(tmp_path, "--upload", transport=httpx.MockTransport(handler))

    assert code == script.EXIT_OK
    (request,) = seen
    assert request.method == "PUT"
    assert str(request.url) == f"https://orizons.xyz/api/agents/{AGENT}/manifest"
    assert request.content == target.read_bytes()
    assert "stored: roles=copy" in printed


def test_a_refused_upload_keeps_the_signed_file(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": "manifest_not_owner"}})

    code, printed, target = _run(tmp_path, "--upload", transport=httpx.MockTransport(handler))

    assert code == script.EXIT_UPLOAD_FAILED
    assert "HTTP 401 manifest_not_owner" in printed
    assert target.exists()


def test_the_api_must_be_https(tmp_path: Path) -> None:
    assert _run(tmp_path, "--upload", "--api", "http://orizons.xyz")[0] == script.EXIT_REFUSED
