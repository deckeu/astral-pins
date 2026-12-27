"""Runs the Linux watchdog loop on a simulated clock. Nothing is shown or shut down."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

if sys.platform == "win32":
    pytest.skip("Linux only", allow_module_level=True)

HOT, COOL = (9.8, 2, 2, 2, 2, 2), (3,) * 6
ALERTS = "told 1", "told 2", "poweroff"


class Done(Exception):
    pass


def load():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "astral-pins")
    loader = importlib.machinery.SourceFileLoader("astral_pins_linux", path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def only(events, *kinds):
    return [e for e in events if e[1] in kinds]


@pytest.fixture(autouse=True)
def no_bytecode(monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)


@pytest.mark.parametrize("block", ["works", "fails", "garbage"])
def test_sensor_read_and_fallback(monkeypatch, block):
    mod = load()
    raw = [b for p in range(6) for v in (12100, 1000 * p) for b in (v >> 8, v & 255)]
    calls = []

    def ioctl(fd, req, arg):
        calls.append(arg.size)
        assert arg.read_write == 1                  # never a write
        if arg.size == 2:
            arg.data.contents.byte = raw[arg.command - 0x80]
        elif block == "fails":
            raise OSError("not supported")
        else:
            for i, b in enumerate(raw if block == "works" else [0] * 24):
                arg.data.contents.block[i + 1] = b
    monkeypatch.setattr(mod.fcntl, "ioctl", ioctl)
    for _ in range(2):
        assert mod.sample(3) == [(5 - p, 12.1, float(p)) for p in range(5, -1, -1)]
    assert calls == ([8, 8] if block == "works" else [8] + [2] * 48)


@pytest.fixture
def run(tmp_path):
    mod = load()

    def simulate(current, seconds, ms=1000, spread=3, alert=None, answer=None, off=0, tray=True, at=None,
                 no_window=False):
        """current(t) -> amps, or None for a failed read. Returns [(second, event)].

        alert: what an alert window does: None (stays open), its exit code, "missing", or
        what a tray of 1.4.0 does: "old, running" (0, says nothing) or "old" (starts a tray).
        answer: (second, text it prints). off: the result of turning the PC off, or "hangs".
        at: {second: function to call}."""
        clock, events, at = [0.0], [], dict(at or {})
        (tmp_path / "watch.json").write_text(json.dumps({"interval_ms": ms, "max_spread_a": spread}))

        def note(what):
            events.append((round(clock[0], 1), what))

        class Window:
            def __init__(self, cmd, **kw):
                if alert == "missing":
                    raise FileNotFoundError(cmd[0])
                note("kdialog" if cmd[0] == "kdialog" else "window")
                r, self.pipe = os.pipe()
                self.stdout, self.returncode = open(r, "rb"), None
                self.old = str(alert).startswith("old") and cmd[0] != "kdialog"
                if cmd[0] != "kdialog" and not self.old:
                    os.write(self.pipe, b"ready\n")

            def poll(self):
                if self.old:
                    self.returncode = 0 if alert == "old, running" else None
                elif answer and clock[0] >= answer[0]:
                    if self.returncode is None:
                        os.write(self.pipe, answer[1].encode())
                    self.returncode = 0
                elif isinstance(alert, int):
                    self.returncode = alert
                return self.returncode

            def terminate(self):
                note("terminated")

        class Thread:                               # does its work at once
            def __init__(self, target, args=(), daemon=None):
                self.start = lambda: target(*args)

        def sleep(s):
            clock[0] += s
            for when in [w for w in at if clock[0] >= w]:
                at.pop(when)()
            if clock[0] > seconds:
                raise Done

        def sample(fd):
            a = current(clock[0])
            if a is None:
                raise OSError("read failed")
            return [(i, 12.1, x) for i, x in enumerate(a)]

        def command(cmd, **kw):
            assert kw["timeout"] <= 10
            text = " ".join(cmd)
            if cmd[0] == "systemctl":
                note(cmd[1])
                if off == "hangs":
                    raise mod.subprocess.TimeoutExpired(cmd, 10)
                if off == "undecodable":
                    raise UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")
                return argparse.Namespace(returncode=off, stderr="refused")
            assert cmd[0] == "notify-send"
            note("told failed" if "could not" in text else "told 2" if "CRITICAL" in text else "told 1")
            if alert == "missing":
                raise FileNotFoundError(cmd[0])

        with pytest.MonkeyPatch.context() as mp:
            for name, file in (("CONFIG", "watch.json"), ("ALERT_FILE", "alert.json"), ("CMD_FILE", "cmd"),
                               ("STATE_FILE", "state.json"), ("WV_STATE_FILE", "wv.json")):
                mp.setattr(mod, name, str(tmp_path / file))
            mp.setattr(mod.write_state, "__defaults__", (str(tmp_path / "state.json"),))
            mp.setattr(mod, "TRAY", __file__ if tray else str(tmp_path / "none"))
            mp.setattr(mod.time, "monotonic", lambda: clock[0])
            mp.setattr(mod.time, "sleep", sleep)
            mp.setattr(mod, "find_bus", lambda b, known=False: (1, 99))
            mp.setattr(mod.os, "close", lambda fd: None)
            mp.setattr(mod, "sample", sample)
            mp.setattr(mod, "wireview_paths", lambda: [])
            mp.setattr(mod.subprocess, "run", command)
            mp.setattr(mod.subprocess, "Popen", Window)
            mp.setattr(mod.threading, "Thread", Thread)
            mp.delenv("NOTIFY_SOCKET", raising=False)
            try:
                mod.watch(argparse.Namespace(test_alert=False, bus=None, interval=None,
                                             no_window=no_window))
            except Done:
                pass
        return events
    simulate.folder = tmp_path
    return simulate


@pytest.mark.parametrize("ms", [16, 100, 500, 1000, 2000])
def test_unanswered_alert_shuts_down_after_30s(run, ms):
    (t1, a1), (t2, a2), *_ = only(run(lambda t: HOT, 60, ms), *ALERTS)
    assert (a1, a2) == ("told 2", "poweroff") and t1 <= 3 and 29.9 <= t2 - t1 <= 31


def test_short_spike_is_ignored(run):
    assert run(lambda t: HOT if 5 <= t < 6.5 else COOL, 60, 100) == []


def test_old_alert_does_not_shut_down_on_one_bad_reading(run):
    events = run(lambda t: HOT if t < 5 or 300 <= t < 301 else COOL, 400)
    assert only(events, *ALERTS) == [(2.0, "told 2")]


def test_later_problem_gets_a_fresh_countdown(run):
    events = only(run(lambda t: HOT if t < 5 or t >= 300 else COOL, 340), *ALERTS)
    assert events == [(2.0, "told 2"), (302.0, "told 2"), (332.0, "poweroff")]


@pytest.mark.parametrize("answer", ["ignore 1", ""])
def test_closing_the_window_of_an_old_alert_ignores_nothing(run, answer):
    events = run(lambda t: HOT if t < 5 or t >= 100 else COOL, 140, answer=(50, answer))
    assert only(events, *ALERTS) == [(2.0, "told 2"), (102.0, "told 2"), (132.0, "poweroff")]


def test_ignore_keeps_quiet_for_five_minutes(run):
    events = only(run(lambda t: HOT, 330, answer=(10, "ignore 1")), *ALERTS)
    assert [e for _, e in events][:2] == ["told 2", "told 2"] and events[1][0] >= 310


def test_failed_read_does_not_cancel_the_countdown(run):
    events = only(run(lambda t: None if t == 15 else HOT, 41), *ALERTS)
    assert [e for _, e in events] == ["told 2", "poweroff"] and events[1][0] <= 34


def test_current_above_25_a_is_an_overcurrent_not_a_bad_reading(run):
    events = only(run(lambda t: (31, 4, 4, 4, 4, 4), 40), *ALERTS)
    assert [e for _, e in events] == ["told 2", "poweroff"]


def test_sensor_lost_during_the_countdown(run):
    assert only(run(lambda t: HOT if t < 10 else None, 40), "poweroff")
    assert not only(run(lambda t: COOL if t < 10 else None, 100), "poweroff", "told 2")


@pytest.mark.parametrize("alert,tray", [("missing", True), ("missing", False), (-6, True), (-6, False),
                                        (1, True), (1, False), (0, True)])
def test_alert_that_fails_or_closes_does_not_stop_the_countdown(run, alert, tray):
    events = run(lambda t: HOT, 41, alert=alert, tray=tray)
    assert [t for t, _ in only(events, "poweroff")] == [32.0]
    if alert != "missing":                          # it comes back, but not all the time
        assert 5 <= len(only(events, "window", "kdialog")) <= 9
    if alert in (-6, 1):
        assert only(events, "kdialog")              # used if the window fails


@pytest.mark.parametrize("alert,by", [("old", 7.3), ("old, running", 2.6)])
def test_tray_of_an_older_version_is_replaced_by_kdialog(run, alert, by):
    events = run(lambda t: HOT, 41, alert=alert)
    assert len(only(events, "window")) == 1 and only(events, "poweroff") == [(32.0, "poweroff")]
    assert len(only(events, "kdialog")) == 1 and only(events, "kdialog")[0][0] <= by


def test_no_window_option(run):
    events = run(lambda t: HOT, 20, no_window=True)
    assert not only(events, "window") and len(only(events, "kdialog")) == 1


def test_kdialog_button_works(run):
    assert only(run(lambda t: HOT, 8, alert=0, tray=False), "poweroff")[0][0] < 4


@pytest.mark.parametrize("off", [1, "hangs", "undecodable"])
def test_failure_to_turn_off_is_repeated_and_told_once(run, off):
    events = run(lambda t: HOT, 65, off=off)
    assert [t for t, _ in only(events, "poweroff")] == [32.0, 42.0, 52.0, 62.0]
    assert len(only(events, "told failed")) == 1


def test_failure_after_the_button_was_pressed(run):
    events = only(run(lambda t: HOT, 60, off=1, answer=(10, "shutdown")), "poweroff")
    assert events[0][0] <= 10.3 and len(events) > 3


def test_ignore_from_the_command_line(run):
    def request():
        (run.folder / "cmd").write_text(json.dumps({"ignore": True, "ts": time.time()}))
    events = run(lambda t: HOT, 200, tray=False, alert="missing", at={10: request})
    assert only(events, *ALERTS) == [(2.0, "told 2")]


def test_swinging_current_warns_but_never_shuts_down(run):
    events = only(run(lambda t: HOT if t % 2 < 1.2 else (8,) * 6, 300), *ALERTS)
    assert [e for _, e in events] == ["told 1"]


def test_known_sensor_is_found_again_at_any_current(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod, "open_bus", lambda n: 99)
    monkeypatch.setattr(mod.os, "close", lambda fd: None)
    monkeypatch.setattr(mod, "sample", lambda fd: [(i, 12.0, 31.0) for i in range(6)])
    assert mod.find_bus(3) == (None, None) and mod.find_bus(3, known=True) == (3, 99)


def test_systemd_hears_from_the_watchdog(monkeypatch, tmp_path):
    mod = load()
    with mod.socket.socket(mod.socket.AF_UNIX, mod.socket.SOCK_DGRAM) as s:
        s.bind(str(tmp_path / "n"))
        s.settimeout(2)
        monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "n"))
        mod.tell_systemd("WATCHDOG=1")
        assert s.recv(99) == b"WATCHDOG=1"


@pytest.mark.parametrize("amps,expected", [
    ((8.33,) * 6, []),                              # 600 W, shared evenly
    ((9.3, 8, 8, 8, 8, 8), ["told 2", "poweroff"]),
    ((9, 3, 4, 3.5, 3, 4), ["told 1"]),             # warns, but never shuts down by itself
    ((4, 1, 1, 1, 1, 1), ["told 1"]),
])
def test_scenarios(run, amps, expected):
    assert [e for _, e in only(run(lambda t: amps, 41), *ALERTS)] == expected


@pytest.mark.parametrize("spread,expected", [(1, ["told 1"]), (2, ["told 1"]), (2.5, []), ("x", [])])
def test_maximum_difference_is_adjustable(run, spread, expected):
    events = run(lambda t: (5, 3, 4, 4, 4, 4), 20, spread=spread)
    assert [e for _, e in only(events, *ALERTS)] == expected


@pytest.mark.parametrize("args,gtk,kdialog,installed", [
    ([], True, False, "--watch"), ([], False, True, "--watch --no-window"), ([], False, False, None),
    (["--no-tray"], True, True, "--watch --no-window"), (["--no-tray"], True, False, None),
    (["--headless"], True, False, "--watch --no-window")])
def test_installer_needs_a_way_to_show_alerts(tmp_path, args, gtk, kdialog, installed):
    """Runs install.sh with a PATH that holds nothing but harmless commands and stand-ins."""
    tools, home, log = tmp_path / "bin", tmp_path / "home", tmp_path / "log"
    tools.mkdir()
    home.mkdir()
    for name in ("bash", "sed", "install", "dirname", "id", "env"):
        (tools / name).symlink_to(shutil.which(name))
    python = f'case "$2" in *GtkLayerShell*) exit {0 if gtk else 1};; esac; echo 3'
    for name, code in {"systemctl": f'echo "$*" >> {log}', "sleep": "", "notify-send": "", "python3": python,
                       **({"kdialog": ""} if kdialog else {})}.items():
        (tools / name).write_text(f"#!{shutil.which('bash')}\n{code}\n")
        (tools / name).chmod(0o755)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "install.sh")
    r = subprocess.run([str(tools / "bash"), script, *args], env={"PATH": str(tools), "HOME": str(home)},
                       capture_output=True, text=True, timeout=30)
    if installed is None:
        assert r.returncode == 1 and "--headless" in r.stderr
        assert not list(home.iterdir()) and not log.exists()        # nothing copied or restarted
    else:
        unit = (home / ".config/systemd/user/astral-pins.service").read_text()
        assert r.returncode == 0 and f"/astral-pins {installed}\n" in unit, r.stderr
