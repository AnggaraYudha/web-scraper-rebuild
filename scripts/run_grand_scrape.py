"""Resumable live pilot, bilingual grand-scrape runner, and corpus quality auditor."""

import argparse
import asyncio
import json
import logging
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from web_scraper.cli import JsonLogFormatter, get_logger, run_scrape
from web_scraper.models import ArticleRecord, ExtractionStatus, JsonlWriter, ScrapeConfig
from web_scraper.settings import DEFAULT_SEARXNG_URL, ScraperSettings


@dataclass(frozen=True, slots=True)
class RunSpec:
    """Single topic-scrape job definition with downstream topic-modeling ground truth."""

    slug: str
    seed_keyword: str
    macro_cluster: str
    proximity_role: str
    locale: str
    timezone_id: str
    search_engines: tuple[str, ...]
    content_focus: str
    max_results: int
    early_stop_threshold: float | None = None
    target_domains: tuple[str, ...] | None = None


PILOT_RUNS: tuple[RunSpec, ...] = (
    RunSpec(
        slug="pilot_google",
        seed_keyword="AI regulation policy",
        macro_cluster="AI & Computing",
        proximity_role="pilot_google_news_rss",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("google",),
        content_focus="news",
        max_results=5,
    ),
    RunSpec(
        slug="pilot_bing",
        seed_keyword="suku bunga Bank Indonesia",
        macro_cluster="Finance & Macro",
        proximity_role="pilot_bing_news_rss_id",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("bing",),
        content_focus="news",
        max_results=5,
    ),
    RunSpec(
        slug="pilot_ddg",
        seed_keyword="Python asyncio concurrency",
        macro_cluster="AI & Computing",
        proximity_role="pilot_ddg_html",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("duckduckgo",),
        content_focus="general_web",
        max_results=5,
    ),
    RunSpec(
        slug="pilot_searxng",
        seed_keyword="web scraping wikipedia",
        macro_cluster="AI & Computing",
        proximity_role="pilot_searxng_json",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=5,
    ),
    RunSpec(
        slug="pilot_rss",
        seed_keyword="direct rss atom pilot",
        macro_cluster="Mixed RSS",
        proximity_role="pilot_direct_rss_atom",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("rss",),
        content_focus="mixed_rss",
        max_results=6,
        target_domains=(
            "https://feeds.bbci.co.uk/news/technology/rss.xml",
            "https://simonwillison.net/atom/everything/",
        ),
    ),
)

GRAND_RUNS: tuple[RunSpec, ...] = (
    # --- 1. AI & Computing (dense cluster with very close sibling pairs) ---
    RunSpec(
        slug="en_ai_llm_chips_news",
        seed_keyword="LLM inference AI chips semiconductor",
        macro_cluster="AI & Computing",
        proximity_role="very_close_pair_a1_chips",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_ai_llm_chips_web",
        seed_keyword="LLM inference hardware GPU benchmarks",
        macro_cluster="AI & Computing",
        proximity_role="very_close_pair_a1_chips",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    RunSpec(
        slug="en_ai_datacenters_news",
        seed_keyword="AI data center GPU infrastructure cloud",
        macro_cluster="AI & Computing",
        proximity_role="very_close_pair_a2_datacenters",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_ai_datacenters_web",
        seed_keyword="hyperscale AI data center architecture",
        macro_cluster="AI & Computing",
        proximity_role="very_close_pair_a2_datacenters",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    RunSpec(
        slug="en_ai_opensource_web",
        seed_keyword="open source LLM weights fine tuning",
        macro_cluster="AI & Computing",
        proximity_role="close_pair_b1_open_models",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=35,
    ),
    RunSpec(
        slug="en_ai_regulation_news",
        seed_keyword="AI regulation safety governance policy",
        macro_cluster="AI & Computing",
        proximity_role="close_pair_b2_regulation_en_twin",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="id_ai_regulation_news",
        seed_keyword="regulasi kecerdasan buatan AI Indonesia",
        macro_cluster="AI & Computing",
        proximity_role="close_pair_b2_regulation_id_twin",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="id_ai_adoption_web",
        seed_keyword="penerapan AI teknologi digital Indonesia",
        macro_cluster="AI & Computing",
        proximity_role="close_id_ai_general",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    # --- 2. Cross-Domain Bridge (AI <-> Energy) ---
    RunSpec(
        slug="en_bridge_ai_power_news",
        seed_keyword="AI data center electricity demand power grid",
        macro_cluster="AI-Energy Bridge",
        proximity_role="bridge_ai_to_energy",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_bridge_ai_power_web",
        seed_keyword="data center energy consumption nuclear renewable",
        macro_cluster="AI-Energy Bridge",
        proximity_role="bridge_ai_to_energy",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    # --- 3. Climate & Energy ---
    RunSpec(
        slug="en_energy_solar_wind_news",
        seed_keyword="solar wind renewable energy power grid",
        macro_cluster="Climate & Energy",
        proximity_role="close_pair_c1_renewables_en_twin",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="id_energy_renewable_news",
        seed_keyword="energi terbarukan PLTS transisi energi Indonesia",
        macro_cluster="Climate & Energy",
        proximity_role="close_pair_c1_renewables_id_twin",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_energy_ev_battery_news",
        seed_keyword="electric vehicle lithium battery supply chain",
        macro_cluster="Climate & Energy",
        proximity_role="close_pair_c2_ev_battery_en_twin",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="id_energy_ev_nickel_news",
        seed_keyword="baterai kendaraan listrik hilirisasi nikel Indonesia",
        macro_cluster="Climate & Energy",
        proximity_role="close_pair_c2_ev_battery_id_twin",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_energy_ev_battery_web",
        seed_keyword="solid state EV battery technology explained",
        macro_cluster="Climate & Energy",
        proximity_role="close_pair_c2_ev_battery_web",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    RunSpec(
        slug="en_climate_carbon_web",
        seed_keyword="direct air carbon capture climate policy",
        macro_cluster="Climate & Energy",
        proximity_role="moderate_neighbor_carbon",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    # --- 4. Finance & Macroeconomics ---
    RunSpec(
        slug="en_fin_rates_inflation_news",
        seed_keyword="central bank interest rate inflation policy",
        macro_cluster="Finance & Macro",
        proximity_role="very_close_pair_d1_rates_en_twin",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=40,
    ),
    RunSpec(
        slug="id_fin_bi_rate_news",
        seed_keyword="suku bunga Bank Indonesia inflasi rupiah",
        macro_cluster="Finance & Macro",
        proximity_role="very_close_pair_d1_rates_id_twin",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=40,
    ),
    RunSpec(
        slug="en_fin_bond_yields_news",
        seed_keyword="treasury sovereign bond yields fiscal deficit",
        macro_cluster="Finance & Macro",
        proximity_role="very_close_pair_d2_bonds",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_fin_crypto_etf_news",
        seed_keyword="bitcoin cryptocurrency ETF regulation market",
        macro_cluster="Finance & Macro",
        proximity_role="moderate_neighbor_crypto_en_twin",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="id_fin_crypto_web",
        seed_keyword="investasi kripto bitcoin aset digital Indonesia",
        macro_cluster="Finance & Macro",
        proximity_role="moderate_neighbor_crypto_id_twin",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=30,
    ),
    # --- 5. Health & Biotech ---
    RunSpec(
        slug="en_health_glp1_news",
        seed_keyword="GLP-1 weight loss drug obesity clinical trial",
        macro_cluster="Health & Biotech",
        proximity_role="very_close_pair_e1_glp1",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_health_mrna_web",
        seed_keyword="mRNA cancer vaccine immunotherapy mechanism",
        macro_cluster="Health & Biotech",
        proximity_role="very_close_pair_e2_mrna",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=35,
    ),
    RunSpec(
        slug="id_health_mental_web",
        seed_keyword="kesehatan mental generasi muda Indonesia",
        macro_cluster="Health & Biotech",
        proximity_role="moderate_neighbor_id_health",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=35,
    ),
    # --- 6. Sports & Gaming (distant outlier anchor) ---
    RunSpec(
        slug="en_sports_football_news",
        seed_keyword="UEFA Champions League football tactics match",
        macro_cluster="Sports & Gaming",
        proximity_role="outlier_pair_f1_football_en_twin",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="id_sports_timnas_news",
        seed_keyword="timnas sepak bola Indonesia kualifikasi Piala Dunia",
        macro_cluster="Sports & Gaming",
        proximity_role="outlier_pair_f1_football_id_twin",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("bing", "google"),
        content_focus="news",
        max_results=35,
    ),
    RunSpec(
        slug="en_gaming_esports_web",
        seed_keyword="esports competitive gaming tournament meta",
        macro_cluster="Sports & Gaming",
        proximity_role="outlier_pair_f2_esports",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("searxng",),
        content_focus="general_web",
        max_results=35,
    ),
    # --- 7. Direct RSS/Atom (News + Non-News Tech/Science Blogs) ---
    RunSpec(
        slug="rss_news_bbc_world_tech",
        seed_keyword="BBC News World and Technology RSS",
        macro_cluster="News Wire RSS",
        proximity_role="direct_rss_news_en",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("rss",),
        content_focus="news",
        max_results=40,
        early_stop_threshold=0.8,
        target_domains=(
            "https://feeds.bbci.co.uk/news/world/rss.xml",
            "https://feeds.bbci.co.uk/news/technology/rss.xml",
        ),
    ),
    RunSpec(
        slug="rss_news_id_antara",
        seed_keyword="ANTARA News Indonesia terkini RSS",
        macro_cluster="News Wire RSS",
        proximity_role="direct_rss_news_id_wire",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("rss",),
        content_focus="news",
        max_results=25,
        early_stop_threshold=0.8,
        target_domains=("https://www.antaranews.com/rss/terkini.xml",),
    ),
    RunSpec(
        slug="rss_news_id_cnbc",
        seed_keyword="CNBC Indonesia bisnis ekonomi RSS",
        macro_cluster="Finance & Macro",
        proximity_role="direct_rss_news_id_finance",
        locale="id-ID",
        timezone_id="Asia/Jakarta",
        search_engines=("rss",),
        content_focus="news",
        max_results=25,
        early_stop_threshold=0.8,
        target_domains=("https://www.cnbcindonesia.com/news/rss",),
    ),
    RunSpec(
        slug="rss_blogs_hn_simonwillison",
        seed_keyword="Hacker News and Simon Willison dev blogs",
        macro_cluster="AI & Computing",
        proximity_role="direct_rss_dev_blogs_atom",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("rss",),
        content_focus="general_web",
        max_results=45,
        early_stop_threshold=0.8,
        target_domains=(
            "https://hnrss.org/frontpage",
            "https://simonwillison.net/atom/everything/",
        ),
    ),
    RunSpec(
        slug="rss_science_arstechnica_sciencedaily",
        seed_keyword="Ars Technica and ScienceDaily longform science",
        macro_cluster="Science & Tech Longform",
        proximity_role="direct_rss_science_magazines",
        locale="en-US",
        timezone_id="UTC",
        search_engines=("rss",),
        content_focus="general_web",
        max_results=45,
        early_stop_threshold=0.8,
        target_domains=(
            "https://feeds.arstechnica.com/arstechnica/index",
            "https://www.sciencedaily.com/rss/top/science.xml",
        ),
    ),
)


class _TelemetryFileHandler(logging.Handler):
    """Mirror structured JSON telemetry records into a JSONL file."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.setFormatter(JsonLogFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(f"{line}\n")
        except Exception:
            self.handleError(record)


def _load_state(path: Path) -> set[str]:
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return set(data.get("completed_slugs", []))


def _save_state(path: Path, completed: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"completed_slugs": sorted(completed)}, indent=2) + "\n",
        encoding="utf-8",
    )


def _load_seen_urls(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _save_seen_urls(path: Path, urls: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(sorted(urls)) + ("\n" if urls else ""), encoding="utf-8")


def _write_manifest(path: Path, runs: Sequence[RunSpec]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "total_runs": len(runs),
        "runs": [asdict(run) for run in runs],
        "by_seed_keyword": {run.seed_keyword: asdict(run) for run in runs},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def build_audit_report(out_dir: Path) -> dict[str, Any]:
    """Validate corpus.jsonl and compute yield, diversity, and fallback health metrics."""
    corpus_path = out_dir / "corpus.jsonl"
    manifest_path = out_dir / "manifest.json"
    telemetry_path = out_dir / "telemetry.jsonl"

    manifest = (
        json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    )
    by_kw: dict[str, dict[str, Any]] = manifest.get("by_seed_keyword", {})

    records: list[ArticleRecord] = []
    invalid_lines = 0
    if corpus_path.exists():
        for raw_line in corpus_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            try:
                records.append(ArticleRecord.model_validate_json(raw_line))
            except Exception:
                invalid_lines += 1

    usable_statuses = {ExtractionStatus.SUCCESS, ExtractionStatus.PARTIAL_NO_DATE}
    status_counts = Counter(r.extraction_status.value for r in records)
    usable_records = [r for r in records if r.extraction_status in usable_statuses]

    by_engine: dict[str, Counter[str]] = defaultdict(Counter)
    by_cluster: dict[str, Counter[str]] = defaultdict(Counter)
    by_focus: dict[str, Counter[str]] = defaultdict(Counter)
    lang_counts: Counter[str] = Counter()
    domain_counts: Counter[str] = Counter()

    for rec in records:
        status = rec.extraction_status.value
        by_engine[rec.search_engine][status] += 1
        meta = by_kw.get(rec.seed_keyword, {})
        cluster = meta.get("macro_cluster", "unknown")
        focus = meta.get("content_focus", "unknown")
        by_cluster[cluster][status] += 1
        by_focus[focus][status] += 1
        if rec.extraction_status in usable_statuses:
            lang_counts[rec.language or "unknown"] += 1
            if rec.source_domain:
                domain_counts[rec.source_domain] += 1

    def _summarize_group(group: dict[str, Counter[str]]) -> dict[str, dict[str, Any]]:
        summary: dict[str, dict[str, Any]] = {}
        for key, counts in sorted(group.items()):
            total = sum(counts.values())
            usable = counts.get("SUCCESS", 0) + counts.get("PARTIAL_NO_DATE", 0)
            summary[key] = {
                "total": total,
                "usable": usable,
                "usable_pct": round(100.0 * usable / total, 1) if total else 0.0,
                "statuses": dict(counts),
            }
        return summary

    nonempty_hashes = [r.content_hash for r in usable_records if r.content_hash]
    word_counts = sorted(r.word_count for r in usable_records)
    word_stats: dict[str, int | float] = {}
    if word_counts:
        p90_idx = min(len(word_counts) - 1, int(0.9 * len(word_counts)))
        word_stats = {
            "min": word_counts[0],
            "median": statistics.median(word_counts),
            "p90": word_counts[p90_idx],
            "max": word_counts[-1],
        }

    fallback_triggers = 0
    total_elapsed_sec = 0.0
    if telemetry_path.exists():
        for raw_line in telemetry_path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "browser_fallback_triggered":
                fallback_triggers += 1
            elif event.get("event") == "scrape_complete":
                total_elapsed_sec += float(event.get("elapsed_sec", 0.0))

    total = len(records)
    usable_n = len(usable_records)
    report: dict[str, Any] = {
        "total_records": total,
        "invalid_jsonl_lines": invalid_lines,
        "unique_canonical_urls": len({r.canonical_url for r in records}),
        "usable_records": usable_n,
        "usable_pct": round(100.0 * usable_n / total, 1) if total else 0.0,
        "unique_usable_content_hashes": len(set(nonempty_hashes)),
        "syndication_duplicates_in_usable": len(nonempty_hashes) - len(set(nonempty_hashes)),
        "status_counts": {s.value: status_counts.get(s.value, 0) for s in ExtractionStatus},
        "date_estimated_pct_of_usable": (
            round(100.0 * sum(1 for r in usable_records if r.is_date_estimated) / usable_n, 1)
            if usable_n
            else 0.0
        ),
        "word_count_stats_usable": word_stats,
        "by_search_engine": _summarize_group(by_engine),
        "by_content_focus": _summarize_group(by_focus),
        "by_macro_cluster": _summarize_group(by_cluster),
        "usable_by_language": dict(lang_counts.most_common()),
        "top_25_usable_domains": dict(domain_counts.most_common(25)),
        "browser_fallback_triggers": fallback_triggers,
        "sum_scrape_elapsed_sec": round(total_elapsed_sec, 2),
    }

    report_path = out_dir / "audit_report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


async def execute_batch(
    runs: Sequence[RunSpec],
    *,
    out_dir: Path,
    searxng_url: str,
    concurrency: int,
    browser_fallback: bool,
    inter_run_pause: float = 1.0,
) -> dict[str, Any]:
    """Run a resumable sequence of scrape jobs and emit corpus + telemetry + audit report."""
    out_dir.mkdir(parents=True, exist_ok=True)
    corpus_path = out_dir / "corpus.jsonl"
    state_path = out_dir / "state.json"
    seen_path = out_dir / "seen_urls.txt"
    telemetry_path = out_dir / "telemetry.jsonl"
    manifest_path = out_dir / "manifest.json"

    _write_manifest(manifest_path, runs)

    logger = get_logger()
    file_handler = _TelemetryFileHandler(telemetry_path)
    logger.addHandler(file_handler)

    completed = _load_state(state_path)
    seen_urls = _load_seen_urls(seen_path)
    settings = ScraperSettings(
        concurrency=concurrency,
        searxng_url=searxng_url,
        min_delay=0.3,
        max_delay=0.9,
        max_retries=2,
        http_timeout=20.0,
        browser_timeout_ms=25_000,
    )

    try:
        for idx, run in enumerate(runs, start=1):
            if run.slug in completed:
                print(f"[{idx}/{len(runs)}] SKIP (already done): {run.slug}", file=sys.stderr)
                continue

            engines_str = ",".join(run.search_engines)
            print(
                f"[{idx}/{len(runs)}] START {run.slug} "
                f"(engines={engines_str}, locale={run.locale}, max={run.max_results})",
                file=sys.stderr,
                flush=True,
            )
            config = ScrapeConfig(
                seed_keyword=run.seed_keyword,
                search_engines=list(run.search_engines),
                target_domains=list(run.target_domains) if run.target_domains else None,
                max_results=run.max_results,
                early_stop_threshold=run.early_stop_threshold,
                locale=run.locale,
                timezone_id=run.timezone_id,
                known_urls=seen_urls,
            )

            started = time.monotonic()
            with JsonlWriter(corpus_path, append=True) as writer:
                records = await run_scrape(
                    config,
                    known_urls=seen_urls,
                    output_writer=writer,
                    concurrency=concurrency,
                    browser_fallback=browser_fallback,
                    settings=settings,
                )

            for rec in records:
                seen_urls.add(rec.canonical_url)
            completed.add(run.slug)
            _save_seen_urls(seen_path, seen_urls)
            _save_state(state_path, completed)

            counts = Counter(r.extraction_status.value for r in records)
            elapsed = round(time.monotonic() - started, 1)
            print(
                f"[{idx}/{len(runs)}] DONE  {run.slug} in {elapsed}s -> "
                f"n={len(records)} {dict(counts)}",
                file=sys.stderr,
                flush=True,
            )
            if inter_run_pause > 0 and idx < len(runs):
                await asyncio.sleep(inter_run_pause)
    finally:
        logger.removeHandler(file_handler)

    return build_audit_report(out_dir)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pilot or grand scrape + diagnostic audit.")
    parser.add_argument("--mode", choices=("pilot", "grand", "audit"), required=True)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--searxng-url", default=DEFAULT_SEARXNG_URL)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--no-browser-fallback", action="store_true")
    args = parser.parse_args(argv)

    default_dir = Path("data/pilot_scrape") if args.mode == "pilot" else Path("data/grand_scrape")
    out_dir = args.out_dir or default_dir

    if args.mode == "audit":
        report = build_audit_report(out_dir)
    else:
        runs = PILOT_RUNS if args.mode == "pilot" else GRAND_RUNS
        report = asyncio.run(
            execute_batch(
                runs,
                out_dir=out_dir,
                searxng_url=args.searxng_url,
                concurrency=args.concurrency,
                browser_fallback=not args.no_browser_fallback,
            )
        )

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
