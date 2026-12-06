"""The ewz Energy integration: smart-meter data of ewz (Zürich) from the Netz-Privat portal."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from pathlib import Path
from typing import Any

import aiohttp

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import make_client
from .const import (
    BASE_URL,
    CONF_SOURCE,
    DEFAULT_SOURCE,
    DOMAIN,
    MEIN_EWZ_URL,
    SERVICE_BACKFILL,
    SERVICE_IMPORT_CSV,
    SOURCE_MEIN_EWZ,
)
from .coordinator import EwzCoordinator
from .series import parse_portal_csv

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

IMPORT_SCHEMA = vol.Schema(
    {
        vol.Exclusive("path", "source"): cv.string,
        vol.Exclusive("content", "source"): cv.string,
        vol.Optional("line"): cv.string,
    }
)
BACKFILL_SCHEMA = vol.Schema({vol.Optional("days", default=30): vol.All(vol.Coerce(int), vol.Range(min=1, max=4000))})


def _coordinator(hass: HomeAssistant) -> EwzCoordinator:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("ewz Energy is not set up")
    return entries[0].runtime_data


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain services (they work on the first loaded entry)."""

    async def import_csv(call: ServiceCall) -> dict:
        coordinator = _coordinator(hass)
        if "content" in call.data:
            text = call.data["content"]
        elif "path" in call.data:
            path = call.data["path"]
            if not hass.config.is_allowed_path(path):
                raise ServiceValidationError(
                    f"{path} is not in an allowed folder; put the file under the Home Assistant config folder"
                )
            text = await hass.async_add_executor_job(lambda: Path(path).read_text(encoding="utf-8-sig"))
        else:
            raise ServiceValidationError("give either 'path' or 'content'")
        name, rows = parse_portal_csv(text)
        if not coordinator.lines:
            await coordinator.async_refresh()
        state = coordinator.line_for_name(call.data.get("line") or name)
        if state is None:
            raise ServiceValidationError(
                f"cannot tell which line the CSV belongs to (header says {name!r}); pass 'line'"
            )
        changed = await coordinator.async_import_rows(state.line.line_id, rows)
        return {"rows_in_file": len(rows), "values_added_or_changed": changed, "line": state.line.name}

    async def backfill(call: ServiceCall) -> dict:
        coordinator = _coordinator(hass)
        result = await coordinator.async_backfill(call.data["days"])
        return {"values_added": sum(result.values())}

    hass.services.async_register(
        DOMAIN, SERVICE_IMPORT_CSV, import_csv, schema=IMPORT_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN, SERVICE_BACKFILL, backfill, schema=BACKFILL_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    return True


# Option keys of a pre-release build (local only, not for upstream): a night price with a configurable
# window, and credit values named day/night. They become the high/low tariff of this version.
_LEGACY_WINDOW = ("day_weekdays", "day_start", "day_end")
_LEGACY_RENAMES = {"credit_price_day": "credit_price_high", "credit_price_night": "credit_price_low"}


def _migrate_legacy_tariff(tariff: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in tariff.items() if k not in _LEGACY_WINDOW and k != "price_night"}
    if tariff.get("price_night") is not None:
        out["time_of_use"] = True
        out["price_low"] = tariff["price_night"]
    for old, new in _LEGACY_RENAMES.items():
        if old in out:
            out[new] = out.pop(old)
    return out


def migrate_legacy_options(options: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the options in this version's layout, or None when nothing needs changing."""
    legacy = ("price_night", *_LEGACY_WINDOW, *_LEGACY_RENAMES)
    periods = options.get("periods") or []
    if not any(k in options for k in legacy) and not any(k in p for p in periods for k in legacy):
        return None
    new = _migrate_legacy_tariff(options)
    if periods:
        new["periods"] = [_migrate_legacy_tariff(p) for p in periods]
    return new


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up from a config entry."""
    if (migrated := migrate_legacy_options(entry.options)) is not None:
        _LOGGER.info("ewz Energy: options moved to the high/low tariff layout")
        hass.config_entries.async_update_entry(entry, options=migrated)
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(unsafe=True))
    source = entry.data.get(CONF_SOURCE, DEFAULT_SOURCE)
    client = make_client(
        session, entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD], source,
        MEIN_EWZ_URL if source == SOURCE_MEIN_EWZ else BASE_URL,
    )
    coordinator = EwzCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def _options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

