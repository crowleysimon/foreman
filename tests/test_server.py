import dataclasses
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import harness
import install
import server
import appstate
import batch as batch_mod
import critique
import landing
import plans
import probe
import proposals
import registry
import repair
import summaries
import sweepbridge  # noqa: F401 — must come first: it appends sweep to sys.path
import state as sweep_state
from bundle import read_bundle, write_bundle
from device import Device, Refusal
from fake_opencode import FakeOpenCode
from harness import LiveServerTestCase
from opencode_client import Client, ServiceError, ServiceInfo, ServiceUnavailable
from proof import Step
from sweepbridge import Task, advance, load_queue, save_queue


class ApiTest(LiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in (self.tmp / "runs", self.tmp / "decisions"):
            if d.exists():
                shutil.rmtree(d)
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"
        harness.build_sample(appstate.RUNS_DIR / "run-1")

    def test_lists_runs(self):
        status, _h, body = self.request("GET", "/api/runs")
        self.assertEqual(status, 200)
        runs = json.loads(body)
        self.assertEqual(runs[0]["run_id"], "run-1")
        self.assertEqual(runs[0]["app"], "podcasts")

    def test_run_detail_carries_items_and_progress(self):
        status, _h, body = self.request("GET", "/api/runs/run-1")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["meta"]["source"], "human")
        self.assertEqual(len(d["items"]), 3)
        self.assertEqual(d["progress"], [0, 3])

    def test_screenshots_are_served_as_png(self):
        status, headers, body = self.request("GET", "/api/runs/run-1/shots/0001-home.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/png")
        self.assertGreater(len(body), 0)

    def test_missing_screenshot_is_404_not_a_crash(self):
        status, _h, _b = self.request("GET", "/api/runs/run-1/shots/9999-nope.png")
        self.assertEqual(status, 404)

    def test_unknown_run_is_404(self):
        status, _h, _b = self.request("GET", "/api/runs/nope")
        self.assertEqual(status, 404)

    def test_posting_a_decision_is_recorded(self):
        status, _h, body = self.request(
            "POST", "/api/runs/run-1/decisions",
            body=json.dumps({"shot_id": "run-1:0001", "kind": "clean", "note": ""}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        status, _h, body = self.request("GET", "/api/runs/run-1")
        self.assertEqual(json.loads(body)["progress"], [1, 3])

    def test_posting_a_trivial_dismissal_is_400(self):
        """Review Focus 3, over the wire."""
        status, _h, body = self.request(
            "POST", "/api/runs/run-1/decisions",
            body=json.dumps({"shot_id": "run-1:0002", "kind": "dismiss", "note": "x"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertIn(b"reason", body)

    def test_posting_an_unknown_kind_is_400(self):
        status, _h, _b = self.request(
            "POST", "/api/runs/run-1/decisions",
            body=json.dumps({"shot_id": "run-1:0002", "kind": "maybe", "note": "a real note here"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)

    def test_index_html_is_served(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"foreman", body.lower())
        self.assertIn("text/html", headers["content-type"])

    def test_broken_bundle_is_a_clear_error_not_a_traceback_get(self):
        """Present-but-unparseable bundle: 4xx, not a crash."""
        import shutil
        broken = self.tmp / "runs" / "run-bad"
        shutil.copytree(appstate.RUNS_DIR / "run-1", broken)
        (broken / "meta.json").write_text('{"app": ', encoding="utf-8")
        status, _h, body = self.request("GET", "/api/runs/run-bad")
        self.assertEqual(status, 400)
        self.assertIn(b"meta.json", body)

    def test_broken_bundle_is_a_clear_error_not_a_traceback_post(self):
        """Present-but-unparseable bundle: 4xx on POST too."""
        import shutil
        broken = self.tmp / "runs" / "run-bad"
        shutil.copytree(appstate.RUNS_DIR / "run-1", broken)
        (broken / "meta.json").write_text('{"app": ', encoding="utf-8")
        status, _h, body = self.request(
            "POST", "/api/runs/run-bad/decisions",
            body=json.dumps({"shot_id": "run-bad:0001", "kind": "clean", "note": ""}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertIn(b"meta.json", body)

    def test_metrics_returns_json_and_falls_back_on_bad_days(self):
        orig_l, orig_r = landing.LANDINGS_DIR, landing.REVERTS_DIR
        landing.LANDINGS_DIR = self.tmp / "landings"
        landing.REVERTS_DIR = self.tmp / "reverts"
        try:
            status, _h, body = self.request("GET", "/api/metrics?days=7")
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["days"], 7)

            status, _h, body = self.request("GET", "/api/metrics?days=bad")
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["days"], 30)
        finally:
            landing.LANDINGS_DIR = orig_l
            landing.REVERTS_DIR = orig_r

    def test_model_save_repaints_classifier_in_finally(self):
        status, _h, body = self.request("GET", "/static/js/rail.js")
        self.assertEqual(status, 200)
        rail = body.decode("utf-8")
        block = rail.split("MODEL.save = async () => {", 1)[1].split("MODEL.saveReviewer", 1)[0]
        finally_block = block.split("} finally {", 1)[1]
        self.assertIn("MODEL.repaintClassifier(MODEL.classifierCurrent);", finally_block)


class RemovedRoutesTest(LiveServerTestCase):
    """Finding 2: removed routes must appear in Review."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in (self.tmp / "runs", self.tmp / "decisions"):
            if d.exists():
                shutil.rmtree(d)
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"

    def test_removed_route_appears_in_items(self):
        harness.write_bundle_at(
            appstate.RUNS_DIR / "run-1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(appstate.RUNS_DIR / "run-2")
        status, _h, body = self.request("GET", "/api/runs/run-2")
        self.assertEqual(status, 200)
        d = json.loads(body)
        removed = [i for i in d["items"] if i.get("removed")]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0]["route"], "Queue")

    def test_removed_item_visible_without_show_unchanged(self):
        harness.write_bundle_at(
            appstate.RUNS_DIR / "run-1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(appstate.RUNS_DIR / "run-2")
        status, _h, body = self.request("GET", "/api/runs/run-2")
        self.assertEqual(status, 200)
        d = json.loads(body)
        removed = [i for i in d["items"] if i.get("removed")]
        self.assertEqual(len(removed), 1, "removed item should be in items without show_unchanged")

    def test_api_response_includes_prev_run_id(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        harness.build_sample(appstate.RUNS_DIR / "run-2")
        status, _h, body = self.request("GET", "/api/runs/run-2")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["prev_run_id"], "run-1")

    def test_removed_shot_image_served_from_previous_bundle(self):
        harness.write_bundle_at(
            appstate.RUNS_DIR / "run-1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(appstate.RUNS_DIR / "run-2")
        # The removed shot's image lives in run-1's shots/
        status, headers, body = self.request("GET", "/api/runs/run-1/shots/0004-queue.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/png")
        self.assertGreater(len(body), 0)

    def test_decision_on_removed_shot_is_accepted(self):
        harness.write_bundle_at(
            appstate.RUNS_DIR / "run-1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(appstate.RUNS_DIR / "run-2")
        # The removed shot's shot_id uses the current run's ID
        shot_id_val = "run-2:0004"
        status, _h, body = self.request(
            "POST", "/api/runs/run-2/decisions",
            body=json.dumps({"shot_id": shot_id_val, "kind": "confirm",
                             "note": "Queue screen dropped, confirmed as regression"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)


class PreviousBundleTest(LiveServerTestCase):
    """Finding 1: _previous_bundle must filter by app and sort by started."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in (self.tmp / "runs", self.tmp / "decisions"):
            if d.exists():
                shutil.rmtree(d)
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"

    def test_interleaved_apps_dont_cross_diff(self):
        """run-3 (podcasts) must diff against run-1 (podcasts), not run-2 (Clock).

        Clock has different routes, so if run-2 were used as predecessor,
        every podcasts route would appear as added (all changed).
        """
        clock_shots = [("0001-alarms.png", harness.PNG_1PX, "Alarms"),
                       ("0002-timers.png", harness.PNG_1PX, "Timers")]
        harness.write_bundle_at(appstate.RUNS_DIR / "run-1", app="podcasts",
                                started="2026-09-30T10:00:00Z")
        harness.write_bundle_at(appstate.RUNS_DIR / "run-2", app="Clock",
                                started="2026-09-30T10:05:00Z",
                                shots=clock_shots,
                                routes=["Alarms", "Timers"])
        harness.write_bundle_at(appstate.RUNS_DIR / "run-3", app="podcasts",
                                started="2026-09-30T10:10:00Z")
        status, _h, body = self.request("GET", "/api/runs/run-3")
        self.assertEqual(status, 200)
        d = json.loads(body)
        # With a correct predecessor (run-1, same app), all shots are unchanged.
        # With the buggy cross-app predecessor (run-2, Clock), they'd all be added.
        changed = [i for i in d["items"] if i["changed"]]
        self.assertEqual(changed, [], "shots should be unchanged vs same-app predecessor")

    def test_lexicographic_trap_does_not_pick_wrong_predecessor(self):
        """run-11's predecessor must be run-3 (chronological), not run-2 (lex).

        Lexicographically: run-1 < run-11 < run-2 < run-3.
        So the buggy code picks run-2 as run-11's predecessor.
        The correct chronological predecessor is run-3.
        """
        harness.write_bundle_at(appstate.RUNS_DIR / "run-1", app="podcasts",
                                started="2026-09-30T10:00:00Z")
        harness.write_bundle_at(appstate.RUNS_DIR / "run-2", app="podcasts",
                                started="2026-09-30T10:05:00Z")
        harness.write_bundle_at(appstate.RUNS_DIR / "run-3", app="podcasts",
                                started="2026-09-30T10:10:00Z")
        harness.write_bundle_at(appstate.RUNS_DIR / "run-11", app="podcasts",
                                started="2026-09-30T10:55:00Z")
        import server
        prev = server._previous_bundle("run-11")
        self.assertIsNotNone(prev)
        # Chronological predecessor of run-11 is run-3 (started 10:10).
        # Lexicographic bug picks run-2 (started 10:05).
        self.assertEqual(prev.meta.started, "2026-09-30T10:10:00Z")


class SecurityTest(LiveServerTestCase):
    """Localhost only, the same rule superpowers-kanban applies."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in (self.tmp / "runs", self.tmp / "decisions"):
            if d.exists():
                shutil.rmtree(d)
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"

    def test_foreign_origin_is_rejected(self):
        status, _h, _b = self.request(
            "GET", "/api/runs", headers={"Origin": "http://evil.example"}
        )
        self.assertEqual(status, 403)

    def test_localhost_subdomain_spoof_is_rejected(self):
        """Origin: http://localhost.evil.example must not pass."""
        status, _h, _b = self.request(
            "GET", "/api/runs", headers={"Origin": "http://localhost.evil.example"}
        )
        self.assertEqual(status, 403)

    def test_127_subdomain_spoof_is_rejected(self):
        """Origin: http://127.0.0.1.evil.example must not pass."""
        status, _h, _b = self.request(
            "GET", "/api/runs", headers={"Origin": "http://127.0.0.1.evil.example"}
        )
        self.assertEqual(status, 403)

    def test_foreign_host_header_is_rejected(self):
        """A foreign Host header with no Origin must be refused."""
        status, _h, _b = self.request(
            "GET", "/api/runs", headers={"Host": "evil.example"}
        )
        self.assertEqual(status, 403)

    def test_ipv6_loopback_host_header_is_accepted(self):
        for host in ("[::1]:8766", "[::1]"):
            status, _h, body = self.request(
                "GET", "/api/status", headers={"Host": host}
            )
            self.assertEqual(status, 200, (host, body))
        for host in ("[::2]:8766", "[::1", "[::1]evil.example",
                     "[::1]:", "[::1]:99999", "localhost:abc", "127.0.0.1:0"):
            status, _h, _b = self.request(
                "GET", "/api/status", headers={"Host": host}
            )
            self.assertEqual(status, 403, host)

    def test_legitimate_localhost_origin_is_accepted(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        status, _h, _b = self.request(
            "GET", "/api/runs", headers={"Origin": f"http://localhost:{self.port}"}
        )
        self.assertEqual(status, 200)

    def test_legitimate_127_origin_is_accepted(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        status, _h, _b = self.request(
            "GET", "/api/runs", headers={"Origin": f"http://127.0.0.1:{self.port}"}
        )
        self.assertEqual(status, 200)

    def test_matching_ipv6_and_default_port_origins_are_accepted(self):
        status, _h, _b = self.request(
            "GET", "/api/status",
            headers={"Host": f"[::1]:{self.port}",
                     "Origin": f"http://[::1]:{self.port}"},
        )
        self.assertEqual(status, 200)
        status, _h, _b = self.request(
            "GET", "/api/status",
            headers={"Host": "127.0.0.1", "Origin": "http://localhost"},
        )
        self.assertEqual(status, 200)

    def test_cross_port_origin_is_rejected(self):
        for method, path in (("GET", "/api/runs"), ("POST", "/api/queue/sync")):
            status, _h, _b = self.request(
                method, path,
                headers={"Host": f"127.0.0.1:{self.port}",
                         "Origin": "http://localhost:3000"},
            )
            self.assertEqual(status, 403, (method, path))
        status, _h, _b = self.request(
            "POST", "/api/queue/sync",
            headers={"Host": "127.0.0.1", "Origin": "http://localhost:8080"},
        )
        self.assertEqual(status, 403)
        status, _h, _b = self.request(
            "POST", "/api/queue/sync",
            headers={"Host": f"127.0.0.1:{self.port}",
                     "Origin": "http://127.0.0.1:notaport"},
        )
        self.assertEqual(status, 403)

    def test_sec_fetch_site_cross_site_is_rejected(self):
        for method, path in (("GET", "/api/status"), ("POST", "/api/queue/sync")):
            status, _h, _b = self.request(
                method, path, headers={"Sec-Fetch-Site": "cross-site"}
            )
            self.assertEqual(status, 403, (method, path))
        status, _h, _b = self.request(
            "GET", "/api/status", headers={"Sec-Fetch-Site": "same-origin"}
        )
        self.assertEqual(status, 200)

    def test_no_origin_no_host_is_accepted(self):
        """Non-browser clients send neither Origin nor Host."""
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        status, _h, _b = self.request("GET", "/api/runs")
        self.assertEqual(status, 200)

    def test_paths_cannot_escape_static(self):
        status, _h, _b = self.request("GET", "/static/../appstate.py")
        self.assertIn(status, (400, 404))

    def test_the_widened_static_route_refuses_dot_segments(self):
        """Task 9: one safe subdirectory level under /static (js/*.js) — raw
        and percent-encoded dot segments are refused, and no server source is
        ever returned."""
        for path in ("/static/js/../../server.py",
                     "/static/js/%2e%2e/server.py",
                     "/static/%2e%2e/server.py"):
            status, _h, body = self.request("GET", path)
            self.assertIn(status, (400, 404), path)
            self.assertNotIn(b"class Foreman", body, path)

    def test_path_traversal_ids_return_400(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        bad_gets = [
            "/api/runs/..",
            "/api/runs/.",
            "/api/runs/foo/shots/..png",
            "/api/runs/../shots/0001-home.png",
            "/api/batches/..",
            "/api/batches/../diff",
            "/api/batches/../entries/t1/live",
            "/api/critiques/../live",
            "/api/probes/../live",
            "/api/repairs/../live",
        ]
        for path in bad_gets:
            status, _h, body = self.request("GET", path)
            self.assertEqual(status, 400, (path, body))
        bad_posts = [
            "/api/runs/../decisions",
            "/api/batches/../entries/t1/abort",
            "/api/batches/../entries/t1/answer",
            "/api/critiques/../answer",
            "/api/probes/../answer",
            "/api/repairs/../answer",
            "/api/landings/../undo",
            "/api/landings/../propagate",
            "/api/patterns/../retire",
            "/api/patterns/../repropose/R",
        ]
        for path in bad_posts:
            status, _h, body = self.request("POST", path, body=b"{}")
            self.assertEqual(status, 400, (path, body))

    def test_symlink_escape_is_rejected_and_colon_task_id_is_allowed(self):
        orig_batches = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.tmp / "batches"
        try:
            outside = self.tmp / "outside.png"
            outside.write_bytes(harness.PNG_1PX)
            shots = appstate.RUNS_DIR / "esc" / "shots"
            shots.mkdir(parents=True)
            (shots / "0001-escape.png").symlink_to(outside)
            status, _h, _b = self.request("GET", "/api/runs/esc/shots/0001-escape.png")
            self.assertEqual(status, 400)
            status, _h, _b = self.request(
                "GET", "/api/batches/missing-batch/entries/Clock:review:abcd/live"
            )
            self.assertEqual(status, 404)
        finally:
            batch_mod.BATCH_DIR = orig_batches

    def test_batch_diff_rejects_git_flag_commits_and_shows_valid_sha(self):
        from test_landing import a_repo

        orig_batches = batch_mod.BATCH_DIR
        orig_cfg = registry.CONFIG_PATH
        batch_mod.BATCH_DIR = self.tmp / "batches"
        repo_path = a_repo(self.tmp)
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {"R": {"path": str(repo_path)}},
        }), encoding="utf-8")
        try:
            b = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
            batch_mod.save(b)
            sha = landing.pending_commits(repo_path)[0]["sha"]
            for bad in ("--stdin", "--all", f"{sha},--all", "not-a-sha"):
                status, _h, body = self.request(
                    "GET", f"/api/batches/{b.id}/diff?commits={bad}"
                )
                self.assertEqual(status, 400, (bad, body))
            status, _h, body = self.request(
                "GET", f"/api/batches/{b.id}/diff?commits={sha}"
            )
            self.assertEqual(status, 200, body)
            self.assertIn(b"commit ", body)
            self.assertIn(b"diff --git", body)
        finally:
            batch_mod.BATCH_DIR = orig_batches
            registry.CONFIG_PATH = orig_cfg

    def test_post_non_object_json_returns_400(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        paths = [
            "/api/proposals/sync",
            "/api/queue/sync",
            "/api/batches/dispatch",
            "/api/probes/start",
            "/api/critiques/start",
            "/api/queue/prove",
            "/api/plans/dispatch",
            "/api/plans/triage",
            "/api/plans/checklist",
            "/api/runs/run-1/decisions",
            "/api/repos/R/land",
            "/api/repos/R/revert",
            "/api/proposals/R:proposal:abc/deny",
        ]
        orig_cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {"R": {"path": str(self.tmp / "R")}},
        }), encoding="utf-8")
        try:
            for path in paths:
                status, _h, body = self.request(
                    "POST", path, body=b"[]",
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(status, 400, (path, body))
                self.assertIn(b"unparseable", body, path)
        finally:
            registry.CONFIG_PATH = orig_cfg

    def test_post_oversized_and_invalid_content_length(self):
        import http.client

        for path in ("/api/proposals/sync", "/api/queue/sync",
                     "/api/batches/dispatch", "/api/autopilot"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.putrequest("POST", path)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(1_048_576 + 1))
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 413, path)
            finally:
                conn.close()
        for bad_len in ("-1", "abc"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.putrequest("POST", "/api/queue/sync")
                conn.putheader("Content-Length", bad_len)
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400, bad_len)
            finally:
                conn.close()

    def test_security_headers_present_on_responses(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        expected = {
            "x-content-type-options": "nosniff",
            "x-frame-options": "DENY",
            "referrer-policy": "no-referrer",
            "content-security-policy": (
                "default-src 'self'; img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline'; script-src 'self'"
            ),
        }
        cases = [
            ("GET", "/", {}, 200),
            ("GET", "/static/style.css", {}, 200),
            ("GET", "/api/runs", {}, 200),
            ("GET", "/api/runs/run-1/shots/0001-home.png", {}, 200),
            ("GET", "/api/runs", {"Origin": "http://evil.example"}, 403),
        ]
        for method, path, hdrs, want_status in cases:
            status, headers, _b = self.request(method, path, headers=hdrs)
            self.assertEqual(status, want_status, (method, path, hdrs))
            for k, v in expected.items():
                self.assertEqual(headers.get(k), v, (method, path, k, headers))


import sweepbridge  # noqa: F401 — must come first: it appends sweep to sys.path
import state as sweep_state
from reviewfindings import findings_from_confirmations
from fixqueue import queue_rows, sync_repo


class QueueApiTest(LiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in ("runs", "decisions", "queues"):
            p = self.tmp / d
            if p.exists():
                shutil.rmtree(p)
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        sweep_state.FINDINGS_PATH = self.tmp / "findings.json"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"podcasts": {"path": str(self.tmp / "podcasts")}},
        }))
        harness.build_sample(appstate.RUNS_DIR / "run-1")

    def tearDown(self):
        from importlib import reload
        registry.CONFIG_PATH = self._config
        reload(sweep_state)
        reload(sweepbridge)

    def post_decision(self, shot_id, kind, note):
        status, _h, body = self.request(
            "POST", "/api/runs/run-1/decisions",
            body=json.dumps({"shot_id": shot_id, "kind": kind, "note": note}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)

    def test_sync_turns_confirmations_into_queue_rows(self):
        self.post_decision("run-1:0001", "confirm", "Hint bar overlaps the nav bar")
        self.post_decision("run-1:0002", "confirm", "hint bar overlaps  the nav bar")
        status, _h, body = self.request(
            "POST", "/api/queue/sync", body=json.dumps({"repo": "podcasts"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        rows = json.loads(body)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "review")
        self.assertEqual(rows[0]["citations"], 2)

    def test_queue_lists_rows_without_sync(self):
        self.post_decision("run-1:0001", "confirm", "Timer entry accepts an empty value")
        self.request("POST", "/api/queue/sync", body=json.dumps({"repo": "podcasts"}),
                     headers={"Content-Type": "application/json"})
        status, _h, body = self.request("GET", "/api/queue")
        self.assertEqual(status, 200)
        rows = json.loads(body)
        self.assertTrue(any(r["summary"] == "timer entry accepts an empty value" for r in rows))
        self.assertTrue(all(r["last_error"] == "" for r in rows),
                        "no batch ran this task; there is no refusal to show")

    def test_sync_does_not_dispatch_anything(self):
        """Constraint: nothing starts a worker. A sync must not change a task
        to in_progress."""
        self.post_decision("run-1:0001", "confirm", "Hint bar overlaps the nav bar")
        status, _h, body = self.request(
            "POST", "/api/queue/sync", body=json.dumps({"repo": "podcasts"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        for row in json.loads(body):
            self.assertEqual(row["status"], "pending")

    def test_clean_decisions_do_not_reach_the_queue(self):
        self.post_decision("run-1:0001", "clean", "")
        status, _h, body = self.request(
            "POST", "/api/queue/sync", body=json.dumps({"repo": "podcasts"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), [])

    def test_sync_of_an_unknown_repo_is_400(self):
        status, _h, _b = self.request(
            "POST", "/api/queue/sync", body=json.dumps({"repo": "Nope"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)

    def test_sync_unparseable_body_is_400_with_readable_body(self):
        """Constraint 7: unparseable raises, naming the file/record.
        The handler returns 400 with a human-readable body."""
        status, _h, body = self.request(
            "POST", "/api/queue/sync", body="{not json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertIn(b"unparseable", body)


class OverviewTest(LiveServerTestCase):
    """The rail's one cheap poll: the counts plus what needs the operator."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._proposals = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._critiques = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._landings = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._reverts = landing.REVERTS_DIR
        landing.REVERTS_DIR = self.dir / "reverts"
        import fieldnotes
        self._fieldnotes = fieldnotes
        self._fn_dir = fieldnotes.FIELD_NOTES_DIR
        fieldnotes.FIELD_NOTES_DIR = self.dir / "field_notes"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {"R": {"path": str(self.dir / "R")},
                     "S": {"path": str(self.dir / "S")}},
        }), encoding="utf-8")
        server.DEFAULT_CONTEXT.pending_cache.update(at=0.0, value=0)

    def tearDown(self):
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        proposals.PROPOSALS_DIR = self._proposals
        probe.PROBES_DIR = self._probes
        critique.CRITIQUE_DIR = self._critiques
        landing.LANDINGS_DIR = self._landings
        landing.REVERTS_DIR = self._reverts
        self._fieldnotes.FIELD_NOTES_DIR = self._fn_dir
        registry.CONFIG_PATH = self._config
        server.DEFAULT_CONTEXT.pending_cache.update(at=0.0, value=0)

    def test_overview_counts_and_needs_you(self):
        # registry: R, S; one parked batch, one pending queue task, one probe,
        # one running critique
        b = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="parked",
                                question={"title": "Which way?"}),))
        batch_mod.save(b)
        save_queue("S", [Task(id="S:t9", repo="S", rule_id="rule",
                              severity="S2", finding_id="S:t9", summary="s",
                              evidence=(), attempts=1, status="pending")])
        probe.save(probe.Probe(id="R-probe", app="R", session_id="sid",
                               status="done", note="", question=None,
                               started="2026-10-05T00:00:00Z", bundle="b"))
        probe.save(probe.Probe(id="R-probe-running", app="R", session_id="sid2",
                               status="running", note="", question=None,
                               started="2026-10-05T00:00:00Z", bundle=""))
        critique.save(critique.Critique(
            id="S-20261005T000000Z", repo="S", session_id="sid3",
            status="running", note="", question=None,
            started="2026-10-05T00:00:00Z", bundle="b"))
        s, _, body = self.request("GET", "/api/overview")
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        self.assertEqual(d["counts"]["queue_pending"], 1)
        self.assertEqual(d["counts"]["probes_active"], 1)
        self.assertEqual(d["counts"]["critiques_active"], 1)
        self.assertEqual(d["counts"]["needs_you"], 1)
        self.assertEqual(d["needs_you"][0]["kind"], "batch")
        self.assertEqual(d["needs_you"][0]["app"], "R")
        self.assertEqual(d["needs_you"][0]["task"], "R:t1")
        self.assertEqual(d["needs_you"][0]["title"], "Which way?")

    def test_a_landing_counts_apart_from_runs(self):
        """Feedback fix: a land used to light the Runs badge while Runs lists
        batches only. runs_active stays a batch count; the landing gets its
        own count so the rail can mark the Landing item instead."""
        server.DEFAULT_CONTEXT.landing.add("R")
        try:
            s, _, body = self.request("GET", "/api/overview")
            self.assertEqual(s, 200, body)
            d = json.loads(body)
            self.assertEqual(d["counts"]["runs_active"], 0)
            self.assertEqual(d["counts"]["landings_active"], 1)
        finally:
            server.DEFAULT_CONTEXT.landing.discard("R")

    def test_runs_active_counts_active_batches_only(self):
        """A live batch is a run; a landing and a hand proof waiting for the
        prover beside it are not folded into the same number."""
        b = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="running"),))
        batch_mod.save(b)
        server.DEFAULT_CONTEXT.landing.add("S")
        server.DEFAULT_CONTEXT.hand_prove_waiting.add("S")
        try:
            s, _, body = self.request("GET", "/api/overview")
            self.assertEqual(s, 200, body)
            d = json.loads(body)
            self.assertEqual(d["counts"]["runs_active"], 1)
            self.assertEqual(d["counts"]["landings_active"], 1)
        finally:
            server.DEFAULT_CONTEXT.landing.discard("S")
            server.DEFAULT_CONTEXT.hand_prove_waiting.discard("S")

    def test_overview_counts_live_runs_and_waiting_batches_apart(self):
        """Queued dispatch: runs_active is the live metric, and a batch whose
        entries are all queued is runs_queued -- waiting for a slot, not
        running. A batch with a live entry is only ever active."""
        q = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
        batch_mod.save(q)                          # entries default to queued
        live = batch_mod.new_batch("S", ["S:t1", "S:t2"], "2026-10-05T00:00:00Z")
        batch_mod.save(dataclasses.replace(live, entries=(
            dataclasses.replace(live.entries[0], status="running"),
            live.entries[1],)))
        s, _, body = self.request("GET", "/api/overview")
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        self.assertEqual(d["counts"]["runs_active"], 1,
                         "only S owns a live entry")
        self.assertEqual(d["counts"]["runs_queued"], 1,
                         "R's batch waits for a slot")

    def test_overview_reports_the_token_clock(self):
        """The rail's badge: the DeepSeek pricing state and the minute it
        flips, alongside the counts."""
        s, _, body = self.request("GET", "/api/overview")
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        p = d["pricing"]
        self.assertIn(p["state"], ("working", "overtime"))
        self.assertRegex(p["until"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00Z$")


class WorkLogCommandTest(unittest.TestCase):
    """The work-branch log the summary keys on: a user-level git config must
    not be able to change it (`format.pretty=oneline` would hide
    `commit <sha>`), and a log that failed is not something to summarise."""

    def setUp(self):
        from test_landing import a_repo

        self.dir = Path(tempfile.mkdtemp())
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps(
            {"apps": {"R": {"path": str(self.repo)}}}), encoding="utf-8")

    def tearDown(self):
        registry.CONFIG_PATH = self._config

    def test_a_user_pretty_config_cannot_hide_the_commits(self):
        """A repo- or user-level format.pretty=oneline must not make
        `_has_commits` read a real log as empty and silently 404."""
        subprocess.run(["git", "-C", str(self.repo), "config",
                        "format.pretty", "oneline"], check=True)
        text = server._repo_diff_text("R")
        self.assertTrue(text.startswith("commit "), text[:120])
        self.assertTrue(server._has_commits(text))

    def test_the_log_command_pins_color_and_pretty(self):
        """The command construction itself: color off and pretty medium (the
        `git log` default), so `--stat --patch` output is not altered."""
        calls = []
        real = server.subprocess

        class Out:
            stdout = "commit abc\n"
            stderr = ""

        class Fake:
            @staticmethod
            def run(argv, **kwargs):
                calls.append(argv)
                return Out()

        server.subprocess = Fake
        try:
            server._repo_diff_text("R")
        finally:
            server.subprocess = real
        self.assertEqual(
            calls[0],
            ["git", "-C", str(self.repo),
             "-c", "color.ui=false", "-c", "format.pretty=medium",
             "log", "--stat", "--patch",
             f"{landing.base_branch(self.repo)}..{landing.WORK_BRANCH}"])


class SummaryRoutesTest(LiveServerTestCase):
    """The cached summary routes: GET the record, POST to generate one."""

    def setUp(self):
        from test_landing import a_repo

        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        self._summaries = summaries.SUMMARIES_DIR
        summaries.SUMMARIES_DIR = self.dir / "summaries"
        self._ann = summaries.ANNOTATIONS_PATH
        summaries.ANNOTATIONS_PATH = self.dir / "annotations.json"
        self._root = appstate.FOREMAN_ROOT
        appstate.FOREMAN_ROOT = self.dir
        self._env = os.environ.pop("DEEPSEEK_API_KEY", None)
        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps(
            {"apps": {"R": {"path": str(self.repo)}}}), encoding="utf-8")

        self.calls = []
        self.finished = 0
        self.posts = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self._transport = summaries.call_opencode
        self._ensure = server.ensure_service
        self._client = server.client
        server.ensure_service = lambda: True
        server.client = lambda: object()

        def fake(system, user, model, cli):
            self.calls.append({"system": system, "user": user,
                               "model": model, "client": cli})
            self.started.set()
            try:
                self.release.wait(timeout=10)
            finally:
                self.finished += 1
            return '{"what": "w", "check": ["c"]}'

        summaries.call_opencode = fake

    def tearDown(self):
        # Let any in-flight generation finish before the paths move back:
        # a lingering thread must not write into the real summaries dir.
        self.release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (len(self.calls) >= self.posts
                    and self.finished >= len(self.calls)):
                break
            time.sleep(0.005)
        summaries.call_opencode = self._transport
        server.ensure_service = self._ensure
        server.client = self._client
        summaries.SUMMARIES_DIR = self._summaries
        summaries.ANNOTATIONS_PATH = self._ann
        appstate.FOREMAN_ROOT = self._root
        if self._env is not None:
            os.environ["DEEPSEEK_API_KEY"] = self._env
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        registry.CONFIG_PATH = self._config

    def poll_summary(self):
        """Bounded GET poll until generation settles; never sleeps long."""
        deadline = time.monotonic() + 5
        while True:
            s, _, body = self.request("GET", "/api/repos/R/summary")
            if s == 200 and json.loads(body)["status"] != "generating":
                return s, body
            if time.monotonic() > deadline:
                return s, body
            time.sleep(0.01)

    def test_get_before_any_generation_is_404(self):
        s, _, body = self.request("GET", "/api/repos/R/summary")
        self.assertEqual(s, 404)
        self.assertIn(b"no summary yet", body)

    def test_post_when_opencode_unavailable_is_503(self):
        server.ensure_service = lambda: False
        s, _, body = self.request("POST", "/api/repos/R/summary", None)
        self.assertEqual(s, 503)
        self.assertIn(b"OpenCode service unavailable", body)

    def _one_matching_task(self):
        """A queue task and a done batch entry whose proof is the pending fix."""
        sha = landing.pending_commits(self.repo)[0]["sha"]
        save_queue("R", [Task(id="R:t1", repo="R", rule_id="rule-1",
                              severity="S2", finding_id="R:t1",
                              summary="held keys fired twice", evidence=(),
                              attempts=1, status="pending")])
        b = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
        b = dataclasses.replace(
            b, gate={"passed": True, "reason": "both invocations green"},
            entries=(dataclasses.replace(b.entries[0], status="done",
                                         proof={"commit": sha}),))
        batch_mod.save(b)
        return sha

    def test_post_generates_once_and_get_returns_the_record(self):
        sha = self._one_matching_task()

        s, _, body = self.request("POST", "/api/repos/R/summary", None)
        self.assertEqual(s, 202, body)
        self.posts += 1
        self.assertTrue(self.started.wait(timeout=5),
                        "the transport was never called")
        # A second POST while the first generation is in flight must not
        # start a second call: it sees the generating record and 202s again.
        s, _, body = self.request("POST", "/api/repos/R/summary", None)
        self.assertEqual(s, 202, body)
        self.release.set()

        s, body = self.poll_summary()
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        self.assertEqual(d["repo"], "R")
        self.assertEqual(d["status"], "ready")
        self.assertEqual(d["shas"], [sha])
        self.assertEqual(d["text"], {"what": "w", "check": ["c"]})
        self.assertEqual(d["provenance"]["gate"], "passed")
        self.assertEqual(d["provenance"]["source"], "rule-1")
        self.assertEqual(d["meta"]["model"], registry.DEFAULT_MODEL)
        self.assertEqual(len(self.calls), 1)
        # The prompt carried the facts, not just the diff.
        self.assertIn("fix(R): t1", self.calls[0]["user"])
        self.assertIn("held keys fired twice", self.calls[0]["user"])
        self.assertEqual(self.calls[0]["model"], registry.parse_model(registry.DEFAULT_MODEL))
        # A ready record is served, not regenerated.
        s, _, body = self.request("POST", "/api/repos/R/summary", None)
        self.assertEqual(s, 200, body)
        self.assertEqual(json.loads(body)["status"], "ready")
        self.assertEqual(len(self.calls), 1)

    def test_a_corrupt_record_is_a_named_error_not_a_dropped_connection(self):
        """A malformed file in SUMMARIES_DIR answers 400 naming the record,
        like the other strict stores, instead of raising through the handler
        and dropping the connection."""
        self._one_matching_task()
        text = server._repo_diff_text("R")
        key = summaries.key_for("R", summaries.diff_sha(text))
        path = summaries.SUMMARIES_DIR / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        s, _, body = self.request("GET", "/api/repos/R/summary")
        self.assertEqual(s, 400, body)
        self.assertIn(path.name.encode(), body)

    def test_force_starts_a_second_generation(self):
        (self.dir / "secrets.json").write_text(
            json.dumps({"deepseek_api_key": "k1"}), encoding="utf-8")
        self._one_matching_task()

        s, _, body = self.request("POST", "/api/repos/R/summary", None)
        self.assertEqual(s, 202, body)
        self.posts += 1
        self.assertTrue(self.started.wait(timeout=5))
        self.release.set()
        s, body = self.poll_summary()
        self.assertEqual(s, 200, body)
        self.assertEqual(len(self.calls), 1)

        self.started.clear()
        s, _, body = self.request("POST", "/api/repos/R/summary",
                                  json.dumps({"force": True}), HTTP)
        self.assertEqual(s, 202, body)
        self.posts += 1
        self.assertTrue(self.started.wait(timeout=5))
        self.release.set()
        s, body = self.poll_summary()
        self.assertEqual(s, 200, body)
        self.assertEqual(len(self.calls), 2)

    def test_an_empty_work_branch_is_404_and_never_generates(self):
        from test_landing import git

        repo = self.dir / "E"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n")
        git(repo, "add", "X.kt")
        git(repo, "commit", "-qm", "init")
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {"R": {"path": str(self.repo)}, "E": {"path": str(repo)}},
        }), encoding="utf-8")
        s, _, body = self.request("GET", "/api/repos/E/summary")
        self.assertEqual(s, 404)
        self.assertIn(b"nothing to summarise", body)
        s, _, body = self.request("POST", "/api/repos/E/summary", None)
        self.assertEqual(s, 404)
        self.assertIn(b"nothing to summarise", body)
        self.assertEqual(self.calls, [])

    def test_unknown_repo_is_404(self):
        s, _, body = self.request("POST", "/api/repos/Nope/summary", None)
        self.assertEqual(s, 404)
        self.assertIn(b"no such repo", body)


if __name__ == "__main__":
    unittest.main()

class BatchApiTest(LiveServerTestCase):
    """The list the partner scans. One row per fix, with its risk column."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        import batch as batch_mod
        from batch import Entry, new_batch, save
        batch_mod.BATCH_DIR = self.tmp / "batches"
        if batch_mod.BATCH_DIR.exists():
            shutil.rmtree(batch_mod.BATCH_DIR)
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        save(type(b)(
            id=b.id, repo=b.repo, started=b.started, gate=None,
            entries=(Entry(task_id="t1", repo="Clock", status="done", note="",
                           proof={"task_id": "t1", "repo": "Clock",
                                  "red": {"command": "c", "exit_code": 1,
                                          "test_count": 8, "failures": 2},
                                  "green": {"command": "c", "exit_code": 0,
                                            "test_count": 8, "failures": 0},
                                  "mutation": {"count": 1, "landed": True},
                                  "files_changed": ["A.kt"], "tests_added": 0,
                                  "tests_removed": 2, "out_of_scope": [],
                                  "commit": "abc1234", "clean_tree": True,
                                  "attempts": 1}),),
        ))

    def test_the_batch_list_has_the_counts_the_screen_needs(self):
        status, _h, body = self.request("GET", "/api/batches")
        self.assertEqual(status, 200)
        rows = json.loads(body)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["done"], 1)
        self.assertEqual(rows[0]["total"], 1)

    def test_the_list_says_whether_a_batch_is_running(self):
        """So the tab can refresh itself and answer 'is it doing anything?'"""
        _s, _h, body = self.request("GET", "/api/batches")
        self.assertIn("running", json.loads(body)[0])

    def test_the_batch_detail_carries_risk_signals(self):
        _s, _h, body = self.request("GET", "/api/batches")
        bid = json.loads(body)[0]["id"]
        status, _h, body = self.request("GET", f"/api/batches/{bid}")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(len(d["entries"]), 1)
        self.assertTrue(any(s["level"] == "warn" for s in d["entries"][0]["signals"]),
                        d["entries"][0]["signals"])

    def test_an_unknown_batch_is_404(self):
        status, _h, _b = self.request("GET", "/api/batches/nope")
        self.assertEqual(status, 404)

    def test_a_path_cannot_escape_the_batch_directory(self):
        status, _h, _b = self.request("GET", "/api/batches/..%2f..%2fetc%2fpasswd")
        self.assertIn(status, (400, 404))


class DispatchRouteTest(LiveServerTestCase):
    """The dispatch button. The route only queues -- the poll tick starts the
    first entry -- so these tests pin the 202/queued contract and the route's
    refusals."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in ("runs", "decisions", "queues", "batches", "critiques", "proposals", "landings", "dev"):
            p = self.tmp / d
            if p.exists():
                shutil.rmtree(p)
        self._batch_dir = batch_mod.BATCH_DIR
        self._runs_dir = appstate.RUNS_DIR
        self._decisions_dir = appstate.DECISIONS_DIR
        self._crit_dir = critique.CRITIQUE_DIR
        self._prop_dir = proposals.PROPOSALS_DIR
        self._land_dir = landing.LANDINGS_DIR
        batch_mod.BATCH_DIR = self.tmp / "batches"
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        proposals.PROPOSALS_DIR = self.tmp / "proposals"
        landing.LANDINGS_DIR = self.tmp / "landings"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        sweep_state.FINDINGS_PATH = self.tmp / "findings.json"
        self._config = registry.CONFIG_PATH
        # A real repo on a work branch: the route starts a real session now.
        repo = self.tmp / "dev" / "podcasts"
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "work")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "x").write_text("x")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"podcasts": {"path": str(repo)}},
        }))
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        registry.CONFIG_PATH = self._config
        batch_mod.BATCH_DIR = self._batch_dir
        appstate.RUNS_DIR = self._runs_dir
        appstate.DECISIONS_DIR = self._decisions_dir
        critique.CRITIQUE_DIR = self._crit_dir
        proposals.PROPOSALS_DIR = self._prop_dir
        landing.LANDINGS_DIR = self._land_dir
        from importlib import reload
        reload(sweep_state)
        reload(sweepbridge)

    def post(self, body):
        return self.request("POST", "/api/batches/dispatch",
                            body=json.dumps(body),
                            headers={"Content-Type": "application/json"})

    def synced_task(self):
        from decisions import make_decision
        d = make_decision(shot_id="run-1:0001", run_id="run-1", app="podcasts",
                          route="Home", kind="confirm",
                          note="hint bar overlaps the nav bar", at="t")
        sync_repo("podcasts", findings_from_confirmations("podcasts", [d])[0])
        return load_queue("podcasts")[0]

    def test_an_unknown_repo_is_400(self):
        status, _h, _b = self.post({"repo": "Nope"})
        self.assertEqual(status, 400)

    def test_nothing_to_dispatch_is_400(self):
        """'podcasts' is registered but has an empty queue."""
        status, _h, body = self.post({"repo": "podcasts"})
        self.assertEqual(status, 400)
        self.assertIn(b"nothing", body)

    def test_a_dispatch_returns_202_and_leaves_the_entry_queued(self):
        self.synced_task()
        status, _h, body = self.post({"repo": "podcasts"})
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body)["tasks"], 1)
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual(b.entries[0].status, "queued")
        self.assertEqual(b.entries[0].session_id, "")
        self.assertEqual(self.fake.sessions(), [])
        # The poll loop owns starting; one tick starts exactly one session.
        server.tick()
        b = batch_mod.load(b.id)
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(len(self.fake.sessions()), 1)

    def test_a_running_batch_refuses_a_second_one(self):
        from batch import Entry, new_batch, save
        b = new_batch("podcasts", ["Clock:review:x"], "2026-10-01T10:00:00Z")
        save(type(b)(id=b.id, repo=b.repo, started=b.started, gate=None,
                     entries=(Entry(task_id="Clock:review:x", repo="podcasts",
                                    status="running", note="", proof=None),)))
        status, _h, body = self.post({"repo": "podcasts"})
        self.assertEqual(status, 409, body)


class StartupReconcileTest(unittest.TestCase):
    """A restart re-attaches live sessions. One batch whose app has left the
    registry must not stop every other app's reconciliation."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R")}},
        }))
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self.client = Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        registry.CONFIG_PATH = self._config

    def _batch(self, repo, task_id, status, session_id=""):
        from batch import Entry, new_batch, save
        b = new_batch(repo, [task_id], "2026-10-04T10:00:00Z")
        save(type(b)(id=b.id, repo=b.repo, started=b.started, gate=None,
                     entries=(Entry(task_id=task_id, repo=repo, status=status,
                                    note="", proof=None,
                                    session_id=session_id),)))
        return b

    def test_a_batch_for_an_unregistered_app_does_not_stop_the_pass(self):
        save_queue("Ghost", [a_task(task_id="g1", repo="Ghost")])
        ghost = self._batch("Ghost", "g1", "starting", "ses_ghost")
        sid = self.client.create_session(self.dir / "R", "foreman: R t1")
        self.fake.turn(sid)         # the turn ended while foreman was down
        live = self._batch("R", "t1", "running", sid)

        touched = server.startup_reconcile(self.client)

        self.assertEqual(touched, 1, "the live batch is refreshed")
        self.assertEqual(batch_mod.load(live.id).entries[0].status, "proving")
        failed = batch_mod.load(ghost.id).entries[0]
        self.assertEqual(failed.status, "failed")
        self.assertIn("not a git repository", failed.note)

    def test_an_unparseable_registry_is_named_and_does_not_crash(self):
        import contextlib
        import io
        registry.CONFIG_PATH.write_text("{not json", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            touched = server.startup_reconcile(self.client)
        self.assertEqual(touched, 0)
        self.assertIn(str(registry.CONFIG_PATH), out.getvalue())
        self.assertIn("foreman:", out.getvalue())

    def test_a_stranded_proving_entry_is_failed_and_frees_the_repo(self):
        """A restart mid-proof must not strand the batch: the prover thread
        is gone with the process, and a `proving` row left behind keeps the
        repo busy forever. Startup fails it by name so Landing works again."""
        import runner
        repo = self.dir / "R"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "work")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n")
        git(repo, "add", "X.kt")
        git(repo, "commit", "-qm", "init")
        wt = runner.ensure_worktree("R", repo)
        b = self._batch("R", "t1", "proving", "")
        (wt / "X.kt").write_text("half a proof\n")
        touched = server.startup_reconcile(self.client)
        self.assertEqual(touched, 1)
        got = batch_mod.load(b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertEqual(got.note,
                         "interrupted by a restart before the proof recorded")
        self.assertNotIn("R", server.DEFAULT_ORCHESTRATOR.busy_repos(),
                         "a stranded proof must not keep the repo busy")
        self.assertFalse(wt.exists(),
                         "startup reconciliation prunes the orphaned worktree")
        self.assertEqual(git(repo, "status", "--porcelain"), "",
                         "primary checkout stays clean")

    def test_serve_reconciles_stranded_proofs_with_the_service_down(self):
        """The incident's restart: OpenCode down and a proving entry stranded.
        serve() skipped startup_reconcile entirely when safe_client() was
        None, so the entry kept its repo busy until the service returned --
        which may be never. The client-free pass must run regardless."""
        import contextlib
        import io
        import runner
        from unittest.mock import patch

        repo = self.dir / "R"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "work")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n")
        git(repo, "add", "X.kt")
        git(repo, "commit", "-qm", "init")
        wt = runner.ensure_worktree("R", repo)
        b = self._batch("R", "t1", "proving", "")
        (wt / "X.kt").write_text("half a proof\n")

        class FakeThread:
            def __init__(self, target=None, daemon=None):
                pass

            def start(self):
                pass

        class FakeServer:
            def __init__(self, addr, handler):
                pass

            def serve_forever(self):
                pass

        with patch.object(server, "ensure_service", lambda: False), \
                patch.object(server, "safe_client", lambda: None), \
                patch.object(server, "startup_landings", lambda: 0), \
                patch.object(server, "ThreadingHTTPServer", FakeServer), \
                patch.object(server.threading, "Thread", FakeThread), \
                contextlib.redirect_stdout(io.StringIO()):
            server.serve()
        got = batch_mod.load(b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertEqual(got.note,
                         "interrupted by a restart before the proof recorded")
        self.assertNotIn("R", server.DEFAULT_ORCHESTRATOR.busy_repos(),
                         "a stranded proof must not keep the repo busy")
        self.assertFalse(wt.exists(),
                         "startup reconciliation prunes the orphaned worktree")
        self.assertEqual(git(repo, "status", "--porcelain"), "",
                         "primary checkout stays clean")


class BriefRouteTest(LiveServerTestCase):
    """The Copy brief button. The server generates it with the same function
    the dispatcher uses, so the two paths cannot drift."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        from fixqueue import sync_repo
        from reviewfindings import findings_from_confirmations
        from decisions import make_decision
        for d in ("runs", "decisions", "queues"):
            p = self.tmp / d
            if p.exists():
                shutil.rmtree(p)
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        sweep_state.FINDINGS_PATH = self.tmp / "findings.json"
        self.repo_root = self.tmp / "podcasts"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"podcasts": {"path": str(self.repo_root)}},
        }))
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        d = make_decision(shot_id="run-1:0001", run_id="run-1", app="podcasts",
                          route="Home", kind="confirm",
                          note="hint bar overlaps the nav bar", at="t")
        sync_repo("podcasts", findings_from_confirmations("podcasts", [d])[0])

    def tearDown(self):
        from importlib import reload
        registry.CONFIG_PATH = self._config
        reload(sweep_state)
        reload(sweepbridge)

    def test_the_brief_route_returns_the_same_text_as_brief_for(self):
        from dispatch import brief_for
        from sweepbridge import load_queue
        task = load_queue("podcasts")[0]
        status, _h, body = self.request(
            "GET", "/api/queue/brief?task=" + task.id)
        self.assertEqual(status, 200)
        self.assertEqual(body.decode(), brief_for(task, self.repo_root))

    def test_an_unknown_task_is_404(self):
        status, _h, _b = self.request("GET", "/api/queue/brief?task=nope")
        self.assertEqual(status, 404)

    def test_the_queue_rows_carry_the_task_id_for_the_button(self):
        status, _h, body = self.request("GET", "/api/queue")
        self.assertEqual(status, 200)
        self.assertTrue(all("id" in row for row in json.loads(body)))


class ProveRouteTest(LiveServerTestCase):
    """The Prove button. It must refuse the same things the CLI does, because
    it calls the same function."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        from fixqueue import sync_repo
        from reviewfindings import findings_from_confirmations
        from decisions import make_decision
        for d in ("runs", "decisions", "queues", "batches", "podcasts"):
            p = self.tmp / d
            if p.exists():
                shutil.rmtree(p)
        batch_mod.BATCH_DIR = self.tmp / "batches"
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.DECISIONS_DIR = self.tmp / "decisions"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        sweep_state.FINDINGS_PATH = self.tmp / "findings.json"
        self.repo_root = self.tmp / "podcasts"
        self.repo_root.mkdir()
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"podcasts": {"path": str(self.repo_root)}},
        }))
        harness.build_sample(appstate.RUNS_DIR / "run-1")
        d = make_decision(shot_id="run-1:0001", run_id="run-1", app="podcasts",
                          route="Home", kind="confirm", note="a real defect", at="t")
        sync_repo("podcasts", findings_from_confirmations("podcasts", [d])[0])

    def tearDown(self):
        from importlib import reload
        registry.CONFIG_PATH = self._config
        drain_prove_queue()
        reload(sweep_state)
        reload(sweepbridge)

    def test_an_unknown_task_is_400(self):
        status, _h, _b = self.request(
            "POST", "/api/queue/prove", body=json.dumps({"repo": "podcasts", "task": "nope"}),
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_an_unknown_repo_is_400(self):
        status, _h, _b = self.request(
            "POST", "/api/queue/prove", body=json.dumps({"repo": "Nope", "task": "t"}),
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_a_prove_is_queued_and_records_a_batch(self):
        task = load_queue("podcasts")[0]
        status, _h, body = self.request(
            "POST", "/api/queue/prove",
            body=json.dumps({"repo": "podcasts", "task": task.id}),
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 202, body)
        key, job, needs_service = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
        server.DEFAULT_CONTEXT.prove_queued.discard(key)
        job(None if not needs_service else server.safe_client())
        self.assertTrue(batch_mod.list_batches())
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual(b.entries[0].status, "failed")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True).stdout


def a_task(task_id="t1", repo="R", summary="a real defect"):
    return Task(id=task_id, repo=repo, rule_id="review", severity="S2",
                finding_id=task_id, summary=summary,
                evidence=(("shot", "run-1:0001", summary),),
                attempts=0, status="pending")


def drain_prove_queue():
    """Leave no queued Gradle work behind for the next test class."""
    while not server.DEFAULT_CONTEXT.prove_queue.empty():
        key, _job, _needs = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
        server.DEFAULT_CONTEXT.prove_queued.discard(key)
    server.DEFAULT_CONTEXT.hand_prove_waiting.clear()


HTTP = {"Content-Type": "application/json"}


class ModelRoutesTest(LiveServerTestCase):
    """The model picker's API: the current ref plus the tool-capable catalog,
    and a validated write that lands in foreman.json."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 3,
            "model": "deepseek/deepseek-flash#max",
            "apps": {"R": {"path": str(self.dir / "R")}},
        }), encoding="utf-8")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=self.url,
                                                   password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        registry.CONFIG_PATH = self._config

    def post_model(self, value):
        return self.request("POST", "/api/models",
                            json.dumps({"model": value}), HTTP)

    def test_models_returns_the_current_ref_and_tool_capable_options(self):
        status, _h, body = self.request("GET", "/api/models")
        self.assertEqual(status, 200, body)
        d = json.loads(body)
        self.assertEqual(d["current"], "deepseek/deepseek-flash#max")
        self.assertEqual(d["error"], "")
        providers = {p["id"]: p["models"] for p in d["providers"]}
        self.assertEqual(set(providers), {"deepseek", "opencode"})
        self.assertEqual(providers["deepseek"][0]["id"], "deepseek-flash")
        self.assertEqual(providers["deepseek"][0]["variants"], ["none", "max"])
        self.assertEqual([m["id"] for m in providers["opencode"]],
                         ["gpt-6.1-sol"],
                         "non-tool and inactive models are not selectable")

    def test_setting_a_model_persists_it_and_preserves_the_rest(self):
        status, _h, body = self.post_model("opencode/gpt-6.1-sol#high")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["model"], "opencode/gpt-6.1-sol#high")
        raw = json.loads(registry.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw["model"], "opencode/gpt-6.1-sol#high")
        self.assertEqual(raw["max_concurrent"], 3)
        self.assertEqual(raw["apps"]["R"]["path"], str(self.dir / "R"))
        self.assertEqual(registry.load().model,
                         {"providerID": "opencode", "id": "gpt-6.1-sol",
                          "variant": "high"})

    def test_an_unknown_model_is_refused_without_writing(self):
        before = registry.CONFIG_PATH.read_text(encoding="utf-8")
        status, _h, body = self.post_model("opencode/nope")
        self.assertEqual(status, 400, body)
        self.assertIn(b"unknown model", body)
        self.assertEqual(registry.CONFIG_PATH.read_text(encoding="utf-8"),
                         before)

    def test_a_model_without_tools_is_refused(self):
        status, _h, body = self.post_model("opencode/fledge-alpha-free")
        self.assertEqual(status, 400, body)
        self.assertIn(b"tool", body)

    def test_a_variant_the_model_does_not_have_is_refused(self):
        status, _h, body = self.post_model("opencode/gpt-6.1-sol#max")
        self.assertEqual(status, 400, body)
        self.assertIn(b"variant", body)

    def test_malformed_bodies_are_refused(self):
        for body in (b"{not json", json.dumps([]), json.dumps({}),
                     json.dumps({"model": 5})):
            with self.subTest(body=body):
                status, _h, _b = self.request("POST", "/api/models", body, HTTP)
                self.assertEqual(status, 400)

    def test_an_unreachable_service_refuses_the_change(self):
        server.client = lambda: Client(
            ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=0.2)
        status, _h, body = self.post_model("opencode/gpt-6.1-sol")
        self.assertEqual(status, 503, body)
        raw = json.loads(registry.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw["model"], "deepseek/deepseek-flash#max")

    def test_models_reports_an_unreachable_catalog_without_losing_current(self):
        server.client = lambda: Client(
            ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=0.2)
        status, _h, body = self.request("GET", "/api/models")
        self.assertEqual(status, 200, body)
        d = json.loads(body)
        self.assertEqual(d["current"], "deepseek/deepseek-flash#max")
        self.assertEqual(d["providers"], [])
        self.assertIn("unavailable", d["error"])


class SessionServerTest(LiveServerTestCase):
    """The session flow over the wire: dispatch, guard, cap, abort, status."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        # Cap math counts critiques and probes too: isolate them, or a live
        # record on the development machine moves the cap under these tests.
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {n: {"path": str(self.dir / n)} for n in ("R", "S", "T")},
        }))
        for name in ("R", "S", "T"):
            repo = self.dir / name
            repo.mkdir()
            git(repo, "init", "-q", "-b", "work")
            git(repo, "config", "user.email", "t@t")
            git(repo, "config", "user.name", "t")
            (repo / "X.kt").write_text("one\n")
            git(repo, "add", "X.kt")
            git(repo, "commit", "-qm", "init")
            save_queue(name, [a_task(repo=name)])
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        self._prove_run = server.prove_run
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))
        server.prove_run = lambda cmd, path: Step(command=" ".join(cmd), exit_code=0,
                                                  stdout="", stderr="",
                                                  test_count=8, failures=0)

    def tearDown(self):
        server.client = self._client
        server.prove_run = self._prove_run
        self.fake.stop()
        drain_prove_queue()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        critique.CRITIQUE_DIR = self._crit
        probe.PROBES_DIR = self._probes
        registry.CONFIG_PATH = self._config

    def dispatch(self, repo, tasks=None):
        payload = {"repo": repo}
        if tasks is not None:
            payload["tasks"] = tasks
        return self.request("POST", "/api/batches/dispatch",
                            json.dumps(payload), HTTP)

    def start_and_park(self):
        self.dispatch("R")
        server.tick()                       # the tick starts the first entry
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.fake.ask(b.entries[0].session_id, "Which?")
        server.tick()
        return b.id

    def test_dispatch_queues_without_starting_a_session(self):
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual(b.entries[0].status, "queued")
        self.assertEqual(b.entries[0].session_id, "")
        self.assertEqual(self.fake.sessions(), [],
                         "the route must not create a session")

    def test_tick_starts_the_queued_entry_exactly_once(self):
        self.dispatch("R")
        self.assertEqual(self.fake.sessions(), [])
        server.tick()
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual(b.entries[0].status, "running")
        sessions = self.fake.sessions()
        self.assertEqual(len(sessions), 1, "one task, one session")
        self.assertEqual(sessions[0]["model"],
                         {"providerID": "deepseek", "id": "deepseek-v4-pro"},
                         "sessions must carry the tool-capable model")
        server.tick()
        self.assertEqual(len(self.fake.sessions()), 1,
                         "a running entry is never started again")

    def test_a_selected_model_is_used_by_the_next_session(self):
        status, _h, body = self.request(
            "POST", "/api/models",
            json.dumps({"model": "opencode/gpt-6.1-sol#high"}), HTTP)
        self.assertEqual(status, 200, body)
        self.dispatch("R")
        server.tick()
        self.assertEqual(self.fake.sessions()[0]["model"],
                         {"providerID": "opencode", "id": "gpt-6.1-sol",
                          "variant": "high"},
                         "the picker's write reaches the next session")

    def test_dispatch_refuses_a_second_run_for_the_same_repo(self):
        s, _, _ = self.dispatch("R")
        self.assertEqual(s, 202)
        s2, _, body2 = self.dispatch("R")
        self.assertEqual(s2, 409)
        self.assertIn("already", body2.decode())

    def test_a_queued_only_batch_is_waiting_not_a_session(self):
        """The cap is enforced at start time: creating a batch does not take
        a slot, so a queued-only batch is not a live session yet."""
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 0,
                         "a batch waiting for a slot holds no session")
        server.tick()
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 1)

    def test_a_queued_hand_prove_does_not_take_a_session_slot(self):
        """A hand proof waiting for the prover holds its repo but no session;
        the prove run itself takes the slot when its running batch lands."""
        server.DEFAULT_CONTEXT.hand_prove_waiting.add("R")
        try:
            self.assertIn("R", server.DEFAULT_ORCHESTRATOR.busy_repos())
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 0,
                             "a queued hand proof is not running yet")
        finally:
            server.DEFAULT_CONTEXT.hand_prove_waiting.discard("R")

    def test_session_count_can_exclude_a_batchs_own_starting_entry(self):
        """A batch resuming its own `starting` entry already holds that slot;
        without the exclusion it could never restart itself."""
        from batch import Entry, new_batch, save
        b = new_batch("R", ["t1"], "2026-10-01T10:00:00Z")
        save(type(b)(id=b.id, repo=b.repo, started=b.started, gate=None,
                     entries=(Entry(task_id="t1", repo="R", status="starting",
                                    note="", proof=None),)))
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 1)
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(exclude={"R"}), 0)

    def test_a_dispatch_over_the_cap_waits_for_a_slot(self):
        """Creating a batch never depends on the cap: R and S take the two
        slots, T is still accepted but waits, and the tick starts it once a
        session ends."""
        for repo in ("R", "S"):
            s, _, body = self.dispatch(repo)
            self.assertEqual(s, 202, body)
            self.assertFalse(json.loads(body)["waiting"], body)
        server.tick()
        self.assertEqual(len(self.fake.sessions()), 2)
        s, _, body = self.dispatch("T")
        self.assertEqual(s, 202, body)
        d = json.loads(body)
        self.assertTrue(d["waiting"], "T must be named as waiting")
        tb = batch_mod.load(d["batch"])
        self.assertEqual(tb.entries[0].status, "queued")
        server.tick()
        self.assertEqual(len(self.fake.sessions()), 2,
                         "the cap must hold T back")
        self.assertEqual(batch_mod.load(tb.id).entries[0].status, "queued")
        # End one session: R's entry reaches a terminal verdict, freeing its
        # slot for the waiting batch on the next tick.
        rb = next(batch_mod.load(bid) for bid in batch_mod.list_batches()
                  if batch_mod.load(bid).repo == "R")
        s, _, body = self.request(
            "POST", f"/api/batches/{rb.id}/entries/t1/abort", None, {})
        self.assertEqual(s, 200, body)
        server.tick()
        self.assertEqual(batch_mod.load(tb.id).entries[0].status, "running")
        self.assertEqual(len(self.fake.sessions()), 3)

    def dispatch_all(self):
        return self.request("POST", "/api/batches/dispatch",
                            json.dumps({"all": True}), HTTP)

    def test_dispatch_all_queues_one_batch_per_app_with_pending_tasks(self):
        """Dispatch all creates every non-busy app's batch in one pass and
        starts nothing; a busy app and an empty app are skipped by name."""
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        save_queue("T", [])
        before = len(self.fake.sessions())
        s, _, body = self.dispatch_all()
        self.assertEqual(s, 202, body)
        d = json.loads(body)
        self.assertEqual([b["repo"] for b in d["batches"]], ["S"])
        self.assertEqual(d["batches"][0]["tasks"], 1)
        self.assertEqual(d["skipped"], [
            {"repo": "R", "why": "a batch is already active"},
            {"repo": "T", "why": "nothing to dispatch"},
        ])
        sb = batch_mod.load(d["batches"][0]["batch"])
        self.assertEqual(sb.repo, "S")
        self.assertEqual(sb.entries[0].status, "queued")
        self.assertEqual(len(self.fake.sessions()), before,
                         "dispatch all must not start a session")

    def test_dispatch_all_survives_a_repo_that_fails_to_queue(self):
        """One unwritable batch must not kill the pass: the route still
        answers JSON, names the failed repo and queues the rest."""
        from unittest.mock import patch
        real_save = batch_mod.save

        def flaky(b):
            if b.repo == "S":
                raise OSError("disk full")
            real_save(b)

        with patch.object(batch_mod, "save", side_effect=flaky):
            s, _, body = self.dispatch_all()
        self.assertEqual(s, 202, body)
        d = json.loads(body)                    # always JSON, never a crash
        self.assertEqual([b["repo"] for b in d["batches"]], ["R", "T"])
        failed = next(x for x in d["skipped"] if x["repo"] == "S")
        self.assertIn("disk full", failed["why"])

    def test_a_terminal_queue_task_reaches_a_verdict_while_the_cap_is_full(self):
        """The stale-task verdict must not wait for a session slot: with R
        and S holding both slots, a tick still fails T's queued entry so the
        repo frees and the batch does not linger."""
        for repo in ("R", "S"):
            s, _, body = self.dispatch(repo)
            self.assertEqual(s, 202, body)
        server.tick()
        self.assertEqual(len(self.fake.sessions()), 2)
        advance("T", "t1", "done")
        from batch import Entry, new_batch, save
        b = new_batch("T", ["t1"], "2026-10-01T10:00:00Z")
        save(type(b)(id=b.id, repo=b.repo, started=b.started, gate=None,
                     entries=(Entry(task_id="t1", repo="T", status="queued",
                                    note="", proof=None),)))
        server.tick()
        got = batch_mod.load(b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertIn("done", got.note)
        self.assertEqual(len(self.fake.sessions()), 2,
                         "a verdict must not start a session")

    def test_status_running_is_the_live_metric_not_the_entry_count(self):
        """The status route's `running` counts live batch repos: a queued-only
        batch is not running, while a parked entry (still owning its session)
        is."""
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        s, _, body = self.request("GET", "/api/status")
        self.assertEqual(json.loads(body)["running"], 0)
        server.tick()
        b = batch_mod.load(batch_mod.list_batches()[-1])
        self.fake.ask(b.entries[0].session_id, "Which?")
        server.tick()
        s, _, body = self.request("GET", "/api/status")
        got = json.loads(body)
        self.assertEqual(got["running"], 1)
        self.assertEqual(got["parked"], 1)

    def test_an_aborted_task_can_be_dispatched_again(self):
        """Abort leaves the queue task at in_progress; the UI's Run again
        names it explicitly and must not be dead for exactly that case."""
        self.dispatch("R")
        server.tick()
        b = batch_mod.load(batch_mod.list_batches()[0])
        task_id = b.entries[0].task_id
        s, _, _ = self.request(
            "POST", f"/api/batches/{b.id}/entries/{task_id}/abort", None, {})
        self.assertEqual(s, 200)
        self.assertEqual(load_queue("R")[0].status, "in_progress")
        s, _, body = self.dispatch("R", tasks=[task_id])
        self.assertEqual(s, 202, body)
        again = batch_mod.load(batch_mod.list_batches()[-1])
        self.assertEqual([e.task_id for e in again.entries], [task_id])
        server.tick()
        self.assertEqual(batch_mod.load(again.id).entries[0].status, "running")

    def test_dispatching_a_terminal_task_is_refused_by_name(self):
        advance("R", "t1", "done")
        s, _, body = self.dispatch("R", tasks=["t1"])
        self.assertEqual(s, 400)
        self.assertIn(b"t1", body)
        self.assertIn(b"done", body)

    def test_dispatching_a_blocked_task_revives_it(self):
        """A blocked task is not a verdict: naming it explicitly revives it,
        resets its start-attempt counter, and queues it like any other task.
        Done and rejected stay the server's only dispatch refusals."""
        advance("R", "t1", "blocked", attempts=3)
        s, _, body = self.dispatch("R", tasks=["t1"])
        self.assertEqual(s, 202, body)
        t = load_queue("R")[0]
        self.assertEqual(t.status, "pending")
        self.assertEqual(t.attempts, 0)
        b = batch_mod.load(batch_mod.list_batches()[-1])
        self.assertEqual([e.task_id for e in b.entries], ["t1"])
        server.tick()
        self.assertEqual(batch_mod.load(b.id).entries[0].status, "running")

    def test_run_pending_skips_in_progress_tasks(self):
        save_queue("R", [a_task(task_id="t1"), a_task(task_id="t2")])
        advance("R", "t1", "in_progress")
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual([e.task_id for e in b.entries], ["t2"])

    def test_abort_marks_the_entry_and_interrupts(self):
        self.dispatch("R")
        server.tick()
        b = batch_mod.load(batch_mod.list_batches()[0])
        s, _, _ = self.request(
            "POST", f"/api/batches/{b.id}/entries/{b.entries[0].task_id}/abort",
            None, {})
        self.assertEqual(s, 200)
        self.assertEqual(batch_mod.load(b.id).entries[0].status, "aborted")
        self.assertTrue(self.fake.interrupted(b.entries[0].session_id))

    def test_abort_accepts_a_colon_bearing_task_id(self):
        save_queue("R", [a_task(task_id="R:review:f5e509564b", repo="R")])
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        server.tick()
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual(b.entries[0].task_id, "R:review:f5e509564b")
        s, _, body = self.request(
            "POST",
            f"/api/batches/{b.id}/entries/R:review:f5e509564b/abort", None, {})
        self.assertEqual(s, 200, body)
        self.assertEqual(batch_mod.load(b.id).entries[0].status, "aborted")

    def test_abort_of_an_unknown_task_is_404(self):
        self.dispatch("R")
        b = batch_mod.load(batch_mod.list_batches()[0])
        s, _, _ = self.request(
            "POST", f"/api/batches/{b.id}/entries/nope/abort", None, {})
        self.assertEqual(s, 404)

    def test_dispatch_is_503_when_the_service_stays_down(self):
        from unittest.mock import patch
        with patch.object(server, "ensure_service", lambda: False):
            s, _, body = self.dispatch("R")
        self.assertEqual(s, 503)
        self.assertIn(b"unavailable", body)
        self.assertEqual(batch_mod.list_batches(), [])

    def test_ensure_service_treats_a_missing_registration_as_down(self):
        """A machine that has never run OpenCode has no service.json; that is
        down, not a crash, and it still gets one start attempt."""
        from unittest.mock import patch
        started = []

        def missing():
            raise FileNotFoundError("service.json")

        server.client = missing
        with patch.object(server.subprocess, "run",
                          lambda cmd, **kw: started.append(cmd)):
            self.assertFalse(server.ensure_service())
        self.assertEqual(started, [["opencode", "service", "start"]])

    def test_ensure_service_survives_a_machine_without_the_cli(self):
        """No `opencode` binary: the start attempt raises OSError, which is
        'still down', not a crash."""
        from unittest.mock import patch

        def missing():
            raise FileNotFoundError("service.json")

        def no_cli(cmd, **kw):
            raise FileNotFoundError("opencode")

        server.client = missing
        with patch.object(server.subprocess, "run", no_cli):
            self.assertFalse(server.ensure_service())

    def test_status_reports_down_when_the_registration_is_missing(self):
        def missing():
            raise FileNotFoundError("service.json")

        server.client = missing
        s, _, body = self.request("GET", "/api/status")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["opencode"], "down")

    def test_safe_client_is_none_when_discovery_fails(self):
        def missing():
            raise FileNotFoundError("service.json")

        server.client = missing
        self.assertIsNone(server.safe_client())

    def test_tick_is_a_noop_when_discovery_fails(self):
        def missing():
            raise FileNotFoundError("service.json")

        server.client = missing
        self.assertEqual(server.tick(), 0)

    def test_prove_refuses_a_repo_with_an_active_batch(self):
        self.dispatch("R")
        server.tick()
        s, _, body = self.request(
            "POST", "/api/queue/prove",
            json.dumps({"repo": "R", "task": "t1"}), HTTP)
        self.assertEqual(s, 409, body)
        self.assertIn(b"already", body)

    def test_a_queued_hand_prove_makes_the_repo_busy(self):
        """The hand proof has no batch record until the prover starts, so a
        dispatch in that window would put an agent and Gradle on one tree."""
        s, _, body = self.request(
            "POST", "/api/queue/prove",
            json.dumps({"repo": "R", "task": "t1"}), HTTP)
        self.assertEqual(s, 202, body)
        s2, _, body2 = self.dispatch("R")
        self.assertEqual(s2, 409, body2)
        self.assertIn(b"already", body2)

    def test_a_stale_queued_task_is_failed_and_frees_the_repo(self):
        """A batch naming a task the queue no longer has must reach a verdict;
        left queued it holds the repo's dispatch guard forever."""
        from batch import Entry, new_batch, save
        b = new_batch("R", ["gone"], "2026-10-01T10:00:00Z")
        save(type(b)(id=b.id, repo=b.repo, started=b.started, gate=None,
                     entries=(Entry(task_id="gone", repo="R", status="queued",
                                    note="", proof=None),)))
        server.tick()
        got = batch_mod.load(b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertIn("gone", got.note)
        self.assertNotIn("R", server.DEFAULT_ORCHESTRATOR.busy_repos())

    def test_a_terminal_queue_task_is_not_started(self):
        """A stale batch must not resurrect triaged work: a task already
        done/rejected in the queue reaches a verdict instead of running."""
        from batch import Entry, new_batch, save
        from sweepbridge import advance
        advance("R", "t1", "done")
        b = new_batch("R", ["t1"], "2026-10-01T10:00:00Z")
        save(type(b)(id=b.id, repo=b.repo, started=b.started, gate=None,
                     entries=(Entry(task_id="t1", repo="R", status="queued",
                                    note="", proof=None),)))
        server.tick()
        got = batch_mod.load(b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertIn("done", got.note)
        self.assertEqual(self.fake.sessions(), [], "a triaged task was started")

    def test_prove_is_queued_for_a_repo_with_no_active_batch(self):
        s, _, body = self.request(
            "POST", "/api/queue/prove",
            json.dumps({"repo": "S", "task": "t1"}), HTTP)
        self.assertEqual(s, 202, body)
        key, _job, needs_service = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
        server.DEFAULT_CONTEXT.prove_queued.discard(key)
        self.assertEqual(key, ("prove", "S", "t1"))
        self.assertFalse(needs_service)

    def test_status_reports_health_and_counts(self):
        s, _, body = self.request("GET", "/api/status")
        self.assertEqual(s, 200)
        got = json.loads(body)
        self.assertEqual(got["opencode"], "up")
        self.assertEqual(got["web"], self.url)
        self.assertEqual(got["max_concurrent"], 2)
        self.assertIn("parked", got)

    def test_the_batch_payload_names_the_parked_question(self):
        bid = self.start_and_park()
        s, _, body = self.request("GET", f"/api/batches/{bid}")
        e = json.loads(body)["entries"][0]
        self.assertEqual(e["question"]["title"], "Which?")
        self.assertEqual(e["attempts"], 1)
        self.assertTrue(e["session_id"])
        self.assertIn("cost", e)

    def test_the_batch_list_carries_the_compact_entry_state(self):
        bid = self.start_and_park()
        s, _, body = self.request("GET", "/api/batches")
        self.assertEqual(s, 200)
        row = next(r for r in json.loads(body) if r["id"] == bid)
        self.assertEqual(row["parked"], 1)
        self.assertTrue(row["needs_answer"])
        e = row["entries"][0]
        self.assertEqual(e["task_id"], "t1")
        self.assertEqual(e["status"], "parked")
        self.assertEqual(e["question"]["title"], "Which?")
        self.assertEqual(e["attempts"], 1)
        self.assertIn("cost", e)
        self.assertIn("parked_at", e)
        self.assertIn("last_activity", e)

    def test_tick_queues_a_finished_turn_for_proving(self):
        self.dispatch("R")
        server.tick()                       # start t1
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.fake.turn(b.entries[0].session_id)
        server.tick()
        self.assertEqual(batch_mod.load(b.id).entries[0].status, "proving")
        self.assertIn((b.id, "t1"), server.DEFAULT_CONTEXT.prove_queued)

    def test_tick_starts_the_next_task_after_one_ends(self):
        save_queue("R", [a_task(task_id="t1"), a_task(task_id="t2")])
        s, _, body = self.dispatch("R")
        self.assertEqual(s, 202, body)
        server.tick()                       # start t1
        b = batch_mod.load(batch_mod.list_batches()[0])
        s, _, _ = self.request(
            "POST", f"/api/batches/{b.id}/entries/t1/abort", None, {})
        self.assertEqual(s, 200)
        server.tick()
        got = batch_mod.load(b.id)
        self.assertEqual(got.entries[1].task_id, "t2")
        self.assertEqual(got.entries[1].status, "running")

    def test_a_repo_on_main_is_moved_to_a_branch_not_refused(self):
        """Nothing refuses main: the tick's start_entry uses a foreman/work worktree."""
        import contextlib
        import io
        import runner
        repo = self.dir / "T"
        git(repo, "checkout", "-q", "-b", "main")
        s, _, body = self.dispatch("T")
        self.assertEqual(s, 202, body)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                server.tick()
            self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             "main")
            wt = runner.worktree_path("T")
            self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             "foreman/work")
        finally:
            runner.cleanup_worktree("T", repo)


class LiveViewTest(LiveServerTestCase):
    """The live transcript and the in-place answer routes, against the fake
    service. The batch record is the dispatcher's; these routes read live
    state from the service and never mutate the record."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R")}},
        }))
        repo = self.dir / "R"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "work")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n")
        git(repo, "add", "X.kt")
        git(repo, "commit", "-qm", "init")
        save_queue("R", [a_task(repo="R")])
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        drain_prove_queue()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        registry.CONFIG_PATH = self._config

    def start(self):
        """Dispatch R, start its entry, and return the live batch record."""
        s, _, body = self.request("POST", "/api/batches/dispatch",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 202, body)
        server.tick()
        return batch_mod.load(batch_mod.list_batches()[0])

    def live(self, bid, task="t1"):
        return self.request("GET", f"/api/batches/{bid}/entries/{task}/live")

    def answer(self, bid, body, task="t1"):
        return self.request("POST", f"/api/batches/{bid}/entries/{task}/answer",
                            body, HTTP)

    def park_form(self, sid, fields=None):
        self.fake.ask(sid, "Which?", fields if fields is not None else [
            {"key": "q0", "title": "Fruit choice", "description": "apple or pear?",
             "type": "string",
             "options": [{"value": "Apple", "label": "Apple"},
                         {"value": "Pear", "label": "Pear"}],
             "custom": True},
        ])
        server.tick()
        return batch_mod.load(batch_mod.list_batches()[0])

    def test_transcript_roles_and_order(self):
        b = self.start()
        sid = b.entries[0].session_id
        self.fake.state.sessions[sid]["messages"].append({
            "type": "assistant",
            "content": [{"type": "text", "text": "working"},
                        {"type": "tool", "name": "read"},
                        {"type": "tool", "name": "bash"}],
        })
        self.fake.turn(sid)         # assistant "ok" + idle succeeded
        s, _, body = self.live(b.id)
        self.assertEqual(s, 200, body)
        got = json.loads(body)
        self.assertEqual(got["session_id"], sid)
        self.assertEqual(got["status"], "running")
        self.assertEqual([m["role"] for m in got["messages"]],
                         ["you", "agent", "agent", "idle"])
        self.assertTrue(got["messages"][0]["text"], "the brief is the user row")
        self.assertEqual(got["messages"][1]["text"], "working")
        self.assertEqual(got["messages"][1]["tools"], ["read", "bash"])
        self.assertEqual(got["messages"][2]["text"], "ok")
        self.assertEqual(got["messages"][2]["tools"], [])
        self.assertEqual(got["messages"][3]["text"], "succeeded")
        self.assertEqual(got["cost"], 0.5)
        self.assertIsNone(got["waiting"])
        # Reading live state must not touch the batch record.
        self.assertEqual(batch_mod.load(b.id).entries[0].status, "running")

    def test_transcript_keeps_only_the_last_sixty_rows(self):
        rows = server._transcript(
            [{"type": "user", "text": str(i)} for i in range(70)])
        self.assertEqual(len(rows), 60)
        self.assertEqual(rows[0]["text"], "10")
        self.assertEqual(rows[-1]["text"], "69")

    def test_a_parked_question_carries_its_fields(self):
        b = self.start()
        self.park_form(b.entries[0].session_id)
        s, _, body = self.live(b.id)
        self.assertEqual(s, 200, body)
        got = json.loads(body)
        self.assertEqual(got["status"], "parked")
        w = got["waiting"]
        self.assertEqual(w["kind"], "question")
        self.assertEqual(w["form_id"], "frm_1")
        self.assertEqual(w["title"], "Which?")
        self.assertEqual(w["fields"][0]["key"], "q0")
        self.assertEqual(w["fields"][0]["options"][0]["value"], "Apple")

    def test_answering_the_form_clears_it_and_a_second_attempt_409s(self):
        b = self.start()
        sid = b.entries[0].session_id
        self.park_form(sid)
        payload = json.dumps({"answer": {"q0": "Apple"}, "form_id": "frm_1"})
        s, _, body = self.answer(b.id, payload)
        self.assertEqual(s, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(self.fake.state.sessions[sid]["forms"], [])
        payload = json.dumps({"answer": {"q0": "Apple"}, "form_id": "frm_1"})
        s2, _, body2 = self.answer(b.id, payload)
        self.assertEqual(s2, 409, body2)
        self.assertIn(b"nothing", body2)

    def test_a_stale_or_missing_form_id_is_409_and_nothing_is_replied(self):
        """The identity the UI displayed must still be the pending form; an
        answer for a replaced form would be silently wrong."""
        b = self.start()
        sid = b.entries[0].session_id
        self.park_form(sid)
        for identity in ({"form_id": "frm_old"}, {}):
            body = json.dumps({"answer": {"q0": "Apple"}, **identity})
            s, _, text = self.answer(b.id, body)
            self.assertEqual(s, 409, text)
            self.assertEqual(text, b"the question changed; refresh")
        self.assertEqual(self.fake.form_answers(sid), [])
        self.assertEqual(len(self.fake.state.sessions[sid]["forms"]), 1)

    def test_a_stale_or_missing_request_id_is_409_and_nothing_is_replied(self):
        b = self.start()
        sid = b.entries[0].session_id
        self.fake.ask_permission(sid, "external_directory", ["/a/*"])
        server.tick()
        for identity in ({"request_id": "per_old"}, {}):
            body = json.dumps({"decision": "once", **identity})
            s, _, text = self.answer(b.id, body)
            self.assertEqual(s, 409, text)
            self.assertEqual(text, b"the request changed; refresh")
        self.assertEqual(self.fake.perm_decisions(sid), [])
        self.assertEqual(len(self.fake.state.sessions[sid]["perm_requests"]), 1)

    def test_a_parked_permission_is_answered_in_place(self):
        b = self.start()
        sid = b.entries[0].session_id
        self.fake.ask_permission(sid, "external_directory", ["/home/dev/x/*"])
        server.tick()
        s, _, body = self.live(b.id)
        self.assertEqual(s, 200, body)
        w = json.loads(body)["waiting"]
        self.assertEqual(w["kind"], "permission")
        self.assertEqual(w["request_id"], "per_1")
        self.assertEqual(w["action"], "external_directory")
        self.assertEqual(w["resources"], ["/home/dev/x/*"])
        s2, _, body2 = self.answer(
            b.id, json.dumps({"decision": "once", "request_id": "per_1"}))
        self.assertEqual(s2, 200, body2)
        self.assertEqual(self.fake.state.sessions[sid]["perm_requests"], [])

    def test_a_bad_permission_decision_is_400_and_does_not_reply(self):
        b = self.start()
        sid = b.entries[0].session_id
        self.fake.ask_permission(sid)
        server.tick()
        s, _, body = self.answer(b.id, json.dumps({"decision": "maybe"}))
        self.assertEqual(s, 400, body)
        self.assertEqual(len(self.fake.state.sessions[sid]["perm_requests"]), 1)

    def test_an_empty_answer_is_400(self):
        b = self.start()
        sid = b.entries[0].session_id
        self.park_form(sid)
        for payload in ({"answer": {}}, {"nope": 1}):
            s, _, body = self.answer(b.id, json.dumps(payload))
            self.assertEqual(s, 400, body)
        self.assertEqual(len(self.fake.state.sessions[sid]["forms"]), 1,
                         "a refused answer must not reach the service")

    def test_an_unparseable_answer_body_is_400(self):
        b = self.start()
        s, _, body = self.answer(b.id, "{not json")
        self.assertEqual(s, 400, body)
        self.assertIn(b"unparseable", body)

    def test_unknown_batch_and_task_are_404(self):
        s, _, _ = self.live("batch_nope")
        self.assertEqual(s, 404)
        b = self.start()
        s, _, body = self.live(b.id, task="nope")
        self.assertEqual(s, 404, body)
        self.assertIn(b"task", body)
        s2, _, _ = self.answer("batch_nope", json.dumps({"decision": "once"}))
        self.assertEqual(s2, 404)

    def test_an_entry_without_a_session_is_404(self):
        s, _, body = self.request("POST", "/api/batches/dispatch",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 202, body)
        b = batch_mod.load(batch_mod.list_batches()[0])
        self.assertEqual(b.entries[0].session_id, "")
        s2, _, body2 = self.live(b.id)
        self.assertEqual(s2, 404, body2)
        self.assertIn(b"session", body2)

    def test_both_routes_are_503_when_the_service_is_unreachable(self):
        from opencode_client import ServiceUnavailable
        b = self.start()

        def down():
            raise ServiceUnavailable("down")

        server.client = down
        s, _, body = self.live(b.id)
        self.assertEqual(s, 503, body)
        self.assertIn(b"unavailable", body)
        s2, _, body2 = self.answer(b.id, json.dumps({"decision": "once"}))
        self.assertEqual(s2, 503, body2)

    def test_a_rejected_reply_is_409_with_the_service_body(self):
        """A reachable service refusing the reply (e.g. the turn moved on) is
        not "OpenCode is down"."""
        from opencode_client import ServiceError
        b = self.start()

        class Rejecting:
            def forms(self, sid):
                raise ServiceError(400, "Unknown form field: choice")

        server.client = lambda: Rejecting()
        s, _, body = self.answer(
            b.id, json.dumps({"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s, 409, body)
        self.assertIn(b"Unknown form field", body)

    def test_a_session_the_service_forgot_reads_as_gone_on_live(self):
        b = self.start()
        del self.fake.state.sessions[b.entries[0].session_id]
        s, _, body = self.live(b.id)
        self.assertEqual(s, 404, body)
        self.assertEqual(body, b"session is gone")

    def test_any_other_service_error_on_live_is_502(self):
        from opencode_client import ServiceError
        b = self.start()

        class Broken:
            def forms(self, sid):
                raise ServiceError(500, "boom")

        server.client = lambda: Broken()
        s, _, body = self.live(b.id)
        self.assertEqual(s, 502, body)
        self.assertIn(b"500", body)


class _ReparkingClient:
    """The fake-service client, plus one scripted post-reply park read.

    Every call delegates to the real client until a form or permission reply
    lands; after that, the next-park read sees `next_form` (or a downed
    service when `fail`). This is the service's own window: the reply is
    accepted and the next form may appear before the poll tick sees it.
    """

    def __init__(self, real, next_form=None, fail=False, on_next=None):
        self.real = real
        self.next_form = next_form
        self.fail = fail
        self.on_next = on_next
        self.replied = False

    def _next_read(self):
        if self.on_next is not None:
            self.on_next()
            self.on_next = None
        if self.fail:
            raise ServiceUnavailable("next park read failed")
        return [self.next_form] if self.next_form else []

    def forms(self, session_id, ok404=False):
        if self.replied:
            return self._next_read()
        return self.real.forms(session_id, ok404=ok404)

    def permissions(self, session_id, ok404=False):
        if self.replied:
            return self._next_read()
        return self.real.permissions(session_id, ok404=ok404)

    def reply_form(self, session_id, form_id, answer):
        self.real.reply_form(session_id, form_id, answer)
        self.replied = True

    def reply_permission(self, session_id, request_id, decision):
        self.real.reply_permission(session_id, request_id, decision)
        self.replied = True


class _Park404Client:
    """The measured transient window: a park read answers 404 SessionNotFound
    while the session endpoint still owns the session (or does not).

    `park_read` chooses which read raises, so both the forms-first and the
    permissions-only paths are exercised.
    """

    def __init__(self, alive: bool, park_read: str = "forms"):
        self.alive = alive
        self.park_read = park_read

    def forms(self, session_id, ok404=False):
        if self.park_read == "forms":
            raise ServiceError(404, '{"_tag": "SessionNotFound"}')
        return []

    def permissions(self, session_id, ok404=False):
        if self.park_read == "permissions":
            raise ServiceError(404, '{"_tag": "SessionNotFound"}')
        return []

    def session(self, session_id):
        return {"id": session_id, "cost": 0.0} if self.alive else None


class _InlineAnswerTests:
    """Shared behaviour of the critique and probe live/answer routes.

    They mirror the batch routes: the live GET reads only service state, the
    answer POST replies to the pending form or permission and updates the
    record's question before returning. Each subclass supplies the noun the
    refusals use and how its record is stored.
    """

    kind = ""     # the route segment: critiques or probes
    noun = ""     # "no such <noun>"; "no session for this <noun>"

    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._prop = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R")}},
        }))
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        critique.CRITIQUE_DIR = self._crit
        probe.PROBES_DIR = self._probes
        proposals.PROPOSALS_DIR = self._prop
        registry.CONFIG_PATH = self._config
        super().tearDown()

    # ---- the record the routes act on ------------------------------------
    def make_record(self, sid, status="parked", question=None):
        raise NotImplementedError

    def load_record(self, rid):
        raise NotImplementedError

    def replace_record(self, rec, **fields):
        raise NotImplementedError

    def record_path(self, rid):
        raise NotImplementedError

    # ---- helpers ---------------------------------------------------------
    def new_session(self) -> str:
        c = server.client()
        sid = c.create_session(appstate.FOREMAN_ROOT, "t", model="m",
                               permissions=[])
        c.prompt(sid, "brief")
        return sid

    def live(self, rid):
        return self.request("GET", f"/api/{self.kind}/{rid}/live")

    def answer(self, rid, body):
        return self.request("POST", f"/api/{self.kind}/{rid}/answer", body,
                            HTTP)

    def park_form(self, sid, fields=None):
        self.fake.ask(sid, "Which?", fields if fields is not None else [
            {"key": "q0", "title": "Fruit choice", "description": "apple or pear?",
             "type": "string",
             "options": [{"value": "Apple", "label": "Apple"},
                         {"value": "Pear", "label": "Pear"}],
             "custom": True},
        ])

    def park_permission(self, sid):
        self.fake.ask_permission(sid, "external_directory", ["/home/dev/x/*"])

    # ---- the tests -------------------------------------------------------
    def test_live_returns_the_waiting_form(self):
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)
        s, _, body = self.live(rec.id)
        self.assertEqual(s, 200, body)
        got = json.loads(body)
        self.assertEqual(got["session_id"], rec.session_id)
        self.assertEqual(got["status"], "parked")
        self.assertEqual(got["cost"], 0.0)
        self.assertTrue(got["messages"])
        w = got["waiting"]
        self.assertEqual(w["kind"], "question")
        self.assertEqual(w["form_id"], "frm_1")
        self.assertEqual(w["title"], "Which?")
        self.assertEqual(w["fields"][0]["key"], "q0")
        self.assertEqual(w["fields"][0]["options"][0]["value"], "Apple")

    def test_live_returns_the_waiting_permission(self):
        rec = self.make_record(self.new_session(), question={"title": "permission"})
        self.park_permission(rec.session_id)
        s, _, body = self.live(rec.id)
        self.assertEqual(s, 200, body)
        w = json.loads(body)["waiting"]
        self.assertEqual(w["kind"], "permission")
        self.assertEqual(w["request_id"], "per_1")
        self.assertEqual(w["action"], "external_directory")
        self.assertEqual(w["resources"], ["/home/dev/x/*"])

    def test_answering_a_form_updates_the_question_and_a_poll_runs(self):
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)
        s, _, body = self.answer(rec.id, json.dumps(
            {"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(self.fake.form_answers(rec.session_id),
                         [{"id": "frm_1", "answer": {"q0": "Apple"}}])
        self.assertIsNone(self.load_record(rec.id).question)
        server.tick()
        self.assertEqual(self.load_record(rec.id).status, "running")

    def test_answering_a_permission_updates_the_question_and_a_poll_runs(self):
        rec = self.make_record(self.new_session(), question={"title": "permission"})
        self.park_permission(rec.session_id)
        s, _, body = self.answer(rec.id, json.dumps(
            {"decision": "once", "request_id": "per_1"}))
        self.assertEqual(s, 200, body)
        self.assertEqual(self.fake.perm_decisions(rec.session_id),
                         [{"id": "per_1", "decision": "once"}])
        self.assertIsNone(self.load_record(rec.id).question)
        server.tick()
        self.assertEqual(self.load_record(rec.id).status, "running")

    # ---- the re-park half of the answer routes ---------------------------
    def test_answering_a_form_refreshes_the_record_to_the_next_park(self):
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)
        next_form = {"id": "frm_2", "title": "Next?",
                     "fields": [{"key": "q1", "title": "Next fruit",
                                 "type": "string"}]}
        real = server.client()
        wrapper = _ReparkingClient(real, next_form=next_form)
        server.client = lambda: wrapper
        s, _, body = self.answer(rec.id, json.dumps(
            {"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(self.fake.form_answers(rec.session_id),
                         [{"id": "frm_1", "answer": {"q0": "Apple"}}])
        self.assertEqual(self.load_record(rec.id).question,
                         {"kind": "question", "title": "Next?",
                          "fields": next_form["fields"]})

    def test_a_failed_next_park_read_still_answers_and_clears_the_question(self):
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)
        real = server.client()
        wrapper = _ReparkingClient(real, fail=True)
        server.client = lambda: wrapper
        s, _, body = self.answer(rec.id, json.dumps(
            {"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(self.fake.form_answers(rec.session_id),
                         [{"id": "frm_1", "answer": {"q0": "Apple"}}])
        self.assertIsNone(self.load_record(rec.id).question)

    def test_a_concurrent_tick_update_survives_the_answer_save(self):
        """A tick can update the record while the answer route runs; the
        route must save the post-answer read, not its pre-answer copy."""
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)

        def tick_update():
            fresh = self.load_record(rec.id)
            self.replace_record(fresh, note="tick update", status="running")

        real = server.client()
        wrapper = _ReparkingClient(real, fail=True, on_next=tick_update)
        server.client = lambda: wrapper
        s, _, body = self.answer(rec.id, json.dumps(
            {"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s, 200, body)
        stored = self.load_record(rec.id)
        self.assertEqual(stored.note, "tick update",
                         "the route must not save the pre-answer copy")
        self.assertEqual(stored.status, "running")
        self.assertIsNone(stored.question)

    def test_a_record_deleted_after_the_reply_still_answers_200(self):
        """The reply has already landed when the route reloads the record to
        note the unblock; the file vanishing in that window must not drop the
        connection after the service accepted the answer. The answer is
        reported; only the record write is skipped."""
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)
        path = self.record_path(rec.id)

        def delete_record():
            path.unlink()

        real = server.client()
        wrapper = _ReparkingClient(real, on_next=delete_record)
        server.client = lambda: wrapper
        s, _, body = self.answer(rec.id, json.dumps(
            {"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(self.fake.form_answers(rec.session_id),
                         [{"id": "frm_1", "answer": {"q0": "Apple"}}])
        self.assertFalse(path.exists())

    def test_a_stale_form_id_is_409_and_nothing_is_replied(self):
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)
        for identity in ({"form_id": "frm_old"}, {}):
            s, _, text = self.answer(rec.id, json.dumps(
                {"answer": {"q0": "Apple"}, **identity}))
            self.assertEqual(s, 409, text)
            self.assertEqual(text, b"the question changed; refresh")
        self.assertEqual(self.fake.form_answers(rec.session_id), [])
        self.assertEqual(len(self.fake.state.sessions[rec.session_id]["forms"]), 1)

    def test_a_stale_request_id_is_409_and_nothing_is_replied(self):
        rec = self.make_record(self.new_session(), question={"title": "permission"})
        self.park_permission(rec.session_id)
        for identity in ({"request_id": "per_old"}, {}):
            s, _, text = self.answer(rec.id, json.dumps(
                {"decision": "once", **identity}))
            self.assertEqual(s, 409, text)
            self.assertEqual(text, b"the request changed; refresh")
        self.assertEqual(self.fake.perm_decisions(rec.session_id), [])
        self.assertEqual(
            len(self.fake.state.sessions[rec.session_id]["perm_requests"]), 1)

    def test_live_shows_nothing_waiting_and_an_answer_409s(self):
        rec = self.make_record(self.new_session())
        s, _, body = self.live(rec.id)
        self.assertEqual(s, 200, body)
        self.assertIsNone(json.loads(body)["waiting"])
        s2, _, body2 = self.answer(rec.id, json.dumps({"decision": "once"}))
        self.assertEqual(s2, 409, body2)
        self.assertEqual(body2, b"nothing is waiting")

    def test_answer_with_an_unparseable_body_is_400(self):
        rec = self.make_record(self.new_session())
        s, _, body = self.answer(rec.id, "{not json")
        self.assertEqual(s, 400, body)
        self.assertIn(b"unparseable", body)

    def test_unknown_id_is_404(self):
        s, _, body = self.live("nope")
        self.assertEqual(s, 404)
        self.assertEqual(body, f"no such {self.noun}".encode())
        s2, _, body2 = self.answer("nope", json.dumps({"decision": "once"}))
        self.assertEqual(s2, 404, body2)
        self.assertEqual(body2, f"no such {self.noun}".encode())

    def test_a_record_without_a_session_is_404(self):
        rec = self.make_record("", question=None)
        s, _, body = self.live(rec.id)
        self.assertEqual(s, 404, body)
        self.assertEqual(body, f"no session for this {self.noun}".encode())
        s2, _, body2 = self.answer(rec.id, json.dumps({"decision": "once"}))
        self.assertEqual(s2, 404, body2)
        self.assertEqual(body2, f"no session for this {self.noun}".encode())

    def test_both_routes_are_503_when_the_service_is_unreachable(self):
        from opencode_client import ServiceUnavailable
        rec = self.make_record(self.new_session(), question={"title": "Which?"})
        self.park_form(rec.session_id)

        def down():
            raise ServiceUnavailable("down")

        server.client = down
        s, _, body = self.live(rec.id)
        self.assertEqual(s, 503, body)
        self.assertIn(b"unavailable", body)
        s2, _, body2 = self.answer(rec.id, json.dumps(
            {"answer": {"q0": "Apple"}, "form_id": "frm_1"}))
        self.assertEqual(s2, 503, body2)

    # ---- the transient park-404 window -----------------------------------
    def test_a_transient_park_404_with_a_live_session_is_retryable(self):
        """The service has answered 404 SessionNotFound on /form and
        /permission while the session itself lived; that must be a distinct
        transient error, not "session is gone", or the inline UI refuses a
        still-valid submit."""
        rec = self.make_record(self.new_session())
        for park_read in ("forms", "permissions"):
            server.client = lambda pr=park_read: _Park404Client(True, pr)
            s, _, body = self.live(rec.id)
            self.assertEqual(s, 503, body)
            self.assertIn(b"park state unavailable", body)
            self.assertNotIn(b"session is gone", body)
            s2, _, body2 = self.answer(rec.id, json.dumps({"decision": "once"}))
            self.assertEqual(s2, 409, body2)
            self.assertIn(b"park state unavailable", body2)
            self.assertNotIn(b"session is gone", body2)

    def test_a_park_404_with_a_gone_session_still_reads_as_session_gone(self):
        rec = self.make_record(self.new_session())
        for park_read in ("forms", "permissions"):
            server.client = lambda pr=park_read: _Park404Client(False, pr)
            s, _, body = self.live(rec.id)
            self.assertEqual(s, 404, body)
            self.assertEqual(body, b"session is gone")
            s2, _, body2 = self.answer(rec.id, json.dumps({"decision": "once"}))
            self.assertEqual(s2, 404, body2)
            self.assertEqual(body2, b"session is gone")

    def test_an_erroring_session_check_is_conservatively_alive(self):
        """When the park read 404s and the follow-up existence check itself
        fails (a 500, not a 404), a hiccup there must not tell the UI the
        session is gone: live reports the transient 503 and answer the
        transient 409."""
        rec = self.make_record(self.new_session())

        class FlakySession:
            def forms(self, session_id, ok404=False):
                raise ServiceError(404, '{"_tag": "SessionNotFound"}')

            def permissions(self, session_id, ok404=False):
                raise ServiceError(404, '{"_tag": "SessionNotFound"}')

            def session(self, session_id):
                raise ServiceError(500, "session read failed")

        server.client = lambda: FlakySession()
        s, _, body = self.live(rec.id)
        self.assertEqual(s, 503, body)
        self.assertIn(b"park state unavailable", body)
        self.assertNotIn(b"session is gone", body)
        s2, _, body2 = self.answer(rec.id, json.dumps({"decision": "once"}))
        self.assertEqual(s2, 409, body2)
        self.assertIn(b"park state unavailable", body2)
        self.assertNotIn(b"session is gone", body2)


class CritiqueInlineAnswerTest(_InlineAnswerTests, LiveServerTestCase):
    kind = "critiques"
    noun = "critique"

    def make_record(self, sid, status="parked", question=None):
        c = critique.Critique(
            id="R-20261005T000000Z", repo="R", session_id=sid, status=status,
            note="", question=question, started="2026-10-05T00:00:00Z",
            bundle="run-1")
        critique.save(c)
        return c

    def load_record(self, rid):
        return critique.load(rid)

    def replace_record(self, rec, **fields):
        return critique.replace_and_save(rec, **fields)

    def record_path(self, rid):
        return critique.CRITIQUE_DIR / f"{rid}.json"


class ProbeInlineAnswerTest(_InlineAnswerTests, LiveServerTestCase):
    kind = "probes"
    noun = "probe"

    def make_record(self, sid, status="parked", question=None):
        p = probe.Probe(
            id="R-20261005T000000Z", app="R", session_id=sid, status=status,
            note="", question=question, started="2026-10-05T00:00:00Z",
            bundle="probe-R-x")
        probe.save(p)
        return p

    def load_record(self, rid):
        return probe.load(rid)

    def replace_record(self, rec, **fields):
        return probe.replace_and_save(rec, **fields)

    def record_path(self, rid):
        return probe.PROBES_DIR / f"{rid}.json"


class PlansServerTest(LiveServerTestCase):
    """The Plans API is a read of real documents plus one queue/proposal join.

    Every route validates the thing it was asked to act on: no terminal task is
    re-dispatched, no pseudo-app item is dispatched or triaged, and no toggle
    writes into an app repository.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp())

    def setUp(self):
        import shutil
        for d in ("batches", "queues", "proposals", "state", "dev",
                  "findings.json"):
            p = self.tmp / d
            if p.is_dir():
                shutil.rmtree(p)
            elif p.exists():
                p.unlink()
        self._config = registry.CONFIG_PATH
        self._batch = batch_mod.BATCH_DIR
        self._proposals = proposals.PROPOSALS_DIR
        self._queue = sweep_state.QUEUE_DIR
        self._findings = sweep_state.FINDINGS_PATH
        self._state = plans.STATE_DIR
        self._pseudo = server.PLANS_PSEUDO_APPS
        self._ensure = server.ensure_service
        self._client = server.client
        self._service_up = server._service_up

        self.repo = self.tmp / "dev" / "App"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.repo / "x").write_text("x\n", encoding="utf-8")
        plans_dir = self.repo / "docs" / "superpowers" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "p.md").write_text(
            "### Task 1: Implement the widget\n"
            "- [ ] **Step 1: Write the test**\n"
            "- [ ] **Step 2: Write the code**\n\n"
            "### Task 2: Already finished\n"
            "- [x] **Step 1: Finished**\n", encoding="utf-8")
        (self.repo / "HANDOVER.md").write_text(
            "## Known broken or missing\n\n"
            "- the leftover detail\n", encoding="utf-8")
        (self.repo / "docs" / "testing").mkdir(parents=True)
        (self.repo / "docs" / "testing" / "manual-device-checklist.md").write_text(
            "## Device\n- [ ] check the widget\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

        self.family = self.tmp / "dev" / "family"
        self.family.mkdir(parents=True)
        (self.family / "HANDOVER.md").write_text(
            "## Leftovers\n- family-only note\n", encoding="utf-8")

        registry.CONFIG_PATH = self.tmp / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"App": {"path": str(self.repo)}},
        }), encoding="utf-8")
        batch_mod.BATCH_DIR = self.tmp / "batches"
        proposals.PROPOSALS_DIR = self.tmp / "proposals"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        sweep_state.FINDINGS_PATH = self.tmp / "findings.json"
        plans.STATE_DIR = self.tmp / "state"
        plans.invalidate_cache()
        server.PLANS_PSEUDO_APPS = {"family": self.family}
        server.ensure_service = lambda: True
        server._service_up = lambda: True
        server.client = lambda: None

    def tearDown(self):
        registry.CONFIG_PATH = self._config
        batch_mod.BATCH_DIR = self._batch
        proposals.PROPOSALS_DIR = self._proposals
        sweep_state.QUEUE_DIR = self._queue
        sweep_state.FINDINGS_PATH = self._findings
        plans.STATE_DIR = self._state
        plans.invalidate_cache()
        server.PLANS_PSEUDO_APPS = self._pseudo
        server.ensure_service = self._ensure
        server._service_up = self._service_up
        server.client = self._client
        from importlib import reload
        reload(sweep_state)
        reload(sweepbridge)

    def get_plans(self):
        status, _h, body = self.request("GET", "/api/plans")
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def item(self, data, repo, kind, title):
        return next(i for i in data[repo]
                    if i["kind"] == kind and i["title"].startswith(title))

    def post(self, path, body):
        return self.request("POST", path, body=json.dumps(body),
                            headers={"Content-Type": "application/json"})

    def test_plans_are_real_tasks_with_status_and_triage_flags(self):
        data = self.get_plans()
        self.assertEqual(set(data), {"App", "family"})
        app = data["App"]
        plan = [i for i in app if i["kind"] == "plan_task"]
        self.assertEqual(len(plan), 2)
        task = self.item(data, "App", "plan_task", "Implement the widget")
        self.assertIn("Write the test", task["detail"])
        self.assertFalse(task["done"])
        self.assertTrue(task["dispatchable"])
        self.assertFalse(task["triageable"])
        self.assertEqual(task["task_status"], "")
        handover = self.item(data, "App", "handover_leftover",
                             "the leftover detail")
        self.assertTrue(handover["triageable"])
        self.assertFalse(handover["dispatchable"])
        family = self.item(data, "family", "handover_leftover",
                           "family-only note")
        self.assertFalse(family["dispatchable"])
        self.assertFalse(family["triageable"])

    def test_file_view_returns_a_doc_and_refuses_escape(self):
        status, _h, body = self.request(
            "GET", "/api/file?repo=App&path="
                   "docs/superpowers/plans/p.md")
        self.assertEqual(status, 200, body)
        self.assertIn("Implement the widget", json.loads(body)["content"])
        for path in ("../foreman.json", "/etc/passwd", "x.json"):
            status, _h, _b = self.request(
                "GET", "/api/file?repo=App&path=" + path)
            self.assertIn(status, (400, 404), path)
        status, _h, _b = self.request(
            "GET", "/api/file?repo=Nope&path=docs/superpowers/plans/p.md")
        self.assertEqual(status, 400)

    def test_dispatch_refuses_terminal_and_done_items(self):
        task = self.item(self.get_plans(), "App", "plan_task",
                         "Implement the widget")
        status, _h, body = self.post("/api/plans/dispatch", {
            "repo": "App", "item_id": task["id"]})
        self.assertEqual(status, 202, body)
        queued = load_queue("App")
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].status, "pending")
        self.assertEqual(queued[0].id, task["id"])
        linked = self.item(self.get_plans(), "App", "plan_task",
                           "Implement the widget")
        self.assertEqual(linked["task_id"], task["id"])
        self.assertEqual(linked["task_status"], "pending")
        # Remove the queued batch so the busy guard is not what answers; make
        # the task terminal and ask again.
        for p in batch_mod.BATCH_DIR.glob("*.json"):
            p.unlink()
        advance("App", queued[0].id, "done")
        self.assertEqual(
            self.item(self.get_plans(), "App", "plan_task",
                      "Implement the widget")["task_status"], "done")
        status, _h, body = self.post("/api/plans/dispatch", {
            "repo": "App", "item_id": task["id"]})
        self.assertEqual(status, 409, body)
        self.assertIn(b"terminal", body)
        # Blocked is not a dead end: an explicit retry revives it.
        advance("App", queued[0].id, "blocked")
        status, _h, body = self.post("/api/plans/dispatch", {
            "repo": "App", "item_id": task["id"]})
        self.assertEqual(status, 202, body)
        self.assertEqual(load_queue("App")[0].status, "pending")
        done = self.item(self.get_plans(), "App", "plan_task",
                         "Already finished")
        status, _h, _b = self.post("/api/plans/dispatch", {
            "repo": "App", "item_id": done["id"]})
        self.assertEqual(status, 400)
        status, _h, _b = self.post("/api/plans/dispatch", {
            "repo": "family", "item_id": "anything"})
        self.assertEqual(status, 400)

    def test_triage_is_idempotent_and_read_only_apps_are_refused(self):
        handover = self.item(self.get_plans(), "App", "handover_leftover",
                             "the leftover detail")
        status, _h, body = self.post("/api/plans/triage", {
            "repo": "App", "item_id": handover["id"]})
        self.assertEqual(status, 200, body)
        pid = json.loads(body)["proposal_id"]
        props = proposals.load("App")
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0].source, "handover")
        self.assertEqual(props[0].promote_reason, handover["id"])
        listed = self.item(self.get_plans(), "App", "handover_leftover",
                           "the leftover detail")
        self.assertEqual(listed["proposal_id"], pid)
        self.assertEqual(listed["proposal_status"], "open")
        status, _h, body2 = self.post("/api/plans/triage", {
            "repo": "App", "item_id": handover["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body2)["proposal_id"], pid)
        self.assertEqual(len(proposals.load("App")), 1)
        fam = self.item(self.get_plans(), "family", "handover_leftover",
                        "family-only note")
        status, _h, _b = self.post("/api/plans/triage", {
            "repo": "family", "item_id": fam["id"]})
        self.assertEqual(status, 400)

    def test_mark_done_writes_foreman_state_not_the_repo(self):
        item = self.item(self.get_plans(), "App", "checklist", "Device:")
        status, _h, body = self.post("/api/plans/checklist", {
            "repo": "App", "item_id": item["id"], "done": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(list((self.tmp / "state").glob("*.json")))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        after = self.item(self.get_plans(), "App", "checklist", "Device:")
        self.assertTrue(after["done"])
        status, _h, _b = self.post("/api/plans/checklist", {
            "repo": "App", "item_id": "plan:nope", "done": True})
        self.assertEqual(status, 404)
        status, _h, _b = self.post("/api/plans/checklist", {
            "repo": "App", "item_id": item["id"], "done": False})
        self.assertEqual(status, 200)
        self.assertFalse(self.item(self.get_plans(), "App", "checklist",
                                   "Device:")["done"])

    def test_plan_detail_is_capped_for_the_poll(self):
        doc = self.repo / "docs" / "superpowers" / "plans" / "big.md"
        doc.write_text("### Task 9: Huge context\n- [ ] Step\n\n"
                       + ("x" * 6000) + "\n", encoding="utf-8")
        status, _h, _b = self.post("/api/plans/refresh", {})
        self.assertEqual(status, 200)
        item = self.item(self.get_plans(), "App", "plan_task", "Huge context")
        self.assertLess(len(item["detail"]), 2600)
        self.assertIn("open the source for the rest", item["detail"])

    def test_refresh_invalidates_the_scan_cache(self):
        self.assertEqual(len([i for i in self.get_plans()["App"]
                              if i["kind"] == "plan_task"]), 2)
        doc = self.repo / "docs" / "superpowers" / "plans" / "p.md"
        doc.write_text(doc.read_text() + "\n### Task 3: New work\n- [ ] Step\n",
                       encoding="utf-8")
        self.assertEqual(len([i for i in self.get_plans()["App"]
                              if i["kind"] == "plan_task"]), 2)
        status, _h, body = self.post("/api/plans/refresh", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(len([i for i in self.get_plans()["App"]
                              if i["kind"] == "plan_task"]), 3)

    def test_overview_carries_the_plans_and_budget_counts(self):
        status, _h, body = self.request("GET", "/api/overview")
        self.assertEqual(status, 200, body)
        counts = json.loads(body)["counts"]
        self.assertEqual(counts["plans_open"], 3)
        self.assertEqual(counts["budget_active"], 0)


class PlansStaticTest(LiveServerTestCase):
    """The Plans page's structural hooks: chips, show-done, detail pane, keys."""

    def get(self, path):
        s, _h, body = self.request("GET", path)
        self.assertEqual(s, 200, path)
        return body.decode()

    def test_the_page_has_the_list_pane_and_show_done_control(self):
        index = self.get("/")
        for token in ('id="page-plans"', 'id="plans-apps"',
                      'id="plans-list"', 'id="plans-pane"',
                      'id="plans-show-done"', 'id="plans-refresh"',
                      'id="plans-pane-detail"'):
            self.assertIn(token, index)

    def test_the_script_reads_the_plans_api_and_actions(self):
        js = self.get("/static/js/plans.js")
        for token in ('"/api/plans"', '"/api/plans/dispatch"',
                      '"/api/plans/triage"', '"/api/plans/checklist"',
                      '"/api/plans/refresh"', '/api/file?repo=',
                      'plans-apps', 'plans-show-done', 'plans-pane',
                      'data-action', 'moveSel', 'plansSig', 'busy(',
                      'window.open', 'runPlansAction', 'showDone',
                      'state.plans.app'):
            self.assertIn(token, js)
        # Plans opens on every app; it must not inherit Review's focused app
        # or the success criterion ("every unchecked item across all apps")
        # would silently depend on where the user came from.
        self.assertNotIn("setApp(", js)

    def test_the_script_handles_failures_and_preserves_rendering(self):
        js = self.get("/static/js/plans.js")
        for token in ('try {', '} catch (e) {', 'setStatus("plans-status"',
                      'state.plans.busy', 'finally {'):
            self.assertIn(token, js)

    def test_the_stylesheet_has_plans_layout_rules(self):
        css = self.get("/static/style.css")
        for token in (".plans-grid {", ".plans-row", ".plans-detail",
                      ".plans-pane", ".plans-status", ".plans-chips"):
            self.assertIn(token, css)
        # A narrow list must not let the action buttons squeeze the title to
        # one character per line: the row wraps, the main text takes the line,
        # and the buttons follow underneath.
        self.assertRegex(css, r"\.plans-row\s*\{[^}]*flex-wrap:\s*wrap")
        self.assertRegex(css, r"\.plans-main\s*\{[^}]*flex:\s*1 1 220px")

    def test_the_rail_paints_plans_and_budget_counts(self):
        rail = self.get("/static/js/rail.js")
        for token in ("count-plans", "count-budget", "plans_open",
                      "budget_active"):
            self.assertIn(token, rail)


class StaticContentTest(LiveServerTestCase):
    """The rail shell, its scripts, and the structural hooks page tasks fill.

    Task 3 owns the shell, the core helpers and the rail. The page-specific
    structural pins name the task that replaces each with behavioural pins
    (Runs -> Task 5, Queue -> Task 6, Proposals -> Task 7, Review -> Task 8);
    Landing's behavioural pins landed in Task 4 and live in
    LandingStaticTest. No old pin was deleted without a replacement.
    """

    def get(self, path):
        s, _h, body = self.request("GET", path)
        self.assertEqual(s, 200, path)
        return body.decode()

    def index(self):
        return self.get("/")

    def css(self):
        return self.get("/static/style.css")

    def js(self, name):
        return self.get("/static/js/%s.js" % name)

    # ---- shell ----------------------------------------------------------

    def test_the_page_has_the_rail_shell(self):
        text = self.index()
        self.assertIn('<header id="topbar">', text)
        self.assertIn('<aside id="rail"', text)
        self.assertIn('id="wb-nav-attention"', text)
        self.assertIn('id="rail-apps"', text)
        self.assertIn('id="wb-nav-system"', text)
        self.assertIn('id="count-attention"', text)
        self.assertIn('id="count-budget"', text)
        self.assertIn('id="rail-strip"', text)
        self.assertIn('id="rail-service"', text)
        self.assertIn('id="app-subnav"', text)
        self.assertIn('src="/static/js/workbench.js"', text)

    def test_a_terminal_landing_needs_commits_to_count_as_needs_you(self):
        """A stale infra_failed landing with nothing left on the work branch
        is not waiting on the operator. The per-app summary must not invent a
        Needs You row for it while the global card shows none."""
        text = self.js("workbench")
        self.assertIn(
            'if (commits && (ls === "held" || ls === "exhausted" '
            '|| ls === "infra_failed")) s.needs += 1;', text)

    def test_the_page_puts_the_token_clock_in_the_rail(self):
        """The token clock sits in the global telemetry topbar beside the brand."""
        text = self.index()
        for el in ('id="pricing"', 'id="pricing-state"',
                   'id="pricing-until"'):
            self.assertIn(el, text)
        self.assertLess(text.index('class="brand"'), text.index('id="pricing"'))
        self.assertLess(text.index('id="pricing"'), text.index("</header>"))

    def test_the_rail_holds_the_model_picker(self):
        """Global Executor & Reviewer model pickers live in the Autopilot &
        Models system view with a status line under them."""
        text = self.index()
        for token in ('id="model-select"', 'id="model-variant"',
                      'id="reviewer-model-select"', 'id="reviewer-model-variant"',
                      'id="model-note"', 'for="model-select"',
                      'for="reviewer-model-select"'):
            self.assertIn(token, text)
        at = text.index('id="model-select"')
        self.assertGreater(at, text.index('id="page-budget"'))

    def test_the_model_picker_loads_and_saves_through_the_api(self):
        rail = self.js("rail")
        for token in ('fetchJSON("/api/models")', '"POST"',
                      "model-select", "model-variant", "model-note",
                      "optgroup", "variants", "JSON.stringify"):
            self.assertIn(token, rail)
        css = self.css()
        self.assertIn(".model-pick", css)
        self.assertIn(".model-pick select", css)

    def test_the_page_has_the_five_pages(self):
        text = self.index()
        for page in ("review", "queue", "runs", "landing", "proposals", "plans", "budget"):
            self.assertIn('<section class="page" id="page-%s" hidden>' % page,
                          text)
            start = text.index('<section class="page" id="page-%s" hidden>'
                               % page)
            section = text[start:text.index("</section>", start)]
            self.assertIn('<div class="page-body', section)

    def test_the_action_lines_are_status_regions(self):
        text = self.index()
        for pid in ("status", "queue-status", "land-status",
                    "proposal-status", "runs-status"):
            self.assertIn('id="%s" class="status-line" role="status"' % pid,
                          text)

    def test_the_page_loads_the_scripts_in_order(self):
        text = self.index()
        pos = -1
        for name in ("core", "rail", "needs", "review", "queue", "runs",
                     "landing", "proposals"):
            src = 'src="/static/js/%s.js"' % name
            at = text.find(src)
            self.assertGreater(at, pos, src)
            pos = at
        self.assertNotIn("app.js", text)

    def test_the_old_script_is_gone(self):
        """Deleting static/app.js is deliberate: nothing may fetch it."""
        s, _h, _b = self.request("GET", "/static/app.js")
        self.assertEqual(s, 404)

    def test_no_script_calls_confirm(self):
        """Bug fix 5: native confirm() is replaced by inline two-step
        confirms, everywhere."""
        for name in ("core", "rail", "needs", "review", "queue", "runs",
                     "landing", "proposals"):
            self.assertNotIn("confirm(", self.js(name), name)
        self.assertNotIn("confirm(", self.index())

    # ---- core -----------------------------------------------------------

    def test_the_core_script_exposes_the_shared_helpers(self):
        text = self.js("core")
        for token in ("function esc(", "function el(",
                      "async function fetchJSON(", "async function busy(",
                      "function twoStep(", "function setStatus(",
                      "function age(", "function elapsed(", "function remaining(",
                      "function mono(",
                      "function showPage(", "function setApp(",
                      "const PAGES = {}", "const state = {"):
            self.assertIn(token, text)

    def test_the_core_exposes_one_shared_app_selection(self):
        """The Review, Queue and Runs chips all read the one `state.app`; a
        chip click on any of them calls `setApp`, which re-renders the active
        page, so the choice follows across the three pages."""
        text = self.js("core")
        self.assertIn('app: "All",', text)
        self.assertNotIn("queue: { app", text)
        self.assertNotIn("runs: { app", text)
        start = text.index("function setApp(")
        end = text.find("\nfunction ", start + 1)
        setter = text[start:end if end >= 0 else len(text)]
        self.assertIn("state.app = app", setter)
        self.assertIn("PAGES[state.page]", setter)
        self.assertIn("pg.onShow", setter)

    def test_the_core_script_escapes_interpolated_text(self):
        text = self.js("core")
        self.assertIn("function esc(", text)
        for entity in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
            self.assertIn(entity, text)

    def test_core_two_step_confirms_without_a_native_dialog(self):
        """Replaces the old land/discard `confirm(` pins: the helper arms the
        button, the second click fires, and the label resets after 4 s."""
        text = self.js("core")
        for token in ("btn.dataset.confirming", "btn.dataset.label",
                      "confirmLabel", "setTimeout", "4000"):
            self.assertIn(token, text)

    def test_core_busy_disables_the_button_while_the_request_runs(self):
        """Bug fix 6: every action button disables while in flight."""
        text = self.js("core")
        self.assertIn("btn.disabled = true;", text)
        self.assertIn("finally { btn.disabled = false; }", text)

    def test_the_core_tick_rearms_after_a_failed_fetch(self):
        """Replaces the old rearm pin: the catch leaves `active` false so the
        10 s cadence re-arms; RAIL.active keeps it at 2 s while work is live."""
        text = self.js("core")
        start = text.index("async function tickUI()")
        end = text.index('document.querySelectorAll(".nav-item")', start)
        tick = text[start:end]
        self.assertIn("try {", tick)
        self.assertIn("} catch (e) {", tick)
        self.assertIn("RAIL.refresh()", tick)
        self.assertIn("setTimeout(tickUI, active ? 2000 : 10000);", tick)

    def test_the_router_swaps_pages_and_marks_the_rail(self):
        text = self.js("core")
        self.assertIn('p.hidden = p.id !== "page-" + name', text)
        self.assertIn('n.setAttribute("aria-current", "page")', text)
        self.assertIn('n.removeAttribute("aria-current")', text)
        self.assertIn('showPage("review")', text)

    def test_the_keyboard_table_dispatches_to_the_current_page(self):
        text = self.js("core")
        for token in ("PAGES[state.page]", "pg.keys[e.key]", '"INPUT"',
                      '"TEXTAREA"', '"SELECT"', "e.preventDefault()"):
            self.assertIn(token, text)

    def test_modifier_combos_never_reach_a_page_accelerator(self):
        """⌘L must not open Live and Ctrl-R must not dispatch again: a keydown
        with a held modifier leaves the per-page map alone."""
        text = self.js("core")
        start = text.index('document.addEventListener("keydown"')
        handler = text[start:text.index("});", start)]
        self.assertIn("e.ctrlKey || e.metaKey || e.altKey", handler)
        self.assertLess(handler.index("e.ctrlKey"),
                        handler.index("PAGES[state.page]"))

    def test_the_core_helper_asks_for_notification_permission_once(self):
        """The rail only fires a notification when permission is granted; the
        first work-starting action asks, through one shared helper."""
        core = self.js("core")
        for token in ("function requestNotify(", "window.Notification",
                      'Notification.permission === "default"',
                      "Notification.requestPermission()"):
            self.assertIn(token, core)

    # ---- rail -----------------------------------------------------------

    def test_the_rail_script_polls_the_overview(self):
        """Replaces the old notifications/answers and strip pins: the rail is
        the only writer of the badges, strip and service state, and the
        needs-you count drives desktop notifications."""
        text = self.js("rail")
        for token in ("/api/overview", "count-queue", "count-runs",
                      "count-landing", "count-proposals", "queue_pending",
                      "runs_active", "probes_active", "unlanded_commits",
                      "proposals_pending", "rail-strip", "rail-service",
                      "Notification", "a session needs an answer"):
            self.assertIn(token, text)

    def test_the_rail_active_state_drives_the_short_cadence(self):
        """Replaces the old parked/running probe cadence pin, both halves:
        a parked probe arrives as needs_you; a running probe with nothing else
        live arrives as probes_active. A live critique arrives as
        critiques_active (running/parked) -- a critique that finishes during
        the tick must surface its proposals at the next 2 s beat, not up to
        10 s later. A live repair arrives as repairs_active for the same
        reason: the Landing card's fix chip must settle at the 2 s beat. Any
        one of these alone keeps that cadence."""
        rail = " ".join(self.js("rail").split())
        # The strip's running number and the active flag both count running
        # probes; the Runs badge stays runs_active only.
        self.assertIn("const running = d.counts.runs_active + "
                      "d.counts.probes_active;", rail)
        self.assertIn("const critiques = d.counts.critiques_active || 0;",
                      rail)
        self.assertIn("const repairs = d.counts.repairs_active || 0;",
                      rail)
        self.assertIn("RAIL.active = running > 0 || landings > 0 "
                      "|| critiques > 0 || repairs > 0 "
                      "|| d.counts.needs_you > 0;", rail)
        self.assertIn("return RAIL.active;", rail)
        self.assertIn("setTimeout(tickUI, active ? 2000 : 10000);",
                      self.js("core"))

    def test_a_landing_alone_keeps_the_short_cadence(self):
        """Feedback fix review: dropping landings from RAIL.active left a
        land with no batch/probe/needs-you on the 10 s cadence, so the nav
        accent, strip count, in-flight chip and landed history went stale."""
        rail = " ".join(self.js("rail").split())
        self.assertIn("RAIL.active = running > 0 || landings > 0 "
                      "|| critiques > 0 || repairs > 0 "
                      "|| d.counts.needs_you > 0;", rail)

    def test_the_rail_marks_a_running_landing_and_keeps_runs_for_batches(self):
        """Feedback fix: a landing is not a run. The Runs badge stays
        runs_active; the Landing nav item goes accent and the strip gains its
        own ` · N landing` segment while landings_active is above zero."""
        rail = self.js("rail")
        self.assertIn("d.counts.landings_active", rail)
        self.assertIn('.nav-item[data-page="landing"]', rail)
        self.assertIn('classList.toggle("landing", landings > 0)', rail)
        self.assertIn('append(" · " + landings + " landing")', rail)
        # The running number is still runs + probes; a landing is not folded
        # into it.
        self.assertIn("const running = d.counts.runs_active + "
                      "d.counts.probes_active;", rail)

    def test_the_rail_strip_names_the_batches_waiting_for_a_slot(self):
        """Queued dispatch: a queued-only batch stays out of runs_active but
        the strip still says how many are in line for a session slot."""
        rail = self.js("rail")
        self.assertIn("d.counts.runs_queued", rail)
        self.assertIn('append(" · " + queued + " waiting")', rail)

    def test_the_rail_paints_the_token_clock(self):
        """The badge's whole contract: the overview's pricing state as the
        chip's words, half-price green or full-price amber on the chip, and
        the countdown to the next flip."""
        rail = self.js("rail")
        self.assertIn("d.pricing", rail)
        self.assertIn('"working hours"', rail)
        self.assertIn('"overtime"', rail)
        self.assertIn('$("pricing-state")', rail)
        self.assertIn('classList.toggle("warn", over)', rail)
        self.assertIn('classList.toggle("ok", !over)', rail)
        self.assertIn('$("pricing-until").textContent = remaining(', rail)
        self.assertIn('$("pricing").hidden = false', rail)

    def test_the_rail_landing_state_has_an_accent_rule(self):
        css = self.css()
        self.assertIn(".rail-item.landing {", css)
        rule = css[css.index(".rail-item.landing {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("var(--run)", rule)

    def test_the_token_clock_has_its_own_rail_style(self):
        css = self.css()
        self.assertIn(".pricing {", css)
        self.assertIn(".pricing-until {", css)

    def test_the_local_time_helper_parses_zoneless_stamps_as_utc(self):
        """Feedback fix: viewer-local timestamps. A stamp with no zone suffix
        is the server's UTC and gains the Z; an unparseable value returns
        unchanged instead of rendering `Invalid Date`. Review: a date-only
        value (`2026-10-05`) must not gain a Z -- `2026-10-05Z` is invalid."""
        core = self.js("core")
        self.assertIn("function localTime(", core)
        helper = core[core.index("function localTime("):]
        helper = helper[:helper.index("\nfunction ", 1)]
        self.assertIn("/(Z|[+-]\\d{2}:\\d{2})$/i", helper)
        self.assertIn('raw.indexOf("T") < 0', helper)
        self.assertIn('? raw : raw + "Z"', helper)
        self.assertIn("isNaN(d.getTime())", helper)
        self.assertIn("return raw;", helper)
        self.assertIn("toLocaleString(undefined", helper)
        for opt in ('day: "2-digit"', 'month: "short"', 'hour: "2-digit"',
                    'minute: "2-digit"'):
            self.assertIn(opt, helper)

    # ---- stylesheet ------------------------------------------------------

    def test_the_stylesheet_guards_the_hidden_attribute(self):
        """Bug fix 1: the gallery bug — author `display` rules must never
        defeat `hidden`; the guard is the first rule after the reset."""
        css = self.css()
        guard = "[hidden] { display: none !important; }"
        self.assertIn(guard, css)
        self.assertLess(css.index(guard), css.index("#app {"))
        self.assertIn(".gallery", css)

    def test_the_stylesheet_defines_the_daylight_tokens(self):
        css = self.css()
        tokens = {
            "--bg": "#f6f6f4", "--card": "#ffffff",
            "--border": "#dcdcd8", "--border-soft": "#ecece8",
            "--text": "#18181b", "--muted": "#65666e",
            "--accent": "#18181b", "--accent-weak": "#ebebee",
            "--accent-line": "#d4d4d8",
            "--ok": "#047857", "--ok-bg": "#e6f6ef",
            "--warn": "#b45309", "--warn-bg": "#fef3dc",
            "--bad": "#be123c", "--bad-bg": "#fce8ee",
            "--run": "#1d4ed8", "--run-bg": "#e8f0fe",
        }
        for token, value in tokens.items():
            self.assertIn("%s: %s;" % (token, value), css)

    def test_the_stylesheet_has_the_component_kit(self):
        css = self.css()
        for selector in (".btn {", ".btn.primary", ".btn.secondary",
                         ".btn.danger", ".btn.link", ".btn:focus-visible",
                         ".btn:disabled", ".chip {", ".chip.ok", ".chip.warn",
                         ".chip.bad", ".chip.run", ".chip.dim", ".card {",
                         ".panel {", ".pane {", ".empty {",
                         ".status-line {", ".field {",
                         '.rail-item[aria-current="page"]',
                         ".meter {", ".dot {"):
            self.assertIn(selector, css)

    # ---- task 9: audit sweep and a11y -----------------------------------

    def test_the_rail_service_keeps_its_class_while_reporting_state(self):
        """Task 9: rail.js wiped its own `rail-service` class by assigning
        className; the state toggles the err class instead."""
        rail = self.js("rail")
        self.assertIn('$("rail-service").classList.toggle("err"', rail)
        self.assertNotIn('$("rail-service").className', rail)

    # ---- device flavours: the Done working button ------------------------

    def test_the_rail_foot_has_the_done_working_button_and_device_line(self):
        page = self.index()
        self.assertIn('id="device-done"', page)
        self.assertIn('id="device-note"', page)
        self.assertIn(">Done working<", page)
        self.assertLess(page.index('id="device-done"'),
                        page.index('id="device-note"'))
        self.assertLess(page.index('id="device-done"'),
                        page.index("</aside>"))

    def test_rail_paints_the_device_block_and_posts_the_click(self):
        rail = self.js("rail")
        for token in ('d.device', '"device-done"', '"device-note"',
                      "dv.connected", "dv.job", "dv.probe",
                      'fetchJSON("/api/device/done-working"',
                      'method: "POST"'):
            self.assertIn(token, rail)

    def test_the_done_button_is_styled_full_width(self):
        css = self.css()
        self.assertIn("#device-done", css)

    def test_every_page_documents_its_keyboard_table(self):
        """Spec shell: the per-page keyboard table is documented in the UI;
        every page carries a hint naming its keys (Review's lives with its
        decision buttons)."""
        text = self.index()
        hints = {
            "review-keys": ("j/k", "x", "d", "f", "g", "p"),
            # Queue dropped its header hint for the dispatch button; the
            # remaining keys ride the hint under the table, and s rides the
            # Sync button title. Probe device moved to Review.
            "queue-keys": ("j/k", "Enter"),
            "runs-keys": ("j/k", "Enter", "d", "t", "b"),
            "landing-keys": ("j/k", "Enter", "b"),
            "proposals-keys": ("j/k", "a", "d", "s"),
        }
        for hid, keys in hints.items():
            marker = 'class="hint" id="%s"' % hid
            self.assertIn(marker, text)
            hint = text[text.index(marker):]
            hint = hint[:hint.index("</")]
            for key in keys:
                self.assertIn(key, hint, "%s must document %s" % (hid, key))

    def test_dynamic_status_lines_are_status_regions(self):
        """Task 9 a11y: the inline/live lines the scripts create carry
        role="status" like the static action lines."""
        core = self.js("core")
        self.assertIn("function statusEl(", core)
        self.assertIn('n.setAttribute("role", "status")', core)
        for name in ("review", "runs", "proposals", "needs"):
            text = self.js(name)
            self.assertNotIn('el("p", "status-line")', text, name)
            self.assertIn("statusEl()", text, name)

    def test_dynamic_form_fields_have_associated_labels(self):
        """Task 9 a11y: the answer fields built by the scripts pair their
        label and input through one generated id."""
        cases = (("review", "inlineFields", "review-field-"),
                 ("runs", "waitingFields", "live-field-"),
                 ("proposals", "critiqueInlineFields", "critique-field-"),
                 ("needs", "waitingFields", "needs-field-"))
        for name, fn_name, prefix in cases:
            text = self.js(name)
            fields = None
            for chunk in re.split(r"\n(?=(?:async )?function )", text):
                if chunk.startswith("function %s(" % fn_name):
                    fields = chunk
                    break
            self.assertIsNotNone(fields, "%s.js has no %s" % (name, fn_name))
            self.assertIn('const fid = "%s" + (++' % prefix, fields)
            self.assertIn('for="\' + fid + \'"', fields)
            self.assertIn('id="\' + fid + \'"', fields)

    def test_an_empty_state_exists_on_every_page(self):
        """Sweep: every page has a `.empty` next step — Review's is in the
        markup, the other four build theirs."""
        index = self.index()
        self.assertIn('id="review-empty" class="empty"', index)
        for name in ("queue", "runs", "landing", "proposals"):
            self.assertIn('"empty"', self.js(name), name)

    def test_the_card_header_has_its_own_rule_and_selector(self):
        """Task 9: `.card-h` was emitted with no rule; the header now owns its
        look and Landing uses it instead of borrowing `.row`."""
        css = self.css()
        self.assertIn(".card-h {", css)
        self.assertIn(".card-h:last-child", css)
        landing = self.js("landing")
        self.assertIn('class="card-h"', landing)
        self.assertNotIn('class="row card-h"', landing)
        self.assertIn('querySelector(".card-h")', landing)

    def test_the_selected_card_head_gets_a_visible_cursor(self):
        """Fix review: markPos toggles `.on` on the `.card-h` head, so the
        rule must exist or the landing j/k cursor is invisible; the cursor
        colour is a token shared with the runs and proposal rows."""
        css = self.css()
        self.assertIn(".card-h.on {", css)
        rule = css[css.index(".card-h.on {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("outline", rule)
        self.assertIn("var(--cursor-line)", rule)
        self.assertIn("--cursor-line: #18181b;", css)

    def test_the_live_pane_entries_have_styles(self):
        """Task 9: multiple live entries rendered with no separation; the
        scaffolding classes now style as token-based cards."""
        css = self.css()
        for selector in (".live-entries {", ".live-entry {", ".live-meta {",
                         ".live-controls {"):
            self.assertIn(selector, css)
        entry = css[css.index(".live-entry {"):]
        entry = entry[:entry.index("}")]
        self.assertIn("var(--radius-panel)", entry)
        self.assertIn("var(--border-soft)", entry)

    def test_the_repeated_literals_are_hoisted_into_tokens(self):
        """Task 9: the four most-repeated literals live once, in :root."""
        css = self.css()
        for literal, token in (
                ("#ededeb", "--fill"),
                ("#4a4a52", "--text-2"),
                ("#f2f2ef", "--fill-quiet"),
                ("rgba(24, 24, 27, .28)", "--focus-ring")):
            self.assertIn("%s: %s;" % (token, literal), css)
            self.assertEqual(css.count(literal), 1,
                             "%s must appear only in :root" % literal)

    def test_no_script_writes_an_inline_style(self):
        """Task 9 sweep: the stylesheet owns every rule; no `.style.` writes
        and no `style=` attributes come from the page scripts."""
        for name in ("core", "rail", "needs", "review", "queue", "runs",
                     "landing", "proposals", "budget", "workbench"):
            text = self.js(name)
            self.assertNotIn(".style.", text, name)
            self.assertNotIn("style=", text, name)
        self.assertNotIn("style=", self.index())

    def test_no_load_render_or_poll_path_writes_an_action_line(self):
        """Task 9 sweep: a status line is only ever written by a named action
        handler, never by a load/render/poll/select path."""
        tick_prefixes = ("load", "render", "poll", "schedule", "attach",
                         "mount", "update", "show", "refresh", "select",
                         "move", "mark", "toggle")
        for name in ("core", "rail", "needs", "review", "queue", "runs",
                     "landing", "proposals"):
            text = self.js(name)
            for chunk in re.split(r"\n(?=(?:async )?function )", text):
                m = re.match(r"(?:async )?function ([A-Za-z_$][\w$]*)", chunk)
                if not m or "setStatus(" not in chunk:
                    continue
                fn = m.group(1)
                self.assertFalse(
                    fn.startswith(tick_prefixes),
                    "%s.js: %s writes a status line from a tick path"
                    % (name, fn))

    # ---- page structure --------------------------------------------------

    def test_the_review_page_has_the_gallery_and_decision_controls(self):
        """The page's structural hooks; the behavioural pins are in
        ReviewStaticTest (Task 8)."""
        text = self.index()
        for pid in ("review-apps", "review-probe", "review-probe-status",
                    "review-status", "review-latest", "gallery", "img", "cap",
                    "panel", "route", "shot-note", "status", "panel-empty",
                    "note", "review-earlier", "review-earlier-list",
                    "review-empty"):
            self.assertIn('id="%s"' % pid, text)
        self.assertIn('<div class="decide">', text)
        for kind in ("confirm", "dismiss", "feature", "clean"):
            self.assertIn('data-kind="%s"' % kind, text)

    def test_the_queue_page_has_the_task_table_and_controls(self):
        """The page's structural hooks; the behavioural pins are in
        QueueStaticTest (Task 6)."""
        text = self.index()
        for pid in ("queue-apps", "queue-sync", "queue-dispatch",
                    "queue-status", "queue-rows",
                    "queue-finished"):
            self.assertIn('id="%s"' % pid, text)
        self.assertNotIn('id="queue-probe"', text)
        self.assertNotIn('id="queue-probe-status"', text)
        self.assertNotIn('id="queue-probe-view"', text)
        start = text.index('id="queue-rows"')
        self.assertIn("<tbody>", text[start:text.index("</table>", start)])

    def test_the_runs_page_has_its_shell_and_the_detail_pane(self):
        """The page's structural hooks; dispatch lives on Queue now, and the
        action line carries the abort results."""
        text = self.index()
        for pid in ("runs-apps", "batch-list", "runs-status",
                    "runs-pane", "runs-pane-title", "runs-pane-close",
                    "runs-pane-body"):
            self.assertIn('id="%s"' % pid, text)
        self.assertNotIn('id="runs-dispatch"', text)
        self.assertIn('<section class="pane" id="runs-pane" hidden>', text)

    def test_the_landing_page_has_the_cards_and_history(self):
        """The page's three hooks; the behavioural pins are in
        LandingStaticTest (Task 4)."""
        text = self.index()
        for pid in ("land-status", "to-land", "landed"):
            self.assertIn('id="%s"' % pid, text)

    def test_the_proposals_page_has_the_cards_and_controls(self):
        """The page's structural hooks; the behavioural pins are in
        ProposalsStaticTest (Task 7). The critique select is gone: the app
        chips are the shared selection, like Queue and Runs."""
        text = self.index()
        for pid in ("proposal-apps", "proposal-sync", "critique-status",
                    "critique-start", "proposal-status", "proposal-cards"):
            self.assertIn('id="%s"' % pid, text)
        self.assertNotIn('id="critique-app"', text)


class PageIsolationTest(LiveServerTestCase):
    """The page scripts are classic scripts sharing one global scope, so two
    files declaring the same top-level name silently hijack each other's
    calls: Queue's renderRows ran Runs' function and Queue's movePos ran
    Landing's, with every static pin still green. Each page file is now an
    IIFE exposing only PAGES.<name>; these pins keep the collision from
    coming back."""

    PAGES = ("review", "queue", "runs", "landing", "proposals")
    OPENER = "(function () {"
    CLOSER = "})();"
    # Top-level declarations only: an indented const/let is a local.
    DECL = re.compile(
        r"^(?:(?:async )?function|const|let)\s+([A-Za-z_$][\w$]*)",
        re.MULTILINE)

    def js(self, name):
        s, _h, body = self.request("GET", "/static/js/%s.js" % name)
        self.assertEqual(s, 200, name)
        return body.decode()

    def inner(self, name):
        """The wrapper-stripped body, with the wrapping itself asserted."""
        text = self.js(name)
        lines = text.rstrip("\n").split("\n")
        self.assertEqual(lines[0], self.OPENER, name)
        self.assertEqual(lines[-1], self.CLOSER, name)
        return "\n".join(lines[1:-1])

    def test_every_page_file_is_an_iife(self):
        for name in self.PAGES:
            text = self.js(name)
            self.assertTrue(text.startswith(self.OPENER + "\n"),
                            "%s.js must open with the IIFE" % name)
            self.assertTrue(text.rstrip("\n").endswith(self.CLOSER),
                            "%s.js must close with })();" % name)

    def test_top_level_declarations_are_pairwise_disjoint_across_pages(self):
        """Only a declaration outside the IIFE lands in the shared scope.

        Same-named helpers inside two wrappers are fine -- each file calls
        its own local version (queue.js and runs.js both keep renderRows,
        renderChips, selectApp and onAppClick) -- so disjointness is checked
        on what each file leaves at the script's top level, not on what the
        wrapper privately scopes. A file without the full wrapper counts as
        entirely top-level, so the pre-fix files fail here."""
        declared = {}
        for name in self.PAGES:
            lines = self.js(name).rstrip("\n").split("\n")
            wrapped = (lines and lines[0] == self.OPENER
                       and lines[-1] == self.CLOSER)
            declared[name] = set(self.DECL.findall("" if wrapped
                                                   else "\n".join(lines)))
        for i, a in enumerate(self.PAGES):
            for b in self.PAGES[i + 1:]:
                overlap = declared[a] & declared[b]
                self.assertEqual(
                    overlap, set(),
                    "%s.js and %s.js declare the same top-level name(s): %s"
                    % (a, b, ", ".join(sorted(overlap))))

    def test_each_page_file_registers_its_page_once_inside_the_wrapper(self):
        for name in self.PAGES:
            text = self.js(name)
            self.assertEqual(text.count("PAGES." + name), 1,
                             "%s.js must assign PAGES.%s exactly once"
                             % (name, name))
            self.assertIn("PAGES.%s = {" % name, self.inner(name),
                          "%s.js must register its page inside the wrapper"
                          % name)


class LandingStaticTest(LiveServerTestCase):
    """Task 4: the Landing page and its summary pane.

    There is no JS harness on this machine, so the page's behaviour is pinned
    on its source the way the other static pins are: each function is sliced
    and its calls, URLs, call order and state transitions are checked. The
    README walkthrough covers what these cannot (event dispatch, rendering).
    """

    def js(self):
        s, _h, body = self.request("GET", "/static/js/landing.js")
        self.assertEqual(s, 200)
        return body.decode()

    def core(self):
        s, _h, body = self.request("GET", "/static/js/core.js")
        self.assertEqual(s, 200)
        return body.decode()

    def fn(self, name):
        """The source of one top-level function, up to the next one."""
        text = self.js()
        for chunk in re.split(r"\n(?=(?:async )?function )", text):
            if chunk.startswith("function %s(" % name) or \
                    chunk.startswith("async function %s(" % name):
                return chunk
        self.fail("landing.js has no function %s" % name)

    def test_the_page_registers_ticks_keys_and_the_review_toggle(self):
        text = self.js()
        self.assertIn(
            "PAGES.landing = { onShow: loadLanding, onTick: loadLanding, "
            "keys: {",
            text)
        after = text[text.index("PAGES.landing = {"):]
        for key in ("j: () => movePos(1)", "k: () => movePos(-1)",
                    "Enter: toggleReview", "b: closeReview"):
            self.assertIn(key, after)
        self.assertNotIn("function ", after,
                         "the page registration must be the last thing")
        self.assertIn("state.landing.pos", self.fn("movePos"))
        self.assertIn("openReview", self.fn("toggleReview"))
        self.assertIn("closeReview", self.fn("toggleReview"))
        self.assertIn('addEventListener("click", onLandAction)', text)

    def test_the_card_position_is_a_number_and_enter_opens_it(self):
        """The found bug: state.landing had no pos, so j/k did NaN arithmetic
        and Enter resolved nothing. The position is initialised in core,
        coerced and clamped in the page, and Enter resolves that row."""
        self.assertIn("landing: { open: null, pos: 0 },", self.core())
        clamp = self.fn("clampPos")
        self.assertIn("Number(n) || 0", clamp)
        self.assertIn("Math.max(0, len - 1)", clamp)
        self.assertIn("clampPos(state.landing.pos",
                      self.fn("loadLanding"))
        self.assertIn("clampPos(state.landing.pos + delta",
                      self.fn("movePos"))
        enter = self.fn("toggleReview")
        self.assertIn("rows[clampPos(state.landing.pos, rows.length)]", enter)
        self.assertIn("openReview(row.repo)", enter)
        self.assertIn("closeReview()", enter)

    def test_a_tainted_commit_chips_the_card(self):
        """Spec Landing: the card's provenance chip can read `tainted`, from
        the server's annotation lookup; the pane carries the note text."""
        text = self.js()
        self.assertIn("r.tainted", text)
        self.assertIn('"chip warn"', text)
        self.assertIn(">tainted</span>", text)

    def test_the_header_counts_the_fixes_on_foreman_work(self):
        self.assertIn("renderCount(rows)", self.fn("loadLanding"))
        count = self.fn("renderCount")
        self.assertIn('$("landing-ctx")', count)
        self.assertIn('n + " fix"', count)
        self.assertIn('(n === 1 ? "" : "es")', count)
        self.assertIn('" on foreman/work"', count)

    def test_cards_render_repo_base_count_sha_subject_and_the_gate_chip(self):
        text = self.js()
        for token in ('$("to-land")', "esc(r.repo)", "esc(r.base)",
                      "r.commits || []", "commits.length",
                      "esc(c.sha)", "esc(c.subject)",
                      "gateChip(", "r.last_gate", "gate ✓", "gate —",
                      '"chip ok"', '"chip dim"'):
            self.assertIn(token, text)

    def test_review_opens_a_pane_that_a_tick_never_hides(self):
        text = self.js()
        # Bug fix 2: no path may hide the pane; it is moved or removed.
        self.assertNotIn("hidden = true", text)
        self.assertNotIn(".hidden =", text)
        opening = self.fn("openReview")
        self.assertIn("state.landing.open = repo", opening)
        self.assertIn("state.landing.pane = buildPane()", opening)
        self.assertIn("loadReview(repo)", opening)
        closing = self.fn("closeReview")
        self.assertIn("state.landing.open = null", closing)
        self.assertIn("removeChild(state.landing.pane)", closing)
        # Every tick re-renders the cards, then re-attaches the open pane.
        self.assertIn("renderCards(rows)", self.fn("loadLanding"))
        self.assertIn("attachPane()", self.fn("renderCards"))
        attach = self.fn("attachPane")
        self.assertIn("appendChild(state.landing.pane)", attach)
        self.assertIn("closeReview()", attach)

    def test_land_is_two_step_and_posts_only_from_the_confirm_callback(self):
        land = self.fn("land")
        self.assertIn('twoStep(btn, "Confirm land"', land)
        self.assertIn("busy(btn", land)
        self.assertIn('method: "POST"', land)
        self.assertIn("/land", land)
        self.assertLess(land.index('twoStep(btn, "Confirm land"'),
                        land.index("/land"),
                        "the land request must live in the confirm callback")
        handler = self.fn("onLandAction")
        self.assertNotIn("fetch(", handler)
        self.assertIn("land(repo, base, btn)", handler)

    def test_discard_is_two_step_and_posts_the_sha_to_revert(self):
        discard = self.fn("discard")
        self.assertIn('twoStep(btn, "Confirm discard"', discard)
        self.assertIn("busy(btn", discard)
        self.assertIn("/revert", discard)
        self.assertIn("JSON.stringify({ sha: sha })", discard)
        self.assertLess(discard.index("twoStep("), discard.index("/revert"))
        self.assertIn("discard(repo, btn.dataset.sha, btn)",
                      self.fn("onLandAction"))

    def test_the_review_loads_the_diff_first_and_always(self):
        review = self.fn("loadReview")
        self.assertIn('fetch("/api/repos/" + repo + "/diff")', review)
        self.assertIn("renderDiff(diffBox, diffText)", review)
        self.assertIn("refreshSummary(repo, false)", review)
        self.assertLess(review.index("renderDiff(diffBox, diffText)"),
                        review.index("refreshSummary(repo, false)"),
                        "the diff renders before any summary state")

    def test_summary_get_404_starts_a_generation(self):
        text = self.js()
        self.assertIn('fetch("/api/repos/" + repo + "/summary")', text)
        refresh = self.fn("refreshSummary")
        self.assertIn("r.status === 404", refresh)
        self.assertIn("startSummary(repo, force)", refresh)
        start = self.fn("startSummary")
        self.assertIn('method: "POST"', start)
        self.assertIn("force ? { force: true } : {}", start)

    def test_generating_re_polls_every_two_seconds(self):
        schedule = self.fn("scheduleSummaryPoll")
        self.assertIn("setTimeout", schedule)
        self.assertIn("2000", schedule)
        self.assertIn("pollSummary(repo)", schedule)
        poll = self.fn("pollSummary")
        self.assertIn('rec.status === "generating"', poll)
        self.assertIn("scheduleSummaryPoll(repo)", poll)
        # A POST that answers 202 routes the record through the same apply:
        # generating starts the poll, ready/failed render.
        start = self.fn("startSummary")
        self.assertIn("applySummary(repo, rec)", start)
        apply_fn = self.fn("applySummary")
        self.assertIn('rec.status === "generating"', apply_fn)
        self.assertIn("scheduleSummaryPoll(rec.repo)", apply_fn)

    def test_a_failed_summary_tick_keeps_generating_and_rearms(self):
        poll = self.fn("pollSummary")
        self.assertNotIn("setStatus", poll)
        self.assertIn("catch (e) { scheduleSummaryPoll(repo); return; }", poll)
        catch = poll[poll.index("catch (e)"):]
        self.assertNotIn("renderSummaryFail", catch)
        self.assertNotIn("renderSummaryNotice", catch)

    def test_ready_renders_what_check_and_provenance_escaped(self):
        ready = self.fn("renderSummary")
        self.assertIn("rec.text", ready)
        self.assertIn(".what", ready)
        self.assertIn(".check", ready)
        self.assertIn("esc(", ready)
        self.assertIn("provenanceHtml(rec.provenance)", ready)
        self.assertIn("Regenerate", ready)
        self.assertIn('data-action="regenerate"', ready)
        prov = self.fn("provenanceHtml")
        for token in ("prov.gate", "prov.source", "prov.notes", "esc("):
            self.assertIn(token, prov)

    def test_failed_renders_the_error_and_a_retry_button(self):
        fail = self.fn("renderSummaryFail")
        self.assertIn("esc(msg", fail)
        self.assertIn("Retry", fail)
        self.assertIn('data-action="retry"', fail)

    def test_a_missing_key_shows_the_409_text_without_a_retry(self):
        start = self.fn("startSummary")
        self.assertIn("r.status === 409", start)
        self.assertIn("renderSummaryNotice(repo, text)", start)
        self.assertNotIn("Retry", self.fn("renderSummaryNotice"))

    def test_an_empty_diff_shows_an_empty_state_and_never_posts(self):
        refresh = self.fn("refreshSummary")
        self.assertIn('r.text.indexOf("nothing to summarise")', refresh)
        self.assertIn('"Nothing to summarise', refresh)
        self.assertIn('"empty"', refresh)
        self.assertLess(refresh.index("nothing to summarise"),
                        refresh.index("startSummary(repo"),
                        "an empty branch must never start a generation")

    def test_an_empty_pending_list_renders_an_empty_state(self):
        render = self.fn("renderCards")
        self.assertIn("if (!rows.length)", render)
        self.assertIn('el("div", "empty"', render)
        self.assertIn("Nothing to land", render)

    def test_the_diff_lines_are_classed_and_set_as_text(self):
        diff = self.fn("renderDiff")
        self.assertIn('split("\\n")', diff)
        self.assertIn('charAt(0) === "+"', diff)
        self.assertIn('"add"', diff)
        self.assertIn('"del"', diff)
        self.assertIn('"ctx"', diff)
        self.assertIn("textContent", diff)
        self.assertIn('el("div", "l " + cls, line)', diff)
        self.assertNotIn("innerHTML", diff)

    def test_the_action_line_is_written_by_actions_only(self):
        for name in ("loadLanding", "loadLanded", "renderCards", "attachPane",
                     "renderSummary", "renderGenerating", "renderSummaryFail",
                     "renderSummaryNotice", "refreshSummary", "pollSummary",
                     "scheduleSummaryPoll", "loadReview"):
            self.assertNotIn("setStatus", self.fn(name),
                             "%s must not write the action line" % name)
        self.assertIn('setStatus("land-status"', self.fn("land"))
        self.assertIn('setStatus("land-status"', self.fn("discard"))

    def test_landed_history_is_quiet_and_comes_from_the_landings_route(self):
        text = self.js()
        self.assertIn('fetchJSON("/api/landings")', text)
        self.assertIn('$("landed")', text)
        landed = self.fn("loadLanded")
        for token in ("l.repo", "l.status", "l.post", "l.pre", "l.gate",
                      "localTime(", "slice(0, 10)"):
            self.assertIn(token, landed)

    def test_a_running_landing_shows_a_landing_chip_in_the_card_header(self):
        """Feedback fix 1: an in-flight land keeps its row and hides the
        actions, but the state must be visible as a chip, not only as a
        muted note line."""
        render = self.fn("renderCards")
        self.assertIn('r.landing.status === "running"', render)
        self.assertIn('class="chip run">landing…</span>', render)

    def test_the_commit_when_renders_in_the_viewers_local_time(self):
        """Feedback fix 2: the unlanded commit list stamps go through
        localTime, like the landed history below it."""
        render = self.fn("renderCards")
        self.assertIn("localTime(c.when)", render)

    def test_every_action_has_a_label(self):
        text = self.js()
        for label in ('"Review"', '"Hide review"', ">Land</button>",
                      ">Discard</button>", ">Regenerate</button>",
                      ">Retry</button>"):
            self.assertIn(label, text)

    def test_regenerate_disables_and_clears_a_pane_it_outlived(self):
        """Task 9: Regenerate disables its button while in flight and the
        line clears when the request finishes, whatever the pane did; a
        review opened mid-flight also clears it."""
        regen = self.fn("regenerate")
        self.assertIn("busy(btn", regen)
        self.assertIn("state.landing.regenerating = repo", regen)
        self.assertIn('setStatus("land-status", "", "")', regen)
        opening = self.fn("openReview")
        self.assertIn("state.landing.regenerating", opening)
        self.assertIn('setStatus("land-status", "", "")', opening)
        self.assertIn("regenerate(repo, btn)", self.fn("onLandAction"))

    def test_regenerate_clears_its_line_after_a_pane_closed_mid_flight(self):
        """Fix review: the close-then-complete order consumes the flag while
        the pane is gone, so the clear must not be gated on the pane still
        being open — otherwise `regenerating…` survives forever."""
        regen = self.fn("regenerate")
        guard = regen.index("state.landing.regenerating !== repo")
        clear = regen.index('setStatus("land-status", "", "")', guard)
        between = regen[guard:clear]
        self.assertNotIn("state.landing.open", between)

    def test_a_failed_landing_omits_manual_fix_button(self):
        """Auto-land dispatches repairs automatically on failed landings, so
        the redundant Fix landing button is omitted from the card."""
        render = self.fn("renderCards")
        self.assertNotIn(">Fix landing</button>", render)
        self.assertNotIn('data-action="fix"', render)

    def test_the_repair_state_chips_the_card(self):
        render = self.fn("renderCards")
        for token in ("r.repair", "fixing…", "fix waiting",
                      "fix ready", "fix failed"):
            self.assertIn(token, render)
        self.assertIn("r.repair", self.fn("signature"))
        self.assertIn("r.repairable", self.fn("signature"))


class RunsStaticTest(LiveServerTestCase):
    """Task 5: the Runs page and its single proof/diff/live pane.

    There is no JS harness on this machine, so the page's behaviour is pinned
    on its source the way the other static pins are: each function is sliced
    and its calls, URLs, call order and state transitions are checked. The
    README walkthrough covers what these cannot (event dispatch, rendering).
    The measured live-pane behaviours ported from the old Activity panel are
    pinned here too: controls reconcile only when the waiting identity
    changes, a double submit is blocked, an answer-stage refusal survives a
    successful live read, and a stale-answer 409 keeps the typed values.
    """

    def js(self):
        s, _h, body = self.request("GET", "/static/js/runs.js")
        self.assertEqual(s, 200)
        return body.decode()

    def core(self):
        s, _h, body = self.request("GET", "/static/js/core.js")
        self.assertEqual(s, 200)
        return body.decode()

    def index(self):
        s, _h, body = self.request("GET", "/")
        self.assertEqual(s, 200)
        return body.decode()

    def css(self):
        s, _h, body = self.request("GET", "/static/style.css")
        self.assertEqual(s, 200)
        return body.decode()

    def fn(self, name):
        """The source of one top-level function, up to the next one."""
        text = self.js()
        for chunk in re.split(r"\n(?=(?:async )?function )", text):
            if chunk.startswith("function %s(" % name) or \
                    chunk.startswith("async function %s(" % name):
                return chunk
        self.fail("runs.js has no function %s" % name)

    def test_the_page_registers_ticks_keys_and_the_pane_interface(self):
        text = self.js()
        self.assertIn(
            "PAGES.runs = { onShow: loadRuns, onTick: loadRuns, keys: {", text)
        after = text[text.index("PAGES.runs = {"):]
        for key in ('j: () => moveRow(1)', 'k: () => moveRow(-1)',
                    'Enter: () => openPane("proof")',
                    'd: () => openPane("diff")',
                    't: () => openPane("live")', "b: closePane"):
            self.assertIn(key, after)
        self.assertNotIn("function ", after,
                         "the page registration must be the last thing")
        self.assertIn("state.runs.pos", self.fn("moveRow"))
        self.assertIn("runs: { pos: 0", self.core())
        self.assertIn('app: "All",', self.core())

    def test_the_app_chips_select_the_shared_context_from_the_registry(self):
        load = self.fn("loadRuns")
        self.assertIn('runsFetch("/api/batches")', load)
        self.assertIn('runsFetch("/api/queue")', load)
        self.assertIn('runsFetch("/api/pending")', load)
        self.assertIn('runsFetch("/api/probes")', load)
        self.assertIn("(queue && queue.repos)", load)
        self.assertIn("(probes && probes.repos)", load)
        chips = self.fn("renderChips")
        for token in ('$("runs-apps")', '"All"', "data-app", "state.app",
                      "app on"):
            self.assertIn(token, chips)
        select = self.fn("selectApp")
        self.assertIn("setApp(app)", select)
        self.assertNotIn("state.runs.app = app", select)
        self.assertIn("renderRuns()", select)
        click = self.fn("onAppClick")
        self.assertIn('closest("button[data-app]")', click)
        self.assertIn("selectApp(btn.dataset.app", click)
        # Dispatch lives on the Queue page now; Runs keeps only the shared
        # selection feeding its chips.
        selected = self.fn("selectedApp")
        self.assertIn('state.app === "All"', selected)

    def test_a_row_shows_id_summary_status_progress_and_provenance(self):
        rows = self.fn("renderRows")
        for token in ('$("batch-list")', "esc(r.repo)", "esc(e.task_id)",
                      "state.runs.tasks", "summary",
                      'r.done + "/" + r.total', "batchState(", "chipClass(",
                      "gate ✓", "gate ✕", "state.runs.tainted",
                      ">tainted</span>", "need"):
            self.assertIn(token, rows)
        self.assertIn("No runs", rows)          # empty state with a next step
        self.assertIn("from Queue", rows)       # dispatch moved to the Queue page

    def test_live_is_disabled_for_terminal_runs(self):
        active = self.fn("isActive")
        for status in ('"running"', '"parked"', '"queued"', '"starting"',
                       '"proving"'):
            self.assertIn(status, active)
        term = self.fn("terminal")
        self.assertIn("isActive(", term)
        rows = self.fn("renderRows")
        self.assertIn("terminal(r)", rows)
        self.assertIn('disabled title="run has ended"', rows)
        # The `t` key reaches the same pane opener, so openPane must refuse
        # Live for a terminal row exactly as the disabled button does.
        opened = self.fn("openPane")
        self.assertIn('which === "live" && terminal(row)', opened)

    def test_row_actions_open_the_one_pane_and_no_tick_hides_it(self):
        text = self.js()
        action = self.fn("onRunAction")
        for kind in ("proof", "diff", "live"):
            self.assertIn('openPane("%s")' % kind, action)
        opened = self.fn("openPane")
        self.assertIn("state.runs.pane = {", opened)
        self.assertIn("pane.hidden = false", opened)
        self.assertIn('$("runs-pane-title").textContent', opened)
        closed = self.fn("closePane")
        self.assertIn("state.runs.pane = null", closed)
        self.assertIn("pane.hidden = true", closed)
        self.assertIn("pane.remove()", closed)
        self.assertEqual(text.count("pane.hidden = true"), 1,
                         "closePane is the only hider of the pane")
        for name in ("loadRuns", "renderRuns", "renderRows", "renderChips",
                     "loadProof", "loadDiff", "loadLive",
                     "updateLiveEntry", "selectApp", "moveRow", "attachPane"):
            self.assertNotIn("closePane", self.fn(name),
                             "%s must not close the pane" % name)
            self.assertNotIn("pane.hidden", self.fn(name),
                             "%s must not hide the pane" % name)
        self.assertIn('$("runs-pane-close")', text)

    def test_the_pane_expands_inline_after_its_row_and_close_removes_it(self):
        """Feedback fix 3: the pane is an inline expansion, not a block under
        the whole list. openPane moves the cached node directly after the
        selected row and brings it into view."""
        opened = self.fn("openPane")
        self.assertIn("attachPane()", opened)
        self.assertIn('scrollIntoView({ block: "nearest" })', opened)
        attach = self.fn("attachPane")
        self.assertIn("state.runs.pane.batch", attach)
        self.assertIn('querySelectorAll(".row")', attach)
        self.assertIn("insertBefore(pane, row.nextSibling)", attach)
        # A filter that hides the row must not lose the pane: it parks at the
        # list's end; only Close removes it.
        self.assertIn("list.appendChild(pane)", attach)

    def test_a_list_rebuild_reinserts_the_open_pane_after_its_row(self):
        """The reference pattern (landing.js attachPane): the cached pane is
        moved back after its row by the renderer's innerHTML rebuild, and a
        pane already in place is left where it is."""
        rows = self.fn("renderRows")
        self.assertIn("attachPane()", rows)
        attach = self.fn("attachPane")
        self.assertIn("pane.previousElementSibling !== row", attach)
        self.assertIn("pane.parentNode !== list", attach)

    def test_closing_twice_is_a_no_op(self):
        """Feedback fix review: `b` twice (or `b` after the Close button)
        threw on the already-detached title/body nodes. closePane returns
        while no pane is open."""
        closed = self.fn("closePane")
        self.assertIn("if (!state.runs.pane) return;", closed)
        self.assertLess(closed.index("if (!state.runs.pane) return;"),
                        closed.index("pane.remove()"))

    def test_a_typed_live_answer_defers_the_row_rebuild(self):
        """Feedback fix review: an innerHTML rebuild detaches the pane and
        drops focus from a half-typed answer, whose later keystrokes then hit
        page accelerators. The Queue inline card's inlineBusy precedent:
        while focus is inside the pane the rebuild is skipped before the
        signature is committed, so a later tick still rebuilds."""
        render = self.fn("renderRuns")
        self.assertIn("paneBusy()", render)
        self.assertLess(render.index("paneBusy()"),
                        render.index("state.runs.sig = sig"))
        busy = self.fn("paneBusy")
        self.assertIn("document.activeElement", busy)
        self.assertIn('closest("#runs-pane")', busy)

    def test_started_renders_in_the_viewers_local_time(self):
        """Feedback fix 2: the Runs row's started stamp goes through
        localTime, not a raw UTC slice."""
        short = self.fn("startedShort")
        self.assertIn("localTime(iso)", short)
        rows = self.fn("renderRows")
        self.assertIn("startedShort(r.started)", rows)

    def test_the_live_entry_reconciles_only_when_identity_changes(self):
        update = self.fn("updateLiveEntry")
        self.assertIn("state.runs.liveIdentity[key] !== identity", update)
        self.assertIn("state.runs.liveIdentity[key] = identity", update)
        self.assertIn("liveControls(waiting, bid, entry.task_id)", update)
        self.assertIn("refs.controls.innerHTML", update)
        self.assertIn("refs.transcript.textContent", update)
        self.assertIn("(live.messages || []).map(liveLine)", update)
        self.assertIn("if (!live) return key", update)
        load = self.fn("loadLive")
        self.assertIn('"/entries/" + encodeURIComponent(e.task_id) + "/live"',
                      load)
        self.assertIn("updateLiveEntry(bid, e, live, finished)", load)
        self.assertIn("setTimeout(loadLive, 2000)", load)

    def test_a_proving_run_keeps_its_finished_transcript(self):
        """The session ends before the proof does: the pane keeps the final
        transcript read-only and points at Proof instead of claiming that no
        entry is running."""
        load = self.fn("loadLive")
        self.assertIn('const LIVE = ["running", "parked"]', load)
        self.assertIn('e.status === "proving"', load)
        self.assertIn("const finished = LIVE.indexOf(e.status) < 0", load)
        self.assertIn("No live session yet", load)
        self.assertIn("No live session for this run", load)
        update = self.fn("updateLiveEntry")
        self.assertIn("finished ? null : (live.waiting || null)", update)
        self.assertIn('<span class="chip dim">session finished</span>', update)
        self.assertIn("finishedHint(status)", update)
        hint = self.fn("finishedHint")
        self.assertIn("open Proof for the outcome", hint)
        self.assertIn('status === "proving"', hint)

    def test_an_answer_posts_the_identity_that_was_displayed(self):
        text = self.js()
        handler = self.fn("onPaneAction")
        for token in ("btn.dataset.form", "form_id:", "btn.dataset.request",
                      "request_id:", "btn.dataset.decision", "postAnswer("):
            self.assertIn(token, handler)
        answer = self.fn("postAnswer")
        self.assertIn('"/answer"', answer)
        self.assertIn("JSON.stringify(body)", answer)
        controls = self.fn("liveControls")
        self.assertIn("data-batch=", controls)
        self.assertIn("data-task=", controls)
        self.assertIn("data-form=", self.fn("waitingSubmit"))
        perm = self.fn("permissionBlock")
        for token in ("data-decision=", "data-request=", "Allow once",
                      "Always allow", "Deny"):
            self.assertIn(token, perm)

    def test_a_stale_answer_keeps_the_controls_and_the_refusal_survives(self):
        answer = self.fn("postAnswer")
        self.assertIn("resp.status === 409", answer)
        branch = answer[answer.index("if (!resp.ok)"):]
        branch = branch[:branch.index("return;")]
        self.assertNotIn("innerHTML", branch,
                         "a 409 must not wipe the typed values")
        update = self.fn("updateLiveEntry")
        self.assertIn('refs.status.dataset.kind !== "answer"', update)
        guarded = update[update.index("refs.status.dataset.kind"):]
        self.assertIn('setLiveStatus(refs.status, "", false)', guarded)

    def test_double_submit_is_blocked_and_the_buttons_disable(self):
        answer = self.fn("postAnswer")
        self.assertIn("if (state.runs.pendingReq[key]) return;", answer)
        self.assertIn("state.runs.pendingReq[key] = true", answer)
        self.assertIn("delete state.runs.pendingReq[key]", answer)
        self.assertIn("b.disabled = true", answer)
        self.assertIn("b.disabled = false", answer)

    def test_a_live_read_error_reports_and_clears_on_recovery(self):
        load = self.fn("loadLive")
        self.assertIn("live fetch failed:", load)
        self.assertIn("live unreachable:", load)
        # The clear lives in updateLiveEntry and is skipped for an
        # answer-stage refusal, so a read success cannot wipe the evidence.
        update = self.fn("updateLiveEntry")
        self.assertIn('if (refs.status.dataset.kind !== "answer")', update)

    def test_the_proof_pane_renders_the_recorded_proof_and_gate(self):
        proof = self.fn("proofLines")
        for token in ("red:", "green:", "mutation:", "gate:", "e.proof",
                      "exit_code", "test_count", "failures", "clean_tree"):
            self.assertIn(token, proof)
        load = self.fn("loadProof")
        self.assertIn('fetchJSON("/api/batches/" + encodeURIComponent(bid))',
                      load)
        self.assertIn("proofLines(d)", load)

    def test_the_diff_pane_uses_the_batch_route_and_classes_lines(self):
        diff = self.fn("loadDiff")
        self.assertIn("/diff?commits=", diff)
        self.assertIn("e.proof && e.proof.commit", diff)
        self.assertIn("appendDiffLines(box, text)", diff)
        lines = self.fn("appendDiffLines")
        self.assertIn('split("\\n")', lines)
        self.assertIn('charAt(0) === "+"', lines)
        self.assertIn('"add"', lines)
        self.assertIn('"del"', lines)
        self.assertIn('"ctx"', lines)
        self.assertIn('el("div", "l " + cls, line)', lines)
        self.assertNotIn("innerHTML", lines)

    def test_the_action_line_is_written_by_actions_only(self):
        for name in ("loadRuns", "renderRuns", "renderRows", "renderChips",
                     "loadProof", "loadDiff", "loadLive",
                     "updateLiveEntry", "selectApp", "moveRow", "openPane",
                     "closePane", "markRow"):
            self.assertNotIn("setStatus", self.fn(name),
                             "%s must not write the action line" % name)

    def test_every_row_action_has_a_label(self):
        rows = self.fn("renderRows")
        for label in (">Proof</button>", ">Diff</button>", ">Live</button>",
                      ">Abort</button>"):
            self.assertIn(label, rows)

    def test_abort_renders_only_for_active_entries(self):
        """The incident left no way to stop a run from the UI: every active
        entry gets an Abort button, and a terminal entry gets none."""
        rows = self.fn("renderRows")
        self.assertIn('data-action="abort"', rows)
        self.assertIn("isActive(e.status)", rows)
        self.assertIn('data-task="', rows)
        active = self.fn("isActive")
        for status in ('"queued"', '"starting"', '"running"', '"parked"',
                       '"proving"'):
            self.assertIn(status, active)
        # terminal() reads the same predicate, so the render gate and Live's
        # enablement cannot drift apart.
        self.assertIn("isActive(", self.fn("terminal"))

    def test_abort_is_two_step_and_posts_the_exact_route(self):
        abort = self.fn("abortEntry")
        self.assertIn('twoStep(btn, "Confirm abort"', abort)
        self.assertIn("busy(btn", abort)
        self.assertIn('"/entries/"', abort)
        self.assertIn('"/abort"', abort)
        self.assertIn('method: "POST"', abort)
        self.assertLess(abort.index('twoStep(btn, "Confirm abort"'),
                        abort.index('"/abort"'),
                        "the abort request must live in the confirm callback")
        action = self.fn("onRunAction")
        self.assertNotIn("fetch(", action)
        self.assertIn("abortEntry(btn)", action)

    def test_abort_results_and_refusals_land_on_the_runs_action_line(self):
        page = self.index()
        body = page[page.index('<section class="page" id="page-runs"'):
                    page.index("</section>",
                               page.index('id="page-runs"'))]
        self.assertIn('id="runs-status" class="status-line" role="status"',
                      body)
        abort = self.fn("abortEntry")
        self.assertIn('setStatus("runs-status"', abort)
        self.assertIn("abort refused:", abort)
        self.assertIn("loadRuns()", abort)

    def test_abort_is_button_only_and_the_keys_are_unchanged(self):
        """Keys stay as they are; Abort is button-only."""
        text = self.js()
        after = text[text.index("PAGES.runs = {"):]
        self.assertNotIn("abort", after.lower())

    def test_row_actions_disable_the_button_while_the_pane_fetches(self):
        """Bug fix 6: the Proof/Diff/Live row buttons use the busy() pattern
        while their pane fetch runs; the pane openers hand back the fetch,
        so busy can hold the button until it settles."""
        action = self.fn("onRunAction")
        for kind in ("proof", "diff", "live"):
            self.assertIn('busy(btn, () => openPane("%s"))' % kind, action)
        opened = self.fn("openPane")
        self.assertIn("return loadProof(row.id)", opened)
        self.assertIn("return loadDiff(row.id)", opened)
        self.assertIn("return loadLive();", self.fn("openLivePane"))

    def test_the_active_toggle_filters_to_the_live_work(self):
        page = self.index()
        self.assertIn('<button class="btn secondary" id="runs-active" '
                      'type="button" aria-pressed="false" '
                      'title="show all runs, including finished">Show all</button>',
                      page)
        # Next to the chips and the hint; the hint itself stays.
        start = page.index('<div class="ctx" id="runs-ctx">')
        ctx = page[start:page.index("</header>", start)]
        self.assertLess(ctx.index('id="runs-apps"'),
                        ctx.index('id="runs-active"'))
        self.assertLess(ctx.index('id="runs-active"'),
                        ctx.index('id="runs-keys"'))
        self.assertIn('id="runs-keys"', ctx)
        # State lives in state.runs and the button repaints from it; a click
        # flips the flag and re-renders the list.
        self.assertIn("activeOnly: true", self.core())
        paint = self.fn("renderActiveToggle")
        for token in ('$("runs-active")', "state.runs.activeOnly",
                      "aria-pressed", "setAttribute"):
            self.assertIn(token, paint)
        toggle = self.fn("toggleActive")
        self.assertIn("state.runs.activeOnly = !state.runs.activeOnly", toggle)
        self.assertIn("renderRuns()", toggle)
        self.assertIn('$("runs-active").addEventListener("click", toggleActive)',
                      self.js())

    def test_the_filter_predicate_is_every_non_terminal_state(self):
        pred = self.fn("activeOnlyRow")
        for token in ("batchState(r)", '"running"', '"needs you"', '"queued"'):
            self.assertIn(token, pred)
        # Failed/rejected/aborted/done are history, not live work.
        for token in ('"failed"', '"rejected"', '"aborted"', '"done'):
            self.assertNotIn(token, pred)
        render = self.fn("renderRuns")
        self.assertIn("state.runs.activeOnly", render)
        self.assertIn("filter(activeOnlyRow)", render)
        self.assertIn("state.runs.rows = shown", render)
        self.assertIn("clampRow(state.runs.pos, shown.length)", render)
        # The signature carries the view flag, so toggling between two empty
        # lists still repaints the empty copy.
        self.assertIn("state.runs.activeOnly", self.fn("runsSig"))

    def test_the_active_empty_state_names_the_way_back(self):
        rows = self.fn("renderRows")
        self.assertIn("No active runs — click 'Show all' to see history.",
                      rows)
        self.assertIn('el("div", "empty"', rows)
        self.assertIn("state.runs.activeOnly", rows)
        self.assertLess(rows.index("No active runs"), rows.index("No runs yet"))
        # The rest of the page is untouched: the hint and the pane stay.
        self.assertIn('id="runs-keys"', self.index())
        self.assertIn('<section class="pane" id="runs-pane" hidden>',
                      self.index())

    def test_the_active_filter_never_deletes_or_clears_history(self):
        text = self.js()
        # A view filter only: no delete route and no clear call; the full
        # list is only ever read -- proofs are the audit trail.
        for token in ('method: "DELETE"', "/delete", "deleteBatch",
                      "clearRuns", "state.runs.all.length = 0",
                      "state.runs.all.splice"):
            self.assertNotIn(token, text)
        # `state.runs.all = []` appears once, the module's own initialiser;
        # no view path ever clears the list.
        self.assertEqual(text.count("state.runs.all = []"), 1)
        for name in ("renderRuns", "toggleActive", "activeOnlyRow",
                     "renderRows"):
            self.assertNotIn("state.runs.all = []", self.fn(name))
        self.assertIn("state.runs.all.slice()", self.fn("renderRuns"))

    def test_the_active_toggle_on_state_is_token_styled(self):
        css = self.css()
        self.assertIn(".btn.on {", css)
        rule = css[css.index(".btn.on {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("var(--accent)", rule)
        self.assertIn("var(--accent-weak)", rule)


class NeedsStaticTest(LiveServerTestCase):
    """The global needs-you card.

    RAIL.refresh feeds every parked item from /api/overview; the card floats
    over every page and answers a batch entry, critique or probe in place.
    There is no JS harness on this machine, so the behaviour is pinned on the
    source: the element and wiring, the per-kind route table, the permission
    and question rendering, refusal survival, dismissal semantics and the
    no-navigation rule.
    """

    def get(self, path):
        s, _h, body = self.request("GET", path)
        self.assertEqual(s, 200, path)
        return body.decode()

    def js(self):
        return self.get("/static/js/needs.js")

    def core(self):
        return self.get("/static/js/core.js")

    def rail(self):
        return self.get("/static/js/rail.js")

    def index(self):
        return self.get("/")

    def css(self):
        return self.get("/static/style.css")

    def fn(self, name):
        """The source of one top-level function, up to the next one."""
        text = self.js()
        for chunk in re.split(r"\n(?=(?:async )?function )", text):
            if chunk.startswith("function %s(" % name) or \
                    chunk.startswith("async function %s(" % name):
                return chunk
        self.fail("needs.js has no function %s" % name)

    def test_the_shell_has_the_card_and_the_rail_feeds_it(self):
        page = self.index()
        self.assertIn('<section id="needs" class="snackbar" hidden '
                      'aria-live="polite">', page)
        for pid in ("needs-count", "needs-hide", "needs-list"):
            self.assertIn('id="%s"' % pid, page)
        order = [page.index('src="/static/js/%s.js"' % name)
                 for name in ("core", "rail", "needs", "review", "queue",
                              "runs", "landing", "proposals")]
        self.assertEqual(order, sorted(order))
        self.assertIn("NEEDS.update(d.needs_you", self.rail())
        text = self.js()
        self.assertTrue(text.startswith("(function () {"), "needs.js is an IIFE")
        self.assertTrue(text.rstrip("\n").endswith("})();"))
        self.assertIn("window.NEEDS = NEEDS", text)
        self.assertIn("NEEDS.update = updateNeeds", text)

    def test_the_header_count_and_hide_button(self):
        paint = self.fn("paintNeeds")
        self.assertIn('$("needs-count")', paint)
        self.assertIn('" waiting on you"', paint)
        self.assertIn("NEEDS.items.length", paint)
        self.assertIn("if (hide) hide.addEventListener", self.js())

    def test_one_route_table_maps_every_kind_to_live_and_answer(self):
        text = self.js()
        self.assertIn("const ROUTES = {", text)
        for token in ("batch:", "critique:", "probe:", "repair:",
                      '"/api/batches/"', '"/entries/"', '"/api/critiques/"',
                      '"/api/probes/"', '"/api/repairs/"',
                      "encodeURIComponent(it.id)",
                      "encodeURIComponent(it.task)"):
            self.assertIn(token, text)
        self.assertIn('routeFor(it) + "/live"', self.fn("liveURL"))
        self.assertIn('routeFor(it) + "/answer"', self.fn("answerURL"))

    def test_a_permission_renders_the_three_decisions(self):
        block = self.fn("permissionBlock")
        for token in ("Allow once", "Always allow", "Deny", "needs-perm",
                      "data-decision=", "data-request=", "data-needs=",
                      "esc(w.action)", "esc(w.request_id", "esc(r)", "<code>"):
            self.assertIn(token, block)

    def test_a_question_renders_selects_and_text_inputs(self):
        fields = self.fn("waitingFields")
        for token in ("f.options", "<select", 'type="text"', "data-key=",
                      'for="', 'id="', "esc(f.key)", "esc(f.title || f.key)",
                      "esc(o.value)", "esc(o.label || o.value)",
                      "needs-field-"):
            self.assertIn(token, fields)
        controls = self.fn("controlsFor")
        self.assertIn('w.kind === "question"', controls)
        self.assertIn("waitingFields(w)", controls)
        self.assertIn("permissionBlock(w, key)", controls)
        self.assertIn("esc(w.title", controls)

    def test_the_answer_body_names_the_displayed_identity(self):
        click = self.fn("onNeedsClick")
        for token in ("needs-perm", "needs-form", "snack-row",
                      "btn.dataset.decision", "request_id:",
                      "btn.dataset.request", 'closest("button")'):
            self.assertIn(token, click)
        form = self.fn("answerForm")
        for token in ("btn.dataset.form", "form_id:", "answer:",
                      "input[data-key], select[data-key]",
                      "answer every field before submitting"):
            self.assertIn(token, form)
        answer = self.fn("postAnswer")
        self.assertIn("JSON.stringify(body)", answer)
        self.assertIn('method: "POST"', answer)

    def test_a_refusal_keeps_the_typed_values_and_names_the_error(self):
        answer = self.fn("postAnswer")
        self.assertIn('"answer refused: " + text', answer)
        self.assertIn('"answer failed: " + err.message', answer)
        branch = answer[answer.index("if (!resp.ok)"):]
        branch = branch[:branch.index("return;")]
        self.assertNotIn("innerHTML", branch,
                         "a refusal must not wipe the rendered controls")
        # A successful live read must not clear an answer-stage refusal.
        update = self.fn("updateItem")
        self.assertIn('refs.status.dataset.kind !== "answer"', update)
        self.assertIn('setItemStatus(key, "", false)', update)

    def test_an_answer_is_not_a_navigation_and_refreshes_the_overview(self):
        answer = self.fn("postAnswer")
        self.assertIn('setItemStatus(key, "answered", false)', answer)
        self.assertIn("RAIL.refresh()", answer)
        self.assertNotIn("showPage", self.js())
        branch = answer[answer.index("if (!resp.ok)"):]
        self.assertNotIn(".remove()", branch,
                         "the item leaves only when the overview drops it")

    def test_a_second_answer_is_blocked_while_the_first_is_in_flight(self):
        answer = self.fn("postAnswer")
        for token in ("if (NEEDS.pending[key]) return;",
                      "NEEDS.pending[key] = true",
                      "delete NEEDS.pending[key]",
                      "b.disabled = true", "b.disabled = false"):
            self.assertIn(token, answer)

    def test_a_row_is_a_button_that_expands_the_item(self):
        node = self.fn("itemNode")
        self.assertIn('el("button", "snack-row")', node)
        self.assertIn("aria-expanded", node)
        self.assertIn("refs.label.textContent", node)
        self.assertIn("refs.title.textContent", node)
        toggle = self.fn("toggleItem")
        self.assertIn("NEEDS.open", toggle)
        self.assertIn("paintNeeds()", toggle)
        self.assertIn("loadOpen()", toggle)

    def test_a_failed_live_read_names_the_error_and_the_tick_retries(self):
        load = self.fn("loadLive")
        self.assertIn("live fetch failed:", load)
        self.assertIn("live unreachable:", load)
        update = self.fn("updateNeeds")
        self.assertIn("loadOpen()", update)
        opened = self.fn("loadOpen")
        self.assertIn("loadLive(key, it)", opened)
        self.assertIn("NEEDS.loading[key]", opened)

    def test_hide_dismisses_until_a_new_park_arrives(self):
        hide = self.fn("onHide")
        self.assertIn('NEEDS.dismissed[keyOf(it)] = { title: it.title || "" }',
                      hide)
        self.assertIn("NEEDS.hiddenByUser = true", hide)
        update = self.fn("updateNeeds")
        for token in ("NEEDS.dismissed", "NEEDS.hiddenByUser",
                      "delete NEEDS.dismissed[k]",
                      "NEEDS.items.some((it) => !NEEDS.dismissed[keyOf(it)])"):
            self.assertIn(token, update)
        # A park replaced under the same key (its question title changed) is
        # a new park: it stops counting as dismissed. The stored value is an
        # object, so an empty title still counts as dismissed.
        self.assertIn('NEEDS.dismissed[k].title !== (it.title || "")', update)
        paint = self.fn("paintNeeds")
        self.assertIn("NEEDS.hiddenByUser", paint)
        self.assertIn("card.hidden", paint)

    def test_a_re_park_on_the_same_key_clears_the_answered_state(self):
        """The server keeps a record parked while it replaces the question, so
        a same-key re-park must not stay suppressed behind `settled`."""
        update = self.fn("updateItem")
        self.assertIn("delete NEEDS.settled[key]", update)
        self.assertIn("if (!waiting || identity === refs.identity) return;",
                      update)
        # The settled item keeps being read, so the replacement is seen at
        # the next tick instead of never.
        self.assertNotIn("|| NEEDS.settled[key]", self.fn("loadOpen"))
        self.assertNotIn("|| NEEDS.settled[key]", self.fn("loadLive"))

    def test_a_stale_answer_re_reads_the_moved_on_park_at_once(self):
        answer = self.fn("postAnswer")
        self.assertIn("resp.status === 409", answer)
        self.assertIn("loadLive(key, it)", answer)

    def test_a_focused_card_button_cannot_fire_page_accelerators(self):
        core = self.core()
        start = core.index('document.addEventListener("keydown"')
        handler = core[start:core.index("});", start)]
        self.assertIn('t.closest("#needs")', handler)
        self.assertLess(handler.index('closest("#needs")'),
                        handler.index("PAGES[state.page]"))
        # Controls that vanish hand focus back to the item's row.
        self.assertIn("fresh.row.focus()", self.fn("postAnswer"))
        self.assertIn(".row.focus()", self.fn("onHide"))

    def test_the_live_region_is_written_only_when_the_text_changes(self):
        paint = self.fn("paintNeeds")
        self.assertIn("count.textContent !== text", paint)
        node = self.fn("itemNode")
        self.assertIn("refs.label.textContent !== it.app", node)
        self.assertIn("refs.title.textContent !== sub", node)

    def test_typing_in_the_card_never_reaches_a_page_accelerator(self):
        core = self.core()
        self.assertIn('t.tagName === "INPUT"', core)
        self.assertIn('t.tagName === "TEXTAREA"', core)
        self.assertIn('t.tagName === "SELECT"', core)
        fields = self.fn("waitingFields")
        self.assertIn("<select", fields)
        self.assertIn('type="text"', fields)

    def test_the_snackbar_floats_over_pages_with_tokens_and_scrolls(self):
        css = self.css()
        self.assertIn(".snackbar {", css)
        rule = css[css.index(".snackbar {"):]
        rule = rule[:rule.index("}")]
        for token in ("position: fixed", "right:", "bottom:", "z-index:",
                      "max-width:", "var(--card)", "var(--border)",
                      "var(--shadow)"):
            self.assertIn(token, rule)
        listing = css[css.index(".snack-list {"):]
        listing = listing[:listing.index("}")]
        self.assertIn("overflow: auto", listing)
        self.assertIn("max-height", listing)


class QueueStaticTest(LiveServerTestCase):
    """Task 6: the Queue page, its task table and dispatch controls.

    There is no JS harness on this machine, so the page's behaviour is pinned
    on its source the way the other static pins are: each function is sliced
    and its calls, URLs, call order and state transitions are checked. The
    probe controls and the inline parked-probe answer card moved to Review;
    those pins live in ReviewStaticTest.
    """

    def js(self):
        s, _h, body = self.request("GET", "/static/js/queue.js")
        self.assertEqual(s, 200)
        return body.decode()

    def core(self):
        s, _h, body = self.request("GET", "/static/js/core.js")
        self.assertEqual(s, 200)
        return body.decode()

    def index(self):
        s, _h, body = self.request("GET", "/")
        self.assertEqual(s, 200)
        return body.decode()

    def css(self):
        s, _h, body = self.request("GET", "/static/style.css")
        self.assertEqual(s, 200)
        return body.decode()

    def fn(self, name):
        """The source of one top-level function, up to the next one."""
        text = self.js()
        for chunk in re.split(r"\n(?=(?:async )?function )", text):
            if chunk.startswith("function %s(" % name) or \
                    chunk.startswith("async function %s(" % name):
                return chunk
        self.fail("queue.js has no function %s" % name)

    def test_the_page_registers_ticks_keys_and_binds_its_controls(self):
        text = self.js()
        self.assertIn(
            "PAGES.queue = { onShow: openQueue, onTick: loadQueue, keys: {",
            text)
        after = text[text.index("PAGES.queue = {"):]
        for key in ("j: () => movePos(1)", "k: () => movePos(-1)",
                    "Enter: runSelected", "s: syncFindings"):
            self.assertIn(key, after)
        self.assertNotIn("p: probeDevice", after)
        self.assertNotIn("function ", after,
                         "the page registration must be the last thing")
        for listener in ('$("queue-apps").addEventListener',
                         '$("queue-rows").addEventListener',
                         '$("queue-dispatch").addEventListener',
                         '$("queue-dispatch-all").addEventListener',
                         '$("queue-sync").addEventListener',
                         '$("queue-finished").addEventListener'):
            self.assertIn(listener, text)
        # The probe controls and the inline card left for Review.
        self.assertNotIn('$("queue-probe")', text)
        self.assertNotIn("onInlineAction", text)
        self.assertIn('app: "All",', self.core())
        self.assertNotIn("queue: { app", self.core())
        for pid in ("queue-apps", "queue-sync", "queue-status",
                    "queue-rows", "queue-finished", "queue-dispatch-all"):
            self.assertIn('id="%s"' % pid, self.index())
        self.assertNotIn('id="queue-probe"', self.index())

    def test_review_decisions_and_opening_the_page_sync_without_a_click(self):
        """A confirm made on Review becomes a Queue task without the manual
        Sync click: the decision schedules a quiet per-app sync, and entering
        the page syncs the selected app before it loads."""
        core = self.core()
        self.assertIn("function queueSyncSoon(repo)", core)
        self.assertIn('"/api/queue/sync"', core)
        self.assertIn("JSON.stringify({ repo: repo })", core)
        self.assertIn("_queueSyncTimers[repo]", core)
        self.assertIn("1200", core)
        self.assertIn(".catch(() => {})", core)
        openq = self.fn("openQueue")
        self.assertIn("selectedApp()", openq)
        self.assertIn('fetchJSON("/api/queue/sync"', openq)
        self.assertIn("JSON.stringify({ repo: app })", openq)
        self.assertIn("loadQueue()", openq)

    def test_the_app_chips_include_every_registered_repo(self):
        load = self.fn("loadQueue")
        self.assertIn('queueFetch("/api/queue")', load)
        self.assertIn('queueFetch("/api/probes")', load)
        self.assertNotIn("state.queue.probes", load)
        # The chips come from /api/probes' repos, so an app with no queue
        # rows still gets one. The probe records themselves belong to Review.
        self.assertIn("(probes && probes.repos) || state.queue.repos", load)
        render = self.fn("renderQueue")
        self.assertIn("renderChips()", render)
        self.assertNotIn("newestProbe", render)
        chips = self.fn("renderChips")
        for token in ('$("queue-apps")', '"All"', "data-app", "state.app",
                      "app on", "state.queue.repos", "state.queue.chipsSig"):
            self.assertIn(token, chips)
        select = self.fn("selectApp")
        self.assertIn("setApp(app)", select)
        self.assertNotIn("state.queue.app = app", select)
        self.assertIn("state.queue.pos = 0", select)
        click = self.fn("onAppClick")
        self.assertIn('closest("button[data-app]")', click)
        self.assertIn("selectApp(btn.dataset.app", click)
        # Sync takes one app; All reports as no selection so it stays
        # disabled with the reason.
        selected = self.fn("selectedApp")
        self.assertIn('state.app === "All"', selected)
        self.assertIn("selectedApp()", self.fn("renderSync"))
        self.assertIn("const app = selectedApp();", self.fn("syncFindings"))

    def test_dispatch_all_runs_every_pending_task_of_the_selected_app(self):
        """Dispatch-all is Queue's primary action now: it names the count,
        says why it cannot start, and posts the selected app."""
        render = self.fn("renderQueueDispatch")
        self.assertIn("selectedApp()", render)
        self.assertIn("queuePendingCount(app)", render)
        self.assertIn("queueAppBusy(app)", render)
        self.assertIn('"choose an app"', render)
        self.assertIn('"nothing pending"', render)
        self.assertIn(
            '"a batch is already active (running or waiting for a slot)"',
            render)
        self.assertIn('"Dispatch " + n + " pending task"', render)
        self.assertIn("btn.disabled = true", render)
        dispatch = self.fn("dispatchAll")
        self.assertIn('fetchJSON("/api/batches/dispatch"', dispatch)
        self.assertIn("JSON.stringify({ repo: app })", dispatch)
        self.assertIn("busy(", dispatch)
        self.assertIn("requestNotify()", dispatch)
        self.assertIn("dispatch refused:", dispatch)
        self.assertIn('"a batch is already active for " + app', dispatch)
        # A 202 whose batch has to wait for a slot says so.
        self.assertIn("d.waiting", dispatch)
        self.assertIn('" (waiting for a slot)"', dispatch)
        load = self.fn("loadQueue")
        self.assertIn('queueFetch("/api/batches")', load)
        # The Queue page's keys ride the table hint and the button title.
        render_sync = self.fn("renderSync")
        self.assertIn("Sync this app's findings (s)", render_sync)

    def test_a_waiting_batch_reads_as_busy_and_disables_the_rows(self):
        """A queued-only batch is busy for dispatch: the server refuses a
        second one, so the button and every row's Run/prove say so before the
        click instead of surfacing the raw 409."""
        busy = self.fn("queueAppBusy")
        for token in ("b.running", "b.parked", "b.needs_answer",
                      'e.status === "queued"'):
            self.assertIn(token, busy)
        rows = self.fn("renderRows")
        self.assertIn("queueAppBusy(r.repo)", rows)
        self.assertIn('"a batch is already active for this app"', rows)
        self.assertIn("disabled", rows)
        # Still labelled, never hidden.
        self.assertIn('"Run again"', rows)
        self.assertIn(">prove</button>", rows)
        # A busy change repaints even when the row data did not move.
        self.assertIn("queueAppBusy(r.repo)", self.fn("queueSig"))
        for name in ("runTask", "proveTask"):
            guard = self.fn(name)
            self.assertIn("queueAppBusy(repo)", guard)
            self.assertIn('"a batch is already active for " + repo', guard)

    def test_dispatch_all_apps_queues_every_app_in_one_post(self):
        """The secondary action next to the per-app dispatch queues every
        app's pending work; nothing starts here, and the line reports the
        created batches, the skipped apps and the shared dispatching guard."""
        self.assertIn('id="queue-dispatch-all"', self.index())
        self.assertIn(">Dispatch all apps</button>", self.index())
        text = self.js()
        self.assertIn(
            '$("queue-dispatch-all").addEventListener("click", dispatchAllApps)',
            text)
        render = self.fn("renderQueueDispatchAll")
        self.assertIn("queueAnyPending()", render)
        self.assertIn('"nothing pending"', render)
        self.assertIn("btn.disabled = !any", render)
        dispatch = self.fn("dispatchAllApps")
        self.assertIn('fetchJSON("/api/batches/dispatch"', dispatch)
        self.assertIn("JSON.stringify({ all: true })", dispatch)
        self.assertIn("state.queue.dispatching", dispatch)
        self.assertIn("busy(", dispatch)
        self.assertIn("requestNotify()", dispatch)
        self.assertIn('setStatus("queue-status"', dispatch)
        self.assertIn("dispatch all refused:", dispatch)
        self.assertIn("d.batches", dispatch)
        self.assertIn("d.skipped", dispatch)
        self.assertIn('"queued " + batches.length', dispatch)
        self.assertIn('" batch(es) across "', dispatch)
        self.assertIn('" app(s) — "', dispatch)
        self.assertIn("skipped.length", dispatch)
        # Zero created must not read as a happy "queued 0 batch(es)": name
        # the skips once each, as an error, and never inject markup.
        self.assertIn("!batches.length", dispatch)
        self.assertIn('"nothing queued — "', dispatch)
        self.assertIn("reasons", dispatch)
        self.assertIn("indexOf(s.why) < 0", dispatch)
        self.assertIn('reasons.join("; ")', dispatch)
        self.assertIn('"err"', dispatch)
        self.assertNotIn("innerHTML", dispatch)

    def test_sync_findings_posts_the_selected_app_and_disables_while_all(self):
        sync = self.fn("syncFindings")
        self.assertIn('fetchJSON("/api/queue/sync"', sync)
        self.assertIn("JSON.stringify({ repo: app })", sync)
        self.assertIn("busy(", sync)
        self.assertIn('setStatus("queue-status"', sync)
        self.assertIn("sync refused:", sync)
        self.assertIn("state.queue.syncing", sync)
        render = self.fn("renderSync")
        self.assertIn('$("queue-sync")', render)
        self.assertNotIn('$("queue-probe")', render)
        self.assertIn("!app", render)
        self.assertIn("choose an app", render)
        self.assertIn("disabled", render)

    def test_the_table_renders_task_severity_source_state_and_actions(self):
        rows = self.fn("renderRows")
        for token in ('querySelector("#queue-rows tbody")', "esc(r.summary)",
                      "esc(r.id)", "esc(r.severity)", "esc(r.source)",
                      '"chip dim"', "stateChipClass(", 'data-action="run"',
                      'data-action="prove"', ">prove</button>", "data-task=",
                      "data-repo=", "r.attempts", "TERMINAL", "QUEUE_VERDICT"):
            self.assertIn(token, rows)
        # A verdict task is not offered a run the server would refuse.
        self.assertIn("disabled", rows)

    def test_a_blocked_row_shows_its_reason_escaped(self):
        """The Queue used to show a bare `blocked` chip: the refusal lived
        only in the batch records. The row now carries the latest failure
        note, escaped, clamped to one line with the full text in its title
        (the .task-summary pattern), and the empty case renders nothing."""
        rows = self.fn("renderRows")
        self.assertIn("r.last_error", rows)
        self.assertIn("esc(r.last_error)", rows)
        self.assertIn('class="task-error"', rows)
        self.assertIn("r.last_error", self.fn("queueSig"))
        css = self.css()
        self.assertIn("td .task-error {", css)
        rule = css[css.index("td .task-error {"):]
        rule = rule[:rule.index("}")]
        for prop in ("overflow: hidden;", "text-overflow: ellipsis;",
                     "white-space: nowrap;"):
            self.assertIn(prop, rule)

    def test_the_summary_is_a_two_line_clamp_not_a_bold_wall(self):
        """Feedback fix 4: every task summary rendered <b>, so a full queue
        was a wall of bold. The summary is a normal-weight block clamped to
        two lines with the full text in its title; the id keeps the muted
        mono `.sub`."""
        rows = self.fn("renderRows")
        self.assertIn('class="task-summary"', rows)
        self.assertIn('title="\' + esc(r.summary)', rows)
        self.assertIn("esc(r.summary)", rows)
        self.assertNotIn('"<td><b>"', rows)
        self.assertIn('class="sub mono"', rows)
        css = self.css()
        self.assertIn(".task-summary {", css)
        rule = css[css.index(".task-summary {"):]
        rule = rule[:rule.index("}")]
        for prop in ("display: -webkit-box;", "-webkit-line-clamp: 2;",
                     "-webkit-box-orient: vertical;", "overflow: hidden;"):
            self.assertIn(prop, rule)

    def test_a_decision_task_shows_your_call_instead_of_its_state(self):
        text = self.js()
        self.assertIn('"your call"', text)
        self.assertIn("DECISION_RULES", text)
        self.assertIn('"s1-lists-wrap"', text)
        self.assertIn('"s9-backup-decided"', text)
        self.assertIn("isDecision(r)", self.fn("renderRows"))
        self.assertIn("chip warn", text)

    def test_show_finished_toggles_terminal_tasks_and_counts_them(self):
        visible = self.fn("visibleRows")
        self.assertIn("state.queue.showFinished", visible)
        self.assertIn('"pending"', visible)
        scope = self.fn("queueScope")
        self.assertIn("state.app", scope)
        self.assertIn('state.app === "All"', scope)
        self.assertIn("r.repo === state.app", scope)
        self.assertIn("state.queue.rows", scope)
        count = self.fn("finishedCount")
        self.assertIn("TERMINAL", count)
        finished = self.fn("renderFinished")
        self.assertIn('$("queue-finished")', finished)
        self.assertIn("show finished (", finished)
        self.assertIn("hide finished (", finished)
        self.assertIn("Showing pending", finished)
        self.assertIn("Showing all", finished)
        toggle = self.fn("toggleFinished")
        self.assertIn("state.queue.showFinished = !state.queue.showFinished",
                      toggle)
        self.assertIn("state.queue.showFinished", self.fn("queueSig"))

    def test_the_empty_state_names_the_next_step(self):
        rows = self.fn("renderRows")
        self.assertIn("No pending tasks", rows)
        self.assertIn("Sync findings", rows)
        self.assertIn("choose an app to Sync", rows)
        self.assertNotIn("Probe device", rows)
        self.assertIn("esc(", rows)

    def test_run_posts_a_dispatch_and_prove_posts_the_prove_route(self):
        run = self.fn("runTask")
        self.assertIn('fetchJSON("/api/batches/dispatch"', run)
        self.assertIn("tasks: [task]", run)
        self.assertIn("busy(", run)
        self.assertIn("state.queue.running[key]", run)
        self.assertIn("dispatch refused:", run)
        prove = self.fn("proveTask")
        self.assertIn('fetchJSON("/api/queue/prove"', prove)
        self.assertIn("JSON.stringify({ repo: repo, task: task })", prove)
        self.assertIn("busy(", prove)
        self.assertIn("prove refused:", prove)
        selected = self.fn("runSelected")
        self.assertIn("state.queue.visible", selected)
        self.assertIn("runTask(", selected)
        row = self.fn("onRowAction")
        self.assertIn('closest("button[data-action]")', row)
        self.assertIn('dataset.action === "run"', row)
        self.assertIn("proveTask(", row)

    def test_the_action_line_is_written_by_actions_only(self):
        for name in ("loadQueue", "renderQueue", "renderChips", "renderRows",
                     "renderFinished", "renderSync",
                     "renderQueueDispatch", "visibleRows", "finishedCount",
                     "markPos",
                     "selectApp", "movePos", "toggleFinished", "openQueue"):
            self.assertNotIn("setStatus", self.fn(name),
                             "%s must not write the action line" % name)
        for name in ("syncFindings", "runTask", "proveTask",
                     "dispatchAll"):
            self.assertIn('setStatus("queue-status"', self.fn(name))
        # The probe action line moved to Review.
        self.assertNotIn("probeDevice", self.js())

    def test_a_failed_tick_keeps_the_list_and_the_probe_repos(self):
        load = self.fn("loadQueue")
        self.assertIn("if (!Array.isArray(queue)) return;", load)
        self.assertIn('queueFetch("/api/probes")', load)

    def test_every_interpolated_value_is_escaped(self):
        rows = self.fn("renderRows")
        for token in ("esc(r.id)", "esc(r.repo)", "esc(r.summary)",
                      "esc(r.severity)", "esc(r.source)"):
            self.assertIn(token, rows)

    def test_enter_revives_a_blocked_row_but_not_a_verdict_row(self):
        """A blocked task is recoverable -- the server revives it and resets
        its counter -- so Enter may run it; done and rejected stay refused
        exactly as before."""
        selected = self.fn("runSelected")
        self.assertIn("QUEUE_VERDICT.indexOf(row.status) >= 0", selected)
        self.assertNotIn("QUEUE_TERMINAL.indexOf(row.status) >= 0", selected)
        self.assertLess(selected.index("QUEUE_VERDICT.indexOf"),
                        selected.index("runTask("))
        self.assertIn("return;", selected)

    def test_prove_names_the_proof_run_not_a_gate_run(self):
        """Task 9: the hand prove queues a red-green proof; the gate runs at
        land time, not on the next queue tick."""
        text = self.js()
        self.assertNotIn("gate run starts", text)
        self.assertIn("proof run starts on the next tick",
                      self.fn("proveTask"))

    def test_the_all_apps_empty_state_does_not_name_disabled_actions(self):
        """Task 9: with All selected, Sync is disabled, so the empty state
        asks for an app first; the probe control lives on Review now."""
        rows = self.fn("renderRows")
        self.assertIn("choose an app to Sync", rows)
        self.assertNotIn("Probe device", rows)
        self.assertNotIn('"No pending tasks — Sync findings,',
                         self.fn("renderRows"))

    def test_run_asks_for_notification_permission(self):
        """The rail's notification only fires when permission is granted; the
        first Queue Run asks for it (Prove does not start a session). Probe
        device asks on Review now."""
        self.assertIn("requestNotify()", self.fn("runTask"))
        self.assertNotIn("requestNotify()", self.fn("proveTask"))


class ProposalsStaticTest(LiveServerTestCase):
    """Task 7: the Proposals page, its card grid and the critique card.

    There is no JS harness on this machine, so the page's behaviour is pinned
    on its source the way the other static pins are: each function is sliced
    and its calls, URLs, call order and state transitions are checked. The
    measured behaviours ported from the old Proposals tab are pinned too:
    every registered repo gets a group (even with no cards, so a parked
    critique stays reachable), opening the page syncs the flags first,
    decided cards stay in the grid and fade with their kind and reason, and a
    parked critique keeps its identity-scoped inline answer card (refusal
    survival, 409 keeps typed values, double-submit guard).
    """

    def js(self):
        s, _h, body = self.request("GET", "/static/js/proposals.js")
        self.assertEqual(s, 200)
        return body.decode()

    def core(self):
        s, _h, body = self.request("GET", "/static/js/core.js")
        self.assertEqual(s, 200)
        return body.decode()

    def index(self):
        s, _h, body = self.request("GET", "/")
        self.assertEqual(s, 200)
        return body.decode()

    def fn(self, name):
        """The source of one top-level function, up to the next one."""
        text = self.js()
        for chunk in re.split(r"\n(?=(?:async )?function )", text):
            if chunk.startswith("function %s(" % name) or \
                    chunk.startswith("async function %s(" % name):
                return chunk
        self.fail("proposals.js has no function %s" % name)

    def test_start_critique_maps_a_missing_capture_to_a_next_step(self):
        """A server refusal with no bundle is named as a next step instead of
        raw error text; the capture gate itself lives server-side now."""
        start = self.fn("startCritique")
        self.assertIn('msg.indexOf("no run bundle") >= 0', start)
        self.assertIn('has no capture yet — run "', start)
        self.assertIn("Probe device from Review, then critique it.", start)

    def test_the_page_registers_ticks_keys_and_binds_its_controls(self):
        text = self.js()
        self.assertIn(
            "PAGES.proposals = { onShow: syncThenLoad, onTick: loadProposals, "
            "keys: {", text)
        after = text[text.index("PAGES.proposals = {"):]
        for key in ("j: () => proposalMovePos(1)",
                    "k: () => proposalMovePos(-1)",
                    "a: approveSelected", "d: denySelected",
                    "s: () => syncProposals(false)"):
            self.assertIn(key, after)
        self.assertNotIn("function ", after,
                         "the page registration must be the last thing")
        for listener in ('$("proposal-sync").addEventListener',
                         '$("critique-start").addEventListener',
                         '$("proposal-apps").addEventListener("click", onAppClick)',
                         '$("proposal-cards").addEventListener'):
            self.assertIn(listener, text)
        self.assertNotIn('$("critique-app")', text)
        # The proposals page state moved on with the value fields (openOnly,
        # activeOnly, the three visibility toggles); the pin follows the
        # state that exists, not the one it was born with.
        self.assertIn("proposals: { pos: 0, openOnly: true, activeOnly: true,",
                      " ".join(self.core().split()))
        page = self.index()
        for pid in ("proposal-apps", "proposal-sync", "critique-status",
                    "critique-start", "proposal-status", "proposal-cards"):
            self.assertIn('id="%s"' % pid, page)
        self.assertNotIn('id="critique-app"', page)
        # The header actions are labelled controls, not keyboard-only.
        self.assertIn(">Sync flags</button>", page)
        self.assertIn(">Start critique…</button>", page)
        self.assertIn('<button class="btn primary" id="critique-start" '
                      'type="button" disabled>Start critique…</button>', page)
        self.assertIn('<span class="chip dim" id="critique-status" hidden>',
                      page)
        self.assertNotIn('<label class="field-inline"', page)
        # The chips lead the ctx, then the spacer, then the critique controls
        # and the sync button -- the Queue/Runs header layout.
        start = page.index('<div class="ctx" id="proposals-ctx">')
        ctx = page[start:page.index("</header>", start)]
        order = [ctx.index('id="proposal-apps"'),
                 ctx.index('class="spacer"'),
                 ctx.index('id="critique-status"'),
                 ctx.index('id="critique-start"'),
                 ctx.index('id="proposal-sync"')]
        self.assertEqual(order, sorted(order))

    def test_opening_the_page_syncs_the_flags_then_loads(self):
        show = self.fn("syncThenLoad")
        self.assertIn("clearCritiqueEntries()", show)
        self.assertIn("syncProposals(true)", show)
        self.assertIn("loadProposals()", show)
        sync = self.fn("syncProposals")
        self.assertIn('fetchJSON("/api/proposals/sync"', sync)
        self.assertIn("JSON.stringify({})", sync)
        self.assertIn("busy(", sync)
        self.assertIn("state.proposals.syncing", sync)
        self.assertIn("sync refused:", sync)
        self.assertIn("d.new", sync)
        # A show is quiet: only the explicit button writes the confirmation;
        # the next load paints the cards the sync just merged.
        self.assertIn("if (!quiet)", sync)

    def test_the_app_chips_share_the_selection_and_gate_start_critique(self):
        load = self.fn("loadProposals")
        self.assertIn('proposalsFetch("/api/proposals")', load)
        self.assertIn('proposalsFetch("/api/probes")', load)
        self.assertIn("proposalApply(data, probes)", load)
        apply_fn = self.fn("proposalApply")
        self.assertIn("data.repos && data.repos.length", apply_fn)
        self.assertIn("(probes && probes.repos)", apply_fn)
        self.assertIn("state.proposals.repos = repos", apply_fn)
        self.assertIn("state.proposals.critiques = data.critiques", apply_fn)
        chips = self.fn("renderChips")
        for token in ('$("proposal-apps")', '"All"', "data-app", "state.app",
                      "app on", "state.proposals.chipsSig"):
            self.assertIn(token, chips)
        for token in ("state.proposals.captureRepos",
                      "proposalHasCapture(repo)"):
            self.assertIn(token, chips)
        select = self.fn("selectApp")
        self.assertIn("setApp(app)", select)
        self.assertNotIn("state.proposals.app = app", select)
        self.assertIn("state.proposals.pos = 0", select)
        self.assertIn("proposalRender()", select)
        click = self.fn("onAppClick")
        self.assertIn('closest("button[data-app]")', click)
        self.assertIn("selectApp(btn.dataset.app", click)
        start = self.fn("startCritique")
        self.assertIn('const app = state.app === "All" ? "" : state.app;', start)
        self.assertIn('fetchJSON("/api/critiques/start"', start)
        self.assertIn("JSON.stringify({ repo: app })", start)
        self.assertIn("busy(", start)
        self.assertIn("started a critique", start)
        self.assertIn("critique refused:", start)
        self.assertIn("d.critique", start)
        render = self.fn("proposalRenderStart")
        self.assertIn('const app = state.app === "All" ? "" : state.app;',
                      render)
        self.assertIn('crit.status === "running"', render)
        self.assertIn('crit.status === "parked"', render)
        self.assertIn("const missing = !!app && !proposalHasCapture(app);",
                      render)
        self.assertIn("btn.disabled = !app || live || missing", render)
        self.assertIn("choose an app", render)
        self.assertIn("a critique is already running for this app", render)

    def test_a_missing_capture_flags_the_chip_and_gates_start(self):
        """The pre-click signal the old select carried is back, fed by the
        payload's capture_repos instead of a per-tick /api/runs fan-out: an
        app with no bundle titles its chip and Start with the Review next
        step; a payload that omits the list keeps the last known state
        instead of disabling every critique control."""
        text = self.js()
        load = self.fn("loadProposals")
        self.assertNotIn('proposalsFetch("/api/runs")', load)
        apply_fn = self.fn("proposalApply")
        self.assertIn("Array.isArray(data.capture_repos)", apply_fn)
        self.assertIn("new Set(data.capture_repos)", apply_fn)
        has = self.fn("proposalHasCapture")
        self.assertIn("state.proposals.captureRepos instanceof Set", has)
        self.assertIn("return true", has,
                      "an unknown state must not grey out the header")
        chips = self.fn("renderChips")
        self.assertIn("no capture yet — probe it on Review", chips)
        self.assertIn("proposalHasCapture(repo)", chips)
        start = self.fn("proposalRenderStart")
        self.assertIn("proposalHasCapture(app)", start)
        self.assertIn(
            "no capture to critique yet — run Probe device on Review first",
            start)

    def test_the_selection_filters_the_grid_and_the_status_chip(self):
        """All keeps every group and card exactly as before; a specific app
        shows only its own group. The header chip names that app's newest
        critique state, token-styled, and hides for All or none."""
        render = self.fn("proposalRenderGroups")
        self.assertIn('state.app !== "All"', render)
        self.assertIn("cards.filter((p) => p.repo === state.app)", render)
        self.assertIn("order.filter((repo) => repo === state.app)", render)
        self.assertIn("cards.filter((p) => p.status === \"open\")", render)
        self.assertIn('"No proposals for " + state.app', render)
        self.assertIn("state.app", self.fn("proposalSig"))
        selected = self.fn("proposalSelectedCritique")
        self.assertIn('state.app === "All"', selected)
        self.assertIn("state.proposals.critiques", selected)
        self.assertIn("[state.app]", selected)
        status = self.fn("proposalRenderCritiqueStatus")
        self.assertIn('$("critique-status")', status)
        self.assertIn("proposalSelectedCritique()", status)
        self.assertIn("critiqueChipClass(crit.status)", status)
        self.assertIn('"critique: " + crit.status', status)
        self.assertIn("chip.hidden = true", status)
        self.assertIn("chip.hidden = false", status)
        paint = self.fn("proposalRender")
        self.assertIn("renderChips()", paint)
        self.assertIn("proposalRenderStart()", paint)
        self.assertIn("proposalRenderCritiqueStatus()", paint)

    def test_cards_are_grouped_by_repo_with_chips_title_argument_refs(self):
        groups = self.fn("proposalGroupOrder")
        self.assertIn("state.proposals.repos", groups)
        self.assertIn("cards.forEach", groups)
        # A proposal for a repo the registry no longer names still gets a
        # group, and so does a critique repo.
        self.assertIn("repos.push(p.repo)", groups)
        self.assertIn("state.proposals.critiques", groups)
        render = self.fn("proposalRenderGroups")
        for token in ('$("proposal-cards")', "proposalGroupHtml(",
                      "state.proposals.visible"):
            self.assertIn(token, render)
        group = self.fn("proposalGroupHtml")
        for token in ('"proposal-group"', '"group-head"', '" open</span>"',
                      '"cards"', "inline-host", "proposalOpenCard(p)",
                      "proposalDecidedCard(p)"):
            self.assertIn(token, group)
        card = self.fn("proposalOpenCard")
        for token in ("esc(p.id)", "esc(p.title)", "esc(p.argument)",
                      "proposalRefThumbs(p)"):
            self.assertIn(token, card)
        badges = self.fn("proposalBadges")
        for token in ("priorityChipClass(p.priority)", "esc(p.source)",
                      "esc(p.repo)", '"chip run"', '"chip dim"'):
            self.assertIn(token, badges)
        thumbs = self.fn("proposalRefThumbs")
        self.assertIn("encodeURIComponent(r.run_id)", thumbs)
        self.assertIn("encodeURIComponent(r.shot)", thumbs)
        self.assertIn('class="thumb"', thumbs)

    def test_the_open_card_leads_with_one_line_and_folds_the_argument(self):
        """The card is a decision, not an essay. The badge row and a single
        sentence come first; the full argument sits behind a Why disclosure
        so the reader who works from the badges is not made to scroll past
        it. With no stored benefit line the one line is the argument's first
        sentence, cut to a readable length."""
        summary = self.fn("proposalSummary")
        self.assertIn("p.benefit", summary)
        self.assertIn("p.argument", summary)
        self.assertIn("140", summary)
        card = self.fn("proposalOpenCard")
        self.assertIn("proposalSummary(p)", card)
        self.assertIn('<details class="why">', card)
        self.assertIn("<summary>Why</summary>", card)
        self.assertIn("esc(p.argument)", card)
        self.assertLess(card.index("proposalSummary(p)"),
                        card.index("<details"))
        self.assertLess(card.index("<details"), card.index("esc(p.argument)"))
        parked = self.fn("proposalParkedCard")
        self.assertIn("proposalSummary(p)", parked)
        self.assertIn('<details class="why">', parked)
        css = self.request("GET", "/static/style.css")[2].decode()
        self.assertIn(".pcard details.why", css)

    def test_low_confidence_cards_wear_the_vague_flag(self):
        """Confidence shows on every card; a low one wears the warn-styled
        vague flag instead of the plain chip."""
        badges = self.fn("proposalBadges")
        self.assertIn('p.confidence === "low"', badges)
        self.assertIn("vague — needs detail", badges)
        self.assertIn("confidence:", badges)
        self.assertIn('"chip warn"', badges)

    def test_decided_cards_fade_in_place_with_kind_and_reason(self):
        card = self.fn("proposalDecidedCard")
        self.assertIn('"pcard decided"', card)
        self.assertIn(">approved</span>", card)
        self.assertIn(">denied</span>", card)
        self.assertIn("p.task_status", card)
        self.assertIn("esc(p.deny_reason)", card)
        # The decided cards stay in their app's grid; no separate section.
        groups = self.fn("proposalRenderGroups")
        self.assertNotIn('"Decided"', groups)
        self.assertIn("proposalDecidedCard(p)", self.fn("proposalGroupHtml"))
        css = self.request("GET", "/static/style.css")[2].decode()
        self.assertIn(".pcard.decided", css)

    def test_approve_posts_the_action_and_names_the_queued_task(self):
        approve = self.fn("approveProposal")
        self.assertIn('"/approve"', approve)
        self.assertIn("encodeURIComponent(id)", approve)
        self.assertIn("busy(", approve)
        self.assertIn("state.proposals.pending[key]", approve)
        self.assertIn("delete state.proposals.pending[key]", approve)
        self.assertIn("approve refused:", approve)
        self.assertIn('setStatus("proposal-status"', approve)
        self.assertIn("d.task", approve)
        self.assertIn("loadProposals()", approve)

    def test_deny_reveals_a_labelled_reason_field_and_sends_it(self):
        reveal = self.fn("revealDeny")
        self.assertIn(".deny-row", reveal)
        self.assertIn("row.hidden = false", reveal)
        self.assertIn("input.focus()", reveal)
        deny = self.fn("denyProposal")
        self.assertIn('"/deny"', deny)
        self.assertIn("JSON.stringify({ reason: reason })", deny)
        self.assertIn("busy(", deny)
        self.assertIn("state.proposals.pending[key]", deny)
        self.assertIn("deny refused:", deny)
        self.assertIn("deny requires a reason", deny)
        self.assertIn('setStatus("proposal-status"', deny)
        card = self.fn("proposalOpenCard")
        self.assertIn(">Approve</button>", card)
        self.assertIn(">Deny…</button>", card)
        self.assertIn(">Send denial</button>", card)
        self.assertIn('class="field" for="deny-', card)

    def test_the_empty_state_names_the_next_step(self):
        render = self.fn("proposalRenderGroups")
        self.assertIn("No proposals yet", render)
        self.assertIn("Start critique…", render)
        self.assertIn('el("div", "empty"', render)

    def test_the_selected_card_is_clamped_and_jk_moves_it(self):
        clamp = self.fn("clampProposalPos")
        self.assertIn("Number(n) || 0", clamp)
        self.assertIn("Math.max(0, len - 1)", clamp)
        move = self.fn("proposalMovePos")
        self.assertIn("state.proposals.visible", move)
        self.assertIn("clampProposalPos(", move)
        self.assertIn("proposalMarkSelected()", move)
        mark = self.fn("proposalMarkSelected")
        self.assertIn(":not(.decided)", mark)
        self.assertIn("state.proposals.pos", mark)

    def test_the_render_path_clamps_before_marking_the_selection(self):
        """An approve/deny reload can shrink the open cards: the render path
        must clamp pos before painting the highlight, or the served bug is
        back -- nothing looks selected while a/d still consume the clamped
        position and act on an un-highlighted card. The references clamp in
        their render paths (queue.js, landing.js)."""
        render = self.fn("proposalRender")
        self.assertIn("state.proposals.pos = clampProposalPos(", render)
        self.assertLess(
            render.index("state.proposals.pos = clampProposalPos("),
            render.index("proposalMarkSelected()"),
            "the clamp must come before the highlight")

    def test_a_and_d_mirror_the_card_buttons(self):
        approve = self.fn("approveSelected")
        self.assertIn('proposalClickCard(p.id, "approve")', approve)
        deny = self.fn("denySelected")
        self.assertIn('proposalClickCard(p.id, "deny")', deny)
        click = self.fn("proposalClickCard")
        self.assertIn("button[data-action=", click)
        self.assertIn("btn.click()", click)
        selected = self.fn("proposalSelectedCard")
        self.assertIn("state.proposals.visible", selected)
        self.assertIn("clampProposalPos(state.proposals.pos", selected)

    def test_the_card_click_routes_approve_deny_and_send(self):
        handler = self.fn("onProposalAction")
        self.assertIn('closest("button[data-action]")', handler)
        self.assertIn('btn.dataset.action === "approve"', handler)
        self.assertIn('"deny-send"', handler)
        self.assertIn("approveProposal(", handler)
        self.assertIn("revealDeny(", handler)
        self.assertIn("denyProposal(", handler)
        self.assertIn('closest("button[data-critique]")', handler)
        self.assertIn("onCritiqueAnswer(", handler)
        self.assertIn(
            '$("proposal-cards").addEventListener("click", onProposalAction)',
            self.js())

    def test_the_open_count_is_a_live_chip_and_not_the_action_line(self):
        count = self.fn("proposalRenderCount")
        self.assertIn('$("proposal-count")', count)
        self.assertIn('" open"', count)
        self.assertIn('$("proposals-ctx")', count)
        render = self.fn("proposalRender")
        self.assertIn("proposalRenderCount(", render)
        # The group head carries the per-app count.
        self.assertIn('" open</span>"', self.fn("proposalGroupHtml"))

    def test_a_failed_tick_keeps_the_grid_and_skips_an_unchanged_paint(self):
        load = self.fn("loadProposals")
        self.assertIn("if (!data || !Array.isArray(data.proposals)) return;",
                      load)
        render = self.fn("proposalRender")
        self.assertIn("proposalSig(cards", render)
        self.assertIn("state.proposals.sig = sig", render)
        sig = self.fn("proposalSig")
        for token in ("p.id", "p.status", "p.task_status", "p.deny_reason",
                      "p.benefit", "r.run_id", "r.shot", "c.note"):
            self.assertIn(token, sig)

    def test_a_typed_denial_survives_a_poll(self):
        busy = self.fn("proposalCardsBusy")
        self.assertIn("activeElement", busy)
        self.assertIn("#proposal-cards .deny-row", busy)
        self.assertIn("#proposal-cards .inline-entry", busy)
        render = self.fn("proposalRender")
        self.assertLess(render.index("proposalSig("),
                        render.index("proposalCardsBusy()"),
                        "an unchanged tick short-circuits before the busy check")
        self.assertIn("sig !== state.proposals.sig && !proposalCardsBusy()",
                      render)
        self.assertIn("if (proposalCardsBusy()) return;", render)

    def test_a_parked_critique_mounts_the_inline_answer_card(self):
        mount = self.fn("mountParkedCritiques")
        self.assertIn('c.status !== "parked"', mount)
        self.assertIn("!state.proposals.inline[key]", mount)
        self.assertIn("mountCritiqueEntry(", mount)
        self.assertIn(".inline-host", mount)
        self.assertIn("removeCritiqueEntry(", mount)
        entry = self.fn("mountCritiqueEntry")
        self.assertIn("state.proposals.inline[key]", entry)
        self.assertIn('el("section", "card inline-entry")', entry)
        controls = self.fn("critiqueInlineControls")
        for token in ("answer-critique-form", "data-critique=",
                      "needs an answer"):
            self.assertIn(token, controls)
        perm = self.fn("critiqueInlinePermission")
        self.assertIn("answer-critique-perm", perm)
        text = self.js()
        for token in ("/api/critiques/", "/live", "/answer",
                      "function postCritiqueAnswer(",
                      "function updateCritiqueInline(",
                      "function loadCritiqueLive("):
            self.assertIn(token, text)

    def test_the_inline_block_reconciles_like_the_live_pane(self):
        update = self.fn("updateCritiqueInline")
        self.assertIn("state.proposals.inlineId[key] !== identity", update)
        self.assertIn("state.proposals.inlineId[key] = identity", update)
        self.assertIn("critiqueInlineControls(waiting, cid)", update)
        self.assertIn("refs.controls.innerHTML", update)
        self.assertIn("refs.transcript.textContent", update)
        self.assertIn("(live.messages || []).map(critiqueInlineLine)", update)
        self.assertIn("if (!live) return key", update)
        self.assertIn("waiting.kind", update)
        load = self.fn("loadCritiqueLive")
        self.assertIn('"/live"', load)
        self.assertIn("updateCritiqueInline(cid, live)", load)
        self.assertIn("setTimeout(loadCritiqueLive, 2000)", load)

    def test_a_submit_refusal_survives_a_successful_live_read(self):
        update = self.fn("updateCritiqueInline")
        self.assertIn('refs.status.dataset.kind !== "answer"', update)
        answer = self.fn("postCritiqueAnswer")
        self.assertIn('"answer refused: " + text, true, "answer"', answer)
        self.assertIn('"answer failed: " + err.message, true, "answer"', answer)
        self.assertIn('critiqueInlineStatus(key, "", false)', answer)

    def test_a_second_submit_is_blocked_and_a_409_keeps_typed_values(self):
        answer = self.fn("postCritiqueAnswer")
        self.assertIn("if (state.proposals.inlinePending[key]) return;", answer)
        self.assertIn("state.proposals.inlinePending[key] = true", answer)
        self.assertIn("delete state.proposals.inlinePending[key]", answer)
        self.assertIn("b.disabled = true", answer)
        self.assertIn("b.disabled = false", answer)
        self.assertIn("resp.status === 409", answer)
        branch = answer[answer.index("if (!resp.ok)"):]
        branch = branch[:branch.index("return;")]
        self.assertNotIn("innerHTML", branch,
                         "a 409 must not wipe the typed values")
        self.assertIn('fresh.controls.innerHTML = ""', answer)
        self.assertIn("loadCritiqueLive()", answer)
        self.assertIn("loadProposals()", answer)
        click = self.fn("onCritiqueAnswer")
        self.assertIn("btn.dataset.form", click)
        self.assertIn("btn.dataset.request", click)
        self.assertIn("btn.dataset.decision", click)
        self.assertIn("answer every field before submitting", click)

    def test_the_watch_toggle_is_keyed_on_the_critique_status(self):
        """A running critique offers Watch live and a finished one View
        output; either reads Hide while its block is mounted. A parked
        critique already has its answer card and gets no toggle."""
        label = self.fn("critiqueWatchLabel")
        self.assertIn('crit.status === "running"', label)
        self.assertIn('crit.status === "done"', label)
        self.assertIn('crit.status === "failed"', label)
        self.assertIn('"Watch live"', label)
        self.assertIn('"View output"', label)
        self.assertIn('"Hide"', label)
        self.assertIn("mounted", label)
        self.assertNotIn('"parked"', label)
        group = self.fn("proposalGroupHtml")
        self.assertIn("critiqueWatchLabel(", group)
        self.assertIn('data-watch="', group)
        self.assertIn("esc(crit.id)", group)
        # The toggle sits next to the status chip, keeping the chip's text.
        self.assertLess(group.index("critique: "), group.index('data-watch="'))

    def test_watch_live_mounts_a_read_only_block_and_hide_unmounts_it(self):
        toggle = self.fn("toggleCritiqueWatch")
        self.assertIn("btn.dataset.watch", toggle)
        self.assertIn("mountCritiqueEntry(", toggle)
        self.assertIn(".inline-host", toggle)
        self.assertIn("removeCritiqueEntry(", toggle)
        self.assertIn("paintCritiqueMeta(", toggle)
        self.assertIn("loadCritiqueLive()", toggle)
        self.assertIn("busy(btn,", toggle)
        handler = self.fn("onProposalAction")
        self.assertIn('closest("button[data-watch]")', handler)
        self.assertIn("toggleCritiqueWatch(", handler)

    def test_an_answered_park_keeps_its_block_mounted(self):
        """An answer must not drop the block: the mount path holds any
        critique whose block already exists, so the transcript keeps
        polling. Only Hide or a page change drops it; a critique that left
        the payload entirely still drops its block via the seen sweep."""
        mount = self.fn("mountParkedCritiques")
        self.assertIn(
            'if (c.status !== "parked" && !state.proposals.inline[key])',
            mount)
        self.assertIn("mountCritiqueEntry(", mount)
        self.assertIn("seen[key] = true", mount)
        self.assertIn("if (!seen[key]) removeCritiqueEntry(key)", mount)
        update = self.fn("updateCritiqueInline")
        self.assertIn("state.proposals.inlineId[key] !== identity", update)
        self.assertIn("refs.controls.innerHTML", update)
        answer = self.fn("postCritiqueAnswer")
        self.assertIn('fresh.controls.innerHTML = ""', answer)
        self.assertIn("loadProposals()", answer)

    def test_a_pre_answer_poll_cannot_resurrect_the_controls(self):
        """The answer clears the controls but keeps the recorded identity,
        so a read issued before the answer that lands after it sees the
        same waiting identity and does not rebuild; a genuinely new
        question carries a new form_id and rebuilds via the normal path."""
        answer = self.fn("postCritiqueAnswer")
        self.assertIn('fresh.controls.innerHTML = ""', answer)
        self.assertNotIn('state.proposals.inlineId[key] = ""', answer)
        update = self.fn("updateCritiqueInline")
        self.assertIn("if (state.proposals.inlineId[key] !== identity)",
                      update)
        self.assertIn("refs.controls.innerHTML = critiqueInlineControls(",
                      update)

    def test_the_poll_lasts_only_while_a_block_is_live_or_parked(self):
        load = self.fn("loadCritiqueLive")
        flat = " ".join(load.split())
        self.assertIn("clearTimeout(state.proposals.inlineTimer)", load)
        self.assertIn("setTimeout(loadCritiqueLive, 2000)", load)
        # The predicate is pinned structurally: an inverted or widened
        # return cannot satisfy this exact term, and a terminal status
        # never reaches it.
        self.assertIn("const polling = keys.some((key) => {", flat)
        self.assertIn(
            'const status = state.proposals.inlineStatus[key];', flat)
        self.assertIn(
            'return status === "running" || status === "parked";', flat)
        self.assertIn('if (state.page !== "proposals") return;', flat)

    def test_a_terminal_block_is_settled_after_one_read(self):
        """One attempt policy for done/failed: the attempt is recorded
        whether the read landed or failed, so the loop skips the block
        afterwards and the predicate (running/parked only) stops re-arming
        -- the failed read's error stays on the block's status line."""
        load = self.fn("loadCritiqueLive")
        flat = " ".join(load.split())
        self.assertIn(
            "if (refs && refs.tried "
            '&& (state.proposals.inlineStatus[key] === "done" '
            '|| state.proposals.inlineStatus[key] === "failed")) continue;',
            flat)
        self.assertIn("refs.tried = true;", flat)
        self.assertIn("live fetch failed:", load)
        self.assertIn("live unreachable:", load)

    def test_a_concurrent_pass_cannot_orphan_the_timer(self):
        """loadCritiqueLive is entered from the timer, the tick, the toggle
        and the post-answer refresh: one pass at a time, and a call arriving
        mid-pass leaves a note so the single owner re-runs and arms the one
        timer instead of starting a second chain."""
        load = self.fn("loadCritiqueLive")
        flat = " ".join(load.split())
        self.assertIn("if (state.proposals.liveBusy) {", flat)
        self.assertIn("state.proposals.liveAgain = true;", flat)
        self.assertIn("state.proposals.liveBusy = true;", flat)
        self.assertIn("state.proposals.liveAgain = false;", flat)
        self.assertIn("const again = state.proposals.liveAgain;", flat)
        self.assertIn("if (again) state.proposals.inlineTimer = "
                      "setTimeout(loadCritiqueLive, 0);", flat)
        self.assertIn("state.proposals.liveBusy = false;", flat)
        text = self.js()
        self.assertIn("state.proposals.liveBusy = false;", text)
        self.assertIn("state.proposals.liveAgain = false;", text)

    def test_a_key_removed_mid_pass_is_skipped_not_crashed(self):
        """A Hide, the seen sweep or a page change can delete a key while an
        earlier key's fetch is outstanding: the loop re-reads the entry and
        must skip the missing one before its skip check and its fetch -- an
        unguarded refs.tried would throw and abort the pass (no timer armed,
        the async call rejected). The guard sits between the read and the
        fetch."""
        load = self.fn("loadCritiqueLive")
        flat = " ".join(load.split())
        read = flat.index("const refs = state.proposals.inline[key];")
        guard = flat.index("if (!refs) continue;")
        fetch = flat.index('+ "/live");')
        self.assertLess(read, guard, "the guard follows the read")
        self.assertLess(guard, fetch, "the guard precedes the fetch")
        # The fetch never runs for the missing entry.
        for dropped in (
                "const cid = key.slice",
                "let live = null;",
                "refs.tried = true;"):
            self.assertLess(guard, flat.index(dropped),
                            "%s must follow the guard" % dropped)

    def test_a_finished_block_is_read_only_and_fetched_once(self):
        update = self.fn("updateCritiqueInline")
        self.assertIn('const waiting = status === "parked"', update)
        self.assertIn("critiqueInlineControls(waiting, cid)", update)
        self.assertIn("paintCritiqueMeta(", update)
        # A terminal block has no poll chain of its own: the toggle's first
        # read settles it (see test_a_terminal_block_is_settled_after_one_read).
        load = self.fn("loadCritiqueLive")
        self.assertIn('"done"', load)
        self.assertIn('"failed"', load)

    def test_a_page_change_drops_watched_blocks(self):
        show = self.fn("syncThenLoad")
        self.assertIn("clearCritiqueEntries()", show)
        clear = self.fn("clearCritiqueEntries")
        self.assertIn("forEach(removeCritiqueEntry)", clear)
        # The dropped blocks flip the chip labels; without the reset the
        # stale signature keeps the old DOM -- and a stale Hide text -- on
        # re-entry with unchanged data.
        self.assertIn('state.proposals.sig = ""', clear)

    def test_a_critique_with_no_cards_still_gets_a_group(self):
        """Watch live and View output must stay reachable when the app has
        no cards at all: a critique alone keeps its group rendered."""
        render = self.fn("proposalRenderGroups")
        self.assertIn("anyCritique", render)
        self.assertIn("if (!cards.length && !anyCritique)", render)
        self.assertIn("state.proposals.critiques", render)

    def test_the_action_line_is_written_by_actions_only(self):
        for name in ("loadProposals", "proposalApply", "proposalRender",
                     "proposalRenderGroups", "proposalGroupHtml",
                     "proposalGroupOrder", "renderChips", "selectApp",
                     "onAppClick", "proposalRenderStart",
                     "proposalSelectedCritique", "proposalRenderCritiqueStatus",
                     "proposalHasCapture", "proposalRenderCount",
                     "proposalOpenCard", "proposalDecidedCard",
                     "proposalRefThumbs", "proposalBadges",
                     "priorityChipClass", "critiqueChipClass", "proposalSig",
                     "proposalMarkSelected", "proposalMovePos",
                     "proposalSelectedCard", "proposalCardsBusy",
                     "proposalSelectCard", "proposalCardNode",
                     "proposalClickCard", "mountParkedCritiques",
                     "mountCritiqueEntry", "removeCritiqueEntry",
                     "updateCritiqueInline", "critiqueInlineStatus",
                     "loadCritiqueLive", "critiqueWatchLabel",
                     "critiqueById", "toggleCritiqueWatch",
                     "paintCritiqueMeta", "clearCritiqueEntries"):
            self.assertNotIn("setStatus", self.fn(name),
                             "%s must not write the action line" % name)
        for name in ("syncProposals", "startCritique", "approveProposal",
                     "denyProposal"):
            self.assertIn('setStatus("proposal-status"', self.fn(name))

    def test_every_interpolated_value_is_escaped(self):
        card = self.fn("proposalOpenCard")
        for token in ("esc(p.id)", "esc(p.title)", "esc(p.argument)"):
            self.assertIn(token, card)
        decided = self.fn("proposalDecidedCard")
        self.assertIn("esc(p.deny_reason)", decided)
        update = self.fn("updateCritiqueInline")
        self.assertIn("state.proposals.inlineStatus[key]", update)
        self.assertIn("esc(status)", self.fn("paintCritiqueMeta"))
        controls = self.fn("critiqueInlineControls")
        self.assertIn("esc(w.title", controls)
        thumbs = self.fn("proposalRefThumbs")
        self.assertIn("encodeURIComponent", thumbs)


class ReviewStaticTest(LiveServerTestCase):
    """Task 8: the Review page, its capture gallery and sticky decision panel,
    the shared app selection, and the probe controls moved here from Queue.

    There is no JS harness on this machine, so the page's behaviour is pinned
    on its source the way the other static pins are: each function is sliced
    and its calls, URLs, call order and state transitions are checked. The
    measured behaviours ported from the old Review tab are pinned too: a
    refresh keeps the selected capture without resetting the shot position or
    the typed note, `show unchanged` swaps the item set, a decision posts
    kind+note and advances to the next visible shot, and the observation
    block shows only when the bundle carries one. New here: Review reads the
    shared `state.app` (taking the newest capture's app while it is still
    All), lists the app's older captures behind a collapsed disclosure with a
    Latest control back, and paints each gallery thumbnail with its state.
    Review is where probe output is consumed, so the probe controls moved
    here: Probe device starts a probe, a status chip names the newest one,
    a finished probe refreshes the gallery at once, and a parked probe mounts
    its inline answer card under the action line (identity-scoped controls,
    refusal survival, double-submit guard).
    """

    def js(self):
        s, _h, body = self.request("GET", "/static/js/review.js")
        self.assertEqual(s, 200)
        return body.decode()

    def core(self):
        s, _h, body = self.request("GET", "/static/js/core.js")
        self.assertEqual(s, 200)
        return body.decode()

    def index(self):
        s, _h, body = self.request("GET", "/")
        self.assertEqual(s, 200)
        return body.decode()

    def css(self):
        s, _h, body = self.request("GET", "/static/style.css")
        self.assertEqual(s, 200)
        return body.decode()

    def fn(self, name):
        """The source of one top-level function, up to the next one."""
        text = self.js()
        for chunk in re.split(r"\n(?=(?:async )?function )", text):
            if chunk.startswith("function %s(" % name) or \
                    chunk.startswith("async function %s(" % name):
                return chunk
        self.fail("review.js has no function %s" % name)

    def test_the_page_registers_its_ticks_keys_and_bindings(self):
        text = self.js()
        self.assertIn(
            "PAGES.review = { onShow: loadReview, onTick: loadReview, keys: {",
            text)
        after = text[text.index("PAGES.review = {"):]
        for key in ("j: () => movePos(1)", "k: () => movePos(-1)",
                    'x: () => decide("confirm")',
                    'd: () => decide("dismiss")',
                    'f: () => decide("feature")',
                    'g: () => decide("clean")',
                    "p: probeDevice"):
            self.assertIn(key, after)
        self.assertNotIn("function ", after,
                         "the page registration must be the last thing")
        core = self.core()
        self.assertIn('app: "All",', core)
        self.assertIn("review: { runId: null, items: [], pos: 0, "
                      "showUnchanged: false,", core)
        page = self.index()
        for pid in ("review-apps", "review-probe", "review-probe-status",
                    "review-status", "review-latest", "show-unchanged",
                    "rev-prev", "rev-next", "progress", "gallery", "img",
                    "cap", "panel", "route", "shot-note", "status",
                    "panel-empty", "note", "review-earlier",
                    "review-earlier-list", "review-empty"):
            self.assertIn('id="%s"' % pid, page)
        # The probe controls sit after the chips/spacer and before the view
        # toggle, mirroring Queue's action group.
        start = page.index('<div class="ctx" id="review-ctx">')
        ctx = page[start:page.index("</header>", start)]
        order = [ctx.index('id="review-apps"'),
                 ctx.index('class="spacer"'),
                 ctx.index('id="review-probe"'),
                 ctx.index('id="review-probe-status"'),
                 ctx.index('id="show-unchanged"')]
        self.assertEqual(order, sorted(order))
        # Every control is labelled, not keyboard-only.
        self.assertIn('<label class="toggle"><input type="checkbox" '
                      'id="show-unchanged"> show unchanged</label>', page)
        self.assertIn(">‹ Prev</button>", page)
        self.assertIn(">Next ›</button>", page)
        for kind, label in (("confirm", "Confirm defect (x)"),
                            ("dismiss", "Not a defect (d)"),
                            ("feature", "Suggestion (f)"),
                            ("clean", "Nothing wrong (g)")):
            self.assertIn('data-kind="%s" type="button">%s</button>'
                          % (kind, label), page)
        for listener in ('$("review-apps").addEventListener("click"',
                         '$("show-unchanged").addEventListener("change"',
                         '$("rev-prev").addEventListener("click"',
                         '$("rev-next").addEventListener("click"',
                         '$("review-latest").addEventListener("click"',
                         '$("review-earlier-list").addEventListener("click"',
                         '$("gallery").addEventListener("click"',
                         '$("review-probe").addEventListener("click"',
                         '$("panel").addEventListener("click"',
                         '$("page-review").addEventListener'):
            self.assertIn(listener, text)

    def test_probe_device_posts_the_selected_app_and_shows_its_refusal(self):
        probe = self.fn("probeDevice")
        self.assertIn('fetchJSON("/api/probes/start"', probe)
        self.assertIn('state.app === "All"', probe)
        self.assertIn("JSON.stringify({ repo: app })", probe)
        self.assertIn("busy(", probe)
        self.assertIn("probe refused:", probe)
        self.assertIn('setStatus("review-status"', probe)
        self.assertIn("state.review.probing", probe)
        # The 202 body names the record, so the line can name it too.
        self.assertIn("d.probe", probe)

    def test_the_probe_button_names_the_selected_app(self):
        render = self.fn("renderProbe")
        self.assertIn('$("review-probe")', render)
        self.assertIn("disabled", render)
        self.assertIn('"choose an app"', render)
        self.assertIn("Probe the app on the handset (p)", render)

    def test_the_probe_chip_shows_the_newest_probe_and_its_observations(self):
        load = self.fn("loadReview")
        self.assertIn("state.review.probes = probes.probes", load)
        self.assertIn("newestProbe(state.review.probes, state.app)", load)
        newest = self.fn("newestProbe")
        self.assertIn("p.app !== app", newest)
        self.assertIn("p.id > cur.id", newest)
        chip = self.fn("renderProbeStatus")
        for token in ('$("review-probe-status")', '"last probe: "', "p.status",
                      "state.review.obs", "observation", "hidden",
                      'state.app === "All"'):
            self.assertIn(token, chip)
        statuses = self.fn("probeChipClass")
        for token in ('"done"', '"failed"', '"parked"', '"running"',
                      '"ok"', '"bad"', '"warn"', '"run"'):
            self.assertIn(token, statuses)
        obs = self.fn("probeObservations")
        self.assertIn('fetchJSON("/api/runs/" + encodeURIComponent(p.bundle))',
                      obs)
        self.assertIn("it.note", obs)
        detail = self.fn("refreshProbeDetail")
        self.assertIn("probeObservations(p)", detail)
        self.assertIn("renderProbeStatus(p)", detail)

    def test_the_probe_chip_carries_no_screenshot_button(self):
        """The gallery is the screenshots: the old View screenshots control
        and its Queue page hop are gone, and the chip never navigates."""
        page = self.index()
        self.assertNotIn("review-probe-view", page)
        self.assertNotIn("View screenshots", page)
        self.assertNotIn("queue-probe-view", page)
        view = self.fn("renderProbeStatus")
        self.assertNotIn("setApp", view)
        self.assertNotIn("showPage", view)

    def test_a_finished_probe_refreshes_the_capture_list(self):
        """A done/failed transition reads /api/runs once more right away so
        the new bundle shows in the gallery without waiting out the tick. The
        chrome is repainted before the handoff: the re-read updates runsSig,
        so its own pass sees fresh=false and would otherwise leave Latest and
        the earlier-captures disclosure stale (chrome only -- the panel and a
        typed note are untouched)."""
        load = self.fn("loadReview")
        self.assertIn("const was = state.review.probe;", load)
        self.assertIn("probeFinished(p, was)", load)
        self.assertLess(load.index("probeFinished(p, was)"),
                        load.index("await loadReview()"))
        branch = load[load.index("if (probeFinished(p, was)"):]
        branch = branch[:branch.index("await loadReview()")]
        self.assertIn("renderChrome();", branch)
        finished = self.fn("probeFinished")
        self.assertIn('p.status !== "done" && p.status !== "failed"',
                      finished)
        self.assertIn("was.id !== p.id", finished)
        self.assertIn("was.status !== p.status", finished)

    def test_a_parked_probe_mounts_the_inline_answer_card(self):
        load = self.fn("loadReview")
        self.assertIn("mountProbe()", load)
        self.assertIn("loadInlineLive()", load)
        self.assertIn("inlineBusy()", load)
        mount = self.fn("mountProbe")
        self.assertIn('p.status === "parked"', mount)
        self.assertIn("mountInline(", mount)
        host = self.fn("inlineHost")
        self.assertIn('$("review-inline")', host)
        self.assertIn('$("review-status")', host)
        controls = self.fn("inlineControls")
        for token in ("answer-inline-form", "data-probe=", "needs an answer"):
            self.assertIn(token, controls)
        perm = self.fn("inlinePermission")
        self.assertIn("answer-inline-perm", perm)
        text = self.js()
        for token in ("/api/probes/", "/live", "/answer",
                      "function postInlineAnswer(",
                      "function updateInlineEntry(",
                      "function loadInlineLive("):
            self.assertIn(token, text)
        busy = self.fn("inlineBusy")
        self.assertIn("activeElement", busy)
        self.assertIn(".inline-entry", busy)

    def test_the_inline_block_reconciles_like_the_live_pane(self):
        update = self.fn("updateInlineEntry")
        self.assertIn("state.review.inlineId[key] !== identity", update)
        self.assertIn("state.review.inlineId[key] = identity", update)
        self.assertIn("inlineControls(waiting, pid)", update)
        self.assertIn("refs.controls.innerHTML", update)
        self.assertIn("refs.transcript.textContent", update)
        self.assertIn("(live.messages || []).map(inlineLine)", update)
        self.assertIn("if (!live) return key", update)
        self.assertIn("waiting.kind", update)
        load = self.fn("loadInlineLive")
        self.assertIn('"/live"', load)
        self.assertIn("updateInlineEntry(pid, live)", load)
        self.assertIn("setTimeout(loadInlineLive, 2000)", load)
        self.assertIn('state.page !== "review"', load)

    def test_a_stale_live_error_clears_on_recovery(self):
        load = self.fn("loadInlineLive")
        self.assertIn("live fetch failed:", load)
        self.assertIn("live unreachable:", load)
        update = self.fn("updateInlineEntry")
        self.assertIn('refs.status.dataset.kind !== "answer"', update)
        self.assertIn('inlineStatus(key, "", false)', update)

    def test_a_submit_refusal_survives_a_successful_live_read(self):
        update = self.fn("updateInlineEntry")
        change = update[update.index("state.review.inlineId[key] !== identity"):]
        change = change[:change.index("refs.controls.innerHTML")]
        self.assertIn('inlineStatus(key, "", false)', change)
        answer = self.fn("postInlineAnswer")
        self.assertIn('"answer refused: " + text, true, "answer"', answer)
        self.assertIn('"answer failed: " + err.message, true, "answer"', answer)
        self.assertIn('inlineStatus(key, "", false)', answer)

    def test_a_second_inline_submit_is_blocked_until_the_first_resolves(self):
        answer = self.fn("postInlineAnswer")
        self.assertIn("if (state.review.inlinePending[key]) return;", answer)
        self.assertIn("state.review.inlinePending[key] = true", answer)
        self.assertIn("delete state.review.inlinePending[key]", answer)
        self.assertIn("b.disabled = true", answer)
        self.assertIn("b.disabled = false", answer)

    def test_controls_clear_and_refresh_after_an_answer(self):
        answer = self.fn("postInlineAnswer")
        self.assertIn('fresh.controls.innerHTML = ""', answer)
        self.assertIn('state.review.inlineId[key] = ""', answer)
        self.assertIn("loadInlineLive()", answer)
        self.assertIn("loadReview()", answer)
        click = self.fn("onInlineAction")
        self.assertIn("btn.dataset.form", click)
        self.assertIn("btn.dataset.request", click)
        self.assertIn("btn.dataset.decision", click)
        self.assertIn("answer every field before submitting", click)

    def test_probe_device_asks_for_notification_permission(self):
        self.assertIn("requestNotify()", self.fn("probeDevice"))

    def test_a_failed_tick_keeps_the_gallery_and_rereads_the_probe_chip(self):
        load = self.fn("loadReview")
        self.assertIn("if (!Array.isArray(runs)) return;", load)
        self.assertIn('reviewFetch("/api/probes")', load)
        self.assertIn("refreshProbeDetail()", load)

    def test_the_review_action_line_is_written_by_actions_only(self):
        for name in ("loadReview", "renderChrome", "renderPanel", "renderChips",
                     "renderProbe", "renderProbeStatus", "renderGallery",
                     "renderEarlier", "renderLatest", "renderHint",
                     "probeFinished", "mountProbe", "mountInline",
                     "updateInlineEntry", "loadInlineLive", "selectRun",
                     "movePos", "probeObservations", "refreshProbeDetail",
                     "resolveApp", "showEmpty"):
            self.assertNotIn("setStatus", self.fn(name),
                             "%s must not write the action line" % name)
        for name in ("probeDevice",):
            self.assertIn('setStatus("review-status"', self.fn(name))

    def test_every_probe_interpolated_value_is_escaped(self):
        update = self.fn("updateInlineEntry")
        self.assertIn("esc(status)", update)
        controls = self.fn("inlineControls")
        self.assertIn("esc(w.title", controls)

    def test_the_shared_app_selection_drives_the_review_chips(self):
        """Review reads the shared state.app; its chips come from the
        registry (plus any app with captures) and never include All."""
        chips = self.fn("renderChips")
        for token in ('$("review-apps")', '"app on"', "data-app", "state.app",
                      "state.review.chipsSig"):
            self.assertIn(token, chips)
        self.assertNotIn('"All"', chips)
        apps = self.fn("reviewApps")
        self.assertIn("state.review.repos", apps)
        self.assertIn("state.review.runs", apps)
        click = self.fn("onAppClick")
        self.assertIn('closest("button[data-app]")', click)
        self.assertIn("setApp(app)", click)
        # All is replaced by the newest capture's app, so the choice follows
        # back to Queue and Runs.
        resolve = self.fn("resolveApp")
        self.assertIn('state.app !== "All"', resolve)
        self.assertIn("state.app = newest.app", resolve)
        self.assertIn("localeCompare", resolve)

    def test_a_refresh_keeps_the_capture_the_position_and_the_note(self):
        load = self.fn("loadReview")
        self.assertIn('reviewFetch("/api/runs")', load)
        self.assertIn('reviewFetch("/api/probes")', load)
        self.assertIn("captures.some((r) => r.run_id === state.review.runId)",
                      load)
        self.assertIn("reviewSig(runs)", load)
        self.assertIn("selectRun(keep)", load)
        # The position resets only when a different capture is opened
        # (selectRun); a refresh must not touch it, nor the note field.
        self.assertNotIn("state.review.pos = 0", load)
        self.assertNotIn('$("note")', load)
        sign = self.fn("reviewSig")
        for token in ("r.run_id", "r.app", "r.source", "r.started"):
            self.assertIn(token, sign)
        select = self.fn("selectRun")
        self.assertIn("state.review.runId = runId", select)
        self.assertIn("state.review.items = d.items", select)
        self.assertIn("state.review.prevRunId = d.prev_run_id", select)
        self.assertIn("state.review.pos = 0", select)
        self.assertIn("render()", select)

    def test_the_earlier_captures_render_started_in_the_viewers_local_time(self):
        """The disclosure lists source + viewer-local start; the same
        `localTime` helper the runs/dropdown stamps went through."""
        earlier = self.fn("renderEarlier")
        self.assertIn("captures.slice(1)", earlier)
        self.assertIn("localTime(r.started)", earlier)
        self.assertIn("r.source", earlier)
        self.assertIn('"earlier captures ("', earlier)

    def test_show_unchanged_swaps_the_item_set(self):
        visible = self.fn("visible")
        self.assertIn("state.review.showUnchanged", visible)
        self.assertIn("i.changed || i.removed", visible)
        text = self.js()
        start = text.index('$("show-unchanged").addEventListener')
        handler = text[start:text.index("});", start)]
        self.assertIn(
            'state.review.showUnchanged = $("show-unchanged").checked',
            handler)
        self.assertIn("state.review.pos = 0", handler)
        self.assertIn("render()", handler)

    def test_one_per_screen_collapses_the_catalog(self):
        """The catalog keeps the map without every visit. Probe bundles put
        every shot under the single route "Probe", so the screen key comes
        from the filename's label: the numeric prefix, the light/dark suffix
        and the extension are stripped. A changed representative wins over
        an unchanged one when a screen has both."""
        key = self.fn("screenKey")
        self.assertIn("it.name", key)
        self.assertIn("^\\d+-", key)
        self.assertIn("-(light|dark)", key)
        self.assertIn("\\.png", key)
        visible = self.fn("visible")
        self.assertIn("state.review.screensOnly", visible)
        self.assertIn("screenKey(", visible)
        self.assertIn("i.changed || i.removed", visible)
        self.assertIn("screensOnly: true", self.core())
        page = self.index()
        self.assertIn('id="screens-only" checked', page)
        text = self.js()
        start = text.index('$("screens-only").addEventListener')
        handler = text[start:text.index("});", start)]
        self.assertIn('state.review.screensOnly = $("screens-only").checked',
                      handler)
        self.assertIn("state.review.pos = 0", handler)
        self.assertIn("render()", handler)

    def test_prev_next_move_and_the_progress_reads_n_of_n(self):
        move = self.fn("movePos")
        self.assertIn("visible()", move)
        self.assertIn("clampReviewPos", move)
        self.assertIn("state.review.pos + delta", move)
        self.assertIn("render()", move)
        text = self.js()
        self.assertIn('$("rev-prev").addEventListener("click", '
                      "() => movePos(-1))", text)
        self.assertIn('$("rev-next").addEventListener("click", '
                      "() => movePos(1))", text)
        panel = self.fn("renderPanel")
        self.assertIn('$("progress").textContent', panel)
        self.assertIn("state.review.pos + 1", panel)
        self.assertIn('" / " + items.length', panel)
        self.assertIn('"nothing to review"', panel)

    def test_the_gallery_numbers_every_visible_shot_and_a_click_selects(self):
        gallery = self.fn("renderGallery")
        self.assertIn('$("gallery")', gallery)
        self.assertIn("shotUrl(it)", gallery)
        self.assertIn("esc(", gallery)
        self.assertIn('data-i="', gallery)
        self.assertIn('"gi">', gallery)
        self.assertIn("removed", gallery)
        self.assertIn("state.review.pos", gallery)
        # The badge names the state: changed / removed / the decided kind,
        # with a subtle dot while the shot is undecided.
        self.assertIn('"changed"', gallery)
        self.assertIn("it.decision", gallery)
        self.assertIn("d.kind", gallery)
        self.assertIn('"gdot"', gallery)
        css = self.css()
        self.assertIn(".gallery {", css)
        self.assertIn(".gallery .gi", css)
        self.assertIn(".gshot .gdot {", css)
        text = self.js()
        start = text.index('$("gallery").addEventListener')
        handler = text[start:text.index("});", start)]
        self.assertIn('closest("button[data-i]")', handler)
        self.assertIn("state.review.pos = Number(btn.dataset.i) || 0",
                      handler)
        self.assertIn("render()", handler)

    def test_an_older_capture_can_be_opened_and_latest_returns(self):
        """The app's older bundles sit behind the collapsed disclosure;
        choosing one loads it, and Latest returns to the newest."""
        page = self.index()
        self.assertIn('<details class="earlier" id="review-earlier" hidden>',
                      page)
        self.assertIn('id="review-earlier-head"', page)
        self.assertIn(">Latest</button>", page)
        earlier = self.fn("renderEarlier")
        self.assertIn('head.textContent = "earlier captures ("', earlier)
        self.assertIn("data-run", earlier)
        self.assertIn('b.classList.toggle("on", b.dataset.run === '
                      "state.review.runId)", earlier)
        latest = self.fn("renderLatest")
        self.assertIn('$("review-latest")', latest)
        self.assertIn("state.review.runId === latest.run_id", latest)
        text = self.js()
        start = text.index('$("review-latest").addEventListener')
        handler = text[start:text.index("});", start)]
        self.assertIn("appCaptures()[0]", handler)
        self.assertIn("selectRun(latest.run_id)", handler)
        start = text.index('$("review-earlier-list").addEventListener')
        handler = text[start:text.index("});", start)]
        self.assertIn('closest("button[data-run]")', handler)
        self.assertIn("selectRun(btn.dataset.run)", handler)

    def test_a_removed_shot_loads_from_the_previous_run(self):
        url = self.fn("shotUrl")
        self.assertIn("it.removed && state.review.prevRunId", url)
        self.assertIn(": state.review.runId", url)
        self.assertIn("encodeURIComponent(runId)", url)
        self.assertIn("encodeURIComponent(name)", url)

    def test_the_panel_shows_the_route_tag_and_the_decision_state(self):
        panel = self.fn("renderPanel")
        self.assertIn("$(\"img\").src = shotUrl(item)", panel)
        self.assertIn('$("cap").textContent = item.name', panel)
        self.assertIn('$("route").textContent = item.route', panel)
        for tag in ('"removed"', '"changed"', '"unchanged"'):
            self.assertIn(tag, panel)
        self.assertIn('"decided: "', panel)
        self.assertIn('"not decided"', panel)
        self.assertIn('$("note").value', panel)

    def test_the_observation_block_shows_only_when_present(self):
        obs = self.fn("setObservation")
        self.assertIn('$("shot-note")', obs)
        self.assertIn("node.hidden = true", obs)
        self.assertIn("node.hidden = false", obs)
        self.assertIn('"Probe observation:"', obs)
        panel = self.fn("renderPanel")
        self.assertIn("setObservation(item.note)", panel)
        self.assertIn('setObservation("")', panel)

    def test_decide_posts_kind_and_note_then_advances(self):
        decide = self.fn("decide")
        self.assertIn("state.review.deciding", decide)
        self.assertIn("busy(btn", decide)
        self.assertIn("postDecision(item, kind)", decide)
        # All four decisions disable together (renderDecide); only re-enabling
        # the pressed one would leave the other three clickable into a second,
        # stale decision.
        self.assertIn("renderDecide()", decide)
        post = self.fn("postDecision")
        self.assertIn('$("note").value', post)
        self.assertIn('"/decisions"', post)
        self.assertIn('method: "POST"', post)
        self.assertIn("JSON.stringify({ shot_id: item.shot_id, kind: kind, "
                      "note: note })", post)
        # The server owns the note rules; its refusal is shown verbatim.
        self.assertIn("if (!resp.ok)", post)
        self.assertIn('setStatus("status", body, "err")', post)
        # Stored: advance from the decided shot's place and reconcile.
        self.assertIn("list.findIndex", post)
        self.assertIn("render()", post)
        self.assertIn("refreshItems()", post)
        text = self.js()
        start = text.index('$("panel").addEventListener')
        handler = text[start:text.index("});", start)]
        self.assertIn('closest("button[data-kind]")', handler)
        self.assertIn("decide(btn.dataset.kind)", handler)

    def test_a_decision_waits_for_the_loaded_capture_and_locks_its_buttons(self):
        """Hardening: the run id is set before the bundle arrives while the
        items still belong to the old capture, so decide must require the
        loaded run to be the selected one and the four buttons must disable
        while a switch is in flight."""
        decide = self.fn("decide")
        self.assertIn("state.review.loaded !== state.review.runId", decide)
        lock = self.fn("renderDecide")
        self.assertIn('document.querySelectorAll(".decide button[data-kind]")',
                      lock)
        self.assertIn("state.review.selecting", lock)
        self.assertIn("state.review.deciding", lock)
        self.assertIn("b.disabled = off", lock)
        select = self.fn("selectRun")
        self.assertIn("renderDecide()", select)
        # The lock is released on every path out of the switch.
        self.assertIn("state.review.selecting = null", select)

    def test_a_decision_advances_from_the_decided_shot_not_the_current_click(self):
        """Hardening: a thumbnail click or the `show unchanged` toggle while
        the POST is in flight must not make the panel skip or overshoot; the
        next index comes from the decided shot's place in the current
        visible list, and only while it is still the selected one."""
        post = self.fn("postDecision")
        self.assertIn("const list = visible()", post)
        self.assertIn("const decided = list.findIndex((it) => it.shot_id "
                      "=== item.shot_id)", post)
        self.assertIn("decided === state.review.pos", post)
        self.assertIn("state.review.pos = decided + 1", post)
        self.assertNotIn("state.review.pos += 1", post)

    def test_the_gallery_badge_tracks_the_stored_decision(self):
        """Deciding repaints the gallery so the thumbnail's badge moves from
        its shot state to the decided kind."""
        gallery = self.fn("renderGallery")
        self.assertIn("d ? d.kind", gallery)
        self.assertIn("it.removed", gallery)
        post = self.fn("postDecision")
        self.assertIn("item.decision = { kind: kind, note: note }", post)
        self.assertIn("render()", post)

    def test_the_empty_states_name_the_next_step(self):
        chrome = self.fn("renderChrome")
        self.assertIn('"No captures yet — Probe device above."', chrome)
        self.assertIn('$("review-grid").hidden = true', chrome)
        panel = self.fn("renderPanel")
        self.assertIn('"No captures for " + state.app + " yet — Probe '
                      'device above."', panel)
        self.assertIn('"Done. Nothing left that changed."', panel)
        self.assertIn('$("img").removeAttribute("src")', panel)

    def test_the_empty_and_failure_lines_stay_off_the_action_line(self):
        """Task 9: no-captures and unreachable-run messages render in the
        dedicated `.empty` elements; only decisions write `#status`."""
        text = self.js()
        self.assertIn("function showEmpty(", text)
        self.assertIn('$("panel-empty")', text)
        panel = self.fn("renderPanel")
        self.assertNotIn('setStatus("status"', panel)
        self.assertIn("showEmpty(", panel)
        select = self.fn("selectRun")
        self.assertNotIn("setStatus", select)
        self.assertIn("showEmpty(", select)
        post = self.fn("postDecision")
        self.assertIn('setStatus("status"', post)
        page = self.index()
        self.assertIn('id="review-empty" class="empty"', page)
        self.assertIn('id="panel-empty" class="empty"', page)

    def test_the_consequence_hint_names_the_selected_apps_queue(self):
        """The panel hint names the shared selection's app; the markup keeps
        the generic wording as the fallback. It also documents p."""
        self.assertIn("the app's queue", self.index())
        self.assertIn("p probes the selected app", self.index())
        hint = self.fn("renderHint")
        self.assertIn('$("review-keys").textContent', hint)
        self.assertIn('"Confirm adds a task to "', hint)
        self.assertIn("state.app", hint)
        self.assertIn("app ? app + \"'s\" : \"the app's\"", hint)
        self.assertIn("queue after you Sync", hint)
        self.assertIn("p probes the selected app", hint)
        self.assertIn("renderHint()", self.fn("renderPanel"))

    def test_a_full_render_repaints_the_chrome_and_the_panel(self):
        """A tick that only changed the capture list repaints the chrome
        (chips, disclosure, Latest) without touching the panel — and so
        without wiping a typed note."""
        render = self.fn("render")
        self.assertIn("renderChrome()", render)
        self.assertIn("renderPanel()", render)
        chrome = self.fn("renderChrome")
        for token in ("renderChips()", "renderEarlier(captures)",
                      "renderLatest(captures)"):
            self.assertIn(token, chrome)
        load = self.fn("loadReview")
        self.assertIn("renderChrome()", load)
        # A refresh never repaints the panel directly: only a capture change
        # (selectRun) or an empty app may, and both go through render().
        self.assertNotIn("renderPanel(", load)

    def test_a_decision_schedules_a_quiet_queue_sync(self):
        """Confirming on Review must reach the Queue without a manual Sync
        click; the app comes from the run that was decided."""
        decide = self.fn("postDecision")
        self.assertIn("queueSyncSoon(app)", decide)
        self.assertIn("state.review.runs", decide)
        self.assertIn("r.run_id === runId", decide)

    def test_a_decision_is_guarded_by_the_run_it_was_posted_for(self):
        """Task 9: capture the run id before the await; a reply from a run
        the panel has left may not mutate the new run's state."""
        post = self.fn("postDecision")
        capture = "const runId = state.review.runId;"
        self.assertIn(capture, post)
        self.assertLess(post.index(capture), post.index("await fetch("))
        self.assertIn("state.review.runId !== runId", post)
        guard = post[post.index("state.review.runId !== runId"):]
        self.assertIn("item.decision", guard)
        self.assertIn("refreshItems()", guard)

    def test_a_failed_select_clears_the_stale_items(self):
        """Task 9: a run whose read failed must not keep the previous run's
        shots on screen under the new dropdown selection."""
        select = self.fn("selectRun")
        catch = select[select.index("catch (e)"):]
        for token in ("state.review.items = []", "state.review.prevRunId = null",
                      "state.review.loaded = null", "state.review.pos = 0",
                      "render()", "showEmpty("):
            self.assertIn(token, catch)


class ThemeStaticTest(LiveServerTestCase):
    """The dashboard's own light/dark theme.

    A second token block re-arms the palette under :root[data-theme="dark"],
    the rail holds the toggle and core.js paints the saved (or the browser's)
    choice at load. Review's Mode pair swaps the device screenshots; the
    theme toggle is the viewer's, and the two do not share a label. There is
    no JS harness on this machine, so the behaviour is pinned on the source.
    """

    def get(self, path):
        s, _h, body = self.request("GET", path)
        self.assertEqual(s, 200, path)
        return body.decode()

    def index(self):
        return self.get("/")

    def css(self):
        return self.get("/static/style.css")

    def js(self, name):
        return self.get("/static/js/%s.js" % name)

    def dark_block(self):
        """The dark re-arm of the token block, head to its one close."""
        css = self.css()
        at = css.index(':root[data-theme="dark"] {')
        return css[at:css.index("}", at)]

    def test_the_rail_holds_the_theme_toggle(self):
        text = self.index()
        self.assertIn('>Theme: light</button>', text)
        self.assertIn('id="theme-toggle"', text)
        at = text.index('id="theme-toggle"')
        self.assertLess(text.index('class="brand"'), at)
        self.assertLess(at, text.index("</header>"))

    def test_the_toggle_is_not_a_screenshot_mode_button(self):
        """The toggle lives in the topbar, ahead of anything on the pages that
        speaks "Mode:" about device screenshots."""
        text = self.index()
        self.assertLess(text.index('id="theme-toggle"'),
                        text.index("Mode: light"))

    def test_dark_rearms_every_painting_token(self):
        block = self.dark_block()
        for token in ("--bg", "--card", "--border", "--border-soft",
                      "--text", "--muted",
                      "--accent", "--accent-weak", "--accent-line",
                      "--ok", "--ok-bg", "--warn", "--warn-bg",
                      "--bad", "--bad-bg", "--run", "--run-bg",
                      "--fill", "--text-2", "--fill-quiet",
                      "--focus-ring", "--cursor-line", "--shadow"):
            self.assertIn(token + ":", block)
        self.assertIn("color-scheme: dark", self.css())

    def test_dark_rearms_the_promoted_literals_too(self):
        """The literals the kit repeats now live in the token blocks, so the
        dark side is defined for each of them."""
        css = self.css()
        block = self.dark_block()
        light = css[:css.index(':root[data-theme="dark"]')]
        for token in ("--btn-text", "--accent-ink", "--row-line",
                      "--attn-bg", "--attn-bar", "--attn-line", "--attn-ink",
                      "--pane-line", "--muted-2", "--obs-ink",
                      "--add-bg", "--del-bg", "--thumb-bg"):
            self.assertIn(token + ":", light, token)
            self.assertIn(token + ":", block, token)

    def test_the_repeated_literals_are_promoted_not_repeated(self):
        """Once a colour leaves the token block, no surviving copy of it may
        sit in the kit below: each is named once so the re-arm covers it."""
        css = self.css()
        for literal in ("#f1f1ee", "#fffbf0", "#e4e4e0", "#6f7280",
                        "#f3dfb3", "#92400e", "#272936", "#edf9f2",
                        "#fdf0f3", "#ecece9"):
            self.assertEqual(css.count(literal), 1, literal)

    def test_core_paints_the_choice_at_load(self):
        core = self.js("core")
        self.assertIn('THEME_KEY = "foreman-theme"', core)
        self.assertIn("localStorage.getItem(", core)
        self.assertIn("document.documentElement.dataset.theme", core)
        self.assertIn('"Theme: " + theme', core)
        self.assertIn('"(prefers-color-scheme: dark)"', core)
        # applied by the loaded script, before the boot waits on DOM ready
        self.assertLess(core.index("applyTheme(savedTheme())"),
                        core.index("DOMContentLoaded"))

    def test_rail_wires_the_flip(self):
        rail = self.js("rail")
        self.assertIn('$("theme-toggle")', rail)
        self.assertIn("localStorage.setItem(", rail)
        self.assertIn("applyTheme(", rail)


class ServeWiringTest(unittest.TestCase):
    """serve() wires the poller and the prover; both must be daemons."""

    def test_serve_starts_the_poll_and_prove_loops(self):
        import contextlib
        import io
        from unittest.mock import patch
        threads = []

        class FakeThread:
            def __init__(self, target=None, daemon=None):
                threads.append((target, daemon))

            def start(self):
                pass

        class FakeServer:
            def __init__(self, addr, handler):
                pass

            def serve_forever(self):
                pass

        with patch.object(server, "ensure_service", lambda: True), \
                patch.object(server, "startup_reconcile", lambda c: 0), \
                patch.object(server, "client", lambda: None), \
                patch.object(server, "ThreadingHTTPServer", FakeServer), \
                patch.object(server.threading, "Thread", FakeThread), \
                contextlib.redirect_stdout(io.StringIO()):
            server.serve()
        self.assertEqual([t for t, _daemon in threads],
                         [server.DEFAULT_ORCHESTRATOR.poll_loop, server.DEFAULT_ORCHESTRATOR.prove_loop])
        self.assertTrue(all(daemon for _t, daemon in threads))


class ProposalsServerTest(LiveServerTestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        self._decisions = appstate.DECISIONS_DIR
        appstate.DECISIONS_DIR = self.dir / "decisions"
        self._prop = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R")},
                     "S": {"path": str(self.dir / "S")}}}))
        from harness import build_sample
        build_sample(appstate.RUNS_DIR / "run-1", app="R")
        for name in ("R", "S"):
            repo = self.dir / name
            repo.mkdir()
            git(repo, "init", "-q", "-b", "work")
            git(repo, "config", "user.email", "t@t")
            git(repo, "config", "user.name", "t")
            (repo / "X.kt").write_text("one\n")
            git(repo, "add", "X.kt")
            git(repo, "commit", "-qm", "init")
            save_queue(name, [])
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        registry.CONFIG_PATH = self._config
        appstate.RUNS_DIR = self._runs
        appstate.DECISIONS_DIR = self._decisions
        proposals.PROPOSALS_DIR = self._prop
        critique.CRITIQUE_DIR = self._crit

    def decide_feature(self):
        return self.request("POST", "/api/runs/run-1/decisions",
                            json.dumps({"shot_id": "run-1:0001", "kind": "feature",
                                        "note": "S2 make the hint bar taller"}), HTTP)

    def one_proposal(self) -> str:
        self.decide_feature()
        self.request("POST", "/api/proposals/sync", json.dumps({"repo": "R"}), HTTP)
        _, _, body = self.request("GET", "/api/proposals")
        return json.loads(body)["proposals"][0]["id"]

    def start_critique(self):
        s, _, body = self.request("POST", "/api/critiques/start",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 202, body)
        return critique.load(json.loads(body)["critique"])

    def test_sync_turns_a_feature_flag_into_a_card(self):
        self.decide_feature()
        s, _, body = self.request("POST", "/api/proposals/sync",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 200)
        s, _, body = self.request("GET", "/api/proposals")
        got = json.loads(body)["proposals"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["source"], "review")
        self.assertEqual(got[0]["refs"][0]["shot"], "0001-home.png")

    def test_the_payload_names_every_registered_repo_with_no_proposals(self):
        s, _, body = self.request("GET", "/api/proposals")
        self.assertEqual(s, 200)
        data = json.loads(body)
        self.assertEqual(data["proposals"], [])
        self.assertEqual(data["critiques"], {})
        self.assertEqual(data["repos"], ["R", "S"],
                         "the tab needs a group per registered repo")

    def test_the_payload_flags_apps_with_a_capture(self):
        """The Proposals header must warn before the click: capture_repos is
        the same bundle scan /api/runs serves, so the tab learns which apps
        can be critiqued without a per-tick /api/runs fetch."""
        s, _, body = self.request("GET", "/api/proposals")
        self.assertEqual(s, 200)
        data = json.loads(body)
        self.assertEqual(data["capture_repos"], ["R"],
                         "R has a bundle; S does not")

    def test_a_corrupt_bundle_does_not_break_the_payload(self):
        """An unreadable bundle must neither 500 the Proposals tab nor drop
        the good app's flag. One copy carries malformed JSON and one an
        unopenable meta.json (a directory, deterministic where a permission
        bit is not): both are skipped like critique.load_all's corrupt
        records, and R's good bundle is still listed."""
        import shutil
        root = appstate.RUNS_DIR
        shutil.copytree(root / "run-1", root / "run-2")
        (root / "run-2" / "meta.json").write_text("{not json")
        shutil.copytree(root / "run-1", root / "run-3")
        (root / "run-3" / "meta.json").unlink()
        (root / "run-3" / "meta.json").mkdir()
        s, _, body = self.request("GET", "/api/proposals")
        self.assertEqual(s, 200, body)
        data = json.loads(body)
        self.assertEqual(data["capture_repos"], ["R"],
                         "only the good bundle's app is listed")

    def test_a_parked_critique_shows_with_no_open_proposals(self):
        critique.save(critique.Critique(
            id="R-20261004T000000Z", repo="R", session_id="ses_1",
            status="parked", note="", question={"title": "Which screen?"},
            started="2026-10-04T00:00:00Z", bundle="run-1"))
        s, _, body = self.request("GET", "/api/proposals")
        self.assertEqual(s, 200)
        data = json.loads(body)
        self.assertIn("R", data["repos"])
        self.assertEqual(data["proposals"], [])
        self.assertEqual(data["critiques"]["R"]["status"], "parked")
        self.assertEqual(data["critiques"]["R"]["question"]["title"],
                         "Which screen?")

    def test_approve_queues_and_the_tick_dispatches(self):
        pid = self.one_proposal()
        s, _, _ = self.request("POST", f"/api/proposals/{pid}/approve", None, {})
        self.assertEqual(s, 202)
        self.assertEqual(load_queue("R")[0].status, "pending")
        server.tick()
        b = batch_mod.load(batch_mod.list_batches()[-1])
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(b.entries[0].task_id, pid)

    def test_approved_cards_carry_the_queue_state(self):
        """A blocked task must not render as the last batch's `failed`: the
        payload carries the queue's own status for the card."""
        from sweepbridge import advance
        pid = self.one_proposal()
        self.request("POST", f"/api/proposals/{pid}/approve", None, {})
        _, _, body = self.request("GET", "/api/proposals")
        p = [x for x in json.loads(body)["proposals"] if x["id"] == pid][0]
        self.assertEqual(p["task_status"], "pending")
        advance("R", pid, "blocked")
        _, _, body = self.request("GET", "/api/proposals")
        p = [x for x in json.loads(body)["proposals"] if x["id"] == pid][0]
        self.assertEqual(p["task_status"], "blocked")

    def test_deny_requires_a_reason(self):
        pid = self.one_proposal()
        s, _, _ = self.request("POST", f"/api/proposals/{pid}/deny",
                               json.dumps({"reason": ""}), HTTP)
        self.assertEqual(s, 400)
        s, _, _ = self.request("POST", f"/api/proposals/{pid}/deny",
                               json.dumps({"reason": "not worth it"}), HTTP)
        self.assertEqual(s, 200)
        got = proposals.load("R")[0]
        self.assertEqual(got.status, "denied")
        self.assertEqual(got.deny_reason, "not worth it")

    def test_a_full_session_cap_never_refuses_a_critique(self):
        """A critique is user-initiated: the batch cap does not block it.
        It still counts toward the cap, so queued batch starts pause while
        it runs."""
        original = server.DEFAULT_ORCHESTRATOR.session_count
        server.DEFAULT_ORCHESTRATOR.session_count = lambda *a, **k: 99
        try:
            self.start_critique()
        finally:
            server.DEFAULT_ORCHESTRATOR.session_count = original
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 1,
                         "the running critique still counts toward the cap")

    def test_auto_dispatch_counts_critiques_against_the_cap(self):
        """A running critique pauses auto-dispatched batches exactly as a
        probe does: one session budget, batch work yields to it."""
        pid = self.approve_proposal()
        originals = (server.DEFAULT_ORCHESTRATOR.live_batch_repos, server.DEFAULT_ORCHESTRATOR.critique_count)
        server.DEFAULT_ORCHESTRATOR.live_batch_repos = lambda *a, **k: ("Other",)
        server.DEFAULT_ORCHESTRATOR.critique_count = lambda: 1
        try:
            before = len(batch_mod.list_batches())
            server.tick()
            self.assertEqual(len(batch_mod.list_batches()), before,
                             "the tick dispatched over the cap")
        finally:
            server.DEFAULT_ORCHESTRATOR.live_batch_repos, server.DEFAULT_ORCHESTRATOR.critique_count = originals
        self.assertEqual(load_queue("R")[0].status, "pending",
                         "the proposal's task must stay queued for later")

    def test_critique_start_refuses_a_second(self):
        self.start_critique()
        s2, _, body2 = self.request("POST", "/api/critiques/start",
                                    json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s2, 409)
        self.assertIn("critique", body2.decode())

    def test_critique_start_refuses_while_a_landing_holds_the_repo(self):
        """A critique session has shell and external_directory access; even
        with a free session slot it must not start on a repo a landing owns."""
        server.DEFAULT_CONTEXT.landing.add("R")
        try:
            s, _, body = self.request("POST", "/api/critiques/start",
                                      json.dumps({"repo": "R"}), HTTP)
        finally:
            server.DEFAULT_CONTEXT.landing.discard("R")
        self.assertEqual(s, 409)
        self.assertIn("active", body.decode().lower())

    def test_tick_polls_a_critique_and_ingests_the_inbox(self):
        import critique_review
        c = self.start_critique()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([{
            "title": "Raise contrast", "argument": "why",
            "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
            "priority": "S2"}]))
        critique_review.save(critique_review.CritiqueReview(
            critique_id=c.id, repo="R", status="done", kept_count=1,
            started="2026-12-04T00:00:00Z", finished="2026-12-04T00:00:01Z",
        ))
        self.fake.turn(c.session_id)
        server.tick()
        self.assertEqual(len(proposals.load("R")), 1)
        self.assertFalse(inbox.exists())

    def test_a_corrupt_critique_does_not_break_the_payload_or_tick(self):
        critique.CRITIQUE_DIR.mkdir(parents=True, exist_ok=True)
        (critique.CRITIQUE_DIR / "bad.json").write_text("{not json")
        s, _, body = self.request("GET", "/api/proposals")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["critiques"], {})
        server.tick()          # must not raise or stall

    def failed_batches(self, pid, n):
        """n batches whose start_entry refused this proposal on preconditions."""
        from batch import Entry
        for _ in range(n):
            b = batch_mod.new_batch("R", [pid], "2026-10-04T10:00:00Z")
            batch_mod.save(type(b)(
                id=b.id, repo=b.repo, started=b.started, gate=None,
                entries=(Entry(task_id=pid, repo="R", status="failed",
                               note="refused", proof=None),)))

    def approve_proposal(self) -> str:
        pid = self.one_proposal()
        s, _, _ = self.request("POST", f"/api/proposals/{pid}/approve", None, {})
        self.assertEqual(s, 202)
        return pid

    def test_a_refused_start_counts_an_attempt_on_the_task(self):
        """The refusal counter lives on the task, where the human's explicit
        re-run can reset it -- not derived from batch records, which outlive
        the counter and would re-block a revived task instantly."""
        import runner
        self.approve_proposal()
        wt = runner.ensure_worktree("R", self.dir / "R")
        try:
            (wt / "leftover.txt").write_text("untracked\n")
            server.tick()
            t = load_queue("R")[0]
            self.assertEqual(t.status, "pending", "a refused start is not a verdict")
            self.assertEqual(t.attempts, 1)
        finally:
            runner.cleanup_worktree("R", self.dir / "R")

    def test_three_refused_starts_block_and_the_block_waits(self):
        """Three refusals leave the task pending with `attempts` 3; the next
        tick advances it to blocked without burning a fourth batch."""
        import runner
        pid = self.approve_proposal()
        wt = runner.ensure_worktree("R", self.dir / "R")
        try:
            (wt / "leftover.txt").write_text("untracked\n")
            for _ in range(3):
                server.tick()
            t = load_queue("R")[0]
            self.assertEqual((t.status, t.attempts), ("pending", 3))
            before = len(batch_mod.list_batches())
            server.tick()
            self.assertEqual(load_queue("R")[0].status, "blocked")
            self.assertEqual(len(batch_mod.list_batches()), before,
                             "the block must not burn a fourth refused batch")
            # And the human's re-run clears the counter, or the first tick after
            # dispatching it would block it again before it ever started.
            s, _, body = self.request(
                "POST", "/api/batches/dispatch",
                json.dumps({"repo": "R", "tasks": [pid]}), HTTP)
            self.assertEqual(s, 202, body)
            revived = load_queue("R")[0]
            self.assertEqual((revived.status, revived.attempts), ("pending", 0))
        finally:
            runner.cleanup_worktree("R", self.dir / "R")

    def test_the_queue_row_carries_why_the_task_stopped(self):
        """The refusal note that used to live only in batch records reaches
        the Queue row, and a later non-failure clears it: the reason is the
        task's latest recorded step, not its oldest scar."""
        import runner
        pid = self.approve_proposal()
        wt = runner.ensure_worktree("R", self.dir / "R")
        try:
            (wt / "leftover.txt").write_text("untracked\n")
            for _ in range(4):
                server.tick()
            _, _, body = self.request("GET", "/api/queue")
            row = [r for r in json.loads(body) if r["id"] == pid][0]
            self.assertEqual(row["status"], "blocked")
            self.assertIn("working tree is not clean", row["last_error"])
            # Clean the tree, revive the task, and let it start: the newest
            # batch entry is running now, so the old refusal is history.
            (wt / "leftover.txt").unlink()
            s, _, _ = self.request(
                "POST", "/api/batches/dispatch",
                json.dumps({"repo": "R", "tasks": [pid]}), HTTP)
            self.assertEqual(s, 202)
            server.tick()
            _, _, body = self.request("GET", "/api/queue")
            row = [r for r in json.loads(body) if r["id"] == pid][0]
            self.assertEqual(row["status"], "in_progress")
            self.assertEqual(row["last_error"], "")
        finally:
            runner.cleanup_worktree("R", self.dir / "R")

    def test_auto_dispatch_blocks_a_task_at_three_counted_attempts(self):
        """A start refused on preconditions leaves the queue task pending; the
        tick must stop recreating its batch at the queue's three-attempt
        policy instead of looping every 2 s."""
        from sweepbridge import advance as queue_advance
        pid = self.approve_proposal()
        queue_advance("R", pid, "pending", attempts=3)
        before = len(batch_mod.list_batches())
        server.tick()
        self.assertEqual(len(batch_mod.list_batches()), before,
                         "a refused start must not be retried forever")
        self.assertEqual(load_queue("R")[0].status, "blocked")

    def test_auto_dispatch_retries_below_the_attempt_bound(self):
        from sweepbridge import advance as queue_advance
        pid = self.approve_proposal()
        queue_advance("R", pid, "pending", attempts=2)
        before = len(batch_mod.list_batches())
        server.tick()
        self.assertEqual(len(batch_mod.list_batches()), before + 1)
        b = batch_mod.load(batch_mod.list_batches()[-1])
        self.assertEqual(b.entries[0].task_id, pid)
        self.assertEqual(b.entries[0].status, "running")

    def test_auto_dispatch_counts_probes_against_the_cap(self):
        """A probe is a session: with one other live session, the tick must
        not start an approved batch on top of it and exceed the cap."""
        pid = self.approve_proposal()
        originals = (server.DEFAULT_ORCHESTRATOR.live_batch_repos, server.DEFAULT_ORCHESTRATOR.probe_count)
        server.DEFAULT_ORCHESTRATOR.live_batch_repos = lambda exclude=None: {"Other"}
        server.DEFAULT_ORCHESTRATOR.probe_count = lambda: 1
        try:
            before = len(batch_mod.list_batches())
            server.tick()
            self.assertEqual(len(batch_mod.list_batches()), before,
                             "the tick dispatched over the session cap")
        finally:
            server.DEFAULT_ORCHESTRATOR.live_batch_repos, server.DEFAULT_ORCHESTRATOR.probe_count = originals
        self.assertEqual(load_queue("R")[0].status, "pending",
                         "the proposal's task must stay queued for later")


class ProbeServerTest(LiveServerTestCase):
    """The device probe over the wire: start, list, tick, and the note Review
    shows beside the shot."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        self._decisions = appstate.DECISIONS_DIR
        appstate.DECISIONS_DIR = self.dir / "decisions"
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R"), "serial": "QIN25-1",
                           "package": "com.ex.r"},
                     "S": {"path": str(self.dir / "S"),
                           "package": "com.ex.s"}}}))
        self._installs = install.INSTALLS_DIR
        install.INSTALLS_DIR = self.dir / "installs"
        # A stubbed pre-flight by default: without it every probe test would
        # shell out to Gradle. The dedicated tests un-stub it.
        self._preflight = server.probe_preflight
        server.probe_preflight = lambda repo, path, pkg, serial="": install.Preflight(
            True, "stub1234", "")
        server.DEFAULT_CONTEXT.install_job["id"] = ""
        server.DEFAULT_CONTEXT.device_cache.update(at=0.0, value=False)
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        appstate.RUNS_DIR = self._runs
        appstate.DECISIONS_DIR = self._decisions
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        critique.CRITIQUE_DIR = self._crit
        probe.PROBES_DIR = self._probes
        registry.CONFIG_PATH = self._config
        server.probe_preflight = self._preflight
        server.DEFAULT_CONTEXT.active_probe_serials.clear()
        install.INSTALLS_DIR = self._installs
        server.DEFAULT_CONTEXT.install_job["id"] = ""

    def start_probe(self, repo="R"):
        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": repo}), HTTP)
        self.assertEqual(s, 202, body)
        return probe.load(json.loads(body)["probe"])

    def test_start_is_202_and_a_second_is_409(self):
        p = self.start_probe("R")
        self.assertEqual(p.status, "running")
        self.assertTrue(p.bundle.startswith("probe-R-"), p.bundle)
        session = self.fake.state.sessions[p.session_id]
        self.assertEqual(session["directory"], str(appstate.FOREMAN_ROOT))
        self.assertIn("QIN25-1", self.fake.prompts(p.session_id)[0])
        s2, _, body2 = self.request("POST", "/api/probes/start",
                                    json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s2, 409)
        self.assertIn("probe", body2.decode())

    def test_start_grants_the_probe_permissions_for_the_registered_app_path(self):
        """server.py must wire app_root(repo) into PROBE_PERMISSIONS: a wrong
        path grants shell without the app tree, and the probe parks on its
        first read instead of exploring."""
        p = self.start_probe("R")
        session = self.fake.state.sessions[p.session_id]
        self.assertEqual(
            session["create_permissions"],
            probe.PROBE_PERMISSIONS(
                self.dir / "R",
                appstate.RUNS_DIR / p.bundle,
                adb_bin=appstate.ADB_DEFAULT,
                serial="QIN25-1",
                debug_pkg="com.ex.r.debug",
                allow_grant=False,
            ),
        )

    def test_the_serial_falls_back_to_the_emulator_only_when_unset(self):
        p = self.start_probe("S")
        self.assertIn("emulator-5554", self.fake.prompts(p.session_id)[0])

    def test_start_honours_the_serve_wide_serial_override(self):
        """`--probe-serial` sends registered apps to the emulator instead of
        the registry's handset; the brief and the pre-flight both see it."""
        server.DEFAULT_CONTEXT.probe_serial = "emulator-5554"
        self.addCleanup(setattr, server.DEFAULT_CONTEXT, "probe_serial", "")
        calls = []
        server.probe_preflight = lambda repo, path, pkg, serial="": (
            calls.append(serial)
            or install.Preflight(True, "abc1234", ""))
        p = self.start_probe("R")
        self.assertIn("`emulator-5554`", self.fake.prompts(p.session_id)[0])
        self.assertEqual(calls, ["emulator-5554"])

    def test_start_honours_a_per_request_serial(self):
        calls = []
        server.probe_preflight = lambda repo, path, pkg, serial="": (
            calls.append(serial)
            or install.Preflight(True, "abc1234", ""))
        s, _, body = self.request(
            "POST", "/api/probes/start",
            json.dumps({"repo": "R", "serial": "emulator-5554"}), HTTP)
        self.assertEqual(s, 202, body)
        self.assertEqual(calls, ["emulator-5554"])

    def test_start_refuses_an_unknown_repo_with_404(self):
        s, _, _ = self.request("POST", "/api/probes/start",
                               json.dumps({"repo": "Nope"}), HTTP)
        self.assertEqual(s, 404)

    def test_start_is_503_when_the_service_stays_down(self):
        from unittest.mock import patch
        with patch.object(server, "ensure_service", lambda: False):
            s, _, body = self.request("POST", "/api/probes/start",
                                      json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 503)
        self.assertIn(b"unavailable", body)
        self.assertEqual(probe.load_all()[0], [])

    def test_get_probes_lists_the_records(self):
        p = self.start_probe("R")
        s, _, body = self.request("GET", "/api/probes")
        self.assertEqual(s, 200)
        got = json.loads(body)["probes"]
        self.assertEqual([x["id"] for x in got], [p.id])
        self.assertEqual(got[0]["app"], "R")
        self.assertEqual(got[0]["bundle"], p.bundle)

    def test_tick_parks_then_completes_a_probe(self):
        p = self.start_probe("R")
        self.fake.ask(p.session_id, "Which screen?")
        server.tick()
        parked = probe.load(p.id)
        self.assertEqual(parked.status, "parked")
        self.assertEqual(parked.question["title"], "Which screen?")
        self.fake.answer(p.session_id)
        server.tick()
        self.assertEqual(probe.load(p.id).status, "running")
        harness.build_sample(appstate.RUNS_DIR / p.bundle, app="R",
                             source="probe")
        self.fake.turn(p.session_id)
        server.tick()
        done = probe.load(p.id)
        self.assertEqual(done.status, "done", done.note)

    def test_a_corrupt_probe_does_not_break_the_payload_or_tick(self):
        probe.PROBES_DIR.mkdir(parents=True, exist_ok=True)
        (probe.PROBES_DIR / "bad.json").write_text("{not json")
        s, _, body = self.request("GET", "/api/probes")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["probes"], [])
        server.tick()          # must not raise or stall

    def test_the_run_payload_carries_a_probe_note(self):
        write_bundle(
            appstate.RUNS_DIR / "run-note",
            harness.sample_meta(app="R", source="probe"),
            shots=[("0001-home.png", harness.PNG_1PX, "Probe"),
                   ("0002-search.png", harness.PNG_1PX, "Probe")],
            keys=[],
            routes=["Probe"],
            logcat=b"x\n",
            notes={"0001-home.png": "the keypad focus ring is invisible"})
        s, _, body = self.request("GET", "/api/runs/run-note")
        self.assertEqual(s, 200)
        items = json.loads(body)["items"]
        self.assertEqual(items[0]["note"], "the keypad focus ring is invisible")
        self.assertEqual(items[1]["note"], "",
                         "a shot with no observation carries an empty note")

    # ---- review findings -------------------------------------------------

    def test_the_probes_payload_names_every_registered_repo(self):
        s, _, body = self.request("GET", "/api/probes")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["repos"], ["R", "S"],
                         "the Queue needs a probe control per registered app")

    def test_start_with_a_non_object_body_is_400(self):
        s, _, body = self.request("POST", "/api/probes/start", "[]", HTTP)
        self.assertEqual(s, 400, body)
        self.assertIn(b"object", body)

    def test_a_probe_counts_toward_the_session_cap(self):
        self.start_probe("R")
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 1)

    def test_the_session_cap_never_refuses_a_probe(self):
        """User-initiated sessions are not blocked by the batch cap: a probe
        starts even when the cap is full (it still counts toward it, pausing
        batch starts while it runs)."""
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 1,
            "apps": {"R": {"path": str(self.dir / "R"), "serial": "QIN25-1",
                           "package": "com.ex.r"},
                     "S": {"path": str(self.dir / "S"),
                           "package": "com.ex.s"},
                     "T": {"path": str(self.dir / "T"),
                           "package": "com.ex.t"}}}))
        self.start_probe("R")
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 1,
                         "a live probe still counts toward the cap")
        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "T"}), HTTP)
        self.assertEqual(s, 202, body)
        self.assertEqual(len(probe.load_all()[0]), 2)

    def test_start_refuses_a_second_probe_on_the_same_serial(self):
        """Two unset serials both fall back to the emulator: driving one
        device from two probes would corrupt both bundles."""
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R"),
                           "package": "com.ex.r"},
                     "S": {"path": str(self.dir / "S"),
                           "package": "com.ex.s"}}}))
        self.start_probe("R")
        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "S"}), HTTP)
        self.assertEqual(s, 409, body)
        self.assertIn(b"emulator-5554", body)
        self.assertEqual(len(probe.load_all()[0]), 1)

    def test_probes_on_distinct_serials_start_together(self):
        # setUp gives R the handset's serial; S falls back to the emulator.
        self.start_probe("R")
        self.start_probe("S")
        self.assertEqual(len(probe.load_all()[0]), 2)

    def test_two_simultaneous_starts_create_one_session(self):
        """The active check and the save are one step under the probe lock;
        without it two POSTs pass the check and start two sessions."""
        import threading
        entered = threading.Event()
        release = threading.Event()
        real_start = probe.start

        def slow_start(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_start(*args, **kwargs)

        probe.start = slow_start
        results = {}

        def post(tag):
            status, _, _body = self.request(
                "POST", "/api/probes/start", json.dumps({"repo": "R"}), HTTP)
            results[tag] = status

        try:
            first = threading.Thread(target=post, args=("a",))
            first.start()
            self.assertTrue(entered.wait(10),
                            "the first start never reached probe.start")
            second = threading.Thread(target=post, args=("b",))
            second.start()
            # Let the second request reach the route and wait on the lock;
            # with the lock it cannot pass the active check until the first
            # probe's record is on disk.
            time.sleep(0.5)
            release.set()
            first.join(10)
            second.join(10)
        finally:
            release.set()
            probe.start = real_start
        self.assertEqual(len(self.fake.sessions()), 1,
                         f"two POSTs must create one session; got {results}")
        self.assertEqual(sorted(results.values()), [202, 409])

    # ---- device flavours: pre-flight and Done working --------------------

    def fake_device(self):
        """A real Device over a fake adb that answers like an idle phone."""
        adb = self.dir / "device-adb"
        if not adb.exists():
            adb.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "if 'get-state' in sys.argv:\n"
                "    print('device')\n"
                "elif 'install' in sys.argv or 'uninstall' in sys.argv:\n"
                "    print('Success')\n"
                "else:\n"
                "    print('package:com.ex.r.debug')\n")
            adb.chmod(0o755)
        return Device(serial="F25", adb=adb)

    def patch_device_for(self):
        self._device_for = server.device_for
        server.device_for = lambda repo: self.fake_device()

    def unpatch_device_for(self):
        server.device_for = self._device_for

    def test_probe_start_runs_the_preflight_and_the_brief_carries_its_sha(self):
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {"R": {"path": str(self.dir / "R"), "serial": "QIN25-1",
                           "package": "com.crowleysimon.r"}}}))
        calls = []
        server.probe_preflight = lambda repo, path, pkg, serial="": (
            calls.append((repo, path, pkg, serial))
            or install.Preflight(True, "abc1234+dirty", ""))
        p = self.start_probe("R")
        self.assertEqual(calls,
                         [("R", self.dir / "R", "com.crowleysimon.r.debug",
                           "QIN25-1")])
        brief = self.fake.prompts(p.session_id)[0]
        self.assertIn("com.crowleysimon.r.debug", brief)
        self.assertIn("abc1234+dirty", brief)

    def test_probe_start_is_503_when_the_preflight_fails(self):
        server.probe_preflight = lambda repo, path, pkg, serial="": install.Preflight(
            False, "", "build failed: boom")
        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 503, body)
        self.assertIn(b"pre-flight", body)
        self.assertIn(b"boom", body)
        self.assertEqual(probe.load_all()[0], [])

    def test_probe_start_falls_back_to_booting_emulator_when_handset_disconnected(self):
        from device import Refusal as DeviceRefusal
        preflight_calls = []
        emu_calls = []

        def fake_preflight(repo, path, pkg, serial=""):
            preflight_calls.append(serial)
            if serial == "QIN25-1":
                raise DeviceRefusal("no device attached for serial QIN25-1")
            return install.Preflight(True, "emu1234", "")

        server.probe_preflight = fake_preflight
        old_emu = server.ensure_probe_emulator
        server.ensure_probe_emulator = lambda serial="": emu_calls.append(serial)
        self.addCleanup(setattr, server, "ensure_probe_emulator", old_emu)

        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 202, body)
        data = json.loads(body)
        self.assertEqual(data["serial"], "emulator-5554")
        self.assertTrue(data["fallback"])
        self.assertEqual(preflight_calls, ["QIN25-1", "emulator-5554"])
        self.assertEqual(emu_calls, ["emulator-5554"])
        p = probe.load(data["probe"])
        self.assertIn("`emulator-5554`", self.fake.prompts(p.session_id)[0])

    def test_probe_start_boots_emulator_when_emulator_target_is_offline(self):
        from device import Refusal as DeviceRefusal
        attempts = []
        emu_calls = []

        def fake_preflight(repo, path, pkg, serial=""):
            attempts.append(serial)
            if len(attempts) == 1:
                raise DeviceRefusal("no device attached for serial emulator-5554")
            return install.Preflight(True, "emu5678", "")

        server.probe_preflight = fake_preflight
        old_emu = server.ensure_probe_emulator
        server.ensure_probe_emulator = lambda serial="": emu_calls.append(serial)
        self.addCleanup(setattr, server, "ensure_probe_emulator", old_emu)

        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "S"}), HTTP)
        self.assertEqual(s, 202, body)
        data = json.loads(body)
        self.assertEqual(data["serial"], "emulator-5554")
        self.assertFalse(data["fallback"])
        self.assertEqual(attempts, ["emulator-5554", "emulator-5554"])
        self.assertEqual(emu_calls, ["emulator-5554"])

    def test_probe_start_does_not_fallback_on_explicit_handset_override(self):
        from device import Refusal as DeviceRefusal
        emu_calls = []

        def fake_preflight(repo, path, pkg, serial=""):
            raise DeviceRefusal(f"no device attached for serial {serial}")

        server.probe_preflight = fake_preflight
        old_emu = server.ensure_probe_emulator
        server.ensure_probe_emulator = lambda serial="": emu_calls.append(serial)
        self.addCleanup(setattr, server, "ensure_probe_emulator", old_emu)

        s, _, body = self.request(
            "POST", "/api/probes/start",
            json.dumps({"repo": "R", "serial": "OTHER-HANDSET"}), HTTP)
        self.assertEqual(s, 503, body)
        self.assertIn(b"OTHER-HANDSET", body)
        self.assertEqual(emu_calls, [])

    def test_probe_start_fallback_refuses_when_emulator_already_probed(self):
        from device import Refusal as DeviceRefusal
        # S has no serial in registry, so it probes emulator-5554 directly.
        self.start_probe("S")

        def fake_preflight(repo, path, pkg, serial=""):
            if serial == "QIN25-1":
                raise DeviceRefusal("no device attached for serial QIN25-1")
            return install.Preflight(True, "emu1234", "")

        server.probe_preflight = fake_preflight
        old_emu = server.ensure_probe_emulator
        server.ensure_probe_emulator = lambda serial="": None
        self.addCleanup(setattr, server, "ensure_probe_emulator", old_emu)

        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 409, body)
        self.assertIn(b"emulator-5554", body)
        self.assertIn(b"S", body)

    def test_probe_start_fallback_refuses_when_emu_lock_is_held(self):
        import emu_gate
        from device import Refusal as DeviceRefusal

        def fake_preflight(repo, path, pkg, serial=""):
            raise DeviceRefusal("no device attached for serial QIN25-1")

        server.probe_preflight = fake_preflight
        old_emu = server.ensure_probe_emulator
        server.ensure_probe_emulator = lambda serial="": None
        self.addCleanup(setattr, server, "ensure_probe_emulator", old_emu)

        with emu_gate.EMU_LOCK:
            s, _, body = self.request("POST", "/api/probes/start",
                                      json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 409, body)
        self.assertIn(b"emulator-5554", body)

    def test_probe_start_fallback_reports_503_when_emulator_boot_fails(self):
        from device import Refusal as DeviceRefusal

        def fake_preflight(repo, path, pkg, serial=""):
            raise DeviceRefusal("no device attached for serial QIN25-1")

        def fail_boot(serial=""):
            raise DeviceRefusal("emulator binary missing")

        server.probe_preflight = fake_preflight
        old_emu = server.ensure_probe_emulator
        server.ensure_probe_emulator = fail_boot
        self.addCleanup(setattr, server, "ensure_probe_emulator", old_emu)

        s, _, body = self.request("POST", "/api/probes/start",
                                  json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s, 503, body)
        self.assertIn(b"handset unavailable", body)
        self.assertIn(b"emulator binary missing", body)

    def test_ensure_probe_emulator_boots_and_prepares_when_offline(self):
        from unittest.mock import patch
        import device as device_mod
        import emulator as emu_mod
        from device import Refusal as DeviceRefusal

        events = []

        def fake_connect(adb, serial):
            events.append(("connect", serial))
            raise DeviceRefusal("offline")

        def fake_boot(adb_path="", serial=""):
            events.append(("boot", serial))

        def fake_prepare(adb_path="", serial=""):
            events.append(("prepare", serial))

        with patch.object(device_mod, "connect", fake_connect), \
                patch.object(emu_mod, "boot_emulator", fake_boot), \
                patch.object(emu_mod, "prepare", fake_prepare):
            server.ensure_probe_emulator("emulator-5554")

        self.assertEqual(events, [
            ("connect", "emulator-5554"),
            ("boot", "emulator-5554"),
            ("prepare", "emulator-5554"),
        ])

    def test_ensure_probe_emulator_prepares_running_emulator_if_sanity_fails(self):
        from unittest.mock import patch
        import device as device_mod
        import emulator as emu_mod

        events = []

        with patch.object(device_mod, "connect", lambda adb, serial: "DEV"), \
                patch.object(emu_mod, "sanity",
                             lambda dev, smoke=False: [("geometry", False, "bad")]), \
                patch.object(emu_mod, "boot_emulator",
                             lambda **kw: events.append("boot")), \
                patch.object(emu_mod, "prepare",
                             lambda adb_path="", serial="": events.append(("prepare", serial))):
            server.ensure_probe_emulator("emulator-5554")

        self.assertEqual(events, [("prepare", "emulator-5554")])

    def test_probe_start_refuses_while_done_working_runs(self):
        server.DEFAULT_CONTEXT.install_job["id"] = "install-j1"
        try:
            s, _, body = self.request("POST", "/api/probes/start",
                                      json.dumps({"repo": "R"}), HTTP)
        finally:
            server.DEFAULT_CONTEXT.install_job["id"] = ""
        self.assertEqual(s, 409)
        self.assertIn(b"done working", body)

    def test_probe_start_refuses_a_busy_repo(self):
        self._busy = server.DEFAULT_ORCHESTRATOR.repo_busy_reason
        server.DEFAULT_ORCHESTRATOR.repo_busy_reason = lambda repo: "a batch is live"
        try:
            s, _, body = self.request("POST", "/api/probes/start",
                                      json.dumps({"repo": "R"}), HTTP)
        finally:
            server.DEFAULT_ORCHESTRATOR.repo_busy_reason = self._busy
        self.assertEqual(s, 409)
        self.assertIn(b"a batch is live", body)

    def test_done_working_starts_a_job_and_the_second_post_is_409(self):
        self.patch_device_for()
        entered = threading.Event()
        release = threading.Event()

        def slow(job, apps, device_for, run, busy):
            entered.set()
            release.wait(10)
            return install.finish(job, "passed")

        self._done = install.done_working
        install.done_working = slow
        try:
            s, _, body = self.request("POST", "/api/device/done-working",
                                      "{}", HTTP)
            self.assertEqual(s, 202, body)
            self.assertTrue(entered.wait(10))
            s2, _, body2 = self.request("POST", "/api/device/done-working",
                                        "{}", HTTP)
            self.assertEqual(s2, 409)
            self.assertIn(b"already running", body2)
            release.set()
            for _ in range(200):
                if not server.DEFAULT_CONTEXT.install_job["id"]:
                    break
                time.sleep(0.01)
            self.assertEqual(server.DEFAULT_CONTEXT.install_job["id"], "")
        finally:
            release.set()
            install.done_working = self._done
            self.unpatch_device_for()

    def test_done_working_refuses_while_a_probe_is_active(self):
        self.start_probe("R")
        s, _, body = self.request("POST", "/api/device/done-working",
                                  "{}", HTTP)
        self.assertEqual(s, 409, body)
        self.assertIn(b"a probe is running", body)
        self.assertIsNone(install.latest())

    def test_done_working_refuses_when_no_device_answers(self):
        self._device_for = server.device_for
        server.device_for = lambda repo: (_ for _ in ()).throw(
            Refusal("no device"))
        try:
            s, _, body = self.request("POST", "/api/device/done-working",
                                      "{}", HTTP)
        finally:
            server.device_for = self._device_for
        self.assertEqual(s, 409)
        self.assertIn(b"no device", body)

    def test_the_overview_carries_the_device_block(self):
        s, _, body = self.request("GET", "/api/overview")
        self.assertEqual(s, 200)
        dev = json.loads(body)["device"]
        self.assertIsInstance(dev["connected"], bool)
        self.assertEqual(dev["probe"], "")
        self.assertIsNone(dev["job"])
        self.assertEqual(dev["note"], "")

    def test_a_running_job_reads_in_the_overview(self):
        job = install.new_job(total=4)
        s, _, body = self.request("GET", "/api/overview")
        dev = json.loads(body)["device"]
        self.assertEqual(dev["job"]["id"], job.id)
        self.assertTrue(dev["job"]["line"].startswith("removing"),
                        dev["job"]["line"])
        self.assertEqual(dev["note"], "")

    def test_a_finished_job_reads_as_a_note(self):
        job = install.new_job(total=4)
        install.finish(job, "passed")
        s, _, body = self.request("GET", "/api/overview")
        dev = json.loads(body)["device"]
        self.assertIsNone(dev["job"])
        self.assertIn("releases installed", dev["note"])

    def test_startup_installs_reconciles(self):
        job = install.new_job(total=2)
        self.assertEqual(server.startup_installs(), 1)
        self.assertEqual(install.load(job.id).status, "failed")

    def test_done_working_waits_for_a_probe_start_and_then_refuses(self):
        """The review's race: a probe's pre-flight runs inside _PROBE_LOCK
        before any record exists, so a Done-working check that does not take
        that lock can slip a job in beside the pre-flight install."""
        entered = threading.Event()
        release = threading.Event()

        def slow_preflight(repo, path, pkg, serial=""):
            entered.set()
            release.wait(10)
            return install.Preflight(True, "stub1234", "")

        server.probe_preflight = slow_preflight
        results = {}

        def start_probe():
            s, _, _ = self.request("POST", "/api/probes/start",
                                   json.dumps({"repo": "R"}), HTTP)
            results["probe"] = s

        def start_job():
            s, _, _ = self.request("POST", "/api/device/done-working",
                                   "{}", HTTP)
            results["job"] = s

        t1 = threading.Thread(target=start_probe)
        t1.start()
        self.assertTrue(entered.wait(10))
        t2 = threading.Thread(target=start_job)
        t2.start()
        time.sleep(0.5)
        self.assertNotIn("job", results,
                         "the job must not pass while a probe start is "
                         "mid-flight")
        release.set()
        t1.join(10)
        t2.join(10)
        self.assertEqual(results.get("probe"), 202)
        self.assertEqual(results.get("job"), 409)
        self.assertIsNone(install.latest())

    def test_an_exception_mid_job_keeps_the_partial_record(self):
        """The durable record is the point: an abort must not wipe the
        entries the run already wrote."""
        self.patch_device_for()
        self._busy = server.DEFAULT_ORCHESTRATOR.repo_busy_reason
        server.DEFAULT_ORCHESTRATOR.repo_busy_reason = lambda repo: (_ for _ in ()).throw(
            RuntimeError("boom"))
        try:
            s, _, body = self.request("POST", "/api/device/done-working",
                                      "{}", HTTP)
            self.assertEqual(s, 202, body)
            job_id = json.loads(body)["job"]
            rec = install.load(job_id)
            for _ in range(400):
                rec = install.load(job_id)
                if rec.status != "running":
                    break
                time.sleep(0.01)
            self.assertEqual(rec.status, "failed")
            self.assertIn("boom", rec.note)
            self.assertEqual([e.action for e in rec.entries],
                             ["remove-debug", "remove-debug"],
                             "the remove phase's entries must survive")
        finally:
            server.DEFAULT_ORCHESTRATOR.repo_busy_reason = self._busy
            self.unpatch_device_for()


from test_landing import a_repo, green


class LandingServerTest(LiveServerTestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._reverts = landing.REVERTS_DIR
        landing.REVERTS_DIR = self.dir / "reverts"
        self._ann = summaries.ANNOTATIONS_PATH
        summaries.ANNOTATIONS_PATH = self.dir / "annotations.json"
        import fieldnotes
        self._fieldnotes = fieldnotes
        self._fn_dir = fieldnotes.FIELD_NOTES_DIR
        fieldnotes.FIELD_NOTES_DIR = self.dir / "field_notes"
        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps(
            {"apps": {"R": {"path": str(self.repo)}}}), encoding="utf-8")
        self._prove = server.prove_run
        server.prove_run = green

    def tearDown(self):
        import runner
        runner.cleanup_worktree("R", self.repo)
        server.prove_run = self._prove
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        registry.CONFIG_PATH = self._config
        landing.LANDINGS_DIR = self._land
        landing.REVERTS_DIR = self._reverts
        summaries.ANNOTATIONS_PATH = self._ann
        self._fieldnotes.FIELD_NOTES_DIR = self._fn_dir
        server.DEFAULT_CONTEXT.landing.discard("R")

    def pending(self):
        _, _, body = self.request("GET", "/api/pending")
        return json.loads(body)["repos"]

    def test_pending_lists_the_unlanded_commit(self):
        row = self.pending()[0]
        self.assertEqual(row["repo"], "R")
        self.assertEqual(row["base"], "main")
        self.assertEqual(len(row["commits"]), 1)
        self.assertFalse(row["busy"])

    def test_a_failed_landing_without_unlanded_commits_is_not_current(self):
        """A terminal failure whose work branch is gone has nothing to land
        or repair. Exposing it as the repo's current landing makes every
        client invent a Needs You row (the orange dot) for dead work."""
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "branch", "-D", "foreman/work")
        rec = landing.new_record("R", "main", "foreman/work", "abc", [])
        landing.finish(rec, "infra_failed", "emulator: sanity failed")
        row = self.pending()[0]
        self.assertEqual(row["commits"], [])
        self.assertIsNone(row["landing"])
        self.assertFalse(row["repairable"])

    def test_a_landing_for_old_commits_is_not_current_for_new_work(self):
        """A failed landing from an unrelated, already-gone branch must not
        become the current verdict when a new commit appears on foreman/work.
        Otherwise an old emulator message looks like the new commit failed."""
        sha = landing.pending_commits(self.repo)[0]["sha"]
        old = landing.new_record(
            "R", "main", "foreman/work", "abc",
            [{"sha": "0" * 40, "subject": "fix(R): gone", "when": ""}])
        landing.finish(old, "infra_failed", "emulator: old failure")
        row = self.pending()[0]
        self.assertEqual(row["commits"][0]["sha"], sha)
        self.assertIsNone(row["landing"])

        _, _, body = self.request("GET", "/api/overview")
        ov = json.loads(body)
        self.assertFalse(any(n["kind"] == "landing" and n["app"] == "R"
                             for n in ov["needs_you"]))
        self.assertEqual(ov["counts"]["landing_attention"], 0)

    def test_a_landing_for_the_current_commit_is_still_current(self):
        """The overlap check must not hide a real failure for the work that
        is actually on the branch."""
        sha = landing.pending_commits(self.repo)[0]["sha"]
        rec = landing.new_record(
            "R", "main", "foreman/work", "abc",
            [{"sha": sha, "subject": "fix(R): t1", "when": ""}])
        landing.finish(rec, "infra_failed", "emulator: current failure")
        row = self.pending()[0]
        self.assertIsNotNone(row["landing"])
        self.assertEqual(row["landing"]["id"], rec.id)

    def test_the_repo_diff_names_the_commit(self):
        s, _, body = self.request("GET", "/api/repos/R/diff")
        self.assertEqual(s, 200)
        self.assertIn("fix(R): t1", body.decode())

    def test_pending_reports_tainted_from_the_annotations(self):
        """Spec: the card chip reads `tainted` when any unlanded commit has
        an annotation; the note text itself stays in the summary pane."""
        self.assertFalse(self.pending()[0]["tainted"])
        sha = landing.pending_commits(self.repo)[0]["sha"]
        summaries.ANNOTATIONS_PATH.write_text(
            json.dumps({"R:" + sha: "run was tainted by the double-start "
                                     "defect"}),
            encoding="utf-8")
        row = self.pending()[0]
        self.assertEqual(row["repo"], "R")
        self.assertTrue(row["tainted"])

    def test_a_corrupt_annotations_file_does_not_break_pending(self):
        """The chip is a hint; a bad annotations file must not take down the
        Landing cards or the rail's unlanded count."""
        summaries.ANNOTATIONS_PATH.write_text("{not json", encoding="utf-8")
        s, _, body = self.request("GET", "/api/pending")
        self.assertEqual(s, 200, body)
        self.assertFalse(json.loads(body)["repos"][0]["tainted"])

    def test_land_merges_and_records(self):
        s, _, body = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s, 202)
        lid = json.loads(body)["landing"]
        for _ in range(50):
            got = landing.load(lid)
            if got.status in ("passed", "failed"):
                break
            time.sleep(0.1)
        self.assertEqual(got.status, "passed", got.note)
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "main")
        self.assertEqual(git(self.repo, "branch", "--list", "foreman/work"), "")

    def test_land_refuses_a_dirty_tree_by_name(self):
        (self.repo / "X.kt").write_text("uncommitted\n")
        s, _, body = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s, 409)
        self.assertIn("clean", body.decode().lower())

    def test_land_refuses_while_a_batch_is_active(self):
        b = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="running"),))
        batch_mod.save(b)
        s, _, body = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s, 409)
        self.assertIn("active", body.decode().lower())

    def _rec(self, lid, started):
        return landing.Landing(id=lid, repo="R", base="main",
                               from_branch=landing.WORK_BRANCH, pre="a",
                               post="b", commits=(), status="passed", note="",
                               gate=None, started=started, finished=started)

    def test_landings_sort_globally_newest_first_and_skip_malformed(self):
        landing.save(self._rec("R-1", "2026-10-04T00:00:00Z"))
        landing.save(self._rec("R-2", "2026-10-05T00:00:00Z"))
        (landing.LANDINGS_DIR / "bad.json").write_text("{not json",
                                                       encoding="utf-8")
        s, _, body = self.request("GET", "/api/landings")
        self.assertEqual(s, 200)
        ids = [x["id"] for x in json.loads(body)["landings"]]
        self.assertEqual(ids, ["R-2", "R-1"])

    def test_the_diff_of_a_repo_with_no_base_branch_is_404(self):
        repo = self.dir / "N"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "trunk")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n")
        git(repo, "add", "X.kt")
        git(repo, "commit", "-qm", "init")
        registry.CONFIG_PATH.write_text(json.dumps(
            {"apps": {"R": {"path": str(self.repo)},
                      "N": {"path": str(repo)}}}), encoding="utf-8")
        s, _, body = self.request("GET", "/api/repos/N/diff")
        self.assertEqual(s, 404)
        self.assertIn("no base branch", body.decode())

    def test_the_landing_claim_counts_as_busy_and_names_the_second_land(self):
        server.DEFAULT_CONTEXT.landing.add("R")
        try:
            self.assertIn("R", server.DEFAULT_ORCHESTRATOR.busy_repos())
            s, _, body = self.request("POST", "/api/repos/R/land", None, {})
            self.assertEqual(s, 409)
            self.assertIn("already running", body.decode())
        finally:
            server.DEFAULT_CONTEXT.landing.discard("R")

    def test_the_claim_is_released_after_a_landing(self):
        s, _, body = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s, 202)
        lid = json.loads(body)["landing"]
        for _ in range(50):
            if landing.load(lid).status in ("passed", "failed"):
                break
            time.sleep(0.1)
        # finish() saves the terminal record before the thread's finally runs,
        # so give the claim a beat to be discarded.
        for _ in range(50):
            if "R" not in server.DEFAULT_CONTEXT.landing:
                break
            time.sleep(0.1)
        self.assertNotIn("R", server.DEFAULT_CONTEXT.landing)

    def _queue_one_matching_task(self, commit: str) -> None:
        save_queue("R", [Task(id="R:t1", repo="R", rule_id="rule",
                              severity="S2", finding_id="R:t1", summary="s",
                              evidence=(), attempts=1, status="pending")])
        b = batch_mod.new_batch("R", ["R:t1"], "2026-10-05T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="done",
                                proof={"commit": commit}),))
        batch_mod.save(b)

    def test_revert_discards_the_commit_and_rejects_the_task(self):
        sha = landing.pending_commits(self.repo)[0]["sha"]
        self._queue_one_matching_task(sha)
        s, _, body = self.request("POST", "/api/repos/R/revert",
                                  json.dumps({"sha": sha}), HTTP)
        self.assertEqual(s, 200, body)
        rec = json.loads(body)["revert"]
        self.assertEqual(rec["status"], "reverted")
        self.assertEqual(rec["sha"], sha)
        self.assertTrue(rec["revert_sha"])
        row = self.pending()[0]
        shas = [x["sha"] for x in row["commits"]]
        self.assertNotIn(sha, shas)
        self.assertNotIn(rec["revert_sha"], shas,
                         "the revert commit is machinery, not a fix to show "
                         "or offer a Discard for")
        self.assertEqual(row["reverted"], 1)
        self.assertEqual(load_queue("R")[0].status, "rejected")

    def test_a_conflicting_revert_does_not_reject_the_task(self):
        first = landing.pending_commits(self.repo)[0]["sha"]
        (self.repo / "X.kt").write_text("three\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "fix(R): t2")
        self._queue_one_matching_task(first)
        s, _, body = self.request("POST", "/api/repos/R/revert",
                                  json.dumps({"sha": first}), HTTP)
        self.assertEqual(s, 409)
        self.assertIn("conflict", body.decode())
        self.assertEqual(load_queue("R")[0].status, "pending",
                         "a fix still on the branch must not be rejected")
        row = self.pending()[0]
        self.assertIn(first, [x["sha"] for x in row["commits"]])
        self.assertEqual(row["reverted"], 0)

    def test_revert_prefers_an_exact_proof_commit_match(self):
        sha = landing.pending_commits(self.repo)[0]["sha"]
        save_queue("R", [
            Task(id="R:prefix", repo="R", rule_id="rule", severity="S2",
                 finding_id="R:prefix", summary="s", evidence=(),
                 attempts=1, status="pending"),
            Task(id="R:exact", repo="R", rule_id="rule", severity="S2",
                 finding_id="R:exact", summary="s", evidence=(),
                 attempts=1, status="pending"),
        ])
        # The prefix batch is saved first, so the old first-match loop would
        # reject R:prefix and leave the real task pending.
        for task, commit in (("R:prefix", sha[:-1]), ("R:exact", sha)):
            b = batch_mod.new_batch("R", [task], "2026-10-05T00:00:00Z")
            b = dataclasses.replace(b, entries=(
                dataclasses.replace(b.entries[0], status="done",
                                    proof={"commit": commit}),))
            batch_mod.save(b)
            time.sleep(0.001)   # distinct microsecond id from new_batch
        s, _, body = self.request("POST", "/api/repos/R/revert",
                                  json.dumps({"sha": sha}), HTTP)
        self.assertEqual(s, 200, body)
        by_id = {t.id: t.status for t in load_queue("R")}
        self.assertEqual(by_id["R:exact"], "rejected")
        self.assertEqual(by_id["R:prefix"], "pending")

    def test_the_discarded_count_drops_once_the_fixes_are_gone(self):
        import runner
        sha = landing.pending_commits(self.repo)[0]["sha"]
        s, _, body = self.request("POST", "/api/repos/R/revert",
                                  json.dumps({"sha": sha}), HTTP)
        self.assertEqual(s, 200, body)
        self.assertEqual(self.pending()[0]["reverted"], 1)
        # Empty foreman/work the way a landing does: merge, remove worktree, delete.
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "--ff-only", landing.WORK_BRANCH)
        runner.cleanup_worktree("R", self.repo)
        git(self.repo, "branch", "-D", landing.WORK_BRANCH)
        self.assertEqual(self.pending()[0]["reverted"], 0,
                         "a fresh/empty branch must not show old discards")

    def test_revert_refuses_a_busy_repo_with_a_named_409(self):
        sha = landing.pending_commits(self.repo)[0]["sha"]
        server.DEFAULT_CONTEXT.landing.add("R")
        try:
            s, _, body = self.request("POST", "/api/repos/R/revert",
                                      json.dumps({"sha": sha}), HTTP)
        finally:
            server.DEFAULT_CONTEXT.landing.discard("R")
        self.assertEqual(s, 409)
        self.assertIn("R", body.decode())

    def test_revert_refuses_a_sha_that_is_not_a_pending_fix(self):
        s, _, body = self.request("POST", "/api/repos/R/revert",
                                  json.dumps({"sha": "deadbeef"}), HTTP)
        self.assertEqual(s, 409)
        self.assertIn("not a pending fix", body.decode())

    def test_revert_refuses_a_blank_sha(self):
        s, _, _ = self.request("POST", "/api/repos/R/revert",
                               json.dumps({"sha": "  "}), HTTP)
        self.assertEqual(s, 400)

    def test_revert_of_an_unknown_repo_is_404(self):
        s, _, _ = self.request("POST", "/api/repos/Nope/revert",
                               json.dumps({"sha": "deadbeef"}), HTTP)
        self.assertEqual(s, 404)

    def test_startup_landings_survives_a_registry_error(self):
        import contextlib
        import io
        from unittest.mock import patch

        def broken(_path=None):
            raise ValueError("unparseable registry")

        out = io.StringIO()
        with patch.object(registry, "load", broken), \
                contextlib.redirect_stdout(out):
            self.assertEqual(server.startup_landings(), 0)
        self.assertIn("foreman: cannot reconcile landings:",
                      out.getvalue())

    def test_a_thread_start_failure_releases_the_claim_and_is_503(self):
        from unittest.mock import patch

        real_thread = server.threading.Thread

        def fake_thread(*args, **kwargs):
            # The HTTP server itself spawns a thread per request; only the
            # landing thread may fail to start.
            if kwargs.get("target") is server._land_bg:
                raise RuntimeError("no threads")
            return real_thread(*args, **kwargs)

        with patch.object(server.threading, "Thread", fake_thread):
            s, _, body = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s, 503)
        self.assertIn("could not start the landing", body.decode())
        self.assertNotIn("R", server.DEFAULT_CONTEXT.landing)
        first = landing.latest_for("R")
        self.assertIsNotNone(first)
        self.assertEqual(first.status, "failed",
                         "a record for a thread that never ran is not left running")
        s2, _, body2 = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s2, 202, body2)
        lid = json.loads(body2)["landing"]
        for _ in range(50):
            if landing.load(lid).status in ("passed", "failed"):
                break
            time.sleep(0.1)

    def test_a_landing_that_raises_before_its_guard_is_recorded_failed(self):
        from unittest.mock import patch

        def boom(*args, **kwargs):
            raise landing.Refusal("boom")

        with patch.object(server.landing, "land", boom):
            s, _, body = self.request("POST", "/api/repos/R/land", None, {})
            self.assertEqual(s, 202)
            lid = json.loads(body)["landing"]
            got = None
            for _ in range(50):
                got = landing.load(lid)
                # The record turns terminal just before _land_bg's finally
                # releases the claim. This test asserts the release, so wait
                # for it explicitly instead of racing the background thread.
                if (got.status in ("passed", "failed")
                        and "R" not in server.DEFAULT_CONTEXT.landing):
                    break
                time.sleep(0.1)
        self.assertEqual(got.status, "failed")
        self.assertIn("Refusal", got.note)
        self.assertIn("boom", got.note)
        self.assertNotIn("R", server.DEFAULT_CONTEXT.landing)


from test_repair import GATE


class RepairServerTest(LiveServerTestCase):
    """The Landing page's Fix button against the real request handler.

    POST /api/repos/{repo}/repair starts exactly one repair session from the
    latest failed landing; the session is rooted in the app repo and commits
    on foreman/work. The repair claims the repo, parks and answers like every
    other session, and rides the Landing payload as the card's fix state.
    """

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._reverts = landing.REVERTS_DIR
        landing.REVERTS_DIR = self.dir / "reverts"
        self._repair = repair.REPAIR_DIR
        repair.REPAIR_DIR = self.dir / "repairs"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps(
            {"max_concurrent": 2, "apps": {"R": {"path": str(self.repo)}}}),
            encoding="utf-8")
        self._prove = server.prove_run
        server.prove_run = green
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        import runner
        runner.cleanup_worktree("R", self.repo)
        server.prove_run = self._prove
        server.client = self._client
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        registry.CONFIG_PATH = self._config
        landing.LANDINGS_DIR = self._land
        landing.REVERTS_DIR = self._reverts
        repair.REPAIR_DIR = self._repair
        probe.PROBES_DIR = self._probes
        server.DEFAULT_CONTEXT.landing.discard("R")

    def failed_landing(self, note="gate: :app:testDebugUnitTest failed (exit 1)",
                       status="failed", gate=GATE,
                       lid="R-20261017T120000000001Z"):
        rec = landing.Landing(
            id=lid, repo="R", base="main", from_branch=landing.WORK_BRANCH,
            pre="deadbeef", post="",
            commits=tuple(landing.pending_commits(self.repo)),
            status=status, note=note, gate=gate,
            started="2026-10-17T00:00:00Z", finished="2026-10-17T00:01:00Z")
        landing.save(rec)
        return rec

    def pending(self):
        _, _, body = self.request("GET", "/api/pending")
        return json.loads(body)["repos"]

    def start_repair(self):
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 202, body)
        return repair.load(json.loads(body)["repair"])

    def test_repair_starts_a_session_with_the_failure_in_the_brief(self):
        import runner
        self.failed_landing()
        r = self.start_repair()
        wt = runner.worktree_path("R")
        self.assertEqual(r.status, "running")
        self.assertEqual(r.landing, "R-20261017T120000000001Z")
        brief = self.fake.prompts(r.session_id)[0]
        self.assertIn(str(wt), brief)
        self.assertIn("gate: :app:testDebugUnitTest failed (exit 1)", brief)
        self.assertIn(
            "BrowseFlowTest > theSavedBookmarkIsVisibleOnTheBookmarksScreen "
            "FAILED", brief)
        session = self.fake.state.sessions[r.session_id]
        self.assertEqual(session["directory"], str(wt))
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")

    def test_repair_refuses_without_a_repairable_failed_landing(self):
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("no repairable failed landing", body.decode())
        self.failed_landing(status="passed", note="", gate={
            "passed": True, "reason": "both invocations green", "runs": []})
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("no repairable failed landing", body.decode())

    def test_repair_refuses_an_interrupted_failure(self):
        self.failed_landing(
            note="interrupted: the server restarted while this ran", gate=None)
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("no repairable failed landing", body.decode())

    def test_repair_refuses_a_dirty_tree(self):
        self.failed_landing()
        (self.repo / "X.kt").write_text("dirty\n")
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("clean", body.decode().lower())

    def test_repair_refuses_while_a_landing_holds_the_repo(self):
        self.failed_landing()
        server.DEFAULT_CONTEXT.landing.add("R")
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("a run is active for this repo", body.decode())

    def test_a_second_repair_is_refused_by_name(self):
        self.failed_landing()
        r = self.start_repair()
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("a repair is already running", body.decode())
        self.assertEqual(len(self.fake.sessions()), 1,
                         "the refusal must start no second session")

    def test_a_repair_keeps_the_repo_busy(self):
        self.failed_landing()
        self.start_repair()
        self.assertTrue(self.pending()[0]["busy"])
        s, _, body = self.request("POST", "/api/repos/R/land", None, {})
        self.assertEqual(s, 409)
        self.assertIn("a run is active for this repo", body.decode())

    def test_an_active_probe_marks_repo_busy_and_names_probe_in_409(self):
        self.failed_landing()
        probe.save(probe.Probe(
            id="R-20261129T000000Z", app="R", session_id="ses_probe",
            status="running", note="", question=None,
            started="2026-11-29T00:00:00Z", bundle="probe-R-1",
        ))
        row = self.pending()[0]
        self.assertTrue(row["busy"])
        self.assertEqual(row["busy_reason"], "a probe is active for this repo")
        s, _, body = self.request("POST", "/api/repos/R/repair", None, {})
        self.assertEqual(s, 409)
        self.assertIn("a probe is active for this repo", body.decode())
        s, _, body = self.request("POST", "/api/repos/R/discard-branch", None, {})
        self.assertEqual(s, 409)
        self.assertIn("a probe is active for this repo", body.decode())

    def test_pending_carries_the_repair_and_repairable(self):
        self.failed_landing()
        row = self.pending()[0]
        self.assertTrue(row["repairable"])
        self.assertIsNone(row["repair"])
        r = self.start_repair()
        row = self.pending()[0]
        self.assertEqual(row["repair"]["id"], r.id)
        self.assertEqual(row["repair"]["status"], "running")

    def test_pending_gate_prefers_the_failed_landings_gate(self):
        """The chip must tell the truth about the failure the Fix button
        fixes: the failed landing's own gate outranks an older batch gate."""
        b = batch_mod.new_batch("R", ["R:t1"], "2026-10-17T00:00:00Z")
        batch_mod.save(dataclasses.replace(
            b, gate={"passed": True, "reason": "both invocations green",
                     "runs": []}))
        self.assertTrue(self.pending()[0]["last_gate"]["passed"])
        self.failed_landing()
        got = self.pending()[0]["last_gate"]
        self.assertFalse(got["passed"])
        self.assertEqual(got["reason"],
                         ":app:testDebugUnitTest failed (exit 1)")

    def test_a_parked_repair_answers_in_place(self):
        self.failed_landing()
        r = self.start_repair()
        self.fake.ask(r.session_id, "Which behaviour is right?")
        parked = repair.poll(repair.load(r.id), server.client())
        self.assertEqual(parked.status, "parked")
        s, _, body = self.request("GET", "/api/repairs/" + r.id + "/live")
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        self.assertEqual(d["session_id"], r.session_id)
        self.assertEqual(d["waiting"]["kind"], "question")
        form_id = d["waiting"]["form_id"]
        s, _, body = self.request(
            "POST", "/api/repairs/" + r.id + "/answer",
            json.dumps({"form_id": form_id, "answer": {"q0": "Alpha"}}), HTTP)
        self.assertEqual(s, 200, body)
        self.assertEqual(self.fake.form_answers(r.session_id),
                         [{"id": form_id, "answer": {"q0": "Alpha"}}])
        self.assertIsNone(repair.load(r.id).question)

    def test_a_stale_form_id_is_refused(self):
        self.failed_landing()
        r = self.start_repair()
        self.fake.ask(r.session_id, "Which behaviour is right?")
        repair.poll(repair.load(r.id), server.client())
        s, _, body = self.request(
            "POST", "/api/repairs/" + r.id + "/answer",
            json.dumps({"form_id": "frm_stale", "answer": {"q0": "Alpha"}}),
            HTTP)
        self.assertEqual(s, 409)
        self.assertIn("the question changed", body.decode())
        self.assertEqual(self.fake.form_answers(r.session_id), [])

    def test_live_for_an_unknown_repair_is_404(self):
        s, _, body = self.request("GET", "/api/repairs/nope/live")
        self.assertEqual(s, 404)
        self.assertIn("no such repair", body.decode())

    def test_a_parked_repair_reaches_needs_you_and_the_cap(self):
        self.failed_landing()
        r = self.start_repair()
        self.fake.ask(r.session_id, "Which behaviour is right?")
        repair.poll(repair.load(r.id), server.client())
        _, _, body = self.request("GET", "/api/overview")
        d = json.loads(body)
        self.assertEqual(d["counts"]["repairs_active"], 1)
        self.assertIn("repair", [n["kind"] for n in d["needs_you"]])
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.session_count(), 1,
                         "a repair takes a session slot")


class LandingStartupRecoveryTest(unittest.TestCase):
    """A stale landing is repaired even when the OpenCode service is down."""

    def test_serve_repairs_landings_with_the_service_down(self):
        import contextlib
        import io
        from unittest.mock import patch

        class FakeThread:
            def __init__(self, target=None, daemon=None):
                pass

            def start(self):
                pass

        class FakeServer:
            def __init__(self, addr, handler):
                pass

            def serve_forever(self):
                pass

        calls = []
        with patch.object(server, "ensure_service", lambda: False), \
                patch.object(server.landing, "reconcile_interrupted",
                             lambda path_for: calls.append(path_for) or 0), \
                patch.object(server, "startup_reconcile", lambda c: 0), \
                patch.object(server, "safe_client", lambda: None), \
                patch.object(server, "ThreadingHTTPServer", FakeServer), \
                patch.object(server.threading, "Thread", FakeThread), \
                contextlib.redirect_stdout(io.StringIO()):
            server.serve()
        self.assertEqual(len(calls), 1,
                         "landing recovery must not depend on the service")


class AutoLandServerAndStaticTest(LiveServerTestCase):
    """Project 1: 4-tier auto-land scheduler, field-notes/undo/discard-branch
    routes, overview/needs-you integration, and Shipped & Landing static UI."""

    def setUp(self):
        import autoland_review
        import emu_gate
        import fieldnotes

        self.autoland_review = autoland_review
        self.emu_gate = emu_gate
        self.fieldnotes = fieldnotes

        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._proposals = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._repairs = repair.REPAIR_DIR
        repair.REPAIR_DIR = self.dir / "repairs"
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._rev = landing.REVERTS_DIR
        landing.REVERTS_DIR = self.dir / "reverts"
        self._fn_dir = fieldnotes.FIELD_NOTES_DIR
        fieldnotes.FIELD_NOTES_DIR = self.dir / "field_notes"
        self._rev_dir = autoland_review.REVIEWS_DIR
        autoland_review.REVIEWS_DIR = self.dir / "reviews"
        self._inst_dir = install.INSTALLS_DIR
        install.INSTALLS_DIR = self.dir / "installs"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"

        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps({
            "auto_land": True,
            "apps": {"R": {"path": str(self.repo), "package": "com.crowleysimon.r"}},
        }), encoding="utf-8")

        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        self._prove = server.prove_run
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))
        server.prove_run = green
        server.DEFAULT_CONTEXT.pending_cache.update(at=0.0, value=0)

    def tearDown(self):
        server.client = self._client
        server.prove_run = self._prove
        self.fake.stop()
        drain_prove_queue()
        server.DEFAULT_CONTEXT.landing.discard("R")
        server.DEFAULT_CONTEXT.autoland_waiting.discard("R")
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        proposals.PROPOSALS_DIR = self._proposals
        probe.PROBES_DIR = self._probes
        critique.CRITIQUE_DIR = self._crit
        repair.REPAIR_DIR = self._repairs
        landing.LANDINGS_DIR = self._land
        landing.REVERTS_DIR = self._rev
        self.fieldnotes.FIELD_NOTES_DIR = self._fn_dir
        self.autoland_review.REVIEWS_DIR = self._rev_dir
        install.INSTALLS_DIR = self._inst_dir
        registry.CONFIG_PATH = self._config
        server.DEFAULT_CONTEXT.pending_cache.update(at=0.0, value=0)

    def test_tick_enqueues_autoland_and_noop_repair_marks_exhausted(self):
        from unittest.mock import patch
        import checker

        pass_emu = lambda **kw: self.emu_gate.EmuOutcome(
            "passed", "autoland-R-1", checker.CheckReport(True, (), 1), "1 screen ok"
        )
        pass_rev = lambda **kw: self.autoland_review.ReviewOutcome(
            "pass", (), "", "Shipped fix", "Fixed X.", ("Check X on device",), "Shipped fix", "rev-1"
        )
        with patch.object(server.landing.emu_gate, "run_emu_gate", pass_emu), \
                patch.object(server.landing.autoland_review, "run_review", pass_rev):
            server.tick()
            # Drain queued autoland job synchronously
            while not server.DEFAULT_CONTEXT.prove_queue.empty():
                key, job, _ = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
                server.DEFAULT_CONTEXT.prove_queued.discard(key)
                job(server.safe_client())

        latest = landing.latest_for("R")
        self.assertIsNotNone(latest)
        self.assertEqual(latest.status, "passed", latest.note)
        self.assertEqual(latest.mode, "auto")
        s, _, body = self.request("GET", "/api/field-notes")
        self.assertEqual(s, 200, body)
        fn_data = json.loads(body)
        self.assertEqual(len(fn_data["unsynced"]), 1)
        self.assertEqual(fn_data["unsynced"][0]["headline"], "Shipped fix")

        # Now test Review Focus #4: a failed autoland whose finished repair did NOT advance work_tip
        repo2 = a_repo(self.dir / "sub")
        registry.CONFIG_PATH.write_text(json.dumps({
            "auto_land": True,
            "apps": {"R": {"path": str(repo2), "package": "com.crowleysimon.r"}},
        }), encoding="utf-8")
        tip = landing.ref_sha(repo2, landing.WORK_BRANCH, short=True)
        commits = landing.active_pending_commits("R", repo2)
        lineage = landing.lineage_for(commits)
        failed_rec = landing.new_record(
            "R", "main", landing.WORK_BRANCH, landing.ref_sha(repo2, "main"),
            commits, mode="auto", lineage_id=lineage, work_tip=tip,
        )
        failed_rec = landing.finish(failed_rec, "failed", "gate: red", tier="gate")
        rep = repair.Repair(
            id="R-noop-rep", repo="R", session_id="ses_noop", status="done",
            note="session finished", question=None, started="2026-11-26T09:00:00Z",
            landing=failed_rec.id, lineage_id=lineage,
        )
        repair.save(rep)
        server.tick()
        reloaded = landing.load(failed_rec.id)
        self.assertEqual(reloaded.status, "exhausted",
                         "a finished repair that left work_tip unchanged must mark exhausted instead of looping")

    def test_approve_significant_retry_autoland_discard_branch_undo_and_sync_routes(self):
        from unittest.mock import patch
        import checker

        sha = landing.pending_commits(self.repo)[0]["sha"]
        save_queue("R", [Task(id="R:t1", repo="R", rule_id="rule", severity="S2",
                              finding_id="R:t1", summary="s", evidence=(),
                              attempts=1, status="done")])
        b = batch_mod.new_batch("R", ["R:t1"], "2026-11-26T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="done", proof={"commit": sha}),))
        batch_mod.save(b)

        # Hold branch first via manifest permission
        manifest = self.repo / "app" / "src" / "main" / "AndroidManifest.xml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text('<manifest><uses-permission android:name="android.permission.INTERNET"/></manifest>\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "feat: perm")

        held = landing.autoland(
            "R", self.repo, green, release_pkg="com.crowleysimon.r",
            client=None, model=None, clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(held.status, "held")

        # Overview surfaces landing_attention and kind="landing" in needs_you
        _, _, ov_body = self.request("GET", "/api/overview")
        ov = json.loads(ov_body)
        self.assertEqual(ov["counts"]["landing_attention"], 1)
        self.assertTrue(any(n["kind"] == "landing" and n["app"] == "R" for n in ov["needs_you"]))

        # Approve & Land runs 4-tier gate bypassing the significance hold
        pass_emu = lambda **kw: self.emu_gate.EmuOutcome(
            "passed", "autoland-R-2", checker.CheckReport(True, (), 1), "ok"
        )
        pass_rev = lambda **kw: self.autoland_review.ReviewOutcome(
            "significant", (), "perm added", "Perm update", "Added internet.", ("Check network",), "ok", "rev-2"
        )
        with patch.object(server.landing.emu_gate, "run_emu_gate", pass_emu), \
                patch.object(server.landing.autoland_review, "run_review", pass_rev):
            s, _, lbody = self.request(
                "POST", "/api/repos/R/land", json.dumps({"approve_significant": True}), HTTP
            )
            self.assertEqual(s, 202, lbody)
            while not server.DEFAULT_CONTEXT.prove_queue.empty():
                key, job, _ = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
                server.DEFAULT_CONTEXT.prove_queued.discard(key)
                job(server.safe_client())

        passed = landing.latest_for("R")
        self.assertEqual(passed.status, "passed", passed.note)

        # Mark synced route moves field note to synced
        s_sync, _, _ = self.request("POST", "/api/field-notes/sync", json.dumps({"repo": "R"}), HTTP)
        self.assertEqual(s_sync, 200)
        _, _, fn_body = self.request("GET", "/api/field-notes")
        fn_after = json.loads(fn_body)
        self.assertEqual(fn_after["unsynced"], [])
        self.assertEqual(len(fn_after["synced"]), 1)

        # Undo landing reverts on main and marks batch task blocked
        s_undo, _, undo_body = self.request("POST", f"/api/landings/{passed.id}/undo", "{}", HTTP)
        self.assertEqual(s_undo, 200, undo_body)
        self.assertEqual(load_queue("R")[0].status, "blocked")

        # Discard-branch route deletes foreman/work and rejects active tasks
        git(self.repo, "checkout", "-q", "-b", landing.WORK_BRANCH)
        (self.repo / "Z.kt").write_text("discard me\n")
        git(self.repo, "add", "Z.kt")
        git(self.repo, "commit", "-qm", "feat: z")
        z_sha = landing.pending_commits(self.repo)[0]["sha"]
        save_queue("R", [Task(id="R:tz", repo="R", rule_id="rule", severity="S2",
                              finding_id="R:tz", summary="z", evidence=(),
                              attempts=1, status="done")])
        bz = batch_mod.new_batch("R", ["R:tz"], "2026-11-26T01:00:00Z")
        bz = dataclasses.replace(bz, entries=(
            dataclasses.replace(bz.entries[0], status="done", proof={"commit": z_sha}),))
        batch_mod.save(bz)

        s_disc, _, disc_body = self.request("POST", "/api/repos/R/discard-branch", "{}", HTTP)
        self.assertEqual(s_disc, 200, disc_body)
        self.assertEqual(git(self.repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertEqual(load_queue("R")[0].status, "rejected")

    def test_shipped_landing_rail_and_needs_static_contracts(self):
        _, _, idx_b = self.request("GET", "/")
        idx = idx_b.decode()
        self.assertIn('id="field-notes"', idx)

        _, _, ljs_b = self.request("GET", "/static/js/landing.js")
        ljs = ljs_b.decode()
        for token in (
            "/api/field-notes",
            "Approve & Land",
            "Retry auto-land",
            "Force land",
            "Discard branch",
            "Mark synced",
            "Undo landing",
            "/discard-branch",
            "/undo",
            "n.id",
            "n.bundle_id",
            "all: true",
        ):
            self.assertIn(token, ljs)
        self.assertNotIn("n.landing_id", ljs)

        _, _, rjs_b = self.request("GET", "/static/js/rail.js")
        rjs = rjs_b.decode()
        self.assertIn("landing_attention", rjs)
        self.assertIn("field_notes_unsynced", rjs)

        _, _, njs_b = self.request("GET", "/static/js/needs.js")
        njs = njs_b.decode()
        self.assertIn('"landing"', njs)

    def test_autoland_when_service_down_does_not_wedge_repo_and_plan_task_subject_links(self):
        from unittest.mock import patch

        # 1. Service goes down right before _prove_loop pops queued autoland job -> finishes infra_failed, frees repo
        server.tick()
        self.assertIn("R", server.DEFAULT_CONTEXT.autoland_waiting)
        with patch.object(server, "safe_client", lambda: None):
            while not server.DEFAULT_CONTEXT.prove_queue.empty():
                key, job, needs_service = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
                server.DEFAULT_CONTEXT.prove_queued.discard(key)
                self.assertFalse(needs_service, "autoland must not be dropped by _prove_loop when safe_client is None")
                job(None)
        self.assertNotIn("R", server.DEFAULT_CONTEXT.autoland_waiting)
        self.assertNotIn("R", server.DEFAULT_CONTEXT.landing)
        latest = landing.latest_for("R")
        self.assertEqual(latest.status, "infra_failed")

        # 2. Interrupted landing transitions to infra_failed (not exhausted) on _auto_land_tick
        interrupted = landing.finish(latest, "failed", "interrupted: the server restarted while this ran")
        server.tick()
        self.assertEqual(landing.load(interrupted.id).status, "infra_failed")

        # 3. Plan task with proof=None matches via commit subject fix(R): <task_id>
        repo_plan = a_repo(self.dir / "plan_sub", subject="fix(R): R:plan-1")
        save_queue("R", [Task(id="R:plan-1", repo="R", rule_id="plan-task", severity="S3",
                              finding_id="R:plan-1", summary="Add keypad shortcut", evidence=(),
                              attempts=1, status="done")])
        bp = batch_mod.new_batch("R", ["R:plan-1"], "2026-11-26T02:00:00Z")
        bp = dataclasses.replace(bp, entries=(
            dataclasses.replace(bp.entries[0], status="done", proof=None),))
        batch_mod.save(bp)
        commits_p = landing.active_pending_commits("R", repo_plan)
        t_sum, t_spec = server.DEFAULT_ORCHESTRATOR.task_context_for_commits("R", commits_p)
        self.assertTrue(any("Add keypad shortcut" in s for s in t_sum))
        self.assertTrue(any("Add keypad shortcut" in s for s in t_spec))


class AutoAnswerServerAndStaticTest(LiveServerTestCase):
    """Project 2: server tick auto-answer orchestration, Needs You suppression
    & escalation hints, /api/auto-answers, and FieldNote.decisions wiring."""

    def setUp(self):
        import auto_answer
        import autoland_review
        import emu_gate
        import fieldnotes

        self.auto_answer = auto_answer
        self.autoland_review = autoland_review
        self.emu_gate = emu_gate
        self.fieldnotes = fieldnotes

        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._proposals = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._repairs = repair.REPAIR_DIR
        repair.REPAIR_DIR = self.dir / "repairs"
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._rev = landing.REVERTS_DIR
        landing.REVERTS_DIR = self.dir / "reverts"
        self._fn_dir = fieldnotes.FIELD_NOTES_DIR
        fieldnotes.FIELD_NOTES_DIR = self.dir / "field_notes"
        self._rev_dir = autoland_review.REVIEWS_DIR
        autoland_review.REVIEWS_DIR = self.dir / "reviews"
        self._aa_dir = auto_answer.AUTO_ANSWERS_DIR
        auto_answer.AUTO_ANSWERS_DIR = self.dir / "auto_answers"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"

        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps({
            "auto_land": True,
            "auto_answer": True,
            "apps": {"R": {"path": str(self.repo), "package": "com.crowleysimon.r"}},
        }), encoding="utf-8")

        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        self._prove = server.prove_run
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))
        server.prove_run = green
        server.DEFAULT_CONTEXT.pending_cache.update(at=0.0, value=0)

    def tearDown(self):
        server.client = self._client
        server.prove_run = self._prove
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        proposals.PROPOSALS_DIR = self._proposals
        probe.PROBES_DIR = self._probes
        critique.CRITIQUE_DIR = self._crit
        repair.REPAIR_DIR = self._repairs
        landing.LANDINGS_DIR = self._land
        landing.REVERTS_DIR = self._rev
        self.fieldnotes.FIELD_NOTES_DIR = self._fn_dir
        self.autoland_review.REVIEWS_DIR = self._rev_dir
        self.auto_answer.AUTO_ANSWERS_DIR = self._aa_dir
        registry.CONFIG_PATH = self._config
        server.DEFAULT_CONTEXT.pending_cache.update(at=0.0, value=0)

    def test_needs_you_hides_resolving_surfaces_escalated_with_live_hint_and_never_auto_answers_perms(self):
        c = server.client()
        sid_q = c.create_session(self.repo, "q")
        sid_p = c.create_session(self.repo, "p")
        self.fake.ask(sid_q, "Change Call key?", [
            {"key": "choice", "title": "Choice", "options": [{"value": "yes", "label": "Yes"}]},
        ])
        b = batch_mod.new_batch("R", ["R:tq", "R:tp"], "2026-11-26T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="parked", session_id=sid_q,
                                question={"kind": "question", "form_id": "frm_1", "title": "Change Call key?", "fields": []}),
            dataclasses.replace(b.entries[1], status="parked", session_id=sid_p,
                                question={"kind": "permission", "request_id": "perm_1", "title": "permission: shell", "fields": []}),
        ))
        batch_mod.save(b)

        # While resolving, R:tq is hidden from needs_you, while permission R:tp stays visible
        resolving = self.auto_answer.AutoAnswerRecord(
            id="R-aa-1", repo="R", source_kind="batch", source_id=b.id, task_id="R:tq",
            lineage_id="", session_id=sid_q, form_id="frm_1", question_title="Change Call key?",
            status="resolving", significance="", proposer_answer={}, proposer_reasoning="",
            verifier_verdict="", verifier_reason="", summary="", started="2026-11-26T00:01:00Z",
        )
        self.auto_answer.save(resolving)
        _, _, ov_body = self.request("GET", "/api/overview")
        ov = json.loads(ov_body)
        tasks_needing = [n["task"] for n in ov["needs_you"] if n["kind"] == "batch"]
        self.assertNotIn("R:tq", tasks_needing)
        self.assertIn("R:tp", tasks_needing)

        # Once escalated, R:tq surfaces in needs_you and /live includes waiting.auto_answer
        escalated = dataclasses.replace(
            resolving, status="escalated", significance="significant",
            proposer_answer={"choice": "yes"}, proposer_reasoning="Changes hardware Call key.",
            verifier_verdict="escalate", verifier_reason="Hardware key role change requires operator.",
            finished="2026-11-26T00:01:20Z",
        )
        self.auto_answer.save(escalated)
        _, _, ov_body2 = self.request("GET", "/api/overview")
        ov2 = json.loads(ov_body2)
        self.assertIn("R:tq", [n["task"] for n in ov2["needs_you"] if n["kind"] == "batch"])

        s_live, _, live_body = self.request("GET", f"/api/batches/{b.id}/entries/R%3Atq/live")
        self.assertEqual(s_live, 200, live_body)
        live = json.loads(live_body)
        self.assertEqual(live["waiting"]["auto_answer"]["status"], "escalated")
        self.assertIn("Hardware key", live["waiting"]["auto_answer"]["verifier_reason"])

        s_aa, _, aa_body = self.request("GET", "/api/auto-answers")
        self.assertEqual(s_aa, 200, aa_body)
        self.assertEqual(len(json.loads(aa_body)["records"]), 1)

    def test_autoland_attaches_answered_decisions_to_field_note_and_static_ui_pins(self):
        from unittest.mock import patch
        import checker

        sha = landing.pending_commits(self.repo)[0]["sha"]
        save_queue("R", [Task(id="R:t1", repo="R", rule_id="rule", severity="S2",
                              finding_id="R:t1", summary="s", evidence=(),
                              attempts=1, status="done")])
        b = batch_mod.new_batch("R", ["R:t1"], "2026-11-26T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="done", proof={"commit": sha}),))
        batch_mod.save(b)
        self.auto_answer.save(self.auto_answer.AutoAnswerRecord(
            id="R-aa-dec", repo="R", source_kind="batch", source_id=b.id, task_id="R:t1",
            lineage_id="", session_id="ses_1", form_id="f1", question_title="Helper file?",
            status="answered", significance="routine", proposer_answer={"loc": "same"},
            proposer_reasoning="Single caller.", verifier_verdict="approve",
            verifier_reason="Routine.", summary="Kept helper in same file",
            started="2026-11-26T00:00:10Z", finished="2026-11-26T00:00:20Z",
        ))
        pass_emu = lambda **kw: self.emu_gate.EmuOutcome(
            "passed", "autoland-R-aa", checker.CheckReport(True, (), 1), "ok"
        )
        pass_rev = lambda **kw: self.autoland_review.ReviewOutcome(
            "pass", (), "", "Shipped", "Done.", ("Check handset",), "Shipped", "rev-aa"
        )
        with patch.object(server.landing.emu_gate, "run_emu_gate", pass_emu), \
                patch.object(server.landing.autoland_review, "run_review", pass_rev):
            server.tick()
            while not server.DEFAULT_CONTEXT.prove_queue.empty():
                key, job, _ = server.DEFAULT_CONTEXT.prove_queue.get_nowait()
                server.DEFAULT_CONTEXT.prove_queued.discard(key)
                job(server.safe_client())

        _, _, fn_body = self.request("GET", "/api/field-notes")
        fn_data = json.loads(fn_body)
        self.assertEqual(len(fn_data["unsynced"]), 1)
        decs = fn_data["unsynced"][0]["decisions"]
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["summary"], "Kept helper in same file")

        # Static pins for Needs You escalation hint and Landing decision label
        _, _, njs_b = self.request("GET", "/static/js/needs.js")
        njs = njs_b.decode()
        self.assertIn("w.auto_answer", njs)
        self.assertIn("aa-hint", njs)
        self.assertNotIn("showPage", njs)

        _, _, ljs_b = self.request("GET", "/static/js/landing.js")
        self.assertIn("Decided:", ljs_b.decode())

        _, _, css_b = self.request("GET", "/static/style.css")
        self.assertIn(".aa-hint", css_b.decode())

    def test_auto_answer_tick_spawns_dedupes_skips_perms_and_manual_land_keeps_repair_decisions(self):
        from unittest.mock import patch

        c = server.client()
        sid_b = c.create_session(self.repo, "batch_q")
        sid_r = c.create_session(self.repo, "repair_q")
        self.fake.ask(sid_b, "Where to put helper?", [{"key": "loc", "title": "Loc"}])
        self.fake.ask(sid_r, "Keep existing test?", [{"key": "ans", "title": "Ans"}])

        b = batch_mod.new_batch("R", ["R:t_tick"], "2026-11-26T00:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="parked", session_id=sid_b,
                                question={"kind": "question", "title": "Where to put helper?", "fields": []}),
        ))
        batch_mod.save(b)

        commits = landing.active_pending_commits("R", self.repo)
        lineage = landing.lineage_for(commits)
        rep = repair.Repair(
            id="R-rep-aa", repo="R", session_id=sid_r, status="parked",
            note="", question={"kind": "question", "title": "Keep existing test?", "fields": []},
            started="2026-11-26T00:00:05Z", landing="R-L1", lineage_id=lineage,
        )
        repair.save(rep)

        spawned = []

        def fake_resolve(**kw):
            spawned.append((kw["source_kind"], kw["session_id"], kw["form_id"]))
            return self.auto_answer.AutoAnswerRecord(
                id=f"R-done-{len(spawned)}", repo="R", source_kind=kw["source_kind"],
                source_id=kw["source_id"], task_id=kw["task_id"], lineage_id=kw["lineage_id"],
                session_id=kw["session_id"], form_id=kw["form_id"], question_title="q",
                status="answered", significance="routine", proposer_answer={"a": "b"},
                proposer_reasoning="Routine.", verifier_verdict="approve",
                verifier_reason="Ok.", summary=f"Resolved {kw['source_kind']}",
                started="2026-11-26T00:00:10Z", finished="2026-11-26T00:00:11Z",
            )

        def fake_save_and_resolve(**kw):
            rec = fake_resolve(**kw)
            self.auto_answer.save(rec)
            return rec

        with patch.object(server.auto_answer, "resolve_question", side_effect=fake_save_and_resolve):
            n1 = server.DEFAULT_ORCHESTRATOR.auto_answer_tick(c)
            self.assertEqual(n1, 2)
            # Wait briefly for daemon threads to complete
            for _ in range(100):
                if len(spawned) == 2 and not server.DEFAULT_CONTEXT.auto_answer_active:
                    break
                time.sleep(0.01)
            self.assertEqual(len(spawned), 2)
            # Second tick must not re-spawn already-resolved forms
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_answer_tick(c), 0)

        # Manual land via _land_bg must include repair auto-answer decisions via computed lineage_id
        rec_man = landing.new_record(
            "R", "main", landing.WORK_BRANCH, landing.ref_sha(self.repo, "main"), commits
        )
        server.DEFAULT_CONTEXT.landing.add("R")
        server._land_bg(rec_man)
        fn = self.fieldnotes.load(rec_man.id)
        self.assertTrue(any(d.get("summary") == "Resolved repair" for d in fn.decisions), fn.decisions)


class AutopilotServerAndStaticTest(LiveServerTestCase):
    """Project 3: /api/autopilot routes, priority bug-fix auto-dispatch,
    scheduled budget, idle emulator-only hunting/critique, and Budget UI."""

    def setUp(self):
        import autopilot
        import budget

        self.autopilot = autopilot
        self.budget = budget
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._proposals = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        self._ap_state = autopilot.AUTOPILOT_STATE_PATH
        autopilot.AUTOPILOT_STATE_PATH = self.dir / "autopilot_state.json"
        self._b_runs = budget.RUNS_DIR
        budget.RUNS_DIR = self.dir / "budget_runs"
        self._b_dig = budget.BUDGET_DIR
        budget.BUDGET_DIR = self.dir / "digests"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"

        self.repo = a_repo(self.dir)
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "R": {
                    "path": str(self.repo),
                    "package": "com.crowleysimon.r",
                    "serial": "PHYSICAL-HANDSET-999",
                },
            },
        }), encoding="utf-8")

        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        server.DEFAULT_CONTEXT.hunt_starting.clear()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir
        proposals.PROPOSALS_DIR = self._proposals
        probe.PROBES_DIR = self._probes
        critique.CRITIQUE_DIR = self._crit
        landing.LANDINGS_DIR = self._land
        appstate.RUNS_DIR = self._runs
        self.autopilot.AUTOPILOT_STATE_PATH = self._ap_state
        self.budget.RUNS_DIR = self._b_runs
        self.budget.BUDGET_DIR = self._b_dig
        registry.CONFIG_PATH = self._config

    def test_autopilot_get_and_post_routes_validate_and_persist(self):
        s, _, body = self.request("GET", "/api/autopilot")
        self.assertEqual(s, 200, body)
        data = json.loads(body)
        self.assertFalse(data["config"]["enabled"])
        self.assertFalse(data["allowed"])
        self.assertEqual(data["reason"], "disabled")

        s2, _, body2 = self.request(
            "POST", "/api/autopilot",
            json.dumps({"enabled": True, "off_peak_only": False, "user_reserve_pct": 35}),
            HTTP,
        )
        self.assertEqual(s2, 200, body2)
        d2 = json.loads(body2)
        self.assertTrue(d2["config"]["enabled"])
        self.assertEqual(d2["config"]["user_reserve_pct"], 35.0)

        s_bad, _, _ = self.request(
            "POST", "/api/autopilot", json.dumps({"enabled": "nope"}), HTTP
        )
        self.assertEqual(s_bad, 400)

    def test_autopilot_dispatches_bugs_runs_budget_and_hunts_only_on_emulator(self):
        from unittest.mock import patch
        import emulator

        save_queue("R", [Task(
            id="R:bug1", repo="R", rule_id="s1-rule", severity="S1",
            finding_id="R:bug1", summary="Fix crash", evidence=(),
            attempts=0, status="pending",
        )])

        # With autopilot disabled, _auto_dispatch ignores non-proposal bug tasks
        c = server.client()
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_dispatch(c), 0)

        # Enable autopilot (off_peak_only=False) -> _auto_dispatch picks up R:bug1
        self.autopilot.update_config({"enabled": True, "off_peak_only": False, "min_free_gb": 1.0})
        import dispatch
        with patch.object(dispatch, "start_entry", lambda *a, **kw: None):
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_dispatch(c), 1)
        self.assertEqual(len(batch_mod.list_batches()), 1)

        # Clear batch so repo is idle -> _autopilot_tick hunts strictly on emulator-5554 (not PHYSICAL-HANDSET-999)
        for bid in batch_mod.list_batches():
            (batch_mod.BATCH_DIR / f"{bid}.json").unlink(missing_ok=True)
        serials_used = []

        def fake_preflight(repo, path, pkg, serial):
            serials_used.append(serial)
            return type("PF", (), {"ok": True, "build_sha": "abc1234", "note": ""})()

        started_probes = []
        def fake_probe_start(repo, serial, client, model, run_dir, app_path, pkg, sha):
            started_probes.append((repo, serial))
            return probe.Probe(id="R-p1", app=repo, session_id="ses_p", status="running", note="", question=None, started="2026-11-26T14:00:00Z", bundle="run-1")

        with patch.object(server, "probe_preflight", fake_preflight), \
                patch.object(server.probe, "start", fake_probe_start), \
                patch.object(server.autopilot, "budget_due", lambda *a, **kw: False):
            n = server.DEFAULT_ORCHESTRATOR.autopilot_tick(c)
            self.assertEqual(n, 1)
            for _ in range(100):
                if started_probes and not server.DEFAULT_CONTEXT.hunt_starting:
                    break
                time.sleep(0.01)
        self.assertEqual(serials_used, [emulator.EMU_SERIAL])
        self.assertEqual(started_probes, [("R", emulator.EMU_SERIAL)])

        # Scheduled budget + idle critique + failed-preflight backoff
        budget_calls = []
        with patch.object(server.autopilot, "budget_due", lambda *a, **kw: True), \
                patch.object(server.budget, "run_once", lambda reg, guard=None: budget_calls.append(1) or {"status": "done"}):
            self.assertGreaterEqual(server.DEFAULT_ORCHESTRATOR.autopilot_tick(c), 1)
            self.assertEqual(len(budget_calls), 1)

        crit_calls = []
        fake_bnd = type("B", (), {"shots": [type("S", (), {"name": "0001.png", "route": "home"})()]})()

        def fake_crit_start(repo, *a, **kw):
            crit_calls.append(a[1])
            c_rec = critique.Critique(
                id=f"{repo}-c1", repo=repo, session_id="ses_c", status="running",
                note="", question=None, started="2026-12-03T00:00:00Z", bundle=a[1],
            )
            critique.save(c_rec)
            return c_rec

        with patch.object(server.autopilot, "budget_due", lambda *a, **kw: False), \
                patch.object(server, "_latest_bundle", lambda r: ("run-hunt-1", fake_bnd) if r == "R" else None), \
                patch.object(server.critique, "start", fake_crit_start):
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.autopilot_tick(c), 1)
            self.assertEqual(crit_calls, ["run-hunt-1"])
            # Idempotent: same bundle is not re-critiqued while running/done
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.autopilot_tick(c), 0)
        (critique.CRITIQUE_DIR / "R-c1.json").unlink(missing_ok=True)

        # Failed hunt preflight records backoff in last_hunt so tick does not hammer Gradle every 2s
        self.autopilot.save_state({"last_budget_period": "", "last_hunt": {}, "last_critiqued_bundle": {}})
        with patch.object(server.autopilot, "budget_due", lambda *a, **kw: False), \
                patch.object(server, "_latest_bundle", lambda r: None), \
                patch.object(server, "probe_preflight", lambda *a: type("PF", (), {"ok": False, "build_sha": "", "note": "offline"})()):
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.autopilot_tick(c), 1)
            for _ in range(100):
                if not server.DEFAULT_CONTEXT.hunt_starting:
                    break
                time.sleep(0.01)
            self.assertIn("R", self.autopilot.load_state()["last_hunt"])
            # Immediately subsequent tick backs off instead of retrying
            self.assertEqual(server.DEFAULT_ORCHESTRATOR.autopilot_tick(c), 0)

    def test_budget_page_has_autopilot_controls_and_pins(self):
        _, _, idx_b = self.request("GET", "/")
        idx = idx_b.decode()
        self.assertIn('id="autopilot-panel"', idx)
        self.assertIn('id="ap-enabled"', idx)

        _, _, bjs_b = self.request("GET", "/static/js/budget.js")
        bjs = bjs_b.decode()
        self.assertIn("/api/autopilot", bjs)
        self.assertNotIn("confirm(", bjs)
        self.assertNotIn(".style.", bjs)


class PatternsAndFactoryServerTest(LiveServerTestCase):
    """Project 4: cross-app propagation routes/denial hook, feature factory
    bootstrap/plan routes, and Plans/Proposals static UI pins."""

    def setUp(self):
        import factory
        import patterns

        self.factory = factory
        self.patterns = patterns
        self.dir = Path(tempfile.mkdtemp())
        self.dev = self.dir / "dev"
        self.dev.mkdir()
        self._dev_root = appstate.DEVELOPMENT_ROOT
        appstate.DEVELOPMENT_ROOT = self.dev
        self._pdir = patterns.PATTERNS_DIR
        patterns.PATTERNS_DIR = self.dir / "patterns"
        self._fdir = factory.FACTORY_DIR
        factory.FACTORY_DIR = self.dir / "factory_runs"
        self._prop = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._qdir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._bdir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"

        self.repo_a = a_repo(self.dev / "Clock")
        self.repo_b = a_repo(self.dev / "Notes")
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.repo_a), "package": "com.crowleysimon.clock"},
                "Notes": {"path": str(self.repo_b), "package": "com.crowleysimon.notes"},
            },
        }), encoding="utf-8")

        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self._client = server.client
        server.client = lambda: Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        server.client = self._client
        self.fake.stop()
        appstate.DEVELOPMENT_ROOT = self._dev_root
        self.patterns.PATTERNS_DIR = self._pdir
        self.factory.FACTORY_DIR = self._fdir
        proposals.PROPOSALS_DIR = self._prop
        landing.LANDINGS_DIR = self._land
        sweep_state.QUEUE_DIR = self._qdir
        batch_mod.BATCH_DIR = self._bdir
        registry.CONFIG_PATH = self._cfg

    def test_patterns_propagate_deny_repropose_and_retire_routes(self):
        rec = landing.Landing(
            id="Clock-L1", repo="Clock", base="main", from_branch=landing.WORK_BRANCH,
            pre="aaa", post="bbb",
            commits=({"sha": "bbb", "subject": "fix(Clock): pin hint bar", "when": "2026-11-26T18:00:00Z"},),
            status="passed", note="", gate=None,
            started="2026-11-26T18:00:00Z", finished="2026-11-26T18:01:00Z",
        )
        landing.save(rec)

        s_prop, _, body = self.request(
            "POST", "/api/landings/Clock-L1/propagate",
            json.dumps({"contract_clause": "s4-hintbar-pin"}), HTTP,
        )
        self.assertEqual(s_prop, 200, body)
        pdata = json.loads(body)
        self.assertEqual(pdata["created"], ["Notes"])
        key = pdata["pattern"]["key"]

        # GET /api/patterns lists the pattern
        s_get, _, gbody = self.request("GET", "/api/patterns")
        self.assertEqual(s_get, 200, gbody)
        self.assertEqual([p["key"] for p in json.loads(gbody)["patterns"]], [key])

        # Denying the propagated proposal records denial on the pattern and auto-retires (only 1 sibling)
        n_props = proposals.load("Notes")
        self.assertEqual(len(n_props), 1)
        s_deny, _, dbody = self.request(
            "POST", f"/api/proposals/{n_props[0].id}/deny",
            json.dumps({"reason": "custom bottom bar"}), HTTP,
        )
        self.assertEqual(s_deny, 200, dbody)
        pat_after = self.patterns.load(key)
        self.assertIn("Notes", pat_after.denials)
        self.assertTrue(pat_after.retired)

        # Repropose clears denial, un-retires, and reopens the denied proposal
        s_re, _, rebody = self.request("POST", f"/api/patterns/{key}/repropose/Notes", "{}", HTTP)
        self.assertEqual(s_re, 200, rebody)
        self.assertEqual(json.loads(rebody)["created"], ["Notes"])
        self.assertFalse(self.patterns.load(key).retired)
        self.assertEqual(proposals.load("Notes")[0].status, "open")

        # Retire route marks retired
        s_ret, _, _ = self.request("POST", f"/api/patterns/{key}/retire", "{}", HTTP)
        self.assertEqual(s_ret, 200)
        self.assertTrue(self.patterns.load(key).retired)

    def test_factory_discover_bootstrap_plan_routes_and_static_ui_pins(self):
        from unittest.mock import patch

        cal = self.dev / "Calendar"
        (cal / "app").mkdir(parents=True)
        (cal / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (cal / "PLAN.md").write_text("# Calendar\n", encoding="utf-8")
        (cal / "settings.gradle.kts").write_text('rootProject.name = "Calendar"\ninclude(":app")\n', encoding="utf-8")
        (cal / "app" / "build.gradle.kts").write_text(
            'android {\n    defaultConfig {\n        applicationId = "com.crowleysimon.calendar"\n    }\n    buildTypes {\n        release {}\n    }\n}\ndependencies {\n    implementation(libs.androidx.core.ktx)\n}\n',
            encoding="utf-8",
        )

        s_f, _, fbody = self.request("GET", "/api/factory")
        self.assertEqual(s_f, 200, fbody)
        self.assertEqual([u["name"] for u in json.loads(fbody)["unregistered"]], ["Calendar"])

        s_b, _, bbody = self.request("POST", "/api/factory/bootstrap", json.dumps({"name": "Calendar"}), HTTP)
        self.assertEqual(s_b, 200, bbody)
        self.assertIn("Calendar", registry.load().apps)

        fake_job = self.factory.FactoryJob(
            id="Clock-fj1", repo="Clock", prompt="Add timer preset", status="done",
            plan_path="docs/plans/2026-11-26-timer-preset.md", queued_tasks=("plan:abc",),
            note="ok", started="2026-11-26T18:00:00Z", finished="2026-11-26T18:00:10Z",
        )
        with patch.object(self.factory, "plan_feature", lambda *a, **kw: fake_job):
            s_p, _, pbody = self.request(
                "POST", "/api/factory/plan",
                json.dumps({"repo": "Clock", "prompt": "Add timer preset"}), HTTP,
            )
            self.assertEqual(s_p, 200, pbody)
            self.assertEqual(json.loads(pbody)["job"]["id"], "Clock-fj1")

        # Static UI pins
        _, _, idx_b = self.request("GET", "/")
        idx = idx_b.decode()
        self.assertIn('id="factory-bar"', idx)
        self.assertIn('id="patterns-box"', idx)

        _, _, pl_b = self.request("GET", "/static/js/plans.js")
        self.assertIn("/api/factory", pl_b.decode())
        _, _, pr_b = self.request("GET", "/static/js/proposals.js")
        self.assertIn("/api/patterns", pr_b.decode())
        self.assertIn('id="reviewer-model-select"', idx)

    def test_reviewer_model_get_set_and_clear_via_api_models(self):
        self.fake.models_payload = [{
            "id": "opencode",
            "models": {
                "gpt-6.1-sol": {
                    "id": "gpt-6.1-sol", "name": "GPT 6.1 Sol",
                    "status": "active", "capabilities": {"tools": True},
                    "variants": {"high": {}},
                },
            },
        }]
        s1, _, b1 = self.request("GET", "/api/models")
        self.assertEqual(s1, 200, b1)
        self.assertEqual(json.loads(b1)["reviewer_current"], "")

        s2, _, b2 = self.request(
            "POST", "/api/models",
            json.dumps({"reviewer_model": "opencode/gpt-6.1-sol#high"}), HTTP,
        )
        self.assertEqual(s2, 200, b2)
        self.assertEqual(json.loads(b2)["reviewer_model"], "opencode/gpt-6.1-sol#high")

        s3, _, b3 = self.request("GET", "/api/models")
        self.assertEqual(json.loads(b3)["reviewer_current"], "opencode/gpt-6.1-sol#high")

        s4, _, b4 = self.request(
            "POST", "/api/models",
            json.dumps({"reviewer_model": ""}), HTTP,
        )
        self.assertEqual(s4, 200, b4)
        self.assertEqual(json.loads(b4)["reviewer_model"], "")



class QuotaAndFailoverServerTest(AutopilotServerAndStaticTest):
    def setUp(self):
        super().setUp()
        import critique_review
        import model_pool
        import quota
        self._orig_mp_state = model_pool.STATE_PATH
        self._orig_q_state = quota.STATE_PATH
        self._orig_cr_dir = critique_review.CRITIQUE_REVIEWS_DIR
        model_pool.STATE_PATH = self.dir / "mp_state.json"
        quota.STATE_PATH = self.dir / "q_state.json"
        critique_review.CRITIQUE_REVIEWS_DIR = self.dir / "critique_reviews"
        quota.invalidate_cache()
        self.fake.state.models.extend([
            {"providerID": "opencode", "modelID": "big-pickle", "name": "Big Pickle",
             "status": "active", "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}], "variants": []},
            {"providerID": "opencode-go", "modelID": "deepseek-v4.1-flash",
             "name": "DeepSeek V4.1 Flash", "status": "active", "enabled": True,
             "capabilities": {"tools": True}, "cost": [{"input": 0.1, "output": 0.2}],
             "variants": []},
        ])

    def _create_bundle(self, run_id: str = "run-1") -> None:
        bdir = appstate.RUNS_DIR / run_id
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "meta.json").write_text(json.dumps({
            "app": "R", "package": "com.crowleysimon.r", "run_id": run_id,
            "started": "2026-12-03T00:00:00Z", "device": "emu", "build_sha": "abc",
            "source": "probe", "duration_s": 1.0, "schema": 1,
        }), encoding="utf-8")
        (bdir / "route-map.json").write_text(json.dumps({
            "routes": {"home": {"label": "Home"}},
        }), encoding="utf-8")
        (bdir / "logcat.txt").write_text("", encoding="utf-8")
        (bdir / "keys.ndjson").write_text("", encoding="utf-8")
        (bdir / "shots").mkdir(exist_ok=True)
        (bdir / "shots" / "0001-home.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (bdir / "shots" / "routes.json").write_text(json.dumps({
            "shots": {"0001-home.png": "home"},
        }), encoding="utf-8")

    def tearDown(self):
        import critique_review
        import model_pool
        import quota
        model_pool.STATE_PATH = self._orig_mp_state
        quota.STATE_PATH = self._orig_q_state
        critique_review.CRITIQUE_REVIEWS_DIR = self._orig_cr_dir
        quota.invalidate_cache()
        server.DEFAULT_CONTEXT.autoland_waiting.clear()
        server.DEFAULT_CONTEXT.hunt_starting.clear()
        super().tearDown()

    def test_api_autopilot_returns_live_quota_and_updates_reserve(self):
        s, _, body = self.request("GET", "/api/autopilot")
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        self.assertIn("quota", d)
        self.assertTrue(d["quota"]["available"])
        self.assertEqual(d["config"]["user_reserve_pct"], 40.0)

        s2, _, body2 = self.request(
            "POST", "/api/autopilot",
            json.dumps({"user_reserve_pct": 30}), HTTP,
        )
        self.assertEqual(s2, 200, body2)
        d2 = json.loads(body2)
        self.assertEqual(d2["config"]["user_reserve_pct"], 30.0)
        self.assertEqual(d2["quota"]["user_reserve_pct"], 30.0)

    def test_strict_zero_go_spend_in_free_only(self):
        import quota
        self._create_bundle("run-1")
        registry.save_model("opencode-go/deepseek-v4.1-flash")
        self.autopilot.update_config({
            "enabled": True, "off_peak_only": False, "user_reserve_pct": 40.0,
            "hunt_enabled": False,
        })
        # Push 5h rolling past 60% ceiling -> free_only
        self.fake.state.usage_limits["go"]["rolling"]["percent"] = 65
        quota.invalidate_cache()

        # Sync free pool so free_only is active
        self.request("GET", "/api/models")
        s, _, body = self.request("GET", "/api/autopilot")
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(body)["shift_mode"], "free_only")

        # Finished free critique must NOT trigger paid critique_review AND must NOT ingest unreviewed
        c = critique.Critique(
            id="R-c1", repo="R", session_id="ses_1", status="done",
            note="inbox written", question=None, started="2026-12-03T00:00:00Z",
            bundle="run-1", model="opencode/big-pickle", model_tier="free",
        )
        critique.save(c)
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([{
            "title": "Fix contrast", "argument": "why",
            "refs": [{"run_id": "run-1", "shot": "0001-home.png"}], "priority": "S2",
        }]), encoding="utf-8")

        from unittest.mock import patch
        spawned_review = []
        with patch.object(server.DEFAULT_ORCHESTRATOR, "spawn_critique_review", lambda *a, **kw: spawned_review.append(a) or True):
            server.tick()
        self.assertEqual(spawned_review, [])
        self.assertTrue(inbox.is_file())  # held in skip_ingest, not ingested unreviewed
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_land_tick(server.safe_client()), 0)
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_answer_tick(server.safe_client()), 0)

    def test_manual_proposal_approve_runs_when_autopilot_disabled_but_autopilot_proposal_waits(self):
        self.autopilot.update_config({"enabled": False})
        # Create two open proposals on R
        p_man = proposals.Proposal(
            id="R:proposal:man", repo="R", title="Manual fix", argument="why",
            refs=(proposals.Ref("run-1", "0001-home.png"),), source="critique",
            priority="S2", status="open",
        )
        p_auto = proposals.Proposal(
            id="R:proposal:auto", repo="R", title="Auto fix", argument="why",
            refs=(proposals.Ref("run-1", "0001-home.png"),), source="critique",
            priority="S2", status="open",
        )
        proposals.save("R", [p_man, p_auto])

        # Autopilot-approved proposal waits when autopilot is disabled
        import fixqueue
        t_auto = fixqueue.approve_proposal(p_auto)
        proposals.mark("R", p_auto.id, status="approved", task_id=t_auto,
                       approved_by="autopilot", updated="2026-12-03T00:00:00Z")
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_dispatch(server.safe_client()), 0)

        # Manually approved proposal via HTTP route runs even with autopilot disabled
        s, _, body = self.request("POST", f"/api/proposals/{p_man.id}/approve", "{}", HTTP)
        self.assertEqual(s, 202, body)
        self.assertEqual(server.DEFAULT_ORCHESTRATOR.auto_dispatch(server.safe_client()), 1)
        batches = [batch_mod.load(bid) for bid in batch_mod.list_batches()]
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].origin, "manual")

    def test_waiting_autopilot_batch_does_not_block_manual_dispatch(self):
        # Create a queued waiting autopilot batch on R
        b = batch_mod.new_batch("R", ["R:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
        b = dataclasses.replace(
            b, entries=(dataclasses.replace(b.entries[0], last_error_kind="free_limit",
                                            note="waiting for free model or paid quota"),),
        )
        batch_mod.save(b)
        save_queue("R", [Task(
            id="R:t2", repo="R", rule_id="sweep", finding_id="f2",
            severity="S2", summary="Manual bug", evidence=(),
            attempts=0, status="pending",
        )])
        s, _, body = self.request(
            "POST", "/api/batches/dispatch",
            json.dumps({"repo": "R", "task_ids": ["R:t2"]}), HTTP,
        )
        self.assertEqual(s, 202, body)
        created = batch_mod.load(json.loads(body)["batch"])
        self.assertEqual(created.origin, "manual")

    def test_queued_critique_resumes_on_next_tick_and_stamps_only_on_done(self):
        self._create_bundle("run-1")
        self.request("GET", "/api/models")
        c = critique.Critique(
            id="R-q1", repo="R", session_id="", status="queued",
            note="retrying after model_unavailable on opencode/dead-free",
            question=None, started="2026-12-03T00:00:00Z", bundle="run-1",
            model="opencode/dead-free", model_tier="free", origin="autopilot",
            tried_free=("opencode/dead-free",), failover_count=1,
            error_kind="model_unavailable",
        )
        critique.save(c)
        self.autopilot.update_config({
            "enabled": True, "off_peak_only": False, "hunt_enabled": False,
        })
        # Tick restarts queued critique in place on healthy free model
        server.tick()
        reloaded = critique.load("R-q1")
        self.assertEqual(reloaded.status, "running")
        self.assertEqual(reloaded.model, "opencode/big-pickle")
        self.assertNotEqual(
            self.autopilot.load_state().get("last_critiqued_bundle", {}).get("R"), "run-1",
        )

    def test_api_models_discovers_free_pool_and_toggles_exclude_and_clears_cooldowns(self):
        import model_pool
        s, _, body = self.request("GET", "/api/models")
        self.assertEqual(s, 200, body)
        d = json.loads(body)
        self.assertIn("opencode/big-pickle", d["free_pool_discovered"])
        self.assertIn("opencode/big-pickle", d["free_pool"])

        s2, _, body2 = self.request(
            "POST", "/api/models",
            json.dumps({"free_pool_exclude": ["opencode/big-pickle"]}), HTTP,
        )
        self.assertEqual(s2, 200, body2)
        d2 = json.loads(body2)
        self.assertEqual(d2["free_pool_exclude"], ["opencode/big-pickle"])
        self.assertNotIn("opencode/big-pickle", d2["free_pool"])

        model_pool.mark_cooldown("opencode/big-pickle", "429")
        self.assertTrue(model_pool.is_cooling_down("opencode/big-pickle"))
        s3, _, body3 = self.request(
            "POST", "/api/models",
            json.dumps({"clear_cooldowns": True}), HTTP,
        )
        self.assertEqual(s3, 200, body3)
        self.assertFalse(model_pool.is_cooling_down("opencode/big-pickle"))


    def test_start_next_does_not_start_waiting_autopilot_batch_while_manual_batch_active(self):
        self.request("GET", "/api/models")
        self.autopilot.update_config({"enabled": True, "off_peak_only": False, "hunt_enabled": False})
        save_queue("R", [
            Task(id="R:t1", repo="R", rule_id="sweep", finding_id="f1",
                 severity="S3", summary="Auto bug", evidence=(), attempts=0, status="pending"),
            Task(id="R:t2", repo="R", rule_id="sweep", finding_id="f2",
                 severity="S2", summary="Manual bug", evidence=(), attempts=0, status="pending"),
        ])
        b_auto = batch_mod.new_batch("R", ["R:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
        batch_mod.save(b_auto)
        b_man = batch_mod.new_batch("R", ["R:t2"], "2026-12-03T00:00:01Z", origin="manual")
        b_man = dataclasses.replace(
            b_man, entries=(dataclasses.replace(b_man.entries[0], status="running", session_id="ses_man"),),
        )
        batch_mod.save(b_man)
        self.assertFalse(server.DEFAULT_ORCHESTRATOR.start_next(b_auto.id, server.safe_client()))
        self.assertEqual(batch_mod.load(b_auto.id).entries[0].status, "queued")

    def test_autopilot_disabled_on_opencode_go_still_allows_manual_critique_review_and_summary_fail_cleanly(self):
        from unittest.mock import patch
        import quota
        import summaries
        self._create_bundle("run-1")
        registry.save_model("opencode-go/deepseek-v4.1-flash")
        self.autopilot.update_config({"enabled": False, "off_peak_only": False})
        self.fake.state.usage_limits["go"]["rolling"]["percent"] = 0
        quota.invalidate_cache()

        c = critique.Critique(
            id="R-man1", repo="R", session_id="ses_1", status="done",
            note="inbox written", question=None, started="2026-12-03T00:00:00Z",
            bundle="run-1", model="opencode/big-pickle", model_tier="free", origin="manual",
        )
        critique.save(c)
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([{
            "title": "Fix contrast", "argument": "why",
            "refs": [{"run_id": "run-1", "shot": "0001-home.png"}], "priority": "S2",
        }]), encoding="utf-8")

        spawned = []
        with patch.object(server.DEFAULT_ORCHESTRATOR, "spawn_critique_review", lambda *a, **kw: spawned.append(a) or True):
            server.tick()
        self.assertEqual(len(spawned), 1)

        # When Go quota is exhausted and no free models exist, _summary_bg marks Summary failed instead of stranding generating
        self.fake.state.usage_limits["go"]["rolling"]["percent"] = 70
        quota.invalidate_cache()
        registry.save_free_pool_settings(mode="manual")
        registry.save_free_pool([])
        orig_sum_dir = summaries.SUMMARIES_DIR
        summaries.SUMMARIES_DIR = self.dir / "summaries"
        try:
            summaries.save(summaries.Summary(
                repo="R", shas=("abc",), diff_sha256=summaries.diff_sha("diff"),
                status="generating", text=None, provenance={}, meta={},
                error=None, started_at="2026-12-03T00:00:00Z",
            ))
            server._summary_bg("R", "diff", ["abc"], ["subj"], [], {})
            loaded = summaries.load(summaries.key_for("R", summaries.diff_sha("diff")))
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.status, "failed")
            self.assertTrue(loaded.error)
        finally:
            summaries.SUMMARIES_DIR = orig_sum_dir


class AppContextDecouplingTest(unittest.TestCase):
    """Isolated ForemanHTTPServer(..., ctx=custom_ctx) wiring tests."""

    def setUp(self):
        import shutil
        import fieldnotes

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        def _swap(mod, attr, val):
            orig = getattr(mod, attr)
            setattr(mod, attr, val)
            self.addCleanup(setattr, mod, attr, orig)

        self.default_runs = self.tmp / "default_runs"
        self.default_runs.mkdir()
        _swap(appstate, "RUNS_DIR", self.default_runs)
        _swap(appstate, "DECISIONS_DIR", self.tmp / "decisions")
        _swap(batch_mod, "BATCH_DIR", self.tmp / "batches")
        _swap(sweep_state, "QUEUE_DIR", self.tmp / "queues")
        _swap(registry, "CONFIG_PATH", self.tmp / "foreman.json")
        _swap(landing, "LANDINGS_DIR", self.tmp / "landings")
        _swap(landing, "REVERTS_DIR", self.tmp / "reverts")
        _swap(summaries, "SUMMARIES_DIR", self.tmp / "summaries")
        _swap(summaries, "ANNOTATIONS_PATH", self.tmp / "annotations.json")
        _swap(fieldnotes, "FIELD_NOTES_DIR", self.tmp / "field_notes")
        registry.CONFIG_PATH.write_text('{"apps": {}}', encoding="utf-8")

    def _start_server(self, ctx, orch=None):
        import http.client

        httpd = server.ForemanHTTPServer(
            ("127.0.0.1", 0),
            server.ForemanRequestHandler,
            ctx=ctx,
            orch=orch,
        )
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        def _stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)

        self.addCleanup(_stop)

        def request(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
            finally:
                conn.close()

        return request

    def test_runs_routes_use_custom_ctx_runs_dir(self):
        import appcontext

        custom_runs = self.tmp / "custom_runs"
        harness.build_sample(custom_runs / "run-isolated")
        custom_ctx = appcontext.AppContext(runs_dir_fn=lambda: custom_runs)
        req = self._start_server(custom_ctx)

        s, _h, body = req("GET", "/api/runs/run-isolated")
        self.assertEqual(s, 200, body)
        detail = json.loads(body)
        self.assertEqual(detail["meta"]["app"], "podcasts")
        self.assertEqual(len(detail["items"]), 3)

        s, headers, shot_body = req("GET", "/api/runs/run-isolated/shots/0001-home.png")
        self.assertEqual(s, 200, shot_body)
        self.assertEqual(headers["content-type"], "image/png")

        s, _h, dec_body = req(
            "POST",
            "/api/runs/run-isolated/decisions",
            body=json.dumps({"shot_id": "run-isolated:0001", "kind": "clean", "note": ""}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(s, 200, dec_body)
        self.assertEqual(json.loads(dec_body), {"ok": True, "kind": "clean"})

    def test_post_repo_summary_passes_custom_ctx_and_orch_to_background_thread(self):
        from unittest.mock import patch
        import appcontext
        import orchestrator

        repo = a_repo(self.tmp)
        custom_reg = registry.Registry(
            apps={"R": registry.App(name="R", path=repo)},
            model={"providerID": "deepseek", "id": "deepseek-v4-pro"},
            free_pool_mode="manual",
            free_pool=(),
        )
        custom_client = object()
        default_client = object()
        custom_ctx = appcontext.AppContext(
            registry_fn=lambda: custom_reg,
            app_root_fn=lambda _r: repo,
            ensure_service_fn=lambda: True,
            safe_client_fn=lambda: custom_client,
            client_fn=lambda: custom_client,
            now_fn=lambda: "2026-12-22T00:00:00Z",
        )
        custom_orch = orchestrator.Orchestrator(custom_ctx)
        req = self._start_server(custom_ctx, orch=custom_orch)

        quota_orches = []

        def spy_paid(reg, cli):
            quota_orches.append((custom_orch, cli))
            return True

        done = threading.Event()
        seen = {}

        def fake_call_opencode(sys_p, usr_p, model, cli):
            seen["cli"] = cli
            done.set()
            return '{"what": "w", "check": ["c"]}'

        with patch.object(server, "safe_client", return_value=default_client), \
                patch.object(custom_orch, "paid_quota_allowed", side_effect=spy_paid), \
                patch.object(summaries, "call_opencode", side_effect=fake_call_opencode):
            s, _h, body = req("POST", "/api/repos/R/summary", b"{}",
                              {"Content-Type": "application/json"})
            self.assertEqual(s, 202, body)
            self.assertTrue(done.wait(timeout=5), "summary background thread did not invoke opencode")
            deadline = time.monotonic() + 5
            loaded = None
            while time.monotonic() < deadline:
                s_get, _h, gbody = req("GET", "/api/repos/R/summary")
                if s_get == 200:
                    loaded = json.loads(gbody)
                    if loaded["status"] != "generating":
                        break
                time.sleep(0.01)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["status"], "ready")
        self.assertIs(seen.get("cli"), custom_client)
        self.assertEqual(len(quota_orches), 1)
        self.assertIs(quota_orches[0][1], custom_client)

    def test_post_repo_land_passes_custom_ctx_and_orch_and_releases_custom_landing_claim(self):
        from unittest.mock import patch
        import appcontext
        import orchestrator
        import runner

        repo = a_repo(self.tmp)
        self.addCleanup(runner.cleanup_worktree, "R", repo)
        custom_reg = registry.Registry(apps={"R": registry.App(name="R", path=repo)})
        prove_calls = []

        def spy_prove(cmd, path):
            prove_calls.append((cmd, path))
            return green(cmd, path)

        custom_ctx = appcontext.AppContext(
            registry_fn=lambda: custom_reg,
            app_root_fn=lambda _r: repo,
            prove_run_fn=spy_prove,
        )
        custom_orch = orchestrator.Orchestrator(custom_ctx)
        self.addCleanup(custom_ctx.landing.discard, "R")
        self.addCleanup(server.DEFAULT_CONTEXT.landing.discard, "R")
        req = self._start_server(custom_ctx, orch=custom_orch)

        dec_calls = []
        orig_decs = custom_orch.decisions_for_commits

        def spy_decs(r, commits, lineage):
            dec_calls.append(r)
            return orig_decs(r, commits, lineage)

        with patch.object(custom_orch, "decisions_for_commits", side_effect=spy_decs):
            s, _h, body = req("POST", "/api/repos/R/land", b"{}",
                              {"Content-Type": "application/json"})
            self.assertEqual(s, 202, body)
            lid = json.loads(body)["landing"]
            got = None
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                got = landing.load(lid)
                if got.status != "running" and "R" not in custom_ctx.landing:
                    break
                time.sleep(0.02)
        self.assertIsNotNone(got)
        self.assertEqual(got.status, "passed", got.note)
        self.assertNotIn("R", custom_ctx.landing)
        self.assertNotIn("R", server.DEFAULT_CONTEXT.landing)
        self.assertEqual(len(prove_calls), 2)
        self.assertEqual(dec_calls, ["R"])
