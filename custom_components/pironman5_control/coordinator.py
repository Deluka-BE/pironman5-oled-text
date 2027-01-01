"""Update coordinator for Pironman state."""

from __future__ import annotations

from asyncio import Lock
from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import PironmanApi, PironmanApiError
from .const import DOMAIN, RGB_STYLES, UPDATE_INTERVAL_SECONDS


class PironmanCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch the state exposed by the existing Pironman dashboard API."""

    def __init__(self, hass: HomeAssistant, api: PironmanApi, entry: ConfigEntry) -> None:
        super().__init__(
            hass, logging.getLogger(DOMAIN), name=DOMAIN, config_entry=entry,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        )
        self.api = api
        self._pixel_io = Lock()

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            config, oled = await self.api.async_get("get-config"), await self.api.async_get("get-oled-text")
            async with self._pixel_io:
                pixels = await self.api.async_get("rgb-pixels", allow_missing=True)
        except PironmanApiError as err:
            raise UpdateFailed(str(err)) from err
        system = config.get("system", {}) if isinstance(config, dict) else {}
        return {"system": system, "oled": oled if isinstance(oled, dict) else {}, "pixels": pixels}

    @property
    def rgb_effects(self) -> tuple[str, ...]:
        pixels = self.data.get("pixels") or {}
        effects = pixels.get("effects")
        if not isinstance(effects, list):
            return RGB_STYLES
        return RGB_STYLES + tuple(effect for effect in effects if isinstance(effect, str))

    async def async_set_rgb(self, endpoint: str, payload: dict[str, Any]) -> None:
        await self.api.async_post(endpoint, payload)
        await self.async_request_refresh()

    async def async_set_pixel(self, payload: dict[str, Any]) -> None:
        # Apply the add-on's readback immediately, in the order commands are sent.
        async with self._pixel_io:
            pixels = await self.api.async_post("rgb-pixels", payload)
            self.async_set_updated_data({**self.data, "pixels": pixels})

    async def async_set_oled_enabled(self, enabled: bool) -> None:
        await self.api.async_post("set-oled-enable", {"enable": enabled})
        await self.async_request_refresh()

    async def async_set_oled_text(self, message: dict[str, Any]) -> None:
        await self.api.async_post("set-oled-text", message)
        await self.async_request_refresh()

    async def async_clear_oled_text(self) -> None:
        await self.api.async_post("clear-oled-text", {})
        await self.async_request_refresh()

