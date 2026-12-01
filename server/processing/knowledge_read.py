"""Reading the knowledge base for the app: "what does VANTA know about X" (docs/WISSENSBASIS.md).

Level 2: names and contexts are decrypted here and only handed to the verified device.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import KgEntity, KgLink, KgLinkEntity, KgMention, KgSuggestion
from server.processing.knowledge import (
    LEVEL,
    PURPOSE,
    EntityBody,
    decrypt_mention,
    fold,
    salience,
)
from server.processing.knowledge_links import LinkBody

MAX_MENTIONS = 50
MAX_RELATED = 20


@dataclass(frozen=True)
class EntitySummary:
    id: uuid.UUID
    kind: str
    name: str
    state: str
    mentions: int
    last_seen_at: datetime
    weight: float


@dataclass(frozen=True)
class MentionInfo:
    source_type: str
    relation: str
    seen_at: datetime
    surface: str
    context: str


@dataclass(frozen=True)
class LinkInfo:
    id: uuid.UUID
    rule: str
    reason: str
    expires_on: date


@dataclass(frozen=True)
class Related:
    id: uuid.UUID
    kind: str
    name: str
    shared: int


@dataclass(frozen=True)
class SuggestionInfo:
    id: uuid.UUID
    score: float
    first: EntitySummary
    second: EntitySummary


@dataclass(frozen=True)
class EntityDetail:
    summary: EntitySummary
    aliases: list[str]
    emails: list[str]
    day: date | None
    mentions: list[MentionInfo]
    links: list[LinkInfo]
    related: list[Related]
    suggestions: list[SuggestionInfo]


def _body(encryptor: Encryptor, user_id: int, row: KgEntity) -> EntityBody:
    return EntityBody.model_validate_json(
        encryptor.decrypt(user_id, LEVEL, row.payload, purpose=PURPOSE)
    )


async def _times(
    session: AsyncSession, user_id: int, ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[datetime]]:
    found: dict[uuid.UUID, list[datetime]] = {}
    if not ids:
        return found
    rows = await session.execute(
        select(KgMention.entity_id, KgMention.seen_at).where(
            KgMention.user_id == user_id, KgMention.entity_id.in_(ids)
        )
    )
    for entity_id, seen_at in rows:
        found.setdefault(entity_id, []).append(seen_at)
    return found


async def _summaries(
    session: AsyncSession,
    encryptor: Encryptor,
    user_id: int,
    rows: list[KgEntity],
    *,
    now: datetime,
    half_life_days: float,
) -> list[EntitySummary]:
    times = await _times(session, user_id, [r.id for r in rows])
    return [
        EntitySummary(
            id=r.id,
            kind=r.kind,
            name=_body(encryptor, user_id, r).name,
            state=r.state,
            mentions=len(times.get(r.id, [])),
            last_seen_at=r.last_seen_at,
            weight=round(salience(times.get(r.id, []), now=now, half_life_days=half_life_days), 3),
        )
        for r in rows
    ]


def _matches(body: EntityBody, wanted: str) -> bool:
    return any(wanted in fold(s) for s in [*body.spellings(), *body.emails])


async def list_entities(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    now: datetime,
    half_life_days: float,
    query: str = "",
    kind: str | None = None,
    limit: int = 50,
) -> list[EntitySummary]:
    """Entities of the user (deleted ones are not listed), heaviest first. ``query`` matches
    every spelling and address, accents and case ignored."""
    stmt = select(KgEntity).where(KgEntity.user_id == user_id, KgEntity.state != "deleted")
    if kind is not None:
        stmt = stmt.where(KgEntity.kind == kind)
    rows = list((await session.scalars(stmt.order_by(KgEntity.last_seen_at.desc()))).all())
    wanted = fold(query)
    if wanted:
        rows = [r for r in rows if _matches(_body(encryptor, user_id, r), wanted)]
    summaries = await _summaries(
        session, encryptor, user_id, rows, now=now, half_life_days=half_life_days
    )
    summaries.sort(key=lambda s: (-s.weight, s.name.lower()))
    return summaries[:limit]


async def describe_entity(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    entity_id: uuid.UUID,
    now: datetime,
    half_life_days: float,
) -> EntityDetail | None:
    """Everything known about one entity, or ``None`` (foreign, unknown or deleted)."""
    row = await session.scalar(
        select(KgEntity).where(
            KgEntity.user_id == user_id, KgEntity.id == entity_id, KgEntity.state != "deleted"
        )
    )
    if row is None:
        return None
    body = _body(encryptor, user_id, row)
    summary = (
        await _summaries(session, encryptor, user_id, [row], now=now, half_life_days=half_life_days)
    )[0]
    mention_rows = (
        await session.scalars(
            select(KgMention)
            .where(KgMention.user_id == user_id, KgMention.entity_id == entity_id)
            .order_by(KgMention.seen_at.desc())
            .limit(MAX_MENTIONS)
        )
    ).all()
    mentions = []
    for m in mention_rows:
        text = decrypt_mention(encryptor, user_id, m.payload)
        mentions.append(
            MentionInfo(m.source_type, m.relation, m.seen_at, text.surface, text.context)
        )

    link_rows = (
        await session.scalars(
            select(KgLink)
            .join(
                KgLinkEntity,
                (KgLinkEntity.user_id == KgLink.user_id) & (KgLinkEntity.link_id == KgLink.id),
            )
            .where(KgLink.user_id == user_id, KgLinkEntity.entity_id == entity_id)
            .order_by(KgLink.expires_on)
        )
    ).all()
    links = [
        LinkInfo(
            link.id,
            link.rule,
            LinkBody.model_validate_json(
                encryptor.decrypt(user_id, LEVEL, link.payload, purpose=PURPOSE)
            ).reason,
            link.expires_on,
        )
        for link in link_rows
    ]

    # Related: other entities that occur in the same items.
    sources = select(KgMention.source_type, KgMention.source_id).where(
        KgMention.user_id == user_id, KgMention.entity_id == entity_id
    )
    shared_rows = (
        await session.execute(
            select(KgMention.entity_id, func.count(func.distinct(KgMention.source_id)))
            .where(
                KgMention.user_id == user_id,
                KgMention.entity_id != entity_id,
                tuple_(KgMention.source_type, KgMention.source_id).in_(sources),
            )
            .group_by(KgMention.entity_id)
            .order_by(func.count(func.distinct(KgMention.source_id)).desc())
            .limit(MAX_RELATED)
        )
    ).all()
    related: list[Related] = []
    if shared_rows:
        others = {
            o.id: o
            for o in (
                await session.scalars(
                    select(KgEntity).where(
                        KgEntity.user_id == user_id,
                        KgEntity.id.in_([r[0] for r in shared_rows]),
                        KgEntity.state == "active",
                    )
                )
            ).all()
        }
        for other_id, count in shared_rows:
            other = others.get(other_id)
            if other is not None:
                related.append(
                    Related(other.id, other.kind, _body(encryptor, user_id, other).name, count)
                )

    return EntityDetail(
        summary=summary,
        aliases=body.aliases,
        emails=body.emails,
        day=body.day,
        mentions=mentions,
        links=links,
        related=related,
        suggestions=await list_suggestions(
            session,
            encryptor,
            user_id=user_id,
            now=now,
            half_life_days=half_life_days,
            entity_id=entity_id,
        ),
    )


async def list_suggestions(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    now: datetime,
    half_life_days: float,
    entity_id: uuid.UUID | None = None,
) -> list[SuggestionInfo]:
    stmt = select(KgSuggestion).where(KgSuggestion.user_id == user_id, KgSuggestion.state == "open")
    if entity_id is not None:
        stmt = stmt.where(
            or_(KgSuggestion.entity_a == entity_id, KgSuggestion.entity_b == entity_id)
        )
    rows = (await session.scalars(stmt.order_by(KgSuggestion.score.desc()).limit(50))).all()
    ids = {i for r in rows for i in (r.entity_a, r.entity_b)}
    entity_rows = (
        (
            await session.scalars(
                select(KgEntity).where(
                    KgEntity.user_id == user_id,
                    KgEntity.id.in_(ids),
                    KgEntity.state != "deleted",
                )
            )
        ).all()
        if ids
        else []
    )
    summaries = {
        s.id: s
        for s in await _summaries(
            session, encryptor, user_id, list(entity_rows), now=now, half_life_days=half_life_days
        )
    }
    return [
        SuggestionInfo(r.id, r.score, summaries[r.entity_a], summaries[r.entity_b])
        for r in rows
        if r.entity_a in summaries and r.entity_b in summaries
    ]
