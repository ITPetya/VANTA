"""News connector: retrieval of RSS and Atom feeds (level 1).

Flow (like every source): store each feed entry unchanged as a raw item, enqueue a job in the
same transaction, turn it into an article later (``server/processing/news.py``). Only what the
feed itself delivers is stored: title, teaser, link, time, section. The connector never fetches
the article page, never logs in and never touches content behind a paywall; the user opens
the link with their own subscription.

Idempotence: an entry is identified by its normalized link (the GUID if it has no link), not
by its content, so a repeated retrieval and the same article in two feeds create one raw item.

Politeness: own User-Agent, ``If-None-Match`` and ``If-Modified-Since`` from the last answer,
size limit, timeout. A broken feed is reported to the self monitoring under its own source key
(``news.<feed>``) and never stops the other feeds.
"""

import hashlib
import html
import json
import logging
import re
import xml.etree.ElementTree as ET  # noqa: S405 - DOCTYPE and entities are refused before parsing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import delete, exists, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import NewsArticle, NewsEvent, NewsFeedState
from server.ingest.source_schemas import validate_feed_url
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.queue import ingest_raw_item

logger = logging.getLogger("vanta.news")

SOURCE_KEY = "news"
SENSITIVITY = 1
NEWS_JOB = "news.entry"
NEWS_CONTENT_TYPE = "application/vnd.vanta.news-entry+json"
USER_AGENT = "VANTA-RSS/0.1 (personal feed reader, AGPL-3.0)"

# Expected interval of a single feed for the self monitoring (retrieval runs every 30 to 60
# minutes, so one missed hour is already a signal).
FEED_INTERVAL_SECONDS = 3600
REQUEST_TIMEOUT = httpx.Timeout(30.0)
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_ENTRIES_PER_FEED = 500
# Bounds the stored raw entry; longer feed fields are cut (they are display texts only).
MAX_FIELD_LENGTH = 10_000
MAX_LINK_LENGTH = 2000
MAX_TITLE_LENGTH = 500
MAX_SUMMARY_LENGTH = 2000
# Tracking parameters are not part of the identity of an article.
_TRACKING_PARAMS = ("utm_", "fbclid", "gclid", "wt_mc", "ref")


class NewsError(Exception):
    """Base class for errors of the news connector."""


class FeedError(NewsError):
    """A feed could not be fetched or read. The text is safe to show (no feed content)."""


# --- Configuration -----------------------------------------------------------------------


class FeedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Stable technical name, part of the monitoring key ``news.<key>``.
    key: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,40}$")]
    # Name of the source as shown in the app, e.g. "FAZ".
    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    # Section (Rubrik) of all entries of this feed, e.g. "Politik".
    section: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    url: Annotated[str, StringConstraints(max_length=MAX_LINK_LENGTH)]
    enabled: bool = True
    # An entry counts as paid content if one of its categories equals one of these markers
    # or its title starts with one (case-insensitive). Empty: never marked.
    paywall_markers: list[Annotated[str, StringConstraints(min_length=1, max_length=50)]] = Field(
        default_factory=list, max_length=20
    )

    @model_validator(mode="after")
    def _check_url(self) -> "FeedConfig":
        parts = urlsplit(self.url)
        if parts.scheme != "https" or not parts.netloc:
            raise ValueError("feed url must be an https address")
        return self


class NewsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feeds: list[FeedConfig] = Field(max_length=100)

    @model_validator(mode="after")
    def _check_keys(self) -> "NewsConfig":
        keys = [feed.key for feed in self.feeds]
        if len(set(keys)) != len(keys):
            raise ValueError("feed keys must be unique")
        return self


def load_feeds(path: Path | None) -> list[FeedConfig]:
    """Enabled feeds from the JSON file. A missing or broken file raises: a connector that
    silently has nothing to do would hide the mistake (silence is an error)."""
    if path is None:
        raise NewsError("VANTA_NEWS_CONFIG_PATH is not set (template: config.example/news.json)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        config = NewsConfig.model_validate(data)
    except (OSError, ValueError) as exc:
        raise NewsError(f"news configuration unusable: {type(exc).__name__}") from exc
    return [feed for feed in config.feeds if feed.enabled]


# --- Parsing -----------------------------------------------------------------------------


@dataclass(frozen=True)
class RawEntry:
    """One feed entry as the feed delivers it (fields only cut to a maximum length)."""

    guid: str | None
    title: str
    description: str | None
    link: str | None
    published: str | None
    categories: tuple[str, ...] = field(default_factory=tuple)


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _text(element: ET.Element | None) -> str | None:
    if element is None or element.text is None:
        return None
    value = element.text.strip()
    return value[:MAX_FIELD_LENGTH] if value else None


def _child(element: ET.Element, *names: str) -> ET.Element | None:
    for child in element:
        if _local(child.tag) in names:
            return child
    return None


def _atom_link(element: ET.Element) -> str | None:
    best: str | None = None
    for child in element:
        if _local(child.tag) != "link" or not child.get("href"):
            continue
        if child.get("rel") in (None, "alternate"):
            return child.get("href")
        best = best or child.get("href")
    return best


def parse_feed(content: bytes) -> list[RawEntry]:
    """Entries of an RSS or Atom document. Raises ``FeedError`` if it is not a feed."""
    # Entity declarations allow expansion attacks. Real feeds do not need them.
    if re.search(rb"<!\s*(DOCTYPE|ENTITY)", content, re.IGNORECASE):
        raise FeedError("Feed enthält DOCTYPE oder ENTITY und wird abgelehnt")
    try:
        root = ET.fromstring(content)  # noqa: S314 - see the check above
    except ET.ParseError as exc:
        raise FeedError("Feed ist kein gültiges XML") from exc
    if _local(root.tag) not in ("rss", "feed", "RDF"):
        raise FeedError("Dokument ist weder RSS noch Atom")
    entries: list[RawEntry] = []
    for element in root.iter():
        if _local(element.tag) not in ("item", "entry"):
            continue
        title = _text(_child(element, "title"))
        if title is None:
            continue
        link = _text(_child(element, "link")) or _atom_link(element)
        categories = tuple(
            value
            for cat in element
            if _local(cat.tag) == "category"
            for value in [(cat.get("term") or _text(cat) or "").strip()]
            if value
        )[:20]
        entries.append(
            RawEntry(
                guid=_text(_child(element, "guid", "id")),
                title=title,
                description=_text(_child(element, "description", "summary")),
                link=link[:MAX_FIELD_LENGTH] if link else None,
                published=_text(_child(element, "pubDate", "published", "updated", "date")),
                categories=categories,
            )
        )
        if len(entries) >= MAX_ENTRIES_PER_FEED:
            break
    return entries


def parse_time(value: str | None) -> datetime | None:
    """Publication time (RFC 2822 or ISO 8601) in UTC, or None if absent or unreadable."""
    if not value:
        return None
    parsed: datetime | None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


_TAG = re.compile(r"<[^>]*>")
_SPACE = re.compile(r"\s+")


def clean_text(value: str, max_length: int) -> str:
    """Plain text from a feed field: tags removed, entities decoded, spaces collapsed."""
    text = html.unescape(_TAG.sub(" ", html.unescape(value)))
    text = _SPACE.sub(" ", text).strip()
    if len(text) > max_length:
        text = text[: max_length - 1].rstrip() + "…"
    return text


def is_http_link(link: str | None) -> bool:
    """Only web addresses are accepted as article links (no javascript:, file: and the like)."""
    if not link or len(link) > MAX_LINK_LENGTH:
        return False
    parts = urlsplit(link)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def normalize_link(link: str) -> str:
    """Link without fragment and tracking parameters, lower case host, no trailing slash."""
    parts = urlsplit(link.strip())
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not k.lower().startswith(_TRACKING_PARAMS)
        )
    )
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def entry_key(entry: RawEntry) -> bytes | None:
    """Identity of an article: normalized link, else GUID. None if the entry has neither."""
    if entry.link:
        identity = normalize_link(entry.link)
    elif entry.guid:
        identity = f"guid:{entry.guid}"
    else:
        return None
    return hashlib.sha256(f"vanta-news|{identity}".encode()).digest()


def is_paywalled(entry: RawEntry, markers: list[str]) -> bool:
    lowered = [marker.lower() for marker in markers]
    if not lowered:
        return False
    if any(category.lower() in lowered for category in entry.categories):
        return True
    title = entry.title.lower()
    return any(title.startswith(marker) for marker in lowered)


# --- Retrieval ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedResult:
    key: str
    ok: bool
    new: int = 0
    known: int = 0
    skipped: int = 0
    not_modified: bool = False
    error: str | None = None


@dataclass(frozen=True)
class SyncResult:
    feeds: list[FeedResult]
    purged: int = 0

    @property
    def failed(self) -> list[FeedResult]:
        return [feed for feed in self.feeds if not feed.ok]


@dataclass(frozen=True)
class _Fetched:
    # None: the server answered 304, nothing new.
    content: bytes | None
    etag: str | None
    last_modified: str | None


MAX_REDIRECTS = 5


async def _fetch(client: httpx.AsyncClient, url: str, state: NewsFeedState | None) -> _Fetched:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5",
    }
    if state is not None and state.etag:
        headers["If-None-Match"] = state.etag
    if state is not None and state.last_modified:
        headers["If-Modified-Since"] = state.last_modified
    current = url
    # Redirects are followed by hand: every target must pass the same address rules as a
    # configured feed (https, public host name), or a feed could lead the server into the
    # home network.
    for _ in range(MAX_REDIRECTS + 1):
        async with client.stream(
            "GET", current, headers=headers, timeout=REQUEST_TIMEOUT, follow_redirects=False
        ) as response:
            if response.is_redirect:
                location = response.headers.get("location", "")
                try:
                    current = validate_feed_url(urljoin(current, location))
                except ValueError:
                    raise FeedError("Feed leitet auf eine nicht erlaubte Adresse weiter") from None
                continue
            if response.status_code == 304:
                return _Fetched(None, None, None)
            if response.status_code != 200:
                raise FeedError(f"Feed antwortet mit Status {response.status_code}")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_FEED_BYTES:
                    raise FeedError("Feed ist größer als erlaubt")
                chunks.append(chunk)
            return _Fetched(
                b"".join(chunks),
                (response.headers.get("etag") or "")[:500] or None,
                (response.headers.get("last-modified") or "")[:100] or None,
            )
    raise FeedError("Feed leitet zu oft weiter")


def _payload(feed: FeedConfig, entry: RawEntry, fetched_at: datetime) -> bytes:
    return json.dumps(
        {
            "feed_key": feed.key,
            "source_name": feed.name,
            "section": feed.section,
            "guid": entry.guid,
            "title": entry.title,
            "description": entry.description,
            "link": entry.link,
            "published": entry.published,
            "categories": list(entry.categories),
            "paywall": is_paywalled(entry, feed.paywall_markers),
            "fetched_at": fetched_at.isoformat(),
        },
        sort_keys=True,
    ).encode()


async def _store_feed(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    raw_source_id: int,
    feed: FeedConfig,
    entries: list[RawEntry],
    fetched_at: datetime,
    retention: timedelta,
) -> tuple[int, int, int]:
    """Store the entries of one feed. Returns (new, known, skipped)."""
    new = known = skipped = 0
    for entry in entries:
        key = entry_key(entry)
        published = parse_time(entry.published)
        if (
            key is None
            or (entry.link is not None and not is_http_link(entry.link))
            # Already older than the retention: it would be deleted again right away.
            or (published is not None and published < fetched_at - retention)
        ):
            skipped += 1
            continue
        result = await ingest_raw_item(
            session,
            user_id=user_id,
            source_id=raw_source_id,
            content_type=NEWS_CONTENT_TYPE,
            payload=encryptor.encrypt(user_id, SENSITIVITY, _payload(feed, entry, fetched_at)),
            sensitivity=SENSITIVITY,
            job_type=NEWS_JOB,
            occurred_at=published,
            content_hash=key,
        )
        if result.duplicate:
            known += 1
        else:
            new += 1
    return new, known, skipped


async def sync_feed(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    client: httpx.AsyncClient,
    feed: FeedConfig,
    *,
    user_id: int,
    now: datetime,
) -> FeedResult:
    """Retrieve one feed and report to the self monitoring. Never raises for feed problems."""
    feed_source = f"{SOURCE_KEY}.{feed.key}"
    try:
        async with factory() as session:
            raw_source_id = await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            await ensure_source(
                session,
                user_id=user_id,
                source_key=feed_source,
                spec=(FEED_INTERVAL_SECONDS, SENSITIVITY),
            )
            state = await session.get(NewsFeedState, (user_id, feed.key))
            await session.commit()
            fetched = await _fetch(client, feed.url, state)
            if fetched.content is None:
                result = FeedResult(feed.key, ok=True, not_modified=True)
            else:
                entries = parse_feed(fetched.content)
                new, known, skipped = await _store_feed(
                    session,
                    encryptor,
                    user_id=user_id,
                    raw_source_id=raw_source_id,
                    feed=feed,
                    entries=entries,
                    fetched_at=now,
                    retention=timedelta(days=settings.news_retention_days),
                )
                # The caching headers are only kept after the entries are stored, so a failed
                # run asks for the full feed again.
                await session.execute(
                    insert(NewsFeedState)
                    .values(
                        user_id=user_id,
                        feed_key=feed.key,
                        etag=fetched.etag,
                        last_modified=fetched.last_modified,
                    )
                    .on_conflict_do_update(
                        index_elements=["user_id", "feed_key"],
                        set_={
                            "etag": fetched.etag,
                            "last_modified": fetched.last_modified,
                            "updated_at": func.now(),
                        },
                    )
                )
                await session.commit()
                result = FeedResult(feed.key, ok=True, new=new, known=known, skipped=skipped)
    except Exception as exc:  # noqa: BLE001 - one broken feed must not stop the others
        # Own messages are safe; for anything else only the type (feed content stays out).
        text = str(exc) if isinstance(exc, NewsError) else type(exc).__name__
        logger.warning("feed %s failed: %s", feed.key, text)
        try:
            async with factory() as session:
                await report_failure(session, user_id=user_id, source_key=feed_source, error=text)
                await session.commit()
        except Exception as report_exc:  # noqa: BLE001 - reporting must not stop the run either
            logger.error("feed %s: report failed: %s", feed.key, type(report_exc).__name__)
        return FeedResult(feed.key, ok=False, error=text)
    async with factory() as session:
        await report_success(session, user_id=user_id, source_key=feed_source, at=now)
        await session.commit()
    return result


async def purge_old_articles(
    session: AsyncSession, *, user_id: int, retention_days: int, now: datetime
) -> int:
    """Delete articles older than the retention that the user never opened or dismissed.

    Articles with an interaction stay: they are the basis of the interest profile. Raw items
    stay as well, so a deleted article is not created again while its entry is still in a feed.
    """
    interacted = exists().where(
        NewsEvent.user_id == NewsArticle.user_id,
        NewsEvent.article_id == NewsArticle.id,
        NewsEvent.event.in_(("opened", "dismissed")),
    )
    result = await session.execute(
        delete(NewsArticle).where(
            NewsArticle.user_id == user_id,
            NewsArticle.published_at < now - timedelta(days=retention_days),
            ~interacted,
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def sync(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    client: httpx.AsyncClient,
    feeds: list[FeedConfig],
    *,
    user_id: int,
    now: datetime | None = None,
) -> SyncResult:
    """One retrieval run over all feeds, then the retention cleanup.

    The overall source ``news`` reports success if at least one feed worked, failure if all
    failed (or none is configured).
    """
    now = now or datetime.now(UTC)
    results = [
        await sync_feed(factory, encryptor, settings, client, feed, user_id=user_id, now=now)
        for feed in feeds
    ]
    async with factory() as session:
        await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
        if any(result.ok for result in results):
            await report_success(session, user_id=user_id, source_key=SOURCE_KEY, at=now)
        else:
            await report_failure(
                session,
                user_id=user_id,
                source_key=SOURCE_KEY,
                error="Kein Feed konnte abgerufen werden" if feeds else "Keine Feeds konfiguriert",
                at=now,
            )
        purged = await purge_old_articles(
            session, user_id=user_id, retention_days=settings.news_retention_days, now=now
        )
        await session.commit()
    return SyncResult(feeds=results, purged=purged)
