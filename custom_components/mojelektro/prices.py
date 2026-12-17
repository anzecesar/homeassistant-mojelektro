"""Electricity prices and the cost of 15-minute readings.

Prices come from prices.json (see scripts/seed_prices.py) or are entered by
the user. Kept free of Home Assistant imports so it can be tested on its own.

A household bill in Slovenia is made of:
- the supplier's energy price: one single-tariff price (ET), or a high (VT)
  and low (MT) tariff price, plus any surcharge per kWh and a monthly fee
- the network charge (omrežnina): a price per kWh for each of the 5 time
  blocks, and a monthly price per kW of contracted power in each block
- the OVE/SPTE contribution, monthly per kW of contracted power
- contributions and excise duty per kWh
- VAT on all of it

Monthly amounts are spread evenly over the month's 15-minute intervals, so
each hour carries its share.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import cache
from typing import Any

from .tariffs import TIME_ZONE, is_high_tariff, time_block

SCHEMA_VERSION = 1
QUARTER = timedelta(minutes=15)
PER_KWH_LEVIES = ("efficiency", "market_operator", "excise")


class PriceListError(ValueError):
    """prices.json is not usable."""


@dataclass(frozen=True)
class SupplierPrice:
    """What a supplier charges, without VAT."""

    valid_from: date
    et: float
    vt: float
    mt: float
    surcharge: float = 0.0  # EUR per kWh
    monthly_fee: float = 0.0  # EUR per month

    def energy(self, start: datetime, two_tariff: bool) -> float:
        """EUR per kWh for an interval starting then (local time)."""
        if not two_tariff:
            return self.et
        return self.vt if is_high_tariff(start) else self.mt


@dataclass(frozen=True)
class RegulatedPrice:
    """Network charge, contributions and taxes, without VAT."""

    valid_from: date
    vat: float
    network_energy: tuple[float, ...]  # EUR per kWh, by block
    network_power: tuple[float, ...]  # EUR per kW per month, by block
    ove_spte: tuple[float, ...]  # EUR per kW per month, by block
    per_kwh: float  # contributions and excise duty, EUR per kWh

    def monthly(self, power: list[float]) -> float:
        """Network and OVE/SPTE charges for contracted power, per month."""
        return sum(
            (self.network_power[i] + self.ove_spte[i]) * power[i] for i in range(5)
        )


@dataclass(frozen=True)
class Plan:
    """A supplier's price list, as it changed over time."""

    id: str
    supplier: str
    name: str
    prices: tuple[SupplierPrice, ...]
    last_seen: date | None = None

    @property
    def label(self) -> str:
        return f"{self.supplier}: {self.name}"


def _date(value: Any) -> date:
    return date.fromisoformat(str(value))


def _floats(values: Any, count: int = 5) -> tuple[float, ...]:
    result = tuple(float(v) for v in values)
    if len(result) != count:
        raise PriceListError(f"expected {count} values, got {len(result)}")
    return result


def _on(periods: tuple, day: date):
    """The period in effect on a day; the earliest one before any."""
    current = periods[0]
    for period in periods:
        if period.valid_from <= day:
            current = period
    return current


class PriceList:
    """The contents of prices.json."""

    def __init__(self, data: dict) -> None:
        try:
            if data.get("version") != SCHEMA_VERSION:
                raise PriceListError(f"unknown version {data.get('version')}")
            self.updated = _date(data["updated"])
            self.regulated = tuple(
                sorted(
                    (
                        RegulatedPrice(
                            valid_from=_date(r["valid_from"]),
                            vat=float(r["vat"]),
                            network_energy=_floats(r["network_energy"]),
                            network_power=_floats(r["network_power"]),
                            ove_spte=_floats(r["ove_spte"]),
                            per_kwh=sum(float(r[k]) for k in PER_KWH_LEVIES),
                        )
                        for r in data["regulated"]
                    ),
                    key=lambda r: r.valid_from,
                )
            )
            plans = {}
            for plan in data["plans"]:
                prices = tuple(
                    sorted(
                        (_supplier_price(p) for p in plan["prices"]),
                        key=lambda p: p.valid_from,
                    )
                )
                if prices:
                    plans[plan["id"]] = Plan(
                        id=str(plan["id"]),
                        supplier=str(plan["supplier"]),
                        name=str(plan["name"]),
                        prices=prices,
                        last_seen=(
                            _date(plan["last_seen"]) if plan.get("last_seen") else None
                        ),
                    )
        except (KeyError, TypeError, ValueError) as err:
            raise PriceListError(f"invalid price list: {err!r}") from err
        if not self.regulated:
            raise PriceListError("no network charges in the price list")
        self.plans = plans

    def regulated_on(self, day: date) -> RegulatedPrice:
        return _on(self.regulated, day)


def _supplier_price(data: dict) -> SupplierPrice:
    return SupplierPrice(
        valid_from=_date(data["valid_from"]),
        et=float(data["et"]),
        vt=float(data["vt"]),
        mt=float(data["mt"]),
        surcharge=float(data.get("surcharge", 0.0)),
        monthly_fee=float(data.get("monthly_fee", 0.0)),
    )


@dataclass(frozen=True)
class CostSettings:
    """How the user is billed: their prices and tariff."""

    price_list: PriceList
    supplier_prices: tuple[SupplierPrice, ...]
    two_tariff: bool = True
    label: str = ""

    def supplier_on(self, day: date) -> SupplierPrice:
        return _on(self.supplier_prices, day)


@cache
def quarters_in_month(year: int, month: int) -> int:
    """15-minute intervals in a local month (DST months have 4 more or less)."""
    start = datetime(year, month, 1, tzinfo=TIME_ZONE)
    end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=TIME_ZONE)
    return int(
        (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)) / QUARTER
    )


def quarter_cost(
    kwh: float,
    start: datetime,
    costs: CostSettings,
    contracted_power: list[float],
) -> float:
    """Cost in EUR, with VAT, of one 15-minute interval starting then.

    start is local time; contracted_power is kW in blocks 1 to 5.
    """
    day = start.date()
    supplier = costs.supplier_on(day)
    regulated = costs.price_list.regulated_on(day)
    per_kwh = (
        supplier.energy(start, costs.two_tariff)
        + supplier.surcharge
        + regulated.network_energy[time_block(start) - 1]
        + regulated.per_kwh
    )
    monthly = supplier.monthly_fee + regulated.monthly(contracted_power)
    share = monthly / quarters_in_month(start.year, start.month)
    return (kwh * per_kwh + share) * (1 + regulated.vat)


def hourly_costs(
    readings: Iterable[dict],
    costs: CostSettings,
    contracted_power: Callable[[date], list[float]],
) -> dict[datetime, tuple[float, int]]:
    """Cost per UTC hour of 15-minute readings, like hourly.hourly_totals.

    Returns {hour start (UTC): (EUR, number of intervals)}.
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
    for end, kwh in by_end.items():
        start = end - QUARTER
        local = start.astimezone(TIME_ZONE)
        cost = quarter_cost(kwh, local, costs, contracted_power(local.date()))
        hour = start.replace(minute=0, second=0, microsecond=0)
        total, count = hours.get(hour, (0.0, 0))
        hours[hour] = (total + cost, count + 1)
    return hours
