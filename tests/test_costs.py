"""Tests for the electricity cost statistics."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.elering_metering.api import AccountingInterval, parse_datetime
from custom_components.elering_metering.const import PRICE_API_URL
from custom_components.elering_metering.coordinator import (
    COST,
    QUANTITIES_BY_KEY,
    statistic_id,
)
from custom_components.elering_metering.prices import (
    Tariff,
    _good_friday,
    async_get_prices,
    hourly_costs,
    is_day_rate,
)

from .conftest import EIC_ELECTRICITY, EIC_GAS, FakeEstfeed
from .test_init import AVAILABLE_UNTIL, NOW, _refresh

COST_ID = statistic_id(EIC_ELECTRICITY, COST)
CONSUMPTION_ID = statistic_id(EIC_ELECTRICITY, QUANTITIES_BY_KEY["consumption"])
# 100 EUR/MWh on average + 5 c/kWh of fees, + 20% VAT = 0.18 EUR/kWh.
OPTIONS = {
    "track_costs": True,
    "margin": 1.0,
    "network_day": 3.0,
    "network_night": 3.0,
    "other_fees": 1.0,
    "monthly_fee": 0.0,
    "vat": 20.0,
}
HOUR_COST = 0.18


class FakePrices:
    """Serves quarter-hour prices of 70, 90, 110 and 130 EUR/MWh."""

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Register the endpoint."""
        self.status = 200
        self.requests: list[tuple[datetime, datetime]] = []
        aioclient_mock.get(PRICE_API_URL, side_effect=self._respond)

    async def _respond(
        self, method: str, url: URL, data: object
    ) -> AiohttpClientMockResponse:
        start = parse_datetime(url.query["start"])
        end = parse_datetime(url.query["end"])
        assert start is not None and end is not None
        self.requests.append((start, end))
        rows = []
        time = start
        while time <= end:  # The end is inclusive, like in the real API.
            price = 70 + 20 * (time.minute // 15)
            rows.append({"timestamp": int(time.timestamp()), "price": price})
            time += timedelta(minutes=15)
        return AiohttpClientMockResponse(
            method, url, status=self.status, json={"data": {"ee": rows}}
        )


async def _rows(hass: HomeAssistant, stat_id: str) -> list:
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        NOW - timedelta(days=130),
        None,
        {stat_id},
        "hour",
        None,
        {"sum", "state"},
    )
    return stats.get(stat_id, [])


async def _assert_complete(hass: HomeAssistant) -> None:
    """Every consumption hour has its cost and the sums have no gaps."""
    costs, consumption = await _rows(hass, COST_ID), await _rows(hass, CONSUMPTION_ID)
    assert consumption
    assert [r["start"] for r in costs] == [r["start"] for r in consumption]
    assert [r["state"] for r in costs] == pytest.approx([HOUR_COST] * len(costs))
    assert [r["sum"] for r in costs] == pytest.approx(
        [HOUR_COST * n for n in range(1, len(costs) + 1)]
    )


async def _setup(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry
) -> None:
    await hass.config.async_set_time_zone("Europe/Tallinn")
    freezer.move_to(NOW)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_enable_costs_with_existing_history(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Enabling costs backfills them without changing the consumption."""
    fake = FakeEstfeed(AVAILABLE_UNTIL)
    fake.register(aioclient_mock)
    prices = FakePrices(aioclient_mock)
    await _setup(hass, freezer, config_entry)
    for _ in range(2):
        await _refresh(hass, freezer, timedelta(seconds=31))
    before = await _rows(hass, CONSUMPTION_ID)
    assert before
    assert not prices.requests
    assert not await _rows(hass, COST_ID)

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], OPTIONS
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert config_entry.options == OPTIONS
    for _ in range(3):
        await _refresh(hass, freezer, timedelta(seconds=31))

    await _assert_complete(hass)
    assert await _rows(hass, CONSUMPTION_ID) == before
    # Gas has no electricity cost.
    assert not await _rows(hass, statistic_id(EIC_GAS, COST))

    # Regular updates only fetch prices for the re-imported hours.
    prices.requests.clear()
    fake.available_until += timedelta(hours=1)
    await _refresh(hass, freezer, timedelta(hours=1))
    assert [end - start for start, end in prices.requests] == [timedelta(hours=49)]
    await _assert_complete(hass)


@pytest.mark.parametrize("fail_after", [0, 1, 2])
async def test_price_outage(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fail_after: int,
) -> None:
    """Consumption is imported without prices and costs catch up later."""
    fake = FakeEstfeed(AVAILABLE_UNTIL)
    fake.register(aioclient_mock)
    prices = FakePrices(aioclient_mock)
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options=OPTIONS)
    await _setup(hass, freezer, config_entry)
    for _ in range(fail_after):
        await _refresh(hass, freezer, timedelta(seconds=31))

    prices.status = 503
    fake.available_until += timedelta(hours=1)
    await _refresh(hass, freezer, timedelta(hours=1))
    assert config_entry.runtime_data.last_update_success
    assert await _rows(hass, CONSUMPTION_ID)
    assert len(await _rows(hass, COST_ID)) < len(await _rows(hass, CONSUMPTION_ID))
    # Not retried every 30 seconds.
    assert config_entry.runtime_data.update_interval == timedelta(hours=1)

    prices.status = 200
    for _ in range(4):
        await _refresh(hass, freezer, timedelta(hours=1))
    await _assert_complete(hass)
    assert (await _rows(hass, COST_ID))[-1]["start"] == AVAILABLE_UNTIL.timestamp()


async def test_energy_dashboard_accepts_costs(
    hass: HomeAssistant,
    hass_ws_client,
    freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The cost statistic is valid as the total costs of the grid source."""
    real_now = dt_util.utcnow()
    FakeEstfeed(AVAILABLE_UNTIL).register(aioclient_mock)
    FakePrices(aioclient_mock)
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options=OPTIONS)
    await _setup(hass, freezer, config_entry)
    for _ in range(2):
        await _refresh(hass, freezer, timedelta(seconds=31))
    assert await async_setup_component(hass, "energy", {})
    freezer.move_to(real_now + timedelta(seconds=1))
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "energy/save_prefs",
            "energy_sources": [
                {
                    "type": "grid",
                    "stat_energy_from": CONSUMPTION_ID,
                    "stat_cost": COST_ID,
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
    assert msg["result"]["energy_sources"] == [[]]


async def test_hourly_prices_are_expanded(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Hourly prices before October 2025 apply to all quarters."""
    # The hour of the switch, with prices as published by Elering.
    start = datetime(2025, 9, 30, 21, tzinfo=UTC)
    published = [(0, 41.57), (60, 98.95), (75, 89.44), (90, 81.79), (105, 80.92)]
    aioclient_mock.get(
        PRICE_API_URL,
        json={
            "data": {
                "ee": [
                    {
                        "timestamp": int((start + timedelta(minutes=m)).timestamp()),
                        "price": p,
                    }
                    for m, p in [*published, (120, 1.0)]
                ]
            }
        },
    )
    session = async_get_clientsession(hass)
    prices = await async_get_prices(session, start, start + timedelta(hours=2))
    assert list(dict(sorted(prices.items())).values()) == [
        *[41.57] * 4,
        98.95,
        89.44,
        81.79,
        80.92,
    ]


def test_hourly_costs() -> None:
    """Quarters are priced separately, hours by average; gaps are left out."""
    start = datetime(2026, 10, 14, 8, tzinfo=UTC)
    quarter = timedelta(minutes=15)
    prices = {start + n * quarter: p for n, p in enumerate((100, 200, 300, -400))}
    tariff = Tariff(vat=0)
    quarters = [
        AccountingInterval(start + n * quarter, consumption_kwh=kwh, duration=quarter)
        for n, kwh in enumerate((1, 0, 0, 2))
    ]
    assert hourly_costs(quarters, prices, tariff) == [(start, pytest.approx(0.1 - 0.8))]
    hour = AccountingInterval(start, consumption_kwh=2)
    assert hourly_costs([hour], prices, tariff) == [(start, pytest.approx(0.1))]
    del prices[start + quarter]
    assert hourly_costs(quarters, prices, tariff) == []


@pytest.mark.parametrize(
    ("local", "day_rate"),
    [
        ("2026-10-14T06:59:00+03:00", False),
        ("2026-10-14T07:00:00+03:00", True),
        ("2026-10-14T21:59:00+03:00", True),
        ("2026-10-14T22:00:00+03:00", False),
        ("2026-12-14T07:00:00+02:00", True),
        ("2026-10-17T12:00:00+03:00", False),  # Saturday
        ("2026-02-24T12:00:00+02:00", False),  # Independence Day
        ("2026-04-03T12:00:00+03:00", False),  # Good Friday
    ],
)
def test_day_rate(local: str, day_rate: bool) -> None:
    """The day rate applies on working days in local time."""
    assert is_day_rate(datetime.fromisoformat(local)) is day_rate


def test_good_friday() -> None:
    """Known dates of Good Friday."""
    assert [_good_friday(y) for y in (2023, 2024, 2025, 2027)] == [
        date(2023, 4, 7),
        date(2024, 3, 29),
        date(2025, 4, 18),
        date(2027, 3, 26),
    ]


@pytest.mark.parametrize(("month", "hours"), [(3, 743), (10, 745), (11, 720)])
async def test_monthly_fee(hass: HomeAssistant, month: int, hours: int) -> None:
    """The hours of a local month add up to the monthly fee plus VAT."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, month, 1)))
    readings = [
        AccountingInterval(start + timedelta(hours=n), consumption_kwh=0)
        for n in range(hours)
    ]
    quarters = range(hours * 4)
    prices = {start + n * timedelta(minutes=15): 100.0 for n in quarters}
    costs = hourly_costs(readings, prices, Tariff(monthly_fee=10, vat=20))
    assert dt_util.as_local(costs[-1][0]).month == month
    assert dt_util.as_local(costs[-1][0] + timedelta(hours=1)).month == month + 1
    assert sum(cost for _, cost in costs) == pytest.approx(12)
