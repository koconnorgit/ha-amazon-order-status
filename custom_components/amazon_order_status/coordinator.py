"""Amazon Orders data coordinator."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_DELIVERED_RETENTION_DAYS,
    CONF_IMAP_FOLDER,
    CONF_IMAP_PORT,
    CONF_IMAP_SERVER,
    CONF_MARK_AS_READ,
    CONF_PASSWORD,
    CONF_STALE_ORDER_DAYS,
    CONF_TRUSTED_SENDERS,
    CONF_UPDATE_INTERVAL,
    CONF_USERNAME,
    DEFAULT_DELIVERED_RETENTION_DAYS,
    DEFAULT_IMAP_PORT,
    DEFAULT_MARK_AS_READ,
    DEFAULT_STALE_ORDER_DAYS,
    DEFAULT_UPDATE_INTERVAL,
    EVENT_ORDER_STATUS_CHANGED,
    STATUS_DELIVERED,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .imap_client import ImapAuthError, ImapError, ImapSession, normalize_folder
from .parser import package_handles, parse_trusted_senders
from .scanner import ScanResult, ScanState, scan_mailbox

_LOGGER = logging.getLogger(__name__)

type AmazonOrdersConfigEntry = ConfigEntry[AmazonOrdersCoordinator]

LAST_CHECK_KEY = "last_check"
ORDERS_KEY = "orders"
FOLDER_KEY = "folder"
UID_VALIDITY_KEY = "uid_validity"
LAST_UID_KEY = "last_uid"
# Every order number of an entry that covers several orders; absent otherwise.
ORDER_IDS_KEY = "order_ids"


_EPOCH = datetime.min.replace(tzinfo=UTC)


def storage_key(entry_id: str) -> str:
    """Return the storage key holding one mailbox's orders and scan position."""
    return f"{STORAGE_KEY}.{entry_id}"


def _as_utc(value: str | None) -> datetime | None:
    """Parse a stored ISO timestamp to an aware UTC datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def order_ids_of(order_id: str, order: dict[str, Any]) -> list[str]:
    """Return every order number an entry covers, the one it is keyed by first."""
    others = order.get(ORDER_IDS_KEY)
    if not isinstance(others, list):
        return [order_id]
    return list(dict.fromkeys([order_id, *(o for o in others if isinstance(o, str))]))


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class AmazonOrdersCoordinator(DataUpdateCoordinator[list[dict[str, Any]]]):
    """Fetch and track Amazon orders from order emails."""

    config_entry: AmazonOrdersConfigEntry

    def __init__(self, hass: HomeAssistant, entry: AmazonOrdersConfigEntry) -> None:
        options = entry.options
        interval = max(1, int(options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"Amazon Order Status ({entry.title})",
            update_interval=timedelta(minutes=interval),
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        self._orders: dict[str, dict[str, Any]] = {}
        self._scan_state = ScanState()
        self.last_check: datetime | None = None

        self._folder = normalize_folder(options.get(CONF_IMAP_FOLDER))
        self._mark_as_read = bool(options.get(CONF_MARK_AS_READ, DEFAULT_MARK_AS_READ))
        self._retention_days = int(
            options.get(CONF_DELIVERED_RETENTION_DAYS, DEFAULT_DELIVERED_RETENTION_DAYS)
        )
        self._stale_days = int(options.get(CONF_STALE_ORDER_DAYS, DEFAULT_STALE_ORDER_DAYS))
        self._trusted_senders = parse_trusted_senders(options.get(CONF_TRUSTED_SENDERS))

    async def async_load(self) -> None:
        """Load persisted orders and scan position, and publish them.

        Orders are available immediately after a restart; the first mailbox
        scan then runs in the background instead of holding up startup.
        """
        stored = await self._store.async_load() or {}
        orders = stored.get(ORDERS_KEY)
        self._orders = dict(orders) if isinstance(orders, dict) else {}
        self._scan_state = ScanState(
            folder=stored.get(FOLDER_KEY),
            uid_validity=_as_int(stored.get(UID_VALIDITY_KEY)),
            last_uid=_as_int(stored.get(LAST_UID_KEY)),
            last_check=_as_utc(stored.get(LAST_CHECK_KEY)),
        )
        # Until the first scan completes, report when data was last known good.
        self.last_check = self._scan_state.last_check
        _LOGGER.debug("Loaded %d stored Amazon orders", len(self._orders))
        # Also repairs orders stored before packages were recognised.
        if self._merge_packages():
            await self._async_save()
        self.async_set_updated_data(self._as_list())

    async def _async_save(self) -> None:
        state = self._scan_state
        await self._store.async_save(
            {
                LAST_CHECK_KEY: state.last_check.isoformat() if state.last_check else None,
                FOLDER_KEY: state.folder,
                UID_VALIDITY_KEY: state.uid_validity,
                LAST_UID_KEY: state.last_uid,
                ORDERS_KEY: self._orders,
            }
        )

    def _as_list(self) -> list[dict[str, Any]]:
        """Return orders in the shape the sensors and templates consume."""
        return [
            {**order, "order_id": order_id, ORDER_IDS_KEY: order_ids_of(order_id, order)}
            for order_id, order in self._orders.items()
        ]

    def _key_for(self, order_id: str) -> str | None:
        """Return the key of the entry covering an order number, if tracked."""
        if order_id in self._orders:
            return order_id
        for key, order in self._orders.items():
            if order_id in order_ids_of(key, order):
                return key
        return None

    def _scan(self, state: ScanState, now: datetime) -> ScanResult:
        """Blocking mailbox scan; runs in an executor thread."""
        data = self.config_entry.data
        with ImapSession(
            data[CONF_IMAP_SERVER],
            data.get(CONF_IMAP_PORT, DEFAULT_IMAP_PORT),
            data[CONF_USERNAME],
            data[CONF_PASSWORD],
            self._folder,
        ) as session:
            return scan_mailbox(
                session,
                state,
                now,
                mark_as_read=self._mark_as_read,
                trusted_senders=self._trusted_senders,
            )

    async def _async_update_data(self) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        try:
            result = await self.hass.async_add_executor_job(self._scan, self._scan_state, now)
        except ImapAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ImapError as err:
            # Entities keep their last values; see sensor.available.
            raise UpdateFailed(str(err)) from err

        changed = self._apply_updates(result)
        changed |= self._merge_packages()
        changed |= self._purge_expired(now)

        previous = self._scan_state
        self._scan_state = ScanState(
            folder=result.folder,
            uid_validity=result.uid_validity,
            last_uid=result.last_uid,
            last_check=now,
        )
        self.last_check = now

        position_moved = (
            previous.folder != result.folder
            or previous.uid_validity != result.uid_validity
            or previous.last_uid != result.last_uid
        )
        if changed or position_moved:
            await self._async_save()

        return self._as_list()

    @callback
    def _apply_updates(self, result: ScanResult) -> bool:
        """Merge scan results into the tracked orders. Returns True on change."""
        changed = False
        for update in result.updates:
            for order_id in update.order_ids:
                # The order may be tracked under another order's number.
                key = self._key_for(order_id) or order_id
                existing = self._orders.get(key)
                if existing is not None:
                    existing_updated = _as_utc(existing.get("updated"))
                    if existing_updated is not None and update.received < existing_updated:
                        continue

                old_status = existing.get("status") if existing else None
                new_order = {
                    "status": update.status,
                    "subject": update.subject,
                    "updated": update.updated.isoformat(),
                    "tracking_url": update.tracking_url
                    or (existing.get("tracking_url") if existing else None),
                }
                if existing is not None and ORDER_IDS_KEY in existing:
                    new_order[ORDER_IDS_KEY] = existing[ORDER_IDS_KEY]
                if new_order == existing:
                    continue
                self._orders[key] = new_order
                changed = True
                _LOGGER.debug("Order %s: %s -> %s", key, old_status, update.status)

                # A first scan of a mailbox reports history, not news.
                if not result.initial and old_status != update.status:
                    self.hass.bus.async_fire(
                        EVENT_ORDER_STATUS_CHANGED,
                        {
                            "order_id": key,
                            ORDER_IDS_KEY: order_ids_of(key, new_order),
                            "old_status": old_status,
                            "new_status": update.status,
                            "subject": update.subject,
                            "tracking_url": new_order["tracking_url"],
                            "updated": new_order["updated"],
                            "mailbox": self.config_entry.title,
                            "entry_id": self.config_entry.entry_id,
                        },
                    )
        return changed

    @callback
    def _merge_packages(self) -> bool:
        """Fold orders that travel in one package into a single entry.

        The entry with the latest email survives and lists every order number.
        Returns True on change.
        """
        changed = False
        # Order number or shipment ID -> key of the entry it belongs to.
        owners: dict[str, str] = {}
        for key in list(self._orders):
            order = self._orders[key]
            handles = package_handles(order_ids_of(key, order), order.get("tracking_url"))

            for other_key in {owners[h] for h in handles if h in owners}:
                other = self._orders.pop(other_key)
                order = self._orders.pop(key)
                newer, older = (
                    (order, other)
                    if (_as_utc(order.get("updated")) or _EPOCH)
                    >= (_as_utc(other.get("updated")) or _EPOCH)
                    else (other, order)
                )
                survivor_key, absorbed_key = (
                    (key, other_key) if newer is order else (other_key, key)
                )
                _LOGGER.debug(
                    "Orders %s and %s share a package; tracking them as one",
                    survivor_key,
                    absorbed_key,
                )
                self._orders[survivor_key] = {
                    **newer,
                    "tracking_url": newer.get("tracking_url") or older.get("tracking_url"),
                    ORDER_IDS_KEY: list(
                        dict.fromkeys(
                            [
                                *order_ids_of(survivor_key, newer),
                                *order_ids_of(absorbed_key, older),
                            ]
                        )
                    ),
                }
                owners = {h: survivor_key if k == absorbed_key else k for h, k in owners.items()}
                key = survivor_key
                changed = True

            for handle in handles:
                owners[handle] = key
        return changed

    @callback
    def _purge_expired(self, now: datetime) -> bool:
        """Drop delivered orders past retention and undelivered ones gone stale."""
        delivered_cutoff = now - timedelta(days=self._retention_days)
        stale_cutoff = now - timedelta(days=self._stale_days) if self._stale_days > 0 else None

        to_remove: list[str] = []
        for order_id, order in self._orders.items():
            updated = _as_utc(order.get("updated"))
            if updated is None:
                continue
            if order.get("status") == STATUS_DELIVERED:
                if updated < delivered_cutoff:
                    to_remove.append(order_id)
            elif stale_cutoff is not None and updated < stale_cutoff:
                to_remove.append(order_id)

        for order_id in to_remove:
            _LOGGER.debug("Removing expired order %s", order_id)
            self._orders.pop(order_id, None)
        return bool(to_remove)

    async def async_purge_order(self, order_id: str) -> bool:
        """Stop tracking one order. Returns True if it was being tracked.

        Orders sharing its package are one entry and go with it.
        """
        key = self._key_for(order_id)
        if key is None:
            return False
        del self._orders[key]
        _LOGGER.debug("Purged order %s by user request", order_id)
        await self._async_save()
        # Publish without disturbing the polling schedule or failure state.
        self.data = self._as_list()
        self.async_update_listeners()
        return True
