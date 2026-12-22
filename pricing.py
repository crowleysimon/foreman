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

import logging
import os
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import appstate
import store

_log = logging.getLogger(__name__)

UTC = timezone.utc
BEIJING = timezone(timedelta(hours=8))

# Minutes since midnight UTC, [start, end).
PEAK_WINDOWS = ((60, 240), (360, 600))

# The State Council's public holidays (rest days), keyed by year: New Year,
# Spring Festival, Qingming, Labour Day, Dragon Boat, Mid-Autumn, National Day.
# Weekends inside a range are harmless (off-peak anyway), and so are make-up
# workdays on weekends: the docs keep weekends off-peak in full.
HOLIDAY_RANGES_BY_YEAR: dict[int, tuple[tuple[str, str], ...]] = {
    2026: (
        ("2026-01-01", "2026-01-03"),
        ("2026-02-15", "2026-02-23"),
        ("2026-04-04", "2026-04-06"),
        ("2026-05-01", "2026-05-05"),
        ("2026-06-19", "2026-06-21"),
        ("2026-09-25", "2026-09-27"),
        ("2026-10-01", "2026-10-07"),
    ),
}
HOLIDAY_RANGES = HOLIDAY_RANGES_BY_YEAR[2026]
HOLIDAYS_PATH: Path | None = None


def _expand(ranges) -> frozenset[date]:
    days: set[date] = set()
    for start, end in ranges:
        day = date.fromisoformat(start)
        last = date.fromisoformat(end)
        while day <= last:
            days.add(day)
            day += timedelta(days=1)
    return frozenset(days)


HOLIDAYS = _expand(HOLIDAY_RANGES)

# The rail polls every 2-10 s and the state can only turn on a minute
# boundary, so one memo per wall-clock minute keeps the scan off the poll.
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[datetime, tuple], tuple[str, datetime]] = {}
_WARN_LOCK = threading.Lock()
_WARNED_UNKNOWN_YEARS: set[int] = set()


def _holidays_file_path() -> Path | None:
    if HOLIDAYS_PATH is not None:
        return Path(HOLIDAYS_PATH)
    env = os.environ.get("FOREMAN_HOLIDAYS_PATH", "").strip()
    return Path(env).expanduser() if env else None


def _valid_holiday_pairs(year: int, ranges: list) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for pair in ranges:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            _log.warning("pricing: ignoring malformed holiday pair for %d: %r", year, pair)
            continue
        start, end = pair
        if not (isinstance(start, str) and isinstance(end, str)):
            _log.warning("pricing: ignoring non-string holiday pair for %d: %r", year, pair)
            continue
        try:
            start_day = date.fromisoformat(start)
            end_day = date.fromisoformat(end)
        except ValueError:
            _log.warning("pricing: ignoring invalid ISO holiday pair for %d: %r", year, pair)
            continue
        if start_day > end_day:
            _log.warning("pricing: ignoring inverted holiday pair for %d: %r", year, pair)
            continue
        pairs.append((start, end))
    return tuple(pairs)


def _configured_holiday_ranges() -> dict[int, tuple[tuple[str, str], ...]]:
    table = dict(HOLIDAY_RANGES_BY_YEAR)
    path = _holidays_file_path()
    if path is not None:
        try:
            raw = appstate.read_json(path, None, want=dict)
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            for k, ranges in raw.items():
                if isinstance(k, bool):
                    continue
                try:
                    yr = int(k)
                except (TypeError, ValueError):
                    continue
                if isinstance(ranges, list):
                    pairs = _valid_holiday_pairs(yr, ranges)
                    if pairs or not ranges:
                        table[yr] = pairs
    return table


def _beijing_year(when: datetime | date | None = None) -> int:
    if when is None:
        return datetime.now(UTC).astimezone(BEIJING).year
    if isinstance(when, datetime):
        return when.astimezone(BEIJING).year
    return when.year


def holiday_calendar_known(when: datetime | date | None = None) -> bool:
    """True when the holiday table covers the Beijing calendar year of `when`."""
    return _beijing_year(when) in _configured_holiday_ranges()


def _warn_unknown_year(year: int) -> None:
    with _WARN_LOCK:
        if year not in _WARNED_UNKNOWN_YEARS:
            _WARNED_UNKNOWN_YEARS.add(year)
            _log.warning(
                "pricing: no Chinese public holiday calendar configured for %d; "
                "weekday holidays will be treated as peak",
                year,
            )


def _make_holiday_resolver(
    table: dict[int, tuple[tuple[str, str], ...]],
) -> Callable[[int], frozenset[date]]:
    """Build a per-call year -> frozenset[date] resolver expanding each year at most once."""
    expanded: dict[int, frozenset[date]] = {}

    def resolve(year: int) -> frozenset[date]:
        cached = expanded.get(year)
        if cached is not None:
            return cached
        ranges = table.get(year)
        if ranges is None:
            _warn_unknown_year(year)
            days: frozenset[date] = frozenset()
        else:
            days = _expand(ranges)
        expanded[year] = days
        return days

    return resolve


def _holidays_for_year(year: int) -> frozenset[date]:
    return _make_holiday_resolver(_configured_holiday_ranges())(year)


def is_peak(
    when: datetime,
    *,
    holidays: Callable[[int], frozenset[date]] | None = None,
) -> bool:
    """True while peak (full-price) rates apply."""
    utc = when.astimezone(UTC)
    minutes = utc.hour * 60 + utc.minute
    if not any(start <= minutes < end for start, end in PEAK_WINDOWS):
        return False
    # The windows live inside 01:00-10:00 UTC, whose Beijing date and
    # weekday always equal the UTC ones (both are 09:00-18:00 over there),
    # so the workday test reads the Beijing calendar either way.
    beijing = utc.astimezone(BEIJING)
    holiday_fn = holidays or _holidays_for_year
    return beijing.weekday() < 5 and beijing.date() not in holiday_fn(beijing.year)


def state_at(when: datetime) -> tuple[str, datetime]:
    """("working" | "overtime", the UTC minute the state next flips)."""
    minute = when.astimezone(UTC).replace(second=0, microsecond=0)
    table = _configured_holiday_ranges()
    cache_key = (minute, tuple(sorted(table.items())))
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
    if hit is not None:
        return hit
    computed = _scan(minute, holidays=_make_holiday_resolver(table))
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit is None:
            _CACHE.clear()   # one beat is all the rail ever needs
            _CACHE[cache_key] = computed
            hit = computed
        return hit


def _scan(
    minute: datetime,
    *,
    holidays: Callable[[int], frozenset[date]] | None = None,
) -> tuple[str, datetime]:
    holiday_fn = holidays or _make_holiday_resolver(_configured_holiday_ranges())
    state = is_peak(minute, holidays=holiday_fn)
    t = minute
    for _ in range(60 * 24 * 40):   # 40 days: longer than any holiday block
        t += timedelta(minutes=1)   # plus weekend can stretch the gap
        if is_peak(t, holidays=holiday_fn) != state:
            return ("overtime" if state else "working", t)
    raise ValueError("no state flip within 40 days")


def block(when: datetime | None = None) -> dict:
    """The overview's pricing field: the state and the minute it flips."""
    dt = when or datetime.now(UTC)
    state, until = state_at(dt)
    out: dict = {"state": state, "until": store.utc_stamp(until)}
    if not holiday_calendar_known(dt):
        year = _beijing_year(dt)
        out["holiday_calendar_known"] = False
        out["warning"] = (
            f"No Chinese public holiday calendar configured for {year}; "
            "weekday holidays may be treated as peak."
        )
    return out


# None means the bundled reference file next to this module; tests point
# this at a temporary JSON file.
REFERENCE_PATH: Path | None = None
REFERENCE_STALE_DAYS = 90


def reference_path() -> Path:
    return (Path(REFERENCE_PATH) if REFERENCE_PATH is not None
            else Path(__file__).resolve().parent / "model_prices_reference.json")


def _rate(value) -> float:
    return store.safe_float(value, default=0.0, min_value=0.0)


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


def rates_from_cost(cost: object) -> tuple[dict | None, bool]:
    """Extract normalized per-million-token rates and tiered flag from a catalog cost entry."""
    if isinstance(cost, list):
        base = next((c for c in cost if isinstance(c, dict)
                     and ("input" in c or "output" in c)), None)
        tiered = len(cost) > 1
    elif isinstance(cost, dict):
        if "input" not in cost and "output" not in cost:
            return None, False
        base = cost
        tiered = bool(cost.get("tiers") or cost.get("context_over_200k"))
    else:
        return None, False
    if not isinstance(base, dict):
        return None, False
    cache = base.get("cache") if isinstance(base.get("cache"), dict) else {}
    return {
        "input": _rate(base.get("input")),
        "output": _rate(base.get("output")),
        "cache_read": _rate(base.get("cache_read", cache.get("read"))),
        "cache_write": _rate(base.get("cache_write", cache.get("write"))),
    }, tiered


def live_prices(client) -> dict[str, dict]:
    """Fetch live model pricing from an OpenCode client, returning `{}` on failure."""
    try:
        rows = client.models()
    except Exception:                                      # noqa: BLE001
        return {}
    out: dict[str, dict] = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        provider = str(row.get("providerID") or "").strip()
        model_id = str(row.get("modelID") or row.get("id") or "").strip()
        if not provider or not model_id:
            continue
        rates, tiered = rates_from_cost(row.get("cost"))
        if rates is None:
            continue
        key = f"{provider}/{model_id}"
        out[key] = {
            "key": key, "provider": provider, "model_id": model_id,
            "name": str(row.get("name") or model_id), "rates": rates,
            "tiered": tiered,
            "free": rates["input"] == 0 and rates["output"] == 0,
            "aliases": [],
        }
    return out


def rates_for(model_key: str, ref_prices: dict, live_catalog: dict) -> dict | None:
    """Resolve pricing metadata for `model_key` across reference and live catalogs."""
    base = str(model_key or "").partition("#")[0]
    if base in ref_prices:
        return ref_prices[base]
    if base in live_catalog:
        return live_catalog[base]
    model_id = base.split("/", 1)[-1]
    for price in ref_prices.values():
        if model_id == price.get("model_id") or model_id in (price.get("aliases") or ()):
            return price
    for price in live_catalog.values():
        if model_id == price.get("model_id"):
            return price
    return None


def plan_for(model_key: str, rates: dict | None) -> str:
    """Classify a model as `free`, `opencode-go`, or `metered`."""
    if rates and rates.get("input", 0) == 0 and rates.get("output", 0) == 0:
        return "free"
    if str(model_key or "").partition("#")[0].startswith("opencode-go/"):
        return "opencode-go"
    return "metered"
