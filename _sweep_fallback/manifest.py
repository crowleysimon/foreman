"""Standalone Kotlin nav route reader used when sibling `../sweep` is not present."""
from __future__ import annotations

import re
from pathlib import Path

MAIN_SOURCES = "app/src/main/java/**/*.kt"
_ROUTE_BRANCH_RE = re.compile(r"(?<![\w.])Screen\.(\w+)\s*->")
_CALL_RE = re.compile(r"(?<![\w.])(?:[\w]+\.)*?([A-Z]\w*)\s*\(")
_CONDITIONAL_RE = re.compile(r"(?<![\w.])(?:if|when|else)\s*[({]")
_COMPOSABLE_DECL_RE = re.compile(r"@Composable[\s\S]{0,400}?\bfun\s+(\w+)\s*\(")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def composable_files(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(Path(root).glob(MAIN_SOURCES)):
        text = _read(path)
        for name in _COMPOSABLE_DECL_RE.findall(text):
            out.setdefault(name, path.relative_to(root).as_posix())
    return out


def route_to_composable(root: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    """Map `Screen.<Route> ->` branches to their `@Composable` function names."""
    comps = composable_files(root)
    resolved: dict[str, str] = {}
    unresolved: list[str] = []
    for path in sorted(Path(root).glob(MAIN_SOURCES)):
        text = _read(path)
        for match in _ROUTE_BRANCH_RE.finditer(text):
            route = match.group(1)
            body = text[match.end(): match.end() + 600]
            nxt = _ROUTE_BRANCH_RE.search(body)
            if nxt is not None:
                body = body[: nxt.start()]
            if _CONDITIONAL_RE.search(body):
                unresolved.append(route)
                continue
            called = [c for c in _CALL_RE.findall(body) if c in comps]
            if called:
                resolved.setdefault(route, called[0])
            else:
                unresolved.append(route)
    return resolved, tuple(sorted(set(unresolved) - set(resolved)))
