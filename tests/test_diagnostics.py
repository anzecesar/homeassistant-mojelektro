"""Tests for the diagnostic sensors and the diagnostics download."""

from datetime import UTC, timedelta
import json

from homeassistant.const import STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from .conftest import METER_ID, NOW, TODAY, TOKEN, FakeMojElektro, local_midnight_utc

DIAGNOSTIC_SENSORS = (
    "last_update",
    "data_status",
    "newest_reading",
    "last_statistics_import",
    "statistics_imported_until",
    "last_error",
)


def state(hass: HomeAssistant, key: str):
    return hass.states.get(f"sensor.moj_elektro_{key}")


async def test_diagnostic_sensors(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    midnight = local_midnight_utc(TODAY).isoformat()
    assert state(hass, "last_update").state == NOW.isoformat()
    assert state(hass, "data_status").state == "validated"
    assert state(hass, "data_status").attributes["validated_on"] == str(TODAY)
    # Moj Elektro's data runs to the end of yesterday
    assert state(hass, "newest_reading").state == midnight
    assert state(hass, "last_statistics_import").state == NOW.isoformat()
    assert state(hass, "statistics_imported_until").state == midnight
    assert (
        state(hass, "statistics_imported_until").attributes["return_to_grid"]
        == local_midnight_utc(TODAY)
    )
    assert state(hass, "last_error").state == "none"
    assert state(hass, "last_error").attributes["requests"] > 0

    registry = er.async_get(hass)
    for key in DIAGNOSTIC_SENSORS:
        entry = registry.async_get(f"sensor.moj_elektro_{key}")
        assert entry.entity_category is EntityCategory.DIAGNOSTIC
        assert entry.unique_id == f"{METER_ID}-diagnostic.{key}"


async def test_diagnostic_sensors_during_an_outage(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    setup_integration: MockConfigEntry,
    freezer,
) -> None:
    fake_api.status = 500
    freezer.tick(timedelta(days=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    # The readings are unavailable, the diagnostics say why
    assert state(hass, "monthly_input").state == STATE_UNAVAILABLE
    assert state(hass, "last_error").state == "Moj Elektro returned HTTP 500"
    assert state(hass, "last_error").attributes["statistics_error"] == (
        "Moj Elektro returned HTTP 500"
    )
    # Yesterday's validation no longer counts, and the last good update shows
    assert state(hass, "data_status").state == "waiting_for_data"
    assert state(hass, "last_update").state == NOW.isoformat()

    # Back up: the error is kept, with its time, until the next one
    fake_api.status = 200
    fake_api.available_until += timedelta(days=1)
    freezer.tick(timedelta(hours=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, "data_status").state == "validated"
    assert state(hass, "statistics_imported_until").state == (
        local_midnight_utc(TODAY + timedelta(days=1)).isoformat()
    )
    assert state(hass, "last_error").attributes["statistics_error"] is None


async def test_diagnostics(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    hass_client,
) -> None:
    # hass_client after setup_integration: its access token must be issued
    # after the clock was moved, or it has already expired
    diagnostics = await get_diagnostics_for_config_entry(
        hass, hass_client, setup_integration
    )

    text = json.dumps(diagnostics)
    for secret in (TOKEN, METER_ID, slugify(METER_ID)):
        assert secret not in text
    assert diagnostics["entry"] == {"token": "**REDACTED**", "meter_id": "**REDACTED**"}

    assert diagnostics["sensors"]["last_update_success"] is True
    assert diagnostics["sensors"]["values"]["monthly_input"] == "367.142"
    api = diagnostics["api"]
    assert api["data_validated"] is True
    assert api["last_error"] is None
    assert api["15min"]["32.0.2.4.1.2.12.0.0.0.0.0.0.0.0.3.72.0"]["readings"] == 96

    consumption = diagnostics["statistics"]["series"]["consumption"]
    assert consumption["statistic_id"] == "mojelektro:**REDACTED**_energy_consumption"
    newest_hour = local_midnight_utc(TODAY) - timedelta(hours=1)
    assert consumption["newest_hour"] == newest_hour.astimezone(UTC).isoformat()
    assert consumption["sum_kwh"] > 0
    assert consumption["imported_until"] == local_midnight_utc(TODAY).isoformat()
