"""Signed, short lived, single use ``state`` of the WHOOP login started in the app.

The state is an authenticated (AES-GCM) blob made with the own key purpose ``oauth-state``;
the user id stands in front in clear text and is bound into the ciphertext, so a state
cannot be moved to another user and cannot be forged. Single use is enforced by a row per
state (only its hash) that is marked as used atomically.
"""

import base64
import binascii
import hashlib
import json
import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import CryptoError, Encryptor
from server.db.models import OAuthState

STATE_PURPOSE = "oauth-state"
STATE_LEVEL = 2
STATE_TTL = timedelta(minutes=10)
STATE_RE = re.compile(r"^[0-9]{1,18}\.[A-Za-z0-9_-]{20,400}$")


def _hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


async def create_state(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, now: datetime | None = None
) -> str:
    """New state for this user. The caller commits."""
    current = now or datetime.now(UTC)
    nonce = secrets.token_urlsafe(24)
    expires = current + STATE_TTL
    payload = json.dumps({"n": nonce, "e": int(expires.timestamp())}, separators=(",", ":"))
    blob = encryptor.encrypt(user_id, STATE_LEVEL, payload.encode(), purpose=STATE_PURPOSE)
    # Old rows can no longer be used (expired); drop them so the table stays small.
    await session.execute(
        delete(OAuthState).where(
            OAuthState.user_id == user_id, OAuthState.expires_at < current - STATE_TTL
        )
    )
    await session.execute(
        insert(OAuthState).values(user_id=user_id, state_hash=_hash(nonce), expires_at=expires)
    )
    return f"{user_id}.{base64.urlsafe_b64encode(blob).decode().rstrip('=')}"


async def consume_state(
    session: AsyncSession, encryptor: Encryptor, state: str, *, now: datetime | None = None
) -> int | None:
    """User id of a valid, unused state, which is used up by this call; else None.

    The caller commits. Never says why a state was refused.
    """
    current = now or datetime.now(UTC)
    if not STATE_RE.match(state):
        return None
    user_text, _, blob_text = state.partition(".")
    user_id = int(user_text)
    try:
        blob = base64.urlsafe_b64decode(blob_text + "=" * (-len(blob_text) % 4))
        data = json.loads(
            encryptor.decrypt(user_id, STATE_LEVEL, blob, purpose=STATE_PURPOSE).decode()
        )
        nonce = str(data["n"])
        expires = int(data["e"])
    except (CryptoError, binascii.Error, ValueError, KeyError, TypeError):
        return None
    if expires < current.timestamp():
        return None
    result = await session.execute(
        update(OAuthState)
        .where(
            OAuthState.user_id == user_id,
            OAuthState.state_hash == _hash(nonce),
            OAuthState.used_at.is_(None),
            OAuthState.expires_at > current,
        )
        .values(used_at=current)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        return None
    return user_id
