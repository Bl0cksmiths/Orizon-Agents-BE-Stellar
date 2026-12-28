"""The escrow v3 release sweeper (S2-30): event-driven, chain-read outcomes, quiet while idle.

Faked at the seams: `escrow_v3.read_hold` / `release` / `read_authorization` /
`holds_of` for the chain, a counting store for Postgres, the activity tracker
on a clock the test moves, and the sweeper's own wall clock. Nothing reaches
testnet or a database.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

import pytest

from app.config import settings
from app.services import activity, escrow_v3, release_sweeper
from app.services.dispute_store import HoldRow
from app.stellar import client as sc

XLM = "CDLGVMX3U3VPZOWYVPVGBIRYNRETV5W7J5WVXL2BDZSNXQAAVEHHB2NY"
OWNER = "GOWNERAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
PAYER = "GBUYERAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NOW = 1_800_000_000.0
AUTH = bytes(range(32))


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Store:
    """Counts every call; CAS answers like the real store against `rows`."""

    def __init__(self, rows: list[HoldRow] | None = None) -> None:
        self.rows = {(r.escrow, r.hold_id_hex): r for r in rows or []}
        self.calls: list[tuple[str, Any]] = []
        self.fail = False

    async def open_holds(self) -> tuple[HoldRow, ...]:
        self.calls.append(("open_holds", None))
        if self.fail:
            raise RuntimeError("store down")
        return tuple(r for r in self.rows.values() if r.state in ("held", "disputed"))

    async def cas_hold_state(
        self, escrow: str, hold_id_hex: str, *, expected: tuple[str, ...], new: str, **fields: Any
    ):
        self.calls.append(("cas", (hold_id_hex, expected, new, fields)))
        if self.fail:
            raise RuntimeError("store down")
        row = self.rows.get((escrow, hold_id_hex))
        if row is None or row.state not in expected:
            return None
        moved = replace(row, state=new, **{k: v for k, v in fields.items() if v is not None})
        self.rows[(escrow, hold_id_hex)] = moved
        return moved

    def cas(self) -> list[Any]:
        return [args for name, args in self.calls if name == "cas"]


class Chain:
    """Holds by id, and what `release` answers."""

    def __init__(self) -> None:
        self.holds: dict[bytes, escrow_v3.Hold] = {}
        self.reads = 0
        self.releases: list[bytes] = []
        self.release_answer: Any = "success"
        self.auth: escrow_v3.V3Authorization | None = None

    def read_hold(self, contract: str, hold_id: bytes) -> escrow_v3.Hold | None:
        self.reads += 1
        return self.holds.get(hold_id)

    async def release(self, contract: str, hold_id: bytes) -> dict[str, Any]:
        self.releases.append(hold_id)
        answer = self.release_answer
        if isinstance(answer, Exception):
            raise answer
        if answer == "success":
            self.holds[hold_id] = replace(self.holds[hold_id], state="released")
            return {"hash": "aa" * 32, "status": "SUCCESS", "result": self.holds[hold_id].amount}
        return {"hash": "bb" * 32, "status": answer, "result": None}

    def read_authorization(self, contract: str, auth_id: bytes) -> escrow_v3.V3Authorization | None:
        self.reads += 1
        return self.auth

    def holds_of(self, contract: str, auth_id: bytes) -> list[bytes]:
        return list(self.holds)


def chain_hold(index: int, *, state: str = "held", release_after: int = int(NOW) - 100) -> escrow_v3.Hold:
    return escrow_v3.Hold(
        escrow=XLM,
        hold_id=escrow_v3.hold_id_for(AUTH, index),
        auth_id=AUTH,
        job_id=b"\x01" * 16,
        index=index,
        agent_id=f"agt_{index}",
        owner=OWNER,
        payer=PAYER,
        amount=120_000,
        release_after=release_after,
        settled_at=release_after - 86_400,
        state=state,  # type: ignore[arg-type]
        refunded=0,
    )


def row_for(hold: escrow_v3.Hold, **overrides: Any) -> HoldRow:
    base: dict[str, Any] = {
        "escrow": hold.escrow,
        "hold_id_hex": hold.hold_id.hex(),
        "auth_id_hex": AUTH.hex(),
        "job_id_hex": hold.job_id.hex(),
        "task_id": "task",
        "step_index": hold.index,
        "hold_index": hold.index,
        "agent_id": hold.agent_id,
        "owner": OWNER,
        "payer": PAYER,
        "amount_stroops": hold.amount,
        "release_after": hold.release_after,
        "release_after_estimated": False,
        "state": hold.state,
        "settle_tx": "cc" * 32,
        "updated_at": NOW - 86_400,
    }
    base.update(overrides)
    return HoldRow(**base)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    release_sweeper._reset_for_tests()
    clock = Clock(NOW)
    monkeypatch.setattr(release_sweeper, "clock", clock)
    tracker = activity.ActivityTracker(clock=clock)
    monkeypatch.setattr(activity, "tracker", tracker)
    chain = Chain()
    store = Store()
    monkeypatch.setattr(escrow_v3, "read_hold", chain.read_hold)
    monkeypatch.setattr(escrow_v3, "release", chain.release)
    monkeypatch.setattr(escrow_v3, "read_authorization", chain.read_authorization)
    monkeypatch.setattr(escrow_v3, "holds_of", chain.holds_of)
    monkeypatch.setattr(release_sweeper, "get_dispute_store", lambda: store)
    monkeypatch.setattr(settings, "escrow_v3_contract", XLM)
    monkeypatch.setattr(settings, "release_sweeper_enabled", True)
    monkeypatch.setattr(settings, "release_sweep_grace_seconds", 15.0)
    yield clock, chain, store, tracker
    release_sweeper._reset_for_tests()


def idle(clock: Clock, tracker: activity.ActivityTracker) -> None:
    tracker._last = clock.now - settings.keep_warm_idle_pause_seconds - 1


def with_holds(chain: Chain, store: Store, *holds: escrow_v3.Hold) -> list[HoldRow]:
    rows = [row_for(h) for h in holds]
    for h, r in zip(holds, rows, strict=True):
        chain.holds[h.hold_id] = h
        store.rows[(r.escrow, r.hold_id_hex)] = r
    return rows


def test_idle_sweeper_touches_no_store(world) -> None:
    clock, chain, store, tracker = world

    async def run() -> None:
        assert await release_sweeper.start() is True
        store.calls.clear()  # the one boot read
        idle(clock, tracker)
        clock.now += 7_200
        await asyncio.sleep(0.01)
        assert await release_sweeper.run_due() == 0
        await release_sweeper.stop()

    asyncio.run(run())
    assert store.calls == []
    assert chain.reads == 0


def test_idle_with_due_holds_releases_on_chain_and_writes_only_on_the_next_request(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0), chain_hold(1), chain_hold(2))

    async def run() -> None:
        await release_sweeper.start()
        await asyncio.sleep(0.01)  # the boot read
        store.calls.clear()
        idle(clock, tracker)
        release_sweeper.schedule(rows)  # wakes the running loop
        await asyncio.sleep(0.05)
        assert len(chain.releases) == 3
        assert store.calls == []
        assert release_sweeper.snapshot()["held_writes"] == 3
        tracker.note()  # one meaningful request: the listener wakes the loop
        await asyncio.sleep(0.05)
        await release_sweeper.stop()

    asyncio.run(run())
    assert [args[2] for args in store.cas()] == ["released"] * 3
    assert release_sweeper.snapshot()["held_writes"] == 0


def test_stop_while_idle_writes_nothing(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))

    async def run() -> None:
        idle(clock, tracker)
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()
        await release_sweeper.stop()

    asyncio.run(run())
    assert len(chain.releases) == 1 and store.calls == []


def test_the_loop_sleeps_until_the_soonest_hold_is_due(world) -> None:
    clock, chain, store, tracker = world
    hold = chain_hold(0, release_after=int(NOW) - 15 + 1)  # due one second from now
    rows = with_holds(chain, store, hold)

    async def run() -> None:
        await release_sweeper.start()
        await asyncio.sleep(0.01)
        release_sweeper.schedule(rows)
        await asyncio.sleep(0.05)
        assert chain.releases == []  # waiting on the timeout, not polling
        clock.now += 1
        await asyncio.sleep(1.1)  # the real wait_for timeout fires
        await release_sweeper.stop()

    asyncio.run(run())
    assert chain.releases == [hold.hold_id]


def test_the_activity_listener_wakes_the_loop_only_for_held_work(world) -> None:
    clock, chain, store, tracker = world
    release_sweeper._state.boot_pending = False
    release_sweeper._state.wake.clear()
    release_sweeper._on_request()
    assert not release_sweeper._state.wake.is_set()
    release_sweeper._state.held_writes.append(("x", lambda: asyncio.sleep(0)))
    activity.add_listener(release_sweeper._on_request)
    tracker.note()
    assert release_sweeper._state.wake.is_set()


def test_boot_reads_store_once(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0, release_after=int(NOW) + 3_600))
    store.rows[(XLM, "ff" * 32)] = replace(rows[0], hold_id_hex="ff" * 32, state="disputed")

    async def run() -> None:
        await release_sweeper.start()
        await asyncio.sleep(0.01)
        snap = release_sweeper.snapshot()
        await release_sweeper.stop()
        assert snap["pending"] == 1 and snap["running"] is True
        assert snap["next_due_at"] == NOW + 3_600 + 15

    asyncio.run(run())
    assert [name for name, _ in store.calls] == ["open_holds"]


def test_a_failed_boot_read_is_retried_on_the_next_request_not_on_a_timer(world) -> None:
    clock, chain, store, tracker = world
    store.fail = True

    async def run() -> None:
        await release_sweeper.start()
        await asyncio.sleep(0.01)  # the loop's first step: the boot read, which fails
        idle(clock, tracker)
        clock.now += 7_200
        await asyncio.sleep(0.01)
        assert [n for n, _ in store.calls] == ["open_holds"]
        store.fail = False
        tracker.note()
        await asyncio.sleep(0.01)
        await release_sweeper.stop()

    asyncio.run(run())
    assert [n for n, _ in store.calls] == ["open_holds", "open_holds"]


def test_start_is_off_without_a_v3_escrow_or_with_the_kill_switch(world, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> tuple[bool, bool]:
        monkeypatch.setattr(settings, "release_sweeper_enabled", False)
        off = await release_sweeper.start()
        monkeypatch.setattr(settings, "release_sweeper_enabled", True)
        monkeypatch.setattr(settings, "escrow_v3_contract", "")
        unset = await release_sweeper.start()
        return off, unset

    assert asyncio.run(run()) == (False, False)
    assert world[2].calls == []


def test_due_hold_released_and_cas_written_once(world) -> None:
    clock, chain, store, tracker = world
    hold = chain_hold(0)
    rows = with_holds(chain, store, hold)

    async def run() -> None:
        release_sweeper.schedule(rows)
        release_sweeper.schedule(rows)  # the settle and the boot read: one release
        assert await release_sweeper.run_due() == 1

    asyncio.run(run())
    assert chain.releases == [hold.hold_id]
    (cas,) = store.cas()
    assert cas == (hold.hold_id.hex(), ("held",), "released", {"release_tx": "aa" * 32})
    assert release_sweeper.snapshot()["last_release_tx"] == "aa" * 32


def test_nothing_is_released_before_the_grace(world) -> None:
    clock, chain, store, tracker = world
    hold = chain_hold(0, release_after=int(NOW))
    rows = with_holds(chain, store, hold)

    async def run() -> int:
        release_sweeper.schedule(rows)
        clock.now = NOW + 14
        return await release_sweeper.run_due()

    assert asyncio.run(run()) == 0
    assert chain.releases == []


def test_window_open_reschedules_from_chain(world) -> None:
    clock, chain, store, tracker = world
    hold = chain_hold(0, release_after=int(NOW) + 600)
    chain.holds[hold.hold_id] = hold
    estimated = row_for(hold, release_after=int(NOW) - 100, release_after_estimated=True)
    store.rows[(XLM, estimated.hold_id_hex)] = estimated

    async def run() -> None:
        release_sweeper.schedule([estimated])
        assert await release_sweeper.run_due() == 1

    asyncio.run(run())
    assert chain.releases == []
    (cas,) = store.cas()
    assert cas[2] == "held" and cas[3] == {"release_after": int(NOW) + 600, "release_after_estimated": False}
    assert release_sweeper.snapshot()["next_due_at"] == NOW + 615


def test_released_by_others_is_recorded_without_submit(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    chain.holds[chain_hold(0).hold_id] = chain_hold(0, state="released")

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    assert chain.releases == []
    assert [c[2] for c in store.cas()] == ["released"]


def test_disputed_hold_is_adopted(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    chain.holds[chain_hold(0).hold_id] = chain_hold(0, state="disputed")
    adopted: list[escrow_v3.Hold] = []

    async def adopt(hold: escrow_v3.Hold) -> None:
        adopted.append(hold)

    release_sweeper.on_disputed = adopt

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    assert chain.releases == []
    assert [h.state for h in adopted] == ["disputed"]
    assert release_sweeper.snapshot()["pending"] == 0


def test_resolved_hold_is_reconciled(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    chain.holds[chain_hold(0).hold_id] = replace(chain_hold(0, state="resolved"), refunded=120_000)
    seen: list[escrow_v3.Hold] = []

    async def reconcile(hold: escrow_v3.Hold) -> None:
        seen.append(hold)

    release_sweeper.on_resolved_seen = reconcile

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    assert [h.refunded for h in seen] == [120_000]


def test_release_code_13_on_held_hold_is_transfer_failed(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    # A SAC trustline failure surfaces as #13, BadState's number: the hold says Held.
    chain.release_answer = sc.ContractError("prepare failed: HostError: Error(Contract, #13)", 13)

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    (cas,) = store.cas()
    assert cas[2] == "held" and cas[3] == {"release_attempts": 1, "last_error": "transfer_failed"}
    assert release_sweeper.snapshot()["next_due_at"] == NOW + 60


def test_a_lost_release_that_landed_is_recorded_from_the_chain(world) -> None:
    clock, chain, store, tracker = world
    hold = chain_hold(0)
    rows = with_holds(chain, store, hold)

    async def lost(contract: str, hold_id: bytes) -> dict[str, Any]:
        chain.holds[hold_id] = replace(chain.holds[hold_id], state="released")
        raise sc.InFlightError("poll failed", "dd" * 32)

    escrow_v3.release = lost  # type: ignore[assignment]

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    assert [(c[2], c[3]) for c in store.cas()] == [("released", {})]


def test_retry_backoff_then_gives_up(world, caplog: pytest.LogCaptureFixture) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    chain.release_answer = "FAILED"

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()
        for delay in release_sweeper.RELEASE_BACKOFF_SECONDS:
            clock.now += delay
            tracker.note()  # the API is in use, so each attempt is written at once
            assert await release_sweeper.run_due() == 1

    with caplog.at_level(logging.ERROR, logger="app.services.release_sweeper"):
        asyncio.run(run())
    assert len(chain.releases) == 6
    assert [c[3]["release_attempts"] for c in store.cas()] == [1, 2, 3, 4, 5, 6]
    assert release_sweeper.snapshot()["pending"] == 0
    assert any("left to the github job" in r.message for r in caplog.records)


def test_two_instances_double_release_is_harmless(world) -> None:
    clock, chain, store, tracker = world
    hold = chain_hold(0)
    rows = with_holds(chain, store, hold)

    async def other_instance_won(contract: str, hold_id: bytes) -> dict[str, Any]:
        chain.holds[hold_id] = replace(chain.holds[hold_id], state="released")
        raise sc.ContractError("prepare failed: HostError: Error(Contract, #13)", 13)

    escrow_v3.release = other_instance_won  # type: ignore[assignment]

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    assert [c[2] for c in store.cas()] == ["released"]
    assert store.rows[(XLM, hold.hold_id.hex())].state == "released"


def test_not_found_backs_off(world) -> None:
    clock, chain, store, tracker = world
    row = row_for(chain_hold(0))

    async def run() -> None:
        release_sweeper.schedule([row])
        await release_sweeper.run_due()

    asyncio.run(run())
    assert store.cas()[0][3] == {"release_attempts": 1, "last_error": "not_found"}


def test_disputed_over_48h_is_counted_and_warned_once(world, caplog: pytest.LogCaptureFixture) -> None:
    clock, chain, store, tracker = world
    old = row_for(chain_hold(0, state="disputed"), updated_at=NOW - 49 * 3_600)
    young = row_for(chain_hold(1, state="disputed"), updated_at=NOW - 3_600)
    release_sweeper.schedule([old, young])

    with caplog.at_level(logging.WARNING, logger="app.services.release_sweeper"):
        assert release_sweeper.snapshot()["disputed_over_48h"] == 1
        assert release_sweeper.snapshot()["disputed_over_48h"] == 1
    assert sum("over 48 h" in r.message for r in caplog.records) == 1
    release_sweeper.note_moved(XLM, old.hold_id_hex)
    assert release_sweeper.snapshot()["disputed_over_48h"] == 0
    release_sweeper.note_disputed(XLM, "ee" * 32, since=NOW - 50 * 3_600)
    assert release_sweeper.snapshot()["disputed_over_48h"] == 1


def test_check_settle_later_records_the_holds_once_settled(world) -> None:
    clock, chain, store, tracker = world
    holds = [chain_hold(0, release_after=int(NOW) + 86_400), chain_hold(1, release_after=int(NOW) + 86_400)]
    for h in holds:
        chain.holds[h.hold_id] = h
    got: list[list[escrow_v3.Hold]] = []

    async def on_settled(found: list[escrow_v3.Hold]) -> None:
        got.append(found)

    authorization = escrow_v3.V3Authorization(
        payer=PAYER, label="pln_0a1b2c3d", max_amount=1, spent=0, expires_at=0, revoked=False, settled=False, holds=0
    )
    chain.auth = authorization

    async def run() -> None:
        release_sweeper.check_settle_later(XLM, AUTH.hex(), "task", on_settled)
        clock.now += 60
        await release_sweeper.run_due()
        assert got == []
        chain.auth = replace(authorization, settled=True, holds=2)
        clock.now += 240
        await release_sweeper.run_due()

    asyncio.run(run())
    assert [[h.index for h in found] for found in got] == [[0, 1]]
    assert release_sweeper.snapshot()["pending"] == 2


def test_check_settle_later_gives_up_quietly_when_nothing_landed(world) -> None:
    clock, chain, store, tracker = world
    got: list[Any] = []

    async def on_settled(found: list[escrow_v3.Hold]) -> None:
        got.append(found)

    async def run() -> None:
        release_sweeper.check_settle_later(XLM, AUTH.hex(), "task", on_settled, after=(60, 300))
        for step in (60, 240, 10_000):
            clock.now += step
            await release_sweeper.run_due()

    asyncio.run(run())
    assert got == [] and chain.reads == 2
    assert release_sweeper._state.heap == []


def test_retry_later_succeeds_on_the_third_try(world) -> None:
    clock, chain, store, tracker = world
    tries: list[float] = []
    gave_up: list[bool] = []

    async def attempt() -> bool:
        tries.append(clock.now)
        return len(tries) == 3

    async def give_up() -> None:
        gave_up.append(True)

    async def run() -> None:
        release_sweeper.retry_later("settle task", attempt, give_up)
        for step in (60, 240, 1_500, 10_000):
            clock.now += step
            await release_sweeper.run_due()

    asyncio.run(run())
    assert tries == [NOW + 60, NOW + 300, NOW + 1_800]
    assert gave_up == []


def test_retry_later_gives_up_after_the_last_delay(world) -> None:
    clock, chain, store, tracker = world
    gave_up: list[bool] = []

    async def attempt() -> bool:
        raise sc.NotSubmittedError("channel busy")

    async def give_up() -> None:
        gave_up.append(True)

    async def run() -> None:
        release_sweeper.retry_later("settle task", attempt, give_up)
        for step in (60, 240, 1_500):
            clock.now += step
            await release_sweeper.run_due()

    asyncio.run(run())
    assert gave_up == [True]


def test_a_store_outage_keeps_the_write_for_the_next_request(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    store.fail = True

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()
        assert release_sweeper.snapshot()["held_writes"] == 1
        store.fail = False
        await release_sweeper._flush()

    asyncio.run(run())
    assert release_sweeper.snapshot()["held_writes"] == 0
    assert store.rows[(XLM, rows[0].hold_id_hex)].state == "released"


def test_a_settled_authorization_with_an_unreadable_hold_is_retried_not_half_recorded(world) -> None:
    clock, chain, store, tracker = world
    holds = [chain_hold(0, release_after=int(NOW) + 86_400), chain_hold(1, release_after=int(NOW) + 86_400)]
    for h in holds:
        chain.holds[h.hold_id] = h
    got: list[list[escrow_v3.Hold]] = []

    async def on_settled(found: list[escrow_v3.Hold]) -> None:
        got.append(found)

    chain.auth = escrow_v3.V3Authorization(
        payer=PAYER, label="pln_0a1b2c3d", max_amount=1, spent=0, expires_at=0, revoked=False, settled=True, holds=2
    )
    real_read = chain.read_hold
    flaky = {"left": 1}

    def read_hold(contract: str, hold_id: bytes) -> escrow_v3.Hold | None:
        if hold_id == holds[1].hold_id and flaky["left"]:
            flaky["left"] -= 1
            raise RuntimeError("rpc blip")
        return real_read(contract, hold_id)

    escrow_v3.read_hold = read_hold  # type: ignore[assignment]

    async def run() -> None:
        tracker.note()
        release_sweeper.check_settle_later(XLM, AUTH.hex(), "task", on_settled)
        clock.now += 60
        await release_sweeper.run_due()
        assert got == []
        clock.now += 240
        await release_sweeper.run_due()

    asyncio.run(run())
    assert [[h.index for h in found] for found in got] == [[0, 1]]


def test_a_write_that_keeps_failing_is_dropped_so_later_ones_go_out(world) -> None:
    clock, chain, store, tracker = world
    wrote: list[str] = []

    async def broken() -> None:
        raise ValueError("not a store error")

    async def fine() -> None:
        wrote.append("fine")

    async def run() -> None:
        idle(clock, tracker)
        await release_sweeper.write_when_active("broken", broken)
        await release_sweeper.write_when_active("fine", fine)
        tracker.note()
        for _ in range(release_sweeper.MAX_WRITE_FAILURES):
            await release_sweeper._flush()

    asyncio.run(run())
    assert wrote == ["fine"]
    assert release_sweeper.snapshot()["held_writes"] == 0


def test_a_disputed_hold_without_an_adopter_leaves_the_row_alone(world) -> None:
    clock, chain, store, tracker = world
    rows = with_holds(chain, store, chain_hold(0))
    chain.holds[chain_hold(0).hold_id] = chain_hold(0, state="disputed")

    async def run() -> None:
        release_sweeper.schedule(rows)
        await release_sweeper.run_due()

    asyncio.run(run())
    assert store.cas() == []
    assert release_sweeper._state.disputed
