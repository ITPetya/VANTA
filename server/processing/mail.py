"""Mail raw items to index rows.

Idempotent (``ON CONFLICT DO NOTHING``): a repeated run changes nothing. The ID of a mail is
derived from its identity, so a repeated run produces the same ID. The personal content stays
encrypted in the raw item; the row only holds technical fields.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import MailMessage, RawItem
from server.ingest.mail import MailRecord
from server.processing.important import alert_for_mail

_MAIL_NAMESPACE = uuid.UUID("0c1e5a58-7f3b-4b0e-9d5e-2f6f6a1d8c47")


def mail_id(user_id: int, message_key: bytes) -> uuid.UUID:
    """Stable ID of a mail of this user."""
    return uuid.uuid5(_MAIL_NAMESPACE, f"{user_id}|{message_key.hex()}")


async def handle_mail(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, raw_item_id: int
) -> None:
    raw = await session.scalar(
        select(RawItem).where(RawItem.user_id == user_id, RawItem.id == raw_item_id)
    )
    if raw is None:
        raise LookupError(f"raw item {raw_item_id} not found")
    record = MailRecord.model_validate_json(
        encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
    )
    await session.execute(
        insert(MailMessage)
        .values(
            user_id=user_id,
            id=mail_id(user_id, raw.content_hash),
            message_key=raw.content_hash,
            account_key=record.account_key,
            folder=record.folder,
            uid_validity=record.uid_validity,
            uid=record.uid,
            sent_at=record.sent_at,
            has_attachments=bool(record.attachments),
            raw_item_id=raw.id,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "message_key"])
    )
    # Important list: one alert per mail of an "immediate" entry (repeating makes none).
    await alert_for_mail(
        session,
        encryptor,
        user_id=user_id,
        mail_id=mail_id(user_id, raw.content_hash),
        record=record,
    )
