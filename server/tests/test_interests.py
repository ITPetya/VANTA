"""Tests for the interest profile (server/processing/interests.py, server/api/interests.py).

All content is artificial. The model is replaced by a fake runner. Database tests need
``VANTA_TEST_DATABASE_URL`` (see test_uploads.py) and DROP the public schema: use an empty
throwaway database only.
"""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from server.config import Settings
from server.db.models import MailMessage
from server.ingest.calendar import CalendarSnapshot, store_snapshot
from server.processing import interests
from server.processing.handlers import process_pending
from server.processing.interests import (
    Profile,
    ProfileTopic,
    Signal,
    StoredProfile,
    SummaryAnswer,
    build_profile,
    compute_weights,
    is_sent_folder,
    normalize_topic,
    relevance,
    strength_of,
)
from server.processing.llm import CliRequest, CliResult
from server.tests.test_calendar import _event as calendar_event
from server.tests.test_calendar import _snapshot as calendar_snapshot
from server.tests.test_classify import Model, Rig, _answer_for
from server.tests.test_device_auth import Env
from server.tests.test_uploads import TEST_URL, env, post  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)


def _days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


# --- Weights -------------------------------------------------------------------------------


def test_signal_halves_after_the_half_life() -> None:
    weights = compute_weights([Signal("klima", 1.0, _days_ago(30))], now=NOW, half_life_days=30)
    assert weights == {"klima": pytest.approx(0.5)}


def test_weights_add_up_and_negative_signals_reduce() -> None:
    signals = [
        Signal("klima", 1.0, NOW),
        Signal("klima", 1.0, NOW),
        Signal("sport", 1.0, NOW),
        Signal("sport", -1.0, NOW),
        Signal("börse", 0.3, NOW),
        Signal("börse", -1.0, NOW),
    ]
    weights = compute_weights(signals, now=NOW, half_life_days=30)
    # Not above zero: no entry at all.
    assert weights == {"klima": pytest.approx(2.0)}


def test_old_signals_fade_and_the_future_counts_as_now() -> None:
    old = Signal("alt", 1.0, _days_ago(300))
    future = Signal("bald", 1.0, NOW + timedelta(days=5))
    weights = compute_weights([old, future], now=NOW, half_life_days=30)
    assert "alt" not in weights  # below the noise threshold
    assert weights["bald"] == pytest.approx(1.0)


def test_half_life_is_a_setting() -> None:
    signal = [Signal("klima", 1.0, _days_ago(10))]
    short = compute_weights(signal, now=NOW, half_life_days=10)["klima"]
    long = compute_weights(signal, now=NOW, half_life_days=60)["klima"]
    assert short == pytest.approx(0.5) and long > short


def test_topics_are_normalized_and_blank_ones_dropped() -> None:
    assert normalize_topic("  Klima   Politik ") == "klima politik"
    weights = compute_weights(
        [Signal("Klima", 1.0, NOW), Signal(" klima ", 1.0, NOW), Signal("  ", 1.0, NOW)],
        now=NOW,
        half_life_days=30,
    )
    assert weights == {"klima": pytest.approx(2.0)}


def test_profile_keeps_only_the_heaviest_topics() -> None:
    signals = [Signal(f"thema {n:03d}", 1.0 + n / 1000, NOW) for n in range(150)]
    weights = compute_weights(signals, now=NOW, half_life_days=30)
    assert len(weights) == interests.MAX_TOPICS
    assert "thema 149" in weights and "thema 000" not in weights


def test_strength_saturates() -> None:
    assert strength_of(0) == 0.0
    assert strength_of(1) == pytest.approx(0.5)
    assert 0.9 < strength_of(20) < 1.0


# --- Profile and relevance -----------------------------------------------------------------


def _profile(*, pinned: list[str] = (), muted: list[str] = ()) -> Profile:  # type: ignore[assignment]
    stored = StoredProfile(
        half_life_days=30,
        topics=[
            ProfileTopic(topic="klima", weight=3.0),
            ProfileTopic(topic="sport", weight=1.0),
            ProfileTopic(topic="börse", weight=0.2),
        ],
        summary="Text.",
    )
    choices = [(uuid.uuid4(), t, "pinned") for t in pinned] + [
        (uuid.uuid4(), t, "muted") for t in muted
    ]
    return build_profile(stored, choices)


def test_pinned_topic_never_decays_and_weighs_the_maximum() -> None:
    profile = _profile(pinned=["Segeln"])
    entry = next(e for e in profile.entries if e.topic == "segeln")
    assert entry.state == "pinned" and entry.weight == 0.0 and entry.choice_id is not None
    assert profile.strength("segeln") == 1.0
    # Pinned topics come first in the list.
    assert profile.entries[0].topic == "segeln"


def test_muted_topic_stays_visible_but_is_not_used() -> None:
    profile = _profile(muted=["klima"])
    entry = next(e for e in profile.entries if e.topic == "klima")
    assert entry.state == "muted" and entry.weight == 3.0
    assert profile.strength("klima") == 0.0
    assert profile.entries[-1].topic == "klima"
    assert relevance(profile, ["klima"], "background") == 0.0


def test_relevance_is_match_plus_urgency() -> None:
    profile = _profile()
    unknown = relevance(profile, ["unbekannt"], "background")
    known = relevance(profile, ["klima"], "background")
    strong = relevance(profile, ["klima", "sport"], "background")
    assert unknown == 0.0
    assert 0 < relevance(profile, ["börse"], "background") < known < strong < 1
    assert known == pytest.approx(0.6 * strength_of(3.0))
    # Urgency adds, also without any match; urgent and matching is the maximum class.
    assert relevance(profile, [], "now") == pytest.approx(0.4)
    assert relevance(profile, [], "next_window") < relevance(profile, [], "now")
    assert relevance(profile, ["klima"], "now") > relevance(profile, ["klima"], "next_window")
    assert relevance(_profile(pinned=["a", "b", "c"]), ["a", "b", "c"], "now") <= 1.0


def test_relevance_ignores_case_and_duplicates_and_muted_does_not_hide_urgent() -> None:
    profile = _profile(muted=["sport"])
    assert relevance(profile, ["KLIMA", "klima", " klima "], "background") == relevance(
        profile, ["klima"], "background"
    )
    assert relevance(profile, ["sport"], "now") == pytest.approx(0.4)


def test_sent_folder_detection() -> None:
    words = ["sent", "gesendet"]
    assert is_sent_folder("INBOX.Sent", words)
    assert is_sent_folder("Gesendete Objekte", words)
    assert not is_sent_folder("INBOX", words)


def test_stored_profile_schema_rejects_extras_and_negative_weights() -> None:
    with pytest.raises(ValidationError):
        StoredProfile.model_validate({"half_life_days": 30, "extra": 1})
    with pytest.raises(ValidationError):
        ProfileTopic(topic="x", weight=-1)
    with pytest.raises(ValidationError):
        SummaryAnswer.model_validate({"text": "ok", "extra": 1})
    with pytest.raises(ValidationError):
        SummaryAnswer.model_validate({"text": ""})


# --- Nightly run with database -------------------------------------------------------------


def _summary_answer(text: str = "Interessiert an Klima und Sport.") -> CliResult:
    body = {"type": "result", "is_error": False, "result": json.dumps({"text": text})}
    return CliResult(returncode=0, stdout=json.dumps(body), stderr="")


class SummaryModel:
    def __init__(self, behaviour: Any = None) -> None:
        self.requests: list[CliRequest] = []
        self.behaviour = behaviour or (lambda: _summary_answer())

    async def __call__(self, request: CliRequest) -> CliResult:
        self.requests.append(request)
        result: CliResult = self.behaviour()
        return result


class Nightly:
    """Rig plus helpers for signals."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.device: int | None = None

    def mail(self, topics: list[str], *, folder: str = "INBOX", promotional: bool = False) -> str:
        from server.tests.test_mail import make_mail

        mail_id = self.rig.add_mail(make_mail(self.rig.n + 1, sent=self.now - timedelta(days=1)))
        self.rig.env.sql(f"UPDATE mail_messages SET folder = '{folder}' WHERE id = '{mail_id}'")
        self._classify(topics, promotional=promotional)
        return mail_id

    def article(self, topics: list[str]) -> str:
        article_id = self.rig.add_article()
        self._classify(topics)
        return article_id

    def _classify(self, topics: list[str], **extra: Any) -> None:
        model = Model(lambda items: _answer_for(items, topics=topics, **extra))
        self.rig.full(model, self.now)

    def news_event(self, article_id: str, event: str, days_ago: float = 1, **extra: Any) -> None:
        if self.device is None:
            self.device = self.rig.env.register()
        device = self.device
        body = {
            "entries": [
                {
                    "id": str(uuid.uuid4()),
                    "article_id": article_id,
                    "event": event,
                    "event_date": (self.now - timedelta(days=days_ago)).isoformat(),
                    **extra,
                }
            ]
        }
        assert post(self.rig.env, device, "/v1/news/events", body).status_code == 200

    def run(self, model: Any = None, when: datetime | None = None) -> interests.RunResult:
        moment = when or self.now
        result: interests.RunResult = asyncio.run(
            interests.run_nightly(
                self.rig.factory,
                self.rig.encryptor,
                self.rig.settings,
                user_id=1,
                runner=model or SummaryModel(),
                now=lambda: moment,
            )
        )
        return result

    def profile(self) -> Profile:
        async def go() -> Profile:
            async with self.rig.factory() as session:
                return await interests.load_profile(session, self.rig.encryptor, user_id=1)

        profile: Profile = asyncio.run(go())
        return profile

    def weights(self) -> dict[str, float]:
        return {e.topic: e.weight for e in self.profile().entries}

    def choose(self, topic: str, state: str) -> None:
        async def go() -> None:
            async with self.rig.factory() as session:
                await interests.set_choice(
                    session,
                    self.rig.encryptor,
                    user_id=1,
                    topic=topic,
                    state=state,  # type: ignore[arg-type]
                )
                await session.commit()

        asyncio.run(go())


@pytest.fixture
def night(env: Env, tmp_path: Path) -> Nightly:  # noqa: F811
    return Nightly(Rig(env, tmp_path, vanta_interest_half_life_days=30))


@db
def test_signals_of_articles_mails_and_events_make_the_weights(night: Nightly) -> None:
    opened = night.article(["klima"])
    hidden = night.article(["sport"])
    ignored = night.article(["börse"])
    night.news_event(opened, "opened")
    night.news_event(hidden, "dismissed")
    night.news_event(ignored, "shown", days_ago=3)
    night.mail(["segeln"], folder="INBOX.Sent")
    night.mail(["wandern"], folder="INBOX")
    night.mail(["rabatt"], promotional=True)

    night.run()
    weights = night.weights()
    assert weights["klima"] == pytest.approx(0.5 ** (1 / 30), rel=0.02)  # opened one day ago
    assert "sport" not in weights and "börse" not in weights  # negative ones do not make a topic
    assert weights["segeln"] > weights["wandern"] > 0
    assert weights["segeln"] / weights["wandern"] == pytest.approx(1.0 / 0.3, rel=0.02)
    assert "rabatt" not in weights  # advertising says nothing about interests


def _reading(**changes: Any) -> interests.Reading:
    values: dict[str, Any] = {
        "dwell_seconds": 0,
        "scroll_percent": 0,
        "finished": False,
        "word_count": 600,  # three minutes at 200 words per minute
        "at": NOW,
    }
    return interests.Reading(**{**values, **changes})


def test_read_quality_relates_time_to_length_and_depth() -> None:
    assert interests.expected_seconds(600) == pytest.approx(180)
    assert interests.expected_seconds(10) == interests.MIN_EXPECTED_SECONDS
    assert interests.expected_seconds(None) == interests.DEFAULT_READ_SECONDS
    full = _reading(dwell_seconds=180, scroll_percent=100, finished=True)
    assert interests.read_quality(full) == 1.0
    half = _reading(dwell_seconds=90, scroll_percent=100, finished=True)
    assert interests.read_quality(half) == pytest.approx(0.5)
    # Left open without scrolling: time does not count beyond the depth.
    parked = _reading(dwell_seconds=900, scroll_percent=10)
    assert interests.read_quality(parked) == pytest.approx(0.1)
    # The same time on a short article is worth more than on a long one.
    short = _reading(dwell_seconds=60, scroll_percent=100, finished=True, word_count=200)
    long = _reading(dwell_seconds=60, scroll_percent=100, finished=True, word_count=2000)
    assert interests.read_quality(short) > interests.read_quality(long)


def test_a_link_shared_to_vanta_is_the_strongest_news_signal() -> None:
    news = {k: v for k, v in interests.STRENGTH.items() if k.startswith("news_")}
    assert max(news, key=lambda k: news[k]) == "news_forwarded"


def test_a_bounce_is_a_weak_negative_signal_unless_it_reached_the_end() -> None:
    bounce = _reading(dwell_seconds=5, scroll_percent=5)
    assert interests.reading_signal_kind(bounce) == ("news_bounced", 1.0)
    short_but_done = _reading(dwell_seconds=5, scroll_percent=100, finished=True, word_count=30)
    assert interests.reading_signal_kind(short_but_done)[0] == "news_read"


@db
def test_reading_time_saving_and_sharing_add_to_the_weights(night: Nightly) -> None:
    deep = night.article(["klima"])
    skimmed = night.article(["sport"])
    saved = night.article(["segeln"])
    shared = night.article(["wandern"])
    for article in (deep, skimmed, saved, shared):
        night.news_event(article, "opened")
    night.news_event(
        deep, "read", dwell_seconds=170, scroll_percent=100, finished=True, word_count=600
    )
    night.news_event(skimmed, "read", dwell_seconds=4, scroll_percent=3, finished=False)
    night.news_event(saved, "saved")
    night.news_event(shared, "shared")
    night.run()
    weights = night.weights()
    factor = 0.5 ** (1 / 30)
    assert weights["klima"] == pytest.approx(factor * (1.0 + 170 / 180), rel=0.02)
    assert weights["sport"] == pytest.approx(factor * (1.0 - 0.3), rel=0.02)
    assert weights["segeln"] == pytest.approx(factor * 1.7, rel=0.02)
    assert weights["wandern"] == pytest.approx(factor * 2.0, rel=0.02)


@db
def test_several_reading_sessions_of_one_article_add_up(night: Nightly) -> None:
    article = night.article(["klima"])
    night.news_event(article, "opened")
    for _ in range(2):
        night.news_event(
            article, "read", dwell_seconds=60, scroll_percent=100, finished=True, word_count=600
        )
    night.run()
    # 120 of 180 expected seconds in total, one session reached the end.
    assert night.weights()["klima"] == pytest.approx(0.5 ** (1 / 30) * (1.0 + 120 / 180), rel=0.02)
    first = night.weights()
    night.run()
    assert night.weights() == first  # repeated run, same profile


@db
def test_reading_without_opening_still_counts_as_interest(night: Nightly) -> None:
    article = night.article(["klima"])
    night.news_event(
        article, "read", dwell_seconds=180, scroll_percent=100, finished=True, word_count=600
    )
    night.run()
    assert night.weights()["klima"] == pytest.approx(0.5 ** (1 / 30) * 2.0, rel=0.02)


@db
def test_hiding_cancels_an_opened_topic_and_a_fresh_shown_article_counts_for_nothing(
    night: Nightly,
) -> None:
    first = night.article(["klima"])
    second = night.article(["klima"])
    third = night.article(["klima"])
    night.news_event(first, "opened")
    night.news_event(second, "dismissed")
    night.news_event(third, "shown", days_ago=0.1)  # not yet "ignored"
    night.run()
    assert "klima" not in night.weights()  # +1 -1 = 0


@db
def test_calendar_events_give_topics_and_places(night: Nightly) -> None:
    future = (night.now + timedelta(days=2)).replace(microsecond=0)
    snapshot = calendar_snapshot(
        calendar_event(
            "e1",
            title="Segelkurs",
            location="Hafen Kiel",
            start=future.isoformat(),
            end=(future + timedelta(hours=2)).isoformat(),
        ),
    )

    async def go() -> None:
        async with night.rig.factory() as session:
            await store_snapshot(
                session,
                night.rig.encryptor,
                user_id=1,
                snapshot=CalendarSnapshot.model_validate(snapshot),
            )
            await session.commit()
        await process_pending(night.rig.factory, night.rig.encryptor, user_id=1)

    asyncio.run(go())
    night.run()
    weights = night.weights()
    assert weights["segelkurs"] == pytest.approx(0.5, rel=0.05)
    assert weights["hafen kiel"] == pytest.approx(0.5, rel=0.05)


@db
def test_feedback_on_briefing_items_counts_and_other_ids_are_ignored(night: Nightly) -> None:
    article = night.article(["klima"])
    for message_id, reaction in (
        (f"news:{article}", "useful"),
        ("news:not-a-uuid", "useful"),
        ("briefing:morning", "useful"),
        (f"news:{uuid.uuid4()}", "not_useful"),  # unknown article
    ):
        night.rig.env.sql(
            "INSERT INTO feedback (user_id, message_id, reaction, given_at)"
            f" VALUES (1, '{message_id}', '{reaction}', now())"
        )
    night.run()
    assert set(night.weights()) == {"klima"}


@db
def test_repeated_run_gives_the_same_profile_and_asks_the_model_only_once(
    night: Nightly,
) -> None:
    night.mail(["klima"], folder="Sent")
    model = SummaryModel()
    first = night.run(model)
    assert first.summary == "updated"
    before = night.profile()
    again = night.run(model)
    assert again.summary == "unchanged"
    assert len(model.requests) == 1
    assert night.profile() == before
    assert before.summary == "Interessiert an Klima und Sport."
    count = night.rig.env.sql("SELECT count(*) FROM interest_profiles")
    assert count == [(1,)]


@db
def test_decay_between_two_runs(night: Nightly) -> None:
    night.mail(["klima"], folder="Sent")
    night.run()
    early = night.weights()["klima"]
    night.run(when=night.now + timedelta(days=30))
    assert night.weights()["klima"] == pytest.approx(early / 2, rel=0.02)


@db
def test_pinned_never_decays_and_muted_is_left_out_of_the_summary(night: Nightly) -> None:
    night.mail(["klima"], folder="Sent")
    night.choose("Segeln", "pinned")
    night.choose("klima", "muted")
    model = SummaryModel()
    night.run(model, when=night.now + timedelta(days=400))
    profile = night.profile()
    states = {e.topic: e.state for e in profile.entries}
    assert states == {"segeln": "pinned", "klima": "muted"}
    assert profile.strength("segeln") == 1.0 and profile.strength("klima") == 0.0
    sent = model.requests[0].stdin
    assert "segeln" in sent and "klima" not in sent


@db
def test_summary_gets_only_topics_never_content_and_is_stored_encrypted(
    night: Nightly,
) -> None:
    night.mail(["klima"], folder="Sent")
    model = SummaryModel()
    night.run(model)
    assert len(model.requests) == 1
    stdin = model.requests[0].stdin
    assert "klima" in stdin and "Testtext" not in stdin and "Testbetreff" not in stdin
    row = night.rig.env.sql(
        "SELECT position(convert_to('klima', 'UTF8') in payload) FROM interest_profiles"
    )
    assert row == [(0,)]


@db
def test_without_the_model_weights_are_kept_and_the_summary_is_made_up_later(
    night: Nightly,
) -> None:
    night.mail(["klima"], folder="Sent")
    broken = Settings(postgres_password="x", _env_file=None)
    assert broken.vanta_llm_token_path is None
    good = night.rig.settings
    night.rig.settings = broken

    result = night.run()
    assert result.summary == "unavailable" and result.unavailable_until is not None
    assert "klima" in night.weights()
    assert night.profile().summary == ""
    assert "KI nicht verfügbar" in str(
        night.rig.env.sql(
            "SELECT last_error FROM data_sources WHERE source_key = 'interests_summary'"
        )[0][0]
    )
    # The weights run itself counts as done.
    assert night.rig.env.sql(
        "SELECT last_error IS NULL AND last_success_at IS NOT NULL FROM data_sources"
        " WHERE source_key = 'interests'"
    ) == [(True,)]

    night.rig.settings = good
    later = night.run()
    assert later.summary == "updated"
    assert night.rig.env.sql(
        "SELECT last_error IS NULL FROM data_sources WHERE source_key = 'interests_summary'"
    ) == [(True,)]


@db
def test_invalid_model_answer_keeps_the_old_summary(night: Nightly) -> None:
    night.mail(["klima"], folder="Sent")
    night.run(SummaryModel())
    night.mail(["segeln", "wandern", "kochen"], folder="Sent")
    bad = SummaryModel(
        lambda: CliResult(
            returncode=0,
            stdout=json.dumps(
                {"type": "result", "is_error": False, "result": '{"text": 1, "x": 2}'}
            ),
            stderr="",
        )
    )
    result = night.run(bad)
    assert result.summary == "unavailable"
    assert night.profile().summary == "Interessiert an Klima und Sport."


@db
def test_no_signals_gives_an_empty_profile_without_a_model_call(night: Nightly) -> None:
    model = SummaryModel()
    result = night.run(model)
    assert result.summary == "empty" and model.requests == []
    assert night.profile().entries == ()


@db
def test_level_3_data_never_takes_part(night: Nightly) -> None:
    """Health data has no topics; items of level 3 are not read even if a result exists."""
    mail_id = night.mail(["geheim"], folder="Sent")
    night.rig.env.sql(f"UPDATE item_analyses SET sensitivity = 3 WHERE item_id = '{mail_id}'")
    night.run()
    assert "geheim" not in night.weights()


@db
def test_users_have_separate_profiles(night: Nightly) -> None:
    night.mail(["klima"], folder="Sent")
    night.rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    night.run()

    async def other() -> Profile:
        async with night.rig.factory() as session:
            return await interests.load_profile(session, night.rig.encryptor, user_id=2)

    assert asyncio.run(other()).entries == ()
    assert [r.id for r in asyncio.run(_mails(night))] != []


async def _mails(night: Nightly) -> list[MailMessage]:
    async with night.rig.factory() as session:
        return list((await session.scalars(select(MailMessage))).all())


# --- Endpoints -------------------------------------------------------------------------------


def _get(env: Env, device: int, path: str = "/v1/interests") -> Any:
    return env.client.get(path, headers=env.signed(device, method="GET", path=path))


def _put(env: Env, device: int, body: dict[str, Any] | bytes) -> Any:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    path = "/v1/interests/topics"
    headers = env.signed(device, method="PUT", path=path, body=raw)
    headers["Content-Type"] = "application/json"
    return env.client.put(path, content=raw, headers=headers)


def _delete(env: Env, device: int, choice_id: str) -> Any:
    path = f"/v1/interests/topics/{choice_id}"
    return env.client.delete(path, headers=env.signed(device, method="DELETE", path=path))


@db
def test_endpoints_need_a_signature(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/interests").status_code == 401
    assert (
        env.client.put("/v1/interests/topics", json={"topic": "x", "state": "pinned"}).status_code
        == 401
    )
    assert env.client.delete(f"/v1/interests/topics/{uuid.uuid4()}").status_code == 401


@db
def test_empty_profile(env: Env) -> None:  # noqa: F811
    device = env.register()
    response = _get(env, device)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "summary": "",
        "computed_at": None,
        "half_life_days": 30,
        "topics": [],
    }


@db
def test_add_mute_and_remove_topics(env: Env) -> None:  # noqa: F811
    device = env.register()
    added = _put(env, device, {"topic": "  Segeln  ", "state": "pinned"})
    assert added.status_code == 200, added.text
    choice = added.json()["choice_id"]
    # Repeating changes nothing.
    assert _put(env, device, {"topic": "segeln", "state": "pinned"}).json()["choice_id"] == choice
    topics = _get(env, device).json()["topics"]
    assert topics == [
        {
            "topic": "segeln",
            "weight": 0.0,
            "state": "pinned",
            "last_signal": None,
            "choice_id": choice,
        }
    ]
    # The other state replaces the first (one row per topic).
    assert _put(env, device, {"topic": "Segeln", "state": "muted"}).json()["choice_id"] == choice
    assert _get(env, device).json()["topics"][0]["state"] == "muted"
    assert env.sql("SELECT count(*) FROM interest_choices") == [(1,)]
    # Encrypted: the topic is not readable in the table.
    assert env.sql(
        "SELECT position(convert_to('segeln', 'UTF8') in payload) FROM interest_choices"
    ) == [(0,)]
    assert _delete(env, device, choice).status_code == 200
    assert _get(env, device).json()["topics"] == []
    assert _delete(env, device, choice).status_code == 404


@db
def test_rejected_inputs(env: Env) -> None:  # noqa: F811
    device = env.register()
    for body in (
        {"topic": "", "state": "pinned"},
        {"topic": "   ", "state": "pinned"},
        {"topic": "x" * 61, "state": "pinned"},
        {"topic": "x", "state": "learned"},
        {"topic": "x", "state": "deleted"},
        {"topic": "x"},
        {"state": "pinned"},
        {"topic": "x", "state": "pinned", "weight": 5},
        {"topic": 5, "state": "pinned"},
    ):
        assert _put(env, device, body).status_code == 422, body
    assert _put(env, device, b"not json").status_code == 422
    assert _delete(env, device, "not-a-uuid").status_code == 422
    assert env.sql("SELECT count(*) FROM interest_choices") == [(0,)]


@db
def test_number_of_topics_is_limited(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(interests, "MAX_CHOICES", 2)
    device = env.register()
    for topic in ("eins", "zwei"):
        assert _put(env, device, {"topic": topic, "state": "pinned"}).status_code == 200
    assert _put(env, device, {"topic": "drei", "state": "pinned"}).status_code == 409
    # An existing topic can still be changed.
    assert _put(env, device, {"topic": "eins", "state": "muted"}).status_code == 200


@db
def test_a_user_never_sees_or_removes_topics_of_another(env: Env) -> None:  # noqa: F811
    device = env.register()
    env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    foreign = uuid.uuid4()
    env.sql(
        "INSERT INTO interest_choices (user_id, id, state, payload)"
        f" VALUES (2, '{foreign}', 'pinned', decode('00', 'hex'))"
    )
    assert _get(env, device).json()["topics"] == []
    assert _delete(env, device, str(foreign)).status_code == 404
    assert env.sql("SELECT count(*) FROM interest_choices") == [(1,)]


def test_profile_date_type() -> None:
    assert ProfileTopic(topic="x", weight=1, last_signal=date(2030, 1, 1)).last_signal
