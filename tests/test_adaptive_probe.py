"""Unit tests for adaptive_probe XML parsing, action planning, and DFS traversal."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import adaptive_probe as ap


SAMPLE_CALENDAR_DAY_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node package="com.crowleysimon.calendar.debug" resource-id="screen-header" bounds="[0,56][640,127]">
    <node package="com.crowleysimon.calendar.debug" text="Calendar (dev)" bounds="[24,68][284,115]" />
    <node package="com.crowleysimon.calendar.debug" text="Sat 12 Dec" bounds="[284,77][411,105]" />
  </node>
  <node package="com.crowleysimon.calendar.debug" text="Agenda" selected="false" bounds="[28,115][218,211]" />
  <node package="com.crowleysimon.calendar.debug" text="Day" selected="true" bounds="[224,115][415,211]" />
  <node package="com.crowleysimon.calendar.debug" text="Month" selected="false" bounds="[421,115][612,211]" />
  <node package="com.crowleysimon.calendar.debug" text="1 Team Standup" bounds="[16,252][624,348]" />
  <node package="com.crowleysimon.calendar.debug" resource-id="hint-bar" bounds="[0,790][640,960]">
    <node package="com.crowleysimon.calendar.debug" text="Up" bounds="[197,810][223,840]" />
    <node package="com.crowleysimon.calendar.debug" text="Tabs" bounds="[245,811][297,839]" />
    <node package="com.crowleysimon.calendar.debug" text="Call" bounds="[337,811][378,839]" />
    <node package="com.crowleysimon.calendar.debug" text="New" bounds="[400,811][448,839]" />
    <node package="com.crowleysimon.calendar.debug" text="*" bounds="[488,810][514,840]" />
    <node package="com.crowleysimon.calendar.debug" text="More" bounds="[536,811][592,839]" />
    <node package="com.crowleysimon.calendar.debug" text="#" bounds="[41,863][55,891]" />
    <node package="com.crowleysimon.calendar.debug" text="Today" bounds="[78,863][145,891]" />
  </node>
</hierarchy>
"""

SAMPLE_CONFIRM_DELETE_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node package="com.crowleysimon.calendar.debug" text="Delete event?" bounds="[53,351][320,405]" />
  <node package="com.crowleysimon.calendar.debug" text="This removes the event from your calendar." bounds="[53,437][587,473]" />
  <node package="com.crowleysimon.calendar.debug" text="Delete" bounds="[484,551][563,587]" />
  <node package="com.crowleysimon.calendar.debug" text="Cancel" focused="true" bounds="[334,551][420,587]" />
</hierarchy>
"""


def test_parse_screen_extracts_tabs_hints_and_numbered_items():
    st = ap.parse_screen(SAMPLE_CALENDAR_DAY_XML, "com.crowleysimon.calendar.debug")
    assert st.header_title == "Calendar (dev)"
    assert st.selected_tab == "Day"
    assert st.tabs == ("Agenda", "Day", "Month")
    assert st.up_to_tabs is True
    assert st.numbered_items == (("1", "Team Standup"),)
    assert set(st.hint_keys) == {"call", "star", "hash"}
    assert st.is_dialog is False
    assert st.oob_count == 0


def test_parse_screen_detects_destructive_confirm_dialog():
    st = ap.parse_screen(SAMPLE_CONFIRM_DELETE_XML, "com.crowleysimon.calendar.debug")
    assert st.is_dialog is True
    assert st.is_destructive_dialog is True
    assert ap.plan_actions(st, depth=1) == []


def test_plan_actions_puts_up_right_tab_switch_last():
    st = ap.parse_screen(SAMPLE_CALENDAR_DAY_XML, "com.crowleysimon.calendar.debug")
    actions = ap.plan_actions(st, depth=0)
    keys = [k for _, k in actions]
    assert ("1",) in keys
    assert ("star",) in keys
    assert ("call",) in keys
    assert ("hash",) in keys
    assert keys[-1] == ("up", "right")


class _FakeDriver:
    """In-memory state machine for testing explore_driver without ADB."""

    def __init__(self, states: dict[str, ap.ScreenState], transitions: dict[tuple[str, tuple[str, ...]], str]):
        self.states = states
        self.transitions = transitions
        self.cur = "home"
        self.captured: list[tuple[str, str]] = []
        self.finished = False

    def init(self) -> ap.ScreenState:
        return self.states[self.cur]

    def read(self) -> ap.ScreenState:
        return self.states[self.cur]

    def press(self, *keys: str) -> ap.ScreenState:
        nxt = self.transitions.get((self.cur, keys))
        if nxt is not None:
            self.cur = nxt
        return self.states[self.cur]

    def capture(self, label: str, note: str, *, dark: bool = True) -> None:
        self.captured.append((label, note))

    def relaunch(self) -> ap.ScreenState:
        self.cur = "home"
        return self.states[self.cur]

    def finish(self) -> None:
        self.finished = True


def _mk_state(name: str, *, tabs=(), selected_tab="", numbered=(), hints=(), destructive=False) -> ap.ScreenState:
    return ap.ScreenState(
        pkg="com.test.app", perm_dialog=False, is_dialog=destructive,
        is_destructive_dialog=destructive, header_title="" if destructive else name,
        header_subtitle="", tabs=tabs, selected_tab=selected_tab,
        numbered_items=numbered, hint_keys=hints, up_to_tabs=False,
        oob_count=0, signature=f"sig:{name}", label=name, all_texts=(name,),
    )


def test_explore_driver_visits_tabs_menus_and_does_not_confirm_destructive_dialog():
    states = {
        "home": _mk_state("home", tabs=("Home", "Tab2"), selected_tab="Home", hints=("star",)),
        "more": _mk_state("more", numbered=(("1", "Settings"), ("2", "Delete all"))),
        "settings": _mk_state("settings"),
        "confirm_delete": _mk_state("confirm-delete", destructive=True),
        "tab2": _mk_state("tab2", tabs=("Home", "Tab2"), selected_tab="Tab2"),
    }
    transitions = {
        ("home", ("star",)): "more",
        ("home", ("right",)): "tab2",
        ("more", ("1",)): "settings",
        ("more", ("2",)): "confirm_delete",
        ("more", ("back",)): "home",
        ("settings", ("back",)): "more",
        ("confirm_delete", ("back",)): "more",
        ("confirm_delete", ("ok",)): "wiped",  # must never be called!
        ("tab2", ("right",)): "home",
    }
    drv = _FakeDriver(states, transitions)
    labels, oob = ap.explore_driver(drv, "com.test.app", max_states=10, max_depth=3)
    assert drv.finished is True
    assert oob == 0
    assert set(labels) == {"home", "more", "settings", "confirm-delete", "tab2"}


def test_settings_skips_inline_toggles_and_keeps_subscreens():
    xml_before = """<?xml version='1.0' encoding='UTF-8' ?>
    <hierarchy>
      <node package="com.test.app" resource-id="screen-header" bounds="[0,56][640,127]">
        <node package="com.test.app" text="Settings" bounds="[24,68][174,115]" />
      </node>
      <node package="com.test.app" text="1 Night mode: On" bounds="[16,142][600,184]" />
      <node package="com.test.app" text="2 Licences" bounds="[16,214][600,256]" />
    </hierarchy>"""
    xml_after = xml_before.replace("1 Night mode: On", "1 Night mode: Off")
    s1 = ap.parse_screen(xml_before, "com.test.app")
    s2 = ap.parse_screen(xml_after, "com.test.app")
    assert s1.signature == s2.signature
    keys = [k for _, k in ap.plan_actions(s1, depth=1)]
    assert ("1",) not in keys
    assert ("2",) in keys


def test_run_app_probe_acquires_emulator_lease_and_refuses_when_busy(tmp_path, monkeypatch):
    import json
    import subprocess
    import appstate
    import emu_gate
    import emulator
    import harness
    import probe
    import registry
    import pytest

    monkeypatch.setattr(registry, "CONFIG_PATH", tmp_path / "foreman.json")
    monkeypatch.setattr(probe, "PROBES_DIR", tmp_path / "probes")
    orig_data = appstate.data_dir()
    orig_runs = appstate.RUNS_DIR
    appstate.set_data_dir(tmp_path / "data")
    appstate.RUNS_DIR = tmp_path / "runs"
    app_dir = tmp_path / "Clock"
    app_dir.mkdir()
    subprocess.run(["git", "-C", str(app_dir), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(app_dir), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(app_dir), "config", "user.name", "t"], check=True)
    (app_dir / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(app_dir), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(app_dir), "commit", "-qm", "init"], check=True)
    registry.CONFIG_PATH.write_text(json.dumps({
        "apps": {"Clock": {"path": str(app_dir), "package": "com.crowleysimon.clock"}},
    }), encoding="utf-8")

    try:
        # 1) Refuses when emulator-5554 lease is already held
        explore_calls = []

        def fake_explore(driver, pkg, **kwargs):
            explore_calls.append(driver.out_dir)
            harness.build_sample(driver.out_dir, app="Clock", source="probe")
            return ["home"], 0

        monkeypatch.setattr(ap, "explore_driver", fake_explore)
        with emu_gate.acquire_emulator_lease(emulator.EMU_SERIAL, "other-owner", blocking=False):
            with pytest.raises(BlockingIOError):
                ap.run_app_probe("Clock", serial=emulator.EMU_SERIAL)
        assert explore_calls == []

        # 2) Acquires lease while exploring and releases afterward
        lease_seen = []

        def spy_explore(driver, pkg, **kwargs):
            lease_seen.append((
                emu_gate.EMU_LOCK.locked(),
                emu_gate.emulator_busy(emulator.EMU_SERIAL),
            ))
            harness.build_sample(driver.out_dir, app="Clock", source="probe")
            return ["home"], 0

        monkeypatch.setattr(ap, "explore_driver", spy_explore)
        res = ap.run_app_probe("Clock", serial=emulator.EMU_SERIAL)
        assert res.app == "Clock"
        assert len(lease_seen) == 1
        assert lease_seen[0][0] is True
        assert "adaptive_probe:Clock" in (lease_seen[0][1] or "")
        assert emu_gate.EMU_LOCK.locked() is False
        assert emu_gate.emulator_busy(emulator.EMU_SERIAL) is None
    finally:
        appstate.RUNS_DIR = orig_runs
        appstate.set_data_dir(orig_data)


def test_adaptive_probe_uses_device_and_public_walkctl_and_registry_debug_package(tmp_path, monkeypatch):
    import json
    import subprocess
    import appstate
    import harness
    import probe
    import registry
    import walkctl

    src = Path(ap.__file__).read_text(encoding="utf-8")
    assert "walkctl._adb_run" not in src
    assert "walkctl._dump_xml" not in src
    assert "registry.debug_package(" in src

    calls = []

    class _FakeDev:
        def __init__(self, serial, adb):
            calls.append(("device", serial, str(adb)))

        def force_stop(self, pkg):
            calls.append(("force_stop", pkg))

        def uiautomator_text(self):
            calls.append(("uiautomator_text",))
            return SAMPLE_CALENDAR_DAY_XML

        def launch_monkey(self, pkg):
            calls.append(("launch_monkey", pkg))

    sub_calls = []

    def fake_call(self, *args):
        sub_calls.append(args)
        return subprocess.CompletedProcess(["python3", "walkctl.py", *args], 0, "", "")

    monkeypatch.setattr(ap, "Device", _FakeDev)
    monkeypatch.setattr(ap.WalkctlDriver, "_call", fake_call)
    monkeypatch.setattr(walkctl, "press_keys", lambda out_dir, keys: (calls.append(("press_keys", tuple(keys))), SAMPLE_CALENDAR_DAY_XML)[1])
    monkeypatch.setattr(ap.time, "sleep", lambda _s: None)

    drv = ap.WalkctlDriver(tmp_path / "run", "Calendar", "com.crowleysimon.calendar.debug", "abc", "EM1", "/bin/adb")
    st = drv.init()
    assert st.header_title == "Calendar (dev)"
    drv.press("down")
    drv.capture("day-view", "Day view captured", dark=True)
    drv.relaunch()
    drv.finish()

    assert ("force_stop", "com.crowleysimon.calendar.debug") in calls
    assert ("uiautomator_text",) in calls
    assert ("press_keys", ("down",)) in calls
    assert ("launch_monkey", "com.crowleysimon.calendar.debug") in calls
    cap_call = next(c for c in sub_calls if c[0] == "capture")
    assert "--route" in cap_call and "day-view" in cap_call

    # Also verify run_app_probe delegates debug package naming to registry.debug_package
    monkeypatch.setattr(registry, "CONFIG_PATH", tmp_path / "foreman.json")
    monkeypatch.setattr(probe, "PROBES_DIR", tmp_path / "probes")
    orig_data = appstate.data_dir()
    orig_runs = appstate.RUNS_DIR
    appstate.set_data_dir(tmp_path / "data")
    appstate.RUNS_DIR = tmp_path / "runs"
    app_dir = tmp_path / "Notes"
    app_dir.mkdir()
    subprocess.run(["git", "-C", str(app_dir), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(app_dir), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(app_dir), "config", "user.name", "t"], check=True)
    (app_dir / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(app_dir), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(app_dir), "commit", "-qm", "init"], check=True)
    registry.CONFIG_PATH.write_text(json.dumps({
        "apps": {"Notes": {"path": str(app_dir), "package": "com.crowleysimon.notes"}},
    }), encoding="utf-8")
    seen_pkgs = []

    def spy_dbg(pkg):
        seen_pkgs.append(pkg)
        return pkg + ".debug"

    monkeypatch.setattr(registry, "debug_package", spy_dbg)
    monkeypatch.setattr(
        ap, "explore_driver",
        lambda driver, pkg, **kw: (harness.build_sample(driver.out_dir, app="Notes", source="probe"), (["home"], 0))[1],
    )
    try:
        ap.run_app_probe("Notes", serial="EM-OTHER")
    finally:
        appstate.RUNS_DIR = orig_runs
        appstate.set_data_dir(orig_data)
    assert seen_pkgs == ["com.crowleysimon.notes"]
