"""Tests for importing 15-minute readings into long-term statistics."""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.mojelektro.const import (
    READING_TYPE_15MIN_EXPORT,
    READING_TYPE_15MIN_IMPORT,
    STATISTICS_BACKFILL_DAYS,
)
from custom_components.mojelektro.energy_statistics import _async_fetch, statistic_id
from custom_components.mojelektro.moj_elektro_api import (
    MojElektroApi,
    MojElektroApiError,
)

from .conftest import (
    METER_ID,
    NOW,
    TODAY,
    TOKEN,
    FakeMojElektro,
    local_midnight_utc,
)

CONSUMPTION = statistic_id(METER_ID, "consumption")
RETURN = statistic_id(METER_ID, "return")
HOUR = timedelta(hours=1)
FIRST_DAY = TODAY - timedelta(days=STATISTICS_BACKFILL_DAYS)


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


def expected_hours(
    fake_api: FakeMojElektro, reading_type: str, first: date, last: date
) -> dict[datetime, float]:
    """kWh per UTC hour in the readings Moj Elektro has for these local days."""
    hours: dict[datetime, float] = defaultdict(float)
    day = first
    while day <= last:
        for reading in fake_api.day_readings(reading_type, day):
            end = datetime.fromisoformat(reading["timestamp"]).astimezone(UTC)
            hour = (end - timedelta(minutes=15)).replace(minute=0)
            hours[hour] += float(reading["value"])
        day += timedelta(days=1)
    return dict(hours)


def assert_rows_match(rows: list[dict], hours: dict[datetime, float]) -> None:
    """Each row holds its hour's kWh, and the sum adds them up in order."""
    assert [start(row) for row in rows] == sorted(hours)
    total = 0.0
    for row in rows:
        total += hours[start(row)]
        assert row["state"] == pytest.approx(hours[start(row)], abs=1e-6)
        assert row["sum"] == pytest.approx(total, abs=1e-6)


async def advance(hass: HomeAssistant, freezer, fake_api: FakeMojElektro, days: int):
    """Move time and the data Moj Elektro has forward by whole days."""
    fake_api.available_until += timedelta(days=days)
    freezer.tick(timedelta(days=days))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def statistics_requests(fake_api: FakeMojElektro, since: int = 0) -> list:
    """Requests for 15-minute data made by the statistics import.

    (The sensors' own request covers yesterday to today.)
    """
    return [
        url
        for url in fake_api.requests[since:]
        if f"ReadingType={READING_TYPE_15MIN_IMPORT}" in url.query.getall("option", [])
        and date.fromisoformat(url.query["startTime"])
        < date.fromisoformat(url.query["endTime"]) - timedelta(days=1)
    ]


async def test_backfill(
    hass: HomeAssistant, fake_api: FakeMojElektro, setup_integration: MockConfigEntry
) -> None:
    rows = await get_rows(hass, CONSUMPTION)
    last_day = TODAY - timedelta(days=1)
    hours = expected_hours(fake_api, READING_TYPE_15MIN_IMPORT, FIRST_DAY, last_day)

    # Every hour from the first backfilled day to the end of yesterday,
    # including the 25-hour day when clocks went back on Oct 25
    assert start(rows[0]) == local_midnight_utc(FIRST_DAY)
    assert start(rows[-1]) == local_midnight_utc(TODAY) - HOUR
    assert len(rows) == (STATISTICS_BACKFILL_DAYS * 24) + 1
    assert_rows_match(rows, hours)

    # No solar: every hour is there, with the odd watt-hour returned
    returned = await get_rows(hass, RETURN)
    assert_rows_match(
        returned,
        expected_hours(fake_api, READING_TYPE_15MIN_EXPORT, FIRST_DAY, last_day),
    )


async def test_backfill_stays_within_api_limits(
    hass: HomeAssistant, fake_api: FakeMojElektro, setup_integration: MockConfigEntry
) -> None:
    # Moj Elektro allows 35 days per request and 5 requests a second: 60 days
    # take two requests
    requests = statistics_requests(fake_api)
    assert len(requests) == 2
    for url in requests:
        days = date.fromisoformat(url.query["endTime"]) - date.fromisoformat(
            url.query["startTime"]
        )
        assert days <= timedelta(days=35)


async def test_metadata(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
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

    assert after[: len(before)] == before
    new_day = expected_hours(fake_api, READING_TYPE_15MIN_IMPORT, TODAY, TODAY)
    assert len(new_day) == 24
    assert start(after[-1]) == local_midnight_utc(TODAY + timedelta(days=1)) - HOUR
    assert after[-1]["sum"] == pytest.approx(before[-1]["sum"] + sum(new_day.values()))
    # Resuming fetches only from the last stored day, in a single request
    assert [url.query["startTime"] for url in statistics_requests(fake_api, count)] == [
        str(TODAY - timedelta(days=1))
    ]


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
    assert_rows_match(
        after,
        expected_hours(
            fake_api,
            READING_TYPE_15MIN_IMPORT,
            FIRST_DAY,
            TODAY + timedelta(days=13),
        ),
    )
    assert len(after) == len(before) + 14 * 24


async def test_recent_gap_waits_then_old_gap_is_skipped(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    config_entry: MockConfigEntry,
    freezer,
) -> None:
    gap = TODAY - timedelta(days=2)
    fake_api.missing_days.add(gap)
    freezer.move_to(NOW)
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
    assert_rows_match(
        rows,
        expected_hours(
            fake_api, READING_TYPE_15MIN_IMPORT, FIRST_DAY, TODAY + timedelta(days=1)
        ),
    )
    assert local_midnight_utc(gap) not in {start(row) for row in rows}


async def test_fetch_skips_ranges_too_far_back(
    hass: HomeAssistant, fake_api: FakeMojElektro, freezer
) -> None:
    # Moj Elektro refuses ranges reaching more than 2 years back (HTTP 400)
    freezer.move_to(NOW)
    api = MojElektroApi(TOKEN, METER_ID, None, async_get_clientsession(hass))
    readings = await _async_fetch(api, TODAY - timedelta(days=740), TODAY)
    assert len(readings[READING_TYPE_15MIN_IMPORT]) > 0
    assert any(
        url.query["startTime"] < str(TODAY - timedelta(days=730))
        for url in fake_api.requests
    )


async def test_fetch_raises_other_errors(
    hass: HomeAssistant, fake_api: FakeMojElektro, freezer
) -> None:
    freezer.move_to(NOW)
    fake_api.status = 500
    api = MojElektroApi(TOKEN, METER_ID, None, async_get_clientsession(hass))
    with pytest.raises(MojElektroApiError):
        await _async_fetch(api, TODAY - timedelta(days=60), TODAY)
