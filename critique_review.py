"""Skeptical peer-reviewer pass for critique proposals.

Before raw critique inbox proposals are merged into `proposals/{repo}.json`,
a fresh, read-only OpenCode session (using `registry.effective_reviewer_model()`)
verifies each proposal against the actual app codebase, `family/guidelines.md`,
and recent human denials, dropping false positives, duplicates, already-implemented
items, and low-value nitpicks.
"""
from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import appstate
import critique
import proposals
from opencode_client import ServiceError, ServiceUnavailable, idle_state, session_alive
import usage

CRITIQUE_REVIEWS_DIR: Path = appstate.data_path("critique_reviews")
REVIEW_TIMEOUT_S = 480.0
UNAVAILABLE_GRACE_S = 60.0
MAX_REVIEW_ATTEMPTS = 2
RETRY_BACKOFF_S = 60.0

_RETRYABLE_REVIEW_ERRORS = frozenset({
    "interrupted",
    "service_unavailable",
    "timeout",
    "rate_limit",
    "transient",
    "provider_unavailable",
    "model_unavailable",
    "parked_unexpected",
    "unknown",
})


def _now_utc(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _stamp() -> str:
    return _now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _guidelines_path() -> Path:
    return appstate.guidelines_path()


@dataclass(frozen=True)
class CritiqueReview:
    critique_id: str
    repo: str
    status: str                           # "running" | "done" | "failed"
    kept_count: int = 0
    dropped_count: int = 0
    auto_approved_titles: tuple[str, ...] = ()
    dropped: tuple[dict, ...] = ()
    note: str = ""
    started: str = ""
    finished: str = ""
    attempt: int = 1
    error_kind: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "dropped", tuple(self.dropped or ()))
        object.__setattr__(self, "auto_approved_titles", tuple(self.auto_approved_titles or ()))


def _path(cid: str) -> Path:
    return CRITIQUE_REVIEWS_DIR / f"{cid}.json"


def save(rec: CritiqueReview) -> None:
    appstate.write_json(_path(rec.critique_id), dataclasses.asdict(rec))


def load(cid: str) -> CritiqueReview | None:
    raw = appstate.read_json(_path(cid), None, want=dict)
    if raw is None:
        return None
    allowed = {f.name for f in dataclasses.fields(CritiqueReview)}
    clean = {k: v for k, v in raw.items() if k in allowed}
    try:
        return CritiqueReview(**clean)
    except TypeError:
        return None


def is_retryable_review_error(error_kind: str) -> bool:
    """True when a failed review should be retried before failing open."""
    return str(error_kind or "").strip().lower() in _RETRYABLE_REVIEW_ERRORS


def reconcile_interrupted() -> int:
    """Mark any stale `running` review records as interrupted on server startup."""
    if not CRITIQUE_REVIEWS_DIR.is_dir():
        return 0
    repaired = 0
    for p in sorted(CRITIQUE_REVIEWS_DIR.glob("[!.]*.json")):
        if p.name.endswith("-verdicts.json"):
            continue
        rec = load(p.stem)
        if rec is None or rec.status != "running":
            continue
        save(replace(
            rec,
            status="failed",
            error_kind="interrupted",
            note="interrupted: server restarted mid-review",
            finished=_stamp(),
        ))
        repaired += 1
    return repaired


def review_gate(
    cid: str,
    *,
    active_ids: set[str] | frozenset[str] = frozenset(),
    now: datetime | None = None,
) -> str:
    """Return `'spawn'`, `'wait'`, or `'ingest'` for critique `cid`."""
    if cid in active_ids:
        return "wait"
    rec = load(cid)
    if rec is None:
        return "spawn"
    if rec.status == "done":
        return "ingest"
    if rec.status == "running":
        # Running on disk but absent from active_ids: orphaned thread.
        return "spawn"
    if rec.status == "failed":
        if rec.attempt < MAX_REVIEW_ATTEMPTS and is_retryable_review_error(rec.error_kind):
            if rec.error_kind == "interrupted":
                return "spawn"
            last_dt = _parse_iso(rec.finished or rec.started)
            if last_dt is None:
                return "spawn"
            elapsed = (_now_utc(now) - last_dt).total_seconds()
            return "spawn" if elapsed >= RETRY_BACKOFF_S else "wait"
        return "ingest"
    return "ingest"


def needs_review(cid: str) -> bool:
    """True when `cid` should be spawned for peer-review now."""
    return review_gate(cid) == "spawn"


def reviewer_brief(
    repo: str,
    app_path: Path,
    raw_proposals: list[dict],
    out_path: Path,
    denials=(),
) -> str:
    numbered = []
    for idx, p in enumerate(raw_proposals):
        numbered.append({
            "index": idx,
            "title": p.get("title", ""),
            "priority": p.get("priority", ""),
            "benefit_tier": p.get("benefit_tier", ""),
            "effort": p.get("effort", ""),
            "confidence": p.get("confidence", ""),
            "benefit": p.get("benefit", ""),
            "argument": p.get("argument", ""),
        })
    proposals_json = json.dumps(numbered, indent=2)
    denial_block = ""
    if denials:
        lines = "\n".join(f"  - {t}: {r}" for t, r in denials)
        denial_block = f"\nPreviously denied by the human for {repo}:\n{lines}\n"
    existing_open = [p.title for p in proposals.load(repo) if p.status == "open"]
    existing_block = ""
    if existing_open:
        lines = "\n".join(f"  - {t}" for t in existing_open[:30])
        existing_block = f"\nAlready open proposals for {repo} (drop duplicates/overlaps):\n{lines}\n"
    return f"""You are Foreman's skeptical peer reviewer for `{repo}` critique proposals.
Another agent generated the raw proposals below from screenshots. Your job is to
VERIFY each proposal against the actual source code and `family/guidelines.md`
and filter out noise so only real, high-value, grounded proposals reach the human.

Repository root (read-only): {app_path}
Family contract (read-only): {_guidelines_path()}
Output file: {out_path}
{denial_block}{existing_block}
Raw proposals to review:
```json
{proposals_json}
```

Strict verdict criteria (choose ONE of `"auto_approve"`, `"keep"`, or `"drop"`):
1. **`"drop"`** — Drop if ANY of these apply:
   - Factually wrong or already implemented in `{app_path}`.
   - Duplicate or overlapping with an already-open proposal or another stronger proposal in this batch.
   - Hardware-invalid (touch/swipe/long-press/pinch) or contradicts `family/guidelines.md`.
   - Trivial cosmetic nitpick, speculative micro-tweak, or vague polish.
   - Repeats or rewords a previously denied suggestion.
2. **`"auto_approve"`** — Use ONLY when ALL of these hold:
   - Verified real bug, crash, broken keypad flow, or clear `family/guidelines.md` contract violation confirmed in `{app_path}`.
   - Objective right answer (NOT a subjective UX preference or new feature).
   - Small or medium effort (`"S"` or `"M"`), `"high"` confidence, and `"high"` benefit_tier.
3. **`"keep"`** — Valid, verified UX improvement, `"L"`-effort feature, or product/design call that should stay open on Proposals for the human to decide.

Do NOT edit any files in `{app_path}`. Write ONLY strict JSON to `{out_path}` and stop:
```json
{{
  "verdicts": [
    {{"index": 0, "verdict": "auto_approve", "reason": "Verified in MainScreen.kt: missing D-pad handler."}},
    {{"index": 1, "verdict": "keep", "reason": "Valid UX feature idea; human should decide priority."}},
    {{"index": 2, "verdict": "drop", "reason": "Already implemented in SettingsRepository.kt."}}
  ]
}}
```
"""


def _run_reviewer_json(
    client,
    repo: str,
    app_path: Path,
    brief: str,
    out_path: Path,
    model: dict | None,
    *,
    poll_interval_s: float,
    timeout_s: float,
    state_path: Path | None = None,
) -> tuple[dict | None, str, str]:
    import session_runner

    def _parse(p: Path):
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) and isinstance(raw.get("verdicts"), list) else None

    res = session_runner.run_blocking_session(
        client,
        directory=appstate.FOREMAN_ROOT,
        title=f"foreman: critique-review {repo}",
        brief=brief,
        permissions=appstate.read_only_permissions(Path(app_path), extra_dirs=(out_path.parent,)),
        model=model,
        out_path=out_path,
        parse_fn=_parse,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        max_attempts=2,
        wrapup_ratio=0.8,
        wrapup_prompt=lambda p: (
            f"Time is nearly up. Stop exploring and immediately write the strict JSON verdicts to {p}, then stop."
        ),
        on_session_finished=lambda sid, _out: usage.record_from_client(
            client, sid, role="critique_review", repo=repo,
        ),
        state_path=state_path,
        unavailable_grace_s=min(UNAVAILABLE_GRACE_S, timeout_s * 0.25),
    )
    if res.ok and isinstance(res.value, dict):
        return res.value, "", ""
    return None, (res.error_note or "reviewer output missing or corrupt"), (res.error_kind or "unknown")


def review_inbox(
    c: critique.Critique,
    app_path: Path,
    client,
    model: dict | None,
    *,
    poll_interval_s: float = 1.0,
    timeout_s: float = REVIEW_TIMEOUT_S,
) -> CritiqueReview:
    """Skeptically peer-review `c`'s inbox JSON and rewrite it with kept items only."""
    CRITIQUE_REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    prev = load(c.id)
    attempt = (prev.attempt + 1) if (prev is not None and prev.status == "failed") else 1
    rec = CritiqueReview(
        critique_id=c.id, repo=c.repo, status="running", started=_stamp(),
        attempt=attempt,
    )
    save(rec)

    def _finish(status: str, **kw) -> CritiqueReview:
        out = replace(rec, status=status, finished=_stamp(), **kw)
        save(out)
        return out

    inbox = critique.inbox_path(c)
    if not inbox.is_file():
        return _finish("done", note="no inbox file")
    try:
        raw = json.loads(inbox.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _finish("failed", error_kind="invalid_output", note=f"unreadable inbox: {exc}"[:300])
    if not isinstance(raw, list) or not raw:
        return _finish("done", note="empty inbox")

    out_path = CRITIQUE_REVIEWS_DIR / f"{c.id}-verdicts.json"
    brief = reviewer_brief(
        c.repo, Path(app_path), raw, out_path,
        denials=critique._recent_denials(c.repo),
    )
    data, err, err_kind = _run_reviewer_json(
        client, c.repo, Path(app_path), brief, out_path, model,
        poll_interval_s=poll_interval_s, timeout_s=timeout_s,
        state_path=CRITIQUE_REVIEWS_DIR / f"{c.id}-session.json",
    )
    if data is None:
        return _finish("failed", error_kind=err_kind, note=err[:300])

    by_idx: dict[int, tuple[str, str]] = {}
    for v in data.get("verdicts") or []:
        if not isinstance(v, dict):
            continue
        idx = v.get("index")
        if isinstance(idx, int) and not isinstance(idx, bool):
            raw_v = str(v.get("verdict") or "").strip().lower()
            if raw_v in ("auto_approve", "keep", "drop"):
                verdict = raw_v
            else:
                verdict = "keep" if bool(v.get("keep", True)) else "drop"
            by_idx[idx] = (verdict, str(v.get("reason") or "").strip()[:300])

    kept: list[dict] = []
    dropped: list[dict] = []
    auto_titles: list[str] = []
    for idx, item in enumerate(raw):
        verdict, reason = by_idx.get(idx, ("keep", ""))
        if verdict == "drop":
            title = str(item.get("title") or "") if isinstance(item, dict) else ""
            dropped.append({"index": idx, "title": title, "reason": reason or "dropped by peer reviewer"})
            continue
        kept.append(item)
        if verdict == "auto_approve" and isinstance(item, dict):
            effort = str(item.get("effort") or "M").strip().upper()
            conf = str(item.get("confidence") or "high").strip().lower()
            tier = str(item.get("benefit_tier") or "medium").strip().lower()
            title = str(item.get("title") or "").strip()
            if title and effort in ("S", "M") and conf == "high" and tier == "high":
                auto_titles.append(title)

    appstate.write_json(inbox, kept)
    return _finish(
        "done",
        kept_count=len(kept),
        dropped_count=len(dropped),
        auto_approved_titles=tuple(auto_titles),
        dropped=tuple(dropped),
        note=f"kept {len(kept)} ({len(auto_titles)} auto-approve), dropped {len(dropped)}",
    )


def apply_auto_approvals(repo: str, titles: tuple[str, ...], *, limit: int) -> int:
    """Auto-approve matching open proposals in `repo` up to `limit`; returns count approved."""
    if not titles or limit <= 0:
        return 0
    import fixqueue
    wanted = {proposals._norm(t) for t in titles if t}
    approved = 0
    for p in proposals.load(repo):
        if approved >= limit:
            break
        if p.status != "open":
            continue
        if proposals._norm(p.title) not in wanted:
            continue
        task_id = fixqueue.approve_proposal(p)
        proposals.mark(
            repo, p.id, status="approved", task_id=task_id,
            promote_reason="reviewer:auto-approve", approved_by="autopilot",
            updated=_stamp(),
        )
        approved += 1
    return approved
