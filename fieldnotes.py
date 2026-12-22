"""Post-land Field Notes store and handset-sync watermark calculation.

Each landed branch writes one scannable `FieldNote` under `field_notes/` so the
operator can sync their physical handset (`Done working`) and immediately see
what shipped and what to verify on hardware.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

import appstate
import install
import store

FIELD_NOTES_DIR: Path = appstate.data_path("field_notes")


def _stamp() -> str:
    return store.utc_stamp()


def _note_path(nid: str) -> Path:
    return _STORE.path(nid)


def _sync_path() -> Path:
    return FIELD_NOTES_DIR / "_sync.json"


@dataclass(frozen=True)
class FieldNote:
    id: str
    repo: str
    base: str
    pre_sha: str
    post_sha: str
    commits: tuple[dict, ...]
    headline: str
    what_changed: str
    look_for_on_device: tuple[str, ...]
    decisions: tuple[dict, ...]
    bundle_id: str
    landed_at: str
    undone_sha: str = ""
    undone_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "commits", tuple(self.commits or ()))
        object.__setattr__(self, "look_for_on_device", tuple(str(x) for x in (self.look_for_on_device or ())))
        object.__setattr__(self, "decisions", tuple(self.decisions or ()))


def _prepare_note(raw: dict, _path: Path) -> dict:
    raw.setdefault("undone_sha", "")
    raw.setdefault("undone_at", "")
    raw.setdefault("decisions", [])
    raw.setdefault("bundle_id", "")
    return raw


_STORE = store.JsonDirStore(
    lambda: FIELD_NOTES_DIR,
    FieldNote,
    label="field note",
    skip_prefixes=("_",),
    reverse=True,
    prepare=_prepare_note,
    sort_key=lambda n: (n.landed_at or "", n.id or ""),
    sort_reverse=True,
)


def save(note: FieldNote) -> None:
    _STORE.save(note)


def load(nid: str) -> FieldNote:
    rec = _STORE.load(nid)
    assert rec is not None
    return rec


def list_ids() -> list[str]:
    return _STORE.list_ids()


def load_all() -> tuple[list[FieldNote], list[str]]:
    return _STORE.load_all()


def _watermarks() -> dict[str, str]:
    raw = appstate.read_json(_sync_path(), {}, want=dict)
    return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _latest_release_install_at(repo: str) -> str:
    if not install.INSTALLS_DIR.is_dir():
        return ""
    best = ""
    for p in install.INSTALLS_DIR.glob("[!.]*.json"):
        try:
            job = install.load(p.stem)
        except (ValueError, OSError):
            continue
        if job.status not in ("passed", "failed") or not job.finished:
            continue
        if any(e.app == repo and e.action == "install-release" and e.result == "ok" for e in job.entries):
            if job.finished > best:
                best = job.finished
    return best


def last_synced_at(repo: str) -> str:
    """Newest handset sync timestamp for `repo` across `_sync.json` and `Done working`."""
    wm = _watermarks().get(repo, "")
    inst = _latest_release_install_at(repo)
    return max(wm, inst)


def mark_synced(
    repo: str | None = None,
    at: str | None = None,
    *,
    all_repos: bool = False,
    repos: Sequence[str] = (),
) -> dict[str, str]:
    stamp = at or _stamp()
    wm = _watermarks()
    if all_repos:
        names = set(repos) | {n.repo for n in load_all()[0]}
        for name in sorted(names):
            wm[name] = stamp
    elif repo:
        wm[repo] = stamp
    else:
        raise ValueError("mark_synced requires repo or all_repos=True")
    appstate.write_json(_sync_path(), wm)
    return wm


def partition_notes() -> tuple[list[FieldNote], list[FieldNote]]:
    """Return `(unsynced, history)` ordered newest-first."""
    notes, _ = load_all()
    synced_cache: dict[str, str] = {}
    unsynced: list[FieldNote] = []
    history: list[FieldNote] = []
    for n in notes:
        if n.repo not in synced_cache:
            synced_cache[n.repo] = last_synced_at(n.repo)
        cutoff = synced_cache[n.repo]
        if not n.undone_sha and n.landed_at > cutoff:
            unsynced.append(n)
        else:
            history.append(n)
    return unsynced, history


def mark_undone(nid: str, revert_sha: str, undone_at: str | None = None) -> FieldNote | None:
    try:
        n = load(nid)
    except ValueError:
        return None
    updated = replace(n, undone_sha=revert_sha, undone_at=undone_at or _stamp())
    save(updated)
    return updated


def fallback_note(
    landing_id: str,
    repo: str,
    base: str,
    pre_sha: str,
    post_sha: str,
    commits: Sequence[dict],
    landed_at: str | None = None,
) -> FieldNote:
    subjects = [str(c.get("subject", "")).strip() for c in commits if str(c.get("subject", "")).strip()]
    headline = subjects[0] if subjects else f"{repo} manual landing"
    what = "; ".join(subjects[:3]) if subjects else f"Merged {repo} work branch into {base}."
    checks = tuple(subjects[:3]) if subjects else (f"Launch {repo} on handset and verify core flow",)
    return FieldNote(
        id=landing_id,
        repo=repo,
        base=base,
        pre_sha=pre_sha,
        post_sha=post_sha,
        commits=tuple(commits),
        headline=headline,
        what_changed=what,
        look_for_on_device=checks,
        decisions=(),
        bundle_id="",
        landed_at=landed_at or _stamp(),
    )
