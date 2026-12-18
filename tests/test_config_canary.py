"""The canary and demotion settings (S2-11, CANON §5).

A canary agent gets CANARY_STEPS_PER_DAY buyer steps a day and at most
CANARY_STEPS_PER_PLAN in one plan; an admitted or canary agent whose recent
dispatches fail more often than DEMOTE_FAIL_RATE is demoted. Each value has a
range outside which the rule it drives stops meaning anything — a cap of 0
admits nobody, a per-plan cap above the daily one can never bind, and a rate
of 0 or 1 demotes on any failure or never — so the service refuses to boot on
one rather than running a gate that quietly does nothing.

In a file of its own, like test_admission_config.py, so the four Week 1
validators do not all land in test_config_validators.py.
"""

from __future__ import annotations

import math

import pytest

from app.config import ConfigurationError, Settings, _load_settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_the_defaults_are_canons():
    s = _settings()

    assert s.canary_steps_per_day == 3
    assert s.canary_steps_per_plan == 1
    assert s.demote_fail_rate == 0.5


@pytest.mark.parametrize("per_day", [1, 3, 50])
def test_a_daily_cap_in_range_boots(per_day):
    assert _settings(canary_steps_per_day=per_day).canary_steps_per_day == per_day


@pytest.mark.parametrize("per_day", [0, -1, 51])
def test_a_daily_cap_out_of_range_refuses_boot(per_day):
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, canary_steps_per_day=per_day)

    assert "CANARY_STEPS_PER_DAY" in str(info.value)


def test_a_per_plan_cap_up_to_the_daily_one_boots():
    s = _settings(canary_steps_per_day=4, canary_steps_per_plan=4)

    assert s.canary_steps_per_plan == 4


@pytest.mark.parametrize(("per_day", "per_plan"), [(3, 0), (3, 4), (1, 2)])
def test_a_per_plan_cap_outside_one_to_the_daily_cap_refuses_boot(per_day, per_plan):
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, canary_steps_per_day=per_day, canary_steps_per_plan=per_plan)

    assert "CANARY_STEPS_PER_PLAN" in str(info.value)


@pytest.mark.parametrize("rate", [0.01, 0.5, 0.99])
def test_a_fail_rate_strictly_between_zero_and_one_boots(rate):
    assert _settings(demote_fail_rate=rate).demote_fail_rate == rate


@pytest.mark.parametrize("rate", [0.0, 1.0, -0.5, 1.5, math.nan, math.inf])
def test_a_fail_rate_at_or_outside_the_bounds_refuses_boot(rate):
    # NaN compares false with everything, so a naive `rate > 1` check lets it
    # through and every agent is then judged against a rate nothing exceeds.
    with pytest.raises(ConfigurationError) as info:
        _load_settings(_env_file=None, demote_fail_rate=rate)

    assert "DEMOTE_FAIL_RATE" in str(info.value)
