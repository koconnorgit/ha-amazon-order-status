"""Amazon Order Status integration."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_ORDER_ID,
    CONF_IMAP_PORT,
    CONF_LEGACY_EMAIL,
    CONF_USERNAME,
    DEFAULT_IMAP_PORT,
    DOMAIN,
    SERVICE_PURGE_ORDER,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .coordinator import AmazonOrdersConfigEntry, AmazonOrdersCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PURGE_ORDER_SCHEMA = vol.Schema({vol.Required(ATTR_ORDER_ID): cv.string})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services."""

    async def handle_purge_order(call: ServiceCall) -> None:
        order_id = call.data[ATTR_ORDER_ID].strip()
        if not order_id:
            raise ServiceValidationError("order_id is empty")

        removed = False
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if await entry.runtime_data.async_purge_order(order_id):
                removed = True
        if not removed:
            raise ServiceValidationError(f"Order {order_id} is not being tracked")

    hass.services.async_register(
        DOMAIN, SERVICE_PURGE_ORDER, handle_purge_order, schema=PURGE_ORDER_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> bool:
    """Set up Amazon Order Status from a config entry."""
    coordinator = AmazonOrdersCoordinator(hass, entry)
    await coordinator.async_load()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Stored orders are already published; scan the mailbox without making
    # Home Assistant startup wait on the mail server.
    entry.async_create_background_task(hass, coordinator.async_refresh(), f"{DOMAIN}_initial_scan")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> None:
    """Delete stored orders when the integration is removed."""
    if not hass.config_entries.async_entries(DOMAIN):
        await Store(hass, STORAGE_VERSION, STORAGE_KEY).async_remove()


async def async_migrate_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> bool:
    """Migrate old config entries."""
    if entry.version > 2:
        return False

    if entry.version == 1:
        data = dict(entry.data)
        # Version 1 asked for both an email address and a username but always
        # logged in with the email address, so that is the value known to work.
        legacy_email = data.pop(CONF_LEGACY_EMAIL, None)
        if legacy_email:
            data[CONF_USERNAME] = legacy_email
        data.setdefault(CONF_IMAP_PORT, DEFAULT_IMAP_PORT)
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.debug("Migrated Amazon Order Status config entry to version 2")

    return True
