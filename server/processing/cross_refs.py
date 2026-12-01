"""Cross references in use: briefing, feed and detail view (docs/WISSENSBASIS.md, part 2).

The links themselves are found and stored by ``knowledge_links``. This module reads them
(own data only, every query filters by the user), ranks them and turns them into

* the briefing section "Zusammenhänge" (at most ``MAX_BRIEFING_LINKS``, each with its reason),
* short hints at the affected briefing items ("betrifft deinen Termin am 05.03.2030"),
* card references for the feed and the list "Hängt zusammen mit" of the detail view.

Level 2 only (names and subjects of mails, articles and appointments). Health data is never
part of a link; it is linked in time and locally in ``context_trends``.

Ranking: every link starts at 1. A person of the important list counts more, a followed topic
or person counts more, and the feedback learns: "useful" on a link of a rule raises all links
of that rule a little, "not_useful" lowers them (``FEEDBACK_STEP`` per rating, capped).
"""

import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.crypto import Encryptor
from server.db.models import Feedback, KgEntity, KgLink, KgLinkEntity
from server.processing import interests
from server.processing.important import load_matcher
from server.processing.knowledge import LEVEL, PURPOSE, EntityBody, fold
from server.processing.knowledge_links import KEEP_AFTER, LinkBody

MAX_BRIEFING_LINKS = 3
MAX_CARD_LINKS = 5
IMPORTANT_BONUS = 1.5
FOLLOWED_BONUS = 1.0
FEEDBACK_STEP = 0.25
FEEDBACK_CAP = 1.0
MAX_HINT_LENGTH = 200

# Item id of a link in the briefing; the feedback of the user arrives under this id.
LINK_ITEM_PATTERN = re.compile(r"^link:([a-z_]{1,24}):[0-9a-f-]{36}$")

# Source type of a link side -> prefix of the card id of the feed.
_CARD_PREFIX = {"mail": "mail", "news": "news", "calendar": "event", "untis": "lesson"}

# Rules that are about a day (hint "am 05.03.2030" is derived from ``expires_on``).
DAY_RULES = frozenset({"mail_event", "untis_event_day", "deadline_full_day"})


@dataclass(frozen=True)
class ItemLink:
    """A stored link with its decrypted reason."""

    id: uuid.UUID
    rule: str
    reason: str
    expires_on: date
    first: tuple[str, str]
    second: tuple[str, str]
    entity_ids: tuple[uuid.UUID, ...]
    score: float = 1.0
    created_at: datetime | None = None
    # Kinds and names of the entities of the link (persons for the detail view).
    entities: tuple[tuple[uuid.UUID, str, str], ...] = field(default=(), compare=False)

    @property
    def day(self) -> date:
        return self.expires_on - KEEP_AFTER

    def card_ids(self) -> list[str]:
        """Card ids of the feed (``mail:...``) of both sides, where there is a card."""
        found: list[str] = []
        for source_type, source_id in (self.first, self.second):
            prefix = _CARD_PREFIX.get(source_type)
            if prefix is None:
                continue
            try:
                uuid.UUID(source_id)
            except ValueError:
                continue
            found.append(f"{prefix}:{source_id}")
        return list(dict.fromkeys(found))

    def other_card_ids(self, card_id: str) -> list[str]:
        return [c for c in self.card_ids() if c != card_id]


def german_day(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def hint_for(link: ItemLink, card_id: str) -> str | None:
    """Short hint at the item ``card_id`` that is part of ``link`` ("betrifft ...")."""
    kind = card_id.partition(":")[0]
    when = german_day(link.day)
    hints: dict[tuple[str, str], str] = {
        ("mail_event", "mail"): f"betrifft deinen Termin am {when}",
        ("mail_event", "event"): "dazu gibt es eine aktuelle Mail",
        ("untis_event_day", "lesson"): f"betrifft deinen Termin am {when}",
        ("untis_event_day", "event"): "an dem Tag ändert sich der Stundenplan",
        ("deadline_full_day", "mail"): f"die Frist am {when} fällt auf einen vollen Tag",
        ("deadline_full_day", "event"): "an dem Tag läuft eine Frist ab",
        ("news_topic_event", "news"): "nennt ein Ereignis zu einem verfolgten Thema",
        ("news_follow_up", "news"): "setzt einen früheren Artikel fort",
    }
    return hints.get((link.rule, kind))


async def _entity_info(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, tuple[str, str, EntityBody]]:
    wanted = list(set(ids))
    if not wanted:
        return {}
    rows = await session.scalars(
        select(KgEntity).where(KgEntity.user_id == user_id, KgEntity.id.in_(wanted))
    )
    info: dict[uuid.UUID, tuple[str, str, EntityBody]] = {}
    for row in rows:
        body = EntityBody.model_validate_json(
            encryptor.decrypt(user_id, LEVEL, row.payload, purpose=PURPOSE)
        )
        info[row.id] = (row.kind, body.name, body)
    return info


async def _feedback_bonus(session: AsyncSession, *, user_id: int) -> dict[str, float]:
    """Per rule: net ratings of earlier link items, as a bounded bonus."""
    rows = await session.execute(
        select(Feedback.message_id, Feedback.reaction).where(
            Feedback.user_id == user_id,
            Feedback.message_id.like("link:%"),
            Feedback.reaction.in_(("useful", "not_useful")),
        )
    )
    net: dict[str, int] = defaultdict(int)
    for message_id, reaction in rows:
        match = LINK_ITEM_PATTERN.match(message_id)
        if match:
            net[match.group(1)] += 1 if reaction == "useful" else -1
    return {
        rule: max(-FEEDBACK_CAP, min(FEEDBACK_CAP, count * FEEDBACK_STEP))
        for rule, count in net.items()
    }


async def load_links(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, today: date
) -> list[ItemLink]:
    """Current links of the user, best first. Links of muted or deleted entities do not
    exist (the knowledge base removes them), expired ones are left out here as well."""
    rows = (
        await session.scalars(
            select(KgLink).where(KgLink.user_id == user_id, KgLink.expires_on >= today)
        )
    ).all()
    if not rows:
        return []
    link_entities: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for link_id, entity_id in await session.execute(
        select(KgLinkEntity.link_id, KgLinkEntity.entity_id).where(
            KgLinkEntity.user_id == user_id, KgLinkEntity.link_id.in_([r.id for r in rows])
        )
    ):
        link_entities[link_id].append(entity_id)
    info = await _entity_info(
        session,
        encryptor,
        user_id=user_id,
        ids=(e for ids in link_entities.values() for e in ids),
    )
    matcher = await load_matcher(session, encryptor, user_id=user_id)
    profile = await interests.load_profile(session, encryptor, user_id=user_id)
    followed = {
        fold(e.topic)
        for e in profile.entries
        if e.state == "pinned" or (e.state == "learned" and e.weight >= 1.0)
    }
    bonus = await _feedback_bonus(session, user_id=user_id)
    links: list[ItemLink] = []
    for row in rows:
        body = LinkBody.model_validate_json(
            encryptor.decrypt(user_id, LEVEL, row.payload, purpose=PURPOSE)
        )
        ids = tuple(link_entities.get(row.id, []))
        score = 1.0 + bonus.get(row.rule, 0.0)
        for entity_id in ids:
            entry = info.get(entity_id)
            if entry is None:
                continue
            kind, _name, entity = entry
            if kind == "person" and any(matcher.matches(a) for a in entity.emails):
                score += IMPORTANT_BONUS
            if any(fold(s) in followed for s in entity.spellings()):
                score += FOLLOWED_BONUS
        links.append(
            ItemLink(
                id=row.id,
                rule=row.rule,
                reason=body.reason,
                expires_on=row.expires_on,
                first=(body.first_type, body.first_id),
                second=(body.second_type, body.second_id),
                entity_ids=ids,
                score=score,
                created_at=row.created_at,
                entities=tuple(
                    (i, info[i][0], info[i][1]) for i in ids if i in info
                ),
            )
        )
    links.sort(key=lambda link: (-link.score, link.expires_on, str(link.id)))
    return links


# --- Briefing -----------------------------------------------------------------------------


def top_links(links: Sequence[ItemLink], *, limit: int = MAX_BRIEFING_LINKS) -> list[ItemLink]:
    """The few strongest links, never more than ``limit`` and never two for the same pair of
    items (a mail that names a person of two events is still one story)."""
    chosen: list[ItemLink] = []
    seen: set[frozenset[str]] = set()
    for link in links:
        key = frozenset(link.card_ids()) or frozenset({str(link.id)})
        if key in seen:
            continue
        seen.add(key)
        chosen.append(link)
        if len(chosen) == limit:
            break
    return chosen


def hints_by_card(links: Sequence[ItemLink]) -> dict[str, str]:
    """First (best) hint per card id, for the items of a briefing."""
    hints: dict[str, str] = {}
    for link in links:
        for card_id in link.card_ids():
            if card_id in hints:
                continue
            hint = hint_for(link, card_id)
            if hint:
                hints[card_id] = hint[:MAX_HINT_LENGTH]
    return hints


def link_item_id(link: ItemLink) -> str:
    return f"link:{link.rule}:{link.id}"


def window_links(links: Sequence[ItemLink], *, now: datetime, until_days: int = 7) -> list[ItemLink]:
    """Links whose day lies within the next days (links without a day always count)."""
    horizon = now.date() + timedelta(days=until_days)
    return [lk for lk in links if lk.rule not in DAY_RULES or lk.day <= horizon]
