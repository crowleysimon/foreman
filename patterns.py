"""Cross-app pattern propagation and permanent per-app denial learning.

When a contract-governed fix lands in one app, Foreman records a durable
`Pattern` under `patterns/` and proposes the same improvement (`source="propagation"`)
in every non-denied sibling app. Denials are permanent per `(pattern, app)` pair
unless explicitly cleared (`clear_denial`), and a pattern auto-retires once all
sibling apps have denied it.
"""
from __future__ import annotations

import dataclasses
import re
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import appstate
import proposals

PATTERNS_DIR: Path = appstate.FOREMAN_ROOT / "patterns"
_LOCK = threading.Lock()
_SAFE_KEY = re.compile(r"^[A-Za-z0-9._-]+$")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def derive_key(rule_id: str, title: str) -> str:
    """Stable slug derived from `rule_id` (if present) or `title`."""
    raw = (rule_id or "").strip() or (title or "").strip()
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")[:60]
    return slug or "pattern"


@dataclass(frozen=True)
class Pattern:
    key: str
    title: str
    why: str
    suggested_change: str
    contract_clause: str
    source_app: str
    source_commit: str
    first_seen: str
    denials: dict[str, str] = dataclasses.field(default_factory=dict)
    retired: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "denials", dict(self.denials or {}))


def _path(key: str) -> Path:
    if not key or not _SAFE_KEY.match(key):
        raise ValueError(f"invalid pattern key: {key!r}")
    return PATTERNS_DIR / f"{key}.json"


def save(pattern: Pattern) -> None:
    appstate.write_json(_path(pattern.key), dataclasses.asdict(pattern))


def load(key: str) -> Pattern:
    p = _path(key)
    raw = appstate.read_json(p, None, want=dict)
    if raw is None:
        raise ValueError(f"{p}: no such pattern")
    raw.setdefault("denials", {})
    raw.setdefault("retired", False)
    try:
        return Pattern(**raw)
    except TypeError as exc:
        raise ValueError(f"{p}: malformed pattern ({exc})") from exc


def list_patterns() -> list[str]:
    if not PATTERNS_DIR.is_dir():
        return []
    return sorted(p.stem for p in PATTERNS_DIR.glob("[!.]*.json"))


def load_all() -> tuple[list[Pattern], list[str]]:
    good: list[Pattern] = []
    bad: list[str] = []
    for key in list_patterns():
        try:
            good.append(load(key))
        except (ValueError, OSError):
            bad.append(key)
    good.sort(key=lambda pat: (pat.retired, pat.first_seen or "", pat.key))
    return good, bad


def is_retired(key: str) -> bool:
    return load(key).retired


def retire(key: str) -> Pattern:
    with _LOCK:
        pat = load(key)
        out = replace(pat, retired=True)
        save(out)
        return out


def deny(key: str, app: str, reason: str, *, total_siblings: int = 0) -> Pattern:
    """Record a permanent denial for `(key, app)`; auto-retire if all siblings denied."""
    with _LOCK:
        pat = load(key)
        denials = dict(pat.denials)
        denials[app] = (reason or "denied").strip()[:300]
        retired = pat.retired or (total_siblings > 0 and len(denials) >= total_siblings)
        out = replace(pat, denials=denials, retired=retired)
        save(out)
        return out


def clear_denial(key: str, app: str) -> Pattern:
    """Clear one app's denial and un-retire so propagation can re-propose."""
    with _LOCK:
        pat = load(key)
        denials = dict(pat.denials)
        denials.pop(app, None)
        out = replace(pat, denials=denials, retired=False)
        save(out)
        return out


def get_or_create(pattern: Pattern) -> Pattern:
    """Atomically return an existing pattern by key, or save and return `pattern`."""
    with _LOCK:
        try:
            return load(pattern.key)
        except ValueError:
            save(pattern)
            return pattern


def propagate(pattern: Pattern, target_apps: Sequence[str], *, reopen: bool = False) -> list[str]:
    """Create deduped `source="propagation"` proposals in every non-denied sibling app."""
    if pattern.retired:
        return []
    created: list[str] = []
    for app in target_apps:
        if not app or app == pattern.source_app:
            continue
        if app in pattern.denials:
            continue
        if proposals.create_propagation(pattern, app, reopen=reopen):
            created.append(app)
    return created
