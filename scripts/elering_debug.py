"""Query the Elering Estfeed API outside Home Assistant.

Uses the integration's own API client, so it exercises the same code path as
Home Assistant. Only needs aiohttp:

    pip install aiohttp
    export ELERING_CLIENT_ID=...
    export ELERING_CLIENT_SECRET=...
    python3 scripts/elering_debug.py --days 7

Credentials are read from the environment so they never end up in a file.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
import importlib
import json
import logging
import os
from pathlib import Path
import sys
import types

import aiohttp

# Import api.py and const.py without the package __init__, which needs
# Home Assistant.
_PKG_DIR = Path(__file__).resolve().parent.parent / "custom_components/elering_metering"
_pkg = types.ModuleType("elering_metering")
_pkg.__path__ = [str(_PKG_DIR)]
sys.modules["elering_metering"] = _pkg
api = importlib.import_module("elering_metering.api")


async def main(args: argparse.Namespace) -> int:
    client_id = os.environ.get("ELERING_CLIENT_ID")
    client_secret = os.environ.get("ELERING_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("Set ELERING_CLIENT_ID and ELERING_CLIENT_SECRET", file=sys.stderr)
        return 2

    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=args.days)

    async with aiohttp.ClientSession() as session:
        client = api.EleringClient(session, client_id, client_secret)

        print(f"Metering points between {start} and {end}:")
        points = await client.async_get_metering_points(start, end)
        for point in points:
            periods = ", ".join(f"{f} - {t or 'open'}" for f, t in point.periods)
            print(f"  {point.eic}  {point.commodity_type}  [{periods}]")
        if not points:
            print("  none - the API key has no access to any metering point")
            return 1

        eics = args.eic or [p.eic for p in points]
        if args.probe:
            return await probe(client, start, end, eics[:10])
        if args.raw:
            params = [
                ("startDateTime", api.format_datetime(start)),
                ("endDateTime", api.format_datetime(end)),
                ("resolution", args.resolution or api.RESOLUTION_15_MIN),
                *(("meteringPointEics", eic) for eic in eics[:10]),
            ]
            payload = await client._get("/api/public/v1/metering-data", params)
            print(json.dumps(payload, indent=2))
            return 0

        label = args.resolution or "hourly (as the integration fetches it)"
        print(f"\n{label} metering data between {start} and {end}:")
        data = await client.async_get_metering_data(start, end, eics, args.resolution)
        for eic, point_data in data.items():
            intervals = point_data.intervals
            print(f"\n{eic}: {len(intervals)} intervals")
            if point_data.error:
                print(f"  error: {point_data.error}")
            if not intervals:
                continue
            print(f"  first: {intervals[0].period_start}")
            print(f"  last:  {intervals[-1].period_start}")
            for field in (
                "consumption_kwh",
                "production_kwh",
                "consumption_m3",
                "production_m3",
            ):
                values = [getattr(i, field) for i in intervals]
                present = [v for v in values if v is not None]
                if present:
                    print(f"  {field}: {len(present)} values, total {sum(present):.3f}")
            print("  latest raw intervals:")
            for raw in point_data.raw_sample:
                print(f"    {raw}")
    return 0


async def probe(
    client: api.EleringClient, start: datetime, end: datetime, eics: list[str]
) -> int:
    """Try request variants to find out which ones return data."""
    base = [
        ("startDateTime", api.format_datetime(start)),
        ("endDateTime", api.format_datetime(end)),
    ]
    variants: list[tuple[str, list[tuple[str, str]]]] = []
    for resolution in (api.RESOLUTION_15_MIN, api.RESOLUTION_HOUR, api.RESOLUTION_DAY):
        res = [("resolution", resolution)]
        variants += [
            (
                f"{resolution}, EICs as repeated parameter",
                [*base, *res, *(("meteringPointEics", e) for e in eics)],
            ),
            (
                f"{resolution}, EICs comma separated",
                [*base, *res, ("meteringPointEics", ",".join(eics))],
            ),
            (f"{resolution}, no EIC parameter (all points)", [*base, *res]),
        ]
    print(f"\nProbing metering-data ({len(variants)} requests, ~6 s apart):")
    for label, params in variants:
        try:
            payload = await client._get("/api/public/v1/metering-data", params)
        except api.EleringError as err:
            print(f"  {label}: ERROR {err}")
            continue
        summary = [
            f"{item.get('meteringPointEic')}: "
            f"{len(item.get('accountingIntervals') or [])} intervals"
            + (f", error {item['error']}" if item.get("error") else "")
            for item in payload
        ]
        print(f"  {label}: {'; '.join(summary) or 'empty list'}")
        for item in payload:
            if intervals := item.get("accountingIntervals"):
                print(f"      first: {intervals[0]}")
                print(f"      last:  {intervals[-1]}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--days", type=int, default=7, help="days back from now")
    parser.add_argument(
        "--resolution",
        default=None,
        help="API resolution; default: what the integration uses "
        "(15 minute data summed into hours)",
        choices=["fifteen_minutes", "one_hour", "one_day", "one_week", "one_month"],
    )
    parser.add_argument("--eic", action="append", help="only this EIC (repeatable)")
    parser.add_argument(
        "--raw", action="store_true", help="print the raw metering-data JSON"
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="try request variants (resolutions, EIC parameter formats)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    sys.exit(asyncio.run(main(args)))
