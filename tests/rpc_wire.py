"""Soroban RPC served off a scripted wire, so tests keep the SDK's response validation.

A fake that stands in for `SorobanServer.get_events` and hands back pre-built
`EventInfo` objects never runs the model that parses a node's answer. That is
how testnet RPC 30 dropping `inSuccessfulContractCall` reached production with
CI green: the fakes carried the field, the node no longer did, and the scan
read every real page as unreadable.

`WireServer` is a REAL `SorobanServer` with only its HTTP client replaced. A
test answers each JSON-RPC method with the `result` dict a node would put on
the wire; everything above the socket — the SDK's envelope parsing and the
response model the app picks — runs exactly as it does in production. An
exception raised while answering reaches the caller where a dropped connection
would, and an `RpcError` raised there goes back as the JSON-RPC `error` a
node answers with (the SDK then raises `SorobanRpcErrorResponse`).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

from stellar_sdk import SorobanServer
from stellar_sdk.client.base_sync_client import BaseSyncClient
from stellar_sdk.client.response import Response

FIXTURES = Path(__file__).parent / "fixtures" / "rpc"

Answer = Callable[[str, dict[str, Any]], dict[str, Any]]


class RpcError(Exception):
    """Raised by an answer to send a JSON-RPC `error` instead of a `result`.

    The node refuses a request this way, never with an HTTP status: a stale
    getEvents cursor comes back as code -32600, "startLedger must be within
    the ledger range: <oldest> - <latest>", on a 200.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def recorded(name: str) -> dict[str, Any]:
    """A recorded node answer from `tests/fixtures/rpc`, its JSON-RPC `result` only."""
    result: dict[str, Any] = json.loads((FIXTURES / name).read_text())["result"]
    return result


def wire_event(
    *,
    ledger: int,
    contract_id: str,
    event_id: str,
    topic: list[str],
    value: str,
    tx_hash: str,
    closed_at: str = "2026-12-11T18:28:41Z",
    operation_index: int = 0,
    transaction_index: int = 0,
) -> dict[str, Any]:
    """One getEvents event in the shape RPC 30 sends: no `inSuccessfulContractCall`."""
    return {
        "type": "contract",
        "ledger": ledger,
        "ledgerClosedAt": closed_at,
        "contractId": contract_id,
        "id": event_id,
        "operationIndex": operation_index,
        "transactionIndex": transaction_index,
        "txHash": tx_hash,
        "topic": topic,
        "value": value,
    }


def events_page(
    events: list[dict[str, Any]],
    *,
    latest: int,
    oldest: int,
    latest_close: int,
    oldest_close: int,
    cursor: str = "",
) -> dict[str, Any]:
    """A getEvents `result`. The node sends the two close times as strings."""
    return {
        "events": events,
        "cursor": cursor,
        "latestLedger": latest,
        "oldestLedger": oldest,
        "latestLedgerCloseTime": str(latest_close),
        "oldestLedgerCloseTime": str(oldest_close),
    }


class _Wire(BaseSyncClient):
    """The HTTP client a `WireServer` posts through: JSON-RPC in, the scripted result out."""

    def __init__(self, answer: Answer) -> None:
        self._answer = answer

    def post(
        self,
        url: str,
        data: dict[str, str] | None = None,
        json_data: dict[str, Any] | None = None,
    ) -> Response:
        assert json_data is not None, "Soroban RPC is JSON-RPC: every request carries a body"
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": json_data["id"]}
        try:
            body["result"] = self._answer(json_data["method"], json_data.get("params") or {})
        except RpcError as e:
            body["error"] = {"code": e.code, "message": e.message}
        return Response(200, json.dumps(body), {"Content-Type": "application/json"}, url)

    def get(self, url: str, params: dict[str, str] | None = None) -> Response:
        raise AssertionError("Soroban RPC is JSON-RPC over POST; nothing GETs it")

    def stream(self, url: str, params: dict[str, str] | None = None) -> Generator[dict[str, Any], None, None]:
        raise AssertionError("Soroban RPC does not stream")

    def close(self) -> None:
        pass


class WireServer(SorobanServer):
    """A real `SorobanServer` whose node is `answer(method, params) -> result`.

    Pass `answer`, or subclass and override `answer`; `params` arrive exactly as
    the SDK serialised them (aliases such as `startLedger`, `pagination`).
    """

    def __init__(self, answer: Answer | None = None) -> None:
        super().__init__("https://rpc.wire.invalid", client=_Wire(answer or self.answer))

    def answer(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError(f"no answer scripted for {method}")
