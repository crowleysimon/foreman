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
