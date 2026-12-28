"""The error envelope's optional `error.state` (S2-30 for S2-31).

A refusal about an on-chain object may name that object's public state, so
the client can tell its cases apart: `hold_not_held` says whether the hold is
already disputed (a dispute that landed while its submit answer was lost),
released or resolved. Rendered only when the refusal carries one, so every
other error body is unchanged.
"""

from __future__ import annotations

import asyncio
import json

from starlette.requests import Request

from app import main
from app.routers.disputes import _refuse_buyer
from app.security import CodedHTTPException
from app.services.dispute_svc import DisputeError


def body(exc: Exception) -> dict:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    response = asyncio.run(main.http_exception_handler(request, exc))  # type: ignore[arg-type]
    return json.loads(response.body)


def test_a_buyer_refusal_renders_the_hold_state() -> None:
    error = DisputeError("hold_not_held", "this step's payment is disputed, not held", 409, state="disputed")
    rendered = body(_refuse_buyer(error))
    assert rendered["detail"] == "hold_not_held"
    assert rendered["error"]["code"] == "hold_not_held"
    assert rendered["error"]["state"] == "disputed"


def test_released_renders_released() -> None:
    rendered = body(CodedHTTPException(409, "hold_not_held", "released, not held", state="released"))
    assert rendered["error"]["state"] == "released"


def test_no_state_no_key() -> None:
    rendered = body(_refuse_buyer(DisputeError("not_the_payer", "only the buyer", 403)))
    assert "state" not in rendered["error"]
