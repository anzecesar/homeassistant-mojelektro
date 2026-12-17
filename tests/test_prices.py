"""Tests for prices and the cost of 15-minute readings."""

from datetime import UTC, date, datetime, timedelta
import json

import pytest

from custom_components.mojelektro.prices import (
    CostSettings,
    PriceList,
    PriceListError,
    hourly_costs,
    quarter_cost,
    quarters_in_month,
)
from custom_components.mojelektro.tariffs import TIME_ZONE

from .conftest import FIXTURES

POWER = [3.0, 4.0, 7.0, 7.0, 7.0]


@pytest.fixture
def price_list() -> PriceList:
    return PriceList(json.loads((FIXTURES / "prices.json").read_text()))


def settings(price_list: PriceList, plan: str, two_tariff: bool = True) -> CostSettings:
    return CostSettings(price_list, price_list.plans[plan].prices, two_tariff)


def local(year, month, day, hour, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TIME_ZONE)


def test_price_list(price_list: PriceList) -> None:
    assert price_list.updated == date(2026, 12, 15)
    assert set(price_list.plans) == {"test-two-rate", "test-flat", "test-gone"}
    plan = price_list.plans["test-two-rate"]
    assert plan.label == "Test Energija d.o.o.: Two-rate plan"
    assert price_list.regulated_on(date(2026, 12, 9)).network_energy[0] == 0.02
    assert price_list.regulated_on(date(2026, 12, 10)).network_energy[0] == 0.03
    # before the first period, the first one is used
    assert price_list.regulated_on(date(2020, 1, 1)).network_energy[0] == 0.02
    regulated = price_list.regulated_on(date(2026, 12, 10))
    assert regulated.per_kwh == pytest.approx(0.0025)


def test_supplier_price_by_date(price_list: PriceList) -> None:
    costs = settings(price_list, "test-two-rate")
    assert costs.supplier_on(date(2026, 11, 30)).vt == 0.13
    assert costs.supplier_on(date(2026, 12, 1)).vt == 0.12


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"regulated": []},
        {"updated": "yesterday"},
        {"plans": [{"id": "x"}]},
    ],
)
def test_invalid_price_list(change: dict) -> None:
    data = json.loads((FIXTURES / "prices.json").read_text())
    data.update(change)
    with pytest.raises(PriceListError):
        PriceList(data)


def test_quarters_in_month() -> None:
    assert quarters_in_month(2026, 12) == 31 * 96
    assert quarters_in_month(2026, 3) == 31 * 96 - 4  # clocks go forward
    assert quarters_in_month(2026, 10) == 31 * 96 + 4  # clocks go back


def test_quarter_cost_high_tariff(price_list: PriceList) -> None:
    # Wednesday 16 Dec 2026, 8:00: VT, block 1, December's prices
    cost = quarter_cost(
        0.5, local(2026, 12, 16, 8), settings(price_list, "test-two-rate"), POWER
    )
    per_kwh = 0.12 + 0.03 + 0.0008 + 0.0002 + 0.0015
    monthly = 3.1 + (1.0 + 0.25) * 3 + (1.2 + 0.5) * 4 + 0.3 * 7 + 0.02 * 7 + 0.002 * 7
    assert cost == pytest.approx((0.5 * per_kwh + monthly / 2976) * 1.22)


def test_quarter_cost_low_tariff_before_changes(price_list: PriceList) -> None:
    # Sunday 6 Dec 2026, 8:00: MT, block 2, network prices before 10 Dec
    cost = quarter_cost(
        0.25, local(2026, 12, 6, 8), settings(price_list, "test-two-rate"), POWER
    )
    per_kwh = 0.08 + 0.019 + 0.0025
    monthly = 3.1 + (0.9 + 0.25) * 3 + (1.1 + 0.5) * 4 + 0.3 * 7 + 0.02 * 7 + 0.002 * 7
    assert cost == pytest.approx((0.25 * per_kwh + monthly / 2976) * 1.22)


def test_quarter_cost_single_tariff(price_list: PriceList) -> None:
    # November: the plan's older prices, with a surcharge per kWh
    cost = quarter_cost(
        1.0,
        local(2026, 11, 18, 8),
        settings(price_list, "test-two-rate", two_tariff=False),
        [0.0] * 5,
    )
    per_kwh = 0.12 + 0.001 + 0.02 + 0.0025
    assert cost == pytest.approx((per_kwh + 2.0 / 2880) * 1.22)


def test_hourly_costs(price_list: PriceList) -> None:
    costs = settings(price_list, "test-flat")
    start = local(2026, 12, 16, 8)
    readings = [
        {
            "timestamp": (start + timedelta(minutes=15 * (i + 1))).isoformat(),
            "value": "0.25",
        }
        for i in range(5)
    ]
    readings.append({"timestamp": "not a time", "value": "1"})
    hours = hourly_costs(readings, costs, lambda day: [0.0] * 5)

    first = min(hours)
    assert first == start.astimezone(UTC)
    total, count = hours[first]
    assert count == 4
    assert total == pytest.approx(4 * quarter_cost(0.25, start, costs, [0.0] * 5))
    assert sorted(c for _, c in hours.values()) == [1, 4]


def test_bundled_price_list_is_valid() -> None:
    """The prices.json shipped with the integration loads."""
    from custom_components.mojelektro import price_source

    bundled = price_source.Path(price_source.__file__).parent / "prices.json"
    price_list = PriceList(json.loads(bundled.read_text()))
    assert price_list.plans
    for plan in price_list.plans.values():
        for price in plan.prices:
            assert 0 < price.mt <= price.vt < 1
