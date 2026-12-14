"""The screen as a canvas pattern: the desktop's ScreenCast portal shares a monitor, GStreamer shrinks it to
a small live frame, and the canvas samples that like any video frame. The first time, the desktop asks which
screen to share; the choice is remembered (restore token) so later starts don't ask."""

import logging
import math
import os
import shutil
import subprocess
import threading
import time

from PIL import Image, ImageChops, ImageStat

from iridia.canvas import Player, frame_size
from iridia.setups import CONFIG_DIR

logger = logging.getLogger(__name__)

def token_file(source: str) -> str:
    """Where a screen's saved approval is kept: screen_token, screen_token_2 ..."""
    return os.path.join(CONFIG_DIR, "screen_token" + ("" if source == "screen" else "_" + source[-1]))
ASK_SECONDS = 180                    # how long the desktop's "share your screen" question can stay unanswered
P = "org.freedesktop.portal"
EASE_SECONDS = 1.5
REACT_GAIN = 30.0                    # at full Reactive, a change of a tenth of the picture eases four times faster
EASE_TICK = 0.025                    # seconds between steps of the easing (40 a second)
CAPTURE_FPS = 30                     # the most frames a second taken from the desktop
K = 4                                # captured this many times larger, then averaged down: scaling straight to a
                                     # tiny frame skips most pixels, and a thin white line turns into a flicker


def available() -> bool:
    if not shutil.which("gst-launch-1.0"):
        return False
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio  # noqa: F401
    except (ImportError, ValueError):
        return False
    return True


class ScreenPlayer(Player):
    """Same as a clip's Player to the canvas, but the one frame it holds is replaced as the screen changes."""

    def __init__(self, source: str = "screen"):
        super().__init__()
        self.source = source             # which of the screens this is: "screen", "screen2" or "screen3"
        self._stop = threading.Event()
        self._proc = None
        self._target = None              # the latest capture, as a picture
        self.ease = 0.3                  # 0 to 1: how slowly the picture follows the screen (seconds = ease × EASE_SECONDS)
        self.react = 0.5                 # 0 to 1: how much a big change (a cut, a flash) cuts the easing short
        self.mean = False                # one colour, the average of the whole screen, in place of the picture

    def start(self, path: str = "", blend: bool = True, on_ready=None):
        self.stop()
        self.error, self.loading = "", True
        self._gen += 1
        self._stop = threading.Event()
        threading.Thread(target=self._run, args=(self._gen, self._stop, on_ready), daemon=True,
                         name="iridia-screencast").start()

    def stop(self):
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
        super().stop()

    def _ease_loop(self, gen, stop, wh, on_ready):
        """Show the screen, eased: every EASE_TICK the picture moves part of the way to the latest capture. This
        runs on its own clock, because the desktop only sends a frame when something changes, and easing only
        when one arrives would jump from one picture to the next."""
        shown, last, first = None, time.monotonic(), True
        while not stop.wait(EASE_TICK) and gen == self._gen:
            target = self._target
            if target is None:
                continue
            now = time.monotonic()
            tau = self.ease * EASE_SECONDS
            if shown is None or tau <= 0:
                shown = target
            else:
                if self.react > 0:       # a big change gets through fast; small flicker stays eased
                    diff = sum(ImageStat.Stat(ImageChops.difference(shown, target)).mean) / 765.0
                    tau /= 1.0 + self.react * REACT_GAIN * diff
                shown = Image.blend(shown, target, 1.0 - math.exp(-(now - last) / tau))
                # blend() truncates, so a small step never moved a channel: always take at least one level
                up, down = (d.point(lambda v: 1 if v else 0) for d in (ImageChops.subtract(target, shown),
                                                                      ImageChops.subtract(shown, target)))
                shown = ImageChops.subtract(ImageChops.add(shown, up), down)
            last = now
            with self._lock:
                if gen != self._gen:
                    return
                self._frames, self.size, self.loading = [shown.tobytes()], wh, False
            if first and on_ready:
                first = False
                on_ready()

    def _run(self, gen, stop, on_ready):
        try:
            self._cast(gen, stop, on_ready)
        except Exception as e:                          # the portal and GStreamer can fail in many ways
            logger.warning(f"Screen capture: {e}")
            if gen == self._gen:
                self.error = str(e) or e.__class__.__name__
        finally:
            if gen == self._gen:
                self.loading = False
                super().stop()

    def _cast(self, gen, stop, on_ready):
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        if not available():
            raise RuntimeError("screen capture needs GStreamer (gst-launch-1.0)")
        ctx = GLib.MainContext()
        ctx.push_thread_default()
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        me = bus.get_unique_name()[1:].replace(".", "_")
        loop = GLib.MainLoop(ctx)
        serial = [0]

        def call(method, params, sig):
            return bus.call_sync(f"{P}.Desktop", "/org/freedesktop/portal/desktop", f"{P}.ScreenCast", method,
                                 GLib.Variant(sig, params), None, Gio.DBusCallFlags.NONE, -1, None)

        def ask(method, first, opts, sig):
            """Call a portal method that answers later, on a Request object; its results, or None."""
            serial[0] += 1
            tok = f"iridia{os.getpid()}{self.source}x{int(time.time() * 1000)}x{serial[0]}"
            got = {}

            def on_resp(_c, _s, _p, _i, _n, params):
                got["r"] = params.unpack()
                loop.quit()
            sub = bus.signal_subscribe(f"{P}.Desktop", f"{P}.Request", "Response",
                                       f"/org/freedesktop/portal/desktop/request/{me}/{tok}", None,
                                       Gio.DBusSignalFlags.NONE, on_resp)
            deadline = time.monotonic() + ASK_SECONDS

            def tick():
                if stop.is_set() or time.monotonic() > deadline:
                    loop.quit()
                    return False
                return True
            src = GLib.timeout_source_new(500)          # on this thread's context: timeout_add would use the default one
            src.set_callback(tick)
            src.attach(ctx)
            try:
                call(method, (*first, dict(opts, handle_token=GLib.Variant("s", tok))), sig)
                loop.run()
            finally:
                src.destroy()
                bus.signal_unsubscribe(sub)
            if "r" not in got:
                return None
            code, res = got["r"]
            if code != 0:
                raise RuntimeError("screen sharing was cancelled" if code == 1 else "the desktop refused screen sharing")
            return res

        v = GLib.Variant
        res = ask("CreateSession", (), {"session_handle_token": v("s", f"iridia{os.getpid()}{self.source}")}, "(a{sv})")
        if res is None:
            return
        session = res["session_handle"]
        proc = None
        try:
            opts = {"types": v("u", 1), "cursor_mode": v("u", 1), "multiple": v("b", False), "persist_mode": v("u", 2)}
            try:
                with open(token_file(self.source), encoding="utf-8") as f:
                    token = f.read().strip()
                if token:
                    opts["restore_token"] = v("s", token)
            except OSError:
                pass
            if ask("SelectSources", (session,), opts, "(oa{sv})") is None:
                return
            res = ask("Start", (session, ""), {}, "(osa{sv})")
            if res is None:
                return
            if res.get("restore_token"):
                os.makedirs(CONFIG_DIR, exist_ok=True)
                with open(token_file(self.source), "w", encoding="utf-8") as f:
                    f.write(res["restore_token"])
                os.chmod(token_file(self.source), 0o600)
            node, props = res["streams"][0]
            w, h = frame_size(tuple(props.get("size") or (16, 9)))
            reply, fds = bus.call_with_unix_fd_list_sync(
                f"{P}.Desktop", "/org/freedesktop/portal/desktop", f"{P}.ScreenCast", "OpenPipeWireRemote",
                v("(oa{sv})", (session, {})), None, Gio.DBusCallFlags.NONE, -1, None, None)
            fd = fds.get(reply.unpack()[0])
            os.set_inheritable(fd, True)
            cmd = ["gst-launch-1.0", "-q", "pipewiresrc", f"fd={fd}", f"path={node}", "do-timestamp=true", "!",
                   "videorate", "drop-only=true", "!", f"video/x-raw,framerate={CAPTURE_FPS}/1", "!", "videoscale", "!",
                   "videoconvert", "!", f"video/x-raw,format=RGB,width={w * K},height={h * K}", "!", "fdsink", "fd=1"]
            self._proc = proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=[fd])
            os.close(fd)
            logger.info(f"Screen capture: {props.get('size')} shared as {w}x{h}")
            size = w * h * K * K * 3
            self._target = None
            threading.Thread(target=self._ease_loop, args=(gen, stop, (w, h), on_ready), daemon=True,
                             name="iridia-screen-ease").start()
            while not stop.is_set():
                frame = proc.stdout.read(size)
                if len(frame) < size:
                    if not stop.is_set():
                        raise RuntimeError("screen sharing stopped")
                    break
                img = Image.frombytes("RGB", (w * K, h * K), frame).reduce(K)     # the average of each K×K block
                if self.mean:                                                      # the whole screen as one colour
                    img = Image.new("RGB", (w, h), img.resize((1, 1), Image.BOX).getpixel((0, 0)))
                self._target = img
        finally:
            if proc is not None and proc.poll() is None:      # ours: a newer capture's process is left alone
                proc.terminate()
            try:
                bus.call_sync(f"{P}.Desktop", session, f"{P}.Session", "Close", None, None, Gio.DBusCallFlags.NONE, -1, None)
            except GLib.Error:
                pass
            ctx.pop_thread_default()
