"""Mailbox scan: decide what to fetch and turn messages into order updates.

Runs in an executor thread and only reads the state it is handed, so the
coordinator can apply the result on the event loop. Nothing here imports
Home Assistant.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .const import INITIAL_SCAN_DAYS
from .imap_client import ImapConnectionError, ImapSession, MessageHeader
from .parser import (
    is_trusted_sender,
    parse_body,
    parse_message,
    status_from_subject,
    strip_forward_prefix,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScanState:
    """Where the previous successful scan left off."""

    folder: str | None = None
    uid_validity: int | None = None
    last_uid: int | None = None
    last_check: datetime | None = None


@dataclass(frozen=True, slots=True)
class OrderUpdate:
    """One recognised order email."""

    order_ids: tuple[str, ...]
    status: str
    subject: str
    received: datetime
    updated: datetime
    tracking_url: str | None


@dataclass(slots=True)
class ScanResult:
    """Outcome of one scan."""

    folder: str
    uid_validity: int | None
    last_uid: int
    initial: bool
    updates: list[OrderUpdate] = field(default_factory=list)
    examined: int = 0


def scan_mailbox(
    session: ImapSession,
    state: ScanState,
    now: datetime,
    *,
    mark_as_read: bool = False,
    trusted_senders: tuple[str, ...] = (),
) -> ScanResult:
    """Find new order emails in the session's folder.

    Normally only messages with a UID above ``state.last_uid`` are looked at.
    A date-based catch-up scan is used instead when there is no usable UID
    position: first run, upgrade from a version that tracked by timestamp,
    folder change, or the server resetting UIDVALIDITY.
    """
    folder_changed = state.folder is not None and state.folder != session.folder
    validity_changed = (
        state.uid_validity is not None
        and session.uid_validity is not None
        and state.uid_validity != session.uid_validity
    )
    catch_up = state.last_uid is None or folder_changed or validity_changed
    # Nothing known about this folder yet: scan a fixed window and do not
    # treat what is found as news.
    initial = catch_up and (state.last_check is None or folder_changed)

    cutoff: datetime | None = None
    if catch_up:
        top_uid = session.highest_uid()
        if initial:
            since = now - timedelta(days=INITIAL_SCAN_DAYS)
        else:
            assert state.last_check is not None
            since = cutoff = state.last_check
        # SINCE is date-only in the server's timezone; ask for a day extra.
        uids = session.search_since(since - timedelta(days=1))
        last_uid = max([top_uid, *uids])
        _LOGGER.debug("Catch-up scan of %s since %s: %d messages", session.folder, since, len(uids))
    else:
        assert state.last_uid is not None
        uids = session.search_after(state.last_uid)
        last_uid = max([state.last_uid, *uids])

    result = ScanResult(
        folder=session.folder,
        uid_validity=session.uid_validity,
        last_uid=last_uid,
        initial=initial,
        examined=len(uids),
    )
    if not uids:
        return result

    for header in session.fetch_headers(uids):
        try:
            update = _process_message(session, header, cutoff, trusted_senders)
            if update is None:
                continue
            result.updates.append(update)
            if mark_as_read:
                session.mark_seen(header.uid)
        except ImapConnectionError:
            raise
        except Exception:  # noqa: BLE001 - one bad message must not block the rest
            _LOGGER.warning(
                "Skipping message UID %s that could not be processed",
                header.uid,
                exc_info=True,
            )

    result.updates.sort(key=lambda update: update.received)
    return result


def _process_message(
    session: ImapSession,
    header: MessageHeader,
    cutoff: datetime | None,
    trusted_senders: tuple[str, ...],
) -> OrderUpdate | None:
    """Return an OrderUpdate for an order email, or None to ignore the message."""
    received = header.internaldate or header.date
    if received is None:
        return None
    if cutoff is not None and received < cutoff:
        return None
    if not is_trusted_sender(header.sender, trusted_senders):
        return None

    subject = strip_forward_prefix(header.subject)
    status = status_from_subject(subject)
    if status is None:
        _LOGGER.debug("UID %s: not an order status subject: %s", header.uid, subject[:80])
        return None

    raw = session.fetch_message(header.uid)
    if raw is None:
        _LOGGER.debug("UID %s: body could not be fetched", header.uid)
        return None

    body = parse_body(parse_message(raw), subject)
    if not body.order_ids:
        _LOGGER.debug("UID %s: no order number found (subject: %s)", header.uid, subject[:80])
        return None

    return OrderUpdate(
        order_ids=body.order_ids,
        status=status,
        subject=subject,
        received=received,
        updated=header.date or received,
        tracking_url=body.tracking_url,
    )
