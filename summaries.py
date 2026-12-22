"""Diff summaries: a cached DeepSeek description of what is about to land.

One record per (repo, diff hash). Generation runs in the caller's thread or a
background thread; the record's status is the whole state machine:
generating -> ready | failed. `freshen` ages an interrupted generation out.
"""
from __future__ import annotations

import dataclasses
import datetime, hashlib, json, os, time, urllib.request, urllib.error, uuid
from dataclasses import dataclass, replace
from pathlib import Path

import appstate
from opencode_client import ServiceError, ServiceUnavailable, idle_state, session_alive
import usage

SUMMARIES_DIR = appstate.data_path("summaries")
ANNOTATIONS_PATH = appstate.data_path("annotations.json")
MAX_DIFF_CHARS = 12000
STALE_AFTER_S = 120
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
TIMEOUT_S = 45


@dataclass(frozen=True)
class Summary:
    repo: str
    shas: tuple[str, ...]
    diff_sha256: str
    status: str                    # generating | ready | failed
    text: dict | None              # {"what": str, "check": [str]}
    provenance: dict               # {"gate": str, "source": str, "notes": [str]}
    meta: dict                     # model, generated_at, bytes_sent, truncated
    error: str | None
    started_at: str


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(text: str) -> datetime.datetime:
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)


def diff_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def key_for(repo: str, sha: str) -> str:
    return f"{repo}-{sha[:10]}"


def _path(key: str) -> Path:
    return SUMMARIES_DIR / f"{key}.json"


def load(key: str) -> Summary | None:
    """The record at `key`, or None when it was never generated.

    Strict like the other stores: a file that exists but is unparseable or
    malformed raises rather than reading as a missing record.
    """
    path = _path(key)
    raw = appstate.read_json(path, None, want=dict)
    if raw is None:
        return None
    try:
        return Summary(**raw)
    except TypeError as exc:
        raise ValueError(f"{path}: malformed summary ({exc})") from exc


def save(s: Summary) -> None:
    appstate.write_json(_path(key_for(s.repo, s.diff_sha256)),
                        dataclasses.asdict(s))


def notes() -> dict:
    """The human annotations; absent file reads as no annotations."""
    return appstate.read_json(ANNOTATIONS_PATH, {}, want=dict)


def api_key() -> str:
    """The DeepSeek key: env wins, else secrets.json in data_dir (or FOREMAN_ROOT fallback).

    Paths are resolved at call time so tests can relocate
    appstate.data_dir() or appstate.FOREMAN_ROOT.
    """
    env = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env:
        return env
    primary = appstate.data_dir() / "secrets.json"
    if primary.exists():
        data = appstate.read_json(primary, {}, want=dict)
    else:
        data = appstate.read_json(appstate.FOREMAN_ROOT / "secrets.json", {},
                                  want=dict)
    value = data.get("deepseek_api_key", "")
    return value.strip() if isinstance(value, str) else ""


def freshen(s: Summary, now: str | None = None) -> Summary:
    """A `generating` record older than STALE_AFTER_S is a dead process."""
    if s.status != "generating":
        return s
    try:
        current = _parse_stamp(now) if now else datetime.datetime.now(
            datetime.timezone.utc)
        age = current - _parse_stamp(s.started_at)
    except ValueError:
        return replace(s, status="failed",
                       error="generation was interrupted")
    if age.total_seconds() > STALE_AFTER_S:
        return replace(s, status="failed",
                       error="generation was interrupted")
    return s


def _unfence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    return text


def parse_reply(raw: str) -> dict:
    """The model's reply as {"what": str, "check": [str]}.

    Formatting never fails the feature: a reply that is not a JSON object
    becomes the `what` text with an empty checklist.
    """
    try:
        obj = json.loads(_unfence(raw))
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        return {"what": raw.strip(), "check": []}
    what = obj.get("what", "")
    if not isinstance(what, str):
        what = str(what)
    checks = obj.get("check", [])
    if not isinstance(checks, list):
        checks = []
    return {"what": what,
            "check": [c if isinstance(c, str) else str(c) for c in checks]}


def build_prompt(app: str, subjects, tasks, provenance, diff: str,
                 truncated: bool) -> tuple[str, str]:
    """The system and user prompts for one summary generation."""
    system = (
        "You are a careful senior reviewer preparing a human to land a "
        "change. Describe what the diff does and what deserves checking. "
        'Answer with JSON only, in exactly this shape: {"what": "...", '
        '"check": ["..."]}. "what" is two to four dense sentences; each '
        '"check" is one concrete thing to verify before landing.')
    subject_lines = "\n".join(f"- {s}" for s in subjects) or "- (none)"
    task_lines = "\n".join(f"- {t}" for t in tasks) or "- (none)"
    cut = ""
    if truncated:
        cut = (f"\nThe diff below was truncated to its first "
               f"{MAX_DIFF_CHARS} characters.\n")
    user = (
        f"App: {app}\n\n"
        f"Commits about to land:\n{subject_lines}\n\n"
        f"Tasks behind them:\n{task_lines}\n\n"
        f"Provenance facts:\n"
        f"{json.dumps(provenance, indent=2, sort_keys=True)}\n"
        f"{cut}\n"
        f"Diff:\n{diff}\n")
    return system, user


def call_deepseek(system: str, user: str, model: str, key: str) -> str:
    """One chat completion; returns the message content (JSON text).

    Every failure a caller can act on is an OSError carrying the response
    body or the reason, so `generate` has one exception to catch.
    """
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    request = urllib.request.Request(
        DEEPSEEK_URL, data=payload,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise OSError(f"deepseek: HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise OSError(f"deepseek: {exc.reason}") from exc
    except (OSError, ValueError) as exc:
        raise OSError(f"deepseek: unreadable reply ({exc})") from exc
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise OSError(f"deepseek: unexpected reply shape ({exc})") from exc
    if not isinstance(content, str):
        raise OSError(f"deepseek: message content is {type(content).__name__}")
    usage.record_api(f"deepseek-{uuid.uuid4().hex}", role="summary_direct",
                     model=str(model or ""), usage=data.get("usage"))
    return content


def _assistant_reply_text(messages) -> str:
    """Extract the final assistant text block from an OpenCode message list."""
    for m in reversed(messages or ()):
        if not isinstance(m, dict) or m.get("type") != "assistant":
            continue
        parts = []
        for part in m.get("content") or ():
            if isinstance(part, dict) and part.get("type") == "text":
                t = str(part.get("text") or "").strip()
                if t:
                    parts.append(t)
        if parts:
            return "\n".join(parts)
    return ""


def call_opencode(
    system: str,
    user: str,
    model: dict | None,
    client,
    *,
    poll_interval_s: float = 0.5,
    timeout_s: float = 90.0,
) -> str:
    """Generate one summary via OpenCode using the configured Executor model.

    Raises OSError on service/timeout/empty failures to match `generate()`.
    """
    sid = ""
    try:
        sid = client.create_session(
            appstate.FOREMAN_ROOT,
            "foreman: diff summary",
            model=model,
            permissions=[],
        )
        client.prompt(sid, f"{system}\n\n{user}")
        deadline = time.monotonic() + timeout_s
        idle = None
        msgs = []
        while time.monotonic() < deadline:
            if client.forms(sid, ok404=True) or client.permissions(sid, ok404=True):
                try:
                    client.interrupt(sid)
                except Exception:  # noqa: BLE001
                    pass
                raise OSError("opencode summary: session parked unexpectedly")
            try:
                msgs = client.messages(sid)
            except ServiceError as exc:
                if exc.status == 404 and session_alive(client, sid):
                    time.sleep(poll_interval_s)
                    continue
                raise
            idle = idle_state(msgs)
            if idle is not None:
                break
            time.sleep(poll_interval_s)
        if idle is None:
            try:
                client.interrupt(sid)
            except Exception:  # noqa: BLE001
                pass
            raise OSError(f"opencode summary: timed out after {timeout_s}s")
        if idle.outcome != "succeeded":
            import model_pool
            err_text = model_pool.extract_session_error(msgs)
            detail = f": {err_text}" if err_text else ""
            raise OSError(f"opencode summary: session {idle.outcome}{detail}"[:300])
        reply = _assistant_reply_text(msgs)
        if not reply:
            raise OSError("opencode summary: empty assistant reply")
        return reply
    except OSError:
        raise
    except (ServiceError, ServiceUnavailable, ValueError) as exc:
        if sid:
            try:
                client.interrupt(sid)
            except Exception:  # noqa: BLE001
                pass
        raise OSError(f"opencode summary: {exc}") from exc
    finally:
        if sid:
            usage.record_from_client(client, sid, role="summary")


def provenance_for(repo: str, shas, gate, source: str) -> dict:
    """The facts the summary may speak to, assembled from foreman's records.

    The model never supplies provenance: this reads the gate result and the
    human annotations for the given commits.
    """
    if isinstance(gate, dict):
        passed = gate.get("passed")
        verdict = {True: "passed", False: "failed"}.get(passed, "unknown")
    else:
        verdict = "unknown"
    known = notes()
    found = []
    for sha in shas:
        note = known.get(f"{repo}:{sha}")
        if note:
            found.append(note if isinstance(note, str) else str(note))
    return {"gate": verdict, "source": source or "", "notes": found}


def _finish(s: Summary, *, status: str, text: dict | None = None,
            error: str | None = None) -> Summary:
    out = replace(s, status=status, text=text, error=error,
                  meta={**s.meta, "generated_at": _now()})
    save(out)
    return out


def generate(repo: str, diff_text: str, *, shas, subjects, tasks, provenance,
             transport=call_deepseek, key=None,
             model: str = "deepseek-flash") -> Summary:
    """Generate one summary and persist each state, returning the record.

    The `generating` save comes first so a crash mid-call leaves a state the
    reader can age out; `bytes_sent` counts the capped diff.
    """
    digest = diff_sha(diff_text)
    truncated = len(diff_text) > MAX_DIFF_CHARS
    capped = diff_text[:MAX_DIFF_CHARS]
    generating = Summary(
        repo=repo, shas=shas, diff_sha256=digest, status="generating",
        text=None, provenance=provenance,
        meta={"model": model, "generated_at": None,
              "bytes_sent": len(capped.encode("utf-8")),
              "truncated": truncated},
        error=None, started_at=_now())
    save(generating)
    system, user = build_prompt(repo, subjects, tasks, provenance, capped,
                                truncated)
    try:
        raw = transport(system, user, model, key)
    except OSError as exc:
        return _finish(generating, status="failed", error=str(exc))
    return _finish(generating, status="ready", text=parse_reply(raw))
