"""Tests for the followed topics (server/processing/topics.py, server/api/topics.py).

All content is artificial. The model is replaced by a fake runner. Database tests need
``VANTA_TEST_DATABASE_URL`` (see test_uploads.py) and DROP the public schema: use an empty
throwaway database only.
"""

import asyncio
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.api.topics import CreateRequest, UpdateRequest
from server.api.uploads import get_upload_encryptor
from server.processing import topics
from server.processing.llm import CliRequest, CliResult
from server.processing.topics import UpdateBody, VerdictBatch
from server.tests.test_classify import Rig
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)


# --- Pure parts ------------------------------------------------------------------------------


def test_terms_come_from_name_and_keywords_without_filler_words() -> None:
    terms = topics.topic_terms("raub juwelier", ["Juwelier Beispiel", "die Polizei"])
    assert terms == ["raub", "juwelier", "beispiel", "polizei"]


def test_required_matches_grow_with_the_number_of_words() -> None:
    assert topics.required_matches(1) == 1
    assert topics.required_matches(2) == 2
    assert topics.required_matches(4) == 2
    assert topics.required_matches(10) == 4
    assert topics.required_matches(0) == 1


def test_one_shared_word_does_not_match() -> None:
    terms = topics.topic_terms("raub juwelier", ["beispielstadt"])
    assert topics.matches(terms, "Urteil im Raub auf den Juwelier")
    assert not topics.matches(terms, "Raub eines Fahrrads")
    assert not topics.matches(terms, "Wetter in Beispielstadt")
    assert not topics.matches([], "irgendwas")


def test_words_match_by_their_start_but_short_words_exactly() -> None:
    assert topics.matches(["klimapolitik", "gipfel"], "Der Klimapolitik-Gipfel beginnt")
    assert topics.matches(["klima", "gipfel"], "Klimagipfel und Klimawandel Gipfel")
    assert not topics.matches(["eu", "gipfel"], "Europa Gipfel")


def test_keywords_are_normalized_unique_and_limited() -> None:
    cleaned = topics.clean_keywords(["  Raub  ", "raub", "", "Juwelier " + "x" * 100])
    assert cleaned[0] == "raub" and len(cleaned) == 2
    assert len(cleaned[1]) <= topics.MAX_KEYWORD_LENGTH
    assert len(topics.clean_keywords([f"wort{i}" for i in range(50)])) == topics.MAX_KEYWORDS


def test_review_names_the_earlier_report() -> None:
    update = UpdateBody(
        text="Das Urteil ist gefallen.",
        previous="Raub bei einem Juwelier.",
        previous_day=date(2030, 11, 3),
    )
    assert topics.review_text(update) == (
        "Am 03.11. berichtet: Raub bei einem Juwelier. Jetzt: Das Urteil ist gefallen."
    )
    undated = UpdateBody(text="Neu.", previous="Alt.")
    assert topics.review_text(undated) == "Bisher: Alt. Jetzt: Neu."
    assert topics.review_text(UpdateBody(text="Nur neu.")) == "Nur neu."


def test_expiry_counts_from_the_last_news() -> None:
    assert not topics.is_expired(NOW - timedelta(days=89), 90, NOW)
    assert topics.is_expired(NOW - timedelta(days=90), 90, NOW)


def test_web_search_url_is_public_https_and_encodes_the_words() -> None:
    url = topics.web_url("raub juwelier", ["raub juwelier", "köln", "polizei", "urteil", "extra"])
    assert url.startswith("https://news.google.com/rss/search?q=")
    assert "%20" in url and " " not in url and "extra" not in url


def test_web_search_is_off_by_default() -> None:
    from server.config import Settings

    assert (
        Settings(postgres_password="unused-test-value", _env_file=None).vanta_topics_web_search
        is False
    )


def test_model_answer_schema_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        VerdictBatch.model_validate({"results": [], "summary": "", "extra": 1})
    with pytest.raises(ValidationError):
        VerdictBatch.model_validate({"results": [{"id": "a", "new_event": True, "x": 1}]})


def test_request_schemas_reject_unknown_and_out_of_range_values() -> None:
    for bad in (
        {"name": ""},
        {"name": "x" * 81},
        {"name": "a", "extra": 1},
        {"name": "a", "expire_days": 6},
        {"name": "a", "expire_days": 366},
        {"name": "a", "keywords": ["k"] * 13},
        {"name": "a", "keywords": [""]},
        {"name": "a", "article_id": "kein-uuid"},
    ):
        with pytest.raises(ValidationError):
            CreateRequest.model_validate(bad)
    assert CreateRequest.model_validate({"name": "a"}).expire_days == 90
    for bad in ({"state": "suggested"}, {"state": "expired"}, {"state": "ended", "x": 1}, {}):
        with pytest.raises(ValidationError):
            UpdateRequest.model_validate(bad)


# --- With database --------------------------------------------------------------------------------


def _verdict_runner(*, new_for: int = 1) -> Any:
    """Fake model: the first ``new_for`` articles of the request report news, the rest repeat."""

    class Model:
        def __init__(self) -> None:
            self.requests: list[CliRequest] = []

        async def __call__(self, request: CliRequest) -> CliResult:
            self.requests.append(request)
            ids = re.findall(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", request.stdin
            )
            answer = {
                "results": [
                    {
                        "id": article_id,
                        "new_event": index < new_for,
                        "text": "Das Urteil ist gefallen." if index < new_for else "",
                    }
                    for index, article_id in enumerate(ids)
                ],
                "summary": "Raub bei einem Juwelier, nun mit Urteil.",
            }
            body = {"type": "result", "is_error": False, "result": json.dumps(answer)}
            return CliResult(returncode=0, stdout=json.dumps(body), stderr="")

    return Model()


class Topics:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.now = datetime.now(UTC).replace(microsecond=0)

    def create(self, name: str = "raub juwelier", **kw: Any) -> uuid.UUID:
        async def go() -> uuid.UUID:
            async with self.rig.factory() as session:
                topic_id, _ = await topics.create_topic(
                    session,
                    self.rig.encryptor,
                    user_id=1,
                    name=name,
                    now=kw.pop("now", self.now - timedelta(minutes=5)),
                    origin=kw.pop("origin", "manual"),
                    **kw,
                )
                await session.commit()
                return topic_id

        return asyncio.run(go())

    def run(self, model: Any = None) -> topics.RunResult:
        return asyncio.run(
            topics.run_once(
                self.rig.factory,
                self.rig.encryptor,
                self.rig.settings,
                user_id=1,
                runner=model or _verdict_runner(),
                now=lambda: self.now,
            )
        )

    def states(self) -> list[str]:
        async def go() -> list[str]:
            from sqlalchemy import select

            from server.db.models import TopicUpdate

            async with self.rig.factory() as session:
                rows = await session.scalars(select(TopicUpdate.state).order_by(TopicUpdate.state))
                return list(rows)

        return asyncio.run(go())

    def follow_ups(self) -> list[topics.FollowUp]:
        async def go() -> list[topics.FollowUp]:
            async with self.rig.factory() as session:
                return await topics.load_follow_ups(
                    session,
                    self.rig.encryptor,
                    user_id=1,
                    since=self.now - timedelta(days=1),
                    include_muted=True,
                )

        return asyncio.run(go())


@pytest.fixture
def follow(env: Env, tmp_path: Path) -> Topics:  # noqa: F811
    made = Rig(env, tmp_path)
    env.client.app.dependency_overrides[get_upload_encryptor] = lambda: made.encryptor  # type: ignore[attr-defined]
    return Topics(made)


@db
def test_new_event_becomes_an_update_with_a_review_and_repetition_does_not(follow: Topics) -> None:
    seed = follow.rig.add_article("Raub bei Juwelier in Beispielstadt")
    follow.create(article_id=uuid.UUID(seed), keywords=["beispielstadt"])
    follow.rig.add_article("Urteil im Raub auf den Juwelier in Beispielstadt")
    follow.rig.add_article("Raub Juwelier Beispielstadt: Rückblick")
    follow.rig.add_article("Wetter in Beispielstadt")

    result = follow.run()
    assert (result.candidates, result.judged, result.updates) == (2, 2, 1)
    assert follow.states() == ["repeat", "update"]
    (found,) = follow.follow_ups()
    assert found.topic == "raub juwelier"
    assert found.review.startswith("Am ") and "Raub bei Juwelier" in found.review
    assert found.review.endswith("Jetzt: Das Urteil ist gefallen.")


@db
def test_a_second_run_changes_nothing_and_asks_the_model_no_more(follow: Topics) -> None:
    follow.create(name="raub juwelier", keywords=["beispielstadt"])
    follow.rig.add_article("Raub Juwelier Beispielstadt")
    follow.rig.add_article("Urteil Raub Juwelier Beispielstadt")
    model = _verdict_runner()
    first = follow.run(model)
    second = follow.run(model)
    assert first.judged >= 1 and (second.candidates, second.judged, second.updates) == (0, 0, 0)
    assert len(model.requests) == 1


@db
def test_without_the_model_candidates_wait(follow: Topics) -> None:
    def broken() -> CliResult:
        body = {"type": "result", "is_error": True, "result": "authentication_error"}
        return CliResult(returncode=1, stdout=json.dumps(body), stderr="")

    class Down:
        async def __call__(self, request: CliRequest) -> CliResult:
            return broken()

    seed = follow.rig.add_article("Raub Juwelier Beispielstadt")
    follow.create(article_id=uuid.UUID(seed), keywords=["beispielstadt"])
    follow.rig.add_article("Urteil Raub Juwelier Beispielstadt")
    down = follow.run(Down())
    # Nothing is lost: the match stays a candidate until the model can judge it.
    assert down.candidates == 1 and down.updates == 0 and follow.states() == ["candidate"]


@db
def test_topic_expires_without_news_and_news_restarts_the_clock(follow: Topics) -> None:
    topic_id = follow.create(now=follow.now - timedelta(days=100))
    result = follow.run()
    assert result.expired == 1

    async def state() -> str:
        async with follow.rig.factory() as session:
            view = await topics.get_topic(
                session, follow.rig.encryptor, user_id=1, topic_id=topic_id
            )
            assert view is not None
            return view.row.state

    assert asyncio.run(state()) == "expired"


@db
def test_reading_deeply_makes_a_suggestion_only_the_user_can_confirm(follow: Topics) -> None:
    from server.tests.test_classify import Model, _answer_for

    article = follow.rig.add_article("Raub Juwelier Beispielstadt")
    follow.rig.full(Model(lambda items: _answer_for(items, topics=["raub juwelier"])), follow.now)
    device = follow.rig.env.register()
    entry = {
        "id": str(uuid.uuid4()),
        "article_id": article,
        "event": "saved",
        "event_date": (follow.now - timedelta(hours=2)).isoformat(),
    }
    assert post(follow.rig.env, device, "/v1/news/events", {"entries": [entry]}).status_code == 200

    result = follow.run()
    assert result.suggested == 1
    assert follow.run().suggested == 0  # not proposed twice
    listed = _call(follow, device, "GET", "/v1/topics").json()["topics"]
    assert [(t["state"], t["origin"]) for t in listed] == [("suggested", "auto")]
    # A suggestion is not searched before it is confirmed.
    follow.rig.add_article("Urteil Raub Juwelier Beispielstadt")
    assert follow.run().candidates == 0
    topic_id = listed[0]["id"]
    assert (
        _call(follow, device, "PATCH", f"/v1/topics/{topic_id}", {"state": "active"}).status_code
        == 200
    )
    follow.rig.add_article("Neuer Prozess Raub Juwelier Beispielstadt")
    # Articles that came while the suggestion waited count as well.
    assert follow.run().candidates == 2


def _call(
    follow: Topics, device: int, method: str, path: str, body: dict[str, Any] | None = None
) -> Any:
    rig_env = follow.rig.env
    if method == "GET":
        return rig_env.client.get(path, headers=rig_env.signed(device, method="GET", path=path))
    if method == "PATCH":
        raw = json.dumps(body, separators=(",", ":")).encode()
        headers = rig_env.signed(device, method="PATCH", path=path, body=raw)
        return rig_env.client.patch(
            path, content=raw, headers={**headers, "content-type": "application/json"}
        )
    return post(rig_env, device, path, body or {})


@db
def test_api_creates_lists_mutes_ends_and_hides_foreign_topics(follow: Topics) -> None:
    device = follow.rig.env.register()
    assert follow.rig.env.client.get("/v1/topics").status_code == 401
    created = _call(follow, device, "POST", "/v1/topics", {"name": "Raub Juwelier"})
    assert created.status_code == 200 and created.json()["created"] is True
    again = _call(follow, device, "POST", "/v1/topics", {"name": "raub  juwelier"})
    assert again.json() == {"id": created.json()["id"], "created": False}
    topic_id = created.json()["id"]
    assert _call(follow, device, "POST", "/v1/topics", {"name": "a", "x": 1}).status_code == 422
    assert _call(follow, device, "POST", "/v1/topics", {"name": "   "}).status_code == 422
    unknown = _call(
        follow, device, "POST", "/v1/topics", {"name": "a", "article_id": str(uuid.uuid4())}
    )
    assert unknown.status_code == 404

    for state in ("muted", "ended", "active"):
        done = _call(follow, device, "PATCH", f"/v1/topics/{topic_id}", {"state": state})
        assert done.status_code == 200
    detail = _call(follow, device, "GET", f"/v1/topics/{topic_id}").json()
    assert detail["topic"]["state"] == "active" and detail["history"] == []
    missing = f"/v1/topics/{uuid.uuid4()}"
    assert _call(follow, device, "GET", missing).status_code == 404
    assert _call(follow, device, "PATCH", missing, {"state": "ended"}).status_code == 404


@db
def test_feed_card_and_briefing_section_show_the_follow_up(follow: Topics) -> None:
    from server.processing.feed import build_feed

    seed = follow.rig.add_article("Raub bei Juwelier in Beispielstadt")
    follow.create(article_id=uuid.UUID(seed), keywords=["beispielstadt"])
    new = follow.rig.add_article("Urteil im Raub auf den Juwelier in Beispielstadt")
    follow.run()

    async def page() -> Any:
        async with follow.rig.factory() as session:
            return await build_feed(
                session, follow.rig.encryptor, follow.rig.settings, user_id=1, now=follow.now
            )

    cards = [c for c in asyncio.run(page()).cards if c.id == f"news:{new}"]
    assert len(cards) == 1
    assert cards[0].title == "Fortsetzung: raub juwelier"
    assert "Jetzt: Das Urteil ist gefallen." in cards[0].text
    assert cards[0].priority == 2
