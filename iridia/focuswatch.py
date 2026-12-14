"""Which app is in front, and whether it's fullscreen, for scenes.

Each desktop says so in its own way, and most of them say it as it happens (nothing is asked on a
timer):
  Hyprland   its event socket (.socket2.sock); the window is then asked on its request socket
  Sway       `swaymsg -t subscribe` window events
  KDE Plasma a small KWin script (loaded at runtime, nothing installed) that calls Iridia on the
             session bus when the active window or its fullscreen state changes
  X11        `xprop -spy` on the active window, and its state asked every few seconds
Anywhere else (GNOME on Wayland, other compositors) no app may see other apps' windows, so the
running programs are listed every few seconds instead: an app's own look then shows while it runs,
and the "anything fullscreen" look can't be told.
"""
import json
import logging
import os
import re
import select
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable

logger = logging.getLogger("iridia")

BUS_NAME = "io.github.HypestHyper.Iridia.Focus"
BUS_PATH = "/io/github/HypestHyper/Iridia/Focus"
KWIN_PLUGIN = "iridia-focus"

KWIN_SCRIPT = """// Iridia: tells Iridia which window is in front and whether it's fullscreen (for scenes).
var N = "%s", P = "%s", DEBUG = %s;
function log(t) { if (DEBUG) callDBus(N, P, N, "Log", String(t)); }
function active() { return workspace.activeWindow !== undefined ? workspace.activeWindow : workspace.activeClient; }
var last = null;
function send(w) {
    var fs = !!(w && w.fullScreen), app = w ? String(w.resourceClass || "") : "", id = w ? key(w) : "";
    if (last !== null && last[0] === fs && last[1] === app && last[2] === id) return;   // only changes
    last = [fs, app, id];
    log("send " + app + " fullscreen=" + fs);
    callDBus(N, P, N, "Window", fs, app, id);
}
// Windows are told apart by their id: KWin may hand out a new JavaScript object for the same window
// (6.8 does). Each one watched is kept here too, so its signal connections live as long as it does.
var hooked = {};
function key(w) { return String(w.internalId); }
function changed() { send(active()); }      // whichever window changed, what counts is the one in front
function hook(w) {
    if (!w || hooked[key(w)]) return;
    hooked[key(w)] = w;
    w.fullScreenChanged.connect(function () { log("fullScreenChanged"); changed(); });
    // going fullscreen always changes the size too: a second way to hear it
    if (w.frameGeometryChanged) w.frameGeometryChanged.connect(changed);
}
function onActive(w) {
    if (w) log("activated " + w.resourceClass + " id=" + key(w) + " fullScreen=" + w.fullScreen +
               " signals: " + typeof w.fullScreenChanged + "/" + typeof w.frameGeometryChanged);
    hook(w);
    send(w);
}
function onRemoved(w) { if (w) delete hooked[key(w)]; changed(); }
if (workspace.windowActivated) workspace.windowActivated.connect(onActive);
else workspace.clientActivated.connect(onActive);
if (workspace.windowRemoved) workspace.windowRemoved.connect(onRemoved);
else if (workspace.clientRemoved) workspace.clientRemoved.connect(onRemoved);
onActive(active());
"""


def kwin_script(debug: bool = False) -> str:
    """The KWin script; debug: it also tells Iridia what it sees (FocusWatch.script_log)."""
    return KWIN_SCRIPT % (BUS_NAME, BUS_PATH, "true" if debug else "false")

BUS_XML = f"""<node><interface name="{BUS_NAME}">
<method name="Window"><arg type="b" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/></method>
<method name="Log"><arg type="s" direction="in"/></method>
</interface></node>"""


# ----------------------------------------------------------------- parsing (pure)
def hypr_state(data) -> tuple[str, bool]:
    """`j/activewindow`: (class, fullscreen). Hyprland 0.42+ gives fullscreen as a number (2 and 3 are
    fullscreen, 1 is maximised); older versions a bool with fullscreenMode 0 for real fullscreen."""
    if not isinstance(data, dict) or not data:
        return "", False
    v = data.get("fullscreen")
    if isinstance(v, bool):
        fs = v and data.get("fullscreenMode", 0) == 0
    else:
        try:
            fs = bool(int(v or 0) & 2)
        except (TypeError, ValueError):
            fs = False
    return str(data.get("class") or data.get("initialClass") or ""), fs


def sway_app(con: dict) -> str:
    props = con.get("window_properties") or {}
    return str(con.get("app_id") or props.get("class") or props.get("instance") or "")


def sway_event(ev, cur: tuple[str, bool, int]) -> tuple[str, bool, int] | None:
    """A `swaymsg -t subscribe '["window"]'` event -> the new (app, fullscreen, window id), or None
    when what's in front didn't change."""
    if not isinstance(ev, dict):
        return None
    con = ev.get("container") or {}
    change, cid = ev.get("change"), con.get("id", -1)
    if change == "focus" or (change in ("fullscreen_mode", "title") and (con.get("focused") or cid == cur[2])):
        return sway_app(con), bool(con.get("fullscreen_mode")), cid
    if change == "close" and cid == cur[2]:
        return "", False, -1
    return None


def xprop_active(line: str) -> str | None:
    """`_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007` -> "0x3a00007" (None for no window)."""
    m = re.search(r"#\s*(0x[0-9a-fA-F]+)", line or "")
    return m.group(1) if m and int(m.group(1), 16) else None


def xprop_window(out: str) -> tuple[str, bool]:
    """`xprop -id W _NET_WM_STATE WM_CLASS` -> (class, fullscreen)."""
    m = re.search(r'WM_CLASS\(\w+\) = "([^"]*)"(?:, "([^"]*)")?', out or "")
    app = (m.group(2) or m.group(1)) if m else ""
    return app, "_NET_WM_STATE_FULLSCREEN" in (out or "")


def running_apps(proc: str = "/proc") -> set[str]:
    """Names of this user's running programs: each one's file name (a Windows game's too, without
    .exe), and steam_app_N for a running Steam game (Steam starts each through `reaper ... AppId=N`)."""
    out: set[str] = set()
    uid = os.getuid()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        d = os.path.join(proc, pid)
        try:
            if os.stat(d).st_uid != uid:
                continue
            with open(os.path.join(d, "cmdline"), "rb") as f:
                args = f.read(4096).split(b"\0")
        except OSError:
            continue
        if not args or not args[0]:
            continue
        exe = args[0].decode("utf-8", "replace").replace("\\", "/").rsplit("/", 1)[-1]
        if exe.lower().endswith(".exe"):
            exe = exe[:-4]
        if exe:
            out.add(exe)
        if exe == "reaper":
            for a in args[1:8]:
                m = re.match(rb"AppId=(\d+)$", a)
                if m:
                    out.add("steam_app_" + m.group(1).decode())
    return out


def hypr_classes(clients) -> list[str]:
    """Window classes from Hyprland's `j/clients`."""
    return [str(c.get("class") or c.get("initialClass") or "") for c in clients
            if isinstance(c, dict) and c.get("mapped", True)] if isinstance(clients, list) else []


def sway_classes(node, out=None) -> list[str]:
    """App ids (or X11 classes) of every window in swaymsg's tree."""
    out = [] if out is None else out
    if isinstance(node, dict):
        app = node.get("app_id") or (node.get("window_properties") or {}).get("class")
        if app and node.get("pid"):
            out.append(str(app))
        for k in ("nodes", "floating_nodes"):
            for n in node.get(k) or []:
                sway_classes(n, out)
    return out


def desktop_apps() -> dict[str, str]:
    """Installed apps, from their .desktop files: {window class or program name: its name}. The class is the file's
    StartupWMClass, else the program it starts."""
    dirs = [os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "applications")]
    dirs += [os.path.join(d, "applications") for d in
             (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") if d]
    out: dict[str, str] = {}
    for d in dirs:
        try:
            names = [n for n in os.listdir(d) if n.endswith(".desktop")]
        except OSError:
            continue
        for n in names:
            fields = {}
            try:
                with open(os.path.join(d, n), encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.startswith("["):
                            if fields:                       # only the main section, not its actions
                                break
                            continue
                        k, _eq, v = line.partition("=")
                        fields.setdefault(k.strip(), v.strip())
            except OSError:
                continue
            if fields.get("Type", "Application") != "Application" or fields.get("NoDisplay") == "true" \
                    or fields.get("Hidden") == "true":
                continue
            cls = fields.get("StartupWMClass")
            if not cls:
                args = [a for a in (fields.get("Exec") or "").split() if a not in ("env", "flatpak", "run") and "=" not in a]
                cls = args[0].replace("\\", "/").rsplit("/", 1)[-1] if args else ""
            if cls and cls.lower() not in {k.lower() for k in out}:
                out[cls] = fields.get("Name") or cls
    return out


def open_apps() -> tuple[str, list[str], dict[str, str]]:
    """The apps with a window open now, by the desktop's own way, so scenes can offer them in a list: (how, names,
    titles). A Steam game inside gamescope shows as steam_app_N, with its title; titles says what to show for a name.
    Where the desktop won't say (GNOME, KDE, others), the running programs that are installed apps: how is "running"."""
    method = FocusWatch.pick_method()
    names: list[str] = []
    try:
        if method == "hyprland":
            socks = hypr_sockets()
            names = hypr_classes(hypr_request(socks[0], "j/clients")) if socks else []
        elif method == "sway":
            names = sway_classes(json.loads(_out(["swaymsg", "-t", "get_tree"]) or "{}"))
        elif method == "x11" and shutil.which("xprop"):
            ids = re.findall(r"0x[0-9a-fA-F]+", _out(["xprop", "-root", "_NET_CLIENT_LIST"]))
            names = [xprop_window(_out(["xprop", "-id", i, "WM_CLASS", "_NET_WM_STATE"]))[0] for i in ids[:60]]
    except (OSError, ValueError):
        names = []
    how = method
    if not names:
        how = "running"
        known = {k.lower(): k for k in desktop_apps()}
        names = [known[a.lower()] for a in running_apps() if a.lower() in known]
    games = steam_games()
    if games:                                   # a game in gamescope's window, or one with no window listed
        names = [n for n in names if n.lower() != "gamescope"] + sorted(games)
    seen, out = set(), []
    for n in names:
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    out = sorted(out, key=str.lower)[:60]
    return how, out, {n: t for n in out if (t := steam_title(n))}


def steam_games(proc: str = "/proc") -> set[str]:
    """steam_app_N for each Steam game running now."""
    return {a for a in running_apps(proc) if re.fullmatch(r"steam_app_\d+", a)}


def steam_title(app: str, roots=None) -> str:
    """A Steam game's name ("steam_app_3058630" -> its title), from its appmanifest; "" if not found."""
    m = re.fullmatch(r"steam_app_(\d+)", app or "")
    if not m:
        return ""
    home = os.path.expanduser("~")
    for root in roots or (f"{home}/.local/share/Steam/steamapps", f"{home}/.steam/steam/steamapps",
                          f"{home}/.var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps"):
        try:
            with open(os.path.join(root, f"appmanifest_{m.group(1)}.acf"), encoding="utf-8", errors="replace") as f:
                found = re.search(r'"name"\s+"([^"]*)"', f.read())
        except OSError:
            continue
        if found:
            return found.group(1)
    return ""


def _proc_running(name: str) -> bool:
    return name in running_apps()


# ----------------------------------------------------------------- the watcher
class FocusWatch:
    """Keeps front (the app in front), fullscreen and running (fallback only) up to date while
    needed; on_change() is called from the watcher thread when they change."""

    def __init__(self, on_change: Callable[[], None]):
        self._on_change = on_change
        self._lock = threading.Lock()
        self._gen = 0
        self._proc: subprocess.Popen | None = None
        self._stop_hooks = []
        self.running_flag = False
        self.method: str | None = None       # hyprland | sway | kde | x11 | processes
        self.front = ""
        self.fullscreen = False
        self.running: set[str] = set()
        self.interval = 3.0
        self.wanted: set[str] = set()           # apps worth looking for in the fallback
        self.script_log = []                    # what the KWin script says it saw (IRIDIA_KWIN_DEBUG)
        self._alias = ""                        # a name the front window also goes by
        self.kde_window = ""                    # KDE: KWin's id for the window in front

    # -- state
    def _set(self, front: str, fullscreen: bool, running: set[str] | None = None):
        self._alias = ""
        if front.lower() == "gamescope":                  # a Steam game in gamescope's window is the game
            games = sorted(steam_games())
            if games:
                front, self._alias = games[0], "gamescope"     # scenes made for gamescope still match
        changed = (front, fullscreen) != (self.front, self.fullscreen)
        self.front, self.fullscreen = front, fullscreen
        if running is not None and running != self.running:
            self.running = running
            changed = True
        if changed:
            try:
                self._on_change()
            except Exception as e:              # noqa: BLE001
                logger.debug(f"Focus handler failed: {e}")

    def state(self):
        return self.front, self.fullscreen, set(self.running) | ({self._alias} if self._alias else set())

    # -- start / stop
    def set_needed(self, on: bool, interval: float = 3.0, wanted=()):
        self.interval = float(interval)
        self.wanted = {str(a).lower() for a in wanted}
        with self._lock:
            if on and not self.running_flag:
                self.running_flag = True
                self._gen += 1
                self.method = self.pick_method()
                threading.Thread(target=self._run, args=(self.method, self._gen), daemon=True,
                                 name="focuswatch").start()
                logger.info(f"Watching for fullscreen apps ({self.method})")
            elif not on and self.running_flag:
                self.running_flag = False
                self._gen += 1
                self._teardown()
                self.front, self.fullscreen, self.running = "", False, set()

    def stop(self):
        self.set_needed(False)

    def _teardown(self):
        p, self._proc = self._proc, None
        if p is not None and p.poll() is None:
            p.terminate()
        hooks, self._stop_hooks = self._stop_hooks, []
        for h in hooks:
            try:
                h()
            except Exception:                   # noqa: BLE001
                pass

    @staticmethod
    def pick_method() -> str:
        from iridia.wallpaper import fill_session_env
        fill_session_env()
        if hypr_sockets():
            return "hyprland"
        sock = os.environ.get("SWAYSOCK")
        if sock and os.path.exists(sock) and shutil.which("swaymsg"):
            return "sway"
        desk = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        if ("kde" in desk or _proc_running("plasmashell")) and _gio() is not None and shutil.which("gdbus"):
            return "kde"
        if os.environ.get("XDG_SESSION_TYPE") == "x11" or (os.environ.get("DISPLAY") and
                                                          not os.environ.get("WAYLAND_DISPLAY")):
            if shutil.which("xprop"):
                return "x11"
        return "processes"

    def _run(self, method, gen):
        backoff = 2.0
        while gen == self._gen:
            start = time.monotonic()
            try:
                getattr(self, "_loop_" + method)(gen)
            except Exception as e:              # noqa: BLE001
                logger.debug(f"Focus watcher ({method}) stopped: {type(e).__name__}: {e}")
            with self._lock:
                if gen == self._gen:
                    self._teardown()            # what the failed try left (a bus name, a process)
            if gen != self._gen:
                return
            backoff = 2.0 if time.monotonic() - start > 30 else min(60.0, backoff * 2)
            time.sleep(backoff)

    # -- Hyprland
    def _loop_hyprland(self, gen):
        req, events = hypr_sockets() or (None, None)
        if not events:
            raise OSError("Hyprland's sockets are gone")

        def ask():
            self._set(*hypr_state(hypr_request(req, "j/activewindow")))
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(events)
        self._stop_hooks.append(s.close)
        ask()
        buf = b""
        triggers = (b"activewindow", b"activewindowv2", b"fullscreen", b"closewindow", b"workspace",
                    b"workspacev2", b"focusedmon", b"movewindow", b"windowtitle")
        while gen == self._gen:
            chunk = s.recv(4096)
            if not chunk:
                raise OSError("Hyprland closed its event socket")
            buf += chunk
            lines = buf.split(b"\n")
            buf = lines.pop()
            if any(ln.split(b">>", 1)[0] in triggers for ln in lines):
                ask()

    # -- Sway
    def _loop_sway(self, gen):
        p = subprocess.Popen(["swaymsg", "-r", "-m", "-t", "subscribe", '["window"]'], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        self._proc = p
        cur = ("", False, -1)
        dec = json.JSONDecoder()
        buf = ""
        for line in p.stdout:
            if gen != self._gen:
                break
            buf += line
            while buf.strip():
                try:
                    ev, end = dec.raw_decode(buf.lstrip())
                except ValueError:
                    break                       # not a whole event yet
                buf = buf.lstrip()[end:]
                new = sway_event(ev, cur)
                if new is not None:
                    cur = new
                    self._set(new[0], new[1])

    # -- KDE Plasma
    def _loop_kde(self, gen):
        Gio, GLib = _gio()
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        try:
            conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            node = Gio.DBusNodeInfo.new_for_xml(BUS_XML)

            def call(_c, _sender, _path, _iface, method, params, inv):
                if method == "Window":
                    fs, app, wid = params.unpack()
                    self.kde_window = str(wid)
                    self._set(str(app), bool(fs))
                elif method == "Log":               # the script's own lines, with IRIDIA_KWIN_DEBUG
                    self._script_said(str(params.unpack()[0]))
                inv.return_value(None)
            reg = conn.register_object(BUS_PATH, node.interfaces[0], call, None, None)
            own = Gio.bus_own_name_on_connection(conn, BUS_NAME, Gio.BusNameOwnerFlags.REPLACE, None, None)
            loop = GLib.MainLoop.new(ctx, False)


            def stop():
                _kwin_unload()
                Gio.bus_unown_name(own)
                conn.unregister_object(reg)
                GLib.idle_add(loop.quit)        # wakes the loop from the thread that stops it
            self._stop_hooks.append(stop)       # before loading: a script that fails to load is cleaned up too
            _kwin_load(_kwin_script_file())     # the script calls in at once: the name is ours by now
            if gen == self._gen:
                loop.run()
        finally:
            ctx.pop_thread_default()
        if gen == self._gen:
            raise OSError("KWin script stopped")

    def _script_said(self, line: str):
        self.script_log.append(line)
        del self.script_log[:-50]
        logger.debug(f"KWin script: {line}")

    # -- X11
    def _loop_x11(self, gen):
        p = subprocess.Popen(["xprop", "-root", "-spy", "_NET_ACTIVE_WINDOW"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
        self._proc = p
        win = None

        def ask():
            if win is None:
                self._set("", False)
                return
            out = _out(["xprop", "-id", win, "_NET_WM_STATE", "WM_CLASS"])
            self._set(*xprop_window(out))
        while gen == self._gen:
            ready, _, _ = select.select([p.stdout], [], [], self.interval)
            if ready:
                line = p.stdout.readline()
                if not line:
                    raise OSError("xprop stopped")
                win = xprop_active(line)
            ask()                                # and every few seconds: fullscreen toggles in place

    # -- anywhere else
    def _loop_processes(self, gen):
        while gen == self._gen:
            have = running_apps()
            want = self.wanted
            self._set("", False, {a for a in have if a.lower() in want})
            time.sleep(self.interval)


# ----------------------------------------------------------------- helpers
def hypr_sockets() -> tuple[str, str] | None:
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not sig:
        return None
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    old = os.path.join("/tmp", "hypr", sig)  # noqa: S108 (where older Hyprland puts it)
    for base in (os.path.join(run, "hypr", sig), old):
        ev = os.path.join(base, ".socket2.sock")
        try:
            ours = os.stat(ev).st_uid == os.getuid()    # in the shared /tmp, only Hyprland's own (ours)
        except OSError:
            continue
        if ours:
            return os.path.join(base, ".socket.sock"), ev
    return None


def hypr_request(path: str, cmd: str):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    try:
        s.connect(path)
        s.sendall(cmd.encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    try:
        return json.loads(data.decode("utf-8", "replace") or "{}")
    except ValueError:
        return {}


def _out(cmd) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


_GIO = []


def _gio():
    """Gio and GLib (PyGObject), or None where it's missing."""
    if not _GIO:
        try:
            import gi
            from gi.repository import Gio, GLib
            _GIO.append((Gio, GLib))
            del gi
        except Exception:                       # noqa: BLE001
            _GIO.append(None)
    return _GIO[0]


def _kwin_script_file() -> str:
    folder = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "iridia")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "kwin-focus.js")
    with open(path, "w", encoding="utf-8") as f:
        f.write(kwin_script(bool(os.environ.get("IRIDIA_KWIN_DEBUG"))))
    return path


def _gdbus_kwin(path: str, method: str, *args) -> str:
    return _out(["gdbus", "call", "--session", "--dest", "org.kde.KWin", "--object-path", path,
                 "--method", method, *args])


def _kwin_load(path: str):
    _kwin_unload()
    out = _gdbus_kwin("/Scripting", "org.kde.kwin.Scripting.loadScript", path, KWIN_PLUGIN)
    m = re.search(r"(-?\d+)", out)
    if not m or int(m.group(1)) < 0:
        raise OSError(f"KWin didn't load the script ({out.strip() or 'no answer'})")
    sid = m.group(1)
    # Plasma 6 puts the script at /Scripting/ScriptN, Plasma 5 at /N
    for obj in (f"/Scripting/Script{sid}", f"/{sid}"):
        if _gdbus_kwin(obj, "org.kde.kwin.Script.run").strip() == "()":
            return
    _gdbus_kwin("/Scripting", "org.kde.kwin.Scripting.start")


def _kwin_unload():
    _gdbus_kwin("/Scripting", "org.kde.kwin.Scripting.unloadScript", KWIN_PLUGIN)
