"""Adaptive, live-UI-driven route-complete probe runner for Foreman.

Instead of blind fixed key scripts that drift when a screen behaves
unexpectedly (e.g., Back clearing microwave digits, Right stepping days
instead of tabs, or a system permission/chooser dialog intercepting input),
this module reads the live uiautomator XML tree after every action and
systematically explores:

1. Every tab in a TabStrip / HomeTabs bar (including `Up -> Tabs` when
   advertised by the HintBar).
2. Every numbered shortcut (`1`..`9`) in menus, lists, hubs, and settings.
3. Every HintBar-advertised hardware key (`*`, `#`, `Call`, `OK`, `↓`).
4. Safe inspection of destructive `ConfirmDialog`s (captures light+dark to
   verify Cancel-by-default, then backs out without confirming).

All device interaction goes through `walkctl.py` (keypad-only, deterministic
bundle layout, light+dark screenshots, XML dumps, and logcat).
"""
from __future__ import annotations

import argparse
import contextlib
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import appstate
import bundle
import emu_gate
import emulator
import probe
import registry
import roam
import walkctl

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_NUMBERED_RE = re.compile(r"^([1-9])[\.\s]+(.+)$")
_DESTRUCTIVE_RE = re.compile(
    r"\b(delete|clear all|reset|remove|discard|new game\?|erase|wipe|uninstall)\b",
    re.IGNORECASE,
)

# Max bounds for a single app probe so a run stays predictable.
DEFAULT_MAX_STATES = 60
DEFAULT_MAX_DEPTH = 5
DEFAULT_MAX_SECONDS = 300.0


@dataclass(frozen=True)
class ScreenState:
    pkg: str
    perm_dialog: bool
    is_dialog: bool
    is_destructive_dialog: bool
    header_title: str
    header_subtitle: str
    tabs: tuple[str, ...]
    selected_tab: str
    numbered_items: tuple[tuple[str, str], ...]
    hint_keys: tuple[str, ...]
    up_to_tabs: bool
    oob_count: int
    signature: str
    label: str
    all_texts: tuple[str, ...]


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "state").lower()).strip("-")[:36]
    return s or "state"


def parse_screen(xml_text: str, target_pkg: str) -> ScreenState:
    """Parse a uiautomator XML dump into a structured ScreenState."""
    end = xml_text.rfind("</hierarchy>")
    if end < 0:
        return ScreenState(
            pkg="", perm_dialog=False, is_dialog=False,
            is_destructive_dialog=False, header_title="", header_subtitle="",
            tabs=(), selected_tab="", numbered_items=(), hint_keys=(),
            up_to_tabs=False, oob_count=0, signature="unparseable",
            label="unparseable", all_texts=(),
        )
    try:
        root = ET.fromstring(xml_text[: end + len("</hierarchy>")])
    except ET.ParseError:
        return ScreenState(
            pkg="", perm_dialog=False, is_dialog=False,
            is_destructive_dialog=False, header_title="", header_subtitle="",
            tabs=(), selected_tab="", numbered_items=(), hint_keys=(),
            up_to_tabs=False, oob_count=0, signature="malformed",
            label="malformed", all_texts=(),
        )

    pkgs: dict[str, int] = {}
    perm_dialog = False
    oob_count = 0
    header_bounds: tuple[int, int, int, int] | None = None
    hint_bounds: tuple[int, int, int, int] | None = None

    nodes: list[tuple[str, str, str, str, bool, bool, tuple[int, int, int, int] | None]] = []

    for el in root.iter("node"):
        pkg = el.get("package", "")
        if pkg:
            pkgs[pkg] = pkgs.get(pkg, 0) + 1
        if pkg == emulator.TT9_PKG:
            continue
        if "permissioncontroller" in pkg or "packageinstaller" in pkg:
            perm_dialog = True

        text = (el.get("text") or "").strip()
        desc = (el.get("content-desc") or "").strip()
        res_id = (el.get("resource-id") or "").split("/")[-1]
        focused = el.get("focused") == "true"
        selected = el.get("selected") == "true"
        m = _BOUNDS_RE.fullmatch(el.get("bounds", ""))
        b = tuple(int(m.group(i)) for i in (1, 2, 3, 4)) if m else None

        if b and target_pkg and pkg == target_pkg:
            x1, y1, x2, y2 = b
            if x1 < 0 or y1 < 0 or x2 > walkctl.EMU_W or y2 > walkctl.EMU_H:
                oob_count += 1

        if res_id == "screen-header" and b:
            header_bounds = b
        elif res_id == "hint-bar" and b:
            hint_bounds = b

        if pkg == "com.android.systemui" and not perm_dialog:
            continue
        nodes.append((pkg, text, desc, res_id, focused, selected, b))

    app_pkgs = {
        k: v for k, v in pkgs.items()
        if k not in ("com.android.systemui", emulator.TT9_PKG)
    }
    top_pkg = max(app_pkgs, key=app_pkgs.get) if app_pkgs else ""

    header_texts: list[str] = []
    hint_texts: list[str] = []
    body_texts: list[str] = []
    numbered_seen: dict[str, str] = {}
    tabs: list[str] = []
    selected_tab = ""
    has_cancel = False

    def _inside(b: tuple[int, int, int, int] | None, container: tuple[int, int, int, int] | None) -> bool:
        if not b or not container:
            return False
        cx = (b[0] + b[2]) // 2
        cy = (b[1] + b[3]) // 2
        return container[0] <= cx <= container[2] and container[1] <= cy <= container[3]

    # First pass: locate any selected tab row so we can gather sibling tabs on the same y-band.
    selected_tab_y: tuple[int, int] | None = None
    for pkg, text, desc, res_id, focused, selected, b in nodes:
        label_txt = text or desc
        if selected and label_txt and b and not _inside(b, hint_bounds):
            if b[1] < 320 and (b[2] - b[0]) < 420:
                selected_tab = label_txt
                selected_tab_y = (b[1], b[3])
                break

    for pkg, text, desc, res_id, focused, selected, b in nodes:
        label_txt = text or desc
        if not label_txt:
            continue
        if _inside(b, header_bounds):
            if label_txt not in header_texts:
                header_texts.append(label_txt)
            continue
        if _inside(b, hint_bounds):
            hint_texts.append(label_txt)
            continue

        if selected_tab_y and b:
            cy = (b[1] + b[3]) // 2
            if selected_tab_y[0] <= cy <= selected_tab_y[1] and (b[2] - b[0]) < 420:
                if label_txt not in tabs:
                    tabs.append(label_txt)

        if label_txt.lower() == "cancel":
            has_cancel = True

        m_num = _NUMBERED_RE.match(label_txt)
        if m_num:
            digit, rest = m_num.group(1), m_num.group(2).strip()
            if digit not in numbered_seen:
                numbered_seen[digit] = rest

        if label_txt not in body_texts:
            body_texts.append(label_txt)

    header_title = header_texts[0] if header_texts else ""
    header_subtitle = header_texts[1] if len(header_texts) > 1 else ""

    # Dialog detection: no screen-header, compact modal text with Cancel or question title.
    is_dialog = (
        not perm_dialog
        and top_pkg == target_pkg
        and not header_title
        and (has_cancel or any(t.endswith("?") for t in body_texts[:3]))
    )
    joined_top = " ".join(body_texts[:4])
    is_destructive_dialog = is_dialog and bool(_DESTRUCTIVE_RE.search(joined_top))

    # Parse HintBar cues into hardware key names.
    hint_keys_ordered: list[str] = []
    up_to_tabs = False
    hint_joined = " ".join(hint_texts).lower()
    if "up" in hint_joined and "tabs" in hint_joined:
        up_to_tabs = True
    if "↑" in hint_joined and "tabs" in hint_joined:
        up_to_tabs = True

    def _add_hint(k: str) -> None:
        if k not in hint_keys_ordered:
            hint_keys_ordered.append(k)

    for i, tok in enumerate(hint_texts):
        tl = tok.strip().lower()
        nxt = hint_texts[i + 1].strip().lower() if i + 1 < len(hint_texts) else ""
        if tl == "*":
            _add_hint("star")
        elif tl == "#":
            if "123" not in nxt and "symbol" not in nxt:
                _add_hint("hash")
        elif tl == "call":
            _add_hint("call")
        elif tl == "ok":
            if nxt not in ("go", "save", "done"):
                _add_hint("ok")
        elif tl in ("↓", "down", "▼"):
            if "hide" not in nxt:
                _add_hint("down")
        elif tl in ("←→", "◀▶"):
            if nxt not in ("adjust",):
                _add_hint("right")

    numbered_items = tuple(sorted(numbered_seen.items(), key=lambda kv: int(kv[0])))

    # Build a stable screen-level signature (ignoring clocks/counters in subtitle).
    if is_dialog:
        sig_parts = ["DIALOG", body_texts[0] if body_texts else "modal"]
        label = _slug(f"dialog-{body_texts[0] if body_texts else 'modal'}")
    elif perm_dialog:
        sig_parts = ["PERM", body_texts[0] if body_texts else "perm"]
        label = "perm-dialog"
    else:
        num_sig = ",".join(
            f"{d}:{lbl.split(':', 1)[0].strip()[:16]}" for d, lbl in numbered_items[:6]
        )
        first_body = body_texts[0][:24] if body_texts else ""
        sig_parts = [
            top_pkg,
            header_title,
            selected_tab,
            num_sig or first_body,
        ]
        raw_label = "-".join(p for p in (header_title, selected_tab) if p) or first_body or "screen"
        label = _slug(raw_label)

    signature = "|".join(sig_parts)

    return ScreenState(
        pkg=top_pkg,
        perm_dialog=perm_dialog,
        is_dialog=is_dialog,
        is_destructive_dialog=is_destructive_dialog,
        header_title=header_title,
        header_subtitle=header_subtitle,
        tabs=tuple(tabs),
        selected_tab=selected_tab,
        numbered_items=numbered_items,
        hint_keys=tuple(hint_keys_ordered),
        up_to_tabs=up_to_tabs,
        oob_count=oob_count,
        signature=signature,
        label=label,
        all_texts=tuple((header_texts + body_texts)[:20]),
    )


def plan_actions(state: ScreenState, *, depth: int) -> list[tuple[str, tuple[str, ...]]]:
    """Return prioritized `(description, keys)` actions to probe from `state`."""
    if state.perm_dialog or state.is_destructive_dialog:
        return []

    actions: list[tuple[str, tuple[str, ...]]] = []
    seen_keys: set[tuple[str, ...]] = set()

    def add(desc: str, keys: tuple[str, ...]) -> None:
        if keys not in seen_keys:
            seen_keys.add(keys)
            actions.append((desc, keys))

    # 1. Numbered shortcuts (menus, actions, hubs, lists).
    # On Settings screens, skip inline toggle/cycle rows ("Key: Value") and only
    # press rows that navigate to subscreens/dialogs (e.g. "Licences", "About").
    is_settings = state.header_title.strip().lower() == "settings"
    max_num = 9 if depth <= 1 else 5
    for digit, lbl in state.numbered_items[:max_num]:
        if is_settings and ":" in lbl:
            continue
        add(f"shortcut-{digit}-{_slug(lbl)}", (digit,))

    # 2. HintBar-advertised hardware keys.
    for hk in state.hint_keys:
        if hk == "right" and len(state.tabs) > 1:
            continue  # handled by switch-tab below
        add(f"hint-{hk}", (hk,))

    # 3. Standard navigation fallbacks on root/non-numbered screens.
    if depth == 0:
        for fallback in ("star", "hash", "call", "ok"):
            add(f"probe-{fallback}", (fallback,))
    elif not state.numbered_items and not state.is_dialog:
        add("probe-ok", ("ok",))
        add("probe-star", ("star",))

    # 4. Tab switching LAST so all current-tab sub-actions run before moving right.
    if len(state.tabs) > 1:
        if state.up_to_tabs:
            add("switch-tab-via-up", ("up", "right"))
        else:
            add("switch-tab", ("right",))

    return actions


class WalkctlDriver:
    """Thin wrapper around walkctl.py subprocesses for live probing."""

    def __init__(self, out_dir: Path, app: str, pkg: str, sha: str,
                 serial: str, adb: str) -> None:
        self.out_dir = out_dir
        self.app = app
        self.pkg = pkg
        self.sha = sha
        self.serial = serial
        self.adb = adb
        self._walkctl = str(Path(__file__).resolve().parent / "walkctl.py")

    def _call(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["python3", self._walkctl, *args],
            capture_output=True, text=True, timeout=60,
        )

    def init(self) -> ScreenState:
        # Force-stop so Android launches cleanly on the app's true Home screen
        # rather than resuming a stale back stack from an earlier run.
        walkctl._adb_run(self.adb, self.serial, "shell", "am", "force-stop", self.pkg)
        time.sleep(0.3)
        res = self._call(
            "init", "--out", str(self.out_dir), "--app", self.app,
            "--pkg", self.pkg, "--sha", self.sha,
            "--serial", self.serial, "--adb", self.adb,
        )
        if res.returncode != 0:
            raise RuntimeError(f"walkctl init failed: {res.stderr.strip()}")
        return self.read()

    def read(self) -> ScreenState:
        xml = walkctl._dump_xml(self.adb, self.serial)
        return parse_screen(xml, self.pkg)

    def press(self, *keys: str) -> ScreenState:
        xml = walkctl.press_keys(self.out_dir, keys)
        return parse_screen(xml, self.pkg)

    def capture(self, label: str, note: str, *, dark: bool = True) -> None:
        args = ["capture", "--out", str(self.out_dir), label, "--note", note]
        if dark:
            args.append("--dark")
        self._call(*args)

    def relaunch(self) -> ScreenState:
        walkctl._adb_run(
            self.adb, self.serial, "shell", "monkey",
            "-p", self.pkg, "-c", "android.intent.category.LAUNCHER", "1",
        )
        time.sleep(0.8)
        return self.read()

    def finish(self) -> None:
        res = self._call("finish", "--out", str(self.out_dir))
        if res.returncode != 0:
            raise RuntimeError(f"walkctl finish failed: {res.stderr.strip()}")


@dataclass(frozen=True)
class AdaptiveProbeResult:
    app: str
    probe_id: str
    bundle_name: str
    states_captured: int
    shots_total: int
    declared_routes: int
    oob_states: int
    crash: bool
    elapsed_s: float
    labels: tuple[str, ...]


def explore_driver(
    driver,
    target_pkg: str,
    *,
    max_states: int = DEFAULT_MAX_STATES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    dark: bool = True,
) -> tuple[list[str], int]:
    """Drive `driver` adaptively using bounded DFS with live UI verification.

    Returns `(captured_labels, oob_state_count)`.
    """
    t0 = time.monotonic()
    state = driver.init()

    # Dismiss any startup Android permission or default-home chooser dialog.
    for _ in range(4):
        if state.perm_dialog or (state.pkg and state.pkg != target_pkg):
            state = driver.press("down", "ok")
        else:
            break
    if state.pkg and state.pkg != target_pkg:
        state = driver.relaunch()

    visited: set[str] = set()
    captured_labels: list[str] = []
    oob_states = 0

    def record(st: ScreenState, desc: str) -> bool:
        nonlocal oob_states
        if st.signature in visited:
            return False
        if len(visited) >= max_states:
            return False
        if st.perm_dialog or (st.pkg and st.pkg != target_pkg):
            return False
        visited.add(st.signature)
        if st.oob_count > 0:
            oob_states += 1
        note = f"Reached {st.label} via {desc}."
        if st.is_destructive_dialog:
            note += " ConfirmDialog captured safely without confirming."
        if st.oob_count > 0:
            note += f" ({st.oob_count} node(s) out of 640x960 bounds)"
        driver.capture(st.label, note, dark=dark)
        captured_labels.append(st.label)
        return True

    def unwind_to(parent_sig: str) -> ScreenState:
        """Press Back until we return to `parent_sig` (or relaunch if we left the app)."""
        cur = driver.read()
        for _ in range(3):
            if cur.signature == parent_sig:
                return cur
            cur = driver.press("back")
            if cur.signature == parent_sig:
                return cur
            if cur.pkg and cur.pkg != target_pkg:
                cur = driver.relaunch()
                return cur
        return cur

    def dfs(cur: ScreenState, depth: int) -> None:
        if depth >= max_depth or len(visited) >= max_states:
            return
        if time.monotonic() - t0 >= max_seconds:
            return

        parent_sig = cur.signature
        for desc, keys in plan_actions(cur, depth=depth):
            if len(visited) >= max_states or (time.monotonic() - t0) >= max_seconds:
                break
            nxt = driver.press(*keys)
            # If we popped out of the app or hit a system chooser/permission dialog, recover.
            if nxt.perm_dialog or (nxt.pkg and nxt.pkg != target_pkg):
                nxt = driver.press("back")
                if nxt.pkg and nxt.pkg != target_pkg:
                    nxt = driver.relaunch()
                if nxt.signature != parent_sig:
                    cur = unwind_to(parent_sig)
                continue

            if nxt.signature == parent_sig:
                continue  # No navigation happened

            is_new = record(nxt, desc)
            next_depth = depth if desc.startswith("switch-tab") else depth + 1
            if is_new and not nxt.is_destructive_dialog and next_depth < max_depth:
                dfs(nxt, next_depth)

            # Return to parent screen for sibling actions.
            # Tab switches run last and advance across sibling tabs without Back.
            if desc.startswith("switch-tab"):
                cur = nxt
                parent_sig = cur.signature
            else:
                cur = unwind_to(parent_sig)
                if cur.signature != parent_sig:
                    # We drifted; stop iterating siblings of the lost parent.
                    break

    record(state, "launch")
    dfs(state, 0)
    driver.finish()
    return captured_labels, oob_states


def run_app_probe(
    app: str,
    *,
    serial: str = probe.DEFAULT_SERIAL,
    adb: str = appstate.ADB_DEFAULT,
    max_states: int = DEFAULT_MAX_STATES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    dark: bool = True,
) -> AdaptiveProbeResult:
    """Run an adaptive probe on one registered app, validate, and register it."""
    reg = registry.load()
    if app not in reg.apps:
        raise ValueError(f"Unknown app {app!r}; registered: {sorted(reg.apps)}")
    entry = reg.apps[app]
    app_path = Path(entry.path)
    pkg = entry.package if entry.package.endswith(".debug") else f"{entry.package}.debug"
    sha = subprocess.check_output(
        ["git", "-C", str(app_path), "rev-parse", "--short", "HEAD"], text=True,
    ).strip()

    t0 = time.monotonic()
    lease_cm = (
        emu_gate.acquire_emulator_lease(serial, f"adaptive_probe:{app}", blocking=False)
        if serial == emulator.EMU_SERIAL
        else contextlib.nullcontext()
    )
    with lease_cm:
        out_dir = probe.new_run_dir(app)
        driver = WalkctlDriver(out_dir, app, pkg, sha, serial, adb)
        labels, oob_states = explore_driver(
            driver, pkg, max_states=max_states, max_depth=max_depth,
            max_seconds=max_seconds, dark=dark,
        )

        b = bundle.read_bundle(out_dir)
        elapsed = round(time.monotonic() - t0, 1)
        logcat = (out_dir / "logcat.txt").read_text(errors="ignore")
        crash = "FATAL EXCEPTION" in logcat

    declared = roam.declared_routes(app_path)
    pid = probe.new_id(app)
    p = probe.Probe(
        id=pid, app=app, session_id="adaptive-probe", status="done",
        note=f"adaptive bundle {out_dir.name}: {len(labels)} states ({len(b.shots)} shots), {len(declared)} declared routes",
        question=None, started=probe._stamp(), finished=probe._stamp(),
        bundle=out_dir.name, build_sha=sha,
    )
    probe.save(p)

    return AdaptiveProbeResult(
        app=app, probe_id=pid, bundle_name=out_dir.name,
        states_captured=len(labels), shots_total=len(b.shots),
        declared_routes=len(declared), oob_states=oob_states,
        crash=crash, elapsed_s=elapsed, labels=tuple(labels),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run adaptive route-complete Foreman probes.")
    ap.add_argument("--app", default="", help="Single registered app name")
    ap.add_argument("--all", action="store_true", help="Probe all registered apps sequentially")
    ap.add_argument("--serial", default=probe.DEFAULT_SERIAL)
    ap.add_argument("--adb", default=appstate.ADB_DEFAULT)
    ap.add_argument("--max-states", type=int, default=DEFAULT_MAX_STATES)
    ap.add_argument("--max-depth", type=int, default=DEFAULT_MAX_DEPTH)
    ap.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS)
    ap.add_argument("--no-dark", action="store_true", help="Skip dark-mode captures")
    args = ap.parse_args(argv)

    reg = registry.load()
    if args.all:
        targets = sorted(reg.apps)
    elif args.app:
        targets = [args.app]
    else:
        ap.error("Specify --app <name> or --all")

    for name in targets:
        print(f"=== Adaptive probe: {name} ===", flush=True)
        try:
            res = run_app_probe(
                name, serial=args.serial, adb=args.adb,
                max_states=args.max_states, max_depth=args.max_depth,
                max_seconds=args.max_seconds, dark=not args.no_dark,
            )
        except BlockingIOError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(
            f"  DONE {res.app:10s} | states={res.states_captured:2d} "
            f"(declared={res.declared_routes:2d}) | shots={res.shots_total:2d} | "
            f"oob={res.oob_states} | crash={res.crash} | {res.elapsed_s}s | "
            f"bundle={res.bundle_name}",
            flush=True,
        )
        print(f"  labels: {', '.join(res.labels)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
