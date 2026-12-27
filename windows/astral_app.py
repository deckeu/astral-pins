"""astral-pins for Windows: tray icon, readout popup and over-current watchdog."""
import argparse
import html
import json
import logging
import logging.handlers
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from collections import deque
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, QPointF, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QColor, QCursor, QDesktopServices, QFont, QFontMetricsF, QGuiApplication, QIcon,
                           QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QDoubleSpinBox, QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QPushButton, QSpinBox, QSystemTrayIcon, QVBoxLayout, QWidget)

sys.path.insert(1, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import astral_core as core  # noqa: E402
import astral_hw as hw  # noqa: E402
import astral_phone  # noqa: E402  (shared with the Linux version)

log = logging.getLogger("astral-pins")
WINDOWS = sys.platform == "win32"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "astral-pins"
CONFIG, LOG_FILE = DATA_DIR / "settings.json", DATA_DIR / "astral-pins.log"
HISTORY_S, KEEP_S, STALE_S = 120, 3600, 5   # default and longest time axis of the graphs
KEEP = 7500             # samples kept: an hour at 1 s, 12 minutes at 100 ms
REPEAT_S = 0.9          # a repeated value is stored only this often, so that graphs show
                        # a line between two new values instead of steps
LABELS = {"astral": "GPU sensor", "wireview": "WireView"}
SHUTDOWN_TIMEOUT_S = 10
REOPEN_MS = 5000        # a critical alert that was closed without an answer comes back
GAP_S = 6               # nothing measured for this long: leave a gap in the graph
SCALE_A = 10.0                      # full scale of the pin bars

GREEN, AMBER, RED, GREY = map(QColor, ("#4dcc66", "#ffb326", "#f24040", "#737373"))
BLUE = QColor("#6babf2")
BG, PANEL, FG, DIM = map(QColor, ("#14171a", "#24262b", "#edf0f2", "#8c949e"))


def alpha(color, a):
    c = QColor(color)
    c.setAlphaF(a)
    return c


TOPS = (2, 4, 6, 8, 10, 12, 16, 20, 30, 40, 50, 60, 100, 200, 300, 400, 500, 600, 800, 1000, 2000)


def ago(s):
    """Label of a point on the time axis, s seconds back."""
    if s < 120 and s != 60:
        return f"−{s} s"
    return f"−{s // 60} min" if s % 60 == 0 else f"−{s // 60}:{s % 60:02d} min"


def unbroken(points, gap):
    """Splits (x, y, seconds ago) points where nothing was measured for more than gap s."""
    runs = []
    for p in points:
        if runs and runs[-1][-1][2] - p[2] <= gap:
            runs[-1].append(p)
        else:
            runs.append([p])
    return runs


FILL = 0.3              # opacity of the area below a line
# Pin areas of the stacked graph. None is close to the green, amber and red of the status, and
# neighbours stay distinct with the common kinds of colour blindness.
PINS = [QColor("#" + c) for c in "2a76c3 a32c74 9583fa 08acb9 7444b4 d76ac0".split()]


def slice_s(span):
    """Seconds that share one point of a graph."""
    return max(0.1, span / 120)


def slices(samples, span, together=False):
    """[(time, watts, pin amps)] -> [(seconds ago, watts, pin amps)] with one point per slice.

    A point is the highest reading of its slice: always a measured value, and no peak is lost.
    With together, its pins are those of the one reading with the highest total, so that they
    add up; otherwise each pin has its own highest reading.
    The slices are fixed in time; otherwise the line would change shape while it moves.
    """
    now, width, groups = samples[-1][0], slice_s(span), {}
    for s in samples:
        groups.setdefault(int(s[0] // width), []).append(s)

    def point(ago, g):
        if together:
            return ago, *max(g, key=lambda s: s[1])[1:]
        return ago, max(s[1] for s in g), [max(p) for p in zip(*(s[2] for s in g))]
    out = [point(now - sum(s[0] for s in g) / len(g), g) for g in groups.values()]
    # The newest slice is still filling up; a full slice's worth keeps the line's end calm.
    out[-1] = point(0.0, [s for s in samples if now - s[0] < width])
    return out


def stack(watts, amps, unit):
    """The upper edge of every pin's area; the last one is the total."""
    total, edges, at = sum(amps), [], 0.0
    scale = 1 if unit == "A" else watts / total if total > 0 else 0
    for a in amps:
        at += a * scale
        edges.append(at)
    return edges


def settled(states, warn):
    """One state to show for the readings of the last half second: their average, but the
    highest reading of a pin that reached the warning level."""
    if len(states) == 1:
        return states[0]

    def mean(v):
        return sum(v) / len(v)
    pins = []
    for same in zip(*(s["pins"] for s in states)):
        amps = [a for *_, a in same]
        pins.append((same[0][0], mean([v for _, v, _ in same]),
                     max(amps) if max(amps) >= warn else mean(amps)))
    new = {**states[-1], "pins": pins}
    for k in ("total_w", "total_a"):
        if k in new:
            new[k] = mean([s[k] for s in states])
    return new


def axis_top(values):
    hi = max(values, default=0)
    return next((t for t in TOPS if t >= hi * 1.03), hi or 1)


def pin_color(a):
    return RED if a >= core.LIMIT_A else AMBER if a >= core.WARN_A else GREEN


def self_command(*args):
    """Command line that starts this program again (packaged exe or script)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, os.path.abspath(__file__), *args]


def load_settings():
    try:
        d = json.loads(CONFIG.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(d):
    try:
        CONFIG.write_text(json.dumps(d), "utf-8")
    except OSError as e:
        log.warning("can't save settings: %s", e)


# ---------------------------------------------------------------- monitor ---
class Monitor(QObject):
    """Samples both devices once a second in its own thread and runs the alarm.

    The shutdown decision is made here, so it doesn't depend on the UI responding.
    """
    updated = Signal(dict)          # {"astral": state, "wireview": state}
    alert = Signal(dict)            # open or update the alert dialog
    ended = Signal()                # a critical alert is over by itself
    notice = Signal(str)
    finished = Signal()             # test mode only: the dry run is over

    def __init__(self, links, dry_run=False, interval=1.0):
        super().__init__()
        self.links, self.dry_run, self.interval = links, dry_run, interval
        self.alarm, self.lock = core.Alarm(), threading.Lock()
        self.spread_a = core.SPREAD_A
        self.requests = queue.Queue()
        self.stop = threading.Event()
        self.shutting_down = False      # test mode only: the dry run is over
        self.turning_off, self.problem = threading.Lock(), None     # why the last shutdown failed
        self.published, self.published_level = -1e9, 0
        self.lost_since, self.lost_told = {}, set()
        self.thread = threading.Thread(target=self._run, name="monitor", daemon=True)

    def start(self):
        self.thread.start()

    def set_interval(self, ms):
        self.interval = ms / 1000
        if "wireview" in self.links:            # the Astral is read often enough at any setting
            self.links["wireview"].every_s = self.interval
        log.info("measuring every %d ms", ms)

    def set_spread(self, a):
        self.spread_a = a
        log.info("warning if two pins differ by %g A or more", a)

    def close(self):
        self.stop.set()
        self.thread.join(4)

    # --- called from the UI thread
    def ignore(self, rev=None):
        """rev: the version of the alert the user has seen."""
        with self.lock:
            if self.alarm.answer_ignore(time.monotonic(), rev):
                log.info("alert ignored by user")
                self.problem = None
        if self.dry_run:
            self.finished.emit()

    def seconds_left(self):
        with self.lock:
            return self.alarm.seconds_left(time.monotonic())

    def shutdown(self, reason):
        """Returns at once; Windows is asked in another thread, so that measuring goes on."""
        if self.shutting_down or not self.turning_off.acquire(blocking=False):
            return
        log.warning("SHUTDOWN%s: %s", " (dry run)" if self.dry_run else "", reason)
        if self.dry_run or not WINDOWS:
            self.shutting_down = True
            self.turning_off.release()
            self.finished.emit()
            return
        try:
            threading.Thread(target=self._turn_off, name="shutdown", daemon=True).start()
        except RuntimeError as e:                   # no more threads: the caller has to wait
            log.error("no thread for the shutdown: %s", e)
            self._turn_off()

    def _turn_off(self):
        try:
            problem = self._ask_windows()
            told, self.problem = self.problem, problem
            if problem:
                log.error("shutdown failed: %s", problem)
                if not told:                        # once; the alert keeps showing it
                    self.notice.emit("Windows refused the shutdown. Turn the PC off now.")
        finally:                                    # the next try must always be possible
            self.turning_off.release()

    @staticmethod
    def _ask_windows():
        """Returns None if it worked, else what went wrong."""
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "shutdown.exe")
        try:
            r = subprocess.run([exe, "/s", "/f", "/t", "0"], capture_output=True, text=True,
                               errors="replace", timeout=SHUTDOWN_TIMEOUT_S,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            return str(e) or type(e).__name__
        if r.returncode in (0, 1115):               # 1115: already shutting down
            return None
        return r.stderr.strip() or f"error {r.returncode}"

    # --- monitor thread
    def _run(self):
        log.info("watchdog started%s", " (test, dry run)" if self.dry_run else "")
        while not self.stop.is_set():
            t0 = time.monotonic()
            try:
                self.tick()
            except Exception:                       # must never end the watchdog
                log.exception("monitor error")
            self.stop.wait(max(0.002, min(self.interval, core.PROTECT_S) - (time.monotonic() - t0)))
        for link in self.links.values():
            link.close()

    def tick(self):
        wv = self.links.get("wireview")
        while not self.requests.empty():
            name = self.requests.get()
            if wv is not None and wv.dev is not None:
                try:
                    wv.dev.screen(name)
                    log.info("WireView screen: %s", name)
                except (OSError, KeyError) as e:
                    log.warning("WireView screen change failed: %s", e)

        readings, levels, why, news = {}, {}, [], {}
        for key, link in self.links.items():
            d = link.poll()
            self._track_loss(key, link, d)
            if d is None:
                news[key] = None
                continue
            readings[key] = d
            levels[key], reasons, faults = core.assess(d["pins"], d.get("faults", ()), self.spread_a)
            if getattr(link, "fresh", True):
                news[key] = faults
            why += [f"{LABELS[key]}: {r}" for r in reasons]

        with self.lock:
            now = time.monotonic()
            action = self.alarm.step(news, now)
            sustained, shown, rev = self.alarm.level, self.alarm.shown, self.alarm.rev
            why += [f"{LABELS[key]}: the current keeps going over {core.LIMIT_A} A and back"
                    for key in self.alarm.swinging()]
        # The display follows the user's interval; the alarm above doesn't.
        if now - self.published >= self.interval - 0.005 or sustained != self.published_level:
            self.published, self.published_level = now, sustained
            self.updated.emit({
                key: {**readings[key], "t": now, "level": min(levels[key], sustained)}
                if key in readings else {"error": link.err}
                for key, link in self.links.items()})
        if action == "show":
            log.warning("alert level %d: %s", shown, "; ".join(why))
            self.alert.emit({"level": shown, "rev": rev, "why": why, "readings": readings})
        elif action == "ended":
            log.info("no longer critical, countdown stopped")
            self.problem = None
            self.ended.emit()
        elif action == "shutdown":
            self.shutdown("critical alert unanswered: " + "; ".join(why))

    def _track_loss(self, key, link, d):
        """Tell the user once if a device that was working stays unreadable for 30 s."""
        if d is not None:
            self.lost_since[key] = None
            self.lost_told.discard(key)
        elif key in self.lost_since and key not in self.lost_told:
            since = self.lost_since[key] = self.lost_since[key] or time.monotonic()
            if time.monotonic() - since > 30:
                self.lost_told.add(key)
                self.notice.emit(f"{link.name} can't be read any more; "
                                 "its per-pin protection is paused.")


class FakeAstral:
    """Two pins over the limit, for --test-alert."""
    model = "TEST DATA"

    def read(self):
        amps = (2.1, 9.8, 2.0, 9.7, 1.9, 2.2)
        return {"pins": [(i + 1, 12.1, a) for i, a in enumerate(amps)], "model": self.model}

    def close(self):
        pass


# ---------------------------------------------------------------- display ---
class Source:
    """Latest state, peaks and history of one device."""

    def __init__(self, key):
        self.key, self.st, self.seen = key, {}, False
        self.view, self.view_t, self.recent = None, 0.0, []     # what the popup shows
        self.peaks = [0.0] * 6
        self.times = deque(maxlen=KEEP)       # one entry per sample in each
        self.watts, self.amps = deque(maxlen=KEEP), deque(maxlen=KEEP)

    def update(self, st):
        self.st = st
        if "pins" in st:
            self.seen = True
            amps = [a for *_, a in st["pins"]]
            self.peaks = [max(p, a) for p, a in zip(self.peaks, amps)]
            now = st["t"]
            self.recent.append(self.st)
            if self.view is None or now - self.view_t >= 0.45 or \
                    self.st.get("level") != self.view.get("level"):
                self.view, self.view_t, self.recent = settled(self.recent, core.WARN_A), now, []
            if self.amps and amps == self.amps[-1] and st["t"] - self.times[-1] < REPEAT_S:
                return
            self.times.append(st["t"])
            self.watts.append(self.total_w())
            self.amps.append(amps)

    def visible(self, span, together=False):
        """The last span seconds, as slices()."""
        now, out = self.times[-1], []
        for s in zip(reversed(self.times), reversed(self.watts), reversed(self.amps)):
            if now - s[0] > span + slice_s(span):       # the oldest slice must be whole
                break
            out.append(s)
        return slices(out[::-1], span, together)

    def live(self):
        return "pins" in self.st and time.monotonic() - self.st["t"] <= STALE_S

    def level(self):
        return self.st["level"] if self.live() else 0

    def total_w(self, st=None):
        st = st or self.st
        return st.get("total_w", sum(v * a for _, v, a in st["pins"]))

    def total_a(self, st=None):
        st = st or self.st
        return st.get("total_a", sum(a for *_, a in st["pins"]))

    def reset_peaks(self):
        self.peaks = [a for *_, a in self.st["pins"]] if self.live() else [0.0] * 6


class Phone:
    """Optional server for the Android app; off until the user turns it on."""

    def __init__(self, settings, notify):
        self.settings, self.notify = settings, notify
        self.server, self.states = None, {}
        if settings.get("phone_on"):
            self.start()

    def start(self):
        config = astral_phone.valid_config(self.settings.get("phone"))
        if config != self.settings.get("phone"):
            self.settings["phone"] = config
            save_settings(self.settings)
        try:
            self.server = astral_phone.PhoneServer(self.sources, config, core.WARN_A,
                                                   core.LIMIT_A, log=log.info,
                                                   interval_ms=self.interval_ms)
            self.server.start()
        except OSError as e:
            self.server = None
            log.warning("phone access failed: %s", e)
            self.notify(f"Couldn't turn on phone access: {e}")

    def stop(self):
        if self.server:
            self.server.close()
            self.server = None

    def toggle(self):
        self.stop() if self.server else self.start()
        self.settings["phone_on"] = self.server is not None
        save_settings(self.settings)

    def interval_ms(self):
        return astral_phone.valid_ms(self.settings.get("interval_ms"))

    def sources(self):
        """Runs in the server's threads; self.states is replaced, never modified."""
        now, out = time.monotonic(), []
        for key, st in self.states.items():
            if key == "wireview" and "pins" not in st:
                continue
            out.append(astral_phone.public_source(key, st, now - st.get("t", now)))
        return out

    def text(self, wide=True):
        """What to show next to the button."""
        if not self.server:
            return "See these readings on your phone or tablet" if wide else ""
        code = self.server.code
        host = f"Phone app is on  ·  {self.server.meta['name']}  ·  " if wide else ""
        return f"{host}Code {code[:4]} {code[4:]}"


def font(size, bold=False, mono=False):
    f = QFont()
    f.setFamilies(["Consolas", "DejaVu Sans Mono"] if mono else ["Segoe UI", "Noto Sans"])
    f.setPixelSize(round(size * 96 / 72))
    f.setBold(bold)
    return f


def draw_text(p, x, y, s, size=10, color=FG, bold=False, mono=False, align="l"):
    """Draw s with its top at y; returns (left, width, height)."""
    f = font(size, bold, mono)
    m = QFontMetricsF(f)
    w = m.horizontalAdvance(s)
    x -= w if align == "r" else w / 2 if align == "c" else 0
    p.setFont(f)
    p.setPen(color)
    p.drawText(QPointF(x, y + m.ascent()), s)
    return x, w, m.height()


def render_icon(src, level):
    """Six bars, one per pin, with a colored border while an alert is active."""
    icon = QIcon()
    for size in (16, 20, 24, 32, 48):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(RED if level == 2 else AMBER, max(1.5, size / 12)) if level else Qt.NoPen)
        p.setBrush(BG)
        inset = size / 24 if level else 0
        p.drawRoundedRect(QRectF(inset, inset, size - 2 * inset, size - 2 * inset),
                          size * .18, size * .18)
        pad, gap = size * .14, size * .06
        bw, h = (size - 2 * pad - 5 * gap) / 6, size - 2 * pad
        for i in range(6):
            a = src.st["pins"][i][2] if src.live() else 0
            bar = h * max(.06, min(1, a / SCALE_A))
            p.fillRect(QRectF(pad + i * (bw + gap), pad + h - bar, bw, bar),
                       pin_color(a) if src.live() else GREY)
        p.end()
        icon.addPixmap(pm)
    return icon


def beside_taskbar(w, h, anchor, full, area):
    """(x, y, side) for a popup that touches the taskbar at side and is near anchor (the icon).

    The icon can be in the overflow area, well away from the taskbar, so its position only counts
    along the taskbar. full, area: the screen with and without the taskbar. If that hides itself
    there is no such edge, and the popup goes next to the icon."""
    c = anchor.center()
    left, top, right, bottom = area.left(), area.top(), area.right() + 1, area.bottom() + 1
    x = max(left + 8, min(c.x() - w // 2, right - w - 8))
    y = max(top + 8, min(c.y() - h // 2, bottom - h - 8))
    if bottom <= full.bottom():
        return x, max(top, bottom - h), "bottom"
    if top > full.top():
        return x, top, "top"
    if left > full.left():
        return left, y, "left"
    if right <= full.right():
        return right - w, y, "right"
    y = anchor.top() - h - 10 if c.y() > area.center().y() else anchor.bottom() + 10
    return x, max(top + 8, min(y, bottom - h - 8)), None


class Readout(QWidget):
    """The popup: one card per device. Qt.Popup makes it close on an outside click."""
    CW, BASE_H, EXTRA_H, FOOT_H = 400, 404, 290, 42

    def __init__(self, sources, settings, on_screen, phone=None, on_interval=None):
        super().__init__(None, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.sources, self.settings, self.on_screen = sources, settings, on_screen
        self.links, self.hidden_at, self.anchor, self.side = [], 0.0, None, None
        self.phone = phone or Phone({}, print)
        self.update_to = None                       # number of a newer version
        self.updating = ""                          # progress while it is being installed
        self.on_update = self.open_releases
        self.on_spread = lambda a: None
        self.on_interval = on_interval or (lambda ms: None)
        self.span, self.mouse, self.tip = HISTORY_S, None, None     # time axis, seconds
        self.setMouseTracking(True)

    def cards(self):
        """The Astral card always; the WireView's once it has been seen."""
        return [s for s in self.sources if s.key == "astral" or s.seen]

    def shown(self):
        """The section below the cards: "pins", "stack" or none."""
        return self.settings.get("section", "pins" if self.settings.get("pin_graphs") else "")

    def hideEvent(self, ev):
        self.hidden_at = time.monotonic()

    def popup(self, anchor):
        """Show at the taskbar, near anchor (the icon's global QRect)."""
        self.anchor = anchor
        w = self.CW * len(self.cards())
        h = self.BASE_H + (self.EXTRA_H if self.shown() else 0) + self.FOOT_H
        screen = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        x, y, self.side = beside_taskbar(w, h, anchor, screen.geometry(), screen.availableGeometry())
        self.setFixedSize(w, h)
        self.move(x, y)
        self.show()
        self.update()

    def refresh(self):
        if self.isVisible():
            if self.width() != self.CW * len(self.cards()):
                self.popup(self.anchor)             # a card appeared
            self.update()

    def mouseMoveEvent(self, ev):
        self.mouse = ev.position()
        self.update()

    def leaveEvent(self, ev):
        self.mouse = None
        self.update()

    def wheelEvent(self, ev):
        """The mouse wheel changes the time axis; a double click resets it."""
        self.span = max(10, min(KEEP_S, self.span * 1.25 ** (-ev.angleDelta().y() / 120)))
        self.update()

    def mouseDoubleClickEvent(self, ev):
        if any(rect.contains(ev.position()) for rect, _ in self.links):
            self.mousePressEvent(ev)
        else:
            self.span = HISTORY_S
            self.update()

    def mousePressEvent(self, ev):
        for rect, action in self.links:
            if rect.contains(ev.position()):
                action()
                self.update()
                return
        super().mousePressEvent(ev)                 # outside: let Qt close the popup

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self.hide()

    def edit_settings(self):
        self.hide()
        dialog = SettingsDialog(self.phone.interval_ms(),
                                core.valid_spread(self.settings.get("max_spread_a")))
        if dialog.exec():
            self.settings["interval_ms"] = dialog.field.value()
            self.settings["max_spread_a"] = round(dialog.spread.value(), 1)
            save_settings(self.settings)
            self.on_interval(dialog.field.value())
            self.on_spread(self.settings["max_spread_a"])

    def open_releases(self):
        self.hide()
        QDesktopServices.openUrl(QUrl(astral_phone.RELEASES))

    def toggle_section(self, name):
        self.settings["section"] = "" if self.shown() == name else name
        save_settings(self.settings)
        self.popup(self.anchor)

    def set_unit(self, unit):
        self.settings["stack_unit"] = unit
        save_settings(self.settings)

    def next_screen(self):
        names = list(core.WV_SCREENS)
        cur = self.settings.get("wv_screen")
        new = names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]
        self.settings["wv_screen"] = new
        save_settings(self.settings)
        self.on_screen(new)

    # --- drawing
    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(alpha(Qt.white, .12), 1))
        p.setBrush(BG)
        # No border or round corners where it touches the taskbar: that part is outside the window.
        out = {"left": (-14, 0, 0, 0), "top": (0, -14, 0, 0), "right": (0, 0, 14, 0),
               "bottom": (0, 0, 0, 14)}.get(self.side, (0, 0, 0, 0))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5).adjusted(*out), 12, 12)
        self.links, self.tip = [], None
        for i, src in enumerate(self.cards()):
            if i:
                p.fillRect(QRectF(i * self.CW, 12, 1, self.height() - 24), alpha(Qt.white, .10))
            p.save()
            p.translate(i * self.CW, 0)
            self.draw_card(p, src, i * self.CW)
            p.restore()
        y = self.height() - self.FOOT_H
        p.fillRect(QRectF(1, y, self.width() - 2, self.FOOT_H - 12), BG)
        p.fillRect(QRectF(16, y, self.width() - 32, 1), alpha(Qt.white, .10))
        x, on, wide = 16, bool(self.phone.server), self.width() > self.CW
        if on:
            x += 12 + draw_text(p, x, y + 13, self.phone.text(wide), 9, FG, True)[1]
        x = self.button(p, x, y + 8, "Turn off" if on else "Turn on phone app",
                        self.phone.toggle, None if on else GREEN)
        if not on:
            draw_text(p, x + 12, y + 13, self.phone.text(wide), 9, DIM)
        x = self.button(p, -(self.width() - 16), y + 8, "Settings",
                        self.edit_settings)
        if self.update_to:
            text = self.updating or (f"Update to {self.update_to}" if wide else "Update")
            self.button(p, 8 - x, y + 8, text, self.on_update, BLUE)
        if self.tip:
            self.draw_tip(p, *self.tip)
        p.end()

    def button(self, p, x, y, s, action, color=None):
        """A filled button with its left edge at x (or right edge at -x); returns its other edge."""
        m = QFontMetricsF(font(9, True))
        w, h = m.horizontalAdvance(s) + 24, 26
        rect = QRectF(-x - w if x < 0 else x, y, w, h)
        fill = QColor(color or "#383d45")
        p.setPen(Qt.NoPen)
        p.setBrush(fill.lighter(115) if self.mouse and rect.contains(self.mouse) else fill)
        p.drawRoundedRect(rect, 6, 6)
        draw_text(p, rect.x() + 12, y + (h - m.height()) / 2, s, 9, BG if color else FG, True)
        self.links.append((rect, action))
        return rect.left() if x < 0 else rect.right()

    def link(self, p, x0, x, s, action, color=DIM, align="l", y=BASE_H - 24):
        left, w, h = draw_text(p, x, y, s, 9, color, align=align)
        self.links.append((QRectF(x0 + left - 6, y - 4, w + 12, h + 8), action))

    def draw_card(self, p, src, x0):
        w, hb, st = self.CW, self.BASE_H, src.st
        if x0 == 0:
            for x, name, label in ((16, "pins", "pin graphs"), (112, "stack", "stacked graph")):
                on = self.shown() == name
                self.link(p, x0, x, ("▾ " if on else "▸ ") + label,
                          lambda name=name: self.toggle_section(name), FG if on else DIM)
        if not src.live():
            name = "WireView" if src.key == "wireview" else "GPU sensor"
            draw_text(p, w / 2, hb / 2 - 40, f"{name} not available", 15, DIM, True, align="c")
            p.setFont(font(9))
            p.drawText(QRectF(24, hb / 2 - 8, w - 48, 80),
                       int(Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap),
                       st.get("error") or "waiting for data")
            return
        st = src.view
        pins, lvl, faults = st["pins"], src.level(), st.get("faults", [])
        amps, volts = [a for *_, a in pins], [v for _, v, _ in pins]

        # header
        where = f"fw {st['fw']}  ·  inline" if "fw" in st else "GPU-side sensor"
        draw_text(p, 16, 10, f"{st['model']}  ·  {where}", 9, DIM)
        left, tw, _ = draw_text(p, 16, 24, f"{src.total_w(st):.0f}", 30, FG, True, True)
        draw_text(p, left + tw + 10, 44, "W", 14, DIM, True)
        draw_text(p, w - 16, 28, f"{src.total_a(st):.2f} A", 14, FG, True, True, "r")
        chip, col = (("CRITICAL", RED) if lvl == 2 else ("WARNING", AMBER) if lvl
                     else ("FAULT", AMBER) if faults else ("OK", GREEN))
        draw_text(p, w - 16, 52, chip, 10, col, True, align="r")

        # pin rows
        bx, bw = 46, w - 196
        for i, (pin, v, a) in enumerate(pins):
            y = 84 + i * 30
            draw_text(p, 16, y + 3, f"P{pin}", 10, DIM, True)
            p.fillRect(QRectF(bx, y + 4, bw, 14), PANEL)
            p.fillRect(QRectF(bx, y + 4, bw * min(1, a / SCALE_A), 14), pin_color(a))
            for mark, mc in ((core.WARN_A, AMBER), (core.LIMIT_A, RED)):
                p.fillRect(QRectF(bx + bw * mark / SCALE_A, y + 2, 1.2, 18), alpha(mc, .7))
            p.fillRect(QRectF(bx + bw * min(1, src.peaks[i] / SCALE_A) - 1, y + 4, 2, 14), FG)
            draw_text(p, w - 88, y + 2, f"{a:.2f}A", 11, FG, True, True, "r")
            draw_text(p, w - 16, y + 3, f"{v:.3f}V", 9, DIM, mono=True, align="r")

        # stats and device line
        spread = max(amps) - min(amps)
        draw_text(p, 16, 268, f"spread {spread:.2f} A", 9,
                  AMBER if core.uneven(pins, core.valid_spread(
                      self.settings.get("max_spread_a"))) else DIM, mono=True)
        draw_text(p, w / 2, 268, f"peak {max(src.peaks):.2f} A", 9, DIM, mono=True, align="c")
        draw_text(p, w - 16, 268, f"min {min(volts):.3f} V", 9, DIM, mono=True, align="r")
        if src.key == "wireview":
            temps = "  ".join(f"{n} {t:.1f}°" if t is not None else f"{n} –"
                              for n, t in st["temps"])
            if faults:
                draw_text(p, 16, 286, "fault: " + ", ".join(faults), 8, AMBER)
            else:
                draw_text(p, 16, 286, temps, 8, DIM, mono=True)
                if st["psu_cap_w"]:
                    draw_text(p, w - 16, 286, f"PSU {st['psu_cap_w']} W", 8, DIM,
                              mono=True, align="r")
        else:
            draw_text(p, 16, 286, "onboard IT8915FN  ·  NVAPI I2C", 8, DIM, mono=True)

        # power history
        data = src.visible(self.span)
        self.graph(p, x0, 16, 308, w - 32, hb - 338, [(t, v) for t, v, _ in data],
                   axis_top([50] + [v for _, v, _ in data]), "W", GREEN)

        self.link(p, x0, w - 16, "↺ reset peaks", src.reset_peaks, align="r")
        if src.key == "wireview":
            cur = self.settings.get("wv_screen")
            self.link(p, x0, 150, f"▣ screen: {cur.capitalize()} ›" if cur else "▣ change screen ›",
                      self.next_screen, FG if cur else DIM)
        if self.shown() == "pins":
            self.draw_pin_graphs(p, src, x0)
        elif self.shown() == "stack":
            self.draw_stack(p, src, x0)

    def draw_pin_graphs(self, p, src, x0):
        """2x3 grid of per-pin current history on one shared scale."""
        w, y0 = self.CW, self.BASE_H
        p.fillRect(QRectF(16, y0, w - 32, 1), alpha(Qt.white, .10))
        data = src.visible(self.span)
        top = axis_top([2.0] + [a for *_, amps in data for a in amps])
        cw, ch = (w - 44) / 2, (self.EXTRA_H - 14) / 3
        for i, (pin, _, a) in enumerate(src.view["pins"]):
            cx, cy = 16 + (i % 2) * (cw + 12), y0 + 10 + (i // 2) * ch
            draw_text(p, cx, cy, f"P{pin}", 9, DIM, True)
            draw_text(p, cx + 30, cy - 1, f"{a:.2f} A", 10, pin_color(a), True, True)
            draw_text(p, cx + cw, cy + 1, f"max {src.peaks[i]:.2f}", 8, DIM, mono=True, align="r")
            points = [(t, amps[i]) for t, _, amps in data]
            self.graph(p, x0, cx, cy + 18, cw, ch - 22, points, top, "A",
                       pin_color(max(v for _, v in points)), (core.WARN_A, core.LIMIT_A))

    def draw_stack(self, p, src, x0):
        """All pins in one graph, on top of each other: the upper edge is the total."""
        w, y0 = self.CW, self.BASE_H
        p.fillRect(QRectF(16, y0, w - 32, 1), alpha(Qt.white, .10))
        unit = "A" if self.settings.get("stack_unit") == "A" else "W"
        draw_text(p, 16, y0 + 9, "All pins, adding up to the total", 9, DIM)
        for x, u, label in ((w - 64, "W", "watts"), (w - 16, "A", "amps")):
            self.link(p, x0, x, label, lambda u=u: self.set_unit(u), FG if u == unit else DIM,
                      align="r", y=y0 + 9)
        data = [(t, stack(v, amps, unit)) for t, v, amps in src.visible(self.span, True)]
        at = self.graph(p, x0, 16, y0 + 32, w - 32, self.EXTRA_H - 32 - 48,
                        [(t, e[-1]) for t, e in data],
                        axis_top([50 if unit == "W" else 4] + [e[-1] for _, e in data]), unit, FG,
                        areas=[e for _, e in data])
        # The legend has the values of the hovered point, otherwise the current ones.
        pins = src.view["pins"]
        amps = [a for *_, a in pins]
        edges = stack(src.total_w(src.view), amps, unit)
        if at is not None:
            edges = next(e for t, e in data if t == at)
        for i, (pin, *_) in enumerate(pins):
            x, y = 16 + (i % 3) * (w - 32) / 3, y0 + self.EXTRA_H - 42 + (i // 3) * 19
            p.fillRect(QRectF(x, y + 3, 10, 10), PINS[i])
            draw_text(p, x + 16, y, f"P{pin}", 9, DIM, True)
            v = edges[i] - (edges[i - 1] if i else 0)
            draw_text(p, x + 40, y, f"{v:.2f} A" if unit == "A" else f"{v:.0f} W", 9,
                      pin_color(amps[i]) if at is None and amps[i] >= core.WARN_A else FG,
                      True, True)

    def graph(self, p, x0, x, y, w, h, points, top, unit, color, marks=(), areas=None):
        """(seconds ago, value) points with a value axis, a time axis and the hovered reading.

        areas: for each point the upper edges of the areas below the line. Returns the seconds
        ago of the hovered point, if any.
        """
        gx, gw, gh = x + 34, w - 34, h - 13
        p.fillRect(QRectF(gx, y, gw, gh), PANEL)
        for i in range(3):
            ly = y + gh * i / 2
            p.fillRect(QRectF(gx, ly, gw, 1), alpha(Qt.white, .13))
            draw_text(p, gx - 4, ly - (0, 6, 11)[i], f"{top * (2 - i) / 2:g} {unit}", 7, DIM,
                      align="r")
        p.fillRect(QRectF(gx + gw / 2, y, 1, gh), alpha(Qt.white, .13))
        span = max(10, round(self.span / 10) * 10)
        for tx, s, al in ((gx, ago(span), "l"), (gx + gw / 2, ago(span // 2), "c"),
                          (gx + gw, "now", "r")):
            draw_text(p, tx, y + gh + 1, s, 7, DIM, align=al)
        for mark, mc in zip(marks, (AMBER, RED)):
            if mark < top:
                p.fillRect(QRectF(gx, y + gh - gh * mark / top, gw, 1), alpha(mc, .6))
        def level(v):
            return y + gh - (gh - 1) * min(1, v / top)
        spots = [(gx + gw - gw * t / span, level(v), t, v, k)
                 for k, (t, v) in enumerate(points) if t <= span]
        runs = unbroken(spots, max(GAP_S, 1.6 * slice_s(span)))
        for run in runs if areas else ():
            for i in reversed(range(len(PINS))):        # each covers the ones above its edge
                area = QPainterPath(QPointF(run[0][0], y + gh))
                for s in run:
                    area.lineTo(s[0], level(areas[s[4]][i]))
                area.lineTo(run[-1][0], y + gh)
                area.closeSubpath()
                p.fillPath(area, PINS[i])
                p.strokePath(area, QPen(PANEL, 1))
        path, below = QPainterPath(), QPainterPath()
        for run in () if areas else runs:               # see-through, so the limits stay visible
            below.moveTo(run[0][0], y + gh)
            for s in run:
                below.lineTo(*s[:2])
            below.lineTo(run[-1][0], y + gh)
            below.closeSubpath()
        p.fillPath(below, alpha(color, FILL))
        for run in runs:
            path.moveTo(*run[0][:2])
            for s in run[1:]:
                path.lineTo(*s[:2])
        p.strokePath(path, QPen(color, 1.4))
        if self.mouse and spots:
            mx, my = self.mouse.x() - x0, self.mouse.y()
            if gx <= mx <= gx + gw and y <= my <= y + gh:
                px, py, t, v, _ = min(spots, key=lambda s: abs(s[0] - mx))
                when = "now" if t < 0.5 else f"{t:.0f} s ago" if t < 119.5 else \
                    f"{round(t) // 60} min {round(t) % 60} s ago"
                self.tip = (x0 + px, y, gh, py,
                            f"{v:.2f} A  {when}" if unit == "A" else f"{v:.0f} W  {when}")
                return t
        return None

    def draw_tip(self, p, x, y, gh, py, s):
        """Marks the hovered point; the label sits above its graph."""
        p.fillRect(QRectF(x - .5, y, 1, gh), alpha(FG, .8))
        p.setPen(Qt.NoPen)
        p.setBrush(FG)
        p.drawEllipse(QPointF(x, py), 3, 3)
        m = QFontMetricsF(font(9, True))
        w, h = m.horizontalAdvance(s), m.height()
        bx = max(4, min(x - w / 2 - 6, self.width() - w - 16))
        p.fillRect(QRectF(bx, y - h - 6, w + 12, h + 4), FG)
        draw_text(p, bx + 6, y - h - 4, s, 9, BG, True)


class PhoneOffer(QDialog):
    """Asked once, on the first launch: connect a phone? Then shows how."""
    APP_URL = "https://github.com/deckeu/astral-pins/releases/latest"

    @staticmethod
    def wanted(settings):
        return not settings.get("phone_asked") and not settings.get("phone")

    def __init__(self, phone):
        super().__init__()
        self.phone = phone
        self.setWindowTitle("astral-pins")
        self.head, self.body = QLabel(), QLabel(wordWrap=True, openExternalLinks=True)
        self.head.setFont(font(13, True))
        self.body.setFixedWidth(420)
        self.body.setTextFormat(Qt.RichText)
        buttons = QDialogButtonBox()
        self.no = buttons.addButton("Not now", QDialogButtonBox.RejectRole)
        self.yes = buttons.addButton("Turn on phone app", QDialogButtonBox.ActionRole)
        self.no.clicked.connect(self.reject)
        self.yes.clicked.connect(self.turn_on)
        box = QVBoxLayout(self)
        box.setSpacing(14)
        for w in (self.head, self.body, buttons):
            box.addWidget(w)
        self.head.setText("See your readings on your phone?")
        self.body.setText(
            "The free Android app shows the current of every pin next to you while you play. "
            "It is read-only and works in your own network.<br><br>"
            "You can turn this on or off later: click the astral-pins icon in the "
            "notification area.")

    def done(self, result):
        """Every way of closing the window ends here."""
        self.phone.settings["phone_asked"] = True
        save_settings(self.phone.settings)
        super().done(result)

    def turn_on(self):
        if not self.phone.server:
            self.phone.toggle()
        self.no.hide()
        self.yes.setText("Done")
        self.yes.clicked.disconnect()
        self.yes.clicked.connect(self.accept)
        if not self.phone.server:
            self.head.setText("The phone app couldn't be turned on")
            self.body.setText("Try the button in the tray window. The reason is in the log.")
            return
        code, name = self.phone.server.code, html.escape(self.phone.server.meta["name"])
        self.head.setText("Connect your phone")
        self.body.setText(
            f'1.&nbsp; On the phone, install the app from<br><a href="{self.APP_URL}">'
            f"{self.APP_URL[8:]}</a><br>2.&nbsp; Open it and choose <b>{name}</b><br>"
            f"3.&nbsp; Enter the code <b>{code[:4]} {code[4:]}</b><br><br>"
            "If Windows asks about network access, choose <b>Allow</b>. Phone and PC must be in "
            "the same network. The tray window shows the code, too.")


class SettingsDialog(QDialog):
    def __init__(self, ms, spread_a):
        super().__init__(None, Qt.WindowStaysOnTopHint)
        self.setWindowTitle("astral-pins settings")
        self.field = QSpinBox(minimum=astral_phone.MIN_MS, maximum=astral_phone.MAX_MS,
                              singleStep=50, value=ms, suffix=" ms")
        self.note = QLabel(wordWrap=True)
        self.note.setFixedWidth(380)
        self.note.setMinimumHeight(70)
        self.note.setAlignment(Qt.AlignTop)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box = QVBoxLayout(self)
        box.addWidget(QLabel(f"Measure every ({astral_phone.MIN_MS}–{astral_phone.MAX_MS} ms):"))
        box.addWidget(self.field)
        box.addWidget(self.note)
        self.spread = QDoubleSpinBox(minimum=core.MIN_SPREAD_A, maximum=core.MAX_SPREAD_A,
                                     singleStep=.5, decimals=1, value=spread_a, suffix=" A")
        box.addWidget(QLabel(f"Warn if two pins differ by this much or more ({core.MIN_SPREAD_A:g}–"
                             f"{core.MAX_SPREAD_A:g} A, normally {core.SPREAD_A:g}):"))
        box.addWidget(self.spread)
        box.addSpacing(8)
        box.addWidget(buttons)
        self.field.valueChanged.connect(self.advise)
        self.advise(ms)

    def advise(self, ms):
        warning, note = astral_phone.interval_note(ms)
        self.note.setText(("⚠ " if warning else "") + note)


class AlertDialog(QDialog):
    """Stays on top without taking the keyboard, so typing in a game can't answer it.

    Only the Ignore button silences a critical alert. Esc and the close button hide it;
    the countdown goes on and the tray opens it again.
    """

    def __init__(self, info, monitor):
        super().__init__(None, Qt.WindowStaysOnTopHint | Qt.WindowTitleHint
                         | Qt.WindowCloseButtonHint | Qt.CustomizeWindowHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.monitor, self.info, self.over = monitor, None, False
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setMinimumWidth(500)
        self.countdown = QLabel()
        self.countdown.setStyleSheet("color:#d02020; font-weight:bold")
        self.off, self.ignore = QPushButton("Shut down now"), QPushButton("Ignore for 5 minutes")
        self.off.clicked.connect(self.shut_down)
        self.ignore.clicked.connect(self.answer_ignore)
        for b in (self.off, self.ignore):
            b.setAutoDefault(False)
            b.setFocusPolicy(Qt.NoFocus)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(self.off)
        buttons.addWidget(self.ignore)
        box = QVBoxLayout(self)
        box.addWidget(self.text)
        box.addWidget(self.countdown)
        box.addLayout(buttons)
        self.wait = QTimer(self, interval=1000, singleShot=True,
                           timeout=lambda: self.ignore.setEnabled(True))
        self.timer = QTimer(self, interval=250, timeout=self.tick)
        self.timer.start()
        self.tell(info)

    def tell(self, info):
        """Shows this version of the alert, also in place of an earlier one."""
        if self.info is not None:                   # nobody can have read the new text yet
            self.ignore.setEnabled(False)
            self.wait.start()
        self.info, critical, self.over = info, info["level"] == 2, False
        self.ignore.setText("Ignore for 5 minutes")
        self.setWindowTitle(("TEST - " if self.monitor.dry_run else "") + "GPU power connector "
                            + ("CRITICAL" if critical else "warning"))
        rows = []
        for key, d in info["readings"].items():
            pins = "   ".join(f"P{n} {a:.2f} A" for n, _, a in d["pins"])
            rows.append(f"{LABELS[key]}:  {pins}")
        self.text.setText("<b>Abnormal current on the 12V-2x6 GPU power connector</b><br><br>"
                          + "<br>".join("• " + w for w in info["why"]) + "<br><br>"
                          + "<br>".join(rows)
                          + "<br><br>The connector may overheat. Close the game or other load, shut "
                            "down, and check the connector and the cable.<br>Shutting down closes all programs; unsaved work is lost.")
        self.tick()

    def ended(self):
        """The problem is over: the dialog stays for a user who was away."""
        self.over = True
        self.ignore.setText("Close")
        self.tick()

    def tick(self):
        left, problem = self.monitor.seconds_left(), self.monitor.problem
        self.countdown.setVisible(bool(problem) or self.info["level"] == 2)
        self.countdown.setText(
            "The PC could not be shut down. Turn it off by hand now!" if problem else
            f"The PC shuts down in {math.ceil(left)} s unless you press Ignore."
            if left is not None else "The current has dropped back; the countdown has stopped."
            if self.over else "")

    def shut_down(self):
        self.monitor.shutdown("chosen by user")

    def answer_ignore(self):
        self.monitor.ignore(self.info["rev"])
        self.close_quietly()

    def reject(self):                               # Esc or the close button
        if self.info["level"] < 2 and not self.over:    # a warning never shuts down
            self.monitor.ignore(self.info["rev"])
        self.close_quietly()

    def close_quietly(self):
        self.timer.stop()
        super().reject()


# ------------------------------------------------------------------- tray ---
UPDATE_DIR = DATA_DIR / "update"
PARTS = ("_internal", "astral-pins.exe")        # what a release consists of


def install_dir():
    """The folder of this program if it can replace itself, else None."""
    folder = Path(sys.executable).parent
    if not (WINDOWS and getattr(sys, "frozen", False) and all((folder / p).exists() for p in PARTS)):
        return None
    probe = folder / "astral-pins.write-test"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        return None                             # for example below Program Files
    return folder


def remove(path):
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def rename(a, b, patience=20.0):
    """Windows keeps files of a program in use for a moment after it ended."""
    end = time.monotonic() + patience
    while True:
        try:
            return a.rename(b)
        except OSError:
            if time.monotonic() >= end:
                raise
            time.sleep(.3)


def copy_new(source, target):
    """Puts the new version next to the running one, without touching that."""
    for part in PARTS:
        remove(target / f"{part}.new")
        if (source / part).is_dir():
            shutil.copytree(source / part, target / f"{part}.new")
        else:
            shutil.copy2(source / part, target / f"{part}.new")


def swap_in(target, patience=20.0):
    """Old version -> *.old, *.new -> in use. Raises OSError with the old version in place."""
    try:
        for part in PARTS:
            remove(target / f"{part}.old")
            rename(target / part, target / f"{part}.old", patience)
        for part in PARTS:
            rename(target / f"{part}.new", target / part, patience)
    except OSError:
        swap_back(target, patience)
        raise


def swap_back(target, patience=20.0):
    for part in PARTS:
        if (target / f"{part}.old").exists():
            if (target / part).exists():
                rename(target / part, target / f"{part}.new", patience)
            rename(target / f"{part}.old", target / part, patience)


def clean_up(target):
    for part in PARTS:
        for end in (".old", ".new"):
            remove(target / (part + end))
    remove(UPDATE_DIR)


def start(*command):
    """Starts a copy of this program that is independent of the running one."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if WINDOWS:
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)   # it must load its own DLLs, not ours
    return subprocess.Popen([str(c) for c in command], cwd=DATA_DIR, env=env)


def wait_for(marker, process, seconds):
    """True once the started program has written the marker; False if it ended or takes too long."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if marker.exists():
            return True
        if process.poll() is not None:
            return False
        time.sleep(.2)
    return False


def apply_update(target, version):
    """Runs in the downloaded copy: replaces the program in target once that has ended.

    If the new version doesn't come up there, the old one is put back and started."""
    target = Path(target)
    exe = target / "astral-pins.exe"
    if core.__version__ != version or not all((target / p).exists() for p in PARTS):
        log.error("update: wrong version or folder")
        return 1
    copy_new(Path(sys.executable).parent, target)
    lock = QLockFile(str(DATA_DIR / "astral-pins.lock"))
    lock.setStaleLockTime(0)
    (UPDATE_DIR / "ready").touch()                  # the old version ends now
    if not lock.tryLock(60000):
        log.error("update: the old version is still running")
        return 1
    new = None
    try:
        swap_in(target)
        lock.unlock()
        new = start(exe, "--updated")
        if wait_for(UPDATE_DIR / "running", new, 90):
            log.info("update: version %s is running", version)
            return 0
        log.error("update: version %s doesn't run; putting the old one back", version)
        if new.poll() is None:
            new.kill()
            new.wait(10)
        swap_back(target)
    except Exception:
        log.exception("update failed")
    lock.unlock()
    start(exe, "--update-failed")
    return 1


class Updater(QObject):
    """Downloads a new version, starts it as the installer and ends this program."""
    progress = Signal(str)          # text for the button, "" when it's over
    failed = Signal(str)
    ready = Signal()                # the new version waits for this one to end

    def __init__(self):
        super().__init__()
        self.installer = None

    def start(self, version, target):
        threading.Thread(target=self.work, args=(version, target), daemon=True).start()

    def work(self, version, target):
        try:
            log.info("updating to %s", version)
            self.progress.emit("Updating…")
            remove(UPDATE_DIR)
            UPDATE_DIR.mkdir(parents=True)
            path = astral_phone.download_update(
                version, "windows-x64.zip", str(UPDATE_DIR),
                lambda percent: self.progress.emit(f"Updating {percent} %"))
            self.progress.emit("Installing…")
            with zipfile.ZipFile(path) as z:
                z.extractall(UPDATE_DIR / "new")
            os.remove(path)
            self.installer = start(UPDATE_DIR / "new" / "astral-pins" / "astral-pins.exe",
                                   "--apply-update", target, version)
            if not wait_for(UPDATE_DIR / "ready", self.installer, 180):
                self.cancel()
                raise OSError("the new version doesn't start")
            self.ready.emit()
        except Exception as e:                      # whatever it is, the old version goes on
            log.exception("update failed")
            self.progress.emit("")
            self.failed.emit(str(e))

    def cancel(self):
        if self.installer and self.installer.poll() is None:
            self.installer.kill()


RUN_KEY, RUN_NAME = r"Software\Microsoft\Windows\CurrentVersion\Run", "astral-pins"


def autostart_enabled():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0] == subprocess.list2cmdline(self_command())
    except OSError:
        return False


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ,
                              subprocess.list2cmdline(self_command()))
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


class Tray(QObject):
    newest = Signal(object)         # number of a newer version, or None

    def __init__(self, app, monitor):
        super().__init__()
        self.app, self.monitor, self.dialog, self.icon_key = app, monitor, None, None
        self.astral, self.wv = Source("astral"), Source("wireview")
        self.tray = QSystemTrayIcon(render_icon(self.astral, 0), self)
        settings = load_settings()
        self.phone = Phone(settings, self.notify)
        self.readout = Readout([self.astral, self.wv], settings, monitor.requests.put, self.phone,
                               monitor.set_interval)
        monitor.set_interval(self.phone.interval_ms())
        self.readout.on_spread = monitor.set_spread
        monitor.set_spread(core.valid_spread(settings.get("max_spread_a")))
        self.redrawn = self.drawn = 0.0
        self.tray.activated.connect(self.on_activated)

        self.menu = QMenu()
        self.menu.addAction("Show readings", self.toggle)
        self.menu.addSeparator()
        self.menu.addAction("Settings…", self.readout.edit_settings)
        self.menu.addAction("Test alert (dry run)",
                            lambda: subprocess.Popen(self_command("--test-alert")))
        self.menu.addAction("Diagnostics…", lambda: show_diagnostics(monitor))
        if WINDOWS:
            self.menu.addAction("Open log", lambda: os.startfile(LOG_FILE))
            auto = QAction("Start with Windows", self.menu, checkable=True)
            auto.setChecked(autostart_enabled())
            auto.toggled.connect(self.on_autostart)
            self.menu.addAction(auto)
        look = QAction("Look for updates once a day", self.menu, checkable=True)
        look.setChecked(settings.get("check_updates", True))
        look.toggled.connect(self.on_check_updates)
        self.menu.addAction(look)
        self.menu.addSeparator()
        self.menu.addAction("Quit (stops the protection)", app.quit)
        self.tray.setContextMenu(self.menu)

        monitor.updated.connect(self.on_update)
        monitor.alert.connect(self.on_alert)
        monitor.ended.connect(self.on_ended)
        monitor.notice.connect(self.notify)
        self.timer = QTimer(self, interval=2000, timeout=self.redraw)   # shows stale data as such
        self.timer.start()
        self.alert_info = None
        self.reopen = QTimer(self, interval=REOPEN_MS, timeout=self.reopen_alert)
        self.reopen.start()
        self.tray.show()
        self.offer = None
        self.newest.connect(self.on_newest)
        self.update_told = False                    # the last notification was about an update
        self.tray.messageClicked.connect(lambda: self.update_told and self.ask_update())
        self.readout.on_update = self.ask_update
        self.updater = Updater()
        self.updater.progress.connect(self.on_progress)
        self.updater.failed.connect(lambda e: self.notify(
            f"The update didn't work. Nothing was changed: {e}"))
        self.updater.ready.connect(self.on_update_ready)
        threading.Thread(target=astral_phone.watch_updates, daemon=True, args=(
            astral_phone.__version__, lambda: settings.get("check_updates", True),
            self.newest.emit, log.info)).start()

    def on_check_updates(self, on):
        self.phone.settings["check_updates"] = on
        save_settings(self.phone.settings)
        if not on:
            self.readout.update_to = None

    def on_newest(self, version):
        """Shown in the popup; announced once per version."""
        settings = self.phone.settings
        self.readout.update_to = version if settings.get("check_updates", True) else None
        if self.readout.update_to and settings.get("update_seen") != version:
            settings["update_seen"] = version
            save_settings(settings)
            self.tray.showMessage(f"astral-pins {version} is available",
                                  f"You have {astral_phone.__version__}. Click here to update.",
                                  QSystemTrayIcon.Information, 15000)
            self.update_told = True

    def on_progress(self, text):
        self.readout.updating = text
        self.readout.refresh()

    def alarmed(self):
        return self.dialog is not None or self.monitor.seconds_left() is not None or max(self.astral.level(), self.wv.level()) > 0

    def ask_update(self):
        version, target = self.readout.update_to, install_dir()
        if not version or self.readout.updating:
            return
        if target is None:
            return self.readout.open_releases()
        self.readout.hide()
        if self.alarmed():
            return self.notify("Not updating now: there is an alert about the connector. "
                               "Look at that first.")
        box = QMessageBox(QMessageBox.Question, "astral-pins", f"Update astral-pins to {version}?")
        box.setInformativeText(f"You have {astral_phone.__version__}. The new version is downloaded "
                               "from github.com and installed, and astral-pins restarts. The connector "
                               "isn't watched for a few seconds meanwhile.")
        now = box.addButton("Update now", QMessageBox.AcceptRole)
        news = box.addButton("What's new", QMessageBox.HelpRole)
        box.addButton("Later", QMessageBox.RejectRole)
        box.setDefaultButton(now)
        box.exec()
        if box.clickedButton() is news:
            self.readout.open_releases()
        elif box.clickedButton() is now and not self.readout.updating:
            self.on_progress("Updating…")
            self.updater.start(version, target)

    def on_update_ready(self):
        if self.alarmed():                          # a countdown must not be interrupted
            self.updater.cancel()
            self.on_progress("")
            return self.notify("Update stopped: there is an alert about the connector.")
        log.info("ending for the update")
        self.app.quit()

    def after_update(self, ok):
        """In the first seconds after an update: tells the installer that this version works."""
        if not ok:
            self.notify("The update could not be installed. Your previous version is back and running.")
        elif self.monitor.thread.is_alive():
            (UPDATE_DIR / "running").touch()
            self.tray.showMessage(f"astral-pins {astral_phone.__version__} is installed",
                                  "It is running and watching the connector.",
                                  QSystemTrayIcon.Information, 10000)
        folder = install_dir()
        if folder:                                  # once the installer has ended
            QTimer.singleShot(15000, lambda: threading.Thread(
                target=clean_up, args=(folder,), daemon=True).start())

    def offer_phone(self):
        if PhoneOffer.wanted(self.phone.settings):
            self.offer = PhoneOffer(self.phone)
            self.offer.show()                       # not modal: an alert can still be answered
            self.offer.raise_()
            self.offer.activateWindow()

    def notify(self, msg):
        self.update_told = False
        self.tray.showMessage("astral-pins", msg, QSystemTrayIcon.Warning, 15000)

    def on_autostart(self, on):
        try:
            set_autostart(on)
        except OSError as e:
            self.notify(f"Couldn't change the startup setting: {e}")

    def on_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.toggle()

    def toggle(self):
        # The click that closes the popup must not open it again.
        if not self.readout.isVisible() and time.monotonic() - self.readout.hidden_at > .3:
            rect = self.tray.geometry()
            if rect.isEmpty():
                rect = QRect(QCursor.pos(), QSize(1, 1))
            self.readout.popup(rect)
        else:
            self.readout.hide()

    def on_update(self, states):
        self.phone.states = states
        for src in (self.astral, self.wv):
            src.update(states.get(src.key, {}))
        if time.monotonic() - self.redrawn > .4:    # the icon needn't follow fast measuring
            self.redraw()
        elif time.monotonic() - self.drawn >= .1:
            self.drawn = time.monotonic()
            self.readout.refresh()

    def redraw(self):
        self.redrawn = time.monotonic()
        level = max(self.astral.level(), self.wv.level())
        src = self.astral if self.astral.live() or not self.wv.live() else self.wv
        key = (level, [round(a, 1) for *_, a in src.st["pins"]] if src.live() else None)
        if key != self.icon_key:
            self.icon_key = key
            self.tray.setIcon(render_icon(src, level))
        lines = ["12V-2x6: " + ("OK", "WARNING", "CRITICAL")[level]]
        for s, name in ((self.astral, "Astral"), (self.wv, "WireView")):
            if s.live():
                top = max(a for *_, a in s.st["pins"])
                lines.append(f"{name}: {s.total_w():.0f} W, max pin {top:.2f} A")
        self.tray.setToolTip("\n".join(lines if len(lines) > 1 else ["12V-2x6: no sensor data"]))
        self.readout.refresh()

    def on_alert(self, info):
        self.alert_info = info
        if self.dialog is not None:
            self.dialog.tell(info)
        else:
            self.open_alert()
        QApplication.beep()

    def on_ended(self):
        self.alert_info = None
        if self.dialog is not None:
            self.dialog.ended()

    def open_alert(self):
        self.dialog = AlertDialog(self.alert_info, self.monitor)
        self.dialog.finished.connect(self.on_dialog_done)
        self.dialog.show()

    def on_dialog_done(self):
        if self.sender() is self.dialog:
            self.dialog = None
            self.reopen.start()

    def reopen_alert(self):
        """Every few seconds: is there a countdown that nobody can see?"""
        if self.dialog is None and self.alert_info and self.monitor.seconds_left() is not None:
            self.open_alert()


# ------------------------------------------------------------ diagnostics ---
def diagnostics(monitor):
    """Plain-text report of what was found; contains no serial numbers."""
    import platform
    out = [f"astral-pins {core.__version__} on {platform.platform()}", ""]
    for link in monitor.links.values():
        out.append(f"{link.name}: " + (f"connected, {link.dev.model}" if link.dev
                                       else f"not available: {link.err}"))
    try:
        tail = LOG_FILE.read_text("utf-8", errors="replace").splitlines()[-25:]
    except OSError:
        tail = ["(no log)"]
    return "\n".join(out + ["", "Last log lines:"] + tail)


def show_diagnostics(monitor):
    box = QMessageBox(QMessageBox.Information, "astral-pins diagnostics", diagnostics(monitor))
    box.setTextInteractionFlags(Qt.TextSelectableByMouse)
    copy = box.addButton("Copy", QMessageBox.ActionRole)
    box.addButton(QMessageBox.Close)
    box.exec()
    if box.clickedButton() is copy:
        QGuiApplication.clipboard().setText(box.text())


def main(argv=None):
    ap = argparse.ArgumentParser(prog="astral-pins", description=__doc__)
    ap.add_argument("--test-alert", action="store_true",
                    help="show the alert with fake data; the shutdown is only a dry run")
    ap.add_argument("--smoke-test", action="store_true",
                    help="start, run for 5 seconds without alerts, and exit (used by CI)")
    ap.add_argument("--apply-update", nargs=2, metavar=("FOLDER", "VERSION"), help=argparse.SUPPRESS)
    ap.add_argument("--updated", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--update-failed", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=500_000, backupCount=1,
                                                   encoding="utf-8", delay=True)
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.apply_update:
        return apply_update(*args.apply_update)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("astral-pins")
    app.setQuitOnLastWindowClosed(False)

    if args.test_alert:
        monitor = Monitor({"astral": hw.Link("Test", FakeAstral, 1)}, dry_run=True)
        dialogs = []

        def show(info):
            if dialogs:
                return dialogs[-1].tell(info)
            dialogs.append(AlertDialog(info, monitor))
            dialogs[-1].finished.connect(app.quit)
            dialogs[-1].show()

        def done():
            for d in dialogs:
                d.hide()
            if monitor.shutting_down:
                QMessageBox.information(None, "astral-pins test",
                                        "Test finished: the PC would have shut down now.")
            app.quit()
        monitor.alert.connect(show)
        monitor.finished.connect(done)
    else:
        lock = QLockFile(str(DATA_DIR / "astral-pins.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(100):
            QMessageBox.information(None, "astral-pins", "astral-pins is already running; "
                                    "look for its icon in the notification area.")
            return 0
        monitor = Monitor({"astral": hw.Link("ROG Astral sensor", hw.Astral, 10, every_s=.2),
                           "wireview": hw.Link("WireView Pro II", hw.WireView, 10)})
        tray = Tray(app, monitor)                   # noqa: F841 - keeps it alive
        if args.smoke_test:
            QTimer.singleShot(5000, app.quit)
        else:
            QTimer.singleShot(0, tray.offer_phone)
            if args.updated or args.update_failed:
                QTimer.singleShot(3000, lambda: tray.after_update(args.updated))
    monitor.start()
    code = app.exec()
    if not args.test_alert:
        tray.phone.stop()
    monitor.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
