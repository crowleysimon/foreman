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
import dispatch
import fixqueue
import plans
import registry as registry_mod
from critique import CRITIQUE_PERMISSIONS
from opencode_client import ServiceError, ServiceUnavailable, idle_state, session_alive
import usage
from sweepbridge import Evidence, Finding

FACTORY_DIR: Path = appstate.FOREMAN_ROOT / "factory_runs"
GUIDELINES_PATH: Path = appstate.guidelines_path()
_INITIAL_GUIDELINES_PATH = GUIDELINES_PATH
PLAN_TIMEOUT_S = 240.0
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
        if p.stem.endswith("-plan"):
            continue
        try:
            out.append(load_job(p.stem))
        except (ValueError, OSError):
            continue
    out.sort(key=lambda j: (j.started or "", j.id or ""), reverse=True)
    return out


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
        subprocess.run(["git", "-C", str(app_dir), "init", "-q", "-b", "main"], check=True)
        name_cfg = subprocess.run(["git", "-C", str(app_dir), "config", "user.name"],
                                  capture_output=True, text=True)
        if name_cfg.returncode != 0 or not name_cfg.stdout.strip():
            subprocess.run(["git", "-C", str(app_dir), "config", "user.name", "foreman"], check=True)
        email_cfg = subprocess.run(["git", "-C", str(app_dir), "config", "user.email"],
                                   capture_output=True, text=True)
        if email_cfg.returncode != 0 or not email_cfg.stdout.strip():
            subprocess.run(["git", "-C", str(app_dir), "config", "user.email", "foreman@local"], check=True)
        subprocess.run(["git", "-C", str(app_dir), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(app_dir), "commit", "-qm", "chore: initial app scaffold wired to family-ui"], check=True)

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
    return f"""You are Foreman's autonomous Feature & Milestone Planner for the `{repo}` Android app.
Decompose the requested feature or milestone into small, independent, strictly testable implementation tasks.

Repository root (read-only): {repo_path}
Family contract (read-only): {_guidelines_path()}
{outline_hint}
Output file: {out_path}

Request:
{prompt}

Rules:
- Follow `family/guidelines.md` (keypad-first D-pad + Call/`*`/`#`, `FamilyTheme`, `HintBar`, zero hardcoded UI strings, Robolectric unit/UI tests).
- Break work into 2 to 6 ordered, self-contained tasks; each task must name target files and concrete test expectations.
- Do NOT edit any source files in `{repo_path}`. Write ONLY strict JSON to `{out_path}` and stop:

```json
{{
  "slug": "short-kebab-slug",
  "title": "Human-readable feature title",
  "tasks": [
    {{
      "title": "Concise task title",
      "summary": "1-sentence goal",
      "files": ["app/src/main/java/..."],
      "detail": "Concrete implementation steps and Robolectric test requirements."
    }}
  ]
}}
```
"""


def _render_plan_markdown(title: str, prompt: str, tasks: list[dict]) -> str:
    lines = [
        f"# {title}",
        "",
        f"> Generated by Foreman Feature Factory from request: {prompt.strip()}",
        "",
    ]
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
) -> tuple[dict | None, str]:
    last_err = "planner output missing or corrupt"
    for _attempt in (1, 2):
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        sid = ""
        try:
            sid = client.create_session(
                appstate.FOREMAN_ROOT,
                f"foreman: factory-plan {repo}",
                model=model,
                permissions=CRITIQUE_PERMISSIONS(Path(repo_path)),
            )
            client.prompt(sid, brief)
            deadline = time.monotonic() + timeout_s
            idle = None
            settle_s = min(5.0, max(0.05, poll_interval_s * 3))
            last_mtime = -1.0
            ready_since: float | None = None

            def _try_parse():
                try:
                    r = json.loads(out_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return None
                return r if isinstance(r, dict) and isinstance(r.get("tasks"), list) and r["tasks"] else None

            while time.monotonic() < deadline:
                if client.forms(sid, ok404=True) or client.permissions(sid, ok404=True):
                    try:
                        client.interrupt(sid)
                    except Exception:  # noqa: BLE001
                        pass
                    return None, "planner session parked unexpectedly"
                try:
                    msgs = client.messages(sid)
                except ServiceError as exc:
                    if exc.status == 404 and session_alive(client, sid):
                        time.sleep(poll_interval_s)
                        continue
                    raise
                idle = idle_state(msgs)
                if idle is not None:
                    break
                if out_path.is_file():
                    try:
                        mt = out_path.stat().st_mtime
                    except OSError:
                        mt = -1.0
                    if mt != last_mtime:
                        last_mtime = mt
                        ready_since = time.monotonic()
                    elif ready_since is not None and (time.monotonic() - ready_since) >= settle_s:
                        early = _try_parse()
                        if early is not None:
                            try:
                                client.interrupt(sid)
                            except Exception:  # noqa: BLE001
                                pass
                            return early, ""
                time.sleep(poll_interval_s)
            if idle is None:
                try:
                    client.interrupt(sid)
                except Exception:  # noqa: BLE001
                    pass
                salvaged = _try_parse()
                if salvaged is not None:
                    return salvaged, ""
                return None, f"planner timed out after {timeout_s}s"
            if idle.outcome != "succeeded":
                return None, f"planner session {idle.outcome}"
        except (ServiceError, ServiceUnavailable, OSError) as exc:
            if sid:
                try:
                    client.interrupt(sid)
                except Exception:  # noqa: BLE001
                    pass
            return None, f"planner service error: {exc}"[:300]
        finally:
            if sid:
                usage.record_from_client(client, sid, role="factory_plan",
                                         repo=repo)

        try:
            raw = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last_err = f"planner JSON missing or malformed at {out_path.name}"
            continue
        if isinstance(raw, dict) and isinstance(raw.get("tasks"), list) and raw["tasks"]:
            return raw, ""
        last_err = "planner JSON missing non-empty tasks list"
    return None, last_err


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

    try:
        if client is None:
            return _fail("OpenCode service unavailable")
        if not prompt.strip():
            return _fail("prompt must be non-empty")

        out_path = FACTORY_DIR / f"{jid}-plan.json"
        brief = _planner_brief(repo, Path(repo_path), prompt, out_path)
        data, err = _run_planner_json(
            client, repo, Path(repo_path), brief, out_path, model,
            poll_interval_s=poll_interval_s, timeout_s=timeout_s,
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
        abs_plan = Path(repo_path) / rel_plan
        abs_plan.parent.mkdir(parents=True, exist_ok=True)
        abs_plan.write_text(_render_plan_markdown(title, prompt, tasks_raw), encoding="utf-8")
        plans.invalidate_cache()

        queued_ids: list[str] = []
        if queue_tasks:
            scanned = [
                it for it in plans.scan(Path(repo_path), repo)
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
