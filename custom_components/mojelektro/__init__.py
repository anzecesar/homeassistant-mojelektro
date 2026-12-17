"""The Moj Elektro integration."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_DECIMAL,
    CONF_METER_ID,
    CONF_TOKEN,
    DOMAIN,
    STATISTICS_UPDATE_HOURS,
)
from .coordinator import MojElektroCoordinator
from .energy_statistics import async_clear_costs, async_import_statistics
from .moj_elektro_api import MojElektroApi, MojElektroApiError, MojElektroAuthError
from .price_source import async_cost_settings

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = ["sensor"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the integration."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Moj Elektro from a config entry."""
    meter_id = entry.data[CONF_METER_ID]
    api = MojElektroApi(
        entry.data[CONF_TOKEN],
        meter_id,
        entry.data.get(CONF_DECIMAL),
        async_get_clientsession(hass),
    )

    coordinator = MojElektroCoordinator(hass, entry, api)
    coordinator.cost_options = dict(entry.options)
    # Raises ConfigEntryNotReady (retried) or ConfigEntryAuthFailed (reauth)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    lock = asyncio.Lock()

    async def _async_import(_now=None) -> None:
        if lock.locked():
            return
        async with lock:
            # Built each time: the price list is refreshed once a day
            costs = await async_cost_settings(hass, entry.options)
            coordinator.costs = costs
            try:
                imported_until = await async_import_statistics(
                    hass, api, meter_id, costs
                )
            except MojElektroAuthError as err:
                coordinator.statistics_failed(err)
                entry.async_start_reauth(hass)
            except MojElektroApiError as err:
                coordinator.statistics_failed(err)
                _LOGGER.warning("Statistics import failed, will retry: %s", err)
            else:
                coordinator.statistics_imported(imported_until)

    entry.async_on_unload(
        async_track_time_interval(
            hass, _async_import, timedelta(hours=STATISTICS_UPDATE_HOURS)
        )
    )
    entry.async_create_background_task(
        hass, _async_import(), f"{DOMAIN} statistics import"
    )
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Recalculate costs from scratch when the price plan changed."""
    coordinator: MojElektroCoordinator = entry.runtime_data
    if dict(entry.options) == coordinator.cost_options:
        return
    await async_clear_costs(hass, entry.data[CONF_METER_ID])
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
