"""Tests for importing 15-minute readings into long-term statistics."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.mojelektro.const import (
    READING_TYPE_15MIN_IMPORT,
    STATISTICS_BACKFILL_DAYS,
)
from custom_components.mojelektro.energy_statistics import statistic_id

from .conftest import METER_ID, TODAY, FakeMojElektro, local_midnight_utc

CONSUMPTION = statistic_id(METER_ID, "consumption")
RETURN = statistic_id(METER_ID, "return")
HOUR = timedelta(hours=1)


async def get_rows(hass: HomeAssistant, stat_id: str) -> list[dict]:
    await async_wait_recording_done(hass)
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2020, 1, 1, tzinfo=UTC),
        None,
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return result.get(stat_id, [])


def start(row: dict) -> datetime:
    return datetime.fromtimestamp(row["start"], UTC)


async def advance(hass: HomeAssistant, freezer, fake_api: FakeMojElektro, days: int):
    """Move time and the data Moj Elektro has forward by whole days."""
    fake_api.available_until += timedelta(days=days)
    freezer.tick(timedelta(days=days))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_backfill(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    rows = await get_rows(hass, CONSUMPTION)
    first = local_midnight_utc(TODAY - timedelta(days=STATISTICS_BACKFILL_DAYS))
    last = local_midnight_utc(TODAY) - HOUR

    # Every hour from the first backfilled day to the end of yesterday,
    # including the 25-hour day when clocks went back on Oct 25
    assert start(rows[0]) == first
    assert start(rows[-1]) == last
    assert len(rows) == (last - first) / HOUR + 1
    assert all(row["state"] == pytest.approx(1.0) for row in rows)
    assert rows[-1]["sum"] == pytest.approx(len(rows) * 1.0)

    returned = await get_rows(hass, RETURN)
    assert len(returned) == len(rows)
    assert returned[-1]["sum"] == pytest.approx(len(rows) * 0.4)


async def test_metadata(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    await async_wait_recording_done(hass)
    ids = await get_instance(hass).async_add_executor_job(list_statistic_ids, hass)
    by_id = {item["statistic_id"]: item for item in ids}
    assert by_id[CONSUMPTION]["name"] == f"Moj Elektro {METER_ID} consumption"
    assert by_id[CONSUMPTION]["statistics_unit_of_measurement"] == "kWh"
    assert by_id[CONSUMPTION]["has_sum"] is True
    assert by_id[RETURN]["name"] == f"Moj Elektro {METER_ID} return to grid"


async def test_new_days_continue_the_sum(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    setup_integration: MockConfigEntry,
    freezer,
) -> None:
    before = await get_rows(hass, CONSUMPTION)
    count = len(fake_api.requests)

    await advance(hass, freezer, fake_api, 1)
    after = await get_rows(hass, CONSUMPTION)

    assert len(after) == len(before) + 24
    assert start(after[-1]) == local_midnight_utc(TODAY + timedelta(days=1)) - HOUR
    assert after[-1]["sum"] == pytest.approx(before[-1]["sum"] + 24)
    # Resuming fetches only from the last stored day, in a single request.
    # (The sensors' own 15-minute request starts yesterday, now Dec 17.)
    statistics_requests = [
        url
        for url in fake_api.requests[count:]
        if f"ReadingType={READING_TYPE_15MIN_IMPORT}" in url.query.getall("option", [])
        and url.query["startTime"] < str(TODAY)
    ]
    assert [url.query["startTime"] for url in statistics_requests] == ["2026-12-16"]


async def test_nothing_new_adds_nothing(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    setup_integration: MockConfigEntry,
    freezer,
) -> None:
    before = await get_rows(hass, CONSUMPTION)
    freezer.tick(HOUR)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await get_rows(hass, CONSUMPTION) == before


async def test_missed_days_are_filled_in(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    setup_integration: MockConfigEntry,
    freezer,
) -> None:
    before = await get_rows(hass, CONSUMPTION)

    # Two weeks with a rejected token: nothing can be imported
    fake_api.status = 401
    await advance(hass, freezer, fake_api, 14)
    assert len(await get_rows(hass, CONSUMPTION)) == len(before)

    # New token: every missed hour is added, in the right place
    fake_api.status = 200
    freezer.tick(HOUR)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    after = await get_rows(hass, CONSUMPTION)
    assert len(after) == len(before) + 14 * 24
    assert after[-1]["sum"] == pytest.approx(before[-1]["sum"] + 14 * 24)


async def test_recent_gap_waits_then_old_gap_is_skipped(
    recorder_mock,
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    config_entry: MockConfigEntry,
    freezer,
) -> None:
    gap = TODAY - timedelta(days=2)
    fake_api.missing_days.add(gap)
    freezer.move_to(datetime(2026, 12, 17, 12, tzinfo=UTC))
    await hass.config.async_set_time_zone("Europe/Ljubljana")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # The day before the gap is the last one imported, waiting for the gap
    rows = await get_rows(hass, CONSUMPTION)
    assert start(rows[-1]) == local_midnight_utc(gap) - HOUR

    # Moj Elektro never delivers it: after 3 days it is skipped
    await advance(hass, freezer, fake_api, 2)
    rows = await get_rows(hass, CONSUMPTION)
    assert start(rows[-1]) == local_midnight_utc(TODAY + timedelta(days=2)) - HOUR
    starts = {start(row) for row in rows}
    assert local_midnight_utc(gap) not in starts
    assert local_midnight_utc(gap + timedelta(days=1)) in starts
    assert rows[-1]["sum"] == pytest.approx(len(rows) * 1.0)
