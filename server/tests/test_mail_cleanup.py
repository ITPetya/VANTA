"""Tests for the one-time tidy-up of the older inbox (server/ingest/mail_backfill.py,
server/processing/mail_cleanup.py, server/api/mail_cleanup.py). All content is artificial.

Built on the rigs of test_mail.py and test_mail_sort.py: the IMAP server is a fake that records
every command; database tests need ``VANTA_TEST_DATABASE_URL`` (see test_uploads.py) and DROP
the public schema: use an empty throwaway database only.
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.api.mail_cleanup import GroupAnswerRequest, StartRequest
from server.ingest import mail, mail_backfill
from server.processing import classify, mail_cleanup, mail_sort
from server.processing.llm import CliRequest, CliResult
from server.tests.test_device_auth import Env
from server.tests.test_mail import NOW, PASSWORD, FakeFolder, FakeServer, _settings
from server.tests.test_mail_sort import (
    SORT_FOLDER,
    FakeSortImap,
    SortRig,
    _Api,
    db,
    promo_mail,
)
from server.tests.test_uploads import env  # noqa: F401 - env is a fixture

SHOP = "Shop <noreply@shop.example.invalid>"
OTHER = "Laden <noreply@laden.example.invalid>"
BULK = {
    "List-Unsubscribe": "<mailto:stop@shop.example.invalid>",
    "List-Id": "<liste.shop.example.invalid>",
    "Precedence": "bulk",
}
READ_ONLY_COMMANDS = {"LOGIN", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}


def bulk_mail(n: int, sender: str = SHOP, **kw: Any) -> bytes:
    """A newsletter with enough signs to be proposed even without a classification."""
    return promo_mail(n, sender=sender, headers=BULK, **kw)


def plain_mail(n: int, sender: str = SHOP) -> bytes:
    """Only List-Unsubscribe from a noreply sender: unsure (about 45 percent)."""
    return promo_mail(n, sender=sender)


def unsure_mail(n: int, sender: str = "Laden <info@shop.example.invalid>") -> bytes:
    """No newsletter header and no noreply, but many links and images: about 33 percent. Not
    obvious enough for the rules, so the language model may look at it."""
    links = "".join(f'<a href="https://shop.example.invalid/{i}">Link {i}</a> ' for i in range(8))
    images = "".join(f'<img src="https://shop.example.invalid/{i}.png">' for i in range(3))
    return promo_mail(
        n,
        sender=sender,
        headers={"List-Id": "<liste.shop.example.invalid>"},
        html=f"<html><body><p>Hallo</p>{links}{images}</body></html>",
    )


def sent_mail(n: int, to: str) -> bytes:
    return promo_mail(
        n, sender="Empfaenger <empfaenger@example.invalid>", to=to, headers={}, subject=f"Re {n}"
    ).replace(b"promo-", b"sent-")


class CleanupRig(SortRig):
    def __init__(self, env: Env, tmp_path: Path) -> None:
        super().__init__(env, tmp_path)
        self.model_calls: list[list[str]] = []
        token = tmp_path / "llm_token"
        token.write_text("test-token-not-real\n", encoding="utf-8")
        self.token = token

    def use_settings(self, **changes: Any) -> None:
        self.settings = _settings(**changes)

    def server(self) -> FakeServer:
        server = self.servers.setdefault("test_a", mail_server())
        server.folders.setdefault("Sent", FakeFolder(uid_validity=3000))
        return server

    def add_old(self, raw: bytes, *, days: int = 100) -> int:
        return self.server().inbox().add(raw, NOW - timedelta(days=days))

    def add_old_sent(self, raw: bytes, *, days: int = 100) -> None:
        self.server().folders["Sent"].add(raw, NOW - timedelta(days=days))

    def start(self, *, days: int = 365, per_run: int = 500, account_key: str = "test_a") -> None:
        async def go() -> None:
            async with self.factory() as session:
                await mail_backfill.start_job(
                    session,
                    user_id=1,
                    account_key=account_key,
                    days=days,
                    per_run=per_run,
                    now=NOW,
                )
                await session.commit()

        asyncio.run(go())

    def cancel(self) -> bool:
        async def go() -> bool:
            async with self.factory() as session:
                stopped = await mail_backfill.cancel_job(
                    session, user_id=1, account_key="test_a", now=NOW
                )
                await session.commit()
                return stopped

        return asyncio.run(go())

    def model(self, behaviour: Any = None) -> Any:
        """A fake language model that records the ids it was asked about."""

        async def run(request: CliRequest) -> CliResult:
            import re

            match = re.search(r"<data>\n(.*)\n</data>", request.stdin, re.S)
            assert match is not None
            items = json.loads(match.group(1))
            self.model_calls.append([i["id"] for i in items])
            results = [
                {
                    "id": i["id"],
                    "summary": "Zusammenfassung.",
                    "urgency": "background",
                    "action_required": False,
                    "promotional": True,
                    **(behaviour or {}),
                }
                for i in items
            ]
            body = {"type": "result", "is_error": False, "result": json.dumps({"results": results})}
            return CliResult(returncode=0, stdout=json.dumps(body), stderr="")

        return run

    def stage(
        self, *, runner: Any = None, now: datetime = NOW, account: mail.MailAccount | None = None
    ) -> mail_cleanup.CleanupResult:
        async def unavailable(request: CliRequest) -> CliResult:
            raise AssertionError("the model must not be asked here")

        return asyncio.run(
            mail_cleanup.run_account(
                self.factory,
                self.encryptor,
                self.settings,
                account or self.sort_account(),
                user_id=1,
                now=now,
                connector=self.connect,
                runner=runner or unavailable,
            )
        )

    def statuses(self) -> dict[str, int]:
        rows = self.env.sql("SELECT status, count(*) FROM mail_cleanup_items GROUP BY status")
        return {str(status): int(str(count)) for status, count in rows}

    def groups(self) -> list[mail_cleanup.GroupInfo]:
        async def go() -> list[mail_cleanup.GroupInfo]:
            async with self.factory() as session:
                return await mail_cleanup.list_groups(session, self.encryptor, user_id=1)

        return asyncio.run(go())

    def group_of(self, domain: str) -> mail_cleanup.GroupInfo:
        return next(g for g in self.groups() if g.domain == domain)

    def answer(
        self,
        group: mail_cleanup.GroupInfo,
        answer: str = "sort",
        *,
        remember: bool = False,
        user_id: int = 1,
    ) -> mail_cleanup.GroupAnswered:
        async def go() -> mail_cleanup.GroupAnswered:
            async with self.factory() as session:
                result = await mail_cleanup.answer_group(
                    session,
                    self.encryptor,
                    user_id=user_id,
                    group_id=group.id,
                    answer=answer,  # type: ignore[arg-type]
                    remember=remember,
                    now=NOW,
                )
                await session.commit()
                return result

        return asyncio.run(go())

    def overview(self) -> mail_cleanup.JobInfo:
        async def go() -> mail_cleanup.JobInfo:
            async with self.factory() as session:
                return (await mail_cleanup.job_overview(session, user_id=1))[0]

        return asyncio.run(go())

    def log_status(self) -> dict[str, int]:
        rows = self.env.sql("SELECT status, count(*) FROM mail_sort_log GROUP BY status")
        return {str(status): int(str(count)) for status, count in rows}


def mail_server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def cleanup_rig(env: Env, tmp_path: Path) -> CleanupRig:  # noqa: F811
    rig = CleanupRig(env, tmp_path)
    rig.use_settings(vanta_llm_token_path=rig.token)
    return rig


def _shop_and_laden(rig: CleanupRig) -> None:
    """Three newsletters of one domain and two of another, all old, in the inbox."""
    for n in (1, 2, 3):
        rig.add_old(bulk_mail(n))
    for n in (4, 5):
        rig.add_old(bulk_mail(n, sender=OTHER))
    rig.add_old_sent(sent_mail(90, "Freund <freund@freund.example.invalid>"))


# --- Settings and schemas (no database) ----------------------------------------------------


def test_settings_defaults_match_the_issue() -> None:
    settings = _settings()
    assert settings.mail_cleanup_default_days == 365
    assert settings.mail_cleanup_per_run == 500
    assert settings.mail_cleanup_ai_daily_limit > 0
    with pytest.raises(ValidationError):
        _settings(mail_cleanup_default_days=1096)


def test_request_schemas_are_strict() -> None:
    assert StartRequest(account_key="test_a").days is None
    assert StartRequest(account_key="test_a", days=1095).days == 1095
    for bad in (
        {"account_key": "test_a", "days": 0},
        {"account_key": "test_a", "days": 1096},
        {"account_key": "Test A"},
        {"account_key": "test_a", "extra": 1},
        {},
    ):
        with pytest.raises(ValidationError):
            StartRequest.model_validate(bad)
    for bad in ({"answer": "maybe"}, {"answer": "sort", "extra": True}, {}):
        with pytest.raises(ValidationError):
            GroupAnswerRequest.model_validate(bad)


def test_cleanup_reads_only_inbox_and_sent_folders() -> None:
    account = mail.MailAccount.model_validate(
        {
            "key": "test_a",
            "name": "T",
            "host": "imap.mailtest.com",
            "user": "u@example.invalid",
            "password": PASSWORD,
            "folders": ["INBOX", "Archiv", "Gesendet", "Sent Items"],
        }
    )
    assert mail_backfill.cleanup_folders(account, _settings()) == [
        ("Gesendet", True),
        ("Sent Items", True),
        ("INBOX", False),
    ]


# --- Reading in stages ---------------------------------------------------------------------


@db
def test_old_mails_are_read_in_stages_idempotent_and_within_the_window(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    for n in range(1, 6):
        rig.add_old(bulk_mail(n), days=100)
    rig.add_old(bulk_mail(6), days=400)  # outside the window of 365 days
    rig.start(days=365, per_run=2)
    reads = [rig.stage().fetched for _ in range(4)]
    assert reads == [2, 2, 1, 0]
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(5,)]
    assert rig.statuses() == {"proposed": 5}
    # Another run (or a restart of the stage) changes nothing.
    again = rig.stage()
    assert again.fetched == 0 and rig.env.sql("SELECT count(*) FROM raw_items") == [(5,)]
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("done",)]
    # Strictly read-only on the wire, and only inbox (and sent folders).
    server = rig.servers["test_a"]
    assert server.commands() <= READ_ONLY_COMMANDS
    assert server.fetched.count(6) == 0
    # Fetching never sets \Seen (BODY.PEEK only).
    assert all("\\Seen" not in m.flags for m in server.inbox().messages.values())


@db
def test_a_stage_interrupted_before_the_state_was_saved_loses_and_doubles_nothing(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    for n in range(1, 4):
        rig.add_old(bulk_mail(n))
    rig.start(per_run=500)
    rig.stage()
    # Pretend the progress was lost: the folder is read again from the start.
    rig.env.sql("DELETE FROM mail_cleanup_folders")
    rig.env.sql("UPDATE mail_cleanup_jobs SET status = 'running'")
    rig.stage()
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(3,)]
    assert rig.env.sql("SELECT count(*) FROM mail_cleanup_items") == [(3,)]


@db
def test_the_job_can_be_cancelled_and_what_was_found_stays(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    for n in range(1, 6):
        rig.add_old(bulk_mail(n))
    rig.start(per_run=2)
    rig.stage()
    assert rig.cancel() and not rig.cancel()  # nothing left to cancel
    result = rig.stage()
    assert result.cancelled and result.fetched == 0
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(2,)]
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("cancelled",)]
    assert rig.overview().phase == "cancelled"
    # The two mails that were read are still proposed and can be answered.
    assert rig.group_of("shop.example.invalid").count == 2
    # A new start continues (the mails are known, nothing is doubled).
    rig.start(per_run=500)
    for _ in range(2):
        rig.stage()
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(5,)]


@db
def test_a_new_uid_validity_starts_the_folder_again_without_doubles(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    for n in range(1, 4):
        rig.add_old(bulk_mail(n))
    rig.start(per_run=2)
    rig.stage()
    rig.servers["test_a"].inbox().uid_validity = 4242
    for _ in range(3):  # the folder is read again from its start: the known mails are not doubled
        rig.stage()
    assert rig.env.sql("SELECT count(*) FROM raw_items") == [(3,)]
    assert rig.env.sql("SELECT uid_validity FROM mail_cleanup_folders WHERE folder = 'INBOX'") == [
        (4242,)
    ]


@db
def test_account_errors_are_reported_and_do_not_lose_the_job(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    rig.add_old(bulk_mail(1))
    rig.start()
    rig.servers["test_a"].unreachable = True
    result = rig.stage()
    assert not result.ok and "fehlgeschlagen" in (result.error or "")
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("running",)]
    assert rig.env.sql(
        "SELECT last_error FROM data_sources WHERE source_key = 'mail_cleanup.test_a'"
    )[0][0]
    rig.servers["test_a"].unreachable = False
    assert rig.stage().ok
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("done",)]
    # The source is only watched while the job runs.
    assert rig.env.sql(
        "SELECT monitored FROM data_sources WHERE source_key = 'mail_cleanup.test_a'"
    ) == [(False,)]


@db
def test_the_run_reports_to_the_self_monitoring_while_the_job_runs(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    for n in range(1, 4):
        rig.add_old(bulk_mail(n))
    rig.start(per_run=1)
    rig.stage()
    rows = rig.env.sql(
        "SELECT monitored, last_success_at IS NOT NULL FROM data_sources "
        "WHERE source_key = 'mail_cleanup.test_a'"
    )
    assert rows == [(True, True)]


# --- Own candidate group -------------------------------------------------------------------


@db
def test_old_mails_are_left_alone_by_the_ongoing_sorting_and_the_classification(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    rig.add_old(promo_mail(1))
    rig.add_old(bulk_mail(2))
    rig.start()
    # Read only (no rating yet): fetch stage of the tidy-up, then the mails are indexed.
    asyncio.run(
        mail_backfill.fetch_stage(
            rig.factory,
            rig.encryptor,
            rig.settings,
            rig.sort_account(),
            user_id=1,
            now=NOW,
            connector=rig.connect,
        )
    )
    from server.processing.handlers import process_pending

    asyncio.run(process_pending(rig.factory, rig.encryptor, user_id=1))
    for uid in (1, 2):
        rig.classify(rig.mail_id(uid), promotional=True, action_required=False)
    result = rig.sort(rig.sort_account())
    assert result.ok and result.moved == 0 and result.asked == 0
    assert rig.inbox_uids() == [1, 2]
    assert rig.env.sql("SELECT count(*) FROM mail_sort_questions") == [(0,)]

    async def candidates() -> list[classify.Candidate]:
        async with rig.factory() as session:
            return await classify.mail_candidates(
                session, rig.encryptor, rig.settings, user_id=1, depth="full", limit=100
            )

    assert asyncio.run(candidates()) == []


@db
def test_a_mail_that_is_new_after_the_tidy_up_still_follows_the_ongoing_sorting(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    rig.add_old(bulk_mail(1))
    rig.start()
    rig.stage()
    rig.add_inbox(promo_mail(7))  # arrives normally
    account = rig.sort_account()
    rig.fetch(account)
    rig.classify(rig.mail_id(2), promotional=True, action_required=False)
    result = rig.sort(account)
    assert result.ok and result.moved == 1
    assert rig.inbox_uids() == [1]  # the old mail stays, only the new one moved


# --- Groups, nothing moves before the answer -----------------------------------------------


@db
def test_proposals_are_grouped_by_domain_and_nothing_is_moved(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.add_old(promo_mail(6, sender="Mensch <mensch@privat.example.invalid>", headers={}))
    rig.start()
    result = rig.stage()
    assert result.ok and result.proposed == 5
    groups = {g.domain: g for g in rig.groups()}
    assert set(groups) == {"shop.example.invalid", "laden.example.invalid"}
    assert groups["shop.example.invalid"].count == 3 and groups["laden.example.invalid"].count == 2
    assert groups["shop.example.invalid"].name == "Shop"
    assert (
        60
        <= groups["shop.example.invalid"].min_confidence
        <= groups["shop.example.invalid"].confidence
        <= 100
    )
    assert [g.domain for g in rig.groups()][0] == "shop.example.invalid"  # biggest first
    # The personal mail is not proposed, and nothing was moved or written on the server.
    assert rig.statuses() == {"proposed": 5, "skipped": 1}
    assert rig.inbox_uids() == [1, 2, 3, 4, 5, 6]
    assert rig.env.sql("SELECT count(*) FROM mail_sort_log") == [(0,)]
    assert rig.servers["test_a"].commands() <= READ_ONLY_COMMANDS
    # The model is not used for mails that are sure enough or not worth asking about.
    assert rig.model_calls == []


@db
def test_group_data_is_encrypted_in_the_tables(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    assert rig.env.sql(
        "SELECT position(convert_to('shop.example', 'UTF8') in payload) FROM mail_cleanup_groups"
    ) == [(0,), (0,)]


@db
def test_listing_the_mails_of_a_group(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    group = rig.group_of("shop.example.invalid")

    async def mails() -> list[mail_cleanup.GroupMail] | None:
        async with rig.factory() as session:
            return await mail_cleanup.group_mails(
                session, rig.encryptor, user_id=1, group_id=group.id
            )

    listed = asyncio.run(mails())
    assert listed is not None and len(listed) == 3
    assert {m.subject for m in listed} == {"Angebot 1", "Angebot 2", "Angebot 3"}
    assert all(m.sender == SHOP for m in listed)


# --- Confirmation --------------------------------------------------------------------------


@db
def test_confirming_a_group_moves_only_that_group_in_stages(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    rig.use_settings(vanta_llm_token_path=rig.token, mail_cleanup_move_batch=2)
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    shop = rig.group_of("shop.example.invalid")
    answered = rig.answer(shop, "sort")
    assert answered.outcome == "ok" and answered.count == 3
    # Nothing is moved by the answer itself.
    assert rig.inbox_uids() == [1, 2, 3, 4, 5]
    account = rig.sort_account()
    first = rig.sort(account, evaluate=False)
    assert first.ok and first.moved == 2  # own limit per stage
    second = rig.sort(account, evaluate=False)
    assert second.moved == 1
    third = rig.sort(account, evaluate=False)
    assert third.moved == 0
    assert rig.inbox_uids() == [4, 5]  # the other group is untouched
    assert len(rig.sort_folder_uids()) == 3
    assert rig.statuses() == {"sort": 3, "proposed": 2}
    assert rig.log_status() == {"moved": 3}
    reason = rig.env.sql("SELECT DISTINCT reason FROM mail_sort_log")
    assert reason == [("answer",)]
    # Nothing but moves on the wire, never a delete or a flag.
    assert rig.servers["test_a"].commands() - {"EXAMINE", "UID FETCH"} <= FakeSortImap.ALLOWED
    # Repeating the answer changes nothing.
    again = rig.answer(shop, "sort")
    assert again.outcome == "ok" and again.count == 0
    assert rig.sort(account, evaluate=False).moved == 0


@db
def test_the_answer_trains_the_model_and_can_set_a_rule(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    rig.answer(rig.group_of("shop.example.invalid"), "sort", remember=True)
    rig.answer(rig.group_of("laden.example.invalid"), "keep", remember=True)
    assert rig.env.sql(
        "SELECT is_promotional, count(*) FROM mail_sort_labels GROUP BY is_promotional "
        "ORDER BY is_promotional"
    ) == [(False, 2), (True, 3)]
    assert rig.env.sql("SELECT label_count FROM mail_sort_models") == [(5,)]

    async def rules() -> list[tuple[str, str, str]]:
        async with rig.factory() as session:
            return sorted(
                (r.rule.kind, r.rule.verdict, r.rule.value)
                for r in await mail_sort.load_rules(session, rig.encryptor, user_id=1)
            )

    assert asyncio.run(rules()) == [
        ("domain", "always", "shop.example.invalid"),
        ("domain", "never", "laden.example.invalid"),
    ]
    # Kept mails are never moved.
    rig.sort(rig.sort_account(), evaluate=False)
    assert rig.inbox_uids() != [] and 4 in rig.inbox_uids() and 5 in rig.inbox_uids()
    assert rig.statuses() == {"sort": 3, "keep": 2}


@db
def test_single_mails_of_a_group_can_be_answered(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    group = rig.group_of("shop.example.invalid")

    async def one(mail_id: str, answer: str) -> mail_cleanup.GroupAnswered:
        async with rig.factory() as session:
            result = await mail_cleanup.answer_item(
                session,
                rig.encryptor,
                user_id=1,
                group_id=group.id,
                mail_id=uuid.UUID(mail_id),
                answer=answer,  # type: ignore[arg-type]
                now=NOW,
            )
            await session.commit()
            return result

    assert asyncio.run(one(rig.mail_id(1), "keep")).outcome == "ok"
    assert asyncio.run(one(rig.mail_id(1), "keep")).count == 0  # same answer: nothing changes
    assert asyncio.run(one(rig.mail_id(1), "sort")).outcome == "conflict"
    assert asyncio.run(one(str(uuid.uuid4()), "sort")).outcome == "not_found"
    # The group answer then only takes the two that still wait.
    assert rig.answer(rig.group_of("shop.example.invalid"), "sort").count == 2
    rig.sort(rig.sort_account(), evaluate=False)
    assert rig.inbox_uids() == [1, 4, 5]


@db
def test_a_moved_old_mail_can_be_brought_back_and_is_not_moved_again(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    rig.answer(rig.group_of("shop.example.invalid"), "sort")
    account = rig.sort_account()
    rig.sort(account, evaluate=False)
    mail_id = rig.mail_id(1)

    async def restore() -> str:
        async with rig.factory() as session:
            result = await mail_sort.request_restore(
                session, rig.encryptor, user_id=1, mail_id=uuid.UUID(mail_id), now=NOW
            )
            await session.commit()
            return result.outcome

    assert asyncio.run(restore()) == "ok"
    rig.sort(account, evaluate=False)
    assert len(rig.inbox_uids()) == 3 and len(rig.sort_folder_uids()) == 2
    rig.sort(account, evaluate=False)
    assert len(rig.inbox_uids()) == 3 and len(rig.sort_folder_uids()) == 2


@db
def test_confirmed_mails_are_not_moved_when_the_sorting_is_switched_off(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    rig.answer(rig.group_of("shop.example.invalid"), "sort")
    result = rig.sort(rig.sort_account(sort_enabled=False), evaluate=False)
    assert result.moved == 0 and rig.inbox_uids() == [1, 2, 3, 4, 5]
    # Switched on again: the answer is still there and is carried out.
    assert rig.sort(rig.sort_account(), evaluate=False).moved == 3


# --- Protections ---------------------------------------------------------------------------


@db
def test_protections_hold_for_old_mails(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    for n in (1, 2, 3):
        rig.add_old(bulk_mail(n))  # the user wrote to this sender
    rig.add_old(bulk_mail(4, sender=OTHER))
    rig.add_old(bulk_mail(5, sender="Laden <noreply@dritter.example.invalid>"))
    rig.add_old_sent(sent_mail(90, "Shop <noreply@shop.example.invalid>"))
    # An own thread: the mail answers something the user wrote.
    thread = bulk_mail(6, sender="Dritter <noreply@thread.example.invalid>")
    rig.add_old(
        thread.replace(b"Subject:", b"In-Reply-To: <sent-90@shop.example.invalid>\nSubject:")
    )
    rig.start()
    rig.stage()
    assert {g.domain for g in rig.groups()} == {"laden.example.invalid", "dritter.example.invalid"}
    assert rig.statuses() == {"proposed": 2, "skipped": 4}


@db
def test_a_never_rule_keeps_a_sender_out(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)

    async def never() -> None:
        async with rig.factory() as session:
            await mail_sort.set_rule(
                session,
                rig.encryptor,
                user_id=1,
                kind="domain",
                verdict="never",
                value="shop.example.invalid",
            )
            await session.commit()

    asyncio.run(never())
    rig.start()
    rig.stage()
    assert {g.domain for g in rig.groups()} == {"laden.example.invalid"}


@db
def test_protection_is_checked_again_when_moving(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    rig.answer(rig.group_of("shop.example.invalid"), "sort")
    # In the meantime the user writes to this sender, the regular retrieval reads it.
    rig.add_sent(sent_mail(91, "Shop <noreply@shop.example.invalid>"))
    rig.fetch(rig.sort_account())
    result = rig.sort(rig.sort_account(), evaluate=False)
    assert result.moved == 0 and rig.inbox_uids() == [1, 2, 3, 4, 5]
    assert rig.statuses() == {"skipped": 3, "proposed": 2}


@db
def test_a_mail_that_left_the_inbox_meanwhile_is_dropped_not_logged(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    rig.answer(rig.group_of("shop.example.invalid"), "sort")
    del rig.servers["test_a"].inbox().messages[1]  # the user deleted or moved it
    result = rig.sort(rig.sort_account(), evaluate=False)
    assert result.moved == 2
    assert rig.statuses() == {"sort": 2, "skipped": 1, "proposed": 2}
    assert rig.sort(rig.sort_account(), evaluate=False).moved == 0  # not tried forever


# --- Language model: unsure mails only, own limit ------------------------------------------


@db
def test_the_model_only_sees_unsure_mails_within_its_own_daily_limit(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    rig.use_settings(
        vanta_llm_token_path=rig.token,
        mail_cleanup_ai_daily_limit=3,
        mail_cleanup_ai_batch=2,
    )
    for n in (1, 2, 3, 4, 5):
        rig.add_old(unsure_mail(n))
    rig.add_old(promo_mail(6, headers={}, sender="Mensch <mensch@privat.example.invalid>"))
    rig.add_old(bulk_mail(7, sender=OTHER))  # sure enough: never goes to the model
    rig.start()
    model = rig.model()
    first = rig.stage(runner=model)
    assert first.ok and len(rig.model_calls) == 1 and len(rig.model_calls[0]) == 2
    assert first.waiting_ai == 3
    second = rig.stage(runner=model)  # one more batch of at most the rest of the day
    assert [len(call) for call in rig.model_calls] == [2, 1]
    assert second.waiting_ai == 2
    third = rig.stage(runner=model)
    assert len(rig.model_calls) == 2 and third.waiting_ai == 2  # limit of the day used up
    assert not third.finished and rig.overview().phase == "waiting_ai"
    assert rig.overview().waiting_ai == 2
    asked = {mail_id for call in rig.model_calls for mail_id in call}
    assert rig.mail_id(6) not in asked and rig.mail_id(7) not in asked
    # The next day goes on, and then the job is done.
    later = NOW + timedelta(days=1, minutes=1)
    rig.stage(runner=model, now=later)
    assert rig.stage(runner=model, now=later).finished
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("done",)]
    assert sum(len(call) for call in rig.model_calls) == 5
    # The model said "advertising": its answer made the mails proposals.
    assert rig.group_of("shop.example.invalid").count == 5


@db
def test_obvious_newsletters_are_decided_by_rules_and_cost_no_quota(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    for n in (1, 2, 3):
        rig.add_old(plain_mail(n))  # List-Unsubscribe from a noreply sender: about 45 percent
    rig.start()
    result = rig.stage(runner=rig.model())
    assert result.ok and result.proposed == 3 and rig.model_calls == []
    assert rig.env.sql("SELECT count(*) FROM mail_cleanup_items WHERE ai_at IS NOT NULL") == [(0,)]
    assert rig.group_of("shop.example.invalid").count == 3


@db
def test_without_the_model_unsure_mails_wait_and_the_run_reports_it(
    cleanup_rig: CleanupRig,
) -> None:
    rig = cleanup_rig
    rig.use_settings()  # no token: the model is not available
    for n in (1, 2):
        rig.add_old(unsure_mail(n))
    rig.add_old(bulk_mail(3, sender=OTHER))
    rig.start()
    result = rig.stage()
    assert not result.ok and "KI" in (result.error or "")
    assert result.proposed == 1  # what does not need the model is proposed anyway
    assert rig.statuses() == {"new": 2, "proposed": 1}
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("running",)]


@db
def test_with_the_model_switched_off_unsure_mails_are_final(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    rig.use_settings(vanta_llm_token_path=rig.token, mail_cleanup_ai_daily_limit=0)
    rig.add_old(unsure_mail(1))
    rig.start()
    result = rig.stage()
    assert result.ok and result.finished and rig.model_calls == []
    assert rig.statuses() == {"skipped": 1}


# --- Progress ------------------------------------------------------------------------------


@db
def test_the_overview_shows_the_progress(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start(per_run=2)
    rig.stage()
    info = rig.overview()
    assert info.phase == "reading" and info.total == 6 and info.fetched == 2
    for _ in range(3):
        rig.stage()
    info = rig.overview()
    assert info.status == "done" and info.fetched == 6 and info.proposed == 5
    rig.answer(rig.group_of("shop.example.invalid"), "sort")
    info = rig.overview()
    assert (info.proposed, info.to_move, info.moved) == (2, 3, 0)
    rig.sort(rig.sort_account(), evaluate=False)
    info = rig.overview()
    assert (info.proposed, info.to_move, info.moved) == (2, 0, 3)


# --- Users ---------------------------------------------------------------------------------


@db
def test_users_are_separated(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    group = rig.group_of("shop.example.invalid")
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")

    async def other() -> tuple[Any, ...]:
        async with rig.factory() as session:
            return (
                await mail_cleanup.list_groups(session, rig.encryptor, user_id=2),
                await mail_cleanup.group_mails(
                    session, rig.encryptor, user_id=2, group_id=group.id
                ),
                await mail_cleanup.job_overview(session, user_id=2),
                await mail_backfill.cancel_job(session, user_id=2, account_key="test_a", now=NOW),
                await mail_cleanup.answer_item(
                    session,
                    rig.encryptor,
                    user_id=2,
                    group_id=group.id,
                    mail_id=uuid.UUID(rig.mail_id(1)),
                    answer="sort",
                    now=NOW,
                ),
            )

    groups, mails, jobs, cancelled, item = asyncio.run(other())
    assert groups == [] and mails is None and jobs == [] and not cancelled
    assert item.outcome == "not_found"
    assert rig.answer(group, "sort", user_id=2).outcome == "not_found"
    assert rig.statuses() == {"proposed": 5}
    assert rig.env.sql("SELECT DISTINCT user_id FROM mail_cleanup_items") == [(1,)]


# --- Endpoints -----------------------------------------------------------------------------


@db
def test_endpoints_need_a_signature(env: Env) -> None:  # noqa: F811
    for method, path in (
        ("get", "/v1/mail-cleanup/jobs"),
        ("get", "/v1/mail-cleanup/groups"),
        ("get", f"/v1/mail-cleanup/groups/{uuid.uuid4()}/mails"),
        ("post", "/v1/mail-cleanup/start"),
        ("post", "/v1/mail-cleanup/cancel"),
        ("post", f"/v1/mail-cleanup/groups/{uuid.uuid4()}/answer"),
        ("post", f"/v1/mail-cleanup/groups/{uuid.uuid4()}/mails/{uuid.uuid4()}/answer"),
    ):
        assert getattr(env.client, method)(path).status_code == 401, path


@db
def test_start_validates_and_runs_in_the_background(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    api = _Api(rig)
    for bad in (
        {"account_key": "test_a", "days": 0},
        {"account_key": "test_a", "days": 1096},
        {"account_key": "test_a", "extra": 1},
        {"account_key": "Not A Key"},
        b"not json",
        b"",
    ):
        assert api.post("/v1/mail-cleanup/start", bad).status_code == 422
    assert api.post("/v1/mail-cleanup/start", {"account_key": "unknown"}).status_code == 404
    assert rig.env.sql("SELECT count(*) FROM mail_cleanup_jobs") == [(0,)]
    started = api.post("/v1/mail-cleanup/start", {"account_key": "test_a", "days": 200})
    assert started.status_code == 200, started.text
    job = started.json()["jobs"][0]
    assert job["status"] == "running" and job["days"] == 200 and job["fetched"] == 0
    # The request does not touch the mail server: the stage of the service does.
    assert rig.servers["test_a"].log == []
    rig.stage()
    jobs = api.get("/v1/mail-cleanup/jobs").json()["jobs"]
    assert jobs[0]["proposed"] == 5 and jobs[0]["total"] == 6
    groups = api.get("/v1/mail-cleanup/groups").json()["groups"]
    assert [g["domain"] for g in groups] == ["shop.example.invalid", "laden.example.invalid"]
    assert groups[0]["count"] == 3 and groups[0]["name"] == "Shop"


@db
def test_start_needs_the_sorting_switched_on(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    api = _Api(rig)
    rig.env.sql(
        "UPDATE source_configs SET settings = settings || '{\"sort_enabled\": false}'::jsonb"
    )
    response = api.post("/v1/mail-cleanup/start", {"account_key": "test_a"})
    assert response.status_code == 409
    assert rig.env.sql("SELECT count(*) FROM mail_cleanup_jobs") == [(0,)]


@db
def test_cancel_endpoint(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    api = _Api(rig)
    assert api.post("/v1/mail-cleanup/cancel", {"account_key": "test_a"}).status_code == 404
    assert api.post("/v1/mail-cleanup/cancel", {"account_key": "test_a", "x": 1}).status_code == 422
    api.post("/v1/mail-cleanup/start", {"account_key": "test_a"})
    assert api.post("/v1/mail-cleanup/cancel", {"account_key": "test_a"}).json() == {"status": "ok"}
    assert rig.env.sql("SELECT status FROM mail_cleanup_jobs") == [("cancelled",)]


@db
def test_answer_endpoints_and_rejected_inputs(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    api = _Api(rig)
    api.post("/v1/mail-cleanup/start", {"account_key": "test_a"})
    rig.stage()
    shop = rig.group_of("shop.example.invalid")
    path = f"/v1/mail-cleanup/groups/{shop.id}/answer"
    for bad in ({"answer": "maybe"}, {"answer": "sort", "extra": 1}, {}, b"not json", b""):
        assert api.post(path, bad).status_code == 422
    assert (
        api.post("/v1/mail-cleanup/groups/not-a-uuid/answer", {"answer": "sort"}).status_code == 422
    )
    unknown = f"/v1/mail-cleanup/groups/{uuid.uuid4()}/answer"
    assert api.post(unknown, {"answer": "sort"}).status_code == 404
    assert rig.statuses() == {"proposed": 5}  # nothing changed so far
    mails = api.get(f"/v1/mail-cleanup/groups/{shop.id}/mails").json()["mails"]
    assert len(mails) == 3
    one = api.post(
        f"/v1/mail-cleanup/groups/{shop.id}/mails/{mails[0]['id']}/answer", {"answer": "keep"}
    )
    assert one.json() == {"status": "done", "count": 1}
    conflict = api.post(
        f"/v1/mail-cleanup/groups/{shop.id}/mails/{mails[0]['id']}/answer", {"answer": "sort"}
    )
    assert conflict.status_code == 409
    # A mail of another group does not fit this group.
    other = rig.group_of("laden.example.invalid")
    wrong = api.post(
        f"/v1/mail-cleanup/groups/{other.id}/mails/{mails[1]['id']}/answer", {"answer": "sort"}
    )
    assert wrong.status_code == 404
    done = api.post(path, {"answer": "sort", "remember": True})
    assert done.json() == {"status": "pending", "count": 2}
    assert api.post(path, {"answer": "sort"}).json() == {"status": "pending", "count": 0}
    assert rig.inbox_uids() == [1, 2, 3, 4, 5]  # the request moved nothing
    rig.sort(rig.sort_account(), evaluate=False)
    assert len(rig.sort_folder_uids()) == 2
    assert [g["domain"] for g in api.get("/v1/mail-cleanup/groups").json()["groups"]] == [
        "laden.example.invalid"
    ]
    assert api.get("/v1/mail-sort/rules").json()["rules"][0]["value"] == "shop.example.invalid"


@db
def test_foreign_ids_give_404_and_nothing_is_visible(cleanup_rig: CleanupRig) -> None:
    rig = cleanup_rig
    _shop_and_laden(rig)
    rig.start()
    rig.stage()
    shop = rig.group_of("shop.example.invalid")
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    api = _Api(rig)
    rig.env.sql("UPDATE devices SET user_id = 2")  # the device now belongs to the other user
    assert api.get("/v1/mail-cleanup/jobs").json() == {"jobs": []}
    assert api.get("/v1/mail-cleanup/groups").json() == {"groups": []}
    assert api.get(f"/v1/mail-cleanup/groups/{shop.id}/mails").status_code == 404
    assert (
        api.post(f"/v1/mail-cleanup/groups/{shop.id}/answer", {"answer": "sort"}).status_code == 404
    )
    assert api.post("/v1/mail-cleanup/cancel", {"account_key": "test_a"}).status_code == 404
    assert rig.statuses() == {"proposed": 5}
    assert rig.inbox_uids() == [1, 2, 3, 4, 5]


def test_the_sort_folder_name_is_the_same_as_for_the_ongoing_sorting() -> None:
    assert SORT_FOLDER == "VANTA/Aussortiert"
