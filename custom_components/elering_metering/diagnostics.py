"""Diagnostics support for the Elering metering integration."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import CONF_CLIENT_ID, CONF_CLIENT_SECRET, MAX_BACKFILL_DAYS
from .coordinator import COST, QUANTITIES, EleringConfigEntry, statistic_id

# The unique ID is the client ID.
TO_REDACT = {CONF_CLIENT_ID, CONF_CLIENT_SECRET, "unique_id"}
LAST_ROWS = 4


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EleringConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "last_exception": repr(coordinator.last_exception)
            if coordinator.last_exception
            else None,
            "update_interval": str(coordinator.update_interval),
            "last_fetch": coordinator.last_fetch,
            "recent_api_responses": list(coordinator.client.recent_responses),
        },
        "statistics": await _async_statistics_summary(
            hass, list(coordinator.metering_points)
        ),
        "data": _jsonable(
            {eic: asdict(point) for eic, point in (coordinator.data or {}).items()}
        ),
    }


async def _async_statistics_summary(
    hass: HomeAssistant, eics: list[str]
) -> dict[str, Any]:
    """Summarize the imported statistics, to spot gaps or bad values."""
    stat_ids = {statistic_id(eic, q) for eic in eics for q in (*QUANTITIES, COST)}
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utcnow() - timedelta(days=MAX_BACKFILL_DAYS + 1),
        None,
        stat_ids,
        "hour",
        None,
        {"state", "sum"},
    )
    summary: dict[str, Any] = {}
    for stat_id in sorted(result):
        rows = result[stat_id]
        if not rows:
            continue
        first, last = rows[0]["start"], rows[-1]["start"]
        summary[stat_id] = {
            "first": dt_util.utc_from_timestamp(first).isoformat(),
            "last": dt_util.utc_from_timestamp(last).isoformat(),
            "hours": len(rows),
            "missing_hours": int((last - first) // 3600) + 1 - len(rows),
            "last_rows": [
                {
                    "start": dt_util.utc_from_timestamp(row["start"]).isoformat(),
                    "state": row.get("state"),
                    "sum": row.get("sum"),
                }
                for row in rows[-LAST_ROWS:]
            ],
        }
    return summary


def _jsonable(value: Any) -> Any:
    """Convert dates, which the diagnostics JSON encoder does not handle."""
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, date):
        return value.isoformat()
    return value
