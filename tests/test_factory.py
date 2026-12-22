"""Tests for factory.py — new-app bootstrap and feature/milestone planner."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import factory
import plans
import registry
import state as sweep_state
from opencode_client import ServiceError
from sweepbridge import load_queue


class _FakePlannerClient:
    def __init__(self, outputs, *, transient_404=False):
        self.outputs = list(outputs)
        self.transient_404 = transient_404
        self._seq = 0
        self._calls: dict[str, int] = {}
        self.sessions: dict[str, dict] = {}
        self.interrupted: list[str] = []

    def create_session(self, repo_path, title, model=None, permissions=None):
        self._seq += 1
        sid = f"fac_ses_{self._seq}"
        self.sessions[sid] = {"messages": []}
        return sid

    def prompt(self, sid, text):
        out_path = None
        for ln in text.splitlines():
            if ln.startswith("Output file:"):
                out_path = Path(ln.split(":", 1)[1].strip())
                break
        if self.outputs:
            item = self.outputs.pop(0)
            if item == "__ERROR__":
                self.sessions[sid]["err"] = True
                return
            if item is not None and out_path is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    item if isinstance(item, str) else json.dumps(item),
                    encoding="utf-8",
                )
        self.sessions[sid]["messages"].append({"type": "idle", "outcome": "succeeded"})

    def session(self, sid):
        return {"id": sid}

    def messages(self, sid):
        if self.sessions[sid].get("err"):
            raise ServiceError(500, "boom")
        self._calls[sid] = self._calls.get(sid, 0) + 1
        if self.transient_404 and self._calls[sid] == 1:
            raise ServiceError(404, "transient")
        return self.sessions[sid]["messages"]

    def forms(self, sid, ok404=False):
        return []

    def permissions(self, sid, ok404=False):
        return []

    def interrupt(self, sid):
        self.interrupted.append(sid)


class FactoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        self.dev.mkdir()
        self._cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        self._fdir = factory.FACTORY_DIR
        factory.FACTORY_DIR = self.tmp / "factory_runs"
        self._qdir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        self._pdir = plans.STATE_DIR
        plans.STATE_DIR = self.tmp / "plans_state"
        registry.CONFIG_PATH.write_text(json.dumps({"apps": {}}), encoding="utf-8")

    def tearDown(self):
        registry.CONFIG_PATH = self._cfg
        factory.FACTORY_DIR = self._fdir
        sweep_state.QUEUE_DIR = self._qdir
        plans.STATE_DIR = self._pdir

    def _make_scaffold_app(self, name: str, pkg: str) -> Path:
        root = self.dev / name
        (root / "app").mkdir(parents=True)
        (root / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (root / "PLAN.md").write_text(f"# {name}\n\n## Milestones\n1. 0.1 — MVP\n", encoding="utf-8")
        (root / "settings.gradle.kts").write_text(
            f'rootProject.name = "{name}"\ninclude(":app")\n',
            encoding="utf-8",
        )
        (root / "app" / "build.gradle.kts").write_text(
            f'android {{\n    defaultConfig {{\n        applicationId = "{pkg}"\n    }}\n    buildTypes {{\n        release {{\n        }}\n    }}\n}}\ndependencies {{\n    implementation(libs.androidx.core.ktx)\n}}\n',
            encoding="utf-8",
        )
        return root

    def test_discover_unregistered_and_bootstrap_app_wires_gradle_git_and_registry(self):
        cal = self._make_scaffold_app("Calendar", "com.crowleysimon.calendar")
        unreg = factory.discover_unregistered(registry.load(), self.dev)
        self.assertEqual([u["name"] for u in unreg], ["Calendar"])

        res = factory.bootstrap_app("Calendar", self.dev, serial="MTK123")
        self.assertEqual(res["name"], "Calendar")
        self.assertEqual(res["package"], "com.crowleysimon.calendar")
        self.assertTrue((cal / ".git").is_dir())
        settings_txt = (cal / "settings.gradle.kts").read_text(encoding="utf-8")
        self.assertIn('File(it, "family-ui")', settings_txt)
        self.assertIn('substitute(module("com.crowleysimon.family:family-ui"))', settings_txt)
        gradle_txt = (cal / "app" / "build.gradle.kts").read_text(encoding="utf-8")
        self.assertIn('applicationIdSuffix = ".debug"', gradle_txt)
        self.assertIn('implementation("com.crowleysimon.family:family-ui")', gradle_txt)
        reg = registry.load()
        self.assertIn("Calendar", reg.apps)
        self.assertEqual(reg.apps["Calendar"].package, "com.crowleysimon.calendar")
        self.assertEqual(reg.apps["Calendar"].serial, "MTK123")
        # Git working tree is clean on main
        br = subprocess.run(["git", "-C", str(cal), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(br, "main")
        self.assertEqual(factory.discover_unregistered(reg, self.dev), [])

    def test_plan_feature_writes_plan_markdown_and_queues_plan_tasks(self):
        app = self._make_scaffold_app("Clock", "com.crowleysimon.clock")
        registry.CONFIG_PATH.write_text(
            json.dumps({"apps": {"Clock": {"path": str(app), "package": "com.crowleysimon.clock"}}}),
            encoding="utf-8",
        )
        plan_json = {
            "slug": "pomodoro-mode",
            "title": "Pomodoro Timer Mode",
            "tasks": [
                {
                    "title": "Add Pomodoro state machine",
                    "summary": "Add 25/5 Pomodoro cycle state to TimerViewModel",
                    "files": ["app/src/main/java/TimerViewModel.kt"],
                    "detail": "Implement pure state transitions and unit tests.",
                },
                {
                    "title": "Expose Pomodoro toggle in TimerScreen",
                    "summary": "Wire # key and HintBar toggle for Pomodoro mode",
                    "files": ["app/src/main/java/TimerScreen.kt"],
                    "detail": "Add string resources and Robolectric test.",
                },
            ],
        }
        client = _FakePlannerClient([plan_json], transient_404=True)
        job = factory.plan_feature(
            "Clock", app, "Add a 25/5 Pomodoro mode toggled via # key",
            client, None, queue_tasks=True, poll_interval_s=0.01,
        )
        self.assertEqual(job.status, "done", job.note)
        plan_file = app / job.plan_path
        self.assertTrue(plan_file.is_file())
        content = plan_file.read_text(encoding="utf-8")
        self.assertIn("### Task 1: Add Pomodoro state machine", content)
        self.assertIn("### Task 2: Expose Pomodoro toggle in TimerScreen", content)
        self.assertEqual(len(job.queued_tasks), 2)
        q = load_queue("Clock")
        self.assertEqual(len(q), 2)
        self.assertEqual(q[0].rule_id, "plan-task")

        # Planner error interrupts and records failed job
        bad_client = _FakePlannerClient(["__ERROR__"])
        bad_job = factory.plan_feature(
            "Clock", app, "Broken request", bad_client, None, poll_interval_s=0.01,
        )
        self.assertEqual(bad_job.status, "failed")
        self.assertEqual(len(bad_client.interrupted), 1)

    def test_bootstrap_rejects_dot_and_traversal_names(self):
        for bad in (".", "..", "../other", ".hidden"):
            with self.assertRaises(ValueError):
                factory.bootstrap_app(bad, self.dev, config_path=registry.CONFIG_PATH)

    def _init_git_app(self, name: str, pkg: str) -> Path:
        app = self._make_scaffold_app(name, pkg)
        subprocess.run(["git", "-C", str(app), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(app), "config", "user.name", "t"], check=True)
        subprocess.run(["git", "-C", str(app), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(app), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(app), "commit", "-qm", "init"], check=True)
        return app

    def test_plan_feature_acquires_repolock_and_refuses_dirty_git_repo(self):
        from sweepbridge import RepoLock
        app = self._init_git_app("Clock", "com.crowleysimon.clock")
        plan_json = {
            "slug": "snooze-mode",
            "title": "Snooze Mode",
            "tasks": [{"title": "Add snooze", "summary": "s", "files": [], "detail": "d"}],
        }

        # Held RepoLock fails cleanly before invoking planner
        client_locked = _FakePlannerClient([plan_json])
        with RepoLock("Clock", blocking=False):
            locked_job = factory.plan_feature(
                "Clock", app, "Add snooze", client_locked, None, poll_interval_s=0.01,
            )
        self.assertEqual(locked_job.status, "failed")
        self.assertIn("lock", locked_job.note.lower())
        self.assertEqual(client_locked.sessions, {})

        # Dirty git repo fails cleanly before invoking planner
        (app / "PLAN.md").write_text("dirty change\n", encoding="utf-8")
        client_dirty = _FakePlannerClient([plan_json])
        dirty_job = factory.plan_feature(
            "Clock", app, "Add snooze", client_dirty, None, poll_interval_s=0.01,
        )
        self.assertEqual(dirty_job.status, "failed")
        self.assertIn("clean", dirty_job.note.lower())
        self.assertEqual(client_dirty.sessions, {})
        self.assertEqual((app / "PLAN.md").read_text(encoding="utf-8"), "dirty change\n")

    def test_plan_feature_on_clean_git_repo_commits_plan_in_worktree_leaving_main_clean(self):
        import runner
        app = self._init_git_app("Clock", "com.crowleysimon.clock")
        plan_json = {
            "slug": "pomodoro-wt",
            "title": "Pomodoro WT",
            "tasks": [{"title": "Add state", "summary": "s", "files": ["A.kt"], "detail": "d"}],
        }
        client = _FakePlannerClient([plan_json])
        job = factory.plan_feature(
            "Clock", app, "Add pomodoro", client, None, queue_tasks=True, poll_interval_s=0.01,
        )
        self.assertEqual(job.status, "done", job.note)
        # Primary checkout stays completely clean on main (no untracked plan file!)
        br = subprocess.run(["git", "-C", str(app), "rev-parse", "--abbrev-ref", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
        st = subprocess.run(["git", "-C", str(app), "status", "--porcelain"],
                            capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(br, "main")
        self.assertEqual(st, "")
        self.assertFalse((app / job.plan_path).exists())
        # Plan file lives cleanly committed in the managed worktree on foreman/work
        wt = runner.worktree_path("Clock")
        self.assertTrue((wt / job.plan_path).is_file())
        self.assertEqual(
            subprocess.run(["git", "-C", str(wt), "status", "--porcelain"],
                           capture_output=True, text=True, check=True).stdout.strip(),
            "",
        )
        self.assertEqual(len(job.queued_tasks), 1)
        runner.cleanup_worktree("Clock", app)


if __name__ == "__main__":
    unittest.main()
