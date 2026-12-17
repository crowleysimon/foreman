import unittest

import slop_lint


def _make_diff(path: str, added: list[str], removed: list[str] | None = None) -> str:
    lines = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        "@@ -1,5 +1,10 @@",
    ]
    for r in (removed or []):
        lines.append(f"-{r}")
    for a in added:
        lines.append(f"+{a}")
    return "\n".join(lines) + "\n"


class SlopLintTest(unittest.TestCase):
    def test_clean_diff_passes(self):
        diff = _make_diff(
            "app/src/main/java/com/example/Foo.kt",
            [
                "fun greet(name: String?): String {",
                "    val safe = name ?: return \"\"",
                "    return \"Hello $safe\"",
                "}",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertTrue(rep.passed)
        self.assertEqual(rep.findings, ())

    def test_single_line_empty_catch_is_blocker(self):
        diff = _make_diff(
            "app/src/main/java/com/example/Foo.kt",
            [
                "try {",
                "    doWork()",
                "} catch (e: Exception) {}",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.blockers[0].rule_id, "swallowed-exception")

    def test_multiline_comment_only_catch_is_blocker(self):
        diff = _make_diff(
            "app/src/main/java/com/example/Foo.kt",
            [
                "try {",
                "    doWork()",
                "} catch (e: Exception) {",
                "    // ignore",
                "}",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.blockers[0].rule_id, "swallowed-exception")

    def test_non_empty_catch_passes(self):
        diff = _make_diff(
            "app/src/main/java/com/example/Foo.kt",
            [
                "try {",
                "    doWork()",
                "} catch (e: Exception) {",
                "    Log.w(TAG, \"failed\", e)",
                "}",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertTrue(rep.passed)

    def test_broad_suppress_in_prod_is_blocker(self):
        diff = _make_diff(
            "app/src/main/java/com/example/Foo.kt",
            [
                '@Suppress("UNCHECKED_CAST")',
                "fun cast(x: Any): List<String> = x as List<String>",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.blockers[0].rule_id, "broad-suppress")

    def test_disabled_or_vacuous_test_is_blocker(self):
        diff = _make_diff(
            "app/src/test/java/com/example/FooTest.kt",
            [
                "@Ignore(\"flaky\")",
                "@Test",
                "fun testSomething() {",
                "    assertTrue(true)",
                "}",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        rules = [f.rule_id for f in rep.blockers]
        self.assertEqual(rules.count("disabled-or-vacuous-test"), 2)

    def test_excessive_force_unwraps_is_blocker(self):
        diff = _make_diff(
            "app/src/main/java/com/example/Foo.kt",
            [
                "val a = x!!",
                "val b = y!!",
                "val c = z!!",
                "val d = w!!",
                'val msg = "not a bang!! in string"',
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.blockers[0].rule_id, "excessive-force-unwrap")

    def test_room_version_bump_without_migration_and_test_fails(self):
        diff = _make_diff(
            "app/src/main/java/com/example/AppDatabase.kt",
            ["@Database(entities = [Item::class], version = 2)"],
            removed=["@Database(entities = [Item::class], version = 1)"],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        rules = {f.rule_id for f in rep.blockers}
        self.assertIn("room-migration-missing", rules)
        self.assertIn("room-migration-test-missing", rules)

    def test_room_version_bump_with_migration_and_test_passes(self):
        diff = (
            _make_diff(
                "app/src/main/java/com/example/AppDatabase.kt",
                [
                    "@Database(entities = [Item::class], version = 2)",
                    "val MIGRATION_1_2 = object : Migration(1, 2) {",
                    "    override fun migrate(db: SupportSQLiteDatabase) {}",
                    "}",
                ],
                removed=["@Database(entities = [Item::class], version = 1)"],
            )
            + _make_diff(
                "app/src/test/java/com/example/MigrationTest.kt",
                ["fun testMigration1To2() { assertNotNull(MIGRATION_1_2) }"],
            )
        )
        rep = slop_lint.check_diff(diff)
        self.assertTrue(rep.passed, rep.summary)

    def test_god_function_warns_and_blocks_at_thresholds(self):
        warn_body = ["fun bigHelper(x: Int): Int {"] + [
            f"    if (x == {i}) return {i}" for i in range(18)
        ] + ["    return 0", "}"]
        rep_warn = slop_lint.check_diff(_make_diff("app/src/main/java/com/example/Big.kt", warn_body))
        self.assertTrue(rep_warn.passed)
        self.assertEqual(rep_warn.warnings[0].rule_id, "god-function")

        block_body = ["fun hugeHelper(x: Int): Int {"] + [
            f"    if (x == {i}) return {i}" for i in range(26)
        ] + ["    return 0", "}"]
        rep_block = slop_lint.check_diff(_make_diff("app/src/main/java/com/example/Huge.kt", block_body))
        self.assertFalse(rep_block.passed)
        self.assertEqual(rep_block.blockers[0].rule_id, "god-function")

    def test_footgun_bans_and_layer_boundaries(self):
        diff = (
            _make_diff(
                "app/src/main/java/com/example/ui/HomeScreen.kt",
                [
                    "import androidx.room.RoomDatabase",
                    "// HACK: wait for focus",
                    "fun Home() {",
                    "    GlobalScope.launch { Thread.sleep(50) }",
                    "    Box(Modifier.clickable { })",
                    "}",
                ],
            )
            + _make_diff(
                "app/src/main/java/com/example/HomeViewModel.kt",
                [
                    "import androidx.compose.ui.graphics.Color",
                    "class HomeViewModel",
                ],
            )
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        blocker_rules = {f.rule_id for f in rep.blockers}
        warning_rules = {f.rule_id for f in rep.warnings}
        self.assertIn("layer-boundary-ui-db", blocker_rules)
        self.assertIn("layer-boundary-vm-ui", blocker_rules)
        self.assertIn("global-scope-or-run-blocking", blocker_rules)
        self.assertIn("ui-timing-hack", blocker_rules)
        self.assertIn("workaround-comment", warning_rules)
        self.assertIn("touch-only-clickable", warning_rules)

    def test_non_atomic_stateflow_copy_is_blocker(self):
        diff = _make_diff(
            "app/src/main/java/com/example/SettingsViewModel.kt",
            [
                "private fun markDone() {",
                "    _state.value = _state.value.copy(done = true)",
                "}",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        self.assertEqual([f.rule_id for f in rep.blockers], ["non-atomic-stateflow-copy"])

        safe = _make_diff(
            "app/src/main/java/com/example/SettingsViewModel.kt",
            [
                "private fun markDone() {",
                "    _state.update { it.copy(done = true) }",
                "}",
            ],
        )
        self.assertTrue(slop_lint.check_diff(safe).passed)

    def test_unshared_family_prefs_observe_in_test_is_blocker(self):
        diff = _make_diff(
            "app/src/test/java/com/example/FamilyPreferencesIntegrationTest.kt",
            [
                "val store = SettingsStore(",
                "    prefs = dataStore,",
                "    familyPreferences = FamilyPreferencesClient.observe(context),",
                ")",
            ],
        )
        rep = slop_lint.check_diff(diff)
        self.assertFalse(rep.passed)
        self.assertEqual([f.rule_id for f in rep.blockers], ["unshared-family-prefs-observe"])

        shared = _make_diff(
            "app/src/test/java/com/example/FamilyPreferencesIntegrationTest.kt",
            [
                "val store = SettingsStore(",
                "    prefs = dataStore,",
                "    familyPreferences = FamilyPreferencesClient.observe(context)",
                "        .shareIn(scope, SharingStarted.Eagerly, replay = 1),",
                ")",
            ],
        )
        self.assertTrue(slop_lint.check_diff(shared).passed)

    def test_run_test_with_real_io_and_title_only_await_warn(self):
        diff = (
            _make_diff(
                "app/src/test/java/com/example/OpmlViewModelTest.kt",
                [
                    "fun retry() = runTest {",
                    "    val scope = CoroutineScope(Dispatchers.IO)",
                    "}",
                ],
            )
            + _make_diff(
                "app/src/test/java/com/example/BookmarksFlowTest.kt",
                [
                    "fun openFirst() {",
                    "    openBookmarks()",
                    "    key(KeyEvent.KEYCODE_DPAD_CENTER)",
                    "    openHistory()",
                    "    key(KeyEvent.KEYCODE_BACK)",
                    "}",
                ],
            )
        )
        rep = slop_lint.check_diff(diff)
        self.assertTrue(rep.passed)
        warning_rules = [f.rule_id for f in rep.warnings]
        self.assertEqual(warning_rules.count("run-test-with-real-io"), 1)
        self.assertEqual(warning_rules.count("title-only-await-before-action"), 1)


if __name__ == "__main__":
    unittest.main()

