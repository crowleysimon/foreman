"""The seam between foreman and sweep.

foreman writes sweep's findings and queues. It does so through sweep's own
functions, never by hand, so the two tools can never disagree about format --
merge_queue's three rules for a wrong merge all fail silently at exit 0, and a
second implementation of them is a bug factory.

This is the ONLY place in foreman that knows where sweep lives or what is
imported from it.

Note the module name: foreman's own state module is `appstate`, deliberately
not `state`. If it were `state`, adding sweep's directory to sys.path would
make `import state` ambiguous and one of the two tools would silently read the
other's paths.  The rename is the real fix; appending (rather than prepending)
sweep's directory is best-effort defence.  test_no_module_name_collisions
prevents any future name collision from being introduced.
"""
from __future__ import annotations

import sys
from pathlib import Path

FOREMAN_ROOT = Path(__file__).resolve().parent
SWEEP_DIR = next(
    (p / "sweep" for p in FOREMAN_ROOT.parents if (p / "sweep" / "workqueue.py").is_file()),
    FOREMAN_ROOT.parent / "sweep",
)
SWEEP_FALLBACK_DIR = FOREMAN_ROOT / "_sweep_fallback"
HAS_SWEEP = (SWEEP_DIR / "workqueue.py").is_file()

_TARGET_DIR = SWEEP_DIR if HAS_SWEEP else SWEEP_FALLBACK_DIR
if str(_TARGET_DIR) not in sys.path:
    # Appended, never prepended: foreman's own modules keep resolving first,
    # so `import appstate` and any future `import <foreman-module>` cannot be
    # shadowed by a sweep module of the same name.
    sys.path.append(str(_TARGET_DIR))

from findings import (  # noqa: E402
    SEVERITIES,
    Evidence,
    Finding,
    dedupe,
    finding_from_dict,
    finding_to_dict,
    load_findings,
    save_findings,
    sort_by_severity,
)
from manifest import route_to_composable  # noqa: E402
from state import RepoLock  # noqa: E402
from workqueue import (  # noqa: E402
    STATUSES,
    TERMINAL,
    Task,
    advance,
    build_queue,
    load_queue,
    merge_queue,
    next_task,
    save_queue,
)

__all__ = [
    "SWEEP_DIR", "SEVERITIES", "Evidence", "Finding", "dedupe",
    "finding_from_dict", "finding_to_dict", "load_findings", "save_findings",
    "sort_by_severity", "RepoLock", "STATUSES", "TERMINAL", "Task",
    "advance", "build_queue", "load_queue", "merge_queue", "next_task",
    "save_queue", "route_to_composable",
]
