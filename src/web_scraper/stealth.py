"""Stealth async HTTP and headless browser fetchers."""

import asyncio
import random
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from curl_cffi.requests import AsyncSession
from playwright.async_api import (
    Browser,
    BrowserContext,
    Playwright,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)
from playwright_stealth import Stealth

from web_scraper.settings import (
    DEFAULT_LOCALE,
    DEFAULT_TIMEZONE_ID,
    DEFAULT_USER_AGENTS,
    DEFAULT_VIEWPORT,
)


@dataclass(slots=True)
class FetchResult:
    """Structured outcome of a single HTTP or browser fetch attempt."""

    url: str
    status_code: int | None
    html: str | None
    final_url: str | None
    error: str | None = None


def _is_retryable_status(status_code: int) -> bool:
    """Return True only for transient HTTP failures worth backing off and retrying."""
    # 429 (rate limit) and 5xx (server/gateway faults) are transient;
    # 403/404 are terminal and retrying them wastes budget or accelerates IP bans.
    return status_code == 429 or 500 <= status_code < 600


class HttpFetcher:
    """Async HTTP fetcher backed by curl_cffi with Chrome TLS impersonation."""

    def __init__(
        self,
        *,
        impersonate: str = "chrome",
        min_delay: float = 0.5,
        max_delay: float = 1.5,
        max_retries: int = 3,
        base_backoff: float = 1.0,
        max_backoff_jitter: float = 0.5,
        timeout: float = 30.0,
        user_agents: Sequence[str] = DEFAULT_USER_AGENTS,
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("min_delay must be >= 0 and max_delay >= min_delay")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if base_backoff < 0 or max_backoff_jitter < 0:
            raise ValueError("base_backoff and max_backoff_jitter must be >= 0")
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        if not user_agents:
            raise ValueError("user_agents must not be empty")

        self.impersonate = impersonate
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.max_backoff_jitter = max_backoff_jitter
        self.timeout = timeout
        self._user_agents = tuple(user_agents)
        self._ua_index = 0
        self.locale = locale
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> Self:
        if self._session is None:
            # Cast/pass impersonate profile so curl_cffi mimics Chrome's TLS/HTTP2 handshake.
            self._session = AsyncSession(impersonate=self.impersonate)  # type: ignore[arg-type]
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the underlying HTTP session if currently open."""
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _next_user_agent(self) -> str:
        ua = self._user_agents[self._ua_index % len(self._user_agents)]
        self._ua_index += 1
        return ua

    def _compute_backoff(self, attempt: int) -> float:
        return self.base_backoff * (2**attempt) + random.uniform(0.0, self.max_backoff_jitter)

    async def fetch(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        """Fetch a URL with politeness jitter, UA rotation, and bounded retries."""
        if self._session is not None:
            return await self._fetch_with_session(self._session, url, headers=headers)
        # Fallback for one-off calls outside `async with` open and close a scoped session.
        async with AsyncSession(impersonate=self.impersonate) as session:  # type: ignore[arg-type]
            return await self._fetch_with_session(session, url, headers=headers)

    async def _fetch_with_session(
        self,
        session: AsyncSession,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        if self.max_delay > 0:
            await asyncio.sleep(random.uniform(self.min_delay, self.max_delay))

        for attempt in range(self.max_retries + 1):
            request_headers = {
                "User-Agent": self._next_user_agent(),
                "Accept-Language": self.locale,
            }
            if headers:
                request_headers.update(headers)

            try:
                response = await session.get(url, headers=request_headers, timeout=self.timeout)
            except Exception as exc:
                if attempt < self.max_retries:
                    await asyncio.sleep(self._compute_backoff(attempt))
                    continue
                return FetchResult(
                    url=url,
                    status_code=None,
                    html=None,
                    final_url=None,
                    error=f"{type(exc).__name__}: {exc}",
                )

            status_code = int(response.status_code)
            html = response.text
            final_url = str(response.url)

            if _is_retryable_status(status_code):
                if attempt < self.max_retries:
                    await asyncio.sleep(self._compute_backoff(attempt))
                    continue
                return FetchResult(
                    url=url,
                    status_code=status_code,
                    html=html,
                    final_url=final_url,
                    error=f"HTTP {status_code} after {self.max_retries} retries",
                )

            if 200 <= status_code < 300:
                return FetchResult(
                    url=url,
                    status_code=status_code,
                    html=html,
                    final_url=final_url,
                    error=None,
                )

            return FetchResult(
                url=url,
                status_code=status_code,
                html=html,
                final_url=final_url,
                error=f"HTTP {status_code}",
            )

        # Satisfies static type checkers (unreachable because __init__ enforces max_retries >= 0).
        return FetchResult(
            url=url,
            status_code=None,
            html=None,
            final_url=None,
            error="Exhausted retries",
        )


class BrowserFetcher:
    """Async headless Chromium fetcher with optional playwright-stealth v2 patches."""

    def __init__(
        self,
        *,
        headless: bool = True,
        use_stealth: bool = True,
        viewport: dict[str, int] | None = None,
        locale: str = DEFAULT_LOCALE,
        timezone_id: str = DEFAULT_TIMEZONE_ID,
        user_agent: str | None = None,
        timeout_ms: int = 30_000,
        stealth_kwargs: dict[str, Any] | None = None,
    ) -> None:
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be > 0")

        self.headless = headless
        self.use_stealth = use_stealth
        self.viewport = dict(viewport) if viewport is not None else dict(DEFAULT_VIEWPORT)
        self.locale = locale
        self.timezone_id = timezone_id
        self.user_agent = user_agent
        self.timeout_ms = timeout_ms
        self._stealth_kwargs = dict(stealth_kwargs) if stealth_kwargs else {}

        self._pw_cm: AbstractAsyncContextManager[Playwright] | None = None
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    async def __aenter__(self) -> Self:
        if self._context is not None:
            return self

        pw_cm: AbstractAsyncContextManager[Playwright]
        if self.use_stealth:
            pw_cm = Stealth(**self._stealth_kwargs).use_async(async_playwright())
        else:
            pw_cm = async_playwright()

        self._pw_cm = pw_cm
        try:
            playwright = await pw_cm.__aenter__()
            self._playwright = playwright

            launch_args = (
                ["--disable-blink-features=AutomationControlled"] if self.use_stealth else []
            )
            browser = await playwright.chromium.launch(headless=self.headless, args=launch_args)
            self._browser = browser

            context_kwargs: dict[str, Any] = {
                "viewport": self.viewport,
                "locale": self.locale,
                "timezone_id": self.timezone_id,
            }
            if self.user_agent is not None:
                context_kwargs["user_agent"] = self.user_agent
            self._context = await browser.new_context(**context_kwargs)
        except Exception:
            # Python skips __aexit__ when __aenter__ fails; roll back acquired processes here.
            await self.close()
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Tear down context, browser, and Playwright driver in reverse creation order."""
        errors: list[Exception] = []

        if self._context is not None:
            try:
                await self._context.close()
            except Exception as exc:
                errors.append(exc)
            finally:
                self._context = None

        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception as exc:
                errors.append(exc)
            finally:
                self._browser = None

        if self._pw_cm is not None:
            try:
                await self._pw_cm.__aexit__(None, None, None)
            except Exception as exc:
                errors.append(exc)
            finally:
                self._pw_cm = None
                self._playwright = None

        if errors:
            raise errors[0]

    async def fetch(
        self,
        url: str,
        *,
        wait_until: Literal["commit", "domcontentloaded", "load", "networkidle"] = (
            "domcontentloaded"
        ),
        timeout_ms: int | None = None,
        settle_ms: int = 0,
        networkidle_timeout_ms: int = 5_000,
        screenshot_path: str | Path | None = None,
    ) -> FetchResult:
        """Render a URL in a fresh isolated tab and return its structured FetchResult."""
        if self._context is None:
            raise RuntimeError("BrowserFetcher must be entered as an async context manager")
        if settle_ms < 0:
            raise ValueError("settle_ms must be >= 0")
        if networkidle_timeout_ms < 0:
            raise ValueError("networkidle_timeout_ms must be >= 0")

        effective_timeout = timeout_ms if timeout_ms is not None else self.timeout_ms
        page = await self._context.new_page()
        last_doc_status: int | None = None

        def _on_response(resp: Any) -> None:
            nonlocal last_doc_status
            if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                last_doc_status = resp.status

        page.on("response", _on_response)
        try:
            try:
                response = await page.goto(url, wait_until=wait_until, timeout=effective_timeout)
            except PlaywrightTimeoutError:
                # If an ad-heavy site already navigated past about:blank before load/networkidle
                # timed out, salvage the rendered DOM rather than discarding the article.
                if wait_until in ("load", "networkidle") and page.url and page.url != "about:blank":
                    response = None
                else:
                    raise

            if wait_until != "networkidle" and networkidle_timeout_ms > 0:
                try:
                    await page.wait_for_load_state("networkidle", timeout=networkidle_timeout_ms)
                except PlaywrightTimeoutError:
                    pass

            if settle_ms > 0:
                await page.wait_for_timeout(settle_ms)
            if screenshot_path is not None:
                out_path = Path(screenshot_path)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(out_path), full_page=True)

            try:
                html = await page.content()
            except Exception as content_exc:
                # Client-side JS redirects can trigger a navigation right as content() runs.
                if "navigating" not in str(content_exc).lower():
                    raise
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=effective_timeout)
                except PlaywrightTimeoutError:
                    pass
                html = await page.content()

            final_url = page.url
            status_code = (
                last_doc_status
                if last_doc_status is not None
                else (response.status if response is not None else None)
            )

            if status_code is not None and 200 <= status_code < 300:
                error = None
            elif status_code is not None:
                error = f"HTTP {status_code}"
            else:
                error = "No HTTP response received"

            return FetchResult(
                url=url,
                status_code=status_code,
                html=html,
                final_url=final_url,
                error=error,
            )
        except Exception as exc:
            return FetchResult(
                url=url,
                status_code=None,
                html=None,
                final_url=None,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            await page.close()
