"""Flask entry point and upstream WS2812 1.2.5 exercised with a fake SPI strip."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pironman5_text"))

from api import register


class FakeStrip:
    def __init__(self, _spi, count, *, pixel_order, auto_write):
        assert pixel_order == "GRB" and not auto_write
        self.pixels = [(0, 0, 0)] * count
        self.frames = []

    def __len__(self):
        return len(self.pixels)

    def __setitem__(self, index, color):
        self.pixels[index] = tuple(color)

    def fill(self, color):
        self.pixels[:] = [(0, 0, 0) if color == 0 else tuple(color)] * len(self)

    def show(self):
        self.frames.append(tuple(self.pixels))


def load_driver():
    package = ModuleType("pixel_fixture")
    package.__path__ = []
    spec = importlib.util.spec_from_file_location(
        "pixel_fixture.ws2812", ROOT / "tests" / "upstream_ws2812.py"
    )
    upstream = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "pixel_fixture": package,
        "pixel_fixture.utils": SimpleNamespace(
            map_value=lambda x, a, b, c, d: (x - a) * (d - c) / (b - a) + c
        ),
        "board": SimpleNamespace(SPI=object),
        "neopixel_spi": SimpleNamespace(NeoPixel_SPI=FakeStrip, GRB="GRB"),
    }):
        spec.loader.exec_module(upstream)
    upstream.path = SimpleNamespace(exists=lambda p: p == "/dev/spidev0.0")
    return upstream


CONFIG = {
    "rgb_led_count": 4,
    "rgb_color": "#102030",
    "rgb_brightness": 100,
    "rgb_enable": True,
    "rgb_style": "solid",
    "rgb_speed": 50,
}
COLORS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 128, 0))
PATH = "/api/v1.0/rgb-pixels"


class PixelTests(unittest.TestCase):
    def setUp(self):
        import rgb_pixels

        self.upstream = load_driver()
        self.driver_type = rgb_pixels.make_pixel_ws2812(
            self.upstream.WS2812, self.upstream.RGB_STYLES
        )
        self.driver = self.driver_type(CONFIG)
        app = Flask(__name__)
        register(app, None, self.driver)
        self.app = app
        self.client = self.app.test_client()
        self.rgb_pixels = rgb_pixels

    def read(self):
        return self.client.get(PATH).json["data"]

    def render(self, cycles=1, driver=None):
        driver = driver or self.driver
        driver.strip.frames.clear()
        driver.running = True
        remaining = cycles

        def finish_after_cycles(_seconds):
            nonlocal remaining
            remaining -= 1
            if remaining == 0:
                driver.running = False

        with (
            patch.object(self.rgb_pixels, "sleep", finish_after_cycles),
            patch.object(self.upstream, "time", SimpleNamespace(sleep=finish_after_cycles)),
        ):
            driver.loop()
        self.assertEqual(len(driver.strip.frames), cycles)
        return driver.strip.frames

    def test_frame_and_partial_update_survive_solid_cycles(self):
        self.assertEqual(self.client.post(PATH, json={"colors": COLORS}).status_code, 200)
        self.assertEqual(self.render(4), [COLORS] * 4)
        self.assertEqual(self.client.post(PATH, json={"index": 1, "rgb": [1, 2, 3]}).status_code, 200)
        updated = (COLORS[0], (1, 2, 3), COLORS[2], COLORS[3])
        self.assertEqual(self.render(4), [updated] * 4)
        self.assertEqual([p["rgb"] for p in self.read()["pixels"]], list(map(list, updated)))

    def test_global_off_brightness_and_legacy_effect(self):
        self.client.post(PATH, json={"colors": COLORS})
        self.driver.update_config({"rgb_brightness": 50, "rgb_speed": 21})
        scaled = tuple(tuple(channel // 2 for channel in rgb) for rgb in COLORS)
        self.assertEqual(self.render(), [scaled])
        self.driver.update_config({"rgb_enable": False})
        self.assertEqual(self.render(), [((0, 0, 0),) * 4])
        self.assertFalse(self.read()["enabled"])
        self.driver.update_config({"rgb_enable": True})
        self.assertEqual(self.render(), [scaled])
        self.driver.update_config({"rgb_style": "breathing"})
        self.assertFalse(self.read()["active"])
        self.assertEqual(self.driver.speed, 21)
        self.assertTrue(all(len(set(frame)) == 1 for frame in self.render(3)))

    def test_invalid_frame_does_not_replace_state_and_restart_uses_group(self):
        self.client.post(PATH, json={"colors": COLORS})
        for data in (
            {"colors": COLORS[:3]}, {"index": 4, "rgb": [1, 2, 3]},
            {"index": False, "on": True}, {"index": 0, "rgb": [256, 2, 3]},
            {"index": 0, "rgb": [1, 2, 3], "on": "yes"},
            {"index": 0, "brightness": True},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(PATH, json=data).status_code, 400)
        self.assertEqual(self.render(), [COLORS])
        fresh = self.driver_type(CONFIG)
        self.assertFalse(fresh.pixel_status()["active"])
        self.assertEqual(self.render(driver=fresh), [((16, 32, 48),) * 4])

    def test_pixel_off_retains_its_color_for_next_turn_on(self):
        self.client.post(PATH, json={"colors": COLORS})
        self.client.post(PATH, json={"index": 3, "on": False})
        self.assertEqual(self.render(), [(*COLORS[:3], (0, 0, 0))])
        self.assertEqual(self.read()["pixels"][3]["rgb"], list(COLORS[3]))
        self.client.post(PATH, json={"index": 3, "on": True, "brightness": 128})
        self.assertEqual(self.render(), [(*COLORS[:3], (128, 64, 0))])

    def test_concurrent_partial_updates_keep_all_four_pixels(self):
        def update(item):
            index, rgb = item
            with self.app.test_client() as client:
                return client.post(PATH, json={"index": index, "rgb": rgb}).status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(update, enumerate(COLORS))), [200] * 4)
        self.assertEqual(self.render(), [COLORS])

    def test_reselecting_saved_group_effect_exits_manual_mode(self):
        self.client.post(PATH, json={"index": 0, "on": False})
        self.assertFalse(self.read()["active"])
        self.client.post(PATH, json={"colors": COLORS})
        self.driver.update_config({"rgb_style": "solid"})
        self.assertFalse(self.read()["active"])
        self.assertEqual(self.render(), [((16, 32, 48),) * 4])

    def test_all_legacy_effects_render_like_the_upstream_driver(self):
        for style in self.upstream.RGB_STYLES:
            with self.subTest(style=style):
                settings = dict(CONFIG, rgb_style=style, rgb_brightness=44, rgb_speed=21)
                stock = self.upstream.WS2812(settings)
                candidate = self.driver_type(settings)
                self.assertEqual(self.render(3, candidate), self.render(3, stock))

    def test_original_palettes_are_deterministic_and_bounded(self):
        from rgb_effects import EFFECTS, render_effect

        for style in EFFECTS:
            frame = render_effect(style, 0.73, 100, 0.5)
            self.assertEqual(frame, render_effect(style, 0.73, 100, 0.5))
            self.assertNotEqual(frame, render_effect(style, 1.16, 100, 0.5))
            self.assertGreater(len(set(frame)), 1)
            self.assertTrue(all(0 <= channel <= 255 for rgb in frame for channel in rgb))
            self.assertEqual(render_effect(style, 0.73, 0, 0.5), [(0, 0, 0)] * 4)
        for style in ("Ember", "Aurora"):
            for step in range(200):
                first = render_effect(style, step / 20, 100)
                second = render_effect(style, (step + 1) / 20, 100)
                self.assertLess(max(abs(a - b) for rgb1, rgb2 in zip(first, second)
                                    for a, b in zip(rgb1, rgb2)), 18)

    def test_scanner_head_and_tail_follow_strip_order(self):
        from rgb_effects import render_effect

        for phase, head in ((0, 0), (0.5, 1), (1, 2), (1.5, 3), (2, 2), (2.5, 1), (3, 0)):
            levels = [rgb[0] for rgb in render_effect("Scanner", phase, 100)]
            self.assertEqual(levels.index(max(levels)), head)
        outbound = render_effect("Scanner", 1, 100)
        inbound = render_effect("Scanner", 2, 100)
        self.assertGreater(outbound[1][0], outbound[3][0])
        self.assertGreater(inbound[3][0], inbound[1][0])

    def test_temperature_limits_and_reader_failures(self):
        import rgb_effects

        for value in (None, float("nan"), float("inf"), -1, 121, 40):
            self.assertEqual(rgb_effects.temperature_heat(value), 0)
        self.assertEqual(rgb_effects.temperature_heat(60), 0.5)
        self.assertEqual(rgb_effects.temperature_heat(80), 1)
        self.assertEqual(rgb_effects.temperature_heat(95), 1)
        from unittest.mock import Mock
        for raw, expected in (("63500\n", 63.5), ("invalid", None), (OSError(), None)):
            reader = Mock(side_effect=raw if isinstance(raw, Exception) else None, return_value=raw)
            with patch.object(rgb_effects, "CPU_TEMPERATURE", SimpleNamespace(read_text=reader)):
                self.assertEqual(rgb_effects.read_cpu_temperature(), expected)

    def test_temperature_is_sampled_sparsely_and_fades_on_failure(self):
        self.driver.update_config({"rgb_style": "Temperature Ember"})
        times = (0, 0.05, 0.10, 2.0, 2.05)
        with (
            patch.object(self.rgb_pixels, "monotonic", side_effect=times),
            patch.object(self.rgb_pixels, "read_cpu_temperature", side_effect=(80, None)) as reader,
        ):
            self.render(len(times))
        self.assertEqual(reader.call_count, 2)
        self.assertEqual(self.driver._target_heat, 0)
        self.assertTrue(0 < self.driver._heat < 1)

    def test_new_mode_keeps_speed_brightness_power_and_manual_priority(self):
        from rgb_effects import EFFECTS, effect_rate, render_effect

        self.assertEqual(self.read()["effects"], list(EFFECTS))
        self.driver.update_config({"rgb_style": "Scanner", "rgb_brightness": 42, "rgb_speed": 0})
        with patch.object(self.rgb_pixels, "monotonic", side_effect=(10, 10.1, 10.2, 600)):
            initial, slow = self.render(2)
            self.assertEqual(initial, tuple(render_effect("Scanner", 0, 42)))
            self.assertEqual(slow, tuple(render_effect("Scanner", 0.1 * effect_rate(0), 42)))
            self.driver.update_config({"rgb_speed": 100})
            self.assertEqual(self.render()[0], tuple(render_effect(
                "Scanner", 0.1 * (effect_rate(0) + effect_rate(100)), 42)))
            self.driver.update_config({"rgb_enable": False})
            self.assertEqual(self.render()[0], ((0, 0, 0),) * 4)
            self.driver.update_config({"rgb_enable": True})
            self.assertEqual(self.render()[0], tuple(render_effect(
                "Scanner", 0.1 * (effect_rate(0) + effect_rate(100)), 42)))
        self.client.post(PATH, json={"colors": COLORS})
        self.assertEqual(self.render()[0], tuple(tuple(channel * 42 // 100 for channel in rgb) for rgb in COLORS))
        self.driver.update_config({"rgb_style": "Scanner"})
        self.assertFalse(self.read()["active"])
        self.assertEqual(self.render()[0], initial)
        self.driver.update_config({"rgb_style": "solid"})
        self.assertEqual(self.render()[0], ((6, 13, 20),) * 4)

    def test_other_strip_lengths_leave_group_control_available(self):
        driver = self.driver_type(dict(CONFIG, rgb_led_count=5))
        app = Flask(__name__)
        register(app, None, driver)
        client = app.test_client()
        self.assertIsNone(client.get(PATH).json["data"])
        self.assertEqual(client.post(PATH, json={"colors": COLORS}).status_code, 503)
        self.assertEqual(self.render(driver=driver), [((16, 32, 48),) * 5])
