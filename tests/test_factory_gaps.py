"""Tests covering autonomous anti-slop gate, program design, durable sessions, and classifier routing."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import autoland_review
import factory
import landing
import model_pool
import plans
import registry
import repair
import session_runner
from opencode_client import ServiceUnavailable
from proof import Step


class _ResumableClient:
    def __init__(self, *, alive_ids=(), fail_unavailable_times=0, out_path: Path | None = None, payload=None):
        self.alive_ids = set(alive_ids)
        self.fail_unavailable_times = fail_unavailable_times
        self.out_path = out_path
        self.payload = payload
        self.created: list[str] = []
        self.prompted: list[str] = []
        self._polls = 0

    def create_session(self, directory, title, model=None, permissions=None):
        sid = f"ses_new_{len(self.created) + 1}"
        self.created.append(sid)
        self.alive_ids.add(sid)
        return sid

    def prompt(self, sid, text):
        self.prompted.append(sid)

    def session(self, sid):
        if sid in self.alive_ids:
            return {"id": sid}
        raise ValueError("not found")

    def forms(self, sid, ok404=False):
        return []

    def permissions(self, sid, ok404=False):
        return []

    def messages(self, sid):
        self._polls += 1
        if self._polls <= self.fail_unavailable_times:
            raise ServiceUnavailable("flex pause")
        if self.out_path is not None and self.payload is not None:
            self.out_path.parent.mkdir(parents=True, exist_ok=True)
            self.out_path.write_text(json.dumps(self.payload), encoding="utf-8")
        return [{"type": "idle", "outcome": "succeeded"}]

    def interrupt(self, sid):
        pass


class DurableSessionAndClassifierTest(unittest.TestCase):
    def test_durable_session_resumes_alive_checkpoint_without_respawning(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_path = tmp / "session.json"
            out_path = tmp / "out.json"
            state_path.write_text(json.dumps({
                "session_id": "ses_existing",
                "attempt": 1,
                "title": "test",
                "status": "running",
            }), encoding="utf-8")

            client = _ResumableClient(
                alive_ids={"ses_existing"},
                out_path=out_path,
                payload={"ok": True},
            )
            res = session_runner.run_blocking_session(
                client,
                directory=tmp,
                title="test",
                brief="hello",
                permissions=[],
                model=None,
                out_path=out_path,
                parse_fn=lambda p: json.loads(p.read_text(encoding="utf-8")),
                timeout_s=5.0,
                poll_interval_s=0.01,
                state_path=state_path,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.session_id, "ses_existing")
            self.assertEqual(client.created, [])
            self.assertEqual(client.prompted, [])
            self.assertFalse(state_path.exists())

    def test_unavailable_grace_suspends_and_resumes_instead_of_aborting(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_path = tmp / "session.json"
            out_path = tmp / "out.json"
            client = _ResumableClient(
                fail_unavailable_times=2,
                out_path=out_path,
                payload={"ok": True},
            )
            res = session_runner.run_blocking_session(
                client,
                directory=tmp,
                title="test",
                brief="hello",
                permissions=[],
                model=None,
                out_path=out_path,
                parse_fn=lambda p: json.loads(p.read_text(encoding="utf-8")),
                timeout_s=5.0,
                poll_interval_s=0.01,
                state_path=state_path,
                unavailable_grace_s=1.0,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.value, {"ok": True})
            self.assertFalse(state_path.exists())

    def test_classifier_model_persists_and_routes_classifier_roles(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "foreman.json"
            cfg.write_text(json.dumps({"apps": {}, "model": "opencode-go/main-model"}), encoding="utf-8")
            ref = registry.save_classifier_model("opencode-go/fast-clf", path=cfg)
            self.assertEqual(ref, {"providerID": "opencode-go", "id": "fast-clf"})
            reg = registry.load(cfg)
            self.assertEqual(reg.effective_classifier_model(), ref)

            chosen, tier = model_pool.resolve_for_role(reg, "triage")
            self.assertEqual(tier, "classifier")
            self.assertEqual(chosen, ref)

            chosen2, tier2 = model_pool.resolve_for_role(reg, "auto_answer_proposer")
            self.assertEqual(tier2, "classifier")
            self.assertEqual(chosen2, ref)

            # Paid review roles still use reviewer model
            rev, rev_tier = model_pool.resolve_for_role(reg, "autoland_review")
            self.assertEqual(rev_tier, "paid")
            self.assertEqual(rev, reg.effective_reviewer_model())

            # Clearing classifier_model falls back cleanly
            registry.save_classifier_model(None, path=cfg)
            reg2 = registry.load(cfg)
            self.assertIsNone(reg2.effective_classifier_model())


class SlopIntegrationAndProgramDesignTest(unittest.TestCase):
    def test_repair_handles_slop_tier_and_formats_findings(self):
        rec = landing.Landing(
            id="Clock-1", repo="Clock", base="main", from_branch="foreman/work",
            pre="aaa", post="", commits=({"sha": "bbb", "subject": "fix(clock): test"},),
            status="failed", note="slop: 1 anti-slop blocker(s): [swallowed-exception] Foo.kt",
            gate=None, started="2026-12-05T00:00:00Z", finished="2026-12-05T00:01:00Z",
            mode="auto", tier="slop",
            findings=({"rule_id": "swallowed-exception", "severity": "blocker",
                       "file": "app/src/main/java/Foo.kt", "line": 42,
                       "summary": "Empty catch block swallows exception"},),
        )
        self.assertTrue(repair.repairable(rec))
        brief = repair.repair_brief("Clock", Path("/tmp/Clock"), rec)
        self.assertIn("Tier 2 Deterministic Anti-Slop Static Check failed", brief)
        self.assertIn("[swallowed-exception] app/src/main/java/Foo.kt:42", brief)

    def test_autoland_review_brief_includes_structural_slop_criteria(self):
        brief = autoland_review.review_brief(
            "Clock", Path("/tmp/Clock"), Path("/tmp/out.json"),
            diff_text="diff --git a/Foo.kt b/Foo.kt",
            commits=({"sha": "abc", "subject": "fix(clock): x"},),
            task_specs=("spec",),
            bundle_root=Path("/tmp/bundle"),
            check_summary="passed | static maintainability warnings: [god-function] Foo.kt:10",
        )
        self.assertIn("severe structural slop", brief)
        self.assertIn("shotgun-surgery", brief)
        self.assertIn("static maintainability warnings", brief)

    def test_factory_renders_program_design_section(self):
        md = factory._render_plan_markdown(
            "Alarm Snooze",
            "Add configurable snooze",
            [{"title": "Add SnoozePolicy", "summary": "Pure snooze model", "files": ["Snooze.kt"], "detail": "Write tests"}],
            program_design={
                "types_and_signatures": ["data class SnoozePolicy(val minutes: Int)"],
                "state_and_data_flow": "AlarmRepository -> AlarmViewModel -> AlarmScreen",
                "boundaries": ["Keep SnoozePolicy pure Kotlin"],
            },
        )
        self.assertIn("## Program Design", md)
        self.assertIn("`data class SnoozePolicy(val minutes: Int)`", md)
        self.assertIn("AlarmRepository -> AlarmViewModel -> AlarmScreen", md)
        self.assertIn("### Task 1: Add SnoozePolicy", md)

    def test_autoland_fails_fast_on_slop_before_running_gradle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo_dir = tmp / "Clock"
            repo_dir.mkdir()
            orig_landings = landing.LANDINGS_DIR
            landing.LANDINGS_DIR = tmp / "landings"
            try:
                subprocess.run(["git", "-C", str(repo_dir), "init", "-q", "-b", "main"], check=True)
                subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "test"], check=True)
                subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@t"], check=True)
                src = repo_dir / "app" / "src" / "main" / "java" / "Foo.kt"
                src.parent.mkdir(parents=True)
                src.write_text("fun ok() = 1\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo_dir), "commit", "-qm", "init"], check=True)

                subprocess.run(["git", "-C", str(repo_dir), "checkout", "-qb", "foreman/work"], check=True)
                src.write_text("fun bad() { try { ok() } catch (e: Exception) {} }\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo_dir), "commit", "-qm", "fix(clock): bad catch"], check=True)

                gradle_called = []
                def _run(cmd, cwd):
                    gradle_called.append(cmd)
                    return Step(command=" ".join(cmd), exit_code=0, stdout="", stderr="", test_count=1, failures=0)

                rec = landing.autoland(
                    "Clock", repo_dir, _run,
                    release_pkg="com.crowleysimon.clock",
                    client=None, model=None,
                )
                self.assertEqual(rec.status, "failed")
                self.assertEqual(rec.tier, "slop")
                self.assertEqual(gradle_called, [])
                self.assertTrue(any(f.get("rule_id") == "swallowed-exception" for f in rec.findings))
            finally:
                landing.LANDINGS_DIR = orig_landings


if __name__ == "__main__":
    unittest.main()
