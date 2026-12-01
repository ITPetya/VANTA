"""Weekly long-term view across sources: health series against the context (docs/LANGZEITTRENDS.md).

Local statistics only, no model, nothing leaves the server. Health data is level 3: the result
is stored like every other finding (``insights``, encrypted with the health key) and the
module deliberately imports no model client.

What is compared: per calendar week (Monday to Sunday, local time) the mean of a health series
and one context figure (evening appointments, hours of appointments, school days, mail
volume). Weeks above the median of the context figure are compared with the others.

A hint is only made when

* at least ``MIN_WEEKS`` weeks have both values, each week with ``MIN_DAYS_PER_WEEK`` days of
  health data,
* both groups have at least ``MIN_GROUP`` weeks,
* the difference of the group means is at least ``MIN_EFFECT`` standard deviations of the
  weekly means.

The wording is careful on purpose: it says what was seen in the data and states that it is
neither a cause nor a diagnosis. Repeating the run changes nothing (the same hint is not
reported again within ``REPEAT_DAYS``).
"""

import json
import logging
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import CalendarEvent, Insight, MailMessage, UntisLesson
from server.processing.trends import (
    HEALTH_LEVEL,
    Series,
    _load_rows,
    _num,
    make_plans,
)

logger = logging.getLogger("vanta.context_trends")

KIND = "context"
HISTORY_WEEKS = 26
MIN_WEEKS = 8
MIN_DAYS_PER_WEEK = 5
MIN_GROUP = 3
MIN_EFFECT = 0.5
REPEAT_DAYS = 28
MAX_PER_RUN = 2
EVENING_HOUR = 18
DISCLAIMER = "Das ist nur ein Zusammenhang in deinen Daten, keine Ursache und keine Diagnose."


@dataclass(frozen=True)
class Context:
    key: str
    # "in Wochen mit ..."
    label: str


CONTEXTS: tuple[Context, ...] = (
    Context("evening_events", "vielen Abendterminen"),
    Context("busy_hours", "viel Terminzeit"),
    Context("school_days", "vielen Unterrichtstagen"),
    Context("mail_volume", "viel Mailaufkommen"),
)


@dataclass(frozen=True)
class Comparison:
    high_mean: float
    low_mean: float
    high_weeks: int
    low_weeks: int
    effect: float

    @property
    def higher(self) -> bool:
        return self.high_mean > self.low_mean


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def weekly_means(values: Mapping[date, float], weeks: Sequence[date]) -> dict[date, float]:
    """Mean per week, only weeks with at least ``MIN_DAYS_PER_WEEK`` days of values."""
    wanted = set(weeks)
    per_week: dict[date, list[float]] = defaultdict(list)
    for day, value in values.items():
        start = week_start(day)
        if start in wanted:
            per_week[start].append(value)
    return {w: statistics.fmean(v) for w, v in per_week.items() if len(v) >= MIN_DAYS_PER_WEEK}


def compare(context: Mapping[date, float], health: Mapping[date, float]) -> Comparison | None:
    """Weeks with a high context figure against the others. ``None`` without enough data or
    without a clear difference."""
    weeks = sorted(set(context) & set(health))
    if len(weeks) < MIN_WEEKS:
        return None
    threshold = statistics.median(context[w] for w in weeks)
    high = [health[w] for w in weeks if context[w] > threshold]
    low = [health[w] for w in weeks if context[w] <= threshold]
    if len(high) < MIN_GROUP or len(low) < MIN_GROUP:
        return None
    spread = statistics.pstdev(health[w] for w in weeks)
    if spread <= 0:
        return None
    effect = abs(statistics.fmean(high) - statistics.fmean(low)) / spread
    if effect < MIN_EFFECT:
        return None
    return Comparison(statistics.fmean(high), statistics.fmean(low), len(high), len(low), effect)


def describe(series: Series, context: Context, found: Comparison) -> str:
    word = "höher" if found.higher else "niedriger"
    unit = f" {series.unit}" if series.unit else ""
    return (
        f"In Wochen mit {context.label} war dein {series.label} im Schnitt {word} "
        f"({_num(series, found.high_mean)} statt {_num(series, found.low_mean)}{unit}, "
        f"{found.high_weeks + found.low_weeks} Wochen verglichen). {DISCLAIMER}"
    )


async def _context_weeks(
    session: AsyncSession, *, user_id: int, first: date, last: date, tz: ZoneInfo
) -> dict[str, dict[date, float]]:
    """Context figures per week (every query filters by the user)."""
    start = datetime.combine(first, time.min, tz)
    end = datetime.combine(last + timedelta(days=1), time.min, tz)
    weeks = [first + timedelta(weeks=i) for i in range((last - first).days // 7 + 1)]
    result: dict[str, dict[date, float]] = {c.key: dict.fromkeys(weeks, 0.0) for c in CONTEXTS}
    events = await session.execute(
        select(CalendarEvent.starts_at, CalendarEvent.ends_at, CalendarEvent.all_day).where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.deleted_at.is_(None),
            CalendarEvent.starts_at >= start,
            CalendarEvent.starts_at < end,
        )
    )
    for starts_at, ends_at, all_day in events:
        local = starts_at.astimezone(tz)
        week = week_start(local.date())
        if all_day:
            continue
        if local.hour >= EVENING_HOUR:
            result["evening_events"][week] += 1
        result["busy_hours"][week] += max(0.0, (ends_at - starts_at).total_seconds() / 3600)
    lesson_days = await session.execute(
        select(UntisLesson.lesson_date)
        .where(
            UntisLesson.user_id == user_id,
            UntisLesson.deleted_at.is_(None),
            UntisLesson.lesson_date >= first,
            UntisLesson.lesson_date <= last,
        )
        .distinct()
    )
    for (day,) in lesson_days:
        result["school_days"][week_start(day)] += 1
    mails = await session.execute(
        select(func.date(MailMessage.sent_at), func.count())
        .where(
            MailMessage.user_id == user_id,
            MailMessage.sent_at >= start,
            MailMessage.sent_at < end,
        )
        .group_by(func.date(MailMessage.sent_at))
    )
    for day, count in mails:
        result["mail_volume"][week_start(day)] += count
    return result


async def analyse_context(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
) -> int:
    """Look at the last weeks and store new hints. Returns the number of new hints."""
    now = now or datetime.now(UTC)
    tz = ZoneInfo(settings.vanta_timezone)
    today = now.astimezone(tz).date()
    last_week = week_start(today) - timedelta(weeks=1)
    first_week = last_week - timedelta(weeks=HISTORY_WEEKS - 1)
    weeks = [first_week + timedelta(weeks=i) for i in range(HISTORY_WEEKS)]
    rows = await _load_rows(
        session,
        user_id=user_id,
        since=datetime.combine(first_week, time.min, tz),
        until=datetime.combine(last_week + timedelta(days=7), time.min, tz),
    )
    plans = [p for p in make_plans(rows, tz, settings) if not p.skip]
    if not plans:
        return 0
    context = await _context_weeks(
        session, user_id=user_id, first=first_week, last=last_week, tz=tz
    )
    found: list[tuple[float, Series, str, Context, Comparison]] = []
    for plan in plans:
        health = weekly_means(plan.values, weeks)
        for ctx in CONTEXTS:
            result = compare(context[ctx.key], health)
            if result is not None:
                found.append((result.effect, plan.series, plan.origin, ctx, result))
    found.sort(key=lambda item: -item[0])
    created = 0
    for _effect, series, origin, ctx, result in found[:MAX_PER_RUN]:
        metric = f"{series.key}:{ctx.key}"[:50]
        recent = await session.scalar(
            select(Insight.id)
            .where(
                Insight.user_id == user_id,
                Insight.kind == KIND,
                Insight.metric == metric,
                Insight.origin == origin,
                Insight.created_at >= now - timedelta(days=REPEAT_DAYS),
            )
            .limit(1)
        )
        if recent is not None:
            continue
        content = json.dumps(
            {
                "text": describe(series, ctx, result),
                "value": round(result.high_mean, 3),
                "baseline": round(result.low_mean, 3),
            },
            ensure_ascii=False,
        ).encode()
        inserted = await session.scalar(
            insert(Insight)
            .values(
                user_id=user_id,
                id=uuid4(),
                kind=KIND,
                metric=metric,
                origin=origin,
                period_start=first_week,
                period_end=last_week + timedelta(days=6),
                severity=1,
                content=encryptor.encrypt(user_id, HEALTH_LEVEL, content),
            )
            .on_conflict_do_nothing()
            .returning(Insight.id)
        )
        if inserted is not None:
            created += 1
    return created
