"""Server configuration, read from environment variables (.env)."""

from datetime import time
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    """Settings needed by the server core. Real values only come from .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    vanta_timezone: str = "Europe/Berlin"
    vanta_user_id: int = Field(default=1, ge=1)

    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "vanta"
    postgres_user: str = "vanta"
    # No default on purpose: the server must not start with an empty password.
    postgres_password: SecretStr = Field(min_length=1)

    # Paths to key files (never the keys themselves). Checked when a key is first needed,
    # so the server can start without keys as long as no level 2 or 3 data is handled.
    vanta_key_level2_path: Path | None = None
    vanta_key_level3_path: Path | None = None

    # Device authentication (see docs/SIGNATUR.md).
    # Allowed difference between the request timestamp and the server clock.
    vanta_auth_tolerance_seconds: int = Field(default=60, ge=1, le=600)
    # Lifetime of a one-time registration code.
    vanta_registration_code_ttl_seconds: int = Field(default=600, ge=60, le=86400)
    # Offers /internal/devices/register on the public (Tailscale) listener as well, so a new
    # iPhone can register. Only switch on while registering a device, then off again.
    # The endpoint stays protected by the one-time code.
    vanta_allow_registration: bool = False

    # WHOOP connector (see docs/WHOOP.md). Credentials of the own WHOOP developer app.
    whoop_client_id: str = ""
    whoop_client_secret: SecretStr | None = None
    # Must match the redirect URI registered in the developer app. No endpoint has to exist
    # behind it: the login command reads the address from the browser.
    whoop_redirect_uri: str = ""
    # Seconds between two runs of the scheduled sync (at most one hour: the source is
    # registered with monitoring as hourly).
    whoop_sync_interval_seconds: int = Field(default=3600, ge=300, le=3600)
    # How far back the very first sync reaches, in days.
    whoop_initial_days: int = Field(default=30, ge=1, le=365)

    # News connector (see docs/NEWS.md). The feeds are set up per user in the app.
    # Seconds between two retrievals of all feeds (30 to 60 minutes).
    news_fetch_interval_seconds: int = Field(default=1800, ge=600, le=3600)
    # Articles without interaction (opened or dismissed) are deleted after this many days.
    news_retention_days: int = Field(default=30, ge=1, le=3650)

    # Untis connector (see docs/UNTIS.md). Server, school, user and password are set up per
    # user in the app.
    # Period: today up to this many days ahead.
    untis_days_ahead: int = Field(default=14, ge=1, le=60)
    # Seconds between two retrievals on school days between the start and end hour (local time)
    # and otherwise (at most one hour: the source is registered with monitoring as hourly).
    untis_school_interval_seconds: int = Field(default=900, ge=300, le=3600)
    untis_idle_interval_seconds: int = Field(default=3600, ge=900, le=3600)
    untis_school_start_hour: int = Field(default=6, ge=0, le=23)
    untis_school_end_hour: int = Field(default=15, ge=1, le=24)
    untis_timeout_seconds: int = Field(default=30, ge=5, le=300)

    # Local text recognition for lab reports (Tesseract language pack, see docs/LABOR.md).
    vanta_ocr_language: str = Field(default="deu", pattern=r"^[a-z_]{3,20}(\+[a-z_]{3,20})*$")

    # Trend logic (see docs/TRENDS.md): personal normal value and deviation.
    # Sliding window for the normal value (median and MAD), in days.
    trend_window_days: int = Field(default=28, ge=14, le=90)
    # Minimum number of days with values in the window, otherwise no statement.
    trend_min_days: int = Field(default=14, ge=7, le=90)
    # Single strong deviation: robust z value on the unfavourable side.
    trend_spike_z: float = Field(default=3.0, ge=1.5, le=10)
    # Lasting deviation: this many days in a row beyond ``trend_streak_z`` on the same side.
    trend_streak_days: int = Field(default=3, ge=2, le=14)
    trend_streak_z: float = Field(default=1.0, ge=0.5, le=5)
    # Trend: slope over this many days; flagged if the change reaches ``trend_slope_z``.
    trend_slope_days: int = Field(default=10, ge=7, le=14)
    trend_slope_z: float = Field(default=1.5, ge=0.5, le=10)
    # The same kind of finding for the same series is not repeated within this many days.
    trend_repeat_days: int = Field(default=7, ge=1, le=30)
    # Newest value may be at most this many days old, otherwise no statement.
    trend_max_age_days: int = Field(default=2, ge=1, le=7)
    # Name (case-insensitive) of the Apple Health origin of the WHOOP app. Its series are
    # skipped for types the WHOOP API delivers as well, so nothing is reported twice.
    trend_whoop_healthkit_origin: str = Field(default="whoop", min_length=1, max_length=100)
    # Seconds between two scheduled runs (at most one hour: the source "trends" is
    # registered with monitoring as hourly).
    trend_interval_seconds: int = Field(default=3600, ge=300, le=3600)

    # Sensor monitoring per measurement type (see docs/SENSOREN.md). JSON file with the
    # expected frequencies (template: config.example/sensors.json); empty means start values.
    vanta_sensor_config_path: Path | None = None
    # Origins silent for longer than this many days are no longer monitored (e.g. old watch).
    sensor_give_up_days: int = Field(default=30, ge=1, le=365)

    # LLM access through Claude Code in headless mode (see docs/KI.md). The token file holds
    # the output of ``claude setup-token``; the token itself never goes into .env.
    vanta_llm_token_path: Path | None = None
    # Command of the Claude Code CLI (the "llm" compose service provides it).
    vanta_llm_command: str = Field(default="claude", min_length=1, max_length=200)
    # Model per task. Small model for classification, larger one for briefings.
    vanta_llm_model_classify: str = Field(default="haiku", min_length=1, max_length=100)
    vanta_llm_model_briefing: str = Field(default="sonnet", min_length=1, max_length=100)
    # Upper limit of CLI calls per day (every attempt counts). The subscription quota is shared
    # with interactive use, so keep it low.
    vanta_llm_daily_limit: int = Field(default=100, ge=1, le=10000)
    # Seconds to wait for one CLI call.
    vanta_llm_timeout_seconds: int = Field(default=180, ge=10, le=1800)
    # Pause after a rate limit without a known reset time, and after a login error.
    vanta_llm_retry_minutes: int = Field(default=60, ge=5, le=1440)
    # Attempts per call when the output is not valid (each attempt counts against the limit).
    vanta_llm_max_attempts: int = Field(default=2, ge=1, le=5)

    # Classification of mails and articles by the LLM (see docs/EINORDNUNG.md).
    # Items per LLM call (every call uses quota, so batches).
    vanta_classify_batch_size: int = Field(default=20, ge=1, le=50)
    # Upper limit of LLM calls in one run of one user.
    vanta_classify_max_calls: int = Field(default=10, ge=1, le=100)
    # Local times (``VANTA_TIMEZONE``) of the batch runs, comma separated. They lie ahead of the
    # cut-off of the time windows (ROADMAP section 6): morning at night, break about 10:30,
    # evening about 18:00.
    vanta_classify_batch_times: str = Field(
        default="04:00,10:00,17:30", pattern=r"^\d{2}:\d{2}(,\d{2}:\d{2})*$", max_length=100
    )
    # Minutes between two urgency checks of new mails (headers and start of the text only).
    vanta_classify_urgent_minutes: int = Field(default=15, ge=1, le=240)
    # Characters of the mail text that the urgency check sees.
    vanta_classify_urgent_chars: int = Field(default=600, ge=0, le=5000)
    # Characters of the mail text that the full analysis sees.
    vanta_classify_text_chars: int = Field(default=6000, ge=500, le=20000)

    # Interest profile (see docs/INTERESSEN.md).
    # Half-life of the weight of a signal in days (start value 30); pinned topics never decay.
    vanta_interest_half_life_days: int = Field(default=30, ge=1, le=365)
    # Local time (``VANTA_TIMEZONE``) of the nightly run.
    vanta_interest_run_time: str = Field(default="03:00", pattern=r"^\d{2}:\d{2}$")
    # Mail folders whose name contains one of these words (comma separated, any case) hold
    # mails the user wrote. Sent mails weigh more than received ones.
    vanta_interest_sent_folders: str = Field(default="sent,gesendet", min_length=1, max_length=200)

    # Knowledge base and cross references (see docs/WISSENSBASIS.md).
    # Half-life of the weight of a mention in days; older mentions fade but are not deleted.
    vanta_knowledge_half_life_days: int = Field(default=90, ge=1, le=730)
    # Minutes between two runs of the recognition.
    vanta_knowledge_interval_minutes: int = Field(default=30, ge=5, le=1440)

    # Semantic search (see docs/SUCHE.md).
    # Local embedding model. ``hash`` is an offline fallback without download (finds similar
    # spellings, no meaning); every other name is a model of the ``fastembed`` package. The
    # output size must be 384 (see EMBEDDING_DIMENSIONS in server/db/models.py).
    vanta_embed_model: str = Field(
        default="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        min_length=1,
        max_length=100,
    )
    # Folder for the downloaded model (a volume, so it survives container updates).
    vanta_embed_cache_dir: Path | None = None
    # Minutes between two indexing runs; items are embedded in stages (rounds of 50 per source).
    vanta_search_interval_minutes: int = Field(default=15, ge=5, le=1440)

    # Followed topics (see docs/THEMEN.md). Minutes between two follow-up runs.
    vanta_topics_interval_minutes: int = Field(default=30, ge=5, le=1440)
    # Targeted search in the public Google News RSS for the followed topics. Off by default:
    # the search words (the topics) leave the server when this is on.
    vanta_topics_web_search: bool = False

    # Morning briefing (see docs/BRIEFING.md).
    # Local time (``VANTA_TIMEZONE``) of the delivery window the briefing is made for.
    vanta_briefing_window: str = Field(default="07:00", pattern=r"^\d{2}:\d{2}$")
    # Break and evening briefing (docs/BRIEFING.md): window and cut-off time ("Annahmeschluss").
    # These briefings are composed at the cut-off and checked for freshness before the window.
    # Every user may override the times (table ``briefing_schedules``).
    vanta_briefing_break_window: str = Field(default="12:30", pattern=r"^\d{2}:\d{2}$")
    vanta_briefing_break_cutoff: str = Field(default="10:30", pattern=r"^\d{2}:\d{2}$")
    vanta_briefing_evening_window: str = Field(default="21:00", pattern=r"^\d{2}:\d{2}$")
    vanta_briefing_evening_cutoff: str = Field(default="18:00", pattern=r"^\d{2}:\d{2}$")
    # The briefing is composed this many minutes before the window ...
    vanta_briefing_compose_minutes: int = Field(default=30, ge=5, le=180)
    # ... and checked for freshness this many minutes before it (shorter than compose).
    vanta_briefing_check_minutes: int = Field(default=5, ge=1, le=60)
    # Learned delivery times (docs/BRIEFING.md, "Gelernte Zustellzeiten"). Sliding window in days
    # and the minimum number of readings per kind and day type; fewer keeps the start value.
    vanta_delivery_learning_days: int = Field(default=21, ge=7, le=90)
    vanta_delivery_min_observations: int = Field(default=7, ge=3, le=60)
    # Deliver this many minutes before the median reading time ...
    vanta_delivery_lead_minutes: int = Field(default=10, ge=0, le=60)
    # ... in steps of at most this many minutes per week ...
    vanta_delivery_max_step_minutes: int = Field(default=15, ge=5, le=60)
    # ... and never further than this from the start value.
    vanta_delivery_corridor_minutes: int = Field(default=120, ge=0, le=360)
    # Share of days with a slightly different time (trial), and how far it deviates.
    vanta_delivery_explore_share: float = Field(default=0.10, ge=0, le=0.5)
    vanta_delivery_explore_minutes: int = Field(default=20, ge=5, le=60)
    # Local hour of the nightly learning run.
    vanta_delivery_run_hour: int = Field(default=3, ge=0, le=5)
    # Quiet hours (local): no delivery time is learned into this span (may cross midnight).
    quiet_hours_start: str = Field(default="22:30", pattern=r"^\d{2}:\d{2}$")
    quiet_hours_end: str = Field(default="06:30", pattern=r"^\d{2}:\d{2}$")
    # Articles in the briefing and how old (hours) they may be.
    vanta_briefing_news_count: int = Field(default=5, ge=1, le=10)
    vanta_briefing_news_max_age_hours: int = Field(default=36, ge=1, le=168)
    # Important mails listed one by one; the rest is only counted.
    vanta_briefing_mail_count: int = Field(default=8, ge=1, le=20)
    # Mails of the last days count as new for the briefing.
    vanta_briefing_mail_days: int = Field(default=3, ge=1, le=14)
    # Deadlines from mails are shown this many days ahead.
    vanta_briefing_deadline_days: int = Field(default=7, ge=1, le=30)
    # Findings of the last days appear in the health part.
    vanta_briefing_health_days: int = Field(default=2, ge=1, le=14)

    # Push through a self hosted ntfy server (see docs/PUSH.md).
    # Address the server publishes to (inside the compose network); empty switches push off.
    ntfy_url: str = Field(default="", max_length=300)
    # Address the iPhone subscribes to (the Tailscale address of the ntfy server). Shown in the
    # app and in the QR code.
    ntfy_public_url: str = Field(default="", max_length=300)
    # Token with write access (used by the server) and read-only token (shown in the app).
    ntfy_publish_token: SecretStr | None = None
    ntfy_subscribe_token: SecretStr | None = None
    ntfy_timeout_seconds: int = Field(default=10, ge=2, le=60)
    # Address the tap on a message opens (URL scheme of the app).
    ntfy_click_url: str = Field(default="vanta://open", max_length=200)
    # Pushes per user and local day. Urgent ones and the test message are exempt.
    push_budget_per_day: int = Field(default=3, ge=0, le=50)

    # Self monitoring. The backup job touches this file after each successful backup.
    vanta_backup_marker_path: Path | None = None

    # Backup (see docs/BACKUP.md). The key file is a passphrase and must not live next
    # to the backups.
    vanta_backup_dir: Path | None = None
    vanta_backup_key_path: Path | None = None
    vanta_backup_keep: int = Field(default=14, ge=1)
    # Mail connector (see docs/MAIL.md). The accounts are set up per user in the app.
    # Seconds between two retrievals of all accounts.
    mail_fetch_interval_seconds: int = Field(default=300, ge=60, le=3600)
    # How far back the very first retrieval of a folder reaches, in days.
    mail_initial_days: int = Field(default=30, ge=1, le=365)
    # Text of a mail is cut after this many characters.
    mail_max_body_chars: int = Field(default=20000, ge=1000, le=200000)
    # Timeout of the IMAP connection in seconds.
    mail_timeout_seconds: int = Field(default=30, ge=5, le=300)

    # Sorting out advertising (see docs/MAIL-SORTIEREN.md). Per account switch, folder, trial
    # mode and daily limit are set in the app; these values hold for all accounts.
    # A mail younger than this is left alone (time for the classification).
    mail_sort_min_age_minutes: int = Field(default=10, ge=1, le=1440)
    # Confidence (0 to 100) from which a mail is moved automatically ...
    mail_sort_auto_threshold: int = Field(default=90, ge=50, le=100)
    # ... and from which it becomes a question in the briefing (below: nothing happens).
    mail_sort_ask_threshold: int = Field(default=60, ge=1, le=99)
    # Questions in one briefing at most.
    mail_sort_max_questions: int = Field(default=10, ge=1, le=20)
    # Only mails of the inbox from the last days are looked at.
    mail_sort_candidate_days: int = Field(default=14, ge=1, le=90)

    # One-time tidy-up of the older inbox (see docs/MAIL-SORTIEREN.md, "Älteren Posteingang
    # aufräumen"). Default of the window in days (the user may choose up to three years) ...
    mail_cleanup_default_days: int = Field(default=365, ge=1, le=1095)
    # ... mails read per stage (a stage runs with every retrieval run) ...
    mail_cleanup_per_run: int = Field(default=500, ge=1, le=5000)
    # ... mails moved per stage after the user confirmed a group ...
    mail_cleanup_move_batch: int = Field(default=100, ge=1, le=1000)
    # ... and the language model for unsure mails only: lowest confidence that is worth a call,
    # mails per call, mails per 24 hours (0 switches the model off for the tidy-up).
    mail_cleanup_ai_min_confidence: int = Field(default=30, ge=1, le=99)
    mail_cleanup_ai_batch: int = Field(default=10, ge=1, le=50)
    mail_cleanup_ai_daily_limit: int = Field(default=50, ge=0, le=1000)

    # Optional override of the dump command (e.g. "docker compose ... exec -T db pg_dump ...").
    vanta_backup_dump_command: str = ""
    # Uptime Kuma push URLs (secret tokens inside). Empty means no push for that source.
    kuma_push_ingest_health: SecretStr | None = None
    kuma_push_ingest_mail: SecretStr | None = None
    kuma_push_ingest_calendar: SecretStr | None = None
    kuma_push_ingest_news: SecretStr | None = None
    kuma_push_ingest_untis: SecretStr | None = None

    @model_validator(mode="after")
    def _check_trend_window(self) -> "Settings":
        if self.mail_sort_ask_threshold >= self.mail_sort_auto_threshold:
            raise ValueError("MAIL_SORT_ASK_THRESHOLD must be below MAIL_SORT_AUTO_THRESHOLD")
        if self.trend_min_days > self.trend_window_days:
            raise ValueError("TREND_MIN_DAYS must not exceed TREND_WINDOW_DAYS")
        if self.untis_school_start_hour >= self.untis_school_end_hour:
            raise ValueError("UNTIS_SCHOOL_START_HOUR must be before UNTIS_SCHOOL_END_HOUR")
        for name in (
            "vanta_briefing_window",
            "vanta_briefing_break_window",
            "vanta_briefing_break_cutoff",
            "vanta_briefing_evening_window",
            "vanta_briefing_evening_cutoff",
            "quiet_hours_start",
            "quiet_hours_end",
        ):
            try:
                time.fromisoformat(getattr(self, name))
            except ValueError as exc:
                raise ValueError(f"{name.upper()} is not a valid time") from exc
        if self.vanta_briefing_break_cutoff >= self.vanta_briefing_break_window:
            raise ValueError("VANTA_BRIEFING_BREAK_CUTOFF must be before the break window")
        if self.vanta_briefing_evening_cutoff >= self.vanta_briefing_evening_window:
            raise ValueError("VANTA_BRIEFING_EVENING_CUTOFF must be before the evening window")
        if self.vanta_briefing_check_minutes >= self.vanta_briefing_compose_minutes:
            raise ValueError(
                "VANTA_BRIEFING_CHECK_MINUTES must be smaller than VANTA_BRIEFING_COMPOSE_MINUTES"
            )
        return self

    @property
    def kuma_push_urls(self) -> dict[str, str]:
        """Push URL per source key; only sources with a configured URL appear."""
        candidates = {
            "health": self.kuma_push_ingest_health,
            "mail": self.kuma_push_ingest_mail,
            "calendar": self.kuma_push_ingest_calendar,
            "news": self.kuma_push_ingest_news,
            "untis": self.kuma_push_ingest_untis,
        }
        return {
            key: value.get_secret_value()
            for key, value in candidates.items()
            if value is not None and value.get_secret_value()
        }

    @property
    def database_url(self) -> str:
        """Async SQLAlchemy URL for the application and migrations."""
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)


@lru_cache
def get_settings() -> Settings:
    """Load settings once per process."""
    return Settings()
