"""Config flow for Moj Elektro."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

try:  # Home Assistant 2026.10 and later
    import probatio as vol
except ImportError:  # pragma: no cover
    import voluptuous as vol  # type: ignore[no-redef]

from datetime import timedelta

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DECIMAL,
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
)
from .moj_elektro_api import MojElektroApi, MojElektroApiError, MojElektroAuthError
from .price_source import async_get_price_list
from .prices import Plan, PriceList, PriceListError

_LOGGER = logging.getLogger(__name__)

DECIMAL_SCHEMA = vol.All(vol.Coerce(float), vol.Range(min=0, max=10))
PRICE_SCHEMA = vol.All(vol.Coerce(float), vol.Range(min=0, max=5))
FEE_SCHEMA = vol.All(vol.Coerce(float), vol.Range(min=0, max=100))
# Plans the comparator stopped listing are offered for this long
PLAN_GRACE = timedelta(days=60)


class MojeElektroFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Moj Elektro."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> MojElektroOptionsFlow:
        """Cost tracking options."""
        return MojElektroOptionsFlow()

    async def _async_validate(self, token: str, meter_id: str) -> str | None:
        """Return an error key, or None if the token and meter ID work."""
        api = MojElektroApi(
            token, meter_id, None, async_get_clientsession(self.hass)
        )
        try:
            await api.validate_token()
        except MojElektroAuthError:
            return "invalid_auth"
        except MojElektroApiError as err:
            _LOGGER.warning("Could not reach Moj Elektro: %s", err)
            return "cannot_connect"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_METER_ID])
            self._abort_if_unique_id_configured()
            error = await self._async_validate(
                user_input[CONF_TOKEN], user_input[CONF_METER_ID]
            )
            if error is None:
                return self.async_create_entry(title="Moj Elektro", data=user_input)
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TOKEN): str,
                    vol.Required(CONF_METER_ID): str,
                    vol.Optional(CONF_DECIMAL): DECIMAL_SCHEMA,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication after the token was rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new token."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._async_validate(
                user_input[CONF_TOKEN], entry.data[CONF_METER_ID]
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_TOKEN: user_input[CONF_TOKEN]}
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={"meter_id": entry.data[CONF_METER_ID]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the token or decimal places."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._async_validate(
                user_input[CONF_TOKEN], entry.data[CONF_METER_ID]
            )
            if error is None:
                data = {
                    CONF_TOKEN: user_input[CONF_TOKEN],
                    CONF_METER_ID: entry.data[CONF_METER_ID],
                }
                if user_input.get(CONF_DECIMAL) is not None:
                    data[CONF_DECIMAL] = user_input[CONF_DECIMAL]
                return self.async_update_reload_and_abort(entry, data=data)
            errors["base"] = error

        decimal = entry.data.get(CONF_DECIMAL)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TOKEN, default=entry.data.get(CONF_TOKEN, "")
                    ): str,
                    (
                        vol.Optional(CONF_DECIMAL, default=decimal)
                        if decimal is not None
                        else vol.Optional(CONF_DECIMAL)
                    ): DECIMAL_SCHEMA,
                }
            ),
            errors=errors,
        )


def _plan_label(plan: Plan) -> str:
    """'Supplier: plan (0.1139 EUR/kWh, 1.99 EUR/month)', today's prices."""
    price = plan.prices[-1]
    for candidate in plan.prices:
        if candidate.valid_from <= dt_util.now().date():
            price = candidate
    energy = (
        f"{price.vt:.4f}"
        if price.vt == price.mt
        else f"VT {price.vt:.4f}, MT {price.mt:.4f}"
    )
    return f"{plan.label} ({energy} €/kWh, {price.monthly_fee:.2f} €/month)"


def _plan_options(price_list: PriceList, current: str) -> list[SelectOptionDict]:
    plans = [
        plan
        for plan in price_list.plans.values()
        if plan.id == current
        or plan.last_seen is None
        or plan.last_seen >= price_list.updated - PLAN_GRACE
    ]
    plans.sort(key=lambda plan: plan.label.lower())
    return [
        SelectOptionDict(value=PLAN_NONE, label="No cost tracking"),
        SelectOptionDict(value=PLAN_MANUAL, label="Enter my own prices"),
        *(SelectOptionDict(value=plan.id, label=_plan_label(plan)) for plan in plans),
    ]


class MojElektroOptionsFlow(config_entries.OptionsFlow):
    """Choose the price plan that costs are calculated with."""

    def __init__(self) -> None:
        self._choice: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a supplier's plan, own prices, or no cost tracking."""
        if user_input is not None:
            if user_input[CONF_PLAN] == PLAN_MANUAL:
                self._choice = user_input
                return await self.async_step_manual()
            return self.async_create_entry(data=user_input)

        try:
            price_list, _ = await async_get_price_list(self.hass)
        except (OSError, PriceListError) as err:
            _LOGGER.error("The price list can't be read: %s", err)
            return self.async_abort(reason="prices_unavailable")

        options = self.config_entry.options
        current = options.get(CONF_PLAN, PLAN_NONE)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PLAN, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=_plan_options(price_list, current),
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_TWO_TARIFF, default=options.get(CONF_TWO_TARIFF, True)
                    ): bool,
                }
            ),
            description_placeholders={"updated": price_list.updated.isoformat()},
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter the supplier's prices, without VAT."""
        if user_input is not None and CONF_PRICE_VT in user_input:
            return self.async_create_entry(data={**self._choice, **user_input})

        options = self.config_entry.options
        vt = options.get(CONF_PRICE_VT, 0.0)
        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PRICE_VT, default=vt): PRICE_SCHEMA,
                    vol.Required(
                        CONF_PRICE_MT, default=options.get(CONF_PRICE_MT, vt)
                    ): PRICE_SCHEMA,
                    vol.Required(
                        CONF_PRICE_ET, default=options.get(CONF_PRICE_ET, vt)
                    ): PRICE_SCHEMA,
                    vol.Required(
                        CONF_MONTHLY_FEE, default=options.get(CONF_MONTHLY_FEE, 0.0)
                    ): FEE_SCHEMA,
                }
            ),
        )
