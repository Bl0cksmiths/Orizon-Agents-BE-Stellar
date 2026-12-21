"""CHANNEL_ACCOUNT_SECRETS and the boot check beside it (S2-22).

The channel accounts are the transaction sources of every backend-signed
submit once the variable is set, and the platform key pays their fees in a fee
bump. A list the pool cannot use must refuse the boot, naming the variable and
never a value: a channel secret that reaches a deploy log has to be rotated.
Empty is the single-account mode the service has always run, and stays valid.

In a file of its own, like test_admission_config.py: the leak checks reuse
test_config_validators.py's secrets and formatter.
"""

from __future__ import annotations

import pytest
from stellar_sdk import Keypair
from test_config_validators import _formatted

from app.config import MAX_CHANNEL_ACCOUNTS, ConfigurationError, Settings, _load_settings


def _keypair(n: int) -> Keypair:
    return Keypair.from_raw_ed25519_seed(bytes([n]) * 32)


PLATFORM = _keypair(1)
CHANNELS = [_keypair(n) for n in (11, 12, 13, 14)]
JOINED = ",".join(kp.secret for kp in CHANNELS)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _refusal(**overrides) -> str:
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, **overrides)
    return _formatted(info.value)


def test_empty_is_the_single_account_mode():
    configured = _settings(stellar_signing_key=PLATFORM.secret)

    assert configured.channel_account_secrets == ""
    assert configured.channel_secret_list() == []


def test_a_list_of_s_secrets_boots_and_splits_in_order():
    configured = _settings(stellar_signing_key=PLATFORM.secret, channel_account_secrets=JOINED)

    assert configured.channel_secret_list() == [kp.secret for kp in CHANNELS]


def test_spaces_and_a_trailing_comma_are_tolerated():
    # What a dashboard paste looks like: the pool uses exactly what the list holds.
    padded = " , ".join(kp.secret for kp in CHANNELS[:2]) + ",\n"

    configured = _settings(stellar_signing_key=PLATFORM.secret, channel_account_secrets=padded)

    assert configured.channel_secret_list() == [kp.secret for kp in CHANNELS[:2]]


def test_a_mnemonic_platform_key_still_pays_for_the_channels():
    phrase = Keypair.generate_mnemonic_phrase()

    configured = _settings(stellar_signing_key=phrase, channel_account_secrets=JOINED)

    assert len(configured.channel_secret_list()) == 4


def test_an_entry_that_is_not_a_secret_refuses_boot_without_echoing_it():
    bad = "SNOTAREALSEEDBUTSHAPEDLIKEONE0000000000000000000000000000"

    printed = _refusal(stellar_signing_key=PLATFORM.secret, channel_account_secrets=f"{CHANNELS[0].secret},{bad}")

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert "entry 2" in printed
    assert bad not in printed
    assert CHANNELS[0].secret not in printed


def test_a_public_key_in_place_of_a_secret_refuses_boot():
    printed = _refusal(stellar_signing_key=PLATFORM.secret, channel_account_secrets=CHANNELS[0].public_key)

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert CHANNELS[0].public_key not in printed


def test_one_account_listed_twice_refuses_boot():
    twice = f"{CHANNELS[0].secret},{CHANNELS[1].secret},{CHANNELS[0].secret}"

    printed = _refusal(stellar_signing_key=PLATFORM.secret, channel_account_secrets=twice)

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert "twice" in printed
    assert CHANNELS[0].secret not in printed


def test_more_channels_than_the_cap_refuses_boot():
    many = ",".join(_keypair(n).secret for n in range(20, 21 + MAX_CHANNEL_ACCOUNTS))

    printed = _refusal(stellar_signing_key=PLATFORM.secret, channel_account_secrets=many)

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert f"at most {MAX_CHANNEL_ACCOUNTS}" in printed


def test_the_cap_itself_boots():
    exactly = ",".join(_keypair(n).secret for n in range(20, 20 + MAX_CHANNEL_ACCOUNTS))

    configured = _settings(stellar_signing_key=PLATFORM.secret, channel_account_secrets=exactly)

    assert len(configured.channel_secret_list()) == MAX_CHANNEL_ACCOUNTS


@pytest.mark.parametrize("blank", ["", "   "])
def test_channels_without_a_signing_key_refuse_boot(blank):
    # Nothing would pay the fee bumps.
    printed = _refusal(stellar_signing_key=blank, channel_account_secrets=JOINED)

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert "STELLAR_SIGNING_KEY" in printed
    for kp in CHANNELS:
        assert kp.secret not in printed


def test_a_channel_that_is_the_signing_key_refuses_boot():
    # The platform account would then be both the sequence source and the fee
    # payer of one transaction, and in single-account use at the same time.
    printed = _refusal(stellar_signing_key=PLATFORM.secret, channel_account_secrets=f"{JOINED},{PLATFORM.secret}")

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert "STELLAR_SIGNING_KEY" in printed
    assert PLATFORM.secret not in printed


def test_a_channel_that_is_the_mnemonic_signing_key_refuses_boot():
    phrase = Keypair.generate_mnemonic_phrase()
    derived = Keypair.from_mnemonic_phrase(phrase)

    printed = _refusal(stellar_signing_key=phrase, channel_account_secrets=derived.secret)

    assert "STELLAR_SIGNING_KEY" in printed
    assert derived.secret not in printed


def test_a_channel_that_is_the_dispatch_signer_refuses_boot():
    dispatch = _keypair(2)

    printed = _refusal(
        stellar_signing_key=PLATFORM.secret,
        orizon_dispatch_signing_key=dispatch.secret,
        channel_account_secrets=f"{JOINED},{dispatch.secret}",
    )

    assert "CHANNEL_ACCOUNT_SECRETS" in printed
    assert "ORIZON_DISPATCH_SIGNING_KEY" in printed
    assert dispatch.secret not in printed


def test_a_malformed_signing_key_is_left_to_its_own_report():
    # The signing key's format is reported, not refused (config.py
    # `_report_malformed_stellar_signing_key`), so the channel check cannot
    # compare against it and must not turn that report into a refusal.
    configured = _settings(stellar_signing_key="not-a-key-at-all", channel_account_secrets=JOINED)

    assert len(configured.channel_secret_list()) == 4
