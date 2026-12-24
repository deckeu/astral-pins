"""Runs the Linux watchdog loop on a simulated clock. Nothing is shown or shut down."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import sys

import pytest

if sys.platform == "win32":
    pytest.skip("Linux only", allow_module_level=True)

HOT, COOL = (9.8, 2, 2, 2, 2, 2), (3,) * 6


class Done(Exception):
    pass


def load():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "astral-pins")
    loader = importlib.machinery.SourceFileLoader("astral_pins_linux", path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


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
def run(monkeypatch, tmp_path):
    mod = load()

    def simulate(current, seconds, ms=1000, answer_at=None, spread=3):
        """current(t) -> amps, or None for a failed read. Returns [(second, event)]."""
        clock, events = [0.0], []
        (tmp_path / "watch.json").write_text(json.dumps({"interval_ms": ms, "max_spread_a": spread}))

        class Dialog:
            returncode = 1                          # "Ignore"

            def poll(self):
                return 1 if answer_at is not None and clock[0] >= answer_at else None

            def terminate(self):
                pass

        def sleep(s):
            clock[0] += s
            if clock[0] > seconds:
                raise Done

        def sample(fd):
            a = current(clock[0])
            if a is None:
                raise OSError("read failed")
            return [(i, 12.1, x) for i, x in enumerate(a)]

        def command(cmd, **kw):
            events.append((round(clock[0], 1), cmd[1] if cmd[0] == "systemctl" else None))
            return argparse.Namespace(returncode=0)
        monkeypatch.setattr(mod, "CONFIG", str(tmp_path / "watch.json"))
        monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(mod.time, "sleep", sleep)
        monkeypatch.setattr(mod, "find_bus", lambda b: (1, 99))
        monkeypatch.setattr(mod.os, "close", lambda fd: None)
        monkeypatch.setattr(mod, "sample", sample)
        monkeypatch.setattr(mod, "wireview_paths", lambda: [])
        monkeypatch.setattr(mod, "write_state", lambda *a, **k: None)
        monkeypatch.setattr(mod.subprocess, "run", command)
        monkeypatch.setattr(mod, "show_dialog", lambda level, why, t: (
            events.append((round(clock[0], 1), f"alert {level}")), Dialog())[1])
        try:
            mod.watch(argparse.Namespace(test_alert=False, bus=None, interval=None))
        except Done:
            pass
        return [e for e in events if e[1]]
    return simulate


@pytest.mark.parametrize("ms", [16, 100, 500, 1000, 2000])
def test_unanswered_alert_shuts_down_after_30s(run, ms):
    (t1, a1), (t2, a2) = run(lambda t: HOT, 60, ms)
    assert (a1, a2) == ("alert 2", "poweroff") and t1 <= 4 and 29.9 <= t2 - t1 <= 32


def test_short_spike_is_ignored(run):
    assert run(lambda t: HOT if 5 <= t < 6.5 else COOL, 60, 100) == []


def test_old_alert_does_not_shut_down_on_one_bad_reading(run):
    events = run(lambda t: HOT if t < 5 or 300 <= t < 301 else COOL, 400)
    assert events == [(2.0, "alert 2")]


def test_later_problem_gets_a_fresh_countdown(run):
    events = run(lambda t: HOT if t < 5 or t >= 300 else COOL, 400)
    assert events == [(2.0, "alert 2"), (332.0, "poweroff")]


def test_ignore_keeps_quiet_for_five_minutes(run):
    events = run(lambda t: HOT, 330, answer_at=10)
    assert [e for _, e in events][:2] == ["alert 2", "alert 2"] and events[1][0] >= 310


def test_failed_read_does_not_cancel_the_countdown(run):
    events = run(lambda t: None if t == 15 else HOT, 60)
    assert [e for _, e in events] == ["alert 2", "poweroff"] and events[1][0] <= 34


@pytest.mark.parametrize("amps,expected", [
    ((8.33,) * 6, []),                              # 600 W, shared evenly
    ((9.3, 8, 8, 8, 8, 8), ["alert 2", "poweroff"]),
    ((9, 3, 4, 3.5, 3, 4), ["alert 1"]),            # warns, but never shuts down by itself
    ((4, 1, 1, 1, 1, 1), ["alert 1"]),
])
def test_scenarios(run, amps, expected):
    assert [e for _, e in run(lambda t: amps, 120)] == expected


@pytest.mark.parametrize("spread,expected", [(1, ["alert 1"]), (2, ["alert 1"]), (2.5, []), ("x", [])])
def test_maximum_difference_is_adjustable(run, spread, expected):
    events = run(lambda t: (5, 3, 4, 4, 4, 4), 20, spread=spread)
    assert [e for _, e in events] == expected
