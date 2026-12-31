"""Home Assistant level tests: setup, sensors, service, storage, migration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.amazon_order_status.const import (
    DOMAIN,
    EVENT_ORDER_STATUS_CHANGED,
    STORAGE_KEY,
)
from custom_components.amazon_order_status.coordinator import storage_key
from custom_components.amazon_order_status.imap_client import (
    ImapAuthError,
    ImapConnectionError,
)

from .common import ORDER_1, ORDER_2, FakeMailbox, FakeSession, build_message, load_fixture

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

DATA = {
    "imap_server": "imap.example.org",
    "imap_port": 993,
    "username": "alex@example.com",
    "password": "secret",
}
OPTIONS = {
    "update_interval": 5,
    "delivered_retention_days": 30,
    "stale_order_days": 30,
    "mark_as_read": True,
    "imap_folder": "",
    "trusted_senders": "",
}


@pytest.fixture(autouse=True)
def _frozen_time(freezer):
    freezer.move_to(NOW)
    return freezer


def _entry(**kwargs) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=kwargs.pop("title", "Amazon Orders"),
        version=kwargs.pop("version", 2),
        minor_version=kwargs.pop("minor_version", 2),
        data=kwargs.pop("data", DATA),
        options=kwargs.pop("options", OPTIONS),
        **kwargs,
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _fill(mailbox: FakeMailbox) -> None:
    mailbox.add(load_fixture("ordered.eml"))
    mailbox.add(load_fixture("shipped.eml"))
    mailbox.add(load_fixture("delivered.eml"))


def _count(hass: HomeAssistant, status: str) -> str:
    return hass.states.get(f"sensor.amazon_orders_{status}").state


async def test_setup_scans_mailbox_and_creates_sensors(
    hass: HomeAssistant, mailbox: FakeMailbox, hass_storage
) -> None:
    _fill(mailbox)
    events = async_capture_events(hass, EVENT_ORDER_STATUS_CHANGED)
    entry = _entry()
    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert _count(hass, "ordered") == "0"
    assert _count(hass, "shipped") == "1"
    assert _count(hass, "out_for_delivery") == "0"
    assert _count(hass, "delivered") == "1"

    shipped = hass.states.get("sensor.amazon_orders_shipped")
    assert shipped.attributes["order_count"] == 1
    order = shipped.attributes["orders"][0]
    assert order["order_id"] == ORDER_1
    assert order["subject"] == "Shipped 1 item: Pet Supplies"
    assert order["updated"] == "2026-11-21T22:13:16+00:00"
    assert "progress-tracker" in order["tracking_url"]

    assert hass.states.get("sensor.amazon_orders_last_updated").state == NOW.isoformat()

    # A first scan is history, not news.
    assert events == []
    # Mark-as-read was on.
    assert mailbox.seen == {1, 2, 3}

    stored = hass_storage[storage_key(entry.entry_id)]["data"]
    assert stored["last_uid"] == 3
    assert stored["uid_validity"] == 1
    assert stored["folder"] == "INBOX"
    assert set(stored["orders"]) == {ORDER_1, ORDER_2}

    # Entity IDs are unchanged from 1.x; unique IDs belong to the mailbox.
    registry = er.async_get(hass)
    assert (
        registry.async_get("sensor.amazon_orders_out_for_delivery").unique_id
        == f"{entry.entry_id}_out_for_delivery"
    )
    assert (
        registry.async_get("sensor.amazon_orders_last_updated").unique_id
        == f"{entry.entry_id}_last_updated"
    )
    # One mailbox needs no totals.
    assert hass.states.get("sensor.amazon_orders_total_shipped") is None
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1


async def test_setup_uses_configured_credentials_and_folder(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    await _setup(
        hass,
        _entry(
            data={**DATA, "imap_port": 1993, "username": "login-name"},
            options={**OPTIONS, "imap_folder": " Amazon "},
        ),
    )
    mailbox.session_factory.assert_called_with(
        "imap.example.org", 1993, "login-name", "secret", "Amazon"
    )


async def test_new_mail_updates_sensors_and_fires_event(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)
    events = async_capture_events(hass, EVENT_ORDER_STATUS_CHANGED)

    mailbox.add(build_message('Out for delivery: "Widget"', order_id=ORDER_1), received=NOW)
    mailbox.add(
        build_message("Ordered 2 items: Books", order_id="111-0000003-0000003"), received=NOW
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _count(hass, "shipped") == "0"
    assert _count(hass, "out_for_delivery") == "1"
    assert _count(hass, "ordered") == "1"

    by_order = {e.data["order_id"]: e.data for e in events}
    assert by_order[ORDER_1]["old_status"] == "Shipped"
    assert by_order[ORDER_1]["new_status"] == "Out for delivery"
    # The body had no link, so the earlier tracking link is kept.
    assert "progress-tracker" in by_order[ORDER_1]["tracking_url"]
    assert by_order["111-0000003-0000003"]["old_status"] is None
    assert by_order["111-0000003-0000003"]["new_status"] == "Ordered"
    assert by_order[ORDER_1]["mailbox"] == "Amazon Orders"
    assert by_order[ORDER_1]["entry_id"] == entry.entry_id


async def test_polling_runs_on_the_configured_interval(
    hass: HomeAssistant, mailbox: FakeMailbox, freezer
) -> None:
    await _setup(hass, _entry(options={**OPTIONS, "update_interval": 7}))
    assert _count(hass, "shipped") == "0"

    mailbox.add(build_message("Shipped: x"), received=NOW)
    freezer.tick(timedelta(minutes=7, seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _count(hass, "shipped") == "1"


async def test_older_email_does_not_overwrite_newer_status(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    entry = _entry()
    await _setup(hass, entry)

    mailbox.add(build_message("Delivered: x", date="Tue, 24 Nov 2026 10:00:00 +0000"), received=NOW)
    await entry.runtime_data.async_refresh()
    # Arrives later in the mailbox but is an older event.
    mailbox.add(
        build_message("Shipped: x", date="Mon, 23 Nov 2026 10:00:00 +0000"),
        received=NOW - timedelta(days=2),
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _count(hass, "delivered") == "1"
    assert _count(hass, "shipped") == "0"


async def test_outage_keeps_last_values(hass: HomeAssistant, mailbox: FakeMailbox, freezer) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)
    coordinator = entry.runtime_data

    mailbox.fail_with = ImapConnectionError("mail server unreachable")
    freezer.tick(timedelta(minutes=10))
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    # Sensors keep their values instead of going unavailable...
    assert _count(hass, "shipped") == "1"
    assert _count(hass, "delivered") == "1"
    # ...and the timestamp still shows the last successful check.
    assert hass.states.get("sensor.amazon_orders_last_updated").state == NOW.isoformat()

    mailbox.fail_with = None
    mailbox.add(build_message("Delivered: x", order_id=ORDER_1), received=NOW)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is True
    assert _count(hass, "delivered") == "2"


async def test_outage_at_startup_still_loads_stored_orders(
    hass: HomeAssistant, mailbox: FakeMailbox, hass_storage
) -> None:
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "last_check": "2026-11-25T11:00:00+00:00",
            "orders": {
                ORDER_1: {
                    "status": "Shipped",
                    "subject": "Shipped: x",
                    "updated": "2026-11-24T10:00:00+00:00",
                    "tracking_url": None,
                }
            },
        },
    }
    mailbox.fail_with = ImapConnectionError("down")
    entry = _entry(minor_version=1)
    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert _count(hass, "shipped") == "1"
    assert hass.states.get("sensor.amazon_orders_last_updated").state == "2026-11-25T11:00:00+00:00"


async def test_upgrade_from_1x_storage_does_not_resurrect_old_mail(
    hass: HomeAssistant, mailbox: FakeMailbox, hass_storage
) -> None:
    """1.x stored only last_check and orders; mail before last_check stays ignored."""
    _fill(mailbox)  # all received 21-24 Nov
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {"last_check": "2026-11-25T11:00:00+00:00", "orders": {}},
    }
    entry = _entry(minor_version=1)
    await _setup(hass, entry)

    assert _count(hass, "shipped") == "0"
    assert _count(hass, "delivered") == "0"
    assert hass_storage[storage_key(entry.entry_id)]["data"]["last_uid"] == 3
    assert STORAGE_KEY not in hass_storage


async def test_auth_failure_starts_reauth(hass: HomeAssistant, mailbox: FakeMailbox) -> None:
    entry = _entry()
    await _setup(hass, entry)

    mailbox.fail_with = ImapAuthError("Login rejected")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_expiry_of_delivered_and_stale_orders(
    hass: HomeAssistant, mailbox: FakeMailbox, freezer
) -> None:
    _fill(mailbox)
    entry = _entry(options={**OPTIONS, "delivered_retention_days": 7, "stale_order_days": 20})
    await _setup(hass, entry)
    assert _count(hass, "delivered") == "1"

    # Delivered on 24 Nov; 8 days later it is past retention.
    freezer.move_to(datetime(2026, 12, 2, 19, 0, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "delivered") == "0"
    assert _count(hass, "shipped") == "1"

    # Shipped on 21 Nov with no further news; stale after 20 days.
    freezer.move_to(datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "0"


async def test_stale_expiry_can_be_disabled(
    hass: HomeAssistant, mailbox: FakeMailbox, freezer
) -> None:
    _fill(mailbox)
    entry = _entry(options={**OPTIONS, "stale_order_days": 0})
    await _setup(hass, entry)
    freezer.move_to(datetime(2027, 6, 1, tzinfo=UTC))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "1"


async def test_purge_order_service(hass: HomeAssistant, mailbox: FakeMailbox, hass_storage) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)

    await hass.services.async_call(
        DOMAIN, "purge_order", {"order_id": f" {ORDER_1} "}, blocking=True
    )
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "0"
    assert ORDER_1 not in hass_storage[storage_key(entry.entry_id)]["data"]["orders"]

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "purge_order", {"order_id": ORDER_1}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "purge_order", {"order_id": "  "}, blocking=True)


async def test_purged_order_is_not_readded_by_already_seen_mail(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)
    await hass.services.async_call(DOMAIN, "purge_order", {"order_id": ORDER_1}, blocking=True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "0"


async def test_storage_is_only_written_when_something_changes(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)

    with patch("homeassistant.helpers.storage.Store.async_save") as save:
        await entry.runtime_data.async_refresh()
        await entry.runtime_data.async_refresh()
        assert save.call_count == 0

        mailbox.add(build_message("Newsletter", sender="news@example.org", order_id=None))
        await entry.runtime_data.async_refresh()
        assert save.call_count == 1  # scan position moved


async def test_migrate_version_1_entry(hass: HomeAssistant, mailbox: FakeMailbox) -> None:
    """1.x logged in with the 'email' field, whatever 'username' said."""
    entry = _entry(
        version=1,
        data={
            "email": "alex@example.com",
            "username": "something-else",
            "password": "secret",
            "imap_server": "imap.example.org",
            "imap_port": 993,
        },
        options={"update_interval": 5, "delivered_retention_days": 30, "mark_as_read": False},
    )
    _fill(mailbox)
    await _setup(hass, entry)

    assert entry.version == 2
    assert entry.minor_version == 2
    assert entry.unique_id == "imap.example.org:alex@example.com"
    assert entry.data == DATA
    mailbox.session_factory.assert_called_with(
        "imap.example.org", 993, "alex@example.com", "secret", "INBOX"
    )
    assert mailbox.seen == set()  # the stored mark_as_read=False is honoured


async def test_unload_and_remove(hass: HomeAssistant, mailbox: FakeMailbox, hass_storage) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)
    assert storage_key(entry.entry_id) in hass_storage

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_key(entry.entry_id) not in hass_storage


async def test_migrate_2_0_entry_keeps_entities_and_orders(
    hass: HomeAssistant, mailbox: FakeMailbox, hass_storage
) -> None:
    """2.0 had one shared storage file and unique IDs with no mailbox in them."""
    entry = _entry(minor_version=1)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "amazon_order_status_shipped",
        config_entry=entry,
        suggested_object_id="my_renamed_shipped",
    )
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "last_check": "2026-11-25T11:00:00+00:00",
            "folder": "INBOX",
            "uid_validity": 1,
            "last_uid": 0,
            "orders": {
                ORDER_1: {
                    "status": "Shipped",
                    "subject": "Shipped: x",
                    "updated": "2026-11-24T10:00:00+00:00",
                    "tracking_url": None,
                }
            },
        },
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.minor_version == 2
    assert entry.unique_id == "imap.example.org:alex@example.com"
    assert STORAGE_KEY not in hass_storage
    assert ORDER_1 in hass_storage[storage_key(entry.entry_id)]["data"]["orders"]
    # The existing entity is reused under its new unique ID, not duplicated.
    assert registry.async_get(old.entity_id).unique_id == f"{entry.entry_id}_shipped"
    assert hass.states.get(old.entity_id).state == "1"
    assert hass.states.get("sensor.amazon_orders_shipped") is None


OTHER_DATA = {**DATA, "username": "sam@example.com"}
ORDER_3 = "111-0000003-0000003"


@pytest.fixture
def mailboxes():
    """One fake mailbox per login name."""
    boxes = {DATA["username"]: FakeMailbox(), OTHER_DATA["username"]: FakeMailbox()}
    with patch(
        "custom_components.amazon_order_status.coordinator.ImapSession",
        side_effect=lambda host, port, username, password, folder: FakeSession(
            boxes[username], folder
        ),
    ):
        yield boxes


def _second_entry() -> MockConfigEntry:
    return _entry(data=OTHER_DATA, title="Amazon Orders (sam@example.com)")


async def test_two_mailboxes_have_separate_sensors_and_totals(
    hass: HomeAssistant, mailboxes: dict[str, FakeMailbox], hass_storage
) -> None:
    alex, sam = mailboxes["alex@example.com"], mailboxes["sam@example.com"]
    _fill(alex)  # ORDER_1 shipped, ORDER_2 delivered
    sam.add(build_message("Shipped: Lamp", order_id=ORDER_3))
    first, second = _entry(), _second_entry()
    await _setup(hass, first)
    await _setup(hass, second)

    assert _count(hass, "shipped") == "1"
    assert _count(hass, "delivered") == "1"
    assert hass.states.get("sensor.amazon_orders_sam_example_com_shipped").state == "1"
    assert hass.states.get("sensor.amazon_orders_sam_example_com_delivered").state == "0"
    assert hass.states.get("sensor.amazon_orders_sam_example_com_last_updated") is not None

    total = hass.states.get("sensor.amazon_orders_total_shipped")
    assert total.state == "2"
    assert total.attributes["order_count"] == 2
    assert {(o["order_id"], o["mailbox"]) for o in total.attributes["orders"]} == {
        (ORDER_1, "Amazon Orders"),
        (ORDER_3, "Amazon Orders (sam@example.com)"),
    }
    assert hass.states.get("sensor.amazon_orders_total_delivered").state == "1"
    assert hass.states.get("sensor.amazon_orders_total_ordered").state == "0"
    assert hass.states.get("sensor.amazon_orders_total_out_for_delivery").state == "0"

    # Each mailbox keeps its own orders and scan position.
    assert set(hass_storage[storage_key(first.entry_id)]["data"]["orders"]) == {ORDER_1, ORDER_2}
    assert set(hass_storage[storage_key(second.entry_id)]["data"]["orders"]) == {ORDER_3}
    assert len(dr.async_entries_for_config_entry(dr.async_get(hass), second.entry_id)) == 1

    # News in one mailbox reaches the totals and names its mailbox.
    events = async_capture_events(hass, EVENT_ORDER_STATUS_CHANGED)
    sam.add(build_message("Delivered: Lamp", order_id=ORDER_3), received=NOW)
    await second.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "delivered") == "1"
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "1"
    assert hass.states.get("sensor.amazon_orders_total_delivered").state == "2"
    assert [e.data["mailbox"] for e in events] == ["Amazon Orders (sam@example.com)"]
    assert events[0].data["entry_id"] == second.entry_id


async def test_totals_count_an_order_seen_in_two_mailboxes_once(
    hass: HomeAssistant, mailboxes: dict[str, FakeMailbox]
) -> None:
    alex, sam = mailboxes["alex@example.com"], mailboxes["sam@example.com"]
    alex.add(build_message("Shipped: x", date="Mon, 23 Nov 2026 10:00:00 +0000"))
    sam.add(build_message("Shipped: x", date="Mon, 23 Nov 2026 10:00:00 +0000"))
    sam.add(build_message("Delivered: x", date="Tue, 24 Nov 2026 10:00:00 +0000"))
    await _setup(hass, _entry())
    await _setup(hass, _second_entry())

    # The mailbox with the latest news of the order decides its status.
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "0"
    delivered = hass.states.get("sensor.amazon_orders_total_delivered")
    assert delivered.state == "1"
    assert delivered.attributes["orders"][0]["mailbox"] == "Amazon Orders (sam@example.com)"


async def test_purge_order_covers_every_mailbox(
    hass: HomeAssistant, mailboxes: dict[str, FakeMailbox]
) -> None:
    mailboxes["alex@example.com"].add(build_message("Shipped: x"))
    mailboxes["sam@example.com"].add(build_message("Shipped: x"))
    mailboxes["sam@example.com"].add(build_message("Shipped: Lamp", order_id=ORDER_3))
    await _setup(hass, _entry())
    await _setup(hass, _second_entry())
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "2"

    await hass.services.async_call(DOMAIN, "purge_order", {"order_id": ORDER_1}, blocking=True)
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "0"
    assert hass.states.get("sensor.amazon_orders_sam_example_com_shipped").state == "1"
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "1"


async def test_totals_survive_reload_and_go_with_the_second_mailbox(
    hass: HomeAssistant, mailboxes: dict[str, FakeMailbox], hass_storage
) -> None:
    _fill(mailboxes["alex@example.com"])
    mailboxes["sam@example.com"].add(build_message("Shipped: Lamp", order_id=ORDER_3))
    first, second = _entry(), _second_entry()
    await _setup(hass, first)
    await _setup(hass, second)
    registry = er.async_get(hass)
    assert registry.async_get("sensor.amazon_orders_total_shipped").config_entry_id is None

    # While a mailbox is unloaded the totals cover the rest.
    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "1"
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "2"

    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert storage_key(second.entry_id) not in hass_storage
    assert storage_key(first.entry_id) in hass_storage
    assert _count(hass, "shipped") == "1"
    assert hass.states.get("sensor.amazon_orders_total_shipped") is None
    assert registry.async_get("sensor.amazon_orders_total_shipped") is None

    # Adding a mailbox again brings the totals back.
    third = _second_entry()
    await _setup(hass, third)
    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "2"


# --- Several orders in one package -------------------------------------------

ORDER_A = "111-0000008-0000008"
ORDER_B = "111-0000009-0000009"


def _package_mail(subject: str, shown_order: str, date: str, *, shipment: str = "SHIP9") -> bytes:
    """An email that shows one order number but links to ORDER_B's package."""
    link = (
        "https://www.amazon.com/progress-tracker/package?_encoding=UTF8"
        f"&orderId={ORDER_B}&packageIndex=0&shipmentId={shipment}"
    )
    return build_message(
        subject,
        order_id=shown_order,
        date=date,
        html=f'<p>Order # {shown_order}</p><a href="{link}">Track package</a>',
    )


async def test_orders_sharing_a_package_are_tracked_as_one(
    hass: HomeAssistant, mailbox: FakeMailbox, hass_storage
) -> None:
    mailbox.add(
        build_message("Ordered: Bulbs", order_id=ORDER_A, date="Sat, 21 Nov 2026 10:00:00 +0000")
    )
    mailbox.add(
        build_message("Ordered: Pens", order_id=ORDER_B, date="Sat, 21 Nov 2026 10:05:00 +0000")
    )
    entry = _entry()
    await _setup(hass, entry)
    assert _count(hass, "ordered") == "2"
    events = async_capture_events(hass, EVENT_ORDER_STATUS_CHANGED)

    # The shipped mail shows one order, the delivered mail the other.
    mailbox.add(
        _package_mail("Shipped 2 items: Bulbs, Pens", ORDER_A, "Mon, 23 Nov 2026 10:00:00 +0000"),
        received=NOW,
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "ordered") == "0"
    shipped = hass.states.get("sensor.amazon_orders_shipped")
    assert shipped.state == "1"
    assert shipped.attributes["orders"][0]["order_id"] == ORDER_A
    assert shipped.attributes["orders"][0]["order_ids"] == [ORDER_A, ORDER_B]

    mailbox.add(
        _package_mail("Delivered 2 items: Bulbs, Pens", ORDER_B, "Tue, 24 Nov 2026 10:00:00 +0000"),
        received=NOW,
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "0"
    delivered = hass.states.get("sensor.amazon_orders_delivered")
    assert delivered.state == "1"
    assert delivered.attributes["orders"][0]["order_ids"] == [ORDER_A, ORDER_B]

    assert [(e.data["order_id"], e.data["new_status"]) for e in events] == [
        (ORDER_A, "Shipped"),
        (ORDER_A, "Delivered"),
    ]
    assert events[-1].data["order_ids"] == [ORDER_A, ORDER_B]
    assert hass_storage[storage_key(entry.entry_id)]["data"]["orders"][ORDER_A]["order_ids"] == [
        ORDER_A,
        ORDER_B,
    ]

    # Either order number purges the package.
    await hass.services.async_call(DOMAIN, "purge_order", {"order_id": ORDER_B}, blocking=True)
    await hass.async_block_till_done()
    assert _count(hass, "delivered") == "0"


async def test_package_split_across_stored_orders_is_repaired_on_load(
    hass: HomeAssistant, mailbox: FakeMailbox, hass_storage
) -> None:
    """Orders stored by a version that did not recognise packages."""
    entry = _entry()
    link = f"https://www.amazon.com/progress-tracker/package?orderId={ORDER_B}&shipmentId=SHIP9"
    hass_storage[storage_key(entry.entry_id)] = {
        "version": 1,
        "data": {
            "last_check": NOW.isoformat(),
            "folder": "INBOX",
            "uid_validity": 1,
            "last_uid": 0,
            "orders": {
                ORDER_A: {
                    "status": "Shipped",
                    "subject": "Shipped 2 items: Bulbs, Pens",
                    "updated": "2026-11-23T10:00:00+00:00",
                    "tracking_url": link,
                },
                ORDER_B: {
                    "status": "Delivered",
                    "subject": "Delivered 2 items: Bulbs, Pens",
                    "updated": "2026-11-24T10:00:00+00:00",
                    "tracking_url": link,
                },
                ORDER_1: {
                    "status": "Shipped",
                    "subject": "Shipped: x",
                    "updated": "2026-11-24T10:00:00+00:00",
                    "tracking_url": link.replace(ORDER_B, ORDER_1).replace("SHIP9", "SHIP1"),
                },
            },
        },
    }
    await _setup(hass, entry)

    assert _count(hass, "shipped") == "1"
    delivered = hass.states.get("sensor.amazon_orders_delivered")
    assert delivered.state == "1"
    assert delivered.attributes["orders"][0]["order_id"] == ORDER_B
    assert delivered.attributes["orders"][0]["order_ids"] == [ORDER_B, ORDER_A]
    assert set(hass_storage[storage_key(entry.entry_id)]["data"]["orders"]) == {ORDER_B, ORDER_1}


async def test_orders_from_one_checkout_stay_separate(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    """An order link naming another order is not evidence of a shared package."""
    html = (
        f"<p>Order # {ORDER_A}</p><p>Order # {ORDER_B}</p>"
        f'<a href="https://www.amazon.com/your-orders/order-details?orderID={ORDER_A}">'
        "View or edit order</a>"
    )
    mailbox.add(build_message("Ordered 2 items: Bulbs, Pens", order_id=ORDER_A, html=html))
    await _setup(hass, _entry())

    ordered = hass.states.get("sensor.amazon_orders_ordered")
    assert ordered.state == "2"
    assert [o["order_ids"] for o in ordered.attributes["orders"]] == [[ORDER_A], [ORDER_B]]


async def test_totals_count_a_package_seen_in_two_mailboxes_once(
    hass: HomeAssistant, mailboxes: dict[str, FakeMailbox]
) -> None:
    alex, sam = mailboxes["alex@example.com"], mailboxes["sam@example.com"]
    alex.add(_package_mail("Shipped: x", ORDER_A, "Mon, 23 Nov 2026 10:00:00 +0000"))
    sam.add(_package_mail("Delivered: x", ORDER_B, "Tue, 24 Nov 2026 10:00:00 +0000"))
    await _setup(hass, _entry())
    await _setup(hass, _second_entry())

    assert hass.states.get("sensor.amazon_orders_total_shipped").state == "0"
    delivered = hass.states.get("sensor.amazon_orders_total_delivered")
    assert delivered.state == "1"
    assert delivered.attributes["orders"][0]["order_ids"] == [ORDER_B, ORDER_A]
