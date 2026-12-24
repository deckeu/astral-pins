"""Hardware-independent logic: frame decoding, limits, alert state machine.

No Windows or UI imports here, so everything in this file can be tested anywhere.
The limits and the WireView frame layout match the Linux version (../astral-pins).
"""
import struct

__version__ = "1.1.0"

# ----------------------------------------------------------------- limits ---
WARN_A, LIMIT_A = 8.5, 9.5     # 12V-2x6 pins are rated ~9.5 A
SUSTAIN, SUSTAIN_S = 3, 1.8    # abnormal for this many samples and seconds before alerting
SPREAD_A = 3.0                 # max-min pin spread considered abnormal ...
SPREAD_MIN_TOTAL_A = 15.0      # ... but only when the card is actually loaded
VSAG_V = 11.4                  # pin voltage below this under load = bad contact
VSAG_MIN_TOTAL_A = 10.0
REALERT_S = 300                # after "Ignore", stay quiet this long
AUTO_SHUTDOWN_S = 30           # unanswered critical alert -> power off
CALM_RESET_S = 10              # this long without a critical reading restarts the countdown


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
    """Reject garbage (e.g. all 0xFF) without rejecting real over-currents."""
    return (any(10.5 <= v <= 13.5 for _, v, _ in pins)
            and all(v <= 16 and a <= 30 for _, v, a in pins))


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
def assess(pins, faults=()):
    """Return (level, reasons). level: 0 ok, 1 warning, 2 critical."""
    amps = [a for *_, a in pins]
    total, spread = sum(amps), max(amps) - min(amps)
    level, why = 0, []
    for p, v, a in pins:
        if a >= LIMIT_A:
            level = 2
            why.append(f"pin {p} at {a:.2f} A (limit {LIMIT_A} A)")
        elif a >= WARN_A:
            level = max(level, 1)
            why.append(f"pin {p} at {a:.2f} A (warning {WARN_A} A)")
        if total >= VSAG_MIN_TOTAL_A and v < VSAG_V:
            level = max(level, 1)
            why.append(f"pin {p} voltage down to {v:.2f} V")
    if total >= SPREAD_MIN_TOTAL_A and spread >= SPREAD_A:
        level = max(level, 1)
        why.append(f"uneven load: {spread:.2f} A between highest and lowest pin")
    for f in faults:
        level = max(level, 1)
        why.append(f"device fault: {f}")
    return level, why


class Alarm:
    """Decides when to show the alert and when to shut down.

    Call step() once per sample with a monotonic time; it returns the action to
    take: None, "show" (open or replace the alert at self.shown) or "shutdown".
    Call answer_ignore() when the user dismisses the alert.
    """

    def __init__(self):
        self.runs = {1: (0, 0.0), 2: (0, 0.0)}  # samples in a row at >= level, and since when
        self.level = 0                  # current level once it has lasted
        self.shown = 0                  # level of the open alert, 0 = none
        self.quiet_until = {1: 0.0, 2: 0.0}
        self.countdown_from = None      # when the running countdown started
        self.last_crit = None

    def seconds_left(self, now):
        if self.shown != 2 or self.countdown_from is None:
            return None
        return max(0, AUTO_SHUTDOWN_S - (now - self.countdown_from))

    def answer_ignore(self, now):
        if self.shown:
            self.quiet_until[1] = now + REALERT_S
            if self.shown == 2:
                self.quiet_until[2] = now + REALERT_S
        self.shown, self.countdown_from = 0, None

    def step(self, level, now):
        """level is 0-2, or None when no sensor could be read this time."""
        if level is None:
            return None                 # unknown: neither calm nor critical
        lvl = 0
        for k, (n, since) in self.runs.items():
            n, since = (n + 1, since if n else now) if level >= k else (0, now)
            self.runs[k] = n, since
            if n >= SUSTAIN and now - since >= SUSTAIN_S:
                lvl = k
        self.level = lvl
        if level == 2:
            self.last_crit = now
        elif self.last_crit is not None and now - self.last_crit >= CALM_RESET_S:
            self.countdown_from = None  # calmed down: a later spike starts afresh

        if lvl > self.shown and now >= self.quiet_until[lvl]:
            self.shown = lvl
            self.countdown_from = now if lvl == 2 else None
            return "show"
        if self.shown == 2 and lvl == 2:
            if self.countdown_from is None:
                self.countdown_from = now
            elif now - self.countdown_from >= AUTO_SHUTDOWN_S:
                return "shutdown"
        return None
