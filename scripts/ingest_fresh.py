#!/usr/bin/env python3
"""
48-hour freshness ingest for the Social Media Factory.

WHAT THIS SCRIPT DOES (plain language)
--------------------------------------
Matt's factory only publishes ideas that are still "news" — not a backlog.
This script:

1. Reads the existing watchlists in the repo YAML files. It does not add
   accounts, channels, or bookmarks that are not already listed.
2. Fetches public source pages (YouTube channel videos, GitHub trending,
   and X only when API credentials exist).
3. Drops anything older than 48 hours. Items with no date are also dropped.
4. Writes quote-length excerpts + links only. It never copies a full post,
   transcript, or article, and it never invents Matt facts, numbers,
   customers, or takes.

CUTOFF RULE (the freshness gate)
--------------------------------
    cutoff = now (UTC) minus 48 hours

Anything with a published / updated date *before* that cutoff is
dropped-for-age. This is the same 48-hour window documented in FRESHNESS.md.

Examples (if now is 2026-08-15 12:00 UTC):
    cutoff = 2026-08-13 12:00 UTC
    a video from 2026-08-14 09:00  -> kept
    a post from 2026-08-12 18:00   -> dropped-for-age
    an item with no date           -> dropped (treated as stale)

Usage:
    ./ingest-tick.sh --help
    ./ingest-tick.sh --dry-run
    ./ingest-tick.sh
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Publishing window. Change this only if Matt changes the freshness policy.
FRESHNESS_HOURS = 48

# Quote-length cap: short excerpt, never a full copy of someone else's post.
MAX_EXCERPT_CHARS = 240

USER_AGENT = (
    "SocialMediaFactory/48h-freshness "
    "(+https://github.com/mattrob333/Social-media-factory)"
)

# Queue folders that hold post ideas. READMEs and .gitkeep stay.
QUEUE_DIR_NAMES = (
    "approved",
    "drafts",
    "graded",
    "inbox",
    "network",
    "newsletter",
    "scored",
    "timely",
)

KEEP_FILENAMES = {"README.md", ".gitkeep"}

RELATIVE_AGO_RE = re.compile(
    r"(?:streamed\s+)?"
    r"(?:(?P<num>\d+)\s+)?"
    r"(?P<unit>second|minute|hour|day|week|month|year)s?"
    r"\s+ago",
    re.IGNORECASE,
)

ISO_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})(?:[T\s](\d{2}:\d{2}:\d{2}))?")

# Filename crumbs like week-4-jul21.md or today-jun30.md
MONTH_ABBR = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
MONTH_FILENAME_RE = re.compile(
    r"(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?P<day>\d{1,2})",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso_datetime(value: str) -> datetime | None:
    """Parse an ISO-ish timestamp into an aware UTC datetime."""
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        match = ISO_DATE_RE.search(text)
        if not match:
            return None
        date_part = match.group(1)
        time_part = match.group(2) or "00:00:00"
        parsed = datetime.fromisoformat(f"{date_part}T{time_part}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_relative_ago(text: str, now: datetime) -> datetime | None:
    """
    Turn YouTube-style '5 hours ago' / '1 day ago' into a UTC datetime.

    These labels are approximate. We convert them into a conservative
    timestamp so the 48-hour gate can still run.
    """
    lowered = text.strip().lower()
    if lowered in {"just now", "now"}:
        return now
    if lowered == "today":
        return now
    if lowered == "yesterday":
        return now - timedelta(days=1)

    match = RELATIVE_AGO_RE.search(lowered)
    if not match:
        return None
    num = int(match.group("num") or 1)
    unit = match.group("unit").lower()
    seconds = {
        "second": 1,
        "minute": 60,
        "hour": 3600,
        "day": 86400,
        "week": 86400 * 7,
        "month": 86400 * 30,
        "year": 86400 * 365,
    }[unit]
    return now - timedelta(seconds=num * seconds)


def excerpt(text: str, limit: int = MAX_EXCERPT_CHARS) -> str:
    """Keep a quote-length snippet. Never return a full long copy."""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    trimmed = cleaned[: limit - 1]
    if " " in trimmed:
        trimmed = trimmed.rsplit(" ", 1)[0]
    return trimmed.rstrip(".,;:") + "…"


def fetch_url(url: str, timeout: int = 30) -> tuple[int, str]:
    """GET a URL. Returns (status_code, body). Raises on network errors."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.status, response.read().decode(charset, "replace")


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} did not parse as a YAML mapping")
    return data


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] or "item"


# ---------------------------------------------------------------------------
# Ingest item
# ---------------------------------------------------------------------------

@dataclass
class SourceItem:
    source_type: str  # youtube | x | github | bookmark
    source_name: str
    title: str
    url: str
    published_at: datetime | None
    raw_excerpt: str
    extra: str = ""

    def keep(self, cutoff: datetime) -> bool:
        return self.published_at is not None and self.published_at >= cutoff


@dataclass
class IngestStats:
    kept: int = 0
    dropped_for_age: int = 0
    dropped_no_date: int = 0
    unreachable: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# YouTube — public channel /videos pages (no API key)
# ---------------------------------------------------------------------------

def youtube_handle_from_url(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if parts and parts[0].startswith("@"):
        return parts[0]
    if parts:
        return parts[-1]
    return url


def extract_yt_initial_data(page_html: str) -> dict[str, Any] | None:
    match = re.search(r"var ytInitialData = (\{.*?\});</script>", page_html, re.S)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def iter_lockup_view_models(node: Any):
    if isinstance(node, dict):
        if "lockupViewModel" in node and isinstance(node["lockupViewModel"], dict):
            yield node["lockupViewModel"]
        for value in node.values():
            yield from iter_lockup_view_models(value)
    elif isinstance(node, list):
        for value in node:
            yield from iter_lockup_view_models(value)


def collect_text_blobs(node: Any, acc: list[str] | None = None) -> list[str]:
    if acc is None:
        acc = []
    if isinstance(node, dict):
        for key in ("content", "simpleText", "accessibilityLabel"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                acc.append(value.strip())
        for value in node.values():
            collect_text_blobs(value, acc)
    elif isinstance(node, list):
        for value in node:
            collect_text_blobs(value, acc)
    return acc


def parse_youtube_videos(page_html: str, channel_name: str, now: datetime) -> list[SourceItem]:
    data = extract_yt_initial_data(page_html)
    if not data:
        return []
    items: list[SourceItem] = []
    seen: set[str] = set()
    for lockup in iter_lockup_view_models(data):
        if lockup.get("contentType") not in {None, "LOCKUP_CONTENT_TYPE_VIDEO"}:
            continue
        video_id = lockup.get("contentId")
        if not video_id or video_id in seen:
            continue
        metadata = lockup.get("metadata") or {}
        title_node = (
            metadata.get("lockupMetadataViewModel", {}).get("title")
            if isinstance(metadata, dict)
            else {}
        )
        title = ""
        if isinstance(title_node, dict):
            title = str(title_node.get("content") or "")
        blobs = collect_text_blobs(lockup)
        ago = next((blob for blob in blobs if "ago" in blob.lower() or blob.lower() in {"today", "yesterday", "just now"}), None)
        published = parse_relative_ago(ago, now) if ago else None
        seen.add(str(video_id))
        items.append(
            SourceItem(
                source_type="youtube",
                source_name=channel_name,
                title=title or f"YouTube video {video_id}",
                url=f"https://www.youtube.com/watch?v={video_id}",
                published_at=published,
                raw_excerpt=title,
                extra=ago or "",
            )
        )
    return items


def ingest_youtube(repo_root: Path, now: datetime, stats: IngestStats) -> list[SourceItem]:
    config = load_yaml(repo_root / "channels.yaml")
    channels = config.get("channels") or []
    kept_or_seen: list[SourceItem] = []
    for channel in channels:
        name = channel.get("name") or "unknown-channel"
        url = channel.get("url") or ""
        if not url:
            stats.notes.append(f"youtube: {name} has no url in channels.yaml — skipped")
            continue
        videos_url = url.rstrip("/") + "/videos"
        try:
            status, body = fetch_url(videos_url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            stats.unreachable.append(f"youtube:{name} ({exc})")
            continue
        if status >= 400:
            stats.unreachable.append(f"youtube:{name} (HTTP {status})")
            continue
        items = parse_youtube_videos(body, name, now)
        if not items:
            stats.notes.append(f"youtube: {name} page returned no dated video cards")
        kept_or_seen.extend(items)
    return kept_or_seen


# ---------------------------------------------------------------------------
# GitHub trending — public HTML (daily list is a "today" freshness signal)
# ---------------------------------------------------------------------------

ARTICLE_RE = re.compile(r'<article class="Box-row">(.*?)</article>', re.S)
REPO_HREF_RE = re.compile(r'<h2 class="h3 lh-condensed">\s*<a[^>]+href="/(?P<repo>[^"]+)"', re.S)
DESC_RE = re.compile(r'<p class="col-9 color-fg-muted[^"]*">\s*(?P<desc>.*?)\s*</p>', re.S)
STARS_TODAY_RE = re.compile(r"(?P<n>[\d,]+)\s+stars today", re.I)


def parse_github_trending_html(page_html: str, now: datetime) -> list[SourceItem]:
    items: list[SourceItem] = []
    for block in ARTICLE_RE.findall(page_html):
        href = REPO_HREF_RE.search(block)
        if not href:
            continue
        repo = href.group("repo").strip()
        desc_match = DESC_RE.search(block)
        description = ""
        if desc_match:
            description = html.unescape(re.sub(r"<[^>]+>", "", desc_match.group("desc")))
            description = re.sub(r"\s+", " ", description).strip()
        stars_match = STARS_TODAY_RE.search(block)
        stars_today = 0
        if stars_match:
            stars_today = int(stars_match.group("n").replace(",", ""))
        # Daily trending appearance is itself a last-updated signal of "today".
        items.append(
            SourceItem(
                source_type="github",
                source_name=repo,
                title=repo,
                url=f"https://github.com/{repo}",
                published_at=now,
                raw_excerpt=description or repo,
                extra=f"{stars_today} stars today" if stars_today else "github trending (daily)",
            )
        )
    return items


def github_item_matches_filters(item: SourceItem, filters: dict[str, Any]) -> bool:
    min_stars = int(filters.get("min_stars_gained_today") or 0)
    topics = [str(t).lower() for t in (filters.get("relevance_topics") or [])]
    stars_today = 0
    match = re.search(r"(\d+) stars today", item.extra)
    if match:
        stars_today = int(match.group(1))
    haystack = f"{item.title} {item.raw_excerpt}".lower()
    topic_hit = any(topic in haystack for topic in topics) if topics else True
    return topic_hit or stars_today >= min_stars


def ingest_github(repo_root: Path, now: datetime, stats: IngestStats) -> list[SourceItem]:
    config = load_yaml(repo_root / "github-trending.yaml")
    source = config.get("source") or {}
    filters = config.get("filters") or {}
    max_repos = int(config.get("max_repos_per_tick") or 8)
    pages = []
    if source.get("trending_url"):
        pages.append(source["trending_url"])
    pages.extend(source.get("topic_pages") or [])

    found: list[SourceItem] = []
    seen: set[str] = set()
    for page_url in pages:
        try:
            status, body = fetch_url(page_url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            stats.unreachable.append(f"github:{page_url} ({exc})")
            continue
        if status >= 400:
            stats.unreachable.append(f"github:{page_url} (HTTP {status})")
            continue
        for item in parse_github_trending_html(body, now):
            if item.url in seen:
                continue
            seen.add(item.url)
            found.append(item)

    filtered = [item for item in found if github_item_matches_filters(item, filters)]
    # Prefer higher star-velocity when we have to cap the list.
    def star_key(item: SourceItem) -> int:
        match = re.search(r"(\d+) stars today", item.extra)
        return int(match.group(1)) if match else 0

    filtered.sort(key=star_key, reverse=True)
    return filtered[:max_repos]


# ---------------------------------------------------------------------------
# X / bookmarks — only when credentials exist. Never invent posts.
# ---------------------------------------------------------------------------

def x_bearer_token() -> str | None:
    for key in ("X_BEARER_TOKEN", "TWITTER_BEARER_TOKEN", "X_API_BEARER_TOKEN"):
        value = os.environ.get(key)
        if value:
            return value
    return None


def x_api_get(url: str, token: str) -> dict[str, Any] | None:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None


def ingest_x_accounts(repo_root: Path, now: datetime, cutoff: datetime, stats: IngestStats) -> list[SourceItem]:
    config = load_yaml(repo_root / "x-accounts.yaml")
    accounts = config.get("accounts") or []
    token = x_bearer_token()
    if not token:
        stats.notes.append(
            "x: no X_BEARER_TOKEN / TWITTER_BEARER_TOKEN in the environment. "
            f"{len(accounts)} watchlist handles were read from x-accounts.yaml "
            "and none were invented, but posts cannot be fetched without credentials. "
            "Handles were not added or changed."
        )
        return []

    items: list[SourceItem] = []
    start_time = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    for account in accounts:
        handle = (account.get("handle") or "").lstrip("@")
        name = account.get("name") or handle
        if not handle:
            continue
        lookup = x_api_get(f"https://api.twitter.com/2/users/by/username/{handle}", token)
        user_id = (lookup or {}).get("data", {}).get("id") if lookup else None
        if not user_id:
            stats.unreachable.append(f"x:@{handle} (user lookup failed)")
            continue
        tweets_url = (
            f"https://api.twitter.com/2/users/{user_id}/tweets"
            f"?max_results=10&tweet.fields=created_at,text&start_time={start_time}"
        )
        payload = x_api_get(tweets_url, token)
        if payload is None:
            stats.unreachable.append(f"x:@{handle} (tweets fetch failed)")
            continue
        for tweet in payload.get("data") or []:
            created = parse_iso_datetime(str(tweet.get("created_at") or ""))
            tweet_id = tweet.get("id")
            text = str(tweet.get("text") or "")
            items.append(
                SourceItem(
                    source_type="x",
                    source_name=f"@{handle}",
                    title=f"{name} (@{handle})",
                    url=f"https://x.com/{handle}/status/{tweet_id}",
                    published_at=created,
                    raw_excerpt=text,
                )
            )
    return items


def ingest_bookmarks(repo_root: Path, stats: IngestStats) -> list[SourceItem]:
    config = load_yaml(repo_root / "bookmarks.yaml")
    source = config.get("source") or {}
    user_id = source.get("x_user_id")
    token = os.environ.get("X_USER_TOKEN") or os.environ.get("TWITTER_USER_TOKEN")
    if not token:
        stats.notes.append(
            "bookmarks: bookmarks.yaml was read (x_user_id="
            f"{user_id}). User-context X token is not set, so no bookmarks "
            "were fetched and none were invented."
        )
        return []
    # User-context bookmark fetch is only attempted when a real token exists.
    max_per_tick = int(source.get("max_per_tick") or 50)
    url = f"https://api.twitter.com/2/users/{user_id}/bookmarks?max_results={min(max_per_tick, 50)}&tweet.fields=created_at,text"
    payload = x_api_get(url, token)
    if payload is None:
        stats.unreachable.append("bookmarks: API fetch failed")
        return []
    items: list[SourceItem] = []
    for tweet in payload.get("data") or []:
        items.append(
            SourceItem(
                source_type="bookmark",
                source_name="x-bookmark",
                title="X bookmark",
                url=f"https://x.com/i/web/status/{tweet.get('id')}",
                published_at=parse_iso_datetime(str(tweet.get("created_at") or "")),
                raw_excerpt=str(tweet.get("text") or ""),
            )
        )
    return items


# ---------------------------------------------------------------------------
# Freshness filter + writers
# ---------------------------------------------------------------------------

def apply_freshness_gate(items: list[SourceItem], cutoff: datetime, stats: IngestStats) -> list[SourceItem]:
    kept: list[SourceItem] = []
    for item in items:
        if item.published_at is None:
            stats.dropped_no_date += 1
            continue
        if item.published_at < cutoff:
            stats.dropped_for_age += 1
            continue
        kept.append(item)
    stats.kept = len(kept)
    return kept


def write_ingest_output(repo_root: Path, now: datetime, cutoff: datetime, kept: list[SourceItem], stats: IngestStats) -> Path:
    day = now.strftime("%Y-%m-%d")
    out_dir = repo_root / "ingest" / "fresh" / day
    items_dir = out_dir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)

    # Clear previous files from this same-day folder so reruns do not stack.
    for old in items_dir.glob("*.md"):
        old.unlink()

    index_rows: list[str] = []
    for idx, item in enumerate(kept, start=1):
        snippet = excerpt(item.raw_excerpt or item.title)
        published = item.published_at.strftime("%Y-%m-%dT%H:%M:%SZ") if item.published_at else "unknown"
        filename = f"{idx:02d}-{item.source_type}-{slugify(item.source_name)}.md"
        body = "\n".join(
            [
                f"# {item.title}",
                "",
                f"- source_type: {item.source_type}",
                f"- source: {item.source_name}",
                f"- published_at: {published}",
                f"- url: {item.url}",
                f"- extra: {item.extra}" if item.extra else "- extra:",
                "",
                "## Excerpt (quote-length only — not a full copy)",
                "",
                snippet or "(no excerpt available; link only)",
                "",
            ]
        )
        (items_dir / filename).write_text(body, encoding="utf-8")
        safe_source = item.source_name.replace("|", "/")
        index_rows.append(
            f"| {item.source_type} | {safe_source} | {published} | [link]({item.url}) | {snippet.replace('|', '/')} |"
        )

    index = [
        f"# Fresh ingest — {day}",
        "",
        f"- now (UTC): {now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"- cutoff (now minus {FRESHNESS_HOURS}h): {cutoff.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"- kept: {stats.kept}",
        f"- dropped-for-age: {stats.dropped_for_age}",
        f"- dropped-no-date: {stats.dropped_no_date}",
        f"- unreachable sources: {len(stats.unreachable)}",
        "",
        "This folder is raw source excerpts + links only. It is not a post queue,",
        "and it does not contain invented Matt facts, numbers, customers, or takes.",
        "",
        "## Kept items",
        "",
        "| type | source | published_at | link | excerpt |",
        "|------|--------|--------------|------|---------|",
    ]
    if index_rows:
        index.extend(index_rows)
    else:
        index.append("| — | — | — | — | none kept inside the 48-hour window |")
    if stats.notes:
        index.extend(["", "## Notes", ""])
        index.extend(f"- {note}" for note in stats.notes)
    if stats.unreachable:
        index.extend(["", "## Unreachable sources", ""])
        index.extend(f"- {row}" for row in stats.unreachable)
    index.append("")
    (out_dir / "index.md").write_text("\n".join(index), encoding="utf-8")
    return out_dir


def print_counts(stats: IngestStats, cutoff: datetime, now: datetime) -> None:
    print(f"now:              {now.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    print(f"cutoff:           {cutoff.strftime('%Y-%m-%dT%H:%M:%SZ')}  (now minus {FRESHNESS_HOURS}h)")
    print(f"kept:             {stats.kept}")
    print(f"dropped-for-age:  {stats.dropped_for_age}")
    print(f"dropped-no-date:  {stats.dropped_no_date}")
    print(f"unreachable:      {len(stats.unreachable)}")


# ---------------------------------------------------------------------------
# Queue purge — older than cutoff, or undated, is dead inventory
# ---------------------------------------------------------------------------

def dates_from_queue_file(path: Path, now: datetime) -> list[datetime]:
    """Collect every date signal from the filename and file contents."""
    found: list[datetime] = []
    name = path.name

    for match in ISO_DATE_RE.finditer(name):
        parsed = parse_iso_datetime(match.group(0))
        if parsed:
            found.append(parsed)

    for match in MONTH_FILENAME_RE.finditer(name):
        month = MONTH_ABBR[match.group("mon").lower()]
        day = int(match.group("day"))
        year_match = re.search(r"(20\d{2})", name)
        year = int(year_match.group(1)) if year_match else now.year
        try:
            found.append(datetime(year, month, day, tzinfo=timezone.utc))
        except ValueError:
            pass

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return found

    for match in ISO_DATE_RE.finditer(text):
        parsed = parse_iso_datetime(match.group(0))
        if parsed:
            found.append(parsed)

    # Common frontmatter / digest keys
    for key in ("detected_at", "published", "last_updated", "last_ingest", "Generated"):
        key_re = re.compile(rf"{key}\s*[:=]\s*['\"]?([0-9T:Z+\-\s]+)", re.I)
        for match in key_re.finditer(text):
            parsed = parse_iso_datetime(match.group(1))
            if parsed:
                found.append(parsed)
    return found


def purge_stale_queue(repo_root: Path, cutoff: datetime, now: datetime, dry_run: bool) -> tuple[int, int]:
    """
    Delete queue idea files whose newest date signal is before cutoff,
    or that have no date at all. Keep README.md / .gitkeep and folders.
    """
    queue_root = repo_root / "queue"
    deleted = 0
    kept = 0
    for dir_name in QUEUE_DIR_NAMES:
        folder = queue_root / dir_name
        if not folder.exists():
            continue
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            if path.name in KEEP_FILENAMES:
                continue
            dates = dates_from_queue_file(path, now)
            newest = max(dates) if dates else None
            stale = newest is None or newest < cutoff
            rel = path.relative_to(repo_root)
            if stale:
                print(f"purge  {rel}  (newest={newest.date() if newest else 'no-date'})")
                if not dry_run:
                    path.unlink()
                deleted += 1
            else:
                print(f"keep   {rel}  (newest={newest.date()})")
                kept += 1
    return deleted, kept


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

HELP_EPILOG = f"""
CUTOFF
  The freshness cutoff is always:  now (UTC) minus {FRESHNESS_HOURS} hours.
  Source items older than that cutoff are dropped-for-age.
  Source items with no date are treated as stale and dropped.
  Queue idea files follow the same rule: older than the cutoff is deleted,
  not kept as a backlog. Folder README.md files are never deleted.

WHAT IS WRITTEN
  ingest/fresh/YYYY-MM-DD/index.md plus one short excerpt file per kept item.
  Excerpts are quote-length only. This script does not draft posts and does
  not invent Matt facts, numbers, customers, or takes.

CONFIGS READ (never invented)
  channels.yaml, x-accounts.yaml, bookmarks.yaml, github-trending.yaml
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ingest-tick.sh",
        description=(
            f"48-hour freshness ingest. Cutoff = now minus {FRESHNESS_HOURS} hours. "
            "Older source items are dropped, not queued."
        ),
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and apply the 48h filter, print kept vs dropped-for-age, write nothing, delete nothing.",
    )
    parser.add_argument(
        "--now",
        metavar="ISO",
        help="Override 'now' (UTC). Example: 2026-08-15T12:00:00Z. Used to document/test the cutoff.",
    )
    parser.add_argument(
        "--purge-queue",
        action="store_true",
        help="Also delete stale queue idea files (same 48h cutoff). Default on live runs; skipped on --dry-run unless passed.",
    )
    parser.add_argument(
        "--purge-only",
        action="store_true",
        help="Only purge stale queue idea files. Do not fetch sources.",
    )
    parser.add_argument(
        "--no-purge",
        action="store_true",
        help="Do not touch queue/ even on a live run.",
    )
    return parser


def resolve_now(raw: str | None) -> datetime:
    if not raw:
        return utc_now()
    parsed = parse_iso_datetime(raw)
    if not parsed:
        raise SystemExit(f"Could not parse --now value: {raw}")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    now = resolve_now(args.now)
    cutoff = now - timedelta(hours=FRESHNESS_HOURS)

    print("=== Social Media Factory — 48-hour freshness ingest ===")
    print(f"Freshness window: {FRESHNESS_HOURS} hours")
    print(f"now (UTC):        {now.strftime('%Y-%m-%dT%H:%M:%SZ')}")
    print(f"cutoff:           {cutoff.strftime('%Y-%m-%dT%H:%M:%SZ')}  (now minus {FRESHNESS_HOURS}h)")
    print("Older than cutoff = dead inventory. Undated = stale.")
    print("")

    do_purge = False
    if args.purge_only:
        do_purge = True
    elif args.dry_run:
        do_purge = bool(args.purge_queue)
    else:
        do_purge = not args.no_purge

    if do_purge:
        print("== Queue purge (48h) ==")
        deleted, kept = purge_stale_queue(repo_root, cutoff, now, dry_run=args.dry_run)
        print(f"queue purged: {deleted}  queue kept: {kept}")
        print("")
        if args.purge_only:
            return 0

    print("== Source configs (existing YAML only; no new handles) ==")
    print(f"- {repo_root / 'channels.yaml'}")
    print(f"- {repo_root / 'x-accounts.yaml'}")
    print(f"- {repo_root / 'bookmarks.yaml'}")
    print(f"- {repo_root / 'github-trending.yaml'}")
    print("")

    stats = IngestStats()
    collected: list[SourceItem] = []
    print("== Fetch ==")
    collected.extend(ingest_youtube(repo_root, now, stats))
    collected.extend(ingest_github(repo_root, now, stats))
    collected.extend(ingest_x_accounts(repo_root, now, cutoff, stats))
    collected.extend(ingest_bookmarks(repo_root, stats))
    print(f"source items seen (before age filter): {len(collected)}")
    print("")

    print("== 48-hour freshness gate ==")
    kept = apply_freshness_gate(collected, cutoff, stats)
    print_counts(stats, cutoff, now)
    for note in stats.notes:
        print(f"note: {note}")
    print("")

    if args.dry_run:
        print("dry-run: no files written, no queue files deleted.")
        return 0

    out_dir = write_ingest_output(repo_root, now, cutoff, kept, stats)
    print(f"wrote: {out_dir / 'index.md'}")
    print(f"items: {out_dir / 'items'} ({stats.kept} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
