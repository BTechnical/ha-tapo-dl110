"""Config flow for Tapo DL100."""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import DlklapApi, DlklapAuthError, DlklapError, build_control_key_ssl_context
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USERNAME,
    CONF_IP,
    CONF_POLL_SECONDS,
    DEFAULT_POLL_SECONDS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# Password fields are masked in the UI instead of shown as plain text.
PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _valid_ip(value: str) -> bool:
    """The lock is addressed by IP and the value is placed into a URL."""
    try:
        ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    return True


class TapoDl100ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Tapo DL100."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "TapoDl100OptionsFlow":
        """Get the options flow for this handler."""
        return TapoDl100OptionsFlow(config_entry)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and not _valid_ip(user_input[CONF_IP]):
            errors[CONF_IP] = "invalid_ip"
        elif user_input is not None:
            user_input = {**user_input, CONF_IP: user_input[CONF_IP].strip()}
            try:
                session = async_get_clientsession(self.hass)
                control_key_ssl = await self.hass.async_add_executor_job(
                    build_control_key_ssl_context
                )
                api = DlklapApi(
                    ip=user_input[CONF_IP],
                    cloud_username=user_input[CONF_CLOUD_USERNAME],
                    cloud_password=user_input[CONF_CLOUD_PASSWORD],
                    lock_name=user_input[CONF_NAME],
                    websession=session,
                    logger=_LOGGER,
                    control_key_ssl=control_key_ssl,
                )
                await api.get_device_info()
            except DlklapAuthError:
                errors["base"] = "invalid_auth"
            except DlklapError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                unique_id = f"tapo_dl100::{api.device_id}" if api.device_id else f"tapo_dl100::{user_input[CONF_NAME]}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={
                        **user_input,
                        "device_id": api.device_id,
                        "terminal_uuid": api.terminal_uuid,
                    },
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): str,
                vol.Required(CONF_IP): str,
                vol.Required(CONF_CLOUD_USERNAME): str,
                vol.Required(CONF_CLOUD_PASSWORD): PASSWORD_SELECTOR,
                vol.Optional(CONF_POLL_SECONDS, default=DEFAULT_POLL_SECONDS): vol.All(
                    vol.Coerce(int), vol.Range(min=5, max=3600)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)


    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Start re-authentication when TP-Link rejects the stored credentials."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the TP-Link account credentials again."""
        entry = self._reauth_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                session = async_get_clientsession(self.hass)
                control_key_ssl = await self.hass.async_add_executor_job(
                    build_control_key_ssl_context
                )
                api = DlklapApi(
                    ip=entry.data[CONF_IP],
                    cloud_username=user_input[CONF_CLOUD_USERNAME],
                    cloud_password=user_input[CONF_CLOUD_PASSWORD],
                    lock_name=entry.data[CONF_NAME],
                    websession=session,
                    logger=_LOGGER,
                    control_key_ssl=control_key_ssl,
                )
                await api.get_device_info()
            except DlklapAuthError:
                errors["base"] = "invalid_auth"
            except DlklapError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                new_data = {
                    **entry.data,
                    CONF_CLOUD_USERNAME: user_input[CONF_CLOUD_USERNAME],
                    CONF_CLOUD_PASSWORD: user_input[CONF_CLOUD_PASSWORD],
                }
                if user_input[CONF_CLOUD_USERNAME] != entry.data.get(CONF_CLOUD_USERNAME):
                    # Another account: the cached device id and terminal id
                    # belong to the old one.
                    new_data.pop("terminal_uuid", None)
                    new_data.pop("device_id", None)
                return self.async_update_reload_and_abort(
                    entry, data=new_data, reason="reauth_successful"
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CLOUD_USERNAME,
                    default=entry.data.get(CONF_CLOUD_USERNAME, ""),
                ): str,
                vol.Required(CONF_CLOUD_PASSWORD): PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": entry.data[CONF_NAME]},
        )


class TapoDl100OptionsFlow(config_entries.OptionsFlow):
    """Options flow to edit an existing Tapo DL100 entry."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    def _current_value(self, key: str, default: Any = "") -> Any:
        """Return current editable value from entry data."""
        return self._config_entry.data.get(key, default)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Manage the options form."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = {**user_input, CONF_IP: user_input[CONF_IP].strip()}
            if not user_input.get(CONF_CLOUD_PASSWORD):
                # Left blank: keep the saved password. It is never sent back
                # to the browser to pre-fill the form.
                user_input[CONF_CLOUD_PASSWORD] = self._current_value(CONF_CLOUD_PASSWORD)
        if user_input is not None and not _valid_ip(user_input[CONF_IP]):
            errors[CONF_IP] = "invalid_ip"
        elif user_input is not None:
            try:
                session = async_get_clientsession(self.hass)
                control_key_ssl = await self.hass.async_add_executor_job(
                    build_control_key_ssl_context
                )
                api = DlklapApi(
                    ip=user_input[CONF_IP],
                    cloud_username=user_input[CONF_CLOUD_USERNAME],
                    cloud_password=user_input[CONF_CLOUD_PASSWORD],
                    lock_name=user_input[CONF_NAME],
                    websession=session,
                    logger=_LOGGER,
                    terminal_uuid=self._config_entry.data.get("terminal_uuid"),
                    device_id=self._config_entry.data.get("device_id"),
                    control_key_ssl=control_key_ssl,
                )
                await api.get_device_info()
            except DlklapAuthError:
                errors["base"] = "invalid_auth"
            except DlklapError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"
            else:
                old = self._config_entry.data
                changed = any(
                    old.get(key)
                    != user_input[key]
                    for key in (
                        CONF_NAME,
                        CONF_IP,
                        CONF_CLOUD_USERNAME,
                        CONF_CLOUD_PASSWORD,
                    )
                )
                new_data = {
                    **old,
                    CONF_NAME: user_input[CONF_NAME],
                    CONF_IP: user_input[CONF_IP],
                    CONF_CLOUD_USERNAME: user_input[CONF_CLOUD_USERNAME],
                    CONF_CLOUD_PASSWORD: user_input[CONF_CLOUD_PASSWORD],
                }
                if changed:
                    new_data.pop("terminal_uuid", None)
                    new_data.pop("device_id", None)
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    title=user_input[CONF_NAME],
                    data=new_data,
                )
                return self.async_create_entry(
                    title="",
                    data={CONF_POLL_SECONDS: user_input[CONF_POLL_SECONDS]},
                )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_NAME, default=self._current_value(CONF_NAME)
                ): str,
                vol.Required(
                    CONF_IP, default=self._current_value(CONF_IP)
                ): str,
                vol.Required(
                    CONF_CLOUD_USERNAME,
                    default=self._current_value(CONF_CLOUD_USERNAME),
                ): str,
                vol.Optional(CONF_CLOUD_PASSWORD): PASSWORD_SELECTOR,
                vol.Optional(
                    CONF_POLL_SECONDS,
                    default=self._config_entry.options.get(
                        CONF_POLL_SECONDS,
                        self._config_entry.data.get(CONF_POLL_SECONDS, DEFAULT_POLL_SECONDS),
                    ),
                ): vol.All(vol.Coerce(int), vol.Range(min=5, max=3600)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
