"""Learned delivery times of the briefings (ROADMAP M5, section 7).

The delivery time of each briefing kind (morning, break, evening) follows when the user really
reads it: per user, kind and day type (weekday, weekend) the median reading time of a sliding
window, minus a lead, reached in small steps, inside a corridor around the start value and never
inside the quiet hours.

Rules that keep the learning calm and honest:

* Too few readings change nothing (the start value stays).
* A step is at most ``VANTA_DELIVERY_MAX_STEP_MINUTES`` and at most once per week.
* Days with an appointment or a lesson at the delivery time are left out of the estimate: a late
  reading there says "no time", not "no interest". (Unread briefings never count at all.)
* On a small share of days the time deviates a little (trial); the day is marked in the data.
* An own time of the user wins and pauses the learning of that kind (switch ``auto_adjust``).
* Only the times of briefings change. Urgent things (health, the important list, short-notice
  changes) do not go through the briefing times and are never delayed by this module.

Reading times come from the feedback table: ``briefing-<kind>-<yyyyMMddHHmm>`` is the local
notification (delivery time inside), ``briefing-view-<kind>-<yyyyMMdd>`` the first look at the
briefing in the app without a notification. Both with the reaction ``opened``.
"""

import hashlib
import logging
import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, get_args
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.db.models import (
    BriefingSchedule,
    CalendarEvent,
    DeliveryDay,
    DeliveryTime,
    Feedback,
    UntisLesson,
)
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_success

logger = logging.getLogger("vanta.briefing")

Kind = Literal["morning", "break", "evening"]
DayType = Literal["weekday", "weekend"]
SOURCE_KEY = "delivery_learning"
NAMES: dict[str, str] = {
    "morning": "Morgenbriefing",
    "break": "Pausenbriefing",
    "evening": "Abendbriefing",
}
GRID = 5  # minutes: times are rounded to this grid
STEP_PAUSE = timedelta(days=7)
# A reading later than this after the delivery is a glance on the way, not the reading time.
MAX_READ_DELAY = timedelta(hours=8)

_NOTIFICATION_ID = re.compile(r"^briefing-(morning|break|evening)-(\d{12})$")
_VIEW_ID = re.compile(r"^briefing-view-(morning|break|evening)-(\d{8})$")


def view_id(kind: str, day: date) -> str:
    """Feedback ID of the first look at a briefing in the app (the app sends it with ``opened``)."""
    return f"briefing-view-{kind}-{day:%Y%m%d}"


# --- Pure parts ----------------------------------------------------------------------------


def day_type(day: date) -> DayType:
    return "weekend" if day.weekday() >= 5 else "weekday"


def to_minutes(value: str) -> int:
    parsed = time.fromisoformat(value)
    return parsed.hour * 60 + parsed.minute


def to_text(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _snap(minutes: float) -> int:
    return int(round(minutes / GRID)) * GRID


@dataclass(frozen=True)
class Reading:
    """First opening of one briefing after its delivery."""

    kind: Kind
    day: date
    day_type: DayType
    read_minutes: int  # local minutes since midnight
    # An appointment or lesson covered the delivery time: no reading time to learn from.
    busy: bool = False
    explored: bool = False


def in_quiet(minutes: int, start: int, end: int) -> bool:
    """Quiet hours ``[start, end)`` in minutes of the day; a span may cross midnight."""
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def out_of_quiet(minutes: int, start: int, end: int) -> int:
    """The nearest time outside the quiet hours (the end itself is allowed, the start is not)."""
    if not in_quiet(minutes, start, end):
        return minutes
    last_before = (start - GRID) % 1440
    first_after = end % 1440

    def distance(target: int) -> int:
        diff = abs(target - minutes) % 1440
        return min(diff, 1440 - diff)

    return first_after if distance(first_after) <= distance(last_before) else last_before


def confine(minutes: int, start_value: int, settings: Settings) -> int:
    """Keep a time inside the corridor around the start value and outside the quiet hours.

    The start value itself may lie in the quiet hours (the user set it so): then nothing moves.
    """
    corridor = settings.vanta_delivery_corridor_minutes
    quiet = (to_minutes(settings.quiet_hours_start), to_minutes(settings.quiet_hours_end))
    low = max(0, start_value - corridor)
    high = min(1439, start_value + corridor)
    value = max(low, min(high, minutes))
    if in_quiet(value, *quiet):
        moved = out_of_quiet(value, *quiet)
        value = moved if low <= moved <= high else start_value
    return value


@dataclass(frozen=True)
class Proposal:
    window: str
    # ``changed``: the time moved. Otherwise it stayed (reason says why).
    changed: bool
    reason: str
    observations: int


def propose(
    kind: Kind,
    readings: Sequence[Reading],
    *,
    current: str,
    start_value: str,
    last_change: datetime | None,
    now: datetime,
    settings: Settings,
) -> Proposal:
    """New learned time from the readings of one kind and day type (pure, no database).

    ``current`` is the time in use (the start value as long as nothing was learned),
    ``start_value`` the one from the settings.
    """
    usable = [r.read_minutes for r in readings if not r.busy]
    busy = sum(1 for r in readings if r.busy)
    name = NAMES[kind]
    if len(usable) < settings.vanta_delivery_min_observations:
        return Proposal(
            current,
            False,
            f"Noch zu wenig Daten für das {name} ({len(usable)} von "
            f"{settings.vanta_delivery_min_observations} Lesezeiten), es bleibt bei {current}.",
            len(usable),
        )
    median = statistics.median(usable)
    habit = f"Du liest das {name} meist gegen {to_text(_snap(median))}"
    wanted = confine(
        _snap(median - settings.vanta_delivery_lead_minutes), to_minutes(start_value), settings
    )
    here = to_minutes(current)
    if abs(wanted - here) < GRID:
        return Proposal(current, False, f"{habit}, die Zeit {current} passt.", len(usable))
    if last_change is not None and now - last_change < STEP_PAUSE:
        return Proposal(
            current,
            False,
            f"{habit}, die Zeit ändert sich höchstens einmal pro Woche.",
            len(usable),
        )
    step = settings.vanta_delivery_max_step_minutes
    moved = here + max(-step, min(step, wanted - here))
    moved = confine(_snap(moved), to_minutes(start_value), settings)
    if moved == here:
        return Proposal(
            current, False, f"{habit}, weiter geht es nicht (Korridor, Ruhezeit).", len(usable)
        )
    note = f" ({busy} Tage mit Termin zur Zustellzeit nicht gezählt)" if busy else ""
    return Proposal(
        to_text(moved),
        True,
        f"{habit}, die Zeit wandert von {current} zu {to_text(moved)}{note}.",
        len(usable),
    )


def exploration(
    user_id: int, kind: Kind, day: date, learned: str, start_value: str, settings: Settings
) -> tuple[str, int]:
    """(time of the day, offset in minutes). Offset 0 means no trial on this day.

    The draw is a hash of user, kind and day, so repeating the nightly run gives the same answer.
    """
    digest = hashlib.sha256(f"vanta-explore|{user_id}|{kind}|{day.isoformat()}".encode()).digest()
    draw = int.from_bytes(digest[:4], "big") / 2**32
    if draw >= settings.vanta_delivery_explore_share:
        return learned, 0
    sign = 1 if digest[4] % 2 == 0 else -1
    here = to_minutes(learned)
    trial = confine(
        _snap(here + sign * settings.vanta_delivery_explore_minutes),
        to_minutes(start_value),
        settings,
    )
    if trial == here:
        return learned, 0
    return to_text(trial), trial - here


def shifted_cutoff(base_window: str, base_cutoff: str | None, window: str) -> str | None:
    """The cut-off moves with the window by the same distance (kept before the window)."""
    if base_cutoff is None:
        return None
    moved = to_minutes(base_cutoff) + to_minutes(window) - to_minutes(base_window)
    moved = max(0, moved)
    return to_text(moved) if moved < to_minutes(window) else base_cutoff


# --- Readings from the database --------------------------------------------------------------


def _parse_reading(
    message_id: str, given_at: datetime, tz: ZoneInfo
) -> tuple[Kind, date, datetime | None] | None:
    """(kind, day, delivery time or ``None``) of a feedback ID, or ``None`` for other IDs."""
    if match := _NOTIFICATION_ID.match(message_id):
        try:
            delivered = datetime.strptime(match.group(2), "%Y%m%d%H%M").replace(tzinfo=tz)
        except ValueError:
            return None
        return match.group(1), delivered.date(), delivered  # type: ignore[return-value]
    if match := _VIEW_ID.match(message_id):
        try:
            day = datetime.strptime(match.group(2), "%Y%m%d").date()
        except ValueError:
            return None
        return match.group(1), day, None  # type: ignore[return-value]
    return None


async def _busy(
    session: AsyncSession, *, user_id: int, start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """Appointments (not all-day) and lessons (not cancelled) in the period: times only."""
    events = await session.execute(
        select(CalendarEvent.starts_at, CalendarEvent.ends_at).where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.deleted_at.is_(None),
            CalendarEvent.all_day.is_(False),
            CalendarEvent.starts_at < end,
            CalendarEvent.ends_at > start,
        )
    )
    lessons = await session.execute(
        select(UntisLesson.starts_at, UntisLesson.ends_at).where(
            UntisLesson.user_id == user_id,
            UntisLesson.deleted_at.is_(None),
            UntisLesson.status != "cancelled",
            UntisLesson.starts_at < end,
            UntisLesson.ends_at > start,
        )
    )
    return [(a, b) for a, b in [*events.all(), *lessons.all()]]


async def collect_readings(
    session: AsyncSession, settings: Settings, *, user_id: int, now: datetime
) -> list[Reading]:
    """First opening per kind and day within the learning window (own user only)."""
    tz = ZoneInfo(settings.vanta_timezone)
    since = now - timedelta(days=settings.vanta_delivery_learning_days)
    rows = (
        await session.execute(
            select(Feedback.message_id, Feedback.given_at).where(
                Feedback.user_id == user_id,
                Feedback.reaction == "opened",
                Feedback.given_at >= since,
                Feedback.given_at <= now,
                or_(
                    Feedback.message_id.like("briefing-morning-%"),
                    Feedback.message_id.like("briefing-break-%"),
                    Feedback.message_id.like("briefing-evening-%"),
                    Feedback.message_id.like("briefing-view-%"),
                ),
            )
        )
    ).all()
    planned = {
        (d.kind, d.day): d
        for d in await session.scalars(
            select(DeliveryDay).where(
                DeliveryDay.user_id == user_id, DeliveryDay.day >= since.date() - timedelta(days=1)
            )
        )
    }
    # Earliest opening per kind and day wins; a delivery time from a notification is kept.
    first: dict[tuple[Kind, date], tuple[datetime, datetime | None]] = {}
    for message_id, given_at in rows:
        parsed = _parse_reading(message_id, given_at, tz)
        if parsed is None:
            continue
        kind, day, delivered = parsed
        key = (kind, day)
        known = first.get(key)
        if known is None or given_at < known[0]:
            first[key] = (given_at, delivered or (known[1] if known else None))
        elif delivered is not None and known[1] is None:
            first[key] = (known[0], delivered)
    if not first:
        return []
    busy = await _busy(
        session, user_id=user_id, start=since - timedelta(days=1), end=now + timedelta(days=1)
    )
    readings: list[Reading] = []
    for (kind, day), (opened, delivered) in sorted(first.items(), key=lambda i: i[0][1]):
        plan = planned.get((kind, day))
        if delivered is None and plan is not None:
            delivered = datetime.combine(day, time.fromisoformat(plan.window_time), tz)
        local = opened.astimezone(tz)
        if local.date() != day:
            continue
        if delivered is not None and not (timedelta(0) <= opened - delivered <= MAX_READ_DELAY):
            continue
        covered = delivered is not None and any(a <= delivered < b for a, b in busy)
        readings.append(
            Reading(
                kind=kind,
                day=day,
                day_type=day_type(day),
                read_minutes=local.hour * 60 + local.minute,
                busy=covered,
                explored=bool(plan and plan.explored),
            )
        )
    return readings


# --- Switch and reset ---------------------------------------------------------------------------


async def reset_learning(session: AsyncSession, *, user_id: int, kind: Kind) -> None:
    """Forget what was learned for one kind (an own time replaces it)."""
    await session.execute(
        delete(DeliveryTime).where(DeliveryTime.user_id == user_id, DeliveryTime.kind == kind)
    )
    await session.execute(
        delete(DeliveryDay).where(
            DeliveryDay.user_id == user_id,
            DeliveryDay.kind == kind,
            DeliveryDay.day >= datetime.now(UTC).date() - timedelta(days=1),
        )
    )


async def set_auto_adjust_switch(
    session: AsyncSession, *, user_id: int, kind: Kind, enabled: bool
) -> None:
    """Switch "adjust time automatically". Off pauses the learning (the learned time is kept
    unused). On drops an own window time, so the learned time takes over again."""
    values: dict[str, object] = {"auto_adjust": enabled, "updated_at": datetime.now(UTC)}
    if enabled:
        values["window_time"] = None
        values["cutoff_time"] = None
    await session.execute(
        insert(BriefingSchedule)
        .values(user_id=user_id, kind=kind, **values)
        .on_conflict_do_update(index_elements=["user_id", "kind"], set_=values)
    )


# --- Nightly run -------------------------------------------------------------------------------


def default_window(settings: Settings, kind: Kind) -> str:
    return {
        "morning": settings.vanta_briefing_window,
        "break": settings.vanta_briefing_break_window,
        "evening": settings.vanta_briefing_evening_window,
    }[kind]


@dataclass
class LearnResult:
    changed: int = 0
    kept: int = 0
    skipped: int = 0  # kinds with a manual time or the switch off


async def learn_user(
    session: AsyncSession, settings: Settings, *, user_id: int, now: datetime
) -> LearnResult:
    """One nightly run for one user: learn the times, plan today and tomorrow (idempotent)."""
    result = LearnResult()
    tz = ZoneInfo(settings.vanta_timezone)
    today = now.astimezone(tz).date()
    schedules = {
        s.kind: s
        for s in await session.scalars(
            select(BriefingSchedule).where(BriefingSchedule.user_id == user_id)
        )
    }
    stored = {
        (t.kind, t.day_type): t
        for t in await session.scalars(select(DeliveryTime).where(DeliveryTime.user_id == user_id))
    }
    current = {key: row.window_time for key, row in stored.items()}
    readings = await collect_readings(session, settings, user_id=user_id, now=now)
    for kind in get_args(Kind):
        own = schedules.get(kind)
        if own is not None and (not own.auto_adjust or own.window_time is not None):
            result.skipped += 1
            continue
        start_value = default_window(settings, kind)
        for kind_day_type in get_args(DayType):
            row = stored.get((kind, kind_day_type))
            proposal = propose(
                kind,
                [r for r in readings if r.kind == kind and r.day_type == kind_day_type],
                current=row.window_time if row else start_value,
                start_value=start_value,
                last_change=row.changed_at if row else None,
                now=now,
                settings=settings,
            )
            if row is None and not proposal.changed and proposal.observations == 0:
                # Nothing learned and nothing seen: keep the table free of start value copies.
                result.kept += 1
                continue
            changed_at = now if proposal.changed else (row.changed_at if row else None)
            # "Why now?" names the last change; a quiet night does not overwrite it.
            keep_reason = not proposal.changed and row is not None and row.changed_at is not None
            values = {
                "window_time": proposal.window,
                "reason": (row.reason if keep_reason and row else proposal.reason)[:200],
                "observations": proposal.observations,
                "changed_at": changed_at,
                "updated_at": now,
            }
            await session.execute(
                insert(DeliveryTime)
                .values(user_id=user_id, kind=kind, day_type=kind_day_type, **values)
                .on_conflict_do_update(index_elements=["user_id", "kind", "day_type"], set_=values)
            )
            current[(kind, kind_day_type)] = proposal.window
            result.changed += 1 if proposal.changed else 0
            result.kept += 0 if proposal.changed else 1
        for offset in (0, 1):
            day = today + timedelta(days=offset)
            kind_type = day_type(day)
            base = current.get((kind, kind_type), start_value)
            window, delta = exploration(user_id, kind, day, base, start_value, settings)
            await session.execute(
                insert(DeliveryDay)
                .values(
                    user_id=user_id,
                    kind=kind,
                    day=day,
                    window_time=window,
                    explored=delta != 0,
                    offset_minutes=delta,
                )
                .on_conflict_do_nothing(index_elements=["user_id", "kind", "day"])
            )
    return result


async def run_nightly(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    user_ids: Sequence[int],
    now: datetime | None = None,
) -> dict[int, LearnResult]:
    """Learning run for all users. A failing user is logged and skipped. Reports to monitoring."""
    moment = now or datetime.now(UTC)
    results: dict[int, LearnResult] = {}
    for user_id in user_ids:
        try:
            async with factory() as session:
                results[user_id] = await learn_user(session, settings, user_id=user_id, now=moment)
                await session.commit()
            async with factory() as session:
                await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
                await report_success(session, user_id=user_id, source_key=SOURCE_KEY)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - one user must not stop the others
            logger.error("delivery learning for user %s failed: %s", user_id, type(exc).__name__)
    return results
