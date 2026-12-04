"""Tests for OpenCode Go usage limits client, quota pacing, and autopilot integration."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import opencode_client
from tests.fake_opencode import FakeOpenCode, PASSWORD


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _go(now: datetime, *, rolling=0, weekly=10, monthly=20,
        rolling_h=3.0, weekly_d=5.0, monthly_d=20.0,
        rolling_lim=False, weekly_lim=False, monthly_lim=False) -> dict:
    return {
        "rolling": {"percent": rolling, "limited": rolling_lim,
                    "resetsAt": _ms(now + timedelta(hours=rolling_h))},
        "weekly": {"percent": weekly, "limited": weekly_lim,
                   "resetsAt": _ms(now + timedelta(days=weekly_d))},
        "monthly": {"percent": monthly, "limited": monthly_lim,
                    "resetsAt": _ms(now + timedelta(days=monthly_d))},
    }


def test_client_usage_limits_returns_go_windows():
    fake = FakeOpenCode()
    url = fake.start()
    try:
        c = opencode_client.Client(opencode_client.ServiceInfo(url=url, password=PASSWORD))
        data = c.usage_limits()
        assert isinstance(data, dict)
        assert set(data["go"].keys()) == {"rolling", "weekly", "monthly"}
        assert data["go"]["monthly"]["percent"] == 20
    finally:
        fake.stop()


def test_client_usage_limits_returns_none_on_404():
    fake = FakeOpenCode()
    fake.state.usage_limits = None
    url = fake.start()
    try:
        c = opencode_client.Client(opencode_client.ServiceInfo(url=url, password=PASSWORD))
        assert c.usage_limits() is None
    finally:
        fake.stop()


def test_monthly_dynamic_reserve_and_daily_pace_worked_example():
    import quota

    now = datetime(2026, 12, 3, 8, 30, tzinfo=timezone(timedelta(hours=10)))
    go = _go(now, rolling=0, weekly=20, monthly=47, rolling_h=1.9, weekly_d=4.06, monthly_d=20.5)
    state = {
        "day": "2026-12-03",
        "monthly_start_pct": 47,
        "monthly_resets_at": go["monthly"]["resetsAt"],
        "weekly_start_pct": 20,
        "weekly_resets_at": go["weekly"]["resetsAt"],
    }
    ev = quota.evaluate(go, state, user_reserve_pct=40.0, now=now)
    assert ev.available is True
    assert ev.paid_allowed is True
    assert ev.monthly["reserve_pct"] == pytest.approx(27.33, abs=0.1)
    assert ev.monthly["daily_allowance_pct"] == pytest.approx(1.25, abs=0.05)
    assert ev.monthly["today_ceiling_pct"] == pytest.approx(48.25, abs=0.05)
    assert ev.monthly["blocked"] is False


def test_monthly_blocks_when_daily_pace_crossed():
    import quota

    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=10)))
    go = _go(now, rolling=10, weekly=22, monthly=49, weekly_d=4.06, monthly_d=20.5)
    state = {
        "day": "2026-12-03",
        "monthly_start_pct": 47,
        "monthly_resets_at": go["monthly"]["resetsAt"],
        "weekly_start_pct": 20,
        "weekly_resets_at": go["weekly"]["resetsAt"],
    }
    ev = quota.evaluate(go, state, user_reserve_pct=40.0, now=now)
    assert ev.available is True
    assert ev.paid_allowed is False
    assert ev.monthly["blocked"] is True
    assert "monthly" in ev.reason.lower()


def test_end_of_month_reserve_tapers_near_zero():
    import quota

    now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone(timedelta(hours=10)))
    go = _go(now, rolling=0, weekly=10, monthly=70, weekly_d=5.0, monthly_d=1.0)
    state = {
        "day": "2026-12-22",
        "monthly_start_pct": 70,
        "monthly_resets_at": go["monthly"]["resetsAt"],
        "weekly_start_pct": 10,
        "weekly_resets_at": go["weekly"]["resetsAt"],
    }
    ev = quota.evaluate(go, state, user_reserve_pct=40.0, now=now)
    assert ev.paid_allowed is True
    assert ev.monthly["reserve_pct"] == pytest.approx(1.33, abs=0.1)
    assert ev.monthly["daily_allowance_pct"] == pytest.approx(28.67, abs=0.1)


def test_rolling_uses_flat_headroom_not_tapered():
    import quota

    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=10)))
    go = _go(now, rolling=60, weekly=10, monthly=10, rolling_h=0.5, weekly_d=5.0, monthly_d=20.0)
    state = {
        "day": "2026-12-03",
        "monthly_start_pct": 10,
        "monthly_resets_at": go["monthly"]["resetsAt"],
        "weekly_start_pct": 10,
        "weekly_resets_at": go["weekly"]["resetsAt"],
    }
    ev = quota.evaluate(go, state, user_reserve_pct=40.0, now=now)
    assert ev.paid_allowed is False
    assert ev.rolling["blocked"] is True
    assert ev.rolling["reserve_pct"] == pytest.approx(40.0)


def test_weekly_pace_blocks_even_when_monthly_has_room():
    import quota

    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=10)))
    go = _go(now, rolling=5, weekly=60, monthly=20, weekly_d=5.0, monthly_d=20.0)
    state = {
        "day": "2026-12-03",
        "monthly_start_pct": 20,
        "monthly_resets_at": go["monthly"]["resetsAt"],
        "weekly_start_pct": 50,
        "weekly_resets_at": go["weekly"]["resetsAt"],
    }
    ev = quota.evaluate(go, state, user_reserve_pct=40.0, now=now)
    assert ev.paid_allowed is False
    assert ev.weekly["blocked"] is True
    assert ev.monthly["blocked"] is False


def test_baseline_resets_on_midday_cycle_rollover_and_percent_drop(tmp_path, monkeypatch):
    import quota

    monkeypatch.setattr(quota, "STATE_PATH", tmp_path / "quota_state.json")
    quota.invalidate_cache()
    now = datetime(2026, 12, 3, 14, 0, tzinfo=timezone(timedelta(hours=10)))
    old_go = _go(now, rolling=0, weekly=10, monthly=80, weekly_d=5.0, monthly_d=0.5)
    new_go = _go(now, rolling=0, weekly=10, monthly=2, weekly_d=5.0, monthly_d=29.5)

    class StubClient:
        def __init__(self, payload):
            self.payload = payload

        def usage_limits(self):
            return {"go": self.payload}

    ev1 = quota.current_evaluation(StubClient(old_go), user_reserve_pct=40.0, force=True, now=now)
    assert ev1.monthly["start_pct"] == 80
    ev2 = quota.current_evaluation(StubClient(new_go), user_reserve_pct=40.0, force=True, now=now)
    assert ev2.monthly["start_pct"] == 2
    assert ev2.paid_allowed is True


def test_unavailable_limits_fails_safe(tmp_path, monkeypatch):
    import quota

    monkeypatch.setattr(quota, "STATE_PATH", tmp_path / "quota_state.json")
    quota.invalidate_cache()
    ev_none = quota.current_evaluation(None, user_reserve_pct=40.0, force=True)
    assert ev_none.available is False
    assert ev_none.paid_allowed is False
    assert "unavailable" in ev_none.reason.lower()

    class EmptyClient:
        def usage_limits(self):
            return {}

    ev_empty = quota.current_evaluation(EmptyClient(), user_reserve_pct=40.0, force=True)
    assert ev_empty.available is False
    assert ev_empty.paid_allowed is False

    class BoomClient:
        def usage_limits(self):
            raise opencode_client.ServiceUnavailable("down")

    ev_boom = quota.current_evaluation(BoomClient(), user_reserve_pct=40.0, force=True)
    assert ev_boom.available is False
    assert ev_boom.paid_allowed is False


def test_cache_ttl_and_invalidation(tmp_path, monkeypatch):
    import quota

    monkeypatch.setattr(quota, "STATE_PATH", tmp_path / "quota_state.json")
    quota.invalidate_cache()
    now = datetime(2026, 12, 3, 14, 0, tzinfo=timezone(timedelta(hours=10)))
    calls = {"n": 0}

    class CountingClient:
        def usage_limits(self):
            calls["n"] += 1
            return {"go": _go(now, rolling=0, weekly=10, monthly=20)}

    c = CountingClient()
    quota.current_evaluation(c, user_reserve_pct=40.0, now=now)
    quota.current_evaluation(c, user_reserve_pct=40.0, now=now)
    assert calls["n"] == 1
    quota.invalidate_cache()
    quota.current_evaluation(c, user_reserve_pct=40.0, now=now)
    assert calls["n"] == 2


def test_autopilot_config_ignores_legacy_daily_caps(tmp_path):
    import json
    import autopilot

    cfg_path = tmp_path / "foreman.json"
    cfg_path.write_text(json.dumps({
        "autopilot": {
            "enabled": True,
            "daily_task_cap": 10,
            "daily_session_cap": 25,
            "daily_cost_cap_usd": 3.0,
            "daily_free_session_cap": 40,
        }
    }), encoding="utf-8")
    cfg = autopilot.load_config(cfg_path)
    assert cfg.enabled is True
    assert cfg.user_reserve_pct == 40.0
    assert cfg.off_peak_only is False
    assert not hasattr(cfg, "daily_task_cap")

    with pytest.raises(ValueError):
        autopilot.update_config({"user_reserve_pct": 99.0}, cfg_path)
    with pytest.raises(ValueError):
        autopilot.update_config({"user_reserve_pct": -1.0}, cfg_path)


def test_shift_mode_drops_to_free_only_when_go_quota_blocked(tmp_path, monkeypatch):
    import autopilot
    import model_pool
    import quota
    import registry

    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=10)))
    go_blocked = quota.evaluate(
        _go(now, rolling=65, weekly=10, monthly=20),
        {"day": "2026-12-03", "monthly_start_pct": 20, "weekly_start_pct": 10},
        user_reserve_pct=40.0,
        now=now,
    )
    cfg = autopilot.AutopilotConfig(enabled=True, off_peak_only=False, user_reserve_pct=40.0)
    reg_with_free = registry.Registry(
        apps={},
        model=registry.parse_model("opencode-go/deepseek-v4.1-flash"),
        free_pool=(registry.parse_model("opencode/big-pickle"),),
    )
    mode, reason = autopilot.shift_mode(cfg, reg_with_free, now=now, free_gb=50.0, quota_eval=go_blocked)
    assert mode == "free_only"
    assert "free-only" in reason

    reg_no_free = registry.Registry(
        apps={},
        model=registry.parse_model("opencode-go/deepseek-v4.1-flash"),
        free_pool=(),
    )
    mode2, _ = autopilot.shift_mode(cfg, reg_no_free, now=now, free_gb=50.0, quota_eval=go_blocked)
    assert mode2 == "paused"


def test_shift_mode_skips_go_gating_for_non_go_provider(tmp_path, monkeypatch):
    import autopilot
    import model_pool
    import quota
    import registry

    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=10)))
    go_blocked = quota.evaluate(None, None, user_reserve_pct=40.0, now=now, error="down")
    cfg = autopilot.AutopilotConfig(enabled=True, off_peak_only=False)
    reg_ds = registry.Registry(
        apps={},
        model=registry.parse_model("deepseek/deepseek-flash"),
        free_pool=(),
    )
    assert autopilot.uses_opencode_go(reg_ds) is False
    mode, reason = autopilot.shift_mode(cfg, reg_ds, now=now, free_gb=50.0, quota_eval=go_blocked)
    assert mode == "full"
    assert reason == "active"


def test_shift_mode_fails_safe_when_quota_unavailable_on_go(tmp_path, monkeypatch):
    import autopilot
    import model_pool
    import quota
    import registry

    monkeypatch.setattr(model_pool, "STATE_PATH", tmp_path / "mp.json")
    monkeypatch.setattr(quota, "STATE_PATH", tmp_path / "q.json")
    quota.invalidate_cache()
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone(timedelta(hours=10)))
    cfg = autopilot.AutopilotConfig(enabled=True, off_peak_only=False)
    reg_go = registry.Registry(
        apps={},
        model=registry.parse_model("opencode-go/deepseek-v4.1-flash"),
        free_pool=(registry.parse_model("opencode/big-pickle"),),
    )
    mode, reason = autopilot.shift_mode(cfg, reg_go, now=now, free_gb=50.0, client=None)
    assert mode == "free_only"
    assert "unavailable" in reason.lower()


def test_proposal_approved_by_and_budget_select_pending_without_fake_cost(tmp_path, monkeypatch):
    import json
    import budget
    import proposals
    import registry

    monkeypatch.setattr(proposals, "PROPOSALS_DIR", tmp_path / "proposals")
    proposals.PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    # Legacy proposal JSON without approved_by loads cleanly
    (proposals.PROPOSALS_DIR / "App.json").write_text(json.dumps([
        {
            "id": "App:proposal:1", "repo": "App", "title": "Fix thing",
            "argument": "because", "refs": [{"run_id": "r1", "shot": "0001.png"}],
            "source": "propagation", "priority": "S2", "status": "open",
            "benefit_tier": "high", "effort": "S", "confidence": "high",
        }
    ]), encoding="utf-8")
    loaded = proposals.load("App")
    assert len(loaded) == 1
    assert loaded[0].approved_by == ""

    # budget.select_pending ignores fake $0.10 cost cap (cost_cap_usd=0.01 still selects)
    reg = registry.Registry(apps={"App": registry.App(name="App", path=tmp_path / "App")})
    bcfg = budget.BudgetConfig(proposal_cap=5, cost_cap_usd=0.01, device_minutes_cap=1)
    chosen = budget.select_pending(reg, bcfg)
    assert len(chosen) == 1


def test_pick_critique_candidate_skips_queued_and_allows_retry_after_failed(tmp_path, monkeypatch):
    import autopilot
    import critique
    import registry

    monkeypatch.setattr(critique, "CRITIQUE_DIR", tmp_path / "critiques")
    critique.CRITIQUE_DIR.mkdir(parents=True, exist_ok=True)
    reg = registry.Registry(
        apps={"App": registry.App(name="App", path=tmp_path / "App", package="com.test.app")}
    )
    latest_fn = lambda repo: ("run-1", object())

    # Queued critique -> skipped
    critique.save(critique.Critique(
        id="App-1", repo="App", session_id="", status="queued",
        note="retrying", question=None, started="2026-12-03T00:00:00Z", bundle="run-1",
    ))
    assert autopilot.pick_critique_candidate(reg, set(), {}, latest_bundle_fn=latest_fn) is None

    # Failed critique (1st failure, no last_critiqued_bundle latch) -> allowed to retry
    critique.save(critique.Critique(
        id="App-1", repo="App", session_id="s1", status="failed",
        note="boom", question=None, started="2026-12-03T00:00:00Z", bundle="run-1",
    ))
    cand = autopilot.pick_critique_candidate(reg, set(), {}, latest_bundle_fn=latest_fn)
    assert cand is not None and cand[0] == "App"
