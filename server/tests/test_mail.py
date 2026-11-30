"""Tests for the mail connector. All content is artificial.

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. IMAP is replaced by ``FakeImap``, an in-memory
server that records every command and keeps the \\Seen flag like a real one.
"""

import asyncio
import imaplib
import json
import re
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.config import Settings
from server.crypto import Encryptor, FileKeyProvider, generate_key_line
from server.ingest import mail
from server.processing.handlers import process_pending
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 1, 15, 12, 0, tzinfo=UTC)
PASSWORD = "test-password-not-real-123"


def make_mail(
    n: int,
    *,
    subject: str | None = None,
    body: str | None = None,
    html: str | None = None,
    attachment: tuple[str, str, bytes] | None = None,
    sent: datetime | None = None,
    message_id: str | None = "",
    extra: dict[str, str] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Absender Eins <absender@example.invalid>"
    msg["To"] = "Empfaenger <empfaenger@example.invalid>, zweiter@example.invalid"
    msg["Cc"] = "kopie@example.invalid"
    msg["Subject"] = subject or f"Testbetreff {n}"
    msg["Date"] = format_datetime(sent or NOW - timedelta(days=1, minutes=n))
    if message_id is not None:
        msg["Message-ID"] = message_id or f"<test-{n}@example.invalid>"
    for name, value in (extra or {}).items():
        msg[name] = value
    msg.set_content(body if body is not None else f"Testtext {n}")
    if html is not None:
        msg.add_alternative(html, subtype="html")
    if attachment is not None:
        name, content_type, data = attachment
        maintype, _, subtype = content_type.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


class FakeMessage:
    def __init__(self, raw: bytes, received: datetime) -> None:
        self.raw = raw
        self.received = received
        self.flags: set[str] = set()


class FakeFolder:
    def __init__(self, uid_validity: int = 1000) -> None:
        self.uid_validity = uid_validity
        self.messages: dict[int, FakeMessage] = {}
        self.next_uid = 1

    def add(self, raw: bytes, received: datetime | None = None, uid: int | None = None) -> int:
        uid = uid or self.next_uid
        self.next_uid = max(self.next_uid, uid) + 1
        self.messages[uid] = FakeMessage(raw, received or NOW - timedelta(days=1))
        return uid


class FakeServer:
    """One mailbox. ``log`` has every command in the order they arrived."""

    def __init__(self, password: str = PASSWORD) -> None:
        self.password = password
        self.folders: dict[str, FakeFolder] = {"INBOX": FakeFolder()}
        self.log: list[tuple[str, tuple[Any, ...]]] = []
        self.fetched: list[int] = []
        self.refuse_login = False
        self.unreachable = False

    def inbox(self) -> FakeFolder:
        return self.folders["INBOX"]

    def commands(self) -> set[str]:
        return {entry[0] for entry in self.log}


class FakeImap:
    """Enough of ``imaplib.IMAP4`` for the connector. Everything the connector must never use
    (store, copy, expunge, append, delete, ...) raises and is recorded as forbidden."""

    def __init__(self, server: FakeServer) -> None:
        if server.unreachable:
            raise ConnectionRefusedError
        self.server = server
        self.folder: FakeFolder | None = None
        self.readonly = False

    def __getattr__(self, name: str) -> Any:
        self.server.log.append((f"FORBIDDEN:{name}", ()))
        raise AssertionError(f"forbidden IMAP call: {name}")

    def login(self, user: str, password: str) -> tuple[str, list[Any]]:
        self.server.log.append(("LOGIN", (user,)))  # the password is never recorded
        if self.server.refuse_login or password != self.server.password:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] secret server text")
        return "OK", [b"logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[Any]]:
        self.server.log.append(("EXAMINE" if readonly else "SELECT", (mailbox,)))
        name = mailbox.strip('"')
        if name not in self.server.folders:
            raise imaplib.IMAP4.error("no such folder")
        self.folder, self.readonly = self.server.folders[name], readonly
        return "OK", [b"1"]

    def response(self, code: str) -> tuple[str, list[Any]]:
        assert self.folder is not None
        if code == "UIDVALIDITY":
            return code, [str(self.folder.uid_validity).encode()]
        if code == "UIDNEXT":
            return code, [str(self.folder.next_uid).encode()]
        return code, [None]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        assert self.folder is not None
        self.server.log.append((f"UID {command.upper()}", args))
        if command.upper() == "SEARCH":
            if args[0] == "SINCE":
                day = datetime.strptime(args[1], "%d-%b-%Y").replace(tzinfo=UTC)
                found = [u for u, m in self.folder.messages.items() if m.received >= day]
            else:
                low = int(args[1].split(":")[0])
                found = [u for u in self.folder.messages if u >= low]
                if not found and self.folder.messages:
                    found = [max(self.folder.messages)]  # RFC 3501: "n:*" includes the newest
            return "OK", [" ".join(str(u) for u in sorted(found)).encode()]
        if command.upper() == "FETCH":
            uid = int(args[0])
            message = self.folder.messages.get(uid)
            if message is None:
                return "OK", [None]
            self.server.fetched.append(uid)
            if "BODY.PEEK" not in args[1]:
                message.flags.add("\\Seen")  # a real server marks the mail as read
            head = f"{uid} (UID {uid} BODY[]<0> {{{len(message.raw)}}}".encode()
            return "OK", [(head, message.raw), b")"]
        message_flags = self.server.log
        message_flags.append((f"FORBIDDEN:{command}", args))
        raise AssertionError(f"forbidden UID command: {command}")

    def logout(self) -> tuple[str, list[Any]]:
        self.server.log.append(("LOGOUT", ()))
        return "BYE", [b"bye"]


def _settings(**changes: Any) -> Settings:
    values: dict[str, Any] = {"postgres_password": "unused-test-value", "_env_file": None}
    return Settings(**{**values, **changes})


def _account(tmp_path: Path, key: str = "test_a", **changes: Any) -> mail.MailAccount:
    password_file = tmp_path / f"pw_{key}"
    password_file.write_text(PASSWORD + "\n", encoding="utf-8")
    values: dict[str, Any] = {
        "key": key,
        "name": "Testkonto",
        "host": f"{key.replace('_', '-')}.example.invalid",
        "user": f"{key}@example.invalid",
        "password_file": str(password_file),
    }
    return mail.MailAccount.model_validate({**values, **changes})


def _parse(raw: bytes, **changes: Any) -> mail.MailRecord:
    values: dict[str, Any] = {
        "account_key": "test_a",
        "folder": "INBOX",
        "uid_validity": 1,
        "uid": 1,
        "max_chars": 20000,
        "fetched_at": NOW,
    }
    return mail.parse_message(raw, **{**values, **changes})


# --- Parsing (no database) ---------------------------------------------------------------


def test_parse_plain_mail_with_thread_headers() -> None:
    raw = make_mail(
        1,
        extra={
            "In-Reply-To": "<Eltern@Example.invalid>",
            "References": "<a@example.invalid> <Eltern@Example.invalid>",
        },
    )
    record = _parse(raw)
    assert record.sender == "Absender Eins <absender@example.invalid>"
    assert record.to == ["Empfaenger <empfaenger@example.invalid>", "zweiter@example.invalid"]
    assert record.cc == ["kopie@example.invalid"]
    assert record.subject == "Testbetreff 1"
    assert record.message_id == "test-1@example.invalid"
    assert record.in_reply_to == "eltern@example.invalid"
    assert record.references == ["a@example.invalid", "eltern@example.invalid"]
    assert record.sent_at == NOW - timedelta(days=1, minutes=1)
    assert record.text == "Testtext 1"
    assert record.attachments == [] and not record.truncated and not record.unreadable


def test_parse_html_mail_becomes_text() -> None:
    html = (
        "<html><head><title>Titel</title><style>p {color: red}</style></head><body>"
        "<p>Hallo <b>Welt</b> &amp; Test</p><script>alert(1)</script>"
        "<ul><li>Eins</li><li>Zwei</li></ul></body></html>"
    )
    msg = EmailMessage()
    msg["Subject"] = "Nur HTML"
    msg.set_content(html, subtype="html")
    record = _parse(msg.as_bytes())
    assert record.text == "Hallo Welt & Test\n\n- Eins\n\n- Zwei"
    assert "alert" not in record.text and "color" not in record.text


def test_plain_text_is_preferred_over_the_html_twin() -> None:
    record = _parse(make_mail(1, body="Nur Text", html="<p>Nur HTML</p>"))
    assert record.text == "Nur Text"
    assert record.attachments == []  # the html alternative is not an attachment


def test_attachment_only_as_name_type_and_size() -> None:
    content = b"GEHEIMER-ANHANGINHALT" * 100
    record = _parse(make_mail(1, attachment=("rechnung.pdf", "application/pdf", content)))
    assert [(a.name, a.content_type, a.size) for a in record.attachments] == [
        ("rechnung.pdf", "application/pdf", len(content))
    ]
    stored = record.model_dump_json()
    assert "GEHEIMER-ANHANGINHALT" not in stored
    assert "R0VIRUlNRVI" not in stored  # nor its base64 form


def test_text_is_limited() -> None:
    record = _parse(make_mail(1, body="x" * 5000), max_chars=1000)
    assert len(record.text) == 1000 and record.truncated


def test_encoded_subject_and_missing_headers() -> None:
    raw = (
        b"Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Inhalt ohne Absender"
    )
    record = _parse(raw)
    assert record.subject == "Grüße"
    assert record.sender is None and record.to == [] and record.sent_at is None
    assert record.message_id is None and record.text == "Inhalt ohne Absender"


def test_garbage_does_not_raise_and_does_not_lose_the_position() -> None:
    record = _parse(b"\x00\xff\xfe not a mail \x80", uid=77)
    assert record.uid == 77 and record.account_key == "test_a"


def test_unknown_charset_falls_back() -> None:
    raw = b"Subject: x\r\nContent-Type: text/plain; charset=no-such-charset\r\n\r\nText \xe4"
    assert "Text" in _parse(raw).text


def test_identity_ignores_folder_when_message_id_exists() -> None:
    a = _parse(make_mail(1), folder="INBOX", uid=5)
    b = _parse(make_mail(1), folder="Archiv", uid=900, uid_validity=7)
    assert mail.message_key(a) == mail.message_key(b)
    # Another account: another mail, even with the same Message-ID.
    assert mail.message_key(a) != mail.message_key(_parse(make_mail(1), account_key="test_b"))
    # Without Message-ID the position decides.
    c = _parse(make_mail(1, message_id=None), uid=5)
    d = _parse(make_mail(1, message_id=None), uid=6)
    assert mail.message_key(c) != mail.message_key(d)
    assert mail.message_key(c) == mail.message_key(_parse(make_mail(1, message_id=None), uid=5))


# --- Read-only guard (no database) -------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("SEARCH", ("SINCE", "01-Jan-2030")),
        ("search", ("UID", "5:*")),
        ("FETCH", ("5", "(BODY.PEEK[]<0.1000>)")),
        ("fetch", ("5", "(BODY.PEEK[])")),
    ],
)
def test_guard_allows_reading(command: str, args: tuple[str, ...]) -> None:
    mail.check_read_only_command(command, args)


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("STORE", ("5", "+FLAGS", "(\\Deleted)")),
        ("COPY", ("5", "Archiv")),
        ("EXPUNGE", ()),
        ("FETCH", ("5", "(BODY[])")),  # without PEEK: sets \Seen
        ("FETCH", ("5", "(RFC822)")),  # sets \Seen
        ("FETCH", ("5", "(BODY.PEEK[] FLAGS)")),
        ("FETCH", ("5:*", "(BODY.PEEK[])")),
        ("FETCH", ("5", "(BODY.PEEK[])", "extra")),
        ("APPEND", ("INBOX",)),
        ("MOVE", ("5", "Archiv")),
    ],
)
def test_guard_refuses_everything_that_could_change_the_mailbox(
    command: str, args: tuple[str, ...]
) -> None:
    with pytest.raises(mail.MailError):
        mail.check_read_only_command(command, args)


def test_imaplib_select_readonly_sends_examine() -> None:
    """Our call ``select(..., readonly=True)`` must reach the wire as EXAMINE."""
    sent: list[str] = []

    class Recording(imaplib.IMAP4):
        def __init__(self) -> None:  # no connection
            self.state = "AUTH"
            self.untagged_responses: dict[str, list[Any]] = {}
            self.is_readonly = False

        def _simple_command(self, name: str, *args: str) -> tuple[str, list[Any]]:
            sent.append(name)
            return "OK", [b""]

    Recording().select('"INBOX"', readonly=True)
    assert sent == ["EXAMINE"]


def test_folder_quoting_rejects_injection() -> None:
    assert mail.quote_folder("[Gmail]/All Mail") == '"[Gmail]/All Mail"'
    for bad in ('INBOX" ; DELETE', "A\\B", "A\r\nB", "Entwürfe"):
        with pytest.raises(mail.MailError):
            mail.quote_folder(bad)


def test_imap_date_does_not_depend_on_the_locale() -> None:
    assert mail._imap_date(datetime(2030, 3, 5, tzinfo=UTC)) == "05-Mar-2030"


# --- Configuration (no database) ---------------------------------------------------------


def test_template_is_valid_and_has_no_real_data() -> None:
    template = Path(__file__).parents[2] / "config.example" / "mail.json"
    config = mail.MailConfig.model_validate_json(template.read_text(encoding="utf-8"))
    assert [a.key for a in config.accounts] == ["ionos_a", "ionos_b", "gmail"]
    assert all(a.user.endswith("@example.invalid") for a in config.accounts)
    assert all(a.password_file.startswith("/run/secrets/") for a in config.accounts)


def _config(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "key": "test_a",
        "name": "Testkonto",
        "host": "imap.example.invalid",
        "user": "u@example.invalid",
        "password_file": "/run/secrets/x",
    }
    return {**values, **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"unknown": 1},
        {"key": "Gross Klein"},
        {"port": 0},
        {"port": 70000},
        {"host": "imap.example.invalid/evil"},
        {"folders": []},
        {"folders": ["INBOX", "INBOX"]},
        {"folders": ['IN"BOX']},
        {"user": "u\r\nA1 DELETE"},
        {"password_file": ""},
        {"password": "klartext"},
    ],
)
def test_account_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        mail.MailAccount.model_validate(_config(**changes))


def test_duplicate_account_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        mail.MailConfig.model_validate({"accounts": [_config(), _config()]})


def test_load_accounts_errors_are_explicit(tmp_path: Path) -> None:
    with pytest.raises(mail.MailError, match="VANTA_MAIL_CONFIG_PATH"):
        mail.load_accounts(None)
    with pytest.raises(mail.MailError, match="unusable"):
        mail.load_accounts(tmp_path / "missing.json")
    broken = tmp_path / "mail.json"
    broken.write_text("{kaputt", encoding="utf-8")
    with pytest.raises(mail.MailError, match="unusable"):
        mail.load_accounts(broken)
    ok = tmp_path / "ok.json"
    ok.write_text(
        json.dumps({"accounts": [_config(), _config(key="test_b", enabled=False)]}),
        encoding="utf-8",
    )
    assert [a.key for a in mail.load_accounts(ok)] == ["test_a"]


def test_password_file_errors_do_not_reveal_anything(tmp_path: Path) -> None:
    account = _account(tmp_path)
    assert mail.read_password(account) == PASSWORD
    Path(account.password_file).write_text("\n", encoding="utf-8")
    with pytest.raises(mail.MailError, match="leer"):
        mail.read_password(account)
    Path(account.password_file).unlink()
    with pytest.raises(mail.MailError, match="nicht lesbar"):
        mail.read_password(account)


def test_settings_defaults_match_the_issue() -> None:
    settings = _settings()
    assert settings.mail_fetch_interval_seconds == 300 and settings.mail_initial_days == 30
    with pytest.raises(ValidationError):
        _settings(mail_fetch_interval_seconds=10)


def test_env_template_lists_all_mail_settings() -> None:
    template = (Path(__file__).parents[2] / ".env.example").read_text(encoding="utf-8")
    for name in (
        "VANTA_MAIL_CONFIG_PATH",
        "MAIL_FETCH_INTERVAL_SECONDS",
        "MAIL_INITIAL_DAYS",
        "MAIL_MAX_BODY_CHARS",
        "MAIL_TIMEOUT_SECONDS",
    ):
        assert re.search(rf"^{name}=", template, re.MULTILINE), name
    assert "PASSWORD" not in template.split("# Mail (siehe")[1].split("# Überwachung")[0]


# --- Retrieval with database -------------------------------------------------------------


class Rig:
    def __init__(self, env: Env, tmp_path: Path) -> None:
        assert TEST_URL is not None
        paths = {}
        for level in (2, 3):
            paths[level] = tmp_path / f"level{level}.key"
            paths[level].write_text(generate_key_line() + "\n", encoding="utf-8")
        self.encryptor = Encryptor(FileKeyProvider(paths))  # type: ignore[arg-type]
        self.engine = create_async_engine(
            TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self.settings = _settings()
        self.servers: dict[str, FakeServer] = {}
        self.tmp_path = tmp_path
        self.env = env

    def account(self, key: str = "test_a", **changes: Any) -> mail.MailAccount:
        self.servers.setdefault(key, FakeServer())
        return _account(self.tmp_path, key, **changes)

    def connect(self, account: mail.MailAccount) -> FakeImap:
        return FakeImap(self.servers[account.key])

    def run(self, accounts: list[mail.MailAccount], now: datetime = NOW) -> mail.SyncResult:
        async def go() -> mail.SyncResult:
            result = await mail.sync(
                self.factory,
                self.encryptor,
                self.settings,
                accounts,
                user_id=1,
                now=now,
                connector=self.connect,
            )
            await process_pending(self.factory, self.encryptor, user_id=1)
            return result

        return asyncio.run(go())

    def records(self) -> list[mail.MailRecord]:
        async def go() -> list[mail.MailRecord]:
            async with self.factory() as session:
                from sqlalchemy import select

                from server.db.models import RawItem

                rows = (await session.scalars(select(RawItem).order_by(RawItem.id))).all()
                return [
                    mail.MailRecord.model_validate_json(
                        self.encryptor.decrypt(1, row.sensitivity, row.payload)
                    )
                    for row in rows
                ]

        return asyncio.run(go())


@pytest.fixture
def rig(env: Env, tmp_path: Path) -> Rig:  # noqa: F811
    return Rig(env, tmp_path)


@db
def test_new_mails_are_stored_encrypted_with_all_fields(rig: Rig) -> None:
    account = rig.account()
    folder = rig.servers["test_a"].inbox()
    folder.add(make_mail(1, subject="Geheimer Betreff", body="Geheimer Text"))
    folder.add(make_mail(2, attachment=("plan.pdf", "application/pdf", b"%PDF-" + b"x" * 500)))
    result = rig.run([account])
    assert result.accounts[0].ok and result.accounts[0].new == 2
    # Level 2, encrypted: neither subject nor text is readable in the database.
    assert rig.env.sql("SELECT DISTINCT sensitivity FROM raw_items") == [(2,)]
    payloads = rig.env.sql("SELECT payload FROM raw_items")
    assert all(b"Geheimer" not in bytes(row[0]) for row in payloads)  # type: ignore[call-overload]
    # The decrypted raw item has everything the issue asks for.
    first = rig.records()[0]
    assert (first.sender, first.subject, first.text) == (
        "Absender Eins <absender@example.invalid>",
        "Geheimer Betreff",
        "Geheimer Text",
    )
    assert first.message_id == "test-1@example.invalid" and first.sent_at is not None
    assert first.account_key == "test_a" and first.folder == "INBOX" and first.uid == 1
    second = rig.records()[1]
    assert [(a.name, a.size) for a in second.attachments] == [("plan.pdf", 505)]
    # Index rows, jobs done.
    rows = rig.env.sql(
        "SELECT account_key, folder, uid, has_attachments FROM mail_messages ORDER BY uid"
    )
    assert rows == [("test_a", "INBOX", 1, False), ("test_a", "INBOX", 2, True)]
    assert rig.env.sql("SELECT DISTINCT status FROM queue_jobs") == [("done",)]


@db
def test_repeated_retrieval_creates_no_duplicates_and_reads_only_news(rig: Rig) -> None:
    account = rig.account()
    server = rig.servers["test_a"]
    server.inbox().add(make_mail(1))
    server.inbox().add(make_mail(2))
    rig.run([account])
    server.fetched.clear()
    again = rig.run([account], now=NOW + timedelta(minutes=5))
    assert again.accounts[0].new == 0 and again.accounts[0].known == 0
    assert server.fetched == []  # nothing is fetched twice
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(2,)]
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(2,)]
    assert rig.env.sql("SELECT count(*) FROM queue_jobs") == [(2,)]
    server.inbox().add(make_mail(3))
    third = rig.run([account], now=NOW + timedelta(minutes=10))
    assert third.accounts[0].new == 1 and server.fetched == [3]
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(3,)]


@db
def test_first_retrieval_reaches_back_only_thirty_days(rig: Rig) -> None:
    account = rig.account()
    inbox = rig.servers["test_a"].inbox()
    inbox.add(make_mail(1), received=NOW - timedelta(days=45))
    inbox.add(make_mail(2), received=NOW - timedelta(days=29))
    rig.run([account])
    assert rig.env.sql("SELECT uid FROM mail_messages") == [(2,)]
    # The old mail stays out later, too: only what is newer than the last UID is read.
    rig.run([account], now=NOW + timedelta(minutes=5))
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(1,)]
    # The window is a setting.
    other = rig.account("test_b")
    rig.servers["test_b"].inbox().add(make_mail(3), received=NOW - timedelta(days=45))
    rig.settings = _settings(mail_initial_days=60)
    rig.run([other])
    assert rig.env.sql("SELECT count(*) FROM mail_messages WHERE account_key = 'test_b'") == [(1,)]


@db
def test_empty_first_run_does_not_pull_in_old_mails_later(rig: Rig) -> None:
    account = rig.account()
    inbox = rig.servers["test_a"].inbox()
    inbox.add(make_mail(1), received=NOW - timedelta(days=90))
    rig.run([account])
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(0,)]
    assert rig.env.sql("SELECT last_uid FROM mail_folder_state") == [(1,)]
    rig.run([account], now=NOW + timedelta(minutes=5))
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(0,)]


@db
def test_same_mail_in_two_folders_is_evaluated_once(rig: Rig) -> None:
    account = rig.account(folders=["INBOX", "Archiv"])
    server = rig.servers["test_a"]
    server.folders["Archiv"] = FakeFolder(uid_validity=2000)
    raw = make_mail(1)
    server.inbox().add(raw)
    server.folders["Archiv"].add(raw, uid=40)
    server.folders["Archiv"].add(make_mail(2), uid=41)
    result = rig.run([account])
    assert result.accounts[0].new == 2 and result.accounts[0].known == 1
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(2,)]
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(2,)]


@db
def test_new_uid_validity_reads_again_without_duplicates(rig: Rig) -> None:
    account = rig.account()
    server = rig.servers["test_a"]
    server.inbox().add(make_mail(1))
    server.inbox().add(make_mail(2))
    rig.run([account])
    # The server renumbers the folder: other UIDVALIDITY, other UIDs, same mails (+ a new one).
    renumbered = FakeFolder(uid_validity=5555)
    renumbered.add(make_mail(1), uid=100)
    renumbered.add(make_mail(2), uid=101)
    renumbered.add(make_mail(3), uid=102)
    server.folders["INBOX"] = renumbered
    result = rig.run([account], now=NOW + timedelta(minutes=5))
    assert result.accounts[0].new == 1 and result.accounts[0].known == 2
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(3,)]
    assert rig.env.sql("SELECT uid_validity, last_uid FROM mail_folder_state") == [(5555, 102)]


@db
def test_mail_without_message_id_is_identified_by_its_position(rig: Rig) -> None:
    account = rig.account()
    inbox = rig.servers["test_a"].inbox()
    inbox.add(make_mail(1, message_id=None))
    inbox.add(make_mail(2, message_id=None))
    rig.run([account])
    rig.run([account], now=NOW + timedelta(minutes=5))
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(2,)]


@db
def test_no_writing_imap_command_and_unread_stays_unread(rig: Rig) -> None:
    account = rig.account(folders=["INBOX", "Archiv"])
    server = rig.servers["test_a"]
    server.folders["Archiv"] = FakeFolder()
    for n in range(1, 6):
        server.inbox().add(make_mail(n, html="<p>x</p>"))
    server.folders["Archiv"].add(make_mail(9, attachment=("a.bin", "application/zip", b"z" * 50)))
    rig.run([account])
    rig.run([account], now=NOW + timedelta(minutes=5))
    # Only these commands were ever sent.
    assert server.commands() <= {"LOGIN", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}
    assert "SELECT" not in server.commands()
    assert not [name for name in server.commands() if name.startswith("FORBIDDEN")]
    # Every fetch was a BODY.PEEK.
    fetches = [args for name, args in server.log if name == "UID FETCH"]
    assert fetches and all(re.fullmatch(r"\(BODY\.PEEK\[\].*\)", args[1]) for args in fetches)
    # Nothing was marked as read, no flag at all was set.
    messages = [*server.inbox().messages.values(), *server.folders["Archiv"].messages.values()]
    assert all(message.flags == set() for message in messages)
    # The folders were opened read-only, the password never reached the log.
    assert all(PASSWORD not in repr(entry) for entry in server.log)


@db
def test_a_write_attempt_would_be_stopped_by_the_guard(rig: Rig) -> None:
    """The fake server raises on every forbidden command. Prove it by trying to send some
    through the connector's own channel, so the test above cannot pass by accident."""
    account = rig.account()
    imap = mail.ReadOnlyImap(rig.connect(account), account)
    with pytest.raises(mail.MailError):
        imap._uid("STORE", "1", "+FLAGS", "(\\Seen)")
    with pytest.raises(mail.MailError):
        imap._uid("FETCH", "1", "(BODY[])")
    assert rig.servers["test_a"].log == []  # nothing left the process


@db
def test_login_failure_is_reported_clearly_and_others_continue(rig: Rig) -> None:
    bad = rig.account("test_a")
    rig.servers["test_a"].refuse_login = True
    down = rig.account("test_b")
    rig.servers["test_b"].unreachable = True
    good = rig.account("test_c")
    rig.servers["test_c"].inbox().add(make_mail(1))
    result = rig.run([bad, down, good])
    assert [a.ok for a in result.accounts] == [False, False, True]
    assert result.accounts[2].new == 1
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(1,)]
    sources: dict[Any, Any] = {
        key: (ok, error)
        for key, ok, error in rig.env.sql(
            "SELECT source_key, last_success_at IS NOT NULL, last_error FROM data_sources"
        )
    }
    assert sources["mail.test_c"] == (True, None)
    ok_a, error_a = sources["mail.test_a"]
    assert ok_a is False and error_a is not None
    assert "Anmeldung bei Konto test_a fehlgeschlagen" in error_a and "docs/MAIL.md" in error_a
    assert "secret server text" not in error_a and PASSWORD not in error_a
    ok_b, error_b = sources["mail.test_b"]
    assert ok_b is False and error_b is not None and "test-b.example.invalid:993" in error_b
    # The overall source works as long as one account does.
    assert sources["mail"] == (True, None)


@db
def test_gmail_login_error_gives_a_hint_for_the_app_password(rig: Rig) -> None:
    account = rig.account("gmail", host="imap.gmail.com")
    rig.servers["gmail"].refuse_login = True
    result = rig.run([account])
    assert "App-Passwort" in str(result.accounts[0].error)


@db
def test_all_accounts_failing_reports_on_the_overall_source(rig: Rig) -> None:
    account = rig.account()
    rig.servers["test_a"].refuse_login = True
    rig.run([account])
    rows = rig.env.sql(
        "SELECT last_success_at, last_error FROM data_sources WHERE source_key = 'mail'"
    )
    assert rows[0][0] is None and rows[0][1]


@db
def test_no_accounts_is_an_error(rig: Rig) -> None:
    rig.run([])
    rows = rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'mail'")
    assert rows == [("Keine Konten konfiguriert",)]


@db
def test_missing_password_file_is_reported_and_recovers(rig: Rig) -> None:
    account = rig.account()
    Path(account.password_file).unlink()
    result = rig.run([account])
    assert not result.accounts[0].ok and "Passwortdatei" in str(result.accounts[0].error)
    rig.servers["test_a"].inbox().add(make_mail(1))
    account = rig.account()  # writes the file again
    result = rig.run([account], now=NOW + timedelta(minutes=5))
    assert result.accounts[0].ok and result.accounts[0].new == 1
    assert rig.env.sql("SELECT last_error FROM data_sources WHERE source_key = 'mail.test_a'") == [
        (None,)
    ]


@db
def test_unknown_folder_does_not_stop_the_other_folders(rig: Rig) -> None:
    account = rig.account(folders=["Gibt es nicht", "INBOX"])
    rig.servers["test_a"].inbox().add(make_mail(1))
    result = rig.run([account])
    assert not result.accounts[0].ok and result.accounts[0].new == 1
    assert "Gibt es nicht" in str(result.accounts[0].error)
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(1,)]


@db
def test_mail_deleted_between_search_and_fetch_is_skipped(rig: Rig) -> None:
    account = rig.account()
    inbox = rig.servers["test_a"].inbox()
    inbox.add(make_mail(1))
    inbox.add(make_mail(2))
    original = FakeImap.uid

    def vanishing(self: FakeImap, command: str, *args: str) -> tuple[str, list[Any]]:
        if command.upper() == "FETCH" and args[0] == "1":
            return "OK", [None]
        return original(self, command, *args)

    FakeImap.uid = vanishing  # type: ignore[method-assign]
    try:
        result = rig.run([account])
    finally:
        FakeImap.uid = original  # type: ignore[method-assign]
    assert result.accounts[0].ok and result.accounts[0].new == 1


@db
def test_users_are_separated(rig: Rig) -> None:
    account = rig.account()
    rig.servers["test_a"].inbox().add(make_mail(1))
    rig.run([account])
    assert rig.env.sql("SELECT DISTINCT user_id FROM mail_messages") == [(1,)]
    assert rig.env.sql("SELECT DISTINCT user_id FROM mail_folder_state") == [(1,)]
