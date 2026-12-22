import dataclasses
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

import sweepbridge  # noqa: F401 — first: puts sweep on sys.path
import state as sweep_state
import batch as batch_mod
import model_pool
import registry
import runner
from batch import Entry, new_batch
from dispatch import (_set_if, abort_entry, brief_for, poll_once, prove_entry,
                      reconcile, start_entry)
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceError, ServiceInfo
from proof import Step
from sweepbridge import RepoLock, Task, load_queue, save_queue


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True).stdout


def a_task(task_id="t1", summary="hint bar overlaps the nav bar"):
    return Task(id=task_id, repo="R", rule_id="review", severity="S2",
                finding_id=task_id, summary=summary,
                evidence=(("shot", "run-1:0001", summary),),
                attempts=0, status="pending")


class BriefTest(unittest.TestCase):
    def test_the_brief_names_the_task_the_repo_and_the_defect(self):
        b = brief_for(a_task(), Path("/tmp/R"))
        self.assertIn("t1", b)
        self.assertIn("hint bar overlaps the nav bar", b)
        self.assertIn("R", b)

    def test_the_brief_carries_the_binding_rules(self):
        b = brief_for(a_task(), Path("/tmp/R")).lower()
        self.assertIn("@ignore", b)
        self.assertIn("lint", b)
        self.assertIn("fail", b)   # the red-green requirement
        self.assertIn("already fixed", b)

    def test_the_brief_invites_questions_via_the_question_tool(self):
        b = brief_for(a_task(), Path("/tmp/R"))
        self.assertIn("question", b)

    def test_the_proposal_brief_says_implement_not_fix(self):
        from sweepbridge import Task
        task = Task(id="R:proposal:abcd1234ef", repo="R", rule_id="proposal",
                    severity="S2", finding_id="R:proposal:abcd1234ef",
                    summary="Raise contrast",
                    evidence=(("argument", "R:proposal:abcd1234ef",
                               "2.1:1 vs 4.5:1"),),
                    attempts=0, status="pending")
        b = brief_for(task, Path("/tmp/R"))
        self.assertIn("improvement", b.lower())
        self.assertIn("Raise contrast", b)
        self.assertIn("2.1:1", b)
        self.assertIn(".foreman-test", b)

    def test_the_plan_task_brief_carries_plan_context(self):
        from sweepbridge import Task
        task = Task(id="plan:abc", repo="R", rule_id="plan-task", severity="S2",
                    finding_id="plan:abc", summary="Add feature X",
                    evidence=(("plan_file", "docs/superpowers/plans/p.md",
                               "Task 1 context body"),),
                    attempts=0, status="pending")
        b = brief_for(task, Path("/tmp/R"))
        self.assertIn("Add feature X", b)
        self.assertIn("docs/superpowers/plans/p.md", b)
        self.assertIn("Task 1 context body", b)


class ProveCycleTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        save_queue("R", [a_task()])
        self.repo = self.dir / "R"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))
        self.b = new_batch("R", ["t1"], "2026-10-04T10:00:00Z")
        batch_mod.save(self.b)
        self.red_calls = 0

    def tearDown(self):
        runner.cleanup_worktree("R", self.repo)
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir

    def proof_run(self, cmd, path):
        """Honest red-green: the revert is the only red run. The restore and
        both gate runs happen with the fix in place, so they pass."""
        self.red_calls += 1
        red = self.red_calls == 1
        return Step(command=" ".join(cmd), exit_code=1 if red else 0, stdout="",
                    stderr="", test_count=8, failures=3 if red else 0)

    def an_editing_agent(self, sid):
        """The session's turn edits the file in the worktree, then goes idle succeeded."""
        (runner.worktree_path("R") / "X.kt").write_text("two\n")
        self.fake.turn(sid)

    def test_a_green_cycle_lands_done_and_marks_the_queue(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.an_editing_agent(sid)
        b = poll_once(self.b.id, self.client)
        self.assertEqual(b.entries[0].status, "proving")
        b = prove_entry(self.b.id, "t1", self.client, self.proof_run, self.repo)
        self.assertEqual(b.entries[0].status, "done", b.entries[0].note)
        self.assertIsNotNone(b.entries[0].proof)
        self.assertEqual(load_queue("R")[0].status, "done")
        got = batch_mod.load(self.b.id)
        self.assertTrue(got.gate["passed"])
        commands = [r["command"] for r in got.gate["runs"]]
        self.assertEqual(len(commands), 2)
        self.assertIn(":app:testDebugUnitTest", commands[0])
        self.assertIn(":app:lintDebug", commands[1])

    def test_a_failed_gate_is_recorded_and_fed_back(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.an_editing_agent(sid)
        poll_once(self.b.id, self.client)
        calls = {"n": 0}

        def red_then_gate_fails(cmd, path):
            calls["n"] += 1
            if calls["n"] == 1:                    # the revert: honest red
                return Step(command=" ".join(cmd), exit_code=1, stdout="",
                            stderr="", test_count=8, failures=3)
            if calls["n"] == 2:                    # the restore: green
                return Step(command=" ".join(cmd), exit_code=0, stdout="",
                            stderr="", test_count=8, failures=0)
            return Step(command=" ".join(cmd), exit_code=1, stdout="",
                        stderr="", test_count=8, failures=2)  # the gate

        b = prove_entry(self.b.id, "t1", self.client, red_then_gate_fails,
                        self.repo)
        self.assertEqual(b.entries[0].status, "running", "a feedback turn runs")
        self.assertEqual(b.entries[0].attempts, 2)
        self.assertIn("gate", b.entries[0].note)
        self.assertIn("Gate:", self.fake.prompts(sid)[-1])
        got = batch_mod.load(self.b.id)
        self.assertFalse(got.gate["passed"])
        self.assertEqual(got.gate["runs"][0]["failures"], 2)

    def test_a_failed_proof_feeds_back_into_the_same_session(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.an_editing_agent(sid)
        poll_once(self.b.id, self.client)

        def always_vacuous(cmd, path):
            return Step(command=" ".join(cmd), exit_code=0, stdout="", stderr="",
                        test_count=8, failures=0)   # fails `red`

        b = prove_entry(self.b.id, "t1", self.client, always_vacuous, self.repo)
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(b.entries[0].attempts, 2)
        self.assertIn("proof failed", self.fake.prompts(sid)[-1])

    def test_three_failed_cycles_block_the_task(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.an_editing_agent(sid)
        poll_once(self.b.id, self.client)

        def always_vacuous(cmd, path):
            return Step(command=" ".join(cmd), exit_code=0, stdout="", stderr="",
                        test_count=8, failures=0)

        for _ in range(2):
            self.an_editing_agent(sid)
            poll_once(self.b.id, self.client)
            b = prove_entry(self.b.id, "t1", self.client, always_vacuous, self.repo)
            self.assertEqual(b.entries[0].status, "running")
        self.an_editing_agent(sid)
        poll_once(self.b.id, self.client)
        b = prove_entry(self.b.id, "t1", self.client, always_vacuous, self.repo)
        self.assertEqual(b.entries[0].status, "failed")
        self.assertEqual(b.entries[0].attempts, 3)
        self.assertEqual(load_queue("R")[0].status, "blocked")

    def test_a_terminal_free_proof_failure_escalates_to_paid(self):
        old_state = model_pool.STATE_PATH
        model_pool.STATE_PATH = self.dir / "model_pool_state.json"
        try:
            b = start_entry(self.b.id, "t1", self.client, self.repo,
                            model=registry.parse_model("free/model-a"),
                            model_tier="free")
            sid = b.entries[0].session_id
            self.an_editing_agent(sid)
            poll_once(self.b.id, self.client)

            def always_vacuous(cmd, path):
                return Step(command=" ".join(cmd), exit_code=0, stdout="",
                            stderr="", test_count=8, failures=0)

            for _ in range(2):
                self.an_editing_agent(sid)
                poll_once(self.b.id, self.client)
                b = prove_entry(self.b.id, "t1", self.client, always_vacuous,
                                self.repo)
                self.assertEqual(b.entries[0].status, "running")
            self.an_editing_agent(sid)
            poll_once(self.b.id, self.client)
            b = prove_entry(self.b.id, "t1", self.client, always_vacuous,
                            self.repo)
            status = {row["model"]: row for row in model_pool.pool_status(
                [registry.parse_model("free/model-a")])}
        finally:
            model_pool.STATE_PATH = old_state

        e = b.entries[0]
        self.assertEqual(e.status, "queued", "paid must get a turn")
        self.assertEqual(e.session_id, "")
        self.assertEqual(e.attempts, 0)
        self.assertEqual(e.failover_count, model_pool.MAX_FREE_FAILOVERS)
        self.assertIn("escalat", e.note)
        self.assertNotIn(load_queue("R")[0].status,
                         ("blocked", "rejected", "done"),
                         "a free miss is not terminal")
        self.assertEqual(status["free/model-a"]["fail"], 1)

    def test_already_fixed_is_rejected_and_terminal(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        (runner.worktree_path("R") / ".foreman-test").write_text("ALREADY FIXED\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client)
        b = prove_entry(self.b.id, "t1", self.client, self.proof_run, self.repo)
        self.assertEqual(b.entries[0].status, "rejected")
        self.assertEqual(load_queue("R")[0].status, "rejected")

    def test_a_noop_turn_never_reaches_done(self):
        """Review Focus 4: a clean tree with no marker is a failed proof, not
        a quiet success, and the feedback loop cannot turn it into one."""
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        self.fake.turn(b.entries[0].session_id)          # no edit, no marker
        poll_once(self.b.id, self.client)
        b = prove_entry(self.b.id, "t1", self.client, self.proof_run, self.repo)
        self.assertEqual(b.entries[0].status, "running")
        self.assertIn("mutation", b.entries[0].note)

    def test_a_held_repo_lock_defers_proving(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.an_editing_agent(sid)
        poll_once(self.b.id, self.client)
        lock = RepoLock("R", blocking=False)
        lock.__enter__()
        try:
            b2 = prove_entry(self.b.id, "t1", self.client, self.proof_run, self.repo)
        finally:
            lock.__exit__(None, None, None)
        self.assertEqual(b2.entries[0].status, "proving",
                         "a held lock must defer, not fail")
        b3 = prove_entry(self.b.id, "t1", self.client, self.proof_run, self.repo)
        self.assertEqual(b3.entries[0].status, "done")


class PlanTaskProveTest(unittest.TestCase):
    """A plan task may have no single covering test.

    The brief promises that leaving `.foreman-test` absent runs the full
    suite as a single green gate. That is a different proof from red-green,
    and it must still refuse a no-op turn.
    """

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        task = Task(id="plan:p1", repo="R", rule_id="plan-task",
                    severity="S3", finding_id="plan:p1",
                    summary="Add the feature",
                    evidence=(("plan_file", "docs/superpowers/plans/p.md",
                               "### Task 1: Add the feature\n- [ ] Step"),),
                    attempts=0, status="pending")
        save_queue("R", [task])
        self.repo = self.dir / "R"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))
        self.b = new_batch("R", ["plan:p1"], "2026-10-04T10:00:00Z")
        batch_mod.save(self.b)

    def tearDown(self):
        runner.cleanup_worktree("R", self.repo)
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir

    def edit_turn(self, sid):
        (runner.worktree_path("R") / "X.kt").write_text("two\n")
        self.fake.turn(sid)

    def gate_run(self, fail_tests=False):
        calls = []

        def run(cmd, path):
            calls.append(list(cmd))
            if ":app:testDebugUnitTest" in cmd:
                failures = 2 if fail_tests else 0
                return Step(command=" ".join(cmd), exit_code=1 if failures else 0,
                            stdout="", stderr="", test_count=8,
                            failures=failures)
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=None, failures=None)
        return run, calls

    def test_no_marker_runs_the_full_suite_gate_and_lands_done(self):
        b = start_entry(self.b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.edit_turn(sid)
        poll_once(self.b.id, self.client)
        run, calls = self.gate_run()
        b = prove_entry(self.b.id, "plan:p1", self.client, run, self.repo)
        self.assertEqual(b.entries[0].status, "done", b.entries[0].note)
        self.assertIsNone(b.entries[0].proof)
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(any(":app:testDebugUnitTest" in c for c in calls))
        self.assertTrue(any(":app:lintDebug" in c for c in calls))
        self.assertFalse(any("--tests" in c for c in calls))
        self.assertEqual(load_queue("R")[0].status, "done")
        wt = runner.worktree_path("R")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertEqual(git(wt, "log", "-1", "--format=%s").strip(),
                         "feat: Add the feature")
        self.assertIn("Foreman-Task: plan:p1",
                      git(wt, "log", "-1", "--format=%b"))
        self.assertFalse((wt / ".foreman-test").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertTrue(batch_mod.load(self.b.id).gate["passed"])

    def test_no_marker_and_no_change_is_fed_back_not_passed(self):
        b = start_entry(self.b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.turn(sid)                    # no edit, no marker
        poll_once(self.b.id, self.client)
        run, calls = self.gate_run()
        b = prove_entry(self.b.id, "plan:p1", self.client, run, self.repo)
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(b.entries[0].attempts, 2)
        self.assertEqual(calls, [], "a no-op must not pass by running the suite")
        self.assertIn("no change", b.entries[0].note.lower())
        self.assertIn("no change", self.fake.prompts(sid)[-1].lower())

    def test_a_failed_full_suite_gate_is_fed_back(self):
        b = start_entry(self.b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.edit_turn(sid)
        poll_once(self.b.id, self.client)
        run, _calls = self.gate_run(fail_tests=True)
        b = prove_entry(self.b.id, "plan:p1", self.client, run, self.repo)
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(b.entries[0].attempts, 2)
        self.assertIn("gate", b.entries[0].note.lower())
        self.assertIn("Gate:", self.fake.prompts(sid)[-1])
        self.assertFalse(batch_mod.load(self.b.id).gate["passed"])

    def test_a_marker_keeps_the_red_green_proof(self):
        b = start_entry(self.b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("two\n")
        (wt / ".foreman-test").write_text(
            "com.example.FeatureTest.coversIt\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client)
        calls = {"n": 0}

        def red_green(cmd, path):
            calls["n"] += 1
            red = calls["n"] == 1
            if ":app:testDebugUnitTest" in cmd:
                return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                            stdout="", stderr="", test_count=1,
                            failures=1 if red else 0)
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=None, failures=None)
        b = prove_entry(self.b.id, "plan:p1", self.client, red_green, self.repo)
        self.assertEqual(b.entries[0].status, "done", b.entries[0].note)
        self.assertIsNotNone(b.entries[0].proof)
        self.assertFalse((wt / ".foreman-test").exists())


class SetIfTest(unittest.TestCase):
    """The compare-and-set the prove stage writes through."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self.b = new_batch("R", ["t1"], "2026-10-04T10:00:00Z")
        batch_mod.save(self.b)

    def tearDown(self):
        batch_mod.BATCH_DIR = self._batch_dir

    def test_it_writes_while_the_status_still_matches(self):
        out = _set_if(self.b.id, "t1", "queued", status="running")
        self.assertIsNotNone(out)
        self.assertEqual(out.entries[0].status, "running")
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "running")

    def test_it_refuses_when_the_status_changed(self):
        batch_mod.save(dataclasses.replace(
            self.b,
            entries=(dataclasses.replace(self.b.entries[0],
                                         status="aborted"),)))
        out = _set_if(self.b.id, "t1", "proving", status="done")
        self.assertIsNone(out)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status,
                         "aborted", "a refused CAS must write nothing")


class SessionLifecycleTest(unittest.TestCase):
    """The state machine, driven by the fake service. No Gradle, no agent."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        save_queue("R", [a_task()])
        self.repo = self.dir / "R"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))
        self.b = new_batch("R", ["t1"], "2026-10-04T10:00:00Z")
        batch_mod.save(self.b)

    def tearDown(self):
        runner.cleanup_worktree("R", self.repo)
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir

    def test_start_creates_a_session_and_prompts_the_brief(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        e = b.entries[0]
        self.assertEqual(e.status, "running")
        sid = e.session_id
        self.assertTrue(sid.startswith("ses_"))
        self.assertIn("t1", self.fake.prompts(sid)[0])
        self.assertEqual(load_queue("R")[0].status, "in_progress")

    def test_start_passes_the_model_through(self):
        """The spike's critical finding: the service default cannot emit tool
        calls, so the session must name a model or questions never fire."""
        model = {"providerID": "deepseek", "id": "deepseek-v4-pro"}
        b = start_entry(self.b.id, "t1", self.client, self.repo, model=model)
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(self.fake.sessions()[0]["model"], model)

    def test_a_pending_form_parks_and_snapshots_the_question(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.ask(sid, "Which approach?", [{"key": "a", "type": "string"}])
        b = poll_once(self.b.id, self.client)
        e = b.entries[0]
        self.assertEqual(e.status, "parked")
        self.assertEqual(e.question["title"], "Which approach?")
        self.assertEqual(e.attempts, 1, "a park is not a failed attempt")
        self.assertTrue(e.parked_at, "the wait needs a timestamp")

    def test_an_answer_resumes_and_the_next_idle_proves(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.ask(sid, "Which?")
        b = poll_once(self.b.id, self.client)
        self.fake.answer(sid)
        b = poll_once(self.b.id, self.client)
        self.assertEqual(b.entries[0].status, "running")
        self.assertIsNone(b.entries[0].question)
        self.fake.turn(sid)
        b = poll_once(self.b.id, self.client)
        self.assertEqual(b.entries[0].status, "proving")
        self.assertEqual(b.entries[0].cost, 0.5)

    def test_a_second_question_replaces_the_first(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.ask(sid, "First?")
        poll_once(self.b.id, self.client)
        self.fake.answer(sid)
        self.fake.ask(sid, "Second?")
        b = poll_once(self.b.id, self.client)
        self.assertEqual(b.entries[0].question["title"], "Second?")
        self.assertEqual(b.entries[0].attempts, 1)

    def test_a_failed_turn_fails_the_entry(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        self.fake.turn(b.entries[0].session_id, outcome="failed")
        b = poll_once(self.b.id, self.client, path_for=lambda repo: self.repo)
        self.assertEqual(b.entries[0].status, "failed")
        self.assertIn("failed", b.entries[0].note)
        self.assertEqual(b.entries[0].last_activity, "ok")

    def test_a_failed_turn_restores_the_tree_and_names_the_session(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("half an edit\n")
        self.fake.turn(sid, outcome="failed")
        b = poll_once(self.b.id, self.client, path_for=lambda repo: self.repo)
        e = b.entries[0]
        self.assertEqual(e.status, "failed")
        self.assertIn(sid, e.note)
        self.assertIn("failed", e.note)
        self.assertEqual(git(wt, "status", "--porcelain"), "",
                         "a failed session's partial edits must be restored")

    def test_a_poll_error_restores_the_tree_and_names_the_session(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("half an edit\n")
        ghost = dataclasses.replace(
            b, entries=(dataclasses.replace(b.entries[0],
                                            session_id="ses_ghost"),))
        batch_mod.save(ghost)
        b2 = poll_once(self.b.id, self.client, path_for=lambda repo: self.repo)
        e = b2.entries[0]
        self.assertEqual(e.status, "failed")
        self.assertIn("ses_ghost", e.note)
        self.assertIn("poll failed", e.note)
        self.assertEqual(git(wt, "status", "--porcelain"), "",
                         "a dead session's partial edits must be restored")

    def test_a_transient_missing_session_is_not_read_as_dead(self):
        """The measured service window: /session and /message can both answer
        404 SessionNotFound while the session lives. Failing the entry then
        abandons a running agent -- which is how a parked question ended up
        in the UI with nobody left to answer it."""
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        outer = self.client
        misses = {"session": 2, "messages": 1}

        class Flaky:
            def __getattr__(self, name):
                return getattr(outer, name)

            def session(self, session_id):
                if session_id == sid and misses["session"] > 0:
                    misses["session"] -= 1
                    return None
                return outer.session(session_id)

            def messages(self, session_id):
                if session_id == sid and misses["messages"] > 0:
                    misses["messages"] -= 1
                    raise ServiceError(404, '{"_tag": "SessionNotFound"}')
                return outer.messages(session_id)

        b2 = poll_once(self.b.id, Flaky(), path_for=lambda repo: self.repo)
        e = b2.entries[0]
        self.assertEqual(e.status, "running")
        self.assertNotIn("poll failed", e.note)

    def test_reconcile_restores_a_session_that_failed_while_down(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("half an edit\n")
        self.fake.turn(sid, outcome="failed")
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 1)
        got = batch_mod.load(self.b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertIn(sid, got.note)
        self.assertEqual(git(wt, "status", "--porcelain"), "",
                         "reconcile must restore a session's partial edits")

    def test_a_permission_request_parks_like_a_question(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.ask_permission(
            sid, "external_directory",
            ["/home/dev/Development/foreman-interactive/*"])
        b = poll_once(self.b.id, self.client)
        e = b.entries[0]
        self.assertEqual(e.status, "parked")
        self.assertEqual(e.question["kind"], "permission")
        self.assertIn("external_directory", e.question["title"])
        self.assertIn("/home/dev/Development/foreman-interactive/*",
                      e.question["title"])
        self.assertEqual(e.question["fields"], [])

    def test_start_entry_scopes_permissions_to_the_managed_worktree(self):
        import appstate

        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        perms = self.fake.state.sessions[sid]["create_permissions"]
        self.assertEqual(perms, appstate.coding_permissions(wt))
        self.assertNotIn(appstate.development_permission(), perms)
        ext = {r["resource"] for r in perms if r.get("action") == "external_directory"}
        self.assertEqual(
            ext,
            {str(wt / "*"), str(appstate.guidelines_path().parent / "*")},
        )

    def test_a_service_outage_pauses_rather_than_fails(self):
        """Review Focus 5's counterpart at the client edge: a dead service is
        not a verdict, so the run stays running and the banner explains."""
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=1.0)
        b2 = poll_once(self.b.id, dead)
        self.assertEqual(b2.entries[0].status, "running",
                         "an outage was recorded as a verdict")
        self.assertTrue(self.fake.prompts(b.entries[0].session_id))

    def test_start_pauses_on_an_outage_instead_of_failing(self):
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=1.0)
        b = start_entry(self.b.id, "t1", dead, self.repo)
        self.assertEqual(b.entries[0].status, "queued",
                         "an outage at start was recorded as a verdict")
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        self.assertEqual(b.entries[0].status, "running")

    def test_abort_interrupts_restores_and_frees(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sig = b.entries[0].session_id
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("half\n")
        b = abort_entry(self.b.id, "t1", self.client, self.repo)
        self.assertEqual(b.entries[0].status, "aborted")
        self.assertTrue(self.fake.interrupted(sig))
        self.assertEqual(git(wt, "status", "--porcelain"), "")

    def test_abort_during_a_running_proof_is_not_overwritten(self):
        """Critical: the prover held a stale snapshot. Abort while Gradle is
        blocked must win; the prover's later CAS writes must all refuse."""
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("two\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client, path_for=lambda repo: self.repo)
        entered = threading.Event()
        release = threading.Event()
        calls = {"n": 0}

        def blocking_run(cmd, path):
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                release.wait(10)
            red = calls["n"] == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=8,
                        failures=3 if red else 0)

        out = {}

        def prover():
            out["b"] = prove_entry(self.b.id, "t1", self.client,
                                   blocking_run, self.repo)

        t = threading.Thread(target=prover)
        t.start()
        self.assertTrue(entered.wait(10), "the proof never reached Gradle")
        aborted = abort_entry(self.b.id, "t1", self.client, self.repo)
        e = aborted.entries[0]
        self.assertEqual(e.status, "aborted")
        self.assertIn("proof was running", e.note)
        self.assertEqual((wt / "X.kt").read_text(), "one\n",
                         "abort must not restore under a running proof")
        release.set()
        t.join(10)
        self.assertFalse(t.is_alive(), "the prover should finish after release")
        final = batch_mod.load(self.b.id).entries[0]
        self.assertEqual(final.status, "aborted",
                         "the proof overwrote the abort: " + final.note)
        self.assertIsNone(final.proof)

    def test_restart_reconciles_a_park_answered_while_down(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.ask(sid, "Which?")
        poll_once(self.b.id, self.client)
        # foreman dies; the human answers in the web UI; the turn completes
        self.fake.answer(sid)
        self.fake.turn(sid)
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 1)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "proving")

    def test_a_starting_entry_with_no_prompt_is_prompted_on_reconcile(self):
        # Simulate a crash between create_session and prompt.
        sid = self.client.create_session(self.repo, "foreman: R t1")
        e = Entry(task_id="t1", repo="R", status="starting", note="", proof=None,
                  session_id=sid)
        batch_mod.save(dataclasses.replace(self.b, entries=(e,)))
        reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(len(self.fake.prompts(sid)), 1)

    def test_a_starting_entry_already_prompted_is_not_prompted_again(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        batch_mod.save(dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="starting"),)))
        reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(len(self.fake.prompts(sid)), 1)

    def test_a_sessionless_running_entry_is_failed_on_reconcile(self):
        """A hand-driven prove owns no session, so a restart orphans it. It
        must be failed, or _busy_repos blocks its repo forever."""
        e = Entry(task_id="t1", repo="R", status="running", note="",
                  proof=None, session_id="")
        batch_mod.save(dataclasses.replace(self.b, entries=(e,)))
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 1)
        got = batch_mod.load(self.b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertEqual(got.note,
                         "interrupted: the server restarted while this ran")

    def test_a_sessionless_starting_entry_is_failed_on_reconcile(self):
        e = Entry(task_id="t1", repo="R", status="starting", note="",
                  proof=None, session_id="")
        batch_mod.save(dataclasses.replace(self.b, entries=(e,)))
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 1)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "failed")

    def test_a_stranded_proving_entry_is_failed_and_restores_the_tree(self):
        """The 12-hour hang: the prover died in a restart mid-Gradle. Left
        `proving` the entry holds the repo busy forever -- Landing refuses
        and nothing in the UI can stop it. Reconcile fails it by name and
        restores the tree like every other failure path.

        The state is the incident's likeliest one: mid-red, the production
        file has been reverted and STAGED (`M  X.kt`). Plain `checkout -- .`
        would restore the worktree from that dirty index and leave the staged
        revert behind; the repo would stay busy and the tick could commit the
        half-reverted tree as the fix."""
        e = Entry(task_id="t1", repo="R", status="proving", note="",
                  proof=None, session_id="")
        batch_mod.save(dataclasses.replace(self.b, entries=(e,)))
        wt = runner.ensure_worktree("R", self.repo)
        (wt / "X.kt").write_text("two\n")
        git(wt, "add", "X.kt")
        git(wt, "commit", "-qm", "fix(R): t1")
        git(wt, "checkout", "HEAD~1", "--", "X.kt")
        self.assertEqual(git(wt, "status", "--porcelain").strip(),
                         "M  X.kt", "the test must start mid-red, staged")
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 1)
        got = batch_mod.load(self.b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertEqual(got.note,
                         "interrupted by a restart before the proof recorded")
        self.assertNotIn(got.status, batch_mod.ACTIVE,
                         "a failed entry must free the repo")
        self.assertEqual(git(wt, "status", "--porcelain"), "",
                         "a stranded proof's staged revert must be restored")

    def test_the_stranded_pass_runs_without_a_client(self):
        """OpenCode may be down when foreman restarts; the client-free pass
        still fails a proving entry and restores the tree."""
        from dispatch import reconcile_stranded
        e = Entry(task_id="t1", repo="R", status="proving", note="",
                  proof=None, session_id="")
        batch_mod.save(dataclasses.replace(self.b, entries=(e,)))
        wt = runner.ensure_worktree("R", self.repo)
        (wt / "X.kt").write_text("half a proof\n")
        n = reconcile_stranded(path_for=lambda repo: self.repo)
        self.assertEqual(n, 1)
        got = batch_mod.load(self.b.id).entries[0]
        self.assertEqual(got.status, "failed")
        self.assertEqual(got.note,
                         "interrupted by a restart before the proof recorded")
        self.assertEqual(git(wt, "status", "--porcelain"), "",
                         "a stranded proof's tree must be restored")

    def test_a_proving_entry_with_a_recorded_proof_is_left_alone(self):
        """Only a proof that never recorded is stranded; a proving entry
        carrying its proof is a record mid-write, not a hang."""
        e = Entry(task_id="t1", repo="R", status="proving", note="",
                  proof={"task_id": "t1"}, session_id="")
        batch_mod.save(dataclasses.replace(self.b, entries=(e,)))
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 0)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "proving")

    def test_a_session_backed_running_entry_is_refreshed_not_failed(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        got = batch_mod.load(self.b.id).entries[0]
        self.assertEqual(n, 0)
        self.assertEqual(got.status, "running")
        self.assertEqual(got.session_id, sid)

    def test_a_batch_touched_by_both_passes_counts_once(self):
        sid = self.client.create_session(self.repo, "foreman: R t1")
        self.fake.turn(sid)                     # session-backed: running -> proving
        entries = (
            Entry(task_id="t1", repo="R", status="running", note="",
                  proof=None, session_id=sid),
            Entry(task_id="t2", repo="R", status="running", note="",
                  proof=None, session_id=""),
        )
        batch_mod.save(dataclasses.replace(self.b, entries=entries))
        n = reconcile(self.client, path_for=lambda repo: self.repo)
        self.assertEqual(n, 1, "one batch, however many passes touch it")
        got = batch_mod.load(self.b.id)
        self.assertEqual(got.entries[0].status, "proving")
        self.assertEqual(got.entries[1].status, "failed")


class ConcurrencyAndRollbackTest(unittest.TestCase):
    """Regression tests for Task 5: CAS polling, lock release during HTTP I/O,
    RepoLock across prove+gate, and resetting failed attempt commits."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        save_queue("R", [a_task()])
        self.repo = self.dir / "R"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))
        self.b = new_batch("R", ["t1"], "2026-10-04T10:00:00Z")
        batch_mod.save(self.b)

    def tearDown(self):
        runner.cleanup_worktree("R", self.repo)
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir

    def test_abort_during_poll_once_messages_is_not_overwritten(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        self.fake.turn(sid)
        outer = self.client
        aborted_holder = {}
        repo = self.repo

        class RacingClient:
            def __getattr__(self, name):
                return getattr(outer, name)

            def messages(self, session_id):
                msgs = outer.messages(session_id)
                t = threading.Thread(
                    target=lambda: aborted_holder.setdefault(
                        "b", abort_entry(b.id, "t1", outer, repo)))
                t.start()
                t.join(5)
                if t.is_alive():
                    raise AssertionError("abort_entry blocked on _BATCH_LOCK during messages()")
                return msgs

        out = poll_once(self.b.id, RacingClient(), path_for=lambda r: self.repo)
        self.assertEqual(aborted_holder["b"].entries[0].status, "aborted")
        self.assertEqual(out.entries[0].status, "aborted")
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "aborted")

    def test_abort_during_start_entry_create_session_wins_and_interrupts(self):
        outer = self.client
        repo = self.repo
        bid = self.b.id
        entered = threading.Event()
        proceed = threading.Event()
        created_sids = []
        interrupted_sids = []

        class RacingStartClient:
            def create_session(self, directory, title, model=None, permissions=None):
                entered.set()
                if not proceed.wait(5):
                    raise AssertionError("abort_entry never released test barrier")
                sid = outer.create_session(directory, title, model=model,
                                           permissions=permissions)
                created_sids.append(sid)
                return sid

            def messages(self, sid):
                return outer.messages(sid)

            def prompt(self, sid, text):
                raise AssertionError("aborted start_entry must not prompt")

            def interrupt(self, sid):
                interrupted_sids.append(sid)
                outer.interrupt(sid)

        result = {}
        t = threading.Thread(
            target=lambda: result.setdefault(
                "b", start_entry(bid, "t1", RacingStartClient(), repo)))
        t.start()
        self.assertTrue(entered.wait(5), "start_entry never called create_session")
        aborted = abort_entry(bid, "t1", outer, repo)
        self.assertEqual(aborted.entries[0].status, "aborted")
        proceed.set()
        t.join(5)
        self.assertFalse(t.is_alive(), "start_entry did not finish")
        self.assertEqual(result["b"].entries[0].status, "aborted")
        self.assertEqual(batch_mod.load(bid).entries[0].status, "aborted")
        self.assertEqual(len(created_sids), 1)
        self.assertEqual(interrupted_sids, created_sids)
        self.assertNotEqual(load_queue("R")[0].status, "in_progress")

    def test_concurrent_start_entry_claims_starting_once(self):
        outer = self.client
        repo = self.repo
        bid = self.b.id
        entered = threading.Event()
        release = threading.Event()
        created = []

        class SlowCreateClient:
            def create_session(self, directory, title, model=None, permissions=None):
                entered.set()
                release.wait(5)
                sid = outer.create_session(directory, title, model=model,
                                           permissions=permissions)
                created.append(sid)
                return sid

            def messages(self, sid):
                return outer.messages(sid)

            def prompt(self, sid, text):
                return outer.prompt(sid, text)

            def interrupt(self, sid):
                return outer.interrupt(sid)

        t1 = threading.Thread(
            target=lambda: start_entry(bid, "t1", SlowCreateClient(), repo))
        t1.start()
        self.assertTrue(entered.wait(5))
        b2 = start_entry(bid, "t1", outer, repo)
        self.assertEqual(b2.entries[0].status, "starting")
        release.set()
        t1.join(5)
        self.assertEqual(len(created), 1)
        self.assertEqual(len(self.fake.sessions()), 1)
        self.assertEqual(batch_mod.load(bid).entries[0].status, "running")

    def test_prove_and_record_holds_repo_lock_across_prove_and_gate(self):
        from dispatch import prove_and_record

        (self.repo / "X.kt").write_text("two\n")
        (self.repo / ".foreman-test").write_text("com.example.XTest.it\n")
        seen = []

        def lock_checking_run(cmd, path):
            try:
                lock = RepoLock("R", blocking=False)
                lock.__enter__()
            except BlockingIOError:
                seen.append((" ".join(cmd), True))
            else:
                lock.__exit__(None, None, None)
                seen.append((" ".join(cmd), False))
            red = len(seen) == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=4,
                        failures=1 if red else 0)

        out = prove_and_record("R", "t1", self.repo, run=lock_checking_run)
        self.assertEqual(out.entries[0].status, "done", out.entries[0].note)
        self.assertTrue(out.gate["passed"])
        self.assertGreaterEqual(len(seen), 4)
        for cmd, held in seen:
            self.assertTrue(held, f"RepoLock was NOT held during: {cmd}")

    def test_failed_proof_resets_head_to_pre_attempt_sha_before_feedback(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        pre_sha = git(wt, "rev-parse", "HEAD").strip()
        outer = self.client
        observed_before_prompt = {}

        class ObservingClient:
            def __getattr__(self, name):
                return getattr(outer, name)

            def prompt(self, session_id, text):
                observed_before_prompt["head"] = git(wt, "rev-parse", "HEAD").strip()
                observed_before_prompt["status"] = git(wt, "status", "--porcelain")
                observed_before_prompt["text"] = text
                return outer.prompt(session_id, text)

        (wt / "X.kt").write_text("bad attempt 1\n")
        test_file = wt / "app" / "src" / "test" / "Attempt1Test.kt"
        test_file.parent.mkdir(parents=True, exist_ok=True)
        test_file.write_text("class Attempt1Test\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client, path_for=lambda r: self.repo)

        def always_vacuous(cmd, path):
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=8, failures=0)

        b = prove_entry(self.b.id, "t1", ObservingClient(), always_vacuous, self.repo)
        self.assertEqual(b.entries[0].status, "running")
        self.assertEqual(b.entries[0].attempts, 2)
        self.assertEqual(observed_before_prompt["head"], pre_sha,
                         "failed attempt commit was not reset before feedback prompt")
        self.assertEqual(observed_before_prompt["status"], "",
                         "failed attempt left dirty/untracked files before feedback prompt")
        self.assertFalse(test_file.exists(),
                         "file added in failed attempt survived rollback")

        # Attempt 2 commits cleanly on top of pre_sha, not on attempt 1.
        (wt / "X.kt").write_text("good attempt 2\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client, path_for=lambda r: self.repo)
        calls = {"n": 0}

        def red_green(cmd, path):
            calls["n"] += 1
            red = calls["n"] == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=8,
                        failures=2 if red else 0)

        b = prove_entry(self.b.id, "t1", self.client, red_green, self.repo)
        self.assertEqual(b.entries[0].status, "done", b.entries[0].note)
        commit_count = int(git(wt, "rev-list", "--count", f"{pre_sha}..HEAD").strip())
        self.assertEqual(commit_count, 1, "broken attempt 1 commit stacked on foreman/work")

    def test_failed_plan_gate_resets_head_to_pre_attempt_sha_before_feedback(self):
        task = Task(id="plan:p1", repo="R", rule_id="plan-task",
                    severity="S3", finding_id="plan:p1",
                    summary="Add the feature",
                    evidence=(("plan_file", "docs/superpowers/plans/p.md", "body"),),
                    attempts=0, status="pending")
        save_queue("R", [task])
        b = new_batch("R", ["plan:p1"], "2026-10-04T10:00:00Z")
        batch_mod.save(b)
        b = start_entry(b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        pre_sha = git(wt, "rev-parse", "HEAD").strip()
        outer = self.client
        observed = {}

        class ObservingClient:
            def __getattr__(self, name):
                return getattr(outer, name)

            def prompt(self, session_id, text):
                observed["head"] = git(wt, "rev-parse", "HEAD").strip()
                observed["status"] = git(wt, "status", "--porcelain")
                return outer.prompt(session_id, text)

        (wt / "X.kt").write_text("bad plan attempt\n")
        (wt / "junk.txt").write_text("untracked\n")
        self.fake.turn(sid)
        poll_once(b.id, self.client, path_for=lambda r: self.repo)

        def fail_gate(cmd, path):
            if ":app:testDebugUnitTest" in cmd:
                return Step(command=" ".join(cmd), exit_code=1, stdout="",
                            stderr="", test_count=8, failures=2)
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=None, failures=None)

        out = prove_entry(b.id, "plan:p1", ObservingClient(), fail_gate, self.repo)
        self.assertEqual(out.entries[0].status, "running")
        self.assertEqual(observed["head"], pre_sha,
                         "failed plan gate commit was not reset before feedback")
        self.assertEqual(observed["status"], "")

    def test_poll_once_skips_restore_when_repo_lock_is_held(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        (wt / "X.kt").write_text("in-flight\n")
        self.fake.turn(sid, outcome="failed")
        with RepoLock("R", blocking=False):
            out = poll_once(self.b.id, self.client, path_for=lambda repo: self.repo)
        self.assertEqual(out.entries[0].status, "failed")
        self.assertEqual((wt / "X.kt").read_text(), "in-flight\n",
                         "poll_once must not restore while RepoLock is held")

    def _abort_in_thread(self, batch_id: str, task_id: str):
        holder = {}
        t = threading.Thread(
            target=lambda: holder.setdefault(
                "b", abort_entry(batch_id, task_id, self.client, self.repo)))
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "abort_entry deadlocked")
        return holder["b"]

    def test_abort_during_prove_locked_gate_resets_head_to_pre_attempt_sha(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        pre_sha = git(wt, "rev-parse", "HEAD").strip()
        (wt / "X.kt").write_text("attempt 1\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client, path_for=lambda r: self.repo)

        calls = {"n": 0, "aborted": False}

        def abort_on_gate(cmd, path):
            calls["n"] += 1
            if ":app:testDebugUnitTest" in cmd and not calls["aborted"]:
                calls["aborted"] = True
                aborted = self._abort_in_thread(self.b.id, "t1")
                self.assertEqual(aborted.entries[0].status, "aborted")
            red = calls["n"] == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=8,
                        failures=2 if red else 0)

        out = prove_entry(self.b.id, "t1", self.client, abort_on_gate, self.repo)
        self.assertTrue(calls["aborted"])
        self.assertEqual(out.entries[0].status, "aborted")
        self.assertEqual(git(wt, "rev-parse", "HEAD").strip(), pre_sha,
                         "aborted attempt commit remained on foreman/work after gate CAS refused")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertEqual((wt / "X.kt").read_text(), "one\n")

    def test_abort_during_prove_locked_done_cas_resets_head_to_pre_attempt_sha(self):
        from unittest import mock
        import dispatch as dispatch_mod

        b = start_entry(self.b.id, "t1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        pre_sha = git(wt, "rev-parse", "HEAD").strip()
        (wt / "X.kt").write_text("attempt 1\n")
        self.fake.turn(sid)
        poll_once(self.b.id, self.client, path_for=lambda r: self.repo)

        calls = {"n": 0}

        def red_green_gate(cmd, path):
            calls["n"] += 1
            red = calls["n"] == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=8,
                        failures=2 if red else 0)

        real_set_gate = dispatch_mod._set_gate

        def set_gate_then_abort(batch_id, task_id, gate):
            res = real_set_gate(batch_id, task_id, gate)
            self._abort_in_thread(batch_id, task_id)
            return res

        with mock.patch.object(dispatch_mod, "_set_gate", side_effect=set_gate_then_abort):
            out = prove_entry(self.b.id, "t1", self.client, red_green_gate, self.repo)
        self.assertEqual(out.entries[0].status, "aborted")
        self.assertEqual(git(wt, "rev-parse", "HEAD").strip(), pre_sha,
                         "aborted attempt commit remained on foreman/work after done CAS refused")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertEqual((wt / "X.kt").read_text(), "one\n")

    def test_abort_during_prove_plan_gate_resets_head_to_pre_attempt_sha(self):
        task = Task(id="plan:p1", repo="R", rule_id="plan-task",
                    severity="S3", finding_id="plan:p1",
                    summary="Add the feature",
                    evidence=(("plan_file", "docs/superpowers/plans/p.md", "body"),),
                    attempts=0, status="pending")
        save_queue("R", [task])
        b = new_batch("R", ["plan:p1"], "2026-10-04T10:00:00Z")
        batch_mod.save(b)
        b = start_entry(b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        pre_sha = git(wt, "rev-parse", "HEAD").strip()
        (wt / "X.kt").write_text("plan attempt\n")
        self.fake.turn(sid)
        poll_once(b.id, self.client, path_for=lambda r: self.repo)

        aborted_flag = {"done": False}

        def abort_on_gate(cmd, path):
            if ":app:testDebugUnitTest" in cmd and not aborted_flag["done"]:
                aborted_flag["done"] = True
                aborted = self._abort_in_thread(b.id, "plan:p1")
                self.assertEqual(aborted.entries[0].status, "aborted")
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=8, failures=0)

        out = prove_entry(b.id, "plan:p1", self.client, abort_on_gate, self.repo)
        self.assertTrue(aborted_flag["done"])
        self.assertEqual(out.entries[0].status, "aborted")
        self.assertEqual(git(wt, "rev-parse", "HEAD").strip(), pre_sha,
                         "aborted plan commit remained on foreman/work after gate CAS refused")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertEqual((wt / "X.kt").read_text(), "one\n")

    def test_abort_during_prove_plan_gate_done_cas_resets_head_to_pre_attempt_sha(self):
        from unittest import mock
        import dispatch as dispatch_mod

        task = Task(id="plan:p1", repo="R", rule_id="plan-task",
                    severity="S3", finding_id="plan:p1",
                    summary="Add the feature",
                    evidence=(("plan_file", "docs/superpowers/plans/p.md", "body"),),
                    attempts=0, status="pending")
        save_queue("R", [task])
        b = new_batch("R", ["plan:p1"], "2026-10-04T10:00:00Z")
        batch_mod.save(b)
        b = start_entry(b.id, "plan:p1", self.client, self.repo)
        sid = b.entries[0].session_id
        wt = runner.worktree_path("R")
        pre_sha = git(wt, "rev-parse", "HEAD").strip()
        (wt / "X.kt").write_text("plan attempt\n")
        self.fake.turn(sid)
        poll_once(b.id, self.client, path_for=lambda r: self.repo)

        def pass_gate(cmd, path):
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=8, failures=0)

        real_set_gate = dispatch_mod._set_gate

        def set_gate_then_abort(batch_id, task_id, gate):
            res = real_set_gate(batch_id, task_id, gate)
            self._abort_in_thread(batch_id, task_id)
            return res

        with mock.patch.object(dispatch_mod, "_set_gate", side_effect=set_gate_then_abort):
            out = prove_entry(b.id, "plan:p1", self.client, pass_gate, self.repo)
        self.assertEqual(out.entries[0].status, "aborted")
        self.assertEqual(git(wt, "rev-parse", "HEAD").strip(), pre_sha,
                         "aborted plan commit remained on foreman/work after done CAS refused")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertEqual((wt / "X.kt").read_text(), "one\n")

    def test_start_entry_unexpected_exception_in_preconditions_marks_failed(self):
        from unittest import mock
        import dispatch as dispatch_mod

        with mock.patch.object(
            dispatch_mod, "check_preconditions",
            side_effect=subprocess.CalledProcessError(128, ["git", "checkout"]),
        ):
            out = start_entry(self.b.id, "t1", self.client, self.repo)
        self.assertEqual(out.entries[0].status, "failed")
        self.assertIn("CalledProcessError", out.entries[0].note)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "failed")

    def test_start_entry_unexpected_exception_in_create_session_marks_failed(self):
        class BrokenCreateClient:
            def create_session(self, directory, title, model=None, permissions=None):
                raise KeyError("id")

            def interrupt(self, sid):
                raise AssertionError("no session was created")

        out = start_entry(self.b.id, "t1", BrokenCreateClient(), self.repo)
        self.assertEqual(out.entries[0].status, "failed")
        self.assertIn("KeyError", out.entries[0].note)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "failed")

    def test_start_entry_unexpected_exception_after_create_session_interrupts_and_marks_failed(self):
        outer = self.client
        created_sids = []
        interrupted_sids = []

        class BrokenMessagesClient:
            def create_session(self, directory, title, model=None, permissions=None):
                sid = outer.create_session(directory, title, model=model,
                                           permissions=permissions)
                created_sids.append(sid)
                return sid

            def messages(self, sid):
                raise TypeError("unexpected payload shape")

            def interrupt(self, sid):
                interrupted_sids.append(sid)
                outer.interrupt(sid)

        out = start_entry(self.b.id, "t1", BrokenMessagesClient(), self.repo)
        self.assertEqual(out.entries[0].status, "failed")
        self.assertIn("TypeError", out.entries[0].note)
        self.assertEqual(batch_mod.load(self.b.id).entries[0].status, "failed")
        self.assertEqual(len(created_sids), 1)
        self.assertEqual(interrupted_sids, created_sids)

    def test_start_entry_unexpected_exception_on_resumed_session_does_not_interrupt(self):
        sid = self.client.create_session(self.repo, "foreman: R t1")
        entry = dataclasses.replace(self.b.entries[0], status="starting", session_id=sid)
        batch_mod.save(dataclasses.replace(self.b, entries=(entry,)))
        interrupted_sids = []

        class BrokenMessagesClient:
            def messages(self, session_id):
                raise KeyError("info")

            def interrupt(self, session_id):
                interrupted_sids.append(session_id)

        out = start_entry(self.b.id, "t1", BrokenMessagesClient(), self.repo)
        self.assertEqual(out.entries[0].status, "failed")
        self.assertIn("KeyError", out.entries[0].note)
        self.assertEqual(interrupted_sids, [])


class WorktreeIsolationTest(unittest.TestCase):
    """Autonomous dispatch, prove, abort, and restore isolate work in worktrees."""

    def setUp(self):
        import runner
        self.runner = runner
        self.dir = Path(tempfile.mkdtemp())
        self._batch_dir = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir / "batches"
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.dir / "queues"
        save_queue("WTApp", [a_task()])
        self.repo = self.dir / "WTApp"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.client = Client(ServiceInfo(url=self.url, password="test-pw"))
        self.b = new_batch("WTApp", ["t1"], "2026-12-22T10:00:00Z")
        batch_mod.save(self.b)

    def tearDown(self):
        self.runner.cleanup_worktree("WTApp", self.repo)
        self.fake.stop()
        batch_mod.BATCH_DIR = self._batch_dir
        sweep_state.QUEUE_DIR = self._queue_dir

    def test_start_and_prove_keep_primary_checkout_clean_on_main(self):
        # User has uncommitted work in their primary checkout on main
        (self.repo / "USER_WIP.txt").write_text("keep me\n")
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        self.assertEqual(b.entries[0].status, "running", b.entries[0].note)
        sid = b.entries[0].session_id
        wt = self.runner.worktree_path("WTApp")
        self.assertEqual(self.fake.state.sessions[sid]["directory"], str(wt))
        self.assertIn(str(wt), self.fake.prompts(sid)[0])
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual((self.repo / "X.kt").read_text(), "one\n")

        # Agent edits inside the worktree
        (wt / "X.kt").write_text("two\n")
        self.fake.turn(sid)
        b = poll_once(self.b.id, self.client, path_for=lambda _r: self.repo)
        self.assertEqual(b.entries[0].status, "proving")

        seen_cwds = []
        calls = {"n": 0}

        def red_green(cmd, path):
            calls["n"] += 1
            seen_cwds.append(Path(path))
            red = calls["n"] == 1
            return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                        stdout="", stderr="", test_count=8, failures=2 if red else 0)

        b = prove_entry(self.b.id, "t1", self.client, red_green, self.repo)
        self.assertEqual(b.entries[0].status, "done", b.entries[0].note)
        self.assertTrue(all(p == wt for p in seen_cwds), seen_cwds)
        # Primary checkout stays untouched on main with user's WIP intact
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual((self.repo / "X.kt").read_text(), "one\n")
        self.assertEqual((self.repo / "USER_WIP.txt").read_text(), "keep me\n")
        # Fix commit lives on foreman/work in wt
        self.assertEqual((wt / "X.kt").read_text(), "two\n")

    def test_abort_restores_worktree_without_wiping_primary_main(self):
        b = start_entry(self.b.id, "t1", self.client, self.repo)
        wt = self.runner.worktree_path("WTApp")
        (wt / "X.kt").write_text("half agent edit\n")
        (self.repo / "USER_WIP.txt").write_text("do not wipe\n")
        out = abort_entry(self.b.id, "t1", self.client, self.repo)
        self.assertEqual(out.entries[0].status, "aborted")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertEqual((wt / "X.kt").read_text(), "one\n")
        self.assertEqual((self.repo / "USER_WIP.txt").read_text(), "do not wipe\n")
