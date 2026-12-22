import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import appstate
import budget
import fixqueue
import proposals
import registry as reg_mod
import usage


class BudgetConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._root = appstate.FOREMAN_ROOT
        self._cfg = reg_mod.CONFIG_PATH
        self._runs = budget.RUNS_DIR
        self._digests = budget.BUDGET_DIR
        appstate.FOREMAN_ROOT = self.dir
        reg_mod.CONFIG_PATH = self.dir / "foreman.json"
        budget.RUNS_DIR = self.dir / "budget_runs"
        budget.BUDGET_DIR = self.dir / "digests"

    def tearDown(self):
        appstate.FOREMAN_ROOT = self._root
        reg_mod.CONFIG_PATH = self._cfg
        budget.RUNS_DIR = self._runs
        budget.BUDGET_DIR = self._digests

    def test_config_roundtrip(self):
        cfg = budget.BudgetConfig(proposal_cap=3, cost_cap_usd=1.5)
        budget.save_config(cfg)
        loaded = budget.load_config()
        self.assertEqual(loaded.proposal_cap, 3)
        self.assertAlmostEqual(loaded.cost_cap_usd, 1.5)

    def test_select_pending_respects_cap(self):
        # minimal registry with one app
        r = reg_mod.Registry(apps={}, max_concurrent=2)
        chosen = budget.select_pending(r, budget.load_config())
        self.assertEqual(chosen, [])

    def test_auto_approve_policy(self):
        p_contract = proposals.Proposal(
            id="R:proposal:c", repo="R", title="t", argument="a",
            refs=(), source="contract-check", priority="S2", status="open",
            benefit="b", benefit_tier="high", effort="S", confidence="high")
        self.assertTrue(budget.auto_approve(p_contract, 0.7))
        # Cross-app propagations are unverified hypotheses and must not auto-approve.
        p_prop = proposals.Proposal(
            id="R:proposal:x", repo="R", title="t", argument="a",
            refs=(), source="propagation", priority="S2", status="open",
            benefit="b", benefit_tier="high", effort="S", confidence="high")
        self.assertFalse(budget.auto_approve(p_prop, 0.7))
        p2 = proposals.Proposal(
            id="R:proposal:y", repo="R", title="t2", argument="a",
            refs=(), source="critique", priority="S2", status="open",
            benefit="b", benefit_tier="high", effort="S", confidence="high")
        self.assertFalse(budget.auto_approve(p2, 0.7))


class BudgetRunTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._root = appstate.FOREMAN_ROOT
        self._cfg = reg_mod.CONFIG_PATH
        self._runs = budget.RUNS_DIR
        self._digests = budget.BUDGET_DIR
        self._pdir = proposals.PROPOSALS_DIR
        self._udir = usage.USAGE_DIR
        appstate.FOREMAN_ROOT = self.dir
        reg_mod.CONFIG_PATH = self.dir / "foreman.json"
        budget.RUNS_DIR = self.dir / "budget_runs"
        budget.BUDGET_DIR = self.dir / "digests"
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        usage.USAGE_DIR = self.dir / "usage"
        # create foreman.json
        (self.dir / "foreman.json").write_text(json.dumps({"apps": {}}))

    def tearDown(self):
        with budget._RUN_LOCK:
            budget._CURRENT_RUN = None
        appstate.FOREMAN_ROOT = self._root
        reg_mod.CONFIG_PATH = self._cfg
        budget.RUNS_DIR = self._runs
        budget.BUDGET_DIR = self._digests
        proposals.PROPOSALS_DIR = self._pdir
        usage.USAGE_DIR = self._udir

    def _seed_proposals(self, count: int = 3):
        app_dir = self.dir / "Clock"
        app_dir.mkdir(exist_ok=True)
        (self.dir / "foreman.json").write_text(json.dumps({
            "apps": {"Clock": {"path": str(app_dir), "package": "com.crowleysimon.clock"}},
        }))
        items = [
            proposals.Proposal(
                id=f"Clock:proposal:p{i}", repo="Clock", title=f"Proposal {i}",
                argument="arg", refs=(), source="contract-check", priority="S2",
                status="open", benefit="b", benefit_tier="high", effort="S",
                confidence="high",
            )
            for i in range(1, count + 1)
        ]
        proposals.save("Clock", items)
        return reg_mod.load()

    def test_run_once_writes_digest(self):
        reg = reg_mod.load()
        run = budget.run_once(reg)
        self.assertEqual(run["status"], "done")
        self.assertTrue(Path(run["digest_path"]).is_file())

    def test_run_once_with_reentrant_is_running_guard_does_not_deadlock(self):
        reg = reg_mod.load()
        run = budget.run_once(reg, guard=lambda: budget.is_running())
        self.assertEqual(run["status"], "done")
        self.assertFalse(budget.is_running())

    def test_start_run_uses_microsecond_run_id_and_writes_digest_atomically(self):
        reg = reg_mod.load()
        run = budget.start_run(reg)
        self.assertRegex(run["id"], r"^budget-\d{8}T\d{6}\d{6}Z$")
        digest = Path(run["digest_path"])
        self.assertTrue(digest.is_file())
        self.assertEqual([p.name for p in budget.BUDGET_DIR.iterdir()], [digest.name])

    def test_start_run_stops_when_cost_cap_exceeded(self):
        reg = self._seed_proposals(3)
        budget.save_config(budget.BudgetConfig(proposal_cap=10, cost_cap_usd=2.0, device_minutes_cap=30))
        approved = []
        # Baseline=1.0, iter1=2.0 (delta 1.0 < 2.0), iter2=3.5 (delta 2.5 >= 2.0)
        costs = iter([1.0, 2.0, 3.5, 3.5])

        def fake_report(_days=0, **_kw):
            return {"totals": {"cost_usd": next(costs)}}

        def fake_approve(p):
            approved.append(p.id)
            return f"task-{p.id}"

        with patch.object(usage, "report", side_effect=fake_report), \
                patch.object(fixqueue, "approve_proposal", side_effect=fake_approve):
            run = budget.start_run(reg)

        self.assertEqual(run["status"], "done")
        self.assertEqual(run["stopped_reason"], "cost_cap")
        self.assertEqual(run["approved"], 1)
        self.assertEqual(len(approved), 1)
        self.assertGreaterEqual(run["cost_usd"], 2.0)

    def test_start_run_stops_when_device_minutes_cap_exceeded(self):
        reg = self._seed_proposals(3)
        budget.save_config(budget.BudgetConfig(proposal_cap=10, cost_cap_usd=50.0, device_minutes_cap=5))
        approved = []
        # Start=100.0s, iter1=160.0s (1.0m < 5m), iter2=400.0s (5.0m >= 5m)
        ticks = iter([100.0, 160.0, 400.0, 400.0])

        def fake_approve(p):
            approved.append(p.id)
            return f"task-{p.id}"

        with patch.object(budget.time, "monotonic", side_effect=ticks), \
                patch.object(fixqueue, "approve_proposal", side_effect=fake_approve):
            run = budget.start_run(reg)

        self.assertEqual(run["status"], "done")
        self.assertEqual(run["stopped_reason"], "device_minutes_cap")
        self.assertEqual(run["approved"], 1)
        self.assertEqual(len(approved), 1)
        self.assertGreaterEqual(run["device_minutes"], 5.0)

    def test_start_run_honors_abort_run_mid_loop_and_preserves_aborted_status(self):
        reg = self._seed_proposals(3)
        approved = []

        def fake_approve(p):
            approved.append(p.id)
            self.assertTrue(budget.abort_run())
            return f"task-{p.id}"

        with patch.object(fixqueue, "approve_proposal", side_effect=fake_approve):
            run = budget.start_run(reg)

        self.assertEqual(run["status"], "aborted")
        self.assertEqual(run["approved"], 1)
        self.assertEqual(len(approved), 1)
        persisted = json.loads((budget.RUNS_DIR / f"{run['id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["status"], "aborted")
        self.assertFalse(budget.is_running())

    def test_start_run_finally_does_not_clear_replacement_current_run(self):
        reg = self._seed_proposals(1)
        other_run = {"id": "budget-replacement", "status": "running"}

        def fake_approve(p):
            self.assertTrue(budget.abort_run())
            with budget._RUN_LOCK:
                budget._CURRENT_RUN = other_run
            return f"task-{p.id}"

        with patch.object(fixqueue, "approve_proposal", side_effect=fake_approve):
            run = budget.start_run(reg)

        self.assertEqual(run["status"], "aborted")
        with budget._RUN_LOCK:
            self.assertIs(budget._CURRENT_RUN, other_run)

    def test_reconcile_interrupted_fails_stale_running_and_skips_active_run(self):
        budget.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        appstate.write_json(budget.RUNS_DIR / "budget-active.json", {
            "id": "budget-active", "status": "running",
            "started": "2026-12-22T00:00:00Z", "finished": "",
        })
        appstate.write_json(budget.RUNS_DIR / "budget-stale.json", {
            "id": "budget-stale", "status": "running",
            "started": "2026-12-21T00:00:00Z", "finished": "",
        })
        appstate.write_json(budget.RUNS_DIR / "budget-done.json", {
            "id": "budget-done", "status": "done",
            "started": "2026-12-20T00:00:00Z", "finished": "2026-12-20T00:01:00Z",
        })
        with budget._RUN_LOCK:
            budget._CURRENT_RUN = {"id": "budget-active", "status": "running"}

        repaired = budget.reconcile_interrupted()
        self.assertEqual(repaired, 1)

        stale = json.loads((budget.RUNS_DIR / "budget-stale.json").read_text(encoding="utf-8"))
        self.assertEqual(stale["status"], "failed")
        self.assertTrue(stale["finished"])
        self.assertEqual(stale["error"], "interrupted by server restart")

        active = json.loads((budget.RUNS_DIR / "budget-active.json").read_text(encoding="utf-8"))
        self.assertEqual(active["status"], "running")

        done = json.loads((budget.RUNS_DIR / "budget-done.json").read_text(encoding="utf-8"))
        self.assertEqual(done["status"], "done")

        self.assertEqual(budget.reconcile_interrupted(), 0)


if __name__ == "__main__":
    unittest.main()
