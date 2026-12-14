"""Configuration management with defaults, validation, and hot-reload support."""

import copy
import json
import logging
import os
import threading

logger = logging.getLogger("iridia")

DEFAULT_CONFIG = {
    "wallpaper": {
        "source": "auto",
        "manual_path": None,
        "watch_folder": "~/Pictures/Wallpapers"
    },
    "color": {
        "backend": "auto",
        "mode": "full",
        "palette_mode": "exact"
    },
    "openrgb": {
        "port": None,
        # who starts OpenRGB's server: "daemon" (the Iridia daemon), "systemd"
        # (iridia-openrgb.service) or "off" (you do). See openrgb_server.py.
        "start_method": "daemon",
        "server_command": "",
        "auto_restart_on_missing_device": True,
        "missing_device_restart_threshold_sec": 45.0,
        "restart_cooldown_sec": 120.0
    },
    "timing": {
        "openrgb_retry_interval_sec": 5.0,
        "device_enumeration_interval_sec": 10.0,
        "ddc_poll_interval_sec": 5.0,
        "wallpaper_debounce_ms": 300,
        "health_check_interval_sec": 30.0,
        "socket_timeout_sec": 2.0
    },
    "logging": {
        "enabled": False,
        "file_path": "~/.local/share/iridia/iridia.log",
        "max_size_kb": 1024,
        "level": "info"
    },
    "ddc": {
        "enabled": True,
        "bus_number": None,
        "suppress_errors": True,
        "fallback_brightness": 100
    },
    "animations": {
        "enabled": True,            # off: animated zones show their first color, still
        "fps": 30,                  # 15, 30 or 60
        "night_pause": False,       # night mode: stop animations
        "night_slow": False         # night mode: run them at half speed
    },
    "canvas": {
        "enabled": False,           # play clips over the Layout: each LED shows the pixel it sits on
        "follow_brightness": True,  # off: the strips' own Manual brightness, not the monitor's
        "follow_strips": {},        # {zone key: bool}: strips that differ from follow_brightness
        "bright_strips": {},        # {zone key: 0-100}: a strip's brightness while it doesn't follow the monitor
        "locked": False,            # clips can't be moved or resized
        "layers": [],               # {"id", "item", "x", "y", "w", "speed", "hue", "sat", "bright", "blend", ...}
        "source": {},               # {zone key: id of the drawn strip whose place gives its colours}; default: the original
        "average": 0.35,            # 0 to 1: how wide an area of the pattern each LED averages
        "smooth": 0.5,              # 0 to 1: how much the colours are eased from one frame to the next
        "layout": "",               # which layout the clips lie on: "" is the Layout page's own, else a copy's id
        "layouts": [],              # the canvas's own copies of the layout: {"id", "name"}
        "presets": [],              # saved setups: {"id", "name", "layout", "layers", "follow_brightness"}
        "preset": "",               # the one last applied
        "screens": {}               # the last place and settings of each screen layer, for when it comes back
    },
    "updates": {
        "check": True,              # look for a new version when the daemon or the window starts
        "notify": True,             # desktop notification when there is one
        "prerelease": False,        # include test versions
        "skip": ""                  # a version you said to skip
    },
    "notify": {
        "enabled": False,           # flash LEDs when a desktop notification comes in
        "targets": [],              # which LEDs: {"device", "zone", and "part" or "start"/"end"}
        "effect": "pulse",          # pulse | flash | sweep
        "color": "accent",          # accent (the wallpaper colour) | app (one per app) | custom
        "hex": "ffffff",            # the custom colour
        "urgent_red": True,         # urgent notifications flash red
        "duration": 1.5,            # seconds
        "apps": "all",              # all | only (app_list) | except (app_list)
        "app_list": [],
        "dnd": True,                # not while Do Not Disturb is on
        "night_quiet": False,       # not while night mode is on
        "seen": []                  # apps that sent notifications, to pick from
    },
    "devices": {},
    "custom_colors": [],
    "profiles": {
        "auto_restore": True,
        "last_profile": None
    }
}


class Config:
    """JSON config with defaults, auto-create, and hot-reload.

    Every access goes through self._lock. The daemon's IPC server spawns
    a new thread per client connection (see ipc.py), and the config-file
    watcher fires from yet another (watchdog's own) thread, so a
    GUI-driven `set()` and a file-watcher-driven `reload()` can and do
    land at the same moment. Without a lock, `reload()`'s pattern of
    swapping `self._data` out for a freshly-rebuilt dict could stomp
    on a `set()` that had already navigated into the *old* dict object
    on another thread, silently discarding that change — or worse,
    losing entire devices, since `_load()` rebuilds the whole tree
    from whatever the file contained at that instant.
    """

    def __init__(self, path: str = "~/.config/iridia/config.json"):
        self.path = os.path.expanduser(path)
        self._lock = threading.RLock()
        self._data = {}
        self._file_keys = set()     # "section.key" paths present in the file itself
        self._version = 0           # bumped on every change; devices_view is rebuilt after one
        self._view = None
        self._view_version = -1
        self._load()

    def _load(self):
        with self._lock:
            self._file_keys = set()
            if os.path.exists(self.path):
                try:
                    with open(self.path) as f:
                        loaded = json.load(f)
                    self._data = copy.deepcopy(DEFAULT_CONFIG)
                    if not isinstance(loaded, dict):
                        raise json.JSONDecodeError("the top level isn't an object", "", 0)
                    self._migrate(loaded)
                    self._file_keys = {f"{sec}.{k}" for sec, v in loaded.items() if isinstance(v, dict)
                                       for k in v}
                    self._deep_update(self._data, loaded)
                    self._sanitize()
                except json.JSONDecodeError as e:
                    logger.error(f"Config file {self.path} has invalid JSON ({e}), "
                                f"backing it up to {self.path}.bak and starting fresh")
                    backup = self.path + ".bak"
                    try:
                        os.replace(self.path, backup)
                    except OSError as be:
                        logger.error(f"Couldn't back up broken config: {be}")
                    self._data = copy.deepcopy(DEFAULT_CONFIG)
                    self._save()
                except OSError as e:
                    logger.error(f"Couldn't read config file {self.path}: {e}, using defaults for this session")
                    self._data = copy.deepcopy(DEFAULT_CONFIG)
            else:
                self._data = copy.deepcopy(DEFAULT_CONFIG)
                self._save()
            self._version += 1

    @staticmethod
    def _migrate(loaded: dict):
        """Settings renamed since older versions."""
        o = loaded.get("openrgb")
        if isinstance(o, dict) and "start_server" in o:
            # 1.1.0: "start_server": false meant "never start OpenRGB"
            if o.pop("start_server") is False and "start_method" not in o:
                o["start_method"] = "off"
        if isinstance(o, dict):
            o.pop("host", None)     # 1.3.9: OpenRGB is always on this PC

    def is_set(self, key_path: str) -> bool:
        """The setting is in config.json itself (not only a default)."""
        with self._lock:
            return key_path in self._file_keys

    def _sanitize(self):
        """Fix types a hand edit can break, so a typo can't stop the daemon. Settings
        with a number or true/false default must be one; sections must be objects;
        devices and zones must be objects."""
        d = self._data
        for sec, defaults in DEFAULT_CONFIG.items():
            if not isinstance(defaults, dict):
                continue
            if not isinstance(d.get(sec), dict):
                logger.warning(f"Config: '{sec}' should be an object, using the defaults for it")
                d[sec] = copy.deepcopy(defaults)
                continue
            for key, dv in defaults.items():
                v = d[sec].get(key, dv)
                if isinstance(dv, bool):
                    if not isinstance(v, bool):
                        nv = str(v).strip().lower() in ("1", "true", "yes", "on")
                        logger.warning(f"Config: {sec}.{key} should be true or false, reading {v!r} as {nv}")
                        d[sec][key] = nv
                elif isinstance(dv, (int, float)):
                    try:
                        nv = type(dv)(v)
                        if nv != nv or nv < 0 or nv == float("inf"):
                            raise ValueError
                        if nv != v:
                            d[sec][key] = nv
                    except (TypeError, ValueError, OverflowError):
                        logger.warning(f"Config: {sec}.{key} should be a number, using {dv}")
                        d[sec][key] = dv
                elif isinstance(dv, str) and not isinstance(v, str):
                    logger.warning(f"Config: {sec}.{key} should be text, using {dv!r}")
                    d[sec][key] = dv
        d.pop("hardware_effects", None)     # left by 1.2.0 test builds (controller effects were dropped)
        devs = d.get("devices")
        clean = {}
        for name, cfg in (devs.items() if isinstance(devs, dict) else []):
            if not isinstance(cfg, dict):
                logger.warning(f"Config: device {name!r} isn't an object, ignoring it")
                continue
            zones = cfg.get("zones")
            if zones is not None and not isinstance(zones, dict):
                logger.warning(f"Config: zones of {name!r} aren't an object, ignoring them")
                cfg.pop("zones")
            elif isinstance(zones, dict):
                for zn in [z for z, zc in zones.items() if not isinstance(zc, dict)]:
                    logger.warning(f"Config: zone {zn!r} of {name!r} isn't an object, ignoring it")
                    zones.pop(zn)
            cfg.pop("hardware_effect", None)
            clean[name] = cfg
        d["devices"] = clean
        if d["animations"].get("fps") not in (15, 30, 60):
            fps = d["animations"].get("fps")
            d["animations"]["fps"] = min((15, 30, 60), key=lambda r: abs(r - fps)) if isinstance(fps, int) else 30
        if d["openrgb"].get("start_method") not in ("daemon", "systemd", "off"):
            logger.warning(f"Config: openrgb.start_method should be daemon, systemd or off, "
                           f"not {d['openrgb'].get('start_method')!r}; using daemon")
            d["openrgb"]["start_method"] = "daemon"
        if not isinstance(d.get("custom_colors"), list):
            d["custom_colors"] = []

    def _deep_update(self, base, update):
        for key, value in update.items():
            if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                self._deep_update(base[key], value)
            else:
                base[key] = value

    def _save(self):
        with self._lock:
            self._version += 1
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                # Write to a temp file and rename into place rather than
                # truncating the real file in-place: a concurrent reader
                # (reload(), or another process) can never observe a
                # half-written file this way, since os.replace is atomic.
                tmp_path = self.path + ".tmp"
                with open(tmp_path, "w") as f:
                    json.dump(self._data, f, indent=2)
                os.replace(tmp_path, self.path)
                self._mtime = os.path.getmtime(self.path)
            except OSError as e:
                # Deliberately not re-raised: a failed save means this
                # change only lives in memory until something works
                # again, but a raised exception here would otherwise
                # propagate out of every set() call and take down
                # whichever IPC command was in progress.
                logger.error(f"Couldn't save config to {self.path}: {e}, "
                            "change is only in memory until this is fixed "
                            "(disk full? permissions?)")

    def reload(self):
        with self._lock:
            if os.path.exists(self.path):
                mtime = os.path.getmtime(self.path)
                if hasattr(self, "_mtime") and mtime == self._mtime:
                    return False
                self._mtime = mtime
                self._load()
                return True
            return False

    @staticmethod
    def _keys(key_path):
        """A path is "a.b.c", or a tuple/list of keys when a key may contain dots
        (OpenRGB device names like "Lian Li Uni Hub - AL v1.0")."""
        return list(key_path) if isinstance(key_path, (tuple, list)) else key_path.split(".")

    def get(self, key_path, default=None):
        with self._lock:
            keys = self._keys(key_path)
            value = self._data
            for key in keys:
                if isinstance(value, dict) and key in value:
                    value = value[key]
                else:
                    return default
            return copy.deepcopy(value) if isinstance(value, (dict, list)) else value

    def set(self, key_path, value):
        with self._lock:
            keys = self._keys(key_path)
            target = self._data
            for key in keys[:-1]:
                if not isinstance(target.get(key), dict):
                    target[key] = {}
                target = target[key]
            # a copy: whoever passed the value may keep changing it, and it may come from devices_view
            target[keys[-1]] = copy.deepcopy(value) if isinstance(value, (dict, list)) else value
            if len(keys) == 2:
                self._file_keys.add(".".join(keys))
            self._save()

    @property
    def lock(self):
        """Hold it across a read-modify-write of a section (get, change, set) so a change another
        thread sets in between isn't overwritten. Reentrant: get and set inside it work as usual."""
        return self._lock

    @property
    def raw(self):
        with self._lock:
            return copy.deepcopy(self._data)

    @property
    def devices(self):
        with self._lock:
            return copy.deepcopy(self._data.get("devices", {}))

    @property
    def devices_view(self):
        """The devices section for READING ONLY, shared between callers and rebuilt only after a
        change: cheap enough for every tick and every status request. Never modify it (use
        devices, which is a private copy, to build a change)."""
        with self._lock:
            if self._view_version != self._version:
                self._view = copy.deepcopy(self._data.get("devices", {}))
                self._view_version = self._version
            return self._view

    @property
    def timing(self):
        with self._lock:
            return copy.deepcopy(self._data.get("timing", {}))

    @property
    def logging(self):
        with self._lock:
            return copy.deepcopy(self._data.get("logging", {}))

    @property
    def ddc(self):
        with self._lock:
            return copy.deepcopy(self._data.get("ddc", {}))

    @property
    def openrgb(self):
        with self._lock:
            return copy.deepcopy(self._data.get("openrgb", {}))

    @property
    def color_mode(self):
        with self._lock:
            return self._data.get("color", {}).get("mode", "full")

    @property
    def palette_mode(self):
        with self._lock:
            return self._data.get("color", {}).get("palette_mode", "exact")
