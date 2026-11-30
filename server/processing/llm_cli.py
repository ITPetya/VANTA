"""Server commands for the LLM access (see docs/KI.md).

python -m server.processing.llm_cli status  token present, CLI found, calls today (no call)
python -m server.processing.llm_cli check   one real test call (uses a little quota)

No public port. Output never contains the token.
"""

import argparse
import asyncio
import shlex
import shutil
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict

from server.config import Settings, get_settings
from server.db.session import get_session_factory
from server.processing.llm import (
    LlmError,
    LlmItem,
    LlmUnavailable,
    calls_today,
    complete,
    read_token,
)


class _Pong(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str


async def status(settings: Settings) -> int:
    ok = True
    command = shlex.split(settings.vanta_llm_command)[0]
    if shutil.which(command) is None:
        print(f"CLI nicht gefunden: {command}")
        ok = False
    else:
        print("CLI gefunden")
    try:
        read_token(settings)
        print("Token-Datei vorhanden")
    except LlmError as exc:
        print(f"Token: {exc}")
        ok = False
    async with get_session_factory()() as session:
        used = await calls_today(
            session, user_id=settings.vanta_user_id, day=datetime.now(UTC).date()
        )
    print(f"Aufrufe heute: {used} von {settings.vanta_llm_daily_limit}")
    return 0 if ok else 1


async def check(settings: Settings) -> int:
    items = [LlmItem(id="check-1", text="Testeintrag ohne Bedeutung.", sensitivity=1)]
    try:
        result = await complete(
            'Antworte mit {"answer": "ok"}.',
            items,
            _Pong,
            factory=get_session_factory(),
            user_id=settings.vanta_user_id,
            settings=settings,
        )
    except LlmUnavailable as exc:
        print(f"Nicht möglich bis {exc.retry_at.isoformat()}: {exc}")
        return 1
    except LlmError as exc:
        print(f"Fehler: {exc}")
        return 1
    print(f"Antwort erhalten: {result.answer[:50]}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="llm_cli")
    parser.add_argument("command", choices=["status", "check"])
    args = parser.parse_args()
    settings = get_settings()
    run = status if args.command == "status" else check
    raise SystemExit(asyncio.run(run(settings)))


if __name__ == "__main__":
    main()
