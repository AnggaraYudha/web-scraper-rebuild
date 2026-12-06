# web-scraper

Modular, reusable Python 3.14 async web discovery and article extraction library + CLI.
Designed to stay decoupled from storage and downstream NLP/analytics pipelines:
it handles stealth fetching, URL hygiene, structured extraction, and streaming JSONL output,
while leaving domain-specific filtering and text cleaning to downstream consumers.

## Pipeline Architecture

```text
ScrapeConfig
   │
   ▼
DiscoveryEngine (Google News RSS | Bing News RSS | DuckDuckGo HTML | Direct RSS/Atom | SearXNG JSON)
   │  lazy AsyncIterator pages + optional early-stop pagination + cross-engine dedup
   ▼  [DiscoveryCandidate]
run_scrape (Semaphore-bounded concurrency + AsyncExitStack)
   ├─► Fast path: HttpFetcher (curl_cffi Chrome TLS impersonation, jitter, 429/5xx backoff)
   └─► Optional lazy fallback (asyncio.Lock): BrowserFetcher (Playwright + playwright-stealth v2)
   │  [FetchResult]
   ▼
extract_article (normalize_url, courlan PSL domain, trafilatura, htmldate 3-tier date cascade)
   │  [ArticleRecord] (body-only SHA-256 content_hash, lossless titles, TOO_SHORT_OR_BLOCKED)
   ▼
Output Sink (JsonlWriter | stdout JSONL | Python callback) + Structured JSON logs on stderr
```

## Module Responsibilities

| Module | Responsibility |
|---|---|
| `src/web_scraper/settings.py` | Centralized default constants (locale, UAs, viewport) and validated `ScraperSettings` tuning knobs |
| `src/web_scraper/models.py` | Strict Pydantic v2 contracts (`ScrapeConfig`, `DiscoveryCandidate`, `ArticleRecord`), `UtcDatetime`, `ExtractionStatus`, crash-resilient `JsonlWriter` |
| `src/web_scraper/stealth.py` | `FetchResult`, `HttpFetcher` (`curl_cffi` TLS impersonation, UA rotation, `Accept-Language`, exponential backoff + jitter), `BrowserFetcher` (Playwright + stealth v2 toggle, rollback & reverse teardown) |
| `src/web_scraper/extractor.py` | Pure URL canonicalization, Public Suffix List domain extraction (`courlan`), body-based SHA-256 fingerprinting, `trafilatura` + `htmldate` 3-tier date cascade |
| `src/web_scraper/discovery.py` | Pluggable `SearchAdapter` Protocol, Google/Bing RSS, multi-page DuckDuckGo HTML (cycle-guarded), Direct RSS/Atom, `SearxngAdapter` JSON metasearch, `DiscoveryEngine` with optional early-stop |
| `src/web_scraper/cli.py` | Concurrent `run_scrape`, structured JSON telemetry (`stderr`), Unix-friendly CLI (`--output -` to `stdout`, `--locale`, `--timezone`, `--early-stop`, `--searxng-url`) |
| `src/web_scraper/__init__.py` | Public library facade with PEP 562 lazy `run_scrape` export (0 `runpy` warnings) |

## Quickstart

### Install (local dev)
```bash
uv sync
```

### Run via CLI
```bash
# Stream JSONL articles to stdout (logs go to stderr, safe to pipe into jq)
uv run python -m web_scraper.cli --keyword "AI regulation" --engines google,bing --max-results 10 --output -

# Incremental run with known URLs + opt-in early-stop threshold
uv run python -m web_scraper.cli --keyword "AI regulation" --known-urls-file seen.txt --early-stop 0.8 --output data/articles.jsonl

# General-web search via self-hosted SearXNG (Google, Bing, Wikipedia, Reddit, etc.)
uv run python -m web_scraper.cli --keyword "Python asyncio" --engines searxng --searxng-url http://localhost:8080 --locale en-US --timezone UTC
```

### Use as a Python Library
```python
import asyncio
from web_scraper import ScrapeConfig, ScraperSettings, run_scrape

cfg = ScrapeConfig(
    seed_keyword="AI regulation",
    search_engines=["google", "duckduckgo"],
    max_results=10,
    early_stop_threshold=None,  # deep crawl past known pages
)
settings = ScraperSettings(max_pages=5, http_timeout=20.0)
records = asyncio.run(run_scrape(cfg, settings=settings))
```

### Optional: Local SearXNG Container
Enable `json` output in `searxng/settings.yml` (`search.formats: [html, json]`), then start SearXNG:
```bash
docker run -d --name searxng -p 8080:8080 -v "$PWD/searxng:/etc/searxng" searxng/searxng:latest
```

### Run via Docker (Multi-Stage, Non-Root)
```bash
docker build -t web-scraper:dev .
docker run --rm web-scraper:dev --help
```

## Testing & DevOps

- **Quality Gate (100% offline, 0 network calls):**
  ```bash
  uv run ruff check
  uv run ruff format --check
  uv run pytest -q --tb=short --no-header
  ```
- **Optional Live Browser Fingerprint Audit (Raw vs. Stealth):**
  ```bash
  uv run playwright install chromium
  uv run python scripts/audit_sannysoft.py
  ```
- **CI (`.github/workflows/ci.yml`):** Least-privilege `contents: read`, SHA-pinned actions, `uv sync --locked`, Ruff + Pytest, and automated Docker build + `--help` smoke test.