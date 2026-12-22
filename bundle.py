"""The run bundle: the load-bearing interface (spec, "The load-bearing
interface").

roamer, probe and a human capture hook all emit this shape so that everything
downstream is uniform. A bundle produced by a human and a bundle produced by a
machine must be indistinguishable to every reader -- that claim is what makes
"you play with the app and the report is already written" true, and it is
pinned by an explicit test.

Layout:

    <root>/meta.json      BundleMeta
    <root>/shots/NNNN-*.png
    <root>/notes.json     optional: shot filename -> one sentence observed
    <root>/keys.ndjson    one JSON object per line: t, keyCode, repeatCount, route
    <root>/route-map.json {"routes": [...]}
    <root>/logcat.txt     may be empty, must exist

A key event's `route` is APPROXIMATE key-to-screen attribution, and the
semantic differs by producer. It is recorded here, once, so both producers
are read the same way:

* the roamer (source "roamer") attributes each key to the screen reached
  after the press;
* a getevent capture (capture.add_getevent, `assemble`) attributes every key
  to the route of the most recent screenshot at that moment.

In both cases `route` names a screen in this bundle's own name space
(route-map.json) -- never a claimed nav route. A reader must not compare one
producer's key attributions against the other's as if they meant the same
thing, and neither is more than approximate.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import appstate

SCHEMA = 1
SOURCES = ("roamer", "probe", "human")

_NAME_RE = re.compile(r"^\s*(\d+)\s*[-_]?\s*(.*?)\.png$", re.IGNORECASE)


class BundleError(ValueError):
    """A bundle artifact is present but wrong. Always names the file/record."""


@dataclass(frozen=True)
class KeyEvent:
    t: float
    keyCode: int
    repeatCount: int
    route: str   # approximate screen attribution; the semantic differs by
                 # producer -- see the module docstring


@dataclass(frozen=True)
class Shot:
    index: int
    name: str
    route: str
    mode: str = ""


@dataclass(frozen=True)
class BundleMeta:
    app: str
    build_sha: str
    device: str
    source: str
    started: str
    duration_s: float
    schema: int
    modes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunBundle:
    root: Path
    meta: BundleMeta
    shots: tuple[Shot, ...]
    keys: tuple[KeyEvent, ...]
    routes: tuple[str, ...]
    logcat: Path
    # Per-shot observations, shot filename -> one sentence. Absent means no
    # observations; producers that do not observe (roamer, human) write none.
    notes: dict[str, str] = field(default_factory=dict)


def shot_id(run_id: str, shot: Shot) -> str:
    return f"{run_id}:{shot.index:04d}{shot.mode}"


def _parse_shot_name(name: str) -> int:
    m = _NAME_RE.match(name)
    if not m:
        raise BundleError(f"shots/{name}: filename is not NNNN-label.png")
    return int(m.group(1))


def _parse_shot_mode(name: str) -> str:
    m = _NAME_RE.match(name)
    if not m:
        return ""
    label = m.group(2)
    if label.endswith("-light"):
        return "light"
    if label.endswith("-dark"):
        return "dark"
    return ""


def _read_json_strict(path: Path, want: type | None = None):
    """appstate.read_json, but a present-but-broken artifact raises BundleError.

    appstate.read_json raises bare ValueError; bundle readers must surface
    BundleError so callers can name the record. BundleError subclasses
    ValueError, so this only narrows, never widens.
    """
    try:
        return appstate.read_json(path, None, want=want)
    except ValueError as exc:
        raise BundleError(str(exc)) from exc


def read_bundle_meta(root: Path) -> BundleMeta:
    """Read and validate only `meta.json`.

    Bundle selection (newest run for an app) needs just the app and start
    time. Parsing the whole bundle for every run on every poll made that scan
    dominate the server's idle CPU; this keeps the same validation while
    leaving screenshots, routes, keys and logcat untouched.
    """
    root = Path(root)
    meta_path = root / "meta.json"
    raw = _read_json_strict(meta_path, want=dict)
    if raw is None:
        raise BundleError(f"{meta_path}: missing")
    for field in ("app", "build_sha", "device", "source", "started", "duration_s", "schema"):
        if field not in raw:
            raise BundleError(f"{meta_path}: missing field {field!r}")
    if raw["source"] not in SOURCES:
        raise BundleError(
            f"{meta_path}: source must be one of {SOURCES}, found {raw['source']!r}"
        )
    try:
        schema_val = int(raw["schema"])
    except (ValueError, TypeError):
        raise BundleError(f"{meta_path}: 'schema' is not an integer: {raw['schema']!r}")
    if schema_val != SCHEMA:
        raise BundleError(
            f"{meta_path}: schema {raw['schema']} is not supported (expected {SCHEMA})"
        )
    try:
        duration_val = float(raw["duration_s"])
    except (ValueError, TypeError):
        raise BundleError(f"{meta_path}: 'duration_s' is not a number: {raw['duration_s']!r}")
    modes_raw = raw.get("modes", [])
    if not isinstance(modes_raw, list):
        raise BundleError(f"{meta_path}: 'modes' must be a list")
    modes_val = tuple()
    for m in modes_raw:
        if not isinstance(m, str):
            raise BundleError(f"{meta_path}: 'modes' entries must be strings")
        modes_val = modes_val + (str(m),)
    return BundleMeta(
        app=str(raw["app"]),
        build_sha=str(raw["build_sha"]),
        device=str(raw["device"]),
        source=str(raw["source"]),
        started=str(raw["started"]),
        duration_s=duration_val,
        schema=schema_val,
        modes=modes_val,
    )


def read_bundle(root: Path) -> RunBundle:
    root = Path(root)
    meta = read_bundle_meta(root)

    routes_raw = _read_json_strict(root / "route-map.json", want=dict)
    if routes_raw is None or "routes" not in routes_raw:
        raise BundleError(f"{root / 'route-map.json'}: missing or has no 'routes'")
    routes = tuple(str(r) for r in routes_raw["routes"])
    if not routes:
        raise BundleError(f"{root / 'route-map.json'}: 'routes' is empty")
    route_set = set(routes)

    shots_dir = root / "shots"
    if not shots_dir.is_dir():
        raise BundleError(f"{shots_dir}: missing")
    # Filter to .png BEFORE sorting: shots/routes.json lives in this directory
    # and the sort key parses NNNN-label.png, so sorting the raw listing raises
    # on the sidecar. The round-trip test catches this.
    pngs = [p for p in shots_dir.iterdir() if p.suffix.lower() == ".png"]
    shots: list[Shot] = []
    def _sort_key(path):
        return (_parse_shot_name(path.name),
                0 if _parse_shot_mode(path.name) == "light" else
                1 if _parse_shot_mode(path.name) == "" else 2,
                path.name)
    for path in sorted(pngs, key=_sort_key):
        index = _parse_shot_name(path.name)
        mode = _parse_shot_mode(path.name)
        if path.stat().st_size == 0:
            raise BundleError(f"shots/{path.name}: file is empty")
        shots.append(Shot(index=index, name=path.name, route="", mode=mode))
    if not shots:
        raise BundleError(f"{shots_dir}: no screenshots")
    # Duplicate indices are allowed only across light/dark pairs, which
    # share an index but have different modes. Same index within the same mode
    # would still collide at shot_id, silently overwriting decisions.
    seen: dict[tuple[int, str], str] = {}
    for s in shots:
        key = (s.index, s.mode)
        if key in seen:
            raise BundleError(
                f"{shots_dir}: duplicate index {s.index:04d} in "
                f"{seen[key]} and {s.name}"
            )
        seen[key] = s.name

    # routes for shots are read from a sidecar the assembler writes, so that a
    # human and a roamer bundle carry the same information.
    shot_routes_raw = _read_json_strict(shots_dir / "routes.json", want=dict)
    if shot_routes_raw is None:
        raise BundleError(f"{shots_dir / 'routes.json'}: missing")
    shot_routes = shot_routes_raw.get("shots")
    if not isinstance(shot_routes, dict):
        raise BundleError(f"{shots_dir / 'routes.json'}: expected an object of name -> route")
    for name in sorted(shot_routes):
        if not (shots_dir / name).is_file():
            raise BundleError(f"shots/{name}: recorded in routes.json but missing")
    shots = [
        Shot(index=s.index, name=s.name, route=str(shot_routes.get(s.name, "")),
             mode=s.mode)
        for s in shots
    ]
    for s in shots:
        if not s.route:
            raise BundleError(f"shots/routes.json: no route recorded for {s.name}")
        if s.route not in route_set:
            raise BundleError(f"shots/routes.json: {s.name} route {s.route!r} not in route-map")

    keys_path = root / "keys.ndjson"
    keys: list[KeyEvent] = []
    if keys_path.is_file():
        for n, line in enumerate(keys_path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError as exc:
                raise BundleError(f"keys.ndjson line {n}: unparseable ({exc})") from exc
            try:
                ev = KeyEvent(
                    t=float(d["t"]),
                    keyCode=int(d["keyCode"]),
                    repeatCount=int(d["repeatCount"]),
                    route=str(d["route"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise BundleError(f"keys.ndjson line {n}: bad record ({exc})") from exc
            if ev.route not in route_set:
                raise BundleError(f"keys.ndjson line {n}: route {ev.route!r} not in route-map")
            keys.append(ev)
    for a, b in zip(keys, keys[1:]):
        if b.t < a.t:
            raise BundleError(f"keys.ndjson: timestamps decrease at t={b.t}")

    logcat = root / "logcat.txt"
    if not logcat.is_file():
        raise BundleError(f"{logcat}: missing")

    # Optional per-shot observations. Absent means the producer observed
    # nothing -- not that the file was dropped on the way here. A present
    # non-string value is a broken observation: coercing it would put
    # "123" on screen as though the agent had written a sentence.
    notes_raw = _read_json_strict(root / "notes.json", want=dict)
    notes: dict[str, str] = {}
    for name, note in (notes_raw or {}).items():
        if not isinstance(note, str):
            raise BundleError(
                f"{root / 'notes.json'}: note for {name!r} must be a string, "
                f"found {type(note).__name__}")
        notes[name] = note

    return RunBundle(
        root=root, meta=meta, shots=tuple(shots), keys=tuple(keys),
        routes=routes, logcat=logcat, notes=notes,
    )


def write_bundle(
    root: Path,
    meta: dict,
    shots: list[tuple[str, bytes, str]],
    keys: list[dict],
    routes: list[str],
    logcat: bytes,
    notes: dict[str, str] | None = None,
) -> Path:
    """Assemble a bundle from already-collected artifacts.

    `notes` maps a shot filename to one sentence; a key that names no shot in
    this bundle is refused before anything is written.
    """
    root = Path(root)
    if notes is not None:
        names = {name for name, _bytes, _route in shots}
        unknown = [name for name in notes if name not in names]
        if unknown:
            raise ValueError(
                f"notes: note for unknown shot(s) {unknown}: no such shot in "
                f"this bundle")
        for name, note in notes.items():
            if not isinstance(note, str):
                raise ValueError(
                    f"notes: note for {name!r} must be a string, found "
                    f"{type(note).__name__}")
    (root / "shots").mkdir(parents=True, exist_ok=True)
    appstate.write_json(root / "meta.json", dict(meta))
    appstate.write_json(root / "route-map.json", {"routes": list(routes)})
    appstate.write_json(
        root / "shots" / "routes.json",
        {"shots": {name: route for name, _bytes, route in shots}},
    )
    for name, data, _route in shots:
        (root / "shots" / name).write_bytes(data)
    with (root / "keys.ndjson").open("w", encoding="utf-8") as fh:
        for k in keys:
            fh.write(json.dumps(k, sort_keys=True) + "\n")
    if notes is not None:
        appstate.write_json(root / "notes.json", dict(notes))
    (root / "logcat.txt").write_bytes(logcat)
    return root
