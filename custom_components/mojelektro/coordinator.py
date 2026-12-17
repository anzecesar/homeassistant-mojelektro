"""Data update coordinator for Moj Elektro."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, SENSOR_UPDATE_MINUTES
from .moj_elektro_api import MojElektroApi, MojElektroApiError, MojElektroAuthError

_LOGGER = logging.getLogger(__name__)


class MojElektroCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch sensor values from Moj Elektro."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, api: MojElektroApi
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=SENSOR_UPDATE_MINUTES),
        )
        self.api = api

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.api.getData()
        except MojElektroAuthError as err:
            # Starts the re-authentication flow in the UI
            raise ConfigEntryAuthFailed(str(err)) from err
        except MojElektroApiError as err:
            raise UpdateFailed(str(err)) from err
