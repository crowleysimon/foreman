"""The DeepSeek token clock: peak/off-peak state at a moment in time.

From the official pricing page: "Off-peak rates are half of the peak rates.
Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, Monday through Friday,
excluding Chinese public holidays. All other hours are off-peak, including
weekends and Chinese public holidays in full."

The windows fall at 09:00-12:00 and 14:00-18:00 in Beijing -- China's
business hours -- and the rail reads the other side of the table: a peak
moment shows "overtime" (full price), everything else "working hours".
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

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
