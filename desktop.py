"""Desktop launcher for the Foreman workbench.

Phase 1: a GTK4 + WebKitGTK window that owns a Foreman server child and stops
it when the window closes. Pure probing/planning helpers live here too so the
lifecycle can be tested without a display or PyGObject.
"""
from __future__ import annotations

import atexit
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

APP_ID = "io.github.crowleysimon.Foreman"
HOST_DEFAULT = "127.0.0.1"
PORT_DEFAULT = 8766
FOREMAN_PY = Path(__file__).resolve().with_name("foreman.py")
ICON_SOURCE = Path(__file__).resolve().parent / "static" / "foreman.svg"
_FOREMAN_KEYS = {"opencode", "max_concurrent", "states"}


class DesktopError(RuntimeError):
    """A desktop launch failure with a message fit for the error window."""


def _status_payload(host: str, port: int, timeout: float) -> dict | None:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/api/status")
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        payload = json.loads(resp.read())
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()
    return payload if isinstance(payload, dict) else None


def is_foreman_running(host: str, port: int, timeout: float = 0.5) -> bool:
    """True only when /api/status answers with Foreman's status shape."""
    payload = _status_payload(host, port, timeout)
    return payload is not None and _FOREMAN_KEYS <= payload.keys()


def port_in_use(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


@dataclass(frozen=True)
class LaunchPlan:
    host: str
    port: int
    url: str
    spawn: bool


def _url(host: str, port: int) -> str:
    browse_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{browse_host}:{port}/"


def classify_navigation(uri: str, origin: str) -> str:
    """Classify a WebKit navigation URI as 'allow', 'external', or 'ignore'."""
    if not uri:
        return "ignore"
    target = urlsplit(uri)
    base = urlsplit(origin)
    scheme = target.scheme.lower()
    if (scheme == base.scheme.lower()
            and target.username is None
            and target.password is None
            and target.netloc.lower() == base.netloc.lower()):
        return "allow"
    if scheme in ("http", "https", "mailto"):
        return "external"
    return "ignore"


def plan_launch(host: str, port: int) -> LaunchPlan:
    """Attach to an existing Foreman, else spawn on a usable port."""
    if is_foreman_running(host, port):
        return LaunchPlan(host, port, _url(host, port), spawn=False)
    chosen = free_port(host) if port_in_use(host, port) else port
    return LaunchPlan(host, chosen, _url(host, chosen), spawn=True)


def serve_command(python: str, host: str, port: int) -> list[str]:
    return [python, "-u", str(FOREMAN_PY), "serve",
            "--host", host, "--port", str(port)]


def default_log_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME")
    root = Path(state) if state else Path.home() / ".local" / "state"
    return root / "foreman" / "desktop.log"


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ManagedServer:
    """A Foreman server child owned by the desktop window.

    Runs in its own session so stopping it also stops anything the server
    spawned (Gradle, adb, helper scripts) via its process group.
    """

    def __init__(self, host: str, port: int,
                 command: list[str] | None = None,
                 log_path: Path | None = None,
                 python: str | None = None) -> None:
        self.host = host
        self.port = port
        self.url = _url(host, port)
        self.python = python or sys.executable
        self.command = (list(command) if command is not None
                        else serve_command(self.python, host, port))
        self.log_path = (Path(log_path) if log_path is not None
                         else default_log_path())
        self._proc: subprocess.Popen | None = None
        self._log = None

    def _log_tail(self, limit: int = 4000) -> str:
        if self._log is not None:
            self._log.flush()
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return text[-limit:].strip()

    def _close_log(self) -> None:
        if self._log is not None:
            self._log.close()
            self._log = None

    def start(self, timeout: float = 30.0) -> str:
        if self._proc is not None:
            raise DesktopError("server already started")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "ab")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self._log.write(
            f"--- {stamp} starting Foreman on {self.url}\n".encode("utf-8"))
        self._log.flush()
        try:
            self._proc = subprocess.Popen(
                self.command,
                cwd=str(FOREMAN_PY.parent),
                stdin=subprocess.DEVNULL,
                stdout=self._log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            self._close_log()
            raise DesktopError(f"Could not start Foreman: {exc}") from exc

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            code = self._proc.poll()
            if code is not None:
                tail = self._log_tail()
                self._close_log()
                raise DesktopError(
                    f"Foreman exited during startup (code {code}).\n\n{tail}")
            if is_foreman_running(self.host, self.port, timeout=0.3):
                return self.url
            time.sleep(0.15)

        tail = self._log_tail()
        self.stop()
        raise DesktopError(
            f"Foreman did not become ready within {timeout:.1f}s.\n\n{tail}")

    def stop(self) -> None:
        proc = self._proc
        if proc is not None:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            if _process_group_alive(proc.pid):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        self._close_log()


SYSTEM_PYTHON = "/usr/bin/python3"


def _has_gtk() -> bool:
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("WebKit", "6.0")
        from gi.repository import Gtk, WebKit  # noqa: F401
        return True
    except (ImportError, ValueError):
        return False


def _reexec_with_system_python(host: str, port: int) -> None:
    system = Path(SYSTEM_PYTHON)
    if (os.environ.get("FOREMAN_APP_REEXEC") != "1"
            and system.exists()
            and system.resolve() != Path(sys.executable).resolve()):
        env = dict(os.environ, FOREMAN_APP_REEXEC="1")
        argv = [str(system), str(FOREMAN_PY), "app",
                "--host", host, "--port", str(port)]
        os.execve(str(system), argv, env)
    raise DesktopError(
        "GTK4 + WebKitGTK 6 (PyGObject) is required for the desktop window. "
        "Install python-gobject, gtk4 and webkitgtk-6.0, or run with "
        f"{SYSTEM_PYTHON}.")


def desktop_python() -> str:
    system = Path(SYSTEM_PYTHON)
    return str(system) if system.exists() else sys.executable


_SAFE_EXEC_ARG = re.compile(r"[A-Za-z0-9_./+=:@-]+")


def _exec_arg(value: str) -> str:
    """Quote one Exec argument per the Desktop Entry spec."""
    if _SAFE_EXEC_ARG.fullmatch(value):
        return value
    escaped = (value.replace("\\", "\\\\")
               .replace('"', '\\"')
               .replace("`", "\\`")
               .replace("$", "\\$")
               .replace("%", "%%"))
    return f'"{escaped}"'


def desktop_entry_text(python: str, foreman_py: Path) -> str:
    exec_line = f"{_exec_arg(python)} {_exec_arg(str(foreman_py))} app"
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=Foreman",
        "Comment=Autonomous QA, visual review, and gated auto-landing workbench",
        f"Exec={exec_line}",
        "Icon=foreman",
        "Terminal=false",
        "Categories=Development;",
        f"StartupWMClass={APP_ID}",
        "",
    ])


def install_desktop_entry(data_home: Path | None = None,
                          python: str | None = None) -> tuple[Path, Path]:
    if data_home is None:
        xdg = os.environ.get("XDG_DATA_HOME")
        data_home = Path(xdg) if xdg else Path.home() / ".local" / "share"
    else:
        data_home = Path(data_home)
    entry = data_home / "applications" / "foreman.desktop"
    icon = data_home / "icons" / "hicolor" / "scalable" / "apps" / "foreman.svg"
    entry.parent.mkdir(parents=True, exist_ok=True)
    icon.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(desktop_entry_text(python or desktop_python(), FOREMAN_PY),
                     encoding="utf-8")
    icon.write_bytes(ICON_SOURCE.read_bytes())
    return entry, icon


def run_app(host: str = HOST_DEFAULT, port: int = PORT_DEFAULT) -> int:
    """Open the workbench in a native window, owning a server if needed."""
    if not _has_gtk():
        _reexec_with_system_python(host, port)

    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("WebKit", "6.0")
    from gi.repository import Gio, GLib, Gtk, WebKit

    app = Gtk.Application(application_id=APP_ID)
    state: dict = {"window": None, "server": None}
    popups: list[Gtk.Window] = []

    def stop_owned() -> None:
        server = state["server"]
        state["server"] = None
        if server is not None:
            server.stop()

    def show_error(message: str) -> None:
        win = Gtk.ApplicationWindow(application=app)
        win.set_title("Foreman")
        win.set_default_size(680, 380)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(20)
        box.set_margin_bottom(20)
        box.set_margin_start(20)
        box.set_margin_end(20)
        heading = Gtk.Label(label="Foreman could not start")
        heading.add_css_class("title-2")
        heading.set_xalign(0.0)
        detail = Gtk.Label(label=message)
        detail.set_selectable(True)
        detail.set_wrap(True)
        detail.set_xalign(0.0)
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_child(detail)
        box.append(heading)
        box.append(scroller)
        win.set_child(box)
        win.present()
        state["window"] = win

    def on_activate(_app) -> None:
        if state["window"] is not None:
            state["window"].present()
            return
        plan = plan_launch(host, port)
        if plan.spawn:
            server = ManagedServer(host, plan.port)
            state["server"] = server
            try:
                server.start()
            except DesktopError as exc:
                stop_owned()
                show_error(str(exc))
                return

        window = Gtk.ApplicationWindow(application=app)
        window.set_title("Foreman")
        window.set_default_size(1320, 880)
        window.set_icon_name("foreman")
        view = WebKit.WebView()

        def on_title(*_args) -> None:
            title = view.get_title()
            if title:
                window.set_title(title)

        view.connect("notify::title", on_title)
        parts = urlsplit(plan.url)
        origin = f"{parts.scheme}://{parts.netloc}"

        def on_decide_policy(_view, decision, decision_type):
            if decision_type not in (
                WebKit.PolicyDecisionType.NAVIGATION_ACTION,
                WebKit.PolicyDecisionType.NEW_WINDOW_ACTION,
            ):
                return False
            nav = decision.get_navigation_action()
            uri = nav.get_request().get_uri() or ""
            action = classify_navigation(uri, origin)
            if action == "allow":
                return False
            decision.ignore()
            if action == "external":
                try:
                    Gio.AppInfo.launch_default_for_uri(uri, None)
                except GLib.Error:
                    pass
            return True

        view.connect("decide-policy", on_decide_policy)

        def on_create(_view, _nav):
            popup_view = WebKit.WebView()
            popup_view.connect("decide-policy", on_decide_policy)
            popup = Gtk.ApplicationWindow(application=app)
            popup.set_title("Foreman")
            popup.set_default_size(960, 720)
            popup.set_child(popup_view)
            popups.append(popup)

            def on_popup_close(*_args):
                if popup in popups:
                    popups.remove(popup)
                return False

            popup.connect("close-request", on_popup_close)
            popup.present()
            return popup_view

        view.connect("create", on_create)
        view.load_uri(plan.url)

        def on_close(*_args):
            stop_owned()
            for popup in list(popups):
                popup.close()
            state["window"] = None
            return False

        window.connect("close-request", on_close)
        state["window"] = window
        window.set_child(view)
        window.present()
        on_title()

    def quit_on_signal(*_args) -> bool:
        app.quit()
        return True

    app.connect("activate", on_activate)
    app.connect("shutdown", lambda *_: stop_owned())
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, quit_on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, quit_on_signal)
    atexit.register(stop_owned)
    return int(app.run([]))
