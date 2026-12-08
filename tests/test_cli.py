import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from web_scraper import cli
from web_scraper.models import ArticleRecord, ExtractionStatus, ScrapeConfig
from web_scraper.stealth import FetchResult

LONG_PROSE = (
    "Global semiconductor manufacturers expanded wafer capacity across multiple regions "
    "following sustained demand for data center accelerators and edge inference chips. "
    "Industry analysts noted capital expenditure budgets rose significantly while supply "
    "chain bottlenecks continued to ease across packaging and testing facilities. "
) * 6

VALID_HTML = f"""
<html>
  <head>
    <title>Chipmakers Expand Capacity | Reuters</title>
    <meta property="article:published_time" content="2025-03-20T10:15:00Z" />
  </head>
  <body><article><p>{LONG_PROSE}</p></article></body>
</html>
"""

SHORT_HTML = """
<html>
  <head><title>Login Required</title></head>
  <body><article><p>Please sign in to view this content.</p></article></body>
</html>
"""


def _rss_xml(urls: list[str]) -> str:
    items = "".join(
        f"<item><title>Item {i}</title><link>{u}</link>"
        "<pubDate>Thu, 20 Mar 2025 10:15:00 GMT</pubDate></item>"
        for i, u in enumerate(urls, start=1)
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{items}</channel></rss>'


def _make_fetcher_cls(
    responses: dict[str, FetchResult],
    *,
    enter_delay: float = 0.0,
) -> tuple[MagicMock, MagicMock]:
    inst = MagicMock()

    async def _fetch(url: str, **_kwargs: Any) -> FetchResult:
        for prefix, res in responses.items():
            if url.startswith(prefix):
                return res
        return FetchResult(url, 404, "", url, "HTTP 404")

    async def _aenter(*_args: Any) -> Any:
        if enter_delay:
            await asyncio.sleep(enter_delay)
        return inst

    inst.fetch = AsyncMock(side_effect=_fetch)
    inst.__aenter__ = AsyncMock(side_effect=_aenter)
    inst.__aexit__ = AsyncMock(return_value=None)
    return MagicMock(return_value=inst), inst


@pytest.mark.asyncio
async def test_e2e_redirect_resolution_and_no_browser_on_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rss = _rss_xml(["https://news.google.com/rss/r1", "https://reuters.com/blocked"])
    http_cls, _ = _make_fetcher_cls(
        {
            "https://news.google.com/rss/search": FetchResult(
                "https://news.google.com/rss/search", 200, rss, None
            ),
            "https://news.google.com/rss/r1": FetchResult(
                "https://news.google.com/rss/r1",
                200,
                VALID_HTML,
                "https://www.reuters.com/tech/chips/?utm_source=gnews#top",
            ),
            "https://reuters.com/blocked": FetchResult(
                "https://reuters.com/blocked", 403, "", None, "HTTP 403"
            ),
        }
    )
    browser_cls = MagicMock()
    monkeypatch.setattr(cli, "HttpFetcher", http_cls)
    monkeypatch.setattr(cli, "BrowserFetcher", browser_cls)

    cfg = ScrapeConfig(seed_keyword="chips", search_engines=["google"], max_results=5)
    records = await cli.run_scrape(cfg, browser_fallback=False)

    assert browser_cls.call_count == 0
    assert records[0].extraction_status == ExtractionStatus.SUCCESS
    assert records[0].canonical_url == "https://www.reuters.com/tech/chips"
    assert records[1].extraction_status == ExtractionStatus.FAILED

    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    summary = next(e for e in events if e["event"] == "scrape_complete")
    assert summary["status_counts"]["SUCCESS"] == 1
    assert summary["status_counts"]["FAILED"] == 1
    assert "TOO_SHORT_OR_BLOCKED" in summary["status_counts"]


@pytest.mark.asyncio
async def test_lazy_browser_fallback_launches_once_under_concurrency(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rss = _rss_xml(["https://reuters.com/p1", "https://reuters.com/p2"])
    http_cls, _ = _make_fetcher_cls(
        {
            "https://news.google.com/rss/search": FetchResult(
                "https://news.google.com/rss/search", 200, rss, None
            ),
            "https://reuters.com/p1": FetchResult(
                "https://reuters.com/p1", 403, "", None, "HTTP 403"
            ),
            "https://reuters.com/p2": FetchResult(
                "https://reuters.com/p2", 200, SHORT_HTML, "https://reuters.com/p2"
            ),
        }
    )
    browser_cls, browser_inst = _make_fetcher_cls(
        {
            "https://reuters.com/p1": FetchResult(
                "https://reuters.com/p1", 200, VALID_HTML, "https://reuters.com/p1"
            ),
            "https://reuters.com/p2": FetchResult(
                "https://reuters.com/p2", 200, VALID_HTML, "https://reuters.com/p2"
            ),
        },
        enter_delay=0.01,
    )
    monkeypatch.setattr(cli, "HttpFetcher", http_cls)
    monkeypatch.setattr(cli, "BrowserFetcher", browser_cls)

    cfg = ScrapeConfig(seed_keyword="chips", search_engines=["google"], max_results=5)
    records = await cli.run_scrape(cfg, concurrency=2, browser_fallback=True)

    # Lock guarantees only one Chromium boots even under concurrent fallbacks.
    assert browser_cls.call_count == 1
    assert browser_inst.fetch.await_count == 2
    assert all(r.extraction_status == ExtractionStatus.SUCCESS for r in records)
    events = [
        json.loads(line)["event"] for line in capsys.readouterr().err.splitlines() if line.strip()
    ]
    assert events.count("browser_fallback_triggered") == 2


@pytest.mark.asyncio
async def test_semaphore_caps_peak_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [f"https://reuters.com/a{i}" for i in range(5)]
    rss = _rss_xml(urls)
    active = 0
    peak = 0

    inst = MagicMock()

    async def _fetch(url: str, **_kwargs: Any) -> FetchResult:
        nonlocal active, peak
        if url.startswith("https://news.google.com/rss/search"):
            return FetchResult(url, 200, rss, url)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return FetchResult(url, 200, VALID_HTML, url)

    inst.fetch = AsyncMock(side_effect=_fetch)
    inst.__aenter__ = AsyncMock(return_value=inst)
    inst.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(cli, "HttpFetcher", MagicMock(return_value=inst))

    cfg = ScrapeConfig(seed_keyword="chips", search_engines=["google"], max_results=5)
    records = await cli.run_scrape(cfg, concurrency=2)

    assert len(records) == 5
    assert peak == 2


def test_cli_stdout_purity_and_paired_date_validation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rss = _rss_xml(["https://reuters.com/ok"])
    http_cls, _ = _make_fetcher_cls(
        {
            "https://news.google.com/rss/search": FetchResult(
                "https://news.google.com/rss/search", 200, rss, None
            ),
            "https://reuters.com/ok": FetchResult(
                "https://reuters.com/ok", 200, VALID_HTML, "https://reuters.com/ok"
            ),
        }
    )
    monkeypatch.setattr(cli, "HttpFetcher", http_cls)

    exit_code = cli.main(["--keyword", "chips", "--engines", "google", "--output", "-"])
    captured = capsys.readouterr()

    assert exit_code == 0
    out_lines = [line for line in captured.out.splitlines() if line.strip()]
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(out_lines) == 1
    assert ArticleRecord.model_validate_json(out_lines[0]).canonical_url == "https://reuters.com/ok"
    assert all(isinstance(json.loads(line), dict) for line in err_lines)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--keyword", "chips", "--date-from", "2025-01-01"])
    assert exc_info.value.code == 2


@pytest.mark.asyncio
async def test_browser_fallback_skips_404_and_preserves_redirected_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rss = _rss_xml(["https://example.com/missing", "https://news.google.com/rss/articles/cato"])
    stub_html = "<html><head><title>Google News</title></head><body></body></html>"
    http_cls, _ = _make_fetcher_cls(
        {
            "https://news.google.com/rss/search": FetchResult(
                "https://news.google.com/rss/search", 200, rss, None
            ),
            "https://example.com/missing": FetchResult(
                "https://example.com/missing", 404, "", "https://example.com/missing", "HTTP 404"
            ),
            "https://news.google.com/rss/articles/cato": FetchResult(
                "https://news.google.com/rss/articles/cato",
                200,
                stub_html,
                "https://news.google.com/rss/articles/cato",
            ),
        }
    )
    browser_cls, browser_inst = _make_fetcher_cls(
        {
            "https://news.google.com/rss/articles/cato": FetchResult(
                "https://news.google.com/rss/articles/cato",
                403,
                "<html>Forbidden</html>",
                "https://www.cato.org/blog/ai-policy",
                "HTTP 403",
            ),
        }
    )
    monkeypatch.setattr(cli, "HttpFetcher", http_cls)
    monkeypatch.setattr(cli, "BrowserFetcher", browser_cls)

    cfg = ScrapeConfig(seed_keyword="ai policy", search_engines=["google"], max_results=5)
    records = await cli.run_scrape(cfg, browser_fallback=True)

    # 404 must not invoke Chromium; only the 0-word redirect stub triggers fallback.
    assert browser_inst.fetch.await_count == 1
    assert records[0].extraction_status == ExtractionStatus.FAILED
    assert records[0].canonical_url == "https://example.com/missing"
    assert records[1].extraction_status == ExtractionStatus.FAILED
    assert records[1].canonical_url == "https://www.cato.org/blog/ai-policy"
    assert records[1].source_domain == "cato.org"
