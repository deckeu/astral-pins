"""Tests for the phone server. Run: python -m pytest test_phone.py"""
import http.client
import json
import os
import socket
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import astral_phone as ph  # noqa: E402

PINS = [(i, 12.0, 2.0) for i in range(6)]


@pytest.fixture
def server():
    s = ph.PhoneServer(lambda: [ph.public_source("astral", {"pins": PINS, "level": 1, "bus": 3}, .2)],
                       {"code": "01234567", "id": "ab" * 8}, 8.5, 9.5, port=0, log=lambda *a: None)
    s.start()
    yield s
    s.close()


def get(s, code="01234567", path="/v1/state", conn=None):
    c = conn or http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
    c.request("GET", path, headers={"Authorization": f"Bearer {code}"} if code else {})
    r = c.getresponse()
    return r.status, json.loads(r.read())


def test_state(server):
    status, d = get(server)
    src = d["sources"][0]
    assert status == 200 and (d["v"], d["limit_a"]) == (1, 9.5)
    assert src["pins"][5] == [5, 12.0, 2.0] and src["level"] == 1
    assert src["total_w"] == 144 and src["total_a"] == 12 and "bus" not in src


def test_connection_is_reused(server):
    c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    assert [get(server, conn=c)[0] for _ in range(3)] == [200] * 3


def test_replies_are_not_delayed(server):
    c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    get(server, conn=c)
    t = time.monotonic()
    for _ in range(20):
        get(server, conn=c)
    assert (time.monotonic() - t) / 20 < 0.02


def test_code_is_required_and_guessing_is_blocked(server):
    assert get(server, code=None)[0] == 401
    assert [get(server, code=f"{i:08d}")[0] for i in range(5)] == [401] * 4 + [429]
    assert get(server)[0] == 429                    # even the right code has to wait
    server.wrong = {ip: (n, t - ph.BLOCK_S) for ip, (n, t) in server.wrong.items()}
    assert get(server)[0] == 200


def test_nothing_but_reading(server):
    assert get(server, path="/v1/shutdown")[0] == 404
    c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    c.request("POST", "/v1/state", headers={"Authorization": "Bearer 01234567"})
    assert c.getresponse().status == 501


def test_discovery(server):
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.settimeout(3)
    u.sendto(b"something else", ("127.0.0.1", server.port))
    u.sendto(ph.PROBE, ("127.0.0.1", server.port))
    d = json.loads(u.recv(500))
    assert d["port"] == server.port and d["name"] and d["id"] == "ab" * 8 and "01234567" not in str(d)


def test_only_local_addresses():
    assert all(map(ph.is_local, ("192.168.1.5", "10.0.0.2", "172.16.3.4", "127.0.0.1")))
    assert not any(map(ph.is_local, ("8.8.8.8", "100.64.0.1", "0.0.0.0", "x")))


def test_idle_connections_run_out(server):
    socks = [socket.create_connection(("127.0.0.1", server.port)) for _ in range(ph.MAX_CLIENTS + 5)]
    time.sleep(.3)
    with pytest.raises((OSError, http.client.HTTPException)):
        get(server)
    for s in socks:
        s.close()
    time.sleep(.3)
    assert get(server)[0] == 200


def test_linux_state_files(tmp_path, monkeypatch):
    files = {k: str(tmp_path / k) for k in ("astral", "wireview")}
    monkeypatch.setattr(ph, "STATE_FILES", files)
    assert [s["key"] for s in ph.linux_sources()] == ["astral"] and ph.linux_sources()[0]["error"]
    for k in files:
        (tmp_path / k).write_text(json.dumps({"pins": PINS, "level": 0, "ts": time.time() - 9}))
    s = ph.linux_sources()
    assert [x["key"] for x in s] == ["astral", "wireview"] and 8.9 <= s[0]["age"] <= 10


def test_code_file(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "CONFIG", str(tmp_path / "a" / "phone.json"))
    old = ph.load_config()
    assert len(old["code"]) == 8 and ph.load_config() == old
    new = ph.load_config(renew_code=True)
    assert new["code"] != old["code"] and new["id"] == old["id"] and ph.load_config() == new
    if os.name != "nt":
        assert os.stat(ph.CONFIG).st_mode & 0o777 == 0o600


# ------------------------------------------------------------------ updates ---
def answer(monkeypatch, body):
    class R:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, n): return body
    monkeypatch.setattr(ph.urllib.request, "urlopen", lambda req, timeout: R())


@pytest.mark.parametrize("tag,new", [("v1.3.1", "1.3.1"), ("v1.10.0", "1.10.0"), ("2.0.0", "2.0.0"),
                                     ("v1.3.0", None), ("v1.2.9", None)])
def test_newer_version(monkeypatch, tag, new):
    answer(monkeypatch, json.dumps({"tag_name": tag}).encode())
    assert ph.newer_version("1.3.0") == new


@pytest.mark.parametrize("body", [b"", b"<html>", b"[]", b"{}", b'{"tag_name": 5}',
                                  b'{"tag_name": "v9.9.9; rm"}', b'{"tag_name": "nightly"}'])
def test_strange_answers_are_no_update(monkeypatch, body):
    answer(monkeypatch, body)
    with pytest.raises(ValueError):
        ph.newer_version("1.3.0")


def test_checks_daily_retries_hourly_and_can_be_off(monkeypatch):
    clock, asked, found, on = [1e9], [], [], [True]

    class Stop(Exception):
        pass

    def sleep(s):
        clock[0] += s
        on[0] = not 3 * 86400 < clock[0] - 1e9 < 5 * 86400
        if clock[0] > 1e9 + 7 * 86400:
            raise Stop

    def newer(current):
        asked.append((clock[0] - 1e9) / 3600)
        if len(asked) < 3:
            raise OSError("offline")
        return "9.0.0"
    monkeypatch.setattr(ph.time, "time", lambda: clock[0])
    monkeypatch.setattr(ph, "newer_version", newer)
    with pytest.raises(Stop):
        ph.watch_updates("1.3.0", lambda: on[0], found.append, lambda s: None, sleep=sleep)
    assert [round(b - a) for a, b in zip(asked, asked[1:])][:3] == [1, 1, 24]
    assert not [h for h in asked if 73 < h < 119] and 6 <= len(asked) <= 8


def test_all_parts_have_the_same_version_and_update_code():
    here = os.path.dirname(os.path.abspath(__file__))
    text = {f: open(os.path.join(here, f), encoding="utf-8").read() for f in
            ("astral-pins", "astral-pins-tray", "astral_phone.py", "android/app/build.gradle",
             "CHANGELOG.md", "windows/astral_core.py")}
    v = ph.__version__
    assert all(f'__version__ = "{v}"' in text[f] for f in
               ("astral-pins", "astral-pins-tray", "astral_phone.py", "windows/astral_core.py"))
    assert f'versionName = "{v}"' in text["android/app/build.gradle"]
    assert f"## {v} " in text["CHANGELOG.md"]
    a, b = (text[f][text[f].index("# --- updates"):text[f].index("# --- end of updates")]
            for f in ("astral-pins-tray", "astral_phone.py"))
    assert a == b


def release(monkeypatch, data, digest=None, name="astral-pins-9.0.0-linux.tar.gz"):
    import hashlib
    import io
    asked = []
    info = {"assets": [{"name": name, "browser_download_url": "https://evil.example/x",
                        "digest": digest or "sha256:" + hashlib.sha256(data).hexdigest()}]}

    def urlopen(req, timeout):
        asked.append(req.full_url)
        body = json.dumps(info).encode() if "api.github.com" in req.full_url else data
        r = io.BytesIO(body)
        r.headers = {"Content-Length": str(len(body))}
        return r
    monkeypatch.setattr(ph.urllib.request, "urlopen", urlopen)
    return asked


def test_download_is_checked(monkeypatch, tmp_path):
    data, percent = b"x" * 700_000, []
    asked = release(monkeypatch, data)
    path = ph.download_update("9.0.0", "linux.tar.gz", str(tmp_path), percent.append)
    assert open(path, "rb").read() == data and percent == sorted(percent) and percent[-1] == 100
    assert all(u.startswith(("https://api.github.com/repos/deckeu/astral-pins/",
                             "https://github.com/deckeu/astral-pins/")) for u in asked)


@pytest.mark.parametrize("kw", [{"digest": "sha256:" + "0" * 64}, {"digest": "md5:1"},
                                {"name": "other.zip"}])
def test_damaged_or_unknown_download_is_refused(monkeypatch, tmp_path, kw):
    release(monkeypatch, b"data", **kw)
    with pytest.raises(ValueError):
        ph.download_update("9.0.0", "linux.tar.gz", str(tmp_path))
    assert not list(tmp_path.iterdir())


def test_endless_download_is_stopped(monkeypatch, tmp_path):
    release(monkeypatch, b"x" * 1_000_000)
    monkeypatch.setattr(ph, "MAX_DOWNLOAD", 500_000)
    with pytest.raises(ValueError):
        ph.download_update("9.0.0", "linux.tar.gz", str(tmp_path))
