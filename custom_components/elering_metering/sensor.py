"""Sensors for the Elering metering integration.

The sensors summarize the most recent readings. Hourly history is imported
into long-term statistics by the coordinator; use those statistics (not these
sensors) in the Energy dashboard.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import COMMODITY_NATURAL_GAS, DOMAIN
from .coordinator import (
    QUANTITIES,
    EleringConfigEntry,
    EleringCoordinator,
    MeteringPointData,
    Quantity,
    QuantitySummary,
)

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class EleringSensorDescription(SensorEntityDescription):
    """Describes an Elering quantity sensor."""

    value_fn: Callable[[QuantitySummary], float | None]
    attrs_fn: Callable[[QuantitySummary], dict[str, Any]] = lambda _: {}


def _device_class(quantity: Quantity) -> SensorDeviceClass:
    if quantity.unit_class == "energy":
        return SensorDeviceClass.ENERGY
    return SensorDeviceClass.GAS


def _descriptions(quantity: Quantity) -> tuple[EleringSensorDescription, ...]:
    return (
        EleringSensorDescription(
            key=f"{quantity.key}_last_day",
            translation_key=f"{quantity.key}_last_day",
            device_class=_device_class(quantity),
            native_unit_of_measurement=quantity.unit,
            suggested_display_precision=2,
            value_fn=lambda s: s.last_day,
            attrs_fn=lambda s: {
                "date": s.last_day_date.isoformat() if s.last_day_date else None
            },
        ),
        EleringSensorDescription(
            key=f"{quantity.key}_this_month",
            translation_key=f"{quantity.key}_this_month",
            device_class=_device_class(quantity),
            native_unit_of_measurement=quantity.unit,
            suggested_display_precision=2,
            value_fn=lambda s: s.this_month,
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EleringConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Elering sensors."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = []
    for eic, point in coordinator.data.items():
        entities.append(EleringLatestReadingSensor(coordinator, eic))
        # Readings may still be missing right after setup, so the quantities
        # typical for the commodity are always created.
        expected = (
            {"consumption_volume"}
            if point.commodity_type == COMMODITY_NATURAL_GAS
            else {"consumption", "production"}
        )
        for quantity in QUANTITIES:
            if quantity.key not in point.quantities and quantity.key not in expected:
                continue
            entities.extend(
                EleringQuantitySensor(coordinator, eic, quantity, description)
                for description in _descriptions(quantity)
            )
    async_add_entities(entities)


class EleringEntity(CoordinatorEntity[EleringCoordinator]):
    """Base entity for a metering point."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: EleringCoordinator, eic: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._eic = eic
        commodity = coordinator.metering_points.get(eic, "")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, eic)},
            name=f"Metering point {eic}",
            manufacturer="Elering",
            model=(
                "Natural gas metering point"
                if commodity == COMMODITY_NATURAL_GAS
                else "Electricity metering point"
            ),
            serial_number=eic,
            configuration_url="https://estfeed.elering.ee/",
        )

    @property
    def point(self) -> MeteringPointData | None:
        """Return the data of this metering point."""
        return self.coordinator.data.get(self._eic)

    @property
    def available(self) -> bool:
        """Return if the entity has data."""
        return super().available and self.point is not None


class EleringQuantitySensor(EleringEntity, SensorEntity):
    """Aggregated consumption or production of a metering point."""

    entity_description: EleringSensorDescription

    def __init__(
        self,
        coordinator: EleringCoordinator,
        eic: str,
        quantity: Quantity,
        description: EleringSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, eic)
        self.entity_description = description
        self._quantity = quantity
        self._attr_unique_id = f"{eic}_{description.key}"

    @property
    def _summary(self) -> QuantitySummary | None:
        if (point := self.point) is None:
            return None
        return point.quantities.get(self._quantity.key)

    @property
    def native_value(self) -> float | None:
        """Return the sensor value."""
        if (summary := self._summary) is None:
            return None
        return self.entity_description.value_fn(summary)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes."""
        if (summary := self._summary) is None:
            return None
        return self.entity_description.attrs_fn(summary) or None


class EleringLatestReadingSensor(EleringEntity, SensorEntity):
    """Start time of the most recent interval with metering data."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "latest_reading"

    def __init__(self, coordinator: EleringCoordinator, eic: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, eic)
        self._attr_unique_id = f"{eic}_latest_reading"

    @property
    def native_value(self) -> datetime | None:
        """Return the sensor value."""
        if (point := self.point) is None:
            return None
        return point.latest_period_start

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes."""
        if (point := self.point) is None or point.error is None:
            return None
        return {"error": point.error}
