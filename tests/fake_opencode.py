"""A stdlib fake of the OpenCode V2 session API, shaped by Task 1's notes.

It is deliberately small: it models sessions, prompts, forms, idle turns and
interrupt. Every fixture here exists because a real payload was captured.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PASSWORD = "test-pw"


class _State:
    def __init__(self):
        self.sessions: dict[str, dict] = {}
        self.n = 0
        # The measured /api/model shape: one row per provider+model, with
        # variants, a tool capability and a status.
        self.models: list[dict] = [
            {"providerID": "deepseek", "modelID": "deepseek-flash",
             "name": "DeepSeek V4.1 Flash", "status": "active",
             "capabilities": {"tools": True},
             "variants": [{"id": "none"}, {"id": "max"}]},
            {"providerID": "opencode", "modelID": "gpt-6.1-sol",
             "name": "GPT-6.1 Sol", "status": "active",
             "capabilities": {"tools": True},
             "variants": [{"id": "high"}]},
            {"providerID": "opencode", "modelID": "fledge-alpha-free",
             "name": "Fledge Alpha Free", "status": "active",
             "capabilities": {"tools": False}, "variants": []},
            {"providerID": "old", "modelID": "retired",
             "name": "Retired", "status": "inactive",
             "capabilities": {"tools": True}, "variants": []},
        ]
        now_ms = int(time.time() * 1000)
        self.usage_limits: dict | None = {
            "workspace": {"id": "org_test", "name": "Test"},
            "go": {
                "rolling": {"percent": 0, "limited": False, "resetsAt": now_ms + 5 * 3600 * 1000},
                "weekly": {"percent": 10, "limited": False, "resetsAt": now_ms + 5 * 86400 * 1000},
                "monthly": {"percent": 20, "limited": False, "resetsAt": now_ms + 20 * 86400 * 1000},
            },
            "budgets": [],
        }

    def new_id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}_{self.n:04d}"


class FakeOpenCode:
    def __init__(self):
        self.state = _State()
        self.httpd = None
        self.thread = None

    def start(self) -> str:
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _auth(self) -> bool:
                want = "Basic " + base64.b64encode(
                    f"opencode:{PASSWORD}".encode()).decode()
                return self.headers.get("Authorization", "") == want

            def _send(self, status, obj):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length", "0"))
                return json.loads(self.rfile.read(n) or b"{}")

            def do_GET(self):  # noqa: N802
                if not self._auth():
                    return self._send(401, {"_tag": "UnauthorizedError"})
                parts = self.path.split("/")
                if self.path == "/api/info":
                    return self._send(200, {"version": "2.0.22", "pid": 1})
                if self.path == "/api/model":
                    return self._send(200, {"data": state.models})
                if self.path == "/api/experimental/usage/limits":
                    if state.usage_limits is None:
                        return self._send(404, {"_tag": "NotFound"})
                    return self._send(200, {"data": state.usage_limits})
                if self.path == "/api/session":
                    return self._send(200, {"data": list(state.sessions.values())})
                if len(parts) == 4 and parts[1] == "api" and parts[2] == "session":
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    return self._send(200, {"data": {
                        "id": s["id"], "cost": s["cost"],
                        "tokens": s["tokens"], "time": s["time"],
                        "model": s["model"], "outcome": s["outcome"]}})
                if len(parts) == 5 and parts[4] == "message":
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    # The real service returns newest-first; the fake must too.
                    return self._send(200, {"data": list(reversed(s["messages"])),
                                            "cursor": {}})
                if len(parts) == 5 and parts[4] == "form":
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    return self._send(200, {"data": s["forms"]})
                if len(parts) == 5 and parts[4] == "permission":
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    return self._send(200, {"data": s["perm_requests"]})
                return self._send(404, {"_tag": "NotFound"})

            def do_POST(self):  # noqa: N802
                if not self._auth():
                    return self._send(401, {"_tag": "UnauthorizedError"})
                parts = self.path.split("/")
                if self.path == "/api/session":
                    body = self._body()
                    sid = state.new_id("ses")
                    state.sessions[sid] = {
                        "id": sid, "title": body.get("title", ""),
                        "directory": (body.get("location") or {}).get("directory", ""),
                        "model": body.get("model"),
                        "create_permissions": body.get("permissions") or [],
                        "prompts": [], "messages": [], "forms": [],
                        "perm_requests": [],
                        "cost": 0.0, "outcome": "succeeded",
                        "tokens": {"input": 0, "output": 0, "reasoning": 0,
                                   "cache": {"read": 0, "write": 0}},
                        "time": {"created": int(time.time() * 1000),
                                 "updated": int(time.time() * 1000)},
                    }
                    return self._send(200, {"data": {"id": sid}})
                if len(parts) == 5 and parts[4] == "prompt":
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    text = self._body()["text"]
                    s["prompts"].append(text)
                    s["messages"].append({"type": "user", "id": f"msg_{len(s['messages'])}",
                                          "text": text})
                    return self._send(200, {"data": {"id": "msg_ok"}})
                if len(parts) == 5 and parts[4] == "interrupt":
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    s["interrupted"] = True
                    s["outcome"] = "interrupted"
                    s["messages"].append({"type": "idle", "outcome": "interrupted"})
                    return self._send(200, {"interrupted": True})   # bare, as measured
                if (len(parts) == 7 and parts[4] == "form"
                        and parts[6] == "reply"):
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    body = self._body()
                    s["forms"] = []
                    s["messages"].append({"type": "user", "text": "(answer)"})
                    s.setdefault("form_answers", []).append(
                        {"id": parts[5], "answer": body.get("answer")})
                    return self._send(200, {"data": {"ok": True}})
                if (len(parts) == 7 and parts[4] == "permission"
                        and parts[6] == "reply"):
                    s = state.sessions.get(parts[3])
                    if s is None:
                        return self._send(404, {"_tag": "SessionNotFound"})
                    body = self._body()
                    rid = parts[5]
                    s["perm_requests"] = [
                        p for p in s["perm_requests"] if p.get("id") != rid]
                    s["messages"].append({"type": "user", "text": "(answer)"})
                    s.setdefault("perm_decisions", []).append(
                        {"id": rid, "decision": body.get("decision")})
                    return self._send(200, {"data": {"ok": True}})
                return self._send(404, {"_tag": "NotFound"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    # --- test aids, not API ---
    def _s(self, sid):
        return self.state.sessions[sid]

    def prompts(self, sid) -> list[str]:
        return list(self._s(sid)["prompts"])

    def turn(self, sid, outcome="succeeded"):
        s = self._s(sid)
        s["outcome"] = outcome
        s["cost"] += 0.5
        s["tokens"]["input"] += 1000
        s["tokens"]["output"] += 100
        s["tokens"]["cache"]["read"] += 400
        s["time"]["updated"] = int(time.time() * 1000)
        s["messages"].append({"type": "assistant", "content": [{"type": "text", "text": "ok"}]})
        s["messages"].append({"type": "idle", "outcome": outcome})

    def ask(self, sid, title, fields=None):
        s = self._s(sid)
        s["forms"].append({"id": f"frm_{len(s['forms']) + 1}", "sessionID": sid,
                           "title": title, "fields": fields or []})

    def ask_permission(self, sid, action="external_directory", resources=None):
        """The measured shape has action/resources/save/source, no title."""
        s = self._s(sid)
        s["perm_requests"].append({
            "id": f"per_{len(s['perm_requests']) + 1}",
            "sessionID": sid,
            "action": action,
            "resources": resources or ["/home/dev/Development/foreman-interactive/*"],
            "save": [],
            "source": {},
        })

    def answer(self, sid):
        """The human replied in the web UI and the session is running again."""
        s = self._s(sid)
        s["forms"] = []
        s["messages"].append({"type": "user", "text": "(answer)"})

    def form_answers(self, sid) -> list[dict]:
        return list(self._s(sid).get("form_answers", []))

    def perm_decisions(self, sid) -> list[dict]:
        return list(self._s(sid).get("perm_decisions", []))

    def interrupted(self, sid) -> bool:
        return bool(self._s(sid).get("interrupted"))

    def sessions(self) -> list[dict]:
        return list(self.state.sessions.values())
