"""WHOOP raw records to measurements (origin ``whoop``).

Idempotent: a repeated run overwrites the same rows with the same values, and a later
version of a record (e.g. the score arrives) updates them. Only records WHOOP has scored
yield values; the unscored raw record stays stored and a scored version follows later.

WHOOP data is not Apple data: HRV is RMSSD here (``hrv_rmssd``), Apple reports SDNN (``hrv``).
"""

import json
import re
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import Measurement, RawItem

ORIGIN = "whoop"
KJ_PER_KCAL = 4.184


class _Loose(BaseModel):
    # WHOOP is an external source, not our public interface: unknown fields are ignored
    # so a new API field does not break processing. Values are still type checked.
    model_config = ConfigDict(extra="ignore")


class _Recovery(_Loose):
    created_at: datetime
    score_state: str
    score: dict[str, Any] | None = None


class _Cycle(_Loose):
    start: datetime
    # Missing or null while the cycle is still running (today's cycle).
    end: datetime | None = None
    score_state: str
    score: dict[str, Any] | None = None


class _Sleep(_Loose):
    start: datetime
    end: datetime
    nap: bool = False
    score_state: str
    score: dict[str, Any] | None = None


class _Workout(_Loose):
    start: datetime
    end: datetime
    sport_name: str = "unknown"
    score_state: str
    score: dict[str, Any] | None = None


class _Body(_Loose):
    height_meter: float | None = Field(default=None, gt=0, lt=3)
    weight_kilogram: float | None = Field(default=None, gt=0, lt=700)
    max_heart_rate: int | None = Field(default=None, gt=0, lt=300)


Row = tuple[str, float, str]


def _num(score: dict[str, Any], key: str) -> float | None:
    """Number from a score dict; anything else (missing, text, bool) counts as absent."""
    value = score.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _rows(spec: list[tuple[str, str, str, float]], score: dict[str, Any]) -> list[Row]:
    rows: list[Row] = []
    for key, metric, unit, factor in spec:
        value = _num(score, key)
        if value is not None:
            rows.append((metric, value * factor, unit))
    return rows


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug[:40] or "unknown"


def _scored(state: str, score: dict[str, Any] | None) -> dict[str, Any] | None:
    return score if state == "SCORED" and isinstance(score, dict) else None


def rows_for(kind: str, record: dict[str, Any], fetched_at: datetime) -> tuple[datetime, list[Row]]:
    """Measurement time and (metric type, value, unit) rows of one WHOOP record."""
    if kind == "recovery":
        rec = _Recovery.model_validate(record)
        score = _scored(rec.score_state, rec.score)
        if score is None:
            return rec.created_at, []
        return rec.created_at, _rows(
            [
                ("recovery_score", "recovery_score", "%", 1),
                ("hrv_rmssd_milli", "hrv_rmssd", "ms", 1),
                ("resting_heart_rate", "resting_heart_rate", "bpm", 1),
                ("spo2_percentage", "oxygen_saturation", "%", 1),
                ("skin_temp_celsius", "skin_temperature", "degC", 1),
            ],
            score,
        )
    if kind == "cycle":
        cyc = _Cycle.model_validate(record)
        score = _scored(cyc.score_state, cyc.score)
        # A running cycle has a partial strain that would distort the daily series. The raw
        # record stays stored; the finished version (with ``end``) overwrites the same rows.
        if score is None or cyc.end is None:
            return cyc.start, []
        return cyc.start, _rows(
            [
                ("strain", "day_strain", "strain", 1),
                ("kilojoule", "day_energy", "kcal", 1 / KJ_PER_KCAL),
                ("average_heart_rate", "day_average_heart_rate", "bpm", 1),
                ("max_heart_rate", "day_max_heart_rate", "bpm", 1),
            ],
            score,
        )
    if kind == "sleep":
        slp = _Sleep.model_validate(record)
        score = _scored(slp.score_state, slp.score)
        if score is None or slp.nap:  # naps stay in the raw data only
            return slp.start, []
        rows = _rows(
            [
                ("sleep_performance_percentage", "sleep_performance", "%", 1),
                ("sleep_consistency_percentage", "sleep_consistency", "%", 1),
                ("sleep_efficiency_percentage", "sleep_efficiency", "%", 1),
                ("respiratory_rate", "respiratory_rate", "1/min", 1),
            ],
            score,
        )
        stages = score.get("stage_summary")
        if isinstance(stages, dict):
            rows += _rows(
                [
                    ("total_in_bed_time_milli", "sleep_in_bed", "s", 0.001),
                    ("total_awake_time_milli", "sleep_awake", "s", 0.001),
                    ("total_light_sleep_time_milli", "sleep_light", "s", 0.001),
                    ("total_slow_wave_sleep_time_milli", "sleep_deep", "s", 0.001),
                    ("total_rem_sleep_time_milli", "sleep_rem", "s", 0.001),
                    ("sleep_cycle_count", "sleep_cycle_count", "count", 1),
                    ("disturbance_count", "sleep_disturbance_count", "count", 1),
                ],
                stages,
            )
        return slp.start, rows
    if kind == "workout":
        wo = _Workout.model_validate(record)
        score = _scored(wo.score_state, wo.score)
        if score is None:
            return wo.start, []
        sport = _slug(wo.sport_name)
        rows = [(f"workout_{sport}", (wo.end - wo.start).total_seconds(), "s")]
        for key, metric, unit, factor in (
            ("kilojoule", f"workout_energy_{sport}", "kcal", 1 / KJ_PER_KCAL),
            ("strain", "workout_strain", "strain", 1),
            ("average_heart_rate", "workout_average_heart_rate", "bpm", 1),
            ("max_heart_rate", "workout_max_heart_rate", "bpm", 1),
        ):
            value = _num(score, key)
            if value is not None:
                rows.append((metric, value * factor, unit))
        return wo.start, rows
    if kind == "body":
        body = _Body.model_validate(record)
        rows = []
        if body.height_meter is not None:
            rows.append(("height", body.height_meter, "m"))
        if body.weight_kilogram is not None:
            rows.append(("body_mass", body.weight_kilogram, "kg"))
        if body.max_heart_rate is not None:
            rows.append(("max_heart_rate", float(body.max_heart_rate), "bpm"))
        return fetched_at, rows
    raise ValueError(f"unknown WHOOP record kind: {kind}")


async def handle_whoop(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_item_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_item_id} not found")
    wrapper = json.loads(encryptor.decrypt(user_id, raw.sensitivity, raw.payload))
    fetched_at = datetime.fromisoformat(wrapper["fetched_at"]).astimezone(UTC)
    time, rows = rows_for(wrapper["kind"], wrapper["record"], fetched_at)
    for metric_type, value, unit in rows:
        values = {
            "user_id": user_id,
            "source_id": raw.source_id,
            "metric_type": metric_type,
            "origin": ORIGIN,
            "time": time,
            "value": value,
            "unit": unit,
            "sensitivity": raw.sensitivity,
            "raw_item_id": raw.id,
        }
        await session.execute(
            insert(Measurement)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["user_id", "source_id", "metric_type", "origin", "time"],
                set_={"value": value, "unit": unit, "raw_item_id": raw.id},
            )
        )
