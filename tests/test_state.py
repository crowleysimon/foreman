"""The absent/unparseable distinction. Ported from sweep/state.py."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import appstate


class ReadJsonTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "thing.json"

    def test_absent_returns_the_default(self):
        self.assertEqual(appstate.read_json(self.path, {"a": 1}), {"a": 1})
        self.assertEqual(appstate.read_json(self.dir / "nope.json", []), [])

    def test_valid_json_is_returned(self):
        self.path.write_text('{"k": [1, 2]}', encoding="utf-8")
        self.assertEqual(appstate.read_json(self.path, {}), {"k": [1, 2]})

    def test_unparseable_raises_naming_the_file(self):
        self.path.write_text('{"k": ', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            appstate.read_json(self.path, {})
        self.assertIn("thing.json", str(ctx.exception))

    def test_wrong_container_raises(self):
        self.path.write_text('{"k": 1}', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            appstate.read_json(self.path, [], want=list)
        self.assertIn("thing.json", str(ctx.exception))

    def test_a_truncated_file_never_reads_as_empty(self):
        self.path.write_text('[{"kind": "dismiss"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            appstate.read_json(self.path, [])


class WriteJsonTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "thing.json"

    def test_round_trips(self):
        appstate.write_json(self.path, {"a": [1, 2]})
        self.assertEqual(json.loads(self.path.read_text()), {"a": [1, 2]})

    def test_replaces_the_whole_file(self):
        self.path.write_text('{"old": true, "gone": 1}', encoding="utf-8")
        appstate.write_json(self.path, {"new": 1})
        self.assertEqual(json.loads(self.path.read_text()), {"new": 1})

    def test_leaves_no_temp_files_behind(self):
        appstate.write_json(self.path, {"a": 1})
        leftovers = [p.name for p in self.dir.iterdir() if p.name != "thing.json"]
        self.assertEqual(leftovers, [])

    def test_write_is_visible_after_a_read(self):
        appstate.write_json(self.path, {"a": 1})
        self.assertEqual(appstate.read_json(self.path, {}), {"a": 1})

    def test_write_json_calls_fsync_before_replace(self):
        order = []
        orig_fsync = os.fsync
        orig_replace = os.replace

        def spy_fsync(fd):
            order.append("fsync")
            return orig_fsync(fd)

        def spy_replace(src, dst):
            order.append("replace")
            return orig_replace(src, dst)

        with mock.patch("os.fsync", side_effect=spy_fsync), \
                mock.patch("os.replace", side_effect=spy_replace):
            appstate.write_json(self.path, {"durable": True})

        self.assertEqual(order, ["fsync", "replace"])


class DataDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clean_root = self.tmp / "clean_root"
        self.clean_root.mkdir()
        self.orig_root = appstate.FOREMAN_ROOT
        self.orig_env = os.environ.get("FOREMAN_DATA_DIR")
        self.orig_xdg = os.environ.get("XDG_DATA_HOME")
        self.orig_override = getattr(appstate, "_DATA_DIR_OVERRIDE", None)
        self.orig_runs = appstate.RUNS_DIR
        self.orig_decisions = appstate.DECISIONS_DIR
        appstate.FOREMAN_ROOT = self.clean_root
        os.environ.pop("FOREMAN_DATA_DIR", None)
        os.environ.pop("XDG_DATA_HOME", None)
        if hasattr(appstate, "set_data_dir"):
            appstate.set_data_dir(None)

    def tearDown(self):
        appstate.FOREMAN_ROOT = self.orig_root
        if self.orig_env is None:
            os.environ.pop("FOREMAN_DATA_DIR", None)
        else:
            os.environ["FOREMAN_DATA_DIR"] = self.orig_env
        if self.orig_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self.orig_xdg
        if hasattr(appstate, "set_data_dir"):
            appstate.set_data_dir(self.orig_override)
        appstate.RUNS_DIR = self.orig_runs
        appstate.DECISIONS_DIR = self.orig_decisions

    def test_foreman_data_dir_env_overrides_legacy_and_xdg(self):
        (self.clean_root / "foreman.json").write_text("{}", encoding="utf-8")
        override = self.tmp / "env_data"
        xdg = self.tmp / "xdg"
        os.environ["FOREMAN_DATA_DIR"] = str(override)
        os.environ["XDG_DATA_HOME"] = str(xdg)
        self.assertEqual(appstate.data_dir(), override)
        self.assertEqual(appstate.data_path("runs", "r1"), override / "runs" / "r1")

    def test_xdg_default_on_clean_root(self):
        xdg = self.tmp / "xdg_home"
        os.environ["XDG_DATA_HOME"] = str(xdg)
        self.assertEqual(appstate.data_dir(), xdg / "foreman")

        os.environ.pop("XDG_DATA_HOME", None)
        self.assertEqual(appstate.data_dir(), Path.home() / ".local" / "share" / "foreman")

    def test_auto_fallback_when_legacy_foreman_json_exists(self):
        (self.clean_root / "foreman.json").write_text("{}", encoding="utf-8")
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "xdg")
        self.assertEqual(appstate.data_dir(), self.clean_root)

    def test_auto_fallback_when_legacy_runs_dir_exists(self):
        (self.clean_root / "runs").mkdir()
        os.environ["XDG_DATA_HOME"] = str(self.tmp / "xdg")
        self.assertEqual(appstate.data_dir(), self.clean_root)

    def test_set_data_dir_updates_globals_and_none_clears(self):
        target = self.tmp / "explicit"
        os.environ["FOREMAN_DATA_DIR"] = str(self.tmp / "env_data")
        got = appstate.set_data_dir(target)
        self.assertEqual(got, target)
        self.assertEqual(appstate.DATA_DIR, target)
        self.assertEqual(appstate.RUNS_DIR, target / "runs")
        self.assertEqual(appstate.DECISIONS_DIR, target / "decisions")
        self.assertEqual(appstate.data_dir(), target)

        cleared = appstate.set_data_dir(None)
        self.assertEqual(cleared, self.tmp / "env_data")
        self.assertEqual(appstate.DATA_DIR, self.tmp / "env_data")


class FileLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.orig_override = getattr(appstate, "_DATA_DIR_OVERRIDE", None)
        self.orig_runs = appstate.RUNS_DIR
        self.orig_decisions = appstate.DECISIONS_DIR
        appstate.set_data_dir(self.tmp)

    def tearDown(self):
        if hasattr(appstate, "set_data_dir"):
            appstate.set_data_dir(self.orig_override)
        appstate.RUNS_DIR = self.orig_runs
        appstate.DECISIONS_DIR = self.orig_decisions

    def test_file_lock_creates_lock_under_data_dir_and_serializes_threads(self):
        inside = 0
        max_inside = 0
        lock = threading.Lock()
        errors = []

        def worker():
            nonlocal inside, max_inside
            try:
                for _ in range(5):
                    with appstate.file_lock("shared-test"):
                        with lock:
                            inside += 1
                            max_inside = max(max_inside, inside)
                        time.sleep(0.005)
                        with lock:
                            inside -= 1
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(max_inside, 1)
        self.assertTrue((self.tmp / ".locks" / "shared-test.lock").is_file())


class PermissionsTest(unittest.TestCase):
    def test_read_only_permissions_denies_shell_and_deduplicates_extra_dirs(self):
        repo = Path("/tmp/repo")
        guide_dir = appstate.guidelines_path().parent
        out_dir = Path("/tmp/data/out")
        perms = appstate.read_only_permissions(
            repo,
            extra_dirs=(out_dir, out_dir, repo, guide_dir),
        )
        self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, perms)
        self.assertFalse(
            any(r.get("action") == "shell" and r.get("effect") == "allow" for r in perms),
            f"read_only_permissions must not allow shell: {perms}",
        )
        ext_list = [r["resource"] for r in perms if r.get("action") == "external_directory"]
        self.assertEqual(len(ext_list), len(set(ext_list)), f"duplicate external_directory: {ext_list}")
        self.assertEqual(
            set(ext_list),
            {str(repo / "*"), str(guide_dir / "*"), str(out_dir / "*")},
        )
        actions = {r["action"] for r in perms if r.get("effect") == "allow"}
        self.assertTrue({"read", "glob", "grep"}.issubset(actions))

    def test_coding_permissions_deduplicates_extra_dirs(self):
        wt = Path("/tmp/wt")
        guide_dir = appstate.guidelines_path().parent
        bdir = Path("/tmp/data/runs/autoland-1")
        perms = appstate.coding_permissions(wt, extra_dirs=(bdir, bdir, wt, guide_dir))
        ext_list = [r["resource"] for r in perms if r.get("action") == "external_directory"]
        self.assertEqual(len(ext_list), len(set(ext_list)), f"duplicate external_directory: {ext_list}")
        self.assertEqual(
            set(ext_list),
            {str(wt / "*"), str(guide_dir / "*"), str(bdir / "*")},
        )
        self.assertIn({"action": "shell", "resource": "*", "effect": "allow"}, perms)

    def test_probe_permissions_omits_shell_deny_and_scopes_adb_and_grants(self):
        repo = Path("/tmp/repo")
        walk = Path("/tmp/data/runs/walk-1")

        # 1-/2-arg backward compatibility: no serial -> no adb rules, no shell deny
        base = appstate.probe_permissions(repo)
        with_walk = appstate.probe_permissions(repo, walk)
        self.assertFalse(
            any(r.get("action") == "shell" and r.get("effect") == "deny" for r in base),
            f"probe_permissions must not include shell deny: {base}",
        )
        self.assertFalse(
            any("adb" in r.get("resource", "") for r in with_walk if r.get("action") == "shell")
        )
        walkctl_rules = [r for r in with_walk if r.get("action") == "shell" and "walkctl.py" in r.get("resource", "")]
        self.assertTrue(walkctl_rules)

        # serial provided, adb_bin blank -> falls back to appstate.ADB_DEFAULT, allow_grant=False
        diag = appstate.probe_permissions(
            repo, walk, serial="emulator-5554", debug_pkg="com.ex.app.debug", allow_grant=False,
        )
        shell_allow = {r["resource"] for r in diag if r.get("action") == "shell" and r.get("effect") == "allow"}
        self.assertIn(f"{appstate.ADB_DEFAULT} -s emulator-5554 shell logcat -d*", shell_allow)
        self.assertIn(f"{appstate.ADB_DEFAULT} -s emulator-5554 shell dumpsys *", shell_allow)
        self.assertFalse(any("pm grant" in res or "appops set" in res for res in shell_allow))
        self.assertFalse(any(r.get("action") == "shell" and r.get("effect") == "deny" for r in diag))

        # allow_grant=True with debug_pkg -> adds pm grant and appops set
        granted = appstate.probe_permissions(
            repo,
            walk,
            adb_bin="/opt/android/adb",
            serial="emulator-5554",
            debug_pkg="com.ex.app.debug",
            allow_grant=True,
        )
        granted_allow = {r["resource"] for r in granted if r.get("action") == "shell" and r.get("effect") == "allow"}
        self.assertIn("/opt/android/adb -s emulator-5554 shell logcat -d*", granted_allow)
        self.assertIn("/opt/android/adb -s emulator-5554 shell dumpsys *", granted_allow)
        self.assertIn("/opt/android/adb -s emulator-5554 shell pm grant com.ex.app.debug *", granted_allow)
        self.assertIn(
            "/opt/android/adb -s emulator-5554 shell appops set com.ex.app.debug MANAGE_EXTERNAL_STORAGE allow",
            granted_allow,
        )

        # allow_grant=True without debug_pkg -> omits pm grant / appops set
        no_pkg = appstate.probe_permissions(
            repo, walk, adb_bin="/opt/android/adb", serial="emulator-5554", debug_pkg="", allow_grant=True,
        )
        no_pkg_allow = {r["resource"] for r in no_pkg if r.get("action") == "shell" and r.get("effect") == "allow"}
        self.assertFalse(any("pm grant" in res or "appops set" in res for res in no_pkg_allow))


class StoreModuleTest(unittest.TestCase):
    def test_timestamp_and_numeric_coercion_helpers(self):
        from datetime import datetime, timedelta, timezone
        import store

        dt = datetime(2026, 10, 5, 12, 30, 45, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(store.utc_stamp(dt), "2026-10-05T10:30:45Z")
        self.assertRegex(store.utc_stamp(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        self.assertEqual(store.parse_iso("2026-10-05T10:30:45Z"), datetime(2026, 10, 5, 10, 30, 45, tzinfo=timezone.utc))
        self.assertEqual(store.parse_iso("2026-10-05T12:30:45+02:00"), datetime(2026, 10, 5, 10, 30, 45, tzinfo=timezone.utc))
        self.assertEqual(store.parse_iso("2026-10-05T10:30:45"), datetime(2026, 10, 5, 10, 30, 45, tzinfo=timezone.utc))
        self.assertIsNone(store.parse_iso(""))
        self.assertIsNone(store.parse_iso("not-a-timestamp"))

        self.assertEqual(store.iso_from_ms(1700000000000), "2023-11-14T22:13:20Z")
        self.assertEqual(store.iso_from_ms(0), "")
        self.assertEqual(store.iso_from_ms("bad"), "")

        self.assertEqual(store.safe_int(42), 42)
        self.assertEqual(store.safe_int(-5), 0)
        self.assertEqual(store.safe_int(True), 0)
        self.assertEqual(store.safe_int("bad"), 0)

        self.assertEqual(store.safe_float(12.5), 12.5)
        self.assertEqual(store.safe_float(150.0, max_value=100.0), 100.0)
        self.assertEqual(store.safe_float(-1.0), 0.0)
        self.assertEqual(store.safe_float(float("nan")), 0.0)
        self.assertEqual(store.safe_float(True), 0.0)

    def test_json_dir_store_resolves_dir_dynamically_and_filters_unknown_keys(self):
        import dataclasses
        import store

        @dataclasses.dataclass(frozen=True)
        class Rec:
            id: str
            val: int = 1

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            active_dir = root / "d1"
            s = store.JsonDirStore(lambda: active_dir, Rec, label="rec", filter_unknown=True)

            s.save(Rec(id="a", val=2))
            self.assertTrue((root / "d1" / "a.json").is_file())
            self.assertEqual(s.load("a"), Rec(id="a", val=2))

            # Unknown extra keys are ignored when filter_unknown=True
            (root / "d1" / "b.json").write_text('{"id": "b", "val": 3, "future_field": true}', encoding="utf-8")
            self.assertEqual(s.load("b"), Rec(id="b", val=3))

            # Corrupt JSON raises ValueError naming file; load_all collects into bad
            (root / "d1" / "bad.json").write_text("{corrupt", encoding="utf-8")
            (root / "d1" / ".tmp-x.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                s.load("bad")
            good, bad = s.load_all()
            self.assertEqual([r.id for r in good], ["a", "b"])
            self.assertEqual(bad, ["bad"])

            # Rebinding active_dir is picked up immediately at call time
            active_dir = root / "d2"
            self.assertEqual(s.list_ids(), [])
            s.save(Rec(id="c", val=9))
            self.assertEqual(s.list_ids(), ["c"])
            self.assertEqual(s.list_ids(directory=root / "d1"), ["a", "b", "bad"])
            self.assertEqual(s.load("a", directory=root / "d1"), Rec(id="a", val=2))
