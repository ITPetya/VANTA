"""Server commands for the trend logic (see docs/TRENDS.md).

python -m server.processing.trends_cli once   one run (trends and sensors), prints new findings
python -m server.processing.trends_cli run    scheduled runs (loop, interval from .env)

No public port: the runs only read the database and write findings.
"""

import argparse
import asyncio
import logging

from server.config import Settings, get_settings
from server.crypto import get_encryptor
from server.db.session import get_session_factory
from server.monitoring.sensors import SensorResult, run_sensor_check
from server.processing.trends import TrendResult, run_trends

logger = logging.getLogger("vanta.trends")


async def run_once(settings: Settings) -> TrendResult:
    return await run_trends(
        get_session_factory(), get_encryptor(), settings, user_id=settings.vanta_user_id
    )


async def run_sensors(settings: Settings) -> SensorResult:
    return await run_sensor_check(
        get_session_factory(), get_encryptor(), settings, user_id=settings.vanta_user_id
    )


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
    parser.add_argument("command", choices=["once", "run"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if args.command == "once":
        result = asyncio.run(run_once(settings))
        print(f"Reihen geprüft: {result.checked}, neue Erkenntnisse: {result.created}")
        sensors = asyncio.run(run_sensors(settings))
        print(
            f"Sensoren geprüft: {sensors.checked}, neue Meldungen: {sensors.created}, "
            f"erledigt: {sensors.resolved}"
        )
        return 0
    asyncio.run(run_forever(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
