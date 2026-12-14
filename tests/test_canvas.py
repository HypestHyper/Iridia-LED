import os
import subprocess
import time

import pytest

from iridia import canvas


ROOM = (0.0, 0.0, 400.0, 100.0)


def test_a_layer_lies_where_its_centre_and_width_say():
    layer = canvas.clean_layer({"id": "a", "x": 0.5, "y": 0.5, "w": 0.5})
    assert canvas.layer_rect(layer, ROOM, 2.0) == (100.0, 0.0, 200.0, 100.0)
    layer = canvas.clean_layer({"id": "a", "x": 0.0, "y": 1.0, "w": 0.25})
    assert canvas.layer_rect(layer, ROOM, 1.0) == (-50.0, 50.0, 100.0, 100.0)


def test_fit_layer_fills_or_fits_the_room():
    assert canvas.fit_layer(ROOM, 16 / 9, cover=True) == {"x": 0.5, "y": 0.5, "rot": 0.0, "w": 1.0}   # the room is wider than 16:9
    assert canvas.fit_layer(ROOM, 16 / 9, cover=False)["w"] == pytest.approx(100 * 16 / 9 / 400, abs=1e-3)
    assert canvas.fit_layer(ROOM, 8.0, cover=True)["w"] == pytest.approx(2.0)


def test_layers_and_settings_are_cleaned():
    assert canvas.clean_layer({"item": "x"}) is None and canvas.clean_layer("no") is None
    layer = canvas.clean_layer({"id": "a", "w": 99, "hue": "red", "speed": 0, "strips": ["A|1", 7], "locked": 1})
    assert layer["w"] == 8.0 and layer["hue"] == 0.0 and layer["speed"] == 0.1
    assert layer["strips"] == ["A|1"] and layer["locked"] is False and layer["blend"] is True
    cfg = canvas.clean_config({"enabled": True, "layers": [{"id": "a"}, {"id": "a"}, {"id": "b"}, "junk"]})
    assert cfg["enabled"] and cfg["follow_brightness"] and [x["id"] for x in cfg["layers"]] == ["a", "b"]
    assert canvas.clean_config(None) == {"enabled": False, "follow_brightness": True, "locked": False, "layers": [],
                                         "layout": "", "layouts": [], "presets": [], "preset": "", "screens": {}, "follow_strips": {}, "bright_strips": {}, "smooth": 0.5, "average": 0.35,
                                         "source": {}}
    cfg = canvas.clean_config({"layout": "gone", "layouts": [{"id": "l1", "name": "  My   room "}, {"id": "l1"}],
                               "presets": [{"id": "p1", "name": "", "layout": "l1", "layers": [{"id": "a"}]}, {}],
                               "preset": "p1"})
    assert cfg["layout"] == "" and cfg["layouts"] == [{"id": "l1", "name": "My room"}]
    assert [(p["id"], p["name"], p["layout"], len(p["layers"])) for p in cfg["presets"]] == [("p1", "Preset", "l1", 1)]
    assert cfg["preset"] == "p1"
    cfg["layout"] = "l1"
    assert canvas.snapshot(cfg)["layout"] == "l1"
    assert canvas.layout_file("", "/live.json") == "/live.json" and canvas.layout_file("l1", "/live.json").endswith("l1.json")


def _two_layers():
    return [canvas.clean_layer({"id": "low", "x": 0.5, "y": 0.5, "w": 1.0}),
            canvas.clean_layer({"id": "top", "x": 0.25, "y": 0.5, "w": 0.5})]


def test_each_led_takes_the_top_layer_that_covers_it():
    pts = [(50, 50), (150, 50), (350, 50), (900, 50)]
    plan = canvas.plan(pts, ROOM, _two_layers(), {"low": 4.0, "top": 4.0}, "A|1")
    assert plan[1][0] == [0, 1] and plan[0][0] == [2]             # the small top layer covers the left half
    assert 3 not in {i for leds, _p in plan.values() for i in leds}   # off every layer: nobody's
    layers = _two_layers()
    layers[1]["strips"] = ["B|1"]                                 # the top clip is for another strip
    assert set(canvas.plan(pts, ROOM, layers, {"low": 4.0, "top": 4.0}, "A|1")) == {0}
    layers = _two_layers()
    layers[1]["hidden"] = True
    assert set(canvas.plan(pts, ROOM, layers, {"low": 4.0, "top": 4.0}, "A|1")) == {0}
    assert canvas.plan(pts, ROOM, _two_layers(), {}, "A|1") == {}   # nothing loaded yet


def test_render_samples_each_layers_frame_and_leaves_the_rest_black():
    layers = [canvas.clean_layer({"id": "a", "hue": 120})]
    assignment = {0: ([0, 2], [(0.0, 0.0), (0.99, 0.0)])}
    red_green = bytes([255, 0, 0, 0, 255, 0])
    out = canvas.render(4, assignment, layers, {"a": (red_green, (2, 1))})
    assert out == [(0, 255, 0), (0, 0, 0), (0, 0, 255), (0, 0, 0)]    # red and green, hue turned 120 degrees
    assert canvas.render(2, assignment, layers, {}) == [(0, 0, 0)] * 2


def test_uv_and_sample_read_the_pixel_under_each_point():
    # 2x2 frame: red, green / blue, white
    frame = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255])
    places = canvas.uv([(25, 25), (75, 25), (25, 75), (75, 75), (200, 10)], (0, 0, 100, 100))
    assert canvas.sample(frame, (2, 2), places) == [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255), (0, 0, 0)]


def test_sample_blends_between_pixels():
    frame = bytes([0, 0, 0, 200, 100, 0])                   # black, then orange
    assert canvas.sample(frame, (2, 1), [(0.5, 0.5), (0.375, 0.5), (0.0, 0.5)]) == [(100, 50, 0), (50, 25, 0), (0, 0, 0)]


def test_frame_size_keeps_the_shape_and_never_upscales():
    assert canvas.frame_size((1920, 1080)) == (160, 90)
    assert canvas.frame_size((64, 64)) == (64, 64)


def _clip(tmp_path, name="red.mp4", secs=1.0):
    clip = tmp_path / name
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c=red:s=64x36:d={secs}:r=20",
                    "-pix_fmt", "yuv420p", str(clip)], check=True)
    return str(clip)


needs_ffmpeg = pytest.mark.skipif(not canvas.available(), reason="needs ffmpeg")


@needs_ffmpeg
def test_a_clip_is_decoded_once_and_plays_in_a_loop(tmp_path):
    frames, size = canvas.decode(_clip(tmp_path))
    assert size == (64, 36) and len(frames) == 20 and len(frames[0]) == 64 * 36 * 3
    assert frames[0][0] > 200 and frames[0][1] < 60
    ready = []
    p = canvas.Player()
    p.start(_clip(tmp_path), blend=False, on_ready=lambda: ready.append(1))
    end = time.time() + 5
    while not ready and time.time() < end:
        time.sleep(0.02)
    assert p.running() and p.size == (64, 36) and not p.loading
    seen = set()
    for _ in range(30):
        seen.add(p.latest()[1])
        time.sleep(0.1)                     # three seconds of a one second clip: it went round
    assert len(seen) >= 10 and max(seen) < 20
    p.speed = 4.0
    t = time.monotonic()
    first = p.latest()[1]
    while time.monotonic() - t < 0.1:
        pass
    assert p.latest()[1] != first
    p.stop()
    assert not p.running() and p.latest() is None


@needs_ffmpeg
def test_a_bad_file_says_why(tmp_path):
    with pytest.raises(ValueError):
        canvas.decode(str(tmp_path / "nope.mp4"))
    (tmp_path / "text.mp4").write_text("not a video")
    with pytest.raises(ValueError):
        canvas.decode(str(tmp_path / "text.mp4"))
    p = canvas.Player()
    p.start(str(tmp_path / "nope.mp4"))
    end = time.time() + 5
    while p.loading and time.time() < end:
        time.sleep(0.02)
    assert p.error and not p.running()


def test_the_loops_end_fades_into_its_start():
    frames = [bytes([i * 10] * 3) for i in range(20)]
    out = canvas.loop_blend(frames, 4)
    assert len(out) == 16 and out[0] == frames[4]
    # the last blended frame is 4/5 the start's fourth frame and 1/5 the clip's last: close to frames[3]
    assert out[-1][0] == int(190 + (30 - 190) * 4 / 5)
    assert canvas.loop_blend(frames[:5], 4) == frames[:5]           # too short: left alone


def test_adjust_turns_hue_scales_saturation_and_brightness():
    assert canvas.adjust([(255, 0, 0)], 120) == [(0, 255, 0)]
    assert canvas.adjust([(255, 0, 0)], sat=0.0) == [(255, 255, 255)]
    assert canvas.adjust([(200, 100, 0)], val=0.5) == [(100, 50, 0)]
    assert canvas.adjust([(1, 2, 3)]) == [(1, 2, 3)]


@needs_ffmpeg
def test_the_library_keeps_imports_as_small_gifs(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    src = _clip(tmp_path)
    a = canvas.import_clip(src)
    b = canvas.import_clip(src, name="Second")
    assert a["file"].endswith(".gif") and a["name"] == "red" and b["name"] == "Second"
    assert [i["id"] for i in canvas.library()] == [a["id"], b["id"]]
    frames, size = canvas.decode(canvas.item_path(a))
    assert size == (64, 36) and frames[0][0] > 200               # the GIF still plays, and is still red
    assert os.path.isfile(os.path.join(canvas.LIB_DIR, a["id"] + ".png"))
    assert canvas.remove_item(b["id"]) and canvas.get_item(b["id"]) is None
    assert not os.path.exists(os.path.join(canvas.LIB_DIR, b["file"]))
    assert not canvas.remove_item("nothere")


def test_a_tall_clip_costs_no_more_than_a_wide_one():
    w, h = canvas.frame_size((1080, 1920))
    assert w * h <= canvas.MAX_PIXELS and h > w
    assert canvas.frame_size((1920, 1080)) == (160, 90)


@needs_ffmpeg
def test_a_failed_import_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path / "lib"))
    monkeypatch.setattr(canvas, "_save_library", lambda items: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        canvas.import_clip(_clip(tmp_path))
    assert os.listdir(canvas.LIB_DIR) == []


def test_the_rooms_edge_is_still_on_the_video():
    frame = bytes([10, 0, 0, 20, 0, 0])
    assert canvas.sample(frame, (2, 1), [(1.0, 1.0), (0.0, 0.0), (1.01, 0.5)]) == [(20, 0, 0), (10, 0, 0), (0, 0, 0)]


def test_the_room_is_only_what_the_layout_page_draws():
    from iridia import layout
    devices = {"A": {"enabled": True, "zones": {"1": {"led_count": 5}, "2": {"led_count": 5, "hidden": True},
                                                "3": {"led_count": 5, "enabled": False}}},
               "Mouse": {"enabled": False, "zones": {"x": {"led_count": 1}}},
               "Bulb": {"enabled": True, "led_count": 1}}
    strips = [{"zone": z} for z in ("A|1", "A|2", "A|3", "Mouse|x", "Bulb|", "Gone|z")]
    strips += [{"zone": "A|1", "clone": True}, {"zone": "A|1", "hidden": True}]
    assert [(s["zone"], n) for s, n in layout.shown(strips, devices)] == [("A|1", 5), ("Bulb|", 1)]


def test_a_turned_clip_is_sampled_turned():
    room = (0.0, 0.0, 100.0, 100.0)
    rect = canvas.layer_rect({"x": 0.5, "y": 0.5, "w": 0.5}, room, 1.0)        # 50x50 around (50, 50)
    assert canvas.local(50, 50, rect, 90) == pytest.approx((0.5, 0.5))
    assert canvas.local(75, 50, rect, 0) == pytest.approx((1.0, 0.5))         # the right edge...
    assert canvas.local(50, 75, rect, 90) == pytest.approx((1.0, 0.5))        # ...turned a quarter clockwise is at the bottom
    layer = canvas.clean_layer({"id": "a", "rot": 400})
    assert layer["rot"] == 180.0 and canvas.clean_layer({"id": "a"})["rot"] == 0.0
    turned = dict(layer, rot=90.0, w=0.5)
    out = canvas.plan([(50, 75), (75, 50)], room, [turned], {"a": 1.0}, "k")
    assert out[0][0] == [0, 1]                       # both still lie on the clip


def test_smoothing_blends_towards_the_next_frame():
    layer = canvas.clean_layer({"id": "a"})
    red, blue = bytes([200, 0, 0]), bytes([0, 0, 100])
    got = {"a": (red, (1, 1), blue, 0.5)}
    assert canvas.render(1, {0: ([0], [(0.5, 0.5)])}, [layer], got) == [(100, 0, 50)]
    assert canvas.render(1, {0: ([0], [(0.5, 0.5)])}, [layer], {"a": (red, (1, 1))}) == [(200, 0, 0)]


def test_a_cropped_clip_lights_only_what_is_kept():
    room = (0.0, 0.0, 100.0, 100.0)
    layer = canvas.clean_layer({"id": "a", "w": 1.0, "crop": [0.5, 0.0, 0.0, 0.0]})        # the left half is cut off
    assert layer["crop"] == [0.5, 0.0, 0.0, 0.0]
    out = canvas.plan([(10, 50), (90, 50)], room, [layer], {"a": 1.0}, "k")
    assert out[0][0] == [1]                                                                 # only the right LED
    wild = canvas.clean_layer({"id": "a", "crop": [0.9, 0.9, 0.9, 0.9]})
    assert wild["crop"][0] + wild["crop"][2] <= 0.951 and wild["crop"][1] + wild["crop"][3] <= 0.951
    assert canvas.clean_layer({"id": "a", "crop": "no"})["crop"] == [0, 0, 0, 0]


def test_fit_and_fill_use_what_is_kept_of_the_clip():
    room = (0.0, 0.0, 400.0, 100.0)
    plain = canvas.fit_layer(room, 2.0, cover=True)
    kept = canvas.fit_layer(room, 2.0, cover=True, crop=(0.5, 0.0, 0.0, 0.0))     # half the width kept: a 1:1 piece
    assert kept["w"] > plain["w"] and kept["x"] < 0.5                              # blown up, the kept half in the middle


def test_clips_can_be_renamed(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path))
    (tmp_path / "library.json").write_text('{"items": [{"id": "c1", "name": "x", "file": "c1.gif"}]}')
    assert canvas.rename_item("c1", "  My   fire ") and canvas.get_item("c1")["name"] == "My fire"
    assert not canvas.rename_item("c1", " ") and not canvas.rename_item("nope", "a")
    assert canvas.clean_layer({"id": "a", "name": "  left   wall "})["name"] == "left wall"


def test_leds_no_layer_reaches_take_the_fill():
    layers = [{"id": "a", "hue": 0, "sat": 1.0, "bright": 1.0}]
    out = canvas.render(3, {0: ([1], [(0.5, 0.5)])}, layers, {"a": (bytes([9, 8, 7]), (1, 1))}, [(1, 1, 1)] * 3)
    assert out == [(1, 1, 1), (9, 8, 7), (1, 1, 1)]


def test_blur_spreads_a_thin_bright_line_so_a_led_averages_its_area():
    w, h = 21, 5
    frame = bytearray(w * h * 3)
    for y in range(h):                                   # one white column in black
        i = (y * w + 10) * 3
        frame[i:i + 3] = b"\xff\xff\xff"
    frame = bytes(frame)
    assert canvas.blur(frame, (w, h), 0.0) is frame
    on_line = canvas.sample(frame, (w, h), [(10.5 / w, 0.5)])[0][0]
    soft = canvas.blur(frame, (w, h), 3.0)
    assert canvas.sample(soft, (w, h), [(10.5 / w, 0.5)])[0][0] < on_line      # dimmer on the line...
    assert canvas.sample(soft, (w, h), [(8.5 / w, 0.5)])[0][0] > 0             # ...and some light beside it


def test_canvas_average_is_kept_between_zero_and_one():
    assert canvas.clean_config({"average": 3})["average"] == 1.0
    assert canvas.clean_config({})["average"] == 0.35


def test_averaging_follows_the_led_spacing_not_the_frame():
    layer = {"id": "a", "x": 0.5, "y": 0.5, "w": 1.0}
    room, frames, aspects = (0, 0, 1000, 500), {"a": (b"", (160, 90))}, {"a": 16 / 9}
    close = canvas.blur_sigmas([layer], room, aspects, frames, 2.0, 0.5)["a"]
    wide = canvas.blur_sigmas([layer], room, aspects, frames, 8.0, 0.5)["a"]
    assert wide == 4 * close and close < 1.0                 # a tight cluster averages less than a pixel
    assert canvas.blur_sigmas([layer], room, aspects, frames, 8.0, 0.0) == {}


def test_screen_settings_are_kept_in_range():
    lay = canvas.clean_layer({"id": "s", "item": "screen", "ease": 5, "mean": "yes"})
    assert lay["ease"] == 1.0 and lay["mean"] is False
    assert canvas.clean_layer({"id": "s"})["ease"] == 0.3
    assert canvas.clean_layer({"id": "s", "mean": True})["mean"] is True


def _eased_after(react, secs=0.3):
    import threading
    import time
    from PIL import Image
    from iridia.screencast import ScreenPlayer
    p = ScreenPlayer()
    p.ease, p.react = 0.3, react
    stop = threading.Event()
    p._target = Image.new("RGB", (4, 4), (0, 0, 0))
    t = threading.Thread(target=p._ease_loop, args=(p._gen, stop, (4, 4), None), daemon=True)
    t.start()
    time.sleep(0.1)
    p._target = Image.new("RGB", (4, 4), (255, 255, 255))            # a cut to white
    time.sleep(secs)
    stop.set()
    t.join(1)
    return p.latest()[0][0]


def test_reactive_lets_a_cut_through_faster_than_plain_easing():
    assert _eased_after(1.0) > _eased_after(0.0) + 40
    assert canvas.clean_layer({"id": "s", "react": 9})["react"] == 1.0


def test_screens_have_their_own_names_and_saved_approval():
    from iridia.screencast import token_file
    assert [canvas.screen_name(s) for s in canvas.SCREENS] == ["Screen", "Screen 2", "Screen 3"]
    assert canvas.get_item("screen3")["name"] == "Screen 3" and canvas.get_item("screen4") is None
    assert len({token_file(s) for s in canvas.SCREENS}) == 3


def test_a_preset_with_new_layer_ids_keeps_the_playing_clips(monkeypatch):
    class P:
        def __init__(self):
            self.stopped, self.speed = False, 1.0
        def start(self, *_a):
            pass
        def stop(self):
            self.stopped = True
        def running(self):
            return True
    monkeypatch.setattr(canvas, "Player", P)
    monkeypatch.setattr(canvas, "get_item", lambda i: {"id": i})
    monkeypatch.setattr(canvas, "item_path", lambda it: "/x/" + it["id"])
    monkeypatch.setattr(canvas.os.path, "isfile", lambda _p: True)
    c = canvas.Canvas()
    lay = lambda lid, item: dict(canvas.clean_layer({"id": lid, "item": item}))     # noqa: E731
    c.sync({"enabled": True, "layers": [lay("a1", "fire"), lay("a2", "rain")]})
    first = dict(c.players)
    c.sync({"enabled": True, "layers": [lay("b1", "fire"), lay("b2", "snow")]})
    assert c.players["b1"] is first["a1"] and not first["a1"].stopped      # same clip, new id: same player
    assert first["a2"].stopped and "b2" in c.players                        # gone: stopped; new: started


def test_leaving_a_preset_keeps_the_edits_made_on_it():
    cur = {"layout": "", "follow_brightness": True, "follow_strips": {}, "bright_strips": {}, "smooth": 0.5, "average": 0.35, "source": {}, "preset": "p1",
           "layers": [{"id": "a", "item": "fire", "w": 0.9}], "presets": [{"id": "p1", "layers": [{"id": "a", "w": 0.5}]},
                                                                           {"id": "p2", "layers": []}]}
    canvas.keep_in_preset(cur)
    assert cur["presets"][0]["layers"][0]["w"] == 0.9 and cur["presets"][1]["layers"] == []
    cur["preset"] = ""                                   # on no preset: nothing to keep it in
    cur["layers"][0]["w"] = 0.1
    canvas.keep_in_preset(cur)
    assert cur["presets"][0]["layers"][0]["w"] == 0.9


def test_applying_the_active_preset_again_reverts_instead():
    cur = {"layout": "", "follow_brightness": True, "follow_strips": {}, "bright_strips": {}, "smooth": 0.5, "average": 0.35, "source": {}, "preset": "p1",
           "layers": [{"id": "a", "item": "fire", "w": 0.9}], "presets": [{"id": "p1", "layers": [{"id": "a", "w": 0.5}]}]}
    canvas.keep_in_preset(cur, "p1")
    assert cur["presets"][0]["layers"][0]["w"] == 0.5


def test_a_palette_paints_the_brightness_of_a_frame():
    assert canvas.clean_palette(["#FF0000", "zz", "00ff00", 5] + ["000000"] * 9) == ["ff0000", "00ff00"] + ["000000"] * 3
    r, g, b = canvas.palette_lut(("0000ff", "ffff00"))
    assert (r[0], g[0], b[0]) == (0, 0, 255) and (r[255], g[255], b[255]) == (255, 255, 0)
    assert (r[128], b[128]) == (128, 127)                              # about halfway between the two
    r1, g1, b1 = canvas.palette_lut(("ff8000",))                       # one colour: a tint from black
    assert (r1[0], r1[255], g1[255]) == (0, 255, 128)
    grey = bytes([0, 0, 0, 255, 255, 255])                             # a black pixel and a white one
    assert canvas.recolor(grey, (2, 1), ("0000ff", "ffff00")) == bytes([0, 0, 255, 255, 255, 0])


def test_a_layer_takes_its_own_palette_or_the_wallpapers():
    lay = canvas.clean_layer({"id": "a", "item": "x", "palette": ["ff0000", "0000ff"]})
    assert lay["palette"] == ["ff0000", "0000ff"] and lay["palette_wall"] is False
    assert canvas.palette_of(lay, ["00ff00"]) == ("ff0000", "0000ff")
    lay["palette_wall"] = True
    assert canvas.palette_of(lay, ["ffffff", "000000", "808080"]) == ("000000", "808080", "ffffff")   # dark to light
    assert canvas.palette_of(canvas.clean_layer({"id": "b", "item": "x"}), ["ffffff"]) == ()


def test_frames_come_painted_when_the_layer_has_a_palette():
    class P:
        size = (2, 1)
        def snapshot(self, smooth=False):
            return (bytes([0, 0, 0, 255, 255, 255]), 0), (2, 1)
    c = canvas.Canvas()
    c.players = {"a": P(), "b": P()}
    c._layers = {"a": {"palette": ["0000ff", "ffff00"]}, "b": {}}
    out = c.frames()
    assert out["a"][0] == bytes([0, 0, 255, 255, 255, 0]) and out["b"][0] == bytes([0, 0, 0, 255, 255, 255])


def test_a_players_frame_and_size_come_from_the_same_moment():
    p = canvas.Player()
    p._frames, p.size = [b"\x00" * 6], (2, 1)
    got, size = p.snapshot()
    assert got[0] == b"\x00" * 6 and size == (2, 1)
    p.stop()
    assert p.snapshot() == (None, None)


def test_a_loader_that_fails_oddly_still_ends_loading(monkeypatch):
    def boom(path):
        raise MemoryError("no room")
    monkeypatch.setattr(canvas, "decode", boom)
    p = canvas.Player()
    p.start("x.gif", blend=False)
    for _ in range(100):
        if not p.loading:
            break
        time.sleep(0.02)
    assert not p.loading and "no room" in p.error


def test_a_damaged_library_index_is_kept_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas, "LIB_DIR", str(tmp_path))
    (tmp_path / "library.json").write_text("{not json")
    assert canvas.library() == []
    assert (tmp_path / "library.json.damaged").read_text() == "{not json"
