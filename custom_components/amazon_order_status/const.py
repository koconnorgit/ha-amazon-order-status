"""Constants for the Amazon Order Status integration."""

DOMAIN = "amazon_order_status"

# Config entry data
CONF_IMAP_SERVER = "imap_server"
CONF_IMAP_PORT = "imap_port"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
# Only present in version 1 entries; migrated into CONF_USERNAME.
CONF_LEGACY_EMAIL = "email"

# Config entry options
CONF_UPDATE_INTERVAL = "update_interval"
CONF_MARK_AS_READ = "mark_as_read"
CONF_DELIVERED_RETENTION_DAYS = "delivered_retention_days"
CONF_IMAP_FOLDER = "imap_folder"
CONF_STALE_ORDER_DAYS = "stale_order_days"
CONF_TRUSTED_SENDERS = "trusted_senders"

DEFAULT_IMAP_PORT = 993
DEFAULT_IMAP_FOLDER = "INBOX"
DEFAULT_UPDATE_INTERVAL = 5  # minutes
DEFAULT_MARK_AS_READ = True
DEFAULT_DELIVERED_RETENTION_DAYS = 30
DEFAULT_STALE_ORDER_DAYS = 30  # 0 disables expiry of undelivered orders
DEFAULT_TRUSTED_SENDERS = ""

IMAP_TIMEOUT = 30  # seconds, applies to connect and to every command
INITIAL_SCAN_DAYS = 14

STATUS_ORDERED = "Ordered"
STATUS_SHIPPED = "Shipped"
STATUS_OUT_FOR_DELIVERY = "Out for delivery"
STATUS_DELIVERED = "Delivered"
STATUSES = (
    STATUS_ORDERED,
    STATUS_SHIPPED,
    STATUS_OUT_FOR_DELIVERY,
    STATUS_DELIVERED,
)

SERVICE_PURGE_ORDER = "purge_order"
ATTR_ORDER_ID = "order_id"

EVENT_ORDER_STATUS_CHANGED = "amazon_order_status_changed"

STORAGE_KEY = "amazon_order_status"
STORAGE_VERSION = 1
