"""Tests for setting up the integration, its sensors and error handling."""

from datetime import timedelta

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.mojelektro.const import DOMAIN, READING_TYPE_DAILY_IMPORT

from .conftest import METER_ID, NOW, TODAY, FakeMojElektro
from .test_api import EXPORT, MONTHLY_INPUT, kwh


async def test_setup_creates_sensors(
    hass: HomeAssistant, fake_api: FakeMojElektro, setup_integration: MockConfigEntry
) -> None:
    assert setup_integration.state is ConfigEntryState.LOADED

    state = hass.states.get("sensor.moj_elektro_monthly_input")
    assert state.state == MONTHLY_INPUT
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["state_class"] == "total_increasing"
    daily_output = fake_api.register_value(EXPORT, TODAY) - fake_api.register_value(
        EXPORT, TODAY - timedelta(days=1)
    )
    assert hass.states.get("sensor.moj_elektro_daily_output").state == kwh(
        daily_output
    )
    assert hass.states.get("sensor.moj_elektro_casovni_blok_1").state == "0.0"
    assert hass.states.get("sensor.moj_elektro_casovni_blok_1").attributes[
        "unit_of_measurement"
    ] == "kW"
    # 19 energy sensors, 5 contracted power blocks and 6 diagnostic sensors
    assert len(hass.states.async_all("sensor")) == 30


async def test_unique_ids_match_earlier_versions(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{METER_ID}-sensor.mojelektro_monthly_input"
    )
    assert entity_id == "sensor.moj_elektro_monthly_input"
    assert registry.async_get_entity_id(
        "sensor", DOMAIN, f"{METER_ID}-sensor.mojelektro_15min_input"
    )


async def test_setup_with_rejected_token_starts_reauth(
    hass: HomeAssistant, fake_api: FakeMojElektro, config_entry: MockConfigEntry, freezer
) -> None:
    freezer.move_to(NOW)
    fake_api.status = 401
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert list(config_entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_setup_while_api_down_is_retried(
    hass: HomeAssistant, fake_api: FakeMojElektro, config_entry: MockConfigEntry, freezer
) -> None:
    freezer.move_to(NOW)
    fake_api.status = 503
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_RETRY

    fake_api.status = 200
    freezer.tick(timedelta(minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.moj_elektro_monthly_input").state == MONTHLY_INPUT


async def test_token_expiring_later(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    setup_integration: MockConfigEntry,
    freezer,
) -> None:
    # Next day: the cache is stale, so the sensors ask the API again
    fake_api.status = 401
    freezer.tick(timedelta(days=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get("sensor.moj_elektro_monthly_input").state == STATE_UNAVAILABLE
    assert list(setup_integration.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_outage_marks_sensors_unavailable_then_recovers(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    setup_integration: MockConfigEntry,
    freezer,
) -> None:
    fake_api.status = 500
    freezer.tick(timedelta(days=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.moj_elektro_monthly_input").state == STATE_UNAVAILABLE
    assert not list(setup_integration.async_get_active_flows(hass, {SOURCE_REAUTH}))

    fake_api.status = 200
    fake_api.available_until += timedelta(days=1)
    freezer.tick(timedelta(minutes=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    # The Dec 18 register now counts one more day
    monthly = fake_api.register_value(
        READING_TYPE_DAILY_IMPORT, TODAY + timedelta(days=1)
    ) - fake_api.register_value(READING_TYPE_DAILY_IMPORT, TODAY.replace(day=1))
    assert hass.states.get("sensor.moj_elektro_monthly_input").state == kwh(monthly)


async def test_unload(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert setup_integration.state is ConfigEntryState.NOT_LOADED
