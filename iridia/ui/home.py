"""Home: what your lights show right now (the backlight), the wallpaper's colours to pick from, and your
Favourites underneath."""

import math
import os
import threading

import cairo

from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

from iridia.colors import resolve_colors
from iridia.i18n import _
from iridia.theme import hex_rgb
from iridia.ui import widgets
from iridia.ui.layout_notify import MiniSlider
from iridia.ui.widgets import Dropdown, Swatch, button, hbox, icon, label, rgb, themed, vbox

RADIUS = 28


def _rounded(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def lit_colors(st: dict, limit: int = 8) -> list[str]:
    """The colours your strips show now, one per strip (its first colour), each once, in order: what
    the backlight glows with. Strips Iridia doesn't control, hidden ones and switched-off ones aren't
    counted; with none, the wallpaper's own colours."""
    extracted = list(st.get("extracted_colors") or [])
    out = []
    for dc in (st.get("device_configs") or {}).values():
        if not isinstance(dc, dict) or not dc.get("enabled", True):
            continue
        zones = dc.get("zones") or {}
        for zc in (zones.values() if zones else [dc]):
            if not isinstance(zc, dict) or not zc.get("enabled", True) or zc.get("hands_off") or zc.get("hidden"):
                continue
            cols = resolve_colors(zc.get("pattern_colors", [0]), extracted)
            if cols and cols[0] not in out:
                out.append(cols[0])
    return (out or extracted)[:limit]


class Backlight(Gtk.DrawingArea):
    """The hero's background: a dark panel with your lights' colours glowing up from under its bottom
    edge, like a bias light behind a screen, and the strip itself as a thin line of those colours."""

    def __init__(self):
        super().__init__()
        themed(self)
        self.colors: list[str] = []
        self.level = 1.0
        self.set_draw_func(self._draw)
        self.set_hexpand(True)

    def set_state(self, colors, level):
        colors, level = list(colors), max(0.0, min(1.0, level))
        if colors != self.colors or abs(level - self.level) > 0.01:
            self.colors, self.level = colors, level
            self.queue_draw()

    def _draw(self, _a, cr, w, h):
        _rounded(cr, 0, 0, w, h, RADIUS)
        cr.clip()
        cr.set_source_rgb(*rgb("SURFACE_CONTAINER"))
        cr.paint()
        cols = self.colors or []
        n = len(cols)
        if not n:
            return
        # each colour glows from its own place along the bottom; dimmer lights glow less
        strength = 0.18 + 0.5 * self.level
        reach = max(h * 1.15, w / n * 0.95)
        for i, c in enumerate(cols):
            r, g, b = hex_rgb(c)
            x = w * (i + 0.5) / n
            grad = cairo.RadialGradient(x, h + reach * 0.18, 0, x, h + reach * 0.18, reach)
            grad.add_color_stop_rgba(0.0, r, g, b, strength)
            grad.add_color_stop_rgba(0.45, r, g, b, strength * 0.35)
            grad.add_color_stop_rgba(1.0, r, g, b, 0.0)
            cr.set_source(grad)
            cr.paint()
        # the strip: a thin line of the colours along the bottom edge
        seg = w / n
        for i, c in enumerate(cols):
            r, g, b = hex_rgb(c)
            cr.set_source_rgba(r, g, b, 0.35 + 0.65 * self.level)
            cr.rectangle(i * seg, h - 3, seg + 0.5, 3)
            cr.fill()


def _cover(pb, w, h):
    """The middle of an image, scaled to fill w x h."""
    sw, sh = pb.get_width(), pb.get_height()
    k = max(w / sw, h / sh)
    tw, th = max(1, int(sw * k + 0.5)), max(1, int(sh * k + 0.5))
    scaled = pb.scale_simple(tw, th, GdkPixbuf.InterpType.BILINEAR)
    return scaled.new_subpixbuf((tw - w) // 2, (th - h) // 2, w, h)


class Thumb(Gtk.DrawingArea):
    """The wallpaper, small, with rounded corners: read off the main thread (a big image takes a moment)
    at the screen's own scale, and drawn at a fixed size (an image widget would size itself by the
    image's pixels, twice as big on a 2x screen)."""

    W, H = 176, 104

    def __init__(self):
        super().__init__()
        self.set_content_width(self.W)
        self.set_content_height(self.H)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)
        self._path = None
        self._pb = None
        self._k = 1

    def show_path(self, path):
        if path == self._path:
            return
        self._path = path
        if not path or not os.path.isfile(path):
            self._pb = None
            self.set_visible(False)
            return
        k = max(1, self.get_scale_factor())

        def load():
            try:
                src = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, -1, self.H * k * 2, True)
                pb = _cover(src, self.W * k, self.H * k)
            except GLib.Error:
                pb = None
            GLib.idle_add(done, pb)

        def done(pb):
            if path == self._path:
                self._pb, self._k = pb, k
                self.set_visible(pb is not None)
                self.queue_draw()
            return False
        threading.Thread(target=load, daemon=True).start()

    def _draw(self, _a, cr, w, h):
        if self._pb is None:
            return
        _rounded(cr, 0, 0, w, h, 14)
        cr.clip()
        cr.scale(1 / self._k, 1 / self._k)
        Gdk.cairo_set_source_pixbuf(cr, self._pb, 0, 0)
        cr.paint()


class Hero(Gtk.Overlay):
    """What your lights are doing: the wallpaper and its colours (click one to use it everywhere),
    brightness, Freeze and the lights' power."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.set_valign(Gtk.Align.START)
        self.add_css_class("backlight-hero")
        self.light = Backlight()
        self.set_child(self.light)
        body = vbox(14)
        for m in ("top", "start", "end"):
            getattr(body, f"set_margin_{m}")(22)
        body.set_margin_bottom(26)
        self.add_overlay(body)
        self.set_measure_overlay(body, True)

        top = hbox(18)
        self.thumb = Thumb()
        top.append(self.thumb)
        words = vbox(2, hexpand=True)
        words.set_valign(Gtk.Align.CENTER)
        self.title = label(_("Waiting for the daemon…"), ("display-s",), wrap=True, chars=22)
        self.sub = label("", ("body", "dim"), wrap=True, chars=26)
        for lbl in (self.title, self.sub):               # break between words only, so a squeezed column stays readable
            lbl.set_wrap_mode(Pango.WrapMode.WORD)
        words.append(self.title)
        words.append(self.sub)
        top.append(words)
        from iridia.ui.canvas_tab import MiniRoom
        self.mini = MiniRoom()
        self.mini.set_tooltip_text(_("Your layout, as the LEDs are lit now. Click to open the canvas."))
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: app._tabs["canvas"].set_active(True))
        self.mini.add_controller(click)
        self.mini.set_cursor_from_name("pointer")
        top.append(self.mini)
        body.append(top)
        self._body, self._top = body, top

        self.swatches = hbox(8)
        self.swatches.set_valign(Gtk.Align.CENTER)
        row = hbox(10)
        row.append(self.swatches)
        row.append(button(None, "colorize", "tonal small circle", app._pick_custom_color,
                          tooltip=_("Pick any colour for all your lights")))
        body.append(row)

        bottom = hbox(12)
        bottom.append(icon("light_mode", classes=("dim",)))
        # every light's brightness, as on a phone: moving it sets their own and stops them following
        # the monitor (the Favourites cards and Devices rows work the same)
        self.wave = MiniSlider("", 0, 100, 100, 5, "%", self._set_brightness)
        self.wave.scale.set_size_request(200, -1)
        self.wave._lbl.set_width_chars(5)
        self.wave.set_hexpand(False)
        self.wave.set_tooltip_text(_("Brightness of all your lights. Moving it stops them following the monitor."))
        self.wave.scale.update_property([Gtk.AccessibleProperty.LABEL], [_("Brightness of all your lights")])
        bottom.append(self.wave)
        self._spacer = Gtk.Box(hexpand=True)
        bottom.append(self._spacer)
        self._canvas_ids: list[str] = []                # "" is canvas off, else a preset's id
        self._canvas_names: list[str] = []
        self.canvas_pick = Dropdown([_("Canvas off")], _("Canvas off"), self._pick_canvas,
                                placeholder=_("Custom canvas"))
        self.canvas_pick.add_css_class("medium")
        self.canvas_pick.set_tooltip_text(_("What the strips show: their own looks, or one of your canvas presets"))
        bottom.append(self.canvas_pick)
        app._freeze_btn = button(_("Freeze colours"), "ac_unit", "tonal medium", app._toggle_freeze,
                                 tooltip=_("Keep these colours when the wallpaper changes"))
        app._freeze_btn.set_valign(Gtk.Align.CENTER)
        bottom.append(app._freeze_btn)
        self.power = button(None, "power_settings_new", "small circle power on glow", self._toggle_power)
        self.power.set_valign(Gtk.Align.CENTER)
        bottom.append(self.power)
        body.append(bottom)
        self._bottom = bottom
        self._tail = [self.canvas_pick, app._freeze_btn, self.power]
        self._row2 = hbox(12)                           # in a narrow window these move here, under the brightness
        self._row2.set_visible(False)
        body.append(self._row2)
        self._compact = False
        self.add_tick_callback(self._watch)
        self._off = False

    COMPACT_BELOW, ROOMY_ABOVE = 1100, 1160             # window px; the gap stops it flipping back and forth at the edge

    def _watch(self, _w, _clock):
        # the window's width, not this card's: a page wider than the window is just cut off, so it can't tell
        w = self.app.get_width()
        if w > 1:
            self._fit(w)
        return GLib.SOURCE_CONTINUE

    def _fit(self, w):
        """A narrow window: the neon room drops under the title and the buttons wrap to a second row, so nothing is
        cut off at the right and the room stays as big as the card allows."""
        compact = w < self.COMPACT_BELOW or (self._compact and w < self.ROOMY_ABOVE)
        if compact == self._compact:
            return
        self._compact = compact
        mini, top, body = self.mini, self._top, self._body
        top.remove(mini)
        if compact:
            body.insert_child_after(mini, top)
            mini.set_content_width(300)
            mini.set_hexpand(True)
        else:
            top.append(mini)
            mini.set_content_width(520)
            mini.set_hexpand(False)
        for wd in self._tail:
            wd.get_parent().remove(wd)
            (self._row2 if compact else self._bottom).append(wd)
        self._spacer.set_visible(not compact)
        self._row2.set_visible(compact)

    def set_presets(self, presets: list[dict], active: str, on: bool):
        """The dropdown's choices: canvas off, then each preset; active is the preset playing, and on says the canvas
        is playing (without a preset, it's a custom canvas)."""
        off = _("Canvas off")
        names = [off]
        for p in presets:                               # two presets can share a name: the list needs them apart
            n, k = p["name"], 2
            while n in names:
                n, k = f"{p['name']} ({k})", k + 1
            names.append(n)
        self._canvas_ids = [""] + [p["id"] for p in presets]
        self._canvas_names = names
        shown = names[self._canvas_ids.index(active)] if on and active and active in self._canvas_ids else "" if on else off
        self.canvas_pick.set_items(names, shown)

    def _pick_canvas(self, name: str):
        c = self.app.client
        pid = self._canvas_ids[self._canvas_names.index(name)] if name in self._canvas_names else ""
        self.app.bg((lambda: c.canvas_preset(action="apply", id=pid)) if pid else (lambda: c.set_canvas(enabled=False)),
                    lambda r: r.get("ok") is False and self.app.toast(r.get("error", "")))

    def _set_brightness(self, v):
        c = self.app.client
        self.app.bg(lambda: (c.set_all("brightness_sync", False), c.set_all("manual_brightness", int(v))),
                    lambda _r: self.app._poll_once())

    def _toggle_power(self):
        on = self._off
        self._show_power(on)
        self.app.bg(lambda: self.app.client.lights(on), lambda _r: self.app._poll_once())

    def _show_power(self, on):
        self._off = not on
        self.power.remove_css_class("off" if on else "on")
        self.power.add_css_class("on" if on else "off")
        self.power.set_tooltip_text(_("Lights on: click to turn them off") if on else
                                    _("Lights off: click to turn them on"))

    def update(self, st: dict, choice, frozen: bool):
        wallpaper = st.get("wallpaper") or ""
        night = st.get("night") or {}
        off = bool(st.get("lights_off") or st.get("asleep"))
        brightness = st.get("brightness") or 0
        cv = st.get("canvas") or {}
        playing = bool(cv.get("enabled")) and any(x.get("running") and not x.get("hidden") for x in cv.get("layers", []))
        preset = next((x.get("name") for x in cv.get("presets", []) if x.get("id") == cv.get("preset")), "")
        # what the lights are doing, not the wallpaper's file name (downloaded files keep names that mean nothing)
        if st.get("asleep"):
            head, sub = _("Asleep"), _("Off while the PC sleeps")
        elif st.get("lights_off"):
            head, sub = _("Lights off"), _("Use the power button to turn them on")
        elif playing:
            head, sub = _("Canvas is playing"), preset or _("Your own mix of patterns")
        elif frozen:
            head, sub = _("Colours frozen"), _("A new wallpaper won't change them")
        elif night.get("active"):
            head, sub = _("Night mode"), _("Until {time}, at most {cap}%").format(time=night.get("end"), cap=night.get("cap"))
        elif not wallpaper:
            head, sub = _("Your colours"), _("Used until Iridia finds your wallpaper")
        else:
            head, sub = _("Following your wallpaper"), _("Your lights match its colours")
        self.title.set_label(head)
        self.thumb.set_tooltip_text(os.path.basename(wallpaper) if wallpaper else None)
        self.sub.set_label(sub)
        self.thumb.show_path(wallpaper)
        self.wave.set_quiet(int(brightness))
        if self._off != off:
            self._show_power(not off)
        level = 0.0 if off else brightness / 100
        self.light.set_state(lit_colors(st), level)

    def set_swatches(self, colors, choice):
        # rebuilding the row must not lose the keyboard: the swatch that had focus gets it back
        focus_at = None
        c, i = self.swatches.get_first_child(), 0
        while c is not None:
            if c.has_focus():
                focus_at = i
            c, i = c.get_next_sibling(), i + 1
        widgets.clear(self.swatches)
        for i, c in enumerate(colors[:8]):
            self.swatches.append(Swatch(c, 36, bool(choice) and choice.get("index") == i,
                                        on_click=lambda i=i: self.app._set_color_choice(index=i),
                                        tooltip=_("Wallpaper colour {n} (#{hex}): use it on all your lights")
                                        .format(n=i + 1, hex=c)))
        if not colors:
            self.swatches.append(label(_("No colours yet"), ("small", "faint")))
        if focus_at is not None:
            c, i = self.swatches.get_first_child(), 0
            while c is not None and i < focus_at:
                c, i = c.get_next_sibling(), i + 1
            if c is not None:
                c.grab_focus()

