"""Triage decisions, and the rule that makes them worth keeping.

Every dismissal stores a reason (spec constraint 8). The reason is the
highest-value data in the system: family/triage-log.md and
SESSION-HANDOFF.md section 4 are catalogues of the same judge false positives
recurring, and a stored reason is what feeds back into rules.json and the
briefs so they stop. A dismissal with a trivial reason is therefore rejected
rather than stored -- laundering it into noise costs more than losing it.

Bugs and proposals never share a collection (spec constraint 6).
"""
from __future__ import annotations

from dataclasses import dataclass

import appstate

DECISION_KINDS = ("confirm", "dismiss", "feature", "clean")

# Kinds that record a judgement about a defect, and therefore need a note.
_NOTED_KINDS = frozenset({"confirm", "dismiss", "feature"})
_MIN_NOTE = 12

_TRIVIAL = frozenset({"", "n/a", "na", "none", "nil", "x", ".", "-", "--", "?", "tbd", "todo"})


class DecisionError(ValueError):
    """A decision was rejected. Always names the field and the reason."""


@dataclass(frozen=True)
class Decision:
    shot_id: str
    run_id: str
    app: str
    route: str
    kind: str
    note: str
    target_finding_id: str | None
    at: str


def _is_trivial(note: str) -> bool:
    stripped = note.strip()
    return stripped.lower() in _TRIVIAL or len(stripped) < _MIN_NOTE


def make_decision(
    *,
    shot_id: str,
    run_id: str,
    app: str,
    route: str,
    kind: str,
    note: str,
    at: str,
    target_finding_id: str | None = None,
) -> Decision:
    if kind not in DECISION_KINDS:
        raise DecisionError(
            f"kind {kind!r} is not one of {DECISION_KINDS}"
        )
    if kind in _NOTED_KINDS:
        if not note.strip():
            raise DecisionError(f"kind {kind!r} requires a reason")
        if _is_trivial(note):
            raise DecisionError(
                f"kind {kind!r} requires a substantive reason "
                f"(at least {_MIN_NOTE} characters, not {note.strip()!r})"
            )
    return Decision(
        shot_id=shot_id,
        run_id=run_id,
        app=app,
        route=route,
        kind=kind,
        note=note,
        target_finding_id=target_finding_id,
        at=at,
    )


class DecisionStore:
    """One JSON file per run. A re-decision replaces; it never duplicates."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.path = appstate.DECISIONS_DIR / f"{run_id}.json"

    def all(self) -> list[Decision]:
        raw = appstate.read_json(self.path, [], want=list)
        out: list[Decision] = []
        for n, d in enumerate(raw):
            if not isinstance(d, dict):
                raise ValueError(f"{self.path}: record {n} is not an object")
            try:
                out.append(Decision(
                    shot_id=str(d["shot_id"]), run_id=str(d["run_id"]),
                    app=str(d["app"]), route=str(d["route"]),
                    kind=str(d["kind"]), note=str(d["note"]),
                    target_finding_id=d.get("target_finding_id"),
                    at=str(d["at"]),
                ))
            except KeyError as exc:
                raise ValueError(f"{self.path}: record {n} is missing {exc}") from exc
        return out

    def for_shot(self, shot_id: str) -> Decision | None:
        for d in self.all():
            if d.shot_id == shot_id:
                return d
        return None

    def put(self, d: Decision) -> None:
        with appstate.file_lock(f"decision-{self.run_id}"):
            existing = [x for x in self.all() if x.shot_id != d.shot_id]
            existing.append(d)
            existing.sort(key=lambda x: x.shot_id)
            appstate.write_json(self.path, [_to_dict(x) for x in existing])

    def bugs(self) -> list[Decision]:
        return [d for d in self.all() if d.kind == "confirm"]

    def proposals(self) -> list[Decision]:
        return [d for d in self.all() if d.kind == "feature"]


def _to_dict(d: Decision) -> dict:
    return {
        "shot_id": d.shot_id, "run_id": d.run_id, "app": d.app,
        "route": d.route, "kind": d.kind, "note": d.note,
        "target_finding_id": d.target_finding_id, "at": d.at,
    }
