"""Tests for the Moj Elektro API client, against recorded API responses."""

from datetime import UTC, date, datetime, timedelta

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.mojelektro.const import (
    READING_TYPE_15MIN_EXPORT,
    READING_TYPE_15MIN_IMPORT,
    READING_TYPE_DAILY_IMPORT,
)
from custom_components.mojelektro.moj_elektro_api import (
    MojElektroApi,
    MojElektroApiError,
    MojElektroAuthError,
)

from .conftest import METER_ID, NOW, TODAY, TOKEN, FakeMojElektro

URL = "https://api.informatika.si/mojelektro/v1/meter-readings"
YESTERDAY = TODAY - timedelta(days=1)
IMPORT_PEAK = "32.0.4.1.1.2.12.0.0.0.0.1.0.0.0.3.72.0"  # A+ T1
EXPORT = "32.0.4.1.19.2.12.0.0.0.0.0.0.0.0.3.72.0"  # A- T0
# Recorded register change from Dec 1 to Dec 17
MONTHLY_INPUT = "367.142"


def kwh(value: float) -> str:
    """A sensor value as the API client reports it (4 decimals)."""
    return str(round(value, 4))


def at(day: date, hour_utc: int = 12) -> datetime:
    return datetime(day.year, day.month, day.day, hour_utc, tzinfo=UTC)


def make_api(hass, meter_id: str = METER_ID) -> MojElektroApi:
    # The test plugin routes Home Assistant's shared session to aioclient_mock
    return MojElektroApi(TOKEN, meter_id, None, async_get_clientsession(hass))


@pytest.fixture
def api(hass, aioclient_mock: AiohttpClientMocker, freezer) -> MojElektroApi:
    freezer.move_to(NOW)
    return make_api(hass)


async def test_sensor_values(api, fake_api: FakeMojElektro) -> None:
    data = await api.getData()

    def register_change(reading_type: str, start: date) -> str:
        return kwh(
            fake_api.register_value(reading_type, TODAY)
            - fake_api.register_value(reading_type, start)
        )

    assert data["monthly_input"] == MONTHLY_INPUT
    assert data["monthly_output"] == "0.001"
    assert data["daily_input"] == register_change(READING_TYPE_DAILY_IMPORT, YESTERDAY)
    assert data["daily_input_peak"] == register_change(IMPORT_PEAK, YESTERDAY)
    assert data["daily_output"] == register_change(EXPORT, YESTERDAY)

    # The 15-minute sensors show yesterday's reading for the current quarter
    # hour: 13:00-13:15 in Ljubljana is the 53rd interval
    quarter = fake_api.day_readings(READING_TYPE_15MIN_IMPORT, YESTERDAY)[52]
    assert quarter["timestamp"] == f"{YESTERDAY}T13:15:00+01:00"
    assert data["15min_input"] == kwh(float(quarter["value"]))

    # Consumption by tariff block adds up to yesterday's 15-minute total
    blocks = sum(data[f"daily_input_blok_{i}"] for i in range(1, 6))
    assert blocks == pytest.approx(
        fake_api.day_total(READING_TYPE_15MIN_IMPORT, YESTERDAY), abs=1e-3
    )


async def test_contracted_power(api, fake_api: FakeMojElektro) -> None:
    # Several entries cover 2026; the one in force for this meter is all 0.0
    data = await api.getData()
    assert [data[f"casovni_blok_{i}"] for i in range(1, 6)] == ["0.0"] * 5


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        # 2026's entries end at 2026-12-31T00:00:00Z: still in force that day
        (at(date(2026, 12, 31), 20), ["0.0"] * 5),
        (at(date(2027, 1, 1), 8), ["3.1", "3.2", "7.3", "7.5", "7.5"]),
    ],
)
async def test_contracted_power_by_date(
    hass, aioclient_mock, fake_api: FakeMojElektro, freezer, moment, expected
) -> None:
    freezer.move_to(moment)
    blocks = await make_api(hass).get_casovni_blok()
    assert [blocks.get(f"casovni_blok_{i}") for i in range(1, 6)] == expected


async def test_valid_data_is_reused_for_the_day(api, fake_api: FakeMojElektro) -> None:
    # Moj Elektro's registers are rounded to 0.001 kWh, so yesterday's
    # 15-minute sum doesn't match them exactly
    total = fake_api.day_total(READING_TYPE_15MIN_IMPORT, YESTERDAY)
    register = fake_api.register_value(
        READING_TYPE_DAILY_IMPORT, TODAY
    ) - fake_api.register_value(READING_TYPE_DAILY_IMPORT, YESTERDAY)
    assert round(total, 4) != round(register, 4)

    await api.getData()
    assert api.cacheOK
    count = len(fake_api.requests)
    await api.getData()
    assert len(fake_api.requests) == count


async def test_valid_data_on_a_25_hour_day(
    hass, aioclient_mock, fake_api: FakeMojElektro, freezer
) -> None:
    # Clocks went back on Oct 25: that day has 100 quarter hours
    freezer.move_to(at(date(2026, 10, 26)))
    fake_api.available_until = date(2026, 10, 25)
    readings = fake_api.day_readings(READING_TYPE_15MIN_IMPORT, date(2026, 10, 25))
    assert len(readings) == 100
    api = make_api(hass)
    await api.getData()
    assert api.cacheOK


async def test_invalid_data_is_fetched_again(api, fake_api: FakeMojElektro) -> None:
    # Yesterday's 15-minute data isn't there yet, so the check fails
    fake_api.missing_days.add(YESTERDAY)
    await api.getData()
    assert not api.cacheOK
    count = len(fake_api.requests)
    await api.getData()
    assert len(fake_api.requests) > count


async def test_daily_value_not_reported_across_a_gap(
    hass, aioclient_mock, fake_api: FakeMojElektro, freezer
) -> None:
    # Moj Elektro has no return-to-grid register reading for Nov 27, 00:00
    freezer.move_to(at(date(2026, 11, 28)))
    fake_api.available_until = date(2026, 11, 27)
    assert fake_api.register(EXPORT, date(2026, 11, 27)) is None

    data = await make_api(hass).getData()
    # Yesterday's return to grid can't be told apart from the day before's
    assert "daily_output" not in data
    assert data["monthly_output"] == kwh(
        fake_api.register_value(EXPORT, date(2026, 11, 28))
        - fake_api.register_value(EXPORT, date(2026, 11, 1))
    )
    assert data["daily_input"] == kwh(
        fake_api.register_value(READING_TYPE_DAILY_IMPORT, date(2026, 11, 28))
        - fake_api.register_value(READING_TYPE_DAILY_IMPORT, date(2026, 11, 27))
    )


async def test_missing_daily_data_leaves_sensors_unknown(
    api, fake_api: FakeMojElektro
) -> None:
    fake_api.available_until = fake_api.first_day - timedelta(days=1)  # no data
    data = await api.getData()
    assert "monthly_input" not in data
    assert "15min_input" not in data


async def test_15min_readings_for_a_range(api, fake_api: FakeMojElektro) -> None:
    # endTime is not included: Dec 10 and Dec 11
    blocks = await api.get_15min_readings(date(2026, 12, 10), date(2026, 12, 12))
    by_type = {block["readingType"]: block["intervalReadings"] for block in blocks}
    assert len(by_type[READING_TYPE_15MIN_IMPORT]) == 192
    assert len(by_type[READING_TYPE_15MIN_EXPORT]) == 192
    assert await api.get_15min_readings(TODAY, TODAY) == []


async def test_rate_limit_is_retried(api, fake_api: FakeMojElektro, waits) -> None:
    # The API allows 5 requests a second and answers 429 beyond that
    fake_api.next_statuses = [429]
    data = await api.getData()
    assert data["monthly_input"] == MONTHLY_INPUT
    # Waited for the second given in RateLimit-Reset before trying again
    assert 1 in [call.args[0] for call in waits.await_args_list]


async def test_requests_are_spaced_out(api, fake_api: FakeMojElektro, waits) -> None:
    # Time is frozen, so every request after the first has to wait its turn
    await api.getData()
    assert len(fake_api.requests) == 4
    assert [call.args[0] for call in waits.await_args_list] == [0.25, 0.5, 0.75]


async def test_rate_limit_that_persists_fails(api, fake_api: FakeMojElektro) -> None:
    fake_api.status = 429
    with pytest.raises(MojElektroApiError) as exc:
        await api.validate_token()
    assert not isinstance(exc.value, MojElektroAuthError)


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, MojElektroAuthError), (403, MojElektroAuthError), (500, MojElektroApiError)],
)
async def test_http_errors(api, fake_api: FakeMojElektro, status, error) -> None:
    fake_api.status = status
    with pytest.raises(error) as exc:
        await api.getData()
    if error is MojElektroApiError:
        assert not isinstance(exc.value, MojElektroAuthError)


async def test_someone_elses_meter(
    hass, aioclient_mock, fake_api: FakeMojElektro, freezer
) -> None:
    # Moj Elektro answers 403 for a meter the token has no access to
    freezer.move_to(NOW)
    with pytest.raises(MojElektroAuthError):
        await make_api(hass, "3-1").validate_token()


async def test_connection_error(api, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(URL, exc=aiohttp.ClientError("boom"))
    with pytest.raises(MojElektroApiError):
        await api.validate_token()


async def test_power_blocks_failure_keeps_other_values(
    api, fake_api: FakeMojElektro, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "https://api.informatika.si/mojelektro/v1/merilno-mesto/" + METER_ID,
        status=500,
    )
    aioclient_mock.get(URL, side_effect=fake_api.handle)
    data = await api.getData()
    assert data["monthly_input"] == MONTHLY_INPUT
    assert "casovni_blok_1" not in data
