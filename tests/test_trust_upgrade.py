"""Tests for feature_map.py, fuzz.py, metrics.py, and brief integration."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import critique
import emu_gate
import factory
import feature_map
import fuzz
import landing
import metrics


class _FakeFuzzDevice:
    def __init__(self, *, crash_on_step: int = 0, exit_on_step: int = 0, bad_xml: bool = False):
        self.crash_on_step = crash_on_step
        self.exit_on_step = exit_on_step
        self.bad_xml = bad_xml
        self.commands: list[tuple[str, ...]] = []
        self.key_count = 0
        self.launches = 0

    def run(self, *args, **kwargs) -> str:
        self.commands.append(tuple(str(a) for a in args))
        if len(args) >= 3 and args[0] == "shell" and args[1] == "input" and args[2] == "keyevent":
            self.key_count += 1
            return ""
        if len(args) >= 2 and args[0] == "shell" and args[1] in ("monkey", "am"):
            self.launches += 1
            return ""
        if args and args[0] == "logcat" and "-d" in args:
            if self.crash_on_step and self.key_count >= self.crash_on_step:
                return "E/AndroidRuntime: FATAL EXCEPTION: main (com.example.clock.debug)\n"
            return ""
        if len(args) >= 2 and args[0] == "shell" and args[1] == "dumpsys":
            if self.exit_on_step and self.key_count == self.exit_on_step:
                return "  mCurrentFocus=Window{123 u0 com.android.launcher3/Launcher}\n"
            return "  mCurrentFocus=Window{123 u0 com.example.clock.debug/MainActivity}\n"
        if len(args) >= 2 and args[0] == "shell" and args[1] == "cat":
            if self.bad_xml:
                return "<broken"
            return '<hierarchy rotation="0"><node text="Clock" /></hierarchy>'
        return ""

    def uiautomator_text(self) -> str:
        self.commands.append(("uiautomator_text",))
        if self.bad_xml:
            return "<broken"
        return '<hierarchy rotation="0"><node text="Clock" /></hierarchy>'


class FeatureMapTest(unittest.TestCase):
    def test_auto_extracts_activities_screens_keys_and_injects_into_briefs(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "Clock"
            (repo / "app" / "src" / "main" / "java" / "ui").mkdir(parents=True)
            (repo / "app" / "src" / "main" / "AndroidManifest.xml").write_text(
                '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
                '<application><activity android:name=".MainActivity"/></application></manifest>',
                encoding="utf-8",
            )
            (repo / "app" / "src" / "main" / "java" / "ui" / "AlarmScreen.kt").write_text(
                "@Composable\nfun AlarmScreen() { KeyEvent.KEYCODE_POUND; Key.DirectionDown }\n",
                encoding="utf-8",
            )
            (repo / "PLAN.md").write_text("# Clock\n## Alarms\n## Timers\n", encoding="utf-8")

            orig_dir = feature_map.FEATURE_MAPS_DIR
            feature_map.FEATURE_MAPS_DIR = tmp / "fmaps"
            try:
                ctx = feature_map.context_for("Clock", repo)
                self.assertIn(".MainActivity", ctx)
                self.assertIn("AlarmScreen", ctx)
                self.assertIn("POUND", ctx)
                self.assertIn("DirectionDown", ctx)
                self.assertIn("Alarms", ctx)
                self.assertTrue((tmp / "fmaps" / "Clock.md").is_file())

                pb = factory._planner_brief("Clock", repo, "Add snooze", tmp / "out.json")
                self.assertIn("App Feature Map", pb)
                self.assertIn("AlarmScreen", pb)

                wb = emu_gate.walk_brief(
                    "Clock", "emulator-5554", tmp / "run", repo,
                    "com.crowleysimon.clock.debug", "abc123", (), (), (),
                )
                self.assertIn("App Feature Map", wb)
                self.assertIn("AlarmScreen", wb)

                cb = critique.critique_brief(
                    "Clock", repo, "run1", ["0001.png"], {"Home": 1}, tmp / "inbox.json",
                )
                self.assertIn("App Feature Map", cb)
                self.assertIn("AlarmScreen", cb)

                # Curated FEATURE_MAP.md overrides auto-extraction
                (repo / "FEATURE_MAP.md").write_text("# Curated Clock Map\n- CustomFlow\n", encoding="utf-8")
                self.assertIn("Curated Clock Map", feature_map.context_for("Clock", repo))
            finally:
                feature_map.FEATURE_MAPS_DIR = orig_dir


class FuzzTest(unittest.TestCase):
    def test_fuzz_is_reproducible_and_passes_when_invariants_hold(self):
        dev1 = _FakeFuzzDevice()
        dev2 = _FakeFuzzDevice()
        r1 = fuzz.run_fuzz(dev1, "com.example.clock.debug", steps=12, seed=42, check_every=4, settle_s=0)
        r2 = fuzz.run_fuzz(dev2, "com.example.clock.debug", steps=12, seed=42, check_every=4, settle_s=0)
        self.assertTrue(r1.passed, r1.summary)
        self.assertEqual(r1.keys_sent, r2.keys_sent)
        self.assertEqual(r1.steps_run, 12)

    def test_fuzz_catches_logcat_crash(self):
        dev = _FakeFuzzDevice(crash_on_step=4)
        rep = fuzz.run_fuzz(dev, "com.example.clock.debug", steps=10, seed=1, check_every=5, settle_s=0)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.violations[0].rule_id, "no-crash-or-anr")

    def test_fuzz_allows_back_exit_with_clean_relaunch_but_flags_non_back_exit(self):
        dev_back = _FakeFuzzDevice(exit_on_step=2)
        rep_back = fuzz.run_fuzz(
            dev_back, "com.example.clock.debug",
            steps=4, seed=1, check_every=2, settle_s=0,
            key_weights=(("back", 1),),
        )
        self.assertTrue(rep_back.passed, rep_back.summary)
        self.assertGreaterEqual(dev_back.launches, 2)

        dev_ok = _FakeFuzzDevice(exit_on_step=2)
        rep_ok = fuzz.run_fuzz(
            dev_ok, "com.example.clock.debug",
            steps=4, seed=1, check_every=2, settle_s=0,
            key_weights=(("ok", 1),),
        )
        self.assertFalse(rep_ok.passed)
        self.assertEqual(rep_ok.violations[0].rule_id, "unexpected-exit")

    def test_fuzz_catches_malformed_xml(self):
        dev = _FakeFuzzDevice(bad_xml=True)
        rep = fuzz.run_fuzz(dev, "com.example.clock.debug", steps=5, seed=1, check_every=5, settle_s=0)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.violations[0].rule_id, "valid-ui-hierarchy")

    def test_fuzz_normalizes_activity_component_and_uses_uiautomator_text(self):
        dev = _FakeFuzzDevice()
        rep = fuzz.run_fuzz(
            dev, "com.example.clock.debug",
            activity="MainActivity", steps=5, seed=1, check_every=5, settle_s=0,
        )
        self.assertTrue(rep.passed, rep.summary)
        self.assertIn(
            ("shell", "am", "start", "-W", "-n", "com.example.clock.debug/.MainActivity"),
            dev.commands,
        )
        self.assertIn(("uiautomator_text",), dev.commands)
        self.assertFalse(
            any("/sdcard/foreman-fuzz.xml" in " ".join(c) for c in dev.commands),
            dev.commands,
        )


class MetricsTest(unittest.TestCase):
    def test_compute_aggregates_revert_rate_and_slop_rules(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ldir = tmp / "landings"
            rdir = tmp / "reverts"
            ldir.mkdir()
            rdir.mkdir()
            now = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
            ts = "2026-12-05T12:00:00Z"

            def _write_landing(lid, repo, status, mode="auto", tier="", undone="", findings=()):
                (ldir / f"{lid}.json").write_text(json.dumps({
                    "id": lid, "repo": repo, "base": "main", "from_branch": "foreman/work",
                    "pre": "aaa", "post": "bbb" if status == "passed" else "",
                    "commits": [{"sha": "bbb", "subject": "fix: x"}],
                    "status": status, "note": "", "gate": None,
                    "started": ts, "finished": ts, "mode": mode, "tier": tier,
                    "undone_sha": undone, "findings": list(findings),
                }), encoding="utf-8")

            _write_landing("Clock-1", "Clock", "passed", mode="auto")
            _write_landing("Clock-2", "Clock", "passed", mode="auto", undone="rev1")
            _write_landing("Weather-1", "Weather", "passed", mode="manual")
            _write_landing("Weather-2", "Weather", "failed", mode="auto", tier="slop", findings=[
                {"rule_id": "layer-boundary-ui-db"},
                {"rule_id": "global-scope-or-run-blocking"},
            ])

            data = metrics.compute(days=30, now=now, landings_dir=ldir, reverts_dir=rdir)
            self.assertEqual(data["passed"], 3)
            self.assertEqual(data["auto_passed"], 2)
            self.assertEqual(data["manual_passed"], 1)
            self.assertEqual(data["reverts"], 1)
            self.assertAlmostEqual(data["revert_rate_pct"], 33.33, places=2)
            self.assertEqual(data["slop_blocks"], 1)
            self.assertEqual(data["slop_by_rule"]["layer-boundary-ui-db"], 1)
            txt = metrics.format_report(data)
            self.assertIn("Revert rate:", txt)
            self.assertIn("layer-boundary-ui-db=1", txt)

    def test_compute_does_not_mutate_landing_globals_and_separates_discards_from_undos(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ldir = tmp / "landings"
            rdir = tmp / "reverts"
            ldir.mkdir()
            rdir.mkdir()
            now = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
            ts = "2026-12-05T12:00:00Z"

            (ldir / "Clock-1.json").write_text(json.dumps({
                "id": "Clock-1", "repo": "Clock", "base": "main", "from_branch": "foreman/work",
                "pre": "aaa", "post": "bbb", "commits": [{"sha": "bbb", "subject": "feat: a"}],
                "status": "passed", "note": "", "gate": None,
                "started": ts, "finished": ts, "mode": "auto", "undone_sha": "",
            }), encoding="utf-8")
            (ldir / "Clock-2.json").write_text(json.dumps({
                "id": "Clock-2", "repo": "Clock", "base": "main", "from_branch": "foreman/work",
                "pre": "bbb", "post": "ccc", "commits": [{"sha": "ccc", "subject": "feat: b"}],
                "status": "passed", "note": "", "gate": None,
                "started": ts, "finished": ts, "mode": "auto", "undone_sha": "rev_trunk_1",
            }), encoding="utf-8")
            # Two pre-land commit discards in reverts/
            for idx in (1, 2):
                (rdir / f"Clock-d{idx}.json").write_text(json.dumps({
                    "id": f"Clock-d{idx}", "repo": "Clock", "sha": f"sha{idx}",
                    "subject": "wip", "status": "reverted", "note": "", "at": ts,
                }), encoding="utf-8")

            sentinel_l = tmp / "sentinel_landings"
            sentinel_r = tmp / "sentinel_reverts"
            orig_l, orig_r = landing.LANDINGS_DIR, landing.REVERTS_DIR
            landing.LANDINGS_DIR = sentinel_l
            landing.REVERTS_DIR = sentinel_r
            try:
                # Mutate check: passing landings_dir/reverts_dir must NOT touch globals
                observed_globals = []
                orig_load = landing.load

                def spy_load(lid, **kw):
                    observed_globals.append((landing.LANDINGS_DIR, landing.REVERTS_DIR))
                    return orig_load(lid, **kw)

                landing.load = spy_load
                try:
                    data = metrics.compute(days=30, now=now, landings_dir=ldir, reverts_dir=rdir)
                finally:
                    landing.load = orig_load

                self.assertEqual(landing.LANDINGS_DIR, sentinel_l)
                self.assertEqual(landing.REVERTS_DIR, sentinel_r)
                self.assertTrue(observed_globals)
                for l_seen, r_seen in observed_globals:
                    self.assertEqual(l_seen, sentinel_l)
                    self.assertEqual(r_seen, sentinel_r)

                # Post-land undos (1) vs pre-land discards (2) are tracked separately
                self.assertEqual(data["passed"], 2)
                self.assertEqual(data["reverts"], 1)
                self.assertEqual(data["discards"], 2)
                self.assertAlmostEqual(data["revert_rate_pct"], 50.0, places=2)
                self.assertEqual(data["by_repo"]["Clock"]["reverts"], 1)
                self.assertEqual(data["by_repo"]["Clock"]["discards"], 2)
                self.assertAlmostEqual(data["by_repo"]["Clock"]["revert_rate_pct"], 50.0, places=2)
            finally:
                landing.LANDINGS_DIR = orig_l
                landing.REVERTS_DIR = orig_r


if __name__ == "__main__":
    unittest.main()
