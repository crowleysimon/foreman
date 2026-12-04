import json
import tempfile
import unittest
from pathlib import Path

import registry
import significance


class SignificanceTest(unittest.TestCase):
    def test_holds_on_manifest_uses_permission_addition_or_modification(self):
        diff = """diff --git a/app/src/main/AndroidManifest.xml b/app/src/main/AndroidManifest.xml
--- a/app/src/main/AndroidManifest.xml
+++ b/app/src/main/AndroidManifest.xml
@@ -3,4 +3,5 @@
 <manifest xmlns:android="http://schemas.android.com/apk/res/android">
+    <uses-permission android:name="android.permission.INTERNET" />
     <application android:label="@string/app_name" />
 </manifest>
"""
        reasons = significance.check_diff(diff, ["app/src/main/AndroidManifest.xml"])
        self.assertTrue(any("permission" in r.lower() for r in reasons), reasons)

    def test_ignores_manifest_label_or_xml_comments(self):
        diff = """diff --git a/app/src/main/AndroidManifest.xml b/app/src/main/AndroidManifest.xml
--- a/app/src/main/AndroidManifest.xml
+++ b/app/src/main/AndroidManifest.xml
@@ -3,4 +3,5 @@
 <manifest xmlns:android="http://schemas.android.com/apk/res/android">
+    <!-- no <uses-permission> added here -->
+    <application android:label="@string/new_name" />
 </manifest>
"""
        self.assertEqual(significance.check_diff(diff, ["app/src/main/AndroidManifest.xml"]), ())

    def test_holds_on_gradle_or_version_catalog_dependency_and_repo_changes(self):
        toml_diff = """diff --git a/gradle/libs.versions.toml b/gradle/libs.versions.toml
--- a/gradle/libs.versions.toml
+++ b/gradle/libs.versions.toml
@@ -10,2 +10,3 @@
 [libraries]
+okhttp = { module = "com.squareup.okhttp3:okhttp", version = "5.0.0" }
"""
        kts_diff = """diff --git a/app/build.gradle.kts b/app/build.gradle.kts
--- a/app/build.gradle.kts
+++ b/app/build.gradle.kts
@@ -40,2 +40,3 @@
 dependencies {
+    implementation("io.coil-kt:coil:2.7.0")
 }
"""
        repo_diff = """diff --git a/settings.gradle.kts b/settings.gradle.kts
--- a/settings.gradle.kts
+++ b/settings.gradle.kts
@@ -5,2 +5,3 @@
 repositories {
+    maven("https://jitpack.io")
 }
"""
        for diff, path in (
            (toml_diff, "gradle/libs.versions.toml"),
            (kts_diff, "app/build.gradle.kts"),
            (repo_diff, "settings.gradle.kts"),
        ):
            with self.subTest(path=path):
                reasons = significance.check_diff(diff, [path])
                self.assertTrue(any("dependenc" in r.lower() or "build" in r.lower() for r in reasons), reasons)

    def test_ignores_kotlin_or_markdown_lines_mentioning_implementation_or_permissions(self):
        diff = """diff --git a/app/src/main/java/com/crowleysimon/clock/Licenses.kt b/app/src/main/java/com/crowleysimon/clock/Licenses.kt
--- a/app/src/main/java/com/crowleysimon/clock/Licenses.kt
+++ b/app/src/main/java/com/crowleysimon/clock/Licenses.kt
@@ -1,3 +1,5 @@
 // Added via implementation(libs.androidx.room)
+// Does not need <uses-permission android:name="android.permission.INTERNET" />
 val text = "implementation(foo)"
"""
        self.assertEqual(
            significance.check_diff(diff, ["app/src/main/java/com/crowleysimon/clock/Licenses.kt"]),
            (),
        )

    def test_allows_room_schema_version_bumps_migrations_and_datastore_keys(self):
        diff = """diff --git a/app/src/main/java/com/crowleysimon/clock/data/AppDatabase.kt b/app/src/main/java/com/crowleysimon/clock/data/AppDatabase.kt
--- a/app/src/main/java/com/crowleysimon/clock/data/AppDatabase.kt
+++ b/app/src/main/java/com/crowleysimon/clock/data/AppDatabase.kt
@@ -8,4 +8,9 @@
-@Database(entities = [AlarmEntity::class], version = 1, exportSchema = true)
+@Database(entities = [AlarmEntity::class], version = 2, exportSchema = true)
 abstract class AppDatabase : RoomDatabase()
+val MIGRATION_1_2 = object : Migration(1, 2) {
+    override fun migrate(db: SupportSQLiteDatabase) {
+        db.execSQL("ALTER TABLE alarms ADD COLUMN label TEXT NOT NULL DEFAULT ''")
+    }
+}
+val PREF_KEY = stringPreferencesKey("theme_mode")
"""
        self.assertEqual(
            significance.check_diff(
                diff,
                [
                    "app/src/main/java/com/crowleysimon/clock/data/AppDatabase.kt",
                    "app/schemas/com.crowleysimon.clock.data.AppDatabase/2.json",
                ],
            ),
            (),
        )

    def test_holds_on_paths_escaping_repo_or_touching_family(self):
        for bad in ("../family/guidelines.md", "family/ui/FamilyTheme.kt", "/etc/hosts"):
            with self.subTest(bad=bad):
                reasons = significance.check_diff("", [bad])
                self.assertTrue(len(reasons) >= 1, reasons)

    def test_needs_ungranted_permission_walk_detects_manifest_and_permission_files(self):
        self.assertTrue(significance.needs_ungranted_permission_walk(["app/src/main/AndroidManifest.xml"]))
        self.assertTrue(significance.needs_ungranted_permission_walk(["app/src/main/java/x/PermissionGateScreen.kt"]))
        self.assertFalse(significance.needs_ungranted_permission_walk(["app/src/main/java/x/HomeScreen.kt"]))


class RegistryAutoLandTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "foreman.json"

    def test_auto_land_defaults_to_true_and_supports_global_and_per_app_overrides(self):
        self.path.write_text(json.dumps({"apps": {"Clock": {}, "Weather": {"auto_land": False}}}))
        r = registry.load(self.path)
        self.assertTrue(r.auto_land)
        self.assertTrue(r.auto_land_for("Clock"))
        self.assertFalse(r.auto_land_for("Weather"))

        self.path.write_text(json.dumps({
            "auto_land": False,
            "apps": {"Clock": {"auto_land": True}, "Weather": {}},
        }))
        r2 = registry.load(self.path)
        self.assertFalse(r2.auto_land)
        self.assertTrue(r2.auto_land_for("Clock"))
        self.assertFalse(r2.auto_land_for("Weather"))

    def test_non_boolean_auto_land_raises_value_error(self):
        for payload in (
            {"auto_land": "yes", "apps": {}},
            {"auto_land": 1, "apps": {}},
            {"apps": {"Clock": {"auto_land": "false"}}},
        ):
            with self.subTest(payload=payload):
                self.path.write_text(json.dumps(payload))
                with self.assertRaises(ValueError) as ctx:
                    registry.load(self.path)
                self.assertIn("auto_land", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
