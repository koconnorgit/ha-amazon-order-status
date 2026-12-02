"""Shared helpers: message builders and an in-memory stand-in for ImapSession."""

from __future__ import annotations

from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path

from custom_components.amazon_order_status.imap_client import (
    ImapConnectionError,
    MessageHeader,
)
from custom_components.amazon_order_status.parser import (
    clean_text,
    header_datetime,
    parse_message,
)

FIXTURES = Path(__file__).parent / "fixtures"

ORDER_1 = "111-0000001-0000001"
ORDER_2 = "111-0000002-0000002"


def load_fixture(name: str) -> bytes:
    """Return the raw bytes of a fixture email."""
    return (FIXTURES / name).read_bytes()


def build_message(
    subject: str,
    *,
    sender: str = "shipment-tracking@amazon.com",
    order_id: str | None = ORDER_1,
    date: str | None = "Mon, 23 Nov 2026 10:00:00 +0000",
    html: str | None = None,
) -> bytes:
    """Build a small order-style email."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "alex@example.com"
    msg["Subject"] = subject
    if date:
        msg["Date"] = date
    body = f"Order # {order_id}" if order_id else "Nothing to see"
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


class FakeMailbox:
    """A folder's worth of messages, shared between fake sessions."""

    def __init__(self, uid_validity: int = 1) -> None:
        self.uid_validity = uid_validity
        self.messages: dict[int, tuple[bytes, datetime]] = {}
        self.seen: set[int] = set()
        self.body_fetches: list[int] = []
        self.header_fetches: list[list[int]] = []
        self.fail_with: Exception | None = None
        self.poison: set[int] = set()

    def add(self, raw: bytes, received: datetime | None = None) -> int:
        uid = max(self.messages, default=0) + 1
        if received is None:
            received = header_datetime(parse_message(raw)["Date"]) or datetime.now(UTC)
        self.messages[uid] = (raw, received)
        return uid


class FakeSession:
    """Implements the parts of ImapSession the scanner uses."""

    def __init__(self, mailbox: FakeMailbox, folder: str = "INBOX") -> None:
        self.mailbox = mailbox
        self.folder = folder
        self.uid_validity = mailbox.uid_validity

    def __enter__(self) -> FakeSession:
        if self.mailbox.fail_with is not None:
            raise self.mailbox.fail_with
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def highest_uid(self) -> int:
        return max(self.mailbox.messages, default=0)

    def search_after(self, last_uid: int) -> list[int]:
        return sorted(uid for uid in self.mailbox.messages if uid > last_uid)

    def search_since(self, since: datetime) -> list[int]:
        day = since.date()
        return sorted(
            uid for uid, (_, received) in self.mailbox.messages.items() if received.date() >= day
        )

    def fetch_headers(self, uids: list[int]) -> list[MessageHeader]:
        self.mailbox.header_fetches.append(list(uids))
        headers = []
        for uid in uids:
            raw, received = self.mailbox.messages[uid]
            msg = parse_message(raw)
            headers.append(
                MessageHeader(
                    uid=uid,
                    sender=clean_text(str(msg.get("From", ""))),
                    subject=clean_text(str(msg.get("Subject", ""))),
                    internaldate=received,
                    date=header_datetime(msg.get("Date")),
                )
            )
        return headers

    def fetch_message(self, uid: int) -> bytes | None:
        self.mailbox.body_fetches.append(uid)
        if uid in self.mailbox.poison:
            raise ValueError("simulated unparseable message")
        return self.mailbox.messages[uid][0]

    def mark_seen(self, uid: int) -> None:
        self.mailbox.seen.add(uid)


CONNECTION_ERROR = ImapConnectionError("simulated outage")
