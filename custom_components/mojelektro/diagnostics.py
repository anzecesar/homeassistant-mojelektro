"""Diagnostics for Moj Elektro: Settings > Integrations > Moj Elektro > ⋮."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util, slugify

from .const import CONF_METER_ID, CONF_PLAN, CONF_TOKEN, PLAN_NONE
from .coordinator import MojElektroCoordinator
from .energy_statistics import COST, SERIES, statistic_id
from .price_source import async_get_price_list
from .prices import PriceListError

REDACTED = "**REDACTED**"


def _summarize_blocks(blocks: list[dict] | None) -> dict[str, Any]:
    """Count and time range of the readings per reading type."""
    summary = {}
    for block in blocks or []:
        readings = block.get("intervalReadings") or []
        summary[block.get("readingType", "?")] = {
            "readings": len(readings),
            "first": readings[0].get("timestamp") if readings else None,
            "last": readings[-1].get("timestamp") if readings else None,
            "flagged": sum(1 for r in readings if r.get("readingQualities")),
        }
    return summary


def _scrub(value: Any, secrets: list[str]) -> Any:
    """Make the value JSON-friendly and remove the meter ID from any text."""
    if isinstance(value, dict):
        return {key: _scrub(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item, secrets) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, BaseException):
        value = repr(value)
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, REDACTED)
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what the integration knows about its connection and data."""
    coordinator: MojElektroCoordinator = entry.runtime_data
    api = coordinator.api
    meter_id = entry.data[CONF_METER_ID]

    statistics = {}
    keys = [key for key, _, _ in SERIES] + [COST]
    for key in keys:
        stat_id = statistic_id(meter_id, key)
        last = await get_instance(hass).async_add_executor_job(
            get_last_statistics, hass, 1, stat_id, True, {"sum"}
        )
        rows = last.get(stat_id) or []
        statistics[key] = {
            "statistic_id": stat_id,
            "imported_until": coordinator.statistics_imported_until.get(key),
            "newest_hour": (
                dt_util.utc_from_timestamp(rows[0]["start"]) if rows else None
            ),
            ("sum_eur" if key == COST else "sum_kwh"): (
                rows[0].get("sum") if rows else None
            ),
        }

    today = dt_util.now().date()
    costs = coordinator.costs
    cost_data: dict[str, Any] = {
        "plan": entry.options.get(CONF_PLAN, PLAN_NONE),
        "contracted_power_today": api.contracted_power_on(today),
    }
    try:
        price_list, price_source = await async_get_price_list(hass)
    except (OSError, PriceListError) as err:
        cost_data["price_list_error"] = err
    else:
        cost_data.update(
            price_list_updated=price_list.updated, price_list_source=price_source
        )
    if costs is not None:
        cost_data.update(
            label=costs.label,
            two_tariff=costs.two_tariff,
            supplier_today=asdict(costs.supplier_on(today)),
            regulated_today=asdict(costs.price_list.regulated_on(today)),
        )

    data = {
        "entry": async_redact_data(dict(entry.data), {CONF_TOKEN, CONF_METER_ID}),
        "sensors": {
            "last_update_success": coordinator.last_update_success,
            "last_update": coordinator.last_update_at,
            "last_exception": coordinator.last_exception,
            "values": coordinator.data,
        },
        "api": {
            "requests": api.request_count,
            "last_success": api.last_success_at,
            "last_error": api.last_error,
            "last_error_at": api.last_error_at,
            "newest_reading": api.newest_reading,
            "data_validated": api.data_validated,
            "validated_on": api.cache_date,
            "15min": _summarize_blocks((api.cache or {}).get("15")),
            "daily": _summarize_blocks((api.cache or {}).get("meter")),
        },
        "costs": cost_data,
        "statistics": {
            "last_import": coordinator.last_statistics_import,
            "error": coordinator.statistics_error,
            "series": statistics,
        },
    }
    return _scrub(data, [meter_id, slugify(meter_id)])
