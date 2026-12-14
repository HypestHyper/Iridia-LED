"""Setups: named snapshots of everything Iridia knows, which double as backups.

A setup is one JSON file in ~/.config/iridia/setups/ holding copies of:
config.json (devices, zones, patterns, brightness, night mode, sleep, ...),
layout.json, wallpaper_colors.json (your picks per wallpaper), custom_colors.json,
palette.json, gui.json (window font and motion), every calibration profile and the canvas's layout copies
and the canvas library's pattern files (a restore only adds the ones that are missing).

Loading a setup first saves the current state as an automatic backup
(setups/.backups/, the newest few are kept), so a wrong load can be undone.

A setup saved by this version is marked "complete": loading it puts the folder back exactly as it
was, so files and calibration profiles that didn't exist then are removed. Older setup files only
write what they hold.
"""

import base64
import json
import os
import re
import tempfile
import time

from iridia.calibration import valid_name
from iridia.canvas import LIB_DIR
import builtins

CONFIG_DIR = os.path.expanduser("~/.config/iridia")
FILES = ("config.json", "layout.json", "wallpaper_colors.json", "custom_colors.json", "palette.json", "gui.json")
KEEP_BACKUPS = 5
_LIB_FILE = re.compile(r"^[0-9a-f]{8}\.[a-z0-9]{2,5}$")        # a pattern's file or thumbnail in the library
_LAYOUT_ID = re.compile(r"^[0-9a-f]{8}$")           # the canvas's layout copies: <id>.json
_LAYOUT_FILE = re.compile(r"^[0-9a-f]{8}\.json$")


def _atomic_write(path: str, data):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _remove(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Setups:
    def __init__(self, config_dir: str = CONFIG_DIR, version: str = "", lib_dir: str | None = None):
        self.config_dir = config_dir
        # the canvas's pattern files: only for the real config folder, unless a test points elsewhere
        self.lib_dir = lib_dir if lib_dir is not None else (
            LIB_DIR if os.path.abspath(config_dir) == os.path.abspath(CONFIG_DIR) else None)
        self.folder = os.path.join(config_dir, "setups")
        self.backups = os.path.join(self.folder, ".backups")
        self.version = version

    # ------------------------------------------------------------ capture
    def capture(self, name: str) -> dict:
        files = {}
        for fn in FILES:
            data = _read_json(os.path.join(self.config_dir, fn))
            if data is not None:
                files[fn] = data
        cal = {}
        cal_dir = os.path.join(self.config_dir, "calibration")
        try:
            for fn in sorted(os.listdir(cal_dir)):
                if fn.endswith(".json"):
                    data = _read_json(os.path.join(cal_dir, fn))
                    if data is not None:
                        cal[fn[:-5]] = data
        except OSError:
            pass
        lay_dir = os.path.join(self.config_dir, "canvas-layouts")        # the canvas's own copies of the layout
        lays = {}
        try:
            for fn in sorted(os.listdir(lay_dir)):
                data = _read_json(os.path.join(lay_dir, fn)) if _LAYOUT_FILE.match(fn) else None
                if data is not None:
                    lays[fn[:-5]] = data
        except OSError:
            pass
        return {"iridia_setup": 1, "name": name, "saved": time.strftime("%Y-%m-%d %H:%M"),
                "app_version": self.version, "complete": True, "files": files, "calibration": cal,
                "canvas_layouts": lays, "canvas_library": self._capture_library()}

    def _capture_library(self) -> dict:
        """The canvas library: its index and the pattern files (base64), so a restore brings the patterns back."""
        out: dict = {}
        index = _read_json(os.path.join(self.lib_dir, "library.json")) if self.lib_dir else None
        if not isinstance(index, dict):
            return out
        files = {}
        for item in index.get("items") or []:
            if not isinstance(item, dict):
                continue
            for fn in (item.get("file"), f"{item.get('id')}.png"):
                path = os.path.join(self.lib_dir, str(fn))
                if _LIB_FILE.match(str(fn)) and os.path.isfile(path):
                    try:
                        with open(path, "rb") as f:
                            files[fn] = base64.b64encode(f.read()).decode()
                    except OSError:
                        pass
        return {"index": index, "files": files}

    def _restore_library(self, lib):
        """Put back the patterns that are missing; the ones in the library now stay as they are."""
        if not self.lib_dir or not isinstance(lib, dict) or not isinstance(lib.get("index"), dict):
            return
        os.makedirs(self.lib_dir, exist_ok=True)
        files = lib.get("files") if isinstance(lib.get("files"), dict) else {}
        now = _read_json(os.path.join(self.lib_dir, "library.json"))
        now = now if isinstance(now, dict) else {"items": []}
        have = {i.get("id") for i in now.get("items") or [] if isinstance(i, dict)}
        for item in lib["index"].get("items") or []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            fn = str(item.get("file"))
            if item.get("id") in have or not _LIB_FILE.match(fn) or fn not in files:
                continue
            try:
                raw = base64.b64decode(files[fn])
                thumb = f"{item['id']}.png"
                with open(os.path.join(self.lib_dir, fn), "wb") as f:
                    f.write(raw)
                if thumb in files and _LIB_FILE.match(thumb):
                    with open(os.path.join(self.lib_dir, thumb), "wb") as f:
                        f.write(base64.b64decode(files[thumb]))
            except (OSError, ValueError, KeyError):
                continue
            now.setdefault("items", []).append(item)
        _atomic_write(os.path.join(self.lib_dir, "library.json"), now)

    def restore(self, data: dict) -> str | None:
        """Write a captured setup back to the config folder."""
        if not isinstance(data, dict) or data.get("iridia_setup") != 1 or not isinstance(data.get("files"), dict):
            return "That isn't an Iridia setup file."
        files = data["files"]
        if "config.json" in files and not isinstance(files["config.json"], dict):
            return "The setup's config is damaged."
        exact = data.get("complete") is True and "config.json" in files
        for fn in FILES:
            path = os.path.join(self.config_dir, fn)
            if fn in files:
                _atomic_write(path, files[fn])
            elif exact:
                _remove(path)               # didn't exist when the setup was saved
        cal = {n: p for n, p in (data.get("calibration") or {}).items() if valid_name(n) and isinstance(p, dict)}
        cal_dir = os.path.join(self.config_dir, "calibration")
        for name, prof in cal.items():
            _atomic_write(os.path.join(cal_dir, f"{name}.json"), prof)
        if exact:
            try:
                extra = [f for f in os.listdir(cal_dir) if f.endswith(".json") and f[:-5] not in cal
                         and valid_name(f[:-5])]
            except OSError:
                extra = []
            for f in extra:
                _remove(os.path.join(cal_dir, f))
        try:
            self._restore_library(data.get("canvas_library"))
        except (OSError, ValueError, TypeError, AttributeError):         # a damaged library must not stop the rest
            pass
        lays = {n: d for n, d in (data.get("canvas_layouts") or {}).items()
                if _LAYOUT_ID.match(n) and isinstance(d, dict)}
        lay_dir = os.path.join(self.config_dir, "canvas-layouts")
        for n, d in lays.items():
            _atomic_write(os.path.join(lay_dir, f"{n}.json"), d)
        if exact and "canvas_layouts" in data:          # a setup saved before the canvas has no layouts to put back
            try:
                gone = [f for f in os.listdir(lay_dir) if _LAYOUT_FILE.match(f) and f[:-5] not in lays]
            except OSError:
                gone = []
            for f in gone:
                _remove(os.path.join(lay_dir, f))
        return None

    # ------------------------------------------------------------ named setups
    def path(self, name: str) -> str:
        return os.path.join(self.folder, f"{name}.json")

    def list(self) -> list[dict]:
        out = []
        try:
            names = sorted(f[:-5] for f in os.listdir(self.folder) if f.endswith(".json"))
        except OSError:
            names = []
        for n in names:
            if not valid_name(n):
                continue
            d = _read_json(self.path(n)) or {}
            out.append({"name": n, "saved": d.get("saved", "")})
        return out

    def list_backups(self) -> builtins.list[dict]:
        try:
            names = sorted((f[:-5] for f in os.listdir(self.backups) if f.endswith(".json")), reverse=True)
        except OSError:
            names = []
        out = []
        for n in names:
            d = _read_json(os.path.join(self.backups, f"{n}.json")) or {}
            out.append({"id": n, "saved": d.get("saved", ""), "reason": d.get("reason", "")})
        return out

    def save(self, name: str, overwrite: bool = True) -> str | None:
        if not valid_name(name):
            return "Use letters, numbers, spaces, dashes, underscores and brackets (up to 40 characters)."
        if not overwrite and os.path.exists(self.path(name)):
            return f"A setup called '{name}' already exists."
        _atomic_write(self.path(name), self.capture(name))
        return None

    def backup(self, reason: str) -> str:
        bid = base = time.strftime("auto-%Y%m%d-%H%M%S")
        n = 2
        while os.path.exists(os.path.join(self.backups, f"{bid}.json")):
            bid = f"{base}-{n}"             # two in the same second must not overwrite each other
            n += 1
        data = self.capture(bid)
        data["reason"] = reason
        _atomic_write(os.path.join(self.backups, f"{bid}.json"), data)
        for old in self.list_backups()[KEEP_BACKUPS:]:
            try:
                os.remove(os.path.join(self.backups, f"{old['id']}.json"))
            except OSError:
                pass
        return bid

    def load(self, name: str) -> str | None:
        if not valid_name(name):
            return f"Unknown setup '{name}'."
        data = _read_json(self.path(name))
        if data is None:
            return f"Setup '{name}' couldn't be read."
        self.backup(f"before loading '{name}'")
        return self.restore(data)

    def load_backup(self, bid: str) -> str | None:
        if not bid.startswith("auto-") or "/" in bid:
            return "Unknown backup."
        data = _read_json(os.path.join(self.backups, f"{bid}.json"))
        if data is None:
            return "That backup couldn't be read."
        self.backup(f"before restoring {bid}")
        return self.restore(data)

    def delete(self, name: str) -> str | None:
        if not valid_name(name):
            return f"Unknown setup '{name}'."     # never a path out of the setups folder
        try:
            os.remove(self.path(name))
        except FileNotFoundError:
            return None
        except OSError as e:
            return str(e)
        return None

    def rename(self, old: str, new: str) -> str | None:
        if not valid_name(new):
            return "Use letters, numbers, spaces, dashes, underscores and brackets (up to 40 characters)."
        if not valid_name(old):
            return f"Unknown setup '{old}'."
        if os.path.exists(self.path(new)):
            return f"A setup called '{new}' already exists."
        data = _read_json(self.path(old))
        if data is None:
            return f"Setup '{old}' couldn't be read."
        data["name"] = new
        _atomic_write(self.path(new), data)
        os.remove(self.path(old))
        return None

    def export_to(self, name: str, dest: str) -> str | None:
        if name != "" and not valid_name(name):
            return f"Unknown setup '{name}'."
        data = self.capture(name) if name == "" else _read_json(self.path(name))
        if data is None:
            return f"Setup '{name}' couldn't be read."
        try:
            _atomic_write(os.path.abspath(os.path.expanduser(dest)), data)
        except OSError as e:
            return str(e)
        return None

    def import_from(self, src: str) -> tuple[str | None, str | None]:
        data = _read_json(os.path.expanduser(src))
        if not isinstance(data, dict) or data.get("iridia_setup") != 1:
            return None, "That isn't an Iridia setup file."
        base = data.get("name") if valid_name(str(data.get("name", ""))) else "Imported"
        if str(base).startswith("auto-"):
            base = "Imported"
        name, n = base, 2
        existing = {s["name"] for s in self.list()}
        while name in existing:
            name = f"{base} ({n})"
            n += 1
        data["name"] = name
        _atomic_write(self.path(name), data)
        return name, None
