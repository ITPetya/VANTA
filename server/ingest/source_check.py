"""Connection test of a source (see docs/QUELLEN.md).

Logs in or fetches once, with a time limit, and answers with a short fixed text. The text never
contains a secret, a server answer or content. Nothing is stored. Mail is only logged in and
out (no folder is opened), Untis logs in and out, a feed is fetched and parsed.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from server.config import Settings
from server.ingest import mail, news, untis
from server.ingest.source_schemas import ensure_public_resolution

CHECK_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    message: str


class SourceChecker(Protocol):
    """Replaceable in tests (stand-in server)."""

    async def __call__(
        self, kind: str, settings: dict[str, Any], secret: str | None
    ) -> CheckResult: ...


async def _check_mail(config: Settings, source: dict[str, Any], secret: str | None) -> CheckResult:
    if not secret:
        return CheckResult(False, "Kein Passwort hinterlegt.")
    account = mail.MailAccount(
        key="check",
        name="check",
        host=source["host"],
        port=source.get("port", 993),
        user=source["user"],
        folders=source["folders"],
        password=SecretStr(secret),
    )

    def run() -> None:
        imap = mail.ReadOnlyImap(mail._connect_public(account, CHECK_TIMEOUT_SECONDS), account)  # noqa: SLF001
        try:
            imap.login(secret)
        finally:
            imap.logout()

    try:
        await asyncio.to_thread(run)
    except mail.MailError as exc:
        text = str(exc)
        if "abgelehnt" in text:
            return CheckResult(False, "Anmeldung abgelehnt: Benutzer oder Passwort prüfen.")
        return CheckResult(False, "Der Mailserver ist nicht erreichbar.")
    except OSError:
        return CheckResult(False, "Der Mailserver ist nicht erreichbar.")
    return CheckResult(True, "Anmeldung erfolgreich.")


async def _check_untis(config: Settings, source: dict[str, Any], secret: str | None) -> CheckResult:
    if not secret:
        return CheckResult(False, "Kein Passwort hinterlegt.")
    try:
        await ensure_public_resolution(source["server"], 443)
    except ValueError:
        return CheckResult(False, "Der Server ist nicht öffentlich erreichbar.")
    try:
        untis_config = untis.UntisConfig.from_source(source, secret, config)
        async with httpx.AsyncClient(follow_redirects=False) as http:
            client = untis.UntisClient(untis_config, http)
            try:
                await client.login()
            finally:
                await client.logout()
    except untis.UntisError as exc:
        text = str(exc)
        if "Benutzer oder Passwort" in text:
            return CheckResult(False, "Anmeldung abgelehnt: Benutzer oder Passwort prüfen.")
        return CheckResult(False, "WebUntis ist nicht erreichbar oder antwortet unerwartet.")
    return CheckResult(True, "Anmeldung erfolgreich.")


async def _check_rss(config: Settings, source: dict[str, Any], secret: str | None) -> CheckResult:
    feeds = [f for f in source.get("feeds", []) if f.get("enabled", True)]
    if not feeds:
        return CheckResult(False, "Keine aktiven Feeds eingetragen.")
    failed = 0
    async with httpx.AsyncClient() as http:
        for feed in feeds:
            try:
                await ensure_public_resolution(urlsplit(feed["url"]).hostname or "", 443)
                fetched = await news._fetch(http, feed["url"], None)  # noqa: SLF001
                if fetched.content is None:
                    raise news.FeedError("leer")
                news.parse_feed(fetched.content)
            except (ValueError, news.NewsError, httpx.HTTPError):
                failed += 1
    if failed:
        return CheckResult(False, f"{failed} von {len(feeds)} Feeds nicht abrufbar.")
    return CheckResult(True, f"{len(feeds)} Feeds abrufbar.")


async def _check_whoop(config: Settings, source: dict[str, Any], secret: str | None) -> CheckResult:
    return CheckResult(False, "WHOOP wird über die Anmeldung geprüft, nicht über den Test.")


_CHECKS: dict[str, Callable[[Settings, dict[str, Any], str | None], Awaitable[CheckResult]]] = {
    "mail_imap": _check_mail,
    "untis": _check_untis,
    "rss": _check_rss,
    "whoop": _check_whoop,
}


class DefaultChecker:
    """Real connection test with a time limit."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def __call__(
        self, kind: str, settings: dict[str, Any], secret: str | None
    ) -> CheckResult:
        try:
            async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                return await _CHECKS[kind](self._settings, settings, secret)
        except TimeoutError:
            return CheckResult(False, "Zeitüberschreitung beim Test.")
        except Exception:  # noqa: BLE001 - the answer is a fixed text, never the exception
            return CheckResult(False, "Der Test ist fehlgeschlagen.")
