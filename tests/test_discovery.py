import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest

from web_scraper.discovery import (
    BingNewsRssAdapter,
    DirectRssAdapter,
    DiscoveryEngine,
    DuckDuckGoAdapter,
    GoogleNewsRssAdapter,
    SearxngAdapter,
    build_search_query,
    unwrap_redirect_url,
)
from web_scraper.models import ScrapeConfig
from web_scraper.stealth import FetchResult

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>Fed Holds Rates</title>
    <link>https://www.reuters.com/world/fed-rates/?utm_source=google#top</link>
    <pubDate>Thu, 20 Mar 2025 10:15:00 GMT</pubDate>
    <description>&lt;a href="https://reuters.com"&gt;Rates unchanged&lt;/a&gt;</description>
  </item>
  <item>
    <title>Inflation Cools</title>
    <link>https://www.bbc.co.uk/news/inflation-march</link>
    <pubDate>Fri, 21 Mar 2025 08:00:00 GMT</pubDate>
    <description>Consumer prices slowed.</description>
  </item>
</channel></rss>
"""

BING_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>Chipmakers Surge</title>
    <link>https://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2freuters.com%2fchips%3futm_medium%3dbing</link>
    <pubDate>Sat, 22 Mar 2025 14:00:00 GMT</pubDate>
    <description>Semiconductor stocks gained.</description>
  </item>
</channel></rss>
"""

ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>Open Source AI</title>
    <link rel="alternate" href="https://techcrunch.com/2025/03/23/open-ai/?fbclid=xyz" />
    <published>2025-03-23T09:30:00Z</published>
    <summary>New weights released.</summary>
  </entry>
</feed>
"""


def _fake_fetcher(responses: list[FetchResult]) -> Any:
    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(side_effect=responses)
    return fetcher


def test_build_search_query_filters_and_dates() -> None:
    dr = (datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 2, 15, tzinfo=UTC))

    assert build_search_query("AI policy") == "AI policy"
    assert build_search_query("AI policy", ["https://www.reuters.com/"]) == (
        "AI policy site:reuters.com"
    )
    assert build_search_query("AI policy", ["reuters.com", "bbc.co.uk"], dr) == (
        "AI policy (site:reuters.com OR site:bbc.co.uk) after:2025-01-01 before:2025-02-15"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "//duckduckgo.com/l/?uddg=https%3A%2F%2Freuters.com%2Fa%2F%3Futm_source%3Dddg",
            "https://reuters.com/a",
        ),
        (
            "https://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fbbc.co.uk%2f1%3ffbclid%3d9",
            "https://bbc.co.uk/1",
        ),
        (
            "https://example.com/share?url=https%3A%2F%2Fother.com",
            "https://example.com/share?url=https%3A%2F%2Fother.com",
        ),
    ],
)
def test_unwrap_redirect_url(raw: str, expected: str) -> None:
    assert unwrap_redirect_url(raw) == expected


@pytest.mark.asyncio
async def test_rss_and_atom_adapters() -> None:
    g_fetcher = _fake_fetcher(
        [FetchResult("https://news.google.com/rss/search", 200, RSS_XML, None)]
    )
    g_cfg = ScrapeConfig(
        seed_keyword="rates", search_engines=["google"], target_domains=["reuters.com"]
    )
    g_pages = [page async for page in GoogleNewsRssAdapter(g_fetcher).iter_pages(g_cfg)]

    assert [c.url for c in g_pages[0]] == [
        "https://www.reuters.com/world/fed-rates",
        "https://www.bbc.co.uk/news/inflation-march",
    ]
    assert g_pages[0][0].serp_snippet == "Rates unchanged"
    assert g_pages[0][0].serp_published_at == datetime(2025, 3, 20, 10, 15, tzinfo=UTC)
    assert "site%3Areuters.com" in g_fetcher.fetch.call_args.args[0]

    b_fetcher = _fake_fetcher(
        [FetchResult("https://www.bing.com/news/search", 200, BING_XML, None)]
    )
    b_pages = [
        page
        async for page in BingNewsRssAdapter(b_fetcher).iter_pages(
            ScrapeConfig(seed_keyword="chips", search_engines=["bing"])
        )
    ]
    assert b_pages[0][0].url == "https://reuters.com/chips"
    assert b_pages[0][0].search_engine == "bing"

    r_fetcher = _fake_fetcher(
        [
            FetchResult("https://reuters.com/rss", 200, RSS_XML, None),
            FetchResult("https://techcrunch.com/feed.atom", 200, ATOM_XML, None),
        ]
    )
    r_cfg = ScrapeConfig(
        seed_keyword="tech",
        search_engines=["rss"],
        target_domains=["reuters.com", "https://techcrunch.com/feed.atom"],
    )
    r_pages = [page async for page in DirectRssAdapter(r_fetcher).iter_pages(r_cfg)]

    assert len(r_pages) == 2
    assert r_pages[1][0].url == "https://techcrunch.com/2025/03/23/open-ai"
    assert r_pages[1][0].serp_rank == 3
    assert r_pages[1][0].serp_published_at == datetime(2025, 3, 23, 9, 30, tzinfo=UTC)


def _ddg_page(urls: list[str], *, next_s: str | None = None, include_ad: bool = False) -> str:
    """Build minimal DuckDuckGo HTML SERP markup for offline pagination tests."""
    blocks: list[str] = []
    if include_ad:
        blocks.append(
            '<div class="result result--ad"><a class="result__a" href="https://ads.test">Ad</a></div>'
        )
    for idx, url in enumerate(urls, start=1):
        encoded = quote(url, safe="")
        blocks.append(
            '<div class="result results_links">'
            f'<a class="result__a" href="//duckduckgo.com/l/?uddg={encoded}">Title {idx}</a>'
            f'<a class="result__snippet">Snippet {idx}</a></div>'
        )
    if next_s is not None:
        blocks.append(
            '<div class="nav-link"><form action="/html/" method="post">'
            '<input type="hidden" name="q" value="ai policy" />'
            f'<input type="hidden" name="s" value="{next_s}" />'
            '<input type="submit" value="Next" /></form></div>'
        )
    return f"<html><body>{''.join(blocks)}</body></html>"


@pytest.mark.asyncio
async def test_ddg_multipage_ad_filter_and_cycle_guard() -> None:
    p1 = _ddg_page(
        ["https://reuters.com/1?utm_source=ddg", "https://reuters.com/2"],
        next_s="2",
        include_ad=True,
    )
    # Page 2 loops its Next form back to s="2" -> cycle guard must stop at 2 fetches!
    p2 = _ddg_page(["https://reuters.com/3"], next_s="2")
    fetcher = _fake_fetcher(
        [
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy",
                200,
                p1,
                "https://html.duckduckgo.com/html/?q=ai+policy",
            ),
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
                200,
                p2,
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
            ),
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
                200,
                p2,
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
            ),
        ]
    )
    adapter = DuckDuckGoAdapter(fetcher, max_pages=5)
    cfg = ScrapeConfig(seed_keyword="ai policy", search_engines=["duckduckgo"])

    pages = [page async for page in adapter.iter_pages(cfg)]
    candidates = [c for page in pages for c in page]

    assert fetcher.fetch.await_count == 2
    assert [c.url for c in candidates] == [
        "https://reuters.com/1",
        "https://reuters.com/2",
        "https://reuters.com/3",
    ]
    assert [c.serp_rank for c in candidates] == [1, 2, 3]


@pytest.mark.asyncio
async def test_discovery_engine_early_stop_halts_before_page_3() -> None:
    p1 = _ddg_page(["https://reuters.com/1", "https://reuters.com/2"], next_s="2")
    p2 = _ddg_page(["https://reuters.com/3", "https://reuters.com/4"], next_s="4")
    p3 = _ddg_page(["https://reuters.com/5"])
    fetcher = _fake_fetcher(
        [
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy",
                200,
                p1,
                "https://html.duckduckgo.com/html/?q=ai+policy",
            ),
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
                200,
                p2,
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
            ),
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy&s=4",
                200,
                p3,
                "https://html.duckduckgo.com/html/?q=ai+policy&s=4",
            ),
        ]
    )
    cfg = ScrapeConfig(
        seed_keyword="ai policy",
        search_engines=["duckduckgo"],
        max_results=20,
        early_stop_threshold=0.5,
    )

    # Page 1: 0/2 known -> continues. Page 2: 1/2 known (0.5 >= 0.5) -> halts before Page 3!
    results = await DiscoveryEngine(fetcher).discover(
        cfg, known_urls={"https://reuters.com/3/?utm_source=old"}
    )

    assert fetcher.fetch.await_count == 2
    assert [c.url for c in results] == [
        "https://reuters.com/1",
        "https://reuters.com/2",
        "https://reuters.com/4",
    ]


@pytest.mark.asyncio
async def test_discovery_engine_dedup_across_engines_and_callback() -> None:
    fetcher = _fake_fetcher(
        [
            FetchResult("https://news.google.com/rss/search", 200, RSS_XML, None),
            FetchResult("https://www.bing.com/news/search", 200, BING_XML, None),
            FetchResult("https://reuters.com/rss", 200, RSS_XML, None),
        ]
    )
    cfg = ScrapeConfig(
        seed_keyword="markets",
        search_engines=["google", "bing", "rss"],
        target_domains=["reuters.com"],
        max_results=10,
        early_stop_threshold=1.0,
        known_urls=lambda url: url.endswith("inflation-march"),
    )

    results = await DiscoveryEngine(fetcher).discover(cfg)
    assert [c.url for c in results] == [
        "https://www.reuters.com/world/fed-rates",
        "https://reuters.com/chips",
    ]


@pytest.mark.asyncio
async def test_discovery_engine_max_results_hard_cap() -> None:
    p1 = _ddg_page(["https://reuters.com/1", "https://reuters.com/2"], next_s="2")
    p2 = _ddg_page(["https://reuters.com/3", "https://reuters.com/4"], next_s="4")
    fetcher = _fake_fetcher(
        [
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy",
                200,
                p1,
                "https://html.duckduckgo.com/html/?q=ai+policy",
            ),
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
                200,
                p2,
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
            ),
        ]
    )
    cfg = ScrapeConfig(
        seed_keyword="ai policy",
        search_engines=["duckduckgo"],
        max_results=3,
        early_stop_threshold=1.0,
    )

    results = await DiscoveryEngine(fetcher).discover(cfg)
    assert [c.url for c in results] == [
        "https://reuters.com/1",
        "https://reuters.com/2",
        "https://reuters.com/3",
    ]
    assert fetcher.fetch.await_count == 2


@pytest.mark.asyncio
async def test_discovery_engine_none_early_stop_crawls_past_known_page() -> None:
    p1 = _ddg_page(["https://reuters.com/1", "https://reuters.com/2"], next_s="2")
    p2 = _ddg_page(["https://reuters.com/3"])
    fetcher = _fake_fetcher(
        [
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy",
                200,
                p1,
                "https://html.duckduckgo.com/html/?q=ai+policy",
            ),
            FetchResult(
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
                200,
                p2,
                "https://html.duckduckgo.com/html/?q=ai+policy&s=2",
            ),
        ]
    )
    cfg = ScrapeConfig(
        seed_keyword="ai policy",
        search_engines=["duckduckgo"],
        max_results=10,
        early_stop_threshold=None,
    )

    # Page 1 is 100% known, yet early_stop_threshold=None continues to Page 2!
    results = await DiscoveryEngine(fetcher).discover(
        cfg, known_urls={"https://reuters.com/1", "https://reuters.com/2"}
    )
    assert fetcher.fetch.await_count == 2
    assert [c.url for c in results] == ["https://reuters.com/3"]


@pytest.mark.asyncio
async def test_searxng_adapter_paginates_json_and_stops_on_empty() -> None:
    page1 = json.dumps(
        {
            "results": [
                {
                    "url": "https://en.wikipedia.org/wiki/Web_scraping?utm_source=s",
                    "title": "Web scraping - Wikipedia",
                    "content": "<b>Web scraping</b> extracts data from websites.",
                    "publishedDate": "2026-02-10T08:00:00Z",
                }
            ]
        }
    )
    page2 = json.dumps({"results": []})
    fetcher = _fake_fetcher(
        [
            FetchResult("http://localhost:8080/search", 200, page1, None),
            FetchResult("http://localhost:8080/search", 200, page2, None),
        ]
    )
    adapter = SearxngAdapter(
        fetcher,
        base_url="http://localhost:8080/",
        max_pages=5,
        categories="general",
        engines="google,bing,wikipedia",
    )
    cfg = ScrapeConfig(seed_keyword="web scraping", search_engines=["searxng"])

    pages = [page async for page in adapter.iter_pages(cfg)]
    assert len(pages) == 1
    assert fetcher.fetch.await_count == 2
    assert pages[0][0].url == "https://en.wikipedia.org/wiki/Web_scraping"
    assert pages[0][0].serp_snippet == "Web scraping extracts data from websites."
    assert pages[0][0].serp_published_at == datetime(2026, 2, 10, 8, 0, tzinfo=UTC)

    first_url: str = fetcher.fetch.call_args_list[0].args[0]
    assert "format=json" in first_url
    assert "language=id-ID" in first_url
    assert "categories=general" in first_url
    assert "engines=google%2Cbing%2Cwikipedia" in first_url


@pytest.mark.asyncio
async def test_discovery_filters_malformed_and_empty_host_urls() -> None:
    searx_payload = json.dumps(
        {
            "results": [
                {"url": "http:///go/v1/broken-brave-redirect", "title": "Broken"},
                {"url": "javascript:void(0)", "title": "JS link"},
                {"url": "mailto:editor@example.com", "title": "Mail"},
                {"url": "https://en.wikipedia.org/wiki/Python", "title": "Python"},
            ]
        }
    )
    fetcher = _fake_fetcher(
        [
            FetchResult("http://localhost:8080/search", 200, searx_payload, None),
            FetchResult("http://localhost:8080/search", 200, json.dumps({"results": []}), None),
        ]
    )
    cfg = ScrapeConfig(seed_keyword="python", search_engines=["searxng"], max_results=5)
    results = await DiscoveryEngine(fetcher).discover(cfg)

    assert [c.url for c in results] == ["https://en.wikipedia.org/wiki/Python"]
    assert results[0].serp_rank == 1
