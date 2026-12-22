"""Queue, plan, repair and landing routes."""
from __future__ import annotations


def handle_get(req, api, path):
    if path == "/api/queue/brief":
        task_id = api.urlparse(req.path).query
        task_id = task_id[len("task="):] if task_id.startswith("task=") else ""
        task_id = api.unquote(task_id)
        for repo in api._registry().names():
            for t in api.load_queue(repo):
                if t.id == task_id:
                    from dispatch import brief_for
                    return req._send(200, brief_for(t, api.app_root(repo))
                                      .encode("utf-8"),
                                      "text/plain; charset=utf-8")
        return req._send(404, b"no such task", "text/plain")
    if path == "/api/queue":
        rows: list[dict] = []
        for repo in api._registry().names():
            rows.extend(api._queue_rows(repo))
        return req._json(200, rows)
    if path == "/api/plans":
        try:
            scan = api._plans_scan()
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        qs = api.parse_qs(api.urlparse(req.path).query)
        repo = qs.get("repo", [None])[0]
        if repo is not None:
            if repo not in scan:
                return req._send(400, b"unknown repo", "text/plain")
            links = api._plan_links(repo)
            return req._json(200, {
                repo: [api._plan_item_dict(i, links) for i in scan[repo]]})
        out = {}
        for name, items in scan.items():
            links = api._plan_links(name)
            out[name] = [api._plan_item_dict(i, links) for i in items]
        return req._json(200, out)
    if path == "/api/file":
        qs = api.parse_qs(api.urlparse(req.path).query)
        repo = qs.get("repo", [""])[0]
        rel = qs.get("path", [""])[0]
        roots = api._plans_roots()
        if repo not in roots:
            return req._send(400, b"unknown repo", "text/plain")
        if not rel or api.Path(rel).is_absolute() or "\\" in rel:
            return req._send(400, b"a relative file path is required",
                              "text/plain")
        root = roots[repo].resolve()
        try:
            candidate = (root / rel).resolve()
            candidate.relative_to(root)
        except (OSError, ValueError):
            return req._send(400, b"path escapes the repo", "text/plain")
        if candidate.suffix.lower() not in (".md", ".markdown", ".txt"):
            return req._send(400, b"only markdown and text files are readable",
                              "text/plain")
        if not candidate.is_file():
            return req._send(404, b"no such file", "text/plain")
        try:
            if candidate.stat().st_size > 1_000_000:
                return req._send(413, b"file is too large", "text/plain")
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, {"repo": repo,
                                "path": str(candidate.relative_to(root)),
                                "content": text})
    if path == "/api/pending":
        return req._json(200, api._pending_payload())
    if path == "/api/field-notes":
        try:
            unsynced, synced = api.fieldnotes.partition_notes()
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, {
            "unsynced": [api.dataclasses.asdict(n) for n in unsynced],
            "synced": [api.dataclasses.asdict(n) for n in synced],
            "attention": [api.dataclasses.asdict(l) for l in api._landing_attention_items()],
        })
    if path == "/api/landings":
        out = []
        for lid in api.landing.list_landings():
            try:
                out.append(api.dataclasses.asdict(api.landing.load(lid)))
            except ValueError:
                continue          # a corrupt record is skipped, not fatal
        # list_landings() is newest-first only within a repo; the panel
        # wants one history, so order globally by each record's `started`.
        out.sort(key=lambda r: (r.get("started") or "", r.get("id") or ""),
                 reverse=True)
        return req._json(200, {"landings": out})
    m = api._REPO_DIFF_RE.match(path)
    if m:
        repo = m.group(1)
        if not api._SAFE.match(repo) or repo not in api._registry().names():
            return req._send(404, b"no such repo", "text/plain")
        body = api._repo_diff_text(repo)
        if body is None:
            return req._send(404, b"no base branch", "text/plain")
        return req._send(200, body[:200_000].encode("utf-8"),
                          "text/plain; charset=utf-8")
    m = api._REPO_SUMMARY_RE.match(path)
    if m:
        repo = m.group(1)
        if not api._SAFE.match(repo) or repo not in api._registry().names():
            return req._send(404, b"no such repo", "text/plain")
        try:
            record, text = api._summary_record(repo)
        except ValueError as exc:
            # A corrupt record is named (its file path), like the other
            # strict stores; an unhandled raise would drop the connection.
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        if record is None:
            if not api._has_commits(text):
                return req._send(404, b"nothing to summarise",
                                  "text/plain")
            return req._send(404, b"no summary yet", "text/plain")
        return req._json(200, api.dataclasses.asdict(record))
    if path == "/api/patterns":
        pats, _bad = api.patterns.load_all()
        return req._json(200, {"patterns": [api.dataclasses.asdict(p) for p in pats]})
    m = api._REPAIR_LIVE_RE.match(path)
    if m:
        rid = m.group(1)
        if (not api._SAFE.match(rid)
                or api.safe_child_path(api.repair.REPAIR_DIR, f"{rid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        r, refusal = api._repair_for_live(rid)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        payload, refusal = api._live_payload(r.session_id, r.status)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        return req._json(200, payload)
    return False


def handle_post(req, api, path):
    if path == "/api/queue/prove":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        task_id = str(payload.get("task", ""))
        reg = api._registry()
        if repo not in reg.names():
            return req._send(400, b"unknown repo", "text/plain")
        if not any(t.id == task_id for t in api.load_queue(repo)):
            return req._send(400, b"unknown task", "text/plain")
        root = reg.path(repo)
        if not root.is_dir():
            return req._send(400, b"no such repo on disk", "text/plain")
        with api._DISPATCH_LOCK:
            if repo in api._busy_repos():
                return req._send(409, f"{repo}: a batch is already active"
                                  .encode(), "text/plain")

            # The hand-driven proof shares the one prover with the
            # sessions: Gradle is heavy, and a hand-run must not race an
            # agent's proof. The waiting set stands in for the batch
            # record that does not exist until the prover starts, and it
            # is cleared only when the proof (and its record) is done, so
            # a land cannot claim the repo mid-proof.
            def job(c):
                try:
                    return api.dispatch.prove_and_record(repo, task_id, root,
                                                     run=api.prove_run)
                finally:
                    api._HAND_PROVE_WAITING.discard(repo)

            api._HAND_PROVE_WAITING.add(repo)
            api._enqueue(("prove", repo, task_id), job)
        return req._json(202, {"task": task_id})
    if path == "/api/queue/sync":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        if repo not in api._registry().names():
            return req._send(400, b"unknown repo", "text/plain")
        # Only THIS app's confirmations. A confirmation recorded against
        # Clock must not become a podcasts task.
        confirms = []
        for rid in api._run_ids():
            confirms.extend(
                d for d in api.DecisionStore(rid).all() if d.app == repo
            )
        review_findings, _links = api.findings_from_confirmations(repo, confirms)
        api.sync_repo(repo, review_findings)     # merge, never replace
        return req._json(200, api._queue_rows(repo))
    if path == "/api/plans/dispatch":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        item_id = str(payload.get("item_id", ""))
        reg = api._registry()
        roots = api._plans_roots()
        if repo not in roots:
            return req._send(400, b"unknown repo", "text/plain")
        if repo not in reg.names():
            return req._send(400, b"read-only app items are not dispatchable",
                              "text/plain")
        root = roots[repo]
        try:
            items = api.plans.scan(root, repo)
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        target = next((i for i in items if i.id == item_id), None)
        if target is None:
            return req._send(404, b"no such plan item", "text/plain")
        if not target.dispatchable:
            return req._send(400, b"item is not dispatchable", "text/plain")
        if target.done:
            return req._send(400, b"item is already done", "text/plain")
        if not (root / "gradlew").is_file():
            return req._send(400, b"no gradlew for this app", "text/plain")
        if not api.ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        with api._DISPATCH_LOCK:
            if repo in api._busy_repos():
                return req._send(409, f"{repo}: a batch is already active".encode(), "text/plain")
            existing = next((t for t in api.load_queue(repo)
                             if t.finding_id == target.id or t.id == target.id),
                            None)
            if existing is not None and existing.status in ("done", "rejected"):
                return req._send(
                    409, f"cannot re-run terminal plan task ({existing.status})".encode(),
                    "text/plain")
            if existing is not None and existing.status != "pending":
                # A stale in_progress row with no live batch would never be
                # picked up again; treat the explicit dispatch as the retry.
                api.advance(repo, existing.id, "pending", attempts=0)
            # fabricate finding and sync
            finding = api.Finding(
                id=target.id, repo=repo, rule_id=api.dispatch.PLAN_TASK_RULE,
                section="plan", severity="S3", summary=target.title,
                evidence=(api.Evidence("plan_file", target.source_path, target.detail),),
                detail=target.detail)
            api.sync_repo(repo, [finding])
            tasks = api.load_queue(repo)
            task_id = next((t.id for t in tasks if t.finding_id == target.id), None)
            if task_id is None:
                return req._send(500, b"failed to queue plan task", "text/plain")
            pending = [task_id]
            b = api.batch_mod.new_batch(repo, pending, api._now(), origin="manual")
            api.batch_mod.save(b)
        return req._json(202, {"batch": b.id, "tasks": len(pending),
                                "task_id": task_id,
                                "waiting": api._session_count() >= reg.max_concurrent})
    if path == "/api/plans/triage":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        item_id = str(payload.get("item_id", ""))
        reg = api._registry()
        roots = api._plans_roots()
        if repo not in roots:
            return req._send(400, b"unknown repo", "text/plain")
        if repo not in reg.names():
            return req._send(400, b"read-only app items are not triageable",
                              "text/plain")
        try:
            items = api.plans.scan(roots[repo], repo)
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        target = next((i for i in items if i.id == item_id), None)
        if target is None:
            return req._send(404, b"no such plan item", "text/plain")
        if not target.triageable:
            return req._send(400, b"item is not triageable", "text/plain")
        if target.done:
            return req._send(400, b"item is already done", "text/plain")
        try:
            with api._PROPOSALS_LOCK:
                existing = api.proposals.load(repo)
                prop = next((p for p in existing
                             if p.promote_reason == target.id), None)
                if prop is None:
                    pid = api.proposals.make_id(repo, target.title)
                    if any(p.id == pid for p in existing):
                        pid = api.proposals.make_id(
                            repo, f"{target.title} {target.id}")
                    prop = api.proposals.Proposal(
                        id=pid, repo=repo, title=target.title,
                        argument=f"{target.detail}\n\nFrom {target.source_path}:"
                                 f"{target.line_no}",
                        refs=(), source="handover", priority="S3",
                        status="open", promote_reason=target.id,
                        created=api._now(), updated=api._now())
                    existing.append(prop)
                    api.proposals.save(repo, existing)
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, {"proposal_id": prop.id,
                                "proposal_status": prop.status})
    if path == "/api/plans/checklist":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        item_id = str(payload.get("item_id", ""))
        done = bool(payload.get("done", False))
        roots = api._plans_roots()
        if repo not in roots:
            return req._send(400, b"unknown repo", "text/plain")
        root = roots[repo]
        try:
            items = api.plans.scan(root, repo)
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        if not api.plans.mark_done(root, item_id, items, done):
            return req._send(404, b"no such plan item", "text/plain")
        return req._json(200, {"ok": True, "done": done})
    if path == "/api/plans/refresh":
        api.plans.invalidate_cache()
        try:
            scan = api._plans_scan()
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, {"ok": True,
                                "repos": len(scan),
                                "items": sum(len(v) for v in scan.values())})
    m = api._REPAIR_ANSWER_RE.match(path)
    if m:
        rid = m.group(1)
        if (not api._SAFE.match(rid)
                or api.safe_child_path(api.repair.REPAIR_DIR, f"{rid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        r, refusal = api._repair_for_live(rid)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        resp, refusal = api._answer_payload(r.session_id, payload)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        # Record the unblock: the question is the next park (unlikely this
        # instant) or None, and the poll tick settles the status. Reload
        # after the snapshot so a tick's concurrent update is not
        # clobbered by the copy loaded before the answer. If the record
        # was deleted in that window, the reply has still landed: report
        # that success and skip the record write rather than 500.
        question = api._next_question(r.session_id)
        try:
            fresh = api.repair.load(r.id)
        except ValueError:
            return req._json(200, resp)
        api.repair.replace_and_save(fresh, question=question)
        return req._json(200, resp)
    m = api._REPO_SUMMARY_RE.match(path)
    if m:
        repo = m.group(1)
        if not api._SAFE.match(repo) or repo not in api._registry().names():
            return req._send(404, b"no such repo", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        force = bool(payload.get("force"))
        # Check, save and start are one step: two racing POSTs must not
        # start two DeepSeek calls. The save is what the second POST sees.
        with api._SUMMARY_LOCK:
            try:
                record, text = api._summary_record(repo)
            except ValueError as exc:
                return req._send(400, str(exc).encode("utf-8"),
                                  "text/plain")
            if record is not None and record.status == "ready" \
                    and not force:
                return req._json(200, api.dataclasses.asdict(record))
            if record is not None and record.status == "generating":
                return req._json(202, api.dataclasses.asdict(record))
            if not api._has_commits(text):
                return req._send(404, b"nothing to summarise",
                                  "text/plain")
            if not api.ensure_service():
                return req._send(
                    503,
                    b"OpenCode service unavailable",
                    "text/plain")
            commits = api.landing.pending_commits(api.app_root(repo))
            shas, subjects, tasks, gate, source = api._summary_facts(repo,
                                                                 commits)
            provenance = api.summaries.provenance_for(repo, shas, gate,
                                                  source)
            model = api.registry.format_model(api._registry().model) or "executor"
            generating = api.summaries.Summary(
                repo=repo, shas=tuple(shas),
                diff_sha256=api.summaries.diff_sha(text),
                status="generating", text=None, provenance=provenance,
                meta={"model": model, "generated_at": None,
                      "bytes_sent": len(text[:api.summaries.MAX_DIFF_CHARS]
                                        .encode("utf-8")),
                      "truncated": len(text) > api.summaries.MAX_DIFF_CHARS},
                error=None, started_at=api._now())
            api.summaries.save(generating)
            api.threading.Thread(
                target=api._summary_bg,
                args=(repo, text, shas, subjects, tasks, provenance),
                daemon=True).start()
        return req._json(202, api.dataclasses.asdict(generating))
    m = api._REPO_REPAIR_RE.match(path)
    if m:
        # The Landing page's Fix button: start one repair session from
        # the latest failed landing. No request body is read, so
        # responses are 404 (unknown repo), 409 (claim held, repo busy,
        # or no repairable failure) and 503 (service down) only.
        repo = m.group(1)
        if not api._SAFE.match(repo) or repo not in api._registry().names():
            return req._send(404, b"no such repo", "text/plain")
        if not api.ensure_service():
            return req._send(503, b"OpenCode service unavailable",
                              "text/plain")
        with api._DISPATCH_LOCK:
            active = api.repair.active_for(repo)
            if active is not None or repo in api._REPAIR_STARTING:
                return req._send(
                    409, f"{repo}: a repair is already running".encode(),
                    "text/plain")
            reason = api._action_busy_reason(repo)
            if reason is not None:
                return req._send(
                    409, f"{repo}: {reason}".encode(),
                    "text/plain")
            latest = api.landing.latest_for(repo)
            if latest is None or not api.repair.repairable(latest):
                return req._send(
                    409, f"{repo}: no repairable failed landing".encode(),
                    "text/plain")
            api._REPAIR_STARTING.add(repo)
        try:
            p = api.app_root(repo)
            # The tree, the branch and the base are the landing's own
            # preconditions: a repair edits exactly what a land would merge.
            try:
                api.landing.preconditions(repo, p)
            except api.Refusal as exc:
                return req._send(409, str(exc).encode("utf-8"),
                                  "text/plain")
            import opencode_client
            try:
                r = api.repair.start(repo, p, latest, api.client(), api._registry().model,
                                 api.repair.REPAIR_PERMISSIONS)
            except (opencode_client.ServiceError,
                    opencode_client.ServiceUnavailable,
                    OSError, ValueError) as exc:
                return req._send(
                    503, f"repair failed to start: {exc}".encode(),
                    "text/plain")
            return req._json(202, {"repair": r.id})
        finally:
            api._REPAIR_STARTING.discard(repo)
    m = api._REPO_LAND_RE.match(path)
    if m:
        repo = m.group(1)
        if not api._SAFE.match(repo) or repo not in api._registry().names():
            return req._send(404, b"no such repo", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        approve_sig = bool(payload.get("approve_significant"))
        retry_auto = bool(payload.get("retry_autoland"))
        p = api.app_root(repo)

        if approve_sig or retry_auto:
            reg = api._registry()
            entry = reg.apps.get(repo)
            if entry is None or not entry.package:
                return req._send(409, f"{repo}: no package in the registry".encode(),
                                  "text/plain")
            if not api.ensure_service():
                return req._send(503, b"OpenCode service unavailable", "text/plain")
            with api._DISPATCH_LOCK:
                if repo in api._LANDING or repo in api._AUTOLAND_WAITING:
                    return req._send(409, b"a landing is already running",
                                      "text/plain")
                reason = api._action_busy_reason(repo)
                if reason is not None:
                    return req._send(409, reason.encode(),
                                      "text/plain")
                try:
                    base, from_branch, _ = api.landing.preconditions(repo, p)
                    active = api.landing.active_pending_commits(repo, p)
                    if not active:
                        raise api.Refusal(f"{repo}: nothing active to land on {base}")
                    work_tip = api.landing.ref_sha(p, api.landing.WORK_BRANCH, short=True)
                except api.Refusal as exc:
                    return req._send(409, str(exc).encode("utf-8"), "text/plain")
                lineage = api.landing.lineage_for(active)
                if retry_auto:
                    api.landing.reset_lineage_repairs(repo, lineage)
                record = api._enqueue_autoland(
                    repo, p, base, from_branch, active, work_tip,
                    approve_significant_tip=work_tip if approve_sig else "",
                )
            return req._json(202, {"landing": record.id, "mode": "auto"})

        with api._DISPATCH_LOCK:
            if repo in api._LANDING or repo in api._AUTOLAND_WAITING:
                return req._send(409, b"a landing is already running",
                                  "text/plain")
            if repo in api._busy_repos() or api._active_critique(repo):
                return req._send(409, b"a run is active for this repo",
                                  "text/plain")
            try:
                base, from_branch, commits = api.landing.preconditions(repo, p)
            except api.Refusal as exc:
                return req._send(409, str(exc).encode("utf-8"),
                                  "text/plain")
            record = api.landing.new_record(repo, base, from_branch,
                                        api.landing.ref_sha(p, base), commits)
            api._LANDING.add(repo)
        try:
            api.threading.Thread(target=api._land_bg, args=(record,),
                             daemon=True).start()
        except Exception as exc:                       # noqa: BLE001
            api._LANDING.discard(repo)
            try:
                api.landing.finish(record, "failed",
                               f"could not start the landing: "
                               f"{type(exc).__name__}: {exc}")
            except OSError:
                pass
            return req._send(
                503, f"could not start the landing: {exc}".encode("utf-8"),
                "text/plain")
        return req._json(202, {"landing": record.id})
    m = api._REPO_DISCARD_BRANCH_RE.match(path)
    if m:
        repo = m.group(1)
        reg = api._registry()
        if not api._SAFE.match(repo) or repo not in reg.names():
            return req._send(404, b"no such repo", "text/plain")
        with api._DISPATCH_LOCK:
            reason = api._action_busy_reason(repo)
            if reason is not None:
                return req._send(
                    409, f"{repo}: {reason}".encode(),
                    "text/plain")
            api._LANDING.add(repo)
        try:
            root = api.app_root(repo)
            entry = reg.apps.get(repo)
            pkg = entry.package if entry is not None else ""
            try:
                commits_before = api.landing.active_pending_commits(repo, root)
                rec, active_shas = api.landing.discard_branch(
                    repo, root, release_pkg=pkg
                )
            except api.Refusal as exc:
                return req._send(409, str(exc).encode("utf-8"), "text/plain")
            for tid in api._tasks_for_shas(repo, active_shas, commits=commits_before):
                api.advance(repo, tid, "rejected")
            api._PENDING_CACHE["at"] = 0.0
            return req._json(200, {"landing": api.dataclasses.asdict(rec),
                                    "discarded_commits": list(active_shas)})
        finally:
            api._LANDING.discard(repo)
    m = api._LANDING_UNDO_RE.match(path)
    if m:
        lid = m.group(1)
        if (not api._SAFE.match(lid)
                or api.safe_child_path(api.landing.LANDINGS_DIR, f"{lid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        try:
            target = api.landing.load(lid)
        except ValueError:
            return req._send(404, b"no such landing", "text/plain")
        repo = target.repo
        reg = api._registry()
        if repo not in reg.names():
            return req._send(404, b"no such repo", "text/plain")
        with api._DISPATCH_LOCK:
            reason = api._action_busy_reason(repo)
            if reason is not None:
                return req._send(
                    409, f"{repo}: {reason}".encode(),
                    "text/plain")
            api._LANDING.add(repo)
        try:
            entry = reg.apps.get(repo)
            pkg = entry.package if entry is not None else ""
            try:
                updated = api.landing.undo_landing(
                    lid, api.app_root(repo), api.prove_run, release_pkg=pkg
                )
            except api.Refusal as exc:
                return req._send(409, str(exc).encode("utf-8"), "text/plain")
            shas = [
                str(c.get("sha", ""))
                for c in updated.commits
                if isinstance(c, dict) and c.get("sha")
            ]
            for tid in api._tasks_for_shas(repo, shas, commits=updated.commits):
                api.advance(repo, tid, "blocked")
            return req._json(200, {"landing": api.dataclasses.asdict(updated)})
        finally:
            api._LANDING.discard(repo)
    m = api._LANDING_PROPAGATE_RE.match(path)
    if m:
        lid = m.group(1)
        if (not api._SAFE.match(lid)
                or api.safe_child_path(api.landing.LANDINGS_DIR, f"{lid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        try:
            target = api.landing.load(lid)
        except ValueError:
            return req._send(404, b"no such landing", "text/plain")
        if target.status != "passed":
            return req._send(
                409, f"landing {lid} is {target.status}, not passed".encode("utf-8"),
                "text/plain",
            )
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        clause = str(payload.get("contract_clause") or "").strip()
        title = str(payload.get("title") or "").strip()
        if not title:
            first_subj = ""
            for c in target.commits or ():
                if isinstance(c, dict) and c.get("subject"):
                    first_subj = str(c["subject"]).strip()
                    break
            title = first_subj or f"Apply {clause or target.id} pattern"
        why = str(payload.get("why") or target.note or title).strip()
        change = str(payload.get("suggested_change") or title).strip()
        key = api.patterns.derive_key(clause, title)
        pat = api.patterns.get_or_create(api.patterns.Pattern(
            key=key,
            title=title,
            why=why,
            suggested_change=change,
            contract_clause=clause,
            source_app=target.repo,
            source_commit=target.post or target.work_tip or "",
            first_seen=api._now(),
        ))
        with api._PROPOSALS_LOCK:
            created = api.patterns.propagate(pat, api._registry().names())
        return req._json(200, {"pattern": api.dataclasses.asdict(pat), "created": created})
    m = api._PATTERN_RETIRE_RE.match(path)
    if m:
        key = m.group(1)
        if (not api._SAFE.match(key)
                or api.safe_child_path(api.patterns.PATTERNS_DIR, f"{key}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        try:
            pat = api.patterns.retire(key)
        except ValueError:
            return req._send(404, b"no such pattern", "text/plain")
        return req._json(200, {"pattern": api.dataclasses.asdict(pat)})
    m = api._PATTERN_REPROPOSE_RE.match(path)
    if m:
        key, app = m.groups()
        if (not api._SAFE.match(key)
                or api.safe_child_path(api.patterns.PATTERNS_DIR, f"{key}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        if app in ("", ".", "..") or not api._SAFE.match(app) or app not in api._registry().names():
            return req._send(400, b"unknown repo", "text/plain")
        try:
            pat = api.patterns.clear_denial(key, app)
        except ValueError:
            return req._send(404, b"no such pattern", "text/plain")
        with api._PROPOSALS_LOCK:
            created = api.patterns.propagate(pat, [app], reopen=True)
        return req._json(200, {"pattern": api.dataclasses.asdict(pat), "created": created})
    if path == "/api/field-notes/sync":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        reg = api._registry()
        if payload.get("all"):
            wm = api.fieldnotes.mark_synced(all_repos=True, repos=reg.names())
            return req._json(200, {"ok": True, "watermarks": wm})
        repo = str(payload.get("repo", "")).strip()
        if not repo or repo not in reg.names():
            return req._send(400, b"unknown repo", "text/plain")
        wm = api.fieldnotes.mark_synced(repo=repo)
        return req._json(200, {"ok": True, "watermarks": wm})
    m = api._REPO_REVERT_RE.match(path)
    if m:
        repo = m.group(1)
        if not api._SAFE.match(repo) or repo not in api._registry().names():
            return req._send(404, b"no such repo", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        sha = str(payload.get("sha", "")).strip()
        if not api._SHA_RE.match(sha):
            return req._send(400, b"blank or malformed sha", "text/plain")
        # The revert is fast and synchronous, so it runs under the lock:
        # a dispatch or a second discard cannot slip between the busy
        # check and the branch write. No session starts here.
        with api._DISPATCH_LOCK:
            if repo in api._busy_repos():
                return req._send(
                    409, f"{repo}: a run is active for this repo".encode(),
                    "text/plain")
            try:
                rec = api.landing.revert_commit(repo, api.app_root(repo), sha)
            except api.Refusal as exc:
                return req._send(409, str(exc).encode("utf-8"),
                                  "text/plain")
            if rec.status != "reverted":
                # The fix is still on the branch and its task is still
                # pending; the conflict note is the answer, not a 200.
                return req._send(409, rec.note.encode("utf-8"),
                                  "text/plain")
            # The discarded fix's task is finished. The batch entry is
            # the link back; an exact commit sha wins over either short
            # form, whichever batch came first.
            exact = ""
            loose = ""
            for bid in api.batch_mod.list_batches():
                try:
                    b = api.batch_mod.load(bid)
                except ValueError:
                    continue
                if b.repo != repo:
                    continue
                for e in b.entries:
                    proof = e.proof if isinstance(e.proof, dict) else {}
                    commit = str(proof.get("commit") or "")
                    if not commit:
                        continue
                    if commit == sha:
                        exact = exact or e.task_id
                    elif commit.startswith(sha) or sha.startswith(commit):
                        loose = loose or e.task_id
            task_id = exact or loose
            if task_id:
                api.advance(repo, task_id, "rejected")
        return req._json(200, {"revert": api.dataclasses.asdict(rec)})
    return False


