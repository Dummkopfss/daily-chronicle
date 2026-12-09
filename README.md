# The Daily Compute & Proof

I built this project out of curiosity and because I wanted something I would actually open every morning. My Reddit feed is almost entirely tech, AI, math, and hardware—I enjoy keeping up with the news and reading the discussions around it—and after seeing someone online generating a digital morning newspaper on their own server, I figured I could build my own version tailored strictly to the topics I care about, without algorithmic feeds, paywalls, or promo clutter.

Under the hood, it is a zero-dependency Python script that collects RSS/Atom feeds, Google News results, and delayed posts from the Arctic Shift Reddit archive. It filters and groups related headlines using keyword rules and rarity-weighted word similarity, then builds a self-contained static HTML edition in Philippine Time on a six-hour schedule.

**Live edition:** https://dummkopfss.github.io/daily-chronicle/

![The Daily Compute & Proof](docs/screenshot.png)

## Features

- **Standard library only.** No `pip install`: it uses Python's built-in HTTP, XML, JSON, regex, HTML, threading, file, and date/time libraries. Requires Python 3.10 or newer.
- **Three news desks.** AI labs and research, AI policy and business, and silicon and hardware, from RSS/Atom feeds plus Google News searches.
- **Interest filter.** Whole-word keyword lists (`INTERESTS`, `SKIP`) rank headlines and drop shopping deals, giveaways and similar noise. A `*` in a skip phrase matches one to three words. Social-media publishers are excluded, and sources in `TRUSTED` can appear without an interest-keyword match (but skip rules still apply). Filtered headlines are listed in a collapsed section.
- **Duplicate merging.** The same story from several feeds is shown once. Identical headlines and links are merged, and so are differently worded headlines that share several distinctive words. The other outlets stay one click away under "Also covered by" (Google News results are labelled with the real publisher), so nothing is hidden. An outlet's own related articles are not folded into its card, since they are separate stories rather than other coverage.
- **Clean wire headlines.** Google News headlines are shown without the trailing "- Publisher", and the publisher appears in the line above the headline.
- **Community Wires.** Posts from 25 AI and tech subreddits are retrieved through the [Arctic Shift](https://github.com/ArthurHeitmann/arctic_shift) archive API. The script applies each subreddit's minimum score, excludes removed and stickied posts, and shows up to two qualifying posts with links to their discussion threads.
- **Fault tolerance.** RSS and Reddit sources are fetched concurrently in separate pools. Requests retry selected transient HTTP and network errors with delays; Arctic Shift queries also retry HTTP 422 responses using smaller limits. Failed sources are logged and listed on the page. If fewer than half of the RSS feeds return items, the script exits without replacing the existing edition.
- **Fetch diagnostics.** Standard error reports each source's item count and elapsed time, followed by total fetch and render/write durations. This helps identify slow or unavailable sources without changing editorial selection.
- **Deadline and output safety.** Requests share a five-minute absolute fetch deadline and check it while reading responses in chunks. A blocking socket read can still overrun that deadline by up to its configured request timeout, and the thread pools wait for running tasks before exiting. The generated HTML is written to a temporary file in `docs/` and atomically replaces `index.html` only after a successful write.
- **Safe links.** Feed and external-post links must be HTTP(S) URLs with a hostname. Generated links escape text and attributes and use `rel="noopener"` when opening a new tab.
- **Fixed timezone.** The dateline always shows Philippine Time (UTC+8), whatever machine builds the page.

## How it works

1. `newspaper.py` submits RSS/Atom feed requests and subreddit queries concurrently. RSS has 16 workers; the Reddit archive has three to limit pressure on the service.
2. RSS/Atom entries without a usable HTTP(S) link are discarded. Entries with a parseable publication date older than 96 hours are discarded; entries without a parseable date are retained with no displayed age. Remaining entries are sorted newest first (undated entries sort last).
3. Each feed is ranked by the number of matching interest terms; ties retain feed order. Skip terms and ignored publishers are excluded. Non-trusted sources need at least one interest match. Up to three story cards per feed are shown.
4. Duplicate headlines or links are merged. Other likely coverage is grouped by weighted headline-word similarity, where rarer words count more. Other publishers are linked under "Also covered by".
5. Arctic Shift is queried for the 36–96-hour window. Posts are filtered by score and status, checked against that age window when the response includes a numeric creation timestamp, sorted by score, and limited to two per subreddit.
6. If at least half the feeds return items, the page is assembled with its embedded CSS and atomically written to `docs/index.html`.

## Run locally

```bash
python newspaper.py
```

Then open `docs/index.html` in a browser.

## Tests

Run the regression suite with the Python standard library:

```bash
python -m unittest discover -s tests -v
```

The suite includes frozen RSS-to-HTML fixtures for article filtering, duplicate grouping, and exact rendered section output, plus checks for dates, links, Reddit filtering, deadline handling, and safe file replacement. GitHub Actions runs it before generating the edition.

## Offline evaluation and benchmarking

The evaluation tool uses only the saved RSS fixtures and makes no network requests:

```bash
python tools/evaluate_newspaper.py all
```

It checks selected headlines, merged coverage, filtered headlines, and the exact HTML snapshot against the editorial expectations in `tests/fixtures/editorial_expectations.json`. It also reports median RSS parsing and rendering times for the fixture corpus and replicated 10x/50x stress inputs. These synthetic inputs help compare code changes reproducibly, but are not a substitute for measuring a representative production feed corpus.

To explore a story-merging threshold without changing the configured default or writing a live edition:

```bash
python tools/evaluate_newspaper.py editorial --thresholds 0.15 0.25 0.35
```

The current story-merging threshold remains **0.25**; no editorial configuration was changed during this evaluation. The expectations file is a small, manually reviewed example set, not a comprehensive relevance judgment. The tests verify that this baseline merges the example Nvidia coverage and that a threshold of `0.75` separates it, but that demonstrates harness sensitivity—not which threshold is best for real news. Gather and label a broader sample before considering editorial changes.

Threshold results are candidates for human review; the tool reports differences but does not choose or apply editorial changes. The default benchmark uses nine runs and reports medians; adjust repetitions and scales with `--runs` and `--scales`. Timings are local, machine-dependent measurements on saved and synthetic inputs, not claims about production latency.

## Customize

Everything is configured at the top of `newspaper.py`:

| Setting | What it controls |
|---|---|
| `RSS_SECTIONS` | Desks and their feeds |
| `NICHE_SUBREDDITS` | Subreddits and their minimum scores |
| `INTERESTS` / `SKIP` | Keywords that boost headlines, and phrases that remove them (`*` matches up to three words) |
| `TRUSTED` | Sources shown without a keyword match |
| `ARTICLES_PER_FEED`, `POSTS_PER_SUB` | How many items each source can show |
| `SAME_STORY_THRESHOLD`, `SAME_STORY_MIN_SHARED` | How similar two headlines must be to count as one story |
| `MAX_ALSO` | How many outlets "Also covered by" names before showing "+N more" |
| `IGNORED_PUBLISHERS` | Publishers dropped entirely, such as social media |
| `MERGE_SAME_PUBLISHER` | Whether an outlet's own related articles merge into one card |
| `FETCH_BUDGET_SECONDS`, `MIN_FEED_SHARE` | Time limit for fetching, and the share of feeds that must work before publishing |
| `DISPLAY_TZ` | Timezone used in the dateline |

Some other operational values, including worker counts, per-request timeouts, retry counts, and the user-agent string, are constants in `newspaper.py` rather than part of the main customization table.

## Deployment

`.github/workflows/deploy.yml` builds and publishes the page to GitHub Pages:

- **When it runs:** every 6 hours, on pushes to `main`, and on demand from the Actions tab.
- **What it does:** runs the regression suite, then runs `python newspaper.py` on a GitHub server, uploads the `docs/` folder, and deploys it. The freshly built page is published directly, so the copy of `docs/index.html` in the repo is only a local snapshot.
- **If a build fails**, the deploy is skipped and the last published edition stays online. The script exits when fewer than half of feeds return items, and the workflow has a ten-minute job timeout. The script's five-minute fetch deadline is not a strict upper bound on the overall fetch phase: the worker pools wait for running requests, and an individual blocked socket read may exceed the deadline until its request timeout.

To set it up, go to Settings → Pages and set **Source** to **GitHub Actions**.

## Known limitations

- **Reddit data is delayed.** The archive records posts when they are created and only fills in real scores after about 36 hours, so the sidebar shows posts that are 36 to 96 hours old. It is a catch-up digest, not live Reddit.
- **Keyword filtering is simple.** It matches whole words, so a brand-new model name is only caught after it is added to the lists, unless the story comes from a trusted source.
- **Story matching is word-based.** A story told in entirely different words can still appear twice, and two unrelated stories that share several rare words could occasionally be merged. Merged articles are always listed under "Also covered by", so a wrong merge is easy to spot.
- **Google News wire feeds** provide headlines only, with no summaries, and may not include every article.
- **Some sites block automated requests,** so a source can occasionally go missing. The page lists which ones.
- **The fetch budget is best-effort, not a hard process kill.** Requests check the shared deadline, including between response chunks, but a currently blocking socket operation can run until its per-request timeout. Executor shutdown also waits for running tasks. The GitHub Actions job timeout is the final upper bound in CI.
- **Timing data is diagnostic, not persistent telemetry.** It is printed to standard error for each run; no historical metrics or automated performance thresholds are stored.
- **The test snapshot is representative, not exhaustive.** It protects key selection and rendering behavior with deterministic examples but cannot cover every possible feed payload or headline combination.

## Project structure

```text
daily-chronicle/
├── .github/workflows/deploy.yml   # scheduled build and Pages deployment
├── docs/index.html                # generated page (local snapshot; Pages deploys a fresh build)
├── newspaper.py                   # fetching, filtering and HTML rendering
├── tests/
│   ├── fixtures/                  # frozen RSS inputs and rendered HTML snapshot
│   └── test_newspaper.py          # standard-library regression tests
├── tools/
│   └── evaluate_newspaper.py      # offline editorial comparison and performance benchmark
├── .gitignore
└── README.md
```
