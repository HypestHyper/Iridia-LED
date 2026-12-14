"""The Canvas tab: clips (videos and GIFs) placed on the room as set up on the Layout page. Each LED
shows the pixel of the top clip that covers it. The daemon decodes and sends (iridia/canvas.py); this
page imports clips into a library, places them on a preview of the room, and tunes them."""

import base64
import colorsys
import math
import os
import time

import cairo
from gi.repository import Gdk, GLib, Gtk

from iridia import canvas
from iridia import layout as layout_mod
from iridia.i18n import _
from iridia.ui import dialogs, serial
from iridia.ui.layout_notify import MiniSlider
from iridia.ui.scenes_tab import strip_list as _all_strips
from iridia.ui.widgets import (Dropdown, Group, Swatch, button, card, clear, hbox, icon, label, section, switch_row,
                               themed, vbox, wrap_row)

VIDEO_PATTERNS = ("*.mp4", "*.mkv", "*.webm", "*.mov", "*.avi", "*.gif", "*.webp", "*.m4v")
LIVE = _("Same as the Layout page")
TURN_GAP = 30           # pixels from the clip's top edge to its turning handle
HANDLE_HIT = 11         # pixels around a handle that count as on it
PREVIEW_MS = 100
SEND_MS = 120
HOLD_SEC = 3.0                  # how long an edit stays shown over a status that may predate it


def default_tick(sl, default: float, lo: float, hi: float):
    """A small notch under a slider where its default value is."""
    parent = sl.scale.get_parent()
    ov = Gtk.Overlay(hexpand=True)
    parent.insert_child_after(ov, parent.get_first_child())
    parent.remove(sl.scale)
    ov.set_child(sl.scale)
    tick = Gtk.DrawingArea(can_target=False)
    frac = (default - lo) / (hi - lo)

    def draw(_a, cr, w, h):
        x = 6 + frac * (w - 12)
        cr.set_source_rgba(1, 1, 1, 0.55)
        cr.rectangle(x - 1, h / 2 + 11, 2, 6)
        cr.fill()
    tick.set_draw_func(draw)
    ov.add_overlay(tick)

    def snap(scale):                                         # close to the default: it clicks onto it
        v = scale.get_value()
        if v != default and abs(v - default) <= (hi - lo) * 0.008:
            scale.set_value(default)
    sl.scale.connect("value-changed", snap)


def paint_pattern(cr, surf, rect, rot, crop, ox, oy, s, alpha):
    """A pattern as it lies on the room (turned, cropped), for a view where room x is ox + x * s."""
    left, top, rw, rh = rect
    cr.save()
    cr.translate(ox + (left + rw / 2) * s, oy + (top + rh / 2) * s)
    cr.rotate(math.radians(rot))
    cr.translate(-rw * s / 2, -rh * s / 2)
    cr.rectangle(crop[0] * rw * s, crop[1] * rh * s, (1 - crop[0] - crop[2]) * rw * s, (1 - crop[1] - crop[3]) * rh * s)
    cr.clip()
    cr.scale(rw * s / surf.get_width(), rh * s / surf.get_height())
    cr.set_source_surface(surf, 0, 0)
    cr.paint_with_alpha(alpha)
    cr.restore()


class MiniRoom(Gtk.DrawingArea):
    """A small picture of the layout with its LEDs in the colours they get now (for the Home card)."""

    def __init__(self):
        super().__init__(content_width=520, content_height=190, valign=Gtk.Align.CENTER)
        self.dots, self.room = [], (0.0, 0.0, 1.0, 1.0)
        self.set_draw_func(self._draw)

    @staticmethod
    def _lift(rgb):
        """The colour as it looks at full brightness: dark ones come up (same hue), black stays dark."""
        m = max(rgb)
        if m <= 0:
            return rgb
        k = 255 * (m / 255) ** 0.45 / m
        lit = [min(255, c * k) for c in rgb]
        luma = 0.2126 * lit[0] + 0.7152 * lit[1] + 0.0722 * lit[2]
        gain = min(1.7, max(1.0, 150.0 / luma)) if luma > 0 else 1.0      # blues and violets look dim at the same value
        return tuple(min(255, round(c * gain)) for c in lit)

    @staticmethod
    def _hot(rgb, white, comp):
        """A colour washed toward white, with a share of its opposite hue (softly saturated): the accent down the middle
        of a neon tube, which makes the tube read brighter than the colour around it."""
        h = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))[0]
        opp = colorsys.hsv_to_rgb((h + 0.5) % 1.0, 0.30, 1.0)
        return tuple(((c + (255 - c) * white) / 255) * (1 - comp) + o * comp for c, o in zip(rgb, opp))

    def set_dots(self, dots, room):
        self.dots = [(d[0], d[1], self._lift(d[2]), d[3] if len(d) > 3 else 0) for d in dots if d[2] is not None]
        self.room = room
        if self.get_mapped():
            self.queue_draw()

    def _draw(self, _a, cr, w, h):
        x0, y0, x1, y1 = self.room
        bw, bh = max(x1 - x0, 1.0), max(y1 - y0, 1.0)
        pad = 34                                           # room for the glow past the outer LEDs
        s = min((w - 2 * pad) / bw, (h - 2 * pad) / bh)
        ox, oy = (w - bw * s) / 2 - x0 * s, (h - bh * s) / 2 - y0 * s
        d = self.dots
        near = [math.hypot(d[k][0] - d[k + 1][0], d[k][1] - d[k + 1][1]) * s for k in range(len(d) - 1)]
        med = sorted(near)[len(near) // 2] if near else 10.0
        lines, cur = [], []                                    # each strip's LEDs in a row, cut where a gap is hidden
        for k, dot in enumerate(d):
            if cur and (dot[3] != cur[-1][3] or near[k - 1] > 8 * med):
                lines.append(cur)
                cur = []
            cur.append(dot)
        if cur:
            lines.append(cur)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        lines = [self._rounded(line, s, med) for line in lines]
        # a soft falloff (many thin steps), then the tube, then a thin hot core that fades into its colour:
        # each step is drawn flat and then added to the picture, so joints don't show
        steps = [(30.0 - 2.0 * k, 0.065) for k in range(10)] + [(8.0, 0.40, 0.0, 0.0),             # a soft, wide glow, then the tube
                                                                (4.0, 0.32, 0.30, 0.08), (1.4, 0.34, 0.55, 0.14)]   # and a pale hot centre
        for width, alpha, *mix in steps:
            white, comp = mix if mix else (0.0, 0.0)
            cr.push_group()
            cr.set_line_width(width)
            for line in lines:
                if len(line) == 1:
                    x, y, rgb, _sid = line[0]
                    cr.set_source_rgb(*self._hot(rgb, white, comp))
                    cr.arc(ox + x * s, oy + y * s, width / 2, 0, 6.2832)
                    cr.fill()
                    continue
                for a, b in zip(line, line[1:]):               # a gradient per piece: every LED's colour shows
                    grad = cairo.LinearGradient(ox + a[0] * s, oy + a[1] * s, ox + b[0] * s, oy + b[1] * s)
                    for t, c in ((0.0, a[2]), (1.0, b[2])):
                        grad.add_color_stop_rgb(t, *self._hot(c, white, comp))
                    grad.set_extend(cairo.EXTEND_PAD)             # the round ends keep the colour: no pinch at the joints
                    cr.set_source(grad)
                    cr.move_to(ox + a[0] * s, oy + a[1] * s)
                    cr.line_to(ox + b[0] * s, oy + b[1] * s)
                    cr.stroke()
            cr.pop_group_to_source()
            cr.set_operator(cairo.OPERATOR_ADD)             # light adds up; the layers add to about 1, so the colour isn't washed out
            cr.paint_with_alpha(alpha)
            cr.set_operator(cairo.OPERATOR_OVER)

    @staticmethod
    def _rounded(line, s, med):
        """The same row of LEDs with its sharp corners taken off a little: each point is pulled a quarter of the way
        toward each neighbour (less than one LED), the ends staying put."""
        if len(line) < 3:
            return line
        out = [line[0]]
        for k in range(1, len(line) - 1):
            a, b, c = line[k - 1], line[k], line[k + 1]
            out.append(((a[0] + c[0]) / 4 + b[0] / 2, (a[1] + c[1]) / 4 + b[1] / 2, b[2], b[3]))
        out.append(line[-1])
        return out


def strip_list(st: dict) -> list[tuple]:
    """The strips a clip can light: Iridia's own, not ones it leaves alone (Govee, on demand)."""
    devs = st.get("device_configs") or {}
    out = []
    for k, name in _all_strips(st):
        dev, _sep, zn = k.partition("|")
        zc = ((devs.get(dev) or {}).get("zones") or {}).get(zn) if zn else None
        if not any((x or {}).get(f) for x in (devs.get(dev), zc) for f in ("hands_off", "on_demand")):
            out.append((k, name))
    return out


def surface_for(frame: bytes, size) -> cairo.ImageSurface:
    w, h = size
    buf = bytearray(w * h * 4)
    buf[2::4], buf[1::4], buf[0::4] = frame[0::3], frame[1::3], frame[2::3]      # cairo wants B, G, R, x
    return cairo.ImageSurface.create_for_data(buf, cairo.FORMAT_RGB24, w, h, w * 4)


class Preview(Gtk.DrawingArea):
    """The room, the clips on it and the LEDs as they're sent. In Edit clips mode: drag a clip to move it,
    its corners to resize it, the middle of a side to crop it, the round handle to turn it (it clicks every
    15°), double-click to fill the room. A locked clip stays where it is."""

    MARGIN = 0.35                       # room shown around the LEDs, as a part of their size

    def __init__(self, page):
        super().__init__(hexpand=True, content_height=360)
        self.page = page
        self.state = None               # (layers [(id, surface, rect, locked, rot, crop)], dots [(x, y, rgb|None)], room)
        self._view = None               # (pixels per unit, room width, room height, offset x, offset y)
        self._from = None
        self.zoom, self.pan = 1.0, (0.0, 0.0)   # the view: magnification, and the shift of its middle off the room's (room units)
        self._base = 1.0
        self._pan0 = None
        self._ptr = (0.0, 0.0)
        self.set_draw_func(self._draw)
        themed(self)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._begin)
        drag.connect("drag-update", self._drag)
        self.add_controller(drag)
        click = Gtk.GestureClick()
        click.connect("pressed", self._clicked)
        self.add_controller(click)
        mid = Gtk.GestureDrag(button=2)                                 # the middle button pans
        mid.connect("drag-begin", lambda _g, *_a: setattr(self, "_pan0", self.pan))
        mid.connect("drag-update", self._pan_by)
        self.add_controller(mid)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda _c, x, y: setattr(self, "_ptr", (x, y)))
        self.add_controller(motion)
        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", self._wheel)
        self.add_controller(wheel)
        self.set_tooltip_text(_("Ctrl+scroll zooms in on the pointer, drag the background (or the middle button) to move "
                                "around, double-click the background to see it all. Press Edit patterns to move, "
                                "resize, crop and turn the patterns."))

    def _clicked(self, _g, n, x, y):
        if n != 2:
            return
        rx, ry = self._room_at(x, y) if self._view else (0, 0)
        over = self.state and any(e[5][0] <= canvas.local(rx, ry, e[2], e[4])[0] <= 1 - e[5][2]
                                  and e[5][1] <= canvas.local(rx, ry, e[2], e[4])[1] <= 1 - e[5][3] for e in self.state[0])
        if not over:
            self.zoom, self.pan = 1.0, (0.0, 0.0)
            self.queue_draw()
        elif self._editing():
            self.page.fill_selected()

    def _pan_by(self, _g, dx, dy):
        if self._pan0 is not None:
            self.pan = (self._pan0[0] - dx / self._view[0], self._pan0[1] - dy / self._view[0])
            self.queue_draw()

    def _editing(self) -> bool:
        return self.page.mode == "clips"

    def set_state(self, state):
        self.state = state
        if state and self.get_width() > 0:                  # as tall as the room needs, not a fixed 360 with bands of nothing
            x0, y0, x1, y1 = state[2]
            wide = max(1e-6, x1 - x0) * (1 + 2 * self.MARGIN)
            tall = max(1e-6, y1 - y0) * (1 + 2 * self.MARGIN)
            h = int(min(360, max(200, self.get_width() * tall / wide)))
            if h != self.get_content_height():
                self.set_content_height(h)
        self.queue_draw()

    def _room_at(self, x, y):
        s, bw, bh, ox, oy = self._view
        return (x - ox) / s, (y - oy) / s

    def _at(self, entry, fu, fv, gap=0.0):
        """A place in a clip (fu, fv as parts of its width and height) as a point of the room, turned with it."""
        _lid, _surf, (left, top, w, h), _lk, rot, _crop = entry
        c, sn = math.cos(math.radians(rot)), math.sin(math.radians(rot))
        ox, oy = (fu - 0.5) * w, (fv - 0.5) * h - gap
        return left + w / 2 + ox * c - oy * sn, top + h / 2 + ox * sn + oy * c

    def _handles(self, entry):
        """Where the picked clip's handles are, in room units: the turning handle, the corners of what is kept
        of it (to resize) and the middle of each of its sides (to crop)."""
        l, t, r, b = entry[5]
        mu, mv = (l + 1 - r) / 2, (t + 1 - b) / 2
        s = self._view[0]
        return {"turn": self._at(entry, mu, t, TURN_GAP / s),
                "nw": self._at(entry, l, t), "ne": self._at(entry, 1 - r, t),
                "se": self._at(entry, 1 - r, 1 - b), "sw": self._at(entry, l, 1 - b),
                "l": self._at(entry, l, mv), "r": self._at(entry, 1 - r, mv),
                "t": self._at(entry, mu, t), "b": self._at(entry, mu, 1 - b)}

    def _handle_at(self, entry, rx, ry):
        reach = HANDLE_HIT / self._view[0]
        for name, (hx, hy) in self._handles(entry).items():
            if math.hypot(rx - hx, ry - hy) <= reach:
                return name
        return None

    def _begin(self, _g, x, y):
        self._from = None
        if not (self._view and self.state):
            return
        rx, ry = self._room_at(x, y)
        self._start = (rx, ry)
        picked = next((e for e in self.state[0] if e[0] == self.page.selected and not e[3]), None)
        if picked and self._editing():
            kind = self._handle_at(picked, rx, ry)
            if kind:
                look = self.page.look(picked[0])
                l, t, r, b = picked[5]
                self._from = (picked[0], kind, look["x"], look["y"], look["w"],
                              self._at(picked, (l + 1 - r) / 2, (t + 1 - b) / 2), picked)
                return
        self._pan0 = self.pan
        for entry in reversed(self.state[0]):                                    # the top clip under the pointer
            u, v = canvas.local(rx, ry, entry[2], entry[4])
            l, t, r, b = entry[5]
            if l <= u <= 1 - r and t <= v <= 1 - b:
                self.page.select(entry[0])
                if self._editing():
                    look = self.page.look(entry[0])
                    self._from = (entry[0], "move", look["x"], look["y"], look["w"], None, entry)
                if self._editing():
                    self._pan0 = None           # in Edit patterns a drag on a pattern moves it; otherwise it moves the view
                return

    def _drag(self, _g, dx, dy):
        if self._pan0 is not None and not self._from:                           # nothing under the pointer: move the view
            self._pan_by(None, dx, dy)
            return
        if not (self._from and self._view):
            return
        lid, kind, x, y, w, centre, entry = self._from
        s, bw, bh = self._view[:3]
        if kind == "move":
            self.page.place(lid, x + dx / (s * bw), y + dy / (s * bh), w)
            return
        px, py = self._start[0] + dx / s, self._start[1] + dy / s
        if kind == "turn":
            ang = math.degrees(math.atan2(py - centre[1], px - centre[0])) + 90.0
            ang = ((ang + 180.0) % 360.0) - 180.0
            near = round(ang / 15.0) * 15.0
            self.page.turn(near if abs(ang - near) < 3.0 else ang)           # it clicks into place every 15°
        elif kind in ("nw", "ne", "se", "sw"):                                  # a corner: scale about the kept part's middle
            d0 = math.hypot(self._start[0] - centre[0], self._start[1] - centre[1])
            if d0 > 1e-6:
                f = math.hypot(px - centre[0], py - centre[1]) / d0
                left, top, cw, ch = entry[2]
                nx = centre[0] + (left + cw / 2 - centre[0]) * f                # the clip's middle moves with it
                ny = centre[1] + (top + ch / 2 - centre[1]) * f
                x0, y0 = self.state[2][:2]
                self.page.place(lid, (nx - x0) / bw, (ny - y0) / bh, w * f)
        else:                                                                    # a side: crop
            u, v = canvas.local(px, py, entry[2], entry[4])
            l, t, r, b = entry[5]
            keep = 0.05
            if kind == "l":
                l = min(max(u, 0.0), 1 - r - keep)
            elif kind == "r":
                r = min(max(1 - u, 0.0), 1 - l - keep)
            elif kind == "t":
                t = min(max(v, 0.0), 1 - b - keep)
            else:
                b = min(max(1 - v, 0.0), 1 - t - keep)
            self.page.crop(lid, [l, t, r, b])

    def _wheel(self, c, _dx, dy):
        mods = c.get_current_event_state()
        if mods & Gdk.ModifierType.SHIFT_MASK and self._editing():             # Shift+scroll: resize the picked pattern
            lid = self.page.selected
            if lid and self.page.look(lid):
                look = self.page.look(lid)
                self.page.place(lid, look["x"], look["y"], look["w"] * 1.06 ** -dy)
            return True
        if not (mods & Gdk.ModifierType.CONTROL_MASK and self._view and self.state):
            return False                        # plain scrolling stays the page's
        (px, py), (rx, ry) = self._ptr, self._room_at(*self._ptr)
        self.zoom = min(max(self.zoom * 1.2 ** -dy, 1.0), 60.0)
        s = self._base * self.zoom                                             # keep the room point under the pointer put
        x0, y0, x1, y1 = self.state[2]
        self.pan = (rx + (self.get_width() / 2 - px) / s - (x0 + x1) / 2, ry + (self.get_height() / 2 - py) / s - (y0 + y1) / 2)
        self.queue_draw()
        return True

    def _draw(self, _a, cr, w, h):
        if self.state is None:
            return
        layers, dots, room = self.state
        x0, y0, x1, y1 = room
        bw, bh = max(x1 - x0, 1.0), max(y1 - y0, 1.0)
        m = self.MARGIN
        s = min((w - 2 * TURN_GAP) / (bw * (1 + 2 * m)), (h - 2 * TURN_GAP) / (bh * (1 + 2 * m)))   # room for the handles
        self._base = s
        s *= self.zoom
        ox, oy = w / 2 - ((x0 + x1) / 2 + self.pan[0]) * s, h / 2 - ((y0 + y1) / 2 + self.pan[1]) * s
        self._view = (s, bw, bh, ox, oy)
        cr.rectangle(0, 0, w, h)
        cr.clip()
        for lid, surf, (left, top, rw, rh), locked, rot, crop in layers:
            picked = lid == self.page.selected
            editing = picked and self._editing() and not locked
            ax, ay, bx, by = crop[0] * rw * s, crop[1] * rh * s, (1 - crop[2]) * rw * s, (1 - crop[3]) * rh * s
            cr.save()
            cr.translate(ox + (left + rw / 2) * s, oy + (top + rh / 2) * s)      # turn about the clip's middle
            cr.rotate(math.radians(rot))
            cr.translate(-rw * s / 2, -rh * s / 2)
            if editing and any(crop):                                            # what's cut off, faintly
                cr.save()
                cr.scale(rw * s / surf.get_width(), rh * s / surf.get_height())
                cr.set_source_surface(surf, 0, 0)
                cr.paint_with_alpha(0.13)
                cr.restore()
            cr.save()
            cr.rectangle(ax, ay, bx - ax, by - ay)
            cr.clip()
            cr.scale(rw * s / surf.get_width(), rh * s / surf.get_height())
            cr.set_source_surface(surf, 0, 0)
            cr.paint_with_alpha(0.8)
            cr.restore()
            cr.set_source_rgba(1, 1, 1, 0.9 if picked else 0.35)
            cr.set_line_width(2.0 if picked else 1.0)
            cr.set_dash([5, 4] if locked else [])
            cr.rectangle(ax, ay, bx - ax, by - ay)
            cr.stroke()
            if editing:
                cr.set_dash([])
                mx, my = (ax + bx) / 2, (ay + by) / 2
                cr.set_source_rgba(1, 1, 1, 0.9)
                cr.set_line_width(2.0)
                cr.move_to(mx, ay)
                cr.line_to(mx, ay - TURN_GAP)
                cr.stroke()
                for hx, hy, hw, hh in ((ax, ay, 10, 10), (bx, ay, 10, 10), (bx, by, 10, 10), (ax, by, 10, 10),
                                       (ax, my, 7, 20), (bx, my, 7, 20), (mx, ay, 20, 7), (mx, by, 20, 7)):
                    cr.rectangle(hx - hw / 2, hy - hh / 2, hw, hh)
                    cr.set_source_rgba(1, 1, 1, 1)
                    cr.fill_preserve()
                    cr.set_source_rgba(0.1, 0.1, 0.1, 0.9)
                    cr.set_line_width(1.5)
                    cr.stroke()
                cr.arc(mx, ay - TURN_GAP, 7, 0, 2 * math.pi)
                cr.set_source_rgba(1, 0.45, 0.7, 1)
                cr.fill_preserve()
                cr.set_source_rgba(1, 1, 1, 1)
                cr.set_line_width(2)
                cr.stroke()
            cr.restore()
        cr.set_dash([4, 4])
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.set_line_width(1)
        cr.rectangle(ox + x0 * s, oy + y0 * s, bw * s, bh * s)
        cr.stroke()
        cr.set_dash([])
        for x, y, rgb in dots:
            if rgb is None:                                 # a strip no clip reaches: it keeps its own look
                cr.set_source_rgba(1, 1, 1, 0.35)
                cr.arc(ox + x * s, oy + y * s, 2.2, 0, 6.2832)
                cr.fill()
                continue
            cr.set_source_rgb(0, 0, 0)
            cr.arc(ox + x * s, oy + y * s, 5.5, 0, 6.2832)
            cr.fill()
            cr.set_source_rgb(rgb[0] / 255, rgb[1] / 255, rgb[2] / 255)
            cr.arc(ox + x * s, oy + y * s, 4.0, 0, 6.2832)
            cr.fill()
        if self.zoom > 1.0:                                 # dots keep their size, so zooming spreads them out
            cr.set_source_rgba(1, 1, 1, 0.7)
            cr.set_font_size(12)
            cr.move_to(10, 18)
            cr.show_text(f"×{self.zoom:.1f}")


class CanvasPage:
    def __init__(self, app, page: Gtk.Box):
        self.app = app
        self._st: dict = {}
        self._cfg: dict = {"enabled": False, "follow_brightness": True, "locked": False, "layers": []}
        self.selected: str | None = None
        self._layout = None
        self._stamp = None
        self._timer = None
        self._busy = False
        self._holds: dict = {}          # edits just made -> (value, until), shown over what the daemon says
        self._last = None               # (frames {layer id: (bytes, size)}, room)
        self._send_jobs: dict[str, dict] = {}
        self._structure = None
        self._lib_sig = None
        self._to_gif, self._keep = True, False
        self._preset_sig = self._layout_sig = None
        self._quiet = False
        self._editor = None
        self.home_sinks: list = []          # callables(dots, room) for Home's picture of the Layout tab's strips
        self.sinks: list = []               # callables(live colours, all dots, room) told what the LEDs show now
        self.watch: list = []               # widgets that want frames while they're on screen (Home, Layout tab)
        self._drawn: list = []
        self.mode = "view"                  # view, clips (move, resize, crop, turn them) or layout (the strips)
        self._pending_edit = False
        self._page = page
        self._unsaved_told = -1e9               # when the "not in a preset" note was last shown
        page.append(section(_("Canvas"), _("Play videos and GIFs over your room, as set up on the Layout page: "
                                           "every LED shows the pixel of the pattern it sits on. Put several patterns "
                                           "on the room and move them around."), top=4))
        c = card()
        row, self._enabled = switch_row(_("Play the canvas on the LEDs"), False, lambda v: self._set(enabled=v))
        c.append(row)
        self._now = label("", ("small", "dim"), wrap=True)
        c.append(self._now)
        page.append(c)

        c = card()
        c.append(label(_("Presets"), ("heading",)))
        c.append(label(_("A preset keeps the layout, the patterns with where they lie and how they're tuned, which "
                         "clone gives the colours, the smoothing and averaging, and each strip's brightness. Switch "
                         "between setups in one click, or let a scene do it. Changes are saved into the preset you're on when you "
                         "switch away. Not in a preset: the on/off switch, your library and the layouts' strips."), ("small", "faint"), wrap=True))
        self._presets = vbox(6)
        c.append(self._presets)
        c.append(hbox(10, button(_("Save the canvas as a preset…"), "save", "tonal small", self._save_preset)))
        page.append(c)

        c = card()
        c.append(label(_("Smoothing and averaging"), ("heading",)))
        self._smooth = MiniSlider(_("Smoothing"), 0, 100, 50, 5, "%",
                                  lambda v: self._call(lambda: self.app.client.set_canvas(smooth=v / 100), self._sent))
        self._smooth.set_size_request(380, -1)
        c.append(self._smooth)
        c.append(label(_("Eases each LED from one colour to the next instead of stepping. More is softer but "
                         "lags a little behind fast patterns; 0 shows every frame as it is."), ("small", "faint"), wrap=True))
        self._average = MiniSlider(_("Averaging"), 0, 100, 35, 5, "%",
                                   lambda v: self._call(lambda: self.app.client.set_canvas(average=v / 100), self._sent))
        self._average.set_size_request(380, -1)
        c.append(self._average)
        c.append(label(_("How much of the pattern around itself each LED averages, in LED spacings, so a tight cluster averages a tiny patch. More keeps a thin bright line, like "
                         "text on the screen, from turning a whole strip white; 0 reads the single pixel under "
                         "each LED."), ("small", "faint"), wrap=True))
        page.append(c)

        c = card()
        c.append(label(_("Brightness while the canvas plays"), ("heading",)))
        c.append(label(_("Follow monitor: the strip gets brighter and dimmer with your monitor. Fixed: it stays at "
                         "the level you set. Night mode still applies. Saved in canvas presets."), ("small", "dim"),
                       wrap=True))
        self._follow_box = vbox(6)
        self._follow_now = None
        c.append(self._follow_box)
        page.append(c)

        c = card()
        c.append(label(_("Layout"), ("heading",)))
        c.append(label(_("Where your strips lie. The Layout page's own is used by default; make a copy to move "
                         "strips around for the canvas without touching the Layout page, Notifications or "
                         "Scenes."), ("small", "faint"), wrap=True))
        self._layout_dd = Dropdown([LIVE], LIVE, self._layout_picked)
        self._layout_ids = {LIVE: ""}
        self._rename_btn = button(None, "edit", "flat small", self._rename_layout, tooltip=_("Rename"))
        self._delete_btn = button(None, "close", "flat small", self._delete_layout, tooltip=_("Delete this layout"))
        c.append(hbox(8, self._layout_dd, self._rename_btn, self._delete_btn))
        c.append(hbox(8, button(_("New layout from this one…"), "content_copy", "tonal small", self._new_layout)))
        self._clone_box = vbox(6)
        self._clone_box.set_visible(False)
        c.append(self._clone_box)
        page.append(c)

        c = card()
        c.append(label(_("Library"), ("heading",)))
        c.append(label(_("Patterns you've imported, kept here. Use “Add to canvas” to put one on the room; you can "
                         "add the same pattern more than once."), ("small", "faint"), wrap=True))
        self._tiles = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=8,
                                  column_spacing=10, row_spacing=10, homogeneous=False)
        c.append(self._tiles)
        row, self._gif_sw = switch_row(_("Convert to a small GIF (saves space)"), True,
                                       lambda v: setattr(self, "_to_gif", v))
        c.append(row)
        row, self._keep_sw = switch_row(_("Keep the original file too"), False, lambda v: setattr(self, "_keep", v))
        c.append(row)
        c.append(hbox(10, button(_("Import a video or GIF…"), "add", "tonal small", self._choose)))
        self._import = label("", ("small", "dim"), wrap=True)
        c.append(self._import)
        page.append(c)

        c = card()
        title = label(_("On the room"), ("heading",))
        title.set_hexpand(True)
        self._modes = Group([("view", _("View"), "visibility"), ("clips", _("Edit patterns"), "open_with"),
                             ("layout", _("Edit layout"), "polyline")], "view", self._mode_picked)
        c.append(hbox(10, title, self._modes))
        self._preview = Preview(self)
        self._caption = label("", ("small", "faint"), wrap=True)
        self._editor_box = vbox(0)
        self._stack = Gtk.Stack(vhomogeneous=False)
        self._stack.add_named(vbox(8, self._preview, self._caption), "view")
        self._stack.add_named(self._editor_box, "layout")
        c.append(self._stack)
        self._set_caption()
        self._layers = vbox(6)
        c.append(self._layers)
        page.append(c)

        self._tune = card()
        self._tune_title = label("", ("heading",))
        self._tune.append(self._tune_title)
        self._sliders = {}
        for key, text, lo, hi, step, unit in (("rot", _("Rotate"), -180, 180, 5, "°"),
                                              ("hue", _("Hue"), -180, 180, 5, "°"), ("sat", _("Saturation"), 0, 2, 0.05, "×"),
                                              ("bright", _("Brightness"), 0, 2, 0.05, "×"),
                                              ("speed", _("Speed"), 0.1, 4, 0.05, "×")):
            sl = MiniSlider(text, lo, hi, {"rot": 0, "hue": 0, "sat": 1, "bright": 1, "speed": 1}[key], step, unit,
                            self.turn if key == "rot" else lambda v, k=key: self._tweak(**{k: round(v, 3)}))
            sl.set_size_request(380, -1)
            default_tick(sl, {"rot": 0, "hue": 0, "sat": 1, "bright": 1, "speed": 1}[key], lo, hi)
            self._sliders[key] = sl
            self._tune.append(sl)
        self._pal_box = vbox(6)                           # the colours the pattern is painted with
        self._pal_box.append(label(_("Colours"), ("body",)))
        self._pal_box.append(label(_("Paint the pattern with your own colours: its dark parts take the first, its bright "
                                     "parts the last, with the others between. Click one to change it, right-click to "
                                     "remove it."), ("small", "faint"), wrap=True))
        self._pal_row = wrap_row(8)
        self._pal_box.append(self._pal_row)
        row, self._pal_wall = switch_row(_("Use the wallpaper's colours"), False, lambda v: self._tweak(palette_wall=v))
        self._pal_box.append(row)
        self._pal_off = button(_("Show it as it is"), "restart_alt", "text small", lambda: self._set_palette([], False))
        self._pal_box.append(self._pal_off)
        self._pal_now = None
        self._tune.append(self._pal_box)
        row, self._blend = switch_row(_("Blend the loop's end into its start"), True, lambda v: self._tweak(blend=v))
        self._tune.append(row)
        self._ease = MiniSlider(_("Smoothness"), 0, 100, 30, 5, "%", lambda v: self._tweak(ease=round(v / 100, 3)))
        self._ease.set_size_request(380, -1)
        default_tick(self._ease, 30, 0, 100)
        self._react = MiniSlider(_("Reactive"), 0, 100, 50, 5, "%", lambda v: self._tweak(react=round(v / 100, 3)))
        self._react.set_size_request(380, -1)
        default_tick(self._react, 50, 0, 100)
        self._mean_row, self._mean = switch_row(_("One colour: the average of the whole screen"), False,
                                                lambda v: self._tweak(mean=v))
        self._screen_box = vbox(6, self._ease,
                                label(_("How slowly the picture follows the screen. More turns fast flicker, like "
                                        "cuts or flashing text, into a calm blend; 0 follows every frame."),
                                      ("small", "faint"), wrap=True), self._react,
                                label(_("How much a big change, like a scene cut or a flash, skips the smoothing so it "
                                        "shows at once, while small flicker stays smooth."), ("small", "faint"),
                                      wrap=True), self._mean_row)
        self._tune.append(self._screen_box)
        self._tune.append(hbox(8, button(_("Reset crop"), "fit_screen", "text small",
                                         lambda: (self._tweak(crop=[0.0, 0.0, 0.0, 0.0]), self._render())),
                               button(_("Reset tuning"), "restart_alt", "text small",
                                      lambda: self._tweak(hue=0.0, sat=1.0, bright=1.0, speed=1.0, blend=True))))
        fill = button(_("Fill the room"), "fit_screen", "tonal small", lambda: self.fill_selected())
        fill.set_tooltip_text(_("Scale the pattern up until it covers the whole room. Whatever sticks out past the "
                                "room is cut off, and no LED is left dark."))
        fit = button(_("Fit inside the room"), "fit_screen", "tonal small", lambda: self.fill_selected(cover=False))
        fit.set_tooltip_text(_("Scale the pattern so all of it shows inside the room. If the pattern's shape is "
                               "narrower than the room, the LEDs beside it go dark."))
        self._tune.append(hbox(8, fill, fit))
        self._tune.append(label(_("Fill: the pattern covers the whole room, edges cut off. Fit: the whole pattern is "
                                  "shown, and LEDs it doesn't reach go dark. Both also centre it and undo any turn."),
                                ("small", "faint"), wrap=True))
        self._strip_box = vbox(4)
        row, self._all_sw = switch_row(_("Light every strip it covers"), True, self._all_strips_changed)
        self._tune.append(row)
        self._tune.append(self._strip_box)
        self._tune.set_visible(False)
        page.append(self._tune)

    # ------------------------------------------------------------ talking to the daemon
    def _show_follow(self, c):
        """A row per strip: follows the monitor's brightness, or stays at a level of its own."""
        strips, over, level = strip_list(self._st), c.get("follow_strips") or {}, c.get("bright_strips") or {}
        key = (repr(strips), repr(over), repr(level), bool(c["follow_brightness"]))
        if key == self._follow_now:
            return
        self._follow_now = key
        clear(self._follow_box)
        devs = self._st.get("device_configs") or {}
        follow, fixed = _("Follow monitor"), _("Fixed")
        by_strip = {k: over.get(k, bool(c["follow_brightness"])) for k, _n in strips}
        everyone = Dropdown([follow, fixed], None, lambda v: self._set(follow_brightness=v == follow, follow_strips={}),
                            placeholder=_("Mixed"))
        everyone.set_value(follow if all(by_strip.values()) else fixed if not any(by_strip.values()) else None)
        head = hbox(10, label(_("All strips"), ("body",)), everyone)
        self._follow_box.append(head)
        for k, name in strips:
            dev, _sep, zn = k.partition("|")
            zc = ((devs.get(dev) or {}).get("zones") or {}).get(zn) if zn else devs.get(dev)
            sl = MiniSlider("", 0, 100, level.get(k, (zc or {}).get("manual_brightness", 100)), 1, "%",
                            lambda v, k=k: self._set(bright_strips={**(self._cfg.get("bright_strips") or {}), k: int(v)},
                                                     follow_strips={**(self._cfg.get("follow_strips") or {}), k: False}))
            sl.set_size_request(260, -1)
            sl.set_visible(not by_strip[k])
            pick = Dropdown([follow, fixed], follow if by_strip[k] else fixed,
                            lambda v, k=k: self._set(follow_strips={**(self._cfg.get("follow_strips") or {}), k: v == follow}))
            nm = label(name.rpartition(" · ")[2] or name, ("body",))
            nm.set_tooltip_text(name)
            nm.set_size_request(150, -1)
            nm.set_xalign(0)
            self._follow_box.append(hbox(10, nm, pick, sl))

    def _call(self, fn, cb=None):
        """A call to the daemon, on the one ordered worker: quick edits (a drag sends one every 120 ms) must arrive in
        the order they were made, or an older value wins and the next status puts things back."""
        def run():
            r = fn()
            if cb:
                GLib.idle_add(cb, r)            # cb returns None: runs once
        serial.send(run)

    def _hold(self, key, value):
        """An edit you just made stays on screen for a moment, even if a status the daemon answered before it
        applied the edit arrives now."""
        self._holds[key] = (value, time.monotonic() + HOLD_SEC)

    def _set(self, **kw):
        self._cfg.update(kw)
        for k, v in kw.items():
            self._hold(("c", k), v)
        self._call(lambda: self.app.client.set_canvas(**kw), self._sent)

    def _sent(self, r):
        if isinstance(r, dict) and not r.get("ok", True):
            self.app.toast(r.get("error") or _("Couldn't do that."))
        elif not self._cfg.get("preset") and time.monotonic() - self._unsaved_told > 300:
            self._unsaved_told = time.monotonic()
            self.app.toast(_("These settings aren't in a preset yet. Save the canvas as a preset to keep the layout, "
                             "patterns, smoothing and brightness together, and to use them in scenes."))

    def _layer_cmd(self, **kw):
        self._call(lambda: self.app.client.canvas_layer(**kw), self._sent)

    def look(self, lid) -> dict | None:
        return next((x for x in self._cfg["layers"] if x["id"] == lid), None)

    def select(self, lid):
        if lid != self.selected:
            self.selected = lid
            self._structure = None                  # rebuild the list and the tuning for the new pick
            self._show_selected()
            self._render()

    def place(self, lid, x, y, w):
        """Moved or resized on the preview: shown at once, sent while it goes on, not on every motion."""
        layer = self.look(lid)
        if layer is None:
            return
        if self._cfg["locked"] or layer["locked"]:
            if not getattr(self, "_told", False):
                self._told = True
                self.app.toast(_("That pattern is locked. Unlock it to move it."))
                GLib.timeout_add(3000, lambda: setattr(self, "_told", False))
            return
        layer.update(x=round(x, 4), y=round(y, 4), w=round(max(0.05, min(8.0, w)), 4))
        self._render()
        self._queue(lid, x=layer["x"], y=layer["y"], w=layer["w"])

    def crop(self, lid, vals):
        """Cut sides off a clip on the preview: shown at once, sent while it goes on."""
        layer = self.look(lid)
        if layer is None or self._cfg["locked"] or layer["locked"]:
            return
        layer["crop"] = [round(v, 4) for v in vals]
        self._render()
        self._queue(lid, crop=layer["crop"])

    def fill_selected(self, cover=True):
        layer = self.look(self.selected)
        room = self._last[1] if self._last else None
        got = (self._last[0].get(layer["id"]) if self._last and layer else None)
        if layer and room and got:
            fit = canvas.fit_layer(room, got[1][0] / got[1][1], cover, layer["crop"])
            self.place(layer["id"], fit["x"], fit["y"], fit["w"])
            if layer["rot"]:
                self.turn(0.0)

    def turn(self, deg):
        layer = self.look(self.selected)
        if layer is None:
            return
        if self._cfg["locked"] or layer["locked"]:
            self.app.toast(_("That pattern is locked. Unlock it to turn it."))
            self._sliders["rot"].set_quiet(layer["rot"])
            return
        layer["rot"] = round(float(deg), 1)
        self._sliders["rot"].set_quiet(layer["rot"])
        self._render()
        self._queue(layer["id"], rot=layer["rot"])

    def _queue(self, lid, **fields):
        job = self._send_jobs.setdefault(lid, {"fields": {}, "timer": None})
        job["fields"].update(fields)
        if job["timer"] is None:
            job["timer"] = GLib.timeout_add(SEND_MS, self._flush, lid)

    def _flush(self, lid):
        job = self._send_jobs.pop(lid, None)
        if job:
            for k, v in job["fields"].items():
                self._hold(("l", lid, k), v)
            self._layer_cmd(action="update", id=lid, fields=job["fields"])
        return False

    def _tweak(self, **fields):
        layer = self.look(self.selected)
        if layer:
            layer.update(fields)
            self._queue(layer["id"], **fields)

    def _givers(self, shown) -> dict:
        """zone -> id of the drawn strip whose place in the clip gives the zone its colours: the one picked,
        else the original."""
        pick = self._cfg.get("source") or {}
        by_zone = {}
        for s, _n in shown:
            by_zone.setdefault(s["zone"], []).append(s)
        return {z: (next((s for s in ss if s["id"] == pick.get(z)), None) or next((s for s in ss if not s.get("clone")), ss[0]))["id"]
                for z, ss in by_zone.items()}

    def _fill_clones(self):
        """For each strip that has clones: which of them gives the colours."""
        lay = self._layout_now()
        shown = layout_mod.shown(lay.strips, self._st.get("device_configs") or {}, clones=True)
        giver = self._givers(shown)
        groups = {}
        for s, _n in shown:
            groups.setdefault(s["zone"], []).append(s)
        groups = {z: ss for z, ss in groups.items() if len(ss) > 1}
        sig = repr([(z, [(s["id"], s.get("name")) for s in ss], giver[z]) for z, ss in groups.items()])
        if sig == getattr(self, "_clone_sig", None):
            return
        self._clone_sig = sig
        while (ch := self._clone_box.get_first_child()) is not None:
            self._clone_box.remove(ch)
        self._clone_box.set_visible(bool(groups))
        if not groups:
            return
        self._clone_box.append(label(_("Cloned strips: which one gives the colours"), ("subheading",)))
        self._clone_box.append(label(_("A clone is the same LEDs drawn again. Pick which drawing decides what "
                                       "colour they get from the pattern; the other shows the same colours."),
                                     ("small", "faint"), wrap=True))
        names = dict(_all_strips(self._st, True))
        for z, ss in groups.items():
            opts = {}
            for k, s in enumerate(ss):
                opts[_("Original") if not s.get("clone") else s.get("name") or _("Clone {n}").format(n=k)] = s["id"]
            cur = next(t for t, i in opts.items() if i == giver[z])
            dd = Dropdown(list(opts), cur, lambda v, z=z, opts=opts: self._pick_giver(z, opts.get(v)))
            name = label(names.get(z, z), ("body",))
            name.set_hexpand(True)
            self._clone_box.append(hbox(10, name, dd))

    def _pick_giver(self, zone, sid):
        if not sid or (self._cfg.get("source") or {}).get(zone) == sid:
            return
        src = dict(self._cfg.get("source") or {}, **{zone: sid})
        self._cfg["source"] = src
        self._call(lambda: self.app.client.set_canvas(source=src), self._sent)

    def _all_strips_changed(self, on):
        layer = self.look(self.selected)
        if layer:
            layer["strips"] = None if on else [k for k, _n in strip_list(self._st)]
            self._queue(layer["id"], strips=layer["strips"])
            self._fill_strips(layer)

    def _pick_strip(self, key, on):
        layer = self.look(self.selected)
        if layer and layer["strips"] is not None:
            keys = set(layer["strips"])
            (keys.add if on else keys.discard)(key)
            layer["strips"] = sorted(keys)
            self._queue(layer["id"], strips=layer["strips"])
            self._render()

    # ------------------------------------------------------------ presets and layouts
    def _preset_cmd(self, **kw):
        self._call(lambda: self.app.client.canvas_preset(**kw), self._sent)

    def _layout_cmd(self, **kw):
        self._call(lambda: self.app.client.canvas_layout(**kw), self._sent)

    def _save_preset(self):
        dialogs.ask_text(self.app, _("Save as a preset"), _("Give this setup a name."), "",
                         lambda name: self._preset_cmd(action="save", name=name), ok_label=_("Save"))

    def _build_presets(self, c):
        active = c["preset"]
        if active and c["preset_changed"]:             # stays up until it's saved (or put back)
            name = next((x["name"] for x in c["presets"] if x["id"] == active), "")
            self.app.notice.show(_("“{name}” has changes that aren't saved yet.").format(name=name),
                                 [(_("Save to preset"), lambda pid=active: self._preset_cmd(action="update", id=pid)),
                                  (_("Undo changes"), lambda pid=active: self._preset_cmd(action="apply", id=pid))],
                                 key=active)
        else:
            self.app.notice.hide()
        sig = repr([(p["id"], p["name"]) for p in c["presets"]] + [c["preset"], c["preset_changed"]])
        if sig == self._preset_sig:
            return
        self._preset_sig = sig
        while (ch := self._presets.get_first_child()) is not None:
            self._presets.remove(ch)
        if not c["presets"]:
            self._presets.append(label(_("No presets yet."), ("small", "faint")))
        for p in c["presets"]:
            on = p["id"] == c["preset"]
            name = label(p["name"], ("heading",) if on else ("body",))
            name.set_hexpand(True)
            tag = label(_("changed") if on and c["preset_changed"] else _("in use") if on else "", ("small", "dim"))
            pid = p["id"]
            self._presets.append(hbox(
                6, name, tag,
                button(_("Use"), "play_arrow", "tonal small", lambda pid=pid: self._preset_cmd(action="apply", id=pid)),
                button(None, "save", "flat", lambda pid=pid: self._preset_cmd(action="update", id=pid),
                       tooltip=_("Replace this preset with what's on the canvas now")),
                button(None, "edit", "flat", lambda pid=pid, n=p["name"]: dialogs.ask_text(
                    self.app, _("Rename the preset"), _("Give it a new name."), n,
                    lambda v: self._preset_cmd(action="rename", id=pid, name=v)), tooltip=_("Rename")),
                button(None, "close", "flat", lambda pid=pid: self._preset_cmd(action="delete", id=pid),
                       tooltip=_("Delete this preset"))))

    def _build_layouts(self, c):
        names, seen = {}, {}
        for x in c["layouts"]:
            n = seen[x["name"]] = seen.get(x["name"], 0) + 1
            names[x["name"] if n == 1 else f"{x['name']} ({n})"] = x["id"]
        self._layout_ids = {LIVE: "", **names}
        cur = next((t for t, i in self._layout_ids.items() if i == c["layout"]), LIVE)
        sig = (tuple(self._layout_ids), cur)
        if sig != self._layout_sig:
            self._layout_sig = sig
            self._quiet = True
            self._layout_dd.set_items(list(self._layout_ids), cur)
            self._quiet = False
        own = bool(c["layout"])
        self._rename_btn.set_sensitive(own)
        self._delete_btn.set_sensitive(own)

    def _layout_picked(self, text):
        if self.mode == "layout":
            self._set_mode("view")
        if not self._quiet and text in self._layout_ids and self._layout_ids[text] != self._cfg.get("layout"):
            self._layout_cmd(action="use", id=self._layout_ids[text])

    def _new_layout(self):
        dialogs.ask_text(self.app, _("New layout"), _("A copy of the layout in use, for the canvas only."), "",
                         lambda name: self._layout_cmd(action="create", name=name,
                                                       source=self._cfg.get("layout", "")), ok_label=_("Create"))

    def _rename_layout(self):
        cur = next((x for x in self._cfg["layouts"] if x["id"] == self._cfg["layout"]), None)
        if cur:
            dialogs.ask_text(self.app, _("Rename the layout"), _("Give it a new name."), cur["name"],
                             lambda v: self._layout_cmd(action="rename", id=cur["id"], name=v))

    def _delete_layout(self):
        if self.mode == "layout":
            self._set_mode("view")
        cur = next((x for x in self._cfg["layouts"] if x["id"] == self._cfg["layout"]), None)
        if cur:
            dialogs.confirm(self.app, _("Delete the layout"),
                            _("Delete “{name}”? Presets that use it go back to the Layout page's own.").format(
                                name=cur["name"]),
                            lambda: self._layout_cmd(action="delete", id=cur["id"]), yes=_("Delete"), danger=True)

    # ------------------------------------------------------------ editing modes
    def _set_caption(self):
        self._caption.set_label({
            "view": _("Dashed: the room. Dots are your LEDs in the colours they get; a small white dot is a strip no "
                      "pattern reaches. Press Edit patterns or Edit layout to move things."),
            "clips": _("Drag a pattern to move it, a corner to resize it, the middle of a side to crop it, the round "
                       "handle to turn it (it clicks every 15°). Double-click fills the room."),
            "layout": ""}[self.mode])

    def _mode_picked(self, key):
        if self._quiet_mode or key == self.mode:
            return
        if key == "layout" and not self._cfg.get("layout"):
            self._show_mode(self.mode)                       # not yet: the Layout page's own can't be edited here
            dialogs.ask_text(self.app, _("Edit the layout"),
                             _("The Layout page's own layout can only be edited there. Name a copy to edit for "
                               "the canvas."), "", self._copy_to_edit, ok_label=_("Create and edit"))
            return
        self._set_mode(key)

    def _copy_to_edit(self, name):
        self._pending_edit = True

        def done(r):
            if isinstance(r, dict) and not r.get("ok", True):
                self._pending_edit = False              # it failed: don't open the editor later on its own
            self._sent(r)
        self._call(lambda: self.app.client.canvas_layout(action="create", name=name, source=""), done)

    _quiet_mode = False

    def _show_mode(self, key):
        self._quiet_mode = True
        self._modes.set_active(key)
        self._quiet_mode = False

    def _set_mode(self, key):
        if self.mode == "layout" and key != "layout":
            self._leave_layout()
        self.mode = key
        self._show_mode(key)
        self._set_caption()
        if key == "layout":
            self._enter_layout()
        self._preview.queue_draw()

    def _enter_layout(self):
        """The layout editor, in the card, on the canvas's copy only (it moves strips, it doesn't recolour them)."""
        path = self._cfg.get("layout_file")
        if not self._cfg.get("layout") or not path:
            self._set_mode("view")
            return
        from iridia.ui.layout_tab import LayoutTab
        tab = LayoutTab(self.app, path=path, tools=("arrange", "find"),
                        on_saved=lambda: self._call(lambda: self.app.client.set_canvas()))
        tab.set_size_request(-1, 620)
        tab.set_vexpand(False)
        self._editor_box.append(tab)
        self._editor = self.app._canvas_editor = tab
        self._editing_path = path
        tab.backdrop = self._backdrop
        tab.update_status(self._st)
        tab.set_visible_tab(True)
        GLib.timeout_add(300, lambda: tab._fit(save=False) if self._editor is tab else None)   # the copied view was framed for another size
        self._stack.set_visible_child_name("layout")

    def _backdrop(self, cr, zoom, px, py):
        for _lid, surf, rect, _lk, rot, crop in self._drawn:
            paint_pattern(cr, surf, rect, rot, crop, px, py, zoom, 0.7)

    def _leave_layout(self):
        tab = self._editor
        if tab is not None:
            tab.set_visible_tab(False)
            if tab._save_job:                               # one save, not this and the pending one
                GLib.source_remove(tab._save_job)
            tab._save()
            self._editor_box.remove(tab)
            self._editor = self.app._canvas_editor = None
            self._layout = None                             # read what was saved
        self._stack.set_visible_child_name("view")
        self._render()

    def _choose(self):
        def go(path):
            self.app.bg(lambda: self.app.client.canvas_import(path=path, gif=self._to_gif, keep=self._keep),
                        self._sent)
        dialogs.open_file(self.app, _("Choose a video or GIF"), go, patterns=VIDEO_PATTERNS, name=_("Videos"))

    # ------------------------------------------------------------ what the daemon says
    def update_status(self, st):
        if not st or "_error" in st:
            return
        if "layers" not in (st.get("canvas") or {}) or "presets" not in st["canvas"]:
            # a daemon from before this window (or before the canvas): nothing to show until it restarts
            self._now.set_label(_("The daemon running is older than this window, so it can't do this yet. "
                                  "Restart it from the Service page."))
            return
        self._st = st
        c = dict(st["canvas"])
        if self._send_jobs:                             # your moves win until they've been sent
            for lid, job in self._send_jobs.items():
                for layer in c["layers"]:
                    if layer["id"] == lid:
                        layer.update(job["fields"])
        now = time.monotonic()
        for key, (v, until) in list(self._holds.items()):
            if until < now:
                del self._holds[key]
            elif key[0] == "c":
                c[key[1]] = v
            else:
                for layer in c["layers"]:
                    if layer["id"] == key[1]:
                        layer[key[2]] = v
        self._cfg = c
        self._enabled.set_value(bool(c["enabled"]))
        self._show_follow(c)
        self._smooth.set_quiet(round(c.get("smooth", 0.5) * 100))
        self._average.set_quiet(round(c.get("average", 0.35) * 100))
        if self.selected and not self.look(self.selected):
            self.selected = None
        if self.selected is None and c["layers"]:
            self.selected = c["layers"][-1]["id"]
        busy = c.get("importing")
        self._import.set_label(_("Adding {name}…").format(name=busy["name"]) if busy and not busy["error"] else
                               _("Couldn't add it: {why}").format(why=busy["error"]) if busy else "")
        if not c["available"]:
            now = _("ffmpeg isn't installed, so patterns can't be played. Install ffmpeg to use this.")
        elif not c["layers"]:
            now = _("Nothing on the canvas yet. Import a pattern, or add one from the library.")
        elif any(x["error"] for x in c["layers"]):
            now = _("Can't play {name}: {why}.").format(
                name=next(self._item_name(x["item"]) for x in c["layers"] if x["error"]),
                why=next(x["error"] for x in c["layers"] if x["error"]))
        elif any(x["loading"] for x in c["layers"]):
            now = _("Loading…")
        elif c["enabled"]:
            now = _("Playing. Strips no pattern covers keep their own look.")
        else:
            now = _("Off. The strips show their own patterns and effects.")
        self._now.set_label(now)
        if self.mode == "layout" and (not c["layout"] or c.get("layout_file") != getattr(self, "_editing_path", None)):
            self._set_mode("view")
        elif self._pending_edit and c["layout"]:
            self._pending_edit = False
            self._set_mode("layout")
        self._build_presets(c)
        self._build_layouts(c)
        self._fill_clones()
        self._build_library(c)
        self._build_layers(c)
        self._show_selected()
        if any(x["running"] for x in c["layers"]) and c["enabled"]:
            if self._timer is None:
                self._timer = GLib.timeout_add(PREVIEW_MS, self._poll)
        elif self._timer is None and any(w.get_mapped() for w in self.watch):
            self._publish({}, [], (0.0, 0.0, 1.0, 1.0), self.idle_home())      # off: Home still shows the strips

    def _item_name(self, item_id):
        if item_id in canvas.SCREENS:
            return canvas.screen_name(item_id)
        return next((i["name"] for i in self._cfg.get("library", []) if i["id"] == item_id), "?")

    def _layer_name(self, layer):
        """What you called this clip on the canvas, else the name of its clip in the library."""
        return layer.get("name") or self._item_name(layer["item"])

    def _rename_clip(self, item_id, current):
        dialogs.ask_text(self.app, _("Rename the pattern"), _("This is the name it has in the library and, until you "
                                                           "name a pattern on the canvas, there too."), current,
                         lambda v: self._call(lambda: self.app.client.canvas_rename(item_id, v), self._sent))

    def _rename_layer(self, lid, current):
        dialogs.ask_text(self.app, _("Name this pattern"), _("A name for this one on the canvas, so you can tell them "
                                                          "apart. Leave it empty to use the pattern's own name."),
                         current, lambda v: self._layer_cmd(action="update", id=lid, fields={"name": v}))

    def _build_library(self, c):
        sig = repr([(i["id"], i["name"], i.get("bytes")) for i in c["library"]]
                   + [x["item"] for x in c["layers"] if x["item"] in canvas.SCREENS])
        if sig == self._lib_sig:
            return
        self._lib_sig = sig
        while (ch := self._tiles.get_first_child()) is not None:
            self._tiles.remove(ch)
        used = {x["item"] for x in c["layers"]}
        free = next((x for x in canvas.SCREENS if x not in used), None)      # up to three screens, each asks which monitor
        add = button(_("Add screen"), "add", "tonal small",
                     (lambda s=free: self._add_screen(s)) if free else None,
                     tooltip=_("Your strips follow what's on a monitor: the desktop asks which one to share.")
                     if free else _("3 screens at most"))
        add.set_sensitive(free is not None)
        self._tiles.append(vbox(4, label(_("Screen"), ("small",)), label(_("Live · a monitor"), ("tiny", "dim")), add))
        if not c["library"]:
            self._tiles.append(label(_("Nothing imported yet."), ("small", "faint")))
        for item in c["library"]:
            thumb = Gtk.Picture.new_for_filename(os.path.join(c["lib_dir"], item["id"] + ".png"))
            thumb.set_size_request(120, 68)
            thumb.set_content_fit(Gtk.ContentFit.COVER)
            size = item.get("bytes", 0)
            kind = "GIF" if item["file"].endswith(".gif") else os.path.splitext(item["file"])[1][1:].upper()
            tile = vbox(4, thumb, label(item["name"], ("small",), ellipsize=True),
                        hbox(4, label(f"{kind} · {size / 1024:.0f} KB" if size < 1 << 20 else
                                      f"{kind} · {size / (1 << 20):.1f} MB", ("tiny", "dim")),
                             button(None, "edit", "flat small", lambda i=item["id"], n=item["name"]:
                                    self._rename_clip(i, n), tooltip=_("Rename this pattern")),
                             button(None, "close", "flat small", lambda i=item["id"]: self._delete(i),
                                    tooltip=_("Delete this pattern from the library")),
                             button(None, "add", "tonal small circle", lambda i=item["id"]: self._layer_cmd(action="add", item=i),
                                    tooltip=_("Add to canvas"))))
            tap = Gtk.GestureClick()                   # the picture itself adds it too: no row of identical buttons
            tap.connect("released", lambda *_a, i=item["id"]: self._layer_cmd(action="add", item=i))
            thumb.add_controller(tap)
            thumb.set_cursor_from_name("pointer")
            thumb.set_tooltip_text(_("Add to canvas"))
            self._tiles.append(tile)

    def _add_screen(self, which):
        self.app.toast(_("Your desktop will ask which screen to share: pick one in its window."))
        self._call(lambda: self.app.client.canvas_screen(True, which), self._sent)

    def _delete(self, item_id):
        self._call(lambda: self.app.client.canvas_delete(id=item_id), self._sent)

    def _build_layers(self, c):
        sig = repr([(x["id"], x["item"], x.get("name"), x["locked"], x["hidden"], x["id"] == self.selected, x["error"])
                    for x in c["layers"]] + [c["locked"], [(i["id"], i["name"]) for i in c.get("library", [])]])
        if sig == self._structure:
            return
        self._structure = sig
        while (ch := self._layers.get_first_child()) is not None:
            self._layers.remove(ch)
        if not c["layers"]:
            return
        self._layers.append(label(_("Patterns on the canvas, the top one first"), ("small", "dim")))
        for layer in reversed(c["layers"]):
            lid = layer["id"]
            name = label(self._layer_name(layer), ("body",) if lid != self.selected else ("heading",))
            name.set_hexpand(True)
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, lid=lid: self.select(lid))
            name.add_controller(click)
            lock = Gtk.ToggleButton(active=layer["locked"])
            lock.set_child(icon("lock" if layer["locked"] else "lock_open"))
            lock.add_css_class("flat-menu")
            lock.set_tooltip_text(_("Lock this pattern in place"))
            lock.connect("toggled", lambda b, lid=lid: self._layer_cmd(action="update", id=lid,
                                                                       fields={"locked": b.get_active()}))
            eye = Gtk.ToggleButton(active=layer["hidden"])
            eye.set_child(icon("visibility_off" if layer["hidden"] else "visibility"))
            eye.add_css_class("flat-menu")
            eye.set_tooltip_text(_("Hide this pattern: it stops lighting the LEDs"))
            eye.connect("toggled", lambda b, lid=lid: self._layer_cmd(action="update", id=lid,
                                                                      fields={"hidden": b.get_active()}))
            self._layers.append(hbox(6, name,
                                     button(None, "edit", "flat small", lambda lid=lid, nm=name:
                                            self._rename_layer(lid, nm.get_label()),
                                            tooltip=_("Name this pattern on the canvas")),
                                     lock, eye,
                                     button(None, "expand_less", "flat small", lambda lid=lid:
                                            self._layer_cmd(action="raise", id=lid), tooltip=_("Bring forward")),
                                     button(None, "expand_more", "flat small", lambda lid=lid:
                                            self._layer_cmd(action="lower", id=lid), tooltip=_("Send back")),
                                     button(None, "close", "flat small", lambda lid=lid:
                                            self._layer_cmd(action="remove", id=lid),
                                            tooltip=_("Take it off the canvas"))))

    def _show_selected(self):
        layer = self.look(self.selected)
        self._tune.set_visible(layer is not None)
        if layer is None:
            return
        self._tune_title.set_label(_("Tune: {name}").format(name=self._layer_name(layer)))
        for k, sl in self._sliders.items():
            sl.set_quiet(layer[k])
        self._blend.set_value(bool(layer["blend"]))
        live = layer["item"] in canvas.SCREENS                 # the screen has no clip to speed up or loop
        self._screen_box.set_visible(live)
        self._blend.get_parent().set_visible(not live)
        self._sliders["speed"].set_visible(not live)
        if live:
            self._ease.set_quiet(round(layer["ease"] * 100))
            self._react.set_quiet(round(layer["react"] * 100))
            self._mean.set_value(bool(layer["mean"]))
        self._all_sw.set_value(layer["strips"] is None)
        self._pal_box.set_visible(not live)
        self._show_palette(layer)
        self._fill_strips(layer)

    def _set_palette(self, colours, wall=None):
        fields = {"palette": list(colours)}
        if wall is not None:
            fields["palette_wall"] = wall
        self._tweak(**fields)
        self._show_palette(self.look(self.selected))

    def _pick_palette(self, i):
        """Change colour i of the selected pattern's palette, or add one at the end (i is None)."""
        layer = self.look(self.selected)
        have = list(layer["palette"])
        start = have[i] if i is not None else (have[-1] if have else "ff8a3d")

        def done(h):
            if not h:
                return
            if i is None:
                new = (have or ["1a0538"]) + [h]
            else:
                new = have[:i] + [h] + have[i + 1:]
            self._set_palette(new, False)
        self.app.pick_color(start, _("Pattern colour"), done)

    def _show_palette(self, layer):
        key = (layer["id"], tuple(layer["palette"]), layer["palette_wall"])
        self._pal_wall.set_value(bool(layer["palette_wall"]))
        if key == self._pal_now:
            return
        self._pal_now = key
        clear(self._pal_row)
        self._pal_row.set_visible(not layer["palette_wall"])
        self._pal_off.set_visible(bool(layer["palette"]) or layer["palette_wall"])
        for i, h in enumerate(layer["palette"]):
            self._pal_row.append(Swatch(h, 36, on_click=lambda i=i: self._pick_palette(i),
                                        on_right=lambda i=i: self._set_palette(
                                            [c for k, c in enumerate(self.look(self.selected)["palette"]) if k != i]),
                                        tooltip=_("Change this colour (right-click removes it)")))
        if len(layer["palette"]) < 5:
            self._pal_row.append(Swatch("", 36, add=True, on_click=lambda: self._pick_palette(None),
                                        tooltip=_("Add a colour")))

    def _fill_strips(self, layer):
        key = (layer["id"], layer["strips"] is None, repr(strip_list(self._st)))
        if getattr(self, "_strip_key", None) == key:
            return
        self._strip_key = key
        while (ch := self._strip_box.get_first_child()) is not None:
            self._strip_box.remove(ch)
        self._strip_box.set_visible(layer["strips"] is not None)
        for k, name in strip_list(self._st):
            cb = Gtk.CheckButton(label=name, active=k in (layer["strips"] or []))
            cb.connect("toggled", lambda b, k=k: self._pick_strip(k, b.get_active()))
            self._strip_box.append(cb)

    # ------------------------------------------------------------ the preview
    def _poll(self):
        if not any(x["running"] for x in self._cfg.get("layers", [])) or not self._cfg.get("enabled"):
            self._timer = None
            self._last = None                           # no frame to redraw once it has stopped
            self._preview.set_state(None)
            self._publish({}, [], (0.0, 0.0, 1.0, 1.0), self.idle_home())
            return False
        if (self._page.get_mapped() or any(w.get_mapped() for w in self.watch)) and not self._busy:
            self._busy = True
            self.app.bg(self.app.client.canvas_frame, self._got)
        return True

    def _got(self, r):
        self._busy = False
        if self._timer is None or not isinstance(r, dict) or "layers" not in r:
            return                                      # (a reply that came after it stopped is dropped)
        frames = {}
        for x in r["layers"]:
            size = tuple(x["size"])
            frame = base64.b64decode(x["frame"])
            if len(frame) == size[0] * size[1] * 3:
                frames[x["id"]] = (frame, size)
        self._last = (frames, tuple(r["box"]))
        self._render()

    def _layout_now(self):
        path = self._cfg.get("layout_file") or layout_mod.PATH
        try:
            stamp = (path, os.stat(path).st_mtime)
        except OSError:
            stamp = (path, 0)
        if self._layout is None or stamp != self._stamp:
            self._layout, self._stamp = layout_mod.Layout(path), stamp
        return self._layout

    def _render(self):
        if self._last is None:
            return
        frames, room = self._last
        layers = self._cfg["layers"]
        avg = self._cfg.get("average", 0.35)
        aspects = {lid: sz[0] / sz[1] for lid, (_f, sz) in frames.items()}
        devices = self._st.get("device_configs") or {}
        drawn = []
        for lay in layers:
            if lay["id"] in frames and not lay["hidden"]:
                rect = canvas.layer_rect(lay, room, aspects[lay["id"]])
                drawn.append((lay["id"], surface_for(*frames[lay["id"]]), rect, lay["locked"] or self._cfg["locked"],
                          lay["rot"], lay["crop"]))
        dots, full, by_zone, live, own_cache, zone_shows = [], [], {}, {}, {}, {}
        shown = layout_mod.shown(self._layout_now().strips, devices, clones=True)
        giver = self._givers(shown)
        for s, n in sorted(shown, key=lambda sn: sn[0]["id"] != giver[sn[0]["zone"]]):   # the giver before the copies
            dev, _sep, zn = s["zone"].partition("|")
            zc = ((devices.get(dev) or {}).get("zones") or {}).get(zn) if zn else devices.get(dev)
            if any((x or {}).get(k) for x in (devices.get(dev), zc) for k in ("hands_off", "on_demand")):
                continue                        # not Iridia's to light, so no clip reaches it
            gone = layout_mod.hidden_path(s, n)
            show = [not gone[layout_mod.path_at_led(s, n, i)] for i in range(n)]
            pts = layout_mod.led_points(s, n)
            if s["id"] != giver[s["zone"]]:      # a copy of a strip: it shows what the one that gives the colours shows
                cols = by_zone.get(s["zone"])
            else:
                plan = canvas.plan(pts, room, layers, aspects, s["zone"])
                cols = (canvas.render(n, plan, layers, frames, [None] * n,
                                       canvas.blur_sigmas(layers, room, aspects, frames, s["segments"][0]["spacing"], avg))
                        if plan else [None] * n)
                by_zone[s["zone"]] = cols
            cols = cols or [None] * n
            dots += [(p[0], p[1], cols[i]) for i, p in enumerate(pts) if show[i]]
            if any(c is not None for c in cols):
                live[s["zone"]] = cols
            if None in cols:                     # LEDs no pattern reaches show their own look
                own = own_cache.get(s["zone"]) or own_cache.setdefault(s["zone"], self._own_colours(s["zone"], n))
                shows = [c if c is not None else own[i] for i, c in enumerate(cols)]
            else:
                shows = cols
            full += [(p[0], p[1], shows[i]) for i, p in enumerate(pts) if show[i]]
            if s["id"] == giver[s["zone"]]:
                zone_shows[s["zone"]] = shows
        self._preview.set_state((drawn, full, room))
        self._drawn = drawn
        self._publish(live, full, room, self._home_dots(devices, zone_shows, own_cache))

    def _home_dots(self, devices, zone_shows, own_cache):
        """The same colours on the Layout tab's strips, where they really are (the canvas's own copy is moved around
        for the patterns): (dots, room) for Home's picture."""
        tab = getattr(self.app, "_layout_tab", None)
        dots, xs, ys = [], [], []
        for s, n in layout_mod.shown(tab.layout.strips if tab is not None else [], devices, clones=True):
            dev, _sep, zn = s["zone"].partition("|")
            zc = ((devices.get(dev) or {}).get("zones") or {}).get(zn) if zn else devices.get(dev)
            if any((x or {}).get(k) for x in (devices.get(dev), zc) for k in ("hands_off", "on_demand")):
                continue
            cols = zone_shows.get(s["zone"]) or own_cache.get(s["zone"]) or own_cache.setdefault(
                s["zone"], self._own_colours(s["zone"], n))
            gone = layout_mod.hidden_path(s, n)
            for i, p in enumerate(layout_mod.led_points(s, n)):
                if not gone[layout_mod.path_at_led(s, n, i)] and i < len(cols):
                    dots.append((p[0], p[1], cols[i], s["id"]))
                    xs.append(p[0])
                    ys.append(p[1])
        return dots, ((min(xs), min(ys), max(xs), max(ys)) if xs else (0.0, 0.0, 1.0, 1.0))

    def idle_home(self):
        """Home's picture with the canvas off: the Layout tab's strips in the colours they show on their own."""
        return self._home_dots(self._st.get("device_configs") or {}, {}, {})

    def _own_colours(self, zone, n):
        """What a strip shows without the canvas (its pattern, effect, the wallpaper's colours), as the Layout tab works it out."""
        tab = getattr(self.app, "_layout_tab", None)
        hexes = tab.zone_colors(zone) if tab is not None else []
        out = [tuple(int(h[k:k + 2], 16) for k in (0, 2, 4)) for h in hexes[:n]]
        return out + [(0, 0, 0)] * (n - len(out))

    def _publish(self, live, full, room, home=((), (0.0, 0.0, 1.0, 1.0))):
        """Tell what each LED shows now to whoever draws the layout: the Layout tab and the editor (colours by
        strip), and Home's picture (on the Layout tab's own strips)."""
        for sink in self.sinks:
            sink(live, full, room)
        for sink in self.home_sinks:
            sink(*home)
        if self._editor is not None:
            self._editor.canvas_colors = live
            self._editor.cv.queue_draw()
