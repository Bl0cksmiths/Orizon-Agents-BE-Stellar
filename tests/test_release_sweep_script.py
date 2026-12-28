"""The GitHub Actions release backup (`scripts/release_sweep.py`, S2-30, OD-E2).

The in-process sweeper releases a v3 hold when its window ends, but only while
the Render instance is awake. This script is the backup SOW §7.1 names: an
hourly job that finds every due hold from the escrows' `held` events and calls
the permissionless `release` for each one still Held. It must never be the
reason money moves wrongly, so what is pinned here:

  - it refuses any network but testnet, and an unusable configuration, before
    it reads anything;
  - the scan starts inside the RPC's retention (`oldestLedger + 60`), pages by
    cursor to the latest ledger, and does not stop at an empty page: one
    getEvents call scans at most 10,000 ledgers, so a short page is not the end;
  - it releases only a hold the CHAIN reads as Held and past its window, never
    one the event alone says is due;
  - after any failed or unconfirmed release it reads the hold again and reports
    what the chain says, never what an error number suggests (the SAC's #11
    and #13 collide with the escrow's own);
  - `--dry-run` sends nothing, and a summary is written for the job page.

Hermetic: the RPC reads and the send are replaced; nothing touches a network.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from stellar_sdk import Keypair, Network, StrKey, scval
from stellar_sdk import xdr as stellar_xdr

from app.config import settings
from app.stellar import client as sc
from scripts import release_sweep as sweep

ESCROW = StrKey.encode_contract(b"\x01" * 32)
ESCROW_USDC = StrKey.encode_contract(b"\x02" * 32)
OWNER = Keypair.random().public_key
PAYER = Keypair.random().public_key
NOW = 1_800_000_000.0
OLDEST, LATEST = 6_400_000, 6_520_000

HOLD_A = "a1" * 32
HOLD_B = "b2" * 32
HOLD_C = "c3" * 32


def _token(ledger: int, n: int = 0) -> str:
    """A getEvents cursor: a TOID whose top 32 bits are the ledger."""
    return f"{ledger << 32:019d}-{n:010d}"


def _held_event(hold_hex: str, release_after: int, *, ledger: int, contract: str = ESCROW, n: int = 0) -> Any:
    topic = [scval.to_symbol("v3"), scval.to_symbol("held"), scval.to_symbol("agent_x")]
    data = scval.to_vec(
        [
            scval.to_bytes(bytes.fromhex(hold_hex)),
            scval.to_bytes(b"\x11" * 32),
            scval.to_bytes(b"\x22" * 16),
            scval.to_address(OWNER),
            scval.to_address(PAYER),
            scval.to_int128(1_200_000),
            scval.to_uint64(release_after),
        ]
    )
    return SimpleNamespace(
        id=_token(ledger, n),
        contract_id=contract,
        topic=[t.to_xdr() for t in topic],
        value=data.to_xdr(),
    )


def _page(events: list[Any], cursor: str, latest: int = LATEST) -> Any:
    return SimpleNamespace(events=events, cursor=cursor, latest_ledger=latest)


class FakeChain:
    """getHealth, getEvents pages, hold() state and the release send, all in memory."""

    def __init__(self, pages: list[Any], holds: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.holds = holds
        self.page_calls: list[dict[str, Any]] = []
        self.reads: list[tuple[str, str]] = []
        self.sent: list[tuple[str, str]] = []
        self.release_outcome: dict[str, str] = {}  # hold hex -> "SUCCESS" | "FAILED" | "timeout" | "raise"
        self.landed_on_failure: set[str] = set()  # holds another party releases while ours fails

    def health(self) -> Any:
        return SimpleNamespace(oldest_ledger=OLDEST, latest_ledger=LATEST)

    def events_page(self, **kwargs: Any) -> Any:
        self.page_calls.append(kwargs)
        if not self.pages:
            raise AssertionError("paged past the last fake page")
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def simulate_read(
        self, contract_id: str, function_name: str, args: list[Any] | None = None, source: str | None = None, **_: Any
    ) -> Any:
        assert function_name == "hold"
        hold_hex = scval.to_native(args[0]).hex()  # type: ignore[index]
        self.reads.append((contract_id, hold_hex))
        record = self.holds.get((contract_id, hold_hex))
        if record is None:
            raise RuntimeError("simulate failed: HostError: Error(Contract, #2)\nevent log ...")
        return dict(record)

    def send(self, contract_id: str, function_name: str, args: list[Any], **_: Any) -> str:
        assert function_name == "release"
        hold_hex = scval.to_native(args[0]).hex()
        self.sent.append((contract_id, hold_hex))
        outcome = self.release_outcome.get(hold_hex, "SUCCESS")
        if outcome == "raise":
            if hold_hex in self.landed_on_failure:
                self.holds[(contract_id, hold_hex)]["state"] = 2
            raise sc.InFlightError("send failed: dropped", "f" * 64)
        if outcome == "refused":
            raise sc.ContractError("prepare failed: HostError: Error(Contract, #13)", 13)
        if outcome == "SUCCESS" or hold_hex in self.landed_on_failure:
            self.holds[(contract_id, hold_hex)]["state"] = 2
        return f"{len(self.sent):064x}"

    def poll(self, tx_hash: str, finalize: Any) -> dict[str, Any]:
        contract, hold_hex = self.sent[-1]
        outcome = self.release_outcome.get(hold_hex, "SUCCESS")
        if outcome == "timeout":
            return {"hash": tx_hash, "status": "timeout"}
        return {"hash": tx_hash, "status": outcome, "ledger": LATEST, "result": 1_200_000}


def _hold(state: int, release_after: int) -> dict[str, Any]:
    return {
        "auth_id": "11" * 32,
        "job_id": "22" * 16,
        "index": 0,
        "agent_id": "agent_x",
        "owner": OWNER,
        "payer": PAYER,
        "amount": 1_200_000,
        "release_after": release_after,
        "settled_at": release_after - 86_400,
        "refunded": 0,
        "state": state,
    }


@pytest.fixture
def chain(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeChain]:
    fake = FakeChain(pages=[], holds={})
    monkeypatch.setattr(sc, "get_health", fake.health)
    monkeypatch.setattr(sc, "get_events_page", fake.events_page)
    monkeypatch.setattr(sc, "simulate_read", fake.simulate_read)
    monkeypatch.setattr(sc, "_send_server_signed", fake.send)
    monkeypatch.setattr(sc, "_poll_final_sync", fake.poll)
    monkeypatch.setattr(sweep.time, "time", lambda: NOW)
    monkeypatch.setattr(settings, "stellar_network_passphrase", Network.TESTNET_NETWORK_PASSPHRASE)
    monkeypatch.setattr(settings, "stellar_signing_key", Keypair.random().secret)
    sc._signer_keypair.cache_clear()
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    yield fake
    sc._signer_keypair.cache_clear()


DUE = int(NOW) - 3_600
NOT_YET = int(NOW) + 3_600


def test_refuses_a_network_other_than_testnet(chain: FakeChain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_network_passphrase", Network.PUBLIC_NETWORK_PASSPHRASE)
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_REFUSED
    assert chain.page_calls == [] and chain.reads == [] and chain.sent == []


def test_refuses_no_escrow_and_a_bad_escrow_id(chain: FakeChain) -> None:
    assert sweep.main(["--escrow", ""]) == sweep.EXIT_REFUSED
    assert sweep.main(["--escrow", OWNER]) == sweep.EXIT_REFUSED
    assert chain.page_calls == []


def test_refuses_to_send_without_a_signing_key(chain: FakeChain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_signing_key", "")
    sc._signer_keypair.cache_clear()
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_REFUSED
    assert chain.page_calls == []


def test_refuses_a_malformed_hold_id(chain: FakeChain) -> None:
    assert sweep.main(["--escrow", ESCROW, "--hold-id", "abc"]) == sweep.EXIT_REFUSED
    assert sweep.main(["--escrow", ESCROW, "--hold-id", f"{ESCROW_USDC}:{HOLD_A}"]) == sweep.EXIT_REFUSED


def test_scan_starts_inside_retention_and_filters_held_events(chain: FakeChain) -> None:
    chain.pages = [_page([], _token(LATEST))]
    assert sweep.main(["--escrow", ESCROW, "--escrow", ESCROW_USDC]) == sweep.EXIT_OK
    first = chain.page_calls[0]
    assert first["start_ledger"] == OLDEST + sweep.RETENTION_SAFETY_LEDGERS
    assert first["cursor"] is None
    (flt,) = first["filters"]
    assert list(flt.contract_ids) == [ESCROW, ESCROW_USDC]
    (topics,) = flt.topics
    assert scval.to_native(stellar_xdr.SCVal.from_xdr(topics[0])) == "v3"
    assert scval.to_native(stellar_xdr.SCVal.from_xdr(topics[1])) == "held"
    assert topics[2] == "*"


def test_pages_by_cursor_across_empty_pages_to_the_latest_ledger(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.pages = [
        _page([], _token(OLDEST + 10_060)),
        _page([], _token(OLDEST + 20_060)),
        _page([_held_event(HOLD_A, DUE, ledger=OLDEST + 25_000)], _token(OLDEST + 30_060)),
        _page([], _token(LATEST)),
    ]
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_OK
    assert len(chain.page_calls) == 4
    assert [c["cursor"] for c in chain.page_calls[1:]] == [
        _token(OLDEST + 10_060),
        _token(OLDEST + 20_060),
        _token(OLDEST + 30_060),
    ]
    assert all(c["start_ledger"] is None for c in chain.page_calls[1:])
    assert chain.sent == [(ESCROW, HOLD_A)]


def test_a_full_page_at_the_latest_ledger_is_read_on(chain: FakeChain) -> None:
    full = [_held_event(HOLD_B, NOT_YET, ledger=LATEST, n=i) for i in range(sweep.PAGE_EVENT_LIMIT)]
    chain.holds[(ESCROW, HOLD_B)] = _hold(0, NOT_YET)
    chain.pages = [_page(full, _token(LATEST, 199)), _page([], _token(LATEST, 199))]
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_OK
    assert len(chain.page_calls) == 2


def test_releases_only_held_and_past_due_holds_by_the_chains_reading(chain: FakeChain) -> None:
    chain.holds.update(
        {
            (ESCROW, HOLD_A): _hold(0, DUE),  # held and due → released
            (ESCROW, HOLD_B): _hold(1, DUE),  # disputed → the arbiter's, never released here
            (ESCROW, HOLD_C): _hold(0, NOT_YET),  # the event said due, the chain says not yet
        }
    )
    chain.pages = [
        _page(
            [
                _held_event(HOLD_A, DUE, ledger=OLDEST + 100),
                _held_event(HOLD_B, DUE, ledger=OLDEST + 100, n=1),
                _held_event(HOLD_C, DUE, ledger=OLDEST + 100, n=2),
                _held_event(HOLD_C, NOT_YET, ledger=OLDEST + 100, n=3),  # a repeat is read once
            ],
            _token(LATEST),
        )
    ]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW]))
    assert chain.sent == [(ESCROW, HOLD_A)]
    assert sorted(chain.reads) == sorted([(ESCROW, HOLD_A), (ESCROW, HOLD_B), (ESCROW, HOLD_C)])
    outcomes = {o.hold_id: o.outcome for o in report.outcomes}
    assert outcomes == {HOLD_A: "released", HOLD_B: "disputed", HOLD_C: "not_due"}
    assert report.holds_seen == 3


def test_an_event_not_yet_due_is_not_even_read(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_C)] = _hold(0, NOT_YET)
    chain.pages = [_page([_held_event(HOLD_C, NOT_YET, ledger=OLDEST + 100)], _token(LATEST))]
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_OK
    assert chain.reads == [] and chain.sent == []


def test_an_event_from_another_contract_is_ignored(chain: FakeChain) -> None:
    stranger = StrKey.encode_contract(b"\x03" * 32)
    chain.pages = [_page([_held_event(HOLD_A, DUE, ledger=OLDEST + 1, contract=stranger)], _token(LATEST))]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW]))
    assert report.holds_seen == 0 and chain.reads == []


def test_explicit_hold_ids_are_released_without_any_event(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.holds[(ESCROW_USDC, HOLD_B)] = _hold(0, DUE)
    chain.pages = [_page([], _token(LATEST))]
    args = ["--escrow", ESCROW, "--escrow", ESCROW_USDC, "--hold-id", HOLD_A, "--hold-id", f"{ESCROW_USDC}:{HOLD_B}"]
    report = sweep.run(sweep.parse_args(args))
    # A bare id is tried on every escrow; NotFound on the wrong one is not a failure.
    assert sorted(chain.sent) == sorted([(ESCROW, HOLD_A), (ESCROW_USDC, HOLD_B)])
    assert (ESCROW_USDC, HOLD_A) in chain.reads
    assert {(o.escrow, o.hold_id): o.outcome for o in report.outcomes}[(ESCROW_USDC, HOLD_A)] == "not_found"
    assert report.exit_code == sweep.EXIT_OK


def test_a_failed_release_reads_the_hold_again(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.holds[(ESCROW, HOLD_B)] = _hold(0, DUE)
    chain.release_outcome = {HOLD_A: "FAILED", HOLD_B: "refused"}
    chain.pages = [_page([], _token(LATEST))]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW, "--hold-id", HOLD_A, "--hold-id", HOLD_B]))
    assert chain.reads.count((ESCROW, HOLD_A)) == 2 and chain.reads.count((ESCROW, HOLD_B)) == 2
    outcomes = {o.hold_id: o.outcome for o in report.outcomes}
    # #13 here is the SAC's "no trustline", not the escrow's BadState: the chain says still Held.
    assert outcomes == {HOLD_A: "transfer_failed", HOLD_B: "transfer_failed"}
    assert report.exit_code == sweep.EXIT_OK  # a payee's problem is not the job's failure


def test_an_unconfirmed_release_that_landed_is_reported_released(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.holds[(ESCROW, HOLD_B)] = _hold(0, DUE)
    chain.release_outcome = {HOLD_A: "timeout", HOLD_B: "raise"}
    chain.landed_on_failure = {HOLD_A, HOLD_B}
    chain.pages = [_page([], _token(LATEST))]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW, "--hold-id", HOLD_A, "--hold-id", HOLD_B]))
    outcomes = {o.hold_id: o.outcome for o in report.outcomes}
    assert outcomes == {HOLD_A: "released_unconfirmed", HOLD_B: "released_unconfirmed"}
    assert {o.hold_id: o.tx_hash for o in report.outcomes}[HOLD_B] == "f" * 64


def test_dry_run_sends_nothing_and_needs_no_key(chain: FakeChain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "stellar_signing_key", "")
    sc._signer_keypair.cache_clear()
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.pages = [_page([_held_event(HOLD_A, DUE, ledger=OLDEST + 1)], _token(LATEST))]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW, "--dry-run"]))
    assert chain.sent == []
    assert [o.outcome for o in report.outcomes] == ["would_release"]


def test_a_scan_failure_still_releases_what_it_found_and_exits_non_zero(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.pages = [
        _page([_held_event(HOLD_A, DUE, ledger=OLDEST + 1)], _token(OLDEST + 10_060)),
        TimeoutError("rpc timed out"),
    ]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW]))
    assert chain.sent == [(ESCROW, HOLD_A)]
    assert report.exit_code == sweep.EXIT_SCAN_FAILED
    assert report.scan_error is not None


def test_a_health_failure_is_a_scan_failure(chain: FakeChain, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(sc, "get_health", boom)
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_SCAN_FAILED


def test_an_unknown_hold_state_is_never_guessed(chain: FakeChain) -> None:
    chain.holds[(ESCROW, HOLD_A)] = _hold(4, DUE)
    chain.pages = [_page([], _token(LATEST))]
    report = sweep.run(sweep.parse_args(["--escrow", ESCROW, "--hold-id", HOLD_A]))
    assert chain.sent == []
    assert [o.outcome for o in report.outcomes] == ["read_failed"]


def test_releases_per_run_are_capped(chain: FakeChain, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "MAX_RELEASES_PER_RUN", 2)
    ids = [f"{i:064x}" for i in range(1, 5)]
    for h in ids:
        chain.holds[(ESCROW, h)] = _hold(0, DUE)
    chain.pages = [_page([], _token(LATEST))]
    args = ["--escrow", ESCROW] + [a for h in ids for a in ("--hold-id", h)]
    report = sweep.run(sweep.parse_args(args))
    assert len(chain.sent) == 2
    assert sum(o.outcome == "deferred" for o in report.outcomes) == 2


def test_summary_is_printed_and_appended_for_the_job_page(
    chain: FakeChain, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    chain.holds[(ESCROW, HOLD_A)] = _hold(0, DUE)
    chain.pages = [_page([_held_event(HOLD_A, DUE, ledger=OLDEST + 1)], _token(LATEST))]
    assert sweep.main(["--escrow", ESCROW]) == sweep.EXIT_OK
    out = capsys.readouterr().out
    text = summary.read_text()
    assert text.startswith("earlier step\n")
    for needle in (f"{OLDEST + sweep.RETENTION_SAFETY_LEDGERS}", f"{LATEST}", "released", "1 page"):
        assert needle in out and needle in text
    assert f"{1:064x}" in text  # the release hash
    assert settings.stellar_signing_key not in out + text
