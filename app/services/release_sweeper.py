"""The escrow v3 release sweeper: pays each hold to its owner once its window closes (S2-30, ADR 0020).

A v3 settle holds every paid step's payout for the dispute window. `release` is
permissionless, so anyone may pay a due hold out; this process does it for the
holds it settled, at `release_after` plus a grace for clock skew, and an hourly
GitHub Actions job (scripts/release_sweep.py) backs it up for whenever this
instance is asleep (Render free stops an idle instance after 15 minutes).

Event-driven, never a poll. The heap holds each pending hold's due time, and
the loop sleeps until the soonest — forever when the heap is empty. Postgres is
read ONCE, at boot (`store.open_holds`, on a partial index).

Outcomes come from the chain, never from an error number (D-4, the SC #10
ruling: the SAC's #11 and #13 collide with WindowClosed and BadState). A due
hold is read first; after any release that did not come back SUCCESS it is
read again, and what it says is what is recorded.

Nothing here wakes the database on a timer (OD-E20). Releases go on chain at
the due time even while the API is idle; every database write they cause — the
`escrow_holds` compare-and-set, the attempt count, a dispute found on chain —
waits in memory while `activity.idle()` and goes out on the next meaningful
request (an `activity` listener wakes the loop) or the next boot. Not on a
timer, and not in `stop()` while idle. A write lost to a crash costs only the
release hash: the boot read re-reads the open rows and the chain answers.

Two more jobs share the heap: an unconfirmed v3 settle is reconciled from
`authorization(auth).settled` (`check_settle_later`), and a v3 settle refused
for `ChannelBusyError` is retried at +60 s, +5 min and +30 min before its
custody is returned (`retry_later`, OD-S22-3).

Disputed holds wait for the arbiter and are never retried. The sweeper counts
those disputed for more than 48 hours (`disputed_over_48h` on `/readiness`, one
WARNING line as each crosses, OD-E16), from memory, with no timer.

Single event loop; every function here runs on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from ..config import settings
from ..stellar import client as sc
from . import activity, escrow_v3
from .dispute_store import HoldRow, get_dispute_store

logger = logging.getLogger(__name__)

# Retries of a hold that is due and still Held after a release: +60 s, +5 min,
# +30 min, +2 h, +6 h, then the hourly GitHub job is the one left trying.
RELEASE_BACKOFF_SECONDS: tuple[float, ...] = (60.0, 300.0, 1_800.0, 7_200.0, 21_600.0)
# The default delays of `check_settle_later` and `retry_later`.
SETTLE_RECHECK_SECONDS: tuple[float, ...] = (60.0, 300.0, 1_800.0)
# Due entries handled per wake, so one wake after a long sleep cannot hold the
# loop through dozens of submits before it looks at anything else.
MAX_DUE_PER_ROUND = 8
# OD-D3: the arbiter answers within 72 h; at 48 h a disputed hold is counted.
DISPUTED_ALERT_SECONDS = 48 * 3_600.0
# Failures of one held write, across requests, before it is dropped.
MAX_WRITE_FAILURES = 5
# How long `stop()` may spend writing what is held, when the API is active.
STOP_FLUSH_TIMEOUT_SECONDS = 10.0

# The wall clock, in epoch seconds like the ledger's `release_after`. A test
# replaces it.
clock: Callable[[], float] = time.time

# Set by the app at boot (app/main.py): what to do with a hold the chain shows
# disputed or resolved that this process has not recorded yet. Each writes the
# database, so each is run as held work (see `write_when_active`).
on_disputed: Callable[[escrow_v3.Hold], Awaitable[object]] | None = None
on_resolved_seen: Callable[[escrow_v3.Hold], Awaitable[object]] | None = None

EntryKind = Literal["release", "settle_check", "retry"]


@dataclass
class _Entry:
    kind: EntryKind
    key: tuple[str, str] = ("", "")  # (escrow, hold_id_hex) for a release
    release_after: int = 0
    attempt: int = 0
    # settle_check
    auth_id_hex: str = ""
    task_id: str = ""
    on_settled: Callable[[list[escrow_v3.Hold]], Awaitable[None]] | None = None
    # retry
    name: str = ""
    run: Callable[[], Awaitable[bool]] | None = None
    give_up: Callable[[], Awaitable[None]] | None = None
    delays: tuple[float, ...] = ()


@dataclass
class _State:
    heap: list[tuple[float, int, _Entry]] = field(default_factory=list)
    counter: itertools.count[int] = field(default_factory=itertools.count)
    # The holds with a release entry on the heap, so a hold scheduled by its
    # settle and again by the boot read is released once.
    scheduled: set[tuple[str, str]] = field(default_factory=set)
    # Disputed holds and since when (epoch seconds), for the 48 h count.
    disputed: dict[tuple[str, str], float] = field(default_factory=dict)
    warned_48h: set[tuple[str, str]] = field(default_factory=set)
    # Database writes held while the API is idle, in the order they were made.
    held_writes: list[tuple[str, Callable[[], Awaitable[object]]]] = field(default_factory=list)
    write_failures: int = 0  # of the write at the head of `held_writes`
    boot_pending: bool = True
    last_release_tx: str | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)


_state = _State()
_task: asyncio.Task[None] | None = None


def _push(due: float, entry: _Entry) -> None:
    heapq.heappush(_state.heap, (due, next(_state.counter), entry))
    _state.wake.set()


def _grace() -> float:
    return float(settings.release_sweep_grace_seconds)


def _watched_escrows() -> tuple[str, ...]:
    return tuple(c.strip() for c in (settings.escrow_v3_contract, settings.escrow_v3_usdc_contract) if c.strip())


# ── what the rest of the app calls ─────────────────────────────────────


def schedule(rows: Iterable[HoldRow]) -> None:
    """Take holds into the sweeper: a `held` one is released when due, a `disputed` one is counted."""
    for row in rows:
        key = (row.escrow, row.hold_id_hex)
        if row.state == "held":
            _schedule_release(key, row.release_after)
        elif row.state == "disputed":
            _state.disputed.setdefault(key, row.updated_at)


def _schedule_release(key: tuple[str, str], release_after: int, *, attempt: int = 0) -> None:
    if key in _state.scheduled:
        return
    _state.scheduled.add(key)
    _push(release_after + _grace(), _Entry("release", key=key, release_after=release_after, attempt=attempt))


def note_disputed(escrow: str, hold_id_hex: str, since: float | None = None) -> None:
    """A hold this process saw disputed (the submit hook): counted for the 48 h alert."""
    _state.disputed.setdefault((escrow, hold_id_hex), clock() if since is None else since)


def note_moved(escrow: str, hold_id_hex: str) -> None:
    """A hold that left `disputed` (resolved by the arbiter): no longer counted."""
    _state.disputed.pop((escrow, hold_id_hex), None)
    _state.warned_48h.discard((escrow, hold_id_hex))


def check_settle_later(
    contract: str,
    auth_id_hex: str,
    task_id: str,
    on_settled: Callable[[list[escrow_v3.Hold]], Awaitable[None]],
    after: tuple[float, ...] = SETTLE_RECHECK_SECONDS,
) -> None:
    """Reconcile an unconfirmed v3 settle from the chain at each of `after` seconds from now.

    When `authorization(auth).settled` reads true, the settle's holds are read
    (`holds_of`, then `hold` each), scheduled for release at once, and handed to
    `on_settled` — which records them — as held work. Revoked, or still not
    settled after the last delay, is logged and dropped.
    """
    if not after:
        return
    entry = _Entry(
        "settle_check",
        key=(contract, ""),
        auth_id_hex=auth_id_hex,
        task_id=task_id,
        on_settled=on_settled,
        delays=after,
    )
    _push(clock() + after[0], entry)


def retry_later(
    name: str,
    attempt: Callable[[], Awaitable[bool]],
    give_up: Callable[[], Awaitable[None]],
    after: tuple[float, ...] = SETTLE_RECHECK_SECONDS,
) -> None:
    """Call `attempt` at each of `after` seconds from now until it answers True; else `give_up` (OD-S22-3)."""
    if not after:
        raise ValueError("retry_later needs at least one delay")
    _push(clock() + after[0], _Entry("retry", name=name, run=attempt, give_up=give_up, delays=after))


async def write_when_active(what: str, write: Callable[[], Awaitable[object]]) -> None:
    """Run a database write now, or hold it until the API is next used (OD-E20)."""
    _state.held_writes.append((what, write))
    if not activity.idle():
        await _flush()


# ── the loop ───────────────────────────────────────────────────────────


def _on_request() -> None:
    """The activity listener: wake the loop when held work is waiting for a request."""
    if _state.held_writes or _state.boot_pending:
        _state.wake.set()


async def _flush() -> None:
    """Write what is held, in order. A store failure keeps the rest for the next request."""
    while _state.held_writes:
        what, write = _state.held_writes[0]
        try:
            await write()
        except Exception as e:
            _state.write_failures += 1
            if _state.write_failures < MAX_WRITE_FAILURES:
                logger.warning("release sweeper: could not write %s (%s); held for the next request", what, e)
                return
            # One write that never succeeds must not hold every later one
            # back forever; the chain keeps the truth, and a boot re-reads it.
            logger.error("release sweeper: dropped %s after %d failures (%s)", what, _state.write_failures, e)
        _state.write_failures = 0
        _state.held_writes.pop(0)


async def _boot() -> None:
    """The one database read: every hold still held or disputed. Retried on the next request if it fails."""
    try:
        rows = await get_dispute_store().open_holds()
    except Exception as e:
        logger.warning("release sweeper: boot read failed (%s); retried on the next api request", e)
        return
    _state.boot_pending = False
    schedule(rows)
    logger.info("release sweeper: %d hold(s) to release, %d disputed", len(_state.scheduled), len(_state.disputed))


async def run_due(now: float | None = None) -> int:
    """Handle the due entries (at most MAX_DUE_PER_ROUND); how many were handled."""
    now = clock() if now is None else now
    handled = 0
    while _state.heap and _state.heap[0][0] <= now and handled < MAX_DUE_PER_ROUND:
        _, _, entry = heapq.heappop(_state.heap)
        handled += 1
        try:
            if entry.kind == "release":
                _state.scheduled.discard(entry.key)
                await _release(entry)
            elif entry.kind == "settle_check":
                await _check_settle(entry)
            else:
                await _retry(entry)
        except Exception:
            logger.exception("release sweeper: a %s entry failed unexpectedly", entry.kind)
    _check_disputed_age(now)
    return handled


async def _loop() -> None:
    while True:
        _state.wake.clear()
        if not activity.idle():
            if _state.boot_pending:
                await _boot()
            await _flush()
        if _state.heap and _state.heap[0][0] <= clock():
            await run_due()
            continue
        timeout = None if not _state.heap else max(0.0, _state.heap[0][0] - clock())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_state.wake.wait(), timeout=timeout)


async def start() -> bool:
    """Start the sweeper; whether it runs. Off with RELEASE_SWEEPER_ENABLED false or no v3 escrow set."""
    global _task
    if _task is not None and not _task.done():
        return True
    if not settings.release_sweeper_enabled:
        logger.info("release sweeper: off (RELEASE_SWEEPER_ENABLED is false); the github job still releases")
        return False
    if not _watched_escrows():
        logger.info("release sweeper: off (no ESCROW_V3_CONTRACT)")
        return False
    _state.wake = asyncio.Event()
    activity.add_listener(_on_request)
    # The one boot read is the loop's first step, not the lifespan's: a boot
    # counts as activity, and the app answers requests while it reads.
    _task = asyncio.get_running_loop().create_task(_loop(), name="release-sweeper")
    logger.info("release sweeper: on for %s", ", ".join(_watched_escrows()))
    return True


async def stop() -> None:
    """Stop the loop. Held writes go out only if the API is active (never while idle, OD-E20)."""
    global _task
    activity.remove_listener(_on_request)
    task, _task = _task, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    if _state.held_writes and not activity.idle():
        try:
            await asyncio.wait_for(_flush(), timeout=STOP_FLUSH_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning("release sweeper: shutdown write failed (%s); the next boot re-reads the chain", e)
    if _state.held_writes:
        logger.info(
            "release sweeper: %d held write(s) dropped at shutdown; the next boot reconciles them from the chain",
            len(_state.held_writes),
        )


def running() -> bool:
    return _task is not None and not _task.done()


# ── one release ────────────────────────────────────────────────────────


async def _read(escrow: str, hold_id_hex: str) -> escrow_v3.Hold | None:
    return await asyncio.to_thread(escrow_v3.read_hold, escrow, bytes.fromhex(hold_id_hex))


async def _release(entry: _Entry) -> None:
    escrow, hold_id_hex = entry.key
    try:
        hold = await _read(escrow, hold_id_hex)
    except Exception as e:
        logger.warning("release sweeper: hold %s unreadable (%s)", hold_id_hex[:16], e)
        await _back_off(entry, "rpc")
        return
    if hold is None:
        await _back_off(entry, "not_found")
        return
    if hold.state != "held":
        await _record_moved(hold)
        return
    due = hold.release_after + _grace()
    if clock() < due:
        # An estimated window was early, or the chain's differs: the chain wins.
        if hold.release_after != entry.release_after:
            await _hold_write(
                hold, "held", release_after=hold.release_after, release_after_estimated=False, what="window"
            )
        _schedule_release(entry.key, hold.release_after, attempt=entry.attempt)
        return
    outcome: dict[str, Any] | None = None
    error = "transfer_failed"
    try:
        outcome = await escrow_v3.release(escrow, hold.hold_id)
    except sc.InFlightError:
        error = "in_flight"
    except sc.NotSubmittedError as e:
        error = "rpc" if not isinstance(e, sc.ContractError) else "transfer_failed"
    except Exception:
        error = "rpc"
    if outcome is not None and outcome.get("status") == "SUCCESS":
        tx = str(outcome.get("hash"))
        _state.last_release_tx = tx
        logger.info("release sweeper: released hold %s on %s · tx=%s", hold_id_hex[:16], escrow[:8], tx)
        await _hold_write(hold, "released", release_tx=tx, what="release")
        return
    # Not a SUCCESS: whatever it was, the hold's own state says what happened.
    try:
        after = await _read(escrow, hold_id_hex)
    except Exception:
        after = None
    if after is not None and after.state != "held":
        await _record_moved(after)
        return
    await _back_off(entry, error)


async def _back_off(entry: _Entry, error: str) -> None:
    escrow, hold_id_hex = entry.key
    attempts = entry.attempt + 1
    label = error  # a label of ours, never exception text and never a contract number

    async def write() -> None:
        await get_dispute_store().cas_hold_state(
            escrow, hold_id_hex, expected=("held",), new="held", release_attempts=attempts, last_error=label
        )

    await write_when_active(f"hold {hold_id_hex[:16]} attempt", write)
    if attempts > len(RELEASE_BACKOFF_SECONDS):
        logger.error(
            "release sweeper: hold %s on %s still not released after %d attempts (%s); left to the github job",
            hold_id_hex[:16],
            escrow[:8],
            attempts,
            label,
        )
        return
    logger.warning("release sweeper: hold %s not released (%s); retry %d", hold_id_hex[:16], label, attempts)
    if entry.key in _state.scheduled:
        return
    _state.scheduled.add(entry.key)
    retry = _Entry("release", key=entry.key, release_after=entry.release_after, attempt=attempts)
    _push(clock() + RELEASE_BACKOFF_SECONDS[attempts - 1], retry)


async def _record_moved(hold: escrow_v3.Hold) -> None:
    """A hold the chain shows out of `held`: record what it says."""
    key = (hold.escrow, hold.hold_id.hex())
    if hold.state == "released":
        await _hold_write(hold, "released", what="released elsewhere")
    elif hold.state == "disputed":
        _state.disputed.setdefault(key, clock())
        if on_disputed is not None:
            hook = on_disputed
            await write_when_active(f"hold {key[1][:16]} dispute", lambda: hook(hold))
        else:
            # Left `held` on purpose: the next boot schedules it, reads it
            # disputed again, and adopts it once the hook is set.
            logger.warning("release sweeper: hold %s disputed on chain; no adopter set", key[1][:16])
    else:  # resolved
        note_moved(*key)
        if on_resolved_seen is not None:
            hook_r = on_resolved_seen
            await write_when_active(f"hold {key[1][:16]} resolve", lambda: hook_r(hold))
        else:
            logger.warning("release sweeper: hold %s resolved on chain; no reconciler set", key[1][:16])


async def _hold_write(
    hold: escrow_v3.Hold,
    new: escrow_v3.HoldState,
    *,
    what: str,
    expected: tuple[escrow_v3.HoldState, ...] = ("held",),
    **fields: Any,
) -> None:
    escrow, hold_id_hex = hold.escrow, hold.hold_id.hex()

    async def write() -> None:
        await get_dispute_store().cas_hold_state(escrow, hold_id_hex, expected=expected, new=new, **fields)

    await write_when_active(f"hold {hold_id_hex[:16]} {what}", write)


# ── reconcile an unconfirmed settle, retry a refused one ──────────────


def _next(entry: _Entry) -> bool:
    """Push `entry` at its next delay; False when the delays are used up."""
    entry.attempt += 1
    if entry.attempt >= len(entry.delays):
        return False
    _push(clock() + entry.delays[entry.attempt] - entry.delays[entry.attempt - 1], entry)
    return True


async def _check_settle(entry: _Entry) -> None:
    contract = entry.key[0]
    auth_id = bytes.fromhex(entry.auth_id_hex)
    try:
        auth = await asyncio.to_thread(escrow_v3.read_authorization, contract, auth_id)
    except Exception as e:
        logger.warning("release sweeper: authorization %s unreadable (%s)", entry.auth_id_hex[:16], e)
        auth = None
    if auth is not None and auth.settled:
        # All of the settle's holds or none: a blip or a hold not yet readable
        # is a failed attempt, so `on_settled` never records a partial list.
        try:
            ids = await asyncio.to_thread(escrow_v3.holds_of, contract, auth_id)
            read = [await _read(contract, i.hex()) for i in ids]
        except Exception as e:
            logger.warning("release sweeper: holds of %s unreadable (%s)", entry.auth_id_hex[:16], e)
            read = [None]
        if any(h is None for h in read):
            if not _next(entry):
                logger.error(
                    "release sweeper: task %s settled but its holds could not be read; the next boot reconciles them",
                    entry.task_id,
                )
            return
        holds = [h for h in read if h is not None]
        for hold in holds:
            if hold.state == "held":
                _schedule_release((contract, hold.hold_id.hex()), hold.release_after)
        logger.info("release sweeper: unconfirmed settle of task %s landed with %d hold(s)", entry.task_id, len(holds))
        if entry.on_settled is not None:
            settled = entry.on_settled
            await write_when_active(f"task {entry.task_id} late settle", lambda: settled(holds))
        return
    if auth is not None and auth.revoked:
        logger.info("release sweeper: authorization %s was reclaimed; nothing settled", entry.auth_id_hex[:16])
        return
    if not _next(entry):
        logger.warning(
            "release sweeper: the settle of task %s never showed on chain after %.0f s; nothing was held",
            entry.task_id,
            entry.delays[-1],
        )


async def _retry(entry: _Entry) -> None:
    ok = False
    if entry.run is not None:
        try:
            ok = await entry.run()
        except Exception as e:
            logger.warning("release sweeper: retry %s failed (%s)", entry.name, e)
    if ok:
        return
    if _next(entry):
        return
    logger.warning("release sweeper: %s still refused after %d tries; giving up", entry.name, len(entry.delays))
    if entry.give_up is not None:
        await entry.give_up()


# ── the 48 h disputed count (OD-E16) ───────────────────────────────────


def _check_disputed_age(now: float) -> int:
    over = 0
    for key, since in _state.disputed.items():
        if now - since >= DISPUTED_ALERT_SECONDS:
            over += 1
            if key not in _state.warned_48h:
                _state.warned_48h.add(key)
                logger.warning(
                    "release sweeper: hold %s on %s disputed for over 48 h; the arbiter answers within 72 h (OD-D3)",
                    key[1][:16],
                    key[0][:8],
                )
    return over


def snapshot() -> dict[str, Any]:
    """The sweeper as `/readiness` shows it: memory only, never a database or chain read."""
    return {
        "enabled": settings.release_sweeper_enabled,
        "running": running(),
        "pending": sum(1 for _, _, e in _state.heap if e.kind == "release"),
        "next_due_at": min((d for d, _, e in _state.heap if e.kind == "release"), default=None),
        "last_release_tx": _state.last_release_tx,
        "held_writes": len(_state.held_writes),
        "disputed_over_48h": _check_disputed_age(clock()),
    }


def _reset_for_tests() -> None:
    global _state, _task, on_disputed, on_resolved_seen
    activity.remove_listener(_on_request)
    _state = _State()
    _task = None
    on_disputed = None
    on_resolved_seen = None
