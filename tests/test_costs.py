"""Tests for the cost statistic and the options that choose the price plan.

The integration uses tests/fixtures/prices.json here (see conftest). The
recorded meter has no contracted power in 2026, so the monthly charges are
only the supplier's fee.
"""

from datetime import date, datetime, timedelta
import json

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mojelektro.const import (
    CONF_METER_ID,
    CONF_MONTHLY_FEE,
    CONF_PLAN,
    CONF_PRICE_ET,
    CONF_PRICE_MT,
    CONF_PRICE_VT,
    CONF_TOKEN,
    CONF_TWO_TARIFF,
    DOMAIN,
    PLAN_MANUAL,
    PLAN_NONE,
    READING_TYPE_15MIN_IMPORT,
)
from custom_components.mojelektro.energy_statistics import statistic_id
from custom_components.mojelektro.tariffs import TIME_ZONE

from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from .conftest import FIXTURES, METER_ID, TOKEN, FakeMojElektro, FakePriceList
from .test_statistics import get_rows

CONSUMPTION = statistic_id(METER_ID, "consumption")
COST = statistic_id(METER_ID, "cost")
VAT = 1.22
LEVIES = 0.0008 + 0.0002 + 0.0015
DECEMBER_QUARTERS = 31 * 96


@pytest.fixture
def config_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Moj Elektro",
        data={CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID},
        options={CONF_PLAN: "test-two-rate", CONF_TWO_TARIFF: True},
    )


def hour_readings(fake_api: FakeMojElektro, start: datetime) -> list[float]:
    """The four 15-minute values of the local hour starting then."""
    values = []
    for reading in fake_api.day_readings(READING_TYPE_15MIN_IMPORT, start.date()):
        begin = datetime.fromisoformat(reading["timestamp"]) - timedelta(minutes=15)
        if begin.astimezone(TIME_ZONE).replace(minute=0) == start:
            values.append(float(reading["value"]))
    assert len(values) == 4
    return values


def expected_cost(values: list[float], per_kwh: float, monthly_fee: float):
    """Approximately: statistics are stored rounded to 6 decimals."""
    return pytest.approx(
        sum((kwh * per_kwh + monthly_fee / DECEMBER_QUARTERS) * VAT for kwh in values),
        abs=1e-6,
    )


def row_at(rows: list[dict], start: datetime) -> dict:
    timestamp = start.timestamp()
    return next(row for row in rows if row["start"] == timestamp)


async def statistic_ids(hass: HomeAssistant) -> dict[str, dict]:
    ids = await get_instance(hass).async_add_executor_job(list_statistic_ids, hass)
    return {item["statistic_id"]: item for item in ids}


async def test_no_costs_without_a_plan(
    hass: HomeAssistant, fake_api: FakeMojElektro, freezer
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID},
        options={CONF_PLAN: PLAN_NONE},
    )
    from .conftest import NOW

    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Ljubljana")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert await get_rows(hass, CONSUMPTION)
    assert COST not in await statistic_ids(hass)


async def test_costs_are_imported(
    hass: HomeAssistant, fake_api: FakeMojElektro, setup_integration
) -> None:
    consumption = await get_rows(hass, CONSUMPTION)
    rows = await get_rows(hass, COST)
    assert [r["start"] for r in rows] == [r["start"] for r in consumption]

    meta = (await statistic_ids(hass))[COST]
    assert meta["statistics_unit_of_measurement"] == "EUR"
    assert meta["unit_class"] is None
    assert meta["name"] == f"Moj Elektro {METER_ID} cost"

    # Wednesday 16 Dec, 8:00: VT, block 1, December's prices
    start = datetime(2026, 12, 16, 8, tzinfo=TIME_ZONE)
    values = hour_readings(fake_api, start)
    assert row_at(rows, start)["state"] == expected_cost(
        values, 0.12 + 0.03 + LEVIES, 3.1
    )
    # Sunday 13 Dec, 3:00: MT, block 4
    start = datetime(2026, 12, 13, 3, tzinfo=TIME_ZONE)
    values = hour_readings(fake_api, start)
    assert row_at(rows, start)["state"] == expected_cost(
        values, 0.08 + 0.018 + LEVIES, 3.1
    )

    assert rows[-1]["sum"] == pytest.approx(sum(r["state"] for r in rows))
    # about right: Dec 16 used about 10 kWh at roughly 0.17-0.18 EUR/kWh
    day = [
        r["state"]
        for r in rows
        if datetime.fromtimestamp(r["start"], TIME_ZONE).date() == date(2026, 12, 16)
    ]
    assert 1.5 < sum(day) < 2.5


async def test_status_and_diagnostics_show_costs(
    hass: HomeAssistant, setup_integration, hass_client
) -> None:
    state = hass.states.get("sensor.moj_elektro_statistics_imported_until")
    assert state.attributes["cost"] == datetime.fromisoformat(state.state)

    # hass_client after setup_integration: its access token must be issued
    # after time was moved
    data = await get_diagnostics_for_config_entry(hass, hass_client, setup_integration)
    costs = data["costs"]
    assert costs["plan"] == "test-two-rate"
    assert costs["label"] == "Test Energija d.o.o.: Two-rate plan"
    assert costs["two_tariff"] is True
    assert costs["supplier_today"]["vt"] == 0.12
    assert costs["regulated_today"]["network_energy"][0] == 0.03
    assert costs["price_list_updated"] == "2026-12-15"
    assert costs["price_list_source"] == "bundled"
    assert costs["contracted_power_today"] == [0.0] * 5
    assert data["statistics"]["series"]["cost"]["sum_eur"] > 0


async def test_newer_price_list_from_github(
    hass: HomeAssistant,
    fake_api: FakeMojElektro,
    remote_prices: FakePriceList,
    config_entry: MockConfigEntry,
    freezer,
) -> None:
    newer = json.loads((FIXTURES / "prices.json").read_text())
    newer["updated"] = "2026-12-16"
    for price in newer["plans"][0]["prices"]:
        price["vt"] = 0.5
    remote_prices.data = newer
    from .conftest import NOW

    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("Europe/Ljubljana")
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    rows = await get_rows(hass, COST)
    start = datetime(2026, 12, 16, 8, tzinfo=TIME_ZONE)
    values = hour_readings(fake_api, start)
    assert row_at(rows, start)["state"] == expected_cost(
        values, 0.5 + 0.03 + LEVIES, 3.1
    )
    assert remote_prices.requests == 1


async def test_older_price_list_from_github_is_ignored(
    hass: HomeAssistant, remote_prices: FakePriceList, setup_integration
) -> None:
    # The bundled list (2026-12-15) was used; GitHub was asked once
    assert remote_prices.requests == 1


async def test_options_show_current_plans(
    hass: HomeAssistant, setup_integration
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    assert result["type"] is FlowResultType.FORM
    schema = result["data_schema"].schema
    selector = next(v for k, v in schema.items() if k == CONF_PLAN)
    labels = {o["value"]: o["label"] for o in selector.config["options"]}
    assert list(labels) == [PLAN_NONE, PLAN_MANUAL, "test-flat", "test-two-rate"]
    assert labels["test-two-rate"] == (
        "Test Energija d.o.o.: Two-rate plan "
        "(VT 0.1200, MT 0.0800 €/kWh, 3.10 €/month)"
    )
    assert labels["test-flat"] == (
        "Druga Energija d.d.: Flat plan (0.1000 €/kWh, 0.00 €/month)"
    )
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_changing_the_plan_recalculates_costs(
    hass: HomeAssistant, fake_api: FakeMojElektro, setup_integration
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PLAN: "test-flat", CONF_TWO_TARIFF: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)

    assert setup_integration.options == {
        CONF_PLAN: "test-flat",
        CONF_TWO_TARIFF: False,
    }
    rows = await get_rows(hass, COST)
    consumption = await get_rows(hass, CONSUMPTION)
    assert len(rows) == len(consumption)
    start = datetime(2026, 12, 16, 8, tzinfo=TIME_ZONE)
    values = hour_readings(fake_api, start)
    assert row_at(rows, start)["state"] == expected_cost(
        values, 0.1 + 0.03 + LEVIES, 0.0
    )
    assert rows[-1]["sum"] == pytest.approx(sum(r["state"] for r in rows))


async def test_own_prices(
    hass: HomeAssistant, fake_api: FakeMojElektro, setup_integration
) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PLAN: PLAN_MANUAL, CONF_TWO_TARIFF: True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_PRICE_VT: 0.2,
            CONF_PRICE_MT: 0.1,
            CONF_PRICE_ET: 0.15,
            CONF_MONTHLY_FEE: 1.5,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)

    rows = await get_rows(hass, COST)
    start = datetime(2026, 12, 16, 8, tzinfo=TIME_ZONE)
    values = hour_readings(fake_api, start)
    assert row_at(rows, start)["state"] == expected_cost(
        values, 0.2 + 0.03 + LEVIES, 1.5
    )


async def test_turning_costs_off(hass: HomeAssistant, setup_integration) -> None:
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PLAN: PLAN_NONE, CONF_TWO_TARIFF: True}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await get_rows(hass, COST) == []
    assert await get_rows(hass, CONSUMPTION)
