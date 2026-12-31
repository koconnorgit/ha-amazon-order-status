"""Amazon Order Status sensors."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    AddEntitiesCallback,
)
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .aggregate import DATA_AGGREGATOR, status_slug
from .const import DOMAIN, STATUSES
from .coordinator import AmazonOrdersConfigEntry, AmazonOrdersCoordinator


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the sensors that total all mailboxes; they belong to no one entry."""
    if discovery_info is None:
        return
    hass.data[DATA_AGGREGATOR].async_platform_ready(async_add_entities)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AmazonOrdersConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors of one mailbox."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        AmazonOrderStatusSensor(coordinator, status) for status in STATUSES
    ]
    entities.append(AmazonOrdersLastUpdatedSensor(coordinator))
    async_add_entities(entities)


class AmazonOrdersEntity(CoordinatorEntity[AmazonOrdersCoordinator]):
    """Common behaviour for the integration's entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AmazonOrdersCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        # The first mailbox is titled "Amazon Orders", which keeps the entity
        # IDs used since 1.x; further mailboxes are told apart by their title.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="Amazon",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        """Keep the last known values while the mail server is unreachable.

        The "last updated" sensor shows how fresh the data is.
        """
        return self.coordinator.data is not None


class AmazonOrderStatusSensor(AmazonOrdersEntity, SensorEntity):
    """Number of Amazon orders in one status, with the orders as an attribute."""

    _attr_icon = "mdi:package-variant"
    _attr_state_class = SensorStateClass.MEASUREMENT
    # The order list can be large and changes often; keep it out of the database.
    _unrecorded_attributes = frozenset({"orders"})

    def __init__(self, coordinator: AmazonOrdersCoordinator, status: str) -> None:
        super().__init__(coordinator, status_slug(status))
        self._status = status
        self._attr_name = status

    def _orders(self) -> list[dict[str, Any]]:
        return [
            {
                "order_id": order.get("order_id"),
                "order_ids": order.get("order_ids"),
                "subject": order.get("subject"),
                "updated": order.get("updated"),
                "tracking_url": order.get("tracking_url"),
            }
            for order in self.coordinator.data or ()
            if order.get("status") == self._status
        ]

    @property
    def native_value(self) -> int:
        """Return the number of orders in this status."""
        return sum(
            1 for order in self.coordinator.data or () if order.get("status") == self._status
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the orders in this status."""
        orders = self._orders()
        return {"order_count": len(orders), "orders": orders}


class AmazonOrdersLastUpdatedSensor(AmazonOrdersEntity, SensorEntity):
    """When the mailbox was last checked successfully."""

    _attr_icon = "mdi:clock-check-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: AmazonOrdersCoordinator) -> None:
        super().__init__(coordinator, "last_updated")
        self._attr_name = "Last Updated"

    @property
    def native_value(self) -> datetime | None:
        """Return the time of the last successful mailbox check."""
        return self.coordinator.last_check
