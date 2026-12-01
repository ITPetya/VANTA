"""First trend logic: personal normal value and deviation (statistics only, no LLM).

Health data is level 3 and never leaves the server, so everything here is plain statistics.

Flow: daily values per series and origin (``build_daily``), normal value as median and MAD
over a sliding window (``detect``), findings stored encrypted in ``insights`` (``run_trends``).
Series of different origins are never mixed: Apple HRV (SDNN) and WHOOP HRV (RMSSD) are
separate series. Rules and start values are described in docs/TRENDS.md.
"""

import json
import logging
import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings, get_settings
from server.crypto import Encryptor, get_encryptor
from server.db.models import Insight, Measurement
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success

logger = logging.getLogger("vanta.trends")

SOURCE_KEY = "trends"
HEALTH_LEVEL = 3
WHOOP_ORIGIN = "whoop"
# Origin of values that arrived without a source (older app versions).
UNKNOWN_ORIGIN = "unknown"
# Factor between the standard deviation and the MAD for normally distributed values.
MAD_SCALE = 1.4826
# Sleep samples start in the evening: shifted by this much they belong to the day of waking up.
SLEEP_SHIFT = timedelta(hours=12)

Kind = Literal["spike", "streak", "trend"]
Bad = Literal["high", "low", "both"]


@dataclass(frozen=True)
class Series:
    """One measurement series (per origin). ``alternatives`` are tried in order per day."""

    key: str
    label: str
    # Measurement types per alternative; their values of one day are combined by ``agg``.
    alternatives: tuple[tuple[str, ...], ...]
    agg: Literal["mean", "sum"]
    bad: Bad
    # True: only WHOOP values, False: everything except WHOOP (Apple Health and the like).
    whoop: bool
    # Lower bound of the scale (same unit as the values), so a very stable series does not
    # turn tiny changes into huge z values.
    min_scale: float
    # Display: value * factor, with unit text and decimals.
    factor: float = 1.0
    unit: str = ""
    # Unit as used after "bei" and "Normalwert von" (dative); defaults to ``unit``.
    base_unit: str = ""
    decimals: int = 0
    # Per series overrides of the global settings (None: use the setting), e.g. for values
    # that are not measured every day.
    max_age_days: int | None = None
    min_days: int | None = None
    window_days: int | None = None
    # Not empty: the series is not evaluated, the text is the reason shown by ``explain``.
    skip_reason: str = ""

    @property
    def at_unit(self) -> str:
        return self.base_unit or self.unit


_SLEEP_STAGES = ("sleep_asleep_unspecified", "sleep_core", "sleep_deep", "sleep_rem")
_WHOOP_SLEEP = ("sleep_light", "sleep_deep", "sleep_rem")

SERIES: tuple[Series, ...] = (
    # Apple Health (each origin its own series).
    Series(
        "sleep_total",
        "Schlafdauer",
        (("daily_sleep_duration",), _SLEEP_STAGES),
        "sum",
        "low",
        False,
        1800,
        factor=1 / 3600,
        unit="Stunden",
        decimals=1,
    ),
    Series(
        "sleep_deep", "Tiefschlaf", (("sleep_deep",),), "sum", "low", False, 900, 1 / 60, "Minuten"
    ),
    Series(
        "resting_heart_rate",
        "Ruhepuls",
        (("daily_resting_heart_rate",), ("resting_heart_rate",)),
        "mean",
        "high",
        False,
        1,
        unit="Schläge",
        base_unit="Schlägen pro Minute",
    ),
    Series("hrv", "HRV (SDNN)", (("daily_hrv",), ("hrv",)), "mean", "low", False, 3, unit="ms"),
    Series(
        "respiratory_rate",
        "Atemfrequenz",
        (("daily_respiratory_rate",), ("respiratory_rate",)),
        "mean",
        "both",
        False,
        0.5,
        unit="Atemzüge pro Minute",
        base_unit="Atemzügen pro Minute",
        decimals=1,
    ),
    Series(
        "body_mass",
        "Gewicht",
        (("daily_body_mass",), ("body_mass",)),
        "mean",
        "both",
        False,
        0.5,
        unit="kg",
        decimals=1,
        # Weighed irregularly: longer window, older latest value allowed, fewer days needed.
        max_age_days=10,
        min_days=6,
        window_days=60,
    ),
    # WHOOP (origin "whoop"; HRV is RMSSD here).
    Series(
        "sleep_total",
        "Schlafdauer",
        (_WHOOP_SLEEP,),
        "sum",
        "low",
        True,
        1800,
        factor=1 / 3600,
        unit="Stunden",
        decimals=1,
    ),
    Series(
        "sleep_deep", "Tiefschlaf", (("sleep_deep",),), "sum", "low", True, 900, 1 / 60, "Minuten"
    ),
    Series(
        "resting_heart_rate",
        "Ruhepuls",
        (("resting_heart_rate",),),
        "mean",
        "high",
        True,
        1,
        unit="Schläge",
        base_unit="Schlägen pro Minute",
    ),
    Series("hrv_rmssd", "HRV (RMSSD)", (("hrv_rmssd",),), "mean", "low", True, 3, unit="ms"),
    Series(
        "recovery_score",
        "Recovery",
        (("recovery_score",),),
        "mean",
        "low",
        True,
        5,
        unit="Prozentpunkte",
    ),
    Series(
        "day_strain",
        "Strain",
        (("day_strain",),),
        "mean",
        "high",
        True,
        1,
        unit="Punkte",
        decimals=1,
    ),
    Series(
        "respiratory_rate",
        "Atemfrequenz",
        (("respiratory_rate",),),
        "mean",
        "both",
        True,
        0.5,
        unit="Atemzüge pro Minute",
        base_unit="Atemzügen pro Minute",
        decimals=1,
    ),
    Series(
        "body_mass",
        "Gewicht",
        (("body_mass",),),
        "mean",
        "both",
        True,
        0.5,
        unit="kg",
        decimals=1,
        skip_reason="Profilangabe aus dem WHOOP-Konto, keine Messung",
    ),
)


@dataclass(frozen=True)
class Params:
    """Effective window, minimum days and maximum age of one series."""

    window_days: int
    min_days: int
    max_age_days: int


def params_for(series: Series, settings: Settings) -> Params:
    return Params(
        window_days=series.window_days or settings.trend_window_days,
        min_days=series.min_days or settings.trend_min_days,
        max_age_days=series.max_age_days or settings.trend_max_age_days,
    )


@dataclass(frozen=True)
class Finding:
    kind: Kind
    series: Series
    origin: str
    period_start: date
    period_end: date
    severity: int
    text: str
    value: float
    baseline: float


def _types(series: Series) -> set[str]:
    return {t for alternative in series.alternatives for t in alternative}


def _local_day(time: datetime, metric_type: str, tz: ZoneInfo) -> date:
    if metric_type.startswith("daily_"):
        # Daily values are stored as the day at 00:00 UTC (the device's calendar day).
        return time.astimezone(UTC).date()
    if metric_type.startswith("sleep_"):
        time = time + SLEEP_SHIFT
    return time.astimezone(tz).date()


def build_daily(
    series: Series, rows: Sequence[tuple[str, datetime, float]], tz: ZoneInfo
) -> dict[date, float]:
    """Daily values of one series and one origin from (metric type, time, value) rows.

    Per day the first alternative that has values wins, so a day is never counted twice
    (e.g. an imported daily sleep duration next to single sleep phases).
    """
    per_alternative: list[dict[date, list[float]]] = []
    for alternative in series.alternatives:
        days: dict[date, list[float]] = defaultdict(list)
        for metric_type, time, value in rows:
            if metric_type in alternative:
                days[_local_day(time, metric_type, tz)].append(value)
        per_alternative.append(days)
    result: dict[date, float] = {}
    for days in per_alternative:
        for day, values in days.items():
            if day not in result:
                result[day] = statistics.fmean(values) if series.agg == "mean" else sum(values)
    return result


def theil_sen_slope(points: Sequence[tuple[int, float]]) -> float:
    """Median of all pairwise slopes: robust against single outliers."""
    slopes = [
        (y2 - y1) / (x2 - x1)
        for i, (x1, y1) in enumerate(points)
        for x2, y2 in points[i + 1 :]
        if x2 != x1
    ]
    return statistics.median(slopes) if slopes else 0.0


def _num(series: Series, value: float) -> str:
    """Value in display unit with German decimal comma."""
    return f"{value * series.factor:.{series.decimals}f}".replace(".", ",")


def _badness(series: Series, z: float) -> float:
    """z value oriented so that positive means unfavourable."""
    if series.bad == "high":
        return z
    if series.bad == "low":
        return -z
    return abs(z)


def _side(z: float) -> int:
    return 1 if z > 0 else -1


def _date_text(day: date) -> str:
    return f"{day.day}.{day.month}."


def detect(
    series: Series,
    origin: str,
    values: dict[date, float],
    today: date,
    settings: Settings,
) -> list[Finding]:
    """Findings for one series and origin. Too little or too old data yields no statement."""
    if not values or series.skip_reason:
        return []
    params = params_for(series, settings)
    as_of = max(values)
    if (today - as_of).days > params.max_age_days or as_of > today:
        return []
    baseline_days = [
        v for d, v in values.items() if as_of - timedelta(days=params.window_days) <= d < as_of
    ]
    if len(baseline_days) < params.min_days:
        return []
    median = statistics.median(baseline_days)
    mad = statistics.median(abs(v - median) for v in baseline_days)
    scale = max(MAD_SCALE * mad, series.min_scale)

    def z(day: date) -> float:
        return (values[day] - median) / scale

    findings: list[Finding] = []

    def make(kind: Kind, start: date, severity: int, text: str, value: float) -> Finding:
        return Finding(kind, series, origin, start, as_of, severity, text, value, median)

    # Single strong deviation on the latest day.
    z_last = z(as_of)
    if _badness(series, z_last) >= settings.trend_spike_z:
        diff = abs(values[as_of] - median)
        word = "über" if z_last > 0 else "unter"
        severity = 3 if _badness(series, z_last) >= 1.5 * settings.trend_spike_z else 2
        text = (
            f"{series.label} am {_date_text(as_of)} bei {_num(series, values[as_of])} "
            f"{series.at_unit}, {_num(series, diff)} {series.unit} {word} deinem Normalwert "
            f"von {_num(series, median)} {series.at_unit}."
        )
        findings.append(make("spike", as_of, severity, text, values[as_of]))

    # Lasting deviation: consecutive days (no gaps) on the same, unfavourable side.
    side = _side(z_last)
    streak: list[date] = []
    day = as_of
    while (
        day in values
        and _side(z(day)) == side
        and _badness(series, z(day)) >= settings.trend_streak_z
    ):
        streak.append(day)
        day -= timedelta(days=1)
    streak_found = len(streak) >= settings.trend_streak_days
    if streak_found:
        mean_value = statistics.fmean(values[d] for d in streak)
        mean_z = statistics.fmean(_badness(series, z(d)) for d in streak)
        word = "über" if side > 0 else "unter"
        text = (
            f"{series.label} seit {len(streak)} Tagen im Mittel "
            f"{_num(series, abs(mean_value - median))} {series.unit} {word} deinem "
            f"Normalwert von {_num(series, median)} {series.at_unit}."
        )
        findings.append(make("streak", min(streak), 2 if mean_z >= 2 else 1, text, mean_value))

    # Trend over several days (the more specific streak finding wins if both apply).
    if not streak_found:
        first = as_of - timedelta(days=settings.trend_slope_days - 1)
        points = [(d.toordinal(), v) for d, v in sorted(values.items()) if first <= d <= as_of]
        if len(points) >= max(5, -(-settings.trend_slope_days * 7 // 10)):
            slope = theil_sen_slope(points)
            change = slope * (settings.trend_slope_days - 1)
            change_z = _badness(series, change / scale)
            if change_z >= settings.trend_slope_z:
                rising = change > 0
                severity = 2 if change_z >= 2 * settings.trend_slope_z else 1
                text = (
                    f"{series.label} {'steigt' if rising else 'sinkt'} seit "
                    f"{settings.trend_slope_days} Tagen um etwa "
                    f"{_num(series, abs(change))} {series.unit} "
                    f"(Normalwert {_num(series, median)} {series.at_unit})."
                )
                findings.append(make("trend", first, severity, text, values[as_of]))
    return findings


async def _load_rows(
    session: AsyncSession, *, user_id: int, since: datetime, until: datetime
) -> dict[tuple[str, bool], list[tuple[str, datetime, float]]]:
    """Measurement rows per origin (and whether it is WHOOP), only the types we need."""
    types = sorted({t for series in SERIES for t in _types(series)})
    result = await session.execute(
        select(Measurement.origin, Measurement.metric_type, Measurement.time, Measurement.value)
        .where(
            Measurement.user_id == user_id,
            Measurement.metric_type.in_(types),
            Measurement.time >= since,
            Measurement.time <= until,
        )
        .order_by(Measurement.time)
    )
    rows: dict[tuple[str, bool], list[tuple[str, datetime, float]]] = defaultdict(list)
    for origin, metric_type, time, value in result:
        rows[(origin, origin == WHOOP_ORIGIN)].append((metric_type, time, value))
    return rows


@dataclass(frozen=True)
class Plan:
    """One series of one origin with its daily values and, if not evaluated, the reason."""

    series: Series
    origin: str
    values: dict[date, float]
    skip: str = ""


def make_plans(
    rows: dict[tuple[str, bool], list[tuple[str, datetime, float]]],
    tz: ZoneInfo,
    settings: Settings,
) -> list[Plan]:
    """Daily values per series and origin, with the series that must not be evaluated marked.

    Raw data stays untouched; only the evaluation skips duplicates of the same measurement:
    - the Apple Health origin of the WHOOP app for types the WHOOP API delivers itself,
    - origin ``unknown`` as soon as the type has another origin,
    - series flagged in ``SERIES`` (e.g. WHOOP profile weight).
    """
    built: dict[tuple[int, str], dict[date, float]] = {}
    for (origin, is_whoop), origin_rows in rows.items():
        for index, series in enumerate(SERIES):
            if series.whoop == is_whoop:
                values = build_daily(series, origin_rows, tz)
                if values:
                    built[(index, origin)] = values
    api_keys = {s.key for s in SERIES if s.whoop and not s.skip_reason}
    healthkit_origin = settings.trend_whoop_healthkit_origin.casefold()
    plans: list[Plan] = []
    for (index, origin), values in sorted(built.items(), key=lambda item: (item[0][1], item[0][0])):
        series = SERIES[index]
        skip = series.skip_reason
        if not skip and not series.whoop:
            if origin.casefold() == healthkit_origin and series.key in api_keys:
                skip = "kommt auch über die WHOOP-API"
            elif origin == UNKNOWN_ORIGIN and any(
                i == index and o != UNKNOWN_ORIGIN for i, o in built
            ):
                skip = "Herkunft unknown, andere Herkunft vorhanden"
        plans.append(Plan(series, origin, values, skip))
    return plans


def _history_days(settings: Settings) -> int:
    """Days of history to load: the longest window of any series, plus a little extra."""
    longest = max(params_for(series, settings).window_days for series in SERIES)
    # A little extra at the start: day assignment can shift values by a day.
    return longest + 3


@dataclass(frozen=True)
class TrendResult:
    checked: int
    created: int


async def analyse(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
) -> TrendResult:
    """Detect findings and store the new ones. Repeating the run changes nothing."""
    now = now or datetime.now(UTC)
    tz = ZoneInfo(settings.vanta_timezone)
    today = now.astimezone(tz).date()
    since = now - timedelta(days=_history_days(settings))
    rows = await _load_rows(session, user_id=user_id, since=since, until=now + timedelta(days=1))
    checked = created = 0
    for plan in make_plans(rows, tz, settings):
        if plan.skip:
            continue
        checked += 1
        for finding in detect(plan.series, plan.origin, plan.values, today, settings):
            if await _store(session, encryptor, settings, user_id, finding):
                created += 1
    # Weekly view across sources (calendar, school, mail), local statistics as well.
    from server.processing.context_trends import analyse_context

    created += await analyse_context(session, encryptor, settings, user_id=user_id, now=now)
    return TrendResult(checked=checked, created=created)


@dataclass(frozen=True)
class SeriesSummary:
    """What the trend logic sees for one series (for the explain command, no storage)."""

    label: str
    origin: str
    days: int
    baseline_days: int
    median: float | None
    latest_day: date | None
    latest: float | None
    badness: float | None
    reason: str


async def summarise(
    session: AsyncSession, settings: Settings, *, user_id: int, now: datetime | None = None
) -> list[SeriesSummary]:
    """Per series: available days, normal value, latest value and its deviation."""
    now = now or datetime.now(UTC)
    tz = ZoneInfo(settings.vanta_timezone)
    today = now.astimezone(tz).date()
    since = now - timedelta(days=_history_days(settings))
    rows = await _load_rows(session, user_id=user_id, since=since, until=now + timedelta(days=1))
    result: list[SeriesSummary] = []
    for plan in make_plans(rows, tz, settings):
        series, values = plan.series, plan.values
        params = params_for(series, settings)
        as_of = max(values)
        window = [
            v for d, v in values.items() if as_of - timedelta(days=params.window_days) <= d < as_of
        ]
        median = badness = None
        if plan.skip:
            reason = f"übersprungen: {plan.skip}"
        elif (today - as_of).days > params.max_age_days:
            reason = f"letzter Wert zu alt (höchstens {params.max_age_days} Tage)"
        elif len(window) < params.min_days:
            reason = f"zu wenig Tage (mindestens {params.min_days})"
        else:
            median = statistics.median(window)
            mad = statistics.median(abs(v - median) for v in window)
            scale = max(MAD_SCALE * mad, series.min_scale)
            badness = _badness(series, (values[as_of] - median) / scale)
            reason = "ausgewertet"
        result.append(
            SeriesSummary(
                label=series.label,
                origin=plan.origin,
                days=len(values),
                baseline_days=len(window),
                median=None if median is None else median * series.factor,
                latest_day=as_of,
                latest=values[as_of] * series.factor,
                badness=badness,
                reason=reason,
            )
        )
    return result


async def _store(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    user_id: int,
    finding: Finding,
) -> bool:
    """Store a finding unless the same kind was already reported recently. True if new."""
    recent = await session.scalar(
        select(Insight.id)
        .where(
            Insight.user_id == user_id,
            Insight.kind == finding.kind,
            Insight.metric == finding.series.key,
            Insight.origin == finding.origin,
            Insight.period_end >= finding.period_end - timedelta(days=settings.trend_repeat_days),
        )
        .limit(1)
    )
    if recent is not None:
        return False
    content = json.dumps(
        {
            "text": finding.text,
            "value": round(finding.value, 3),
            "baseline": round(finding.baseline, 3),
        },
        ensure_ascii=False,
    ).encode()
    inserted = await session.scalar(
        insert(Insight)
        .values(
            user_id=user_id,
            id=uuid4(),
            kind=finding.kind,
            metric=finding.series.key,
            origin=finding.origin,
            period_start=finding.period_start,
            period_end=finding.period_end,
            severity=finding.severity,
            content=encryptor.encrypt(user_id, HEALTH_LEVEL, content),
        )
        .on_conflict_do_nothing()
        .returning(Insight.id)
    )
    return inserted is not None


def read_text(encryptor: Encryptor, user_id: int, content: bytes) -> str:
    """German explanation of a stored finding."""
    data = json.loads(encryptor.decrypt(user_id, HEALTH_LEVEL, content))
    return str(data["text"])


async def run_trends(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime | None = None,
) -> TrendResult:
    """One run for one user. Success and failure are reported to the self monitoring."""
    async with factory() as session:
        try:
            await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            result = await analyse(session, encryptor, settings, user_id=user_id, now=now)
            await report_success(session, user_id=user_id, source_key=SOURCE_KEY)
            await session.commit()
            return result
        except Exception as exc:
            await session.rollback()
            await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            await report_failure(
                session, user_id=user_id, source_key=SOURCE_KEY, error=type(exc).__name__
            )
            await session.commit()
            raise


async def analyse_after_processing(
    factory: async_sessionmaker[AsyncSession], *, user_id: int, processed: int
) -> None:
    """Hook after new values were processed. Never raises: the run is reported on failure."""
    if processed <= 0:
        return
    try:
        await run_trends(factory, get_encryptor(), get_settings(), user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - failure is already reported to monitoring
        logger.error("trend run failed: %s", type(exc).__name__)
