"""Data update coordinator for Moj Elektro."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SENSOR_UPDATE_MINUTES
from .moj_elektro_api import MojElektroApi, MojElektroApiError, MojElektroAuthError
from .prices import CostSettings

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
        # Status, shown by the diagnostic sensors and diagnostics
        self.last_update_at: datetime | None = None
        self.last_statistics_import: datetime | None = None
        self.statistics_imported_until: dict[str, datetime | None] = {}
        self.statistics_error: str | None = None
        # Cost tracking: the options it was set up with, and the prices
        self.cost_options: dict[str, Any] = {}
        self.costs: CostSettings | None = None

    def statistics_imported(
        self, imported_until: dict[str, datetime | None]
    ) -> None:
        """Record a finished statistics import."""
        self.last_statistics_import = dt_util.utcnow()
        self.statistics_imported_until = imported_until
        self.statistics_error = None
        self.async_update_listeners()

    def statistics_failed(self, err: Exception) -> None:
        """Record a failed statistics import."""
        self.statistics_error = str(err)
        self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await self.api.getData()
            self.last_update_at = dt_util.utcnow()
            return data
        except MojElektroAuthError as err:
            # Starts the re-authentication flow in the UI
            raise ConfigEntryAuthFailed(str(err)) from err
        except MojElektroApiError as err:
            raise UpdateFailed(str(err)) from err
