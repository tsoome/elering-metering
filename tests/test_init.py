"""Tests for setup, sensors and statistics import."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder.statistics import (
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import json_bytes
from homeassistant.util.json import json_loads
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.elering_metering.api import parse_datetime
from custom_components.elering_metering.const import DOMAIN, TOKEN_URL
from custom_components.elering_metering.coordinator import (
    QUANTITIES_BY_KEY,
    statistic_id,
)
from custom_components.elering_metering.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import EIC_ELECTRICITY, EIC_GAS, FakeEstfeed

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
# Readings are complete up to local (Europe/Tallinn, UTC+3) midnight.
AVAILABLE_UNTIL = datetime(2026, 10, 14, 21, 0, tzinfo=UTC)
QUARTER_HOUR_FROM = datetime(2026, 8, 20, 9, 0, tzinfo=UTC)


def _state(hass: HomeAssistant, unique_id: str):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id, unique_id
    return hass.states.get(entity_id)


async def _refresh(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    # Scheduled refreshes run as background tasks, which async_block_till_done
    # does not wait for by default. The next refresh is only scheduled once the
    # current one is done, so it must finish before time moves on again.
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def test_setup_and_statistics(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Sensors summarize recent data and history is imported as statistics."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    freezer.move_to(NOW)
    # History crosses the switch from hourly to 15 minute metering.
    fake = FakeEstfeed(AVAILABLE_UNTIL, quarter_hour_from=QUARTER_HOUR_FROM)
    fake.register(aioclient_mock)

    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED

    state = _state(hass, f"{EIC_ELECTRICITY}_consumption_last_day")
    assert float(state.state) == 24.0
    assert state.attributes["date"] == "2026-10-14"
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert float(_state(hass, f"{EIC_ELECTRICITY}_production_last_day").state) == 12.0
    # October 1st - 14th.
    assert float(_state(hass, f"{EIC_ELECTRICITY}_consumption_this_month").state) == (
        14 * 24
    )
    gas = _state(hass, f"{EIC_GAS}_consumption_volume_last_day")
    assert float(gas.state) == 2.4
    assert gas.attributes["unit_of_measurement"] == "m³"
    latest = _state(hass, f"{EIC_ELECTRICITY}_latest_reading")
    assert latest.state == "2026-10-14T20:00:00+00:00"
    # Gas production is never reported, so no sensor is created for it.
    assert (
        er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{EIC_GAS}_production_volume_last_day"
        )
        is None
    )

    # The first refresh only fetches recent data. Follow-up refreshes import the
    # 120 day history in chunks.
    first_requests = len(fake.data_requests)
    await _refresh(hass, freezer, timedelta(seconds=31))
    await _refresh(hass, freezer, timedelta(seconds=31))
    assert len(fake.data_requests) > first_requests

    expected_hours = (
        int((AVAILABLE_UNTIL - (NOW - timedelta(days=120))).total_seconds()) // 3600
    )
    consumption_id = statistic_id(EIC_ELECTRICITY, QUANTITIES_BY_KEY["consumption"])
    last = await hass.async_add_executor_job(
        get_last_statistics, hass, 1, consumption_id, True, {"sum", "state"}
    )
    row = last[consumption_id][0]
    assert row["start"] == (AVAILABLE_UNTIL - timedelta(hours=1)).timestamp()
    assert row["sum"] == pytest.approx(expected_hours)

    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        NOW - timedelta(days=121),
        NOW,
        {consumption_id},
        "hour",
        None,
        {"sum"},
    )
    rows = stats[consumption_id]
    assert len(rows) == expected_hours
    # Cumulative sum has no gaps between backfill chunks.
    assert [r["sum"] for r in rows] == pytest.approx(list(range(1, expected_hours + 1)))

    gas_id = statistic_id(EIC_GAS, QUANTITIES_BY_KEY["consumption_volume"])
    last = await hass.async_add_executor_job(
        get_last_statistics, hass, 1, gas_id, True, {"sum"}
    )
    assert round(last[gas_id][0]["sum"], 3) == round(expected_hours * 0.1, 3)

    # Once caught up, a new hour of data is appended to the statistics.
    fake.available_until += timedelta(hours=1)
    requests = len(fake.data_requests)
    await _refresh(hass, freezer, timedelta(hours=1))
    assert len(fake.data_requests) == requests + 1
    last = await hass.async_add_executor_job(
        get_last_statistics, hass, 1, consumption_id, True, {"sum"}
    )
    assert last[consumption_id][0]["sum"] == pytest.approx(expected_hours + 1)

    # Elering corrects (doubles) the last 10 imported hours; the next update
    # re-imports them and keeps the cumulative sum consistent.
    fake.correction_from = AVAILABLE_UNTIL - timedelta(hours=9)
    fake.correction = 2.0
    fake.available_until += timedelta(hours=1)
    await _refresh(hass, freezer, timedelta(hours=1))
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        AVAILABLE_UNTIL - timedelta(hours=10),
        NOW + timedelta(days=1),
        {consumption_id},
        "hour",
        None,
        {"sum", "state"},
    )
    rows = stats[consumption_id]
    # Untouched hour before the corrected ones, then 11 doubled hours.
    assert rows[0]["sum"] == pytest.approx(expected_hours - 9)
    assert [r["state"] for r in rows] == pytest.approx([1.0] + [2.0] * 11)
    assert [r["sum"] for r in rows] == pytest.approx(
        [expected_hours - 9 + 2 * n for n in range(12)]
    )


async def test_auth_failure_starts_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Rejected credentials start a reauth flow."""
    aioclient_mock.post(TOKEN_URL, status=401, json={"error": "invalid_client"})
    config_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_diagnostics(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Diagnostics show the fetched data with credentials redacted."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    freezer.move_to(NOW)
    FakeEstfeed(AVAILABLE_UNTIL).register(aioclient_mock)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # Import statistics: 120 days of history in two chunks.
    await _refresh(hass, freezer, timedelta(seconds=31))
    await _refresh(hass, freezer, timedelta(seconds=31))

    result = await async_get_config_entry_diagnostics(hass, config_entry)
    # Must be serializable the way the diagnostics download does it.
    result = json_loads(json_bytes(result))

    assert result["entry"]["data"]["client_secret"] == "**REDACTED**"
    assert result["entry"]["data"]["client_id"] == "**REDACTED**"
    assert result["entry"]["unique_id"] == "**REDACTED**"
    assert result["coordinator"]["last_update_success"] is True
    fetched = result["coordinator"]["last_fetch"]["points"][EIC_ELECTRICITY]
    assert fetched["recent"]["last"] == "2026-10-14T20:00:00+00:00"
    # Raw sample shows the API's quarter-hour values.
    assert fetched["raw_sample"][-1]["consumptionKwh"] == 0.25
    point = result["data"][EIC_ELECTRICITY]
    assert point["quantities"]["consumption"]["last_day"] == 24
    assert point["quantities"]["consumption"]["last_day_date"] == "2026-10-14"
    consumption = result["statistics"][
        statistic_id(EIC_ELECTRICITY, QUANTITIES_BY_KEY["consumption"])
    ]
    assert consumption["first"] == "2026-06-17T12:00:00+00:00"
    assert consumption["last"] == "2026-10-14T20:00:00+00:00"
    assert consumption["missing_hours"] == 0
    assert consumption["last_rows"][-1]["state"] == pytest.approx(1.0)
    assert consumption["last_rows"][-1]["sum"] == pytest.approx(consumption["hours"])
    response = result["coordinator"]["recent_api_responses"][-1]
    assert response["requested"] == [EIC_ELECTRICITY, EIC_GAS]
    assert response["returned"][0]["eic"] == EIC_ELECTRICITY
    assert response["returned"][0]["intervals"] > 0
    assert response["returned"][0]["fields"] == [
        "consumptionKwh",
        "periodStart",
        "productionKwh",
    ]


async def test_backfill_starts_at_access_period(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """History is not requested before the API key's access period."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    freezer.move_to(NOW)
    access_from = NOW - timedelta(days=20)
    fake = FakeEstfeed(AVAILABLE_UNTIL, access_from=access_from)
    fake.register(aioclient_mock)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await _refresh(hass, freezer, timedelta(seconds=31))

    starts = [parse_datetime(url.query["startDateTime"]) for url in fake.data_requests]
    # The first refresh fetches the current month; statistics then start at
    # the access date instead of 120 days back.
    assert min(starts) == access_from
    consumption_id = statistic_id(EIC_ELECTRICITY, QUANTITIES_BY_KEY["consumption"])
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        NOW - timedelta(days=121),
        NOW,
        {consumption_id},
        "hour",
        None,
        {"sum"},
    )
    assert stats[consumption_id][0]["start"] == access_from.timestamp()
