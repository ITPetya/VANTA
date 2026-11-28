"""WHOOP connector: OAuth 2.0 and scheduled retrieval from the official WHOOP API v2.

Flow (like every source): store the raw record unchanged (encrypted, level 3), enqueue a job
in the same transaction, turn it into measurements later (``server/processing/whoop.py``).
A record is identified by its WHOOP ID plus ``updated_at``: a repeated retrieval changes
nothing, a later update of a record (e.g. score arrives) is stored as a new version.

Tokens live encrypted in ``oauth_tokens``. WHOOP rotates refresh tokens: every refresh
invalidates the old one. The refresh therefore runs under a row lock and the new tokens are
committed before anything else happens, so two runs can never use the same refresh token.
"""

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import OAuthToken
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.queue import ingest_raw_item

PROVIDER = "whoop"
SOURCE_KEY = "whoop"
SENSITIVITY = 3
WHOOP_JOB = "whoop.record"
WHOOP_CONTENT_TYPE = "application/vnd.vanta.whoop-record+json"

AUTH_URL = "https://api.prod.whoop.com/oauth/oauth2/auth"
TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"  # noqa: S105 - public URL
API_BASE = "https://api.prod.whoop.com/developer/v2"
# "offline" is what makes WHOOP issue a refresh token.
SCOPES = (
    "offline",
    "read:recovery",
    "read:cycles",
    "read:sleep",
    "read:workout",
    "read:profile",
    "read:body_measurement",
)

# kind -> path of a paged collection.
COLLECTIONS = {
    "recovery": "/recovery",
    "cycle": "/cycle",
    "sleep": "/activity/sleep",
    "workout": "/activity/workout",
}
BODY_PATH = "/user/measurement/body"
PAGE_LIMIT = 25
MAX_PAGES = 400  # safety net against a loop in next_token
# Records are scored and updated after the fact, so each run reaches back a little.
OVERLAP = timedelta(days=3)
REFRESH_MARGIN = timedelta(seconds=120)
REQUEST_TIMEOUT = 30.0


class WhoopError(Exception):
    """Base class for connector errors. Messages never contain tokens or payload data."""


class WhoopAuthError(WhoopError):
    """No valid login. Fix: run the login command again (docs/WHOOP.md)."""


class WhoopConfigError(WhoopError):
    """Client ID, secret or redirect URI missing in .env."""


class LoginError(WhoopError):
    """The pasted redirect address does not match the login that was started."""


class Tokens(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: str
    refresh_token: str
    expires_at: datetime
    scope: str = ""


@dataclass(frozen=True)
class SyncResult:
    stored: int
    duplicates: int


# --- Login -------------------------------------------------------------------------------


def _require_config(settings: Settings) -> tuple[str, str, str]:
    secret = settings.whoop_client_secret
    if not settings.whoop_client_id or secret is None or not settings.whoop_redirect_uri:
        raise WhoopConfigError(
            "WHOOP_CLIENT_ID, WHOOP_CLIENT_SECRET und WHOOP_REDIRECT_URI müssen in .env stehen"
        )
    return settings.whoop_client_id, secret.get_secret_value(), settings.whoop_redirect_uri


def new_state() -> str:
    """Random value tying the browser login to this login run (WHOOP requires 8+ chars)."""
    return secrets.token_urlsafe(24)


def build_login_url(settings: Settings, state: str) -> str:
    client_id, _, redirect_uri = _require_config(settings)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(SCOPES),
            "state": state,
        }
    )
    return f"{AUTH_URL}?{query}"


def parse_redirect(pasted: str, expected_state: str) -> str:
    """Authorization code from the pasted redirect address. Checks ``state``.

    A bare code is refused on purpose: without ``state`` it cannot be checked.
    """
    text = pasted.strip()
    params = parse_qs(urlparse(text).query)
    if "error" in params:
        # Only the error code; the description is free text from the browser address.
        raise LoginError(f"WHOOP hat die Anmeldung abgelehnt: {params['error'][0][:50]}")
    codes, states = params.get("code", []), params.get("state", [])
    if len(codes) != 1 or len(states) != 1:
        raise LoginError(
            "Die Adresse enthält nicht genau einen code und einen state. "
            "Bitte die komplette Adresse aus der Adressleiste einfügen."
        )
    if not secrets.compare_digest(states[0].encode(), expected_state.encode()):
        raise LoginError("state stimmt nicht überein: Anmeldung abgebrochen (neu starten)")
    return codes[0]


# --- Tokens ------------------------------------------------------------------------------


def _tokens_from_response(data: dict[str, Any], now: datetime, old_scope: str = "") -> Tokens:
    try:
        return Tokens(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            expires_at=now + timedelta(seconds=int(data["expires_in"])),
            scope=str(data.get("scope", old_scope)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise WhoopAuthError("Unerwartete Antwort des WHOOP-Tokenendpunkts") from exc


async def _token_request(
    client: httpx.AsyncClient, settings: Settings, form: dict[str, str]
) -> dict[str, Any]:
    client_id, secret, _ = _require_config(settings)
    response = await client.post(
        TOKEN_URL,
        data={**form, "client_id": client_id, "client_secret": secret},
        timeout=REQUEST_TIMEOUT,
    )
    if response.status_code in (400, 401):
        # invalid_grant: refresh token used up or revoked. Never log the body.
        raise WhoopAuthError("WHOOP lehnt die Anmeldung ab: bitte neu anmelden (docs/WHOOP.md)")
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise WhoopAuthError("Unerwartete Antwort des WHOOP-Tokenendpunkts")
    return data


async def _save_tokens(
    session: AsyncSession, encryptor: Encryptor, user_id: int, tokens: Tokens
) -> None:
    blob = encryptor.encrypt(user_id, SENSITIVITY, tokens.model_dump_json().encode())
    await session.execute(
        insert(OAuthToken)
        .values(user_id=user_id, provider=PROVIDER, token_blob=blob)
        .on_conflict_do_update(
            index_elements=["user_id", "provider"],
            set_={"token_blob": blob, "updated_at": datetime.now(UTC)},
        )
    )


async def complete_login(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    user_id: int,
    code: str,
) -> None:
    """Swap the authorization code for tokens and store them encrypted."""
    _, _, redirect_uri = _require_config(settings)
    data = await _token_request(
        client,
        settings,
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
    )
    tokens = _tokens_from_response(data, datetime.now(UTC))
    async with factory() as session:
        await _save_tokens(session, encryptor, user_id, tokens)
        await session.commit()


async def get_access_token(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    user_id: int,
    force_refresh: bool = False,
) -> str:
    """Valid access token; refreshes (and stores the rotated refresh token) when needed."""
    async with factory() as session:
        # The row lock serializes parallel runs: the second one sees the new tokens.
        row = await session.scalar(
            select(OAuthToken)
            .where(OAuthToken.user_id == user_id, OAuthToken.provider == PROVIDER)
            .with_for_update()
        )
        if row is None:
            raise WhoopAuthError("Noch nicht bei WHOOP angemeldet (docs/WHOOP.md)")
        plain = encryptor.decrypt(user_id, SENSITIVITY, row.token_blob)
        tokens = Tokens.model_validate_json(plain)
        now = datetime.now(UTC)
        if not force_refresh and tokens.expires_at - REFRESH_MARGIN > now:
            return tokens.access_token
        data = await _token_request(
            client,
            settings,
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token,
                "scope": "offline",
            },
        )
        fresh = _tokens_from_response(data, now, tokens.scope)
        # Commit right away: the old refresh token is already invalid at WHOOP.
        await _save_tokens(session, encryptor, user_id, fresh)
        await session.commit()
        return fresh.access_token


# --- Retrieval ---------------------------------------------------------------------------


async def _get(
    client: httpx.AsyncClient, token: str, path: str, params: dict[str, str]
) -> httpx.Response:
    return await client.get(
        API_BASE + path,
        params=params,
        headers={"Authorization": f"Bearer {token}"},
        timeout=REQUEST_TIMEOUT,
    )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def record_hash(kind: str, record: dict[str, Any]) -> bytes:
    """Identity of one version of a record: WHOOP ID plus ``updated_at``.

    Records without ``updated_at`` (body measurements) are identified by their content.
    """
    if kind == "body":
        identity = json.dumps(record, sort_keys=True)
    else:
        identity = f"{record.get('id', record.get('cycle_id'))}|{record.get('updated_at', '')}"
    return hashlib.sha256(f"whoop|{kind}|{identity}".encode()).digest()


async def _store(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    source_id: int,
    kind: str,
    record: dict[str, Any],
    fetched_at: datetime,
) -> bool:
    """Store one record unchanged and enqueue its job. Returns True if it was new."""
    payload = json.dumps({"kind": kind, "fetched_at": fetched_at.isoformat(), "record": record})
    result = await ingest_raw_item(
        session,
        user_id=user_id,
        source_id=source_id,
        content_type=WHOOP_CONTENT_TYPE,
        payload=encryptor.encrypt(user_id, SENSITIVITY, payload.encode()),
        sensitivity=SENSITIVITY,
        job_type=WHOOP_JOB,
        content_hash=record_hash(kind, record),
        occurred_at=fetched_at if kind == "body" else None,
    )
    return not result.duplicate


async def sync(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    user_id: int,
    now: datetime | None = None,
) -> SyncResult:
    """One retrieval run. Reports success or failure to the self monitoring.

    The start of the next run only moves forward after everything was stored, so a failed
    run is simply repeated from the same point (idempotent).
    """
    now = now or datetime.now(UTC)
    async with factory() as session:
        source_id = await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
        await session.commit()
    try:
        result = await _sync(factory, encryptor, settings, client, user_id, source_id, now)
    except Exception as exc:
        # Only the type (or our own messages): API errors could echo payload content.
        text = str(exc) if isinstance(exc, WhoopError) else type(exc).__name__
        async with factory() as session:
            await report_failure(session, user_id=user_id, source_key=SOURCE_KEY, error=text)
            await session.commit()
        raise
    async with factory() as session:
        await report_success(session, user_id=user_id, source_key=SOURCE_KEY)
        await session.commit()
    return result


async def _sync(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    client: httpx.AsyncClient,
    user_id: int,
    source_id: int,
    now: datetime,
) -> SyncResult:
    async with factory() as session:
        synced_until = await session.scalar(
            select(OAuthToken.synced_until).where(
                OAuthToken.user_id == user_id, OAuthToken.provider == PROVIDER
            )
        )
    if synced_until is None:
        start = now - timedelta(days=settings.whoop_initial_days)
    else:
        start = synced_until - OVERLAP
    token = await get_access_token(factory, encryptor, settings, client, user_id=user_id)
    stored = duplicates = 0

    async def fetch(path: str, params: dict[str, str]) -> httpx.Response:
        nonlocal token
        response = await _get(client, token, path, params)
        if response.status_code == 401:  # expired early or revoked: one refresh, one retry
            token = await get_access_token(
                factory, encryptor, settings, client, user_id=user_id, force_refresh=True
            )
            response = await _get(client, token, path, params)
        if response.status_code == 401:
            raise WhoopAuthError("WHOOP verweigert den Zugriff: bitte neu anmelden")
        response.raise_for_status()
        return response

    for kind, path in COLLECTIONS.items():
        next_token: str | None = None
        for _ in range(MAX_PAGES):
            params = {"limit": str(PAGE_LIMIT), "start": _iso(start), "end": _iso(now)}
            if next_token:
                params["nextToken"] = next_token
            body = (await fetch(path, params)).json()
            records = body.get("records", []) if isinstance(body, dict) else None
            if not isinstance(records, list):
                raise WhoopError(f"Unerwartete Antwort für {kind}")
            async with factory() as session:
                for record in records:
                    if not isinstance(record, dict):
                        raise WhoopError(f"Unerwarteter Eintrag in {kind}")
                    is_new = await _store(
                        session,
                        encryptor,
                        user_id=user_id,
                        source_id=source_id,
                        kind=kind,
                        record=record,
                        fetched_at=now,
                    )
                    stored += is_new
                    duplicates += not is_new
                await session.commit()
            next_token = body.get("next_token") or None
            if not next_token:
                break
        else:
            raise WhoopError(f"Zu viele Seiten für {kind}")

    body_record = (await fetch(BODY_PATH, {})).json()
    if not isinstance(body_record, dict):
        raise WhoopError("Unerwartete Antwort für Körpermaße")
    async with factory() as session:
        is_new = await _store(
            session,
            encryptor,
            user_id=user_id,
            source_id=source_id,
            kind="body",
            record=body_record,
            fetched_at=now,
        )
        stored += is_new
        duplicates += not is_new
        row = await session.scalar(
            select(OAuthToken)
            .where(OAuthToken.user_id == user_id, OAuthToken.provider == PROVIDER)
            .with_for_update()
        )
        if row is not None:
            row.synced_until = now
        await session.commit()
    return SyncResult(stored=stored, duplicates=duplicates)
