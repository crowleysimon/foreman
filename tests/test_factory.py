"""Tests for factory.py — new-app bootstrap and feature/milestone planner."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import appstate
import batch
import factory
import landing
import plans
import registry
import repair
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
        self.sessions[sid] = {"messages": [], "permissions": permissions or []}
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
        self._bdir = batch.BATCH_DIR
        batch.BATCH_DIR = self.tmp / "batches"
        self._rdir = repair.REPAIR_DIR
        repair.REPAIR_DIR = self.tmp / "repairs"
        self._ldir = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.tmp / "landings"
        registry.CONFIG_PATH.write_text(json.dumps({"apps": {}}), encoding="utf-8")

    def tearDown(self):
        registry.CONFIG_PATH = self._cfg
        factory.FACTORY_DIR = self._fdir
        sweep_state.QUEUE_DIR = self._qdir
        plans.STATE_DIR = self._pdir
        batch.BATCH_DIR = self._bdir
        repair.REPAIR_DIR = self._rdir
        landing.LANDINGS_DIR = self._ldir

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
        self.assertEqual(len(client.sessions), 1)
        perms = next(iter(client.sessions.values()))["permissions"]
        self.assertEqual(
            perms,
            appstate.read_only_permissions(app, extra_dirs=(factory.FACTORY_DIR,)),
        )
        self.assertNotIn(appstate.development_permission(), perms)
        self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, perms)
        self.assertFalse(
            any(r.get("action") == "shell" and r.get("effect") == "allow" for r in perms)
        )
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

    def test_plan_feature_refuses_active_batch_repair_and_landing(self):
        app = self._init_git_app("Clock", "com.crowleysimon.clock")
        plan_json = {
            "slug": "active-check",
            "title": "Active Check",
            "tasks": [{"title": "T", "summary": "s", "files": [], "detail": "d"}],
        }

        # Live batch entry in each active state refuses before planner starts
        for state in ("starting", "running", "parked", "proving"):
            b = batch.Batch(
                id=f"Clock-{state}",
                repo="Clock",
                started="2026-12-22T00:00:00Z",
                entries=(batch.Entry(
                    task_id="t1", repo="Clock", status=state, note="", proof=None,
                ),),
                gate=None,
            )
            batch.save(b)
            client = _FakePlannerClient([plan_json])
            job = factory.plan_feature(
                "Clock", app, "Add feature", client, None, poll_interval_s=0.01,
            )
            self.assertEqual(job.status, "failed", state)
            self.assertIn("batch", job.note.lower())
            self.assertEqual(client.sessions, {})
            (batch.BATCH_DIR / f"{b.id}.json").unlink()

        # Active repair refuses before planner starts
        rep = repair.Repair(
            id="Clock-rep-1", repo="Clock", session_id="s1", status="running",
            note="", question=None, started="2026-12-22T00:00:00Z", landing="l1",
        )
        repair.save(rep)
        client_rep = _FakePlannerClient([plan_json])
        job_rep = factory.plan_feature(
            "Clock", app, "Add feature", client_rep, None, poll_interval_s=0.01,
        )
        self.assertEqual(job_rep.status, "failed")
        self.assertIn("repair", job_rep.note.lower())
        self.assertEqual(client_rep.sessions, {})
        (repair.REPAIR_DIR / f"{rep.id}.json").unlink()

        # Active landing refuses before planner starts
        rec = landing.new_record(
            "Clock", "main", "foreman/work", "aaa", (), mode="auto",
        )
        client_land = _FakePlannerClient([plan_json])
        job_land = factory.plan_feature(
            "Clock", app, "Add feature", client_land, None, poll_interval_s=0.01,
        )
        self.assertEqual(job_land.status, "failed")
        self.assertIn("landing", job_land.note.lower())
        self.assertEqual(client_land.sessions, {})
        (landing.LANDINGS_DIR / f"{rec.id}.json").unlink()

        # Race window: batch becomes active while planner session runs
        class _StartingMidRunClient(_FakePlannerClient):
            def prompt(self, sid, text):
                batch.save(batch.Batch(
                    id="Clock-race",
                    repo="Clock",
                    started="2026-12-22T00:00:00Z",
                    entries=(batch.Entry(
                        task_id="t1", repo="Clock", status="starting",
                        note="", proof=None,
                    ),),
                    gate=None,
                ))
                super().prompt(sid, text)

        import runner
        job_race = factory.plan_feature(
            "Clock", app, "Add feature", _StartingMidRunClient([plan_json]),
            None, poll_interval_s=0.01,
        )
        self.assertEqual(job_race.status, "failed")
        self.assertIn("batch", job_race.note.lower())
        self.assertFalse(runner.worktree_path("Clock").exists())

    def test_plan_feature_refuses_dirty_managed_worktree(self):
        import runner
        app = self._init_git_app("Clock", "com.crowleysimon.clock")
        wt = runner.ensure_worktree("Clock", app)
        (wt / "PLAN.md").write_text("active session wip\n", encoding="utf-8")
        plan_json = {
            "slug": "dirty-wt",
            "title": "Dirty WT",
            "tasks": [{"title": "T", "summary": "s", "files": [], "detail": "d"}],
        }
        client = _FakePlannerClient([plan_json])
        job = factory.plan_feature(
            "Clock", app, "Add feature", client, None, poll_interval_s=0.01,
        )
        self.assertEqual(job.status, "failed")
        self.assertIn("clean", job.note.lower())
        self.assertEqual((wt / "PLAN.md").read_text(encoding="utf-8"), "active session wip\n")
        plans_dir = wt / "docs" / "plans"
        self.assertFalse(plans_dir.exists() and any(plans_dir.iterdir()))
        runner.cleanup_worktree("Clock", app)

    def test_plan_feature_fails_and_cleans_up_on_git_status_error(self):
        from unittest.mock import patch
        import runner
        app = self._init_git_app("Clock", "com.crowleysimon.clock")
        plan_json = {
            "slug": "status-err",
            "title": "Status Err",
            "tasks": [{"title": "T", "summary": "s", "files": [], "detail": "d"}],
        }
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if (isinstance(cmd, list) and "status" in cmd and "--porcelain" in cmd
                    and "--" in cmd):
                return subprocess.CompletedProcess(
                    cmd, 128, stdout="", stderr="fatal: index corrupt"
                )
            return real_run(cmd, *args, **kwargs)

        with patch.object(factory.subprocess, "run", side_effect=fake_run):
            job = factory.plan_feature(
                "Clock", app, "Add feature", _FakePlannerClient([plan_json]),
                None, poll_interval_s=0.01,
            )
        self.assertEqual(job.status, "failed")
        self.assertIn("status", job.note.lower())
        wt = runner.worktree_path("Clock")
        st = real_run(["git", "-C", str(wt), "status", "--porcelain"],
                      capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(st, "")
        runner.cleanup_worktree("Clock", app)

    def test_plan_feature_commit_failure_unstages_and_cleans_or_restores_plan_file(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        import runner
        app = self._init_git_app("Clock", "com.crowleysimon.clock")
        wt = runner.ensure_worktree("Clock", app)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        real_run = subprocess.run

        # 1) Newly created file: commit raises CalledProcessError -> unstage + unlink
        new_slug = "new-commit-fail"
        new_rel = f"docs/plans/{today}-{new_slug}.md"
        plan_new = {
            "slug": new_slug,
            "title": "New Fail",
            "tasks": [{"title": "T", "summary": "s", "files": [], "detail": "d"}],
        }

        def fail_commit_cpe(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "commit" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="hook failed")
            return real_run(cmd, *args, **kwargs)

        with patch.object(factory.subprocess, "run", side_effect=fail_commit_cpe):
            job_new = factory.plan_feature(
                "Clock", app, "Add new", _FakePlannerClient([plan_new]),
                None, poll_interval_s=0.01,
            )
        self.assertEqual(job_new.status, "failed")
        self.assertFalse((wt / new_rel).exists())
        self.assertEqual(
            real_run(["git", "-C", str(wt), "status", "--porcelain"],
                     capture_output=True, text=True, check=True).stdout.strip(),
            "",
        )
        self.assertEqual(
            real_run(["git", "-C", str(wt), "diff", "--cached", "--name-only"],
                     capture_output=True, text=True, check=True).stdout.strip(),
            "",
        )

        # 2) Pre-existing committed file: commit raises TimeoutExpired -> unstage + restore
        old_slug = "existing-commit-fail"
        old_rel = f"docs/plans/{today}-{old_slug}.md"
        old_abs = wt / old_rel
        old_abs.parent.mkdir(parents=True, exist_ok=True)
        original_text = "# Original Plan\n\nKeep me.\n"
        old_abs.write_text(original_text, encoding="utf-8")
        real_run(["git", "-C", str(wt), "add", "--", old_rel], check=True)
        real_run(["git", "-C", str(wt), "commit", "-qm", "docs: seed plan"], check=True)

        plan_old = {
            "slug": old_slug,
            "title": "Overwrite Fail",
            "tasks": [{"title": "T2", "summary": "s", "files": [], "detail": "d"}],
        }

        def fail_commit_timeout(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "commit" in cmd:
                raise subprocess.TimeoutExpired(cmd, 30)
            return real_run(cmd, *args, **kwargs)

        with patch.object(factory.subprocess, "run", side_effect=fail_commit_timeout):
            job_old = factory.plan_feature(
                "Clock", app, "Update old", _FakePlannerClient([plan_old]),
                None, poll_interval_s=0.01,
            )
        self.assertEqual(job_old.status, "failed")
        self.assertTrue(old_abs.is_file())
        self.assertEqual(old_abs.read_text(encoding="utf-8"), original_text)
        self.assertEqual(
            real_run(["git", "-C", str(wt), "status", "--porcelain"],
                     capture_output=True, text=True, check=True).stdout.strip(),
            "",
        )
        self.assertEqual(
            real_run(["git", "-C", str(wt), "diff", "--cached", "--name-only"],
                     capture_output=True, text=True, check=True).stdout.strip(),
            "",
        )
        runner.cleanup_worktree("Clock", app)

    def test_reconcile_interrupted_marks_running_jobs_failed_and_skips_aux_files(self):
        factory.FACTORY_DIR.mkdir(parents=True, exist_ok=True)
        running = factory.FactoryJob(
            id="Clock-run1", repo="Clock", prompt="Add alarm",
            status="running", started="2026-12-22T00:00:00Z",
        )
        done = factory.FactoryJob(
            id="Clock-done1", repo="Clock", prompt="Add timer",
            status="done", started="2026-12-22T00:00:00Z",
            finished="2026-12-22T00:01:00Z",
        )
        factory.save_job(running)
        factory.save_job(done)
        # Auxiliary plan/session files must not be touched or counted.
        plan_aux = factory.FACTORY_DIR / "Clock-run1-plan.json"
        plan_aux.write_text(json.dumps({"status": "running", "tasks": []}), encoding="utf-8")
        sess_aux = factory.FACTORY_DIR / "Clock-run1-session.json"
        sess_aux.write_text(json.dumps({"session_id": "s1", "status": "running"}), encoding="utf-8")

        repaired = factory.reconcile_interrupted()
        self.assertEqual(repaired, 1)

        reloaded = factory.load_job("Clock-run1")
        self.assertEqual(reloaded.status, "failed")
        self.assertTrue(reloaded.finished)
        self.assertEqual(reloaded.error, "interrupted by server restart")
        self.assertEqual(reloaded.note, "interrupted by server restart")
        raw = json.loads((factory.FACTORY_DIR / "Clock-run1.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["error"], "interrupted by server restart")

        self.assertEqual(factory.load_job("Clock-done1").status, "done")
        self.assertEqual(json.loads(plan_aux.read_text(encoding="utf-8"))["status"], "running")
        self.assertEqual(json.loads(sess_aux.read_text(encoding="utf-8"))["status"], "running")

        # Running a second time is a no-op.
        self.assertEqual(factory.reconcile_interrupted(), 0)


if __name__ == "__main__":
    unittest.main()
