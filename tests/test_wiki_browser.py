# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import Error

from trading_r1.contract.spec import ToolError
from trading_r1.saas.wiki.browser import ArticleBrowser
from trading_r1.tools.web.visit_fetch import _public_only as _real_public_only


class ArticleBrowserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = Mock(
            goto=AsyncMock(return_value=Mock(status=200)),
            close=AsyncMock(),
        )
        self.page.locator.return_value.first.inner_text = AsyncMock(
            return_value=" Full article body. "
        )
        self.context = Mock(
            new_page=AsyncMock(return_value=self.page),
            new_cdp_session=AsyncMock(return_value=Mock(send=AsyncMock())),
            route=AsyncMock(),
            route_web_socket=AsyncMock(),
            close=AsyncMock(),
        )
        self.browser = Mock(new_context=AsyncMock(return_value=self.context), close=AsyncMock())
        self.playwright = Mock(chromium=Mock(launch=AsyncMock(return_value=self.browser)))
        manager = AsyncMock()
        manager.__aenter__.return_value = self.playwright
        self.manager = manager
        self.patch_playwright = patch(
            "trading_r1.saas.wiki.browser.async_playwright", return_value=manager
        )
        self.patch_public = patch(
            "trading_r1.saas.wiki.browser._public_only", new_callable=AsyncMock
        )
        self.patch_playwright.start()
        self.patch_public.start()
        self.addCleanup(self.patch_playwright.stop)
        self.addCleanup(self.patch_public.stop)

    async def test_shares_graphical_browser_and_closes_pages_and_resources(self):
        async with ArticleBrowser() as reader:
            for _ in range(2):
                self.assertEqual(
                    await reader.fetch("https://news.test/story"), "Full article body."
                )
        self.playwright.chromium.launch.assert_awaited_once()
        self.assertFalse(self.playwright.chromium.launch.await_args.kwargs["headless"])
        self.assertEqual(self.page.close.await_count, 2)
        self.context.close.assert_awaited_once()
        self.browser.close.assert_awaited_once()
        self.manager.__aexit__.assert_awaited_once()

    async def test_rejects_failed_or_empty_pages_and_always_closes_them(self):
        async with ArticleBrowser() as reader:
            for status, body in [(403, "Forbidden"), (200, " ")]:
                with self.subTest(status=status):
                    self.page.goto.return_value = Mock(status=status)
                    self.page.locator.return_value.first.inner_text.return_value = body
                    with self.assertRaises(ToolError) as error:
                        await reader.fetch("https://news.test/story")
                    self.assertEqual(error.exception.code, "wiki_article_fetch_failed")
            self.assertEqual(self.page.close.await_count, 2)
        self.assertEqual(self.page.locator.call_count, 1)

    async def test_startup_failure_is_explicit_and_does_not_launch_for_every_article(self):
        self.playwright.chromium.launch.side_effect = Error("Missing display with internal paths")
        async with ArticleBrowser() as reader:
            for _ in range(2):
                with self.assertRaises(ToolError) as error:
                    await reader.fetch("https://news.test/story")
                self.assertIn("graphical display", str(error.exception))
                self.assertNotIn("internal paths", str(error.exception))
        self.playwright.chromium.launch.assert_awaited_once()
        self.manager.__aexit__.assert_awaited_once()

    async def test_timeout_and_cancellation_close_the_article_page(self):
        async with ArticleBrowser() as reader:
            self.page.goto.side_effect = TimeoutError()
            with self.assertRaises(ToolError):
                await reader.fetch("https://news.test/story")
            self.page.goto.side_effect = asyncio.CancelledError()
            with self.assertRaises(asyncio.CancelledError):
                await reader.fetch("https://news.test/story")
        self.assertEqual(self.page.close.await_count, 2)
        self.browser.close.assert_awaited_once()

    async def test_private_redirects_and_subresources_are_blocked(self):
        # Use the real address guard with IP literals so the test never resolves DNS.
        with patch("trading_r1.saas.wiki.browser._public_only", _real_public_only):
            async with ArticleBrowser() as reader:
                with self.assertRaises(ToolError):
                    await reader.fetch("http://127.0.0.1/secret")
                self.playwright.chromium.launch.assert_not_awaited()
                for url in ("http://169.254.169.254/latest/meta-data/", "http://[::1]/secret"):
                    route = Mock(
                        request=Mock(url=url, resource_type="image"),
                        abort=AsyncMock(),
                        continue_=AsyncMock(),
                    )
                    await reader._route(route)
                    route.abort.assert_awaited_once_with("blockedbyclient")
                    route.continue_.assert_not_awaited()

    async def test_redirect_response_cannot_bypass_the_private_address_guard(self):
        with patch("trading_r1.saas.wiki.browser._public_only", _real_public_only):
            for location in ("http://127.0.0.1/secret", "http://169.254.169.254/latest/meta-data/"):
                with self.subTest(location=location):
                    session = Mock(send=AsyncMock())
                    await ArticleBrowser._guard_redirect(
                        session,
                        {
                            "requestId": "redirect",
                            "request": {"url": "https://news.test/story"},
                            "responseStatusCode": 302,
                            "responseHeaders": [{"name": "Location", "value": location}],
                        },
                    )
                    session.send.assert_awaited_once_with(
                        "Fetch.failRequest",
                        {"requestId": "redirect", "errorReason": "BlockedByClient"},
                    )

    async def test_relative_public_redirects_continue_after_validation(self):
        session = Mock(send=AsyncMock())
        with patch("trading_r1.saas.wiki.browser._public_only", new_callable=AsyncMock) as guard:
            await ArticleBrowser._guard_redirect(
                session,
                {
                    "requestId": "redirect",
                    "request": {"url": "https://news.test/story"},
                    "responseStatusCode": 302,
                    "responseHeaders": [{"name": "location", "value": "/updated-story"}],
                },
            )
        self.assertEqual(str(guard.await_args.args[0].url), "https://news.test/updated-story")
        session.send.assert_awaited_once_with("Fetch.continueResponse", {"requestId": "redirect"})

    async def test_popups_and_child_frame_documents_are_blocked_before_navigation(self):
        async with ArticleBrowser() as reader:
            reader._pages.add(self.page)
            for page, parent in ((Mock(), None), (self.page, Mock())):
                route = Mock(
                    request=Mock(
                        resource_type="document", frame=Mock(page=page, parent_frame=parent)
                    ),
                    abort=AsyncMock(),
                    continue_=AsyncMock(),
                )
                await reader._route(route)
                route.abort.assert_awaited_once_with("blockedbyclient")
                route.continue_.assert_not_awaited()

    async def test_invalid_schemes_never_start_a_browser(self):
        async with ArticleBrowser() as reader:
            with self.assertRaises(ToolError):
                await reader.fetch("file:///etc/passwd")
            for url in ("file:///etc/passwd", "data:text/plain,hello"):
                route = Mock(
                    request=Mock(url=url, resource_type="image"),
                    abort=AsyncMock(),
                    continue_=AsyncMock(),
                )
                await reader._route(route)
                route.abort.assert_awaited_once_with("blockedbyclient")
                route.continue_.assert_not_awaited()
        self.playwright.chromium.launch.assert_not_awaited()

    async def test_redirect_handles_malformed_location_and_closed_session_error(self):
        session = Mock(send=AsyncMock())
        await ArticleBrowser._guard_redirect(
            session,
            {
                "requestId": "bad-loc",
                "request": {"url": "https://news.test/story"},
                "responseStatusCode": 302,
                "responseHeaders": [{"name": "Location", "value": "http://[::1"}],
            },
        )
        session.send.assert_awaited_once_with(
            "Fetch.failRequest",
            {"requestId": "bad-loc", "errorReason": "BlockedByClient"},
        )

        closed_session = Mock(send=AsyncMock(side_effect=Error("Target closed")))
        await ArticleBrowser._guard_redirect(
            closed_session,
            {
                "requestId": "closed",
                "request": {"url": "https://news.test/story"},
                "responseStatusCode": 302,
                "responseHeaders": [{"name": "Location", "value": "http://[::1"}],
            },
        )
