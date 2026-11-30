"""Moving mails between the inbox and the VANTA folder (sorting out advertising).

This is the ONLY place where VANTA writes to a mailbox, and it writes exactly one thing: it
moves a mail between the inbox and the sort folder of the account (``UID MOVE``, RFC 6851).
Nothing is ever deleted, flagged, copied, appended or sent. The retrieval of the mails
(``server/ingest/mail.py``) stays strictly read-only; this module uses its own connection with
its own allowlist (``check_sort_command``).

Allowed on the wire, and nothing else:

* ``LOGIN``, ``CAPABILITY``, ``LIST`` (find the folder and its separator), ``LOGOUT``
* ``CREATE`` of the configured sort folder, only if it does not exist yet
* ``SELECT`` of the inbox and the sort folder, nothing else
* ``UID SEARCH`` (find a mail by UID and Message-ID)
* ``UID MOVE <uid> <folder>`` between exactly these two folders: from the inbox into the sort
  folder, or back. Without the MOVE capability of the server the sorting is off for the account
  (no COPY plus delete as a fallback).

A mail is identified by Message-ID, UID and UIDVALIDITY: before moving, the server must still
show that mail at that UID in that folder (the UIDs of the first retrieval can be void).
"""

import imaplib
import logging
import re
from typing import Any, Protocol

from server.ingest.mail import MailAccount, MailError, quote_folder

logger = logging.getLogger("vanta.mail.sort")

INBOX = "INBOX"

# imaplib does not know MOVE (RFC 6851) as a UID sub command. It is added here, in the one
# module that may use it; ``check_sort_command`` still restricts every call.
imaplib.Commands.setdefault("MOVE", ("SELECTED",))

_MESSAGE_ID = re.compile(r"^[!#-\[\]-~]{1,300}$")
_LIST_DELIMITER = re.compile(rb'^\((?:[^)]*)\)\s+(?:"((?:[^"\\]|\\.)*)"|NIL)\s+')


# Answer of imaplib: status and data. Defined here because the method ``list`` below hides
# the builtin inside the class body.
Reply = tuple[str, list[Any]]


class SortImapConnection(Protocol):
    """The part of ``imaplib.IMAP4`` that is used. The tests replace it with a fake server."""

    def login(self, user: str, password: str) -> Reply: ...

    def capability(self) -> Reply: ...

    def list(self, directory: str = ..., pattern: str = ...) -> Reply: ...

    def create(self, mailbox: str) -> Reply: ...

    def select(self, mailbox: str = ..., readonly: bool = ...) -> Reply: ...

    def response(self, code: str) -> Reply: ...

    def uid(self, command: str, *args: str) -> Reply: ...

    def logout(self) -> Reply: ...


def check_sort_command(command: str, args: tuple[str, ...], *, folders: tuple[str, str]) -> None:
    """Raise unless this UID command is a search or a move between the two sort folders.

    ``folders`` are the quoted names of the inbox and the sort folder. ``MOVE`` needs a UID
    and one of them as target. Everything else (``STORE``, ``COPY``, ``EXPUNGE``, ``FETCH``)
    is refused before it leaves the process.
    """
    name = command.upper()
    if name == "SEARCH":
        return
    if name == "MOVE" and len(args) == 2 and args[0].isdigit() and args[1] in folders:
        return
    raise MailError(f"IMAP command {name} is not allowed (sorting only moves)")


def parse_delimiter(data: list[Any]) -> str | None:
    """Hierarchy separator from a ``LIST`` answer, ``None`` if the server has none."""
    for item in data:
        if isinstance(item, bytes):
            found = _LIST_DELIMITER.match(item)
            if found and found.group(1):
                return found.group(1).decode("ascii", "replace").replace("\\", "")
    return None


def has_move(capabilities: list[Any]) -> bool:
    """The server announces MOVE (RFC 6851)."""
    words: set[str] = set()
    for item in capabilities:
        if isinstance(item, bytes):
            words.update(item.decode("ascii", "replace").upper().split())
    return "MOVE" in words


def _numbers(data: list[Any]) -> list[int]:
    found: list[int] = []
    for item in data:
        if isinstance(item, bytes):
            found.extend(int(part) for part in item.split() if part.isdigit())
    return found


class MailMover:
    """One logged-in connection that can only move mails between inbox and sort folder."""

    def __init__(self, connection: SortImapConnection, account: MailAccount) -> None:
        self._conn = connection
        self._account = account
        self._delimiter: str | None = None
        self._sort_folder = account.sort_folder
        # Name of the folder that is open right now (``INBOX`` or the sort folder).
        self._selected: str | None = None

    # -- Connection ---------------------------------------------------------------------

    def _connection_error(self, exc: BaseException) -> MailError:
        return MailError(
            f"Verbindung zu {self._account.host}:{self._account.port} für Konto "
            f"{self._account.key} fehlgeschlagen ({type(exc).__name__})"
        )

    def login(self, password: str) -> None:
        try:
            self._conn.login(self._account.user, password)
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"Anmeldung bei Konto {self._account.key} fehlgeschlagen: Benutzer oder "
                "Passwort wurde abgelehnt, siehe docs/MAIL.md"
            ) from exc
        except UnicodeError as exc:
            raise MailError(
                f"Anmeldung bei Konto {self._account.key} nicht möglich: Zeichen außerhalb "
                "von ASCII"
            ) from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc

    def supports_move(self) -> bool:
        try:
            typ, data = self._conn.capability()
        except imaplib.IMAP4.error as exc:
            raise MailError(f"IMAP CAPABILITY in Konto {self._account.key} fehlgeschlagen") from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc
        return typ == "OK" and has_move(data)

    # -- Folder -------------------------------------------------------------------------

    def _folder_name(self) -> str:
        """Name of the sort folder on the server: "/" of the setting becomes the separator."""
        separator = self._delimiter or "/"
        return self._sort_folder.replace("/", separator)

    def ensure_folder(self) -> None:
        """Find the separator with ``LIST`` and create the sort folder if it is missing."""
        try:
            typ, data = self._conn.list('""', '""')
            if typ == "OK":
                self._delimiter = parse_delimiter(data)
            name = quote_folder(self._folder_name())
            typ, data = self._conn.list('""', name)
            exists = typ == "OK" and any(isinstance(item, bytes) for item in data)
            if not exists:
                typ, _ = self._conn.create(name)
                if typ != "OK":
                    raise MailError(
                        f"Ordner {self._sort_folder} in Konto {self._account.key} konnte "
                        "nicht angelegt werden"
                    )
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"Ordner {self._sort_folder} in Konto {self._account.key} nicht nutzbar"
            ) from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc

    def _open(self, name: str) -> int:
        """Open the inbox or the sort folder (writable) and return its UIDVALIDITY."""
        server_name = self._folder_name()
        if name not in (INBOX, server_name):
            raise MailError("Only the inbox and the sort folder may be opened for sorting")
        try:
            typ, _ = self._conn.select(quote_folder(name))
            if typ != "OK":
                raise MailError(f"Ordner {name} in Konto {self._account.key} nicht lesbar")
            validity = _numbers(self._conn.response("UIDVALIDITY")[1])
        except imaplib.IMAP4.error as exc:
            raise MailError(f"Ordner {name} in Konto {self._account.key} nicht lesbar") from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc
        if not validity:
            raise MailError(f"Server meldet für Ordner {name} keine UIDVALIDITY")
        self._selected = name
        return validity[0]

    def _uid(self, command: str, *args: str) -> list[Any]:
        folders = (quote_folder(INBOX), quote_folder(self._folder_name()))
        check_sort_command(command, args, folders=folders)
        if command.upper() == "MOVE":
            # The source is the open folder: inbox to sort folder, or back, never anything else.
            target_is_inbox = args[1] == folders[0]
            if self._selected != (self._folder_name() if target_is_inbox else INBOX):
                raise MailError("MOVE only between the inbox and the sort folder")
        try:
            typ, data = self._conn.uid(command, *args)
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"IMAP {command.upper()} in Konto {self._account.key} fehlgeschlagen"
            ) from exc
        except (OSError, EOFError) as exc:
            raise self._connection_error(exc) from exc
        if typ != "OK":
            raise MailError(f"IMAP {command.upper()} in Konto {self._account.key} abgelehnt")
        return data

    # -- Finding and moving -------------------------------------------------------------

    @staticmethod
    def searchable(message_id: str | None) -> bool:
        """Only mails with a plain Message-ID can be found again, and so be restored."""
        return bool(message_id) and _MESSAGE_ID.match(message_id or "") is not None

    def _find(self, message_id: str, uid: int | None = None) -> list[int]:
        criteria = ["HEADER", "Message-ID", f'"{message_id}"']
        if uid is not None:
            criteria = ["UID", str(uid), *criteria]
        return sorted(set(_numbers(self._uid("SEARCH", *criteria))))

    def move_to_sort_folder(self, *, uid_validity: int, uid: int, message_id: str) -> bool:
        """Move one mail from the inbox into the sort folder.

        ``False`` (nothing moved) if the mail is not in the inbox any more at that position:
        another UIDVALIDITY, no mail with this UID, or a different Message-ID at that UID.
        """
        if not self.searchable(message_id):
            return False
        if self._open(INBOX) != uid_validity:
            return False
        if uid not in self._find(message_id, uid):
            return False
        self._uid("MOVE", str(uid), quote_folder(self._folder_name()))
        return True

    def locate_in_sort_folder(self, message_id: str) -> list[int]:
        """UIDs of the mail in the sort folder (empty if it is not there)."""
        if not self.searchable(message_id):
            return []
        self._open(self._folder_name())
        return self._find(message_id)

    def move_back_to_inbox(self, message_id: str) -> bool:
        """Move a mail from the sort folder back into the inbox. ``False`` if it is not in
        the sort folder (already moved back by the user, or gone)."""
        found = self.locate_in_sort_folder(message_id)
        if not found:
            return False
        for uid in found:
            self._uid("MOVE", str(uid), quote_folder(INBOX))
        return True

    def logout(self) -> None:
        try:
            self._conn.logout()
        except (imaplib.IMAP4.error, OSError, EOFError):
            pass  # the run is over, nothing to repair
