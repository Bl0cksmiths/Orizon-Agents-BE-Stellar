"""The SEP-1 ownership proof (OD-B10): the bound wallet is listed in the endpoint domain's stellar.toml.

The fetch goes through the same pin a dispatch does (`_PinnedAddressTransport`:
resolve, judge every address, dial the judged one), asks for identity encoding
only, follows no redirect, reads at most 100 KiB, and is bounded by ONE
deadline over request, read and close — so a server trickling a byte at a time
cannot hold a probe open (D-7). Hermetic: DNS is stubbed and every answer is in
process. Every G-address here is `Keypair.random()`.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from stellar_sdk import Keypair

from app.agents.workers import external_http as eh
from app.services import stellar_toml
from app.services.endpoint_policy import EndpointPolicyError

SECRET = "s3cr3t-toml-token"
URL = f"https://agent.example:8443/run?token={SECRET}"
PUBLIC_V4 = "93.184.216.34"
OWNER = Keypair.random().public_key
STRANGER = Keypair.random().public_key


@pytest.fixture(autouse=True)
def pinned_dns(monkeypatch) -> list[str]:
    asked: list[str] = []

    async def _resolve(host: str) -> tuple[str, ...]:
        asked.append(host)
        return (PUBLIC_V4,)

    monkeypatch.setattr(eh, "resolve_checked_addresses", _resolve)
    return asked


def _serve(monkeypatch, handler: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    """Answer the toml fetch in process, under the real pin; return the requests it saw."""
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(stellar_toml, "_inner_transport", lambda: httpx.MockTransport(_record))
    return seen


def _toml(*accounts: str) -> str:
    listed = ", ".join(f'"{a}"' for a in accounts)
    return f'VERSION = "2.7.0"\nNETWORK_PASSPHRASE = "Test SDF Network ; September 2015"\nACCOUNTS = [{listed}]\n'


def _check(url: str = URL, owner: str = OWNER) -> dict:
    return asyncio.run(stellar_toml.verify_owner_listed(url, owner))


# ── the proof itself ────────────────────────────────────────────


def test_an_owner_listed_in_accounts_passes(monkeypatch):
    _serve(monkeypatch, lambda _r: httpx.Response(200, text=_toml(STRANGER, OWNER)))

    assert _check() == {"ok": True, "rule": None}


def test_an_owner_absent_from_accounts_fails_owner_not_listed(monkeypatch):
    _serve(monkeypatch, lambda _r: httpx.Response(200, text=_toml(STRANGER)))

    assert _check() == {"ok": False, "rule": "owner_not_listed"}


@pytest.mark.parametrize("body", ['VERSION = "2.7.0"\n', "ACCOUNTS = []\n", 'ACCOUNTS = "not a list"\n'])
def test_a_toml_without_an_accounts_list_proves_nothing(monkeypatch, body):
    _serve(monkeypatch, lambda _r: httpx.Response(200, text=body))

    assert _check() == {"ok": False, "rule": "toml_not_found"}


def test_the_fetch_asks_the_endpoint_host_on_the_default_port(monkeypatch, pinned_dns):
    seen = _serve(monkeypatch, lambda _r: httpx.Response(200, text=_toml(OWNER)))

    _check()

    (request,) = seen
    assert pinned_dns == ["agent.example"]
    # SEP-1 lives at the domain: the endpoint's port, path and query are ignored.
    assert request.url.path == "/.well-known/stellar.toml"
    assert request.url.port is None
    assert request.url.query == b""
    assert request.url.host == PUBLIC_V4
    assert request.headers["Host"] == "agent.example"
    assert request.headers["Accept-Encoding"] == "identity"
    assert request.extensions["sni_hostname"] == "agent.example"


# ── every way the fetch can fail ────────────────────────────────


def test_a_404_is_toml_not_found(monkeypatch):
    _serve(monkeypatch, lambda _r: httpx.Response(404))

    assert _check() == {"ok": False, "rule": "toml_not_found"}


@pytest.mark.parametrize("status", [500, 503, 403, 429])
def test_any_other_error_status_is_toml_unreachable(monkeypatch, status):
    _serve(monkeypatch, lambda _r: httpx.Response(status))

    assert _check() == {"ok": False, "rule": "toml_unreachable"}


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_refused_and_never_followed(monkeypatch, status):
    seen = _serve(
        monkeypatch, lambda _r: httpx.Response(status, headers={"Location": "http://169.254.169.254/stellar.toml"})
    )

    assert _check() == {"ok": False, "rule": "toml_redirect"}
    assert len(seen) == 1


def test_a_toml_over_100_kib_is_refused(monkeypatch):
    big = _toml(OWNER) + "#" * (stellar_toml.TOML_MAX_BYTES + 1)
    _serve(monkeypatch, lambda _r: httpx.Response(200, text=big))

    assert stellar_toml.TOML_MAX_BYTES == 100 * 1024
    assert _check() == {"ok": False, "rule": "toml_too_large"}


def test_a_declared_length_over_the_cap_is_refused_before_reading(monkeypatch):
    async def _never() -> AsyncIterator[bytes]:
        raise AssertionError("the body was read")
        yield b""  # pragma: no cover

    _serve(
        monkeypatch,
        lambda _r: httpx.Response(
            200, headers={"Content-Length": str(stellar_toml.TOML_MAX_BYTES + 1)}, stream=_Trickle(_never())
        ),
    )

    assert _check() == {"ok": False, "rule": "toml_too_large"}


@pytest.mark.parametrize("body", ["ACCOUNTS = [", "<html>parked</html>", "\xff\xfe"])
def test_an_unparseable_toml_is_toml_invalid(monkeypatch, body):
    _serve(monkeypatch, lambda _r: httpx.Response(200, content=body.encode("latin-1")))

    assert _check() == {"ok": False, "rule": "toml_invalid"}


@pytest.mark.parametrize("coding", ["gzip", "br", "deflate"])
def test_a_compressed_toml_is_refused(monkeypatch, coding):
    async def _compressed() -> AsyncIterator[bytes]:
        yield b"\x1f\x8b"

    # Streamed, as off a socket: an in-process body would be decoded on construction.
    _serve(
        monkeypatch,
        lambda _r: httpx.Response(200, headers={"Content-Encoding": coding}, stream=_Trickle(_compressed())),
    )

    assert _check() == {"ok": False, "rule": "content_coding"}


def test_a_host_resolving_privately_is_refused_before_a_socket(monkeypatch):
    async def _private(host: str) -> tuple[str, ...]:
        raise EndpointPolicyError("non_public_address", f"{host} points at non-public address 10.0.0.5")

    monkeypatch.setattr(eh, "resolve_checked_addresses", _private)
    seen = _serve(monkeypatch, lambda _r: httpx.Response(200, text=_toml(OWNER)))

    assert _check() == {"ok": False, "rule": "endpoint_refused"}
    assert seen == []


@pytest.mark.parametrize("url", ["https://93.184.216.34/run", "https://[2606:2800:220:1::1]/run"])
def test_an_ip_literal_endpoint_has_no_domain_to_prove(monkeypatch, url):
    seen = _serve(monkeypatch, lambda _r: httpx.Response(200, text=_toml(OWNER)))

    assert _check(url) == {"ok": False, "rule": "no_domain"}
    assert seen == []


def test_a_connection_failure_is_toml_unreachable(monkeypatch):
    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _serve(monkeypatch, _refuse)

    assert _check() == {"ok": False, "rule": "toml_unreachable"}


class _Trickle(httpx.AsyncByteStream):
    """A real async body, so the pinned fetch reads it chunk by chunk off the wire."""

    def __init__(self, chunks: AsyncIterator[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def test_a_trickling_server_is_cut_off_by_one_deadline(monkeypatch):
    # D-7: a per-read timeout would let a byte every few seconds run forever.
    monkeypatch.setattr(stellar_toml, "TOML_DEADLINE_SECONDS", 0.3)

    async def _drip() -> AsyncIterator[bytes]:
        while True:
            yield b"#"
            await asyncio.sleep(0.05)

    stream = _Trickle(_drip())
    _serve(monkeypatch, lambda _r: httpx.Response(200, stream=stream))

    started = time.monotonic()
    result = _check()

    assert result == {"ok": False, "rule": "toml_timeout"}
    assert stream.closed is True
    assert time.monotonic() - started < 3


def test_a_streamed_toml_within_the_cap_is_read_and_closed(monkeypatch):
    async def _two_chunks() -> AsyncIterator[bytes]:
        text = _toml(OWNER).encode()
        yield text[:10]
        yield text[10:]

    stream = _Trickle(_two_chunks())
    _serve(monkeypatch, lambda _r: httpx.Response(200, stream=stream))

    assert _check() == {"ok": True, "rule": None}
    assert stream.closed is True


# ── what it stores, logs and imports ────────────────────────────


def test_every_rule_returned_is_in_the_closed_vocabulary(monkeypatch):
    for status in (404, 500, 302):
        _serve(monkeypatch, lambda _r, s=status: httpx.Response(s))
        assert _check()["rule"] in stellar_toml.TOML_RULES


def test_the_fetch_logs_and_returns_nothing_that_names_the_endpoint(monkeypatch, caplog):
    _serve(monkeypatch, lambda _r: httpx.Response(500))

    with caplog.at_level("DEBUG"):
        result = _check()

    assert SECRET not in caplog.text
    assert SECRET not in str(result)
    assert "/run" not in caplog.text


def test_the_module_imports_without_aiohttp():
    # stellar_sdk's default async client is aiohttp, which is not installed.
    # Importing the SEP-1 helper must not need it: we pass our own client.
    root = Path(__file__).resolve().parents[1]
    code = "import sys; sys.modules['aiohttp'] = None; import app.services.stellar_toml; print('ok')"
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "ok", out.stderr[-2000:]
