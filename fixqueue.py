"""Findings become tasks, and foreman's view agrees with sweep's queue.

The queue on disk is sweep's, in sweep's format, written through sweep's
functions. sync_repo is the single call that reconciles the two: it builds
tasks from review findings and folds them into what is already there with
merge_queue, which is what keeps a `done` or `rejected` task from being
resurrected when the same bug is confirmed again. Sweep's merge_queue docstring
spends its length warning that a wrong merge resets `done` to `pending` and
drops worker state "silently, exit 0" -- so it is called here, never
reimplemented.

Name note: this module is named `fixqueue`, not `queue`. The brief named it
`queue`, but `queue` is a stdlib module (queue.Queue); a foreman module of
that name would shadow it for anything importing it from foreman, and any
`import queue` anywhere would silently get foreman's module instead.
test_no_module_name_collisions (tests/test_sweepbridge.py) enforces that no
foreman module name collides with sys.stdlib_module_names or sweep's own
module names -- the same reasoning that forced `reviewfindings` (sweep has
`findings`) in Task 2 and `appstate` (sweep has `state`).
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

from proposals import PROPOSAL_RULE, Proposal
from reviewfindings import REVIEW_RULE
from sweepbridge import (
    Evidence,
    Finding,
    Task,
    build_queue,
    load_queue,
    merge_queue,
    save_queue,
)

SOURCES = ("review", "sweep", "proposal")
PROPOSAL_SECTION = "proposal"


def task_source(t: Task) -> str:
    """"review", "proposal" or "sweep", from the task's rule_id.

    reviewfindings stamps every review finding with the sentinel
    REVIEW_RULE = "review"; an approved proposal carries PROPOSAL_RULE =
    "proposal"; sweep's audit tasks carry guideline rule ids
    (s5-string-resources and friends). Bugs never share a queue with
    proposals: `feature` decisions are filtered out by
    findings_from_confirmations and never reach build_queue -- a proposal only
    enters the queue through approve_proposal, after a human approves it.
    """
    if t.rule_id == PROPOSAL_RULE:
        return "proposal"
    if t.rule_id == "plan-task":
        return "plan"
    return "review" if t.rule_id == REVIEW_RULE else "sweep"


def provenance_source(t: Task | None) -> str:
    """The provenance's name for a task's origin.

    The classifier names review and proposal; a rule it only buckets as
    "sweep" (sweep's own audit rules) keeps its raw rule id rather than the
    bucket, and no matched task is the empty string.
    """
    if t is None:
        return ""
    source = task_source(t)
    return source if source != "sweep" else t.rule_id


def proposal_finding(p: Proposal) -> Finding:
    """One proposal becomes one finding; the id is the proposal id so a
    repeated approval merges instead of forking (merge_queue retention)."""
    shots = tuple(Evidence("shot", f"{r.run_id}:{r.shot}", p.argument)
                  for r in p.refs)
    evidence = shots + (Evidence("argument", p.id, p.argument),)
    detail = (f"Suggested by {p.source}; approved for implementation. "
              f"{len(p.refs)} referenced screen(s).")
    return Finding(id=p.id, repo=p.repo, rule_id=PROPOSAL_RULE,
                   section=PROPOSAL_SECTION, severity=p.priority,
                   summary=p.title, evidence=evidence, detail=detail)


def approve_proposal(p: Proposal) -> str:
    """Queue the proposal as an ordinary pending task and return its id."""
    merged = sync_repo(p.repo, [proposal_finding(p)])
    for t in merged:
        if t.finding_id == p.id:
            return t.id
    raise ValueError(f"approve_proposal: {p.id} did not reach the queue")


def sync_repo(repo: str, review_findings: Iterable[Finding],
              root: Path | None = None) -> list[Task]:
    """Fold review findings into the repo's queue and return the result.

    build_queue turns findings into `pending` tasks with zero attempts; that
    is all it can know. merge_queue folds them into whatever is already on
    disk, keeping each task's `status` and `attempts`, retaining tasks whose
    finding is no longer reported, and appending genuinely new tasks -- the
    three rules that keep a `done` or `rejected` task from being resurrected
    (constraint 12). save_queue then writes the merged queue in sweep's
    format, through sweep's own function.

    `root` is part of foreman's screen signatures; the queue's on-disk
    location is sweep's state (sweep's state.QUEUE_DIR, retargeted in tests
    by reloading that module), so it is not needed here.
    """
    fresh = build_queue(repo, list(review_findings))
    merged = merge_queue(fresh, load_queue(repo))
    save_queue(repo, merged)
    return merged


def queue_rows(repo: str, root: Path | None = None) -> list[dict]:
    """The Queue screen's payload. One row per task.

    `citations` is the number of per-shot confirmations behind the task --
    len(t.evidence), since build_queue carries one evidence tuple per finding
    citation. `source` names where the task came from: a human's review
    round, or sweep's own audit.
    """
    out = []
    for t in load_queue(repo):
        out.append({
            "id": t.id,
            "repo": t.repo,
            "rule_id": t.rule_id,
            "severity": t.severity,
            "summary": t.summary,
            "status": t.status,
            "attempts": t.attempts,
            "source": task_source(t),
            "citations": len(t.evidence),
        })
    return out
