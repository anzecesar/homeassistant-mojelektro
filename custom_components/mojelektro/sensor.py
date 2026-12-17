"""Moj Elektro sensors."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.loader import async_get_integration
from homeassistant.util import slugify

from .const import CONF_METER_ID, DOMAIN
from .coordinator import MojElektroCoordinator

# Created even when a download is incomplete, so they never go missing
ENERGY_SENSORS = (
    "15min_input",
    "15min_output",
    *(
        f"{period}_{direction}{tariff}"
        for period in ("daily", "monthly")
        for direction in ("input", "output")
        for tariff in ("", "_peak", "_offpeak")
    ),
    *(f"daily_input_blok_{i}" for i in range(1, 6)),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Moj Elektro sensors from a config entry."""
    coordinator: MojElektroCoordinator = entry.runtime_data
    meter_id = entry.data[CONF_METER_ID]
    version = (await async_get_integration(hass, DOMAIN)).version

    measurements = list(ENERGY_SENSORS)
    # Contracted power blocks exist only for meters that report them
    measurements += sorted(
        key for key in coordinator.data if key.startswith("casovni_blok")
    )

    async_add_entities(
        MojElektroSensor(coordinator, measurement, meter_id, str(version))
        for measurement in measurements
    )


class MojElektroSensor(CoordinatorEntity[MojElektroCoordinator], SensorEntity):
    """Representation of a Sensor from MojElektro."""

    def __init__(
        self,
        coordinator: MojElektroCoordinator,
        measurement_name: str,
        meter_id: str,
        version: str,
    ) -> None:
        super().__init__(coordinator)
        self.measurement_name = measurement_name

        # Same unique ID as earlier versions, so entities and history carry over
        self._attr_unique_id = (
            f"{meter_id}-sensor.{slugify(f'{DOMAIN}_{measurement_name}')}"
        )
        self._attr_name = f"Moj Elektro {measurement_name.replace('_', ' ')}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, meter_id)},
            name="Moj Elektro",
            manufacturer="Moj Elektro",
            model=meter_id,
            sw_version=version,
            entry_type=DeviceEntryType.SERVICE,
        )

        if measurement_name.startswith("casovni_blok"):
            self._attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_icon = "mdi:flash"
        else:
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            self._attr_icon = "mdi:transmission-tower"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        value = (self.coordinator.data or {}).get(self.measurement_name)
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None
