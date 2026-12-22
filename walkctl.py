#!/usr/bin/env python3
"""Keypad-only, token-efficient Android walk driver for Foreman.

Replaces 40-60 turns of raw `adb exec-out uiautomator dump` + hand-crafted
JSON bundle files with four deterministic commands:

  python3 walkctl.py init    --out <dir> --app <app> --pkg <pkg> --sha <sha>
  python3 walkctl.py read    --out <dir>
  python3 walkctl.py press   --out <dir> down down ok
  python3 walkctl.py capture --out <dir> <label> --note "..." [--dark]
  python3 walkctl.py finish  --out <dir>

Design properties:
- Keypad-only by construction: only named hardware keycodes (`emulator.KEYCODES`
  plus `hash`/`enter`/`center`); zero tap or swipe commands exist.
- Token-efficient: parses `uiautomator` XML on the host and prints a ~15-line
  structured summary (focused/selected state, TT9 IME status, visible labels,
  HintBar chips) instead of 20 KB of raw XML.
- Bundle-correct by construction: guarantees monotonic `keys.ndjson` timestamps,
  exact `shots/NNNN-<label>-light.png` + `xml/NNNN-<label>.xml` naming, and
  valid `routes.json`, `route-map.json`, `notes.json`, `meta.json`, `logcat.txt`.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import appstate
import emulator

STATE_FILE = ".walkctl_state.json"
EMU_W, EMU_H = 640, 960
_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_LABEL_RE = re.compile(r"[^a-z0-9]+")
_SHELL_META = frozenset('\\"\'$`;&|()<>*?~!')
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

KEY_ALIASES: dict[str, int] = {
    **emulator.KEYCODES,
    "hash": 18,
    "enter": 23,
    "center": 23,
    "dpad_up": 19,
    "dpad_down": 20,
    "dpad_left": 21,
    "dpad_right": 22,
    "dpad_center": 23,
    "escape": 111,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(label: str) -> str:
    s = _LABEL_RE.sub("-", (label or "state").lower()).strip("-")[:40]
    return s or "state"


def _shell_escape_input_text(text: str) -> str:
    """Escape shell metacharacters and encode spaces for `adb shell input text`.

    Rejects ASCII control characters (including NUL, CR, and LF), because
    POSIX `sh` treats newlines as command separators even when backslash-escaped.
    """
    if _CONTROL_CHAR_RE.search(text):
        raise ValueError(f"walkctl: control characters are not allowed in input text: {text!r}")
    out: list[str] = []
    for ch in text:
        if ch == " ":
            out.append("%s")
        elif ch in _SHELL_META:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _adb_run(
    adb: str,
    serial: str,
    *args: str,
    timeout: int = 30,
    check: bool = False,
) -> subprocess.CompletedProcess:
    res = subprocess.run(
        [adb, "-s", serial, *args],
        capture_output=True,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        err = (getattr(res, "stderr", b"") or b"").decode("utf-8", errors="replace").strip()
        detail = f": {err}" if err else ""
        raise RuntimeError(f"walkctl: adb {' '.join(args)} failed (exit {res.returncode}){detail}")
    return res


def _dump_xml(adb: str, serial: str) -> str:
    res = _adb_run(adb, serial, "exec-out", "uiautomator", "dump", "/dev/tty", timeout=20)
    raw = res.stdout.decode("utf-8", errors="replace")
    end = raw.rfind("</hierarchy>")
    if end >= 0:
        return raw[: end + len("</hierarchy>")]
    # Fallback: dump to /sdcard and pull
    _adb_run(adb, serial, "shell", "uiautomator", "dump", "/sdcard/window_dump.xml", timeout=20)
    cat = _adb_run(adb, serial, "exec-out", "cat", "/sdcard/window_dump.xml", timeout=15)
    raw2 = cat.stdout.decode("utf-8", errors="replace")
    end2 = raw2.rfind("</hierarchy>")
    return raw2[: end2 + len("</hierarchy>")] if end2 >= 0 else raw2


def summarize_xml(xml_text: str, target_pkg: str = "", *, max_lines: int = 24) -> str:
    """Turn a raw uiautomator XML dump into a compact ~15-line screen summary."""
    end = xml_text.rfind("</hierarchy>")
    if end < 0:
        return "SCREEN: (unparseable uiautomator XML)"
    try:
        root = ET.fromstring(xml_text[: end + len("</hierarchy>")])
    except ET.ParseError:
        return "SCREEN: (malformed uiautomator XML)"

    pkgs: dict[str, int] = {}
    tt9_up = False
    perm_dialog = False
    oob = 0
    rows: list[str] = []

    for el in root.iter("node"):
        pkg = el.get("package", "")
        if pkg:
            pkgs[pkg] = pkgs.get(pkg, 0) + 1
        if pkg == emulator.TT9_PKG:
            tt9_up = True
            continue
        if "permissioncontroller" in pkg or "packageinstaller" in pkg:
            perm_dialog = True

        text = (el.get("text") or "").strip()
        desc = (el.get("content-desc") or "").strip()
        res_id = (el.get("resource-id") or "").split("/")[-1]
        focused = el.get("focused") == "true"
        selected = el.get("selected") == "true"
        bounds = el.get("bounds", "")

        m = _BOUNDS_RE.fullmatch(bounds)
        b_short = ""
        if m:
            x1, y1, x2, y2 = (int(m.group(i)) for i in (1, 2, 3, 4))
            b_short = f"[{x1},{y1}-{x2},{y2}]"
            if target_pkg and pkg == target_pkg:
                if x1 < 0 or y1 < 0 or x2 > EMU_W or y2 > EMU_H:
                    oob += 1

        if not (text or desc or focused or selected or res_id in ("hint-bar", "screen-header")):
            continue
        if target_pkg and pkg and pkg != target_pkg and not perm_dialog:
            # Skip status bar / systemui noise unless it's a permission dialog
            if pkg == "com.android.systemui":
                continue

        flags = []
        if focused:
            flags.append("FOCUSED")
        if selected:
            flags.append("SELECTED")
        if res_id:
            flags.append(f"id={res_id}")
        flag_s = (" " + " ".join(f"[{f}]" for f in flags)) if flags else ""
        label = text or desc or "(no text)"
        if len(label) > 65:
            label = label[:62] + "..."
        rows.append(f"  - {label!r}{flag_s} {b_short}".rstrip())

    top_pkg = target_pkg if (target_pkg and target_pkg in pkgs) else (
        max(pkgs, key=lambda k: pkgs[k]) if pkgs else "unknown"
    )
    header_bits = [
        f"pkg={top_pkg}",
        f"tt9={'up' if tt9_up else 'down'}",
        f"nodes={sum(pkgs.values())}",
    ]
    if perm_dialog:
        header_bits.append("PERM_DIALOG")
    if oob:
        header_bits.append(f"OOB={oob}")
    out = ["SCREEN: " + " | ".join(header_bits)]
    if len(rows) > max_lines:
        out.extend(rows[:max_lines])
        out.append(f"  ... (+{len(rows) - max_lines} more nodes)")
    else:
        out.extend(rows)
    return "\n".join(out)


def _state_path(out_dir: Path) -> Path:
    return out_dir / STATE_FILE


def _load_state(out_dir: Path) -> dict:
    p = _state_path(out_dir)
    if not p.is_file():
        raise SystemExit(f"walkctl: {out_dir} not initialized (run `walkctl.py init` first)")
    return json.loads(p.read_text(encoding="utf-8"))


def _save_state(out_dir: Path, st: dict) -> None:
    appstate.write_json(_state_path(out_dir), st)


def cmd_init(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    (out_dir / "shots").mkdir(parents=True, exist_ok=True)
    (out_dir / "xml").mkdir(parents=True, exist_ok=True)
    st = {
        "app": args.app,
        "pkg": args.pkg,
        "sha": args.sha,
        "serial": args.serial,
        "adb": args.adb,
        "started_epoch": time.time(),
        "started_iso": _now_iso(),
        "last_t": 0.0,
        "seq": 0,
        "modes": ["light"],
        "shots": {},
        "notes": {},
    }
    _save_state(out_dir, st)
    (out_dir / "keys.ndjson").write_text("", encoding="utf-8")

    # Clear logcat & launch target package
    _adb_run(args.adb, args.serial, "logcat", "-c", timeout=10, check=True)
    res = _adb_run(
        args.adb, args.serial,
        "shell", "cmd", "package", "resolve-activity", "--brief", args.pkg,
        timeout=10,
    )
    lines = [ln.strip() for ln in res.stdout.decode("utf-8", errors="replace").splitlines() if "/" in ln]
    if lines:
        _adb_run(args.adb, args.serial, "shell", "am", "start", "-W", "-n", lines[-1], timeout=15, check=True)
    else:
        _adb_run(
            args.adb, args.serial,
            "shell", "monkey", "-p", args.pkg, "-c", "android.intent.category.LAUNCHER", "1",
            timeout=15, check=True,
        )
    time.sleep(args.delay)
    xml = _dump_xml(args.adb, args.serial)
    print(f"initialized {out_dir} for {args.pkg}")
    print(summarize_xml(xml, args.pkg))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    st = _load_state(out_dir)
    xml = _dump_xml(st["adb"], st["serial"])
    print(summarize_xml(xml, st["pkg"]))
    return 0


def press_keys(out_dir: Path, keys: list[str] | tuple[str, ...], *, delay: float = 0.45) -> str:
    """Send hardware keyevents, log to keys.ndjson, and return the fresh UI XML."""
    st = _load_state(out_dir)
    codes: list[tuple[str, int]] = []
    for k in keys:
        key_norm = k.strip().lower()
        if key_norm not in KEY_ALIASES:
            valid = ", ".join(sorted(KEY_ALIASES))
            raise SystemExit(f"walkctl: unknown key {k!r}; allowed hardware keys: {valid}")
        codes.append((key_norm, KEY_ALIASES[key_norm]))

    keys_path = out_dir / "keys.ndjson"
    with keys_path.open("a", encoding="utf-8") as fh:
        for _name, code in codes:
            _adb_run(st["adb"], st["serial"], "shell", "input", "keyevent", str(code), timeout=10, check=True)
            elapsed = max(float(st.get("last_t", 0.0)), round(time.time() - float(st["started_epoch"]), 3))
            st["last_t"] = elapsed
            fh.write(json.dumps({
                "t": elapsed,
                "keyCode": code,
                "repeatCount": 0,
                "route": "Probe",
            }) + "\n")
            if delay > 0:
                time.sleep(delay)

    _save_state(out_dir, st)
    return _dump_xml(st["adb"], st["serial"])


def cmd_press(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    st = _load_state(out_dir)
    xml = press_keys(out_dir, args.keys, delay=args.delay)
    print(f"pressed {' '.join(args.keys)}")
    print(summarize_xml(xml, st["pkg"]))
    return 0


def cmd_type(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    st = _load_state(out_dir)
    text = str(args.text or "")
    escaped = _shell_escape_input_text(text)
    _adb_run(st["adb"], st["serial"], "shell", "input", "text", escaped, timeout=15, check=True)
    elapsed = max(float(st.get("last_t", 0.0)), round(time.time() - float(st["started_epoch"]), 3))
    st["last_t"] = elapsed
    keys_path = out_dir / "keys.ndjson"
    with keys_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "t": elapsed,
            "keyCode": 0,
            "repeatCount": 0,
            "route": "Probe",
        }) + "\n")
    if args.delay > 0:
        time.sleep(args.delay)
    _save_state(out_dir, st)
    xml = _dump_xml(st["adb"], st["serial"])
    print(f"typed {text!r}")
    print(summarize_xml(xml, st["pkg"]))
    return 0


def _screencap(adb: str, serial: str, dest: Path) -> None:
    res = _adb_run(adb, serial, "exec-out", "screencap", "-p", timeout=20)
    if res.returncode != 0 or not res.stdout.startswith(b"\x89PNG"):
        raise SystemExit(f"walkctl: screencap failed ({res.returncode})")
    dest.write_bytes(res.stdout)


def cmd_capture(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    st = _load_state(out_dir)
    st["seq"] = int(st.get("seq", 0)) + 1
    stem = f"{st['seq']:04d}-{_slug(args.label)}"
    light_png = f"{stem}-light.png"
    xml_name = f"{stem}.xml"

    xml = _dump_xml(st["adb"], st["serial"])
    (out_dir / "xml" / xml_name).write_text(xml, encoding="utf-8")
    _screencap(st["adb"], st["serial"], out_dir / "shots" / light_png)
    st["shots"][light_png] = "Probe"
    if args.note:
        st["notes"][light_png] = args.note.strip()

    extra = ""
    if args.dark:
        try:
            _adb_run(st["adb"], st["serial"], "shell", "cmd", "uimode", "night", "yes", timeout=10)
            time.sleep(0.6)
            dark_png = f"{stem}-dark.png"
            _screencap(st["adb"], st["serial"], out_dir / "shots" / dark_png)
            st["shots"][dark_png] = "Probe"
            if args.note:
                st["notes"][dark_png] = args.note.strip()
            if "dark" not in st["modes"]:
                st["modes"].append("dark")
            extra = " +dark"
        finally:
            _adb_run(st["adb"], st["serial"], "shell", "cmd", "uimode", "night", "no", timeout=10)
            time.sleep(0.3)

    _save_state(out_dir, st)
    print(f"captured {stem}{extra}")
    print(summarize_xml(xml, st["pkg"]))
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    st = _load_state(out_dir)
    duration_s = max(1, int(round(time.time() - float(st["started_epoch"]))))

    appstate.write_json(out_dir / "shots" / "routes.json", {"shots": st["shots"]})
    appstate.write_json(
        out_dir / "route-map.json",
        {"routes": ["Probe"], "Probe": int(st.get("seq", 0))},
    )
    appstate.write_json(out_dir / "notes.json", st["notes"])
    appstate.write_json(
        out_dir / "meta.json",
        {
            "app": st["app"],
            "build_sha": st["sha"],
            "device": st["serial"],
            "source": "probe",
            "modes": st["modes"],
            "started": st["started_iso"],
            "duration_s": duration_s,
            "schema": 1,
        },
    )
    lc = _adb_run(st["adb"], st["serial"], "logcat", "-d", timeout=20)
    (out_dir / "logcat.txt").write_bytes(lc.stdout)
    _state_path(out_dir).unlink(missing_ok=True)
    print(f"bundle ready: {out_dir} ({st['seq']} state(s), {duration_s}s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Keypad-only Android walk driver for Foreman")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--out", required=True)
    p_init.add_argument("--app", required=True)
    p_init.add_argument("--pkg", required=True)
    p_init.add_argument("--sha", required=True)
    p_init.add_argument("--serial", default=emulator.EMU_SERIAL)
    p_init.add_argument("--adb", default=str(appstate.ADB_DEFAULT))
    p_init.add_argument("--delay", type=float, default=0.8)
    p_init.set_defaults(fn=cmd_init)

    p_read = sub.add_parser("read")
    p_read.add_argument("--out", required=True)
    p_read.set_defaults(fn=cmd_read)

    p_press = sub.add_parser("press")
    p_press.add_argument("--out", required=True)
    p_press.add_argument("--delay", type=float, default=0.25)
    p_press.add_argument("keys", nargs="+")
    p_press.set_defaults(fn=cmd_press)

    p_type = sub.add_parser("type")
    p_type.add_argument("--out", required=True)
    p_type.add_argument("--delay", type=float, default=0.25)
    p_type.add_argument("text")
    p_type.set_defaults(fn=cmd_type)

    p_cap = sub.add_parser("capture")
    p_cap.add_argument("--out", required=True)
    p_cap.add_argument("label")
    p_cap.add_argument("--note", default="")
    p_cap.add_argument("--dark", action="store_true")
    p_cap.set_defaults(fn=cmd_capture)

    p_fin = sub.add_parser("finish")
    p_fin.add_argument("--out", required=True)
    p_fin.set_defaults(fn=cmd_finish)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
