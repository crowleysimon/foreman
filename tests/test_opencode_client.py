import json
import tempfile
import unittest
from pathlib import Path

from fake_opencode import FakeOpenCode
from opencode_client import (Client, ServiceError, ServiceInfo,
                             ServiceUnavailable, discover, idle_state)


class DiscoverTest(unittest.TestCase):
    def test_reads_url_and_password(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "service.json"
            p.write_text(json.dumps({"url": "http://127.0.0.1:9", "password": "pw",
                                     "version": "2.0.22", "pid": 7}))
            info = discover(p)
            self.assertEqual(info.url, "http://127.0.0.1:9")
            self.assertEqual(info.password, "pw")

    def test_env_overrides_the_file(self):
        import os
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "service.json"
            p.write_text(json.dumps({"url": "http://a", "password": "pw"}))
            os.environ["FOREMAN_OPENCODE_URL"] = "http://b"
            try:
                self.assertEqual(discover(p).url, "http://b")
            finally:
                del os.environ["FOREMAN_OPENCODE_URL"]

    def test_failed_cli_discovery_raises_service_unavailable(self):
        import subprocess
        from unittest import mock
        with mock.patch("opencode_client.subprocess.run",
                        side_effect=subprocess.CalledProcessError(1, ["opencode"])):
            with self.assertRaises(ServiceUnavailable):
                discover()

    def test_cli_discovery_passes_timeout_ten(self):
        import subprocess
        from unittest import mock
        from opencode_client import default_service_file
        done = subprocess.CompletedProcess(
            ["opencode", "debug", "paths", "state"], 0, stdout="/tmp/oc\n"
        )
        with mock.patch("opencode_client.subprocess.run", return_value=done) as run_mock:
            path = default_service_file()
        self.assertEqual(path, Path("/tmp/oc/service.json"))
        self.assertEqual(run_mock.call_args.kwargs.get("timeout"), 10)

    def test_cli_discovery_timeout_raises_service_unavailable(self):
        import subprocess
        from unittest import mock
        with mock.patch("opencode_client.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(["opencode"], 10)):
            with self.assertRaises(ServiceUnavailable):
                discover()


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()

    def test_info(self):
        self.assertEqual(self.client.info()["version"], "2.0.22")

    def test_models_lists_the_service_catalog(self):
        models = self.client.models()
        self.assertTrue(any(m.get("modelID") == "deepseek-flash"
                            for m in models))
        self.assertTrue(any(m.get("variants") for m in models))

    def test_a_wrong_password_is_a_service_error(self):
        bad = Client(ServiceInfo(url=self.url, password="nope"))
        with self.assertRaises(ServiceError) as ctx:
            bad.info()
        self.assertEqual(ctx.exception.status, 401)

    def test_a_dead_service_is_unavailable(self):
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=1.0)
        with self.assertRaises(ServiceUnavailable):
            dead.info()

    def test_create_and_prompt(self):
        sid = self.client.create_session(Path("/tmp/repo"), "foreman: R t1")
        self.client.prompt(sid, "do the thing")
        self.assertEqual(self.fake.prompts(sid), ["do the thing"])

    def test_the_park_endpoints_can_tolerate_a_404(self):
        """The service answered SessionNotFound for /form and /permission in a
        transient window while the session was alive (2026-10-05 live probe).
        `ok404` lets the park probe treat that as "no park" instead of a
        verdict; a truly vanished session still fails at messages()."""
        with self.assertRaises(ServiceError):
            self.client.forms("ses_ghost")
        self.assertEqual(self.client.forms("ses_ghost", ok404=True), [])
        with self.assertRaises(ServiceError):
            self.client.permissions("ses_ghost")
        self.assertEqual(self.client.permissions("ses_ghost", ok404=True), [])

    def test_messages_and_idle(self):
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.assertIsNone(idle_state(self.client.messages(sid)))
        self.fake.turn(sid)
        self.assertEqual(idle_state(self.client.messages(sid)).outcome, "succeeded")

    def test_forms_are_listed(self):
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.fake.ask(sid, "Pick one", [{"key": "choice", "type": "string"}])
        self.assertEqual(self.client.forms(sid)[0]["title"], "Pick one")

    def test_permission_requests_are_listed(self):
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.fake.ask_permission(
            sid, "external_directory",
            ["/home/dev/Development/foreman-interactive/*"])
        got = self.client.permissions(sid)[0]
        self.assertEqual(got["action"], "external_directory")
        self.assertEqual(got["resources"],
                         ["/home/dev/Development/foreman-interactive/*"])

    def test_reply_form_sends_the_measured_body(self):
        """The reply key is the field's key and the value is the option value
        (OPENCODE-SERVICE.md, "Form reply")."""
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.fake.ask(sid, "Questions", [
            {"key": "q0", "title": "Fruit choice", "description": "apple or pear?",
             "type": "string",
             "options": [{"value": "Apple", "label": "Apple"},
                         {"value": "Pear", "label": "Pear"}],
             "custom": True},
        ])
        fid = self.client.forms(sid)[0]["id"]
        self.client.reply_form(sid, fid, {"q0": "Apple"})
        self.assertEqual(self.fake.form_answers(sid),
                         [{"id": fid, "answer": {"q0": "Apple"}}])
        self.assertEqual(self.client.forms(sid), [],
                         "the fake clears the form on reply")

    def test_reply_permission_sends_the_decision(self):
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.fake.ask_permission(sid, "external_directory", ["/a/*"])
        rid = self.client.permissions(sid)[0]["id"]
        self.client.reply_permission(sid, rid, "once")
        self.assertEqual(self.fake.perm_decisions(sid),
                         [{"id": rid, "decision": "once"}])
        self.assertEqual(self.client.permissions(sid), [],
                         "the fake clears the matching request")

    def test_reply_permission_rejects_an_unknown_decision(self):
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.fake.ask_permission(sid)
        rid = self.client.permissions(sid)[0]["id"]
        with self.assertRaises(ValueError):
            self.client.reply_permission(sid, rid, "maybe")
        self.assertEqual(len(self.client.permissions(sid)), 1,
                         "a bad decision never reaches the service")

    def test_create_passes_model_and_permissions(self):
        perms = [{"action": "shell", "resource": "*", "effect": "allow"}]
        model = {"providerID": "deepseek", "id": "deepseek-v4-pro"}
        self.client.create_session(Path("/tmp/repo"), "t", model=model,
                                   permissions=perms)
        s = self.fake.sessions()[0]
        self.assertEqual(s["model"], model)
        self.assertEqual(s["create_permissions"], perms)

    def test_messages_are_normalized_to_chronological(self):
        """The service returns newest-first (measured); the client returns
        oldest-first so idle_state's `last message` rule is true."""
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.client.prompt(sid, "first")
        self.fake.turn(sid)
        self.assertEqual([m["type"] for m in self.client.messages(sid)],
                         ["user", "assistant", "idle"])

    def test_a_missing_session_is_none_not_an_error(self):
        self.assertIsNone(self.client.session("ses_nope"))

    def test_interrupt(self):
        sid = self.client.create_session(Path("/tmp/repo"), "t")
        self.client.interrupt(sid)
        self.assertTrue(self.fake.interrupted(sid))

    def test_invalid_json_response_raises_service_error(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class _BadJsonHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"{not-json"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _BadJsonHandler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            bad_client = Client(
                ServiceInfo(url=f"http://127.0.0.1:{srv.server_port}", password="pw")
            )
            with self.assertRaises(ServiceError) as ctx:
                bad_client.info()
            self.assertEqual(ctx.exception.status, 0)
            self.assertEqual(ctx.exception.body, "invalid JSON")
            self.assertTrue(ctx.exception.detail)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)
