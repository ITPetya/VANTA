"""Data model version 1.

Rules that apply to every table:
- ``user_id`` is part of every table and every key, even with a single user.
- References between tables are composite ``(user_id, id)`` keys, so a row can never
  point at data of another user.
"""

from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    cast,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql.type_api import UserDefinedType

# Stable constraint names keep migrations predictable.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

SENSITIVITY_CHECK = "sensitivity BETWEEN 1 AND 3"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _now() -> Any:
    return func.now()


# Dimension of the embedding vectors (paraphrase-multilingual-MiniLM-L12-v2, docs/SUCHE.md).
# Another model with another size needs a migration of ``search_chunks``.
EMBEDDING_DIMENSIONS = 384


class Vector(UserDefinedType[list[float]]):
    """pgvector ``vector(n)`` without the extra ``pgvector`` Python package.

    Values go to the database as text and are cast there (``text`` first, so the driver does
    not need a codec for the extension type). Vectors are never read back into Python: the
    search ranks in SQL and only returns the distance.
    """

    cache_ok = True

    def __init__(self, dimensions: int) -> None:
        self.dimensions = dimensions

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dimensions})"

    def bind_processor(self, dialect: Dialect) -> Any:
        def process(value: list[float] | None) -> str | None:
            if value is None:
                return None
            if len(value) != self.dimensions:
                raise ValueError("embedding has the wrong dimension")
            return "[" + ",".join(repr(float(v)) for v in value) + "]"

        return process

    def bind_expression(self, bindvalue: Any) -> Any:
        return cast(cast(bindvalue, Text), self)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class DataSource(Base):
    """A data source (connector) with its expected frequency and last successful run."""

    __tablename__ = "data_sources"
    __table_args__ = (
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        UniqueConstraint("user_id", "source_key"),
        CheckConstraint("expected_interval_seconds > 0", name="interval_positive"),
        CheckConstraint(SENSITIVITY_CHECK, name="sensitivity_range"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Stable technical name, e.g. "mail" or "healthkit".
    source_key: Mapped[str] = mapped_column(String(100))
    # Silence beyond this interval (plus tolerance, applied by monitoring) is an error.
    expected_interval_seconds: Mapped[int] = mapped_column(Integer)
    # Default sensitivity of the data this source delivers (1 to 3).
    sensitivity: Mapped[int] = mapped_column(SmallInteger)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    # False for sources the user switched off or removed: silence is expected then, so
    # self monitoring skips them (the stored data stays).
    monitored: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class RawItem(Base):
    """Every incoming piece of information, stored unchanged before any processing."""

    __tablename__ = "raw_items"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "source_id"], ["data_sources.user_id", "data_sources.id"]),
        # The checksum makes re-delivery harmless (idempotent ingest).
        UniqueConstraint("user_id", "source_id", "content_hash"),
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        CheckConstraint(SENSITIVITY_CHECK, name="sensitivity_range"),
        CheckConstraint("octet_length(content_hash) = 32", name="hash_is_sha256"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    source_id: Mapped[int] = mapped_column(BigInteger)
    # When VANTA received the item, and when it happened according to the source.
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sensitivity: Mapped[int] = mapped_column(SmallInteger)
    # SHA-256 of the unchanged payload.
    content_hash: Mapped[bytes] = mapped_column(LargeBinary)
    content_type: Mapped[str] = mapped_column(String(100))
    # Unchanged payload. Levels 2 and 3 are encrypted via server/crypto.py
    # (wiring follows with the connectors).
    payload: Mapped[bytes] = mapped_column(LargeBinary)


class Measurement(Base):
    """Time series of measured values (TimescaleDB hypertable on ``time``)."""

    __tablename__ = "measurements"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "source_id"], ["data_sources.user_id", "data_sources.id"]),
        CheckConstraint(SENSITIVITY_CHECK, name="sensitivity_range"),
    )

    # The primary key doubles as duplicate protection and must contain the partition column.
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    metric_type: Mapped[str] = mapped_column(String(100), primary_key=True)
    # Device or app that wrote the value (HKSource); several sources can report one type.
    origin: Mapped[str] = mapped_column(String(100), primary_key=True, server_default="unknown")
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(32))
    sensitivity: Mapped[int] = mapped_column(SmallInteger)
    # Origin of the value; no foreign key because raw items may be archived independently.
    raw_item_id: Mapped[int | None] = mapped_column(BigInteger)


class Feedback(Base):
    """Reaction of the user to a delivered message."""

    __tablename__ = "feedback"
    __table_args__ = (
        CheckConstraint(
            "reaction IN ('delivered', 'opened', 'useful', 'not_useful', 'dismissed', 'ignored')",
            name="reaction_known",
        ),
        CheckConstraint("read_seconds >= 0", name="read_seconds_nonnegative"),
        CheckConstraint("seconds_to_open >= 0", name="seconds_to_open_nonnegative"),
        UniqueConstraint("user_id", "message_id", "reaction"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Identifier of the delivered message (messages table follows with the delivery milestone).
    message_id: Mapped[str] = mapped_column(String(100))
    reaction: Mapped[str] = mapped_column(String(32))
    read_seconds: Mapped[int | None] = mapped_column(Integer)
    # Time from delivery to opening (reaction time), only for ``opened``.
    seconds_to_open: Mapped[float | None] = mapped_column(Float)
    given_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class ActionLog(Base):
    """Log of every action the system takes (append only)."""

    __tablename__ = "action_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    # Component that acted, e.g. "ingest.mail" or "delivery".
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(100))
    # Why the action happened (traceability).
    reason: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


JOB_STATUSES = ("pending", "running", "done", "dead")


class QueueJob(Base):
    """Work item on the PostgreSQL based queue.

    Lifecycle: ``pending`` -> ``running`` -> ``done``. A failed run goes back to ``pending``
    with a later ``run_after`` (backoff). After ``max_attempts`` failures the job becomes
    ``dead``: that is the error queue. Dead jobs are never deleted, only requeued by hand.
    """

    __tablename__ = "queue_jobs"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        # One job per raw item and job type: re-delivery cannot create duplicate work.
        UniqueConstraint("user_id", "raw_item_id", "job_type"),
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        CheckConstraint("status IN ('pending', 'running', 'done', 'dead')", name="status_known"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        # Claiming looks for due pending jobs.
        Index("ix_queue_jobs_pending", "run_after", postgresql_where=text("status = 'pending'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    raw_item_id: Mapped[int] = mapped_column(BigInteger)
    job_type: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    # Number of runs that ended in failure so far (the failure count).
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, server_default="5")
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobFailure(Base):
    """History of every failed run of a job (append only)."""

    __tablename__ = "job_failures"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "job_id"], ["queue_jobs.user_id", "queue_jobs.id"]),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    job_id: Mapped[int] = mapped_column(BigInteger)
    attempt: Mapped[int] = mapped_column(Integer)
    error: Mapped[str] = mapped_column(Text)
    failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class Device(Base):
    """A registered device (the app). Requests are verified against ``public_key``."""

    __tablename__ = "devices"
    __table_args__ = (
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        UniqueConstraint("user_id", "public_key"),
        CheckConstraint("octet_length(public_key) = 65", name="public_key_length"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(100))
    # ECDSA P-256 public key, X9.62 uncompressed point (0x04 || X || Y), 65 bytes.
    public_key: Mapped[bytes] = mapped_column(LargeBinary)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class RegistrationCode(Base):
    """One-time code that allows exactly one device registration. Only the hash is stored."""

    __tablename__ = "registration_codes"
    __table_args__ = (UniqueConstraint("code_hash"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    code_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RequestNonce(Base):
    """Nonces of accepted requests. A repeated nonce is a replay."""

    __tablename__ = "request_nonces"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "device_id"], ["devices.user_id", "devices.id"]),
        Index("ix_request_nonces_seen_at", "seen_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    device_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    nonce: Mapped[str] = mapped_column(String(32), primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class RejectedRequest(Base):
    """Log of rejected requests (shown in the app status). Never stores request content."""

    __tablename__ = "rejected_requests"
    __table_args__ = (Index("ix_rejected_requests_rejected_at", "rejected_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # Unknown devices cannot be assigned to a user, so the user is the configured single
    # user in that case. Every row still carries a user_id.
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    device_id: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(String(50))
    method: Mapped[str] = mapped_column(String(16))
    path: Mapped[str] = mapped_column(String(200))
    rejected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class OAuthToken(Base):
    """OAuth tokens of an external service (level 3, encrypted as one blob)."""

    __tablename__ = "oauth_tokens"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    # Encrypted JSON (access token, refresh token, expiry), see server/ingest/whoop.py.
    token_blob: Mapped[bytes] = mapped_column(LargeBinary)
    # Start of the next incremental sync (end of the last successful one).
    synced_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class LlmUsage(Base):
    """Calls of the LLM per user and day, plus a pause after a rate limit or login error."""

    __tablename__ = "llm_usage"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # No call before this time (rate limit or login error); the latest value wins.
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (CheckConstraint("calls >= 0", name="calls_not_negative"),)


ANALYSIS_ITEM_TYPES = ("mail", "news")
ANALYSIS_DEPTHS = ("quick", "full")
ANALYSIS_METHODS = ("llm", "rules")
ANALYSIS_URGENCIES = ("now", "next_window", "background")


class ItemAnalysis(Base):
    """Result of the classification of a mail or an article (server/processing/classify.py).

    One row per item, version of the instruction and depth: ``quick`` is the urgency check of
    new mails (headers and start of the text), ``full`` the analysis in the batch. A repeated
    run changes nothing (the primary key). Summary, topics, names and the rest are encrypted
    in ``payload`` with the level of the source; only ``urgency`` (a processing class without
    personal content) is readable, so the delivery can find urgent items without decrypting.
    """

    __tablename__ = "item_analyses"
    __table_args__ = (
        CheckConstraint(SENSITIVITY_CHECK, name="sensitivity_range"),
        CheckConstraint("item_type in ('mail', 'news')", name="item_type_known"),
        CheckConstraint("depth in ('quick', 'full')", name="depth_known"),
        CheckConstraint("method in ('llm', 'rules')", name="method_known"),
        CheckConstraint("urgency in ('now', 'next_window', 'background')", name="urgency_known"),
        Index("ix_item_analyses_urgency", "user_id", "urgency", "created_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    item_type: Mapped[str] = mapped_column(String(10), primary_key=True)
    item_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    prompt_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    depth: Mapped[str] = mapped_column(String(5), primary_key=True)
    method: Mapped[str] = mapped_column(String(5))
    sensitivity: Mapped[int] = mapped_column(SmallInteger)
    urgency: Mapped[str] = mapped_column(String(12))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class InterestProfile(Base):
    """Learned interest profile of a user (level 2), recomputed every night.

    ``payload`` is the encrypted JSON of ``server/processing/interests.py`` (weights per topic,
    readable summary). The profile is a pure function of the signals, so a repeated run only
    replaces it by an equal one.
    """

    __tablename__ = "interest_profiles"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


INTEREST_STATES = ("pinned", "muted")


class InterestChoice(Base):
    """Topic set by the user: ``pinned`` (never decays) or ``muted`` (never used).

    The topic itself is personal and encrypted (level 2) in ``payload``; there is deliberately
    no hash of it, because short topics could be guessed from a hash.
    """

    __tablename__ = "interest_choices"
    __table_args__ = (
        CheckConstraint("state IN ('pinned', 'muted')", name="state_known"),
        Index("ix_interest_choices_user", "user_id"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    state: Mapped[str] = mapped_column(String(10))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class ImportantEntry(Base):
    """Entry of the important list (docs/WICHTIG.md): an address, a domain or a person.

    Label, addresses and domain are personal and encrypted (level 2) in ``payload``. ``level``
    is a processing class without personal content: ``immediate`` (report at once) or
    ``highlight`` (only show prominently).
    """

    __tablename__ = "important_entries"
    __table_args__ = (
        CheckConstraint("kind IN ('address', 'domain', 'person')", name="kind_known"),
        CheckConstraint("level IN ('immediate', 'highlight')", name="level_known"),
        Index("ix_important_entries_user", "user_id"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    level: Mapped[str] = mapped_column(String(10))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class ImportantSuggestion(Base):
    """Candidate the server proposes for the important list. Nothing becomes active before the
    user confirms it (``status``: pending, confirmed, dismissed). The content (label, addresses,
    reasons) is encrypted (level 2); a dismissed one is kept so it is not proposed again."""

    __tablename__ = "important_suggestions"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'confirmed', 'dismissed')", name="status_known"),
        Index("ix_important_suggestions_user", "user_id", "status"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    status: Mapped[str] = mapped_column(String(10), server_default=text("'pending'"))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImportantAlert(Base):
    """Immediate report for a new mail of an ``immediate`` entry. One row per mail (the primary
    key), so a repeated run reports nothing twice. ``delivered_at`` is set when the app has
    confirmed that it showed the notice. No personal content in here: the app fetches the mail
    through the feed."""

    __tablename__ = "important_alerts"
    __table_args__ = (Index("ix_important_alerts_open", "user_id", "delivered_at"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mail_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the push dispatcher handled the alert (sent or deliberately skipped). A failed
    # attempt leaves it empty so the next run tries again (server/delivery/push.py).
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


PUSH_KINDS = ("important_mail", "timetable_change", "health_outlier", "test")
PUSH_STATUSES = ("sent", "failed", "skipped_budget", "skipped_quiet", "not_configured")


class PushTopic(Base):
    """The random ntfy topic of one user (server/delivery/push.py). The topic name is the
    address messages are published to; it is only shown to the verified device of the user."""

    __tablename__ = "push_topics"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    topic: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class PushDelivery(Base):
    """Log of every push decision (append only): sent, failed or deliberately not sent. Holds
    no message text and no personal content, only the class of the message."""

    __tablename__ = "push_deliveries"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('" + "', '".join(PUSH_KINDS) + "')",
            name="kind_known",
        ),
        CheckConstraint(
            "status IN ('" + "', '".join(PUSH_STATUSES) + "')",
            name="status_known",
        ),
        Index("ix_push_deliveries_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    kind: Mapped[str] = mapped_column(String(30))
    # Real urgency: exempt from budget and quiet hours.
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20))


class Briefing(Base):
    """Briefing of one day (server/processing/briefing.py), one row per user, kind and day.

    ``content`` (level 2) holds overview, appointments, mails and news. The health part is
    kept apart in ``health`` (level 3, own purpose): it is put together without the model and
    never takes part in anything that leaves the server. The unique key makes a repeated
    composition harmless.
    """

    __tablename__ = "briefings"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "briefing_date"),
        CheckConstraint("kind IN ('morning', 'break', 'evening')", name="kind_known"),
        CheckConstraint("composed_with IN ('ai', 'list')", name="composed_with_known"),
        Index("ix_briefings_date", "user_id", "briefing_date"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    # Local day the briefing is made for.
    briefing_date: Mapped[date] = mapped_column(Date)
    # ``ai``: with a short overview text of the model, ``list``: structured list only.
    composed_with: Mapped[str] = mapped_column(String(4))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    health: Mapped[bytes | None] = mapped_column(LargeBinary)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    # Last change by the freshness check, and the time of the last check.
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BriefingSchedule(Base):
    """Own times of one user for one briefing kind (overrides ``VANTA_BRIEFING_*``).

    Local times as ``HH:MM``. ``None`` leaves that value at the setting. Prepares the learned
    delivery times: whatever learns them writes here, the briefing service only reads.
    """

    __tablename__ = "briefing_schedules"
    __table_args__ = (
        CheckConstraint("kind IN ('morning', 'break', 'evening')", name="kind_known"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    window_time: Mapped[str | None] = mapped_column(String(5))
    cutoff_time: Mapped[str | None] = mapped_column(String(5))
    # Switch "adjust time automatically": off pauses the learning of this kind (set when the
    # user sets an own time, see server/processing/delivery_times.py).
    auto_adjust: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


DAY_TYPES = ("weekday", "weekend")


class DeliveryTime(Base):
    """Learned delivery time of one user for one briefing kind and day type.

    Written only by the nightly learning run (server/processing/delivery_times.py), read by the
    briefing service. ``window_time`` is the local ``HH:MM`` the run settled on; ``reason`` is
    a short German sentence for "Warum jetzt?" (no personal content, only times).
    """

    __tablename__ = "delivery_times"
    __table_args__ = (
        CheckConstraint("kind IN ('morning', 'break', 'evening')", name="kind_known"),
        CheckConstraint("day_type IN ('weekday', 'weekend')", name="day_type_known"),
        CheckConstraint("observations >= 0", name="observations_nonnegative"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    day_type: Mapped[str] = mapped_column(String(7), primary_key=True)
    window_time: Mapped[str] = mapped_column(String(5))
    reason: Mapped[str] = mapped_column(String(200))
    observations: Mapped[int] = mapped_column(Integer)
    # Last time the time itself moved (steps are limited per week).
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class DeliveryDay(Base):
    """Planned delivery time of one user, kind and day, marked when it is a trial.

    ``explored``: on a small share of days the time deviates a little from the learned one, so
    the learning does not stay in its first optimum. The mark keeps these days apart in the data.
    """

    __tablename__ = "delivery_days"
    __table_args__ = (
        CheckConstraint("kind IN ('morning', 'break', 'evening')", name="kind_known"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    window_time: Mapped[str] = mapped_column(String(5))
    explored: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    offset_minutes: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


LAB_DOCUMENT_STATUSES = ("pending", "parsed", "unreadable", "confirmed")


class LabDocument(Base):
    """A lab report (uploaded document or manual entry). Level 3.

    The original lives encrypted in ``raw_items``. ``proposal`` is the encrypted result of
    the local text recognition that the user still has to confirm. The ID comes from the app,
    so a repeated upload or confirmation changes nothing.
    """

    __tablename__ = "lab_documents"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        UniqueConstraint("user_id", "raw_item_id"),
        CheckConstraint(
            "status IN ('pending', 'parsed', 'unreadable', 'confirmed')", name="status_known"
        ),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    # Empty for manual entries without a document.
    raw_item_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    # Encrypted JSON with the recognised values (level 3); removed after confirmation.
    proposal: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LabResult(Base):
    """A confirmed lab value. The same value also goes to ``measurements`` (source "lab")."""

    __tablename__ = "lab_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "document_id"], ["lab_documents.user_id", "lab_documents.id"]
        ),
        CheckConstraint(
            "reference_low IS NULL OR reference_high IS NULL OR reference_low <= reference_high",
            name="reference_ordered",
        ),
        Index("ix_lab_results_parameter", "user_id", "parameter", "collected_on"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    # Unified parameter name (server/processing/lab_parser.py), e.g. "hemoglobin".
    parameter: Mapped[str] = mapped_column(String(50), primary_key=True)
    # Display name, only for own parameters ("custom_..."); known ones use the catalogue.
    label: Mapped[str | None] = mapped_column(String(100))
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(32))
    reference_low: Mapped[float | None] = mapped_column(Float)
    reference_high: Mapped[float | None] = mapped_column(Float)
    collected_on: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class LabDocumentPage(Base):
    """Further pages (photos) of a lab document. Page 1 is ``lab_documents.raw_item_id``."""

    __tablename__ = "lab_document_pages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "document_id"], ["lab_documents.user_id", "lab_documents.id"]
        ),
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        CheckConstraint("page >= 2", name="page_after_first"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    page: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    raw_item_id: Mapped[int] = mapped_column(BigInteger)


class LabSynonym(Base):
    """A spelling the user assigned to a parameter; applies to later documents of this user.

    ``label`` and ``unit`` are only set for own parameters (key starts with ``custom_``).
    """

    __tablename__ = "lab_synonyms"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    synonym: Mapped[str] = mapped_column(String(100), primary_key=True)
    parameter: Mapped[str] = mapped_column(String(50))
    label: Mapped[str | None] = mapped_column(String(100))
    unit: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


INSIGHT_KINDS = ("spike", "streak", "trend")
INSIGHT_STATUSES = ("new", "seen")


class Insight(Base):
    """Finding of the trend logic (level 3), picked up by the app.

    ``content`` is the encrypted JSON with the German explanation and the numbers. The unique
    key makes a repeated run harmless: the same finding for the same period exists only once.
    """

    __tablename__ = "insights"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "metric", "origin", "period_start", "period_end"),
        CheckConstraint(
            "kind IN ('spike', 'streak', 'trend', 'sensor_missing', 'context')", name="kind_known"
        ),
        CheckConstraint("status IN ('new', 'seen')", name="status_known"),
        CheckConstraint("severity BETWEEN 1 AND 3", name="severity_range"),
        CheckConstraint("period_start <= period_end", name="period_ordered"),
        Index("ix_insights_created", "user_id", "created_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    # Series key of server/processing/trends.py, e.g. "resting_heart_rate".
    metric: Mapped[str] = mapped_column(String(50))
    origin: Mapped[str] = mapped_column(String(100))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    # 1 = note, 2 = clear, 3 = strong.
    severity: Mapped[int] = mapped_column(SmallInteger)
    content: Mapped[bytes] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(String(16), server_default="new")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Sensor findings: set when values arrive again (the finding is done).
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


NEWS_EVENTS = ("shown", "opened", "dismissed")


class SharedNewsAnalysis(Base):
    """Classification of a public article, shared by all users (level 1 only, no user column).

    Keyed by ``link_key`` (the same identity as ``NewsArticle.link_key``), so two users with
    the same feed use the model once. Only the public article text goes in (title, teaser,
    source), never mails, signals or profile, so the result holds nothing personal and is
    stored unencrypted. Relevance, selection and events stay per user.
    """

    __tablename__ = "shared_news_analyses"
    __table_args__ = (
        CheckConstraint("urgency in ('now', 'next_window', 'background')", name="urgency_known"),
    )

    link_key: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    prompt_version: Mapped[int] = mapped_column(Integer, primary_key=True)
    urgency: Mapped[str] = mapped_column(String(12))
    # JSON of ``classify.Analysis`` (plain, level 1).
    payload: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class NewsArticle(Base):
    """News article from an RSS feed (level 1): metadata only, never the full text.

    ``link_key`` is the identity (SHA-256 of the normalized link, or of the GUID if the entry
    has no link), so the same article from two feeds or a repeated retrieval exists once.
    """

    __tablename__ = "news_articles"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        UniqueConstraint("user_id", "link_key"),
        Index("ix_news_articles_published", "user_id", "published_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    link_key: Mapped[bytes] = mapped_column(LargeBinary)
    feed_key: Mapped[str] = mapped_column(String(40))
    source_name: Mapped[str] = mapped_column(String(100))
    section: Mapped[str | None] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(500))
    summary: Mapped[str | None] = mapped_column(String(2000))
    link: Mapped[str] = mapped_column(String(2000))
    # Publication time from the feed; the time of retrieval if the feed gives none.
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Marked as paid content in the feed (e.g. FAZ+), if recognizable.
    paywall: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    raw_item_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class NewsEvent(Base):
    """Interaction of the user with an article (shown, opened, dismissed), sent by the app.

    ``forwarded`` is written by the server when the user shares a link to VANTA from another
    app (the app never uploads it as an event).

    ``article_id`` has no foreign key on purpose: the history of interactions outlives the
    article (retention) and an event may arrive for an article that is already gone.
    """

    __tablename__ = "news_events"
    __table_args__ = (
        CheckConstraint(
            "event IN ('shown', 'opened', 'dismissed', 'read', 'saved', 'shared', 'forwarded')",
            name="event_known",
        ),
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        Index("ix_news_events_article", "user_id", "article_id"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    # ID assigned by the app, makes a repeated upload harmless.
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    article_id: Mapped[UUID] = mapped_column(Uuid)
    event: Mapped[str] = mapped_column(String(16))
    event_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Only for ``read`` (reading session in the app); empty for all other events.
    dwell_seconds: Mapped[int | None] = mapped_column(Integer)
    scroll_percent: Mapped[int | None] = mapped_column(SmallInteger)
    finished: Mapped[bool | None] = mapped_column(Boolean)
    word_count: Mapped[int | None] = mapped_column(Integer)
    raw_item_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class NewsFeedState(Base):
    """ETag and Last-Modified of a feed, so the next retrieval can ask politely."""

    __tablename__ = "news_feed_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    feed_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    etag: Mapped[str | None] = mapped_column(String(500))
    last_modified: Mapped[str | None] = mapped_column(String(100))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class MailMessage(Base):
    """Index row of a mail (level 2). Everything personal (sender, recipients, subject, text,
    attachment names) stays encrypted in the raw item; only technical fields are readable.

    ``message_key`` is the identity: SHA-256 over account and Message-ID (without Message-ID:
    account, folder, UIDVALIDITY and UID), so the same mail in two folders exists once.
    """

    __tablename__ = "mail_messages"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        UniqueConstraint("user_id", "message_key"),
        Index("ix_mail_messages_sent", "user_id", "account_key", "sent_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    message_key: Mapped[bytes] = mapped_column(LargeBinary)
    account_key: Mapped[str] = mapped_column(String(40))
    # Folder, UIDVALIDITY and UID of the first retrieval.
    folder: Mapped[str] = mapped_column(String(100))
    uid_validity: Mapped[int] = mapped_column(BigInteger)
    uid: Mapped[int] = mapped_column(BigInteger)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    has_attachments: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    raw_item_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class MailFolderState(Base):
    """How far a folder of an account has been read: UIDVALIDITY and the highest UID seen.

    If the server reports another UIDVALIDITY, the UIDs are void and the folder is read again
    from the start window (duplicates are ruled out by the identity of the mails).
    """

    __tablename__ = "mail_folder_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    folder: Mapped[str] = mapped_column(String(100), primary_key=True)
    uid_validity: Mapped[int] = mapped_column(BigInteger)
    last_uid: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


MAIL_SORT_LOG_STATUSES = ("pending", "moved", "restore", "restored")
MAIL_SORT_QUESTION_STATUSES = ("open", "sort", "keep", "expired")


class MailSortState(Base):
    """When the sorting of an account was first seen switched on: start of the trial mode."""

    __tablename__ = "mail_sort_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MailSortLog(Base):
    """One row per mail that was (or is about to be) moved into the sort folder.

    ``status``: ``pending`` (written before the move, so a crash loses nothing), ``moved``,
    ``restore`` (the user asked to bring it back, not done yet), ``restored``. Sender, subject,
    Message-ID and the reason are personal and encrypted in ``payload`` (level 2). A row of a
    restored mail stays: that mail is never moved automatically again.
    """

    __tablename__ = "mail_sort_log"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "mail_id"], ["mail_messages.user_id", "mail_messages.id"]),
        CheckConstraint(
            "status IN ('pending', 'moved', 'restore', 'restored')", name="status_known"
        ),
        CheckConstraint("reason IN ('auto', 'answer')", name="reason_known"),
        CheckConstraint("confidence BETWEEN 0 AND 100", name="confidence_range"),
        Index("ix_mail_sort_log_time", "user_id", "moved_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mail_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str] = mapped_column(String(6))
    confidence: Mapped[int] = mapped_column(SmallInteger)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    moved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MailSortQuestion(Base):
    """A mail the model is not sure about: asked in the briefing, answered in the app.

    ``status``: ``open``, ``sort`` (answered: move it), ``keep`` (answered: leave it), ``expired``.
    A mail has at most one question, so it is never asked twice. Sender, subject and summary
    are encrypted in ``payload`` (level 2).
    """

    __tablename__ = "mail_sort_questions"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "mail_id"], ["mail_messages.user_id", "mail_messages.id"]),
        CheckConstraint("status IN ('open', 'sort', 'keep', 'expired')", name="status_known"),
        CheckConstraint("confidence BETWEEN 0 AND 100", name="confidence_range"),
        Index("ix_mail_sort_questions_status", "user_id", "status", "created_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mail_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(7))
    confidence: Mapped[int] = mapped_column(SmallInteger)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MailSortRule(Base):
    """Explicit rule from an answer: a sender or a domain is always or never sorted out.

    The value is personal and encrypted in ``payload`` (no hash, so it cannot be guessed from
    the table). Rules are listed and deleted in the app.
    """

    __tablename__ = "mail_sort_rules"
    __table_args__ = (
        CheckConstraint("kind IN ('sender', 'domain')", name="kind_known"),
        CheckConstraint("verdict IN ('always', 'never')", name="verdict_known"),
        Index("ix_mail_sort_rules_user", "user_id"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(6))
    verdict: Mapped[str] = mapped_column(String(6))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class MailSortLabel(Base):
    """What the user decided about a mail (training data of the model): advertising or not.

    The features of the mail (tokens) are encrypted in ``payload`` (level 2), so the model can
    be trained again without reading the mail.
    """

    __tablename__ = "mail_sort_labels"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "mail_id"], ["mail_messages.user_id", "mail_messages.id"]),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mail_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    is_promotional: Mapped[bool] = mapped_column(Boolean)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class MailSortModel(Base):
    """The model of a user (level 2): counts per feature, a pure function of the labels."""

    __tablename__ = "mail_sort_models"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    label_count: Mapped[int] = mapped_column(Integer)
    trained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


MAIL_CLEANUP_JOB_STATUSES = ("running", "done", "cancelled")
MAIL_CLEANUP_ITEM_STATUSES = ("new", "proposed", "skipped", "sort", "keep")


class MailCleanupJob(Base):
    """The one-time tidy-up of the older inbox of an account (docs/MAIL-SORTIEREN.md).

    One row per account. ``days`` is the window that is read back, ``per_run`` how many mails
    one stage reads. ``status``: ``running``, ``done``, ``cancelled`` (the user stopped it).
    ``error`` is a fixed text without mail content.
    """

    __tablename__ = "mail_cleanup_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'done', 'cancelled')", name="status_known"),
        CheckConstraint("days BETWEEN 1 AND 1095", name="days_range"),
        CheckConstraint("per_run BETWEEN 1 AND 5000", name="per_run_range"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    status: Mapped[str] = mapped_column(String(10))
    days: Mapped[int] = mapped_column(Integer)
    per_run: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(300))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MailCleanupFolder(Base):
    """How far the older mails of one folder are read: the highest UID done (UIDs of a folder
    are read in ascending order) and how many mails the window held when it was first looked
    at. A new UIDVALIDITY starts the folder again (the mails are known by identity)."""

    __tablename__ = "mail_cleanup_folders"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    folder: Mapped[str] = mapped_column(String(100), primary_key=True)
    uid_validity: Mapped[int] = mapped_column(BigInteger)
    last_uid: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    total: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    fetched: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    is_sent: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    done: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class MailCleanupGroup(Base):
    """A group of old mails of one sender domain that the user confirms together. The domain
    and a display name are personal and encrypted in ``payload`` (level 2, no hash, so the
    table does not reveal who writes to the user)."""

    __tablename__ = "mail_cleanup_groups"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class MailCleanupItem(Base):
    """One old inbox mail in the tidy-up. Registered when it is read, before its index row
    exists (so the ongoing sorting and the classification leave it alone from the start;
    therefore no foreign key to ``mail_messages``).

    ``status``: ``new`` (not rated yet), ``proposed`` (belongs to a group, waits for the
    answer), ``skipped`` (protected, not advertising, or not movable), ``sort`` (the user said
    sort it out: the next run moves it), ``keep``. ``ai_at`` is set when the mail was given to
    the language model (own daily limit).
    """

    __tablename__ = "mail_cleanup_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "group_id"], ["mail_cleanup_groups.user_id", "mail_cleanup_groups.id"]
        ),
        CheckConstraint(
            "status IN ('new', 'proposed', 'skipped', 'sort', 'keep')", name="status_known"
        ),
        CheckConstraint("confidence BETWEEN 0 AND 100", name="confidence_range"),
        Index("ix_mail_cleanup_items_status", "user_id", "account_key", "status"),
        Index("ix_mail_cleanup_items_group", "user_id", "group_id"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mail_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    account_key: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(8))
    group_id: Mapped[UUID | None] = mapped_column(Uuid)
    confidence: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    ai_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


CALENDAR_CHANGE_KINDS = ("new", "changed", "deleted")


class CalendarEvent(Base):
    """Calendar event of the user (level 2), state after the latest snapshot.

    Start, end and all-day flag are readable for queries; everything personal (title, location,
    notes, calendar name, status, attendees) is in ``details``, encrypted. ``event_key`` is the
    hash of the app ID. ``deleted_at`` is set when the event is missing from a snapshot whose
    window covers it (deleted rows stay as the basis for the change log).
    """

    __tablename__ = "calendar_events"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        UniqueConstraint("user_id", "event_key"),
        CheckConstraint("starts_at <= ends_at", name="span_ordered"),
        Index("ix_calendar_events_start", "user_id", "starts_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    event_key: Mapped[bytes] = mapped_column(LargeBinary)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    all_day: Mapped[bool] = mapped_column(Boolean)
    details: Mapped[bytes] = mapped_column(LargeBinary)
    # Raw item of the snapshot that last changed this row.
    raw_item_id: Mapped[int] = mapped_column(BigInteger)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CalendarChange(Base):
    """Change log of the comparison of snapshots (technical fields only, no content).

    ``urgent``: the event starts within 24 hours (or is running) at the time of the snapshot,
    so the change needs a prompt notice for the briefing.
    """

    __tablename__ = "calendar_changes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "event_id"], ["calendar_events.user_id", "calendar_events.id"]
        ),
        CheckConstraint("kind IN ('new', 'changed', 'deleted')", name="kind_known"),
        Index("ix_calendar_changes_detected", "user_id", "detected_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    event_id: Mapped[UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(16))
    urgent: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CalendarState(Base):
    """Newest snapshot applied per user. An older snapshot (late retry) is ignored, so it
    cannot undo newer changes."""

    __tablename__ = "calendar_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    last_generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


UNTIS_STATUSES = ("normal", "cancelled", "substitution", "changed")


class UntisLesson(Base):
    """Lesson of the school timetable (level 2), state after the latest retrieval.

    Date, times and status are readable for queries; subject, teachers, rooms, classes and the
    substitution text are in ``details``, encrypted. ``lesson_key`` is a hash of the WebUntis
    lesson ID, date and start time. ``deleted_at`` is set when a lesson inside the retrieved
    period is gone from the answer (the row stays as the basis for the change log).
    """

    __tablename__ = "untis_lessons"
    __table_args__ = (
        ForeignKeyConstraint(["user_id", "raw_item_id"], ["raw_items.user_id", "raw_items.id"]),
        UniqueConstraint("user_id", "lesson_key"),
        CheckConstraint("starts_at <= ends_at", name="span_ordered"),
        CheckConstraint(
            "status IN ('normal', 'cancelled', 'substitution', 'changed')", name="status_known"
        ),
        Index("ix_untis_lessons_date", "user_id", "lesson_date"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    lesson_key: Mapped[bytes] = mapped_column(LargeBinary)
    lesson_date: Mapped[date] = mapped_column(Date)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))
    details: Mapped[bytes] = mapped_column(LargeBinary)
    raw_item_id: Mapped[int] = mapped_column(BigInteger)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UntisChange(Base):
    """Change log of the timetable comparison (technical fields only, no content).

    One row per detected change, so a change is reported exactly once. ``urgent``: the lesson
    is today or tomorrow, so the change needs an immediate notice.
    """

    __tablename__ = "untis_changes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "lesson_id"], ["untis_lessons.user_id", "untis_lessons.id"]
        ),
        CheckConstraint("kind IN ('new', 'changed', 'cancelled', 'deleted')", name="kind_known"),
        Index("ix_untis_changes_detected", "user_id", "detected_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    lesson_id: Mapped[UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(16))
    urgent: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lesson_date: Mapped[date] = mapped_column(Date)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16))


class UntisState(Base):
    """Per user: hash of the last stored retrieval (skips unchanged answers) and the newest
    retrieval applied (a late retry of an older one is ignored)."""

    __tablename__ = "untis_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    last_fetch_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    last_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


SOURCE_KINDS = ("mail_imap", "untis", "rss", "whoop")


class SourceConfig(Base):
    """A data source of one user, set up in the app (see docs/QUELLEN.md).

    ``settings`` is JSON in a fixed schema per ``kind`` (validated before it is stored).
    It never contains secrets: those live in ``source_secrets``.
    """

    __tablename__ = "source_configs"
    __table_args__ = (
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        UniqueConstraint("user_id", "source_key"),
        CheckConstraint("kind IN ('mail_imap', 'untis', 'rss', 'whoop')", name="kind_known"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(20))
    # Stable technical name chosen once, e.g. "ionos_privat" (monitoring key ``mail.<key>``).
    source_key: Mapped[str] = mapped_column(String(40))
    display_name: Mapped[str] = mapped_column(String(100))
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class SourceSecret(Base):
    """Secret of a source (e.g. a password), level 2, encrypted with the purpose
    ``source-secret``. Write only: no endpoint returns it, not even in part."""

    __tablename__ = "source_secrets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "source_id"],
            ["source_configs.user_id", "source_configs.id"],
            ondelete="CASCADE",
        ),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    source_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    secret_blob: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class SourceAudit(Base):
    """Audit trail of changes to sources and secrets: time, device and kind of change,
    never the content."""

    __tablename__ = "source_audit"
    __table_args__ = (Index("ix_source_audit_time", "user_id", "occurred_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Empty for actions without a device (server commands, the WHOOP callback).
    device_id: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(40))
    kind: Mapped[str | None] = mapped_column(String(20))
    source_key: Mapped[str | None] = mapped_column(String(40))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class OAuthState(Base):
    """One-time value of a started OAuth login (only a hash is stored, see api/sources.py)."""

    __tablename__ = "oauth_states"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


KG_KINDS = ("person", "place", "organization", "topic", "event")
KG_STATES = ("active", "muted", "deleted")
KG_SOURCE_TYPES = ("mail", "news", "calendar", "untis")


class KgEntity(Base):
    """Entity of the knowledge base (level 2): person, place, organization, topic or event.

    Names, spellings, mail addresses and dates are personal and encrypted in ``payload``.
    ``muted`` entities stay but are never used for links; ``deleted`` entities are tombstones
    (names only, no mentions or links) so that recognition does not create them again.
    """

    __tablename__ = "kg_entities"
    __table_args__ = (
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        CheckConstraint(
            "kind IN ('person', 'place', 'organization', 'topic', 'event')", name="kind_known"
        ),
        CheckConstraint("state IN ('active', 'muted', 'deleted')", name="state_known"),
        Index("ix_kg_entities_user_kind", "user_id", "kind"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(14))
    state: Mapped[str] = mapped_column(String(8), server_default="active")
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class KgMention(Base):
    """One place where an entity occurs (a mail, an article, an event, a lesson).

    ``source_id`` is the id of the item in its own table. The surface form and a short context
    are encrypted in ``payload``. The unique key makes a repeated run harmless.
    """

    __tablename__ = "kg_mentions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "entity_id"], ["kg_entities.user_id", "kg_entities.id"], ondelete="CASCADE"
        ),
        UniqueConstraint("user_id", "entity_id", "source_type", "source_id", "relation"),
        CheckConstraint(
            "source_type IN ('mail', 'news', 'calendar', 'untis')", name="source_known"
        ),
        CheckConstraint(SENSITIVITY_CHECK, name="sensitivity_range"),
        Index("ix_kg_mentions_source", "user_id", "source_type", "source_id"),
        Index("ix_kg_mentions_entity", "user_id", "entity_id", "seen_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    entity_id: Mapped[UUID] = mapped_column(Uuid)
    source_type: Mapped[str] = mapped_column(String(10))
    source_id: Mapped[str] = mapped_column(String(64))
    # sender, mentioned, attendee, location, teacher, subject, event, ...
    relation: Mapped[str] = mapped_column(String(16))
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Date an event entity refers to, if the source names one.
    occurs_on: Mapped[date | None] = mapped_column(Date)
    sensitivity: Mapped[int] = mapped_column(SmallInteger)
    payload: Mapped[bytes] = mapped_column(LargeBinary)


class KgProcessed(Base):
    """Items already read into the knowledge base (per version of the recognition)."""

    __tablename__ = "kg_processed"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(10), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class KgSuggestion(Base):
    """Uncertain merge of two entities. ``rejected`` doubles as "never merge these two"
    (also set when the user separates an entity)."""

    __tablename__ = "kg_suggestions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "entity_a"], ["kg_entities.user_id", "kg_entities.id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["user_id", "entity_b"], ["kg_entities.user_id", "kg_entities.id"], ondelete="CASCADE"
        ),
        UniqueConstraint("user_id", "entity_a", "entity_b"),
        CheckConstraint("state IN ('open', 'accepted', 'rejected')", name="state_known"),
        CheckConstraint("score BETWEEN 0 AND 1", name="score_range"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    entity_a: Mapped[UUID] = mapped_column(Uuid)
    entity_b: Mapped[UUID] = mapped_column(Uuid)
    score: Mapped[float] = mapped_column(Float)
    state: Mapped[str] = mapped_column(String(8), server_default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class KgLink(Base):
    """Cross reference found by a rule, with the reason as readable text (encrypted).

    ``link_key`` (hash of rule and the two items) makes finding the same link again harmless.
    ``expires_on`` is the day after which the link is no longer interesting.
    """

    __tablename__ = "kg_links"
    __table_args__ = (
        UniqueConstraint("user_id", "link_key"),
        Index("ix_kg_links_expires", "user_id", "expires_on"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    link_key: Mapped[bytes] = mapped_column(LargeBinary)
    rule: Mapped[str] = mapped_column(String(24))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    expires_on: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class KgLinkEntity(Base):
    """Which entities a link is about (to find the links of an entity)."""

    __tablename__ = "kg_link_entities"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "link_id"], ["kg_links.user_id", "kg_links.id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["user_id", "entity_id"], ["kg_entities.user_id", "kg_entities.id"], ondelete="CASCADE"
        ),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    link_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    entity_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)


class SearchChunk(Base):
    """Index entry of the semantic search (server/processing/search_index.py), level 1 or 2.

    One row per item (mail, article, appointment, briefing, entity). Title, text and the
    shown snippet are encrypted in ``payload`` (always with the level 2 key); readable are only
    the technical fields and the vector. The vector is not encrypted because the database has
    to compare it (see docs/SUCHE.md for the trade-off). Level 3 never gets here.

    There is no foreign key to the source (the sources live in five tables); the indexing run
    deletes entries whose source is gone. ``content_hash`` shows a changed source, ``model``
    a changed embedding model; both lead to a new embedding.
    """

    __tablename__ = "search_chunks"
    __table_args__ = (
        CheckConstraint("sensitivity BETWEEN 1 AND 2", name="sensitivity_range"),
        CheckConstraint(
            "source_type IN ('mail', 'news', 'calendar', 'briefing', 'entity')",
            name="source_known",
        ),
        CheckConstraint("octet_length(content_hash) = 32", name="hash_length"),
        Index("ix_search_chunks_time", "user_id", "source_type", "occurred_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(10), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sensitivity: Mapped[int] = mapped_column(SmallInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content_hash: Mapped[bytes] = mapped_column(LargeBinary)
    model: Mapped[str] = mapped_column(String(100))
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    indexed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


TOPIC_STATES = ("suggested", "active", "muted", "ended", "expired")
TOPIC_UPDATE_STATES = ("candidate", "update", "repeat")


class FollowedTopic(Base):
    """Topic the user follows (docs/THEMEN.md), level 2.

    Name, keywords and the running summary are personal and encrypted in ``payload``.
    ``suggested`` topics wait for the confirmation of the user, ``muted`` ones are still
    followed but stay out of feed and briefing, ``ended`` were ended by the user and
    ``expired`` ran out after ``expire_days`` without news.
    """

    __tablename__ = "followed_topics"
    __table_args__ = (
        UniqueConstraint("user_id", "id"),  # target of composite foreign keys
        CheckConstraint(
            "state IN ('suggested', 'active', 'muted', 'ended', 'expired')", name="state_known"
        ),
        CheckConstraint("origin IN ('auto', 'manual')", name="origin_known"),
        CheckConstraint("expire_days BETWEEN 7 AND 365", name="expire_days_range"),
        Index("ix_followed_topics_state", "user_id", "state"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    state: Mapped[str] = mapped_column(String(10))
    origin: Mapped[str] = mapped_column(String(6))
    # Article the topic came from (no foreign key: articles are deleted after the retention).
    seed_article_id: Mapped[UUID | None] = mapped_column(Uuid)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    expire_days: Mapped[int] = mapped_column(SmallInteger, server_default=text("90"))
    # Start of the expiry: last real news (or the start of following).
    last_news_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_search_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class TopicUpdate(Base):
    """One article checked against a followed topic.

    ``candidate`` matched the keywords and waits for the judgement of the model, ``update`` is a
    real new event (text and review in the encrypted ``payload``), ``repeat`` only repeats what
    is known. The unique key makes a repeated run harmless. ``article_id`` has no foreign key on
    purpose: the history outlives the article.
    """

    __tablename__ = "topic_updates"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "topic_id"],
            ["followed_topics.user_id", "followed_topics.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("state IN ('candidate', 'update', 'repeat')", name="state_known"),
        Index("ix_topic_updates_topic", "user_id", "topic_id", "found_at"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    topic_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    article_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    state: Mapped[str] = mapped_column(String(10))
    payload: Mapped[bytes | None] = mapped_column(LargeBinary)
    found_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
