"""Hybrid search over the own data (docs/SUCHE.md): keywords and vectors, merged by rank.

* Vector part: the question is embedded locally; the database ranks the entries of the user by
  cosine distance (``pgvector``). Entries below ``MIN_SIMILARITY`` do not count as hits.
* Keyword part: titles and texts are encrypted at rest, so the database cannot search them
  (a plaintext full text index would undo the encryption). The newest ``SCAN_LIMIT`` entries
  that match the filters are decrypted in memory and scored here. That is plenty for the data
  of one person and keeps the plain text out of the database.
* Both ranked lists are merged with reciprocal rank fusion, which needs no common scale.
* If the embedding model is not available, the keyword part alone answers (``mode``).

Every query filters by the user id, leaves out level 3 and only reads the own entries. The
question is data for matching and never an instruction.
"""

import logging
import math
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import Float, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import EMBEDDING_DIMENSIONS, SearchChunk, Vector
from server.processing.embeddings import Embedder, EmbedderUnavailable, embed_async
from server.processing.knowledge import fold
from server.processing.search_index import PAYLOAD_LEVEL, PURPOSE, ChunkBody

logger = logging.getLogger("vanta.search")

MAX_QUERY = 200
MAX_LIMIT = 30
SNIPPET_LENGTH = 220
SCAN_LIMIT = 5000
VECTOR_CANDIDATES = 50
KEYWORD_CANDIDATES = 50
# Cosine similarity from which a vector hit counts (multilingual MiniLM: related texts reach
# about 0.4 and more, unrelated ones stay below 0.25).
MIN_SIMILARITY = 0.3
RRF_K = 60

STOPWORDS = frozenset(
    "der die das den dem des ein eine einen einem einer und oder aber mit von vom zu zum zur "
    "im in am an auf aus bei fur ist sind war hat haben wird wurde was wer wie wo wann ueber "
    "uber mir mich mein meine meinen mail mails artikel letzte letzten letzter diese dieser "
    "hat hast nach vor ich du er sie es wir ihr nicht auch noch schon als wenn dass".split()
)

Mode = Literal["hybrid", "keyword"]
_CARD_PREFIX = {"mail": "mail", "news": "news", "calendar": "event", "briefing": "briefing"}


@dataclass(frozen=True)
class Hit:
    source_type: str
    source_id: str
    title: str
    snippet: str
    occurred_at: datetime
    score: float
    # Detail view in the feed (``GET /v1/feed/cards/{card_id}``); entities have none.
    card_id: str | None
    entity_id: uuid.UUID | None


@dataclass(frozen=True)
class Outcome:
    hits: list[Hit]
    mode: Mode


@dataclass(frozen=True)
class _Entry:
    source_type: str
    source_id: str
    occurred_at: datetime
    body: ChunkBody


def query_terms(query: str) -> list[str]:
    """Folded search words without filler words and one-letter fragments (order kept)."""
    seen: dict[str, None] = {}
    for word in fold(query).split():
        if len(word) >= 2 and word not in STOPWORDS:
            seen[word] = None
    return list(seen)


def keyword_score(terms: Sequence[str], body: ChunkBody) -> float:
    """Sum of ``log(1 + weighted count)`` over the matched words (a start of a word counts, so
    "Wasserstoff" finds "Wasserstoffzug"), scaled by the share of matched words."""
    if not terms:
        return 0.0
    title = Counter(fold(body.title).split())
    text = Counter(fold(body.text).split())
    total = 0.0
    matched = 0
    for term in terms:
        count = sum(n for w, n in title.items() if w.startswith(term)) * 3
        count += sum(n for w, n in text.items() if w.startswith(term))
        if count:
            matched += 1
            total += math.log1p(count)
    return total * (matched / len(terms)) ** 2


def make_snippet(body: ChunkBody, terms: Sequence[str]) -> str:
    """Part of the text around the first matched word; the start of the text without a match."""
    text = body.text
    if not text:
        return body.title[:SNIPPET_LENGTH]
    lowered = text.lower()
    positions = [p for p in (lowered.find(t) for t in terms) if p >= 0]
    if not positions:
        return text[:SNIPPET_LENGTH]
    start = max(min(positions) - SNIPPET_LENGTH // 4, 0)
    cut = text[start : start + SNIPPET_LENGTH]
    return ("…" if start else "") + cut + ("…" if start + SNIPPET_LENGTH < len(text) else "")


def fuse(*rankings: Sequence[tuple[str, str]]) -> dict[tuple[str, str], float]:
    """Reciprocal rank fusion of ranked lists of ``(source_type, source_id)``."""
    scores: dict[tuple[str, str], float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
    return scores


def _filters(
    user_id: int, sources: Sequence[str], since: datetime | None, until: datetime | None
) -> list[object]:
    conditions: list[object] = [
        SearchChunk.user_id == user_id,
        SearchChunk.sensitivity < 3,
        SearchChunk.source_type.in_(list(sources)),
    ]
    if since is not None:
        conditions.append(SearchChunk.occurred_at >= since)
    if until is not None:
        conditions.append(SearchChunk.occurred_at <= until)
    return conditions


def _read(encryptor: Encryptor, user_id: int, payload: bytes) -> ChunkBody:
    plain = encryptor.decrypt(user_id, PAYLOAD_LEVEL, payload, purpose=PURPOSE)
    return ChunkBody.model_validate_json(plain)


async def _vector_ranking(
    session: AsyncSession,
    embedder: Embedder,
    *,
    query: str,
    conditions: list[object],
) -> list[tuple[str, str]]:
    (vector,) = await embed_async(embedder, [query], "query")
    distance = SearchChunk.embedding.op("<=>", return_type=Float)(
        literal(vector, Vector(EMBEDDING_DIMENSIONS))
    )
    rows = await session.execute(
        select(SearchChunk.source_type, SearchChunk.source_id, distance.label("distance"))
        .where(*conditions, SearchChunk.model == embedder.name)  # type: ignore[arg-type]
        .order_by(distance)
        .limit(VECTOR_CANDIDATES)
    )
    return [(t, i) for t, i, d in rows if 1.0 - float(d) >= MIN_SIMILARITY]


async def search(
    session: AsyncSession,
    encryptor: Encryptor,
    embedder: Embedder | None,
    *,
    user_id: int,
    query: str,
    sources: Sequence[str],
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 10,
) -> Outcome:
    terms = query_terms(query)
    conditions = _filters(user_id, sources, since, until)
    mode: Mode = "hybrid"
    vector_ranking: list[tuple[str, str]] = []
    if embedder is None:
        mode = "keyword"
    else:
        try:
            vector_ranking = await _vector_ranking(
                session, embedder, query=query, conditions=conditions
            )
        except EmbedderUnavailable:
            mode = "keyword"
            logger.warning("search: embedding model unavailable, keywords only")

    rows = await session.execute(
        select(
            SearchChunk.source_type,
            SearchChunk.source_id,
            SearchChunk.occurred_at,
            SearchChunk.payload,
        )
        .where(*conditions)  # type: ignore[arg-type]
        .order_by(SearchChunk.occurred_at.desc())
        .limit(SCAN_LIMIT)
    )
    entries: dict[tuple[str, str], _Entry] = {}
    scored: list[tuple[float, datetime, tuple[str, str]]] = []
    for source_type, source_id, occurred_at, payload in rows:
        body = _read(encryptor, user_id, payload)
        if source_type == "mail" and not body.text:
            continue  # unreadable mail (placeholder entry)
        key = (source_type, source_id)
        entries[key] = _Entry(source_type, source_id, occurred_at, body)
        score = keyword_score(terms, body)
        if score > 0:
            scored.append((score, occurred_at, key))
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    keyword_ranking = [key for _, _, key in scored[:KEYWORD_CANDIDATES]]

    # Vector hits beyond the scanned window (very old entries) are loaded on their own.
    missing = [k for k in vector_ranking if k not in entries]
    for source_type, source_id in missing:
        row = (
            await session.execute(
                select(SearchChunk.occurred_at, SearchChunk.payload).where(
                    SearchChunk.user_id == user_id,
                    SearchChunk.source_type == source_type,
                    SearchChunk.source_id == source_id,
                    SearchChunk.sensitivity < 3,
                )
            )
        ).first()
        if row is not None:
            entries[(source_type, source_id)] = _Entry(
                source_type, source_id, row[0], _read(encryptor, user_id, row[1])
            )

    fused = fuse(keyword_ranking, vector_ranking)
    order = sorted(
        (k for k in fused if k in entries),
        key=lambda k: (fused[k], entries[k].occurred_at),
        reverse=True,
    )
    top = fused[order[0]] if order else 1.0
    return Outcome(
        hits=[_hit(entries[key], terms, fused[key] / top) for key in order[:limit]],
        mode=mode,
    )


def _hit(entry: _Entry, terms: Sequence[str], score: float) -> Hit:
    prefix = _CARD_PREFIX.get(entry.source_type)
    is_entity = entry.source_type == "entity"
    return Hit(
        source_type=entry.source_type,
        source_id=entry.source_id,
        title=entry.body.title,
        snippet=make_snippet(entry.body, terms),
        occurred_at=entry.occurred_at,
        score=round(score, 4),
        card_id=f"{prefix}:{entry.source_id}" if prefix else None,
        entity_id=uuid.UUID(entry.source_id) if is_entity else None,
    )
