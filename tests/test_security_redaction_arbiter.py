"""ARBITER_SIGNING_KEY is masked by exact value in every log line (S2-30, D-13).

The arbiter's key signs every v3 `resolve`, so one in a log is a key that can
move any disputed hold; a 24-word mnemonic has no shape the token pass
recognises, so only the exact-value pass can catch it.
"""

from __future__ import annotations

import pytest
from stellar_sdk import Keypair

from app import security
from app.config import settings

MNEMONIC = " ".join(["abandon"] * 23 + ["art"])


@pytest.mark.parametrize("secret", [Keypair.random().secret, MNEMONIC], ids=["secret", "mnemonic"])
def test_arbiter_key_is_masked_by_exact_value(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setattr(settings, "arbiter_signing_key", f" {secret} ")

    assert secret in security._configured_secrets()
    assert security.redact_secrets(f"resolve signed with {secret} failed") == "resolve signed with [redacted] failed"
