"""Feature & New-App Factory: bootstrap planned apps and decompose features into queued plan-tasks.

1. `discover_unregistered` finds sibling directories with `PLAN.md` + `gradlew`
   not yet registered in `foreman.json`.
2. `bootstrap_app` safely wires `includeBuild("../family/ui")`, `.debug`
   `applicationIdSuffix`, `family-ui` dependency, `git init -b main`, and
   `foreman.json` registration on demand.
3. `plan_feature` runs a fresh read-only OpenCode planner against
   `family/guidelines.md` and the repo, writes `docs/plans/<date>-<slug>.md`,
   and queues its ordered `plan-task` items into Foreman's Queue.
"""
from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import appstate
import batch as batch_mod
import dispatch
import feature_map
import fixqueue
import landing
import plans
import registry as registry_mod
import repair
from runner import GIT_TIMEOUT_S, Refusal, ensure_worktree
import session_runner
import usage
from sweepbridge import Evidence, Finding, RepoLock

_LIVE_ENTRY_STATES = ("starting", "running", "parked", "proving")

FACTORY_DIR: Path = appstate.data_path("factory_runs")
GUIDELINES_PATH: Path = appstate.guidelines_path()
_INITIAL_GUIDELINES_PATH = GUIDELINES_PATH
PLAN_TIMEOUT_S = 240.0
UNAVAILABLE_GRACE_S = 60.0
_APP_ID_RE = re.compile(r'applicationId\s*=\s*"([^"]+)"')
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _guidelines_path() -> Path:
    if GUIDELINES_PATH != _INITIAL_GUIDELINES_PATH:
        return GUIDELINES_PATH
    return appstate.guidelines_path()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uid() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


@dataclass(frozen=True)
class FactoryJob:
    id: str
    repo: str
    prompt: str
    status: str                   # "running" | "done" | "failed"
    plan_path: str = ""
    queued_tasks: tuple[str, ...] = ()
    note: str = ""
    error: str = ""
    started: str = ""
    finished: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "queued_tasks", tuple(self.queued_tasks or ()))


def _job_path(jid: str) -> Path:
    return FACTORY_DIR / f"{jid}.json"


def save_job(job: FactoryJob) -> None:
    appstate.write_json(_job_path(job.id), dataclasses.asdict(job))


def load_job(jid: str) -> FactoryJob:
    p = _job_path(jid)
    raw = appstate.read_json(p, None, want=dict)
    if raw is None:
        raise ValueError(f"{p}: no such factory job")
    try:
        return FactoryJob(**raw)
    except TypeError as exc:
        raise ValueError(f"{p}: malformed factory job ({exc})") from exc


def list_jobs() -> list[FactoryJob]:
    if not FACTORY_DIR.is_dir():
        return []
    out: list[FactoryJob] = []
    for p in sorted(FACTORY_DIR.glob("[!.]*.json"), reverse=True):
        if p.stem.endswith(("-plan", "-session")):
            continue
        try:
            out.append(load_job(p.stem))
        except (ValueError, OSError):
            continue
    out.sort(key=lambda j: (j.started or "", j.id or ""), reverse=True)
    return out


def reconcile_interrupted() -> int:
    """Mark stranded `running` factory jobs as failed after a server restart."""
    if not FACTORY_DIR.is_dir():
        return 0
    repaired = 0
    for p in sorted(FACTORY_DIR.glob("[!.]*.json")):
        if p.stem.endswith(("-plan", "-session")):
            continue
        try:
            job = load_job(p.stem)
        except (ValueError, OSError):
            continue
        if job.status != "running":
            continue
        save_job(replace(
            job,
            status="failed",
            note="interrupted by server restart",
            error="interrupted by server restart",
            finished=_stamp(),
        ))
        repaired += 1
    return repaired


def discover_unregistered(reg, dev_root: Path | None = None) -> list[dict]:
    """Find directories under `dev_root` with `PLAN.md` + `gradlew` not in `foreman.json`."""
    root = Path(dev_root or appstate.DEVELOPMENT_ROOT)
    if not root.is_dir():
        return []
    known = set(reg.names())
    out: list[dict] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name in known:
            continue
        if (child / "PLAN.md").is_file() and (child / "gradlew").is_file():
            gradle = child / "app" / "build.gradle.kts"
            pkg = ""
            if gradle.is_file():
                m = _APP_ID_RE.search(gradle.read_text(encoding="utf-8", errors="replace"))
                if m:
                    pkg = m.group(1)
            out.append({
                "name": child.name,
                "path": str(child),
                "package": pkg,
                "has_git": (child / ".git").exists(),
            })
    return out


def _wire_settings_gradle(settings_path: Path) -> None:
    text = settings_path.read_text(encoding="utf-8")
    if "family-ui" in text or 'includeBuild("../family/ui")' in text:
        return
    if "import java.io.File" not in text:
        text = "import java.io.File\n\n" + text
    if not text.endswith("\n"):
        text += "\n"
    text += (
        '\nval familyUiDir = providers.gradleProperty("familyUiDir").orNull?.let(::file)\n'
        '    ?: providers.environmentVariable("FAMILY_UI_DIR").orNull?.let(::file)\n'
        '    ?: generateSequence(rootDir.parentFile) { it.parentFile }\n'
        '        .map { File(it, "family-ui") }\n'
        '        .firstOrNull { it.isDirectory }\n'
        '    ?: generateSequence(rootDir.parentFile) { it.parentFile }\n'
        '        .map { File(it, "family/ui") }\n'
        '        .firstOrNull { it.isDirectory }\n'
        '    ?: throw GradleException(\n'
        '        "Missing sibling family-ui repo. Clone https://github.com/crowleysimon/family-ui.git " +\n'
        '            "next to this repo (../family-ui) or pass -PfamilyUiDir=/path/to/family-ui."\n'
        '    )\n'
        'includeBuild(familyUiDir) {\n'
        '    dependencySubstitution {\n'
        '        substitute(module("com.crowleysimon.family:family-ui")).using(project(":family-ui"))\n'
        '    }\n'
        '}\n'
    )
    settings_path.write_text(text, encoding="utf-8")


def _wire_app_gradle(gradle_path: Path) -> str:
    text = gradle_path.read_text(encoding="utf-8")
    m = _APP_ID_RE.search(text)
    if not m:
        raise ValueError(f"{gradle_path}: could not detect applicationId")
    pkg = m.group(1)

    if 'applicationIdSuffix = ".debug"' not in text:
        bt = re.search(r"(buildTypes\s*\{\s*\n)", text)
        if bt:
            insert = '        debug {\n            applicationIdSuffix = ".debug"\n        }\n'
            text = text[:bt.end()] + insert + text[bt.end():]
    if 'com.crowleysimon.family:family-ui' not in text:
        dep = re.search(r"(dependencies\s*\{\s*\n)", text)
        if dep:
            insert = '    implementation("com.crowleysimon.family:family-ui")\n'
            text = text[:dep.end()] + insert + text[dep.end():]

    gradle_path.write_text(text, encoding="utf-8")
    return pkg


def bootstrap_app(
    name: str,
    dev_root: Path | None = None,
    *,
    serial: str = "",
    config_path: Path | None = None,
) -> dict:
    """Wire `family-ui`, `.debug` suffix, `git init -b main`, and register in `foreman.json`."""
    if not name or name in (".", "..") or not _SAFE_NAME.match(name):
        raise ValueError(f"invalid app name: {name!r}")
    root = Path(dev_root or appstate.DEVELOPMENT_ROOT)
    app_dir = root / name
    if app_dir.resolve().parent != root.resolve():
        raise ValueError(f"invalid app name: {name!r}")
    if not app_dir.is_dir():
        raise ValueError(f"no such app directory: {app_dir}")
    settings_path = app_dir / "settings.gradle.kts"
    gradle_path = app_dir / "app" / "build.gradle.kts"
    if not settings_path.is_file() or not gradle_path.is_file():
        raise ValueError(f"{name}: missing settings.gradle.kts or app/build.gradle.kts")

    cfg_path = config_path or registry_mod.CONFIG_PATH
    reg = registry_mod.load(cfg_path)
    if name in reg.apps:
        raise ValueError(f"{name}: already registered in {cfg_path.name}")

    _wire_settings_gradle(settings_path)
    pkg = _wire_app_gradle(gradle_path)

    if not (app_dir / ".git").exists():
        subprocess.run(["git", "-C", str(app_dir), "init", "-q", "-b", "main"],
                       check=True, timeout=GIT_TIMEOUT_S)
        name_cfg = subprocess.run(["git", "-C", str(app_dir), "config", "user.name"],
                                  capture_output=True, text=True,
                                  timeout=GIT_TIMEOUT_S)
        if name_cfg.returncode != 0 or not name_cfg.stdout.strip():
            subprocess.run(["git", "-C", str(app_dir), "config", "user.name", "foreman"],
                           check=True, timeout=GIT_TIMEOUT_S)
        email_cfg = subprocess.run(["git", "-C", str(app_dir), "config", "user.email"],
                                   capture_output=True, text=True,
                                   timeout=GIT_TIMEOUT_S)
        if email_cfg.returncode != 0 or not email_cfg.stdout.strip():
            subprocess.run(["git", "-C", str(app_dir), "config", "user.email", "foreman@local"],
                           check=True, timeout=GIT_TIMEOUT_S)
        subprocess.run(["git", "-C", str(app_dir), "add", "-A"],
                       check=True, timeout=GIT_TIMEOUT_S)
        subprocess.run(["git", "-C", str(app_dir), "commit", "-qm",
                        "chore: initial app scaffold wired to family-ui"],
                       check=True, timeout=GIT_TIMEOUT_S)

    with appstate.file_lock("foreman_config"):
        raw = appstate.read_json(cfg_path, {}, want=dict)
        apps_obj = dict(raw.get("apps") or {})
        entry: dict = {"path": str(app_dir), "package": pkg}
        if serial:
            entry["serial"] = serial
        apps_obj[name] = entry
        raw["apps"] = apps_obj
        appstate.write_json(cfg_path, raw)
    return {"name": name, "path": str(app_dir), "package": pkg, "serial": serial}


def _planner_brief(repo: str, repo_path: Path, prompt: str, out_path: Path) -> str:
    plan_md = repo_path / "PLAN.md"
    outline_hint = f"App outline (read if relevant): {plan_md}" if plan_md.is_file() else ""
    fmap = feature_map.context_for(repo, repo_path)
    fmap_block = f"\nApp Feature Map (shared screen & key vocabulary):\n{fmap}\n" if fmap else ""
    return f"""You are Foreman's autonomous Feature & Milestone Planner for the `{repo}` Android app.
Decompose the requested feature or milestone into small, independent, strictly testable implementation tasks.

Repository root (read-only): {repo_path}
Family contract (read-only): {_guidelines_path()}
{outline_hint}
Output file: {out_path}
{fmap_block}
Request:
{prompt}

Rules:
- Follow `family/guidelines.md` (keypad-first D-pad + Call/`*`/`#`, `FamilyTheme`, `HintBar`, zero hardcoded UI strings, Robolectric unit/UI tests).
- Design before coding: specify concrete `program_design` (types/interfaces, method signatures, state/data flow, and module boundaries) so implementers do not improvise conflicting abstractions.
- Break work into 2 to 6 ordered, self-contained **vertical slices** (end-to-end testable increments, not horizontal-only layer dumps); each task must name target files and concrete test expectations.
- Do NOT edit any source files in `{repo_path}`. Write ONLY strict JSON to `{out_path}` and stop:

```json
{{
  "slug": "short-kebab-slug",
  "title": "Human-readable feature title",
  "program_design": {{
    "types_and_signatures": ["data class ExampleState(...)", "fun handleKey(key: KeyEvent): Boolean"],
    "state_and_data_flow": "Brief description of state ownership and unidirectional flow",
    "boundaries": ["Repository owns persistence; ViewModel stays pure and unit-testable"]
  }},
  "tasks": [
    {{
      "title": "Concise vertical-slice task title",
      "summary": "1-sentence end-to-end goal",
      "files": ["app/src/main/java/..."],
      "detail": "Concrete implementation steps referencing the program_design signatures and Robolectric/unit test requirements."
    }}
  ]
}}
```
"""


def _render_plan_markdown(
    title: str,
    prompt: str,
    tasks: list[dict],
    program_design: dict | None = None,
) -> str:
    lines = [
        f"# {title}",
        "",
        f"> Generated by Foreman Feature Factory from request: {prompt.strip()}",
        "",
    ]
    if isinstance(program_design, dict) and program_design:
        sigs = [str(s).strip() for s in (program_design.get("types_and_signatures") or []) if str(s).strip()]
        flow = str(program_design.get("state_and_data_flow") or "").strip()
        bounds = [str(b).strip() for b in (program_design.get("boundaries") or []) if str(b).strip()]
        if sigs or flow or bounds:
            lines.append("## Program Design")
            lines.append("")
            if sigs:
                lines.append("**Types & Signatures:**")
                for s in sigs:
                    lines.append(f"- `{s}`")
                lines.append("")
            if flow:
                lines.append(f"**State & Data Flow:** {flow}")
                lines.append("")
            if bounds:
                lines.append("**Boundaries:**")
                for b in bounds:
                    lines.append(f"- {b}")
                lines.append("")
    for idx, t in enumerate(tasks, 1):
        t_title = str(t.get("title") or f"Task {idx}").strip()
        summary = str(t.get("summary") or "").strip()
        detail = str(t.get("detail") or "").strip()
        files = [str(f).strip() for f in (t.get("files") or []) if str(f).strip()]
        lines.append(f"### Task {idx}: {t_title}")
        lines.append("")
        if summary:
            lines.append(summary)
            lines.append("")
        if files:
            lines.append("**Files:** " + ", ".join(f"`{f}`" for f in files))
            lines.append("")
        lines.append(f"- [ ] Implement: {detail or summary or t_title}")
        lines.append("- [ ] Add/update unit & Robolectric tests and verify `:app:testDebugUnitTest` + `:app:lintDebug` pass.")
        lines.append("")
    return "\n".join(lines)


def _run_planner_json(
    client,
    repo: str,
    repo_path: Path,
    brief: str,
    out_path: Path,
    model: dict | None,
    *,
    poll_interval_s: float,
    timeout_s: float,
    state_path: Path | None = None,
) -> tuple[dict | None, str]:
    def _parse(p: Path) -> dict | None:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("tasks"), list) and raw["tasks"]:
            return raw
        return None

    def _on_finished(sid: str, _outcome: str) -> None:
        usage.record_from_client(client, sid, role="factory_plan", repo=repo)

    res = session_runner.run_blocking_session(
        client,
        directory=appstate.FOREMAN_ROOT,
        title=f"foreman: factory-plan {repo}",
        brief=brief,
        permissions=appstate.read_only_permissions(Path(repo_path), extra_dirs=(FACTORY_DIR,)),
        model=model,
        out_path=out_path,
        parse_fn=_parse,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        max_attempts=2,
        wrapup_ratio=0.8,
        wrapup_prompt=lambda p: (
            f"Time is nearly up. Stop exploring and immediately write the strict JSON plan to {p}, then stop."
        ),
        on_session_finished=_on_finished,
        state_path=state_path,
        unavailable_grace_s=min(UNAVAILABLE_GRACE_S, timeout_s * 0.25),
    )
    if res.ok and isinstance(res.value, dict):
        return res.value, ""
    return None, res.error_note or "planner output missing or corrupt"


def _active_worktree_reason(repo: str) -> str:
    """Return a reason if a live batch, repair, or landing holds `repo`'s worktree."""
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except (ValueError, OSError):
            continue
        if b.repo == repo and any(e.status in _LIVE_ENTRY_STATES for e in b.entries):
            return f"active batch {b.id}"
    rep = repair.active_for(repo)
    if rep is not None:
        return f"active repair {rep.id}"
    for lid in landing.list_landings():
        try:
            rec = landing.load(lid)
        except (ValueError, OSError):
            continue
        if rec.repo == repo and rec.status == "running":
            return f"active landing {rec.id}"
    return ""


def _rollback_plan_file(
    target_root: Path, rel_plan: str, abs_plan: Path, *, existed: bool
) -> None:
    try:
        subprocess.run(
            ["git", "-C", str(target_root), "reset", "-q", "HEAD", "--", rel_plan],
            capture_output=True, timeout=GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass
    if existed:
        try:
            subprocess.run(
                ["git", "-C", str(target_root), "checkout", "-q", "--", rel_plan],
                capture_output=True, timeout=GIT_TIMEOUT_S,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
    else:
        try:
            abs_plan.unlink()
        except FileNotFoundError:
            pass


def plan_feature(
    repo: str,
    repo_path: Path,
    prompt: str,
    client,
    model: dict | None,
    *,
    queue_tasks: bool = True,
    poll_interval_s: float = 1.0,
    timeout_s: float = PLAN_TIMEOUT_S,
) -> FactoryJob:
    """Decompose `prompt` into `docs/plans/<date>-<slug>.md` and optionally queue its `plan-task`s."""
    FACTORY_DIR.mkdir(parents=True, exist_ok=True)
    jid = f"{repo}-{_uid()}"
    job = FactoryJob(id=jid, repo=repo, prompt=prompt.strip(), status="running", started=_stamp())
    save_job(job)

    def _fail(msg: str) -> FactoryJob:
        out = replace(job, status="failed", note=msg[:300], finished=_stamp())
        save_job(out)
        return out

    lock = None
    try:
        if client is None:
            return _fail("OpenCode service unavailable")
        if not prompt.strip():
            return _fail("prompt must be non-empty")

        lock = RepoLock(repo, blocking=False)
        try:
            lock.__enter__()
        except BlockingIOError:
            lock = None
            return _fail(f"{repo}: another worker holds the repo lock")

        repo_path = Path(repo_path)
        is_git = (repo_path / ".git").exists()
        if is_git:
            busy_reason = _active_worktree_reason(repo)
            if busy_reason:
                return _fail(f"{repo}: cannot plan during {busy_reason}")
            st = subprocess.run(
                ["git", "-C", str(repo_path), "status", "--porcelain"],
                capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
            )
            if st.returncode != 0:
                return _fail(f"{repo}: git status failed: {st.stderr.strip()}")
            if st.stdout.strip():
                return _fail(
                    f"{repo}: working tree is not clean "
                    f"({len(st.stdout.strip().splitlines())} change(s))"
                )

        out_path = FACTORY_DIR / f"{jid}-plan.json"
        state_path = FACTORY_DIR / f"{jid}-session.json"
        brief = _planner_brief(repo, repo_path, prompt, out_path)
        data, err = _run_planner_json(
            client, repo, repo_path, brief, out_path, model,
            poll_interval_s=poll_interval_s, timeout_s=timeout_s,
            state_path=state_path,
        )
        if data is None:
            return _fail(err)

        slug = re.sub(r"[^a-z0-9]+", "-", str(data.get("slug") or "feature").lower()).strip("-")[:50] or "feature"
        title = str(data.get("title") or prompt.strip()[:80]).strip()
        tasks_raw = [t for t in data["tasks"] if isinstance(t, dict)]
        if not tasks_raw:
            return _fail("planner returned zero valid tasks")

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rel_plan = f"docs/plans/{today}-{slug}.md"
        if is_git:
            busy_reason = _active_worktree_reason(repo)
            if busy_reason:
                return _fail(f"{repo}: cannot write plan during {busy_reason}")
            try:
                target_root = ensure_worktree(repo, repo_path)
            except Refusal as exc:
                return _fail(str(exc))
            wt_st = subprocess.run(
                ["git", "-C", str(target_root), "status", "--porcelain"],
                capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
            )
            if wt_st.returncode != 0:
                return _fail(f"{repo}: worktree git status failed: {wt_st.stderr.strip()}")
            if wt_st.stdout.strip():
                return _fail(
                    f"{repo}: worktree is not clean "
                    f"({len(wt_st.stdout.strip().splitlines())} change(s))"
                )
        else:
            target_root = repo_path
        abs_plan = target_root / rel_plan
        existed = abs_plan.exists()
        abs_plan.parent.mkdir(parents=True, exist_ok=True)
        program_design = data.get("program_design") if isinstance(data.get("program_design"), dict) else None
        abs_plan.write_text(
            _render_plan_markdown(title, prompt, tasks_raw, program_design=program_design),
            encoding="utf-8",
        )
        if is_git:
            try:
                st_plan = subprocess.run(
                    ["git", "-C", str(target_root), "status", "--porcelain", "--", rel_plan],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                )
                if st_plan.returncode != 0:
                    _rollback_plan_file(target_root, rel_plan, abs_plan, existed=existed)
                    return _fail(
                        f"{repo}: git status failed for {rel_plan}: "
                        f"{st_plan.stderr.strip()}"
                    )
                if st_plan.stdout.strip():
                    subprocess.run(
                        ["git", "-C", str(target_root), "add", "--", rel_plan],
                        check=True, timeout=GIT_TIMEOUT_S,
                    )
                    subprocess.run(
                        ["git", "-C", str(target_root), "commit", "-qm",
                         f"docs: add plan {slug}", "--", rel_plan],
                        check=True, timeout=GIT_TIMEOUT_S,
                    )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                _rollback_plan_file(target_root, rel_plan, abs_plan, existed=existed)
                return _fail(f"{repo}: failed to commit {rel_plan}: {exc}")
        plans.invalidate_cache()

        queued_ids: list[str] = []
        if queue_tasks:
            scanned = [
                it for it in plans.scan(target_root, repo)
                if it.source_path == rel_plan and it.kind == "plan_task" and not it.done
            ]
            findings = [
                Finding(
                    id=it.id,
                    repo=repo,
                    rule_id=dispatch.PLAN_TASK_RULE,
                    section="plan",
                    severity="S2",
                    summary=it.title,
                    evidence=(Evidence("plan_file", it.source_path, it.detail),),
                    detail=it.detail,
                )
                for it in scanned
            ]
            if findings:
                fixqueue.sync_repo(repo, findings)
                queued_ids = [f.id for f in findings]

        done = replace(
            job,
            status="done",
            plan_path=rel_plan,
            queued_tasks=tuple(queued_ids),
            note=f"wrote {rel_plan} ({len(queued_ids)} task(s) queued)",
            finished=_stamp(),
        )
        save_job(done)
        return done
    except Exception as exc:  # noqa: BLE001
        return _fail(f"internal error: {type(exc).__name__}: {exc}")
    finally:
        if lock is not None:
            lock.__exit__(None, None, None)
