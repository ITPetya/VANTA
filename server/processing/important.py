"""Important list for persons and senders (see docs/WICHTIG.md).

Mails of an entry are always highlighted, never sorted out and, for ``immediate`` entries,
reported at once:

* ``highlight``: the urgency of the mail is at least ``next_window``, the mail is never taken
  as advertising, and it stands on top in the feed and the briefing.
* ``immediate``: additionally class "now" (priority class Sofort) and one alert per mail.

Rules:

* The list is personal (level 2) and stored encrypted; ``kind`` and ``level`` are plain
  processing classes without content.
* Matching is a pure function of the sender address: an address, a person (several
  addresses) or a domain (the domain itself and its subdomains).
* Suggestions come from the behaviour of the user (written to often, answered quickly, rated
  useful). They are only proposals: an entry exists after the user confirmed it, a dismissed
  proposal is never made again.
* Alerts are created once per mail (primary key) and only for recent mails, so the one-time
  tidy-up of the older inbox never reports hundreds of mails.
"""

import re
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import Settings
from server.crypto import Encryptor
from server.db.models import (
    Feedback,
    ImportantAlert,
    ImportantEntry,
    ImportantSuggestion,
    MailMessage,
    RawItem,
    User,
)
from server.ingest.mail import MailRecord
from server.processing.classify import Analysis, is_automatic_sender
from server.processing.interests import is_sent_folder, sent_folder_words
from server.processing.mail_sort_model import address_domain, sender_address

PURPOSE = "important"
LEVEL = 2

Kind = Literal["address", "domain", "person"]
Importance = Literal["immediate", "highlight"]
Reason = Literal["written", "quick_reply", "useful"]

MAX_ENTRIES = 200
MAX_ADDRESSES = 10
MAX_NAME_LENGTH = 100
MAX_ADDRESS_LENGTH = 254
MAX_PENDING_SUGGESTIONS = 10
MAX_SUGGESTION_ROWS = 500

# A new mail older than this does not give an alert (tidy-up of the old inbox, a restart after
# a long pause). The same age limit applies when the app asks for open alerts.
ALERT_MAX_AGE = timedelta(days=2)
MAX_OPEN_ALERTS = 50

# Suggestions: thresholds of the signals (see docs/WICHTIG.md).
WRITTEN_MIN = 3
QUICK_REPLY_MIN = 2
QUICK_REPLY_WITHIN = timedelta(hours=4)
USEFUL_MIN = 2
SENT_LOOKBACK = timedelta(days=180)
MAX_RECORDS_READ = 3000

_ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


def normalize_address(value: str) -> str:
    """Lower case address, or an empty string if it does not look like an address."""
    cleaned = sender_address(value) or value.strip().lower()
    if len(cleaned) > MAX_ADDRESS_LENGTH or not _ADDRESS.match(cleaned):
        return ""
    return cleaned


def normalize_domain(value: str) -> str:
    """Lower case domain without a leading ``@``, or an empty string if invalid."""
    cleaned = value.strip().lower().lstrip("@")
    if len(cleaned) > 253 or not _DOMAIN.match(cleaned):
        return ""
    return cleaned


# --- Entries -----------------------------------------------------------------------------


class EntryBody(BaseModel):
    """Encrypted content of an entry."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", max_length=MAX_NAME_LENGTH)
    addresses: list[str] = Field(default_factory=list, max_length=MAX_ADDRESSES)
    domain: str = Field(default="", max_length=253)

    @field_validator("addresses")
    @classmethod
    def _addresses(cls, value: list[str]) -> list[str]:
        cleaned = [normalize_address(v) for v in value]
        if not all(cleaned):
            raise ValueError("invalid address")
        return list(dict.fromkeys(cleaned))

    @field_validator("domain")
    @classmethod
    def _domain(cls, value: str) -> str:
        if value and not normalize_domain(value):
            raise ValueError("invalid domain")
        return normalize_domain(value) if value else ""


@dataclass(frozen=True)
class StoredEntry:
    id: uuid.UUID
    kind: Kind
    level: Importance
    body: EntryBody


def body_for(kind: Kind, *, name: str, addresses: Sequence[str], domain: str) -> EntryBody:
    """Validated body for a kind (raises ``ValueError``): an address needs exactly one address,
    a domain only a domain, a person a name and one to ten addresses."""
    label = " ".join(name.split())[:MAX_NAME_LENGTH]
    if kind == "address":
        body = EntryBody(label=label, addresses=list(addresses))
        if len(body.addresses) != 1 or domain:
            raise ValueError("an address entry needs exactly one address")
        return body
    if kind == "domain":
        body = EntryBody(label=label, domain=domain)
        if not body.domain or addresses:
            raise ValueError("a domain entry needs a domain")
        return body
    body = EntryBody(label=label, addresses=list(addresses))
    if not body.label or not body.addresses or domain:
        raise ValueError("a person needs a name and at least one address")
    return body


def _encrypt(encryptor: Encryptor, user_id: int, text: str) -> bytes:
    return encryptor.encrypt(user_id, LEVEL, text.encode(), purpose=PURPOSE)


def _decrypt(encryptor: Encryptor, user_id: int, blob: bytes) -> str:
    return encryptor.decrypt(user_id, LEVEL, blob, purpose=PURPOSE).decode()


async def load_entries(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> list[StoredEntry]:
    rows = await session.scalars(
        select(ImportantEntry)
        .where(ImportantEntry.user_id == user_id)
        .order_by(ImportantEntry.updated_at.desc(), ImportantEntry.id)
        .limit(MAX_ENTRIES + 1)
    )
    return [
        StoredEntry(
            row.id,
            row.kind,  # type: ignore[arg-type]
            row.level,  # type: ignore[arg-type]
            EntryBody.model_validate_json(_decrypt(encryptor, user_id, row.payload)),
        )
        for row in rows
    ]


class EntryLimitError(Exception):
    """The list is full."""


def _same_target(a: StoredEntry, kind: Kind, body: EntryBody) -> bool:
    if a.kind != kind:
        return False
    if kind == "domain":
        return a.body.domain == body.domain
    return set(a.body.addresses) == set(body.addresses)


async def _lock_user(session: AsyncSession, user_id: int) -> None:
    """Two requests of one user cannot create the same entry twice."""
    await session.execute(select(User.id).where(User.id == user_id).with_for_update())


async def add_entry(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    kind: Kind,
    level: Importance,
    body: EntryBody,
) -> uuid.UUID:
    """Add an entry. The same target again only sets the level (and the name) of the existing
    entry, so repeating changes nothing. The caller commits."""
    await _lock_user(session, user_id)
    existing = await load_entries(session, encryptor, user_id=user_id)
    for entry in existing:
        if _same_target(entry, kind, body):
            merged = body.model_copy(update={"label": body.label or entry.body.label})
            await _write(session, encryptor, user_id, entry.id, level, merged)
            return entry.id
    if len(existing) >= MAX_ENTRIES:
        raise EntryLimitError
    entry_id = uuid.uuid4()
    session.add(
        ImportantEntry(
            user_id=user_id,
            id=entry_id,
            kind=kind,
            level=level,
            payload=_encrypt(encryptor, user_id, body.model_dump_json()),
        )
    )
    return entry_id


async def _write(
    session: AsyncSession,
    encryptor: Encryptor,
    user_id: int,
    entry_id: uuid.UUID,
    level: Importance,
    body: EntryBody,
) -> None:
    row = await session.get(ImportantEntry, (user_id, entry_id))
    assert row is not None  # noqa: S101 - callers checked the id
    row.level = level
    row.payload = _encrypt(encryptor, user_id, body.model_dump_json())
    row.updated_at = datetime.now(UTC)


async def change_entry(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    entry_id: uuid.UUID,
    level: Importance,
    body: EntryBody,
) -> bool:
    """Change level, name and addresses of an entry (the kind stays). False if there is no such
    entry of this user. The caller commits."""
    row = await session.get(ImportantEntry, (user_id, entry_id), with_for_update=True)
    if row is None:
        return False
    await _write(session, encryptor, user_id, entry_id, level, body)
    return True


async def delete_entry(session: AsyncSession, *, user_id: int, entry_id: uuid.UUID) -> bool:
    """Remove an entry (a foreign id is the same as an unknown one). The caller commits."""
    row = await session.get(ImportantEntry, (user_id, entry_id))
    if row is None:
        return False
    await session.delete(row)
    return True


# --- Matching (pure) ----------------------------------------------------------------------


@dataclass(frozen=True)
class Matcher:
    """Which importance a sender has. ``immediate`` beats ``highlight``."""

    immediate_addresses: frozenset[str] = frozenset()
    highlight_addresses: frozenset[str] = frozenset()
    immediate_domains: frozenset[str] = frozenset()
    highlight_domains: frozenset[str] = frozenset()

    @classmethod
    def of(cls, entries: Iterable[StoredEntry]) -> "Matcher":
        sets: dict[str, set[str]] = {
            "ia": set(),
            "ha": set(),
            "id": set(),
            "hd": set(),
        }
        for entry in entries:
            tag = "i" if entry.level == "immediate" else "h"
            sets[tag + "a"].update(entry.body.addresses)
            if entry.body.domain:
                sets[tag + "d"].add(entry.body.domain)
        return cls(
            frozenset(sets["ia"]),
            frozenset(sets["ha"]),
            frozenset(sets["id"]),
            frozenset(sets["hd"]),
        )

    @staticmethod
    def _in_domain(domain: str, domains: frozenset[str]) -> bool:
        return any(domain == d or domain.endswith("." + d) for d in domains)

    def level_of(self, sender: str | None) -> Importance | None:
        address = sender_address(sender)
        if not address:
            return None
        domain = address_domain(address)
        if address in self.immediate_addresses or self._in_domain(domain, self.immediate_domains):
            return "immediate"
        if address in self.highlight_addresses or self._in_domain(domain, self.highlight_domains):
            return "highlight"
        return None

    def matches(self, sender: str | None) -> bool:
        return self.level_of(sender) is not None


async def load_matcher(session: AsyncSession, encryptor: Encryptor, *, user_id: int) -> Matcher:
    return Matcher.of(await load_entries(session, encryptor, user_id=user_id))


def apply_importance(analysis: Analysis | None, level: Importance | None) -> Analysis | None:
    """The classification of a mail of the list, as the briefing, the feed and the sorting
    read it: at least ``next_window``, never advertising, ``now`` for ``immediate``. Without
    classification yet, a mail of the list still gets one (no action is claimed)."""
    if level is None:
        return analysis
    base = analysis if analysis is not None else Analysis(urgency="next_window")
    urgency = "now" if level == "immediate" else base.urgency
    if urgency == "background":
        urgency = "next_window"
    return base.model_copy(update={"urgency": urgency, "promotional": False})


# --- Alerts -------------------------------------------------------------------------------


async def alert_for_mail(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    mail_id: uuid.UUID,
    record: MailRecord,
    now: datetime | None = None,
) -> bool:
    """Create the alert for a new mail of an ``immediate`` entry. Returns True if a new alert
    row was made; a repeated run makes none (idempotent). The caller commits."""
    if record.unreadable:
        return False
    current = now or datetime.now(UTC)
    when = record.sent_at or record.fetched_at
    if current - when > ALERT_MAX_AGE:
        return False
    matcher = await load_matcher(session, encryptor, user_id=user_id)
    if matcher.level_of(record.sender) != "immediate":
        return False
    result = await session.execute(
        insert(ImportantAlert)
        .values(user_id=user_id, mail_id=mail_id, created_at=current)
        .on_conflict_do_nothing(index_elements=["user_id", "mail_id"])
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def open_alerts(
    session: AsyncSession,
    settings: Settings,
    *,
    user_id: int,
    now: datetime,
) -> list[tuple[uuid.UUID, datetime]]:
    """Alerts the app has not confirmed yet (mail id and time), oldest first. Alerts of mails
    in a sent folder and old ones are left out."""
    words = sent_folder_words(settings)
    rows = await session.execute(
        select(ImportantAlert.mail_id, ImportantAlert.created_at, MailMessage.folder)
        .join(
            MailMessage,
            and_(
                MailMessage.user_id == ImportantAlert.user_id,
                MailMessage.id == ImportantAlert.mail_id,
            ),
        )
        .where(
            ImportantAlert.user_id == user_id,
            ImportantAlert.delivered_at.is_(None),
            ImportantAlert.created_at >= now - ALERT_MAX_AGE,
        )
        .order_by(ImportantAlert.created_at, ImportantAlert.mail_id)
        .limit(MAX_OPEN_ALERTS)
    )
    return [(mail_id, at) for mail_id, at, folder in rows if not is_sent_folder(folder, words)]


async def acknowledge_alerts(
    session: AsyncSession, *, user_id: int, mail_ids: Sequence[uuid.UUID], now: datetime
) -> int:
    """Mark alerts as delivered (own user only). Repeating changes nothing. The caller
    commits."""
    if not mail_ids:
        return 0
    result = await session.execute(
        ImportantAlert.__table__.update()  # type: ignore[attr-defined]
        .where(
            ImportantAlert.user_id == user_id,
            ImportantAlert.mail_id.in_(list(mail_ids)),
            ImportantAlert.delivered_at.is_(None),
        )
        .values(delivered_at=now)
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


# --- Suggestions --------------------------------------------------------------------------


class SuggestionBody(BaseModel):
    """Encrypted content of a suggestion."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(max_length=MAX_NAME_LENGTH)
    address: str = Field(min_length=3, max_length=MAX_ADDRESS_LENGTH)
    reasons: list[Reason] = Field(min_length=1, max_length=3)
    # Strength, only for the order.
    score: float = Field(ge=0, le=100000)


@dataclass(frozen=True)
class Candidate:
    address: str
    label: str
    reasons: tuple[Reason, ...]
    score: float


def find_candidates(
    *,
    sent: Sequence[MailRecord],
    received: Sequence[MailRecord],
    useful_senders: Sequence[str],
    known: set[str],
) -> list[Candidate]:
    """Candidates from the behaviour of the user (pure).

    * ``written``: the user wrote to the address at least ``WRITTEN_MIN`` times,
    * ``quick_reply``: the user answered mails of the sender within ``QUICK_REPLY_WITHIN``
      at least ``QUICK_REPLY_MIN`` times,
    * ``useful``: mails of the sender were rated useful at least ``USEFUL_MIN`` times.

    Automatic and mass senders never are candidates; addresses in ``known`` (on the list, or
    decided before) neither. Strongest first.
    """
    written: Counter[str] = Counter()
    for record in sent:
        for value in dict.fromkeys(a for a in (*record.to, *record.cc) if a):
            address = sender_address(value)
            if address:
                written[address] += 1
    by_message_id = {r.message_id: r for r in received if r.message_id}
    quick: Counter[str] = Counter()
    for record in sent:
        original = by_message_id.get(record.in_reply_to or "")
        if original is None or record.sent_at is None or original.sent_at is None:
            continue
        delay = record.sent_at - original.sent_at
        if timedelta(0) <= delay <= QUICK_REPLY_WITHIN:
            address = sender_address(original.sender)
            if address:
                quick[address] += 1
    useful = Counter(a for a in (sender_address(s) for s in useful_senders) if a)
    names: dict[str, str] = {}
    mass: set[str] = set()
    for record in received:
        address = sender_address(record.sender)
        if not address:
            continue
        if record.bulk or record.unsubscribe or record.list_id or record.precedence_bulk:
            mass.add(address)
        if record.sender and address not in names:
            names[address] = parseaddr(record.sender)[0].strip()
    result: list[Candidate] = []
    for address in set(written) | set(quick) | set(useful):
        if address in known or address in mass or is_automatic_sender(address):
            continue
        reasons: list[Reason] = []
        if written[address] >= WRITTEN_MIN:
            reasons.append("written")
        if quick[address] >= QUICK_REPLY_MIN:
            reasons.append("quick_reply")
        if useful[address] >= USEFUL_MIN:
            reasons.append("useful")
        if not reasons:
            continue
        score = written[address] * 0.5 + quick[address] * 2.0 + useful[address] * 1.5
        result.append(Candidate(address, names.get(address) or address, tuple(reasons), score))
    result.sort(key=lambda c: (-c.score, c.address))
    return result


async def _records(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, since: datetime
) -> list[tuple[str, MailRecord, uuid.UUID]]:
    rows = (
        await session.execute(
            select(MailMessage, RawItem)
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(
                MailMessage.user_id == user_id,
                RawItem.sensitivity < 3,
                MailMessage.created_at >= since,
            )
            .order_by(MailMessage.created_at.desc(), MailMessage.id)
            .limit(MAX_RECORDS_READ)
        )
    ).all()
    result = []
    for message, raw in rows:
        record = MailRecord.model_validate_json(
            encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
        )
        if not record.unreadable:
            result.append((message.folder, record, message.id))
    return result


async def refresh_suggestions(
    session: AsyncSession,
    encryptor: Encryptor,
    settings: Settings,
    *,
    user_id: int,
    now: datetime,
) -> int:
    """Look for new candidates and store them as ``pending``. Returns the number added.

    Repeating adds nothing for the same data: an address that is on the list or has a
    suggestion in any state (pending, confirmed, dismissed) is not proposed again. The caller
    commits."""
    await _lock_user(session, user_id)
    entries = await load_entries(session, encryptor, user_id=user_id)
    rows = (
        await session.scalars(
            select(ImportantSuggestion)
            .where(ImportantSuggestion.user_id == user_id)
            .order_by(ImportantSuggestion.created_at.desc())
            .limit(MAX_SUGGESTION_ROWS)
        )
    ).all()
    known: set[str] = set()
    pending = 0
    for entry in entries:
        known.update(entry.body.addresses)
    for row in rows:
        known.add(
            SuggestionBody.model_validate_json(_decrypt(encryptor, user_id, row.payload)).address
        )
        pending += row.status == "pending"
    room = MAX_PENDING_SUGGESTIONS - pending
    if room <= 0:
        return 0
    words = sent_folder_words(settings)
    records = await _records(session, encryptor, user_id=user_id, since=now - SENT_LOOKBACK)
    sent = [r for folder, r, _ in records if is_sent_folder(folder, words)]
    received = [r for folder, r, _ in records if not is_sent_folder(folder, words)]
    # Mails rated useful: the feed card id is ``mail:<id>``.
    ratings = (
        await session.scalars(
            select(Feedback.message_id).where(
                Feedback.user_id == user_id,
                Feedback.reaction == "useful",
                Feedback.message_id.like("mail:%"),
            )
        )
    ).all()
    rated = {m.partition(":")[2] for m in ratings}
    useful_senders = [
        r.sender for folder, r, mail_id in records if str(mail_id) in rated and r.sender
    ]
    candidates = find_candidates(
        sent=sent, received=received, useful_senders=useful_senders, known=known
    )
    added = 0
    for candidate in candidates[:room]:
        body = SuggestionBody(
            label=candidate.label[:MAX_NAME_LENGTH],
            address=candidate.address,
            reasons=list(candidate.reasons),
            score=candidate.score,
        )
        session.add(
            ImportantSuggestion(
                user_id=user_id,
                id=uuid.uuid4(),
                status="pending",
                payload=_encrypt(encryptor, user_id, body.model_dump_json()),
            )
        )
        added += 1
    return added


@dataclass(frozen=True)
class Suggestion:
    id: uuid.UUID
    body: SuggestionBody


async def load_pending(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int
) -> list[Suggestion]:
    rows = await session.scalars(
        select(ImportantSuggestion)
        .where(ImportantSuggestion.user_id == user_id, ImportantSuggestion.status == "pending")
        .order_by(ImportantSuggestion.created_at, ImportantSuggestion.id)
        .limit(MAX_PENDING_SUGGESTIONS)
    )
    suggestions = [
        Suggestion(
            row.id, SuggestionBody.model_validate_json(_decrypt(encryptor, user_id, row.payload))
        )
        for row in rows
    ]
    suggestions.sort(key=lambda s: (-s.body.score, s.body.address))
    return suggestions


async def decide_suggestion(
    session: AsyncSession,
    encryptor: Encryptor,
    *,
    user_id: int,
    suggestion_id: uuid.UUID,
    level: Importance | None,
    now: datetime,
) -> bool:
    """Confirm (``level`` set: an entry is made) or dismiss (``level`` ``None``) a pending
    suggestion of this user. False if there is none pending (unknown, foreign or already
    decided). The caller commits."""
    row = await session.get(ImportantSuggestion, (user_id, suggestion_id), with_for_update=True)
    if row is None or row.status != "pending":
        return False
    if level is not None:
        body = SuggestionBody.model_validate_json(_decrypt(encryptor, user_id, row.payload))
        label = body.label if body.label != body.address else ""
        kind: Kind = "person" if label else "address"
        await add_entry(
            session,
            encryptor,
            user_id=user_id,
            kind=kind,
            level=level,
            body=EntryBody(label=label, addresses=[body.address]),
        )
    row.status = "confirmed" if level is not None else "dismissed"
    row.decided_at = now
    return True


async def sender_of_mail(
    session: AsyncSession, encryptor: Encryptor, *, user_id: int, mail_id: uuid.UUID
) -> tuple[str, str] | None:
    """Display name and address of the sender of a mail of this user, or ``None`` (unknown,
    foreign, level 3, no usable address)."""
    row = (
        await session.execute(
            select(MailMessage, RawItem)
            .join(
                RawItem,
                and_(RawItem.user_id == MailMessage.user_id, RawItem.id == MailMessage.raw_item_id),
            )
            .where(
                MailMessage.user_id == user_id,
                MailMessage.id == mail_id,
                RawItem.sensitivity < 3,
            )
        )
    ).first()
    if row is None:
        return None
    raw = row[1]
    record = MailRecord.model_validate_json(
        encryptor.decrypt(user_id, raw.sensitivity, raw.payload)
    )
    address = normalize_address(record.sender or "")
    if not address:
        return None
    return parseaddr(record.sender or "")[0].strip()[:MAX_NAME_LENGTH], address
