"""Tests for setting up, re-authenticating and reconfiguring."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mojelektro.const import (
    CONF_DECIMAL,
    CONF_METER_ID,
    CONF_TOKEN,
    DOMAIN,
)

from .conftest import METER_ID, TOKEN, FakeMojElektro


@pytest.fixture(autouse=True)
def mock_setup_entry():
    """Don't set up the integration itself after a flow finishes."""
    with patch(
        "custom_components.mojelektro.async_setup_entry", AsyncMock(return_value=True)
    ) as mock:
        yield mock


async def test_user_flow(hass: HomeAssistant, fake_api: FakeMojElektro) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID, CONF_DECIMAL: 2},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID, CONF_DECIMAL: 2}
    assert result["result"].unique_id == METER_ID


@pytest.mark.parametrize(("status", "error"), [(401, "invalid_auth"), (503, "cannot_connect")])
async def test_user_flow_errors(
    hass: HomeAssistant, fake_api: FakeMojElektro, status: int, error: str
) -> None:
    fake_api.status = status
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: "bad", CONF_METER_ID: METER_ID}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    # Fixing the problem lets the user finish
    fake_api.status = 200
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_already_configured(
    hass: HomeAssistant, fake_api: FakeMojElektro
) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id=METER_ID, data={CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID}
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: TOKEN, CONF_METER_ID: METER_ID}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth(
    hass: HomeAssistant, fake_api: FakeMojElektro, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["meter_id"] == METER_ID

    fake_api.status = 401
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: "still-bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    fake_api.status = 200
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: "new-token"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data == {CONF_TOKEN: "new-token", CONF_METER_ID: METER_ID}


async def test_reconfigure(
    hass: HomeAssistant, fake_api: FakeMojElektro, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: "new-token", CONF_DECIMAL: 1}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data == {
        CONF_TOKEN: "new-token",
        CONF_METER_ID: METER_ID,
        CONF_DECIMAL: 1,
    }
