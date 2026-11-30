"""What the connectors fetch per user: the active sources from the database.

Replaces the former files (``config/*.json``, password files) and ``.env`` values. The
connectors loop over all users with active sources and treat each user on its own: an error
of one source or one user never stops the others.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import CryptoError, Encryptor
from server.ingest.mail import MailAccount
from server.ingest.news import FeedConfig
from server.ingest.source_store import active_sources, load_secret


SORT_KEYS = ("sort_enabled", "sort_folder", "sort_trial_days", "sort_daily_limit")


async def mail_accounts(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> list[MailAccount]:
    """Active mail accounts of the user. A missing or unreadable password does not drop the
    account: its retrieval fails with a clear message and is reported."""
    accounts = []
    for source in await active_sources(session, user_id=user_id, kind="mail_imap"):
        try:
            secret = await load_secret(session, encryptor, user_id=user_id, source_id=source.id)
        except CryptoError:
            secret = None
        data = source.settings
        accounts.append(
            MailAccount(
                key=source.source_key,
                name=source.display_name,
                host=data["host"],
                port=data["port"],
                user=data["user"],
                folders=data["folders"],
                password=SecretStr(secret) if secret else None,
                # Sources saved before the sorting existed lack these keys: defaults (off).
                **{k: data[k] for k in SORT_KEYS if k in data},
            )
        )
    return accounts


async def untis_source(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> tuple[dict[str, Any], str | None] | None:
    """Settings and password of the user's active Untis source, if any."""
    sources = await active_sources(session, user_id=user_id, kind="untis")
    if not sources:
        return None
    source = sources[0]
    try:
        secret = await load_secret(session, encryptor, user_id=user_id, source_id=source.id)
    except CryptoError:
        secret = None
    return dict(source.settings), secret


async def news_feeds(session: AsyncSession, *, user_id: int) -> list[FeedConfig]:
    """Enabled feeds of the user's active RSS source."""
    feeds: list[FeedConfig] = []
    for source in await active_sources(session, user_id=user_id, kind="rss"):
        feeds.extend(
            FeedConfig.model_validate(feed)
            for feed in source.settings.get("feeds", [])
            if feed.get("enabled", True)
        )
    return feeds


async def for_each_user[T](
    user_ids: list[int],
    action: Callable[[int], Awaitable[T]],
    logger: logging.Logger,
    label: str,
) -> dict[int, T]:
    """Run ``action`` for each user. A failing user is logged (type only) and skipped."""
    results: dict[int, T] = {}
    for user_id in user_ids:
        try:
            results[user_id] = await action(user_id)
        except Exception as exc:  # noqa: BLE001 - one user must not stop the others
            logger.error("%s for user %s failed: %s", label, user_id, type(exc).__name__)
    return results
