"""Factory trust & quality telemetry (velocity, auto-land rate, revert rate, slop catches).

Derived directly from Foreman's durable `landings/` and `reverts/` records so
you can measure whether autonomous auto-landing stays trustworthy over time
(e.g., tracking revert rate and which anti-slop rules catch the most defects).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import landing


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def compute(
    *,
    days: int = 30,
    now: datetime | None = None,
    landings_dir: Path | None = None,
    reverts_dir: Path | None = None,
) -> dict:
    """Aggregate fleet-wide and per-repo landing trust metrics over `days` (0 = all time)."""
    orig_l = landing.LANDINGS_DIR
    orig_r = landing.REVERTS_DIR
    if landings_dir is not None:
        landing.LANDINGS_DIR = Path(landings_dir)
    if reverts_dir is not None:
        landing.REVERTS_DIR = Path(reverts_dir)
    try:
        when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff = (when - timedelta(days=days)) if days > 0 else None

        records = []
        for lid in landing.list_landings():
            try:
                rec = landing.load(lid)
            except ValueError:
                continue
            dt = _parse_iso(rec.finished or rec.started)
            if cutoff is not None and dt is not None and dt < cutoff:
                continue
            records.append(rec)

        reverts = []
        rdir = landing.REVERTS_DIR
        if rdir.is_dir():
            for p in sorted(rdir.glob("[!.]*.json")):
                try:
                    rv = landing.load_revert(p.stem)
                except ValueError:
                    continue
                dt = _parse_iso(rv.at)
                if cutoff is not None and dt is not None and dt < cutoff:
                    continue
                if rv.status == "reverted":
                    reverts.append(rv)
    finally:
        landing.LANDINGS_DIR = orig_l
        landing.REVERTS_DIR = orig_r

    passed = 0
    auto_passed = 0
    manual_passed = 0
    failed = 0
    held = 0
    exhausted = 0
    infra_failed = 0
    undone_landings = 0
    slop_blocks = 0
    slop_by_rule: dict[str, int] = {}
    by_repo: dict[str, dict] = {}

    def _repo_bucket(name: str) -> dict:
        return by_repo.setdefault(name, {
            "passed": 0,
            "auto_passed": 0,
            "failed": 0,
            "held": 0,
            "reverts": 0,
            "slop_blocks": 0,
            "revert_rate_pct": 0.0,
        })

    for rec in records:
        rb = _repo_bucket(rec.repo)
        st = rec.status
        if st == "passed":
            passed += 1
            rb["passed"] += 1
            if rec.mode == "auto":
                auto_passed += 1
                rb["auto_passed"] += 1
            else:
                manual_passed += 1
            if rec.undone_sha:
                undone_landings += 1
                rb["reverts"] += 1
        elif st == "failed":
            failed += 1
            rb["failed"] += 1
        elif st == "held":
            held += 1
            rb["held"] += 1
        elif st == "exhausted":
            exhausted += 1
            rb["failed"] += 1
        elif st == "infra_failed":
            infra_failed += 1

        if rec.tier == "slop":
            slop_blocks += 1
            rb["slop_blocks"] += 1
            for f in (rec.findings or ()):
                if isinstance(f, dict):
                    rid = str(f.get("rule_id") or "slop")
                    slop_by_rule[rid] = slop_by_rule.get(rid, 0) + 1

    # Count standalone revert records not already counted via undone_sha
    extra_reverts = max(0, len(reverts) - undone_landings)
    total_reverts = undone_landings + extra_reverts
    for rv in reverts:
        rb = _repo_bucket(rv.repo)
        if rb["reverts"] < sum(1 for r in reverts if r.repo == rv.repo):
            rb["reverts"] += 1

    revert_rate_pct = round((total_reverts / passed) * 100.0, 2) if passed else 0.0
    auto_share_pct = round((auto_passed / passed) * 100.0, 1) if passed else 0.0

    for rb in by_repo.values():
        rb["revert_rate_pct"] = (
            round((rb["reverts"] / rb["passed"]) * 100.0, 2) if rb["passed"] else 0.0
        )

    return {
        "days": days,
        "total_landings": len(records),
        "passed": passed,
        "auto_passed": auto_passed,
        "manual_passed": manual_passed,
        "auto_share_pct": auto_share_pct,
        "failed": failed,
        "held": held,
        "exhausted": exhausted,
        "infra_failed": infra_failed,
        "reverts": total_reverts,
        "revert_rate_pct": revert_rate_pct,
        "slop_blocks": slop_blocks,
        "slop_by_rule": dict(sorted(slop_by_rule.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_repo": dict(sorted(by_repo.items())),
    }


def format_report(data: dict) -> str:
    """Human-readable CLI summary of trust & revert-rate metrics."""
    window = f"last {data['days']}d" if data.get("days") else "all time"
    lines = [
        f"Foreman Trust Metrics ({window})",
        f"  Landed:       {data['passed']} ({data['auto_passed']} auto / {data['manual_passed']} manual, {data['auto_share_pct']}% auto)",
        f"  Revert rate:  {data['revert_rate_pct']}% ({data['reverts']} revert(s))",
        f"  Blocked:      {data['failed']} failed, {data['exhausted']} exhausted, {data['held']} held, {data['infra_failed']} infra",
        f"  Slop caught:  {data['slop_blocks']} landing(s)",
    ]
    if data.get("slop_by_rule"):
        rules = ", ".join(f"{k}={v}" for k, v in data["slop_by_rule"].items())
        lines.append(f"  Top rules:    {rules}")
    return "\n".join(lines)
