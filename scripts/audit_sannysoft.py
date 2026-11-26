"""Compare raw vs. stealth headless Chromium against bot.sannysoft.com."""

import asyncio
import json
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from web_scraper.stealth import BrowserFetcher

SANNYSOFT_URL = "https://bot.sannysoft.com/"


class _TableParser(HTMLParser):
    """Extract table rows as lists of (css_classes, text) tuples from HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[tuple[set[str], str]]] = []
        self._in_tr = False
        self._in_td = False
        self._row: list[tuple[set[str], str]] = []
        self._td_classes: set[str] = set()
        self._td_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._in_tr = True
            self._row = []
        elif tag == "td" and self._in_tr:
            self._in_td = True
            attr_map = dict(attrs)
            self._td_classes = set((attr_map.get("class") or "").split())
            self._td_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_td:
            self._td_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._in_td:
            self._in_td = False
            text = " ".join("".join(self._td_parts).split())
            self._row.append((self._td_classes, text))
        elif tag == "tr" and self._in_tr:
            self._in_tr = False
            if len(self._row) >= 2:
                self.rows.append(self._row)


def parse_sannysoft_results(raw_html: str) -> dict[str, Any]:
    """Summarize passed and failed Sannysoft fingerprint rows."""
    parser = _TableParser()
    parser.feed(raw_html)

    passed_count = 0
    failed_tests: list[dict[str, str]] = []
    for row in parser.rows:
        name = row[0][1]
        classes, result_text = next(
            (cell for cell in row[1:] if {"passed", "failed"} & cell[0]),
            row[1],
        )
        if "failed" in classes:
            failed_tests.append({"name": name, "result": result_text})
        elif "passed" in classes:
            passed_count += 1

    return {
        "passed_count": passed_count,
        "failed_count": len(failed_tests),
        "failed_tests": failed_tests,
    }


async def run_audit(*, use_stealth: bool, screenshot_path: Path) -> dict[str, Any]:
    """Fetch Sannysoft once and return the parsed pass/fail summary."""
    async with BrowserFetcher(headless=True, use_stealth=use_stealth) as fetcher:
        result = await fetcher.fetch(
            SANNYSOFT_URL,
            wait_until="networkidle",
            settle_ms=1500,
            screenshot_path=screenshot_path,
        )

    if result.html is None:
        return {"error": result.error or "Empty HTML response"}
    return parse_sannysoft_results(result.html)


async def run_comparison() -> dict[str, Any]:
    """Run raw Playwright vs. stealth Playwright side-by-side."""
    raw = await run_audit(use_stealth=False, screenshot_path=Path("data/sannysoft_raw.png"))
    stealth = await run_audit(use_stealth=True, screenshot_path=Path("data/sannysoft_stealth.png"))
    return {"raw": raw, "stealth": stealth}


def main() -> int:
    report = asyncio.run(run_comparison())
    print(json.dumps(report, indent=2))
    has_error = "error" in report["raw"] or "error" in report["stealth"]
    return 1 if has_error else 0


if __name__ == "__main__":
    sys.exit(main())
