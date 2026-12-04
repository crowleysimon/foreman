"""Assemble a run bundle from raw recorded artifacts.

This is the only module that reads unvalidated input. Everything downstream
reads a bundle through bundle.read_bundle and can assume the contract.

Key events come from `adb shell getevent -t` on the real handset. The Linux
input code for a given physical key is device-specific, so it is NOT tabulated
here: `keymap.json` is produced by tools/calibrate-keymap.sh by watching
getevent while the partner presses each key once, and load_keymap() reads it.
What IS tabulated is ANDROID_KEYCODES, which is API contract rather than
device behaviour. In-process capture that knows the route for certain belongs
to the roamer (build order step 3); route attribution here is approximate and
takes the route of the most recent screenshot.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from bundle import write_bundle

# getevent prints the Linux input event code in hex. EV_KEY is type 0001.
_GETEVENT_RE = re.compile(
    r"^\[\s*[\d.]+\]\s+\S+\s*:\s+0001\s+([0-9a-fA-F]{4})\s+([0-9a-fA-F]{8})\s*$"
)

# Android KeyEvent constants. API contract: these do not vary by device.
ANDROID_KEYCODES = {
    "DPAD_UP": 19,
    "DPAD_DOWN": 20,
    "DPAD_LEFT": 21,
    "DPAD_RIGHT": 22,
    "DPAD_CENTER": 23,
    "BACK": 4,
    "ENTER": 66,
    "CALL": 5,
    "ENDCALL": 6,
    "STAR": 17,
    "HASH": 18,
    "VOLUME_UP": 24,
    "VOLUME_DOWN": 25,
    "KEY_0": 7,
    "KEY_1": 8,
    "KEY_2": 9,
    "KEY_3": 10,
    "KEY_4": 11,
    "KEY_5": 12,
    "KEY_6": 13,
    "KEY_7": 14,
    "KEY_8": 15,
    "KEY_9": 16,
}


class CaptureError(ValueError):
    """A recorded artifact could not be turned into a bundle. Names the record."""


@dataclass
class Recorder:
    app: str
    device: str
    source: str
    out: Path
    _shots: list[tuple[str, bytes, str]] = field(default_factory=list)
    _keys: list[str] = field(default_factory=list)
    _logcat: str = ""

    def add_shot_bytes(self, label: str, data: bytes, route: str) -> int:
        index = len(self._shots) + 1
        safe = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "screen"
        self._shots.append((f"{index:04d}-{safe}.png", data, route))
        return index

    def add_shot_file(self, label: str, path: Path, route: str) -> int:
        return self.add_shot_bytes(label, Path(path).read_bytes(), route)

    def add_keys(self, lines) -> None:
        """Append pre-formed keys.ndjson lines. Parsed later, in finish()."""
        self._keys.extend(line for line in lines if line.strip())

    def add_getevent(self, lines, keymap: dict[int, int]) -> int:
        """Map raw getevent lines through a MEASURED keymap.

        Upstrokes are dropped. A code absent from the keymap is skipped rather
        than guessed -- an unmapped key becomes no key event at all. The route
        is that of the most recent screenshot, which is approximate by
        construction: in-process capture belongs to the roamer (step 3).
        """
        if not self._shots:
            raise CaptureError("add_getevent: no screenshot recorded yet, so no route")
        route = self._shots[-1][2]
        added = 0
        for line in lines:
            parsed = parse_getevent_line(line)
            if parsed is None:
                continue
            linux_code, value = parsed
            if value == 0:
                continue
            keycode = keymap.get(linux_code)
            if keycode is None:
                continue
            self._keys.append(json.dumps({
                "t": float(len(self._keys)) * 0.25,
                "keyCode": int(keycode),
                "repeatCount": 1 if value >= 2 else 0,
                "route": route,
            }, sort_keys=True))
            added += 1
        return added

    def add_logcat(self, text: str) -> None:
        self._logcat = text

    def finish(self, build_sha: str, started: str, duration_s: float) -> Path:
        keys: list[dict] = []
        for n, line in enumerate(self._keys, 1):
            try:
                keys.append(json.loads(line))
            except ValueError as exc:
                raise CaptureError(f"keys.ndjson line {n}: unparseable ({exc})") from exc

        visited = {route for _n, _b, route in self._shots}
        for n, k in enumerate(keys, 1):
            if str(k.get("route", "")) not in visited:
                raise CaptureError(
                    f"keys.ndjson line {n}: route {k.get('route')!r} was never visited"
                )

        return write_bundle(
            self.out,
            {
                "app": self.app,
                "build_sha": build_sha,
                "device": self.device,
                "source": self.source,
                "started": started,
                "duration_s": float(duration_s),
                "schema": 1,
            },
            shots=self._shots,
            keys=keys,
            routes=sorted(visited),
            logcat=self._logcat.encode("utf-8"),
        )


def parse_getevent_line(line: str) -> tuple[int, int] | None:
    """Raw (linux_code, value) from one `getevent -t` line, or None.

    value: 0 = up, 1 = down, 2 = repeat. Nothing is mapped to a keycode here;
    see load_keymap and the module docstring.
    """
    m = _GETEVENT_RE.match(line.strip())
    if not m:
        return None
    return int(m.group(1), 16), int(m.group(2), 16)


def load_keymap(path: Path) -> dict[int, int]:
    """Linux input code -> Android keycode, from a measured keymap.json.

    The file maps key NAMES to measured hex codes, e.g.
    {"DPAD_DOWN": "0x6c"}. Names are resolved through ANDROID_KEYCODES, which
    is API contract; the hex codes are what calibration measured on this
    handset.
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        # Unparseable raises, naming the file: a bare JSONDecodeError would
        # reach the caller without saying which record went wrong.
        raise CaptureError(f"{path}: unparseable ({exc})") from exc
    if not isinstance(raw, dict):
        raise CaptureError(f"{path}: expected an object of key name -> hex code")
    out: dict[int, int] = {}
    for name, hexcode in raw.items():
        if name not in ANDROID_KEYCODES:
            raise CaptureError(
                f"{path}: {name!r} is not an Android key name; "
                f"known: {', '.join(sorted(ANDROID_KEYCODES))}"
            )
        try:
            linux_code = int(str(hexcode), 16)
        except ValueError as exc:
            raise CaptureError(f"{path}: {name!r} has a non-hex code {hexcode!r}") from exc
        out[linux_code] = ANDROID_KEYCODES[name]
    return out
