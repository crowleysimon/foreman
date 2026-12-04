"""Shared fixture helpers for foreman tests."""
from __future__ import annotations

import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import appstate
from bundle import write_bundle

# A tiny valid PNG: 1x1, transparent. Enough for "the file is a real image".
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000d49444154789c626001000000ffff030000060005"
    "57bfabd40000000049454e44ae426082"
)


def sample_meta(**over) -> dict:
    meta = {
        "app": "podcasts",
        "build_sha": "dc4d95a",
        "device": "emulator-5554",
        "source": "human",
        "started": "2026-09-30T10:00:00Z",
        "duration_s": 240.0,
        "schema": 1,
    }
    meta.update(over)
    return meta


def sample_shots(n: int = 3) -> list[tuple[str, bytes, str]]:
    """(filename, png bytes, route) in capture order.

    Routes are taken in order from the front of the list, so sample_shots(3)
    is Home, NowPlaying, Search. Indexing at `i` instead of `i - 1` would make
    the first shot NowPlaying and silently contradict every fixture that names
    0001-home.png.
    """
    routes = ["Home", "NowPlaying", "Search", "Settings", "Stats"]
    return [
        (f"{i:04d}-{routes[(i - 1) % len(routes)].lower()}.png",
         PNG_1PX,
         routes[(i - 1) % len(routes)])
        for i in range(1, n + 1)
    ]


def sample_keys() -> list[dict]:
    return [
        {"t": 0.5, "keyCode": 20, "repeatCount": 0, "route": "Home"},
        {"t": 0.9, "keyCode": 23, "repeatCount": 0, "route": "Home"},
        {"t": 1.4, "keyCode": 23, "repeatCount": 1, "route": "NowPlaying"},
    ]


def build_sample(root: Path, **over) -> Path:
    meta = sample_meta(**over)
    return write_bundle(
        root,
        meta,
        shots=sample_shots(),
        keys=sample_keys(),
        routes=["Home", "NowPlaying", "Search", "Settings", "Stats"],
        logcat=b"--------- beginning of main\n09-30 10:00:01 I/ActivityManager: start\n",
    )


def write_bundle_at(root: Path, shots=None, keys=None, routes=None, logcat=b"x\n", **over):
    """Build a bundle at `root` from parts, defaulting to the sample."""
    from bundle import write_bundle

    if routes is None:
        routes = ["Home", "NowPlaying", "Search", "Settings", "Stats"]
    if keys is None:
        # The sample keys are written for the default route map. A caller that
        # supplies a smaller map must not inherit key events for routes it
        # never wrote, or read_bundle raises "route not in route-map".
        keys = [k for k in sample_keys() if k["route"] in set(routes)]
    return write_bundle(
        root,
        sample_meta(**over),
        shots=sample_shots() if shots is None else shots,
        keys=keys,
        routes=routes,
        logcat=logcat,
    )


class LiveServerTestCase(unittest.TestCase):
    """Boots the real request handler on an ephemeral port per test class."""

    @classmethod
    def setUpClass(cls):
        import server

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.ForemanRequestHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()
