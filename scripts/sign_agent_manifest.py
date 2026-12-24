#!/usr/bin/env python3
"""Sign an agent's role-card manifest with its owner's key, and optionally publish it (S2-23).

    export OWNER_SECRET=S...            # the agent owner's seed, in YOUR shell only
    python scripts/sign_agent_manifest.py --secret-env OWNER_SECRET --in card.json --out manifest.json
    python scripts/sign_agent_manifest.py --secret-env OWNER_SECRET --in card.json --out manifest.json --upload

`card.json` holds what the operator writes: the agent id and up to three role
cards (docs/operators/manifest.md has the format and an example):

    {"agent_id": "op_copy_ace",
     "roles": [{"role": "copy", "does": "...", "reads": "...", "hands_on": "...", "use_when": "..."}]}

The script fills in the rest — the schema, the network, `issued_at` (now) and
`expires_at` (`--days` later, 90 by default), the signer — checks the result
by the same rules the API applies, signs it SEP-53 (what Freighter's
`signMessage` produces) and writes it to `--out`. With `--upload` it then
PUTs the file to `{--api}/api/agents/{agent_id}/manifest`.

The seed is read from the environment variable `--secret-env` NAMES, never
from an argument, so it is in no shell history and no process list; a seed
pasted where the name goes is refused without being echoed. Nothing this
script prints carries it. `--api` defaults to https://orizons.xyz: uploads
go through the site, because the API host answers 403 to unkeyed callers
when the origin lock is on.

Exit codes: 0 signed (and stored, with --upload); 2 refused before signing
(bad arguments, a bad seed, a card the API would refuse); 3 signed, but the
upload failed — the file in --out is good, and may be uploaded again.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

# The repo root on sys.path so the `app` package resolves without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402  (after the sys.path bootstrap above)
from stellar_sdk import Keypair  # noqa: E402

from app.services import agent_manifest, external_binding  # noqa: E402

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_UPLOAD_FAILED = 3

DEFAULT_API = "https://orizons.xyz"
DEFAULT_DAYS = 90
UPLOAD_TIMEOUT_SECONDS = 20.0

_ENV_NAME = re.compile(r"^[A-Za-z_]\w*$", re.ASCII)
# A seed is ALSO a valid variable name (upper-case base32), so it is refused by
# shape before the name rule is asked (scripts/lifecycle/cli.py's rule).
_SEED_SHAPE = re.compile(r"^S[A-Z2-7]{55}$")


class Refused(Exception):
    """Why the script will not sign. Its text never carries a secret."""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python scripts/sign_agent_manifest.py",
        description="Sign an agent's role-card manifest with its owner's key, and optionally publish it.",
    )
    p.add_argument(
        "--secret-env",
        required=True,
        metavar="NAME",
        help="NAME of the environment variable holding the agent owner's S... seed (never the seed itself)",
    )
    p.add_argument("--in", dest="card", required=True, type=Path, help="the card file: agent_id and roles")
    p.add_argument("--out", required=True, type=Path, help="where to write the signed manifest")
    p.add_argument("--network", default="testnet", help="the network the agent is registered on (default testnet)")
    p.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"how long the manifest counts, in days (default {DEFAULT_DAYS}, at most 180)",
    )
    p.add_argument("--upload", action="store_true", help="PUT the signed manifest to the API once written")
    p.add_argument("--api", default=DEFAULT_API, help=f"the site to upload through (default {DEFAULT_API})")
    return p


def _owner_key(name: str, environ: Mapping[str, str]) -> Keypair:
    if _SEED_SHAPE.match(name) or not _ENV_NAME.match(name):
        raise Refused(
            "--secret-env takes the NAME of an environment variable, and what was given is not one (not shown)"
        )
    secret = environ.get(name, "").strip()
    if not secret:
        raise Refused(f"the environment variable {name} is unset or empty")
    try:
        return Keypair.from_secret(secret)
    except Exception:
        raise Refused(f"{name} does not hold a valid Stellar secret seed (not shown)") from None


def _read_card(path: Path) -> dict[str, Any]:
    try:
        card = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read the card {path}: {type(exc).__name__}") from None
    if not isinstance(card, dict) or set(card) != {"agent_id", "roles"}:
        raise Refused('the card must be an object with exactly "agent_id" and "roles"')
    return card


def sign(card: Mapping[str, Any], key: Keypair, *, network: str, days: int, now: float) -> dict[str, Any]:
    """The signed manifest for `card`, checked by the API's own rules first (`agent_manifest.check_document`)."""
    issued_at = int(now)
    doc: dict[str, Any] = {
        "schema": agent_manifest.MANIFEST_SCHEMA,
        "agent_id": card["agent_id"],
        "network": network,
        "issued_at": issued_at,
        "expires_at": issued_at + days * 86_400,
        "roles": card["roles"],
        "signer": key.public_key,
    }
    message = external_binding.manifest_message(str(card["agent_id"]), agent_manifest.manifest_digest(doc))
    doc["signature"] = base64.b64encode(key.sign_message(message)).decode("ascii")
    try:
        agent_manifest.check_document(doc, agent_id=str(card["agent_id"]), now=now, network=network)
    except agent_manifest.ManifestError as exc:
        raise Refused(f"the API would refuse this manifest: {exc.code}") from None
    return doc


def _upload(api: str, doc: Mapping[str, Any], body: bytes, transport: httpx.BaseTransport | None) -> httpx.Response:
    url = f"{api.rstrip('/')}/api/agents/{doc['agent_id']}/manifest"
    with httpx.Client(transport=transport, timeout=UPLOAD_TIMEOUT_SECONDS, follow_redirects=False) as client:
        return client.put(url, content=body, headers={"content-type": "application/json"})


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.time,
    stream: TextIO | None = None,
) -> int:
    out = stream or sys.stdout
    args = build_parser().parse_args(argv)
    try:
        if not 1 <= args.days <= agent_manifest.MAX_VALIDITY_SECONDS // 86_400:
            raise Refused("--days must be between 1 and 180")
        if not args.api.startswith("https://"):
            raise Refused("--api must be an https:// URL")
        key = _owner_key(args.secret_env, os.environ if environ is None else environ)
        doc = sign(_read_card(args.card), key, network=args.network, days=args.days, now=clock())
    except Refused as exc:
        print(f"REFUSED: {exc}", file=out)
        return EXIT_REFUSED

    body = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    args.out.write_bytes(body)
    print(f"signed: {args.out} agent={doc['agent_id']} signer={doc['signer']} expires_at={doc['expires_at']}", file=out)
    if not args.upload:
        print(
            f"upload it with --upload, or PUT it to {args.api.rstrip('/')}/api/agents/{doc['agent_id']}/manifest",
            file=out,
        )
        return EXIT_OK

    try:
        response = _upload(args.api, doc, body, transport)
    except httpx.HTTPError as exc:
        print(f"upload failed: {type(exc).__name__}; {args.out} is signed and may be uploaded again", file=out)
        return EXIT_UPLOAD_FAILED
    if response.status_code != 200:
        try:
            code = response.json()["error"]["code"]
        except (ValueError, KeyError, TypeError):
            code = "-"
        print(f"upload refused: HTTP {response.status_code} {code}", file=out)
        return EXIT_UPLOAD_FAILED
    stored = response.json()
    print(f"stored: roles={','.join(r['role'] for r in stored['roles'])} sha256={stored['sha256']}", file=out)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
