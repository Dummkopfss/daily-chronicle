"""
DAILY COMPUTE & PROOF: builds docs/index.html from RSS/Atom feeds and the
Arctic Shift Reddit archive. Run by the "Publish Morning Edition" VS Code task
or GitHub Actions.

Reddit note: Arctic Shift records posts the moment they are created and only fills in
real scores about 36 hours later, so the sidebar covers posts 36-96 hours old.
"""

import html
import http.client
import json
import math
import os
import re
import sys
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path


def gnews_url(query: str) -> str:
    encoded = urllib.parse.quote(f"{query} when:3d")
    return f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en"


# ── Configuration ─────────────────────────────────────────────────────────────

RSS_SECTIONS: dict[str, list[tuple[str, str]]] = {
    "Breaking AI, Labs & Frontier Breakthroughs": [
        ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
        ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
        ("The Decoder", "https://the-decoder.com/feed/"),
        ("Hacker News", "https://hnrss.org/frontpage?points=100"),
        ("OpenAI News", "https://openai.com/news/rss.xml"),
        ("Google AI", "https://blog.google/innovation-and-ai/technology/ai/rss/"),
        ("Anthropic Wire", gnews_url("Anthropic Claude")),
        ("AI Research & Proofs Wire",
         gnews_url("(Anthropic OR OpenAI OR DeepMind) (theorem OR benchmark OR breakthrough)")),
    ],
    "AI Policy, Business & Big Tech Scoops": [
        ("Ars Technica AI", "https://arstechnica.com/ai/feed/"),
        ("AI & Chip Policy Wire",
         gnews_url('"AI Congress" OR "AI regulation" OR "AI chip China" OR "OpenAI executive"')),
        ("Big Tech Business Wire",
         gnews_url("(Nvidia OR Anthropic OR OpenAI) -site:bloomberg.com -site:wsj.com "
                   "-site:ft.com -site:theinformation.com")),
        ("The Rundown Wire", gnews_url("site:therundown.ai")),
    ],
    "Silicon, GPUs, CPUs & Hardware Leaks": [
        ("VideoCardz Wire", gnews_url("site:videocardz.com")),
        ("TechSpot Wire", gnews_url("site:techspot.com")),
        ("Tom's Hardware", "https://www.tomshardware.com/feeds/all"),
        ("Phoronix Wire", gnews_url("site:phoronix.com")),
        ("Silicon & TSMC Wire", gnews_url('TSMC OR "AMD Zen" OR "Nvidia GPU" OR "RAM prices"')),
    ],
}

# (subreddit, minimum score)
NICHE_SUBREDDITS: list[tuple[str, int]] = [
    ("MachineLearning", 15), ("LocalLLaMA", 20), ("artificial", 25), ("deeplearning", 10),
    ("AI_Agents", 15), ("OpenAI", 30), ("Anthropic", 20), ("ClaudeAI", 25),
    ("ClaudeCode", 10), ("ChatGPTCoding", 15), ("GeminiAI", 10), ("GoogleGeminiAI", 15),
    ("singularity", 40), ("accelerate", 15), ("mathematics", 10), ("technology", 150),
    ("hardware", 30), ("nvidia", 25), ("Amd", 25), ("pcmasterrace", 300),
    ("programming", 50), ("cybersecurity", 25), ("cybernews", 5), ("Futurology", 100),
    ("coolgithubprojects", 10),
]

# ── Your taste: edit these lists ──────────────────────────────────────────────
# A headline needs at least one INTERESTS match and no SKIP match to make the page.
# Matching is on whole words, ignoring case. A trailing "s" is also accepted.
INTERESTS = [
    # labs, models and the people running them
    "Anthropic", "Claude", "OpenAI", "ChatGPT", "DeepMind", "Gemini", "Altman", "Amodei",
    "Jensen Huang", "CEO", "VP",
    "DeepSeek", "Qwen", "Mistral",
    # chips
    "Intel", "Ryzen",
    "Nvidia", "AMD", "Zen", "TSMC", "GPU", "CPU", "RTX", "Radeon",
    # math and research
    "Terence Tao", "mathematician", "theorem", "proof", "breakthrough", "benchmark",
    # AI coding
    "AI-written", "AI coding", "coding agent", "Claude Code", "Codex",
    # drama and policy
    "Congress", "lawsuit", "scandal", "affair", "leak", "leaked",
]
# Shopping and promo noise. "*" stands for one to three words, so "best * deals" matches
# "Best GPU deals". The phrases are specific on purpose: a bare "deal" or "review" would
# also drop real news such as "OpenAI signs $10B deal" or "Senate review of chip exports".
SKIP = [
    "best deals", "best * deals", "top deals", "daily deals", "deal alert", "on sale",
    "flash sale", "% off", "discount", "coupon", "promo code", "Prime Day",
    "Black Friday", "Cyber Monday", "giveaway", "sponsored", "webinar", "how to watch",
    "gift guide", "full review", "hands-on review", "review:", "unboxing",
    "$* off", "Best Buy",                          # retailer price cuts
    "elevated errors",                             # status-page incident posts
    "Ars Live",                                    # event promos
    "crypto market", "bitcoin", "ethereum",        # cryptocurrency, not cryptography
]

# Specialist sources: shown without needing an INTERESTS match (SKIP still applies)
TRUSTED = {
    "TechCrunch AI", "The Verge AI", "The Decoder", "OpenAI News", "Google AI",
    "Ars Technica AI", "The Rundown Wire", "VideoCardz Wire",
}

ARCTIC_SHIFT_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
OUTPUT_HTML = Path(__file__).parent / "docs/index.html"
DISPLAY_TZ = timezone(timedelta(hours=8))
ARTICLES_PER_FEED = 3
POSTS_PER_SUB = 2
RSS_MAX_AGE_HOURS = 96
REDDIT_MIN_AGE_HOURS = 36
REDDIT_MAX_AGE_HOURS = 96
USER_AGENT = "VSCode-Chronicle/3.0"
ATOM = "{http://www.w3.org/2005/Atom}"
FETCH_BUDGET_SECONDS = 300   # whole fetch phase; stragglers are reported as missing
MIN_FEED_SHARE = 0.5         # publish only if this share of feeds returned items
DEADLINE = float("inf")      # set when a run starts


class FetchDeadlineExceeded(TimeoutError):
    """Raised when a request reaches the run's absolute fetch deadline."""


# Two headlines count as the same story when they share at least SAME_STORY_MIN_SHARED
# words and the shared words make up at least SAME_STORY_THRESHOLD of the shorter
# headline's weight. Rare words count for more than common ones.
SAME_STORY_THRESHOLD = 0.25
SAME_STORY_MIN_SHARED = 2
MAX_ALSO = 5                 # outlets named under "Also covered by"
MERGE_SAME_PUBLISHER = False  # True: fold an outlet's own related articles into one card
# Publishers that are social media, not news. Matched against Google News results.
IGNORED_PUBLISHERS = frozenset(
    {"youtube", "x", "facebook", "instagram", "tiktok", "reddit", "linkedin", "threads", "bluesky"}
)
STOPWORDS = frozenset(
    "a an the and or of in on at to for with by from as is are was were be been it its this "
    "that these those how why what who new says say said after before over into about more "
    "than not no but if you your we our can will could would up out now one has have had "
    "get gets got vs".split()
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def pause(seconds: float) -> None:
    """Sleep, but never past the fetch deadline."""
    time.sleep(max(0.0, min(seconds, DEADLINE - time.time())))


def http_get(url: str, timeout: int = 20, attempts: int = 3) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        remaining = DEADLINE - time.time()
        if remaining <= 0:
            raise FetchDeadlineExceeded("fetch time budget used up")
        try:
            with urllib.request.urlopen(req, timeout=min(timeout, remaining)) as resp:
                chunks = []
                while True:
                    if time.time() >= DEADLINE:
                        raise FetchDeadlineExceeded("fetch time budget used up while reading response")
                    chunk = resp.read1(64 * 1024)
                    if time.time() >= DEADLINE:
                        raise FetchDeadlineExceeded("fetch time budget used up while reading response")
                    if not chunk:
                        return b"".join(chunks)
                    chunks.append(chunk)
        except urllib.error.HTTPError as exc:
            # Only rate limits and server errors are worth retrying
            if attempt == attempts or not (exc.code == 429 or exc.code >= 500):
                if exc.code != 422:
                    exc.close()
                raise
            retry_after = exc.headers.get("Retry-After") or exc.headers.get("X-RateLimit-Reset", "")
            if retry_after.isdigit():
                delay = min(int(retry_after), 30)
            else:
                delay = 2 * attempt
            exc.close()
            pause(delay)
        except FetchDeadlineExceeded:
            raise
        except (OSError, urllib.error.URLError, http.client.IncompleteRead):
            if attempt == attempts:
                raise
            pause(2 * attempt)


def clean_summary(raw: str, source_name: str, max_len: int = 190) -> str:
    if source_name == "Hacker News" or source_name.endswith("Wire"):
        return ""
    text = re.sub(r"<[^>]+>", " ", html.unescape(raw))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rsplit(" ", 1)[0] + "…"


def parse_date(value: str) -> datetime | None:
    """Accepts RSS (RFC 822) and Atom (ISO 8601) dates."""
    value = value.strip()
    if not value:
        return None
    try:
        if value[:4].isdigit():
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            parsed = parsedate_to_datetime(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_web_url(url: str) -> bool:
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in ("https", "http") and bool(parsed.hostname)
    except (ValueError, UnicodeError):
        return False


def is_reddit_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return host == "reddit.com" or host.endswith(".reddit.com") or host == "redd.it" or host.endswith(".redd.it")


def link_tag(url: str, text: str, title: str = "") -> str:
    tip = f' title="{html.escape(title)}"' if title else ""
    return f'<a href="{html.escape(url)}" target="_blank" rel="noopener"{tip}>{html.escape(text)}</a>'


@lru_cache(maxsize=None)
def term_regex(term: str) -> re.Pattern:
    """Whole-word pattern for a term; "*" stands for one to three words."""
    body = re.escape(term).replace(r"\*", r"\w+(?:\s+\w+){0,2}")
    start = r"(?<!\w)" if term[0].isalnum() else ""
    end = r"s?(?!\w)" if term[-1].isalnum() else ""
    return re.compile(start + body + end, re.IGNORECASE)


def matches(title: str, terms: list[str]) -> int:
    return sum(bool(term_regex(t).search(title)) for t in terms)


@lru_cache(maxsize=2048)
def interest(title: str) -> int:
    return 0 if matches(title, SKIP) else matches(title, INTERESTS)


def age_label(ts: float) -> str:
    if not ts:
        return ""
    hours = max(0, int((time.time() - ts) // 3600))
    if hours < 1:
        return " · just now"
    return f" · {hours}h ago" if hours < 24 else f" · {hours // 24}d ago"


# ── Fetchers ──────────────────────────────────────────────────────────────────

def parse_feed(xml_bytes: bytes, source_name: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    cutoff = time.time() - RSS_MAX_AGE_HOURS * 3600
    articles = []
    for item in root.findall(".//item") or root.findall(f"{ATOM}entry"):
        if item.tag == f"{ATOM}entry":
            title = item.findtext(f"{ATOM}title")
            link = next((el.get("href", "") for el in item.findall(f"{ATOM}link")
                         if el.get("rel", "alternate") == "alternate"), "")
            summary = item.findtext(f"{ATOM}summary") or item.findtext(f"{ATOM}content")
            date = item.findtext(f"{ATOM}published") or item.findtext(f"{ATOM}updated")
        else:
            title = item.findtext("title")
            link = item.findtext("link")
            summary = item.findtext("description")
            date = item.findtext("pubDate")
        link = (link or "").strip()
        published = parse_date(date or "")
        if not is_web_url(link) or (published and published.timestamp() < cutoff):
            continue
        articles.append({
            "source": source_name,
            "title": (title or "Untitled").strip(),
            "link": link,
            "summary": clean_summary(summary or "", source_name),
            "ts": published.timestamp() if published else 0,
        })
    # Newest first for dated feeds; ranked feeds without dates keep their order
    articles.sort(key=lambda a: a["ts"], reverse=True)
    return articles


def fetch_rss(source_name: str, url: str) -> tuple[list[dict], str]:
    """Returns (articles, error message)."""
    try:
        return parse_feed(http_get(url), source_name), ""
    except Exception as exc:  # one dead feed must not abort the edition
        return [], f"{source_name}: {exc}"


def reddit_post_timestamp(post: dict) -> float | None:
    """Read a numeric Arctic Shift creation timestamp when one is available."""
    for field in ("created_utc", "created"):
        value = post.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def fetch_subreddit(sub: str, min_score: int) -> tuple[list[dict], str]:
    """Returns (top posts, error message)."""
    now = int(time.time())
    query = urllib.parse.urlencode({
        "subreddit": sub,
        "after": now - REDDIT_MAX_AGE_HOURS * 3600,
        "before": now - REDDIT_MIN_AGE_HOURS * 3600,
        "limit": "auto",  # 100-1000 posts; the default is only 25
        "sort": "desc",   # sorts by date, so we rank by score below
    })
    try:
        url = f"{ARCTIC_SHIFT_URL}?{query}"
        # 422 can mean the query timed out: wait, then ask for fewer posts
        limits = ["auto", "100", "100", "50"]
        for attempt, limit in enumerate(limits, 1):
            try:
                body = http_get(url.replace("limit=auto", f"limit={limit}"), timeout=30)
                break
            except urllib.error.HTTPError as exc:
                if exc.code != 422:
                    raise
                if attempt == len(limits):
                    try:
                        reason = exc.read().decode("utf-8", "replace")[:200]
                    finally:
                        exc.close()
                    raise RuntimeError(f"HTTP 422 after {attempt} tries: {reason}") from exc
                exc.close()
                pause(3 * attempt)
        payload = json.loads(body)
        if not isinstance(payload, dict) or "data" not in payload:
            keys = ", ".join(sorted(payload)) if isinstance(payload, dict) else type(payload).__name__
            raise RuntimeError(f"invalid Reddit response: missing 'data' (keys: {keys})")
        data = payload["data"]
        if not isinstance(data, list):
            raise RuntimeError("invalid Reddit response: 'data' is not a list")

        oldest = now - REDDIT_MAX_AGE_HOURS * 3600
        newest = now - REDDIT_MIN_AGE_HOURS * 3600
        valid = []
        for post in data:
            if not isinstance(post, dict):
                continue
            score = post.get("score")
            if not isinstance(score, (int, float)) or isinstance(score, bool):
                continue
            timestamp = reddit_post_timestamp(post)
            if timestamp is not None and not (oldest <= timestamp <= newest):
                continue
            if (score >= min_score
                    and not post.get("removed_by_category")
                    and not post.get("stickied")
                    and post.get("selftext") not in ("[removed]", "[deleted]")):
                valid.append(post)
        valid.sort(key=lambda p: p["score"], reverse=True)
        return valid[:POSTS_PER_SUB], ""
    except Exception as exc:
        return [], f"r/{sub}: {exc}"


# ── Rendering ─────────────────────────────────────────────────────────────────

@lru_cache(maxsize=2048)
def split_publisher(title: str, source_name: str) -> tuple[str, str]:
    """Google News headlines end in " - Publisher" (sometimes twice).

    Returns (headline without the suffix, publisher). Other sources come back unchanged."""
    if not source_name.endswith("Wire"):
        return title, source_name
    found = re.search(r"\s+-\s+([^-]+)$", title)
    if not found:
        return title, source_name
    outlet = found.group(1).strip()
    headline = title[: found.start()]
    repeat = re.search(r"\s+-\s+" + re.escape(outlet) + r"$", headline, re.IGNORECASE)
    if repeat:
        headline = headline[: repeat.start()]
    return headline.strip(), re.sub(r"^www\.", "", outlet) or source_name


@lru_cache(maxsize=1024)
def outlet_key(outlet: str) -> str:
    return re.sub(r"\W+", "", outlet.lower())


def same_outlet(a: str, b: str) -> bool:
    """Equal keys, or one is the other plus a suffix ("techcrunch" / "techcrunchai")."""
    short, long_ = sorted((a, b), key=len)
    return a == b or (len(short) >= 5 and long_.startswith(short))


def byline(source_name: str, outlet: str) -> str:
    """Feed name, plus the publisher when it adds information."""
    feed = outlet_key(re.sub(r"\s*wire$", "", source_name, flags=re.IGNORECASE))
    name = outlet_key(outlet)
    return source_name if not name or same_outlet(feed, name) else f"{source_name} · {outlet}"


@lru_cache(maxsize=4096)
def headline_tokens(title: str) -> frozenset[str]:
    text = re.sub(r"['’]s\b", "", title.lower())
    text = re.sub(r"['’]", "", text)
    tokens = set()
    for word in re.findall(r"[a-z0-9]+", text):
        if word in STOPWORDS or len(word) < 3:
            continue
        if word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif word.endswith("s") and not word.endswith("ss") and len(word) > 4:
            word = word[:-1]
        tokens.add(word)
    return frozenset(tokens)


def story_similarity(
    a: frozenset,
    b: frozenset,
    weight: dict[str, float],
    totals: dict[frozenset, float] | None = None,
) -> float:
    shared = a & b
    if len(shared) < SAME_STORY_MIN_SHARED:
        return 0.0
    if totals is None:
        a_total = sum(weight[t] for t in a)
        b_total = sum(weight[t] for t in b)
    else:
        a_total = totals[a]
        b_total = totals[b]
    smaller = min(a_total, b_total)
    return sum(weight[t] for t in shared) / smaller if smaller else 0.0


def render_sections(results: dict[str, list[dict]]) -> str:
    # Word rarity across every fetched headline: "cryptography" says more than "OpenAI"
    counts = Counter(
        t for name, arts in results.items() for a in arts
        for t in headline_tokens(split_publisher(a["title"], name)[0])
    )
    total = sum(len(arts) for arts in results.values())
    weight = {t: math.log((total + 1) / c) for t, c in counts.items()}
    totals: dict[frozenset, float] = {}

    stories: list[dict] = []
    by_key: dict[str, dict] = {}                   # exact headline or link -> story
    desks: list[tuple[str, list[dict]]] = []
    filtered: dict[str, str] = {}                  # headline key -> list item
    for section_title, feeds in RSS_SECTIONS.items():
        desk: list[dict] = []
        for source_name, _ in feeds:
            shown = 0
            # Best matches first; ties stay in newest-first order
            ranked = sorted(results.get(source_name, []), reverse=True,
                            key=lambda a: interest(split_publisher(a["title"], source_name)[0]))
            for art in ranked:
                headline, outlet = split_publisher(art["title"], source_name)
                key = re.sub(r"\W+", "", headline.lower())
                # Filter first, so a rejected copy can't block the same story elsewhere
                if (matches(headline, SKIP) or outlet.lower() in IGNORED_PUBLISHERS
                        or (source_name not in TRUSTED and not interest(headline))):
                    filtered.setdefault(key, f'<li>{link_tag(art["link"], headline)}</li>')
                    continue
                okey = outlet_key(outlet)
                tokens = headline_tokens(headline)
                totals.setdefault(tokens, sum(weight[t] for t in tokens))
                story = by_key.get(key) or by_key.get(art["link"]) or next(
                    (s for s in stories
                     if (MERGE_SAME_PUBLISHER or not same_outlet(okey, s["okey"]))
                     and any(story_similarity(tokens, t, weight, totals) >= SAME_STORY_THRESHOLD
                             for t in s["tokens"])), None)
                if story:
                    by_key[key] = by_key[art["link"]] = story
                    if not MERGE_SAME_PUBLISHER and same_outlet(okey, story["okey"]):
                        continue                   # the outlet's own repeat, not other coverage
                    story["also"].append((outlet, art, headline))
                    story["tokens"].append(tokens)
                else:
                    story = {"source": source_name, "outlet": outlet, "okey": okey, "art": art,
                             "headline": headline, "tokens": [tokens], "also": []}
                    stories.append(story)
                    desk.append(story)
                    by_key[key] = by_key[art["link"]] = story
                    shown += 1
                    if shown == ARTICLES_PER_FEED:
                        break
        if desk:
            desks.append((section_title, desk))

    sections = []
    for section_title, desk in desks:
        cards = []
        for story in desk:
            art = story["art"]
            blurb = f'<p class="blurb">{html.escape(art["summary"])}</p>' if art["summary"] else ""
            also = ""
            outlets: dict[str, list[tuple[dict, str]]] = {}
            for outlet, a, headline in story["also"]:
                outlets.setdefault(outlet, []).append((a, headline))
            if outlets:
                items = list(outlets.items())
                links = " · ".join(
                    link_tag(group[0][0]["link"],
                             label + (f" ×{len(group)}" if len(group) > 1 else ""),
                             title=group[0][1])
                    for label, group in items[:MAX_ALSO]
                )
                if len(items) > MAX_ALSO:
                    links += f" · +{len(items) - MAX_ALSO} more"
                also = f'<div class="also">Also covered by {links}</div>'
            kicker = html.escape(byline(story["source"], story["outlet"]))
            cards.append(
                f'<article class="story"><div class="kicker">{kicker}{age_label(art.get("ts", 0))}</div>'
                f'<h3>{link_tag(art["link"], story["headline"])}</h3>{blurb}{also}</article>'
            )
        sections.append(
            f'<section class="desk"><h2 class="desk-header">{html.escape(section_title)}</h2>'
            f'<div class="columns">{"".join(cards)}</div></section>'
        )
    # A story shown from one source isn't "filtered out" just because another copy was
    dropped = [li for key, li in filtered.items() if key not in by_key]
    if dropped:
        sections.append(
            f'<details class="failures"><summary>{len(dropped)} headlines filtered out</summary>'
            f'<ul>{"".join(dropped)}</ul></details>'
        )
    return "".join(sections)


def render_wires(results: dict[str, list[dict]]) -> str:
    groups = []
    for sub, _ in NICHE_SUBREDDITS:
        items = []
        for p in results.get(sub, []):
            permalink = p.get("permalink") or f"/r/{sub}/comments/{p.get('id', '')}/"
            thread = f"https://www.reddit.com{permalink}"
            ext = (p.get("url") or "").strip()
            try:
                host = urllib.parse.urlparse(ext).hostname or ""
            except (ValueError, UnicodeError):
                host = ""
            external = (is_web_url(ext) and not p.get("is_self")
                        and not is_reddit_host(host))
            comments = f'{p.get("num_comments") or 0} comments'
            meta = f'{p["score"]} pts · {link_tag(thread, comments)}'
            title = html.unescape(p.get("title") or "Untitled").strip()
            items.append(
                f'<li>{link_tag(ext if external else thread, title)} '
                f'<span class="pts">[{meta}]</span></li>'
            )
        if items:
            groups.append(
                f'<div class="wire-group"><div class="wire-sub">r/{html.escape(sub)}</div>'
                f'<ul>{"".join(items)}</ul></div>'
            )
    return "".join(groups)


def atomic_write_text(path: Path, text: str) -> None:
    """Replace a generated file only after the complete contents are safely written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp:
            temp_name = temp.name
            temp.write(text)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if temp_name is not None:
            try:
                Path(temp_name).unlink()
            except FileNotFoundError:
                pass


CSS = """
  :root { --paper:#f7f4eb; --ink:#1a1917; --muted:#5c5852; --rule:#2b2926; --faint:#d5cfc2; --accent:#8b261d; }
  @media (prefers-color-scheme: dark) {
    :root { --paper:#181715; --ink:#e6e1d6; --muted:#9e988c; --rule:#8c857b; --faint:#2e2c28; --accent:#d46a5e; }
  }
  * { box-sizing: border-box; }
  body { margin:0; padding:24px 32px; background:var(--paper); color:var(--ink); font-family:Georgia,"Times New Roman",serif; line-height:1.48; }
  .masthead { text-align:center; border-bottom:3px double var(--rule); padding-bottom:10px; margin-bottom:20px; }
  .masthead h1 { font-size:2.7rem; letter-spacing:.06em; text-transform:uppercase; margin:0 0 6px; }
  .dateline { display:flex; justify-content:space-between; border-top:1px solid var(--rule); border-bottom:1px solid var(--rule); padding:4px 8px; font:.75rem/1.2 -apple-system,"Segoe UI",sans-serif; text-transform:uppercase; letter-spacing:.08em; color:var(--muted); }
  .broadsheet { display:grid; grid-template-columns:3fr 1.25fr; gap:28px; max-width:1380px; margin:0 auto; }
  .desk { margin-bottom:26px; }
  .desk-header { font:700 .85rem/1.2 -apple-system,"Segoe UI",sans-serif; text-transform:uppercase; letter-spacing:.12em; border-bottom:2px solid var(--rule); padding-bottom:4px; margin:0 0 14px; color:var(--accent); }
  .columns { column-count:2; column-gap:24px; column-rule:1px solid var(--faint); }
  .story { break-inside:avoid; margin-bottom:16px; padding-bottom:12px; border-bottom:1px solid var(--faint); }
  .kicker { font:700 .7rem/1.2 -apple-system,"Segoe UI",sans-serif; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); margin-bottom:3px; }
  .story h3 { margin:0 0 6px; font-size:1.08rem; line-height:1.28; }
  a { color:inherit; text-decoration:none; }
  a:hover { color:var(--accent); text-decoration:underline; }
  .blurb { margin:0; font-size:.88rem; color:var(--muted); }
  .sidebar { border-left:1px solid var(--rule); padding-left:22px; }
  .wire-group { margin-bottom:14px; padding-bottom:10px; border-bottom:1px solid var(--faint); }
  .wire-sub { font:700 .78rem/1.2 Consolas,"Cascadia Code",monospace; color:var(--accent); margin-bottom:5px; }
  .sidebar ul { margin:0; padding-left:16px; font-size:.86rem; }
  .sidebar li { margin-bottom:6px; }
  .pts { font:.72rem Consolas,monospace; color:var(--muted); }
  .failures { color:var(--muted); font-size:.8rem; }
  .masthead, .broadsheet { max-width:1380px; margin-left:auto; margin-right:auto; }
  .masthead h1 { font-size:clamp(1.8rem,5vw,3.2rem); }
  .dateline { flex-wrap:wrap; gap:4px 16px; }
  .story:first-child h3 { font-size:1.35rem; }
  .story h3, .sidebar li { text-wrap:pretty; overflow-wrap:anywhere; }
  .story:last-child, .wire-group:last-child { border-bottom:0; }
  .story a:visited, .sidebar li > a:visited { color:var(--muted); }
  a:focus-visible, summary:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  .blurb { line-height:1.55; }
  .sidebar li::marker { color:var(--accent); }
  .also { margin-top:6px; font:700 .68rem/1.4 -apple-system,"Segoe UI",sans-serif; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); }
  .also a { text-decoration:underline; text-underline-offset:2px; }
  .failures summary { cursor:pointer; padding:6px 0; }
  .failures { margin-bottom:8px; }
  @media (max-width:650px) { body { padding:16px; } }
  @media (max-width:900px) { .broadsheet { grid-template-columns:1fr; } .sidebar { border-left:0; padding-left:0; } }
  @media (max-width:650px) { .columns { column-count:1; } }
"""


def render_newspaper() -> None:
    global DEADLINE
    DEADLINE = time.time() + FETCH_BUDGET_SECONDS
    errors: list[str] = []
    fetch_started = time.perf_counter()

    def timed_fetch(fetcher, *args):
        started = time.perf_counter()
        result = fetcher(*args)
        return result, time.perf_counter() - started

    with ThreadPoolExecutor(max_workers=16) as rss_pool, \
         ThreadPoolExecutor(max_workers=3) as reddit_pool:  # be gentle with a free API
        rss_futures = {
            name: rss_pool.submit(timed_fetch, fetch_rss, name, url)
            for feeds in RSS_SECTIONS.values() for name, url in feeds
        }
        sub_futures = {
            sub: reddit_pool.submit(timed_fetch, fetch_subreddit, sub, score)
            for sub, score in NICHE_SUBREDDITS
        }

    def collect(futures: dict, source_type: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for name, future in futures.items():
            (out[name], error), elapsed = future.result()
            print(f"[fetch] {source_type} {name}: {len(out[name])} items in {elapsed:.2f}s",
                  file=sys.stderr)
            if error:
                errors.append(error)
        return out

    rss_results = collect(rss_futures, "RSS")
    reddit_results = collect(sub_futures, "Reddit")
    fetch_elapsed = time.perf_counter() - fetch_started
    print(f"[timing] fetch phase: {fetch_elapsed:.2f}s", file=sys.stderr)

    # Empty feeds are reported too, so a broken source can't disappear silently
    failed_names = {e.split(":", 1)[0] for e in errors}
    errors += [f"{n}: no recent items" for n, items in rss_results.items()
               if not items and n not in failed_names]

    # Don't replace a good edition with a thin one when most feeds failed
    working = sum(bool(items) for items in rss_results.values())
    if working < len(rss_results) * MIN_FEED_SHARE:
        sys.exit(
            f"Only {working} of {len(rss_results)} feeds returned items "
            f"(need {MIN_FEED_SHARE:.0%}); previous edition left untouched.\n"
            + "\n".join(errors)
        )
    for error in errors:
        print(f"[warn] {error}", file=sys.stderr)
    failures = (
        f'<details class="failures"><summary>{len(errors)} sources missing</summary>'
        f'{"<br>".join(html.escape(e) for e in errors)}</details>' if errors else ""
    )

    render_started = time.perf_counter()
    now = datetime.now(DISPLAY_TZ)
    sections_html = render_sections(rss_results)
    wires_html = render_wires(reddit_results)
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Daily Compute &amp; Proof</title>
<style>{CSS}</style>
</head>
<body>
  <header class="masthead">
    <h1>The Daily Compute &amp; Proof</h1>
    <div class="dateline">
      <span>Vol. {now.year} • No. {now.timetuple().tm_yday}</span>
      <span>{now.strftime("%A, %B %d, %Y • %I:%M %p")} PHT</span>
      <span>Breaking AI • Policy • Silicon</span>
    </div>
  </header>
  <main class="broadsheet">
    <div>{sections_html}{failures}</div>
    <aside class="sidebar">
      <h2 class="desk-header">Community Wires · {REDDIT_MIN_AGE_HOURS}–{REDDIT_MAX_AGE_HOURS}h old</h2>
      {wires_html}
    </aside>
  </main>
</body>
</html>
"""
    atomic_write_text(OUTPUT_HTML, page)
    print(f"[timing] render and write: {time.perf_counter() - render_started:.2f}s",
          file=sys.stderr)


if __name__ == "__main__":
    render_newspaper()
    print(f"Edition published: {OUTPUT_HTML}")
