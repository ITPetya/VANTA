"""Cross references in use (part 2): briefing, feed detail, continuation, long-term hints.

All data is artificial. The pure parts run everywhere, the parts with a database need
``VANTA_TEST_DATABASE_URL`` like the rest of the suite.
"""

import asyncio
import inspect
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from server.processing import briefing, context_trends, cross_refs, feed_detail
from server.processing import knowledge_links as links
from server.processing.knowledge import fold
from server.tests.test_classify import Rig
from server.tests.test_knowledge import World, db
from server.tests.test_knowledge import rig as rig  # noqa: F401 - fixture
from server.tests.test_uploads import env as env  # noqa: F401 - fixture

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)


def _ent(kind: str, name: str, *, active: bool = True) -> links.Ent:
    return links.Ent(uuid.uuid4(), kind, name, (fold(name),), active)


def _article(title: str, age_days: float, *ents: links.Ent) -> links.NewsFact:
    topics = tuple(e for e in ents if e.kind == "topic")
    return links.NewsFact(
        uuid.uuid4(),
        title,
        NOW - timedelta(days=age_days),
        topics=topics,
        mentioned=ents,
    )


# --- Continuation (pure) ---------------------------------------------------------------------


def test_follow_up_is_found_for_a_followed_topic_and_a_shared_name() -> None:
    topic = _ent("topic", "raubserie")
    place = _ent("place", "Teststadt")
    first = _article("Raub in Teststadt", 10, topic, place)
    second = _article("Urteil im Raubfall", 0.5, topic, place)
    facts = links.Facts(now=NOW, tz=TZ, news=[first, second], followed=frozenset({"raubserie"}))
    drafts = links.rule_news_follow_up(facts)
    assert len(drafts) == 1
    assert drafts[0].rule == "news_follow_up"
    assert "«Urteil im Raubfall»" in drafts[0].reason and "«Raub in Teststadt»" in drafts[0].reason
    assert "setzt fort" in drafts[0].reason
    assert drafts[0].first == ("news", str(second.id))
    assert drafts[0].second == ("news", str(first.id))


def test_follow_up_needs_a_followed_anchor_a_second_name_and_a_time_gap() -> None:
    topic = _ent("topic", "raubserie")
    place = _ent("place", "Teststadt")
    first = _article("Raub", 10, topic, place)
    second = _article("Urteil", 0.5, topic, place)
    followed = frozenset({"raubserie"})
    # Topic not followed.
    assert links.rule_news_follow_up(links.Facts(now=NOW, tz=TZ, news=[first, second])) == []
    # Only the topic is shared: the same broad topic is not one story.
    lone = _article("Anderer Raub", 0.5, topic)
    assert (
        links.rule_news_follow_up(
            links.Facts(now=NOW, tz=TZ, news=[first, lone], followed=followed)
        )
        == []
    )
    # The same report an hour later is no continuation.
    same = _article("Raub, neu gefasst", 0.5, topic, place)
    close = _article("Raub", 0.52, topic, place)
    assert (
        links.rule_news_follow_up(
            links.Facts(now=NOW, tz=TZ, news=[close, same], followed=followed)
        )
        == []
    )
    # Too old to continue.
    old = _article("Raub", 100, topic, place)
    assert (
        links.rule_news_follow_up(
            links.Facts(now=NOW, tz=TZ, news=[old, second], followed=followed)
        )
        == []
    )
    # A muted entity takes no part.
    muted = _ent("place", "Teststadt", active=False)
    a = _article("Raub", 10, topic, muted)
    b = _article("Urteil", 0.5, topic, muted)
    assert (
        links.rule_news_follow_up(links.Facts(now=NOW, tz=TZ, news=[a, b], followed=followed)) == []
    )


# --- Selection, hints, ranking (pure) --------------------------------------------------------


def _link(rule: str, first: tuple[str, str], second: tuple[str, str], score: float = 1.0):  # type: ignore[no-untyped-def]
    return cross_refs.ItemLink(
        id=uuid.uuid4(),
        rule=rule,
        reason=f"Grund {rule}",
        expires_on=date(2030, 3, 6),
        first=first,
        second=second,
        entity_ids=(),
        score=score,
    )


def test_the_briefing_shows_at_most_three_links_and_never_the_same_pair_twice() -> None:
    items = [(str(uuid.uuid4()), str(uuid.uuid4())) for _ in range(5)]
    many = [
        _link("mail_event", ("mail", m), ("calendar", e), score=5 - i)
        for i, (m, e) in enumerate(items)
    ]
    chosen = cross_refs.top_links(many)
    assert len(chosen) == 3 and [lk.score for lk in chosen] == [5, 4, 3]
    duplicate = _link("mail_event", ("mail", items[0][0]), ("calendar", items[0][1]), score=9)
    assert len(cross_refs.top_links([duplicate, many[0]])) == 1
    assert cross_refs.top_links([]) == []


def test_hints_name_the_affected_day_and_skip_sides_without_a_card() -> None:
    mail_id, event_id = str(uuid.uuid4()), str(uuid.uuid4())
    link = _link("mail_event", ("mail", mail_id), ("calendar", event_id))
    hints = cross_refs.hints_by_card([link])
    assert hints[f"mail:{mail_id}"] == "betrifft deinen Termin am 05.03.2030"
    assert hints[f"event:{event_id}"] == "dazu gibt es eine aktuelle Mail"
    # A deadline is a day, not an item: only the mail has a card.
    deadline = _link("deadline_full_day", ("mail", mail_id), ("calendar", "2030-03-05"))
    assert list(cross_refs.hints_by_card([deadline])) == [f"mail:{mail_id}"]
    assert deadline.card_ids() == [f"mail:{mail_id}"]


def test_briefing_item_and_section_accept_links_and_refuse_unknown_fields() -> None:
    item = briefing.BriefingItem(id="link:mail_event:" + str(uuid.uuid4()), text="x", hint="y")
    assert item.hint == "y"
    with pytest.raises(ValueError):
        briefing.BriefingItem(id="a", text="x", unknown="y")  # type: ignore[call-arg]
    assert briefing.BriefingSection(key="links", title="Zusammenhänge").key == "links"
    assert cross_refs.LINK_ITEM_PATTERN.match(
        cross_refs.link_item_id(_link("a_b", ("mail", "1"), ("mail", "2")))
    )


# --- Long-term hints (pure) ------------------------------------------------------------------


def _weeks(n: int) -> list[date]:
    start = date(2030, 1, 7)
    return [start + timedelta(weeks=i) for i in range(n)]


def test_context_hint_needs_enough_weeks_and_a_clear_difference() -> None:
    weeks = _weeks(12)
    evening = {w: float(i % 2 * 3) for i, w in enumerate(weeks)}  # 0 or 3 evening events
    low_hrv = {w: (40.0 if evening[w] > 0 else 60.0) for w in weeks}
    found = context_trends.compare(evening, low_hrv)
    assert found is not None and not found.higher
    assert found.high_mean == 40.0 and found.low_mean == 60.0
    # Too few weeks.
    few = weeks[:7]
    assert (
        context_trends.compare({w: evening[w] for w in few}, {w: low_hrv[w] for w in few}) is None
    )
    # No difference.
    flat = {w: 50.0 + (i % 3) * 0.01 for i, w in enumerate(weeks)}
    assert context_trends.compare(evening, flat) is None
    # Every week the same context: no groups.
    assert context_trends.compare({w: 2.0 for w in weeks}, low_hrv) is None
    # A group with fewer than three weeks.
    rare = {w: (5.0 if i < 2 else 0.0) for i, w in enumerate(weeks)}
    assert context_trends.compare(rare, {w: (40.0 if rare[w] else 60.0) for w in weeks}) is None


def test_weeks_with_few_days_do_not_count() -> None:
    days = {date(2030, 1, 7) + timedelta(days=i): 50.0 for i in range(4)}
    assert context_trends.weekly_means(days, [date(2030, 1, 7)]) == {}
    days[date(2030, 1, 11)] = 50.0
    assert context_trends.weekly_means(days, [date(2030, 1, 7)]) == {date(2030, 1, 7): 50.0}


def test_the_hint_text_is_careful_and_claims_no_cause() -> None:
    from server.processing.trends import SERIES

    series = next(s for s in SERIES if s.key == "resting_heart_rate")
    found = context_trends.Comparison(62.0, 58.0, 5, 7, 1.0)
    text = context_trends.describe(series, context_trends.CONTEXTS[0], found)
    assert "In Wochen mit vielen Abendterminen" in text and "höher" in text
    assert "12 Wochen verglichen" in text
    assert "keine Ursache und keine Diagnose" in text
    for word in ("weil", "verursacht", "wegen"):
        assert word not in text


def test_health_context_code_never_reaches_a_model() -> None:
    source = inspect.getsource(context_trends)
    for forbidden in ("run_cli", "processing.llm", "complete("):
        assert forbidden not in source
    # The model input of a briefing refuses a health part as before.
    health = briefing.BriefingSection(key="health", title="Gesundheit")
    with pytest.raises(ValueError):
        briefing.overview_input([health], TZ)
    # Cross references are level 2 only: no measurement is imported by the module.
    assert "Measurement" not in inspect.getsource(cross_refs)


# --- With a database ---------------------------------------------------------------------------


def _load(rig: Rig, user_id: int, day: date) -> list[cross_refs.ItemLink]:
    async def go() -> list[cross_refs.ItemLink]:
        async with rig.factory() as session:
            return await cross_refs.load_links(session, rig.encryptor, user_id=user_id, today=day)

    found: list[cross_refs.ItemLink] = asyncio.run(go())
    return found


@db
def test_briefing_has_the_section_with_reasons_limits_and_hints(rig: Rig) -> None:  # noqa: F811
    world = World(rig)
    world.build()
    world.run()
    today = world.now.astimezone(TZ).date()
    found = _load(rig, 1, today)
    assert len(found) >= 4
    # Another user sees none of it.
    assert _load(rig, 2, today) == []

    async def go() -> Any:
        return await briefing.gather(
            rig.factory, rig.encryptor, rig.settings, user_id=1, day=today, now=world.now
        )

    gathered = asyncio.run(go())
    assert "links" not in gathered.failed
    section = next(s for s in gathered.sections if s.key == "links")
    assert section.title == "Zusammenhänge"
    assert 1 <= len(section.items) <= cross_refs.MAX_BRIEFING_LINKS
    reasons = {lk.reason for lk in found}
    assert all(item.text in {r[:300] for r in reasons} for item in section.items)
    assert all(item.id.startswith("link:") for item in section.items)
    # The section sits right after "today" and "mails".
    keys = [s.key for s in gathered.sections]
    assert keys.index("links") <= 2
    assert section.model_dump()["items"][0]["hint"] is None


@db
def test_detail_view_lists_what_hangs_together(rig: Rig) -> None:  # noqa: F811
    world = World(rig)
    world.build()
    world.run()
    today = world.now.astimezone(TZ).date()
    found = _load(rig, 1, today)
    link = next(lk for lk in found if lk.rule == "untis_event_day")
    lesson_card = next(c for c in link.card_ids() if c.startswith("lesson:"))
    event_card = next(c for c in link.card_ids() if c.startswith("event:"))

    async def detail(user_id: int, card: str) -> Any:
        async with rig.factory() as session:
            return await feed_detail.build_detail(
                session, rig.encryptor, rig.settings, user_id=user_id, card_id=card, now=world.now
            )

    shown = asyncio.run(detail(1, event_card))
    assert shown is not None
    related = {r.card_id: r for r in shown.related}
    assert lesson_card in related and related[lesson_card].kind == "lesson"
    assert related[lesson_card].reason == link.reason
    # Another user cannot read the item, so there is nothing to link either.
    assert asyncio.run(detail(2, event_card)) is None
    # Rejected input of the schema.
    with pytest.raises(ValueError):
        feed_detail.RelatedItem(kind="mail", title="x", reason="y", card_id="bad")
    with pytest.raises(ValueError):
        feed_detail.RelatedItem(kind="other", title="x", reason="y")


@db
def test_weekly_hint_is_stored_once_encrypted_and_only_with_enough_data(
    rig: Rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select

    from server.db.models import Insight, Measurement
    from server.ingest.uploads import ensure_source

    now = datetime(2030, 6, 5, 9, 0, tzinfo=UTC)
    last_week = context_trends.week_start(now.astimezone(TZ).date()) - timedelta(weeks=1)
    first = last_week - timedelta(weeks=context_trends.HISTORY_WEEKS - 1)

    async def fake_context(*_a: Any, **_k: Any) -> dict[str, dict[date, float]]:
        weeks = [first + timedelta(weeks=i) for i in range(context_trends.HISTORY_WEEKS)]
        return {
            c.key: {w: float(i % 2 * 3) for i, w in enumerate(weeks)}
            for c in context_trends.CONTEXTS
        }

    monkeypatch.setattr(context_trends, "_context_weeks", fake_context)

    async def measure(weeks: int) -> None:
        async with rig.factory() as session:
            source_id = await ensure_source(session, user_id=1, source_key="healthkit")
            for w in range(weeks):
                for d in range(7):
                    day = first + timedelta(weeks=context_trends.HISTORY_WEEKS - weeks + w, days=d)
                    session.add(
                        Measurement(
                            user_id=1,
                            source_id=source_id,
                            metric_type="daily_resting_heart_rate",
                            origin="apple",
                            time=datetime.combine(day, datetime.min.time(), tzinfo=UTC),
                            value=70.0 if (w % 2) else 55.0,
                            unit="bpm",
                            sensitivity=3,
                        )
                    )
            await session.commit()

    async def analyse(user_id: int = 1) -> int:
        async with rig.factory() as session:
            created = await context_trends.analyse_context(
                session, rig.encryptor, rig.settings, user_id=user_id, now=now
            )
            await session.commit()
            return created

    # Too little data: nothing.
    asyncio.run(measure(5))
    assert asyncio.run(analyse()) == 0
    rig.env.sql("DELETE FROM measurements")
    asyncio.run(measure(context_trends.HISTORY_WEEKS))
    assert asyncio.run(analyse()) >= 1
    # Repeating changes nothing.
    assert asyncio.run(analyse()) == 0
    assert asyncio.run(analyse(user_id=2)) == 0

    async def rows() -> list[Insight]:
        async with rig.factory() as session:
            return list((await session.scalars(select(Insight))).all())

    stored = asyncio.run(rows())
    assert stored and all(
        r.kind == "context" and r.user_id == 1 and r.severity == 1 for r in stored
    )
    assert b"Wochen" not in bytes(stored[0].content)
    from server.processing.trends import read_text

    text = read_text(rig.encryptor, 1, stored[0].content)
    assert "keine Ursache und keine Diagnose" in text
