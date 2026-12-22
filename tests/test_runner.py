"""Tests for runner.py — preconditions, RepoLock, red-green, parse_junit_reports.

Rulings applied:
* Step now has test_count/failures (default None). verify fails on None.
* Every fake run supplies both fields — an unmeasured step is not a proof.
* parse_junit_reports is tested against fixture XML, not live Gradle.
* run_gradle is tested against a fake gradlew that emits JUnit XML.
"""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from proof import Step, signals, verify
from runner import (Refusal, check_preconditions, check_provable,
                    covering_test_command, parse_junit_reports, prove_from_tree,
                    prove_task, run_gradle)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True).stdout


class PreconditionTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")

    def test_a_clean_repo_passes(self):
        pre = check_preconditions("Clock", self.repo)
        self.assertTrue(pre.clean_tree)
        self.assertEqual(pre.repo_path, self.repo)

    def test_a_dirty_tree_is_refused_before_anything_happens(self):
        """Review Focus 5."""
        (self.repo / "X.kt").write_text("TWO\n")
        with self.assertRaises(Refusal) as ctx:
            check_preconditions("Clock", self.repo)
        self.assertIn("clean", str(ctx.exception).lower())

    def test_an_untracked_file_is_refused_too(self):
        (self.repo / "junk.txt").write_text("x")
        with self.assertRaises(Refusal):
            check_preconditions("Clock", self.repo)

    def test_a_non_git_directory_is_refused(self):
        d = Path(tempfile.mkdtemp())
        with self.assertRaises(Refusal):
            check_preconditions("Clock", d)

    def test_a_repo_without_commits_is_refused(self):
        """git rev-parse fails on a repo with no HEAD — refuse, don't fall through."""
        d = Path(tempfile.mkdtemp()) / "Fresh"
        d.mkdir()
        git(d, "init", "-q", "-b", "work")
        with self.assertRaises(Refusal) as ctx:
            check_preconditions("Fresh", d)
        self.assertIn("rev-parse", str(ctx.exception).lower())


class CoveringTestCommandTest(unittest.TestCase):
    def test_covering_test_command_targets_one_test(self):
        repo = Path(tempfile.mkdtemp())
        cmd = covering_test_command(repo, "AlarmEditScreenTest.testX")
        self.assertIn("--tests", cmd)
        self.assertIn("AlarmEditScreenTest.testX", " ".join(cmd))

    def test_covering_test_command_rejects_flag_injection(self):
        repo = Path(tempfile.mkdtemp())
        for bad in ("--rerun-tasks", "-Pfoo=bar", "-"):
            with self.subTest(bad=bad):
                with self.assertRaises(Refusal):
                    covering_test_command(repo, bad)

    def test_covering_test_command_rejects_whitespace_and_control_chars(self):
        repo = Path(tempfile.mkdtemp())
        for bad in (
            "FooTest --info",
            "FooTest\tBar",
            "FooTest\n--all",
            "FooTest\rBar",
            "FooTest\x00Bar",
            "FooTest\x1b[31m",
            "FooTest\x7fBar",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Refusal):
                    covering_test_command(repo, bad)

    def test_prove_from_tree_rejects_malicious_foreman_test_marker(self):
        repo = Path(tempfile.mkdtemp()) / "Clock"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "work")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        (repo / "X.kt").write_text("one\n")
        git(repo, "add", "X.kt")
        git(repo, "commit", "-qm", "init")
        (repo / "X.kt").write_text("two\n")
        (repo / ".foreman-test").write_text("--info\n", encoding="utf-8")
        called = False

        def should_not_run(cmd, cwd):
            nonlocal called
            called = True
            return Step(command=" ".join(cmd), exit_code=0, stdout="", stderr="",
                        test_count=1, failures=0)

        with self.assertRaises(Refusal):
            prove_from_tree("Clock", "t", repo, should_not_run)
        self.assertFalse(called)
        self.assertEqual((repo / "X.kt").read_text(), "two\n")


class ParseJunitReportsTest(unittest.TestCase):
    def test_single_report(self):
        d = Path(tempfile.mkdtemp())
        (d / "TEST-com.example.FooTest.xml").write_text(
            '<testsuite name="com.example.FooTest" tests="5" '
            'skipped="0" failures="2" errors="0"/>'
        )
        tests, failures = parse_junit_reports(d)
        self.assertEqual(tests, 5)
        self.assertEqual(failures, 2)

    def test_multiple_reports_sum(self):
        d = Path(tempfile.mkdtemp())
        (d / "TEST-com.example.FooTest.xml").write_text(
            '<testsuite name="com.example.FooTest" tests="3" '
            'skipped="0" failures="1" errors="0"/>'
        )
        (d / "TEST-com.example.BarTest.xml").write_text(
            '<testsuite name="com.example.BarTest" tests="7" '
            'skipped="0" failures="0" errors="0"/>'
        )
        tests, failures = parse_junit_reports(d)
        self.assertEqual(tests, 10)
        self.assertEqual(failures, 1)

    def test_no_reports_means_not_measured(self):
        """No reports → (None, None): 'I could not measure', not 'zero tests'."""
        d = Path(tempfile.mkdtemp())
        tests, failures = parse_junit_reports(d)
        self.assertIsNone(tests)
        self.assertIsNone(failures)

    def test_a_malformed_report_means_not_measured(self):
        """A partial parse is not silently accepted — one bad file poisons the sum."""
        d = Path(tempfile.mkdtemp())
        (d / "TEST-good.xml").write_text(
            '<testsuite name="good" tests="5" failures="0"/>'
        )
        (d / "TEST-bad.xml").write_text("this is not XML at all")
        tests, failures = parse_junit_reports(d)
        self.assertIsNone(tests)
        self.assertIsNone(failures)

    def test_testsuites_wrapper_is_parsed(self):
        """<testsuites> root with multiple <testsuite> children sums correctly."""
        d = Path(tempfile.mkdtemp())
        (d / "TEST-all.xml").write_text(
            '<testsuites>'
            '<testsuite name="FooTest" tests="3" failures="1"/>'
            '<testsuite name="BarTest" tests="7" failures="0"/>'
            '</testsuites>'
        )
        tests, failures = parse_junit_reports(d)
        self.assertEqual(tests, 10)
        self.assertEqual(failures, 1)

    def test_missing_dir_means_not_measured(self):
        """A directory that does not exist → (None, None), not an error."""
        d = Path(tempfile.mkdtemp()) / "nope"
        tests, failures = parse_junit_reports(d)
        self.assertIsNone(tests)
        self.assertIsNone(failures)

    def test_ignores_non_test_xml(self):
        d = Path(tempfile.mkdtemp())
        (d / "TEST-foo.xml").write_text(
            '<testsuite name="foo" tests="3" failures="0"/>'
        )
        (d / "not-a-test.xml").write_text(
            '<testsuite name="bar" tests="99" failures="99"/>'
        )
        tests, failures = parse_junit_reports(d)
        self.assertEqual(tests, 3)
        self.assertEqual(failures, 0)


class RunGradleTest(unittest.TestCase):
    def test_parses_junit_xml_from_results_dir(self):
        """run_gradle fills test_count and failures from the XML report."""
        repo = Path(tempfile.mkdtemp()) / "Clock"
        repo.mkdir()
        # Write a fake gradlew that emits a JUnit XML and exits 0
        gradlew = repo / "gradlew"
        gradlew.write_text(
            '#!/bin/sh\n'
            f'RESULTS_DIR="{repo}/app/build/test-results/testDebugUnitTest"\n'
            'mkdir -p "$RESULTS_DIR"\n'
            'cat > "$RESULTS_DIR/TEST-com.example.FakeTest.xml" << EOF\n'
            '<testsuite name="com.example.FakeTest" tests="5" '
            'skipped="0" failures="2" errors="0"/>\n'
            'EOF\n'
        )
        gradlew.chmod(0o755)
        step = run_gradle([str(gradlew)], repo)
        self.assertEqual(step.test_count, 5)
        self.assertEqual(step.failures, 2)
        self.assertEqual(step.exit_code, 0)

    def test_exit_code_is_preserved(self):
        repo = Path(tempfile.mkdtemp()) / "Clock"
        repo.mkdir()
        gradlew = repo / "gradlew"
        gradlew.write_text(
            '#!/bin/sh\n'
            f'RESULTS_DIR="{repo}/app/build/test-results/testDebugUnitTest"\n'
            'mkdir -p "$RESULTS_DIR"\n'
            'cat > "$RESULTS_DIR/TEST-com.example.FakeTest.xml" << EOF\n'
            '<testsuite name="com.example.FakeTest" tests="3" '
            'skipped="0" failures="1" errors="0"/>\n'
            'EOF\n'
            'exit 1\n'
        )
        gradlew.chmod(0o755)
        step = run_gradle([str(gradlew)], repo)
        self.assertEqual(step.exit_code, 1)
        self.assertEqual(step.test_count, 3)
        self.assertEqual(step.failures, 1)

    def test_run_gradle_without_reports_yields_none(self):
        """No JUnit XML → not measured (None), not zeros."""
        repo = Path(tempfile.mkdtemp()) / "Clock"
        repo.mkdir()
        gradlew = repo / "gradlew"
        gradlew.write_text('#!/bin/sh\nexit 0\n')
        gradlew.chmod(0o755)
        step = run_gradle([str(gradlew)], repo)
        self.assertIsNone(step.test_count)
        self.assertIsNone(step.failures)
        self.assertEqual(step.exit_code, 0)

    def test_run_gradle_clears_stale_test_xml_and_preserves_other_files(self):
        repo = Path(tempfile.mkdtemp()) / "Clock"
        results_dir = repo / "app" / "build" / "test-results" / "testDebugUnitTest"
        results_dir.mkdir(parents=True)
        stale_xml = results_dir / "TEST-com.example.StaleTest.xml"
        stale_xml.write_text('<testsuite name="StaleTest" tests="9" failures="0"/>')
        keep_txt = results_dir / "notes.txt"
        keep_txt.write_text("keep me")
        gradlew = repo / "gradlew"
        gradlew.write_text('#!/bin/sh\nexit 0\n')
        gradlew.chmod(0o755)

        step = run_gradle([str(gradlew)], repo)
        self.assertFalse(stale_xml.exists())
        self.assertTrue(keep_txt.exists())
        self.assertEqual(keep_txt.read_text(), "keep me")
        self.assertEqual(step.exit_code, 0)
        self.assertIsNone(step.test_count)
        self.assertIsNone(step.failures)


class StepTimeoutTest(unittest.TestCase):
    """A hung proof step must fail by name, not hold the batch all night.

    The incident: `./gradlew :app:testDebugUnitTest` hung with an idle worker,
    the gate had no timeout, and the prover thread blocked for 12 hours while
    the batch stayed `proving`. Every red, green and gate invocation runs
    through run_gradle, so one hard timeout here covers all four.
    """

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        self.gradlew = self.repo / "gradlew"
        self._prior = os.environ.pop("FOREMAN_STEP_TIMEOUT", None)

    def tearDown(self):
        os.environ.pop("FOREMAN_STEP_TIMEOUT", None)
        if self._prior is not None:
            os.environ["FOREMAN_STEP_TIMEOUT"] = self._prior

    def test_a_hung_step_fails_by_name_and_leaves_no_child_alive(self):
        pidfile = self.repo / "child.pid"
        self.gradlew.write_text(
            "#!/bin/sh\n"
            f"echo $$ > {pidfile}\n"
            "exec sleep 30\n")
        self.gradlew.chmod(0o755)
        os.environ["FOREMAN_STEP_TIMEOUT"] = "1"
        started = time.monotonic()
        step = run_gradle([str(self.gradlew)], self.repo)
        elapsed = time.monotonic() - started
        self.assertNotEqual(step.exit_code, 0)
        self.assertIn("timed out after 1s", step.stdout)
        self.assertLess(elapsed, 2.5,
                        "the timeout must kill the 30 s sleep, not wait it out")
        child = int(pidfile.read_text().strip())
        with self.assertRaises(ProcessLookupError,
                               msg="the timed-out child must be reaped, not "
                                   "left running"):
            os.kill(child, 0)

    def test_a_timeout_forces_a_nonzero_exit_even_when_the_wrapper_exits_zero(self):
        """The direct child can exit 0 while a descendant holds the pipes; the
        lint invocation checks only exit_code, so a killed step must never
        come back 0 and read as a passing lint."""
        self.gradlew.write_text(
            "#!/bin/sh\n"
            "sleep 30 &\n"
            "exit 0\n")
        self.gradlew.chmod(0o755)
        os.environ["FOREMAN_STEP_TIMEOUT"] = "1"
        started = time.monotonic()
        step = run_gradle([str(self.gradlew)], self.repo)
        self.assertLess(time.monotonic() - started, 8)
        self.assertNotEqual(step.exit_code, 0)
        self.assertIn("timed out after 1s", step.stdout)

    def test_the_escaped_pipe_fallback_waits_with_a_bound(self):
        """A grandchild that left the process group can hold the pipes after
        the group kill; the fallback must not call an unbounded wait() and
        block the prover thread forever."""
        from runner import _reap_after_timeout

        class FakePipe:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class StuckProc:
            def __init__(self):
                self.stdout, self.stderr = FakePipe(), FakePipe()
                self.killed = False
                self.waits = []

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("step", timeout)

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                self.waits.append(timeout)
                if timeout is None:
                    raise AssertionError("unbounded wait on a stuck step")
                raise subprocess.TimeoutExpired("step", timeout)

        proc = StuckProc()
        out, err = _reap_after_timeout(proc)
        self.assertEqual(out, "")
        self.assertIn("escaped its process group", err,
                      "the record must name why the output may be incomplete")
        self.assertTrue(proc.killed)
        self.assertEqual(proc.waits, [5], "the wait must be bounded")
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    def test_a_fast_step_is_unaffected(self):
        self.gradlew.write_text(
            '#!/bin/sh\n'
            f'RESULTS_DIR="{self.repo}/app/build/test-results/testDebugUnitTest"\n'
            'mkdir -p "$RESULTS_DIR"\n'
            'cat > "$RESULTS_DIR/TEST-com.example.FakeTest.xml" << EOF\n'
            '<testsuite name="com.example.FakeTest" tests="5" '
            'failures="0" errors="0"/>\n'
            'EOF\n')
        self.gradlew.chmod(0o755)
        # A bound well above any plausible shell startup: the 1 s ceiling
        # used by the hang tests can flake a loaded machine, and this test
        # is about the mechanism not firing at all.
        os.environ["FOREMAN_STEP_TIMEOUT"] = "30"
        step = run_gradle([str(self.gradlew)], self.repo)
        self.assertEqual(step.exit_code, 0)
        self.assertEqual(step.test_count, 5)
        self.assertEqual(step.failures, 0)
        self.assertNotIn("timed out", step.stdout)

    def test_the_default_timeout_is_thirty_minutes(self):
        from runner import STEP_TIMEOUT_S
        self.assertEqual(STEP_TIMEOUT_S, 1800)

    def test_a_bad_env_value_falls_back_to_the_default(self):
        from runner import STEP_TIMEOUT_S, step_timeout
        for bad in ("0", "-3", "nonsense", ""):
            os.environ["FOREMAN_STEP_TIMEOUT"] = bad
            self.assertEqual(step_timeout(), STEP_TIMEOUT_S, bad)
        os.environ["FOREMAN_STEP_TIMEOUT"] = "42"
        self.assertEqual(step_timeout(), 42)


class MeasuredChurnTest(unittest.TestCase):
    """Review Focus 4 depends on these being real. Hardcoded zeros made the
    test-deleting warning unreachable in production."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        tests = self.repo / "app" / "src" / "test"
        tests.mkdir(parents=True)
        (tests / "OldTest.kt").write_text("a test\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def passing_run(self, cmd, cwd):
        self._n = getattr(self, "_n", 0) + 1
        red = self._n % 2 == 1
        return Step(command=" ".join(cmd), exit_code=1 if red else 0, stdout="",
                    stderr="", test_count=8, failures=3 if red else 0)

    def test_deleting_a_test_is_measured(self):
        (self.repo / "app" / "src" / "test" / "OldTest.kt").unlink()
        (self.repo / "X.kt").write_text("two\n")
        p = prove_from_tree("Clock", "t", self.repo, self.passing_run, test_name="T")
        self.assertEqual(p.tests_removed, 1)
        self.assertTrue(any(s.level == "warn" and "test" in s.text
                            for s in signals(p)), signals(p))

    def test_a_no_op_reports_no_files_rather_than_the_previous_commit(self):
        p = prove_from_tree("Clock", "t", self.repo, self.passing_run, test_name="T")
        self.assertFalse(p.mutation.landed)
        self.assertEqual(p.files_changed, ())


class ScopeTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "Named.kt").write_text("one\n")
        (self.repo / "Other.kt").write_text("one\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def passing_run(self, cmd, cwd):
        self._n = getattr(self, "_n", 0) + 1
        red = self._n % 2 == 1
        return Step(command=" ".join(cmd), exit_code=1 if red else 0, stdout="",
                    stderr="", test_count=8, failures=3 if red else 0)

    def test_an_empty_scope_claims_nothing(self):
        """Calling a file out-of-scope when nothing was named would be a guess."""
        (self.repo / "Other.kt").write_text("two\n")
        p = prove_from_tree("Clock", "t", self.repo, self.passing_run,
                            test_name="T", scope=())
        self.assertEqual(p.out_of_scope, ())


class ScopeWithdrawnTest(unittest.TestCase):
    """out_of_scope is withdrawn, not computed. The first real dispatch moved
    seven strings from data/Licenses.kt into res/values/strings.xml -- exactly
    what the task asked -- and every path rule calls that out of scope. What
    was touched is a judgement, and files_changed already reports it."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "Named.kt").write_text("one\n")
        (self.repo / "res").mkdir()
        (self.repo / "res" / "strings.xml").write_text("<resources/>\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def passing_run(self, cmd, cwd):
        self._n = getattr(self, "_n", 0) + 1
        red = self._n % 2 == 1
        return Step(command=" ".join(cmd), exit_code=1 if red else 0, stdout="",
                    stderr="", test_count=8, failures=3 if red else 0)

    def test_scope_is_never_claimed(self):
        (self.repo / "res" / "strings.xml").write_text("<x/>\n")
        p = prove_from_tree("Clock", "t", self.repo, self.passing_run,
                            test_name="T", scope=("Named.kt",))
        self.assertEqual(p.out_of_scope, ())

    def test_files_changed_still_reports_the_truth(self):
        (self.repo / "res" / "strings.xml").write_text("<x/>\n")
        p = prove_from_tree("Clock", "t", self.repo, self.passing_run,
                            test_name="T", scope=("Named.kt",))
        self.assertEqual(p.files_changed, ("res/strings.xml",))
        v = verify(p)
        self.assertTrue(v.ok, v.failures)


class ProtectedBranchTest(unittest.TestCase):
    """Never commit to main. Branch off instead -- refusing was less safe,
    because the point is to keep commits off the trunk and branching achieves
    that rather than blocking on it."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def test_main_is_branched_off_not_committed_to(self):
        pre = check_preconditions("Clock", self.repo)
        self.assertEqual(pre.branch, "foreman/work")
        self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD").strip(),
                         "foreman/work")

    def test_uncommitted_work_survives_the_move(self):
        """A hand-driven prove has a dirty tree; checkout -b must carry it."""
        (self.repo / "X.kt").write_text("two\n")
        check_provable("Clock", self.repo)
        self.assertEqual(git(self.repo, "symbolic-ref", "--short", "HEAD").strip(),
                         "foreman/work")
        self.assertEqual((self.repo / "X.kt").read_text(), "two\n")

    def test_main_is_left_untouched(self):
        before = git(self.repo, "rev-parse", "main").strip()
        check_preconditions("Clock", self.repo)
        self.assertEqual(git(self.repo, "rev-parse", "main").strip(), before)

    def test_an_existing_work_branch_is_reused(self):
        check_preconditions("Clock", self.repo)
        git(self.repo, "checkout", "-q", "main")
        pre = check_preconditions("Clock", self.repo)
        self.assertEqual(pre.branch, "foreman/work")

    def test_a_feature_branch_is_left_alone(self):
        git(self.repo, "checkout", "-q", "-b", "fix/something")
        pre = check_preconditions("Clock", self.repo)
        self.assertEqual(pre.branch, "fix/something")


class ProveTaskTest(unittest.TestCase):
    """The hand-driven path: a human pastes the brief, drives the agent, and
    foreman proves what is in the tree. Same proof, no agent."""

    def setUp(self):
        self.repo = Path(tempfile.mkdtemp()) / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def passing_run(self, cmd, cwd):
        self._n = getattr(self, "_n", 0) + 1
        red = self._n % 2 == 1
        return Step(command=" ".join(cmd), exit_code=1 if red else 0, stdout="",
                    stderr="", test_count=8, failures=3 if red else 0)

    def test_a_clean_tree_is_refused_before_anything_happens(self):
        with self.assertRaises(Refusal) as ctx:
            check_provable("Clock", self.repo)
        self.assertIn("nothing to prove", str(ctx.exception))
        # and nothing was committed
        self.assertEqual(git(self.repo, "log", "--oneline").strip().count("\n"), 0)

    def test_a_dirty_tree_is_provable(self):
        (self.repo / "X.kt").write_text("two\n")
        self.assertEqual(check_provable("Clock", self.repo), "work")

    def test_a_protected_branch_is_branched_off_even_when_dirty(self):
        git(self.repo, "checkout", "-q", "-b", "main")
        (self.repo / "X.kt").write_text("two\n")
        self.assertEqual(check_provable("Clock", self.repo), "foreman/work")

    def test_it_proves_the_change_in_the_tree(self):
        (self.repo / "X.kt").write_text("two\n")
        (self.repo / ".foreman-test").write_text("X.provesIt\n", encoding="utf-8")
        p = prove_task("Clock", "Clock:review:x", self.repo, self.passing_run)
        v = verify(p)
        self.assertTrue(v.ok, v.failures)
        self.assertEqual(p.mutation.count, 1)
        self.assertTrue(p.clean_tree)
        self.assertEqual(p.files_changed, ("X.kt",))

    def test_the_marker_is_not_committed(self):
        (self.repo / "X.kt").write_text("two\n")
        (self.repo / ".foreman-test").write_text("X.provesIt\n", encoding="utf-8")
        prove_task("Clock", "Clock:review:x", self.repo, self.passing_run)
        tracked = git(self.repo, "ls-files").split()
        self.assertNotIn(".foreman-test", tracked)

    def test_a_vacuous_change_is_rejected(self):
        """The point of the proof: a test that passes either way is not a fix."""
        def always_green(cmd, cwd):
            return Step(command=" ".join(cmd), exit_code=0, stdout="", stderr="",
                        test_count=8, failures=0)
        (self.repo / "X.kt").write_text("two\n")
        p = prove_task("Clock", "Clock:review:x", self.repo, always_green)
        self.assertFalse(verify(p).ok)

    def test_a_held_lock_refuses(self):
        from sweepbridge import RepoLock
        (self.repo / "X.kt").write_text("two\n")
        with RepoLock("Clock", blocking=False):
            with self.assertRaises(Refusal):
                prove_task("Clock", "Clock:review:x", self.repo, self.passing_run)


class LogTailTest(unittest.TestCase):
    """The first prove run wrote a 160 KB batch record, almost all of it
    Gradle noise. What a reader needs is the tail where the failure is."""

    def test_a_long_log_is_kept_to_its_tail(self):
        from runner import LOG_TAIL, _tail
        big = "x" * (LOG_TAIL * 5) + "THE FAILURE"
        out = _tail(big)
        self.assertIn("THE FAILURE", out)
        self.assertLessEqual(len(out), LOG_TAIL + 40)

    def test_a_short_log_is_untouched(self):
        from runner import _tail
        self.assertEqual(_tail("short"), "short")


class WorktreeTest(unittest.TestCase):
    """Managed per-repo git worktree lifecycle under appstate.data_dir()."""

    def setUp(self):
        import appstate
        self.tmp = Path(tempfile.mkdtemp())
        self.data_root = self.tmp / "data"
        self._prev_data_dir = appstate._DATA_DIR_OVERRIDE
        appstate.set_data_dir(self.data_root)
        self.repo = self.tmp / "Clock"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n")
        (self.repo / ".gitignore").write_text("local.properties\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")

    def tearDown(self):
        import appstate
        appstate.set_data_dir(self._prev_data_dir)

    def test_ensure_worktree_creates_under_data_dir_and_leaves_main_clean(self):
        from runner import cleanup_worktree, ensure_worktree, worktree_path
        (self.repo / "local.properties").write_text("sdk.dir=/fake/sdk\n")
        wt = ensure_worktree("Clock", self.repo)
        self.assertEqual(wt, worktree_path("Clock"))
        self.assertEqual(wt, self.data_root / "worktrees" / "Clock")
        self.assertTrue(wt.is_dir())
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "foreman/work")
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "main")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((wt / "local.properties").read_text(), "sdk.dir=/fake/sdk\n")
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        cleanup_worktree("Clock", self.repo)
        self.assertFalse(wt.exists())

    def test_ensure_worktree_reuses_valid_worktree_even_when_dirty(self):
        from runner import cleanup_worktree, ensure_worktree
        wt1 = ensure_worktree("Clock", self.repo)
        (wt1 / "X.kt").write_text("wip\n")
        wt2 = ensure_worktree("Clock", self.repo)
        self.assertEqual(wt1, wt2)
        self.assertEqual((wt2 / "X.kt").read_text(), "wip\n")
        cleanup_worktree("Clock", self.repo)

    def test_ensure_worktree_recreates_stale_or_wrong_repo_directory(self):
        from runner import cleanup_worktree, ensure_worktree, worktree_path
        wt = worktree_path("Clock")
        wt.mkdir(parents=True)
        (wt / "stale.txt").write_text("broken\n")
        got = ensure_worktree("Clock", self.repo)
        self.assertEqual(got, wt)
        self.assertFalse((got / "stale.txt").exists())
        self.assertEqual(git(got, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "foreman/work")

        # Pointing worktrees/Clock at a different repo recreates it for self.repo
        other = self.tmp / "Other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        git(other, "config", "user.email", "t@t")
        git(other, "config", "user.name", "t")
        (other / "Y.kt").write_text("other\n")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "other init")
        got_other = ensure_worktree("Clock", other)
        self.assertEqual(got_other, wt)
        self.assertTrue((got_other / "Y.kt").exists())
        self.assertFalse((got_other / "X.kt").exists())
        cleanup_worktree("Clock", other)

    def test_ensure_worktree_handles_legacy_primary_checkout_on_work_branch(self):
        from runner import cleanup_worktree, ensure_worktree
        git(self.repo, "checkout", "-q", "-b", "foreman/work")
        (self.repo / "X.kt").write_text("two\n")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "fix")

        # Dirty legacy primary checkout refuses without modifying anything
        (self.repo / "X.kt").write_text("dirty\n")
        with self.assertRaises(Refusal) as ctx:
            ensure_worktree("Clock", self.repo)
        self.assertIn("foreman/work", str(ctx.exception))
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "foreman/work")

        # Clean legacy primary checkout switches back to main and mounts worktree
        (self.repo / "X.kt").write_text("two\n")
        wt = ensure_worktree("Clock", self.repo)
        self.assertEqual(git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "main")
        self.assertEqual((self.repo / "X.kt").read_text(), "one\n")
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         "foreman/work")
        self.assertEqual((wt / "X.kt").read_text(), "two\n")
        cleanup_worktree("Clock", self.repo)

    def test_ensure_worktree_refuses_legacy_work_branch_with_no_base_branch(self):
        from runner import ensure_worktree
        solo = self.tmp / "Solo"
        solo.mkdir()
        git(solo, "init", "-q", "-b", "foreman/work")
        git(solo, "config", "user.email", "t@t")
        git(solo, "config", "user.name", "t")
        (solo / "X.kt").write_text("one\n")
        git(solo, "add", "X.kt")
        git(solo, "commit", "-qm", "init")
        with self.assertRaises(Refusal):
            ensure_worktree("Solo", solo)

    def test_ensure_worktree_refuses_non_git_and_no_commit_repos(self):
        from runner import ensure_worktree
        plain = self.tmp / "plain"
        plain.mkdir()
        with self.assertRaises(Refusal):
            ensure_worktree("Plain", plain)
        empty = self.tmp / "empty"
        empty.mkdir()
        git(empty, "init", "-q", "-b", "main")
        with self.assertRaises(Refusal):
            ensure_worktree("Empty", empty)

    def test_cleanup_worktree_allows_branch_deletion_and_prune_clears_stale(self):
        import shutil
        from runner import cleanup_worktree, ensure_worktree, prune_worktrees
        wt = ensure_worktree("Clock", self.repo)
        cleanup_worktree("Clock", self.repo)
        self.assertFalse(wt.exists())
        git(self.repo, "branch", "-D", "foreman/work")
        self.assertEqual(git(self.repo, "branch", "--list", "foreman/work"), "")

        wt2 = ensure_worktree("Clock", self.repo)
        shutil.rmtree(wt2)
        prune_worktrees(self.repo)
        listed = git(self.repo, "worktree", "list", "--porcelain")
        self.assertNotIn(str(wt2), listed)
