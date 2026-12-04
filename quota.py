"""Live OpenCode Go quota fetching, local-day baselines, and dynamic reserve pacing.

Queries `GET /api/experimental/usage/limits` on the local OpenCode V2 service,
persists local-day start snapshots in `quota_state.json`, and evaluates whether
Foreman may start new paid OpenCode Go sessions without eating into the user's
time-scaled monthly/weekly reserve or flat 5-hour rolling headroom.
"""
from __future__ import annotations

import dataclasses
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import appstate
from opencode_client import ServiceError, ServiceUnavailable

STATE_PATH: Path = appstate.FOREMAN_ROOT / "quota_state.json"
CACHE_TTL_S: float = 30.0
MONTH_DAYS: float = 30.0
WEEK_DAYS: float = 7.0
ROLLING_HOURS: float = 5.0

_LOCK = threading.Lock()
_CACHE: dict = {"at": 0.0, "go": None, "error": ""}


@dataclass(frozen=True)
class QuotaEvaluation:
    available: bool
    paid_allowed: bool
    reason: str
    user_reserve_pct: float
    day: str
    rolling: dict
    weekly: dict
    monthly: dict

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def invalidate_cache() -> None:
    """Force the next `current_evaluation()` call to re-fetch from OpenCode."""
    with _LOCK:
        _CACHE["at"] = 0.0
        _CACHE["go"] = None
        _CACHE["error"] = ""


def _local_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).astimezone()
    return now


def _utc_stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_from_ms(ms: object) -> str:
    try:
        v = int(ms)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return ""
    if v <= 0:
        return ""
    try:
        return datetime.fromtimestamp(v / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def _pct(val: object) -> float:
    if isinstance(val, bool):
        return 0.0
    try:
        f = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(f):
        return 0.0
    return max(0.0, min(100.0, f))


def _ms_int(val: object) -> int:
    if isinstance(val, bool):
        return 0
    try:
        n = int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n > 0 else 0


def _valid_go(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    go = raw.get("go") if "go" in raw else raw
    if not isinstance(go, dict):
        return None
    for k in ("rolling", "weekly", "monthly"):
        if not isinstance(go.get(k), dict):
            return None
    return go


def _load_state() -> dict:
    raw = appstate.read_json(STATE_PATH, {}, want=dict)
    m_raw = raw.get("monthly_start_pct")
    w_raw = raw.get("weekly_start_pct")
    return {
        "day": str(raw.get("day") or ""),
        "monthly_start_pct": _pct(m_raw) if m_raw is not None else None,
        "monthly_resets_at": _ms_int(raw.get("monthly_resets_at", 0)),
        "weekly_start_pct": _pct(w_raw) if w_raw is not None else None,
        "weekly_resets_at": _ms_int(raw.get("weekly_resets_at", 0)),
        "last_fetched_at": str(raw.get("last_fetched_at") or ""),
        "last_go": raw.get("last_go") if isinstance(raw.get("last_go"), dict) else None,
    }


def _update_baselines(state: dict, go: dict, local_now: datetime) -> tuple[dict, bool]:
    """Update local-day start snapshots; returns `(updated_state, changed)`."""
    day = local_now.strftime("%Y-%m-%d")
    m = go["monthly"]
    w = go["weekly"]
    m_pct = _pct(m.get("percent"))
    w_pct = _pct(w.get("percent"))
    m_reset = _ms_int(m.get("resetsAt"))
    w_reset = _ms_int(w.get("resetsAt"))

    changed = False
    out = dict(state)
    day_changed = out.get("day") != day

    if (day_changed
            or out.get("monthly_start_pct") is None
            or (m_reset and out.get("monthly_resets_at") and m_reset != out["monthly_resets_at"])
            or m_pct < float(out["monthly_start_pct"])):
        out["monthly_start_pct"] = m_pct
        changed = True
    if m_reset and m_reset != out.get("monthly_resets_at"):
        out["monthly_resets_at"] = m_reset
        changed = True

    if (day_changed
            or out.get("weekly_start_pct") is None
            or (w_reset and out.get("weekly_resets_at") and w_reset != out["weekly_resets_at"])
            or w_pct < float(out["weekly_start_pct"])):
        out["weekly_start_pct"] = w_pct
        changed = True
    if w_reset and w_reset != out.get("weekly_resets_at"):
        out["weekly_resets_at"] = w_reset
        changed = True

    if day_changed:
        out["day"] = day
        changed = True

    out["last_fetched_at"] = _utc_stamp(local_now)
    out["last_go"] = go
    return out, changed


def _days_left(resets_at_ms: int, now_utc: datetime, max_days: float) -> float:
    if resets_at_ms <= 0:
        return 1.0
    rem_s = (resets_at_ms / 1000.0) - now_utc.timestamp()
    if rem_s <= 0:
        return 0.0
    return min(max_days, rem_s / 86400.0)


def _hours_left(resets_at_ms: int, now_utc: datetime, max_hours: float) -> float:
    if resets_at_ms <= 0:
        return 0.0
    rem_s = (resets_at_ms / 1000.0) - now_utc.timestamp()
    if rem_s <= 0:
        return 0.0
    return min(max_hours, rem_s / 3600.0)


def _eval_paced_window(
    win: dict,
    *,
    start_pct: float,
    period_days: float,
    user_reserve_pct: float,
    now_utc: datetime,
) -> dict:
    pct = _pct(win.get("percent"))
    limited = bool(win.get("limited"))
    resets_ms = _ms_int(win.get("resetsAt"))
    d_left = _days_left(resets_ms, now_utc, period_days)
    eff_days = max(1.0, d_left)
    reserve_pct = user_reserve_pct * (d_left / period_days)
    spendable_from_start = max(0.0, (100.0 - start_pct) - reserve_pct)
    daily_allowance = spendable_from_start / eff_days
    today_ceiling = min(100.0 - reserve_pct, start_pct + daily_allowance)
    blocked = limited or (pct >= today_ceiling)
    return {
        "percent": round(pct, 2),
        "limited": limited,
        "resets_at": _iso_from_ms(resets_ms),
        "days_left": round(d_left, 2),
        "reserve_pct": round(reserve_pct, 2),
        "start_pct": round(start_pct, 2),
        "daily_allowance_pct": round(daily_allowance, 2),
        "today_ceiling_pct": round(today_ceiling, 2),
        "blocked": blocked,
    }


def _eval_rolling_window(win: dict, *, user_reserve_pct: float, now_utc: datetime) -> dict:
    pct = _pct(win.get("percent"))
    limited = bool(win.get("limited"))
    resets_ms = _ms_int(win.get("resetsAt"))
    h_left = _hours_left(resets_ms, now_utc, ROLLING_HOURS)
    ceiling = max(0.0, 100.0 - user_reserve_pct)
    blocked = limited or (pct >= ceiling)
    return {
        "percent": round(pct, 2),
        "limited": limited,
        "resets_at": _iso_from_ms(resets_ms),
        "hours_left": round(h_left, 2),
        "reserve_pct": round(user_reserve_pct, 2),
        "today_ceiling_pct": round(ceiling, 2),
        "blocked": blocked,
    }


def evaluate(
    go: dict | None,
    state: dict | None = None,
    *,
    user_reserve_pct: float = 40.0,
    now: datetime | None = None,
    error: str = "",
) -> QuotaEvaluation:
    """Evaluate paid OpenCode Go eligibility from a `go` limits dict and baselines."""
    local_now = _local_now(now)
    now_utc = local_now.astimezone(timezone.utc)
    day = local_now.strftime("%Y-%m-%d")
    reserve = max(0.0, min(95.0, float(user_reserve_pct)))
    valid = _valid_go(go)
    if valid is None:
        msg = f"OpenCode quota unavailable: {error}" if error else "OpenCode quota unavailable"
        return QuotaEvaluation(
            available=False,
            paid_allowed=False,
            reason=msg,
            user_reserve_pct=reserve,
            day=day,
            rolling={},
            weekly={},
            monthly={},
        )

    st = state or {}
    m_start = _pct(st.get("monthly_start_pct")) if st.get("monthly_start_pct") is not None else _pct(valid["monthly"].get("percent"))
    w_start = _pct(st.get("weekly_start_pct")) if st.get("weekly_start_pct") is not None else _pct(valid["weekly"].get("percent"))

    rolling = _eval_rolling_window(valid["rolling"], user_reserve_pct=reserve, now_utc=now_utc)
    weekly = _eval_paced_window(
        valid["weekly"], start_pct=w_start, period_days=WEEK_DAYS,
        user_reserve_pct=reserve, now_utc=now_utc,
    )
    monthly = _eval_paced_window(
        valid["monthly"], start_pct=m_start, period_days=MONTH_DAYS,
        user_reserve_pct=reserve, now_utc=now_utc,
    )

    reason = "ok"
    if rolling["limited"]:
        reason = "5h rolling limit reached"
    elif rolling["blocked"]:
        reason = f"5h rolling headroom reached ({rolling['percent']:g}% / {rolling['today_ceiling_pct']:g}%)"
    elif weekly["limited"]:
        reason = "weekly limit reached"
    elif weekly["blocked"]:
        reason = (f"weekly daily pace reached ({weekly['percent']:g}% / "
                  f"{weekly['today_ceiling_pct']:g}%, reserve {weekly['reserve_pct']:g}%)")
    elif monthly["limited"]:
        reason = "monthly limit reached"
    elif monthly["blocked"]:
        reason = (f"monthly daily pace reached ({monthly['percent']:g}% / "
                  f"{monthly['today_ceiling_pct']:g}%, reserve {monthly['reserve_pct']:g}%)")

    paid_allowed = not (rolling["blocked"] or weekly["blocked"] or monthly["blocked"])
    return QuotaEvaluation(
        available=True,
        paid_allowed=paid_allowed,
        reason=reason,
        user_reserve_pct=reserve,
        day=day,
        rolling=rolling,
        weekly=weekly,
        monthly=monthly,
    )


def fetch_limits(client, *, force: bool = False) -> tuple[dict | None, str]:
    """Fetch and cache the `go` block from OpenCode's usage limits endpoint."""
    if client is None:
        return None, "OpenCode service unreachable"
    now_mono = time.monotonic()
    with _LOCK:
        if not force and _CACHE["at"] > 0 and (now_mono - _CACHE["at"]) < CACHE_TTL_S:
            return _CACHE["go"], _CACHE["error"]

    err = ""
    go = None
    try:
        raw = client.usage_limits()
        if raw is None:
            err = "usage limits endpoint returned 404"
        else:
            go = _valid_go(raw)
            if go is None:
                err = "usage limits response missing Go quota"
    except (ServiceUnavailable, ServiceError, OSError, ValueError) as exc:
        err = str(exc)[:200]

    with _LOCK:
        _CACHE["at"] = time.monotonic()
        _CACHE["go"] = go
        _CACHE["error"] = err
    return go, err


def current_evaluation(
    client,
    *,
    user_reserve_pct: float = 40.0,
    force: bool = False,
    now: datetime | None = None,
) -> QuotaEvaluation:
    """Fetch live Go limits, update persisted local-day baselines, and evaluate."""
    local_now = _local_now(now)
    go, err = fetch_limits(client, force=force)
    if go is None:
        return evaluate(None, None, user_reserve_pct=user_reserve_pct, now=local_now, error=err)

    with _LOCK:
        st = _load_state()
        updated, changed = _update_baselines(st, go, local_now)
        if changed:
            try:
                appstate.write_json(STATE_PATH, updated)
            except OSError:
                pass
    return evaluate(go, updated, user_reserve_pct=user_reserve_pct, now=local_now)
