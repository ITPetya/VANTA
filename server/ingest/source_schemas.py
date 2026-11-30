"""Schemas of the sources a user sets up in the app (see docs/QUELLEN.md).

Strict like every public schema: fixed types, ranges and lengths, unknown fields are
rejected. The address checks keep the server from being used as a stepping stone into the
home network (SECURITY.md): only public host names, no IP addresses, fixed ports.
"""

import asyncio
import ipaddress
import re
import socket
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

SourceKind = Literal["mail_imap", "untis", "rss", "whoop"]
KINDS: tuple[str, ...] = ("mail_imap", "untis", "rss", "whoop")
# Kinds that may exist once per user (their connector keeps one state per user).
SINGLE_KINDS = ("untis", "rss", "whoop")
# Kinds that take a password (write only).
SECRET_KINDS = ("mail_imap", "untis")

MAX_FEEDS = 50
MAX_SECRET_LENGTH = 200

KeyStr = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,40}$")]
NameStr = Annotated[str, StringConstraints(min_length=1, max_length=100)]

_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
# Names that only exist inside a home or company network.
_LOCAL_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".intranet",
    ".lan",
    ".home",
    ".home.arpa",
    ".corp",
    ".private",
    ".ts.net",
    ".onion",
    ".test",
    ".example",
    ".invalid",
    ".arpa",
)


def validate_public_hostname(value: str) -> str:
    """Lower case host name, or ValueError.

    Only a name with at least two labels is accepted: no IP address (not even a public one),
    no port, no path, no name that only exists locally.
    """
    host = value.strip().lower().rstrip(".")
    if not host or len(host) > 253:
        raise ValueError("host must be a host name")
    if not host.isascii():
        raise ValueError("host must be an ASCII host name")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise ValueError("host must be a name, not an IP address")
    labels = host.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.match(label) for label in labels):
        raise ValueError("host must be a valid host name")
    if labels[-1].isdigit():
        raise ValueError("host must be a name, not an address")
    if any(host.endswith(suffix) for suffix in _LOCAL_SUFFIXES):
        raise ValueError("host must be a public name")
    return host


def is_public_address(value: str) -> bool:
    """True for an address that is routable on the internet (not private, loopback, link
    local, shared, reserved, multicast; IPv4 mapped IPv6 is unwrapped first)."""
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


def ensure_public_resolution_sync(host: str, port: int) -> None:
    """Raises ValueError unless every address of ``host`` is public.

    Guards against a public looking name that points into the home network (DNS). Called
    right before the server connects (the gap until the connection itself is small, and the
    host firewall of SECURITY.md is the second barrier).
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("host name cannot be resolved") from None
    addresses = {str(info[4][0]) for info in infos}
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise ValueError("host name points to a non-public address")


async def ensure_public_resolution(host: str, port: int) -> None:
    await asyncio.to_thread(ensure_public_resolution_sync, host, port)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MailImapSettings(_Strict):
    host: Annotated[str, StringConstraints(max_length=253)]
    # Only IMAP over TLS. Plain text and other ports are not offered.
    port: Literal[993] = 993
    user: Annotated[str, StringConstraints(pattern=r"^[ -~]{1,254}$")]
    # ASCII folder names without quote and backslash.
    folders: list[Annotated[str, StringConstraints(pattern=r"^[ -!#-\[\]-~]{1,100}$")]] = ["INBOX"]
    # Sorting out advertising (docs/MAIL-SORTIEREN.md): off by default, per account.
    sort_enabled: bool = False
    # Target folder of sorted out mails; "/" stands for the separator of the server.
    sort_folder: Annotated[str, StringConstraints(pattern=r"^[ -!#-\[\]-~]{1,100}$")] = (
        "VANTA/Aussortiert"
    )
    # Days at the start in which nothing is moved automatically (only asking and learning).
    sort_trial_days: Annotated[int, Field(ge=0, le=60)] = 7
    # At most this many automatic moves per 24 hours.
    sort_daily_limit: Annotated[int, Field(ge=1, le=500)] = 50

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        return validate_public_hostname(value)

    @field_validator("folders")
    @classmethod
    def _folders(cls, value: list[str]) -> list[str]:
        if not 1 <= len(value) <= 20:
            raise ValueError("1 to 20 folders")
        if len(set(value)) != len(value):
            raise ValueError("folders must be unique")
        return value

    @model_validator(mode="after")
    def _sort_folder(self) -> "MailImapSettings":
        # The target folder must not be read as a source (moved mails would come back as
        # new mails) and must not be the inbox itself.
        if self.sort_folder.upper() == "INBOX" or self.sort_folder in self.folders:
            raise ValueError("sort_folder must differ from INBOX and from the read folders")
        return self


class UntisSettings(_Strict):
    # Only WebUntis hosts: "<name>.webuntis.com".
    server: Annotated[str, StringConstraints(max_length=253)]
    school: Annotated[str, StringConstraints(pattern=r"^[ -~]{1,100}$")]
    user: Annotated[str, StringConstraints(pattern=r"^[ -~]{1,100}$")]

    @field_validator("server")
    @classmethod
    def _server(cls, value: str) -> str:
        host = validate_public_hostname(value)
        if not host.endswith(".webuntis.com") or host == ".webuntis.com":
            raise ValueError("server must be a *.webuntis.com host")
        return host


def validate_feed_url(value: str) -> str:
    """https only, public host name, no credentials, standard port, no fragment."""
    if len(value) > 2000 or not value.isascii() or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("feed url must be a plain ASCII address")
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise ValueError("feed url must use https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("feed url must not contain credentials")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("feed url has an invalid port") from None
    if port not in (None, 443):
        raise ValueError("feed url must use port 443")
    validate_public_hostname(parts.hostname or "")
    if parts.fragment:
        raise ValueError("feed url must not have a fragment")
    return value


class FeedSettings(_Strict):
    # Stable technical name, part of the monitoring key ``news.<key>``.
    key: KeyStr
    # Name of the source as shown in the app, e.g. "Beispielzeitung".
    name: NameStr
    # Section (Rubrik) of all entries of this feed.
    section: NameStr | None = None
    url: str
    enabled: bool = True
    # Entries marked with one of these words count as paid content.
    paywall_markers: list[Annotated[str, StringConstraints(min_length=1, max_length=50)]] = []

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_feed_url(value)

    @field_validator("paywall_markers")
    @classmethod
    def _markers(cls, value: list[str]) -> list[str]:
        if len(value) > 20:
            raise ValueError("at most 20 markers")
        return value


class RssSettings(_Strict):
    feeds: list[FeedSettings] = []

    @model_validator(mode="after")
    def _check(self) -> "RssSettings":
        if len(self.feeds) > MAX_FEEDS:
            raise ValueError(f"at most {MAX_FEEDS} feeds")
        keys = [feed.key for feed in self.feeds]
        if len(set(keys)) != len(keys):
            raise ValueError("feed keys must be unique")
        return self


class WhoopSettings(_Strict):
    """No settings: the login runs over OAuth, the tokens are stored separately."""


SETTINGS_MODELS: dict[str, type[BaseModel]] = {
    "mail_imap": MailImapSettings,
    "untis": UntisSettings,
    "rss": RssSettings,
    "whoop": WhoopSettings,
}


def validate_settings(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """Settings of a kind in their normal form. Raises ValueError (message without values)."""
    model = SETTINGS_MODELS.get(kind)
    if model is None:
        raise ValueError("unknown kind")
    try:
        return model.model_validate(data).model_dump(mode="json")
    except ValidationError as exc:
        # Locations and types only: input values could contain secrets.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'settings'}: {err['type']}"
            for err in exc.errors()
        )
        raise ValueError(problems) from None


Secret = Annotated[SecretStr, StringConstraints(min_length=1, max_length=MAX_SECRET_LENGTH)]
_SECRET_ADAPTER: TypeAdapter[str] = TypeAdapter(
    Annotated[str, StringConstraints(min_length=1, max_length=MAX_SECRET_LENGTH)]
)


def validate_secret(value: str) -> str:
    """Password in its allowed form (one line without control characters)."""
    secret = _SECRET_ADAPTER.validate_python(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in secret):
        raise ValueError("secret must not contain control characters")
    return secret
