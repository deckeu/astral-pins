"""Tests of the alarm rules, which both systems share. Nothing is ever turned off."""
import os
import random
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import astral_core as core  # noqa: E402
import astral_hw as hw  # noqa: E402
from test_windows import app, pins, run, tray  # noqa: E402,F401  (app and tray are fixtures)


def test_it_is_repeated_while_the_problem_lasts():
    assert run(core.Alarm(), [2] * 55) == [(2, "show"), (32, "shutdown"), (42, "shutdown"),
                                           (52, "shutdown")]


def test_a_fault_that_moves_between_pins_does_not_move_the_deadline():
    events = run(core.Alarm(), [str(t % 6) for t in range(33)])
    assert events[0] == (2, "show") and [t for t, e in events if e == "shutdown"] == [32]


def test_missing_readings_are_no_recovery():
    a = core.Alarm()
    run(a, [2] * 3 + [None] * 27 + [0])
    assert a.seconds_left(30) == 2                  # one good reading isn't an all-clear
    assert run(a, [0] * 9, 31) == [] and a.deadline is not None
    assert run(a, [0], 40) == [(40, "ended")] and a.deadline is None


def test_new_fault_does_not_inherit_an_old_deadline(monkeypatch):
    late = [2] * 4 + [0] + [None] * 55 + ["2"] * 34
    monkeypatch.setattr(core, "LOST_SHUTS_DOWN", False)
    assert run(core.Alarm(), late) == [(2, "show"), (62, "ended"), (63, "show"), (93, "shutdown")]
    late[4] = 2                                     # lost while critical: the same
    assert run(core.Alarm(), late) == [(2, "show"), (62, "ended"), (63, "show"), (93, "shutdown")]


def test_sensor_lost_before_it_had_recovered_counts_as_critical():
    events = run(core.Alarm(), [2] * 4 + [0] + [None] * 55 + ["2"] * 34)
    assert events[:2] == [(2, "show"), (32, "shutdown")]
    assert events[-3:] == [(62, "ended"), (63, "show"), (93, "shutdown")]


def test_fine_sensor_with_gaps_neither_shuts_down_nor_hurries_a_new_fault():
    gaps = [2] * 4 + [None if t % 5 == 0 else 0 for t in range(4, 100)]
    assert run(core.Alarm(), gaps) == [(2, "show")]
    assert run(core.Alarm(), gaps + [2] * 34) == [(2, "show"), (102, "ended"), (103, "show"),
                                                  (133, "shutdown")]


@pytest.mark.parametrize("spike", [None, 6, 13, 14, 20, 31, 32, 33, 45])
@pytest.mark.parametrize("last", [0, 2])
def test_spike_of_one_sensor_does_not_end_the_alert_of_a_lost_one(spike, last):
    levels = [{"a": 2 if t < 4 else last if t == 4 else None, "w": 2 if t == spike else 0}
              for t in range(55)]
    assert [t for t, e in run(core.Alarm(), levels) if e == "shutdown"] == [32, 42, 52]
    assert "ended" not in [e for _, e in run(core.Alarm(), levels)]


def test_nothing_another_sensor_reads_ends_the_alert_of_a_lost_one():
    rnd = random.Random(2)
    for _ in range(3000):
        odds = rnd.choice([(8, 1, 1, 1), (1, 0, 8, 1), (3, 1, 3, 3), (30, 0, 1, 0)])
        w = rnd.choices([0, 1, "3", None], odds, k=55)
        lost_at = rnd.randrange(4, 12)
        levels = [{"a": 2 if t < 4 else 0 if t < lost_at else None, "w": w[t]} for t in range(55)]
        events = run(core.Alarm(), levels)
        assert [t for t, e in events if e == "shutdown"] == [32, 42, 52], (lost_at, w)


def test_one_spike_does_not_end_an_alert():
    a = core.Alarm()
    run(a, [2] * 4 + [0, None, 0, 0, None, 0, 0, 0, None, 0, 2, 0])
    assert a.shown == 2 and a.deadline == 32


def test_recovered_alert_is_closed_completely():
    a = core.Alarm()
    assert run(a, [2] * 4 + [0] * 12 + [2] * 33) == [(2, "show"), (14, "ended"), (18, "show"),
                                                     (48, "shutdown")]
    a = core.Alarm()
    run(a, ["1"] * 4 + [0] * 12 + ["2"] * 4)
    assert not a.answer_ignore(20, 1) and a.shown == 2 and not a.quiet_until    # the old window
    assert a.answer_ignore(20, 2) and run(a, ["1"] * 3, 21) == [(23, "show")]


def test_readings_far_apart_are_not_a_lasting_problem():
    assert run(core.Alarm(), [2, None, None] * 40) == []


def test_a_gap_starts_the_recovery_again():
    a = core.Alarm()
    run(a, [2] * 5 + [0] * 8 + [None] + [0] * 8)
    assert a.deadline is not None


def test_sensor_lost_while_critical(monkeypatch):
    levels = [2] * 5 + [None] * 36
    assert run(core.Alarm(), levels) == [(2, "show"), (32, "shutdown")]
    monkeypatch.setattr(core, "LOST_SHUTS_DOWN", False)
    assert run(core.Alarm(), levels) == [(2, "show")]


def test_sensor_lost_while_fine_or_warning_does_nothing():
    assert run(core.Alarm(), [0] * 5 + [None] * 100) == []
    assert run(core.Alarm(), [1] * 5 + [None] * 100) == [(2, "show")]
    assert run(core.Alarm(), [2, 2] + [None] * 100) == []       # hadn't lasted long enough


def test_one_sensor_does_not_clear_the_other():
    lost = [{"a": 2, "b": 0}] * 5 + [{"a": None, "b": 0}] * 30
    assert run(core.Alarm(), lost)[-1] == (32, "shutdown")
    a = core.Alarm()
    run(a, [{"a": 2, "b": 0}] * 5 + [{"b": 0}] * 20)            # nothing new from a
    assert a.deadline is not None


def test_a_reading_is_counted_once():
    a = core.Alarm()
    assert run(a, [{"b": 2}] + [{}] * 60) == [] and a.level == 0


def test_ignore_covers_only_what_the_user_saw():
    a = core.Alarm()
    assert run(a, ["1"] * 28 + ["14"]) == [(2, "show"), (28, "show")]
    a.answer_ignore(28, 1)                          # pressed while pin 4 was being added
    assert run(a, ["14"] * 34, 29) == [(31, "show"), (61, "shutdown")]
    a = core.Alarm()
    run(a, ["14"] * 5)
    a.answer_ignore(5, a.rev)
    assert run(a, ["14"] * 200, 6) == []


def test_ignored_warning_silences_other_warnings():
    a = core.Alarm()
    run(a, [1] * 5)
    a.answer_ignore(5)
    assert not any(a.step({"s": {f"pin {t % 6}": 1}}, t) for t in range(6, 200))


@pytest.mark.parametrize("ms", [100, 250, 500])
@pytest.mark.parametrize("over,expected", [(.2, 0), (.6, 1)])
def test_swinging_current_only_warns(ms, over, expected):
    a, events = core.Alarm(), []
    for i in range(120_000 // ms):
        t = i * ms / 1000
        events.append(a.step({"s": {"pin 1": 2} if t % 2 < 2 * over else {}}, t))
    assert [e for e in events if e] == ["show"] * expected and a.deadline is None
    assert bool(a.swinging()) == bool(expected)


def test_time_without_readings_is_not_time_over_the_limit():
    s = core.SensorState()
    for t in range(0, 60, 3):
        s.add({"pin 1": 2}, {"pin 1": 2}, t)
        s.missed(t + 1)
        assert not s.swings


def test_random_readings_never_break_the_rules():
    rnd = random.Random(1)
    for _ in range(1500):
        a, good, hot, pause = core.Alarm(), 0, 0, False
        phases = [rnd.choice(["1", "2", "12", 0, 0, 1, None]) for _ in range(12)]
        for t in range(150):
            x = phases[t // 13] if rnd.random() < .8 else rnd.choice(phases)
            before = a.deadline
            did = [e for _, e in run(a, [x], t)]
            good = good + 1 if x in (0, 1) else 0
            if before is not None:                  # the deadline never moves, it only ends
                pause = pause or isinstance(x, str) and t - hot >= core.CALM_RESET_S
                assert a.deadline == before or a.deadline is None and (good > core.CALM_RESET_S or pause)
            else:
                pause = False
            hot = t if isinstance(x, str) else hot
            if "shutdown" in did:
                assert before is not None and t >= before and x not in (0, 1)


def test_wireview_keeps_the_users_interval_and_the_astral_is_read_faster(app, monkeypatch):  # noqa: F811
    mod, _ = app
    clock, reads, shown = [0.0], {"a": 0, "w": 0}, []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    def device(key):
        class Dev:
            model = key

            def read(self):
                reads[key] += 1
                return {"pins": pins(*(3,) * 6)}
        return Dev
    m = mod.Monitor({"astral": hw.Link("a", device("a"), 1, every_s=.2),
                     "wireview": hw.Link("w", device("w"), 1)}, dry_run=True)
    m.set_interval(2000)
    m.updated.connect(shown.append)
    for i in range(80):                             # 20 s
        clock[0] = i * core.PROTECT_S
        m.tick()
    assert reads == {"a": 80, "w": 10} and len(shown) == 10


@pytest.mark.parametrize("result", ["refused", "missing", "hangs", "undecodable", "works"])
def test_failure_to_turn_off_is_told_once_and_can_be_repeated(app, monkeypatch, result):  # noqa: F811
    mod, _ = app
    calls, told = [], []

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    def command(cmd, **kw):
        calls.append(cmd)
        assert kw["timeout"] == 10
        if result == "missing":
            raise FileNotFoundError("not there")
        if result == "hangs":
            raise subprocess.TimeoutExpired(cmd, 10)
        if result == "undecodable":
            raise UnicodeDecodeError("cp850", b"x", 0, 1, "bad")
        return subprocess.CompletedProcess(cmd, 5 if result == "refused" else 0, "", "")
    monkeypatch.setattr(mod, "WINDOWS", True)
    monkeypatch.setattr(mod.subprocess, "run", command)
    m = mod.Monitor({})
    m.notice.connect(told.append, mod.Qt.DirectConnection)
    for _ in range(3):
        m.shutdown("test")
        assert m.turning_off.acquire(timeout=5)     # until the thread has ended
        m.turning_off.release()
    assert len(calls) == 3
    monkeypatch.setattr(mod.threading.Thread, "start", no_thread)
    m.shutdown("test")
    assert len(calls) == 4 and not m.turning_off.locked()
    assert len(told) == (result != "works") and bool(m.problem) == (result != "works")


def test_closed_critical_alert_comes_back(app, tray, monkeypatch):  # noqa: F811
    left = [20.0]
    monkeypatch.setattr(tray.monitor, "seconds_left", lambda: left[0])
    tray.on_alert({"level": 2, "rev": 1, "why": ["hot"], "readings": {}})
    tray.dialog.reject()
    assert tray.dialog is None and tray.alarmed()
    tray.reopen_alert()
    assert "hot" in tray.dialog.text.text()
    tray.dialog.reject()
    left[0] = None
    tray.reopen_alert()
    assert tray.dialog is None


def test_window_of_an_alert_that_is_over(app, tray):  # noqa: F811
    info = {"level": 2, "rev": 1, "why": ["hot"], "readings": {}}
    tray.on_alert(info)
    tray.monitor.ended.emit()
    d = tray.dialog
    assert "stopped" in d.countdown.text() and d.ignore.text() == "Close"
    tray.on_alert({**info, "rev": 2, "why": ["again"]})
    assert tray.dialog is d and "again" in d.text.text() and d.ignore.text().startswith("Ignore")
    tray.monitor.ended.emit()
    d.reject()
    tray.reopen_alert()
    assert tray.dialog is None
