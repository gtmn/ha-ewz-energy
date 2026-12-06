"""Config flow for ewz Energy."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import DateSelector

from .api import EwzApiError, EwzAuthError, EwzClient, EwzConnectionError
from .const import (
    BASE_URL,
    CONF_PRICE,
    CONF_REFRESH_HOUR,
    CONF_START_DATE,
    DEFAULT_PRICE,
    DEFAULT_REFRESH_HOUR,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


async def _validate(hass, email: str, password: str) -> str | None:
    """Return an error key, or None when the login works and a measuring line exists."""
    client = EwzClient(
        async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(unsafe=True)), email, password, BASE_URL
    )
    try:
        lines = await client.get_lines()
    except EwzAuthError:
        return "invalid_auth"
    except EwzConnectionError:
        return "cannot_connect"
    except EwzApiError:
        return "unknown"
    return None if lines else "no_lines"


class EwzConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(email.lower())
            self._abort_if_unique_id_configured()
            if error := await _validate(self.hass, email, user_input[CONF_PASSWORD]):
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=email, data={CONF_EMAIL: email, CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=(user_input or {}).get(CONF_EMAIL, "")): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            if error := await _validate(self.hass, entry.data[CONF_EMAIL], user_input[CONF_PASSWORD]):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"email": entry.data[CONF_EMAIL]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EwzOptionsFlow()


def _optional(key: str, current: Mapping[str, Any]) -> vol.Optional:
    """An optional field that shows the current value but can be cleared."""
    value = current.get(key)
    return vol.Optional(key, description={"suggested_value": value} if value is not None else None)


class EwzOptionsFlow(OptionsFlow):
    """Options: at which hour (local time) to ask the portal once a day, the price, the first day to keep."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_REFRESH_HOUR, DEFAULT_REFRESH_HOUR)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REFRESH_HOUR, default=current): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=23)
                    ),
                    vol.Required(CONF_PRICE, default=self.config_entry.options.get(CONF_PRICE, DEFAULT_PRICE)): vol.All(
                        vol.Coerce(float), vol.Range(min=0, max=5)
                    ),
                    _optional(CONF_START_DATE, self.config_entry.options): DateSelector(),
                }
            ),
        )
