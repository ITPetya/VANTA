"""Mail connector: read-only retrieval of IMAP mailboxes (level 2).

Flow (like every source): store each mail as a raw item (encrypted), enqueue a job in the same
transaction, turn it into an index row later (``server/processing/mail.py``).

Strictly read-only. This is enforced in one place, ``ReadOnlyImap``: folders are opened with
EXAMINE (``readonly=True``), contents are fetched with ``BODY.PEEK`` only (so unread stays
unread), and every other IMAP command is refused before it leaves the process. The connector
never deletes, moves, flags or sends anything.

Stored per mail: sender, recipients, subject, date, Message-ID, thread references, text
(HTML converted to text, length limited). Attachments only as name, type and size, never their
content. Passwords come from the encrypted source secret, never logged and never part of an
error text.

Idempotence: a mail is identified by account plus Message-ID (without one: folder, UIDVALIDITY
and UID), so a repeated retrieval and the same mail in two folders create one raw item.
"""

import asyncio
import contextlib
import hashlib
import imaplib
import logging
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy, utils
from email.message import EmailMessage, MIMEPart
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import MailFolderState
from server.ingest.source_schemas import ensure_public_resolution_sync
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing.queue import ingest_raw_item

logger = logging.getLogger("vanta.mail")

SOURCE_KEY = "mail"
SENSITIVITY = 2
MAIL_JOB = "mail.message"
MAIL_CONTENT_TYPE = "application/vnd.vanta.mail-message+json"
# Expected interval of one account (the run is every 5 minutes; silence counts after 15).
ACCOUNT_INTERVAL_SECONDS = 900

# A mail is read at most this far. The text of normal mails is far smaller; the limit protects
# against huge attachments (their size is then a lower bound, see ``truncated``).
MAX_FETCH_BYTES = 5 * 1024 * 1024
FETCH_CHUNK = 25
MAX_ADDRESSES = 50
MAX_REFERENCES = 50
MAX_SUBJECT_LENGTH = 500
MAX_ATTACHMENTS = 50

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class MailError(Exception):
    """Base class for errors of the mail connector. The text is safe to show and to store:
    it never contains passwords, server answers or mail content."""


# --- Configuration -----------------------------------------------------------------------


class MailAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Stable technical name, part of the monitoring key ``mail.<key>``.
    key: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,40}$")]
    # Name as shown in messages, e.g. "IONOS privat".
    name: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    host: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9.-]{1,253}$")]
    # Only IMAP over TLS (port 993). Plain text connections are not offered.
    port: int = Field(default=993, ge=1, le=65535)
    user: Annotated[str, StringConstraints(pattern=r"^[ -~]{1,254}$")]
    # Legacy: file with the password (one line). Only read by the one-time import
    # (``python -m server.sources_cli import``); accounts of the database use ``password``.
    password_file: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    # Password from the encrypted source secret. Never part of a dump or a repr.
    password: SecretStr | None = Field(default=None, exclude=True, repr=False)
    # ASCII folder names without quote and backslash.
    folders: list[Annotated[str, StringConstraints(pattern=r"^[ -!#-\[\]-~]{1,100}$")]] = Field(
        default_factory=lambda: ["INBOX"], min_length=1, max_length=20
    )
    enabled: bool = True
    # Sorting out advertising (server/ingest/mail_sort.py, docs/MAIL-SORTIEREN.md). Off by
    # default: only then does the server move mails between the inbox and ``sort_folder``.
    sort_enabled: bool = False
    sort_folder: Annotated[str, StringConstraints(pattern=r"^[ -!#-\[\]-~]{1,100}$")] = (
        "VANTA/Aussortiert"
    )
    sort_trial_days: int = Field(default=7, ge=0, le=60)
    sort_daily_limit: int = Field(default=50, ge=1, le=500)

    @model_validator(mode="after")
    def _check_folders(self) -> "MailAccount":
        if len(set(self.folders)) != len(self.folders):
            raise ValueError("folders must be unique")
        return self


class MailConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accounts: list[MailAccount] = Field(max_length=20)

    @model_validator(mode="after")
    def _check_keys(self) -> "MailConfig":
        keys = [account.key for account in self.accounts]
        if len(set(keys)) != len(keys):
            raise ValueError("account keys must be unique")
        return self


def read_password(account: MailAccount) -> str:
    """Password of the account: the source secret, else (legacy import) its file."""
    if account.password is not None and account.password.get_secret_value():
        return account.password.get_secret_value()
    if account.password_file is None:
        raise MailError(
            f"Für Konto {account.key} ist kein Passwort hinterlegt (in der App eintragen)"
        )
    try:
        password = Path(account.password_file).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else "unreadable"
        raise MailError(
            f"Passwortdatei für Konto {account.key} nicht lesbar ({reason}), siehe docs/MAIL.md"
        ) from exc
    if not password:
        raise MailError(f"Passwortdatei für Konto {account.key} ist leer, siehe docs/MAIL.md")
    return password


# --- Read-only IMAP ----------------------------------------------------------------------


class ImapConnection(Protocol):
    """The part of ``imaplib.IMAP4`` that is used. The tests replace it with a fake server."""

    def login(self, user: str, password: str) -> tuple[str, list[Any]]: ...

    def select(self, mailbox: str = ..., readonly: bool = ...) -> tuple[str, list[Any]]: ...

    def response(self, code: str) -> tuple[str, list[Any]]: ...

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]: ...

    def logout(self) -> tuple[str, list[Any]]: ...


Connector = Callable[[MailAccount], ImapConnection]


def connect_tls(account: MailAccount, timeout: int = 30) -> ImapConnection:
    """TLS connection with certificate and host name check (standard context)."""
    return imaplib.IMAP4_SSL(
        account.host, account.port, ssl_context=ssl.create_default_context(), timeout=timeout
    )


def _connect_public(account: MailAccount, timeout: int) -> ImapConnection:
    """Like ``connect_tls``, but only to public addresses: the server must not become a
    stepping stone into the home network, whatever a host name points at."""
    try:
        ensure_public_resolution_sync(account.host, account.port)
    except ValueError as exc:
        raise MailError(f"Host von Konto {account.key} ist nicht öffentlich erreichbar") from exc
    return connect_tls(account, timeout)


_PEEK_ITEM = re.compile(r"^\(BODY\.PEEK\[\](<\d{1,9}\.\d{1,9}>)?\)$")


def check_read_only_command(command: str, args: tuple[str, ...]) -> None:
    """Raise unless this is a UID command that cannot change anything on the server.

    Allowed: ``UID SEARCH ...`` and ``UID FETCH <uid> (BODY.PEEK[]...)``. A plain ``BODY[]``
    or ``RFC822`` would set the flag \\Seen, ``STORE``, ``COPY``, ``EXPUNGE`` and the like
    change the mailbox.
    """
    name = command.upper()
    if name == "SEARCH":
        return
    if name == "FETCH" and len(args) == 2 and args[0].isdigit() and _PEEK_ITEM.match(args[1]):
        return
    raise MailError(f"IMAP command {name} is not allowed (read-only connector)")


def quote_folder(folder: str) -> str:
    """Folder name as an IMAP quoted string (imaplib does not quote names itself)."""
    if '"' in folder or "\\" in folder or any(ord(c) < 32 or ord(c) > 126 for c in folder):
        raise MailError("folder name not allowed")
    return f'"{folder}"'


def _imap_date(day: datetime) -> str:
    # Own formatting: strftime("%b") depends on the locale, IMAP needs English month names.
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _parse_ints(data: list[Any]) -> list[int]:
    numbers: list[int] = []
    for item in data:
        if isinstance(item, bytes):
            numbers.extend(int(part) for part in item.split() if part.isdigit())
    return numbers


@dataclass(frozen=True)
class FolderInfo:
    uid_validity: int
    # UIDNEXT at the time of opening, None if the server does not tell.
    uid_next: int | None


class ReadOnlyImap:
    """One logged-in connection with nothing but read operations."""

    def __init__(self, connection: ImapConnection, account: MailAccount) -> None:
        self._conn = connection
        self._account = account

    def login(self, password: str) -> None:
        try:
            self._conn.login(self._account.user, password)
        except imaplib.IMAP4.error as exc:
            hint = (
                " (Gmail: App-Passwort und IMAP-Zugriff prüfen)"
                if "gmail" in (self._account.host.lower())
                else ""
            )
            raise MailError(
                f"Anmeldung bei Konto {self._account.key} fehlgeschlagen: Benutzer oder "
                f"Passwort wurde abgelehnt{hint}, siehe docs/MAIL.md"
            ) from exc
        except UnicodeError as exc:
            raise MailError(
                f"Anmeldung bei Konto {self._account.key} nicht möglich: Benutzer oder "
                "Passwort enthält Zeichen außerhalb von ASCII"
            ) from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc

    def _connection_error(self, exc: BaseException) -> MailError:
        return MailError(
            f"Verbindung zu {self._account.host}:{self._account.port} für Konto "
            f"{self._account.key} fehlgeschlagen ({type(exc).__name__})"
        )

    def examine(self, folder: str) -> FolderInfo:
        """Open the folder read-only (EXAMINE)."""
        try:
            self._conn.select(quote_folder(folder), readonly=True)
            validity = _parse_ints(self._conn.response("UIDVALIDITY")[1])
            next_uid = _parse_ints(self._conn.response("UIDNEXT")[1])
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"Ordner {folder} in Konto {self._account.key} nicht lesbar (Name prüfen)"
            ) from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc
        if not validity:
            raise MailError(f"Server meldet für Ordner {folder} keine UIDVALIDITY")
        return FolderInfo(validity[0], next_uid[0] if next_uid else None)

    def _uid(self, command: str, *args: str) -> list[Any]:
        check_read_only_command(command, args)
        try:
            typ, data = self._conn.uid(command, *args)
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"IMAP {command.upper()} in Konto {self._account.key} fehlgeschlagen"
            ) from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc
        if typ != "OK":
            raise MailError(f"IMAP {command.upper()} in Konto {self._account.key} abgelehnt")
        return data

    def search_since(self, day: datetime) -> list[int]:
        return sorted(set(_parse_ints(self._uid("SEARCH", "SINCE", _imap_date(day)))))

    def search_after(self, last_uid: int) -> list[int]:
        # "n:*" always returns the newest mail, even if it is older than n.
        found = _parse_ints(self._uid("SEARCH", "UID", f"{last_uid + 1}:*"))
        return sorted({uid for uid in found if uid > last_uid})

    def fetch(self, uid: int) -> bytes | None:
        """The mail (at most ``MAX_FETCH_BYTES``), None if it vanished in the meantime."""
        data = self._uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{MAX_FETCH_BYTES}>)")
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1]
        return None

    def logout(self) -> None:
        try:
            self._conn.logout()
        except (imaplib.IMAP4.error, OSError, EOFError):
            pass  # the run is over, nothing to repair


# --- Parsing -----------------------------------------------------------------------------

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACE_RUN = re.compile(r"[ \t\f\v\xa0]+")
_BLANK_LINES = re.compile(r"\n{3,}")


def _clean(value: str) -> str:
    """Valid text without control characters (broken bytes become U+FFFD)."""
    text = value.encode("utf-8", "replace").decode("utf-8", "replace")
    return _CONTROL.sub("", text)


def _limit(value: str, length: int) -> str:
    return value if len(value) <= length else value[: length - 1].rstrip() + "…"


class _TextExtractor(HTMLParser):
    """HTML to plain text: no scripts or styles, line breaks at block elements."""

    _BLOCKS = frozenset(
        {"p", "div", "br", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6"}
        | {"blockquote", "pre", "hr", "section", "article", "header", "footer"}
    )
    _SKIP = frozenset({"script", "style", "head", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCKS:
            self._parts.append("\n")
            if tag == "li":
                self._parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCKS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(value: str) -> str:
    parser = _TextExtractor()
    # Broken markup: keep what was read so far.
    with contextlib.suppress(Exception):
        parser.feed(value)
        parser.close()
    return parser.text()


def normalize_text(value: str) -> str:
    """Tidy text: unified line breaks, no runs of blanks, at most one empty line in a row."""
    text = _clean(value).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(_SPACE_RUN.sub(" ", line).strip() for line in text.split("\n"))
    return _BLANK_LINES.sub("\n\n", text).strip()


def normalize_message_id(value: str | None) -> str | None:
    """Message-ID without angle brackets and blanks, lower case. None if empty."""
    if not value:
        return None
    found = re.search(r"<([^<>\s]+)>", value)
    token = found.group(1) if found else value.strip().strip("<>").strip()
    token = _clean(token).lower()
    return token[:300] or None


class AttachmentInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=255)
    content_type: str = Field(max_length=100)
    size: int = Field(ge=0)


class MailRecord(BaseModel):
    """Everything that is stored of a mail. This is the payload of the raw item."""

    model_config = ConfigDict(extra="forbid")

    account_key: str = Field(max_length=40)
    folder: str = Field(max_length=100)
    uid_validity: int = Field(ge=0)
    uid: int = Field(ge=0)
    message_id: str | None = Field(default=None, max_length=300)
    in_reply_to: str | None = Field(default=None, max_length=300)
    references: list[str] = Field(default_factory=list, max_length=MAX_REFERENCES)
    sender: str | None = Field(default=None, max_length=300)
    to: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)
    cc: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)
    subject: str = Field(default="", max_length=MAX_SUBJECT_LENGTH)
    sent_at: datetime | None = None
    text: str = ""
    # The text was cut at the length limit, or the mail was cut at ``MAX_FETCH_BYTES``.
    truncated: bool = False
    attachments: list[AttachmentInfo] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)
    # The mail could not be read; only the position in the folder is known.
    unreadable: bool = False
    # Mass mail: List-Unsubscribe header or "Precedence: bulk/list/junk". Lets the rule based
    # pre-filter classify newsletters without the LLM.
    bulk: bool = False
    # Single header features for the sorting (docs/MAIL-SORTIEREN.md). Mails stored before
    # these fields existed keep the neutral defaults.
    unsubscribe: bool = False
    list_id: bool = False
    precedence_bulk: bool = False
    # Links and images of the body (counted in the HTML part if there is one).
    link_count: int = Field(default=0, ge=0, le=100000)
    image_count: int = Field(default=0, ge=0, le=100000)
    fetched_at: datetime


def _header(msg: EmailMessage, name: str) -> str | None:
    try:
        value = msg[name]
    except Exception:  # noqa: BLE001 - a malformed header must not lose the mail
        return None
    return _clean(str(value)).strip() or None if value is not None else None


def _precedence_bulk(msg: EmailMessage) -> bool:
    return (_header(msg, "Precedence") or "").lower() in {"bulk", "list", "junk"}


def _is_bulk(msg: EmailMessage) -> bool:
    return _header(msg, "List-Unsubscribe") is not None or _precedence_bulk(msg)


_HTML_LINK = re.compile(r"<a\s[^>]*href\s*=", re.I)
_HTML_IMAGE = re.compile(r"<img[\s/>]", re.I)
_TEXT_LINK = re.compile(r"https?://", re.I)


def _count_links_and_images(msg: EmailMessage, body: MIMEPart | None) -> tuple[int, int]:
    """Links and images of the mail, counted in the HTML part if there is one (a plain text
    body counts only its web addresses)."""
    with contextlib.suppress(Exception):  # counting must never lose the mail
        html = msg.get_body(preferencelist=("html",))
        if html is not None:
            source = _part_text(html)
            return len(_HTML_LINK.findall(source)), len(_HTML_IMAGE.findall(source))
    text = _part_text(body) if body is not None else ""
    return len(_TEXT_LINK.findall(text)), 0


def _addresses(msg: EmailMessage, name: str) -> list[str]:
    result: list[str] = []
    for value in msg.get_all(name, []) or []:
        try:
            addresses = getattr(value, "addresses", None)
            items = [str(a) for a in addresses] if addresses else [str(value)]
        except Exception:  # noqa: BLE001 - malformed address list: keep the raw text
            items = [str(value)]
        result.extend(_limit(_clean(item).strip(), 300) for item in items if item.strip())
    return result[:MAX_ADDRESSES]


def _sent_at(msg: EmailMessage) -> datetime | None:
    raw = _header(msg, "Date")
    if raw is None:
        return None
    try:
        parsed = utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _part_text(part: MIMEPart) -> str:
    try:
        content = part.get_content()
        return content if isinstance(content, str) else ""
    except (LookupError, UnicodeError, ValueError, AssertionError):
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""


def _attachments(msg: EmailMessage, body: MIMEPart | None) -> list[AttachmentInfo]:
    found: list[AttachmentInfo] = []
    for part in msg.walk():
        if part.is_multipart() or part is body:
            continue
        name = part.get_filename()
        is_attachment = part.get_content_disposition() == "attachment"
        # Unselected alternatives (the html twin of the plain text) are not attachments.
        if not is_attachment and not name:
            continue
        payload = part.get_payload(decode=True)
        size = len(payload) if isinstance(payload, bytes) else len(part.as_bytes())
        found.append(
            AttachmentInfo(
                name=_limit(_clean(name or ""), 255),
                content_type=_limit(_clean(part.get_content_type()), 100),
                size=size,
            )
        )
        if len(found) >= MAX_ATTACHMENTS:
            break
    return found


def parse_message(
    raw: bytes,
    *,
    account_key: str,
    folder: str,
    uid_validity: int,
    uid: int,
    max_chars: int,
    fetched_at: datetime,
    cut: bool = False,
) -> MailRecord:
    """Stored record of one mail. Never raises: an unreadable mail becomes a record with
    ``unreadable=True`` so it is not lost (and does not block the folder)."""
    base: dict[str, Any] = {
        "account_key": account_key,
        "folder": folder,
        "uid_validity": uid_validity,
        "uid": uid,
        "fetched_at": fetched_at,
    }
    try:
        msg = message_from_bytes(raw, policy=policy.default)
        assert isinstance(msg, EmailMessage)  # noqa: S101 - policy.default yields EmailMessage
        body = msg.get_body(preferencelist=("plain", "html"))
        text = ""
        if body is not None:
            text = _part_text(body)
            if body.get_content_subtype() == "html":
                text = html_to_text(text)
        text = normalize_text(text)
        link_count, image_count = _count_links_and_images(msg, body)
        references = [
            value
            for value in (
                normalize_message_id(token)
                for token in re.findall(r"<[^<>\s]+>", _header(msg, "References") or "")
            )
            if value
        ]
        return MailRecord(
            **base,
            message_id=normalize_message_id(_header(msg, "Message-ID")),
            in_reply_to=normalize_message_id(_header(msg, "In-Reply-To")),
            references=references[-MAX_REFERENCES:],
            sender=_limit(_addresses(msg, "From")[0], 300) if _addresses(msg, "From") else None,
            to=_addresses(msg, "To"),
            cc=_addresses(msg, "Cc"),
            subject=_limit(normalize_text(_header(msg, "Subject") or ""), MAX_SUBJECT_LENGTH),
            sent_at=_sent_at(msg),
            text=text[:max_chars],
            truncated=cut or len(text) > max_chars,
            attachments=_attachments(msg, body),
            bulk=_is_bulk(msg),
            unsubscribe=_header(msg, "List-Unsubscribe") is not None,
            list_id=_header(msg, "List-Id") is not None,
            precedence_bulk=_precedence_bulk(msg),
            link_count=min(link_count, 100000),
            image_count=min(image_count, 100000),
        )
    except Exception:  # noqa: BLE001 - see docstring
        return MailRecord(**base, unreadable=True)


def message_key(record: MailRecord) -> bytes:
    """Identity of a mail: account plus Message-ID, else its position in the folder."""
    if record.message_id:
        identity = f"{record.account_key}|id|{record.message_id}"
    else:
        identity = f"{record.account_key}|pos|{record.folder}|{record.uid_validity}|{record.uid}"
    return hashlib.sha256(f"vanta-mail|{identity}".encode()).digest()


# --- Retrieval ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AccountResult:
    key: str
    ok: bool
    new: int = 0
    known: int = 0
    error: str | None = None


@dataclass(frozen=True)
class SyncResult:
    accounts: list[AccountResult] = field(default_factory=list)

    @property
    def failed(self) -> list[AccountResult]:
        return [account for account in self.accounts if not account.ok]


async def _save_state(
    session: AsyncSession,
    *,
    user_id: int,
    account_key: str,
    folder: str,
    uid_validity: int,
    last_uid: int,
) -> None:
    await session.execute(
        insert(MailFolderState)
        .values(
            user_id=user_id,
            account_key=account_key,
            folder=folder,
            uid_validity=uid_validity,
            last_uid=last_uid,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "account_key", "folder"],
            set_={
                "uid_validity": uid_validity,
                "last_uid": last_uid,
                "updated_at": datetime.now(UTC),
            },
        )
    )


async def store_fetched(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    folder: str,
    uid_validity: int,
    fetched: list[tuple[int, bytes | None]],
    user_id: int,
    raw_source_id: int,
    now: datetime,
) -> list[tuple[MailRecord, bool]]:
    """Parse and store fetched mails (raw item and job in the caller's transaction). Returns
    each stored mail with ``True`` if it was known already. Shared by the regular retrieval
    and the one-time tidy-up of the older inbox (``server/ingest/mail_backfill.py``)."""
    stored: list[tuple[MailRecord, bool]] = []
    for uid, raw in fetched:
        if raw is None:
            continue  # deleted by the user between search and fetch
        record = parse_message(
            raw,
            account_key=account.key,
            folder=folder,
            uid_validity=uid_validity,
            uid=uid,
            max_chars=settings.mail_max_body_chars,
            fetched_at=now,
            cut=len(raw) >= MAX_FETCH_BYTES,
        )
        result = await ingest_raw_item(
            session,
            user_id=user_id,
            source_id=raw_source_id,
            content_type=MAIL_CONTENT_TYPE,
            payload=encryptor.encrypt(user_id, SENSITIVITY, record.model_dump_json().encode()),
            sensitivity=SENSITIVITY,
            job_type=MAIL_JOB,
            occurred_at=record.sent_at,
            content_hash=message_key(record),
        )
        stored.append((record, result.duplicate))
    return stored


async def _sync_folder(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    imap: ReadOnlyImap,
    account: MailAccount,
    folder: str,
    *,
    user_id: int,
    raw_source_id: int,
    now: datetime,
) -> tuple[int, int]:
    """Read the new mails of one folder. Returns (new, known)."""
    info = await asyncio.to_thread(imap.examine, folder)
    async with factory() as session:
        state = await session.get(MailFolderState, (user_id, account.key, folder))
    if state is not None and state.uid_validity == info.uid_validity:
        last_uid = state.last_uid
        uids = await asyncio.to_thread(imap.search_after, last_uid)
    else:
        # First run or the server renumbered the folder: start window, then only new mails.
        last_uid = 0
        since = now - timedelta(days=settings.mail_initial_days)
        uids = await asyncio.to_thread(imap.search_since, since)
    new = known = 0
    for start in range(0, len(uids), FETCH_CHUNK):
        chunk = uids[start : start + FETCH_CHUNK]
        fetched: list[tuple[int, bytes | None]] = []
        for uid in chunk:
            fetched.append((uid, await asyncio.to_thread(imap.fetch, uid)))
        async with factory() as session:
            stored = await store_fetched(
                session,
                encryptor,
                settings,
                account,
                folder=folder,
                uid_validity=info.uid_validity,
                fetched=fetched,
                user_id=user_id,
                raw_source_id=raw_source_id,
                now=now,
            )
            new += sum(1 for _, duplicate in stored if not duplicate)
            known += sum(1 for _, duplicate in stored if duplicate)
            last_uid = max(last_uid, chunk[-1])
            await _save_state(
                session,
                user_id=user_id,
                account_key=account.key,
                folder=folder,
                uid_validity=info.uid_validity,
                last_uid=last_uid,
            )
            await session.commit()
    if info.uid_next is not None and info.uid_next - 1 > last_uid:
        # Everything below UIDNEXT was looked at (older mails are outside the start window).
        async with factory() as session:
            await _save_state(
                session,
                user_id=user_id,
                account_key=account.key,
                folder=folder,
                uid_validity=info.uid_validity,
                last_uid=info.uid_next - 1,
            )
            await session.commit()
    return new, known


async def sync_account(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    account: MailAccount,
    *,
    user_id: int,
    now: datetime,
    connector: Connector | None = None,
) -> AccountResult:
    """Retrieve one account and report to the self monitoring. Never raises for account
    problems; a failing folder does not stop the other folders of the account."""
    account_source = f"{SOURCE_KEY}.{account.key}"
    new = known = 0
    errors: list[str] = []
    imap: ReadOnlyImap | None = None
    try:
        async with factory() as session:
            raw_source_id = await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
            await ensure_source(
                session,
                user_id=user_id,
                source_key=account_source,
                spec=(ACCOUNT_INTERVAL_SECONDS, SENSITIVITY),
            )
            await session.commit()
        password = read_password(account)
        connect = connector or (lambda acc: _connect_public(acc, settings.mail_timeout_seconds))
        try:
            connection = await asyncio.to_thread(connect, account)
        except OSError as exc:
            raise MailError(
                f"Verbindung zu {account.host}:{account.port} für Konto {account.key} "
                f"fehlgeschlagen ({type(exc).__name__})"
            ) from exc
        imap = ReadOnlyImap(connection, account)
        await asyncio.to_thread(imap.login, password)
        for folder in account.folders:
            try:
                folder_new, folder_known = await _sync_folder(
                    factory,
                    encryptor,
                    settings,
                    imap,
                    account,
                    folder,
                    user_id=user_id,
                    raw_source_id=raw_source_id,
                    now=now,
                )
                new += folder_new
                known += folder_known
            except Exception as exc:  # noqa: BLE001 - the other folders still run
                errors.append(str(exc) if isinstance(exc, MailError) else type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
        errors.append(str(exc) if isinstance(exc, MailError) else type(exc).__name__)
    finally:
        if imap is not None:
            await asyncio.to_thread(imap.logout)
    text = "; ".join(dict.fromkeys(errors))
    try:
        async with factory() as session:
            if errors:
                logger.warning("account %s failed: %s", account.key, text)
                await report_failure(
                    session, user_id=user_id, source_key=account_source, error=text, at=now
                )
            else:
                await report_success(session, user_id=user_id, source_key=account_source, at=now)
            await session.commit()
    except Exception as report_exc:  # noqa: BLE001 - reporting must not stop the run either
        logger.error("account %s: report failed: %s", account.key, type(report_exc).__name__)
    if errors:
        return AccountResult(account.key, ok=False, new=new, known=known, error=text)
    return AccountResult(account.key, ok=True, new=new, known=known)


async def sync(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    accounts: list[MailAccount],
    *,
    user_id: int,
    now: datetime | None = None,
    connector: Connector | None = None,
) -> SyncResult:
    """One retrieval run over all accounts, one after the other.

    The overall source ``mail`` reports success if at least one account worked, failure if all
    failed (or none is configured).
    """
    now = now or datetime.now(UTC)
    results = [
        await sync_account(
            factory, encryptor, settings, account, user_id=user_id, now=now, connector=connector
        )
        for account in accounts
    ]
    async with factory() as session:
        await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
        if any(result.ok for result in results):
            await report_success(session, user_id=user_id, source_key=SOURCE_KEY, at=now)
        else:
            await report_failure(
                session,
                user_id=user_id,
                source_key=SOURCE_KEY,
                error=(
                    "Kein Konto konnte abgerufen werden"
                    if accounts
                    else "Keine Konten konfiguriert"
                ),
                at=now,
            )
        await session.commit()
    return SyncResult(accounts=results)
