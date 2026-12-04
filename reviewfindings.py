"""Confirmations become findings.

Decisions are per-shot; findings are per-bug. This module is the bridge: N
confirmations of the same defect become ONE finding carrying N citations.

Two properties carry the design:

* ids are deterministic, derived from the normalised summary. Confirming the
  same bug in a later run must MERGE, not fork -- otherwise merge_queue sees
  two tasks and the partner gets two fixes for one bug.
* `rule_id` is the sentinel "review", and the id is NOT sweep's
  finding_id(repo, rule_id). That scheme keys on the rule, and every review
  finding shares the sentinel, so it would give them all one id and collapse
  unrelated bugs together.

The module is named reviewfindings, not findings: sweep has a module called
`findings`, and sweepbridge does `from findings import ...`. A foreman module
with that name would be picked up by that import and go circular. See
test_no_module_name_collisions.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from sweepbridge import Evidence, Finding, load_findings, save_findings

REVIEW_RULE = "review"
REVIEW_SECTION = "review"
DEFAULT_SEVERITY = "S2"


def normalise(summary: str) -> str:
    return " ".join(summary.split()).strip().lower()


def review_finding_id(repo: str, summary: str) -> str:
    """`{repo}:review:{sha1 of the normalised summary}`.

    Not sweep's finding_id(repo, rule_id): that scheme would give every review
    finding -- all sharing rule_id "review" -- the same id, silently merging
    unrelated bugs. The digest is over the summary, so two wordings of one bug
    collide onto one id (a merge) while two different bugs cannot.
    """
    digest = hashlib.sha1(normalise(summary).encode("utf-8")).hexdigest()[:10]
    return f"{repo}:review:{digest}"


@dataclass(frozen=True)
class Citation:
    run_id: str
    shot_id: str
    route: str
    note: str


def findings_from_confirmations(
    repo: str, confirms: Sequence
) -> tuple[list[Finding], dict[str, str]]:
    """(findings, {shot_id: finding_id}). Only `confirm` decisions are used.

    Decisions become Citations first; Evidence is what leaves the module (see
    evidence_from_citation). `feature`, `dismiss` and `clean` are excluded --
    bugs and proposals never share a queue.
    """
    confirms = [d for d in confirms if d.kind == "confirm"]
    grouped: dict[str, list[Citation]] = {}
    for d in confirms:
        grouped.setdefault(review_finding_id(repo, d.note), []).append(
            Citation(run_id=d.run_id, shot_id=d.shot_id, route=d.route, note=d.note)
        )

    findings: list[Finding] = []
    links: dict[str, str] = {}
    for fid, group in grouped.items():
        first = group[0]
        findings.append(Finding(
            id=fid,
            repo=repo,
            rule_id=REVIEW_RULE,
            section=REVIEW_SECTION,
            severity=DEFAULT_SEVERITY,
            summary=normalise(first.note),
            evidence=tuple(evidence_from_citation(c) for c in group),
            detail=(
                f"Confirmed on {len(group)} screen(s) by review "
                f"({', '.join(sorted({c.run_id for c in group}))})."
            ),
        ))
        for c in group:
            links[c.shot_id] = fid
    findings.sort(key=lambda f: f.id)
    return findings, links


def evidence_from_citation(c: Citation) -> Evidence:
    """Citation is the internal representation; Evidence is what leaves.

    All four citation fields survive the conversion: shot_id becomes ref
    (which carries run_id as its prefix), and route and note are written into
    the excerpt the human reads on the contact sheet.
    """
    return Evidence(kind="shot", ref=c.shot_id, excerpt=f"[{c.route}] {c.note}")


def save_review_findings(
    repo: str, findings: Iterable[Finding], path: Path | None = None
) -> None:
    """Merge into findings.json via sweep's own save, which dedupes and sorts.

    sweep's save_findings overwrites the file; it merges nothing by itself.
    Findings already on disk are therefore loaded first -- sweep's
    load_findings: absent is silent, unparseable raises naming the file and
    the record -- and merged by id. Same id means same bug (the id is a
    digest of the normalised summary), so citations are unioned rather than
    one save's evidence overwriting the other's. The combined list then goes
    through save_findings, which applies dedupe and sort_by_severity; that
    policy is not reimplemented here.

    `repo` is a guard, not a passthrough: the id embeds the repo, so a
    finding whose own repo differs would be saved under the wrong key. It
    raises, naming both values, before anything is written. Findings loaded
    from disk keep their own repo -- findings.json is shared across repos --
    and pass through untouched.
    """
    findings = list(findings)
    for f in findings:
        if f.repo != repo:
            raise ValueError(
                f"finding {f.id!r} belongs to repo {f.repo!r}, not {repo!r}; "
                "refusing to save it under the wrong repo"
            )
    combined: dict[str, Finding] = {f.id: f for f in load_findings(path)}
    for f in findings:
        prior = combined.get(f.id)
        combined[f.id] = f if prior is None else _merge_same_bug(prior, f)
    save_findings(list(combined.values()), path)


def _merge_same_bug(prior: Finding, new: Finding) -> Finding:
    """One bug, saved twice: union the citations, recount the detail."""
    seen = {(e.kind, e.ref, e.excerpt) for e in prior.evidence}
    evidence = prior.evidence + tuple(
        e for e in new.evidence if (e.kind, e.ref, e.excerpt) not in seen
    )
    # Recompute rather than pick a side: the detail a human reads should
    # mention every run that confirmed the bug, not only the latest save.
    runs = sorted({e.ref.split(":", 1)[0] for e in evidence})
    return Finding(
        id=new.id, repo=new.repo, rule_id=new.rule_id, section=new.section,
        severity=new.severity, summary=new.summary, evidence=evidence,
        detail=(
            f"Confirmed on {len(evidence)} screen(s) by review "
            f"({', '.join(runs)})."
        ),
    )
