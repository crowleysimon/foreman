"""The batch gate: two Gradle invocations, separately, at a repo's tip.

Constraint 13 exists because co-running them crashes lint's K2 FIR analysis.
GATE_COMMANDS is a tuple of two and run_gate loops; there is deliberately no
way to spell "both in one invocation" here.

Verdicts come from parsed test counts, never from a build log. `./gradlew`
prints `BUILD SUCCESSFUL in 12s` and no test count at all -- the same
measurement problem run_gradle already solved by reading the JUnit XML. The
injected `run` is what does that; this module only sequences and judges.

The unmeasured check is keyed on WHICH invocation ran, never on what the
returned Step's `command` string happens to say. The injected runner builds
that string, so reading it would be judging a field this module does not
control -- and a lint run legitimately reports no tests at all.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from proof import Step

GATE_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("./gradlew", ":app:testDebugUnitTest"),
    ("./gradlew", ":app:lintDebug"),
)


@dataclass(frozen=True)
class GateRun:
    command: str
    exit_code: int
    test_count: int | None
    failures: int | None
    stdout: str


@dataclass(frozen=True)
class Gate:
    passed: bool
    runs: tuple[GateRun, ...]
    reason: str


def _is_test_invocation(command: tuple[str, ...]) -> bool:
    """True for the invocation that actually runs tests."""
    return any("testDebugUnitTest" in part for part in command)


def run_gate(repo_path: Path, run: Callable[[list[str], Path], Step]) -> Gate:
    """Both invocations, in order, stopping at the first failure."""
    repo_path = Path(repo_path)
    runs: list[GateRun] = []
    for command in GATE_COMMANDS:
        argv = [str(repo_path / command[0]), *command[1:]]
        s = run(argv, repo_path)
        # A lint run reports no tests. Echoing the previous invocation's
        # counts made the record read as though lint had run eight of them.
        test_run = _is_test_invocation(command)
        runs.append(GateRun(command=" ".join(command), exit_code=s.exit_code,
                            test_count=s.test_count if test_run else None,
                            failures=s.failures if test_run else None,
                            stdout=s.stdout))
        if s.exit_code != 0:
            # A step the runner killed at its ceiling comes back with -9 (or
            # its stdout carries the runner's timeout line). Lint is judged
            # on its exit code alone, so the reason must name the timeout,
            # not read as a generic failure.
            timed_out = (s.exit_code == -9
                         or "timed out after" in (s.stdout or ""))
            return Gate(
                passed=False, runs=tuple(runs),
                reason=(f"{command[1]} timed out" if timed_out
                        else f"{command[1]} failed (exit {s.exit_code})"))
        if _is_test_invocation(command) and (s.test_count is None or s.test_count <= 0):
            if s.test_count is None:
                reason = (f"{command[1]} produced no test count -- not measured, "
                          f"not passed")
            else:
                reason = f"{command[1]}: no unit tests ran (test_count={s.test_count})"
            return Gate(passed=False, runs=tuple(runs), reason=reason)
    return Gate(passed=True, runs=tuple(runs), reason="both invocations green")
