"""Unit tests for session_runner.py."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import session_runner
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceError, ServiceInfo, ServiceUnavailable


class SessionRunnerPollTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()

    def test_poll_session_park_wins_over_idle(self):
        sid = self.client.create_session(Path("/tmp"), "t")
        self.fake.turn(sid, "succeeded")
        self.fake.ask(sid, "Need input?")
        res = session_runner.poll_session(self.client, sid)
        self.assertEqual(res.state, "parked")
        self.assertEqual(res.park_snapshot["title"], "Need input?")

    def test_poll_session_tolerates_transient_404_when_session_alive(self):
        sid = self.client.create_session(Path("/tmp"), "t")
        inner = self.client

        class Flaky404:
            def forms(self, s, ok404=False):
                return []

            def permissions(self, s, ok404=False):
                return []

            def messages(self, s):
                raise ServiceError(404, "SessionNotFound")

            def session(self, s):
                return inner.session(s)

        res = session_runner.poll_session(Flaky404(), sid)
        self.assertEqual(res.state, "running")

    def test_poll_session_pauses_on_service_unavailable(self):
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=0.5)
        res = session_runner.poll_session(dead, "ses_1")
        self.assertEqual(res.state, "paused")
        self.assertTrue(res.error_text)

        class DownClient:
            def forms(self, s, ok404=False):
                raise ServiceUnavailable("backend restarting")

        res2 = session_runner.poll_session(DownClient(), "ses_1")
        self.assertEqual(res2.state, "paused")
        self.assertEqual(res2.error_text, "backend restarting")

    def test_poll_session_extracts_and_classifies_session_error(self):
        sid = self.client.create_session(Path("/tmp"), "t")
        self.fake.state.sessions[sid]["messages"].append({
            "type": "assistant",
            "error": {"type": "provider.no-route", "message": "Model unavailable: opencode-go/beam-free"},
        })
        self.fake.state.sessions[sid]["messages"].append({"type": "idle", "outcome": "failed"})
        res = session_runner.poll_session(self.client, sid)
        self.assertEqual(res.state, "failed")
        self.assertEqual(res.error_kind, "model_unavailable")
        self.assertIn("Model unavailable", res.error_text)


class SessionRunnerBlockingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_blocking_returns_immediately_on_service_unavailable(self):
        class DownClient:
            def create_session(self, *a, **kw):
                raise ServiceUnavailable("down")

        res = session_runner.run_blocking_session(
            DownClient(), directory=self.tmp, title="t", brief="hi",
            permissions=[], model=None, timeout_s=60.0, poll_interval_s=0.01,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, "service_unavailable")

    def test_blocking_interrupts_on_unexpected_park(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            client = Client(ServiceInfo(url=url, password="test-pw"))
            orig_prompt = client.prompt

            def prompt_and_park(sid, text):
                orig_prompt(sid, text)
                fake.ask(sid, "Wait?")

            client.prompt = prompt_and_park
            res = session_runner.run_blocking_session(
                client, directory=self.tmp, title="t", brief="hi",
                permissions=[], model=None, timeout_s=5.0, poll_interval_s=0.01,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error_kind, "parked_unexpected")
            self.assertTrue(fake.interrupted(res.session_id))
        finally:
            fake.stop()

    def test_blocking_salvages_settled_json_without_idle(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            client = Client(ServiceInfo(url=url, password="test-pw"))
            out = self.tmp / "out.json"
            orig_prompt = client.prompt

            def prompt_write_only(sid, text):
                orig_prompt(sid, text)
                out.write_text(json.dumps({"ok": True}), encoding="utf-8")

            client.prompt = prompt_write_only
            finished = []
            res = session_runner.run_blocking_session(
                client, directory=self.tmp, title="t", brief="hi",
                permissions=[], model=None, out_path=out,
                parse_fn=lambda p: json.loads(p.read_text(encoding="utf-8")),
                timeout_s=5.0, poll_interval_s=0.01,
                on_session_finished=lambda sid, outcome: finished.append((sid, outcome)),
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.value, {"ok": True})
            self.assertTrue(fake.interrupted(res.session_id))
            self.assertEqual(finished[0][1], "settled")
        finally:
            fake.stop()

    def test_blocking_retries_on_invalid_output_and_succeeds_second_attempt(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            client = Client(ServiceInfo(url=url, password="test-pw"))
            calls = {"n": 0}

            def make_brief(attempt: int):
                p = self.tmp / f"r{attempt}.json"
                return f"write {p}", p

            orig_prompt = client.prompt

            def prompt_fn(sid, text):
                orig_prompt(sid, text)
                calls["n"] += 1
                if calls["n"] == 2:
                    (self.tmp / "r2.json").write_text(json.dumps({"v": 2}), encoding="utf-8")
                fake.turn(sid, "succeeded")

            client.prompt = prompt_fn
            res = session_runner.run_blocking_session(
                client, directory=self.tmp, title="t", brief=make_brief,
                permissions=[], model=None,
                parse_fn=lambda p: json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None,
                timeout_s=5.0, poll_interval_s=0.01, max_attempts=2,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.value, {"v": 2})
            self.assertEqual(res.attempts, 2)
        finally:
            fake.stop()

    def test_blocking_outage_past_initial_deadline_within_grace_recovers_and_succeeds(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            client = Client(ServiceInfo(url=url, password="test-pw"))
            orig_forms = client.forms
            state = {"calls": 0}

            def flaky_forms(sid, ok404=False):
                state["calls"] += 1
                # Calls 1-2: normal running; calls 3-12 (~0.10s): ServiceUnavailable
                # (> timeout_s=0.06s, < unavailable_grace_s=0.50s); call 13: recovered
                # (still running); call 14+: session succeeded.
                if 3 <= state["calls"] <= 12:
                    raise ServiceUnavailable("transient restart")
                if state["calls"] == 14:
                    fake.turn(sid, "succeeded")
                return orig_forms(sid, ok404=ok404)

            client.forms = flaky_forms
            res = session_runner.run_blocking_session(
                client,
                directory=self.tmp,
                title="t",
                brief="hi",
                permissions=[],
                model=None,
                timeout_s=0.06,
                poll_interval_s=0.01,
                unavailable_grace_s=0.50,
            )
            self.assertTrue(res.ok, f"expected recovery instead of {res.error_kind}: {res.error_note}")
        finally:
            fake.stop()

    def test_blocking_outage_exceeding_grace_past_deadline_returns_service_unavailable(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            client = Client(ServiceInfo(url=url, password="test-pw"))

            def always_down_forms(sid, ok404=False):
                raise ServiceUnavailable("persistent outage")

            client.forms = always_down_forms
            res = session_runner.run_blocking_session(
                client,
                directory=self.tmp,
                title="t",
                brief="hi",
                permissions=[],
                model=None,
                timeout_s=0.04,
                poll_interval_s=0.01,
                unavailable_grace_s=0.08,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error_kind, "service_unavailable")
            self.assertEqual(res.error_note, "service unavailable: persistent outage")
        finally:
            fake.stop()

    def test_blocking_propagates_programming_errors(self):
        from unittest.mock import patch
        fake = FakeOpenCode()
        url = fake.start()
        try:
            client = Client(ServiceInfo(url=url, password="test-pw"))
            with patch.object(session_runner, "poll_session", side_effect=TypeError("bad arg")):
                with self.assertRaises(TypeError):
                    session_runner.run_blocking_session(
                        client,
                        directory=self.tmp,
                        title="t",
                        brief="hi",
                        permissions=[],
                        model=None,
                        timeout_s=1.0,
                        poll_interval_s=0.01,
                    )
        finally:
            fake.stop()


class SessionRunnerWaitForTurnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_wait_for_turn_returns_succeeded_and_failed_details(self):
        sid = self.client.create_session(self.tmp, "ok")
        self.fake.turn(sid, "succeeded")
        res = session_runner.wait_for_turn(
            self.client, sid, timeout_s=2.0, poll_interval_s=0.005,
        )
        self.assertEqual(res.state, "succeeded")
        self.assertEqual(res.note, "")

        sid2 = self.client.create_session(self.tmp, "fail")
        self.fake.state.sessions[sid2]["messages"].append({
            "type": "assistant",
            "error": {"type": "provider.quota", "message": "429: rate limit"},
        })
        self.fake.state.sessions[sid2]["messages"].append({"type": "idle", "outcome": "failed"})
        res2 = session_runner.wait_for_turn(
            self.client, sid2, timeout_s=2.0, poll_interval_s=0.005,
        )
        self.assertEqual(res2.state, "failed")
        self.assertEqual(res2.outcome, "failed")
        self.assertIn("429", res2.note)

    def test_wait_for_turn_interrupts_on_park_and_formats_note(self):
        sid = self.client.create_session(self.tmp, "park")
        self.fake.ask(sid, "Which color?")
        res = session_runner.wait_for_turn(
            self.client, sid, timeout_s=2.0, poll_interval_s=0.005,
            interrupt_on_park=True,
        )
        self.assertEqual(res.state, "parked")
        self.assertIn("Which color?", res.note)
        self.assertTrue(self.fake.interrupted(sid))

    def test_wait_for_turn_handles_grace_deadline_shift_and_exhaustion(self):
        sid = self.client.create_session(self.tmp, "grace")
        orig_forms = self.client.forms
        state = {"calls": 0}

        def flaky_forms(s, ok404=False):
            state["calls"] += 1
            if 3 <= state["calls"] <= 12:
                raise ServiceUnavailable("restart")
            if state["calls"] == 14:
                self.fake.turn(s, "succeeded")
            return orig_forms(s, ok404=ok404)

        self.client.forms = flaky_forms
        res = session_runner.wait_for_turn(
            self.client, sid, timeout_s=0.06, poll_interval_s=0.01,
            unavailable_grace_s=0.50,
        )
        self.assertEqual(res.state, "succeeded")

        def always_down(s, ok404=False):
            raise ServiceUnavailable("down")

        self.client.forms = always_down
        res2 = session_runner.wait_for_turn(
            self.client, sid, timeout_s=0.04, poll_interval_s=0.01,
            unavailable_grace_s=0.06,
        )
        self.assertEqual(res2.state, "service_unavailable")
        self.assertEqual(res2.error_text, "down")
        self.assertIn("down", res2.note)

    def test_wait_for_turn_propagates_programming_errors(self):
        from unittest.mock import patch
        sid = self.client.create_session(self.tmp, "bug")
        for exc in (TypeError("bad type"), RuntimeError("unexpected bug")):
            with patch.object(session_runner, "poll_session", side_effect=exc):
                with self.assertRaises(type(exc)):
                    session_runner.wait_for_turn(
                        self.client, sid, timeout_s=1.0, poll_interval_s=0.005,
                    )

    def test_wait_for_turn_returns_error_on_service_and_os_errors(self):
        from unittest.mock import patch
        sid = self.client.create_session(self.tmp, "ioerr")
        for exc in (ServiceError(500, "boom"), OSError("socket reset")):
            with patch.object(session_runner, "poll_session", side_effect=exc):
                res = session_runner.wait_for_turn(
                    self.client, sid, timeout_s=1.0, poll_interval_s=0.005,
                )
            self.assertEqual(res.state, "error")
            self.assertIn("service error:", res.note)
            self.assertEqual(res.error_text, str(exc))

    def test_wait_for_turn_interrupts_on_timeout(self):
        sid = self.client.create_session(self.tmp, "timeout")
        res = session_runner.wait_for_turn(
            self.client, sid, timeout_s=0.05, poll_interval_s=0.01,
            interrupt_on_timeout=True,
        )
        self.assertEqual(res.state, "timeout")
        self.assertIn("timed out", res.note)
        self.assertTrue(self.fake.interrupted(sid))


if __name__ == "__main__":
    unittest.main()
