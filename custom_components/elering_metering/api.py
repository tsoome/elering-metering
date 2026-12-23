"""Client for the Elering Estfeed public metering data API.

API reference: https://estfeed.elering.ee/api/public/v1/swagger-ui/index.html

Authentication uses the OAuth2 client credentials flow against Elering's
Keycloak. The client ID and secret come from an API key created in the
Estfeed portal (Account settings -> API keys).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import time
from typing import Any

import aiohttp

from .const import (
    API_BASE_URL,
    MAX_EICS_PER_REQUEST,
    MAX_PERIOD,
    MIN_REQUEST_INTERVAL,
    TOKEN_URL,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)
# Renew the access token this many seconds before it actually expires.
TOKEN_EXPIRY_MARGIN = 30
# How many times a rate limited request is retried.
RATE_LIMIT_RETRIES = 3

# Time the last API response was received, per client ID. The rate limit is
# enforced per API key, so it is shared by all clients using the same key
# (e.g. the config flow and the config entry set up right after it).
_last_request: dict[str, float] = {}

RESOLUTION_15_MIN = "fifteen_minutes"
RESOLUTION_HOUR = "one_hour"
RESOLUTION_DAY = "one_day"


class EleringError(Exception):
    """Base error for the Elering API."""


class EleringAuthError(EleringError):
    """Invalid credentials or the API key lacks access."""


class EleringConnectionError(EleringError):
    """The API could not be reached or returned an unexpected response."""


class EleringRateLimitError(EleringConnectionError):
    """The API rate limit was exceeded and retries did not help."""


@dataclass(slots=True, frozen=True)
class MeteringPoint:
    """A metering point the API key has access to."""

    eic: str
    commodity_type: str
    periods: list[tuple[datetime | None, datetime | None]] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class AccountingInterval:
    """Metering values for one interval, starting at period_start (UTC)."""

    period_start: datetime
    consumption_kwh: float | None = None
    production_kwh: float | None = None
    consumption_m3: float | None = None
    production_m3: float | None = None
    duration: timedelta = timedelta(hours=1)

    @property
    def has_values(self) -> bool:
        """Return if any value is present.

        The API returns placeholder intervals without values for periods
        whose data is not available yet.
        """
        return any(getattr(self, name) is not None for name in VALUE_FIELDS)


VALUE_FIELDS = ("consumption_kwh", "production_kwh", "consumption_m3", "production_m3")
RESOLUTION_DURATIONS = {
    RESOLUTION_15_MIN: timedelta(minutes=15),
    RESOLUTION_HOUR: timedelta(hours=1),
    RESOLUTION_DAY: timedelta(days=1),
}


@dataclass(slots=True)
class MeteringData:
    """Metering data of a single metering point."""

    eic: str
    intervals: list[AccountingInterval]
    error: str | None = None
    # The readings the hourly intervals were summed from (quarter-hours or
    # hours), limited to the same complete hours.
    readings: list[AccountingInterval] = field(default_factory=list)
    # A few raw intervals as returned by the API, kept for diagnostics.
    raw_sample: list[dict[str, Any]] = field(default_factory=list)


def format_datetime(value: datetime) -> str:
    """Format a datetime the way the API expects it (ISO-8601, UTC)."""
    if value.tzinfo is None:
        raise ValueError("naive datetimes are not supported")
    return (
        value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def parse_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp returned by the API."""
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def split_period(
    start: datetime, end: datetime, max_period: timedelta = MAX_PERIOD
) -> list[tuple[datetime, datetime]]:
    """Split [start, end) into windows no longer than max_period."""
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        window_end = min(cursor + max_period, end)
        windows.append((cursor, window_end))
        cursor = window_end
    return windows


def _chunks(items: list[str], size: int) -> Iterable[list[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


class EleringClient:
    """Async client for the Estfeed public API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        client_id: str,
        client_secret: str,
        *,
        base_url: str = API_BASE_URL,
        token_url: str = TOKEN_URL,
        min_request_interval: float | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._client_id = client_id
        self._client_secret = client_secret
        self._base_url = base_url.rstrip("/")
        self._token_url = token_url
        self._min_request_interval = (
            MIN_REQUEST_INTERVAL
            if min_request_interval is None
            else min_request_interval
        )
        self._access_token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        # Serializes API calls so the documented rate limit is respected.
        self._request_lock = asyncio.Lock()
        # Summaries of the most recent metering data responses, for diagnostics.
        self.recent_responses: deque[dict[str, Any]] = deque(maxlen=6)

    async def _get_token(self) -> str:
        async with self._token_lock:
            if (
                self._access_token is not None
                and time.monotonic() < self._token_expires_at
            ):
                return self._access_token

            data = {
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            }
            try:
                async with self._session.post(
                    self._token_url, data=data, timeout=REQUEST_TIMEOUT
                ) as resp:
                    if resp.status in (400, 401, 403):
                        body = await resp.text()
                        _LOGGER.debug("Token request rejected: %s", body)
                        raise EleringAuthError("Invalid client ID or secret")
                    if resp.status != 200:
                        raise EleringConnectionError(
                            f"Token endpoint returned HTTP {resp.status}"
                        )
                    payload = await resp.json()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise EleringConnectionError(
                    f"Error fetching access token: {err}"
                ) from err

            token = payload.get("access_token")
            if not token:
                raise EleringConnectionError("Token response has no access_token")
            expires_in = int(payload.get("expires_in", 300))
            self._access_token = token
            self._token_expires_at = time.monotonic() + max(
                expires_in - TOKEN_EXPIRY_MARGIN, 0
            )
            return token

    async def _throttle(self) -> None:
        last = _last_request.get(self._client_id, 0.0)
        wait = min(
            last + self._min_request_interval - time.monotonic(),
            self._min_request_interval,
        )
        if wait > 0:
            await asyncio.sleep(wait)

    def _mark_request(self) -> None:
        _last_request[self._client_id] = time.monotonic()

    async def _get(self, path: str, params: list[tuple[str, str]]) -> Any:
        url = f"{self._base_url}{path}"
        auth_retried = False
        rate_limit_retries = 0
        async with self._request_lock:
            while True:
                token = await self._get_token()
                await self._throttle()
                try:
                    async with self._session.get(
                        url,
                        params=params,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept": "application/json",
                        },
                        timeout=REQUEST_TIMEOUT,
                    ) as resp:
                        if resp.status == 200:
                            return await resp.json()
                        message = await _error_message(resp)
                except (aiohttp.ClientError, TimeoutError) as err:
                    raise EleringConnectionError(
                        f"Error communicating with Elering: {err}"
                    ) from err
                finally:
                    self._mark_request()

                if resp.status == 401 and not auth_retried:
                    # Token may have been revoked early, get a new one.
                    auth_retried = True
                    self._access_token = None
                    continue
                if resp.status in (401, 403):
                    raise EleringAuthError(f"Access denied: {message}")
                if _is_rate_limited(resp.status, message):
                    if rate_limit_retries < RATE_LIMIT_RETRIES:
                        rate_limit_retries += 1
                        retry_after = _retry_after(resp, self._min_request_interval)
                        _LOGGER.debug(
                            "Rate limited (%s), retrying in %.1f s",
                            message,
                            retry_after,
                        )
                        await asyncio.sleep(retry_after)
                        continue
                    raise EleringRateLimitError(message)
                raise EleringConnectionError(
                    f"{path} returned HTTP {resp.status}: {message}"
                )

    async def async_get_metering_points(
        self, start: datetime, end: datetime
    ) -> list[MeteringPoint]:
        """Return metering points connected with the API key in [start, end)."""
        payload = await self._get(
            "/api/public/v1/metering-point-eics",
            [
                ("startDateTime", format_datetime(start)),
                ("endDateTime", format_datetime(end)),
            ],
        )
        if not isinstance(payload, list):
            raise EleringConnectionError("Unexpected metering point response")
        points: list[MeteringPoint] = []
        for item in payload:
            periods = [
                (parse_datetime(p.get("from")), parse_datetime(p.get("to")))
                for p in item.get("periods") or []
            ]
            points.append(
                MeteringPoint(
                    eic=item["eic"],
                    commodity_type=item.get("commodityType", ""),
                    periods=periods,
                )
            )
        return points

    async def async_get_metering_data(
        self,
        start: datetime,
        end: datetime,
        eics: list[str],
        resolution: str | None = None,
    ) -> dict[str, MeteringData]:
        """Return metering data for the given metering points.

        Without a resolution, hourly values are returned. Meters report in
        15 minute steps (since October 2025 in Estonia) and the API returns no
        hourly totals for those, so quarter-hour data is requested and summed
        into hours. Periods without quarter-hour data (older, hourly meter
        readings) are requested with hourly resolution instead.

        Long periods and long EIC lists are split into multiple requests to
        stay within the API limits (31 days, 10 metering points).
        """
        result: dict[str, MeteringData] = {
            eic: MeteringData(eic=eic, intervals=[]) for eic in eics
        }
        for eic_batch in _chunks(eics, MAX_EICS_PER_REQUEST):
            for window_start, window_end in split_period(start, end):
                if resolution is not None:
                    await self._async_fetch_window(
                        result, eic_batch, window_start, window_end, resolution
                    )
                    continue
                first = await self._async_fetch_window(
                    result, eic_batch, window_start, window_end, RESOLUTION_15_MIN
                )
                # Fill the part of the window before quarter-hour data begins
                # (all of it if there is none) with hourly data, grouping
                # metering points that need the same period.
                gaps: dict[datetime, list[str]] = {}
                for eic in eic_batch:
                    gap_end = first.get(eic) or window_end
                    if gap_end > window_start:
                        gaps.setdefault(gap_end, []).append(eic)
                for gap_end, gap_eics in gaps.items():
                    await self._async_fetch_window(
                        result, gap_eics, window_start, gap_end, RESOLUTION_HOUR
                    )
        for data in result.values():
            # Windows can overlap at the edges; keep one value per period.
            unique = {i.period_start: i for i in data.intervals}
            data.intervals = [unique[key] for key in sorted(unique)]
            if resolution is None:
                readings = data.intervals
                data.intervals = _to_hourly(readings)
                hours = {i.period_start for i in data.intervals}
                data.readings = [
                    i
                    for i in readings
                    if i.has_values and i.period_start.replace(minute=0) in hours
                ]
        return result

    async def _async_fetch_window(
        self,
        result: dict[str, MeteringData],
        eics: list[str],
        start: datetime,
        end: datetime,
        resolution: str,
    ) -> dict[str, datetime]:
        """Fetch one window into result; return each EIC's first period start."""
        params = [
            ("startDateTime", format_datetime(start)),
            ("endDateTime", format_datetime(end)),
            ("resolution", resolution),
        ]
        params.extend(("meteringPointEics", eic) for eic in eics)
        _LOGGER.debug(
            "Requesting %s data %s - %s for %s",
            resolution,
            params[0][1],
            params[1][1],
            ", ".join(eics),
        )
        payload = await self._get("/api/public/v1/metering-data", params)
        if not isinstance(payload, list):
            _LOGGER.debug("Unexpected metering data response: %s", payload)
            raise EleringConnectionError("Unexpected metering data response")
        if not payload:
            _LOGGER.debug("Metering data response is an empty list")
        self.recent_responses.append(
            {
                "start": params[0][1],
                "end": params[1][1],
                "resolution": resolution,
                "requested": eics,
                "returned": [
                    {
                        "eic": item.get("meteringPointEic"),
                        "intervals": len(item.get("accountingIntervals") or []),
                        "fields": sorted(
                            {
                                key
                                for raw in item.get("accountingIntervals") or []
                                for key in raw
                            }
                        ),
                        "error": item.get("error"),
                    }
                    for item in payload
                ],
            }
        )

        duration = RESOLUTION_DURATIONS.get(resolution, timedelta(hours=1))
        first: dict[str, datetime] = {}
        for item in payload:
            eic = item.get("meteringPointEic")
            raw_intervals = item.get("accountingIntervals") or []
            _LOGGER.debug(
                "Received %d intervals for %s (first: %s, last: %s)",
                len(raw_intervals),
                eic,
                raw_intervals[0] if raw_intervals else None,
                raw_intervals[-1] if raw_intervals else None,
            )
            if eic not in result:
                _LOGGER.warning(
                    "Ignoring metering data for unexpected EIC %r (requested: %s)",
                    eic,
                    ", ".join(eics),
                )
                continue
            data = result[eic]
            if error := item.get("error"):
                data.error = error.get("message") or error.get("code")
                _LOGGER.warning("Metering data error for %s: %s", eic, error)
            intervals = [
                _parse_interval(raw, duration)
                for raw in raw_intervals
                if raw.get("periodStart")
            ]
            if raw_intervals:
                # Prefer intervals with values over trailing placeholders.
                with_data = [raw for raw in raw_intervals if len(raw) > 1]
                data.raw_sample = (with_data or raw_intervals)[-3:]
            if with_values := [i.period_start for i in intervals if i.has_values]:
                first[eic] = min(with_values)
            data.intervals.extend(intervals)
        return first


def _to_hourly(intervals: list[AccountingInterval]) -> list[AccountingInterval]:
    """Sum sorted intervals into hourly intervals.

    Placeholder intervals without values are skipped, and the last hour is
    dropped while it is incomplete (e.g. only two of its quarters have values
    yet), so it is not imported with a partial value.
    """
    buckets: dict[datetime, list[AccountingInterval]] = {}
    for interval in intervals:
        if not interval.has_values:
            continue
        hour = interval.period_start.replace(minute=0, second=0, microsecond=0)
        buckets.setdefault(hour, []).append(interval)

    hourly: list[AccountingInterval] = []
    hours = sorted(buckets)
    for hour in hours:
        parts = buckets[hour]
        if hour == hours[-1] and sum(
            (p.duration for p in parts), timedelta()
        ) < timedelta(hours=1):
            break
        values: dict[str, float | None] = {}
        for name in VALUE_FIELDS:
            present = [v for p in parts if (v := getattr(p, name)) is not None]
            values[name] = sum(present) if present else None
        hourly.append(AccountingInterval(period_start=hour, **values))
    return hourly


def _parse_interval(
    raw: dict[str, Any], duration: timedelta = timedelta(hours=1)
) -> AccountingInterval:
    period_start = parse_datetime(raw["periodStart"])
    assert period_start is not None
    return AccountingInterval(
        period_start=period_start,
        duration=duration,
        consumption_kwh=_parse_float(raw.get("consumptionKwh")),
        production_kwh=_parse_float(raw.get("productionKwh")),
        consumption_m3=_parse_float(raw.get("consumptionM3")),
        production_m3=_parse_float(raw.get("productionM3")),
    )


async def _error_message(resp: aiohttp.ClientResponse) -> str:
    try:
        payload = await resp.json(content_type=None)
    except (aiohttp.ClientError, ValueError):
        return (await resp.text())[:200]
    if isinstance(payload, dict):
        return str(payload.get("message") or payload.get("code") or payload)
    return str(payload)[:200]


def _is_rate_limited(status: int, message: str) -> bool:
    """Return if a response signals the rate limit was exceeded.

    The API reports this as HTTP 400 ("Too many requests - Rate limit
    exceeded") rather than the standard 429.
    """
    if status == 429:
        return True
    text = message.lower()
    return status == 400 and ("rate limit" in text or "too many requests" in text)


def _retry_after(resp: aiohttp.ClientResponse, minimum: float) -> float:
    try:
        return max(float(resp.headers.get("Retry-After", "")), minimum)
    except ValueError:
        return minimum
