#!/usr/bin/env python3
"""Shares the astral-pins readings with the Android app on the local network.

Used on both systems: Linux runs this file as the astral-pins-phone service, the
Windows program imports it. It only hands out readings; no request can change
anything on the PC. Clients must be on a local network and send the pairing code.

  UDP 47125   "astral-pins?" -> {"astral_pins": 1, "id": ..., "name": PC name, "port": 47125}
  TCP 47125   GET /v1/state with "Authorization: Bearer CODE" -> readings as JSON

Usage:  astral-pins-phone              # serve (what the systemd user service runs)
        astral-pins-phone --code       # print the pairing code
        astral-pins-phone --new-code   # replace it; paired phones must pair again
"""
import argparse
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 47125
PROBE = b"astral-pins?"
MAX_WRONG, BLOCK_S = 5, 60          # wrong codes per address before it has to wait
MAX_CLIENTS = 16
MIN_MS, MAX_MS, DEFAULT_MS = 100, 2000, 1000     # measuring interval
__version__ = "1.4.0"

# --- updates (the same code in astral_phone.py and astral-pins-tray)
RELEASES = "https://github.com/deckeu/astral-pins/releases/latest"
DOWNLOAD = "https://github.com/deckeu/astral-pins/releases/download"
API = "https://api.github.com/repos/deckeu/astral-pins/releases"
MAX_DOWNLOAD = 300 << 20


def ask_github(url):
    req = urllib.request.Request(url, headers={"User-Agent": "astral-pins",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read(1 << 20))


def newer_version(current):
    """The number of the newest release if it is newer than current, else None.

    Raises OSError or ValueError if it can't be found out."""
    d = ask_github(API + "/latest")
    tag = d.get("tag_name") if isinstance(d, dict) else None
    m = re.fullmatch(r"v?([0-9]{1,4}(?:\.[0-9]{1,4}){2})", tag if isinstance(tag, str) else "")
    if not m:
        raise ValueError("no version number in the answer")
    new, old = (tuple(map(int, v.split("."))) for v in (m[1], current))
    return m[1] if new > old else None


def watch_updates(current, enabled, found, log, first_s=30, sleep=time.sleep):
    """Thread: asks once a day while enabled() and calls found(version or None)."""
    sleep(first_s)
    last = None
    while True:
        if enabled() and (last is None or time.time() - last >= 86400):
            try:
                found(newer_version(current))
                last = time.time()
            except (OSError, ValueError, http.client.HTTPException) as e:
                log(f"update check failed, trying again in an hour: {e}")
        sleep(3600)


def download_update(version, suffix, folder, progress=lambda percent: None):
    """Downloads one file of a release and compares it with GitHub's checksum; returns its path.

    Raises OSError or ValueError; a file that doesn't match is deleted."""
    name = f"astral-pins-{version}-{suffix}"
    rel = ask_github(f"{API}/tags/v{version}")
    assets = rel.get("assets") if isinstance(rel, dict) else None
    digest = next((a.get("digest") for a in assets or [] if a.get("name") == name), None)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest or ""):
        raise ValueError(f"GitHub names no checksum for {name}")
    path, seen, n = os.path.join(folder, name), hashlib.sha256(), 0
    req = urllib.request.Request(f"{DOWNLOAD}/v{version}/{name}",
                                 headers={"User-Agent": "astral-pins"})
    with urllib.request.urlopen(req, timeout=30) as r, open(path, "wb") as f:
        size = int(r.headers.get("Content-Length") or 0)
        while block := r.read(1 << 18):
            n += len(block)
            if n > MAX_DOWNLOAD:
                raise ValueError(f"{name} is too large")
            seen.update(block)
            f.write(block)
            progress(min(100, n * 100 // size) if size else 0)
    if "sha256:" + seen.hexdigest() != digest:
        os.remove(path)
        raise ValueError(f"{name} is damaged: its checksum is wrong")
    return path


# --- end of updates


def valid_ms(ms):
    """The measuring interval within its limits; the default if it isn't a number."""
    return max(MIN_MS, min(MAX_MS, ms)) if type(ms) is int else DEFAULT_MS


def interval_note(ms):
    """Advice for the settings: (is it a warning, text)."""
    if ms < 500:
        return False, ("More detail for a WireView. The card's own sensor has a new value only "
                       "twice a second, so it gains nothing below 500 ms.")
    if ms > 1000:
        return True, "Saves a little CPU time, but alerts come later."
    return False, "No noticeable effect on performance."


FIELDS = ("pins", "level", "total_w", "total_a", "temps", "faults", "psu_cap_w", "error")
TITLES = {"astral": "GPU sensor", "wireview": "WireView"}


def new_code():
    return f"{secrets.randbelow(10 ** 8):08d}"


def valid_config(d):
    """{"code", "id"}: the pairing code, and a random id by which a paired phone finds
    this PC again when its address changes. Keeps what is valid, creates the rest."""
    d = d if isinstance(d, dict) else {}
    code, pc_id = d.get("code"), d.get("id")
    if not (isinstance(code, str) and len(code) == 8 and code.isdecimal() and code.isascii()):
        code = new_code()
    if not (isinstance(pc_id, str) and len(pc_id) == 16 and pc_id.isalnum()):
        pc_id = secrets.token_hex(8)
    return {"code": code, "id": pc_id}


def is_local(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_loopback or a.is_link_local or (a.is_private and not a.is_unspecified)


def public_source(key, st, age):
    """The part of a device state that is sent to the phone."""
    out = {k: st[k] for k in FIELDS if st.get(k) is not None}
    if "pins" in out:
        out.setdefault("total_w", sum(v * a for _, v, a in out["pins"]))
        out.setdefault("total_a", sum(a for *_, a in out["pins"]))
    return {"key": key, "title": st.get("model") or TITLES[key], "age": round(max(0, age), 1),
            **out}


class PhoneServer:
    """read_sources() -> list of public_source() dicts; called from server threads."""

    def __init__(self, read_sources, config, warn_a, limit_a, port=PORT, log=print,
                 interval_ms=lambda: DEFAULT_MS):
        self.interval_ms = interval_ms
        self.read_sources, self.code, self.log = read_sources, config["code"], log
        self.meta = {"v": 1, "id": config["id"], "name": socket.gethostname(), "warn_a": warn_a, "limit_a": limit_a}
        self.wrong, self.seen, self.lock = {}, set(), threading.Lock()
        self.slots = threading.BoundedSemaphore(MAX_CLIENTS)
        outer = self

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            # On Windows this option would let two programs share the port.
            allow_reuse_address = os.name != "nt"

            def verify_request(self, request, addr):
                return is_local(addr[0])

            def process_request(self, request, addr):
                if outer.slots.acquire(blocking=False):
                    super().process_request(request, addr)
                else:
                    self.shutdown_request(request)

            def process_request_thread(self, request, addr):
                try:
                    super().process_request_thread(request, addr)
                finally:
                    outer.slots.release()

            def handle_error(self, request, addr):
                pass                                # a phone that went away mid-reply

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version, sys_version = "astral-pins", ""
            timeout = 15
            # Send each reply at once, in one piece. Otherwise it waits ~40 ms for an ACK.
            wbufsize, disable_nagle_algorithm = -1, True

            def do_GET(self):
                status, body = outer.answer(self.client_address[0], self.path,
                                            self.headers.get("Authorization", ""))
                data = json.dumps(body, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()

            def log_message(self, *a):
                pass

        self.http = Server(("0.0.0.0", port), Handler)
        self.port = self.http.server_address[1]
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.udp.bind(("0.0.0.0", self.port))
        except OSError:
            self.udp.close()
            self.http.server_close()
            raise
        self.threads = [threading.Thread(target=f, daemon=True, name=f"phone-{n}")
                        for n, f in (("http", self.http.serve_forever), ("find", self._find))]

    def start(self):
        for t in self.threads:
            t.start()
        self.log(f"phone access on, port {self.port}")

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.closing = True
        self.udp.close()
        self.log("phone access off")

    closing = False

    def answer(self, ip, path, auth):
        now = time.monotonic()
        with self.lock:
            self.wrong = {k: v for k, v in self.wrong.items() if now - v[1] < BLOCK_S}
            count = self.wrong.get(ip, (0, 0))[0]
            if count >= MAX_WRONG:
                return 429, {"error": "too many wrong codes"}
            if not hmac.compare_digest(auth.encode("utf-8", "replace"),
                                       f"Bearer {self.code}".encode()):
                self.wrong[ip] = (count + 1, now)
                return 401, {"error": "wrong code"}
            self.wrong.pop(ip, None)
            if ip not in self.seen:
                self.seen.add(ip)
                self.log(f"phone connected from {ip}")
        if path != "/v1/state":
            return 404, {"error": "not found"}
        return 200, {**self.meta, "interval_ms": self.interval_ms(), "sources": self.read_sources()}

    def _find(self):
        reply = json.dumps({"astral_pins": 1, "id": self.meta["id"],
                            "name": self.meta["name"], "port": self.port}).encode()
        while not self.closing:
            try:
                data, addr = self.udp.recvfrom(64)
                if data == PROBE and is_local(addr[0]):
                    self.udp.sendto(reply, addr)
            except OSError:                         # closed, or a client's port is gone
                time.sleep(0.05)


# ------------------------------------------------------------------ Linux ---
RUN_DIR = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
STATE_FILES = {"astral": os.path.join(RUN_DIR, "astral-pins.json"),
               "wireview": os.path.join(RUN_DIR, "wireview.json")}
CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                      "astral-pins", "phone.json")


def load_interval():
    """The watchdog's measuring interval, set in the tray popup."""
    try:
        with open(os.path.join(os.path.dirname(CONFIG), "watch.json")) as f:
            return valid_ms(json.load(f)["interval_ms"])
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_MS


def load_config(renew_code=False):
    try:
        with open(CONFIG) as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = None
    new = valid_config(old)
    if renew_code:
        new["code"] = new_code()
    if new != old:
        os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
        tmp = CONFIG + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(new, f)
        os.replace(tmp, CONFIG)
    return new


def linux_sources():
    """What the watchdog last published. The WireView is listed only if there is one."""
    out = []
    for key, path in STATE_FILES.items():
        try:
            with open(path) as f:
                st = json.load(f)
            age = time.time() - st["ts"]
        except (OSError, ValueError, KeyError, TypeError):
            st, age = {"error": "astral-pins.service is not running"}, 0
        if key == "astral":
            st.setdefault("model", "ROG Astral")
        elif "pins" not in st:
            continue
        out.append(public_source(key, st, age))
    return out


def main():
    ap = argparse.ArgumentParser(prog="astral-pins-phone", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--code", action="store_true", help="print the pairing code")
    ap.add_argument("--new-code", action="store_true", help="replace the pairing code")
    args = ap.parse_args()
    config = load_config(renew_code=args.new_code)
    code = config["code"]
    if args.code or args.new_code:
        print(f"{code[:4]} {code[4:]}")
        if args.new_code:
            print("Apply it with: systemctl --user try-restart astral-pins-phone")
        return
    try:
        server = PhoneServer(linux_sources, config, 8.8, 9.2, interval_ms=load_interval,
                             log=lambda *a: print(*a, flush=True))
    except OSError as e:
        sys.exit(f"can't listen on port {PORT}: {e}")
    server.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.close()


if __name__ == "__main__":
    main()
