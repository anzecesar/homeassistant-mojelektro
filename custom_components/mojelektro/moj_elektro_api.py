import asyncio
from datetime import datetime, timedelta, date
import json
import logging
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    SETUP_TAG_15_ARRAY,
    SETUP_TAG_ARRAY,
    READING_TYPE_ARRAY,
    SETUP_TAG_BLOCKS_ARRAY,
    READING_TYPE_15MIN_IMPORT,
    READING_TYPE_15MIN_EXPORT,
    READING_TYPE_DAILY_IMPORT,
)

_LOGGER = logging.getLogger(__name__)

API_BASE = "https://api.informatika.si/mojelektro/v1"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)
# Moj Elektro's readings and days are in Slovenian time, whatever the time
# zone of the machine or of Home Assistant
TIME_ZONE = ZoneInfo("Europe/Ljubljana")
# The API allows 5 requests a second and answers HTTP 429 beyond that
MIN_REQUEST_INTERVAL = 0.25
RATE_LIMIT_ATTEMPTS = 3
MAX_RATE_LIMIT_WAIT = 10
# Registers are rounded to 0.001 kWh, so the 15-minute sum of a day is
# compared with their difference with this tolerance (kWh)
DAY_TOTAL_TOLERANCE = 0.005


async def _wait(seconds: float) -> None:
    """Wait before a request (replaced in tests, where the clock is frozen)."""
    await asyncio.sleep(seconds)


def _now() -> datetime:
    return datetime.now(TIME_ZONE)


def _parse_time(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp).astimezone(TIME_ZONE)


class MojElektroApiError(Exception):
    """The Moj Elektro API could not be reached or returned an error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        # HTTP status, when Moj Elektro answered with an error
        self.status = status


class MojElektroAuthError(MojElektroApiError):
    """The Moj Elektro API rejected the token."""


class MojElektroApi:
    """Class to interact with the MojElektro API."""

    def __init__(self, token, meter_id, decimal, session):
        self.token = token
        self.meter_id = meter_id
        self.decimal = int(decimal) if decimal is not None else 4
        self.session = session
        self.cache = None
        self.cache_date = None
        self.cacheOK = False
        self.last_data = None
        self._casovni_blok = {}
        self._casovni_blok_date = None
        # Requests are spaced out, also between the sensors and statistics
        self._throttle_lock = asyncio.Lock()
        self._next_request_at = 0.0
        # Status, shown by the diagnostic sensors and diagnostics
        self.request_count = 0
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None
        self.last_error_at: datetime | None = None
        # End of the newest 15-minute reading Moj Elektro has delivered
        self.newest_reading: datetime | None = None

    @property
    def data_validated(self) -> bool:
        """Whether today's data checked out and is kept for the day."""
        return self.cacheOK and self.cache_date == _now().date()

    async def _throttle(self):
        """Wait until the next request stays within the API's rate limit."""
        async with self._throttle_lock:
            loop = asyncio.get_running_loop()
            delay = self._next_request_at - loop.time()
            if delay > 0:
                await _wait(delay)
            self._next_request_at = (
                max(loop.time(), self._next_request_at) + MIN_REQUEST_INTERVAL
            )

    async def _get_json(self, url):
        """GET a URL and return the decoded JSON body.

        Raises MojElektroAuthError when the token is rejected and
        MojElektroApiError for any other failure.
        """
        try:
            body = await self._request_json(url)
        except MojElektroApiError as err:
            self.last_error = str(err)
            self.last_error_at = datetime.now(TIME_ZONE)
            raise
        self.last_success_at = datetime.now(TIME_ZONE)
        return body

    async def _request_json(self, url):
        headers = {"accept": "application/json", "X-API-TOKEN": self.token}
        for attempt in range(1, RATE_LIMIT_ATTEMPTS + 1):
            await self._throttle()
            self.request_count += 1
            try:
                async with self.session.get(
                    url, headers=headers, timeout=REQUEST_TIMEOUT
                ) as response:
                    if response.status == 429 and attempt < RATE_LIMIT_ATTEMPTS:
                        retry_in = self._rate_limit_reset(response)
                        _LOGGER.debug("Rate limited, retrying in %s s", retry_in)
                    elif response.status in (401, 403):
                        raise MojElektroAuthError(
                            f"Moj Elektro rejected the token (HTTP {response.status})",
                            response.status,
                        )
                    elif response.status != 200:
                        raise MojElektroApiError(
                            f"Moj Elektro returned HTTP {response.status}",
                            response.status,
                        )
                    else:
                        return await response.json()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise MojElektroApiError(
                    f"Error calling Moj Elektro: {err!r}"
                ) from err
            await _wait(retry_in)
        raise MojElektroApiError("Moj Elektro rate limit exceeded")

    @staticmethod
    def _rate_limit_reset(response) -> float:
        """Seconds until the rate limit resets, from the response headers."""
        try:
            seconds = float(response.headers.get("RateLimit-Reset", 1))
        except (TypeError, ValueError):
            seconds = 1
        return min(max(seconds, 0.1), MAX_RATE_LIMIT_WAIT)

    async def validate_token(self):
        """Check that the token and meter ID work. Raises on failure."""
        await self.getMeterReadings("15min")

    async def getMeterReadings(self, rType=None):
        """Primary API calls. Returns the list of interval blocks."""
        data = await self._get_json(self.define_request(rType))
        _LOGGER.debug(data)
        blocks = data.get("intervalBlocks") if isinstance(data, dict) else None
        blocks = blocks if isinstance(blocks, list) else []
        if rType == "15min":
            self._note_newest_reading(blocks)
        return blocks

    async def get_15min_readings(self, start: date, end: date):
        """Return 15-minute A+ and A- interval blocks between two dates."""
        url = (
            f"{API_BASE}/meter-readings?usagePoint={self.meter_id}"
            f"&startTime={start.isoformat()}&endTime={end.isoformat()}"
            f"&option=ReadingType%3D{READING_TYPE_15MIN_IMPORT}"
            f"&option=ReadingType%3D{READING_TYPE_15MIN_EXPORT}"
        )
        data = await self._get_json(url)
        blocks = data.get("intervalBlocks") if isinstance(data, dict) else None
        blocks = blocks if isinstance(blocks, list) else []
        self._note_newest_reading(blocks)
        return blocks

    def _note_newest_reading(self, blocks):
        """Remember the end of the newest 15-minute A+ reading seen."""
        for block in blocks:
            if block.get("readingType") != READING_TYPE_15MIN_IMPORT:
                continue
            for reading in block.get("intervalReadings") or []:
                try:
                    end = _parse_time(reading["timestamp"])
                except (KeyError, TypeError, ValueError):
                    continue
                if self.newest_reading is None or end > self.newest_reading:
                    self.newest_reading = end

    async def getData(self):
        """Return the values for all sensors."""
        cache = await self.getCache()

        sensor_return = {}
        sensor_return.update(
            self.sensors_output(cache.get("15"), json.loads(SETUP_TAG_15_ARRAY))
        )
        sensor_return.update(
            self.sensors_output(cache.get("meter"), json.loads(SETUP_TAG_ARRAY))
        )
        sensor_return.update(
            self.consumption_by_block(
                cache.get("15") or [], json.loads(SETUP_TAG_BLOCKS_ARRAY)
            )
        )
        sensor_return.update(await self.get_casovni_blok())

        self.last_data = sensor_return
        return sensor_return

    async def getCache(self):
        """Refresh the cached readings from the API unless today's are valid."""
        if self.cache is not None and self.cache_date == _now().date():
            _LOGGER.debug("Cache has today's validated data. Will use self.cache.")
            return self.cache

        _LOGGER.debug("Refreshing readings from API...")
        meter_readings_15min = await self.getMeterReadings("15min")
        meter_readings_daily = await self.getMeterReadings()

        cache = {"15": meter_readings_15min}
        if not meter_readings_15min:
            _LOGGER.debug(
                "15 min intervals are empty. Possible Mojelektro fault. "
                "Will continue with empty list."
            )

        if len(meter_readings_daily) >= 3 and all(
            "intervalReadings" in reading for reading in meter_readings_daily[:3]
        ):
            cache["meter"] = meter_readings_daily
        else:
            _LOGGER.debug("Daily meter readings are missing or incomplete.")

        self.cache = cache
        self.validateData(cache)
        return cache

    def _reading_a_day_ago(self, readings):
        """Return yesterday's reading for the current quarter hour, if any.

        Matched by time of day rather than position, so days with 92 or 100
        quarter hours (clock changes) line up too.
        """
        now = _now()
        quarter_end = now.replace(
            minute=now.minute - now.minute % 15, second=0, microsecond=0
        ) + timedelta(minutes=15)
        target = quarter_end.date() - timedelta(days=1)
        wanted = (target, quarter_end.hour, quarter_end.minute)
        for reading in readings:
            try:
                end = _parse_time(reading["timestamp"])
            except (KeyError, TypeError, ValueError):
                continue
            if (end.date(), end.hour, end.minute) == wanted:
                return reading
        return None

    def find_tag(self, tag_to_find, data_list, search):
        """Hulahop."""
        if search == 4:
            return self._find_by_reading_type(tag_to_find, data_list)
        elif search == 1:
            return self._find_by_key(data_list, "readingType", tag_to_find, "oznaka")
        elif search == 2:
            return self._find_by_key(data_list, "oznaka", tag_to_find, "readingType")
        elif search == 3:
            return self._find_by_key(data_list, "oznaka", tag_to_find, "sensor")
        return None

    def _find_by_reading_type(self, tag_to_find, data_list):
        for index, interval_block in enumerate(data_list):
            if interval_block.get("readingType") == tag_to_find:
                return index
        return -1

    def _find_by_key(self, data_list, search_key, tag_to_find, return_key):
        for item in data_list:
            if item.get(search_key) == tag_to_find:
                return item.get(return_key)
        return None

    def define_request(self, rType=None):
        """Define url and request parameters."""
        params = ""
        if rType == "15min":
            data = json.loads(SETUP_TAG_15_ARRAY)
        else:
            data = json.loads(SETUP_TAG_ARRAY)
        for block in data:
            # construct setup
            tag = block.get("oznaka")

            # get readingTypes
            readingType = self.find_tag(tag, json.loads(READING_TYPE_ARRAY), 2)
            if readingType is not None:
                # construct Url params:
                params = params + "&option=ReadingType%3D" + readingType

        current_date = _now()
        self.date_to = current_date.strftime("%Y-%m-%d")
        if rType == "15min":
            self.date_from = (current_date - timedelta(days=1)).strftime("%Y-%m-%d")
        elif current_date.day == 1:
            self.date_from = (
                (current_date.replace(day=1) - timedelta(days=1))
                .replace(day=1)
                .strftime("%Y-%m-%d")
            )
        else:
            self.date_from = current_date.replace(day=1).strftime("%Y-%m-%d")
        return (
            f"{API_BASE}/meter-readings?usagePoint={self.meter_id}"
            f"&startTime={self.date_from}&endTime={self.date_to}{params}"
        )

    def sensors_output(self, data, setup):
        """Organize sensors and calculate values."""
        sensor_output = {}

        # No data: leave the sensors unknown rather than reporting a fake 0
        if not data:
            return sensor_output

        for block in data:
            reading_type = block.get("readingType", "")
            readings = block.get("intervalReadings") or []

            # find tag for readingType
            tag = self.find_tag(reading_type, json.loads(READING_TYPE_ARRAY), 1)
            sensor = self.find_tag(tag, setup, 3)
            if sensor is None:
                continue

            if sensor.split("_")[0] == "15min":
                reading = self._reading_a_day_ago(readings)
                if reading is not None:
                    value = reading["value"]
                    sensor_output[sensor] = str(round(float(value), self.decimal))

            elif len(readings) >= 2:
                # calculate monthly energy
                valuemonth = float(readings[-1]["value"]) - float(readings[0]["value"])
                sensorMontly = sensor.replace("daily", "monthly")
                sensor_output[sensorMontly] = str(round(valuemonth, self.decimal))

                # Daily energy, only from two consecutive days' registers: when
                # Moj Elektro skipped a day, the difference spans two days
                last = _parse_time(readings[-1]["timestamp"]).date()
                previous = _parse_time(readings[-2]["timestamp"]).date()
                if last - previous == timedelta(days=1):
                    value = float(readings[-1]["value"]) - float(readings[-2]["value"])
                    sensor_output[sensor] = str(round(value, self.decimal))

        return sensor_output

    def validateData(self, data):
        """Validate data from Mojelektro.

        Mojelektro can serve inconsistent data, so yesterday's 15-minute
        intervals are checked against the daily meter register. Only when they
        agree is the cache kept for the rest of the day.
        """
        self.cacheOK = False
        try:
            self.cacheOK = self._check_data(data)
        except (KeyError, IndexError, TypeError, ValueError) as err:
            _LOGGER.debug("Could not validate Mojelektro data: %r", err)

        if self.cacheOK:
            self.cache_date = _now().date()
            _LOGGER.debug(
                "cache_date updated to today. Data seems correct. Updating sensors..."
            )

    def _check_data(self, cache):
        if not cache.get("15") or not cache.get("meter"):
            return False

        today = _now().date()
        yesterday = today - timedelta(days=1)

        index = self.find_tag(READING_TYPE_15MIN_IMPORT, cache["15"], 4)
        if index < 0:
            _LOGGER.debug("15-minute A+ readings not found.")
            return False
        # Yesterday's quarter hours: 96, or 92/100 when the clocks change
        readings_15 = cache["15"][index]["intervalReadings"]
        match_date = (
            _parse_time(readings_15[0]["timestamp"]) - timedelta(minutes=15)
        ).date()
        sum_15min_part = sum(float(item["value"]) for item in readings_15[10:])
        sum_15min = round(sum(float(item["value"]) for item in readings_15), 6)

        index = self.find_tag(READING_TYPE_DAILY_IMPORT, cache["meter"], 4)
        if index < 0:
            _LOGGER.debug("Daily A+ readings not found.")
            return False
        readings_daily = cache["meter"][index]["intervalReadings"]
        register_days = [
            _parse_time(reading["timestamp"]).date() for reading in readings_daily[-2:]
        ]
        if register_days != [yesterday, today]:
            _LOGGER.debug("Daily registers for %s and %s missing.", yesterday, today)
            return False
        sum_et = round(
            float(readings_daily[-1]["value"]) - float(readings_daily[-2]["value"]),
            6,
        )

        if yesterday != match_date:
            _LOGGER.debug(
                "Dates do not match: %s and %s. Possible Mojelektro fault.",
                yesterday,
                match_date,
            )
            return False
        if abs(sum_15min - sum_et) > DAY_TOTAL_TOLERANCE or sum_15min_part <= 0:
            _LOGGER.debug(
                "15min and daily meter data does not match: %s (15min) vs %s "
                "(daily). Possible Mojelektro fault.",
                sum_15min,
                sum_et,
            )
            return False
        _LOGGER.debug(
            "15min and daily meter data seems correct: %s (15min) vs daily %s "
            "(daily). Dates also match.",
            sum_15min,
            sum_et,
        )
        return True

    async def get_casovni_blok(self):
        """Get the contracted power per time block, refreshed once a day.

        Uses the 'dogovorjene moči' entry that is valid today, from the
        metering point whose 'vrsta' is 'OMTO'.
        """
        today = _now().date()
        if self._casovni_blok_date == today:
            return self._casovni_blok

        try:
            response = await self._get_json(
                f"{API_BASE}/merilno-mesto/{self.meter_id}"
            )
            gsrn_omto = self._extract_gsrn_omto(response.get("merilneTocke", []))
            if not gsrn_omto:
                _LOGGER.warning("No 'gsrn' found with 'vrsta' as 'OMTO'.")
                return self._casovni_blok
            gsrn_data = await self._get_json(f"{API_BASE}/merilna-tocka/{gsrn_omto}")
        except MojElektroAuthError:
            raise
        except MojElektroApiError as err:
            _LOGGER.warning("Could not update contracted power blocks: %s", err)
            return self._casovni_blok

        self._casovni_blok = self._extract_casovni_bloki(
            gsrn_data.get("dogovorjeneMoci", [])
        )
        self._casovni_blok_date = today
        return self._casovni_blok

    def _extract_gsrn_omto(self, merilna_mesta):
        """Extract GSRN value where 'vrsta' is 'OMTO'."""
        for mesto in merilna_mesta:
            if mesto.get("vrsta") == "OMTO":
                return mesto.get("gsrn")
        return None

    def _extract_casovni_bloki(self, dogovorjene_moci):
        """Extract 'casovni bloki' from 'dogovorjene moci'.

        Moj Elektro lists several entries per period, some no longer valid,
        and ends a year's entries at 00:00 UTC of its last day (e.g.
        2026-12-31T00:00:00Z), so days are compared rather than moments. When
        more than one valid entry covers today, the latest entered one wins.
        """
        today = _now().date()

        current = None
        for moca in dogovorjene_moci:
            if not moca.get("veljavnost"):
                continue
            try:
                datum_od = _parse_time(moca["datumOd"]).date()
                datum_do = _parse_time(moca["datumDo"]).date()
            except (KeyError, TypeError, ValueError):
                continue
            if not datum_od <= today <= datum_do:
                continue
            if current is None or str(moca.get("datumVnosa", "")) >= str(
                current.get("datumVnosa", "")
            ):
                current = moca

        if current is None:
            return {}
        return {
            f"casovni_blok_{i}": current.get(f"casovniBlok{i}", "N/A")
            for i in range(1, 6)
        }

    # Calculate consumption by block
    def consumption_by_block(self, data, blocks):
        # Initialize variables to store summed values
        blocks_sums = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}

        # Specify the readingType
        reading_type = "32.0.2.4.1.2.12.0.0.0.0.0.0.0.0.3.72.0"

        for block in data:
            if block.get("readingType") == reading_type:
                # Extract intervalReadings from the block
                interval_readings = block.get("intervalReadings", [])
                _LOGGER.debug(f"interval_readings: {interval_readings} ")
                for reading in interval_readings:
                    timestamp = reading["timestamp"]
                    value = float(reading["value"])
                    
                    # Determine the block based on timestamp
                    block_num = self.calculate_tariff(timestamp)

                    # Sum the value into the corresponding block
                    blocks_sums[block_num] += value

        # Map block sums to sensor names
        result = {}
        for mapping in blocks:
            oznaka = mapping["oznaka"]
            sensor = mapping["sensor"]

            # Extract block number from 'oznaka' (e.g., "blok_1" -> 1)
            block_num = int(oznaka.split("_")[1])
            result[sensor] = round(blocks_sums[block_num], self.decimal)

        return result
        
    def calculate_easter(self, year):
        """Calculate Easter Sunday for a given year."""
        a = year % 19
        b = year // 100
        c = year % 100
        d = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i = c // 4
        k = c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l) // 451
        month = (h + l - 7 * m + 114) // 31
        day = ((h + l - 7 * m + 114) % 31) + 1
        return date(year, month, day)

    def get_easter_saturday_monday(self, year):
        """Calculate Easter Saturday and Easter Monday for a given year."""
        easter_sunday = self.calculate_easter(year)
        easter_saturday = easter_sunday - timedelta(days=1)
        easter_monday = easter_sunday + timedelta(days=1)
        return easter_saturday, easter_monday

    def is_weekend_or_holiday(self, date):
        """Check if the date is a weekend or a public holiday in Slovenia."""
        # Check if it's Saturday or Sunday (weekend)
        if date.weekday() in [5, 6]:
            return True
        
        # List of fixed public holidays in Slovenia
        public_holidays = [
            (1, 1),    # New Year's Day
            (1, 2),    # New Year's Day
            (2, 8),    # Preseren Day
            (4, 27),   # Resistance Day
            (5, 1),    # Labour Day
            (5, 2),    # Labour Day
            (6, 25),   # Statehood Day
            (8, 15),   # Assumption Day
            (10, 31),  # National Reformation Day
            (11, 1),   # All Saints' Day
            (12, 25),  # Christmas
            (12, 26),  # Independence and Unity Day
        ]
        
        # Calculate Easter Saturday and Easter Monday for the year of the given date
        easter_saturday, easter_monday = self.get_easter_saturday_monday(date.year)
        
        # Add Easter Saturday and Easter Monday to the list of public holidays
        public_holidays.append((easter_saturday.month, easter_saturday.day))
        public_holidays.append((easter_monday.month, easter_monday.day))
        
        # Check if the date matches any public holiday
        if (date.month, date.day) in public_holidays:
            return True

        return False


    def calculate_tariff(self, timestamp):

        
        date = datetime.fromisoformat(timestamp) - timedelta(minutes=15)

        
        month = date.month
        hour = date.hour
        is_high_season = month in [11, 12, 1, 2]
        weekend_or_holiday = self.is_weekend_or_holiday(date)

        # Define tariff rates in a more structured form
        # (hour_range, high_season_rate, low_season_rate)
        tariffs = [
            ((0, 5), (3, 4), (5, 4)),  # Early morning
            ((6, 6), (2, 3), (4, 3)),  # 6 AM
            ((7, 13), (1, 2), (3, 2)),  # Morning to early afternoon
            ((14, 15), (2, 3), (4, 3)),  # Early afternoon
            ((16, 19), (1, 2), (3, 2)),  # Late afternoon to early evening
            ((20, 21), (2, 3), (4, 3)),  # Evening
            ((22, 23), (3, 4), (5, 4)),  # Late evening
        ]

        for time_range, high_season_tariff, low_season_tariff in tariffs:
            start, end = time_range
            if start <= hour <= end:
                if is_high_season and not weekend_or_holiday:
                    return high_season_tariff[0]
                elif not is_high_season and weekend_or_holiday:
                    return low_season_tariff[0]
                else:
                    return high_season_tariff[1] if is_high_season else low_season_tariff[1]
        
        # Default tariff if none of the conditions above are met
        return 0