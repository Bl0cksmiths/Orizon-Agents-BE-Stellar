"""The escrow v3 settlement settings and their boot checks (S2-30).

Four settings and no more: the v3 contract ids, the USDC SAC and the ledger v3
id already exist (S2-21, R-03). `ESCROW_VERSION_FOR_NEW_RUNS` steers only
`build_authorize`; `ARBITER_SIGNING_KEY` signs `resolve` and nothing else, so
it must be a key of its own. Every refusal names variables, never values.
"""

from __future__ import annotations

import pytest
from stellar_sdk import Keypair
from test_config_validators import _formatted

from app.config import ConfigurationError, Settings, _load_settings

V3 = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"


def _keypair(n: int) -> Keypair:
    return Keypair.from_raw_ed25519_seed(bytes([n]) * 32)


PLATFORM = _keypair(1)
DISPATCH = _keypair(2)
ARBITER = _keypair(3)
CHANNEL = _keypair(11)


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _refusal(**overrides) -> str:
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, **overrides)
    return _formatted(info.value)


def test_defaults_keep_new_runs_on_v2_with_the_sweeper_on():
    configured = _settings()
    assert configured.escrow_version_for_new_runs == 2
    assert configured.arbiter_signing_key == ""
    assert configured.release_sweeper_enabled is True
    assert configured.release_sweep_grace_seconds == 15.0


def test_flag_3_boots_with_the_v3_contract_and_the_settler():
    configured = _settings(escrow_version_for_new_runs=3, escrow_v3_contract=V3, stellar_signing_key=PLATFORM.secret)
    assert configured.escrow_version_for_new_runs == 3


@pytest.mark.parametrize("value", [1, 4, 0])
def test_flag_is_only_2_or_3(value: int):
    assert "escrow_version_for_new_runs" in _refusal(escrow_version_for_new_runs=value).lower()


def test_flag_3_needs_the_v3_contract():
    message = _refusal(escrow_version_for_new_runs=3, stellar_signing_key=PLATFORM.secret)
    assert "ESCROW_VERSION_FOR_NEW_RUNS=3 needs ESCROW_V3_CONTRACT" in message


def test_flag_3_needs_the_settler_key():
    message = _refusal(escrow_version_for_new_runs=3, escrow_v3_contract=V3)
    assert "STELLAR_SIGNING_KEY" in message


@pytest.mark.parametrize("value", [0.0, -1.0, float("nan"), float("inf"), 3_601.0])
def test_grace_is_a_bounded_positive_number(value: float):
    assert "RELEASE_SWEEP_GRACE_SECONDS" in _refusal(release_sweep_grace_seconds=value)


def test_arbiter_key_boots_beside_the_settler():
    configured = _settings(stellar_signing_key=PLATFORM.secret, arbiter_signing_key=ARBITER.secret)
    assert configured.arbiter_signing_key == ARBITER.secret


def test_arbiter_key_must_be_a_secret_and_is_never_quoted():
    message = _refusal(arbiter_signing_key="SNOTAKEY123")
    assert "ARBITER_SIGNING_KEY" in message
    assert "SNOTAKEY123" not in message


def test_arbiter_equal_to_settler_refused():
    message = _refusal(stellar_signing_key=PLATFORM.secret, arbiter_signing_key=PLATFORM.secret)
    assert "ARBITER_SIGNING_KEY" in message and "STELLAR_SIGNING_KEY" in message
    assert PLATFORM.secret not in message


def test_arbiter_equal_to_dispatch_signer_refused():
    message = _refusal(
        stellar_signing_key=PLATFORM.secret,
        orizon_dispatch_signing_key=DISPATCH.secret,
        arbiter_signing_key=DISPATCH.secret,
    )
    assert "ORIZON_DISPATCH_SIGNING_KEY" in message
    assert DISPATCH.secret not in message


def test_channel_equal_to_arbiter_refused():
    message = _refusal(
        stellar_signing_key=PLATFORM.secret,
        channel_account_secrets=f"{CHANNEL.secret},{ARBITER.secret}",
        arbiter_signing_key=ARBITER.secret,
    )
    assert "ARBITER_SIGNING_KEY" in message and "CHANNEL_ACCOUNT_SECRETS" in message
    assert ARBITER.secret not in message
