"""Status, models, autopilot, budget, usage, factory and device routes."""
from __future__ import annotations


def handle_get(req, api, path):
    if path == "/api/status":
        states: dict[str, int] = {}
        for bid in api.batch_mod.list_batches():
            try:
                b = api.batch_mod.load(bid)
            except ValueError:
                continue
            for e in b.entries:
                states[e.status] = states.get(e.status, 0) + 1
        return req._json(200, {
            "opencode": "up" if api._service_up() else "down", "web": api.web_url(),
            "max_concurrent": api._registry().max_concurrent,
            # A live batch-repo count, deliberately not the `states`
            # entry sum above: a queued-only batch is waiting (not
            # running), while parked/proving entries still own a session
            # and count here.
            "running": len(api._live_batch_repos()),
            "parked": states.get("parked", 0), "states": states,
        })
    if path == "/api/models":
        import opencode_client
        reg = api._registry()
        current = api.registry.format_model(reg.model)
        reviewer_current = api.registry.format_model(reg.reviewer_model)
        classifier_current = api.registry.format_model(reg.classifier_model)
        try:
            models = api.client().models()
        except (opencode_client.ServiceUnavailable,
                opencode_client.ServiceError, OSError, ValueError) as exc:
            eff = api.model_pool.effective_free_pool(reg)
            disc = api.model_pool.cached_discovered_pool()
            status_pool = disc if (reg.free_pool_mode == "auto" and disc) else eff
            return req._json(200, {
                "current": current,
                "reviewer_current": reviewer_current,
                "classifier_current": classifier_current,
                "free_pool": [api.registry.format_model(m) for m in eff],
                "free_pool_mode": reg.free_pool_mode,
                "free_pool_providers": list(reg.free_pool_providers),
                "free_pool_exclude": list(reg.free_pool_exclude),
                "free_pool_discovered": [api.registry.format_model(m) for m in disc],
                "free_pool_status": api.model_pool.pool_status(status_pool),
                "providers": [],
                "error": f"OpenCode model list unavailable: {exc}",
            })
        if reg.free_pool_mode == "auto":
            api.model_pool.sync_discovered_pool(models, providers=reg.free_pool_providers)
        eff = api.model_pool.effective_free_pool(reg)
        disc = api.model_pool.cached_discovered_pool()
        status_pool = disc if (reg.free_pool_mode == "auto" and disc) else eff
        return req._json(200, {"current": current,
                                "reviewer_current": reviewer_current,
                                "classifier_current": classifier_current,
                                "free_pool": [api.registry.format_model(m) for m in eff],
                                "free_pool_mode": reg.free_pool_mode,
                                "free_pool_providers": list(reg.free_pool_providers),
                                "free_pool_exclude": list(reg.free_pool_exclude),
                                "free_pool_discovered": [api.registry.format_model(m) for m in disc],
                                "free_pool_status": api.model_pool.pool_status(status_pool),
                                "providers": api._model_catalog(models),
                                "error": ""})
    if path == "/api/overview":
        return req._json(200, api._overview_payload())
    if path == "/api/metrics":
        import metrics as metrics_mod
        qs = api.parse_qs(api.urlparse(req.path).query)
        raw_days = (qs.get("days") or ["30"])[0]
        try:
            days = max(0, int(raw_days))
        except ValueError:
            days = 30
        return req._json(200, metrics_mod.compute(days=days))
    if path == "/api/budget":
        return req._json(200, {"config": api.dataclasses.asdict(api.budget.load_config()),
                                "running": api.budget.is_running(),
                                "runs": api.budget.list_runs()})
    if path == "/api/autopilot":
        try:
            return req._json(200, api._autopilot_payload())
        except (OSError, ValueError) as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
    if path == "/api/factory":
        reg = api._registry()
        return req._json(200, {
            "unregistered": api.factory.discover_unregistered(reg),
            "jobs": [api.dataclasses.asdict(j) for j in api.factory.list_jobs()[:20]],
        })
    if path == "/api/digests":
        return req._json(200, {"digests": api.budget.list_runs()})
    if path == "/api/usage":
        qs = api.parse_qs(api.urlparse(req.path).query)
        try:
            days = int(qs.get("days", ["30"])[0])
        except (TypeError, ValueError):
            days = 30
        prices, catalog = api.pricing.reference_catalog()
        rep = api.usage.report(max(0, min(days, 3650)), prices=prices)
        rep["price_catalog"] = catalog
        return req._json(200, rep)
    return False


def handle_post(req, api, path):
    if path == "/api/budget":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        cfg = api.budget.load_config()
        # Update fields provided.
        fields = {}
        for k in ("period", "proposal_cap", "cost_cap_usd",
                  "device_minutes_cap", "auto_approve_threshold",
                  "run_day", "run_hour_utc"):
            if k in payload:
                fields[k] = payload[k]
        if fields:
            cfg = api.dataclasses.replace(cfg, **fields)
            api.budget.save_config(cfg)
        return req._json(200, {"config": api.dataclasses.asdict(cfg)})
    if path == "/api/budget/run":
        guard = lambda: api._probes_active() > 0
        try:
            run = api.budget.run_once(api._registry(), guard=guard)
        except ValueError as exc:
            return req._send(409, str(exc).encode("utf-8"), "text/plain")
        return req._json(202, {"run": run})
    if path == "/api/autopilot":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        with api._MODEL_LOCK:
            try:
                api.autopilot.update_config(payload)
            except (OSError, ValueError) as exc:
                return req._send(400, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, api._autopilot_payload())
    if path == "/api/models":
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
                m_ref = api.registry.parse_model(payload.get("model"))
                model_val = api.registry.format_model(m_ref)
                to_validate.append((model_val, m_ref))
            if has_reviewer:
                raw_rev = payload.get("reviewer_model")
                if raw_rev is None or (isinstance(raw_rev, str) and not raw_rev.strip()):
                    reviewer_val = ""
                else:
                    r_ref = api.registry.parse_model(raw_rev)
                    reviewer_val = api.registry.format_model(r_ref)
                    to_validate.append((reviewer_val, r_ref))
            if has_classifier:
                raw_clf = payload.get("classifier_model")
                if raw_clf is None or (isinstance(raw_clf, str) and not raw_clf.strip()):
                    classifier_val = ""
                else:
                    c_ref = api.registry.parse_model(raw_clf)
                    classifier_val = api.registry.format_model(c_ref)
                    to_validate.append((classifier_val, c_ref))
            if has_free_pool:
                raw_pool = payload.get("free_pool")
                if raw_pool is None:
                    free_pool_vals = []
                elif isinstance(raw_pool, list):
                    for item in raw_pool:
                        f_ref = api.registry.parse_model(item)
                        f_val = api.registry.format_model(f_ref)
                        free_pool_vals.append(f_val)
                        to_validate.append((f_val, f_ref))
                else:
                    raise ValueError("free_pool must be a list of model strings")
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")

        if to_validate:
            import opencode_client
            try:
                models = api.client().models()
            except (opencode_client.ServiceUnavailable,
                    opencode_client.ServiceError, OSError,
                    ValueError) as exc:
                return req._send(
                    503,
                    f"OpenCode model list unavailable: {exc}".encode("utf-8"),
                    "text/plain")
            for value, ref in to_validate:
                row = api._model_row(models, ref)
                if row is None:
                    return req._send(400, f"unknown model: {value}".encode(),
                                      "text/plain")
                if (row.get("status") not in (None, "active")
                        or row.get("enabled") is False):
                    return req._send(
                        400, f"model is not active: {value}".encode(), "text/plain")
                if not (row.get("capabilities") or {}).get("tools"):
                    return req._send(
                        400, f"model cannot use tools: {value}".encode(),
                        "text/plain")
                variant = str(ref.get("variant") or "")
                if variant and variant not in api._model_variants(row):
                    base = value.partition("#")[0]
                    return req._send(
                        400,
                        f"unknown variant {variant!r} for {base}".encode(),
                        "text/plain")
        with api._MODEL_LOCK:
            try:
                if has_model:
                    api.registry.save_model(model_val)
                if has_reviewer:
                    api.registry.save_reviewer_model(reviewer_val)
                if has_classifier:
                    api.registry.save_classifier_model(classifier_val)
                if has_free_pool:
                    api.registry.save_free_pool(free_pool_vals)
                if has_fp_mode or has_fp_providers or has_fp_exclude:
                    api.registry.save_free_pool_settings(
                        mode=payload.get("free_pool_mode") if has_fp_mode else None,
                        providers=payload.get("free_pool_providers") if has_fp_providers else None,
                        exclude=payload.get("free_pool_exclude") if has_fp_exclude else None,
                    )
                if has_clear_cd:
                    val_cd = payload.get("clear_cooldowns")
                    if val_cd is True:
                        api.model_pool.clear_cooldown(None)
                    elif isinstance(val_cd, str) and val_cd.strip():
                        api.model_pool.clear_cooldown(val_cd.strip())
                fresh = api._registry()
                if (has_fp_mode or has_fp_providers) and fresh.free_pool_mode == "auto":
                    try:
                        c_sync = api.safe_client()
                        if c_sync is not None:
                            api.model_pool.sync_discovered_pool(
                                c_sync.models(), providers=fresh.free_pool_providers,
                            )
                    except Exception:                 # noqa: BLE001
                        pass
            except (OSError, ValueError) as exc:
                return req._send(400, str(exc).encode("utf-8"),
                                  "text/plain")
        eff = api.model_pool.effective_free_pool(fresh)
        disc = api.model_pool.cached_discovered_pool()
        status_pool = disc if (fresh.free_pool_mode == "auto" and disc) else eff
        return req._json(200, {
            "model": api.registry.format_model(fresh.model),
            "reviewer_model": api.registry.format_model(fresh.reviewer_model),
            "classifier_model": api.registry.format_model(fresh.classifier_model),
            "free_pool": [api.registry.format_model(m) for m in eff],
            "free_pool_mode": fresh.free_pool_mode,
            "free_pool_providers": list(fresh.free_pool_providers),
            "free_pool_exclude": list(fresh.free_pool_exclude),
            "free_pool_discovered": [api.registry.format_model(m) for m in disc],
            "free_pool_status": api.model_pool.pool_status(status_pool),
        })
    if path == "/api/device/done-working":
        reg = api._registry()
        with api._DEVICE_LOCK:
            if api._INSTALL_JOB["id"]:
                return req._send(409, b"done working is already running",
                                  "text/plain")
            # _PROBE_LOCK is what makes this exclusive with a probe
            # start: probes/start holds it across its whole pre-flight,
            # so a probe mid-build blocks here until its record exists
            # and the check below then refuses it; and holding it across
            # this check keeps a probe start from beginning its
            # pre-flight beside a job's own check-and-start. Lock order:
            # always _DEVICE_LOCK then _PROBE_LOCK; probes/start never
            # takes _DEVICE_LOCK, so the two cannot deadlock.
            with api._PROBE_LOCK:
                for p in api._probes_or_warn():
                    if p.status in ("running", "parked"):
                        return req._send(
                            409, f"{p.app}: a probe is {p.status}; nothing "
                                 f"was started".encode(), "text/plain")
                for name in reg.names():
                    try:
                        api.device_for(name)
                    except (api.DeviceRefusal, OSError, ValueError) as exc:
                        return req._send(409, f"no device: {exc}".encode(),
                                          "text/plain")
                job = api.install.new_job(total=2 * len(reg.names()))
                api._INSTALL_JOB["id"] = job.id
                apps = [reg.apps[n] for n in reg.names()]
                api.threading.Thread(target=api._done_working_bg, args=(job, apps),
                                 daemon=True).start()
        return req._json(202, {"job": job.id})
    if path == "/api/factory/bootstrap":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        name = str(payload.get("name") or "").strip()
        serial = str(payload.get("serial") or "").strip()
        try:
            with api._MODEL_LOCK:
                res = api.factory.bootstrap_app(name, serial=serial)
            api.plans.invalidate_cache()
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        except (api.subprocess.CalledProcessError, OSError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, res)
    if path == "/api/factory/plan":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo") or "").strip()
        prompt = str(payload.get("prompt") or "").strip()
        queue_tasks = bool(payload.get("queue_tasks", True))
        reg = api._registry()
        if repo not in reg.names():
            return req._send(400, b"unknown repo", "text/plain")
        if not prompt:
            return req._send(400, b"prompt is required", "text/plain")
        if not api.ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        job = api.factory.plan_feature(
            repo, reg.path(repo), prompt, api.client(), reg.model,
            queue_tasks=queue_tasks,
        )
        api.plans.invalidate_cache()
        return req._json(200, {"job": api.dataclasses.asdict(job)})
    return False


