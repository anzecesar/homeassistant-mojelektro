"""Tests for grouping 15-minute readings into hours."""

from datetime import UTC, date, datetime, timedelta

from custom_components.mojelektro.hourly import hourly_totals, rows_to_import

from .conftest import LJUBLJANA, quarters

GRACE = timedelta(days=3)


def readings(*days: date, skip: set[datetime] = frozenset(), value: str = "0.25"):
    return [
        {"timestamp": moment.astimezone(LJUBLJANA).isoformat(), "value": value}
        for day in days
        for moment in quarters(day)
        if moment not in skip
    ]


def test_groups_by_utc_hour() -> None:
    hours = hourly_totals(readings(date(2026, 12, 10), date(2026, 12, 11)))
    assert len(hours) == 48
    assert min(hours) == datetime(2026, 12, 9, 23, tzinfo=UTC)
    assert all(count == 4 and kwh == 1.0 for kwh, count in hours.values())


def test_duplicates_counted_once() -> None:
    data = readings(date(2026, 12, 10))
    assert hourly_totals(data + data[:10]) == hourly_totals(data)


def test_dst_days() -> None:
    # 25 hours when clocks go back, 23 when they go forward
    autumn = hourly_totals(readings(date(2026, 10, 25)))
    spring = hourly_totals(readings(date(2026, 3, 29)))
    assert len(autumn) == 25 and len(spring) == 23
    assert all(count == 4 for _, count in [*autumn.values(), *spring.values()])


def test_bad_readings_ignored() -> None:
    hours = hourly_totals(
        [
            {"timestamp": "2026-12-10T00:15:00", "value": "1"},  # no timezone
            {"timestamp": "2026-12-10T00:30:00+01:00", "value": "n/a"},
            {"value": "1"},
        ]
    )
    assert hours == {}


def test_import_all_then_resume() -> None:
    hours = hourly_totals(readings(date(2026, 12, 10), date(2026, 12, 11)))
    now = datetime(2026, 12, 12, 12, tzinfo=UTC)
    assert len(rows_to_import(hours, None, now, GRACE)) == 48

    last = datetime(2026, 12, 10, 22, tzinfo=UTC)
    rows = rows_to_import(hours, last, now, GRACE)
    assert len(rows) == 24
    assert rows[0][0] == last + timedelta(hours=1)


def test_unfinished_hour_not_imported() -> None:
    hours = hourly_totals(readings(date(2026, 12, 11)))
    rows = rows_to_import(hours, None, datetime(2026, 12, 11, 22, 30, tzinfo=UTC), GRACE)
    assert rows[-1][0] == datetime(2026, 12, 11, 21, tzinfo=UTC)


def test_recent_gap_stops_import() -> None:
    missing = {datetime(2026, 12, 11, 9, 15, tzinfo=UTC)}
    hours = hourly_totals(readings(date(2026, 12, 10), date(2026, 12, 11), skip=missing))
    rows = rows_to_import(hours, None, datetime(2026, 12, 12, 12, tzinfo=UTC), GRACE)
    assert rows[-1][0] == datetime(2026, 12, 11, 8, tzinfo=UTC)


def test_old_gap_skipped() -> None:
    missing = {datetime(2026, 12, 11, 9, 15, tzinfo=UTC)}
    hours = hourly_totals(readings(date(2026, 12, 10), date(2026, 12, 11), skip=missing))
    rows = rows_to_import(hours, None, datetime(2026, 12, 20, tzinfo=UTC), GRACE)
    assert len(rows) == 47
    assert datetime(2026, 12, 11, 9, tzinfo=UTC) not in [start for start, _ in rows]


def test_missing_hours_after_last_row_stop_import() -> None:
    # Nothing at all for the hours right after the last stored row
    hours = hourly_totals(readings(date(2026, 12, 11)))
    last = datetime(2026, 12, 9, 22, tzinfo=UTC)
    assert rows_to_import(hours, last, datetime(2026, 12, 12, 12, tzinfo=UTC), GRACE) == []
