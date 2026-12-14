"""Iridia window (GTK 4, Material 3 Expressive)."""

import json
import os
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_foreign("cairo")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from iridia.i18n import _, ngettext
from iridia import assets, canvas, diagnostics, i18n, notifyflash, theme  # noqa: E402
from iridia import layout as layout_mod  # noqa: E402
from iridia import sections as zone_sections  # noqa: E402
from iridia.layout import Layout  # noqa: E402
from iridia.calibration import DEFAULT_NAME, valid_name  # noqa: E402
from iridia.client import Client  # noqa: E402
from iridia.config import Config  # noqa: E402
from iridia.ui import dialogs, fonts, serial, widgets  # noqa: E402
from iridia.ui import effects as fx  # noqa: E402
from iridia.ui.calibration_editor import ProfileEditor  # noqa: E402
from iridia.ui.colorpicker import pick_color as _pick_color  # noqa: E402
from iridia.ui.layout_tab import LayoutTab  # noqa: E402
from iridia.ui import style as ui_style  # noqa: E402
from iridia.ui.style import Style  # noqa: E402
from iridia.ui.widgets import (Animator, Chip, Dropdown, Group, LoadingIndicator, QuickColors, Notice, Snackbar, Spin, Swatch,  # noqa: E402
                               button, card, divider, hbox, icon, label, rgb, section, set_button_text,
                               shape_path, spring, switch_row, vbox, wrap_row)
from iridia.ui.keybinds_tab import KeybindsPage  # noqa: E402
from iridia.ui.zonecard import MODE_LABELS, GlobalClient, ZoneCard, merge_zone_cfgs  # noqa: E402

APP_ID = assets.APP_ID
PREFS_PATH = os.path.expanduser("~/.config/iridia/gui.json")


def _iridia_cli_path() -> str:
    cand = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "iridia")
    return cand if os.path.exists(cand) else "iridia"


def load_prefs() -> dict:
    try:
        with open(PREFS_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_prefs(p: dict):
    try:
        os.makedirs(os.path.dirname(PREFS_PATH), exist_ok=True)
        tmp = PREFS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(p, f, indent=1)
        os.replace(tmp, PREFS_PATH)
    except OSError:
        pass


class PreviewSender:
    """Streams a colour to the daemon (throttled, with a heartbeat) while a picker is open."""

    def __init__(self, raw: bool = False):
        self._client = Client()
        self._raw = raw
        self.exact = False
        self._latest = None
        self._ev = threading.Event()
        self._stop = False
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def send(self, hex_color):
        self._latest = hex_color
        self._ev.set()

    def _run(self):
        while not self._stop:
            self._ev.wait(30)
            if self._stop:
                break
            self._ev.clear()
            if self._latest:
                try:
                    self._client.preview_color(self._latest, raw=self._raw, exact=self.exact)
                except Exception:
                    pass
            time.sleep(0.08)

    def close(self):
        self._stop = True
        self._ev.set()

        def end():
            self._t.join(1.0)
            try:
                self._client.preview_color(None)
            except Exception:
                pass
        threading.Thread(target=end, daemon=True).start()


class HeroShape(Gtk.DrawingArea):
    """The LED colour as a big Expressive shape that morphs with the state (normal, frozen, night)."""

    SHAPES = {"normal": "cookie9", "frozen": "squircle", "night": "flower", "off": "circle"}

    def __init__(self):
        super().__init__()
        widgets.themed(self)
        self.set_content_width(92)
        self.set_content_height(92)
        self.hex = "53dbb0"
        self.state = "normal"
        self._from = self._to = "cookie9"
        self._t = 1.0
        self._anim = Animator(self, self._step)
        self.set_draw_func(self._draw)

    def _step(self, p):
        self._t = spring(p)
        self.queue_draw()

    def set_value(self, hex6, state):
        if hex6 != self.hex:
            self.hex = hex6
            self.queue_draw()
        if state != self.state:
            self.state = state
            self._from, self._to = self._to, self.SHAPES.get(state, "cookie9")
            self._t = 0.0
            self._anim.run(520)

    def _draw(self, _a, cr, w, h):
        cr.set_source_rgb(*rgb("ON_PRIMARY_CONTAINER"))
        shape_path(cr, w / 2, h / 2, min(w, h) / 2 - 1, self._from, self._to, min(1.0, max(0.0, self._t)))
        cr.fill()
        cr.set_source_rgb(*theme.hex_rgb(self.hex))
        shape_path(cr, w / 2, h / 2, min(w, h) / 2 - 6, self._from, self._to, min(1.0, max(0.0, self._t)))
        cr.fill()


class IridiaWindow(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application)
        from iridia import get_version
        self.set_title(_('Iridia {version}').format(version=get_version()))
        self.set_default_size(1040, 860)
        self.add_css_class("iridia")
        self.client = Client()
        self.config = Config()
        self.prefs = load_prefs()
        self._status = {}
        self._running = True
        self._pause_n = 0
        self._poll_count = 0
        self._zone_cards = {}
        self._dev_folded = set()        # devices whose strips are folded away (Devices tab)
        self._hw_sizes = {}             # (device, zone) -> LED count OpenRGB reports
        self._global_card = None
        self._last_device_keys = None
        self._last_swatch_key = None
        self._down = False
        self._last_activity = 0.0
        self._seed = self._load_seed()
        self._pending_seed, self._pending_count, self._last_reseed = None, 0, 0.0
        self._palette = None
        self._profiles = None

        self._narrow = False
        self._tight = False
        self._layout_folded = False
        widgets.STYLE = Style(self._seed, self.prefs.get("font", ""), bool(self.prefs.get("reduce_motion", False)),
                              self._ui_scale())
        widgets.STYLE.on_reload = lambda: GLib.idle_add(lambda: (widgets.restyle_all(), False)[1])
        dialogs.PAUSE = self.pause
        self._build()
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_size_key)
        self.add_controller(keys)
        for ctl in (Gtk.EventControllerMotion(), Gtk.EventControllerKey()):
            ctl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            if isinstance(ctl, Gtk.EventControllerMotion):
                ctl.connect("motion", lambda *_a: self.note_activity())
            else:
                ctl.connect("key-pressed", lambda *_a: (self.note_activity(), False)[1])
            self.add_controller(ctl)
        self.connect("close-request", self._on_close)
        self._in_front = True
        self._poll_wake = threading.Event()
        self.connect("notify::is-active", lambda *_a: self._front_changed())
        self.connect("realize", lambda *_a: self._watch_surface())
        threading.Thread(target=self._poll_loop, daemon=True).start()

    # ============================================================ helpers for children
    def note_activity(self):
        self._last_activity = time.time()

    # ---- window size setting (Settings, Appearance; Ctrl+minus, Ctrl+plus, Ctrl+0)
    def _ui_size(self) -> str:
        v = self.prefs.get("ui_size", "auto")
        return v if v in ui_style.SIZES else "auto"

    def _ui_scale(self) -> float:
        size = self._ui_size()
        if size == "auto":
            size = "compact" if self._narrow else "default"
        return ui_style.SIZES[size]

    def _apply_ui_size(self, size: str):
        self.prefs["ui_size"] = size
        save_prefs(self.prefs)
        widgets.STYLE.set_scale(self._ui_scale())
        dd = getattr(self, "_size_dd", None)
        if dd is not None:
            dd.set_value(self._size_labels()[size])

    def _size_labels(self) -> dict:
        return {"auto": _("Automatic"), "compact": _("Compact"), "default": _("Default"), "large": _("Large")}

    def _on_size_key(self, _ctl, keyval, _code, state):
        if not state & Gdk.ModifierType.CONTROL_MASK:
            return False
        name = Gdk.keyval_name(keyval) or ""
        order = ["compact", "default", "large"]
        cur = self._ui_size()
        if cur == "auto":
            cur = "compact" if self._narrow else "default"
        if name in ("plus", "equal", "KP_Add"):
            self._apply_ui_size(order[min(len(order) - 1, order.index(cur) + 1)])
        elif name in ("minus", "KP_Subtract"):
            self._apply_ui_size(order[max(0, order.index(cur) - 1)])
        elif name in ("0", "KP_0"):
            self._apply_ui_size("auto")
        elif name in ("question", "slash"):
            self.show_shortcuts()
        else:
            return False
        return True

    def show_shortcuts(self):
        """Every keyboard shortcut in the window, in one place (Ctrl+?, or Settings)."""
        rows = [("Ctrl+?", _("This list")),
                ("Ctrl+Q, Ctrl+W", _("Close the window (the daemon keeps your lights going)")),
                ("Ctrl++, Ctrl+−", _("Make everything bigger or smaller")),
                ("Ctrl+0", _("Size back to automatic")),
                ("Tab, Shift+Tab", _("Move between controls")),
                ("Enter, Space", _("Press the button, pick the colour or open the strip in focus")),
                ("Menu, Shift+F10", _("A saved colour's right-click action")),
                ("Esc", _("Close a dialog or menu")),
                (_("Scroll, drag"), _("Layout: zoom, and move the map")),
                (_("Shift while turning"), _("Layout: turn freely instead of in 15° steps"))]
        d = dialogs.Dialog(self, _("Keyboard shortcuts"))
        d.body.append(label(_("Keyboard shortcuts"), ("title",)))
        grid = Gtk.Grid(column_spacing=24, row_spacing=8)
        for i, (keys, what) in enumerate(rows):
            k = label(keys, ("body", "mono"))
            k.add_css_class("keycap")
            grid.attach(k, 0, i, 1, 1)
            grid.attach(label(what, ("body",), wrap=True, chars=44), 1, i, 1, 1)
        d.body.append(grid)
        d.buttons(button(_("Close"), style="filled", cb=d.close))
        d.on_enter = d.close
        d.present()

    TIGHT_BELOW = 760
    FOLD_LAYOUT_BELOW = 960        # the Layout tab's side panel moves under the canvas

    def do_size_allocate(self, width, height, baseline):
        Gtk.ApplicationWindow.do_size_allocate(self, width, height, baseline)
        fold = width < self.FOLD_LAYOUT_BELOW if not self._layout_folded else width < self.FOLD_LAYOUT_BELOW + 60
        if fold != self._layout_folded:
            self._layout_folded = fold
            GLib.idle_add(lambda: (self._layout_tab.set_folded(fold), False)[1])
        tight = width < self.TIGHT_BELOW if not self._tight else width < self.TIGHT_BELOW + 60
        if tight != self._tight:
            self._tight = tight
            GLib.idle_add(lambda: (self._set_tight(tight), False)[1])
        # some room either side, so a window right at the edge doesn't flip back and forth
        narrow = width < ui_style.AUTO_COMPACT_BELOW if not self._narrow else width < ui_style.AUTO_COMPACT_BELOW + 60
        if narrow != self._narrow:
            self._narrow = narrow
            if self._ui_size() == "auto":
                GLib.idle_add(lambda: widgets.STYLE.set_scale(self._ui_scale()) and False)

    def pause(self, d: int):
        self._pause_n = max(0, self._pause_n + d)

    def palette(self):
        if self._palette is None:
            from iridia.palette import Palette
            self._palette = Palette()
        return self._palette

    def profiles(self):
        if self._profiles is None:
            from iridia.calibration import Profiles
            self._profiles = Profiles()
            try:
                self._profiles.ensure_default()
            except OSError:
                pass
        return self._profiles

    def pick_color(self, initial, title, on_done, sent_fn=None, raw=False, target=None):
        """Colour picker with live LED preview; the saved look comes back when it closes."""
        self.pause(1)
        sender = PreviewSender(raw=raw)
        extra = (_("Target"), lambda _h: target) if target else ((_("Sent to strip"), sent_fn) if sent_fn else None)

        exact_colors = [str(c).lower() for c in self._status.get("exact_colors", [])]
        h0 = (initial or "").lstrip("#").lower()
        state = {"picker": None}

        def done(h):
            sender.close()
            self.pause(-1)
            pk = state["picker"]
            if h:
                self.remember_color(h)
                if pk is not None and not raw:
                    want = bool(pk.exact)
                    if want != (h in exact_colors):
                        self._set_exact(h, want)
            on_done(h)

        def on_exact(v):
            sender.exact = v
            sender.send(sender._latest or h0)      # re-send so the strip shows the change now
        state["picker"] = _pick_color(self, initial, self._status.get("custom_colors", []), title, done,
                                      on_change=sender.send, extra=extra, recent=self.recent_colors(),
                                      on_save=self.save_color, exact=None if raw else (h0 in exact_colors),
                                      exact_colors=exact_colors, on_exact=on_exact)
        sender.exact = bool(state["picker"].exact)

    def _set_exact(self, h, on):
        """Mark a colour exact (LEDs show it as picked) or not, right away in the window too."""
        cur = [c for c in self._status.get("exact_colors", []) if c != h] + ([h] if on else [])
        self._status["exact_colors"] = cur
        widgets.set_exact_colors(cur)
        self.bg(lambda: self.client.set_color_exact(h, on),
                lambda r: self.toast(_('#{h} is shown exactly as picked').format(h=h) if on else
                                     _('#{h} follows color correction again').format(h=h)) if r.get("ok") else None)

    # ---- colours you used / saved
    def recent_colors(self):
        return [c for c in self.prefs.get("recent_colors", []) if isinstance(c, str) and len(c) == 6]

    def remember_color(self, h):
        h = h.lstrip("#").lower()
        rec = [h] + [c for c in self.recent_colors() if c != h]
        self.prefs["recent_colors"] = rec[:16]
        save_prefs(self.prefs)
        QuickColors.refresh_all()

    def saved_colors(self):
        return list(self._status.get("custom_colors", []))

    def save_color(self, h):
        """Keep a colour in your saved colors (the same list the Status and Devices tabs show)."""
        h = h.lstrip("#").lower()
        if h in self._status.get("custom_colors", []):
            self.toast(_('#{h} is already in your saved colors').format(h=h))
            return
        self._status.setdefault("custom_colors", []).append(h)
        QuickColors.refresh_all()
        self.bg(lambda: self.client.add_custom_color(h), lambda r: self.toast(_('Saved #{h}').format(h=h)))

    def count_leds(self, device, zone, current, on_done):
        dialogs.CountLedsDialog(self, self.client, device, zone, current, on_done)

    def rename_zone(self, device, zone, current, after=None):
        """One rename for a strip, used by the Devices and Layout tabs (stored in the daemon's config)."""
        def done(name):
            def finished(r):
                if not r.get("ok"):
                    dialogs.message(self, _("Rename"), r.get("error", _("Couldn't rename")), True)
                    return
                if after:
                    after(name)
                self._poll_once()
            self.bg(lambda: self.client.set_zone_name(device, zone, name), finished)
        dialogs.ask_text(self, _("Rename strip"),
                         (_('A name for {zone} on {device}.').format(zone=zone, device=device) if zone else _('A name for {device}.').format(device=device)) + ' ' + _('It shows on the Devices and Layout pages. Leave it empty to use the original name.'), current or "", done,
                         check=lambda t: None if len(t) <= 40 else _("Keep it under 40 characters."), ok_label=_("Rename"))

    def toast(self, text, action_label=None, action=None):
        self._snack.show(text, action_label, action)

    def bg(self, fn, done=None):
        dialogs.run_bg(fn, done)

    # ============================================================ layout
    def _build(self):
        hb = Gtk.HeaderBar()
        title = hbox(12)
        logo = Gtk.Image.new_from_file(assets.logo_png_path())
        logo.set_pixel_size(40)
        title.append(logo)
        title.append(label(_("Iridia"), ("app-title",)))
        hb.pack_start(title)
        self._app_title = title.get_last_child()
        hb.set_title_widget(Gtk.Box())
        # Our own minimize, maximize and close (Material icons), on the side and in the order the
        # desktop asks for (gtk-decoration-layout); Settings can hide them.
        hb.set_show_title_buttons(False)
        self._winbtns = self._window_buttons(hb)
        self._chip = Chip(_("Connecting…"))
        hb.pack_end(self._chip)
        self._spinner = LoadingIndicator(30)
        hb.pack_end(self._spinner)
        self._spinner.start()
        self.set_titlebar(hb)
        self._frozen = False

        overlay = Gtk.Overlay()
        root = hbox(0)
        # the side rail: the pages you use every day, then the ones you set up once
        rail = vbox(2)
        rail.add_css_class("rail")
        self._rail = rail
        # pages switch at once: a crossfade draws two whole pages every frame (four times the work, and
        # visible stutter on a slower GPU); the rail's own highlight fade says which page you picked
        self._stack = Gtk.Stack(vexpand=True, hexpand=True, transition_type=Gtk.StackTransitionType.NONE)
        self._stack.set_hhomogeneous(False)      # only the page on show sets how narrow the window can be
        self._tabs = {}
        self._rail_heads = []
        first = None
        pages_def = (("status", _("Home"), "home"), ("devices", _("Devices"), "developer_board"),
                     ("layout", _("Layout"), "polyline"), ("scenes", _("Scenes"), "sports_esports"),
                     ("canvas", _("Canvas"), "motion_photos_on"),
                     None,
                     ("notify", _("Notifications"), "bolt"), ("keybinds", _("Keybinds"), "keyboard"),
                     ("service", _("Service"), "build"), ("updates", _("Updates"), "download"),
                     "spacer",
                     ("settings", _("Settings"), "settings"))
        for item in pages_def:
            if item is None:
                head = label(_("Setup"), ("tiny", "faint"))
                head.add_css_class("rail-head")
                rail.append(head)
                self._rail_heads.append(head)
                continue
            if item == "spacer":
                rail.append(Gtk.Box(vexpand=True))
                continue
            key, text, ico = item
            b = Gtk.ToggleButton()
            glyph = icon(ico)
            if key in ("updates", "canvas"):
                # a small dot on the icon while there's a newer version, or while the canvas plays (shown in
                # the narrow rail too)
                ov = Gtk.Overlay()
                ov.set_child(glyph)
                dot = Gtk.Box(halign=Gtk.Align.END, valign=Gtk.Align.START)
                dot.add_css_class("badge-dot")
                dot.set_can_target(False)
                dot.set_visible(False)
                ov.add_overlay(dot)
                glyph = ov
                if key == "updates":
                    self._upd_dot = dot
                else:
                    self._canvas_dot = dot
            b.set_child(hbox(12, glyph, Gtk.Label(label=text, xalign=0.0)))
            b.set_tooltip_text(text)
            if first is None:
                first = b
            else:
                b.set_group(first)
            b.connect("toggled", self._tab_toggled, key)
            rail.append(b)
            self._tabs[key] = b
        self._tabs["favorites"] = self._tabs["status"]       # Favourites are on Home now
        root.append(rail)

        content = vbox(0, hexpand=True)
        for m in ("start", "end"):
            getattr(content, f"set_margin_{m}")(18)
        content.set_margin_bottom(10)
        self._layout_tab = LayoutTab(self)
        pages = {}
        for key in ("status", "devices", "layout", "notify", "scenes", "canvas", "keybinds", "settings", "service",
                    "updates"):
            if key == "layout":
                self._stack.add_named(self._layout_tab, key)
                continue
            sc, body = self._scroll_page()
            pages[key] = body
            if key == "notify":
                # Try it floats at the bottom right, in view wherever the page is scrolled to
                ov = Gtk.Overlay()
                ov.set_child(sc)
                fab = button(_("Try it"), "bolt", "filled", self._notify_try)
                fab.add_css_class("fab")
                fab.set_halign(Gtk.Align.END)
                fab.set_valign(Gtk.Align.END)
                fab.set_margin_end(28)
                fab.set_margin_bottom(20)
                ov.add_overlay(fab)
                body.set_margin_bottom(84)          # room to scroll the last setting out from under it
                self._stack.add_named(ov, key)
                continue
            self._stack.add_named(sc, key)
        # set-up pages: their groups are plain sections with a line between, not boxes (boxes are for
        # things you act on: strips, favourites, scenes)
        for key in ("settings", "service", "updates", "notify", "keybinds"):
            pages[key].add_css_class("plain-page")
        self._status_page, self._devices_page = pages["status"], pages["devices"]
        self._settings_page, self._service_page = pages["settings"], pages["service"]
        self._updates_page = pages["updates"]
        self._notify_page = pages["notify"]
        self._keybinds = KeybindsPage(self, pages["keybinds"])
        from iridia.ui.scenes_tab import ScenesPage
        self._scenes = ScenesPage(self, pages["scenes"])
        from iridia.ui.canvas_tab import CanvasPage
        self._canvas = CanvasPage(self, pages["canvas"])
        content.append(self._stack)
        root.append(content)

        overlay.set_child(root)
        self._snack = Snackbar()
        overlay.add_overlay(self._snack)
        self.notice = Notice()
        overlay.add_overlay(self.notice)
        self.set_child(overlay)

        self._build_status()
        self._build_devices()
        self._build_settings()
        self._build_notify_settings(self._notify_page)
        self._build_service()
        self._build_updates()
        self._tabs["status"].set_active(True)
        self._install_shortcuts()

    def _install_shortcuts(self):
        """Ctrl+Q and Ctrl+W close the window, the same as its close button."""
        app = self.get_application()
        if app is None or app.lookup_action("quit") is not None:
            return
        act = Gio.SimpleAction.new("quit", None)
        act.connect("activate", lambda *_a: self.close())
        app.add_action(act)
        app.set_accels_for_action("app.quit", ["<Control>q", "<Control>w"])

    def _window_buttons(self, hb):
        """Minimize, maximize and close as Material icons, laid out like the desktop's own buttons."""
        layout = ""
        settings = Gtk.Settings.get_default()
        if settings is not None:
            layout = settings.get_property("gtk-decoration-layout") or ""
        left, _sep, right = layout.partition(":")
        known = ("minimize", "maximize", "close")
        on_left = [b for b in left.split(",") if b in known]
        order = on_left or [b for b in right.split(",") if b in known] or list(known)
        box = hbox(2)
        box.add_css_class("winctl")
        box.set_valign(Gtk.Align.CENTER)
        acts = {"minimize": ("minimize", _("Minimize"), self.minimize),
                "maximize": ("crop_square", _("Maximize"),
                             lambda: self.unmaximize() if self.is_maximized() else self.maximize()),
                "close": ("close", _("Close"), self.close)}
        for name in order:
            ico, tip, cb = acts[name]
            b = button(icon_name=ico, style="text", cb=cb, tooltip=tip)
            b.add_css_class(name)
            box.append(b)
            if name == "maximize":
                self._max_btn = b
        self.connect("notify::maximized", lambda *_a: self._max_icon())
        (hb.pack_start if on_left else hb.pack_end)(box)
        box.set_visible(self._want_window_buttons())
        return box

    def _want_window_buttons(self) -> bool:
        """Shown unless Settings says otherwise; by default not on a tiling compositor, where windows
        aren't minimized or maximized and the compositor closes them."""
        if "window_buttons" in self.prefs:
            return bool(self.prefs["window_buttons"])
        tiling = any(os.environ.get(v) for v in ("HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK", "NIRI_SOCKET", "I3SOCK")) \
            or any(d in (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower().split(":")
                   for d in ("hyprland", "sway", "niri", "i3", "river"))
        return not tiling

    def _max_icon(self):
        b = getattr(self, "_max_btn", None)
        if b is not None:
            m = self.is_maximized()
            b.get_child().set_label(fonts.codepoint("filter_none" if m else "crop_square"))
            b.set_tooltip_text(_("Restore") if m else _("Maximize"))

    def _set_window_buttons(self, on):
        self.prefs["window_buttons"] = on
        save_prefs(self.prefs)
        self._winbtns.set_visible(on)

    def _scroll_page(self):
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        body = vbox(8)
        body.set_margin_end(10)
        body.set_margin_bottom(16)
        sc.set_child(body)
        return sc, body

    def _tab_toggled(self, b, key):
        if not b.get_active():
            return
        self._stack.set_visible_child_name(key)
        self._layout_tab.set_visible_tab(key == "layout")
        # the new page fades in (only it, so the cost is one page, not the two a crossfade draws);
        # no overshoot on a fade, and nothing at all with reduced motion
        page = self._stack.get_visible_child()
        if page is not None and widgets.motion():
            page.set_opacity(0.0)
            if getattr(self, "_page_fade", None) is None:
                self._page_fade = {}
            anim = self._page_fade.get(key)
            if anim is None:
                anim = self._page_fade[key] = Animator(page, lambda p, w=page: w.set_opacity(1 - (1 - p) ** 3))
            anim.run(150)

    def _set_tight(self, tight):
        """Below TIGHT_BELOW pixels: the rail shows only icons, and buttons drop their words (the words
        become tooltips)."""
        def words(btn, show):
            box = btn.get_child()
            c = box.get_first_child() if isinstance(box, Gtk.Box) else None
            while c is not None:
                if isinstance(c, Gtk.Label) and not c.has_css_class("icon"):
                    c.set_visible(show)
                    if not btn.get_tooltip_text():
                        btn.set_tooltip_text(c.get_label())
                c = c.get_next_sibling()
        for b in set(self._tabs.values()) | {self._freeze_btn} | set(self.favorites.head_buttons):
            words(b, not tight)
        for h in self._rail_heads:
            h.set_visible(not tight)
        (self._rail.add_css_class if tight else self._rail.remove_css_class)("tight")
        self._app_title.set_visible(not tight)

    def _xdg_open(self, path):
        path = os.path.expanduser(path)
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), None)
            return
        except GLib.Error:
            pass
        try:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.toast(_("Couldn't open a file manager. The folder is {path}").format(path=path))

    # ============================================================ status tab
    def _build_status(self):
        """Home: the backlight (what your lights show, the wallpaper's colours), more colours on demand,
        then your Favourites."""
        from iridia.ui.home import Hero
        p = self._status_page
        self._canvas_banners = []
        self._hero = Hero(self)
        self._hero.set_margin_top(6)
        p.append(self._hero)
        more = Gtk.Expander(label=_("Saved colours and colour correction"))
        more.add_css_class("plain-expander")
        more.set_margin_start(6)
        box = vbox(10)
        box.set_margin_top(10)
        self._custom_flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=12,
                                        column_spacing=6, halign=Gtk.Align.START)
        box.append(self._custom_flow)
        self._choice_lbl = label("", ("small", "dim"))
        box.append(self._choice_lbl)
        btns = hbox(8)
        btns.append(button(_("Pick a colour…"), "colorize", "tonal small", self._pick_custom_color))
        btns.append(button(_("Forget picks for this wallpaper"), "history", "text small",
                           lambda: self._set_color_choice(clear=True)))
        btns.append(button(_("Forget picks for all wallpapers"), "delete", "text small", self._forget_all_picks))
        box.append(btns)
        self._corr_exp = Gtk.Expander(label=_("Colour correction preview"))
        self._corr_exp.add_css_class("plain-expander")
        self._corr_box = vbox(6)
        self._corr_exp.set_child(self._corr_box)
        box.append(self._corr_exp)
        more.set_child(box)
        p.append(more)

        from iridia.ui.favorites_tab import FavoritesPage
        fav = vbox(8)
        fav.set_margin_top(18)
        p.append(fav)
        self.favorites = FavoritesPage(self, fav)

    def _build_diagnostics(self, p):
        """What the daemon is doing, line by line (the old Status tab's list), for when something's off."""
        p.append(section(_("What the daemon sees")))
        grid = Gtk.Grid(column_spacing=24, row_spacing=8)
        grid.set_margin_start(4)
        self._rows = {}
        for i, (key, text, ico) in enumerate([("wallpaper", _("Wallpaper"), "wallpaper"), ("dominant", _("Main color"), "palette"),
                                              ("openrgb", "OpenRGB", "cable"), ("ddc", _("Monitor sync (DDC)"), "monitor"),
                                              ("mode", _("Color correction"), "tune"), ("freeze", _("Wallpaper colors"), "ac_unit"),
                                              ("night", _("Night mode"), "bedtime"), ("lights", _("Lights"), "lightbulb"),
                                              ("backend", _("Extraction backend"), "auto_awesome")]):
            grid.attach(icon(ico, classes=("dim",)), 0, i, 1, 1)
            grid.attach(label(text, ("body", "dim")), 1, i, 1, 1)
            v = label("-", ("body",), ellipsize=True)
            v.set_hexpand(True)
            grid.attach(v, 2, i, 1, 1)
            self._rows[key] = v
        p.append(grid)
        files = hbox(8)
        files.set_margin_top(6)
        files.append(button(_("Open config folder"), "folder_open", "tonal small",
                            lambda: self._xdg_open("~/.config/iridia")))
        files.append(button(_("Open log folder"), "description", "tonal small",
                            lambda: self._xdg_open("~/.local/share/iridia")))
        p.append(files)

    @staticmethod
    def _all_zone_cfgs(devices):
        out = []
        for dc in devices.values():
            zones = dc.get("zones", {})
            out.extend(zones.values() if zones else [dc])
        return out

    @staticmethod
    def _everything_choice(devices):
        entries = {tuple(z.get("pattern_colors", [0])) for z in IridiaWindow._all_zone_cfgs(devices)}
        if len(entries) == 1:
            e = next(iter(entries))
            if len(e) == 1:
                return {"index": e[0]} if isinstance(e[0], int) else {"hex": str(e[0]).lstrip("#").lower()}
        return None

    def _render_swatches(self, colors, choice, custom):
        widgets.clear(self._custom_flow)
        self._custom_flow.set_min_children_per_line(max(1, min(10, len(custom) + 1)))
        self._hero.set_swatches(colors, choice)
        for c in custom:
            self._custom_flow.append(Swatch(c, 46, bool(choice) and choice.get("hex") == c,
                                            on_click=lambda c=c: self._set_color_choice(hex_color=c),
                                            on_right=lambda c=c: self._delete_custom(c),
                                            tooltip=_('#{c}  (right-click to delete)').format(c=c)))
        if choice and "hex" in choice and choice["hex"] not in custom:
            self._custom_flow.append(Swatch(choice["hex"], 46, True))
        if not custom and not (choice and "hex" in choice):
            self._custom_flow.append(label(_("None yet. Pick one with “Custom color…” below."),
                                           ("small", "faint")))
        if not choice:
            t = _("Your zones use different colors (see the Devices page)")
        elif "hex" in choice:
            t = _("All zones use #{hex}").format(hex=choice['hex'])
        else:
            t = _("All zones use wallpaper color {n}").format(n=choice.get('index', 0) + 1)
        self._choice_lbl.set_label(t)

    def _render_correction(self, corr):
        key = repr(corr)
        if key == getattr(self, "_corr_key", None):
            return
        self._corr_key = key
        c = self._corr_box.get_first_child()
        while c:
            n = c.get_next_sibling()
            self._corr_box.remove(c)
            c = n
        mode = corr.get("mode", "full")
        note = {"palette": _("Palette is on. Top: the wallpaper color. Bottom: the closest palette color your LEDs show."),
                "calibrated": _("Calibrated ({profile}). Top: the wallpaper color. Bottom: the color sent to the "
                                "strip so it looks right.").format(profile=corr.get('profile', '')),
                "mixed": _("Zones use different corrections, so this shows the colors as they are.")}.get(
            mode, _("Color correction is off, so the strip gets the wallpaper colors as they are."))
        self._corr_box.append(label(note, ("small", "dim"), wrap=True))
        row = hbox(8)
        for m in corr.get("items", []):
            col = vbox(2)
            col.append(Swatch(m["from"], 30, on_click=lambda h=m["from"]: self._set_color_choice(hex_color=h)))
            col.append(Swatch(m["to"], 44))
            col.append(label(m.get("name") or f"#{m['to']}", ("tiny", "faint"), xalign=0.5))
            row.append(col)
        self._corr_box.append(row)

    def _set_color_choice(self, index=None, hex_color=None, clear=False, save=False):
        def work():
            if clear:
                r = self.client.clear_wallpaper_color()
            else:
                r = self.client.set_wallpaper_color(index=index, hex_color=hex_color)
                if r.get("ok") and hex_color and save:
                    self.client.add_custom_color(hex_color)
            if r.get("ok"):
                r["_status"] = self.client.status()
            return r

        def done(r):
            if not r.get("ok"):
                dialogs.message(self, _("Color"), r.get("error", "failed"), error=True)
                return
            self._status = r["_status"]
            self._update_ui()
            if clear:
                self.toast(_("Saved colors for this wallpaper were reset."))
        self.bg(work, done)

    def _pick_custom_color(self):
        ch = self._everything_choice(self._status.get("device_configs", {}))
        cols = self._status.get("extracted_colors") or ["ff8800"]
        cur = (ch.get("hex") if ch else None) or cols[0]
        self.pick_color(cur, _("Color for this wallpaper"),
                        lambda h: h and self._set_color_choice(hex_color=h, save=True))

    def _delete_custom(self, h):
        self.bg(lambda: (self.client.remove_custom_color(h), self.client.status())[1],
                lambda st: (setattr(self, "_status", st), self._update_ui(),
                            self.toast(_('Deleted #{h} from your saved colors.').format(h=h))))

    # ============================================================ devices tab
    def _build_devices(self):
        self._dev_box = self._devices_page
        self._dev_banner = self._canvas_banner()
        self._dev_box.append(self._dev_banner)
        from iridia.ui.netlights_card import NetLightsCard
        self._net_card = NetLightsCard(self)     # kept across rebuilds: appended last each time

    def _canvas_banner(self):
        """A strip across the top of Home and Devices while the canvas plays, so you know why the lights
        aren't following their own looks."""
        text = label("", ("body",), wrap=True)
        text.set_hexpand(True)
        row = hbox(12, icon("motion_photos_on"), text,
                   button(_("Stop"), "stop", "tonal small", lambda: self.bg(lambda: self.client.set_canvas(enabled=False))),
                   button(_("Open Canvas"), "motion_photos_on", "text small", lambda: self._tabs["canvas"].set_active(True)))
        box = card()
        box.append(row)
        box.set_visible(False)
        box.text = text
        self._canvas_banners.append(box)
        return box

    def _canvas_indicator(self, st):
        cv = st.get("canvas") or {}
        live = [x for x in cv.get("layers", []) if x.get("running") and not x.get("hidden")]
        on = bool(cv.get("enabled")) and bool(live)
        names = {i["id"]: i["name"] for i in cv.get("library", [])} | {s: canvas.screen_name(s) for s in canvas.SCREENS}
        shown = ", ".join(dict.fromkeys(names.get(x["item"], "?") for x in live))
        for b in self._canvas_banners:
            b.set_visible(on)
            b.text.set_label(_("Canvas is on: {names} is playing over your strips, so the ones it covers aren't "
                               "following their own look.").format(names=shown))
        self._canvas_dot.set_visible(on)
        self._hero.set_presets(cv.get("presets", []), cv.get("preset", ""), bool(cv.get("enabled")))
        if self._hero.mini not in self._canvas.watch:           # Home's picture and the Layout tab follow the canvas too
            self._canvas.watch += [self._hero.mini, self._layout_tab.cv]
            self._canvas.sinks.append(self._layout_tab.set_canvas_colors)
            self._canvas.home_sinks.append(self._hero.mini.set_dots)
        self._tabs["canvas"].set_tooltip_text(_("Canvas: playing") if on else _("Canvas"))

    def _clear(self, box):
        c = box.get_first_child()
        while c:
            n = c.get_next_sibling()
            box.remove(c)
            c = n
        if box is getattr(self, "_dev_box", None):
            box.append(self._dev_banner)

    def _show_daemon_down(self):
        if self._down:
            return
        self._down = True
        self._clear(self._dev_box)
        self._zone_cards, self._global_card, self._last_device_keys = {}, None, None
        b = vbox(10)
        b.set_margin_top(60)
        b.set_halign(Gtk.Align.CENTER)
        li = LoadingIndicator(64)
        li.start()
        b.append(li)
        b.append(label(_("The daemon isn't running."), ("title",), xalign=0.5))
        b.append(label(_("Your devices show up here once it runs. Start it here or from the Service page."),
                       ("small", "dim"), xalign=0.5))
        st = button(_("Start daemon"), "play_arrow", "filled", self._daemon_start)
        st.set_halign(Gtk.Align.CENTER)
        b.append(st)
        self._dev_box.append(b)

    def _device_keys(self, devices):
        keys = []
        for d, dc in devices.items():
            zones = dc.get("zones", {})
            keys += ([(d, z, bool((zc or {}).get("hidden"))) for z, zc in zones.items()] if zones
                     else [(d, "", bool(dc.get("hidden")))])
            keys.append((d, "\0ignored", bool(dc.get("ignored"))))
        return tuple(keys)

    def _ignore_device(self, device, ignored):
        serial.send(lambda: self.client.set_device_ignored(device, ignored))
        if ignored:
            self.toast(_("{device} is ignored: Iridia sends it nothing. It waits under Ignored devices.")
                       .format(device=device), _("Undo"), lambda: self._ignore_device(device, False))

    def _device_head(self, d, sub, seg, key):
        """A device's heading, with an arrow that folds its strips away."""
        head = section(d, sub, 14)
        head.get_first_child().remove_css_class("title")
        head.get_first_child().add_css_class("heading")
        head.set_hexpand(True)
        shut = key in self._dev_folded
        seg.set_visible(not shut)
        btn = Gtk.Button()
        btn.add_css_class("flat-menu")
        btn.set_valign(Gtk.Align.END)
        ic = icon("chevron_right" if shut else "expand_more")
        btn.set_child(ic)
        btn.set_tooltip_text(_("Show or fold this device's strips"))

        def toggle(_b):
            fold = seg.get_visible()
            seg.set_visible(not fold)
            (self._dev_folded.add if fold else self._dev_folded.discard)(key)
            ic.set_label(fonts.codepoint("chevron_right" if fold else "expand_more"))
        btn.connect("clicked", toggle)
        return hbox(4, head, btn)

    def _rebuild_devices(self, devices, extracted, custom):
        expanded = {k: c.expanded for k, c in self._zone_cards.items()}
        if self._global_card is not None:
            expanded["*"] = self._global_card.expanded
        self._clear(self._dev_box)
        self._zone_cards, self._global_card = {}, None
        if not devices:
            b = vbox(6)
            b.set_margin_top(50)
            b.append(label(_("No devices configured."), ("title",), xalign=0.5))
            b.append(label(_("Devices appear here once OpenRGB reports them. Start OpenRGB's SDK server (SDK Server "
                           "tab, Start Server) and make sure it lists your devices."), ("small", "dim"), xalign=0.5,
                           wrap=True))
            self._dev_box.append(b)
            self._dev_box.append(self._net_card.widget)
            return
        cfgs = self._all_zone_cfgs(devices)
        merged, mixed = merge_zone_cfgs(cfgs)
        head = section(_("Devices"), None, 4)
        head.set_tooltip_text(ngettext('Everything changes {n} strip at once.', 'Everything changes all {n} strips at once.',
                                       len(cfgs)).format(n=len(cfgs)))
        self._dev_box.append(head)
        self._guess_card = card(spacing=6)
        self._guess_card.add_css_class("guess-note")
        self._guess_lbl = label("", ("body",), wrap=True)
        self._guess_card.append(hbox(12, icon("straighten", classes=("warn-text",)), self._guess_lbl))
        self._guess_card.set_margin_bottom(12)
        self._dev_box.append(self._guess_card)
        self._show_guessed(devices)
        self._global_card = ZoneCard(self, "*", "*", merged, extracted, custom, GlobalClient(self.client),
                                     global_mode=True, expanded=expanded.get("*", False), title=_("Everything"))
        self._global_card.sync_from_status(merged, extracted, custom, mixed)
        if getattr(self, "_ddc_menu", None):
            self._global_card.set_monitors(*self._ddc_menu)
        self._global_card.add_css_class("seg-first")
        self._global_card.add_css_class("seg-last")
        self._dev_box.append(self._global_card)
        hidden_box = vbox(10)
        ignored_box = vbox(6)
        n_hidden = n_ignored = 0
        for d, dc in devices.items():
            if dc.get("ignored"):
                n_ignored += 1
                nm = label(d, ("body",))
                nm.set_hexpand(True)
                ignored_box.append(hbox(8, nm,
                                        button(_("Use again"), "visibility", "tonal small",
                                               lambda d=d: self._ignore_device(d, False))))
                continue
            sub = None if dc.get("enabled", True) else _("Disabled")
            if dc.get("net"):
                brand = {"wiz": "WiZ", "govee": "Govee"}.get(dc["net"], dc["net"])
                sub = _("Network light ({brand})").format(brand=brand) + ("" if sub is None else ", " + sub.lower())
            zones = dc.get("zones", {})
            items = list(zones.items()) if zones else [("", dc)]
            # strips you hid (a channel with nothing plugged in, say) go to Hidden at the bottom
            shown = [(z, zc) for z, zc in items if not (zc or {}).get("hidden")]
            gone = [(z, zc) for z, zc in items if (zc or {}).get("hidden")]
            for box, group in ((self._dev_box, shown), (hidden_box, gone)):
                if not group:
                    continue
                # a device of several strips gets a heading; a one-light device is just its row
                seg = vbox(2)       # a device's strips are one group: rows 2px apart, the group's ends rounded
                if zones:
                    box.append(self._device_head(d, sub, seg, f"{d}|{'h' if box is hidden_box else 's'}"))
                else:
                    box.append(Gtk.Box(height_request=4))
                box.append(seg)
                for pos, (z, zc) in enumerate(group):
                    key = f"{d}|{z}"
                    cardw = ZoneCard(self, d, z or d, zc, extracted, custom, self.client,
                                     expanded=expanded.get(key, False), kind=None if zones else sub)
                    cardw.zone_name = z
                    if pos == 0:
                        cardw.add_css_class("seg-first")
                    if pos == len(group) - 1:
                        cardw.add_css_class("seg-last")
                    if box is hidden_box:
                        cardw.set_opacity(0.7)
                        n_hidden += 1
                    seg.append(cardw)
                    self._zone_cards[key] = cardw
        if n_hidden:
            exp = Gtk.Expander(label=ngettext("Hidden ({n})", "Hidden ({n})", n_hidden).format(n=n_hidden),
                               expanded=getattr(self, "_hidden_open", False))
            exp.connect("notify::expanded", lambda e, _p: setattr(self, "_hidden_open", e.get_expanded()))
            exp.set_margin_top(18)
            hint = label(_("Strips you hid: a channel with nothing plugged in, say. They keep their settings and "
                           "are left out of lists elsewhere. Its ⋮ menu shows it again."), ("small", "dim"),
                         wrap=True)
            exp.set_child(vbox(10, hint, hidden_box))
            self._dev_box.append(exp)
        if n_ignored:
            ign = Gtk.Expander(label=ngettext("Ignored device ({n})", "Ignored devices ({n})", n_ignored)
                               .format(n=n_ignored), expanded=getattr(self, "_ignored_open", False))
            ign.connect("notify::expanded", lambda e, _p: setattr(self, "_ignored_open", e.get_expanded()))
            ign.set_margin_top(18)
            hint = label(_("Devices Iridia leaves alone: nothing is sent to them, they are not reported missing "
                           "and they stay out of lists elsewhere. Their settings are kept."), ("small", "dim"),
                         wrap=True)
            ign.set_child(vbox(10, hint, ignored_box))
            self._dev_box.append(ign)
        self._dev_box.append(self._net_card.widget)

    def _apply_hw(self, hw):
        """Hints from what OpenRGB reports (unsized zones, single-colour devices) on the zone cards."""
        for d in hw:
            if d.get("net"):
                continue                    # a network light: one colour by nature, nothing to explain
            single = bool(d.get("single_color"))
            zones = d.get("zones") or []
            sizes = {z.get("name", ""): z.get("led_count") for z in zones} if zones else {"": d.get("led_count")}
            for z, n in sizes.items():
                self._hw_sizes[(d.get("name"), z)] = int(n or 0)
            for z, n in sizes.items():
                c = self._zone_cards.get(f"{d.get('name')}|{z}")
                if c is not None:
                    c.set_hw(n, single)

    def _show_guessed(self, devices):
        """Strips OpenRGB gave no size for got one from Iridia: say so until each is counted."""
        names = []
        for d, dc in devices.items():
            zones = dc.get("zones") or {}
            for z, zc in (zones.items() if zones else [("", dc)]):
                if isinstance(zc, dict) and zc.get("size_guessed") and zc.get("enabled", True) \
                        and not zc.get("hidden"):
                    names.append((zc.get("display_name") or z or d, zc.get("led_count", 0)))
        card_ = getattr(self, "_guess_card", None)
        if card_ is None:
            return
        card_.set_visible(bool(names))
        if names and len({c for _n, c in names}) > 1:
            # guesses differ (a header that takes fewer, or more): each strip with its own number
            t = _("These strips got an LED count from Iridia, because OpenRGB didn't say how many they have: "
                  "{strips}. If one isn't lit to the end, or a strip is shorter, open its card and click Count "
                  "LEDs to set the real number.").format(
                strips=", ".join(_("{name} ({n} LEDs)").format(name=nm, n=c) for nm, c in names))
            if t != self._guess_lbl.get_label():
                self._guess_lbl.set_label(t)
        elif names:
            t = ngettext(
                "{names} is set to {n} LEDs, because OpenRGB didn't say how many it has. If it isn't lit to the "
                "end, or the strip is shorter, open its card and click Count LEDs to set the real number.",
                "{names} are set to {n} LEDs each, because OpenRGB didn't say how many they have. If one isn't "
                "lit to the end, or a strip is shorter, open its card and click Count LEDs to set the real number.",
                len(names)).format(names=", ".join(n for n, _c in names), n=max(c for _n, c in names))
            if t != self._guess_lbl.get_label():
                self._guess_lbl.set_label(t)

    def _sync_devices(self, devices, extracted, custom):
        self._show_guessed(devices)
        if self._global_card is not None:
            merged, mixed = merge_zone_cfgs(self._all_zone_cfgs(devices))
            self._global_card.sync_from_status(merged, extracted, custom, mixed)
        for d, dc in devices.items():
            zones = dc.get("zones", {})
            for z, zc in (zones.items() if zones else [("", dc)]):
                c = self._zone_cards.get(f"{d}|{z}")
                if c is not None:
                    c.sync_from_status(zc, extracted, custom)

    def _sync_animation_settings(self, st):
        a = st.get("animations")
        if not a or not hasattr(self, "_anim_sw"):
            return
        self._anim_sw.set_value(bool(a.get("enabled", True)))
        self._fps.set_active(str(a.get("fps", 30)))
        self._anim_night_pause.set_value(bool(a.get("night_pause", False)))
        self._anim_night_slow.set_value(bool(a.get("night_slow", False)))

    def _build_animation_settings(self, p):
        p.append(section(_("Animations"), _("Animated effects are picked per zone on the Devices page.")))
        c = card()
        a = self.config.get("animations", {}) or {}
        row, self._anim_sw = switch_row(_("Run animations"), bool(a.get("enabled", True)),
                                        lambda v: self.bg(lambda: self.client.animations(enabled=v)))
        c.append(row)
        c.append(label(_("Off: animated zones show their first color, still."), ("small", "faint")))
        r = hbox(10)
        r.append(label(_("Frame rate"), ("body", "dim")))
        self._fps = Group([("15", "15"), ("30", "30"), ("60", "60")], str(a.get("fps", 30)),
                          lambda v: self.bg(lambda: self.client.animations(fps=int(v))))
        r.append(self._fps)
        r.append(label(_("frames per second"), ("body", "dim")))
        c.append(r)
        c.append(label(_("30 looks smooth on most strips. A device that can't keep up gets a lower rate by itself."),
                       ("small", "faint"), wrap=True))
        row, self._anim_night_pause = switch_row(_("Pause animations during night mode"),
                                                 bool(a.get("night_pause", False)),
                                                 lambda v: self.bg(lambda: self.client.animations(night_pause=v)))
        c.append(row)
        row, self._anim_night_slow = switch_row(_("Slow animations during night mode"), bool(a.get("night_slow", False)),
                                                lambda v: self.bg(lambda: self.client.animations(night_slow=v)))
        c.append(row)
        p.append(c)

    # ============================================================ settings tab
    def _build_settings(self):
        p = self._settings_page
        # appearance
        p.append(section(_("Appearance"), None, 10))
        c = card()
        r = hbox(10)
        r.append(label(_("Font"), ("body", "dim")))
        fams = [_("Google Sans Flex (built in)"), _("System font")]
        try:
            fams += sorted({f.get_name() for f in self.get_pango_context().list_families()} - {fonts.TEXT_FAMILY,
                                                                                               fonts.ICON_FAMILY})
        except Exception:
            pass
        cur_font = self.prefs.get("font", "")
        cur_label = _("System font") if cur_font == "system" else (cur_font or _("Google Sans Flex (built in)"))
        r.append(Dropdown(fams, cur_label, self._set_font))
        c.append(r)
        r = hbox(10)
        r.append(label(_("Size"), ("body", "dim")))
        sizes = self._size_labels()
        self._size_dd = Dropdown(list(sizes.values()), sizes[self._ui_size()],
                                 lambda v: self._apply_ui_size(next(k for k, n in sizes.items() if n == v)))
        r.append(self._size_dd)
        c.append(r)
        c.append(label(_("Automatic is Compact in a narrow window. Ctrl+minus and Ctrl+plus change it, "
                         "Ctrl+0 goes back to Automatic."), ("small", "faint")))
        row, _u = switch_row(_("Window buttons"), self._want_window_buttons(),
                             self._set_window_buttons)
        c.append(row)
        c.append(label(_("Minimize, maximize and close at the top. Off: use your desktop's own keys or menu."),
                       ("small", "faint")))
        r = hbox(10)
        # Never translated, so this row can be found again from any language.
        r.append(icon("language", classes=("dim",)))
        r.append(label("Language", ("body", "dim")))
        self._langs = list(i18n.available().items())
        names = dict(self._langs)
        cur_lang = self.prefs.get("language", "") or i18n.DEFAULT
        r.append(Dropdown([n for _c, n in self._langs], names.get(cur_lang, names.get(i18n.DEFAULT, "")),
                          self._set_language))
        c.append(r)
        row, _u = switch_row(_("Reduce motion"), bool(self.prefs.get("reduce_motion", False)), self._set_reduce_motion)
        c.append(row)
        c.append(label(_("Turns off shape morphs, sliding panels and the color cross-fade."), ("small", "faint")))
        kb = button(_("Keyboard shortcuts"), "keyboard", "tonal small", self.show_shortcuts)
        kb.set_halign(Gtk.Align.START)
        c.append(kb)
        p.append(c)

        self._build_monitor_settings(p)

        # night + sleep
        p.append(section(_("Night mode and sleep"), _("Dim the LEDs at night, and turn them off while the PC sleeps.")))
        c = card()
        night = self.config.get("night", {}) or {}
        row, self._night_sw = switch_row(_("Night mode"), bool(night.get("enabled", False)), lambda v: self._save_night())
        c.append(row)
        nr = hbox(10)
        self._night_start = Gtk.Entry(text=night.get("start", "23:00"), width_chars=6, max_width_chars=6,
                                      hexpand=False)
        self._night_end = Gtk.Entry(text=night.get("end", "07:00"), width_chars=6, max_width_chars=6, hexpand=False)
        for lbl_text, e in ((_("From"), self._night_start), (_("to"), self._night_end)):
            nr.append(label(lbl_text, ("body", "dim")))
            nr.append(e)
            e.connect("activate", lambda *_a: self._save_night())
            fc = Gtk.EventControllerFocus()
            fc.connect("leave", lambda *_a: self._save_night())
            e.add_controller(fc)
        nr.append(label(_("brightness at most"), ("body", "dim")))
        self._night_cap = Spin(0, 100, int(night.get("cap", 20)), lambda v: self._save_night())
        nr.append(self._night_cap)
        nr.append(label("%", ("body", "dim")))
        c.append(nr)
        self._night_msg = label(_("Times are 24 hour, like 23:00. The window can cross midnight."), ("small", "faint"))
        c.append(self._night_msg)
        row, self._sleep_sw = switch_row(_("Turn the LEDs off while the PC sleeps"),
                                         bool(self.config.get("sleep.lights_off", True)),
                                         lambda v: self.bg(lambda: self.client.set_sleep(v)))
        c.append(row)
        p.append(c)
        self._build_session_settings(p)
        p.append(section(_("Notifications")))
        c = card()
        r = hbox(10, label(_("Flashing LEDs for desktop notifications has its own page now."), ("body", "dim"),
                           wrap=True))
        r.get_first_child().set_hexpand(True)
        r.append(button(_("Open"), "bolt", "tonal small", self.open_notify_settings))
        c.append(r)
        p.append(c)
        self._build_animation_settings(p)

        # setups
        p.append(section(_("Setups and backups"),
                         _("Save everything (devices, zones, layout, night mode, calibration, your colors for each "
                         "wallpaper and your saved colors) under a name, and load it again later.")))
        c = card()
        r1 = hbox(10)
        r1.append(label(_("Setup"), ("body", "dim")))
        self._setup_dd = Dropdown([], None, placeholder=_("No setups yet"))
        r1.append(self._setup_dd)
        c.append(r1)
        r2 = wrap_row(6)
        for text, ico, cb, style in ((_("Save current as…"), "save", self._setup_save, "filled"),
                                     (_("Load"), "upload", self._setup_load, "tonal"),
                                     (_("Rename"), "edit", self._setup_rename, "tonal"),
                                     (_("Export"), "download", self._setup_export, "tonal"),
                                     (_("Import"), "upload", self._setup_import, "tonal"),
                                     (_("Delete"), "delete", self._setup_delete, "danger")):
            r2.append(button(text, ico, f"{style} small", cb))
        c.append(r2)
        r3 = hbox(10)
        r3.append(label(_("Automatic backups"), ("body", "dim")))
        self._backup_dd = Dropdown([], None, placeholder=_("No backups yet"))
        r3.append(self._backup_dd)
        r3.append(button(_("Restore"), "settings_backup_restore", "tonal small", self._setup_restore_backup))
        c.append(r3)
        c.append(label(_("Loading a setup first saves what you have now as an automatic backup, so you can always go "
                       "back."), ("small", "faint"), wrap=True))
        p.append(c)
        GLib.timeout_add(1200, lambda: (self._setup_refresh(), False)[1])

        # calibration
        p.append(section(_("Color calibration"), _("Profiles that correct colors for your kind of LED strip. Pick one per "
                                              "zone with Color correction: Calibrated on the Devices page.")))
        c = card()
        r = hbox(10)
        r.append(label(_("Profile"), ("body", "dim")))
        self._cal_dd = Dropdown(self.profiles().list(), DEFAULT_NAME)
        r.append(self._cal_dd)
        c.append(r)
        r = hbox(6)
        r.append(button(_("Edit"), "edit", "filled small", self._cal_edit))
        r.append(button(_("Add"), "add", "tonal small", self._cal_add))
        r.append(button(_("Import"), "upload", "tonal small", self._cal_import))
        r.append(button(_("Export"), "download", "tonal small", self._cal_export))
        r.append(button(_("Delete"), "delete", "danger small", self._cal_delete))
        c.append(r)
        p.append(c)

        # extraction
        p.append(section(_("Color extraction"), _("How Iridia picks colors from your wallpaper.")))
        c = card()
        cur = self.config.get("color.backend", "auto")
        cur = "auto" if cur == "caelestia" else cur
        group = None
        for val, desc in (("auto", _("Automatic (recommended): Caelestia's own colors if Caelestia set the wallpaper, "
                                     "otherwise Material, otherwise Pillow")),
                          ("material", _("Material: prominent colors from the image (needs material-color-utilities)")),
                          ("pillow", _("Pillow: median-cut dominant colors, no extra dependencies"))):
            cb = Gtk.CheckButton(label=desc, active=cur == val)
            if isinstance(cb.get_last_child(), Gtk.Label):
                cb.get_last_child().set_wrap(True)          # long text mustn't make the window wide
            if group is None:
                group = cb
            else:
                cb.set_group(group)
            cb.connect("toggled", lambda b, v=val: b.get_active() and self._on_backend(v))
            c.append(cb)
        r = hbox(8)
        r.append(button(_("Reset wallpaper detection cache"), "refresh", "tonal small", self._reset_detection))
        r.append(button(_("Forget all saved wallpaper colors"), "delete", "tonal small", self._forget_all_picks))
        c.append(r)
        c.append(label(_("Once a way of finding your wallpaper works, Iridia remembers it instead of trying every "
                       "method. Reset this after changing wallpaper tool or shell."), ("small", "faint"), wrap=True))
        self._extract_live = label("", ("small", "accent"), wrap=True)
        c.append(self._extract_live)
        p.append(c)

        # logging
        p.append(section(_("Logging")))
        c = card()
        row, _u = switch_row(_("Write a log file"), bool(self.config.get("logging.enabled", False)), self._toggle_log)
        c.append(row)
        c.append(label(os.path.expanduser(self.config.get("logging.file_path", "~/.local/share/iridia/iridia.log")),
                       ("small", "dim"), selectable=True))
        p.append(c)
        p.append(section(_("Recent log"), _("The daemon's latest messages. Works even with the log file switched off.")))
        c = card()
        r = hbox(8)
        r.append(label(_("Lines"), ("body", "dim")))
        self._log_lines = Dropdown(["10", "20", "40", "67"], "20")
        r.append(self._log_lines)
        r.append(button(_("Show"), "description", "filled small", self._show_log))
        r.append(button(_("Copy"), "content_copy", "tonal small",
                        lambda: (widgets.copy_text(self, self._log_buf.get_text(self._log_buf.get_start_iter(),
                                                                                self._log_buf.get_end_iter(), False)),
                                 self.toast(_("Log copied")))))
        c.append(r)
        sc = Gtk.ScrolledWindow(min_content_height=240)
        tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        tv.add_css_class("log")
        self._log_buf = tv.get_buffer()
        self._log_buf.set_text(_("Press Show to load the latest lines."))
        sc.set_child(tv)
        c.append(sc)
        p.append(c)

    # ---- settings actions
    # ============================================================ updates tab
    def _build_updates(self):
        p = self._updates_page
        p.append(section(_("Updates"), _("New versions of Iridia come from its releases on GitHub.")))
        c = card()
        self._upd_title = label("", ("title",))
        self._upd_sub = label("", ("body", "dim"), wrap=True)
        c.append(self._upd_title)
        c.append(self._upd_sub)
        r = wrap_row(8)
        self._upd_check_btn = button(_("Check now"), "refresh", "tonal", lambda: self._update_check(force=True))
        self._upd_install_btn = button(_("Update now"), "download", "filled", self._update_install)
        self._upd_skip_btn = button(_("Skip this version"), "close", "text", self._update_skip)
        self._upd_page_btn = button(_("Download page"), "download", "filled", self._update_page)
        self._upd_page_btn.set_visible(False)
        for b in (self._upd_check_btn, self._upd_install_btn, self._upd_page_btn, self._upd_skip_btn):
            r.append(b)
        c.append(r)
        self._upd_notes_exp = Gtk.Expander(label=_("What's new"))
        self._upd_notes_exp.add_css_class("strip-exp")
        self._upd_notes = label("", ("small",), wrap=True, selectable=True)
        self._upd_notes_exp.set_child(self._upd_notes)
        c.append(self._upd_notes_exp)
        self._upd_busy = LoadingIndicator(28)
        self._upd_busy_lbl = label("", ("small", "dim"), wrap=True)
        self._upd_busy_row = hbox(10, self._upd_busy, self._upd_busy_lbl)
        c.append(self._upd_busy_row)
        self._upd_log = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._upd_log.add_css_class("log")
        self._upd_log_sc = Gtk.ScrolledWindow(min_content_height=180, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self._upd_log_sc.set_child(self._upd_log)
        c.append(self._upd_log_sc)
        c.append(label(_("Updating needs no password: the new version installs like the old one, into your home "
                         "folder. Your settings are backed up first (Settings, Setups and backups)."),
                       ("small", "faint")))
        p.append(c)

        p.append(section(_("Checking"), None))
        c = card()
        self._upd_switches = {}
        for key, text in (("check", _("Look for updates when Iridia starts")),
                          ("notify", _("Show a notification when there's a new version")),
                          ("prerelease", _("Include test versions"))):
            row, sw = switch_row(text, key != "prerelease", lambda v, k=key: self._updates_set(**{k: v}))
            self._upd_switches[key] = sw
            c.append(row)
        c.append(label(_("Iridia asks GitHub at most once every few hours, when the daemon or this window starts, and "
                         "sends nothing about you."), ("small", "faint")))
        p.append(c)

        p.append(section(_("Go back"), _("The version before the last update is kept, so you can undo an update.")))
        c = card()
        self._upd_prev_lbl = label("", ("body", "dim"), wrap=True)
        c.append(self._upd_prev_lbl)
        self._upd_back_btn = button(_("Go back"), "history", "tonal", self._update_rollback)
        c.append(hbox(8, self._upd_back_btn))
        p.append(c)
        self._upd = {}
        self._upd_running = False
        self._upd_busy_row.set_visible(False)
        self._upd_log_sc.set_visible(False)
        self._update_refresh(check=True)

    def _update_refresh(self, check=False):
        """Settings and the last result (from the daemon, or the state file when it isn't running)."""
        from iridia import get_version, updater

        def work():
            try:
                r = self.client.updates()
            except Exception:               # noqa: BLE001
                r = {}
            if not r.get("ok"):
                r = {"settings": {"check": True, "notify": True, "prerelease": False, "skip": ""},
                     "version": get_version(), "last": updater.load_state().get("last"),
                     "previous": updater.prev_version(), "kind": updater.install_kind()}
            return r

        def done(r):
            self._upd = r
            self._apply_updates()
            last = r.get("last") or {}
            stale = time.time() - float(last.get("checked") or 0) > 6 * 3600
            if check and r["settings"].get("check") and (stale or last.get("error")):
                self._update_check()
        self.bg(work, done)

    def _apply_updates(self):
        r = self._upd
        s = r.get("settings") or {}
        for k, sw in self._upd_switches.items():
            sw.set_value(bool(s.get(k, k != "prerelease")))
        last = r.get("last") or {}
        info = last.get("latest") or {}
        cur = r.get("version", "")
        # newer than what runs now, not just different: a check saved before you updated by hand can
        # name the version you already have, or an older one
        from iridia import updater as _upd
        available = bool(last.get("available")) and bool(info.get("version")) and _upd.newer(info["version"], cur)
        packaged = r.get("kind") == "package"
        # a system package installs from here when the release has one for this system's package manager
        pkg_ok = packaged and self._package_here(info)
        source = r.get("kind") == "source" or (packaged and not pkg_ok)     # updated some other way
        if self._upd_running:
            pass
        elif last.get("error"):
            self._upd_title.set_label(_("Iridia {v}").format(v=cur))
            self._upd_sub.set_label(_("Couldn't check: {err}").format(err=last["error"]))
        elif available:
            self._upd_title.set_label(_("Iridia {v} is available").format(v=info.get("version")))
            self._upd_sub.set_label(_("You have {cur}. Released {date}.").format(cur=cur, date=info.get("published", "")))
        elif last:
            self._upd_title.set_label(_("Iridia {v}").format(v=cur))
            self._upd_sub.set_label(_("You have the latest version."))
        else:
            self._upd_title.set_label(_("Iridia {v}").format(v=cur))
            self._upd_sub.set_label(_("Not checked yet."))
        if available and packaged and not pkg_ok:
            self._upd_sub.set_label(self._upd_sub.get_label() + " " + _(
                "Iridia came as a system package: download the new one and install it the same way."))
        elif available and source:
            self._upd_sub.set_label(self._upd_sub.get_label() + " " + _(
                "This Iridia runs from its source folder: update it there (git pull, then bash install.sh)."))
        self._upd_page_btn.set_visible(available and packaged and not pkg_ok and bool(info.get("page")))
        self._upd_page_url = info.get("page") or ""
        self._upd_install_btn.set_visible(available and not source and not self._upd_running)
        self._upd_skip_btn.set_visible(available and s.get("skip") != info.get("version") and not self._upd_running)
        self._upd_check_btn.set_sensitive(not self._upd_running)
        self._upd_notes.set_label(info.get("notes") or "")
        self._upd_notes_exp.set_visible(available and bool(info.get("notes")))
        self._upd_notes_exp.set_label(_("What's new in {v}").format(v=info.get("version", "")))
        prev = r.get("previous")
        self._upd_prev_lbl.set_label(_("Kept from before the last update: Iridia {v}.").format(v=prev) if prev
                                     else _("Nothing kept yet: the version you have now is kept when you update."))
        self._upd_back_btn.set_visible(bool(prev) and not source and not packaged)
        if prev:
            set_button_text(self._upd_back_btn, _("Go back to {v}").format(v=prev), "history")
        self._upd_back_btn.set_sensitive(not self._upd_running)
        # a dot on Updates in the rail while there's a newer version
        self._upd_dot.set_visible(bool(available))
        tab = self._tabs["updates"]
        tab.set_tooltip_text(_("Updates: Iridia {v} is available").format(v=info.get("version", "")) if available
                             else _("Updates"))
        tab.update_property([Gtk.AccessibleProperty.DESCRIPTION], [_("Update available") if available else ""])

    def _update_page(self):
        if getattr(self, "_upd_page_url", ""):
            try:
                Gio.AppInfo.launch_default_for_uri(self._upd_page_url, None)
            except GLib.Error as e:
                self.toast(_("Couldn't open it: {err}").format(err=e.message))

    def _updates_set(self, **kw):
        self.bg(lambda: self.client.updates(**kw), lambda r: self._update_refresh() if r.get("ok") else None)

    def _update_check(self, force=False):
        from iridia import get_version, updater
        if self._upd_running:
            return
        self._upd_busy_lbl.set_label(_("Checking…"))
        self._upd_busy_row.set_visible(True)
        self._upd_busy.start()
        pre = bool((self._upd.get("settings") or {}).get("prerelease"))

        def done(res):
            self._upd_busy.stop()
            self._upd_busy_row.set_visible(False)
            self._upd["last"] = res
            self._apply_updates()
            if force and res.get("error"):
                self.toast(_("Couldn't check for updates"))
        self.bg(lambda: updater.check(get_version(), pre), done)

    def _update_skip(self):
        v = ((self._upd.get("last") or {}).get("latest") or {}).get("version", "")
        self._updates_set(skip=v)
        self.toast(_("Iridia {v} skipped. Newer versions still show up.").format(v=v))

    @staticmethod
    def _package_here(info) -> bool:
        from iridia import updater
        fmt = updater.package_format()
        return fmt is not None and updater.package_file(info, fmt) is not None

    def _update_install(self):
        v = ((self._upd.get("last") or {}).get("latest") or {}).get("version", "")
        if self._upd.get("kind") == "package":
            dialogs.confirm(self, _("Install Iridia {v}?").format(v=v),
                            _("Iridia downloads the new package, checks it, and installs it with your system's "
                              "package manager, which asks for your password. Your settings are backed up "
                              "first. The LEDs pause for a few seconds while the daemon restarts, and this "
                              "window restarts when it's done."),
                            lambda: self._update_run(["update", "--yes"], _("Updating to {v}…").format(v=v)),
                            yes=_("Update"))
            return
        dialogs.confirm(self, _("Install Iridia {v}?").format(v=v),
                        _("Your settings are backed up first, and the version you have now is kept so you can go "
                          "back. The LEDs pause for a few seconds while the daemon restarts, and this window "
                          "restarts when it's done."),
                        lambda: self._update_run(["update", "--yes"], _("Updating to {v}…").format(v=v)),
                        yes=_("Update"))

    def _update_rollback(self):
        prev = self._upd.get("previous")
        dialogs.confirm(self, _("Go back to Iridia {v}?").format(v=prev),
                        _("The version you have now is kept in its place, so you can switch again. Your settings "
                          "stay as they are."),
                        lambda: self._update_run(["update", "--rollback", "--yes"],
                                                 _("Going back to {v}…").format(v=prev)),
                        yes=_("Go back"))

    def _update_run(self, args, what):
        """Run `iridia update ...` in its own process, show its output, restart the window when it worked."""
        import subprocess
        self._upd_running = True
        self._apply_updates()
        self._upd_busy_lbl.set_label(what)
        self._upd_busy_row.set_visible(True)
        self._upd_busy.start()
        self._upd_log_sc.set_visible(True)
        buf = self._upd_log.get_buffer()
        buf.set_text("")

        def add(line):
            buf.insert(buf.get_end_iter(), line + "\n")
            self._upd_log.scroll_to_iter(buf.get_end_iter(), 0, False, 0, 1)
            return False

        def finish(rc):
            self._upd_running = False
            self._upd_busy.stop()
            self._upd_busy_row.set_visible(False)
            if rc == 0:
                self.toast(_("Done: restarting the window…"))
                GLib.timeout_add(1500, lambda: (self._restart_window(), False)[1])
            else:
                self.toast(_("That didn't work: see the output below. Nothing of yours was changed."))
                self._update_refresh()
            return False

        def work():
            try:
                p = subprocess.Popen([sys.executable, "-m", "iridia.cli"] + args, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, bufsize=1)
                for line in p.stdout:
                    GLib.idle_add(add, line.rstrip("\n"))
                rc = p.wait()
            except OSError as e:
                GLib.idle_add(add, str(e))
                rc = 1
            GLib.idle_add(finish, rc)
        threading.Thread(target=work, daemon=True).start()

    def _build_monitor_settings(self, p):
        p.append(section(_("Monitor brightness"), _("Strips with Follow monitor brightness on (under Brightness, on "
                                                    "each strip) take their brightness from this monitor.")))
        c = card()
        r = wrap_row(10)
        self._ddc_buses = {_("Automatic"): None}
        self._ddc_dd = Dropdown(list(self._ddc_buses), _("Automatic"), self._ddc_pick, placeholder="")
        r.append(hbox(10, label(_("Monitor"), ("body", "dim")), self._ddc_dd))
        r.append(button(_("Look again"), "refresh", "tonal small",
                        lambda: self.bg(lambda: self.client.ddc(rescan=True),
                                        lambda _r: self.toast(_("Looking for monitors…")))))
        self._ddc_install_btn = button(_("Install ddcutil"), "download", "filled small", self._ddc_install)
        self._ddc_install_btn.set_visible(False)
        r.append(self._ddc_install_btn)
        c.append(r)
        c.append(label(_("Automatic follows the first monitor that answers. A monitor you pick is the only one "
                         "followed."), ("small", "faint")))
        self._ddc_lbl = label("", ("small", "dim"), wrap=True)
        c.append(self._ddc_lbl)
        p.append(c)

    def _ddc_install(self):
        """Install ddcutil with the distribution's package manager, through the desktop's password
        dialog (pkexec), and give this session the I2C bus; then look for monitors again."""
        import shlex
        import shutil
        from iridia import ddc
        cmd = ddc.install_command()
        if not cmd or not shutil.which("pkexec"):
            how = ("sudo " + " ".join(shlex.quote(c) for c in cmd)) if cmd else _("your package manager")
            self.toast(_("Install ddcutil with {how}, then press Look again.").format(how=how))
            return
        self._ddc_install_btn.set_sensitive(False)

        def run():
            return subprocess.run(["pkexec", "/bin/sh", "-c", ddc.install_script(cmd)],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True).returncode

        def done(code):
            self._ddc_install_btn.set_sensitive(True)
            if code == 0:
                self.toast(_("ddcutil installed. Looking for monitors…"))
                self.bg(lambda: self.client.ddc(rescan=True))
            elif code in (126, 127):
                self.toast(_("Not installed: the password dialog was closed."))
            else:
                self.toast(_("Couldn't install ddcutil (the package manager failed). Try it in a terminal: "
                             "sudo {cmd}").format(cmd=" ".join(cmd)))
        self.bg(run, done)

    def _ddc_pick(self, text):
        if text in self._ddc_buses:
            bus = self._ddc_buses[text]
            self.bg(lambda: self.client.ddc(bus=bus))

    def _apply_ddc(self, st):
        ok = bool(st.get("ddc_available"))
        for c in self._zone_cards.values():
            c.set_follow_ok(ok)
        if not hasattr(self, "_ddc_dd"):
            return
        displays = st.get("ddc_displays") or []
        choice = st.get("ddc_choice")
        buses = {_("Automatic"): None}
        for d in displays:
            where = d.get("connector") or _("I2C bus {n}").format(n=d.get("bus"))
            text = f"{d.get('name') or _('Monitor')} ({where})"
            buses[text + ("" if d.get("ok", True) else "  ·  " + _("doesn't answer"))] = d.get("bus")
        if choice is not None and choice not in buses.values():
            buses[_("I2C bus {n}").format(n=choice)] = choice
        self._ddc_buses = buses
        current = next((k for k, b in buses.items() if b == choice), _("Automatic"))
        self._ddc_dd.set_items(list(buses), current)
        self._ddc_menu = (list(buses), current, bool(displays))
        if self._global_card is not None:
            self._global_card.set_monitors(*self._ddc_menu)
        self._ddc_install_btn.set_visible(st.get("ddc_problem") == "no_ddcutil")
        names = {d.get("bus"): d.get("name") for d in displays}
        mon = st.get("monitor_brightness")
        if st.get("ddc_detecting"):
            text = _("Looking for monitors…")
        elif st.get("ddc_source") == "backlight":
            text = _("Following the screen's backlight.")
        elif ok:
            name = names.get(st.get("ddc_bus")) or _("the monitor")
            text = (_("Following {name}, now at {n}%.").format(name=name, n=mon) if mon is not None else
                    _("Following {name} once a strip has Follow monitor brightness on.").format(name=name))
        else:
            text = {
                "no_ddcutil": _("ddcutil isn't installed, so no monitor brightness can be read. Install ddcutil sets it "
                                "up (it asks for your password), or install the ddcutil package yourself and press "
                                "Look again."),
                "no_monitor": _("ddcutil finds no monitor. Some docks and adapters don't pass brightness through, and "
                                "after installing Iridia you may need to log out and in once."),
                "no_answer": _("No monitor answers. Turn DDC/CI on in the monitor's own menu, then press Look again."),
                "chosen_silent": _("This monitor doesn't answer. Turn DDC/CI on in its own menu, or pick another "
                                   "one."),
            }.get(st.get("ddc_problem"), _("No monitor brightness to follow."))
            text += " " + _("Strips that follow it use their Manual brightness meanwhile.")
        self._ddc_lbl.set_label(text)

    def _build_session_settings(self, p):
        p.append(section(_("Lock and idle"), _("Dim or turn off the LEDs when the screen locks or you're away. "
                                              "Strips can stay lit: see Brightness on each strip.")))
        c = card()
        s = self.config.get("session", {}) or {}
        acts = [("keep", _("Keep")), ("dim", _("Dim")), ("off", _("Off"))]
        r = wrap_row(10)
        r.append(hbox(10, label(_("When the screen locks"), ("body", "dim")),
                      Group(acts, s.get("lock", "keep"), lambda v: self._session_set(lock=v))))
        c.append(r)
        r = wrap_row(10)
        self._idle_min = Spin(1, 240, s.get("idle_minutes", 10), lambda v: self._session_set(idle_minutes=v))
        r.append(hbox(10, label(_("After"), ("body", "dim")), self._idle_min,
                      label(_("minutes without input"), ("body", "dim"))))
        r.append(Group(acts, s.get("idle", "keep"), lambda v: self._session_set(idle=v)))
        c.append(r)
        r = hbox(10)
        r.append(label(_("Dim to"), ("body", "dim")))
        self._sess_dim = Spin(0, 100, s.get("dim", 20), lambda v: self._session_set(dim=int(v)))
        r.append(self._sess_dim)
        r.append(label("%", ("body", "dim")))
        r.append(Gtk.Box(hexpand=True))
        r.append(button(_("Try it"), "lock", "tonal small",
                        lambda: self.bg(lambda: self.client.session(test=5),
                                        lambda _r: self.toast(_("Acting as if the screen were locked for "
                                                                "5 seconds.")))))
        c.append(r)
        c.append(label(_("The LEDs fade out over 2 seconds and come back in half a second. Try it shows the "
                         "lock setting (or off, if that's Keep) for 5 seconds."), ("small", "faint")))
        self._sess_lbl = label("", ("small", "dim"), wrap=True)
        c.append(self._sess_lbl)
        from iridia.sessionwatch import HOOK_LINES
        self._sess_hooks = Gtk.Expander(label=_("Idle time can't be seen here: lines for hypridle or swayidle"))
        self._sess_hooks.add_css_class("strip-exp")
        hb = card(inner=True)
        hb.append(label(_("Add these to your idle daemon's config, and Iridia knows when you're away (it then "
                          "uses that daemon's timeout instead of the minutes above)."), ("small", "faint")))
        tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE)
        tv.add_css_class("log")
        tv.get_buffer().set_text(HOOK_LINES)
        hb.append(tv)
        hb.append(button(_("Copy"), "content_copy", "tonal small",
                         lambda: (widgets.copy_text(self, HOOK_LINES), self.toast(_("Copied")))))
        self._sess_hooks.set_child(hb)
        self._sess_hooks.set_visible(False)
        c.append(self._sess_hooks)
        p.append(c)

    def _session_set(self, **kw):
        self.bg(lambda: self.client.session(**kw))

    def _apply_session(self, s):
        if not s or not hasattr(self, "_sess_lbl"):
            return
        w = s.get("watching") or {}
        state = {"active": _("in use"), "idle": _("away"), "locked": _("locked")}.get(s.get("state"), "")
        parts = [_("Right now: {state}.").format(state=state)]
        if w.get("lock"):
            parts.append(_("Locking seen through: {lock}.").format(
                lock=s.get("lock_method") or _("logind, ScreenSaver or a screen locker, once one shows up")))
        if w.get("idle"):
            parts.append(_("Idle time from: {idle}.").format(
                idle={"gnome": "GNOME", "screensaver": "ScreenSaver", "xprintidle": "xprintidle",
                      "logind": "logind"}.get(s.get("idle_method"), _("nothing here"))))
        if not w.get("lock") and not w.get("idle"):
            parts.append(_("Nothing is watched while both are Keep."))
        if (s.get("hooks") or {}).get("idle"):
            parts.append(_("Your idle daemon says you're away."))
        txt = " ".join(parts)
        if self._sess_lbl.get_label() != txt:
            self._sess_lbl.set_label(txt)
        self._sess_hooks.set_visible(bool(w.get("idle") and w.get("idle_checked") and not s.get("idle_method")))

    # ------------------------------------------------------------ notifications
    def _mark_notify_leds(self, n):
        """The Devices tab: which LEDs of each strip flash for notifications."""
        targets = n.get("targets") or []
        for key, c in self._zone_cards.items():
            d, _sep, z = key.partition("|")
            count = int(c.cfg.get("led_count") or 0)
            leds = set()
            for t in targets:
                if (t.get("device"), t.get("zone") or "") == (d, z):
                    r = notifyflash.target_range(t, count, zone_sections.clean(c.cfg.get("sections"), count),
                                                 zone_sections.spans)
                    if r:
                        leds.update(range(*r))
            c.set_notify(leds, bool(n.get("enabled")))

    def show_device_card(self, device: str) -> bool:
        """Scroll the Devices tab to a device's (first) card, open it, and say whether there was one."""
        card_w = next((c for k, c in self._zone_cards.items() if k.split("|", 1)[0] == device), None)
        if card_w is None:
            return False
        self._tabs["devices"].set_active(True)
        if not card_w.expanded:
            card_w._toggle_expand()
        sc = self._devices_page
        while sc is not None and not hasattr(sc, "get_vadjustment"):
            sc = sc.get_parent()

        def go():
            ok, b = card_w.compute_bounds(self._devices_page)
            if ok and sc is not None:
                sc.get_vadjustment().set_value(max(0.0, b.get_y() - 80))
            return False
        GLib.timeout_add(120, go)                # once the card has opened
        return True

    def open_notify_settings(self):
        self._tabs["notify"].set_active(True)

    def open_notify_map(self):
        """The Layout tab with its Notifications tool picked."""
        self._tabs["layout"].set_active(True)
        self._layout_tab.pick_tool("notify")

    def _build_notify_settings(self, p):
        from iridia.ui.layout_notify import DIRECTION_NAMES, EFFECT_NAMES, MOVING_EFFECTS, MiniSlider

        def fold(title, *children):
            e = Gtk.Expander(label=title)
            e.add_css_class("plain-expander")
            b = vbox(10, *children)
            b.set_margin_top(10)
            e.set_child(b)
            return e

        p.append(section(_("Notifications"), _("Flash some LEDs when a desktop notification comes in. Iridia only "
                                               "sees which app sent it, never what it says."), top=4))
        n = self.config.get("notify", {}) or {}
        self._nt = {}
        # 1: on or off, and a try
        c = card()
        row, self._nt["enabled"] = switch_row(_("Flash LEDs for notifications"), bool(n.get("enabled", False)),
                                              lambda v: self._notify_set(enabled=v))
        c.append(row)
        self._nt_lbl = label("", ("small", "dim"), wrap=True)
        c.append(self._nt_lbl)
        p.append(c)

        # 2: how it looks: the two choices that matter, the rest folded
        c = card()
        c.append(label(_("How it looks"), ("heading",)))
        self._nt["effect"] = Group(list(EFFECT_NAMES.items()), n.get("effect", "pulse"),
                                   lambda v: (self._notify_set(effect=v), self._notify_moving_shown(v)))
        c.append(hbox(10, label(_("Effect"), ("body", "dim")), self._nt["effect"]))
        self._nt["color"] = Group([("accent", _("Wallpaper")), ("app", _("One per app")), ("custom", _("Custom"))],
                                  n.get("color", "accent"), self._notify_colour)
        self._nt_hex = Swatch(str(n.get("hex", "ffffff")), 32, on_click=self._notify_pick,
                              tooltip=_("Pick a colour"))
        self._nt_hex.set_visible(n.get("color") == "custom")
        c.append(hbox(10, label(_("Colour"), ("body", "dim")), self._nt["color"], self._nt_hex))
        self._nt["direction"] = Group(list(DIRECTION_NAMES.items()), n.get("direction", "ab"),
                                      lambda v: self._notify_set(direction=v))
        self._nt_band = MiniSlider(_("Band"), 1, 30, n.get("band", 3), 1, _("LEDs"),
                                   lambda v: self._notify_set(band=int(v)))
        self._nt_band.set_size_request(300, -1)
        self._nt_dur = MiniSlider(_("Length"), 0.5, 5, n.get("duration", 1.5), 0.1, "s",
                                  lambda v: self._notify_set(duration=v))
        self._nt_dur.set_size_request(300, -1)
        self._nt["repeat"] = Spin(1, 5, n.get("repeat", 1), lambda v: self._notify_set(repeat=int(v)))
        self._nt["brightness"] = Spin(10, 100, n.get("brightness", 100), lambda v: self._notify_set(brightness=int(v)),
                                      step=10)
        # direction and band only matter to the effects that move
        self._nt_moving = [hbox(10, label(_("Direction"), ("body", "dim")), self._nt["direction"]), self._nt_band]
        self._nt_moving_effects = MOVING_EFFECTS
        r1 = wrap_row(10)
        r1.append(self._nt_band)
        r1.append(self._nt_dur)
        r2 = wrap_row(10)
        r2.append(hbox(10, label(_("Plays"), ("body", "dim")), self._nt["repeat"], label(_("times"), ("body", "dim"))))
        r2.append(hbox(10, label(_("Brightness"), ("body", "dim")), self._nt["brightness"],
                       label("%", ("body", "dim"))))
        c.append(fold(_("Fine-tune"), self._nt_moving[0], r1, r2))
        self._notify_moving_shown(n.get("effect", "pulse"))
        p.append(c)

        # 3: which LEDs: a sentence per strip, the pickers folded
        c = card()
        emap = button(_("Edit on the map"), "polyline", "tonal small", self.open_notify_map)
        emap.set_tooltip_text(_("Pick and paint the LEDs, and set the A and B points a moving flash runs between, "
                                "on the Layout page"))
        top = hbox(10, label(_("Which LEDs"), ("heading",)), emap)
        top.get_first_child().set_hexpand(True)
        c.append(top)
        self._nt_strips = {}            # strip name -> (device, zone, LED count, parts)
        self._nt_targets = None
        self._nt_sum = label("", ("body",), wrap=True)
        self._nt_sum.set_hexpand(True)
        self._nt_clear = button(_("Clear"), "close", "text small",
                                lambda: [self._notify_set(remove_zone=[d, z]) for d, z in self._nt_picked])
        self._nt_picked = []
        c.append(hbox(10, self._nt_sum, self._nt_clear))
        self._nt_mapbox = vbox(0)
        c.append(fold(_("Pick LEDs on the map"),
                      label(_("Paint over LEDs to flash on them. Start on a lit one to take LEDs out. This is the "
                              "room as set up on the Layout page."), ("small", "faint"), wrap=True),
                      self._nt_mapbox))
        p.append(c)

        # 4: which apps; own looks and urgent folded
        c = card()
        c.append(label(_("Which apps"), ("heading",)))
        self._nt["apps"] = Group([("all", _("Every app")), ("only", _("Only these")), ("except", _("All but these"))],
                                 n.get("apps", "all"), lambda v: self._notify_set(apps=v))
        c.append(self._nt["apps"])
        self._nt_apps = wrap_row(6)
        self._nt_seen = None
        self._nt_apps_box = vbox(0, self._nt_apps)
        c.append(self._nt_apps_box)
        self._nt_apps_note = label(_("Apps show up here once they've sent a notification."), ("small", "faint"),
                                   wrap=True)
        c.append(self._nt_apps_note)
        row, self._nt["urgent_red"] = switch_row(_("Urgent notifications flash red"), bool(n.get("urgent_red", True)),
                                                 lambda v: self._notify_set(urgent_red=v))
        urg = {"same": _("The same effect")}
        urg.update(EFFECT_NAMES)
        self._nt_urg_names = urg
        self._nt_urg = Dropdown(list(urg.values()), urg.get(n.get("urgent_effect", "same"), urg["same"]),
                                lambda v: self._notify_set(urgent_effect=next(k for k, t in urg.items() if t == v)))
        self._nt_rules = vbox(6)
        self._nt_rules_now = None
        r = wrap_row(10)
        self._nt_rule_app = Dropdown([], None, placeholder=_("No apps yet"))
        self._nt_rule_eff = Dropdown([_("Default effect")] + list(EFFECT_NAMES.values()), _("Default effect"))
        self._nt_rule_col = Dropdown([_("Default colour"), _("Wallpaper"), _("One per app"), _("Custom")],
                                     _("Default colour"), lambda v: self._nt_rule_swatch.set_visible(v == _("Custom")))
        self._nt_rule_swatch = Swatch("00ff00", 32, on_click=self._notify_rule_pick, tooltip=_("Pick a colour"))
        self._nt_rule_swatch.set_visible(False)
        r.append(hbox(10, self._nt_rule_app, self._nt_rule_eff))
        r.append(hbox(10, self._nt_rule_col, self._nt_rule_swatch))
        r.append(button(_("Add"), "add", "tonal small", self._notify_add_rule))
        c.append(fold(_("Urgent ones and apps with their own look"), row,
                      hbox(10, label(_("Urgent ones use"), ("body", "dim")), self._nt_urg),
                      label(_("Apps with their own look"), ("body",)), self._nt_rules, r))
        p.append(c)

        # 5: when not to flash
        c = card()
        c.append(label(_("When not to flash"), ("heading",)))
        row, self._nt["dnd"] = switch_row(_("Not while Do Not Disturb is on"), bool(n.get("dnd", True)),
                                          lambda v: self._notify_set(dnd=v))
        c.append(row)
        row, self._nt["night_quiet"] = switch_row(_("Not during night mode"), bool(n.get("night_quiet", False)),
                                                  lambda v: self._notify_set(night_quiet=v))
        c.append(row)
        p.append(c)

    def _notify_moving_shown(self, effect):
        """Direction and band are for the effects that run along the strip."""
        for w in self._nt_moving:
            w.set_visible(effect in self._nt_moving_effects)

    def _notify_set(self, **kw):
        # one worker, in order: painting several runs of LEDs sends several edits, each building on the one before
        def run():
            GLib.idle_add(self._notify_done, self.client.notify(**kw))      # it returns False: runs once
        serial.send(run)

    def _notify_done(self, r):
        if not r.get("ok"):
            self.toast(r.get("error") or _("Couldn't save"))
        self._apply_notify(r.get("notify"), None)
        return False

    def _notify_colour(self, v):
        """Custom opens the colour picker at once (the colour wheel and sliders used everywhere else)."""
        if v == "custom":
            self._notify_pick()
        else:
            self._notify_set(color=v)

    def _notify_pick(self):
        cur = str((self._status.get("notify") or {}).get("hex") or "ffffff")

        def done(h):
            if h:
                self._notify_set(color="custom", hex=h)
            else:                                # cancelled: back to what it was
                self._apply_notify(self._status.get("notify"), None)
        self.pick_color(cur, _("Notification colour"), done)

    def _notify_rule_pick(self):
        def done(h):
            if h:
                self._nt_rule_swatch.set_state(hex6=h)
        self.pick_color(self._nt_rule_swatch.hex, _("Colour for this app"), done)

    def _notify_try(self):
        def done(r):
            if r.get("ok"):
                self.toast(_("Flashing now."))
            else:
                self.toast(_("Pick some LEDs first."))
        self.bg(lambda: self.client.notify(test=True), done)

    def _notify_strip_name(self, t) -> str:
        for text, info in self._nt_strips.items():
            if (info[0], info[1]) == (t.get("device"), t.get("zone", "")):
                return text
        return t.get("device", "") + (" / " + t["zone"] if t.get("zone") else "")

    def _apply_notify(self, n, devices):
        if not n or not hasattr(self, "_nt_lbl"):
            return
        if devices is None:
            devices = getattr(self, "_nt_devs", None)          # a reply to an edit has no device list: use the last one
        else:
            self._nt_devs = devices
        if devices is not None:
            strips, names = {}, []
            for dev, cfg in sorted(devices.items()):
                if not isinstance(cfg, dict) or not cfg.get("enabled", True) or cfg.get("ignored"):
                    continue                      # switched-off devices and strips aren't offered
                zones = cfg.get("zones")
                items = list(zones.items()) if isinstance(zones, dict) and zones else [("", cfg)]
                for zn, zc in items:
                    # a flash can only reach what Iridia controls: not strips left alone or set to "only when changed"
                    ours = not any(x.get(k) for x in (cfg, zc) if isinstance(x, dict) for k in ("hands_off", "on_demand"))
                    if isinstance(zc, dict) and zc.get("enabled", True) and not zc.get("hidden") and ours:
                        names.append((zc.get("display_name") or zn or dev, dev, zn, zc))
            dup = {x[0] for x in names if [y[0] for y in names].count(x[0]) > 1}
            for name, dev, zn, zc in names:
                text = f"{dev} / {name}" if name in dup else name
                count = int(zc.get("led_count") or 0) or self._hw_sizes.get((dev, zn), 0)
                strips[text] = (dev, zn, count, len(zc.get("sections") or []))
            self._nt_strips = strips
        for k, w in self._nt.items():
            if isinstance(w, Group):
                w.set_active(n.get(k))
            elif isinstance(w, Spin):
                w.set_quiet(n.get(k, 1.5))
            else:
                w.set_value(bool(n.get(k)))
        self._nt_hex.set_visible(n.get("color") == "custom")
        self._nt_hex.set_state(hex6=str(n.get("hex", "ffffff")))
        self._nt_urg.set_value(self._nt_urg_names.get(n.get("urgent_effect", "same")))
        self._nt_band.set_quiet(n.get("band", 3))
        self._nt_dur.set_quiet(n.get("duration", 1.5))
        self._notify_moving_shown(n.get("effect", "pulse"))
        targets = n.get("targets") or []
        try:
            lay_stamp = os.stat(layout_mod.PATH).st_mtime
        except OSError:
            lay_stamp = 0
        sig = (targets, tuple((k, v[2]) for k, v in self._nt_strips.items()), lay_stamp)
        if sig != self._nt_targets:
            self._nt_targets = sig
            layout = Layout()
            picked = {}
            for t in targets:
                picked.setdefault((t["device"], t.get("zone", "")), []).append(t)
            drawn, said, unplaced, self._nt_picked = [], [], [], []
            for name_, (dev, zn, size, _parts) in self._nt_strips.items():
                zc = ((devices or {}).get(dev) or {}).get("zones", {}).get(zn) if zn else (devices or {}).get(dev)
                zc = zc if isinstance(zc, dict) else {}
                size = size or int(zc.get("led_count") or 0)
                if size < 1:
                    continue
                secs = zone_sections.clean(zc.get("sections"), size)
                ts = picked.get((dev, zn), [])
                runs = [r for r in (notifyflash.target_range(t, size, secs, zone_sections.spans) for t in ts) if r]
                lit = {i for a_, b_ in runs for i in range(a_, b_)}
                if lit:
                    said.append(f"{name_} ({len(lit)} of {size})")
                    self._nt_picked.append((dev, zn))
                mine = [x for x in layout.strips if x["zone"] == f"{dev}|{zn}"]
                for x in [x for x in mine if not x.get("hidden")]:
                    gone = layout_mod.hidden_path(x, size)         # sections left out of the drawing
                    drawn.append(((dev, zn), layout_mod.led_points(x, size),
                                  [gone[layout_mod.path_at_led(x, size, i)] for i in range(size)], lit))
                if not mine:                                       # not on the Layout page yet: a row below the room
                    unplaced.append(((dev, zn), size, lit))
            if unplaced:
                low = max((p_[1] for d_ in drawn for p_ in d_[1]), default=0) + 60
                x0 = min((p_[0] for d_ in drawn for p_ in d_[1]), default=0)
                for k_, (key, size, lit) in enumerate(unplaced):
                    row = [(x0 + i * layout_mod.DEFAULT_SPACING, low + 30 * k_) for i in range(size)]
                    drawn.append((key, row, [False] * size, lit))
            self._nt_sum.set_label(_("Flashing on: {strips}.").format(strips=", ".join(said)) if said else
                                   _("No LEDs picked yet. Open the map below and paint some."))
            self._nt_clear.set_visible(bool(said) or bool(targets))      # saved LEDs on hidden strips can still be cleared
            widgets.clear(self._nt_mapbox)
            if drawn:
                self._nt_mapbox.append(widgets.LedMap(drawn, lambda k, add, a_, b_: self._notify_set(**{
                    ("add_target" if add else "remove_leds"):
                        {"device": k[0], "zone": k[1], "start": a_, "end": b_}})))
            else:
                self._nt_mapbox.append(label(_("No strips on the Layout page yet."), ("small", "faint")))
        rules = n.get("rules") or []
        apps = sorted(set(n.get("seen") or []) | {r["app"] for r in rules}, key=str.lower)
        self._nt_rule_app.set_items(apps, self._nt_rule_app.value() if self._nt_rule_app.value() in apps else
                                    (apps[0] if apps else None))
        if rules != self._nt_rules_now:
            self._nt_rules_now = rules
            from iridia.ui.layout_notify import EFFECT_NAMES
            widgets.clear(self._nt_rules)
            cols = {"accent": _("wallpaper colour"), "app": _("its own colour")}
            for r_ in rules:
                look = [EFFECT_NAMES.get(r_["effect"], _("default effect"))]
                look.append("#" + r_["hex"] if r_["color"] == "custom" else cols.get(r_["color"], _("default colour")))
                txt = label(f"{r_['app']}: " + ", ".join(look), ("body",), wrap=True)
                txt.set_hexpand(True)
                rm = button(None, "close", "flat small", lambda a=r_["app"]: self._notify_set(remove_rule=a),
                            tooltip=_("Remove"))
                self._nt_rules.append(hbox(10, txt, rm))
            if not rules:
                self._nt_rules.append(label(_("None: every app uses the settings above."), ("small", "faint")))
        seen = (n.get("seen") or [], n.get("app_list") or [], n.get("apps"))
        if seen != self._nt_seen:
            self._nt_seen = seen
            widgets.clear(self._nt_apps)
            picked = {a.lower() for a in seen[1]}
            for app in sorted(set(seen[0]) | set(seen[1]), key=str.lower):
                b = Gtk.ToggleButton(label=app, active=app.lower() in picked)
                b.add_css_class("filter")
                b.connect("toggled", lambda b, app=app: self._notify_app(app, b.get_active()))
                self._nt_apps.append(b)
        choosing = n.get("apps") != "all"
        self._nt_apps_box.set_visible(choosing and bool(seen[0] or seen[1]))
        self._nt_apps_note.set_visible(choosing and not (seen[0] or seen[1]))
        if not n.get("method"):
            txt = _("Can't listen for notifications here: install dbus-monitor (the dbus tools package) or "
                    "use a system with systemd's busctl.")
        elif n.get("listening"):
            txt = _("Listening for notifications.")
        elif n.get("enabled"):
            txt = _("Pick some LEDs to start listening.")
        else:
            txt = _("Off.")
        if self._nt_lbl.get_label() != txt:
            self._nt_lbl.set_label(txt)

    def _notify_add_rule(self):
        from iridia.ui.layout_notify import EFFECT_NAMES
        app = self._nt_rule_app.value()
        if not app:
            return
        eff = next((k for k, t in EFFECT_NAMES.items() if t == self._nt_rule_eff.value()), "default")
        col = {_("Wallpaper"): "accent", _("One per app"): "app", _("Custom"): "custom"}.get(
            self._nt_rule_col.value(), "default")
        hex6 = self._nt_rule_swatch.hex
        self._notify_set(set_rule={"app": app, "effect": eff, "color": col, "hex": hex6})

    def _notify_app(self, app, on):
        self._notify_set(pick_app=[app, on])

    def _save_night(self):
        req = {"enabled": self._night_sw.get_active(), "start": self._night_start.get_text().strip(),
               "end": self._night_end.get_text().strip(), "cap": int(self._night_cap.get_value())}
        self.bg(lambda: self.client.set_night(**req),
                lambda r: self._night_msg.set_label(_("Saved.") if r.get("ok") else r.get("error", _("Couldn't save"))))

    def _setup_refresh(self):
        def done(r):
            if not r.get("ok"):
                return
            names = [s["name"] for s in r.get("setups", [])]
            self._setup_dd.set_items(names, self._setup_dd.value() if self._setup_dd.value() in names else
                                     (names[0] if names else None))
            self._keybinds.set_setups(names)
            self._backups = r.get("backups", [])
            labels = [f"{b['saved']}  ({b['reason']})" if b.get("reason") else b["saved"] for b in self._backups]
            self._backup_dd.set_items(labels, labels[0] if labels else None)
        self.bg(lambda: self.client.setup("list"), done)

    def _setup_save(self):
        def done(name):
            self.bg(lambda: self.client.setup("save", name=name),
                    lambda r: (self.toast(_('Saved “{name}”.').format(name=name)) if r.get("ok") else
                               dialogs.message(self, _("Setup"), r.get("error", _("Couldn't save")), True),
                               self._setup_refresh()))
        dialogs.ask_text(self, _("Save setup"), _("Name for this setup. Saving under an existing name replaces it."),
                         self._setup_dd.value() or "", done,
                         lambda t: None if valid_name(t) else
                         _("Use letters, numbers, spaces, dashes, underscores and brackets (up to 40 characters)."))

    def _after_setup_loaded(self, r, what):
        if not r.get("ok"):
            dialogs.message(self, _("Setup"), r.get("error", _("Couldn't load")), True)
            return
        self.config.reload()
        self._layout_tab.reload()
        self._setup_refresh()
        self._do_refresh()
        self.toast(_('Loaded {what}. The previous state is in Automatic backups.').format(what=what))

    def _setup_load(self):
        name = self._setup_dd.value()
        if not name:
            return
        dialogs.confirm(self, _("Load setup"), _('Load “{name}”? Your current settings are backed up first.').format(name=name),
                        lambda: self.bg(lambda: self.client.setup("load", name=name),
                                        lambda r: self._after_setup_loaded(r, f"“{name}”")), yes=_("Load"))

    def _setup_restore_backup(self):
        i = self._backup_dd.get_selected()
        bl = getattr(self, "_backups", [])
        if not 0 <= i < len(bl):
            return
        b = bl[i]
        dialogs.confirm(self, _("Restore backup"), _('Restore the backup from {date}? Your current settings are backed up first.').format(date=b['saved']),
                        lambda: self.bg(lambda: self.client.setup("restore_backup", id=b["id"]),
                                        lambda r: self._after_setup_loaded(r, _("the backup from {date}").format(date=b['saved']))),
                        yes=_("Restore"))

    def _setup_rename(self):
        old = self._setup_dd.value()
        if not old:
            return

        def done(new):
            if new == old:
                return
            self.bg(lambda: self.client.setup("rename", name=old, new=new),
                    lambda r: (self.toast(r.get("error") or _("Renamed to “{name}”.").format(name=new)), self._setup_refresh()))
        dialogs.ask_text(self, _("Rename setup"), _('New name for “{old}”.').format(old=old), old, done,
                         lambda t: None if valid_name(t) else _("Use letters, numbers, spaces, dashes and brackets."))

    def _setup_delete(self):
        name = self._setup_dd.value()
        if name:
            dialogs.confirm(self, _("Delete setup"), _('Delete the setup “{name}”?').format(name=name),
                            lambda: self.bg(lambda: self.client.setup("delete", name=name),
                                            lambda r: (self.toast(r.get("error") or _("Deleted “{name}”.").format(name=name)),
                                                       self._setup_refresh())), yes=_("Delete"), danger=True)

    def _setup_export(self):
        name = self._setup_dd.value()
        if not name:
            self.toast(_("Save a setup first, then export it."))
            return
        dialogs.save_file(self, _("Export setup"), f"iridia-{name}.json",
                          lambda path: self.bg(lambda: self.client.setup("export", name=name, dest=path),
                                               lambda r: self.toast(r.get("error") or _("Saved {path}").format(path=path))))

    def _setup_import(self):
        dialogs.open_file(self, _("Import setup"), lambda path: self.bg(
            lambda: self.client.setup("import", src=path),
            lambda r: (self.toast(_('Imported as “{name}”. Select it and click Load.').format(name=r.get('name'))
                                  if r.get("ok") else r.get("error", _("Couldn't import"))), self._setup_refresh())))

    # calibration
    def _cal_host(self):
        win = self

        class Host:
            def pick(self, initial, title, target, done):
                win.pick_color(initial, title, done, raw=True, target=target)

            def sender(self, raw):
                return PreviewSender(raw=raw)

            def changed(self):
                win.bg(win.client.reload_calibration)

            def pause(self, d):
                win.pause(d)
        return Host()

    def _cal_refresh(self, select=None):
        self._cal_dd.set_items(self.profiles().list(), select)

    def _cal_edit(self):
        ProfileEditor(self, self.profiles(), self._cal_dd.value() or DEFAULT_NAME, self._cal_host())

    def _cal_add(self):
        base = self._cal_dd.value() or DEFAULT_NAME

        def check(t):
            if not valid_name(t):
                return _("Use letters, numbers, spaces, dashes, underscores and brackets (up to 40 characters).")
            return _("A profile called “{name}” already exists.").format(name=t) if t in self.profiles().list() else None

        def done(name):
            err = self.profiles().add(name, base)
            if err:
                dialogs.message(self, _("Calibration"), err, True)
                return
            self._cal_refresh(name)
            self.bg(self.client.reload_calibration)
            self._cal_edit()
        dialogs.ask_text(self, _("Add a profile"), _('A new profile that starts as a copy of {base}. Give it a name, for example the strip it is for.').format(base=base), "", done, check)

    def _cal_import(self):
        def done(path):
            name, err = self.profiles().import_from(path)
            if err:
                dialogs.message(self, _("Calibration"), err, True)
                return
            self._cal_refresh(name)
            self.bg(self.client.reload_calibration)
            self.toast(_('Imported as “{name}”.').format(name=name))
        dialogs.open_file(self, _("Import a calibration profile"), done)

    def _cal_export(self):
        name = self._cal_dd.value() or DEFAULT_NAME
        dialogs.save_file(self, _("Export profile"), f"{name}.json",
                          lambda path: self.toast(self.profiles().export_to(name, path) or _("Saved {path}").format(path=path)))

    def _cal_delete(self):
        name = self._cal_dd.value()
        if not name or name == DEFAULT_NAME:
            self.toast(_("WS2812B can't be deleted. Open Edit and use Reset to defaults."))
            return

        def yes():
            err = self.profiles().delete(name)
            if err:
                dialogs.message(self, _("Calibration"), err, True)
                return
            self._cal_refresh(DEFAULT_NAME)
            self.bg(self.client.reload_calibration)
            self.toast(_('Deleted “{name}”.').format(name=name))
        dialogs.confirm(self, _("Delete profile"), _('Delete “{name}”? Zones using it fall back to WS2812B.').format(name=name),
                        yes, yes=_("Delete"), danger=True)

    def _on_backend(self, v):
        self.config.set("color.backend", v)
        self.bg(self.client.refresh)

    def _reset_detection(self):
        self.bg(self.client.reset_detection, lambda r: self.toast(_("Wallpaper detection will start over.")))

    def _forget_all_picks(self):
        dialogs.confirm(self, _("Forget saved colors"), _("Forget the colors you picked for every wallpaper? Zones will "
                                                     "follow each wallpaper's own colors again."),
                        lambda: self.bg(lambda: (self.client.forget_all_wallpaper_colors(),
                                                 self.client.clear_wallpaper_color()),
                                        lambda r: self.toast(_("Saved wallpaper colors forgotten."))),
                        yes=_("Forget"), danger=True)

    def _set_font(self, choice):
        font = "" if choice == _("Google Sans Flex (built in)") else ("system" if choice == _("System font") else choice)
        self.prefs["font"] = font
        save_prefs(self.prefs)
        widgets.STYLE.set_font(font)

    def _set_language(self, name):
        code = next((c for c, n in self._langs if n == name), i18n.DEFAULT)
        if code == (self.prefs.get("language", "") or i18n.DEFAULT):
            return
        self.prefs["language"] = code
        save_prefs(self.prefs)
        self.toast(_("The language changes when the window restarts."), _("Restart"), self._restart_window)

    def _restart_window(self):
        global RESTART
        RESTART = True
        app = self.get_application()
        self.close()
        if app is not None:
            app.quit()

    def _set_reduce_motion(self, on):
        self.prefs["reduce_motion"] = on
        save_prefs(self.prefs)
        widgets.STYLE.set_reduce_motion(on)
        if on:
            self._spinner.stop()

    def _toggle_log(self, on):
        self.config.set("logging.enabled", on)
        self.bg(self.client.reload_config)

    def _show_log(self):
        n = int(self._log_lines.value() or 20)

        def work():
            r = self.client.get_log(n)
            return "\n".join(r.get("lines", [])) if r.get("ok") else _("Couldn't read the log: {error}").format(error=r.get('error'))
        self.bg(work, lambda text: self._log_buf.set_text(text if isinstance(text, str) else
                                                           _("Daemon not reachable: {error}").format(error=text.get('error'))))

    # ============================================================ service tab
    def _build_service(self):
        p = self._service_page
        p.append(section(_("Background daemon"), _("It keeps your lights in sync, also while this window is closed."),
                         10))
        c = card()
        self._svc_status = label(_("Checking…"), ("heading",))
        c.append(self._svc_status)
        r = hbox(8)
        r.append(button(_("Start daemon"), "play_arrow", "filled", self._daemon_start))
        r.append(button(_("Restart daemon"), "restart_alt", "tonal", self._do_restart))
        r.append(button(_("Kill daemon"), "stop", "danger", self._daemon_kill))
        c.append(r)
        c.append(label(_("Killing the daemon stops it completely. Your lights stay on their last colors until you start "
                       "it again."), ("small", "faint"), wrap=True))
        p.append(c)
        self._build_diagnostics(p)

        p.append(section(_("Start the daemon when I log in"), _("One way is enough; more than one does no harm.")))
        c = card()
        c.append(label(_("systemd service"), ("subheading",)))
        self._unit_status = label(_("Checking…"), ("small", "dim"), wrap=True)
        c.append(self._unit_status)
        r = hbox(8)
        r.append(button(_("Enable at login"), "check", "tonal", self._svc_install))
        r.append(button(_("Disable"), "close", "tonal", self._svc_disable))
        r.append(button(_("Remove completely"), "delete", "text", self._svc_remove))
        c.append(r)
        c.append(divider())
        c.append(label(_("Other ways"), ("subheading",)))
        c.append(label(_("Add one of these to your compositor or desktop's own startup config instead of (or as well as) "
                       "systemd."), ("small", "dim"), wrap=True))
        from iridia import autostart
        self._as_snips = [x for x in autostart.snippets() if x["id"] != "systemd"]
        r = hbox(10)
        r.append(label(_("Environment"), ("body", "dim")))
        self._as_dd = Dropdown([x["title"] for x in self._as_snips], self._as_snips[0]["title"],
                               lambda v: self._show_autostart())
        r.append(self._as_dd)
        c.append(r)
        self._as_file = label("", ("small", "dim"), wrap=True, selectable=True)
        c.append(self._as_file)
        tv = Gtk.TextView(editable=False, monospace=True)
        tv.add_css_class("log")
        self._as_buf = tv.get_buffer()
        c.append(tv)
        r = hbox(8)
        r.append(button(_("Copy"), "content_copy", "filled small",
                        lambda: (widgets.copy_text(self, self._as_text), self.toast(_("Copied")))))
        self._as_xdg = button(_("Install XDG autostart"), "add", "tonal small", self._toggle_xdg)
        r.append(self._as_xdg)
        c.append(r)
        p.append(c)
        self._show_autostart()

        p.append(section(_("OpenRGB connection"), _("OpenRGB is a separate program that talks to your LEDs. Iridia needs it "
                                               "running.")))
        c = card()
        self._orgb_status = label(_("Checking…"), ("body",), wrap=True)
        c.append(self._orgb_status)
        r = hbox(10)
        r.append(label(_("Start OpenRGB"), ("body",)))
        self._orgb_method_dd = Dropdown(list(self._orgb_method_labels().values()), None, self._set_orgb_method)
        r.append(self._orgb_method_dd)
        c.append(r)
        self._orgb_login_lbl = label(_("Checking…"), ("small", "dim"), wrap=True)
        c.append(self._orgb_login_lbl)
        self._orgb_others_lbl = label("", ("small", "error-text"), wrap=True)
        self._orgb_others_lbl.set_visible(False)
        c.append(self._orgb_others_lbl)
        self._orgb_hide_btn = button(_("Turn off OpenRGB's own autostart"), "visibility_off", "tonal small",
                                     self._hide_orgb_autostart)
        self._orgb_hide_btn.set_visible(False)
        c.append(hbox(8, self._orgb_hide_btn))
        c.append(divider())
        r = hbox(8)
        r.append(button(_("Reconnect"), "sync", "tonal", lambda: self.bg(self.client.reconnect_openrgb,
                                                                       lambda r: self.toast(_("Reconnecting…")))))
        r.append(button(_("Restart OpenRGB server"), "restart_alt", "danger", self._openrgb_restart))
        c.append(r)
        c.append(label(_("Reconnect is quick and safe to try first. Restart stops and relaunches OpenRGB's SDK server (or "
                       "its systemd service); use it when a device stops responding and Reconnect doesn't bring it "
                       "back. It won't touch an OpenRGB window."), ("small", "faint"), wrap=True))
        p.append(c)

        p.append(section(_("Strips"), _("When a strip stays dark or its settings are a mess.")))
        c = card()
        c.append(hbox(8, button(_("Reset strips to defaults…"), "settings_backup_restore", "danger",
                                self._reset_strips)))
        c.append(label(_("Finds your OpenRGB devices again and sets every strip up the way a new install does: "
                         "switched on, sized, in the wallpaper's colours. Network lights, Favourites and your other "
                         "settings stay."), ("small", "faint"), wrap=True))
        p.append(c)

        p.append(section(_("Diagnostics")))
        c = card()
        c.append(button(_("Run diagnostics"), "troubleshoot", "filled", self._run_diagnostics))
        c.append(label(_("Checks the daemon, OpenRGB, zones, DDC and wallpaper detection in one go, the same thing "
                       "“iridia doctor” prints."), ("small", "faint"), wrap=True))
        p.append(c)

        p.append(section(_("Uninstall")))
        c = card()
        c.append(button(_("Uninstall Iridia…"), "delete", "danger", self._uninstall))
        c.append(label(_("Stops the daemon and removes the service, launcher, icons and program files. You choose whether "
                       "to keep your settings. Same as running “iridia uninstall”."), ("small", "faint"),
                       wrap=True))
        p.append(c)
        self._refresh_orgb_login()

    def _show_autostart(self):
        from iridia import autostart
        title = self._as_dd.value()
        snip = next((x for x in self._as_snips if x["title"] == title), self._as_snips[0])
        warn = ""
        if os.path.sep not in autostart.daemon_command():
            warn = "\n" + _("Couldn't find the iridia-daemon launcher next to Python, so this uses the bare name and "
                             "relies on your login PATH. If it doesn't start, replace it with the full path (run: "
                             "which iridia-daemon).")
        self._as_file.set_label(_('Add this to: {file}').format(file=snip['file']) + warn)
        self._as_text = snip["text"]
        self._as_buf.set_text(snip["text"])
        self._as_xdg.set_visible(snip["id"] == "xdg")
        if snip["id"] == "xdg":
            set_button_text(self._as_xdg, _("Remove XDG autostart") if autostart.xdg_installed() else
                            _("Install XDG autostart"), "delete" if autostart.xdg_installed() else "add")

    def _toggle_xdg(self):
        from iridia import autostart
        if autostart.xdg_installed():
            autostart.xdg_remove()
            self.toast(_("XDG autostart removed"))
        else:
            autostart.xdg_install()
            self.toast(_("XDG autostart installed"))
        self._show_autostart()

    def _cli(self, *args, done=None):
        self.bg(lambda: subprocess.run([_iridia_cli_path(), *args], capture_output=True, text=True), done)

    def _daemon_start(self):
        def done(r):
            if getattr(r, "returncode", 1) != 0:
                dialogs.message(self, _("Daemon"), (r.stderr or r.stdout or "").strip() if hasattr(r, "stderr") else
                                str(r), True)
            GLib.timeout_add(1200, lambda: (self._poll_once(), False)[1])
        self._spinner.start()
        self._cli("daemon", "start", done=done)

    def _daemon_kill(self):
        def done(r):
            if getattr(r, "returncode", 1) != 0:
                dialogs.message(self, _("Daemon"), (getattr(r, "stderr", "") or "").strip() or _("Couldn't stop it."), True)
            GLib.timeout_add(800, lambda: (self._poll_once(), False)[1])
        dialogs.confirm(self, _("Stop the daemon?"),
                        _("Your lights keep their last colours but stop following the wallpaper, the monitor and "
                          "everything else until you start it again."),
                        lambda: self._cli("daemon", "stop", done=done), yes=_("Stop it"), danger=True)

    def _svc_install(self):
        self._cli("service", "install", "--autostart", "systemd", done=lambda r: (
            self.toast(_("Enabled. The daemon now starts at login.")) if getattr(r, "returncode", 1) == 0 else
            dialogs.message(self, _("Service"), _('Install failed:') + '\n' + (getattr(r, 'stderr', '') or '').strip(), True),
            self._render_service_status_now()))

    def _svc_disable(self):
        self.bg(lambda: subprocess.run(["systemctl", "--user", "disable", "iridia-daemon.service"], capture_output=True,
                                       text=True), lambda r: self._render_service_status_now())

    def _svc_remove(self):
        dialogs.confirm(self, _("Remove service"), _("Stop, disable and delete the systemd service (and the app "
                                                "launcher)? Your settings are kept."),
                        lambda: self._cli("service", "remove", done=lambda r: (self.toast(_("Removed.")),
                                                                               self._render_service_status_now())),
                        yes=_("Remove"), danger=True)

    def _check_orgb_login(self):
        from iridia import openrgb_server
        try:
            return openrgb_server.status()
        except Exception as e:
            return {"error": str(e)}

    def _refresh_orgb_login(self):
        self.bg(self._check_orgb_login, lambda st: (setattr(self, "_orgb_login", st), self._render_orgb_login()))

    @staticmethod
    def _orgb_method_labels():
        return {"daemon": _("With Iridia"), "systemd": _("systemd service"), "off": _("I start it myself")}

    def _render_orgb_login(self):
        st = getattr(self, "_orgb_login", None)
        if not st or not hasattr(self, "_orgb_method_dd"):
            return
        labels = self._orgb_method_labels()
        if st.get("error"):
            self._orgb_login_lbl.set_label(st["error"])
            return
        method = st.get("method", "daemon")
        shown = {k: v for k, v in labels.items() if k != "systemd" or st.get("systemd") or method == "systemd"}
        self._orgb_method_dd.set_items(list(shown.values()), labels.get(method))
        live = self._status if "_error" not in self._status else {}
        lines = []
        if not st.get("command") and method != "off":
            lines.append(_("OpenRGB isn't installed, so there is nothing to start."))
        elif method == "daemon":
            lines.append(_("The Iridia daemon starts OpenRGB's server inside your session, and starts it again if "
                           "it stops. Works with or without systemd."))
            ours = live.get("openrgb_ours_pid") or st.get("ours")
            if ours:
                lines.append(_("Running (pid {pid}).").format(pid=ours))
            elif live.get("openrgb_connected"):
                lines.append(_("Running, but not started by Iridia, so Iridia won't restart it."))
        elif method == "systemd":
            lines.append(_("A systemd user service (iridia-openrgb.service) starts it with your graphical "
                           "session."))
            if st.get("graphical_session") is False:
                lines.append(_("Your session doesn't start graphical-session.target, so this service won't start "
                               "at login. Pick “With Iridia” instead."))
            elif st.get("active"):
                lines.append(_("Service: {state}").format(state=st["active"]))
        else:
            lines.append(_("Iridia never starts or restarts OpenRGB. Start its server yourself: the OpenRGB "
                           "window with its SDK server on, or a service."))
        if st.get("window_without_server") and not live.get("openrgb_connected"):
            lines.append(_("The OpenRGB window is open, but its SDK server is off. In OpenRGB: SDK Server tab, "
                           "Start Server."))
        self._orgb_login_lbl.set_label("\n".join(lines))
        others = st.get("others") or []
        warn = method != "off" and bool(others)
        self._orgb_others_lbl.set_visible(warn)
        if warn:
            self._orgb_others_lbl.set_label(_("Also started by: {what}. Two OpenRGB instances fight over the "
                                              "hardware, so Iridia won't start one while that is set up.")
                                            .format(what=", ".join(others)))
        self._orgb_hide_btn.set_visible(warn and bool(st.get("xdg_entries")))

    def _set_orgb_method(self, text):
        method = next((k for k, v in self._orgb_method_labels().items() if v == text), None)
        st = getattr(self, "_orgb_login", None) or {}
        if method is None or method == st.get("method"):
            return

        def run(stop):
            def done(r):
                out = ((getattr(r, "stdout", "") or "") + (getattr(r, "stderr", "") or "")).strip()
                if getattr(r, "returncode", 1) != 0:
                    dialogs.message(self, _("OpenRGB"), out or _("That didn't work"), True)
                else:
                    self.toast(_("OpenRGB start method changed"))
                self._refresh_orgb_login()
            self._orgb_method_dd.set_sensitive(False)
            self._cli("openrgb", "start-method", method, *(["--stop"] if stop else []),
                      done=lambda r: (self._orgb_method_dd.set_sensitive(True), done(r)))
        ours = (self._status.get("openrgb_ours_pid") if "_error" not in self._status else None) or st.get("ours")
        if st.get("method") == "daemon" and method == "off" and ours:
            dialogs.confirm(self, _("OpenRGB"), _("Also stop the OpenRGB server Iridia started? Other programs may "
                                                 "be using it. If you keep it, it runs until you log out."),
                            lambda: run(True), yes=_("Stop it"), no=_("Keep it running"), on_no=lambda: run(False))
        else:
            run(False)

    def _hide_orgb_autostart(self):
        st = getattr(self, "_orgb_login", None) or {}
        files = st.get("xdg_entries") or []
        if not files:
            return
        dialogs.confirm(self, _("Turn off OpenRGB's own autostart"),
                        _("Add “Hidden=true” to {files}, so your desktop no longer starts OpenRGB at login? The file "
                          "stays; delete that line to undo.").format(files=", ".join(files)),
                        lambda: self._cli("openrgb", "hide-autostart",
                                          done=lambda r: (self.toast(_("OpenRGB's autostart is off")),
                                                          self._refresh_orgb_login())),
                        yes=_("Turn off"))

    def _openrgb_restart(self):
        dialogs.confirm(self, _("Restart OpenRGB server"), _("This stops and relaunches the OpenRGB SDK server (about 4 "
                                                        "seconds), which briefly interrupts any other software using it."),
                        lambda: self.bg(self.client.restart_openrgb_server), yes=_("Restart"), danger=True)

    def _reset_strips(self):
        def done(r):
            if r.get("ok"):
                self.toast(_("Strips are back to their defaults"))
            else:
                self.toast(r.get("error") or _("Couldn't reset the strips"))
            self._poll_once()
        dialogs.confirm(self, _("Reset strips to defaults"), _(
            "Every strip from OpenRGB goes back to how a new install sets it up: switched on, sized, in the "
            "wallpaper's first colour. The names, sizes, patterns, brightness and hidden strips you set for "
            "them are lost. Network lights, Favourites and your other settings stay."),
            lambda: self.bg(self.client.reset_strips, done), yes=_("Reset"), danger=True)

    def _run_diagnostics(self):
        reachable = "_error" not in self._status
        dialogs.diagnostics_window(self, diagnostics.run_checks(self._status if reachable else {}, reachable))

    def _uninstall(self):
        from iridia import updater
        if updater.install_kind() == "package":
            rm = updater.package_remove_command()
            dialogs.message(self, _("Uninstall Iridia"), _(
                "Iridia came as a system package, so your package manager removes it{how}. Your settings stay in "
                "~/.config/iridia; delete that folder too to remove them.").format(
                    how=(_(": {cmd}").format(cmd=rm) if rm else "")))
            return
        d = dialogs.Dialog(self, _("Uninstall Iridia"))
        d.body.append(label(_("Uninstall Iridia"), ("title",)))
        d.body.append(label(_("Remove Iridia from this computer? The daemon stops, so your LEDs keep their last colors "
                            "until something else changes them."), ("body", "dim"), wrap=True, chars=56))

        def go(keep):
            d.close()
            args = [_iridia_cli_path(), "uninstall", "--yes"] + (["--keep-settings"] if keep else [])
            try:
                subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                dialogs.message(self, _("Uninstall"), _("Couldn't start the uninstaller: {e}").format(e=e), True)
                return
            self.close()
        d.buttons(button(_("Cancel"), style="text", cb=d.close),
                  button(_("Remove, keep my settings"), style="tonal", cb=lambda: go(True)),
                  button(_("Remove everything"), style="danger", cb=lambda: go(False)))
        d.present()

    def _check_service_status(self):
        try:
            r = subprocess.run(["systemctl", "--user", "is-enabled", "iridia-daemon.service"], capture_output=True,
                               text=True, timeout=3)
            out = (r.stdout or r.stderr).strip().lower()
            if "not-found" in out or "no such file" in out or "not found" in out:
                return "not installed"
            return out.split()[0] if out else "unknown"
        except Exception:
            return "unknown"

    def _render_service_status_now(self):
        self.bg(self._check_service_status, lambda st: (self._status.__setitem__("_service_status", st),
                                                        self._render_daemon_status()))

    def _render_daemon_status(self):
        if "_error" in self._status:
            self._svc_status.set_label(_("Daemon stopped"))
            self._svc_status.remove_css_class("ok-text")
            self._svc_status.add_css_class("error-text")
        else:
            who = self._status.get("started_by")
            if who:
                text = _("Running (pid {pid}, started by {who})").format(pid=self._status.get("pid", "?"), who=who)
            else:
                by = _("by systemd") if self._status.get("managed_by") == "systemd" else _("without systemd")
                text = _('Running (pid {pid}, started {by})').format(pid=self._status.get('pid', '?'), by=by)
            self._svc_status.set_label(text)
            self._svc_status.remove_css_class("error-text")
            self._svc_status.add_css_class("ok-text")
        self._render_orgb_login()
        st = self._status.get("_service_status", "checking…")
        self._unit_status.set_label({"enabled": _("Enabled. The daemon starts automatically when you log in."),
                                     "disabled": _("Installed but not enabled. It won't start at login."),
                                     "not installed": _("Not installed. Click “Enable at login” to set it up.")
                                     }.get(st, _("systemd status: {status}").format(status=st))
                                    + ("\n" + _("Your session doesn't start graphical-session.target, so the service "
                                                 "won't start the daemon at login. Use one of the other ways below.")
                                       if st == "enabled" and (getattr(self, "_orgb_login", None) or {})
                                       .get("graphical_session") is False else ""))

    # ============================================================ header actions
    def _toggle_freeze(self):
        want = not self._frozen
        self.bg(lambda: (self.client.freeze(want), self.client.status())[1],
                lambda st: (setattr(self, "_status", st), self._update_ui(),
                            self.toast(_("Colors frozen. Wallpaper changes are ignored.") if want else
                                       _("Colors follow the wallpaper again."))))

    def refresh_soon(self):
        """Ask the daemon for a fresh status now (after a change), instead of waiting for the poll."""
        self.bg(self.client.status, lambda st: self._apply_status(st) if isinstance(st, dict) and st.get("ok") else None)

    def _do_refresh(self):
        self.bg(self.client.refresh, lambda r: self._poll_once())

    def _do_restart(self):
        self.bg(self.client.restart, lambda r: self.toast(_("Daemon restarting…")))

    # ============================================================ seed / theme
    @staticmethod
    def _seed_cache_path():
        return os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "iridia", "gui_seed")

    def _load_seed(self):
        try:
            with open(self._seed_cache_path()) as f:
                return theme.clean_seed(f.read().strip())
        except OSError:
            return theme.DEFAULT_SEED

    def _save_seed(self, h):
        try:
            p = self._seed_cache_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(h)
        except OSError:
            pass

    def _maybe_reseed(self, led_hex):
        if not led_hex or len(led_hex) != 6:
            return
        if theme.seed_distance(led_hex, self._seed) < 45:
            self._pending_seed, self._pending_count = None, 0
            return
        if led_hex == self._pending_seed:
            self._pending_count += 1
        else:
            self._pending_seed, self._pending_count = led_hex, 1
        idle = time.time() - self._last_activity > 2
        if self._pending_count >= 2 and time.time() - self._last_reseed > 8 and idle:
            self._last_reseed = time.time()
            self._seed = led_hex
            self._pending_seed, self._pending_count = None, 0
            self._save_seed(led_hex)
            widgets.STYLE.set_seed(led_hex, on_frame=widgets.repaint_all)

    # ============================================================ polling
    def _poll_loop(self):
        while self._running:
            try:
                resp = self.client.status()
                if resp.get("ok"):
                    if self._poll_count % 15 == 0:
                        self._orgb_login = self._check_orgb_login()
                    if self._poll_count % 5 == 0:
                        resp["_service_status"] = self._check_service_status()
                    else:
                        resp["_service_status"] = self._status.get("_service_status", "checking…")
                    self._poll_count += 1
                    st = resp
                else:
                    st = {"_error": resp.get("error", "daemon not running")}
            except Exception:
                st = {"_error": "daemon not running"}
            # above the animated previews, so a busy window still shows the daemon's state at once
            GLib.idle_add(self._apply_status, st, priority=GLib.PRIORITY_DEFAULT)
            # every 2 s while you use the window, every 6 s while it's in the background (and at
            # once when it comes back to the front)
            self._poll_wake.wait(2 if self._in_front else 6)
            self._poll_wake.clear()

    def _apply_status(self, st):
        if self._pause_n == 0:
            self._status = st
            self._update_ui()
        return False

    def _poll_once(self):
        def work():
            try:
                r = self.client.status()
                st = r if r.get("ok") else {"_error": r.get("error", "daemon not running")}
            except Exception:
                st = {"_error": "daemon not running"}
            st["_service_status"] = self._check_service_status()
            return st
        self.bg(work, lambda st: (setattr(self, "_status", st), self._update_ui()))

    def _update_ui(self):
        if self._pause_n:
            return
        st = self._status
        if "_error" in st:
            self._chip.set(_("Daemon not running"), "error")
            self._spinner.stop()
            self._show_daemon_down()
            self._render_daemon_status()
            self._chip.set_visible(True)
            self._hero.title.set_label(_("The daemon isn't running"))
            self._hero.sub.set_label(_("Start it from the Service page."))
            self._hero.light.set_state([], 0)
            return
        self._spinner.stop()
        if self._down:
            self._down = False
            self._clear(self._dev_box)
            self._last_device_keys = None
        colors = list(st.get("extracted_colors", []))
        wallpaper = st.get("wallpaper") or ""
        dominant = st.get("led_color") or (colors[0] if colors else "00aa66")
        # the daemon's stand-in before it has any colours is a dull brown: the window keeps its own blue
        self._maybe_reseed(theme.DEFAULT_SEED if dominant == "642107" else dominant)
        missing = st.get("openrgb_missing_devices", [])
        night = st.get("night") or {}
        self._apply_session(st.get("session"))
        self._apply_notify(st.get("notify"), st.get("device_configs") or {})
        if not st.get("openrgb_connected"):
            self._chip.set(_("OpenRGB not connected"), "error")
        elif missing:
            self._chip.set(_("Can't see: {devices}").format(devices=', '.join(missing)), "error")
        elif night.get("active"):
            self._chip.set(_('Night mode until {time}').format(time=night.get('end')), "warn")
        else:
            self._chip.set(_("OpenRGB connected"), "ok")
        self._chip.set_visible(True)
        frozen = bool(st.get("frozen"))
        if frozen != self._frozen:
            self._frozen = frozen
            set_button_text(self._freeze_btn, _("Frozen") if frozen else _("Freeze colours"), "ac_unit")
            (self._freeze_btn.add_css_class if frozen else self._freeze_btn.remove_css_class)("toggled")
        wp = os.path.basename(wallpaper) if wallpaper else _("No wallpaper detected yet")
        self._hero.update(st, None, frozen)
        # rows
        r = self._rows
        r["wallpaper"].set_label(wp)
        r["dominant"].set_label(f"#{colors[0]}" if colors else "-")
        r["openrgb"].set_label(_("Connected") if st.get("openrgb_connected") else _("Not connected"))
        mon_name = next((d.get("name") for d in st.get("ddc_displays") or []
                         if d.get("bus") == st.get("ddc_bus") and d.get("name")), None)
        r["ddc"].set_label(_("Following the screen's backlight") if st.get("ddc_source") == "backlight"
                           else (mon_name or _("Available")) if st.get("ddc_available") else _("Not available"))
        modes = {z.get("mode", "full") for z in self._all_zone_cfgs(st.get("device_configs", {}))}
        r["mode"].set_label(MODE_LABELS.get(next(iter(modes)), MODE_LABELS["full"]) if len(modes) == 1 else _("Mixed") if modes else MODE_LABELS["full"])
        r["freeze"].set_label(_("Frozen (wallpaper changes are ignored)") if frozen else _("Following the wallpaper"))
        if not night.get("enabled"):
            nt = _("Off")
        elif night.get("active"):
            nt = _("On until {end}, brightness capped at {cap}%").format(end=night.get('end'), cap=night.get('cap'))
        else:
            nt = _("Scheduled {start} to {end} (cap {cap}%)").format(start=night.get('start'), end=night.get('end'), cap=night.get('cap'))
        r["night"].set_label(nt)
        nov = len(st.get("overlays") or {})
        r["lights"].set_label((_("Off (PC asleep)") if st.get("asleep") else
                               _("Off (turned off by command)") if st.get("lights_off") else _("On"))
                              + (', ' + ngettext('{n} strip changed by a keybind (see Keybinds)', '{n} strips changed by a keybind (see Keybinds)', nov).format(n=nov)
                                 if nov else ""))
        r["backend"].set_label(st.get("color_backend", "auto"))
        self._extract_live.set_label(
            _('Right now: wallpaper found via “{found}”{cached}, colors extracted via “{engine}”.').format(found=st.get('wallpaper_backend') or _('nothing yet'), cached=_(' (cached)') if st.get('wallpaper_backend_cached') else '', engine=st.get('color_backend_used') or _('n/a (cached or not yet run)')))
        profs = st.get("calibration_profiles")
        if profs:
            ZoneCard.PROFILES = list(profs)
        devices = st.get("device_configs", {})
        choice = self._everything_choice(devices)
        custom = list(st.get("custom_colors", []))
        widgets.set_exact_colors(st.get("exact_colors", []))
        sk = (tuple(colors), repr(choice), tuple(custom))
        if sk != self._last_swatch_key:
            if self._last_swatch_key is not None and tuple(custom) != self._last_swatch_key[2]:
                QuickColors.refresh_all()
            self._last_swatch_key = sk
            self._render_swatches(colors, choice, custom)
        self._render_correction(st.get("correction") or {})
        keys = self._device_keys(devices)
        if keys != self._last_device_keys:
            self._last_device_keys = keys
            self._rebuild_devices(devices, colors, custom)
        else:
            self._sync_devices(devices, colors, custom)
        self._apply_hw(st.get("devices") or [])
        self._net_card.update(st.get("netlights"))
        self._canvas_indicator(st)
        self._apply_ddc(st)
        self._sync_animation_settings(st)
        for k, info in (st.get("strip_info") or {}).items():
            c = self._zone_cards.get(k)
            if c is not None:
                c.set_strip_info(info)
        self._mark_notify_leds(st.get("notify") or {})
        self._layout_tab.update_status(st)
        if getattr(self, "_canvas_editor", None) is not None:
            self._canvas_editor.update_status(st)
        self._keybinds.update_status(st)
        self._scenes.update_status(st)
        self._canvas.update_status(st)
        self.favorites.update_status(st)
        favs = {t.get("key") for t in st.get("favorites") or [] if t.get("type") == "device"}
        for k, c in self._zone_cards.items():
            c.set_favorite(k in favs)
        self._render_daemon_status()
        if st.get("openrgb_connected"):
            self._orgb_status.set_label(_('Connected, but not seeing: {devices}').format(devices=', '.join(missing)) if missing else
                                        _("Connected. All configured devices visible."))
        else:
            self._orgb_status.set_label(_("Not connected.") + " " + (st.get("openrgb_last_error") or ""))

    def _on_close(self, *_a):
        self._running = False
        self._poll_wake.set()
        return False

    def _front_changed(self):
        self._in_front = self.is_active()
        if self._in_front:
            self._poll_wake.set()           # fresh state as soon as you come back

    def _watch_surface(self):
        """Minimized (or, GTK 4.12+, suspended by the compositor): no preview frames."""
        surface = self.get_surface()
        if surface is None or not hasattr(surface, "get_state"):
            return
        hidden_bits = 0
        for name in ("MINIMIZED", "SUSPENDED"):
            hidden_bits |= int(getattr(Gdk.ToplevelState, name, 0))

        def changed(*_a):
            fx.set_hidden(bool(int(surface.get_state()) & hidden_bits))
        surface.connect("notify::state", changed)


class IridiaApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=getattr(Gio.ApplicationFlags, "DEFAULT_FLAGS", Gio.ApplicationFlags.FLAGS_NONE))
        self.win = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(assets.ICON_NAME)
        settings = Gtk.Settings.get_default()
        if settings is not None:
            scheme = getattr(Gtk, "InterfaceColorScheme", None)
            if scheme is not None and settings.find_property("gtk-interface-color-scheme"):
                settings.set_property("gtk-interface-color-scheme", scheme.DARK)     # GTK 4.20+
            else:
                settings.set_property("gtk-application-prefer-dark-theme", True)
            if settings.find_property("gtk-label-select-on-focus"):
                # text is selectable: moving through the window with Tab mustn't highlight all of it
                settings.set_property("gtk-label-select-on-focus", False)

    def do_activate(self):
        if self.win is None:
            self.win = IridiaWindow(self)
        self.win.present()


RESTART = False


def main():
    GLib.set_prgname(APP_ID)          # X11 WM_CLASS, so launchers group the window with Iridia
    GLib.set_application_name("Iridia")
    fonts.register()
    app = IridiaApp()
    rc = app.run(sys.argv[:1])
    if RESTART:
        # language changed: start a fresh window process (the strings are loaded at start)
        os.execv(sys.executable, [sys.executable, "-m", "iridia.gui"])
    return rc


if __name__ == "__main__":
    sys.exit(main())
