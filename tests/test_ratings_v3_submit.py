"""A v3 run's automatic ratings go through each hold's escrow receipt (S2-33).

`_follow_up` sends a v3 run (a 64-hex authorization) to `_submit_ratings_v3`,
which rates each paid step's hold with `submit_for_receipt` on ledger v3 —
no weight, the ledger reads it from the hold — and a v2 run to the legacy
path exactly as before. The ledger client and the store are fakes or the
in-memory store; nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import replace
from typing import Any

import pytest

from app.config import settings
from app.schemas import Plan, PlanStep, StoredPlan, TraceLine
from app.services import execution_svc, rating_v3, reputation_svc
from app.services import rating_writer as rw
from app.services.dispute_store import InMemoryDisputeStore
from app.state import state
from app.stellar import client as sc
from tests.test_dispute_store_v3 import XLM, a_hold

LEDGER_V3 = "C" + "L" * 55
V3_AUTH = "ab" * 32
V2_AUTH = "ab" * 16
DELIVERED = {"artifact": {"title": "x"}, "critic_violations": []}


@pytest.fixture
def world(monkeypatch):
    store = InMemoryDisputeStore()
    submitted: list[tuple[str, str, int]] = []
    answers: list[Any] = []
    invalidated: list[tuple[str, str]] = []

    async def submit_auto(escrow: str, hold_id_hex: str, rating: int) -> dict[str, Any]:
        submitted.append((escrow, hold_id_hex, rating))
        answer = answers.pop(0) if answers else {"hash": "f" * 64, "status": "SUCCESS"}
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(settings, "reputation_enabled", True)
    monkeypatch.setattr(settings, "stellar_reputation_ledger", "C" + "A" * 55)
    monkeypatch.setattr(settings, "reputation_ledger_v3", LEDGER_V3)
    monkeypatch.setattr(settings, "stellar_signing_key", "S-present")
    monkeypatch.setattr(execution_svc, "get_dispute_store", lambda: store)
    monkeypatch.setattr(rating_v3, "submit_auto", submit_auto)
    monkeypatch.setattr(
        reputation_svc, "invalidate_rep", lambda agent, *, ledger="legacy": invalidated.append((agent, ledger))
    )
    monkeypatch.setattr(rw, "_skip_warned_at", {})
    monkeypatch.setattr(rw, "_skips_unreported", {})
    return store, submitted, answers, invalidated


def _plan(n: int = 3, agent: str | None = None) -> StoredPlan:
    steps = [
        PlanStep(
            agent_id=agent or f"agt_{i}",
            agent_name=f"w.{i}",
            rationale="r",
            est_price_usdc=0.05,
            est_eta_seconds=1.0,
        )
        for i in range(n)
    ]
    return StoredPlan(id="pln_v3", intent="rate", plan=Plan(steps=steps), total_usdc=0.05 * n, total_eta=1.0)


def _holds(store: InMemoryDisputeStore, task_id: str, *indexes: int, **overrides: Any) -> list[Any]:
    rows = [replace(a_hold(i), task_id=task_id, **overrides) for i in indexes]
    asyncio.run(store.record_holds(rows))
    return rows


def _follow_up(task_id: str, plan: StoredPlan, auth: str, delivered: dict[int, Any] | None = None) -> list[TraceLine]:
    run = execution_svc._RunState(context={})
    run.delivered.update(delivered if delivered is not None else dict.fromkeys(range(len(plan.plan.steps)), DELIVERED))
    asyncio.run(execution_svc._follow_up(task_id, time.monotonic(), plan, run, [], b"\x05" * 16, "G-payer", auth))
    return state.traces.get(task_id, [])


def _task() -> str:
    return f"tsk_{secrets.token_hex(4)}"


def test_v3_run_rates_each_paid_step_through_submit_for_receipt(world):
    store, submitted, _answers, invalidated = world
    task = _task()
    holds = _holds(store, task, 0, 1)
    lines = _follow_up(task, _plan(2), V3_AUTH)
    assert submitted == [(XLM, holds[0].hold_id_hex, 95), (XLM, holds[1].hold_id_hex, 95)]
    assert invalidated == [("agt_0", "v3"), ("agt_1", "v3")]
    proofs = [line.msg for line in lines if line.level == "proof"]
    assert proofs == [
        "reputation → w.0 rated 95/100 · tx ffffffffff…",
        "reputation → w.1 rated 95/100 · tx ffffffffff…",
    ]
    ratings = asyncio.run(store.hold_ratings([(XLM, h.hold_id_hex) for h in holds]))
    assert {r.auto_rating for r in ratings.values()} == {95}


def test_agent_hired_twice_is_rated_on_each_hold(world):
    store, submitted, _answers, _invalidated = world
    task = _task()
    _holds(store, task, 0, 1, agent_id="agt_same")
    _follow_up(task, _plan(2, agent="agt_same"), V3_AUTH)
    assert len(submitted) == 2


def test_failed_and_unpaid_steps_not_rated_and_traced(world):
    store, submitted, _answers, _invalidated = world
    task = _task()
    _holds(store, task, 1)
    lines = _follow_up(task, _plan(3), V3_AUTH, delivered={1: DELIVERED})
    assert [s[1] for s in submitted] == [a_hold(1).hold_id_hex]
    assert any("2 step(s) had no escrow receipt" in line.msg for line in lines)


def test_a_disputed_or_already_rated_hold_is_passed_over(world):
    store, submitted, _answers, _invalidated = world
    task = _task()
    rows = _holds(store, task, 0)
    _holds(store, task, 1, state="disputed")
    asyncio.run(store.set_hold_rating(XLM, rows[0].hold_id_hex, kind="auto", rating=70, tx="aa" * 32))
    lines = _follow_up(task, _plan(2), V3_AUTH)
    assert submitted == []
    assert any(line.msg == "reputation → w.1: not rated while disputed" for line in lines)


def test_v2_run_still_uses_legacy_submit(world, monkeypatch):
    _store, submitted, _answers, _invalidated = world
    legacy: list[str] = []

    async def submit_rating_async(agent_id, *_args):
        legacy.append(agent_id)
        return {"hash": "e" * 64, "status": "SUCCESS"}

    monkeypatch.setattr(sc, "submit_rating_async", submit_rating_async)
    _follow_up(_task(), _plan(1), V2_AUTH)
    assert legacy == ["agt_0"] and submitted == []


@pytest.mark.parametrize(("code", "name"), [(20, "NotAllowed"), (21, "ReceiptMismatch"), (22, "NotSettled")])
def test_not_allowed_receipt_mismatch_not_settled_map_to_names(world, code, name):
    store, _submitted, answers, invalidated = world
    task = _task()
    rows = _holds(store, task, 0)
    answers.append(sc.ContractError("simulation failed: details", code))
    lines = _follow_up(task, _plan(1), V3_AUTH)
    assert [line.msg for line in lines if line.level == "error"] == [f"reputation submit failed for w.0: {name}"]
    assert invalidated == []
    got = asyncio.run(store.hold_ratings([(XLM, rows[0].hold_id_hex)]))
    assert got[(XLM, rows[0].hold_id_hex)].rating_error == name


def test_in_flight_stores_rpc_with_the_hash(world):
    store, _submitted, answers, _invalidated = world
    task = _task()
    rows = _holds(store, task, 0)
    answers.append(sc.InFlightError("poll failed: details", "d" * 64))
    lines = _follow_up(task, _plan(1), V3_AUTH)
    assert [line.msg for line in lines if line.level == "error"] == [
        "reputation submit failed for w.0: rpc error · may have landed · tx dddddddddd…"
    ]
    got = asyncio.run(store.hold_ratings([(XLM, rows[0].hold_id_hex)]))[(XLM, rows[0].hold_id_hex)]
    assert (got.rating_error, got.auto_rating_tx) == ("rpc", "d" * 64)


@pytest.mark.parametrize(
    ("status", "token", "reason"), [("timeout", "rpc", "unconfirmed"), ("FAILED", "failed", "transaction failed")]
)
def test_a_rating_that_did_not_land_is_stored_and_traced(world, status, token, reason):
    store, _submitted, answers, invalidated = world
    task = _task()
    rows = _holds(store, task, 0)
    answers.append({"hash": "c" * 64, "status": status})
    lines = _follow_up(task, _plan(1), V3_AUTH)
    assert [line.msg for line in lines if line.level == "error"] == [
        f"reputation submit failed for w.0: {reason} · tx cccccccccc…"
    ]
    assert invalidated == []
    got = asyncio.run(store.hold_ratings([(XLM, rows[0].hold_id_hex)]))[(XLM, rows[0].hold_id_hex)]
    assert got.rating_error == token


def test_config_gap_v3_traced_and_skipped(world, monkeypatch):
    _store, submitted, _answers, _invalidated = world
    monkeypatch.setattr(settings, "reputation_ledger_v3", "")
    lines = _follow_up(_task(), _plan(1), V3_AUTH)
    assert submitted == []
    assert [line.msg for line in lines] == ["ratings not submitted: no receipt-bound ledger is configured"]


def test_an_unreadable_store_skips_the_ratings_with_a_trace(world, monkeypatch):
    _store, submitted, _answers, _invalidated = world

    class Down(InMemoryDisputeStore):
        async def holds_for_task(self, task_id):
            raise OSError("down")

    monkeypatch.setattr(execution_svc, "get_dispute_store", Down)
    lines = _follow_up(_task(), _plan(1), V3_AUTH)
    assert submitted == []
    assert [line.msg for line in lines] == ["ratings not submitted: the escrow holds could not be read"]


def test_store_write_failures_never_fail_the_rating(world, monkeypatch, caplog):
    store, _submitted, answers, invalidated = world
    task = _task()
    _holds(store, task, 0, 1)

    async def broken(*_a, **_k):
        raise OSError("down")

    monkeypatch.setattr(store, "set_hold_rating", broken)
    monkeypatch.setattr(store, "set_rating_error", broken)
    answers.extend([{"hash": "f" * 64, "status": "SUCCESS"}, sc.ContractError("x", 20)])
    lines = _follow_up(task, _plan(2), V3_AUTH)
    assert [line.level for line in lines] == ["proof", "error"]
    assert invalidated == [("agt_0", "v3")]
    assert "hold row was not updated" in caplog.text and "error not stored" in caplog.text


def test_no_paid_settle_rates_nothing(world):
    _store, submitted, _answers, _invalidated = world
    run = execution_svc._RunState(context={})
    asyncio.run(execution_svc._follow_up(_task(), time.monotonic(), _plan(1), run, [], None, "G-payer", V3_AUTH))
    assert submitted == []
