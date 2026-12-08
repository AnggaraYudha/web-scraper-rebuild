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
General-web `searxng` runs talk to a local SearXNG instance over HTTP (`http://localhost:8080`).
This repo includes a ready-to-use config at `scripts/searxng.yml` (JSON API enabled, local limiter off, bound to `127.0.0.1:8080`). Mount it read-only (`:ro`) so the container cannot `chown` host files:
```bash
# Start SearXNG (Linux; uses host network to avoid bridge DNS/timeout issues)
docker run -d --name web-scraper-searxng --network host \
  -e SEARXNG_CONTACT_URL=mailto:web-scraper-dev@localhost \
  -v "$PWD/scripts/searxng.yml:/etc/searxng/settings.yml:ro" \
  searxng/searxng:latest

# Verify JSON API responds
curl -sS "http://127.0.0.1:8080/search?q=python&format=json" | head -c 500

# Stop & remove when finished
docker rm -f web-scraper-searxng
```
> **macOS / Windows Docker Desktop:** `--network host` is Linux-only. Set `bind_address: "0.0.0.0"` in `scripts/searxng.yml` and replace `--network host` with `-p 127.0.0.1:8080:8080`.

### Reproducing the Topic-Modeling Corpus (Grand Scrape)
`scripts/run_grand_scrape.py` runs a 32-job bilingual (EN + ID) scrape across news RSS, direct RSS feeds, and SearXNG general web (~1,100 target records, resumable via `state.json` and `seen_urls.txt`).

```bash
# 1. Install dependencies and Playwright Chromium (required for JS/403 browser fallback)
uv sync
uv run playwright install chromium

# 2. Start local SearXNG (required for the general-web runs)
docker run -d --name web-scraper-searxng --network host \
  -e SEARXNG_CONTACT_URL=mailto:web-scraper-dev@localhost \
  -v "$PWD/scripts/searxng.yml:/etc/searxng/settings.yml:ro" \
  searxng/searxng:latest

# 3. Optional smoke test (5 small runs -> data/pilot_scrape/)
uv run python scripts/run_grand_scrape.py --mode pilot --concurrency 3

# 4. Run the full 32-job corpus scrape (-> data/grand_scrape/)
#    Safe to interrupt and re-run: completed slugs in state.json are skipped automatically.
#    Pass --out-dir <path> for a fresh output directory, or --no-browser-fallback to skip Playwright.
uv run python scripts/run_grand_scrape.py --mode grand --concurrency 4

# 5. Re-run the quality audit offline anytime (no Docker or network needed)
uv run python scripts/run_grand_scrape.py --mode audit

# 6. Stop SearXNG when finished
docker rm -f web-scraper-searxng
```

Output files written to `data/grand_scrape/` (gitignored):
- `corpus.jsonl` — scraped `ArticleRecord` lines (one JSON object per line)
- `manifest.json` — topic cluster metadata for every run slug
- `state.json` & `seen_urls.txt` — checkpoint state for resuming interrupted runs
- `telemetry.jsonl` — structured scrape telemetry (`stderr` mirror)
- `audit_report.json` — corpus quality summary generated at the end of a run or via `--mode audit`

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