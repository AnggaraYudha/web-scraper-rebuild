import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from web_scraper.models import (
    ArticleRecord,
    DiscoveryCandidate,
    ExtractionStatus,
    JsonlWriter,
    ScrapeConfig,
)


def _make_article(**overrides: Any) -> ArticleRecord:
    """Build a valid baseline ArticleRecord, overriding only fields relevant to a test."""
    data: dict[str, Any] = {
        "canonical_url": "https://reuters.com/world/markets-rally",
        "seed_keyword": "central bank rates",
        "title": "Markets rally after rate pause",
        "clean_body": "word " * 120,
        "published_at": datetime(2025, 3, 15, 14, 30, tzinfo=UTC),
        "scraped_at": datetime(2025, 3, 16, 8, 0, tzinfo=UTC),
        "extraction_status": ExtractionStatus.SUCCESS,
        "source_domain": "reuters.com",
        "is_date_estimated": False,
        "content_hash": "a" * 64,
        "description": "Stocks rose broadly.",
        "serp_snippet": "Global equities gained...",
        "serp_rank": 1,
        "search_engine": "google",
        "language": "en",
        "word_count": 120,
    }
    data.update(overrides)
    return ArticleRecord(**data)


def test_extraction_status_values() -> None:
    assert [status.value for status in ExtractionStatus] == [
        "SUCCESS",
        "PARTIAL_NO_DATE",
        "TOO_SHORT_OR_BLOCKED",
        "FAILED",
    ]


def test_scrape_config_normalizes_inputs_and_date_range() -> None:
    cfg = ScrapeConfig(
        seed_keyword="  AI policy  ",
        search_engines=["Google", " Bing "],
        target_domains=["www.Reuters.com", "bbc.co.uk", "https://lwn.net/Headlines/newrss"],
        date_range=("2025-01-01T00:00:00Z", "2025-02-01T02:00:00+02:00"),  # type: ignore[arg-type]
        max_results=25,
        early_stop_threshold=0.75,
        known_urls={"https://reuters.com/old"},
    )

    assert cfg.seed_keyword == "AI policy"
    assert cfg.search_engines == ["google", "bing"]
    assert cfg.target_domains == ["reuters.com", "bbc.co.uk", "https://lwn.net/Headlines/newrss"]
    assert cfg.date_range == (
        datetime(2025, 1, 1, 0, 0, tzinfo=UTC),
        datetime(2025, 2, 1, 0, 0, tzinfo=UTC),
    )
    assert cfg.is_url_known("https://reuters.com/old") is True
    assert cfg.is_url_known("https://reuters.com/new") is False


def test_scrape_config_known_urls_callback_excluded_from_json() -> None:
    seen = {"https://example.com/a"}
    cfg = ScrapeConfig(
        seed_keyword="energy",
        search_engines=["rss"],
        known_urls=lambda url: url in seen,
    )

    assert cfg.is_url_known("https://example.com/a") is True
    assert cfg.is_url_known("https://example.com/b") is False
    assert "known_urls" not in json.loads(cfg.model_dump_json())


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"early_stop_threshold": -0.01},
        {"early_stop_threshold": 1.01},
        {"early_stop_threshold": "0.5"},
        {"max_results": 0},
        {"max_results": "10"},
        {"seed_keyword": "   "},
        {"unknown_flag": True},
        {
            "date_range": (
                datetime(2025, 3, 2, tzinfo=UTC),
                datetime(2025, 3, 1, tzinfo=UTC),
            )
        },
    ],
)
def test_scrape_config_rejects_invalid_inputs(bad_kwargs: dict[str, Any]) -> None:
    payload: dict[str, Any] = {"seed_keyword": "ai", "search_engines": ["google"]}
    payload.update(bad_kwargs)

    with pytest.raises(ValidationError):
        ScrapeConfig(**payload)


def test_discovery_candidate_normalizes_timezones_and_rejects_rank_zero() -> None:
    tz_wib = timezone(timedelta(hours=7))
    aware = DiscoveryCandidate(
        url="https://reuters.com/a",
        search_engine="duckduckgo",
        serp_rank=1,
        serp_published_at=datetime(2025, 5, 1, 12, 0, tzinfo=tz_wib),
    )
    naive = DiscoveryCandidate(
        url="https://reuters.com/b",
        search_engine="duckduckgo",
        serp_rank=2,
        serp_published_at=datetime(2025, 5, 1, 12, 0),
    )

    assert aware.serp_published_at == datetime(2025, 5, 1, 5, 0, tzinfo=UTC)
    assert naive.serp_published_at == datetime(2025, 5, 1, 12, 0, tzinfo=UTC)

    with pytest.raises(ValidationError):
        DiscoveryCandidate(url="https://reuters.com/c", search_engine="bing", serp_rank=0)


def test_article_record_jsonl_z_suffix_and_roundtrip() -> None:
    tz_est = timezone(timedelta(hours=-5))
    record = _make_article(
        published_at=datetime(2025, 3, 15, 9, 30, tzinfo=tz_est),
        scraped_at=datetime(2025, 3, 16, 8, 0, tzinfo=UTC),
    )

    line = record.to_jsonl()
    payload = json.loads(line)

    assert payload["published_at"] == "2025-03-15T14:30:00Z"
    assert payload["scraped_at"] == "2025-03-16T08:00:00Z"
    assert payload["extraction_status"] == "SUCCESS"
    assert ArticleRecord.model_validate_json(line) == record


def test_jsonl_writer_overwrite_and_append(tmp_path: Path) -> None:
    out_file = tmp_path / "nested" / "articles.jsonl"
    rec1 = _make_article(canonical_url="https://reuters.com/1", serp_rank=1)
    rec2 = _make_article(canonical_url="https://reuters.com/2", serp_rank=2)
    rec3 = _make_article(canonical_url="https://reuters.com/3", serp_rank=3)

    # First write, then overwrite with append=False -> only rec2 should remain.
    with JsonlWriter(out_file, append=False) as writer:
        writer.write(rec1)
    with JsonlWriter(out_file, append=False) as writer:
        writer.write(rec2)

    # Append mode preserves existing lines and returns the count written by write_many.
    with JsonlWriter(out_file, append=True) as writer:
        written = writer.write_many([rec3])

    assert written == 1
    lines = out_file.read_text(encoding="utf-8").splitlines()
    urls = [ArticleRecord.model_validate_json(line).canonical_url for line in lines]
    assert urls == ["https://reuters.com/2", "https://reuters.com/3"]
