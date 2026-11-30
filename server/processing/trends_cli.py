"""Server commands for the trend logic (see docs/TRENDS.md).

python -m server.processing.trends_cli once   one run (trends and sensors), prints new findings
python -m server.processing.trends_cli run    scheduled runs (loop, interval from .env)
python -m server.processing.trends_cli explain  per series: days, normal value, deviation
python -m server.processing.trends_cli cleanup  remove "unknown" duplicates (--dry-run: only count)

No public port: the runs only read the database and write findings.
"""

import argparse
import asyncio
import logging

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.ingest.source_store import all_user_ids
from server.ingest.user_sources import for_each_user
from server.monitoring.sensors import SensorResult, run_sensor_check
from server.processing.cleanup import count_unknown_duplicates, remove_unknown_duplicates
from server.processing.trends import TrendResult, run_trends, summarise

logger = logging.getLogger("vanta.trends")


async def run_once(settings: Settings) -> TrendResult:
    """Trend run for every user. A failing user does not stop the others."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> TrendResult:
        return await run_trends(factory, encryptor, settings, user_id=user_id)

    results = await for_each_user(user_ids, one, logger, "Trends")
    return TrendResult(
        checked=sum(r.checked for r in results.values()),
        created=sum(r.created for r in results.values()),
    )


async def run_sensors(settings: Settings) -> SensorResult:
    """Sensor check for every user. A failing user does not stop the others."""
    factory = get_session_factory()
    encryptor = get_encryptor()
    async with factory() as session:
        user_ids = await all_user_ids(session)

    async def one(user_id: int) -> SensorResult:
        return await run_sensor_check(factory, encryptor, settings, user_id=user_id)

    results = await for_each_user(user_ids, one, logger, "Sensors")
    return SensorResult(
        checked=sum(r.checked for r in results.values()),
        created=sum(r.created for r in results.values()),
        resolved=sum(r.resolved for r in results.values()),
    )


async def once(settings: Settings) -> None:
    # One event loop for both steps: the session factory caches an engine whose
    # connections belong to the loop they were opened in.
    result = await run_once(settings)
    print(f"Reihen geprüft: {result.checked}, neue Erkenntnisse: {result.created}")
    sensors = await run_sensors(settings)
    print(
        f"Sensoren geprüft: {sensors.checked}, neue Meldungen: {sensors.created}, "
        f"erledigt: {sensors.resolved}"
    )


async def explain(settings: Settings) -> None:
    """Prints what the trend logic sees. Output stays on the server console."""
    async with get_session_factory()() as session:
        rows = await summarise(session, settings, user_id=settings.vanta_user_id)

    def fmt(value: float | None) -> str:
        return "-" if value is None else f"{value:.1f}".replace(".", ",")

    print("Reihe | Herkunft | Tage | Normalwert | letzter Tag | Wert | Abweichung | Status")
    for r in rows:
        print(
            f"{r.label} | {r.origin} | {r.days} ({r.baseline_days}) | {fmt(r.median)} | "
            f"{r.latest_day} | {fmt(r.latest)} | {fmt(r.badness)} | {r.reason}"
        )
    print(
        f"Abweichung: positiv = ungünstig, Ausreißer ab {settings.trend_spike_z}, "
        f"Serie ab {settings.trend_streak_z} an {settings.trend_streak_days} Tagen in Folge."
    )


async def cleanup(settings: Settings, *, dry_run: bool) -> None:
    """Removes measurements with origin "unknown" that exist with a known origin as well."""
    async with get_session_factory()() as session:
        if dry_run:
            count = await count_unknown_duplicates(session, user_id=settings.vanta_user_id)
            print(f"Doppelte Werte mit Herkunft unknown (würden gelöscht): {count}")
            return
        count = await remove_unknown_duplicates(session, user_id=settings.vanta_user_id)
        await session.commit()
        print(f"Doppelte Werte mit Herkunft unknown gelöscht: {count}")


async def run_forever(settings: Settings) -> None:
    while True:
        try:
            result = await run_once(settings)
            logger.info("trend run: %s series checked, %s new", result.checked, result.created)
        except Exception as exc:  # noqa: BLE001 - failure is reported, next run retries
            logger.error("trend run failed: %s", type(exc).__name__)
        try:
            sensors = await run_sensors(settings)
            logger.info(
                "sensor check: %s checked, %s new, %s resolved",
                sensors.checked,
                sensors.created,
                sensors.resolved,
            )
        except Exception as exc:  # noqa: BLE001 - failure is reported, next run retries
            logger.error("sensor check failed: %s", type(exc).__name__)
        await asyncio.sleep(settings.trend_interval_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.processing.trends_cli")
    parser.add_argument("command", choices=["once", "run", "explain", "cleanup"])
    parser.add_argument("--dry-run", action="store_true", help="cleanup: only count")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if args.command == "once":
        asyncio.run(once(settings))
        return 0
    if args.command == "cleanup":
        asyncio.run(cleanup(settings, dry_run=args.dry_run))
        return 0
    if args.command == "explain":
        asyncio.run(explain(settings))
        return 0
    asyncio.run(run_forever(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
