"""The SEP-1 ownership proof: is the bound wallet listed in the endpoint domain's stellar.toml?

OD-B10. Binding proves the wallet signed for the agent; it does not prove the
wallet's holder controls the DOMAIN the endpoint is served from. SEP-1 is the
Stellar ecosystem's own answer to that: a domain publishes
`https://{domain}/.well-known/stellar.toml`, and its `ACCOUNTS` list names the
accounts it vouches for. The admission probe reads it once per probe.

The fetch goes through `stellar_sdk.sep.stellar_toml.fetch_stellar_toml_async`
with our own client, `PinnedTomlClient`, never the SDK's default (aiohttp, not
installed here, and unpinned). That client is the dispatch path's safety in
miniature:

  * the SAME pin as a dispatch (`_PinnedAddressTransport`): every resolved
    address judged, the judged address dialled, SNI and Host kept on the name;
  * no redirect followed (a 3xx is `toml_redirect`);
  * identity encoding only, refused before a byte is read otherwise;
  * at most TOML_MAX_BYTES, counted as received;
  * ONE deadline over request, read and close (D-7), so a server trickling a
    byte at a time cannot hold the probe open the way a per-read timeout lets
    it.

Nothing here logs or returns the endpoint URL. The domain is the endpoint's
host; its port, path and query (where an operator may keep a token) are
dropped before the fetch.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import AsyncGenerator
from typing import Any

import httpx
import tomllib
from stellar_sdk.client.base_async_client import BaseAsyncClient
from stellar_sdk.client.response import Response
from stellar_sdk.sep.exceptions import StellarTomlNotFoundError
from stellar_sdk.sep.stellar_toml import fetch_stellar_toml_async

from ..agents.workers.external_http import _PinnedAddressTransport, _unacceptable_coding
from .endpoint_policy import EndpointPolicyError

logger = logging.getLogger(__name__)

# D-6: a stellar.toml is a few KiB; 100 KiB is generous and still bounded.
TOML_MAX_BYTES = 100 * 1024
# The whole fetch: connect, request, read and close, under one clock.
TOML_DEADLINE_SECONDS = 5.0
_USER_AGENT = "orizon-admission/1"

# The closed vocabulary of reasons the proof fails. A probe record and the
# operator's readiness view show the rule, so it is what an operator fixes.
TOML_RULES: frozenset[str] = frozenset(
    {
        "no_domain",
        "endpoint_refused",
        "toml_not_found",
        "toml_unreachable",
        "toml_redirect",
        "toml_too_large",
        "toml_invalid",
        "toml_timeout",
        "content_coding",
        "owner_not_listed",
    }
)


class TomlFetchError(Exception):
    """The stellar.toml could not be fetched or read. `rule` is in TOML_RULES; the message names no URL."""

    def __init__(self, rule: str) -> None:
        if rule not in TOML_RULES:
            raise ValueError(f"unknown stellar.toml rule {rule!r}")
        super().__init__(rule)
        self.rule = rule


def _inner_transport() -> httpx.AsyncBaseTransport:
    """The socket transport under the pin. A seam: tests answer in process here."""
    return httpx.AsyncHTTPTransport()


class PinnedTomlClient(BaseAsyncClient):
    """The stellar_sdk async client contract, served over the dispatch pin. GET only."""

    def __init__(self, deadline_seconds: float | None = None) -> None:
        self._deadline = TOML_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
        self._transport = _PinnedAddressTransport(_inner_transport())

    async def get(self, url: str, params: dict[str, str] | None = None) -> Response:
        try:
            return await asyncio.wait_for(self._get(url), self._deadline)
        except TimeoutError:
            raise TomlFetchError("toml_timeout") from None

    async def _get(self, url: str) -> Response:
        request = httpx.Request(
            "GET",
            url,
            headers={"Accept-Encoding": "identity", "User-Agent": _USER_AGENT, "Accept": "text/plain, */*"},
        )
        try:
            resp = await self._transport.handle_async_request(request)
        except EndpointPolicyError:
            raise TomlFetchError("endpoint_refused") from None
        except httpx.HTTPError:
            raise TomlFetchError("toml_unreachable") from None
        try:
            status = resp.status_code
            if 300 <= status < 400:
                raise TomlFetchError("toml_redirect")
            if status == 404:
                raise TomlFetchError("toml_not_found")
            if status // 100 != 2:
                raise TomlFetchError("toml_unreachable")
            if _unacceptable_coding(resp.headers.get("content-encoding", "")):
                raise TomlFetchError("content_coding")
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > TOML_MAX_BYTES:
                raise TomlFetchError("toml_too_large")
            body = bytearray()
            # An in-process response arrives already read; a socket's does not.
            chunks = resp.aiter_bytes() if resp.is_stream_consumed else resp.aiter_raw()
            try:
                async for chunk in chunks:
                    body += chunk
                    if len(body) > TOML_MAX_BYTES:
                        raise TomlFetchError("toml_too_large")
            except httpx.HTTPError:
                raise TomlFetchError("toml_unreachable") from None
            try:
                text = bytes(body).decode("utf-8")
            except UnicodeDecodeError:
                raise TomlFetchError("toml_invalid") from None
            return Response(status, text, dict(resp.headers), url)
        finally:
            await resp.aclose()

    async def post(
        self, url: str, data: dict[str, str] | None = None, json_data: dict[str, Any] | None = None
    ) -> Response:
        raise NotImplementedError("the stellar.toml client only reads")

    def stream(self, url: str, params: dict[str, str] | None = None) -> AsyncGenerator[dict[str, Any], None]:
        raise NotImplementedError("the stellar.toml client only reads")

    async def close(self) -> None:
        await self._transport.aclose()


def _domain_of(endpoint_url: str) -> str | None:
    """The endpoint's host in ASCII form, or None for an IP literal or a hostless URL."""
    try:
        host = httpx.URL(endpoint_url).raw_host.decode("ascii").rstrip(".").lower()
    except (httpx.InvalidURL, UnicodeDecodeError):
        return None
    if not host:
        return None
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return host
    return None


async def verify_owner_listed(endpoint_url: str, owner: str) -> dict[str, Any]:
    """The `stellar_toml` check: `{"ok": bool, "rule": str | None}`. Never raises for a domain's failure."""
    domain = _domain_of(endpoint_url)
    if domain is None:
        return {"ok": False, "rule": "no_domain"}
    client = PinnedTomlClient()
    rule: str | None
    try:
        data = await fetch_stellar_toml_async(domain, client=client)
    except TomlFetchError as err:
        rule = err.rule
    except StellarTomlNotFoundError:  # pragma: no cover — our client raises first on a 404
        rule = "toml_not_found"
    except tomllib.TOMLDecodeError:
        rule = "toml_invalid"
    else:
        accounts = data.get("ACCOUNTS")
        if not isinstance(accounts, list) or not accounts:
            rule = "toml_not_found"
        elif owner in {a.strip() for a in accounts if isinstance(a, str)}:
            rule = None
        else:
            rule = "owner_not_listed"
    finally:
        await client.close()
    if rule is not None:
        logger.info("admission: stellar.toml proof failed rule=%s", rule)
    return {"ok": rule is None, "rule": rule}
