"""Deterministic anti-slop static analyzer for branch diffs (Tier 2).

Pure-Python, zero-dependency static checks on unified `base..foreman/work` diffs
to catch common LLM-generated maintainability regressions before emulator or
LLM review tiers run:
- `swallowed-exception`: empty or comment-only `catch (...) { }` blocks in prod code.
- `broad-suppress`: `@Suppress("ALL"|"UNCHECKED_CAST")` / `@SuppressWarnings("all"|"unchecked")` in prod code.
- `disabled-or-vacuous-test`: `@Ignore`, `Assume.assumeTrue(false)`, or `assertTrue(true)` added in test files.
- `room-migration-missing`: Room `@Database(version = N)` bump without a `Migration`/`AutoMigration` and migration test.
- `excessive-force-unwrap`: 4+ newly added `!!` operators in a single prod Kotlin file.
- `god-function`: newly added prod function exceeding complexity/length ceilings.
- `non-atomic-stateflow-copy`: `x.value = x.value.copy(...)` in prod Kotlin code (use `.update { ... }`).
- `unshared-family-prefs-observe`: unshared `FamilyPreferencesClient.observe(...)` in tests with `SettingsStore`/`SettingsViewModel`.
- `run-test-with-real-io`: `runTest` mixed with real `Dispatchers.IO`/DataStore/`FamilyPreferencesClient.observe` in tests (warning).
- `title-only-await-before-action`: key/click action right after `openBookmarks()`/`openHistory()` or `awaitText(str(R.string.*_title))` without awaiting a loaded row (warning).

Blockers fail the Tier 2 gate so `repair.py` fixes them autonomously on
`foreman/work`; warnings are passed forward as context to Tier 4 review.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

_PROD_EXTS = (".kt", ".java")

_BROAD_SUPPRESS_RE = re.compile(
    r'@Suppress(?:Warnings)?\s*\([^)]*"(?:ALL|all|UNCHECKED_CAST|unchecked)"[^)]*\)'
)
_DISABLED_TEST_RE = re.compile(
    r"(?:^\s*@(?:org\.junit\.)?Ignore\b"
    r"|\bAssume\.assumeTrue\s*\(\s*false\s*\)"
    r"|\bassertTrue\s*\(\s*true\s*\)"
    r"|\bassertEquals\s*\(\s*true\s*,\s*true\s*\))"
)
_CATCH_OPEN_RE = re.compile(r"\bcatch\s*\([^)]*\)\s*\{(.*)$")
_ROOM_VERSION_RE = re.compile(r"\bversion\s*=\s*(\d+)\b")
_ROOM_DB_HINT_RE = re.compile(r"@Database\b|RoomDatabase\b")
_MIGRATION_DEF_RE = re.compile(r"\b(?:Migration\s*\(|AutoMigration\s*\(|object\s*:\s*Migration\b)")
_FUN_DECL_RE = re.compile(r"^\s*(?:(?:private|internal|public|protected|override|suspend|inline|open)\s+)*fun\s+(?:<[^>]+>\s+)?([A-Za-z_]\w*)\s*\(")
_BRANCH_TOKENS_RE = re.compile(r"\b(?:if|when|for|while|catch)\b|&&|\|\||\?:")
_STRING_LITERAL_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/")
_LINE_COMMENT_RE = re.compile(r"//.*$")

# Android / Compose / Keypad footgun & layer-boundary rules (Lauren Tan / Dune pattern)
_GLOBAL_SCOPE_OR_RUN_BLOCKING_RE = re.compile(r"\b(?:GlobalScope\s*\.\s*(?:launch|async)|runBlocking)\b")
_UI_TIMING_HACK_RE = re.compile(r"\b(?:Thread\.sleep|postDelayed)\s*\(")
_WORKAROUND_COMMENT_RE = re.compile(r"//\s*(?:HACK|WORKAROUND|QUICK\s*FIX|TEMP(?:ORARY)?\s*FIX)\b", re.IGNORECASE)
_RAW_CLICKABLE_RE = re.compile(r"\.(?:combined)?clickable\s*(?:\(|\{)")
_KEYPAD_FOCUS_HINT_RE = re.compile(r"\b(?:focusable|onKeyEvent|onPreviewKeyEvent|focusRequester|Family[A-Z]\w*)\b")
_UI_DB_IMPORT_RE = re.compile(r"^\s*import\s+(?:androidx\.room\.|android\.database\.|[\w.]+\.data\.db\.|[\w.]*Dao\b)")
_VM_UI_IMPORT_RE = re.compile(r"^\s*import\s+(?:androidx\.compose\.ui\.|androidx\.compose\.material|android\.app\.Activity\b|android\.view\.View\b)")
_NON_ATOMIC_STATEFLOW_COPY_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*\.\s*value\s*=\s*\1\s*\.\s*value\s*\.\s*copy\s*\("
)
_FAMILY_PREFS_OBSERVE_RE = re.compile(r"\bFamilyPreferencesClient\s*\.\s*observe\s*\(")
_FAMILY_PREFS_FIRST_RE = re.compile(
    r"\bFamilyPreferencesClient\s*\.\s*observe\s*\([^)]*\)\s*\.\s*first\s*\("
)
_FLOW_SHARE_RE = re.compile(r"\.\s*(?:shareIn|stateIn)\s*\(")
_SETTINGS_CONSUMER_RE = re.compile(r"\b(?:SettingsStore|SettingsViewModel)\b")
_RUN_TEST_RE = re.compile(r"\brunTest\s*(?:\(|\{)")
_REAL_IO_IN_TEST_RE = re.compile(
    r"\b(?:Dispatchers\.IO|FamilyPreferencesClient\s*\.\s*observe|PreferenceDataStoreFactory)\b"
)
_TITLE_ONLY_AWAIT_RE = re.compile(
    r"\b(?:openBookmarks|openHistory)\s*\(\s*\)"
    r"|\bawaitText\s*\(\s*str\s*\(\s*R\.string\.[A-Za-z_]\w*_title\s*\)\s*\)"
)
_IMMEDIATE_LIST_ACTION_RE = re.compile(
    r"\b(?:key|held|press)\s*\("
    r"|\.\s*(?:performClick|performKeyInput)\s*(?:\(|\{)"
)
_GLOBAL_NAV_KEY_RE = re.compile(r"\bKEYCODE_(?:CALL|BACK)\b")

FORCE_UNWRAP_BLOCKER_THRESHOLD = 4
GOD_FUNC_WARN_LINES = 120
GOD_FUNC_BLOCKER_LINES = 180
GOD_FUNC_WARN_BRANCHES = 16
GOD_FUNC_BLOCKER_BRANCHES = 25


@dataclass(frozen=True)
class SlopFinding:
    rule_id: str
    severity: str       # "blocker" | "warning"
    file: str
    summary: str
    line: int = 0


@dataclass(frozen=True)
class SlopReport:
    passed: bool
    findings: tuple[SlopFinding, ...]
    summary: str

    @property
    def blockers(self) -> tuple[SlopFinding, ...]:
        return tuple(f for f in self.findings if f.severity == "blocker")

    @property
    def warnings(self) -> tuple[SlopFinding, ...]:
        return tuple(f for f in self.findings if f.severity == "warning")


@dataclass
class _FileDiff:
    path: str
    added: list[tuple[int, str]]
    removed: list[str]
    hunks: list[list[tuple[int, str]]]


def _is_test_path(path: str) -> bool:
    low = path.replace("\\", "/").lower()
    return (
        "/src/test/" in low
        or low.startswith("src/test/")
        or "/src/androidtest/" in low
        or low.startswith("src/androidtest/")
        or low.endswith("test.kt")
        or low.endswith("test.java")
        or low.endswith("tests.kt")
        or low.endswith("tests.java")
    )


def _is_code_path(path: str) -> bool:
    low = path.lower()
    return any(low.endswith(ext) for ext in _PROD_EXTS)


def _strip_comments_and_strings(line: str) -> str:
    s = _STRING_LITERAL_RE.sub('""', line)
    s = _BLOCK_COMMENT_RE.sub("", s)
    s = _LINE_COMMENT_RE.sub("", s)
    return s


def _parse_diff(diff_text: str) -> dict[str, _FileDiff]:
    files: dict[str, _FileDiff] = {}
    cur: _FileDiff | None = None
    cur_hunk: list[tuple[int, str]] | None = None
    new_line = 0

    for raw in (diff_text or "").splitlines():
        if raw.startswith("diff --git "):
            cur = None
            cur_hunk = None
            continue
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                cur = None
            else:
                path = target[2:] if target.startswith("b/") else target
                cur = files.setdefault(path, _FileDiff(path=path, added=[], removed=[], hunks=[]))
            cur_hunk = None
            continue
        if raw.startswith("--- "):
            continue
        if raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            new_line = int(m.group(1)) if m else 1
            if cur is not None:
                cur_hunk = []
                cur.hunks.append(cur_hunk)
            continue
        if cur is None:
            continue
        if raw.startswith("+"):
            text = raw[1:]
            cur.added.append((new_line, text))
            if cur_hunk is not None:
                cur_hunk.append((new_line, text))
            new_line += 1
        elif raw.startswith("-"):
            cur.removed.append(raw[1:])
        else:
            new_line += 1
    return files


def _check_swallowed_exceptions(fd: _FileDiff) -> list[SlopFinding]:
    out: list[SlopFinding] = []
    for hunk in fd.hunks:
        i = 0
        n = len(hunk)
        while i < n:
            lineno, line = hunk[i]
            cleaned = _strip_comments_and_strings(line)
            m = _CATCH_OPEN_RE.search(cleaned)
            if not m:
                i += 1
                continue
            rest = m.group(1).strip()
            if rest.startswith("}"):
                out.append(SlopFinding(
                    rule_id="swallowed-exception",
                    severity="blocker",
                    file=fd.path,
                    line=lineno,
                    summary="Empty catch block swallows exception without handling or logging",
                ))
                i += 1
                continue
            if rest == "":
                j = i + 1
                body_has_code = False
                closed = False
                while j < n and j <= i + 8:
                    _, next_line = hunk[j]
                    nc = _strip_comments_and_strings(next_line).strip()
                    if nc == "":
                        j += 1
                        continue
                    if nc.startswith("}"):
                        closed = True
                        break
                    body_has_code = True
                    break
                if closed and not body_has_code:
                    out.append(SlopFinding(
                        rule_id="swallowed-exception",
                        severity="blocker",
                        file=fd.path,
                        line=lineno,
                        summary="Empty or comment-only catch block swallows exception",
                    ))
                    i = j + 1
                    continue
            i += 1
    return out


def _check_god_functions(fd: _FileDiff) -> list[SlopFinding]:
    out: list[SlopFinding] = []
    if not fd.path.lower().endswith(".kt"):
        return out
    for hunk in fd.hunks:
        i = 0
        n = len(hunk)
        while i < n:
            lineno, line = hunk[i]
            m = _FUN_DECL_RE.match(line)
            if not m:
                i += 1
                continue
            fn_name = m.group(1)
            depth = 0
            saw_brace = False
            non_blank = 0
            branches = 0
            j = i
            while j < n:
                _, fline = hunk[j]
                clean = _strip_comments_and_strings(fline)
                if clean.strip():
                    non_blank += 1
                    branches += len(_BRANCH_TOKENS_RE.findall(clean))
                opens = clean.count("{")
                closes = clean.count("}")
                if opens > 0:
                    saw_brace = True
                depth += opens - closes
                j += 1
                if saw_brace and depth <= 0:
                    break
            if saw_brace and depth <= 0:
                if non_blank >= GOD_FUNC_BLOCKER_LINES or branches >= GOD_FUNC_BLOCKER_BRANCHES:
                    out.append(SlopFinding(
                        rule_id="god-function",
                        severity="blocker",
                        file=fd.path,
                        line=lineno,
                        summary=(
                            f"Added function `{fn_name}` is overly complex "
                            f"({non_blank} lines, {branches} branches); decompose into smaller helpers"
                        ),
                    ))
                elif non_blank >= GOD_FUNC_WARN_LINES or branches >= GOD_FUNC_WARN_BRANCHES:
                    out.append(SlopFinding(
                        rule_id="god-function",
                        severity="warning",
                        file=fd.path,
                        line=lineno,
                        summary=(
                            f"Added function `{fn_name}` is large/complex "
                            f"({non_blank} lines, {branches} branches)"
                        ),
                    ))
            i = max(i + 1, j)
    return out


def _check_room_migrations(files: dict[str, _FileDiff]) -> list[SlopFinding]:
    bumped_db_files: list[tuple[str, int]] = []
    for path, fd in files.items():
        if not _is_code_path(path) or _is_test_path(path):
            continue
        removed_versions: set[int] = set()
        added_versions: list[tuple[int, int]] = []
        has_db_hint = any(_ROOM_DB_HINT_RE.search(ln) for _, ln in fd.added) or any(
            _ROOM_DB_HINT_RE.search(ln) for ln in fd.removed
        ) or "database" in path.lower()
        if not has_db_hint:
            continue
        for rln in fd.removed:
            m = _ROOM_VERSION_RE.search(_strip_comments_and_strings(rln))
            if m:
                removed_versions.add(int(m.group(1)))
        for lineno, aln in fd.added:
            m = _ROOM_VERSION_RE.search(_strip_comments_and_strings(aln))
            if m:
                ver = int(m.group(1))
                if removed_versions and ver > min(removed_versions):
                    added_versions.append((lineno, ver))
        if added_versions:
            bumped_db_files.append((path, added_versions[0][0]))

    if not bumped_db_files:
        return []

    has_migration_impl = False
    has_migration_test = False
    for path, fd in files.items():
        if not _is_code_path(path):
            continue
        if _is_test_path(path):
            if "migration" in path.lower() or any(
                "migration" in ln.lower() for _, ln in fd.added
            ):
                has_migration_test = True
        else:
            if any(_MIGRATION_DEF_RE.search(_strip_comments_and_strings(ln)) for _, ln in fd.added):
                has_migration_impl = True

    out: list[SlopFinding] = []
    db_path, db_line = bumped_db_files[0]
    if not has_migration_impl:
        out.append(SlopFinding(
            rule_id="room-migration-missing",
            severity="blocker",
            file=db_path,
            line=db_line,
            summary="Room @Database version bumped without adding a Migration or AutoMigration",
        ))
    if not has_migration_test:
        out.append(SlopFinding(
            rule_id="room-migration-test-missing",
            severity="blocker",
            file=db_path,
            line=db_line,
            summary="Room @Database version bumped without adding or updating a migration test",
        ))
    return out


def check_diff(diff_text: str, files_changed: Sequence[str] = ()) -> SlopReport:
    """Inspect a unified diff for deterministic anti-slop regressions."""
    del files_changed  # parsed directly from diff_text
    files = _parse_diff(diff_text)
    findings: list[SlopFinding] = []

    for path, fd in files.items():
        if not _is_code_path(path):
            continue
        if _is_test_path(path):
            first_observe_line = 0
            first_run_test_line = 0
            has_share = False
            has_settings_consumer = False
            has_real_io = False
            is_kt = path.lower().endswith(".kt")
            for lineno, line in fd.added:
                cleaned = _strip_comments_and_strings(line)
                if _DISABLED_TEST_RE.search(cleaned):
                    findings.append(SlopFinding(
                        rule_id="disabled-or-vacuous-test",
                        severity="blocker",
                        file=path,
                        line=lineno,
                        summary=f"Disabled or vacuous test construct added: `{line.strip()[:80]}`",
                    ))
                if not is_kt:
                    continue
                if (
                    not first_observe_line
                    and _FAMILY_PREFS_OBSERVE_RE.search(cleaned)
                    and not _FAMILY_PREFS_FIRST_RE.search(cleaned)
                ):
                    first_observe_line = lineno
                if _FLOW_SHARE_RE.search(cleaned):
                    has_share = True
                if _SETTINGS_CONSUMER_RE.search(cleaned):
                    has_settings_consumer = True
                if not first_run_test_line and _RUN_TEST_RE.search(cleaned):
                    first_run_test_line = lineno
                if _REAL_IO_IN_TEST_RE.search(cleaned):
                    has_real_io = True
            if is_kt and first_observe_line and has_settings_consumer and not has_share:
                findings.append(SlopFinding(
                    rule_id="unshared-family-prefs-observe",
                    severity="blocker",
                    file=path,
                    line=first_observe_line,
                    summary="Cold `FamilyPreferencesClient.observe()` with `SettingsStore`/`SettingsViewModel` races on Robolectric's `ShadowContentResolver`; wrap with `.shareIn(scope, SharingStarted.Eagerly, replay = 1)` or inject a fake flow",
                ))
            if is_kt and first_run_test_line and has_real_io:
                findings.append(SlopFinding(
                    rule_id="run-test-with-real-io",
                    severity="warning",
                    file=path,
                    line=first_run_test_line,
                    summary="Mixing `runTest` virtual time with real `Dispatchers.IO`/DataStore/`FamilyPreferencesClient.observe` causes flakes on slow CI runners; use `runBlocking` with `withTimeout(...)` or inject a `TestDispatcher`",
                ))
            if is_kt:
                for hunk in fd.hunks:
                    prev_cleaned = ""
                    for lineno, line in hunk:
                        cleaned = _strip_comments_and_strings(line).strip()
                        if not cleaned:
                            continue
                        if (
                            prev_cleaned
                            and _TITLE_ONLY_AWAIT_RE.search(prev_cleaned)
                            and _IMMEDIATE_LIST_ACTION_RE.search(cleaned)
                            and not _GLOBAL_NAV_KEY_RE.search(cleaned)
                        ):
                            findings.append(SlopFinding(
                                rule_id="title-only-await-before-action",
                                severity="warning",
                                file=path,
                                line=lineno,
                                summary="Action immediately after a screen-title wait or `openBookmarks()`/`openHistory()` can race Room/Flow loading on slow CI runners; await the first expected data row first",
                            ))
                        prev_cleaned = cleaned
            continue

        # Production code checks
        findings.extend(_check_swallowed_exceptions(fd))
        findings.extend(_check_god_functions(fd))

        unwrap_count = 0
        first_unwrap_line = 0
        norm_path = path.replace("\\", "/")
        low_path = norm_path.lower()
        is_ui_file = "/ui/" in low_path or low_path.endswith("screen.kt")
        is_vm_file = low_path.endswith("viewmodel.kt")
        first_clickable_line = 0
        has_keypad_focus_hint = any(
            _KEYPAD_FOCUS_HINT_RE.search(_strip_comments_and_strings(ln))
            for _, ln in fd.added
        )

        for lineno, line in fd.added:
            if _BROAD_SUPPRESS_RE.search(line):
                findings.append(SlopFinding(
                    rule_id="broad-suppress",
                    severity="blocker",
                    file=path,
                    line=lineno,
                    summary=f"Broad compiler suppression added in production code: `{line.strip()[:80]}`",
                ))
            if _WORKAROUND_COMMENT_RE.search(line):
                findings.append(SlopFinding(
                    rule_id="workaround-comment",
                    severity="warning",
                    file=path,
                    line=lineno,
                    summary="Workaround/hack comment added; fix the root cause instead of justifying a symptom patch",
                ))
            cleaned = _strip_comments_and_strings(line)
            if _UI_TIMING_HACK_RE.search(cleaned):
                findings.append(SlopFinding(
                    rule_id="ui-timing-hack",
                    severity="blocker",
                    file=path,
                    line=lineno,
                    summary="Do not patch timing/focus races with `Thread.sleep`/`postDelayed`; fix the underlying state transition or `LaunchedEffect` key",
                ))
            if low_path.endswith(".kt"):
                if _GLOBAL_SCOPE_OR_RUN_BLOCKING_RE.search(cleaned):
                    findings.append(SlopFinding(
                        rule_id="global-scope-or-run-blocking",
                        severity="blocker",
                        file=path,
                        line=lineno,
                        summary="Avoid `GlobalScope`/`runBlocking` in production code; use `viewModelScope`, `lifecycleScope`, or `rememberCoroutineScope()`",
                    ))
                if "/ui/" in low_path and _UI_DB_IMPORT_RE.search(cleaned):
                    findings.append(SlopFinding(
                        rule_id="layer-boundary-ui-db",
                        severity="blocker",
                        file=path,
                        line=lineno,
                        summary="UI layer must not import Room/SQLite/DAO directly; expose state through a ViewModel/Repository boundary",
                    ))
                if is_vm_file and _VM_UI_IMPORT_RE.search(cleaned):
                    findings.append(SlopFinding(
                        rule_id="layer-boundary-vm-ui",
                        severity="blocker",
                        file=path,
                        line=lineno,
                        summary="ViewModel must not import Compose UI or Activity/View types; keep ViewModels pure Kotlin and JVM-testable",
                    ))
                if _NON_ATOMIC_STATEFLOW_COPY_RE.search(cleaned):
                    findings.append(SlopFinding(
                        rule_id="non-atomic-stateflow-copy",
                        severity="blocker",
                        file=path,
                        line=lineno,
                        summary="Non-atomic StateFlow read-modify-write (`x.value = x.value.copy(...)`); use `x.update { it.copy(...) }` to avoid losing concurrent updates",
                    ))
                if is_ui_file and not first_clickable_line and _RAW_CLICKABLE_RE.search(cleaned):
                    first_clickable_line = lineno
                c = cleaned.count("!!")
                if c:
                    if not first_unwrap_line:
                        first_unwrap_line = lineno
                    unwrap_count += c

        if first_clickable_line and not has_keypad_focus_hint:
            findings.append(SlopFinding(
                rule_id="touch-only-clickable",
                severity="warning",
                file=path,
                line=first_clickable_line,
                summary="Raw `.clickable()` added without D-pad focus/key handling; use `family-ui` focusable components or pair with `.focusable()` + `onKeyEvent`",
            ))

        if unwrap_count >= FORCE_UNWRAP_BLOCKER_THRESHOLD:
            findings.append(SlopFinding(
                rule_id="excessive-force-unwrap",
                severity="blocker",
                file=path,
                line=first_unwrap_line,
                summary=f"{unwrap_count} non-null assertions (`!!`) added in one production file; handle nulls safely",
            ))

    findings.extend(_check_room_migrations(files))

    blockers = [f for f in findings if f.severity == "blocker"]
    warnings = [f for f in findings if f.severity == "warning"]
    if blockers:
        summary = f"{len(blockers)} anti-slop blocker(s): " + "; ".join(
            f"[{f.rule_id}] {f.file}" for f in blockers[:3]
        )
    elif warnings:
        summary = f"clean ({len(warnings)} maintainability warning(s))"
    else:
        summary = "clean"

    return SlopReport(
        passed=not blockers,
        findings=tuple(findings),
        summary=summary[:300],
    )

