"""Tests for the Moj Elektro API client."""

from datetime import timedelta

import aiohttp
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.mojelektro.moj_elektro_api import (
    MojElektroApi,
    MojElektroApiError,
    MojElektroAuthError,
)

from .conftest import METER_ID, NOW, TOKEN, FakeMojElektro

URL = "https://api.informatika.si/mojelektro/v1/meter-readings"


@pytest.fixture
def api(hass, aioclient_mock: AiohttpClientMocker, freezer) -> MojElektroApi:
    freezer.move_to(NOW)
    return MojElektroApi(TOKEN, METER_ID, None, aioclient_mock.create_session(hass.loop))


async def test_sensor_values(api, fake_api: FakeMojElektro) -> None:
    data = await api.getData()
    # Dec 1 to Dec 17 registers: 16 days of 24 kWh
    assert data["monthly_input"] == "384.0"
    assert data["daily_input"] == "24.0"
    assert data["daily_input_peak"] == "14.4"
    assert data["daily_output"] == "9.6"
    assert data["15min_input"] == "0.25"
    assert data["casovni_blok_1"] == 7.0
    assert sum(data[f"daily_input_blok_{i}"] for i in range(1, 6)) == 24.0


async def test_valid_data_is_reused_for_the_day(api, fake_api: FakeMojElektro) -> None:
    await api.getData()
    assert api.cacheOK
    count = len(fake_api.requests)
    await api.getData()
    assert len(fake_api.requests) == count


async def test_invalid_data_is_fetched_again(api, fake_api: FakeMojElektro) -> None:
    # Yesterday's 15-minute data isn't there yet, so the check fails
    fake_api.missing_days.add(fake_api.available_until)
    await api.getData()
    assert not api.cacheOK
    count = len(fake_api.requests)
    await api.getData()
    assert len(fake_api.requests) > count


async def test_missing_daily_data_leaves_sensors_unknown(
    api, fake_api: FakeMojElektro
) -> None:
    fake_api.first_day = NOW.date() + timedelta(days=1)  # no data at all
    data = await api.getData()
    assert "monthly_input" not in data
    assert "15min_input" not in data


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
    assert data["monthly_input"] == "384.0"
    assert "casovni_blok_1" not in data
