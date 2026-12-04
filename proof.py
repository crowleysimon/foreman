"""A fix's proof, and the machine verdict on it.

`verify` is pure: it holds no state and does no IO, so "did this proof prove
anything" is testable without running Gradle.

The single most important property here is that an UNMEASURED proof fails.
There is no branch that returns ok=True when a step's counts are missing or
say the run did not prove what it claims. An instrument that reports success
without a measurement is the confidently wrong instrument this whole design
exists to prevent.

The measurement is the parsed JUnit XML report -- the TEST-*.xml files Gradle
writes under build/test-results/, whose tests/failures attributes are exact
and machine-readable. Task 6's runner fills Step.test_count and Step.failures
from those reports; that is where the numbers come from. Build-log text is NOT
the source of truth: a real Gradle run prints no test count at all ("BUILD
SUCCESSFUL in 12s"), so sniffing stdout for "N tests completed" rejects every
genuine proof.

Step.stdout/stderr are kept as the human-readable record -- they matter for
the report the partner reads -- but verify does not interpret them.
Step.exit_code is judged only for GREEN: a proof claiming failures=0 while
exiting non-zero is self-contradictory and fails. RED has no exit-code check
-- a failing test and a broken build both exit non-zero, and both are
legitimate RED outcomes; the counts distinguish them, the exit code cannot.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    # Parsed from the JUnit XML report by Task 6's runner. Both None means
    # "not measured", and an unmeasured step is a failure, never a pass.
    test_count: int | None = None
    failures: int | None = None


@dataclass(frozen=True)
class MutationCheck:
    count: int
    landed: bool


@dataclass(frozen=True)
class Proof:
    task_id: str
    repo: str
    red: Step
    green: Step
    mutation: MutationCheck
    files_changed: tuple[str, ...]
    tests_added: int
    tests_removed: int
    out_of_scope: tuple[str, ...]
    commit: str
    clean_tree: bool
    attempts: int


@dataclass(frozen=True)
class Verdict:
    ok: bool
    failures: tuple[str, ...]


def _step_failures(step_name: str, s: Step, *, must_fail: bool) -> list[str]:
    """Judge one step by its measured counts. Pure; never raises on absence.

    must_fail=True is RED: the covering test must have FAILED without the
    fix (failures > 0). must_fail=False is GREEN: it must have PASSED with
    the fix (failures == 0). Either count missing is "not measured" and is
    itself the failure -- an unmeasured proof is not a passing proof.
    """
    out: list[str] = []
    if s.test_count is None or s.failures is None:
        out.append(
            f"{step_name}: not measured — test_count={s.test_count!r}, "
            f"failures={s.failures!r}; an unmeasured proof is not a passing proof"
        )
        return out
    if s.test_count <= 0:
        out.append(
            f"{step_name}: test_count={s.test_count} — no tests ran; "
            "an empty run proves nothing"
        )
    if must_fail:
        if s.failures <= 0:
            out.append(
                f"{step_name}: the covering test passed without the fix — "
                f"it cannot fail (failures={s.failures})"
            )
    else:
        if s.failures != 0:
            out.append(
                f"{step_name}: the covering test failed with the fix "
                f"(failures={s.failures})"
            )
    return out


def verify(p: Proof) -> Verdict:
    failures: list[str] = []

    # RED: without the fix, the covering test must FAIL. The verdict is the
    # parsed count, never the transcript: failures > 0 and a positive
    # test_count, or the step was not measured and cannot count as proved.
    failures.extend(_step_failures("red", p.red, must_fail=True))

    # GREEN: with the fix, it must PASS -- failures == 0, positive count.
    failures.extend(_step_failures("green", p.green, must_fail=False))

    # ...and the step must have exited cleanly. A proof that claims GREEN
    # (failures=0) while exiting non-zero is self-contradictory, and a
    # self-contradictory proof fails. No symmetric check on RED: a failing
    # test and a broken build both exit non-zero, and both are legitimate
    # RED outcomes -- the counts distinguish them, the exit code cannot.
    if p.green.exit_code != 0:
        if p.green.test_count is not None and p.green.failures is not None:
            failures.append(
                f"green: exit code {p.green.exit_code} with passing tests — "
                "something went wrong even though the tests passed"
            )

    if not p.mutation.landed or p.mutation.count != 1:
        failures.append(
            f"mutation: expected exactly one edit to land, count={p.mutation.count} "
            f"landed={p.mutation.landed}"
        )
    if not p.clean_tree:
        failures.append("tree: working tree is not clean at the end of the run")
    # out_of_scope is NOT a failure. The spec is explicit: an out-of-scope edit
    # is FLAGGED for the partner to judge; only an out-of-scope staged change is
    # refused. A fix that moves strings into strings.xml must touch strings.xml,
    # and refusing that made the first real dispatch fail a good fix.

    return Verdict(ok=not failures, failures=tuple(failures))


@dataclass(frozen=True)
class Signal:
    """One line in the list's risk column."""
    level: str      # "warn" or "info"
    text: str


_WIDE_FIX = 6


def signals(p: Proof) -> tuple[Signal, ...]:
    """The risk column, so the list does the noticing.

    The partner's approval model is "scan a list, open what looks wrong". That
    only works if the list marks the things worth opening. A fix that deletes a
    test is the clearest case: it can pass red-green while removing the very
    protection it was supposed to add.

    Levels are deliberate: "warn" means a person should look, "info" means it is
    worth knowing but not suspicious. A wide fix is the second, not the first --
    flagging every six-file change as risky trains the reader to ignore the
    column.
    """
    out: list[Signal] = []
    if not p.mutation.landed or p.mutation.count != 1:
        out.append(Signal("warn", "no change landed"))
    if p.tests_removed:
        out.append(Signal("warn", f"removes {p.tests_removed} test(s)"))
    if p.out_of_scope:
        out.append(Signal("warn",
                           f"{len(p.out_of_scope)} file(s) outside the task's scope"))
    if not p.clean_tree:
        out.append(Signal("warn", "tree not clean at the end"))
    if p.attempts > 1:
        out.append(Signal("warn", f"{p.attempts} attempts"))
    if len(p.files_changed) >= _WIDE_FIX:
        out.append(Signal("info", f"{len(p.files_changed)} files"))
    if p.tests_added:
        out.append(Signal("info", f"+{p.tests_added} test(s)"))
    return tuple(out)
