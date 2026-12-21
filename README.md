# Elering metering for Home Assistant

[![HACS custom repository](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![Validate](https://github.com/tsoome/elering-metering/actions/workflows/validate.yml/badge.svg)](https://github.com/tsoome/elering-metering/actions/workflows/validate.yml)

Custom integration that imports electricity and natural gas metering data from
the Elering [Estfeed](https://estfeed.elering.ee/) data hub into Home Assistant.

It uses the public metering data API
([Swagger](https://estfeed.elering.ee/api/public/v1/swagger-ui/index.html),
[API guide](https://estfeed.elering.ee/account-settings/efkp-api-guide)).

## Features

- Hourly consumption and production history is imported into Home Assistant
  long-term statistics, ready for the **Energy dashboard**.
- On first setup, up to 3 years of history are backfilled (365 days by default).
- Sensors for each metering point:
  - consumption / production of the last complete day (with a `date` attribute)
  - consumption / production this month
  - time of the latest available reading
- Electricity (kWh) and natural gas (m³ and kWh) metering points.
- Re-authentication when the API key is revoked or expires.

## Installation

Requires Home Assistant 2026.12 or newer.

### HACS

[![Open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=tsoome&repository=elering-metering&category=integration)

Add this repository as a custom repository (type *Integration*) in HACS,
install **Elering metering** and restart Home Assistant.

### Manual

Copy `custom_components/elering_metering` into the `custom_components`
directory of your Home Assistant configuration and restart Home Assistant.

## Configuration

[![Add the integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=elering_metering)

1. Log in to the [Estfeed portal](https://estfeed.elering.ee/) and create an
   API key under **Account settings → API keys**. Note its client ID and
   secret.
2. In Home Assistant go to **Settings → Devices & services → Add integration**
   and choose **Elering metering**.
3. Enter the client ID, secret and how many days of history to import.
4. Choose the metering points to add.

## Energy dashboard

Metering data is published with a delay (usually a day), so it cannot be
represented by a regular "live" sensor. Instead, the integration writes hourly
values into external statistics, which the Energy dashboard can use directly.
In **Settings → Dashboards → Energy** choose:

| Energy dashboard field | Statistic |
| --- | --- |
| Grid consumption | `elering_metering:<eic>_consumption` |
| Return to grid | `elering_metering:<eic>_production` |
| Gas consumption | `elering_metering:<eic>_consumption_volume` (m³) or `elering_metering:<eic>_consumption` (kWh) |

`<eic>` is the metering point EIC in lower case with dashes replaced by
underscores, for example `38zee_00000001_a`. The statistics are named
"`<EIC>` consumption" etc. in the picker.

## How it works

- Authentication: OAuth2 client credentials against Elering's Keycloak
  (`kc.elering.ee`); the access token is cached and renewed automatically.
- The API allows one request per 5 seconds, at most 31 days and 10 metering
  points per request. The client spaces requests 6 seconds apart (shared by
  everything using the same API key) and splits them accordingly. Rate limit
  rejections, which the API reports as HTTP 400, are retried.
- Meters report in 15 minute steps (since October 2025), and the API returns
  no hourly totals for those periods. The integration requests quarter-hour
  data and sums it into hours; for older periods that only have hourly data
  it falls back to hourly requests. An hour is imported once all of its
  quarters are available.
- Data is polled hourly. The first refresh after setup only loads the recent
  period so that setup is fast; history is then backfilled in 93-day chunks
  every 30 seconds until it is complete.
- Every regular update re-imports the last 48 imported hours, so incomplete
  hours and corrections Elering publishes within two days are fixed, with the
  cumulative sums recalculated. Older corrections are not picked up.

## Troubleshooting

- **Debug logging:** on the integration page choose *Enable debug logging*,
  wait for an update (or reload the integration), then *Disable debug
  logging* to download the log. Each API request, the number of intervals
  received and a fetch summary are logged.
- **Diagnostics:** the integration's *⋮ → Download diagnostics* shows the last
  fetch (time windows, interval counts, raw sample values, errors) and the
  values behind the sensors. Credentials are redacted.
- **Outside Home Assistant:** `scripts/elering_debug.py` queries the API with
  the same client code:

  ```sh
  pip install aiohttp
  export ELERING_CLIENT_ID=... ELERING_CLIENT_SECRET=...
  python3 scripts/elering_debug.py --days 7          # summary per metering point
  python3 scripts/elering_debug.py --days 2 --raw    # raw JSON response
  ```

## Removal

Remove the integration under **Settings → Devices & services**, then remove it
in HACS (or delete `custom_components/elering_metering`) and restart Home
Assistant. Imported statistics are kept; delete them on the *Statistics* tab of
the developer tools if they are no longer needed.

## Development

Requires Python 3.14.

```sh
python3 -m venv venv
venv/bin/pip install -r requirements_test.txt
venv/bin/pytest
venv/bin/ruff check . && venv/bin/ruff format --check .
```

## Disclaimer

This is an unofficial, community project. It is not affiliated with or endorsed
by Elering AS. The Elering name and logo belong to their owner and are used only
to identify the service.

## License

[MIT](LICENSE)
