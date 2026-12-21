"""Secret redaction for log text (`app/security.py`).

A library can log a provider's error verbatim — agno does, at ERROR — so the
guarantee that no credential reaches a log line has to hold for text this
codebase never wrote. These tests pin both halves of the mask: this
deployment's own configured values, and secret-shaped tokens from anywhere.

Keys are generated per test run, never copied from a real account.
"""

from __future__ import annotations

import io
import json
import logging
import sys

import pytest
from stellar_sdk import Keypair, StrKey

from app import security
from app.config import settings


@pytest.fixture
def secrets_configured(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = {
        "openai_api_key": "sk-proj-" + "a1B2c3D4" * 4,
        "pdax_password": "correct-horse-battery-staple",
        "database_url": "postgresql://orizon:s3cr3t-pa55word@db.internal:5432/orizon",
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    return values


def test_a_configured_secret_is_masked_wherever_it_appears(secrets_configured: dict[str, str]) -> None:
    text = f"login failed for pdax with {secrets_configured['pdax_password']} (retrying)"

    assert security.redact_secrets(text) == "login failed for pdax with [redacted] (retrying)"


def test_secret_shaped_tokens_are_masked_even_when_they_are_not_ours() -> None:
    # A provider echoing back a rejected key, or a seed pasted into an error:
    # neither is this deployment's configured value, so only the shape pass
    # can catch it.
    foreign_seed = Keypair.random().secret
    text = f"auth rejected for sk-live-{'Zz9_' * 6} while signing with {foreign_seed}"

    masked = security.redact_secrets(text)

    assert masked == "auth rejected for [redacted] while signing with [redacted]"


def test_public_identifiers_are_never_mistaken_for_secrets() -> None:
    # The service logs these constantly; masking any of them would blind the
    # logs to exactly the addresses and hashes an incident is traced by.
    public_key = Keypair.random().public_key
    contract_id = StrKey.encode_contract(bytes(range(32)))
    tx_hash = "ab" * 32
    text = f"submitted by {public_key} to {contract_id} in tx {tx_hash}"

    assert security.redact_secrets(text) == text


def test_a_secret_embedded_in_a_longer_one_is_masked_whole(
    secrets_configured: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The database password is also configured on its own. Masked shortest
    # first, the URL would log as "postgresql://orizon:[redacted]@db..." —
    # host and user leaked, and the "whole URL is secret" rule broken.
    monkeypatch.setattr(settings, "api_key", "s3cr3t-pa55word")
    text = f"pool failed: {secrets_configured['database_url']}"

    assert security.redact_secrets(text) == "pool failed: [redacted]"


def test_each_channel_secret_is_masked_by_exact_value_and_so_is_the_whole_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every real channel secret also has the S… shape the shape pass masks, so
    # the exact-value contract is pinned on the list itself: the joined value
    # (masked first, being longest) and each entry, wherever either appears.
    first, second = Keypair.random().secret, Keypair.random().secret
    monkeypatch.setattr(settings, "channel_account_secrets", f" {first} ,{second}")

    configured = security._configured_secrets()

    assert f"{first} ,{second}" in configured
    assert first in configured
    assert second in configured
    masked = security.redact_secrets(f"pool built from {first} and {second}")

    assert masked == "pool built from [redacted] and [redacted]"


def test_a_value_too_short_to_be_a_credential_is_not_masked_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    # A misconfigured short API_KEY must not shred every log line containing
    # that common string; it is a config error to report, not text to hide.
    monkeypatch.setattr(settings, "api_key", "demo")

    assert security.redact_secrets("demo intent decomposed") == "demo intent decomposed"


def _record(msg: str, *args: object, exc_info: object = None) -> logging.LogRecord:
    return logging.LogRecord("agno", logging.ERROR, __file__, 1, msg, args, exc_info)  # type: ignore[arg-type]


def test_the_filter_masks_a_secret_passed_as_a_log_argument(secrets_configured: dict[str, str]) -> None:
    # The format string is innocent; the secret rides in the args, which is
    # how agno logs a provider error ("Error in Agent run: %s").
    record = _record("Error in Agent run: %s", f"401 invalid key {secrets_configured['openai_api_key']}")

    assert security.SecretRedactionLogFilter().filter(record) is record
    assert record.getMessage() == "Error in Agent run: 401 invalid key [redacted]"
    assert record.args is None


def test_the_filter_leaves_a_clean_record_untouched(secrets_configured: dict[str, str]) -> None:
    # Nothing to mask: msg and args stay the very objects the caller logged,
    # so structured consumers downstream see the record as it was written.
    args = ("agt_11c0", 3)
    record = _record("plan for %s has %d steps", *args)
    original_msg = record.msg

    security.SecretRedactionLogFilter().filter(record)

    assert record.msg is original_msg
    assert record.args == args


def test_the_filter_masks_a_secret_inside_a_traceback(secrets_configured: dict[str, str]) -> None:
    # Formatters render exc_info after filters run, so a traceback carrying a
    # secret would slip past a message-only mask. It is folded in, masked.
    try:
        raise ConnectionError(f"could not connect to {secrets_configured['database_url']}")
    except ConnectionError:
        record = _record("binding store unavailable", exc_info=sys.exc_info())

    security.SecretRedactionLogFilter().filter(record)

    rendered = record.getMessage()
    assert secrets_configured["database_url"] not in rendered
    assert "could not connect to [redacted]" in rendered
    assert rendered.startswith("binding store unavailable\nTraceback")
    assert record.exc_info is None


def test_the_filter_keeps_a_clean_traceback_structured(secrets_configured: dict[str, str]) -> None:
    # Nothing to mask in the traceback: exc_info stays, so the handler's own
    # formatter renders it exactly as it did before this filter existed.
    try:
        raise ValueError("plan has no steps")
    except ValueError:
        exc = sys.exc_info()
        record = _record("decompose failed", exc_info=exc)

    security.SecretRedactionLogFilter().filter(record)

    assert record.exc_info is exc
    assert record.getMessage() == "decompose failed"


def test_a_provider_masked_key_is_masked_to_the_last_character() -> None:
    # OpenAI quotes a rejected key back partly starred. The visible tail is
    # still key material, so the whole token goes, not just its prefix.
    text = "Incorrect API key provided: sk-proj-abc*****wxyz. Check your key."

    assert security.redact_secrets(text) == "Incorrect API key provided: [redacted]. Check your key."


def test_agno_logs_leave_through_the_redacting_json_handler(
    secrets_configured: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # agno logs a provider failure verbatim at ERROR on its own logger. It
    # must reach the root handler (JSON, request id, redaction) rather than
    # the Rich console handler agno installs for itself.
    from app import main

    agno_logger = logging.getLogger("agno")
    assert agno_logger.handlers == []
    assert agno_logger.propagate is True
    assert main._log_handler in logging.getLogger().handlers

    sink = io.StringIO()
    previous = main._log_handler.setStream(sink)
    try:
        agno_logger.error("Error in Agent run: %s", f"invalid key {secrets_configured['openai_api_key']}")
    finally:
        main._log_handler.setStream(previous)

    line = json.loads(sink.getvalue().splitlines()[-1])
    assert line["logger"] == "agno"
    assert line["level"] == "ERROR"
    assert line["msg"] == "Error in Agent run: invalid key [redacted]"
