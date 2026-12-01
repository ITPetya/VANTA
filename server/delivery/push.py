"""Push delivery through a self hosted ntfy server (see docs/PUSH.md).

Rules:

* Texts are neutral and fixed per kind. Nothing from mails, timetables or health data ever
  goes into a push text; details are only shown inside VANTA.
* Daily budget and quiet hours apply, except for real urgency and the test message.
* Every decision is logged in ``push_deliveries`` (class of message only, no text).
* A failing ntfy server blocks nothing: the error is logged and the caller carries on. The
  local notification of the app stays the fallback.
"""

import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings
from server.db.models import ImportantAlert, PushDelivery, PushTopic
from server.processing.delivery_times import in_quiet

logger = logging.getLogger("vanta.push")

Kind = Literal["important_mail", "timetable_change", "health_outlier", "test"]
Status = Literal["sent", "failed", "skipped_budget", "skipped_quiet", "not_configured"]

# Fixed texts: (title, message). Deliberately free of any content.
TEXTS: dict[str, tuple[str, str]] = {
    "important_mail": ("VANTA", "Neue wichtige Mail"),
    "timetable_change": ("VANTA", "Stundenplan geändert"),
    "health_outlier": ("VANTA", "Neue Auffälligkeit"),
    "test": ("VANTA", "Testmitteilung"),
}
# ntfy priorities: 4 "high" is the class "Sofort"; real urgency uses 5 "max".
PRIORITY_NOW = 4
PRIORITY_URGENT = 5
# Alerts older than this are no longer pushed (a long outage of ntfy, a restart).
ALERT_PUSH_MAX_AGE = timedelta(hours=1)
# Minimum gap between two test messages of one user.
TEST_MIN_GAP = timedelta(seconds=30)


@dataclass(frozen=True)
class Decision:
    send: bool
    status: Status


def configured(settings: Settings) -> bool:
    """Push needs the internal address and the write token."""
    token = settings.ntfy_publish_token
    return bool(settings.ntfy_url and token is not None and token.get_secret_value())


def _minutes(value: str) -> int:
    parsed = time.fromisoformat(value)
    return parsed.hour * 60 + parsed.minute


def decide(
    *,
    sent_today: int,
    budget: int,
    local_minutes: int,
    quiet_start: int,
    quiet_end: int,
    urgent: bool,
    is_test: bool = False,
) -> Decision:
    """Budget and quiet hours. Real urgency and the test message are exempt from both."""
    if urgent or is_test:
        return Decision(True, "sent")
    if in_quiet(local_minutes, quiet_start, quiet_end):
        return Decision(False, "skipped_quiet")
    if sent_today >= budget:
        return Decision(False, "skipped_budget")
    return Decision(True, "sent")


def start_of_local_day(now: datetime, tz_name: str) -> datetime:
    tz = ZoneInfo(tz_name)
    local = now.astimezone(tz)
    return datetime.combine(local.date(), time.min, tzinfo=tz).astimezone(UTC)


async def topic_for(session: AsyncSession, *, user_id: int) -> str:
    """The user's topic; created with a random name on first use. The caller commits."""
    await session.execute(
        insert(PushTopic)
        .values(user_id=user_id, topic="vanta-" + secrets.token_urlsafe(24))
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    topic = await session.scalar(select(PushTopic.topic).where(PushTopic.user_id == user_id))
    assert topic is not None  # noqa: S101 - the insert above guarantees the row
    return topic


async def _sent_today(session: AsyncSession, *, user_id: int, since: datetime) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(PushDelivery)
        .where(
            PushDelivery.user_id == user_id,
            PushDelivery.status == "sent",
            PushDelivery.kind != "test",
            PushDelivery.created_at >= since,
        )
    )
    return int(count or 0)


async def recent_test(session: AsyncSession, *, user_id: int, now: datetime) -> bool:
    """True if a test message went out a moment ago (protects against button mashing)."""
    found = await session.scalar(
        select(func.count())
        .select_from(PushDelivery)
        .where(
            PushDelivery.user_id == user_id,
            PushDelivery.kind == "test",
            PushDelivery.created_at > now - TEST_MIN_GAP,
        )
    )
    return bool(found)


async def _publish(
    settings: Settings,
    *,
    topic: str,
    kind: str,
    urgent: bool,
    transport: httpx.AsyncBaseTransport | None,
) -> bool:
    """Publish one message. Never raises; the log holds the error type only, never the token."""
    title, message = TEXTS[kind]
    token = settings.ntfy_publish_token
    assert token is not None  # noqa: S101 - checked by configured()
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": PRIORITY_URGENT if urgent else PRIORITY_NOW,
        "click": settings.ntfy_click_url,
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.ntfy_timeout_seconds, transport=transport
        ) as client:
            response = await client.post(
                settings.ntfy_url,
                json=payload,
                headers={"Authorization": f"Bearer {token.get_secret_value()}"},
            )
        if response.status_code // 100 != 2:
            logger.error("ntfy answered with status %s", response.status_code)
            return False
    except httpx.HTTPError as exc:
        logger.error("ntfy not reachable: %s", type(exc).__name__)
        return False
    return True


async def deliver(
    session: AsyncSession,
    settings: Settings,
    *,
    user_id: int,
    kind: Kind,
    urgent: bool = False,
    now: datetime | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Status:
    """Decide, publish and log one push. Returns the status; never raises for ntfy problems.
    The caller commits."""
    current = now or datetime.now(UTC)
    status: Status
    if not configured(settings):
        status = "not_configured"
    else:
        local = current.astimezone(ZoneInfo(settings.vanta_timezone))
        decision = decide(
            sent_today=await _sent_today(
                session,
                user_id=user_id,
                since=start_of_local_day(current, settings.vanta_timezone),
            ),
            budget=settings.push_budget_per_day,
            local_minutes=local.hour * 60 + local.minute,
            quiet_start=_minutes(settings.quiet_hours_start),
            quiet_end=_minutes(settings.quiet_hours_end),
            urgent=urgent,
            is_test=kind == "test",
        )
        status = decision.status
        if decision.send:
            topic = await topic_for(session, user_id=user_id)
            ok = await _publish(
                settings, topic=topic, kind=kind, urgent=urgent, transport=transport
            )
            status = "sent" if ok else "failed"
    session.add(
        PushDelivery(user_id=user_id, kind=kind, urgent=urgent, status=status, created_at=current)
    )
    await session.flush()
    return status


async def dispatch_important_alerts(
    session: AsyncSession,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Push the open alerts of the important list (one push per mail, repeating is harmless
    because handled alerts carry ``pushed_at``). Returns the number of pushes sent.
    A failed attempt stays open and is tried again until the alert is too old."""
    current = now or datetime.now(UTC)
    rows = (
        await session.scalars(
            select(ImportantAlert)
            .where(
                ImportantAlert.user_id == user_id,
                ImportantAlert.pushed_at.is_(None),
                ImportantAlert.created_at > current - ALERT_PUSH_MAX_AGE,
            )
            .order_by(ImportantAlert.created_at)
        )
    ).all()
    sent = 0
    for alert in rows:
        status = await deliver(
            session,
            settings,
            user_id=user_id,
            kind="important_mail",
            now=current,
            transport=transport,
        )
        if status == "sent":
            sent += 1
        if status != "failed":
            await session.execute(
                update(ImportantAlert)
                .where(
                    ImportantAlert.user_id == user_id,
                    ImportantAlert.mail_id == alert.mail_id,
                )
                .values(pushed_at=current)
            )
        await session.commit()
        if status == "failed":
            # ntfy is down: do not hammer it with every open alert in this run.
            break
    return sent
