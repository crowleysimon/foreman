"""Desktop launcher for the Foreman workbench.

Phase 1: a GTK4 + WebKitGTK window that owns a Foreman server child and stops
it when the window closes. Pure probing/planning helpers live here too so the
lifecycle can be tested without a display or PyGObject.
"""
from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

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
