"""Tests for the Elering API client."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.elering_metering.api import (
    RATE_LIMIT_RETRIES,
    EleringAuthError,
    EleringClient,
    EleringConnectionError,
    EleringRateLimitError,
    format_datetime,
    split_period,
)
from custom_components.elering_metering.const import TOKEN_URL

from .conftest import (
    EIC_ELECTRICITY,
    EIC_GAS,
    METERING_DATA_URL,
    METERING_POINTS_URL,
    FakeEstfeed,
)

START = datetime(2026, 8, 1, tzinfo=UTC)


def test_split_period() -> None:
    """Long periods are split into windows of at most 31 days."""
    windows = split_period(START, START + timedelta(days=70))
    assert [(end - start).days for start, end in windows] == [31, 31, 8]
    assert windows[0][0] == START
    assert windows[-1][1] == START + timedelta(days=70)
    assert split_period(START, START) == []


def test_format_datetime() -> None:
    """Datetimes are sent as UTC with a Z suffix."""
    assert format_datetime(START) == "2026-08-01T00:00:00.000Z"
    with pytest.raises(ValueError):
        format_datetime(datetime(2026, 8, 1))


async def test_metering_data(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Metering data is fetched in windows and merged per metering point."""
    fake = FakeEstfeed(available_until=START + timedelta(days=40))
    fake.register(aioclient_mock)
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    data = await client.async_get_metering_data(
        START, START + timedelta(days=45), [EIC_ELECTRICITY, EIC_GAS]
    )

    assert len(fake.data_requests) == 2
    electricity = data[EIC_ELECTRICITY].intervals
    assert len(electricity) == 40 * 24
    assert electricity[0].period_start == START
    assert electricity[0].consumption_kwh == 1.0
    assert electricity[0].production_kwh == 0.5
    assert electricity[0].consumption_m3 is None
    assert data[EIC_GAS].intervals[0].consumption_m3 == pytest.approx(0.1)
    # Token is requested once and reused.
    token_calls = [c for c in aioclient_mock.mock_calls if str(c[1]) == TOKEN_URL]
    assert len(token_calls) == 1
    headers = aioclient_mock.mock_calls[-1][3]
    assert headers["Authorization"] == "Bearer token"


async def test_metering_points(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Metering points are parsed."""
    FakeEstfeed(available_until=START).register(aioclient_mock)
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    points = await client.async_get_metering_points(START, START + timedelta(days=1))

    assert [(p.eic, p.commodity_type) for p in points] == [
        (EIC_ELECTRICITY, "ELECTRICITY"),
        (EIC_GAS, "NATURAL_GAS"),
    ]


async def test_invalid_credentials(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A rejected token request raises an auth error."""
    aioclient_mock.post(TOKEN_URL, status=401, json={"error": "invalid_client"})
    client = EleringClient(async_get_clientsession(hass), "id", "bad")

    with pytest.raises(EleringAuthError):
        await client.async_get_metering_points(START, START + timedelta(days=1))


async def test_forbidden(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 403 from the API raises an auth error."""
    aioclient_mock.post(TOKEN_URL, json={"access_token": "t", "expires_in": 300})
    aioclient_mock.get(
        METERING_POINTS_URL, status=403, json={"message": "Forbidden", "code": "x"}
    )
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    with pytest.raises(EleringAuthError):
        await client.async_get_metering_points(START, START + timedelta(days=1))


async def test_server_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Server errors raise a connection error."""
    aioclient_mock.post(TOKEN_URL, json={"access_token": "t", "expires_in": 300})
    aioclient_mock.get(METERING_DATA_URL, status=500, text="boom")
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    with pytest.raises(EleringConnectionError):
        await client.async_get_metering_data(
            START, START + timedelta(days=1), [EIC_ELECTRICITY]
        )


RATE_LIMITED = {
    "id": "00000000-0000-0000-0000-000000000000",
    "message": "Too many requests - Rate limit exceeded (Max 1 request(s) per 5 sec)",
    "code": "TOO_MANY_REQUESTS",
    "traceId": "trace",
    "args": [],
}


async def test_rate_limited_request_is_retried(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The API reports rate limiting as HTTP 400; such requests are retried."""
    responses = [
        AiohttpClientMockResponse(
            "GET", URL(METERING_POINTS_URL), status=400, json=RATE_LIMITED
        ),
        AiohttpClientMockResponse("GET", URL(METERING_POINTS_URL), json=[]),
    ]

    async def _respond(
        method: str, url: URL, data: object
    ) -> AiohttpClientMockResponse:
        return responses.pop(0)

    aioclient_mock.post(TOKEN_URL, json={"access_token": "t", "expires_in": 300})
    aioclient_mock.get(METERING_POINTS_URL, side_effect=_respond)
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    assert (
        await client.async_get_metering_points(START, START + timedelta(days=1)) == []
    )
    assert not responses


async def test_rate_limit_retries_exhausted(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Persistent rate limiting gives up after a few retries."""
    aioclient_mock.post(TOKEN_URL, json={"access_token": "t", "expires_in": 300})
    aioclient_mock.get(METERING_POINTS_URL, status=400, json=RATE_LIMITED)
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    with pytest.raises(EleringRateLimitError):
        await client.async_get_metering_points(START, START + timedelta(days=1))
    api_calls = [c for c in aioclient_mock.mock_calls if c[0] == "GET"]
    assert len(api_calls) == 1 + RATE_LIMIT_RETRIES


async def test_rate_limit_shared_between_clients(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Clients using the same API key wait for each other's requests."""
    FakeEstfeed(available_until=START).register(aioclient_mock)
    session = async_get_clientsession(hass)
    first = EleringClient(session, "shared-id", "secret", min_request_interval=5)
    second = EleringClient(session, "shared-id", "secret", min_request_interval=5)
    other_key = EleringClient(session, "other-id", "secret", min_request_interval=5)

    with patch("custom_components.elering_metering.api.asyncio.sleep") as sleep:
        await first.async_get_metering_points(START, START + timedelta(days=1))
        sleep.assert_not_called()
        await other_key.async_get_metering_points(START, START + timedelta(days=1))
        sleep.assert_not_called()
        await second.async_get_metering_points(START, START + timedelta(days=1))
        sleep.assert_called_once()
        assert 4 < sleep.call_args.args[0] <= 5


async def test_quarter_hour_data_summed_into_hours(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Quarter-hour data is summed into hours; older hourly data fills the rest."""
    switch = START + timedelta(days=10, hours=5)
    # Data ends half way through an hour; that hour is not returned yet.
    fake = FakeEstfeed(
        available_until=START + timedelta(days=20, minutes=30),
        quarter_hour_from=switch,
    )
    fake.register(aioclient_mock)
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    data = await client.async_get_metering_data(
        START, START + timedelta(days=25), [EIC_ELECTRICITY]
    )

    resolutions = [
        (url.query["resolution"], url.query["endDateTime"])
        for url in fake.data_requests
    ]
    # Quarter-hour data first, then hourly data up to where it begins.
    assert resolutions == [
        ("fifteen_minutes", format_datetime(START + timedelta(days=25))),
        ("one_hour", format_datetime(switch)),
    ]
    intervals = data[EIC_ELECTRICITY].intervals
    assert len(intervals) == 20 * 24
    assert [i.period_start for i in intervals] == [
        START + timedelta(hours=h) for h in range(20 * 24)
    ]
    assert all(i.consumption_kwh == pytest.approx(1.0) for i in intervals)
    assert all(i.production_kwh == pytest.approx(0.5) for i in intervals)
    assert all(i.consumption_m3 is None for i in intervals)


async def test_explicit_resolution_is_not_aggregated(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An explicit resolution returns the API intervals as they are."""
    fake = FakeEstfeed(available_until=START + timedelta(hours=1))
    fake.register(aioclient_mock)
    client = EleringClient(async_get_clientsession(hass), "id", "secret")

    data = await client.async_get_metering_data(
        START, START + timedelta(days=1), [EIC_ELECTRICITY], "fifteen_minutes"
    )

    assert len(fake.data_requests) == 1
    values = [i.consumption_kwh for i in data[EIC_ELECTRICITY].intervals]
    # The rest of the day are placeholders without values.
    assert values == [0.25] * 4 + [None] * (24 * 4 - 4)
