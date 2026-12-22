"""Peer-reviewed question auto-resolver for parked batch and repair sessions.

Runs a fail-closed two-agent pipeline in read-only OpenCode sessions:
1. Proposer evaluates the parked `question` form against the session transcript,
   task specification, `family/guidelines.md`, and repo code, returning
   `significance` ("routine" | "significant"), `answer`, `reasoning`, and a
   1-line `summary`.
2. Independent Verifier audits the question and Proposer's answer against the
   significance boundary and guidelines, returning `verdict` ("approve" |
   "escalate" | "reject") and `reason`.

Only when Proposer = "routine", Verifier = "approve", the answer strictly
validates against every form field/option, and the exact `form_id` is still
waiting on the session does Foreman submit `reply_form`. Otherwise the question
escalates to `Needs You` carrying the Proposer draft and Verifier note.
"""
from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import appstate
from opencode_client import ServiceError, ServiceUnavailable, idle_state, session_alive
import usage

AUTO_ANSWERS_DIR: Path = appstate.data_path("auto_answers")
GUIDELINES_PATH: Path = appstate.guidelines_path()
_INITIAL_GUIDELINES_PATH = GUIDELINES_PATH
MAX_AUTO_ANSWERS_PER_SESSION = 2
RESOLVE_TIMEOUT_S = 180.0


def _guidelines_path() -> Path:
    if GUIDELINES_PATH != _INITIAL_GUIDELINES_PATH:
        return GUIDELINES_PATH
    return appstate.guidelines_path()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uid() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


@dataclass(frozen=True)
class AutoAnswerRecord:
    id: str
    repo: str
    source_kind: str              # "batch" | "repair"
    source_id: str
    task_id: str
    lineage_id: str
    session_id: str
    form_id: str
    question_title: str
    status: str                   # "resolving" | "answered" | "escalated" | "failed"
    significance: str             # "routine" | "significant" | ""
    proposer_answer: dict
    proposer_reasoning: str
    verifier_verdict: str         # "approve" | "escalate" | "reject" | ""
    verifier_reason: str
    summary: str
    started: str
    finished: str = ""


def _path(rid: str) -> Path:
    return AUTO_ANSWERS_DIR / f"{rid}.json"


def save(rec: AutoAnswerRecord) -> None:
    appstate.write_json(_path(rec.id), dataclasses.asdict(rec))


def load(rid: str) -> AutoAnswerRecord:
    p = _path(rid)
    raw = appstate.read_json(p, None, want=dict)
    if raw is None:
        raise ValueError(f"{p}: no such auto-answer record")
    raw.setdefault("proposer_answer", {})
    raw.setdefault("finished", "")
    try:
        return AutoAnswerRecord(**raw)
    except TypeError as exc:
        raise ValueError(f"{p}: malformed auto-answer record ({exc})") from exc


def list_ids() -> list[str]:
    if not AUTO_ANSWERS_DIR.is_dir():
        return []
    return sorted(
        (
            p.stem
            for p in AUTO_ANSWERS_DIR.glob("[!.]*.json")
            if not p.stem.endswith("-proposer") and not p.stem.endswith("-verifier")
        ),
        reverse=True,
    )


def load_all() -> tuple[list[AutoAnswerRecord], list[str]]:
    good: list[AutoAnswerRecord] = []
    bad: list[str] = []
    for rid in list_ids():
        try:
            good.append(load(rid))
        except (ValueError, OSError):
            bad.append(rid)
    good.sort(key=lambda r: (r.started or "", r.id or ""), reverse=True)
    return good, bad


def find_for_form(session_id: str, form_id: str) -> AutoAnswerRecord | None:
    if not session_id or not form_id:
        return None
    for rec in load_all()[0]:
        if rec.session_id == session_id and rec.form_id == form_id:
            return rec
    return None


def has_resolving_for_session(session_id: str) -> bool:
    if not session_id:
        return False
    return any(
        r.session_id == session_id and r.status == "resolving"
        for r in load_all()[0]
    )


def answered_count(session_id: str) -> int:
    if not session_id:
        return 0
    return sum(
        1 for r in load_all()[0]
        if r.session_id == session_id and r.status == "answered"
    )


def decisions_for_landing(
    repo: str,
    *,
    task_ids: Sequence[str] = (),
    lineage_id: str = "",
) -> tuple[dict, ...]:
    """Return compact Field Note decision entries for auto-answered questions on this branch."""
    tset = {t for t in task_ids if t}
    out: list[dict] = []
    seen: set[str] = set()
    for r in reversed(load_all()[0]):  # chronological oldest-first
        if r.repo != repo or r.status != "answered":
            continue
        matched = (r.task_id and r.task_id in tset) or (lineage_id and r.lineage_id == lineage_id)
        if not matched or r.id in seen:
            continue
        seen.add(r.id)
        out.append({
            "id": r.id,
            "summary": r.summary or r.question_title,
            "question": r.question_title,
            "reasoning": r.proposer_reasoning,
        })
    return tuple(out)


def reconcile_interrupted() -> int:
    """Escalate stale `resolving` records after a server restart so `Needs You` surfaces them."""
    n = 0
    for rec in load_all()[0]:
        if rec.status != "resolving":
            continue
        save(replace(
            rec,
            status="escalated",
            verifier_reason="interrupted: server restarted while resolving",
            finished=_stamp(),
        ))
        n += 1
    return n


def validate_answer(fields: Sequence[dict], raw_answer: object) -> dict | None:
    """Strictly validate an answer dict against form fields and option values."""
    if not isinstance(raw_answer, dict) or not fields:
        return None
    cleaned: dict[str, str] = {}
    for f in fields:
        if not isinstance(f, dict):
            continue
        key = str(f.get("key") or "").strip()
        if not key:
            continue
        val = raw_answer.get(key)
        if not isinstance(val, str) or not val.strip():
            return None
        val_s = val.strip()
        opts = f.get("options") or []
        if opts:
            allowed = {str(o.get("value", "")) for o in opts if isinstance(o, dict)}
            if val_s not in allowed:
                return None
        cleaned[key] = val_s
    return cleaned if cleaned else None


def _transcript_tail(messages: Sequence[dict], max_chars: int = 3500) -> str:
    lines: list[str] = []
    for m in messages[-12:]:
        role = str(m.get("type") or "")
        if role == "user":
            text = str(m.get("text") or "").strip()
            if text:
                lines.append(f"[user] {text[:600]}")
        elif role == "assistant":
            for part in m.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "text":
                    t = str(part.get("text") or "").strip()
                    if t:
                        lines.append(f"[assistant] {t[:600]}")
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        return joined[-max_chars:]
    return joined or "(no transcript available)"


def _format_form(form: dict) -> str:
    title = str(form.get("title") or "").strip()
    lines = [f"Question title: {title}"]
    for f in form.get("fields") or []:
        if not isinstance(f, dict):
            continue
        key = str(f.get("key") or "")
        ftitle = str(f.get("title") or key)
        desc = str(f.get("description") or "").strip()
        opts = f.get("options") or []
        lines.append(f"- Field key={key!r} ({ftitle})" + (f": {desc}" if desc else ""))
        for o in opts:
            if isinstance(o, dict):
                lines.append(f"    option value={o.get('value')!r}: {o.get('label') or o.get('value')}")
    return "\n".join(lines)


def proposer_brief(
    repo: str,
    repo_path: Path,
    out_path: Path,
    *,
    form: dict,
    transcript: str,
    task_spec: str,
) -> str:
    return f"""You are Agent 1 (Proposer) in Foreman's peer-reviewed question auto-resolver for `{repo}`.
An autonomous coding/repair agent parked on a question form. Decide whether this question is
routine (answerable from the task spec, codebase conventions, and `family/guidelines.md`) or
significant (requires the human product owner).

Repository root (read-only): {repo_path}
Family contract (read-only): {_guidelines_path()}
Output file: {out_path}

Task / repair context:
{task_spec or "(see session transcript)"}

Parked session transcript tail:
{transcript}

Parked question form:
{_format_form(form)}

Mark `"significance": "significant"` if answering would:
- Cut, expand, or contradict explicit user-visible scope from the task specification
- Change global hardware keypad roles (`Call`, `*`, `#`) or family-wide UX contracts
- Add/remove Android permissions, Gradle/TOML dependencies, or cross-repo `family/` changes
- Make a genuine product/UX judgment call where two distinct user-facing behaviours are both plausible

Otherwise mark `"significance": "routine"` (Room/DataStore schema migrations, local file placement,
test structure, naming, or following existing `family/guidelines.md` conventions are routine).

Do NOT edit any source files in `{repo_path}`. Write ONLY strict JSON to `{out_path}` and stop:
```json
{{
  "significance": "routine",
  "answer": {{"<field_key>": "<exact option value or text>"}},
  "reasoning": "1-2 concise sentences citing spec, guidelines, or code.",
  "summary": "1-line plain-English summary of the decision for Field Notes."
}}
```
"""


def verifier_brief(
    repo: str,
    repo_path: Path,
    out_path: Path,
    *,
    form: dict,
    transcript: str,
    task_spec: str,
    proposer_answer: dict,
    proposer_reasoning: str,
    proposer_summary: str,
) -> str:
    return f"""You are Agent 2 (Independent Verifier) auditing a proposed autonomous answer for `{repo}`.
You did NOT generate this proposal. Your job is to catch any mistake, guideline violation, or
hidden significance before Foreman submits the answer on the user's behalf.

Repository root (read-only): {repo_path}
Family contract (read-only): {_guidelines_path()}
Output file: {out_path}

Task / repair context:
{task_spec or "(see session transcript)"}

Parked session transcript tail:
{transcript}

Parked question form:
{_format_form(form)}

Agent 1 (Proposer) proposal:
- answer: {json.dumps(proposer_answer)}
- reasoning: {proposer_reasoning}
- summary: {proposer_summary}

Choose `"verdict"`:
- `"approve"`: The question is genuinely routine, does NOT cross any significance boundary
  (scope change, hardware keypad role change, manifest permission, dependency/cross-repo edit,
  or ambiguous product choice), and the proposed answer is accurate and complete.
- `"escalate"`: The question deserves the human operator's call.
- `"reject"`: The proposed answer is wrong, incomplete, or violates `family/guidelines.md` / codebase facts.

Do NOT edit any source files in `{repo_path}`. Write ONLY strict JSON to `{out_path}` and stop:
```json
{{
  "verdict": "approve",
  "reason": "1-2 concise sentences explaining why you approved, escalated, or rejected.",
  "summary": "Optional improved 1-line decision summary for Field Notes."
}}
```
"""


def _run_json_agent(
    client,
    repo_path: Path,
    title: str,
    brief: str,
    out_path: Path,
    model: dict | None,
    *,
    repo: str = "",
    poll_interval_s: float,
    timeout_s: float,
    role: str = "auto_answer",
) -> tuple[dict | None, str]:
    """Run one read-only OpenCode agent with 1 retry on missing/corrupt JSON."""
    import session_runner

    def _parse(p: Path):
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None

    res = session_runner.run_blocking_session(
        client,
        directory=appstate.FOREMAN_ROOT,
        title=title,
        brief=brief,
        permissions=appstate.read_only_permissions(Path(repo_path), extra_dirs=(AUTO_ANSWERS_DIR,)),
        model=model,
        out_path=out_path,
        parse_fn=_parse,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        max_attempts=2,
        on_session_finished=lambda sid, _out: usage.record_from_client(
            client, sid, role=role, repo=repo, extra={"title": title},
        ),
    )
    if res.ok and isinstance(res.value, dict):
        return res.value, ""
    return None, (res.error_note or "agent output missing or malformed")


def resolve_question(
    *,
    repo: str,
    repo_path: Path,
    source_kind: str,
    source_id: str,
    task_id: str,
    lineage_id: str,
    session_id: str,
    form_id: str,
    client,
    model: dict | None,
    reviewer_model: dict | None = None,
    proposer_fallback: dict | None = None,
    proposer_tier: str = "",
    free_pool: tuple[dict, ...] | list[dict] = (),
    task_spec: str = "",
    poll_interval_s: float = 1.0,
    timeout_s: float = RESOLVE_TIMEOUT_S,
) -> AutoAnswerRecord:
    """Run the two-agent peer-reviewed resolver for one parked `question` form."""
    AUTO_ANSWERS_DIR.mkdir(parents=True, exist_ok=True)
    rid = f"{repo}-{_uid()}"

    def _finish(rec: AutoAnswerRecord, status: str, **kw) -> AutoAnswerRecord:
        out = replace(rec, status=status, finished=_stamp(), **kw)
        save(out)
        return out

    rec = AutoAnswerRecord(
        id=rid,
        repo=repo,
        source_kind=source_kind,
        source_id=source_id,
        task_id=task_id,
        lineage_id=lineage_id,
        session_id=session_id,
        form_id=form_id,
        question_title="",
        status="resolving",
        significance="",
        proposer_answer={},
        proposer_reasoning="",
        verifier_verdict="",
        verifier_reason="",
        summary="",
        started=_stamp(),
    )
    save(rec)

    try:
        if client is None:
            return _finish(rec, "escalated", verifier_reason="OpenCode service unavailable")

        try:
            live_forms = client.forms(session_id, ok404=True)
        except (ServiceError, ServiceUnavailable, OSError) as exc:
            return _finish(rec, "escalated", verifier_reason=f"could not read live form: {exc}"[:300])

        if not live_forms or str(live_forms[0].get("id", "")) != form_id:
            return _finish(rec, "failed", verifier_reason="parked question moved on before resolution")

        form = live_forms[0]
        title = str(form.get("title") or "").strip()
        rec = replace(rec, question_title=title)
        save(rec)

        if answered_count(session_id) >= MAX_AUTO_ANSWERS_PER_SESSION:
            return _finish(
                rec,
                "escalated",
                verifier_reason=f"session reached max auto-answers ({MAX_AUTO_ANSWERS_PER_SESSION})",
            )

        try:
            live_msgs = client.messages(session_id)
        except (ServiceError, ServiceUnavailable, OSError):
            live_msgs = []
        transcript = _transcript_tail(live_msgs)

        # Agent 1: Proposer (with free-model failover rotation before paid fallback)
        prop_path = AUTO_ANSWERS_DIR / f"{rid}-proposer.json"
        p_brief = proposer_brief(
            repo, Path(repo_path), prop_path,
            form=form, transcript=transcript, task_spec=task_spec,
        )
        import model_pool
        import registry as registry_mod
        active_prop = model
        active_tier = proposer_tier
        tried_free: set[str] = set()
        failovers = 0
        p_data, p_err = None, ""
        while True:
            p_data, p_err = _run_json_agent(
                client, Path(repo_path), f"foreman: auto-answer proposer {repo}",
                p_brief, prop_path, active_prop,
                repo=repo,
                poll_interval_s=poll_interval_s, timeout_s=timeout_s,
                role="auto_answer_proposer",
            )
            if p_data is not None or active_tier != "free":
                break
            kind = model_pool.classify_error(p_err)
            if not model_pool.is_failover_error(kind):
                break
            model_pool.record_failure(active_prop, p_err, kind=kind)
            key = registry_mod.format_model(active_prop) if isinstance(active_prop, dict) else str(active_prop or "")
            if key:
                tried_free.add(key)
            failovers += 1
            nxt = (model_pool.pick_free(free_pool, exclude=tried_free)
                   if failovers < model_pool.MAX_FREE_FAILOVERS and free_pool else None)
            if nxt is not None:
                active_prop = nxt
                continue
            if proposer_fallback is not None:
                active_prop = proposer_fallback
                active_tier = "paid"
                continue
            break
        if p_data is None:
            return _finish(rec, "escalated", verifier_reason=f"proposer failed: {p_err}"[:300])

        sig = str(p_data.get("significance") or "").strip()
        p_reasoning = str(p_data.get("reasoning") or "").strip()
        p_summary = str(p_data.get("summary") or "").strip() or title
        raw_ans = p_data.get("answer")
        validated = validate_answer(form.get("fields") or [], raw_ans)

        if sig == "significant":
            return _finish(
                rec,
                "escalated",
                significance="significant",
                proposer_answer=validated or (raw_ans if isinstance(raw_ans, dict) else {}),
                proposer_reasoning=p_reasoning,
                verifier_reason=p_reasoning or "proposer flagged question as significant",
                summary=p_summary,
            )
        if sig != "routine" or validated is None:
            return _finish(
                rec,
                "escalated",
                significance=sig if sig in ("routine", "significant") else "",
                proposer_answer=raw_ans if isinstance(raw_ans, dict) else {},
                proposer_reasoning=p_reasoning,
                verifier_reason="proposer returned an invalid or incomplete answer",
                summary=p_summary,
            )

        # Agent 2: Independent Verifier
        ver_path = AUTO_ANSWERS_DIR / f"{rid}-verifier.json"
        v_brief = verifier_brief(
            repo, Path(repo_path), ver_path,
            form=form, transcript=transcript, task_spec=task_spec,
            proposer_answer=validated, proposer_reasoning=p_reasoning,
            proposer_summary=p_summary,
        )
        v_data, v_err = _run_json_agent(
            client, Path(repo_path), f"foreman: auto-answer verifier {repo}",
            v_brief, ver_path, reviewer_model if reviewer_model is not None else model,
            repo=repo,
            poll_interval_s=poll_interval_s, timeout_s=timeout_s,
            role="auto_answer_verifier",
        )
        if v_data is None:
            return _finish(
                rec,
                "escalated",
                significance="routine",
                proposer_answer=validated,
                proposer_reasoning=p_reasoning,
                verifier_reason=f"verifier failed: {v_err}"[:300],
                summary=p_summary,
            )

        verdict = str(v_data.get("verdict") or "").strip()
        v_reason = str(v_data.get("reason") or "").strip()
        v_summary = str(v_data.get("summary") or "").strip() or p_summary

        if verdict != "approve":
            return _finish(
                rec,
                "escalated",
                significance="routine",
                proposer_answer=validated,
                proposer_reasoning=p_reasoning,
                verifier_verdict=verdict if verdict in ("approve", "escalate", "reject") else "",
                verifier_reason=v_reason or f"verifier returned {verdict or 'unknown'}",
                summary=v_summary,
            )

        # Re-check exact form_id right before submitting reply_form
        try:
            current_forms = client.forms(session_id, ok404=True)
            if not current_forms or str(current_forms[0].get("id", "")) != form_id:
                return _finish(
                    rec,
                    "failed",
                    significance="routine",
                    proposer_answer=validated,
                    proposer_reasoning=p_reasoning,
                    verifier_verdict="approve",
                    verifier_reason="question changed before reply could be submitted",
                    summary=v_summary,
                )
            client.reply_form(session_id, form_id, validated)
        except (ServiceError, ServiceUnavailable, OSError) as exc:
            return _finish(
                rec,
                "escalated",
                significance="routine",
                proposer_answer=validated,
                proposer_reasoning=p_reasoning,
                verifier_verdict="approve",
                verifier_reason=f"reply_form failed: {exc}"[:300],
                summary=v_summary,
            )

        return _finish(
            rec,
            "answered",
            significance="routine",
            proposer_answer=validated,
            proposer_reasoning=p_reasoning,
            verifier_verdict="approve",
            verifier_reason=v_reason,
            summary=v_summary,
        )
    except Exception as exc:  # noqa: BLE001
        return _finish(
            rec,
            "escalated",
            verifier_reason=f"internal error: {type(exc).__name__}: {exc}"[:300],
        )
