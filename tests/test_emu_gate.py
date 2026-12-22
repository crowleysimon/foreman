import tempfile
import unittest
from pathlib import Path

import emulator
from device import DeviceError, Refusal
from proof import Step
from tests.test_checker import _write_bundle

import emu_gate


class _FakeDevice:
    def __init__(self, serial: str = "emulator-5554", installed_pkgs: set[str] | None = None):
        self.serial = serial
        self.installed_pkgs = set(installed_pkgs or ())
        self.calls: list[tuple] = []
        self.fail_install = False

    def run(self, *args: str, timeout: int = 60) -> str:
        self.calls.append(args)
        if args and args[0] == "install" and self.fail_install:
            raise DeviceError("adb install exited 1: INSTALL_FAILED")
        return ""

    def installed(self, pkg: str) -> bool:
        self.calls.append(("installed", pkg))
        return pkg in self.installed_pkgs

    def install(self, apk: Path) -> None:
        self.calls.append(("install_plain", str(apk)))
        if self.fail_install:
            raise DeviceError("adb install exited 1: INSTALL_FAILED")

    def uninstall(self, pkg: str) -> None:
        self.calls.append(("uninstall", pkg))
        self.installed_pkgs.discard(pkg)


class _FakeClient:
    def __init__(self, on_prompt=None):
        self.on_prompt = on_prompt
        self.sessions: dict[str, dict] = {}
        self.interrupted: list[str] = []
        self._seq = 0

    def create_session(self, repo_path, title, model=None, permissions=None):
        self._seq += 1
        sid = f"ses_{self._seq}"
        self.sessions[sid] = {
            "title": title,
            "prompts": [],
            "messages": [],
            "outcome": "succeeded",
            "permissions": permissions or [],
        }
        return sid

    def prompt(self, sid, text):
        s = self.sessions[sid]
        s["prompts"].append(text)
        s["messages"].append({"type": "user", "text": text})
        if self.on_prompt:
            self.on_prompt(sid, text, s)

    def messages(self, sid):
        return self.sessions[sid]["messages"]

    def forms(self, sid, ok404=False):
        return []

    def permissions(self, sid, ok404=False):
        return []

    def interrupt(self, sid):
        self.interrupted.append(sid)


class EmuGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo_path = self.tmp / "Files"
        (self.repo_path / "app" / "src" / "main").mkdir(parents=True)
        (self.repo_path / "app" / "src" / "main" / "AndroidManifest.xml").write_text(
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
            '<uses-permission android:name="android.permission.MANAGE_EXTERNAL_STORAGE" />'
            "</manifest>",
            encoding="utf-8",
        )
        apk_dir = self.repo_path / "app" / "build" / "outputs" / "apk" / "debug"
        apk_dir.mkdir(parents=True)
        self.apk = apk_dir / "app-debug.apk"
        self.apk.write_bytes(b"fake-apk")

    def _ok_gradle(self, argv, cwd):
        return Step(command=" ".join(argv), exit_code=0, stdout="BUILD SUCCESSFUL", stderr="")

    def test_strictly_uses_emu_serial_boots_if_offline_and_retries_prepare_once(self):
        serials_seen: list[str] = []
        dev = _FakeDevice()
        connect_attempts = {"n": 0}
        boots: list[str] = []
        prepares: list[str] = []
        sanity_calls: list[bool] = []

        def fake_connect(serial: str):
            serials_seen.append(serial)
            connect_attempts["n"] += 1
            if connect_attempts["n"] == 1:
                raise Refusal("no device attached for serial emulator-5554")
            return dev

        def fake_boot(serial: str):
            boots.append(serial)

        def fake_prepare(serial: str):
            prepares.append(serial)
            return dev

        def fake_sanity(d, smoke: bool = False):
            sanity_calls.append(smoke)
            if smoke and len([x for x in sanity_calls if x]) == 1:
                return [("ime-is-tt9", False, "default IME is gboard")]
            return [("geometry", True, "640x960 @ 320 dpi"), ("ime-is-tt9", True, "tt9")]

        def on_prompt(sid, text, s):
            # Extract run dir written in brief and populate a passing bundle
            for line in text.splitlines():
                if "autoland-Files-" in line and "/shots/" in line:
                    start = line.index(str(self.tmp))
                    end = line.index("/shots/")
                    bdir = Path(line[start:end])
                    _write_bundle(
                        bdir,
                        app="Files",
                        xmls={
                            "0001-home.xml": (
                                '<hierarchy><node text="Files" resource-id="screen-header" '
                                'package="com.crowleysimon.files.debug" bounds="[0,48][640,116]" />'
                                '<node text="" resource-id="hint-bar" '
                                'package="com.crowleysimon.files.debug" bounds="[0,884][640,960]" />'
                                "</hierarchy>"
                            )
                        },
                    )
                    break
            s["messages"].append({"type": "idle", "outcome": "succeeded"})

        out = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            _FakeClient(on_prompt=on_prompt),
            {"providerID": "deepseek", "id": "deepseek-v4-pro"},
            self._ok_gradle,
            commits=[{"sha": "a1b2c3d", "subject": "fix: list focus"}],
            task_summaries=["Fix empty folder focus"],
            files_changed=["app/src/main/java/com/crowleysimon/files/HomeScreen.kt"],
            runs_dir=self.tmp,
            connect_fn=fake_connect,
            boot_fn=fake_boot,
            prepare_fn=fake_prepare,
            sanity_fn=fake_sanity,
            poll_interval_s=0.01,
        )
        self.assertEqual(out.status, "passed", out.note)
        self.assertTrue(all(s == emulator.EMU_SERIAL for s in serials_seen))
        self.assertEqual(boots, [emulator.EMU_SERIAL])
        self.assertEqual(len(prepares), 2)

        # If sanity keeps failing even after prepare retry -> infra_failed
        out_infra = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            _FakeClient(),
            None,
            self._ok_gradle,
            commits=[{"sha": "a1b2c3d", "subject": "fix"}],
            task_summaries=[],
            files_changed=[],
            runs_dir=self.tmp,
            connect_fn=lambda s: dev,
            boot_fn=fake_boot,
            prepare_fn=fake_prepare,
            sanity_fn=lambda d, smoke=False: [("ime-is-tt9", False, "broken")],
            poll_interval_s=0.01,
        )
        self.assertEqual(out_infra.status, "infra_failed")

    def test_install_for_walk_grants_permissions_and_appops_unless_ungranted_requested(self):
        dev_grant = _FakeDevice(installed_pkgs={"com.crowleysimon.files.debug"})
        pf = emu_gate.install_for_walk(
            self.repo_path, "com.crowleysimon.files.debug", dev_grant, self._ok_gradle, grant_permissions=True
        )
        self.assertTrue(pf.ok)
        self.assertIn(("uninstall", "com.crowleysimon.files.debug"), dev_grant.calls)
        self.assertTrue(any(c[:3] == ("install", "-r", "-g") for c in dev_grant.calls), dev_grant.calls)
        self.assertIn(
            ("shell", "appops", "set", "com.crowleysimon.files.debug", "MANAGE_EXTERNAL_STORAGE", "allow"),
            dev_grant.calls,
        )

        dev_plain = _FakeDevice()
        pf2 = emu_gate.install_for_walk(
            self.repo_path, "com.crowleysimon.files.debug", dev_plain, self._ok_gradle, grant_permissions=False
        )
        self.assertTrue(pf2.ok)
        self.assertTrue(any(c[0] == "install_plain" for c in dev_plain.calls), dev_plain.calls)
        self.assertFalse(any("appops" in c for c in dev_plain.calls))

    def test_build_failure_is_failed_while_device_error_is_infra_failed(self):
        dev = _FakeDevice()
        bad_build = lambda argv, cwd: Step(command="gradlew", exit_code=1, stdout="Compile error", stderr="")
        out_code = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            _FakeClient(),
            None,
            bad_build,
            commits=[{"sha": "1111111", "subject": "feat"}],
            task_summaries=[],
            files_changed=["app/src/main/java/Home.kt"],
            runs_dir=self.tmp,
            connect_fn=lambda s: dev,
            sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
        )
        self.assertEqual(out_code.status, "failed")

        dev.fail_install = True
        out_dev = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            _FakeClient(),
            None,
            self._ok_gradle,
            commits=[{"sha": "1111111", "subject": "feat"}],
            task_summaries=[],
            files_changed=["app/src/main/java/Home.kt"],
            runs_dir=self.tmp,
            connect_fn=lambda s: dev,
            sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
        )
        self.assertEqual(out_dev.status, "infra_failed")

    def test_walk_brief_is_blind_and_adapts_to_permission_flow_exception(self):
        brief = emu_gate.walk_brief(
            "Clock",
            "emulator-5554",
            self.tmp / "out",
            self.repo_path,
            "com.crowleysimon.clock.debug",
            "deadbeef",
            [{"sha": "deadbee", "subject": "fix: timer focus"}],
            ["Ensure DirectionDown leaves timer field"],
            ["app/src/main/java/TimerScreen.kt"],
            ungranted_first=True,
        )
        self.assertIn("emulator-5554", brief)
        self.assertIn("com.crowleysimon.clock.debug", brief)
        self.assertIn("TimerScreen.kt", brief)
        self.assertIn("/xml/", brief)
        self.assertIn("ungranted", brief.lower())

    def test_walk_timeout_interrupts_session_and_returns_infra_failed(self):
        dev = _FakeDevice()
        client = _FakeClient()  # never emits idle -> times out
        out = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            client,
            None,
            self._ok_gradle,
            commits=[{"sha": "1111111", "subject": "feat"}],
            task_summaries=[],
            files_changed=["app/src/main/java/Home.kt"],
            runs_dir=self.tmp,
            connect_fn=lambda s: dev,
            sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
            timeout_s=0.03,
        )
        self.assertEqual(out.status, "infra_failed")
        self.assertEqual(len(client.interrupted), 1)

    def test_transient_404_when_session_alive_retries_and_fatal_error_interrupts(self):
        from opencode_client import ServiceError
        dev = _FakeDevice()

        class _TransientClient(_FakeClient):
            def __init__(self, on_prompt):
                super().__init__(on_prompt=on_prompt)
                self.msg_calls = 0

            def session(self, sid):
                return {"id": sid}

            def messages(self, sid):
                self.msg_calls += 1
                if self.msg_calls == 1:
                    raise ServiceError(404, "transient 404")
                return super().messages(sid)

        def on_prompt(sid, text, s):
            for line in text.splitlines():
                if "autoland-Files-" in line and "/shots/" in line:
                    start = line.index(str(self.tmp))
                    end = line.index("/shots/")
                    bdir = Path(line[start:end])
                    _write_bundle(
                        bdir,
                        app="Files",
                        xmls={
                            "0001-home.xml": (
                                '<hierarchy><node text="Files" package="com.crowleysimon.files.debug" bounds="[0,0][640,960]" /></hierarchy>'
                            )
                        },
                    )
                    break
            s["messages"].append({"type": "idle", "outcome": "succeeded"})

        tc = _TransientClient(on_prompt)
        out = emu_gate.run_emu_gate(
            "Files", self.repo_path, "com.crowleysimon.files", tc, None, self._ok_gradle,
            commits=[{"sha": "111", "subject": "fix"}], task_summaries=[], files_changed=["Home.kt"],
            runs_dir=self.tmp, connect_fn=lambda s: dev, sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
        )
        self.assertEqual(out.status, "passed", out.note)
        self.assertIn(("shell", "cmd", "uimode", "night", "no"), dev.calls)

        class _DeadClient(_FakeClient):
            def session(self, sid):
                raise ServiceError(404, "gone")

            def messages(self, sid):
                raise ServiceError(500, "boom")

        dc = _DeadClient()
        out_err = emu_gate.run_emu_gate(
            "Files", self.repo_path, "com.crowleysimon.files", dc, None, self._ok_gradle,
            commits=[{"sha": "111", "subject": "fix"}], task_summaries=[], files_changed=["Home.kt"],
            runs_dir=self.tmp, connect_fn=lambda s: dev, sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
        )
        self.assertEqual(out_err.status, "infra_failed")
        self.assertEqual(len(dc.interrupted), 1)

    def test_bundle_valid_only_and_post_emu_sanity_classify_as_infra_failed(self):
        dev = _FakeDevice()

        def on_prompt_bad_keys(sid, text, s):
            for line in text.splitlines():
                if "autoland-Files-" in line and "/shots/" in line:
                    start = line.index(str(self.tmp))
                    end = line.index("/shots/")
                    bdir = Path(line[start:end])
                    _write_bundle(
                        bdir,
                        app="Files",
                        xmls={
                            "0001-home.xml": (
                                '<hierarchy><node text="Files" package="com.crowleysimon.files.debug" bounds="[0,0][640,960]" /></hierarchy>'
                            )
                        },
                    )
                    (bdir / "keys.ndjson").write_text(
                        '{"t": 5.0, "keyCode": 20, "repeatCount": 0, "route": "Probe"}\n'
                        '{"t": 0.0, "keyCode": 20, "repeatCount": 0, "route": "Probe"}\n',
                        encoding="utf-8",
                    )
                    break
            s["messages"].append({"type": "idle", "outcome": "succeeded"})

        c1 = _FakeClient(on_prompt=on_prompt_bad_keys)
        out1 = emu_gate.run_emu_gate(
            "Files", self.repo_path, "com.crowleysimon.files", c1, None, self._ok_gradle,
            commits=[{"sha": "111", "subject": "fix"}], task_summaries=[], files_changed=["Home.kt"],
            runs_dir=self.tmp, connect_fn=lambda s: dev, sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
        )
        self.assertEqual(out1.status, "infra_failed", out1.note)
        self.assertIn("bundle-valid", out1.note)

    def test_acquire_emulator_lease_writes_and_cleans_metadata_and_syncs_emu_lock(self):
        import json
        import appstate

        orig_data = appstate.data_dir()
        appstate.set_data_dir(self.tmp / "data")
        try:
            meta_path = appstate.data_path("locks", "emu-emulator-5554.json")
            self.assertIsNone(emu_gate.emulator_busy(emulator.EMU_SERIAL))
            with emu_gate.acquire_emulator_lease(emulator.EMU_SERIAL, "unit-test", blocking=False):
                self.assertTrue(emu_gate.EMU_LOCK.locked())
                self.assertTrue(meta_path.is_file())
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(meta["owner"], "unit-test")
                self.assertIsInstance(meta["pid"], int)
                self.assertTrue(meta.get("started_at"))
                self.assertIn("unit-test", emu_gate.emulator_busy(emulator.EMU_SERIAL) or "")
                with self.assertRaises(BlockingIOError):
                    with emu_gate.acquire_emulator_lease(emulator.EMU_SERIAL, "second", blocking=False):
                        pass
            self.assertFalse(emu_gate.EMU_LOCK.locked())
            self.assertFalse(meta_path.exists())
            self.assertIsNone(emu_gate.emulator_busy(emulator.EMU_SERIAL))

            with emu_gate.EMU_LOCK:
                self.assertIsNotNone(emu_gate.emulator_busy(emulator.EMU_SERIAL))
                with self.assertRaises(BlockingIOError):
                    with emu_gate.acquire_emulator_lease(emulator.EMU_SERIAL, "blocked", blocking=False):
                        pass
        finally:
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_refuses_with_infra_failed_when_active_probe_owns_emulator(self):
        import appstate
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            probe.save(probe.Probe(
                id="Clock-active",
                app="Clock",
                session_id="ses_probe",
                status="running",
                note="",
                question=None,
                started="2026-12-22T00:00:00Z",
                bundle="probe-Clock-1",
                serial=emulator.EMU_SERIAL,
            ))
            busy = emu_gate.emulator_busy(emulator.EMU_SERIAL)
            self.assertIsNotNone(busy)
            self.assertIn("Clock-active", busy)

            connect_called = []
            out = emu_gate.run_emu_gate(
                "Files",
                self.repo_path,
                "com.crowleysimon.files",
                _FakeClient(),
                None,
                self._ok_gradle,
                commits=[{"sha": "111", "subject": "fix"}],
                task_summaries=[],
                files_changed=["Home.kt"],
                runs_dir=self.tmp,
                connect_fn=lambda s: connect_called.append(s),
                boot_fn=lambda s: connect_called.append(("boot", s)),
                prepare_fn=lambda s: connect_called.append(("prepare", s)),
                sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                poll_interval_s=0.01,
            )
            self.assertEqual(out.status, "infra_failed")
            self.assertEqual(connect_called, [])
            self.assertIn("Clock-active", out.note)
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_refuses_with_infra_failed_when_external_flock_holds_emulator(self):
        import json
        import subprocess
        import sys
        import appstate

        orig_data = appstate.data_dir()
        import probe
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        lock_path = appstate.data_path("locks", "emu-emulator-5554.lock")
        meta_path = appstate.data_path("locks", "emu-emulator-5554.json")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, sys; "
                    f"fh = open({str(lock_path)!r}, 'a+'); "
                    "fcntl.flock(fh.fileno(), fcntl.LOCK_EX); "
                    "print('LOCKED', flush=True); "
                    "sys.stdin.readline()"
                ),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout.readline().strip() == "LOCKED"
            meta_path.write_text(
                json.dumps({"owner": "cli-adaptive-probe", "pid": holder.pid, "started_at": "2026-12-22T00:00:00Z"}),
                encoding="utf-8",
            )
            busy = emu_gate.emulator_busy(emulator.EMU_SERIAL)
            self.assertIsNotNone(busy)
            self.assertIn("cli-adaptive-probe", busy)

            connect_called = []
            out = emu_gate.run_emu_gate(
                "Files",
                self.repo_path,
                "com.crowleysimon.files",
                _FakeClient(),
                None,
                self._ok_gradle,
                commits=[{"sha": "111", "subject": "fix"}],
                task_summaries=[],
                files_changed=["Home.kt"],
                runs_dir=self.tmp,
                connect_fn=lambda s: connect_called.append(s),
                sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                poll_interval_s=0.01,
            )
            self.assertEqual(out.status, "infra_failed")
            self.assertEqual(connect_called, [])
            self.assertIn("cli-adaptive-probe", out.note)
        finally:
            if holder.stdin:
                holder.stdin.write("\n")
                holder.stdin.flush()
            holder.wait(timeout=5)
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_landing_default_clean_skips_emulator_uninstall_when_busy(self):
        from unittest.mock import patch
        import appstate
        import landing
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            probe.save(probe.Probe(
                id="Notes-active",
                app="Notes",
                session_id="ses_n",
                status="running",
                note="",
                question=None,
                started="2026-12-22T00:00:00Z",
                bundle="probe-Notes-1",
                serial=emulator.EMU_SERIAL,
            ))
            with patch.object(landing, "connect", side_effect=AssertionError("must not touch emulator")):
                landing.default_clean(self.repo_path, "com.crowleysimon.files")
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_fuzz_and_roam_acquire_emulator_lease_when_targeting_emu_serial(self):
        from unittest.mock import patch
        import appstate
        import fuzz
        import roam

        orig_data = appstate.data_dir()
        orig_runs = appstate.RUNS_DIR
        appstate.set_data_dir(self.tmp / "data")
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            dev = _FakeDevice(serial=emulator.EMU_SERIAL)
            with emu_gate.acquire_emulator_lease(emulator.EMU_SERIAL, "other", blocking=False):
                with self.assertRaises(BlockingIOError):
                    fuzz.run_fuzz(dev, "com.crowleysimon.files.debug", steps=1, settle_s=0)
                with patch.object(roam, "connect", side_effect=AssertionError("must not connect")):
                    with self.assertRaises(Refusal):
                        roam.roam(
                            "Files", self.repo_path, "com.crowleysimon.files.debug",
                            "MainActivity", appstate.RUNS_DIR / "roam-1",
                            Path("adb"), emulator.EMU_SERIAL, None,
                        )
        finally:
            appstate.RUNS_DIR = orig_runs
            appstate.set_data_dir(orig_data)

    def test_concurrent_run_emu_gate_calls_serialize_and_both_succeed(self):
        import threading
        import appstate
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            repo_b = self.tmp / "Clock"
            (repo_b / "app" / "src" / "main").mkdir(parents=True)
            (repo_b / "app" / "src" / "main" / "AndroidManifest.xml").write_text(
                "<manifest/>", encoding="utf-8"
            )
            apk_b = repo_b / "app" / "build" / "outputs" / "apk" / "debug"
            apk_b.mkdir(parents=True)
            (apk_b / "app-debug.apk").write_bytes(b"fake-apk")

            first_entered = threading.Event()
            release_first = threading.Event()
            active_lock = threading.Lock()
            in_flight = {"n": 0, "max": 0}
            results: dict[str, emu_gate.EmuOutcome] = {}

            def make_client(repo_name: str, pkg: str):
                def on_prompt(sid, text, s):
                    with active_lock:
                        in_flight["n"] += 1
                        in_flight["max"] = max(in_flight["max"], in_flight["n"])
                    try:
                        if repo_name == "Files":
                            first_entered.set()
                            release_first.wait(timeout=5)
                        for line in text.splitlines():
                            if f"autoland-{repo_name}-" in line and "/shots/" in line:
                                start = line.index(str(self.tmp))
                                end = line.index("/shots/")
                                bdir = Path(line[start:end])
                                _write_bundle(
                                    bdir,
                                    app=repo_name,
                                    xmls={
                                        "0001-home.xml": (
                                            f'<hierarchy><node text="{repo_name}" '
                                            f'package="{pkg}.debug" bounds="[0,0][640,960]" /></hierarchy>'
                                        )
                                    },
                                )
                                break
                    finally:
                        with active_lock:
                            in_flight["n"] -= 1
                    s["messages"].append({"type": "idle", "outcome": "succeeded"})

                return _FakeClient(on_prompt=on_prompt)

            def run_repo(repo_name: str, rpath: Path, pkg: str):
                results[repo_name] = emu_gate.run_emu_gate(
                    repo_name,
                    rpath,
                    pkg,
                    make_client(repo_name, pkg),
                    None,
                    self._ok_gradle,
                    commits=[{"sha": "111", "subject": "fix"}],
                    task_summaries=[],
                    files_changed=["Home.kt"],
                    runs_dir=self.tmp,
                    connect_fn=lambda s: _FakeDevice(),
                    sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                    poll_interval_s=0.01,
                )

            t1 = threading.Thread(
                target=run_repo, args=("Files", self.repo_path, "com.crowleysimon.files")
            )
            t2 = threading.Thread(
                target=run_repo, args=("Clock", repo_b, "com.crowleysimon.clock")
            )
            t1.start()
            self.assertTrue(first_entered.wait(timeout=5))
            t2.start()
            # Give t2 a moment to hit the held emu_gate:Files lease and wait on it.
            threading.Event().wait(0.08)
            release_first.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertEqual(in_flight["max"], 1)
            self.assertEqual(results["Files"].status, "passed", results["Files"].note)
            self.assertEqual(results["Clock"].status, "passed", results["Clock"].note)
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_waits_for_internal_clean_lease_and_succeeds(self):
        import threading
        import appstate
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            def on_prompt(sid, text, s):
                for line in text.splitlines():
                    if "autoland-Files-" in line and "/shots/" in line:
                        start = line.index(str(self.tmp))
                        end = line.index("/shots/")
                        bdir = Path(line[start:end])
                        _write_bundle(
                            bdir,
                            app="Files",
                            xmls={
                                "0001-home.xml": (
                                    '<hierarchy><node text="Files" '
                                    'package="com.crowleysimon.files.debug" bounds="[0,0][640,960]" /></hierarchy>'
                                )
                            },
                        )
                        break
                s["messages"].append({"type": "idle", "outcome": "succeeded"})

            clean_held = threading.Event()
            release_clean = threading.Event()

            def hold_clean():
                with emu_gate.acquire_emulator_lease(
                    emulator.EMU_SERIAL, "clean:com.crowleysimon.clock", blocking=False
                ):
                    clean_held.set()
                    release_clean.wait(timeout=5)

            t_clean = threading.Thread(target=hold_clean)
            t_clean.start()
            self.assertTrue(clean_held.wait(timeout=5))

            def releaser():
                threading.Event().wait(0.08)
                release_clean.set()

            threading.Thread(target=releaser).start()
            out = emu_gate.run_emu_gate(
                "Files",
                self.repo_path,
                "com.crowleysimon.files",
                _FakeClient(on_prompt=on_prompt),
                None,
                self._ok_gradle,
                commits=[{"sha": "111", "subject": "fix"}],
                task_summaries=[],
                files_changed=["Home.kt"],
                runs_dir=self.tmp,
                connect_fn=lambda s: _FakeDevice(),
                sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                poll_interval_s=0.01,
            )
            t_clean.join(timeout=5)
            self.assertEqual(out.status, "passed", out.note)
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_immediately_refuses_external_and_probe_owners(self):
        import time
        import appstate
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            for owner in (
                "adaptive_probe:Files",
                "fuzz:com.crowleysimon.files.debug",
                "roam:Files",
                "hunt:Clock",
                "probe-start:Clock",
            ):
                connect_called = []
                start = time.monotonic()
                with emu_gate.acquire_emulator_lease(emulator.EMU_SERIAL, owner, blocking=False):
                    out = emu_gate.run_emu_gate(
                        "Files",
                        self.repo_path,
                        "com.crowleysimon.files",
                        _FakeClient(),
                        None,
                        self._ok_gradle,
                        commits=[{"sha": "111", "subject": "fix"}],
                        task_summaries=[],
                        files_changed=["Home.kt"],
                        runs_dir=self.tmp,
                        connect_fn=lambda s: connect_called.append(s),
                        sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                        poll_interval_s=0.01,
                    )
                elapsed = time.monotonic() - start
                self.assertEqual(out.status, "infra_failed", owner)
                self.assertEqual(connect_called, [], owner)
                self.assertIn(owner, out.note)
                self.assertLess(elapsed, 0.5, f"{owner} should refuse immediately, took {elapsed:.3f}s")
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_aborts_wait_if_active_probe_takes_priority(self):
        import threading
        import time
        import appstate
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            held = threading.Event()
            release = threading.Event()

            def holder():
                with emu_gate.acquire_emulator_lease(
                    emulator.EMU_SERIAL, "emu_gate:Clock", blocking=False
                ):
                    held.set()
                    release.wait(timeout=5)

            t = threading.Thread(target=holder)
            t.start()
            self.assertTrue(held.wait(timeout=5))

            def start_probe():
                threading.Event().wait(0.05)
                probe.save(probe.Probe(
                    id="Notes-urgent",
                    app="Notes",
                    session_id="ses_u",
                    status="running",
                    note="",
                    question=None,
                    started="2026-12-22T00:00:00Z",
                    bundle="probe-Notes-u",
                    serial=emulator.EMU_SERIAL,
                ))

            threading.Thread(target=start_probe).start()
            t0 = time.monotonic()
            out = emu_gate.run_emu_gate(
                "Files",
                self.repo_path,
                "com.crowleysimon.files",
                _FakeClient(),
                None,
                self._ok_gradle,
                commits=[{"sha": "111", "subject": "fix"}],
                task_summaries=[],
                files_changed=["Home.kt"],
                runs_dir=self.tmp,
                connect_fn=lambda s: _FakeDevice(),
                sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                poll_interval_s=0.01,
            )
            elapsed = time.monotonic() - t0
            release.set()
            t.join(timeout=5)
            self.assertEqual(out.status, "infra_failed")
            self.assertIn("Notes-urgent", out.note)
            self.assertLess(elapsed, 1.0)
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_times_out_waiting_on_stuck_internal_holder(self):
        import threading
        from unittest.mock import patch
        import appstate
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            held = threading.Event()
            release = threading.Event()

            def holder():
                with emu_gate.acquire_emulator_lease(
                    emulator.EMU_SERIAL, "emu_gate:Clock", blocking=False
                ):
                    held.set()
                    release.wait(timeout=5)

            t = threading.Thread(target=holder)
            t.start()
            self.assertTrue(held.wait(timeout=5))
            try:
                with patch.object(emu_gate, "INTERNAL_WAIT_TIMEOUT_S", 0.15, create=True):
                    out = emu_gate.run_emu_gate(
                        "Files",
                        self.repo_path,
                        "com.crowleysimon.files",
                        _FakeClient(),
                        None,
                        self._ok_gradle,
                        commits=[{"sha": "111", "subject": "fix"}],
                        task_summaries=[],
                        files_changed=["Home.kt"],
                        runs_dir=self.tmp,
                        connect_fn=lambda s: _FakeDevice(),
                        sanity_fn=lambda d, smoke=False: [("ok", True, "")],
                        poll_interval_s=0.01,
                    )
            finally:
                release.set()
                t.join(timeout=5)
            self.assertEqual(out.status, "infra_failed")
            self.assertIn("emu_gate:Clock", out.note)
            self.assertIn("timed out", out.note)
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_landing_default_clean_waits_briefly_for_sibling_clean_lease(self):
        import threading
        from unittest.mock import patch
        import appstate
        import landing
        import probe

        orig_data = appstate.data_dir()
        orig_pdir = probe.PROBES_DIR
        appstate.set_data_dir(self.tmp / "data")
        probe.PROBES_DIR = self.tmp / "data" / "probes"
        try:
            clean_repo = self.tmp / "CleanOnly"
            clean_repo.mkdir()
            dev = _FakeDevice(installed_pkgs={"com.crowleysimon.files.debug"})
            held = threading.Event()
            release = threading.Event()

            def holder():
                with emu_gate.acquire_emulator_lease(
                    emulator.EMU_SERIAL, "clean:com.crowleysimon.clock", blocking=False
                ):
                    held.set()
                    release.wait(timeout=5)

            t = threading.Thread(target=holder)
            t.start()
            self.assertTrue(held.wait(timeout=5))

            def releaser():
                threading.Event().wait(0.08)
                release.set()

            threading.Thread(target=releaser).start()
            with patch.object(landing, "connect", return_value=dev):
                landing.default_clean(clean_repo, "com.crowleysimon.files")
            t.join(timeout=5)
            self.assertIn(("uninstall", "com.crowleysimon.files.debug"), dev.calls)
        finally:
            probe.PROBES_DIR = orig_pdir
            appstate.set_data_dir(orig_data)

    def test_run_emu_gate_uses_scoped_probe_permissions_without_wildcard_shell(self):
        import appstate

        dev = _FakeDevice()
        client = _FakeClient()
        out = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            client,
            None,
            self._ok_gradle,
            commits=[{"sha": "111", "subject": "fix"}],
            task_summaries=[],
            files_changed=["Home.kt"],
            runs_dir=self.tmp,
            connect_fn=lambda s: dev,
            sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
            timeout_s=0.03,
        )
        self.assertEqual(len(client.sessions), 1)
        perms = next(iter(client.sessions.values()))["permissions"]
        walk_dir = self.tmp / out.bundle
        expected = appstate.probe_permissions(
            self.repo_path,
            walk_dir,
            adb_bin=appstate.ADB_DEFAULT,
            serial=emulator.EMU_SERIAL,
            debug_pkg="com.crowleysimon.files.debug",
            allow_grant=False,
        )
        self.assertEqual(perms, expected)
        self.assertNotIn(appstate.development_permission(), perms)
        self.assertFalse(any(r.get("action") == "shell" and r.get("effect") == "deny" for r in perms))
        shell_rules = [r for r in perms if r.get("action") == "shell" and r.get("effect") == "allow"]
        self.assertTrue(shell_rules)
        self.assertFalse(
            any(r.get("resource") == "*" for r in shell_rules),
            f"emu_gate must not grant wildcard shell: {perms}",
        )
        shell_res = {r.get("resource", "") for r in shell_rules}
        self.assertIn(f"{appstate.ADB_DEFAULT} -s {emulator.EMU_SERIAL} shell logcat -d*", shell_res)
        self.assertIn(f"{appstate.ADB_DEFAULT} -s {emulator.EMU_SERIAL} shell dumpsys *", shell_res)
        self.assertFalse(any("pm grant" in r or "appops set" in r for r in shell_res))
        ext = {r["resource"] for r in perms if r.get("action") == "external_directory"}
        self.assertEqual(
            ext,
            {
                str(self.repo_path / "*"),
                str(appstate.guidelines_path().parent / "*"),
                str(walk_dir / "*"),
            },
        )

    def test_run_emu_gate_allows_grant_rules_only_when_ungranted_first(self):
        import appstate

        dev = _FakeDevice()
        client = _FakeClient()
        out = emu_gate.run_emu_gate(
            "Files",
            self.repo_path,
            "com.crowleysimon.files",
            client,
            None,
            self._ok_gradle,
            commits=[{"sha": "111", "subject": "feat: permission"}],
            task_summaries=[],
            files_changed=["app/src/main/AndroidManifest.xml"],
            runs_dir=self.tmp,
            connect_fn=lambda s: dev,
            sanity_fn=lambda d, smoke=False: [("ok", True, "")],
            poll_interval_s=0.01,
            timeout_s=0.03,
        )
        self.assertEqual(len(client.sessions), 1)
        perms = next(iter(client.sessions.values()))["permissions"]
        walk_dir = self.tmp / out.bundle
        expected = appstate.probe_permissions(
            self.repo_path,
            walk_dir,
            adb_bin=appstate.ADB_DEFAULT,
            serial=emulator.EMU_SERIAL,
            debug_pkg="com.crowleysimon.files.debug",
            allow_grant=True,
        )
        self.assertEqual(perms, expected)
        shell_res = {r.get("resource", "") for r in perms if r.get("action") == "shell" and r.get("effect") == "allow"}
        self.assertIn(
            f"{appstate.ADB_DEFAULT} -s {emulator.EMU_SERIAL} shell pm grant com.crowleysimon.files.debug *",
            shell_res,
        )
        self.assertIn(
            f"{appstate.ADB_DEFAULT} -s {emulator.EMU_SERIAL} shell appops set com.crowleysimon.files.debug MANAGE_EXTERNAL_STORAGE allow",
            shell_res,
        )


if __name__ == "__main__":
    unittest.main()
