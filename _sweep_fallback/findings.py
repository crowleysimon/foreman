"""Standalone findings model used when sibling `../sweep` is not present."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import state

SEVERITIES = ("S1", "S2", "S3")
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class Evidence:
    kind: str
    ref: str
    excerpt: str


@dataclass(frozen=True)
class Finding:
    id: str
    repo: str
    rule_id: str
    section: str
    severity: str
    summary: str
    evidence: tuple[Evidence, ...]
    detail: str


def _normalise(summary: str) -> str:
    return _WS_RE.sub(" ", summary).strip().lower()


def dedupe(findings) -> list[Finding]:
    seen: set[tuple[str, str, str]] = set()
    out: list[Finding] = []
    for f in findings:
        key = (f.repo, f.rule_id, _normalise(f.summary))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def sort_by_severity(findings) -> list[Finding]:
    order = {s: i for i, s in enumerate(SEVERITIES)}
    return sorted(findings, key=lambda f: (order[f.severity], f.repo, f.rule_id))


def finding_to_dict(f: Finding) -> dict:
    return {
        "id": f.id,
        "repo": f.repo,
        "rule_id": f.rule_id,
        "section": f.section,
        "severity": f.severity,
        "summary": f.summary,
        "evidence": [
            {"kind": e.kind, "ref": e.ref, "excerpt": e.excerpt} for e in f.evidence
        ],
        "detail": f.detail,
    }


def finding_from_dict(d: dict) -> Finding:
    severity = d["severity"]
    if severity not in SEVERITIES:
        raise ValueError(f"severity {severity!r} is not one of {SEVERITIES}")
    return Finding(
        id=d["id"],
        repo=d["repo"],
        rule_id=d["rule_id"],
        section=d["section"],
        severity=severity,
        summary=d["summary"],
        evidence=tuple(
            Evidence(e["kind"], e["ref"], e["excerpt"]) for e in d.get("evidence", [])
        ),
        detail=d.get("detail", ""),
    )


def save_findings(findings, path: Path | None = None) -> None:
    target = Path(path) if path is not None else state.FINDINGS_PATH
    payload = [finding_to_dict(f) for f in sort_by_severity(dedupe(findings))]
    state.write_json(target, payload)


def load_findings(path: Path | None = None) -> list[Finding]:
    target = Path(path) if path is not None else state.FINDINGS_PATH
    return state.read_json_records(target, "findings", finding_from_dict)
