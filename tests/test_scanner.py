"""Tests for the mailbox scan logic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.amazon_order_status.scanner import ScanState, scan_mailbox

from .common import (
    CONNECTION_ERROR,
    ORDER_1,
    ORDER_2,
    FakeMailbox,
    FakeSession,
    build_message,
    load_fixture,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def _mailbox_with_fixtures() -> FakeMailbox:
    mailbox = FakeMailbox()
    mailbox.add(load_fixture("ordered.eml"))  # uid 1
    mailbox.add(build_message("Lunch on Friday?", sender="friend@example.org", order_id=None))
    mailbox.add(load_fixture("shipped.eml"))  # uid 3
    mailbox.add(load_fixture("delivered.eml"))  # uid 4
    return mailbox


def test_first_scan_reads_recent_history() -> None:
    mailbox = _mailbox_with_fixtures()
    result = scan_mailbox(FakeSession(mailbox), ScanState(), NOW)

    assert result.initial is True
    assert result.last_uid == 4
    assert result.uid_validity == 1
    assert [(u.status, u.order_ids) for u in result.updates] == [
        ("Ordered", (ORDER_1,)),
        ("Shipped", (ORDER_1,)),
        ("Delivered", (ORDER_2,)),
    ]
    # Bodies are downloaded only for Amazon order mail, never for the rest.
    assert mailbox.body_fetches == [1, 3, 4]
    assert mailbox.seen == set()


def test_first_scan_ignores_mail_older_than_window() -> None:
    mailbox = FakeMailbox()
    mailbox.add(build_message("Shipped: old", date="Thu, 01 Oct 2026 10:00:00 +0000"))
    result = scan_mailbox(FakeSession(mailbox), ScanState(), NOW)
    assert result.updates == []
    assert result.last_uid == 1  # still remembered, so it is never looked at again


def test_incremental_scan_only_looks_at_new_uids() -> None:
    mailbox = _mailbox_with_fixtures()
    state = ScanState(folder="INBOX", uid_validity=1, last_uid=4, last_check=NOW)

    result = scan_mailbox(FakeSession(mailbox), state, NOW)
    assert result.updates == []
    assert result.examined == 0
    assert mailbox.header_fetches == []  # nothing new: nothing downloaded at all

    new_uid = mailbox.add(build_message('Out for delivery: "Widget"'))
    result = scan_mailbox(FakeSession(mailbox), state, NOW)
    assert result.initial is False
    assert result.last_uid == new_uid
    assert mailbox.header_fetches == [[new_uid]]
    assert [(u.status, u.order_ids) for u in result.updates] == [("Out for delivery", (ORDER_1,))]


def test_incremental_scan_is_immune_to_clock_skew() -> None:
    """A message stamped before our last check is still picked up by UID."""
    mailbox = _mailbox_with_fixtures()
    state = ScanState(folder="INBOX", uid_validity=1, last_uid=4, last_check=NOW)
    mailbox.add(build_message("Delivered: x"), received=NOW - timedelta(minutes=3))
    result = scan_mailbox(FakeSession(mailbox), state, NOW)
    assert [u.status for u in result.updates] == ["Delivered"]


def test_upgrade_from_timestamp_tracking_does_not_rescan_history() -> None:
    """1.x stored only last_check; older mail must not resurrect purged orders."""
    mailbox = _mailbox_with_fixtures()
    last_check = datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    result = scan_mailbox(FakeSession(mailbox), ScanState(last_check=last_check), NOW)

    assert result.initial is False
    assert [(u.status, u.order_ids) for u in result.updates] == [("Delivered", (ORDER_2,))]
    assert result.last_uid == 4


def test_uidvalidity_change_falls_back_to_date_scan() -> None:
    mailbox = _mailbox_with_fixtures()
    mailbox.uid_validity = 2
    state = ScanState(
        folder="INBOX",
        uid_validity=1,
        last_uid=900,
        last_check=datetime(2026, 11, 24, 0, 0, tzinfo=UTC),
    )
    result = scan_mailbox(FakeSession(mailbox), state, NOW)
    assert result.uid_validity == 2
    assert result.last_uid == 4
    assert result.initial is False
    assert [u.status for u in result.updates] == ["Delivered"]


def test_folder_change_rescans_as_initial() -> None:
    mailbox = _mailbox_with_fixtures()
    state = ScanState(folder="INBOX", uid_validity=1, last_uid=4, last_check=NOW)
    result = scan_mailbox(FakeSession(mailbox, folder="Amazon"), state, NOW)
    assert result.initial is True
    assert result.folder == "Amazon"
    assert len(result.updates) == 3


def test_empty_mailbox() -> None:
    result = scan_mailbox(FakeSession(FakeMailbox()), ScanState(), NOW)
    assert result.updates == []
    assert result.last_uid == 0


def test_non_amazon_mail_is_ignored_and_left_unread() -> None:
    mailbox = FakeMailbox()
    mailbox.add(build_message("Your order has shipped", sender="orders@ebay.com", order_id=ORDER_1))
    mailbox.add(build_message("Your DoorDash order was delivered", sender="no-reply@doordash.com"))
    mailbox.add(build_message("Delivered: x", sender='"Amazon.com" <a@amazon.com.evil.example>'))
    result = scan_mailbox(FakeSession(mailbox), ScanState(), NOW, mark_as_read=True)
    assert result.updates == []
    assert mailbox.body_fetches == []
    assert mailbox.seen == set()


def test_trusted_forwarder_is_accepted() -> None:
    mailbox = FakeMailbox()
    mailbox.add(build_message("Fwd: Shipped 1 item: Pet Supplies", sender="partner@example.org"))
    assert scan_mailbox(FakeSession(mailbox), ScanState(), NOW).updates == []

    result = scan_mailbox(
        FakeSession(mailbox), ScanState(), NOW, trusted_senders=("partner@example.org",)
    )
    assert [(u.status, u.subject) for u in result.updates] == [
        ("Shipped", "Shipped 1 item: Pet Supplies")
    ]


def test_mark_as_read_only_touches_order_mail() -> None:
    mailbox = _mailbox_with_fixtures()
    mailbox.add(build_message("Shipped: no number here", order_id=None))  # uid 5
    scan_mailbox(FakeSession(mailbox), ScanState(), NOW, mark_as_read=True)
    assert mailbox.seen == {1, 3, 4}


def test_one_bad_message_does_not_block_the_rest() -> None:
    mailbox = _mailbox_with_fixtures()
    mailbox.poison.add(3)
    result = scan_mailbox(FakeSession(mailbox), ScanState(), NOW)
    assert [u.status for u in result.updates] == ["Ordered", "Delivered"]
    # The scan position moves past the bad message, so it is not retried forever.
    assert result.last_uid == 4


def test_message_with_unusable_headers_is_skipped() -> None:
    mailbox = FakeMailbox()
    mailbox.add(
        b"From: shipment-tracking@amazon.com\r\n"
        b"Subject: =?unknown-8bit?B?/w==?=\r\nDate: nonsense\r\n\r\nbody\r\n",
        received=NOW,
    )
    mailbox.add(load_fixture("shipped.eml"), received=NOW)
    result = scan_mailbox(FakeSession(mailbox), ScanState(), NOW)
    assert [u.status for u in result.updates] == ["Shipped"]


def test_connection_loss_aborts_the_scan() -> None:
    mailbox = _mailbox_with_fixtures()

    class Dropping(FakeSession):
        def fetch_message(self, uid: int) -> bytes | None:
            raise CONNECTION_ERROR

    with pytest.raises(type(CONNECTION_ERROR)):
        scan_mailbox(Dropping(mailbox), ScanState(), NOW)


def test_updates_are_ordered_by_arrival() -> None:
    mailbox = FakeMailbox()
    mailbox.add(build_message("Delivered: x"), received=NOW - timedelta(hours=1))
    mailbox.add(build_message("Shipped: x"), received=NOW - timedelta(hours=5))
    result = scan_mailbox(FakeSession(mailbox), ScanState(), NOW)
    assert [u.status for u in result.updates] == ["Shipped", "Delivered"]
