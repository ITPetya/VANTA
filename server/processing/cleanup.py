"""One-time cleanup of duplicate measurements with origin ``unknown``.

Older app versions uploaded daily values without a source. The newer version uploads the
same values with a known origin, so both rows exist. Only rows that have a twin with a
known origin (same user, type and time) are removed; anything that exists only as
``unknown`` stays. Raw items are not touched. Repeating the cleanup changes nothing.
"""

from sqlalchemy import delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from server.db.models import Measurement

UNKNOWN_ORIGIN = "unknown"


def _duplicate_condition(user_id: int):  # type: ignore[no-untyped-def]
    known = aliased(Measurement)
    return (
        Measurement.user_id == user_id,
        Measurement.origin == UNKNOWN_ORIGIN,
        exists().where(
            known.user_id == Measurement.user_id,
            known.metric_type == Measurement.metric_type,
            known.time == Measurement.time,
            known.origin != UNKNOWN_ORIGIN,
        ),
    )


async def count_unknown_duplicates(session: AsyncSession, *, user_id: int) -> int:
    """Number of ``unknown`` rows a cleanup would remove."""
    result = await session.scalar(
        select(func.count()).select_from(Measurement).where(*_duplicate_condition(user_id))
    )
    return int(result or 0)


async def remove_unknown_duplicates(session: AsyncSession, *, user_id: int) -> int:
    """Delete ``unknown`` rows that have a twin with a known origin. Returns the count."""
    result = await session.execute(delete(Measurement).where(*_duplicate_condition(user_id)))
    return int(getattr(result, "rowcount", 0) or 0)
