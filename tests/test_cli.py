"""The CLI's thin edges: the brief must name the registry's repo path."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import sweepbridge  # noqa: F401 — first: puts sweep on sys.path
import registry
import state as sweep_state
from sweepbridge import Task, save_queue


def a_task(task_id="R:t1"):
    return Task(id=task_id, repo="R", rule_id="review", severity="S2",
                finding_id=task_id, summary="a defect on the home screen",
                evidence=(("shot", "run-1:0001", "the home screen"),),
                attempts=0, status="pending")


class BriefCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._queue = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        self._config = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.dir / "foreman.json"
        self.app = self.dir / "Elsewhere" / "MyApp"
        registry.CONFIG_PATH.write_text(json.dumps(
            {"apps": {"R": {"path": str(self.app)}}}), encoding="utf-8")
        save_queue("R", [a_task()])

    def tearDown(self):
        sweep_state.QUEUE_DIR = self._queue
        registry.CONFIG_PATH = self._config

    def test_brief_uses_the_registry_path_not_home_development(self):
        import foreman

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = foreman.cmd_brief(argparse.Namespace(repo="R", task="R:t1"))
        self.assertEqual(rc, 0)
        self.assertIn(str(self.app), out.getvalue())
        self.assertNotIn(str(Path.home() / "Development" / "R"), out.getvalue())

    def test_an_unknown_repo_is_refused_by_name(self):
        import foreman

        save_queue("Nope", [a_task("Nope:t1")])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = foreman.cmd_brief(argparse.Namespace(repo="Nope", task="Nope:t1"))
        self.assertEqual(rc, 1)
        self.assertIn("Nope", err.getvalue())


class RoamAdbDefaultTest(unittest.TestCase):
    def test_the_roam_adb_default_is_the_shared_constant(self):
        """--adb's default must come from appstate.ADB_DEFAULT, so the probe
        brief and the walker cannot drift to different paths."""
        import appstate
        import foreman
        from unittest.mock import patch

        seen = {}

        def fake(args):
            seen["adb"] = args.adb
            return 0

        real = foreman.cmd_roam
        foreman.cmd_roam = fake
        try:
            with patch.object(appstate, "ADB_DEFAULT", "/opt/android/adb",
                              create=True):
                rc = foreman.main(["roam", "--app", "R",
                                   "--app-root", "/tmp/r", "--pkg", "p",
                                   "--activity", "a", "--out", "/tmp/o",
                                   "--serial", "S"])
        finally:
            foreman.cmd_roam = real
        self.assertEqual(rc, 0)
        self.assertEqual(seen["adb"], "/opt/android/adb")


if __name__ == "__main__":
    unittest.main()
