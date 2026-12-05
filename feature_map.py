"""Per-app Feature Map generator and loader.

Provides a shared, user-facing vocabulary of each app's activities, screens,
routes, and hardware keybindings so planners (`factory.py`), visual reviewers
(`critique.py`), and emulator walkers (`emu_gate.py`) do not waste tokens
rediscovering navigation or inventing inconsistent names.

Resolution order:
1. Curated `FEATURE_MAP.md` or `docs/feature-map.md` inside the target app repo.
2. Deterministic static extraction from `AndroidManifest.xml`, `*Screen.kt` /
   `@Composable` screens, `KeyEvent`/`Key.*` handlers, and `PLAN.md`, cached
   under Foreman's `feature_maps/<repo>.md` (never dirtying target repos).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import appstate

FEATURE_MAPS_DIR: Path = appstate.FOREMAN_ROOT / "feature_maps"

_SCREEN_FUN_RE = re.compile(
    r"@Composable\s+(?:(?:private|internal|public)\s+)*fun\s+([A-Z]\w*(?:Screen|Dialog|Sheet|Overlay|Panel|Tab|View))\s*\(",
    re.MULTILINE,
)
_KEYCODE_RE = re.compile(
    r"\b(?:KeyEvent\.KEYCODE_([A-Z0-9_]+)|Key\.([A-Z][A-Za-z0-9]+))\b"
)
_ANDROID_NS = "{http://schemas.android.com/apk/res/android}"


def _extract_activities(repo_path: Path) -> list[str]:
    manifest = repo_path / "app" / "src" / "main" / "AndroidManifest.xml"
    if not manifest.is_file():
        return []
    try:
        root = ET.fromstring(manifest.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ET.ParseError):
        return []
    out: list[str] = []
    for act in root.findall(".//activity"):
        name = act.attrib.get(f"{_ANDROID_NS}name") or act.attrib.get("android:name") or ""
        if name and name not in out:
            out.append(name)
    return out


def _extract_screens_and_keys(repo_path: Path) -> tuple[list[tuple[str, str]], list[str]]:
    src_root = repo_path / "app" / "src" / "main"
    if not src_root.is_dir():
        return [], []
    screens: list[tuple[str, str]] = []
    seen_screens: set[str] = set()
    keys: set[str] = set()

    for kt in sorted(src_root.rglob("*.kt")):
        try:
            text = kt.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(kt.relative_to(repo_path))
        for m in _SCREEN_FUN_RE.finditer(text):
            name = m.group(1)
            if name not in seen_screens:
                seen_screens.add(name)
                screens.append((name, rel))
        for km in _KEYCODE_RE.finditer(text):
            k = km.group(1) or km.group(2)
            if k:
                keys.add(k)
    return screens, sorted(keys)


def _extract_plan_headings(repo_path: Path) -> list[str]:
    plan = repo_path / "PLAN.md"
    if not plan.is_file():
        return []
    try:
        lines = plan.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("## ") or s.startswith("### "):
            out.append(s.lstrip("#").strip())
            if len(out) >= 12:
                break
    return out


def generate(repo: str, repo_path: Path, *, write_cache: bool = True) -> str:
    """Deterministically generate a concise Markdown feature map for `repo`."""
    root = Path(repo_path)
    activities = _extract_activities(root)
    screens, keys = _extract_screens_and_keys(root)
    headings = _extract_plan_headings(root)

    lines = [f"# {repo} Feature Map (auto-extracted)", ""]
    if activities:
        lines.append("## Entry Activities")
        for a in activities[:10]:
            lines.append(f"- `{a}`")
        lines.append("")
    if screens:
        lines.append("## Screens & Overlays")
        for name, rel in screens[:30]:
            lines.append(f"- `{name}` (`{rel}`)")
        lines.append("")
    if keys:
        lines.append("## Hardware Keys Referenced")
        lines.append("- " + ", ".join(f"`{k}`" for k in keys[:30]))
        lines.append("")
    if headings:
        lines.append("## Plan Outline")
        for h in headings:
            lines.append(f"- {h}")
        lines.append("")

    md = "\n".join(lines).strip() + "\n"
    if write_cache and (activities or screens or keys or headings):
        try:
            FEATURE_MAPS_DIR.mkdir(parents=True, exist_ok=True)
            (FEATURE_MAPS_DIR / f"{repo}.md").write_text(md, encoding="utf-8")
        except OSError:
            pass
    return md


def context_for(repo: str, repo_path: Path, *, max_chars: int = 2400) -> str:
    """Return a concise feature map snippet for prompts (curated or auto-extracted)."""
    root = Path(repo_path)
    for rel in ("FEATURE_MAP.md", "docs/feature-map.md"):
        curated = root / rel
        if curated.is_file():
            try:
                text = curated.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text[:max_chars]
            except OSError:
                pass
    if not root.is_dir():
        return ""
    text = generate(repo, root, write_cache=True).strip()
    # Skip empty boilerplate if the repo has no recognizable Android sources yet
    if text.count("\n") <= 1:
        return ""
    return text[:max_chars]
