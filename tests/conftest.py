"""Fixtures and a fake Moj Elektro API for the tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.mojelektro.const import (
    CONF_METER_ID,
    CONF_TOKEN,
    DOMAIN,
    READING_TYPE_15MIN_EXPORT,
    READING_TYPE_15MIN_IMPORT,
)

LJUBLJANA = ZoneInfo("Europe/Ljubljana")
METER_ID = "3-12345678"
TOKEN = "good-token"
# 13:00 in Ljubljana
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
TODAY = date(2026, 12, 17)

IMPORT_PER_QUARTER = 0.25  # 1 kWh per hour
EXPORT_PER_QUARTER = 0.1  # 0.4 kWh per hour

# Daily registers: (reading type, kWh per quarter hour)
DAILY_REGISTERS = {
    "32.0.4.1.1.2.12.0.0.0.0.0.0.0.0.3.72.0": IMPORT_PER_QUARTER,  # A+ T0
    "32.0.4.1.1.2.12.0.0.0.0.1.0.0.0.3.72.0": IMPORT_PER_QUARTER * 0.6,  # A+ T1
    "32.0.4.1.1.2.12.0.0.0.0.2.0.0.0.3.72.0": IMPORT_PER_QUARTER * 0.4,  # A+ T2
    "32.0.4.1.19.2.12.0.0.0.0.0.0.0.0.3.72.0": EXPORT_PER_QUARTER,  # A- T0
    "32.0.4.1.19.2.12.0.0.0.0.1.0.0.0.3.72.0": EXPORT_PER_QUARTER * 0.5,  # A- T1
    "32.0.4.1.19.2.12.0.0.0.0.2.0.0.0.3.72.0": EXPORT_PER_QUARTER * 0.5,  # A- T2
}


def local_midnight_utc(day: date) -> datetime:
    """Return local midnight of a day, in UTC."""
    return datetime(day.year, day.month, day.day, tzinfo=LJUBLJANA).astimezone(UTC)


def quarters(day: date) -> list[datetime]:
    """Return the end of every 15-minute interval of a local day (92/96/100)."""
    start = local_midnight_utc(day)
    end = local_midnight_utc(day + timedelta(days=1))
    count = int((end - start) / timedelta(minutes=15))
    return [start + timedelta(minutes=15 * i) for i in range(1, count + 1)]


class FakeMojElektro:
    """Serves 15-minute and daily data the way api.informatika.si does."""

    def __init__(self) -> None:
        self.status = 200
        self.first_day = date(2026, 1, 1)
        self.available_until = TODAY - timedelta(days=1)
        self.missing_days: set[date] = set()
        self.requests: list[URL] = []

    def _days(self, start: date, end: date):
        day = start
        while day <= end:
            yield day
            day += timedelta(days=1)

    def _quarter_readings(self, start: date, end: date, per_quarter: float):
        return [
            {
                "timestamp": moment.astimezone(LJUBLJANA).isoformat(),
                "value": str(per_quarter),
            }
            for day in self._days(start, end)
            if self.first_day <= day <= self.available_until
            and day not in self.missing_days
            for moment in quarters(day)
        ]

    def _register_readings(self, start: date, end: date, per_quarter: float):
        readings = []
        total = 1000.0
        for day in self._days(self.first_day, end + timedelta(days=1)):
            # The register at a day's midnight counts everything before it
            if day >= start and day <= end and day - timedelta(days=1) <= self.available_until:
                readings.append(
                    {
                        "timestamp": local_midnight_utc(day)
                        .astimezone(LJUBLJANA)
                        .isoformat(),
                        "value": str(round(total, 6)),
                    }
                )
            total += len(quarters(day)) * per_quarter
        return readings

    async def handle(self, method: str, url: URL, data) -> AiohttpClientMockResponse:
        self.requests.append(url)
        if self.status != 200:
            return AiohttpClientMockResponse(method, url, status=self.status)
        if "merilno-mesto" in url.path:
            body = {"merilneTocke": [{"vrsta": "OMTO", "gsrn": "GSRN1"}]}
        elif "merilna-tocka" in url.path:
            body = {
                "dogovorjeneMoci": [
                    {
                        "datumOd": "2024-01-01T00:00:00+01:00",
                        "datumDo": "2099-01-01T00:00:00+01:00",
                        "veljavnost": True,
                        **{f"casovniBlok{i}": 6.0 + i for i in range(1, 6)},
                    }
                ]
            }
        else:
            start = date.fromisoformat(url.query["startTime"])
            end = date.fromisoformat(url.query["endTime"])
            blocks = []
            for option in url.query.getall("option"):
                reading_type = option.split("=", 1)[1]
                if reading_type == READING_TYPE_15MIN_IMPORT:
                    readings = self._quarter_readings(start, end, IMPORT_PER_QUARTER)
                elif reading_type == READING_TYPE_15MIN_EXPORT:
                    readings = self._quarter_readings(start, end, EXPORT_PER_QUARTER)
                elif reading_type in DAILY_REGISTERS:
                    readings = self._register_readings(
                        start, end, DAILY_REGISTERS[reading_type]
                    )
                else:
                    continue
                blocks.append(
                    {"readingType": reading_type, "intervalReadings": readings}
                )
            body = {"intervalBlocks": blocks}
        return AiohttpClientMockResponse(method, url, json=body)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """Load the integration from custom_components.

    The integration depends on the recorder, which the test plugin needs
    started before Home Assistant itself.
    """
    return


@pytest.fixture
def fake_api(aioclient_mock: AiohttpClientMocker) -> FakeMojElektro:
    """Route all Moj Elektro requests to the fake API."""
    api = FakeMojElektro()
    aioclient_mock.get(
        re.compile(r"^https://api\.informatika\.si/mojelektro/v1/"),
        side_effect=api.handle,
    )
    return api


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """A config entry like the ones earlier versions created (no unique ID)."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Moj Elektro",
        data={CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID},
    )


@pytest.fixture
async def setup_integration(hass, fake_api, config_entry, freezer):
    """Set up the integration at NOW in Ljubljana, with statistics imported."""
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Ljubljana")
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return config_entry
