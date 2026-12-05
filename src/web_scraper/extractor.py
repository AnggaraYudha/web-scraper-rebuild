"""URL canonicalization, content fingerprinting, and article extraction pipeline."""

import hashlib
import re
import warnings
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import htmldate
from courlan import extract_domain
from urllib3.exceptions import DependencyWarning

from web_scraper.models import (
    ArticleRecord,
    DiscoveryCandidate,
    ExtractionStatus,
    coerce_utc_datetime,
)
from web_scraper.stealth import FetchResult

with warnings.catch_warnings():
    # Silence trafilatura's urllib3 DependencyWarning at import time so CLI stderr stays clean.
    warnings.simplefilter("ignore", DependencyWarning)
    import trafilatura

MIN_ARTICLE_WORDS = 100
CONTENT_HASH_BODY_CHARS = 500
TRACKING_EXACT_PARAMS: frozenset[str] = frozenset({"fbclid", "gclid", "ref"})


def _is_tracking_param(key: str) -> bool:
    lowered = key.lower()
    return lowered.startswith("utm_") or lowered in TRACKING_EXACT_PARAMS


def normalize_url(url: str) -> str:
    """Canonicalize a URL by stripping tracking params, fragments, and redundant ports/slashes."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()

    port = parsed.port
    is_default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = f"{hostname}:{port}" if port is not None and not is_default_port else hostname

    path = parsed.path
    if path.startswith("/"):
        # Preserve root "/" while stripping trailing slashes from deeper paths.
        path = path.rstrip("/") or "/"
    elif path:
        path = path.rstrip("/")

    filtered_query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    query = urlencode(filtered_query, doseq=True)

    # Empty 5th element drops client-side "#fragment" anchors.
    return urlunsplit((scheme, netloc, path, query, ""))


def extract_source_domain(url: str) -> str:
    """Extract the registrable publisher domain, falling back to hostname without 'www.'."""
    domain = extract_domain(url)
    if domain:
        return domain.lower().removeprefix("www.")
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    return host.removeprefix("www.")


def compute_content_hash(clean_body: str) -> str:
    """Return a SHA-256 hex digest of first 500 chars of normalized body text."""
    norm_body = " ".join(clean_body.lower().split())[:CONTENT_HASH_BODY_CHARS]
    if not norm_body:
        return ""
    return hashlib.sha256(norm_body.encode()).hexdigest()


def _normalize_language(language: str | None) -> str | None:
    if not language:
        return None
    primary = re.split(r"[-_]", language.strip().lower())[0]
    return primary if len(primary) == 2 and primary.isalpha() else None


def _extract_document(raw_html: str, canonical_url: str) -> Any:
    return trafilatura.bare_extraction(
        raw_html,
        url=canonical_url,
        with_metadata=True,
        include_comments=False,
    )


def _read_doc_field(doc: Any, name: str) -> str | None:
    if doc is None:
        return None
    # Trafilatura v1 return dicts while v2 returns Document objects; handle both cleanly.
    value = doc.get(name) if isinstance(doc, dict) else getattr(doc, name, None)
    return value if isinstance(value, str) else None


def _extract_page_date(raw_html: str, canonical_url: str) -> datetime | None:
    found = htmldate.find_date(
        raw_html,
        url=canonical_url,
        original_date=True,
        extensive_search=True,
        outputformat="%Y-%m-%dT%H:%M:%S%z",
    )
    if not found:
        return None
    try:
        return coerce_utc_datetime(found)
    except ValueError:
        return None


def extract_article(
    fetch_result: FetchResult,
    candidate: DiscoveryCandidate,
    *,
    seed_keyword: str,
    scraped_at: datetime | None = None,
    min_article_words: int = MIN_ARTICLE_WORDS,
) -> ArticleRecord:
    """Extract clean article text and metadata into a validated ArticleRecord."""
    now_utc = coerce_utc_datetime(scraped_at) if scraped_at is not None else datetime.now(UTC)
    raw_url = fetch_result.final_url or fetch_result.url or candidate.url
    canonical_url = normalize_url(raw_url)
    source_domain = extract_source_domain(canonical_url)

    raw_html = fetch_result.html
    if (
        fetch_result.error is not None
        or fetch_result.status_code is None
        or not (200 <= fetch_result.status_code < 300)
        or raw_html is None
        or not raw_html.strip()
    ):
        fallback_date = candidate.serp_published_at or now_utc
        return ArticleRecord(
            canonical_url=canonical_url,
            seed_keyword=seed_keyword,
            title="",
            clean_body="",
            published_at=fallback_date,
            scraped_at=now_utc,
            extraction_status=ExtractionStatus.FAILED,
            source_domain=source_domain,
            is_date_estimated=True,
            content_hash="",
            description=None,
            serp_snippet=candidate.serp_snippet,
            serp_rank=candidate.serp_rank,
            search_engine=candidate.search_engine,
            language=None,
            word_count=0,
        )

    doc = _extract_document(raw_html, canonical_url)
    raw_title = _read_doc_field(doc, "title") or ""
    clean_body = (_read_doc_field(doc, "text") or "").strip()
    description = (_read_doc_field(doc, "description") or "").strip() or None
    language = _normalize_language(_read_doc_field(doc, "language"))

    # Keep title lossless (only normalize stray whitespace); downstream owns text cleaning.
    title = " ".join(raw_title.split())
    word_count = len(clean_body.split())

    page_date = _extract_page_date(raw_html, canonical_url)
    if page_date is not None:
        published_at = page_date
        is_date_estimated = False
        has_resolved_date = True
    elif candidate.serp_published_at is not None:
        published_at = candidate.serp_published_at
        is_date_estimated = True
        has_resolved_date = True
    else:
        published_at = now_utc
        is_date_estimated = True
        has_resolved_date = False

    if word_count < min_article_words:
        status = ExtractionStatus.TOO_SHORT_OR_BLOCKED
    elif has_resolved_date:
        status = ExtractionStatus.SUCCESS
    else:
        status = ExtractionStatus.PARTIAL_NO_DATE

    return ArticleRecord(
        canonical_url=canonical_url,
        seed_keyword=seed_keyword,
        title=title,
        clean_body=clean_body,
        published_at=published_at,
        scraped_at=now_utc,
        extraction_status=status,
        source_domain=source_domain,
        is_date_estimated=is_date_estimated,
        content_hash=compute_content_hash(clean_body),
        description=description,
        serp_snippet=candidate.serp_snippet,
        serp_rank=candidate.serp_rank,
        search_engine=candidate.search_engine,
        language=language,
        word_count=word_count,
    )
