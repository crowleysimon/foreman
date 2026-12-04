import tempfile
import unittest
from pathlib import Path

import sweepbridge  # noqa: F401 — must come first: it appends sweep to sys.path
import appstate
import fixqueue
import state as sweep_state
from decisions import make_decision
from reviewfindings import findings_from_confirmations
from fixqueue import queue_rows, sync_repo, task_source
from sweepbridge import load_queue, save_queue, Task


def confirm(note, shot_id, route="Home", run_id="run-1"):
    return make_decision(
        shot_id=shot_id, run_id=run_id, app="Clock", route=route,
        kind="confirm", note=note, at="2026-09-30T10:00:00Z",
    )


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        # Restore, don't reload: reload(sweep_state) re-executes sweep's state
        # module and creates a NEW RepoLock class, while sweepbridge.RepoLock
        # keeps the pre-reload class -- which breaks
        # test_sweepbridge.test_repo_lock_is_sweeps when it runs afterwards.
        self._saved = (
            sweep_state.QUEUE_DIR,
            sweep_state.FINDINGS_PATH,
            sweep_state.LOCKS_DIR,
        )
        sweep_state.QUEUE_DIR = self.dir / "queues"
        sweep_state.FINDINGS_PATH = self.dir / "findings.json"
        sweep_state.LOCKS_DIR = self.dir / "locks"

    def tearDown(self):
        (sweep_state.QUEUE_DIR,
         sweep_state.FINDINGS_PATH,
         sweep_state.LOCKS_DIR) = self._saved

    def findings_for(self, *notes_and_shots):
        fs, _ = findings_from_confirmations(
            "Clock", [confirm(n, s) for n, s in notes_and_shots]
        )
        return fs

    def test_a_finding_becomes_one_task(self):
        fs = self.findings_for(("Hint bar overlaps the nav bar", "run-1:0001"))
        tasks = sync_repo("Clock", fs)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].status, "pending")
        self.assertEqual(tasks[0].severity, "S2")

    def test_two_screens_one_bug_is_one_task(self):
        fs = self.findings_for(
            ("Hint bar overlaps the nav bar", "run-1:0001"),
            ("hint bar overlaps  the nav bar", "run-1:0007"),
        )
        self.assertEqual(len(sync_repo("Clock", fs)), 1)

    def test_task_source_distinguishes_review_from_sweep(self):
        fs = self.findings_for(("Hint bar overlaps the nav bar", "run-1:0001"))
        tasks = sync_repo("Clock", fs)
        self.assertEqual(task_source(tasks[0]), "review")
        audit = Task(id="Clock:s1-string", repo="Clock", rule_id="s5-string-resources",
                     severity="S2", finding_id="Clock:s5-string",
                     summary="hardcoded hint text", evidence=(),
                     attempts=0, status="pending")
        self.assertEqual(task_source(audit), "sweep")

    def test_provenance_source_maps_known_rules_and_keeps_the_raw_id(self):
        """The provenance vocabulary: the classifier names review and
        proposal; a rule it only buckets as sweep keeps its raw rule id, and
        an unmatched task is the empty string."""
        def task(rule_id):
            return Task(id="Clock:t1", repo="Clock", rule_id=rule_id,
                        severity="S2", finding_id="Clock:t1", summary="s",
                        evidence=(), attempts=0, status="done")

        self.assertEqual(fixqueue.provenance_source(task("review")), "review")
        self.assertEqual(fixqueue.provenance_source(task("proposal")),
                         "proposal")
        self.assertEqual(
            fixqueue.provenance_source(task("s5-string-resources")),
            "s5-string-resources")
        self.assertEqual(fixqueue.provenance_source(None), "")

    def test_sync_is_idempotent(self):
        fs = self.findings_for(("Hint bar overlaps the nav bar", "run-1:0001"))
        sync_repo("Clock", fs)
        sync_repo("Clock", fs)
        self.assertEqual(len(load_queue("Clock")), 1)

    def test_a_done_task_is_not_resurrected(self):
        """Constraint 12 — merge_queue's rule must survive foreman."""
        fs = self.findings_for(("Hint bar overlaps the nav bar", "run-1:0001"))
        first = sync_repo("Clock", fs)[0]
        from sweepbridge import advance
        advance("Clock", first.id, "done", attempts=1)
        sync_repo("Clock", fs)          # the same bug confirmed again
        after = load_queue("Clock")
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0].status, "done")
        self.assertEqual(after[0].attempts, 1)

    def test_a_rejected_task_is_never_resurrected(self):
        fs = self.findings_for(("Hint bar overlaps the nav bar", "run-1:0001"))
        first = sync_repo("Clock", fs)[0]
        from sweepbridge import advance
        advance("Clock", first.id, "rejected")
        sync_repo("Clock", fs)
        self.assertEqual(load_queue("Clock")[0].status, "rejected")

    def test_existing_sweep_tasks_survive(self):
        save_queue("Clock", [Task(
            id="Clock:s5-string", repo="Clock", rule_id="s5-string-resources",
            severity="S2", finding_id="Clock:s5-string",
            summary="hardcoded hint text", evidence=(), attempts=0,
            status="pending",
        )])
        fs = self.findings_for(("Hint bar overlaps the nav bar", "run-1:0001"))
        tasks = sync_repo("Clock", fs)
        self.assertEqual(len(tasks), 2)
        self.assertEqual({task_source(t) for t in tasks}, {"review", "sweep"})

    def test_queue_rows_carry_what_the_screen_needs(self):
        fs = self.findings_for(
            ("Hint bar overlaps the nav bar", "run-1:0001"),
            ("hint bar overlaps the nav bar", "run-1:0007"),
        )
        sync_repo("Clock", fs)
        rows = queue_rows("Clock")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["repo"], "Clock")
        self.assertEqual(row["source"], "review")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["citations"], 2)
        self.assertIn("hint bar", row["summary"])


class ProposalApprovalTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._queue = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"

    def tearDown(self):
        sweep_state.QUEUE_DIR = self._queue

    def a_proposal(self, title="Raise contrast"):
        from proposals import Proposal, Ref, make_id
        return Proposal(id=make_id("R", title), repo="R", title=title,
                        argument="2.1:1 vs 4.5:1",
                        refs=(Ref("run-1", "0001-home.png"),),
                        source="critique", priority="S2")

    def test_approval_queues_a_pending_proposal_task(self):
        tid = fixqueue.approve_proposal(self.a_proposal())
        tasks = load_queue("R")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].id, tid)
        self.assertEqual(tasks[0].status, "pending")
        self.assertEqual(fixqueue.task_source(tasks[0]), "proposal")

    def test_approving_twice_does_not_fork_or_resurrect(self):
        p = self.a_proposal()
        tid = fixqueue.approve_proposal(p)
        from sweepbridge import advance
        advance("R", tid, "done")
        self.assertEqual(fixqueue.approve_proposal(p), tid)
        tasks = load_queue("R")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].status, "done")
