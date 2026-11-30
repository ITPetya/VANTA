"""Untis connector: timetable and substitutions from WebUntis (level 2).

Access: the JSON-RPC interface with the student account (``authenticate``, ``getTimetable`` for
the own person, ``logout``). Only these three methods are used; the session is always ended.

Flow (like every source): store the answer unchanged as an encrypted raw item, enqueue a job in
the same transaction, compare with the last state later (``server/processing/untis.py``).
An answer identical to the last stored one is not stored again (only the run is reported), so a
repeated retrieval creates nothing new and no second notice.

Secrets: the password is read from a file (``UNTIS_PASSWORD_FILE``), never logged and never part
of an error text. Server answers are not put into error texts either.
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import UntisState
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.queue import ingest_raw_item

logger = logging.getLogger("vanta.untis")

SOURCE_KEY = "untis"
SENSITIVITY = 2
UNTIS_JOB = "untis.timetable"
CONTENT_TYPE = "application/vnd.vanta.untis-timetable+json"

CLIENT_NAME = "VANTA"
# WebUntis person type of a student.
PERSON_TYPE_STUDENT = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
# Error codes of WebUntis for a wrong login (-8504) and a missing right (-8509).
_BAD_LOGIN_CODES = {-8504, -8521}
_NO_RIGHT_CODE = -8509

_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(:[0-9]{1,5})?$")


class UntisError(Exception):
    """Failure of a retrieval. The message is safe to log and to report (no secrets, no content)."""


@dataclass(frozen=True)
class UntisConfig:
    server: str
    school: str
    user: str
    password_file: Path
    timezone: str
    days_ahead: int
    timeout: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "UntisConfig":
        server = settings.untis_server.strip()
        if not server or not settings.untis_school.strip() or not settings.untis_user.strip():
            raise UntisError(
                "Untis ist nicht eingerichtet (UNTIS_SERVER, UNTIS_SCHOOL, UNTIS_USER)"
            )
        if settings.untis_password_file is None:
            raise UntisError("Passwortdatei fehlt (UNTIS_PASSWORD_FILE)")
        if not _HOST_RE.match(server):
            raise UntisError("UNTIS_SERVER muss ein Hostname ohne Schema und Pfad sein")
        return cls(
            server=server,
            school=settings.untis_school.strip(),
            user=settings.untis_user.strip(),
            password_file=settings.untis_password_file,
            timezone=settings.vanta_timezone,
            days_ahead=settings.untis_days_ahead,
            timeout=float(settings.untis_timeout_seconds),
        )


def read_password(config: UntisConfig) -> str:
    try:
        password = config.password_file.read_text(encoding="utf-8").strip()
    except OSError:
        raise UntisError("Passwortdatei nicht lesbar") from None
    if not password:
        raise UntisError("Passwortdatei ist leer")
    return password


def _date_int(day: date) -> int:
    return day.year * 10000 + day.month * 100 + day.day


class UntisClient:
    """JSON-RPC session of one retrieval. Use as ``async with``; ``logout`` always runs."""

    def __init__(self, config: UntisConfig, http: httpx.AsyncClient) -> None:
        self._config = config
        self._http = http
        self._session_id: str | None = None
        self._request_id = 0
        self.person_id = 0
        self.person_type = PERSON_TYPE_STUDENT

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        self._request_id += 1
        headers = {"Content-Type": "application/json"}
        if self._session_id:
            headers["Cookie"] = f"JSESSIONID={self._session_id}"
        body = {"id": str(self._request_id), "method": method, "params": params, "jsonrpc": "2.0"}
        try:
            response = await self._http.post(
                f"https://{self._config.server}/WebUntis/jsonrpc.do",
                params={"school": self._config.school},
                json=body,
                headers=headers,
                timeout=self._config.timeout,
            )
        except httpx.HTTPError as exc:
            raise UntisError(
                f"Verbindung zu WebUntis fehlgeschlagen ({type(exc).__name__})"
            ) from None
        if response.status_code != 200:
            raise UntisError(f"WebUntis antwortet mit Status {response.status_code}")
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise UntisError("Antwort von WebUntis ist zu groß")
        try:
            data = response.json()
        except ValueError:
            raise UntisError("Antwort von WebUntis ist kein JSON") from None
        if not isinstance(data, dict):
            raise UntisError("Antwort von WebUntis hat ein unerwartetes Format")
        error = data.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            if method == "authenticate" and code in _BAD_LOGIN_CODES:
                raise UntisError("Anmeldung bei WebUntis fehlgeschlagen (Benutzer oder Passwort)")
            if code == _NO_RIGHT_CODE:
                raise UntisError(f"Das Schülerkonto darf {method} nicht nutzen (fehlendes Recht)")
            raise UntisError(f"WebUntis meldet bei {method} den Fehlercode {code}")
        return data.get("result")

    async def login(self) -> None:
        result = await self._call(
            "authenticate",
            {
                "user": self._config.user,
                "password": read_password(self._config),
                "client": CLIENT_NAME,
            },
        )
        if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str):
            raise UntisError("Anmeldung bei WebUntis lieferte keine Sitzung")
        self._session_id = result["sessionId"]
        person_id = result.get("personId")
        person_type = result.get("personType")
        if not isinstance(person_id, int) or not isinstance(person_type, int):
            raise UntisError("Anmeldung bei WebUntis lieferte keine Person")
        self.person_id, self.person_type = person_id, person_type

    async def timetable(self, start: date, end: date) -> list[dict[str, Any]]:
        result = await self._call(
            "getTimetable",
            {
                "options": {
                    "element": {"id": self.person_id, "type": self.person_type},
                    "startDate": _date_int(start),
                    "endDate": _date_int(end),
                    "showSubstText": True,
                    "showInfo": True,
                    "showLsText": True,
                    "klasseFields": ["id", "name", "longname"],
                    "roomFields": ["id", "name", "longname"],
                    "subjectFields": ["id", "name", "longname"],
                    "teacherFields": ["id", "name", "longname"],
                }
            },
        )
        if not isinstance(result, list) or not all(isinstance(x, dict) for x in result):
            raise UntisError("Stundenplan von WebUntis hat ein unerwartetes Format")
        return result

    async def logout(self) -> None:
        if self._session_id is None:
            return
        try:
            await self._call("logout", {})
        except UntisError:
            logger.warning("Untis logout failed")
        finally:
            self._session_id = None


def fetch_period(now: datetime, tz: str, days_ahead: int) -> tuple[date, date]:
    today = now.astimezone(ZoneInfo(tz)).date()
    return today, today + timedelta(days=days_ahead)


def content_hash(timetable: list[dict[str, Any]]) -> bytes:
    """Hash of the timetable independent of the order of the entries."""
    items = sorted(json.dumps(x, sort_keys=True, separators=(",", ":")) for x in timetable)
    return hashlib.sha256("\n".join(items).encode()).digest()


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    stored: bool
    error: str | None = None


async def sync(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    http: httpx.AsyncClient,
    *,
    user_id: int,
    now: datetime | None = None,
) -> SyncResult:
    """One retrieval: log in, fetch, log out (always), store, report to the self monitoring."""
    now = now or datetime.now(UTC)
    async with factory() as session:
        await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
        await session.commit()
    try:
        config = UntisConfig.from_settings(settings)
        start, end = fetch_period(now, config.timezone, config.days_ahead)
        client = UntisClient(config, http)
        try:
            await client.login()
            timetable = await client.timetable(start, end)
        finally:
            await client.logout()
    except UntisError as exc:
        logger.error("Untis retrieval failed: %s", exc)
        async with factory() as session:
            await report_failure(
                session, user_id=user_id, source_key=SOURCE_KEY, error=str(exc), at=now
            )
            await session.commit()
        return SyncResult(ok=False, stored=False, error=str(exc))

    digest = content_hash(timetable)
    async with factory() as session:
        state = await session.scalar(
            select(UntisState).where(UntisState.user_id == user_id).with_for_update()
        )
        stored = state is None or state.last_fetch_hash != digest
        if stored:
            source_id = await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            payload = json.dumps(
                {
                    "fetched_at": now.isoformat(),
                    "range_start": start.isoformat(),
                    "range_end": end.isoformat(),
                    "timetable": timetable,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            # Identity: content plus retrieval time. Equal answers are skipped above, so a
            # timetable that returns to an earlier state still produces a new raw item.
            raw_hash = hashlib.sha256(f"vanta-untis|{now.isoformat()}|".encode() + digest).digest()
            await ingest_raw_item(
                session,
                user_id=user_id,
                source_id=source_id,
                content_type=CONTENT_TYPE,
                payload=encryptor.encrypt(user_id, SENSITIVITY, payload.encode()),
                sensitivity=SENSITIVITY,
                job_type=UNTIS_JOB,
                occurred_at=now,
                content_hash=raw_hash,
            )
            if state is None:
                session.add(UntisState(user_id=user_id, last_fetch_hash=digest))
            else:
                state.last_fetch_hash = digest
                state.updated_at = datetime.now(UTC)
        await report_success(session, user_id=user_id, source_key=SOURCE_KEY, at=now)
        await session.commit()
    return SyncResult(ok=True, stored=stored)
