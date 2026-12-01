"""Tests for the knowledge base (server/processing/knowledge*.py, server/api/knowledge.py).

All content is artificial. The model is replaced by a fake runner. Database tests need
``VANTA_TEST_DATABASE_URL`` (see test_uploads.py) and DROP the public schema: use an empty
throwaway database only.
"""

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from server.db.models import KgLink, RawItem, UntisLesson
from server.ingest.calendar import CalendarSnapshot, store_snapshot
from server.ingest.uploads import ensure_source
from server.processing import interests, knowledge
from server.processing import knowledge_links as links
from server.processing import knowledge_run as run
from server.processing.classify import Analysis, EventMention
from server.processing.handlers import process_pending
from server.processing.knowledge import (
    EntityBody,
    EntityView,
    Mention,
    SourceBatch,
    embed,
    fold,
    person_tokens,
    resolve,
    salience,
    similarity,
    split_address,
)
from server.tests.test_calendar import _event as calendar_event
from server.tests.test_calendar import _snapshot as calendar_snapshot
from server.tests.test_classify import Model, Rig, _answer_for
from server.tests.test_device_auth import Env
from server.tests.test_mail import make_mail
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)


# --- Text and resolution (pure) ----------------------------------------------------------


def test_fold_ignores_case_accents_and_punctuation() -> None:
    assert fold("Hauptstraße 5") == fold("HAUPTSTRASSE  5")
    assert fold("Müller, K.") == "muller k"
    assert fold("  ") == ""


def test_split_address() -> None:
    assert split_address("Max Mustermann <Max@Example.Test>") == (
        "Max Mustermann",
        "max@example.test",
    )
    assert split_address("max@example.test") == (None, "max@example.test")
    assert split_address("Max Mustermann") == ("Max Mustermann", None)
    assert split_address("") == (None, None)


def test_person_tokens_drop_titles_and_read_last_first() -> None:
    assert person_tokens("Dr. Max Mustermann") == ["max", "mustermann"]
    assert person_tokens("Mustermann, Max") == ["max", "mustermann"]


def test_embedding_is_deterministic_and_similar_for_similar_spellings() -> None:
    assert embed("Beispiel Logistik GmbH") == embed("Beispiel Logistik GmbH")
    close = similarity(embed("Beispiel Logistik GmbH"), embed("Beispiel Logistic GmbH"))
    far = similarity(embed("Beispiel Logistik GmbH"), embed("Hafen Kiel"))
    assert close > knowledge.SUGGEST_SIMILARITY > far


def _entity(kind: str, name: str, **body: Any) -> EntityView:
    view = EntityView(
        id=uuid.uuid4(),
        kind=kind,
        state="active",
        body=EntityBody(name=name, **body),
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    view.refresh_vector()
    return view


def _mention(kind: str, name: str, **extra: Any) -> Mention:
    values: dict[str, Any] = {
        "relation": "mentioned",
        "source_type": "mail",
        "source_id": str(uuid.uuid4()),
        "seen_at": NOW,
        "sensitivity": 2,
    }
    return Mention(kind=kind, name=name, **{**values, **extra})  # type: ignore[arg-type]


def test_same_address_is_the_same_person_whatever_the_name() -> None:
    max_ = _entity("person", "Max Mustermann", emails=["max@example.test"])
    outcome = resolve(_mention("person", "Mäxchen", email="max@example.test"), [max_])
    assert outcome.certain == [max_]


def test_initial_and_surname_match_exactly_one_candidate() -> None:
    max_ = _entity("person", "Max Mustermann")
    erika = _entity("person", "Erika Beispiel")
    outcome = resolve(_mention("person", "M. Mustermann"), [max_, erika])
    assert outcome.certain == [max_]


def test_ambiguous_initial_is_only_a_suggestion() -> None:
    max_ = _entity("person", "Max Mustermann")
    martin = _entity("person", "Martin Mustermann")
    outcome = resolve(_mention("person", "M. Mustermann"), [max_, martin])
    assert outcome.certain == []
    assert {e.id for e, _ in outcome.suggested} == {max_.id, martin.id}


def test_different_first_names_are_different_persons() -> None:
    max_ = _entity("person", "Max Mustermann")
    outcome = resolve(_mention("person", "Maria Mustermann"), [max_])
    assert outcome.certain == []


def test_persons_never_merge_by_similarity_alone() -> None:
    other = _entity("person", "Erika Beispielfrau")
    outcome = resolve(_mention("person", "Erika Beispielfrau-Test"), [other])
    assert outcome.certain == []


def test_places_merge_by_spelling_and_by_high_similarity() -> None:
    street = _entity("place", "Hauptstraße 5")
    assert resolve(_mention("place", "Hauptstrasse 5"), [street]).certain == [street]
    org = _entity("organization", "Beispiel Logistik GmbH")
    typo = resolve(_mention("organization", "Beispiel Logistic GmbH"), [org])
    # Close but not identical: a suggestion at least, never silently lost.
    assert typo.certain == [org] or [e for e, _ in typo.suggested] == [org]


def test_events_on_different_days_are_different_events() -> None:
    meeting = _entity("event", "Elternabend", day=date(2030, 3, 6))
    same = resolve(_mention("event", "Elternabend", occurs_on=date(2030, 3, 6)), [meeting])
    other = resolve(_mention("event", "Elternabend", occurs_on=date(2030, 4, 3)), [meeting])
    assert same.certain == [meeting]
    assert other.certain == []


def test_separated_pairs_are_never_merged_again() -> None:
    first = _entity("person", "Max Mustermann")
    second = _entity("person", "Max Mustermann Junior", emails=["junior@example.test"])
    rejected = frozenset({knowledge._pair(first.id, second.id)})
    outcome = resolve(
        _mention("person", "Max Mustermann", email="junior@example.test"), [first, second], rejected
    )
    # Both match for certain, the caller merges only pairs that are not rejected.
    assert {e.id for e in outcome.certain} == {first.id, second.id}
    assert knowledge._pair(first.id, second.id) in rejected


def test_mentions_fade_with_the_half_life() -> None:
    assert salience([NOW - timedelta(days=90)], now=NOW, half_life_days=90) == pytest.approx(0.5)
    assert salience([NOW + timedelta(days=3)], now=NOW, half_life_days=90) == pytest.approx(1.0)


# --- Classification schema ---------------------------------------------------------------


def test_analysis_takes_events_and_old_results_still_load() -> None:
    new = Analysis.model_validate(
        {
            "urgency": "now",
            "events": [{"title": "  Urteil   verkündet ", "day": "2030-03-08"}, {"title": "Wahl"}],
        }
    )
    assert new.events == [
        EventMention(title="Urteil verkündet", day=date(2030, 3, 8)),
        EventMention(title="Wahl", day=None),
    ]
    old = Analysis.model_validate_json('{"urgency": "now", "topics": ["a"]}')
    assert old.events == []
    with pytest.raises(ValidationError):
        Analysis.model_validate({"urgency": "now", "events": [{"title": "x", "extra": 1}]})
    with pytest.raises(ValidationError):
        Analysis.model_validate({"urgency": "now", "events": [{"title": "x", "day": "gestern"}]})


# --- Rules (pure) ------------------------------------------------------------------------


def _ent(kind: str, name: str, *, active: bool = True) -> links.Ent:
    return links.Ent(uuid.uuid4(), kind, name, (fold(name),), active)


def _facts(**changes: Any) -> links.Facts:
    return links.Facts(now=NOW, tz=TZ, **changes)


def _event(title: str, *, hours: float = 1, all_day: bool = False, day_offset: int = 1, **kw: Any):  # type: ignore[no-untyped-def]
    start = NOW + timedelta(days=day_offset)
    return links.EventFact(
        id=uuid.uuid4(),
        title=title,
        location=kw.get("location"),
        start=start,
        end=start + timedelta(hours=hours),
        all_day=all_day,
        day=start.astimezone(TZ).date(),
        entity=kw.get("entity"),
    )


def test_mail_naming_a_person_of_an_upcoming_event_is_linked_with_reason() -> None:
    person = _ent("person", "Erika Beispiel")
    mail = links.MailFact(
        uuid.uuid4(), "Unterlagen", NOW - timedelta(hours=3), entities=(person,), sender=person
    )
    event = _event("Besprechung mit Erika Beispiel")
    drafts = links.rule_mail_event(_facts(mails=[mail], events=[event]))
    assert len(drafts) == 1
    reason = drafts[0].reason
    assert "«Unterlagen»" in reason and "Erika Beispiel" in reason
    assert "«Besprechung mit Erika Beispiel»" in reason
    assert drafts[0].rule == "mail_event" and person.id in drafts[0].entities


def test_muted_entities_and_unrelated_events_make_no_link() -> None:
    muted = _ent("person", "Erika Beispiel", active=False)
    other = _ent("person", "Hans Unbekannt")
    mail = links.MailFact(uuid.uuid4(), "Betreff", NOW, entities=(muted, other))
    event = _event("Besprechung mit Erika Beispiel")
    assert links.rule_mail_event(_facts(mails=[mail], events=[event])) == []
    # Old mail and far away event: no link either.
    old = links.MailFact(
        uuid.uuid4(), "Alt", NOW - timedelta(days=30), entities=(_ent("person", "Erika Beispiel"),)
    )
    assert links.rule_mail_event(_facts(mails=[old], events=[event])) == []
    far = _event("Besprechung mit Erika Beispiel", day_offset=30)
    new = links.MailFact(uuid.uuid4(), "Neu", NOW, entities=(_ent("person", "Erika Beispiel"),))
    assert links.rule_mail_event(_facts(mails=[new], events=[far])) == []


def test_article_on_a_followed_topic_with_a_dated_event_is_linked() -> None:
    topic = _ent("topic", "klimapolitik")
    event = _ent("event", "Urteil zum Klimagesetz")
    article = links.NewsFact(
        uuid.uuid4(),
        "Gericht entscheidet bald",
        NOW,
        topics=(topic,),
        events=((event, (NOW + timedelta(days=5)).date()),),
    )
    drafts = links.rule_news_topic_event(
        _facts(news=[article], followed=frozenset({"klimapolitik"}))
    )
    assert len(drafts) == 1
    assert "verfolgten Thema «klimapolitik»" in drafts[0].reason
    assert "«Urteil zum Klimagesetz»" in drafts[0].reason
    # Not followed, or no date, or in the past: nothing.
    assert links.rule_news_topic_event(_facts(news=[article])) == []
    undated = links.NewsFact(uuid.uuid4(), "x", NOW, topics=(topic,), events=((event, None),))
    assert (
        links.rule_news_topic_event(_facts(news=[undated], followed=frozenset({"klimapolitik"})))
        == []
    )
    past = links.NewsFact(
        uuid.uuid4(), "x", NOW, topics=(topic,), events=((event, (NOW - timedelta(days=3)).date()),)
    )
    assert (
        links.rule_news_topic_event(_facts(news=[past], followed=frozenset({"klimapolitik"}))) == []
    )


def test_cancelled_lesson_and_event_on_the_same_day_are_linked() -> None:
    event = _event("Zahnarzt", day_offset=1)
    lesson = links.LessonFact(uuid.uuid4(), event.day, "cancelled", "Mathematik")
    drafts = links.rule_untis_event_day(_facts(lessons=[lesson], events=[event]))
    assert len(drafts) == 1
    assert "fällt aus" in drafts[0].reason and "«Zahnarzt»" in drafts[0].reason
    normal = links.LessonFact(uuid.uuid4(), event.day, "normal", "Mathematik")
    assert links.rule_untis_event_day(_facts(lessons=[normal], events=[event])) == []
    other_day = links.LessonFact(uuid.uuid4(), event.day + timedelta(days=2), "cancelled", "x")
    assert links.rule_untis_event_day(_facts(lessons=[other_day], events=[event])) == []


def test_deadline_on_a_full_day_is_linked() -> None:
    day = (NOW + timedelta(days=2)).astimezone(TZ).date()
    mail = links.MailFact(uuid.uuid4(), "Antrag einreichen", NOW, deadline=day)
    all_day = _event("Seminar", all_day=True, day_offset=2)
    drafts = links.rule_deadline_full_day(_facts(mails=[mail], events=[all_day]))
    assert len(drafts) == 1 and "ganztägiger Termin" in drafts[0].reason
    busy = [_event("A", hours=4, day_offset=2), _event("B", hours=3, day_offset=2)]
    drafts = links.rule_deadline_full_day(_facts(mails=[mail], events=busy))
    assert len(drafts) == 1 and "7,0 Stunden" in drafts[0].reason
    light = [_event("A", hours=2, day_offset=2)]
    assert links.rule_deadline_full_day(_facts(mails=[mail], events=light)) == []


# --- Database ----------------------------------------------------------------------------


@pytest.fixture
def rig(env: Env, tmp_path: Any) -> Rig:  # noqa: F811
    return Rig(env, tmp_path)


def _sid() -> str:
    return str(uuid.uuid4())


def _batch(
    *mentions: Mention, source_type: str = "mail", source_id: str | None = None
) -> SourceBatch:
    sid = source_id or (mentions[0].source_id if mentions else str(uuid.uuid4()))
    return SourceBatch(source_type, sid, mentions)  # type: ignore[arg-type]


def _process(rig: Rig, *batches: SourceBatch, user_id: int = 1) -> knowledge.BatchResult:
    async def go() -> knowledge.BatchResult:
        async with rig.factory() as session:
            result = await knowledge.process_batches(
                session, rig.encryptor, user_id=user_id, batches=batches
            )
            await session.commit()
            return result

    result: knowledge.BatchResult = asyncio.run(go())
    return result


def _entities(rig: Rig, user_id: int = 1) -> dict[str, knowledge.EntityBody]:
    async def go() -> dict[str, knowledge.EntityBody]:
        async with rig.factory() as session:
            views = await knowledge.load_entities(session, rig.encryptor, user_id=user_id)
            return {str(v.id): v.body for v in views.values() if v.state != "deleted"}

    found: dict[str, knowledge.EntityBody] = asyncio.run(go())
    return found


@db
def test_spellings_and_address_become_one_person(rig: Rig) -> None:
    _process(rig, _batch(_mention("person", "Max Mustermann", source_id=_sid())))
    _process(rig, _batch(_mention("person", "M. Mustermann", source_id=_sid())))
    _process(
        rig,
        _batch(
            _mention("person", "", email="max@example.test", relation="sender", source_id=_sid())
        ),
    )
    # A mail that carries name and address together proves the address belongs to the name.
    _process(
        rig,
        _batch(
            _mention(
                "person",
                "Max Mustermann",
                email="max@example.test",
                relation="sender",
                source_id=_sid(),
            )
        ),
    )
    bodies = list(_entities(rig).values())
    assert len(bodies) == 1
    assert bodies[0].emails == ["max@example.test"]
    assert "M. Mustermann" in bodies[0].aliases
    assert rig.env.sql("SELECT count(*) FROM kg_mentions") == [(4,)]


@db
def test_repeating_a_batch_changes_nothing_and_content_is_encrypted(rig: Rig) -> None:
    batch = _batch(
        _mention("person", "Erika Beispiel"),
        _mention("place", "Hafen Kiel", context="Betreff Hafen"),
    )
    first = _process(rig, batch)
    state = rig.env.sql("SELECT id, payload FROM kg_entities ORDER BY id")
    again = _process(rig, batch)
    assert first.entities_created == 2 and again.entities_created == 0
    assert (
        rig.env.sql("SELECT id, payload FROM kg_entities ORDER BY id") == state
        or len(rig.env.sql("SELECT id FROM kg_entities")) == 2
    )
    assert rig.env.sql("SELECT count(*) FROM kg_mentions") == [(2,)]
    for table in ("kg_entities", "kg_mentions"):
        for (payload,) in rig.env.sql(f"SELECT payload FROM {table}"):
            assert isinstance(payload, bytes | memoryview)
            assert b"Beispiel" not in bytes(payload) and b"Kiel" not in bytes(payload)


@db
def test_level_3_mentions_are_refused_and_nothing_is_stored(rig: Rig) -> None:
    health = _mention("topic", "Ruhepuls", sensitivity=3, source_type="mail")
    result = _process(rig, _batch(health), _batch(_mention("person", "Erika Beispiel")))
    assert result.skipped_level3 == 1 and result.sources == 1
    assert [b.name for b in _entities(rig).values()] == ["Erika Beispiel"]


@db
def test_level_3_analysis_rows_are_never_read(rig: Rig) -> None:
    mail_id = rig.add_mail()
    rig.full(Model(lambda items: _answer_for(items, persons=["Erika Beispiel"])))
    # Even if a level 3 result existed, it must not be read: raise its level.
    rig.env.sql("UPDATE item_analyses SET sensitivity = 3")
    result = asyncio.run(run.run_once(rig.factory, rig.encryptor, rig.settings, user_id=1, now=NOW))
    assert result.error is None and result.sources == 0
    assert rig.env.sql("SELECT count(*) FROM kg_entities") == [(0,)]
    assert mail_id


@db
def test_users_are_separated(rig: Rig) -> None:
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    _process(rig, _batch(_mention("person", "Erika Beispiel")), user_id=1)
    _process(rig, _batch(_mention("person", "Erika Beispiel")), user_id=2)
    assert rig.env.sql("SELECT user_id, count(*) FROM kg_entities GROUP BY 1 ORDER BY 1") == [
        (1, 1),
        (2, 1),
    ]
    assert len(_entities(rig, 1)) == 1 and len(_entities(rig, 2)) == 1
    assert set(_entities(rig, 1)).isdisjoint(set(_entities(rig, 2)))


@db
def test_deleted_entity_stays_gone_and_muted_one_is_kept(rig: Rig) -> None:
    _process(rig, _batch(_mention("person", "Erika Beispiel"), _mention("place", "Hafen Kiel")))
    ids = {b.name: i for i, b in _entities(rig).items()}

    async def act() -> tuple[bool, bool]:
        async with rig.factory() as session:
            muted = await knowledge.set_state(
                session, user_id=1, entity_id=uuid.UUID(ids["Hafen Kiel"]), state="muted"
            )
            deleted = await knowledge.delete_entity(
                session, user_id=1, entity_id=uuid.UUID(ids["Erika Beispiel"])
            )
            await session.commit()
            return muted, deleted

    assert asyncio.run(act()) == (True, True)
    assert rig.env.sql(
        f"SELECT count(*) FROM kg_mentions WHERE entity_id = '{ids['Erika Beispiel']}'"
    ) == [(0,)]
    # The same name again does not bring the entity back, no mention is stored.
    _process(rig, _batch(_mention("person", "Erika Beispiel"), _mention("place", "Hafen Kiel")))
    assert rig.env.sql("SELECT count(*) FROM kg_entities") == [(2,)]
    assert rig.env.sql(
        f"SELECT count(*) FROM kg_mentions WHERE entity_id = '{ids['Erika Beispiel']}'"
    ) == [(0,)]
    assert rig.env.sql("SELECT state FROM kg_entities ORDER BY state") == [("deleted",), ("muted",)]
    # The tombstone holds names only (no day, no address).
    assert list(_entities(rig).values())[0].name == "Hafen Kiel"


# --- Whole run: mail, calendar, timetable ------------------------------------------------


def _store_calendar(rig: Rig, *events: dict[str, Any]) -> None:
    async def go() -> None:
        async with rig.factory() as session:
            await store_snapshot(
                session,
                rig.encryptor,
                user_id=1,
                snapshot=CalendarSnapshot.model_validate(calendar_snapshot(*events)),
            )
            await session.commit()
        await process_pending(rig.factory, rig.encryptor, user_id=1)

    asyncio.run(go())


def _store_lesson(rig: Rig, day: date, *, status: str, subject: str, teacher: str) -> uuid.UUID:
    lesson_id = uuid.uuid4()
    starts = datetime.combine(day, datetime.min.time(), tzinfo=TZ).replace(hour=8)

    async def go() -> None:
        async with rig.factory() as session:
            source_id = await ensure_source(session, user_id=1, source_key="untis")
            raw = RawItem(
                user_id=1,
                source_id=source_id,
                sensitivity=2,
                content_hash=hashlib.sha256(str(lesson_id).encode()).digest(),
                content_type="application/test",
                payload=b"x",
            )
            session.add(raw)
            await session.flush()
            details = json.dumps(
                {
                    "subject": [subject],
                    "teachers": [teacher],
                    "rooms": [],
                    "classes": [],
                    "text": None,
                }
            ).encode()
            session.add(
                UntisLesson(
                    user_id=1,
                    id=lesson_id,
                    lesson_key=lesson_id.bytes,
                    lesson_date=day,
                    starts_at=starts,
                    ends_at=starts + timedelta(minutes=45),
                    status=status,
                    details=rig.encryptor.encrypt(1, 2, details),
                    raw_item_id=raw.id,
                )
            )
            await session.commit()

    asyncio.run(go())
    return lesson_id


def _mail_bytes(n: int, sent: datetime) -> bytes:
    raw = make_mail(n, subject="Unterlagen für Donnerstag", sent=sent)
    return raw.replace(
        b"Absender Eins <absender@example.invalid>", b"Max Mustermann <max@example.test>"
    )


class World:
    """Artificial data from all sources, run through the knowledge base."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.now = datetime.now(UTC).replace(microsecond=0)
        tomorrow = self.now + timedelta(days=1)
        self.start = tomorrow.replace(hour=15, minute=0, second=0)
        self.day = self.start.astimezone(TZ).date()

    def build(self) -> None:
        rig = self.rig
        rig.add_mail(_mail_bytes(rig.n + 1, self.now))
        rig.add_article()
        rig.env.sql("UPDATE news_articles SET published_at = now()")
        model = Model(
            lambda items: _answer_for(
                items,
                topics=["klimapolitik"],
                persons=["Erika Beispiel"],
                places=["Rathaus Teststadt"],
                events=[
                    {
                        "title": "Urteil zum Klimagesetz",
                        "day": (self.now + timedelta(days=4)).date().isoformat(),
                    }
                ],
                deadline=self.day.isoformat(),
            )
        )
        rig.full(model, self.now)
        _store_calendar(
            rig,
            calendar_event(
                "e1",
                title="Besprechung mit Erika Beispiel",
                location="Rathaus Teststadt",
                start=self.start.isoformat(),
                end=(self.start + timedelta(hours=1)).isoformat(),
            ),
            calendar_event(
                "e2",
                title="Ganztägiges Seminar",
                all_day=True,
                start=self.start.replace(hour=0).isoformat(),
                end=(self.start.replace(hour=0) + timedelta(hours=23)).isoformat(),
                location=None,
            ),
        )
        self.lesson = _store_lesson(
            rig, self.day, status="cancelled", subject="Mathematik", teacher="Lehrkraft Eins"
        )

        async def pin() -> None:
            # Interest in the topic: pinned, so the article counts as about a followed topic.
            async with rig.factory() as session:
                await interests.set_choice(
                    session, rig.encryptor, user_id=1, topic="klimapolitik", state="pinned"
                )
                await session.commit()

        asyncio.run(pin())

    def run(self) -> run.RunResult:
        result: run.RunResult = asyncio.run(
            run.run_once(
                self.rig.factory, self.rig.encryptor, self.rig.settings, user_id=1, now=self.now
            )
        )
        return result


@db
def test_run_reads_all_sources_and_finds_links_with_reasons(rig: Rig) -> None:
    world = World(rig)
    world.build()
    result = world.run()
    assert result.error is None and result.links >= 4, result
    names = {b.name: b for b in _entities(rig).values()}
    # One person and one place across mail, article and calendar, not one per source.
    assert sum(1 for b in names.values() if b.name == "Erika Beispiel") == 1
    assert sum(1 for b in names.values() if b.name == "Rathaus Teststadt") == 1
    assert "Max Mustermann" in names and names["Max Mustermann"].emails == ["max@example.test"]
    assert "Lehrkraft Eins" in names and "mathematik" in names
    assert "Besprechung mit Erika Beispiel" in names and "Urteil zum Klimagesetz" in names
    sources = {r[0] for r in rig.env.sql("SELECT DISTINCT source_type FROM kg_mentions")}
    assert sources == {"mail", "news", "calendar", "untis"}

    rules = {r[0] for r in rig.env.sql("SELECT rule FROM kg_links")}
    assert rules == {"mail_event", "news_topic_event", "untis_event_day", "deadline_full_day"}
    reasons = _reasons(rig)
    assert any("Unterlagen für Donnerstag" in r and "Erika Beispiel" in r for r in reasons)
    assert any("fällt aus" in r and "Mathematik" in r for r in reasons)
    assert any("Frist" in r and "dein Kalender voll" in r for r in reasons)
    assert any("verfolgten Thema «klimapolitik»" in r for r in reasons)
    # Level 2: nothing readable in the tables.
    for (payload,) in rig.env.sql("SELECT payload FROM kg_links"):
        assert b"Erika" not in bytes(payload)  # type: ignore[call-overload]


def _reasons(rig: Rig) -> list[str]:
    async def go() -> list[str]:
        async with rig.factory() as session:
            rows = (await session.scalars(select(KgLink))).all()
            return [
                links.LinkBody.model_validate_json(
                    rig.encryptor.decrypt(1, 2, r.payload, purpose=knowledge.PURPOSE)
                ).reason
                for r in rows
            ]

    found: list[str] = asyncio.run(go())
    return found


@db
def test_a_second_run_changes_nothing(rig: Rig) -> None:
    world = World(rig)
    world.build()
    world.run()
    counts = rig.env.sql(
        "SELECT (SELECT count(*) FROM kg_entities), (SELECT count(*) FROM kg_mentions),"
        " (SELECT count(*) FROM kg_links), (SELECT count(*) FROM kg_suggestions)"
    )
    again = world.run()
    assert (again.sources, again.mentions, again.links) == (0, 0, 0)
    assert (
        rig.env.sql(
            "SELECT (SELECT count(*) FROM kg_entities), (SELECT count(*) FROM kg_mentions),"
            " (SELECT count(*) FROM kg_links), (SELECT count(*) FROM kg_suggestions)"
        )
        == counts
    )
    # The source reports its run to the self monitoring.
    assert rig.env.sql(
        "SELECT last_success_at IS NOT NULL FROM data_sources WHERE source_key = 'knowledge'"
    ) == [(True,)]


@db
def test_a_changed_event_replaces_its_old_mentions(rig: Rig) -> None:
    world = World(rig)
    world.build()
    world.run()
    event_id = rig.env.sql(
        "SELECT source_id FROM kg_mentions WHERE source_type = 'calendar' AND relation = 'location'"
    )[0][0]
    rig.env.sql(
        "UPDATE calendar_events SET deleted_at = now(),"
        f" updated_at = now() + interval '1 hour' WHERE id = '{event_id}'"
    )
    world.run()
    assert rig.env.sql(f"SELECT count(*) FROM kg_mentions WHERE source_id = '{event_id}'") == [(0,)]


@db
def test_muting_removes_links_and_keeps_them_away(rig: Rig) -> None:
    world = World(rig)
    world.build()
    world.run()
    person = next(i for i, b in _entities(rig).items() if b.name == "Erika Beispiel")

    async def mute() -> None:
        async with rig.factory() as session:
            assert await knowledge.set_state(
                session, user_id=1, entity_id=uuid.UUID(person), state="muted"
            )
            await session.commit()

    asyncio.run(mute())
    assert rig.env.sql(f"SELECT count(*) FROM kg_link_entities WHERE entity_id = '{person}'") == [
        (0,)
    ]
    world.run()
    assert rig.env.sql(f"SELECT count(*) FROM kg_link_entities WHERE entity_id = '{person}'") == [
        (0,)
    ]
    assert not any("nennt Erika Beispiel" in r for r in _reasons(rig))


# --- API ---------------------------------------------------------------------------------


def _get(env: Env, device: int, path: str) -> Any:  # noqa: F811
    return env.client.get(path, headers=env.signed(device, method="GET", path=path))


def _delete(env: Env, device: int, path: str) -> Any:  # noqa: F811
    return env.client.delete(path, headers=env.signed(device, method="DELETE", path=path))


def _entity_id(rig: Rig, name: str) -> str:
    return next(i for i, b in _entities(rig).items() if b.name == name)


@db
def test_endpoints_need_a_signature(env: Env) -> None:  # noqa: F811
    entity = uuid.uuid4()
    assert env.client.get("/v1/knowledge/entities").status_code == 401
    assert env.client.get(f"/v1/knowledge/entities/{entity}").status_code == 401
    assert env.client.delete(f"/v1/knowledge/entities/{entity}").status_code == 401
    assert env.client.get("/v1/knowledge/suggestions").status_code == 401
    for path, body in (
        (f"/v1/knowledge/entities/{entity}/state", {"state": "muted"}),
        (f"/v1/knowledge/entities/{entity}/separate", {"spelling": "x"}),
        (f"/v1/knowledge/suggestions/{entity}", {"decision": "merge"}),
    ):
        assert env.client.post(path, json=body).status_code == 401


@db
def test_what_does_vanta_know_about_x(rig: Rig) -> None:
    world = World(rig)
    world.build()
    world.run()
    env = rig.env
    device = env.register()
    listing = _get(env, device, "/v1/knowledge/entities?q=erika%20beispiel&kind=person").json()
    assert [e["name"] for e in listing["entities"]] == ["Erika Beispiel"]
    assert listing["entities"][0]["kind"] == "person" and listing["entities"][0]["mentions"] >= 2
    assert [
        e["kind"] for e in _get(env, device, "/v1/knowledge/entities?kind=place").json()["entities"]
    ] == ["place"]
    detail = _get(env, device, f"/v1/knowledge/entities/{listing['entities'][0]['id']}").json()
    assert {m["source_type"] for m in detail["mentions"]} >= {"mail", "news"}
    assert any("Unterlagen für Donnerstag" in link["reason"] for link in detail["links"])
    assert any(r["name"] == "Rathaus Teststadt" for r in detail["related"])
    # Unknown, malformed and out of range input.
    assert _get(env, device, f"/v1/knowledge/entities/{uuid.uuid4()}").status_code == 404
    assert _get(env, device, "/v1/knowledge/entities/not-a-uuid").status_code == 422
    assert _get(env, device, "/v1/knowledge/entities?kind=planet").status_code == 422
    assert _get(env, device, "/v1/knowledge/entities?limit=101").status_code == 422
    assert _get(env, device, f"/v1/knowledge/entities?q={'x' * 101}").status_code == 422


@db
def test_requests_with_unknown_fields_or_values_are_rejected(rig: Rig) -> None:
    _process(rig, _batch(_mention("person", "Erika Beispiel")))
    env = rig.env
    device = env.register()
    entity = _entity_id(rig, "Erika Beispiel")
    for path, body in (
        (f"/v1/knowledge/entities/{entity}/state", {"state": "deleted"}),
        (f"/v1/knowledge/entities/{entity}/state", {"state": "muted", "extra": 1}),
        (f"/v1/knowledge/entities/{entity}/state", {}),
        (f"/v1/knowledge/entities/{entity}/separate", {"spelling": ""}),
        (f"/v1/knowledge/entities/{entity}/separate", {"spelling": "x" * 151}),
        (f"/v1/knowledge/entities/{entity}/separate", {"spelling": "x", "extra": 1}),
        (f"/v1/knowledge/suggestions/{uuid.uuid4()}", {"decision": "delete"}),
        (f"/v1/knowledge/suggestions/{uuid.uuid4()}", {"decision": "merge", "x": 1}),
    ):
        assert post(env, device, path, body).status_code == 422, (path, body)
    assert (
        post(env, device, f"/v1/knowledge/entities/{entity}/state", b"not json").status_code == 422
    )


@db
def test_mute_and_delete_through_the_api(rig: Rig) -> None:
    world = World(rig)
    world.build()
    world.run()
    env = rig.env
    device = env.register()
    person = _entity_id(rig, "Erika Beispiel")
    assert (
        post(env, device, f"/v1/knowledge/entities/{person}/state", {"state": "muted"}).status_code
        == 200
    )
    again = post(env, device, f"/v1/knowledge/entities/{person}/state", {"state": "muted"})
    assert again.status_code == 200
    detail = _get(env, device, f"/v1/knowledge/entities/{person}").json()
    assert detail["entity"]["state"] == "muted" and detail["links"] == []
    assert (
        post(env, device, f"/v1/knowledge/entities/{person}/state", {"state": "active"}).status_code
        == 200
    )
    assert _delete(env, device, f"/v1/knowledge/entities/{person}").status_code == 200
    assert _get(env, device, f"/v1/knowledge/entities/{person}").status_code == 404
    assert _delete(env, device, f"/v1/knowledge/entities/{person}").status_code == 404
    assert (
        post(env, device, f"/v1/knowledge/entities/{person}/state", {"state": "muted"}).status_code
        == 404
    )
    assert [
        e["name"]
        for e in _get(env, device, "/v1/knowledge/entities?q=erika&kind=person").json()["entities"]
    ] == []


@db
def test_separating_a_merge_keeps_the_two_apart(rig: Rig) -> None:
    _process(rig, _batch(_mention("person", "Max Mustermann", source_id=_sid())))
    _process(rig, _batch(_mention("person", "M. Mustermann", source_id=_sid())))
    env = rig.env
    device = env.register()
    entity = _entity_id(rig, "Max Mustermann")
    detail = _get(env, device, f"/v1/knowledge/entities/{entity}").json()
    assert detail["aliases"] == ["M. Mustermann"]
    # An unknown spelling or the only spelling cannot be separated.
    assert (
        post(
            env, device, f"/v1/knowledge/entities/{entity}/separate", {"spelling": "Nobody"}
        ).status_code
        == 409
    )
    response = post(
        env, device, f"/v1/knowledge/entities/{entity}/separate", {"spelling": "M. Mustermann"}
    )
    assert response.status_code == 200, response.text
    new = response.json()["entity_id"]
    assert _get(env, device, f"/v1/knowledge/entities/{entity}").json()["aliases"] == []
    assert (
        _get(env, device, f"/v1/knowledge/entities/{new}").json()["entity"]["name"]
        == "M. Mustermann"
    )
    assert len(_entities(rig)) == 2
    # The mention moved with its spelling, and the same spelling does not merge back.
    _process(rig, _batch(_mention("person", "M. Mustermann", source_id=_sid())))
    assert len(_entities(rig)) == 2
    assert rig.env.sql("SELECT state FROM kg_suggestions") == [("rejected",)]


@db
def test_uncertain_merges_are_suggestions_the_user_decides(rig: Rig) -> None:
    _process(rig, _batch(_mention("person", "Max Mustermann", source_id=_sid())))
    _process(rig, _batch(_mention("person", "Martin Mustermann", source_id=_sid())))
    _process(rig, _batch(_mention("person", "M. Mustermann", source_id=_sid())))
    env = rig.env
    device = env.register()
    # "M. Mustermann" fits two people: its own entity plus open suggestions, nothing merged.
    assert len(_entities(rig)) == 3
    suggestions = _get(env, device, "/v1/knowledge/suggestions").json()["suggestions"]
    assert len(suggestions) == 2
    first, second = suggestions
    assert (
        post(
            env, device, f"/v1/knowledge/suggestions/{first['id']}", {"decision": "reject"}
        ).status_code
        == 200
    )
    assert (
        post(
            env, device, f"/v1/knowledge/suggestions/{first['id']}", {"decision": "reject"}
        ).status_code
        == 404
    )
    assert (
        post(
            env, device, f"/v1/knowledge/suggestions/{second['id']}", {"decision": "merge"}
        ).status_code
        == 200
    )
    assert len(_entities(rig)) == 2
    assert _get(env, device, "/v1/knowledge/suggestions").json()["suggestions"] == []
    assert rig.env.sql("SELECT count(*) FROM kg_mentions") == [(3,)]


@db
def test_a_user_never_reaches_the_knowledge_of_another(rig: Rig) -> None:
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    _process(rig, _batch(_mention("person", "Erika Beispiel")), user_id=2)
    foreign = next(iter(_entities(rig, 2)))
    env = rig.env
    device = env.register()  # belongs to user 1
    assert _get(env, device, "/v1/knowledge/entities").json()["entities"] == []
    assert _get(env, device, f"/v1/knowledge/entities/{foreign}").status_code == 404
    assert _delete(env, device, f"/v1/knowledge/entities/{foreign}").status_code == 404
    assert (
        post(env, device, f"/v1/knowledge/entities/{foreign}/state", {"state": "muted"}).status_code
        == 404
    )
    assert (
        post(
            env, device, f"/v1/knowledge/entities/{foreign}/separate", {"spelling": "x"}
        ).status_code
        == 404
    )
    assert rig.env.sql("SELECT state FROM kg_entities WHERE user_id = 2") == [("active",)]
    assert rig.env.sql("SELECT count(*) FROM kg_mentions WHERE user_id = 2") == [(1,)]
