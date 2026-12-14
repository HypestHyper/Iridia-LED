"""Canvas: a video (or animated GIF) played over the Layout, each LED showing the pixel it sits on.

Small parts, none of which touch the daemon:

- the library: clips imported once, as small GIFs (or copies), kept under ~/.local/share/iridia/canvas.
- Player: a clip decoded into memory and played from there, looping without a seam.
- placement(), uv(), sample(): where the clip lies on the room, and the colour under each LED.
- adjust(): hue, saturation and brightness of what the LEDs get.

The daemon turns this into one animation job per strip (see Daemon._canvas_job).
"""

import colorsys
import functools
import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
import uuid

logger = logging.getLogger("iridia.canvas")

RGB = tuple[int, int, int]
FITS = ("cover", "contain", "stretch")
FRAME_W = 160                    # decoded width: an LED sits on a pixel, a strip is a few dozen of them
FPS = 20                         # frames a second in the library and in memory
MAX_PIXELS = FRAME_W * FRAME_W * 9 // 16      # a frame's area at most: that of a 16:9 one
MAX_SECONDS = 60                 # longer clips are cut here: 60 s is about 50 MB in memory
BLEND_SEC = 0.5                  # how long the loop's end fades into its start
LIB_DIR = os.path.expanduser("~/.local/share/iridia/canvas")
LAYOUT_DIR = os.path.expanduser("~/.config/iridia/canvas-layouts")     # the canvas's own copies of the layout


def available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def probe(path: str) -> tuple[int, int] | None:
    """The video's (width, height), or None when ffprobe can't read it."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=10).stdout.strip().split("\n")[0]
        w, h = (int(x) for x in out.split(",")[:2])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return (w, h) if w > 0 and h > 0 else None


def frame_size(video: tuple[int, int]) -> tuple[int, int]:
    """The size frames are decoded at: FRAME_W wide (less for a tiny video), the video's own shape."""
    w = min(FRAME_W, video[0])
    h = max(1, round(w * video[1] / video[0]))
    if w * h > MAX_PIXELS:                           # a tall clip gets narrower, so it costs no more memory than a wide one
        k = math.sqrt(MAX_PIXELS / (w * h))
        w, h = max(1, round(w * k)), max(1, round(h * k))
    return w, h


class Player:
    """A clip, decoded once into memory (small frames) and played from there on a clock of its own: no
    decoder runs while it plays, and the loop has no seam where a stream would restart. start() returns
    at once; the clip is ready (running()) a moment later, and on_ready() is called then."""

    def __init__(self):
        self._lock = threading.Lock()
        self._frames: list[bytes] = []
        self._at = time.monotonic()       # when _pos was last moved on
        self._pos = 0.0                   # frames played so far (kept, so a speed change doesn't jump the clip)
        self._gen = 0                    # which start() a finished decode belongs to
        self.size: tuple[int, int] | None = None
        self.path = ""
        self.error = ""
        self.loading = False
        self.speed = 1.0

    def start(self, path: str, blend: bool = True, on_ready=None):
        self.stop()
        path = os.path.expanduser(path)
        with self._lock:
            self.path, self.error, self.loading = path, "", True
            self._gen += 1
            gen = self._gen
        threading.Thread(target=self._load, args=(gen, path, blend, on_ready), daemon=True,
                         name="iridia-canvas-load").start()

    def _load(self, gen, path, blend, on_ready):
        try:
            frames, size = decode(path)
            if blend:
                frames = loop_blend(frames, int(FPS * BLEND_SEC))
        except Exception as e:                   # ValueError says why; anything else must not leave it "loading"
            with self._lock:
                if gen == self._gen:
                    self.error, self.loading = str(e) or e.__class__.__name__, False
            logger.warning(f"Canvas: {e}")
            return
        with self._lock:
            if gen != self._gen:
                return
            self._frames, self.size, self._at, self._pos, self.loading = frames, size, time.monotonic(), 0.0, False
        logger.info(f"Canvas loaded {os.path.basename(path)}: {len(frames)} frames at {size[0]}x{size[1]}")
        if on_ready:
            on_ready()

    def stop(self):
        with self._lock:
            self._gen += 1
            self._frames, self.size, self.loading = [], None, False

    def running(self) -> bool:
        return bool(self._frames)

    def latest(self, smooth: bool = False):
        """(the frame to show now, its number), or None while nothing is loaded. With smooth, also the
        next frame and how far between the two we are: (frame, number, next, 0..1)."""
        return self.snapshot(smooth)[0]

    def snapshot(self, smooth: bool = False):
        """latest() and the size of the frames it came from, read together: a clip that restarts at another
        size can't hand out one clip's frame with the other's size."""
        with self._lock:
            n = len(self._frames)
            if not n:
                return None, self.size
            now = time.monotonic()
            self._pos += (now - self._at) * FPS * max(self.speed, 0.05)
            self._at, pos = now, self._pos
            i = int(pos) % n
            if smooth:
                return (self._frames[i], i, self._frames[(i + 1) % n], pos - int(pos)), self.size
            return (self._frames[i], i), self.size


def decode(path: str) -> tuple[list[bytes], tuple[int, int]]:
    """All of a clip's frames (the first MAX_SECONDS), FPS a second, FRAME_W wide. ValueError says why not."""
    if not available():
        raise ValueError("ffmpeg isn't installed")
    if not os.path.isfile(path):
        raise ValueError("that file isn't there")
    video = probe(path)
    if video is None:
        raise ValueError("that isn't a video ffmpeg can read")
    w, h = frame_size(video)
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-t", str(MAX_SECONDS), "-i", path,
                              "-an", "-vf", f"fps={FPS},scale={w}:{h}:flags=area", "-pix_fmt", "rgb24",
                              "-f", "rawvideo", "-"], capture_output=True, timeout=300).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError(f"ffmpeg failed: {e}") from e
    size = w * h * 3
    frames = [out[i:i + size] for i in range(0, len(out) - size + 1, size)]
    if not frames:
        raise ValueError("there are no frames in that file")
    return frames, (w, h)


def loop_blend(frames: list[bytes], k: int) -> list[bytes]:
    """The loop's end faded into its start, so it doesn't jump: the last k frames cross-fade with the
    first k, and the clip starts after them. Too short a clip is left as it is."""
    n = len(frames)
    if k < 1 or n < 4 * k:
        return frames
    out = frames[k:n - k]
    for i in range(k):
        w = (i + 1) / (k + 1)
        a, b = frames[n - k + i], frames[i]
        out.append(bytes(int(x + (y - x) * w) for x, y in zip(a, b)))
    return out


def adjust(colors, hue: float = 0.0, sat: float = 1.0, val: float = 1.0) -> list[RGB]:
    """The tune-up of a clip's colours: hue turned by `hue` degrees, saturation and brightness scaled."""
    if not hue and sat == 1.0 and val == 1.0:
        return list(colors)
    out = []
    for r, g, b in colors:
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        r2, g2, b2 = colorsys.hsv_to_rgb((h + hue / 360) % 1.0, min(1.0, s * sat), min(1.0, v * val))
        out.append((int(r2 * 255 + 0.5), int(g2 * 255 + 0.5), int(b2 * 255 + 0.5)))
    return out


# ------------------------------------------------------------ the library of imported clips

def _lib_file() -> str:
    return os.path.join(LIB_DIR, "library.json")


_LIB_LOCK = threading.Lock()         # the index is read, changed and written back from several threads


def library() -> list[dict]:
    try:
        with open(_lib_file(), encoding="utf-8") as f:
            items = json.load(f).get("items", [])
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError) as e:      # damaged: keep it aside, so the next save doesn't erase it
        logger.warning(f"Canvas library index unreadable ({e}); kept as library.json.damaged")
        try:
            os.replace(_lib_file(), _lib_file() + ".damaged")
        except OSError:
            pass
        return []
    return [i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str) and i.get("file")]


def _save_library(items: list[dict]):
    os.makedirs(LIB_DIR, exist_ok=True)
    tmp = _lib_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"items": items}, f, indent=1)
    os.replace(tmp, _lib_file())


def rename_item(item_id: str, name: str) -> bool:
    """Give a library clip another name (the one its tuning and layer list show by default)."""
    name = clean_name(name)
    with _LIB_LOCK:
        items = library()
        item = next((i for i in items if i["id"] == item_id), None)
        if item is None or not name:
            return False
        item["name"] = name
        _save_library(items)
    return True


def item_path(item: dict) -> str:
    return os.path.join(LIB_DIR, item["file"])


SCREENS = ("screen", "screen2", "screen3")      # live screens, patterns that aren't files (see iridia/screencast.py); 3 at most
SCREEN = SCREENS[0]


def is_screen(item_id: str) -> bool:
    return item_id in SCREENS


def screen_name(item_id: str) -> str:
    return "Screen" if item_id == SCREEN else f"Screen {SCREENS.index(item_id) + 1}"


def get_item(item_id: str) -> dict | None:
    if is_screen(item_id):
        return {"id": item_id, "name": screen_name(item_id), "file": ""}
    return next((i for i in library() if i["id"] == item_id), None)


def import_clip(src: str, name: str = "", palette=None) -> dict:
    """Add a video or GIF to the library, converted to a small GIF (the first MAX_SECONDS, FRAME_W wide at most).
    Returns the item; ValueError says why not."""
    src = os.path.expanduser(src)
    if not available():
        raise ValueError("ffmpeg isn't installed")
    if not os.path.isfile(src):
        raise ValueError("that file isn't there")
    video = probe(src)
    if video is None:
        raise ValueError("that isn't a video ffmpeg can read")
    os.makedirs(LIB_DIR, exist_ok=True)
    cid = uuid.uuid4().hex[:8]
    w, h = frame_size(video)
    item = {"id": cid, "name": name or os.path.splitext(os.path.basename(src))[0], "added": int(time.time()),
            "width": w, "height": h, "file": f"{cid}.gif"}
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-t", str(MAX_SECONDS), "-i", src, "-an", "-vf",
             f"fps={FPS},scale={w}:{h}:flags=area,split[a][b];[a]palettegen=stats_mode=diff[p];"
             "[b][p]paletteuse=dither=none", "-loop", "0", item_path(item)], capture_output=True, timeout=600)
        if r.returncode != 0:
            raise ValueError("couldn't convert it: " + r.stderr.decode(errors="replace").strip()[-200:])
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", item_path(item), "-frames:v", "1",
                        "-vf", f"scale={w}:{h}", os.path.join(LIB_DIR, f"{cid}.png")], capture_output=True, timeout=60)
        pal = clean_palette(palette)
        if pal:                                      # a clip made to be painted: it comes with colours, and so does its picture
            item["palette"] = pal
            png = os.path.join(LIB_DIR, f"{cid}.png")
            try:
                from PIL import Image
                im = Image.open(png).convert("RGB")
                Image.frombytes("RGB", im.size, recolor(im.tobytes(), im.size, tuple(pal))).save(png)
            except OSError:
                pass
        item["bytes"] = os.path.getsize(item_path(item))
        with _LIB_LOCK:
            _save_library(library() + [item])
    except BaseException:                            # no half-added clip left behind
        for f in (item["file"], f"{cid}.png"):
            try:
                os.remove(os.path.join(LIB_DIR, f))
            except OSError:
                pass
        raise
    return item


def remove_item(item_id: str) -> bool:
    with _LIB_LOCK:
        items = library()
        gone = next((i for i in items if i["id"] == item_id), None)
        if gone is None:
            return False
        _save_library([i for i in items if i["id"] != item_id])
    for f in (gone["file"], gone.get("original"), f"{item_id}.png"):
        if f:
            try:
                os.remove(os.path.join(LIB_DIR, f))
            except OSError:
                pass
    return True


def _num(v, lo, hi, default):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return default
    return min(hi, max(lo, float(v)))


def clean_layer(raw) -> dict | None:
    """One clip placed on the room. x and y are where its centre is, as a part of the room's width and
    height (0.5, 0.5 is the middle); w is its width as a part of the room's width."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    strips = raw.get("strips")
    crop = raw.get("crop") if isinstance(raw.get("crop"), (list, tuple)) and len(raw["crop"]) == 4 else [0, 0, 0, 0]
    l, t, r, b = (_num(v, 0.0, 0.9, 0.0) for v in crop)
    if l + r > 0.95:                                     # something of the clip always stays
        l, r = l * 0.95 / (l + r), r * 0.95 / (l + r)
    if t + b > 0.95:
        t, b = t * 0.95 / (t + b), b * 0.95 / (t + b)
    return {"id": raw["id"][:32], "item": str(raw.get("item") or "")[:64], "name": clean_name(raw.get("name")),
            "crop": [round(l, 4), round(t, 4), round(r, 4), round(b, 4)],
            "x": _num(raw.get("x"), -2.0, 3.0, 0.5), "y": _num(raw.get("y"), -2.0, 3.0, 0.5),
            "w": _num(raw.get("w"), 0.05, 8.0, 1.0), "rot": _num(raw.get("rot"), -180.0, 180.0, 0.0), "speed": _num(raw.get("speed"), 0.1, 4.0, 1.0),
            "hue": _num(raw.get("hue"), -180.0, 180.0, 0.0), "sat": _num(raw.get("sat"), 0.0, 2.0, 1.0),
            "bright": _num(raw.get("bright"), 0.0, 2.0, 1.0), "blend": raw.get("blend") is not False,
            "locked": raw.get("locked") is True, "hidden": raw.get("hidden") is True,
            "palette": clean_palette(raw.get("palette")), "palette_wall": raw.get("palette_wall") is True,
            "ease": _num(raw.get("ease"), 0.0, 1.0, 0.3), "react": _num(raw.get("react"), 0.0, 1.0, 0.5), "mean": raw.get("mean") is True,     # the screen's own settings
            "strips": [str(k) for k in strips if isinstance(k, str)][:500] if isinstance(strips, list) else None}


def clean_palette(raw) -> list[str]:
    """Up to five colours (hex, no #) that a pattern's brightness is mapped onto, dark to light."""
    out = []
    for h in raw if isinstance(raw, list) else []:
        h = str(h).lstrip("#").lower()
        if len(h) == 6 and all(c in "0123456789abcdef" for c in h):
            out.append(h)
    return out[:5]


def _luma(h: str) -> float:
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


@functools.lru_cache(maxsize=64)
def palette_lut(stops: tuple) -> tuple:
    """Three 256-entry tables (red, green, blue): brightness 0 is the first colour, 255 the last, even steps between.
    One colour makes a tint from black."""
    cols = [tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) for h in stops]
    if len(cols) == 1:
        cols = [(0, 0, 0), cols[0]]
    luts = ([], [], [])
    for v in range(256):
        pos = v / 255 * (len(cols) - 1)
        i = min(int(pos), len(cols) - 2)
        t = pos - i
        for k in range(3):
            luts[k].append(round(cols[i][k] + (cols[i + 1][k] - cols[i][k]) * t))
    return tuple(tuple(x) for x in luts)


def recolor(frame: bytes, size, stops: tuple) -> bytes:
    """A frame's brightness, painted with the palette."""
    from PIL import Image
    grey = Image.frombytes("RGB", tuple(size), frame).convert("L")
    r, g, b = palette_lut(stops)
    return Image.merge("RGB", (grey.point(r), grey.point(g), grey.point(b))).tobytes()


def palette_of(layer: dict, wall) -> tuple:
    """The colours a layer is painted with: its own, or the wallpaper's (dark to light), or none."""
    if layer.get("palette_wall"):
        cols = sorted(clean_palette(list(wall or [])), key=_luma)
        return tuple(cols[:5])
    return tuple(layer.get("palette") or ())


def clean_name(v, default: str = "") -> str:
    return " ".join(str(v).split())[:60] if isinstance(v, str) else default


def _layers(raw) -> list[dict]:
    layers, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        layer = clean_layer(item)
        if layer and layer["id"] not in seen:
            seen.add(layer["id"])
            layers.append(layer)
    return layers[:12]


def clean_preset(raw) -> dict | None:
    """A saved setup: which layout, which clips where and how tuned, and the brightness choice."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    return {"id": raw["id"][:32], "name": clean_name(raw.get("name")) or "Preset", "layout": str(raw.get("layout") or "")[:32],
            "layers": _layers(raw.get("layers")), "follow_brightness": raw.get("follow_brightness") is not False,
            "follow_strips": clean_follow(raw.get("follow_strips")),
            "bright_strips": clean_bright(raw.get("bright_strips")), "source": clean_source(raw.get("source")),
            "smooth": _num(raw.get("smooth"), 0.0, 1.0, 0.5), "average": _num(raw.get("average"), 0.0, 1.0, 0.35)}


def clean_follow(raw) -> dict:
    """Strips that differ from the canvas's follow-the-monitor choice: {zone key: follows or not}."""
    return ({k[:200]: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, bool)}
            if isinstance(raw, dict) else {})


def clean_bright(raw) -> dict:
    """The brightness each strip has while the canvas plays, when it doesn't follow the monitor: {zone key: 0-100}."""
    return ({k[:200]: int(min(100, max(0, v))) for k, v in raw.items()
             if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)}
            if isinstance(raw, dict) else {})


def clean_source(raw) -> dict:
    """Which of a zone's drawn strips (a clone or the original) gives its colours: {zone key: strip id}."""
    return ({k[:200]: v[:32] for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw, dict) else {})


def clean_config(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    layouts, presets = [], []
    for x in raw.get("layouts") if isinstance(raw.get("layouts"), list) else []:
        if isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"] and x["id"] not in {y["id"] for y in layouts}:
            layouts.append({"id": x["id"][:32], "name": clean_name(x.get("name")) or "Layout"})
    for x in raw.get("presets") if isinstance(raw.get("presets"), list) else []:
        p = clean_preset(x)
        if p and p["id"] not in {y["id"] for y in presets}:
            presets.append(p)
    layout = raw.get("layout") if isinstance(raw.get("layout"), str) else ""
    return {"smooth": _num(raw.get("smooth"), 0.0, 1.0, 0.5), "average": _num(raw.get("average"), 0.0, 1.0, 0.35),
            "source": clean_source(raw.get("source")), "follow_strips": clean_follow(raw.get("follow_strips")),
            "bright_strips": clean_bright(raw.get("bright_strips")),
            "enabled": raw.get("enabled") is True, "follow_brightness": raw.get("follow_brightness") is not False,
            "locked": raw.get("locked") is True, "layers": _layers(raw.get("layers")),
            "layout": layout if layout in {x["id"] for x in layouts} else "", "layouts": layouts[:20],
            "screens": _screens(raw.get("screens")),
            "presets": presets[:30], "preset": raw.get("preset") if raw.get("preset") in {p["id"] for p in presets} else ""}


def _screens(raw) -> dict:
    out = {}
    for item, v in (raw.items() if isinstance(raw, dict) else []):
        lay = clean_layer(dict(v, id="x", item=item)) if item in SCREENS and isinstance(v, dict) else None
        if lay:
            out[item] = {k: x for k, x in lay.items() if k not in ("id", "hidden")}
    return out


def remember_screens(cur: dict):
    """Keep where each screen layer lies and how it's set, so a screen that comes back after its layer went (another
    preset, a scene, removing it) lies where it did."""
    for x in cur["layers"]:
        if is_screen(x["item"]):
            cur["screens"][x["item"]] = {k: v for k, v in x.items() if k not in ("id", "hidden")}


def snapshot(cfg: dict) -> dict:
    """What a preset keeps of the canvas."""
    return {"layout": cfg["layout"], "layers": [dict(x) for x in cfg["layers"]],
            "follow_brightness": cfg["follow_brightness"], "follow_strips": dict(cfg["follow_strips"]),
            "bright_strips": dict(cfg["bright_strips"]), "source": dict(cfg["source"]),
            "smooth": cfg["smooth"], "average": cfg["average"]}


def apply_preset(cur: dict, pre: dict):
    """Put a preset on the canvas (cur, changed in place): its layout, patterns, which clone gives the colours and
    the brightness choice, and turn the canvas on."""
    remember_screens(cur)
    have = {x["id"] for x in cur["layouts"]}
    cur.update(layout=pre["layout"] if pre["layout"] in have else "", layers=[dict(x) for x in pre["layers"]],
               follow_brightness=pre["follow_brightness"], follow_strips=dict(pre["follow_strips"]),
               bright_strips=dict(pre["bright_strips"]), smooth=pre["smooth"], average=pre["average"], source=dict(pre["source"]), enabled=True, preset=pre["id"])


def keep_in_preset(cur: dict, going_to: str = ""):
    """Before leaving the active preset for another (switching, a scene starting or ending), save the canvas as it
    is into it: edits made since it was chosen belong to it. Applying the active preset again reverts instead."""
    pre = next((p for p in cur["presets"] if p["id"] == cur["preset"]), None)
    if pre is not None and pre["id"] != going_to:
        pre.update(snapshot(cur))


def layout_file(layout_id: str, live: str) -> str:
    """The layout file in use: the Layout page's own (live), or one of the canvas's copies."""
    return os.path.join(LAYOUT_DIR, f"{layout_id}.json") if layout_id else live


def layer_rect(layer: dict, room: tuple[float, float, float, float], aspect: float) -> tuple[float, float, float, float]:
    """Where the layer lies: (left, top, width, height) in layout units, for a room of (x0, y0, x1, y1)."""
    x0, y0, x1, y1 = room
    bw, bh = max(x1 - x0, 1.0), max(y1 - y0, 1.0)
    w = layer["w"] * bw
    h = w / aspect
    return x0 + layer["x"] * bw - w / 2, y0 + layer["y"] * bh - h / 2, w, h


def fit_layer(room: tuple[float, float, float, float], aspect: float, cover: bool,
              crop=(0.0, 0.0, 0.0, 0.0)) -> dict:
    """x, y and w that make what is left of a clip after cropping fill the room (cover) or lie whole inside it."""
    x0, y0, x1, y1 = room
    bw, bh = max(x1 - x0, 1.0), max(y1 - y0, 1.0)
    l, t, r, b = crop
    kw, kh = 1.0 - l - r, 1.0 - t - b                      # the part kept, as a part of the clip's width and height
    w = bh * aspect * kw / kh / bw                         # the kept part's width as a part of the room's
    w = max(1.0, w) if cover else min(1.0, w)
    full = w / kw                                          # the whole clip's width then
    return {"x": round(0.5 - (l - r) / 2 * full, 4), "y": round(0.5 - (t - b) / 2 * full * bw / aspect / bh, 4),
            "rot": 0.0, "w": round(full, 3)}


def local(x: float, y: float, rect: tuple[float, float, float, float], rot: float = 0.0) -> tuple[float, float]:
    """A point of the room as a place in a clip (0 to 1 across and down) when the clip is turned by rot degrees."""
    left, top, w, h = rect
    dx, dy = x - (left + w / 2), y - (top + h / 2)
    if rot:
        c, s = math.cos(math.radians(rot)), math.sin(math.radians(rot))
        dx, dy = dx * c + dy * s, dy * c - dx * s
    return dx / w + 0.5, dy / h + 0.5


def uv(points, rect: tuple[float, float, float, float]) -> list[tuple[float, float]]:
    """Each point as a place in the video, 0 to 1 across and down (outside 0..1 when off the video)."""
    left, top, w, h = rect
    return [((x - left) / w, (y - top) / h) for x, y in points]


BLUR_SPACINGS = 3.0              # averaging at 100%: a blur this many LED spacings wide


def blur(frame: bytes, size: tuple[int, int], sigma: float) -> bytes:
    """The frame with each pixel averaged with its neighbours over about sigma pixels."""
    if sigma < 0.3:
        return frame
    from PIL import Image, ImageFilter
    return Image.frombytes("RGB", size, frame).filter(ImageFilter.GaussianBlur(sigma)).tobytes()


def blur_sigmas(layers: list[dict], room, aspects: dict, frames: dict, spacing: float, average: float) -> dict:
    """layer id -> how many pixels of its frame a LED averages: `average` of BLUR_SPACINGS LED spacings of the
    room, so a tight cluster of LEDs averages a tiny patch and a spread-out strip a wide one."""
    out = {}
    for layer in layers:
        got = frames.get(layer["id"])
        if got is None or layer["id"] not in aspects or average <= 0.0:
            continue
        width = layer_rect(layer, room, aspects[layer["id"]])[2]
        out[layer["id"]] = average * BLUR_SPACINGS * spacing * got[1][0] / max(width, 1e-6)
    return out


_BLURRED: dict = {}              # (layer id, 0 now / 1 next) -> (frame, sigma, blurred): kept while the frame is asked for again


def _soft(lid, which, frame, size, sigma):
    hit = _BLURRED.get((lid, which))
    if hit is not None and hit[0] is frame and abs(hit[1] - sigma) < 0.05:
        return hit[2]
    out = blur(frame, size, sigma)
    _BLURRED[(lid, which)] = (frame, sigma, out)
    return out


def sample(frame: bytes, size: tuple[int, int], places) -> list[RGB]:
    """The colour at each place in the frame, blended between the nearest pixels (black off the video)."""
    w, h = size
    out = []
    for u, v in places:
        if 0.0 <= u <= 1.0 and 0.0 <= v <= 1.0:               # the room's own edge is still on the video
            # blend the four pixels around the point, so a pattern moved a hair moves the colour a hair
            fx = min(max(u * w - 0.5, 0.0), w - 1.0)
            fy = min(max(v * h - 0.5, 0.0), h - 1.0)
            x0, y0 = int(fx), int(fy)
            x1, y1 = min(x0 + 1, w - 1), min(y0 + 1, h - 1)
            tx, ty = fx - x0, fy - y0
            a, b = (y0 * w + x0) * 3, (y0 * w + x1) * 3
            c, d = (y1 * w + x0) * 3, (y1 * w + x1) * 3
            out.append(tuple(round((frame[a + k] * (1 - tx) + frame[b + k] * tx) * (1 - ty)
                                   + (frame[c + k] * (1 - tx) + frame[d + k] * tx) * ty) for k in range(3)))
        else:
            out.append((0, 0, 0))
    return out


def plan(points, room, layers: list[dict], aspects: dict[str, float], key: str) -> dict[int, tuple[list[int], list]]:
    """For a strip's LED points: layer index -> (the LEDs it lights, their places in its clip). Each LED
    belongs to the top layer that covers it (the last in the list) and is allowed on this strip."""
    out: dict[int, tuple[list[int], list]] = {}
    rects = {}
    for li, layer in enumerate(layers):
        if layer["hidden"] or layer["id"] not in aspects:
            continue
        if layer["strips"] is not None and key not in layer["strips"]:
            continue
        rects[li] = layer_rect(layer, room, aspects[layer["id"]])
    for i, (x, y) in enumerate(points):
        for li in sorted(rects, reverse=True):
            left, top, w, h = rects[li]
            u, v = local(x, y, rects[li], layers[li]["rot"])
            cl, ct, cr, cb = layers[li]["crop"]
            if cl <= u <= 1.0 - cr and ct <= v <= 1.0 - cb:
                leds, places = out.setdefault(li, ([], []))
                leds.append(i)
                places.append((u, v))
                break
    return out


def render(n: int, assignment: dict, layers: list[dict], frames: dict, fill=None, sigmas=None) -> list:
    """The strip's colours now: each layer's LEDs sampled from its frame (averaged over sigmas[layer id] pixels)
    and tuned; the LEDs no layer reaches take `fill` (a colour for each), or black."""
    out: list = list(fill) if fill else [(0, 0, 0)] * n
    for li, (leds, places) in assignment.items():
        got = frames.get(layers[li]["id"])
        if got is None:
            continue
        layer = layers[li]
        sg = (sigmas or {}).get(layer["id"], 0.0)
        cols = sample(_soft(layer["id"], 0, got[0], got[1], sg) if sg else got[0], got[1], places)
        if len(got) > 2 and got[3] > 0.0:                      # between two frames: a blend of both
            t = got[3]
            nxt = _soft(layer["id"], 1, got[2], got[1], sg) if sg else got[2]
            cols = [(round(a[0] + (b[0] - a[0]) * t), round(a[1] + (b[1] - a[1]) * t), round(a[2] + (b[2] - a[2]) * t))
                    for a, b in zip(cols, sample(nxt, got[1], places))]
        cols = adjust(cols, layer["hue"], layer["sat"], layer["bright"])
        for i, c in zip(leds, cols):
            out[i] = c
    return out


class Canvas:
    """The clips playing now: one Player per layer, kept in step with the settings."""

    def __init__(self, on_ready=None):
        self.players: dict[str, Player] = {}
        self._started: dict[str, tuple] = {}
        self._layers: dict[str, dict] = {}                  # the layers as last synced: their palettes
        self.on_ready = on_ready

    def sync(self, cfg: dict) -> bool:
        """Start and stop players to match the settings; True while any layer has frames."""
        want = {}
        self._layers = {x["id"]: x for x in cfg["layers"]}
        if cfg["enabled"]:
            for layer in cfg["layers"]:
                item = get_item(layer["item"]) if layer["item"] and not layer["hidden"] else None
                if item and is_screen(item["id"]):
                    want[layer["id"]] = (item["id"], False, layer["speed"])
                elif item and os.path.isfile(item_path(item)):
                    want[layer["id"]] = (item_path(item), layer["blend"], layer["speed"])
        players, started = dict(self.players), dict(self._started)      # swapped in whole at the end: frames() reads these live
        spare: dict[tuple, Player] = {}                  # players whose layer went: another layer with the same clip takes over
        for lid in [k for k in players if k not in want]:
            p, key = players.pop(lid), started.pop(lid, None)
            if key in spare or key is None:
                p.stop()
            else:
                spare[key] = p
        for lid, (path, blend, speed) in want.items():
            p = players.get(lid)
            if p is None and (path, blend) in spare:     # a preset's layers have their own ids: keep the stream running
                p = players[lid] = spare.pop((path, blend))
                started[lid] = (path, blend)
            if p is None:
                from iridia.screencast import ScreenPlayer       # only loaded when the screen is used
                p = players[lid] = ScreenPlayer(path) if is_screen(path) else Player()
            if started.get(lid) != (path, blend):
                started[lid] = (path, blend)
                p.start(path, blend, self.on_ready)
            p.speed = speed
            layer = next(x for x in cfg["layers"] if x["id"] == lid)
            if hasattr(p, "ease"):                       # the live screen: how it's eased and averaged
                p.ease, p.react, p.mean = layer["ease"], layer["react"], layer["mean"]
        for p in spare.values():
            p.stop()
        self.players, self._started = players, started
        return any(p.running() for p in players.values())

    def frames(self, smooth: bool = False, wall=()) -> dict:
        """layer id -> (frame bytes, size) for the layers that are playing; with smooth, (frame, size, next
        frame, how far towards it). Layers with a palette come painted with it (wall: the wallpaper's colours)."""
        out = {}
        for lid, p in list(self.players.items()):      # sync()/stop() change these on another thread
            got, size = p.snapshot(smooth)
            if got is not None and size:
                pal = palette_of(self._layers.get(lid) or {}, wall)
                cur = recolor(got[0], size, pal) if pal else got[0]
                nxt = ((recolor(got[2], size, pal) if pal else got[2], got[3]) if smooth else ())
                out[lid] = (cur, size) + nxt
        return out

    def aspects(self) -> dict[str, float]:
        out = {}
        for lid, p in list(self.players.items()):
            size = p.size
            if size and p.running():
                out[lid] = size[0] / size[1]
        return out

    def status(self) -> dict:
        out = {}
        for lid, p in list(self.players.items()):
            size = p.size
            out[lid] = {"running": p.running(), "loading": p.loading, "error": p.error,
                        "size": list(size) if size else None}
        return out

    def stop(self):
        for p in list(self.players.values()):
            p.stop()
        self.players, self._started = {}, {}
