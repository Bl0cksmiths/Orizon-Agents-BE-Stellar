"""`/readiness.escrow_v3` (S2-30): the v3 roles checked from cache, never the values, never a live read."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from stellar_sdk import Keypair

from app.config import settings
from app.services import escrow_v3
from app.stellar import client as sc

V3 = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
SAC = "CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC"
SETTLER = Keypair.from_raw_ed25519_seed(bytes([1]) * 32)
ARBITER = Keypair.from_raw_ed25519_seed(bytes([3]) * 32)


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch):
    escrow_v3.forget_roles()
    monkeypatch.setattr(settings, "escrow_v3_contract", V3)
    monkeypatch.setattr(settings, "stellar_asset_sac", SAC)
    monkeypatch.setattr(settings, "stellar_signing_key", SETTLER.secret)
    monkeypatch.setattr(settings, "arbiter_signing_key", ARBITER.secret)
    monkeypatch.setattr(sc, "_signer_keypair", lambda: SETTLER)
    yield
    escrow_v3.forget_roles()


def test_matching_roles_read_ok_and_no_value_is_shown(client: TestClient, configured: None) -> None:
    escrow_v3._roles[V3] = escrow_v3.Roles(version=3, token=SAC, settler=SETTLER.public_key, arbiter=ARBITER.public_key)
    body = client.get("/readiness").json()["escrow_v3"]
    assert body["contract"] is True and body["arbiter"] == "configured"
    assert body["roles"] == {"version": "ok", "token": "ok", "settler": "ok", "arbiter": "ok"}
    assert ARBITER.public_key not in str(body) and SETTLER.public_key not in str(body)


def test_a_wrong_arbiter_or_version_reads_mismatch(client: TestClient, configured: None) -> None:
    escrow_v3._roles[V3] = escrow_v3.Roles(version=2, token=SAC, settler=SETTLER.public_key, arbiter="GOTHER")
    roles = client.get("/readiness").json()["escrow_v3"]["roles"]
    assert roles == {"version": "mismatch", "token": "ok", "settler": "ok", "arbiter": "mismatch"}


def test_nothing_cached_reads_unknown_and_starts_one_background_read(
    client: TestClient, configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    monkeypatch.setattr(escrow_v3, "read_roles", lambda contract: reads.append(contract))
    roles = client.get("/readiness").json()["escrow_v3"]["roles"]
    assert set(roles.values()) == {"unknown"}
    client.get("/health")
    assert reads == [V3]
