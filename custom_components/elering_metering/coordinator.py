"""Data update coordinator for the Elering metering integration."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
import re
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .api import (
    AccountingInterval,
    EleringAuthError,
    EleringClient,
    EleringError,
    MeteringData,
)
from .const import (
    COMMODITY_ELECTRICITY,
    CONF_BACKFILL_DAYS,
    CONF_METERING_POINTS,
    CONF_TRACK_COSTS,
    DEFAULT_BACKFILL_DAYS,
    DOMAIN,
    MAX_PERIOD,
    UPDATE_INTERVAL,
)
from .prices import Tariff, async_get_prices, hourly_costs

_LOGGER = logging.getLogger(__name__)

type EleringConfigEntry = ConfigEntry[EleringCoordinator]

# How much history is fetched per update while backfilling statistics. Keeps
# a single update reasonably short given the 5 second API rate limit.
BACKFILL_CHUNK = 3 * MAX_PERIOD
BACKFILL_RETRY_INTERVAL = timedelta(seconds=30)
# Days before the current month that are always fetched, so the "last day"
# sensors have data even early in the month when readings are still delayed.
RECENT_DAYS = 7
# Recently imported hours are imported again on every regular update, so
# hours that were incomplete or later corrected by Elering get fixed.
REIMPORT_WINDOW = timedelta(hours=48)
# How far back to look for the cumulative sum preceding the re-import window.
SUM_LOOKBACK = timedelta(days=7)


@dataclass(frozen=True, slots=True, kw_only=True)
class Quantity:
    """A measured quantity reported by the API."""

    key: str
    attr: str
    unit: str
    unit_class: str | None
    label: str


QUANTITIES: tuple[Quantity, ...] = (
    Quantity(
        key="consumption",
        attr="consumption_kwh",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
        label="consumption",
    ),
    Quantity(
        key="production",
        attr="production_kwh",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
        label="production",
    ),
    Quantity(
        key="consumption_volume",
        attr="consumption_m3",
        unit=UnitOfVolume.CUBIC_METERS,
        unit_class=VolumeConverter.UNIT_CLASS,
        label="consumption volume",
    ),
    Quantity(
        key="production_volume",
        attr="production_m3",
        unit=UnitOfVolume.CUBIC_METERS,
        unit_class=VolumeConverter.UNIT_CLASS,
        label="production volume",
    ),
)
# Calculated from the consumption, not reported by the API.
COST = Quantity(
    key="cost",
    attr="",
    unit="EUR",
    unit_class=None,
    label="cost",
)
QUANTITIES_BY_KEY = {q.key: q for q in QUANTITIES}


def statistic_id(eic: str, quantity: Quantity) -> str:
    """Return the external statistic ID for a metering point quantity."""
    object_id = re.sub(r"[^a-z0-9]+", "_", eic.lower()).strip("_")
    return f"{DOMAIN}:{object_id}_{quantity.key}"


@dataclass(slots=True)
class QuantitySummary:
    """Aggregated values of one quantity for the sensors."""

    last_day: float | None = None
    last_day_date: date | None = None
    this_month: float | None = None


@dataclass(slots=True)
class MeteringPointData:
    """Data of one metering point exposed to the entities."""

    eic: str
    commodity_type: str
    latest_period_start: datetime | None = None
    error: str | None = None
    quantities: dict[str, QuantitySummary] = field(default_factory=dict)


@dataclass(slots=True)
class _LastStatistic:
    start: datetime
    sum: float


class EleringCoordinator(DataUpdateCoordinator[dict[str, MeteringPointData]]):
    """Fetch metering data, import statistics and summarize it for sensors."""

    config_entry: EleringConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: EleringConfigEntry,
        client: EleringClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.metering_points: dict[str, str] = dict(entry.data[CONF_METERING_POINTS])
        self._backfill_days: int = entry.data.get(
            CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS
        )
        self._tariff: Tariff | None = (
            Tariff.from_options(entry.options)
            if entry.options.get(CONF_TRACK_COSTS)
            else None
        )
        # Last imported statistic per statistic ID. Statistics are written by
        # the recorder asynchronously, so this cache avoids re-reading rows
        # that may not have been committed yet.
        self._last_stats: dict[str, _LastStatistic | None] = {}
        # Statistics are skipped on the very first refresh so that setup is
        # not delayed by a long history download.
        self._statistics_enabled = False
        # Everything before this time has been fetched for statistics.
        self._fetched_until: datetime | None = None
        # Start of the history to import. Kept while running so that retries
        # cover the same period.
        self._history_start: datetime | None = None
        # Earliest date each metering point's data can be accessed from.
        self._access_start: dict[str, datetime] | None = None
        # Details of the last fetch, for diagnostics.
        self.last_fetch: dict[str, Any] = {}

    async def _async_update_data(self) -> dict[str, MeteringPointData]:
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        local_now = dt_util.as_local(now)
        month_start = dt_util.as_utc(
            dt_util.start_of_local_day(local_now.date().replace(day=1))
        )
        recent_start = min(
            month_start,
            dt_util.as_utc(dt_util.start_of_local_day(local_now.date()))
            - timedelta(days=RECENT_DAYS),
        )

        eics = list(self.metering_points)
        backlog = False
        chunk_end = recent_start
        try:
            if not self._statistics_enabled:
                recent = await self.client.async_get_metering_data(
                    recent_start, now, eics
                )
                stats_data = None
            else:
                stats_start = await self._async_statistics_start(eics, now)
                if stats_start >= recent_start:
                    recent = stats_data = await self.client.async_get_metering_data(
                        recent_start, now, eics
                    )
                elif recent_start - stats_start <= BACKFILL_CHUNK:
                    recent = stats_data = await self.client.async_get_metering_data(
                        stats_start, now, eics
                    )
                else:
                    # Backfill history in chunks; the next refresh is scheduled
                    # soon to continue. Only the contiguous chunk is imported so
                    # the cumulative sums never skip hours.
                    backlog = True
                    chunk_end = stats_start + BACKFILL_CHUNK
                    stats_data = await self.client.async_get_metering_data(
                        stats_start, chunk_end, eics
                    )
                    recent = await self.client.async_get_metering_data(
                        recent_start, now, eics
                    )
        except EleringAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EleringError as err:
            raise UpdateFailed(str(err)) from err

        self.last_fetch = {
            "time": now.isoformat(),
            "recent_start": recent_start.isoformat(),
            "statistics_enabled": self._statistics_enabled,
            "backlog": backlog,
            "points": {
                eic: _fetch_details(
                    recent[eic], stats_data.get(eic) if stats_data else None
                )
                for eic in eics
            },
        }
        _LOGGER.debug("Fetch summary: %s", self.last_fetch)

        if stats_data is not None:
            costs_ok = await self._async_import_costs(stats_data, reimport=not backlog)
            for eic, point_data in stats_data.items():
                # While backfilling, the rows imported by the previous update
                # may not be committed yet, so only append new hours then.
                await self._async_import_statistics(
                    eic, point_data.intervals, reimport=not backlog
                )
            if costs_ok:
                self._fetched_until = chunk_end
            else:
                # Fetch the same period again once prices are available.
                backlog = False

        if backlog or not self._statistics_enabled:
            self.update_interval = BACKFILL_RETRY_INTERVAL
        else:
            self.update_interval = UPDATE_INTERVAL
        self._statistics_enabled = True

        return {
            eic: _summarize(eic, self.metering_points[eic], recent[eic], month_start)
            for eic in eics
        }

    async def _async_statistics_start(self, eics: list[str], now: datetime) -> datetime:
        """Return the time statistics need to be fetched from."""
        if self._history_start is None:
            self._history_start = now - timedelta(days=self._backfill_days)
        default_start = self._history_start
        if self._access_start is None:
            self._access_start = await self._async_access_start(default_start, now)
        start = now
        for eic in eics:
            eic_start = default_start
            if (access_start := self._access_start.get(eic)) is not None:
                # No data exists before the API key's access period begins.
                eic_start = max(eic_start, access_start)
            # Use the most recent quantity: one that stopped being reported
            # (e.g. production) must not drag every fetch back in time.
            for quantity in QUANTITIES:
                last = await self._async_last_statistic(statistic_id(eic, quantity))
                if last is not None:
                    eic_start = max(
                        eic_start, last.start + timedelta(hours=1) - REIMPORT_WINDOW
                    )
            if self._tracks_costs(eic):
                eic_start = await self._async_costs_start(
                    eic, eic_start, max(default_start, access_start or default_start)
                )
            if self._fetched_until is not None:
                # Already fetched during this run, e.g. a metering point that
                # has no data in the backfill period.
                eic_start = max(eic_start, self._fetched_until)
            start = min(start, eic_start)
        return start

    def _tracks_costs(self, eic: str) -> bool:
        return (
            self._tariff is not None
            and self.metering_points[eic] == COMMODITY_ELECTRICITY
        )

    async def _async_costs_start(
        self, eic: str, energy_start: datetime, history_start: datetime
    ) -> datetime:
        """Return the fetch start, moved back if costs lag behind consumption.

        That is the case after cost tracking is enabled for a metering point
        with imported history, or when prices could not be fetched.
        """
        consumption = await self._async_last_statistic(
            statistic_id(eic, QUANTITIES_BY_KEY["consumption"])
        )
        if consumption is None:
            return energy_start
        cost = await self._async_last_statistic(statistic_id(eic, COST))
        if cost is None:
            return min(energy_start, history_start)
        if cost.start >= consumption.start:
            return energy_start
        return min(energy_start, cost.start + timedelta(hours=1) - REIMPORT_WINDOW)

    async def _async_import_costs(
        self, stats_data: dict[str, MeteringData], *, reimport: bool
    ) -> bool:
        """Import consumption costs; return False if prices are unavailable."""
        if self._tariff is None:
            return True
        readings: dict[str, list[AccountingInterval]] = {}
        for eic, data in stats_data.items():
            if not self._tracks_costs(eic):
                continue
            # Only hours that will be imported need prices.
            last = await self._async_last_statistic(statistic_id(eic, COST))
            needed = [
                r
                for r in data.readings
                if r.consumption_kwh is not None
                and (
                    last is None
                    or r.period_start
                    >= last.start + timedelta(hours=1) - REIMPORT_WINDOW
                )
            ]
            if needed:
                readings[eic] = needed
        if not readings:
            return True

        start = min(r[0].period_start for r in readings.values())
        end = max(r[-1].period_start for r in readings.values())
        try:
            prices = await async_get_prices(
                async_get_clientsession(self.hass),
                start.replace(minute=0),
                end.replace(minute=0) + timedelta(hours=1),
            )
        except EleringError as err:
            _LOGGER.warning("Costs not updated, will retry: %s", err)
            return False
        for eic, needed in readings.items():
            await self._async_import_rows(
                eic, COST, hourly_costs(needed, prices, self._tariff), reimport=reimport
            )
        return True

    async def _async_access_start(
        self, start: datetime, end: datetime
    ) -> dict[str, datetime]:
        """Return when data access begins for each metering point."""
        access: dict[str, datetime] = {}
        for point in await self.client.async_get_metering_points(start, end):
            starts = [period_from for period_from, _ in point.periods]
            if starts and None not in starts:
                access[point.eic] = min(s for s in starts if s is not None)
        _LOGGER.debug("Data access periods begin: %s", access)
        return access

    async def _async_last_statistic(self, stat_id: str) -> _LastStatistic | None:
        if stat_id in self._last_stats:
            return self._last_stats[stat_id]
        result = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stat_id, True, {"sum"}
        )
        last: _LastStatistic | None = None
        if rows := result.get(stat_id):
            row = rows[0]
            last = _LastStatistic(
                start=dt_util.utc_from_timestamp(row["start"]),
                sum=row.get("sum") or 0.0,
            )
        self._last_stats[stat_id] = last
        return last

    async def _async_import_statistics(
        self,
        eic: str,
        intervals: list[AccountingInterval],
        *,
        reimport: bool,
    ) -> None:
        for quantity in QUANTITIES:
            rows = [
                (interval.period_start, value)
                for interval in intervals
                if (value := getattr(interval, quantity.attr)) is not None
            ]
            await self._async_import_rows(eic, quantity, rows, reimport=reimport)

    async def _async_import_rows(
        self,
        eic: str,
        quantity: Quantity,
        rows: list[tuple[datetime, float]],
        *,
        reimport: bool,
    ) -> None:
        if not rows:
            return
        stat_id = statistic_id(eic, quantity)
        last = await self._async_last_statistic(stat_id)
        if last is None:
            import_from, total = rows[0][0], 0.0
        else:
            import_from, total = last.start + timedelta(hours=1), last.sum
            if reimport:
                reimport_from = max(import_from - REIMPORT_WINDOW, rows[0][0])
                if (
                    reimport_from < import_from
                    and (base := await self._async_sum_before(stat_id, reimport_from))
                    is not None
                ):
                    import_from, total = reimport_from, base

        statistics: list[StatisticData] = []
        for start, value in rows:
            if start < import_from:
                continue
            total += value
            statistics.append(StatisticData(start=start, state=value, sum=total))
        if not statistics:
            return

        _LOGGER.debug(
            "Importing %d statistics for %s starting %s",
            len(statistics),
            stat_id,
            statistics[0]["start"],
        )
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{eic} {quantity.label}",
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=quantity.unit_class,
            unit_of_measurement=quantity.unit,
        )
        async_add_external_statistics(self.hass, metadata, statistics)
        self._last_stats[stat_id] = _LastStatistic(
            start=statistics[-1]["start"], sum=total
        )

    async def _async_sum_before(self, stat_id: str, start: datetime) -> float | None:
        """Return the cumulative sum of the last statistic before start."""
        result = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start - SUM_LOOKBACK,
            start,
            {stat_id},
            "hour",
            None,
            {"sum"},
        )
        if not (rows := result.get(stat_id)):
            return None
        return rows[-1].get("sum")


def _fetch_details(recent: MeteringData, stats: MeteringData | None) -> dict[str, Any]:
    def describe(data: MeteringData) -> dict[str, Any]:
        intervals = data.intervals
        return {
            "intervals": len(intervals),
            "first": intervals[0].period_start.isoformat() if intervals else None,
            "last": intervals[-1].period_start.isoformat() if intervals else None,
            "error": data.error,
        }

    details = {"recent": describe(recent), "raw_sample": recent.raw_sample}
    if stats is not None and stats is not recent:
        details["statistics"] = describe(stats)
    return details


def _summarize(
    eic: str, commodity_type: str, data: MeteringData, month_start: datetime
) -> MeteringPointData:
    """Aggregate hourly intervals into the values shown by sensors."""
    result = MeteringPointData(eic=eic, commodity_type=commodity_type, error=data.error)

    for quantity in QUANTITIES:
        values = [
            (i.period_start, getattr(i, quantity.attr))
            for i in data.intervals
            if getattr(i, quantity.attr) is not None
        ]
        if not values:
            continue
        summary = QuantitySummary()
        summary.this_month = round(
            sum(value for start, value in values if start >= month_start), 3
        )

        per_day: dict[date, float] = {}
        for start, value in values:
            day = dt_util.as_local(start).date()
            per_day[day] = per_day.get(day, 0.0) + value
        last_start = values[-1][0]
        last_day = dt_util.as_local(last_start).date()
        # A day is complete once the interval starting in its last hour is
        # present, i.e. the next interval would begin at the next midnight.
        if dt_util.as_local(last_start + timedelta(hours=1)).date() == last_day:
            last_day -= timedelta(days=1)
        if last_day in per_day:
            summary.last_day = round(per_day[last_day], 3)
            summary.last_day_date = last_day
        result.quantities[quantity.key] = summary

        if (
            result.latest_period_start is None
            or last_start > result.latest_period_start
        ):
            result.latest_period_start = last_start

    return result
