"""Tier 4 independent adversarial spec & contract reviewer for auto-landing.

Runs in a fresh read-only OpenCode session after Tier 2 (`gate.py`) and Tier 3
(`emu_gate.py` + `checker.py`) pass. Audits the branch diff, task/plan/proposal
intent, and Tier 3 screenshots against `family/guidelines.md`, returning a
strict machine-validated verdict plus the human-facing Field Note.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import appstate
from opencode_client import ServiceError, ServiceUnavailable, idle_state
import usage

REVIEWS_DIR: Path = appstate.data_path("reviews")
GUIDELINES_PATH: Path = appstate.guidelines_path()
_INITIAL_GUIDELINES_PATH = GUIDELINES_PATH
MAX_INLINE_DIFF_CHARS = 24_000
REVIEW_TIMEOUT_S = 600.0
UNAVAILABLE_GRACE_S = 60.0


def _guidelines_path() -> Path:
    if GUIDELINES_PATH != _INITIAL_GUIDELINES_PATH:
        return GUIDELINES_PATH
    return appstate.guidelines_path()


@dataclass(frozen=True)
class ReviewOutcome:
    status: str                           # "pass" | "fail" | "significant" | "infra_failed"
    issues: tuple[dict, ...]
    significance_reason: str
    headline: str
    what_changed: str
    look_for_on_device: tuple[str, ...]
    note: str
    review_id: str


def _truncate_diff(diff_text: str) -> str:
    if len(diff_text) <= MAX_INLINE_DIFF_CHARS:
        return diff_text
    files: list[str] = []
    counts: dict[str, list[int]] = {}
    cur_file = ""
    for ln in diff_text.splitlines():
        if ln.startswith("diff --git "):
            parts = ln.split(" b/", 1)
            path = parts[1].strip() if len(parts) == 2 else ln[len("diff --git "):].strip()
            cur_file = path
            if path and path not in counts:
                files.append(path)
                counts[path] = [0, 0]
        elif cur_file and ln.startswith("+") and not ln.startswith("+++"):
            counts[cur_file][0] += 1
        elif cur_file and ln.startswith("-") and not ln.startswith("---"):
            counts[cur_file][1] += 1
    header = (
        f"All changed files in branch ({len(files)}):\n"
        + "\n".join(
            f"  - {f} (+{counts[f][0]}/-{counts[f][1]})"
            for f in files
        )
        + "\n\n"
    ) if files else ""
    return (
        header
        + diff_text[:MAX_INLINE_DIFF_CHARS]
        + f"\n\n... [diff truncated after {MAX_INLINE_DIFF_CHARS} chars; inspect only high-risk files if needed]"
    )


def review_brief(
    repo: str,
    repo_path: Path,
    out_path: Path,
    *,
    diff_text: str,
    commits: Sequence[dict],
    task_specs: Sequence[str],
    bundle_root: Path,
    check_summary: str,
) -> str:
    shots_dir = Path(bundle_root) / "shots"
    shots = sorted(p.name for p in shots_dir.glob("*.png")) if shots_dir.is_dir() else []
    shot_lines = "\n".join(f"  - {shots_dir / s}" for s in shots) or "  - (none)"
    commit_lines = "\n".join(f"  - {c.get('sha', '')}: {c.get('subject', '')}" for c in commits) or "  - (none)"
    spec_lines = "\n\n".join(task_specs) if task_specs else "(see commit subjects)"

    return f"""You are the independent Tier 4 adversarial reviewer gating an automatic merge
into `{repo}`'s trunk branch. You did NOT write this code.

Repository root (read-only): {repo_path}
Family contract (read-only): {_guidelines_path()}
Tier 3 bundle notes: {Path(bundle_root) / "notes.json"}
Tier 3 deterministic checker result: {check_summary}
Captured emulator screenshots:
{shot_lines}

Output file: {out_path}

Commits on branch:
{commit_lines}

Originating task / proposal / plan specification:
{spec_lines}

Branch diff:
```diff
{_truncate_diff(diff_text)}
```

Audit the diff and screenshots against the task specification and `family/guidelines.md`:
1. Flag `"severity": "blocker"` ONLY for genuine bugs, regressions, missing spec
   requirements, broken keypad/IME/focus contracts, weakened/vacuous tests,
   hardcoded user-facing strings, or severe structural slop (swallowed
   exceptions, copy-pasted duplicate abstractions, shotgun-surgery hacks across
   unrelated files, unsafe casts, or dead code added only to appease tests).
   Also check any static maintainability warnings reported in the Tier 3
   checker summary above, plus CI flake hazards: non-atomic `MutableStateFlow`
   updates (`_state.value = _state.value.copy(...)` instead of `_state.update`),
   `runTest` awaiting real `Dispatchers.IO`/DataStore/`ContentObserver` work
   instead of `runBlocking` + `withTimeout`, unshared
   `FamilyPreferencesClient.observe()` in multi-collector Robolectric tests, and
   Compose flow tests that only await a screen title instead of the first loaded
   Room/Flow row before sending list keys or clicks.
   Do NOT flag supposed compile errors, unresolved references, or missing
   imports (e.g., `ComposeTestRule.onNode` / `onAllNodes` are member methods,
   not extension imports): Tier 2 (`testDebugUnitTest` and `lintDebug`) has
   already compiled and passed all unit tests on this exact branch.
2. Set `"verdict": "significant"` ONLY if the branch cuts or contradicts explicit
   user-visible scope from the specification, changes global hardware key roles
   (`Call`, `*`, `#`), or introduces unexpected external network/privacy behaviour.
   (Room/DataStore schema migrations with proper tests are normal, NOT significant.)
3. Keep your audit bounded and fast: on large branches, do NOT exhaustively read
   every file. Focus on high-risk production files (UI screens, keypad/focus
   handlers, ViewModels, manifest/intents) and the Tier 3 screenshots, cap extra
   tool reads to roughly 10-15 targeted inspections, and write `{out_path}` well
   before the review timeout.
4. Do NOT edit any source files in `{repo_path}`. Write ONLY the JSON output file
   at `{out_path}` in this exact schema, then stop:

```json
{{
  "verdict": "pass",
  "issues": [
    {{"severity": "blocker", "file": "path/to/File.kt", "summary": "What is wrong and why"}}
  ],
  "significance_reason": "",
  "field_note": {{
    "headline": "Short plain-English 1-line headline of what shipped",
    "what_changed": "2-3 clear sentences explaining what changed for the user.",
    "look_for_on_device": [
      "Concrete thing 1 to check on the physical handset",
      "Concrete thing 2 to check on the physical handset"
    ]
  }}
}}
```
(`"verdict"` must be `"pass"`, `"fail"`, or `"significant"`; `"severity"` in `issues`
must be `"blocker"` or `"minor"`.)
"""


def _parse_review_file(
    out_path: Path,
    repo: str,
    commits: Sequence[dict],
    *,
    approve_significant: bool,
    review_id: str,
) -> ReviewOutcome | None:
    try:
        raw = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    verdict = str(raw.get("verdict", "")).strip()
    if verdict not in ("pass", "fail", "significant"):
        return None
    raw_issues = raw.get("issues")
    if not isinstance(raw_issues, list):
        return None

    issues: list[dict] = []
    blockers: list[str] = []
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity", "minor")).strip()
        f = str(item.get("file", "")).strip()
        s = str(item.get("summary", "")).strip()
        issues.append({"severity": sev, "file": f, "summary": s})
        if sev == "blocker":
            blockers.append(f"{f}: {s}" if f else s)

    if blockers:
        verdict = "fail"
    elif verdict == "significant" and approve_significant:
        verdict = "pass"

    sig_reason = str(raw.get("significance_reason", "") or "").strip()
    fn = raw.get("field_note") if isinstance(raw.get("field_note"), dict) else {}
    subjects = [str(c.get("subject", "")).strip() for c in commits if str(c.get("subject", "")).strip()]
    headline = str(fn.get("headline", "") or "").strip() or (subjects[0] if subjects else f"{repo} update")
    what_changed = str(fn.get("what_changed", "") or "").strip() or (
        "; ".join(subjects[:3]) if subjects else f"Shipped {repo} changes."
    )
    raw_checks = fn.get("look_for_on_device")
    checks: tuple[str, ...] = ()
    if isinstance(raw_checks, list):
        checks = tuple(str(x).strip() for x in raw_checks if str(x).strip())
    if not checks:
        checks = tuple(subjects[:3]) if subjects else (f"Launch {repo} on handset and verify changed flow",)

    if verdict == "fail":
        note = "; ".join(blockers[:3]) or "reviewer rejected branch"
    elif verdict == "significant":
        note = sig_reason or "reviewer flagged significant product change"
    else:
        note = headline

    return ReviewOutcome(
        status=verdict,
        issues=tuple(issues),
        significance_reason=sig_reason,
        headline=headline,
        what_changed=what_changed,
        look_for_on_device=checks,
        note=note[:300],
        review_id=review_id,
    )


def run_review(
    landing_id: str,
    repo: str,
    repo_path: Path,
    client,
    model: dict | None,
    *,
    diff_text: str,
    commits: Sequence[dict],
    task_specs: Sequence[str],
    bundle_root: Path,
    check_summary: str,
    approve_significant: bool = False,
    poll_interval_s: float = 2.0,
    timeout_s: float = REVIEW_TIMEOUT_S,
) -> ReviewOutcome:
    """Run Tier 4 adversarial review, retrying once if output JSON is missing/corrupt."""
    if client is None:
        return ReviewOutcome("infra_failed", (), "", "", "", (), "OpenCode service unavailable", f"{landing_id}-r0")

    import session_runner

    REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    last_review_id = f"{landing_id}-r1"

    def _make_brief(attempt: int) -> tuple[str, Path]:
        nonlocal last_review_id
        rid = f"{landing_id}-r{attempt}"
        last_review_id = rid
        out_path = REVIEWS_DIR / f"{rid}.json"
        text = review_brief(
            repo,
            Path(repo_path),
            out_path,
            diff_text=diff_text,
            commits=commits,
            task_specs=task_specs,
            bundle_root=Path(bundle_root),
            check_summary=check_summary,
        )
        return text, out_path

    def _parse(p: Path) -> ReviewOutcome | None:
        return _parse_review_file(
            p, repo, commits,
            approve_significant=approve_significant, review_id=last_review_id,
        )

    extra_dirs = (
        (REVIEWS_DIR, Path(bundle_root))
        if bundle_root is not None and str(bundle_root)
        else (REVIEWS_DIR,)
    )
    res = session_runner.run_blocking_session(
        client,
        directory=appstate.FOREMAN_ROOT,
        title=f"foreman: autoland-review {repo}",
        brief=_make_brief,
        permissions=appstate.read_only_permissions(Path(repo_path), extra_dirs=extra_dirs),
        model=model,
        parse_fn=_parse,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        max_attempts=2,
        wrapup_ratio=0.75,
        wrapup_prompt=lambda p: (
            f"Time budget nearly reached. Stop reading files and write your "
            f"final JSON verdict to {p} immediately, then stop."
        ),
        on_session_finished=lambda sid, _out: usage.record_from_client(
            client, sid, role="autoland_review", repo=repo,
        ),
        state_path=REVIEWS_DIR / f"{landing_id}-session.json",
        unavailable_grace_s=min(UNAVAILABLE_GRACE_S, timeout_s * 0.25),
    )
    if res.ok and isinstance(res.value, ReviewOutcome):
        return res.value
    return ReviewOutcome(
        "infra_failed", (), "", "", "", (),
        (res.error_note or "review output missing or malformed")[:300],
        last_review_id,
    )
