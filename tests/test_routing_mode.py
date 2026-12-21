"""ROUTING_MODE: which outside agents a plan may route to (S2-24, CANON §5).

`off` plans with the platform's built-in agents only. `admitted` lets a bound
outside agent in while its admission state is canary or admitted, read from
the admission mirror in memory; registered, bound, probing and demoted agents
stay out, and the plan card names each one under `not_admitted`. The mode
changes routing only: the public agent listing never reads it, and nothing
here writes the registry, a binding or an admission row.

The boot validator (`admitted` needs ADMISSION_ENABLED) is pinned in
tests/test_config_routing_mode.py; the switch's planning behaviour on the
seeded catalog in tests/test_routing_policy.py.
"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import RETIRED_ROUTING_KEY, _warn_on_retired_routing_key, app


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == "app.main"]


# ── the retired switch ─────────────────────────────────────────


def test_the_retired_key_is_ignored_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(RETIRED_ROUTING_KEY, "true")

    with caplog.at_level(logging.WARNING, logger="app.main"):
        _warn_on_retired_routing_key()

    (warning,) = _warnings(caplog)
    assert RETIRED_ROUTING_KEY in warning
    assert "ROUTING_MODE=off" in warning
    # The leftover value changes nothing, and is never echoed.
    assert settings.routing_mode == "off"
    assert "true" not in warning


def test_no_warning_without_the_retired_key(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv(RETIRED_ROUTING_KEY, raising=False)

    with caplog.at_level(logging.WARNING, logger="app.main"):
        _warn_on_retired_routing_key()

    assert _warnings(caplog) == []


def test_the_retired_key_warns_once_per_boot(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv(RETIRED_ROUTING_KEY, "false")

    with caplog.at_level(logging.WARNING, logger="app.main"), TestClient(app):
        pass

    assert len([w for w in _warnings(caplog) if RETIRED_ROUTING_KEY in w]) == 1
