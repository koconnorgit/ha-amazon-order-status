"""Blocking IMAP session used by the coordinator and the config flow.

Everything here runs in an executor thread. Nothing imports Home Assistant.
"""

from __future__ import annotations

import base64
import contextlib
import imaplib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from types import TracebackType

from .const import DEFAULT_IMAP_FOLDER, DEFAULT_IMAP_PORT, IMAP_TIMEOUT
from .parser import clean_text, header_datetime, parse_message

_LOGGER = logging.getLogger(__name__)

HEADER_FETCH_BATCH = 200

_HEADER_FETCH_PARTS = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
_UID_RE = re.compile(rb"\bUID\s+(\d+)", re.IGNORECASE)
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.IGNORECASE)
_NEEDS_QUOTING_RE = re.compile(r'[(){ %*\\"\]]')

# English month abbreviations (RFC 3501); never use locale-dependent strftime.
_IMAP_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)  # fmt: skip


class ImapError(Exception):
    """Base class for IMAP failures."""


class ImapConnectionError(ImapError):
    """The server could not be reached or the connection dropped."""


class ImapAuthError(ImapError):
    """The server rejected the credentials."""


class ImapFolderError(ImapError):
    """The configured folder could not be selected."""


@dataclass(frozen=True, slots=True)
class MessageHeader:
    """The parts of a message needed to decide whether to fetch its body."""

    uid: int
    sender: str
    subject: str
    internaldate: datetime | None
    date: datetime | None


def normalize_folder(folder: str | None) -> str:
    """Return the folder to use, defaulting to INBOX when blank."""
    folder = (folder or "").strip()
    return folder or DEFAULT_IMAP_FOLDER


def imap_date(value: datetime) -> str:
    """Return a date in IMAP dd-Mon-yyyy form for SEARCH SINCE."""
    return f"{value.day:02d}-{_IMAP_MONTHS[value.month - 1]}-{value.year}"


def parse_internaldate(value: str) -> datetime | None:
    """Parse an IMAP INTERNALDATE ("08-Feb-2025 18:30:00 +0000") to UTC."""
    match = re.fullmatch(
        r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2})"
        r"(?:\s*([+-])(\d{2})(\d{2}))?\s*",
        value,
    )
    if not match:
        return None
    day, mon, year, hour, minute, second, sign, tz_h, tz_m = match.groups()
    try:
        month = _IMAP_MONTHS.index(mon.title()) + 1
        offset = timedelta(hours=int(tz_h or 0), minutes=int(tz_m or 0))
        if sign == "-":
            offset = -offset
        local = datetime(
            int(year), month, int(day), int(hour), int(minute), int(second),
            tzinfo=timezone(offset),
        )  # fmt: skip
    except ValueError:
        return None
    return local.astimezone(UTC)


def encode_mailbox_name(folder: str) -> str:
    """Encode a mailbox name as modified UTF-7 (RFC 3501 section 5.1.3)."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            encoded = base64.b64encode(raw).decode("ascii").rstrip("=")
            out.append("&" + encoded.replace("/", ",") + "-")
            pending.clear()

    for char in folder:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def quote_mailbox_name(folder: str) -> str:
    """Return a mailbox name ready to send: mUTF-7 encoded, quoted if needed.

    Newer imaplib versions quote on their own and leave an already quoted
    argument alone; older ones send the argument verbatim. Quoting here
    therefore works on both.
    """
    encoded = encode_mailbox_name(folder)
    if not _NEEDS_QUOTING_RE.search(encoded):
        return encoded
    return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_header_fetch(data: list) -> list[MessageHeader]:
    """Turn a UID FETCH response for header fields into MessageHeader objects.

    imaplib returns one (prefix, literal) tuple per message, optionally
    followed by a bytes element holding whatever came after the literal.
    Servers differ on whether UID and INTERNALDATE come before or after it.
    """
    headers: list[MessageHeader] = []
    for index, item in enumerate(data or ()):
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta = item[0] if isinstance(item[0], bytes) else b""
        if index + 1 < len(data) and isinstance(data[index + 1], bytes):
            meta += b" " + data[index + 1]
        uid_match = _UID_RE.search(meta)
        if not uid_match or not isinstance(item[1], bytes):
            continue

        internaldate = None
        date_match = _INTERNALDATE_RE.search(meta)
        if date_match:
            internaldate = parse_internaldate(date_match.group(1).decode("ascii", "replace"))

        try:
            msg = parse_message(item[1])
            sender = clean_text(str(msg.get("From", "")))
            subject = clean_text(str(msg.get("Subject", "")))
            date = header_datetime(msg.get("Date"))
        except Exception:  # noqa: BLE001 - a hostile header must not stop the scan
            _LOGGER.debug("Could not parse headers of UID %s", uid_match.group(1))
            continue

        headers.append(
            MessageHeader(
                uid=int(uid_match.group(1)),
                sender=sender,
                subject=subject,
                internaldate=internaldate,
                date=date,
            )
        )
    return headers


class ImapSession:
    """Context manager around one logged-in IMAP connection with a folder selected."""

    def __init__(
        self,
        host: str,
        port: int | None,
        username: str,
        password: str,
        folder: str | None = None,
        timeout: float = IMAP_TIMEOUT,
    ) -> None:
        self._host = host
        self._port = port or DEFAULT_IMAP_PORT
        self._username = username
        self._password = password
        self.folder = normalize_folder(folder)
        self._timeout = timeout
        self._conn: imaplib.IMAP4 | None = None
        self.uid_validity: int | None = None
        self._uid_next: int | None = None

    def __enter__(self) -> ImapSession:
        try:
            self._open()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _connect(self) -> imaplib.IMAP4:
        """Open the TLS connection. Separate so tests can substitute a fake."""
        return imaplib.IMAP4_SSL(self._host, self._port, timeout=self._timeout)

    def _open(self) -> None:
        try:
            self._conn = self._connect()
        except imaplib.IMAP4.error as err:
            raise ImapConnectionError(f"IMAP server refused the connection: {err}") from err
        except (OSError, ValueError) as err:
            raise ImapConnectionError(
                f"Cannot connect to {self._host}:{self._port}: {err}"
            ) from err

        try:
            self._conn.login(self._username, self._password)
        except imaplib.IMAP4.abort as err:
            raise ImapConnectionError(f"Connection lost during login: {err}") from err
        except imaplib.IMAP4.error as err:
            raise ImapAuthError(f"Login rejected: {err}") from err
        except UnicodeError as err:
            raise ImapAuthError("Username or password contains unsupported characters") from err
        except OSError as err:
            raise ImapConnectionError(f"Connection lost during login: {err}") from err

        try:
            typ, data = self._conn.select(quote_mailbox_name(self.folder))
        except imaplib.IMAP4.abort as err:
            raise ImapConnectionError(f"Connection lost selecting folder: {err}") from err
        except imaplib.IMAP4.error as err:
            raise ImapFolderError(f"Cannot open folder {self.folder!r}: {err}") from err
        except OSError as err:
            raise ImapConnectionError(f"Connection lost selecting folder: {err}") from err
        if typ != "OK":
            detail = data[-1].decode("utf-8", "replace") if data and data[-1] else typ
            raise ImapFolderError(f"Cannot open folder {self.folder!r}: {detail}")

        self.uid_validity = self._response_int("UIDVALIDITY")
        self._uid_next = self._response_int("UIDNEXT")

    def close(self) -> None:
        """Log out, ignoring errors; safe to call more than once."""
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.logout()
        except Exception:  # noqa: BLE001 - nothing useful to do if logout fails
            with contextlib.suppress(Exception):
                conn.shutdown()

    def _response_int(self, name: str) -> int | None:
        assert self._conn is not None
        try:
            _typ, data = self._conn.response(name)
            if data and data[0]:
                return int(data[0])
        except (imaplib.IMAP4.error, ValueError, TypeError):
            pass
        return None

    def _uid(self, command: str, *args: str) -> list:
        """Run a UID command, mapping failures onto our exception types."""
        if self._conn is None:
            raise ImapConnectionError("IMAP session is not open")
        try:
            typ, data = self._conn.uid(command, *args)
        except imaplib.IMAP4.abort as err:
            raise ImapConnectionError(f"Connection lost during {command}: {err}") from err
        except imaplib.IMAP4.error as err:
            raise ImapError(f"{command} failed: {err}") from err
        except OSError as err:
            raise ImapConnectionError(f"Connection lost during {command}: {err}") from err
        if typ != "OK":
            raise ImapError(f"{command} returned {typ}: {data!r}")
        return data

    def _search(self, *criteria: str) -> list[int]:
        data = self._uid("SEARCH", *criteria)
        uids: list[int] = []
        for chunk in data or ():
            if isinstance(chunk, bytes):
                uids.extend(int(token) for token in chunk.split() if token.isdigit())
        return sorted(set(uids))

    def highest_uid(self) -> int:
        """Return the highest UID currently in the folder (0 if it is empty)."""
        if self._uid_next is not None:
            return max(self._uid_next - 1, 0)
        uids = self._search("UID", "*")
        return uids[-1] if uids else 0

    def search_after(self, last_uid: int) -> list[int]:
        """Return UIDs greater than last_uid."""
        # "n:*" always matches the newest message even when its UID is below n.
        return [uid for uid in self._search("UID", f"{last_uid + 1}:*") if uid > last_uid]

    def search_since(self, since: datetime) -> list[int]:
        """Return UIDs of messages received on or after the given day.

        SINCE is date-only and evaluated in the server's timezone, so callers
        should pass a day earlier than they need and filter by timestamp.
        """
        return self._search("SINCE", imap_date(since))

    def fetch_headers(self, uids: list[int]) -> list[MessageHeader]:
        """Fetch From/Subject/Date and INTERNALDATE for many messages at once."""
        headers: list[MessageHeader] = []
        for start in range(0, len(uids), HEADER_FETCH_BATCH):
            batch = uids[start : start + HEADER_FETCH_BATCH]
            data = self._uid("FETCH", ",".join(map(str, batch)), _HEADER_FETCH_PARTS)
            headers.extend(parse_header_fetch(data))
        headers.sort(key=lambda header: header.uid)
        return headers

    def fetch_message(self, uid: int) -> bytes | None:
        """Fetch one full message without setting the \\Seen flag."""
        data = self._uid("FETCH", str(uid), "(BODY.PEEK[])")
        for item in data or ():
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1]
        return None

    def mark_seen(self, uid: int) -> None:
        """Mark one message as read."""
        self._uid("STORE", str(uid), "+FLAGS", "(\\Seen)")


def validate_connection(
    host: str, port: int | None, username: str, password: str, folder: str | None
) -> None:
    """Connect, log in and select the folder; raises an ImapError on failure."""
    with ImapSession(host, port, username, password, folder):
        pass
