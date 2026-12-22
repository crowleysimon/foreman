"""Critique sessions: the suggestion generator.

One-shot OpenCode sessions that read a run bundle and the app source, then
write proposals to an inbox file foreman validates and merges. No proof, no
gate -- the output is suggestions, and a human approval is the gate. A
critique that asks a question parks like anything else and is never answered
automatically.
"""
from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import appstate
import feature_map
import proposals
from bundle import read_bundle
from opencode_client import ServiceError, ServiceUnavailable, idle_state
import usage

CRITIQUE_DIR: Path = appstate.data_path("critiques")
STATUSES = ("queued", "running", "parked", "done", "failed")


def CRITIQUE_PERMISSIONS(app_path: Path, extra_dirs: Sequence[Path] = ()) -> list[dict]:
    """Scoped read-only permissions for critique sessions."""
    return appstate.read_only_permissions(app_path, extra_dirs=extra_dirs)


def _effective_permissions(
    app_path: Path, bundle_id: str, target_inbox: Path, permissions
) -> list[dict]:
    base = CRITIQUE_PERMISSIONS(app_path)
    if permissions is None or permissions == base:
        return appstate.read_only_permissions(
            app_path,
            extra_dirs=(target_inbox.parent, appstate.RUNS_DIR / bundle_id),
        )
    return permissions


@dataclass(frozen=True)
class Critique:
    id: str
    repo: str
    session_id: str
    status: str
    note: str
    question: dict | None
    started: str
    bundle: str
    model: str = ""
    model_tier: str = ""
    origin: str = ""
    tried_free: tuple[str, ...] = ()
    failover_count: int = 0
    error_kind: str = ""


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(cid: str) -> Path:
    return CRITIQUE_DIR / f"{cid}.json"


def new_id(repo: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{repo}-{stamp}"


def save(c: Critique) -> None:
    appstate.write_json(_path(c.id), dataclasses.asdict(c))


def load(cid: str) -> Critique:
    raw = appstate.read_json(_path(cid), None, want=dict)
    if raw is None:
        raise ValueError(f"{_path(cid)}: no such critique")
    raw = dict(raw)
    if "tried_free" in raw:
        tf = raw["tried_free"]
        raw["tried_free"] = tuple(str(x) for x in tf if x) if isinstance(tf, (list, tuple)) else ()
    allowed = {f.name for f in dataclasses.fields(Critique)}
    raw = {k: v for k, v in raw.items() if k in allowed}
    try:
        return Critique(**raw)
    except TypeError as exc:
        raise ValueError(f"{_path(cid)}: malformed critique ({exc})") from exc


def list_critiques() -> list[str]:
    if not CRITIQUE_DIR.is_dir():
        return []
    return sorted(p.stem for p in CRITIQUE_DIR.glob("[!.]*.json"))


def load_all() -> tuple[list[Critique], list[str]]:
    """Every readable critique plus the ids of unreadable records.

    Periodic server loops use this so one corrupt file cannot stall polling,
    proofs and auto-dispatch; `load` keeps the strict-read contract for any
    caller that asked for a specific record.
    """
    good: list[Critique] = []
    bad: list[str] = []
    for cid in list_critiques():
        try:
            good.append(load(cid))
        except (ValueError, OSError):
            bad.append(cid)
    return good, bad


def active_for(repo: str) -> Critique | None:
    for c in load_all()[0]:
        if c.repo == repo and c.status in ("running", "parked"):
            return c
    return None


def _guidelines_path() -> Path:
    return appstate.guidelines_path()


def _recent_commits_since_bundle(app_path: Path, bundle_id: str) -> tuple[str, list[str]]:
    """Return `(build_sha, commits_since_bundle)` if determinable; best-effort."""
    try:
        meta = appstate.read_json(appstate.RUNS_DIR / bundle_id / "meta.json", None, want=dict)
    except (OSError, ValueError):
        meta = None
    build_sha = str((meta or {}).get("build_sha") or "").strip()
    if not build_sha or not (Path(app_path) / ".git").exists():
        return build_sha, []
    try:
        out = subprocess.run(
            ["git", "-C", str(app_path), "log", "--oneline", f"{build_sha}..HEAD", "-n", "20"],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return build_sha, [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    return build_sha, []


def _existing_titles(repo: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Currently open titles and recent approved titles so critiques don't duplicate or reverse them."""
    items = proposals.load(repo)
    opens = tuple(p.title for p in items if p.status == "open")[:30]
    approved = [p for p in items if p.status == "approved"]
    approved.sort(key=lambda p: p.updated, reverse=True)
    return opens, tuple(p.title for p in approved[:15])


def critique_brief(repo: str, app_path: Path, bundle_id: str, shots: list[str],
                   routes: dict, inbox_path: Path, denials=(),
                   *, open_titles=(), approved_titles=(),
                   build_sha: str = "", commits_since=()) -> str:
    shot_lines = "\n".join(f"  - {s}" for s in shots)
    route_lines = "\n".join(f"  - {r}: {n} screen(s)" for r, n in sorted(routes.items()))
    rejected = ""
    if denials:
        lines = "\n".join(f"  - {title}: {reason}" for title, reason in denials)
        rejected = (
            "\nAlready rejected by the human for this app -- do not re-propose\n"
            "these, and avoid the same kind of suggestion:\n"
            f"{lines}\n")
    already_open = ""
    if open_titles:
        lines = "\n".join(f"  - {t}" for t in open_titles)
        already_open = (
            "\nAlready open proposals for this app -- do not duplicate or reword these:\n"
            f"{lines}\n")
    already_approved = ""
    if approved_titles:
        lines = "\n".join(f"  - {t}" for t in approved_titles)
        already_approved = (
            "\nRecently approved by the human -- do not re-propose or reverse these:\n"
            f"{lines}\n")
    since_block = ""
    if commits_since:
        lines = "\n".join(f"  - {c}" for c in commits_since)
        since_block = (
            f"\nCommits landed since this bundle's build ({build_sha}) -- screenshots may be stale:\n"
            f"{lines}\n")
    fmap = feature_map.context_for(repo, Path(app_path))
    fmap_block = f"\nApp Feature Map (known screens & keys):\n{fmap}\n" if fmap else ""
    return f"""You are reviewing the {repo} Android app for high-signal improvements.

You may read:
* the run bundle `{appstate.RUNS_DIR / bundle_id}/` (the screenshots below);
* the app's current source at {app_path};
* the family contract at {_guidelines_path()} (read and obey it before proposing).

Screenshots in run {bundle_id}:
{shot_lines}

Routes seen:
{route_lines}
{fmap_block}{since_block}{rejected}{already_open}{already_approved}
The family's hardware constraints, binding: D-pad + T9 keypad only; no touch,
no swipe, no long-press, no pinch; the reference handset is the Qin F25 at
640x960 / 320dpi, and layouts must survive 200dp width. A suggestion that
needs a gesture this hardware cannot make or contradicts guidelines.md is invalid.

Write proposals as a JSON array to exactly {inbox_path}:
  [{{"title": "...", "argument": "...",
     "refs": [{{"run_id": "{bundle_id}", "shot": "<one of the filenames above>"}}],
     "priority": "S1"|"S2"|"S3",
     "benefit": "<one user-facing sentence>",
     "benefit_tier": "high"|"medium"|"low",
     "effort": "S"|"M"|"L",
     "confidence": "high"|"medium"|"low"}}]
Rules:
* 0 to 8 high-signal proposals, ordered most important first; an empty array []
  is a great result if the app is solid;
* VERIFY EVERY PROPOSAL against the current source code at {app_path} before
  writing it -- screenshots may predate recent commits on main; never propose
  anything already implemented or fixed;
* drop trivial cosmetic nitpicks, speculative micro-tweaks, and vague ideas --
  only propose real bugs, broken keypad flows, or verified guidelines.md violations;
* every proposal cites at least one of the real filenames above;
* title is a concrete change; argument says why, citing both the screenshot and
  the exact current source file/behaviour;
* prefer suggestions that can be proven by a test -- a value, string, size or
  behaviour -- over vague aesthetics;
* nobody can answer questions: do not ask, do not wait. Write the file and stop.
"""


def inbox_path(c: Critique) -> Path:
    return proposals.inbox_dir() / f"{c.id}.json"


def start(repo: str, app_path: Path, bundle_id: str, shots: list[str],
          routes: dict, client, model, permissions,
          *, model_tier: str = "", origin: str = "",
          tried_free: tuple[str, ...] = (), failover_count: int = 0) -> Critique:
    import model_pool
    import registry as registry_mod

    model_label = registry_mod.format_model(model) if isinstance(model, dict) else str(model or "")
    c = Critique(id=new_id(repo), repo=repo, session_id="", status="running",
                 note="", question=None, started=_stamp(), bundle=bundle_id,
                 model=model_label, model_tier=model_tier, origin=origin,
                 tried_free=tuple(tried_free or ()),
                 failover_count=int(failover_count or 0))
    effective_perms = _effective_permissions(app_path, bundle_id, inbox_path(c), permissions)
    try:
        sid = client.create_session(appstate.FOREMAN_ROOT,
                                    f"foreman: critique {repo}",
                                    model=model, permissions=effective_perms)
    except ServiceError as exc:
        kind = model_pool.classify_error(str(exc))
        if model_tier == "free" and model_pool.is_failover_error(kind):
            model_pool.record_failure(model, str(exc), kind=kind)
        raise
    c = replace(c, session_id=sid)
    save(c)
    open_titles, approved_titles = _existing_titles(repo)
    build_sha, commits_since = _recent_commits_since_bundle(app_path, bundle_id)
    try:
        client.prompt(sid, critique_brief(repo, app_path, bundle_id, shots,
                                          routes, inbox_path(c),
                                          denials=_recent_denials(repo),
                                          open_titles=open_titles,
                                          approved_titles=approved_titles,
                                          build_sha=build_sha,
                                          commits_since=commits_since))
    except (ServiceError, ServiceUnavailable) as exc:
        kind = model_pool.classify_error(str(exc))
        if model_tier == "free" and model_pool.is_failover_error(kind):
            model_pool.record_failure(model, str(exc), kind=kind)
            return replace_and_save(
                c, status="queued", session_id="", question=None,
                tried_free=tuple(dict.fromkeys((*c.tried_free, model_label))) if model_label else c.tried_free,
                failover_count=c.failover_count + 1,
                error_kind=kind,
                note=f"retrying after {kind} on {model_label}"[:300],
            )
        return replace_and_save(c, status="failed", error_kind=kind,
                                note=f"prompt failed: {exc}"[:300])
    return c


def restart_queued(c: Critique, app_path: Path, shots: list[str], routes: dict,
                   client, model, permissions, *, model_tier: str = "") -> Critique:
    """Restart a `queued` critique in place on a new OpenCode session/model."""
    import model_pool
    import registry as registry_mod

    model_label = registry_mod.format_model(model) if isinstance(model, dict) else str(model or "")
    effective_perms = _effective_permissions(app_path, c.bundle, inbox_path(c), permissions)
    try:
        sid = client.create_session(appstate.FOREMAN_ROOT,
                                    f"foreman: critique {c.repo}",
                                    model=model, permissions=effective_perms)
    except ServiceError as exc:
        kind = model_pool.classify_error(str(exc))
        if model_tier == "free" and model_pool.is_failover_error(kind):
            model_pool.record_failure(model, str(exc), kind=kind)
            return replace_and_save(
                c, status="queued", session_id="", question=None,
                tried_free=tuple(dict.fromkeys((*c.tried_free, model_label))) if model_label else c.tried_free,
                failover_count=c.failover_count + 1,
                error_kind=kind,
                note=f"retrying after {kind} on {model_label}"[:300],
            )
        raise
    updated = replace_and_save(
        c, session_id=sid, status="running", question=None,
        model=model_label, model_tier=model_tier, note="",
    )
    open_titles, approved_titles = _existing_titles(c.repo)
    build_sha, commits_since = _recent_commits_since_bundle(app_path, c.bundle)
    try:
        client.prompt(sid, critique_brief(c.repo, app_path, c.bundle, shots,
                                          routes, inbox_path(updated),
                                          denials=_recent_denials(c.repo),
                                          open_titles=open_titles,
                                          approved_titles=approved_titles,
                                          build_sha=build_sha,
                                          commits_since=commits_since))
    except (ServiceError, ServiceUnavailable) as exc:
        kind = model_pool.classify_error(str(exc))
        if model_tier == "free" and model_pool.is_failover_error(kind):
            model_pool.record_failure(model, str(exc), kind=kind)
            return replace_and_save(
                updated, status="queued", session_id="", question=None,
                tried_free=tuple(dict.fromkeys((*updated.tried_free, model_label))) if model_label else updated.tried_free,
                failover_count=updated.failover_count + 1,
                error_kind=kind,
                note=f"retrying after {kind} on {model_label}"[:300],
            )
        return replace_and_save(updated, status="failed", error_kind=kind,
                                note=f"prompt failed: {exc}"[:300])
    return updated


def _recent_denials(repo: str) -> tuple[tuple[str, str], ...]:
    """The last ten rejections, newest first. Constraint 8's loop: the
    critique is told what the human already turned down, so the same
    suggestions do not come back reworded."""
    denied = [p for p in proposals.load(repo) if p.status == "denied"]
    denied.sort(key=lambda p: p.updated, reverse=True)
    return tuple((p.title, p.deny_reason) for p in denied[:10])


def replace_and_save(c: Critique, **fields) -> Critique:
    out = replace(c, **fields)
    save(out)
    return out


def poll(c: Critique, client) -> Critique:
    import session_runner
    res = session_runner.poll_session(client, c.session_id)
    if res.state == "paused":
        return c                    # the service is down; the critique is paused
    if res.state == "parked":
        if c.status != "parked" or c.question != res.park_snapshot:
            return replace_and_save(c, status="parked", question=res.park_snapshot)
        return c
    if res.state == "running":
        if c.status != "running":
            return replace_and_save(c, status="running", question=None)
        return c
    if res.state == "failed" and not res.outcome:
        return replace_and_save(c, status="failed", error_kind=res.error_kind,
                                note=res.error_note)
    usage.record_from_client(client, c.session_id, role="critique", repo=c.repo,
                             model=c.model, model_tier=c.model_tier,
                             extra={"outcome": res.outcome})
    if res.state == "failed":
        import model_pool
        err_text = res.error_text
        kind = res.error_kind
        if c.model_tier == "free" and c.model and model_pool.is_failover_error(kind):
            model_pool.record_failure(c.model, err_text, kind=kind)
            next_tried = tuple(dict.fromkeys((*c.tried_free, c.model)))
            return replace_and_save(
                c, status="queued", session_id="", question=None,
                tried_free=next_tried,
                failover_count=c.failover_count + 1,
                error_kind=kind,
                note=f"retrying after {kind} on {c.model}"[:300],
            )
        return replace_and_save(c, status="failed", question=None,
                                error_kind=kind, note=res.error_note)
    if not inbox_path(c).is_file():
        return replace_and_save(
            c, status="failed", question=None,
            note=f"session finished without writing the inbox file "
                 f"{inbox_path(c).name}")
    return replace_and_save(c, status="done", question=None, note="inbox written")


def ingest_all(runs_dir: Path, *, skip_ids=()) -> int:
    """Validate and merge every done critique's inbox. Returns files ingested."""
    skip = set(skip_ids or ())
    n = 0
    ingested = proposals.inbox_dir() / "ingested"
    ingested.mkdir(parents=True, exist_ok=True)
    for c in load_all()[0]:
        if c.status != "done" or c.id in skip:
            continue
        path = inbox_path(c)
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise ValueError("the inbox must be a JSON array")
            # The brief asks for up to 25; the prompt alone is not a gate.
            # The guard sits well above the ask on purpose: an overshoot --
            # 26, 30 -- costs nothing, and only a runaway file is refused.
            if len(raw) > 40:
                raise ValueError(
                    f"the inbox holds {len(raw)} proposals; at most 40 are allowed")
            fresh = [proposals.validate(item, c.repo, runs_dir) for item in raw]
        except (ValueError, OSError) as exc:
            save(replace(c, status="failed", note=f"{path.name}: {exc}"[:300]))
            continue
        merged = proposals.merge(proposals.load(c.repo), fresh)
        proposals.save(c.repo, merged)
        shutil.move(str(path), str(ingested / path.name))
        save(replace(c, note=f"ingested {len(fresh)} proposal(s)"))
        n += 1
    return n
