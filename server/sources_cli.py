"""Server command for the sources of the users (see docs/QUELLEN.md).

python -m server.sources_cli import   one-time takeover of the former file configuration

The import reads ``config/mail.json``, ``config/news.json``, the Untis values from ``.env`` and
the password files once and writes them as sources of one user into the database (passwords
encrypted). Repeating it changes nothing: sources that exist already are skipped. After that
the connectors no longer read those files and ``.env`` values; remove them.
"""

import argparse
import asyncio
import json
from collections.abc import Callable
from pathlib import Path

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import get_settings
from server.crypto import Encryptor, get_encryptor
from server.db.models import User
from server.db.session import get_session_factory
from server.ingest import mail, news
from server.ingest.source_schemas import validate_settings
from server.ingest.source_store import (
    SourceExistsError,
    audit,
    create_source,
    get_source,
    set_secret,
)

# Untis in the former .env had a fixed key; the import keeps it.
UNTIS_KEY = "untis"
NEWS_KEY = "news"


class LegacySettings(BaseSettings):
    """The former file based configuration. Only read by the import, nowhere else."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    vanta_mail_config_path: Path | None = None
    vanta_news_config_path: Path | None = None
    untis_server: str = ""
    untis_school: str = ""
    untis_user: str = ""
    untis_password_file: Path | None = None


def _read_secret_file(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return text or None


async def _exists(session: AsyncSession, user_id: int, key: str) -> bool:
    try:
        await get_source(session, user_id=user_id, source_key=key)
    except Exception:  # noqa: BLE001 - SourceNotFoundError: not there yet
        return False
    return True


async def _add(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    *,
    user_id: int,
    kind: str,
    key: str,
    name: str,
    settings: dict[str, object],
    active: bool,
    secret: str | None,
    out: Callable[[str], None],
) -> None:
    async with factory() as session:
        if await _exists(session, user_id, key):
            out(f"{kind} {key}: bereits vorhanden, übersprungen")
            return
        try:
            validate_settings(kind, settings)
        except ValueError as exc:
            out(f"{kind} {key}: nicht übernommen, Einstellungen ungültig ({exc})")
            return
        try:
            row = await create_source(
                session,
                user_id=user_id,
                kind=kind,
                source_key=key,
                display_name=name,
                settings=settings,
                active=active,
            )
        except SourceExistsError:
            out(f"{kind} {key}: bereits vorhanden, übersprungen")
            return
        if secret:
            await set_secret(session, encryptor, user_id=user_id, source_id=row.id, secret=secret)
        await audit(
            session, user_id=user_id, device_id=None, action="import", kind=kind, source_key=key
        )
        await session.commit()
    note = "" if secret or kind in ("rss", "whoop") else " (ohne Passwort: in der App eintragen)"
    out(f"{kind} {key}: übernommen{note}")


async def import_legacy(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    legacy: LegacySettings,
    *,
    user_id: int,
    out: Callable[[str], None] = print,
) -> None:
    """Take over the former configuration for one user. Idempotent."""
    async with factory() as session:
        if await session.get(User, user_id) is None:
            raise SystemExit(f"Nutzer {user_id} existiert nicht.")

    if legacy.vanta_mail_config_path is not None:
        try:
            data = json.loads(legacy.vanta_mail_config_path.read_text(encoding="utf-8"))
            accounts = mail.MailConfig.model_validate(data).accounts
        except (OSError, ValueError):
            out("mail_imap: Konfigurationsdatei nicht lesbar oder ungültig, übersprungen")
            accounts = []
        for account in accounts:
            secret = _read_secret_file(Path(account.password_file or ""))
            await _add(
                factory,
                encryptor,
                user_id=user_id,
                kind="mail_imap",
                key=account.key,
                name=account.name,
                settings={
                    "host": account.host,
                    "port": account.port,
                    "user": account.user,
                    "folders": account.folders,
                },
                active=account.enabled,
                secret=secret,
                out=out,
            )
    else:
        out("mail_imap: keine Mail-Konfiguration angegeben, übersprungen")

    if legacy.vanta_news_config_path is not None:
        try:
            data = json.loads(legacy.vanta_news_config_path.read_text(encoding="utf-8"))
            feeds = news.NewsConfig.model_validate(data).feeds
        except (OSError, ValueError):
            out("rss: Konfigurationsdatei nicht lesbar oder ungültig, übersprungen")
            feeds = []
        if feeds:
            await _add(
                factory,
                encryptor,
                user_id=user_id,
                kind="rss",
                key=NEWS_KEY,
                name="Nachrichten",
                settings={"feeds": [feed.model_dump(mode="json") for feed in feeds]},
                active=True,
                secret=None,
                out=out,
            )
    else:
        out("rss: keine News-Konfiguration angegeben, übersprungen")

    if legacy.untis_server.strip() and legacy.untis_school.strip() and legacy.untis_user.strip():
        secret = (
            _read_secret_file(legacy.untis_password_file) if legacy.untis_password_file else None
        )
        await _add(
            factory,
            encryptor,
            user_id=user_id,
            kind="untis",
            key=UNTIS_KEY,
            name="Untis",
            settings={
                "server": legacy.untis_server.strip(),
                "school": legacy.untis_school.strip(),
                "user": legacy.untis_user.strip(),
            },
            active=True,
            secret=secret,
            out=out,
        )
    else:
        out("untis: keine Untis-Werte angegeben, übersprungen")


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m server.sources_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="former file configuration into the database")
    imp.add_argument("--user-id", type=int, default=None, help="default: VANTA_USER_ID")
    imp.add_argument("--mail-config", type=Path, default=None)
    imp.add_argument("--news-config", type=Path, default=None)
    imp.add_argument("--untis-password-file", type=Path, default=None)
    args = parser.parse_args()
    try:
        legacy = LegacySettings()
    except ValidationError:
        print("Fehler: .env enthält ungültige Werte")
        return 1
    if args.mail_config:
        legacy.vanta_mail_config_path = args.mail_config
    if args.news_config:
        legacy.vanta_news_config_path = args.news_config
    if args.untis_password_file:
        legacy.untis_password_file = args.untis_password_file
    user_id = args.user_id or get_settings().vanta_user_id
    asyncio.run(import_legacy(get_session_factory(), get_encryptor(), legacy, user_id=user_id))
    print(
        "Fertig. Die Dateien und .env-Werte werden nicht mehr gelesen und können entfernt werden."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
