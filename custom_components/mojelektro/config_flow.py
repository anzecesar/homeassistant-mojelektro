"""Config flow for Moj Elektro."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

try:  # Home Assistant 2026.10 and later
    import probatio as vol
except ImportError:  # pragma: no cover
    import voluptuous as vol  # type: ignore[no-redef]

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_DECIMAL, CONF_METER_ID, CONF_TOKEN, DOMAIN
from .moj_elektro_api import MojElektroApi, MojElektroApiError, MojElektroAuthError

_LOGGER = logging.getLogger(__name__)

DECIMAL_SCHEMA = vol.All(vol.Coerce(float), vol.Range(min=0, max=10))


class MojeElektroFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Moj Elektro."""

    VERSION = 1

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
