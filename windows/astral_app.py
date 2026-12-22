"""astral-pins for Windows: tray icon, readout popup and over-current watchdog."""
import argparse
import json
import logging
import logging.handlers
import math
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QAction, QColor, QCursor, QFont, QFontMetricsF, QGuiApplication, QIcon,
                           QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QPushButton, QSystemTrayIcon, QVBoxLayout, QWidget)

import astral_core as core
import astral_hw as hw

log = logging.getLogger("astral-pins")
WINDOWS = sys.platform == "win32"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "astral-pins"
CONFIG, LOG_FILE = DATA_DIR / "settings.json", DATA_DIR / "astral-pins.log"
HISTORY_S, STALE_S = 120, 5
SCALE_A = 10.0                      # full scale of the pin bars

GREEN, AMBER, RED, GREY = map(QColor, ("#4dcc66", "#ffb326", "#f24040", "#737373"))
BG, PANEL, FG, DIM = map(QColor, ("#14171a", "#24262b", "#edf0f2", "#8c949e"))


def alpha(color, a):
    c = QColor(color)
    c.setAlphaF(a)
    return c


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
    alert = Signal(dict)            # open or replace the alert dialog
    notice = Signal(str)
    finished = Signal()             # test mode only: the dry run is over

    def __init__(self, links, dry_run=False, interval=1.0):
        super().__init__()
        self.links, self.dry_run, self.interval = links, dry_run, interval
        self.alarm, self.lock = core.Alarm(), threading.Lock()
        self.requests = queue.Queue()
        self.stop = threading.Event()
        self.shutting_down = False
        self.lost_since, self.lost_told = {}, set()
        self.thread = threading.Thread(target=self._run, name="monitor", daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop.set()
        self.thread.join(4)

    # --- called from the UI thread
    def ignore(self):
        with self.lock:
            log.info("alert ignored by user")
            self.alarm.answer_ignore(time.monotonic())
        if self.dry_run:
            self.finished.emit()

    def seconds_left(self):
        with self.lock:
            return self.alarm.seconds_left(time.monotonic())

    def shutdown(self, reason):
        if self.shutting_down:
            return
        log.warning("SHUTDOWN%s: %s", " (dry run)" if self.dry_run else "", reason)
        if self.dry_run or not WINDOWS:
            self.shutting_down = True
            self.finished.emit()
            return
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "shutdown.exe")
        r = subprocess.run([exe, "/s", "/f", "/t", "0"], capture_output=True, text=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode in (0, 1115):               # 1115: already shutting down
            self.shutting_down = True
        else:
            log.error("shutdown.exe failed (%s): %s", r.returncode, r.stderr.strip())
            self.notice.emit("Windows refused the shutdown. Turn the PC off now.")

    # --- monitor thread
    def _run(self):
        log.info("watchdog started%s", " (test, dry run)" if self.dry_run else "")
        while not self.stop.is_set():
            t0 = time.monotonic()
            try:
                self.tick()
            except Exception:                       # must never end the watchdog
                log.exception("monitor error")
            self.stop.wait(max(0.1, self.interval - (time.monotonic() - t0)))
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

        readings, levels, why, missed = {}, {}, [], False
        for key, link in self.links.items():
            d = link.poll()
            self._track_loss(key, link, d)
            if d is None:
                missed |= link.dev is not None      # connected, but this sample failed
                continue
            readings[key] = d
            levels[key], reasons = core.assess(d["pins"], d.get("faults", ()))
            label = "WireView" if key == "wireview" else "GPU sensor"
            why += [f"{label}: {r}" for r in reasons]

        level = max(levels.values(), default=None)
        if missed and not level:
            level = None                            # one failed read isn't an all-clear
        with self.lock:
            action = self.alarm.step(level, time.monotonic())
            sustained = self.alarm.level
        now = time.monotonic()
        self.updated.emit({
            key: {**readings[key], "t": now, "level": min(levels[key], sustained)}
            if key in readings else {"error": link.err}
            for key, link in self.links.items()})
        if action == "show":
            log.warning("alert level %d: %s", self.alarm.shown, "; ".join(why))
            self.alert.emit({"level": self.alarm.shown, "why": why, "readings": readings})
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
        self.peaks = [0.0] * 6
        self.watts, self.amps = deque(maxlen=HISTORY_S), deque(maxlen=HISTORY_S)

    def update(self, st):
        self.st = st
        if "pins" in st:
            self.seen = True
            amps = [a for *_, a in st["pins"]]
            self.peaks = [max(p, a) for p, a in zip(self.peaks, amps)]
            self.watts.append(self.total_w())
            self.amps.append(amps)

    def live(self):
        return "pins" in self.st and time.monotonic() - self.st["t"] <= STALE_S

    def level(self):
        return self.st["level"] if self.live() else 0

    def total_w(self):
        return self.st.get("total_w", sum(v * a for _, v, a in self.st["pins"]))

    def total_a(self):
        return self.st.get("total_a", sum(a for *_, a in self.st["pins"]))

    def reset_peaks(self):
        self.peaks = [a for *_, a in self.st["pins"]] if self.live() else [0.0] * 6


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


class Readout(QWidget):
    """The popup: one card per device. Qt.Popup makes it close on an outside click."""
    CW, BASE_H, EXTRA_H = 400, 380, 236

    def __init__(self, sources, settings, on_screen):
        super().__init__(None, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.sources, self.settings, self.on_screen = sources, settings, on_screen
        self.links, self.hidden_at, self.anchor = [], 0.0, None

    def cards(self):
        """The Astral card always; the WireView's once it has been seen."""
        return [s for s in self.sources if s.key == "astral" or s.seen]

    def expanded(self):
        return bool(self.settings.get("pin_graphs"))

    def hideEvent(self, ev):
        self.hidden_at = time.monotonic()

    def popup(self, anchor):
        """Show next to anchor (the icon's global QRect), inside the work area."""
        self.anchor = anchor
        w = self.CW * len(self.cards())
        h = self.BASE_H + (self.EXTRA_H if self.expanded() else 0)
        c = anchor.center()
        screen = QGuiApplication.screenAt(c) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        x = max(area.left() + 8, min(c.x() - w // 2, area.right() - w - 8))
        y = anchor.top() - h - 10 if c.y() > area.center().y() else anchor.bottom() + 10
        y = max(area.top() + 8, min(y, area.bottom() - h - 8))
        self.setFixedSize(w, h)
        self.move(x, y)
        self.show()
        self.update()

    def refresh(self):
        if self.isVisible():
            if self.width() != self.CW * len(self.cards()):
                self.popup(self.anchor)             # a card appeared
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

    def toggle_graphs(self):
        self.settings["pin_graphs"] = not self.expanded()
        save_settings(self.settings)
        self.popup(self.anchor)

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
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 12, 12)
        self.links = []
        for i, src in enumerate(self.cards()):
            if i:
                p.fillRect(QRectF(i * self.CW, 12, 1, self.height() - 24), alpha(Qt.white, .10))
            p.save()
            p.translate(i * self.CW, 0)
            self.draw_card(p, src, i * self.CW)
            p.restore()
        p.end()

    def link(self, p, x0, x, s, action, color=DIM, align="l"):
        y = self.BASE_H - 24
        left, w, h = draw_text(p, x, y, s, 9, color, align=align)
        self.links.append((QRectF(x0 + left - 6, y - 4, w + 12, h + 8), action))

    def draw_card(self, p, src, x0):
        w, hb, st = self.CW, self.BASE_H, src.st
        if x0 == 0:
            self.link(p, x0, 16, ("▾" if self.expanded() else "▸") + " pin graphs",
                      self.toggle_graphs, FG if self.expanded() else DIM)
        if not src.live():
            name = "WireView" if src.key == "wireview" else "GPU sensor"
            draw_text(p, w / 2, hb / 2 - 40, f"{name} not available", 15, DIM, True, align="c")
            p.setFont(font(9))
            p.drawText(QRectF(24, hb / 2 - 8, w - 48, 80),
                       int(Qt.AlignHCenter | Qt.AlignTop | Qt.TextWordWrap),
                       st.get("error") or "waiting for data")
            return
        pins, lvl, faults = st["pins"], src.level(), st.get("faults", [])
        amps, volts = [a for *_, a in pins], [v for _, v, _ in pins]

        # header
        where = f"fw {st['fw']}  ·  inline" if "fw" in st else "GPU-side sensor"
        draw_text(p, 16, 10, f"{st['model']}  ·  {where}", 9, DIM)
        left, tw, _ = draw_text(p, 16, 24, f"{src.total_w():.0f}", 30, FG, True, True)
        draw_text(p, left + tw + 10, 44, "W", 14, DIM, True)
        draw_text(p, w - 16, 28, f"{src.total_a():.2f} A", 14, FG, True, True, "r")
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
                  AMBER if spread >= core.SPREAD_A else DIM, mono=True)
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
        area = QRectF(16, 308, w - 32, hb - 338)
        p.fillRect(area, PANEL)
        hi = max(max(src.watts), 50)
        self.plot(p, area, src.watts, hi, GREEN, fill=False)
        draw_text(p, 20, area.top() + 2, f"{hi:.0f} W", 7, DIM)
        draw_text(p, w - 20, area.bottom() - 14, f"{HISTORY_S}s", 7, DIM, align="r")

        self.link(p, x0, w - 16, "↺ reset peaks", src.reset_peaks, align="r")
        if src.key == "wireview":
            cur = self.settings.get("wv_screen")
            self.link(p, x0, 150, f"▣ screen: {cur.capitalize()} ›" if cur else "▣ change screen ›",
                      self.next_screen, FG if cur else DIM)
        if self.expanded():
            self.draw_pin_graphs(p, src)

    @staticmethod
    def plot(p, area, values, hi, color, fill=True):
        if len(values) < 2:
            return
        step = area.width() / (HISTORY_S - 1)
        x = area.right() - step * (len(values) - 1)
        path = QPainterPath()
        for k, v in enumerate(values):
            pt = QPointF(x + k * step, area.bottom() - 2 - (area.height() - 5) * min(1, v / hi))
            path.lineTo(pt) if k else path.moveTo(pt)
        if fill:
            shape = QPainterPath(path)
            shape.lineTo(area.right(), area.bottom())
            shape.lineTo(x, area.bottom())
            p.fillPath(shape, alpha(color, .18))
        p.strokePath(path, QPen(color, 1.4))

    def draw_pin_graphs(self, p, src):
        """2x3 grid of per-pin current history on one shared scale."""
        w, y0 = self.CW, self.BASE_H
        p.fillRect(QRectF(16, y0, w - 32, 1), alpha(Qt.white, .10))
        hi = math.ceil(max(2.0, max(max(s) for s in src.amps)) * 1.2)
        cw, ch = (w - 44) / 2, (self.EXTRA_H - 16) / 3
        for i, (pin, _, a) in enumerate(src.st["pins"]):
            cx, cy = 16 + (i % 2) * (cw + 12), y0 + 10 + (i // 2) * ch
            values = [s[i] for s in src.amps]
            draw_text(p, cx, cy, f"P{pin}", 9, DIM, True)
            draw_text(p, cx + 30, cy - 1, f"{a:.2f} A", 10, pin_color(a), True, True)
            draw_text(p, cx + cw, cy + 1, f"pk {src.peaks[i]:.2f}", 8, DIM, mono=True, align="r")
            area = QRectF(cx, cy + 18, cw, ch - 26)
            p.fillRect(area, PANEL)
            for mark, mc in ((core.WARN_A, AMBER), (core.LIMIT_A, RED)):
                if mark <= hi:
                    y = area.bottom() - 2 - (area.height() - 5) * mark / hi
                    p.fillRect(QRectF(cx, y, cw, 1), alpha(mc, .6))
            self.plot(p, area, values, hi, pin_color(max(values)))
        draw_text(p, w - 16, y0 + self.EXTRA_H - 14, f"0–{hi} A · {HISTORY_S}s", 7, DIM, align="r")


class AlertDialog(QDialog):
    """Stays on top without taking the keyboard, so typing in a game can't answer it."""

    def __init__(self, info, monitor):
        super().__init__(None, Qt.WindowStaysOnTopHint | Qt.WindowTitleHint
                         | Qt.WindowCloseButtonHint | Qt.CustomizeWindowHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.monitor, critical = monitor, info["level"] == 2
        self.setWindowTitle(("TEST - " if monitor.dry_run else "") + "GPU power connector "
                            + ("CRITICAL" if critical else "warning"))
        rows = []
        for key, d in info["readings"].items():
            pins = "   ".join(f"P{n} {a:.2f} A" for n, _, a in d["pins"])
            rows.append(f"{'WireView' if key == 'wireview' else 'GPU sensor'}:  {pins}")
        text = QLabel("<b>Abnormal current on the 12V-2x6 GPU power connector</b><br><br>"
                      + "<br>".join("• " + w for w in info["why"]) + "<br><br>"
                      + "<br>".join(rows)
                      + "<br><br>A loose or damaged cable can cause this and may overheat the "
                        "connector.<br>Shutting down closes all programs; unsaved work is lost.")
        text.setWordWrap(True)
        text.setMinimumWidth(500)
        self.countdown = QLabel()
        self.countdown.setStyleSheet("color:#d02020; font-weight:bold")
        self.countdown.setVisible(critical)
        off, ignore = QPushButton("Shut down now"), QPushButton("Ignore for 5 minutes")
        off.clicked.connect(self.shut_down)
        ignore.clicked.connect(self.reject)
        for b in (off, ignore):
            b.setAutoDefault(False)
            b.setFocusPolicy(Qt.NoFocus)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(off)
        buttons.addWidget(ignore)
        box = QVBoxLayout(self)
        box.addWidget(text)
        box.addWidget(self.countdown)
        box.addLayout(buttons)
        self.timer = QTimer(self, interval=250, timeout=self.tick)
        self.timer.start()
        self.tick()

    def tick(self):
        left = self.monitor.seconds_left()
        self.countdown.setText(
            f"The PC shuts down in {math.ceil(left)} s unless you answer."
            if left is not None else "The current has dropped back; the countdown is paused.")

    def shut_down(self):
        self.setEnabled(False)
        self.monitor.shutdown("chosen by user")
        self.setEnabled(True)

    def reject(self):                               # Ignore, Esc or the close button
        self.monitor.ignore()
        self.close_quietly()

    def close_quietly(self):
        self.timer.stop()
        super().reject()


# ------------------------------------------------------------------- tray ---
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
    def __init__(self, app, monitor):
        super().__init__()
        self.app, self.monitor, self.dialog, self.icon_key = app, monitor, None, None
        self.astral, self.wv = Source("astral"), Source("wireview")
        self.readout = Readout([self.astral, self.wv], load_settings(), monitor.requests.put)
        self.tray = QSystemTrayIcon(render_icon(self.astral, 0), self)
        self.tray.activated.connect(self.on_activated)

        self.menu = QMenu()
        self.menu.addAction("Show readings", self.toggle)
        self.menu.addSeparator()
        self.menu.addAction("Test alert (dry run)",
                            lambda: subprocess.Popen(self_command("--test-alert")))
        self.menu.addAction("Diagnostics…", lambda: show_diagnostics(monitor))
        if WINDOWS:
            self.menu.addAction("Open log", lambda: os.startfile(LOG_FILE))
            auto = QAction("Start with Windows", self.menu, checkable=True)
            auto.setChecked(autostart_enabled())
            auto.toggled.connect(self.on_autostart)
            self.menu.addAction(auto)
        self.menu.addSeparator()
        self.menu.addAction("Quit (stops the protection)", app.quit)
        self.tray.setContextMenu(self.menu)

        monitor.updated.connect(self.on_update)
        monitor.alert.connect(self.on_alert)
        monitor.notice.connect(self.notify)
        self.timer = QTimer(self, interval=2000, timeout=self.redraw)   # shows stale data as such
        self.timer.start()
        self.tray.show()

    def notify(self, msg):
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
        for src in (self.astral, self.wv):
            src.update(states.get(src.key, {}))
        self.redraw()

    def redraw(self):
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
        if self.dialog is not None:
            self.dialog.close_quietly()
        self.dialog = AlertDialog(info, self.monitor)
        self.dialog.finished.connect(self.on_dialog_done)
        self.dialog.show()
        QApplication.beep()

    def on_dialog_done(self):
        if self.sender() is self.dialog:
            self.dialog = None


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
    args = ap.parse_args(argv)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=500_000, backupCount=1,
                                                   encoding="utf-8", delay=True)
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    app = QApplication(sys.argv[:1])
    app.setApplicationName("astral-pins")
    app.setQuitOnLastWindowClosed(False)

    if args.test_alert:
        monitor = Monitor({"astral": hw.Link("Test", FakeAstral, 1)}, dry_run=True)
        dialogs = []

        def show(info):
            dialogs.append(AlertDialog(info, monitor))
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
        monitor = Monitor({"astral": hw.Link("ROG Astral sensor", hw.Astral, 10),
                           "wireview": hw.Link("WireView Pro II", hw.WireView, 10)})
        tray = Tray(app, monitor)                   # noqa: F841 - keeps it alive
        if args.smoke_test:
            QTimer.singleShot(5000, app.quit)
    monitor.start()
    code = app.exec()
    monitor.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
