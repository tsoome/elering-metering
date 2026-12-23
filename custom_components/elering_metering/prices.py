"""Electricity cost calculation from Nord Pool prices published by Elering.

The price API is public and separate from the Estfeed metering data API:
https://dashboard.elering.ee/assets/api-doc.html
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import logging
from typing import Any

import aiohttp
from homeassistant.util import dt as dt_util

from .api import (
    REQUEST_TIMEOUT,
    AccountingInterval,
    EleringConnectionError,
    format_datetime,
    split_period,
)
from .const import (
    CONF_MARGIN,
    CONF_MONTHLY_FEE,
    CONF_NETWORK_DAY,
    CONF_NETWORK_NIGHT,
    CONF_OTHER_FEES,
    CONF_VAT,
    DEFAULT_VAT,
    PRICE_API_URL,
)

_LOGGER = logging.getLogger(__name__)

QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)
# Local hours of the network day rate on working days.
DAY_RATE_START = 7
DAY_RATE_END = 22
FIXED_HOLIDAYS = {
    (1, 1),
    (2, 24),
    (5, 1),
    (6, 23),
    (6, 24),
    (8, 20),
    (12, 24),
    (12, 25),
    (12, 26),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Tariff:
    """Fees added to the exchange price, without VAT.

    In cents per kWh, except for the monthly fee in euros.
    """

    margin: float = 0.0
    network_day: float = 0.0
    network_night: float = 0.0
    other_fees: float = 0.0
    monthly_fee: float = 0.0
    vat: float = DEFAULT_VAT

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> Tariff:
        """Create the tariff from config entry options."""
        return cls(
            margin=options.get(CONF_MARGIN, 0.0),
            network_day=options.get(CONF_NETWORK_DAY, 0.0),
            network_night=options.get(CONF_NETWORK_NIGHT, 0.0),
            other_fees=options.get(CONF_OTHER_FEES, 0.0),
            monthly_fee=options.get(CONF_MONTHLY_FEE, 0.0),
            vat=options.get(CONF_VAT, DEFAULT_VAT),
        )

    def total_price(self, start: datetime, spot: float) -> float:
        """Return the full price in EUR/kWh for a spot price in EUR/MWh."""
        network = self.network_day if is_day_rate(start) else self.network_night
        fees = self.margin + network + self.other_fees
        return (spot / 1000 + fees / 100) * (1 + self.vat / 100)

    def hourly_fee(self, start: datetime) -> float:
        """Return the hour's share of the monthly fee in EUR."""
        if not self.monthly_fee:
            return 0.0
        first = dt_util.as_local(start).date().replace(day=1)
        following = (first + timedelta(days=32)).replace(day=1)
        # In UTC, because months with a daylight saving change differ by an hour.
        month = dt_util.as_utc(dt_util.start_of_local_day(following)) - dt_util.as_utc(
            dt_util.start_of_local_day(first)
        )
        return self.monthly_fee / (month / HOUR) * (1 + self.vat / 100)


def _good_friday(year: int) -> date:
    """Return Good Friday (anonymous Gregorian Easter algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    e = (32 + 2 * (b % 4) + 2 * (c // 4) - d - c % 4) % 7
    f = d + e - 7 * ((a + 11 * d + 22 * e) // 451) + 114
    return date(year, f // 31, f % 31 + 1) - timedelta(days=2)


def is_day_rate(start: datetime) -> bool:
    """Return if the network day rate applies: working days 7:00 - 22:00.

    Public holidays that always fall on a Sunday need no special handling.
    """
    local = start.astimezone(dt_util.get_time_zone("Europe/Tallinn"))
    day = local.date()
    return (
        DAY_RATE_START <= local.hour < DAY_RATE_END
        and day.weekday() < 5
        and (day.month, day.day) not in FIXED_HOLIDAYS
        and day != _good_friday(day.year)
    )


async def async_get_prices(
    session: aiohttp.ClientSession, start: datetime, end: datetime
) -> dict[datetime, float]:
    """Return Estonian prices (EUR/MWh) per quarter-hour in [start, end).

    Both must be full hours. Hourly prices (before October 2025) are repeated
    for each quarter.
    """
    raw: dict[datetime, float] = {}
    for window_start, window_end in split_period(start, end):
        params = {
            "start": format_datetime(window_start),
            "end": format_datetime(window_end),
        }
        try:
            async with session.get(
                PRICE_API_URL, params=params, timeout=REQUEST_TIMEOUT
            ) as resp:
                if resp.status != 200:
                    raise EleringConnectionError(
                        f"Price API returned HTTP {resp.status}"
                    )
                payload = await resp.json()
            for item in payload["data"]["ee"]:
                time = datetime.fromtimestamp(item["timestamp"], UTC)
                # The API includes the end of the period.
                if window_start <= time < window_end:
                    raw[time] = float(item["price"])
        except (aiohttp.ClientError, TimeoutError) as err:
            raise EleringConnectionError(f"Error fetching prices: {err}") from err
        except (KeyError, TypeError, ValueError) as err:
            raise EleringConnectionError("Unexpected price response") from err

    prices = dict(raw)
    for time, price in raw.items():
        quarters = [time + n * QUARTER for n in range(1, 4)]
        if time.minute == 0 and not any(q in raw for q in quarters):
            prices.update(dict.fromkeys(quarters, price))
    return prices


def hourly_costs(
    intervals: Iterable[AccountingInterval],
    prices: Mapping[datetime, float],
    tariff: Tariff,
) -> list[tuple[datetime, float]]:
    """Return the consumption cost in EUR for each hour.

    Quarter-hour readings use the price of their quarter, hourly readings the
    average price of the hour. Hours with a missing price are left out.
    """
    costs: dict[datetime, float] = {}
    missing: set[datetime] = set()
    for interval in intervals:
        if interval.consumption_kwh is None:
            continue
        start = interval.period_start
        hour = start.replace(minute=0, second=0, microsecond=0)
        spots = [
            prices.get(start + n * QUARTER) for n in range(interval.duration // QUARTER)
        ]
        known = [spot for spot in spots if spot is not None]
        if not known or len(known) != len(spots):
            missing.add(hour)
            continue
        price = tariff.total_price(start, sum(known) / len(known))
        costs[hour] = costs.get(hour, 0.0) + interval.consumption_kwh * price
    if missing:
        _LOGGER.warning(
            "No electricity price for %d hours starting %s, their cost is not imported",
            len(missing),
            min(missing),
        )
    return [
        (hour, costs[hour] + tariff.hourly_fee(hour))
        for hour in sorted(costs)
        if hour not in missing
    ]
