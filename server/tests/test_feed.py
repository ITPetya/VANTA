"""Tests for the newsfeed (server/processing/feed.py, server/api/feed.py).

All content is artificial. Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_uploads.py)
and DROP the public schema: use an empty throwaway database only.
"""

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from server.api.feed import FeedEvent, FeedEventUpload
from server.api.uploads import get_upload_encryptor
from server.config import Settings
from server.db.models import Insight, NewsArticle
from server.processing import feed, feed_detail
from server.processing.briefing import MailInfo
from server.processing.classify import Analysis
from server.processing.feed import (
    CAPS,
    CardTarget,
    FeedCard,
    briefing_card,
    briefing_text,
    cursor_valid,
    insight_card,
    mail_card,
    news_card,
    select_cards,
)
from server.processing.interests import Profile, ProfileTopic, StoredProfile, build_profile
from server.tests.test_briefing import Day
from server.tests.test_classify import Rig
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)
TODAY = date(2030, 3, 4)


def _card(kind: str = "news", *, hours: float = 1, **changes: Any) -> FeedCard:
    item_id = changes.pop("item_id", f"{kind}:{uuid.uuid4()}")
    values: dict[str, Any] = {
        "id": item_id,
        "kind": kind,
        "title": "Titel",
        "text": "Text",
        "at": NOW - timedelta(hours=hours),
        "priority": 1,
        "reason": "Weil Test",
        "target": CardTarget(type="article", id=item_id.partition(":")[2]),
        "read": False,
        "relevance": 0.5,
    }
    return FeedCard(**{**values, **changes})


def _profile(topic: str, weight: float = 1.0) -> Profile:
    stored = StoredProfile(
        summary="", half_life_days=30, topics=[ProfileTopic(topic=topic, weight=weight)]
    )
    return build_profile(stored, [], computed_at=NOW)


def _analysis(**changes: Any) -> Analysis:
    values: dict[str, Any] = {"summary": "Kurz.", "urgency": "next_window"}
    return Analysis(**{**values, **changes})


def _mail(analysis: Analysis | None, **changes: Any) -> MailInfo:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "subject": "Geheimer Betreff",
        "sender": "Absender Eins <absender@example.invalid>",
        "folder": "INBOX",
        "received_at": NOW - timedelta(hours=3),
        "analysis": analysis,
    }
    return MailInfo(**{**values, **changes, "analysis": analysis})


# --- Sorting and selection ----------------------------------------------------------------------


def test_order_is_urgency_then_relevance_then_time_with_the_briefing_on_top() -> None:
    briefing = _card("briefing", priority=3, relevance=1.0, hours=9)
    urgent = _card("mail", priority=3, relevance=0.2)
    relevant = _card("news", priority=2, relevance=0.9)
    plain_new = _card("news", priority=2, relevance=0.4, hours=1)
    plain_old = _card("news", priority=2, relevance=0.4, hours=5)
    cards = [plain_old, relevant, urgent, plain_new, briefing]
    result = select_cards(cards, {})
    assert [c.id for c in result] == [
        briefing.id,
        urgent.id,
        relevant.id,
        plain_new.id,
        plain_old.id,
    ]


def test_opened_cards_sink_seen_ones_stay_new_and_dismissed_ones_disappear() -> None:
    first, second, third, fourth = (_card("news", priority=p) for p in (3, 2, 2, 1))
    states = {
        first.id: {"seen"},
        third.id: {"dismissed"},
        fourth.id: {"opened"},
        second.id: {"seen", "opened"},
    }
    result = select_cards([first, second, third, fourth], states)
    assert [c.id for c in result] == [first.id, second.id, fourth.id]
    assert [c.read for c in result] == [False, True, True]


def test_a_card_that_arrives_read_stays_read_and_duplicates_are_dropped() -> None:
    card = _card("insight", read=True)
    result = select_cards([card, card], {})
    assert len(result) == 1 and result[0].read


def test_caps_limit_every_kind() -> None:
    news = [_card("news", hours=i + 1) for i in range(CAPS["news"] + 4)]
    mails = [_card("mail", hours=i + 1) for i in range(3)]
    result = select_cards([*news, *mails], {})
    assert [c.kind for c in result].count("news") == CAPS["news"]
    assert [c.kind for c in result].count("mail") == 3
    # The newest articles stay.
    kept = {c.id for c in result if c.kind == "news"}
    assert kept == {c.id for c in news[: CAPS["news"]]}


# --- Cards from the sources -----------------------------------------------------------------


def test_mail_card_shows_sender_and_summary_but_not_the_subject() -> None:
    analysis = _analysis(action_required=True, summary="Bitte Formular ausfüllen.")
    card = mail_card(_mail(analysis), Profile(), today=TODAY)
    assert card is not None
    assert card.title == "Absender Eins"
    assert "Bitte Formular ausfüllen." in card.text
    assert "Geheimer Betreff" not in card.model_dump_json()
    assert card.priority == 2 and card.target.type == "mail" and card.reason


def test_mail_card_urgent_by_analysis_or_by_a_near_deadline() -> None:
    urgent = mail_card(_mail(_analysis(urgency="now")), Profile(), today=TODAY)
    assert urgent is not None and urgent.priority == 3
    near = _analysis(action_required=True, deadline=TODAY + timedelta(days=1))
    near_card = mail_card(_mail(near), Profile(), today=TODAY)
    assert (
        near_card is not None and near_card.priority == 3 and "Frist 05.03.2030" in near_card.text
    )
    far = _analysis(action_required=True, deadline=TODAY + timedelta(days=5))
    far_card = mail_card(_mail(far), Profile(), today=TODAY)
    assert far_card is not None and far_card.priority == 2


@pytest.mark.parametrize(
    "analysis",
    [
        None,
        _analysis(),
        _analysis(action_required=True, promotional=True),
        _analysis(action_required=False),
    ],
)
def test_mails_without_action_and_promotion_give_no_card(analysis: Analysis | None) -> None:
    assert mail_card(_mail(analysis), Profile(), today=TODAY) is None


def _article(title: str = "Testmeldung") -> NewsArticle:
    return NewsArticle(
        user_id=1,
        id=uuid.uuid4(),
        title=title,
        source_name="Testquelle",
        link="https://news.example.invalid/a",
        published_at=NOW - timedelta(hours=2),
    )


def test_news_card_needs_a_match_a_reason_and_no_urgency() -> None:
    profile = _profile("klima")
    card = news_card(_article(), _analysis(topics=["klima"]), profile)
    assert card is not None
    assert card.kind == "news" and card.target.type == "article"
    assert card.target.link == "https://news.example.invalid/a"
    assert "klima" in card.reason
    # No match, no analysis, urgent (worth a notification): no card.
    assert news_card(_article(), _analysis(topics=["sport"]), profile) is None
    assert news_card(_article(), None, profile) is None
    assert news_card(_article(), _analysis(topics=["klima"], urgency="now"), profile) is None


def test_insight_card_carries_severity_and_reads_the_status() -> None:
    row = Insight(
        user_id=1,
        id=uuid.uuid4(),
        kind="sensor_missing",
        metric="steps",
        origin="test",
        period_start=TODAY,
        period_end=TODAY,
        severity=3,
        content=b"",
        status="seen",
        created_at=NOW,
    )
    card = insight_card(row, "Seit zwei Tagen keine Werte.")
    assert card.priority == 3 and card.read and card.kind == "insight"
    assert card.reason and card.target.type == "insight"


def test_briefing_text_prefers_the_overview_and_never_names_health() -> None:
    assert briefing_text("Heute ist viel los.", [("Heute", 2)]) == "Heute ist viel los."
    assert briefing_text(None, [("Heute", 2), ("Wichtige Mails", 0), ("Nachrichten", 1)]) == (
        "Heute: 2, Nachrichten: 1"
    )
    assert briefing_text(None, []) == "Dein Briefing ist fertig."
    card = briefing_card(uuid.uuid4(), "Text", NOW)
    assert card.priority == 3 and card.target.type == "briefing"


# --- Schemas (also rejected input) -------------------------------------------------------------


def test_card_schema_is_strict() -> None:
    card = _card("news")
    data = card.model_dump()
    assert "relevance" not in data
    with pytest.raises(ValidationError):
        FeedCard(**{**card.model_dump(), "extra_field": 1})
    for bad in ("news:nicht-eine-uuid", "other:" + str(uuid.uuid4()), "x" * 101):
        with pytest.raises(ValidationError):
            _card("news", item_id=bad)
    with pytest.raises(ValidationError):
        _card("news", priority=4)
    with pytest.raises(ValidationError):
        CardTarget(type="article", id="1", link="javascript:alert(1)")


def _event(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "card_id": f"news:{uuid.uuid4()}",
        "event": "seen",
        "event_date": datetime.now(UTC).isoformat(),
    }
    return {**values, **changes}


def test_event_schema_accepts_the_five_events() -> None:
    for event in ("seen", "opened", "dismissed", "useful", "not_useful"):
        assert FeedEvent.model_validate(_event(event=event)).event == event


@pytest.mark.parametrize(
    "changes",
    [
        {"event": "loved"},
        {"card_id": "news:abc"},
        {"card_id": "article:" + str(uuid.uuid4())},
        {"card_id": ("news:" + str(uuid.uuid4())).upper()},
        {"id": "kein-uuid"},
        {"event_date": "2030-03-04T12:00:00"},
        {"event_date": (datetime.now(UTC) + timedelta(days=5)).isoformat()},
        {"event_date": (datetime.now(UTC) - timedelta(days=400)).isoformat()},
        {"unknown": 1},
    ],
)
def test_event_schema_rejects_bad_input(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FeedEvent.model_validate(_event(**changes))


def test_event_batch_needs_one_and_at_most_500_entries() -> None:
    with pytest.raises(ValidationError):
        FeedEventUpload.model_validate({"entries": []})
    with pytest.raises(ValidationError):
        FeedEventUpload.model_validate({"entries": [_event() for _ in range(501)]})


def test_cursor_rules() -> None:
    assert cursor_valid(NOW - timedelta(days=2), NOW)
    assert not cursor_valid(datetime(2030, 3, 4, 12, 0), NOW)  # no time zone
    assert not cursor_valid(NOW + timedelta(hours=1), NOW)
    assert not cursor_valid(NOW - timedelta(days=31), NOW)


def test_windows_page_back_in_time() -> None:
    first = feed.window_for(None, NOW)
    assert first.upper is None and first.lower == NOW - feed.WINDOW
    second = feed.window_for(first.lower, NOW)
    assert second.upper == first.lower and second.lower == first.lower - feed.WINDOW
    assert second.contains(second.lower) and not second.contains(second.upper)


def test_ratings_ride_on_the_cards_and_unrated_stay_empty() -> None:
    rated, plain = _card("news"), _card("news")
    result = select_cards([rated, plain], {}, ratings={rated.id: "not_useful", "other": "useful"})
    by_id = {c.id: c for c in result}
    assert by_id[rated.id].feedback == "not_useful"
    assert by_id[plain.id].feedback is None
    with pytest.raises(ValidationError):
        _card("news", feedback="great")


def test_mail_detail_names_the_missing_classification() -> None:
    from server.ingest.mail import MailRecord

    record = MailRecord(
        account_key="konto1",
        folder="INBOX",
        uid_validity=1,
        uid=1,
        sender="Absender Eins <absender@example.invalid>",
        subject="Testbetreff",
        text="Text",
        fetched_at=NOW,
    )
    tz = ZoneInfo("Europe/Berlin")
    empty = {f.label: f.value for f in feed_detail.mail_fields(record, NOW, None, tz)}
    assert empty["Einordnung"] == "Keine KI-Einordnung vorhanden"
    assert empty["Absender"] == "Absender Eins (absender@example.invalid)"
    assert "Handlung nötig" not in empty
    blank = feed_detail.mail_fields(record, NOW, _analysis(summary=""), tz)
    assert "Einordnung" in {f.label for f in blank}
    full = {
        f.label: f.value
        for f in feed_detail.mail_fields(
            record,
            NOW,
            _analysis(action_required=True, deadline=date(2030, 3, 9), topics=["klima"]),
            tz,
        )
    }
    assert full["Handlung nötig"] == "Ja" and full["Frist"] == "09.03.2030"
    assert full["Themen"] == "klima" and "Einordnung" not in full


def test_detail_body_is_cut_and_schema_is_strict() -> None:
    assert feed_detail._body("   \n ") is None
    long = feed_detail._body("a" * 5000)
    assert long is not None and len(long) == feed_detail.BODY_LIMIT and long.endswith("...")
    base: dict[str, Any] = {
        "id": f"mail:{uuid.uuid4()}",
        "kind": "mail",
        "title": "T",
        "at": NOW,
        "fields": [{"label": "A", "value": "B"}],
        "read": False,
    }
    assert feed_detail.CardDetail(**base).feedback is None
    for bad in (
        {"extra": 1},
        {"fields": [{"label": "A", "value": "B", "x": 1}]},
        {"fields": [{"label": "", "value": "B"}]},
        {"id": "mail:kaputt"},
        {"body": "x" * 3001},
    ):
        with pytest.raises(ValidationError):
            feed_detail.CardDetail(**{**base, **bad})


# --- With a database ---------------------------------------------------------------------


def _get(env_: Env, device: int, query: str = "") -> Any:
    path = "/v1/feed" + query
    return env_.client.get(path, headers=env_.signed(device, method="GET", path=path))


def _own_day(env_: Env, tmp_path: Path) -> Day:
    rig = Rig(env_, tmp_path)
    rig.encryptor = env_.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined]
    return Day(rig)


@db
def test_feed_needs_a_signature_and_is_empty_at_first(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/feed").status_code == 401
    assert env.client.post("/v1/feed/events", json={"entries": [_event()]}).status_code == 401
    device = env.register()
    body = _get(env, device).json()
    assert body["cards"] == [] and body["unavailable"] == []
    assert body["next_cursor"] is not None


@db
def test_feed_collects_all_kinds_sorted_and_without_the_mail_subject(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    day = _own_day(env, tmp_path)
    day.mail(action_required=True)
    day.article(["klima"])
    day.pin("klima")
    day.insight("Ruhepuls seit drei Tagen erhöht.", severity=2)
    day.compose()
    device = env.register()
    response = _get(env, device)
    assert response.status_code == 200, response.text
    cards = response.json()["cards"]
    assert [c["kind"] for c in cards][0] == "briefing"
    assert {c["kind"] for c in cards} == {"briefing", "insight", "mail", "news"}
    by_kind = {c["kind"]: c for c in cards}
    assert by_kind["insight"]["text"] == "Ruhepuls seit drei Tagen erhöht."
    assert by_kind["news"]["target"]["link"].startswith("https://")
    assert by_kind["mail"]["title"] == "Absender Eins"
    assert all(c["reason"] and c["read"] is False for c in cards)
    assert set(by_kind["mail"]) == {
        "id", "kind", "title", "text", "at", "priority", "reason", "target", "read", "feedback",
        "related",
    }  # fmt: skip


@db
def test_a_failing_source_drops_only_its_cards(
    env: Env,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = _own_day(env, tmp_path)
    day.mail(action_required=True)
    day.insight("Ruhepuls erhöht.")
    day.compose()

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("source down")

    monkeypatch.setattr(feed, "_recent_mails", broken)
    device = env.register()
    body = _get(env, device).json()
    assert body["unavailable"] == ["mail"]
    assert {c["kind"] for c in body["cards"]} == {"briefing", "insight"}


@db
def test_events_hide_sink_and_teach_the_profile(env: Env, tmp_path: Path) -> None:  # noqa: F811
    day = _own_day(env, tmp_path)
    keep = day.article(["klima"])
    gone = day.article(["klima"])
    seen = day.mail(action_required=True)
    day.pin("klima")
    device = env.register()
    cards = {c["id"]: c for c in _get(env, device).json()["cards"]}
    assert {f"news:{keep}", f"news:{gone}", f"mail:{seen}"} <= set(cards)

    events = [
        _event(card_id=f"news:{gone}", event="dismissed"),
        _event(card_id=f"mail:{seen}", event="opened"),
        _event(card_id=f"news:{keep}", event="useful"),
    ]
    sent = post(env, device, "/v1/feed/events", {"entries": events})
    assert sent.status_code == 200, sent.text
    assert sent.json()["accepted_ids"] == [e["id"] for e in events]
    # The background run may be a stub in tests: process the queue for sure.
    from server.processing.handlers import process_pending

    asyncio.run(process_pending(day.rig.factory, day.rig.encryptor, user_id=1))

    after = _get(env, device).json()["cards"]
    ids = [c["id"] for c in after]
    assert f"news:{gone}" not in ids
    by_id = {c["id"]: c for c in after}
    assert by_id[f"mail:{seen}"]["read"] is True
    assert by_id[f"news:{keep}"]["read"] is False
    # Unread cards stay in front of the read one.
    assert ids.index(f"mail:{seen}") > ids.index(f"news:{keep}")
    # Feedback for the profile, and the dismissed article is a news event as well.
    assert env.sql("SELECT reaction FROM feedback WHERE reaction = 'useful'") == [("useful",)]
    assert env.sql("SELECT event FROM news_events") == [("dismissed",)]

    # The same events again change nothing.
    assert post(env, device, "/v1/feed/events", {"entries": events}).status_code == 200
    asyncio.run(process_pending(day.rig.factory, day.rig.encryptor, user_id=1))
    assert env.sql("SELECT count(*) FROM feedback") == [(3,)]
    assert env.sql("SELECT count(*) FROM news_events") == [(1,)]


@db
def test_invalid_events_and_cursors_are_rejected_and_store_nothing(env: Env) -> None:  # noqa: F811
    device = env.register()
    for bad in (_event(event="loved"), _event(card_id="news:abc"), {**_event(), "x": 1}):
        assert post(env, device, "/v1/feed/events", {"entries": [bad]}).status_code == 422
    assert post(env, device, "/v1/feed/events", {"entries": []}).status_code == 422
    assert post(env, device, "/v1/feed/events", {"entries": [_event()], "x": 1}).status_code == 422
    assert env.sql("SELECT count(*) FROM raw_items") == [(0,)]
    for query in ("?cursor=gestern", "?cursor=2030-03-04T12:00:00", "?cursor=2001-01-01T00:00:00Z"):
        assert _get(env, device, query).status_code == 422
    assert _get(env, device, "?x=1").status_code == 200


@db
def test_older_page_reaches_back_and_ends(env: Env) -> None:  # noqa: F811
    device = env.register()
    first = _get(env, device).json()
    cursor = first["next_cursor"].replace("+00:00", "Z")
    second = _get(env, device, f"?cursor={cursor}")
    assert second.status_code == 200, second.text
    assert second.json()["next_cursor"] is not None
    # Fifteen windows of two days reach the end of the history.
    body = second.json()
    for _ in range(20):
        if body["next_cursor"] is None:
            break
        body = _get(env, device, f"?cursor={body['next_cursor'].replace('+00:00', 'Z')}").json()
    assert body["next_cursor"] is None


@db
def test_other_users_data_never_shows_up(env: Env, tmp_path: Path) -> None:  # noqa: F811
    day = _own_day(env, tmp_path)
    day.insight("Nur für Nutzer A.")
    day.article(["klima"])
    day.pin("klima")
    day.compose()
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    # Move A's data to B in one transaction. The composite foreign keys (user_id, ...)
    # would reject moving one table at a time, so their triggers are off for this
    # transaction only (the throwaway test database user is a superuser).
    env.sql(
        "DO $$ BEGIN "
        "SET LOCAL session_replication_role = replica; "
        "UPDATE insights SET user_id = 2; "
        "UPDATE briefings SET user_id = 2; "
        "UPDATE news_articles SET user_id = 2; "
        "UPDATE item_analyses SET user_id = 2; "
        "END $$"
    )
    device = env.register()  # belongs to user 1
    body = _get(env, device).json()
    assert body["cards"] == [] and body["unavailable"] == []


@db
def test_timetable_changes_and_moved_appointments_are_today_cards(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    from server.tests import test_untis

    rig = test_untis.Rig(env, tmp_path)
    rig.fake.timetable = [test_untis._lesson(1), test_untis._lesson(2, start=900, end=945)]
    rig.run()
    rig.fake.timetable = [
        test_untis._lesson(1, code="cancelled"),
        test_untis._lesson(2, start=900, end=945),
    ]
    rig.run()
    settings = Settings(postgres_password="unused-test-value", _env_file=None)

    async def build() -> feed.Page:
        async with rig.factory() as session:
            return await feed.build_feed(
                session, rig.encryptor, settings, user_id=1, now=rig.at + timedelta(minutes=5)
            )

    page = asyncio.run(build())
    assert page.unavailable == []
    (card,) = page.cards
    assert card.kind == "today" and card.id.startswith("lesson:")
    assert card.priority == 3 and "entfällt" in card.text
    assert card.reason and card.target.type == "lesson"


def _detail(env_: Env, device: int, card_id: str) -> Any:
    path = f"/v1/feed/cards/{card_id}"
    return env_.client.get(path, headers=env_.signed(device, method="GET", path=path))


@db
def test_rating_survives_a_reload_and_can_change_back_and_forth(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    from server.processing.handlers import process_pending

    day = _own_day(env, tmp_path)
    article = day.article(["klima"])
    day.pin("klima")
    device = env.register()
    card_id = f"news:{article}"

    def rate(event: str, minutes: int) -> None:
        when = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
        sent = post(
            env,
            device,
            "/v1/feed/events",
            {"entries": [_event(card_id=card_id, event=event, event_date=when)]},
        )
        assert sent.status_code == 200, sent.text
        asyncio.run(process_pending(day.rig.factory, day.rig.encryptor, user_id=1))

    def current() -> Any:
        cards = {c["id"]: c for c in _get(env, device).json()["cards"]}
        return cards[card_id]["feedback"]

    assert current() is None
    rate("useful", 30)
    assert current() == "useful"
    rate("not_useful", 20)
    assert current() == "not_useful"
    rate("useful", 10)  # back again: the newer time of the same reaction counts
    assert current() == "useful"
    assert _detail(env, device, card_id).json()["feedback"] == "useful"


@db
def test_details_of_every_kind_and_the_limits_of_the_endpoint(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    day = _own_day(env, tmp_path)
    mail = day.mail(action_required=True)
    article = day.article(["klima"])
    day.insight("Ruhepuls seit drei Tagen erhöht.")
    day.pin("klima")
    day.compose()
    device = env.register()
    cards = {c["kind"]: c for c in _get(env, device).json()["cards"]}

    found = _detail(env, device, f"mail:{mail}")
    assert found.status_code == 200, found.text
    body = found.json()
    fields = {f["label"]: f["value"] for f in body["fields"]}
    assert fields["Absender"] == "Absender Eins (absender@example.invalid)"
    assert fields["Betreff"].startswith("Testbetreff")
    assert fields["Handlung nötig"] == "Ja"
    assert body["body"].startswith("Testtext") and body["title"].startswith("Testbetreff")

    found = _detail(env, device, f"news:{article}").json()
    assert found["link"].startswith("https://") and found["kind"] == "news"

    found = _detail(env, device, cards["insight"]["id"]).json()
    assert found["body"] == "Ruhepuls seit drei Tagen erhöht."

    found = _detail(env, device, cards["briefing"]["id"]).json()
    assert found["kind"] == "briefing" and found["fields"] == []

    # Opening makes the detail read.
    sent = post(
        env,
        device,
        "/v1/feed/events",
        {"entries": [_event(card_id=f"mail:{mail}", event="opened")]},
    )
    assert sent.status_code == 200
    from server.processing.handlers import process_pending

    asyncio.run(process_pending(day.rig.factory, day.rig.encryptor, user_id=1))
    assert _detail(env, device, f"mail:{mail}").json()["read"] is True

    # Unknown, malformed and unsigned requests.
    assert _detail(env, device, f"mail:{uuid.uuid4()}").status_code == 404
    assert _detail(env, device, f"lesson:{uuid.uuid4()}").status_code == 404
    assert _detail(env, device, f"event:{uuid.uuid4()}").status_code == 404
    assert _detail(env, device, "mail:kaputt").status_code == 422
    assert _detail(env, device, f"secret:{uuid.uuid4()}").status_code == 422
    assert env.client.get(f"/v1/feed/cards/mail:{mail}").status_code == 401


@db
def test_details_of_other_users_are_not_found(env: Env, tmp_path: Path) -> None:  # noqa: F811
    day = _own_day(env, tmp_path)
    mail = day.mail(action_required=True)
    article = day.article(["klima"])
    day.insight("Nur für Nutzer A.")
    device = env.register()  # belongs to user 1
    cards = {c["kind"]: c for c in _get(env, device).json()["cards"]}
    insight_id = cards["insight"]["id"]
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    env.sql(
        "DO $$ BEGIN "
        "SET LOCAL session_replication_role = replica; "
        "UPDATE mail_messages SET user_id = 2; "
        "UPDATE raw_items SET user_id = 2; "
        "UPDATE insights SET user_id = 2; "
        "UPDATE news_articles SET user_id = 2; "
        "UPDATE item_analyses SET user_id = 2; "
        "END $$"
    )
    for card_id in (f"mail:{mail}", f"news:{article}", insight_id):
        assert _detail(env, device, card_id).status_code == 404
