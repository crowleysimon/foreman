#!/usr/bin/env bash
# Measure the handset's key codes instead of guessing them.
#
# Linux input codes for the D-pad and T9 rows are device-specific, and a table
# copied from the internet is a confidently-wrong instrument: while writing
# this plan, 0x0014 (assumed DPAD_DOWN) turned out to be KEY_T. So the mapping
# is measured here. Press each key once when prompted; the code getevent
# reports is recorded under that key's Android name.
#
#   ./tools/calibrate-keymap.sh [serial]     -> foreman/keymap.json
set -euo pipefail

serial="${1:-}"
ADB="adb"
[ -n "$serial" ] && ADB="adb -s $serial"

here="$(cd "$(dirname "$0")/.." && pwd)"
out="$here/keymap.json"
tmp=$(mktemp)
picked=$(mktemp)
trap 'rm -f "$tmp" "$picked"' EXIT

echo "Watching getevent. Press each key once when prompted."
$ADB shell getevent -t > "$tmp" &
pid=$!
trap 'kill $pid 2>/dev/null || true; rm -f "$tmp" "$picked"' EXIT

: > "$picked"
for name in DPAD_UP DPAD_DOWN DPAD_LEFT DPAD_RIGHT DPAD_CENTER BACK CALL \
            STAR HASH KEY_0 KEY_1 KEY_2 KEY_3 KEY_4 KEY_5 KEY_6 KEY_7 KEY_8 KEY_9; do
  echo -n "  press $name ... "
  before=$(wc -l < "$tmp")
  while [ "$(wc -l < "$tmp")" -le "$before" ]; do sleep 0.1; done
  sleep 0.4   # let the upstroke and any autorepeat arrive
  code=$(tail -n +"$((before + 1))" "$tmp" | grep -m1 -oE '0001 [0-9a-f]{4}' | awk '{print $2}' || true)
  if [ -n "$code" ]; then
    echo "0x$code"
    printf '%s 0x%s\n' "$name" "$code" >> "$picked"
  else
    echo "no EV_KEY seen, skipped (press it again next run)"
  fi
done

python3 - "$picked" "$out" <<'PY'
import json, sys
picked, out = sys.argv[1], sys.argv[2]
m = {}
for line in open(picked):
    name, code = line.split()
    m[name] = code
json.dump(m, open(out, "w"), indent=2, sort_keys=True)
print(f"wrote {out} with {len(m)} keys: {', '.join(sorted(m))}")
PY
