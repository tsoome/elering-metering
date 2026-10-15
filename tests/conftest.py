"""Fixtures for Elering metering tests."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from homeassistant.components.recorder import Recorder
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.elering_metering.api import format_datetime, parse_datetime
from custom_components.elering_metering.const import (
    API_BASE_URL,
    CONF_BACKFILL_DAYS,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_METERING_POINTS,
    DOMAIN,
    TOKEN_URL,
)

EIC_ELECTRICITY = "38ZEE-00000001-A"
EIC_GAS = "38ZGS-00000002-B"
POINTS = {EIC_ELECTRICITY: "ELECTRICITY", EIC_GAS: "NATURAL_GAS"}

# Default for FakeEstfeed: quarter-hour data for all periods.
ALWAYS = datetime.min.replace(tzinfo=UTC)

METERING_DATA_URL = f"{API_BASE_URL}/api/public/v1/metering-data"
METERING_POINTS_URL = f"{API_BASE_URL}/api/public/v1/metering-point-eics"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_mock: Recorder, enable_custom_integrations: None
) -> None:
    """Enable custom integrations; the recorder is a dependency so set it up first."""


@pytest.fixture(autouse=True)
def no_rate_limit() -> Generator[None]:
    """Do not wait between API requests in tests."""
    with (
        patch("custom_components.elering_metering.api.MIN_REQUEST_INTERVAL", 0),
        patch.dict("custom_components.elering_metering.api._last_request", clear=True),
    ):
        yield


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """Return a configured entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="client-id",
        title="Elering metering",
        data={
            CONF_CLIENT_ID: "client-id",
            CONF_CLIENT_SECRET: "secret",
            CONF_BACKFILL_DAYS: 120,
            CONF_METERING_POINTS: POINTS,
        },
    )


class FakeEstfeed:
    """Serves synthetic data that is available up to `available_until`.

    Mimics a meter that switched to 15 minute metering at `quarter_hour_from`:
    before it only hourly data exists, after it only quarter-hour data (hourly
    requests return no intervals). Like the real API, intervals without data
    yet are returned as placeholders that only have a periodStart.

    Electricity points consume 1 kWh and produce 0.5 kWh every hour, gas points
    consume 0.1 m3 (1 kWh) every hour.
    """

    def __init__(
        self,
        available_until: datetime,
        quarter_hour_from: datetime = ALWAYS,
        access_from: datetime | None = None,
    ) -> None:
        """Initialize."""
        self.available_until = available_until
        self.quarter_hour_from = quarter_hour_from
        self.access_from = access_from
        # Electricity consumption from this time on is multiplied by
        # `correction`, to simulate Elering correcting published data.
        self.correction_from: datetime | None = None
        self.correction = 1.0
        self.data_requests: list[URL] = []

    def register(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Register mock endpoints."""
        aioclient_mock.post(
            TOKEN_URL, json={"access_token": "token", "expires_in": 300}
        )
        aioclient_mock.get(
            METERING_POINTS_URL,
            json=[
                {
                    "eic": eic,
                    "commodityType": commodity,
                    "periods": [
                        {"from": format_datetime(self.access_from)}
                        if self.access_from
                        else {}
                    ],
                }
                for eic, commodity in POINTS.items()
            ],
        )
        aioclient_mock.get(METERING_DATA_URL, side_effect=self._metering_data)

    async def _metering_data(
        self, method: str, url: URL, data: object
    ) -> AiohttpClientMockResponse:
        self.data_requests.append(url)
        start = parse_datetime(url.query["startDateTime"])
        end = parse_datetime(url.query["endDateTime"])
        assert start is not None and end is not None
        assert end - start <= timedelta(days=31)
        eics = url.query.getall("meteringPointEics")
        assert len(eics) <= 10
        resolution = url.query["resolution"]
        if resolution == "fifteen_minutes":
            step, cursor = timedelta(minutes=15), max(start, self.quarter_hour_from)
            stop = end
        else:
            assert resolution == "one_hour"
            step, cursor = timedelta(hours=1), start
            stop = min(end, self.quarter_hour_from)
        share = step / timedelta(hours=1)
        result = []
        for eic in eics:
            intervals = []
            time = cursor
            while time < stop:
                if time >= self.available_until:
                    values = {}
                elif POINTS[eic] == "ELECTRICITY":
                    factor = (
                        self.correction
                        if self.correction_from and time >= self.correction_from
                        else 1.0
                    )
                    values = {
                        "consumptionKwh": share * factor,
                        "productionKwh": 0.5 * share,
                    }
                else:
                    values = {"consumptionKwh": share, "consumptionM3": 0.1 * share}
                intervals.append({"periodStart": format_datetime(time), **values})
                time += step
            result.append({"meteringPointEic": eic, "accountingIntervals": intervals})
        return AiohttpClientMockResponse(method, url, json=result)
