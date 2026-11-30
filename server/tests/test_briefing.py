"""Tests for the morning briefing (server/processing/briefing.py, server/api/briefings.py).

All content is artificial. The model is replaced by a fake runner. Database tests need
``VANTA_TEST_DATABASE_URL`` (see test_uploads.py) and DROP the public schema: use an empty
throwaway database only.
"""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from server.api.uploads import get_upload_encryptor
from server.config import Settings
from server.db.models import Briefing, Insight
from server.processing import briefing, interests
from server.processing.briefing import (
    BriefingItem,
    BriefingSection,
    MailInfo,
    NewsCandidate,
    StoredContent,
    deadline_items,
    lesson_part,
    mail_part,
    news_part,
    news_reason,
    overview_input,
    window_times,
)
from server.processing.classify import Analysis
from server.processing.interests import Profile, ProfileTopic, StoredProfile, build_profile
from server.processing.untis import LessonItem
from server.tests.test_classify import Model, Rig, _answer_for
from server.tests.test_device_auth import Env
from server.tests.test_interests import SummaryModel, _summary_answer
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2030, 3, 4, 5, 0, tzinfo=UTC)  # 06:00 local (UTC+1)
TODAY = date(2030, 3, 4)
SENT = ("sent", "gesendet")


def _settings(**changes: Any) -> Settings:
    return Settings(postgres_password="unused-test-value", _env_file=None, **changes)


# --- Pure parts ----------------------------------------------------------------------------


def _lesson(status: str, hour: int, subject: str = "Mathe", **extra: Any) -> LessonItem:
    start = datetime(2030, 3, 4, hour, 0, tzinfo=TZ)
    return LessonItem(
        id=uuid.uuid4(),
        day=TODAY,
        start=start,
        end=start + timedelta(minutes=45),
        status=status,
        subject=[subject],
        teachers=extra.get("teachers", []),
        rooms=extra.get("rooms", []),
        classes=[],
        text=extra.get("text"),
    )


def test_lessons_give_a_summary_and_only_changes_as_items() -> None:
    lessons = [
        _lesson("normal", 8),
        _lesson("cancelled", 9, "Kunst"),
        _lesson("substitution", 10, "Physik", rooms=["R12"], teachers=["Herr Test"]),
    ]
    summary, items = lesson_part(lessons, TZ)
    assert summary == "Unterricht von 08:00 bis 10:45, 2 Stunden"
    assert [(i.text, i.flag) for i in items] == [
        ("Kunst: entfällt", "canceled"),
        ("Physik: geändert", "changed"),
    ]
    assert items[1].detail == "Raum R12; bei Herr Test"
    assert all(i.id.startswith("lesson:") for i in items)


def test_a_day_without_lessons_gives_nothing_and_all_cancelled_is_said() -> None:
    assert lesson_part([], TZ) == (None, [])
    summary, items = lesson_part([_lesson("cancelled", 8)], TZ)
    assert summary == "Der ganze Unterricht entfällt" and len(items) == 1


def _mail(
    subject: str,
    analysis: Analysis | None,
    *,
    hours_ago: float = 5,
    folder: str = "INBOX",
    sender: str | None = "Absender Eins <absender@example.invalid>",
) -> MailInfo:
    return MailInfo(
        id=uuid.uuid4(),
        subject=subject,
        sender=sender,
        folder=folder,
        received_at=NOW - timedelta(hours=hours_ago),
        analysis=analysis,
    )


def _analysis(**changes: Any) -> Analysis:
    values: dict[str, Any] = {"summary": "Kurz.", "urgency": "next_window"}
    return Analysis(**{**values, **changes})


def test_deadlines_are_listed_by_date_and_marked_when_close() -> None:
    mails = [
        _mail("Später", _analysis(deadline=TODAY + timedelta(days=5))),
        _mail("Heute fällig", _analysis(deadline=TODAY)),
        _mail("Zu weit", _analysis(deadline=TODAY + timedelta(days=30))),
        _mail("Vorbei", _analysis(deadline=TODAY - timedelta(days=1))),
        _mail("Werbung", _analysis(deadline=TODAY, promotional=True)),
        _mail("Gesendet", _analysis(deadline=TODAY), folder="Gesendet"),
        _mail("Ohne Analyse", None),
    ]
    items = deadline_items(mails, today=TODAY, days=7, sent_words=SENT)
    assert [i.text for i in items] == ["Heute fällig", "Später"]
    assert items[0].flag == "urgent" and items[1].flag == "normal"
    assert items[0].detail == "Frist 04.03.2030 (heute)"
    assert items[1].detail == "Frist 09.03.2030 (in 5 Tagen)"


def test_mails_show_action_and_urgent_ones_and_count_the_rest() -> None:
    mails = [
        _mail("Bitte antworten", _analysis(action_required=True), hours_ago=3),
        _mail("Dringend", _analysis(urgency="now"), hours_ago=10),
        _mail("Nur lesen", _analysis(action_required=False)),
        _mail("Noch nicht eingeordnet", None),
        _mail("Newsletter", _analysis(promotional=True)),
        _mail("Alt", _analysis(action_required=True), hours_ago=24 * 5),
        _mail("Selbst geschrieben", _analysis(action_required=True), folder="Sent"),
    ]
    section = mail_part(mails, now=NOW, new_days=3, count=8, sent_words=SENT)
    assert section is not None
    # Urgent first, then by time. Advertising, old and sent mails do not count at all.
    assert [i.text for i in section.items] == ["Dringend", "Bitte antworten"]
    assert section.items[0].flag == "urgent"
    assert section.items[0].detail == "Absender Eins: Kurz."
    assert section.summary == "Außerdem 2 weitere neue Mails ohne Handlung"


def test_mail_part_limit_and_empty() -> None:
    mails = [_mail(f"Mail {n}", _analysis(action_required=True), hours_ago=n) for n in range(1, 6)]
    section = mail_part(mails, now=NOW, new_days=3, count=2, sent_words=SENT)
    assert section is not None and len(section.items) == 2
    assert section.summary == "Außerdem 3 weitere neue Mails ohne Handlung"
    assert mail_part([], now=NOW, new_days=3, count=8, sent_words=SENT) is None
    only_rest = mail_part(
        [_mail("Eine", _analysis())], now=NOW, new_days=3, count=8, sent_words=SENT
    )
    assert only_rest is not None and only_rest.items == []
    assert only_rest.summary == "Außerdem eine weitere neue Mail ohne Handlung"


def _profile(*, pinned: tuple[str, ...] = (), muted: tuple[str, ...] = ()) -> Profile:
    stored = StoredProfile(
        half_life_days=30,
        topics=[ProfileTopic(topic="klima", weight=3.0), ProfileTopic(topic="sport", weight=0.5)],
    )
    choices = [(uuid.uuid4(), t, "pinned") for t in pinned]
    choices += [(uuid.uuid4(), t, "muted") for t in muted]
    return build_profile(stored, choices)


def _article(title: str, analysis: Analysis | None, hours_ago: float = 3) -> NewsCandidate:
    return NewsCandidate(
        id=uuid.uuid4(),
        title=title,
        source="Testquelle",
        link="https://news.example.invalid/a",
        published_at=NOW - timedelta(hours=hours_ago),
        analysis=analysis,
    )


def test_news_reason_names_the_strongest_topic() -> None:
    profile = _profile()
    assert (
        news_reason(profile, _analysis(topics=["sport", "klima"]))
        == "Passt zu deinem Interesse: klima"
    )
    assert news_reason(_profile(pinned=("reisen",)), _analysis(topics=["reisen"])) == (
        "Von dir festgelegtes Thema: reisen"
    )
    assert news_reason(profile, _analysis(topics=["börse"])) is None
    assert news_reason(profile, _analysis(topics=["börse"], urgency="now")) == "Wichtige Meldung"


def test_news_are_ranked_by_relevance_and_need_a_reason() -> None:
    profile = _profile(muted=("sport",))
    articles = [
        _article("Klima", _analysis(topics=["klima"])),
        _article("Sport", _analysis(topics=["sport"])),  # muted: no relevance
        _article("Börse", _analysis(topics=["börse"])),  # unknown topic
        _article("Ohne Einordnung", None),
        _article("Klima eilig", _analysis(topics=["klima"], urgency="now")),
    ]
    section = news_part(articles, profile, count=5)
    assert section is not None
    assert [i.text for i in section.items] == ["Klima eilig", "Klima"]
    assert all(i.reason and i.link for i in section.items)
    one = news_part(articles, profile, count=1)
    assert one is not None and len(one.items) == 1
    assert news_part([], profile, count=5) is None


def test_item_schema_rejects_extras_and_foreign_links() -> None:
    with pytest.raises(ValidationError):
        BriefingItem(id="x", text="t", extra="nein")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        BriefingItem(id="x", text="t", link="javascript:alert(1)")
    with pytest.raises(ValidationError):
        BriefingItem(id="x", text="t", flag="loud")
    with pytest.raises(ValidationError):
        BriefingItem(id="x" * 101, text="t")
    with pytest.raises(ValidationError):
        StoredContent.model_validate({"overview": None, "sections": [], "health": []})


def _section(key: str, text: str) -> BriefingSection:
    return BriefingSection(
        key=key,
        title=briefing.TITLES[key],
        items=[BriefingItem(id=f"{key}:1", text=text)],
    )


def test_the_model_input_refuses_the_health_part() -> None:
    sections = [_section("today", "Zahnarzt"), _section("news", "Meldung")]
    text = overview_input(sections, TZ)
    assert "Zahnarzt" in text and "Meldung" in text
    with pytest.raises(ValueError):
        overview_input([*sections, _section("health", "Ruhepuls erhöht")], TZ)


def test_the_model_input_stays_within_the_limit() -> None:
    items = [BriefingItem(id=f"mail:{n}", text="x" * 300, detail="y" * 300) for n in range(30)]
    sections = [
        BriefingSection(key="today", title="Heute", items=items),
        BriefingSection(key="mails", title="Wichtige Mails", items=items),
        BriefingSection(key="news", title="Nachrichten", items=items),
    ]
    assert len(overview_input(sections, TZ)) < 20_000


def test_times_follow_the_settings() -> None:
    compose_at, check_at, window = window_times(TODAY, _settings())
    assert (compose_at.hour, compose_at.minute) == (6, 30)
    assert (check_at.hour, check_at.minute) == (6, 55)
    assert (window.hour, window.minute) == (7, 0)
    later = window_times(
        TODAY,
        _settings(
            vanta_briefing_window="06:00",
            vanta_briefing_compose_minutes=60,
            vanta_briefing_check_minutes=10,
        ),
    )
    assert [t.strftime("%H:%M") for t in later] == ["05:00", "05:50", "06:00"]


def test_settings_reject_a_check_that_is_not_before_the_compose_time() -> None:
    with pytest.raises(ValidationError):
        _settings(vanta_briefing_compose_minutes=10, vanta_briefing_check_minutes=10)
    with pytest.raises(ValidationError):
        _settings(vanta_briefing_window="morgens")


def test_briefing_id_is_stable_per_user_and_day() -> None:
    assert briefing.briefing_id(1, TODAY) == briefing.briefing_id(1, TODAY)
    assert briefing.briefing_id(1, TODAY) != briefing.briefing_id(2, TODAY)
    assert briefing.briefing_id(1, TODAY) != briefing.briefing_id(1, TODAY + timedelta(days=1))


# --- With database -------------------------------------------------------------------------


class Day:
    """Rig plus helpers for one briefing day. Rows get real times, so ``now`` is real."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.now = datetime.now(UTC).replace(microsecond=0)

    def mail(self, **analysis: Any) -> str:
        from server.tests.test_mail import make_mail

        mail_id = self.rig.add_mail(make_mail(self.rig.n + 1, sent=self.now - timedelta(hours=2)))
        model = Model(lambda items: _answer_for(items, topics=["klima"], **analysis))
        self.rig.full(model, self.now)
        return mail_id

    def article(self, topics: list[str]) -> str:
        article_id = self.rig.add_article()
        model = Model(lambda items: _answer_for(items, topics=topics))
        self.rig.full(model, self.now)
        self.rig.env.sql(
            f"UPDATE news_articles SET published_at = now() WHERE id = '{article_id}'"  # noqa: S608
        )
        return article_id

    def pin(self, topic: str) -> None:
        """The profile knows the topic (the nightly run is not needed for this)."""

        async def go() -> None:
            async with self.rig.factory() as session:
                await interests.set_choice(
                    session, self.rig.encryptor, user_id=1, topic=topic, state="pinned"
                )
                await session.commit()

        asyncio.run(go())

    def insight(self, text: str, severity: int = 2) -> None:
        async def go() -> None:
            async with self.rig.factory() as session:
                session.add(
                    Insight(
                        user_id=1,
                        id=uuid.uuid4(),
                        kind="spike",
                        metric="resting_heart_rate",
                        origin="test",
                        period_start=self.now.date(),
                        period_end=self.now.date(),
                        severity=severity,
                        content=self.rig.encryptor.encrypt(
                            1, 3, json.dumps({"text": text}).encode()
                        ),
                    )
                )
                await session.commit()

        asyncio.run(go())

    def compose(self, model: Any = None, *, refresh: bool = False) -> briefing.ComposeResult:
        result: briefing.ComposeResult = asyncio.run(
            briefing.compose(
                self.rig.factory,
                self.rig.encryptor,
                self.rig.settings,
                user_id=1,
                runner=model or SummaryModel(lambda: _summary_answer("Heute ist viel los.")),
                now=lambda: self.now,
                refresh=refresh,
            )
        )
        return result

    def latest(self) -> briefing.BriefingView | None:
        async def go() -> briefing.BriefingView | None:
            async with self.rig.factory() as session:
                return await briefing.load_latest(session, self.rig.encryptor, user_id=1)

        view: briefing.BriefingView | None = asyncio.run(go())
        return view

    def rows(self) -> list[Briefing]:
        async def go() -> list[Briefing]:
            async with self.rig.factory() as session:
                return list((await session.scalars(select(Briefing))).all())

        rows: list[Briefing] = asyncio.run(go())
        return rows


@pytest.fixture
def day(env: Env, tmp_path: Path) -> Day:  # noqa: F811
    return Day(Rig(env, tmp_path))


def _keys(view: briefing.BriefingView | None) -> list[str]:
    assert view is not None
    return [s.key for s in view.sections]


@db
def test_a_briefing_with_all_parts_and_the_overview(day: Day) -> None:
    day.mail(action_required=True)
    day.article(["klima"])
    day.pin("klima")
    day.insight("Ruhepuls seit drei Tagen erhöht.")
    result = day.compose()
    assert result.status == "created" and result.overview == "used"
    view = day.latest()
    assert view is not None
    assert _keys(view) == ["mails", "news", "health"]
    assert view.overview == "Heute ist viel los." and view.composed_with == "ai"
    news = view.sections[1].items[0]
    assert news.id.startswith("news:") and news.reason is not None
    assert view.sections[2].items[0].text == "Ruhepuls seit drei Tagen erhöht."


@db
def test_health_never_reaches_the_model_and_is_stored_apart(day: Day) -> None:
    day.mail(action_required=True)
    day.insight("Geheimer Gesundheitswert 4711.")
    model = SummaryModel(lambda: _summary_answer("Kurz."))
    day.compose(model)
    assert model.requests
    sent = " ".join(r.stdin for r in model.requests)
    assert "4711" not in sent and "Gesundheit" not in sent
    (row,) = day.rows()
    assert row.health is not None
    assert b"4711" not in row.content and b"4711" not in row.health
    # Level 3 key for the health part, level 2 for the rest.
    assert day.rig.encryptor.decrypt(1, 3, row.health, purpose=briefing.HEALTH_PURPOSE)
    assert day.rig.encryptor.decrypt(1, 2, row.content, purpose=briefing.PURPOSE)


@db
def test_composing_twice_changes_nothing_and_asks_the_model_once(day: Day) -> None:
    day.mail(action_required=True)
    model = SummaryModel(lambda: _summary_answer("Einmal."))
    assert day.compose(model).status == "created"
    before = day.rows()
    assert day.compose(model).status == "exists"
    after = day.rows()
    assert len(model.requests) == 1
    assert len(after) == 1 and after[0].content == before[0].content


@db
def test_without_the_model_the_briefing_is_a_list(day: Day) -> None:
    from server.processing.llm import CliResult

    day.mail(action_required=True)
    broken = SummaryModel(lambda: CliResult(returncode=1, stdout="", stderr="boom"))
    result = day.compose(broken)
    assert result.status == "created" and result.overview == "missing"
    view = day.latest()
    assert view is not None and view.overview is None and view.composed_with == "list"
    assert _keys(view) == ["mails"]


@db
def test_missing_sources_drop_their_parts(day: Day) -> None:
    day.article(["klima"])
    day.pin("klima")
    model = SummaryModel()
    day.compose(model)
    assert _keys(day.latest()) == ["news"]


@db
def test_an_empty_day_still_gives_a_briefing_without_a_model_call(day: Day) -> None:
    model = SummaryModel()
    result = day.compose(model)
    assert result.status == "created" and result.overview == "none"
    assert model.requests == []
    view = day.latest()
    assert view is not None and view.sections == [] and view.composed_with == "list"


@db
def test_the_check_leaves_an_unchanged_briefing_alone(day: Day) -> None:
    day.mail(action_required=True)
    model = SummaryModel()
    day.compose(model)
    (first,) = day.rows()
    result = day.compose(model, refresh=True)
    assert result.status == "unchanged"
    (second,) = day.rows()
    assert second.content == first.content and second.updated_at is None
    assert second.checked_at is not None
    assert len(model.requests) == 1


@db
def test_the_check_replaces_a_briefing_when_things_changed(day: Day) -> None:
    day.mail(action_required=True)
    model = SummaryModel(lambda: _summary_answer("Neu."))
    day.compose(model)
    day.insight("Neue Erkenntnis nach der Zusammenstellung.", severity=3)
    result = day.compose(model, refresh=True)
    assert result.status == "updated"
    view = day.latest()
    assert view is not None and _keys(view) == ["mails", "health"]
    assert view.updated_at is not None
    # The overview was asked for again, without the health text.
    assert len(model.requests) == 2
    assert "Neue Erkenntnis" not in model.requests[1].stdin
    assert len(day.rows()) == 1


@db
def test_a_changed_briefing_drops_the_stale_overview_without_the_model(day: Day) -> None:
    from server.processing.llm import CliResult

    day.mail(action_required=True)
    day.compose()
    day.mail(action_required=True)
    broken = SummaryModel(lambda: CliResult(returncode=1, stdout="", stderr="boom"))
    assert day.compose(broken, refresh=True).status == "updated"
    view = day.latest()
    assert view is not None and view.overview is None and view.composed_with == "list"


@db
def test_scheduling(day: Day) -> None:
    settings = day.rig.settings
    local = day.now.astimezone(ZoneInfo(settings.vanta_timezone)).date()
    compose_at, check_at, window = window_times(local, settings)

    async def due(moment: datetime) -> str | None:
        async with day.rig.factory() as session:
            return await briefing.due(session, settings, user_id=1, now=moment)

    assert asyncio.run(due(compose_at - timedelta(minutes=1))) is None
    assert asyncio.run(due(compose_at)) == "compose"
    # Compose at the compose time: no check before the check time, one after it.
    day.now = compose_at
    day.compose()
    assert asyncio.run(due(check_at - timedelta(minutes=1))) is None
    assert asyncio.run(due(check_at)) == "check"
    day.now = check_at
    day.compose(refresh=True)
    assert asyncio.run(due(check_at + timedelta(minutes=1))) is None
    assert asyncio.run(due(window + timedelta(minutes=30))) is None


# --- Endpoint and feedback -------------------------------------------------------------------


def _get(rig_env: Env, device: int) -> Any:
    path = "/v1/briefings/latest"
    return rig_env.client.get(path, headers=rig_env.signed(device, method="GET", path=path))


@db
def test_endpoint_needs_a_signature_and_is_empty_at_first(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/briefings/latest").status_code == 401
    device = env.register()
    response = _get(env, device)
    assert response.status_code == 200, response.text
    assert response.json() == {"briefing": None}


@db
def test_endpoint_delivers_own_briefing_only(env: Env, tmp_path: Path) -> None:  # noqa: F811
    encryptor = env.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined]
    rig = Rig(env, tmp_path)
    rig.encryptor = encryptor
    mine = Day(rig)
    mine.mail(action_required=True)
    mine.insight("Ruhepuls erhöht.")
    mine.compose()
    # A second user with their own, empty briefing.
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    asyncio.run(
        briefing.compose(
            rig.factory,
            encryptor,
            rig.settings,
            user_id=2,
            runner=SummaryModel(),
            now=lambda: mine.now,
        )
    )
    device = env.register()
    body = _get(env, device).json()["briefing"]
    assert body["composed_with"] == "ai" and body["overview"] == "Heute ist viel los."
    assert [s["key"] for s in body["sections"]] == ["mails", "health"]
    assert body["sections"][1]["items"][0]["text"] == "Ruhepuls erhöht."
    ids = env.sql("SELECT user_id FROM briefings ORDER BY user_id")
    assert ids == [(1,), (2,)]


@db
def test_feedback_per_item_is_accepted_and_unknown_events_are_not(env: Env) -> None:  # noqa: F811
    device = env.register()
    item_id = f"news:{uuid.uuid4()}"

    def entry(event: str) -> dict[str, Any]:
        return {
            "id": str(uuid.uuid4()),
            "notification_id": item_id,
            "event": event,
            "event_date": datetime.now(UTC).isoformat(),
        }

    for event in ("useful", "not_useful"):
        assert post(env, device, "/v1/feedback", {"entries": [entry(event)]}).status_code == 200
    assert post(env, device, "/v1/feedback", {"entries": [entry("loved")]}).status_code == 422
    rows = env.sql(f"SELECT reaction FROM feedback WHERE message_id = '{item_id}' ORDER BY 1")  # noqa: S608 - test value
    assert rows == [("not_useful",), ("useful",)]


@db
def test_preview_shows_tomorrow_without_storing(day: Day) -> None:
    day.mail(action_required=True)
    day.insight("Geheimer Gesundheitswert 4711.")
    model = SummaryModel(lambda: _summary_answer("Morgen wird ruhig."))
    tomorrow = briefing.local_day(day.now, day.rig.settings) + timedelta(days=1)
    result = asyncio.run(
        briefing.preview(
            day.rig.factory,
            day.rig.encryptor,
            day.rig.settings,
            user_id=1,
            day=tomorrow,
            runner=model,
        )
    )
    assert result.day == tomorrow
    assert result.at == briefing.window_times(tomorrow, day.rig.settings)[0].astimezone(UTC)
    assert result.overview == "Morgen wird ruhig."
    assert result.health is not None
    # Nothing stored, and health never reaches the model.
    assert day.rows() == []
    assert "4711" not in " ".join(r.stdin for r in model.requests)


@db
def test_preview_without_model(day: Day) -> None:
    day.mail(action_required=True)
    model = SummaryModel(lambda: _summary_answer("nie"))
    result = asyncio.run(
        briefing.preview(
            day.rig.factory,
            day.rig.encryptor,
            day.rig.settings,
            user_id=1,
            day=briefing.local_day(day.now, day.rig.settings),
            with_overview=False,
            runner=model,
        )
    )
    assert result.overview is None and model.requests == []
