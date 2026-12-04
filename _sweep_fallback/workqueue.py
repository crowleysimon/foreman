"""Standalone workqueue model used when sibling `../sweep` is not present."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import state
from findings import SEVERITIES, Finding, sort_by_severity

STATUSES = ("pending", "in_progress", "done", "rejected", "blocked")
TERMINAL = ("done", "rejected", "blocked")


@dataclass(frozen=True)
class Task:
    id: str
    repo: str
    rule_id: str
    severity: str
    finding_id: str
    summary: str
    evidence: tuple[tuple[str, str, str], ...]
    attempts: int
    status: str


def build_queue(repo: str, findings: Iterable[Finding]) -> list[Task]:
    mine = [f for f in findings if f.repo == repo]
    seen: set[str] = set()
    tasks: list[Task] = []
    for f in sort_by_severity(mine):
        if f.id in seen:
            continue
        seen.add(f.id)
        tasks.append(
            Task(
                id=f.id,
                repo=f.repo,
                rule_id=f.rule_id,
                severity=f.severity,
                finding_id=f.id,
                summary=f.summary,
                evidence=tuple((e.kind, e.ref, e.excerpt) for e in f.evidence),
                attempts=0,
                status="pending",
            )
        )
    return tasks


def _task_sort_key(t: Task) -> tuple:
    order = {s: i for i, s in enumerate(SEVERITIES)}
    return (order.get(t.severity, len(order)), t.repo, t.rule_id, t.id)


def merge_queue(fresh: Iterable[Task], existing: Iterable[Task]) -> list[Task]:
    by_id = {t.id: t for t in existing}
    out: list[Task] = []
    for t in fresh:
        old = by_id.get(t.id)
        if old is None:
            out.append(t)
            continue
        out.append(
            Task(
                id=t.id,
                repo=t.repo,
                rule_id=t.rule_id,
                severity=t.severity,
                finding_id=t.finding_id,
                summary=t.summary,
                evidence=t.evidence,
                attempts=old.attempts,
                status=old.status,
            )
        )
    fresh_ids = {t.id for t in fresh}
    out.extend(t for t in existing if t.id not in fresh_ids)
    return sorted(out, key=_task_sort_key)


def queue_path(repo: str) -> Path:
    return state.QUEUE_DIR / f"{repo}.json"


def task_to_dict(t: Task) -> dict:
    return {
        "id": t.id,
        "repo": t.repo,
        "rule_id": t.rule_id,
        "severity": t.severity,
        "finding_id": t.finding_id,
        "summary": t.summary,
        "evidence": [list(e) for e in t.evidence],
        "attempts": t.attempts,
        "status": t.status,
    }


def task_from_dict(d: dict) -> Task:
    return Task(
        id=d["id"],
        repo=d["repo"],
        rule_id=d["rule_id"],
        severity=d["severity"],
        finding_id=d["finding_id"],
        summary=d["summary"],
        evidence=tuple(tuple(e) for e in d.get("evidence", [])),
        attempts=int(d.get("attempts", 0)),
        status=d.get("status", "pending"),
    )


def load_queue(repo: str) -> list[Task]:
    return state.read_json_records(queue_path(repo), "tasks", task_from_dict)


def save_queue(repo: str, tasks: Iterable[Task]) -> None:
    state.write_json(queue_path(repo), [task_to_dict(t) for t in tasks])


def next_task(repo: str) -> Task | None:
    for t in load_queue(repo):
        if t.status in TERMINAL:
            continue
        if t.status == "pending":
            return t
    return None


def advance(repo: str, task_id: str, status: str, attempts: int | None = None) -> Task | None:
    if status not in STATUSES:
        raise ValueError(f"status {status!r} is not one of {STATUSES}")
    tasks = load_queue(repo)
    out: list[Task] = []
    updated: Task | None = None
    for t in tasks:
        if t.id == task_id:
            t = Task(
                id=t.id,
                repo=t.repo,
                rule_id=t.rule_id,
                severity=t.severity,
                finding_id=t.finding_id,
                summary=t.summary,
                evidence=t.evidence,
                attempts=t.attempts if attempts is None else attempts,
                status=status,
            )
            updated = t
        out.append(t)
    if updated is not None:
        save_queue(repo, out)
    return updated
