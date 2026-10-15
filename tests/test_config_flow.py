"""Tests for the Elering metering config flow."""

from __future__ import annotations

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.elering_metering.const import (
    CONF_BACKFILL_DAYS,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_METERING_POINTS,
    DOMAIN,
    TOKEN_URL,
)

from .conftest import EIC_ELECTRICITY, METERING_POINTS_URL, FakeEstfeed

USER_INPUT = {
    CONF_CLIENT_ID: " client-id ",
    CONF_CLIENT_SECRET: "secret",
    CONF_BACKFILL_DAYS: 30,
}


async def test_user_flow(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The user enters credentials and picks metering points."""
    FakeEstfeed(dt_util.utcnow()).register(aioclient_mock)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "metering_points"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_METERING_POINTS: []}
    )
    assert result["errors"] == {"base": "no_metering_points_selected"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_METERING_POINTS: [EIC_ELECTRICITY]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "client-id"
    assert result["data"] == {
        CONF_CLIENT_ID: "client-id",
        CONF_CLIENT_SECRET: "secret",
        CONF_BACKFILL_DAYS: 30,
        CONF_METERING_POINTS: {EIC_ELECTRICITY: "ELECTRICITY"},
    }


async def test_invalid_auth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Rejected credentials show an error."""
    aioclient_mock.post(TOKEN_URL, status=401, json={"error": "invalid_client"})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=USER_INPUT
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_no_metering_points(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An API key without metering points shows an error."""
    aioclient_mock.post(TOKEN_URL, json={"access_token": "t", "expires_in": 300})
    aioclient_mock.get(METERING_POINTS_URL, json=[])

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=USER_INPUT
    )
    assert result["errors"] == {"base": "no_metering_points"}


async def test_already_configured(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The same API key cannot be added twice."""
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=USER_INPUT
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Reauth replaces the credentials."""
    config_entry.add_to_hass(hass)
    FakeEstfeed(dt_util.utcnow()).register(aioclient_mock)

    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CLIENT_ID: "new-id", CONF_CLIENT_SECRET: "new-secret"},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.unique_id == "new-id"
    assert config_entry.data[CONF_CLIENT_SECRET] == "new-secret"
