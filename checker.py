"""Deterministic Tier 3 contract checker over an emulator walk RunBundle.

Pure verification over files already written to `bundle_root` plus the
post-walk `emulator.sanity` report. No adb calls, no LLM calls: an unmeasured
or zero-app-screen walk is always a failure.
"""
from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from bundle import BundleError, read_bundle

EMU_W = 640
EMU_H = 960
MAX_HEADER_HEIGHT_PX = 160
TT9_PKG = "io.github.sspanak.tt9"
PERMISSION_PKGS = (
    "com.google.android.permissioncontroller",
    "com.android.permissioncontroller",
)

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_BOUNDS_RE = re.compile(r"^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$")
_SHOT_STEM_RE = re.compile(r"^(.*?)(?:-(?:light|dark))?\.png$", re.IGNORECASE)


@dataclass(frozen=True)
class CheckFinding:
    rule_id: str
    shot: str
    measured: str
    expected: str


@dataclass(frozen=True)
class CheckReport:
    passed: bool
    findings: tuple[CheckFinding, ...]
    screens_checked: int


@dataclass(frozen=True)
class _XmlNode:
    pkg: str
    res_id: str
    text: str
    raw_bounds: str
    bounds: tuple[int, int, int, int] | None


def _png_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        header = path.read_bytes()[:24]
    except OSError:
        return None
    if len(header) < 24 or header[:8] != _PNG_SIG or header[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", header[16:24])
    return w, h


def _parse_bounds(raw: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def _tag_matches(res_id: str, tag: str) -> bool:
    if not res_id:
        return False
    return res_id == tag or res_id.endswith(f"/{tag}") or res_id.endswith(f":{tag}")


def _parse_hierarchy(xml_path: Path) -> list[_XmlNode] | None:
    try:
        raw = xml_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    end = raw.rfind("</hierarchy>")
    if end < 0:
        return None
    sliced = raw[: end + len("</hierarchy>")]
    try:
        root = ET.fromstring(sliced)
    except ET.ParseError:
        return None
    out: list[_XmlNode] = []
    for el in root.iter("node"):
        raw_b = el.get("bounds", "")
        out.append(
            _XmlNode(
                pkg=el.get("package", ""),
                res_id=el.get("resource-id", ""),
                text=el.get("text", ""),
                raw_bounds=raw_b,
                bounds=_parse_bounds(raw_b),
            )
        )
    return out


def _shot_stems(shot_names: Sequence[str]) -> list[str]:
    stems: list[str] = []
    seen: set[str] = set()
    for name in shot_names:
        m = _SHOT_STEM_RE.match(name)
        stem = m.group(1) if m else Path(name).stem
        if stem not in seen:
            seen.add(stem)
            stems.append(stem)
    return stems


def _check_logcat(logcat_path: Path, debug_pkg: str, release_pkg: str) -> list[CheckFinding]:
    findings: list[CheckFinding] = []
    try:
        text = logcat_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [CheckFinding("no-crash-or-anr", "logcat.txt", f"unreadable: {exc}", "readable logcat.txt")]

    targets = {p for p in (debug_pkg, release_pkg) if p}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "ANR in " in line:
            for pkg in targets:
                if re.search(rf"\b{re.escape(pkg)}\b", line):
                    findings.append(
                        CheckFinding("no-crash-or-anr", "logcat.txt", line.strip()[:200], "0 ANRs for app")
                    )
                    break
            i += 1
            continue
        if "FATAL EXCEPTION" in line:
            block = [line]
            j = i + 1
            limit = min(len(lines), i + 30)
            while j < limit and "FATAL EXCEPTION" not in lines[j]:
                if "AndroidRuntime" in lines[j]:
                    block.append(lines[j])
                j += 1
            joined = "\n".join(block)
            for pkg in targets:
                if re.search(rf"Process:\s*{re.escape(pkg)}\b", joined):
                    findings.append(
                        CheckFinding(
                            "no-crash-or-anr",
                            "logcat.txt",
                            f"FATAL EXCEPTION in {pkg}",
                            "0 crashes for app",
                        )
                    )
                    break
            i += 1
            continue
        i += 1
    return findings


def check_bundle(
    bundle_root: Path,
    debug_pkg: str,
    release_pkg: str,
    post_sanity: Sequence[tuple[str, bool, str]],
    *,
    allow_permission_dialog_first: bool = False,
) -> CheckReport:
    """Validate Tier 3 emulator bundle artifacts and layout/IME invariants."""
    bundle_root = Path(bundle_root)
    findings: list[CheckFinding] = []

    for name, ok, detail in post_sanity or ():
        if not ok:
            findings.append(
                CheckFinding("post-emu-sanity", "(post-walk)", f"{name}: {detail}", f"{name} == True")
            )

    try:
        b = read_bundle(bundle_root)
    except (BundleError, OSError) as exc:
        findings.append(CheckFinding("bundle-valid", "(bundle)", str(exc), "valid RunBundle"))
        return CheckReport(passed=False, findings=tuple(findings), screens_checked=0)

    if not b.shots:
        findings.append(CheckFinding("bundle-valid", "(bundle)", "0 shots", ">= 1 shot"))
        return CheckReport(passed=False, findings=tuple(findings), screens_checked=0)

    for shot in b.shots:
        dims = _png_dimensions(bundle_root / "shots" / shot.name)
        if dims != (EMU_W, EMU_H):
            findings.append(
                CheckFinding(
                    "bundle-valid",
                    shot.name,
                    "invalid PNG" if dims is None else f"{dims[0]}x{dims[1]}",
                    f"{EMU_W}x{EMU_H}",
                )
            )

    findings.extend(_check_logcat(b.logcat, debug_pkg, release_pkg))

    stems = _shot_stems([s.name for s in b.shots])
    screens_checked = 0
    app_screens = 0

    for idx, stem in enumerate(stems):
        xml_name = f"{stem}.xml"
        xml_path = bundle_root / "xml" / xml_name
        if not xml_path.is_file():
            for suffix in ("-light.xml", "-dark.xml"):
                cand = bundle_root / "xml" / f"{stem}{suffix}"
                if cand.is_file():
                    xml_path = cand
                    xml_name = cand.name
                    break
        nodes = _parse_hierarchy(xml_path)
        if nodes is None:
            findings.append(
                CheckFinding("xml-app-present", xml_name, "missing or unparseable XML", "valid uiautomator XML")
            )
            continue
        screens_checked += 1

        app_nodes = [n for n in nodes if n.pkg == debug_pkg]
        if not app_nodes:
            has_perm_dialog = any(n.pkg in PERMISSION_PKGS for n in nodes)
            if idx == 0 and not (allow_permission_dialog_first and has_perm_dialog):
                findings.append(
                    CheckFinding(
                        "xml-app-present",
                        xml_name,
                        f"0 nodes for {debug_pkg}",
                        f">= 1 node for {debug_pkg} on launch",
                    )
                )
            continue

        app_screens += 1
        valid_app_nodes: list[_XmlNode] = []
        for n in app_nodes:
            if n.bounds is None:
                findings.append(
                    CheckFinding("bounds-within-screen", xml_name, f"unparseable bounds {n.raw_bounds!r}", "[x1,y1][x2,y2]")
                )
                continue
            x1, y1, x2, y2 = n.bounds
            if x1 < 0 or y1 < 0 or x2 < x1 or y2 < y1 or x2 > EMU_W or y2 > EMU_H:
                findings.append(
                    CheckFinding(
                        "bounds-within-screen",
                        xml_name,
                        n.raw_bounds,
                        f"0 <= x1 <= x2 <= {EMU_W}, 0 <= y1 <= y2 <= {EMU_H}",
                    )
                )
                continue
            if n.text.strip() and ((x2 - x1) <= 0 or (y2 - y1) <= 0):
                findings.append(
                    CheckFinding(
                        "bounds-within-screen",
                        xml_name,
                        f"text={n.text!r} bounds={n.raw_bounds}",
                        "non-empty text has positive width and height",
                    )
                )
                continue
            valid_app_nodes.append(n)

        if not valid_app_nodes:
            continue

        app_box = (
            min(n.bounds[0] for n in valid_app_nodes if n.bounds),
            min(n.bounds[1] for n in valid_app_nodes if n.bounds),
            max(n.bounds[2] for n in valid_app_nodes if n.bounds),
            max(n.bounds[3] for n in valid_app_nodes if n.bounds),
        )
        headers = [n for n in valid_app_nodes if _tag_matches(n.res_id, "screen-header")]
        hint_bars = [n for n in valid_app_nodes if _tag_matches(n.res_id, "hint-bar")]
        tt9_visible = any(n.pkg == TT9_PKG for n in nodes)

        for h in headers:
            assert h.bounds is not None
            hx1, hy1, hx2, hy2 = h.bounds
            height = hy2 - hy1
            if height <= 0 or height > MAX_HEADER_HEIGHT_PX or hx1 < app_box[0] or hx2 > app_box[2]:
                findings.append(
                    CheckFinding(
                        "screen-header-geometry",
                        xml_name,
                        h.raw_bounds,
                        f"0 < height <= {MAX_HEADER_HEIGHT_PX} within app width [{app_box[0]}..{app_box[2]}]",
                    )
                )

        if not tt9_visible:
            for hb in hint_bars:
                assert hb.bounds is not None
                bx1, by1, bx2, by2 = hb.bounds
                overlaps_header = any(h.bounds is not None and h.bounds[3] > by1 for h in headers)
                if (
                    bx1 != app_box[0]
                    or bx2 != app_box[2]
                    or by2 != app_box[3]
                    or by2 <= by1
                    or overlaps_header
                ):
                    findings.append(
                        CheckFinding(
                            "hint-bar-geometry",
                            xml_name,
                            hb.raw_bounds,
                            f"full-width bottom-pinned [{app_box[0]},*][{app_box[2]},{app_box[3]}] clear of header",
                        )
                    )

    if app_screens == 0:
        findings.append(
            CheckFinding("xml-app-present", "(walk)", f"0 screens contained {debug_pkg}", ">= 1 app screen measured")
        )

    return CheckReport(passed=not findings, findings=tuple(findings), screens_checked=screens_checked)
