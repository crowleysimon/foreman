"""The durable record of a dispatch, which is what the list renders.

On disk, not in memory. A batch takes many minutes and `serve` may restart
mid-run; a record held only in memory would orphan every running fix and the
list would come back empty with no explanation.

The id carries microseconds. Second resolution was the obvious choice and it
is wrong: three batches created in one second -- which is exactly what a test
or a fast dispatch loop does -- would share an id and the last would silently
overwrite the others.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import appstate
from proof import MutationCheck, Proof, Signal, Step, signals

BATCH_DIR: Path = appstate.FOREMAN_ROOT / "batches"

STATES = ("queued", "starting", "running", "parked", "proving",
          "done", "failed", "rejected", "aborted")
ACTIVE = ("queued", "starting", "running", "parked", "proving")

_OLD = {"pending": "queued"}


@dataclass(frozen=True)
class Entry:
    task_id: str
    repo: str
    status: str          # queued | starting | running | parked | proving | done | failed | rejected | aborted
    note: str
    proof: dict | None
    session_id: str = ""
    question: dict | None = None
    cost: float = 0.0
    attempts: int = 1
    last_activity: str = ""
    parked_at: str = ""
    model: str = ""
    model_tier: str = ""
    tried_free: tuple[str, ...] = ()
    failover_count: int = 0
    last_error_kind: str = ""

    def risk(self) -> tuple[Signal, ...]:
        """The signals for this row. No proof means nothing to say yet."""
        if not self.proof:
            return ()
        return signals(proof_from_dict(self.proof))


@dataclass(frozen=True)
class Batch:
    id: str
    repo: str
    started: str
    entries: tuple[Entry, ...]
    gate: dict | None
    origin: str = ""


def proof_from_dict(d: dict) -> Proof:
    """Rebuild a Proof from its stored form. Tolerant of a missing step field
    so a record written by an older revision still loads."""
    def _step(s: dict) -> Step:
        return Step(command=s.get("command", ""), exit_code=s.get("exit_code", 1),
                    stdout=s.get("stdout", ""), stderr=s.get("stderr", ""),
                    test_count=s.get("test_count"), failures=s.get("failures"))
    m = d.get("mutation") or {}
    return Proof(
        task_id=d["task_id"], repo=d["repo"],
        red=_step(d["red"]), green=_step(d["green"]),
        mutation=MutationCheck(count=m.get("count", 0), landed=bool(m.get("landed"))),
        files_changed=tuple(d.get("files_changed", ())),
        tests_added=int(d.get("tests_added", 0)),
        tests_removed=int(d.get("tests_removed", 0)),
        out_of_scope=tuple(d.get("out_of_scope", ())),
        commit=d.get("commit", ""), clean_tree=bool(d.get("clean_tree")),
        attempts=int(d.get("attempts", 1)),
    )


def _path(batch_id: str) -> Path:
    return BATCH_DIR / f"{batch_id}.json"


def new_batch(repo: str, task_ids: Sequence[str], started: str, *, origin: str = "") -> Batch:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return Batch(
        id=f"{repo}-{stamp}", repo=repo, started=started, gate=None,
        entries=tuple(Entry(task_id=t, repo=repo, status="queued", note="", proof=None)
                      for t in task_ids),
        origin=origin,
    )


def save(b: Batch) -> None:
    appstate.write_json(_path(b.id), dataclasses.asdict(b))


def load(batch_id: str) -> Batch:
    raw = appstate.read_json(_path(batch_id), None, want=dict)
    if raw is None:
        raise ValueError(f"{_path(batch_id)}: no such batch")

    def _entry(raw_e: dict) -> Entry:
        raw_e = dict(raw_e)
        raw_e["status"] = _OLD.get(raw_e.get("status"), raw_e.get("status"))
        if "tried_free" in raw_e:
            tf = raw_e["tried_free"]
            raw_e["tried_free"] = tuple(str(x) for x in tf if x) if isinstance(tf, (list, tuple)) else ()
        allowed = {f.name for f in dataclasses.fields(Entry)}
        raw_e = {k: v for k, v in raw_e.items() if k in allowed}
        return Entry(**raw_e)

    return Batch(
        id=raw["id"], repo=raw["repo"], started=raw["started"],
        entries=tuple(_entry(e) for e in raw.get("entries", [])),
        gate=raw.get("gate"),
        origin=str(raw.get("origin") or ""),
    )


def list_batches() -> list[str]:
    if not BATCH_DIR.is_dir():
        return []
    return sorted(p.stem for p in BATCH_DIR.glob("*.json"))
