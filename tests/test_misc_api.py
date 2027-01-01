"""Artifact retrieval and the simulated x402 payment flow."""

from __future__ import annotations

from app import money
from app.schemas import Task
from app.state import state


def test_artifact_unknown_task_404(client):
    r = client.get("/api/tasks/tsk_missing/artifact")
    assert r.status_code == 404


def test_artifact_returned_for_stored_task(client):
    task = Task(
        id="tsk_artifact_test",
        intent="build a demo page",
        agents=1,
        spent=0.25,
        status="complete",
        started="just now",
        artifact={"title": "Demo", "files": []},
        charge_tx="charge123",
        proof_tx="proof456",
    )
    state.add_task(task)
    try:
        r = client.get(f"/api/tasks/{task.id}/artifact")
        assert r.status_code == 200
        body = r.json()
        assert body["artifact"] == {"title": "Demo", "files": []}
        assert body["charge_tx"] == "charge123"
        assert body["proof_tx"] == "proof456"
    finally:
        # Leave shared app state exactly as we found it.
        state.tasks.pop(task.id, None)
        state.traces.pop(task.id, None)
        try:
            state.task_order.remove(task.id)
        except ValueError:
            pass


def test_x402_challenges_without_payment_header(client):
    r = client.post(
        "/api/payments/x402",
        json={"agent_id": "agt_01h8", "amount_usdc": 1.5},
    )
    assert r.status_code == 402
    assert r.json() == {"status": "402", "receipt": None}
    # The token is the asset the escrow moves (native XLM on testnet), never an assumed USDC (ADR 0015).
    assert r.headers["x-orizon-payment-required"] == f"amount=1.500;agent=agt_01h8;token={money.asset_code()}"


def test_x402_challenge_amount_keeps_every_decimal(client):
    r = client.post("/api/payments/x402", json={"agent_id": "agt_01h8", "amount_usdc": 0.0125})
    assert r.headers["x-orizon-payment-required"].startswith("amount=0.0125;")


def test_x402_settles_with_payment_header(client):
    r = client.post(
        "/api/payments/x402",
        json={"agent_id": "agt_01h8", "amount_usdc": 1.5},
        headers={"X-Orizon-Payment": "sim-payment"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "paid"
    # receipt is "0x" + 10 random bytes hex-encoded
    assert body["receipt"].startswith("0x")
    assert len(body["receipt"]) == 22


def test_the_network_names_the_asset_its_sac_wraps(client, monkeypatch):
    """`asset` used to be the literal "native" whatever SAC was configured; a
    deployment on another asset's SAC would have said native while moving it."""
    from app.config import settings
    from app.stellar import client as sc

    issuer = "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN"
    sac = "CUSDCSACUSDCSACUSDCSACUSDCSACUSDCSACUSDCSACUSDCSACUSDCSA"
    monkeypatch.setattr(settings, "stellar_asset_sac", sac)
    monkeypatch.setattr(money, "_sac_assets", {sac: money.AssetInfo(code="USDC", issuer=issuer)})
    monkeypatch.setattr(sc, "contract_ids", lambda: sc.ContractIds("", "", "", "", sac))

    assert client.get("/api/stellar/network").json()["asset"] == f"USDC:{issuer}"


def test_the_testnet_network_is_native(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "stellar_network_passphrase", "Test SDF Network ; September 2015")
    monkeypatch.setattr(settings, "stellar_asset_sac", money.native_sac_id("Test SDF Network ; September 2015"))

    assert client.get("/api/stellar/network").json()["asset"] == "native"


# The escrow v3 instances (S2-21) are reported under their address-book names,
# so the FE live parity compares them with no mapping; absent until configured.
# The two escrow ids are well-formed strkeys that name no deployed contract.
V3_XLM = "CCR2HI5DUOR2HI5DUOR2HI5DUOR2HI5DUOR2HI5DUOR2HI5DUOR2GSCD"
V3_USDC = "CC2LJNFUWS2LJNFUWS2LJNFUWS2LJNFUWS2LJNFUWS2LJNFUWS2LJBLF"
USDC_SAC = "CBIELTK6YBZJU5UP2WWQEUCYKLPU6AUNZ2BQ4WWFEIE3USCIHMXQDAMA"
LEDGER_V3 = "CC6T5RXEQ2HIKHUUGDQTSZ2LKXOALVQMW6H3YP3HNUE2SUPKK4WT5J7J"
BASE_CONTRACTS = {"agent_registry", "reputation_ledger", "payment_escrow", "attestation_registry"}


def test_v3_ids_absent_until_configured(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "escrow_v3_contract", "")
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    monkeypatch.setattr(settings, "stellar_usdc_sac", "")
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")

    body = client.get("/api/stellar/network").json()

    # An empty id would read as a deployment the FE parity has to fail; absent
    # keeps the row pending until the backend is configured for v3.
    assert set(body["contracts"]) == BASE_CONTRACTS
    assert body["usdc_sac"] is None


def test_v3_ids_reported_under_book_names(client, monkeypatch):
    from app.config import settings

    # Padding is tolerated by the settings validator; the report strips it,
    # because the FE parity compares ids for strict equality.
    monkeypatch.setattr(settings, "escrow_v3_contract", f" {V3_XLM} ")
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", V3_USDC)
    monkeypatch.setattr(settings, "stellar_usdc_sac", USDC_SAC)
    monkeypatch.setattr(settings, "reputation_ledger_v3", f"{LEDGER_V3} ")

    contracts = client.get("/api/stellar/network").json()["contracts"]

    assert contracts["payment_escrow_v3_xlm"] == V3_XLM
    assert contracts["payment_escrow_v3_usdc"] == V3_USDC
    assert contracts["reputation_ledger_v3"] == LEDGER_V3
    assert set(contracts) == BASE_CONTRACTS | {
        "payment_escrow_v3_xlm",
        "payment_escrow_v3_usdc",
        "reputation_ledger_v3",
    }


def test_one_v3_instance_is_reported_alone(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "escrow_v3_contract", V3_XLM)
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")

    contracts = client.get("/api/stellar/network").json()["contracts"]

    assert contracts["payment_escrow_v3_xlm"] == V3_XLM
    assert "payment_escrow_v3_usdc" not in contracts


def test_usdc_sac_top_level(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "stellar_usdc_sac", f"{USDC_SAC}  ")

    body = client.get("/api/stellar/network").json()

    # Beside `asset_sac`, where the book's other SAC is reported: a token, not
    # an Orizon contract.
    assert body["usdc_sac"] == USDC_SAC
    assert "usdc_sac" not in body["contracts"]
