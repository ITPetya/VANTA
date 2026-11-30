"""Tests for the sources of the users (schemas, endpoints, secrets, OAuth state, connectors).

Database tests need ``VANTA_TEST_DATABASE_URL`` (see test_data_model.py) and DROP the public
schema: use an empty throwaway database only. All names, hosts and secrets are artificial.
"""

import asyncio
import base64
import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from server.api import sources as sources_api
from server.api.sources import SecretBody, SourceCreate, SourceUpdate
from server.api.uploads import get_upload_encryptor
from server.api.whoop_callback import get_login_completer
from server.config import Settings, get_settings
from server.crypto import DecryptionError, Encryptor, FileKeyProvider, generate_key_line
from server.db.models import MailMessage, RawItem
from server.ingest import mail, oauth_state, source_check, untis
from server.ingest.source_check import CheckResult, DefaultChecker
from server.ingest.source_schemas import (
    FeedSettings,
    MailImapSettings,
    RssSettings,
    UntisSettings,
    WhoopSettings,
    is_public_address,
    validate_feed_url,
    validate_public_hostname,
    validate_secret,
    validate_settings,
)
from server.ingest.source_store import (
    SECRET_PURPOSE,
    SourceExistsError,
    active_user_ids,
    create_source,
    set_secret,
)
from server.ingest.uploads import ensure_source
from server.ingest.user_sources import for_each_user, mail_accounts, news_feeds, untis_source
from server.processing.handlers import process_pending
from server.processing.queue import ingest_raw_item
from server.sources_cli import LegacySettings, import_legacy
from server.tests.test_device_auth import Env
from server.tests.test_mail import NOW, FakeImap, FakeServer, make_mail
from server.tests.test_uploads import env  # noqa: F401 - fixture

TEST_URL = os.environ.get("VANTA_TEST_DATABASE_URL") or None
db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

PASSWORD = "test-secret-passwort-nicht-echt"  # noqa: S105
OTHER_PASSWORD = "anderes-test-passwort-nicht-echt"  # noqa: S105
MAIL = {"host": "mail.example.com", "user": "test-nutzer", "folders": ["INBOX"]}
UNTIS = {"server": "test.webuntis.com", "school": "test-schule", "user": "test-schueler"}
FEED = {"key": "test_feed", "name": "Testfeed", "url": "https://feeds.example.com/rss"}


# --- Schemas (no database) ---------------------------------------------------------------


def test_valid_settings_are_accepted() -> None:
    assert MailImapSettings.model_validate(MAIL).port == 993
    assert UntisSettings.model_validate(UNTIS).server == "test.webuntis.com"
    assert RssSettings.model_validate({"feeds": [FEED]}).feeds[0].enabled
    assert WhoopSettings.model_validate({}) is not None


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "192.168.1.10"},  # private address
        {"host": "10.0.0.5"},
        {"host": "127.0.0.1"},
        {"host": "169.254.169.254"},  # link local (cloud metadata)
        {"host": "8.8.8.8"},  # not even a public address: names only
        {"host": "::1"},
        {"host": "[::1]"},
        {"host": "localhost"},
        {"host": "nas.local"},
        {"host": "drucker.fritz.box.lan"},
        {"host": "server.home.arpa"},
        {"host": "mail.example.com:993"},  # port in the host
        {"host": "mail.example.com/pfad"},
        {"host": "mail example.com"},
        {"host": "mail..example.com"},
        {"host": ""},
        {"host": "münchen.example.com"},
        {"port": 143},  # only 993
        {"port": 465},
        {"port": 22},
        {"port": 0},
        {"folders": []},
        {"folders": ["INBOX", "INBOX"]},
        {"folders": ['IN"BOX']},
        {"user": ""},
        {"unknown": 1},
    ],
)
def test_mail_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MailImapSettings.model_validate({**MAIL, **changes})


@pytest.mark.parametrize(
    "changes",
    [
        {"server": "evil.example.com"},  # foreign domain
        {"server": "test.webuntis.com.evil.example.com"},
        {"server": "webuntis.com"},
        {"server": "evilwebuntis.com"},
        {"server": "10.0.0.1"},
        {"server": "test.webuntis.com:8443"},
        {"server": "https://test.webuntis.com"},
        {"school": ""},
        {"user": "x" * 101},
        {"unknown": "x"},
    ],
)
def test_untis_schema_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        UntisSettings.model_validate({**UNTIS, **changes})


@pytest.mark.parametrize(
    "url",
    [
        "http://feeds.example.com/rss",  # no https
        "https://192.168.0.1/rss",
        "https://127.0.0.1/rss",
        "https://localhost/rss",
        "https://[::1]/rss",
        "https://169.254.169.254/latest/meta-data",
        "https://nas.local/rss",
        "https://feeds.example.com:8443/rss",
        "https://user:pass@feeds.example.com/rss",
        "https://feeds.example.com/rss#x",
        "ftp://feeds.example.com/rss",
        "file:///etc/passwd",
        "//feeds.example.com/rss",
        "https://feeds.example.com/ r",
        "",
        "https://" + "a" * 2000 + ".example.com/rss",
    ],
)
def test_feed_url_rejects(url: str) -> None:
    with pytest.raises(ValueError):
        validate_feed_url(url)
    with pytest.raises(ValidationError):
        FeedSettings.model_validate({**FEED, "url": url})


def test_feed_list_rules() -> None:
    with pytest.raises(ValidationError):
        RssSettings.model_validate({"feeds": [FEED, FEED]})  # duplicate key
    many = [{**FEED, "key": f"f{i}"} for i in range(51)]
    with pytest.raises(ValidationError):
        RssSettings.model_validate({"feeds": many})
    assert len(RssSettings.model_validate({"feeds": many[:50]}).feeds) == 50
    with pytest.raises(ValidationError):
        RssSettings.model_validate({"feeds": [{**FEED, "unknown": 1}]})
    with pytest.raises(ValidationError):
        RssSettings.model_validate({"feeds": [], "unknown": 1})
    with pytest.raises(ValidationError):
        RssSettings.model_validate({"feeds": [{**FEED, "key": "Gross Schrift"}]})


def test_whoop_has_no_settings() -> None:
    with pytest.raises(ValidationError):
        WhoopSettings.model_validate({"token": "x"})


def test_validate_settings_errors_do_not_echo_values() -> None:
    with pytest.raises(ValueError) as caught:
        validate_settings("mail_imap", {**MAIL, "host": "192.168.77.77"})
    assert "192.168.77.77" not in str(caught.value)
    with pytest.raises(ValueError):
        validate_settings("unknown_kind", {})


@pytest.mark.parametrize(
    ("value", "public"),
    [
        ("93.184.216.34", True),
        ("2606:4700:4700::1111", True),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("127.0.0.1", False),
        ("169.254.1.1", False),
        ("100.64.0.1", False),  # shared address space (Tailscale)
        ("0.0.0.0", False),  # noqa: S104
        ("224.0.0.1", False),
        ("::1", False),
        ("fe80::1", False),
        ("fc00::1", False),
        ("::ffff:192.168.1.1", False),  # IPv4 mapped
        ("not-an-address", False),
    ],
)
def test_public_address_check(value: str, public: bool) -> None:
    assert is_public_address(value) is public


def test_hostname_is_normalised() -> None:
    assert validate_public_hostname("Mail.Example.COM.") == "mail.example.com"


def test_secret_rules() -> None:
    assert validate_secret(PASSWORD) == PASSWORD
    for bad in ("", "x" * 201, "a\nb", "a\x00b"):
        with pytest.raises(ValueError):
            validate_secret(bad)


def test_request_schemas_reject_unknown_fields_and_bad_combinations() -> None:
    base = {"kind": "mail_imap", "key": "konto_a", "name": "Konto A", "settings": MAIL}
    assert SourceCreate.model_validate({**base, "secret": PASSWORD}).secret is not None
    for bad in (
        {**base, "unknown": 1},
        {**base, "key": "Konto A"},
        {**base, "key": "x" * 41},
        {**base, "kind": "ftp"},
        {**base, "settings": {**MAIL, "port": 143}},
        {**base, "secret": "x" * 201},
        {**base, "secret": "a\nb"},
        {"kind": "rss", "key": "news", "name": "N", "settings": {"feeds": []}, "secret": "x"},
        {"kind": "whoop", "key": "whoop", "name": "W", "settings": {}, "secret": "x"},
    ):
        with pytest.raises(ValidationError):
            SourceCreate.model_validate(bad)
    with pytest.raises(ValidationError):
        SourceUpdate.model_validate({})
    with pytest.raises(ValidationError):
        SourceUpdate.model_validate({"name": "A", "unknown": 1})
    with pytest.raises(ValidationError):
        SecretBody.model_validate({"secret": PASSWORD, "unknown": 1})


def test_secrets_do_not_show_up_in_repr_or_dump() -> None:
    body = SourceCreate.model_validate(
        {"kind": "untis", "key": "untis", "name": "U", "settings": UNTIS, "secret": PASSWORD}
    )
    assert PASSWORD not in repr(body) and PASSWORD not in str(body)
    account = mail.MailAccount.model_validate(
        {
            "key": "a",
            "name": "A",
            "host": "mail.example.com",
            "user": "u",
            "password": PASSWORD,
        }
    )
    assert PASSWORD not in repr(account) and PASSWORD not in json.dumps(account.model_dump())


# --- Crypto purpose ----------------------------------------------------------------------


def _encryptor(tmp_path: Path) -> Encryptor:
    level2, level3 = tmp_path / "level2.key", tmp_path / "level3.key"
    level2.write_text(generate_key_line() + "\n", encoding="utf-8")
    level3.write_text(generate_key_line() + "\n", encoding="utf-8")
    return Encryptor(FileKeyProvider({2: level2, 3: level3}))


def test_purpose_gets_its_own_key(tmp_path: Path) -> None:
    enc = _encryptor(tmp_path)
    blob = enc.encrypt(1, 2, b"geheim", purpose=SECRET_PURPOSE)
    assert enc.decrypt(1, 2, blob, purpose=SECRET_PURPOSE) == b"geheim"
    with pytest.raises(DecryptionError):
        enc.decrypt(1, 2, blob)  # without purpose
    with pytest.raises(DecryptionError):
        enc.decrypt(1, 2, blob, purpose="other")
    with pytest.raises(DecryptionError):
        enc.decrypt(2, 2, blob, purpose=SECRET_PURPOSE)  # other user
    plain = enc.encrypt(1, 2, b"geheim")
    with pytest.raises(DecryptionError):
        enc.decrypt(1, 2, plain, purpose=SECRET_PURPOSE)
    assert enc.decrypt(1, 2, plain) == b"geheim"  # old data without purpose still works


# --- Connection tests with a stand-in server (no database) --------------------------------


def _settings() -> Settings:
    return Settings(postgres_password="unused-test-value", _env_file=None)


def _stand_in(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)

    async def public(host: str, port: int) -> None:
        return None

    monkeypatch.setattr(source_check, "ensure_public_resolution", public)


def _untis_handler(methods: list[str], bad_login: bool = False) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        methods.append(body["method"])
        if body["method"] == "authenticate" and bad_login:
            return httpx.Response(200, json={"error": {"code": -8504, "message": "secret"}})
        if body["method"] == "authenticate":
            assert body["params"]["password"] == PASSWORD
            result = {"sessionId": "abc", "personId": 5, "personType": 5}
            return httpx.Response(200, json={"result": result})
        return httpx.Response(200, json={"result": {}})

    return handler


def test_untis_check_logs_in_and_out(monkeypatch: pytest.MonkeyPatch) -> None:
    methods: list[str] = []
    _stand_in(monkeypatch, _untis_handler(methods))
    result = asyncio.run(DefaultChecker(_settings())("untis", UNTIS, PASSWORD))
    assert result.ok and methods == ["authenticate", "logout"]


def test_untis_check_bad_login_gives_a_fixed_text(monkeypatch: pytest.MonkeyPatch) -> None:
    methods: list[str] = []
    _stand_in(monkeypatch, _untis_handler(methods, bad_login=True))
    result = asyncio.run(DefaultChecker(_settings())("untis", UNTIS, PASSWORD))
    assert not result.ok and "secret" not in result.message and PASSWORD not in result.message


def test_untis_check_refuses_a_name_that_points_into_the_home_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append("request")
        return httpx.Response(200, json={})

    _stand_in(monkeypatch, handler)

    async def private(host: str, port: int) -> None:
        raise ValueError("host name points to a non-public address")

    monkeypatch.setattr(source_check, "ensure_public_resolution", private)
    result = asyncio.run(DefaultChecker(_settings())("untis", UNTIS, PASSWORD))
    assert not result.ok and called == []


def test_check_without_secret_does_not_connect() -> None:
    checker = DefaultChecker(_settings())
    assert not asyncio.run(checker("untis", UNTIS, None)).ok
    assert not asyncio.run(checker("mail_imap", {**MAIL, "port": 993}, None)).ok


def test_mail_check_logs_in_and_out(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer(password=PASSWORD)
    monkeypatch.setattr(mail, "_connect_public", lambda account, timeout: FakeImap(server))
    result = asyncio.run(DefaultChecker(_settings())("mail_imap", MAIL, PASSWORD))
    assert result.ok
    assert [entry[0] for entry in server.log] == ["LOGIN", "LOGOUT"]  # no folder opened


def test_mail_check_wrong_password_and_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    server = FakeServer(password=OTHER_PASSWORD)
    monkeypatch.setattr(mail, "_connect_public", lambda account, timeout: FakeImap(server))
    result = asyncio.run(DefaultChecker(_settings())("mail_imap", MAIL, PASSWORD))
    assert not result.ok and "secret server text" not in result.message

    def unreachable(account: Any, timeout: int) -> Any:
        raise mail.MailError("Verbindung fehlgeschlagen")

    monkeypatch.setattr(mail, "_connect_public", unreachable)
    result = asyncio.run(DefaultChecker(_settings())("mail_imap", MAIL, PASSWORD))
    assert not result.ok and "erreichbar" in result.message


def test_mail_connection_goes_only_to_public_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    account = mail.MailAccount.model_validate(
        {"key": "a", "name": "A", "host": "mail.example.com", "user": "u", "password": "x"}
    )

    def private(*args: Any, **kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.20", 993))]

    monkeypatch.setattr(socket, "getaddrinfo", private)
    with pytest.raises(mail.MailError, match="nicht öffentlich"):
        mail._connect_public(account, 5)


_RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Testmeldung</title><link>https://feeds.example.com/a</link></item></channel></rss>"""


def test_feed_check_fetches_and_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=_RSS)

    _stand_in(monkeypatch, handler)
    result = asyncio.run(DefaultChecker(_settings())("rss", {"feeds": [FEED]}, None))
    assert result.ok and seen == [FEED["url"]]


def test_feed_redirect_into_the_home_network_is_not_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "feeds.example.com":
            return httpx.Response(302, headers={"location": "https://192.168.1.1/rss"})
        return httpx.Response(200, content=_RSS)

    _stand_in(monkeypatch, handler)
    result = asyncio.run(DefaultChecker(_settings())("rss", {"feeds": [FEED]}, None))
    assert not result.ok and seen == [FEED["url"]]


def test_feed_redirect_to_http_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "http://feeds.example.com/rss"})

    _stand_in(monkeypatch, handler)
    assert not asyncio.run(DefaultChecker(_settings())("rss", {"feeds": [FEED]}, None)).ok


def test_check_has_a_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(*args: Any) -> CheckResult:
        await asyncio.sleep(5)
        return CheckResult(True, "x")

    monkeypatch.setitem(source_check._CHECKS, "untis", slow)  # noqa: SLF001
    monkeypatch.setattr(source_check, "CHECK_TIMEOUT_SECONDS", 0.05)
    result = asyncio.run(DefaultChecker(_settings())("untis", UNTIS, PASSWORD))
    assert not result.ok and "Zeit" in result.message


def test_rate_limiter_is_per_user_and_sliding() -> None:
    limiter = sources_api.RateLimiter(2, 60.0)
    assert limiter.allow(1, now=0) and limiter.allow(1, now=1)
    assert not limiter.allow(1, now=2)
    assert limiter.allow(2, now=2)  # other user is not affected
    assert limiter.allow(1, now=61)  # window has moved on


# --- Endpoints (database) ----------------------------------------------------------------


class Stand:
    """Records what the connection test was asked, answers with a set result."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.result = CheckResult(True, "Anmeldung erfolgreich.")

    async def __call__(self, kind: str, settings: dict[str, Any], secret: str | None) -> Any:
        self.calls.append((kind, settings, secret))
        return self.result


class Rig:
    def __init__(self, env: Env, tmp_path: Path) -> None:
        assert TEST_URL is not None
        self.env = env
        self.encryptor = _encryptor(tmp_path)
        self.stand = Stand()
        self.exchanged: list[tuple[int, str]] = []
        self.exchange_fails = False
        self.engine = create_async_engine(
            TEST_URL.replace("+psycopg", "+asyncpg"), poolclass=NullPool
        )
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
        self.device_a = env.register()
        self.env_b = Env(env.client, env.sync_url)
        self.device_b = int(
            env.sql(
                "INSERT INTO devices (user_id, name, public_key) VALUES "
                f"(2, 'Gerät B', decode('{self.env_b.public_b64}', 'base64')) RETURNING id"
            )[0][0]  # type: ignore[call-overload]
        )

        async def completer() -> Any:
            async def run(user_id: int, code: str) -> None:
                if self.exchange_fails:
                    raise RuntimeError("exchange failed")
                self.exchanged.append((user_id, code))

            return run

        app = env.client.app
        app.dependency_overrides[get_upload_encryptor] = lambda: self.encryptor  # type: ignore[attr-defined]
        app.dependency_overrides[sources_api.get_source_checker] = lambda: self.stand  # type: ignore[attr-defined]
        app.dependency_overrides[get_login_completer] = lambda: self._complete  # type: ignore[attr-defined]
        sources_api.test_limiter.reset()

    async def _complete(self, user_id: int, code: str) -> None:
        if self.exchange_fails:
            raise RuntimeError("exchange failed")
        self.exchanged.append((user_id, code))

    def call(
        self,
        who: str,
        method: str,
        path: str,
        payload: dict[str, Any] | bytes | None = None,
    ) -> Any:
        signer, device = (self.env, self.device_a) if who == "a" else (self.env_b, self.device_b)
        body = (
            b""
            if payload is None
            else (payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        )
        headers = signer.signed(device, method=method, path=path, body=body)
        if body:
            headers["Content-Type"] = "application/json"
        response = self.env.client.request(method, path, content=body, headers=headers)
        return response

    def create(self, who: str = "a", **changes: Any) -> Any:
        payload = {
            "kind": "mail_imap",
            "key": "konto_a",
            "name": "Konto A",
            "settings": MAIL,
            "secret": PASSWORD,
            **changes,
        }
        return self.call(who, "POST", "/v1/sources", payload)

    def run(self, coro: Any) -> Any:
        return asyncio.run(coro)


def stored_blob(rig: "Rig") -> bytes:
    value = rig.env.sql("SELECT secret_blob FROM source_secrets")[0][0]
    assert isinstance(value, bytes | memoryview)
    return bytes(value)


def monitored(rig: "Rig") -> dict[str, bool]:
    rows = rig.env.sql("SELECT source_key, monitored FROM data_sources ORDER BY source_key")
    return {str(key): bool(flag) for key, flag in rows}


@pytest.fixture
def rig(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:  # noqa: F811
    monkeypatch.setenv("WHOOP_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("WHOOP_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("WHOOP_REDIRECT_URI", "https://vanta.example.com/whoop/callback")
    get_settings.cache_clear()
    yield Rig(env, tmp_path)
    get_settings.cache_clear()


@db
def test_all_endpoints_need_a_signature(rig: Rig) -> None:
    client = rig.env.client
    assert client.get("/v1/sources").status_code == 401
    assert client.post("/v1/sources", json={}).status_code == 401
    assert client.patch("/v1/sources/x", json={"name": "A"}).status_code == 401
    assert client.put("/v1/sources/x/secret", json={"secret": "a"}).status_code == 401
    assert client.delete("/v1/sources/x").status_code == 401
    assert client.post("/v1/sources/x/test").status_code == 401
    assert client.post("/v1/sources/oauth/whoop/start").status_code == 401


@db
def test_create_list_and_never_return_the_secret(rig: Rig) -> None:
    response = rig.create()
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["has_secret"] is True and created["status"] == "pending"
    listing = rig.call("a", "GET", "/v1/sources")
    assert listing.status_code == 200
    item = listing.json()["sources"][0]
    assert item["key"] == "konto_a" and item["settings"]["host"] == "mail.example.com"
    assert set(item) == {
        "kind",
        "key",
        "name",
        "active",
        "settings",
        "status",
        "has_secret",
        "last_success_at",
        "last_error",
    }
    for text in (response.text, listing.text):
        assert PASSWORD not in text and PASSWORD[:6] not in text
    # Stored encrypted with its own purpose, never as plain text.
    blob = stored_blob(rig)
    assert PASSWORD.encode() not in blob
    assert rig.encryptor.decrypt(1, 2, blob, purpose=SECRET_PURPOSE).decode() == PASSWORD
    with pytest.raises(DecryptionError):
        rig.encryptor.decrypt(1, 2, blob)
    assert PASSWORD not in json.dumps(rig.env.sql("SELECT settings FROM source_configs"))


@db
def test_replace_secret_and_no_endpoint_returns_it(rig: Rig) -> None:
    rig.create(secret=None)
    assert rig.call("a", "GET", "/v1/sources").json()["sources"][0]["status"] == "needs_secret"
    responses = [
        rig.call("a", "PUT", "/v1/sources/konto_a/secret", {"secret": PASSWORD}),
        rig.call("a", "PUT", "/v1/sources/konto_a/secret", {"secret": OTHER_PASSWORD}),
        rig.call("a", "GET", "/v1/sources"),
        rig.call("a", "PATCH", "/v1/sources/konto_a", {"name": "Neu"}),
        rig.call("a", "POST", "/v1/sources/konto_a/test"),
    ]
    assert all(r.status_code == 200 for r in responses)
    for response in responses:
        assert PASSWORD not in response.text and OTHER_PASSWORD not in response.text
    assert rig.env.sql("SELECT count(*) FROM source_secrets") == [(1,)]
    blob = stored_blob(rig)
    assert rig.encryptor.decrypt(1, 2, blob, purpose=SECRET_PURPOSE).decode() == OTHER_PASSWORD
    assert rig.stand.calls[0][2] == OTHER_PASSWORD  # the test gets the stored secret


@db
def test_rejected_input_does_not_echo_the_secret(rig: Rig) -> None:
    rig.create(secret=None)
    bad = rig.call("a", "PUT", "/v1/sources/konto_a/secret", {"secret": PASSWORD + "\n\x00"})
    assert bad.status_code == 422 and PASSWORD not in bad.text
    bad = rig.call("a", "PUT", "/v1/sources/konto_a/secret", {"secret": PASSWORD, "x": 1})
    assert bad.status_code == 422 and PASSWORD not in bad.text
    bad = rig.create(key="konto_b", settings={**MAIL, "port": 143})
    assert bad.status_code == 422 and PASSWORD not in bad.text
    assert rig.env.sql("SELECT count(*) FROM source_secrets") == [(0,)]


@db
@pytest.mark.parametrize(
    "changes",
    [
        {"settings": {**MAIL, "host": "192.168.1.10"}},
        {"settings": {**MAIL, "host": "localhost"}},
        {"settings": {**MAIL, "port": 143}},
        {"settings": {**MAIL, "extra": 1}},
        {"unknown": 1},
        {"key": "Ungültig Leer"},
        {"kind": "ftp"},
        {"secret": "x" * 201},
        {"kind": "untis", "key": "untis", "settings": {**UNTIS, "server": "evil.example.com"}},
        {
            "kind": "rss",
            "key": "news",
            "secret": None,
            "settings": {"feeds": [{**FEED, "url": "http://a.example.com/x"}]},
        },
        {
            "kind": "rss",
            "key": "news",
            "secret": None,
            "settings": {"feeds": [{**FEED, "url": "https://10.0.0.1/x"}]},
        },
        {"kind": "rss", "key": "news", "settings": {"feeds": [FEED]}},  # rss takes no secret
        {"kind": "whoop", "key": "whoop", "secret": None, "settings": {"x": 1}},
    ],
)
def test_endpoint_rejects_bad_sources(rig: Rig, changes: dict[str, Any]) -> None:
    response = rig.create(**changes)
    assert response.status_code == 422, response.text
    assert rig.env.sql("SELECT count(*) FROM source_configs") == [(0,)]


@db
def test_duplicates_and_single_use_kinds(rig: Rig) -> None:
    assert rig.create().status_code == 201
    assert rig.create().status_code == 409  # same key
    assert rig.create(key="konto_b").status_code == 201  # several mail accounts are fine
    untis_a: dict[str, Any] = {"kind": "untis", "key": "untis", "settings": UNTIS}
    assert rig.create(**untis_a).status_code == 201
    assert rig.create(**{**untis_a, "key": "untis_zwei"}).status_code == 409  # one per user
    assert rig.env.sql("SELECT count(*) FROM source_configs") == [(3,)]


@db
def test_change_name_settings_and_switch_off(rig: Rig) -> None:
    rig.create()
    changed = rig.call(
        "a",
        "PATCH",
        "/v1/sources/konto_a",
        {"name": "Neuer Name", "settings": {**MAIL, "folders": ["INBOX", "Archiv"]}},
    )
    assert changed.status_code == 200 and changed.json()["name"] == "Neuer Name"
    assert changed.json()["settings"]["folders"] == ["INBOX", "Archiv"]
    assert (
        rig.call(
            "a", "PATCH", "/v1/sources/konto_a", {"settings": {**MAIL, "port": 25}}
        ).status_code
        == 422
    )
    assert (
        rig.call(
            "a", "PATCH", "/v1/sources/konto_a", {"settings": {"host": "10.0.0.1"}}
        ).status_code
        == 422
    )
    assert rig.call("a", "PATCH", "/v1/sources/konto_a", {}).status_code == 422
    assert rig.call("a", "PATCH", "/v1/sources/gibtsnicht", {"name": "x"}).status_code == 404
    off = rig.call("a", "PATCH", "/v1/sources/konto_a", {"active": False})
    assert off.json()["status"] == "inactive"
    # The secret survives a change of the settings.
    assert rig.env.sql("SELECT count(*) FROM source_secrets") == [(1,)]


@db
def test_users_are_separated(rig: Rig) -> None:
    assert rig.create("a").status_code == 201
    assert rig.call("b", "GET", "/v1/sources").json() == {"sources": []}
    for method, path, payload in (
        ("PATCH", "/v1/sources/konto_a", {"name": "Fremd"}),
        ("PUT", "/v1/sources/konto_a/secret", {"secret": OTHER_PASSWORD}),
        ("DELETE", "/v1/sources/konto_a", None),
        ("POST", "/v1/sources/konto_a/test", None),
    ):
        assert rig.call("b", method, path, payload).status_code == 404, path
    # Unchanged for A, and no foreign call reached the checker.
    item = rig.call("a", "GET", "/v1/sources").json()["sources"][0]
    assert item["name"] == "Konto A" and item["has_secret"] is True
    assert rig.stand.calls == []
    blob = stored_blob(rig)
    assert rig.encryptor.decrypt(1, 2, blob, purpose=SECRET_PURPOSE).decode() == PASSWORD
    # The same key can exist for both users, each with its own data.
    assert rig.create("b", secret=OTHER_PASSWORD).status_code == 201
    assert rig.env.sql("SELECT user_id, count(*) FROM source_configs GROUP BY 1 ORDER BY 1") == [
        (1, 1),
        (2, 1),
    ]
    assert len(rig.call("a", "GET", "/v1/sources").json()["sources"]) == 1


@db
def test_connection_test_uses_stored_values_and_is_rate_limited(rig: Rig) -> None:
    rig.create()
    rig.create("b", secret=OTHER_PASSWORD)
    rig.stand.result = CheckResult(False, "Anmeldung abgelehnt: Benutzer oder Passwort prüfen.")
    first = rig.call("a", "POST", "/v1/sources/konto_a/test")
    assert first.status_code == 200
    assert first.json() == {
        "ok": False,
        "message": "Anmeldung abgelehnt: Benutzer oder Passwort prüfen.",
    }
    stored = {
        **MAIL,
        "port": 993,
        "sort_folder": "VANTA/Aussortiert",
        "sort_enabled": False,
        "sort_trial_days": 7,
        "sort_daily_limit": 50,
    }
    assert rig.stand.calls[0] == ("mail_imap", stored, PASSWORD)
    for _ in range(sources_api.TEST_LIMIT - 1):
        assert rig.call("a", "POST", "/v1/sources/konto_a/test").status_code == 200
    assert rig.call("a", "POST", "/v1/sources/konto_a/test").status_code == 429
    # The limit is per user.
    assert rig.call("b", "POST", "/v1/sources/konto_a/test").status_code == 200
    assert rig.stand.calls[-1][2] == OTHER_PASSWORD


@db
def test_delete_keeps_data_unless_asked(rig: Rig) -> None:
    rig.create()
    rig.create("b", secret=OTHER_PASSWORD)
    rig.run(_add_mail(rig, user_id=1, account="konto_a"))
    rig.run(_add_mail(rig, user_id=2, account="konto_a"))
    assert rig.env.sql("SELECT count(*) FROM mail_messages") == [(2,)]
    # Default: the data stays, the source and its secret go.
    assert rig.call("a", "DELETE", "/v1/sources/konto_a").status_code == 200
    assert rig.env.sql("SELECT count(*) FROM source_configs WHERE user_id = 1") == [(0,)]
    assert rig.env.sql("SELECT count(*) FROM source_secrets WHERE user_id = 1") == [(0,)]
    assert rig.env.sql("SELECT count(*) FROM mail_messages WHERE user_id = 1") == [(1,)]
    assert rig.call("a", "DELETE", "/v1/sources/konto_a").status_code == 404
    # On request the data goes too, for this user only.
    assert rig.call("b", "DELETE", "/v1/sources/konto_a?delete_data=true").status_code == 200
    assert rig.env.sql("SELECT count(*) FROM mail_messages WHERE user_id = 2") == [(0,)]
    assert rig.env.sql("SELECT count(*) FROM raw_items WHERE user_id = 2") == [(0,)]
    assert rig.env.sql("SELECT count(*) FROM mail_messages WHERE user_id = 1") == [(1,)]
    assert rig.env.sql("SELECT count(*) FROM raw_items WHERE user_id = 1") == [(1,)]
    assert rig.call("a", "DELETE", "/v1/sources/konto_a?delete_data=maybe").status_code == 422


async def _add_mail_async(rig: Rig, *, user_id: int, account: str) -> None:
    async with rig.factory() as session:
        source_id = await ensure_source(session, user_id=user_id, source_key="mail")
        stored = await ingest_raw_item(
            session,
            user_id=user_id,
            source_id=source_id,
            content_type="application/vnd.vanta.mail+json",
            payload=b"{}",
            sensitivity=2,
            job_type="mail.message",
            content_hash=os.urandom(32),
        )
        session.add(
            MailMessage(
                user_id=user_id,
                id=uuid.uuid4(),
                message_key=os.urandom(32),
                account_key=account,
                folder="INBOX",
                uid_validity=1,
                uid=1,
                raw_item_id=stored.raw_item_id,
            )
        )
        await session.commit()


def _add_mail(rig: Rig, *, user_id: int, account: str) -> Any:
    return _add_mail_async(rig, user_id=user_id, account=account)


@db
def test_switching_off_or_deleting_stops_the_monitoring(rig: Rig) -> None:
    rig.create()

    async def report() -> None:
        async with rig.factory() as session:
            await ensure_source(session, user_id=1, source_key="mail")
            await ensure_source(session, user_id=1, source_key="mail.konto_a", spec=(300, 2))
            await ensure_source(session, user_id=1, source_key="healthkit")
            await session.commit()

    rig.run(report())
    rig.call("a", "PATCH", "/v1/sources/konto_a", {"active": True})
    assert monitored(rig) == {"healthkit": True, "mail": True, "mail.konto_a": True}
    rig.call("a", "PATCH", "/v1/sources/konto_a", {"active": False})
    assert monitored(rig) == {"healthkit": True, "mail": False, "mail.konto_a": False}
    rig.call("a", "PATCH", "/v1/sources/konto_a", {"active": True})
    assert monitored(rig)["mail.konto_a"] is True
    rig.call("a", "DELETE", "/v1/sources/konto_a")
    assert monitored(rig) == {"healthkit": True, "mail": False}


@db
def test_every_change_is_audited_without_content(rig: Rig) -> None:
    rig.create()
    rig.call("a", "PATCH", "/v1/sources/konto_a", {"name": "Geheimer Name 123"})
    rig.call("a", "PUT", "/v1/sources/konto_a/secret", {"secret": OTHER_PASSWORD})
    rig.call("a", "POST", "/v1/sources/konto_a/test")
    rig.call("b", "GET", "/v1/sources")
    rig.call("a", "DELETE", "/v1/sources/konto_a")
    rows = rig.env.sql(
        "SELECT user_id, device_id, action, kind, source_key FROM source_audit ORDER BY id"
    )
    assert rows == [
        (1, rig.device_a, "create", "mail_imap", "konto_a"),
        (1, rig.device_a, "update", "mail_imap", "konto_a"),
        (1, rig.device_a, "set_secret", "mail_imap", "konto_a"),
        (1, rig.device_a, "test", "mail_imap", "konto_a"),
        (1, rig.device_a, "delete", "mail_imap", "konto_a"),
    ]
    dump = json.dumps(rig.env.sql("SELECT * FROM source_audit"), default=str)
    assert PASSWORD not in dump and OTHER_PASSWORD not in dump and "Geheimer Name" not in dump
    assert rig.env.sql("SELECT count(*) FROM source_audit WHERE occurred_at IS NULL") == [(0,)]


@db
def test_list_shows_status_last_run_and_error_without_secrets(rig: Rig) -> None:
    rig.create()

    async def fail() -> None:
        from server.monitoring.reporting import report_failure, report_success

        async with rig.factory() as session:
            await ensure_source(session, user_id=1, source_key="mail.konto_a", spec=(300, 2))
            await report_failure(
                session, user_id=1, source_key="mail.konto_a", error="Anmeldung fehlgeschlagen"
            )
            await session.commit()
        async with rig.factory() as session:
            await report_success(session, user_id=1, source_key="mail.konto_a")
            await report_failure(
                session, user_id=1, source_key="mail.konto_a", error="Verbindung fehlgeschlagen"
            )
            await session.commit()

    rig.run(fail())
    item = rig.call("a", "GET", "/v1/sources").json()["sources"][0]
    assert item["status"] == "error" and item["last_error"] == "Verbindung fehlgeschlagen"
    assert item["last_success_at"] is not None


# --- WHOOP login over the app ------------------------------------------------------------


def _state_of(url: str) -> str:
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(url).query)["state"][0]


@db
def test_whoop_start_gives_a_url_with_a_signed_state(rig: Rig) -> None:
    response = rig.call("a", "POST", "/v1/sources/oauth/whoop/start")
    assert response.status_code == 200
    url = response.json()["url"]
    assert url.startswith("https://api.prod.whoop.com/oauth/oauth2/auth?")
    assert "client_id=test-client-id" in url and "test-client-secret" not in url
    assert "redirect_uri=https%3A%2F%2Fvanta.example.com%2Fwhoop%2Fcallback" in url
    state = _state_of(url)
    assert state.startswith("1.") and len(state) < 400
    assert rig.env.sql("SELECT user_id, used_at FROM oauth_states") == [(1, None)]
    other = _state_of(rig.call("b", "POST", "/v1/sources/oauth/whoop/start").json()["url"])
    assert other.startswith("2.") and other != state


@db
def test_whoop_start_without_configuration_is_unavailable(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHOOP_CLIENT_ID", "")
    get_settings.cache_clear()
    assert rig.call("a", "POST", "/v1/sources/oauth/whoop/start").status_code == 503
    assert rig.env.sql("SELECT count(*) FROM oauth_states") == [(0,)]


def _callback(rig: Rig, query: str) -> Any:
    return rig.env.client.get(f"/whoop/callback{query}")


@db
def test_whoop_callback_connects_the_right_user_once(rig: Rig) -> None:
    state = _state_of(rig.call("a", "POST", "/v1/sources/oauth/whoop/start").json()["url"])
    page = _callback(rig, f"?code=testcode123&state={state}")
    assert page.status_code == 200 and "Verbunden" in page.text
    assert "testcode123" not in page.text and state not in page.text
    assert rig.exchanged == [(1, "testcode123")]
    assert rig.env.sql("SELECT user_id, kind, source_key FROM source_configs") == [
        (1, "whoop", "whoop")
    ]
    assert rig.env.sql("SELECT action, device_id FROM source_audit ORDER BY id")[-1] == (
        "oauth_connected",
        None,
    )
    # A second use of the same state is refused and exchanges nothing.
    again = _callback(rig, f"?code=testcode456&state={state}")
    assert again.status_code == 400 and "Verbunden" not in again.text
    assert rig.exchanged == [(1, "testcode123")]
    assert rig.call("a", "GET", "/v1/sources").json()["sources"][0]["status"] == "not_connected"


@db
def test_whoop_state_is_bound_to_the_user(rig: Rig) -> None:
    state = _state_of(rig.call("a", "POST", "/v1/sources/oauth/whoop/start").json()["url"])
    forged = "2." + state.split(".", 1)[1]  # claims to be user B
    assert _callback(rig, f"?code=testcode123&state={forged}").status_code == 400
    assert rig.exchanged == []
    # The real one still works afterwards (the forgery did not use it up).
    assert _callback(rig, f"?code=testcode123&state={state}").status_code == 200
    assert rig.exchanged == [(1, "testcode123")]


@db
def test_whoop_callback_refuses_everything_else(rig: Rig) -> None:
    state = _state_of(rig.call("a", "POST", "/v1/sources/oauth/whoop/start").json()["url"])
    for query in (
        "",
        "?code=testcode123",
        f"?state={state}",
        f"?code=testcode123&state={state}&extra=1",  # only code and state
        f"?code=testcode123&state={state}&code=other",
        f"?error=access_denied&state={state}",
        f"?code=testcode123&state={state}x",
        "?code=testcode123&state=1.abc",
        "?code=testcode123&state=garbage",
        f"?code=%3Cscript%3E&state={state}",
        f"?code={'a' * 2001}&state={state}",
    ):
        response = _callback(rig, query)
        assert response.status_code == 400, query
        assert "script" not in response.text
    assert rig.exchanged == []
    assert rig.env.client.post("/whoop/callback?code=a&state=b").status_code == 405
    assert rig.env.client.put("/whoop/callback").status_code == 405
    assert rig.env.client.delete("/whoop/callback").status_code == 405
    # None of these used up the real state.
    assert _callback(rig, f"?code=testcode123&state={state}").status_code == 200


@db
def test_whoop_state_expires(rig: Rig) -> None:
    async def make() -> tuple[str, str]:
        async with rig.factory() as session:
            old = await oauth_state.create_state(
                session,
                rig.encryptor,
                user_id=1,
                now=datetime.now(UTC) - timedelta(minutes=11),
            )
            fresh = await oauth_state.create_state(session, rig.encryptor, user_id=1)
            await session.commit()
        return old, fresh

    old, fresh = rig.run(make())
    assert _callback(rig, f"?code=testcode123&state={old}").status_code == 400
    assert rig.exchanged == []
    assert _callback(rig, f"?code=testcode123&state={fresh}").status_code == 200


@db
def test_whoop_state_is_used_up_even_if_the_exchange_fails(rig: Rig) -> None:
    state = _state_of(rig.call("a", "POST", "/v1/sources/oauth/whoop/start").json()["url"])
    rig.exchange_fails = True
    failed = _callback(rig, f"?code=testcode123&state={state}")
    assert failed.status_code == 400 and "exchange" not in failed.text
    rig.exchange_fails = False
    assert _callback(rig, f"?code=testcode123&state={state}").status_code == 400
    assert rig.env.sql("SELECT count(*) FROM source_configs") == [(0,)]


@db
def test_state_cannot_be_forged_or_taken_from_another_purpose(rig: Rig) -> None:
    async def go() -> list[int | None]:
        async with rig.factory() as session:
            # A blob with the right shape but another purpose is not a state.
            blob = rig.encryptor.encrypt(
                1, 2, json.dumps({"n": "x", "e": 9999999999}).encode(), purpose="source-secret"
            )
            fake = "1." + base64.urlsafe_b64encode(blob).decode().rstrip("=")
            return [
                await oauth_state.consume_state(session, rig.encryptor, fake),
                await oauth_state.consume_state(session, rig.encryptor, "1." + "A" * 60),
                await oauth_state.consume_state(session, rig.encryptor, "x" * 80),
            ]

    assert rig.run(go()) == [None, None, None]


# --- Connectors for several users --------------------------------------------------------


async def _seed_two_users(rig: Rig) -> None:
    async with rig.factory() as session:
        for user_id, password in ((1, PASSWORD), (2, OTHER_PASSWORD)):
            row = await create_source(
                session,
                user_id=user_id,
                kind="mail_imap",
                source_key="konto_a",
                display_name=f"Konto von {user_id}",
                settings={**MAIL, "user": f"nutzer-{user_id}"},
            )
            await set_secret(
                session, rig.encryptor, user_id=user_id, source_id=row.id, secret=password
            )
        off = await create_source(
            session,
            user_id=1,
            kind="mail_imap",
            source_key="aus",
            display_name="Aus",
            settings=MAIL,
            active=False,
        )
        assert off.active is False
        await create_source(
            session,
            user_id=2,
            kind="untis",
            source_key="untis",
            display_name="Untis",
            settings=UNTIS,
        )
        await create_source(
            session,
            user_id=2,
            kind="rss",
            source_key="news",
            display_name="News",
            settings={"feeds": [FEED, {**FEED, "key": "aus", "enabled": False}]},
        )
        await session.commit()


@db
def test_connectors_read_each_users_own_sources(rig: Rig) -> None:
    async def go() -> dict[str, Any]:
        await _seed_two_users(rig)
        async with rig.factory() as session:
            return {
                "mail_users": await active_user_ids(session, kind="mail_imap"),
                "untis_users": await active_user_ids(session, kind="untis"),
                "rss_users": await active_user_ids(session, kind="rss"),
                "whoop_users": await active_user_ids(session, kind="whoop"),
                "a": await mail_accounts(session, rig.encryptor, user_id=1),
                "b": await mail_accounts(session, rig.encryptor, user_id=2),
                "untis_a": await untis_source(session, rig.encryptor, user_id=1),
                "untis_b": await untis_source(session, rig.encryptor, user_id=2),
                "feeds_a": await news_feeds(session, user_id=1),
                "feeds_b": await news_feeds(session, user_id=2),
            }

    result = rig.run(go())
    assert result["mail_users"] == [1, 2] and result["untis_users"] == [2]
    assert result["rss_users"] == [2] and result["whoop_users"] == []
    (account_a,), (account_b,) = result["a"], result["b"]  # the inactive one is left out
    assert (account_a.user, mail.read_password(account_a)) == ("nutzer-1", PASSWORD)
    assert (account_b.user, mail.read_password(account_b)) == ("nutzer-2", OTHER_PASSWORD)
    assert result["untis_a"] is None
    assert result["untis_b"] == (UNTIS, None)  # no password set yet: reported by the run
    assert result["feeds_a"] == []
    assert [feed.key for feed in result["feeds_b"]] == ["test_feed"]


@db
def test_mail_runs_separately_for_two_users_and_one_failure_does_not_stop_the_other(
    rig: Rig,
) -> None:
    servers = {"nutzer-1": FakeServer(PASSWORD), "nutzer-2": FakeServer(OTHER_PASSWORD)}
    servers["nutzer-1"].inbox().add(make_mail(1))
    servers["nutzer-2"].inbox().add(make_mail(2))
    servers["nutzer-2"].inbox().add(make_mail(3))
    servers["nutzer-1"].refuse_login = True  # user 1's account fails
    settings = _settings()

    async def go() -> dict[int, mail.SyncResult]:
        await _seed_two_users(rig)
        async with rig.factory() as session:
            user_ids = await active_user_ids(session, kind="mail_imap")

        async def one(user_id: int) -> mail.SyncResult:
            async with rig.factory() as session:
                accounts = await mail_accounts(session, rig.encryptor, user_id=user_id)
            result = await mail.sync(
                rig.factory,
                rig.encryptor,
                settings,
                accounts,
                user_id=user_id,
                now=NOW,
                connector=lambda acc: FakeImap(servers[acc.user]),
            )
            await process_pending(rig.factory, rig.encryptor, user_id=user_id)
            return result

        import logging

        return await for_each_user(user_ids, one, logging.getLogger("test"), "Mail")

    results = rig.run(go())
    assert not results[1].accounts[0].ok and results[2].accounts[0].ok
    assert rig.env.sql("SELECT user_id, count(*) FROM mail_messages GROUP BY 1 ORDER BY 1") == [
        (2, 2)
    ]
    sql = (
        "SELECT user_id, last_error IS NULL FROM data_sources "
        "WHERE source_key = 'mail.konto_a' ORDER BY 1"
    )
    assert rig.env.sql(sql) == [(1, False), (2, True)]
    assert all(OTHER_PASSWORD not in str(r) and PASSWORD not in str(r) for r in results.values())


@db
def test_untis_runs_for_a_user_with_own_password(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        methods.append(body["method"])
        if body["method"] == "authenticate":
            assert body["params"]["password"] == PASSWORD
            assert body["params"]["user"] == "test-schueler"
            return httpx.Response(
                200, json={"result": {"sessionId": "s", "personId": 1, "personType": 5}}
            )
        if body["method"] == "getTimetable":
            return httpx.Response(200, json={"result": []})
        return httpx.Response(200, json={"result": {}})

    async def go() -> list[untis.SyncResult]:
        async with rig.factory() as session:
            for user_id in (1, 2):
                row = await create_source(
                    session,
                    user_id=user_id,
                    kind="untis",
                    source_key="untis",
                    display_name="Untis",
                    settings=UNTIS,
                )
                if user_id == 1:
                    await set_secret(
                        session, rig.encryptor, user_id=1, source_id=row.id, secret=PASSWORD
                    )
            await session.commit()
        results = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            for user_id in (1, 2):
                async with rig.factory() as session:
                    found = await untis_source(session, rig.encryptor, user_id=user_id)
                assert found is not None
                results.append(
                    await untis.sync(
                        rig.factory,
                        rig.encryptor,
                        _settings(),
                        http,
                        user_id=user_id,
                        source=found[0],
                        password=found[1],
                    )
                )
        return results

    first, second = rig.run(go())
    assert first.ok and not second.ok and "Passwort" in str(second.error)
    assert methods == ["authenticate", "getTimetable", "logout"]
    sql = (
        "SELECT user_id, last_error IS NULL FROM data_sources WHERE source_key = 'untis' ORDER BY 1"
    )
    assert rig.env.sql(sql) == [(1, True), (2, False)]


def test_for_each_user_isolates_failures() -> None:
    import logging

    seen: list[int] = []

    async def action(user_id: int) -> int:
        if user_id == 2:
            raise RuntimeError("boom")
        seen.append(user_id)
        return user_id * 10

    results = asyncio.run(for_each_user([1, 2, 3], action, logging.getLogger("test"), "Test"))
    assert results == {1: 10, 3: 30} and seen == [1, 3]


@db
def test_users_without_sources_are_not_treated(rig: Rig) -> None:
    async def go() -> list[int]:
        async with rig.factory() as session:
            return await active_user_ids(session)

    assert rig.run(go()) == []
    rig.create("b", secret=OTHER_PASSWORD)
    assert rig.run(go()) == [2]
    rig.call("b", "PATCH", "/v1/sources/konto_a", {"active": False})
    assert rig.run(go()) == []


# --- Import ------------------------------------------------------------------------------


def _legacy_files(tmp_path: Path) -> LegacySettings:
    (tmp_path / "pw_a").write_text(PASSWORD + "\n", encoding="utf-8")
    (tmp_path / "pw_untis").write_text(OTHER_PASSWORD + "\n", encoding="utf-8")
    (tmp_path / "mail.json").write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "key": "konto_a",
                        "name": "Konto A",
                        "host": "mail.example.com",
                        "user": "test-nutzer",
                        "password_file": str(tmp_path / "pw_a"),
                    },
                    {
                        "key": "konto_lokal",
                        "name": "Lokal",
                        "host": "192.168.1.5",
                        "user": "x",
                        "password_file": str(tmp_path / "pw_a"),
                    },
                    {
                        "key": "konto_ohne",
                        "name": "Ohne Datei",
                        "host": "mail.example.com",
                        "user": "y",
                        "password_file": str(tmp_path / "fehlt"),
                        "enabled": False,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "news.json").write_text(
        json.dumps({"feeds": [{"key": "test_feed", "name": "Testfeed", "url": FEED["url"]}]}),
        encoding="utf-8",
    )
    return LegacySettings(
        _env_file=None,
        vanta_mail_config_path=tmp_path / "mail.json",
        vanta_news_config_path=tmp_path / "news.json",
        untis_server="test.webuntis.com",
        untis_school="test-schule",
        untis_user="test-schueler",
        untis_password_file=tmp_path / "pw_untis",
    )


@db
def test_import_takes_over_the_files_once_and_is_idempotent(rig: Rig, tmp_path: Path) -> None:
    legacy = _legacy_files(tmp_path)
    lines: list[str] = []

    def run() -> None:
        rig.run(import_legacy(rig.factory, rig.encryptor, legacy, user_id=1, out=lines.append))

    run()
    sql = "SELECT kind, source_key, active FROM source_configs ORDER BY kind, source_key"
    expected = [
        ("mail_imap", "konto_a", True),
        ("mail_imap", "konto_ohne", False),
        ("rss", "news", True),
        ("untis", "untis", True),
    ]
    assert rig.env.sql(sql) == expected  # the private host was not taken over
    assert any("konto_lokal" in line and "ungültig" in line for line in lines)
    assert rig.env.sql("SELECT count(*) FROM source_secrets") == [(2,)]
    secrets_before = rig.env.sql("SELECT source_id, secret_blob FROM source_secrets ORDER BY 1")

    async def passwords() -> dict[str, str | None]:
        async with rig.factory() as session:
            accounts = await mail_accounts(session, rig.encryptor, user_id=1)
            found = await untis_source(session, rig.encryptor, user_id=1)
        assert found is not None
        return {"mail": mail.read_password(accounts[0]), "untis": found[1]}

    assert rig.run(passwords()) == {"mail": PASSWORD, "untis": OTHER_PASSWORD}
    # Second run: nothing changes, nothing is duplicated, secrets are not rewritten.
    lines.clear()
    run()
    assert rig.env.sql(sql) == expected
    assert (
        rig.env.sql("SELECT source_id, secret_blob FROM source_secrets ORDER BY 1")
        == secrets_before
    )
    assert any("bereits vorhanden" in line for line in lines)
    assert all(PASSWORD not in line and OTHER_PASSWORD not in line for line in lines)
    assert rig.env.sql("SELECT action, device_id FROM source_audit")[0] == ("import", None)


@db
def test_import_for_an_unknown_user_stops(rig: Rig, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        rig.run(
            import_legacy(
                rig.factory, rig.encryptor, _legacy_files(tmp_path), user_id=99, out=lambda _: None
            )
        )
    assert rig.env.sql("SELECT count(*) FROM source_configs") == [(0,)]


@db
def test_source_store_refuses_a_bad_shape_whatever_the_caller(rig: Rig) -> None:
    async def go() -> None:
        async with rig.factory() as session:
            with pytest.raises(ValueError):
                await create_source(
                    session,
                    user_id=1,
                    kind="mail_imap",
                    source_key="x",
                    display_name="x",
                    settings={**MAIL, "host": "10.0.0.1"},
                )
            await create_source(
                session, user_id=1, kind="whoop", source_key="whoop", display_name="W", settings={}
            )
            with pytest.raises(SourceExistsError):
                await create_source(
                    session,
                    user_id=1,
                    kind="whoop",
                    source_key="whoop2",
                    display_name="W",
                    settings={},
                )

    rig.run(go())


@db
def test_raw_items_of_other_users_survive_a_purge(rig: Rig) -> None:
    rig.create()
    rig.run(_add_mail(rig, user_id=1, account="konto_a"))
    rig.run(_add_mail(rig, user_id=2, account="konto_a"))
    rig.call("a", "DELETE", "/v1/sources/konto_a?delete_data=true")

    async def count() -> list[int]:
        async with rig.factory() as session:
            return [row.user_id for row in (await session.scalars(select(RawItem))).all()]

    assert rig.run(count()) == [2]
