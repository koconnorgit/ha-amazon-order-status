"""Tests for the config, reauth, reconfigure and options flows."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_order_status.const import DOMAIN
from custom_components.amazon_order_status.imap_client import (
    ImapAuthError,
    ImapConnectionError,
    ImapFolderError,
)

from .common import FakeMailbox

VALIDATE = "custom_components.amazon_order_status.config_flow.validate_connection"

USER_INPUT = {
    "imap_server": " imap.example.org ",
    "imap_port": 993,
    "username": "alex@example.com",
    "password": "secret",
    "imap_folder": "Amazon",
    "update_interval": 10,
    "mark_as_read": False,
}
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


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Amazon Orders",
        version=2,
        minor_version=2,
        unique_id="imap.example.org:alex@example.com",
        data=DATA,
        options=OPTIONS,
    )


async def test_user_flow_creates_entry(hass: HomeAssistant, mailbox: FakeMailbox) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    with patch(VALIDATE) as validate:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
        await hass.async_block_till_done(wait_background_tasks=True)

    validate.assert_called_once_with(
        "imap.example.org", 993, "alex@example.com", "secret", "Amazon"
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Amazon Orders"
    assert result["result"].unique_id == "imap.example.org:alex@example.com"
    assert result["result"].minor_version == 2
    assert result["data"] == DATA
    assert result["options"] == {
        "update_interval": 10,
        "delivered_retention_days": 30,
        "stale_order_days": 30,
        "mark_as_read": False,
        "imap_folder": "Amazon",
        "trusted_senders": "",
    }
    assert isinstance(result["data"]["imap_port"], int)


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (ImapAuthError("no"), "invalid_auth"),
        (ImapFolderError("no"), "folder_not_found"),
        (ImapConnectionError("no"), "cannot_connect"),
    ],
)
async def test_user_flow_errors_then_recovers(
    hass: HomeAssistant, mailbox: FakeMailbox, error: Exception, key: str
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(VALIDATE, side_effect=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": key}

    with patch(VALIDATE):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_second_mailbox_can_be_added(hass: HomeAssistant, mailbox: FakeMailbox) -> None:
    _entry().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    with patch(VALIDATE):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**USER_INPUT, "username": "Sam@Example.com"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Amazon Orders (Sam@Example.com)"
    assert result["result"].unique_id == "imap.example.org:sam@example.com"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


async def test_same_mailbox_cannot_be_added_twice(hass: HomeAssistant) -> None:
    _entry().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(VALIDATE) as validate:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**USER_INPUT, "username": "ALEX@example.com"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    validate.assert_not_called()


async def test_reauth_flow_updates_password(hass: HomeAssistant, mailbox: FakeMailbox) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    with patch(VALIDATE, side_effect=ImapAuthError("no")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "still-wrong"}
        )
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["password"] == "secret"

    with patch(VALIDATE) as validate:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "new-secret"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    validate.assert_called_once_with("imap.example.org", 993, "alex@example.com", "new-secret", "")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {**DATA, "password": "new-secret"}


async def test_reconfigure_flow(hass: HomeAssistant, mailbox: FakeMailbox) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"

    new = {
        "imap_server": "mail.example.net",
        "imap_port": 1993,
        "username": "alex",
        "password": "other",
    }
    with patch(VALIDATE):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], new)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == new
    assert entry.options == OPTIONS
    assert entry.unique_id == "mail.example.net:alex"


async def test_reconfigure_cannot_take_over_another_mailbox(hass: HomeAssistant) -> None:
    _entry().add_to_hass(hass)
    other = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=2,
        unique_id="imap.example.org:sam@example.com",
        data={**DATA, "username": "sam@example.com"},
        options=OPTIONS,
    )
    other.add_to_hass(hass)
    result = await other.start_reconfigure_flow(hass)
    with patch(VALIDATE) as validate:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    validate.assert_not_called()
    assert other.data["username"] == "sam@example.com"


async def test_options_flow_reloads_without_touching_server(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    first = entry.runtime_data

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    with patch(VALIDATE) as validate:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "update_interval": 15,
                "delivered_retention_days": 3,
                "stale_order_days": 0,
                "mark_as_read": False,
                "imap_folder": "",
                "trusted_senders": "partner@example.org",
            },
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    validate.assert_not_called()  # folder unchanged: no need to reach the server
    assert entry.options["update_interval"] == 15
    assert entry.options["trusted_senders"] == "partner@example.org"
    # The entry was reloaded with the new settings.
    assert entry.runtime_data is not first
    assert entry.runtime_data.update_interval.total_seconds() == 15 * 60


async def test_options_flow_validates_a_new_folder(
    hass: HomeAssistant, mailbox: FakeMailbox
) -> None:
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    user_input = {**OPTIONS, "imap_folder": "Nope"}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(VALIDATE, side_effect=ImapFolderError("no")):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"imap_folder": "folder_not_found"}
    assert entry.options["imap_folder"] == ""

    with patch(VALIDATE) as validate:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {**OPTIONS, "imap_folder": "Amazon"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    validate.assert_called_once_with(
        "imap.example.org", 993, "alex@example.com", "secret", "Amazon"
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["imap_folder"] == "Amazon"
