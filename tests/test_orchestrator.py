"""Unit tests for orchestrator.py and server.py host-binding."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import appstate
import autopilot
import critique
import critique_review
import harness
import orchestrator
import probe
import proposals
import registry
import server
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceInfo


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._root = appstate.FOREMAN_ROOT
        appstate.FOREMAN_ROOT = self.tmp
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        self._cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        self._ap = autopilot.AUTOPILOT_STATE_PATH
        autopilot.AUTOPILOT_STATE_PATH = self.tmp / "autopilot_state.json"
        self._cdir = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        self._crdir = critique_review.CRITIQUE_REVIEWS_DIR
        critique_review.CRITIQUE_REVIEWS_DIR = self.tmp / "critique_reviews"
        self._pdir = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.tmp / "proposals"
        self._prdir = probe.PROBES_DIR
        probe.PROBES_DIR = self.tmp / "probes"

        self.app_dir = self.tmp / "Clock"
        self.app_dir.mkdir()
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.app_dir), "package": "com.crowleysimon.clock"},
            },
            "autopilot": {"enabled": False},
        }), encoding="utf-8")

    def tearDown(self):
        appstate.FOREMAN_ROOT = self._root
        appstate.RUNS_DIR = self._runs
        registry.CONFIG_PATH = self._cfg
        autopilot.AUTOPILOT_STATE_PATH = self._ap
        critique.CRITIQUE_DIR = self._cdir
        critique_review.CRITIQUE_REVIEWS_DIR = self._crdir
        proposals.PROPOSALS_DIR = self._pdir
        probe.PROBES_DIR = self._prdir

    def test_tick_holds_unreviewed_inbox_when_opencode_offline(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1", app="Clock")
        c = critique.Critique(
            id="Clock-c1", repo="Clock", session_id="s1", status="done",
            note="inbox written", question=None, started="2026-12-04T00:00:00Z",
            bundle="run-1",
        )
        critique.save(c)
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([{
            "title": "Fix timer", "argument": "why",
            "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
            "priority": "S2",
        }]), encoding="utf-8")

        with patch.object(server, "safe_client", lambda: None):
            server.tick()

        self.assertTrue(inbox.is_file(), "brief OpenCode outage must not bypass review")
        self.assertEqual(proposals.load("Clock"), [])

    def test_startup_critique_reviews_reconciles_orphaned_running_record(self):
        critique_review.CRITIQUE_REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        critique_review.save(critique_review.CritiqueReview(
            critique_id="Clock-orphan", repo="Clock", status="running",
            started="2026-12-04T00:00:00Z",
        ))
        n = server.startup_critique_reviews()
        self.assertEqual(n, 1)
        self.assertEqual(critique_review.review_gate("Clock-orphan"), "spawn")

    def test_last_hunt_sha_stamped_only_on_done_probe_not_failed_probe(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            cli = Client(ServiceInfo(url=url, password="test-pw"))
            # 1) Probe fails bundle validation -> must NOT stamp last_hunt_sha
            p_bad = probe.start(
                "Clock", "emulator-5554", cli, None,
                appstate.RUNS_DIR / "probe-Clock-bad",
                self.app_dir, "com.crowleysimon.clock.debug", "badsha1",
            )
            fake.turn(p_bad.session_id, "succeeded")
            with patch.object(server, "safe_client", lambda: cli):
                server.tick()
            self.assertEqual(probe.load(p_bad.id).status, "failed")
            self.assertNotIn("Clock", autopilot.load_state()["last_hunt_sha"])

            # 2) Probe writes valid bundle -> stamps last_hunt_sha
            out_ok = appstate.RUNS_DIR / "probe-Clock-ok"
            p_ok = probe.start(
                "Clock", "emulator-5554", cli, None,
                out_ok, self.app_dir, "com.crowleysimon.clock.debug", "deadbee",
            )
            harness.build_sample(out_ok, app="Clock", source="probe")
            fake.turn(p_ok.session_id, "succeeded")
            with patch.object(server, "safe_client", lambda: cli):
                server.tick()
            self.assertEqual(probe.load(p_ok.id).status, "done")
            self.assertEqual(autopilot.load_state()["last_hunt_sha"].get("Clock"), "deadbee")
        finally:
            fake.stop()

    def test_server_monkeypatch_propagates_to_orchestrator(self):
        server._LANDING.add("Clock")
        try:
            self.assertIn("Clock", orchestrator._busy_repos())
        finally:
            server._LANDING.discard("Clock")
        self.assertNotIn("Clock", orchestrator._busy_repos())


class LatestBundleSelectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.RUNS_DIR.mkdir()

    def tearDown(self):
        appstate.RUNS_DIR = self._runs

    def _write(self, rid, app, started, **over):
        return harness.write_bundle_at(
            appstate.RUNS_DIR / rid, app=app, started=started, **over
        )

    def test_orders_by_started_then_id_and_skips_corrupt_newer_bundles(self):
        self._write("run-older", "Clock", "2026-01-01T00:00:00Z")
        self._write("run-a", "Clock", "2026-02-01T00:00:00Z")
        self._write("run-b", "Clock", "2026-02-01T00:00:00Z")
        self._write("run-other", "Notes", "2026-05-01T00:00:00Z")
        corrupt = self._write("run-zzz", "Clock", "2026-06-01T00:00:00Z")
        (corrupt / "shots" / "0001-home.png").unlink()
        rid, bnd = server._latest_bundle("Clock")
        self.assertEqual(rid, "run-b")
        self.assertEqual(bnd.meta.app, "Clock")

    def test_fully_reads_only_matching_meta_candidates(self):
        self._write("run-clock", "Clock", "2026-02-01T00:00:00Z")
        self._write("run-notes", "Notes", "2026-03-01T00:00:00Z")
        corrupt = self._write("run-clock-bad", "Clock", "2026-04-01T00:00:00Z")
        (corrupt / "logcat.txt").unlink()
        orig = server.read_bundle
        seen = []

        def spy(path):
            seen.append(Path(path).name)
            return orig(path)

        with patch.object(server, "read_bundle", new=spy):
            rid, _ = server._latest_bundle("Clock")
        self.assertEqual(rid, "run-clock")
        self.assertEqual(seen, ["run-clock-bad", "run-clock"])


class HttpServerErrorHandlingTest(unittest.TestCase):
    def test_foreman_http_server_silences_client_disconnect_errors(self):
        import contextlib
        import io
        httpd = server.ForemanHTTPServer(("127.0.0.1", 0),
                                         server.ForemanRequestHandler)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                for exc in (BrokenPipeError(), ConnectionResetError()):
                    try:
                        raise exc
                    except OSError:
                        httpd.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(buf.getvalue(), "")
        finally:
            httpd.server_close()


class BundlesCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.RUNS_DIR.mkdir()

    def tearDown(self):
        appstate.RUNS_DIR = self._runs

    def _write(self, rid, app, started="2026-01-01T00:00:00Z", **over):
        return harness.write_bundle_at(
            appstate.RUNS_DIR / rid, app=app, started=started, **over
        )

    def test_bundles_cache_avoids_reparsing_unchanged_runs(self):
        self._write("run-a", "Clock")
        self._write("run-b", "Notes")
        orig = server.read_bundle
        seen = []

        def spy(root):
            seen.append(Path(root).name)
            return orig(root)

        with patch.object(server, "read_bundle", new=spy):
            first = server._bundles()
            self.assertEqual([rid for rid, _ in first], ["run-a", "run-b"])
            self.assertEqual(seen, ["run-a", "run-b"])
            seen.clear()
            second = server._bundles()
            self.assertEqual([rid for rid, _ in second], ["run-a", "run-b"])
            self.assertEqual(seen, [], "unchanged runs must come from cache")

    def test_bundles_cache_invalidates_on_modified_added_and_corrupt_runs(self):
        self._write("run-a", "Clock")
        self.assertEqual(server._bundles()[0][1].meta.app, "Clock")

        self._write("run-a", "Weather")
        got = server._bundles()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1].meta.app, "Weather")

        second = self._write("run-b", "Notes")
        self.assertEqual([rid for rid, _ in server._bundles()],
                         ["run-a", "run-b"])

        (second / "logcat.txt").unlink()
        self.assertEqual([rid for rid, _ in server._bundles()], ["run-a"])

    def test_bundles_cache_respects_a_replaced_reader(self):
        self._write("run-a", "Clock")
        server._bundles()
        sentinel = object()
        with patch.object(server, "read_bundle", new=lambda root: sentinel):
            got = server._bundles()
        self.assertEqual(got, [("run-a", sentinel)])


if __name__ == "__main__":
    unittest.main()
