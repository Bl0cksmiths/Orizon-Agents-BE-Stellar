"""ROUTING_MODE and the admission gate it depends on (S2-24, CANON §5).

`off` (the default) plans with the platform's built-in agents only; `admitted`
lets an outside agent into plans while its admission state is canary or
admitted. Admission is what makes `admitted` mean anything: with the gate off
no agent is ever probed, so the mode would route on states nobody measured.
The service refuses to boot on that pair rather than running a switch that
quietly does nothing — the same rule as every Week 1 validator.

In a file of its own, like test_admission_config.py, so the Week 2 validators
do not all land in test_config_validators.py.
"""

from __future__ import annotations

import pytest
from stellar_sdk import Keypair

from app.config import ConfigurationError, Settings, _load_settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_routing_is_off_by_default():
    assert _settings().routing_mode == "off"


def test_routing_off_boots_with_admission_off():
    assert _settings(routing_mode="off", admission_enabled=False).routing_mode == "off"


def test_admitted_routing_boots_with_admission_on():
    s = _settings(routing_mode="admitted", admission_enabled=True, orizon_dispatch_signing_key=Keypair.random().secret)

    assert s.routing_mode == "admitted"


def test_admitted_routing_without_admission_refuses_boot():
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, routing_mode="admitted", admission_enabled=False)

    assert "ROUTING_MODE" in str(info.value)
    assert "ADMISSION_ENABLED" in str(info.value)


@pytest.mark.parametrize("mode", ["on", "true", "ADMITTED", "all", ""])
def test_an_unknown_mode_refuses_boot(mode):
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, routing_mode=mode)

    assert "routing_mode" in str(info.value).lower()
