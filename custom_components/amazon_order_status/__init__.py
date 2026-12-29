"""Amazon Order Status integration."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import discovery
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .aggregate import DATA_AGGREGATOR, OrderAggregator
from .config_flow import mailbox_unique_id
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
from .coordinator import AmazonOrdersConfigEntry, AmazonOrdersCoordinator, storage_key

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PURGE_ORDER_SCHEMA = vol.Schema({vol.Required(ATTR_ORDER_ID): cv.string})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services and the sensors that total all mailboxes."""
    hass.data[DATA_AGGREGATOR] = OrderAggregator(hass)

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

    hass.async_create_task(discovery.async_load_platform(hass, Platform.SENSOR, DOMAIN, {}, config))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> bool:
    """Set up Amazon Order Status from a config entry."""
    coordinator = AmazonOrdersCoordinator(hass, entry)
    await coordinator.async_load()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    hass.data[DATA_AGGREGATOR].async_register(entry)

    # Stored orders are already published; scan the mailbox without making
    # Home Assistant startup wait on the mail server.
    entry.async_create_background_task(hass, coordinator.async_refresh(), f"{DOMAIN}_initial_scan")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> None:
    """Delete a mailbox's stored orders when it is removed."""
    await Store(hass, STORAGE_VERSION, storage_key(entry.entry_id)).async_remove()
    # With one mailbox left there is nothing to total.
    if (aggregator := hass.data.get(DATA_AGGREGATOR)) is not None:
        aggregator.async_sync()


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
        hass.config_entries.async_update_entry(entry, data=data, version=2, minor_version=1)
        _LOGGER.debug("Migrated Amazon Order Status config entry to version 2")

    if entry.version == 2 and entry.minor_version < 2:
        await _async_migrate_to_per_mailbox(hass, entry)
        _LOGGER.debug("Migrated Amazon Order Status config entry to version 2.2")

    return True


async def _async_migrate_to_per_mailbox(
    hass: HomeAssistant, entry: AmazonOrdersConfigEntry
) -> None:
    """Give the single pre-2.1 mailbox its own storage, unique IDs and identity.

    Until 2.1 only one mailbox could exist, so storage and unique IDs were
    shared names. Entity IDs, tracked orders and the scan position carry over.
    """
    legacy_store: Store[dict] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    stored = await legacy_store.async_load()
    if stored is not None:
        await Store(hass, STORAGE_VERSION, storage_key(entry.entry_id)).async_save(stored)
        await legacy_store.async_remove()

    prefix = f"{DOMAIN}_"

    @callback
    def _new_unique_id(entity_entry: er.RegistryEntry) -> dict[str, str] | None:
        if not entity_entry.unique_id.startswith(prefix):
            return None
        return {"new_unique_id": f"{entry.entry_id}_{entity_entry.unique_id[len(prefix) :]}"}

    await er.async_migrate_entries(hass, entry.entry_id, _new_unique_id)

    unique_id = mailbox_unique_id(entry.data)
    if hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id) is not None:
        unique_id = entry.unique_id
    hass.config_entries.async_update_entry(entry, minor_version=2, unique_id=unique_id)
