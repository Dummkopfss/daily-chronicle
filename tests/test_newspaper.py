import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import newspaper
from tools import evaluate_newspaper


class NewspaperBehaviorTests(unittest.TestCase):
    def test_parse_feed_rss_preserves_age_and_sort_behavior(self):
        xml = b"""<?xml version="1.0"?>
        <rss><channel>
          <item><title>Old story &amp; test</title><link>https://example.com/old</link>
          <description>&lt;p&gt;Old summary&lt;/p&gt;</description><pubDate>Sat, 01 Jan 2000 00:00:00 GMT</pubDate></item>
          <item><title>New story</title><link>https://example.com/new</link>
          <description>New summary</description><pubDate>Sat, 01 Jan 2099 00:00:00 GMT</pubDate></item>
        </channel></rss>"""

        articles = newspaper.parse_feed(xml, "Example")

        self.assertEqual([a["title"] for a in articles], ["New story"])
        self.assertEqual(articles[0]["link"], "https://example.com/new")

    def test_parse_feed_atom_accepts_default_and_explicit_alternate_links(self):
        xml = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry><title>Default link</title><link href="https://example.com/default"/>
          <published>2099-01-01T00:00:00Z</published></entry>
          <entry><title>Explicit link</title><link rel="alternate" href="https://example.com/explicit"/>
          <updated>2099-01-01T00:00:00Z</updated></entry>
          <entry><title>Self link</title><link rel="self" href="https://example.com/feed"/>
          <updated>2099-01-01T00:00:00Z</updated></entry>
        </feed>"""

        articles = newspaper.parse_feed(xml, "Atom Feed")

        self.assertEqual(
            {a["title"]: a["link"] for a in articles},
            {
                "Default link": "https://example.com/default",
                "Explicit link": "https://example.com/explicit",
            },
        )

    def test_parse_feed_rejects_missing_and_malformed_urls(self):
        xml = b"""<rss><channel>
          <item><title>No link</title><description>Test</description><pubDate>Sat, 01 Jan 2099 00:00:00 GMT</pubDate></item>
          <item><title>Relative link</title><link>/relative</link><pubDate>Sat, 01 Jan 2099 00:00:00 GMT</pubDate></item>
          <item><title>Hostless link</title><link>https://</link><pubDate>Sat, 01 Jan 2099 00:00:00 GMT</pubDate></item>
        </channel></rss>"""

        self.assertEqual(newspaper.parse_feed(xml, "Example"), [])

    def test_keyword_matching_preserves_wildcard_and_whole_word_behavior(self):
        self.assertGreater(newspaper.matches("Best GPU deals", ["best * deals"]), 0)
        self.assertEqual(newspaper.matches("A GPU deal", ["deal"]), 1)
        self.assertEqual(newspaper.matches("A dealership", ["deal"]), 0)
        self.assertGreater(newspaper.matches("Claude AI Releases", ["Claude"]), 0)

    def test_publisher_extraction_and_same_outlet_behavior(self):
        headline, outlet = newspaper.split_publisher(
            "Nvidia launches chip - Reuters - Reuters",
            "AI Research Wire",
        )
        self.assertEqual(headline, "Nvidia launches chip")
        self.assertEqual(outlet, "Reuters")
        self.assertTrue(newspaper.same_outlet("techcrunch", "techcrunchai"))
        self.assertFalse(newspaper.same_outlet("tech", "technology"))

    def test_rendered_story_selection_matches_uncached_similarity_path(self):
        sections = {
            "Test Desk": [
                ("Alpha Feed", "https://example.com/alpha"),
                ("Beta Feed", "https://example.com/beta"),
                ("Trusted Source", "https://example.com/trusted"),
            ]
        }
        fixture_dir = PROJECT_ROOT / "tests" / "fixtures"
        results = {
            "Alpha Feed": newspaper.parse_feed(
                (fixture_dir / "feed_alpha.xml").read_bytes(),
                "Alpha Feed",
            ),
            "Beta Feed": newspaper.parse_feed(
                (fixture_dir / "feed_beta.xml").read_bytes(),
                "Beta Feed",
            ),
            "Trusted Source": newspaper.parse_feed(
                (fixture_dir / "feed_trusted.xml").read_bytes(),
                "Trusted Source",
            ),
        }
        expected = (fixture_dir / "render_sections.html").read_text(encoding="utf-8").rstrip("\n")
        original_similarity = newspaper.story_similarity
        uncached_similarity = lambda a, b, weight, totals=None: original_similarity(a, b, weight)
        with (
            patch.object(newspaper, "RSS_SECTIONS", sections),
            patch.object(newspaper, "TRUSTED", {"Trusted Source"}),
            patch.object(newspaper.time, "time", return_value=1700000000),
        ):
            optimized = newspaper.render_sections(results)
            with (
                patch.object(newspaper, "story_similarity", uncached_similarity),
                patch.object(newspaper, "interest", newspaper.interest.__wrapped__),
                patch.object(newspaper, "split_publisher", newspaper.split_publisher.__wrapped__),
                patch.object(newspaper, "headline_tokens", newspaper.headline_tokens.__wrapped__),
                patch.object(newspaper, "outlet_key", newspaper.outlet_key.__wrapped__),
            ):
                baseline = newspaper.render_sections(results)

        self.assertEqual(optimized, baseline)
        self.assertEqual(optimized, expected)
        self.assertIn("Nvidia launches new GPU", optimized)
        self.assertIn("Also covered by", optimized)
        self.assertIn("A story without an interest keyword", optimized)
        self.assertIn("1 headlines filtered out", optimized)

    def test_editorial_harness_keeps_baseline_and_flags_changed_merge(self):
        results = evaluate_newspaper.load_fixture_feeds()
        baseline = evaluate_newspaper.extract_outcomes(
            evaluate_newspaper.render_fixture(results, 0.25)
        )
        changed = evaluate_newspaper.extract_outcomes(
            evaluate_newspaper.render_fixture(results, 0.75)
        )

        self.assertEqual(
            [card["headline"] for card in baseline["cards"]],
            ["Nvidia launches new GPU", "A story without an interest keyword"],
        )
        self.assertEqual(baseline["cards"][0]["coverage"], ["Beta Feed"])
        self.assertEqual(
            [card["headline"] for card in changed["cards"]],
            [
                "Nvidia launches new GPU",
                "Nvidia unveils new GPU",
                "A story without an interest keyword",
            ],
        )
        self.assertEqual(changed["cards"][0]["coverage"], [])

    def test_external_reddit_host_detection(self):
        self.assertTrue(newspaper.is_reddit_host("reddit.com"))
        self.assertTrue(newspaper.is_reddit_host("old.reddit.com"))
        self.assertTrue(newspaper.is_reddit_host("redd.it"))
        self.assertFalse(newspaper.is_reddit_host("evilreddit.com"))
        self.assertFalse(newspaper.is_reddit_host("reddit.com.evil.example"))

    def test_link_tag_escapes_html_and_uses_noopener(self):
        tag = newspaper.link_tag(
            'https://example.com/?q="a&b"',
            "<Story & news>",
            'A "title"',
        )
        self.assertIn("target=\"_blank\"", tag)
        self.assertIn('rel="noopener"', tag)
        self.assertIn("&lt;Story &amp; news&gt;", tag)

    def test_malformed_reddit_payload_returns_error_without_crashing(self):
        with patch.object(newspaper, "http_get", return_value=json.dumps({"unexpected": []}).encode()):
            posts, error = newspaper.fetch_subreddit("MachineLearning", 15)

        self.assertEqual(posts, [])
        self.assertIn("unexpected", error)

    def test_http_422_body_remains_available_to_existing_reddit_retry_handler(self):
        response = newspaper.urllib.error.HTTPError(
            "https://example.com",
            422,
            "Unprocessable Entity",
            {},
            io.BytesIO(b"query timed out"),
        )
        with (
            patch.object(newspaper, "DEADLINE", newspaper.time.time() + 10),
            patch.object(newspaper.urllib.request, "urlopen", side_effect=response),
        ):
            with self.assertRaises(newspaper.urllib.error.HTTPError) as raised:
                newspaper.http_get("https://example.com", attempts=1)

        self.assertIn("query timed out", raised.exception.read().decode())
        raised.exception.close()

    def test_http_get_stops_when_deadline_expires_during_response_read(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.read1.return_value = b"partial response"
        with (
            patch.object(newspaper, "DEADLINE", 1),
            patch.object(newspaper.time, "time", side_effect=[0, 0, 0, 2]),
            patch.object(newspaper.urllib.request, "urlopen", return_value=response),
        ):
            with self.assertRaisesRegex(TimeoutError, "while reading response"):
                newspaper.http_get("https://example.com")

    def test_http_get_still_retries_transient_socket_timeouts(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.read1.side_effect = [b"complete response", b""]
        with (
            patch.object(newspaper, "DEADLINE", float("inf")),
            patch.object(
                newspaper.urllib.request,
                "urlopen",
                side_effect=[TimeoutError("temporary socket timeout"), response],
            ),
            patch.object(newspaper, "pause"),
        ):
            body = newspaper.http_get("https://example.com")

        self.assertEqual(body, b"complete response")

    def test_reddit_payload_filters_scores_sticky_and_removed_posts(self):
        payload = {
            "data": [
                {"id": "a", "score": 50, "title": "Valid", "selftext": ""},
                {"id": "b", "score": 10, "title": "Low score", "selftext": ""},
                {"id": "c", "score": 500, "title": "Sticky", "selftext": "", "stickied": True},
                {"id": "d", "score": 500, "title": "Removed", "selftext": "[removed]"},
            ]
        }
        with patch.object(newspaper, "http_get", return_value=json.dumps(payload).encode()):
            posts, error = newspaper.fetch_subreddit("MachineLearning", 15)

        self.assertEqual(error, "")
        self.assertEqual([p["id"] for p in posts], ["a"])

    def test_reddit_optional_age_validation_rejects_out_of_window_posts(self):
        now = 1700000000
        payload = {
            "data": [
                {"id": "old", "score": 50, "created_utc": now - (97 * 3600)},
                {"id": "boundary", "score": 40, "created_utc": now - (96 * 3600)},
                {"id": "current", "score": 30, "created_utc": now - (36 * 3600)},
                {"id": "new", "score": 20, "created_utc": now - (35 * 3600)},
            ]
        }
        with (
            patch.object(newspaper.time, "time", return_value=now),
            patch.object(newspaper, "http_get", return_value=json.dumps(payload).encode()),
        ):
            posts, error = newspaper.fetch_subreddit("MachineLearning", 15)

        self.assertEqual(error, "")
        self.assertEqual({p["id"] for p in posts}, {"boundary", "current"})

    def test_atomic_write_replaces_destination_and_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "index.html"
            destination.write_text("old", encoding="utf-8")

            newspaper.atomic_write_text(destination, "new")

            self.assertEqual(destination.read_text(encoding="utf-8"), "new")
            self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_atomic_write_failure_preserves_existing_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "index.html"
            destination.write_text("previous edition", encoding="utf-8")
            with patch.object(newspaper.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    newspaper.atomic_write_text(destination, "new edition")

            self.assertEqual(destination.read_text(encoding="utf-8"), "previous edition")
            self.assertEqual(list(destination.parent.iterdir()), [destination])


if __name__ == "__main__":
    unittest.main()
