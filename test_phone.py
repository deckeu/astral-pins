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
