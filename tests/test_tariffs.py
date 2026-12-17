"""Tests for Slovenian tariff times."""

from datetime import date, datetime

import pytest

from custom_components.mojelektro.tariffs import (
    TIME_ZONE,
    easter_sunday,
    is_high_tariff,
    is_work_day,
    time_block,
)


def local(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TIME_ZONE)


def test_easter() -> None:
    assert easter_sunday(2026) == date(2026, 4, 5)
    assert easter_sunday(2027) == date(2027, 3, 28)


@pytest.mark.parametrize(
    ("day", "work_day"),
    [
        (date(2026, 12, 16), True),  # Wednesday
        (date(2026, 12, 19), False),  # Saturday
        (date(2026, 12, 25), False),  # Christmas, a Friday
        (date(2026, 4, 6), False),  # Easter Monday
        (date(2026, 4, 7), True),
        (date(2026, 2, 9), True),  # the Monday after Prešeren Day
    ],
)
def test_work_days(day: date, work_day: bool) -> None:
    assert is_work_day(day) is work_day


@pytest.mark.parametrize(
    ("start", "high"),
    [
        (local(2026, 12, 16, 6), True),
        (local(2026, 12, 16, 21, 45), True),
        (local(2026, 12, 16, 22), False),
        (local(2026, 12, 16, 5, 45), False),
        (local(2026, 12, 19, 12), False),  # Saturday
        (local(2026, 12, 25, 12), False),  # holiday
    ],
)
def test_high_tariff(start: datetime, high: bool) -> None:
    assert is_high_tariff(start) is high


@pytest.mark.parametrize(
    ("start", "block"),
    [
        # high season, work day
        (local(2026, 12, 16, 3), 3),
        (local(2026, 12, 16, 6), 2),
        (local(2026, 12, 16, 8), 1),
        (local(2026, 12, 16, 14), 2),
        (local(2026, 12, 16, 17), 1),
        (local(2026, 12, 16, 20), 2),
        (local(2026, 12, 16, 23), 3),
        # high season, day off
        (local(2026, 12, 13, 3), 4),
        (local(2026, 12, 13, 8), 2),
        # low season, work day
        (local(2026, 6, 17, 3), 4),
        (local(2026, 6, 17, 8), 2),
        (local(2026, 6, 17, 14), 3),
        # low season, day off
        (local(2026, 6, 20, 3), 5),
        (local(2026, 6, 20, 8), 3),
        (local(2026, 6, 25, 8), 3),  # Statehood Day, a Thursday
    ],
)
def test_time_blocks(start: datetime, block: int) -> None:
    assert time_block(start) == block
