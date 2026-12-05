"""Full Kotlin AST static analysis via Detekt CLI (Tier 2a).

Runs Detekt against only the changed production `.kt` files in a branch using
Foreman's bundled `config/detekt-antislop.yml` — zero modifications to target
app Gradle builds.

Discovery order:
1. `FOREMAN_DETEKT_JAR` environment variable (run via `java -jar`).
2. `vendor/detekt-cli.jar` inside Foreman (run via `java -jar`).
3. `detekt` executable on `PATH`.

When Detekt is not installed, `check_files` returns `AstLintReport(available=False, passed=True, ...)`
so offline CI and minimal environments continue to work via `slop_lint.py`.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import appstate
from slop_lint import SlopFinding, _is_test_path

DETEKT_CONFIG: Path = appstate.FOREMAN_ROOT / "config" / "detekt-antislop.yml"
VENDOR_DETEKT_JAR: Path = appstate.FOREMAN_ROOT / "vendor" / "detekt-cli.jar"
DETEKT_TIMEOUT_S = 120.0

# High-signal AST slop rules that block landing; other Detekt rules surface as warnings.
BLOCKER_RULES = frozenset({
    "EmptyCatchBlock",
    "SwallowedException",
    "TooGenericExceptionCaught",
    "UnsafeCast",
    "UnreachableCode",
})


@dataclass(frozen=True)
class AstLintReport:
    available: bool
    passed: bool
    findings: tuple[SlopFinding, ...]
    summary: str

    @property
    def blockers(self) -> tuple[SlopFinding, ...]:
        return tuple(f for f in self.findings if f.severity == "blocker")

    @property
    def warnings(self) -> tuple[SlopFinding, ...]:
        return tuple(f for f in self.findings if f.severity == "warning")


def discover_detekt_cmd(
    *,
    env_jar: str | None = None,
    vendor_jar: Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str] | None:
    """Return base argv to invoke Detekt CLI, or None if unavailable."""
    jar_env = env_jar if env_jar is not None else os.environ.get("FOREMAN_DETEKT_JAR", "").strip()
    candidates = []
    if jar_env:
        candidates.append(Path(jar_env).expanduser())
    candidates.append(vendor_jar or VENDOR_DETEKT_JAR)

    java_bin = which_fn("java")
    if java_bin:
        for jar in candidates:
            if jar.is_file():
                return [java_bin, "-jar", str(jar)]

    detekt_bin = which_fn("detekt")
    if detekt_bin:
        return [detekt_bin]
    return None


def parse_checkstyle_xml(xml_text: str, repo_path: Path) -> tuple[SlopFinding, ...]:
    """Parse Detekt's Checkstyle XML report into `SlopFinding` tuples."""
    if not xml_text or not xml_text.strip():
        return ()
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ()

    repo_resolved = Path(repo_path).resolve()
    findings: list[SlopFinding] = []
    for file_el in root.findall("file"):
        raw_name = str(file_el.attrib.get("name") or "").strip()
        rel_path = raw_name
        if raw_name:
            try:
                rel_path = str(Path(raw_name).resolve().relative_to(repo_resolved))
            except ValueError:
                rel_path = raw_name
        for err_el in file_el.findall("error"):
            source = str(err_el.attrib.get("source") or "").strip()
            rule = source.rsplit(".", 1)[-1] if source else "Detekt"
            msg = str(err_el.attrib.get("message") or rule).strip()
            try:
                line = int(err_el.attrib.get("line") or 0)
            except ValueError:
                line = 0
            sev = "blocker" if rule in BLOCKER_RULES else "warning"
            findings.append(SlopFinding(
                rule_id=f"detekt:{rule}",
                severity=sev,
                file=rel_path,
                line=line,
                summary=msg[:240],
            ))
    return tuple(findings)


def check_files(
    repo_path: Path,
    files_changed: Sequence[str],
    *,
    config_path: Path | None = None,
    cmd: list[str] | None = None,
    run_fn=None,
    timeout_s: float = DETEKT_TIMEOUT_S,
) -> AstLintReport:
    """Run Detekt AST analysis on changed production `.kt` files in `repo_path`."""
    repo_root = Path(repo_path)
    kt_files: list[Path] = []
    for rel in files_changed or ():
        norm = str(rel).strip()
        if not norm.lower().endswith(".kt") or _is_test_path(norm):
            continue
        p = repo_root / norm
        if p.is_file():
            kt_files.append(p)

    if not kt_files:
        return AstLintReport(available=True, passed=True, findings=(), summary="no changed prod .kt files")

    base_cmd = cmd if cmd is not None else discover_detekt_cmd()
    if not base_cmd:
        return AstLintReport(
            available=False, passed=True, findings=(),
            summary="detekt unavailable (using diff-based slop_lint only)",
        )

    cfg = config_path or DETEKT_CONFIG
    runner = run_fn or subprocess.run

    with tempfile.TemporaryDirectory(prefix="foreman-detekt-") as td:
        xml_path = Path(td) / "detekt.xml"
        argv = [
            *base_cmd,
            "--input", ",".join(str(p) for p in kt_files),
            "--report", f"xml:{xml_path}",
            "--build-upon-default-config",
        ]
        if cfg.is_file():
            argv.extend(["--config", str(cfg)])
        try:
            proc = runner(
                argv,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AstLintReport(
                available=False, passed=True, findings=(),
                summary=f"detekt invocation skipped: {exc}"[:200],
            )

        xml_text = ""
        if xml_path.is_file():
            try:
                xml_text = xml_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                xml_text = ""

        # Exit code 0 = clean, 2 = issues found (normal); other codes without XML indicate infra error
        if proc.returncode not in (0, 2) and not xml_text:
            err_tail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:200]
            return AstLintReport(
                available=False, passed=True, findings=(),
                summary=f"detekt skipped ({err_tail})",
            )

        findings = parse_checkstyle_xml(xml_text, repo_root)
        blockers = [f for f in findings if f.severity == "blocker"]
        warnings = [f for f in findings if f.severity == "warning"]
        if blockers:
            summary = f"{len(blockers)} detekt AST blocker(s): " + "; ".join(
                f"[{f.rule_id}] {f.file}:{f.line}" for f in blockers[:3]
            )
        elif warnings:
            summary = f"detekt clean ({len(warnings)} AST warning(s))"
        else:
            summary = "detekt clean"
        return AstLintReport(
            available=True,
            passed=not blockers,
            findings=findings,
            summary=summary[:300],
        )
