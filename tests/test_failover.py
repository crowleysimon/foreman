"""Tests for transparent in-place free-model failover across dispatch, critique, auto_answer, and summaries."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import auto_answer
import batch as batch_mod
import critique
import dispatch
import model_pool
import opencode_client
import registry
import state as sweep_state
import summaries
from sweepbridge import Task, load_queue, save_queue


def _init_git_repo(repo_dir: Path, branch: str = "main") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@t"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "T"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


class _AsyncFailClient:
    def __init__(self, fail_messages: list[dict] | None = None,
                 create_errors: dict[str, Exception] | None = None,
                 json_reply_by_model: dict[str, dict] | None = None):
        self.fail_messages = fail_messages or []
        self.create_errors = create_errors or {}
        self.json_reply_by_model = json_reply_by_model or {}
        self.created: list[str] = []
        self._sid_model: dict[str, str] = {}
        self._n = 0

    def create_session(self, directory, title, model=None, permissions=None) -> str:
        key = registry.format_model(model) if isinstance(model, dict) else ""
        self.created.append(key)
        if key in self.create_errors:
            raise self.create_errors[key]
        self._n += 1
        sid = f"ses_{self._n}"
        self._sid_model[sid] = key
        return sid

    def prompt(self, sid: str, text: str) -> None:
        key = self._sid_model.get(sid, "")
        if key in self.json_reply_by_model:
            for line in text.splitlines():
                if ".json" in line and "/" in line:
                    for tok in line.split():
                        clean = tok.strip("`'\",.:;")
                        if clean.endswith(".json") and clean.startswith("/"):
                            Path(clean).parent.mkdir(parents=True, exist_ok=True)
                            Path(clean).write_text(
                                json.dumps(self.json_reply_by_model[key]),
                                encoding="utf-8",
                            )
                            break

    def messages(self, sid: str) -> list[dict]:
        key = self._sid_model.get(sid, "")
        if key in self.json_reply_by_model:
            return [{"type": "user", "text": "go"}, {"type": "idle", "outcome": "succeeded"}]
        return list(self.fail_messages)

    def forms(self, sid: str, ok404: bool = False) -> list[dict]:
        return []

    def permissions(self, sid: str, ok404: bool = False) -> list[dict]:
        return []

    def session(self, sid: str) -> dict:
        return {"id": sid, "cost": 0.0}

    def interrupt(self, sid: str) -> None:
        pass


def test_dispatch_async_free_failover_resets_to_queued_and_restores_worktree(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_mod, "BATCH_DIR", tmp_path / "batches")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    repo_dir = tmp_path / "App"
    _init_git_repo(repo_dir, branch="foreman/work")
    # Simulate partial edit made by agent before free-limit hit
    (repo_dir / "dirty.txt").write_text("half done\n", encoding="utf-8")

    b = batch_mod.new_batch("App", ["App:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
    e = batch_mod.Entry(
        task_id="App:t1", repo="App", status="running", note="", proof=None,
        session_id="ses_1", model="opencode/bad-free", model_tier="free",
    )
    b = batch_mod.Batch(id=b.id, repo=b.repo, started=b.started, entries=(e,), gate=None, origin="autopilot")
    batch_mod.save(b)

    client = _AsyncFailClient(fail_messages=[
        {"type": "user", "text": "fix it"},
        {"type": "idle", "outcome": "failed",
         "error": {"type": "provider.free-limit", "message": "Free usage limit reached.", "status": 429}},
    ])
    out = dispatch.poll_once(b.id, client, path_for=lambda _r: repo_dir)
    fresh = out.entries[0]
    assert fresh.status == "queued"
    assert fresh.session_id == ""
    assert fresh.failover_count == 1
    assert fresh.tried_free == ("opencode/bad-free",)
    assert fresh.last_error_kind == "free_limit"
    assert model_pool.is_cooling_down("opencode/bad-free") is True
    assert not (repo_dir / "dirty.txt").exists()
    assert model_pool.has_failed_free_attempt("App", "App:t1") is False


def test_dispatch_sync_failover_leaves_queued_when_free_only_exhausted(tmp_path, monkeypatch):
    import runner
    monkeypatch.setattr(batch_mod, "BATCH_DIR", tmp_path / "batches")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    monkeypatch.setattr(sweep_state, "QUEUE_DIR", tmp_path / "queues")
    repo_dir = tmp_path / "App"
    _init_git_repo(repo_dir, branch="main")
    try:
        save_queue("App", [Task(
            id="App:t1", repo="App", rule_id="sweep", finding_id="f1",
            severity="S3", summary="Small fix", evidence=(),
            status="pending", attempts=0,
        )])
        b = batch_mod.new_batch("App", ["App:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
        batch_mod.save(b)

        m1 = registry.parse_model("opencode/dead-1")
        m2 = registry.parse_model("opencode/dead-2")
        client = _AsyncFailClient(create_errors={
            "opencode/dead-1": opencode_client.ServiceError(400, "provider.no-route: Model unavailable"),
            "opencode/dead-2": opencode_client.ServiceError(400, "Upstream request failed: Model is unavailable."),
        })
        out = dispatch.start_entry(
            b.id, "App:t1", client, repo_dir,
            model=m1, model_tier="free", free_pool=(m1, m2), paid_fallback=None,
        )
        fresh = out.entries[0]
        assert fresh.status == "queued"
        assert fresh.session_id == ""
        assert "waiting" in fresh.note.lower()
        assert load_queue("App")[0].attempts == 0
    finally:
        runner.cleanup_worktree("App", repo_dir)


def test_critique_async_free_failover_resets_to_queued_and_restarts_in_place(tmp_path, monkeypatch):
    monkeypatch.setattr(critique, "CRITIQUE_DIR", tmp_path / "critiques")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    c = critique.Critique(
        id="App-1", repo="App", session_id="ses_1", status="running",
        note="", question=None, started="2026-12-03T00:00:00Z", bundle="run-1",
        model="opencode-go/beam-free", model_tier="free", origin="autopilot",
    )
    critique.save(c)

    fail_client = _AsyncFailClient(fail_messages=[
        {"type": "user", "text": "critique"},
        {"type": "idle", "outcome": "failed",
         "error": {"type": "provider.no-route", "message": "Model unavailable: opencode-go/beam-free"}},
    ])
    polled = critique.poll(c, fail_client)
    assert polled.status == "queued"
    assert polled.session_id == ""
    assert polled.failover_count == 1
    assert polled.tried_free == ("opencode-go/beam-free",)
    assert polled.error_kind == "model_unavailable"
    assert model_pool.is_cooling_down("opencode-go/beam-free") is True

    ok_client = _AsyncFailClient()
    restarted = critique.restart_queued(
        polled, tmp_path / "App", ["0001.png"], {"home": 1},
        ok_client, registry.parse_model("opencode/big-pickle"), [],
        model_tier="free",
    )
    assert restarted.id == "App-1"
    assert restarted.status == "running"
    assert restarted.model == "opencode/big-pickle"
    assert restarted.session_id != ""


def test_auto_answer_rotates_free_models_on_async_failure_then_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(auto_answer, "AUTO_ANSWERS_DIR", tmp_path / "aa")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")

    m_bad = registry.parse_model("opencode/dead-free")
    m_ok = registry.parse_model("opencode/good-free")
    m_rev = registry.parse_model("opencode-go/deepseek-v4.1-flash")

    class _AAClient(_AsyncFailClient):
        def forms(self, sid, ok404=False):
            if sid == "parent_ses":
                return [{"id": "frm_1", "title": "Pick", "fields": [
                    {"key": "q0", "title": "Pick", "options": [{"value": "A", "label": "A"}]}
                ]}]
            return []

        def reply_form(self, sid, fid, ans):
            self.replied = ans

    client = _AAClient(
        fail_messages=[
            {"type": "user", "text": "go"},
            {"type": "idle", "outcome": "failed",
             "error": {"type": "provider.no-route", "message": "Model unavailable: opencode/dead-free"}},
        ],
        json_reply_by_model={
            "opencode/good-free": {
                "significance": "routine", "answer": {"q0": "A"},
                "reasoning": "obvious", "summary": "Pick A",
            },
            "opencode-go/deepseek-v4.1-flash": {
                "verdict": "approve", "reason": "looks good",
            },
        },
    )
    rec = auto_answer.resolve_question(
        repo="App", repo_path=tmp_path, source_kind="batch", source_id="b1",
        task_id="t1", lineage_id="", session_id="parent_ses", form_id="frm_1",
        client=client, model=m_bad, reviewer_model=m_rev,
        proposer_fallback=m_rev, proposer_tier="free", free_pool=(m_bad, m_ok),
        poll_interval_s=0.01, timeout_s=5.0,
    )
    assert rec.status == "answered"
    assert client.created == ["opencode/dead-free", "opencode/good-free", "opencode-go/deepseek-v4.1-flash"]
    assert model_pool.is_cooling_down("opencode/dead-free") is True


def test_summaries_call_opencode_includes_session_error_text():
    client = _AsyncFailClient(fail_messages=[
        {"type": "user", "text": "summarize"},
        {"type": "idle", "outcome": "failed",
         "error": {"type": "provider.free-limit", "message": "Free usage limit reached.", "status": 429}},
    ])
    with pytest.raises(OSError) as exc:
        summaries.call_opencode(
            "sys", "usr", registry.parse_model("opencode/bad-free"), client,
            timeout_s=5.0, poll_interval_s=0.01,
        )
    assert "provider.free-limit" in str(exc.value)


def test_legacy_batch_and_critique_json_load_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_mod, "BATCH_DIR", tmp_path / "batches")
    monkeypatch.setattr(critique, "CRITIQUE_DIR", tmp_path / "critiques")
    batch_mod.BATCH_DIR.mkdir(parents=True, exist_ok=True)
    critique.CRITIQUE_DIR.mkdir(parents=True, exist_ok=True)

    (batch_mod.BATCH_DIR / "App-legacy.json").write_text(json.dumps({
        "id": "App-legacy", "repo": "App", "started": "2026-12-01T00:00:00Z", "gate": None,
        "entries": [{"task_id": "t1", "repo": "App", "status": "done", "note": "", "proof": None}],
    }), encoding="utf-8")
    b = batch_mod.load("App-legacy")
    assert b.origin == ""
    assert b.entries[0].tried_free == ()
    assert b.entries[0].failover_count == 0

    (critique.CRITIQUE_DIR / "App-legacy.json").write_text(json.dumps({
        "id": "App-legacy", "repo": "App", "session_id": "s1", "status": "done",
        "note": "", "question": None, "started": "2026-12-01T00:00:00Z", "bundle": "r1",
    }), encoding="utf-8")
    c = critique.load("App-legacy")
    assert c.origin == ""
    assert c.tried_free == ()
    assert c.failover_count == 0


def test_dispatch_reconcile_restores_worktree_on_async_free_failover(tmp_path, monkeypatch):
    monkeypatch.setattr(batch_mod, "BATCH_DIR", tmp_path / "batches")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    repo_dir = tmp_path / "App"
    _init_git_repo(repo_dir, branch="foreman/work")
    (repo_dir / "partial.txt").write_text("leftover\n", encoding="utf-8")

    b = batch_mod.new_batch("App", ["App:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
    e = batch_mod.Entry(
        task_id="App:t1", repo="App", status="running", note="", proof=None,
        session_id="ses_1", model="opencode/bad-free", model_tier="free",
    )
    b = batch_mod.Batch(id=b.id, repo=b.repo, started=b.started, entries=(e,), gate=None, origin="autopilot")
    batch_mod.save(b)

    client = _AsyncFailClient(fail_messages=[
        {"type": "user", "text": "fix"},
        {"type": "idle", "outcome": "failed",
         "error": {"type": "provider.free-limit", "message": "Free usage limit reached.", "status": 429}},
    ])
    dispatch.reconcile(client, path_for=lambda _r: repo_dir)
    reloaded = batch_mod.load(b.id).entries[0]
    assert reloaded.status == "queued"
    assert not (repo_dir / "partial.txt").exists()


def test_dispatch_start_entry_persists_tried_free_on_sync_failover(tmp_path, monkeypatch):
    import runner
    monkeypatch.setattr(batch_mod, "BATCH_DIR", tmp_path / "batches")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    monkeypatch.setattr(sweep_state, "QUEUE_DIR", tmp_path / "queues")
    repo_dir = tmp_path / "App"
    _init_git_repo(repo_dir, branch="main")
    try:
        save_queue("App", [Task(
            id="App:t1", repo="App", rule_id="sweep", finding_id="f1",
            severity="S3", summary="Small fix", evidence=(),
            status="pending", attempts=0,
        )])
        b = batch_mod.new_batch("App", ["App:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
        batch_mod.save(b)

        m1 = registry.parse_model("opencode/ctx-small")
        m2 = registry.parse_model("opencode/good-free")
        client = _AsyncFailClient(create_errors={
            "opencode/ctx-small": opencode_client.ServiceError(400, "context length exceeded"),
        })
        out = dispatch.start_entry(
            b.id, "App:t1", client, repo_dir,
            model=m1, model_tier="free", free_pool=(m1, m2), paid_fallback=None,
        )
        fresh = out.entries[0]
        assert fresh.status == "running"
        assert "opencode/ctx-small" in fresh.tried_free
    finally:
        runner.cleanup_worktree("App", repo_dir)


def test_dispatch_start_entry_enforces_max_free_failovers_and_falls_back_to_paid(tmp_path, monkeypatch):
    import runner
    monkeypatch.setattr(batch_mod, "BATCH_DIR", tmp_path / "batches")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    monkeypatch.setattr(sweep_state, "QUEUE_DIR", tmp_path / "queues")
    repo_dir = tmp_path / "App"
    _init_git_repo(repo_dir, branch="main")
    try:
        save_queue("App", [Task(
            id="App:t1", repo="App", rule_id="sweep", finding_id="f1",
            severity="S3", summary="Small fix", evidence=(),
            status="pending", attempts=0,
        )])
        b = batch_mod.new_batch("App", ["App:t1"], "2026-12-03T00:00:00Z", origin="autopilot")
        batch_mod.save(b)

        free_pool = tuple(registry.parse_model(f"opencode/free-{i}") for i in range(5))
        paid = registry.parse_model("paid/smart")
        client = _AsyncFailClient(create_errors={
            registry.format_model(m): opencode_client.ServiceError(429, "rate limit")
            for m in free_pool
        })
        out = dispatch.start_entry(
            b.id, "App:t1", client, repo_dir,
            model=free_pool[0], model_tier="free",
            free_pool=free_pool, paid_fallback=paid,
        )
        fresh = out.entries[0]
        assert fresh.status == "running"
        assert fresh.model == "paid/smart"
        assert fresh.model_tier == "paid"
        assert fresh.failover_count == model_pool.MAX_FREE_FAILOVERS
        assert len(fresh.tried_free) == model_pool.MAX_FREE_FAILOVERS
        assert len(client.created) == model_pool.MAX_FREE_FAILOVERS + 1
    finally:
        runner.cleanup_worktree("App", repo_dir)


def test_autopilot_tick_enforces_max_free_failovers_on_critique_start(tmp_path, monkeypatch):
    import appcontext
    import appstate
    import autopilot
    import harness
    import orchestrator
    from bundle import read_bundle

    monkeypatch.setattr(appstate, "FOREMAN_ROOT", tmp_path)
    monkeypatch.setattr(appstate, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(registry, "CONFIG_PATH", tmp_path / "foreman.json")
    monkeypatch.setattr(critique, "CRITIQUE_DIR", tmp_path / "critiques")
    monkeypatch.setattr(autopilot, "AUTOPILOT_STATE_PATH", tmp_path / "autopilot_state.json")
    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")

    app_dir = tmp_path / "Clock"
    app_dir.mkdir()
    free_models = [f"opencode/free-{i}" for i in range(5)]
    registry.CONFIG_PATH.write_text(json.dumps({
        "max_concurrent": 2,
        "model": "paid/smart",
        "free_pool": free_models,
        "free_pool_mode": "manual",
        "apps": {"Clock": {"path": str(app_dir), "package": "com.crowleysimon.clock"}},
        "autopilot": {"enabled": True, "hunt_enabled": False, "schedule_budget": False},
    }), encoding="utf-8")
    harness.build_sample(appstate.RUNS_DIR / "run-1", app="Clock")
    bnd = read_bundle(appstate.RUNS_DIR / "run-1")

    attempts = []

    def fake_crit_start(repo, path, rid, shots, routes, cli, model, perms,
                        *, model_tier="", origin="", tried_free=(), failover_count=0):
        key = registry.format_model(model)
        attempts.append((key, model_tier, tried_free, failover_count))
        if model_tier == "free":
            raise opencode_client.ServiceError(429, "rate limit")
        return critique.Critique(
            id="Clock-ok", repo=repo, session_id="s1", status="running",
            note="", question=None, started="2026-12-22T00:00:00Z", bundle=rid,
            model=key, model_tier=model_tier, origin=origin,
            tried_free=tried_free, failover_count=failover_count,
        )

    ctx = appcontext.AppContext()
    orch = orchestrator.Orchestrator(ctx)
    monkeypatch.setattr(orch, "current_ap_mode",
                        lambda _r, _c: ("full", "ok", autopilot.load_config(), None))
    monkeypatch.setattr(autopilot, "prune_due", lambda _st: False)
    monkeypatch.setattr(autopilot, "pick_critique_candidate",
                        lambda *a, **kw: ("Clock", "run-1", bnd))
    monkeypatch.setattr(critique, "start", fake_crit_start)

    done = orch.autopilot_tick(object())
    assert done == 1
    assert [a[1] for a in attempts] == ["free"] * model_pool.MAX_FREE_FAILOVERS + ["paid"]
    assert attempts[-1][0] == "paid/smart"
    assert attempts[-1][3] == model_pool.MAX_FREE_FAILOVERS
