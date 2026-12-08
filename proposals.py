"""Suggestions, stored apart from bugs until a human approves one.

A proposal is not a finding: it carries an argument and references, and it
must never reach the fix queue before an explicit approval (global constraint
1). The store is one JSON file per repo; every reference is validated against
a real run bundle at ingestion, which is the anti-hallucination gate (R2).
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import appstate
import bundle
from bundle import read_bundle
from sweepbridge import SEVERITIES

PROPOSALS_DIR: Path = appstate.FOREMAN_ROOT / "proposals"

SOURCES = ("review", "critique", "propagation", "contract-check", "manual",
           "handover")
STATUSES = ("open", "approved", "denied", "parked-low-value")
PROPOSAL_RULE = "proposal"

# Value model weights. Benefit tier over effort, scaled by confidence.
BENEFIT_WEIGHTS = {"high": 3, "medium": 2, "low": 1}
EFFORT_WEIGHTS = {"S": 1, "M": 2, "L": 3}
CONFIDENCE_WEIGHTS = {"high": 1.0, "medium": 0.7, "low": 0.4}

BENEFIT_TIERS = ("high", "medium", "low")
EFFORTS = ("S", "M", "L")
CONFIDENCES = ("high", "medium", "low")


def inbox_dir() -> Path:
    """Computed at call time: tests patch PROPOSALS_DIR, and a constant
    would keep pointing at the real repo's inbox."""
    return PROPOSALS_DIR / "inbox"


@dataclass(frozen=True)
class Ref:
    run_id: str
    shot: str


@dataclass(frozen=True)
class Proposal:
    id: str
    repo: str
    title: str
    argument: str
    refs: tuple[Ref, ...]
    source: str
    priority: str
    status: str = "open"
    deny_reason: str = ""
    task_id: str = ""
    created: str = ""
    updated: str = ""
    benefit: str = ""
    benefit_tier: str = "medium"
    effort: str = "M"
    confidence: str = "medium"
    promote_reason: str = ""
    approved_by: str = ""


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def make_id(repo: str, title: str) -> str:
    digest = hashlib.sha1(_norm(title).encode("utf-8")).hexdigest()[:10]
    return f"{repo}:proposal:{digest}"


def value_score(p) -> float:
    """Derived benefit-per-effort, scaled by confidence."""
    tier = getattr(p, "benefit_tier", None)
    if tier is None and isinstance(p, dict):
        tier = p.get("benefit_tier", "medium")
    effort = getattr(p, "effort", None)
    if effort is None and isinstance(p, dict):
        effort = p.get("effort", "M")
    conf = getattr(p, "confidence", None)
    if conf is None and isinstance(p, dict):
        conf = p.get("confidence", "medium")
    bw = BENEFIT_WEIGHTS.get(tier, 2)
    ew = EFFORT_WEIGHTS.get(effort, 2)
    cw = CONFIDENCE_WEIGHTS.get(conf, 0.7)
    if ew == 0:
        ew = 1
    return (bw / ew) * cw


def maybe_park(p: Proposal) -> Proposal:
    """Auto-park low-value proposals. Only acts on open proposals.

    Value, not vagueness, is what parks: a low-confidence suggestion stays
    open and wears the UI's vague flag, while low benefit -- or a large
    effort without high benefit -- parks as before.
    """
    if p.status != "open":
        return p
    if (p.benefit_tier == "low"
            or (p.effort == "L" and p.benefit_tier != "high")):
        return replace(p, status="parked-low-value", updated=_stamp())
    return p


def _path(repo: str) -> Path:
    return PROPOSALS_DIR / f"{repo}.json"


def _proposal(raw: dict, path: Path) -> Proposal:
    try:
        refs = tuple(Ref(r["run_id"], r["shot"]) for r in raw["refs"])
        benefit_tier = raw.get("benefit_tier", "medium")
        if benefit_tier not in BENEFIT_TIERS:
            benefit_tier = "medium"
        effort = raw.get("effort", "M")
        if effort not in EFFORTS:
            effort = "M"
        confidence = raw.get("confidence", "medium")
        if confidence not in CONFIDENCES:
            confidence = "medium"
        return Proposal(
            id=raw["id"], repo=raw["repo"], title=raw["title"],
            argument=raw["argument"], refs=refs, source=raw["source"],
            priority=raw["priority"], status=raw.get("status", "open"),
            deny_reason=raw.get("deny_reason", ""), task_id=raw.get("task_id", ""),
            created=raw.get("created", ""), updated=raw.get("updated", ""),
            benefit=raw.get("benefit", "") or "",
            benefit_tier=benefit_tier, effort=effort, confidence=confidence,
            promote_reason=raw.get("promote_reason", "") or "",
            approved_by=raw.get("approved_by", "") or "")
    except (KeyError, TypeError) as exc:
        raise ValueError(f"proposals: {path}: malformed proposal ({exc})") from exc


def load(repo: str) -> list[Proposal]:
    path = _path(repo)
    raw = appstate.read_json(path, [], want=list)
    return [_proposal(r, path) for r in raw]


def save(repo: str, proposals: list[Proposal]) -> None:
    appstate.write_json(_path(repo), [dataclasses.asdict(p) for p in proposals])


def mark(repo: str, proposal_id: str, **fields) -> Proposal:
    """Update one proposal in place and persist. Raises if it is unknown.

    Approving is a human gate; it must name the task the proposal became, so
    an approval with no task_id in the same call is refused.
    """
    if fields.get("status") == "approved":
        task_id = fields.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError(
                "proposals: approving requires a non-empty task_id in the same call"
            )
    items = load(repo)
    for i, p in enumerate(items):
        if p.id == proposal_id:
            out = replace(p, **fields)
            items[i] = out
            save(repo, items)
            return out
    raise ValueError(f"proposals: no proposal {proposal_id!r} in {repo}")


def _text(raw: dict, key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"proposals: {key} must be a non-empty string")
    return value.strip()


def _component(value: str) -> str:
    """A single, safe path component: no traversal and no separators.

    `run_id` and `shot` are joined onto the runs directory, so anything that
    could escape that directory -- `..`, an absolute path, or a separator of
    either flavour -- is refused before it reaches the filesystem.
    """
    if value in ("", ".", "..") or "/" in value or "\\" in value:
        raise ValueError(f"proposals: {value!r} is not a single path component")
    return value


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate(raw: dict, repo: str, runs_dir: Path) -> Proposal:
    """Validate one critique proposal. Raises ValueError naming the field.

    Two independent gates guard the anti-hallucination rule for every ref: the
    run_id and shot must each be a single path component (no traversal out of
    the runs directory), and the shot must be one the run bundle really
    contains -- bundle.read_bundle is the authority on that. A bundle whose
    meta names another app is refused too: a critique of Clock must not cite
    a podcasts screen.
    """
    if not isinstance(raw, dict):
        raise ValueError("proposals: each proposal must be an object")
    title = _text(raw, "title")
    argument = _text(raw, "argument")
    priority = _text(raw, "priority")
    if priority not in SEVERITIES:
        raise ValueError(f"proposals: priority {priority!r} is not one of {SEVERITIES}")
    # Value fields are optional at ingestion; missing ones get safe defaults.
    benefit = raw.get("benefit", "")
    if not isinstance(benefit, str):
        benefit = ""
    benefit_tier = raw.get("benefit_tier", "medium")
    if benefit_tier not in BENEFIT_TIERS:
        benefit_tier = "medium"
    effort = raw.get("effort", "M")
    if effort not in EFFORTS:
        effort = "M"
    confidence = raw.get("confidence", "medium")
    if confidence not in CONFIDENCES:
        confidence = "medium"
    refs_raw = raw.get("refs")
    if not isinstance(refs_raw, list) or not refs_raw:
        raise ValueError("proposals: refs must be a non-empty list")
    refs = []
    for r in refs_raw:
        if not isinstance(r, dict):
            raise ValueError(f"proposals: each ref must be an object, found {r!r}")
        run_id = _component(_text(r, "run_id"))
        shot = _component(_text(r, "shot"))
        try:
            found = bundle.read_bundle(runs_dir / run_id)
        except (ValueError, OSError) as exc:
            raise ValueError(f"proposals: unknown bundle {run_id!r}: {exc}") from exc
        if found.meta.app and found.meta.app != repo:
            raise ValueError(
                f"proposals: bundle {run_id!r} belongs to app "
                f"{found.meta.app!r}, not {repo!r}")
        if shot not in {s.name for s in found.shots}:
            raise ValueError(f"proposals: no such shot {run_id}:{shot}")
        refs.append(Ref(run_id, shot))
    now = _stamp()
    prop = Proposal(id=make_id(repo, title), repo=repo, title=title,
                    argument=argument, refs=tuple(refs), source="critique",
                    priority=priority, created=now, updated=now,
                    benefit=benefit, benefit_tier=benefit_tier, effort=effort,
                    confidence=confidence)
    return maybe_park(prop)


def merge(existing: list[Proposal], incoming: list[Proposal]) -> list[Proposal]:
    """New proposals append; known ids keep their status and union refs."""
    out = list(existing)
    index = {p.id: i for i, p in enumerate(out)}
    for new in incoming:
        if new.id not in index:
            index[new.id] = len(out)
            out.append(new)
            continue
        old = out[index[new.id]]
        seen = {(r.run_id, r.shot) for r in old.refs}
        refs = list(old.refs)
        for r in new.refs:
            key = (r.run_id, r.shot)
            if key not in seen:
                seen.add(key)
                refs.append(r)
        out[index[new.id]] = replace(old, refs=tuple(refs),
                                     updated=max(old.updated, new.updated))
    return out


_PRIORITY = re.compile(r"^([sS][123])[\s:.\-]+(.*)$", re.S)


def _shot_name(runs_dir: Path, run_id: str, shot_id: str) -> str | None:
    """A decision's shot_id is `run:index`; the proposal needs the filename."""
    try:
        index = int(shot_id.split(":", 1)[1])
        bundle = read_bundle(runs_dir / run_id)
    except (IndexError, ValueError, OSError):
        return None
    for shot in bundle.shots:
        if shot.index == index:
            return shot.name
    return None


def decisions_to_proposals(repo: str, decisions, runs_dir: Path) -> list[Proposal]:
    out: list[Proposal] = []
    for d in decisions:
        if getattr(d, "kind", "") != "feature":
            continue
        note = (getattr(d, "note", "") or "").strip()
        if not note:
            continue
        m = _PRIORITY.match(note)
        priority, text = (m.group(1).upper(), m.group(2)) if m else ("S3", note)
        shot = _shot_name(runs_dir, d.run_id, d.shot_id)
        if shot is None:
            continue
        title = text.strip().splitlines()[0][:120]
        p = "S3" if priority not in SEVERITIES else priority
        tier = {"S1": "high", "S2": "medium", "S3": "low"}.get(p, "medium")
        prop = Proposal(
            id=make_id(repo, title), repo=repo, title=title,
            argument=text.strip(),
            refs=(Ref(d.run_id, shot),), source="review",
            priority=p, created=getattr(d, "at", ""), updated=getattr(d, "at", ""),
            benefit=text.strip().splitlines()[0][:120], benefit_tier=tier,
            effort="M", confidence="high")
        out.append(maybe_park(prop))
    return out


def sync_from_decisions(repo: str, decisions, runs_dir: Path) -> int:
    """Merge review flags into the store; returns how many are new."""
    fresh = decisions_to_proposals(repo, decisions, runs_dir)
    existing = load(repo)
    known = {p.id for p in existing}
    save(repo, merge(existing, fresh))
    return len({p.id for p in fresh} - known)


def _propagation_title(pattern) -> str:
    """Return a concise cross-app title instead of mid-sentence slices of app-specific paragraphs."""
    raw = " ".join((getattr(pattern, "title", "") or "").split())
    clause = (getattr(pattern, "contract_clause", "") or "").strip()
    src = (getattr(pattern, "source_app", "") or "").strip()
    if raw and len(raw) <= 100:
        return raw
    if clause:
        suffix = f" (propagated from {src})" if src else ""
        return f"Check {clause}{suffix}"[:120]
    if len(raw) <= 120:
        return raw or "Propagated pattern"
    trimmed = raw[:117].rsplit(" ", 1)[0].rstrip(".,;:-")
    return (trimmed or raw[:117]) + "..."


def create_propagation(pattern, target_app: str, *, reopen: bool = False) -> bool:
    """Create one deduped `source="propagation"` proposal for `target_app`.

    Returns True if a new proposal was added (or a matching `denied` proposal
    was reopened when `reopen=True`), False if a proposal with the same
    normalized title/id already exists in `target_app`.
    """
    existing = load(target_app)
    title = _propagation_title(pattern)
    pid = make_id(target_app, title)
    norm_title = _norm(title)
    now = _stamp()
    for idx, p in enumerate(existing):
        if p.id == pid or _norm(p.title) == norm_title:
            if reopen and p.status == "denied":
                existing[idx] = dataclasses.replace(
                    p, status="open", deny_reason="", updated=now
                )
                save(target_app, existing)
                return True
            return False
    arg = (
        f"Propagated from {pattern.source_app} ({pattern.source_commit or 'landed'})"
        + (f" [{pattern.contract_clause}]" if pattern.contract_clause else "")
        + f".\n\nWhy: {pattern.why}\n\nSuggested change: {pattern.suggested_change}"
    ).strip()
    prop = Proposal(
        id=pid,
        repo=target_app,
        title=title,
        argument=arg,
        refs=(),
        source="propagation",
        priority="S2",
        status="open",
        created=now,
        updated=now,
        benefit=title,
        benefit_tier="medium",
        effort="M",
        confidence="low",
        promote_reason=f"pattern:{pattern.key}",
    )
    existing.append(prop)
    save(target_app, existing)
    return True
