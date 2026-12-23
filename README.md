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
- Optional hourly electricity cost statistics, from Nord Pool prices plus your
  own fees.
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
| Grid consumption → *entity tracking the total costs* | `elering_metering:<eic>_cost` (if enabled, see below) |
| Return to grid | `elering_metering:<eic>_production` |
| Gas consumption | `elering_metering:<eic>_consumption_volume` (m³) or `elering_metering:<eic>_consumption` (kWh) |

`<eic>` is the metering point EIC in lower case with dashes replaced by
underscores, for example `38zee_00000001_a`. The statistics are named
"`<EIC>` consumption" etc. in the picker.

### Electricity costs

Home Assistant cannot apply a price entity or fixed price to external
statistics, so the integration can calculate the costs itself. Enable it with
**Configure** on the integration page and enter your fees, all without VAT:

    (Nord Pool price + margin + network fee + other fees) × (1 + VAT)

| Option | Unit | What to enter |
| --- | --- | --- |
| Seller's margin | c/kWh | The seller's margin on the exchange price (*marginaal*) |
| Network fee, day rate | c/kWh | *Elektri edastamine, päev* |
| Network fee, night rate | c/kWh | *Elektri edastamine, öö*; the day rate again if the package has a single rate |
| Other fees | c/kWh | Sum of all other per-kWh fees: *taastuvenergia tasu*, *varustuskindluse tasu*, *elektriaktsiis*, *tasakaalustamisvõimsuse kulu* |
| Fixed monthly fee | € per month | Sum of the monthly fees (*kuutasu*) of the network operator and the seller |
| VAT | % | *Käibemaks* |

Take the values from your network and electricity bills and mind the units:

- Per-kWh fees are in **cents**, while bills often use euros. Multiply €/kWh by
  100 (0.0369 €/kWh is `3.69`) and divide €/MWh by 10 (5 €/MWh is `0.5`).
- Bills list fees without VAT, but sellers often advertise the margin with VAT.
  Divide such prices by 1 + VAT: 0.5 c/kWh with 24% VAT is `0.4032`.
- The margin may not be on a separate line of the bill but included in the
  energy cost.

For example, with these fees on the bills (November 2026, Võrk 4 package):

| Fee | On the bill | Option |
| --- | --- | --- |
| Transmission, day | 0.0369 €/kWh | Network fee, day rate: `3.69` |
| Transmission, night | 0.021 €/kWh | Network fee, night rate: `2.1` |
| Renewable energy fee | 0.0084 €/kWh | Other fees: 0.84 + 0.758 + 0.21 + 0.373 = `2.181` |
| Security of supply fee | 0.00758 €/kWh | |
| Electricity excise | 0.0021 €/kWh | |
| Balancing capacity cost | 0.00373 €/kWh | |
| Monthly fees, network and seller | 31.01 € and 1.653 € | Fixed monthly fee: `32.663` |

To check the values, compare the cost of a full month with the total of both
bills. They should agree to within a few cents.

How the costs are calculated:

- Prices are those of the Estonian price area from Elering's
  [public API](https://dashboard.elering.ee/assets/api-doc.html). Quarter-hour
  readings are multiplied by the price of the same quarter-hour.
- The monthly fee is spread evenly over the hours of the month, and is added for
  each electricity metering point.
- The network day rate applies Monday to Friday 7:00–22:00 except public
  holidays, the night rate at all other times.
- Compensation for production is not included.
- Costs are in euros; set Home Assistant's currency to EUR.
- When first enabled, costs are calculated for the configured days of history
  using the current fees and VAT. Later changes apply to new hours and the last
  48 imported hours, so update the fees when they change.
- To recalculate everything, for example after correcting a mistake, delete all
  data of the cost statistic (not the consumption) on the *Statistics* tab of
  the developer tools and reload the integration. If only a part is deleted, it
  is not filled in again.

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
