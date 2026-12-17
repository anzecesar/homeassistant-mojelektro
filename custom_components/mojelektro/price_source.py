"""Load the price list: the copy in this release, or a newer one from GitHub.

Supplier prices change a few times a year. The list in the repository is
kept up to date (scripts/seed_prices.py), and fetched once a day so a price
change doesn't need a new release. If GitHub can't be reached, the newest
list already loaded, or the one shipped with the integration, is used.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import (
    CONF_MONTHLY_FEE,
    CONF_PLAN,
    CONF_PRICE_ET,
    CONF_PRICE_MT,
    CONF_PRICE_VT,
    CONF_TWO_TARIFF,
    DOMAIN,
    PLAN_MANUAL,
    PLAN_NONE,
    PRICES_REFRESH_HOURS,
    PRICES_URL,
)
from .prices import CostSettings, PriceList, PriceListError, SupplierPrice

_LOGGER = logging.getLogger(__name__)

BUNDLED = Path(__file__).parent / "prices.json"
DATA_KEY = f"{DOMAIN}_prices"
FETCH_TIMEOUT = 15


@dataclass
class _Loaded:
    price_list: PriceList
    source: str
    checked_at: datetime | None = None


def _read_bundled() -> PriceList:
    return PriceList(json.loads(BUNDLED.read_text(encoding="utf-8")))


async def _async_fetch(hass: HomeAssistant) -> PriceList:
    session = async_get_clientsession(hass)
    async with asyncio.timeout(FETCH_TIMEOUT):
        response = await session.get(PRICES_URL)
        response.raise_for_status()
        # raw.githubusercontent.com serves text/plain
        return PriceList(await response.json(content_type=None))


async def async_get_price_list(hass: HomeAssistant) -> tuple[PriceList, str]:
    """Return the newest price list and where it came from."""
    loaded: _Loaded | None = hass.data.get(DATA_KEY)
    if loaded is None:
        bundled = await hass.async_add_executor_job(_read_bundled)
        loaded = hass.data[DATA_KEY] = _Loaded(bundled, "bundled")

    now = dt_util.utcnow()
    if loaded.checked_at and now - loaded.checked_at < timedelta(
        hours=PRICES_REFRESH_HOURS
    ):
        return loaded.price_list, loaded.source

    loaded.checked_at = now
    try:
        remote = await _async_fetch(hass)
    except (aiohttp.ClientError, TimeoutError, ValueError, PriceListError) as err:
        _LOGGER.debug(
            "Could not update the price list, using %s: %s", loaded.source, err
        )
    else:
        if remote.updated >= loaded.price_list.updated:
            loaded.price_list = remote
            loaded.source = PRICES_URL
    return loaded.price_list, loaded.source


async def async_cost_settings(
    hass: HomeAssistant, options: Mapping[str, Any]
) -> CostSettings | None:
    """The user's prices from the entry options; None without cost tracking."""
    plan_id = options.get(CONF_PLAN, PLAN_NONE)
    if plan_id == PLAN_NONE:
        return None
    try:
        price_list, _ = await async_get_price_list(hass)
    except (OSError, PriceListError) as err:
        _LOGGER.error("Cost tracking is off: the price list can't be read: %s", err)
        return None
    two_tariff = bool(options.get(CONF_TWO_TARIFF, True))

    if plan_id == PLAN_MANUAL:
        prices = (
            SupplierPrice(
                valid_from=date.min,
                et=float(options.get(CONF_PRICE_ET, options.get(CONF_PRICE_VT, 0))),
                vt=float(options.get(CONF_PRICE_VT, 0)),
                mt=float(options.get(CONF_PRICE_MT, 0)),
                monthly_fee=float(options.get(CONF_MONTHLY_FEE, 0)),
            ),
        )
        return CostSettings(price_list, prices, two_tariff, "Own prices")

    plan = price_list.plans.get(plan_id)
    if plan is None:
        _LOGGER.warning(
            "Cost tracking is off: plan %s is not in the price list; "
            "choose another in the integration's options",
            plan_id,
        )
        return None
    return CostSettings(price_list, plan.prices, two_tariff, plan.label)
