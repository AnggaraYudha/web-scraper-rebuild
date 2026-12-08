"""Strict data contracts and streaming output adapters for the scraping pipeline."""

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self, TextIO

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
    model_validator,
)

from web_scraper.settings import DEFAULT_LOCALE, DEFAULT_TIMEZONE_ID


def coerce_utc_datetime(value: Any) -> datetime:
    """Parse an ISO-8601 string or datetime and normalize it to aware UTC."""
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.strip())
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ValueError("Expected a datetime or ISO-8601 string")

    if parsed.tzinfo is None:
        # Assume UTC rather than host-local time so behavior is identical across machines.
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def serialize_utc_datetime(value: datetime) -> str:
    """Format a datetime as canonical ISO-8601 UTC with a trailing 'Z'."""
    utc_dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return utc_dt.isoformat().replace("+00:00", "Z")


UtcDatetime = Annotated[
    datetime,
    BeforeValidator(coerce_utc_datetime),
    PlainSerializer(serialize_utc_datetime, return_type=str, when_used="json"),
]


class ExtractionStatus(StrEnum):
    """Terminal outcome of extracting a single article."""

    SUCCESS = "SUCCESS"
    PARTIAL_NO_DATE = "PARTIAL_NO_DATE"
    TOO_SHORT_OR_BLOCKED = "TOO_SHORT_OR_BLOCKED"
    FAILED = "FAILED"


class ScrapeConfig(BaseModel):
    """Validated runtime parameters controlling a single scrape job."""

    model_config = ConfigDict(strict=True, extra="forbid", arbitrary_types_allowed=True)

    seed_keyword: str = Field(min_length=1)
    search_engines: list[str] = Field(min_length=1)
    target_domains: list[str] | None = None
    date_range: tuple[UtcDatetime, UtcDatetime] | None = None
    max_results: int = Field(default=50, ge=1)
    early_stop_threshold: float | None = Field(default=0.8, ge=0.0, le=1.0)
    locale: str = Field(default=DEFAULT_LOCALE, min_length=2)
    timezone_id: str = Field(default=DEFAULT_TIMEZONE_ID, min_length=1)
    # Exclude from serialization because Callables aren't JSON-serializable and sets can be huge.
    known_urls: set[str] | Callable[[str], bool] = Field(default_factory=set, exclude=True)

    @field_validator("seed_keyword")
    @classmethod
    def _clean_seed_keyword(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("seed_keyword must not be blank")
        return cleaned

    @field_validator("search_engines")
    @classmethod
    def _clean_search_engines(cls, value: list[str]) -> list[str]:
        cleaned = [engine.strip().lower() for engine in value]
        if any(not engine for engine in cleaned):
            raise ValueError("search_engines entries must not be blank")
        return cleaned

    @field_validator("target_domains")
    @classmethod
    def _clean_target_domains(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for entry in value:
            stripped = entry.strip()
            if not stripped:
                raise ValueError("target_domains entries must not be blank")
            # Preserve path casing on full URLs (e.g., case-sensitive RSS feed paths).
            if stripped.lower().startswith(("http://", "https://")):
                cleaned.append(stripped)
            else:
                cleaned.append(stripped.lower().removeprefix("www."))
        return cleaned

    @model_validator(mode="after")
    def _check_date_range_order(self) -> Self:
        if self.date_range is not None:
            start, end = self.date_range
            if start > end:
                raise ValueError("date_range start must be less than or equal to end")
        return self

    def is_url_known(self, url: str) -> bool:
        """Return True if a normalized URL already exists in known_urls."""
        if callable(self.known_urls):
            return bool(self.known_urls(url))
        return url in self.known_urls


class DiscoveryCandidate(BaseModel):
    """URL candidate produced by a discovery adapter before page fetching."""

    model_config = ConfigDict(strict=True, extra="forbid")

    url: str = Field(min_length=1)
    search_engine: str = Field(min_length=1)
    serp_rank: int = Field(ge=1)
    serp_snippet: str | None = None
    serp_published_at: UtcDatetime | None = None


class ArticleRecord(BaseModel):
    """Final structured article contract emitted for downstream storage or NLP."""

    model_config = ConfigDict(strict=True, extra="forbid")

    canonical_url: str = Field(min_length=1)
    seed_keyword: str = Field(min_length=1)
    title: str
    clean_body: str
    published_at: UtcDatetime
    scraped_at: UtcDatetime
    extraction_status: ExtractionStatus

    source_domain: str
    is_date_estimated: bool
    content_hash: str
    description: str | None = None
    serp_snippet: str | None = None
    serp_rank: int = Field(ge=1)
    search_engine: str = Field(min_length=1)
    language: str | None = None
    word_count: int = Field(ge=0)

    def to_jsonl(self) -> str:
        """Serialize the record as a single JSON line (without trailing newline)."""
        return self.model_dump_json()


class JsonlWriter:
    """Streaming JSONL output adapter for persisting ArticleRecord instances."""

    def __init__(self, path: str | Path, *, append: bool = True) -> None:
        self.path = Path(path)
        self.append = append
        self._handle: TextIO | None = None

    def _open_file(self) -> TextIO:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if self.append else "w"
        return self.path.open(mode, encoding="utf-8")

    def __enter__(self) -> Self:
        self._handle = self._open_file()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the active file handle if currently open."""
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def write(self, record: ArticleRecord) -> None:
        """Write a single ArticleRecord to the JSONL line."""
        line = f"{record.to_jsonl()}\n"
        if self._handle is not None:
            self._handle.write(line)
            # Flush per record so completed articles survive mid-run crashes.
            self._handle.flush()
            return
        with self._open_file() as handle:
            handle.write(line)

    def write_many(self, records: Iterable[ArticleRecord]) -> int:
        """Write an iterable of ArticleRecord instances and return the count written."""
        count = 0
        if self._handle is not None:
            for record in records:
                self._handle.write(f"{record.to_jsonl()}\n")
                count += 1
            self._handle.flush()
            return count

        with self._open_file() as handle:
            for record in records:
                handle.write(f"{record.to_jsonl()}\n")
                count += 1
        return count
