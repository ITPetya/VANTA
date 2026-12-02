"""Index of the semantic search: texts of mails, articles, appointments, briefings and
entities become embeddings (docs/SUCHE.md).

* Only level 1 and 2. Every query below leaves out level 3 and ``to_chunk`` refuses level 3 as
  a second barrier. Health data and the health part of the briefing never get here.
* Raw data stays untouched: the index is derived and can be rebuilt at any time.
* Idempotent: a chunk is keyed by ``(user, source type, source id)``; a repeated run finds
  nothing to do. A changed text (hash) or a changed model leads to a new embedding.
* In stages: ``ROUND_SIZE`` items per source and round, ``MAX_ROUNDS`` rounds per run, so a
  large backlog is worked off over several runs without blocking anything.
* Deletion follows the source: ``prune`` removes chunks whose mail, article, appointment,
  briefing or entity is gone (or muted, canceled).
* The text is data. It is only embedded and stored, never interpreted as an instruction.
"""

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, and_, case, cast, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    Briefing,
    CalendarEvent,
    KgEntity,
    MailMessage,
    NewsArticle,
    RawItem,
    SearchChunk,
)
from server.ingest.calendar import CalendarEntry
from server.ingest.mail import MailRecord
from server.ingest.uploads import ensure_source
from server.monitoring.reporting import report_failure, report_success
from server.processing import briefing as briefing_module
from server.processing.embeddings import (
    BATCH_SIZE,
    Embedder,
    EmbedderUnavailable,
    embed_async,
    get_embedder,
)
from server.processing.knowledge import _decrypt_entity

logger = logging.getLogger("vanta.search")

SOURCE_KEY = "search"
PURPOSE = "search"
# The payload is always encrypted with the level 2 key (level 1 data is not encrypted at rest,
# but title and text of the index are derived and personal enough to deserve it).
PAYLOAD_LEVEL = 2
ROUND_SIZE = 50
MAX_ROUNDS = 10
MAX_TEXT = 1500
MAX_TITLE = 200

SOURCE_TYPES = ("mail", "news", "calendar", "briefing", "entity")
BRIEFING_NAMES = {
    "morning": "Morgenbriefing",
    "break": "Pausenbriefing",
    "evening": "Abendbriefing",
}


class ChunkBody(BaseModel):
    """Encrypted content of ``search_chunks.payload``: what the search shows and scans."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(max_length=MAX_TITLE)
    text: str = Field(max_length=MAX_TEXT)


@dataclass(frozen=True)
class Document:
    source_type: str
    source_id: str
    sensitivity: int
    occurred_at: datetime
    title: str
    text: str

    @property
    def embedding_input(self) -> str:
        return f"{self.title}\n{self.text}"

    @property
    def content_hash(self) -> bytes:
        return hashlib.sha256(f"{self.title}\0{self.text}".encode()).digest()


def _clean(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def to_chunk(
    *,
    source_type: str,
    source_id: str,
    sensitivity: int,
    occurred_at: datetime,
    title: str,
    text: str,
) -> Document:
    if sensitivity >= 3:
        raise ValueError("level 3 data is never indexed")
    return Document(
        source_type=source_type,
        source_id=source_id,
        sensitivity=sensitivity,
        occurred_at=occurred_at,
        title=_clean(title, MAX_TITLE),
        text=_clean(text, MAX_TEXT),
    )


# --- Collectors --------------------------------------------------------------------------


def _missing_or_stale(*changed_at: object):  # type: ignore[no-untyped-def]
    """Condition on an outer join with ``search_chunks``: no chunk, another model, or (for
    sources that change) a chunk older than the source."""
    conditions: list[ColumnElement[bool]] = [SearchChunk.source_id.is_(None)]
    conditions += [SearchChunk.indexed_at < column for column in changed_at]
    return conditions


def _join_chunk(statement, source_type: str, user_id: int, id_column, model: str):  # type: ignore[no-untyped-def]
    """Joins the chunk of the same item; rows with another model count as missing."""
    return statement.outerjoin(
        SearchChunk,
        and_(
            SearchChunk.user_id == user_id,
            SearchChunk.source_type == source_type,
            SearchChunk.source_id == cast(id_column, String),
            SearchChunk.model == model,
        ),
    )


async def collect_mail(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, model: str, limit: int
) -> list[Document]:
    statement = _join_chunk(
        select(MailMessage, RawItem).join(
            RawItem,
            and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
        ),
        "mail",
        user_id,
        MailMessage.id,
        model,
    )
    rows = (
        await session.execute(
            statement.where(
                MailMessage.user_id == user_id,
                RawItem.sensitivity < 3,
                SearchChunk.source_id.is_(None),
            )
            .order_by(MailMessage.created_at.desc())
            .limit(limit)
        )
    ).all()
    found: list[Document] = []
    for message, raw in rows:
        record = MailRecord.model_validate_json(
            encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
        )
        # An unreadable mail gets an empty entry, so it is not collected again every round;
        # the search skips mails without text.
        text = "" if record.unreadable else f"Von: {record.sender or ''}. {record.text}"
        found.append(
            to_chunk(
                source_type="mail",
                source_id=str(message.id),
                sensitivity=raw.sensitivity,
                occurred_at=message.sent_at or message.created_at,
                title="(nicht lesbar)" if record.unreadable else record.subject or "(ohne Betreff)",
                text=text,
            )
        )
    return found


async def collect_news(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, model: str, limit: int
) -> list[Document]:
    statement = _join_chunk(select(NewsArticle), "news", user_id, NewsArticle.id, model)
    rows = await session.scalars(
        statement.where(NewsArticle.user_id == user_id, SearchChunk.source_id.is_(None))
        .order_by(NewsArticle.published_at.desc())
        .limit(limit)
    )
    return [
        to_chunk(
            source_type="news",
            source_id=str(article.id),
            sensitivity=1,
            occurred_at=article.published_at,
            title=article.title,
            text=f"{article.source_name}. {article.summary or ''}",
        )
        for article in rows
    ]


async def collect_calendar(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, model: str, limit: int
) -> list[Document]:
    statement = _join_chunk(select(CalendarEvent), "calendar", user_id, CalendarEvent.id, model)
    rows = await session.scalars(
        statement.where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.deleted_at.is_(None),
            or_(*_missing_or_stale(CalendarEvent.updated_at)),
        )
        .order_by(CalendarEvent.updated_at.desc())
        .limit(limit)
    )
    found: list[Document] = []
    for row in rows:
        entry = CalendarEntry.model_validate_json(encryptor.decrypt(user_id, 2, row.details))
        # Canceled appointments stay findable ("fell aus"), marked in the title; skipping them
        # would leave them without a chunk and collect them again in every round.
        title = f"Abgesagt: {entry.title}" if entry.status == "canceled" else entry.title
        found.append(
            to_chunk(
                source_type="calendar",
                source_id=str(row.id),
                sensitivity=2,
                occurred_at=row.starts_at,
                title=title,
                text=f"{entry.location or ''}. {entry.notes or ''}",
            )
        )
    return found


async def collect_briefings(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, model: str, limit: int
) -> list[Document]:
    statement = _join_chunk(select(Briefing), "briefing", user_id, Briefing.id, model)
    rows = await session.scalars(
        statement.where(
            Briefing.user_id == user_id,
            or_(*_missing_or_stale(func.coalesce(Briefing.updated_at, Briefing.generated_at))),
        )
        .order_by(Briefing.generated_at.desc())
        .limit(limit)
    )
    found: list[Document] = []
    for row in rows:
        # Only ``content`` (level 2); the health part (level 3) is never read here.
        content = briefing_module._read_content(encryptor, user_id, row.content)  # noqa: SLF001
        parts = [content.overview or ""]
        for section in content.sections:
            parts.append(f"{section.title}: {section.summary or ''}")
            parts += [f"{item.text} {item.detail or ''}" for item in section.items]
        title = f"{BRIEFING_NAMES.get(row.kind, 'Briefing')} {row.briefing_date.isoformat()}"
        found.append(
            to_chunk(
                source_type="briefing",
                source_id=str(row.id),
                sensitivity=2,
                occurred_at=row.generated_at,
                title=title,
                text=" ".join(parts),
            )
        )
    return found


async def collect_entities(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, model: str, limit: int
) -> list[Document]:
    statement = _join_chunk(select(KgEntity), "entity", user_id, KgEntity.id, model)
    rows = await session.scalars(
        statement.where(
            KgEntity.user_id == user_id,
            KgEntity.state == "active",
            or_(*_missing_or_stale(KgEntity.last_seen_at)),
        )
        .order_by(KgEntity.last_seen_at.desc())
        .limit(limit)
    )
    found: list[Document] = []
    for row in rows:
        body = _decrypt_entity(encryptor, user_id, row.payload)
        details = [*body.aliases, *body.emails, body.day.isoformat() if body.day else ""]
        found.append(
            to_chunk(
                source_type="entity",
                source_id=str(row.id),
                sensitivity=2,
                occurred_at=row.last_seen_at,
                title=body.name,
                text=f"{row.kind}. {' '.join(d for d in details if d)}",
            )
        )
    return found


Collector = Callable[..., Awaitable[list[Document]]]
COLLECTORS: dict[str, Collector] = {
    "mail": collect_mail,
    "news": collect_news,
    "calendar": collect_calendar,
    "briefing": collect_briefings,
    "entity": collect_entities,
}


# --- Writing and deleting ----------------------------------------------------------------


async def store_documents(
    session: AsyncSession,
    encryptor: Encryptor,
    embedder: Embedder,
    *,
    user_id: int,
    documents: list[Document],
) -> int:
    """Embeds and stores documents (upsert). Unchanged documents are not embedded again."""
    if not documents:
        return 0
    existing = {
        (row.source_type, row.source_id): (row.content_hash, row.model)
        for row in await session.execute(
            select(
                SearchChunk.source_type,
                SearchChunk.source_id,
                SearchChunk.content_hash,
                SearchChunk.model,
            ).where(
                SearchChunk.user_id == user_id,
                or_(
                    *[
                        and_(
                            SearchChunk.source_type == d.source_type,
                            SearchChunk.source_id == d.source_id,
                        )
                        for d in documents
                    ]
                ),
            )
        )
    }
    todo = [
        d
        for d in documents
        if existing.get((d.source_type, d.source_id)) != (d.content_hash, embedder.name)
    ]
    # Unchanged text of a changed source (e.g. only the time of an appointment moved): no new
    # embedding, but the entry counts as checked, so it is not collected again.
    unchanged = [d for d in documents if d not in todo]
    if unchanged:
        await session.execute(
            update(SearchChunk)
            .where(
                SearchChunk.user_id == user_id,
                or_(
                    *[
                        and_(
                            SearchChunk.source_type == d.source_type,
                            SearchChunk.source_id == d.source_id,
                        )
                        for d in unchanged
                    ]
                ),
            )
            .values(
                indexed_at=func.now(),
                occurred_at=case(
                    *[
                        (
                            and_(
                                SearchChunk.source_type == d.source_type,
                                SearchChunk.source_id == d.source_id,
                            ),
                            d.occurred_at,
                        )
                        for d in unchanged
                    ],
                    else_=SearchChunk.occurred_at,
                ),
            )
        )
    stored = 0
    for start in range(0, len(todo), BATCH_SIZE):
        batch = todo[start : start + BATCH_SIZE]
        vectors = await embed_async(embedder, [d.embedding_input for d in batch], "passage")
        for document, vector in zip(batch, vectors, strict=True):
            body = ChunkBody(title=document.title, text=document.text)
            payload = encryptor.encrypt(
                user_id, PAYLOAD_LEVEL, body.model_dump_json().encode(), purpose=PURPOSE
            )
            values = {
                "user_id": user_id,
                "source_type": document.source_type,
                "source_id": document.source_id,
                "sensitivity": document.sensitivity,
                "occurred_at": document.occurred_at,
                "content_hash": document.content_hash,
                "model": embedder.name,
                "embedding": vector,
                "payload": payload,
            }
            statement = insert(SearchChunk).values(**values)
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["user_id", "source_type", "source_id"],
                    set_={
                        k: v
                        for k, v in values.items()
                        if k not in ("user_id", "source_type", "source_id")
                    }
                    | {"indexed_at": statement.excluded.indexed_at},
                )
            )
            stored += 1
    return stored


async def prune(session: AsyncSession, *, user_id: int) -> int:
    """Deletes chunks whose source is gone (deleted, expired, muted). Returns the count."""
    sources: dict[str, ColumnElement[bool]] = {
        "mail": exists().where(
            MailMessage.user_id == SearchChunk.user_id,
            cast(MailMessage.id, String) == SearchChunk.source_id,
        ),
        "news": exists().where(
            NewsArticle.user_id == SearchChunk.user_id,
            cast(NewsArticle.id, String) == SearchChunk.source_id,
        ),
        "calendar": exists().where(
            CalendarEvent.user_id == SearchChunk.user_id,
            cast(CalendarEvent.id, String) == SearchChunk.source_id,
            CalendarEvent.deleted_at.is_(None),
        ),
        "briefing": exists().where(
            Briefing.user_id == SearchChunk.user_id,
            cast(Briefing.id, String) == SearchChunk.source_id,
        ),
        "entity": exists().where(
            KgEntity.user_id == SearchChunk.user_id,
            cast(KgEntity.id, String) == SearchChunk.source_id,
            KgEntity.state == "active",
        ),
    }
    removed = 0
    for source_type, condition in sources.items():
        result = await session.execute(
            delete(SearchChunk).where(
                SearchChunk.user_id == user_id,
                SearchChunk.source_type == source_type,
                ~condition,
            )
        )
        removed += int(result.rowcount or 0)  # type: ignore[attr-defined]
    return removed


# --- Run ---------------------------------------------------------------------------------


@dataclass
class RunResult:
    indexed: int = 0
    removed: int = 0
    error: str | None = None


async def run_once(
    factory: async_sessionmaker[AsyncSession],
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    embedder: Embedder | None = None,
) -> RunResult:
    """One indexing run for one user. A failure is reported to the self monitoring with a fixed
    text (never content); what was not indexed waits for the next run."""
    result = RunResult()
    try:
        embedder = embedder or get_embedder(settings)
        async with factory() as session:
            result.removed = await prune(session, user_id=user_id)
            await session.commit()
        for _ in range(MAX_ROUNDS):
            round_total = 0
            for collect in COLLECTORS.values():
                async with factory() as session:
                    found = await collect(
                        session, encryptor, user_id=user_id, model=embedder.name, limit=ROUND_SIZE
                    )
                    stored = await store_documents(
                        session, encryptor, embedder, user_id=user_id, documents=found
                    )
                    await session.commit()
                round_total += stored
                result.indexed += stored
            if round_total == 0:
                break
    except EmbedderUnavailable as exc:
        result.error = f"search: Einbettungsmodell nicht verfügbar ({exc})"
        logger.error("search for user %s: embedding model unavailable", user_id)
    except Exception as exc:  # noqa: BLE001 - reported, the next run continues
        result.error = f"search: Lauf fehlgeschlagen ({type(exc).__name__})"
        logger.error("search for user %s failed: %s", user_id, type(exc).__name__)
    async with factory() as session:
        await ensure_source(session, user_id=user_id, source_key=SOURCE_KEY)
        if result.error is None:
            await report_success(session, user_id=user_id, source_key=SOURCE_KEY)
        else:
            await report_failure(
                session, user_id=user_id, source_key=SOURCE_KEY, error=result.error
            )
        await session.commit()
    return result


def describe(result: RunResult) -> str:
    return json.dumps({"indexed": result.indexed, "removed": result.removed})
