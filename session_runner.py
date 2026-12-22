"""Unified OpenCode V2 session runner for polled and bounded blocking sessions.

Centralizes park detection (`park_snapshot`), transient 404 tolerance via
`session_alive`, `ServiceUnavailable` handling, error extraction/classification
via `model_pool`, settled-output salvage, wrap-up nudges, and bounded retries.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import appstate
import model_pool
from opencode_client import ServiceError, ServiceUnavailable, idle_state, session_alive


def _permission_title(first: dict) -> str:
    """A permission request carries no title (action/resources/save/source)."""
    action = str(first.get("action", ""))
    resources = " ".join(str(r) for r in (first.get("resources") or []))
    return f"permission: {action} {resources}".strip()[:200]


def park_snapshot(client, session_id: str) -> dict | None:
    """The measured park payload for a session, or None when it is working.

    A form or permission request parks whatever is being tracked. Transient
    404 SessionNotFound on /form and /permission while the session itself lives
    is tolerated as "no park" (`ok404=True`).
    """
    forms = client.forms(session_id, ok404=True)
    perms = client.permissions(session_id, ok404=True)
    if not forms and not perms:
        return None
    first = forms[0] if forms else perms[0]
    kind = "question" if forms else "permission"
    if kind == "permission":
        title = _permission_title(first)
    else:
        title = first.get("title", "")
    return {"kind": kind, "title": title, "fields": first.get("fields", [])}


@dataclass(frozen=True)
class PollResult:
    state: str                         # "running" | "parked" | "paused" | "succeeded" | "failed"
    park_snapshot: dict | None = None
    messages: tuple[dict, ...] = ()
    outcome: str = ""
    error_kind: str = ""
    error_text: str = ""
    error_note: str = ""


def poll_session(client, session_id: str) -> PollResult:
    """Poll a live OpenCode session once. Park wins over idle."""
    try:
        snapshot = park_snapshot(client, session_id)
        if snapshot is not None:
            return PollResult(state="parked", park_snapshot=snapshot)
        try:
            msgs = client.messages(session_id)
        except ServiceError as exc:
            if exc.status == 404 and session_alive(client, session_id):
                return PollResult(state="running")
            raise
        idle = idle_state(msgs)
    except ServiceUnavailable as exc:
        return PollResult(state="paused", error_text=str(exc))
    except ServiceError as exc:
        return PollResult(
            state="failed",
            error_kind=model_pool.classify_error(str(exc)),
            error_text=str(exc),
            error_note=f"poll failed: {exc}"[:300],
        )

    msg_tuple = tuple(msgs or ())
    if idle is None:
        return PollResult(state="running", messages=msg_tuple)
    if idle.outcome == "succeeded":
        return PollResult(state="succeeded", messages=msg_tuple, outcome=idle.outcome)

    err_text = model_pool.extract_session_error(msgs)
    kind = model_pool.classify_error(err_text)
    detail = f": {err_text}" if err_text else ""
    return PollResult(
        state="failed",
        messages=msg_tuple,
        outcome=idle.outcome,
        error_kind=kind,
        error_text=err_text,
        error_note=f"session {idle.outcome}{detail}"[:300],
    )


@dataclass(frozen=True)
class TurnResult:
    state: str                         # "succeeded" | "failed" | "parked" | "timeout" | "service_unavailable" | "error" | "settled"
    note: str = ""
    error_kind: str = ""
    error_text: str = ""
    outcome: str = ""
    park_snapshot: dict | None = None
    messages: tuple[dict, ...] = ()
    value: object = None


@dataclass(frozen=True)
class BlockingResult:
    ok: bool
    value: object = None
    session_id: str = ""
    error_kind: str = ""
    error_note: str = ""
    attempts: int = 0


def _interrupt_quietly(client, sid: str) -> None:
    if not sid:
        return
    try:
        client.interrupt(sid)
    except Exception:  # noqa: BLE001
        pass


def wait_for_turn(
    client,
    sid: str,
    *,
    timeout_s: float = 900.0,
    poll_interval_s: float = 1.0,
    unavailable_grace_s: float = 0.0,
    interrupt_on_park: bool = True,
    interrupt_on_timeout: bool = True,
    on_running: Callable[[tuple[dict, ...]], TurnResult | None] | None = None,
    on_suspended: Callable[[], None] | None = None,
    on_resumed: Callable[[float], None] | None = None,
) -> TurnResult:
    """Wait for a single turn on `sid` to finish, park, time out, or fail.

    When `unavailable_grace_s > 0`, transient `ServiceUnavailable` errors
    suspend polling and shift the deadline forward rather than aborting
    immediately. `on_running` may return a `TurnResult` to stop early (used by
    `run_blocking_session` for settled-output salvage).
    """
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout_s))
    sleep_s = max(0.001, float(poll_interval_s))
    grace_s = max(0.0, float(unavailable_grace_s or 0.0))
    suspended_since: float | None = None
    last_unavailable = ""

    def _resume() -> None:
        nonlocal deadline, suspended_since, last_unavailable
        if suspended_since is None:
            return
        paused_for = max(0.0, time.monotonic() - suspended_since)
        deadline += paused_for
        suspended_since = None
        last_unavailable = ""
        if on_resumed is not None:
            on_resumed(paused_for)

    while True:
        now = time.monotonic()
        if now >= deadline and suspended_since is None:
            if interrupt_on_timeout:
                _interrupt_quietly(client, sid)
            return TurnResult(
                state="timeout",
                note=f"turn timed out after {timeout_s:g}s",
                error_kind="timeout",
            )
        try:
            res = poll_session(client, sid)
        except (ServiceError, OSError) as exc:
            return TurnResult(
                state="error",
                note=f"service error: {exc}"[:300],
                error_kind=model_pool.classify_error(str(exc)),
                error_text=str(exc),
            )

        if res.state == "paused":
            if res.error_text:
                last_unavailable = res.error_text
            unavail_note = (
                f"OpenCode service unavailable during turn: {last_unavailable}"
                if last_unavailable
                else "OpenCode service unavailable during turn"
            )[:300]
            if grace_s <= 0.0:
                return TurnResult(
                    state="service_unavailable",
                    note=unavail_note,
                    error_kind="service_unavailable",
                    error_text=last_unavailable,
                )
            err_now = time.monotonic()
            if suspended_since is None:
                suspended_since = now
                if on_suspended is not None:
                    on_suspended()
            elapsed_grace = err_now - suspended_since
            if elapsed_grace >= grace_s:
                return TurnResult(
                    state="service_unavailable",
                    note=unavail_note,
                    error_kind="service_unavailable",
                    error_text=last_unavailable,
                )
            time.sleep(min(sleep_s, max(0.0, grace_s - elapsed_grace)))
            continue

        _resume()
        if res.state == "succeeded":
            return TurnResult(
                state="succeeded",
                outcome=res.outcome or "succeeded",
                messages=res.messages,
            )
        if res.state == "parked":
            if interrupt_on_park:
                _interrupt_quietly(client, sid)
            snap = res.park_snapshot or {}
            title = str(snap.get("title") or "")
            note = f"agent parked ({snap.get('kind', 'question')})"
            if title:
                note += f": {title}"
            return TurnResult(
                state="parked",
                note=note[:300],
                error_kind="parked_unexpected",
                park_snapshot=snap,
            )
        if res.state == "failed":
            detail = (res.error_note or res.error_text
                      or (f"session {res.outcome}" if res.outcome
                          else "session failed"))
            state = "failed" if res.outcome else "error"
            return TurnResult(
                state=state,
                note=detail[:300],
                error_kind=res.error_kind,
                error_text=res.error_text,
                outcome=res.outcome,
                messages=res.messages,
            )
        if on_running is not None:
            early = on_running(res.messages)
            if early is not None:
                return early
        time.sleep(min(sleep_s, max(0.0, deadline - time.monotonic())))


def _safe_parse(parse_fn: Callable[[Path], object] | None, path: Path | None):
    if parse_fn is None or path is None:
        return None
    try:
        return parse_fn(path)
    except (OSError, ValueError):
        return None


def _notify_finished(cb: Callable[[str, str], None] | None, sid: str, outcome: str) -> None:
    if cb is None or not sid:
        return
    try:
        cb(sid, outcome)
    except Exception:  # noqa: BLE001
        pass


def _save_checkpoint(state_path: Path | None, sid: str, attempt: int, title: str, status: str) -> None:
    if state_path is None:
        return
    try:
        appstate.write_json(state_path, {
            "session_id": sid,
            "attempt": attempt,
            "title": title,
            "status": status,
        })
    except OSError:
        pass


def _clear_checkpoint(state_path: Path | None) -> None:
    if state_path is None:
        return
    try:
        state_path.unlink(missing_ok=True)
    except OSError:
        pass


def _resumable_session_id(client, state_path: Path | None) -> str:
    if state_path is None or not state_path.is_file():
        return ""
    raw = appstate.read_json(state_path, None, want=dict)
    if not isinstance(raw, dict):
        return ""
    sid = str(raw.get("session_id") or "").strip()
    status = str(raw.get("status") or "").strip()
    if sid and status in ("running", "suspended"):
        try:
            if session_alive(client, sid):
                return sid
        except Exception:  # noqa: BLE001
            return ""
    return ""


def run_blocking_session(
    client,
    *,
    directory: Path,
    title: str,
    brief: str | Callable[[int], tuple[str, Path | None]],
    permissions: list[dict],
    model: dict | None,
    out_path: Path | None = None,
    parse_fn: Callable[[Path], object] | None = None,
    timeout_s: float = 480.0,
    poll_interval_s: float = 1.0,
    max_attempts: int = 2,
    wrapup_ratio: float | None = None,
    wrapup_prompt: Callable[[Path], str] | str | None = None,
    on_session_finished: Callable[[str, str], None] | None = None,
    state_path: Path | None = None,
    unavailable_grace_s: float = 0.0,
) -> BlockingResult:
    """Run a bounded non-interactive OpenCode session with optional output-file validation.

    When `state_path` is provided, active session metadata is checkpointed so a
    restarted caller can reattach to a still-alive OpenCode session instead of
    spawning duplicate work. When `unavailable_grace_s > 0`, transient
    `ServiceUnavailable` errors suspend polling and shift the deadline forward
    rather than aborting immediately.
    """
    last_err = "session output missing or malformed"
    last_kind = "invalid_output"
    last_sid = ""
    total_attempts = max(1, int(max_attempts))
    settle_s = min(5.0, max(0.05, poll_interval_s * 3))
    grace_s = max(0.0, float(unavailable_grace_s or 0.0))

    for attempt in range(1, total_attempts + 1):
        if callable(brief):
            brief_text, attempt_out = brief(attempt)
        else:
            brief_text, attempt_out = brief, out_path

        resumed_sid = _resumable_session_id(client, state_path) if attempt == 1 else ""
        if not resumed_sid and attempt_out is not None:
            try:
                attempt_out.unlink(missing_ok=True)
            except OSError:
                pass

        sid = ""
        try:
            if resumed_sid:
                sid = resumed_sid
                last_sid = sid
                _save_checkpoint(state_path, sid, attempt, title, "running")
            else:
                sid = client.create_session(
                    Path(directory),
                    title,
                    model=model,
                    permissions=permissions,
                )
                last_sid = sid
                _save_checkpoint(state_path, sid, attempt, title, "running")
                client.prompt(sid, brief_text)
            started_mono = time.monotonic()
            wrapup_at = (started_mono + timeout_s * wrapup_ratio) if wrapup_ratio is not None else None
            nudged = False
            last_mtime = -1.0
            ready_since: float | None = None

            def _on_suspended() -> None:
                _save_checkpoint(state_path, sid, attempt, title, "suspended")

            def _on_resumed(paused_for: float) -> None:
                nonlocal wrapup_at
                if wrapup_at is not None:
                    wrapup_at += paused_for
                _save_checkpoint(state_path, sid, attempt, title, "running")

            def _on_running(_msgs: tuple[dict, ...]) -> TurnResult | None:
                nonlocal nudged, last_mtime, ready_since
                if attempt_out is not None and parse_fn is not None and attempt_out.is_file():
                    try:
                        mt = attempt_out.stat().st_mtime
                    except OSError:
                        mt = -1.0
                    if mt != last_mtime:
                        last_mtime = mt
                        ready_since = time.monotonic()
                    elif ready_since is not None and (time.monotonic() - ready_since) >= settle_s:
                        early = _safe_parse(parse_fn, attempt_out)
                        if early is not None:
                            _interrupt_quietly(client, sid)
                            return TurnResult(state="settled", value=early)
                elif (
                    wrapup_at is not None
                    and wrapup_prompt is not None
                    and not nudged
                    and time.monotonic() >= wrapup_at
                ):
                    nudged = True
                    msg = wrapup_prompt(attempt_out) if callable(wrapup_prompt) else str(wrapup_prompt)
                    try:
                        client.prompt(sid, msg)
                    except (ServiceError, ServiceUnavailable, OSError):
                        pass
                return None

            turn = wait_for_turn(
                client,
                sid,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                unavailable_grace_s=grace_s,
                interrupt_on_park=True,
                interrupt_on_timeout=True,
                on_running=_on_running,
                on_suspended=_on_suspended,
                on_resumed=_on_resumed,
            )

            if turn.state == "settled":
                _clear_checkpoint(state_path)
                _notify_finished(on_session_finished, sid, "settled")
                return BlockingResult(
                    ok=True, value=turn.value, session_id=sid, attempts=attempt,
                )
            if turn.state == "parked":
                _clear_checkpoint(state_path)
                _notify_finished(on_session_finished, sid, "parked")
                return BlockingResult(
                    ok=False, session_id=sid,
                    error_kind="parked_unexpected",
                    error_note="session parked unexpectedly",
                    attempts=attempt,
                )
            if turn.state == "timeout":
                _clear_checkpoint(state_path)
                salvaged = _safe_parse(parse_fn, attempt_out)
                if salvaged is not None:
                    _notify_finished(on_session_finished, sid, "timeout_salvaged")
                    return BlockingResult(
                        ok=True, value=salvaged, session_id=sid, attempts=attempt,
                    )
                _notify_finished(on_session_finished, sid, "timeout")
                return BlockingResult(
                    ok=False, session_id=sid,
                    error_kind="timeout",
                    error_note=f"session timed out after {timeout_s}s",
                    attempts=attempt,
                )
            if turn.state == "service_unavailable":
                _interrupt_quietly(client, sid)
                _clear_checkpoint(state_path)
                _notify_finished(on_session_finished, sid, "service_unavailable")
                detail = turn.error_text or turn.note
                return BlockingResult(
                    ok=False, session_id=sid or last_sid,
                    error_kind="service_unavailable",
                    error_note=f"service unavailable: {detail}"[:300],
                    attempts=attempt,
                )
            if turn.state == "error":
                _interrupt_quietly(client, sid)
                _clear_checkpoint(state_path)
                _notify_finished(on_session_finished, sid, "service_error")
                detail = turn.error_text or turn.note
                return BlockingResult(
                    ok=False, session_id=sid or last_sid,
                    error_kind=turn.error_kind or model_pool.classify_error(detail),
                    error_note=f"service error: {detail}"[:300],
                    attempts=attempt,
                )

            _clear_checkpoint(state_path)
            _notify_finished(on_session_finished, sid, turn.outcome or turn.state)
            if turn.state != "succeeded":
                return BlockingResult(
                    ok=False, session_id=sid,
                    error_kind=turn.error_kind,
                    error_note=turn.note[:300],
                    attempts=attempt,
                )
        except ServiceUnavailable as exc:
            _interrupt_quietly(client, sid)
            _clear_checkpoint(state_path)
            _notify_finished(on_session_finished, sid, "service_unavailable")
            return BlockingResult(
                ok=False, session_id=sid or last_sid,
                error_kind="service_unavailable",
                error_note=f"service unavailable: {exc}"[:300],
                attempts=attempt,
            )
        except (ServiceError, OSError) as exc:
            _interrupt_quietly(client, sid)
            _clear_checkpoint(state_path)
            _notify_finished(on_session_finished, sid, "service_error")
            return BlockingResult(
                ok=False, session_id=sid or last_sid,
                error_kind=model_pool.classify_error(str(exc)),
                error_note=f"service error: {exc}"[:300],
                attempts=attempt,
            )

        if parse_fn is None:
            return BlockingResult(ok=True, value=None, session_id=sid, attempts=attempt)

        parsed = _safe_parse(parse_fn, attempt_out)
        if parsed is not None:
            return BlockingResult(ok=True, value=parsed, session_id=sid, attempts=attempt)
        name = attempt_out.name if attempt_out is not None else "output"
        last_err = f"output JSON missing or malformed at {name}"
        last_kind = "invalid_output"

    return BlockingResult(
        ok=False, session_id=last_sid,
        error_kind=last_kind, error_note=last_err[:300], attempts=total_attempts,
    )
