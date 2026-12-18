"""The selection settings (S2-13, CANON §5): the exploration slot and the owner-share cap.

`EXPLORATION_SLOTS` is how many trial places each role's shortlist holds past
its six best (0–2). `OWNER_SHARE_CAP` is the most of a shortlist one owner may
hold (0 < cap ≤ 1). Out of range, either one boots a shortlist nobody meant:
a NaN cap compares false with every share, so it would cap nothing. Both
refuse to boot, naming the variable and never the value.

Constructed with `_env_file=None` so the local .env can never leak in.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import ConfigurationError, Settings, _load_settings

ROOT = Path(__file__).resolve().parent.parent


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_one_exploration_slot_and_a_third_per_owner_by_default() -> None:
    s = _settings()

    assert s.exploration_slots == 1
    assert s.owner_share_cap == 0.34


def test_both_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXPLORATION_SLOTS", "2")
    monkeypatch.setenv("OWNER_SHARE_CAP", "0.5")

    s = _settings()
    assert (s.exploration_slots, s.owner_share_cap) == (2, 0.5)


@pytest.mark.parametrize("slots", [0, 1, 2])
def test_zero_to_two_exploration_slots_are_accepted(slots: int) -> None:
    assert _settings(exploration_slots=slots).exploration_slots == slots


@pytest.mark.parametrize("cap", [0.01, 0.34, 0.5, 1.0])
def test_a_share_above_zero_up_to_the_whole_list_is_accepted(cap: float) -> None:
    assert _settings(owner_share_cap=cap).owner_share_cap == cap


@pytest.mark.parametrize("slots", [-1, 3, 100])
def test_exploration_slots_outside_zero_to_two_refuse_to_boot(slots: int) -> None:
    with pytest.raises(ValidationError, match="EXPLORATION_SLOTS"):
        _settings(exploration_slots=slots)


@pytest.mark.parametrize("cap", [0.0, -0.1, 1.01, math.nan, math.inf, -math.inf])
def test_an_owner_share_cap_outside_zero_to_one_refuses_to_boot(cap: float) -> None:
    with pytest.raises(ValidationError, match="OWNER_SHARE_CAP"):
        _settings(owner_share_cap=cap)


@pytest.mark.parametrize(("field", "bad"), [("exploration_slots", 7), ("owner_share_cap", 1.37)])
def test_the_refusal_names_the_variable_and_never_the_value(field: str, bad: object) -> None:
    with pytest.raises(ConfigurationError) as caught:
        _load_settings(_env_file=None, **{field: bad})

    message = str(caught.value)
    assert field.upper() in message
    assert str(bad) not in message


def test_env_example_documents_both_at_the_code_defaults() -> None:
    text = (ROOT / ".env.example").read_text()
    documented = dict(re.findall(r"^([A-Z][A-Z0-9_]*)=(.*)$", text, flags=re.MULTILINE))
    defaults = _settings()

    assert int(documented["EXPLORATION_SLOTS"]) == defaults.exploration_slots
    assert float(documented["OWNER_SHARE_CAP"]) == defaults.owner_share_cap
