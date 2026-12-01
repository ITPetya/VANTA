"""Tests for the Siri answers (server/processing/assistant.py, server/api/assistant.py).

All content is artificial. Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_uploads.py)
and DROP the public schema: use an empty throwaway database only.
"""

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from server.api.assistant import AssistantResponse, CardOut
from server.monitoring.status import SourceStatus, StatusReport
from server.processing import assistant
from server.processing.assistant import (
    INTENTS,
    MAX_SPEECH,
    PARAMETERS,
    PROTECTED,
    clock_words,
    compose_briefing,
    compose_day,
    compose_deadlines,
    compose_health,
    compose_important,
    compose_important_mails,
    compose_news,
    compose_next_event,
    compose_review,
    compose_sorted_out,
    compose_status,
    compose_timetable,
    compose_whats_new,
    day_words,
    fit,
    spoken,
)
from server.processing.briefing import BriefingItem, BriefingSection, BriefingView
from server.processing.calendar import CalendarItem
from server.processing.feed import CardTarget, FeedCard
from server.processing.untis import LessonItem
from server.tests.test_device_auth import Env
from server.tests.test_feed import _own_day
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2030, 3, 4, 7, 0, tzinfo=UTC)
TODAY = date(2030, 3, 4)
# Characters a voice reads aloud as symbols or stumbles over.
FORBIDDEN = re.compile(r"[:;/\\#*&<>_|\[\]{}\"@=+~^%–—]")


def _speakable(*texts: str) -> None:
    for text in texts:
        assert text and not FORBIDDEN.search(text), text
        assert not re.search(r"\d{1,2}:\d{2}", text), text


def _card(
    kind: str = "mail", title: str = "Absender Eins", text: str = "Bitte antworten.", **c: Any
) -> FeedCard:
    item_id = f"{kind}:{uuid.uuid4()}"
    values: dict[str, Any] = {
        "id": item_id,
        "kind": kind,
        "title": title,
        "text": text,
        "at": NOW,
        "priority": 2,
        "reason": "Weil Test",
        "target": CardTarget(type="mail", id=item_id.partition(":")[2]),
        "read": False,
    }
    return FeedCard(**{**values, **c})


def _lesson(hour: int, status: str = "normal", subject: str = "Mathe", **c: Any) -> LessonItem:
    start = datetime(2030, 3, 4, hour, 0, tzinfo=TZ)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "day": TODAY,
        "start": start,
        "end": start + timedelta(minutes=45),
        "status": status,
        "subject": [subject],
        "teachers": [],
        "rooms": ["R12"],
        "classes": [],
        "text": None,
    }
    return LessonItem(**{**values, **c})


def _event(hour: int, title: str = "Testtermin", **c: Any) -> CalendarItem:
    start = datetime(2030, 3, 4, hour, 30, tzinfo=TZ)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "title": title,
        "start": start,
        "end": start + timedelta(hours=1),
        "all_day": False,
        "location": "Raum Blau",
        "notes": None,
        "calendar": "Test",
        "attendee_count": 0,
        "status": "confirmed",
        "last_modified": None,
    }
    return CalendarItem(**{**values, **c})


def _view(
    kind: str = "morning", overview: str | None = "Heute ist ein ruhiger Tag."
) -> BriefingView:
    sections = [
        BriefingSection(
            key="today",
            title="Heute",
            summary="Unterricht von 08:00 bis 12:00",
            items=[BriefingItem(id="lesson:1", text="Mathe: entfällt")],
        ),
        BriefingSection(key="health", title="Gesundheit", summary="Geheimer Gesundheitswert"),
    ]
    return BriefingView(
        id=uuid.uuid4(),
        kind=kind,
        day=TODAY,
        composed_with="ai",
        generated_at=NOW,
        updated_at=None,
        overview=overview,
        sections=sections,
    )


# --- Wording ----------------------------------------------------------------------------------


def test_times_and_dates_are_written_out_and_symbols_removed() -> None:
    assert spoken("Beginn 14:30, Ende 16:00") == "Beginn 14 Uhr 30, Ende 16 Uhr"
    assert spoken("Frist 09.03.2030") == "Frist 9. März 2030"
    assert spoken("z. B. 50% & mehr/weniger") == "zum Beispiel 50 Prozent und mehr oder weniger"
    assert spoken("ca. 5 Min.") == "etwa 5 Minuten"
    assert spoken("Titel: *fett* #1 <b>") == "Titel, fett 1 b"
    assert clock_words(datetime(2030, 3, 4, 13, 5, tzinfo=TZ), TZ) == "13 Uhr 5"
    assert clock_words(datetime(2030, 3, 4, 13, 0, tzinfo=TZ), TZ) == "13 Uhr"
    assert day_words(TODAY, TODAY) == "heute"
    assert day_words(TODAY + timedelta(days=1), TODAY) == "morgen"
    assert day_words(date(2030, 3, 8), TODAY) == "Freitag, der 8. März"


def test_text_is_cut_at_a_sentence_and_never_beyond_the_limit() -> None:
    long = "Das ist ein ganzer Satz. " * 40
    cut = fit(long, MAX_SPEECH)
    assert len(cut) <= MAX_SPEECH and cut.endswith(".")
    assert fit("kurz", MAX_SPEECH) == "kurz"
    word_salad = "wort " * 200
    assert len(fit(word_salad, 100)) <= 100 and fit(word_salad, 100).endswith("...")


def test_every_answer_is_finished_short_and_speakable() -> None:
    raw = assistant.Answer(
        speech="Um 08:30 / 100% " + "Satz. " * 200,
        title="Titel: Test",
        lines=["Zeile: 1"] * 20,
        more="Mehr: " + "Text. " * 1000,
    )
    done = assistant._finish(raw)
    assert len(done.speech) <= MAX_SPEECH and len(done.lines) <= assistant.MAX_CARD_LINES
    assert done.more is not None and len(done.more) <= assistant.MAX_MORE
    _speakable(done.speech, done.title, *done.lines, done.more)


# --- Composers --------------------------------------------------------------------------------


def test_important_names_the_three_top_unread_items_and_skips_read_ones() -> None:
    cards = [_card(title=f"Absender {n}", read=n == 0) for n in range(6)]
    answer = compose_important(cards, [])
    assert answer.speech.startswith("Das sind die 3 wichtigsten von 5.")
    assert "Erstens, Absender 1." in answer.speech and "Drittens, Absender 3." in answer.speech
    assert "Absender 0" not in answer.speech and "Absender 4" not in answer.speech
    nothing = compose_important([_card(read=True)], [])
    assert "nichts Wichtiges" in nothing.speech


def test_a_missing_source_is_named_instead_of_staying_silent() -> None:
    answer = compose_important([], ["die Mails"])
    assert (
        "nichts Wichtiges" in answer.speech and "Nicht erreichbar war die Mails." in answer.speech
    )
    # The wording must stay understandable for every source name used in ``_compose``.
    names = {"der Newsfeed", "der Kalender", "die Mails", "das Briefing", "der Stundenplan"}
    assert all(f"Nicht erreichbar war {n}." for n in names)


def test_day_overview_names_first_start_cancellations_events_deadlines_and_mails() -> None:
    answer = compose_day(
        label="heute",
        lessons=[_lesson(8), _lesson(9, "cancelled", "Sport")],
        events=[_event(14)],
        mail_items=["Rechnung. Absender Eins: bitte prüfen"],
        deadlines=["Formular, Frist 05.03.2030 (morgen)"],
        tz=TZ,
        missing=[],
    )
    assert "beginnt um 8 Uhr." in answer.speech
    assert "Es entfällt: Sport." in answer.speech
    assert "1 Termin." in answer.speech and "1 Frist steht an." in answer.speech
    assert "1 Mail wartet" in answer.speech
    empty = compose_day(
        label="morgen", lessons=[], events=[], mail_items=[], deadlines=[], tz=TZ, missing=[]
    )
    assert empty.speech == "Für morgen liegt nichts an."


def test_review_prefers_the_evening_briefing_of_today() -> None:
    evening = _view("evening", "Ein ruhiger Abend.")
    assert compose_review(evening, TODAY, []).speech == "Ein ruhiger Abend."
    older = _view("evening", "Von gestern.")
    older = BriefingView(**{**older.__dict__, "day": TODAY - timedelta(days=1)})
    answer = compose_review(None, TODAY, ["Du hattest 2 Termine"])
    assert answer.speech.startswith("Das war heute.") and older.day != TODAY
    assert "noch nichts" in compose_review(None, TODAY, []).speech


def test_whats_new_counts_unread_cards() -> None:
    assert "nichts Neues" in compose_whats_new([], []).speech
    cards = [_card(title="Eins"), _card(title="Zwei"), _card(title="Drei", read=True)]
    assert compose_whats_new(cards, []).speech.startswith("Es gibt 2 neue Karten. Eins. Zwei.")


def test_briefing_answer_never_speaks_the_health_part() -> None:
    answer = compose_briefing(_view(), "latest")
    assert answer.speech.startswith("Heute ist ein ruhiger Tag.")
    assert answer.more is not None and "Mathe" in answer.more
    assert "Gesundheit" not in answer.speech + (answer.more or "") + "".join(answer.lines)
    assert "Geheimer" not in answer.speech + (answer.more or "")
    no_overview = compose_briefing(_view(overview=None), "latest")
    assert no_overview.speech.startswith("Dein Morgenbriefing hat 1 Abschnitt.")
    assert "noch ein Abendbriefing" in compose_briefing(None, "evening").speech


def test_news_by_topic_and_empty() -> None:
    cards = [
        _card("news", "Klima Gipfel beginnt", "Es geht um Ziele."),
        _card("news", "Sport Ergebnis", "Heimsieg."),
    ]
    assert compose_news(cards, None, []).speech.startswith("2 Meldungen.")
    by_topic = compose_news(cards, "Klima", [])
    assert "Klima Gipfel" in by_topic.speech and "Sport" not in by_topic.speech
    assert "keine neuen Nachrichten zu Wetter" in compose_news(cards, "Wetter", []).speech
    assert "keine neuen Nachrichten" in compose_news([], None, []).speech


def test_timetable_highlights_cancellations_and_changes() -> None:
    lessons = [_lesson(8), _lesson(9, "cancelled", "Sport"), _lesson(10, "changed", "Kunst")]
    answer = compose_timetable(lessons, "heute", TZ)
    assert "Heute hast du 2 Stunden, von 8 Uhr bis 10 Uhr 45." in answer.speech
    assert "Sport um 9 Uhr entfällt." in answer.speech
    assert "Kunst um 10 Uhr ist geändert in Raum R12." in answer.speech
    assert "Es fällt nichts aus." in compose_timetable([_lesson(8)], "morgen", TZ).speech
    assert "keinen Unterricht" in compose_timetable([], "heute", TZ).speech


def test_next_event_takes_the_nearest_with_place_and_time_until_then() -> None:
    now = datetime(2030, 3, 4, 12, 0, tzinfo=TZ)
    answer = compose_next_event([_lesson(15)], [_event(13, "Zahnarzt")], now, TZ, TODAY)
    assert answer.speech == "Als Nächstes Zahnarzt in 1 Stunde, um 13 Uhr 30, Ort Raum Blau."
    assert "kein Termin" in compose_next_event([], [], now, TZ, TODAY).speech


def test_deadlines_mails_and_sorting_have_plain_empty_answers() -> None:
    assert "keine Frist" in compose_deadlines([], []).speech
    assert compose_deadlines(["Formular, Frist 5. März"], []).speech.startswith("1 Frist ")
    assert "keine wichtigen Mails" in compose_important_mails([], []).speech
    assert "Heute wurde nichts aussortiert." == compose_sorted_out(0, [], 0).speech
    assert "2 Fragen sind noch offen." in compose_sorted_out(3, [], 2).speech


def test_health_answers_only_repeat_the_stored_trend_texts() -> None:
    texts = ["Ruhepuls seit drei Tagen erhöht", "Schlaf kürzer als sonst"]
    answer = compose_health(texts, week=False)
    assert answer.speech == "Ruhepuls seit drei Tagen erhöht. Schlaf kürzer als sonst."
    assert "keine neue Erkenntnis" in compose_health([], week=True).speech
    assert answer.target == "health"


def test_status_says_all_fine_or_which_source_is_silent_since_when() -> None:
    def report(*sources: SourceStatus) -> StatusReport:
        return StatusReport(NOW, list(sources), 0, 0, None)

    good = SourceStatus("mail.konto_eins", True, NOW, 900, None)
    assert compose_status(report(good), NOW).speech.startswith("Alles in Ordnung.")
    bad = SourceStatus("untis", False, NOW - timedelta(hours=5), 900, "Fehler")
    text = compose_status(report(good, bad), NOW).speech
    assert text == "Der Server läuft, aber untis meldet sich seit 5 Stunden nicht."
    never = SourceStatus("mail.konto_eins", False, None, 900, None)
    assert "hat sich noch nie gemeldet" in compose_status(report(never), NOW).speech


def test_all_intents_have_a_protection_flag_or_none_and_known_parameters() -> None:
    assert set(PROTECTED) <= set(INTENTS)
    assert {"fitness", "health_week", "important_mails", "deadlines"} <= PROTECTED
    assert set(PARAMETERS) <= set(INTENTS)
    assert len(INTENTS) == len(set(INTENTS))


def test_response_schema_is_strict() -> None:
    base: dict[str, Any] = {
        "intent": "status",
        "generated_at": NOW,
        "speech": "Alles in Ordnung.",
        "more": None,
        "card": CardOut(title="Status", lines=[], target="status"),
        "protected": False,
    }
    assert AssistantResponse(**base).speech == "Alles in Ordnung."
    for bad in (
        {"extra": 1},
        {"intent": "shell"},
        {"speech": ""},
        {"speech": "x" * (MAX_SPEECH + 1)},
        {"card": {"title": "T", "lines": [], "target": "admin"}},
    ):
        with pytest.raises(ValidationError):
            AssistantResponse(**{**base, **bad})


# --- With a database --------------------------------------------------------------------------


def _get(env_: Env, device: int, intent: str, query: str = "") -> Any:
    path = f"/v1/assistant/{intent}{query}"
    return env_.client.get(path, headers=env_.signed(device, method="GET", path=path))


@db
def test_assistant_needs_a_signature(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/assistant/status").status_code == 401


@db
def test_every_intent_answers_on_an_empty_account(env: Env) -> None:  # noqa: F811
    device = env.register()
    for intent in INTENTS:
        response = _get(env, device, intent)
        assert response.status_code == 200, (intent, response.text)
        body = response.json()
        assert body["intent"] == intent
        assert body["protected"] is (intent in PROTECTED)
        assert len(body["speech"]) <= MAX_SPEECH
        _speakable(body["speech"], body["card"]["title"])


@db
def test_rejected_intents_and_parameters(env: Env) -> None:  # noqa: F811
    device = env.register()
    for path in (
        "/v1/assistant/shell",
        "/v1/assistant/status?kind=morning",
        "/v1/assistant/news?day=today",
        "/v1/assistant/news?topic=",
        "/v1/assistant/news?topic=" + "a" * 61,
        "/v1/assistant/briefing?kind=alles",
        "/v1/assistant/timetable?day=gestern",
        "/v1/assistant/today?user_id=2",
    ):
        intent, _, query = path.removeprefix("/v1/assistant/").partition("?")
        response = _get(env, device, intent, "?" + query if query else "")
        assert response.status_code == 422, path
    # The error repeats no input.
    assert "alles" not in _get(env, device, "briefing", "?kind=alles").text


@db
def test_answers_come_from_own_data_and_health_only_from_trend_texts(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    day = _own_day(env, tmp_path)
    day.insight("Ruhepuls seit drei Tagen erhöht.", severity=2)
    day.article(["klima"])
    day.pin("klima")
    day.compose()
    device = env.register()
    health = _get(env, device, "fitness").json()
    assert health["speech"] == "Ruhepuls seit drei Tagen erhöht."
    assert health["protected"] is True
    assert "Ruhepuls" not in _get(env, device, "important").text
    assert "Ruhepuls" not in _get(env, device, "whats_new").text
    assert "Ruhepuls" not in _get(env, device, "briefing").text
    assert _get(env, device, "news").json()["card"]["target"] == "news"


@db
def test_other_users_data_never_shows_up(env: Env, tmp_path: Path) -> None:  # noqa: F811
    day = _own_day(env, tmp_path)
    day.insight("Nur für Nutzer A.")
    day.article(["klima"])
    day.pin("klima")
    day.compose()
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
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
    for intent in ("fitness", "health_week", "briefing", "news", "important", "whats_new"):
        assert "Nutzer A" not in _get(env, device, intent).text
    assert "keine neue Erkenntnis" in _get(env, device, "fitness").json()["speech"]
    assert "noch ein Briefing" in _get(env, device, "briefing").json()["speech"]
