"""The imported statistics work with the Energy dashboard backend."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.elering_metering.coordinator import (
    QUANTITIES_BY_KEY,
    statistic_id,
)

from .conftest import EIC_ELECTRICITY, FakeEstfeed
from .test_init import AVAILABLE_UNTIL, NOW, _refresh


async def test_energy_dashboard(
    hass: HomeAssistant,
    hass_ws_client,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Configure the statistics as a grid source and query them like the UI."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    # The websocket access token is issued at the real time; return to it
    # after importing so the token is valid.
    real_now = dt_util.utcnow()
    freezer.move_to(NOW)
    FakeEstfeed(AVAILABLE_UNTIL).register(aioclient_mock)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await _refresh(hass, freezer, timedelta(seconds=31))
    await _refresh(hass, freezer, timedelta(seconds=31))
    assert await async_setup_component(hass, "energy", {})
    freezer.move_to(real_now + timedelta(seconds=1))

    consumption = statistic_id(EIC_ELECTRICITY, QUANTITIES_BY_KEY["consumption"])
    production = statistic_id(EIC_ELECTRICITY, QUANTITIES_BY_KEY["production"])
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {
            "type": "energy/save_prefs",
            "energy_sources": [
                {
                    "type": "grid",
                    "stat_energy_from": consumption,
                    "stat_energy_to": production,
                    "cost_adjustment_day": 0,
                }
            ],
        }
    )
    msg = await client.receive_json()
    assert msg["success"], msg

    await client.send_json_auto_id({"type": "energy/validate"})
    msg = await client.receive_json()
    assert msg["success"], msg
    issues = msg["result"]["energy_sources"]
    assert issues == [[]], issues

    for period, start in (
        ("hour", datetime(2026, 10, 13, 21, tzinfo=UTC)),
        ("day", datetime(2026, 9, 30, 21, tzinfo=UTC)),
        ("month", datetime(2025, 12, 31, 22, tzinfo=UTC)),
    ):
        await client.send_json_auto_id(
            {
                "type": "recorder/statistics_during_period",
                "start_time": start.isoformat(),
                "end_time": (NOW + timedelta(days=1)).isoformat(),
                "statistic_ids": [consumption, production],
                "period": period,
                "types": ["change"],
                "units": {"energy": "kWh"},
            }
        )
        msg = await client.receive_json()
        assert msg["success"], msg
        rows = msg["result"][consumption]
        assert rows, period
        assert all(row["change"] >= 0 for row in rows)
        if period == "hour":
            # The local day of October 14th: 24 hours of 1 kWh.
            assert len(rows) == 24
            assert all(abs(row["change"] - 1.0) < 1e-6 for row in rows)
