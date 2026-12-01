"""Tests for the push delivery through ntfy (server/delivery/push.py, server/api/push.py).

Pure tests always run. Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_uploads.py)
and DROP the public schema: use an empty throwaway database only. All data is artificial.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.api.push import PushSetup, PushTestResult
from server.config import Settings
from server.delivery import push
from server.delivery.push import TEXTS, decide, start_of_local_day
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

# 12:00 UTC is 13:00 in Berlin in winter: outside the quiet hours (22:30 to 06:30).
NOON = datetime(2030, 1, 15, 12, 0, tzinfo=UTC)
NIGHT = datetime(2030, 1, 15, 23, 30, tzinfo=UTC)  # 00:30 in Berlin


def _settings(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "postgres_password": "unused-test-value",
        "ntfy_url": "http://ntfy.invalid",
        "ntfy_public_url": "https://ntfy.example.invalid",
        "ntfy_publish_token": "tk_publish_artificial",
        "ntfy_subscribe_token": "tk_subscribe_artificial",
        "push_budget_per_day": 2,
    }
    return Settings(_env_file=None, **{**values, **changes})


# --- Decision: budget, quiet hours, urgency (no database) -------------------------------------


def _decide(**changes: Any) -> push.Decision:
    values: dict[str, Any] = {
        "sent_today": 0,
        "budget": 3,
        "local_minutes": 12 * 60,
        "quiet_start": 22 * 60 + 30,
        "quiet_end": 6 * 60 + 30,
        "urgent": False,
    }
    return decide(**{**values, **changes})


def test_normal_push_within_budget_goes_out() -> None:
    assert _decide(sent_today=2) == push.Decision(True, "sent")


def test_budget_blocks_the_next_push() -> None:
    assert _decide(sent_today=3) == push.Decision(False, "skipped_budget")
    assert _decide(budget=0) == push.Decision(False, "skipped_budget")


def test_quiet_hours_block_also_across_midnight() -> None:
    assert _decide(local_minutes=23 * 60) == push.Decision(False, "skipped_quiet")
    assert _decide(local_minutes=3 * 60) == push.Decision(False, "skipped_quiet")
    assert _decide(local_minutes=6 * 60 + 30).send


def test_urgent_goes_through_budget_and_quiet_hours() -> None:
    assert _decide(sent_today=99, local_minutes=3 * 60, urgent=True).send
    assert _decide(budget=0, urgent=True).send


def test_test_message_is_exempt() -> None:
    assert _decide(sent_today=99, local_minutes=3 * 60, is_test=True).send


def test_local_day_starts_at_local_midnight() -> None:
    assert start_of_local_day(NOON, "Europe/Berlin") == datetime(2030, 1, 14, 23, 0, tzinfo=UTC)
    # 23:30 UTC is already the next local day.
    assert start_of_local_day(NIGHT, "Europe/Berlin") == datetime(2030, 1, 15, 23, 0, tzinfo=UTC)


# --- Texts and schemas (no database) ----------------------------------------------------------


def test_texts_are_neutral_and_fixed() -> None:
    assert set(TEXTS) == {"important_mail", "timetable_change", "health_outlier", "test"}
    assert TEXTS["important_mail"][1] == "Neue wichtige Mail"
    assert TEXTS["timetable_change"][1] == "Stundenplan geändert"
    for title, message in TEXTS.values():
        assert title == "VANTA"
        assert len(message) < 40
    # No health values or words that give the topic away.
    health = TEXTS["health_outlier"][1].lower()
    assert not any(ch.isdigit() for ch in health)
    assert not any(word in health for word in ("puls", "hrv", "schlaf", "gewicht", "blut"))


def test_push_off_without_url_or_token() -> None:
    assert push.configured(_settings())
    assert not push.configured(_settings(ntfy_url=""))
    assert not push.configured(_settings(ntfy_publish_token=None))
    assert not push.configured(_settings(ntfy_publish_token=""))


def test_response_schemas_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        PushSetup(configured=False, server_url="", topic="", token="", extra="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        PushTestResult(status="skipped_budget")
    with pytest.raises(ValidationError):
        PushSetup(configured=True, server_url="x" * 301, topic="t", token="t")


def test_budget_setting_has_bounds() -> None:
    with pytest.raises(ValidationError):
        _settings(push_budget_per_day=-1)
    with pytest.raises(ValidationError):
        _settings(push_budget_per_day=1000)


# --- Delivery with database -------------------------------------------------------------------


class Ntfy:
    """Stands in for the ntfy server and records what arrives."""

    def __init__(self, status: int = 200, error: bool = False) -> None:
        self.status = status
        self.error = error
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error:
            raise httpx.ConnectError("down")
        return httpx.Response(self.status, json={"id": "x"})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def run(work: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
    """Run ``work`` with a session on the test database (the suite has no async plugin)."""
    assert TEST_URL is not None

    async def go() -> Any:
        engine = create_async_engine(TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                result = await work(session)
                await session.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _log(env: Env, user: int = 1) -> list[tuple[object, ...]]:  # noqa: F811
    return env.sql(
        f"SELECT kind, urgent, status FROM push_deliveries WHERE user_id = {user} ORDER BY id"
    )


@db
def test_budget_quiet_hours_and_urgency(env: Env) -> None:  # noqa: F811
    ntfy = Ntfy()
    settings = _settings()

    def go(now: datetime, **kw: Any) -> str:
        async def work(session: AsyncSession) -> str:
            return await push.deliver(
                session, settings, user_id=1, kind="important_mail", now=now,
                transport=ntfy.transport, **kw,
            )  # fmt: skip

        return str(run(work))

    assert go(NOON) == "sent"
    assert go(NOON) == "sent"
    assert go(NOON) == "skipped_budget"
    assert go(NOON, urgent=True) == "sent"
    assert go(NIGHT) == "skipped_quiet"
    assert go(NIGHT, urgent=True) == "sent"
    # The next local day has a fresh budget.
    assert go(NOON + timedelta(days=1)) == "sent"
    assert len(ntfy.requests) == 5
    assert [row[2] for row in _log(env)].count("skipped_budget") == 1


@db
def test_message_is_neutral_and_carries_click_and_token(env: Env) -> None:  # noqa: F811
    ntfy = Ntfy()

    async def work(session: AsyncSession) -> str:
        return await push.deliver(
            session, _settings(), user_id=1, kind="health_outlier", now=NOON,
            transport=ntfy.transport,
        )  # fmt: skip

    run(work)
    (request,) = ntfy.requests
    body = json.loads(request.content)
    assert body["message"] == "Neue Auffälligkeit"
    assert body["click"] == "vanta://open"
    assert set(body) == {"topic", "title", "message", "priority", "click"}
    assert request.headers["authorization"] == "Bearer tk_publish_artificial"
    topic = env.sql("SELECT topic FROM push_topics WHERE user_id = 1")[0][0]
    assert body["topic"] == topic
    assert str(topic).startswith("vanta-") and len(str(topic)) >= 30
    # The log holds no text.
    assert _log(env) == [("health_outlier", False, "sent")]


@db
def test_ntfy_errors_block_nothing(env: Env) -> None:  # noqa: F811
    settings = _settings()

    def go(ntfy: Ntfy) -> str:
        async def work(session: AsyncSession) -> str:
            return await push.deliver(
                session, settings, user_id=1, kind="important_mail", now=NOON,
                transport=ntfy.transport,
            )  # fmt: skip

        return str(run(work))

    assert [go(Ntfy(error=True)), go(Ntfy(status=500)), go(Ntfy(status=401))] == ["failed"] * 3
    # Failed attempts do not use up the budget.
    assert go(Ntfy()) == "sent"
    assert [row[2] for row in _log(env)] == ["failed", "failed", "failed", "sent"]


@db
def test_not_configured_is_logged_and_sends_nothing(env: Env) -> None:  # noqa: F811
    ntfy = Ntfy()

    async def work(session: AsyncSession) -> str:
        return await push.deliver(
            session, _settings(ntfy_url=""), user_id=1, kind="test", now=NOON,
            transport=ntfy.transport,
        )  # fmt: skip

    assert run(work) == "not_configured"
    assert ntfy.requests == []
    assert _log(env) == [("test", False, "not_configured")]


@db
def test_users_are_separated(env: Env) -> None:  # noqa: F811
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    ntfy = Ntfy()
    settings = _settings(push_budget_per_day=1)

    def go(user: int) -> str:
        async def work(session: AsyncSession) -> str:
            return await push.deliver(
                session, settings, user_id=user, kind="important_mail", now=NOON,
                transport=ntfy.transport,
            )  # fmt: skip

        return str(run(work))

    # The budget of user 1 does not use up that of user 2.
    assert go(1) == "sent"
    assert go(2) == "sent"
    topics = [json.loads(r.content)["topic"] for r in ntfy.requests]
    assert topics[0] != topics[1]
    assert len(_log(env, 1)) == 1 and len(_log(env, 2)) == 1

    async def same(session: AsyncSession) -> str:
        return await push.topic_for(session, user_id=1)

    assert run(same) == topics[0]


@db
def test_alert_dispatch_is_idempotent_and_retries_after_failure(env: Env) -> None:  # noqa: F811
    mail = "00000000-0000-0000-0000-000000000001"
    old = "00000000-0000-0000-0000-000000000002"
    env.sql(
        "INSERT INTO important_alerts (user_id, mail_id, created_at) VALUES "
        f"(1, '{mail}', now()), (1, '{old}', now() - interval '3 hours')"
    )
    settings = _settings()

    def dispatch(ntfy: Ntfy) -> int:
        async def work(session: AsyncSession) -> int:
            return await push.dispatch_important_alerts(
                session, settings, user_id=1, transport=ntfy.transport
            )

        return int(run(work))

    def open_alert(mail_id: str) -> list[tuple[object, ...]]:
        return env.sql(
            f"SELECT pushed_at IS NULL FROM important_alerts WHERE mail_id = '{mail_id}'"
        )

    assert dispatch(Ntfy(error=True)) == 0
    # Failure leaves the alert open ...
    assert open_alert(mail) == [(True,)]
    ntfy = Ntfy()
    assert dispatch(ntfy) == 1
    # ... and a repeated run sends nothing more. The old alert is never pushed.
    assert dispatch(ntfy) == 0
    assert len(ntfy.requests) == 1
    assert open_alert(mail) == [(False,)]
    assert open_alert(old) == [(True,)]


# --- Endpoints --------------------------------------------------------------------------------


def _signed(env: Env, device: int, method: str, path: str) -> Any:  # noqa: F811
    headers = env.signed(device, method=method, path=path)
    return env.client.request(method, path, headers=headers)


@db
def test_endpoints_need_a_signature(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/push").status_code == 401
    assert env.client.post("/v1/push/test").status_code == 401
    assert env.sql("SELECT count(*) FROM push_topics") == [(0,)]


@db
def test_setup_shows_topic_and_token_only_when_configured(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = env.register()
    off = _signed(env, device, "GET", "/v1/push").json()
    assert off == {"configured": False, "server_url": "", "topic": "", "token": ""}
    assert env.sql("SELECT count(*) FROM push_topics") == [(0,)]
    monkeypatch.setenv("NTFY_URL", "http://ntfy.invalid")
    monkeypatch.setenv("NTFY_PUBLIC_URL", "https://ntfy.example.invalid")
    monkeypatch.setenv("NTFY_PUBLISH_TOKEN", "tk_publish_artificial")
    monkeypatch.setenv("NTFY_SUBSCRIBE_TOKEN", "tk_subscribe_artificial")
    from server.config import get_settings

    get_settings.cache_clear()
    on = _signed(env, device, "GET", "/v1/push").json()
    assert on["configured"] is True
    assert on["token"] == "tk_subscribe_artificial"  # read-only token, not the publish token
    assert on["server_url"] == "https://ntfy.example.invalid"
    assert on["topic"] == _signed(env, device, "GET", "/v1/push").json()["topic"]
    assert "tk_publish_artificial" not in json.dumps(on)


@db
def test_test_button_sends_and_is_rate_limited(
    env: Env,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = env.register()
    ntfy = Ntfy()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": ntfy.transport})
    )
    monkeypatch.setenv("NTFY_URL", "http://ntfy.invalid")
    monkeypatch.setenv("NTFY_PUBLISH_TOKEN", "tk_publish_artificial")
    monkeypatch.setenv("PUSH_BUDGET_PER_DAY", "0")
    from server.config import get_settings

    get_settings.cache_clear()
    first = _signed(env, device, "POST", "/v1/push/test")
    assert first.status_code == 200, first.text
    assert first.json() == {"status": "sent"}  # exempt from budget 0
    assert _signed(env, device, "POST", "/v1/push/test").status_code == 429
    assert json.loads(ntfy.requests[0].content)["message"] == "Testmitteilung"
    assert env.sql("SELECT kind, status FROM push_deliveries") == [("test", "sent")]
