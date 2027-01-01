"""RGB light entity."""

from __future__ import annotations

from homeassistant.components.light import (
    ATTR_BRIGHTNESS, ATTR_EFFECT, ATTR_RGB_COLOR, ColorMode, LightEntity, LightEntityFeature,
)

from .entity import PironmanEntity


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    coordinator, entry_id = entry.runtime_data, entry.entry_id
    async_add_entities([
        PironmanRgbLight(coordinator, entry_id),
        *(PironmanPixelLight(coordinator, entry_id, index) for index in range(4)),
    ])


class PironmanRgbLight(PironmanEntity, LightEntity):
    """Control the four WS2812 LEDs as one Home Assistant light."""

    _attr_name = "RGB"
    _attr_icon = "mdi:led-strip-variant"
    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_color_mode = ColorMode.RGB

    def __init__(self, coordinator, entry_id) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_rgb"

    @property
    def is_on(self) -> bool:
        return bool(self.system.get("rgb_enable", False))

    @property
    def brightness(self) -> int | None:
        value = self.system.get("rgb_brightness")
        return round(max(0, min(100, value)) * 255 / 100) if isinstance(value, (int, float)) else None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        value = self.system.get("rgb_color")
        if not isinstance(value, str) or len(value.lstrip("#")) != 6:
            return None
        try:
            color = value.lstrip("#")
            return tuple(int(color[index:index + 2], 16) for index in (0, 2, 4))
        except ValueError:
            return None

    @property
    def effect_list(self) -> list[str]:
        return list(self.coordinator.rgb_effects)

    @property
    def effect(self) -> str | None:
        return self.system.get("rgb_style")

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_rgb("set-rgb-enable", {"enable": True})
        if ATTR_BRIGHTNESS in kwargs:
            await self.coordinator.async_set_rgb("set-rgb-brightness", {"brightness": round(kwargs[ATTR_BRIGHTNESS] * 100 / 255)})
        if ATTR_RGB_COLOR in kwargs:
            rgb = kwargs[ATTR_RGB_COLOR]
            await self.coordinator.async_set_rgb("set-rgb-color", {"color": "#{:02x}{:02x}{:02x}".format(*rgb)})
        if ATTR_EFFECT in kwargs:
            await self.coordinator.async_set_rgb("set-rgb-style", {"style": kwargs[ATTR_EFFECT]})

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_rgb("set-rgb-enable", {"enable": False})


class PironmanPixelLight(PironmanEntity, LightEntity):
    """Control one pixel when the strip is in manual mode."""

    _attr_supported_color_modes = {ColorMode.RGB}
    _attr_color_mode = ColorMode.RGB

    def __init__(self, coordinator, entry_id, index: int) -> None:
        super().__init__(coordinator, entry_id)
        self._index = index
        self._attr_name = f"LED {index + 1}"
        self._attr_unique_id = f"{entry_id}_rgb_pixel_{index}"

    @property
    def _pixel_state(self) -> dict:
        return self.coordinator.data.get("pixels") or {}

    @property
    def _pixel(self) -> dict:
        pixels = self._pixel_state.get("pixels", [])
        return pixels[self._index] if len(pixels) > self._index else {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._pixel)

    @property
    def is_on(self) -> bool:
        state = self._pixel_state
        return bool(state.get("active") and state.get("enabled") and self._pixel.get("on"))

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        rgb = self._pixel.get("rgb")
        return tuple(rgb) if rgb is not None else None

    @property
    def brightness(self) -> int | None:
        return self._pixel.get("brightness")

    async def async_turn_on(self, **kwargs) -> None:
        update = {"index": self._index, "on": True}
        if ATTR_RGB_COLOR in kwargs:
            update["rgb"] = kwargs[ATTR_RGB_COLOR]
        if ATTR_BRIGHTNESS in kwargs:
            update["brightness"] = kwargs[ATTR_BRIGHTNESS]
        await self.coordinator.async_set_pixel(update)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_pixel({"index": self._index, "on": False})

