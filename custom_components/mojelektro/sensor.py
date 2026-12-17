"""Moj Elektro sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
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

    entities: list[SensorEntity] = [
        MojElektroSensor(coordinator, measurement, meter_id, str(version))
        for measurement in measurements
    ]
    entities += [
        MojElektroDiagnosticSensor(coordinator, description, meter_id, str(version))
        for description in DIAGNOSTIC_SENSORS
    ]
    async_add_entities(entities)


def _device_info(meter_id: str, version: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, meter_id)},
        name="Moj Elektro",
        manufacturer="Moj Elektro",
        model=meter_id,
        sw_version=version,
        entry_type=DeviceEntryType.SERVICE,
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
        self._attr_device_info = _device_info(meter_id, version)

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


DATA_VALIDATED = "validated"
DATA_WAITING = "waiting_for_data"


def _data_status(coordinator: MojElektroCoordinator) -> str | None:
    api = coordinator.api
    if api.cache is None:
        return None
    return DATA_VALIDATED if api.data_validated else DATA_WAITING


def _last_error(coordinator: MojElektroCoordinator) -> str:
    """The latest request error (kept after recovering, see its time)."""
    error = coordinator.api.last_error or coordinator.statistics_error
    return error[:255] if error else "none"


@dataclass(frozen=True, kw_only=True)
class MojElektroDiagnosticDescription(SensorEntityDescription):
    """A diagnostic sensor, with how to read its value."""

    value_fn: Callable[[MojElektroCoordinator], Any]
    attributes_fn: Callable[[MojElektroCoordinator], dict[str, Any]] | None = None


DIAGNOSTIC_SENSORS = (
    MojElektroDiagnosticDescription(
        key="last_update",
        name="Moj Elektro last update",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda c: c.last_update_at,
    ),
    MojElektroDiagnosticDescription(
        key="data_status",
        name="Moj Elektro data status",
        device_class=SensorDeviceClass.ENUM,
        options=[DATA_VALIDATED, DATA_WAITING],
        icon="mdi:check-decagram-outline",
        value_fn=_data_status,
        attributes_fn=lambda c: {
            "validated_on": c.api.cache_date and c.api.cache_date.isoformat()
        },
    ),
    MojElektroDiagnosticDescription(
        key="newest_reading",
        name="Moj Elektro newest reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda c: c.api.newest_reading,
    ),
    MojElektroDiagnosticDescription(
        key="last_statistics_import",
        name="Moj Elektro last statistics import",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda c: c.last_statistics_import,
    ),
    MojElektroDiagnosticDescription(
        key="statistics_imported_until",
        name="Moj Elektro statistics imported until",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda c: c.statistics_imported_until.get("consumption"),
        attributes_fn=lambda c: {
            "return_to_grid": c.statistics_imported_until.get("return"),
            "cost": c.statistics_imported_until.get("cost"),
        },
    ),
    MojElektroDiagnosticDescription(
        key="last_error",
        name="Moj Elektro last error",
        icon="mdi:alert-circle-outline",
        value_fn=_last_error,
        attributes_fn=lambda c: {
            "at": c.api.last_error_at,
            "statistics_error": c.statistics_error,
            "requests": c.api.request_count,
        },
    ),
)


class MojElektroDiagnosticSensor(
    CoordinatorEntity[MojElektroCoordinator], SensorEntity
):
    """Shows how the connection to Moj Elektro is doing."""

    entity_description: MojElektroDiagnosticDescription
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: MojElektroCoordinator,
        description: MojElektroDiagnosticDescription,
        meter_id: str,
        version: str,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{meter_id}-diagnostic.{description.key}"
        self._attr_device_info = _device_info(meter_id, version)

    @property
    def available(self) -> bool:
        """Stay available while Moj Elektro is down, to show what went wrong."""
        return True

    @property
    def native_value(self) -> datetime | str | None:
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.coordinator)
