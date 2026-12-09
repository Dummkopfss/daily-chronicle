"""Offline performance and editorial evaluation using saved RSS fixtures."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures"
sys.path.insert(0, str(PROJECT_ROOT))

import newspaper


FEEDS = {
    "Alpha Feed": "feed_alpha.xml",
    "Beta Feed": "feed_beta.xml",
    "Trusted Source": "feed_trusted.xml",
}
SECTIONS = {
    "Test Desk": [(name, f"https://example.com/{name.lower().replace(' ', '-')}")
                  for name in FEEDS]
}
TRUSTED = {"Trusted Source"}


class RenderedEditionParser(HTMLParser):
    """Extract the editorial outcomes represented by render_sections HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self.filtered: list[str] = []
        self._card: dict | None = None
        self._capture: str | None = None
        self._text: list[str] = []
        self._in_filtered_list = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = attributes.get("class", "").split()
        if tag == "article" and "story" in classes:
            self._card = {"headline": "", "coverage": []}
            self.cards.append(self._card)
        elif tag == "h3" and self._card is not None:
            self._capture = "headline"
            self._text = []
        elif tag == "div" and "also" in classes and self._card is not None:
            self._capture = "coverage"
            self._text = []
        elif tag == "details" and "failures" in classes:
            self._in_filtered_list = True
        elif tag == "li" and self._in_filtered_list:
            self._capture = "filtered"
            self._text = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h3", "div", "li") and self._capture:
            text = "".join(self._text).strip()
            if self._capture == "headline" and self._card is not None:
                self._card["headline"] = text
            elif self._capture == "coverage" and self._card is not None:
                self._card["coverage"] = [
                    outlet.strip() for outlet in text.removeprefix("Also covered by").split("·")
                    if outlet.strip()
                ]
            elif self._capture == "filtered":
                self.filtered.append(text)
            self._capture = None
            self._text = []
        elif tag == "article":
            self._card = None
        elif tag == "details":
            self._in_filtered_list = False

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._text.append(data)


def load_fixture_feeds() -> dict[str, list[dict]]:
    return {
        name: newspaper.parse_feed((FIXTURE_DIR / filename).read_bytes(), name)
        for name, filename in FEEDS.items()
    }


def render_fixture(results: dict[str, list[dict]], threshold: float) -> str:
    with (
        patch.object(newspaper, "RSS_SECTIONS", SECTIONS),
        patch.object(newspaper, "TRUSTED", TRUSTED),
        patch.object(newspaper, "SAME_STORY_THRESHOLD", threshold),
        patch.object(newspaper.time, "time", return_value=1700000000),
    ):
        return newspaper.render_sections(results)


def extract_outcomes(rendered: str) -> dict:
    parser = RenderedEditionParser()
    parser.feed(rendered)
    return {
        "cards": parser.cards,
        "filtered": parser.filtered,
    }


def evaluate_editorial(thresholds: list[float]) -> int:
    expected = json.loads(
        (FIXTURE_DIR / "editorial_expectations.json").read_text(encoding="utf-8")
    )
    expected_snapshot = (
        FIXTURE_DIR / "render_sections.html"
    ).read_text(encoding="utf-8").rstrip("\n")
    results = load_fixture_feeds()
    failed = False

    print("Editorial fixture: saved RSS inputs; no network requests.")
    for threshold in thresholds:
        rendered = render_fixture(results, threshold)
        outcome = extract_outcomes(rendered)
        headlines = [card["headline"] for card in outcome["cards"]]
        coverage = {card["headline"]: card["coverage"] for card in outcome["cards"]}
        expected_coverage = expected["expected_coverage"]
        differences = {
            "missing_cards": sorted(set(expected["expected_cards"]) - set(headlines)),
            "unexpected_cards": sorted(set(headlines) - set(expected["expected_cards"])),
            "coverage_changed": {
                headline: {"expected": expected_coverage.get(headline, []), "actual": outlets}
                for headline, outlets in coverage.items()
                if expected_coverage.get(headline, []) != outlets
            },
            "missing_filtered": sorted(set(expected["expected_filtered"]) - set(outcome["filtered"])),
            "unexpected_filtered": sorted(set(outcome["filtered"]) - set(expected["expected_filtered"])),
        }
        snapshot_matches = rendered == expected_snapshot
        is_baseline = threshold == newspaper.SAME_STORY_THRESHOLD
        labels_match = not any(differences.values())
        failed |= is_baseline and not (labels_match and snapshot_matches)
        print(
            f"\nthreshold={threshold:.3f}: "
            f"{'MATCHES LABELS' if labels_match else 'REVIEW REQUIRED'}; "
            f"{len(headlines)} cards, {len(outcome['filtered'])} filtered, "
            f"snapshot={'match' if snapshot_matches else 'differs'}"
        )
        for headline, note in expected["editorial_notes"].items():
            print(f"  label: {headline} — {note}")
        if any(differences.values()):
            print(f"  differences: {json.dumps(differences, ensure_ascii=False, sort_keys=True)}")
        if not is_baseline:
            print("  Note: threshold variants are experiments, not approved editorial changes.")

    return int(failed)


def clear_caches() -> None:
    for function in (
        newspaper.term_regex,
        newspaper.interest,
        newspaper.split_publisher,
        newspaper.outlet_key,
        newspaper.headline_tokens,
    ):
        function.cache_clear()


def make_scaled_xml(payload: bytes, scale: int) -> bytes:
    """Replicate saved RSS items with distinct titles and links for stress tests."""
    original_root = ET.fromstring(payload)
    channel = original_root.find("channel")
    if channel is None:
        raise ValueError("benchmark RSS fixture has no channel")
    root = ET.Element("rss", original_root.attrib)
    scaled_channel = ET.SubElement(root, "channel")
    for child in original_root.findall("./channel/*"):
        if child.tag != "item":
            scaled_channel.append(child)
            continue
        for copy_number in range(scale):
            item = ET.fromstring(ET.tostring(child, encoding="utf-8"))
            title = item.find("title")
            link = item.find("link")
            if title is not None:
                title.text = f"{title.text or 'Untitled'} benchmark model {copy_number}"
            if link is not None:
                link.text = f"{(link.text or '').strip()}?copy={copy_number}"
            scaled_channel.append(item)
    return ET.tostring(root, encoding="utf-8")


def benchmark(runs: int, scales: list[int]) -> None:
    rss_bytes = {
        name: (FIXTURE_DIR / filename).read_bytes()
        for name, filename in FEEDS.items()
    }
    benchmark_sections = {
        "Benchmark Desk": [(name, "") for name in FEEDS]
    }
    print("Performance benchmark: saved local RSS fixtures; network excluded.")
    print(f"Median of {runs} runs; caches cleared before each measured run.")

    for scale in [1, *scales]:
        scaled_bytes = {
            source: payload if scale == 1 else make_scaled_xml(payload, scale)
            for source, payload in rss_bytes.items()
        }
        parse_samples = []
        render_samples = []
        parsed_count = 0
        render_count = 0
        for _ in range(runs):
            clear_caches()
            started = time.perf_counter()
            parsed = {
                source: newspaper.parse_feed(payload, source)
                for source, payload in scaled_bytes.items()
            }
            parse_samples.append(time.perf_counter() - started)
            parsed_count = sum(map(len, parsed.values()))
            clear_caches()
            with (
                patch.object(newspaper, "RSS_SECTIONS", benchmark_sections),
                patch.object(newspaper.time, "time", return_value=1700000000),
            ):
                started = time.perf_counter()
                newspaper.render_sections(parsed)
                render_samples.append(time.perf_counter() - started)
            render_count = sum(map(len, parsed.values()))

        print(
            f"  scale={scale:>4}x | parsed items={parsed_count:>5} "
            f"render items={render_count:>5} | "
            f"parse median={statistics.median(parse_samples) * 1000:>8.3f} ms | "
            f"render median={statistics.median(render_samples) * 1000:>8.3f} ms"
        )
    print("Synthetic scaling measures stress behavior, not live-run latency or editorial quality.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=("all", "benchmark", "editorial"),
        nargs="?",
        default="all",
    )
    parser.add_argument("--runs", type=int, default=9, help="benchmark repetitions")
    parser.add_argument(
        "--scales",
        type=int,
        nargs="+",
        default=[10, 50],
        help="synthetic render scale factors (default: 10 50)",
    )
    parser.add_argument(
        "--thresholds",
        type=float,
        nargs="+",
        default=[newspaper.SAME_STORY_THRESHOLD],
        help="story-similarity thresholds to compare offline",
    )
    args = parser.parse_args()
    if args.runs < 1 or any(scale < 1 for scale in args.scales):
        parser.error("--runs and all --scales values must be positive")
    if any(not 0 <= threshold <= 1 for threshold in args.thresholds):
        parser.error("thresholds must be between 0 and 1")

    result = 0
    if args.mode in ("all", "editorial"):
        result |= evaluate_editorial(args.thresholds)
    if args.mode in ("all", "benchmark"):
        benchmark(args.runs, args.scales)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
