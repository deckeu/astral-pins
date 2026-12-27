"""Hardware-independent logic: frame decoding, limits, alert state machine.

No Windows or UI imports here, so everything in this file can be tested anywhere.
The limits and the WireView frame layout match the Linux version (../astral-pins).
"""
import struct
from collections import deque

__version__ = "1.4.1"

# ----------------------------------------------------------------- limits ---
# 600 W is 50 A, so 8.3 A per pin is normal at full load. The contacts are rated 9.2-9.5 A,
# depending on maker and revision: the lower figure is the limit.
WARN_A, LIMIT_A = 8.8, 9.2
SUSTAIN, SUSTAIN_S = 3, 1.8    # abnormal for this many samples and seconds before alerting
SPREAD_A = 3.0         # warn if the highest and the lowest pin are this far apart (adjustable) ...
MIN_SPREAD_A, MAX_SPREAD_A = 1.0, 8.0   # ... within these limits
VSAG_V = 11.4                  # pin voltage below this under load = bad contact
VSAG_MIN_TOTAL_A = 10.0
REALERT_S = 300                # after "Ignore", stay quiet this long
AUTO_SHUTDOWN_S = 30           # unanswered critical alert -> power off
CALM_RESET_S = 10              # this long without a critical reading ends the countdown
LOST_SHUTS_DOWN = True # a sensor that is lost during a critical alert counts as critical
RETRY_S = 10           # if the PC is still on after a shutdown, try again
SWING_WINDOW_S, SWING_S = 10, 4.5       # over the limit for this much of the window: warning
MAX_SPAN_S = 2.5       # one reading never stands for more time than this
FORGET_S = 5           # no reading for this long: earlier ones say nothing about now
PROTECT_S = 0.25       # the limits are checked at least this often, whatever the interval


# ------------------------------------------------------- ROG Astral sensor ---
ASTRAL_BLOCK = 24


def decode_astral(raw):
    """24 bytes -> [(pin, volts, amps)], pins 1-6.

    Six blocks of (u16 BE mV, u16 BE mA), stored in reverse: the last is pin 1.
    """
    if len(raw) != ASTRAL_BLOCK:
        raise ValueError(f"expected {ASTRAL_BLOCK} bytes, got {len(raw)}")
    words = struct.unpack(">12H", raw)
    pins = [(6 - i, words[2 * i] / 1000, words[2 * i + 1] / 1000) for i in range(6)]
    return sorted(pins)


def plausible(pins):
    """Reject garbage (all 0xFF is 65 V) by its voltage only: a high current may be real."""
    return any(10.5 <= v <= 13.5 for _, v, _ in pins) and all(v <= 16 for _, v, _ in pins)


# -------------------------------------------------------- WireView Pro II ---
WV_CMD_VENDOR, WV_CMD_SENSORS, WV_CMD_SCREEN = 0x01, 0x04, 0x0C
WV_SCREENS = {"main": 0xE0, "simple": 0xE1, "current": 0xE2, "temp": 0xE3, "status": 0xE4}
WV_FMT = "<4hHBB" + "hHII" * 6 + "IIHBBHH"
WV_FRAME = struct.calcsize(WV_FMT)      # 100
WV_FAULTS = ["chip over-temp", "sensor over-temp", "total over-current",
             "wire over-current", "over-power", "current imbalance"]
WV_PSU_CAP = {0: 600, 1: 450, 2: 300, 3: 150}
WV_TEMP_LABELS = ["In", "Out", "Ext1", "Ext2"]


def decode_wireview_vendor(raw):
    """3 bytes -> (model, firmware); raises OSError if it is some other device."""
    if len(raw) != 3 or raw[0] != 0xEF or raw[1] not in (0x05, 0x06):
        raise OSError(f"not a WireView Pro II (reply {raw.hex() or 'empty'})")
    return "WireView Pro II" + (" Noctua" if raw[1] == 0x06 else ""), raw[2]


def decode_wireview(raw):
    if len(raw) != WV_FRAME:
        raise OSError(f"WireView: short reply, {len(raw)}/{WV_FRAME} bytes")
    f = struct.unpack(WV_FMT, raw)
    temps, vdd, fan, pad1 = f[0:4], f[4], f[5], f[6]
    rows = [f[7 + 4 * i: 11 + 4 * i] for i in range(6)]      # mV, pad, mA, mW
    tot_p, tot_i, _avg_v, cap, pad2, fault, _log = f[31:38]
    # The protocol has no framing or checksum, so a shifted frame must be caught here.
    if (fan > 100 or pad1 or pad2 or vdd > 6000
            or any(not -1000 <= mv <= 20000 or ma > 60000 for mv, _, ma, _ in rows)):
        raise OSError("WireView: frame failed sanity check")
    return {
        "pins": [(i + 1, mv / 1000, ma / 1000) for i, (mv, _, ma, _) in enumerate(rows)],
        "total_w": tot_p / 1000, "total_a": tot_i / 1000,
        "temps": [(lbl, t / 10 if -400 <= t <= 2000 else None)
                  for lbl, t in zip(WV_TEMP_LABELS, temps)],
        "psu_cap_w": WV_PSU_CAP.get(cap),
        "faults": [n for b, n in enumerate(WV_FAULTS) if fault >> b & 1],
    }


# -------------------------------------------------------------- assessment ---
def valid_spread(a):
    """The user's maximum difference between two pins; anything unusable means the default."""
    if type(a) not in (int, float) or a != a:
        return SPREAD_A
    return max(MIN_SPREAD_A, min(MAX_SPREAD_A, a))


def uneven(pins, spread_a=SPREAD_A):
    """Names the pin that stands out if two pins differ by spread_a or more, else None."""
    amps = [a for *_, a in pins]
    diff, total = max(amps) - min(amps), sum(amps)
    if round(diff, 3) < spread_a:
        return None
    rest = lambda a: (total - a) / (len(amps) - 1)      # noqa: E731 - average of the others
    p, _, a = max(pins, key=lambda pin: abs(pin[2] - rest(pin[2])))
    return (f"uneven load: {diff:.2f} A between the highest and the lowest pin (limit {spread_a:g} A); "
            f"pin {p} carries {a:.2f} A, the others {rest(a):.2f} A on average")


def assess(pins, faults=(), spread_a=SPREAD_A):
    """Return (level, reasons, {fault: level}). level: 0 ok, 1 warning, 2 critical."""
    total = sum(a for *_, a in pins)
    found, why = {}, []
    for p, v, a in pins:
        if a >= LIMIT_A:
            found[f"pin {p}"] = 2
            why.append(f"pin {p} at {a:.2f} A (limit {LIMIT_A} A)")
        elif a >= WARN_A:
            found[f"pin {p}"] = 1
            why.append(f"pin {p} at {a:.2f} A (warning {WARN_A} A)")
        if total >= VSAG_MIN_TOTAL_A and v < VSAG_V:
            found[f"voltage {p}"] = 1
            why.append(f"pin {p} voltage down to {v:.2f} V")
    odd = uneven(pins, spread_a)
    if odd:
        found["uneven"] = 1
        why += [odd, "probably a bad contact, a pin not fully inserted or a damaged cable"]
    for f in faults:
        found[f"device {f}"] = 1
        why.append(f"device fault: {f}")
    return max(found.values(), default=0), why, found


class Alarm:
    """Decides when to show the alert and when to shut down.

    Call step() with every new reading and a monotonic time; it returns the action to
    take: None, "show" (open or update the alert), "shutdown" (again every RETRY_S while
    the problem lasts, in case the PC doesn't turn off) or "ended" (a critical alert is
    over by itself; a later problem is a new alert with its own countdown).
    Call answer_ignore() only when the user pressed Ignore.

    A critical alert has one deadline. More faults don't move it; it ends when every sensor
    that was critical has been fine for CALM_RESET_S without a gap, or by Ignore. If gaps
    prevented that, a new problem still doesn't inherit the old deadline (see stale()).
    """

    def __init__(self):
        self.sensors = {}
        self.level = 0                  # current level once it has lasted, even if ignored
        self.shown = 0                  # level of the open alert, 0 = none
        self.deadline = None            # when an open critical alert turns the PC off
        self.next_try = 0.0
        self.last_critical = 0.0
        self.renewed = False            # a new problem began long after the one of the alert
        self.quiet_until = {}           # "warnings" or (sensor, fault) -> time
        self.rev = 0                    # number of the latest version of the alert ...
        self.told = {}                  # ... the faults in it ...
        self.versions = {}              # ... and in the earlier ones

    def seconds_left(self, now):
        if self.shown != 2 or self.deadline is None:
            return None
        return max(0, self.deadline - now)

    def answer_ignore(self, now, rev=None):
        """Silences what version rev of the alert named: warnings as a whole, critical
        faults one by one. Anything newer raises a new alert. Returns False, and does
        nothing, if that version belongs to an alert that is over."""
        seen = self.versions.get(self.rev if rev is None else rev)
        if seen is None:
            return False
        self.quiet_until["warnings"] = now + REALERT_S
        for fault, level in seen.items():
            if level == 2:
                self.quiet_until[fault] = now + REALERT_S
        self.close()
        for s in self.sensors.values():
            s.forget_alert()
        return True

    def close(self):
        self.shown, self.deadline, self.told, self.versions = 0, None, {}, {}
        self.renewed = False
        for s in self.sensors.values():
            s.involved = False

    def calmed_down(self, now):
        return all(s.calm_since is not None and now - s.calm_since >= CALM_RESET_S
                   for s in self.sensors.values() if s.involved)

    def missing(self, readings):
        """Is a sensor of this alert still lost? Then no other sensor can end the alert."""
        return LOST_SHUTS_DOWN and any(s.involved and s.lost and readings.get(name) is None
                                       for name, s in self.sensors.items())

    def stale(self, readings, now):
        """The last critical reading is long ago, and every sensor was fine after it."""
        return now - self.last_critical >= CALM_RESET_S and not self.missing(readings) and not any(
            s.involved and s.hot and (LOST_SHUTS_DOWN or not s.lost) for s in self.sensors.values())

    def swinging(self):
        """The sensors whose current keeps going over the limit and back."""
        return [name for name, s in self.sensors.items() if s.swings and s.level < 2]

    def step(self, readings, now):
        """readings: {sensor: {fault: level 1 or 2}}, or None for a sensor that can't be read.
        Leave out a sensor that has nothing new."""
        active = {name: {f: lv for f, lv in faults.items() if now >= self.quiet_until.get(
            "warnings" if lv == 1 else (name, f), 0)} for name, faults in readings.items() if faults}
        if any(2 in found.values() for found in active.values()):
            if self.deadline is not None and self.stale(readings, now):
                self.renewed = True             # if it lasts, it is a new problem
            self.last_critical = now
        for name, faults in readings.items():
            s = self.sensors.setdefault(name, SensorState())
            if faults is None:
                s.missed(now)
                continue
            s.add(faults, active.get(name, {}), now)
            if s.swings and now < self.quiet_until.get("warnings", 0):
                s.wanted = s.wanted if s.wanted == 2 else 0
        sensors = self.sensors.values()
        self.level = max((s.level for s in sensors), default=0)
        wanted = max((s.wanted for s in sensors), default=0)
        for s in sensors:
            s.involved |= s.wanted == 2
        if self.deadline is not None and self.calmed_down(now):
            self.close()
            for s in sensors:
                s.forget_alert()
            return "ended"
        if self.renewed and wanted == 2 and not self.missing(readings):
            self.close()                        # the next step opens the new alert
            return "ended"

        if self.deadline is not None and now >= self.next_try and any(
                s.dangerous(now) for s in sensors):
            self.next_try = now + RETRY_S
            return "shutdown"
        faults = {(name, f): lv for name, s in self.sensors.items() for f, lv in s.active.items()}
        # A new problem gets its own alert once it has lasted, so it isn't added to the old one.
        add = self.shown == 2 and not (self.renewed and not self.missing(readings))
        news = wanted > self.shown or add and any(
            lv == 2 and self.told.get(f) != 2 for f, lv in faults.items())
        self.shown = max(self.shown, wanted)
        if wanted == 2 and self.deadline is None:
            self.deadline = self.next_try = now + AUTO_SHUTDOWN_S
        if not news:
            return None
        self.told = {f: max(lv, self.told.get(f, 0)) for f, lv in {**self.told, **faults}.items()}
        self.rev += 1
        self.versions[self.rev] = self.told
        return "show"


class SensorState:
    """What Alarm remembers about one sensor."""

    def __init__(self):
        self.last = None                # time of the last reading
        self.level = 0                  # level that has lasted
        self.lost = False
        self.over = deque()             # (time, seconds) above the limit, for swings
        self.hot = False                # the last reading was critical, and not ignored
        self.forget_alert()

    def forget_alert(self):
        self.runs = {}                  # (ignored too?, level) -> readings in a row, since when
        self.active = {}                # latest faults that aren't ignored
        self.wanted = 0                 # level that has lasted and isn't ignored
        self.involved = False           # was critical during this alert
        self.swings = False
        self.calm_since = None
        self.over.clear()

    def missed(self, now):
        """No reading: neither calm nor critical. A sensor that got lost while it was critical
        stays critical; anything else is forgotten after a while."""
        self.lost, self.calm_since = True, None
        if self.last is not None and now - self.last > FORGET_S and self.wanted < 2:
            involved = self.involved
            self.forget_alert()
            self.level, self.involved = 0, involved

    def dangerous(self, now):
        """Reason to shut down at the deadline: it is critical, or was when it got lost, or it
        got lost before it had been fine for long enough. A short gap alone is no reason."""
        if self.lost and not LOST_SHUTS_DOWN:
            return False
        return self.wanted == 2 or self.involved and self.lost and now - self.last > FORGET_S

    def lasting(self, ignored_too, faults, now):
        top, lasting = max(faults.values(), default=0), 0
        for k in (1, 2):
            n, since = self.runs.get((ignored_too, k), (0, now))
            n, since = (n + 1, since if n else now) if top >= k else (0, now)
            self.runs[ignored_too, k] = n, since
            if n >= SUSTAIN and now - since >= SUSTAIN_S:
                lasting = k
        return lasting

    def add(self, faults, active, now):
        # A reading stands for the time since the one before, unless some were missed.
        span = 0 if self.lost or self.last is None else min(now - self.last, MAX_SPAN_S)
        if self.last is not None and now - self.last > MAX_SPAN_S:
            self.runs = {}              # nobody knows what happened meanwhile
        self.last, self.lost, self.active, self.hot = now, False, active, 2 in active.values()
        self.level = self.lasting(True, faults, now)
        self.wanted = self.lasting(False, active, now)
        if self.hot:
            self.over.append((now, span))
            self.calm_since = None
        elif self.calm_since is None:
            self.calm_since = now
        while self.over and self.over[0][0] <= now - SWING_WINDOW_S:
            self.over.popleft()
        self.swings = sum(s for _, s in self.over) >= SWING_S
        if self.swings:                 # only a warning: not proven against real loads yet
            self.level, self.wanted = max(self.level, 1), max(self.wanted, 1)
