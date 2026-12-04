"""What changed between two runs, by route and shot identity -- never by pixels.

See the plan's design note: a screen showing a ticking clock screenshots
differently every run while nothing about it has changed. Comparing image
bytes would present a full re-review forever, which destroys the exit test
that Review is faster than doing it by hand.
"""
from __future__ import annotations

from dataclasses import dataclass

from bundle import RunBundle, Shot


@dataclass(frozen=True)
class BundleDiff:
    added: tuple[Shot, ...]
    removed: tuple[Shot, ...]
    changed: tuple[Shot, ...]
    unchanged: tuple[Shot, ...]

    def attention(self) -> tuple[Shot, ...]:
        """What Review presents first: capture order, new and moved only."""
        return tuple(sorted(self.added + self.removed + self.changed,
                            key=lambda s: s.index))


def diff_bundles(prev: RunBundle | None, cur: RunBundle) -> BundleDiff:
    if prev is None:
        return BundleDiff(
            added=tuple(cur.shots), removed=(), changed=(), unchanged=()
        )

    def by_route(b: RunBundle) -> dict[str, list[Shot]]:
        out: dict[str, list[Shot]] = {}
        for s in b.shots:
            out.setdefault(s.route, []).append(s)
        return out

    p, c = by_route(prev), by_route(cur)
    added, changed, unchanged = [], [], []
    for route, shots in c.items():
        if route not in p:
            added.extend(shots)
        elif len(p[route]) != len(shots) or [s.name for s in p[route]] != [s.name for s in shots]:
            # The route was reached a different number of times, or under
            # different filenames: the visit pattern moved.
            changed.append(shots[-1])
        else:
            unchanged.extend(shots)
    removed = [s for route, shots in p.items() if route not in c for s in shots]
    return BundleDiff(
        added=tuple(sorted(added, key=lambda s: s.index)),
        removed=tuple(sorted(removed, key=lambda s: s.index)),
        changed=tuple(sorted(changed, key=lambda s: s.index)),
        unchanged=tuple(sorted(unchanged, key=lambda s: s.index)),
    )
