from datetime import UTC, datetime

import pytest

from web_scraper.extractor import (
    compute_content_hash,
    extract_article,
    extract_source_domain,
    normalize_url,
)
from web_scraper.models import DiscoveryCandidate, ExtractionStatus
from web_scraper.stealth import FetchResult


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "HTTPS://WWW.Reuters.COM/world/story/?utm_source=x&id=42&fbclid=1&gclid=2&ref=home#top",
            "https://www.reuters.com/world/story?id=42",
        ),
        (
            "https://Example.COM:443/",
            "https://example.com/",
        ),
        (
            "http://Example.COM:80/news/item///",
            "http://example.com/news/item",
        ),
        (
            "https://example.com:8443/article/?page=2&UTM_CAMPAIGN=spring",
            "https://example.com:8443/article?page=2",
        ),
    ],
)
def test_normalize_url(raw: str, expected: str) -> None:
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.reuters.com/world/story", "reuters.com"),
        ("https://news.bbc.co.uk/article", "bbc.co.uk"),
        ("https://money.kompas.co.id/read/123", "kompas.co.id"),
        ("http://localhost:8080/test", "localhost"),
    ],
)
def test_extract_source_domain(url: str, expected: str) -> None:
    assert extract_source_domain(url) == expected


def test_compute_content_hash_syndication_and_empty() -> None:
    # Opening 500 chars match despite casing/whitespace and differing trailing footers.
    shared_lead = "Alpha beta gamma delta epsilon. " * 25
    body_a = f" {shared_lead} Tail A only."
    body_b = f"{shared_lead.lower().replace(' ', ' \n')} Completely different tail B."

    hash_a = compute_content_hash(body_a)
    hash_b = compute_content_hash(body_b)

    assert len(hash_a) == 64
    assert hash_a == hash_b
    assert hash_a != compute_content_hash("Completely unrelated article body text.")
    assert compute_content_hash("  \n\t  ") == ""


LONG_PROSE = (
    "Central banks across major economies signaled a cautious stance on monetary policy "
    "as headline inflation moderated while core services costs remained sticky. "
    "Bond yields edged lower following the announcement and equity benchmarks climbed "
    "across technology, industrial, and healthcare sectors in afternoon trading. "
) * 6  # ~220 words

FIXED_SCRAPED_AT = datetime(2025, 4, 1, 12, 0, tzinfo=UTC)


def _candidate(
    url: str = "https://www.reuters.com/world/markets/?utm_source=x&fbclid=abc#section",
    *,
    serp_published_at: datetime | None = None,
) -> DiscoveryCandidate:
    return DiscoveryCandidate(
        url=url,
        search_engine="google",
        serp_rank=2,
        serp_snippet="Central banks signaled caution...",
        serp_published_at=serp_published_at,
    )


def test_extract_article_success_with_page_date() -> None:
    html = f"""
    <html>
      <head>
        <title>Central Banks Hold Rates Steady | Reuters</title>
        <meta name="description" content="Policymakers kept benchmark rates unchanged." />
        <meta property="article:published_time" content="2025-03-20T10:15:00Z" />
      </head>
      <body>
        <nav>Menu links to ignore</nav>
        <article><p>{LONG_PROSE}</p></article>
      </body>
    </html>
    """
    cand = _candidate(url="https://news.google.com/rss/articles/redirect123")
    fetch = FetchResult(
        url=cand.url,
        status_code=200,
        html=html,
        final_url="https://www.reuters.com/world/markets/?utm_source=x#top",
    )

    record = extract_article(
        fetch, cand, seed_keyword="central bank rates", scraped_at=FIXED_SCRAPED_AT
    )

    assert record.extraction_status == ExtractionStatus.SUCCESS
    assert record.canonical_url == "https://www.reuters.com/world/markets"
    assert record.source_domain == "reuters.com"
    assert record.title == "Central Banks Hold Rates Steady"
    assert record.description == "Policymakers kept benchmark rates unchanged."
    assert record.published_at == datetime(2025, 3, 20, 10, 15, tzinfo=UTC)
    assert record.scraped_at == FIXED_SCRAPED_AT
    assert record.is_date_estimated is False
    assert record.word_count >= 100
    assert len(record.content_hash) == 64


def test_extract_article_too_short_or_blocked() -> None:
    html = """
    <html>
      <head>
        <title>Exclusive Investigation - Financial Times</title>
        <meta property="article:published_time" content="2025-03-20T10:15:00Z" />
      </head>
      <body>
        <article><p>Sign in or subscribe now to unlock full access to this report.</p></article>
      </body>
    </html>
    """
    cand = _candidate(url="https://www.ft.com/content/12345")
    fetch = FetchResult(url=cand.url, status_code=200, html=html, final_url=cand.url)

    record = extract_article(fetch, cand, seed_keyword="exclusive", scraped_at=FIXED_SCRAPED_AT)

    assert record.extraction_status == ExtractionStatus.TOO_SHORT_OR_BLOCKED
    assert record.word_count < 100
    assert record.is_date_estimated is False


def test_extract_article_serp_date_fallback() -> None:
    html = f"""
    <html>
        <head><title>Supply Chain Outlook — Bloomberg</title></head>
        <body><article><p>{LONG_PROSE}</p></article></body>
    </html>
    """
    serp_dt = datetime(2025, 3, 28, 9, 0, tzinfo=UTC)
    cand = _candidate(url="https://www.bloomberg.com/news/supply-chain", serp_published_at=serp_dt)
    fetch = FetchResult(url=cand.url, status_code=200, html=html, final_url=cand.url)

    record = extract_article(fetch, cand, seed_keyword="supply chain", scraped_at=FIXED_SCRAPED_AT)

    assert record.extraction_status == ExtractionStatus.SUCCESS
    assert record.published_at == serp_dt
    assert record.is_date_estimated is True


def test_extract_article_missing_date_partial_no_date() -> None:
    html = f"""
    <html>
      <head><title>Undated Market Analysis</title></head>
      <body><article><p>{LONG_PROSE}</p></article></body>
    </html>
    """
    cand = _candidate(url="https://www.reuters.com/markets/undated")
    fetch = FetchResult(url=cand.url, status_code=200, html=html, final_url=cand.url)

    record = extract_article(fetch, cand, seed_keyword="markets", scraped_at=FIXED_SCRAPED_AT)

    assert record.extraction_status == ExtractionStatus.PARTIAL_NO_DATE
    assert record.published_at == FIXED_SCRAPED_AT
    assert record.is_date_estimated is True
    assert record.word_count >= 100


def test_extract_article_failed_fetch() -> None:
    cand = _candidate(url="https://www.reuters.com/blocked/?utm_source=g&ref=1")
    fetch = FetchResult(
        url=cand.url,
        status_code=403,
        html="<html>Access denied</html>",
        final_url=cand.url,
        error="HTTP 403",
    )

    record = extract_article(fetch, cand, seed_keyword="rates", scraped_at=FIXED_SCRAPED_AT)

    assert record.extraction_status == ExtractionStatus.FAILED
    assert record.canonical_url == "https://www.reuters.com/blocked"
    assert record.clean_body == ""
    assert record.content_hash == ""
    assert record.word_count == 0
    assert record.published_at == FIXED_SCRAPED_AT
    assert record.is_date_estimated is True
