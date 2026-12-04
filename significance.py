"""Pre-land significance guard: hold branches that cross autonomous boundaries.

Pure diff & path inspection. Room/DataStore schema changes and migrations are
deliberately allowed to auto-land; Android manifest permissions, Gradle/TOML
dependency or repository edits, and paths outside the app repo hold for human
approval.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Sequence

_MANIFEST_PERMISSION_RE = re.compile(r"<\s*(?:uses-permission|permission)\b")
_XML_INLINE_COMMENT_RE = re.compile(r"<!--.*?-->")
_GRADLE_DEP_OR_REPO_RE = re.compile(
    r"\b(?:"
    r"implementation|api|compileOnly|runtimeOnly|"
    r"testImplementation|androidTestImplementation|debugImplementation|"
    r"ksp|kapt|annotationProcessor|"
    r"maven|ivy|google|mavenCentral|gradlePluginPortal|includeBuild"
    r")\s*(?:\(|\{)"
    r"|\balias\s*\(\s*libs\.plugins\b"
    r"|\bid\s*\(\s*[\"']"
)


def _is_escaping_or_family_path(raw: str) -> bool:
    p = raw.strip()
    if not p:
        return False
    if p.startswith("/"):
        return True
    parts = PurePosixPath(p).parts
    if ".." in parts:
        return True
    if parts and parts[0] == "family":
        return True
    return False


def _changed_lines_by_file(diff_text: str) -> dict[str, list[str]]:
    by_file: dict[str, list[str]] = {}
    current: str | None = None
    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            current = None
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current = None
            else:
                current = target[2:] if target.startswith("b/") else target
                by_file.setdefault(current, [])
            continue
        if line.startswith("--- ") or line.startswith("@@"):
            continue
        if current is not None and (line.startswith("+") or line.startswith("-")):
            by_file[current].append(line[1:])
    return by_file


def check_diff(diff_text: str, files_changed: Sequence[str]) -> tuple[str, ...]:
    """Return human-readable hold reasons when the diff crosses autonomous scope."""
    reasons: list[str] = []
    seen: set[str] = set()

    def add(reason: str) -> None:
        if reason not in seen:
            seen.add(reason)
            reasons.append(reason)

    by_file = _changed_lines_by_file(diff_text)
    all_paths = list(files_changed or ()) + [p for p in by_file if p not in (files_changed or ())]

    for path in all_paths:
        if _is_escaping_or_family_path(path):
            add(f"cross-repo path touched: {path}")

    for path, lines in by_file.items():
        name = PurePosixPath(path).name
        if name.endswith("AndroidManifest.xml"):
            for raw_line in lines:
                cleaned = _XML_INLINE_COMMENT_RE.sub("", raw_line).strip()
                if not cleaned or cleaned.startswith("<!--"):
                    continue
                if _MANIFEST_PERMISSION_RE.search(cleaned):
                    add(f"manifest permission changed in {path}")
                    break
        elif name.endswith(".versions.toml"):
            for raw_line in lines:
                cleaned = raw_line.split("#", 1)[0].strip()
                if not cleaned or (cleaned.startswith("[") and cleaned.endswith("]")):
                    continue
                add(f"build dependency catalog changed in {path}")
                break
        elif name in ("build.gradle.kts", "build.gradle", "settings.gradle.kts", "settings.gradle"):
            for raw_line in lines:
                cleaned = raw_line.split("//", 1)[0].strip()
                if not cleaned or cleaned.startswith("*"):
                    continue
                if _GRADLE_DEP_OR_REPO_RE.search(cleaned):
                    add(f"build dependency or repository changed in {path}")
                    break

    return tuple(reasons)


def needs_ungranted_permission_walk(files_changed: Sequence[str]) -> bool:
    """True when Tier 3 should launch ungranted first to test permission gates."""
    for raw in files_changed or ():
        name = PurePosixPath(raw).name
        if name.endswith("AndroidManifest.xml") or "permission" in name.lower():
            return True
    return False
