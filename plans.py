"""Scan superpowers-generated markdown for things still left to do.

This is the only module that knows how to read superpowers docs. It produces
PlanItem rows that the Plans page renders and that the actions layer turns
into queue tasks / proposals / checklist toggles.

The scanner reads the documents the family actually writes:

* plan tasks are ``### Task N: title`` sections whose step checkboxes decide
  completion (a task with no step checkboxes stays open);
* handover leftovers are top-level bullets or bold numbered paragraphs under a
  "leftovers / known broken / remaining" heading, with continuation lines;
* device checklist rows are ``- [ ]`` lines under ``##``–``####`` sections.

UI state never goes into an app repository. Checklist toggles and manual
dismissals live in foreman's own ``plans_state/`` directory, keyed by repo, so
clicking Done cannot dirty a working tree and block dispatch.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable

import appstate

HANDOVER_KEYWORDS = (
    "leftover", "remaining", "known broken", "deferred", "not started",
    "not verified", "to do", "open", "outstanding",
)

CHECKLIST_CANDIDATES = (
    "docs/device-checklist.md",
    "docs/testing/manual-device-checklist.md",
    "docs/superpowers/device-checklist.md",
    "docs/superpowers/testing/manual-device-checklist.md",
)

PLAN_DIRS = (
    "docs/superpowers/plans",
    "docs/plans",
    ".opencode/plans",
    "plans",
)

# Walking a repo must not descend into build output, VCS data, editor state or
# vendored trees: a generated markdown file there is not a handover.
PRUNE_DIRS = {
    ".git", ".gradle", ".idea", ".cxx", ".externalNativeBuild",
    "build", "coverage", "dist", "node_modules", "target", ".superpowers",
}

STATE_DIR: Path = appstate.FOREMAN_ROOT / "plans_state"
CACHE_TTL_SECONDS = 30.0

_STATE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_CACHE: tuple[tuple, float, dict[str, list["PlanItem"]]] | None = None


@dataclass(frozen=True)
class PlanItem:
    id: str
    repo: str
    kind: str            # plan_task | handover_leftover | checklist
    source_path: str     # relative to repo root
    line_no: int
    title: str
    detail: str
    done: bool
    dispatchable: bool
    triageable: bool = True


def _item_id(repo: str, path: str, kind: str, anchor: str) -> str:
    h = hashlib.sha1(f"{repo}|{path}|{kind}|{anchor}".encode("utf-8")).hexdigest()[:12]
    return f"plan:{h}"


def _split(base: str) -> str:
    return " ".join(base.lower().split())


class _Anchors:
    """Disambiguate duplicate anchors without depending on line numbers."""

    def __init__(self) -> None:
        self.seen: dict[str, int] = {}

    def take(self, base: str) -> str:
        key = _split(base)
        n = self.seen.get(key, 0)
        self.seen[key] = n + 1
        return f"{base}|{n}" if n else base


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _heading(line: str) -> tuple[int, str] | None:
    m = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
    if not m:
        return None
    return len(m.group(1)), m.group(2)


def _walk(repo_root: Path):
    """Yield ``(path, relative_path)`` for the tree, pruning generated dirs."""
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in PRUNE_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            p = base / name
            try:
                rel = str(p.relative_to(repo_root))
            except ValueError:
                continue
            yield p, rel


def _plan_files(repo_root: Path):
    seen: set[Path] = set()
    for rel in PLAN_DIRS:
        root = repo_root / rel
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in PRUNE_DIRS)
            for name in sorted(filenames):
                if not name.endswith(".md"):
                    continue
                md = Path(dirpath) / name
                if md in seen:
                    continue
                seen.add(md)
                yield md, str(md.relative_to(repo_root))


def _fenced_flags(lines: list[str]) -> list[bool]:
    """True for lines inside a fenced code block (the fence lines included)."""
    out: list[bool] = []
    fenced = False
    for line in lines:
        if line.lstrip().startswith("```"):
            out.append(True)
            fenced = not fenced
            continue
        out.append(fenced)
    return out


def _task_body(lines: list[str], start: int, level: int,
               fenced: list[bool]) -> tuple[list[str], int]:
    """The body after a Task heading, up to the next heading at/above it."""
    body: list[str] = []
    j = start + 1
    while j < len(lines):
        if not fenced[j]:
            h = _heading(lines[j])
            if h and h[0] <= level:
                break
        body.append(lines[j])
        j += 1
    return body, j


def _step_state(body: list[str]) -> tuple[bool, bool]:
    """(has_steps, all_checked) for a task body.

    A sample checkbox inside a fenced code block is documentation, not a step:
    task bodies routinely contain code examples that must not decide whether
    the task is finished.
    """
    steps = []
    fenced = False
    for line in body:
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = re.match(r"^\s*[-*+]\s*\[([ xX])\]\s*(.*)$", line)
        if m:
            steps.append(m.group(1).lower() == "x")
    return bool(steps), bool(steps) and all(steps)


def scan_plan_tasks(repo_root: Path, repo: str) -> list[PlanItem]:
    out: list[PlanItem] = []
    anchors = _Anchors()
    for md, rel in _plan_files(repo_root):
        lines = _read_text(md).splitlines()
        fenced = _fenced_flags(lines)
        i = 0
        while i < len(lines):
            if fenced[i]:
                i += 1
                continue
            h = _heading(lines[i])
            m = (re.match(r"^Task\s+([A-Za-z0-9_.-]+)\s*[:\-—–]?\s*(.*)$",
                          h[1], re.I) if h else None)
            if m:
                level = h[0]
                body, j = _task_body(lines, i, level, fenced)
                title = m.group(2).strip() or f"Task {m.group(1)}"
                has_steps, checked = _step_state(body)
                detail = "\n".join(body).strip() or title
                anchor = anchors.take(
                    f"task:{m.group(1).lower()}:{_split(title)}")
                out.append(PlanItem(
                    id=_item_id(repo, rel, "plan_task", anchor),
                    repo=repo, kind="plan_task", source_path=rel,
                    line_no=i + 1, title=title, detail=detail,
                    done=checked if has_steps else False,
                    dispatchable=True, triageable=False))
                i = j
                continue

            # Backwards compatibility with the early one-line format. Real
            # family plans use the heading form above; this keeps an older
            # hand-written plan visible instead of silently dropping it.
            lm = re.match(
                r"^\s*-\s*\[([ xX])\]\s*Task\s+(\S+)[\s:—\-]+(.*)$", lines[i])
            if lm:
                done = lm.group(1).lower() == "x"
                title = lm.group(3).strip() or lm.group(2)
                detail_lines = [lines[i].strip()]
                k = i + 1
                while (k < len(lines) and not fenced[k]
                       and (lines[k].startswith(("  ", "\t")))
                       and lines[k].strip()):
                    detail_lines.append(lines[k].strip())
                    k += 1
                anchor = anchors.take(
                    f"line-task:{lm.group(2).lower()}:{_split(title)}")
                out.append(PlanItem(
                    id=_item_id(repo, rel, "plan_task", anchor),
                    repo=repo, kind="plan_task", source_path=rel,
                    line_no=i + 1, title=title,
                    detail="\n".join(detail_lines), done=done,
                    dispatchable=True, triageable=False))
                i = k
                continue
            i += 1
    return out


def _handover_files(repo_root: Path):
    for p, rel in _walk(repo_root):
        low = p.name.lower()
        if "handover" in low or "session-handoff" in low:
            yield p, rel


def _checkbox_text(text: str) -> tuple[bool, str]:
    m = re.match(r"^\[([ xX])\]\s*(.*)$", text.strip())
    if not m:
        return False, text.strip()
    return m.group(1).lower() == "x", m.group(2).strip()


def _handover_items(body: list[str]) -> list[tuple[int, str, str, bool]]:
    """Items in a keyword section: ``(line_offset, title, detail, done)``.

    Top-level bullets and numbered/bold-numbered paragraphs become items.
    Indented continuation lines and paragraphs are folded into the item above.
    """
    out: list[tuple[int, str, str, bool]] = []
    current: dict | None = None

    def flush():
        nonlocal current
        if current is None:
            return
        title = current["title"].strip()
        if title:
            detail = "\n".join(current["lines"]).strip()
            out.append((current["offset"], title, detail or title,
                        current["done"]))
        current = None

    for offset, line in enumerate(body):
        if not line.strip():
            if current is not None and current["lines"]:
                current["lines"].append("")
            continue
        bm = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        nm = re.match(r"^(\s*)(\d+[.)])\s+(.*)$", line)
        bold = re.match(r"^\s*\*\*(\d+[.)])\s*(.*?)\*\*\s*(.*)$", line)
        if bm and len(bm.group(1)) == 0:
            flush()
            done, text = _checkbox_text(bm.group(2))
            current = {"offset": offset, "title": text, "lines": [text],
                       "done": done}
            continue
        if nm and len(nm.group(1)) == 0:
            flush()
            text = nm.group(3).strip()
            current = {"offset": offset, "title": text, "lines": [text],
                       "done": False}
            continue
        if bold:
            flush()
            text = bold.group(2).strip()
            tail = bold.group(3).strip()
            current = {"offset": offset, "title": text,
                       "lines": [text] + ([tail] if tail else []),
                       "done": False}
            continue
        if current is not None:
            current["lines"].append(line.strip())
    flush()
    return out


def scan_handover_leftovers(repo_root: Path, repo: str) -> list[PlanItem]:
    out: list[PlanItem] = []
    anchors = _Anchors()
    seen_files: set[Path] = set()
    for md, rel in _handover_files(repo_root):
        if md in seen_files:
            continue
        seen_files.add(md)
        lines = _read_text(md).splitlines()
        fenced = _fenced_flags(lines)
        i = 0
        while i < len(lines):
            if fenced[i]:
                i += 1
                continue
            h = _heading(lines[i])
            # A document title can itself contain "leftovers" ("state and
            # leftovers"). It is not a section: treating a level-1 title as a
            # keyword would make every top-level bullet in the file an item.
            if (h and h[0] >= 2
                    and any(kw in h[1].lower() for kw in HANDOVER_KEYWORDS)):
                level, heading = h
                body: list[str] = []
                j = i + 1
                while j < len(lines):
                    if not fenced[j]:
                        nxt = _heading(lines[j])
                        if nxt and nxt[0] <= level:
                            break
                    body.append(lines[j])
                    j += 1
                for offset, title, detail, done in _handover_items(body):
                    anchor = anchors.take(
                        f"handover:{heading}:{_split(title)}")
                    out.append(PlanItem(
                        id=_item_id(repo, rel, "handover_leftover", anchor),
                        repo=repo, kind="handover_leftover", source_path=rel,
                        line_no=i + 2 + offset, title=title[:120],
                        detail=detail, done=done, dispatchable=False,
                        triageable=True))
                i = j
                continue
            i += 1
    return out


def _safe_repo(repo: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", repo).strip("._") or "repo"
    digest = hashlib.sha1(repo.encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{digest}"


def _state_path(repo: str) -> Path:
    return Path(STATE_DIR) / f"{_safe_repo(repo)}.json"


def _load_state(repo: str) -> dict:
    raw = appstate.read_json(_state_path(repo), {}, want=dict)
    items = raw.get("items")
    return {"items": items if isinstance(items, dict) else {}}


def _save_state(repo: str, state: dict) -> None:
    appstate.write_json(_state_path(repo), state)


def _legacy_checklist(repo_root: Path) -> dict:
    """Read the old in-repo overlay without ever writing it again."""
    p = repo_root / ".checklist-state.json"
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def scan_checklists(repo_root: Path, repo: str) -> list[PlanItem]:
    out: list[PlanItem] = []
    anchors = _Anchors()
    overlay = _load_state(repo)["items"]
    legacy = _legacy_checklist(repo_root)
    for cand in CHECKLIST_CANDIDATES:
        p = repo_root / cand
        if not p.is_file():
            continue
        rel = str(p.relative_to(repo_root))
        lines = _read_text(p).splitlines()
        current_section = "General"
        for idx, line in enumerate(lines):
            s = line.strip()
            hm = re.match(r"^#{2,4}\s+(.*)$", s)
            if hm:
                current_section = hm.group(1).strip()
                continue
            m = re.match(r"^-\s*\[([ xX])\]\s*(.*)$", s)
            if not m:
                continue
            checked = m.group(1).lower() == "x"
            item_text = m.group(2).strip()
            if not item_text:
                continue
            anchor = anchors.take(
                f"checklist:{rel}:{current_section}:{_split(item_text)}")
            iid = _item_id(repo, rel, "checklist", anchor)
            if iid in overlay:
                is_done = bool(overlay[iid])
            elif item_text in legacy:
                is_done = bool(legacy[item_text])
            else:
                is_done = checked
            out.append(PlanItem(
                id=iid, repo=repo, kind="checklist", source_path=rel,
                line_no=idx + 1,
                title=f"{current_section}: {item_text}"[:120],
                detail=item_text, done=is_done, dispatchable=False,
                triageable=False))
    return out


def scan(repo_root: Path, repo: str) -> list[PlanItem]:
    state = _load_state(repo)["items"]
    legacy = _legacy_checklist(repo_root)
    items = (scan_plan_tasks(repo_root, repo)
             + scan_handover_leftovers(repo_root, repo)
             + scan_checklists(repo_root, repo))
    out = []
    for it in items:
        if it.id in state:
            done = bool(state[it.id])
        elif it.kind == "checklist" and it.detail in legacy:
            done = bool(legacy[it.detail])
        else:
            done = it.done
        out.append(replace(it, done=done))
    return out


def _pseudo_apps() -> dict[str, Path]:
    out: dict[str, Path] = {"foreman": appstate.FOREMAN_ROOT}
    family = appstate.FOREMAN_ROOT.parent / "family"
    if family.is_dir():
        out["family"] = family
    return out


def _read_only(items: Iterable[PlanItem]) -> list[PlanItem]:
    return [replace(i, dispatchable=False, triageable=False) for i in items]


def scan_all(registry, pseudo: dict[str, Path] | None = None) -> dict[str, list[PlanItem]]:
    out: dict[str, list[PlanItem]] = {}
    for name in registry.names():
        try:
            root = registry.path(name)
        except Exception:
            continue
        out[name] = scan(root, name)
    for name, root in (pseudo if pseudo is not None else _pseudo_apps()).items():
        if Path(root).is_dir():
            out[name] = _read_only(scan(Path(root), name))
    return out


def _cache_key(registry, pseudo: dict[str, Path] | None) -> tuple:
    apps = tuple((n, str(registry.path(n))) for n in registry.names())
    extra = tuple(sorted((n, str(p))
                         for n, p in (pseudo if pseudo is not None
                                       else _pseudo_apps()).items()))
    return apps, extra


def scan_all_cached(registry, pseudo: dict[str, Path] | None = None) -> dict[str, list[PlanItem]]:
    """The page's and the rail's scan, with a short TTL.

    The documents are cheap to read one by one but there are nine apps and a
    poll every few seconds. The cache is only an optimisation: the Refresh
    action invalidates it, and every toggle does too.
    """
    global _CACHE
    key = _cache_key(registry, pseudo)
    now = time.monotonic()
    with _CACHE_LOCK:
        if _CACHE is not None and _CACHE[0] == key and _CACHE[1] > now:
            return _CACHE[2]
    data = scan_all(registry, pseudo)
    with _CACHE_LOCK:
        _CACHE = (key, now + CACHE_TTL_SECONDS, data)
    return data


def invalidate_cache() -> None:
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = None


def mark_done(repo_root: Path, item_id: str, items: Iterable[PlanItem],
              done: bool) -> bool:
    """Persist one manual mark (checklist, plan dismissal, handover dismissal).

    Returns False when the item is not in the scan, so a stale id is a 404 at
    the route rather than a silent success.
    """
    target = next((it for it in items if it.id == item_id), None)
    if target is None:
        return False
    with _STATE_LOCK:
        state = _load_state(target.repo)
        state["items"][item_id] = bool(done)
        _save_state(target.repo, state)
    invalidate_cache()
    return True
