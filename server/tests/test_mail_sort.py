"""Tests for sorting out advertising (server/ingest/mail_sort.py, server/processing/mail_sort*.py,
server/api/mail_sort.py). All content is artificial.

The IMAP server is replaced by ``FakeSortImap``: it records every command and refuses everything
that is not on the allowlist. Database tests need ``VANTA_TEST_DATABASE_URL`` (see
test_uploads.py) and DROP the public schema: use an empty throwaway database only.
"""

import asyncio
import imaplib
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from server.api.mail_sort import (
    AnswerRequest,
    get_api_settings,
    get_sort_connector,
    get_sort_factory,
)
from server.api.uploads import get_upload_encryptor
from server.db.models import MailMessage, MailSortLog, MailSortQuestion
from server.ingest import mail
from server.ingest import mail_sort as imap_sort
from server.ingest.mail_sort import MailMover, check_sort_command, has_move, parse_delimiter
from server.ingest.source_schemas import MailImapSettings
from server.ingest.source_store import create_source, set_secret
from server.processing import mail_sort
from server.processing.briefing import sort_part
from server.processing.classify import Analysis, Candidate, store_analysis
from server.processing.handlers import process_pending
from server.processing.mail_sort_model import (
    Rule,
    SentIndex,
    SortModel,
    build_sent_index,
    confidence_of,
    decide,
    extract_features,
    heuristic_logit,
    learned_logit,
    normalize_rule_value,
    protection_reason,
    rule_verdict,
    tokens_of,
    train,
)
from server.tests.test_device_auth import Env
from server.tests.test_mail import (
    NOW,
    PASSWORD,
    FakeFolder,
    FakeServer,
    Rig,
    _account,
    _parse,
    _settings,
)
from server.tests.test_uploads import (
    TEST_URL,
    env,  # noqa: F401 - env is a fixture
)

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

SORT_FOLDER = "VANTA/Aussortiert"


# --- Fake IMAP server with MOVE ------------------------------------------------------------


Reply = tuple[str, list[Any]]  # ``list`` is hidden inside the class by the method of that name


class FakeSortImap:
    """Enough of ``imaplib.IMAP4`` for the mover on top of ``FakeServer`` (the same mailbox
    the read-only connector fetches from). Everything that is not allowed raises."""

    ALLOWED = {
        "LOGIN",
        "CAPABILITY",
        "LIST",
        "CREATE",
        "SELECT",
        "UID SEARCH",
        "UID MOVE",
        "LOGOUT",
    }

    def __init__(self, server: FakeServer, *, move: bool = True, delimiter: str = "/") -> None:
        if server.unreachable:
            raise ConnectionRefusedError
        self.server = server
        self.move = move
        self.delimiter = delimiter
        self.name: str | None = None

    def __getattr__(self, name: str) -> Any:
        self.server.log.append((f"FORBIDDEN:{name}", ()))
        raise AssertionError(f"forbidden IMAP call: {name}")

    def _log(self, command: str, *args: Any) -> None:
        self.server.log.append((command, args))

    def login(self, user: str, password: str) -> Reply:
        self._log("LOGIN", user)
        if password != self.server.password:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] secret server text")
        return "OK", [b"logged in"]

    def capability(self) -> Reply:
        self._log("CAPABILITY")
        caps = b"IMAP4rev1 UIDPLUS" + (b" MOVE" if self.move else b"")
        return "OK", [caps]

    def list(self, directory: str = '""', pattern: str = "*") -> Reply:
        self._log("LIST", directory, pattern)
        sep = self.delimiter
        if pattern == '""':
            return "OK", [f'(\\HasNoChildren) "{sep}" ""'.encode()]
        name = pattern.strip('"')
        if name in self.server.folders:
            return "OK", [f'(\\HasNoChildren) "{sep}" "{name}"'.encode()]
        return "OK", [None]

    def create(self, mailbox: str) -> Reply:
        self._log("CREATE", mailbox)
        self.server.folders.setdefault(mailbox.strip('"'), FakeFolder(uid_validity=2000))
        return "OK", [b"created"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> Reply:
        self._log("EXAMINE" if readonly else "SELECT", mailbox)
        name = mailbox.strip('"')
        if name not in self.server.folders:
            raise imaplib.IMAP4.error("no such folder")
        self.name = name
        return "OK", [b"1"]

    def response(self, code: str) -> Reply:
        assert self.name is not None
        if code == "UIDVALIDITY":
            return code, [str(self.server.folders[self.name].uid_validity).encode()]
        return code, [None]

    def uid(self, command: str, *args: str) -> Reply:
        assert self.name is not None
        folder = self.server.folders[self.name]
        self._log(f"UID {command.upper()}", *args)
        if command.upper() == "SEARCH":
            only_uid = int(args[1]) if args[0] == "UID" else None
            wanted = args[-1].strip('"')
            found = [
                uid
                for uid, message in folder.messages.items()
                if (only_uid is None or uid == only_uid)
                and f"<{wanted}>" in message.raw.decode("utf-8", "replace").lower()
            ]
            return "OK", [" ".join(str(u) for u in sorted(found)).encode()]
        if command.upper() == "MOVE":
            target = self.server.folders[args[1].strip('"')]
            message = folder.messages.pop(int(args[0]))
            target.add(message.raw, message.received)
            return "OK", [None]
        self._log(f"FORBIDDEN:{command}", *args)
        raise AssertionError(f"forbidden UID command: {command}")

    def logout(self) -> Reply:
        self._log("LOGOUT")
        return "BYE", [b"bye"]


def promo_mail(
    n: int,
    *,
    sender: str = "Shop <noreply@shop.example.invalid>",
    subject: str | None = None,
    body: str = "Jetzt Angebot sichern und Rabatt nutzen",
    headers: dict[str, str] | None = None,
    to: str = "Empfaenger <empfaenger@example.invalid>",
    html: str | None = None,
) -> bytes:
    """A mail with the headers of a newsletter by default."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject or f"Angebot {n}"
    msg["Date"] = format_datetime(NOW - timedelta(days=1, minutes=n))
    msg["Message-ID"] = f"<promo-{n}@shop.example.invalid>"
    for name, value in (
        {"List-Unsubscribe": "<mailto:stop@shop.example.invalid>"} if headers is None else headers
    ).items():
        msg[name] = value
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


def _unsure_mail(n: int) -> bytes:
    """Advertising by classification and List-Unsubscribe, but from a named sender: the model
    asks instead of moving."""
    return promo_mail(n, sender="Laden <info@laden.example.invalid>")


# --- Mover (no database) -------------------------------------------------------------------


def _mover(server: FakeServer, **changes: Any) -> tuple[MailMover, FakeSortImap]:
    account = mail.MailAccount.model_validate(
        {
            "key": "test_a",
            "name": "Testkonto",
            "host": "imap.mailtest.com",
            "user": "test_a@example.invalid",
            "password": PASSWORD,
            "sort_enabled": True,
            **changes,
        }
    )
    connection = FakeSortImap(server)
    mover = MailMover(connection, account)
    mover.login(PASSWORD)
    return mover, connection


def _inbox_server(*mails: bytes) -> FakeServer:
    server = FakeServer()
    for raw in mails:
        server.inbox().add(raw)
    return server


def test_folder_is_created_once_with_the_separator_of_the_server() -> None:
    server = _inbox_server()
    connection = FakeSortImap(server, delimiter=".")
    account = (
        _account(Path("."), "test_a")
        if False
        else mail.MailAccount.model_validate(
            {
                "key": "test_a",
                "name": "T",
                "host": "imap.mailtest.com",
                "user": "u@example.invalid",
                "password": PASSWORD,
                "sort_enabled": True,
            }
        )
    )
    mover = MailMover(connection, account)
    mover.ensure_folder()
    assert "VANTA.Aussortiert" in server.folders
    assert [e for e in server.log if e[0] == "CREATE"] == [("CREATE", ('"VANTA.Aussortiert"',))]
    mover.ensure_folder()  # exists now: no second CREATE
    assert len([e for e in server.log if e[0] == "CREATE"]) == 1


def test_move_goes_only_between_inbox_and_sort_folder_and_back() -> None:
    server = _inbox_server(promo_mail(1), promo_mail(2))
    mover, _ = _mover(server)
    assert mover.supports_move()
    mover.ensure_folder()
    assert mover.move_to_sort_folder(
        uid_validity=1000, uid=1, message_id="promo-1@shop.example.invalid"
    )
    assert list(server.inbox().messages) == [2]
    assert len(server.folders[SORT_FOLDER].messages) == 1
    assert mover.move_back_to_inbox("promo-1@shop.example.invalid")
    assert sorted(server.inbox().messages) == [2, 3]
    assert server.folders[SORT_FOLDER].messages == {}
    # Nothing but the allowed commands went over the wire, never a read-only EXAMINE.
    assert server.commands() <= FakeSortImap.ALLOWED
    selects = {e[1][0] for e in server.log if e[0] == "SELECT"}
    assert selects <= {'"INBOX"', f'"{SORT_FOLDER}"'}
    moves = [e[1] for e in server.log if e[0] == "UID MOVE"]
    assert moves == [("1", f'"{SORT_FOLDER}"'), ("1", '"INBOX"')]


def test_server_without_move_is_skipped_and_never_gets_a_copy() -> None:
    server = _inbox_server(promo_mail(1))
    connection = FakeSortImap(server, move=False)
    account = mail.MailAccount.model_validate(
        {
            "key": "test_a",
            "name": "T",
            "host": "imap.mailtest.com",
            "user": "u@example.invalid",
            "password": PASSWORD,
            "sort_enabled": True,
        }
    )
    mover = MailMover(connection, account)
    assert not mover.supports_move()
    assert not any(e[0].startswith(("UID COPY", "COPY")) for e in server.log)


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("STORE", ("5", "+FLAGS", "(\\Deleted)")),
        ("COPY", ("5", '"VANTA/Aussortiert"')),
        ("EXPUNGE", ()),
        ("FETCH", ("5", "(BODY[])")),
        ("APPEND", ('"INBOX"',)),
        ("MOVE", ("5", '"Trash"')),  # not one of the two folders
        ("MOVE", ("x", '"INBOX"')),  # not a UID
        ("MOVE", ("5",)),
        ("MOVE", ("5", '"INBOX"', "extra")),
    ],
)
def test_guard_refuses_everything_but_search_and_the_move(
    command: str, args: tuple[str, ...]
) -> None:
    with pytest.raises(mail.MailError):
        check_sort_command(command, args, folders=('"INBOX"', f'"{SORT_FOLDER}"'))


def test_guard_allows_search_and_the_two_moves() -> None:
    folders = ('"INBOX"', f'"{SORT_FOLDER}"')
    check_sort_command("SEARCH", ("UID", "5", "HEADER", "Message-ID", '"a@b"'), folders=folders)
    check_sort_command("MOVE", ("5", '"INBOX"'), folders=folders)
    check_sort_command("move", ("5", f'"{SORT_FOLDER}"'), folders=folders)


def test_only_inbox_and_sort_folder_can_be_opened() -> None:
    server = _inbox_server()
    server.folders["Trash"] = FakeFolder()
    mover, _ = _mover(server)
    mover.ensure_folder()
    with pytest.raises(mail.MailError):
        mover._open("Trash")  # noqa: SLF001
    assert not any(e[0] == "SELECT" and "Trash" in e[1][0] for e in server.log)


def test_move_source_must_be_the_open_folder() -> None:
    server = _inbox_server(promo_mail(1))
    mover, _ = _mover(server)
    mover.ensure_folder()
    mover._open("INBOX")  # noqa: SLF001
    with pytest.raises(mail.MailError):  # the target is the inbox but the inbox is open
        mover._uid("MOVE", "1", '"INBOX"')  # noqa: SLF001


def test_move_is_refused_when_the_mail_is_not_where_it_was() -> None:
    server = _inbox_server(promo_mail(1))
    mover, _ = _mover(server)
    mover.ensure_folder()
    # Another UIDVALIDITY: the UIDs are void.
    assert not mover.move_to_sort_folder(
        uid_validity=999, uid=1, message_id="promo-1@shop.example.invalid"
    )
    # Another mail at that UID.
    assert not mover.move_to_sort_folder(
        uid_validity=1000, uid=1, message_id="other@shop.example.invalid"
    )
    # No such UID.
    assert not mover.move_to_sort_folder(
        uid_validity=1000, uid=9, message_id="promo-1@shop.example.invalid"
    )
    assert "UID MOVE" not in server.commands()
    assert list(server.inbox().messages) == [1]


def test_restore_of_a_mail_that_is_not_in_the_sort_folder_does_nothing() -> None:
    server = _inbox_server()
    mover, _ = _mover(server)
    mover.ensure_folder()
    assert not mover.move_back_to_inbox("promo-1@shop.example.invalid")
    assert "UID MOVE" not in server.commands()


@pytest.mark.parametrize("message_id", [None, "", 'a"b@x', "a b@x", "ä@x", "a" * 301, "a\\b@x"])
def test_mail_ids_that_cannot_be_searched_safely_are_never_moved(message_id: str | None) -> None:
    assert not MailMover.searchable(message_id)


def test_the_retrieval_still_refuses_to_move() -> None:
    with pytest.raises(mail.MailError):
        mail.check_read_only_command("MOVE", ("5", f'"{SORT_FOLDER}"'))


def test_parse_delimiter_and_capabilities() -> None:
    assert parse_delimiter([b'(\\HasNoChildren) "." "INBOX"']) == "."
    assert parse_delimiter([b'(\\Noselect) "/" ""']) == "/"
    assert parse_delimiter([b'(\\Noselect) NIL ""']) is None
    assert parse_delimiter([None]) is None
    assert has_move([b"IMAP4rev1 move UIDPLUS"])
    assert not has_move([b"IMAP4rev1 UIDPLUS REMOVEMOVE"])


# --- Settings and schemas ------------------------------------------------------------------


def test_sorting_is_off_by_default_with_the_start_values_of_the_issue() -> None:
    settings = MailImapSettings.model_validate(
        {"host": "imap.mailtest.com", "user": "u@example.invalid"}
    )
    assert settings.sort_enabled is False
    assert settings.sort_folder == "VANTA/Aussortiert"
    assert settings.sort_trial_days == 7
    assert settings.sort_daily_limit == 50
    account = mail.MailAccount.model_validate(
        {"key": "a", "name": "A", "host": "imap.mailtest.com", "user": "u@example.invalid"}
    )
    assert account.sort_enabled is False


@pytest.mark.parametrize(
    "changes",
    [
        {"sort_folder": "INBOX"},
        {"sort_folder": "inbox"},
        {"sort_folder": 'a"b'},
        {"sort_folder": ""},
        {"sort_folder": "Archiv", "folders": ["INBOX", "Archiv"]},
        {"sort_trial_days": -1},
        {"sort_trial_days": 61},
        {"sort_daily_limit": 0},
        {"sort_daily_limit": 501},
        {"sort_enabled": "maybe"},
        {"sort_unknown": 1},
    ],
)
def test_source_settings_reject_bad_sort_values(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MailImapSettings.model_validate(
            {"host": "imap.mailtest.com", "user": "u@example.invalid", **changes}
        )


def test_thresholds_must_be_ordered() -> None:
    with pytest.raises(ValueError, match="ASK_THRESHOLD"):
        _settings(mail_sort_ask_threshold=90, mail_sort_auto_threshold=90)


def test_env_template_lists_the_sort_settings() -> None:
    template = (Path(__file__).parents[2] / ".env.example").read_text(encoding="utf-8")
    for name in (
        "MAIL_SORT_MIN_AGE_MINUTES",
        "MAIL_SORT_AUTO_THRESHOLD",
        "MAIL_SORT_ASK_THRESHOLD",
        "MAIL_SORT_MAX_QUESTIONS",
        "MAIL_SORT_CANDIDATE_DAYS",
    ):
        assert re.search(rf"^{name}=", template, re.MULTILINE), name


@pytest.mark.parametrize(
    "body",
    [
        {"answer": "maybe"},
        {"answer": "sort", "extra": 1},
        {"answer": "sort", "always_sender": True, "never_sender": True},
        {"answer": "keep", "always_sender": True},
        {"answer": "sort", "never_sender": True},
        {"answer": "sort", "scope": "everything"},
        {},
    ],
)
def test_answer_schema_rejects(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AnswerRequest.model_validate(body)


def test_answer_schema_accepts_the_documented_forms() -> None:
    AnswerRequest.model_validate({"answer": "sort"})
    AnswerRequest.model_validate({"answer": "sort", "always_sender": True, "scope": "domain"})
    AnswerRequest.model_validate({"answer": "keep", "never_sender": True})


# --- Features and the model (no database) --------------------------------------------------


def _record(raw: bytes) -> mail.MailRecord:
    return _parse(raw)


def _features(raw: bytes, promotional: bool | None = None) -> Any:
    analysis = (
        None if promotional is None else Analysis(urgency="background", promotional=promotional)
    )
    return extract_features(_record(raw), analysis)


def test_header_features_are_parsed_separately() -> None:
    raw = promo_mail(
        1,
        headers={
            "List-Unsubscribe": "<mailto:x@shop.example.invalid>",
            "List-Id": "<list.shop.example.invalid>",
            "Precedence": "bulk",
        },
    )
    record = _record(raw)
    assert record.unsubscribe and record.list_id and record.precedence_bulk and record.bulk
    plain = _record(promo_mail(2, headers={}))
    assert not (plain.unsubscribe or plain.list_id or plain.precedence_bulk or plain.bulk)


def test_links_and_images_are_counted_in_the_html_part() -> None:
    html = (
        "<html><body>"
        + '<a href="https://a.example.invalid">x</a>' * 3
        + "<img src='x.png'>" * 2
        + "</body></html>"
    )
    record = _record(promo_mail(1, html=html))
    assert (record.link_count, record.image_count) == (3, 2)
    text_only = _record(
        promo_mail(2, body="Siehe https://a.example.invalid und http://b.example.invalid")
    )
    assert (text_only.link_count, text_only.image_count) == (2, 0)


def test_old_stored_records_get_neutral_features() -> None:
    old = mail.MailRecord.model_validate(
        {
            "account_key": "a",
            "folder": "INBOX",
            "uid_validity": 1,
            "uid": 1,
            "fetched_at": NOW.isoformat(),
            "bulk": True,
        }
    )
    assert (old.link_count, old.image_count, old.list_id) == (0, 0, False)
    assert extract_features(old, None).unsubscribe  # only ``bulk`` is known: counted as unsubscribe


def test_features_name_sender_domain_and_words() -> None:
    features = _features(promo_mail(1, subject="Sommerrabatt für alle"))
    assert features.address == "noreply@shop.example.invalid"
    assert features.domain == "shop.example.invalid"
    assert features.automatic_sender
    assert "sommerrabatt" in features.words and "rabatt" in features.words
    tokens = tokens_of(features)
    assert "s:noreply@shop.example.invalid" in tokens and "d:shop.example.invalid" in tokens
    assert "w:sommerrabatt" in tokens


def test_clear_advertising_is_sure_enough_to_move_but_one_sign_alone_is_not() -> None:
    # Classification, List-Unsubscribe and noreply sender together.
    sure = confidence_of(_features(promo_mail(1), promotional=True), None)
    assert sure >= 90
    # The classification alone (a personal mail the model took for advertising).
    personal = promo_mail(2, sender="Anna <anna@example.invalid>", headers={})
    alone = confidence_of(_features(personal, promotional=True), None)
    assert 40 <= alone < 60
    # A normal mail is far below the question threshold.
    assert confidence_of(_features(personal, promotional=False), None) < 10
    # Header signs without the classification are not enough even to ask.
    assert confidence_of(_features(promo_mail(3)), None) < 60
    # Classification plus List-Unsubscribe from a named sender: ask, do not move.
    unsure = confidence_of(_features(_unsure_mail(4), promotional=True), None)
    assert 60 <= unsure < 90


def test_heuristic_is_a_pure_function() -> None:
    features = _features(promo_mail(1), promotional=True)
    assert heuristic_logit(features) == heuristic_logit(features)


def test_answers_change_the_model_and_the_confidence() -> None:
    raw = promo_mail(1, sender="Laden <info@laden.example.invalid>", headers={"List-Id": "<x.y>"})
    features = _features(raw)
    base = confidence_of(features, None)
    tokens = tokens_of(features)
    sorted_out = train([(True, tokens), (True, tokens)])
    kept = train([(False, tokens), (False, tokens)])
    assert confidence_of(features, sorted_out) > base > confidence_of(features, kept)
    # The model is a function of the labels: the order does not matter.
    labels = [(True, tokens), (False, ["s:other@x"]), (True, ["w:foo"])]
    assert train(labels).model_dump() == train(list(reversed(labels))).model_dump()


def test_the_learned_part_is_limited() -> None:
    tokens = [f"s:a{i}@x" for i in range(50)]
    model = train([(True, tokens)] * 5)
    assert learned_logit(model, tokens) <= 6.0
    assert learned_logit(SortModel(), tokens) == 0.0  # nothing learned yet
    assert learned_logit(model, ["s:unknown@x"]) == 0.0


def test_words_seen_once_are_not_kept() -> None:
    model = train([(True, ["w:einmal", "s:a@x"]), (True, ["w:zweimal"]), (True, ["w:zweimal"])])
    assert "w:einmal" not in model.pos and "w:zweimal" in model.pos and "s:a@x" in model.pos


# --- Rules and protections -----------------------------------------------------------------


def test_rules_exact_sender_beats_domain_and_never_beats_always() -> None:
    rules = [
        Rule("domain", "always", "shop.example.invalid"),
        Rule("sender", "never", "chef@shop.example.invalid"),
    ]
    assert rule_verdict(rules, "news@shop.example.invalid") == "always"
    assert rule_verdict(rules, "chef@shop.example.invalid") == "never"
    assert rule_verdict(rules, "x@other.example.invalid") is None
    both = [Rule("sender", "always", "a@x.invalid"), Rule("sender", "never", "a@x.invalid")]
    assert rule_verdict(both, "a@x.invalid") == "never"
    assert rule_verdict(rules, "") is None


def test_rule_values_are_normalized() -> None:
    assert normalize_rule_value("sender", "  Anna@Example.INVALID ") == "anna@example.invalid"
    assert normalize_rule_value("domain", "@Shop.Example.Invalid") == "shop.example.invalid"


MIN_AGE = timedelta(minutes=10)
LONG_AGO = NOW - timedelta(hours=2)
NO_SENT = SentIndex(frozenset(), frozenset(), frozenset())


def _protect(
    raw: bytes | None = None, analysis: Analysis | None = None, **changes: Any
) -> str | None:
    record = _record(raw or promo_mail(1))
    values: dict[str, Any] = {
        "verdict": None,
        "sent": NO_SENT,
        "received_at": LONG_AGO,
        "now": NOW,
        "min_age": MIN_AGE,
    }
    return protection_reason(
        record,
        analysis if analysis is not None else Analysis(urgency="background"),
        **{**values, **changes},
    )


def test_nothing_protects_an_old_plain_advertisement() -> None:
    assert _protect() is None


def test_protection_too_recent() -> None:
    assert _protect(received_at=NOW - timedelta(minutes=9)) == "too_recent"
    assert _protect(received_at=NOW - timedelta(minutes=10)) is None


def test_protection_never_list() -> None:
    assert _protect(verdict="never") == "never_list"


def test_protection_when_the_user_wrote_to_the_sender() -> None:
    sent = build_sent_index([_record(promo_mail(9, to="Shop <noreply@shop.example.invalid>"))])
    assert _protect(sent=sent) == "wrote_to_sender"


def test_protection_for_a_thread_with_an_own_answer() -> None:
    answer = _record(
        promo_mail(
            9,
            to="x@other.example.invalid",
            headers={"In-Reply-To": "<promo-1@shop.example.invalid>"},
        )
    )
    sent = build_sent_index([answer])
    assert _protect(sent=sent) == "own_thread"  # the user answered this very mail
    reply = promo_mail(2, headers={"In-Reply-To": f"<{answer.message_id}>"})
    assert _protect(reply, sent=sent) == "own_thread"  # it answers something the user wrote


def test_protection_for_action_required_and_deadline() -> None:
    assert _protect(analysis=Analysis(urgency="now", action_required=True)) == "action_required"
    assert (
        _protect(analysis=Analysis(urgency="background", deadline=date(2030, 1, 20))) == "deadline"
    )


def test_always_rule_does_not_lift_a_protection() -> None:
    sent = build_sent_index([_record(promo_mail(9, to="noreply@shop.example.invalid"))])
    assert _protect(verdict="always", sent=sent) == "wrote_to_sender"
    assert _protect(verdict="always", analysis=Analysis(urgency="now", action_required=True))


def test_decide_has_three_levels() -> None:
    kw: dict[str, Any] = {
        "verdict": None,
        "auto_threshold": 90,
        "ask_threshold": 60,
        "auto_allowed": True,
        "trial": False,
    }
    assert decide(95, **kw).action == "move"
    assert decide(90, **kw).action == "move"
    assert decide(89, **kw).action == "ask"
    assert decide(60, **kw).action == "ask"
    assert decide(59, **kw).action == "none"


def test_decide_trial_and_missing_permission_only_ask() -> None:
    kw: dict[str, Any] = {"verdict": None, "auto_threshold": 90, "ask_threshold": 60}
    assert decide(99, auto_allowed=True, trial=True, **kw).action == "ask"
    assert decide(99, auto_allowed=False, trial=False, **kw).action == "ask"


def test_decide_always_rule_counts_as_full_confidence() -> None:
    d = decide(
        10, verdict="always", auto_threshold=90, ask_threshold=60, auto_allowed=True, trial=False
    )
    assert (d.action, d.confidence) == ("move", 100)


def test_briefing_part_lists_questions_and_the_count() -> None:
    now = datetime.now(UTC)
    questions = [
        mail_sort.OpenQuestion(
            uuid.uuid4(), "a", f"Shop <s{i}@x.invalid>", f"Betreff {i}", "Kurz", 70 + i, now
        )
        for i in range(12)
    ]
    section = sort_part(questions, moved_today=3, count=10)
    assert section is not None and section.key == "sort" and section.title == "Aussortieren?"
    assert len(section.items) == 10
    assert section.summary == "Heute aussortiert: 3. Die Liste steht in der App."
    assert section.items[0].id == f"mail:{questions[0].mail_id}"
    assert "Sicherheit 70 Prozent" in (section.items[0].detail or "")
    assert sort_part([], moved_today=0, count=10) is None
    only_count = sort_part([], moved_today=2, count=10)
    assert only_count is not None and only_count.items == []


# --- Database: the run per account ---------------------------------------------------------


class SortRig(Rig):
    def __init__(self, env: Env, tmp_path: Path) -> None:
        super().__init__(env, tmp_path)
        app: Any = env.client.app
        # The API and these tests must use the same keys.
        self.encryptor = app.dependency_overrides[get_upload_encryptor]()
        app.dependency_overrides[get_sort_factory] = lambda: self.factory
        app.dependency_overrides[get_sort_connector] = lambda: self.sort_connect
        app.dependency_overrides[get_api_settings] = lambda: self.settings
        self.later = datetime.now(UTC) + timedelta(hours=1)
        self.move_supported = True
        self.account_changes: dict[str, Any] = {}

    def sort_connect(self, account: mail.MailAccount) -> FakeSortImap:
        return FakeSortImap(self.servers[account.key], move=self.move_supported)

    def sort_account(self, **changes: Any) -> mail.MailAccount:
        values: dict[str, Any] = {
            "folders": ["INBOX", "Sent"],
            "sort_enabled": True,
            "sort_trial_days": 0,
            **self.account_changes,
            **changes,
        }
        return self.account("test_a", **values)

    def add_inbox(self, raw: bytes) -> int:
        self.servers.setdefault("test_a", FakeServer())
        return self.servers["test_a"].inbox().add(raw)

    def add_sent(self, raw: bytes) -> None:
        server = self.servers.setdefault("test_a", FakeServer())
        server.folders.setdefault("Sent", FakeFolder(uid_validity=3000)).add(raw)

    def fetch(self, account: mail.MailAccount) -> None:
        self.run([account], now=NOW)

    def mail_id(self, number: int) -> str:
        rows = self.env.sql(
            "SELECT m.id FROM mail_messages m JOIN raw_items r ON r.id = m.raw_item_id "
            f"WHERE m.uid = {number} AND m.folder = 'INBOX'"
        )
        return str(rows[0][0])

    def classify(self, mail_id: str, **fields: Any) -> None:
        analysis = Analysis(urgency=fields.pop("urgency", "background"), **fields)

        async def go() -> None:
            async with self.factory() as session:
                await store_analysis(
                    session,
                    self.encryptor,
                    user_id=1,
                    candidate=Candidate("mail", uuid.UUID(mail_id), 2, "", ""),
                    depth="full",
                    method="rules",
                    analysis=analysis,
                )
                await session.commit()

        asyncio.run(go())

    def sort(
        self, account: mail.MailAccount, *, evaluate: bool = True, now: datetime | None = None
    ) -> mail_sort.SortResult:
        return asyncio.run(
            mail_sort.sort_account(
                self.factory,
                self.encryptor,
                self.settings,
                account,
                user_id=1,
                now=now or self.later,
                connector=self.sort_connect,
                evaluate=evaluate,
            )
        )

    def inbox_uids(self) -> list[int]:
        return sorted(self.servers["test_a"].inbox().messages)

    def sort_folder_uids(self) -> list[int]:
        folder = self.servers["test_a"].folders.get(SORT_FOLDER)
        return sorted(folder.messages) if folder else []


@pytest.fixture
def sort_rig(env: Env, tmp_path: Path) -> SortRig:  # noqa: F811
    return SortRig(env, tmp_path)


def _sure_advertisement(rig: SortRig, n: int = 1, **kw: Any) -> str:
    """Mail in the inbox, fetched and classified as advertising, sure enough to move."""
    rig.add_inbox(promo_mail(n, **kw))
    account = rig.sort_account()
    rig.fetch(account)
    mail_id = rig.mail_id(n)
    rig.classify(mail_id, promotional=True, action_required=False)
    return mail_id


@db
def test_sure_advertisement_is_moved_and_logged_encrypted(sort_rig: SortRig) -> None:
    rig = sort_rig
    mail_id = _sure_advertisement(rig)
    account = rig.sort_account()
    result = rig.sort(account)
    assert result.ok and result.moved == 1, result.error
    assert rig.inbox_uids() == [] and len(rig.sort_folder_uids()) == 1
    row = rig.env.sql(
        "SELECT status, reason, confidence, account_key FROM mail_sort_log "
        f"WHERE mail_id = '{mail_id}'"
    )
    assert row[0][:2] == ("moved", "auto") and row[0][3] == "test_a" and int(str(row[0][2])) >= 90
    # Sender and subject are not readable in the table.
    assert rig.env.sql(
        "SELECT position(convert_to('shop.example', 'UTF8') in payload) FROM mail_sort_log"
    ) == [(0,)]
    assert "SELECT" in rig.servers["test_a"].commands()
    assert rig.servers["test_a"].commands() - {"EXAMINE", "UID FETCH"} <= FakeSortImap.ALLOWED


@db
def test_a_second_run_changes_nothing(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig)
    account = rig.sort_account()
    rig.sort(account)
    again = rig.sort(account)
    assert again.ok and again.moved == 0
    assert rig.env.sql("SELECT count(*) FROM mail_sort_log") == [(1,)]
    assert len(rig.sort_folder_uids()) == 1


@db
def test_the_run_reports_to_the_self_monitoring(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig)
    rig.sort(rig.sort_account())
    assert rig.env.sql(
        "SELECT last_success_at IS NOT NULL, last_error FROM data_sources "
        "WHERE source_key = 'mail_sort.test_a'"
    ) == [(True, None)]


@db
def test_account_without_move_is_skipped_and_reported(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig)
    rig.move_supported = False
    result = rig.sort(rig.sort_account())
    assert not result.ok and "MOVE" in (result.error or "")
    assert rig.inbox_uids() == [1] and rig.sort_folder_uids() == []
    assert rig.env.sql("SELECT count(*) FROM mail_sort_log") == [(0,)]
    server = rig.servers["test_a"]
    assert not any("COPY" in e[0] or "STORE" in e[0] or "EXPUNGE" in e[0] for e in server.log)
    assert rig.env.sql(
        "SELECT last_error IS NOT NULL FROM data_sources WHERE source_key = 'mail_sort.test_a'"
    ) == [(True,)]


@db
def test_sorting_switched_off_touches_nothing(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig)
    account = rig.sort_account(sort_enabled=False)
    asyncio.run(
        mail_sort.sort_user(
            rig.factory,
            rig.encryptor,
            rig.settings,
            [account],
            user_id=1,
            now=rig.later,
            connector=rig.sort_connect,
        )
    )
    assert rig.inbox_uids() == [1]
    assert rig.env.sql("SELECT count(*) FROM mail_sort_log") == [(0,)]
    assert rig.env.sql("SELECT count(*) FROM mail_sort_questions") == [(0,)]


@db
def test_trial_mode_moves_nothing_and_asks_instead(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig)
    account = rig.sort_account(sort_trial_days=7)
    result = rig.sort(account)
    assert result.moved == 0 and result.asked == 1
    assert rig.inbox_uids() == [1]
    # After the trial the same kind of mail is moved.
    rig.add_inbox(promo_mail(2))
    rig.fetch(account)
    rig.classify(rig.mail_id(2), promotional=True, action_required=False)
    after = rig.sort(account, now=rig.later + timedelta(days=8))
    assert after.moved == 1


@db
def test_daily_limit_turns_the_rest_into_questions(sort_rig: SortRig) -> None:
    rig = sort_rig
    account = rig.sort_account(sort_daily_limit=2)
    for n in (1, 2, 3):
        rig.add_inbox(promo_mail(n))
    rig.fetch(account)
    for n in (1, 2, 3):
        rig.classify(rig.mail_id(n), promotional=True, action_required=False)
    result = rig.sort(account)
    assert result.moved == 2 and result.asked == 1
    assert len(rig.inbox_uids()) == 1
    # Within the same 24 hours nothing more is moved automatically.
    assert rig.sort(account).moved == 0


@db
def test_protections_always_hold(sort_rig: SortRig) -> None:
    rig = sort_rig
    account = rig.sort_account()
    # 1: the user wrote to this sender (Sent folder), 2: thread with an own answer,
    # 3: action required, 4: deadline, 5: too recent (checked below), 6: sender on the never list.
    rig.add_sent(
        promo_mail(50, sender="Ich <ich@example.invalid>", to="noreply@writer.example.invalid")
    )
    writer = rig.add_inbox(promo_mail(1, sender="Writer <noreply@writer.example.invalid>"))
    rig.add_sent(
        promo_mail(
            51,
            sender="Ich <ich@example.invalid>",
            to="x@other.example.invalid",
            headers={"In-Reply-To": "<promo-2@shop.example.invalid>"},
        )
    )
    thread = rig.add_inbox(promo_mail(2))
    action = rig.add_inbox(promo_mail(3))
    deadline = rig.add_inbox(promo_mail(4))
    vip = rig.add_inbox(promo_mail(6, sender="VIP <noreply@vip.example.invalid>"))
    rig.fetch(account)
    for uid in (writer, thread, vip):
        rig.classify(rig.mail_id(uid), promotional=True, action_required=False)
    rig.classify(rig.mail_id(action), promotional=True, action_required=True, urgency="now")
    rig.classify(
        rig.mail_id(deadline), promotional=True, action_required=False, deadline=date(2030, 1, 20)
    )

    async def never() -> None:
        async with rig.factory() as session:
            await mail_sort.set_rule(
                session,
                rig.encryptor,
                user_id=1,
                kind="sender",
                verdict="never",
                value="noreply@vip.example.invalid",
            )
            await session.commit()

    asyncio.run(never())
    result = rig.sort(account)
    assert result.moved == 0 and result.asked == 0, result
    assert rig.inbox_uids() == [writer, thread, action, deadline, vip]  # all five stay
    # Too recent: a sure advertisement is left alone right after it arrived.
    recent = rig.add_inbox(promo_mail(7))
    rig.fetch(account)
    rig.classify(rig.mail_id(recent), promotional=True, action_required=False)
    fresh = rig.sort(account, now=datetime.now(UTC) + timedelta(minutes=2))
    assert fresh.moved == 0 and rig.sort_folder_uids() == []
    assert recent in rig.inbox_uids()
    # Ten minutes later the same mail is moved: only the age protected it.
    assert rig.sort(account, now=datetime.now(UTC) + timedelta(minutes=30)).moved == 1


@db
def test_without_a_sent_folder_nothing_moves_automatically(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(promo_mail(1))
    account = rig.sort_account(folders=["INBOX"])
    rig.fetch(account)
    rig.classify(rig.mail_id(1), promotional=True, action_required=False)
    result = rig.sort(account)
    assert result.moved == 0 and result.asked == 1 and "no_sent_folder" in result.notes


@db
def test_without_classification_a_mail_is_not_moved(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(promo_mail(1))
    account = rig.sort_account()
    rig.fetch(account)
    assert rig.sort(account).moved == 0


@db
def test_unsure_mail_becomes_one_question_only_once(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(_unsure_mail(1))
    account = rig.sort_account()
    rig.fetch(account)
    rig.classify(rig.mail_id(1), promotional=True, action_required=False)  # medium confidence
    assert rig.sort(account).asked == 1
    assert rig.sort(account).asked == 0
    assert rig.env.sql("SELECT count(*), min(status) FROM mail_sort_questions") == [(1, "open")]
    assert rig.inbox_uids() == [1]


@db
def test_answers_move_train_and_set_rules(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(_unsure_mail(1))
    account = rig.sort_account()
    rig.fetch(account)
    mail_id = rig.mail_id(1)
    rig.classify(mail_id, promotional=True, action_required=False)
    rig.sort(account)
    api = _Api(rig)
    answer = api.answer(mail_id, {"answer": "sort", "always_sender": True})
    assert answer.status_code == 200 and answer.json() == {"status": "done"}, answer.text
    assert rig.inbox_uids() == [] and len(rig.sort_folder_uids()) == 1
    assert rig.env.sql("SELECT status FROM mail_sort_questions") == [("sort",)]
    assert rig.env.sql("SELECT is_promotional FROM mail_sort_labels") == [(True,)]
    assert rig.env.sql("SELECT label_count FROM mail_sort_models") == [(1,)]
    assert rig.env.sql("SELECT kind, verdict FROM mail_sort_rules") == [("sender", "always")]
    assert api.answer(mail_id, {"answer": "sort"}).status_code == 200  # repeated: harmless
    assert api.answer(mail_id, {"answer": "keep"}).status_code == 409
    assert rig.env.sql("SELECT count(*) FROM mail_sort_log") == [(1,)]


@db
def test_keep_answer_leaves_the_mail_and_never_asks_again(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(_unsure_mail(1))
    account = rig.sort_account()
    rig.fetch(account)
    mail_id = rig.mail_id(1)
    rig.classify(mail_id, promotional=True, action_required=False)
    rig.sort(account)
    api = _Api(rig)
    assert api.answer(mail_id, {"answer": "keep", "never_sender": True}).status_code == 200
    assert rig.env.sql("SELECT is_promotional FROM mail_sort_labels") == [(False,)]
    assert rig.env.sql("SELECT verdict FROM mail_sort_rules") == [("never",)]
    result = rig.sort(account)
    assert result.moved == 0 and result.asked == 0 and rig.inbox_uids() == [1]


@db
def test_answer_while_the_server_is_unreachable_is_kept_and_done_later(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(_unsure_mail(1))
    account = rig.sort_account()
    rig.fetch(account)
    mail_id = rig.mail_id(1)
    rig.classify(mail_id, promotional=True, action_required=False)
    rig.sort(account)
    rig.servers["test_a"].unreachable = True
    api = _Api(rig)
    answer = api.answer(mail_id, {"answer": "sort"})
    assert answer.status_code == 200 and answer.json() == {"status": "pending"}
    assert rig.inbox_uids() == [1]
    rig.servers["test_a"].unreachable = False
    assert rig.sort(account, evaluate=False).moved == 1
    assert rig.inbox_uids() == []


@db
def test_restore_brings_the_mail_back_and_it_is_never_moved_again(sort_rig: SortRig) -> None:
    rig = sort_rig
    mail_id = _sure_advertisement(rig)
    account = rig.sort_account()
    rig.sort(account)
    api = _Api(rig)
    listed = api.get("/v1/mail-sort/sorted").json()["sorted"]
    assert [e["id"] for e in listed] == [mail_id] and listed[0]["status"] == "moved"
    restored = api.post(f"/v1/mail-sort/sorted/{mail_id}/restore")
    assert restored.status_code == 200 and restored.json() == {"status": "done"}, restored.text
    assert len(rig.inbox_uids()) == 1 and rig.sort_folder_uids() == []
    assert rig.env.sql("SELECT status FROM mail_sort_log") == [("restored",)]
    assert rig.env.sql("SELECT is_promotional FROM mail_sort_labels") == [(False,)]
    # Counts as "not advertising" and is not moved again.
    assert rig.sort(account).moved == 0
    assert len(rig.inbox_uids()) == 1
    assert api.post(f"/v1/mail-sort/sorted/{mail_id}/restore").status_code == 200  # idempotent
    assert api.post(f"/v1/mail-sort/sorted/{uuid.uuid4()}/restore").status_code == 404


@db
def test_interrupted_move_is_completed_or_dropped(sort_rig: SortRig) -> None:
    rig = sort_rig
    mail_id = _sure_advertisement(rig)
    account = rig.sort_account()
    rig.sort(account)
    rig.env.sql("UPDATE mail_sort_log SET status = 'pending'")  # crash after the move
    again = rig.sort(account)
    assert again.ok
    assert rig.env.sql("SELECT status FROM mail_sort_log") == [("moved",)]
    # Crash before the move: the mail is still in the inbox, the row is dropped and redone.
    rig.servers["test_a"].folders[SORT_FOLDER].messages.clear()
    rig.add_inbox(promo_mail(1))  # back in the inbox (a new UID)
    rig.env.sql("UPDATE mail_sort_log SET status = 'pending'")
    rig.sort(account, evaluate=False)
    assert rig.env.sql(f"SELECT count(*) FROM mail_sort_log WHERE mail_id = '{mail_id}'") == [(0,)]


@db
def test_mail_that_left_the_inbox_in_the_meantime_is_not_logged(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig)
    rig.servers["test_a"].inbox().messages.clear()  # the user moved it by hand
    result = rig.sort(rig.sort_account())
    assert result.ok and result.moved == 0
    assert rig.env.sql("SELECT count(*) FROM mail_sort_log") == [(0,)]


@db
def test_nothing_is_ever_deleted_or_flagged_on_the_server(sort_rig: SortRig) -> None:
    rig = sort_rig
    _sure_advertisement(rig, 1)
    _sure_advertisement(rig, 2)
    account = rig.sort_account()
    rig.sort(account)
    server = rig.servers["test_a"]
    assert server.commands() - {"EXAMINE", "UID FETCH"} <= FakeSortImap.ALLOWED
    assert not any(c.startswith("FORBIDDEN") for c in server.commands())
    total = len(rig.sort_folder_uids()) + len(rig.inbox_uids())
    assert total == 2  # nothing got lost


@db
def test_answers_change_the_model_for_later_mails(sort_rig: SortRig) -> None:
    rig = sort_rig
    account = rig.sort_account()
    for n in (1, 2):
        rig.add_inbox(
            promo_mail(n, sender="Laden <info@laden.example.invalid>", headers={"List-Id": "<l.x>"})
        )
    rig.fetch(account)
    for n in (1, 2):
        rig.classify(rig.mail_id(n), promotional=True, action_required=False)
    before = confidence_of(
        _features(
            promo_mail(3, sender="Laden <info@laden.example.invalid>", headers={"List-Id": "<l.x>"})
        ),
        None,
    )
    rig.sort(account)
    api = _Api(rig)
    for n in (1, 2):
        api.answer(rig.mail_id(n), {"answer": "sort"})

    async def model() -> SortModel | None:
        async with rig.factory() as session:
            return await mail_sort.load_model(session, rig.encryptor, user_id=1)

    learned = asyncio.run(model())
    assert learned is not None and learned.n_pos == 2
    features = _features(
        promo_mail(3, sender="Laden <info@laden.example.invalid>", headers={"List-Id": "<l.x>"})
    )
    assert confidence_of(features, learned) > before


@db
def test_users_are_separated(sort_rig: SortRig) -> None:
    rig = sort_rig
    mail_id = _sure_advertisement(rig)
    rig.sort(rig.sort_account())
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")

    async def other() -> tuple[list[Any], list[Any], list[Any]]:
        async with rig.factory() as session:
            sorted_mails = await mail_sort.list_sorted(
                session, rig.encryptor, user_id=2, since=datetime(2000, 1, 1, tzinfo=UTC)
            )
            questions = await mail_sort.open_questions(session, rig.encryptor, user_id=2, limit=10)
            rules = await mail_sort.load_rules(session, rig.encryptor, user_id=2)
            answer = await mail_sort.answer_question(
                session,
                rig.encryptor,
                user_id=2,
                mail_id=uuid.UUID(mail_id),
                answer="sort",
                rule=None,
                now=NOW,
            )
            restore = await mail_sort.request_restore(
                session, rig.encryptor, user_id=2, mail_id=uuid.UUID(mail_id), now=NOW
            )
            assert answer.outcome == "not_found" and restore.outcome == "not_found"
            return sorted_mails, questions, rules

    assert asyncio.run(other()) == ([], [], [])
    rows = asyncio.run(_log_rows(rig))
    assert {r.user_id for r in rows} == {1}


async def _log_rows(rig: SortRig) -> list[MailSortLog]:
    async with rig.factory() as session:
        return list((await session.scalars(select(MailSortLog))).all())


# --- Database: endpoints -------------------------------------------------------------------


class _Api:
    def __init__(self, rig: SortRig) -> None:
        self.rig = rig
        self.env = rig.env
        self.device = rig.env.register()
        asyncio.run(self._source())

    async def _source(self) -> None:
        async with self.rig.factory() as session:
            created = await create_source(
                session,
                user_id=1,
                kind="mail_imap",
                source_key="test_a",
                display_name="Testkonto",
                settings={
                    "host": "imap.mailtest.com",
                    "user": "test_a@example.invalid",
                    "folders": ["INBOX", "Sent"],
                    "sort_enabled": True,
                    "sort_trial_days": 0,
                },
            )
            await set_secret(
                session, self.rig.encryptor, user_id=1, source_id=created.id, secret=PASSWORD
            )
            await session.commit()

    def get(self, path: str) -> Any:
        return self.env.client.get(
            path, headers=self.env.signed(self.device, method="GET", path=path)
        )

    def post(self, path: str, body: dict[str, Any] | bytes | None = None) -> Any:
        raw = (
            b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        )
        headers = self.env.signed(self.device, method="POST", path=path, body=raw)
        headers["Content-Type"] = "application/json"
        return self.env.client.post(path, content=raw, headers=headers)

    def answer(self, mail_id: str, body: dict[str, Any] | bytes) -> Any:
        return self.post(f"/v1/mail-sort/questions/{mail_id}/answer", body)

    def delete(self, path: str) -> Any:
        return self.env.client.delete(
            path, headers=self.env.signed(self.device, method="DELETE", path=path)
        )


@db
def test_endpoints_need_a_signature(env: Env) -> None:  # noqa: F811
    for method, path in (
        ("get", "/v1/mail-sort/questions"),
        ("get", "/v1/mail-sort/sorted"),
        ("get", "/v1/mail-sort/rules"),
        ("get", "/v1/mail-sort/trials"),
        ("post", f"/v1/mail-sort/questions/{uuid.uuid4()}/answer"),
        ("post", f"/v1/mail-sort/sorted/{uuid.uuid4()}/restore"),
        ("delete", f"/v1/mail-sort/rules/{uuid.uuid4()}"),
    ):
        assert getattr(env.client, method)(path).status_code == 401, path


@db
def test_questions_are_listed_and_rejected_inputs_change_nothing(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.add_inbox(_unsure_mail(1))
    account = rig.sort_account()
    rig.fetch(account)
    mail_id = rig.mail_id(1)
    rig.classify(mail_id, promotional=True, action_required=False, summary="Ein Angebot")
    rig.sort(account)
    api = _Api(rig)
    questions = api.get("/v1/mail-sort/questions").json()["questions"]
    assert len(questions) == 1
    question = questions[0]
    assert question["id"] == mail_id and question["subject"] == "Angebot 1"
    assert question["summary"] == "Ein Angebot" and 60 <= question["confidence"] < 90
    for bad in (
        {"answer": "maybe"},
        {"answer": "sort", "extra": 1},
        {"answer": "sort", "always_sender": True, "never_sender": True},
        b"not json",
        b"",
    ):
        assert api.answer(mail_id, bad).status_code == 422
    assert api.answer("not-a-uuid", {"answer": "sort"}).status_code == 422
    assert api.answer(str(uuid.uuid4()), {"answer": "sort"}).status_code == 404
    assert rig.env.sql("SELECT status FROM mail_sort_questions") == [("open",)]
    assert rig.inbox_uids() == [1]


@db
def test_rules_can_be_listed_and_deleted(sort_rig: SortRig) -> None:
    rig = sort_rig
    mail_id = _sure_advertisement(rig)
    api = _Api(rig)
    rig.sort(rig.sort_account())
    api.post(f"/v1/mail-sort/sorted/{mail_id}/restore")
    assert api.get("/v1/mail-sort/rules").json() == {"rules": []}

    async def add() -> uuid.UUID:
        async with rig.factory() as session:
            rule_id = await mail_sort.set_rule(
                session,
                rig.encryptor,
                user_id=1,
                kind="domain",
                verdict="always",
                value="@Shop.Example.Invalid",
            )
            await session.commit()
            return rule_id

    rule_id = asyncio.run(add())
    rules = api.get("/v1/mail-sort/rules").json()["rules"]
    assert [(r["kind"], r["verdict"], r["value"]) for r in rules] == [
        ("domain", "always", "shop.example.invalid")
    ]
    assert rig.env.sql(
        "SELECT position(convert_to('shop.example', 'UTF8') in payload) FROM mail_sort_rules"
    ) == [(0,)]
    assert api.delete(f"/v1/mail-sort/rules/{rule_id}").status_code == 200
    assert api.delete(f"/v1/mail-sort/rules/{rule_id}").status_code == 404
    assert api.get("/v1/mail-sort/rules").json() == {"rules": []}


@db
def test_foreign_ids_give_404_and_nothing_is_visible(sort_rig: SortRig) -> None:
    rig = sort_rig
    mail_id = _sure_advertisement(rig)
    rig.sort(rig.sort_account())
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    api = _Api(rig)
    rig.env.sql("UPDATE devices SET user_id = 2")  # the device now belongs to the other user
    assert api.get("/v1/mail-sort/sorted").json() == {"sorted": []}
    assert api.get("/v1/mail-sort/questions").json() == {"questions": []}
    assert api.post(f"/v1/mail-sort/sorted/{mail_id}/restore").status_code == 404
    assert api.answer(mail_id, {"answer": "sort"}).status_code == 404
    assert rig.inbox_uids() == [] and len(rig.sort_folder_uids()) == 1


@db
def test_trial_start_is_listed_for_the_own_user_only(sort_rig: SortRig) -> None:
    rig = sort_rig
    rig.sort(rig.sort_account())  # the first run with sorting on records the start
    api = _Api(rig)
    trials = api.get("/v1/mail-sort/trials").json()["trials"]
    assert [t["account_key"] for t in trials] == ["test_a"]
    assert trials[0]["started_at"]
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    # The request above stored a nonce that references the device (user_id, id),
    # so it has to go before the device can move to the other user.
    rig.env.sql("DELETE FROM request_nonces")
    rig.env.sql("UPDATE devices SET user_id = 2")
    assert api.get("/v1/mail-sort/trials").json() == {"trials": []}


@db
def test_briefing_gets_the_section_and_the_count(sort_rig: SortRig) -> None:
    from server.processing import briefing

    rig = sort_rig
    rig.add_inbox(_unsure_mail(1))
    rig.add_inbox(promo_mail(2))
    account = rig.sort_account()
    rig.fetch(account)
    rig.classify(rig.mail_id(1), promotional=True, action_required=False)  # question
    rig.classify(rig.mail_id(2), promotional=True, action_required=False)  # moved
    rig.sort(account)
    now = rig.later
    day = now.astimezone(UTC).date()
    gathered = asyncio.run(
        briefing.gather(rig.factory, rig.encryptor, rig.settings, user_id=1, day=day, now=now)
    )
    section = next(s for s in gathered.sections if s.key == "sort")
    assert len(section.items) == 1 and section.items[0].text == "Angebot 1"
    assert "sort" not in gathered.failed
    text = briefing.overview_input(gathered.sections, ZoneInfo("UTC"))
    assert "Angebot 1" not in text  # questions do not go to the model


def test_settings_default_check() -> None:
    settings = _settings()
    assert (settings.mail_sort_min_age_minutes, settings.mail_sort_auto_threshold) == (10, 90)
    assert imap_sort.INBOX == "INBOX"
    assert MailMessage.__tablename__ == "mail_messages"
    assert MailSortQuestion.__tablename__ == "mail_sort_questions"
    assert SentIndex(frozenset(), frozenset(), frozenset()).wrote_to("") is False
    assert process_pending is not None
