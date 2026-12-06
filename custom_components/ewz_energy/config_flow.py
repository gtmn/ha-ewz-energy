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
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .api import EwzApiError, EwzAuthError, EwzConnectionError, EwzPortalRefused, make_client
from .const import (
    BASE_URL,
    CONF_PRICE,
    CONF_REFRESH_HOUR,
    CONF_SOURCE,
    DEFAULT_PRICE,
    DEFAULT_REFRESH_HOUR,
    DEFAULT_SOURCE,
    DOMAIN,
    MEIN_EWZ_URL,
    SOURCE_ENERGIE,
    SOURCE_MEIN_EWZ,
)

_LOGGER = logging.getLogger(__name__)


async def _validate(hass, email: str, password: str, source: str = DEFAULT_SOURCE) -> str | None:
    """Return an error key, or None when the login works and a measuring line exists."""
    client = make_client(
        async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(unsafe=True)), email, password, source,
        MEIN_EWZ_URL if source == SOURCE_MEIN_EWZ else BASE_URL,
    )
    try:
        lines = await client.get_lines()
    except EwzPortalRefused:
        return "portal_refused"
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

    def __init__(self) -> None:
        self._login: dict[str, str] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(email.lower())
            self._abort_if_unique_id_configured()
            source = user_input.get(CONF_SOURCE, DEFAULT_SOURCE)
            error = await _validate(self.hass, email, user_input[CONF_PASSWORD], source)
            if error == "portal_refused" and source == SOURCE_ENERGIE:
                # energie.ewz.ch sends accounts added to a contract to its error page; «Mein ewz» serves
                # them. Try it once, and tell the user before creating the entry if it works.
                if await _validate(self.hass, email, user_input[CONF_PASSWORD], SOURCE_MEIN_EWZ) is None:
                    self._login = {CONF_EMAIL: email, CONF_PASSWORD: user_input[CONF_PASSWORD], CONF_SOURCE: SOURCE_MEIN_EWZ}
                    return await self.async_step_portal_switched()
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=email, data={CONF_EMAIL: email, CONF_PASSWORD: user_input[CONF_PASSWORD], CONF_SOURCE: source}
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=(user_input or {}).get(CONF_EMAIL, "")): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Required(CONF_SOURCE, default=(user_input or {}).get(CONF_SOURCE, DEFAULT_SOURCE)): SelectSelector(
                        SelectSelectorConfig(
                            options=[SOURCE_ENERGIE, SOURCE_MEIN_EWZ], mode=SelectSelectorMode.LIST, translation_key="source"
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_portal_switched(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Say that setup uses «Mein ewz» because energie.ewz.ch refused the account."""
        if user_input is not None:
            return self.async_create_entry(title=self._login[CONF_EMAIL], data=self._login)
        return self.async_show_form(step_id="portal_switched", data_schema=vol.Schema({}))

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            if error := await _validate(
                self.hass, entry.data[CONF_EMAIL], user_input[CONF_PASSWORD], entry.data.get(CONF_SOURCE, DEFAULT_SOURCE)
            ):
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


class EwzOptionsFlow(OptionsFlow):
    """Options: at which hour (local time) to ask the portal once a day."""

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
                }
            ),
        )
