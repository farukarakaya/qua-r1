# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Graphical browser retrieval for article analysis; article bodies stay transient."""

from __future__ import annotations

import asyncio
import shutil
from contextlib import AsyncExitStack, suppress
from types import TracebackType
from typing import Any
from urllib.parse import urljoin

import httpx
from playwright.async_api import BrowserContext, CDPSession, Error, Page, Route, async_playwright
from playwright.async_api import TimeoutError as BrowserTimeoutError

from trading_r1.contract.spec import ToolError
from trading_r1.tools.web.visit_fetch import BlockedAddressError, _public_only

_ARTICLE_BODY = '[class*="article_WYSIWYG"], [data-test="article-body"], article'
_FETCH_TIMEOUT_S = 45
_STARTUP_ERROR = (
    "Article browser could not start. Install Chromium and provide a graphical display."
)


class ArticleBrowser:
    """Share one isolated graphical browser across a crawl, opening one page per article."""

    def __init__(self) -> None:
        self._resources = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._context: BrowserContext | None = None
        self._pages: set[Page] = set()
        self._startup_failed = False

    async def __aenter__(self) -> ArticleBrowser:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._resources.aclose()

    async def _get_context(self) -> BrowserContext:
        async with self._lock:
            if self._startup_failed:
                raise ToolError(
                    _STARTUP_ERROR,
                    code="wiki_article_fetch_failed",
                )
            if self._context is None:
                try:
                    playwright = await self._resources.enter_async_context(async_playwright())
                    browser = await playwright.chromium.launch(
                        headless=False,
                        executable_path=shutil.which("chromium")
                        or shutil.which("chromium-browser"),
                        args=["--disable-dev-shm-usage"],
                        timeout=30_000,
                    )
                    self._resources.push_async_callback(browser.close)
                    context = await browser.new_context(service_workers="block")
                    self._resources.push_async_callback(context.close)
                    await context.route("**/*", self._route)
                    # WebSockets bypass HTTP routing and are not needed to read articles.
                    await context.route_web_socket("**/*", lambda socket: socket.close())
                    self._context = context
                except (Error, OSError):
                    self._startup_failed = True
                    await self._resources.aclose()
                    raise
                except BaseException:
                    await self._resources.aclose()
                    raise
            return self._context

    async def _route(self, route: Route) -> None:
        # Article text does not require child frames or unsolicited popup navigations.
        if route.request.resource_type == "document" and (
            route.request.frame.parent_frame is not None
            or route.request.frame.page not in self._pages
        ):
            await route.abort("blockedbyclient")
            return
        try:
            target = httpx.URL(route.request.url)
            if target.scheme not in {"http", "https"} or not target.host:
                raise BlockedAddressError("Non-HTTP browser request")
            await _public_only(httpx.Request("GET", target))
        except (BlockedAddressError, httpx.InvalidURL):
            await route.abort("blockedbyclient")
        else:
            await route.continue_()

    @staticmethod
    async def _guard_redirect(session: CDPSession, event: dict[str, Any]) -> None:
        """Check redirect destinations before Chromium follows them outside route handlers."""
        request_id = event["requestId"]
        try:
            if event.get("responseStatusCode") in {301, 302, 303, 307, 308}:
                location = next(
                    (
                        header["value"]
                        for header in event.get("responseHeaders", [])
                        if header["name"].lower() == "location"
                    ),
                    None,
                )
                if location:
                    target = httpx.URL(urljoin(event["request"]["url"], location))
                    if target.scheme not in {"http", "https"} or not target.host:
                        raise BlockedAddressError("Invalid redirect destination")
                    await _public_only(httpx.Request("GET", target))
            await session.send("Fetch.continueResponse", {"requestId": request_id})
        except (BlockedAddressError, httpx.InvalidURL, ValueError):
            with suppress(Error):
                await session.send(
                    "Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}
                )
        except Error:
            pass  # The article page can close while a subresource response is paused.

    async def fetch(self, url: str) -> str:
        page: Page | None = None
        try:
            async with asyncio.timeout(_FETCH_TIMEOUT_S):
                target = httpx.URL(url)
                if target.scheme not in {"http", "https"} or not target.host:
                    raise ToolError(
                        "Article URL must be a public HTTP or HTTPS address.",
                        code="wiki_article_fetch_failed",
                    )
                await _public_only(httpx.Request("GET", target))
                context = await self._get_context()
                page = await context.new_page()
                self._pages.add(page)
                page.on("popup", lambda popup: popup.close())
                session = await context.new_cdp_session(page)
                session.on(
                    "Fetch.requestPaused", lambda event: self._guard_redirect(session, event)
                )
                await session.send(
                    "Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Response"}]}
                )
                response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                if response is None or response.status >= 400:
                    status = f"HTTP {response.status}" if response else "no response"
                    raise ToolError(
                        f"Article browser returned {status}.", code="wiki_article_fetch_failed"
                    )
                body = await page.locator(_ARTICLE_BODY).first.inner_text(timeout=15_000)
                if not body.strip():
                    raise ToolError("The article is empty.", code="wiki_article_fetch_failed")
                return body.strip()
        except (TimeoutError, BrowserTimeoutError) as exc:
            raise ToolError("Article browser timed out.", code="wiki_article_fetch_failed") from exc
        except (Error, BlockedAddressError, httpx.InvalidURL) as exc:
            message = (
                _STARTUP_ERROR
                if self._startup_failed
                else "Article browser could not read the public article page."
            )
            raise ToolError(message, code="wiki_article_fetch_failed") from exc
        finally:
            if page is not None:
                self._pages.discard(page)
                with suppress(Error, TimeoutError):
                    async with asyncio.timeout(5):
                        await page.close()
