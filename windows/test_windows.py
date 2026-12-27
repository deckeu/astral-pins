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
    for a in (22.0, 26.0, 31.0, 60.0):
        assert core.plausible([(1, 12.0, a)] + [(p, 12.0, 1.0) for p in range(2, 7)])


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
    (pins(8.33, 8.33, 8.33, 8.33, 8.33, 8.33), (), 0),      # 600 W, shared evenly
    (pins(8.7, 8.4, 8.3, 8.3, 8.2, 8.1), (), 0),            # 600 W, normal differences
    (pins(8.8, 8, 8, 8, 8, 8), (), 1),
    (pins(9.19, 8, 8, 8, 8, 8), (), 1),
    (pins(9.2, 8, 8, 8, 8, 8), (), 2),
    (pins(9, 3, 4, 3.5, 3, 4), (), 1),                      # one pin does most of the work
    (pins(4, 1, 1, 1, 1, 1), (), 1),                        # the same at 110 W
    (pins(.7, .52, .6, .66, .58, .62), (), 0),              # idle
    (pins(3, 2, 2, 2, 2, 2), (), 0),
    (pins(5, 8, 8, 8, 8, 8), (), 1),
    (pins(1, 4, 4, 4, 4, 4), (), 1),            # uneven under load
    (pins(0, 3, 3, 3, 3, 3), (), 1),            # a pin without contact, 180 W
    (pins(0, .6, .6, .6, .6, .6), (), 0),       # too little current to tell
    (pins(3, 3, 3, 3, 3, 3, v=11.3), (), 1),    # voltage sag
    (pins(1, 1, 1, 1, 1, 1), ("x",), 1),
])
def test_assess(p, faults, level):
    assert core.assess(p, faults)[0] == level


# ---------------------------------------------------------------- alarm ---
def run(alarm, levels, t0=0):
    """Feed one level per second; returns [(time, action)]. Instead of a level: the numbers of
    the critical pins as text, or a dict with one of these for each sensor."""
    def reading(x):
        return x if x is None else {f"pin {p}": 2 for p in x} if isinstance(x, str) \
            else {"pin 1": x} if x else {}
    return [(t0 + i, a) for i, x in enumerate(levels) if (a := alarm.step(
        {k: reading(v) for k, v in (x if isinstance(x, dict) else {"s": x}).items()}, t0 + i))]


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
    assert run(a, [2] * 299, 11) == [] and a.level == 2     # still displayed as critical
    assert run(a, [2] * 3, 310) == [(312, "show")]


def test_ignored_warning_does_not_silence_critical():
    a = core.Alarm()
    run(a, [1] * 5)
    a.answer_ignore(5)
    assert run(a, [2] * 4, 6) == [(8, "show")]


def test_old_alert_plus_new_spike_restarts_the_countdown():
    a = core.Alarm()
    assert run(a, [2] * 5 + [0] * 600) == [(2, "show"), (15, "ended")]
    assert a.seconds_left(605) is None
    assert run(a, [2, 0, 0], 605) == []         # one bad sample must not shut down
    assert run(a, [2] * 33, 700) == [(702, "show"), (732, "shutdown")]


def test_short_dip_keeps_the_countdown():
    assert run(core.Alarm(), [2] * 15 + [1] * 5 + [2] * 13)[-1] == (32, "shutdown")


def test_missing_sample_is_neither_calm_nor_critical():
    assert run(core.Alarm(), [2, None, 2, None, 2]) == [(4, "show")]


@pytest.mark.parametrize("ms", [16, 100, 250, 500, 1000, 2000])
def test_timing_does_not_depend_on_the_interval(ms):
    def feed(seconds):
        a = core.Alarm()
        n = int(seconds * 1000 / ms) + 1
        return [(i * ms / 1000, act) for i in range(n)
                if (act := a.step({"s": {"pin 1": 2}}, i * ms / 1000))]
    assert feed(1.7) == []                          # a short spike, however many samples
    (t1, a1), (t2, a2) = feed(38)[:2]
    assert (a1, a2) == ("show", "shutdown") and 1.8 <= t1 <= 4 and 30 <= t2 - t1 <= 30 + ms / 1000


def test_uneven_load_names_the_pin_and_the_likely_cause():
    why = " ".join(core.assess(pins(3, 9, 4, 3.5, 3, 4))[1])
    assert "pin 2 carries 9.00 A, the others 3.50 A" in why and "bad contact" in why


@pytest.mark.parametrize("limit,level", [(1.0, 1), (2.0, 1), (2.1, 0), (8.0, 0)])
def test_maximum_difference_is_adjustable(limit, level):
    assert core.assess(pins(5.1, 3.1, 4, 4, 4, 4), (), limit)[0] == level
    assert core.assess(pins(9.3, 9.3, 9.3, 9.3, 9.3, 9.3), (), limit)[0] == 2


@pytest.mark.parametrize("value,used", [(None, 3), ("5", 3), (True, 3), (float("nan"), 3), (0, 1),
                                        (4.5, 4.5), (99, 8), (float("inf"), 8)])
def test_unusable_maximum_difference(value, used):
    assert core.valid_spread(value) == used


def test_linux_has_the_same_limits_and_rules():
    here = os.path.dirname(os.path.abspath(__file__))
    mine, linux, phone = (open(os.path.join(here, f), encoding="utf-8").read() for f in
                          ("astral_core.py", "../astral-pins", "../astral_phone.py"))
    for a, b in (("# 600 W is 50 A", "SUSTAIN, "), ("SPREAD_A = ", "VSAG_V = "),
                 ("LOST_SHUTS_DOWN = ", "\n\n"), ("def plausible(", "\n\n"),
                 ("def valid_spread(", "class Alarm:")):
        part = mine[mine.index(a):]
        assert part[:part.index(b)] in linux
    assert f"config, {core.WARN_A}, {core.LIMIT_A}," in phone


def test_linux_watchdog_uses_the_same_alarm():
    here = os.path.dirname(os.path.abspath(__file__))
    mine = open(os.path.join(here, "astral_core.py"), encoding="utf-8").read()
    linux = open(os.path.join(here, "..", "astral-pins"), encoding="utf-8").read()
    assert mine[mine.index("class Alarm:"):].rstrip() + "\n" in linux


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


def test_slow_sensor_is_not_read_more_often_than_useful(monkeypatch):
    clock, reads = [100.0], []
    monkeypatch.setattr(hw.time, "monotonic", lambda: clock[0])

    class Dev:
        model = "x"

        def read(self):
            reads.append(clock[0])
            return {"n": len(reads)}
    link = hw.Link("x", Dev, 0, every_s=.2)
    for _ in range(63):                             # one second at 16 ms
        assert link.poll()["n"] == len(reads)
        clock[0] += .016
    assert 5 <= len(reads) <= 6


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


def fake_clock(mod, monkeypatch, m):
    """Makes every m.tick() one second later than the last."""
    clock, tick = [0.0], m.tick
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    def later():
        tick()
        clock[0] += 1
    m.tick = later


def test_failed_read_is_not_an_all_clear(app, monkeypatch):
    mod, _ = app
    hot = (9.8, 2, 2, 2, 2, 2)
    m = mod.Monitor({"astral": Script([hot, None, hot, None, hot]),
                     "wireview": Script([(3,) * 6] * 5)}, dry_run=True)
    fake_clock(mod, monkeypatch, m)
    for _ in range(5):
        m.tick()
    assert m.alarm.shown == 2


def test_dialog_answers(app, monkeypatch):
    mod, _ = app
    m = mod.Monitor({"astral": Script([(9.8, 2, 2, 2, 2, 2)] * 5)}, dry_run=True)
    fake_clock(mod, monkeypatch, m)
    infos = []
    m.alert.connect(infos.append)
    for _ in range(3):
        m.tick()
    d = mod.AlertDialog(infos[0], m)
    assert "shuts down in" in d.countdown.text()
    d.show()
    d.reject()                                      # Esc hides it, nothing else
    assert m.alarm.shown == 2 and m.seconds_left() is not None
    d = mod.AlertDialog(infos[0], m)
    d.show()
    d.close()                                       # the same for the close button
    assert m.alarm.shown == 2 and m.seconds_left() is not None
    d = mod.AlertDialog(infos[0], m)
    m.problem = "refused"
    d.tick()
    assert "by hand" in d.countdown.text()
    d.tell({**infos[0], "why": ["something new"]})
    assert "something new" in d.text.text() and not d.ignore.isEnabled()
    d.ignore.setEnabled(True)
    d.ignore.click()
    assert m.alarm.shown == 0 and not m.shutting_down
    d = mod.AlertDialog(infos[0], m)
    d.off.click()
    assert m.shutting_down
    d.close_quietly()


def test_phone_switch(app, monkeypatch):
    mod, _ = app
    saved = []
    monkeypatch.setattr(mod, "save_settings", lambda d: saved.append(dict(d)))
    monkeypatch.setattr(mod.astral_phone.PhoneServer.__init__, "__defaults__",
                        (0, *mod.astral_phone.PhoneServer.__init__.__defaults__[1:]))
    ph = mod.Phone({}, print)
    assert ph.server is None and "Code" not in ph.text()     # off by default
    ph.toggle()
    ph.states = {"astral": {"pins": pins(1, 1, 1, 1, 1, 9), "level": 1, "t": mod.time.monotonic(),
                            "model": "ROG Astral TEST"}, "wireview": {"error": "not connected"}}
    status, d = ph.server.answer("127.0.0.1", "/v1/state", "Bearer " + ph.server.code)
    assert status == 200 and [s["title"] for s in d["sources"]] == ["ROG Astral TEST"]
    assert d["sources"][0]["age"] < 1 and saved[-1]["phone_on"]
    code = ph.server.code
    ph.toggle()
    assert ph.server is None and not saved[-1]["phone_on"] and saved[-1]["phone"]["code"] == code


def test_interval_setting(app, monkeypatch):
    mod, _ = app
    monkeypatch.setattr(mod, "save_settings", lambda d: None)
    assert [mod.Phone({"interval_ms": v}, print).interval_ms()
            for v in (250, 5, 99999, "x", None, True)] == [250, 100, 2000, 1000, 1000, 1000]
    d = mod.SettingsDialog(1000, 3.0)
    assert "⚠" not in d.note.text()
    d.field.setValue(100)
    assert "WireView" in d.note.text()
    d.field.setValue(2000)
    assert "⚠" in d.note.text()
    d.field.setValue(1)
    assert d.field.value() == 100


def test_graph_keeps_peaks_of_many_samples(app):
    mod, _ = app
    s = mod.Source("astral")
    for i in range(7000):
        s.update({"pins": pins(*(9.7 if i == 3333 else 2,) * 6), "t": i * .016})
    v = s.visible(120)
    assert len(v) <= 122 and v[-1][0] == 0 and max(a[0] for *_, a in v) == 9.7


def test_repeats_are_dropped_and_outages_stay_visible(app):
    mod, _ = app
    s = mod.Source("astral")
    for i in list(range(100)) + list(range(200, 300)):      # 10 Hz, 10 s without readings
        s.update({"pins": pins(*(1 + i // 5 * .01,) * 6), "t": i * .1})
    assert len(s.times) == 40                               # a new value every 0.5 s
    assert len(mod.unbroken([(0, 0, t) for t, *_ in s.visible(120)], mod.GAP_S)) == 2


def test_both_popups_draw_alike():
    here = os.path.dirname(os.path.abspath(__file__))
    a, b = (open(os.path.join(here, f), encoding="utf-8").read()
            for f in ("astral_app.py", "../astral-pins-tray"))
    part = a[a.index("def slice_s("):a.index("def axis_top(")]
    assert part in b


def test_jitter_gives_steady_graphs_and_numbers(app):
    mod, _ = app
    s, shown = mod.Source("wireview"), []
    for i in range(600):                                    # a minute at 10 Hz, +-10%
        s.update({"pins": pins(*(4 + .4 * (-1) ** i,) * 6), "t": i * .1, "level": 0})
        shown.append(s.view["pins"][0][2])
    assert {a[0] for *_, a in s.visible(120)} == {4.4}       # a measured value, the highest
    assert max(shown[10:]) - min(shown[10:]) < .2 and len(set(map(id, shown))) < 200


def test_a_hot_pin_is_never_averaged_away(app):
    mod, _ = app
    s = mod.Source("wireview")
    for i in range(40):
        s.update({"pins": pins(9.6 if i == 33 else 4, 4, 4, 4, 4, 4), "t": i * .1, "level": 0})
        if i >= 33 and s.view["pins"][0][2] == 9.6:
            return
    raise AssertionError("the peak was not shown")


@pytest.mark.parametrize("span", [10, 120, 600, 3600])
def test_line_is_unbroken_at_every_zoom(app, span):
    mod, _ = app
    s = mod.Source("astral")
    for i in range(3700):
        s.update({"pins": pins(*(1 + i % 7 * .1,) * 6), "t": float(i), "level": 0})
    pts = [(0, 0, t) for t, *_ in s.visible(span)]
    assert len(mod.unbroken(pts, max(mod.GAP_S, 1.6 * mod.slice_s(span)))) == 1


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_phone_is_offered_once(app, monkeypatch, answer):
    mod, _ = app
    saved = []
    monkeypatch.setattr(mod, "save_settings", lambda d: saved.append(dict(d)))
    ph = mod.Phone({}, lambda msg: None)

    class Server:
        code, meta = "12345678", {"name": "PC<1>"}
    monkeypatch.setattr(ph, "start", lambda: setattr(ph, "server", Server))
    assert mod.PhoneOffer.wanted(ph.settings)
    d = mod.PhoneOffer(ph)
    if answer == "no":
        d.no.click()
        assert ph.server is None and not ph.settings.get("phone_on")
    else:
        d.yes.click()
        assert ph.settings["phone_on"] and "1234 5678" in d.body.text()
        assert "PC&lt;1&gt;" in d.body.text() and not ph.settings.get("phone_asked")
        d.yes.click()
    assert saved[-1]["phone_asked"] and not mod.PhoneOffer.wanted(ph.settings)


@pytest.mark.parametrize("unit", ["W", "A"])
def test_stacked_pins_add_up_to_one_measured_total(app, unit):
    mod, _ = app
    s = mod.Source("wireview")
    for i in range(300):
        a = [2 + (i * k) % 7 * .3 for k in range(1, 7)]
        s.update({"pins": pins(*a), "t": i * .1, "level": 0})
    totals = [round(sum(a) if unit == "A" else w, 6) for w, a in zip(s.watts, s.amps)]
    data = s.visible(120, True)
    assert len(data) > 20
    for _, w, amps in data:
        assert list(amps) in [list(x) for x in s.amps]          # one reading, not a mix
        edges = mod.stack(w, amps, unit)
        assert edges == sorted(edges) and round(edges[-1], 6) in totals
    assert mod.stack(0, [0] * 6, "W") == [0] * 6


@pytest.mark.parametrize("icon", [(1066, 700), (1100, 764), (5, 764), (1270, 10)])
@pytest.mark.parametrize("bar,side", [((0, 0, 0, 48), "bottom"), ((0, 48, 0, 0), "top"),
                                      ((60, 0, 0, 0), "left"), ((0, 0, 60, 0), "right"),
                                      ((0, 0, 0, 0), None)])
@pytest.mark.parametrize("origin", [(0, 0), (-1280, 200)])
def test_popup_touches_the_taskbar(app, icon, bar, side, origin):
    mod, _ = app
    full = mod.QRect(*origin, 1280, 800)
    area = full.adjusted(bar[0], bar[1], -bar[2], -bar[3])
    anchor = mod.QRect(full.x() + icon[0], full.y() + icon[1], 16, 24)
    x, y, at = mod.beside_taskbar(400, 446, anchor, full, area)
    r = mod.QRect(x, y, 400, 446)
    assert at == side and area.contains(r)          # and never covers the taskbar
    if side:
        assert getattr(r, side)() == getattr(area, side)()


def test_old_setting_still_opens_the_pin_graphs(app):
    mod, _ = app
    assert mod.Readout([mod.Source("astral")], {"pin_graphs": True}, print).shown() == "pins"
    assert mod.Readout([mod.Source("astral")], {}, print).shown() == ""


def test_update_is_announced_once_and_stays_in_the_popup(app, monkeypatch):
    mod, _ = app
    monkeypatch.setattr(mod, "save_settings", lambda d: None)
    monkeypatch.setattr(mod.astral_phone, "watch_updates", lambda *a: None)
    monkeypatch.setattr(mod, "load_settings", lambda: {})
    monitor = mod.Monitor({}, dry_run=True)
    tray, shown = mod.Tray(mod.QApplication.instance(), monitor), []
    monkeypatch.setattr(tray.tray, "showMessage", lambda *a: shown.append(a[0]))
    for v in ("9.0.0", "9.0.0", "9.1.0"):
        tray.on_newest(v)
    assert len(shown) == 2 and tray.readout.update_to == "9.1.0"
    tray.on_check_updates(False)
    assert tray.readout.update_to is None
    tray.on_newest("9.2.0")
    assert len(shown) == 2 and tray.readout.update_to is None
    tray.timer.stop()
    tray.tray.hide()


# -------------------------------------------------------------- self-update ---
def folder(path, text):
    (path / "_internal").mkdir(parents=True)
    (path / "_internal" / "lib.dll").write_text(text)
    (path / "astral-pins.exe").write_text(text)
    return path


def content(path):
    return {str(p.relative_to(path)): p.read_text() for p in path.rglob("*") if p.is_file()}


def test_update_replaces_only_the_program(app, tmp_path):
    mod, _ = app
    old, new = folder(tmp_path / "old", "1"), folder(tmp_path / "new", "2")
    (old / "holiday.jpg").write_text("mine")
    mod.copy_new(new, old)
    assert (old / "astral-pins.exe").read_text() == "1"         # still untouched
    mod.swap_in(old, 0)
    assert (old / "astral-pins.exe").read_text() == (old / "_internal/lib.dll").read_text() == "2"
    mod.swap_back(old, 0)
    assert (old / "astral-pins.exe").read_text() == (old / "_internal/lib.dll").read_text() == "1"
    mod.clean_up(old)
    assert content(old) == {"holiday.jpg": "mine", "astral-pins.exe": "1",
                            os.path.join("_internal", "lib.dll"): "1"}


@pytest.mark.parametrize("broken", range(4))
def test_failed_rename_leaves_the_old_version(app, tmp_path, monkeypatch, broken):
    mod, _ = app
    old, new = folder(tmp_path / "old", "1"), folder(tmp_path / "new", "2")
    mod.copy_new(new, old)
    real, calls = mod.rename, []

    def rename(a, b, patience):
        calls.append(a)
        if len(calls) == broken + 1:
            raise PermissionError("in use")
        real(a, b, patience)
    monkeypatch.setattr(mod, "rename", rename)
    with pytest.raises(PermissionError):
        mod.swap_in(old, 0)
    assert (old / "astral-pins.exe").read_text() == (old / "_internal/lib.dll").read_text() == "1"


@pytest.fixture
def tray(app, monkeypatch, tmp_path):
    mod, _ = app
    monkeypatch.setattr(mod, "save_settings", lambda d: None)
    monkeypatch.setattr(mod.astral_phone, "watch_updates", lambda *a: None)
    monkeypatch.setattr(mod, "load_settings", lambda: {})
    monkeypatch.setattr(mod, "UPDATE_DIR", tmp_path / "update")
    t = mod.Tray(mod.QApplication.instance(), mod.Monitor({}, dry_run=True))
    t.told, t.quits = [], []
    monkeypatch.setattr(t.tray, "showMessage", lambda *a: t.told.append(a[1]))
    t.app = type("App", (), {"quit": lambda self: t.quits.append(1)})()
    yield t
    t.reopen.stop()
    t.timer.stop()
    t.tray.hide()


def test_without_a_replaceable_program_the_page_opens(app, tray, monkeypatch):
    mod, _ = app
    opened = []
    monkeypatch.setattr(tray.readout, "open_releases", lambda: opened.append(1))
    tray.on_newest("9.0.0")
    tray.ask_update()                                           # not a packaged program here
    assert opened == [1]


def test_no_update_during_an_alert(app, tray, monkeypatch, tmp_path):
    mod, _ = app
    monkeypatch.setattr(mod, "install_dir", lambda: tmp_path)
    monkeypatch.setattr(tray.updater, "start", lambda *a: pytest.fail("started"))
    tray.on_newest("9.0.0")
    monkeypatch.setattr(tray, "alarmed", lambda: True)
    tray.ask_update()
    tray.on_update_ready()                                      # an alert during the download
    assert "alert" in tray.told[-1] and not tray.quits


def test_failed_download_keeps_the_old_version_running(app, tray, monkeypatch, tmp_path):
    mod, _ = app

    def broken(*a):
        raise ValueError("damaged")
    monkeypatch.setattr(mod.astral_phone, "download_update", broken)
    tray.updater.work("9.0.0", tmp_path)
    assert "damaged" in tray.told[-1] and not tray.quits and tray.readout.updating == ""
