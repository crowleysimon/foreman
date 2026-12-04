"""Tests for proof.py — the proof model and its machine verdict.

Ruling (round 1): verify keys on the PARSED COUNTS, not on transcript text.
`Step.test_count` and `Step.failures` are filled by Task 6's runner from
Gradle's JUnit XML reports (build/test-results/*/TEST-*.xml), whose
tests/failures attributes are exact and machine-readable. A real Gradle run
prints no test count at all ("BUILD SUCCESSFUL in 12s"), so the previous
`N tests completed` transcript sniffing rejected every genuine proof.

Consequences encoded below:

* RED must have failures > 0 and a positive test_count — the covering test
  failed without the fix.
* GREEN must have failures == 0 and a positive test_count.
* Either count being None (not measured) is a FAILURE, naming the step. An
  unmeasured proof is not a passing proof (constraint 9; the core property).
* test_count == 0 on either step is a failure — an empty run proves nothing.

Step.stdout/stderr remain as the human-readable record for the report the
partner reads; verify does not interpret them. Step.exit_code is judged for
GREEN: a proof claiming failures=0 while exiting non-zero is self-contradictory
and fails. RED has no exit-code check — a failing test and a broken build both
exit non-zero, and both are legitimate RED outcomes.
"""
import unittest

from proof import MutationCheck, Proof, Signal, Step, signals, verify


def step(exit_code=0, stdout="BUILD SUCCESSFUL in 12s", stderr="",
         command="./gradlew test", test_count=None, failures=None):
    return Step(command=command, exit_code=exit_code, stdout=stdout,
                stderr=stderr, test_count=test_count, failures=failures)


def good_proof(**over):
    kw = dict(
        task_id="Clock:review:abc123", repo="Clock",
        red=step(exit_code=1, stdout="BUILD FAILED in 12s",
                 test_count=5, failures=3),
        green=step(exit_code=0, stdout="BUILD SUCCESSFUL in 12s",
                   test_count=5, failures=0),
        mutation=MutationCheck(count=1, landed=True),
        files_changed=("app/src/main/java/X.kt",),
        tests_added=1, tests_removed=0,
        out_of_scope=(), commit="abc1234", clean_tree=True, attempts=1,
    )
    kw.update(over)
    return Proof(**kw)


class VerifyTest(unittest.TestCase):
    def test_a_good_proof_verdicts_ok(self):
        v = verify(good_proof())
        self.assertTrue(v.ok, v.failures)

    def test_red_that_passed_is_a_failure(self):
        v = verify(good_proof(red=step(exit_code=0,
                                       stdout="BUILD SUCCESSFUL in 12s",
                                       test_count=5, failures=0)))
        self.assertFalse(v.ok)
        self.assertTrue(any("red" in f for f in v.failures))

    def test_green_that_failed_is_a_failure(self):
        v = verify(good_proof(green=step(exit_code=1,
                                         stdout="BUILD FAILED in 12s",
                                         test_count=5, failures=2)))
        self.assertFalse(v.ok)
        self.assertTrue(any("green" in f for f in v.failures))

    def test_green_that_exits_nonzero_is_a_failure(self):
        """Round 2: claims GREEN (failures=0) but exits non-zero — self-contradictory."""
        v = verify(good_proof(green=step(exit_code=1,
                                         stdout="BUILD FAILED in 12s",
                                         test_count=5, failures=0)))
        self.assertFalse(v.ok)
        self.assertTrue(
            any("green" in f and "exit code 1" in f for f in v.failures),
            v.failures)

    def test_a_mutation_that_did_not_land_is_a_failure(self):
        """Constraint 5 from the spec — str.replace silently no-op'd."""
        v = verify(good_proof(mutation=MutationCheck(count=0, landed=False)))
        self.assertFalse(v.ok)
        self.assertTrue(any("mutation" in f for f in v.failures))

    def test_more_than_one_mutation_is_a_failure(self):
        v = verify(good_proof(mutation=MutationCheck(count=2, landed=True)))
        self.assertFalse(v.ok)

    def test_a_dirty_tree_is_a_failure(self):
        v = verify(good_proof(clean_tree=False))
        self.assertFalse(v.ok)
        self.assertTrue(any("tree" in f for f in v.failures))

    def test_an_out_of_scope_change_is_not_a_failure(self):
        """The spec says an out-of-scope edit is FLAGGED, not refused."""
        v = verify(good_proof(out_of_scope=("README.md",)))
        self.assertTrue(v.ok, v.failures)


class UnmeasuredProofTest(unittest.TestCase):
    """Review Focus 4 — an unmeasured proof must never read as success.

    Names kept from the original UnreadableProofTest: the intent (no
    measurement ⇒ refusal) is unchanged; only the instrument moved from
    transcript text to the parsed counts.
    """

    def test_empty_red_output_is_a_failure_not_a_pass(self):
        v = verify(good_proof(red=step(exit_code=0, stdout="", stderr="")))
        self.assertFalse(v.ok, "an unmeasured red reported success")

    def test_output_naming_no_tests_is_a_failure(self):
        # A build log that ran no tests writes no JUnit report: unmeasured.
        v = verify(good_proof(red=step(exit_code=1,
                                       stdout="BUILD SUCCESSFUL in 3s")))
        self.assertFalse(v.ok)

    def test_green_with_no_test_count_is_a_failure(self):
        v = verify(good_proof(green=step(exit_code=0,
                                         stdout="something else entirely")))
        self.assertFalse(v.ok)

    def test_all_failures_are_reported_not_just_the_first(self):
        v = verify(good_proof(
            red=step(exit_code=0), green=step(exit_code=1, test_count=5,
                                              failures=2),
            mutation=MutationCheck(count=0, landed=False), clean_tree=False,
        ))
        self.assertFalse(v.ok)
        self.assertGreaterEqual(len(v.failures), 3)


class CountsTest(unittest.TestCase):
    """The ruling: the parsed JUnit counts are the measurement, not text."""

    def test_unmeasured_red_is_a_failure(self):
        v = verify(good_proof(red=step(exit_code=1)))
        self.assertFalse(v.ok)
        self.assertTrue(
            any("red" in f and "not measured" in f for f in v.failures),
            v.failures)

    def test_unmeasured_green_is_a_failure(self):
        v = verify(good_proof(green=step(exit_code=0)))
        self.assertFalse(v.ok)
        self.assertTrue(
            any("green" in f and "not measured" in f for f in v.failures),
            v.failures)

    def test_red_with_zero_failures_is_a_failure(self):
        v = verify(good_proof(red=step(exit_code=0, test_count=5,
                                       failures=0)))
        self.assertFalse(v.ok)
        self.assertTrue(any("red" in f for f in v.failures), v.failures)

    def test_green_with_failures_is_a_failure(self):
        v = verify(good_proof(green=step(exit_code=1, test_count=5,
                                         failures=2)))
        self.assertFalse(v.ok)
        self.assertTrue(any("green" in f for f in v.failures), v.failures)

    def test_zero_test_count_is_a_failure_on_either_step(self):
        for name, over in (
            ("red", dict(red=step(exit_code=1, test_count=0, failures=3))),
            ("green", dict(green=step(exit_code=0, test_count=0,
                                      failures=0))),
        ):
            with self.subTest(step=name):
                v = verify(good_proof(**over))
                self.assertFalse(v.ok)
                self.assertTrue(any(name in f for f in v.failures), v.failures)


class SignalsTest(unittest.TestCase):
    """The risk column. The partner's approval model is 'scan a list, open what
    looks wrong', so the list must do the noticing."""

    def test_a_clean_small_fix_has_no_warning(self):
        sigs = signals(good_proof(tests_added=0))
        self.assertFalse([s for s in sigs if s.level == "warn"], sigs)

    def test_a_test_deleting_fix_is_flagged(self):
        """A fix can pass red-green while removing the protection it added."""
        sigs = signals(good_proof(tests_removed=2))
        self.assertTrue(any(s.level == "warn" and "test" in s.text for s in sigs))

    def test_an_out_of_scope_change_is_flagged(self):
        sigs = signals(good_proof(out_of_scope=("README.md",)))
        self.assertTrue(any(s.level == "warn" and "scope" in s.text for s in sigs))

    def test_a_retry_is_flagged(self):
        sigs = signals(good_proof(attempts=3))
        self.assertTrue(any(s.level == "warn" and "attempt" in s.text for s in sigs))

    def test_a_dirty_tree_is_flagged(self):
        sigs = signals(good_proof(clean_tree=False))
        self.assertTrue(any(s.level == "warn" and "tree" in s.text for s in sigs))

    def test_a_wide_fix_is_an_info_not_a_warning(self):
        sigs = signals(good_proof(files_changed=tuple(f"{i}.kt" for i in range(9))))
        self.assertTrue(any(s.level == "info" and "files" in s.text for s in sigs))
        self.assertFalse([s for s in sigs if s.level == "warn"], sigs)

    def test_added_tests_are_reported_as_info(self):
        sigs = signals(good_proof(tests_added=1))
        self.assertTrue(any(s.level == "info" and "test" in s.text for s in sigs))
