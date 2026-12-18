"""ADMISSION_ENABLED and the dispatch key it depends on (S2-10).

The admission probe proves an outside agent answers OUR signed dispatch. A
deployment with the gate on and no usable ORIZON_DISPATCH_SIGNING_KEY would
send every probe unsigned, so it refuses to boot rather than admitting agents
on a test that proved nothing. With the gate off the key stays optional, as it
always was (unsigned dispatch is a trust gap the operator closes, not ours).

In a file of its own rather than appended to test_config_validators.py: four
Week 1 tickets each add a validator, and one shared file is four merge
conflicts. The leak checks reuse that file's secrets and formatter.
"""

from __future__ import annotations

import pytest
from stellar_sdk import Keypair
from test_config_validators import LEAKY_SECRETS, _formatted

from app.config import ConfigurationError, Settings, _load_settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_admission_is_off_by_default():
    assert _settings().admission_enabled is False


def test_admission_off_boots_without_a_dispatch_key():
    assert _settings(admission_enabled=False, orizon_dispatch_signing_key="").admission_enabled is False


def test_admission_off_boots_with_a_malformed_dispatch_key():
    # Off, a malformed key keeps its old meaning: dispatch degrades to unsigned
    # and dispatch_signing logs it. The gate must not change that.
    _settings(admission_enabled=False, orizon_dispatch_signing_key="not-a-key")


def test_admission_on_with_an_s_secret_boots():
    secret = Keypair.random().secret

    assert _settings(admission_enabled=True, orizon_dispatch_signing_key=secret).admission_enabled is True


def test_admission_on_with_a_mnemonic_boots():
    phrase = Keypair.generate_mnemonic_phrase()

    assert _settings(admission_enabled=True, orizon_dispatch_signing_key=phrase).admission_enabled is True


def test_admission_on_with_a_padded_secret_boots():
    # dispatch_signing strips the value before deriving; the validator must
    # accept exactly what the signer will use.
    secret = Keypair.random().secret

    _settings(admission_enabled=True, orizon_dispatch_signing_key=f"  {secret}\n")


@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_admission_enabled_without_dispatch_key_refuses_boot(blank):
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, admission_enabled=True, orizon_dispatch_signing_key=blank)

    message = str(info.value)
    assert "ADMISSION_ENABLED" in message
    assert "ORIZON_DISPATCH_SIGNING_KEY" in message


def test_malformed_dispatch_key_refuses_boot_without_echoing_it():
    bad = "SNOTAREALSEEDBUTSHAPEDLIKEONE0000000000000000000000000000"
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, admission_enabled=True, orizon_dispatch_signing_key=bad)

    printed = _formatted(info.value)
    assert "ORIZON_DISPATCH_SIGNING_KEY" in printed
    assert bad not in printed


def test_a_refused_admission_boot_prints_no_configured_value_anywhere():
    # Every secret this service holds, set beside the bad dispatch key: the
    # refusal must name the variable and quote none of them.
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, admission_enabled=True, **LEAKY_SECRETS)

    printed = _formatted(info.value)
    for field, secret in LEAKY_SECRETS.items():
        assert secret not in printed, f"{field} reached the log"
    assert "ORIZON_DISPATCH_SIGNING_KEY" in printed
