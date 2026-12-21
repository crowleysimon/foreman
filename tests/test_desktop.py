"""Desktop launcher: probing, launch planning, server lifecycle, install."""
from __future__ import annotations

import contextlib
import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FOREMAN_STATUS = {
    "opencode": "up",
    "web": "",
    "max_concurrent": 1,
    "running": 0,
    "parked": 0,
    "states": {},
}


def _handler_for(payload: dict):
    body = json.dumps(payload).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path != "/api/status":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    return Handler


@contextlib.contextmanager
def status_server(payload: dict):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(payload))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        httpd.shutdown()
        httpd.server_close()


def unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ProbeTest(unittest.TestCase):
    def test_recognises_foreman_status_shape(self):
        import desktop

        with status_server(FOREMAN_STATUS) as port:
            self.assertTrue(desktop.is_foreman_running("127.0.0.1", port))

    def test_does_not_mistake_another_service_for_foreman(self):
        import desktop

        with status_server({"hello": "world"}) as port:
            self.assertFalse(desktop.is_foreman_running("127.0.0.1", port))

    def test_closed_port_is_not_foreman(self):
        import desktop

        port = unused_port()
        self.assertFalse(desktop.is_foreman_running("127.0.0.1", port))
        self.assertFalse(desktop.port_in_use("127.0.0.1", port))


class LaunchPlanTest(unittest.TestCase):
    def test_attaches_to_a_running_foreman_without_owning_it(self):
        import desktop

        with status_server(FOREMAN_STATUS) as port:
            plan = desktop.plan_launch("127.0.0.1", port)
        self.assertFalse(plan.spawn)
        self.assertEqual(plan.port, port)
        self.assertEqual(plan.url, f"http://127.0.0.1:{port}/")

    def test_spawns_on_the_preferred_port_when_free(self):
        import desktop

        port = unused_port()
        plan = desktop.plan_launch("127.0.0.1", port)
        self.assertTrue(plan.spawn)
        self.assertEqual(plan.port, port)

    def test_moves_to_a_free_port_when_preferred_is_another_service(self):
        import desktop

        with status_server({"hello": "world"}) as busy:
            plan = desktop.plan_launch("127.0.0.1", busy)
            self.assertTrue(plan.spawn)
            self.assertNotEqual(plan.port, busy)
            self.assertFalse(desktop.port_in_use("127.0.0.1", plan.port))

    def test_serve_command_runs_foreman_serve_with_the_given_port(self):
        import desktop

        cmd = desktop.serve_command("/usr/bin/python3", "127.0.0.1", 9999)
        self.assertEqual(cmd[0], "/usr/bin/python3")
        self.assertIn("-u", cmd)
        self.assertEqual(Path(cmd[2]).resolve(), Path(desktop.__file__).with_name("foreman.py").resolve())
        self.assertEqual(cmd[3:], ["serve", "--host", "127.0.0.1", "--port", "9999"])
