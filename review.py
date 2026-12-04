"""The review session: pure triage model, no IO, no HTTP.

Keeping this out of the server is deliberate. The ordering rule ("what changed
first"), the cursor, and the apply-then-replace behaviour are the parts a
reviewer will want to argue with, and they are testable here without a browser.
"""
from __future__ import annotations

from dataclasses import dataclass

from bundle import RunBundle, Shot, shot_id
from decisions import Decision, DecisionStore, make_decision
from diff import BundleDiff


@dataclass(frozen=True)
class ReviewItem:
    shot: Shot
    shot_id: str
    changed: bool
    removed: bool
    decision: Decision | None


class ReviewSession:
    def __init__(
        self,
        run_id: str,
        bundle: RunBundle,
        diff: BundleDiff,
        store: DecisionStore,
        prev_bundle: RunBundle | None = None,
    ):
        self.run_id = run_id
        self.bundle = bundle
        self.diff = diff
        self.store = store
        self.prev_bundle = prev_bundle
        self._pos = 0
        # changed_ids must exclude removed shots: an index that only appears
        # in diff.removed belongs to the previous bundle and must not cause
        # an unrelated current-bundle shot at the same index to be flagged.
        changed_ids = {s.index for s in diff.added + diff.changed}
        # A probe's observations are the evidence it exists to produce. Two
        # probes of one app share the single `Probe` route, so when the count
        # and labels match the diff marks nothing changed -- and the notes
        # would then be hidden behind "show unchanged". Any shot carrying an
        # observation is an attention item by definition.
        changed_ids |= {s.index for s in bundle.shots if bundle.notes.get(s.name)}
        self._ordered: list[tuple[Shot, bool, bool]] = [
            (s, s.index in changed_ids, False) for s in bundle.shots
        ]
        # Removed shots from the previous bundle, each marked removed=True.
        for s in diff.removed:
            self._ordered.append((s, False, True))
        # Sort: changed first, then removed, then unchanged; within each by index.
        def _sort_key(pair: tuple[Shot, bool, bool]) -> tuple[int, int]:
            _shot, changed, removed = pair
            # changed=0 (highest priority), removed=1, unchanged=2
            bucket = 0 if changed else (1 if removed else 2)
            return (bucket, _shot.index)
        self._ordered.sort(key=_sort_key)

    def items(self, show_unchanged: bool = False) -> tuple[ReviewItem, ...]:
        out = []
        for shot, changed, removed in self._ordered:
            if not show_unchanged and not changed and not removed:
                continue
            out.append(ReviewItem(
                shot=shot,
                shot_id=shot_id(self.run_id, shot),
                changed=changed,
                removed=removed,
                decision=self.store.for_shot(shot_id(self.run_id, shot)),
            ))
        return tuple(out)

    def current(self, show_unchanged: bool = False) -> ReviewItem | None:
        items = self.items(show_unchanged)
        if not items:
            return None
        return items[min(self._pos, len(items) - 1)]

    def advance(self, show_unchanged: bool = False) -> None:
        items = self.items(show_unchanged)
        if self._pos < len(items) - 1:
            self._pos += 1

    def retreat(self, show_unchanged: bool = False) -> None:
        if self._pos > 0:
            self._pos -= 1

    def apply(self, kind: str, note: str, at: str = "", show_unchanged: bool = False) -> Decision:
        """Record a decision for the current shot.

        ``at`` defaults to the empty string because the brief's own
        test_re_deciding_an_item_replaces_the_decision omits it.
        Timestamp format validation is deliberately left to a later task.
        """
        item = self.current(show_unchanged)
        if item is None:
            raise ValueError("review session has nothing on screen")
        d = make_decision(
            shot_id=item.shot_id,
            run_id=self.run_id,
            app=self.bundle.meta.app,
            route=item.shot.route,
            kind=kind,
            note=note,
            at=at,
        )
        self.store.put(d)
        return d

    def progress(self, show_unchanged: bool = False) -> tuple[int, int]:
        items = self.items(show_unchanged)
        done = sum(1 for i in items if i.decision is not None)
        return done, len(items)
