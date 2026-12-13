#!/usr/bin/env python3
"""Phone-width screenshot through Chrome's DevTools protocol (standard library only).

    python3 tests/phone_shot.py CHROME URL OUT.png [width] [height] [max-height]

Headless Chrome on a Mac won't make a window narrower than about 500 px, so this starts Chrome with a debugging
port, sets a 390 px phone screen with Emulation.setDeviceMetricsOverride, opens URL and saves a full-page screenshot.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request


class WS:
    """Just enough of a WebSocket client for DevTools: text frames, client masking, no extensions."""

    def __init__(self, url: str):
        rest = url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.split(":")
        self.s = socket.create_connection((host, int(port)), timeout=120)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        self.buf = buf.split(b"\r\n\r\n", 1)[1]
        self.n = 0

    def _read(self, k: int) -> bytes:
        while len(self.buf) < k:
            chunk = self.s.recv(1 << 20)
            if not chunk:
                raise ConnectionError("DevTools closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:k], self.buf[k:]
        return out

    def send(self, method: str, **params) -> int:
        self.n += 1
        data = json.dumps({"id": self.n, "method": method, "params": params}).encode()
        head = bytes([0x81])
        ln = len(data)
        head += bytes([0x80 | ln]) if ln < 126 else (bytes([0x80 | 126]) + struct.pack(">H", ln) if ln < 65536
                                                    else bytes([0x80 | 127]) + struct.pack(">Q", ln))
        mask = os.urandom(4)
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        return self.n

    def recv(self) -> dict:
        msg = b""
        while True:
            b1, b2 = self._read(2)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            msg += self._read(ln)
            if b1 & 0x80:
                return json.loads(msg.decode("utf-8", "replace"))

    def call(self, method: str, **params) -> dict:
        i = self.send(method, **params)
        while True:
            m = self.recv()
            if m.get("id") == i:
                return m.get("result") or {}


def main() -> int:
    chrome, url, out = sys.argv[1:4]
    w = int(sys.argv[4]) if len(sys.argv) > 4 else 390
    h = int(sys.argv[5]) if len(sys.argv) > 5 else 844
    maxh = int(sys.argv[6]) if len(sys.argv) > 6 else 1800
    port = 9300 + os.getpid() % 500
    prof = tempfile.mkdtemp(prefix="sr-phone-")
    p = subprocess.Popen([chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                          f"--user-data-dir={prof}", f"--remote-debugging-port={port}", "--hide-scrollbars", "about:blank"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = None
        for _ in range(60):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2))
                ws_url = next(t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page")
                break
            except (OSError, StopIteration, ValueError):
                time.sleep(0.25)
        if not ws_url:
            print("phone_shot: Chrome's debugging port didn't answer")
            return 1
        ws = WS(ws_url)
        ws.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=2, mobile=True)
        ws.call("Emulation.setTouchEmulationEnabled", enabled=True)
        ws.call("Page.enable")
        ws.call("Page.navigate", url=url)
        time.sleep(6)
        size = ws.call("Runtime.evaluate", expression="JSON.stringify([document.documentElement.scrollWidth, document.documentElement.scrollHeight])",
                       returnByValue=True)
        sw, sh = json.loads(size.get("result", {}).get("value", "[0,0]"))
        shot = ws.call("Page.captureScreenshot", format="png", captureBeyondViewport=True,
                       clip={"x": 0, "y": 0, "width": w, "height": min(max(h, sh), maxh), "scale": 1})
        open(out, "wb").write(base64.b64decode(shot["data"]))
        print(f"{out}: page {sw}x{sh} css px at width {w}{' (WIDER THAN THE SCREEN)' if sw > w else ''}")
        return 0
    finally:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


if __name__ == "__main__":
    sys.exit(main())
