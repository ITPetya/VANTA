"""Tests for the important list (server/processing/important.py, server/api/important.py).

All content is artificial. Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_uploads.py)
and DROP the public schema: use an empty throwaway database only.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.api.important import EntryChange, EntryRequest
from server.api.uploads import get_upload_encryptor
from server.ingest.mail import MailRecord
from server.processing import important, mail
from server.processing.briefing import MailInfo, mail_part
from server.processing.classify import Analysis
from server.processing.feed import mail_card, sort_key
from server.processing.important import (
    EntryBody,
    Matcher,
    StoredEntry,
    apply_importance,
    body_for,
    find_candidates,
    normalize_address,
    normalize_domain,
)
from server.processing.interests import Profile
from server.processing.mail_sort_model import SentIndex, protection_reason
from server.tests.test_classify import Rig
from server.tests.test_device_auth import Env
from server.tests.test_mail import _parse, make_mail
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)
BOSS = "Chefin Eins <chefin@firma.example.invalid>"


def _entry(kind: str, level: str, **body: Any) -> StoredEntry:
    return StoredEntry(uuid.uuid4(), kind, level, EntryBody(**body))  # type: ignore[arg-type]


def _mail(sender: str | None, analysis: Analysis | None, **changes: Any) -> MailInfo:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "subject": "Geheimer Betreff",
        "sender": sender,
        "folder": "INBOX",
        "received_at": NOW - timedelta(hours=3),
    }
    return MailInfo(**{**values, **changes, "analysis": analysis})


# --- Normalizing and matching -----------------------------------------------------------------


def test_addresses_and_domains_are_normalized_or_refused() -> None:
    assert (
        normalize_address("Chefin <Chefin@Firma.Example.Invalid>") == "chefin@firma.example.invalid"
    )
    assert normalize_address("keine adresse") == ""
    assert normalize_address("a@b") == ""
    assert normalize_address("x@" + "a" * 260 + ".invalid") == ""
    assert normalize_domain("@Firma.Example.Invalid") == "firma.example.invalid"
    assert normalize_domain("firma") == ""
    assert normalize_domain("firma..invalid") == ""
    assert normalize_domain("fi rma.invalid") == ""


def test_entry_shapes_follow_the_kind() -> None:
    assert body_for("address", name="", addresses=["A@x.example"], domain="").addresses == [
        "a@x.example"
    ]
    assert body_for("domain", name="", addresses=[], domain="X.example").domain == "x.example"
    person = body_for(
        "person", name="Frau  Test", addresses=["a@x.example", "b@y.example"], domain=""
    )
    assert person.label == "Frau Test"
    for bad in (
        ("address", "", [], ""),
        ("address", "", ["a@x.example", "b@x.example"], ""),
        ("address", "", ["a@x.example"], "x.example"),
        ("domain", "", [], ""),
        ("domain", "", ["a@x.example"], "x.example"),
        ("person", "", ["a@x.example"], ""),
        ("person", "Name", [], ""),
        ("address", "", ["kaputt"], ""),
    ):
        with pytest.raises(ValueError):
            body_for(bad[0], name=bad[1], addresses=bad[2], domain=bad[3])


def test_matcher_knows_addresses_persons_and_domains() -> None:
    matcher = Matcher.of(
        [
            _entry("address", "highlight", addresses=["a@x.example"]),
            _entry(
                "person", "immediate", label="Chefin", addresses=["chefin@firma.example.invalid"]
            ),
            _entry("domain", "highlight", domain="schule.example.invalid"),
        ]
    )
    assert matcher.level_of(BOSS) == "immediate"
    assert matcher.level_of("A <A@X.example>") == "highlight"
    assert matcher.level_of("lehrer@schule.example.invalid") == "highlight"
    assert matcher.level_of("x@mail.schule.example.invalid") == "highlight"
    # A longer name that only ends the same way is another domain.
    assert matcher.level_of("x@evilschule.example.invalid") is None
    assert matcher.level_of("fremd@other.example") is None
    assert matcher.level_of(None) is None and matcher.level_of("kein Absender") is None


def test_immediate_beats_highlight_for_the_same_sender() -> None:
    matcher = Matcher.of(
        [
            _entry("domain", "highlight", domain="firma.example.invalid"),
            _entry("address", "immediate", addresses=["chefin@firma.example.invalid"]),
        ]
    )
    assert matcher.level_of(BOSS) == "immediate"
    assert matcher.level_of("kollege@firma.example.invalid") == "highlight"


def test_importance_raises_the_classification() -> None:
    quiet = Analysis(urgency="background", promotional=True)
    assert apply_importance(quiet, None) is quiet
    highlighted = apply_importance(quiet, "highlight")
    assert highlighted is not None
    assert highlighted.urgency == "next_window" and highlighted.promotional is False
    # "highlight" never lowers an urgent mail.
    now = apply_importance(Analysis(urgency="now"), "highlight")
    assert now is not None and now.urgency == "now"
    immediate = apply_importance(Analysis(urgency="next_window"), "immediate")
    assert immediate is not None and immediate.urgency == "now"
    # Not classified yet: still treated as important, without claiming an action.
    fresh = apply_importance(None, "immediate")
    assert fresh is not None and fresh.urgency == "now" and not fresh.action_required


def test_important_senders_are_protected_from_sorting_out() -> None:
    record = _parse(make_mail(1))
    args: dict[str, Any] = {
        "verdict": "always",
        "sent": SentIndex(frozenset(), frozenset(), frozenset()),
        "received_at": NOW - timedelta(days=30),
        "now": NOW,
        "min_age": timedelta(0),
    }
    assert protection_reason(record, None, **args) is None
    assert protection_reason(record, None, important=True, **args) == "important_list"


# --- Effect in briefing and feed ---------------------------------------------------------------


def test_important_mail_gets_a_card_without_action_needed() -> None:
    quiet = Analysis(summary="Nur zur Info.", urgency="next_window", action_required=False)
    plain = _mail(BOSS, quiet)
    assert mail_card(plain, Profile(), today=NOW.date()) is None
    immediate = mail_card(
        _mail(BOSS, apply_importance(quiet, "immediate"), important="immediate"),
        Profile(),
        today=NOW.date(),
    )
    assert immediate is not None
    assert immediate.priority == 3 and immediate.important
    assert "Wichtig-Liste" in immediate.reason and "Betreff" not in immediate.text
    soft = mail_card(
        _mail(BOSS, apply_importance(quiet, "highlight"), important="highlight"),
        Profile(),
        today=NOW.date(),
    )
    assert soft is not None and soft.priority == 2
    # Even an unclassified mail of the list is shown.
    fresh = mail_card(
        _mail(BOSS, apply_importance(None, "highlight"), important="highlight"),
        Profile(),
        today=NOW.date(),
    )
    assert fresh is not None and fresh.text == "Neue wichtige Mail"


def test_important_cards_stand_above_other_unread_cards() -> None:
    quiet = Analysis(urgency="next_window")
    urgent = mail_card(
        _mail(BOSS, Analysis(urgency="now", action_required=True)), Profile(), today=NOW.date()
    )
    soft = mail_card(
        _mail(BOSS, apply_importance(quiet, "highlight"), important="highlight"),
        Profile(),
        today=NOW.date(),
    )
    assert urgent is not None and soft is not None
    assert urgent.priority > soft.priority
    assert sort_key(soft) < sort_key(urgent)


def test_briefing_lists_important_mails_first_even_without_action() -> None:
    quiet = Analysis(summary="Nur zur Info.", urgency="next_window", action_required=False)
    urgent = _mail(
        "Anderer <anderer@x.example>",
        Analysis(summary="Dringend.", urgency="now", action_required=True),
        received_at=NOW - timedelta(minutes=5),
    )
    listed = _mail(BOSS, apply_importance(quiet, "highlight"), important="highlight")
    other = _mail("Dritter <dritter@x.example>", quiet)
    section = mail_part([urgent, other, listed], now=NOW, new_days=1, count=5, sent_words=["sent"])
    assert section is not None
    assert [i.id for i in section.items] == [f"mail:{listed.id}", f"mail:{urgent.id}"]
    assert section.items[0].detail is not None and "Wichtig-Liste" in section.items[0].detail


# --- Suggestions (pure) -----------------------------------------------------------------------


def _sent(to: str, n: int, *, in_reply_to: str | None = None, at: datetime = NOW) -> MailRecord:
    return _parse(
        make_mail(n, sent=at, extra={"To": to} if False else None),
    ).model_copy(update={"to": [to], "cc": [], "in_reply_to": in_reply_to, "sent_at": at})


def _received(sender: str, n: int, *, at: datetime = NOW, **changes: Any) -> MailRecord:
    return _parse(make_mail(n, sent=at, message_id=f"<in-{n}@example.invalid>")).model_copy(
        update={"sender": sender, "sent_at": at, **changes}
    )


def test_suggestions_need_repeated_behaviour() -> None:
    sent = [_sent("freund@x.example", n) for n in range(3)] + [_sent("selten@x.example", 9)]
    found = find_candidates(sent=sent, received=[], useful_senders=[], known=set())
    assert [c.address for c in found] == ["freund@x.example"]
    assert found[0].reasons == ("written",)


def test_quick_replies_and_useful_ratings_count_too() -> None:
    sender = "Frau Schnell <schnell@x.example>"
    received = [_received(sender, n, at=NOW - timedelta(hours=n)) for n in (1, 2)]
    replies = [
        _sent(
            "schnell@x.example",
            20 + n,
            in_reply_to=f"in-{n}@example.invalid",
            at=NOW - timedelta(hours=n) + timedelta(minutes=30),
        )
        for n in (1, 2)
    ]
    found = find_candidates(sent=replies, received=received, useful_senders=[], known=set())
    assert [c.address for c in found] == ["schnell@x.example"]
    assert found[0].reasons == ("quick_reply",) and found[0].label == "Frau Schnell"
    # Answered after a day: not quick.
    slow = [r.model_copy(update={"sent_at": NOW + timedelta(days=2)}) for r in replies]
    assert find_candidates(sent=slow, received=received, useful_senders=[], known=set()) == []
    rated = find_candidates(
        sent=[], received=[], useful_senders=["Nuetzlich <n@x.example>"] * 2, known=set()
    )
    assert [(c.address, c.reasons) for c in rated] == [("n@x.example", ("useful",))]


def test_suggestions_skip_known_automatic_and_mass_senders() -> None:
    sent = [
        _sent(to, n)
        for to in ("a@x.example", "noreply@x.example", "news@x.example")
        for n in range(3)
    ]
    news = _received("Rundbrief <news@x.example>", 5, bulk=True)
    found = find_candidates(sent=sent, received=[news], useful_senders=[], known={"a@x.example"})
    assert found == []


# --- Strict schemas ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "address", "level": "immediate"},
        {"kind": "address", "level": "immediate", "addresses": ["kaputt"]},
        {"kind": "address", "level": "now", "addresses": ["a@x.example"]},
        {"kind": "folder", "level": "immediate", "addresses": ["a@x.example"]},
        {"kind": "domain", "level": "highlight", "domain": "kein domain"},
        {
            "kind": "domain",
            "level": "highlight",
            "domain": "x.example",
            "addresses": ["a@x.example"],
        },
        {"kind": "person", "level": "highlight", "addresses": ["a@x.example"]},
        {"kind": "person", "level": "highlight", "name": "N", "addresses": ["a@x.example"] * 11},
        {"kind": "person", "level": "highlight", "name": "N" * 101, "addresses": ["a@x.example"]},
        {"kind": "address", "level": "highlight", "addresses": ["a@x.example"], "user_id": 2},
    ],
)
def test_entry_request_rejects_bad_input(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EntryRequest(**payload)


def test_entry_change_is_strict() -> None:
    EntryChange(level="highlight", name="Name", addresses=["a@x.example"])
    with pytest.raises(ValidationError):
        EntryChange(level="highlight", extra="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        EntryChange(level="sofort")


# --- With database ---------------------------------------------------------------------------


def _call(env_: Env, device: int, method: str, path: str, payload: Any = None) -> Any:
    body = b"" if payload is None else json.dumps(payload).encode()
    headers = env_.signed(device, method=method, path=path, body=body)
    if payload is not None:
        headers["Content-Type"] = "application/json"
    return env_.client.request(method, path, content=body, headers=headers)


def _rig(env_: Env, tmp_path: Path) -> Rig:
    rig = Rig(env_, tmp_path)
    rig.encryptor = env_.client.app.dependency_overrides[get_upload_encryptor]()  # type: ignore[attr-defined]
    return rig


def _from(raw: bytes, sender: str) -> bytes:
    return raw.replace(b"Absender Eins <absender@example.invalid>", sender.encode())


def _alerts(env_: Env, device: int) -> list[dict[str, Any]]:
    response = _call(env_, device, "GET", "/v1/important/alerts")
    assert response.status_code == 200, response.text
    alerts: list[dict[str, Any]] = response.json()["alerts"]
    return alerts


@db
def test_everything_needs_a_signature(env: Env) -> None:  # noqa: F811
    for method, path in (
        ("GET", "/v1/important"),
        ("POST", "/v1/important/entries"),
        ("GET", "/v1/important/suggestions"),
        ("GET", "/v1/important/alerts"),
        ("POST", "/v1/important/alerts/ack"),
        ("DELETE", f"/v1/important/entries/{uuid.uuid4()}"),
    ):
        assert env.client.request(method, path).status_code == 401


@db
def test_entries_can_be_added_changed_and_removed(env: Env) -> None:  # noqa: F811
    device = env.register()
    assert _call(env, device, "GET", "/v1/important").json() == {"entries": []}
    created = _call(
        env, device, "POST", "/v1/important/entries",
        {"kind": "person", "level": "highlight", "name": "Chefin", "addresses": ["Chefin@Firma.example"]},  # noqa: E501
    )  # fmt: skip
    assert created.status_code == 200, created.text
    entry_id = created.json()["id"]
    # The same target again changes the level and makes no second entry.
    again = _call(
        env, device, "POST", "/v1/important/entries",
        {"kind": "person", "level": "immediate", "name": "Chefin", "addresses": ["chefin@firma.example"]},  # noqa: E501
    )  # fmt: skip
    assert again.json()["id"] == entry_id
    entries = _call(env, device, "GET", "/v1/important").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["level"] == "immediate" and entries[0]["name"] == "Chefin"
    assert entries[0]["addresses"] == ["chefin@firma.example"]
    changed = _call(
        env, device, "PUT", f"/v1/important/entries/{entry_id}",
        {"level": "highlight", "name": "Chefin Neu", "addresses": ["neu@firma.example"]},
    )  # fmt: skip
    assert changed.status_code == 200
    entry = _call(env, device, "GET", "/v1/important").json()["entries"][0]
    assert entry["level"] == "highlight" and entry["addresses"] == ["neu@firma.example"]
    # A person without an address is refused and changes nothing.
    bad = _call(env, device, "PUT", f"/v1/important/entries/{entry_id}",
                {"level": "highlight", "name": "X", "addresses": []})  # fmt: skip
    assert bad.status_code == 422
    assert _call(env, device, "DELETE", f"/v1/important/entries/{entry_id}").status_code == 200
    assert _call(env, device, "DELETE", f"/v1/important/entries/{entry_id}").status_code == 404
    assert _call(env, device, "GET", "/v1/important").json() == {"entries": []}


@db
def test_stored_entries_are_encrypted(env: Env) -> None:  # noqa: F811
    device = env.register()
    _call(env, device, "POST", "/v1/important/entries",
          {"kind": "domain", "level": "highlight", "domain": "geheim-firma.example"})  # fmt: skip
    (row,) = env.sql("SELECT payload FROM important_entries")
    payload = row[0]
    assert isinstance(payload, bytes | memoryview)
    assert b"geheim-firma" not in bytes(payload)


@db
def test_bad_requests_are_rejected_and_store_nothing(env: Env) -> None:  # noqa: F811
    device = env.register()
    for payload in (
        {"kind": "address", "level": "immediate", "addresses": ["kaputt"]},
        {"kind": "address", "level": "immediate", "addresses": ["a@x.example"], "extra": 1},
        {"kind": "person", "level": "immediate"},
    ):
        assert _call(env, device, "POST", "/v1/important/entries", payload).status_code == 422
    assert (
        _call(env, device, "POST", "/v1/important/alerts/ack", {"mail_ids": []}).status_code == 422
    )
    assert env.sql("SELECT count(*) FROM important_entries") == [(0,)]


@db
def test_entries_of_other_users_are_invisible_and_untouchable(env: Env) -> None:  # noqa: F811
    device = env.register()
    created = _call(env, device, "POST", "/v1/important/entries",
                    {"kind": "address", "level": "highlight", "addresses": ["a@x.example"]})  # fmt: skip  # noqa: E501
    entry_id = created.json()["id"]
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    env.sql(
        "DO $$ BEGIN SET LOCAL session_replication_role = replica; "
        "UPDATE important_entries SET user_id = 2; END $$"
    )
    assert _call(env, device, "GET", "/v1/important").json() == {"entries": []}
    assert _call(env, device, "DELETE", f"/v1/important/entries/{entry_id}").status_code == 404
    change = {"level": "highlight", "name": "", "addresses": ["b@x.example"]}
    assert _call(env, device, "PUT", f"/v1/important/entries/{entry_id}", change).status_code == 404
    assert env.sql("SELECT count(*) FROM important_entries WHERE user_id = 2") == [(1,)]


@db
def test_immediate_mail_gives_exactly_one_alert_without_content(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    rig = _rig(env, tmp_path)
    device = env.register()
    _call(env, device, "POST", "/v1/important/entries",
          {"kind": "address", "level": "immediate", "addresses": ["chefin@firma.example.invalid"]})  # fmt: skip  # noqa: E501
    _call(env, device, "POST", "/v1/important/entries",
          {"kind": "address", "level": "highlight", "addresses": ["nur@hervor.example.invalid"]})  # fmt: skip  # noqa: E501
    now = datetime.now(UTC)
    raw = make_mail(1, sent=now - timedelta(minutes=5))
    mail_id = rig.add_mail(_from(raw, BOSS))
    rig.add_mail(
        _from(
            make_mail(2, sent=now - timedelta(minutes=4)), "Nur Hervor <nur@hervor.example.invalid>"
        )
    )
    rig.add_mail(make_mail(3, sent=now - timedelta(minutes=3)))
    alerts = _alerts(env, device)
    assert [a["mail_id"] for a in alerts] == [mail_id]
    assert set(alerts[0]) == {"mail_id", "at"}

    # Processing the same mail again makes no second alert.
    async def again() -> None:
        async with rig.factory() as session:
            raw_id = (
                await session.execute(
                    __import__("sqlalchemy").text(
                        "SELECT raw_item_id FROM mail_messages WHERE id = :i"
                    ),
                    {"i": mail_id},
                )
            ).scalar_one()
            await mail.handle_mail(session, rig.encryptor, user_id=1, raw_item_id=raw_id)
            await mail.handle_mail(session, rig.encryptor, user_id=1, raw_item_id=raw_id)
            await session.commit()

    asyncio.run(again())
    assert env.sql("SELECT count(*) FROM important_alerts") == [(1,)]
    # After the app confirmed it, nothing is reported again.
    ack = _call(env, device, "POST", "/v1/important/alerts/ack", {"mail_ids": [mail_id]})
    assert ack.status_code == 200
    assert _alerts(env, device) == []
    assert (
        _call(env, device, "POST", "/v1/important/alerts/ack", {"mail_ids": [mail_id]}).status_code
        == 200
    )
    assert env.sql("SELECT count(*) FROM important_alerts WHERE delivered_at IS NOT NULL") == [(1,)]


@db
def test_old_mails_and_other_users_give_no_alert(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = _rig(env, tmp_path)
    device = env.register()
    _call(env, device, "POST", "/v1/important/entries",
          {"kind": "domain", "level": "immediate", "domain": "firma.example.invalid"})  # fmt: skip
    rig.add_mail(_from(make_mail(1, sent=datetime.now(UTC) - timedelta(days=30)), BOSS))
    assert env.sql("SELECT count(*) FROM important_alerts") == [(0,)]
    # An entry of another user does not report this user's mail.
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    env.sql(
        "DO $$ BEGIN SET LOCAL session_replication_role = replica; "
        "UPDATE important_entries SET user_id = 2; END $$"
    )
    rig.add_mail(_from(make_mail(2, sent=datetime.now(UTC) - timedelta(minutes=1)), BOSS))
    assert env.sql("SELECT count(*) FROM important_alerts") == [(0,)]


@db
def test_feed_shows_important_mail_on_top_without_action(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = _rig(env, tmp_path)
    device = env.register()
    now = datetime.now(UTC)
    quiet = rig.add_mail(_from(make_mail(1, sent=now - timedelta(hours=1)), BOSS))
    rig.add_mail(make_mail(2, sent=now - timedelta(hours=1)))
    path = "/v1/feed"
    before = env.client.get(path, headers=env.signed(device, method="GET", path=path)).json()
    assert before["cards"] == []
    _call(env, device, "POST", "/v1/important/entries",
          {"kind": "address", "level": "highlight", "addresses": ["chefin@firma.example.invalid"]})  # fmt: skip  # noqa: E501
    cards = env.client.get(path, headers=env.signed(device, method="GET", path=path)).json()[
        "cards"
    ]
    assert [c["id"] for c in cards] == [f"mail:{quiet}"]
    assert cards[0]["priority"] >= 2 and "Wichtig-Liste" in cards[0]["reason"]


@db
def test_from_mail_marks_the_sender_and_refuses_foreign_mails(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = _rig(env, tmp_path)
    device = env.register()
    mail_id = rig.add_mail(_from(make_mail(1, sent=datetime.now(UTC)), BOSS))
    done = _call(env, device, "POST", f"/v1/important/from-mail/{mail_id}", {"level": "immediate"})
    assert done.status_code == 200, done.text
    (entry,) = _call(env, device, "GET", "/v1/important").json()["entries"]
    assert entry["addresses"] == ["chefin@firma.example.invalid"] and entry["name"] == "Chefin Eins"
    assert entry["level"] == "immediate"
    unknown = _call(
        env, device, "POST", f"/v1/important/from-mail/{uuid.uuid4()}", {"level": "immediate"}
    )
    assert unknown.status_code == 404
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    env.sql(
        "DO $$ BEGIN SET LOCAL session_replication_role = replica; "
        "UPDATE mail_messages SET user_id = 2; END $$"
    )
    foreign = _call(
        env, device, "POST", f"/v1/important/from-mail/{mail_id}", {"level": "highlight"}
    )
    assert foreign.status_code == 404


async def _add_suggestion(rig: Rig, address: str, label: str = "") -> uuid.UUID:
    suggestion_id = uuid.uuid4()
    body = important.SuggestionBody(
        label=label or address, address=address, reasons=["written"], score=2
    )
    async with rig.factory() as session:
        from server.db.models import ImportantSuggestion

        session.add(
            ImportantSuggestion(
                user_id=1,
                id=suggestion_id,
                status="pending",
                payload=rig.encryptor.encrypt(
                    1, 2, body.model_dump_json().encode(), purpose="important"
                ),
            )
        )
        await session.commit()
    return suggestion_id


@db
def test_suggestions_only_count_after_confirmation(env: Env, tmp_path: Path) -> None:  # noqa: F811
    rig = _rig(env, tmp_path)
    device = env.register()
    keep = asyncio.run(_add_suggestion(rig, "freund@x.example", "Freund"))
    drop = asyncio.run(_add_suggestion(rig, "spam@x.example"))
    listed = _call(env, device, "GET", "/v1/important/suggestions").json()["suggestions"]
    assert {s["address"] for s in listed} == {"freund@x.example", "spam@x.example"}
    # Proposals alone change nothing.
    assert _call(env, device, "GET", "/v1/important").json() == {"entries": []}
    assert env.sql("SELECT count(*) FROM important_entries") == [(0,)]
    ok = _call(
        env, device, "POST", f"/v1/important/suggestions/{keep}/confirm", {"level": "immediate"}
    )
    assert ok.status_code == 200, ok.text
    (entry,) = _call(env, device, "GET", "/v1/important").json()["entries"]
    assert entry["addresses"] == ["freund@x.example"] and entry["level"] == "immediate"
    assert (
        _call(env, device, "POST", f"/v1/important/suggestions/{drop}/dismiss").status_code == 200
    )
    # Decided proposals are gone and cannot be decided twice.
    assert _call(env, device, "GET", "/v1/important/suggestions").json() == {"suggestions": []}
    assert (
        _call(
            env, device, "POST", f"/v1/important/suggestions/{keep}/confirm", {"level": "highlight"}
        ).status_code
        == 404
    )
    assert (
        _call(
            env, device, "POST", f"/v1/important/suggestions/{drop}/confirm", {"level": "highlight"}
        ).status_code
        == 404
    )
    assert len(_call(env, device, "GET", "/v1/important").json()["entries"]) == 1


@db
def test_refresh_proposes_from_behaviour_and_never_again_after_dismissal(
    env: Env,  # noqa: F811
    tmp_path: Path,
) -> None:
    rig = _rig(env, tmp_path)
    device = env.register()
    now = datetime.now(UTC)
    for n in range(3):
        sent = _from(
            make_mail(n + 1, sent=now - timedelta(days=n + 1)), "Ich <ich@example.invalid>"
        )
        sent = sent.replace(
            b"Empfaenger <empfaenger@example.invalid>, zweiter@example.invalid",
            b"Freundin <freundin@x.example.invalid>",
        )
        sent = sent.replace(b"Cc: kopie@example.invalid\n", b"").replace(
            b"Cc: kopie@example.invalid\r\n", b""
        )
        record = _parse(sent, folder="Gesendet", uid=n + 1).model_copy(update={"uid": 100 + n})
        asyncio.run(_store(rig, record))
    listed = _call(env, device, "GET", "/v1/important/suggestions").json()["suggestions"]
    assert [s["address"] for s in listed] == ["freundin@x.example.invalid"]
    assert listed[0]["reasons"] == ["written"]
    # Asking again changes nothing.
    again = _call(env, device, "GET", "/v1/important/suggestions").json()["suggestions"]
    assert [s["id"] for s in again] == [s["id"] for s in listed]
    _call(env, device, "POST", f"/v1/important/suggestions/{listed[0]['id']}/dismiss")
    assert _call(env, device, "GET", "/v1/important/suggestions").json() == {"suggestions": []}
    assert env.sql("SELECT count(*) FROM important_entries") == [(0,)]


async def _store(rig: Rig, record: Any) -> None:
    from server.ingest import mail as ingest_mail
    from server.ingest.uploads import ensure_source
    from server.processing.handlers import process_pending
    from server.processing.queue import ingest_raw_item

    async with rig.factory() as session:
        source_id = await ensure_source(session, user_id=1, source_key="mail")
        await ingest_raw_item(
            session,
            user_id=1,
            source_id=source_id,
            content_type=ingest_mail.MAIL_CONTENT_TYPE,
            payload=rig.encryptor.encrypt(1, 2, record.model_dump_json().encode()),
            sensitivity=2,
            job_type=ingest_mail.MAIL_JOB,
            content_hash=ingest_mail.message_key(record),
        )
        await session.commit()
    await process_pending(rig.factory, rig.encryptor, user_id=1)
