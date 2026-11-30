"""Server commands for the morning briefing (see docs/BRIEFING.md).

python -m server.processing.briefing_cli once     compose now or check an existing one
python -m server.processing.briefing_cli run      scheduled run (loop, times from .env)
python -m server.processing.briefing_cli status   today's briefing (no model call)
python -m server.processing.briefing_cli preview  tomorrow's briefing from what is known now
                                                   (--day YYYY-MM-DD, --no-ai), stores nothing

No public port. Output never contains content.
"""

import argparse
import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.models import Briefing
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.processing import briefing

logger = logging.getLogger("vanta.briefing")

TICK_SECONDS = 60


async def once(settings: Settings) -> None:
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> briefing.ComposeResult:
        # An existing briefing is checked for freshness, a missing one is composed.
        return await briefing.compose(factory, encryptor, settings, user_id=user_id, refresh=True)

    results = await for_each_user(user_ids, one, logger, "Briefing")
    for user_id, result in results.items():
        print(f"Nutzer {user_id}: Briefing {briefing.describe(result)}")
        if result.unavailable_until is not None:
            print(f"KI nicht verfügbar bis {result.unavailable_until.isoformat()}")


async def status(settings: Settings) -> None:
    factory = get_session_factory()
    async with factory() as session:
        user_ids = await all_user_ids(session)
        day = briefing.local_day(datetime.now(UTC), settings)
        compose_at, check_at, window = briefing.window_times(day, settings)
        print(
            f"Zeitfenster {window:%H:%M}, Zusammenstellung {compose_at:%H:%M}, "
            f"Aktualitätscheck {check_at:%H:%M} (Ortszeit)"
        )
        for user_id in user_ids:
            row = await session.scalar(
                select(Briefing).where(
                    Briefing.user_id == user_id,
                    Briefing.kind == briefing.KIND,
                    Briefing.briefing_date == day,
                )
            )
            if row is None:
                print(f"Nutzer {user_id}: heute noch kein Briefing")
            else:
                checked = row.checked_at.isoformat() if row.checked_at else "noch nie"
                print(
                    f"Nutzer {user_id}: Briefing von heute ({row.composed_with}), "
                    f"erstellt {row.generated_at.isoformat()}, geprüft {checked}"
                )


async def show_preview(settings: Settings, day: date | None, with_overview: bool) -> None:
    """Prints the briefing of ``day`` (default tomorrow) on the server console only."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    target = day or briefing.local_day(datetime.now(UTC), settings) + timedelta(days=1)
    tz = ZoneInfo(settings.vanta_timezone)
    async with factory() as session:
        user_ids = await all_user_ids(session)
    for user_id in user_ids:
        result = await briefing.preview(
            factory, encryptor, settings, user_id=user_id, day=target, with_overview=with_overview
        )
        print(
            f"=== Nutzer {user_id}: Vorschau Morgenbriefing {target:%d.%m.%Y} "
            f"(Stand jetzt, berechnet für {result.at.astimezone(tz):%H:%M}) ==="
        )
        if result.overview:
            print(f"\n{result.overview}")
        elif with_overview:
            print("\n(Keine KI-Übersicht, das Briefing käme als Liste.)")
        sections = list(result.sections) + ([result.health] if result.health else [])
        for section in sections:
            print(f"\n## {section.title}")
            if section.summary:
                print(section.summary)
            for item in section.items:
                when = f"{item.at.astimezone(tz):%H:%M} " if item.at else ""
                flag = " [!]" if item.flag != "normal" else ""
                print(f"- {when}{item.text}{flag}")
                if item.detail:
                    print(f"  {item.detail}")
                if item.reason:
                    print(f"  Warum: {item.reason}")
        if not sections:
            print("\n(Keine Abschnitte: aus den Quellen kam nichts für diesen Tag.)")
        if result.failed:
            print(f"\nNicht lesbar: {', '.join(result.failed)}")


async def run_forever(settings: Settings) -> None:
    """Compose from the compose time on, check once shortly before the window. Without model
    access the briefing is made as a list; it is not retried later for a text (the check
    before the window asks again only if the parts changed)."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    while True:
        now = datetime.now(UTC)
        try:
            async with factory() as session:
                user_ids = await all_user_ids(session)
        except Exception as exc:  # noqa: BLE001 - next tick retries
            logger.error("briefing: users not readable: %s", type(exc).__name__)
            user_ids = []

        async def tick(user_id: int, now: datetime = now) -> None:
            async with factory() as session:
                action = await briefing.due(session, settings, user_id=user_id, now=now)
            if action is None:
                return
            result = await briefing.compose(
                factory, encryptor, settings, user_id=user_id, refresh=action == "check"
            )
            logger.info("briefing (%s): %s", action, briefing.describe(result))

        await for_each_user(user_ids, tick, logger, "Briefing")
        await asyncio.sleep(TICK_SECONDS)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.briefing_cli")
    parser.add_argument("command", choices=["once", "run", "status", "preview"])
    parser.add_argument("--day", type=date.fromisoformat, default=None)
    parser.add_argument("--no-ai", action="store_true", help="preview without model call")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if args.command == "once":
        asyncio.run(once(settings))
    elif args.command == "status":
        asyncio.run(status(settings))
    elif args.command == "preview":
        asyncio.run(show_preview(settings, args.day, not args.no_ai))
    else:
        asyncio.run(run_forever(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
