"""The daemon's command handling and rendering, with OpenRGB and DDC replaced by fakes.

Every file the daemon touches lives under a temporary HOME, so these never read
or change your real settings, and nothing talks to hardware.
"""
import json
import os
import subprocess
import time

import pytest

from iridia import canvas
from iridia import daemon as daemon_mod
from iridia.daemon import clean_zone_cfg, pack_rgbw, reorder


class FakeOpenRGB:
    """Stands in for OpenRGBController: records what would have been sent."""

    def __init__(self, host=None, port=None):
        self.host = host or "127.0.0.1"
        self.client = None
        self.connected_since = None
        self.last_error = None
        self.no_devices_since = None
        self.devices = {}
        self.sent = []                # (device, colors, zones_config)

        self.frames = []              # (device, {zone: [(r, g, b), ...]}) from the animation thread
        self.real = {}                # device -> [zone names]: what list_devices() reports
        self.epoch = 1                # goes up when OpenRGB reconnects or its device list changes

    sizes: dict = {}                  # (device, zone) -> LEDs OpenRGB reports (0 when missing)
    resizable: bool = False           # whether its zones can be resized (an ARGB header)
    resized: list = []

    def list_devices(self):
        hi = 1024 if self.resizable else 0
        return [{"name": d, "zones": [{"name": z, "led_count": self.sizes.get((d, z), 0), "leds_min": 0,
                                       "leds_max": hi} for z in zs]} for d, zs in self.real.items()]

    def resize_zone(self, device, zone, size):
        if not self.resizable:
            return "not resizable"
        self.resized = [*self.resized, (device, zone, size)]
        self.sizes = {**self.sizes, (device, zone): size}
        return None

    def send_frames(self, device, frames):
        self.frames.append((device, {z: list(f) for z, f in frames.items()}))
        return True

    def send(self, device_name, colors, zones_config=None):
        self.sent.append((device_name, list(colors), zones_config))
        return True

    def disconnect(self):
        pass

    def last(self, device):
        for dev, colors, _ in reversed(self.sent):
            if dev == device:
                return colors
        return None


class FakeDDC:
    def __init__(self, bus_number=None, **kwargs):
        self.brightness = 100
        self.last_error = None
        self.available = False
        self.source, self.bus, self.choice, self.displays = None, None, bus_number, []
        self.polls = 0
        self.redetected = []

    def is_available(self):
        return self.available

    def get_brightness(self):
        self.polls += 1
        return self.brightness

    def redetect(self, choice="unchanged"):
        self.redetected.append(choice)
        if choice != "unchanged":
            self.choice = choice

    readings: dict = {}
    wanted: set = set()

    def set_wanted(self, buses):
        self.wanted = set(buses)

    def brightness_of(self, bus):
        return self.brightness if bus is None or bus == self.bus else self.readings.get(bus)


DEVICES = {
    # A flat, single-zone device (most ARGB headers)
    "Strip": {"led_count": 4, "pattern": "solid", "pattern_colors": ["ff0000"],
              "brightness_sync": False, "manual_brightness": 100},
    # A device with real zones; the name has dots on purpose
    "Hub v1.0": {"zones": {
        "A": {"led_count": 2, "pattern": "solid", "pattern_colors": ["00ff00"],
              "brightness_sync": False, "manual_brightness": 100},
        "B": {"led_count": 2, "pattern": "solid", "pattern_colors": ["0000ff"],
              "brightness_sync": False, "manual_brightness": 100},
    }},
}


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr("iridia.setups.CONFIG_DIR", str(tmp_path / ".config" / "iridia"))
    monkeypatch.setattr(daemon_mod, "OpenRGBController", FakeOpenRGB)
    monkeypatch.setattr(daemon_mod, "DDCController", FakeDDC)
    cfg_dir = tmp_path / ".config" / "iridia"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(json.dumps({"devices": DEVICES}))
    dm = daemon_mod.Daemon()
    yield dm
    dm.ipc.stop()


def _cmd(d, cmd, **kw):
    return d.handle_command(dict(kw, cmd=cmd))


# ----------------------------------------------------------------- commands

def test_ping_and_unknown(d):
    assert _cmd(d, "ping")["ok"] is True
    resp = _cmd(d, "no_such_thing")
    assert resp == {"ok": False, "error": "unknown command: no_such_thing"}


def test_status_works_without_openrgb(d):
    resp = _cmd(d, "status")
    assert resp["ok"] is True
    assert resp["openrgb_connected"] is False
    assert set(resp["device_configs"]) == {"Strip", "Hub v1.0"}


def test_zone_pattern_goes_to_zone_or_flat_device(d):
    assert _cmd(d, "set_zone_pattern", device="Hub v1.0", zone="A", pattern="gradient")["ok"]
    assert d.config.get(("devices", "Hub v1.0", "zones", "A", "pattern")) == "gradient"
    assert d.config.get(("devices", "Hub v1.0", "zones", "B", "pattern")) == "solid"
    # A flat device stores it on the device, and must not grow a "zones" section
    assert _cmd(d, "set_zone_pattern", device="Strip", zone="Strip", pattern="segments")["ok"]
    assert d.config.get(("devices", "Strip", "pattern")) == "segments"
    assert "zones" not in d.config.get(("devices", "Strip"))


def test_zone_pattern_rejects_bad_input(d):
    assert not _cmd(d, "set_zone_pattern", device="Nope", zone="", pattern="solid")["ok"]
    assert not _cmd(d, "set_zone_pattern", device="Strip", zone="", pattern="rainbow")["ok"]


def test_changing_pattern_drops_stops(d):
    assert _cmd(d, "set_zone_pattern_params", device="Strip", zone="",
                params={"stops": [0.25], "reverse": 1})["ok"]
    assert d.config.get(("devices", "Strip", "pattern_params")) == {"stops": [0.25], "reverse": True}
    _cmd(d, "set_zone_pattern", device="Strip", zone="", pattern="gradient")
    assert d.config.get(("devices", "Strip", "pattern_params")) == {"reverse": True}


def test_pattern_params_validation(d):
    assert not _cmd(d, "set_zone_pattern_params", device="Strip", zone="", params="x")["ok"]
    assert not _cmd(d, "set_zone_pattern_params", device="Strip", zone="", params={"stops": ["a"]})["ok"]
    _cmd(d, "set_zone_pattern_params", device="Strip", zone="", params={"stops": [5, -1]})
    assert d.config.get(("devices", "Strip", "pattern_params", "stops")) == [1.0, 0.0]


def test_zone_colors_validation(d):
    assert _cmd(d, "set_zone_colors", device="Strip", zone="", indices=[1, "#ABCDEF"])["ok"]
    assert d.config.get(("devices", "Strip", "pattern_colors")) == [1, "abcdef"]
    for bad in ([], [True], [-1], ["nothex"], "ff0000"):
        assert not _cmd(d, "set_zone_colors", device="Strip", zone="", indices=bad)["ok"], bad


def test_zone_mode_validation(d):
    assert _cmd(d, "set_zone_mode", device="Strip", zone="", mode="palette")["ok"]
    assert not _cmd(d, "set_zone_mode", device="Strip", zone="", mode="vivid")["ok"]


def test_unknown_zone_on_zoned_device_is_an_error_reply(d):
    for cmd, kw in (("set_zone_pattern", {"pattern": "solid"}), ("set_zone_colors", {"indices": [0]}),
                    ("set_zone_manual_brightness", {"value": 50}), ("set_zone_enabled", {"enabled": False})):
        resp = _cmd(d, cmd, device="Hub v1.0", zone="Z", **kw)
        assert resp == {"ok": False, "error": "zone 'Z' not found on 'Hub v1.0'"}, cmd
    assert "Z" not in d.config.get(("devices", "Hub v1.0", "zones"))


def test_set_all(d):
    resp = _cmd(d, "set_all", field="manual_brightness", value=40)
    assert resp == {"ok": True, "zones": 3}
    assert d.config.get(("devices", "Strip", "manual_brightness")) == 40
    assert d.config.get(("devices", "Hub v1.0", "zones", "B", "manual_brightness")) == 40
    assert not _cmd(d, "set_all", field="manual_brightness", value=101)["ok"]
    assert not _cmd(d, "set_all", field="manual_brightness", value=True)["ok"]
    assert not _cmd(d, "set_all", field="brightness_range", value=[50, 10])["ok"]
    assert not _cmd(d, "set_all", field="led_count", value=5)["ok"]


def test_zone_name(d):
    assert _cmd(d, "set_zone_name", device="Hub v1.0", zone="A", name="  Desk   back ")["ok"]
    assert d.config.get(("devices", "Hub v1.0", "zones", "A", "display_name")) == "Desk back"
    _cmd(d, "set_zone_name", device="Hub v1.0", zone="A", name="")
    assert "display_name" not in d.config.get(("devices", "Hub v1.0", "zones", "A"))
    assert not _cmd(d, "set_zone_name", device="Hub v1.0", zone="Z", name="x")["ok"]


def test_removing_custom_color_updates_zones(d):
    assert _cmd(d, "add_custom_color", hex="#FF0000")["ok"]
    assert not _cmd(d, "add_custom_color", hex="red")["ok"]
    _cmd(d, "remove_custom_color", hex="ff0000")
    # "Strip" only used that colour, so it falls back to the first wallpaper colour
    assert d.config.get(("devices", "Strip", "pattern_colors")) == [0]
    assert d.config.get(("devices", "Hub v1.0", "zones", "A", "pattern_colors")) == ["00ff00"]


def test_get_log_clamps_lines(d):
    assert _cmd(d, "get_log", lines="lots")["ok"]
    assert _cmd(d, "get_log", lines=10 ** 9)["ok"]


# ---------------------------------------------------------------- rendering

def test_renders_configured_colors(d):
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    zoned = [(cfg, colors) for dev, colors, cfg in d.openrgb.sent if dev == "Hub v1.0"]
    assert ({"A"}, ["00ff00"] * 2) in [(set(cfg), colors) for cfg, colors in zoned]
    assert ({"B"}, ["0000ff"] * 2) in [(set(cfg), colors) for cfg, colors in zoned]


def test_unchanged_colors_are_not_resent(d):
    d._update_all_devices()
    n = len(d.openrgb.sent)
    d._update_all_devices()
    assert len(d.openrgb.sent) == n


def test_manual_brightness_scales_colors(d):
    _cmd(d, "set_zone_manual_brightness", device="Strip", zone="", value=50)
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["7f0000"] * 4


def test_monitor_brightness_with_range_and_invert(d):
    d.ddc.available = True
    d.config.set(("devices", "Strip", "brightness_sync"), True)
    d.config.set(("devices", "Strip", "brightness_range"), [20, 60])
    d._current_brightness = 50
    zcfg = clean_zone_cfg(d.config.get(("devices", "Strip")))
    assert d._zone_brightness_raw(zcfg) == 50           # in between: the monitor's own level
    d._current_brightness = 10
    assert d._zone_brightness_raw(zcfg) == 20           # below the floor stops at it
    d._current_brightness = 90
    assert d._zone_brightness_raw(zcfg) == 60           # above the ceiling stops at it
    zcfg["range_remap"] = True                           # or stretch 0-100 across the range
    d._current_brightness = 50
    assert d._zone_brightness_raw(zcfg) == 40
    zcfg["range_remap"] = False
    zcfg["invert_brightness"] = True
    d._current_brightness = 100
    assert d._zone_brightness_raw(zcfg) == 20


def test_following_a_monitor_that_isnt_there_uses_the_manual_brightness(d):
    """No ddcutil, no monitor answering, or the chosen one off: Follow monitor brightness falls back to
    the zone's Manual value instead of a frozen reading; ddcutil is only asked while a zone follows."""
    d.config.set(("devices", "Strip", "manual_brightness"), 30)
    d.config.set(("devices", "Strip", "brightness_sync"), True)
    d._current_brightness = 80
    zcfg = clean_zone_cfg(d.config.get(("devices", "Strip")))
    assert d._zone_brightness_raw(zcfg) == 30
    d.ddc.available = True
    assert d._zone_brightness_raw(zcfg) == 80
    st = _cmd(d, "status")
    assert st["monitor_brightness"] == 80 and st["brightness"] == 100      # the brightest zone: the hub's
    # nothing follows the monitor: ddcutil isn't asked, and the header shows what the LEDs use
    d.config.set(("devices", "Strip", "brightness_sync"), False)
    d.ddc.polls = 0
    d._read_brightness()
    assert d.ddc.polls == 0
    st = _cmd(d, "status")
    assert st["monitor_brightness"] is None and st["brightness"] == 100     # the other devices' 100%
    d.config.set(("devices", "Strip", "brightness_sync"), True)
    d._read_brightness()
    assert d.ddc.polls == 1


def test_a_new_device_doesnt_follow_the_monitor(d):
    d.openrgb.real["New Board"] = ["ARGB 1"]
    d._autoadd_devices()
    assert d.config.get(("devices", "New Board", "zones", "ARGB 1", "brightness_sync")) is False


def test_a_new_header_with_no_size_gets_one_and_lights_up(d):
    """A fresh install: OpenRGB reports motherboard ARGB headers with 0 LEDs, so they'd stay dark.
    Iridia gives them a size and switches them on; Count LEDs sets the real number."""
    d.openrgb.resizable = True
    d.openrgb.real["New Board"] = ["ARGB 1"]
    d._autoadd_devices()
    z = d.config.get(("devices", "New Board", "zones", "ARGB 1"))
    assert d.openrgb.resized == [("New Board", "ARGB 1", d.GUESSED_SIZE)]
    assert z["enabled"] and z["led_count"] == d.GUESSED_SIZE and z["size_guessed"] and not z.get("unsized")
    # counted for real: the guess is gone
    assert d._cmd_resize_zone({"device": "New Board", "zone": "ARGB 1", "size": 24})["ok"]
    z = d.config.get(("devices", "New Board", "zones", "ARGB 1"))
    assert z["led_count"] == 24 and z["hw_size"] == 24 and not z["size_guessed"]


def test_counting_a_guessed_strip_clears_the_guess(d):
    """Count LEDs saves a count that fits the guessed size without resizing: the strip is counted now."""
    d.openrgb.resizable = True
    d.openrgb.real["New Board"] = ["ARGB 1"]
    d._autoadd_devices()
    assert _cmd(d, "set_zone_led_count", device="New Board", zone="ARGB 1", count=45)["ok"]
    z = d.config.get(("devices", "New Board", "zones", "ARGB 1"))
    assert z["led_count"] == 45 and not z["size_guessed"]


def test_a_bad_hw_size_in_the_config_doesnt_stop_the_loop(d):
    d.openrgb.resizable = True
    d.openrgb.real["New Board"] = ["ARGB 1"]
    d._autoadd_devices()
    d.config.set(("devices", "New Board", "zones", "ARGB 1", "hw_size"), "sixty")
    d.openrgb.sizes = {}                    # OpenRGB restarted: the header is back at 0
    d.openrgb.resized = []
    d._autoadd_devices()                    # no ValueError: the unusable size is ignored
    assert d.openrgb.resized == []


def test_a_favourite_naming_a_gone_strip_still_changes_the_others(d):
    keys = [f"{dev}|{z}" for dev, dc in DEVICES.items() for z in (dc.get("zones") or {})][:1]
    r = _cmd(d, "set_zones", targets=["Hub v1.0|Gone"] + keys, set={"brightness": 40})
    assert r["ok"] and len(r["errors"]) == 1 and "Gone" in r["errors"][0]
    dev, z = keys[0].split("|")
    assert d.config.get(("devices", dev, "zones", z, "manual_brightness")) == 40


def test_a_zone_that_cant_be_resized_stays_off_until_it_has_a_size(d):
    d.openrgb.real["New Board"] = ["Fixed"]
    d._autoadd_devices()
    z = d.config.get(("devices", "New Board", "zones", "Fixed"))
    assert z["unsized"] and not z["enabled"] and not z.get("size_guessed")


def test_a_header_openrgb_forgot_the_size_of_gets_it_back_once(d):
    d.openrgb.resizable = True
    d.openrgb.real["New Board"] = ["ARGB 1"]
    d._autoadd_devices()
    d.openrgb.sizes = {}                    # OpenRGB restarted: the header is back at 0
    d.openrgb.resized = []
    d._autoadd_devices()
    d._autoadd_devices()
    assert d.openrgb.resized == [("New Board", "ARGB 1", d.GUESSED_SIZE)]


def test_colours_are_sent_again_after_openrgb_reconnects(d):
    """Static colours are only sent when they change. A restarted OpenRGB shows its own colours, so after
    a reconnect (or a changed device list) everything goes out again, and once more a moment later."""
    t = 1000.0

    def step():
        d._check_openrgb_epoch(t)
        d._update_all_devices()
        return len(d.openrgb.sent)
    n = step()
    assert n and d.openrgb.last("Strip") == ["ff0000"] * 4
    d._needs_update = True
    assert step() == n                                  # nothing changed: nothing sent
    d.openrgb.epoch += 1                                # OpenRGB came back
    assert step() == 2 * n
    t += d.SETTLE_RESEND_SEC + 0.1                      # and once more, for a slow controller
    assert step() == 3 * n
    assert step() == 3 * n                              # then quiet again


def test_picking_the_monitor(d):
    assert _cmd(d, "ddc", bus=6)["ok"]
    assert d.config.get("ddc.bus_number") == 6 and d.ddc.redetected == [6]
    assert _cmd(d, "ddc", bus=None)["ok"]
    assert d.config.get("ddc.bus_number") is None and d.ddc.choice is None
    assert _cmd(d, "ddc", rescan=True)["ok"] and d.ddc.redetected[-1] == "unchanged"
    assert not _cmd(d, "ddc", bus="DP-1")["ok"] and not _cmd(d, "ddc", bus=True)["ok"]


def test_disabled_zone_and_lights_off_send_black(d):
    _cmd(d, "set_zone_enabled", device="Strip", zone="", enabled=False)
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["000000"] * 4
    _cmd(d, "set_zone_enabled", device="Strip", zone="", enabled=True)
    _cmd(d, "lights", on=False)
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["000000"] * 4
    assert _cmd(d, "lights", on=True) == {"ok": True, "lights_off": False}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4


def test_color_order_and_power_limit(d):
    d.config.set(("devices", "Strip", "color_order"), "GRB")
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4      # red sent as G R B
    # 4 LEDs of full red at 60 mA per white LED = 0.08 A; cap it at half that
    d.config.set(("devices", "Strip", "color_order"), "RGB")
    d.config.set(("devices", "Strip", "power_limit"), 0.04)
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["7f0000"] * 4
    assert d._strip_info["Strip|"]["limited"] is True


def test_one_broken_zone_does_not_stop_the_others(d, monkeypatch):
    real = d._update_zone

    def flaky(device, zone, *a, **kw):
        if zone == "A":
            raise RuntimeError("boom")
        return real(device, zone, *a, **kw)

    monkeypatch.setattr(d, "_update_zone", flaky)
    d._update_all_devices()
    assert ("Hub v1.0", "A") in d._zone_errors
    assert d.openrgb.last("Strip") == ["ff0000"] * 4


# ------------------------------------------------------------------ helpers

def test_clean_zone_cfg_repairs_junk():
    z = clean_zone_cfg({"led_count": "lots", "pattern_colors": [True, -1, 3, "#00FF00", "bad"],
                        "pattern": 5, "mode": "vivid", "manual_brightness": 900,
                        "brightness_range": [80, 20], "color_order": "grb", "strip_type": "laser"})
    assert z["led_count"] == 20
    assert z["pattern_colors"] == [3, "00ff00"]
    assert z["pattern"] == "solid"
    assert "mode" not in z and "strip_type" not in z
    assert z["manual_brightness"] == 100
    assert z["brightness_range"] == [20, 80]
    assert z["color_order"] == "GRB"


def test_reorder():
    assert reorder("112233", "RGB") == "112233"
    assert reorder("112233", "GRB") == "221133"
    assert reorder("112233", "BGR") == "332211"


def test_pack_rgbw():
    # White goes to the W channel; 2 RGBW LEDs (8 bytes) become 3 padded RGB "LEDs"
    out = pack_rgbw(["ffffff", "ff0000"])
    assert len(out) == 3
    stream = []
    for c in out:          # undo the header's G R B byte order
        r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
        stream += [g, r, b]
    assert stream[:8] == [0, 0, 0, 255, 0, 255, 0, 0]


# --------------------------------------------------------------- animations

def _animate(d, device="Strip", zone="", **anim):
    r = _cmd(d, "set_zone_animation", device=device, zone=zone, animation=anim)
    assert r["ok"], r
    return r["animation"]


def _jobs(d):
    d.openrgb.real = {"Strip": [], "Hub v1.0": ["A", "B"]}
    d._refresh_animations(True)
    d._animator.stop()                  # tests drive frames by hand
    return {j.key: j for _w, js in d._animator._jobs.values() for j in js}


def test_set_zone_animation_validates_and_keeps_settings(d):
    a = _animate(d, effect="breathing", speed=999, min=80, max=20)
    assert a["speed"] == 30.0 and (a["min"], a["max"]) == (20, 80)
    a = _animate(d, effect="breathing", easing="sharp")     # same effect: other settings kept
    assert a["easing"] == "sharp" and a["speed"] == 30.0
    a = _animate(d, effect="comet")                          # new effect: its own defaults
    assert a["effect"] == "comet" and a["speed"] == 30.0 and "easing" not in a
    assert not _cmd(d, "set_zone_animation", device="Strip", zone="", animation={"effect": "disco"})["ok"]
    assert _cmd(d, "set_zone_animation", device="Strip", zone="", animation="static")["animation"] is None
    assert d.config.get(("devices", "Strip", "animation")) is None


def test_set_all_effect_and_status(d):
    assert _cmd(d, "set_all", field="animation", value={"effect": "rainbow", "width": 50}) == {"ok": True, "zones": 3}
    st = _cmd(d, "status")
    assert st["device_configs"]["Hub v1.0"]["zones"]["B"]["animation"]["width"] == 50
    assert set(_jobs(d)) == {"Strip|", "Hub v1.0|A", "Hub v1.0|B"}
    assert _cmd(d, "set_all", field="animation", value=None)["ok"]
    assert _jobs(d) == {}


def test_picking_a_static_pattern_stops_the_effect(d):
    _animate(d, effect="embers")
    _animate(d, device="Hub v1.0", zone="A", effect="comet")
    _animate(d, device="Hub v1.0", zone="B", effect="comet")
    assert _cmd(d, "set_zone_pattern", device="Strip", zone="", pattern="solid")["ok"]   # Layout tab, painting
    assert d.config.get(("devices", "Strip", "animation")) is None
    assert set(_jobs(d)) == {"Hub v1.0|A", "Hub v1.0|B"}
    assert _cmd(d, "set_all", field="pattern", value="gradient")["ok"]                  # the Everything card
    assert _jobs(d) == {}


def test_animated_zone_is_left_to_the_animator_until_something_pauses_it(d):
    _animate(d, effect="color_cycle")
    jobs = _jobs(d)
    d._update_all_devices()
    assert d.openrgb.last("Strip") is None                  # the static path leaves it alone
    assert jobs["Strip|"].frame(0.0) is not None
    _cmd(d, "identify", device="Strip", zone="", seconds=30)
    assert jobs["Strip|"].frame(0.0) is None                # paused: the static path shows identify
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ffffff"] * 4


def test_paused_or_switched_off_animations_show_the_first_color(d):
    _animate(d, effect="rainbow")
    _jobs(d)
    assert _cmd(d, "animations", action="pause") == {"ok": True, "paused": True}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    _cmd(d, "animations", action="resume")
    assert _cmd(d, "animations", enabled=False)["settings"]["enabled"] is False
    d._last_sent = {}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    assert not _cmd(d, "animations", fps=25)["ok"]
    assert _cmd(d, "animations", fps=60)["settings"]["fps"] == 60


def test_keybind_effect_toggles_and_can_be_saved(d):
    r = _cmd(d, "zone_action", target="Strip", actions=["effect", "breathing", "speed=3", "min=20"])
    assert r["ok"] and d._overlays["Strip|"]["effect"]["speed"] == 3.0
    assert "Strip|" in _jobs(d)
    _cmd(d, "zone_action", target="Strip", actions=["effect", "breathing", "speed=3", "min=20"])
    assert "Strip|" not in d._overlays                      # same key again: back to normal
    assert not _cmd(d, "zone_action", target="Strip", actions=["effect", "disco"])["ok"]
    assert not _cmd(d, "zone_action", target="Strip", actions=["effect", "comet", "color", "ff0000"])["ok"]
    r = _cmd(d, "zone_action", target="all", actions=["effect", "comet"], save=True)
    assert r["ok"] and d.config.get(("devices", "Hub v1.0", "zones", "A", "animation"))["effect"] == "comet"
    _cmd(d, "zone_action", target="Strip", actions=["effect", "static"], save=True)
    assert d.config.get(("devices", "Strip", "animation")) is None


@pytest.mark.parametrize("mode", ["full", "palette", "calibrated"])
def test_animated_frames_get_the_same_correction_as_static(d, mode):
    """A still frame from the animator must equal what the static path sends for the same colors."""
    d.config.set(("devices", "Strip", "mode"), mode)
    d.config.set(("devices", "Strip", "manual_brightness"), 40)
    d.config.set(("devices", "Strip", "pattern_colors"), ["e0a030"])
    d.config.set(("devices", "Strip", "gamma_correction"), mode == "full")
    d._update_all_devices()
    static = d.openrgb.last("Strip")
    _animate(d, effect="color_cycle")                       # one color: a still frame
    frame = _jobs(d)["Strip|"].frame(5.0)
    assert ["%02x%02x%02x" % c for c in frame] == static


def test_brightness_glides_instead_of_jumping(d):
    zc = clean_zone_cfg(d.config.get(("devices", "Strip")))
    assert d._brightness_now("Strip|", zc) == 100
    zc["manual_brightness"] = 0
    first = d._brightness_now("Strip|", zc)
    assert first == 100 and d._glide_active                # starts gliding from where it was
    import time as _t
    _t.sleep(d.GLIDE_SEC / 2)
    mid = d._brightness_now("Strip|", zc)
    assert 10 < mid < 90
    _t.sleep(d.GLIDE_SEC)
    assert d._brightness_now("Strip|", zc) == 0


# ----------------------------------------------------------------- sections and single LEDs

def test_sections_and_single_leds_on_a_static_strip(d):
    d.config.set(("devices", "Strip", "led_count"), 8)
    r = _cmd(d, "set_zone_sections", device="Strip", zone="",
             sections=[{"start": 3, "type": "pattern", "pattern": "solid", "colors": ["0000ff"]},
                       {"start": 5, "type": "off"}, {"start": 6, "type": "same"}],
             led_overrides={"7": "ffffff", "40": "ffffff"})
    assert r["ok"]
    assert d.config.get(("devices", "Strip", "led_overrides")) == {"7": "ffffff"}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 3 + ["0000ff"] * 2 + ["000000", "ff0000", "ffffff"]
    assert _cmd(d, "set_zone_sections", device="Strip", zone="", set_led=[0, "00ff00"])["ok"]
    assert _cmd(d, "set_zone_sections", device="Strip", zone="", set_led=[7, None])["ok"]
    assert not _cmd(d, "set_zone_sections", device="Strip", zone="", set_led=[8, "00ff00"])["ok"]
    assert not _cmd(d, "set_zone_sections", device="Strip", zone="", set_led=[1, "nope"])["ok"]
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] + ["ff0000"] * 2 + ["0000ff"] * 2 + ["000000", "ff0000", "ff0000"]
    assert _cmd(d, "set_zone_sections", device="Strip", zone="", sections=[])["ok"]   # joined again
    assert d.config.get(("devices", "Strip", "sections")) == []
    # a new LED count moves the dividers with it
    _cmd(d, "set_zone_sections", device="Strip", zone="", sections=[{"start": 4, "type": "off"}])
    _cmd(d, "set_zone_led_count", device="Strip", zone="", count=16)
    assert [s["start"] for s in d.config.get(("devices", "Strip", "sections"))] == [0, 8]


def test_an_effect_part_animates_a_static_strip(d):
    d.config.set(("devices", "Strip", "led_count"), 6)
    _cmd(d, "set_zone_sections", device="Strip", zone="",
         sections=[{"start": 2, "type": "effect", "animation": {"effect": "rainbow"}, "colors": ["00ff00"]},
                   {"start": 4, "type": "same"}])
    jobs = _jobs(d)
    assert "Strip|" in jobs
    a, b = jobs["Strip|"].frame(0.0), jobs["Strip|"].frame(1.0)
    assert a[:2] == a[4:] == [(255, 0, 0)] * 2 and a[2:4] != b[2:4]
    d._update_all_devices()
    assert d.openrgb.last("Strip") is None                  # the animator sends it
    _cmd(d, "animations", action="pause")
    d._update_all_devices()                                 # paused: the effect part shows its first color
    assert d.openrgb.last("Strip") == ["ff0000"] * 2 + ["00ff00"] * 2 + ["ff0000"] * 2


def test_an_effect_strip_keeps_its_static_parts(d):
    d.config.set(("devices", "Strip", "led_count"), 6)
    _animate(d, effect="rainbow")
    _cmd(d, "set_zone_sections", device="Strip", zone="", sections=[{"start": 3, "type": "off"}],
         led_overrides={"0": "0000ff"})
    f = _jobs(d)["Strip|"].frame(2.0)
    assert f[0] == (0, 0, 255) and f[3:] == [(0, 0, 0)] * 3 and f[1] != (0, 0, 0)


def test_split_cli(d, monkeypatch, capsys):
    from iridia import cli

    class C:
        def send(self, req):
            return d.handle_command(dict(req))
    monkeypatch.setattr(cli, "_client", lambda: C())
    d.config.set(("devices", "Strip", "led_count"), 10)

    def run(*words):
        return cli.main(["split", "Strip", *words])
    assert run("even", "3") == 0
    assert "3 parts, 10 LEDs (4 + 3 + 3)" in capsys.readouterr().out
    assert run("part", "2", "pattern", "gradient", "ff0000", "1") == 0
    assert run("part", "3", "off") == 0
    assert run("led", "1", "ffffff") == 0 and run("led", "2", "off") == 0
    out = capsys.readouterr().out
    assert "2. LEDs 5-7: pattern gradient, colors ff0000 0" in out and "3. LEDs 8-10: off" in out
    assert "Single LEDs: 1=ffffff, 2=off" in out
    assert run("at", "3") == 0 and "2 parts" in capsys.readouterr().out
    assert run("part", "9", "off") == 2 and run("led", "11", "ffffff") == 1
    assert run("join") == 0 and run("clear-leds") == 0
    assert "one part (10 LEDs), not split" in capsys.readouterr().out


# ----------------------------------------------------------------- lock and idle

def test_lock_and_idle_fade_the_leds(d, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    r = _cmd(d, "session", lock="off", idle="dim", dim=50, idle_minutes=5)
    assert r["ok"] and r["session"]["lock"] == "off" and r["session"]["state"] == "active"
    assert not _cmd(d, "session", lock="sometimes")["ok"]
    _cmd(d, "session", idle_hook=True)                      # hypridle: iridia idle on
    assert d._sess_state == "idle"
    clock[0] += 0.5                                          # fading: part of the way down
    d._last_sent = {}
    d._update_all_devices()
    mid = d.openrgb.last("Strip")[0]
    assert "7f0000" < mid < "ff0000"
    clock[0] += 5
    d._last_sent = {}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["7f0000"] * 4        # dimmed to 50%
    _cmd(d, "session", lock_hook=True)                      # locked wins: off
    clock[0] += 5
    d._last_sent = {}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["000000"] * 4
    # a zone set to ignore it stays lit
    assert _cmd(d, "set_zone_strip", device="Hub v1.0", zone="A", session_ignore=True)["ok"]
    d._update_all_devices()
    zoned = [c for dev, c, cfg in d.openrgb.sent if dev == "Hub v1.0" and set(cfg) == {"A"}]
    assert zoned[-1] == ["00ff00"] * 2
    _cmd(d, "session", lock_hook=False, idle_hook=False)
    assert d._sess_state == "active"
    clock[0] += 5
    d._last_sent = {}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4


def test_try_it_shows_off_even_when_lock_is_keep(d, monkeypatch):
    clock = [50.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
    r = _cmd(d, "session", test=5)
    assert r["session"]["state"] == "locked" and r["session"]["factor"] == 0.0
    clock[0] += 6
    d._update_session()
    assert d._sess_state == "active"


def test_session_cli(d, monkeypatch, capsys):
    from iridia import cli

    class C:
        def send(self, req):
            return d.handle_command(dict(req))
    monkeypatch.setattr(cli, "_client", lambda: C())
    assert cli.main(["session", "--lock", "off", "--idle", "dim", "--dim", "30", "--idle-minutes", "15"]) == 0
    out = capsys.readouterr().out
    assert "When the screen locks: turn off" in out and "After 15 min without input: dim to 30%" in out
    assert cli.main(["idle", "on"]) == 0 and d._hooks["idle"] is True
    assert cli.main(["session"]) == 0 and "Now: idle" in capsys.readouterr().out
    assert cli.main(["idle", "off"]) == 0 and cli.main(["lock", "on"]) == 0 and d._hooks == {"lock": True,
                                                                                         "idle": False}
    assert cli.main(["session", "hooks"]) == 0 and "on-timeout = iridia idle on" in capsys.readouterr().out


# ----------------------------------------------------------------- sensors

class FakeSensors:
    def __init__(self):
        self.wanted, self.vals = set(), {}

    def set_wanted(self, ids):
        self.wanted = set(ids)

    def update(self, now=None):
        return True

    def value(self, sid):
        return self.vals.get(sid)

    def values(self):
        return {k: self.vals.get(k) for k in sorted(self.wanted)}

    def listing(self):
        return [{"id": "ram", "name": "Memory use", "unit": "%", "value": self.vals.get("ram"), "min": 0,
                 "max": 100, "wakes_gpu": False}]

    def stop(self):
        pass


def test_a_sensor_part_shows_the_reading(d):
    d.sensors = FakeSensors()
    d.sensors.vals["ram"] = 50.0
    d.config.set(("devices", "Strip", "led_count"), 4)
    assert _cmd(d, "set_zone_sections", device="Strip", zone="",
                sections=[{"start": 0, "type": "sensor", "sensor": "ram", "show": "both", "palette": "colors",
                           "colors": ["ffffff"]}])["ok"]
    d._update_sensors()
    assert d.sensors.wanted == {"ram"} and d._sensor_zones == {("Strip", "")}
    d._update_sensor_zones()
    assert not d._sensor_zones
    assert d.openrgb.last("Strip") == ["ffffff"] * 2 + ["000000"] * 2
    d.sensors.vals["ram"] = 100.0
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ffffff"] * 4
    st = _cmd(d, "status")
    assert st["sensors"] == {"ram": 100.0}
    assert _cmd(d, "sensors")["sensors"][0]["id"] == "ram"
    _cmd(d, "set_zone_enabled", device="Strip", zone="", enabled=False)       # nobody shows it: not read
    d._update_sensors()
    assert d.sensors.wanted == set()


def test_a_dim_rest_of_bar_stays_dim_with_palette_correction(d):
    """Palette snaps by hue: the bar's dimmed rest (and its tip) came out at full strength, so "the rest of
    the bar dim" lit the whole strip. Correction now works on the full color, the level is applied after."""
    d.sensors = FakeSensors()
    d.sensors.vals["ram"] = 55.0
    d.config.set(("devices", "Strip", "led_count"), 10)
    d.config.set(("devices", "Strip", "mode"), "palette")
    assert _cmd(d, "set_zone_sections", device="Strip", zone="",
                sections=[{"start": 0, "type": "sensor", "sensor": "ram", "show": "both", "palette": "colors",
                           "colors": ["ff2000"], "background": "dim"}])["ok"]
    d._update_all_devices()
    leds = [sum(bytes.fromhex(c)) for c in d.openrgb.last("Strip")]
    full = leds[0]
    assert full > 0 and leds[:5] == [full] * 5
    assert 0 < leds[5] < full                           # the tip: partly on (55% of 10 LEDs)
    assert all(0 < v <= full * 0.2 for v in leds[6:])   # the rest: dim, not lit


def test_sensor_cli(d, monkeypatch, capsys):
    from iridia import cli

    class C:
        def send(self, req):
            return d.handle_command(dict(req))
    monkeypatch.setattr(cli, "_client", lambda: C())
    d.sensors = FakeSensors()
    d.sensors.vals["ram"] = 42.0
    assert cli.main(["sensors"]) == 0 and "Memory use" in capsys.readouterr().out
    d.config.set(("devices", "Strip", "led_count"), 10)
    assert cli.main(["split", "Strip", "even", "2"]) == 0
    assert cli.main(["split", "Strip", "part", "2", "sensor", "cpu_temp", "both", "max=85", "flash=80",
                     "background=dim"]) == 0
    out = capsys.readouterr().out
    assert "2. LEDs 6-10: sensor cpu_temp as both, 30 to 85, flashing above 80" in out


def test_a_daemon_started_in_a_session_stops_when_it_ends(d, tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    d._sessions_dir = str(sessions)
    monkeypatch.setenv("XDG_SESSION_ID", "4")
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("SYSTEMD_EXEC_PID", raising=False)
    assert not d._session_over()                        # no session file yet: nothing to go by
    (sessions / "4").write_text("UID=1000\nSTATE=active\n")
    assert not d._session_over()
    (sessions / "4").write_text("UID=1000\nSTATE=closing\n")
    assert d._session_over()
    (sessions / "4").unlink()
    assert d._session_over()                            # seen before, gone now
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    assert not d._session_over()                        # systemd stops its own services


# ----------------------------------------------------------------- notification flashes

class FakeWatcher:
    def __init__(self):
        self.running, self.method = False, "dbus-monitor"

    def set_needed(self, on):
        self.running = on

    def stop(self):
        self.running = False


def _peak(d):
    d._flash.t0 = time.monotonic() - d._flash.duration * 0.25      # a pulse at its brightest


def test_a_notification_flashes_only_the_chosen_leds(d, monkeypatch):
    monkeypatch.setattr("iridia.notifywatch.dnd_on", lambda: False)
    d.notifywatch = FakeWatcher()
    r = _cmd(d, "notify", enabled=True, color="custom", hex="0000ff",
             targets=[{"device": "Strip", "zone": "", "start": 2, "end": 3}, {"device": "Nope"}])
    assert r["ok"] and r["notify"]["targets"] == [{"device": "Strip", "zone": "", "start": 2, "end": 3},
                                                   {"device": "Nope", "zone": ""}]
    d._update_notify()
    assert d.notifywatch.running                    # listening only now that it's wanted
    d._update_all_devices()
    d._on_notification("Signal", False)
    d._update_notify()
    assert d._flash is not None and "Signal" in d.config.get("notify")["seen"]
    _peak(d)
    jobs = _jobs(d)
    assert jobs["Strip|"].frame(0.0) == [(255, 0, 0), (0, 0, 255), (0, 0, 255), (255, 0, 0)]
    d._update_all_devices()
    sent = len(d.openrgb.sent)
    d._update_all_devices()
    assert len(d.openrgb.sent) == sent              # the flash job sends it, not the static path
    d._flash.t0 -= 10                               # over: the static colours go out again
    d._update_notify()
    assert d._flash is None and "Strip|" not in _jobs(d)
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4


def test_a_flash_on_one_zone_sends_the_whole_device(d, monkeypatch):
    d.notifywatch = FakeWatcher()
    _cmd(d, "notify", targets=[{"device": "Hub v1.0", "zone": "A"}], color="custom", hex="ffffff",
         effect="flash")
    d._update_all_devices()
    assert _cmd(d, "notify", test=True)["ok"]
    d._flash.t0 = time.monotonic() - 0.01           # the first blink
    jobs = _jobs(d)
    assert jobs["Hub v1.0|A"].frame(0.0) == [(255, 255, 255)] * 2
    assert jobs["Hub v1.0|B"].frame(0.0) == [(0, 0, 255)] * 2


def test_a_flash_over_a_part_of_an_animated_strip(d):
    d.notifywatch = FakeWatcher()
    d.config.set(("devices", "Strip", "led_count"), 6)
    _animate(d, effect="rainbow")
    _cmd(d, "set_zone_sections", device="Strip", zone="", sections=[{"start": 4, "type": "same"}])
    _cmd(d, "notify", targets=[{"device": "Strip", "zone": "", "part": 1}], color="custom", hex="00ff00")
    assert _cmd(d, "notify", test=True)["ok"]
    _peak(d)
    f = _jobs(d)["Strip|"].frame(1.0)
    assert f[4:] == [(0, 255, 0)] * 2 and (0, 255, 0) not in f[:4]


def test_which_notifications_flash(d, monkeypatch):
    dnd = [False]
    monkeypatch.setattr("iridia.notifywatch.dnd_on", lambda: dnd[0])
    d.notifywatch = FakeWatcher()
    _cmd(d, "notify", enabled=True, targets=[{"device": "Strip"}], apps="except", app_list=["Signal"])
    for app, urgent, flashes in (("Signal", True, False), ("Thunderbird", True, True)):
        d._flash = None
        d._on_notification(app, urgent)
        d._update_notify()
        assert (d._flash is not None) == flashes, app
    assert d._flash.rgb == (255, 0, 0)              # urgent: red
    dnd[0] = True
    d._flash = None
    d._on_notification("Thunderbird", False)
    d._update_notify()
    assert d._flash is None                         # Do Not Disturb
    assert _cmd(d, "notify", forget=True)["notify"]["seen"] == []
    assert not _cmd(d, "notify", test=True, test_targets=[])["ok"]
    _cmd(d, "notify", enabled=False)
    d._update_notify()
    assert not d.notifywatch.running


def test_notify_cli(d, monkeypatch, capsys):
    from iridia import cli

    class C:
        def send(self, req):
            return d.handle_command(dict(req))
    monkeypatch.setattr(cli, "_client", lambda: C())
    d.notifywatch = FakeWatcher()
    assert cli.main(["notify", "add", "Hub v1.0/A", "leds", "2-2"]) == 0
    assert cli.main(["notify", "add", "Strip", "part", "1"]) == 0
    assert cli.main(["notify", "on", "--effect", "sweep", "--color", "#00FF00", "--duration", "2"]) == 0
    out = capsys.readouterr().out
    assert "Hub v1.0/A: LEDs 2-2" in out and "Strip: part 1" in out and "sweep, 2.0 s, ab, band 3 LEDs, #00ff00" in out
    assert d._notify_settings()["enabled"] is True
    assert cli.main(["notify", "test"]) == 0 and d._flash is not None
    assert cli.main(["notify", "add", "nothing-here"]) == 1
    assert cli.main(["notify", "add", "Strip", "half"]) == 2
    assert cli.main(["notify", "clear"]) == 0 and d._notify_settings()["targets"] == []


def test_the_leds_come_all_the_way_back_after_unlocking(d, monkeypatch):
    """The main loop looks once a second: a fade shorter than that must still end at full brightness."""
    clock = [1000.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
    d.sessionwatch = None

    def tick(after):
        clock[0] += after
        d._update_session()
        if d._glide_active:
            d._needs_update = True
        if d._needs_update:
            d._glide_active = False
            d._update_all_devices()
    _cmd(d, "session", lock="off")
    tick(0)
    _cmd(d, "session", lock_hook=True)                      # locked: fades out over 2 seconds
    for _ in range(4):
        tick(1.0)
    assert d.openrgb.last("Strip") == ["000000"] * 4
    _cmd(d, "session", lock_hook=False)                     # unlocked: half a second back up
    tick(0.01)
    assert d.openrgb.last("Strip") != ["ff0000"] * 4        # the first step of the fade
    tick(1.0)
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    _cmd(d, "session", lock="dim", dim=10, lock_hook=True)
    for _ in range(4):
        tick(1.0)
    _cmd(d, "session", lock_hook=False)
    tick(0.01)
    tick(1.0)
    assert d.openrgb.last("Strip") == ["ff0000"] * 4


def test_a_flash_between_a_and_b_on_the_layout(d, monkeypatch):
    monkeypatch.setattr("iridia.notifywatch.dnd_on", lambda: False)
    d.notifywatch = FakeWatcher()
    d.config.set(("devices", "Strip", "led_count"), 8)
    pts = [[x * 10.0, 0.0] for x in range(8)]
    monkeypatch.setattr(d, "_layout_points", lambda key, n: (pts, 10.0) if key == "Strip|" else None)
    _cmd(d, "notify", enabled=True, targets=[{"device": "Strip"}], effect="sweep", spatial=True,
         path={"a": [20, 0], "b": [50, 0]}, rules=[{"app": "Mail", "color": "custom", "hex": "00ff00"}])
    d._update_all_devices()
    d._on_notification("Mail", False)
    d._update_notify()
    f = d._flash
    assert [i for i, _t, _s in f.leds["Strip|"]] == [2, 3, 4, 5] and f.rgb == (0, 255, 0)
    lit = set()
    for k in range(40):
        f.t0 = time.monotonic() - f.duration * k / 40
        fr = _jobs(d)["Strip|"].frame(0.0)
        lit |= {i for i, c in enumerate(fr) if c != (255, 0, 0)}
    assert lit == {2, 3, 4, 5}                      # nothing outside A to B
    _cmd(d, "notify", spatial=False)
    d._flash = None
    d._on_notification("Other", False)
    d._update_notify()
    assert len(d._flash.leds["Strip|"]) == 8        # without the layout: the whole strip


def test_notify_rules_and_strip_removal(d):
    d.notifywatch = FakeWatcher()
    _cmd(d, "notify", targets=[{"device": "Strip", "start": 1, "end": 2}, {"device": "Strip", "start": 4, "end": 4},
                               {"device": "Hub v1.0", "zone": "A"}])
    r = _cmd(d, "notify", remove_zone=["Strip", ""])
    assert r["notify"]["targets"] == [{"device": "Hub v1.0", "zone": "A"}]
    _cmd(d, "notify", set_rule={"app": "Signal", "effect": "sweep"})
    _cmd(d, "notify", set_rule={"app": "signal", "effect": "comet", "color": "custom", "hex": "00ff00"})
    _cmd(d, "notify", set_rule={"app": "Mail", "color": "app"})
    rules = _cmd(d, "notify")["notify"]["rules"]
    assert [(r["app"], r["effect"]) for r in rules] == [("signal", "comet"), ("Mail", "default")]
    assert _cmd(d, "notify", remove_rule="SIGNAL")["notify"]["rules"][0]["app"] == "Mail"


def test_notify_remove_some_leds(d):
    d.notifywatch = FakeWatcher()
    d.config.set(("devices", "Strip", "led_count"), 10)
    _cmd(d, "notify", targets=[{"device": "Strip", "start": 2, "end": 9}, {"device": "Hub v1.0", "zone": "A"}])
    r = _cmd(d, "notify", remove_leds={"device": "Strip", "zone": "", "start": 4, "end": 5})
    assert r["notify"]["targets"] == [{"device": "Hub v1.0", "zone": "A"},
                                      {"device": "Strip", "zone": "", "start": 2, "end": 3},
                                      {"device": "Strip", "zone": "", "start": 6, "end": 9}]
    _cmd(d, "notify", targets=[{"device": "Strip"}])                       # the whole strip, then a hole in it
    r = _cmd(d, "notify", remove_leds={"device": "Strip", "start": 1, "end": 1})
    assert r["notify"]["targets"] == [{"device": "Strip", "zone": "", "start": 2, "end": 10}]
    r = _cmd(d, "notify", remove_leds={"device": "Strip"})                 # all of it
    assert r["notify"]["targets"] == []


# ----------------------------------------------------------------- scenes

class FakeFocus:
    def __init__(self):
        self.running_flag, self.method = False, "hyprland"
        self.front, self.fullscreen, self.running = "", False, set()

    def set_needed(self, on, interval=3, wanted=()):
        self.running_flag = on

    def state(self):
        return self.front, self.fullscreen, set(self.running)

    def stop(self):
        self.running_flag = False


def test_a_fullscreen_app_gets_the_scene_and_the_lights_come_back(d, monkeypatch):
    d.focuswatch = FakeFocus()
    clock = [100.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
    r = _cmd(d, "scenes", enabled=True, look={"kind": "color", "hex": "0000ff", "bright": 50}, on_delay=1,
             off_delay=2, set_app={"app": "mpv", "look": {"kind": "off"}})
    assert r["ok"] and [(x["when"], x["apps"], x["look"]) for x in r["scenes"]["scenes"]] == [
        ("apps", ["mpv"], {"kind": "off"}), ("fullscreen", [], {"kind": "color", "hex": "0000ff", "bright": 50})]
    d._update_scenes()
    assert d.focuswatch.running_flag
    d.focuswatch.front, d.focuswatch.fullscreen = "steam_app_10", True
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4            # not yet: it has to stay a second
    clock[0] += 1.0
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00007f"] * 4            # the colour, at 50%
    assert d.config.get(("devices", "Strip", "pattern_colors")) == ["ff0000"]     # settings untouched
    assert _cmd(d, "status")["scenes"]["seen"] == ["steam_app_10"]
    d.focuswatch.front, d.focuswatch.fullscreen = "mpv", False   # an app with its own look
    d._update_scenes()
    clock[0] += 1.0
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["000000"] * 4
    d.focuswatch.front = "kitty"
    d._update_scenes()
    clock[0] += 2.0
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4            # back to normal
    _cmd(d, "zone_action", target="Strip", actions=["color", "00ff00"])
    d.focuswatch.front, d.focuswatch.fullscreen = "mpv", True
    d._update_scenes()
    clock[0] += 1.0
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4            # a keybind wins over a scene


def test_scene_try_it_and_cli(d, monkeypatch, capsys):
    from iridia import cli
    d.focuswatch = FakeFocus()

    class C:
        def send(self, req):
            return d.handle_command(dict(req))
    monkeypatch.setattr(cli, "_client", lambda: C())
    assert cli.main(["scenes", "on"]) == 0
    assert cli.main(["scenes", "look", "dim", "15"]) == 0
    assert cli.main(["scenes", "app", "mpv", "effect", "rainbow", "60"]) == 0
    assert cli.main(["scenes", "ignore", "firefox"]) == 0
    out = capsys.readouterr().out
    assert "Anything fullscreen: anything fullscreen -> dim to 15%" in out and "mpv: mpv -> rainbow at 60%" in out
    assert "Never for: firefox" in out
    assert cli.main(["scenes", "look", "sparkly"]) == 2
    assert cli.main(["scenes", "test"]) == 0
    d._update_scenes()
    assert d._ov("Strip|") == {"bright": 15}
    assert cli.main(["scenes", "remove", "mpv"]) == 0
    assert [x["when"] for x in d._scene_settings()["scenes"]] == ["fullscreen"]


def test_scenes_made_in_the_editor(d, monkeypatch):
    d.focuswatch = FakeFocus()
    clock = [100.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
    _cmd(d, "scenes", enabled=True, on_delay=0, off_delay=0, look=None)
    r = _cmd(d, "scenes", set_scene={"name": "Films", "when": "apps", "apps": ["mpv"], "look": {"kind": "off"},
                                     "targets": ["Strip|"]})
    films = r["scenes"]["scenes"][0]
    assert films["name"] == "Films" and r["ok"]
    assert not _cmd(d, "scenes", set_scene={"name": "x", "when": "apps", "look": {"kind": "off"}})["ok"]
    r = _cmd(d, "scenes", set_scene={"name": "Games", "look": {"kind": "dim", "bright": 50}})
    games = r["scenes"]["scenes"][1]
    d.focuswatch.front, d.focuswatch.fullscreen = "mpv", True        # both: Films is higher, so it wins
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["000000"] * 4
    assert _cmd(d, "status")["scenes"]["active"] == [films["id"], games["id"]]
    _cmd(d, "scenes", move_scene={"id": games["id"], "to": 0})       # Games first now
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["7f0000"] * 4
    _cmd(d, "scenes", scene_on={"id": games["id"], "on": False})      # switched off: Films again
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["000000"] * 4
    films = dict(films, look={"kind": "color", "hex": "00ff00", "bright": 100})   # changed while it shows
    _cmd(d, "scenes", set_scene=films)
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4
    _cmd(d, "scenes", remove_scene=films["id"])
    d._update_scenes()
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    assert [x["name"] for x in _cmd(d, "scenes")["scenes"]["scenes"]] == ["Games"]


def test_a_device_iridia_leaves_alone_or_that_is_on_its_own(d):
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    assert _cmd(d, "set_zone_strip", device="Strip", zone="", hands_off=True)["ok"]
    n = len(d.openrgb.sent)
    d.config.set(("devices", "Strip", "pattern_colors"), ["00ff00"])
    d._update_all_devices()
    assert not [x for x in d.openrgb.sent[n:] if x[0] == "Strip"]        # nothing sent: it keeps what it shows
    assert _cmd(d, "set_zone_strip", device="Strip", zone="", hands_off=False)["ok"]
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4                     # Iridia's again
    # on its own: night mode's cap and sleep don't reach it
    d._night_active, d._night_cap = True, 10
    d._glide = {}                                                       # no glide: straight to the cap
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["001900"] * 4                     # capped at 10%
    _cmd(d, "set_zone_strip", device="Strip", zone="", independent=True)
    d._glide = {}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4
    d._asleep = True
    d._last_sent = {}
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4
    assert d.openrgb.last("Hub v1.0") == ["000000"] * 2                  # the others go dark


# ----------------------------------------------------------------- looks and favourites

def test_looks_go_over_their_strips_and_come_off_again(d):
    from iridia import looks as L
    assert not _cmd(d, "looks", set={"name": "", "look": {"kind": "off"}})["ok"]
    r = _cmd(d, "looks", set={"name": "Movie", "targets": ["*"], "look": {"kind": "dim", "bright": 10}})
    movie = r["looks"][0]
    assert movie["name"] == "Movie" and not movie["active"] and L.find(r["looks"], "movie")
    r = _cmd(d, "looks", set={"name": "Desk red", "targets": ["Strip|"],
                              "look": {"kind": "color", "hex": "ff0000", "bright": 100}})
    assert not _cmd(d, "looks", set={"name": "movie", "look": {"kind": "off"}})["ok"]       # same name
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    r = _cmd(d, "looks", apply={"look": "Movie"})
    assert [lk["active"] for lk in r["looks"]] == [True, False]
    assert all(d._overlays.get(k) == {"bright": 10} for k in ("Strip|", "Hub v1.0|A", "Hub v1.0|B"))
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["190000"] * 4                    # everything at 10%
    assert d.config.get(("devices", "Strip", "manual_brightness")) == 100      # settings untouched
    _cmd(d, "looks", apply={"look": "desk red", "on": True})            # over Movie on its own strip
    r = _cmd(d, "looks")
    assert [lk["active"] for lk in r["looks"]] == [False, True]
    _cmd(d, "looks", apply={"look": "Movie", "on": False})              # Movie's own strips go back
    assert "Hub v1.0|A" not in d._overlays and d._overlays["Strip|"]["hex"] == "ff0000"   # Desk red stays
    r = _cmd(d, "looks", remove=r["looks"][1]["id"])
    assert [lk["name"] for lk in r["looks"]] == ["Movie"]


def test_favorites_keep_their_order_and_drop_doubles(d):
    r = _cmd(d, "favorites", add={"type": "device", "key": "Strip|"})   # an old one-strip tile: a card now
    card = r["favorites"][0]
    assert card["type"] == "card" and card["targets"] == ["Strip|"] and card["controls"] == ["power", "brightness",
                                                                                              "colors"]
    _cmd(d, "favorites", add={"type": "switch", "what": "lights"})
    _cmd(d, "favorites", add={"type": "switch", "what": "lights"})       # already there
    assert not _cmd(d, "favorites", add={"type": "switch", "what": "toaster"})["ok"]
    assert not _cmd(d, "favorites", add={"type": "card", "targets": ["*"], "controls": []})["ok"]
    r = _cmd(d, "favorites")
    assert [t["type"] for t in r["favorites"]] == ["card", "switch"]
    r = _cmd(d, "favorites", set=list(reversed(r["favorites"])) + [{"type": "setup", "name": "Evening", "size": "l"}])
    assert [t["type"] for t in r["favorites"]] == ["switch", "card", "setup"] and r["favorites"][2]["size"] == "l"
    assert r["favorites"][1]["id"] == card["id"]                          # a card keeps its id
    r = _cmd(d, "favorites", remove=f"card:{card['id']}")
    assert [t["type"] for t in r["favorites"]] == ["switch", "setup"]
    lk = _cmd(d, "looks", set={"name": "Off", "look": {"kind": "off"}})["looks"][0]
    _cmd(d, "favorites", add={"type": "look", "id": lk["id"]})
    r = _cmd(d, "looks", remove=lk["id"])                               # its tile goes with it
    assert [t["type"] for t in r["favorites"]] == ["switch", "setup"]


def test_look_cli(d, monkeypatch, capsys):
    from iridia import cli

    class C:
        def send(self, req):
            return d.handle_command(dict(req))
    monkeypatch.setattr(cli, "_client", lambda: C())
    assert cli.main(["looks"]) == 0
    assert "No looks yet" in capsys.readouterr().out
    _cmd(d, "looks", set={"name": "Movie", "look": {"kind": "dim", "bright": 15}})
    assert cli.main(["look", "Movie"]) == 0
    assert "Movie: on" in capsys.readouterr().out
    assert cli.main(["looks"]) == 0
    assert "* Movie: dim to 15% (everything)" in capsys.readouterr().out
    assert cli.main(["look", "Movie", "off"]) == 0
    assert cli.main(["look", "Nope"]) == 1


def test_trying_a_look_shows_it_on_its_strips_for_a_moment(d, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: clock[0])
    r = _cmd(d, "looks", **{"try": {"targets": ["Strip|"], "look": {"kind": "off"}}})
    assert r["ok"] and d._overlays == {"Strip|": {"power": "off"}}       # only its strip
    d._end_look_try(clock[0] + 1)
    assert d._overlays                                                   # still showing
    d._end_look_try(clock[0] + 10)
    assert d._overlays == {}                                             # back


def test_one_change_for_several_strips(d):
    r = _cmd(d, "set_zones", targets=["Strip|", "Hub v1.0|A"], set={"brightness": 40, "color": "00ffff",
                                                                    "brightness_sync": False, "session_ignore": True})
    assert r["ok"] and r["zones"] == 2 and not r["errors"]
    for path in (("devices", "Strip"), ("devices", "Hub v1.0", "zones", "A")):
        z = d.config.get(path)
        assert z["manual_brightness"] == 40 and z["pattern"] == "solid" and z["pattern_colors"] == ["00ffff"]
        assert z["session_ignore"] is True
    assert d.config.get(("devices", "Hub v1.0", "zones", "B", "manual_brightness")) == 100      # not on the card
    r = _cmd(d, "set_zones", targets=["*"], set={"enabled": False})
    assert r["zones"] == 3 and not d.config.get(("devices", "Hub v1.0", "zones", "B", "enabled"))
    r = _cmd(d, "set_zones", targets=["Strip|"], set={"effect": "rainbow"})
    assert d.config.get(("devices", "Strip", "animation"))["effect"] == "rainbow"
    _cmd(d, "set_zones", targets=["Strip|"], set={"effect": None})
    assert d.config.get(("devices", "Strip", "animation")) is None
    assert not _cmd(d, "set_zones", targets=["Strip|"], set={"pattern": "x"})["ok"]
    assert not _cmd(d, "set_zones", targets=[], set={"enabled": True})["ok"]
    assert _cmd(d, "set_zone_strip", device="Strip", zone="", hidden=True)["ok"]
    assert d.config.get(("devices", "Strip", "hidden")) is True


def test_hands_off_for_every_strip_from_the_everything_card(d):
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["ff0000"] * 4
    assert _cmd(d, "set_all", field="hands_off", value=True)["ok"]
    n = len(d.openrgb.sent)
    _cmd(d, "set_all", field="pattern_colors", value=["00ff00"])
    d._update_all_devices()
    assert len(d.openrgb.sent) == n                     # nothing sent while Iridia leaves them alone
    assert _cmd(d, "set_all", field="hands_off", value=False)["ok"]
    d._update_all_devices()
    assert d.openrgb.last("Strip") == ["00ff00"] * 4
    assert not _cmd(d, "set_all", field="hands_off", value="yes")["ok"]


def test_a_cards_speed_slider_sets_each_strips_own_effect(d):
    from iridia import animations
    assert _cmd(d, "set_zone_animation", device="Strip", zone="", animation={"effect": "breathing"})["ok"]
    r = _cmd(d, "set_zones", targets=["Strip|"], set={"speed": 100})          # fastest
    assert r["ok"]
    a = d.config.get(("devices", "Strip", "animation"))
    assert a["effect"] == "breathing" and a["speed"] == animations.speed_value("breathing", 100) == 0.5
    assert _cmd(d, "set_zones", targets=["Strip|"], set={"speed": 0})["ok"]  # slowest: the longest breath
    assert d.config.get(("devices", "Strip", "animation"))["speed"] == 30.0
    assert not _cmd(d, "set_zones", targets=["Strip|"], set={"speed": 150})["ok"]
    _cmd(d, "set_zone_animation", device="Strip", zone="", animation=None)
    assert _cmd(d, "set_zones", targets=["Strip|"], set={"speed": 70})["ok"]  # no effect: left alone
    assert d.config.get(("devices", "Strip", "animation")) is None


def test_speed_levels_round_trip():
    from iridia import animations as A
    for e in A.ORDER:
        if "speed" in A.EFFECTS[e]:
            for lvl in (0, 25, 50, 100):
                assert abs(A.speed_level(e, A.speed_value(e, lvl)) - lvl) <= 1
            assert A.speed_level(e, A.speed_value(e, 80)) > A.speed_level(e, A.speed_value(e, 20))


def test_a_card_keeps_its_scenes():
    from iridia.looks import clean_card
    t = clean_card({"type": "card", "targets": ["*"], "controls": ["scenes", "nope"], "scenes": ["a1", "a1", 3, "b2"]})
    assert t["controls"] == ["scenes"] and t["scenes"] == ["a1", "b2"]
    assert clean_card({"type": "card", "targets": ["*"], "controls": ["power"]})["scenes"] == []


def test_a_cards_control_switch_and_brightness_leave_the_monitor(d):
    _cmd(d, "set_zone_brightness_sync", device="Strip", zone="", enabled=True)
    # the card's slider: its own brightness, and no longer following the monitor
    assert _cmd(d, "set_zones", targets=["Strip|"], set={"brightness": 40, "brightness_sync": False})["ok"]
    zc = d.config.get(("devices", "Strip"))
    assert zc["manual_brightness"] == 40 and not zc.get("brightness_sync")
    # "Iridia controls it" off: nothing sent; on again: back
    assert _cmd(d, "set_zones", targets=["Strip|"], set={"hands_off": True})["ok"]
    assert d.config.get(("devices", "Strip", "hands_off"))
    assert _cmd(d, "set_zones", targets=["Strip|"], set={"hands_off": False})["ok"]
    assert not d.config.get(("devices", "Strip", "hands_off"))


def test_each_strip_follows_its_own_monitor_and_reports_its_level(d):
    """A strip can follow another monitor than the main one; the status says every strip's level."""
    d.ddc.available, d.ddc.source, d.ddc.bus, d.ddc.brightness = True, "ddc", 3, 20
    d.ddc.readings = {}
    for z in ("A", "B"):
        _cmd(d, "set_zone_brightness_sync", device="Hub v1.0", zone=z, enabled=True)
    d._read_brightness()
    assert _cmd(d, "set_zone_strip", device="Hub v1.0", zone="B", brightness_monitor=7)["ok"]
    assert not _cmd(d, "set_zone_strip", device="Hub v1.0", zone="B", brightness_monitor="x")["ok"]
    d._read_brightness()
    assert d.ddc.wanted == {7}
    lv = _cmd(d, "status")["zone_brightness"]
    assert lv["Hub v1.0|A"] == 20 and lv["Hub v1.0|B"] == 20       # not read yet: the main monitor's
    d.ddc.readings = {7: 65}
    lv = _cmd(d, "status")["zone_brightness"]
    assert lv["Hub v1.0|A"] == 20 and lv["Hub v1.0|B"] == 65 and lv["Strip|"] == 100
    assert _cmd(d, "set_zone_strip", device="Hub v1.0", zone="B", brightness_monitor=None)["ok"]
    assert "brightness_monitor" not in d.config.get(("devices", "Hub v1.0", "zones", "B"))
    assert _cmd(d, "status")["zone_brightness"]["Hub v1.0|B"] == 20


def test_reset_strips_sets_every_openrgb_strip_up_again(d):
    """Reset strips to defaults (Service page): OpenRGB devices are set up as on a new install, a header
    with no size gets one; network lights keep their settings."""
    d.openrgb.resizable = True
    d.openrgb.real = {"New Board": ["ARGB 1"]}
    d.config.set("devices", {
        "New Board": {"enabled": True, "zones": {"ARGB 1": {"enabled": False, "unsized": True, "led_count": 0,
                                                           "display_name": "Old name"}}},
        "Lamp": {"net": "wiz", "enabled": True, "display_name": "Desk lamp"}})
    assert d._cmd_reset_strips({})["ok"]
    z = d.config.get(("devices", "New Board", "zones", "ARGB 1"))
    assert z["enabled"] and z["led_count"] == d.GUESSED_SIZE and "display_name" not in z
    assert d.config.get(("devices", "Lamp", "display_name")) == "Desk lamp"
    assert "Strip" not in d.config.get("devices")       # not reported by OpenRGB: gone


def test_reset_strips_needs_openrgb(d):
    d.openrgb.real = {}
    assert not d._cmd_reset_strips({})["ok"]


def test_diagnostics_spot_a_strip_with_no_led_count():
    from iridia.diagnostics import run_checks
    st = {"openrgb_connected": True,
          "devices": [{"name": "Board", "mode": "Direct",
                       "zones": [{"name": "ARGB 1", "led_count": 0}, {"name": "ARGB 2", "led_count": 0},
                                 {"name": "ARGB 3", "led_count": 60}]}],
          "device_configs": {"Board": {"enabled": True, "zones": {
              "ARGB 1": {"enabled": False, "unsized": True},
              "ARGB 2": {"enabled": False, "unsized": True, "hidden": True},
              "ARGB 3": {"enabled": True, "led_count": 60, "size_guessed": True}}}}}
    checks = {c.label: c for c in run_checks(st, True)}
    dark = checks["LED count of 'Board'"]
    assert dark.ok is False and "ARGB 1" in dark.detail and "ARGB 2" not in dark.detail
    assert "ARGB 3" in checks["Sizes of 'Board'"].detail


def test_zone_size_limits_are_read_with_either_openrgb_client():
    """Iridia's own client has a zone's limits on the zone; openrgb-python only in the device's raw data.
    Without them a header with no size couldn't be given one."""
    from types import SimpleNamespace as NS

    from iridia.openrgb_ctl import _limits
    own = NS(leds_min=0, leds_max=300)
    assert _limits(NS(), 0, own) == {"leds_min": 0, "leds_max": 300}
    dev = NS(data=NS(zones=[NS(leds_min=1, leds_max=120)]))
    assert _limits(dev, 0, NS(name="ARGB 1")) == {"leds_min": 1, "leds_max": 120}
    assert _limits(NS(), 3, NS()) == {"leds_min": 0, "leds_max": 0}


def test_a_zone_appearing_on_a_known_device_isnt_guessed(d):
    """A zone OpenRGB starts reporting on a device you've set up is added off, not resized: guessing
    there lit dozens of channels a controller listed."""
    d.openrgb.resizable = True
    d.openrgb.real = {"Board": ["ARGB 1", "ARGB 2"]}
    d.config.set(("devices", "Board"), {"enabled": True, "zones": {
        "ARGB 1": {"enabled": False, "hands_off": True, "hidden": True, "led_count": 20}}})
    d._autoadd_devices()
    z = d.config.get(("devices", "Board", "zones", "ARGB 2"))
    assert d.openrgb.resized == []
    assert not z["enabled"] and z["unsized"] and not z.get("size_guessed")
    assert z["hands_off"] and z["hidden"]           # like the device's other zones


def test_a_device_listing_many_unsized_headers_gets_no_guesses(d):
    d.openrgb.resizable = True
    d.openrgb.real = {"Hub": [f"Header {i}" for i in range(1, d.MAX_GUESSED_ZONES + 2)]}
    d._autoadd_devices()
    zones = d.config.get(("devices", "Hub", "zones"))
    assert d.openrgb.resized == []
    assert all(not zc["enabled"] and zc["unsized"] and zc["hidden"] for zc in zones.values())


def test_a_batch_of_new_zones_on_a_known_device_comes_in_hidden(d):
    names = ["ARGB 1"] + [f"Addressable RGB Header {i}" for i in range(3, 52)]
    d.openrgb.real = {"Board": names}
    d.config.set(("devices", "Board"), {"enabled": True, "zones": {"ARGB 1": {"enabled": True, "led_count": 30}}})
    d._autoadd_devices()
    zones = d.config.get(("devices", "Board", "zones"))
    assert all(zones[n]["hidden"] and not zones[n]["enabled"] for n in names[1:])
    assert not zones["ARGB 1"].get("hidden")


def _swarm_zones(n=12, **extra):
    return {f"Zone 0x{i:04X}": dict({"enabled": True, "led_count": 1}, **extra) for i in range(n)}


def test_a_new_device_listing_many_one_led_zones_is_added_off_and_ignored(d):
    names = list(_swarm_zones())
    d.openrgb.real = {"Mouse": names}
    d.openrgb.sizes = {("Mouse", z): 1 for z in names}
    d._autoadd_devices()
    cfg = d.config.get(("devices", "Mouse"))
    assert cfg["enabled"] is False and len(cfg["zones"]) == 12 and cfg["swarm_ignored"] and cfg["ignored"]
    assert all(zc["hidden"] and zc["hands_off"] for zc in cfg["zones"].values())


def test_a_device_already_set_up_as_many_one_led_zones_is_ignored_once(d):
    d.config.set("devices", {"Mouse": {"enabled": True, "zones": _swarm_zones()},
                             "Strips": {"enabled": True, "zones": _swarm_zones(3, led_count=30)}})
    d._migrate_swarms()
    mouse = d.config.get(("devices", "Mouse"))
    assert mouse["enabled"] is False and mouse["ignored"] and all(zc["hidden"] for zc in mouse["zones"].values())
    assert d.config.get(("devices", "Strips"))["enabled"] is True
    d.config.set(("devices", "Mouse", "enabled"), True)         # switched back on from the Devices tab
    d._migrate_swarms()
    assert d.config.get(("devices", "Mouse"))["enabled"] is True


def test_a_device_1_4_9_switched_off_is_ignored_but_one_switched_back_on_is_not(d):
    d.config.set("devices", {"Off": {"enabled": False, "swarm_checked": True, "zones": _swarm_zones()},
                             "On": {"enabled": True, "swarm_checked": True, "zones": _swarm_zones()}})
    d._migrate_swarms()
    assert d.config.get(("devices", "Off"))["ignored"] and not d.config.get(("devices", "On")).get("ignored")


def test_a_brightness_range_set_before_the_stretch_switch_keeps_stretching_once(d):
    d.config.set("devices", {"A": {"enabled": True, "zones": {"z": {"brightness_range": [20, 60]},
                                                              "y": {"brightness_range": [0, 100]}}}})
    d._migrate_range_remap()
    zones = d.config.get(("devices", "A"))["zones"]
    assert zones["z"]["range_remap"] is True and "range_remap" not in zones["y"]
    d.config.set(("devices", "A", "zones", "y", "brightness_range"), [10, 50])    # set later, with the switch off
    d._migrate_range_remap()
    assert "range_remap" not in d.config.get(("devices", "A"))["zones"]["y"]


def test_one_led_zones_you_set_up_are_left_alone(d):
    zones = _swarm_zones()
    zones["Zone 0x0000"]["display_name"] = "Desk LED"
    d.config.set("devices", {"Leds": {"enabled": True, "zones": zones}})
    d._migrate_swarms()
    assert d.config.get(("devices", "Leds"))["enabled"] is True


def test_headers_guessed_by_mistake_are_hidden_again(d):
    many = {f"Addressable RGB Header {i}": {"enabled": True, "led_count": 60, "hw_size": 60, "size_guessed": True}
            for i in range(3, 52)}
    many["Addressable RGB Header 1"] = {"enabled": True, "led_count": 30}
    alone = {"Aura 1": {"enabled": False, "hands_off": True, "led_count": 10},
             "Aura 2": {"enabled": True, "led_count": 60, "hw_size": 60, "size_guessed": True}}
    fine = {"ARGB 1": {"enabled": True, "led_count": 60, "hw_size": 60, "size_guessed": True}}
    d.config.set("devices", {"Board": {"enabled": True, "zones": many},
                             "Asus": {"enabled": True, "zones": alone},
                             "Fresh": {"enabled": True, "zones": fine}})
    d._migrate_guessed_zones()
    zones = d.config.get(("devices", "Board", "zones"))
    bad = [zc for z, zc in zones.items() if z != "Addressable RGB Header 1"]
    assert all(not zc["enabled"] and zc["hidden"] and not zc["size_guessed"] and "hw_size" not in zc for zc in bad)
    assert zones["Addressable RGB Header 1"]["enabled"] and not zones["Addressable RGB Header 1"].get("hidden")
    a2 = d.config.get(("devices", "Asus", "zones", "Aura 2"))
    assert not a2["enabled"] and a2["hidden"]
    f1 = d.config.get(("devices", "Fresh", "zones", "ARGB 1"))      # a real fresh-install guess stays
    assert f1["enabled"] and f1["size_guessed"]


class _GrowingOpenRGB:
    """A controller whose driver adds a zone every time one of its zones is resized (the OpenRGB bug
    that filled a board with 'Addressable RGB Header 3..51')."""

    @staticmethod
    def install(d, names):
        d.openrgb.resizable = True
        d.openrgb.real = {"Board": list(names)}
        plain = type(d.openrgb).resize_zone

        def resize(device, zone, size):
            err = plain(d.openrgb, device, zone, size)
            if not err:
                zs = d.openrgb.real[device]
                d.openrgb.real = {**d.openrgb.real, device: [*zs, f"Addressable RGB Header {len(zs) + 1}"]}
            return err
        d.openrgb.resize_zone = resize


def test_a_controller_that_grows_zones_on_resize_is_left_alone(d):
    _GrowingOpenRGB.install(d, ["Addressable RGB Header 1", "Addressable RGB Header 2"])
    d._autoadd_devices()                         # new device: both headers guessed, two zones appear
    assert len(d.openrgb.resized) == 2
    for _ in range(5):
        d._autoadd_devices()
    assert len(d.openrgb.resized) == 2           # no loop: the new zones aren't resized
    dev = d.config.get(("devices", "Board"))
    assert dev["no_auto_resize"]
    extra = [dev["zones"][f"Addressable RGB Header {i}"] for i in (3, 4)]
    assert all(zc["hidden"] and zc["phantom"] and not zc["enabled"] for zc in extra)
    # OpenRGB restarts: the extra zones are gone, and so are their entries
    d.openrgb.real = {"Board": ["Addressable RGB Header 1", "Addressable RGB Header 2"]}
    d._autoadd_devices()
    assert set(d.config.get(("devices", "Board", "zones"))) == {"Addressable RGB Header 1", "Addressable RGB Header 2"}
    # and a header it forgot the size of isn't resized again by itself
    d.openrgb.sizes = {}
    d._resized.clear()
    d._autoadd_devices()
    assert len(d.openrgb.resized) == 2


def test_reset_strips_keeps_a_growing_controller_left_alone(d):
    d.openrgb.resizable = True
    d.openrgb.real = {"Board": ["H 1", "H 2"]}
    d.openrgb.sizes = {("Board", "H 1"): 30, ("Board", "H 2"): 60}
    d.config.set("devices", {"Board": {"enabled": True, "no_auto_resize": True, "zones": {
        "H 1": {"enabled": True, "led_count": 30}, "H 2": {"phantom": True, "hidden": True, "enabled": False}}}})
    assert d._cmd_reset_strips({})["ok"]
    dev = d.config.get(("devices", "Board"))
    assert dev["no_auto_resize"] and dev["zones"]["H 2"]["hidden"] and not dev["zones"]["H 2"]["enabled"]
    assert d.openrgb.resized == []


def test_diagnostics_explain_a_controller_left_alone():
    from iridia.diagnostics import run_checks
    st = {"openrgb_connected": True,
          "devices": [{"name": "Board", "mode": "Direct", "zones": [{"name": "H 1", "led_count": 30}]}],
          "device_configs": {"Board": {"enabled": True, "no_auto_resize": True, "zones": {
              "H 1": {"enabled": True, "led_count": 30},
              "H 3": {"phantom": True, "hidden": True, "enabled": False}}}}}
    checks = {c.label: c for c in run_checks(st, True)}
    assert checks["Zones of 'Board'"].ok                      # the extra zone being gone isn't a problem
    assert "1 extra zone" in checks["Resizing 'Board'"].detail


def test_ignoring_a_device_leaves_it_alone_and_not_missing(d):
    d.config.set("devices", {"Board": {"enabled": True, "zones": {"A": {"enabled": True, "led_count": 5}}},
                             "Bulb": {"enabled": True, "led_count": 1}})
    assert d._cmd_set_device_ignored({"device": "Board", "ignored": True})["ok"]
    assert d._cmd_set_device_ignored({"device": "Bulb", "ignored": True})["ok"]
    for cfg in (d.config.get(("devices", "Board")), d.config.get(("devices", "Board", "zones", "A")),
                d.config.get(("devices", "Bulb"))):
        assert cfg["hands_off"] and cfg["hidden"]
    assert d.config.get(("devices", "Board"))["ignored"]
    d._check_missing_devices()
    assert not d._device_missing_since
    d._cmd_set_device_ignored({"device": "Board", "ignored": False})
    board = d.config.get(("devices", "Board"))
    assert "ignored" not in board and "hands_off" not in board["zones"]["A"]
    assert not d._cmd_set_device_ignored({"device": "Nope", "ignored": True})["ok"]


def _halves(tmp_path):
    """A clip with the left half red and the right half blue."""
    clip = tmp_path / "halves.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "nullsrc=s=64x36:d=1:r=20,geq=r='if(lt(X,32),255,0)':g=0:b='if(lt(X,32),0,255)'",
                    "-pix_fmt", "yuv420p", str(clip)], check=True)
    return str(clip)


def _import(d, path, **kw):
    assert _cmd(d, "canvas_import", path=path, **kw)["ok"]
    end = time.time() + 30
    while d._canvas_import is not None and not d._canvas_import["error"] and time.time() < end:
        time.sleep(0.05)
    assert d._canvas_import is None, d._canvas_import
    return _cmd(d, "status")["canvas"]


def _room(d, monkeypatch):
    d.config.set(("devices", "Strip", "led_count"), 8)
    pts = [[x * 10.0 + 5, 5.0] for x in range(8)]
    monkeypatch.setattr(d, "_canvas_points", lambda key, n: (pts, 10.0) if key == "Strip|" else None)
    monkeypatch.setattr(d, "_canvas_box", lambda: (0.0, 0.0, 80.0, 10.0))


def _wait_loaded(d):
    end = time.time() + 10
    while not d.canvas.sync(d._canvas_cfg()) and time.time() < end:
        time.sleep(0.05)


@pytest.mark.skipif(not canvas.available(), reason="needs ffmpeg")
def test_a_clip_imported_into_the_canvas_plays_over_the_strip(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    _room(d, monkeypatch)
    try:
        st = _import(d, _halves(tmp_path))
        assert st["enabled"] and len(st["library"]) == 1 and len(st["layers"]) == 1
        assert st["library"][0]["file"].endswith(".gif")
        lid = st["layers"][0]["id"]
        _cmd(d, "canvas_layer", action="update", id=lid, fields={"w": 1.0, "x": 0.5, "y": 0.5})
        _wait_loaded(d)
        job = _jobs(d)["Strip|"]
        assert job.frame(0.0)[-1][2] < 150            # it fades in from the strip's own look, not instantly
        time.sleep(daemon_mod.CANVAS_FADE_IN + 0.1)
        fr = job.frame(0.0)
        assert fr[0][0] > 150 and fr[0][2] < 60 and fr[-1][2] > 150 and fr[-1][0] < 60   # red to blue
        assert _cmd(d, "canvas_frame")["layers"][0]["size"] == [64, 36]
        # ignoring the monitor's brightness is a switch
        assert _cmd(d, "set_canvas", follow_brightness=False)["ok"]
        # a layer for other strips leaves this one alone
        _cmd(d, "canvas_layer", action="update", id=lid, fields={"strips": ["Hub v1.0|A"]})
        d._refresh_animations(True)
        assert "Strip|" not in {j.key for _w, js in d._animator._jobs.values() for j in js}
        # deleting the clip takes its layer off the canvas
        assert _cmd(d, "canvas_delete", id=st["library"][0]["id"])["ok"]
        assert _cmd(d, "status")["canvas"]["layers"] == [] and _cmd(d, "status")["canvas"]["library"] == []
    finally:
        d._shutdown()


def test_canvas_layers_can_be_locked_and_are_checked(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "library.json").write_text('{"items": [{"id": "c1", "name": "x", "file": "c1.gif"}]}')
    assert not _cmd(d, "canvas_layer", action="add", item="nope")["ok"]
    assert not _cmd(d, "set_canvas", locked="yes")["ok"]
    assert not _cmd(d, "canvas_layer", action="spin")["ok"]
    assert _cmd(d, "canvas_layer", action="add", item="c1")["ok"]
    cv = _cmd(d, "status")["canvas"]
    lid = cv["layers"][0]["id"]
    assert _cmd(d, "canvas_layer", action="update", id=lid, fields={"x": 0.2, "locked": True})["ok"]
    r = _cmd(d, "canvas_layer", action="update", id=lid, fields={"x": 0.9})
    assert not r["ok"] and "locked" in r["error"]
    assert _cmd(d, "canvas_layer", action="update", id=lid, fields={"hue": 30})["ok"]     # tuning isn't moving
    assert _cmd(d, "canvas_layer", action="update", id=lid, fields={"locked": False, "x": 0.9})["ok"]
    _cmd(d, "set_canvas", locked=True)
    assert not _cmd(d, "canvas_layer", action="update", id=lid, fields={"w": 2.0})["ok"]
    assert not _cmd(d, "canvas_layer", action="update", id=lid, fields={"x": 0.1, "locked": False})["ok"]   # the canvas lock holds
    assert not _cmd(d, "canvas_layer", action="add", item="c1", fields=[1])["ok"]
    assert _cmd(d, "canvas_layer", action="add", item="c1", fields={"id": "zz", "item": "x", "hue": 20})["ok"]
    _cmd(d, "canvas_layer", action="remove", id=[x["id"] for x in _cmd(d, "status")["canvas"]["layers"]][-1])
    _cmd(d, "canvas_layer", action="add", item="c1")
    ids = [x["id"] for x in _cmd(d, "status")["canvas"]["layers"]]
    _cmd(d, "canvas_layer", action="raise", id=ids[0])
    assert [x["id"] for x in _cmd(d, "status")["canvas"]["layers"]] == ids[::-1]
    assert _cmd(d, "canvas_layer", action="remove", id=ids[0])["ok"]
    assert len(_cmd(d, "status")["canvas"]["layers"]) == 1


def test_canvas_layouts_are_copies_that_leave_the_layout_page_alone(d, monkeypatch, tmp_path):
    live = tmp_path / "layout.json"
    live.write_text('{"version": 1, "strips": []}')
    monkeypatch.setattr(daemon_mod.lay_mod, "PATH", str(live))
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    assert not _cmd(d, "canvas_layout", action="create", name="")["ok"]
    assert not _cmd(d, "canvas_layout", action="create", name="x", source="nope")["ok"]
    r = _cmd(d, "canvas_layout", action="create", name="Desk only")
    assert r["ok"]
    cv = _cmd(d, "status")["canvas"]
    new = cv["layouts"][0]
    assert new["name"] == "Desk only" and cv["layout"] == new["id"]
    assert cv["layout_file"] == str(tmp_path / "copies" / f"{new['id']}.json") and os.path.isfile(cv["layout_file"])
    assert cv["live_layout"] == str(live)
    assert _cmd(d, "canvas_layout", action="rename", id=new["id"], name="Desk")["ok"]
    assert _cmd(d, "status")["canvas"]["layouts"][0]["name"] == "Desk"
    assert _cmd(d, "canvas_layout", action="use", id="")["ok"] and _cmd(d, "status")["canvas"]["layout"] == ""
    assert not _cmd(d, "canvas_layout", action="use", id="nope")["ok"]
    assert _cmd(d, "canvas_layout", action="delete", id=new["id"])["ok"]
    assert _cmd(d, "status")["canvas"]["layouts"] == [] and not os.path.exists(cv["layout_file"])
    assert live.read_text() == '{"version": 1, "strips": []}'          # never touched


def test_canvas_presets_keep_and_restore_a_whole_setup(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "library.json").write_text('{"items": [{"id": "c1", "name": "x", "file": "c1.gif"}]}')
    _cmd(d, "canvas_layer", action="add", item="c1", fields={"x": 0.2, "hue": 40})
    _cmd(d, "set_canvas", follow_brightness=False)
    assert not _cmd(d, "canvas_preset", action="save", name=" ")["ok"]
    assert _cmd(d, "canvas_preset", action="save", name="Fire")["ok"]
    cv = _cmd(d, "status")["canvas"]
    pid = cv["presets"][0]["id"]
    assert cv["preset"] == pid and not cv["preset_changed"] and cv["presets"][0]["layers"][0]["hue"] == 40
    lid = cv["layers"][0]["id"]
    _cmd(d, "canvas_layer", action="update", id=lid, fields={"hue": 90})
    _cmd(d, "set_canvas", follow_brightness=True, enabled=False)
    assert _cmd(d, "status")["canvas"]["preset_changed"]
    assert _cmd(d, "canvas_preset", action="apply", id=pid)["ok"]
    cv = _cmd(d, "status")["canvas"]
    assert cv["enabled"] and cv["follow_brightness"] is False and cv["layers"][0]["hue"] == 40 and not cv["preset_changed"]
    _cmd(d, "canvas_layout", action="create", name="Mine")
    _cmd(d, "canvas_preset", action="save", name="On Mine")
    mine = _cmd(d, "status")["canvas"]["layout"]
    _cmd(d, "canvas_layout", action="delete", id=mine)                  # a preset whose layout is gone falls back
    _cmd(d, "canvas_preset", action="apply", id=_cmd(d, "status")["canvas"]["presets"][1]["id"])
    assert _cmd(d, "status")["canvas"]["layout"] == ""
    assert _cmd(d, "canvas_preset", action="rename", id=pid, name="Flames")["ok"]
    assert _cmd(d, "canvas_preset", action="delete", id=pid)["ok"]
    assert [p["name"] for p in _cmd(d, "status")["canvas"]["presets"]] == ["On Mine"]
    assert not _cmd(d, "canvas_preset", action="apply", id="nope")["ok"]


def test_canvas_layouts_only_place_strips_the_patterns_stay(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "library.json").write_text('{"items": [{"id": "c1", "name": "x", "file": "c1.gif"}]}')
    _cmd(d, "canvas_layer", action="add", item="c1")
    _cmd(d, "canvas_layout", action="create", name="Two")
    two = _cmd(d, "status")["canvas"]
    assert len(two["layers"]) == 1
    _cmd(d, "canvas_layout", action="use", id="")
    assert len(_cmd(d, "status")["canvas"]["layers"]) == 1
    _cmd(d, "canvas_layout", action="use", id=two["layout"])
    assert _cmd(d, "canvas_layout", action="delete", id=two["layout"])["ok"]
    cv = _cmd(d, "status")["canvas"]
    assert cv["layout"] == "" and len(cv["layers"]) == 1                 # deleting a layout takes no pattern with it


def test_a_preset_keeps_which_clone_gives_the_colours(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    _cmd(d, "set_canvas", source={"A|1": "s1"})
    _cmd(d, "canvas_preset", action="save", name="One")
    pid = _cmd(d, "status")["canvas"]["presets"][0]["id"]
    assert _cmd(d, "status")["canvas"]["presets"][0]["source"] == {"A|1": "s1"}
    _cmd(d, "set_canvas", source={"A|1": "s2"})
    assert _cmd(d, "status")["canvas"]["preset_changed"]
    _cmd(d, "canvas_preset", action="apply", id=pid)
    cv = _cmd(d, "status")["canvas"]
    assert cv["source"] == {"A|1": "s1"} and not cv["preset_changed"]


def test_a_scene_can_put_a_canvas_preset_on_and_take_it_off(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    _cmd(d, "set_canvas", enabled=False, follow_brightness=False)
    _cmd(d, "canvas_preset", action="save", name="Game")
    pid = _cmd(d, "status")["canvas"]["presets"][0]["id"]
    _cmd(d, "set_canvas", enabled=False, follow_brightness=True)
    d._scene_canvas_update(pid)
    cv = _cmd(d, "status")["canvas"]
    assert cv["enabled"] and cv["follow_brightness"] is False                # the scene's preset is on
    d._scene_canvas_update(None)
    cv = _cmd(d, "status")["canvas"]
    assert not cv["enabled"] and cv["follow_brightness"] is True             # and gone with the scene
    d._scene_canvas_update("nope")                                           # a deleted preset does nothing
    assert not _cmd(d, "status")["canvas"]["enabled"]


def test_canvas_smoothing_is_a_number_from_zero_to_one(d):
    assert _cmd(d, "set_canvas", smooth=2)["ok"] and _cmd(d, "status")["canvas"]["smooth"] == 1.0
    assert not _cmd(d, "set_canvas", smooth="lots")["ok"] and not _cmd(d, "set_canvas", smooth=True)["ok"]


def test_a_clone_can_be_the_one_that_gives_a_strips_colours(d, monkeypatch, tmp_path):
    lay = tmp_path / "layout.json"
    monkeypatch.setattr(daemon_mod.lay_mod, "PATH", str(lay))
    layout = daemon_mod.lay_mod.Layout(str(lay))
    layout.strips = [{"id": "orig", "zone": "Strip|", "clone": False, "x": 0.0, "y": 0.0, "flip": False, "locked": False,
                      "hidden": False, "segments": [{"angle": 0, "spacing": 10.0, "len": 8}]},
                     {"id": "copy", "zone": "Strip|", "clone": True, "x": 0.0, "y": 50.0, "flip": False, "locked": False,
                      "hidden": False, "segments": [{"angle": 0, "spacing": 10.0, "len": 8}]}]
    layout.save()
    monkeypatch.setattr(daemon_mod.lay_mod.Layout, "ensure_zones", lambda self, keys: None, raising=False)
    first = d._canvas_points("Strip|", 8)
    assert first is not None and first[0][0][1] == 0.0                 # the original's place by default
    assert _cmd(d, "set_canvas", source={"Strip|": "copy"})["ok"]
    assert d._canvas_points("Strip|", 8)[0][0][1] == 50.0               # now the clone's
    assert _cmd(d, "set_canvas", source={"Strip|": "gone"})["ok"]
    assert d._canvas_points("Strip|", 8)[0][0][1] == 0.0                # a pick that's gone falls back
    assert not _cmd(d, "set_canvas", source=["x"])["ok"]


def test_canvas_screen_adds_one_screen_pattern_and_hides_it_when_off(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    monkeypatch.setattr("iridia.screencast.available", lambda: True)
    monkeypatch.setattr("iridia.screencast.ScreenPlayer.start", lambda self, *a, **k: None)
    assert not _cmd(d, "canvas_screen", on="yes")["ok"]
    assert _cmd(d, "canvas_screen", on=True)["ok"]
    assert _cmd(d, "canvas_screen", on=True)["ok"]                      # asking twice doesn't add a second one
    cv = _cmd(d, "status")["canvas"]
    assert cv["enabled"] and [x["item"] for x in cv["layers"]] == ["screen"] and not cv["layers"][0]["hidden"]
    assert _cmd(d, "canvas_screen", on=False)["ok"]
    assert _cmd(d, "status")["canvas"]["layers"][0]["hidden"]


def test_up_to_three_screens_each_on_its_own(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    monkeypatch.setattr("iridia.screencast.available", lambda: True)
    monkeypatch.setattr("iridia.screencast.ScreenPlayer.start", lambda self, *a, **k: None)
    assert not _cmd(d, "canvas_screen", on=True, source="screen4")["ok"]
    for src in ("screen", "screen2", "screen3"):
        assert _cmd(d, "canvas_screen", on=True, source=src)["ok"]
    assert not _cmd(d, "canvas_layer", action="add", item="screen2")["ok"]        # one layer for each
    assert [x["item"] for x in _cmd(d, "status")["canvas"]["layers"]] == ["screen", "screen2", "screen3"]
    assert _cmd(d, "canvas_screen", on=False, source="screen2")["ok"]
    hidden = {x["item"]: x["hidden"] for x in _cmd(d, "status")["canvas"]["layers"]}
    assert hidden == {"screen": False, "screen2": True, "screen3": False}
    assert _cmd(d, "canvas_screen", on=False)["ok"]                                # no source: all of them
    assert all(x["hidden"] for x in _cmd(d, "status")["canvas"]["layers"])


def test_a_screen_that_comes_back_lies_where_it_did(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    import iridia.screencast as sc
    monkeypatch.setattr(sc, "available", lambda: True)
    assert _cmd(d, "canvas_screen", on=True)["ok"]
    lid = _cmd(d, "status")["canvas"]["layers"][0]["id"]
    _cmd(d, "canvas_layer", action="update", id=lid, fields={"x": 0.3, "w": 0.2, "ease": 0.9})
    _cmd(d, "canvas_layer", action="remove", id=lid)
    assert not _cmd(d, "status")["canvas"]["layers"]
    assert _cmd(d, "canvas_screen", on=True)["ok"]
    back = _cmd(d, "status")["canvas"]["layers"][0]
    assert (back["x"], back["w"], back["ease"], back["hidden"]) == (0.3, 0.2, 0.9, False)


def test_canvas_brightness_following_can_differ_per_strip_and_belongs_to_a_preset(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    assert _cmd(d, "set_canvas", follow_strips={"A|1": False})["ok"]
    assert not _cmd(d, "set_canvas", follow_strips={"A|1": "no"})["ok"] and not _cmd(d, "set_canvas", follow_strips=[1])["ok"]
    _cmd(d, "canvas_preset", action="save", name="P")
    pid = _cmd(d, "status")["canvas"]["presets"][0]["id"]
    assert _cmd(d, "status")["canvas"]["presets"][0]["follow_strips"] == {"A|1": False}
    _cmd(d, "set_canvas", follow_strips={})
    assert _cmd(d, "status")["canvas"]["preset_changed"]
    _cmd(d, "canvas_preset", action="apply", id=pid)
    assert _cmd(d, "status")["canvas"]["follow_strips"] == {"A|1": False}


def test_a_strip_off_the_monitor_can_have_its_own_brightness_on_the_canvas(d):
    assert _cmd(d, "set_canvas", bright_strips={"A|1": 140, "B|": 30.6})["ok"]
    assert _cmd(d, "status")["canvas"]["bright_strips"] == {"A|1": 100, "B|": 30}
    assert not _cmd(d, "set_canvas", bright_strips={"A|1": "x"})["ok"] and not _cmd(d, "set_canvas", bright_strips=5)["ok"]


def test_a_preset_keeps_smoothing_and_averaging(d, monkeypatch, tmp_path):
    monkeypatch.setattr(canvas, "LAYOUT_DIR", str(tmp_path / "copies"))
    _cmd(d, "set_canvas", smooth=0.9, average=0.1)
    _cmd(d, "canvas_preset", action="save", name="P")
    pid = _cmd(d, "status")["canvas"]["presets"][0]["id"]
    _cmd(d, "canvas_preset", action="save", name="Q")
    _cmd(d, "set_canvas", smooth=0.2, average=0.8)
    assert _cmd(d, "status")["canvas"]["preset_changed"]
    _cmd(d, "canvas_preset", action="apply", id=pid)
    cv = _cmd(d, "status")["canvas"]
    assert (cv["smooth"], cv["average"]) == (0.9, 0.1) and not cv["preset_changed"]
