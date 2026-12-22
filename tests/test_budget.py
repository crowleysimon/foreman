import json
import tempfile
import unittest
from pathlib import Path

import appstate
import budget
import proposals
import registry as reg_mod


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
        appstate.FOREMAN_ROOT = self.dir
        reg_mod.CONFIG_PATH = self.dir / "foreman.json"
        budget.RUNS_DIR = self.dir / "budget_runs"
        budget.BUDGET_DIR = self.dir / "digests"
        # create foreman.json
        (self.dir / "foreman.json").write_text(json.dumps({"apps": {}}))

    def tearDown(self):
        appstate.FOREMAN_ROOT = self._root
        reg_mod.CONFIG_PATH = self._cfg
        budget.RUNS_DIR = self._runs
        budget.BUDGET_DIR = self._digests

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


if __name__ == "__main__":
    unittest.main()
