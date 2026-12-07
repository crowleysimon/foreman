"""Tests for commit-hygiene rules, guidelines lookup, and git identity preservation."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import appstate
import factory
import registry
import repair
import runner
import state as sweep_state
from proof import Step


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=env,
    )
    return res.stdout.strip()


class CommitMessageHygieneTest(unittest.TestCase):
    def test_with_title_formats_conventional_subject_and_trailer(self):
        msg = runner.format_commit_message(
            "Clock",
            "Clock:review:abcd1234",
            "  Keep   hint bar\npinned above IME  ",
        )
        lines = msg.splitlines()
        self.assertEqual(lines[0], "fix: Keep hint bar pinned above IME")
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "Foreman-Task: Clock:review:abcd1234")
        self.assertLessEqual(len(lines[0]), 80)

    def test_empty_title_with_proposal_id_uses_clean_fallback(self):
        msg = runner.format_commit_message("Browser", "Browser:proposal:9f8e7d6c5b", "")
        lines = msg.splitlines()
        self.assertEqual(lines[0], "fix: apply verified fix")
        self.assertNotIn("proposal:", lines[0])
        self.assertEqual(lines[2], "Foreman-Task: Browser:proposal:9f8e7d6c5b")

    def test_title_strips_leading_proposal_prefix(self):
        msg = runner.format_commit_message(
            "Weather",
            "Weather:proposal:deadbeef",
            "Weather:proposal:deadbeef: Restore hourly wind units",
        )
        self.assertEqual(
            msg.splitlines()[0],
            "fix: Restore hourly wind units",
        )

    def test_strips_redundant_repo_scope_and_keeps_component_scopes(self):
        self.assertEqual(
            runner.format_commit_message("Settings", "Settings:t1", "fix(panel): Fix tile focus").splitlines()[0],
            "fix: Fix tile focus",
        )
        self.assertEqual(
            runner.format_commit_message("Sudoku", "Sudoku:t1", "fix(games): Fix grid wrap").splitlines()[0],
            "fix: Fix grid wrap",
        )
        self.assertEqual(
            runner.format_commit_message("Weather", "Weather:t1", "fix(weather): Restore wind units").splitlines()[0],
            "fix: Restore wind units",
        )
        self.assertEqual(
            runner.format_commit_message("Weather", "Weather:t2", "fix(radar): Preserve paused frame on zoom").splitlines()[0],
            "fix(radar): Preserve paused frame on zoom",
        )
        self.assertEqual(
            runner.format_commit_message("Weather", "Weather:t3", "Locations: mark fallback active place").splitlines()[0],
            "fix(locations): mark fallback active place",
        )

    def test_infers_feat_and_preserves_explicit_types(self):
        self.assertEqual(
            runner.format_commit_message("Settings", "Settings:t1", "Add focus ring to quick tiles").splitlines()[0],
            "feat: Add focus ring to quick tiles",
        )
        self.assertEqual(
            runner.format_commit_message("Weather", "Weather:t2", "test(licence): wait for async load").splitlines()[0],
            "test(licence): wait for async load",
        )

    def test_truncates_subject_over_80_chars_and_preserves_trailer(self):
        exact_80 = "fix: " + "a" * 75
        self.assertEqual(
            runner.format_commit_message("notes", "", exact_80),
            exact_80,
        )
        long_title = "Preserve cursor position across configuration changes and screen rotation events in editor"
        msg = runner.format_commit_message("notes", "notes:proposal:123456", long_title)
        subject = msg.splitlines()[0]
        self.assertLessEqual(len(subject), 80)
        self.assertTrue(subject.startswith("fix: "))
        self.assertTrue(subject.endswith("..."))
        self.assertIn("\n\nForeman-Task: notes:proposal:123456", msg)

    def test_omits_trailer_when_task_id_empty(self):
        msg = runner.format_commit_message("Clock", "", "Fix alarm label")
        self.assertEqual(msg, "fix: Fix alarm label")
        self.assertNotIn("Foreman-Task:", msg)

    def test_prove_from_tree_commits_clean_subject_with_trailer(self):
        repo = Path(tempfile.mkdtemp()) / "Settings"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "work")
        _git(repo, "config", "user.email", "t@t")
        _git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n", encoding="utf-8")
        _git(repo, "add", "X.kt")
        _git(repo, "commit", "-qm", "init")
        (repo / "X.kt").write_text("two\n", encoding="utf-8")

        calls = []

        def fake_run(cmd, cwd):
            calls.append(cmd)
            red = len(calls) == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=1, failures=1 if red else 0)

        runner.prove_from_tree(
            "Settings",
            "Settings:proposal:cafebabe",
            repo,
            fake_run,
            test_name="PanelTest",
            commit_title="Add focus ring to quick tiles",
        )
        subj = _git(repo, "log", "-1", "--format=%s")
        body = _git(repo, "log", "-1", "--format=%b")
        self.assertEqual(subj, "feat: Add focus ring to quick tiles")
        self.assertEqual(body, "Foreman-Task: Settings:proposal:cafebabe")

    def test_repair_brief_enforces_conventional_commit_hygiene(self):
        from landing import Landing
        rec = Landing(
            id="Settings-1", repo="Settings", base="main", from_branch="foreman/work",
            pre="deadbeef", post="", commits=(), status="failed",
            note="gate: test failed", gate=None,
            started="2026-12-01T00:00:00Z", finished="2026-12-01T00:01:00Z",
        )
        brief = repair.repair_brief("Settings", Path("/tmp/Settings"), rec)
        self.assertIn("<=80 chars", brief)
        self.assertIn("never use the repo/app name", brief)
        self.assertIn("proposal:<hash>", brief)
        self.assertIn("ses_...", brief)


class GuidelinesPathTest(unittest.TestCase):
    def test_prefers_family_ui_guidelines_and_falls_back_to_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "family" / "guidelines.md"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("legacy", encoding="utf-8")
            self.assertEqual(appstate.guidelines_path(root), legacy)

            preferred = root / "family-ui" / "docs" / "guidelines.md"
            preferred.parent.mkdir(parents=True)
            preferred.write_text("preferred", encoding="utf-8")
            self.assertEqual(appstate.guidelines_path(root), preferred)


class FactoryGitIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        self.dev.mkdir()
        self._cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        self._qdir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        registry.CONFIG_PATH.write_text(json.dumps({"apps": {}}), encoding="utf-8")

    def tearDown(self):
        registry.CONFIG_PATH = self._cfg
        sweep_state.QUEUE_DIR = self._qdir

    def _make_scaffold(self, name: str, pkg: str) -> Path:
        root = self.dev / name
        (root / "app").mkdir(parents=True)
        (root / "gradlew").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (root / "PLAN.md").write_text(f"# {name}\n", encoding="utf-8")
        (root / "settings.gradle.kts").write_text(f'rootProject.name = "{name}"\n', encoding="utf-8")
        (root / "app" / "build.gradle.kts").write_text(
            f'android {{\n    defaultConfig {{\n        applicationId = "{pkg}"\n    }}\n    buildTypes {{\n        release {{\n        }}\n    }}\n}}\ndependencies {{\n}}\n',
            encoding="utf-8",
        )
        return root

    def test_bootstrap_preserves_configured_git_identity(self):
        app_dir = self._make_scaffold("Calendar", "com.crowleysimon.calendar")
        global_cfg = self.tmp / "gitconfig"
        global_cfg.write_text("[user]\n\tname = Ada Lovelace\n\temail = ada@example.org\n", encoding="utf-8")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(global_cfg), "GIT_CONFIG_NOSYSTEM": "1"}
        with mock.patch.dict(os.environ, env, clear=True):
            factory.bootstrap_app("Calendar", self.dev)
        self.assertEqual(_git(app_dir, "log", "-1", "--format=%an <%ae>", env=env), "Ada Lovelace <ada@example.org>")
        local_name = subprocess.run(
            ["git", "-C", str(app_dir), "config", "--local", "user.name"],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(local_name.returncode, 0)

    def test_bootstrap_sets_fallback_identity_when_unconfigured(self):
        app_dir = self._make_scaffold("Email", "com.crowleysimon.email")
        empty_cfg = self.tmp / "empty_gitconfig"
        empty_cfg.write_text("", encoding="utf-8")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(empty_cfg), "GIT_CONFIG_NOSYSTEM": "1"}
        with mock.patch.dict(os.environ, env, clear=True):
            factory.bootstrap_app("Email", self.dev)
        self.assertEqual(_git(app_dir, "log", "-1", "--format=%an <%ae>", env=env), "foreman <foreman@local>")


if __name__ == "__main__":
    unittest.main()
