"""Import Moj Elektro 15-minute data into Home Assistant long-term statistics.

Moj Elektro delivers readings about a day late. Sensors would record that
energy at the moment it arrives; statistics put each hour where it belongs,
and fill in days that were missed, e.g. while the token was expired.
"""

from __future__ import annotations

import asyncio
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
from .prices import CostSettings, hourly_costs

try:  # Home Assistant 2025.4 and later
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover
    StatisticMeanType = None  # type: ignore[assignment,misc]

_LOGGER = logging.getLogger(__name__)

SERIES = (
    ("consumption", READING_TYPE_15MIN_IMPORT, "consumption"),
    ("return", READING_TYPE_15MIN_EXPORT, "return to grid"),
)
# Cost of the consumption, when the user picked a price plan
COST = "cost"


def statistic_id(meter_id: str, key: str) -> str:
    """Return the external statistic ID for a meter and series."""
    return f"{DOMAIN}:{slugify(meter_id)}_energy_{key}"


def _metadata(stat_id: str, name: str, cost: bool = False) -> StatisticMetaData:
    meta: dict = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": stat_id,
        "unit_class": None if cost else EnergyConverter.UNIT_CLASS,
        # The currency code, like the cost sensors the Energy dashboard makes
        "unit_of_measurement": "EUR" if cost else UnitOfEnergy.KILO_WATT_HOUR,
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


def _add_rows(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    rows: list[tuple[datetime, float]],
    total: float,
) -> None:
    """Add hourly rows after a stored sum."""
    statistics: list[StatisticData] = []
    for start, value in rows:
        total += value
        statistics.append(StatisticData(start=start, state=value, sum=total))
    _LOGGER.debug(
        "Adding %d hours to %s (%s to %s)",
        len(statistics),
        metadata["statistic_id"],
        rows[0][0],
        rows[-1][0],
    )
    async_add_external_statistics(hass, metadata, statistics)


async def async_import_statistics(
    hass: HomeAssistant,
    api: MojElektroApi,
    meter_id: str,
    costs: CostSettings | None = None,
) -> dict[str, datetime | None]:
    """Add any new hourly consumption, return-to-grid and cost statistics.

    Costs are added only with costs set. Returns, per series, the end of the
    newest hour now in the statistics.
    """
    now = dt_util.utcnow()
    today = dt_util.as_local(now).date()
    grace = timedelta(days=STATISTICS_GAP_GRACE_DAYS)

    keys = [key for key, _, _ in SERIES] + ([COST] if costs else [])
    last: dict[str, tuple[datetime | None, float]] = {}
    for key in keys:
        last[key] = await _async_last_statistic(hass, statistic_id(meter_id, key))

    # Resume from the oldest stored series. A series with no rows yet (e.g.
    # return to grid without solar) doesn't force a full backfill every run;
    # costs without rows do: the plan was just chosen or changed.
    starts = [start for start, _ in last.values() if start is not None]
    backfill_from = today - timedelta(days=STATISTICS_BACKFILL_DAYS)
    if not starts or (costs and last[COST][0] is None):
        first_day = backfill_from
    else:
        first_day = dt_util.as_local(min(starts)).date()

    readings = await _async_fetch(api, first_day, today)

    hours = {
        key: hourly_totals(readings.get(reading_type, []))
        for key, reading_type, _ in SERIES
    }
    labels = {key: label for key, _, label in SERIES}
    if costs:
        await api.get_casovni_blok()  # contracted power, for the monthly charges
        hours[COST] = hourly_costs(
            readings.get(READING_TYPE_15MIN_IMPORT, []),
            costs,
            api.contracted_power_on,
        )
        labels[COST] = "cost"

    imported_until: dict[str, datetime | None] = {}
    for key in keys:
        stat_id = statistic_id(meter_id, key)
        last_start, total = last[key]
        rows = rows_to_import(hours[key], last_start, now, grace)
        newest = rows[-1][0] if rows else last_start
        imported_until[key] = newest + timedelta(hours=1) if newest else None
        if not rows:
            _LOGGER.debug("No new hours for %s", stat_id)
            continue
        metadata = _metadata(
            stat_id, f"Moj Elektro {meter_id} {labels[key]}", cost=key == COST
        )
        _add_rows(hass, metadata, rows, total)
    return imported_until


async def async_clear_costs(hass: HomeAssistant, meter_id: str) -> None:
    """Remove the cost statistics, e.g. when the price plan changed."""
    done = asyncio.Event()

    def _on_done() -> None:
        # called from the recorder's thread
        hass.loop.call_soon_threadsafe(done.set)

    get_instance(hass).async_clear_statistics(
        [statistic_id(meter_id, COST)], on_done=_on_done
    )
    await done.wait()
