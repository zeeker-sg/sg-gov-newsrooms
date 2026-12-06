"""
Ministry of Law Singapore newsroom resource.

Cadence: Daily (Tier 1)
Source: https://www.mlaw.gov.sg/newsroom/news/
Strategy: Incremental — RSS 2.0 feed discovery, filtered to items published from
2026 onwards, with each new article's body scraped from its detail page.

Site history: mlaw.gov.sg moved to the Isomer platform around 29-30 Nov 2026.
The former Jekyll site published a full-content Atom feed at /feed.xml (the old
discovery mechanism); the refreshed site removed it (404) and pre-refresh
article URLs (root-level /<slug>/) now 404 without redirects. The new site
publishes an official RSS 2.0 feed at /newsroom/news/rss.xml (~200 most recent
items: title, link, pubDate, category — but no body text), so content now
requires one detail-page fetch per new item. Slugs are preserved across the
URL-format change, so dedup matches on the URL slug as well as the exact URL —
an article already stored under its old root-level URL is not re-imported when
it reappears in the feed under /newsroom/news/<slug>/.

Licensing note: mlaw.gov.sg content is copyright protected (all rights reserved).
Content is stored but NOT shown by default in the Datasette UI — accessible only
via direct SQL or FTS query. See zeeker.toml for column config.
"""

import asyncio
import hashlib
import os
import random
import re
import time
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree

import click
import httpx

# Sibling import — zeeker >= 0.9.0 puts resources/ on sys.path during module
# load, so no sys.path shim is needed.
from _token_usage import _log_token_usage
from bs4 import BeautifulSoup
from openai import AsyncOpenAI
from sqlite_utils.db import Table
from tenacity import retry, stop_after_attempt, wait_exponential
from zeeker import Skip

# =============================================================================
# CONFIGURATION
# =============================================================================

RESOURCE_NAME = "mlaw_news"


def _echo(message: str, err: bool = False) -> None:
    """click.echo with the resource name prefixed (kept after leading whitespace)."""
    stripped = message.lstrip(" \n")
    leading = message[: len(message) - len(stripped)]
    click.echo(f"{leading}{RESOURCE_NAME}: {stripped}", err=err)


BASE_URL = "https://www.mlaw.gov.sg"
# Official RSS 2.0 feed on the Isomer-based site (since the Nov 2026 refresh;
# the former Jekyll Atom feed at /feed.xml is gone). Carries ~200 most recent
# items with title/link/pubDate/category but no article body.
FEED_URL = "https://www.mlaw.gov.sg/newsroom/news/rss.xml"

# Only import articles published from this date onwards
START_DATE = date(2026, 1, 1)

# Scraping rate limits (Tier 1 — daily incremental, be polite)
REQUEST_DELAY_BASE = 1.5  # seconds between requests
REQUEST_DELAY_JITTER = 0.5
REQUEST_TIMEOUT = 30.0
MAX_CONSECUTIVE_FAILURES = 5
MAX_RETRIES = 3

# LLM concurrency — local Ollama handles one inference at a time
_LLM_SEMAPHORES = {}


def _get_llm_semaphore() -> asyncio.Semaphore:
    try:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
    except RuntimeError:
        loop_id = 0
    if loop_id not in _LLM_SEMAPHORES:
        _LLM_SEMAPHORES[loop_id] = asyncio.Semaphore(3)
    return _LLM_SEMAPHORES[loop_id]


# Category slugs stored in the `category` column. The slug set predates the
# Nov 2026 site refresh (when categories came from /news/<category>/ URL paths
# and "Posted in" links); the RSS feed publishes human-readable names, which
# RSS_CATEGORY_MAP maps back onto the same slugs for continuity.
NEWS_CATEGORIES = {
    "press-releases",
    "speeches",
    "parliamentary-speeches",
    "announcements",
    "visits",
    "replies",
    "public-consultations",
}

# RSS <category> display name (lowercased) -> stored slug.
RSS_CATEGORY_MAP = {
    "press releases": "press-releases",
    "speeches": "speeches",
    "parliamentary speeches": "parliamentary-speeches",
    "parliamentary speeches and responses": "replies",
    "announcements": "announcements",
    "public consultations": "public-consultations",
    "visits": "visits",
    "replies": "replies",
}

# CADENCE: Daily (Tier 1)
# mlaw.gov.sg publishes ~2-5 news items per week
# Recommended cron: 0 3 * * * (3 AM UTC = 11 AM SGT)
# Strategy: Incremental — RSS feed filtered by pubDate and existing URLs/slugs

# =============================================================================
# SYSTEM PROMPT
# =============================================================================

SUMMARY_SYSTEM_PROMPT = """
As an expert in Singapore law and public policy, provide concise summaries of Ministry of Law
announcements, speeches, and press releases for legal practitioners and policy researchers.
Highlight the key legal or policy developments, relevant legislation or regulations mentioned,
and the practical implications. Write 1 narrative paragraph, no longer than 100 words.
Focus on what changed, who is affected, and why it matters legally or administratively.
"""

# =============================================================================
# HELPERS
# =============================================================================


def make_id(url: str) -> str:
    """Generate a stable 12-char ID from a URL."""
    return hashlib.sha256(url.encode()).hexdigest()[:12]


def polite_sleep():
    """Sleep with random jitter to avoid predictable request patterns."""
    delay = REQUEST_DELAY_BASE + random.uniform(-REQUEST_DELAY_JITTER, REQUEST_DELAY_JITTER)
    time.sleep(max(0.5, delay))


def url_slug(url: str) -> str:
    """
    Trailing path segment of a URL, lowercased — the article slug.

    mlaw.gov.sg article URLs preserved their slugs across the Nov 2026 site
    refresh (old: https://www.mlaw.gov.sg/<slug>/ or /news/<category>/<slug>/;
    new: /newsroom/news/<slug>/), so slug equality identifies the same article
    across URL formats.
    """
    return url.rstrip("/").rsplit("/", 1)[-1].lower()


def map_rss_category(raw: Optional[str]) -> str:
    """Map an RSS <category> display name to a stored category slug."""
    if not raw:
        return "other"
    return RSS_CATEGORY_MAP.get(raw.strip().lower(), "other")


def parse_rss_date(date_str: str) -> Optional[str]:
    """
    Parse an RSS 2.0 <pubDate> (RFC 822, e.g. 'Mon, 30 Nov 2026 00:00:00 +0800').

    Returns ISO format YYYY-MM-DD or None if unparseable. The feed publishes
    +0800 (SGT) midnight timestamps, so the date is the SGT publication date.
    """
    try:
        return parsedate_to_datetime(date_str.strip()).date().isoformat()
    except (ValueError, TypeError):
        return None


def parse_date_string(date_str: str) -> Optional[str]:
    """
    Parse date strings in formats found on mlaw.gov.sg pages.

    Examples: '8 April 2026', '08 APR 2026', '08 Apr 2026'
    Returns ISO format YYYY-MM-DD or None if unparseable.
    """
    date_str = date_str.strip()
    for fmt in ("%d %B %Y", "%d %b %Y", "%-d %B %Y", "%-d %b %Y"):
        try:
            return datetime.strptime(date_str, fmt).date().isoformat()
        except ValueError:
            continue
    # Try regex fallback: any "DD Month YYYY" or "DD MON YYYY"
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)\s+(20\d{2})", date_str)
    if m:
        try:
            return (
                datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %B %Y")
                .date()
                .isoformat()
            )
        except ValueError:
            try:
                return (
                    datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y")
                    .date()
                    .isoformat()
                )
            except ValueError:
                pass
    return None


# =============================================================================
# RSS FEED DISCOVERY
# =============================================================================

# Byline/footer lines that are page metadata, not article text, e.g.
# "4 November 2026 Posted in Speeches", "Last updated on 3 November 2026" and
# the standalone date lines the Isomer template renders near the title
# ("30 November 2026", "30 NOVEMBER 2026").
_METADATA_LINE_RE = re.compile(
    r"^(?:\d{1,2}\s*[A-Za-z]+\s*\d{4}\s*)?Posted in"
    r"|^Last updated on"
    r"|^\d{1,2}\s*[A-Za-z]+\s*\d{4}$",
    re.IGNORECASE,
)


def _is_metadata_line(text: str) -> bool:
    return bool(_METADATA_LINE_RE.match(text))


def discover_news_from_feed(client: httpx.Client, existing_urls: set) -> List[Dict[str, Any]]:
    """
    Fetch the RSS 2.0 feed and return new articles published >= START_DATE.

    The feed lists ~200 most recent items with title, link, pubDate and
    category, but no body text — content is fetched from each article's detail
    page later, in fetch_data. An item counts as already-imported when either
    its exact URL or its URL slug matches an existing row (slugs survived the
    Nov 2026 URL-format change, exact URLs did not).

    Returns list of dicts with: source_url, category, published_date, title

    Raises on fetch/parse failure so fetch_data can emit an ABORTED status line.
    """
    _echo(f"Fetching feed: {FEED_URL}")
    response = client.get(FEED_URL)
    response.raise_for_status()

    root = ElementTree.fromstring(response.content)
    channel = root.find("channel")
    if channel is None:
        raise ValueError("RSS feed has no <channel> element")

    existing_slugs = {url_slug(u) for u in existing_urls}

    items = []
    skipped_date = 0
    skipped_existing = 0
    skipped_title = 0
    seen_slugs: set = set()

    for entry in channel.findall("item"):
        # URL
        url = (entry.findtext("link") or "").strip()
        if not url:
            continue

        # Publication date
        published_date = parse_rss_date(entry.findtext("pubDate") or "")

        # Filter by start date
        if published_date and datetime.fromisoformat(published_date).date() < START_DATE:
            skipped_date += 1
            continue

        # Skip already-imported articles — exact URL or slug match. The slug
        # check also deduplicates within the feed (old + new URL formats).
        slug = url_slug(url)
        if url in existing_urls or slug in existing_slugs or slug in seen_slugs:
            skipped_existing += 1
            continue
        seen_slugs.add(slug)

        # Title — the RSS <title> is normally present; fall back to the linked
        # page's <h1> for the rare empty entry, and skip the entry if even that
        # fails (better to miss a row than to store an untitled one).
        title = (entry.findtext("title") or "").strip()
        if not title:
            try:
                page = client.get(url)
                page.raise_for_status()
                page_soup = BeautifulSoup(page.content, "lxml")
                h1 = page_soup.find("h1")
                if h1:
                    title = h1.get_text(strip=True)
                    _echo(f"  empty feed title; using page <h1>: {title[:60]}")
            except Exception as e:  # noqa: BLE001 - degrade to skip below
                _echo(f"  title fallback fetch failed for {url}: {e}", err=True)
        if not title:
            skipped_title += 1
            continue

        # Category — RSS <category> display name mapped onto stored slugs
        category = map_rss_category(entry.findtext("category"))

        items.append(
            {
                "source_url": url,
                "category": category,
                "published_date": published_date,
                "title": title,
            }
        )

    _echo(
        f"Feed: {len(items) + skipped_date + skipped_existing + skipped_title} items. "
        f"{skipped_date} before {START_DATE}, {skipped_existing} already in DB (URL or slug), "
        f"{skipped_title} without title, "
        f"{len(items)} new to process."
    )
    return items


# =============================================================================
# CONTENT EXTRACTION
# =============================================================================


@retry(stop=stop_after_attempt(MAX_RETRIES), wait=wait_exponential(multiplier=2, min=1, max=10))
def fetch_article(url: str, client: httpx.Client) -> Dict[str, Any]:
    """
    Fetch and extract content from an mlaw.gov.sg news article page.

    Returns dict with: title, published_date, content_text
    """
    response = client.get(url)
    response.raise_for_status()
    soup = BeautifulSoup(response.content, "lxml")

    # Title — prefer <h1>, fall back to <title>
    title = ""
    h1 = soup.find("h1")
    if h1:
        title = h1.get_text(strip=True)
    if not title:
        title_tag = soup.find("title")
        if title_tag:
            title = title_tag.get_text(strip=True).split("|")[0].strip()

    # Published date — look for common date patterns in the page
    published_date = None

    # Try meta tags first (og:article:published_time, article:published_time)
    for meta_name in ["article:published_time", "og:article:published_time", "date"]:
        meta = soup.find("meta", attrs={"property": meta_name}) or soup.find(
            "meta", attrs={"name": meta_name}
        )
        if meta and meta.get("content"):
            try:
                published_date = datetime.fromisoformat(meta["content"]).date().isoformat()
                break
            except ValueError:
                pass

    # Fall back to text pattern search in the page
    if not published_date:
        page_text = soup.get_text(" ", strip=True)
        # Look for "8 April 2026" or "08 Apr 2026" patterns
        m = re.search(
            r"\b(\d{1,2}\s+(?:January|February|March|April|May|June|July|August|"
            r"September|October|November|December|Jan|Feb|Mar|Apr|May|Jun|"
            r"Jul|Aug|Sep|Oct|Nov|Dec)\s+20\d{2})\b",
            page_text,
        )
        if m:
            published_date = parse_date_string(m.group(1))

    # Content — extract from <main>, fall back to <article>, then body
    content_text = ""
    for selector in ["main", "article", "[class*='content']", "body"]:
        container = soup.select_one(selector)
        if container:
            # Remove nav, header, footer, script, style
            for unwanted in container.find_all(
                ["nav", "header", "footer", "script", "style", "aside", "form"]
            ):
                unwanted.decompose()

            # Extract text from meaningful elements
            parts = []
            for el in container.find_all(["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td"]):
                text = el.get_text(strip=True)
                # Skip very short fragments, the date/category byline, and
                # elements that merely repeat the page title (the Isomer
                # template renders the headline in more than one element).
                if text and len(text) > 15 and text != title and not _is_metadata_line(text):
                    parts.append(text)

            content_text = "\n\n".join(parts)
            if len(content_text) > 100:  # Found meaningful content
                break

    return {
        "title": title,
        "published_date": published_date,
        "content_text": content_text,
    }


# =============================================================================
# AI SUMMARY
# =============================================================================


async def _backfill_empty_summaries(existing_table: Optional[Table]) -> None:
    """Retroactively generate summaries for rows with empty or null summaries."""
    if not existing_table:
        return

    try:
        rows = list(
            existing_table.db.execute(
                f"SELECT id, title, content_text FROM [{existing_table.name}] "
                "WHERE summary IS NULL OR summary = '' OR summary = 'None'"
            )
        )
    except Exception as e:
        _echo(f"Backfill: could not query empty summaries: {e}", err=True)
        return

    if not rows:
        return

    _echo(f"Backfill: found {len(rows)} articles with empty summaries — regenerating")

    async def _fix_one(row_id: str, title: str, content_text: str) -> None:
        text = content_text or title
        try:
            summary = await get_summary(text, title)
            existing_table.db.execute(
                f"UPDATE [{existing_table.name}] SET summary = ? WHERE id = ?", [summary, row_id]
            )
            _echo(f"  → Backfilled summary for: {title[:60]}")
        except Exception as e:
            _echo(f"  → Backfill failed for {title[:60]}: {e}", err=True)

    tasks = [asyncio.create_task(_fix_one(r[0], r[1], r[2])) for r in rows]
    await asyncio.gather(*tasks)
    _echo(f"Backfill: done ({len(rows)} articles processed)")


async def get_summary(text: str, title: str) -> str:
    """Generate a search-optimized summary using any OpenAI-compatible LLM."""
    base_url = os.environ.get("LLM_BASE_URL", "")
    api_key = os.environ.get("LLM_API_KEY", "")
    model = os.environ.get("LLM_MODEL", "")

    if not base_url:
        _echo("  LLM_BASE_URL not set — skipping summary", err=True)
        return ""

    client = AsyncOpenAI(
        base_url=base_url,
        api_key=api_key or "not-needed",
        max_retries=2,
        timeout=120.0,
    )

    # Truncate to avoid hitting context limits
    content_snippet = text[:4000] if text else title

    async with _get_llm_semaphore():
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": f"Summarise this Ministry of Law item:\n\n{content_snippet}",
                    },
                ],
            )
            try:
                _log_token_usage(
                    agent="sg-gov-newsrooms-zeeker",
                    endpoint=base_url,
                    model=model,
                    prompt_tokens=getattr(response.usage, "prompt_tokens", None),
                    completion_tokens=getattr(response.usage, "completion_tokens", None),
                    call_type="mlaw_summary",
                )
            except Exception:
                pass
            summary = response.choices[0].message.content or ""
            return summary.strip()
        except Exception as e:
            _echo(f"  Summary failed: {e}", err=True)
            return ""


async def generate_summaries(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Generate AI summaries for all items concurrently (semaphore-limited)."""
    tasks = [get_summary(item.get("content_text", ""), item.get("title", "")) for item in items]
    summaries = await asyncio.gather(*tasks, return_exceptions=True)

    for item, summary in zip(items, summaries):
        if isinstance(summary, Exception):
            _echo(f"  Summary error for '{item['title'][:50]}': {summary}", err=True)
            item["summary"] = ""
        else:
            item["summary"] = summary

    return items


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================


def fetch_data(existing_table: Optional[Table]) -> List[Dict[str, Any]]:
    """
    Fetch new Ministry of Law news items via RSS feed discovery.

    Incremental: skips articles already present in the database (by exact URL
    or by URL slug, which survives the Nov 2026 site-refresh URL change).
    Content extraction: one detail-page fetch per new item (the RSS feed no
    longer carries article bodies), BeautifulSoup from the <main> element.
    AI summary: Ollama-compatible LLM via LLM_BASE_URL env var.
    """
    # Backfill empty summaries from previous failed runs
    if existing_table:
        asyncio.run(_backfill_empty_summaries(existing_table))

    # Build set of already-imported URLs for dedup
    existing_urls: set = set()
    if existing_table:
        existing_urls = {row["source_url"] for row in existing_table.rows}
        _echo(f"Existing records: {len(existing_urls)}")

    results: List[Dict[str, Any]] = []
    consecutive_failures = 0
    failed = 0

    with httpx.Client(
        timeout=REQUEST_TIMEOUT,
        follow_redirects=True,
        headers={
            "User-Agent": ("ZeekerBot/1.0 (+https://data.zeeker.sg; sg-gov-newsrooms research bot)")
        },
        limits=httpx.Limits(max_connections=5, max_keepalive_connections=3),
    ) as client:

        # Phase 1: Discover new articles from the RSS feed (metadata only)
        try:
            new_items = discover_news_from_feed(client, existing_urls)
        except Exception as e:
            _echo(
                f"ABORTED (discovery failed: {type(e).__name__}: {e}) — 0 new, 0 failed",
                err=True,
            )
            raise Skip(f"discovery failed: {type(e).__name__}: {e}", kind="blocked")

        if not new_items:
            _echo("No new items to process.")
            _echo("done — 0 new, 0 skipped, 0 failed")
            return []

        # Phase 2: Fetch each new article's page for content
        _echo(f"\nProcessing {len(new_items)} articles...")
        for i, item in enumerate(new_items, 1):
            url = item["source_url"]
            _echo(f"[{i}/{len(new_items)}] {url}")

            try:
                polite_sleep()
                article = fetch_article(url, client)
            except Exception as e:  # noqa: BLE001 - skip item, keep going
                consecutive_failures += 1
                failed += 1
                _echo(f"  → fetch failed ({type(e).__name__}: {e}); skipping", err=True)
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    _echo(
                        f"  → {consecutive_failures} consecutive failures; "
                        f"stopping fetches, importing what we have",
                        err=True,
                    )
                    break
                continue

            content_text = article["content_text"]
            if not content_text:
                # Don't store an empty-content row: URL dedup would never retry
                # it. Skip instead so the next build picks it up again.
                consecutive_failures += 1
                failed += 1
                _echo("  → no extractable content; skipping (will retry next build)", err=True)
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    _echo(
                        f"  → {consecutive_failures} consecutive failures; "
                        f"stopping fetches, importing what we have",
                        err=True,
                    )
                    break
                continue
            consecutive_failures = 0

            title = item["title"] or article["title"]
            published_date = item["published_date"] or article["published_date"]

            result = {
                "id": make_id(url),
                "source_url": url,
                "category": item["category"],
                "title": title,
                "published_date": published_date,
                "content_text": content_text,
                "summary": "",  # Filled in phase 3
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            results.append(result)
            _echo(f"  → {title[:60]} " f"({published_date}, {len(content_text)} chars)")

    if not results:
        _echo("No articles successfully scraped.")
        _echo(f"done — 0 new, 0 skipped, {failed} failed")
        return []

    # Phase 3: Generate AI summaries (async, semaphore-bounded)
    _echo(f"\nGenerating summaries for {len(results)} articles...")
    results = asyncio.run(generate_summaries(results))

    summaries_ok = sum(1 for r in results if r.get("summary"))
    _echo(f"\n{summaries_ok} of {len(results)} summaries generated.")
    _echo(f"done — {len(results)} new, 0 skipped, {failed} failed")
    return results


def transform_data(raw_data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pass-through — no post-processing needed."""
    return raw_data
