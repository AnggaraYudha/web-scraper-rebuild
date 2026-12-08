"""Multi-engine URL discovery, feed parsing, and incremental early-step pagination."""

import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol, runtime_checkable
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from lxml import html as lxml_html

from web_scraper.extractor import normalize_url
from web_scraper.models import DiscoveryCandidate, ScrapeConfig, coerce_utc_datetime
from web_scraper.settings import DEFAULT_SEARXNG_URL, google_news_locale_params
from web_scraper.stealth import HttpFetcher

GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search"
BING_NEWS_RSS_URL = "https://www.bing.com/news/search"
DUCKDUCKGO_HTML_URL = "https://html.duckduckgo.com/html/"
ATOM_NS = "{http://www.w3.org/2005/Atom}"


def _clean_domain_token(raw: str) -> str:
    cleaned = raw.strip().lower()
    if cleaned.startswith(("http://", "https://")):
        cleaned = urlsplit(cleaned).hostname or ""
    return cleaned.removeprefix("www.").strip("/")


def build_search_query(
    seed_keyword: str,
    target_domains: Sequence[str] | None = None,
    date_range: tuple[datetime | str, datetime | str] | None = None,
) -> str:
    """Build a search query with optional site: filters and after:/before: date bounds."""
    parts: list[str] = [seed_keyword.strip()]

    if target_domains:
        domains = [token for raw in target_domains if (token := _clean_domain_token(raw))]
        if len(domains) == 1:
            parts.append(f"site:{domains[0]}")
        elif len(domains) > 1:
            joined = " OR ".join(f"site:{domain}" for domain in domains)
            parts.append(f"({joined})")

    if date_range is not None:
        start_dt = coerce_utc_datetime(date_range[0])
        end_dt = coerce_utc_datetime(date_range[1])
        parts.append(f"after:{start_dt.strftime('%Y-%m-%d')}")
        parts.append(f"before:{end_dt.strftime('%Y-%m-%d')}")

    return " ".join(part for part in parts if part)


def _is_valid_http_url(url: str) -> bool:
    """Return True only for absolute http(s) URLs with a routable hostname."""
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    return "." in host or ":" in host or host == "localhost"


def unwrap_redirect_url(url: str) -> str:
    """Unwrap DuckDuckGo (uddg=) and Bing (url=) redirect links and canonicalize the target."""
    candidate = url.strip()
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"

    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower()
    params = parse_qs(parsed.query)

    if params.get("uddg"):
        target = params["uddg"][0]
        if target.startswith(("http://", "https://")):
            return normalize_url(target)

    # Restrict `url=` unwrapping to Bing hosts normal sites' query params aren't hijaked.
    if (host == "bing.com" or host.endswith(".bing.com")) and params.get("url"):
        target = params["url"][0]
        if target.startswith(("http://", "https://")):
            return normalize_url(target)

    return normalize_url(candidate)


def _parse_pub_date(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except TypeError, ValueError:
        pass
    try:
        return coerce_utc_datetime(text)
    except ValueError:
        return None


def _strip_html(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    try:
        text = lxml_html.fromstring(raw).text_content()
    except Exception:
        text = raw
    cleaned = " ".join(text.split())
    return cleaned or None


def _extract_atom_link(entry: ET.Element) -> str:
    links = entry.findall(f"{ATOM_NS}link") or entry.findall("link")
    fallback = ""
    for link in links:
        href = (link.attrib.get("href") or link.text or "").strip()
        if not href:
            continue
        # Per RFC 4287 omitting `rel` defaults to "alternate" (the article's web URL).
        if link.attrib.get("rel", "alternate") == "alternate":
            return href
        if not fallback:
            fallback = href
    return fallback


def _first_atom_text(entry: ET.Element, *tags: str) -> str | None:
    for tag in tags:
        text = entry.findtext(f"{ATOM_NS}{tag}") or entry.findtext(tag)
        if text and text.strip():
            return text
    return None


def _parse_rss_or_atom(
    xml_text: str,
    *,
    search_engine: str,
    start_rank: int = 1,
) -> list[DiscoveryCandidate]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    candidates: list[DiscoveryCandidate] = []
    rank = start_rank

    items = root.findall(".//item")
    if items:
        for item in items:
            raw_link = (item.findtext("link") or "").strip()
            if not raw_link:
                continue
            resolved_url = unwrap_redirect_url(raw_link)
            if not _is_valid_http_url(resolved_url):
                continue
            snippet = _strip_html(item.findtext("description")) or _strip_html(
                item.findtext("title")
            )
            candidates.append(
                DiscoveryCandidate(
                    url=resolved_url,
                    search_engine=search_engine,
                    serp_rank=rank,
                    serp_snippet=snippet,
                    serp_published_at=_parse_pub_date(item.findtext("pubDate")),
                )
            )
            rank += 1
        return candidates

    entries = root.findall(f".//{ATOM_NS}entry") or root.findall(".//entry")
    for entry in entries:
        raw_link = _extract_atom_link(entry)
        if not raw_link:
            continue
        resolved_url = unwrap_redirect_url(raw_link)
        if not _is_valid_http_url(resolved_url):
            continue
        summary = _strip_html(_first_atom_text(entry, "summary", "content", "title"))
        pub_date = _parse_pub_date(_first_atom_text(entry, "published", "updated"))
        candidates.append(
            DiscoveryCandidate(
                url=resolved_url,
                search_engine=search_engine,
                serp_rank=rank,
                serp_snippet=summary,
                serp_published_at=pub_date,
            )
        )
        rank += 1

    return candidates


@runtime_checkable
class SearchAdapter(Protocol):
    """Pluggable discovery source yielding one page of candidates at a time."""

    name: str

    def iter_pages(self, config: ScrapeConfig) -> AsyncIterator[list[DiscoveryCandidate]]: ...


class GoogleNewsRssAdapter:
    """Google News RSS search adapter."""

    name = "google"

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        hl: str | None = None,
        gl: str | None = None,
        ceid: str | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.hl = hl
        self.gl = gl
        self.ceid = ceid

    async def iter_pages(self, config: ScrapeConfig) -> AsyncIterator[list[DiscoveryCandidate]]:
        query = build_search_query(config.seed_keyword, config.target_domains, config.date_range)
        default_hl, default_gl, default_ceid = google_news_locale_params(config.locale)
        params = urlencode(
            {
                "q": query,
                "hl": self.hl or default_hl,
                "gl": self.gl or default_gl,
                "ceid": self.ceid or default_ceid,
            }
        )
        result = await self.fetcher.fetch(f"{GOOGLE_NEWS_RSS_URL}?{params}")
        if result.error is not None or not result.html:
            return
        candidates = _parse_rss_or_atom(result.html, search_engine=self.name)
        if candidates:
            yield candidates


class BingNewsRssAdapter:
    """Bing News RSS search adapter with automatic redirect URL unwrapping."""

    name = "bing"

    def __init__(self, fetcher: HttpFetcher) -> None:
        self.fetcher = fetcher

    async def iter_pages(self, config: ScrapeConfig) -> AsyncIterator[list[DiscoveryCandidate]]:
        query = build_search_query(config.seed_keyword, config.target_domains, config.date_range)
        params = urlencode({"q": query, "format": "rss"})
        result = await self.fetcher.fetch(f"{BING_NEWS_RSS_URL}?{params}")
        if result.error is not None or not result.html:
            return
        candidates = _parse_rss_or_atom(result.html, search_engine=self.name)
        if candidates:
            yield candidates


def _has_class(css_class: str) -> str:
    """Return an XPath predicate matching an exact space-delimited CSS class token."""
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {css_class} ')"


def _extract_ddg_next_url(doc: lxml_html.HtmlElement, current_url: str) -> str | None:
    forms = doc.xpath("//div[contains(@class, 'nav-link')]//form") or doc.xpath("//form")
    for form in forms:
        submit_values = [
            (el.get("value") or el.text_content() or "").strip().lower()
            for el in form.xpath(".//input[@type='submit'] | .//button")
        ]
        if not any("next" in val for val in submit_values):
            continue
        params = [
            (name, hidden.get("value") or "")
            for hidden in form.xpath(".//input[@type='hidden' and @name]")
            if (name := hidden.get("name"))
        ]
        if params:
            action = form.get("action") or DUCKDUCKGO_HTML_URL
            base = urljoin(current_url, action)
            return f"{base}?{urlencode(params)}"

    next_links = doc.xpath(
        "//div[contains(@class, 'nav-link')]//a[@href] "
        "| //a[contains(translate(@class, 'NEXT', 'next'), 'next') and @href]"
    )
    for link in next_links:
        text = " ".join(link.text_content().split()).lower()
        href = (link.get("href") or "").strip()
        if href and ("next" in text or "next" in (link.get("class") or "").lower()):
            return urljoin(current_url, href)

    return None


def _parse_ddg_page(
    raw_html: str,
    *,
    current_url: str,
    search_engine: str,
    start_rank: int,
) -> tuple[list[DiscoveryCandidate], str | None]:
    try:
        doc = lxml_html.fromstring(raw_html)
    except Exception:
        return [], None

    candidates: list[DiscoveryCandidate] = []
    rank = start_rank

    result_nodes = doc.xpath(f"//div[{_has_class('result')} and not({_has_class('result--ad')})]")
    for node in result_nodes:
        link_nodes = node.xpath(f".//a[{_has_class('result__a')}]")
        if not link_nodes:
            continue
        href = (link_nodes[0].get("href") or "").strip()
        if not href:
            continue
        resolved_url = unwrap_redirect_url(href)
        if not _is_valid_http_url(resolved_url):
            continue

        snippet_nodes = node.xpath(f".//*[{_has_class('result__snippet')}]")
        raw_snippet = snippet_nodes[0].text_content() if snippet_nodes else ""
        snippet = " ".join(raw_snippet.split()) or None

        candidates.append(
            DiscoveryCandidate(
                url=resolved_url,
                search_engine=search_engine,
                serp_rank=rank,
                serp_snippet=snippet,
                serp_published_at=None,
            )
        )
        rank += 1

    next_url = _extract_ddg_next_url(doc, current_url)
    return candidates, next_url


class DuckDuckGoAdapter:
    """DuckDuckGo HTML SERP adapter with bounded multi-page pagination."""

    name = "duckduckgo"

    def __init__(self, fetcher: HttpFetcher, *, max_pages: int = 5) -> None:
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1")
        self.fetcher = fetcher
        self.max_pages = max_pages

    async def iter_pages(self, config: ScrapeConfig) -> AsyncIterator[list[DiscoveryCandidate]]:
        query = build_search_query(config.seed_keyword, config.target_domains, config.date_range)
        next_url: str | None = f"{DUCKDUCKGO_HTML_URL}?{urlencode({'q': query})}"
        visited: set[str] = set()
        rank = 1

        for _ in range(self.max_pages):
            if not next_url or next_url in visited:
                break
            visited.add(next_url)

            result = await self.fetcher.fetch(next_url)
            if result.error is not None or not result.html:
                break

            page_candidates, next_url = _parse_ddg_page(
                result.html,
                current_url=result.final_url or next_url,
                search_engine=self.name,
                start_rank=rank,
            )
            if not page_candidates:
                break
            rank += len(page_candidates)
            yield page_candidates


class DirectRssAdapter:
    """Direct RSS 2.0 / Atom feed adapter."""

    name = "rss"

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        feed_urls: Sequence[str] | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.feed_urls = tuple(feed_urls) if feed_urls else None

    def _resolve_feeds(self, config: ScrapeConfig) -> list[str]:
        if self.feed_urls:
            return list(self.feed_urls)
        if not config.target_domains:
            return []

        feeds: list[str] = []
        for entry in config.target_domains:
            if entry.startswith(("http://", "https://")):
                feeds.append(entry)
            else:
                feeds.append(f"https://{entry}/rss")
        return feeds

    async def iter_pages(self, config: ScrapeConfig) -> AsyncIterator[list[DiscoveryCandidate]]:
        rank = 1
        for feed_url in self._resolve_feeds(config):
            result = await self.fetcher.fetch(feed_url)
            if result.error is not None or not result.html:
                # Feeds are independent; one failing URL should not abort the remaining feeds.
                continue
            candidates = _parse_rss_or_atom(
                result.html,
                search_engine=self.name,
                start_rank=rank,
            )
            if candidates:
                rank += len(candidates)
                yield candidates


class SearxngAdapter:
    """Self-hosted SearXNG JSON metasearch adapter for general web discovery."""

    name = "searxng"

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        base_url: str = DEFAULT_SEARXNG_URL,
        max_pages: int = 5,
        categories: str | None = None,
        engines: str | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError("base_url must not be blank")
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1")

        self.fetcher = fetcher
        self.base_url = cleaned_url
        self.max_pages = max_pages
        self.categories = categories
        self.engines = engines

    async def iter_pages(self, config: ScrapeConfig) -> AsyncIterator[list[DiscoveryCandidate]]:
        query = build_search_query(config.seed_keyword, config.target_domains, config.date_range)
        rank = 1

        for pageno in range(1, self.max_pages + 1):
            query_params: dict[str, str] = {
                "q": query,
                "format": "json",
                "pageno": str(pageno),
                "language": config.locale,
            }
            if self.categories:
                query_params["categories"] = self.categories
            if self.engines:
                query_params["engines"] = self.engines

            result = await self.fetcher.fetch(f"{self.base_url}/search?{urlencode(query_params)}")
            if result.error is not None or not result.html:
                break

            try:
                payload = json.loads(result.html)
            except json.JSONDecodeError:
                break

            raw_results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(raw_results, list) or not raw_results:
                break

            page_candidates: list[DiscoveryCandidate] = []
            for item in raw_results:
                if not isinstance(item, dict):
                    continue
                raw_url = item.get("url")
                if not isinstance(raw_url, str) or not raw_url.strip():
                    continue
                resolved_url = unwrap_redirect_url(raw_url)
                if not _is_valid_http_url(resolved_url):
                    continue

                snippet = _strip_html(item.get("content")) or _strip_html(item.get("title"))
                pub_date = _parse_pub_date(item.get("publishedDate"))
                page_candidates.append(
                    DiscoveryCandidate(
                        url=resolved_url,
                        search_engine=self.name,
                        serp_rank=rank,
                        serp_snippet=snippet,
                        serp_published_at=pub_date,
                    )
                )
                rank += 1

            if not page_candidates:
                break
            yield page_candidates


class DiscoveryEngine:
    """Orchestrates discovery adapters with deduplication and early-stop pagination."""

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        adapters: Mapping[str, SearchAdapter] | None = None,
        rss_feed_urls: Sequence[str] | None = None,
        max_pages: int = 5,
        searxng_base_url: str = DEFAULT_SEARXNG_URL,
    ) -> None:
        if adapters is not None:
            self._adapters: dict[str, SearchAdapter] = {k.lower(): v for k, v in adapters.items()}
        else:
            google = GoogleNewsRssAdapter(fetcher)
            bing = BingNewsRssAdapter(fetcher)
            ddg = DuckDuckGoAdapter(fetcher, max_pages=max_pages)
            rss = DirectRssAdapter(fetcher, feed_urls=rss_feed_urls)
            searxng = SearxngAdapter(fetcher, base_url=searxng_base_url, max_pages=max_pages)
            self._adapters = {
                "google": google,
                "google_news_rss": google,
                "bing": bing,
                "bing_rss": bing,
                "duckduckgo": ddg,
                "ddg": ddg,
                "rss": rss,
                "searxng": searxng,
            }

    @staticmethod
    def _build_known_checker(
        known_urls: set[str] | Callable[[str], bool] | None,
        config: ScrapeConfig,
    ) -> Callable[[str], bool]:
        source = config.known_urls if known_urls is None else known_urls
        if callable(source):
            return source
        # Normalize caller-supplied known URLs once up front for O(1) canonical matching.
        normalized_known = {normalize_url(url) for url in source}
        return lambda url: url in normalized_known

    async def discover(
        self,
        config: ScrapeConfig,
        *,
        known_urls: set[str] | Callable[[str], bool] | None = None,
    ) -> list[DiscoveryCandidate]:
        """Collect up to config.max_results new, deduplicated candidates across engines."""
        is_known = self._build_known_checker(known_urls, config)
        results: list[DiscoveryCandidate] = []
        seen_urls: set[str] = set()

        for engine_name in config.search_engines:
            if len(results) >= config.max_results:
                break

            adapter = self._adapters.get(engine_name.lower())
            if adapter is None:
                raise ValueError(f"Unsupported search engine: {engine_name}")

            async for page in adapter.iter_pages(config):
                if not page:
                    break

                known_on_page = 0
                for candidate in page:
                    canonical = unwrap_redirect_url(candidate.url)
                    if not _is_valid_http_url(canonical):
                        continue
                    if is_known(canonical):
                        known_on_page += 1
                        continue
                    if canonical in seen_urls:
                        continue
                    seen_urls.add(canonical)
                    results.append(candidate.model_copy(update={"url": canonical}))
                    if len(results) >= config.max_results:
                        return results

                known_ratio = known_on_page / len(page)
                if (
                    config.early_stop_threshold is not None
                    and known_ratio >= config.early_stop_threshold
                ):
                    break

        return results
