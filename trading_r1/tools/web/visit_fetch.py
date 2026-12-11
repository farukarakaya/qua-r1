# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Fetch/parsing helpers for the `visit` tool.

This module owns network retrieval and native HTML/PDF text extraction. The
tool-facing module keeps orchestration and rendering concerns separate.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from trading_r1.state.runtime_config import runtime_config


@dataclass
class FetchedPage:
    """Raw fetched page text or a fetch failure reason."""

    url: str
    text: str
    ok: bool
    error: str | None = None
    pages: tuple[str, ...] | None = None


Fetcher = Callable[[str], Awaitable[FetchedPage]]

# Native HTML/PDF parsers (lxml via trafilatura, pdfplumber) are CPU-bound C
# extensions that corrupt the heap when run in parallel threads. Serialize every
# parse through one dedicated worker while network fetches stay concurrent.
_PARSE_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="tr1-parse")
_PARSE_TIMEOUT_S = 25.0
_PARSE_QUEUE_S = 120.0  # the longest a parse waits for the worker
# A parse that runs past its limit cannot be interrupted: the caller stops waiting but the worker
# stays on it until it returns. Pages are capped by fetch.max_body_bytes/max_pdf_bytes before they
# reach it, which bounds the input such a parse can be given.

_PDF_PATH_HINTS = ("/bildirimpdf/", "/api/file/download/")


def is_pdf_url(url: str) -> bool:
    """True when the URL path looks like a direct PDF or KAP PDF attachment download."""
    path = urlsplit(url).path.lower()
    return path.endswith(".pdf") or any(hint in path for hint in _PDF_PATH_HINTS)


_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_FETCH_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
_RETRY_STATUS = frozenset({403, 408, 425, 429, 500, 502, 503, 504})


async def _parse[T](fn: Callable[..., T], *args: object, timeout: float = _PARSE_TIMEOUT_S) -> T:
    """Run a native parser on the single parse worker. The parse's time limit starts when it
    starts, not while it waits behind other runs' parses (concurrent runs share the worker);
    the wait itself is bounded separately."""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()

    def run() -> T:
        loop.call_soon_threadsafe(started.set)
        return fn(*args)

    job = loop.run_in_executor(_PARSE_POOL, run)
    try:
        await asyncio.wait_for(started.wait(), timeout=_PARSE_QUEUE_S)
    except TimeoutError:
        job.cancel()  # still queued: it never runs
        raise
    return await asyncio.wait_for(job, timeout=timeout)


def _extract_pdf_pages(content: bytes) -> tuple[str, ...]:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        return tuple((page.extract_text() or "").strip() for page in pdf.pages)


def _format_pdf_text(pages: tuple[str, ...]) -> str:
    return "\n\n".join(f"[Page {i}]\n{text}" for i, text in enumerate(pages, 1) if text)


class BlockedAddressError(Exception):
    """The page is on this machine or a private network: not a public page to read."""


_pin_public_fetches: ContextVar[bool] = ContextVar("tr1_pin_public_fetches", default=False)


@contextlib.contextmanager
def pin_public_fetches() -> Iterator[None]:
    """Require the hosted run to connect only to validated public addresses."""
    token = _pin_public_fetches.set(True)
    try:
        yield
    finally:
        _pin_public_fetches.reset(token)


def _non_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global


async def _public_only(request: httpx.Request) -> None:
    """Request hook, run for the first request and for every redirect: refuse a host that is, or
    resolves to, a loopback, private, link-local or otherwise non-public address. (A name that
    changes its answer between this check and the request is not caught.)"""
    host = request.url.host
    try:
        addresses = [host] if _is_ip(host) else await _resolve(host)
    except OSError:
        return  # unresolvable: the request fails by itself
    if any(_non_public(a) for a in addresses):
        raise BlockedAddressError(host)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    return True


async def _resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


class _PublicTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        # A pinned connection must not be reused for a different DNS name at the same IP.
        self._transport = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        try:
            addresses = [host] if _is_ip(host) else await _resolve(host)
        except OSError as exc:
            raise httpx.ConnectError("Could not resolve public address.", request=request) from exc
        if not addresses or any(_non_public(address) for address in addresses):
            raise BlockedAddressError(host)
        last_error: httpx.TransportError | None = None
        for address in dict.fromkeys(addresses):
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return await self._transport.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
        raise httpx.ConnectError(
            "Could not connect to public address.", request=request
        ) from last_error

    async def aclose(self) -> None:
        await self._transport.aclose()


async def _fetch_once(url: str, timeout: float) -> FetchedPage:
    """One GET -> extracted text; retryable failures carry a ``retryable:`` prefix."""
    import trafilatura

    fetch_cfg = runtime_config().fetch
    pinned = _pin_public_fetches.get()
    try:
        async with asyncio.timeout(timeout):
            async with (
                httpx.AsyncClient(
                    follow_redirects=True,
                    timeout=timeout,
                    headers=_FETCH_HEADERS,
                    event_hooks=None if pinned else {"request": [_public_only]},
                    transport=_PublicTransport() if pinned else None,
                    trust_env=not pinned,
                ) as client,
                client.stream("GET", url) as resp,
            ):
                if resp.status_code in _RETRY_STATUS:
                    return FetchedPage(
                        url=url, text="", ok=False, error=f"retryable:HTTP {resp.status_code}"
                    )
                ctype = resp.headers.get("content-type", "").lower()
                is_pdf = "pdf" in ctype or is_pdf_url(url)
                max_bytes = fetch_cfg.max_pdf_bytes if is_pdf else fetch_cfg.max_body_bytes
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if not is_pdf and len(body) >= 5 and body[:5] == b"%PDF-":
                        is_pdf = True
                        max_bytes = fetch_cfg.max_pdf_bytes
                    if len(body) > max_bytes:
                        return FetchedPage(url=url, text="", ok=False, error="page too large")
                encoding = resp.encoding or "utf-8"
        if is_pdf:
            pages = await _parse(
                _extract_pdf_pages, bytes(body), timeout=fetch_cfg.pdf_parse_timeout_s
            )
            text = _format_pdf_text(pages).strip()
            if not text:
                return FetchedPage(
                    url=url,
                    text="",
                    ok=False,
                    error="PDF has no extractable text (likely scanned images)",
                )
            return FetchedPage(url=url, text=text, ok=True, pages=pages)
        text = await _parse(
            trafilatura.extract,
            body.decode(encoding, errors="replace"),
            timeout=fetch_cfg.parse_timeout_s,
        )
        text = (text or "").strip()
        if not text:
            return FetchedPage(url=url, text="", ok=False, error="retryable:no extractable content")
        return FetchedPage(url=url, text=text, ok=True)
    except BlockedAddressError:
        return FetchedPage(url=url, text="", ok=False, error="not a public address")
    except Exception as exc:  # noqa: BLE001  # surfaced as a failed page, never raised
        return FetchedPage(
            url=url, text="", ok=False, error=f"retryable:{type(exc).__name__}: {exc}"
        )


def _settled(page: FetchedPage) -> FetchedPage:
    """The page as the caller sees it: a failure no longer carries the ``retryable:`` marker."""
    if not page.ok and (page.error or "").startswith("retryable:"):
        return FetchedPage(url=page.url, text="", ok=False, error=page.error[len("retryable:") :])
    return page


async def quick_fetch(url: str, *, timeout: float | None = None) -> FetchedPage:
    """Single-attempt fetch for quick search-result readability validation."""
    return _settled(await _fetch_once(url, timeout or runtime_config().fetch.quick_timeout_s))


async def http_fetch(url: str, *, timeout: float | None = None) -> FetchedPage:
    """Default fetcher: HTTP GET -> extracted text, retrying transient failures."""
    page = FetchedPage(url=url, text="", ok=False, error="no attempt")
    fetch = runtime_config().fetch
    for attempt in range(fetch.attempts):
        page = await _fetch_once(url, timeout or fetch.timeout_s)
        if page.ok or not (page.error or "").startswith("retryable:"):
            break
        if attempt < fetch.attempts - 1:
            await asyncio.sleep(fetch.backoff_s * (attempt + 1))
    return _settled(page)
