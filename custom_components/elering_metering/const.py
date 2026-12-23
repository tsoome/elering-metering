"""Constants for the Elering metering integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "elering_metering"

API_BASE_URL: Final = "https://estfeed.elering.ee"
PRICE_API_URL: Final = "https://dashboard.elering.ee/api/nps/price"
TOKEN_URL: Final = (
    "https://kc.elering.ee/realms/elering-sso/protocol/openid-connect/token"
)

CONF_CLIENT_ID: Final = "client_id"
CONF_CLIENT_SECRET: Final = "client_secret"
CONF_METERING_POINTS: Final = "metering_points"
CONF_BACKFILL_DAYS: Final = "backfill_days"

# Options for the cost statistics. Fees are without VAT, in cents per kWh except
# for the monthly fee, which is in euros.
CONF_TRACK_COSTS: Final = "track_costs"
CONF_MARGIN: Final = "margin"
CONF_NETWORK_DAY: Final = "network_day"
CONF_NETWORK_NIGHT: Final = "network_night"
CONF_OTHER_FEES: Final = "other_fees"
CONF_MONTHLY_FEE: Final = "monthly_fee"
CONF_VAT: Final = "vat"
DEFAULT_VAT: Final = 24.0

DEFAULT_BACKFILL_DAYS: Final = 365
MAX_BACKFILL_DAYS: Final = 3 * 365

# Metering data usually arrives with a delay of a day or more, polling more
# often than this gains nothing and only burns the API rate limit.
UPDATE_INTERVAL: Final = timedelta(hours=1)

# API constraints documented in the OpenAPI spec.
MAX_PERIOD: Final = timedelta(days=31)
MAX_EICS_PER_REQUEST: Final = 10
# Seconds between requests. The API allows "max 1 request per 5 sec"; the
# margin covers differences between when a request is sent and received.
MIN_REQUEST_INTERVAL: Final = 6.0

COMMODITY_ELECTRICITY: Final = "ELECTRICITY"
COMMODITY_NATURAL_GAS: Final = "NATURAL_GAS"
