"""`sc.get_events_page` — getEvents pages as testnet RPC 30 sends them.

RPC 30 stopped sending `inSuccessfulContractCall` on events. stellar-sdk
13.2.1, the locked SDK, still declares that field required, so its own
`get_events` refuses every non-empty page. On the live backend that turned
operator earnings into silent zeros and marked every external agent's
earnings unreadable. Raising the pin does not help: 14.x has the same model,
and only 17.x drops the field.

The reader tolerates the missing flag and nothing else: every other field of
an event stays as required as the SDK makes it. `txHash` above all, because
`settlement_svc` builds explorer links from it and relies on a page without
one being refused (`settlement_svc._tx_hash`).

The page is a real one: `tests/fixtures/rpc/get_events_v2_p30.json` was
recorded from testnet escrow v2 on 2026-12-17. It keeps only the `charged`
events the team's own wallet funded, all naming built-in agents. Every
request goes through the real SDK to a scripted wire (`rpc_wire`), so
the response model runs exactly as in production.
"""

from __future__ import annotations

import copy
from typing import Any

import pydantic
import pytest
from rpc_wire import WireServer, events_page, recorded
from stellar_sdk import scval
from stellar_sdk.soroban_rpc import EventFilter, EventFilterType, GetEventsResponse

from app.stellar import client as sc

PAGE = "get_events_v2_p30.json"
ESCROW_V2 = "CCNO5TENCK3EK532I3OZLZ63323FEEULPAKJ74CUP3JZK3XQINRQ5VC4"
FLAG = "inSuccessfulContractCall"


def _serve(monkeypatch: pytest.MonkeyPatch, result: dict[str, Any]) -> list[dict[str, Any]]:
    """Point `sc._server` at a node that answers every getEvents with `result`.

    Returns the list each request's params and `_server` kwargs are appended
    to, so a test can see what went on the wire and which server sent it.
    """
    seen: list[dict[str, Any]] = []

    def answer(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "getEvents"
        seen.append(params)
        return copy.deepcopy(result)

    server = WireServer(answer)

    def fake_server(**kw: Any) -> WireServer:
        seen.append({"_server": kw})
        return server

    monkeypatch.setattr(sc, "_server", fake_server)
    return seen


def _charged_filter() -> list[EventFilter]:
    return [
        EventFilter(
            type=EventFilterType.CONTRACT,
            contractIds=[ESCROW_V2],
            topics=[[sc.sym("charged").to_xdr(), "*"]],
        )
    ]


def _read(**kw: Any) -> GetEventsResponse:
    return sc.get_events_page(start_ledger=6_198_000, end_ledger=6_208_000, filters=_charged_filter(), **kw)


def test_rpc30_page_without_success_flag_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    result = recorded(PAGE)
    assert result["events"] and not any(FLAG in e for e in result["events"])  # the shape RPC 30 sends
    _serve(monkeypatch, result)

    page = _read(limit=1_000)

    assert len(page.events) == 16
    first = page.events[0]
    assert (first.ledger, first.id, first.contract_id) == (6_198_014, "0026620267430187008-0000000001", ESCROW_V2)
    assert first.transaction_hash == "975e9765bda512cb25e565f8d6fee9efc4d23b381ef8325d763d012ddcabb61d"
    assert first.ledger_close_at.isoformat() == "2026-12-11T18:28:41+00:00"
    assert [scval.to_native(t) for t in first.topic] == ["charged", "agt_09l5"]
    receipt, auth, amount, job = scval.to_native(first.value)
    assert (amount, bytes(job).hex()) == (240_000, "140a79f9ee5b495f6b0a4e68012320c8")
    assert first.in_successful_contract_call is None  # absent on the wire, so unknown rather than guessed
    assert (page.latest_ledger, page.oldest_ledger) == (6_288_425, 6_167_466)
    assert (page.latest_Ledger_close_time, page.oldest_ledger_close_time) == (1_797_465_779, 1_796_860_980)
    assert page.cursor == "0026660936475475967-4294967295"


def test_the_page_charges_the_agent_the_settlement_scan_looks_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """agt_02k2's three team-funded charges on the page: the agent whose
    live settlement read came back empty while the chain held its charges."""
    _serve(monkeypatch, recorded(PAGE))

    page = _read(limit=1_000)

    mine = [e for e in page.events if scval.to_native(e.topic[1]) == "agt_02k2"]
    assert [scval.to_native(e.value)[2] for e in mine] == [180_000, 180_000, 180_000]


def test_the_request_is_the_sdks_own_on_the_read_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same server, same request as `SorobanServer.get_events`: the thread-local
    read profile (5 s, no retry, the SDK's User-Agent) and the JSON-RPC params
    the SDK serialises. Only the response model differs."""
    seen = _serve(monkeypatch, events_page([], latest=10, oldest=1, latest_close=50, oldest_close=5))

    _read(limit=1_000)

    server_kwargs, params = seen
    assert server_kwargs == {"_server": {}}
    assert params["startLedger"] == 6_198_000
    assert params["endLedger"] == 6_208_000
    assert params["pagination"] == {"cursor": None, "limit": 1_000}
    assert params["filters"] == [
        {"type": "contract", "contractIds": [ESCROW_V2], "topics": [[sc.sym("charged").to_xdr(), "*"]]}
    ]


def test_a_cursor_page_sends_no_ledger_range(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _serve(monkeypatch, events_page([], latest=10, oldest=1, latest_close=50, oldest_close=5))

    sc.get_events_page(filters=_charged_filter(), cursor="0026660936475475967-4294967295", limit=200)

    params = seen[-1]
    assert (params["startLedger"], params["endLedger"]) == (None, None)
    assert params["pagination"] == {"cursor": "0026660936475475967-4294967295", "limit": 200}


def test_a_page_that_still_carries_the_flag_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    """An older node still sends the flag; its value is kept, not dropped."""
    result = recorded(PAGE)
    for event in result["events"]:
        event[FLAG] = True
    _serve(monkeypatch, result)

    page = _read(limit=1_000)

    assert len(page.events) == 16
    assert all(e.in_successful_contract_call is True for e in page.events)


def test_an_empty_page_reads_exactly_as_the_sdk_reads_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scans' probes and most of their pages are empty, and the SDK always
    read those. The reader must answer them identically."""
    result = {**recorded(PAGE), "events": []}
    _serve(monkeypatch, result)

    page = _read(limit=1)

    assert page.model_dump() == GetEventsResponse.model_validate(result).model_dump()
    assert page.events == []


@pytest.mark.parametrize("bad", ["missing", None, 7], ids=["missing", "null", "not_a_string"])
def test_an_event_without_a_transaction_hash_still_fails_the_page(monkeypatch: pytest.MonkeyPatch, bad: Any) -> None:
    """Tolerance stops at the flag. An event with no usable `txHash` must still
    fail the whole page, because `settlement_svc` reports such a page as
    unreadable instead of handing out entries with no transaction to open."""
    result = recorded(PAGE)
    if bad == "missing":
        del result["events"][3]["txHash"]
    else:
        result["events"][3]["txHash"] = bad
    _serve(monkeypatch, result)

    with pytest.raises(pydantic.ValidationError, match="txHash"):
        _read(limit=1_000)


@pytest.mark.parametrize(
    "field",
    ["type", "ledger", "ledgerClosedAt", "contractId", "id", "topic", "value", "operationIndex", "transactionIndex"],
)
def test_every_other_event_field_stays_required(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    result = recorded(PAGE)
    del result["events"][0][field]
    _serve(monkeypatch, result)

    with pytest.raises(pydantic.ValidationError, match=field):
        _read(limit=1_000)


@pytest.mark.parametrize(
    ("field", "bad"),
    [("ledger", "not-a-ledger"), ("topic", "not-a-list"), ("value", None), ("id", None)],
)
def test_event_fields_keep_their_types(monkeypatch: pytest.MonkeyPatch, field: str, bad: Any) -> None:
    result = recorded(PAGE)
    result["events"][0][field] = bad
    _serve(monkeypatch, result)

    with pytest.raises(pydantic.ValidationError, match=field):
        _read(limit=1_000)


@pytest.mark.parametrize("field", ["latestLedger", "oldestLedger", "cursor"])
def test_the_page_envelope_stays_required(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    result = recorded(PAGE)
    del result[field]
    _serve(monkeypatch, result)

    with pytest.raises(pydantic.ValidationError, match=field):
        _read(limit=1_000)
