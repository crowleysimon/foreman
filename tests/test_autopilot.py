"""Tests for autopilot.py — bounded autonomous polish & bug-hunting loop."""
from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import autopilot
import batch as batch_mod
import budget
import critique
import probe
import registry
import state as sweep_state
from sweepbridge import Task, load_queue, save_queue


class AutopilotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        self._state = autopilot.AUTOPILOT_STATE_PATH
        autopilot.AUTOPILOT_STATE_PATH = self.tmp / "autopilot_state.json"
        self._batch = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.tmp / "batches"
        self._queue = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.tmp / "probes"
        self._crit = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        (self.tmp / "Clock").mkdir(exist_ok=True)
        (self.tmp / "Notes").mkdir(exist_ok=True)
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.tmp / "Clock"), "package": "com.crowleysimon.clock"},
                "Notes": {"path": str(self.tmp / "Notes"), "package": "com.crowleysimon.notes"},
                "Plain": {"path": str(self.tmp / "Plain")},
            },
        }), encoding="utf-8")

    def tearDown(self):
        registry.CONFIG_PATH = self._cfg
        autopilot.AUTOPILOT_STATE_PATH = self._state
        batch_mod.BATCH_DIR = self._batch
        sweep_state.QUEUE_DIR = self._queue
        probe.PROBES_DIR = self._probes
        critique.CRITIQUE_DIR = self._crit

    def test_config_defaults_off_and_roundtrips_with_validation(self):
        cfg = autopilot.load_config()
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.off_peak_only)
        self.assertAlmostEqual(cfg.user_reserve_pct, 40.0)
        self.assertAlmostEqual(cfg.min_free_gb, 10.0)

        saved = autopilot.save_config(dataclasses.replace(cfg, enabled=True, user_reserve_pct=30.0))
        self.assertTrue(saved.enabled)
        self.assertAlmostEqual(autopilot.load_config().user_reserve_pct, 30.0)

        with self.assertRaises(ValueError):
            autopilot.update_config({"user_reserve_pct": -1})
        with self.assertRaises(ValueError):
            autopilot.update_config({"user_reserve_pct": 99})
        with self.assertRaises(ValueError):
            autopilot.update_config({"enabled": "yes"})
        with self.assertRaises(ValueError):
            autopilot.update_config({"min_free_gb": float("nan")})

    def test_gate_status_enforces_disabled_peak_disk_and_go_quota(self):
        import quota
        off_peak = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)  # Saturday off-peak
        peak = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)       # Wednesday 02:00 UTC peak
        reg_go = registry.Registry(
            apps={}, model=registry.parse_model("opencode-go/deepseek-v4.1-flash"),
        )
        ok_q = quota.QuotaEvaluation(
            available=True, paid_allowed=True, reason="ok", user_reserve_pct=40.0,
            day="2026-11-28", rolling={}, weekly={}, monthly={},
        )
        blocked_q = quota.QuotaEvaluation(
            available=True, paid_allowed=False, reason="monthly daily pace reached",
            user_reserve_pct=40.0, day="2026-11-28", rolling={}, weekly={}, monthly={},
        )

        # Disabled
        ok, reason = autopilot.gate_status(autopilot.AutopilotConfig(enabled=False), reg_go, now=off_peak, free_gb=40.0, quota_eval=ok_q)
        self.assertFalse(ok)
        self.assertIn("disabled", reason)

        # Peak hours
        cfg = autopilot.AutopilotConfig(enabled=True, off_peak_only=True, user_reserve_pct=40.0, min_free_gb=10.0)
        ok_p, r_p = autopilot.gate_status(cfg, reg_go, now=peak, free_gb=40.0, quota_eval=ok_q)
        self.assertFalse(ok_p)
        self.assertIn("peak", r_p)

        # Low disk
        ok_d, r_d = autopilot.gate_status(cfg, reg_go, now=off_peak, free_gb=8.5, quota_eval=ok_q)
        self.assertFalse(ok_d)
        self.assertIn("disk", r_d)

        # Go quota pace blocked
        ok_qres, r_q = autopilot.gate_status(cfg, reg_go, now=off_peak, free_gb=40.0, quota_eval=blocked_q)
        self.assertFalse(ok_qres)
        self.assertIn("monthly", r_q)

        # All clear
        ok_go, r_go = autopilot.gate_status(cfg, reg_go, now=off_peak, free_gb=40.0, quota_eval=ok_q)
        self.assertTrue(ok_go)
        self.assertEqual(r_go, "active")

    def test_today_usage_measures_real_batch_entries_and_costs(self):
        today = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)
        b_today = batch_mod.new_batch("Clock", ["Clock:t1", "Clock:t2"], "2026-11-26T08:00:00Z")
        b_today = dataclasses.replace(b_today, entries=(
            dataclasses.replace(b_today.entries[0], status="done", cost=0.45),
            dataclasses.replace(b_today.entries[1], status="running", cost=0.15),
        ))
        batch_mod.save(b_today)
        b_old = batch_mod.new_batch("Clock", ["Clock:old"], "2026-11-25T23:00:00Z")
        b_old = dataclasses.replace(b_old, entries=(
            dataclasses.replace(b_old.entries[0], status="done", cost=9.99),
        ))
        batch_mod.save(b_old)

        usage = autopilot.today_usage(now=today)
        self.assertEqual(usage["date"], "2026-11-26")
        self.assertEqual(usage["tasks"], 2)
        self.assertAlmostEqual(usage["cost_usd"], 0.60, places=2)

    def test_budget_due_respects_daily_and_weekly_cadence_and_idempotency(self):
        sat_3am = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)   # Saturday 03:00 UTC
        fri_3am = datetime(2026, 11, 27, 3, 0, tzinfo=timezone.utc)   # Friday 03:00 UTC

        wcfg = budget.BudgetConfig(period="weekly", run_day="saturday", run_hour_utc=2)
        self.assertFalse(autopilot.budget_due(wcfg, {}, now=fri_3am))
        due, key = autopilot.budget_due(wcfg, {}, now=sat_3am), autopilot.budget_period_key(wcfg, now=sat_3am)
        self.assertTrue(due)
        self.assertFalse(autopilot.budget_due(wcfg, {"last_budget_period": key}, now=sat_3am))

        dcfg = budget.BudgetConfig(period="daily", run_hour_utc=2)
        self.assertTrue(autopilot.budget_due(dcfg, {}, now=fri_3am))
        dkey = autopilot.budget_period_key(dcfg, now=fri_3am)
        self.assertFalse(autopilot.budget_due(dcfg, {"last_budget_period": dkey}, now=fri_3am))

    def test_pick_bug_task_prioritizes_s1_over_s2_s3_and_blocks_after_3_attempts(self):
        reg = registry.load()
        save_queue("Clock", [
            Task(id="Clock:s3", repo="Clock", rule_id="s3-rule", severity="S3", finding_id="f3", summary="low", evidence=(), attempts=0, status="pending"),
            Task(id="Clock:bad", repo="Clock", rule_id="s1-rule", severity="S1", finding_id="fb", summary="stuck", evidence=(), attempts=3, status="pending"),
        ])
        save_queue("Notes", [
            Task(id="Notes:s1", repo="Notes", rule_id="s1-rule", severity="S1", finding_id="f1", summary="urgent", evidence=(), attempts=0, status="pending"),
        ])
        picked = autopilot.pick_bug_task(reg, busy=set())
        self.assertIsNotNone(picked)
        self.assertEqual(picked[0], "Notes")
        self.assertEqual(picked[1].id, "Notes:s1")
        # Clock:bad with attempts >= 3 should have been advanced to blocked
        self.assertEqual(next(t for t in load_queue("Clock") if t.id == "Clock:bad").status, "blocked")

    def test_pick_hunt_and_critique_candidates(self):
        reg = registry.load()
        now = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)
        cfg = autopilot.AutopilotConfig(enabled=True, hunt_enabled=True, hunt_interval_hours=24)

        # Clock hunted 2h ago, Notes never hunted -> Notes wins; Plain has no package -> skipped
        st = {"last_hunt": {"Clock": "2026-11-26T12:00:00Z"}}
        self.assertEqual(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=now), "Notes")

        # Both recently hunted -> None
        st2 = {"last_hunt": {"Clock": "2026-11-26T12:00:00Z", "Notes": "2026-11-26T13:00:00Z"}}
        self.assertIsNone(autopilot.pick_hunt_candidate(reg, set(), st2, cfg, now=now))

        # Un-critiqued bundle surfaces for critique
        fake_bundle = object()
        got = autopilot.pick_critique_candidate(
            reg, set(), {"last_critiqued_bundle": {"Clock": "run-old"}},
            latest_bundle_fn=lambda r: ("run-new", fake_bundle) if r == "Clock" else None,
        )
        self.assertEqual(got, ("Clock", "run-new", fake_bundle))

    def test_pick_critique_candidate_reuses_preloaded_critiques_and_bundles(self):
        from unittest.mock import patch
        reg = registry.load()
        fake_bundle = object()
        with patch.object(critique, "load_all",
                          side_effect=AssertionError("critiques must be reused")):
            got = autopilot.pick_critique_candidate(
                reg, set(), {},
                latest_bundle_fn=lambda r: (_ for _ in ()).throw(
                    AssertionError("bundles must be preloaded")),
                critiques=[],
                latest_bundles={"Clock": ("run-new", fake_bundle)},
            )
        self.assertEqual(got, ("Clock", "run-new", fake_bundle))

    def test_hunt_skips_unchanged_head_sha(self):
        from unittest.mock import patch
        cfg = autopilot.AutopilotConfig(enabled=True, off_peak_only=False)
        reg = registry.load()
        now = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)
        st = {"last_hunt_sha": {"Clock": "aaa111", "Notes": "bbb222"}}
        with patch.object(autopilot, "_repo_head_sha", lambda p: "aaa111" if "Clock" in str(p) else "bbb222"):
            self.assertIsNone(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=now))
        with patch.object(autopilot, "_repo_head_sha", lambda p: "aaa111" if "Clock" in str(p) else "ccc333"):
            self.assertEqual(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=now), "Notes")

    def test_pick_hunt_candidate_skips_head_probe_when_no_sha_tracking_applies(self):
        from unittest.mock import patch
        cfg = autopilot.AutopilotConfig(enabled=True, hunt_enabled=True,
                                        hunt_interval_hours=24, off_peak_only=False)
        reg = registry.load()
        now = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)
        with patch.object(autopilot, "_repo_head_sha",
                          side_effect=AssertionError("unneeded git probe")):
            picked = autopilot.pick_hunt_candidate(reg, set(), {}, cfg, now=now)
        self.assertIn(picked, ("Clock", "Notes"))

    def test_repo_head_sha_matches_git_head_for_loose_packed_detached_and_dirty(self):
        import subprocess
        repo = self.tmp / "HeadRepo"
        repo.mkdir()
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        (repo / "f.txt").write_text("one\n")
        git("add", "f.txt")
        git("commit", "-qm", "init")
        expected = git("rev-parse", "--short", "HEAD")
        self.assertEqual(autopilot._repo_head_sha(repo), expected)
        git("pack-refs", "--all")
        self.assertEqual(autopilot._repo_head_sha(repo), expected)
        git("checkout", "-q", "--detach")
        expected_detached = git("rev-parse", "--short", "HEAD")
        self.assertEqual(autopilot._repo_head_sha(repo), expected_detached)
        (repo / "loose.txt").write_text("x")
        self.assertEqual(autopilot._repo_head_sha(repo), expected_detached + "+dirty")

    def test_repo_head_sha_honours_custom_abbrev(self):
        import subprocess
        repo = self.tmp / "AbbrevRepo"
        repo.mkdir()
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        git("config", "core.abbrev", "9")
        (repo / "f.txt").write_text("one\n")
        git("add", "f.txt")
        git("commit", "-qm", "init")
        expected = git("rev-parse", "--short", "HEAD")
        self.assertEqual(len(expected), 9)
        self.assertEqual(autopilot._repo_head_sha(repo), expected)

    def test_pick_hunt_candidate_keeps_dirty_head_identity_stable(self):
        import subprocess
        from unittest.mock import patch
        repo = self.tmp / "Clock"
        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        (repo / "f.txt").write_text("one\n")
        git("add", "f.txt")
        git("commit", "-qm", "init")
        (repo / "dirty.txt").write_text("x")
        cfg = autopilot.AutopilotConfig(enabled=True, hunt_enabled=True, hunt_interval_hours=24)
        reg = registry.load()
        now = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)
        head = autopilot._repo_head_sha(repo)
        self.assertTrue(head.endswith("+dirty"))
        st = {"last_hunt_sha": {"Clock": head},
              "last_hunt": {"Notes": "2026-11-26T13:00:00Z"}}
        self.assertIsNone(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=now))
        # Once dirt is gone the identity changes and Clock is huntable again.
        (repo / "dirty.txt").unlink()
        self.assertNotEqual(head, autopilot._repo_head_sha(repo))

    def test_pick_hunt_candidate_skips_missing_dir_and_retries_failed_probe_once_per_sha(self):
        from unittest.mock import patch
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.tmp / "Clock"), "package": "com.crowleysimon.clock"},
                "Vanished": {"path": str(self.tmp / "Vanished"), "package": "com.crowleysimon.vanished"},
            },
        }), encoding="utf-8")
        reg = registry.load()
        cfg = autopilot.AutopilotConfig(enabled=True, hunt_enabled=True, hunt_interval_hours=24)

        # Vanished dir is skipped; Clock has 1 failed probe at sha1 10 min ago -> wait 30m backoff
        t0 = datetime(2026, 12, 4, 2, 0, 0, tzinfo=timezone.utc)
        probe.save(probe.Probe(
            id="Clock-p1", app="Clock", session_id="s1", status="failed",
            note="bundle invalid", question=None, started="2026-12-04T01:45:00Z",
            bundle="probe-Clock-1", error_kind="invalid_bundle",
            finished="2026-12-04T01:50:00Z", build_sha="sha1",
        ))
        st = {"last_hunt": {"Clock": "2026-12-04T01:45:00Z"}}
        with patch.object(autopilot, "_repo_head_sha", lambda p: "sha1"):
            self.assertIsNone(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=t0))
            # After 40 min -> retried once even though last_hunt < 24h
            t40 = datetime(2026, 12, 4, 2, 30, 0, tzinfo=timezone.utc)
            self.assertEqual(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=t40), "Clock")
            # Second failed probe at same sha1 -> locked out until new commit
            probe.save(probe.Probe(
                id="Clock-p2", app="Clock", session_id="s2", status="failed",
                note="bundle invalid again", question=None, started="2026-12-04T02:30:00Z",
                bundle="probe-Clock-2", error_kind="invalid_bundle",
                finished="2026-12-04T02:35:00Z", build_sha="sha1",
            ))
            t90 = datetime(2026, 12, 4, 3, 20, 0, tzinfo=timezone.utc)
            self.assertIsNone(autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=t90))

    def test_pick_hunt_retry_respects_newer_last_hunt_after_failed_preflight(self):
        from unittest.mock import patch
        reg = registry.load()
        cfg = autopilot.AutopilotConfig(enabled=True, hunt_enabled=True, hunt_interval_hours=24)

        # Clock had 1 failed probe at sha1 40 min ago, then a failed preflight 5 min ago
        # (which stamped last_hunt without creating a second Probe record).
        probe.save(probe.Probe(
            id="Clock-p1", app="Clock", session_id="s1", status="failed",
            note="bundle invalid", question=None, started="2026-12-04T01:45:00Z",
            bundle="probe-Clock-1", error_kind="invalid_bundle",
            finished="2026-12-04T01:50:00Z", build_sha="sha1",
        ))
        st = {
            "last_hunt": {
                "Clock": "2026-12-04T02:25:00Z",
                "Notes": "2026-12-04T02:25:00Z",
            },
        }
        t_5m_after_preflight = datetime(2026, 12, 4, 2, 30, 0, tzinfo=timezone.utc)
        t_35m_after_preflight = datetime(2026, 12, 4, 3, 0, 0, tzinfo=timezone.utc)
        with patch.object(autopilot, "_repo_head_sha", lambda p: "sha1"):
            self.assertIsNone(
                autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=t_5m_after_preflight),
                "must back off after a failed preflight on the 1-retry path",
            )
            self.assertEqual(
                autopilot.pick_hunt_candidate(reg, set(), st, cfg, now=t_35m_after_preflight),
                "Clock",
            )

    def test_update_state_retains_last_prune_and_prune_due_is_false(self):
        autopilot.update_state(lambda s: s.__setitem__("last_prune", "2026-12-22T00:00:00Z"))
        st = autopilot.load_state()
        self.assertEqual(st.get("last_prune"), "2026-12-22T00:00:00Z")
        self.assertFalse(
            autopilot.prune_due(st, now=datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc))
        )

    def test_gate_status_and_shift_mode_agree_on_hard_vs_paid_blocks(self):
        import model_pool
        import quota

        orig_state = model_pool.STATE_PATH
        model_pool.STATE_PATH = self.tmp / "mp.json"
        try:
            off_peak = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
            peak = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)
            reg = registry.Registry(
                apps={},
                model=registry.parse_model("opencode-go/deepseek-v4.1-flash"),
                free_pool=(registry.parse_model("opencode/free-a"),),
                free_pool_mode="manual",
            )
            ok_q = quota.QuotaEvaluation(
                available=True, paid_allowed=True, reason="ok", user_reserve_pct=40.0,
                day="2026-11-28", rolling={}, weekly={}, monthly={},
            )
            blocked_q = quota.QuotaEvaluation(
                available=True, paid_allowed=False, reason="monthly pace reached",
                user_reserve_pct=40.0, day="2026-11-28", rolling={}, weekly={}, monthly={},
            )

            # Hard blocks stay paused even when free_peak_shift=True
            disabled_cfg = autopilot.AutopilotConfig(enabled=False, free_peak_shift=True)
            self.assertEqual(
                autopilot.gate_status(disabled_cfg, reg, now=off_peak, free_gb=50.0, quota_eval=ok_q),
                (False, "disabled"),
            )
            self.assertEqual(
                autopilot.shift_mode(disabled_cfg, reg, now=off_peak, free_gb=50.0, quota_eval=ok_q),
                ("paused", "disabled"),
            )
            low_disk_cfg = autopilot.AutopilotConfig(enabled=True, min_free_gb=10.0, free_peak_shift=True)
            g_ok, g_reason = autopilot.gate_status(low_disk_cfg, reg, now=off_peak, free_gb=2.0, quota_eval=ok_q)
            s_mode, s_reason = autopilot.shift_mode(low_disk_cfg, reg, now=off_peak, free_gb=2.0, quota_eval=ok_q)
            self.assertFalse(g_ok)
            self.assertEqual(s_mode, "paused")
            self.assertEqual(g_reason, s_reason)

            # Paid blocks shift to free_only when enabled, or match gate_status reason when disabled
            peak_cfg = autopilot.AutopilotConfig(enabled=True, off_peak_only=True, free_peak_shift=False)
            self.assertEqual(
                autopilot.gate_status(peak_cfg, reg, now=peak, free_gb=50.0, quota_eval=ok_q),
                (False, "paused: overtime peak hours"),
            )
            self.assertEqual(
                autopilot.shift_mode(peak_cfg, reg, now=peak, free_gb=50.0, quota_eval=ok_q),
                ("paused", "paused: overtime peak hours"),
            )
            quota_shift_cfg = autopilot.AutopilotConfig(enabled=True, free_peak_shift=True)
            self.assertEqual(
                autopilot.gate_status(quota_shift_cfg, reg, now=off_peak, free_gb=50.0, quota_eval=blocked_q),
                (False, "paused: monthly pace reached"),
            )
            self.assertEqual(
                autopilot.shift_mode(quota_shift_cfg, reg, now=off_peak, free_gb=50.0, quota_eval=blocked_q),
                ("free_only", "free-only: monthly pace reached"),
            )
        finally:
            model_pool.STATE_PATH = orig_state


if __name__ == "__main__":
    unittest.main()
