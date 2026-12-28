"""Boot wiring for escrow v3 disputes (S2-30): the submit hook and the sweeper's hooks.

The app adopts a buyer's on-chain `open_dispute` from the submit relay on
every configured v3 escrow, and hands the sweeper the dispute service's
adopters for holds it finds disputed or resolved.
"""

from __future__ import annotations

import pytest

from app import main
from app.config import settings
from app.routers import stellar as stellar_routes
from app.services import dispute_svc, release_sweeper

XLM = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
USDC = "CBU27OISDX3ESU7QZ576BOX5L7NTES4EBA34GXDI4P7NVAD5LXQJTUUX"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(stellar_routes, "SUBMIT_HOOKS", {})
    monkeypatch.setattr(release_sweeper, "on_disputed", None)
    monkeypatch.setattr(release_sweeper, "on_resolved_seen", None)


def test_wires_open_dispute_on_each_configured_escrow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "escrow_v3_contract", XLM)
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", USDC)
    main.wire_escrow_v3()
    assert stellar_routes.SUBMIT_HOOKS == {
        (XLM, "open_dispute"): dispute_svc.adopt_submitted_dispute,
        (USDC, "open_dispute"): dispute_svc.adopt_submitted_dispute,
    }
    assert release_sweeper.on_disputed is dispute_svc.adopt_onchain_dispute
    assert release_sweeper.on_resolved_seen is dispute_svc.reconcile_resolved


def test_no_escrow_no_submit_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "escrow_v3_contract", "")
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    main.wire_escrow_v3()
    assert stellar_routes.SUBMIT_HOOKS == {}


def test_wiring_twice_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "escrow_v3_contract", XLM)
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    main.wire_escrow_v3()
    main.wire_escrow_v3()
    assert list(stellar_routes.SUBMIT_HOOKS) == [(XLM, "open_dispute")]
