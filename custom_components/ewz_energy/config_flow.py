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
from homeassistant.helpers.selector import DateSelector, SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .api import EwzApiError, EwzAuthError, EwzConnectionError, EwzPortalRefused, make_client
from .const import (
    BASE_URL,
    CONF_CREDIT_KWH_YEAR,
    CONF_CREDIT_PRICE_HIGH,
    CONF_CREDIT_PRICE_LOW,
    CONF_MONTHLY_FEE,
    CONF_PERIODS,
    CONF_PRICE,
    CONF_PRICE_LOW,
    CONF_SOURCE,
    DEFAULT_SOURCE,
    MEIN_EWZ_URL,
    SOURCE_ENERGIE,
    SOURCE_MEIN_EWZ,
    CONF_REFRESH_HOUR,
    CONF_START_DATE,
    CONF_TIME_OF_USE,
    CONF_VALID_FROM,
    DEFAULT_MONTHLY_FEE,
    DEFAULT_PRICE,
    DEFAULT_PRICE_LOW,
    DEFAULT_REFRESH_HOUR,
    DOMAIN,
    TARIFF_KEYS,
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


PRICE = vol.All(vol.Coerce(float), vol.Range(min=0, max=5))
FEE = vol.All(vol.Coerce(float), vol.Range(min=0, max=1000))


def _optional(key: str, current: Mapping[str, Any]) -> vol.Optional:
    """An optional field that shows the current value but can be cleared."""
    value = current.get(key)
    return vol.Optional(key, description={"suggested_value": value} if value is not None else None)


def _tariff_schema(current: Mapping[str, Any]) -> dict:
    """The fields of one tariff (one price period)."""
    return {
        vol.Required(CONF_PRICE, default=current.get(CONF_PRICE, DEFAULT_PRICE)): PRICE,
        vol.Required(CONF_TIME_OF_USE, default=current.get(CONF_TIME_OF_USE, False)): bool,
        vol.Required(CONF_PRICE_LOW, default=current.get(CONF_PRICE_LOW, DEFAULT_PRICE_LOW)): PRICE,
        vol.Required(CONF_MONTHLY_FEE, default=current.get(CONF_MONTHLY_FEE, DEFAULT_MONTHLY_FEE)): FEE,
        _optional(CONF_CREDIT_KWH_YEAR, current): vol.All(vol.Coerce(float), vol.Range(min=0, max=100000)),
        _optional(CONF_CREDIT_PRICE_HIGH, current): PRICE,
        _optional(CONF_CREDIT_PRICE_LOW, current): PRICE,
    }


def _tariff_errors(user_input: Mapping[str, Any]) -> dict[str, str]:
    if (user_input.get(CONF_CREDIT_KWH_YEAR) or 0) > 0 and user_input.get(CONF_CREDIT_PRICE_HIGH) is None:
        return {"base": "credit_price_missing"}
    return {}


class EwzOptionsFlow(OptionsFlow):
    """Options menu: general settings, and price periods (each valid from a date on)."""

    def __init__(self) -> None:
        self._edit_index: int | None = None

    # ---- helpers -------------------------------------------------------------------------------
    def _periods(self) -> list[dict[str, Any]]:
        """Return the price periods; entries from before periods keep one tariff in the options."""
        opts = self.config_entry.options
        if opts.get(CONF_PERIODS):
            return [dict(p) for p in opts[CONF_PERIODS]]
        return [{CONF_VALID_FROM: None, **{k: opts[k] for k in TARIFF_KEYS if k in opts}}]

    def _save(self, periods: list[dict[str, Any]] | None = None, general: dict[str, Any] | None = None) -> ConfigFlowResult:
        opts = {k: v for k, v in self.config_entry.options.items() if k not in TARIFF_KEYS}
        if general is not None:
            opts.pop(CONF_START_DATE, None)  # cleared unless given again
            opts.update(general)
        periods = self._periods() if periods is None else periods
        opts[CONF_PERIODS] = sorted(periods, key=lambda p: p.get(CONF_VALID_FROM) or "")
        return self.async_create_entry(data=opts)

    @staticmethod
    def _label(period: Mapping[str, Any]) -> str:
        frm = period.get(CONF_VALID_FROM) or "start"
        prices = f"{period.get(CONF_PRICE, DEFAULT_PRICE)}"
        if period.get(CONF_TIME_OF_USE):
            prices += f" / {period.get(CONF_PRICE_LOW, DEFAULT_PRICE_LOW)}"
        return f"{frm}: {prices} CHF/kWh, {period.get(CONF_MONTHLY_FEE, DEFAULT_MONTHLY_FEE)} CHF/month"

    def _period_selector(self) -> SelectSelector:
        return SelectSelector(
            SelectSelectorConfig(
                options=[{"value": str(i), "label": self._label(p)} for i, p in enumerate(self._periods())],
                mode=SelectSelectorMode.LIST,
            )
        )

    # ---- steps ---------------------------------------------------------------------------------
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = ["general", "add_period", "edit_period"]
        if len(self._periods()) > 1:
            menu.append("remove_period")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_general(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save(general=user_input)
        current = self.config_entry.options
        return self.async_show_form(
            step_id="general",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REFRESH_HOUR, default=current.get(CONF_REFRESH_HOUR, DEFAULT_REFRESH_HOUR)): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=23)
                    ),
                    _optional(CONF_START_DATE, current): DateSelector(),
                }
            ),
        )

    async def async_step_add_period(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A new price period from a date on; earlier hours keep their prices."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _tariff_errors(user_input)
            if not errors:
                periods = [p for p in self._periods() if p.get(CONF_VALID_FROM) != user_input[CONF_VALID_FROM]]
                return self._save(periods=[*periods, dict(user_input)])
        newest = sorted(self._periods(), key=lambda p: p.get(CONF_VALID_FROM) or "")[-1]
        current = user_input or {k: v for k, v in newest.items() if k != CONF_VALID_FROM}
        return self.async_show_form(
            step_id="add_period",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_VALID_FROM, default=(user_input or {}).get(CONF_VALID_FROM, vol.UNDEFINED)): DateSelector(),
                    **_tariff_schema(current),
                }
            ),
            errors=errors,
        )

    async def async_step_edit_period(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._edit_index = int(user_input["period"])
            return await self.async_step_edit_period_values()
        return self.async_show_form(
            step_id="edit_period", data_schema=vol.Schema({vol.Required("period"): self._period_selector()})
        )

    async def async_step_edit_period_values(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        periods = self._periods()
        assert self._edit_index is not None
        period = periods[self._edit_index]
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _tariff_errors(user_input)
            if not errors:
                periods[self._edit_index] = {CONF_VALID_FROM: period.get(CONF_VALID_FROM), **user_input}
                return self._save(periods=periods)
        return self.async_show_form(
            step_id="edit_period_values",
            data_schema=vol.Schema(_tariff_schema(user_input or period)),
            description_placeholders={"period": self._label(period)},
            errors=errors,
        )

    async def async_step_remove_period(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            periods = self._periods()
            del periods[int(user_input["period"])]
            return self._save(periods=periods)
        return self.async_show_form(
            step_id="remove_period", data_schema=vol.Schema({vol.Required("period"): self._period_selector()})
        )
