"""Sources and their secrets in the database (see docs/QUELLEN.md).

Every statement filters by ``user_id``. Secrets are only written and read by connectors
through ``load_secret``; the API layer has no way to return them. The caller owns the
transaction (``commit`` after each call).
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import (
    DataSource,
    MailCleanupFolder,
    MailCleanupGroup,
    MailCleanupItem,
    MailCleanupJob,
    MailFolderState,
    MailMessage,
    NewsArticle,
    NewsFeedState,
    OAuthToken,
    QueueJob,
    RawItem,
    SourceAudit,
    SourceConfig,
    SourceSecret,
    UntisChange,
    UntisLesson,
    UntisState,
    User,
)
from server.db.models import Measurement as MeasurementRow
from server.ingest.source_schemas import SINGLE_KINDS, validate_settings

SECRET_PURPOSE = "source-secret"  # noqa: S105 - name of a key purpose, not a secret
SECRET_LEVEL = 2


class SourceExistsError(Exception):
    """A source with this key (or a second one of a single-use kind) already exists."""


class SourceNotFoundError(Exception):
    """No such source for this user."""


@dataclass(frozen=True)
class SourceStatus:
    """What the app shows per source (no secrets)."""

    config: SourceConfig
    has_secret: bool
    monitor_key: str | None
    last_success_at: datetime | None
    last_attempt_at: datetime | None
    last_error: str | None
    connected: bool | None  # WHOOP only: tokens present


def monitor_key(kind: str, source_key: str) -> str:
    """Key of the source in the self monitoring (``data_sources``)."""
    return {
        "mail_imap": f"mail.{source_key}",
        "untis": "untis",
        "rss": "news",
        "whoop": "whoop",
    }[kind]


async def audit(
    session: AsyncSession,
    *,
    user_id: int,
    device_id: int | None,
    action: str,
    kind: str | None = None,
    source_key: str | None = None,
) -> None:
    """Record a change: time, device and kind of change, never the content."""
    session.add(
        SourceAudit(
            user_id=user_id,
            device_id=device_id,
            action=action,
            kind=kind,
            source_key=source_key,
        )
    )
    await session.flush()


async def get_source(session: AsyncSession, *, user_id: int, source_key: str) -> SourceConfig:
    row = await session.scalar(
        select(SourceConfig).where(
            SourceConfig.user_id == user_id, SourceConfig.source_key == source_key
        )
    )
    if row is None:
        raise SourceNotFoundError(source_key)
    return row


async def create_source(
    session: AsyncSession,
    *,
    user_id: int,
    kind: str,
    source_key: str,
    display_name: str,
    settings: dict[str, Any],
    active: bool = True,
) -> SourceConfig:
    """New source. Settings are validated again here, so no caller can store a bad shape."""
    normal = validate_settings(kind, settings)
    if kind in SINGLE_KINDS:
        existing = await session.scalar(
            select(SourceConfig.id).where(
                SourceConfig.user_id == user_id, SourceConfig.kind == kind
            )
        )
        if existing is not None:
            raise SourceExistsError(kind)
    result = await session.execute(
        insert(SourceConfig)
        .values(
            user_id=user_id,
            kind=kind,
            source_key=source_key,
            display_name=display_name,
            settings=normal,
            active=active,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "source_key"])
        .returning(SourceConfig.id)
    )
    if result.scalar_one_or_none() is None:
        raise SourceExistsError(source_key)
    row = await get_source(session, user_id=user_id, source_key=source_key)
    await refresh_monitoring(session, user_id=user_id)
    return row


async def update_source(
    session: AsyncSession,
    *,
    user_id: int,
    source_key: str,
    display_name: str | None = None,
    settings: dict[str, Any] | None = None,
    active: bool | None = None,
) -> SourceConfig:
    row = await get_source(session, user_id=user_id, source_key=source_key)
    values: dict[str, Any] = {"updated_at": datetime.now(UTC)}
    if display_name is not None:
        values["display_name"] = display_name
    if settings is not None:
        values["settings"] = validate_settings(row.kind, settings)
    if active is not None:
        values["active"] = active
    await session.execute(
        update(SourceConfig)
        .where(SourceConfig.user_id == user_id, SourceConfig.id == row.id)
        .values(**values)
    )
    await session.refresh(row)
    await refresh_monitoring(session, user_id=user_id)
    return row


async def set_secret(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    source_id: int,
    secret: str,
) -> None:
    blob = encryptor.encrypt(user_id, SECRET_LEVEL, secret.encode(), purpose=SECRET_PURPOSE)
    await session.execute(
        insert(SourceSecret)
        .values(user_id=user_id, source_id=source_id, secret_blob=blob)
        .on_conflict_do_update(
            index_elements=["user_id", "source_id"],
            set_={"secret_blob": blob, "updated_at": datetime.now(UTC)},
        )
    )


async def load_secret(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, source_id: int
) -> str | None:
    """Only for connectors (and the connection test). Never pass the result to a response."""
    blob = await session.scalar(
        select(SourceSecret.secret_blob).where(
            SourceSecret.user_id == user_id, SourceSecret.source_id == source_id
        )
    )
    if blob is None:
        return None
    return encryptor.decrypt(user_id, SECRET_LEVEL, blob, purpose=SECRET_PURPOSE).decode()


async def list_sources(session: AsyncSession, *, user_id: int) -> list[SourceStatus]:
    configs = (
        await session.scalars(
            select(SourceConfig)
            .where(SourceConfig.user_id == user_id)
            .order_by(SourceConfig.kind, SourceConfig.source_key)
        )
    ).all()
    secret_ids = set(
        await session.scalars(select(SourceSecret.source_id).where(SourceSecret.user_id == user_id))
    )
    monitors = {
        row.source_key: row
        for row in await session.scalars(select(DataSource).where(DataSource.user_id == user_id))
    }
    has_whoop_tokens = (
        await session.scalar(
            select(func.count()).where(
                OAuthToken.user_id == user_id, OAuthToken.provider == "whoop"
            )
        )
        or 0
    ) > 0
    result = []
    for config in configs:
        key = monitor_key(config.kind, config.source_key)
        data = monitors.get(key)
        result.append(
            SourceStatus(
                config=config,
                has_secret=config.id in secret_ids,
                monitor_key=key,
                last_success_at=data.last_success_at if data else None,
                last_attempt_at=data.last_attempt_at if data else None,
                last_error=data.last_error if data else None,
                connected=has_whoop_tokens if config.kind == "whoop" else None,
            )
        )
    return result


async def _delete_raw_items(session: AsyncSession, *, user_id: int, raw_ids: list[int]) -> None:
    if not raw_ids:
        return
    await session.execute(
        delete(QueueJob).where(QueueJob.user_id == user_id, QueueJob.raw_item_id.in_(raw_ids))
    )
    await session.execute(
        delete(MeasurementRow).where(
            MeasurementRow.user_id == user_id, MeasurementRow.raw_item_id.in_(raw_ids)
        )
    )
    await session.execute(
        delete(RawItem).where(RawItem.user_id == user_id, RawItem.id.in_(raw_ids))
    )


async def _purge_data(session: AsyncSession, row: SourceConfig) -> None:
    """Remove everything stored for a source: derived rows, their raw items and the state."""
    user_id = row.user_id
    raw_ids: list[int] = []
    if row.kind == "mail_imap":
        raw_ids = list(
            await session.scalars(
                select(MailMessage.raw_item_id).where(
                    MailMessage.user_id == user_id, MailMessage.account_key == row.source_key
                )
            )
        )
        await session.execute(
            delete(MailMessage).where(
                MailMessage.user_id == user_id, MailMessage.account_key == row.source_key
            )
        )
        await session.execute(
            delete(MailFolderState).where(
                MailFolderState.user_id == user_id, MailFolderState.account_key == row.source_key
            )
        )
        # Tidy-up of the older inbox: items before groups (foreign key).
        for table in (MailCleanupItem, MailCleanupGroup, MailCleanupFolder, MailCleanupJob):
            await session.execute(
                delete(table).where(table.user_id == user_id, table.account_key == row.source_key)
            )
    elif row.kind == "rss":
        feed_keys = [feed["key"] for feed in row.settings.get("feeds", [])]
        # Articles of feeds that were removed from the list earlier stay (no key to find
        # them by): the list in the app is the user's view of what exists.
        raw_ids = list(
            await session.scalars(
                select(NewsArticle.raw_item_id).where(
                    NewsArticle.user_id == user_id, NewsArticle.feed_key.in_(feed_keys)
                )
            )
        )
        await session.execute(
            delete(NewsArticle).where(
                NewsArticle.user_id == user_id, NewsArticle.feed_key.in_(feed_keys)
            )
        )
        await session.execute(
            delete(NewsFeedState).where(
                NewsFeedState.user_id == user_id, NewsFeedState.feed_key.in_(feed_keys)
            )
        )
    elif row.kind == "untis":
        raw_ids = list(
            await session.scalars(
                select(UntisLesson.raw_item_id).where(UntisLesson.user_id == user_id)
            )
        )
        await session.execute(delete(UntisChange).where(UntisChange.user_id == user_id))
        await session.execute(delete(UntisLesson).where(UntisLesson.user_id == user_id))
        await session.execute(delete(UntisState).where(UntisState.user_id == user_id))
    elif row.kind == "whoop":
        source_id = await session.scalar(
            select(DataSource.id).where(
                DataSource.user_id == user_id, DataSource.source_key == "whoop"
            )
        )
        if source_id is not None:
            raw_ids = list(
                await session.scalars(
                    select(RawItem.id).where(
                        RawItem.user_id == user_id, RawItem.source_id == source_id
                    )
                )
            )
    await _delete_raw_items(session, user_id=user_id, raw_ids=list(set(raw_ids)))


async def delete_source(
    session: AsyncSession, *, user_id: int, source_key: str, delete_data: bool = False
) -> None:
    """Remove a source and its secret. Stored data stays unless ``delete_data`` is set."""
    row = await get_source(session, user_id=user_id, source_key=source_key)
    if delete_data:
        await _purge_data(session, row)
    if row.kind == "whoop":
        # Without the tokens the connector can no longer fetch; the login can be redone.
        await session.execute(
            delete(OAuthToken).where(OAuthToken.user_id == user_id, OAuthToken.provider == "whoop")
        )
    await session.execute(
        delete(SourceSecret).where(
            SourceSecret.user_id == user_id, SourceSecret.source_id == row.id
        )
    )
    await session.execute(
        delete(SourceConfig).where(SourceConfig.user_id == user_id, SourceConfig.id == row.id)
    )
    if row.kind == "mail_imap":
        # Only used for monitoring: raw items of mails belong to the overall source "mail".
        await session.execute(
            delete(DataSource).where(
                DataSource.user_id == user_id,
                DataSource.source_key == monitor_key(row.kind, row.source_key),
            )
        )
    await refresh_monitoring(session, user_id=user_id)


async def refresh_monitoring(session: AsyncSession, *, user_id: int) -> None:
    """Switch self monitoring on for active sources and off for the others.

    Silence of a source that was switched off or removed is no error, so its monitoring row
    is flagged (it stays: raw items may point at it).
    """
    configs = (
        await session.scalars(select(SourceConfig).where(SourceConfig.user_id == user_id))
    ).all()
    wanted: set[str] = set()
    for config in configs:
        if not config.active:
            continue
        wanted.add(monitor_key(config.kind, config.source_key))
        if config.kind == "mail_imap":
            wanted.add("mail")
            if config.settings.get("sort_enabled"):
                wanted.add(f"mail_sort.{config.source_key}")
        elif config.kind == "rss":
            wanted.update(
                f"news.{feed['key']}"
                for feed in config.settings.get("feeds", [])
                if feed.get("enabled", True)
            )
    rows = await session.scalars(select(DataSource).where(DataSource.user_id == user_id))
    for data in rows:
        family = data.source_key in (
            "mail",
            "news",
            "untis",
            "whoop",
        ) or data.source_key.startswith(("mail.", "mail_sort.", "news."))
        if family:
            should = data.source_key in wanted
            if data.monitored != should:
                data.monitored = should
    await session.flush()


async def active_user_ids(session: AsyncSession, *, kind: str | None = None) -> list[int]:
    """Users with at least one active source (of the kind), for the connectors."""
    query = select(SourceConfig.user_id).where(SourceConfig.active.is_(True))
    if kind is not None:
        query = query.where(SourceConfig.kind == kind)
    return sorted(set(await session.scalars(query)))


async def all_user_ids(session: AsyncSession) -> list[int]:
    return sorted(await session.scalars(select(User.id)))


async def active_sources(session: AsyncSession, *, user_id: int, kind: str) -> list[SourceConfig]:
    return list(
        await session.scalars(
            select(SourceConfig)
            .where(
                SourceConfig.user_id == user_id,
                SourceConfig.kind == kind,
                SourceConfig.active.is_(True),
            )
            .order_by(SourceConfig.source_key)
        )
    )
