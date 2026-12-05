"""Centralized default constants and validated runtime settings."""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_LOCALE = "id-ID"
DEFAULT_TIMEZONE_ID = "Asia/Jakarta"
DEFAULT_SEARXNG_URL = "http://localhost:8080"

DEFAULT_USER_AGENTS: tuple[str, ...] = (
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
)

DEFAULT_VIEWPORT: dict[str, int] = {"width": 1920, "height": 1080}


def google_news_locale_params(locale: str) -> tuple[str, str, str]:
    """Derive Google News RSS (hl, gl, ceid) query params from a locale like 'id-ID'."""
    parts = locale.strip().replace("_", "-").split("-")
    lang = parts[0].lower() if parts and parts[0] else "id"
    country = parts[1].upper() if len(parts) > 1 and parts[1] else "ID"
    return f"{lang}-{country}", country, f"{country}:{lang}"


class ScraperSettings(BaseModel):
    """Single discoverable config holding all operational scraper tuning knobs."""

    model_config = ConfigDict(strict=True, extra="forbid")

    # Localization (defaults to Indonesia)
    locale: str = Field(default=DEFAULT_LOCALE, min_length=2)
    timezone_id: str = Field(default=DEFAULT_TIMEZONE_ID, min_length=1)

    # HTTP fetching & politeness
    impersonate: str = Field(default="chrome", min_length=1)
    min_delay: float = Field(default=0.5, ge=0.0)
    max_delay: float = Field(default=1.5, ge=0.0)
    max_retries: int = Field(default=3, ge=0)
    base_backoff: float = Field(default=1.0, ge=0.0)
    max_backoff_jitter: float = Field(default=0.5, ge=0.0)
    http_timeout: float = Field(default=30.0, gt=0.0)
    user_agents: tuple[str, ...] = Field(default=DEFAULT_USER_AGENTS, min_length=1)

    # Headless browser fallback
    browser_headless: bool = True
    browser_use_stealth: bool = True
    browser_timeout_ms: int = Field(default=30_000, gt=0)
    viewport: dict[str, int] = Field(default_factory=lambda: dict(DEFAULT_VIEWPORT))

    # Discovery, extraction & concurrency
    max_pages: int = Field(default=5, ge=1)
    min_article_words: int = Field(default=100, ge=0)
    concurrency: int = Field(default=3, ge=1)
    searxng_url: str = Field(default=DEFAULT_SEARXNG_URL, min_length=1)

    @model_validator(mode="after")
    def _check_delay_order(self) -> Self:
        if self.max_delay < self.min_delay:
            raise ValueError("max_delay must be >= min_delay")
        return self
