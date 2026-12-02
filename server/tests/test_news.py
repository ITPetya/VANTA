"""Tests for the news connector and the news endpoints. All content is artificial.

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. HTTP is replaced by ``httpx.MockTransport``.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.config import Settings
from server.crypto import Encryptor, FileKeyProvider, generate_key_line
from server.ingest import news
from server.ingest.news_events import NewsEventEntry
from server.ingest.news_shared import SharedLinkRequest
from server.processing.handlers import process_pending
from server.processing.news import article_id
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 1, 15, 12, 0, tzinfo=UTC)


def _item(n: int, *, pub: datetime | None = None, extra: str = "", link: str | None = None) -> str:
    link = link or f"https://news.example.invalid/artikel-{n}"
    stamp = (pub or NOW - timedelta(minutes=n)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return (
        f"<item><title>Testmeldung {n}</title><link>{link}</link>"
        f'<guid isPermaLink="true">{link}</guid>'
        f"<description>&lt;p&gt;Anreißer {n}&lt;/p&gt;</description>"
        f"<pubDate>{stamp}</pubDate>{extra}</item>"
    )


def _feed(*items: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        "<title>Testfeed</title>" + "".join(items) + "</channel></rss>"
    ).encode()


def _settings(**changes: Any) -> Settings:
    values: dict[str, Any] = {"postgres_password": "unused-test-value", "_env_file": None}
    return Settings(**{**values, **changes})


def _feed_config(key: str = "test_a", **changes: Any) -> news.FeedConfig:
    values: dict[str, Any] = {
        "key": key,
        "name": "Testquelle",
        "section": "Politik",
        "url": f"https://{key}.example.invalid/rss",
        "paywall_markers": ["Plus"],
    }
    return news.FeedConfig.model_validate({**values, **changes})


# --- Parsing and configuration (no database) ---------------------------------------------


def test_parse_rss_entries() -> None:
    entries = news.parse_feed(_feed(_item(1, extra="<category>Plus</category>"), _item(2)))
    assert [e.title for e in entries] == ["Testmeldung 1", "Testmeldung 2"]
    assert entries[0].link == "https://news.example.invalid/artikel-1"
    assert entries[0].categories == ("Plus",)
    assert news.parse_time(entries[0].published) == NOW - timedelta(minutes=1)


def test_parse_atom_entries() -> None:
    atom = (
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom-Meldung</title>'
        b'<link rel="self" href="https://a.example.invalid/self"/>'
        b'<link rel="alternate" href="https://a.example.invalid/x"/>'
        b"<id>urn:test:1</id><updated>2030-01-15T10:00:00Z</updated>"
        b'<summary>Kurz</summary><category term="Wissen"/></entry></feed>'
    )
    (entry,) = news.parse_feed(atom)
    assert entry.link == "https://a.example.invalid/x"
    assert entry.categories == ("Wissen",)
    assert news.parse_time(entry.published) == datetime(2030, 1, 15, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not xml at all",
        b"<html><body>Fehlerseite</body></html>",
        b'<!DOCTYPE rss [<!ENTITY a "aaaa">]>'
        b"<rss><channel><item><title>&a;</title></item></channel></rss>",
        b"<rss><channel><item><title>offen",
    ],
)
def test_parse_rejects_broken_or_dangerous_documents(content: bytes) -> None:
    with pytest.raises(news.FeedError):
        news.parse_feed(content)


def test_entries_without_title_are_ignored() -> None:
    assert news.parse_feed(_feed("<item><link>https://x.example.invalid/a</link></item>")) == []


def test_normalized_link_ignores_tracking_fragment_and_case() -> None:
    a = news.normalize_link("HTTPS://News.Example.invalid/a/?utm_source=x&id=1#top")
    b = news.normalize_link("https://news.example.invalid/a?id=1")
    assert a == b


def test_entry_identity_uses_link_then_guid() -> None:
    with_link = news.RawEntry(
        guid="g1", title="t", description=None, link="https://e.invalid/a", published=None
    )
    other_guid = news.RawEntry(
        guid="g2", title="t", description=None, link="https://e.invalid/a/", published=None
    )
    only_guid = news.RawEntry(guid="g1", title="t", description=None, link=None, published=None)
    nothing = news.RawEntry(guid=None, title="t", description=None, link=None, published=None)
    assert news.entry_key(with_link) == news.entry_key(other_guid)
    assert news.entry_key(only_guid) not in (None, news.entry_key(with_link))
    assert news.entry_key(nothing) is None


def test_paywall_marker_in_category_or_title() -> None:
    plain = news.RawEntry(guid=None, title="Normal", description=None, link=None, published=None)
    by_cat = news.RawEntry(
        guid=None, title="x", description=None, link=None, published=None, categories=("plus",)
    )
    by_title = news.RawEntry(
        guid=None, title="Plus: Titel", description=None, link=None, published=None
    )
    assert not news.is_paywalled(plain, ["Plus"])
    assert news.is_paywalled(by_cat, ["Plus"])
    assert news.is_paywalled(by_title, ["Plus"])
    assert not news.is_paywalled(by_title, [])


def test_clean_text_strips_markup_and_cuts() -> None:
    assert news.clean_text("<p>A &amp; B</p>\n  <b>c</b>", 100) == "A & B c"
    assert len(news.clean_text("x" * 50, 10)) == 10


@pytest.mark.parametrize(
    "link", ["javascript:alert(1)", "file:///etc/passwd", "ftp://x.invalid/a", "/relativ", ""]
)
def test_only_web_links_are_accepted(link: str) -> None:
    assert not news.is_http_link(link)


@pytest.mark.parametrize(
    "data",
    [
        {"feeds": [{"key": "a", "name": "A", "url": "http://x.example.invalid/rss"}]},  # no https
        {"feeds": [{"key": "A B", "name": "A", "url": "https://x.example.invalid/rss"}]},
        {"feeds": [{"key": "a", "name": "A", "url": "https://x.example.invalid/rss", "x": 1}]},
        {
            "feeds": [
                {"key": "a", "name": "A", "url": "https://x.example.invalid/1"},
                {"key": "a", "name": "B", "url": "https://x.example.invalid/2"},
            ]
        },
        {"feeds": [], "extra": 1},
    ],
)
def test_broken_config_is_refused(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        news.NewsConfig.model_validate(data)


def _event(**changes: Any) -> dict[str, Any]:
    entry = {
        "id": str(uuid.uuid4()),
        "article_id": str(uuid.uuid4()),
        "event": "opened",
        "event_date": datetime.now(UTC).isoformat(),
    }
    return {**entry, **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"event": "liked"},
        {"event": ""},
        {"id": "not-a-uuid"},
        {"article_id": "not-a-uuid"},
        {"event_date": "2026-01-01T10:00:00"},  # no time zone
        {"event_date": "1980-01-01T00:00:00+00:00"},
        {"event_date": "2999-01-01T00:00:00+00:00"},
        {"extra": 1},
    ],
)
def test_event_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        NewsEventEntry.model_validate(_event(**changes))


def _read(**changes: Any) -> dict[str, Any]:
    entry = _event(event="read")
    reading = {"dwell_seconds": 95, "scroll_percent": 80, "finished": False, "word_count": 700}
    return {**entry, **reading, **changes}


def test_event_schema_accepts_reading_and_the_new_kinds() -> None:
    entry = NewsEventEntry.model_validate(_read())
    assert entry.dwell_seconds == 95 and entry.finished is False
    assert NewsEventEntry.model_validate(_read(word_count=None)).word_count is None
    for kind in ("saved", "shared"):
        assert NewsEventEntry.model_validate(_event(event=kind)).event == kind


@pytest.mark.parametrize(
    "changes",
    [
        {"dwell_seconds": -1},
        {"dwell_seconds": 86401},
        {"dwell_seconds": 1.5},
        {"scroll_percent": 101},
        {"scroll_percent": -1},
        {"word_count": 100001},
        {"word_count": -5},
        {"finished": "maybe"},
        {"dwell_seconds": None},  # read needs all three
        {"scroll_percent": None},
        {"finished": None},
    ],
)
def test_read_event_rejects_bad_values(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        NewsEventEntry.model_validate(_read(**changes))


@pytest.mark.parametrize("kind", ["shown", "opened", "dismissed", "saved", "shared"])
@pytest.mark.parametrize(
    "extra",
    [{"dwell_seconds": 5}, {"scroll_percent": 5}, {"finished": True}, {"word_count": 5}],
)
def test_reading_fields_only_belong_to_the_read_event(kind: str, extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        NewsEventEntry.model_validate(_event(event=kind, **extra))


def test_article_id_is_stable_and_per_user() -> None:
    key = b"k" * 32
    assert article_id(1, key) == article_id(1, key)
    assert article_id(1, key) != article_id(2, key)


# --- Retrieval with database -------------------------------------------------------------


class FakeFeeds:
    """Serves artificial feeds through ``httpx.MockTransport`` and records the requests."""

    def __init__(self) -> None:
        self.bodies: dict[str, bytes | int] = {}
        self.etags: dict[str, str] = {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host.split(".")[0]
        body = self.bodies[host]
        if isinstance(body, int):
            return httpx.Response(body)
        etag = self.etags.get(host)
        if etag and request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        headers = {"ETag": etag} if etag else {}
        return httpx.Response(200, content=body, headers=headers)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


class Rig:
    def __init__(self, env: Env, tmp_path: Path) -> None:
        assert TEST_URL is not None
        paths = {}
        for level in (2, 3):
            paths[level] = tmp_path / f"level{level}.key"
            paths[level].write_text(generate_key_line() + "\n", encoding="utf-8")
        self.encryptor = Encryptor(FileKeyProvider(paths))  # type: ignore[arg-type]
        self.engine = create_async_engine(
            TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self.settings = _settings()
        self.fake = FakeFeeds()
        self.env = env

    def run(
        self, feeds: list[news.FeedConfig], now: datetime = NOW, settings: Settings | None = None
    ) -> news.SyncResult:
        async def go() -> news.SyncResult:
            async with self.fake.client() as client:
                result = await news.sync(
                    self.factory,
                    self.encryptor,
                    settings or self.settings,
                    client,
                    feeds,
                    user_id=1,
                    now=now,
                )
            await process_pending(self.factory, self.encryptor, user_id=1)
            return result

        return asyncio.run(go())


@pytest.fixture
def rig(env: Env, tmp_path: Path) -> Rig:  # noqa: F811
    return Rig(env, tmp_path)


@db
def test_new_entries_become_articles_with_all_fields(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1, extra="<category>Plus</category>"), _item(2))
    result = rig.run([_feed_config()])
    assert result.feeds[0].new == 2 and result.feeds[0].ok
    rows = rig.env.sql(
        "SELECT title, summary, link, source_name, section, paywall, feed_key"
        " FROM news_articles ORDER BY title"
    )
    assert rows == [
        (
            "Testmeldung 1",
            "Anreißer 1",
            "https://news.example.invalid/artikel-1",
            "Testquelle",
            "Politik",
            True,
            "test_a",
        ),
        (
            "Testmeldung 2",
            "Anreißer 2",
            "https://news.example.invalid/artikel-2",
            "Testquelle",
            "Politik",
            False,
            "test_a",
        ),
    ]
    # Level 1, raw data first, jobs done.
    assert rig.env.sql("SELECT DISTINCT sensitivity FROM raw_items") == [(1,)]
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(2,)]
    assert rig.env.sql("SELECT DISTINCT status FROM queue_jobs") == [("done",)]


@db
def test_repeated_retrieval_creates_no_duplicates(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1), _item(2))
    rig.run([_feed_config()])
    again = rig.run([_feed_config()], now=NOW + timedelta(minutes=30))
    assert again.feeds[0].new == 0 and again.feeds[0].known == 2
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(2,)]
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(2,)]
    assert rig.env.sql("SELECT count(*) FROM queue_jobs") == [(2,)]
    # A new entry in the feed is added, the others stay.
    rig.fake.bodies["test_a"] = _feed(_item(3), _item(1), _item(2))
    third = rig.run([_feed_config()], now=NOW + timedelta(minutes=60))
    assert third.feeds[0].new == 1
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(3,)]


@db
def test_same_article_in_two_feeds_exists_once(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1))
    rig.fake.bodies["test_b"] = _feed(
        _item(1, link="https://news.example.invalid/artikel-1/?utm_source=b")
    )
    rig.run([_feed_config("test_a"), _feed_config("test_b")])
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(1,)]


@db
def test_broken_feed_reports_error_and_others_continue(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1))
    rig.fake.bodies["test_b"] = b"<html>Wartungsarbeiten</html>"
    rig.fake.bodies["test_c"] = 503
    rig.fake.bodies["test_d"] = _feed(_item(4))
    feeds = [_feed_config(k) for k in ("test_b", "test_c", "test_a", "test_d")]
    result = rig.run(feeds)
    assert [f.ok for f in result.feeds] == [False, False, True, True]
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(2,)]
    sources = dict(
        (key, (ok, error))
        for key, ok, error in rig.env.sql(
            "SELECT source_key, last_success_at IS NOT NULL, last_error FROM data_sources"
        )
    )
    assert sources["news.test_a"] == (True, None)
    assert sources["news.test_d"] == (True, None)
    assert sources["news.test_b"][0] is False and sources["news.test_b"][1]
    assert "503" in str(sources["news.test_c"][1])
    # The overall source works as long as one feed does.
    assert sources["news"] == (True, None)


@db
def test_all_feeds_failing_reports_on_the_overall_source(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = 500
    rig.run([_feed_config()])
    rows = rig.env.sql(
        "SELECT last_success_at, last_error FROM data_sources WHERE source_key = 'news'"
    )
    assert rows[0][0] is None and rows[0][1]


@db
def test_failed_feed_recovers_with_next_run(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = 500
    rig.run([_feed_config()])
    rig.fake.bodies["test_a"] = _feed(_item(1))
    result = rig.run([_feed_config()], now=NOW + timedelta(minutes=30))
    assert result.feeds[0].ok and result.feeds[0].new == 1
    assert rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'news.test_a'") == [
        (None,)
    ]


@db
def test_conditional_request_with_etag(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1))
    rig.fake.etags["test_a"] = '"v1"'
    rig.run([_feed_config()])
    assert "If-None-Match" not in rig.fake.requests[0].headers
    assert rig.fake.requests[0].headers["User-Agent"].startswith("VANTA-RSS/")
    second = rig.run([_feed_config()], now=NOW + timedelta(minutes=30))
    assert rig.fake.requests[1].headers["If-None-Match"] == '"v1"'
    assert second.feeds[0].not_modified and second.feeds[0].ok
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(1,)]
    # Not modified still counts as a successful run for the monitoring.
    assert rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'news.test_a'") == [
        (None,)
    ]


@db
def test_invalid_links_and_old_entries_are_skipped(rig: Rig) -> None:
    old = _item(9, pub=NOW - timedelta(days=60))
    rig.fake.bodies["test_a"] = _feed(
        _item(1), _item(2, link="javascript:alert(1)"), old, "<item><title>ohne Link</title></item>"
    )
    result = rig.run([_feed_config()])
    assert result.feeds[0].new == 1 and result.feeds[0].skipped == 3
    assert rig.env.sql("SELECT title FROM news_articles") == [("Testmeldung 1",)]


@db
def test_retention_deletes_only_articles_without_interaction(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1), _item(2), _item(3))
    rig.run([_feed_config()])
    ids = {title: str(uid) for uid, title in rig.env.sql("SELECT id, title FROM news_articles")}
    # An opened article and a merely shown one.
    rig.env.sql(
        "INSERT INTO news_events (user_id, id, article_id, event, event_date, raw_item_id)"
        f" SELECT 1, '{uuid.uuid4()}', '{ids['Testmeldung 1']}', 'opened', now(), min(id)"
        " FROM raw_items"
    )
    rig.env.sql(
        "INSERT INTO news_events (user_id, id, article_id, event, event_date, raw_item_id)"
        f" SELECT 1, '{uuid.uuid4()}', '{ids['Testmeldung 2']}', 'shown', now(), min(id)"
        " FROM raw_items"
    )
    result = rig.run([_feed_config()], now=NOW + timedelta(days=45))
    assert result.purged == 2
    assert rig.env.sql("SELECT title FROM news_articles") == [("Testmeldung 1",)]
    # The deleted articles do not come back while their entries stay in the feed.
    rig.run([_feed_config()], now=NOW + timedelta(days=45, minutes=30))
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(1,)]


# --- Endpoints ---------------------------------------------------------------------------


def _get(env: Env, device: int, path: str) -> Any:
    return env.client.get(path, headers=env.signed(device, method="GET", path=path))


@db
def test_news_endpoints_need_a_signature(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/news").status_code == 401
    assert env.client.post("/v1/news/events", json={"entries": [_event()]}).status_code == 401


@db
def test_list_is_newest_first_limited_and_hides_dismissed(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(*[_item(n) for n in range(1, 6)])
    rig.run([_feed_config()])
    device = rig.env.register()
    response = _get(rig.env, device, "/v1/news")
    assert response.status_code == 200, response.text
    items = response.json()["news"]
    assert [i["title"] for i in items] == [f"Testmeldung {n}" for n in range(1, 6)]
    assert items[0]["source"] == "Testquelle" and items[0]["section"] == "Politik"
    assert items[0]["opened"] is False and items[0]["paywall"] is False
    assert len(_get(rig.env, device, "/v1/news?limit=2").json()["news"]) == 2

    opened, dismissed = items[0]["id"], items[1]["id"]
    events = [
        _event(article_id=opened, event="opened"),
        _event(article_id=dismissed, event="dismissed"),
        _event(article_id=items[2]["id"], event="shown"),
    ]
    sent = post(rig.env, device, "/v1/news/events", {"entries": events})
    assert sent.status_code == 200, sent.text
    assert sent.json()["accepted_ids"] == [e["id"] for e in events]
    after = _get(rig.env, device, "/v1/news").json()["news"]
    assert [i["id"] for i in after] == [i["id"] for i in items if i["id"] != dismissed]
    assert after[0]["opened"] is True and after[1]["opened"] is False


@db
def test_reading_events_are_stored_and_saved_shows_in_the_list(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1), _item(2))
    rig.run([_feed_config()])
    device = rig.env.register()
    items = _get(rig.env, device, "/v1/news").json()["news"]
    assert [i["saved"] for i in items] == [False, False]
    events = [
        _read(article_id=items[0]["id"]),
        _event(article_id=items[1]["id"], event="saved"),
        _event(article_id=items[0]["id"], event="shared"),
    ]
    assert post(rig.env, device, "/v1/news/events", {"entries": events}).status_code == 200
    assert rig.env.sql(
        "SELECT dwell_seconds, scroll_percent, finished, word_count FROM news_events"
        " WHERE event = 'read'"
    ) == [(95, 80, False, 700)]
    assert rig.env.sql(
        "SELECT count(*) FROM news_events WHERE event <> 'read' AND dwell_seconds IS NOT NULL"
    ) == [(0,)]
    after = _get(rig.env, device, "/v1/news").json()["news"]
    assert [i["saved"] for i in after] == [False, True]


@db
def test_events_are_idempotent_encrypted_and_reported(rig: Rig) -> None:
    rig.fake.bodies["test_a"] = _feed(_item(1))
    rig.run([_feed_config()])
    device = rig.env.register()
    article = _get(rig.env, device, "/v1/news").json()["news"][0]["id"]
    events = [_event(article_id=article), _event(article_id=article, event="shown")]
    for _ in range(2):
        assert post(rig.env, device, "/v1/news/events", {"entries": events}).status_code == 200
    assert rig.env.sql("SELECT count(*) FROM news_events") == [(2,)]
    assert rig.env.sql(
        "SELECT r.sensitivity FROM raw_items r JOIN data_sources s ON s.id = r.source_id"
        " WHERE s.source_key = 'app_news' GROUP BY r.sensitivity"
    ) == [(2,)]
    assert rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'app_news'") == [
        (None,)
    ]


@db
def test_event_for_unknown_article_is_kept(rig: Rig) -> None:
    device = rig.env.register()
    entry = _event()
    assert post(rig.env, device, "/v1/news/events", {"entries": [entry]}).status_code == 200
    assert rig.env.sql("SELECT count(*) FROM news_events") == [(1,)]


@db
def test_user_sees_only_own_articles(rig: Rig) -> None:
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    rig.env.sql(
        "INSERT INTO data_sources (user_id, source_key, expected_interval_seconds, sensitivity)"
        " VALUES (2, 'news', 3600, 1)"
    )
    rig.env.sql(
        "INSERT INTO raw_items"
        " (user_id, source_id, sensitivity, content_hash, content_type, payload)"
        " SELECT 2, id, 1, decode(repeat('ab', 32), 'hex'), 'x', ''::bytea FROM data_sources"
        " WHERE user_id = 2"
    )
    rig.env.sql(
        "INSERT INTO news_articles (user_id, id, link_key, feed_key, source_name, title, link,"
        " published_at, raw_item_id)"
        f" SELECT 2, '{uuid.uuid4()}', decode(repeat('cd', 32), 'hex'), 'k', 'Q', 'Fremd',"
        " 'https://x.example.invalid/a', now(), id FROM raw_items WHERE user_id = 2"
    )
    device = rig.env.register()
    assert _get(rig.env, device, "/v1/news").json() == {"news": []}


@db
@pytest.mark.parametrize(
    "payload",
    [
        {"entries": []},
        {},
        {"entries": [_event(event="liked")]},
        {"entries": [_event(), {"id": "broken"}]},
        {"entries": [_event(extra=1)]},
        {"entries": [_event(dwell_seconds=5)]},
        {"entries": [_read(dwell_seconds=-1)]},
        {"entries": [_read(scroll_percent=500)]},
        {"entries": [_event()], "extra": 1},
        {"entries": [_event() for _ in range(501)]},
    ],
)
def test_invalid_events_are_rejected_and_store_nothing(rig: Rig, payload: dict[str, Any]) -> None:
    device = rig.env.register()
    assert post(rig.env, device, "/v1/news/events", payload).status_code == 422
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(0,)]


@db
@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=abc", "limit=-1"])
def test_invalid_list_query_is_rejected(rig: Rig, query: str) -> None:
    device = rig.env.register()
    assert _get(rig.env, device, f"/v1/news?{query}").status_code == 422


# --- Shared links (#128) -----------------------------------------------------------------


def _share(**changes: Any) -> dict[str, Any]:
    entry = {
        "id": str(uuid.uuid4()),
        "url": "https://shared.example.invalid/artikel?id=1",
        "title": "Geteilter Testartikel",
        "shared_at": datetime.now(UTC).isoformat(),
    }
    return {**entry, **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "http://shared.example.invalid/a"},
        {"url": "javascript:alert(1)"},
        {"url": "file:///etc/passwd"},
        {"url": "ftp://shared.example.invalid/a"},
        {"url": "https://user:pw@shared.example.invalid/a"},
        {"url": "https://shared.example.invalid:8443/a"},
        {"url": "https:///nohost"},
        {"url": "https://shared.example.invalid/a b"},
        {"url": "https://shared.example.invalid/" + "a" * 2000},
        {"url": ""},
        {"title": "x" * 301},
        {"id": "broken"},
        {"shared_at": "2030-01-01T12:00:00"},
        {"shared_at": (datetime.now(UTC) + timedelta(days=3)).isoformat()},
        {"shared_at": (datetime.now(UTC) - timedelta(days=400)).isoformat()},
        {"extra": 1},
    ],
)
def test_invalid_shared_links_are_rejected_by_the_schema(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SharedLinkRequest.model_validate(_share(**changes))


def test_shared_link_without_title_is_valid() -> None:
    entry = _share()
    del entry["title"]
    assert SharedLinkRequest.model_validate(entry).title is None


@db
def test_shared_link_creates_article_signal_and_listing(rig: Rig) -> None:
    device = rig.env.register()
    assert rig.env.client.post("/v1/news/shared", json=_share()).status_code == 401
    entry = _share()
    for _ in range(2):  # repeating the same ID changes nothing
        sent = post(rig.env, device, "/v1/news/shared", entry)
        assert sent.status_code == 200, sent.text
        assert sent.json() == {"accepted_id": entry["id"]}
    asyncio.run(process_pending(rig.factory, rig.encryptor, user_id=1))
    assert rig.env.sql("SELECT title, feed_key, source_name FROM news_articles") == [
        ("Geteilter Testartikel", "shared", "shared.example.invalid")
    ]
    assert rig.env.sql("SELECT count(*) FROM news_events WHERE event = 'forwarded'") == [(1,)]
    assert rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'app_shared'") == [
        (None,)
    ]
    shared = _get(rig.env, device, "/v1/news/shared").json()["news"]
    assert [i["title"] for i in shared] == ["Geteilter Testartikel"]


@db
def test_shared_link_links_an_existing_article(rig: Rig) -> None:
    link = "https://news.example.invalid/artikel-1"
    rig.fake.bodies["test_a"] = _feed(_item(1))
    rig.run([_feed_config()])
    device = rig.env.register()
    # Same address with a tracking parameter and without a title: the same article.
    entry = _share(url=link + "?utm_source=x", title=None)
    assert post(rig.env, device, "/v1/news/shared", entry).status_code == 200
    asyncio.run(process_pending(rig.factory, rig.encryptor, user_id=1))
    assert rig.env.sql("SELECT title FROM news_articles") == [("Testmeldung 1",)]
    shared = _get(rig.env, device, "/v1/news/shared").json()["news"]
    assert [i["title"] for i in shared] == ["Testmeldung 1"]


@db
def test_shared_link_without_title_uses_the_host(rig: Rig) -> None:
    device = rig.env.register()
    entry = _share(title=None)
    assert post(rig.env, device, "/v1/news/shared", entry).status_code == 200
    asyncio.run(process_pending(rig.factory, rig.encryptor, user_id=1))
    assert rig.env.sql("SELECT title FROM news_articles") == [("shared.example.invalid",)]


@db
def test_shared_article_is_kept_by_the_retention(rig: Rig) -> None:
    device = rig.env.register()
    entry = _share(shared_at=(datetime.now(UTC) - timedelta(days=100)).isoformat())
    assert post(rig.env, device, "/v1/news/shared", entry).status_code == 200
    asyncio.run(process_pending(rig.factory, rig.encryptor, user_id=1))
    rig.fake.bodies["test_a"] = _feed()
    rig.run([_feed_config()], now=datetime.now(UTC))
    assert rig.env.sql("SELECT count(*) FROM news_articles") == [(1,)]


@db
@pytest.mark.parametrize(
    "payload",
    [
        {},
        _share(url="http://shared.example.invalid/a"),
        _share(extra=1),
        {"entries": [_share()]},
    ],
)
def test_invalid_shared_links_are_rejected_and_store_nothing(
    rig: Rig, payload: dict[str, Any]
) -> None:
    device = rig.env.register()
    assert post(rig.env, device, "/v1/news/shared", payload).status_code == 422
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(0,)]
