import unittest

from gate import GATE_COMMANDS, Gate, run_gate
from proof import Step


def step(exit_code=0, test_count=10, failures=0, command="gradlew"):
    return Step(command=command, exit_code=exit_code, stdout="", stderr="",
                test_count=test_count, failures=failures)


class GateTest(unittest.TestCase):
    def test_the_two_invocations_run_separately_in_order(self):
        """The gradle path is resolved against the repo; the task is what names
        the invocation. Compare the meaningful part, in order."""
        calls = []
        def run(cmd, cwd):
            calls.append(tuple(cmd))
            return step()
        run_gate("/repo", run)
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[1:] for c in calls],
                         [GATE_COMMANDS[0][1:], GATE_COMMANDS[1][1:]])
        self.assertEqual([c[0] for c in calls], ["/repo/gradlew", "/repo/gradlew"])

    def test_the_commands_are_never_combined(self):
        """Constraint 13 — co-running them crashes lint's K2 FIR analysis."""
        for cmd in GATE_COMMANDS:
            self.assertEqual(sum(1 for part in cmd if part.startswith(":app:")), 1)

    def test_both_green_passes(self):
        g = run_gate("/repo", lambda c, p: step())
        self.assertTrue(g.passed)
        self.assertEqual(len(g.runs), 2)

    def test_a_failing_test_invocation_fails_the_gate_and_names_it(self):
        calls = []
        def run(cmd, cwd):
            calls.append(cmd)
            return step(exit_code=1, failures=2) if len(calls) == 1 else step()
        g = run_gate("/repo", run)
        self.assertFalse(g.passed)
        self.assertIn("testDebugUnitTest", g.reason)

    def test_a_failing_lint_invocation_fails_the_gate(self):
        calls = []
        def run(cmd, cwd):
            calls.append(cmd)
            return step() if len(calls) == 1 else step(exit_code=1, test_count=None, failures=None)
        g = run_gate("/repo", run)
        self.assertFalse(g.passed)
        self.assertIn("lint", g.reason)

    def test_a_timed_out_lint_step_fails_the_gate_and_names_the_timeout(self):
        """Lint has no test count to fall back on: a killed lint step comes
        back with an odd exit code, and the verdict must name the timeout
        rather than read as a generic failure."""
        calls = []
        def run(cmd, cwd):
            calls.append(cmd)
            if len(calls) == 1:
                return step()
            return Step(command=" ".join(cmd), exit_code=-9,
                        stdout="timed out after 1800s", stderr="",
                        test_count=None, failures=None)
        g = run_gate("/repo", run)
        self.assertFalse(g.passed)
        self.assertIn("timed out", g.reason)

    def test_an_unmeasured_test_invocation_is_not_a_pass(self):
        """The lesson run_gradle already learned: no count is not success."""
        g = run_gate("/repo", lambda c, p: step(test_count=None, failures=None))
        self.assertFalse(g.passed)
        self.assertIn("not measured", g.reason)

    def test_zero_test_count_fails_gate_closed_and_stops_before_lint(self):
        calls = []

        def run(cmd, cwd):
            calls.append(cmd)
            return step(exit_code=0, test_count=0, failures=0)

        g = run_gate("/repo", run)
        self.assertFalse(g.passed)
        self.assertIn("no unit tests ran (test_count=0)", g.reason)
        self.assertEqual(len(calls), 1)

    def test_negative_test_count_fails_gate_closed(self):
        calls = []

        def run(cmd, cwd):
            calls.append(cmd)
            return step(exit_code=0, test_count=-1, failures=0)

        g = run_gate("/repo", run)
        self.assertFalse(g.passed)
        self.assertIn("test_count=-1", g.reason)
        self.assertEqual(len(calls), 1)

    def test_a_green_lint_with_no_test_count_is_a_pass(self):
        """Lint reports no tests at all. Its absence must not read as unmeasured.

        The verdict is keyed on WHICH invocation ran, not on what the Step's
        command string happens to say — the injected runner builds that string.
        """
        calls = []
        def run(cmd, cwd):
            calls.append(cmd)
            real_lint = len(calls) == 2
            return step(test_count=None, failures=None, command=" ".join(cmd)) if real_lint else step()
        g = run_gate("/repo", run)
        self.assertTrue(g.passed, g.reason)

    def test_the_gate_stops_at_the_first_failure(self):
        """Lint after a failed test run tells you nothing and costs minutes."""
        calls = []
        def run(cmd, cwd):
            calls.append(cmd)
            return step(exit_code=1, failures=1)
        run_gate("/repo", run)
        self.assertEqual(len(calls), 1)


class LintCountsTest(unittest.TestCase):
    """A lint run reports no tests. Echoing the test run's counts made the
    record read as though lint had run eight of them."""

    def test_the_lint_run_does_not_carry_the_test_runs_counts(self):
        def run(cmd, cwd):
            return step(test_count=8, failures=0)
        g = run_gate("/repo", run)
        self.assertTrue(g.passed, g.reason)
        self.assertEqual(g.runs[0].test_count, 8)
        self.assertIsNone(g.runs[1].test_count)
        self.assertIsNone(g.runs[1].failures)
