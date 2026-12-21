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
