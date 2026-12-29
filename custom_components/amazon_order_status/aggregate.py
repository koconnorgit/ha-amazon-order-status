"""Totals across every configured mailbox.

Each mailbox is its own config entry with its own sensors. When more than one
mailbox is configured, a set of "total" sensors combines them. Those sensors
belong to no single entry, so they are set up through the sensor platform
directly and managed here.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, STATUSES

if TYPE_CHECKING:
    from .coordinator import AmazonOrdersConfigEntry, AmazonOrdersCoordinator

DATA_AGGREGATOR: HassKey[OrderAggregator] = HassKey(f"{DOMAIN}_aggregator")

_EPOCH = datetime.min.replace(tzinfo=UTC)


def status_slug(status: str) -> str:
    """Return the form of a status used in unique IDs."""
    return status.lower().replace(" ", "_")


def total_unique_id(status: str) -> str:
    """Return the unique ID of the total sensor for a status."""
    return f"{DOMAIN}_total_{status_slug(status)}"


def _updated(order: dict[str, Any]) -> datetime:
    try:
        parsed = datetime.fromisoformat(order.get("updated") or "")
    except (TypeError, ValueError):
        return _EPOCH
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


class OrderAggregator:
    """Combine the orders of all loaded mailboxes and own the total sensors."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._coordinators: dict[str, AmazonOrdersCoordinator] = {}
        self._listeners: set[CALLBACK_TYPE] = set()
        self._add_entities: AddEntitiesCallback | None = None
        self._created = False

    @callback
    def async_platform_ready(self, async_add_entities: AddEntitiesCallback) -> None:
        """Remember how to add the total sensors once they are needed."""
        self._add_entities = async_add_entities
        self.async_sync()

    @callback
    def async_register(self, entry: AmazonOrdersConfigEntry) -> None:
        """Include a mailbox in the totals until its entry unloads."""
        coordinator = entry.runtime_data
        self._coordinators[entry.entry_id] = coordinator
        remove_listener = coordinator.async_add_listener(self._async_notify)

        @callback
        def _unregister() -> None:
            remove_listener()
            self._coordinators.pop(entry.entry_id, None)
            self._async_notify()

        entry.async_on_unload(_unregister)
        self.async_sync()
        self._async_notify()

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> Callable[[], None]:
        """Call listener whenever any mailbox's orders change."""
        self._listeners.add(listener)

        @callback
        def _remove() -> None:
            self._listeners.discard(listener)

        return _remove

    @callback
    def _async_notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def async_sync(self) -> None:
        """Create the total sensors for two or more mailboxes, else remove them.

        This counts configured mailboxes rather than loaded ones so the sensors
        survive a mailbox being reloaded.
        """
        entries = self.hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        if len(entries) >= 2:
            if not self._created and self._add_entities is not None:
                self._created = True
                self._add_entities(AmazonOrdersTotalSensor(self, status) for status in STATUSES)
            return

        # Removing the registry entry also removes a live entity.
        self._created = False
        registry = er.async_get(self.hass)
        for status in STATUSES:
            entity_id = registry.async_get_entity_id(SENSOR_DOMAIN, DOMAIN, total_unique_id(status))
            if entity_id is not None:
                registry.async_remove(entity_id)

    def orders(self, status: str) -> list[dict[str, Any]]:
        """Return the orders in a status across all mailboxes.

        An order whose emails arrive in more than one mailbox is counted once,
        using whichever mailbox has the most recent news of it.
        """
        merged: dict[str, dict[str, Any]] = {}
        for coordinator in self._coordinators.values():
            mailbox = coordinator.config_entry.title
            for order in coordinator.data or ():
                order_id = order.get("order_id")
                current = merged.get(order_id)
                if current is None or _updated(order) > _updated(current):
                    merged[order_id] = {**order, "mailbox": mailbox}
        return [
            {
                "order_id": order.get("order_id"),
                "subject": order.get("subject"),
                "updated": order.get("updated"),
                "tracking_url": order.get("tracking_url"),
                "mailbox": order["mailbox"],
            }
            for order in merged.values()
            if order.get("status") == status
        ]


class AmazonOrdersTotalSensor(SensorEntity):
    """Number of Amazon orders in one status across all mailboxes."""

    _attr_icon = "mdi:package-variant-closed"
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.MEASUREMENT
    _unrecorded_attributes = frozenset({"orders"})

    def __init__(self, aggregator: OrderAggregator, status: str) -> None:
        self._aggregator = aggregator
        self._status = status
        self._attr_unique_id = total_unique_id(status)
        self._attr_name = f"Amazon Orders Total {status}"

    async def async_added_to_hass(self) -> None:
        """Follow changes in every mailbox."""
        self.async_on_remove(self._aggregator.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> int:
        """Return the number of orders in this status."""
        return len(self._aggregator.orders(self._status))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the orders in this status."""
        orders = self._aggregator.orders(self._status)
        return {"order_count": len(orders), "orders": orders}
