"""The only module that talks to the OpenCode V2 service.

A session is owned by the service, not by foreman: it survives a foreman
restart, which is what makes park-and-answer possible. This module is thin on
purpose -- request shapes are pinned by the captured payloads in
OPENCODE-SERVICE.md and replayed by tests/fake_opencode.py.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


class ServiceError(Exception):
    """The service answered non-2xx or returned malformed JSON."""

    def __init__(self, status: int, body: str, detail: str = ""):
        msg = f"OpenCode service {status}: {body[:300]}"
        if detail:
            msg = f"{msg} ({detail[:300]})"
        super().__init__(msg)
        self.status = status
        self.body = body
        self.detail = detail


class ServiceUnavailable(Exception):
    """The service could not be reached at all."""


@dataclass(frozen=True)
class ServiceInfo:
    url: str
    password: str
    version: str = ""
    pid: int = 0


@dataclass(frozen=True)
class Idle:
    outcome: str          # succeeded | failed | interrupted


def idle_state(messages: list[dict]) -> Idle | None:
    """The turn boundary, or None while a turn is still in flight.

    Only the LAST message is judged: a new user prompt after an idle message
    means the next turn has begun, and an old idle must not be read as the
    current one.
    """
    if not messages:
        return None
    last = messages[-1]
    if last.get("type") != "idle":
        return None
    return Idle(str(last.get("outcome", "unknown")))


def default_service_file() -> Path:
    try:
        out = subprocess.run(["opencode", "debug", "paths", "state"],
                             capture_output=True, text=True, check=True,
                             timeout=10).stdout.strip()
    except (subprocess.SubprocessError, OSError) as exc:
        raise ServiceUnavailable(f"opencode service discovery failed: {exc}") from exc
    return Path(out) / "service.json"


def discover(path: Path | None = None) -> ServiceInfo:
    url = os.environ.get("FOREMAN_OPENCODE_URL")
    password = os.environ.get("FOREMAN_OPENCODE_PASSWORD")
    if url and password:
        return ServiceInfo(url=url, password=password)
    raw = json.loads((path or default_service_file()).read_text(encoding="utf-8"))
    return ServiceInfo(url=url or raw["url"], password=password or raw["password"],
                       version=raw.get("version", ""), pid=raw.get("pid", 0))


class Client:
    def __init__(self, info: ServiceInfo, timeout: float = 30.0):
        self.service = info
        self.timeout = timeout
        token = base64.b64encode(f"opencode:{info.password}".encode()).decode()
        self._auth = f"Basic {token}"

    def _request(self, method: str, path: str, body=None, ok404: bool = False):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.service.url + path, method=method, data=data,
            headers={"Authorization": self._auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            # HTTPError is a response object; close it on every path or the
            # socket leaks until GC (surfaces as a ResourceWarning in tests).
            try:
                if ok404 and exc.code == 404:
                    return None
                raise ServiceError(exc.code,
                                   exc.read().decode("utf-8", "replace")) from exc
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ServiceUnavailable(f"{self.service.url}: {exc}") from exc
        try:
            obj = json.loads(raw or b"{}")
        except ValueError as exc:
            raise ServiceError(0, "invalid JSON", str(exc)) from exc
        if isinstance(obj, dict) and "data" in obj:
            return obj["data"]
        return obj

    def info(self) -> dict:
        return self._request("GET", "/api/info") or {}

    def models(self) -> list[dict]:
        """The service's catalog: providerID, modelID, variants, capabilities."""
        return list(self._request("GET", "/api/model") or [])

    def usage_limits(self) -> dict | None:
        """Live subscription usage windows from GET /api/experimental/usage/limits.

        Returns the unwrapped `data` dict, or None on HTTP 404 (older service).
        Raises ServiceUnavailable / ServiceError on other transport/HTTP failures.
        """
        got = self._request("GET", "/api/experimental/usage/limits", ok404=True)
        return got if isinstance(got, dict) else None

    def create_session(self, directory: Path, title: str, model: dict | None = None,
                       permissions: list | None = None) -> str:
        body: dict = {"title": title, "location": {"directory": str(directory)}}
        if model:
            body["model"] = model
        if permissions:
            body["permissions"] = permissions
        got = self._request("POST", "/api/session", body)
        return str(got["id"])

    def prompt(self, session_id: str, text: str) -> None:
        self._request("POST", f"/api/session/{session_id}/prompt", {"text": text})

    def session(self, session_id: str) -> dict | None:
        return self._request("GET", f"/api/session/{session_id}", ok404=True)

    def messages(self, session_id: str) -> list[dict]:
        """Oldest first. The service returned newest-first when measured on
        2026-10-04, so it is reversed here: every caller needs chronology and
        one module should own that fact."""
        got = self._request("GET", f"/api/session/{session_id}/message")
        return list(reversed(got or []))

    def forms(self, session_id: str, ok404: bool = False) -> list[dict]:
        got = self._request("GET", f"/api/session/{session_id}/form",
                            ok404=ok404)
        return list(got or [])

    def permissions(self, session_id: str, ok404: bool = False) -> list[dict]:
        got = self._request("GET", f"/api/session/{session_id}/permission",
                            ok404=ok404)
        return list(got or [])

    def interrupt(self, session_id: str) -> None:
        self._request("POST", f"/api/session/{session_id}/interrupt")

    def reply_form(self, session_id: str, form_id: str, answer: dict) -> None:
        """Answer a parked form. Field keys -> option values (or typed text,
        for a custom/free-form field) -- the measured reply shape."""
        self._request("POST", f"/api/session/{session_id}/form/{form_id}/reply",
                      {"answer": answer})

    def reply_permission(self, session_id: str, request_id: str,
                         decision: str) -> None:
        """Answer a parked permission request: once, always or reject."""
        if decision not in ("once", "always", "reject"):
            raise ValueError(f"unknown permission decision: {decision!r}")
        self._request(
            "POST",
            f"/api/session/{session_id}/permission/{request_id}/reply",
            {"decision": decision})


def session_alive(client, session_id: str, attempts: int = 4,
                  delay_s: float = 0.4) -> bool:
    """Whether the service still owns `session_id`.

    A 404 can be a transient window while the session itself lives
    (measured 2026-10-05, 2026-10-16, and 2026-12-04 when /session and
    /message both answered SessionNotFound for a live session that was
    parked on a question). One look is not enough: re-check over a short
    window before declaring it gone, or a live session is abandoned -- with
    nobody left to answer the question it is waiting on. A failed check
    reports alive, because a hiccup must not be read as "gone".
    """
    for attempt in range(attempts):
        try:
            if client.session(session_id) is not None:
                return True
        except (ServiceUnavailable, ServiceError, OSError, ValueError):
            return True
        if attempt + 1 < attempts:
            time.sleep(delay_s)
    return False
