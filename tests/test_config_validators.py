"""Settings validators, in two families.

Fail-fast: half-flipped or unsafe configs must refuse to boot instead of
running open. Report-only: values that are merely wrong log a named, actionable
line at startup and still boot — this service is live on mainnet with
autoDeploy on, so a wrong rejection would take the product down.

Constructed with _env_file=None so the local .env can never leak into
assertions."""

from __future__ import annotations

import logging
import re
import traceback

import pytest
from pydantic import ValidationError
from stellar_sdk import Keypair

from app.config import (
    _MIN_API_KEY_CHARS,
    MAINNET_PASSPHRASE,
    PDAX_ENVIRONMENTS,
    ConfigurationError,
    Settings,
    _load_settings,
)
from app.security import _MIN_MASKED_SECRET_CHARS

CONFIG_LOGGER = "app.config"


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == CONFIG_LOGGER and r.levelno >= logging.ERROR]


def test_defaults_are_safe_and_timeouts_declared():
    s = _settings()
    assert s.pdax_allow_unsigned_webhooks is False
    assert s.llm_timeout_seconds == 120.0
    assert s.decompose_timeout_seconds == 90.0


def test_mainnet_requires_mainnet_passphrase():
    with pytest.raises(ValidationError, match="STELLAR_NETWORK_PASSPHRASE"):
        _settings(stellar_network="mainnet")
    s = _settings(stellar_network="mainnet", stellar_network_passphrase=MAINNET_PASSPHRASE)
    assert s.stellar_network == "mainnet"


@pytest.mark.parametrize("label", ["pubnet", "PUBLIC", " mainnet", "Mainnet "])
def test_every_spelling_of_mainnet_over_a_testnet_passphrase_is_refused(label):
    """D-074: the label was read case-sensitively and unpadded here, and without
    `pubnet`, while the key rule stripped it — so the two disagreed about what a
    label said. One reading now, `label_names_mainnet`."""
    with pytest.raises(ValidationError, match="STELLAR_NETWORK_PASSPHRASE"):
        _settings(stellar_network=label)


def test_production_rejects_unsigned_webhook_escape_hatch():
    with pytest.raises(ValidationError, match="PDAX_ALLOW_UNSIGNED_WEBHOOKS"):
        _settings(
            pdax_environment="production",
            pdax_webhook_secret="whsec",
            pdax_allow_unsigned_webhooks=True,
        )


def test_production_requires_webhook_secret():
    with pytest.raises(ValidationError, match="PDAX_WEBHOOK_SECRET"):
        _settings(pdax_environment="production", pdax_webhook_secret="")


def test_production_with_secret_and_signing_enforced_boots():
    s = _settings(pdax_environment="production", pdax_webhook_secret="whsec")
    assert s.pdax_webhook_secret == "whsec"


def test_non_production_environments_keep_the_escape_hatch():
    s = _settings(pdax_environment="uat", pdax_allow_unsigned_webhooks=True)
    assert s.pdax_allow_unsigned_webhooks is True


# ── API_KEY vs money-capable credentials ────────────────────────
# An empty API_KEY makes require_api_key a no-op, which is fine for the open
# demo and fatal once the process can sign mainnet transactions or move real
# fiat. These pin both halves: refuse the unsafe combinations, keep every
# demo/dev/read-only combination bootable.

_MAINNET = {"stellar_network": "mainnet", "stellar_network_passphrase": MAINNET_PASSPHRASE}
# An operator key this service will actually boot with — ascii, unpadded and
# long enough for the log redaction filter to mask it.
_USABLE_KEY = "operator-secret-key"
_SIGNER = "S" + "A" * 55


def test_mainnet_signer_without_api_key_refuses_to_boot():
    with pytest.raises(ValidationError, match="API_KEY is required"):
        _settings(**_MAINNET, stellar_signing_key=_SIGNER)


def test_mainnet_signer_with_api_key_boots():
    # A key long enough to be masked in the logs: `_api_key_is_usable_on_the_wire`
    # refuses a shorter one outright, so "k" would now fail this for the other rule.
    s = _settings(**_MAINNET, stellar_signing_key=_SIGNER, api_key=_USABLE_KEY)
    assert s.api_key == _USABLE_KEY


def test_public_network_alias_is_covered():
    # STELLAR_NETWORK=public is the same live network under another name.
    with pytest.raises(ValidationError, match="API_KEY is required"):
        _settings(
            stellar_network="public",
            stellar_network_passphrase=MAINNET_PASSPHRASE,
            stellar_signing_key=_SIGNER,
        )


def test_readonly_mainnet_without_signer_stays_open():
    # No signing key → /server/charge and /server/seal cannot sign anything,
    # so the open demo default is still safe.
    s = _settings(**_MAINNET)
    assert s.api_key == ""


def test_testnet_signer_does_not_require_api_key():
    # Local dev signs testnet play money; requiring a key here would break it.
    s = _settings(stellar_signing_key=_SIGNER)
    assert s.stellar_network == "testnet"
    assert s.api_key == ""


@pytest.mark.parametrize("label", ["pubnet", "testnet", "Mainnet", " mainnet ", "futurenet", ""])
def test_a_mainnet_passphrase_demands_the_key_whatever_the_label_says(label):
    """D-074: the passphrase decides which chain a signature is valid on, so it
    decides whether the signer moves real money — not STELLAR_NETWORK. `pubnet`
    and `testnet` beside the mainnet passphrase both used to boot keyless."""
    with pytest.raises(ValidationError, match="API_KEY is required"):
        _settings(stellar_network=label, stellar_network_passphrase=MAINNET_PASSPHRASE, stellar_signing_key=_SIGNER)


def test_is_mainnet_reads_the_passphrase_and_never_the_label():
    assert _settings(stellar_network="testnet", stellar_network_passphrase=MAINNET_PASSPHRASE).is_mainnet()
    assert not _settings(stellar_network="testnet").is_mainnet()
    # A padded passphrase hashes to a network id no chain answers to: it signs
    # for nothing, so it is not mainnet.
    assert not _settings(stellar_network_passphrase=MAINNET_PASSPHRASE + " ").is_mainnet()


def test_production_pdax_credentials_without_api_key_refuse_to_boot():
    with pytest.raises(ValidationError, match="API_KEY is required"):
        _settings(
            pdax_environment="production",
            pdax_webhook_secret="whsec",
            pdax_username="ops@example.com",
            pdax_password="pw",
        )


def test_production_pdax_credentials_with_api_key_boot():
    s = _settings(
        pdax_environment="production",
        pdax_webhook_secret="whsec",
        pdax_username="ops@example.com",
        pdax_password="pw",
        api_key=_USABLE_KEY,
    )
    assert s.pdax_environment == "production"


def test_stage_pdax_credentials_do_not_require_api_key():
    s = _settings(pdax_environment="stage", pdax_username="ops@example.com", pdax_password="pw")
    assert s.api_key == ""


def test_error_names_every_exposure():
    with pytest.raises(ValidationError) as info:
        _settings(
            **_MAINNET,
            stellar_signing_key=_SIGNER,
            pdax_environment="production",
            pdax_webhook_secret="whsec",
            pdax_username="ops@example.com",
            pdax_password="pw",
        )
    message = str(info.value)
    assert "STELLAR_SIGNING_KEY" in message
    assert "PDAX" in message


def test_demo_defaults_still_boot_without_an_api_key():
    assert _settings().api_key == ""


# ── DISPUTE_REFUNDS_ENABLED vs API_KEY (story 4.03) ─────────────
# The one branch of `_money_capable_config_requires_api_key` that bites on
# TESTNET, and the one that had no test at all. An upheld dispute moves the
# PLATFORM's own balance on an adjudicator's say-so with no prior on-chain
# authorisation to bound it, so the switch demands a key by itself — NOT in
# combination with the signer or the asset SAC, because a deployment that
# flips the switch before wiring either of those would otherwise boot with an
# empty key and leave `require_adjudicator` as the only door.


def test_the_refund_switch_alone_refuses_to_boot_without_an_api_key():
    with pytest.raises(ValidationError, match="API_KEY is required") as info:
        _settings(dispute_refunds_enabled=True)
    message = str(info.value)
    # The message must name the SWITCH, which is what the branch reads. It
    # used to say a signing key and an asset SAC were set — neither of which
    # this configuration has — and sent the operator hunting for credentials
    # that were never the cause.
    assert "DISPUTE_REFUNDS_ENABLED" in message
    assert "STELLAR_SIGNING_KEY" not in message


def test_the_refund_switch_with_an_api_key_boots():
    s = _settings(dispute_refunds_enabled=True, api_key=_USABLE_KEY)
    assert s.dispute_refunds_enabled is True
    assert s.api_key == _USABLE_KEY


def test_the_refund_switch_off_needs_no_api_key():
    # The demo's shipped posture: nothing here can pay a dispute out, so an
    # empty key is the supported configuration and must stay bootable.
    s = _settings(dispute_refunds_enabled=False)
    assert s.dispute_refunds_enabled is False
    assert s.api_key == ""


# ── API_KEY's own shape ─────────────────────────────────────────
# Each of these boots a service that answers 401 to its OWN operator forever,
# indistinguishably from an attacker, on a deploy that reported success. A
# named deploy failure is the only outcome an operator can act on.


@pytest.mark.parametrize(
    ("label", "key", "fault"),
    [
        ("non-ascii", "passphrase-naïve", "non-ascii"),
        ("leading-space", " operator-secret-key", "padded"),
        ("trailing-tab", "operator-secret-key\t", "padded"),
        ("too-short", "abc", "shorter than"),
        # Long enough once stripped, so it fails ONLY on the padding — which
        # is what proves the three rules are checked independently.
        ("padded-but-long", "  operator-secret-key  ", "padded"),
    ],
    ids=["non-ascii", "leading-space", "trailing-tab", "too-short", "padded-but-long"],
)
def test_an_unusable_api_key_refuses_to_boot(label, key, fault):
    with pytest.raises(ValidationError, match="API_KEY cannot be used as configured") as info:
        _settings(api_key=key)
    # The validator's OWN message, not `str(ValidationError)` — pydantic
    # appends a repr of the whole input dict to that, which quotes every
    # setting including this one. What is assertable here is the line the
    # validator wrote.
    (message,) = [e["msg"] for e in info.value.errors()]
    assert fault in message
    # The key is a credential: the refusal names the variable and the fault,
    # never the value.
    assert key.strip() not in message


def test_a_usable_api_key_boots():
    assert _settings(api_key=_USABLE_KEY).api_key == _USABLE_KEY


def test_the_shortest_bootable_key_is_the_shortest_the_log_filter_masks():
    """The bound is the redaction filter's, and this is where they are joined.

    `security._MIN_MASKED_SECRET_CHARS` is the length below which a configured
    value is NOT masked by exact match — so a key under it prints itself into
    any log line that quotes it. `config._MIN_API_KEY_CHARS` is a literal
    because security.py imports config, not the other way round; this
    assertion is what an import would have been for.
    """
    assert _MIN_API_KEY_CHARS == _MIN_MASKED_SECRET_CHARS
    assert _settings(api_key="a" * _MIN_API_KEY_CHARS).api_key == "a" * _MIN_API_KEY_CHARS
    with pytest.raises(ValidationError, match="API_KEY cannot be used"):
        _settings(api_key="a" * (_MIN_API_KEY_CHARS - 1))


# ── PDAX_ENVIRONMENT typo ───────────────────────────────────────
# app/pdax/config.py:base_url() raises lazily on the first client build, so a
# typo boots clean and 500s every PDAX route. Reported at startup; never fatal.


def test_pdax_environment_constant_matches_the_module_that_resolves_it():
    # Both sides now read the one table in app/pdax_environments.py (it lives
    # outside the app.pdax package precisely so app/config.py can import it),
    # so this pins that they still resolve to the same set.
    from app.pdax.config import BASE_URLS

    assert set(PDAX_ENVIRONMENTS) == set(BASE_URLS)


def test_unknown_pdax_environment_is_reported_and_still_boots(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _settings(pdax_environment="produciton")
    assert s.pdax_environment == "produciton"  # boots — never fatal
    assert any("PDAX_ENVIRONMENT" in m and "produciton" in m for m in _errors(caplog))


def test_known_pdax_environments_are_quiet(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        for environment in PDAX_ENVIRONMENTS:
            extra = {"pdax_webhook_secret": "whsec"} if environment == "production" else {}
            _settings(pdax_environment=environment, **extra)
    assert _errors(caplog) == []


def test_pdax_environment_casing_and_whitespace_are_accepted(caplog):
    # base_url() strips and lowercases before lookup; the report must agree.
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(pdax_environment="  UAT ")
    assert _errors(caplog) == []


def test_empty_pdax_environment_is_quiet(caplog):
    # base_url() falls back to DEFAULT_ENVIRONMENT when unset.
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(pdax_environment="")
    assert _errors(caplog) == []


# ── PDAX_OTP_SECRET malformed ───────────────────────────────────
# app/pdax/totp.py base32-decodes the seed at the first MFA challenge.
# Reported at startup; never fatal, and the seed itself is never echoed.

_VALID_OTP_SECRET = "JBSWY3DPEHPK3PXP"


def test_malformed_otp_secret_is_reported_and_still_boots(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _settings(pdax_otp_secret="not-base32!!")
    assert s.pdax_otp_secret == "not-base32!!"  # boots — never fatal
    assert any("PDAX_OTP_SECRET" in m for m in _errors(caplog))


def test_malformed_otp_secret_report_never_echoes_the_seed(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(pdax_otp_secret="not-base32!!")
    assert _errors(caplog)
    assert all("not-base32" not in m for m in _errors(caplog))


def test_valid_otp_secret_is_quiet(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(pdax_otp_secret=_VALID_OTP_SECRET)
    assert _errors(caplog) == []


def test_otp_secret_padding_matches_the_totp_module(caplog):
    # An unpadded, lowercased, space-separated seed is what a console copy
    # looks like; totp.py accepts it, so the startup report must too.
    from app.pdax.totp import totp_now

    unpadded = "jbsw y3dp ehpk 3pxp"
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(pdax_otp_secret=unpadded)
    assert _errors(caplog) == []
    assert totp_now(unpadded, timestamp=0) == totp_now(_VALID_OTP_SECRET, timestamp=0)


def test_unset_otp_secret_is_quiet(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(pdax_otp_secret="")
    assert _errors(caplog) == []


# ── STELLAR_SIGNING_KEY malformed ───────────────────────────────
# app/stellar/client.py:_signer_keypair() parses the key lazily, so a typo
# first surfaces as a 400 charge_failed on a real payment. Reported at
# startup; never fatal, and the key is never echoed.

# Deterministic throwaway keypair — a literal S… string in the repo would trip
# secret scanners, and this proves the good-value path with a real key.
_REAL_SIGNER = Keypair.from_raw_ed25519_seed(bytes(range(32)))
_BAD_SIGNER = "SBADKEY" + "Z" * 49


def test_malformed_signing_key_is_reported_and_still_boots(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _settings(stellar_signing_key=_BAD_SIGNER)
    assert s.stellar_signing_key == _BAD_SIGNER  # boots — never fatal
    assert any("STELLAR_SIGNING_KEY" in m for m in _errors(caplog))


def test_signing_key_report_never_echoes_the_secret(caplog):
    # The SDK's own error quotes the rejected seed back; nothing derived from
    # it may reach the log, in whole or in part.
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(stellar_signing_key=_BAD_SIGNER)
    messages = _errors(caplog)
    assert messages
    for message in messages:
        assert _BAD_SIGNER not in message
        for start in range(0, len(_BAD_SIGNER) - 7):
            assert _BAD_SIGNER[start : start + 8] not in message
    assert not [r for r in caplog.records if r.name == CONFIG_LOGGER and r.exc_info]


def test_valid_secret_key_is_quiet(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _settings(stellar_signing_key=_REAL_SIGNER.secret)
    assert _errors(caplog) == []
    assert s.stellar_signing_key == _REAL_SIGNER.secret


def test_valid_mnemonic_is_quiet(caplog):
    # _signer_keypair() also accepts a 12/24-word BIP-39 phrase; the startup
    # report must accept everything that function can build.
    phrase = "illness spike retreat truth genius clock brain pass fit cave bargain toe"
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(stellar_signing_key=phrase)
    assert _errors(caplog) == []
    assert Keypair.from_mnemonic_phrase(phrase)


def test_malformed_mnemonic_is_reported(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(stellar_signing_key=" ".join(["notaword"] * 12))
    assert any("STELLAR_SIGNING_KEY" in m for m in _errors(caplog))


def test_unset_signing_key_is_quiet(caplog):
    # Read-only deployments are legitimate and must stay silent.
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(stellar_signing_key="")
    assert _errors(caplog) == []


# ── STELLAR_ADMIN_ADDRESS missing ───────────────────────────────
# Every contract read needs a source account; app/stellar/client.py raises
# "no source address" without one. /readiness already reports this as
# not_ready — the startup report must agree with it, not contradict it.

# render.yaml's live mainnet values: public ids, and the shape the deployed
# service actually boots with.
_PRODUCTION_CONTRACTS = {
    "stellar_agent_registry": "CBTJ3BXTMTA2PQLRTSAZHEWQRTBMNHYCOKY5WOIYAH36LT4HTN63LTD4",
    "stellar_reputation_ledger": "CDFWQJY72GPH7PEQVFGBDZESZNVRF6LQLVWU42CFMWPGRME5RWN5AXSX",
    "stellar_payment_escrow": "CBJCQBA47Q3EQ7HC46GAWJPVM7KMD5KAEI5KG4FPYJFKR3NYB4QR5CNF",
    "stellar_attestation_registry": "CBLV6QGFCMXBXHT62JZ7YH22NXW7MVBGV6TGOGX3OHY46GQGPYCTAAK4",
    "stellar_asset_sac": "CAS3J7GYLGXMF6TDJBBYYSE3HQ6BBSMLNUQ34T6TZMYMW2EVH34XOWMA",
}
_PRODUCTION_ADMIN = "GA7AI5TAJEZA27I666DSJC4MUJYBEWUYNNZWPU7R2ONA7IZQVO6R5OQV"


def test_missing_admin_address_with_contract_ids_is_reported_and_still_boots(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _settings(**_PRODUCTION_CONTRACTS, stellar_admin_address="")
    assert s.stellar_admin_address == ""  # boots — never fatal
    reported = _errors(caplog)
    assert any("STELLAR_ADMIN_ADDRESS" in m for m in reported)
    # Actionable means naming which ids are live, not just that some are.
    assert any("STELLAR_PAYMENT_ESCROW" in m for m in reported)


def test_admin_address_set_is_quiet(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(**_PRODUCTION_CONTRACTS, stellar_admin_address=_PRODUCTION_ADMIN)
    assert _errors(caplog) == []


def test_missing_admin_address_without_contract_ids_is_quiet(caplog):
    # No ids configured → nothing to read, and /readiness already calls the
    # deployment incomplete on the ids alone. Staying silent keeps the demo
    # and local dev boot clean.
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        _settings(stellar_admin_address="")
    assert _errors(caplog) == []


def test_missing_admin_address_agrees_with_the_readiness_probe(client, monkeypatch):
    # The startup report must not contradict /readiness (app/main.py): the
    # config it stays quiet about is exactly the config that answers ready.
    from app.config import settings as live

    for name, value in _PRODUCTION_CONTRACTS.items():
        monkeypatch.setattr(live, name, value)
    monkeypatch.setattr(live, "stellar_admin_address", _PRODUCTION_ADMIN)
    assert client.get("/readiness").status_code == 200

    monkeypatch.setattr(live, "stellar_admin_address", "")
    response = client.get("/readiness")
    assert response.status_code == 503
    assert response.json()["stellar"] == "incomplete"


# ── The live deployment must always boot ────────────────────────
# render.yaml sets autoDeploy, so a validator that rejects (or now, one that
# flags) the real mainnet config takes the product down on merge.


def test_demo_defaults_report_nothing(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _settings()
    assert _errors(caplog) == []
    assert s.pdax_environment == "uat"


def _production_shaped(**overrides) -> Settings:
    return _settings(
        **_MAINNET,
        **_PRODUCTION_CONTRACTS,
        stellar_rpc_url="https://mainnet.sorobanrpc.com",
        stellar_admin_address=_PRODUCTION_ADMIN,
        stellar_signing_key=_REAL_SIGNER.secret,
        api_key="live-key",
        openai_api_key="sk-live",
        pdax_username="ops@example.com",
        pdax_password="pw",
        pdax_otp_secret=_VALID_OTP_SECRET,
        pdax_webhook_secret="whsec",
        **overrides,
    )


def test_production_shaped_config_boots_clean_and_silent(caplog):
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _production_shaped(pdax_environment="stage")  # render.yaml's value
    assert s.stellar_network == "mainnet"
    assert s.stellar_signing_key == _REAL_SIGNER.secret
    assert _errors(caplog) == []


def test_production_pdax_shaped_config_boots_clean_and_silent(caplog):
    # The same service once PDAX is flipped to production.
    with caplog.at_level(logging.ERROR, logger=CONFIG_LOGGER):
        s = _production_shaped(pdax_environment="production")
    assert s.pdax_environment == "production"
    assert _errors(caplog) == []


# ── a refusal to boot must not print what it refused ────────────
# `settings = _load_settings()` runs at import, so a refusal is an uncaught
# traceback on stderr — Render's deploy log, which is readable by anyone with
# dashboard access, is retained, and is read by several people at once exactly
# because the deploy just failed. pydantic's own ValidationError prints
# `input_value={...}`, and for a model validator that is the whole settings
# dict truncated to a fixed width: whichever secrets fall in the head or the
# tail go out verbatim, chosen by nothing but env ordering. A signing key or a
# database password that reaches a log has to be rotated.

# Recognisable, and shaped like the real things: a Stellar secret seed, a
# password, a DSN with a password in it, an OpenAI key.
LEAKY_SECRETS = {
    "stellar_signing_key": "SFAKESEEDAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    "pdax_password": "fake-pdax-password-9f3b",
    "pdax_webhook_secret": "fake-webhook-secret-7c1d",
    "pdax_otp_secret": "JBSWY3DPEHPK3PXPFAKEOTP",
    "database_url": "postgresql://user:fake-db-password-4e2a@db.example.com/orizon",
    "openai_api_key": "sk-fake-openai-key-8b6e",
    "orizon_dispatch_signing_key": "fake-dispatch-signing-key-1a5c",
    # Two channel secrets, comma-joined as the dashboard holds them. Valid
    # seeds, so the channel check passes and the refusal under test is the
    # one each test provokes.
    "channel_account_secrets": ",".join(Keypair.from_raw_ed25519_seed(bytes([n]) * 32).secret for n in (41, 42)),
}


def _formatted(exc: BaseException) -> str:
    """Every way this exception could reach a log, concatenated.

    `str` and `repr` because a handler may use either, and the full formatted
    traceback because that is what an uncaught one prints — `format_exception`
    walks `__cause__` and `__context__` exactly as the interpreter does, so a
    chained ValidationError still holding the values would show up here.
    """
    return "\n".join((str(exc), repr(exc), "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))))


def test_a_refused_boot_prints_no_configured_value_anywhere():
    # A key short enough to fail `_api_key_is_usable_on_the_wire`, with every
    # secret this service holds set alongside it — the real shape of a
    # production deploy that got one variable wrong.
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, api_key="sh", **LEAKY_SECRETS)

    printed = _formatted(info.value)
    for field, secret in LEAKY_SECRETS.items():
        assert secret not in printed, f"{field} reached the log"
    # The password inside the DSN, in case a future change prints the DSN in
    # pieces rather than whole.
    assert "fake-db-password-4e2a" not in printed
    # And the bad value itself is not echoed back either.
    assert "'sh'" not in printed


def test_a_refused_boot_still_names_the_variable_to_fix():
    # The whole point of the message: an operator reading the deploy log has
    # to be able to tell WHICH setting is wrong without being shown any.
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, api_key="sh", **LEAKY_SECRETS)

    message = str(info.value)
    assert "API_KEY" in message
    assert "Refusing to boot" in message
    assert "shorter than 8 characters" in message


def test_the_validation_error_is_not_left_hanging_off_the_chain():
    """`raise ... from None` would not have been enough.

    An exception raised inside the `except` block keeps the ValidationError as
    `__context__` whatever the `from` clause says — `from None` only stops the
    default traceback printing it. The values would still sit one attribute
    away from any reporting tool that walks the chain, so the refusal is
    raised after the block has ended instead.
    """
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, api_key="sh", **LEAKY_SECRETS)

    assert info.value.__cause__ is None
    assert info.value.__context__ is None


def test_a_field_level_refusal_names_its_variable_and_shows_no_value():
    # Not every refusal comes from a model validator: a field that will not
    # coerce fails with a `loc`, and that path must be just as quiet.
    #
    # Passed in a dict rather than as a literal kwarg so the bad value does
    # not appear in this file's own source — a traceback renders the source
    # line of every frame, and in production that line is `_load_settings()`
    # with no values in it. A literal here would fail the assertion on the
    # test's text instead of on the exception's.
    bad = {"port": "not-a-port", **LEAKY_SECRETS}

    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, **bad)

    printed = _formatted(info.value)
    assert "PORT" in str(info.value)
    assert "not-a-port" not in printed
    for secret in LEAKY_SECRETS.values():
        assert secret not in printed


def test_a_good_configuration_still_loads_through_the_same_door():
    # The wrapper must not be a second opinion about what is valid: a config
    # that `Settings` accepts has to come back from `_load_settings` unchanged.
    loaded = _load_settings(_env_file=None, api_key=_USABLE_KEY)

    assert isinstance(loaded, Settings)
    assert loaded.api_key == _USABLE_KEY


# ── a money bound that is not a finite number bounds nothing ────
# QA D-054. Every one of these is read by a `<` or a `>` where it guards, and
# every comparison against NaN is false while nothing exceeds inf — so a bound
# that is not a finite number fails OPEN, silently. The refusal goes through
# the same door as every other one, so it is held to the same rule: name the
# variable, never the value.
#
# Set through the ENVIRONMENT, as a deploy sets them, and read from a table
# rather than written as literals in a call: a traceback renders the source
# line of every frame, and a literal there would be caught by the leak check
# on the test's text rather than on the exception's. Each row carries the
# pattern that would mean its value was printed — word-bounded, because "inf"
# and "nan" are also fragments of ordinary English.

_NOT_A_NUMBER = r"(?i)\bnan\b"
_UNBOUNDED = r"(?i)\binf\b"
_ZERO = r"(?<![\w.])[-+]?0(?:\.0+)?(?![\w.])"

MONEY_BOUND_REFUSALS = [
    ("MAX_REFUND_USDC", "nan", _NOT_A_NUMBER),
    ("MAX_REFUND_USDC", "inf", _UNBOUNDED),
    ("MAX_REFUND_USDC", "-inf", _UNBOUNDED),
    ("MAX_REFUND_USDC", "0", _ZERO),
    ("MAX_REFUND_USDC", "-7.3141", r"7\.3141"),
    ("MAX_CHARGE_USDC", "nan", _NOT_A_NUMBER),
    ("MAX_CHARGE_USDC", "inf", _UNBOUNDED),
    ("MAX_CHARGE_USDC", "-inf", _UNBOUNDED),
    ("MAX_CHARGE_USDC", "0", _ZERO),
    ("MAX_CHARGE_USDC", "-7.3141", r"7\.3141"),
    ("DISPUTE_CREDITED_FRACTION", "nan", _NOT_A_NUMBER),
    ("DISPUTE_CREDITED_FRACTION", "inf", _UNBOUNDED),
    ("DISPUTE_CREDITED_FRACTION", "-inf", _UNBOUNDED),
    ("DISPUTE_CREDITED_FRACTION", "1.5", r"1\.5"),
    ("DISPUTE_CREDITED_FRACTION", "-0.25", r"0\.25"),
    ("DISPUTE_WINDOW_SECONDS", "nan", _NOT_A_NUMBER),
    ("DISPUTE_WINDOW_SECONDS", "inf", _UNBOUNDED),
    ("DISPUTE_WINDOW_SECONDS", "-inf", _UNBOUNDED),
    ("DISPUTE_WINDOW_SECONDS", "0", _ZERO),
    ("DISPUTE_WINDOW_SECONDS", "-3607", r"3607"),
]


@pytest.mark.parametrize(
    ("variable", "value", "leak"),
    MONEY_BOUND_REFUSALS,
    ids=[f"{variable}={value}" for variable, value, _ in MONEY_BOUND_REFUSALS],
)
def test_an_unusable_money_bound_refuses_to_boot_and_names_only_its_variable(monkeypatch, variable, value, leak):
    monkeypatch.setenv(variable, value)

    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None)

    message = str(info.value)
    assert "Refusing to boot" in message
    assert f"{variable} is not a finite" in message
    printed = _formatted(info.value)
    assert not re.search(leak, printed), f"{variable}'s refused value reached the log:\n{printed}"


MONEY_BOUNDS_THAT_BOOT = [
    ("MAX_REFUND_USDC", "0.25", "max_refund_usdc", 0.25),
    ("MAX_REFUND_USDC", "1e-7", "max_refund_usdc", 1e-7),
    ("MAX_CHARGE_USDC", "2.5", "max_charge_usdc", 2.5),
    # Both ends of the fraction are policies someone can mean: nothing back,
    # or the whole step.
    ("DISPUTE_CREDITED_FRACTION", "0", "dispute_credited_fraction", 0.0),
    ("DISPUTE_CREDITED_FRACTION", "0.5", "dispute_credited_fraction", 0.5),
    ("DISPUTE_CREDITED_FRACTION", "1", "dispute_credited_fraction", 1.0),
    ("DISPUTE_WINDOW_SECONDS", "3600", "dispute_window_seconds", 3600.0),
]


@pytest.mark.parametrize(
    ("variable", "value", "field", "expected"),
    MONEY_BOUNDS_THAT_BOOT,
    ids=[f"{variable}={value}" for variable, value, _, _ in MONEY_BOUNDS_THAT_BOOT],
)
def test_a_usable_money_bound_boots(monkeypatch, variable, value, field, expected):
    monkeypatch.setenv(variable, value)

    assert getattr(_load_settings(_env_file=None), field) == expected


def test_the_money_bound_defaults_boot():
    s = _settings()
    assert s.max_refund_usdc == 1.0
    assert s.max_charge_usdc == 100.0
    assert s.dispute_credited_fraction == 1.0
    assert s.dispute_window_seconds == 86_400.0


# ── the refund reconcile sweep ────────────────────────────────────────────


def test_the_refund_reconcile_sweep_ships_off_like_the_refund_switch():
    s = _settings()
    assert s.refund_reconcile_enabled is False
    assert s.dispute_refunds_enabled is False
    # An hour: the fallback only, the sweep is woken by the claims themselves.
    assert s.refund_reconcile_interval_seconds == 3600.0


@pytest.mark.parametrize("interval", [30, 120.0, 3600, 86_400])
def test_a_refund_reconcile_interval_inside_the_bounds_boots(interval):
    assert _settings(refund_reconcile_interval_seconds=interval).refund_reconcile_interval_seconds == interval


@pytest.mark.parametrize("interval", [float("nan"), float("inf"), -1, 0, 29.9, 86_400.5, 604_800])
def test_a_refund_reconcile_interval_outside_the_bounds_refuses_to_boot(interval):
    with pytest.raises(ConfigurationError) as refused:
        _load_settings(_env_file=None, refund_reconcile_interval_seconds=interval)
    message = str(refused.value)
    assert "REFUND_RECONCILE_INTERVAL_SECONDS" in message
    # The boot-failure rule: the variable is named, the value never is.
    assert str(interval) not in message.replace("30 to 86400", "")


# ── keep-warm idle pause ───────────────────────────────────────────────────


def test_the_keep_warm_idle_pause_defaults_to_ten_minutes():
    assert _settings().keep_warm_idle_pause_seconds == 600.0


@pytest.mark.parametrize("pause", [60, 600.0, 86_400])
def test_a_keep_warm_idle_pause_inside_the_bounds_boots(pause):
    assert _settings(keep_warm_idle_pause_seconds=pause).keep_warm_idle_pause_seconds == pause


@pytest.mark.parametrize("pause", [float("nan"), float("inf"), -1, 0, 59.9, 86_400.5])
def test_a_keep_warm_idle_pause_outside_the_bounds_refuses_to_boot(pause):
    with pytest.raises(ConfigurationError) as refused:
        _load_settings(_env_file=None, keep_warm_idle_pause_seconds=pause)
    message = str(refused.value)
    assert "KEEP_WARM_IDLE_PAUSE_SECONDS" in message
    assert str(pause) not in message.replace("60 to 86400", "")


# ── snapshot persistence spacing ───────────────────────────────────────────


def test_the_snapshot_persist_min_interval_defaults_to_fifteen_minutes():
    assert _settings().snapshot_persist_min_interval_seconds == 900.0


@pytest.mark.parametrize("interval", [0, 900.0, 86_400])
def test_a_snapshot_persist_min_interval_inside_the_bounds_boots(interval):
    settings = _settings(snapshot_persist_min_interval_seconds=interval)
    assert settings.snapshot_persist_min_interval_seconds == interval


@pytest.mark.parametrize("interval", [float("nan"), float("inf"), -1, -0.1, 86_400.5])
def test_a_snapshot_persist_min_interval_outside_the_bounds_refuses_to_boot(interval):
    with pytest.raises(ConfigurationError) as refused:
        _load_settings(_env_file=None, snapshot_persist_min_interval_seconds=interval)
    message = str(refused.value)
    assert "SNAPSHOT_PERSIST_MIN_INTERVAL_SECONDS" in message
    assert str(interval) not in message.replace("0 to 86400", "")


# ── registry boot sync wait ────────────────────────────────────────────────


@pytest.mark.parametrize("bound", [0.0, 5.0, 60.0])
def test_a_registry_boot_wait_inside_the_bound_boots(bound: float) -> None:
    assert _settings(registry_boot_sync_timeout_seconds=bound).registry_boot_sync_timeout_seconds == bound


@pytest.mark.parametrize("bound", [-1.0, 60.5, float("nan"), float("inf")])
def test_a_registry_boot_wait_that_is_not_a_bound_is_refused(bound: float) -> None:
    with pytest.raises(ValidationError, match="REGISTRY_BOOT_SYNC_TIMEOUT_SECONDS"):
        _settings(registry_boot_sync_timeout_seconds=bound)


# ── FRONTEND_PROXY_TOKEN ────────────────────────────────────────
# It lifts per-client rate limits for whoever sends it, so a guessable or
# self-printing value is refused at boot rather than trusted.


@pytest.mark.parametrize(
    "token",
    ["short-token", " " + "t" * 40, "t" * 40 + "\n", "é" * 40],
    ids=["short", "leading-space", "trailing-newline", "non-ascii"],
)
def test_a_weak_frontend_proxy_token_refuses_to_boot(token):
    with pytest.raises(ValidationError, match="FRONTEND_PROXY_TOKEN"):
        _settings(frontend_proxy_token=token)


def test_a_strong_frontend_proxy_token_boots_and_unset_is_the_default():
    assert _settings(frontend_proxy_token="f" * 43).frontend_proxy_token == "f" * 43
    assert _settings().frontend_proxy_token == ""
    assert _settings().allow_keyless_server_seal is False


def test_the_frontend_proxy_token_is_masked_in_logs(monkeypatch):
    from app.security import REDACTED, redact_secrets

    token = "frontend-proxy-token-" + "x" * 20
    from app.config import settings as live_settings

    monkeypatch.setattr(live_settings, "frontend_proxy_token", token)

    assert redact_secrets(f"header was {token}") == f"header was {REDACTED}"


def test_the_keyless_seal_opt_out_is_refused_on_mainnet():
    with pytest.raises(ValidationError, match="ALLOW_KEYLESS_SERVER_SEAL"):
        _settings(**_MAINNET, allow_keyless_server_seal=True)
    assert _settings(allow_keyless_server_seal=True).allow_keyless_server_seal is True
