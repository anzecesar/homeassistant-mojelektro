"""Fixtures and a fake Moj Elektro API for the tests.

The fake API serves responses recorded from the real one (tests/fixtures,
recorded with scripts/record_fixtures.py) and answers requests the way
api.informatika.si does:
- 15-minute readings are stamped with the end of their interval, and a range
  covers startTime 00:00 to endTime 00:00 (the end day is not included),
- daily registers are stamped at midnight, and both ends are included,
- a range may span at most 35 days and reach at most 2 years back,
- an empty range gives an empty intervalBlocks list.

Days after the recording are made up by repeating the same weekday a week
earlier, so tests can move time forward.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from functools import cache
import json
from pathlib import Path
import re
from unittest.mock import AsyncMock, patch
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
    PRICES_URL,
    READING_TYPE_15MIN_EXPORT,
    READING_TYPE_15MIN_IMPORT,
)

FIXTURES = Path(__file__).parent / "fixtures"
RECORDING = json.loads((FIXTURES / "recording.json").read_text())

LJUBLJANA = ZoneInfo("Europe/Ljubljana")
METER_ID = RECORDING["meter_id"]
TOKEN = "good-token"
# The day the responses were recorded: data runs up to the end of yesterday
TODAY = date.fromisoformat(RECORDING["recorded_on"])
# 13:00 in Ljubljana
NOW = datetime(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=UTC)

QUARTER_TYPES = (READING_TYPE_15MIN_IMPORT, READING_TYPE_15MIN_EXPORT)
MAX_RANGE_DAYS = 35
MAX_AGE_DAYS = 730


def local_midnight_utc(day: date) -> datetime:
    """Return local midnight of a day, in UTC."""
    return datetime(day.year, day.month, day.day, tzinfo=LJUBLJANA).astimezone(UTC)


def quarters(day: date) -> list[datetime]:
    """Return the end of every 15-minute interval of a local day (92/96/100)."""
    start = local_midnight_utc(day)
    end = local_midnight_utc(day + timedelta(days=1))
    count = int((end - start) / timedelta(minutes=15))
    return [start + timedelta(minutes=15 * i) for i in range(1, count + 1)]


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


def _reading_day(timestamp: str) -> date:
    """The local day a 15-minute reading belongs to (00:00 is the day before)."""
    end = datetime.fromisoformat(timestamp).astimezone(LJUBLJANA)
    return (end - timedelta(minutes=15)).date()


@cache
def recorded_readings() -> tuple[dict, dict]:
    """Return the recorded readings.

    ({15-minute reading type: {local day: [readings]}},
     {register reading type: {local day: reading at its midnight}})
    """
    quarter_days: dict[str, dict[date, list[dict]]] = {}
    registers: dict[str, dict[date, dict]] = {}
    for response in RECORDING["responses"]:
        if response["path"] != "meter-readings" or response["status"] != 200:
            continue
        for block in load_fixture(response["file"]).get("intervalBlocks", []):
            reading_type = block["readingType"]
            for reading in block.get("intervalReadings") or []:
                if reading_type in QUARTER_TYPES:
                    day = _reading_day(reading["timestamp"])
                    by_day = quarter_days.setdefault(reading_type, {})
                    if reading not in by_day.setdefault(day, []):
                        by_day[day].append(reading)
                else:
                    day = date.fromisoformat(reading["timestamp"][:10])
                    registers.setdefault(reading_type, {})[day] = reading
    return quarter_days, registers


def _local_iso(moment: datetime) -> str:
    return moment.astimezone(LJUBLJANA).isoformat()


class FakeMojElektro:
    """Serves the recorded data the way api.informatika.si does."""

    def __init__(self) -> None:
        self.status = 200
        # Statuses for the next requests, before falling back to self.status
        self.next_statuses: list[int] = []
        self.available_until = TODAY - timedelta(days=1)
        self.missing_days: set[date] = set()
        self.requests: list[URL] = []
        self._quarter_days, self._registers = recorded_readings()
        self.first_day = min(self._quarter_days[READING_TYPE_15MIN_IMPORT])
        self._last_recorded = max(self._quarter_days[READING_TYPE_15MIN_IMPORT])

    # Data, also used by the tests to work out expected values

    def _source_day(self, day: date) -> date:
        """The recorded day standing in for a day after the recording."""
        while day > self._last_recorded:
            day -= timedelta(days=7)
        return day

    def day_readings(self, reading_type: str, day: date) -> list[dict]:
        """15-minute readings of a local day, as the API would return them."""
        if day < self.first_day or day > self.available_until:
            return []
        if day in self.missing_days:
            return []
        source = self._source_day(day)
        readings = self._quarter_days.get(reading_type, {}).get(source, [])
        if source == day:
            return readings
        return [
            {**reading, "timestamp": _local_iso(moment)}
            for reading, moment in zip(readings, quarters(day), strict=True)
        ]

    def day_total(self, reading_type: str, day: date) -> float:
        """kWh in a local day's 15-minute readings."""
        return sum(float(r["value"]) for r in self.day_readings(reading_type, day))

    def register(self, reading_type: str, day: date) -> dict | None:
        """The daily register reading at the start (midnight) of a local day."""
        if day < self.first_day or day - timedelta(days=1) > self.available_until:
            return None
        return self._register(reading_type, day)

    def _register(self, reading_type: str, day: date) -> dict | None:
        recorded = self._registers.get(reading_type, {})
        if day in recorded:
            return recorded[day]
        last = max(recorded)
        if day < last:
            return None  # a gap in the recorded data
        # Add each made-up day's usage, taken from the day it repeats
        value = float(recorded[last]["value"])
        current = last
        while current < day:
            source = self._source_day(current)
            start = recorded.get(source)
            end = recorded.get(source + timedelta(days=1))
            if start and end:
                value += float(end["value"]) - float(start["value"])
            current += timedelta(days=1)
        return {
            "readingQualities": [],
            "timestamp": _local_iso(local_midnight_utc(day)),
            "value": f"{value:.4f}",
        }

    def register_value(self, reading_type: str, day: date) -> float:
        reading = self.register(reading_type, day)
        assert reading is not None
        return float(reading["value"])

    # HTTP

    def _days(self, start: date, end: date) -> Iterator[date]:
        day = start
        while day <= end:
            yield day
            day += timedelta(days=1)

    def _meter_readings(self, method: str, url: URL) -> AiohttpClientMockResponse:
        options = url.query.getall("option", [])
        if not options:
            return AiohttpClientMockResponse(method, url, status=400)
        try:
            start = date.fromisoformat(url.query["startTime"])
            end = date.fromisoformat(url.query["endTime"])
        except (KeyError, ValueError):
            return AiohttpClientMockResponse(method, url, status=404)
        if (
            end < start
            or (end - start).days > MAX_RANGE_DAYS
            or start < TODAY - timedelta(days=MAX_AGE_DAYS)
        ):
            return AiohttpClientMockResponse(
                method,
                url,
                status=400,
                json=load_fixture("error_invalid_interval.json"),
            )

        blocks = []
        for option in options:
            reading_type = option.split("=", 1)[1]
            if reading_type in QUARTER_TYPES:
                readings = [
                    reading
                    for day in self._days(start, end - timedelta(days=1))
                    for reading in self.day_readings(reading_type, day)
                ]
            elif reading_type in self._registers:
                readings = [
                    reading
                    for day in self._days(start, end)
                    if (reading := self.register(reading_type, day)) is not None
                ]
            else:
                continue
            if readings:
                blocks.append(
                    {"intervalReadings": readings, "readingType": reading_type}
                )
        body = {
            "intervalBlocks": blocks,
            "messageCreated": _local_iso(datetime.now(UTC)),
            "usagePoint": url.query.get("usagePoint"),
        }
        return AiohttpClientMockResponse(method, url, json=body)

    async def handle(self, method: str, url: URL, data) -> AiohttpClientMockResponse:
        self.requests.append(url)
        status = self.next_statuses.pop(0) if self.next_statuses else self.status
        if status == 429:
            return AiohttpClientMockResponse(
                method,
                url,
                status=429,
                json={"message": "API rate limit exceeded"},
                headers={"RateLimit-Reset": "1"},
            )
        if status != 200:
            return AiohttpClientMockResponse(method, url, status=status)

        path = url.path.removeprefix("/mojelektro/v1/")
        if path == "meter-readings":
            if url.query.get("usagePoint") != METER_ID:
                return AiohttpClientMockResponse(method, url, status=403)
            return self._meter_readings(method, url)
        for response in RECORDING["responses"]:
            if response["path"] == path:
                return AiohttpClientMockResponse(
                    method, url, json=load_fixture(response["file"])
                )
        # Someone else's metering point
        return AiohttpClientMockResponse(method, url, status=403)


@pytest.fixture(autouse=True)
def waits() -> Iterator[AsyncMock]:
    """Don't wait between requests: time is frozen in most tests."""
    with patch(
        "custom_components.mojelektro.moj_elektro_api._wait", AsyncMock()
    ) as mock:
        yield mock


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


class FakePriceList:
    """The price list on GitHub: missing unless a test sets one."""

    def __init__(self) -> None:
        self.data: dict | None = None
        self.requests = 0

    async def handle(self, method: str, url: URL, data) -> AiohttpClientMockResponse:
        self.requests += 1
        if self.data is None:
            return AiohttpClientMockResponse(method, url, status=404)
        return AiohttpClientMockResponse(method, url, text=json.dumps(self.data))


@pytest.fixture(autouse=True)
def remote_prices(aioclient_mock: AiohttpClientMocker) -> Iterator[FakePriceList]:
    """Use tests/fixtures/prices.json as the bundled price list, and fake GitHub."""
    remote = FakePriceList()
    aioclient_mock.get(PRICES_URL, side_effect=remote.handle)
    with patch(
        "custom_components.mojelektro.price_source.BUNDLED", FIXTURES / "prices.json"
    ):
        yield remote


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
