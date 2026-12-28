#!/usr/bin/env python3
"""Release every due escrow v3 hold: the scheduled backup of the release sweeper (S2-30, OD-E2).

    # what the hourly job runs (.github/workflows/release-sweep.yml):
    python scripts/release_sweep.py --escrow "$ESCROW_V3" --escrow "$ESCROW_V3_USDC"

    # holds named by hand, on top of what the events show:
    python scripts/release_sweep.py --escrow C…XLM --escrow C…USDC \\
        --hold-id <64 hex> --hold-id C…USDC:<64 hex>

    # read-only: find and read every due hold, send nothing, need no key:
    python scripts/release_sweep.py --escrow C…XLM --dry-run

The backend's in-process sweeper (app/services/release_sweeper.py) releases a
hold when its 24-hour window ends, but only while the Render instance is awake,
and a free instance sleeps after 15 minutes without traffic. SOW §7.1 names
this job as the backup: `release(hold_id)` is permissionless, so any funded
account can pay its fee, and the escrow pays the hold's owner, never the
caller. It is signed by the registered TTL keeper (team_wallets.json "pays rent
only, no contract role"), whose secret is the job's one repository secret.

What it does, in order:

  1. Refuses before reading anything: a network passphrase other than
     testnet's, no usable escrow id, a malformed `--hold-id`, or (unless
     `--dry-run`) no STELLAR_SIGNING_KEY.
  2. Finds holds from the escrows' `("v3", "held", agent)` events. The RPC
     keeps about seven days of events, and one getEvents call scans at most
     10,000 ledgers, so the walk starts `RETENTION_SAFETY_LEDGERS` inside the
     node's oldest ledger (the edge itself moves while we read and is refused)
     and follows the cursor to the node's latest ledger. A page with no events
     and an advancing cursor is NOT the end. stellar-sdk 13's own `get_events`
     fails on RPC 30, so this reads through the backend's `get_events_page`.
  3. Adds every `--hold-id`. A bare id is tried on every escrow given (the
     same id can exist on both, R-04); `C…:hex` names the escrow. These are the
     holds settled before the events' retention: nothing else can find them.
  4. Reads each candidate's `hold()` from the chain and releases it only when
     the chain says Held AND past `release_after` by `RELEASE_MARGIN_SECONDS`
     (ledger time can trail the wall clock). An event is a hint; the chain's
     reading is the decision. Disputed holds are the arbiter's and are left.
  5. After any release that did not come back SUCCESS — refused, failed,
     unconfirmed, or a send that raised — reads the hold again and reports
     what the chain says. It never trusts an error number: on `release` the
     SAC's #11 (deauthorized) and #13 (no trustline) collide with the
     escrow's WindowClosed and BadState (SC #10 ruling). Still Held is
     `transfer_failed`: the payee's problem, retried next hour.

At most `MAX_RELEASES_PER_RUN` releases per run, so a run fits its 10-minute
timeout; the rest are `deferred` to the next hour. Every run is idempotent: a
dropped or delayed run is covered by the next.

No database: DATABASE_URL stays unset and nothing here imports the stores.
Public data only: hold ids, ledgers, amounts and transaction hashes. Prints a
summary, and appends it to $GITHUB_STEP_SUMMARY when set.

Exit codes: 0 the sweep ran (a per-hold transfer failure included — it is
logged, not the job's failure); 1 the event scan failed (what it found was
still released); 2 refused before reading anything.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Make `python scripts/release_sweep.py` work from the repo root: put the repo
# root on sys.path so the `app` package resolves without PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stellar_sdk import Keypair, Network, StrKey, scval  # noqa: E402  (after the sys.path bootstrap above)
from stellar_sdk.soroban_rpc import EventFilter, EventFilterType  # noqa: E402

from app.config import settings  # noqa: E402
from app.stellar import client as sc  # noqa: E402

logger = logging.getLogger("release_sweep")

EXIT_OK = 0
EXIT_SCAN_FAILED = 1
EXIT_REFUSED = 2

# Start this far inside the node's oldest ledger: the edge moves about one
# ledger every five seconds while we read, and a start below it is refused.
RETENTION_SAFETY_LEDGERS = 60
# Events per getEvents call (the RPC allows up to 10,000; a page also stops at
# 10,000 scanned ledgers, whichever comes first).
PAGE_EVENT_LIMIT = 200
# A whole retention window (120,960 ledgers) is 13 scan-capped pages; this
# bounds a node that keeps answering with a cursor that never reaches the end.
MAX_PAGES = 64
# Seconds past `release_after` before a release is sent. The contract compares
# the LEDGER's close time, which trails the wall clock by a ledger or more.
RELEASE_MARGIN_SECONDS = 60
# Each release is a send plus a poll of up to 30 s; twelve fit the job's
# 10-minute timeout with room for the scan. The rest wait an hour.
MAX_RELEASES_PER_RUN = 12

# `HoldState` is `#[repr(u32)]` on the wire (escrow-v3-types). Any other
# value is an error, never a guess.
HOLD_STATES = {0: "held", 1: "disputed", 2: "released", 3: "resolved"}

# The contract's NotFound, as a simulation of `hold()` answers it.
_NOT_FOUND = 2


@dataclass(frozen=True)
class Candidate:
    """A hold to look at: where it is, and when the event said it falls due (None: named by hand)."""

    escrow: str
    hold_id: str
    release_after: int | None


@dataclass(frozen=True)
class Outcome:
    """What happened to one candidate the chain was asked about."""

    escrow: str
    hold_id: str
    outcome: str
    tx_hash: str | None = None
    detail: str = ""


@dataclass
class Report:
    """One run: the scan, every outcome, and the exit code they add up to."""

    scan_from: int | None = None
    scan_to: int | None = None
    pages: int = 0
    holds_seen: int = 0
    skipped_events: int = 0
    scan_error: str | None = None
    outcomes: list[Outcome] = field(default_factory=list)
    dry_run: bool = False

    @property
    def exit_code(self) -> int:
        return EXIT_SCAN_FAILED if self.scan_error is not None else EXIT_OK


class Refused(ValueError):
    """A configuration this run will not start with. The message names no secret."""


# ── arguments ───────────────────────────────────────────────────────────────
def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument(
        "--escrow",
        action="append",
        default=[],
        help="an escrow v3 contract id (repeatable; an empty value is skipped, so an unset repo variable is fine)",
    )
    parser.add_argument(
        "--hold-id",
        action="append",
        default=[],
        help="a hold to release: 64 hex (tried on every --escrow) or C…:64 hex (that escrow only); repeatable",
    )
    parser.add_argument("--dry-run", action="store_true", help="find and read every due hold; send nothing")
    return parser.parse_args(argv)


def _escrows(values: Sequence[str]) -> list[str]:
    escrows: list[str] = []
    for value in values:
        value = value.strip()
        if not value:
            continue
        if not StrKey.is_valid_contract(value):
            raise Refused(f"--escrow {value!r} is not a C… contract id")
        if value not in escrows:
            escrows.append(value)
    if not escrows:
        raise Refused("no escrow given: pass --escrow with an escrow v3 contract id")
    return escrows


def _hold_hex(value: str) -> str:
    value = value.strip().lower()
    try:
        raw = bytes.fromhex(value)
    except ValueError:
        raw = b""
    if len(raw) != 32:
        raise Refused(f"--hold-id {value!r} is not 64 hex characters")
    return raw.hex()


def _named_holds(values: Sequence[str], escrows: list[str]) -> list[Candidate]:
    named: list[Candidate] = []
    for value in values:
        for part in value.split():  # the dispatch input arrives space-separated in one value
            escrow, sep, hex_part = part.rpartition(":")
            if sep:
                if escrow not in escrows:
                    raise Refused(f"--hold-id names escrow {escrow!r}, which is not one of the --escrow ids")
                targets = [escrow]
            else:
                targets = escrows
            hold_id = _hold_hex(hex_part)
            named.extend(Candidate(e, hold_id, None) for e in targets)
    return named


def _check_config(args: argparse.Namespace) -> tuple[list[str], list[Candidate]]:
    if settings.stellar_network_passphrase != Network.TESTNET_NETWORK_PASSPHRASE:
        raise Refused("this job releases on testnet only; the configured network passphrase is not testnet's")
    escrows = _escrows(args.escrow)
    named = _named_holds(args.hold_id, escrows)
    if not args.dry_run:
        try:
            sc.signer_public_key()
        except sc.NotSubmittedError:
            # The SDK's reason can quote the value; say only what is wrong.
            raise Refused("STELLAR_SIGNING_KEY is missing or unusable; set it, or pass --dry-run") from None
    return escrows, named


# ── the event scan ──────────────────────────────────────────────────────────
def _held_filter(escrows: list[str]) -> list[EventFilter]:
    """`("v3", "held", *)` on every escrow, in one filter (the RPC takes up to five contracts per filter)."""
    topics = [sc.sym("v3").to_xdr(), sc.sym("held").to_xdr(), "*"]
    return [EventFilter(type=EventFilterType.CONTRACT, contractIds=escrows, topics=[topics])]


def _token_ledger(token: str) -> int | None:
    """The ledger of a getEvents cursor (a TOID: the ledger is its top 32 bits)."""
    try:
        return int(token.split("-", 1)[0]) >> 32
    except ValueError:
        return None


def _held_candidate(event: Any, escrows: list[str]) -> Candidate | None:
    """The hold a `held` event names, or None when it is not one of ours or does not decode.

    Data is `(hold_id, auth_id, job_id, owner, payer, amount, release_after)`
    (docs/escrow-v3-interface.md "Events" in the contracts repo).
    """
    if event.contract_id not in escrows:
        return None
    try:
        topic = [scval.to_native(t) for t in event.topic]
        data = scval.to_native(event.value)
        if topic[:2] != ["v3", "held"] or not isinstance(data, list) or len(data) != 7:
            return None
        hold_id, release_after = data[0], data[6]
        if not isinstance(hold_id, bytes) or len(hold_id) != 32 or not isinstance(release_after, int):
            return None
    except Exception:  # malformed XDR raises from deep inside the SDK, as several types
        return None
    return Candidate(event.contract_id, hold_id.hex(), release_after)


def scan(escrows: list[str], report: Report) -> list[Candidate]:
    """Every hold the escrows' retained `held` events name. Records a failure on `report` rather than raising."""
    found: list[Candidate] = []
    try:
        health = sc.get_health()
        start: int | None = int(health.oldest_ledger) + RETENTION_SAFETY_LEDGERS
        report.scan_from, report.scan_to = start, int(health.latest_ledger)
        token: str | None = None
        while True:
            if report.pages == MAX_PAGES:
                raise RuntimeError(f"stopped after {MAX_PAGES} pages without reaching the latest ledger")
            page = sc.get_events_page(
                start_ledger=start,
                filters=_held_filter(escrows),
                cursor=token,
                limit=PAGE_EVENT_LIMIT,
            )
            report.pages += 1
            for event in page.events:
                candidate = _held_candidate(event, escrows)
                if candidate is None:
                    report.skipped_events += 1
                else:
                    found.append(candidate)
            latest = int(page.latest_ledger)
            report.scan_to = latest
            next_token = page.cursor or (page.events[-1].id if page.events else "")
            reached = _token_ledger(next_token) if next_token else None
            if not next_token or reached is None:
                break
            if next_token == token:
                if reached < latest:
                    raise RuntimeError(f"the cursor stopped at ledger {reached}, short of the latest {latest}")
                break
            token, start = next_token, None
            if len(page.events) < PAGE_EVENT_LIMIT and reached >= latest:
                break
    except Exception as e:
        report.scan_error = f"{type(e).__name__}: {e}"
        logger.error("event scan failed: %s", report.scan_error)
    return found


# ── chain reads and the release ─────────────────────────────────────────────
def _read_source() -> str:
    """A source address for a simulated read. Never checked by the RPC (sequence 0, never loaded)."""
    try:
        return sc.signer_public_key()
    except sc.NotSubmittedError:
        return settings.stellar_admin_address or Keypair.random().public_key


def read_hold(escrow: str, hold_id: str) -> dict[str, Any] | None:
    """`hold(hold_id)` with its state as a word; None when the escrow answers NotFound. Raises otherwise."""
    try:
        record = sc.simulate_read(
            escrow, "hold", [sc.bytes32(bytes.fromhex(hold_id))], source=_read_source(), load_source=False
        )
    except RuntimeError as e:
        if sc._contract_error_code(str(e).removeprefix("simulate failed: ")) == _NOT_FOUND:
            return None
        raise
    if not isinstance(record, dict):
        raise RuntimeError(f"hold() returned {type(record).__name__}, not a record")
    state = record.get("state")
    if isinstance(state, bool) or state not in HOLD_STATES:
        raise RuntimeError(f"hold() state {state!r} is not a known HoldState")
    return {**record, "state": HOLD_STATES[state], "release_after": int(record["release_after"])}


def _state_after(escrow: str, hold_id: str) -> str | None:
    try:
        hold = read_hold(escrow, hold_id)
    except Exception as e:
        logger.warning("hold %s…: could not read it back after the release: %s", hold_id[:12], type(e).__name__)
        return None
    return hold["state"] if hold is not None else "not_found"


def release(escrow: str, hold_id: str) -> Outcome:
    """Send `release(hold_id)` and say what the chain then holds. Never raises."""
    tx_hash: str | None = None
    status = "not_sent"
    try:
        tx_hash = sc._send_server_signed(escrow, "release", [sc.bytes32(bytes.fromhex(hold_id))])
        result = sc._poll_final_sync(tx_hash, sc._finalize_invoke)
        status = str(result.get("status"))
        if status == "SUCCESS":
            return Outcome(escrow, hold_id, "released", tx_hash)
    except sc.InFlightError as e:
        tx_hash, status = e.tx_hash, "in_flight"
    except Exception as e:
        status = f"not_sent ({type(e).__name__})"
    # Whatever the answer was, the hold's state is the outcome (SC #10: #11/#13 collide).
    state = _state_after(escrow, hold_id)
    if state == "released":
        return Outcome(escrow, hold_id, "released_unconfirmed", tx_hash, f"our release: {status}")
    if state == "held":
        return Outcome(escrow, hold_id, "transfer_failed", tx_hash, f"our release: {status}; still held")
    if state is None:
        return Outcome(escrow, hold_id, "unknown", tx_hash, f"our release: {status}; state unreadable")
    return Outcome(escrow, hold_id, state, tx_hash, f"our release: {status}")


def sweep(candidates: list[Candidate], report: Report) -> None:
    """Read every candidate that may be due, and release each one the chain says is."""
    now = time.time()
    best: dict[tuple[str, str], int | None] = {}
    for c in candidates:
        key = (c.escrow, c.hold_id)
        if key not in best:
            best[key] = c.release_after
        else:
            # Named by hand wins (always read); otherwise the earliest the events say.
            known = best[key]
            best[key] = None if known is None or c.release_after is None else min(known, c.release_after)
    report.holds_seen = len(best)
    sent = 0
    for (escrow, hold_id), release_after in best.items():
        if release_after is not None and release_after + RELEASE_MARGIN_SECONDS > now:
            continue  # the event says not yet: no read spent on it
        try:
            hold = read_hold(escrow, hold_id)
        except Exception as e:
            report.outcomes.append(Outcome(escrow, hold_id, "read_failed", detail=f"{type(e).__name__}: {e}"[:200]))
            continue
        if hold is None:
            report.outcomes.append(Outcome(escrow, hold_id, "not_found"))
            continue
        if hold["state"] != "held":
            report.outcomes.append(Outcome(escrow, hold_id, hold["state"]))
            continue
        if hold["release_after"] + RELEASE_MARGIN_SECONDS > now:
            report.outcomes.append(Outcome(escrow, hold_id, "not_due", detail=f"release_after {hold['release_after']}"))
            continue
        if report.dry_run:
            report.outcomes.append(Outcome(escrow, hold_id, "would_release"))
            continue
        if sent == MAX_RELEASES_PER_RUN:
            report.outcomes.append(Outcome(escrow, hold_id, "deferred", detail="per-run cap; next run"))
            continue
        sent += 1
        outcome = release(escrow, hold_id)
        if outcome.outcome == "transfer_failed":
            logger.warning("hold %s… on %s: release did not move it (%s)", hold_id[:12], escrow, outcome.detail)
        report.outcomes.append(outcome)


def run(args: argparse.Namespace) -> Report:
    """Scan, add the named holds, sweep. Raises `Refused` before reading anything."""
    escrows, named = _check_config(args)
    report = Report(dry_run=bool(args.dry_run))
    found = scan(escrows, report)
    sweep(found + named, report)
    return report


# ── the summary ─────────────────────────────────────────────────────────────
def summary(report: Report) -> str:
    plural = "" if report.pages == 1 else "s"
    lines = [
        "## Escrow v3 release sweep" + (" (dry run)" if report.dry_run else ""),
        "",
        f"- scan: ledgers {report.scan_from} to {report.scan_to}, {report.pages} page{plural}",
        f"- holds seen: {report.holds_seen}; events skipped: {report.skipped_events}",
    ]
    if report.scan_error:
        lines.append(f"- **scan failed:** {report.scan_error}")
    counts: dict[str, int] = {}
    for o in report.outcomes:
        counts[o.outcome] = counts.get(o.outcome, 0) + 1
    lines.append("- outcomes: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))
    if report.outcomes:
        lines += ["", "| escrow | hold | outcome | tx | detail |", "|---|---|---|---|---|"]
        lines += [
            f"| `{o.escrow}` | `{o.hold_id}` | {o.outcome} | {f'`{o.tx_hash}`' if o.tx_hash else ''} | {o.detail} |"
            for o in report.outcomes
        ]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = parse_args(argv)
    try:
        report = run(args)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return EXIT_REFUSED
    text = summary(report)
    print(text, end="")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
