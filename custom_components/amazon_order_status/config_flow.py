"""Config flow for the Amazon Order Status integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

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
    DEFAULT_TRUSTED_SENDERS,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
)
from .imap_client import (
    ImapAuthError,
    ImapError,
    ImapFolderError,
    normalize_folder,
    validate_connection,
)

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _number(minimum: int, maximum: int, unit: str | None = None) -> NumberSelector:
    config = NumberSelectorConfig(min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return NumberSelector(config)


_PORT_SELECTOR = _number(1, 65535)

CONNECTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_IMAP_SERVER): TextSelector(),
        vol.Required(CONF_IMAP_PORT, default=DEFAULT_IMAP_PORT): _PORT_SELECTOR,
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
    }
)

USER_SCHEMA = CONNECTION_SCHEMA.extend(
    {
        vol.Optional(CONF_IMAP_FOLDER, default=""): TextSelector(),
        vol.Required(CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL): _number(
            1, 1440, "minutes"
        ),
        vol.Required(CONF_MARK_AS_READ, default=DEFAULT_MARK_AS_READ): BooleanSelector(),
    }
)

REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR})

OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL): _number(
            1, 1440, "minutes"
        ),
        vol.Required(
            CONF_DELIVERED_RETENTION_DAYS, default=DEFAULT_DELIVERED_RETENTION_DAYS
        ): _number(0, 365, "days"),
        vol.Required(CONF_STALE_ORDER_DAYS, default=DEFAULT_STALE_ORDER_DAYS): _number(
            0, 365, "days"
        ),
        vol.Required(CONF_MARK_AS_READ, default=DEFAULT_MARK_AS_READ): BooleanSelector(),
        vol.Optional(CONF_IMAP_FOLDER, default=""): TextSelector(),
        vol.Optional(CONF_TRUSTED_SENDERS, default=DEFAULT_TRUSTED_SENDERS): TextSelector(),
    }
)

_INT_KEYS = (
    CONF_IMAP_PORT,
    CONF_UPDATE_INTERVAL,
    CONF_DELIVERED_RETENTION_DAYS,
    CONF_STALE_ORDER_DAYS,
)


def _normalize(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Number selectors return floats; store whole numbers and trimmed text."""
    data = dict(user_input)
    for key in _INT_KEYS:
        if key in data:
            data[key] = int(data[key])
    for key in (CONF_IMAP_SERVER, CONF_USERNAME, CONF_IMAP_FOLDER, CONF_TRUSTED_SENDERS):
        if isinstance(data.get(key), str):
            data[key] = data[key].strip()
    return data


def mailbox_unique_id(data: Mapping[str, Any]) -> str:
    """Identify a mailbox so the same one is not configured twice."""
    return f"{data[CONF_IMAP_SERVER]}:{data[CONF_USERNAME]}".lower()


async def async_validate_imap(
    hass: HomeAssistant, data: Mapping[str, Any], folder: str | None
) -> str | None:
    """Try the connection; return an error key or None on success."""
    try:
        await hass.async_add_executor_job(
            validate_connection,
            data[CONF_IMAP_SERVER],
            data.get(CONF_IMAP_PORT, DEFAULT_IMAP_PORT),
            data[CONF_USERNAME],
            data[CONF_PASSWORD],
            folder,
        )
    except ImapAuthError:
        return "invalid_auth"
    except ImapFolderError:
        return "folder_not_found"
    except ImapError:
        return "cannot_connect"
    return None


class AmazonOrdersConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Amazon Order Status."""

    VERSION = 2
    MINOR_VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            data = _normalize(user_input)
            await self.async_set_unique_id(mailbox_unique_id(data))
            self._abort_if_unique_id_configured()
            error = await async_validate_imap(self.hass, data, data.get(CONF_IMAP_FOLDER))
            if error is None:
                # The first mailbox keeps the plain name, and with it the
                # documented entity IDs; later ones are named after the login.
                title = "Amazon Orders"
                if self._async_current_entries(include_ignore=False):
                    title = f"Amazon Orders ({data[CONF_USERNAME]})"
                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_IMAP_SERVER: data[CONF_IMAP_SERVER],
                        CONF_IMAP_PORT: data[CONF_IMAP_PORT],
                        CONF_USERNAME: data[CONF_USERNAME],
                        CONF_PASSWORD: data[CONF_PASSWORD],
                    },
                    options={
                        CONF_UPDATE_INTERVAL: data[CONF_UPDATE_INTERVAL],
                        CONF_DELIVERED_RETENTION_DAYS: DEFAULT_DELIVERED_RETENTION_DAYS,
                        CONF_STALE_ORDER_DAYS: DEFAULT_STALE_ORDER_DAYS,
                        CONF_MARK_AS_READ: data[CONF_MARK_AS_READ],
                        CONF_IMAP_FOLDER: data.get(CONF_IMAP_FOLDER, ""),
                        CONF_TRUSTED_SENDERS: DEFAULT_TRUSTED_SENDERS,
                    },
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start reauthentication after the server rejected the password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            data = {**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            error = await async_validate_imap(self.hass, data, entry.options.get(CONF_IMAP_FOLDER))
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"username": entry.data.get(CONF_USERNAME, "")},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the server, port, username or password."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            data = _normalize(user_input)
            unique_id = mailbox_unique_id(data)
            other = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
            if other is not None and other.entry_id != entry.entry_id:
                return self.async_abort(reason="already_configured")
            error = await async_validate_imap(self.hass, data, entry.options.get(CONF_IMAP_FOLDER))
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, unique_id=unique_id, data_updates=data
                )
            errors["base"] = error

        suggested = user_input or {
            key: value for key, value in entry.data.items() if key != CONF_PASSWORD
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(CONNECTION_SCHEMA, suggested),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> AmazonOrdersOptionsFlow:
        """Return the options flow handler."""
        return AmazonOrdersOptionsFlow()


class AmazonOrdersOptionsFlow(OptionsFlowWithReload):
    """Options flow; the entry reloads automatically when options change."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        entry = self.config_entry
        errors: dict[str, str] = {}

        if user_input is not None:
            options = _normalize(user_input)
            options.setdefault(CONF_IMAP_FOLDER, "")
            options.setdefault(CONF_TRUSTED_SENDERS, DEFAULT_TRUSTED_SENDERS)

            old_folder = normalize_folder(entry.options.get(CONF_IMAP_FOLDER))
            new_folder = normalize_folder(options[CONF_IMAP_FOLDER])
            error = None
            if new_folder != old_folder:
                # Only a folder change needs the server; other options can be
                # saved while the mail server is unreachable.
                error = await async_validate_imap(self.hass, entry.data, new_folder)
            if error is None:
                return self.async_create_entry(data={**entry.options, **options})
            errors[CONF_IMAP_FOLDER if error == "folder_not_found" else "base"] = error

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, user_input or entry.options
            ),
            errors=errors,
        )
