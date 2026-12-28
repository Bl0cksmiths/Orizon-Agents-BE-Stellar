"""A scorer verdict per ledger: the legacy ReputationLedger and ledger v3 (S2-33).

Once REPUTATION_LEDGER_V3 is set the backend writes to two ledgers — v2 runs
to the legacy one, v3 runs and dispute amendments to ledger v3 — and each
takes ratings only from its own stored Scorer. One verdict cannot speak for
both, so each ledger keeps its own read, and a caller that names none still
gets the legacy one.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from stellar_sdk import Keypair, StrKey

from app.config import settings
from app.services import rating_writer as rw
from app.stellar import client as sc

SIGNER = Keypair.from_raw_ed25519_seed(b"\x0a" * 32).public_key
OTHER = Keypair.from_raw_ed25519_seed(b"\x0b" * 32).public_key
LEGACY = StrKey.encode_contract(b"\x0c" * 32)
V3 = StrKey.encode_contract(b"\x0d" * 32)


@pytest.fixture(autouse=True)
def writer(monkeypatch):
    for name in ("_last_read", "_last_read_v3", "_read_task", "_read_task_v3", "_report_task"):
        monkeypatch.setattr(rw, name, None)
    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "stellar_reputation_ledger", LEGACY)
    monkeypatch.setattr(settings, "reputation_ledger_v3", V3)
    monkeypatch.setattr(settings, "stellar_signing_key", "S-set")
    monkeypatch.setattr(sc, "signer_public_key", lambda: SIGNER)


def _chain(monkeypatch, scorers: dict[str, str | None]) -> list[str]:
    reads: list[str] = []

    def ledger_scorer(ledger: str) -> str | None:
        reads.append(ledger)
        return scorers[ledger]

    monkeypatch.setattr(sc, "ledger_scorer", ledger_scorer)
    return reads


def test_verdicts_are_kept_per_ledger(monkeypatch):
    reads = _chain(monkeypatch, {LEGACY: SIGNER, V3: OTHER})
    legacy = asyncio.run(rw.check())
    v3 = asyncio.run(rw.check("v3"))
    assert (legacy.status, legacy.scorer) == ("scorer", SIGNER)
    assert (v3.status, v3.scorer, v3.signer) == ("not_scorer", OTHER, SIGNER)
    assert reads == [LEGACY, V3]
    # Each is cached on its own: asking again reads nothing.
    assert rw.verdict().status == "scorer" and rw.verdict("v3").status == "not_scorer"
    asyncio.run(rw.check())
    asyncio.run(rw.check("v3"))
    assert reads == [LEGACY, V3]


def test_default_verdict_is_legacy_for_old_callers(monkeypatch):
    _chain(monkeypatch, {LEGACY: SIGNER, V3: OTHER})
    asyncio.run(rw.check("v3"))
    assert rw.verdict().status == "unchecked"
    assert rw.verdict("v3").status == "not_scorer"


def test_ledger_v3_unset_is_disabled_with_its_own_gap(monkeypatch):
    monkeypatch.setattr(settings, "reputation_ledger_v3", " ")
    v = rw.verdict("v3")
    assert v.status == "disabled"
    assert v.gap is not None and v.gap.problem == "REPUTATION_LEDGER_V3 is unset"
    assert v.gap.reason == "no receipt-bound ledger is configured"
    assert rw.config_gap() is None


def test_a_v3_read_of_another_ledger_is_not_reused(monkeypatch):
    reads = _chain(monkeypatch, {V3: SIGNER, LEGACY: SIGNER})
    rw._store_read("v3", rw._ScorerRead(LEGACY, 0.0, scorer=SIGNER))
    assert rw.verdict("v3").status == "unchecked"
    asyncio.run(rw.check("v3"))
    assert reads == [V3]


def test_startup_reports_both_ledgers_when_v3_is_set(monkeypatch, caplog):
    _chain(monkeypatch, {LEGACY: SIGNER, V3: OTHER})
    with caplog.at_level(logging.INFO, logger=rw.logger.name):
        asyncio.run(rw._check_and_report())
    assert f"Scorer of ReputationLedger {LEGACY}" in caplog.text
    assert f"but ReputationLedger v3 {V3} accepts ratings only from its Scorer {OTHER}" in caplog.text


def test_startup_reports_only_legacy_while_v3_is_unset(monkeypatch, caplog):
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")
    reads = _chain(monkeypatch, {LEGACY: SIGNER})
    with caplog.at_level(logging.INFO, logger=rw.logger.name):
        asyncio.run(rw._check_and_report())
    assert reads == [LEGACY]
    assert "v3" not in caplog.text


def test_v3_messages_name_the_v3_variable(monkeypatch, caplog):
    _chain(monkeypatch, {V3: None})
    with caplog.at_level(logging.WARNING, logger=rw.logger.name):
        rw.report(asyncio.run(rw.check("v3")), "v3")
    assert "Check REPUTATION_LEDGER_V3 against" in caplog.text


def test_v3_unchecked_names_the_v3_ledger(monkeypatch, caplog):
    def broken(ledger: str) -> str | None:
        raise ConnectionError("down")

    monkeypatch.setattr(sc, "ledger_scorer", broken)
    with caplog.at_level(logging.WARNING, logger=rw.logger.name):
        rw.report(asyncio.run(rw.check("v3")), "v3")
    assert f"Scorer of ReputationLedger v3 {V3} (ConnectionError)" in caplog.text


def test_refresh_and_stop_cover_the_v3_read(monkeypatch):
    _chain(monkeypatch, {V3: SIGNER})

    async def scenario() -> None:
        rw.refresh_if_stale("v3")
        task = rw._read_task_v3
        assert task is not None
        await rw.stop()
        assert rw._read_task_v3 is None

    asyncio.run(scenario())
