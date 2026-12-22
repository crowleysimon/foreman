"""Status, models, autopilot, budget, usage, factory and device routes."""
from __future__ import annotations

import dataclasses
import subprocess
import threading
from urllib.parse import parse_qs, urlparse

import autopilot
import budget
import factory
import install
import model_pool
import plans
import pricing
import registry
import usage
from appcontext import AppContext, dispatch_route
from device import Refusal as DeviceRefusal


def _srv():
    import server
    return server


def _get_status(req, ctx: AppContext):
    srv = _srv()
    states = ctx.batch_index.status_counts()
    service_up = ctx.service_up_fn() if ctx.service_up_fn else srv._service_up()
    web = ctx.web_url_fn() if ctx.web_url_fn else srv.web_url()
    return req._json(200, {
        "opencode": "up" if service_up else "down",
        "web": web,
        "max_concurrent": ctx.registry_fn().max_concurrent,
        # A live batch-repo count, deliberately not the `states` entry sum above:
        # a queued-only batch is waiting (not running), while parked/proving
        # entries still own a session and count here.
        "running": len(req.orch.live_batch_repos()),
        "parked": states.get("parked", 0),
        "states": states,
    })


def _get_models(req, ctx: AppContext):
    import opencode_client
    srv = _srv()
    reg = ctx.registry_fn()
    current = registry.format_model(reg.model)
    reviewer_current = registry.format_model(reg.reviewer_model)
    classifier_current = registry.format_model(reg.classifier_model)
    try:
        models = ctx.client_fn().models()
    except (opencode_client.ServiceUnavailable,
            opencode_client.ServiceError, OSError, ValueError) as exc:
        eff = model_pool.effective_free_pool(reg)
        disc = model_pool.cached_discovered_pool()
        status_pool = disc if (reg.free_pool_mode == "auto" and disc) else eff
        return req._json(200, {
            "current": current,
            "reviewer_current": reviewer_current,
            "classifier_current": classifier_current,
            "free_pool": [registry.format_model(m) for m in eff],
            "free_pool_mode": reg.free_pool_mode,
            "free_pool_providers": list(reg.free_pool_providers),
            "free_pool_exclude": list(reg.free_pool_exclude),
            "free_pool_discovered": [registry.format_model(m) for m in disc],
            "free_pool_status": model_pool.pool_status(status_pool),
            "providers": [],
            "error": f"OpenCode model list unavailable: {exc}",
        })
    if reg.free_pool_mode == "auto":
        model_pool.sync_discovered_pool(models, providers=reg.free_pool_providers)
    eff = model_pool.effective_free_pool(reg)
    disc = model_pool.cached_discovered_pool()
    status_pool = disc if (reg.free_pool_mode == "auto" and disc) else eff
    return req._json(200, {
        "current": current,
        "reviewer_current": reviewer_current,
        "classifier_current": classifier_current,
        "free_pool": [registry.format_model(m) for m in eff],
        "free_pool_mode": reg.free_pool_mode,
        "free_pool_providers": list(reg.free_pool_providers),
        "free_pool_exclude": list(reg.free_pool_exclude),
        "free_pool_discovered": [registry.format_model(m) for m in disc],
        "free_pool_status": model_pool.pool_status(status_pool),
        "providers": srv._model_catalog(models),
        "error": "",
    })


def _get_overview(req, ctx: AppContext):
    return req._json(200, _srv()._overview_payload(ctx=ctx, orch=req.orch))


def _get_metrics(req, _ctx: AppContext):
    import metrics as metrics_mod
    qs = parse_qs(urlparse(req.path).query)
    raw_days = (qs.get("days") or ["30"])[0]
    try:
        days = max(0, int(raw_days))
    except ValueError:
        days = 30
    return req._json(200, metrics_mod.compute(days=days))


def _get_budget(req, _ctx: AppContext):
    return req._json(200, {
        "config": dataclasses.asdict(budget.load_config()),
        "running": budget.is_running(),
        "runs": budget.list_runs(),
    })


def _get_autopilot(req, ctx: AppContext):
    try:
        return req._json(200, _srv()._autopilot_payload(ctx=ctx))
    except (OSError, ValueError) as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")


def _get_factory(req, ctx: AppContext):
    reg = ctx.registry_fn()
    return req._json(200, {
        "unregistered": factory.discover_unregistered(reg),
        "jobs": [dataclasses.asdict(j) for j in factory.list_jobs()[:20]],
    })


def _get_digests(req, _ctx: AppContext):
    return req._json(200, {"digests": budget.list_runs()})


def _get_usage(req, _ctx: AppContext):
    qs = parse_qs(urlparse(req.path).query)
    try:
        days = int(qs.get("days", ["30"])[0])
    except (TypeError, ValueError):
        days = 30
    prices, catalog = pricing.reference_catalog()
    rep = usage.report(max(0, min(days, 3650)), prices=prices)
    rep["price_catalog"] = catalog
    return req._json(200, rep)


def _post_budget(req, _ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    cfg = budget.load_config()
    fields = {}
    for k in ("period", "proposal_cap", "cost_cap_usd",
              "device_minutes_cap", "auto_approve_threshold",
              "run_day", "run_hour_utc"):
        if k in payload:
            fields[k] = payload[k]
    if fields:
        cfg = dataclasses.replace(cfg, **fields)
        budget.save_config(cfg)
    return req._json(200, {"config": dataclasses.asdict(cfg)})


def _post_budget_run(req, ctx: AppContext):
    guard = lambda: req.orch.probes_active() > 0
    try:
        run = budget.run_once(ctx.registry_fn(), guard=guard)
    except ValueError as exc:
        return req._send(409, str(exc).encode("utf-8"), "text/plain")
    return req._json(202, {"run": run})


def _post_autopilot(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    with ctx.model_lock:
        try:
            autopilot.update_config(payload)
        except (OSError, ValueError) as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, _srv()._autopilot_payload(ctx=ctx))


def _post_models(req, ctx: AppContext):
    srv = _srv()
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    has_model = "model" in payload
    has_reviewer = "reviewer_model" in payload
    has_classifier = "classifier_model" in payload
    has_free_pool = "free_pool" in payload
    has_fp_mode = "free_pool_mode" in payload
    has_fp_exclude = "free_pool_exclude" in payload
    has_fp_providers = "free_pool_providers" in payload
    has_clear_cd = "clear_cooldowns" in payload
    if not any((has_model, has_reviewer, has_classifier, has_free_pool,
                has_fp_mode, has_fp_exclude, has_fp_providers, has_clear_cd)):
        return req._send(
            400,
            b"model, reviewer_model, classifier_model, free_pool, or free_pool settings required",
            "text/plain",
        )

    to_validate: list[tuple[str, dict]] = []
    model_val = ""
    reviewer_val: str | None = None
    classifier_val: str | None = None
    free_pool_vals: list[str] = []
    try:
        if has_model:
            m_ref = registry.parse_model(payload.get("model"))
            model_val = registry.format_model(m_ref)
            to_validate.append((model_val, m_ref))
        if has_reviewer:
            raw_rev = payload.get("reviewer_model")
            if raw_rev is None or (isinstance(raw_rev, str) and not raw_rev.strip()):
                reviewer_val = ""
            else:
                r_ref = registry.parse_model(raw_rev)
                reviewer_val = registry.format_model(r_ref)
                to_validate.append((reviewer_val, r_ref))
        if has_classifier:
            raw_clf = payload.get("classifier_model")
            if raw_clf is None or (isinstance(raw_clf, str) and not raw_clf.strip()):
                classifier_val = ""
            else:
                c_ref = registry.parse_model(raw_clf)
                classifier_val = registry.format_model(c_ref)
                to_validate.append((classifier_val, c_ref))
        if has_free_pool:
            raw_pool = payload.get("free_pool")
            if raw_pool is None:
                free_pool_vals = []
            elif isinstance(raw_pool, list):
                for item in raw_pool:
                    f_ref = registry.parse_model(item)
                    f_val = registry.format_model(f_ref)
                    free_pool_vals.append(f_val)
                    to_validate.append((f_val, f_ref))
            else:
                raise ValueError("free_pool must be a list of model strings")
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")

    if to_validate:
        import opencode_client
        try:
            models = ctx.client_fn().models()
        except (opencode_client.ServiceUnavailable,
                opencode_client.ServiceError, OSError, ValueError) as exc:
            return req._send(
                503,
                f"OpenCode model list unavailable: {exc}".encode("utf-8"),
                "text/plain",
            )
        for value, ref in to_validate:
            row = srv._model_row(models, ref)
            if row is None:
                return req._send(400, f"unknown model: {value}".encode(), "text/plain")
            if (row.get("status") not in (None, "active")
                    or row.get("enabled") is False):
                return req._send(400, f"model is not active: {value}".encode(), "text/plain")
            if not (row.get("capabilities") or {}).get("tools"):
                return req._send(400, f"model cannot use tools: {value}".encode(), "text/plain")
            variant = str(ref.get("variant") or "")
            if variant and variant not in srv._model_variants(row):
                base = value.partition("#")[0]
                return req._send(
                    400, f"unknown variant {variant!r} for {base}".encode(), "text/plain"
                )
    with ctx.model_lock:
        try:
            if has_model:
                registry.save_model(model_val)
            if has_reviewer:
                registry.save_reviewer_model(reviewer_val)
            if has_classifier:
                registry.save_classifier_model(classifier_val)
            if has_free_pool:
                registry.save_free_pool(free_pool_vals)
            if has_fp_mode or has_fp_providers or has_fp_exclude:
                registry.save_free_pool_settings(
                    mode=payload.get("free_pool_mode") if has_fp_mode else None,
                    providers=payload.get("free_pool_providers") if has_fp_providers else None,
                    exclude=payload.get("free_pool_exclude") if has_fp_exclude else None,
                )
            if has_clear_cd:
                val_cd = payload.get("clear_cooldowns")
                if val_cd is True:
                    model_pool.clear_cooldown(None)
                elif isinstance(val_cd, str) and val_cd.strip():
                    model_pool.clear_cooldown(val_cd.strip())
            fresh = ctx.registry_fn()
            if (has_fp_mode or has_fp_providers) and fresh.free_pool_mode == "auto":
                try:
                    c_sync = ctx.safe_client_fn()
                    if c_sync is not None:
                        model_pool.sync_discovered_pool(
                            c_sync.models(), providers=fresh.free_pool_providers,
                        )
                except Exception:  # noqa: BLE001
                    pass
        except (OSError, ValueError) as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
    eff = model_pool.effective_free_pool(fresh)
    disc = model_pool.cached_discovered_pool()
    status_pool = disc if (fresh.free_pool_mode == "auto" and disc) else eff
    return req._json(200, {
        "model": registry.format_model(fresh.model),
        "reviewer_model": registry.format_model(fresh.reviewer_model),
        "classifier_model": registry.format_model(fresh.classifier_model),
        "free_pool": [registry.format_model(m) for m in eff],
        "free_pool_mode": fresh.free_pool_mode,
        "free_pool_providers": list(fresh.free_pool_providers),
        "free_pool_exclude": list(fresh.free_pool_exclude),
        "free_pool_discovered": [registry.format_model(m) for m in disc],
        "free_pool_status": model_pool.pool_status(status_pool),
    })


def _post_done_working(req, ctx: AppContext):
    srv = _srv()
    device_for = ctx.device_for_fn or srv.device_for
    reg = ctx.registry_fn()
    with ctx.device_lock:
        if ctx.install_job["id"]:
            return req._send(409, b"done working is already running", "text/plain")
        # Lock order: always device_lock then probe_lock; probes/start never
        # takes device_lock, so the two cannot deadlock.
        with ctx.probe_lock:
            for p in ctx.probes_or_warn():
                if p.status in ("running", "parked"):
                    return req._send(
                        409,
                        f"{p.app}: a probe is {p.status}; nothing was started".encode(),
                        "text/plain",
                    )
            for name in reg.names():
                try:
                    device_for(name)
                except (DeviceRefusal, OSError, ValueError) as exc:
                    return req._send(409, f"no device: {exc}".encode(), "text/plain")
            job = install.new_job(total=2 * len(reg.names()))
            ctx.install_job["id"] = job.id
            apps = [reg.apps[n] for n in reg.names()]
            threading.Thread(
                target=srv._done_working_bg, args=(job, apps, ctx, req.orch), daemon=True
            ).start()
    return req._json(202, {"job": job.id})


def _post_factory_bootstrap(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    name = str(payload.get("name") or "").strip()
    serial = str(payload.get("serial") or "").strip()
    try:
        with ctx.model_lock:
            res = factory.bootstrap_app(name, serial=serial)
        plans.invalidate_cache()
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    except (subprocess.CalledProcessError, OSError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, res)


def _post_factory_plan(req, ctx: AppContext):
    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo") or "").strip()
    prompt = str(payload.get("prompt") or "").strip()
    queue_tasks = bool(payload.get("queue_tasks", True))
    reg = ctx.registry_fn()
    if repo not in reg.names():
        return req._send(400, b"unknown repo", "text/plain")
    if not prompt:
        return req._send(400, b"prompt is required", "text/plain")
    if not ensure_service():
        return req._send(503, b"OpenCode service unavailable", "text/plain")
    job = factory.plan_feature(
        repo, reg.path(repo), prompt, ctx.client_fn(), reg.model,
        queue_tasks=queue_tasks,
    )
    plans.invalidate_cache()
    return req._json(200, {"job": dataclasses.asdict(job)})


GET_EXACT = {
    "/api/status": _get_status,
    "/api/models": _get_models,
    "/api/overview": _get_overview,
    "/api/metrics": _get_metrics,
    "/api/budget": _get_budget,
    "/api/autopilot": _get_autopilot,
    "/api/factory": _get_factory,
    "/api/digests": _get_digests,
    "/api/usage": _get_usage,
}
GET_PATTERNS = ()

POST_EXACT = {
    "/api/budget": _post_budget,
    "/api/budget/run": _post_budget_run,
    "/api/autopilot": _post_autopilot,
    "/api/models": _post_models,
    "/api/device/done-working": _post_done_working,
    "/api/factory/bootstrap": _post_factory_bootstrap,
    "/api/factory/plan": _post_factory_plan,
}
POST_PATTERNS = ()


def handle_get(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, GET_EXACT, GET_PATTERNS)


def handle_post(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, POST_EXACT, POST_PATTERNS)
