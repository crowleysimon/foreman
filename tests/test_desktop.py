"""Desktop launcher: probing, launch planning, server lifecycle, install."""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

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


class ManagedServerTest(unittest.TestCase):
    def test_default_command_is_foreman_serve(self):
        import desktop

        srv = desktop.ManagedServer("127.0.0.1", 8766, python="/usr/bin/python3")
        self.assertEqual(
            srv.command,
            desktop.serve_command("/usr/bin/python3", "127.0.0.1", 8766))

    def test_default_log_path_honours_xdg_state_home(self):
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                self.assertEqual(desktop.default_log_path(),
                                 Path(tmp) / "foreman" / "desktop.log")

    def test_starts_waits_and_stops_the_whole_process_group(self):
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "fake_server.py"
            script.write_text(FAKE_SERVER, encoding="utf-8")
            pids = tmp_path / "pids"
            log = tmp_path / "logs" / "desktop.log"
            port = unused_port()
            cmd = [sys.executable, "-u", str(script),
                   "--host", "127.0.0.1", "--port", str(port),
                   "--pidfile", str(pids)]
            srv = desktop.ManagedServer("127.0.0.1", port, command=cmd,
                                        log_path=log)
            url = srv.start(timeout=10)
            self.assertEqual(url, f"http://127.0.0.1:{port}/")
            self.assertTrue(desktop.is_foreman_running("127.0.0.1", port))
            server_pid, child_pid = map(int, pids.read_text().split())
            self.assertIn("fake foreman started", log.read_text())

            srv.stop()
            self.assertTrue(wait_gone(server_pid), "server process survived stop")
            self.assertTrue(wait_gone(child_pid), "server child survived stop")
            self.assertFalse(desktop.port_in_use("127.0.0.1", port))
            srv.stop()  # idempotent

    def test_early_exit_reports_the_child_output(self):
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "desktop.log"
            srv = desktop.ManagedServer(
                "127.0.0.1", unused_port(),
                command=[sys.executable, "-u", "-c",
                         "import sys; print('boom: bad config'); sys.exit(3)"],
                log_path=log)
            with self.assertRaises(desktop.DesktopError) as ctx:
                srv.start(timeout=5)
            self.assertIn("boom: bad config", str(ctx.exception))
            self.assertIn("boom: bad config", log.read_text())

    def test_timeout_kills_the_server_and_reports_it(self):
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            srv = desktop.ManagedServer(
                "127.0.0.1", unused_port(),
                command=[sys.executable, "-u", "-c",
                         "import time; time.sleep(60)"],
                log_path=Path(tmp) / "desktop.log")
            with self.assertRaises(desktop.DesktopError) as ctx:
                srv.start(timeout=0.4)
            self.assertIn("did not become ready", str(ctx.exception))
            self.assertIsNotNone(srv._proc)
            self.assertIsNotNone(srv._proc.poll())


class CliWiringTest(unittest.TestCase):
    def test_app_subcommand_delegates_host_and_port_to_desktop(self):
        import desktop
        import foreman

        seen = {}

        def fake_run_app(host, port):
            seen["host"] = host
            seen["port"] = port
            return 0

        with patch.object(desktop, "run_app", fake_run_app):
            rc = foreman.main(["app", "--port", "9999"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen, {"host": "127.0.0.1", "port": 9999})

    def test_icon_asset_is_svg(self):
        import desktop

        self.assertIn("<svg", desktop.ICON_SOURCE.read_text(encoding="utf-8"))


class DesktopEntryTest(unittest.TestCase):
    def test_entry_launches_the_absolute_foreman_py_with_app(self):
        import desktop

        foreman_py = Path("/home/simon/Development/foreman/foreman.py")
        text = desktop.desktop_entry_text("/usr/bin/python3", foreman_py)
        self.assertIn("[Desktop Entry]", text)
        self.assertIn("Type=Application", text)
        self.assertIn("Name=Foreman", text)
        self.assertIn(f"Exec=/usr/bin/python3 {foreman_py} app", text)
        self.assertIn("Icon=foreman", text)
        self.assertIn("Terminal=false", text)
        self.assertIn("Categories=Development;", text)
        self.assertIn(f"StartupWMClass={desktop.APP_ID}", text)

    def test_entry_quotes_paths_with_spaces(self):
        import desktop

        text = desktop.desktop_entry_text(
            "/usr/bin/python3", Path("/tmp/my apps/foreman.py"))
        self.assertIn('Exec=/usr/bin/python3 "/tmp/my apps/foreman.py" app',
                      text)

    def test_install_writes_entry_and_icon_under_xdg_data_home(self):
        import desktop

        with tempfile.TemporaryDirectory() as tmp:
            data_home = Path(tmp)
            with patch.dict(os.environ, {"XDG_DATA_HOME": str(data_home)}):
                entry, icon = desktop.install_desktop_entry(
                    python="/usr/bin/python3")
            self.assertEqual(entry, data_home / "applications" / "foreman.desktop")
            self.assertEqual(
                icon,
                data_home / "icons" / "hicolor" / "scalable" / "apps" / "foreman.svg")
            text = entry.read_text(encoding="utf-8")
            self.assertIn(str(desktop.FOREMAN_PY), text)
            self.assertIn("foreman.py app", text)
            self.assertEqual(icon.read_bytes(), desktop.ICON_SOURCE.read_bytes())

    def test_desktop_python_is_an_existing_interpreter(self):
        import desktop

        self.assertTrue(Path(desktop.desktop_python()).exists())


class InstallDesktopCliTest(unittest.TestCase):
    def test_install_desktop_subcommand_installs_and_reports_paths(self):
        import desktop
        import foreman

        entry = Path("/tmp/foreman.desktop")
        icon = Path("/tmp/foreman.svg")
        with patch.object(desktop, "install_desktop_entry",
                          return_value=(entry, icon)) as install:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = foreman.main(["install-desktop"])
        self.assertEqual(rc, 0)
        install.assert_called_once_with()
        self.assertIn(str(entry), out.getvalue())
        self.assertIn(str(icon), out.getvalue())


FAKE_SERVER = """
import json, os, subprocess, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

args = sys.argv[1:]
host = args[args.index("--host") + 1]
port = int(args[args.index("--port") + 1])
pidfile = args[args.index("--pidfile") + 1]
child = subprocess.Popen(["sleep", "60"])
with open(pidfile, "w") as f:
    f.write(f"{os.getpid()} {child.pid}\\n")
print("fake foreman started", flush=True)
payload = json.dumps({"opencode": "up", "max_concurrent": 1, "states": {}}).encode()
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/status":
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
    def log_message(self, fmt, *args):
        pass
ThreadingHTTPServer((host, port), H).serve_forever()
"""


class WaitGoneTest(unittest.TestCase):
    def test_treats_zombie_and_dead_proc_states_as_terminated(self):
        for stat_line in (
            "1234 (sleep (1)) Z 1 1234 1234 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0",
            "1234 (worker) X 1 1234 1234 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0",
        ):
            with patch("os.kill") as mock_kill, \
                 patch.object(Path, "read_text", return_value=stat_line):
                self.assertTrue(wait_gone(1234, timeout=0.1))
                mock_kill.assert_called_once_with(1234, 0)

    def test_returns_false_when_process_remains_running(self):
        stat_line = "1234 (sleep) S 1 1234 1234 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0"
        with patch("os.kill"), \
             patch.object(Path, "read_text", return_value=stat_line):
            self.assertFalse(wait_gone(1234, timeout=0.05))


def _proc_state(pid: int) -> str | None:
    """Return the single-character /proc/<pid>/stat state, or None if unavailable."""
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        stat = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = stat.rfind(")")
    if rparen == -1:
        return None
    rest = stat[rparen + 1:].lstrip()
    return rest[0] if rest else None


class NavigationPolicyTest(unittest.TestCase):
    def test_classify_navigation_allows_only_same_origin_and_ignores_dangerous_schemes(self):
        import desktop

        origin = "http://127.0.0.1:8766"
        for uri in (
            "http://127.0.0.1:8766",
            "http://127.0.0.1:8766/",
            "http://127.0.0.1:8766/api/runs",
            "http://127.0.0.1:8766?tab=runs#top",
        ):
            self.assertEqual(desktop.classify_navigation(uri, origin), "allow", uri)
        for uri in (
            "http://127.0.0.1:3000/",
            "http://localhost:8766/",
            "http://127.0.0.1:8766.evil.example/",
            "http://user@127.0.0.1:8766/",
            "https://example.com/",
            "mailto:ops@example.com",
        ):
            self.assertEqual(desktop.classify_navigation(uri, origin), "external", uri)
        for uri in (
            "",
            "file:///etc/passwd",
            "FILE:///etc/passwd",
            "data:text/html,<script>alert(1)</script>",
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
        ):
            self.assertEqual(desktop.classify_navigation(uri, origin), "ignore", uri)

    def test_run_app_wires_decide_policy_on_main_and_popup_views(self):
        import types
        import desktop

        launched: list[str] = []
        views: list = []

        class FakeSignalObject:
            def __init__(self, *_args, **_kwargs):
                self.signals: dict[str, list] = {}

            def connect(self, name, fn):
                self.signals.setdefault(name, []).append(fn)

        class FakeWebView(FakeSignalObject):
            def __init__(self):
                super().__init__()
                views.append(self)

            def get_title(self):
                return "Foreman"

            def load_uri(self, uri):
                self.loaded = uri

        class FakeWindow(FakeSignalObject):
            def set_title(self, *_args):
                pass

            def set_default_size(self, *_args):
                pass

            def set_icon_name(self, *_args):
                pass

            def set_child(self, child):
                self.child = child

            def present(self):
                pass

            def close(self):
                pass

        class FakeApp(FakeSignalObject):
            def run(self, _argv):
                for fn in self.signals.get("activate", []):
                    fn(self)
                return 0

            def quit(self):
                pass

        class FakeDecision:
            def __init__(self, uri):
                self._uri = uri
                self.ignored = False

            def get_navigation_action(self):
                req = types.SimpleNamespace(get_uri=lambda: self._uri)
                return types.SimpleNamespace(get_request=lambda: req)

            def ignore(self):
                self.ignored = True

        fake_gtk = types.SimpleNamespace(
            Application=FakeApp,
            ApplicationWindow=FakeWindow,
        )
        fake_webkit = types.SimpleNamespace(
            WebView=FakeWebView,
            PolicyDecisionType=types.SimpleNamespace(
                NAVIGATION_ACTION="nav",
                NEW_WINDOW_ACTION="new_window",
            ),
        )
        fake_gio = types.SimpleNamespace(
            AppInfo=types.SimpleNamespace(
                launch_default_for_uri=lambda uri, _ctx: launched.append(uri),
            ),
        )
        fake_glib = types.SimpleNamespace(
            Error=RuntimeError,
            PRIORITY_DEFAULT=0,
            unix_signal_add=lambda *_args: None,
        )
        fake_repo = types.SimpleNamespace(
            Gio=fake_gio, GLib=fake_glib, Gtk=fake_gtk, WebKit=fake_webkit,
        )
        fake_gi = types.SimpleNamespace(
            require_version=lambda *_args: None,
            repository=fake_repo,
        )

        plan = desktop.LaunchPlan("127.0.0.1", 8766, "http://127.0.0.1:8766/", spawn=False)
        with patch.object(desktop, "_has_gtk", return_value=True), \
             patch.object(desktop, "plan_launch", return_value=plan), \
             patch.dict(sys.modules, {"gi": fake_gi, "gi.repository": fake_repo}):
            rc = desktop.run_app("127.0.0.1", 8766)

        self.assertEqual(rc, 0)
        main_view = views[0]
        self.assertIn("decide-policy", main_view.signals)
        popup_view = main_view.signals["create"][0](main_view, None)
        self.assertIn("decide-policy", popup_view.signals)

        for view in (main_view, popup_view):
            handler = view.signals["decide-policy"][0]
            same = FakeDecision("http://127.0.0.1:8766/api/status")
            self.assertFalse(handler(view, same, "nav"))
            self.assertFalse(same.ignored)

            for bad in ("file:///etc/passwd", "data:text/html,hi", "javascript:alert(1)"):
                dec = FakeDecision(bad)
                self.assertTrue(handler(view, dec, "nav"), bad)
                self.assertTrue(dec.ignored, bad)

            self.assertEqual(launched, [])
            ext = FakeDecision("https://example.com/")
            self.assertTrue(handler(view, ext, "nav"))
            self.assertTrue(ext.ignored)
            self.assertEqual(launched, ["https://example.com/"])
            launched.clear()


def wait_gone(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if _proc_state(pid) in ("Z", "X"):
            return True
        time.sleep(0.05)
    return False
