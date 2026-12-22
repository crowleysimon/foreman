"""Free-model pool auto-discovery, rotation, error classification, and cooldown tracking.

Keeps rate-limited, churn-prone free models useful without degrading landing
quality or generating spurious "failed" runs:
- Auto-discovers active, tool-capable, zero-cost models from OpenCode's live
  `/api/model` catalog (cached in `model_pool_state.json`, with optional
  `free_pool_exclude` list and `"manual"` fallback mode).
- Unified sync/async error extraction & classification: `free_limit`,
  `model_unavailable`, `rate_limit`, `context_limit`.
- Tiered cooldowns: 6h for unavailable/blocked models, 20m-midnight for rate
  limits, 1h + provider-wide backoff when multiple models from the same
  provider hit `provider.free-limit` within 10 minutes.
- Role-based routing and paid escalation on genuine task failures.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence, TypeVar

import appstate
import registry
import store

T = TypeVar("T")

STATE_PATH: Path = appstate.data_path("model_pool_state.json")
DEFAULT_COOLDOWN_S: float = 1200.0          # 20 minutes for standard rate limits
UNAVAILABLE_COOLDOWN_S: float = 6 * 3600.0  # 6 hours for removed/blocked models
FREE_LIMIT_COOLDOWN_S: float = 3600.0       # 1 hour for free-tier limit errors
PROVIDER_FREE_LIMIT_COOLDOWN_S: float = 3600.0
PROVIDER_FREE_LIMIT_WINDOW_S: float = 600.0
MAX_FREE_FAILOVERS: int = 3
STAT_HALF_LIFE_S: float = 7 * 86400.0        # 7-day exponential decay for outcome stats
STAT_CHRONIC_FAIL_MIN: float = 1.5          # 2 recent fails stay chronic (~2.9d)
STAT_NEUTRAL_FLOOR: float = 0.25            # decayed totals below this revert to neutral 0.5
_LOCK = threading.Lock()

CLASSIFIER_ROLES = frozenset({
    "triage",
    "critique_triage",
    "auto_answer_proposer",
})

FREE_ELIGIBLE_ROLES = frozenset({
    "summary",
    "critique",
    "auto_answer_proposer",
    "small_dispatch",
})

PAID_REVIEW_ROLES = frozenset({
    "reviewer",
    "critique_review",
    "autoland_review",
    "auto_answer_verifier",
})

FAILOVER_ERROR_KINDS = frozenset({
    "model_unavailable",
    "free_limit",
    "rate_limit",
    "context_limit",
})

_HTTP_PREFIX = (
    r"(?:http(?:/\d(?:\.\d)?)?|status(?:[\s_-]*code)?|opencode\s+service|error(?:[\s_-]*code)?)"
    r"[\"']?[\s:=]+"
)
_401_ANCHOR = rf"(?:{_HTTP_PREFIX}401\b|\b401\s*[:=-]?\s*unauthorized\b)"
_401_CTX = r"\b(?:provider|upstream|model|(?:api|invalid|bad)[\s_-]*key)\b"
_404_ANCHOR = rf"(?:{_HTTP_PREFIX}404\b|\b404\s*[:=-]?\s*not[\s_-]*found\b)"
_404_CTX = r"\b(?:model|route|provider)\b"
_FREE_LIMIT_RE = re.compile(
    r"(?i)(provider\.free-limit|FreeUsageLimitError|free usage limit reached)"
)
_UNAVAILABLE_RE = re.compile(
    r"(?i)(provider\.no-route"
    r"|model[\s_-]*(?:is[\s_-]*)?unavailable"
    r"|unknown[\s_-]+model"
    r"|model[\s_-]*not[\s_-]*found"
    r"|model[\s_-]*(?:is[\s_-]*|has[\s_-]*been[\s_-]*)?(?:deprecated|decommissioned|blocked)"
    r"|(?:deprecated|decommissioned)[\s_-]+model"
    rf"|{_HTTP_PREFIX}403\b"
    r"|\b403\s*[:=-]?\s*forbidden\b"
    rf"|{_401_ANCHOR}[^\n]*{_401_CTX}"
    rf"|{_401_CTX}[^\n]*{_401_ANCHOR}"
    rf"|(?!.*session[\s_-]*not[\s_-]*found)(?:{_404_ANCHOR}[^\n]*{_404_CTX}|{_404_CTX}[^\n]*{_404_ANCHOR})"
    r"|\b404\s*[:=-]?\s*(?:model|route|provider)[\s_-]*(?:is[\s_-]*)?(?:not[\s_-]*found|unavailable|unknown|missing)\b"
    r"|provider\.invalid-request.*(?:unavailable|not supported|invalid model|deprecated|decommissioned|blocked)"
    r"|provider\.auth|invalid[\s_-]+api[\s_-]*key"
    r"|unauthorized[\s_-]+(?:request|client|model|provider)"
    r"|access[\s_-]+denied[\s_-]*(?:to|for)[\s_-]*(?:model|provider|endpoint)"
    r"|forbidden[\s:=]*(?:model|provider|account|key))"
)
_RATE_LIMIT_RE = re.compile(
    r"(?i)("
    rf"{_HTTP_PREFIX}(?:429|500|502|503)\b"
    r"|\b429\s*[:=-]?\s*(?:too[\s_-]+many[\s_-]+requests|rate[\s_-]*limit(?:ed|ing)?|throttl(?:ed|ing)?|quota|retry)"
    r"|\b(?:500|502|503)\s+(?:internal[\s_-]+server[\s_-]+error|bad[\s_-]+gateway|service[\s_-]+unavailable)\b"
    r"|\b(?:rate[\s_-]*limit(?:ed|ing)?|too[\s_-]+many[\s_-]+requests"
    r"|quota[\s_-]*(?:exceeded|reached|exhausted|limit)"
    r"|insufficient[\s_-]*quota"
    r"|daily[\s_-]*quota|api[\s_-]*quota"
    r"|resource[\s_-]*exhausted"
    r"|requests[\s_-]+per[\s_-]+(?:minute|hour|day)"
    r"|rpm|rpd|tpm|tpd"
    r"|throttl(?:ed|ing)"
    r"|capacity[\s_-]*(?:exceeded|reached|exhausted|limit)"
    r"|(?:at|over|out[\s_-]+of)[\s_-]+capacity"
    r"|(?:server|model|service|provider|upstream|api)[\s_-]+overloaded"
    r"|overloaded[\s_-]*(?:server|error|retry))\b"
    r")"
)
_DAILY_LIMIT_RE = re.compile(
    r"(?i)\b(daily|per[\s_-]*day|rpd|tpd|today'?s?\s+(limit|quota)|24\s*h)\b"
)
_CONTEXT_LIMIT_RE = re.compile(
    r"(?i)\b(context[\s_-]*(length|limit|window)|maximum context|max[\s_-]*tokens"
    r"|prompt is too long|token limit exceeded)\b"
)
_BILLING_RE = re.compile(
    r"(?i)("
    rf"{_HTTP_PREFIX}402\b"
    r"|\b402\s*[:=-]"
    r"|credits\s+are\s+depleted"
    r"|insufficient[\s_-]*quota"
    r"|prepayment\s+credits"
    r"|payment\s+required"
    r")"
)
_EXTRA_QUOTA_RE = re.compile(
    r"(?i)(provider\.quota|exceeded\s+your\s+current\s+quota)"
)


def _now_utc(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _model_key(model_ref: dict | str | None) -> str:
    if isinstance(model_ref, str):
        return model_ref.strip()
    if isinstance(model_ref, dict):
        return registry.format_model(model_ref)
    return ""


def _provider_of(key: str) -> str:
    if "/" not in key:
        return ""
    return key.partition("/")[0].strip()


def is_rate_limit_error(text: str) -> bool:
    """True when an error message looks like a rate limit, quota, or 429."""
    return bool(text and _RATE_LIMIT_RE.search(str(text)))


def is_context_limit_error(text: str) -> bool:
    """True when an error message indicates context window exhaustion."""
    return bool(text and _CONTEXT_LIMIT_RE.search(str(text)))


def is_billing_error(text: str) -> bool:
    """True when an error indicates exhausted credits or HTTP 402 payment required."""
    return bool(text and _BILLING_RE.search(str(text)))


def is_quota_error(text: str) -> bool:
    """True when an error indicates billing, quota, free-limit, or rate-limit failure."""
    if not text:
        return False
    s = str(text)
    if is_billing_error(s):
        return True
    return (
        classify_error(s) in ("free_limit", "rate_limit")
        or bool(_EXTRA_QUOTA_RE.search(s))
    )


def _format_error_obj(err: object) -> str:
    if not err:
        return ""
    if isinstance(err, str):
        return err.strip()
    if isinstance(err, dict):
        parts: list[str] = []
        for k in ("type", "status", "message"):
            v = err.get(k)
            if v not in (None, ""):
                parts.append(str(v))
        resp = err.get("response")
        if isinstance(resp, dict) and resp.get("body"):
            parts.append(str(resp.get("body"))[:240])
        return ": ".join(parts) if parts else str(err)
    return str(err)


def extract_session_error(messages: Sequence[dict] | None) -> str:
    """Extract a compact error string from the tail (or head) of OpenCode messages."""
    if not messages:
        return ""
    # Scan the last 5 messages (and first 2 if caller passed newest-first).
    candidates: list[dict] = []
    tail = list(messages[-5:])
    for m in reversed(tail):
        if isinstance(m, dict):
            candidates.append(m)
    if len(messages) > 5:
        for m in messages[:2]:
            if isinstance(m, dict) and m not in candidates:
                candidates.append(m)

    parts: list[str] = []
    seen: set[str] = set()
    for m in candidates:
        for raw_err in (
            m.get("error"),
            (m.get("info") or {}).get("error") if isinstance(m.get("info"), dict) else None,
        ):
            s = _format_error_obj(raw_err)
            if s and s not in seen:
                seen.add(s)
                parts.append(s)
        if m.get("type") == "idle" or m.get("finish") == "error":
            msg = str(m.get("message") or "").strip()
            if msg and msg not in seen:
                seen.add(msg)
                parts.append(msg)
    return " | ".join(parts)[:400]


def classify_error(exc_or_text: str | Exception | None) -> str:
    """Classify an exception or error text into a canonical category."""
    text = str(exc_or_text or "").strip()
    if not text:
        return ""
    if _FREE_LIMIT_RE.search(text):
        return "free_limit"
    if _UNAVAILABLE_RE.search(text):
        return "model_unavailable"
    if _RATE_LIMIT_RE.search(text):
        return "rate_limit"
    if _CONTEXT_LIMIT_RE.search(text):
        return "context_limit"
    if _BILLING_RE.search(text):
        return "billing"
    return ""


def is_failover_error(kind: str) -> bool:
    """True when `kind` represents a model/provider/quota failure eligible for failover."""
    return kind in FAILOVER_ERROR_KINDS


def _is_zero_cost(cost: object) -> bool:
    if isinstance(cost, dict):
        return float(cost.get("input", 0) or 0) == 0.0 and float(cost.get("output", 0) or 0) == 0.0
    if isinstance(cost, list) and cost:
        return all(
            isinstance(c, dict)
            and float(c.get("input", 0) or 0) == 0.0
            and float(c.get("output", 0) or 0) == 0.0
            for c in cost
        )
    return False


def discover_from_catalog(
    catalog_models: Sequence[dict],
    *,
    providers: Sequence[str] = registry.DEFAULT_FREE_POOL_PROVIDERS,
    exclude: Iterable[str] = (),
) -> list[dict]:
    """Return active, tool-capable, zero-cost model refs from `/api/model`."""
    prov_set = {str(p).strip() for p in providers if str(p).strip()}
    excl_set = {str(k).strip() for k in exclude if str(k).strip()}
    found: dict[str, dict] = {}
    for row in catalog_models or ():
        if not isinstance(row, dict):
            continue
        pid = str(row.get("providerID") or "").strip()
        mid = str(row.get("modelID") or row.get("id") or "").strip()
        if not pid or not mid or pid not in prov_set:
            continue
        if row.get("status") not in (None, "active"):
            continue
        if row.get("enabled") is False:
            continue
        if not (row.get("capabilities") or {}).get("tools"):
            continue
        if not _is_zero_cost(row.get("cost")):
            continue
        key = f"{pid}/{mid}"
        if key in excl_set:
            continue
        found[key] = {"providerID": pid, "id": mid}
    return [found[k] for k in sorted(found)]


def _load_state() -> dict:
    raw = appstate.read_json(STATE_PATH, {}, want=dict)
    cooldowns = raw.get("cooldowns")
    if not isinstance(cooldowns, dict):
        cooldowns = {}
    prov_cd = raw.get("provider_cooldowns")
    if not isinstance(prov_cd, dict):
        prov_cd = {}
    prov_fl = raw.get("provider_free_limits")
    if not isinstance(prov_fl, dict):
        prov_fl = {}
    discovered = raw.get("discovered")
    if not isinstance(discovered, list):
        discovered = []
    stats_raw = raw.get("stats")
    stats: dict[str, dict] = {}
    if isinstance(stats_raw, dict):
        for key, value in stats_raw.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            ok = store.safe_float(value.get("ok", 0), default=0.0, min_value=0.0)
            fail = store.safe_float(value.get("fail", 0), default=0.0, min_value=0.0)
            updated = str(value.get("updated") or "").strip()
            entry: dict = {"ok": ok, "fail": fail}
            if updated:
                entry["updated"] = updated
            stats[key] = entry
    rr = raw.get("rr_index", 0)
    if isinstance(rr, bool) or not isinstance(rr, int) or rr < 0:
        rr = 0
    return {
        "cooldowns": dict(cooldowns),
        "provider_cooldowns": dict(prov_cd),
        "provider_free_limits": dict(prov_fl),
        "discovered": list(discovered),
        "discovered_at": str(raw.get("discovered_at") or ""),
        "stats": stats,
        "rr_index": rr,
    }


def _save_state(st: dict) -> None:
    appstate.write_json(STATE_PATH, st)


def _prune_expired(entries: dict, when: datetime) -> bool:
    changed = False
    for key in list(entries):
        entry = entries.get(key)
        until = _parse_iso(str(entry.get("until", ""))) if isinstance(entry, dict) else None
        if until is None or until <= when:
            entries.pop(key, None)
            changed = True
    return changed


def sync_discovered_pool(
    catalog_models: Sequence[dict],
    *,
    providers: Sequence[str] = registry.DEFAULT_FREE_POOL_PROVIDERS,
    now: datetime | None = None,
) -> list[dict]:
    """Update cached auto-discovered free pool from `/api/model`.

    Never wipes the cache if `catalog_models` is empty.
    """
    when = _now_utc(now)
    if not catalog_models:
        return cached_discovered_pool()
    refs = discover_from_catalog(catalog_models, providers=providers)
    keys = [registry.format_model(r) for r in refs]
    with _LOCK:
        st = _load_state()
        st["discovered"] = keys
        st["discovered_at"] = _stamp(when)
        _save_state(st)
    return refs


def cached_discovered_pool() -> list[dict]:
    """Return the cached auto-discovered model refs (empty list if never synced)."""
    with _LOCK:
        st = _load_state()
        raw_keys = st.get("discovered") or []
    out: list[dict] = []
    for key in raw_keys:
        if isinstance(key, str):
            try:
                out.append(registry.parse_model(key))
            except ValueError:
                continue
    return out


def effective_free_pool(reg: registry.Registry | None) -> tuple[dict, ...]:
    """Resolve the active free pool for `reg` honoring mode and excludes."""
    if reg is None:
        return ()
    excl = {str(k).strip() for k in (getattr(reg, "free_pool_exclude", ()) or ()) if k}
    mode = str(getattr(reg, "free_pool_mode", "auto") or "auto").lower()
    if mode == "manual":
        base = list(getattr(reg, "free_pool", ()) or ())
    else:
        discovered = cached_discovered_pool()
        base = discovered if discovered else list(getattr(reg, "free_pool", ()) or ())
    return tuple(m for m in base if isinstance(m, dict) and _model_key(m) and _model_key(m) not in excl)


def _decayed_counts(entry: dict | None, when: datetime) -> tuple[float, float]:
    """Return exponentially time-decayed `(ok, fail)` counts as of `when`.

    Legacy entries without an `updated` timestamp are returned un-decayed so
    existing state files stay backward-compatible until their next update.
    """
    if not isinstance(entry, dict):
        return 0.0, 0.0
    ok = store.safe_float(entry.get("ok", 0), default=0.0, min_value=0.0)
    fail = store.safe_float(entry.get("fail", 0), default=0.0, min_value=0.0)
    updated = _parse_iso(str(entry.get("updated") or ""))
    if updated is None:
        return ok, fail
    elapsed = (when - updated).total_seconds()
    if elapsed <= 0:
        return ok, fail
    factor = 0.5 ** (elapsed / STAT_HALF_LIFE_S)
    return ok * factor, fail * factor


def _model_score(st: dict, key: str, now: datetime | None = None) -> float:
    """Time-decayed task/session success rate, with unknown and chronic cases pinned.

    An unseen (or fully decayed) model is neutral (0.5) so it still gets a
    round-robin turn. A model with at least two recent failures and no success
    is a chronic failer (-1.0) and is skipped while any better model remains;
    as elapsed time decays the count below `STAT_CHRONIC_FAIL_MIN` (~2.9 days
    for 2 failures), it becomes eligible again.
    """
    entry = (st.get("stats") or {}).get(key)
    if not isinstance(entry, dict):
        return 0.5
    ok, fail = _decayed_counts(entry, _now_utc(now))
    total = ok + fail
    if total < STAT_NEUTRAL_FLOOR:
        return 0.5
    if total >= STAT_CHRONIC_FAIL_MIN and ok == 0.0:
        return -1.0
    return ok / total


def record_outcome(
    model_ref: dict | str,
    ok: bool,
    *,
    now: datetime | None = None,
) -> None:
    """Record one completed task/session outcome for pool ranking.

    Deliberately separate from `record_failure`: transport/quota errors are
    already handled by cooldowns and must not make a model look incompetent.
    """
    key = _model_key(model_ref)
    if not key:
        return
    when = _now_utc(now)
    with _LOCK:
        st = _load_state()
        eff_ok, eff_fail = _decayed_counts(st["stats"].get(key), when)
        if ok:
            eff_ok += 1.0
        else:
            eff_fail += 1.0
        st["stats"][key] = {
            "ok": round(eff_ok, 4),
            "fail": round(eff_fail, 4),
            "updated": _stamp(when),
        }
        _save_state(st)


@dataclass(frozen=True)
class FailoverResult:
    """Structured outcome returned by `run_with_free_failover`."""
    value: object
    model: dict | None
    tier: str
    tried_free: tuple[str, ...]
    failovers: int
    exhausted: bool = False
    aborted: bool = False
    error_kind: str = ""
    error_text: str = ""


def run_with_free_failover(
    attempt: Callable[[dict | None, str, tuple[str, ...], int], T],
    *,
    model: dict | None,
    tier: str,
    free_pool: Sequence[dict] = (),
    paid_fallback: dict | None = None,
    tried_free: Iterable[str] = (),
    failovers: int = 0,
    max_failovers: int = MAX_FREE_FAILOVERS,
    pick_next: Callable[[set[str], int], tuple[dict | None, str]] | None = None,
    on_failover: Callable[[str, str, tuple[str, ...], int], bool | None] | None = None,
    on_exhausted: Callable[[str, str, tuple[str, ...], int], T] | None = None,
    error_types: tuple[type[BaseException], ...] = (),
    now: datetime | None = None,
) -> FailoverResult:
    """Execute `attempt(active_model, active_tier, tried_free, failovers)` with free-model failover.

    On a failover-eligible error while `active_tier == "free"`, records a
    cooldown via `record_failure`, adds the model to `tried_free`, increments
    `failovers`, enforces `max_failovers`, and transitions to the next free
    model or `paid_fallback`. Non-failover errors and non-free tiers re-raise.
    """
    if not error_types:
        from opencode_client import ServiceError
        error_types = (ServiceError,)

    active_model = model
    active_tier = tier
    tried: set[str] = {str(k).strip() for k in (tried_free or ()) if str(k).strip()}
    count = int(failovers or 0)

    while True:
        cur_tried = tuple(sorted(tried))
        try:
            value = attempt(active_model, active_tier, cur_tried, count)
            return FailoverResult(
                value=value,
                model=active_model,
                tier=active_tier,
                tried_free=cur_tried,
                failovers=count,
            )
        except error_types as exc:
            err_text = str(exc)
            kind = classify_error(err_text)
            if active_tier != "free" or not is_failover_error(kind):
                raise
            record_failure(active_model, err_text, kind=kind, now=now)
            key = _model_key(active_model)
            if key:
                tried.add(key)
            count += 1
            next_tried = tuple(sorted(tried))

            nxt: dict | None = None
            nxt_tier = ""
            if count < max_failovers:
                if pick_next is not None:
                    cand, cand_tier = pick_next(tried, count)
                    if cand is not None and _model_key(cand) != key:
                        nxt, nxt_tier = cand, cand_tier
                elif free_pool:
                    cand = pick_free(free_pool, exclude=tried, now=now)
                    if cand is not None and _model_key(cand) != key:
                        nxt, nxt_tier = cand, "free"
            if nxt is None and paid_fallback is not None and _model_key(paid_fallback) != key:
                nxt, nxt_tier = paid_fallback, "paid"

            if nxt is not None:
                if on_failover is not None and on_failover(kind, err_text, next_tried, count) is False:
                    return FailoverResult(
                        value=None,
                        model=active_model,
                        tier=active_tier,
                        tried_free=next_tried,
                        failovers=count,
                        aborted=True,
                        error_kind=kind,
                        error_text=err_text,
                    )
                active_model = nxt
                active_tier = nxt_tier
                continue

            if on_exhausted is not None:
                val = on_exhausted(kind, err_text, next_tried, count)
                return FailoverResult(
                    value=val,
                    model=active_model,
                    tier=active_tier,
                    tried_free=next_tried,
                    failovers=count,
                    exhausted=True,
                    error_kind=kind,
                    error_text=err_text,
                )
            return FailoverResult(
                value=None,
                model=active_model,
                tier=active_tier,
                tried_free=next_tried,
                failovers=count,
                exhausted=True,
                error_kind=kind,
                error_text=err_text,
            )


def mark_cooldown(
    model_ref: dict | str,
    reason: str = "",
    *,
    seconds: float | None = None,
    now: datetime | None = None,
) -> dict:
    """Put `model_ref` into cooldown and persist it."""
    key = _model_key(model_ref)
    if not key:
        return {}
    when = _now_utc(now)
    if seconds is not None:
        until = when + timedelta(seconds=max(1.0, float(seconds)))
    elif _DAILY_LIMIT_RE.search(str(reason or "")):
        next_midnight = (when + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        min_until = when + timedelta(seconds=DEFAULT_COOLDOWN_S)
        until = max(next_midnight, min_until)
    else:
        until = when + timedelta(seconds=DEFAULT_COOLDOWN_S)

    entry = {
        "until": _stamp(until),
        "reason": str(reason or "rate limited")[:240],
        "marked_at": _stamp(when),
    }
    with _LOCK:
        st = _load_state()
        _prune_expired(st["cooldowns"], when)
        st["cooldowns"][key] = entry
        _save_state(st)
    return entry


def record_failure(
    model_ref: dict | str,
    error_text: str = "",
    *,
    kind: str = "",
    now: datetime | None = None,
) -> str:
    """Classify a model/session failure and apply tiered model + provider cooldowns."""
    resolved = kind or classify_error(error_text)
    key = _model_key(model_ref)
    if not resolved or not key:
        return resolved
    when = _now_utc(now)

    if resolved == "context_limit":
        # Do not cool down globally; caller excludes this model for the current task.
        return resolved

    if resolved == "model_unavailable":
        mark_cooldown(key, error_text or "model unavailable",
                      seconds=UNAVAILABLE_COOLDOWN_S, now=when)
        return resolved

    if resolved == "rate_limit":
        mark_cooldown(key, error_text or "rate limited", now=when)
        return resolved

    if resolved == "free_limit":
        if _DAILY_LIMIT_RE.search(str(error_text or "")):
            mark_cooldown(key, error_text or "free usage limit reached", now=when)
        else:
            mark_cooldown(key, error_text or "free usage limit reached",
                          seconds=FREE_LIMIT_COOLDOWN_S, now=when)
        prov = _provider_of(key)
        if prov:
            cutoff = when - timedelta(seconds=PROVIDER_FREE_LIMIT_WINDOW_S)
            with _LOCK:
                st = _load_state()
                _prune_expired(st["provider_cooldowns"], when)
                hits = st["provider_free_limits"].get(prov)
                if not isinstance(hits, dict):
                    hits = {}
                # Keep only recent hits within PROVIDER_FREE_LIMIT_WINDOW_S.
                fresh_hits = {
                    mk: ts for mk, ts in hits.items()
                    if (_parse_iso(str(ts)) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff
                }
                fresh_hits[key] = _stamp(when)
                st["provider_free_limits"][prov] = fresh_hits
                if len(fresh_hits) >= 2:
                    until = when + timedelta(seconds=PROVIDER_FREE_LIMIT_COOLDOWN_S)
                    st["provider_cooldowns"][prov] = {
                        "until": _stamp(until),
                        "reason": f"provider {prov} free-tier limit reached across {len(fresh_hits)} models",
                        "marked_at": _stamp(when),
                    }
                _save_state(st)
        return resolved

    return resolved


def clear_cooldown(model_ref: dict | str | None = None) -> None:
    """Clear cooldown for one model, or all model + provider cooldowns when None."""
    with _LOCK:
        st = _load_state()
        if model_ref is None:
            st["cooldowns"] = {}
            st["provider_cooldowns"] = {}
            st["provider_free_limits"] = {}
            st["stats"] = {}
        else:
            key = _model_key(model_ref)
            if key:
                st["cooldowns"].pop(key, None)
        _save_state(st)


def _is_entry_cooling(st: dict, key: str, when: datetime) -> tuple[bool, dict | None, bool]:
    """Return `(cooling, entry, is_provider_level)` for `key`."""
    entry = st["cooldowns"].get(key)
    if isinstance(entry, dict):
        until = _parse_iso(str(entry.get("until", "")))
        if until is not None and until > when:
            return True, entry, False
    prov = _provider_of(key)
    if prov:
        pentry = st["provider_cooldowns"].get(prov)
        if isinstance(pentry, dict):
            puntil = _parse_iso(str(pentry.get("until", "")))
            if puntil is not None and puntil > when:
                return True, pentry, True
    return False, None, False


def is_cooling_down(model_ref: dict | str, *, now: datetime | None = None) -> bool:
    key = _model_key(model_ref)
    if not key:
        return False
    when = _now_utc(now)
    with _LOCK:
        st = _load_state()
        cooling, _, _ = _is_entry_cooling(st, key, when)
        return cooling


def pick_free(
    pool: Sequence[dict],
    *,
    exclude: Iterable[str] = (),
    now: datetime | None = None,
) -> dict | None:
    """Pick the next available (non-cooling-down, non-excluded) model from `pool`."""
    items = [m for m in pool if isinstance(m, dict) and _model_key(m)]
    if not items:
        return None
    excluded = {k.strip() for k in exclude if k}
    when = _now_utc(now)
    with _LOCK:
        st = _load_state()
        changed = _prune_expired(st["cooldowns"], when)
        changed = _prune_expired(st["provider_cooldowns"], when) or changed
        n = len(items)
        start = st["rr_index"] % n
        chosen = None
        chosen_idx = None
        best_score: float | None = None
        for cand in items:
            key = _model_key(cand)
            if key in excluded:
                continue
            cooling, _, _ = _is_entry_cooling(st, key, when)
            if cooling:
                continue
            score = _model_score(st, key, when)
            if best_score is None or score > best_score:
                best_score = score
        # Every available model is a chronic failer: the pool is exhausted
        # for selection purposes, so the caller waits/falls back to paid.
        if best_score is not None and best_score >= 0:
            for offset in range(n):
                idx = (start + offset) % n
                cand = items[idx]
                key = _model_key(cand)
                if key in excluded:
                    continue
                cooling, _, _ = _is_entry_cooling(st, key, when)
                if cooling:
                    continue
                if _model_score(st, key, when) < best_score - 1e-9:
                    continue
                chosen = cand
                chosen_idx = idx
                break
        if chosen is not None and chosen_idx is not None:
            st["rr_index"] = (chosen_idx + 1) % n
            changed = True
        if changed:
            _save_state(st)
        return dict(chosen) if chosen is not None else None


def has_available_free(pool: Sequence[dict], *, now: datetime | None = None) -> bool:
    """True if at least one model in `pool` is not currently cooling down."""
    items = [m for m in pool if isinstance(m, dict) and _model_key(m)]
    if not items:
        return False
    when = _now_utc(now)
    with _LOCK:
        st = _load_state()
        for cand in items:
            key = _model_key(cand)
            cooling, _, _ = _is_entry_cooling(st, key, when)
            if not cooling and _model_score(st, key, when) >= 0:
                return True
    return False


def pool_status(pool: Sequence[dict], *, now: datetime | None = None) -> list[dict]:
    """Current availability and cooldown status for each model in `pool`."""
    when = _now_utc(now)
    with _LOCK:
        st = _load_state()
    out: list[dict] = []
    for cand in pool:
        key = _model_key(cand)
        if not key:
            continue
        cooling, entry, prov_level = _is_entry_cooling(st, key, when)
        until = _parse_iso(str(entry.get("until", ""))) if entry else None
        ok_eff, fail_eff = _decayed_counts(st["stats"].get(key), when)
        score = _model_score(st, key, when)
        out.append({
            "model": key,
            "available": not cooling and score >= 0,
            "cooldown_until": _stamp(until) if cooling and until is not None else "",
            "reason": str(entry.get("reason", "")) if cooling and entry else "",
            "provider_cooldown": bool(cooling and prov_level),
            "score": round(score, 4),
            "ok": round(ok_eff, 4),
            "fail": round(fail_eff, 4),
        })
    return out


def is_free_model(reg: registry.Registry, model_ref: dict | str | None) -> bool:
    key = _model_key(model_ref)
    if not key:
        return False
    return any(_model_key(m) == key for m in effective_free_pool(reg))


def resolve_for_role(
    reg: registry.Registry,
    role: str,
    *,
    allow_paid_fallback: bool = True,
    exclude: Iterable[str] = (),
    now: datetime | None = None,
) -> tuple[dict | None, str]:
    """Return `(model_ref, tier)` for a Foreman session role."""
    if role in PAID_REVIEW_ROLES:
        return reg.effective_reviewer_model(), "paid"
    if role in CLASSIFIER_ROLES:
        clf = reg.effective_classifier_model()
        if clf is not None:
            return clf, "classifier"
    if role in FREE_ELIGIBLE_ROLES:
        pool = effective_free_pool(reg)
        free = pick_free(pool, exclude=exclude, now=now)
        if free is not None:
            return free, "free"
        if not allow_paid_fallback:
            return None, "exhausted"
    return reg.model, "paid"


def is_small_task(repo: str, task) -> bool:
    """True when `task` is eligible for a free-model first attempt."""
    if task is None:
        return False
    if int(getattr(task, "attempts", 0) or 0) > 0:
        return False
    rule_id = str(getattr(task, "rule_id", "") or "")
    if rule_id == "plan-task":
        return False
    import proposals
    if rule_id == proposals.PROPOSAL_RULE:
        finding_id = str(getattr(task, "finding_id", "") or "")
        task_id = str(getattr(task, "id", "") or "")
        for p in proposals.load(repo):
            if (finding_id and p.id == finding_id) or (task_id and p.task_id == task_id):
                if p.effort == "L":
                    return False
                if p.effort == "S":
                    return True
                if p.source in ("propagation", "contract-check"):
                    return True
                return False
        return str(getattr(task, "severity", "") or "").upper() == "S3"
    return str(getattr(task, "severity", "") or "").upper() == "S3"


def has_failed_free_attempt(repo: str, task_id: str) -> bool:
    """True if any prior batch entry for `(repo, task_id)` failed on a free model."""
    import batch as batch_mod
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if b.repo != repo:
            continue
        for e in b.entries:
            if (e.task_id == task_id
                    and getattr(e, "model_tier", "") == "free"
                    and e.status in ("failed", "rejected")):
                return True
    return False


def select_dispatch_model(
    reg: registry.Registry,
    repo: str,
    task,
    *,
    free_only: bool = False,
    exclude: Iterable[str] = (),
    now: datetime | None = None,
) -> tuple[dict | None, str]:
    """Choose `(model_ref, tier)` for dispatching `task`."""
    eligible = (bool(getattr(reg, "free_dispatch", False))
                and is_small_task(repo, task)
                and not has_failed_free_attempt(
                    repo, str(getattr(task, "id", "") or ""),
                ))
    if eligible:
        return resolve_for_role(
            reg, "small_dispatch",
            allow_paid_fallback=not free_only,
            exclude=exclude,
            now=now,
        )
    if free_only:
        return None, "exhausted"
    return reg.model, "paid"
