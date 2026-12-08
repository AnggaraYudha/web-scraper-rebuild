from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from web_scraper import stealth as stealth_mod
from web_scraper.stealth import BrowserFetcher, FetchResult, HttpFetcher


@dataclass
class FakeResponse:
    status_code: int
    text: str
    url: str


def _patch_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace asyncio.sleep with an instant spy that records requested durations."""
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(stealth_mod.asyncio, "sleep", fake_sleep)
    return sleeps


def _patch_session(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[FakeResponse | Exception],
) -> tuple[MagicMock, AsyncMock]:
    """Replace curl_cffi AsyncSession with a stub returning scripted responses/errors."""
    session = MagicMock()
    session.get = AsyncMock(side_effect=responses)
    session.close = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)

    session_cls = MagicMock(return_value=session)
    monkeypatch.setattr(stealth_mod, "AsyncSession", session_cls)
    return session_cls, session.get


@pytest.mark.asyncio
async def test_http_fetcher_success_ua_rotation_and_politeness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = _patch_sleep(monkeypatch)
    session_cls, mock_get = _patch_session(
        monkeypatch,
        [
            FakeResponse(200, "<html>1</html>", "https://example.com/1"),
            FakeResponse(200, "<html>2</html>", "https://example.com/2"),
            FakeResponse(200, "<html>3</html>", "https://example.com/3"),
        ],
    )

    async with HttpFetcher(min_delay=0.2, max_delay=0.4, user_agents=("UA-A", "UA-B")) as fetcher:
        res1 = await fetcher.fetch("https://example.com/1")
        await fetcher.fetch("https://example.com/2")
        await fetcher.fetch("https://example.com/3")

    session_cls.assert_called_once_with(impersonate="chrome")
    assert res1 == FetchResult(
        "https://example.com/1", 200, "<html>1</html>", "https://example.com/1"
    )
    sent_uas = [call.kwargs["headers"]["User-Agent"] for call in mock_get.call_args_list]
    assert sent_uas == ["UA-A", "UA-B", "UA-A"]
    assert len(sleeps) == 3
    assert all(0.2 <= delay <= 0.4 for delay in sleeps)


@pytest.mark.asyncio
async def test_http_fetcher_429_exponential_backoff_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = _patch_sleep(monkeypatch)
    _, mock_get = _patch_session(
        monkeypatch,
        [
            FakeResponse(429, "limit", "https://example.com/a"),
            FakeResponse(429, "limit", "https://example.com/a"),
            FakeResponse(200, "<html>ok</html>", "https://example.com/a"),
        ],
    )

    async with HttpFetcher(
        min_delay=0.1,
        max_delay=0.2,
        max_retries=3,
        base_backoff=1.0,
        max_backoff_jitter=0.5,
    ) as fetcher:
        result = await fetcher.fetch("https://example.com/a")

    assert mock_get.await_count == 3
    assert result.status_code == 200
    assert result.error is None
    pre_delay, backoff_0, backoff_1 = sleeps
    assert 0.1 <= pre_delay <= 0.2
    assert 1.0 <= backoff_0 <= 1.5
    assert 2.0 <= backoff_1 <= 2.5


@pytest.mark.asyncio
async def test_http_fetcher_exhausts_5xx_and_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps = _patch_sleep(monkeypatch)
    _, mock_get = _patch_session(
        monkeypatch,
        [
            FakeResponse(502, "bad gw", "https://example.com/5xx"),
            FakeResponse(503, "unavail", "https://example.com/5xx"),
            FakeResponse(503, "still down", "https://example.com/5xx"),
        ],
    )

    async with HttpFetcher(
        min_delay=0.0, max_delay=0.0, max_retries=2, base_backoff=1.0, max_backoff_jitter=0.25
    ) as fetcher:
        res_5xx = await fetcher.fetch("https://example.com/5xx")

    assert mock_get.await_count == 3
    assert res_5xx.status_code == 503
    assert res_5xx.error == "HTTP 503 after 2 retries"
    # Only 2 backoff sleeps (no wasted sleep after the final failed retry).
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] <= 1.25
    assert 2.0 <= sleeps[1] <= 2.25

    sleeps.clear()
    _patch_session(monkeypatch, [ConnectionError("reset"), ConnectionError("reset")])
    async with HttpFetcher(min_delay=0.0, max_delay=0.0, max_retries=1) as fetcher:
        res_net = await fetcher.fetch("https://example.com/down")

    assert res_net.status_code is None
    assert res_net.error == "ConnectionError: reset"
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_http_fetcher_403_terminal_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps = _patch_sleep(monkeypatch)
    _, mock_get = _patch_session(
        monkeypatch,
        [FakeResponse(403, "blocked", "https://example.com/blocked")],
    )

    async with HttpFetcher(min_delay=0.0, max_delay=0.0, max_retries=3) as fetcher:
        result = await fetcher.fetch("https://example.com/blocked")

    assert mock_get.await_count == 1
    assert sleeps == []
    assert result.status_code == 403
    assert result.error == "HTTP 403"


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"min_delay": -0.1, "max_delay": 1.0},
        {"min_delay": 2.0, "max_delay": 1.0},
        {"max_retries": -1},
        {"timeout": 0},
        {"user_agents": ()},
    ],
)
def test_http_fetcher_validates_init_args(bad_kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        HttpFetcher(**bad_kwargs)


@pytest.mark.asyncio
async def test_browser_fetcher_stealth_and_reverse_teardown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    teardown_order: list[str] = []

    mock_response = MagicMock(status=200)
    mock_page = MagicMock(url="https://bot.sannysoft.com/")
    mock_page.goto = AsyncMock(return_value=mock_response)
    mock_page.wait_for_load_state = AsyncMock()
    mock_page.wait_for_timeout = AsyncMock()
    mock_page.screenshot = AsyncMock()
    mock_page.content = AsyncMock(return_value="<html>ok</html>")
    mock_page.close = AsyncMock(side_effect=lambda: teardown_order.append("page"))

    mock_context = MagicMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock(side_effect=lambda: teardown_order.append("context"))

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock(side_effect=lambda: teardown_order.append("browser"))

    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    mock_pw_cm = MagicMock()
    mock_pw_cm.__aenter__ = AsyncMock(return_value=mock_pw)
    mock_pw_cm.__aexit__ = AsyncMock(side_effect=lambda *_: teardown_order.append("playwright"))

    mock_stealth = MagicMock()
    mock_stealth.use_async = MagicMock(return_value=mock_pw_cm)
    monkeypatch.setattr(stealth_mod, "Stealth", MagicMock(return_value=mock_stealth))
    monkeypatch.setattr(stealth_mod, "async_playwright", MagicMock(return_value=object()))

    shot = tmp_path / "nested" / "sannysoft.png"
    async with BrowserFetcher(headless=True) as fetcher:
        result = await fetcher.fetch(
            "https://bot.sannysoft.com/", settle_ms=500, screenshot_path=shot
        )

    assert result == FetchResult(
        "https://bot.sannysoft.com/", 200, "<html>ok</html>", "https://bot.sannysoft.com/"
    )
    mock_pw.chromium.launch.assert_awaited_once_with(
        headless=True,
        args=["--disable-blink-features=AutomationControlled"],
    )
    mock_page.wait_for_timeout.assert_awaited_once_with(500)
    mock_page.screenshot.assert_awaited_once_with(path=str(shot), full_page=True)
    assert teardown_order == ["page", "context", "browser", "playwright"]


@pytest.mark.asyncio
async def test_browser_fetcher_rolls_back_on_partial_init_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(side_effect=RuntimeError("bad timezone"))
    mock_browser.close = AsyncMock()

    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    mock_pw_cm = MagicMock()
    mock_pw_cm.__aenter__ = AsyncMock(return_value=mock_pw)
    mock_pw_cm.__aexit__ = AsyncMock(return_value=None)

    monkeypatch.setattr(stealth_mod, "async_playwright", MagicMock(return_value=mock_pw_cm))

    with pytest.raises(RuntimeError, match="bad timezone"):
        async with BrowserFetcher(use_stealth=False):
            pass

    mock_browser.close.assert_awaited_once()
    mock_pw_cm.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.asyncio
async def test_browser_fetcher_requires_context_manager() -> None:
    fetcher = BrowserFetcher()
    with pytest.raises(RuntimeError):
        await fetcher.fetch("https://example.com")


def _patch_browser_page(
    monkeypatch: pytest.MonkeyPatch,
    mock_page: MagicMock,
) -> None:
    mock_context = MagicMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    mock_pw_cm = MagicMock()
    mock_pw_cm.__aenter__ = AsyncMock(return_value=mock_pw)
    mock_pw_cm.__aexit__ = AsyncMock(return_value=None)

    monkeypatch.setattr(stealth_mod, "async_playwright", MagicMock(return_value=mock_pw_cm))


@pytest.mark.asyncio
async def test_browser_fetcher_tolerates_networkidle_timeout_and_tracks_redirect_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers: dict[str, Any] = {}
    main_frame = object()

    mock_page = MagicMock(url="https://publisher.example/article", main_frame=main_frame)
    mock_page.on = MagicMock(side_effect=lambda event, fn: handlers.__setitem__(event, fn))

    async def fake_goto(*_args: Any, **_kwargs: Any) -> Any:
        # Initial stub returns 200, then JS redirect triggers a 403 main-frame response.
        resp1 = MagicMock(status=200, frame=main_frame)
        resp1.request.is_navigation_request.return_value = True
        resp2 = MagicMock(status=403, frame=main_frame)
        resp2.request.is_navigation_request.return_value = True
        handlers["response"](resp1)
        handlers["response"](resp2)
        return resp1

    mock_page.goto = AsyncMock(side_effect=fake_goto)
    mock_page.wait_for_load_state = AsyncMock(
        side_effect=[PlaywrightTimeoutError("networkidle timeout"), None]
    )
    mock_page.content = AsyncMock(
        side_effect=[
            RuntimeError("Unable to retrieve content because the page is navigating"),
            "<html>blocked</html>",
        ]
    )
    mock_page.close = AsyncMock()
    _patch_browser_page(monkeypatch, mock_page)

    async with BrowserFetcher(use_stealth=False) as fetcher:
        result = await fetcher.fetch("https://news.google.com/rss/articles/abc")

    assert result.status_code == 403
    assert result.error == "HTTP 403"
    assert result.final_url == "https://publisher.example/article"
    assert result.html == "<html>blocked</html>"
    mock_page.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_browser_fetcher_explicit_networkidle_salvages_loaded_dom_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers: dict[str, Any] = {}
    main_frame = object()
    mock_page = MagicMock(url="https://npr.org/story", main_frame=main_frame)
    mock_page.on = MagicMock(side_effect=lambda event, fn: handlers.__setitem__(event, fn))

    async def timeout_after_nav(*_args: Any, **_kwargs: Any) -> Any:
        resp = MagicMock(status=200, frame=main_frame)
        resp.request.is_navigation_request.return_value = True
        handlers["response"](resp)
        raise PlaywrightTimeoutError("Timeout 15000ms exceeded")

    mock_page.goto = AsyncMock(side_effect=timeout_after_nav)
    mock_page.content = AsyncMock(return_value="<html><body>Full story</body></html>")
    mock_page.close = AsyncMock()
    _patch_browser_page(monkeypatch, mock_page)

    async with BrowserFetcher(use_stealth=False) as fetcher:
        result = await fetcher.fetch("https://npr.org/story", wait_until="networkidle")

    assert result.status_code == 200
    assert result.error is None
    assert result.html == "<html><body>Full story</body></html>"
    assert result.final_url == "https://npr.org/story"
