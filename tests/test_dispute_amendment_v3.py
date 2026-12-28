"""The reputation amendment on a resolved escrow v3 dispute (S2-33, OD-E10).

A refunded dispute calls ledger v3 `record_dispute` against the hold's
receipt, stores the hash on the hold and drops the agent's cached score. A
rejected one (0 bps) leaves no mark. A failed amendment never fails the
resolve, and a repeat resolve retries it. The escrow is `Chain` from the S2-30
tests and the ledger client is a fake; nothing reaches the network.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_dispute_v3 import ESCROW, HOLD, Chain, _fresh, chain_hold, open_v3, seed  # noqa: F401 - _fresh is autouse

from app.config import settings
from app.main import app
from app.services import dispute_store, dispute_svc, rating_v3, reputation_svc
from app.services.dispute_store import DISPUTE_RECORDED_EARLIER
from app.stellar import client as sc

LEDGER_V3 = "C" + "L" * 55
NOTE = "The translation was in the wrong language."


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"recorded": [], "answers": [], "invalidated": []}

    async def record_dispute(escrow: str, hold_id_hex: str) -> dict[str, Any]:
        calls["recorded"].append((escrow, hold_id_hex))
        answer = calls["answers"].pop(0) if calls["answers"] else {"hash": "dd" * 32, "status": "SUCCESS"}
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    monkeypatch.setattr(settings, "stellar_signing_key", "S-present")
    monkeypatch.setattr(rating_v3, "record_dispute", record_dispute)
    monkeypatch.setattr(
        reputation_svc,
        "invalidate_rep",
        lambda agent, *, ledger="legacy": calls["invalidated"].append((agent, ledger)),
    )
    dispute_svc.ON_RESOLVED.append(dispute_svc.amend_reputation_v3)
    return calls


def _recorded_tx() -> str | None:
    store = dispute_store.get_dispute_store()
    rated = asyncio.run(store.hold_ratings([(ESCROW, HOLD.hex())])).get((ESCROW, HOLD.hex()))
    return None if rated is None else rated.dispute_recorded_tx


def _resolve(monkeypatch, bps: int) -> dispute_store.DisputeRecord:
    seed()
    chain = Chain(monkeypatch, chain_hold())
    dispute = open_v3(chain)
    return asyncio.run(dispute_svc.resolve(dispute.id, refund_bps=bps, note=NOTE))


@pytest.mark.parametrize("bps", [10_000, 5_000])
def test_refunded_resolve_calls_record_dispute_once(monkeypatch, ledger, bps) -> None:
    resolved = _resolve(monkeypatch, bps)
    assert resolved.status == "refunded"
    assert ledger["recorded"] == [(ESCROW, HOLD.hex())]
    assert _recorded_tx() == "dd" * 32
    assert ledger["invalidated"] == [("agt_a", "v3")]


def test_rejected_resolve_records_nothing(monkeypatch, ledger) -> None:
    assert _resolve(monkeypatch, 0).status == "rejected"
    assert ledger["recorded"] == []
    assert _recorded_tx() is None


@pytest.mark.parametrize(
    "failure",
    [sc.ContractError("simulation failed: details", 22), OSError("rpc down"), {"hash": "cc" * 32, "status": "FAILED"}],
)
def test_record_failure_never_fails_resolve(monkeypatch, ledger, caplog, failure) -> None:
    ledger["answers"].append(failure)
    resolved = _resolve(monkeypatch, 10_000)
    assert resolved.status == "refunded"
    assert _recorded_tx() is None
    assert ledger["invalidated"] == []
    assert "not recorded on the ledger" in caplog.text or "record did not land" in caplog.text


def test_a_replay_reads_as_recorded_earlier(monkeypatch, ledger) -> None:
    ledger["answers"].append({"hash": None, "status": "SUCCESS", "replayed": True})
    _resolve(monkeypatch, 10_000)
    assert _recorded_tx() == DISPUTE_RECORDED_EARLIER


def test_repeat_resolve_retries_failed_amendment(monkeypatch, ledger) -> None:
    ledger["answers"].append(OSError("rpc down"))
    resolved = _resolve(monkeypatch, 10_000)
    assert _recorded_tx() is None
    with pytest.raises(dispute_svc.DisputeError) as again:
        asyncio.run(dispute_svc.resolve(resolved.id, refund_bps=10_000, note=NOTE))
    assert again.value.code == "already_adjudicated"
    assert again.value.existing is not None and again.value.existing.status == "refunded"
    assert len(ledger["recorded"]) == 2
    assert _recorded_tx() == "dd" * 32
    # Recorded now: a third resolve answers the same and writes nothing.
    with pytest.raises(dispute_svc.DisputeError):
        asyncio.run(dispute_svc.resolve(resolved.id, refund_bps=10_000, note=NOTE))
    assert len(ledger["recorded"]) == 2


def test_repeat_resolve_of_a_rejected_dispute_records_nothing(monkeypatch, ledger) -> None:
    resolved = _resolve(monkeypatch, 0)
    with pytest.raises(dispute_svc.DisputeError):
        asyncio.run(dispute_svc.resolve(resolved.id, refund_bps=0, note=NOTE))
    assert ledger["recorded"] == []


def test_without_ledger_v3_the_amendment_does_nothing(monkeypatch, ledger) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")
    assert _resolve(monkeypatch, 10_000).status == "refunded"
    assert ledger["recorded"] == []


@pytest.mark.parametrize(("ledger_v3", "registered"), [(LEDGER_V3, True), ("", False)])
def test_boot_registers_the_amendment_only_with_ledger_v3(monkeypatch, ledger_v3, registered) -> None:
    monkeypatch.setattr(settings, "reputation_ledger_v3", ledger_v3)
    monkeypatch.setattr(settings, "escrow_v3_contract", "")
    monkeypatch.setattr(settings, "escrow_v3_usdc_contract", "")
    with TestClient(app):
        hooks = list(dispute_svc.ON_RESOLVED)
    assert (dispute_svc.amend_reputation_v3 in hooks) is registered
    assert hooks.count(dispute_svc.amend_reputation_v3) <= 1
