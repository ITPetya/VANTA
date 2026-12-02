"""Tests for the semantic search (server/processing/search*.py, embeddings.py, api/search.py).

All content is artificial. The embedding model is the offline ``hash`` model. Database tests
need ``VANTA_TEST_DATABASE_URL`` with the pgvector extension (see test_uploads.py) and DROP
the public schema: use an empty throwaway database only.
"""

import asyncio
import math
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.api.search import SearchResponse
from server.api.uploads import get_upload_encryptor
from server.config import get_settings
from server.db.models import EMBEDDING_DIMENSIONS
from server.processing import search as search_module
from server.processing import search_index as index
from server.processing.embeddings import (
    HashEmbedder,
    embed_async,
    get_embedder,
)
from server.processing.search import fuse, keyword_score, make_snippet, query_terms
from server.processing.search_index import ChunkBody
from server.tests.test_classify import Rig, _answer_for  # noqa: F401
from server.tests.test_device_auth import Env
from server.tests.test_mail import make_mail
from server.tests.test_uploads import TEST_URL, env  # noqa: F401 - env is a fixture

db = pytest.mark.skipif(TEST_URL is None, reason="VANTA_TEST_DATABASE_URL not set")

NOW = datetime(2030, 3, 4, 12, 0, tzinfo=UTC)
EMBEDDER = HashEmbedder()


# --- Pure parts --------------------------------------------------------------------------


def test_hash_embedder_is_deterministic_normalized_and_close_for_shared_words() -> None:
    a, b, c = EMBEDDER.embed(
        ["Wasserstoff Zug Strecke", "Wasserstoffzug auf der Strecke", "Kuchen backen Rezept"],
        "passage",
    )
    assert EMBEDDER.embed(["Wasserstoff Zug Strecke"], "query")[0] == a
    assert len(a) == EMBEDDING_DIMENSIONS
    assert math.isclose(sum(v * v for v in a), 1.0, rel_tol=1e-9)
    assert sum(x * y for x, y in zip(a, b, strict=True)) > 0.4
    assert sum(x * y for x, y in zip(a, c, strict=True)) < 0.2


def test_embedder_choice_follows_the_setting() -> None:
    from server.config import Settings

    plain = Settings(
        postgres_password="unused-test-value",
        vanta_embed_model="hash",
        _env_file=None,
    )
    assert get_embedder(plain).name == "hash"


def test_query_terms_drop_filler_words() -> None:
    assert query_terms("Was hat die Messe Essen mir geschrieben?") == [
        "messe",
        "essen",
        "geschrieben",
    ]
    assert query_terms("  ") == []
    assert query_terms("Artikel über Wasserstoff, Wasserstoff") == ["wasserstoff"]


def test_keyword_score_counts_title_more_and_matches_word_starts() -> None:
    in_title = ChunkBody(title="Wasserstoff Zug", text="Nichts weiter")
    in_text = ChunkBody(title="Meldung", text="Der Wasserstoff kommt")
    other = ChunkBody(title="Meldung", text="Kuchen")
    terms = query_terms("wasserstoff")
    assert keyword_score(terms, in_title) > keyword_score(terms, in_text) > 0
    assert keyword_score(terms, other) == 0
    assert keyword_score(terms, ChunkBody(title="Wasserstoffzug", text="")) > 0
    # Half of the words matched scores less than all of them.
    both = query_terms("wasserstoff kuchen")
    assert keyword_score(both, ChunkBody(title="x", text="Wasserstoff Kuchen")) > keyword_score(
        both, ChunkBody(title="x", text="Wasserstoff")
    )


def test_snippet_centers_on_the_match_and_marks_cuts() -> None:
    text = "a" * 300 + " Messe Essen " + "b" * 300
    snippet = make_snippet(ChunkBody(title="t", text=text), ["messe"])
    assert "Messe" in snippet and snippet.startswith("…") and snippet.endswith("…")
    assert len(snippet) <= search_module.SNIPPET_LENGTH + 2
    assert make_snippet(ChunkBody(title="t", text="kurz"), ["xyz"]) == "kurz"


def test_fusion_prefers_items_found_by_both_lists() -> None:
    both, only_first, only_second = ("mail", "1"), ("mail", "2"), ("news", "3")
    scores = fuse([only_first, both], [only_second, both])
    assert max(scores, key=lambda k: scores[k]) == both


def test_level_3_is_never_indexed() -> None:
    with pytest.raises(ValueError, match="level 3"):
        index.to_chunk(
            source_type="mail",
            source_id="x",
            sensitivity=3,
            occurred_at=NOW,
            title="t",
            text="t",
        )


def test_response_schema_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        SearchResponse.model_validate({"mode": "hybrid", "hits": [], "extra": 1})
    with pytest.raises(ValidationError):
        SearchResponse.model_validate({"mode": "other", "hits": []})


def test_embed_async_runs_in_a_thread() -> None:
    vectors = asyncio.run(embed_async(EMBEDDER, ["Test"], "query"))
    assert len(vectors) == 1


# --- Database ----------------------------------------------------------------------------


def _settings_changes() -> dict[str, Any]:
    return {"vanta_embed_model": "hash"}


@pytest.fixture
def rig(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:  # noqa: F811
    monkeypatch.setenv("VANTA_EMBED_MODEL", "hash")
    get_settings.cache_clear()
    made = Rig(env, tmp_path, **_settings_changes())
    env.client.app.dependency_overrides[get_upload_encryptor] = lambda: made.encryptor  # type: ignore[attr-defined]
    return made


def _run(rig: Rig, user_id: int = 1) -> index.RunResult:
    return asyncio.run(
        index.run_once(rig.factory, rig.encryptor, rig.settings, user_id=user_id, embedder=EMBEDDER)
    )


def _find(rig: Rig, query: str, **kw: Any) -> search_module.Outcome:
    async def go() -> search_module.Outcome:
        async with rig.factory() as session:
            return await search_module.search(
                session,
                rig.encryptor,
                EMBEDDER,
                user_id=kw.pop("user_id", 1),
                query=query,
                sources=kw.pop("sources", list(index.SOURCE_TYPES)),
                **kw,
            )

    return asyncio.run(go())


def _count(rig: Rig) -> int:
    return int(str(rig.env.sql("SELECT count(*) FROM search_chunks")[0][0]))


@db
def test_indexing_is_idempotent_and_encrypts_the_text(rig: Rig) -> None:
    rig.add_mail(make_mail(1, subject="Einladung Messe Essen", body="Standnummer 4711", sent=NOW))
    rig.add_article("Wasserstoff im Nahverkehr")
    first = _run(rig)
    assert first.error is None and first.indexed == 2 and _count(rig) == 2
    assert _run(rig).indexed == 0 and _count(rig) == 2
    payloads = rig.env.sql("SELECT payload FROM search_chunks")
    blobs = [bytes(p[0]) for p in payloads]  # type: ignore[call-overload]
    assert all(b"Messe" not in b and b"Wasserstoff" not in b for b in blobs)
    # The run is reported to the self monitoring.
    assert rig.env.sql(
        "SELECT count(*) FROM data_sources"
        " WHERE source_key = 'search' AND last_success_at IS NOT NULL"
    ) == [(1,)]


@db
def test_backlog_is_worked_off_in_stages(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    for n in range(7):
        rig.add_mail(make_mail(n, subject=f"Thema {n}", sent=NOW))
    monkeypatch.setattr(index, "ROUND_SIZE", 3)
    monkeypatch.setattr(index, "MAX_ROUNDS", 1)
    assert _run(rig).indexed == 3
    assert _run(rig).indexed == 3
    assert _run(rig).indexed == 1
    assert _count(rig) == 7


@db
def test_deleting_the_source_deletes_the_chunk(rig: Rig) -> None:
    rig.add_mail(make_mail(1, subject="Vertrag kündigen", sent=NOW))
    rig.add_article("Hafenfest")
    _run(rig)
    assert _count(rig) == 2
    rig.env.sql("DELETE FROM news_articles")
    result = _run(rig)
    assert result.removed == 1 and _count(rig) == 1
    assert rig.env.sql("SELECT source_type FROM search_chunks") == [("mail",)]


@db
def test_another_model_embeds_again(rig: Rig) -> None:
    rig.add_article("Wasserstoff")
    _run(rig)
    rig.env.sql("UPDATE search_chunks SET model = 'old-model'")
    assert _run(rig).indexed == 1
    assert rig.env.sql("SELECT model FROM search_chunks") == [("hash",)]


@db
def test_search_finds_by_words_and_meaning_and_filters(rig: Rig) -> None:
    rig.add_mail(
        make_mail(1, subject="Einladung Messe Essen", body="Ihr Stand auf der Messe", sent=NOW)
    )
    rig.add_mail(
        make_mail(
            2, subject="Rechnung Strom", body="Abschlag Dezember", sent=NOW - timedelta(days=90)
        )
    )
    rig.add_article("Wasserstoff im Nahverkehr")
    _run(rig)
    hits = _find(rig, "Was hat die Messe Essen mir geschrieben?").hits
    assert hits[0].source_type == "mail" and "Messe" in hits[0].title
    assert hits[0].card_id == f"mail:{hits[0].source_id}"
    assert "Stand" in hits[0].snippet
    assert [h.source_type for h in _find(rig, "Wasserstoff", sources=["news"]).hits] == ["news"]
    assert all(h.source_type == "mail" for h in _find(rig, "Wasserstoff", sources=["mail"]).hits)
    recent = _find(rig, "Rechnung Strom", since=NOW - timedelta(days=30)).hits
    assert all("Rechnung" not in h.title for h in recent)
    old = _find(rig, "Rechnung Strom", until=NOW - timedelta(days=30)).hits
    assert "Rechnung" in old[0].title
    assert len(_find(rig, "Rechnung", limit=1).hits) == 1


@db
def test_calendar_entries_follow_changes_and_deletion(rig: Rig) -> None:
    from server.tests.test_calendar import _event
    from server.tests.test_knowledge import _store_calendar

    _store_calendar(rig, _event("ev-1", title="Zahnarzt Kontrolle", location="Praxis Beispiel"))
    assert _run(rig).indexed == 1
    hit = _find(rig, "Zahnarzt").hits[0]
    assert hit.source_type == "calendar" and hit.card_id == f"event:{hit.source_id}"
    rig.env.sql("UPDATE calendar_events SET deleted_at = now()")
    assert _run(rig).removed == 1 and _count(rig) == 0


@db
def test_search_never_returns_another_users_entries(rig: Rig) -> None:
    rig.add_article("Wasserstoff")
    rig.env.sql("INSERT INTO users (display_name) VALUES ('Testnutzer B')")
    doc = index.to_chunk(
        source_type="news",
        source_id=str(uuid.uuid4()),
        sensitivity=1,
        occurred_at=NOW,
        title="Wasserstoff geheim",
        text="nur für Nutzer B",
    )

    async def store() -> None:
        async with rig.factory() as session:
            await index.store_documents(
                session, rig.encryptor, EMBEDDER, user_id=2, documents=[doc]
            )
            await session.commit()

    asyncio.run(store())
    _run(rig)
    titles = [h.title for h in _find(rig, "Wasserstoff").hits]
    assert titles and all("geheim" not in t for t in titles)
    assert [h.title for h in _find(rig, "Wasserstoff", user_id=2).hits] == ["Wasserstoff geheim"]


@db
def test_level_3_chunks_are_not_found(rig: Rig) -> None:
    rig.add_article("Wasserstoff")
    _run(rig)
    # The constraint keeps level 3 out of the table at all.
    with pytest.raises(Exception, match="sensitivity_range"):
        rig.env.sql("UPDATE search_chunks SET sensitivity = 3")


@db
def test_keyword_only_when_the_model_is_missing(rig: Rig) -> None:
    rig.add_article("Wasserstoff im Nahverkehr")
    _run(rig)

    async def go() -> search_module.Outcome:
        async with rig.factory() as session:
            return await search_module.search(
                session,
                rig.encryptor,
                None,
                user_id=1,
                query="Wasserstoff",
                sources=list(index.SOURCE_TYPES),
            )

    outcome = asyncio.run(go())
    assert outcome.mode == "keyword" and len(outcome.hits) == 1


# --- API ---------------------------------------------------------------------------------


def _get(env: Env, device: int, path: str) -> Any:  # noqa: F811
    return env.client.get(path, headers=env.signed(device, method="GET", path=path))


@db
def test_endpoint_needs_a_signature(env: Env) -> None:  # noqa: F811
    assert env.client.get("/v1/search?q=test").status_code == 401


@db
def test_endpoint_answers_and_rejects_bad_input(rig: Rig) -> None:
    rig.add_mail(make_mail(1, subject="Einladung Messe Essen", body="Stand 12", sent=NOW))
    _run(rig)
    device = rig.env.register()
    answer = _get(rig.env, device, "/v1/search?q=Messe%20Essen&source=mail&limit=5")
    assert answer.status_code == 200
    body = answer.json()
    assert body["mode"] == "hybrid" and body["hits"][0]["source_type"] == "mail"
    assert set(body["hits"][0]) == {
        "source_type",
        "title",
        "snippet",
        "occurred_at",
        "score",
        "card_id",
        "entity_id",
    }
    for bad in (
        "/v1/search",
        "/v1/search?q=",
        "/v1/search?q=" + "x" * 201,
        "/v1/search?q=a&limit=0",
        "/v1/search?q=a&limit=31",
        "/v1/search?q=a&source=health",
        "/v1/search?q=a&since=gestern",
    ):
        assert _get(rig.env, device, bad).status_code == 422, bad
