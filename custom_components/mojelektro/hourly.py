"""Turn Moj Elektro 15-minute readings into hourly statistic rows.

Kept free of Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)


def hourly_totals(readings: Iterable[dict]) -> dict[datetime, tuple[float, int]]:
    """Group 15-minute readings by UTC hour.

    Each reading's timestamp marks the end of its interval. Returns
    {hour start (UTC): (kWh, number of intervals)}. Duplicate timestamps,
    as returned by overlapping requests, are counted once.
    """
    by_end: dict[datetime, float] = {}
    for reading in readings:
        try:
            end = datetime.fromisoformat(reading["timestamp"])
            value = float(reading["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if end.tzinfo is None:
            continue
        by_end[end.astimezone(timezone.utc)] = value

    hours: dict[datetime, tuple[float, int]] = {}
    for end, value in by_end.items():
        hour = (end - QUARTER).replace(minute=0, second=0, microsecond=0)
        kwh, count = hours.get(hour, (0.0, 0))
        hours[hour] = (kwh + value, count + 1)
    return hours


def rows_to_import(
    hours: dict[datetime, tuple[float, int]],
    last_start: datetime | None,
    now: datetime,
    gap_grace: timedelta,
) -> list[tuple[datetime, float]]:
    """Pick the hours to add after the last stored statistic.

    Hours are taken in order, and only complete ones (four intervals).
    An incomplete or missing hour stops the import so it can be filled in
    on a later run, unless it is older than gap_grace: then Moj Elektro is
    assumed never to deliver it, and it is skipped.
    """
    complete_before = now - HOUR
    candidates = sorted(
        hour
        for hour in hours
        if hour <= complete_before and (last_start is None or hour > last_start)
    )
    if not candidates:
        return []

    hour = candidates[0] if last_start is None else last_start + HOUR
    rows: list[tuple[datetime, float]] = []
    while hour <= candidates[-1]:
        kwh, count = hours.get(hour, (0.0, 0))
        if count >= 4:
            rows.append((hour, round(kwh, 6)))
        elif now - hour <= gap_grace:
            break
        hour += HOUR
    return rows
