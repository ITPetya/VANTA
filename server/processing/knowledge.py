"""Knowledge base: entities, mentions and their merging (see docs/WISSENSBASIS.md).

Entities (person, place, organization, topic, event) are found in all sources and stored once
per user, with every place they occur (mention). The same person written in different ways
("Max Mustermann", "M. Mustermann", a mail address) becomes one entity.

Resolution, from certain to uncertain:

1. Mail address (persons) or the same normalized name or spelling: the same entity.
2. Person with the same family name and a first name that is an initial of the other one
   ("M. Mustermann"): the same entity if there is exactly one candidate, else a suggestion.
3. Similarity of a local text embedding (character trigrams): for places, organizations and
   topics a very high value merges, every lower value that is still high is only a
   *suggestion* the user decides on. Persons and events never merge by similarity alone.

Why this embedding: it runs locally (nothing leaves the server, so level 2 content is safe),
costs no quota or money, needs no new dependency, and is deterministic, so a repeated run gives
the same result. Spellings of names differ in letters, not in meaning, so a trigram vector is
enough for this task. With the few thousand entities of one user the comparison is done in
memory; a pgvector index and a semantic model can replace ``embed`` later without changing the
rest (``embed`` is the only place).

Rules:

* Everything personal (names, spellings, addresses) is encrypted (level 2). Level 3 never
  takes part: ``Mention`` of level 3 is refused.
* Rejected pairs ("never merge") are respected, also after a restart.
* ``muted`` entities are kept but never used for links; ``deleted`` entities are tombstones
  (names only), so the recognition does not create them again.
* A repeated run changes nothing (unique keys, ``ON CONFLICT DO NOTHING``).
"""

import hashlib
import math
import re
import unicodedata
import uuid
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from email.utils import parseaddr
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from server.crypto import Encryptor
from server.db.models import (
    KgEntity,
    KgLink,
    KgLinkEntity,
    KgMention,
    KgProcessed,
    KgSuggestion,
)

PURPOSE = "knowledge"
LEVEL = 2
# Version of the recognition. Raise it to read all items again (mentions are unique, so this
# adds, never duplicates).
VERSION = 1

Kind = Literal["person", "place", "organization", "topic", "event"]
SourceType = Literal["mail", "news", "calendar", "untis"]

MAX_NAME = 150
MAX_ALIASES = 30
MAX_EMAILS = 10
MAX_CONTEXT = 160

# Similarity (cosine of the trigram vectors) from which two spellings count as the same
# (places, organizations, topics) and from which a merge is only suggested.
AUTO_SIMILARITY = 0.93
SUGGEST_SIMILARITY = 0.8
EMBED_DIMENSIONS = 256

_TITLES = frozenset({"dr", "prof", "herr", "frau", "hr", "fr", "mr", "mrs", "ms", "mag", "dipl"})


# --- Text normalization (pure) -----------------------------------------------------------


def fold(text: str) -> str:
    """Comparison form: lower case, no accents, only letters, digits and single blanks."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^0-9a-z@.]+", " ", plain).replace(".", " ").split())


def clean_name(text: str) -> str:
    return " ".join(text.split())[:MAX_NAME].strip()


def person_tokens(name: str) -> list[str]:
    """Folded name parts without titles; "Mustermann, Max" is read as "Max Mustermann"."""
    if "," in name:
        last, _, first = name.partition(",")
        name = f"{first} {last}"
    return [t for t in fold(name).split() if t not in _TITLES and "@" not in t]


def split_address(value: str) -> tuple[str | None, str | None]:
    """``"Max Mustermann <max@example.test>"`` to (name, address). Either may be missing."""
    name, address = parseaddr(value)
    address = address.strip().lower()
    email = address if "@" in address and len(address) <= 200 else None
    cleaned = clean_name(name.strip("\"' "))
    if not email and "@" not in value and value.strip():
        cleaned = clean_name(value.strip("\"' "))
    return (cleaned or None), email


def embed(text: str) -> list[float]:
    """Local embedding: hashed character trigrams, length one. Deterministic (CRC32), so the
    same text gives the same vector in every run and process."""
    padded = f"  {fold(text)} "
    vector = [0.0] * EMBED_DIMENSIONS
    for i in range(len(padded) - 2):
        vector[zlib.crc32(padded[i : i + 3].encode()) % EMBED_DIMENSIONS] += 1.0
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector] if norm else vector


def similarity(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


# --- Model -------------------------------------------------------------------------------


class EntityBody(BaseModel):
    """Encrypted content of ``kg_entities.payload``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_NAME)
    aliases: list[str] = Field(default_factory=list, max_length=MAX_ALIASES)
    emails: list[str] = Field(default_factory=list, max_length=MAX_EMAILS)
    # Events: the day the event is on.
    day: date | None = None

    def spellings(self) -> list[str]:
        return [self.name, *self.aliases]


class MentionBody(BaseModel):
    """Encrypted content of ``kg_mentions.payload``: the spelling as written and where."""

    model_config = ConfigDict(extra="forbid")

    surface: str = Field(max_length=MAX_NAME)
    context: str = Field(default="", max_length=MAX_CONTEXT)


@dataclass(frozen=True)
class Mention:
    """One recognized occurrence, before it is assigned to an entity."""

    kind: Kind
    name: str
    relation: str
    source_type: SourceType
    source_id: str
    seen_at: datetime
    sensitivity: int
    email: str | None = None
    occurs_on: date | None = None
    context: str = ""


@dataclass(frozen=True)
class SourceBatch:
    """All mentions of one item. ``replace``: the item can change (calendar, timetable), so
    older mentions of it are dropped first."""

    source_type: SourceType
    source_id: str
    mentions: tuple[Mention, ...]
    replace: bool = False
    # What is recorded as "read" (default: the item id). Changing items add their revision.
    marker: str = ""


@dataclass
class EntityView:
    id: uuid.UUID
    kind: str
    state: str
    body: EntityBody
    first_seen_at: datetime
    last_seen_at: datetime
    vector: list[float] = field(default_factory=list)
    is_new: bool = False
    dirty: bool = False

    def refresh_vector(self) -> None:
        self.vector = embed(_embed_text(self))

    def has_email(self, email: str) -> bool:
        return email in self.body.emails

    def folded(self) -> set[str]:
        return {fold(s) for s in self.body.spellings() if fold(s)}


def _embed_name(name: str) -> str:
    """An address is compared by its local part ("max.mustermann" reads like a name)."""
    if "@" in name:
        return name.partition("@")[0].replace(".", " ").replace("_", " ").replace("-", " ")
    return name


def _embed_text(entity: EntityView) -> str:
    return _embed_name(entity.body.name)


# --- Resolution (pure) -------------------------------------------------------------------


@dataclass
class Resolution:
    """Outcome for one mention: the entities it belongs to for certain (usually one; several
    when a mention proves that two entities are the same) and uncertain candidates."""

    certain: list[EntityView] = field(default_factory=list)
    suggested: list[tuple[EntityView, float]] = field(default_factory=list)


def _initial_match(a: list[str], b: list[str]) -> bool:
    """Same family name, first names equal or one is the initial of the other, at least one
    side has a first name. "m mustermann" matches "max mustermann"; "max mustermann" and
    "maria mustermann" do not."""
    if len(a) < 2 or len(b) < 2 or a[-1] != b[-1]:
        return False
    x, y = a[0], b[0]
    if x == y:
        return True
    short, long = (x, y) if len(x) <= len(y) else (y, x)
    return len(short) == 1 and long.startswith(short)


def _pair(a: uuid.UUID, b: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return (a, b) if str(a) < str(b) else (b, a)


def resolve(
    mention: Mention,
    entities: Iterable[EntityView],
    rejected: frozenset[tuple[uuid.UUID, uuid.UUID]] = frozenset(),
) -> Resolution:
    """Find the entities a mention belongs to. Pure: nothing is written."""
    candidates = [e for e in entities if e.kind == mention.kind]
    result = Resolution()
    name = clean_name(mention.name)
    folded = fold(name)
    for entity in candidates:
        if mention.email and entity.has_email(mention.email):
            result.certain.append(entity)
        elif (
            folded
            and folded in entity.folded()
            and _same_day(mention.occurs_on, entity.body.day, strict=mention.kind == "event")
        ):
            result.certain.append(entity)
    if result.certain:
        return result

    taken = {e.id for e in result.certain}
    mention_tokens = person_tokens(name) if mention.kind == "person" else []
    initial_hits = [
        e
        for e in candidates
        if mention.kind == "person"
        and any(_initial_match(mention_tokens, person_tokens(s)) for s in e.body.spellings())
        and _ok(e, result, rejected)
    ]
    if len(initial_hits) == 1:
        result.certain.append(initial_hits[0])
        return result
    for entity in initial_hits:
        result.suggested.append((entity, 0.9))
    taken |= {e.id for e in initial_hits}

    if not folded and not mention.email:
        return result
    vector = embed(_embed_name(name or (mention.email or "")))
    scored = sorted(
        (
            (similarity(vector, e.vector or embed(_embed_text(e))), e)
            for e in candidates
            if e.id not in taken
            and _same_day(mention.occurs_on, entity_day(e), strict=mention.kind == "event")
        ),
        key=lambda pair: -pair[0],
    )
    if scored and _ok(scored[0][1], result, rejected):
        score, best = scored[0]
        if score >= AUTO_SIMILARITY and mention.kind in ("place", "organization", "topic"):
            result.certain.append(best)
        elif score >= SUGGEST_SIMILARITY:
            result.suggested.append((best, round(score, 3)))
    return result


def entity_day(entity: EntityView) -> date | None:
    return entity.body.day


def _same_day(a: date | None, b: date | None, *, strict: bool) -> bool:
    """Events on two different days are two events. Without a date on one side, only a
    non-strict (non event) comparison may pass."""
    if not strict:
        return True
    return a == b


def _ok(
    entity: EntityView, result: Resolution, rejected: frozenset[tuple[uuid.UUID, uuid.UUID]]
) -> bool:
    """A pair the user separated is never offered or merged again."""
    return all(_pair(entity.id, other.id) not in rejected for other in result.certain)


# --- Writing -----------------------------------------------------------------------------


def _encrypt(encryptor: Encryptor, user_id: int, body: BaseModel) -> bytes:
    return encryptor.encrypt(user_id, LEVEL, body.model_dump_json().encode(), purpose=PURPOSE)


def _decrypt_entity(encryptor: Encryptor, user_id: int, blob: bytes) -> EntityBody:
    return EntityBody.model_validate_json(encryptor.decrypt(user_id, LEVEL, blob, purpose=PURPOSE))


def decrypt_mention(encryptor: Encryptor, user_id: int, blob: bytes) -> MentionBody:
    return MentionBody.model_validate_json(encryptor.decrypt(user_id, LEVEL, blob, purpose=PURPOSE))


async def load_entities(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> dict[uuid.UUID, EntityView]:
    rows = await session.scalars(select(KgEntity).where(KgEntity.user_id == user_id))
    views: dict[uuid.UUID, EntityView] = {}
    for row in rows:
        view = EntityView(
            id=row.id,
            kind=row.kind,
            state=row.state,
            body=_decrypt_entity(encryptor, user_id, row.payload),
            first_seen_at=row.first_seen_at,
            last_seen_at=row.last_seen_at,
        )
        view.refresh_vector()
        views[row.id] = view
    return views


async def load_rejected(
    session: AsyncSession, *, user_id: int
) -> frozenset[tuple[uuid.UUID, uuid.UUID]]:
    rows = await session.execute(
        select(KgSuggestion.entity_a, KgSuggestion.entity_b).where(
            KgSuggestion.user_id == user_id, KgSuggestion.state == "rejected"
        )
    )
    return frozenset(_pair(a, b) for a, b in rows)


def _add_spelling(body: EntityBody, name: str) -> bool:
    cleaned = clean_name(name)
    if not cleaned or fold(cleaned) in {fold(s) for s in body.spellings()}:
        return False
    if len(body.aliases) >= MAX_ALIASES:
        return False
    body.aliases.append(cleaned)
    return True


def _absorb(entity: EntityView, mention: Mention) -> None:
    """Add what the mention knows to the entity (spelling, address, time)."""
    body = entity.body
    changed = _add_spelling(body, mention.name) if mention.name else False
    if mention.email and mention.email not in body.emails and len(body.emails) < MAX_EMAILS:
        body.emails.append(mention.email)
        changed = True
    if mention.occurs_on is not None and body.day is None:
        body.day = mention.occurs_on
        changed = True
    if mention.seen_at > entity.last_seen_at:
        entity.last_seen_at = mention.seen_at
        changed = True
    if mention.seen_at < entity.first_seen_at:
        entity.first_seen_at = mention.seen_at
        changed = True
    if changed:
        entity.dirty = True
        entity.refresh_vector()


def _merge_into(keep: EntityView, drop: EntityView) -> None:
    """Merge the content of ``drop`` into ``keep`` (database rows are moved by the caller)."""
    for spelling in drop.body.spellings():
        _add_spelling(keep.body, spelling)
    for email in drop.body.emails:
        if email not in keep.body.emails and len(keep.body.emails) < MAX_EMAILS:
            keep.body.emails.append(email)
    keep.body.day = keep.body.day or drop.body.day
    keep.first_seen_at = min(keep.first_seen_at, drop.first_seen_at)
    keep.last_seen_at = max(keep.last_seen_at, drop.last_seen_at)
    if drop.state == "muted" and keep.state == "active":
        keep.state = "muted"
    keep.dirty = True
    keep.refresh_vector()


async def move_entity_rows(
    session: AsyncSession, *, user_id: int, keep: uuid.UUID, drop: uuid.UUID
) -> None:
    """Move mentions and link references of ``drop`` to ``keep``, then delete ``drop``
    (suggestions of it go with it). Rows that would exist twice are dropped."""
    tables: tuple[tuple[Any, tuple[str, ...]], ...] = (
        (KgMention, ("source_type", "source_id", "relation")),
        (KgLinkEntity, ("link_id",)),
    )
    for model, key_columns in tables:
        twin = aliased(model)
        clash = exists().where(
            twin.user_id == user_id,
            twin.entity_id == keep,
            *(getattr(twin, c) == getattr(model, c) for c in key_columns),
        )
        await session.execute(
            delete(model).where(model.user_id == user_id, model.entity_id == drop, clash)
        )
        await session.execute(
            update(model)
            .where(model.user_id == user_id, model.entity_id == drop)
            .values(entity_id=keep)
        )
    await session.execute(delete(KgEntity).where(KgEntity.user_id == user_id, KgEntity.id == drop))


@dataclass
class BatchResult:
    sources: int = 0
    mentions: int = 0
    entities_created: int = 0
    merged: int = 0
    suggested: int = 0
    skipped_level3: int = 0


class _Redirect:
    """Union of entities merged during one batch (follows chains)."""

    def __init__(self) -> None:
        self._to: dict[uuid.UUID, uuid.UUID] = {}

    def add(self, drop: uuid.UUID, keep: uuid.UUID) -> None:
        self._to[drop] = keep

    def get(self, entity_id: uuid.UUID) -> uuid.UUID:
        while entity_id in self._to:
            entity_id = self._to[entity_id]
        return entity_id

    def items(self) -> list[tuple[uuid.UUID, uuid.UUID]]:
        return [(d, self.get(d)) for d in self._to]


def _new_entity(mention: Mention) -> EntityView:
    name = clean_name(mention.name) or (mention.email or "")
    body = EntityBody(
        name=name,
        emails=[mention.email] if mention.email else [],
        day=mention.occurs_on,
    )
    entity = EntityView(
        id=uuid.uuid4(),
        kind=mention.kind,
        state="active",
        body=body,
        first_seen_at=mention.seen_at,
        last_seen_at=mention.seen_at,
        is_new=True,
        dirty=True,
    )
    entity.refresh_vector()
    return entity


async def process_batches(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    batches: Sequence[SourceBatch],
) -> BatchResult:
    """Assign the mentions of the given items to entities and store everything.

    The caller commits. Items of level 3 are refused (they are skipped and counted, never
    stored). A repeated call with the same items changes nothing.
    """
    result = BatchResult()
    entities = await load_entities(session, encryptor, user_id=user_id)
    rejected = await load_rejected(session, user_id=user_id)
    redirect = _Redirect()
    suggestions: dict[tuple[uuid.UUID, uuid.UUID], float] = {}
    rows: list[tuple[Mention, uuid.UUID]] = []

    for batch in batches:
        if any(m.sensitivity >= 3 for m in batch.mentions):
            result.skipped_level3 += 1
            continue
        result.sources += 1
        for mention in batch.mentions:
            if not clean_name(mention.name) and not mention.email:
                continue
            outcome = resolve(mention, entities.values(), rejected)
            certain = list({e.id: e for e in outcome.certain}.values())
            if any(e.state == "deleted" for e in certain):
                # The user deleted this entity: it does not come back.
                continue
            if not certain:
                entity = _new_entity(mention)
                entities[entity.id] = entity
                result.entities_created += 1
                certain = [entity]
                for other, score in outcome.suggested:
                    if other.state != "deleted":
                        suggestions[_pair(entity.id, other.id)] = score
            keep = certain[0]
            for other in certain[1:]:
                if _pair(keep.id, other.id) in rejected:
                    continue
                # The mention itself proves they are one (an address that goes with a name).
                _merge_into(keep, other)
                redirect.add(other.id, keep.id)
                entities.pop(other.id, None)
                result.merged += 1
            _absorb(keep, mention)
            rows.append((mention, keep.id))
            result.mentions += 1

    # Entities first (mentions and suggestions point at them).
    for entity in entities.values():
        if entity.is_new:
            await session.execute(
                insert(KgEntity).values(
                    user_id=user_id,
                    id=entity.id,
                    kind=entity.kind,
                    state=entity.state,
                    payload=_encrypt(encryptor, user_id, entity.body),
                    first_seen_at=entity.first_seen_at,
                    last_seen_at=entity.last_seen_at,
                )
            )
            entity.is_new = False
            entity.dirty = False
        elif entity.dirty:
            await session.execute(
                update(KgEntity)
                .where(KgEntity.user_id == user_id, KgEntity.id == entity.id)
                .values(
                    state=entity.state,
                    payload=_encrypt(encryptor, user_id, entity.body),
                    first_seen_at=entity.first_seen_at,
                    last_seen_at=entity.last_seen_at,
                )
            )
            entity.dirty = False
    for drop, keep_id in redirect.items():
        await move_entity_rows(session, user_id=user_id, keep=keep_id, drop=drop)

    for batch in batches:
        if batch.replace:
            await session.execute(
                delete(KgMention).where(
                    KgMention.user_id == user_id,
                    KgMention.source_type == batch.source_type,
                    KgMention.source_id == batch.source_id,
                )
            )
    for mention, entity_id in rows:
        await session.execute(
            insert(KgMention)
            .values(
                user_id=user_id,
                id=uuid.uuid4(),
                entity_id=redirect.get(entity_id),
                source_type=mention.source_type,
                source_id=mention.source_id,
                relation=mention.relation,
                seen_at=mention.seen_at,
                occurs_on=mention.occurs_on,
                sensitivity=mention.sensitivity,
                payload=_encrypt(
                    encryptor,
                    user_id,
                    MentionBody(
                        surface=clean_name(mention.name) or (mention.email or ""),
                        context=mention.context[:MAX_CONTEXT],
                    ),
                ),
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "entity_id", "source_type", "source_id", "relation"]
            )
        )
    for (a, b), score in suggestions.items():
        a, b = redirect.get(a), redirect.get(b)
        if a == b or a not in entities or b not in entities:
            continue
        first, second = _pair(a, b)
        inserted = await session.execute(
            insert(KgSuggestion)
            .values(
                user_id=user_id,
                id=uuid.uuid4(),
                entity_a=first,
                entity_b=second,
                score=score,
                state="open",
            )
            .on_conflict_do_nothing(index_elements=["user_id", "entity_a", "entity_b"])
        )
        result.suggested += inserted.rowcount or 0  # type: ignore[attr-defined]
    for batch in batches:
        await session.execute(
            insert(KgProcessed)
            .values(
                user_id=user_id,
                source_type=batch.source_type,
                source_id=batch.marker or batch.source_id,
                version=VERSION,
            )
            .on_conflict_do_nothing()
        )
    return result


# --- User actions ------------------------------------------------------------------------


async def get_entity(
    session: AsyncSession, *, user_id: int, entity_id: uuid.UUID
) -> KgEntity | None:
    """Entity of this user (``None`` for a foreign or unknown id)."""
    return await session.scalar(
        select(KgEntity).where(KgEntity.user_id == user_id, KgEntity.id == entity_id)
    )


async def _drop_links_of(session: AsyncSession, *, user_id: int, entity_id: uuid.UUID) -> None:
    """Links about an entity are no longer wanted (muted or deleted)."""
    link_ids = select(KgLinkEntity.link_id).where(
        KgLinkEntity.user_id == user_id, KgLinkEntity.entity_id == entity_id
    )
    await session.execute(delete(KgLink).where(KgLink.user_id == user_id, KgLink.id.in_(link_ids)))


async def set_state(
    session: AsyncSession, *, user_id: int, entity_id: uuid.UUID, state: Literal["active", "muted"]
) -> bool:
    """Mute or use an entity. Muting also removes its links. ``False``: not found (or deleted)."""
    entity = await get_entity(session, user_id=user_id, entity_id=entity_id)
    if entity is None or entity.state == "deleted":
        return False
    entity.state = state
    if state == "muted":
        await _drop_links_of(session, user_id=user_id, entity_id=entity_id)
    return True


async def delete_entity(session: AsyncSession, *, user_id: int, entity_id: uuid.UUID) -> bool:
    """Delete an entity with its mentions, links and suggestions. A tombstone with the names
    stays so that the recognition does not bring it back; it carries no dates and no context."""
    entity = await get_entity(session, user_id=user_id, entity_id=entity_id)
    if entity is None or entity.state == "deleted":
        return False
    await _drop_links_of(session, user_id=user_id, entity_id=entity_id)
    await session.execute(
        delete(KgMention).where(KgMention.user_id == user_id, KgMention.entity_id == entity_id)
    )
    await session.execute(
        delete(KgSuggestion).where(
            KgSuggestion.user_id == user_id,
            (KgSuggestion.entity_a == entity_id) | (KgSuggestion.entity_b == entity_id),
        )
    )
    entity.state = "deleted"
    return True


class SeparationError(Exception):
    """The spelling is not part of the entity, or it is the only one."""


async def separate(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    entity_id: uuid.UUID,
    spelling: str,
) -> uuid.UUID:
    """Split one spelling (or address) off an entity into a new entity of its own. Mentions
    written that way move along. The two are never merged again."""
    entity = await get_entity(session, user_id=user_id, entity_id=entity_id)
    if entity is None or entity.state == "deleted":
        raise LookupError("entity not found")
    body = _decrypt_entity(encryptor, user_id, entity.payload)
    target = fold(spelling)
    if not target:
        raise SeparationError("empty spelling")
    is_email = "@" in spelling
    new_body = EntityBody(name=clean_name(spelling), day=body.day)
    if is_email:
        address = spelling.strip().lower()
        if address not in body.emails:
            raise SeparationError("unknown address")
        body.emails.remove(address)
        new_body.emails = [address]
    else:
        if target not in {fold(s) for s in body.spellings()}:
            raise SeparationError("unknown spelling")
        remaining = [s for s in body.spellings() if fold(s) != target]
        if not remaining:
            raise SeparationError("only spelling")
        body.name, body.aliases = remaining[0], remaining[1:]
    new_id = uuid.uuid4()
    session.add(
        KgEntity(
            user_id=user_id,
            id=new_id,
            kind=entity.kind,
            state="active",
            payload=_encrypt(encryptor, user_id, new_body),
            first_seen_at=entity.first_seen_at,
            last_seen_at=entity.last_seen_at,
        )
    )
    entity.payload = _encrypt(encryptor, user_id, body)
    await session.flush()
    mentions = await session.scalars(
        select(KgMention).where(KgMention.user_id == user_id, KgMention.entity_id == entity_id)
    )
    for mention in mentions:
        surface = decrypt_mention(encryptor, user_id, mention.payload).surface
        if fold(surface) == target or (is_email and surface.strip().lower() == spelling.lower()):
            mention.entity_id = new_id
    first, second = _pair(entity_id, new_id)
    session.add(
        KgSuggestion(
            user_id=user_id,
            id=uuid.uuid4(),
            entity_a=first,
            entity_b=second,
            score=0.0,
            state="rejected",
        )
    )
    return new_id


async def decide_suggestion(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    suggestion_id: uuid.UUID,
    merge: bool,
) -> bool:
    """Merge the two entities of an open suggestion, or reject it for good. ``False``: not
    found or already decided."""
    row = await session.scalar(
        select(KgSuggestion).where(
            KgSuggestion.user_id == user_id,
            KgSuggestion.id == suggestion_id,
            KgSuggestion.state == "open",
        )
    )
    if row is None:
        return False
    if not merge:
        row.state = "rejected"
        return True
    first = await get_entity(session, user_id=user_id, entity_id=row.entity_a)
    second = await get_entity(session, user_id=user_id, entity_id=row.entity_b)
    if first is None or second is None:
        row.state = "rejected"
        return True
    # The older entity stays.
    keep, drop = (first, second) if first.first_seen_at <= second.first_seen_at else (second, first)
    keep_view = EntityView(
        keep.id,
        keep.kind,
        keep.state,
        _decrypt_entity(encryptor, user_id, keep.payload),
        keep.first_seen_at,
        keep.last_seen_at,
    )
    drop_view = EntityView(
        drop.id,
        drop.kind,
        drop.state,
        _decrypt_entity(encryptor, user_id, drop.payload),
        drop.first_seen_at,
        drop.last_seen_at,
    )
    if drop.state == "deleted":
        # Merging into a tombstone would bring the entity back; the user's delete wins.
        row.state = "rejected"
        return True
    _merge_into(keep_view, drop_view)
    keep.payload = _encrypt(encryptor, user_id, keep_view.body)
    keep.first_seen_at, keep.last_seen_at = keep_view.first_seen_at, keep_view.last_seen_at
    keep.state = keep_view.state
    await session.flush()
    keep_id, drop_id = keep.id, drop.id
    await move_entity_rows(session, user_id=user_id, keep=keep_id, drop=drop_id)
    return True


# --- Reading -----------------------------------------------------------------------------


def salience(seen: Iterable[datetime], *, now: datetime, half_life_days: float) -> float:
    """Weight of an entity: every mention counts 1 and halves every ``half_life_days``."""
    total = 0.0
    for at in seen:
        age = max(0.0, (now - at).total_seconds() / 86400)
        total += 0.5 ** (age / half_life_days)
    return total


async def mention_times(
    session: AsyncSession, *, user_id: int, entity_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[datetime]]:
    rows = await session.execute(
        select(KgMention.entity_id, KgMention.seen_at).where(
            KgMention.user_id == user_id, KgMention.entity_id.in_(list(entity_ids))
        )
    )
    found: dict[uuid.UUID, list[datetime]] = {}
    for entity_id, seen_at in rows:
        found.setdefault(entity_id, []).append(seen_at)
    return found


async def count_entities(session: AsyncSession, *, user_id: int) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(KgEntity).where(KgEntity.user_id == user_id)
        )
        or 0
    )


def link_key(rule: str, *parts: str) -> bytes:
    return hashlib.sha256("|".join((rule, *parts)).encode()).digest()
