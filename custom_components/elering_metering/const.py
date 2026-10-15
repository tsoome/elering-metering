"""Constants for the Elering metering integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "elering_metering"

API_BASE_URL: Final = "https://estfeed.elering.ee"
TOKEN_URL: Final = (
    "https://kc.elering.ee/realms/elering-sso/protocol/openid-connect/token"
)

CONF_CLIENT_ID: Final = "client_id"
CONF_CLIENT_SECRET: Final = "client_secret"
CONF_METERING_POINTS: Final = "metering_points"
CONF_BACKFILL_DAYS: Final = "backfill_days"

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
