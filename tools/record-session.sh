#!/usr/bin/env bash
# Record a manual device session as raw artifacts for later assembly.
#
#   ./tools/record-session.sh <app> <out-run-dir> [serial]
#
# Captures what plain adb can capture without touching the app: screenshots on
# demand, and a full logcat. Key events are captured separately with
#   adb shell getevent -t > keys.raw
# because the scancode table is device-specific: ./tools/calibrate-keymap.sh
# measures each key's code into keymap.json once per device. The raw getevent
# lines are converted to key events by `python3 foreman.py assemble`, which
# loads that keymap (capture.load_keymap, Recorder.add_getevent) and writes the
# run bundle. In-process capture belongs to the roamer (step 3).
set -euo pipefail

app="${1:?usage: record-session.sh <app> <out-run-dir> [serial]}"
out="${2:?usage: record-session.sh <app> <out-run-dir> [serial]}"
serial="${3:-}"

ADB="adb"
[ -n "$serial" ] && ADB="adb -s $serial"

mkdir -p "$out/shots"

echo "Recording for $app into $out"
echo "Press Enter to screenshot, Ctrl-D to finish."
i=1
while read -r _; do
  name=$(printf '%04d-shot.png' "$i")
  $ADB exec-out screencap -p > "$out/shots/$name"
  echo "  captured $name"
  i=$((i + 1))
done

$ADB logcat -d > "$out/logcat.txt"
echo "logcat written to $out/logcat.txt"
echo "Now record keys with:  $ADB shell getevent -t > $out/keys.raw"
echo "If you have not calibrated yet:  ./tools/calibrate-keymap.sh"
echo ""
echo "Then assemble the bundle:"
echo "  python3 foreman.py assemble $out runs/<run-id> --app $app --build-sha <sha> --device <device> --started <ISO8601> --duration <seconds>"
