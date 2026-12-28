"""The Stellar RPC getEvents ingester: our own copy of the escrow and ledger events (S2-12).

Selection needs signals that come "only from dispatch records and escrow
receipts, never from what an agent declares" (SOW §7.1), and the RPC keeps
events for about seven days (120,960 ledgers). This module copies every event
of the contracts we watch into `chain_events`, so settled jobs, disputes and
receipts outlive that window.

This part decodes. An RPC event arrives as base64 XDR; a row is plain JSON:
bytes as lowercase hex, addresses as strkeys, integers exact (i128 amounts
included: JSONB numbers and Python ints are both arbitrary precision, and
nothing here ever passes one through a float). The RPC event id is kept
verbatim as the row's identity: `UNIQUE(contract, event_id)` (R-14), because
two payouts to one agent in one settle share their contract, transaction,
topic and ledger, and only the id tells them apart.

Each row carries its contract's KIND, taken from the setting that named the
contract rather than from the event: the ledger's ("v3","disputed",agent) and
the escrow's share their topics (R-15), and a contract id that is later
rotated keeps the kind its rows were stored under.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from stellar_sdk import Address, scval
from stellar_sdk.exceptions import SorobanRpcErrorResponse
from stellar_sdk.soroban_rpc import EventFilter, EventFilterType, EventInfo, GetHealthResponse

from ..config import settings
from ..stellar import client as sc
from . import activity, agent_metrics, reputation_svc
from .agent_metrics import MetricsStore, StoredCursor

logger = logging.getLogger(__name__)

ContractKind = Literal["escrow_v2", "ledger_v2", "escrow_v3", "escrow_v3_usdc", "ledger_v3"]

# Setting → kind, in the order a contract id set twice keeps its first kind
# (the settings refuse that at boot; this is the backstop for a patched one).
_WATCHED_SETTINGS: tuple[tuple[str, ContractKind], ...] = (
    ("stellar_payment_escrow", "escrow_v2"),
    ("stellar_reputation_ledger", "ledger_v2"),
    ("escrow_v3_contract", "escrow_v3"),
    ("escrow_v3_usdc_contract", "escrow_v3_usdc"),
    ("reputation_ledger_v3", "ledger_v3"),
)

# The events that name an agent, per kind: where in the topic its id sits and
# which event names carry one. v2 topics are (name, subject); v3 topics are
# ("v3", name, subject). An `authd` subject is a plan's label, not an agent.
_AGENT_EVENTS: dict[ContractKind, tuple[int, frozenset[str]]] = {
    "escrow_v2": (1, frozenset({"charged"})),
    "ledger_v2": (1, frozenset({"rated"})),
    "escrow_v3": (2, frozenset({"held", "disputed", "resolved", "released"})),
    "escrow_v3_usdc": (2, frozenset({"held", "disputed", "resolved", "released"})),
    "ledger_v3": (2, frozenset({"rated", "disputed"})),
}

# Postgres refuses U+0000 in TEXT and JSONB. One such string from a stranger
# (`authorize` is permissionless) would fail every insert of its page, so it
# is replaced rather than stored or skipped.
_NUL = "\x00"
_REPLACEMENT = "�"


@dataclass(frozen=True)
class Watched:
    """One contract the ingester follows, and the kind its rows are stored under."""

    contract: str
    kind: ContractKind


@dataclass(frozen=True)
class ChainEventRow:
    """One decoded event, as `chain_events` stores it."""

    contract: str
    kind: ContractKind
    event_id: str
    ledger: int
    tx_hash: str
    topic: tuple[str, ...]
    data: Any
    at: float  # the ledger's close time, epoch seconds
    agent_id: str | None

    @property
    def name(self) -> str:
        """The event's name: the first topic of a v2 event, the second of a v3 one."""
        if len(self.topic) > 1 and self.topic[0] == "v3":
            return self.topic[1]
        return self.topic[0] if self.topic else ""


def watched_contracts() -> tuple[Watched, ...]:
    """Every configured contract, once each, in setting order; unset ids are skipped.

    v2 is today's STELLAR_PAYMENT_ESCROW and STELLAR_REPUTATION_LEDGER; the v3
    ids join when S2-21 and S2-32 set them, each with its own cursor.
    """
    seen: set[str] = set()
    watched: list[Watched] = []
    for name, kind in _WATCHED_SETTINGS:
        contract = str(getattr(settings, name, "") or "").strip()
        if contract and contract not in seen:
            seen.add(contract)
            watched.append(Watched(contract, kind))
    return tuple(watched)


# (contract, reason) pairs already warned about: an event that cannot be
# decoded is said once per contract and reason, not once per page re-read.
_warned: set[tuple[str, str]] = set()


def reset() -> None:
    """Forget the process's ingester and what it has warned about (tests)."""
    global _ingester, _task
    _warned.clear()
    _ingester = None
    _task = None


def _warn_once(contract: str, reason: str, detail: str) -> None:
    if (contract, reason) in _warned:
        logger.debug("chain ingest: %s skipped again (%s): %s", contract, reason, detail)
        return
    _warned.add((contract, reason))
    logger.warning("chain ingest: skipped an event of %s (%s): %s — said once per contract", contract, reason, detail)


def decode_event(watched: Watched, event: EventInfo) -> ChainEventRow | None:
    """The row for `event`, or None (warned once per contract and reason) when it cannot be one.

    Skipped: an event of another contract than the one watched, a transaction
    hash that is not 32 bytes of hex (`settlement_svc._tx_hash`'s rule), XDR
    that does not decode, and a topic that is not all text.
    """
    if event.contract_id != watched.contract:
        _warn_once(watched.contract, "contract", f"event {event.id} came from {event.contract_id}")
        return None
    tx_hash = _hex32(event.transaction_hash)
    if tx_hash is None:
        _warn_once(watched.contract, "tx_hash", f"event {event.id} has no transaction hash")
        return None
    try:
        topic = tuple(_jsonable(scval.to_native(t)) for t in event.topic)
        data = _jsonable(scval.to_native(event.value))
    except Exception as e:  # malformed XDR raises from deep inside the SDK, as several types
        _warn_once(watched.contract, "xdr", f"event {event.id}: {type(e).__name__}")
        return None
    if not topic or not all(isinstance(t, str) for t in topic):
        _warn_once(watched.contract, "topic", f"event {event.id} has a topic that is not text")
        return None
    return ChainEventRow(
        contract=watched.contract,
        kind=watched.kind,
        event_id=event.id,
        ledger=event.ledger,
        tx_hash=tx_hash,
        topic=topic,
        data=data,
        at=event.ledger_close_at.timestamp(),
        agent_id=_agent_named(watched.kind, topic),
    )


def _agent_named(kind: ContractKind, topic: tuple[str, ...]) -> str | None:
    """The agent id an event names, where its kind and name say it names one."""
    index, names = _AGENT_EVENTS[kind]
    if len(topic) <= index:
        return None
    name = topic[1] if index == 2 else topic[0]
    if index == 2 and topic[0] != "v3":
        return None
    return topic[index] if name in names else None


def _hex32(value: str) -> str | None:
    """`value` as lowercase hex when it is exactly 32 bytes of hex, else None."""
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        return None
    return raw.hex() if len(raw) == 32 else None


def _jsonable(value: Any) -> Any:
    """A decoded SCVal as plain JSON: bytes → lowercase hex, Address → strkey,
    int/bool/None as they are, list → list, map → {str(key): value}, and any
    type the SDK leaves undecoded → its base64 XDR. Strings lose any NUL."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return value.replace(_NUL, _REPLACEMENT)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, Address):
        return value.address
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(_jsonable(k)): _jsonable(v) for k, v in value.items()}
    to_xdr = getattr(value, "to_xdr", None)
    return str(to_xdr()) if callable(to_xdr) else str(value).replace(_NUL, _REPLACEMENT)


# ── the ingest loop ────────────────────────────────────────────────────────
#
# Every INGEST_POLL_SECONDS: one getHealth (about 200 B; never getLatestLedger,
# which on RPC 30 is about 600 KB of ledger metadata for the same integer),
# then getEvents per watched contract from its own cursor. Postgres is written
# only when there is something new to store, or when a cursor has run
# IDLE_CHECKPOINT_LEDGERS past its stored position with nothing to show for it.

INGEST_POLL_SECONDS = 60.0
# Events per getEvents call. One call also scans at most 10,000 ledgers
# (observed on testnet), so a full 120,960-ledger backfill is 13 calls.
PAGE_EVENT_LIMIT = 200
# Per contract per tick: enough for a whole backfill in one tick.
MAX_PAGES_PER_TICK = 14
# The whole tick, every contract included: RPC reads hold a thread of the
# bounded pool route handlers share, so a slow node cannot hold it for long.
TICK_BUDGET_SECONDS = 20.0
# The node's oldest ledger moves about one ledger every five seconds while we
# work; a cursor this close to it would race into a refusal, so it is treated
# as already out of range and the read starts this far inside.
RETENTION_SAFETY_LEDGERS = 60
# How far past the node's latest ledger a cursor may sit and still be lag (a
# node behind a balancer) rather than a network reset: about an hour.
AHEAD_TOLERANCE_LEDGERS = 720
# With nothing new to store, the stored cursor is still moved once it falls
# this far behind (about three days), so a quiet week does not leave it to age
# out of the RPC's seven-day window and come back as a false gap.
IDLE_CHECKPOINT_LEDGERS = 51_840

# While the API is idle (activity.idle), new rows are HELD in memory rather
# than written, so an event nobody is waiting for — a stranger's permissionless
# `authorize`, the hourly v3 release job — does not wake a serverless Postgres.
# They are written on the first tick after a meaningful request, or once the
# oldest has been held an hour (CANON §0's floor). At most this many are held:
# while idle, a pass that does not fit is not taken and its contract's cursor
# waits, so a burst of events cannot make an idle process write sooner.
# The RPC keeps 120,960 ledgers (seven days), so an hour's delay loses nothing.
BUFFER_MAX_ROWS = 5_000
IDLE_FLUSH_SECONDS = 3_600.0
# A store that failed while the API is idle is not tried again for an hour:
# a retry every tick would be exactly the sub-hour timer that keeps it awake.
IDLE_RETRY_SECONDS = 3_600.0
# At shutdown, a cursor this far (about a day) past its stored position is
# stored, with anything held, so a long sleep after it is less likely to
# outrun the retention window. Anything less is re-read at the next boot.
SHUTDOWN_CHECKPOINT_LEDGERS = 17_280
SHUTDOWN_CHECKPOINT_TIMEOUT_SECONDS = 10.0

# The node's answer to a cursor or startLedger outside its range, on either
# side: "startLedger must be within the ledger range: <oldest> - <latest>".
_RANGE_REFUSED = -32600

Position = Literal["stale", "in_range", "ahead", "regressed"]


def classify(ledger: int, *, oldest: int, latest: int) -> Position:
    """Where a cursor's ledger sits against the node's range.

    stale: below the oldest ledger (or within the safety margin of it), so
    the ledgers in between are gone; ahead: past the latest ledger by no more
    than AHEAD_TOLERANCE_LEDGERS, which is lag; regressed: further past it,
    which is a network that went backwards (a testnet reset).
    """
    if ledger < oldest + RETENTION_SAFETY_LEDGERS:
        return "stale"
    if ledger > latest + AHEAD_TOLERANCE_LEDGERS:
        return "regressed"
    if ledger > latest:
        return "ahead"
    return "in_range"


def token_ledger(token: str) -> int | None:
    """The ledger of a getEvents cursor (a TOID: the ledger is its top 32 bits)."""
    try:
        return int(token.split("-", 1)[0]) >> 32
    except ValueError:
        return None


@dataclass
class _Cursor:
    """One contract's position, in memory. The stored one may be behind it."""

    watched: Watched
    last_ledger: int | None = None  # read through (in memory)
    paging_token: str | None = None
    stored_ledger: int | None = None  # what `chain_cursor` holds
    baseline: int | None = None  # what the next checkpoint counts from
    gap: tuple[int, int] | None = None  # (read through, resumed at) when retention was outrun
    lag_ledgers: int | None = None
    last_event_at: float | None = None
    held: list[ChainEventRow] = field(default_factory=list)  # read, not yet stored
    held_since: float | None = None  # monotonic, when the oldest held row was read


@dataclass(frozen=True)
class ContractStatus:
    contract: str
    kind: ContractKind
    last_ledger: int | None
    stored_ledger: int | None
    lag_ledgers: int | None
    gap: tuple[int, int] | None
    last_event_at: float | None
    buffered: int


@dataclass(frozen=True)
class IngestStatus:
    """What `/readiness` shows, from memory only."""

    enabled: bool
    running: bool
    last_tick_at: float | None
    buffered: int
    contracts: tuple[ContractStatus, ...]


def _filter(contract: str) -> list[EventFilter]:
    return [EventFilter(type=EventFilterType.CONTRACT, contractIds=[contract])]


class ChainIngester:
    """Follows every watched contract from its own cursor and stores what it finds.

    `store` defaults to the process's metrics store; `clock` (monotonic) times
    the tick budget; `idle` says whether the API is idle (activity.idle).
    """

    def __init__(
        self,
        store: MetricsStore | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle: Callable[[], bool] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._idle = idle or activity.idle
        self._cursors: dict[str, _Cursor] = {}
        self._stored: dict[str, StoredCursor] = {}
        self._loaded = False
        self._failing: dict[str, int] = {}
        self._store_failing = False
        self._store_failed_at: float | None = None
        self.last_tick_at: float | None = None

    def _db(self) -> MetricsStore:
        return self._store if self._store is not None else agent_metrics.get_metrics_store()

    async def tick(self) -> None:
        """One pass over every watched contract, bounded by pages and time."""
        started = self._clock()
        self.last_tick_at = time.time()
        if not await self._load():
            return
        health = await self._health()
        if health is None:
            return
        for watched in watched_contracts():
            if self._clock() - started >= TICK_BUDGET_SECONDS:
                break
            await self._ingest(self._cursor(watched), health, started)
        await self._write_due()

    async def _load(self) -> bool:
        """Read the stored cursors once; until that succeeds nothing is read."""
        if self._loaded:
            return True
        if not self._may_touch_store():
            return False
        try:
            self._stored = await self._db().load_cursors()
        except Exception as e:
            self._store_failed(e, "read the stored cursors")
            return False
        self._store_ok()
        self._loaded = True
        await self._seed_v3_evidence()
        return True

    async def _seed_v3_evidence(self) -> None:
        """Tell the reputation read which agents ledger v3 already holds evidence
        for (OD-S33-A), once, on the boot read of the store. A failed seed is
        logged and left: the read then asks ledger v3 about every agent."""
        if not any(w.kind == "ledger_v3" for w in watched_contracts()):
            return
        try:
            agents = await self._db().ledger_v3_agents()
        except Exception as e:
            logger.warning(
                "chain ingest: could not read the agents ledger v3 holds evidence for (%s); "
                "reputation reads ask ledger v3 about every agent",
                type(e).__name__,
            )
            return
        reputation_svc.seed_v3_evidence(agents)

    def _cursor(self, watched: Watched) -> _Cursor:
        cur = self._cursors.get(watched.contract)
        if cur is None:
            cur = _Cursor(watched)
            stored = self._stored.get(watched.contract)
            if stored is not None:
                cur.last_ledger = cur.stored_ledger = cur.baseline = stored.last_ledger
                cur.paging_token = stored.paging_token
            self._cursors[watched.contract] = cur
        return cur

    async def _health(self) -> GetHealthResponse | None:
        try:
            health = await asyncio.to_thread(sc.get_health)
        except Exception as e:
            self._rpc_failed("health", "the rpc's health", e)
            return None
        self._rpc_ok("health", "the rpc's health")
        return health

    async def _ingest(self, cur: _Cursor, health: GetHealthResponse, started: float) -> None:
        w = cur.watched
        token = cur.paging_token
        start: int | None = None
        if cur.last_ledger is None:
            # A contract never read: backfill the node's whole retention window.
            start = max(
                health.oldest_ledger + RETENTION_SAFETY_LEDGERS,
                health.latest_ledger - health.ledger_retention_window + 1,
            )
            cur.baseline = start
        else:
            position = classify(cur.last_ledger, oldest=health.oldest_ledger, latest=health.latest_ledger)
            if position == "ahead":
                cur.lag_ledgers = 0
                return
            if position != "in_range":
                start, token = self._reset(cur, position, health, cur.last_ledger), None
            elif token is None:
                start = cur.last_ledger  # inclusive: a re-read ledger costs nothing
        label = f"{w.kind} {w.contract}"
        rows: list[ChainEventRow] = []
        last, latest = cur.last_ledger, health.latest_ledger
        pages, retried = 0, False
        while pages < MAX_PAGES_PER_TICK and self._clock() - started < TICK_BUDGET_SECONDS:
            try:
                page = await asyncio.to_thread(
                    sc.get_events_page,
                    start_ledger=start if token is None else None,
                    filters=_filter(w.contract),
                    cursor=token,
                    limit=PAGE_EVENT_LIMIT,
                )
            except SorobanRpcErrorResponse as e:
                if e.code != _RANGE_REFUSED or retried:
                    self._rpc_failed(w.contract, label, e)
                    break
                # Refused as out of range. Never retried as it is: the range is
                # read again, and the position judged against that.
                retried = True
                fresh = await self._health()
                sent = token_ledger(token) if token else start
                if fresh is None or sent is None:
                    break
                position = classify(sent, oldest=fresh.oldest_ledger, latest=fresh.latest_ledger)
                if position in ("in_range", "ahead"):
                    self._rpc_failed(w.contract, label, e)
                    break
                start, token = self._reset(cur, position, fresh, sent), None
                continue
            except Exception as e:  # a timeout, a dropped connection, a page that fails validation
                self._rpc_failed(w.contract, label, e)
                break
            pages += 1
            self._rpc_ok(w.contract, label)
            rows.extend(row for row in (decode_event(w, ev) for ev in page.events) if row is not None)
            next_token = page.cursor or (page.events[-1].id if page.events else "")
            if not next_token:
                break
            token, start = next_token, None
            last = token_ledger(token) or last
            latest = page.latest_ledger
            if len(page.events) < PAGE_EVENT_LIMIT and last is not None and last >= latest:
                break
        if token is None or last is None or (token == cur.paging_token and not rows):
            return
        cur.lag_ledgers = max(0, latest - last)
        await self._take(cur, rows, token, last)

    def _reset(self, cur: _Cursor, position: Position, health: GetHealthResponse, read_through: int) -> int:
        """Move a stale or regressed cursor to just inside the node's range; the new start."""
        w = cur.watched
        start = health.oldest_ledger + RETENTION_SAFETY_LEDGERS
        if position == "stale":
            cur.gap = (read_through, start)
            logger.warning(
                "chain ingest: %s %s outran the rpc's retention — read through ledger %d, resuming at %d; "
                "the ledgers between are a gap, shown on /readiness",
                w.kind,
                w.contract,
                read_through,
                start,
            )
        else:
            logger.warning(
                "chain ingest: %s %s cursor at ledger %d is far past the node's latest %d — the ledger "
                "regressed (a network reset?); re-reading from %d",
                w.kind,
                w.contract,
                read_through,
                health.latest_ledger,
                start,
            )
        cur.paging_token = None
        cur.baseline = start
        return start

    async def _take(self, cur: _Cursor, rows: list[ChainEventRow], token: str, last: int) -> None:
        """Hold what a pass found and move the cursor in memory; `_write_due` stores it.

        When the pass does not fit in the buffer: while the API is in use, what
        is held is written first; while idle, the pass is not taken and the
        cursor waits for a request or the hourly write (the RPC keeps the
        events for seven days). Either way memory stays bounded.
        """
        for row in rows:
            # OD-S33-A: an agent ledger v3 now names is read there from here on.
            if row.kind == "ledger_v3" and row.agent_id is not None:
                reputation_svc.note_v3_evidence(row.agent_id)
        if rows:
            if self._held() + len(rows) > BUFFER_MAX_ROWS and (self._idle() or not await self._write_all()):
                logger.debug(
                    "chain ingest: %d events of %s do not fit in the buffer; the cursor waits",
                    len(rows),
                    cur.watched.contract,
                )
                return
            if not cur.held:
                cur.held_since = self._clock()
            cur.held.extend(rows)
            cur.last_event_at = max(r.at for r in rows)
        cur.last_ledger, cur.paging_token = last, token

    def _held(self) -> int:
        return sum(len(cur.held) for cur in self._cursors.values())

    def _due(self, cur: _Cursor, *, idle: bool, now: float) -> bool:
        """Whether `cur` has rows to write now, or a checkpoint."""
        if cur.last_ledger is None or cur.paging_token is None:
            return False
        if cur.held and not idle:
            return True
        if cur.held and cur.held_since is not None and now - cur.held_since >= IDLE_FLUSH_SECONDS:
            return True
        return cur.baseline is not None and cur.last_ledger - cur.baseline >= IDLE_CHECKPOINT_LEDGERS

    async def _write_due(self) -> None:
        """Write what is due. Once the database is being woken, everything held goes with it."""
        idle, now = self._idle(), self._clock()
        due = [cur for cur in self._cursors.values() if self._due(cur, idle=idle, now=now)]
        if not due or not self._may_touch_store():
            return
        if any(cur.held for cur in due):
            due += [cur for cur in self._cursors.values() if cur.held and cur not in due]
        for cur in due:
            if not await self._flush(cur):
                return

    async def _write_all(self) -> bool:
        """Write everything held; whether it all landed."""
        if not self._may_touch_store():
            return False
        for cur in self._cursors.values():
            if cur.held and not await self._flush(cur):
                return False
        return True

    async def _flush(self, cur: _Cursor) -> bool:
        """`cur`'s held rows with its cursor, in one transaction; never a cursor past a held row."""
        if cur.last_ledger is None or cur.paging_token is None:
            return True
        if not await self._write(cur, cur.held, cur.paging_token, cur.last_ledger):
            return False
        cur.held = []
        cur.held_since = None
        return True

    async def checkpoint(self) -> None:
        """At shutdown: store each cursor a day or more past its stored position, with what it holds.

        Below that nothing is written: what is held is read again from the
        stored cursor at the next boot.
        """
        for cur in self._cursors.values():
            if cur.last_ledger is None or cur.baseline is None:
                continue
            if cur.last_ledger - cur.baseline >= SHUTDOWN_CHECKPOINT_LEDGERS:
                await self._flush(cur)

    def _may_touch_store(self) -> bool:
        """After a failure, wait for a request or an hour before touching the store again."""
        if self._store_failed_at is None or not self._idle():
            return True
        return self._clock() - self._store_failed_at >= IDLE_RETRY_SECONDS

    async def _write(self, cur: _Cursor, rows: list[ChainEventRow], token: str, last: int) -> bool:
        """Rows and the cursor in one transaction (or the cursor alone); whether it landed."""
        w = cur.watched
        try:
            if rows:
                added = await self._db().append_events(rows, contract=w.contract, last_ledger=last, paging_token=token)
            else:
                await self._db().put_cursor(w.contract, last, token)
        except Exception as e:
            self._store_failed(e, f"store {len(rows)} events of {w.kind} {w.contract}")
            return False
        self._store_ok()
        cur.stored_ledger = max(cur.stored_ledger or last, last)
        cur.baseline = last
        if rows:
            logger.info(
                "chain ingest: stored %d new events of %s %s through ledger %d", added, w.kind, w.contract, last
            )
            # Activity-driven, like every refresh: the agents these events name.
            agent_metrics.request_refresh(dict.fromkeys(r.agent_id for r in rows if r.agent_id is not None))
        return True

    def _rpc_failed(self, key: str, label: str, e: Exception) -> None:
        count = self._failing.get(key, 0) + 1
        self._failing[key] = count
        if count == 1:
            logger.warning(
                "chain ingest: reading %s failed (%s: %s); the cursor stays and the next tick tries again — "
                "said once per outage",
                label,
                type(e).__name__,
                e,
            )
        else:
            logger.debug("chain ingest: reading %s failed again (%s)", label, type(e).__name__)

    def _rpc_ok(self, key: str, label: str) -> None:
        count = self._failing.pop(key, 0)
        if count:
            logger.info("chain ingest: %s answers again after %d failed reads", label, count)

    def _store_failed(self, e: Exception, what: str) -> None:
        self._store_failed_at = self._clock()
        if not self._store_failing:
            logger.warning(
                "chain ingest: could not %s (%s); nothing is lost — the rpc keeps the events and the cursor "
                "waits — said once per outage",
                what,
                type(e).__name__,
            )
        self._store_failing = True

    def _store_ok(self) -> None:
        if self._store_failing:
            logger.info("chain ingest: the metrics store answers again")
        self._store_failing = False
        self._store_failed_at = None

    def status(self, *, enabled: bool | None = None, running: bool = False) -> IngestStatus:
        """This ingester's position, from memory; `enabled` defaults to the setting."""
        contracts = tuple(
            ContractStatus(
                contract=w.contract,
                kind=w.kind,
                last_ledger=cur.last_ledger if cur else None,
                stored_ledger=cur.stored_ledger if cur else None,
                lag_ledgers=cur.lag_ledgers if cur else None,
                gap=cur.gap if cur else None,
                last_event_at=cur.last_event_at if cur else None,
                buffered=len(cur.held) if cur else 0,
            )
            for w in watched_contracts()
            for cur in (self._cursors.get(w.contract),)
        )
        return IngestStatus(
            enabled=settings.chain_ingest_enabled if enabled is None else enabled,
            running=running,
            last_tick_at=self.last_tick_at,
            buffered=sum(c.buffered for c in contracts),
            contracts=contracts,
        )


# The process's ingester and its loop.
_ingester: ChainIngester | None = None
_task: asyncio.Task[None] | None = None


async def _loop(ingester: ChainIngester) -> None:
    while True:
        try:
            await ingester.tick()
        except Exception:
            logger.exception("chain ingest: a tick failed; every cursor stays where it was")
        await asyncio.sleep(INGEST_POLL_SECONDS)


def start() -> bool:
    """Start the loop; whether it runs. A no-op unless CHAIN_INGEST_ENABLED and an id is set."""
    global _ingester, _task
    if _task is not None and not _task.done():
        return True
    if not settings.chain_ingest_enabled:
        logger.info("chain ingest: off (CHAIN_INGEST_ENABLED is false)")
        return False
    watched = watched_contracts()
    if not watched:
        logger.warning("chain ingest: CHAIN_INGEST_ENABLED is on but no escrow or ledger id is set; nothing to watch")
        return False
    _ingester = ChainIngester()
    _task = asyncio.get_running_loop().create_task(_loop(_ingester), name="chain-ingest")
    logger.info(
        "chain ingest: following %s every %.0f s",
        ", ".join(f"{w.kind} {w.contract}" for w in watched),
        INGEST_POLL_SECONDS,
    )
    return True


async def stop() -> None:
    """Stop the loop and take the shutdown checkpoint; safe when it never started."""
    global _task
    task, _task = _task, None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    if _ingester is not None:
        try:
            await asyncio.wait_for(_ingester.checkpoint(), timeout=SHUTDOWN_CHECKPOINT_TIMEOUT_SECONDS)
        except Exception as e:
            logger.warning("chain ingest: no shutdown checkpoint (%s); the next boot re-reads", type(e).__name__)


def status() -> IngestStatus:
    """The ingester as `/readiness` shows it: memory only, never a database read."""
    running = _task is not None and not _task.done()
    if _ingester is None:
        # Never started in this process: nothing is followed, so no contract is
        # listed (a configured id is not a position).
        return IngestStatus(
            enabled=settings.chain_ingest_enabled, running=False, last_tick_at=None, buffered=0, contracts=()
        )
    return _ingester.status(enabled=settings.chain_ingest_enabled, running=running)
