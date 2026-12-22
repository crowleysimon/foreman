"""Per-session token and cost telemetry, for optimisation rather than billing.

One record per OpenCode session, stored as `usage/<session_id>.json` and
upserted whenever a stage observes the session. The service already returns
cumulative `cost` and `tokens` on `GET /api/session/{id}`; this module
snapshots those alongside the stage (`role`), repo, task, model, tier and
timing so the spend can be attributed after the fact.

Why one file per session: every poll would otherwise append a duplicate row,
and an aborted run would leave a partial row behind. A keyed file makes the
write idempotent -- the last observation wins -- and leaves the totals
summable exactly once per session.

Why stage wiring rather than a wrapper around `create_session`: the service
only reports usage cumulatively, and a session is finished when the caller
sees its idle marker. Recording there is the one place that knows both the
role and the end of the turn.

Telemetry is best-effort. A missing service, a vanished session or a failed
write must never break the stage it is observing; every public recorder
swallows those errors and returns None.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import appstate
import registry

UTC = timezone.utc

# None means `appstate.FOREMAN_ROOT / "usage"`. The test package points this
# at a temporary directory so running the suite never writes into the
# checkout.
USAGE_DIR: Path | None = None

_STAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Usage:
    """One session's cumulative usage, as last observed.

    Token fields stay raw: `input_tokens` is what the service reported, and
    `cache_read_tokens` is reported separately rather than folded in. The
    provider's definition of "input" (whether it includes cache reads) is not
    assumed here; `cache_share` is derived at report time so it can be
    reinterpreted without rewriting history.
    """
    session_id: str
    source: str = "opencode"      # opencode | deepseek-api
    role: str = ""
    repo: str = ""
    task_id: str = ""
    model: str = ""
    model_tier: str = ""
    title: str = ""
    outcome: str = ""
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    created_at: str = ""
    idle_at: str = ""
    recorded_at: str = ""
    duration_ms: int = 0
    extra: dict = field(default_factory=dict)


def usage_dir() -> Path:
    return Path(USAGE_DIR) if USAGE_DIR is not None else appstate.FOREMAN_ROOT / "usage"


def _path(session_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in session_id)
    return usage_dir() / f"{safe}.json"


def _int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n > 0 else 0


def _float(value) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return n if math.isfinite(n) and n > 0 else 0.0


def _ms(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n > 0 else 0


def _iso_ms(value) -> str:
    ms = _ms(value)
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000, UTC).strftime(_STAMP)
    except (OverflowError, OSError, ValueError):
        return ""


def _now() -> str:
    return datetime.now(UTC).strftime(_STAMP)


def _infer_tier(model: str) -> str:
    """Best-effort free-vs-paid label when a caller does not pass one.

    Telemetry must never fail the stage it observes, so a missing/broken
    registry or pool is reported as unknown rather than raising.
    """
    if not model:
        return ""
    try:
        import model_pool
        import registry as registry_mod
        reg = registry_mod.load()
        return "free" if model_pool.is_free_model(reg, model) else "paid"
    except Exception:                                      # noqa: BLE001
        return ""


def _write(rec: Usage) -> Usage | None:
    try:
        appstate.write_json(_path(rec.session_id), _to_dict(rec))
    except OSError:
        return None
    return rec


def _to_dict(rec: Usage) -> dict:
    return {
        "session_id": rec.session_id,
        "source": rec.source,
        "role": rec.role,
        "repo": rec.repo,
        "task_id": rec.task_id,
        "model": rec.model,
        "model_tier": rec.model_tier,
        "title": rec.title,
        "outcome": rec.outcome,
        "cost_usd": rec.cost_usd,
        "input_tokens": rec.input_tokens,
        "output_tokens": rec.output_tokens,
        "reasoning_tokens": rec.reasoning_tokens,
        "cache_read_tokens": rec.cache_read_tokens,
        "cache_write_tokens": rec.cache_write_tokens,
        "created_at": rec.created_at,
        "idle_at": rec.idle_at,
        "recorded_at": rec.recorded_at,
        "duration_ms": rec.duration_ms,
        "extra": rec.extra or {},
    }


def record(session: dict, *, role: str, repo: str = "", task_id: str = "",
           model: str = "", model_tier: str = "", source: str = "opencode",
           extra: dict | None = None) -> Usage | None:
    """Snapshot one OpenCode session object. Never raises.

    `session` is the payload from `GET /api/session/{id}` (or the same shape
    from `create_session`). Missing fields become zero/empty rather than an
    error: the service is the source of truth, and a partial payload is
    still worth recording.
    """
    if not isinstance(session, dict):
        return None
    sid = str(session.get("id") or session.get("sessionID") or "").strip()
    if not sid:
        return None

    tokens = session.get("tokens") if isinstance(session.get("tokens"), dict) else {}
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    timing = session.get("time") if isinstance(session.get("time"), dict) else {}

    model_ref = session.get("model")
    if isinstance(model_ref, dict):
        model = registry.format_model(model_ref) or model
    elif isinstance(model_ref, str):
        model = model_ref or model

    created_ms = _ms(timing.get("created"))
    idle_ms = _ms(timing.get("idle")) or _ms(timing.get("updated"))
    duration_ms = max(0, idle_ms - created_ms) if created_ms and idle_ms else 0

    rec = Usage(
        session_id=sid,
        source=str(source or "opencode"),
        role=str(role or ""),
        repo=str(repo or ""),
        task_id=str(task_id or ""),
        model=str(model or ""),
        model_tier=str(model_tier or _infer_tier(str(model or "")) or ""),
        title=str(session.get("title") or ""),
        outcome=str(session.get("outcome") or ""),
        cost_usd=_float(session.get("cost")),
        input_tokens=_int(tokens.get("input")),
        output_tokens=_int(tokens.get("output")),
        reasoning_tokens=_int(tokens.get("reasoning")),
        cache_read_tokens=_int(cache.get("read")),
        cache_write_tokens=_int(cache.get("write")),
        created_at=_iso_ms(timing.get("created")),
        idle_at=_iso_ms(timing.get("idle")) or _iso_ms(timing.get("updated")),
        recorded_at=_now(),
        duration_ms=duration_ms,
        extra=dict(extra or {}),
    )
    return _write(rec)


def record_from_client(client, session_id: str, *, role: str, repo: str = "",
                       task_id: str = "", model: str = "", model_tier: str = "",
                       extra: dict | None = None) -> Usage | None:
    """Fetch `session_id` and record it. Missing service/session is ignored.

    The exception list is deliberately broad: this runs inside polling loops
    that already handle an outage, and telemetry must not turn a recovered
    turn into a failure.
    """
    if not session_id:
        return None
    try:
        session = client.session(session_id)
    except Exception:                                      # noqa: BLE001
        return None
    if not session:
        return None
    return record(session, role=role, repo=repo, task_id=task_id,
                  model=model, model_tier=model_tier, extra=extra)


def record_api(record_id: str, *, role: str, model: str,
               usage: dict | None, repo: str = "", task_id: str = "",
               extra: dict | None = None) -> Usage | None:
    """Record a direct provider call (the diff summary's DeepSeek path).

    The chat-completions response gives `prompt_tokens`/`completion_tokens`
    and the cache-hit split, but no dollar amount. `cost_usd` stays zero and
    `extra["cost_known"]` says so, rather than inventing a price.
    """
    if not record_id:
        return None
    u = usage if isinstance(usage, dict) else {}
    details = u.get("completion_tokens_details") if isinstance(
        u.get("completion_tokens_details"), dict) else {}
    input_tokens = _int(u.get("prompt_tokens"))
    cache_read = _int(u.get("prompt_cache_hit_tokens"))
    if not input_tokens and cache_read:
        input_tokens = cache_read + _int(u.get("prompt_cache_miss_tokens"))
    rec = Usage(
        session_id=record_id,
        source="deepseek-api",
        role=role,
        repo=repo,
        task_id=task_id,
        model=model,
        model_tier="paid",
        cost_usd=0.0,
        input_tokens=input_tokens,
        output_tokens=_int(u.get("completion_tokens")),
        reasoning_tokens=_int(details.get("reasoning_tokens")),
        cache_read_tokens=cache_read,
        cache_write_tokens=0,
        created_at=_now(),
        recorded_at=_now(),
        extra={**(extra or {}), "cost_known": False},
    )
    return _write(rec)


def load(session_id: str) -> Usage | None:
    """The record at `session_id`, or None when never recorded.

    Strict like the other stores: a present but malformed file raises, so a
    corrupt record cannot silently read as "no usage".
    """
    path = _path(session_id)
    raw = appstate.read_json(path, None, want=dict)
    if raw is None:
        return None
    try:
        return Usage(**raw)
    except TypeError as exc:
        raise ValueError(f"{path}: malformed usage record ({exc})") from exc


def load_all() -> tuple[list[Usage], list[str]]:
    """Every readable record plus the ids of unreadable ones."""
    d = usage_dir()
    if not d.is_dir():
        return [], []
    good: list[Usage] = []
    bad: list[str] = []
    for path in sorted(d.glob("[!.]*.json")):
        try:
            rec = load(path.stem)
        except (ValueError, OSError):
            bad.append(path.stem)
            continue
        if rec is not None:
            good.append(rec)
    return good, bad


def _zero() -> dict:
    return {
        "sessions": 0,
        "cost_usd": 0.0,
        "input": 0,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
        "duration_ms": 0,
    }


def _add(bucket: dict, rec: Usage) -> None:
    bucket["sessions"] += 1
    bucket["cost_usd"] += rec.cost_usd
    bucket["input"] += rec.input_tokens
    bucket["output"] += rec.output_tokens
    bucket["reasoning"] += rec.reasoning_tokens
    bucket["cache_read"] += rec.cache_read_tokens
    bucket["cache_write"] += rec.cache_write_tokens
    bucket["duration_ms"] += rec.duration_ms


def _finish(bucket: dict) -> dict:
    out = dict(bucket)
    out["cost_usd"] = round(float(out["cost_usd"]), 6)
    total = out["input"] + out["output"] + out["reasoning"]
    out["tokens_total"] = total
    # The service reports `input` excluding cache reads, so the prompt is the
    # sum. Dividing by input alone printed >100% (e.g. 2284% cached).
    prompt = out["input"] + out["cache_read"]
    out["cache_share"] = (round(out["cache_read"] / prompt, 4)
                          if prompt else 0.0)
    return out


def totals(records: list[Usage]) -> dict:
    bucket = _zero()
    for rec in records:
        _add(bucket, rec)
    return _finish(bucket)


def _group(records: list[Usage], key) -> list[dict]:
    groups: dict[str, dict] = {}
    for rec in records:
        name = key(rec) or "(unknown)"
        _add(groups.setdefault(name, _zero()), rec)
    out = [{"key": name, **_finish(bucket)} for name, bucket in groups.items()]
    out.sort(key=lambda g: (-g["cost_usd"], -g["input"], g["key"]))
    return out


def _day(rec: Usage) -> str:
    return (rec.created_at or rec.recorded_at or "")[:10]


def estimate_cost(tokens: dict, price: dict) -> float:
    """Dollar cost of token buckets at a per-million-token rate dict.

    `output` includes `reasoning` (the service reports them separately, and
    reasoning bills as output). Cached input uses the model's cache-read rate
    when it has one; a zero/missing cache-read rate means the model has no
    caching, so those tokens fall back to the full input rate.
    """
    input_rate = _float(price.get("input"))
    output_rate = _float(price.get("output"))
    cache_read_rate = _float(price.get("cache_read")) or input_rate
    cache_write_rate = _float(price.get("cache_write"))
    prompt = _float(tokens.get("input"))
    output = _float(tokens.get("output")) + _float(tokens.get("reasoning"))
    cache_read = _float(tokens.get("cache_read"))
    cache_write = _float(tokens.get("cache_write"))
    return (prompt * input_rate + output * output_rate
            + cache_read * cache_read_rate
            + cache_write * cache_write_rate) / 1_000_000.0


def estimate_models(records: list[Usage], prices: dict | None) -> list[dict]:
    """Price the window's total token buckets on every model in `prices`."""
    if not prices:
        return []
    bucket = _zero()
    used_keys: set[str] = set()
    used_ids: set[str] = set()
    for rec in records:
        _add(bucket, rec)
        if rec.model:
            base = rec.model.split("#", 1)[0]
            used_keys.add(base)
            if "/" in base:
                used_ids.add(base.split("/", 1)[1])
    out: list[dict] = []
    for key, price in prices.items():
        if not isinstance(price, dict):
            continue
        rates = price.get("rates") if isinstance(price.get("rates"), dict) else price
        clean_rates = {
            "input": _float(rates.get("input")),
            "output": _float(rates.get("output")),
            "cache_read": _float(rates.get("cache_read")),
            "cache_write": _float(rates.get("cache_write")),
        }
        model_id = str(price.get("model_id") or key.split("/", 1)[-1])
        aliases = price.get("aliases") if isinstance(price.get("aliases"), list) else []
        used = (key in used_keys or model_id in used_ids
                or any(str(alias) in used_ids for alias in aliases))
        out.append({
            "key": key,
            "provider": str(price.get("provider") or key.split("/", 1)[0]),
            "model_id": model_id,
            "name": str(price.get("name") or key),
            "cost_usd": round(estimate_cost(bucket, clean_rates), 6),
            "rates": clean_rates,
            "tiered": bool(price.get("tiered")),
            "free": price.get("free") is True,
            "used": used,
        })
    out.sort(key=lambda m: (-m["cost_usd"], m["key"]))
    return out


def report(days: int = 30, *, now: datetime | None = None,
           prices: dict | None = None) -> dict:
    """Totals and breakdowns over the last `days` days (0/None = all time)."""
    all_records, bad = load_all()
    since = ""
    if days and int(days) > 0:
        cutoff = (now or datetime.now(UTC)) - timedelta(days=int(days))
        since = cutoff.strftime("%Y-%m-%d")
        records = [r for r in all_records if _day(r) >= since]
    else:
        records = all_records

    top = sorted(records, key=lambda r: (-r.cost_usd, -r.input_tokens))[:10]
    return {
        "days": int(days or 0),
        "since": since,
        "totals": totals(records),
        "by_role": _group(records, lambda r: r.role),
        "by_model": _group(records, lambda r: r.model),
        "by_repo": _group(records, lambda r: r.repo),
        "by_tier": _group(records, lambda r: r.model_tier),
        "by_source": _group(records, lambda r: r.source),
        "model_costs": estimate_models(records, prices),
        "top_sessions": [
            {
                "session_id": r.session_id,
                "role": r.role,
                "repo": r.repo,
                "task_id": r.task_id,
                "model": r.model,
                "cost_usd": r.cost_usd,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "reasoning_tokens": r.reasoning_tokens,
                "cache_read_tokens": r.cache_read_tokens,
                "duration_ms": r.duration_ms,
                "outcome": r.outcome,
                "created_at": r.created_at,
            }
            for r in top
        ],
        "bad": bad,
    }


def format_report(rep: dict, by: str = "role") -> str:
    """A plain-text report, for `foreman.py usage`."""
    t = rep.get("totals") or _finish(_zero())
    window = f"since {rep.get('since')}" if rep.get("since") else "all time"
    lines = [
        f"usage {window}: {t['sessions']} session(s), ${t['cost_usd']:.2f}",
        (f"  input {t['input']:,} (cache read {t['cache_read']:,}, "
         f"{t['cache_share']:.0%} cached)  output {t['output']:,}"
         f"  reasoning {t['reasoning']:,}"),
    ]
    rows = rep.get(f"by_{by}") or []
    if rows:
        lines.append(f"  by {by}:")
        for g in rows[:20]:
            lines.append(
                f"    {g['key']:<24} {g['sessions']:>4} sess  "
                f"${g['cost_usd']:>8.2f}  "
                f"in {g['input']:>10,} ({g['cache_share']:>4.0%} cached)  "
                f"out {g['output']:>8,}"
            )
    if rep.get("bad"):
        lines.append(f"  unreadable record(s): {', '.join(rep['bad'])}")
    return "\n".join(lines)
