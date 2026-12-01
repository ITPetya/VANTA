"""Tests for the morning briefing (server/processing/briefing.py, server/api/briefings.py).

All content is artificial. The model is replaced by a fake runner. Database tests need
``VANTA_TEST_DATABASE_URL`` (see test_uploads.py) and DROP the public schema: use an empty
throwaway database only.
"""

import asyncio
import json
import time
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
    Schedule,
    StoredContent,
    deadline_items,
    lesson_part,
    mail_part,
    merge_schedule,
    news_part,
    news_reason,
    overview_input,
    review_part,
    tomorrow_part,
    window_times,
)
from server.processing.calendar import CalendarItem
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

    def insight(self, text: str, severity: int = 2, metric: str = "resting_heart_rate") -> None:
        async def go() -> None:
            async with self.rig.factory() as session:
                session.add(
                    Insight(
                        user_id=1,
                        id=uuid.uuid4(),
                        kind="spike",
                        metric=metric,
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

    def compose(
        self, model: Any = None, *, refresh: bool = False, kind: str = "morning"
    ) -> briefing.ComposeResult:
        result: briefing.ComposeResult = asyncio.run(
            briefing.compose(
                self.rig.factory,
                self.rig.encryptor,
                self.rig.settings,
                user_id=1,
                runner=model or SummaryModel(lambda: _summary_answer("Heute ist viel los.")),
                now=lambda: self.now,
                refresh=refresh,
                kind=kind,  # type: ignore[arg-type]
            )
        )
        return result

    def latest(self, kind: str | None = None) -> briefing.BriefingView | None:
        async def go() -> briefing.BriefingView | None:
            async with self.rig.factory() as session:
                return await briefing.load_latest(
                    session,
                    self.rig.encryptor,
                    user_id=1,
                    kind=kind,  # type: ignore[arg-type]
                    settings=self.rig.settings,
                    now=self.now,
                )

        view: briefing.BriefingView | None = asyncio.run(go())
        return view

    def tick(self) -> None:
        """Time passes: the next step of the test sees everything stored so far as older."""
        self.now = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)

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


# --- Break and evening: pure parts -----------------------------------------------------------


def test_mails_since_a_moment_and_without_the_count_of_the_rest() -> None:
    mails = [
        _mail("Neu mit Handlung", _analysis(action_required=True), hours_ago=1),
        _mail("Neu ohne Handlung", _analysis(), hours_ago=1),
        _mail("Vor dem Morgenbriefing", _analysis(action_required=True), hours_ago=4),
    ]
    section = mail_part(
        mails,
        now=NOW,
        new_days=3,
        count=8,
        sent_words=SENT,
        since=NOW - timedelta(hours=2),
        rest_summary=False,
        title="Neue Mails",
    )
    assert section is not None and section.title == "Neue Mails"
    assert [i.text for i in section.items] == ["Neu mit Handlung"]
    assert section.summary is None
    only_rest = mail_part(
        mails[1:2],
        now=NOW,
        new_days=3,
        count=8,
        sent_words=SENT,
        since=NOW - timedelta(hours=2),
        rest_summary=False,
    )
    assert only_rest is None


def test_the_evening_review_lists_deadlines_and_open_mails_and_counts() -> None:
    start = NOW - timedelta(hours=6)
    mails = [
        _mail("Dringend", _analysis(urgency="now"), hours_ago=2),
        _mail("Bitte antworten", _analysis(action_required=True), hours_ago=1),
        _mail("Heute fällig", _analysis(deadline=TODAY, action_required=True), hours_ago=3),
        _mail("Nur lesen", _analysis(), hours_ago=1),
        _mail("Werbung", _analysis(promotional=True), hours_ago=1),
        _mail("Von gestern", _analysis(action_required=True), hours_ago=12),
        _mail("Selbst geschrieben", _analysis(action_required=True), folder="Sent"),
    ]
    section = review_part(mails, start=start, today=TODAY, count=6, sent_words=SENT)
    assert section is not None and section.key == "review"
    # Deadline first, no mail twice, urgent before the rest.
    assert [i.text for i in section.items] == ["Heute fällig", "Dringend", "Bitte antworten"]
    assert section.summary == "Heute 4 neue Mails, 3 davon mit Handlung"
    assert review_part([], start=start, today=TODAY, count=6, sent_words=SENT) is None
    assert len(review_part(mails, start=start, today=TODAY, count=2, sent_words=SENT).items) == 2  # type: ignore[union-attr]


def _event(title: str, hour: int | None, **extra: Any) -> CalendarItem:
    start = datetime(2030, 3, 5, hour or 0, 0, tzinfo=TZ)
    return CalendarItem(
        id=uuid.uuid4(),
        title=title,
        start=start,
        end=start + timedelta(hours=1),
        all_day=hour is None,
        location=extra.get("location"),
        notes=None,
        calendar="Test",
        attendee_count=0,
        status="confirmed",
        last_modified=None,
    )


def test_the_preview_of_tomorrow_names_first_appointment_lesson_and_cancellations() -> None:
    tomorrow = TODAY + timedelta(days=1)
    lessons = [
        LessonItem(
            id=uuid.uuid4(),
            day=tomorrow,
            start=datetime(2030, 3, 5, hour, 0, tzinfo=TZ),
            end=datetime(2030, 3, 5, hour, 45, tzinfo=TZ),
            status=status,
            subject=[subject],
            teachers=[],
            rooms=[],
            classes=[],
            text=None,
        )
        for hour, status, subject in ((8, "cancelled", "Kunst"), (9, "normal", "Mathe"))
    ]
    events = [
        _event("Später", 15),
        _event("Zahnarzt", 10, location="Praxis Test"),
        _event("Ferientag", None),
    ]
    mails = [
        _mail("Frist morgen", _analysis(deadline=tomorrow)),
        _mail("Später", _analysis(deadline=TODAY + timedelta(days=3))),
    ]
    section = tomorrow_part(events, lessons, mails, day=tomorrow, tz=TZ, sent_words=SENT)
    assert section is not None and section.key == "tomorrow"
    # The first lesson is the first one that is held, not the cancelled one.
    assert section.summary == "Erste Stunde um 09:00"
    texts = [i.text for i in section.items]
    assert texts.count("Zahnarzt") == 1 and "Kunst: entfällt" in texts and "Frist morgen" in texts
    first = next(i for i in section.items if i.text == "Zahnarzt")
    assert first.detail == "Erster Termin um 10:00, Praxis Test"
    assert tomorrow_part([], [], [], day=tomorrow, tz=TZ, sent_words=SENT) is None


# --- Times per kind and user ------------------------------------------------------------------


def test_default_times_of_the_three_kinds_follow_the_settings() -> None:
    settings = _settings()
    morning = window_times(TODAY, settings, "morning")
    assert [t.strftime("%H:%M") for t in morning] == ["06:30", "06:55", "07:00"]
    # Break and evening are composed at the cut-off.
    assert [t.strftime("%H:%M") for t in window_times(TODAY, settings, "break")] == [
        "10:30",
        "12:25",
        "12:30",
    ]
    assert [t.strftime("%H:%M") for t in window_times(TODAY, settings, "evening")] == [
        "18:00",
        "20:55",
        "21:00",
    ]
    changed = _settings(
        vanta_briefing_break_window="13:00",
        vanta_briefing_break_cutoff="11:00",
        vanta_briefing_evening_window="22:00",
        vanta_briefing_evening_cutoff="19:30",
    )
    assert window_times(TODAY, changed, "break")[0].strftime("%H:%M") == "11:00"
    assert window_times(TODAY, changed, "evening")[2].strftime("%H:%M") == "22:00"


def test_own_values_win_and_a_cutoff_behind_the_window_is_ignored() -> None:
    settings = _settings()
    base = briefing.default_schedule(settings, "break")
    assert merge_schedule(base, "13:15", None) == Schedule("break", "13:15", "10:30")
    assert merge_schedule(base, None, "09:00") == Schedule("break", "12:30", "09:00")
    assert merge_schedule(base, "10:00", None) == base  # cut-off 10:30 would be behind it
    morning = briefing.default_schedule(settings, "morning")
    assert merge_schedule(morning, "06:30", "05:00") == Schedule("morning", "06:30", None)
    own = merge_schedule(base, "14:00", "12:00")
    assert window_times(TODAY, settings, "break", own)[0].strftime("%H:%M") == "12:00"


def test_settings_reject_a_cutoff_behind_the_window() -> None:
    with pytest.raises(ValidationError):
        _settings(vanta_briefing_break_cutoff="13:00")
    with pytest.raises(ValidationError):
        _settings(vanta_briefing_evening_cutoff="21:00")
    with pytest.raises(ValidationError):
        _settings(vanta_briefing_evening_window="25:99")


def test_every_kind_has_its_own_briefing_id() -> None:
    ids = {briefing.briefing_id(1, TODAY, kind) for kind in briefing.KINDS}
    assert len(ids) == 3
    assert briefing.briefing_id(1, TODAY) == briefing.briefing_id(1, TODAY, "morning")


def test_the_model_never_gets_health_for_any_kind() -> None:
    for kind in briefing.KINDS:
        assert (
            "health" not in briefing.TASKS[kind].lower()
            or "do not mention health" in (briefing.TASKS[kind])
        )
    with pytest.raises(ValueError):
        overview_input([_section("review", "Heute"), _section("health", "Ruhepuls")], TZ)


# --- Break and evening with database -------------------------------------------------------------


@db
def test_the_break_briefing_only_holds_what_is_new_since_the_morning(day: Day) -> None:
    day.mail(action_required=True)
    day.insight("Alte Erkenntnis am Morgen.")
    day.tick()
    day.compose()
    time.sleep(1.2)
    day.mail(action_required=True)
    day.insight("Neue Erkenntnis am Mittag.", metric="sleep_duration")
    day.tick()
    model = SummaryModel(lambda: _summary_answer("Seit dem Morgen ist eine Mail gekommen."))
    result = day.compose(model, kind="break")
    assert result.status == "created" and result.overview == "used"
    view = day.latest("break")
    assert view is not None and view.kind == "break"
    assert _keys(view) == ["mails", "health"]
    assert len(view.sections[0].items) == 1 and view.sections[0].title == "Neue Mails"
    assert [i.text for i in view.sections[1].items] == ["Neue Erkenntnis am Mittag."]
    # One call, health stays away from the model, the morning briefing stays as it was.
    assert len(model.requests) == 1 and "Erkenntnis" not in model.requests[0].stdin
    assert sorted(r.kind for r in day.rows()) == ["break", "morning"]
    assert day.latest("morning") is not None and day.latest("morning").kind == "morning"  # type: ignore[union-attr]


@db
def test_a_break_briefing_without_news_is_not_made(day: Day) -> None:
    day.mail(action_required=True)
    day.tick()
    day.compose()
    day.tick()
    model = SummaryModel()
    result = day.compose(model, kind="break")
    assert result.status == "skipped" and result.parts == 0
    assert model.requests == []
    assert [r.kind for r in day.rows()] == ["morning"]
    # Later news make it appear; the briefing is made then (nothing was blocked).
    time.sleep(1.2)
    day.mail(urgency="now")
    day.tick()
    assert day.compose(model, kind="break").status == "created"
    assert sorted(r.kind for r in day.rows()) == ["break", "morning"]


@db
def test_the_break_briefing_without_a_morning_one_counts_the_whole_day(day: Day) -> None:
    day.mail(action_required=True)
    day.tick()
    assert day.compose(kind="break").status == "created"
    view = day.latest("break")
    assert view is not None and _keys(view) == ["mails"]


@db
def test_the_break_check_leaves_an_unchanged_briefing_alone_and_updates_a_changed_one(
    day: Day,
) -> None:
    day.mail(action_required=True)
    day.tick()
    model = SummaryModel(lambda: _summary_answer("Eins."))
    day.compose(model, kind="break")
    day.tick()
    assert day.compose(model, refresh=True, kind="break").status == "unchanged"
    day.mail(urgency="now")
    day.tick()
    assert day.compose(model, refresh=True, kind="break").status == "updated"
    assert len(model.requests) == 2 and len(day.rows()) == 1


@db
def test_the_evening_briefing_reviews_the_day(day: Day) -> None:
    day.mail(action_required=True)
    day.mail(urgency="now")
    day.insight("Ruhepuls im Lauf des Tages erhöht.")
    day.tick()
    model = SummaryModel(lambda: _summary_answer("Zwei Mails sind noch offen."))
    result = day.compose(model, kind="evening")
    assert result.status == "created" and result.overview == "used"
    view = day.latest("evening")
    assert view is not None and _keys(view) == ["review", "health"]
    review = view.sections[0]
    assert review.summary == "Heute 2 neue Mails, 2 davon mit Handlung"
    assert review.items[0].flag == "urgent"
    assert "Ruhepuls" not in model.requests[0].stdin
    # Health of the day is stored apart from the model-visible content.
    (row,) = day.rows()
    assert row.kind == "evening" and row.health is not None
    assert b"Ruhepuls" not in row.content
    # Twice is once.
    assert day.compose(model, kind="evening").status == "exists"
    assert len(model.requests) == 1


@db
def test_an_empty_evening_is_not_made(day: Day) -> None:
    model = SummaryModel()
    assert day.compose(model, kind="evening").status == "skipped"
    assert day.rows() == [] and model.requests == []
    assert day.latest("evening") is None


@db
def test_without_the_model_break_and_evening_are_lists(day: Day) -> None:
    from server.processing.llm import CliResult

    day.mail(action_required=True)
    day.tick()
    broken = SummaryModel(lambda: CliResult(returncode=1, stdout="", stderr="boom"))
    for kind in ("break", "evening"):
        result = day.compose(broken, kind=kind)
        assert result.status == "created" and result.overview == "missing"
        view = day.latest(kind)
        assert view is not None and view.composed_with == "list" and view.overview is None


@db
def test_scheduling_of_break_and_evening_follows_the_times(day: Day) -> None:
    settings = day.rig.settings
    local = day.now.astimezone(ZoneInfo(settings.vanta_timezone)).date()

    async def due(moment: datetime, kind: str) -> str | None:
        async with day.rig.factory() as session:
            return await briefing.due(
                session,
                settings,
                user_id=1,
                now=moment,
                kind=kind,  # type: ignore[arg-type]
            )

    compose_at, check_at, window = window_times(local, settings, "break")
    assert asyncio.run(due(compose_at - timedelta(minutes=1), "break")) is None
    assert asyncio.run(due(compose_at, "break")) == "compose"  # minute 30: a looking minute
    # Nothing composed yet: not every minute, but at the check time and in every case.
    assert asyncio.run(due(compose_at + timedelta(minutes=1), "break")) is None
    assert asyncio.run(due(check_at, "break")) == "compose"
    # Never after the window (the morning briefing may be made late, these not).
    assert asyncio.run(due(window + timedelta(minutes=1), "break")) is None
    assert asyncio.run(due(window + timedelta(minutes=1), "morning")) == "compose"
    day.now = compose_at
    day.mail(action_required=True)
    day.now = check_at - timedelta(minutes=3)
    day.compose(kind="break")
    assert asyncio.run(due(check_at, "break")) == "check"
    # The evening has its own times.
    e_compose, _, _ = window_times(local, settings, "evening")
    assert asyncio.run(due(e_compose, "evening")) == "compose"


@db
def test_own_times_of_a_user_override_the_settings_and_users_are_separate(day: Day) -> None:
    day.rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    day.rig.env.sql(
        "INSERT INTO briefing_schedules (user_id, kind, window_time, cutoff_time) "
        "VALUES (1, 'break', '13:00', '11:30'), (2, 'break', '12:45', NULL)"
    )

    async def load(user_id: int) -> dict[Any, Schedule]:
        async with day.rig.factory() as session:
            return await briefing.load_schedules(session, day.rig.settings, user_id=user_id)

    one, two = asyncio.run(load(1)), asyncio.run(load(2))
    assert one["break"] == Schedule("break", "13:00", "11:30")
    assert two["break"] == Schedule("break", "12:45", "10:30")
    assert (
        one["evening"] == two["evening"] == briefing.default_schedule(day.rig.settings, "evening")
    )
    local = briefing.local_day(day.now, day.rig.settings)
    assert (
        window_times(local, day.rig.settings, "break", one["break"])[0].strftime("%H:%M") == "11:30"
    )


# --- Endpoints ---------------------------------------------------------------------------------


def _call(
    rig_env: Env, device: int, method: str, path: str, payload: dict[str, Any] | None = None
) -> Any:
    body = json.dumps(payload).encode() if payload is not None else b""
    headers = rig_env.signed(device, method=method, path=path, body=body)
    if payload is not None:
        headers["Content-Type"] = "application/json"
    return rig_env.client.request(method, path, content=body or None, headers=headers)


@db
def test_latest_by_kind_archive_and_schedule(env: Env, tmp_path: Path) -> None:  # noqa: F811
    encryptor = env.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined]
    rig = Rig(env, tmp_path)
    rig.encryptor = encryptor
    mine = Day(rig)
    mine.mail(action_required=True)
    mine.tick()
    mine.compose()
    mine.compose(kind="evening")
    device = env.register()

    both = _call(env, device, "GET", "/v1/briefings/archive").json()["briefings"]
    assert sorted(b["kind"] for b in both) == ["evening", "morning"]
    only = _call(env, device, "GET", "/v1/briefings/archive?kind=evening").json()["briefings"]
    assert [b["kind"] for b in only] == ["evening"]
    assert (
        _call(env, device, "GET", "/v1/briefings/latest?kind=morning").json()["briefing"]["kind"]
        == "morning"
    )
    assert _call(env, device, "GET", "/v1/briefings/latest?kind=break").json() == {"briefing": None}
    assert _call(env, device, "GET", "/v1/briefings/latest?kind=night").status_code == 422
    assert _call(env, device, "GET", "/v1/briefings/archive?limit=500").status_code == 422

    plan = _call(env, device, "GET", "/v1/briefings/schedule").json()
    assert [w["kind"] for w in plan["windows"]] == ["morning", "break", "evening"]
    by_kind = {w["kind"]: w for w in plan["windows"]}
    assert by_kind["morning"]["has_content"] is True
    assert by_kind["break"]["window"] == "12:30" and by_kind["break"]["cutoff"] == "10:30"
    assert by_kind["evening"]["has_content"] is True  # exists
    assert by_kind["morning"]["cutoff"] is None


@db
def test_schedule_can_be_set_per_user_and_bad_values_are_rejected(env: Env) -> None:  # noqa: F811
    device = env.register()
    path = "/v1/briefings/schedule"
    ok = _call(env, device, "PUT", path, {"kind": "break", "window": "13:15", "cutoff": "11:00"})
    assert ok.status_code == 200, ok.text
    assert {w["kind"]: w["window"] for w in ok.json()["windows"]}["break"] == "13:15"
    assert env.sql("SELECT user_id, kind, window_time, cutoff_time FROM briefing_schedules") == [
        (1, "break", "13:15", "11:00")
    ]
    # Again with the same values: no second row.
    _call(env, device, "PUT", path, {"kind": "break", "window": "13:15", "cutoff": "11:00"})
    assert env.sql("SELECT count(*) FROM briefing_schedules") == [(1,)]
    for bad in (
        {"kind": "break", "window": "25:00", "cutoff": None},
        {"kind": "break", "window": "noon", "cutoff": None},
        {"kind": "night", "window": "12:00", "cutoff": None},
        {"kind": "break", "window": "10:00", "cutoff": "11:00"},
        {"kind": "morning", "window": "06:30", "cutoff": "05:00"},
        {"kind": "break", "window": "13:00", "cutoff": None, "extra": 1},
        {"kind": "break", "window": "13:00"},
    ):
        assert _call(env, device, "PUT", path, bad).status_code == 422, bad
    # A cut-off alone is checked against the own window.
    assert (
        _call(
            env, device, "PUT", path, {"kind": "break", "window": None, "cutoff": "14:00"}
        ).status_code
        == 422
    )
    # Both empty: the own values are gone.
    gone = _call(env, device, "PUT", path, {"kind": "break", "window": None, "cutoff": None})
    assert gone.status_code == 200
    assert env.sql("SELECT count(*) FROM briefing_schedules") == [(0,)]
    assert _call(env, device, "GET", path).status_code == 200
    assert env.client.put(path, json={}).status_code == 401
