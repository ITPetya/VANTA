"""Short spoken answers for Siri (App Intents, docs/SIRI.md).

Everything is put together from data that exists already (briefing, feed, calendar, timetable,
trend texts, status). There is **no extra AI call**. Health answers come from the stored trend
texts only (level 3, never leaves the server except to the verified device).

The composers (``compose_*``) are pure functions over plain values, so the wording can be tested
without a database. ``answer`` gathers the data of one user and every source in its own guard:
a source that fails gives an honest sentence ("Die Mails sind gerade nicht erreichbar"), never
silence or a guess.
"""

import logging
import re
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import Insight
from server.monitoring.sensors import load_expectations
from server.monitoring.status import StatusReport, collect_status
from server.processing.briefing import (
    BriefingSection,
    BriefingView,
    MailInfo,
    _recent_mails,
    deadline_items,
    load_latest,
    local_day,
    mail_part,
)
from server.processing.calendar import CalendarItem, events_for_period
from server.processing.feed import FeedCard, build_feed
from server.processing.interests import normalize_topic, sent_folder_words
from server.processing.mail_sort import moved_count_since, open_questions
from server.processing.trends import read_text
from server.processing.untis import LessonItem, lessons_for_period

logger = logging.getLogger("vanta.assistant")

Intent = Literal[
    "important",
    "today",
    "tomorrow",
    "review",
    "whats_new",
    "briefing",
    "news",
    "timetable",
    "next_event",
    "deadlines",
    "important_mails",
    "sorted_out",
    "fitness",
    "health_week",
    "status",
]
INTENTS: tuple[str, ...] = (
    "important",
    "today",
    "tomorrow",
    "review",
    "whats_new",
    "briefing",
    "news",
    "timetable",
    "next_event",
    "deadlines",
    "important_mails",
    "sorted_out",
    "fitness",
    "health_week",
    "status",
)
# Intents that speak personal content (mail, deadlines, health). The app only answers them on an
# unlocked device unless the user switched that off per command (docs/SIRI.md).
PROTECTED: frozenset[str] = frozenset(
    {"deadlines", "important_mails", "fitness", "health_week", "sorted_out"}
)
# Query parameters per intent. Everything else is rejected.
PARAMETERS: dict[str, frozenset[str]] = {
    "briefing": frozenset({"kind"}),
    "news": frozenset({"topic"}),
    "timetable": frozenset({"day"}),
}
BriefingChoice = Literal["latest", "morning", "break", "evening"]
DayChoice = Literal["today", "tomorrow"]
Target = Literal["feed", "briefing", "news", "timetable", "calendar", "mail", "health", "status"]

MAX_SPEECH = 400
MAX_MORE = 1500
MAX_CARD_LINES = 8
MAX_LINE = 200
MAX_TOPIC_LENGTH = 60
LOOKAHEAD_DAYS = 7
HEALTH_DAYS = 3
HEALTH_WEEK_DAYS = 7
MAX_NEWS = 5

_MONTHS = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)
_WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
_ABBREVIATIONS = (
    ("z. B.", "zum Beispiel"),
    ("z.B.", "zum Beispiel"),
    ("u. a.", "unter anderem"),
    ("u.a.", "unter anderem"),
    ("d. h.", "das heißt"),
    ("d.h.", "das heißt"),
    ("bzw.", "beziehungsweise"),
    ("ca.", "etwa"),
    ("evtl.", "eventuell"),
    ("usw.", "und so weiter"),
    ("Min.", "Minuten"),
    ("Std.", "Stunden"),
    ("Nr.", "Nummer"),
)
_TIME = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
# Characters a voice stumbles over are replaced or dropped. Letters, digits and plain
# punctuation stay.
_SPOKEN_SAFE = re.compile(r"[^\w\s.,!?'()\-äöüÄÖÜß]", re.UNICODE)


# --- Wording helpers --------------------------------------------------------------------------


def clock_words(value: datetime, tz: ZoneInfo) -> str:
    """ "14 Uhr 30" or "14 Uhr": the voice reads this naturally, "14:30" it may not."""
    local = value.astimezone(tz)
    return f"{local.hour} Uhr" if local.minute == 0 else f"{local.hour} Uhr {local.minute}"


def day_words(day: date, today: date) -> str:
    """ "heute", "morgen" or "Freitag, der 5. März"."""
    delta = (day - today).days
    if delta == 0:
        return "heute"
    if delta == 1:
        return "morgen"
    return f"{_WEEKDAYS[day.weekday()]}, der {day.day}. {_MONTHS[day.month - 1]}"


def spoken(text: str) -> str:
    """Make a text fit for the voice: times and dates written out, no abbreviations, no
    characters that are read aloud as symbols."""
    result = " ".join(text.split())
    for short, long in _ABBREVIATIONS:
        result = result.replace(short, long)
    result = _TIME.sub(
        lambda m: f"{int(m[1])} Uhr" if m[2] == "00" else f"{int(m[1])} Uhr {int(m[2])}", result
    )

    def _date(match: re.Match[str]) -> str:
        month = int(match[2])
        if not 1 <= month <= 12:
            return match[0]
        return f"{int(match[1])}. {_MONTHS[month - 1]} {match[3]}"

    result = _DATE.sub(_date, result)
    result = result.replace("%", " Prozent").replace("&", " und ").replace("/", " oder ")
    result = result.replace(":", ",").replace(";", ",").replace("–", "-")
    result = _SPOKEN_SAFE.sub(" ", result)
    return " ".join(result.split())


def fit(text: str, limit: int) -> str:
    """At most ``limit`` characters, cut at the end of a sentence if possible."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    window = text[:limit]
    end = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
    if end >= limit // 2:
        return window[: end + 1]
    return window[: limit - 3].rstrip(" ,.") + "..."


def _sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?" else text + "."


def _first_sentence(text: str) -> str:
    match = re.search(r"[.!?](\s|$)", text)
    return text[: match.end()].strip() if match else text


def _subject(lesson: LessonItem) -> str:
    return " und ".join(lesson.subject) or "Unterricht"


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _ordinal(index: int) -> str:
    return ("Erstens", "Zweitens", "Drittens", "Viertens", "Fünftens")[index]


# --- Result -----------------------------------------------------------------------------------


@dataclass
class Answer:
    """What the app speaks (``speech``), reads on request (``more``) and shows (card)."""

    speech: str
    title: str
    lines: list[str] = field(default_factory=list)
    target: Target = "feed"
    more: str | None = None


def _finish(answer: Answer) -> Answer:
    """One place makes every answer speakable and short enough."""
    lines = [fit(spoken(line), MAX_LINE) for line in answer.lines if line.strip()]
    more = fit(spoken(answer.more), MAX_MORE) if answer.more else None
    return Answer(
        speech=fit(spoken(answer.speech), MAX_SPEECH),
        title=fit(spoken(answer.title), 80),
        lines=lines[:MAX_CARD_LINES],
        target=answer.target,
        more=more,
    )


def _unavailable(names: Sequence[str]) -> str:
    if not names:
        return ""
    return " Nicht erreichbar war " + ", ".join(names) + "."


# --- Composers (pure) -------------------------------------------------------------------------


def compose_important(cards: Sequence[FeedCard], missing: Sequence[str]) -> Answer:
    """The three most important unread items of the feed order (urgency, important list,
    deadlines are already part of the order)."""
    unread = [c for c in cards if not c.read and c.kind in ("mail", "today", "news")]
    top = unread[:3]
    if not top:
        speech = "Im Moment gibt es nichts Wichtiges, das du noch nicht gesehen hast."
        return Answer(_sentence(speech) + _unavailable(missing), "Was ist wichtig", target="feed")
    parts = [
        f"{_ordinal(i)}, {_sentence(c.title)}"
        + (f" {_sentence(_first_sentence(c.text))}" if c.text else "")
        for i, c in enumerate(top)
    ]
    count = len(unread)
    head = "Das ist wichtig." if count <= 3 else f"Das sind die 3 wichtigsten von {count}."
    return Answer(
        " ".join([head, *parts]) + _unavailable(missing),
        "Was ist wichtig",
        [f"{c.title}: {c.text}" if c.text else c.title for c in top],
        "feed",
    )


def compose_day(
    *,
    label: Literal["heute", "morgen"],
    lessons: Sequence[LessonItem],
    events: Sequence[CalendarItem],
    mail_items: Sequence[str],
    deadlines: Sequence[str],
    tz: ZoneInfo,
    missing: Sequence[str],
) -> Answer:
    """Overview of one day: first lesson or appointment, cancellations, appointments, deadlines,
    mails with an action."""
    sentences: list[str] = []
    lines: list[str] = []
    held = [x for x in lessons if x.status != "cancelled"]
    cancelled = [x for x in lessons if x.status == "cancelled"]
    timed = [e for e in events if not e.all_day]
    starts: list[tuple[datetime, str]] = [(x.start, "Unterricht") for x in held]
    starts += [(e.start, "Termin") for e in timed]
    if starts:
        first = min(starts, key=lambda pair: pair[0])
        sentences.append(f"Der erste {first[1]} beginnt um {clock_words(first[0], tz)}.")
    if cancelled:
        names = ", ".join(sorted({_subject(x) for x in cancelled}))
        sentences.append(f"Es entfällt: {names}.")
        lines.append(f"Entfällt: {names}")
    if events:
        sentences.append(f"Du hast {_count(len(events), 'Termin', 'Termine')}.")
        for e in events[:3]:
            when = "ganztägig" if e.all_day else clock_words(e.start, tz)
            lines.append(f"{when}: {e.title}")
    if deadlines:
        sentences.append(f"{_count(len(deadlines), 'Frist steht', 'Fristen stehen')} an.")
        lines += [f"Frist: {d}" for d in deadlines[:2]]
    if mail_items:
        sentences.append(f"{_count(len(mail_items), 'Mail wartet', 'Mails warten')} auf dich.")
        lines += [f"Mail: {m}" for m in mail_items[:2]]
    if held:
        lines.insert(0, f"{len(held)} Stunden")
    if not sentences:
        sentences.append(f"Für {label} liegt nichts an.")
    title = "Tagesüberblick " + label
    return Answer(" ".join(sentences) + _unavailable(missing), title, lines, "calendar")


def compose_review(view: BriefingView | None, day: date, sections: Sequence[str]) -> Answer:
    """Short version of the evening briefing of today. Without one: a review from the data of
    the day (``sections`` are plain lines)."""
    if view is not None and view.kind == "evening" and view.day == day and view.overview:
        return Answer(view.overview, "Wie war dein Tag", list(sections), "briefing")
    if sections:
        speech = "Das war heute. " + " ".join(_sentence(s) for s in sections[:3])
        return Answer(speech, "Wie war dein Tag", list(sections), "feed")
    return Answer("Zu heute habe ich noch nichts für einen Rückblick.", "Wie war dein Tag")


def compose_whats_new(cards: Sequence[FeedCard], missing: Sequence[str]) -> Answer:
    unread = [c for c in cards if not c.read]
    if not unread:
        return Answer(
            "Es gibt nichts Neues." + _unavailable(missing), "Gibt es Neues", target="feed"
        )
    titles = [c.title for c in unread[:3]]
    speech = f"Es gibt {_count(len(unread), 'neue Karte', 'neue Karten')}. " + " ".join(
        _sentence(t) for t in titles
    )
    return Answer(speech + _unavailable(missing), "Gibt es Neues", titles, "feed")


def compose_briefing(view: BriefingView | None, wanted: BriefingChoice) -> Answer:
    """Overview of a briefing. The health part is never spoken here. ``more`` reads the
    sections for the follow-up question."""
    if view is None:
        what = {
            "latest": "ein Briefing",
            "morning": "ein Morgenbriefing",
            "break": "ein Pausenbriefing",
            "evening": "ein Abendbriefing",
        }[wanted]
        return Answer(f"Ich habe noch {what} für dich.", "Briefing", target="briefing")
    sections = [s for s in view.sections if s.key != "health"]
    names = {"morning": "Morgenbriefing", "break": "Pausenbriefing", "evening": "Abendbriefing"}
    title = names.get(view.kind, "Briefing")
    if view.overview:
        speech = view.overview
    elif sections:
        speech = f"Dein {title} hat {_count(len(sections), 'Abschnitt', 'Abschnitte')}. " + (
            ", ".join(s.title for s in sections) + "."
        )
    else:
        speech = f"Dein {title} ist leer."
    more = " ".join(_section_text(s) for s in sections) or None
    return Answer(
        speech + (" Soll ich mehr Details vorlesen?" if more else ""),
        title,
        [s.title for s in sections],
        "briefing",
        more,
    )


def _section_text(section: BriefingSection) -> str:
    parts = [f"{section.title}."]
    if section.summary:
        parts.append(_sentence(section.summary))
    parts += [_sentence(item.text) for item in section.items[:4]]
    return " ".join(parts)


def compose_news(cards: Sequence[FeedCard], topic: str | None, missing: Sequence[str]) -> Answer:
    articles = [c for c in cards if c.kind == "news"]
    if topic:
        key = normalize_topic(topic)
        articles = [
            c for c in articles if key in normalize_topic(c.title + " " + c.text + " " + c.reason)
        ]
    top = articles[:MAX_NEWS]
    title = f"Nachrichten zu {topic}" if topic else "Nachrichten"
    if not top:
        what = f"zu {topic} " if topic else ""
        return Answer(
            f"Es gibt gerade keine neuen Nachrichten {what}für dich." + _unavailable(missing),
            title,
            target="news",
        )
    speech = f"{_count(len(top), 'Meldung', 'Meldungen')}. " + " ".join(
        _sentence(c.title) + (" " + _sentence(_first_sentence(c.text)) if c.text else "")
        for c in top[:3]
    )
    return Answer(speech + _unavailable(missing), title, [c.title for c in top], "news")


def compose_timetable(
    lessons: Sequence[LessonItem], label: Literal["heute", "morgen"], tz: ZoneInfo
) -> Answer:
    title = f"Stundenplan {label}"
    if not lessons:
        return Answer(f"Für {label} gibt es keinen Unterricht.", title, target="timetable")
    held = [x for x in lessons if x.status != "cancelled"]
    cancelled = [x for x in lessons if x.status == "cancelled"]
    changed = [x for x in held if x.status != "normal"]
    sentences = []
    if held:
        first, last = min(held, key=lambda x: x.start), max(held, key=lambda x: x.end)
        sentences.append(
            f"{label.capitalize()} hast du {_count(len(held), 'Stunde', 'Stunden')}, "
            f"von {clock_words(first.start, tz)} bis {clock_words(last.end, tz)}."
        )
    for x in cancelled[:3]:
        sentences.append(f"{_subject(x)} um {clock_words(x.start, tz)} entfällt.")
    for x in changed[:3]:
        extra = f" in Raum {', '.join(x.rooms)}" if x.rooms else ""
        name = _subject(x)
        sentences.append(f"{name} um {clock_words(x.start, tz)} ist geändert{extra}.")
    if not cancelled and not changed:
        sentences.append("Es fällt nichts aus.")
    lines = [
        f"{clock_words(x.start, tz)}: {_subject(x)}"
        + (" (entfällt)" if x.status == "cancelled" else "")
        for x in lessons[:MAX_CARD_LINES]
    ]
    return Answer(" ".join(sentences), title, lines, "timetable")


def compose_next_event(
    lessons: Sequence[LessonItem],
    events: Sequence[CalendarItem],
    now: datetime,
    tz: ZoneInfo,
    today: date,
) -> Answer:
    """Next appointment or lesson with place and the time until then."""
    candidates: list[tuple[datetime, str, str | None]] = [
        (e.start, e.title, e.location) for e in events if not e.all_day and e.start >= now
    ]
    candidates += [
        (x.start, _subject(x), ", ".join(x.rooms) or None)
        for x in lessons
        if x.status != "cancelled" and x.start >= now
    ]
    if not candidates:
        return Answer(
            "In den nächsten Tagen steht kein Termin und keine Stunde an.",
            "Nächster Termin",
            target="calendar",
        )
    start, title, place = min(candidates, key=lambda c: c[0])
    minutes = max(0, int((start - now).total_seconds() // 60))
    if minutes < 60:
        until = f"in {_count(minutes, 'Minute', 'Minuten')}"
    elif minutes < 24 * 60:
        until = f"in {_count(minutes // 60, 'Stunde', 'Stunden')}"
    else:
        until = day_words(start.astimezone(tz).date(), today)
    where = f", Ort {place}" if place else ""
    speech = f"Als Nächstes {title} {until}, um {clock_words(start, tz)}{where}."
    return Answer(speech, "Nächster Termin", [f"{clock_words(start, tz)}: {title}"], "calendar")


def compose_deadlines(items: Sequence[str], missing: Sequence[str]) -> Answer:
    if not items:
        return Answer(
            f"In den nächsten {LOOKAHEAD_DAYS} Tagen steht keine Frist an." + _unavailable(missing),
            "Fristen",
            target="mail",
        )
    speech = (
        f"{_count(len(items), 'Frist', 'Fristen')} in den nächsten {LOOKAHEAD_DAYS} Tagen. "
        + " ".join(_sentence(i) for i in items[:3])
    )
    return Answer(speech + _unavailable(missing), "Fristen", list(items), "mail")


def compose_important_mails(items: Sequence[str], missing: Sequence[str]) -> Answer:
    if not items:
        return Answer(
            "Du hast keine wichtigen Mails." + _unavailable(missing),
            "Wichtige Mails",
            target="mail",
        )
    speech = f"Du hast {_count(len(items), 'wichtige Mail', 'wichtige Mails')}. " + " ".join(
        _sentence(i) for i in items[:3]
    )
    return Answer(speech + _unavailable(missing), "Wichtige Mails", list(items), "mail")


def compose_sorted_out(moved: int, senders: Sequence[str], questions: int) -> Answer:
    if moved == 0 and questions == 0:
        return Answer("Heute wurde nichts aussortiert.", "Aussortiert", target="mail")
    parts = [f"Heute wurde {_count(moved, 'Mail', 'Mails')} aussortiert."]
    if senders:
        parts.append("Am häufigsten von " + ", ".join(senders[:3]) + ".")
    if questions:
        parts.append(f"{_count(questions, 'Frage ist', 'Fragen sind')} noch offen.")
    return Answer(" ".join(parts), "Aussortiert", [*senders[:3]], "mail")


def compose_health(texts: Sequence[str], *, week: bool) -> Answer:
    """Only stored trend texts, no own interpretation and no diagnosis."""
    title = "Gesundheit diese Woche" if week else "Wie fit bin ich"
    if not texts:
        what = "in dieser Woche" if week else "für heute"
        return Answer(f"Dazu gibt es {what} keine neue Erkenntnis.", title, target="health")
    speech = " ".join(_sentence(t) for t in texts[: (3 if week else 2)])
    return Answer(speech, title, list(texts), "health")


def compose_status(report: StatusReport, now: datetime) -> Answer:
    """Like the status capsule: all fine, or which source is silent since when."""
    broken = [(s.source_key, s.last_sync) for s in report.sources if not s.online] + [
        (f"{x.metric} von {x.origin}", x.last_value_at) for x in report.sensors if not x.online
    ]
    if not broken:
        return Answer(
            "Alles in Ordnung. Der Server läuft und alle Quellen melden sich.",
            "Status",
            target="status",
        )
    parts = []
    for name, since in broken[:3]:
        label = name.replace(".", " ").replace("_", " ")
        if since is None:
            parts.append(f"{label} hat sich noch nie gemeldet")
        else:
            parts.append(f"{label} meldet sich {_since(since, now)} nicht")
    more = f" und {len(broken) - 3} weitere" if len(broken) > 3 else ""
    return Answer(
        "Der Server läuft, aber " + ", ".join(parts) + more + ".",
        "Status",
        [n.replace(".", " ").replace("_", " ") for n, _ in broken],
        "status",
    )


def _since(moment: datetime, now: datetime) -> str:
    assert moment is not None  # noqa: S101 - handled by the caller
    hours = int((now - moment).total_seconds() // 3600)
    if hours < 1:
        return "seit weniger als einer Stunde"
    if hours < 48:
        return f"seit {_count(hours, 'Stunde', 'Stunden')}"
    return f"seit {_count(hours // 24, 'Tag', 'Tagen')}".replace("1 Tag", "einem Tag")


# --- Gathering --------------------------------------------------------------------------------


async def _guard[T](
    session: AsyncSession, name: str, work: Awaitable[T], default: T, missing: list[str]
) -> T:
    """A failing source ends up in ``missing``; the session is usable again afterwards."""
    try:
        return await work
    except Exception as exc:  # noqa: BLE001 - one source must not silence the answer
        await session.rollback()
        logger.warning("assistant source %s failed: %s", name, type(exc).__name__)
        missing.append(name)
        return default


def _day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return start, start + timedelta(days=1)


async def _feed_cards(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    user_id: int,
    now: datetime,
) -> list[FeedCard]:
    page = await build_feed(session, encryptor, settings, user_id=user_id, now=now)
    # Health cards and the briefing card are no part of these answers.
    return [c for c in page.cards if c.kind not in ("insight", "briefing")]


def _mail_lines(items: Sequence[tuple[str, str | None]]) -> list[str]:
    return [f"{text}. {detail}" if detail else text for text, detail in items]


async def _mails(
    session: AsyncSession, encryptor: Encryptor, _settings: Settings, user_id: int, now: datetime
) -> list[MailInfo]:
    return await _recent_mails(session, encryptor, user_id=user_id, now=now)


def _mail_texts(mails: Sequence[MailInfo], settings: Settings, now: datetime) -> list[str]:
    section = mail_part(
        mails,
        now=now,
        new_days=settings.vanta_briefing_mail_days,
        count=settings.vanta_briefing_mail_count,
        sent_words=sent_folder_words(settings),
    )
    if section is None:
        return []
    return _mail_lines([(i.text, i.detail) for i in section.items])


def _deadline_texts(mails: Sequence[MailInfo], today: date, settings: Settings) -> list[str]:
    items = deadline_items(
        mails, today=today, days=LOOKAHEAD_DAYS, sent_words=sent_folder_words(settings)
    )
    return [f"{i.text}, {i.detail}" if i.detail else i.text for i in items]


async def _insight_texts(
    session: AsyncSession, encryptor: Encryptor, user_id: int, since: datetime, limit: int
) -> list[str]:
    rows = await session.scalars(
        select(Insight)
        .where(
            Insight.user_id == user_id,
            Insight.created_at >= since,
            Insight.kind != "sensor_missing",
        )
        .order_by(Insight.severity.desc(), Insight.created_at.desc(), Insight.id)
        .limit(limit)
    )
    return [read_text(encryptor, user_id, row.content) for row in rows]


async def answer(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    intent: Intent,
    now: datetime,
    kind: BriefingChoice = "latest",
    day: DayChoice = "today",
    topic: str | None = None,
) -> Answer:
    """Answer for one intent of one user (every query filters by ``user_id``)."""
    tz = ZoneInfo(settings.vanta_timezone)
    today = local_day(now, settings)
    missing: list[str] = []
    result = await _compose(
        session, encryptor, settings, user_id, intent, now, tz, today, missing, kind, day, topic
    )
    return _finish(result)


async def _compose(  # noqa: PLR0911, PLR0912 - one branch per intent keeps the mapping plain
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    user_id: int,
    intent: Intent,
    now: datetime,
    tz: ZoneInfo,
    today: date,
    missing: list[str],
    kind: BriefingChoice,
    day: DayChoice,
    topic: str | None,
) -> Answer:
    if intent in ("important", "whats_new", "news"):
        cards = await _guard(
            session,
            "der Newsfeed",
            _feed_cards(session, encryptor, settings, user_id, now),
            [],
            missing,
        )
        if intent == "important":
            return compose_important(cards, missing)
        if intent == "whats_new":
            return compose_whats_new(cards, missing)
        return compose_news(cards, topic, missing)
    if intent in ("today", "tomorrow"):
        label: Literal["heute", "morgen"] = "heute" if intent == "today" else "morgen"
        target_day = today if intent == "today" else today + timedelta(days=1)
        start, end = _day_bounds(target_day, tz)
        lessons = await _guard(
            session,
            "der Stundenplan",
            lessons_for_period(
                session, encryptor, user_id=user_id, start=target_day, end=target_day
            ),
            [],
            missing,
        )
        events = await _guard(
            session,
            "der Kalender",
            events_for_period(session, encryptor, user_id=user_id, start=start, end=end),
            [],
            missing,
        )
        mails = await _guard(
            session, "die Mails", _mails(session, encryptor, settings, user_id, now), [], missing
        )
        deadlines = [
            d for d in _deadline_texts(mails, today, settings) if intent == "today" or "morgen" in d
        ]
        mail_items = _mail_texts(mails, settings, now) if intent == "today" else []
        return compose_day(
            label=label,
            lessons=lessons,
            events=events,
            mail_items=mail_items,
            deadlines=deadlines,
            tz=tz,
            missing=missing,
        )
    if intent == "review":
        view = await _guard(
            session,
            "das Briefing",
            load_latest(
                session, encryptor, user_id=user_id, kind="evening", settings=settings, now=now
            ),
            None,
            missing,
        )
        sections: list[str] = []
        if view is not None:
            sections = [s.summary or s.title for s in view.sections if s.key != "health"]
        if view is None or view.day != today:
            mails = await _guard(
                session,
                "die Mails",
                _mails(session, encryptor, settings, user_id, now),
                [],
                missing,
            )
            start, end = _day_bounds(today, tz)
            events = await _guard(
                session,
                "der Kalender",
                events_for_period(session, encryptor, user_id=user_id, start=start, end=end),
                [],
                missing,
            )
            sections = []
            if events:
                sections.append(f"Du hattest {_count(len(events), 'Termin', 'Termine')}")
            todays = [m for m in mails if m.received_at >= start]
            if todays:
                sections.append(f"Es kamen {_count(len(todays), 'Mail', 'Mails')}")
            view = None
        return compose_review(view, today, sections)
    if intent == "briefing":
        wanted = None if kind == "latest" else kind
        view = await _guard(
            session,
            "das Briefing",
            load_latest(
                session, encryptor, user_id=user_id, kind=wanted, settings=settings, now=now
            ),
            None,
            missing,
        )
        result = compose_briefing(view, kind)
        if missing:
            result.speech += _unavailable(missing)
        return result
    if intent in ("timetable", "next_event"):
        target_day = (
            today if day == "today" or intent == "next_event" else today + timedelta(days=1)
        )
        end_day = today + timedelta(days=LOOKAHEAD_DAYS) if intent == "next_event" else target_day
        lessons = await _guard(
            session,
            "der Stundenplan",
            lessons_for_period(session, encryptor, user_id=user_id, start=target_day, end=end_day),
            [],
            missing,
        )
        if intent == "timetable":
            result = compose_timetable(lessons, "heute" if target_day == today else "morgen", tz)
            if missing:
                result.speech += _unavailable(missing)
            return result
        start, _ = _day_bounds(today, tz)
        events = await _guard(
            session,
            "der Kalender",
            events_for_period(
                session,
                encryptor,
                user_id=user_id,
                start=start,
                end=start + timedelta(days=LOOKAHEAD_DAYS + 1),
            ),
            [],
            missing,
        )
        result = compose_next_event(lessons, events, now, tz, today)
        if missing:
            result.speech += _unavailable(missing)
        return result
    if intent in ("deadlines", "important_mails"):
        mails = await _guard(
            session, "die Mails", _mails(session, encryptor, settings, user_id, now), [], missing
        )
        if intent == "deadlines":
            return compose_deadlines(_deadline_texts(mails, today, settings), missing)
        return compose_important_mails(_mail_texts(mails, settings, now), missing)
    if intent == "sorted_out":
        start, _ = _day_bounds(today, tz)
        moved = await _guard(
            session,
            "das Aussortieren",
            moved_count_since(session, user_id=user_id, since=start),
            0,
            missing,
        )
        questions = await _guard(
            session,
            "das Aussortieren",
            open_questions(session, encryptor, user_id=user_id, limit=20),
            [],
            missing,
        )
        # The log of moved mails holds no readable sender, so only counts are spoken.
        result = compose_sorted_out(moved, [], len(questions))
        if missing:
            result.speech += _unavailable(missing)
        return result
    if intent in ("fitness", "health_week"):
        week = intent == "health_week"
        since = now - timedelta(days=HEALTH_WEEK_DAYS if week else HEALTH_DAYS)
        texts = await _guard(
            session,
            "die Gesundheitsdaten",
            _insight_texts(session, encryptor, user_id, since, 5 if week else 3),
            [],
            missing,
        )
        result = compose_health(texts, week=week)
        if missing:
            result.speech += _unavailable(missing)
        return result
    # status
    report = await _guard(
        session,
        "der Status",
        collect_status(
            session,
            user_id=user_id,
            backup_marker_path=settings.vanta_backup_marker_path,
            sensor_expectations=load_expectations(settings.vanta_sensor_config_path),
            sensor_give_up_days=settings.sensor_give_up_days,
            now=now,
        ),
        None,
        missing,
    )
    if report is None:
        return Answer("Der Status ist gerade nicht lesbar.", "Status", target="status")
    return compose_status(report, now)
