"""Redirect target of the WHOOP login (``/whoop/callback``), the only unsigned public route.

The browser of the user lands here after the login at WHOOP, so no device signature is
possible. What protects it: only GET, only the two query parameters ``code`` and ``state``
(anything else is refused), and the ``state`` is signed, short lived, bound to one user and
usable once (see ``server/ingest/oauth_state.py``). The page shows nothing from the request.
"""

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.uploads import get_upload_encryptor
from server.config import get_settings
from server.crypto import Encryptor, get_encryptor
from server.db.session import get_session, get_session_factory
from server.ingest import oauth_state, whoop
from server.ingest.source_store import SourceExistsError, audit, create_source

logger = logging.getLogger("vanta.whoop")

router = APIRouter(tags=["public"])

CODE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,2000}$")
# Exchanges the code for tokens of one user: (user_id, code).
LoginCompleter = Callable[[int, str], Awaitable[None]]

_PAGE = (
    '<!doctype html><html lang="de"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    '<title>VANTA</title></head><body style="font-family:system-ui,sans-serif;'
    'text-align:center;margin-top:20vh"><h1>{title}</h1><p>{text}</p></body></html>'
)
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
}


def _page(status: int, title: str, text: str) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=title, text=text), status_code=status, headers=_HEADERS)


def _failed() -> HTMLResponse:
    return _page(
        400,
        "Nicht verbunden",
        "Die Anmeldung konnte nicht abgeschlossen werden. Bitte in der App erneut starten.",
    )


def get_login_completer() -> LoginCompleter:
    """Real exchange against WHOOP; replaced in tests."""

    async def complete(user_id: int, code: str) -> None:
        async with httpx.AsyncClient() as client:
            await whoop.complete_login(
                get_session_factory(),
                get_encryptor(),
                get_settings(),
                client,
                user_id=user_id,
                code=code,
            )

    return complete


@router.get("/whoop/callback", include_in_schema=False)
async def whoop_callback(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    encryptor: Annotated[Encryptor, Depends(get_upload_encryptor)],
    completer: Annotated[LoginCompleter, Depends(get_login_completer)],
) -> HTMLResponse:
    params = request.query_params
    keys = sorted(params.keys())
    if keys != ["code", "state"] or len(params.multi_items()) != 2:
        return _failed()
    code, state = params["code"], params["state"]
    if not CODE_RE.match(code):
        return _failed()
    user_id = await oauth_state.consume_state(session, encryptor, state)
    # Commit before the exchange: the state is used up even if the exchange fails.
    await session.commit()
    if user_id is None:
        return _failed()
    try:
        await completer(user_id, code)
    except Exception as exc:  # noqa: BLE001 - the page must not reveal what failed
        logger.error("WHOOP callback failed: %s", type(exc).__name__)
        return _failed()
    try:
        await create_source(
            session,
            user_id=user_id,
            kind="whoop",
            source_key="whoop",
            display_name="WHOOP",
            settings={},
        )
    except SourceExistsError:
        await session.rollback()
    await audit(
        session,
        user_id=user_id,
        device_id=None,
        action="oauth_connected",
        kind="whoop",
        source_key="whoop",
    )
    await session.commit()
    return _page(200, "Verbunden", "WHOOP ist verbunden. Du kannst zur App zurück.")
