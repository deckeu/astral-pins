"""Tests that need no GPU or WireView. Run: python -m pytest windows"""
import ctypes
import os
import struct
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import astral_core as core  # noqa: E402
import astral_hw as hw  # noqa: E402


def wv_frame(amps=(3.8,) * 6, fault=0, pad=0):
    vals = [341, 352, -32768, 600, 3300, 30, pad]
    for a in amps:
        vals += [12130, 0, int(a * 1000), int(a * 12130)]
    total = sum(amps)
    return struct.pack(core.WV_FMT, *vals, int(total * 12130), int(total * 1000), 12130, 0, 0,
                       fault, 0)


ASTRAL_RAW = b"".join(struct.pack(">HH", 12100 + p, p * 1000) for p in (6, 5, 4, 3, 2, 1))


# ------------------------------------------------------------- decoding ---
def test_astral_pins_are_reversed():
    assert core.decode_astral(ASTRAL_RAW) == [(p, (12100 + p) / 1000, float(p))
                                              for p in range(1, 7)]


def test_garbage_is_implausible_but_overcurrent_is_not():
    assert not core.plausible(core.decode_astral(b"\xff" * 24))
    assert not core.plausible(core.decode_astral(b"\0" * 24))
    assert core.plausible([(1, 12.0, 22.0)] + [(p, 12.0, 1.0) for p in range(2, 7)])


def test_wireview_frame():
    d = core.decode_wireview(wv_frame(fault=0b1000))
    assert d["pins"][0] == (1, 12.13, 3.8) and d["psu_cap_w"] == 600
    assert d["temps"] == [("In", 34.1), ("Out", 35.2), ("Ext1", None), ("Ext2", 60.0)]
    assert d["faults"] == ["wire over-current"]
    with pytest.raises(OSError):
        core.decode_wireview(wv_frame(pad=7))
    with pytest.raises(OSError):
        core.decode_wireview(wv_frame()[1:])


# --------------------------------------------------------------- limits ---
def pins(*amps, v=12.1):
    return [(i + 1, v, a) for i, a in enumerate(amps)]


@pytest.mark.parametrize("p,faults,level", [
    (pins(4, 4, 4, 4, 4, 4), (), 0),
    (pins(8.5, 8, 8, 8, 8, 8), (), 1),
    (pins(9.5, 8, 8, 8, 8, 8), (), 2),
    (pins(1, 4, 4, 4, 4, 4), (), 1),            # uneven under load
    (pins(0, 3, 3, 3, 3, 0), (), 0),            # uneven, but too little load to matter
    (pins(3, 3, 3, 3, 3, 3, v=11.3), (), 1),    # voltage sag
    (pins(1, 1, 1, 1, 1, 1), ("x",), 1),
])
def test_assess(p, faults, level):
    assert core.assess(p, faults)[0] == level


# ---------------------------------------------------------------- alarm ---
def run(alarm, levels, t0=0):
    """Feed one level per second; returns [(time, action)]."""
    return [(t0 + i, a) for i, lv in enumerate(levels) if (a := alarm.step(lv, t0 + i))]


def test_unanswered_critical_shuts_down_after_30s():
    assert run(core.Alarm(), [2] * 33) == [(2, "show"), (32, "shutdown")]


def test_short_spike_does_nothing():
    assert run(core.Alarm(), [2, 2, 0, 2, 2, 0]) == []


def test_warning_never_shuts_down_and_escalates():
    a = core.Alarm()
    assert run(a, [1] * 100) == [(2, "show")]
    assert run(a, [2] * 33, 100) == [(102, "show"), (132, "shutdown")]


def test_ignore_silences_for_five_minutes():
    a = core.Alarm()
    run(a, [2] * 10)
    a.answer_ignore(10)
    assert run(a, [2] * 299, 11) == []
    assert run(a, [2], 310) == [(310, "show")]


def test_ignored_warning_does_not_silence_critical():
    a = core.Alarm()
    run(a, [1] * 5)
    a.answer_ignore(5)
    assert run(a, [2] * 4, 6) == [(8, "show")]


def test_old_alert_plus_new_spike_restarts_the_countdown():
    a = core.Alarm()
    run(a, [2] * 5 + [0] * 600)                 # alert left open, problem long gone
    assert a.seconds_left(605) is None
    assert run(a, [2, 0, 0], 605) == []         # one bad sample must not shut down
    assert run(a, [2] * 40, 700)[0] == (732, "shutdown")


def test_short_dip_keeps_the_countdown():
    assert run(core.Alarm(), [2] * 15 + [1] * 5 + [2] * 13)[-1] == (32, "shutdown")


def test_missing_sample_is_neither_calm_nor_critical():
    assert run(core.Alarm(), [2, None, 2, None, 2]) == [(4, "show")]


# --------------------------------------------------------------- NVAPI ---
def test_nvapi_request_layout():
    assert ctypes.sizeof(hw.NvI2cInfo) == 64
    offsets = {n: getattr(hw.NvI2cInfo, n).offset for n, _ in hw.NvI2cInfo._fields_}
    assert offsets == dict(version=0, displayMask=4, bIsDDCPort=8, i2cDevAddress=9,
                           pbI2cRegAddress=16, regAddrSize=24, pbData=32, cbSize=40,
                           i2cSpeed=44, i2cSpeedKhz=48, portId=52, bIsPortIdSet=56)


class FakeNvapi:
    """Stands in for nvapi64.dll with real C callbacks."""

    def __init__(self, subsystem=0x8A451043, status=0):
        V, U = ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)
        I, F = ctypes.c_int, ctypes.CFUNCTYPE
        self.requested, self.seen = [], {}

        def enum(handles, count):
            handles[0], count[0] = 0x1234, 1
            return 0

        def pci(h, dev, sub, rev, ext):
            sub[0] = subsystem
            return 0

        def name(h, buf):
            ctypes.memmove(buf, b"RTX TEST\0", 9)
            return 0

        def read(h, info, out):
            i = info.contents
            reg = ctypes.cast(i.pbI2cRegAddress, ctypes.POINTER(ctypes.c_uint8))[0]
            self.seen = dict(gpu=h, version=i.version, addr=i.i2cDevAddress, reg=reg,
                             size=i.cbSize, port=i.portId, port_set=i.bIsPortIdSet)
            ctypes.memmove(i.pbData, ASTRAL_RAW, 24)
            return status
        self.fns = {
            hw.FN_INITIALIZE: F(I)(lambda: 0), hw.FN_UNLOAD: F(I)(lambda: 0),
            hw.FN_ENUM_GPUS: F(I, ctypes.POINTER(V), U)(enum),
            hw.FN_PCI_IDS: F(I, V, U, U, U, U)(pci),
            hw.FN_FULL_NAME: F(I, V, V)(name),
            hw.FN_I2C_READ_EX: F(I, V, ctypes.POINTER(hw.NvI2cInfo), U)(read)}

        class Query:
            def __call__(_, fid):
                self.requested.append(fid)
                return ctypes.cast(self.fns[fid], V).value
        self.nvapi_QueryInterface = Query()


def fake_driver(monkeypatch, **kw):
    dll = FakeNvapi(**kw)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: dll, raising=False)
    return dll


def test_astral_read(monkeypatch):
    dll = fake_driver(monkeypatch)
    a = hw.Astral()
    assert a.read()["pins"][0] == (1, 12.101, 1.0) and "Miku" in a.model
    assert dll.seen == dict(gpu=0x1234, version=0x30040, addr=0x56, reg=0x80, size=24, port=1,
                            port_set=1)
    assert 0x283AC65A not in dll.requested      # NVAPI's I2C write


def test_other_cards_are_not_touched(monkeypatch):
    dll = fake_driver(monkeypatch, subsystem=0x12341458)
    with pytest.raises(OSError, match="12341458"):
        hw.Astral()
    assert dll.seen == {}


def test_read_error_is_reported(monkeypatch):
    fake_driver(monkeypatch, status=-1)
    with pytest.raises(OSError, match="NVAPI -1"):
        hw.Astral()


# ------------------------------------------------------------- WireView ---
@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo terminal")
def test_wireview_over_serial():
    import pty
    master, slave = pty.openpty()
    got = []

    def device():
        while True:
            try:
                c = os.read(master, 1)
                got.append(c)
                if c == b"\x01":
                    os.write(master, b"\xef\x05\x05")
                elif c == b"\x04":
                    os.write(master, wv_frame())
                elif c == b"\x0c":
                    got.append(os.read(master, 1))
            except OSError:
                return
    threading.Thread(target=device, daemon=True).start()
    wv = hw.WireView(os.ttyname(slave))
    d = wv.read()
    assert (d["model"], d["fw"], d["pins"][5]) == ("WireView Pro II", 5, (6, 12.13, 3.8))
    wv.screen("temp")
    with pytest.raises(KeyError):
        wv.screen("bootloader")
    wv.read()
    assert got == [b"\x01", b"\x04", b"\x0c", b"\xe3", b"\x04"]
    wv.close()


def test_link_survives_errors_and_reconnects():
    class Dev:
        model = "x"
        ok = True

        def read(self):
            if not Dev.ok:
                raise OSError("boom")
            return {"pins": []}

        def close(self):
            pass
    link = hw.Link("x", Dev, 0)
    assert link.poll()
    Dev.ok = False
    assert [link.poll() for _ in range(3)] == [None] * 3 and link.dev is None
    Dev.ok = True
    assert link.poll()


# ------------------------------------------------------------------ app ---
@pytest.fixture(scope="module")
def app():
    import astral_app
    from PySide6.QtWidgets import QApplication
    return astral_app, QApplication.instance() or QApplication([])


class Script:
    """A link that plays back pin currents; None is a failed read."""
    def __init__(self, amps):
        self.amps, self.name, self.err, self.dev = iter(amps), "s", "failed", self
        self.model = "ROG Astral TEST"

    def poll(self):
        a = next(self.amps)
        return None if a is None else {"pins": pins(*a), "model": self.model}


def test_monitor_shuts_down_without_ui(app, monkeypatch):
    mod, _ = app
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    calls = []
    m = mod.Monitor({"astral": Script([(9.8, 2, 2, 2, 2, 2)] * 40)}, dry_run=True)
    monkeypatch.setattr(m, "shutdown", lambda why: calls.append((clock[0], why)))
    for t in range(33):
        clock[0] = float(t)
        m.tick()
    assert len(calls) == 1 and calls[0][0] == 32 and "pin 1 at 9.80 A" in calls[0][1]


def test_failed_read_is_not_an_all_clear(app):
    mod, _ = app
    hot = (9.8, 2, 2, 2, 2, 2)
    m = mod.Monitor({"astral": Script([hot, None, hot, None, hot]),
                     "wireview": Script([(3,) * 6] * 5)}, dry_run=True)
    for _ in range(5):
        m.tick()
    assert m.alarm.shown == 2


def test_dialog_answers(app):
    mod, _ = app
    m = mod.Monitor({"astral": Script([(9.8, 2, 2, 2, 2, 2)] * 5)}, dry_run=True)
    infos = []
    m.alert.connect(infos.append)
    for _ in range(3):
        m.tick()
    d = mod.AlertDialog(infos[0], m)
    assert "shuts down in" in d.countdown.text()
    d.reject()
    assert m.alarm.shown == 0 and not m.shutting_down
    d = mod.AlertDialog(infos[0], m)
    d.shut_down()
    assert m.shutting_down
    d.close_quietly()
