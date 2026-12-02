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
from custom_components.amazon_order_status.imap_client import (
    ImapAuthError,
    ImapConnectionError,
)

from .common import ORDER_1, ORDER_2, FakeMailbox, build_message, load_fixture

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
        title="Amazon Orders",
        version=kwargs.pop("version", 2),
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

    stored = hass_storage[STORAGE_KEY]["data"]
    assert stored["last_uid"] == 3
    assert stored["uid_validity"] == 1
    assert stored["folder"] == "INBOX"
    assert set(stored["orders"]) == {ORDER_1, ORDER_2}

    # Entity and unique IDs are unchanged from 1.x.
    registry = er.async_get(hass)
    assert (
        registry.async_get("sensor.amazon_orders_out_for_delivery").unique_id
        == "amazon_order_status_out_for_delivery"
    )
    assert (
        registry.async_get("sensor.amazon_orders_last_updated").unique_id
        == "amazon_order_status_last_updated"
    )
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
    entry = _entry()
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
    await _setup(hass, _entry())

    assert _count(hass, "shipped") == "0"
    assert _count(hass, "delivered") == "0"
    assert hass_storage[STORAGE_KEY]["data"]["last_uid"] == 3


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
    await _setup(hass, _entry())

    await hass.services.async_call(
        DOMAIN, "purge_order", {"order_id": f" {ORDER_1} "}, blocking=True
    )
    await hass.async_block_till_done()
    assert _count(hass, "shipped") == "0"
    assert ORDER_1 not in hass_storage[STORAGE_KEY]["data"]["orders"]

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
    assert entry.data == DATA
    mailbox.session_factory.assert_called_with(
        "imap.example.org", 993, "alex@example.com", "secret", "INBOX"
    )
    assert mailbox.seen == set()  # the stored mark_as_read=False is honoured


async def test_unload_and_remove(hass: HomeAssistant, mailbox: FakeMailbox, hass_storage) -> None:
    _fill(mailbox)
    entry = _entry()
    await _setup(hass, entry)
    assert STORAGE_KEY in hass_storage

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert STORAGE_KEY not in hass_storage
