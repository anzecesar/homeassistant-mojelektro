"""Slovenian electricity tariff times: high/low tariff and network time blocks.

Kept free of Home Assistant imports so it can be tested on its own. All
times are local (Europe/Ljubljana) and mark the start of an interval.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

TIME_ZONE = ZoneInfo("Europe/Ljubljana")

# Public holidays with a fixed date: (month, day)
FIXED_HOLIDAYS = (
    (1, 1),  # New Year
    (1, 2),
    (2, 8),  # Prešeren Day
    (4, 27),  # Day of Uprising Against Occupation
    (5, 1),  # Labour Day
    (5, 2),
    (6, 25),  # Statehood Day
    (8, 15),  # Assumption Day
    (10, 31),  # Reformation Day
    (11, 1),  # Remembrance Day
    (12, 25),  # Christmas
    (12, 26),  # Independence and Unity Day
)

# Network time blocks by hour in the high season: (first hour, last hour,
# block on a work day, block on a day off)
_BLOCK_HOURS = (
    (0, 5, 3, 4),
    (6, 6, 2, 3),
    (7, 13, 1, 2),
    (14, 15, 2, 3),
    (16, 19, 1, 2),
    (20, 21, 2, 3),
    (22, 23, 3, 4),
)
HIGH_SEASON_MONTHS = (11, 12, 1, 2)


@cache
def easter_sunday(year: int) -> date:
    """Easter Sunday (Gregorian calendar)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def is_holiday(day: date) -> bool:
    """A Slovenian public holiday that is a day off."""
    if (day.month, day.day) in FIXED_HOLIDAYS:
        return True
    # Easter Monday; Easter and Whit Sunday are Sundays anyway
    return day == easter_sunday(day.year) + timedelta(days=1)


def is_work_day(day: date) -> bool:
    """Monday to Friday, except public holidays."""
    return day.weekday() < 5 and not is_holiday(day)


def is_high_tariff(start: datetime) -> bool:
    """VT: work days from 6:00 to 22:00. MT is the rest."""
    return is_work_day(start.date()) and 6 <= start.hour < 22


def time_block(start: datetime) -> int:
    """The network time block (1 to 5) for an interval starting then."""
    high_season = start.month in HIGH_SEASON_MONTHS
    work_day = is_work_day(start.date())
    for first, last, busy, quiet in _BLOCK_HOURS:
        if first <= start.hour <= last:
            if high_season:
                return busy if work_day else quiet
            # The low season is one block cheaper
            return quiet if work_day else quiet + 1
    raise ValueError(f"no time block for {start}")  # pragma: no cover
