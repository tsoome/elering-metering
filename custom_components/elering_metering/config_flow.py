"""Config flow for the Elering metering integration."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util
import probatio

from .api import EleringAuthError, EleringClient, EleringError, MeteringPoint
from .const import (
    COMMODITY_NATURAL_GAS,
    CONF_BACKFILL_DAYS,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_MARGIN,
    CONF_METERING_POINTS,
    CONF_MONTHLY_FEE,
    CONF_NETWORK_DAY,
    CONF_NETWORK_NIGHT,
    CONF_OTHER_FEES,
    CONF_TRACK_COSTS,
    CONF_VAT,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_VAT,
    DOMAIN,
    MAX_BACKFILL_DAYS,
)

_LOGGER = logging.getLogger(__name__)

PORTAL_URL = "https://estfeed.elering.ee/account-settings/efkp-api-guide"

CREDENTIALS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_CLIENT_ID): TextSelector(),
        probatio.Required(CONF_CLIENT_SECRET): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)

USER_SCHEMA = CREDENTIALS_SCHEMA.extend(
    {
        probatio.Required(
            CONF_BACKFILL_DAYS, default=DEFAULT_BACKFILL_DAYS
        ): NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=MAX_BACKFILL_DAYS,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="days",
            )
        ),
    }
)


def _number(unit: str, minimum: float | None = None) -> NumberSelector:
    config = NumberSelectorConfig(
        step="any", mode=NumberSelectorMode.BOX, unit_of_measurement=unit
    )
    if minimum is not None:
        config["min"] = minimum
    return NumberSelector(config)


OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_TRACK_COSTS, default=False): BooleanSelector(),
        probatio.Required(CONF_MARGIN, default=0.0): _number("c/kWh"),
        probatio.Required(CONF_NETWORK_DAY, default=0.0): _number("c/kWh", 0),
        probatio.Required(CONF_NETWORK_NIGHT, default=0.0): _number("c/kWh", 0),
        probatio.Required(CONF_OTHER_FEES, default=0.0): _number("c/kWh", 0),
        probatio.Required(CONF_MONTHLY_FEE, default=0.0): _number("€", 0),
        probatio.Required(CONF_VAT, default=DEFAULT_VAT): _number("%", 0),
    }
)


def _commodity_label(commodity: str) -> str:
    return "natural gas" if commodity == COMMODITY_NATURAL_GAS else "electricity"


class EleringMeteringConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Elering metering."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> EleringOptionsFlow:
        """Return the options flow."""
        return EleringOptionsFlow()

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict[str, Any] = {}
        self._points: list[MeteringPoint] = []

    async def _async_fetch_points(
        self, client_id: str, client_secret: str, backfill_days: int
    ) -> list[MeteringPoint]:
        client = EleringClient(
            async_get_clientsession(self.hass), client_id, client_secret
        )
        now = dt_util.utcnow()
        return await client.async_get_metering_points(
            now - timedelta(days=backfill_days), now
        )

    async def _async_validate(
        self, user_input: dict[str, Any], backfill_days: int
    ) -> tuple[list[MeteringPoint], dict[str, str]]:
        errors: dict[str, str] = {}
        points: list[MeteringPoint] = []
        try:
            points = await self._async_fetch_points(
                user_input[CONF_CLIENT_ID].strip(),
                user_input[CONF_CLIENT_SECRET].strip(),
                backfill_days,
            )
        except EleringAuthError:
            errors["base"] = "invalid_auth"
        except EleringError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected exception")
            errors["base"] = "unknown"
        else:
            if not points:
                errors["base"] = "no_metering_points"
        return points, errors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the API key credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            client_id = user_input[CONF_CLIENT_ID].strip()
            await self.async_set_unique_id(client_id)
            self._abort_if_unique_id_configured()

            backfill_days = int(user_input[CONF_BACKFILL_DAYS])
            points, errors = await self._async_validate(user_input, backfill_days)
            if not errors:
                self._data = {
                    CONF_CLIENT_ID: client_id,
                    CONF_CLIENT_SECRET: user_input[CONF_CLIENT_SECRET].strip(),
                    CONF_BACKFILL_DAYS: backfill_days,
                }
                self._points = points
                if len(points) == 1:
                    return self._async_create(points)
                return await self.async_step_metering_points()

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
            description_placeholders={"url": PORTAL_URL},
        )

    async def async_step_metering_points(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose which metering points to add."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = set(user_input[CONF_METERING_POINTS])
            if selected:
                return self._async_create(
                    [p for p in self._points if p.eic in selected]
                )
            errors["base"] = "no_metering_points_selected"

        options = [
            SelectOptionDict(
                value=p.eic, label=f"{p.eic} ({_commodity_label(p.commodity_type)})"
            )
            for p in self._points
        ]
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_METERING_POINTS, default=[p.eic for p in self._points]
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="metering_points", data_schema=schema, errors=errors
        )

    def _async_create(self, points: list[MeteringPoint]) -> ConfigFlowResult:
        title = points[0].eic if len(points) == 1 else "Elering metering"
        return self.async_create_entry(
            title=title,
            data={
                **self._data,
                CONF_METERING_POINTS: {p.eic: p.commodity_type for p in points},
            },
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a rejected API key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new API key credentials."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            backfill_days = entry.data.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS)
            points, errors = await self._async_validate(user_input, backfill_days)
            if not errors:
                missing = set(entry.data[CONF_METERING_POINTS]) - {
                    p.eic for p in points
                }
                if missing:
                    _LOGGER.warning(
                        "New API key has no access to metering points: %s",
                        ", ".join(sorted(missing)),
                    )
                client_id = user_input[CONF_CLIENT_ID].strip()
                await self.async_set_unique_id(client_id)
                if (
                    other := self.hass.config_entries.async_entry_for_domain_unique_id(
                        DOMAIN, client_id
                    )
                ) is not None and other.entry_id != entry.entry_id:
                    return self.async_abort(reason="already_configured")
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=client_id,
                    data_updates={
                        CONF_CLIENT_ID: client_id,
                        CONF_CLIENT_SECRET: user_input[CONF_CLIENT_SECRET].strip(),
                    },
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                CREDENTIALS_SCHEMA,
                user_input or {CONF_CLIENT_ID: entry.data[CONF_CLIENT_ID]},
            ),
            errors=errors,
        )


class EleringOptionsFlow(OptionsFlowWithReload):
    """Configure the cost statistics."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the fees that make up the electricity price."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )
