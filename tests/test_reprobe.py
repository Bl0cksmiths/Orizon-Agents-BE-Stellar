"""Re-probes (S2-11): a demoted agent waits 24 h, and routable agents are re-checked daily.

A demoted agent may be probed again no sooner than 24 h after its demotion,
by its owner, by a bind or by the lazy re-probe; a failed re-probe re-stamps
`last_demoted_at`, restarting the clock (owner ruling). The platform's
operator key bypasses the wait (S11-G), and the probe records that it did.

`refresh_due` is the lazy re-probe, run after each decompose's admission
read: a demoted agent past its 24 h, and a canary or admitted agent with no
probe in 24 h, are probed in the background, each at most once an hour by this
process. Never on a timer: a timer would wake a suspended Neon compute (PR
#128). Re-probes change routing only; nothing here touches the listing.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from typing import Any

import pytest
from stellar_sdk import Keypair

from app.services import admission
from app.services.admission import AdmissionRecord, DemotedRecently

AGENT = "agt_rp1"
URL = "https://agent.example/run"
OWNER = Keypair.from_raw_ed25519_seed(bytes(range(9, 41))).public_key
DAY = 86_400.0


@pytest.fixture
def gate(hermetic_settings, monkeypatch):
    """Admission on, no probe cooldown, AGENT bound to URL, and the probe's checks scripted."""
    from app.services.binding_store import close_binding_store, get_binding_store

    monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
    monkeypatch.setattr(admission, "PROBE_COOLDOWN_SECONDS", 0.0)

    async def owner_of(agent_id: str) -> str:
        return OWNER

    monkeypatch.setattr(admission.external_binding, "resolve_owner", owner_of)
    asyncio.run(close_binding_store())
    asyncio.run(get_binding_store().put(AGENT, URL, OWNER))
    yield hermetic_settings
    asyncio.run(close_binding_store())


class Script:
    """The probe's verdict, scripted: every gating check passes or fails together."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, ok: bool = True) -> None:
        self.ok = ok
        self.calls = 0
        monkeypatch.setattr(admission, "_run_checks", self._run)

    async def _run(self, agent_id: str, endpoint_url: str, owner: str, transport: Any, checks: dict[str, Any]) -> None:
        self.calls += 1
        for name in admission.GATING_CHECKS:
            checks[name] = {"ok": self.ok, "rule": None if self.ok else "error_status"}


def _demoted(at: float) -> None:
    async def seed() -> None:
        store = admission.get_admission_store()
        await store.ensure(AGENT, "bound", at - 10)
        await store.transition(AGENT, "bound", "probing", now=at - 5)
        await store.transition(AGENT, "probing", "demoted", now=at)

    asyncio.run(seed())


def _row() -> AdmissionRecord:
    row = asyncio.run(admission.get_admission_store().get(AGENT))
    assert row is not None
    return row


def _probe(trigger: admission.ProbeTrigger) -> tuple[admission.ProbeRecord, str]:
    return asyncio.run(admission.run_probe(AGENT, trigger=trigger, transport=object()))  # type: ignore[arg-type]


# ── the 24 h wait ───────────────────────────────────────────────


@pytest.mark.parametrize("trigger", ["owner", "bind", "reprobe"])
def test_a_demoted_agent_cannot_be_probed_within_24_hours(gate, monkeypatch, trigger):
    script = Script(monkeypatch)
    _demoted(time.time() - 3600)

    with pytest.raises(DemotedRecently) as refused:
        _probe(trigger)

    assert 22 * 3600 < refused.value.retry_after <= 23 * 3600 + 1
    assert script.calls == 0
    row = _row()
    assert row.state == "demoted"
    assert row.last_probe_at is None  # nothing recorded: no probe ran


def test_a_refused_probe_does_not_start_the_owner_cooldown(gate, monkeypatch):
    monkeypatch.setattr(admission, "PROBE_COOLDOWN_SECONDS", 60.0)
    Script(monkeypatch)
    _demoted(time.time() - 3600)

    with pytest.raises(DemotedRecently):
        _probe("owner")

    assert admission.cooldown_remaining(AGENT) == 0.0


def test_after_24_hours_a_passing_reprobe_returns_the_agent_to_canary(gate, monkeypatch):
    Script(monkeypatch, ok=True)
    _demoted(time.time() - DAY - 60)

    record, state = _probe("reprobe")

    assert (record.ok, state) == (True, "canary")


def test_a_failed_reprobe_restarts_the_24_hour_clock(gate, monkeypatch):
    Script(monkeypatch, ok=False)
    demoted_at = time.time() - DAY - 60
    _demoted(demoted_at)

    record, state = _probe("reprobe")

    assert (record.ok, state) == (False, "demoted")
    assert _row().last_demoted_at > demoted_at + DAY
    with pytest.raises(DemotedRecently):
        _probe("owner")


def test_the_operator_key_bypasses_the_wait_and_says_so(gate, monkeypatch, caplog):
    Script(monkeypatch, ok=True)
    _demoted(time.time() - 3600)

    with caplog.at_level(logging.WARNING, logger="app.services.admission"):
        record, state = _probe("operator")

    assert (record.ok, state) == (True, "canary")
    assert record.checks["meta"]["override"] == "operator_override"
    assert f"agent_id={AGENT} operator_override" in caplog.text


def test_an_ordinary_probe_records_no_override(gate, monkeypatch):
    Script(monkeypatch, ok=True)
    _demoted(time.time() - DAY - 60)

    record, _ = _probe("operator")

    assert "override" not in record.checks["meta"]


def test_a_bind_of_a_recently_demoted_agent_swallows_the_refusal(gate, monkeypatch, caplog):
    # The bind itself succeeded; its background probe is refused and logged.
    Script(monkeypatch)
    _demoted(time.time() - 3600)

    with caplog.at_level(logging.INFO, logger="app.services.admission"):
        asyncio.run(admission._auto_probe(AGENT))

    assert "reason=DemotedRecently" in caplog.text
    assert _row().state == "demoted"


@pytest.mark.parametrize("trigger", ["owner", "bind"])
def test_unbind_and_rebind_do_not_skip_the_wait(gate, monkeypatch, trigger):
    # The hooks keep last_demoted_at (ADR 0018, S2-10): a demoted owner who
    # unbinds and rebinds is `bound` again, and still waits out the 24 h.
    script = Script(monkeypatch, ok=True)
    _demoted(time.time() - 3600)

    async def rebind() -> None:
        await admission.on_unbound(AGENT)
        await admission.on_bound(AGENT, URL)

    asyncio.run(rebind())
    assert _row().state == "bound"

    with pytest.raises(DemotedRecently):
        _probe(trigger)

    assert script.calls == 0
    assert _row().state == "bound"


def test_the_wait_helper(gate):
    now = 1_800_000_000.0
    demoted = AdmissionRecord(agent_id=AGENT, state="demoted", since=now - 3600, last_demoted_at=now - 3600)
    old = AdmissionRecord(agent_id=AGENT, state="demoted", since=now - DAY, last_demoted_at=now - DAY - 1)
    canary = AdmissionRecord(agent_id=AGENT, state="canary", since=now, last_demoted_at=now - 3600)
    rebound = AdmissionRecord(agent_id=AGENT, state="bound", since=now, last_demoted_at=now - 3600)

    assert admission.demotion_wait(demoted, now) == DAY - 3600
    assert admission.demotion_wait(old, now) == 0.0
    assert admission.demotion_wait(canary, now) == 0.0
    assert admission.demotion_wait(rebound, now) == DAY - 3600
    assert admission.demotion_wait(None, now) == 0.0


# ── the route ───────────────────────────────────────────────────


def _sign(keypair: Keypair, message: str) -> str:
    return base64.b64encode(keypair.sign(message.encode("utf-8"))).decode("ascii")


def test_the_route_answers_409_with_retry_after_and_keeps_the_nonce(client, hermetic_settings, monkeypatch):
    owner = Keypair.random()
    monkeypatch.setattr(hermetic_settings, "admission_enabled", True)

    async def owner_of(agent_id: str) -> str:
        return owner.public_key

    monkeypatch.setattr(admission.external_binding, "resolve_owner", owner_of)
    _demoted(time.time() - 3600)
    minted = client.post(f"/api/agents/{AGENT}/admission/challenge").json()
    body = {"signature": _sign(owner, minted["message"])}

    refused = client.post(f"/api/agents/{AGENT}/admission/probe", json=body)

    assert (refused.status_code, refused.json()["detail"]) == (409, "demoted_recently")
    assert 22 * 3600 < int(refused.headers["Retry-After"]) <= 23 * 3600 + 1

    # Past the wait, the same signed challenge still works: the 409 did not spend it.
    monkeypatch.setattr(admission, "DEMOTION_COOLDOWN_SECONDS", 0.0)
    calls: list[str] = []

    async def probed(agent_id: str, *, trigger: str, transport: Any = None) -> Any:
        calls.append(trigger)
        record = admission.ProbeRecord(agent_id=agent_id, at=time.time(), ok=True, checks={"meta": {}}, id=1)
        return record, "canary"

    monkeypatch.setattr(admission, "run_probe", probed)
    later = client.post(f"/api/agents/{AGENT}/admission/probe", json=body)

    assert later.status_code == 200, later.text
    assert calls == ["owner"]


def test_the_route_maps_a_refusal_inside_the_probe_to_409(client, hermetic_settings, monkeypatch):
    # The pre-check passed but another instance demoted the agent meanwhile.
    monkeypatch.setattr(hermetic_settings, "admission_enabled", True)
    monkeypatch.setattr(hermetic_settings, "api_key", "k" * 40)

    async def refused(agent_id: str, *, trigger: str, transport: Any = None) -> Any:
        raise DemotedRecently(120.2)

    monkeypatch.setattr(admission, "run_probe", refused)

    response = client.post(f"/api/agents/{AGENT}/admission/probe", json={}, headers={"X-API-Key": "k" * 40})

    assert (response.status_code, response.json()["detail"]) == (409, "demoted_recently")
    assert response.headers["Retry-After"] == "121"


# ── the lazy re-probe ───────────────────────────────────────────


def _rec(state: str, *, last_demoted_at: float | None = None, last_probe_at: float | None = None) -> AdmissionRecord:
    return AdmissionRecord(
        agent_id=AGENT,
        state=state,  # type: ignore[arg-type]
        since=0.0,
        last_demoted_at=last_demoted_at,
        last_probe_at=last_probe_at,
    )


@pytest.fixture
def scheduled(monkeypatch) -> list[tuple[str, str]]:
    """What `refresh_due` started, without running a probe."""
    started: list[tuple[str, str]] = []

    async def fake(agent_id: str, *, trigger: str, transport: Any = None) -> Any:
        started.append((agent_id, trigger))
        return None

    monkeypatch.setattr(admission, "run_probe", fake)
    return started


def _due(rows: dict[str, AdmissionRecord], now: float) -> list[str]:
    async def body() -> list[str]:
        due = admission.refresh_due(rows, now=now)
        await asyncio.gather(*admission._auto_tasks)
        return due

    return asyncio.run(body())


NOW = 1_800_000_000.0


@pytest.mark.parametrize(
    ("record", "due"),
    [
        pytest.param(_rec("demoted", last_demoted_at=NOW - DAY - 1), True, id="demoted past 24 h"),
        pytest.param(_rec("demoted", last_demoted_at=NOW - 3600), False, id="demoted within 24 h"),
        pytest.param(_rec("canary", last_probe_at=None), True, id="canary never probed"),
        pytest.param(_rec("canary", last_probe_at=NOW - 7200), False, id="canary probed 2 h ago"),
        pytest.param(_rec("admitted", last_probe_at=NOW - DAY - 1), True, id="admitted probed over 24 h ago"),
        pytest.param(_rec("bound", last_probe_at=None), False, id="bound is the owner's to probe"),
        pytest.param(_rec("probing", last_probe_at=None), False, id="probing is already being probed"),
    ],
)
def test_what_is_due(gate, scheduled, record, due):
    assert _due({AGENT: record}, NOW) == ([AGENT] if due else [])
    assert scheduled == ([(AGENT, "reprobe")] if due else [])


def test_an_agent_is_retried_at_most_once_an_hour(gate, scheduled):
    rows = {AGENT: _rec("canary")}

    assert _due(rows, NOW) == [AGENT]
    assert _due(rows, NOW + 60) == []
    assert _due(rows, NOW + admission.REPROBE_SPACING_SECONDS + 1) == [AGENT]


def test_nothing_is_due_while_admission_is_disabled(gate, scheduled):
    gate.admission_enabled = False

    assert _due({AGENT: _rec("canary")}, NOW) == []
    assert scheduled == []


def test_nothing_is_started_after_shutdown(gate, scheduled):
    asyncio.run(admission.stop())

    assert _due({AGENT: _rec("canary")}, NOW) == []


def test_the_attempt_record_is_bounded(gate, scheduled, monkeypatch):
    monkeypatch.setattr(admission, "MAX_REPROBE_ATTEMPTS", 3)
    admission.register_callbacks()
    rows = {f"agt_rp{i}": _rec("canary") for i in range(5)}

    _due(rows, NOW)

    assert len(admission._reprobe_attempts) <= 3


def test_a_running_reprobe_is_cancelled_by_shutdown(gate, monkeypatch):
    started = asyncio.Event()

    async def slow(agent_id: str, *, trigger: str, transport: Any = None) -> Any:
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(admission, "run_probe", slow)

    async def body() -> bool:
        admission.refresh_due({AGENT: _rec("canary")}, now=NOW)
        (task,) = admission._auto_tasks
        await started.wait()
        await admission.stop()
        return task.cancelled()

    assert asyncio.run(body()) is True


def test_a_failing_reprobe_is_logged_and_swallowed(gate, monkeypatch, caplog):
    async def boom(agent_id: str, *, trigger: str, transport: Any = None) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(admission, "run_probe", boom)

    with caplog.at_level(logging.INFO, logger="app.services.admission"):
        _due({AGENT: _rec("canary")}, NOW)

    assert f"re-probe skipped agent_id={AGENT} reason=RuntimeError" in caplog.text


def test_the_decompose_read_runs_the_lazy_reprobe(gate, monkeypatch):
    seen: list[dict[str, AdmissionRecord]] = []
    monkeypatch.setattr(admission, "refresh_due", lambda rows, now=None: seen.append(rows) or [])
    _demoted(time.time() - 3600)

    rows = asyncio.run(admission.plan_states([AGENT]))

    assert rows is not None
    assert seen == [rows]


def test_nothing_is_started_outside_a_running_loop(gate, scheduled):
    assert admission.refresh_due({AGENT: _rec("canary")}, now=NOW) == []
    assert scheduled == []
