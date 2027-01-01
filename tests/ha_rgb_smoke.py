"""HA Core service → Flask → Pironman smoke test. All hardware and shutdown are faked.

Run with Home Assistant Core, Flask, Pillow, and the pinned upstream source
files named in the usage below. The Flask transport runs in-process.
"""
import asyncio
import importlib.util
import json
import logging
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch
from urllib.parse import urlsplit

from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.setup import async_setup_component

from test_oled import module as upstream_oled
from test_rgb_pixels import COLORS, CONFIG, FakeStrip, ROOT


def module(name, **values):
    result = ModuleType(name)
    vars(result).update(values)
    return result


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


class FakeFan:
    def __init__(self, config, **kwargs):
        self.mode = config["gpio_fan_mode"]

    def update_config(self, config):
        self.mode = config.get("gpio_fan_mode", self.mode)

    def set_debug_level(self, level):
        pass

    def set_on_state_changed(self, callback):
        self.callback = callback

    def close(self):
        pass


class FakeDatabase:
    def __init__(self, *args, **kwargs):
        pass

    def set_debug_level(self, level):
        pass


def merge_dict(base, update):
    merged = dict(base)
    for key, value in update.items():
        merged[key] = merge_dict(base.get(key, {}), value) if isinstance(value, dict) else value
    return merged


def start_candidate(upstream, directory):
    import launch

    def no_shutdown():
        raise AssertionError("Unexpected call to the upstream shutdown function")

    peripherals = ["oled", "ws2812", "gpio_fan_mode"]
    for name, version in launch.EXPECTED.items():
        sys.modules[name] = module(name, __path__=[], __version__=version)
        sys.modules[f"{name}.version"] = module(f"{name}.version", __version__=version)
    sys.modules.update({
        "board": module("board", SPI=object),
        "neopixel_spi": module("neopixel_spi", NeoPixel_SPI=FakeStrip, GRB="GRB"),
        "sf_rpi_status": module("sf_rpi_status", shutdown=no_shutdown, get_disks=list, get_ips=list),
        "pm_auto.utils": module(
            "pm_auto.utils", log_error=lambda f: f,
            has_common_items=lambda a, b: bool(set(a) & set(b)),
            map_value=lambda x, a, b, c, d: (x - a) * (d - c) / (b - a) + c,
        ),
        "pm_auto.fan_control": module("pm_auto.fan_control", FanControl=FakeFan, FANS=["gpio_fan_mode"]),
        "pm_auto.vibration_switch": module("pm_auto.vibration_switch", VibrationSwitch=object),
        "pm_auto.oled": module("pm_auto.oled", OLED=upstream_oled.OLED),
        "flask_cors": module("flask_cors", CORS=lambda app: None, cross_origin=lambda: lambda f: f),
        "pm_dashboard.data_logger": module("pm_dashboard.data_logger", DataLogger=FakeDatabase),
        "pm_dashboard.database": module("pm_dashboard.database", Database=FakeDatabase),
        "pm_dashboard.utils": module("pm_dashboard.utils", log_error=lambda f: f, merge_dict=merge_dict),
        "pironman5.utils": module("pironman5.utils", log_error=lambda f: f, merge_dict=merge_dict),
        "pironman5.logger": module("pironman5.logger", create_get_child_logger=lambda _: logging.getLogger),
        "pironman5.variants": module(
            "pironman5.variants", ID="pironman5", NAME="Pironman 5", PRODUCT_VERSION="",
            PERIPHERALS=peripherals, SYSTEM_DEFAULT_CONFIG=dict(
                CONFIG, data_interval=1, oled_enable=True, oled_sleep_timeout=0, gpio_fan_mode=3
            ),
        ),
    })
    driver = load("pm_auto.ws2812", ROOT / "tests" / "upstream_ws2812.py")
    driver.path = module("fake_path", exists=lambda path: path == "/dev/spidev0.0")
    load("pm_auto.pm_auto", upstream / "upstream_pm_auto.py")
    with patch("importlib.resources.files", return_value=directory):
        dashboard = load("pm_dashboard.pm_dashboard", upstream / "upstream_pm_dashboard.py")
        service_module = load("pironman5.pironman5", upstream / "upstream_pironman5.py")

    config_path = directory / "pironman.json"
    started = []
    with patch.object(service_module.Pironman5, "start", lambda instance: started.append(instance)):
        launch.main(config_path, directory / "nonexistent-seed.json")
    assert len(started) == 1
    return started[0], dashboard.__app__, config_path


class LocalResponse:
    def __init__(self, response):
        self.status = response.status_code
        self.reason = response.status
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self, **kwargs):
        return self.response.get_json()


class LocalSession:
    def __init__(self, app):
        self.app = app
        self.legacy = False
        self.no_effects = False

    def request(self, method, url, *, timeout, **kwargs):
        path = urlsplit(url).path
        client = self.app.test_client()
        if self.legacy and path.endswith("/rgb-pixels"):
            path = "/missing"
        response = client.open(path, method=method.upper(), **kwargs)
        if self.no_effects and method.upper() == "GET" and path.endswith("/rgb-pixels"):
            payload = response.get_json()
            payload["data"].pop("effects", None)
            response = self.app.json.response(payload)
        return LocalResponse(response)


async def exercise_ha(directory, app, service, config_path, old_components=None):
    shutil.copytree(old_components or ROOT / "custom_components", directory / "custom_components")
    hass = HomeAssistant(str(directory))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    hass.config_entries = ConfigEntries(hass, {})
    assert await async_load_base_functionality(hass)
    session = LocalSession(app)
    shutdown_calls = []

    async def fake_shutdown(call):
        shutdown_calls.append(call.service)

    hass.services.async_register("hassio", "host_shutdown", fake_shutdown)
    try:
        # Match the production short-press event and route it only to the fake shutdown.
        assert await async_setup_component(hass, "automation", {"automation": [{
            "alias": "Simulated Pironman power button",
            "triggers": [{"trigger": "event", "event_type": "power_button", "event_data": {"state": "short_press"}}],
            "actions": [{"action": "hassio.host_shutdown"}],
        }]})
        await hass.async_start()
        with patch("homeassistant.helpers.aiohttp_client.async_get_clientsession", return_value=session):
            form = await hass.config_entries.flow.async_init("pironman5_control", context={"source": "user"})
            result = await hass.config_entries.flow.async_configure(
                form["flow_id"], {"host": "simulated-pironman", "port": 34001}
            )
            await hass.async_block_till_done()
        assert result["type"] == "create_entry", result
        entry = result["result"]

        async def call(domain, action, entity_id, **data):
            await hass.services.async_call(domain, action, {"entity_id": entity_id, **data}, blocking=True)

        async def refresh():
            # Run the next coordinator poll without waiting for its debounce interval.
            await entry.runtime_data.async_refresh()

        def state(entity_id):
            result = hass.states.get(entity_id)
            assert result is not None, entity_id
            return result

        group = "light.pironman_5_rgb"
        pixels = [f"light.pironman_5_led_{i}" for i in range(1, 5)]
        effect = "select.pironman_5_rgb_effect"
        speed = "number.pironman_5_rgb_effect_speed"
        assert state(group).state == "on"
        registry = entity_registry.async_get(hass)
        assert registry.async_get(group).unique_id == f"{entry.entry_id}_rgb"
        assert [registry.async_get(p).unique_id for p in pixels] == [
            f"{entry.entry_id}_rgb_pixel_{index}" for index in range(4)
        ]
        for entity_id, rgb in zip(pixels, COLORS, strict=True):
            await call("light", "turn_on", entity_id, rgb_color=rgb)
        actual = [state(p).attributes["rgb_color"] for p in pixels]
        assert actual == list(COLORS), (actual, app.test_client().get("/api/v1.0/rgb-pixels").json)
        await call("light", "turn_on", pixels[1], rgb_color=(10, 20, 30))
        assert [state(p).attributes["rgb_color"] for p in pixels] == [COLORS[0], (10, 20, 30), *COLORS[2:]]
        await call("light", "turn_off", group)
        await refresh()
        assert all(state(p).state == "off" for p in pixels)
        await call("light", "turn_on", group, brightness=128)
        await refresh()
        assert all(state(p).state == "on" for p in pixels)
        assert state(group).attributes["brightness"] == 128
        await call("number", "set_value", speed, value=21)
        await call("select", "select_option", effect, option="breathing")
        await refresh()
        assert state(effect).state == "breathing" and float(state(speed).state) == 21
        assert all(state(p).state == "off" for p in pixels)
        await call("light", "turn_on", group, rgb_color=(5, 6, 7))
        await refresh()
        assert state(group).attributes["rgb_color"] == (5, 6, 7)
        assert "pixels" not in json.loads(config_path.read_text())["system"]

        await call("text", "set_value", "text.pironman_5_oled_text", value="Smoke test")
        client = app.test_client()
        assert client.get("/api/v1.0/get-oled-text").json["data"]["lines"] == ["Smoke test"]
        service.pm_auto.oled.run()
        assert service.pm_auto.oled.oled.frames[-1].getbbox()
        await call("button", "press", "button.pironman_5_oled_clear")
        assert not client.get("/api/v1.0/get-oled-text").json["data"]["active"]
        service.pm_auto.oled.run()
        assert service.pm_auto.oled.normal_count == 1
        assert client.post("/api/v1.0/set-fan-mode", json={"fan_mode": 2}).json["status"]
        assert service.pm_auto.fan.mode == 2
        assert not shutdown_calls
        hass.bus.async_fire("power_button", {"state": "short_press"})
        await hass.async_block_till_done()
        assert shutdown_calls == ["host_shutdown"]

        if old_components is None:
            from rgb_effects import EFFECTS, render_effect

            assert all(style in state(group).attributes["effect_list"] for style in EFFECTS)
            assert all(style in state(effect).attributes["options"] for style in EFFECTS)
            driver = service.pm_auto.ws2812
            for style in EFFECTS:
                await call("select", "select_option", effect, option=style)
                await refresh()
                assert state(group).attributes["effect"] == style
                assert state(effect).state == style
                assert not any(state(p).state == "on" for p in pixels)

            await call("light", "turn_on", group, effect="Scanner", brightness=102)
            await call("number", "set_value", speed, value=67)
            await refresh()
            assert state(group).attributes["effect"] == "Scanner"
            assert state(group).attributes["brightness"] == 102
            assert float(state(speed).state) == 67
            driver.running = True

            def stop_after_frame(delay):
                assert delay == 0.05
                driver.running = False

            with patch("rgb_pixels.monotonic", return_value=12), patch("rgb_pixels.sleep", stop_after_frame):
                driver.loop()
            assert driver.strip.frames[-1] == tuple(render_effect("Scanner", 0, 40))
            await call("light", "turn_on", pixels[2], rgb_color=(10, 20, 30))
            assert state(pixels[2]).state == "on"
            await call("select", "select_option", effect, option="Scanner")
            await refresh()
            assert state(pixels[2]).state == "off"

            session.no_effects = True
            await refresh()
            assert not any(style in state(effect).attributes["options"] for style in EFFECTS)
            assert "breathing" in state(effect).attributes["options"]

        if old_components is not None:
            client.post("/api/v1.0/set-rgb-style", json={"style": "Ember"})
            await refresh()
            assert state(group).state == "on"
            await call("light", "turn_off", group)
            await refresh()
            assert state(group).state == "off"
            await call("light", "turn_on", group, brightness=128)
            await refresh()
            assert state(group).attributes["brightness"] == 128
            await call("select", "select_option", effect, option="breathing")
            await refresh()
            assert state(effect).state == "breathing"

        session.legacy = True
        await refresh()
        await hass.async_block_till_done()
        assert all(state(p).state == "unavailable" for p in pixels)
        await call("light", "turn_off", group)
        await refresh()
        assert state(group).state == "off"
    finally:
        await hass.async_stop(force=True)


def main(upstream, old_components=None):
    with TemporaryDirectory(prefix="pironman-ha-smoke-") as workdir:
        directory = Path(workdir)
        service, app, config = start_candidate(upstream, directory)
        try:
            asyncio.run(exercise_ha(directory, app, service, config, old_components))
            client = app.test_client()
            client.post("/api/v1.0/set-rgb-enable", json={"enable": True})
            assert client.post("/api/v1.0/rgb-pixels", json={"colors": COLORS}).json["data"]["active"]
            saved = json.loads(config.read_text())["system"]
        finally:
            service.pm_auto.stop()
        fresh, app, config = start_candidate(upstream, directory)
        try:
            assert json.loads(config.read_text())["system"] == saved
            assert fresh.pm_auto.ws2812.style == ("breathing" if old_components else "Scanner")
            if old_components is None:
                assert fresh.pm_auto.ws2812.speed == 67
                assert fresh.pm_auto.ws2812.brightness == 40
            assert app.test_client().get("/api/v1.0/rgb-pixels").json["data"]["active"] is False
        finally:
            fresh.pm_auto.stop()
    print("PASS: launcher, HA RGB/group service calls, OLED, fan, simulated short power press, legacy API, restart")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit("Usage: python tests/ha_rgb_smoke.py UPSTREAM_FIXTURES [LEGACY_CUSTOM_COMPONENTS]")
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve() if len(sys.argv) == 3 else None)
