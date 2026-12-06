# Free-Model Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn the free-model pool from a quota-saving trial into a reliable first attempt by escalating proof failures to paid, ranking models by observed success, making free dispatch opt-in, and fixing tier/cache telemetry.

**Architecture:** Four independent, test-first changes. `model_pool` gains an outcome store and uses it to rank `pick_free`; `dispatch` requeues a terminally-failing free task once with `failover_count=MAX_FREE_FAILOVERS` so `_start_next` forces the paid model; `registry` gains `free_dispatch` (default off) and `select_dispatch_model` honours it; `usage` normalises cache share and infers `model_tier` when a caller omits it.

**Tech Stack:** Python 3.12+ standard library, `unittest`/`pytest` (run with `/usr/bin/python3 -m pytest`).

**Spec:** The Dec 3–6 free-model analysis in this session (usage/batches/landings/logs); no separate spec file.

## Global Constraints

- Standard library only; no new runtime dependency.
- Telemetry writes must never raise into the stage they observe (`usage` best-effort contract).
- Batch records written by older revisions must still load (new values only through existing `Entry` fields).
- Free models must never review or land their own work; `PAID_REVIEW_ROLES` stays unchanged.
- Default configuration must be safe: free dispatch off unless `free_dispatch` is explicitly true.

## Review Focus

- A free proof that fails on the final attempt must requeue, not block, and must not loop forever on the same free model.
- A model with no history must still be picked round-robin (existing behaviour and tests).
- All-chronic pool must read as exhausted so `free_only` waits for paid rather than spinning.
- `free_dispatch=false` must still allow critique/summary free routing.
- Cache share must be a fraction of total prompt tokens (0–1), never > 1.

---

### Task 1: Success-weighted free pool

**Files:**
- Modify: `model_pool.py` (`_load_state`, `_save_state`, `pick_free`, `has_available_free`, `pool_status`, `clear_cooldown`, new `record_outcome`)
- Test: `tests/test_model_pool.py`

**Interfaces:**
- Produces: `record_outcome(model_ref: dict | str, ok: bool) -> None`; state key `stats: {key: {"ok": int, "fail": int}}`.
- Produces: `_model_score(st: dict, key: str) -> float` (unknown 0.5; `ok=0, total>=2` → -1.0).

- [ ] Step 1: Write tests for ranking, chronic exclusion, and persistence.
- [ ] Step 2: Run them; expect failures.
- [ ] Step 3: Implement state storage + scoring + `pick_free` ranking.
- [ ] Step 4: Run `tests/test_model_pool.py`; expect pass.
- [ ] Step 5: Commit.

### Task 2: Escalate a failed free proof to paid before blocking

**Files:**
- Modify: `dispatch.py` (`_prove_locked`, `_retry_or_block_plan`, add `_escalate_or_block` helper)
- Test: `tests/test_dispatch.py`

**Interfaces:**
- Consumes: `model_pool.record_outcome`, `model_pool.MAX_FREE_FAILOVERS`.
- Produces: terminal free proof failure → entry `status="queued"`, `session_id=""`, `failover_count=MAX_FREE_FAILOVERS`, `attempts=0`, queue task left `pending`; paid/unknown tier still blocks.

- [ ] Step 1: Write the failing test (free entry, vacuous proof, 3 attempts → requeued not blocked).
- [ ] Step 2: Run it; expect failure.
- [ ] Step 3: Implement `_escalate_or_block` and call it from both terminal paths.
- [ ] Step 4: Run `tests/test_dispatch.py`; expect pass.
- [ ] Step 5: Commit.

### Task 3: Free dispatch is opt-in

**Files:**
- Modify: `registry.py` (`Registry.free_dispatch`, load parsing), `model_pool.py` (`select_dispatch_model`), `autopilot.py` (`pick_small_bug_task`), `foreman.json.example`
- Test: `tests/test_model_pool.py`, `tests/test_autopilot.py`

**Interfaces:**
- Produces: `Registry.free_dispatch: bool = False`.
- Produces: `select_dispatch_model` returns paid unless `free_dispatch` is true; in `free_only` with it off, returns `(None, "exhausted")`.

- [ ] Step 1: Write tests for registry parsing and dispatch gating.
- [ ] Step 2: Run them; expect failures.
- [ ] Step 3: Implement.
- [ ] Step 4: Run the two test files; expect pass.
- [ ] Step 5: Commit.

### Task 4: Telemetry — normalise cache share, infer tier

**Files:**
- Modify: `usage.py` (`_finish`, `record`, `record_api`)
- Test: `tests/test_usage.py`

**Interfaces:**
- Produces: `cache_share = cache_read / (input + cache_read)` (0 when denominator 0).
- Produces: `record(... model_tier="")` infers `"free"` when the model is in the effective free pool, else `"paid"`; inference failures leave it `""`.

- [ ] Step 1: Update the cache-share expectation and add tier-inference tests.
- [ ] Step 2: Run them; expect failures.
- [ ] Step 3: Implement.
- [ ] Step 4: Run `tests/test_usage.py`; expect pass.
- [ ] Step 5: Commit.

### Final verification

- [ ] Run the full suite with `/usr/bin/python3 -m pytest -q`.
- [ ] Report outcomes and any pre-existing failures by name.
