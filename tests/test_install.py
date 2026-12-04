"""The install job: builds, the Done-working ritual, and their records.

No device and no Gradle: a stub `gradlew` writes the APK the path convention
expects, and a fake adb answers `get-state` / `pm` / `install` / `uninstall`
from a per-test JSON config. The assertions are about what Install does with
their answers — argv, order, records — never about the stubs' behaviour.
"""
import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import install
import registry
from device import Device
from runner import run_gradle

FAKE_ADB = r"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
cfg_path = {cfg!r}
with open({log!r}, "a") as fh:
    fh.write(" ".join(args) + "\n")
cfg = json.load(open(cfg_path))
if args[:2] == ["-s", "EM1"]:
    args = args[2:]
cfg["calls"] = cfg.get("calls", 0) + 1
json.dump(cfg, open(cfg_path, "w"))
if cfg.get("die_after") and cfg["calls"] > cfg["die_after"]:
    sys.exit(1)
if args[:1] == ["get-state"]:
    print("device")
elif args[:2] == ["shell", "pm"]:
    if cfg.get("pm_fail"):
        sys.exit(1)
    pkg = args[-1]
    if pkg in cfg.get("installed", []):
        print("package:" + pkg)
elif args[:1] == ["install"]:
    if cfg.get("fail_install"):
        print("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]", file=sys.stderr)
        sys.exit(1)
    print("Success")
elif args[:1] == ["uninstall"]:
    print("Success")
else:
    print("fake adb: unhandled " + " ".join(args), file=sys.stderr)
    sys.exit(3)
"""

GRADLEW = """#!/bin/sh
echo "$@" >> "$(dirname "$0")/.gradle-args"
mkdir -p app/build/outputs/apk/debug app/build/outputs/apk/release
touch app/build/outputs/apk/debug/app-debug.apk \
      app/build/outputs/apk/release/app-release.apk
exit {code}
"""


def make_repo(root: Path, name: str, code: int = 0) -> Path:
    repo = root / name
    (repo / "app" / "build" / "outputs").mkdir(parents=True)
    gg = repo / "gradlew"
    gg.write_text(GRADLEW.format(code=code))
    gg.chmod(gg.stat().st_mode | stat.S_IEXEC)
    # Mirrors the real repos: build outputs and Gradle's own bookkeeping are
    # gitignored, so the stub's APK and arg log do not read as a dirty tree.
    (repo / ".gitignore").write_text("app/build/\n.gradle\n.gradle-args\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t",
                    "-c", "user.name=t", "commit", "-qm", "init"], check=True)
    return repo


def app(name: str, repo: Path, pkg: str) -> registry.App:
    return registry.App(name=name, path=repo, package=pkg)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._installs = install.INSTALLS_DIR
        install.INSTALLS_DIR = self.dir / "installs"
        self.repo_a = make_repo(self.dir, "A")
        self.repo_b = make_repo(self.dir, "B")
        self.apps = (app("A", self.repo_a, "com.ex.a"),
                     app("B", self.repo_b, "com.ex.b"))
        self.log = self.dir / "adb.log"
        self.cfg = self.dir / "adb.json"
        self.adb = self.dir / "adb"
        self.write_fake()

    def tearDown(self):
        install.INSTALLS_DIR = self._installs

    def write_fake(self, installed=(), fail_install=False, die_after=0,
                   pm_fail=False):
        self.cfg.write_text(json.dumps({"installed": list(installed),
                                        "fail_install": fail_install,
                                        "die_after": die_after,
                                        "pm_fail": pm_fail}))
        self.adb.write_text(FAKE_ADB.format(cfg=str(self.cfg),
                                            log=str(self.log)))
        self.adb.chmod(self.adb.stat().st_mode | stat.S_IEXEC)

    def device_for(self, name):
        return Device(serial="EM1", adb=self.adb)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def run_job(self, busy=None):
        busy = busy or (lambda name: "")
        job = install.new_job(total=2 * len(self.apps))
        return install.done_working(job, self.apps, self.device_for,
                                    run_gradle, busy)

    def head(self, repo: Path) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True).stdout.strip()

    # ---- paths, builds, the sha ------------------------------------------

    def test_apk_path_maps_the_variant(self):
        self.assertEqual(
            install.apk_path(Path("/r"), "release"),
            Path("/r/app/build/outputs/apk/release/app-release.apk"))
        self.assertEqual(
            install.apk_path(Path("/r"), "debug"),
            Path("/r/app/build/outputs/apk/debug/app-debug.apk"))

    def test_build_names_the_gradle_task_in_the_repo(self):
        step = install.build(self.repo_a, "release", run_gradle)
        self.assertEqual(step.exit_code, 0)
        self.assertIn(":app:assembleRelease",
                      (self.repo_a / ".gradle-args").read_text())

    def test_git_head_reads_the_commit_and_marks_dirt(self):
        head = self.head(self.repo_a)
        self.assertEqual(install.git_head(self.repo_a), head)
        (self.repo_a / "loose.kt").write_text("x")
        self.assertEqual(install.git_head(self.repo_a), head + "+dirty")

    def test_preflight_installs_the_debug_apk_and_returns_head(self):
        pf = install.preflight(self.repo_a, "com.ex.a.debug",
                               self.device_for("A"), run_gradle)
        self.assertTrue(pf.ok, pf.note)
        self.assertEqual(pf.build_sha, self.head(self.repo_a))
        apk = str(self.repo_a / "app/build/outputs/apk/debug/app-debug.apk")
        self.assertTrue(any(c.endswith("install -r " + apk)
                            for c in self.calls()), self.calls())
        (self.repo_a / "loose.kt").write_text("x")
        pf2 = install.preflight(self.repo_a, "com.ex.a.debug",
                                self.device_for("A"), run_gradle)
        self.assertTrue(pf2.ok, pf2.note)
        self.assertTrue(pf2.build_sha.endswith("+dirty"), pf2.build_sha)

    def test_preflight_fails_without_installing_when_the_build_fails(self):
        bad = make_repo(self.dir, "Bad", code=1)
        pf = install.preflight(bad, "com.ex.bad.debug",
                               self.device_for("B"), run_gradle)
        self.assertFalse(pf.ok)
        self.assertIn("build failed", pf.note)
        self.assertFalse(any("install" in c for c in self.calls()),
                         self.calls())

    # ---- the Done-working ritual -----------------------------------------

    def test_done_working_removes_only_installed_debug_copies(self):
        self.write_fake(installed=["com.ex.a.debug"])
        job = self.run_job()
        self.assertTrue(any(c.endswith("uninstall com.ex.a.debug")
                            for c in self.calls()), self.calls())
        self.assertFalse(any("uninstall com.ex.b.debug" in c
                             for c in self.calls()))
        removed = [e for e in job.entries if e.action == "remove-debug"]
        self.assertEqual([(e.app, e.result) for e in removed],
                         [("A", "ok"), ("B", "skipped")])
        self.assertIn("not installed", removed[1].note)

    def test_only_debug_packages_are_ever_uninstalled(self):
        """Review Focus 2: no code path uninstalls a release package."""
        self.write_fake(installed=["com.ex.a.debug", "com.ex.b.debug"])
        self.run_job()
        uninstalls = [c.split()[-1] for c in self.calls() if "uninstall" in c]
        self.assertEqual(uninstalls, ["com.ex.a.debug", "com.ex.b.debug"])
        self.assertTrue(all(p.endswith(".debug") for p in uninstalls))

    def test_done_working_builds_and_installs_every_release(self):
        job = self.run_job()
        installed = [c for c in self.calls() if "install -r" in c]
        for repo in (self.repo_a, self.repo_b):
            self.assertIn(":app:assembleRelease",
                          (repo / ".gradle-args").read_text())
            self.assertTrue(any(
                str(repo / "app/build/outputs/apk/release/app-release.apk") in c
                for c in installed), installed)
        self.assertEqual(job.status, "passed")
        self.assertIn(("A", "install-release", "ok"),
                      [(e.app, e.action, e.result) for e in job.entries])

    def test_a_busy_repo_is_skipped_and_the_rest_proceed(self):
        job = self.run_job(busy=lambda name: "a batch is live" if name == "B" else "")
        b = [e for e in job.entries
             if e.app == "B" and e.action == "install-release"][0]
        self.assertEqual(b.result, "skipped")
        self.assertIn("repo busy: a batch is live", b.note)
        self.assertIn(("A", "install-release", "ok"),
                      [(e.app, e.action, e.result) for e in job.entries])
        self.assertEqual(job.status, "passed")

    def test_a_failed_build_is_recorded_and_the_job_continues(self):
        gg = self.repo_b / "gradlew"
        gg.write_text(GRADLEW.format(code=1))
        gg.chmod(gg.stat().st_mode | stat.S_IEXEC)
        job = self.run_job()
        failed = [e for e in job.entries
                  if e.app == "B" and e.action == "install-release"][0]
        self.assertEqual(failed.result, "failed")
        self.assertIn("build failed", failed.note)
        self.assertEqual(job.status, "failed")
        self.assertIn(("A", "install-release", "ok"),
                      [(e.app, e.action, e.result) for e in job.entries])

    def test_a_failed_install_is_recorded_verbatim(self):
        """Review Focus 5: adb's own words land in the note."""
        self.write_fake(installed=["com.ex.a.debug"], fail_install=True)
        job = self.run_job()
        installs = [e for e in job.entries if e.action == "install-release"]
        self.assertTrue(all(e.result == "failed" for e in installs),
                        [(e.app, e.result) for e in installs])
        self.assertIn("INSTALL_FAILED_UPDATE_INCOMPATIBLE", installs[0].note)

    def test_a_device_that_disappears_aborts_the_phase(self):
        """Review Focus 1: device loss is never read as "not installed"."""
        self.write_fake(installed=["com.ex.a.debug"], die_after=3)
        job = self.run_job()
        self.assertEqual(job.status, "failed")
        self.assertIn("device lost", job.note)
        self.assertEqual([(e.app, e.action) for e in job.entries],
                         [("A", "remove-debug")])

    # ---- records ----------------------------------------------------------

    def test_a_failing_package_list_aborts_as_device_lost(self):
        """Review Focus 1, the leak the review found: a failing `pm` while
        get-state still answers is device death, not "not installed"."""
        self.write_fake(pm_fail=True)
        job = self.run_job()
        self.assertEqual(job.status, "failed")
        self.assertIn("device lost", job.note)
        self.assertEqual(job.entries, ())

    def test_summary_of_names_an_abort_note(self):
        job = install.finish(install.new_job(total=2), "failed",
                             "device lost: adb get-state exited 1")
        self.assertIn("device lost", install.summary_of(job))

    def test_entries_are_written_as_they_complete(self):
        self.write_fake(installed=["com.ex.a.debug"])
        job = self.run_job()
        loaded = install.load(job.id)
        self.assertEqual(loaded.entries, job.entries)
        self.assertEqual(loaded.status, job.status)

    def test_reconcile_marks_a_running_job_interrupted(self):
        job = install.new_job(total=2)
        self.assertEqual(install.reconcile_interrupted(), 1)
        after = install.load(job.id)
        self.assertEqual(after.status, "failed")
        self.assertIn("interrupted", after.note)
        self.assertEqual(install.reconcile_interrupted(), 0)

    def test_latest_picks_the_newest_record(self):
        j1 = install.new_job(total=2)
        j2 = install.new_job(total=2)
        self.assertEqual(install.latest().id, max(j1.id, j2.id))

    def test_job_block_and_summary_read_the_record(self):
        self.write_fake(installed=["com.ex.a.debug"])
        job = self.run_job()
        block = install.job_block(job)
        self.assertEqual(block["total"], 4)
        self.assertEqual(block["done"], len(job.entries))
        self.assertTrue(block["line"].startswith("installing"), block["line"])
        self.assertIn("debug removed", install.summary_of(job))
        self.assertEqual(install.summary_of(install.new_job(total=2)), "")
