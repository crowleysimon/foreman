"""The DeepSeek token clock and the model catalog's list prices.

The token clock: "Off-peak rates are half of the peak rates.
Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, Monday through Friday,
excluding Chinese public holidays. All other hours are off-peak, including
weekends and Chinese public holidays in full."

The windows fall at 09:00-12:00 and 14:00-18:00 in Beijing -- China's
business hours -- and the rail reads the other side of the table: a peak
moment shows "overtime" (full price), everything else "working hours".

The curated reference prices live in `model_prices_reference.json` beside
this module: latest major-lab models plus newer/smaller models, each priced
per million tokens from official provider pricing pages and the models.dev
catalog, with the checked date recorded in the file.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import appstate

UTC = timezone.utc
BEIJING = timezone(timedelta(hours=8))

# Minutes since midnight UTC, [start, end).
PEAK_WINDOWS = ((60, 240), (360, 600))

# The State Council's 2026 public holidays (rest days), as published: New
# Year, Spring Festival, Qingming, Labour Day, Dragon Boat, Mid-Autumn,
# National Day. Weekends inside a range are harmless (off-peak anyway), and
# so are the make-up workdays on weekends: the docs keep weekends off-peak
# in full. 2027's calendar lands around late November 2026 -- add each
# year's ranges here once announced.
HOLIDAY_RANGES = (
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
)


def _expand(ranges) -> frozenset:
    days = set()
    for start, end in ranges:
        day = date.fromisoformat(start)
        last = date.fromisoformat(end)
        while day <= last:
            days.add(day)
            day += timedelta(days=1)
    return frozenset(days)


HOLIDAYS = _expand(HOLIDAY_RANGES)


def is_peak(when: datetime) -> bool:
    """True while peak (full-price) rates apply."""
    utc = when.astimezone(UTC)
    minutes = utc.hour * 60 + utc.minute
    if not any(start <= minutes < end for start, end in PEAK_WINDOWS):
        return False
    # The windows live inside 01:00-10:00 UTC, whose Beijing date and
    # weekday always equal the UTC ones (both are 09:00-18:00 over there),
    # so the workday test reads the Beijing calendar either way.
    beijing = utc.astimezone(BEIJING)
    return beijing.weekday() < 5 and beijing.date() not in HOLIDAYS


# The rail polls every 2-10 s and the state can only turn on a minute
# boundary, so one memo per wall-clock minute keeps the scan off the poll.
_CACHE: dict[datetime, tuple[str, datetime]] = {}


def state_at(when: datetime) -> tuple[str, datetime]:
    """("working" | "overtime", the UTC minute the state next flips)."""
    minute = when.astimezone(UTC).replace(second=0, microsecond=0)
    hit = _CACHE.get(minute)
    if hit is None:
        hit = _scan(minute)
        _CACHE.clear()   # one beat is all the rail ever needs
        _CACHE[minute] = hit
    return hit


def _scan(minute: datetime) -> tuple[str, datetime]:
    state = is_peak(minute)
    t = minute
    for _ in range(60 * 24 * 40):   # 40 days: longer than any holiday block
        t += timedelta(minutes=1)   # plus weekend can stretch the gap
        if is_peak(t) != state:
            return ("overtime" if state else "working", t)
    raise ValueError("no state flip within 40 days")


def block(when: datetime | None = None) -> dict:
    """The overview's pricing field: the state and the minute it flips."""
    state, until = state_at(when or datetime.now(UTC))
    return {"state": state, "until": until.isoformat().replace("+00:00", "Z")}


# None means the bundled reference file next to this module; tests point
# this at a temporary JSON file.
REFERENCE_PATH: Path | None = None
REFERENCE_STALE_DAYS = 90


def reference_path() -> Path:
    return (Path(REFERENCE_PATH) if REFERENCE_PATH is not None
            else Path(__file__).resolve().parent / "model_prices_reference.json")


def _rate(value) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return n if math.isfinite(n) and n >= 0 else 0.0


def reference_catalog(*, now: datetime | None = None) -> tuple[dict, dict]:
    """Load the curated list-price reference table and its metadata.

    Missing, malformed or aging files are reported as empty/stale rather
    than failing the usage report.
    """
    path = reference_path()
    try:
        raw = appstate.read_json(path, None, want=dict)
    except (OSError, ValueError):
        raw = None
    if not isinstance(raw, dict):
        return {}, {"as_of": "", "source": "", "models": 0, "stale": True}
    entries = raw.get("models") if isinstance(raw.get("models"), dict) else {}
    prices: dict[str, dict] = {}
    for key, entry in entries.items():
        if not key or not isinstance(entry, dict):
            continue
        rates = entry.get("rates") if isinstance(entry.get("rates"), dict) else {}
        clean = {
            "input": _rate(rates.get("input")),
            "output": _rate(rates.get("output")),
            "cache_read": _rate(rates.get("cache_read")),
            "cache_write": _rate(rates.get("cache_write")),
        }
        provider = str(entry.get("provider") or key.split("/", 1)[0])
        model_id = str(entry.get("model_id") or key.split("/", 1)[-1])
        aliases = entry.get("aliases") if isinstance(entry.get("aliases"), list) else []
        prices[str(key)] = {
            "key": str(key),
            "provider": provider,
            "model_id": model_id,
            "name": str(entry.get("name") or model_id),
            "rates": clean,
            "tiered": bool(entry.get("tiered")),
            "free": entry.get("free") is True
                    or (clean["input"] == 0 and clean["output"] == 0),
            "aliases": [str(a) for a in aliases if a],
            "released": str(entry.get("released") or ""),
        }
    as_of = str(raw.get("as_of") or "")
    stale = True
    if as_of:
        try:
            ref_day = date.fromisoformat(as_of)
            today = (now or datetime.now(UTC)).astimezone(UTC).date()
            stale = (today - ref_day).days > REFERENCE_STALE_DAYS
        except ValueError:
            stale = True
    return prices, {
        "as_of": as_of,
        "source": str(raw.get("source") or ""),
        "models": len(prices),
        "stale": stale,
    }
