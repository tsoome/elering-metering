"""Tests for the bundled brand images."""

from __future__ import annotations

from http import HTTPStatus

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest

from custom_components.elering_metering.const import DOMAIN


@pytest.mark.parametrize("image", ["icon.png", "icon@2x.png", "logo.png"])
async def test_brand_images_served(
    hass: HomeAssistant, hass_client, image: str
) -> None:
    """Home Assistant serves the brand images bundled with the integration."""
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()

    resp = await client.get(
        f"/api/brands/integration/{DOMAIN}/{image}", params={"placeholder": "no"}
    )

    assert resp.status == HTTPStatus.OK
    assert resp.content_type == "image/png"
