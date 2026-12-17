"""Import Moj Elektro 15-minute data into Home Assistant long-term statistics.

Moj Elektro delivers readings about a day late. Sensors would record that
energy at the moment it arrives; statistics put each hour where it belongs,
and fill in days that were missed, e.g. while the token was expired.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util, slugify
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    DOMAIN,
    READING_TYPE_15MIN_EXPORT,
    READING_TYPE_15MIN_IMPORT,
    STATISTICS_BACKFILL_DAYS,
    STATISTICS_CHUNK_DAYS,
    STATISTICS_GAP_GRACE_DAYS,
)
from .hourly import hourly_totals, rows_to_import
from .moj_elektro_api import MojElektroApi, MojElektroApiError, MojElektroAuthError

try:  # Home Assistant 2025.4 and later
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover
    StatisticMeanType = None  # type: ignore[assignment,misc]

_LOGGER = logging.getLogger(__name__)

SERIES = (
    ("consumption", READING_TYPE_15MIN_IMPORT, "consumption"),
    ("return", READING_TYPE_15MIN_EXPORT, "return to grid"),
)


def statistic_id(meter_id: str, key: str) -> str:
    """Return the external statistic ID for a meter and series."""
    return f"{DOMAIN}:{slugify(meter_id)}_energy_{key}"


def _metadata(stat_id: str, name: str) -> StatisticMetaData:
    meta: dict = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": stat_id,
        "unit_class": EnergyConverter.UNIT_CLASS,
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }
    if StatisticMeanType is not None:
        meta["mean_type"] = StatisticMeanType.NONE
    else:
        meta["has_mean"] = False
    return StatisticMetaData(**meta)  # type: ignore[typeddict-item]


async def _async_last_statistic(
    hass: HomeAssistant, stat_id: str
) -> tuple[datetime | None, float]:
    """Return the start and sum of the newest stored row, if any."""
    last = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, stat_id, True, {"sum"}
    )
    if not last.get(stat_id):
        return None, 0.0
    row = last[stat_id][0]
    return dt_util.utc_from_timestamp(row["start"]), float(row.get("sum") or 0.0)


async def _async_fetch(
    api: MojElektroApi, first_day: date, last_day: date
) -> dict[str, list[dict]]:
    """Fetch 15-minute readings in chunks. Returns readings per reading type.

    Covers first_day up to, but not including, last_day.

    Stops at the first failed chunk after data was received, so no hole is
    left in the middle; the rest is fetched on the next run. A chunk Moj
    Elektro refuses as invalid (HTTP 400, e.g. more than 2 years back) before
    any data is skipped; any other failure before data is raised.
    """
    readings: dict[str, list[dict]] = {}
    received = False
    start = first_day
    while start <= last_day:
        end = min(start + timedelta(days=STATISTICS_CHUNK_DAYS), last_day)
        try:
            blocks = await api.get_15min_readings(start, end)
        except MojElektroAuthError:
            raise
        except MojElektroApiError as err:
            if received:
                _LOGGER.warning(
                    "Stopped statistics import at %s, will retry: %s", start, err
                )
                break
            if err.status != 400:
                raise
            _LOGGER.debug("No readings for %s to %s: %s", start, end, err)
            blocks = []
        for block in blocks:
            block_readings = block.get("intervalReadings") or []
            readings.setdefault(block.get("readingType", ""), []).extend(
                block_readings
            )
            received = received or bool(block_readings)
        if end >= last_day:
            break
        # endTime is not included in a range, so the next chunk starts there
        start = end
    return readings


async def async_import_statistics(
    hass: HomeAssistant, api: MojElektroApi, meter_id: str
) -> dict[str, datetime | None]:
    """Add any new hourly consumption and return-to-grid statistics.

    Returns, per series, the end of the newest hour now in the statistics.
    """
    now = dt_util.utcnow()
    today = dt_util.as_local(now).date()

    last: dict[str, tuple[datetime | None, float]] = {}
    for key, _, _ in SERIES:
        last[key] = await _async_last_statistic(hass, statistic_id(meter_id, key))

    # Resume from the oldest stored series. A series with no rows yet (e.g.
    # return to grid without solar) doesn't force a full backfill every run.
    starts = [start for start, _ in last.values() if start is not None]
    if starts:
        first_day = dt_util.as_local(min(starts)).date()
    else:
        first_day = today - timedelta(days=STATISTICS_BACKFILL_DAYS)

    readings = await _async_fetch(api, first_day, today)

    imported_until: dict[str, datetime | None] = {}
    for key, reading_type, label in SERIES:
        stat_id = statistic_id(meter_id, key)
        last_start, total = last[key]
        rows = rows_to_import(
            hourly_totals(readings.get(reading_type, [])),
            last_start,
            now,
            timedelta(days=STATISTICS_GAP_GRACE_DAYS),
        )
        newest = rows[-1][0] if rows else last_start
        imported_until[key] = newest + timedelta(hours=1) if newest else None
        if not rows:
            _LOGGER.debug("No new hours for %s", stat_id)
            continue

        statistics: list[StatisticData] = []
        for start, kwh in rows:
            total += kwh
            statistics.append(StatisticData(start=start, state=kwh, sum=total))

        _LOGGER.debug(
            "Adding %d hours to %s (%s to %s)",
            len(statistics),
            stat_id,
            rows[0][0],
            rows[-1][0],
        )
        async_add_external_statistics(
            hass, _metadata(stat_id, f"Moj Elektro {meter_id} {label}"), statistics
        )
    return imported_until
