"""HTTP API v1 and WebSocket router registration (#901)."""

from __future__ import annotations

from fastapi import FastAPI


def _register_routers(app: FastAPI) -> None:
    from embry0.api.deps import require_admin, require_auth, require_log_reader
    from embry0.api.v1 import (
        agents,
        api_keys,
        areas,
        asks,
        audit,
        auth_session,
        bootstrap,
        cases,
        config,
        credentials,
        decision_memories,
        decisions,
        deliverables,
        deploys,
        environment,
        github,
        gitlab,
        handoffs,
        health,
        hosts,
        inbox,
        internal_qa,
        issues,
        job_review,
        jobs,
        knowledge_maps,
        lead_kinds,
        leads,
        logs,
        merge_approvals,
        org_actions,
        org_needs,
        organizations,
        people,
        pipeline_templates,
        progression,
        progression_pack,
        proposals,
        provider_catalogue,
        qa_artifacts,
        qa_config,
        qa_dashboard,
        qa_events,
        qa_images,
        queue,
        repo_history,
        repo_old_paths,
        repo_preferences,
        repo_setup,
        repos,
        retention,
        run_with,
        sandbox_profiles,
        sandboxes,
        settings,
        skills,
        slop_meter,
        standards,
        stats,
        teams,
        telegram,
        tools,
        traces,
        ui,
        users,
        verification_runs,
        watcher,
        watcher_stacks,
        webhooks,
        world,
    )
    from embry0.api.ws import streaming

    auth_deps = [require_auth]
    app.include_router(health.router, prefix="/api/v1", tags=["health"])
    # RAV-1069: Auth0 SSO endpoints. Deliberately WITHOUT auth_deps — /login,
    # /callback and /check are the unauthenticated entry; /me and /logout act
    # on the session cookie themselves. All handlers are GETs except /logout
    # (POST — covered by the CSRF header guard like every other mutation).
    app.include_router(auth_session.router, prefix="/api/v1", tags=["auth"])
    app.include_router(agents.router, prefix="/api/v1", tags=["agents"], dependencies=auth_deps)
    app.include_router(skills.router, prefix="/api/v1", tags=["skills"], dependencies=auth_deps)
    app.include_router(tools.router, prefix="/api/v1", tags=["tools"], dependencies=auth_deps)
    # RAV-1056 Phase A: user management — admin tier only (require_admin
    # accepts the master API key or an embry0-admin session).
    app.include_router(users.router, prefix="/api/v1", tags=["users"], dependencies=[require_admin])
    # RAV-1056 Phase B: self-service key management — operator+ (per-route
    # logic enforces ownership and scope caps).
    app.include_router(api_keys.router, prefix="/api/v1", tags=["api-keys"], dependencies=auth_deps)
    # RAV-1056 Phase C: global audit read API — operator+ mount (NOT the
    # users-router require_admin pattern above); tier logic is in-handler
    # (admins: all rows; operator/read callers: own rows only).
    app.include_router(audit.router, prefix="/api/v1", tags=["audit"], dependencies=auth_deps)
    app.include_router(issues.router, prefix="/api/v1", tags=["issues"], dependencies=auth_deps)
    app.include_router(jobs.router, prefix="/api/v1", tags=["jobs"], dependencies=auth_deps)
    # Reviewing a finished job: evaluate, send back, run again, dismiss, reject.
    app.include_router(job_review.router, prefix="/api/v1", tags=["jobs"], dependencies=auth_deps)
    # RAV-603: typed job outputs (pr/report/artifact/message) + artifact download.
    app.include_router(deliverables.router, prefix="/api/v1", tags=["deliverables"], dependencies=auth_deps)
    # RAV-1057: on-demand container-log queries (Loki proxy). Operator tier
    # and the context-proxy's service key only: the lines carry personal data.
    app.include_router(logs.router, prefix="/api/v1", tags=["logs"], dependencies=[require_auth, require_log_reader])
    # #634: the live log tail is an EventSource, so its route takes a
    # job-scoped token as well as the header. Included first: the artifacts
    # router's `{path:path}` catch-all would otherwise shadow it.
    app.include_router(qa_artifacts.log_stream_router, prefix="/api/v1", tags=["qa-artifacts"])
    app.include_router(qa_artifacts.router, prefix="/api/v1", tags=["qa-artifacts"], dependencies=auth_deps)
    app.include_router(qa_dashboard.router, prefix="/api/v1", tags=["qa-dashboard"], dependencies=auth_deps)
    # EMB-42: per-repo pre-baked QA cache-image builds. Synchronous and
    # minutes-long on a fresh build — callers use a long HTTP timeout.
    app.include_router(qa_images.router, prefix="/api/v1", tags=["qa-images"], dependencies=auth_deps)
    # Phase 5C: SSE liveness for /qa/runs/{run_id}/events. The EventSource
    # browser API cannot send Authorization headers, so this router carries
    # its own auth dependency accepting Bearer header OR a `token` query
    # parameter (RAV-1058 A1) instead of the shared header-only auth_deps.
    app.include_router(qa_events.router, prefix="/api/v1", tags=["qa-events"])
    app.include_router(sandbox_profiles.router, prefix="/api/v1", tags=["sandbox-profiles"], dependencies=auth_deps)
    app.include_router(sandboxes.router, prefix="/api/v1", tags=["sandboxes"], dependencies=auth_deps)
    app.include_router(config.router, prefix="/api/v1", tags=["config"], dependencies=auth_deps)
    # Spec 2026-10-28: operator policy in one settings document, one section per feature.
    app.include_router(settings.router, prefix="/api/v1", tags=["settings"], dependencies=auth_deps)
    app.include_router(provider_catalogue.router, prefix="/api/v1", tags=["config"], dependencies=auth_deps)
    # The dashboard's settings in effect (ui section, #177): read before it draws its home and navigation.
    app.include_router(ui.router, prefix="/api/v1", tags=["settings"], dependencies=auth_deps)
    app.include_router(stats.router, prefix="/api/v1", tags=["stats"], dependencies=auth_deps)
    app.include_router(progression.router, prefix="/api/v1", tags=["progression"], dependencies=auth_deps)
    app.include_router(progression_pack.router, prefix="/api/v1", tags=["progression"], dependencies=auth_deps)
    app.include_router(traces.router, prefix="/api/v1", tags=["traces"], dependencies=auth_deps)
    # #278: healing-case lifecycle ledger (read-only).
    app.include_router(cases.router, prefix="/api/v1", tags=["cases"], dependencies=auth_deps)
    app.include_router(proposals.router, prefix="/api/v1", tags=["proposals"], dependencies=auth_deps)
    # Leads (spec 2026-10-25): what the finders found, and a pass by hand.
    app.include_router(leads.router, prefix="/api/v1", tags=["leads"], dependencies=auth_deps)
    # The lead-kind catalogue (#166): what each kind of work on offer is called, the game on or off.
    app.include_router(lead_kinds.router, prefix="/api/v1", tags=["leads"], dependencies=auth_deps)
    # Areas (spec 2026-10-25, 2026-11-10): a repository's areas document, and mapping it with an agent.
    app.include_router(areas.router, prefix="/api/v1", tags=["areas"], dependencies=auth_deps)
    # #897: durable repo-scoped decision memory rules distilled from human feedback.
    app.include_router(decision_memories.router, prefix="/api/v1", tags=["decision-memories"], dependencies=auth_deps)
    # #898: first-class deploy events and post-deploy verification timeline.
    app.include_router(deploys.router, prefix="/api/v1", tags=["deploys"], dependencies=auth_deps)
    # The Slop-O-Meter (spec 2026-10-26): a repository's score and weekly series.
    app.include_router(slop_meter.router, prefix="/api/v1", tags=["slop-meter"], dependencies=auth_deps)
    # The world (spec 2026-10-25): the guild hall, the quest board and the quests' scrolls.
    app.include_router(world.router, prefix="/api/v1", tags=["world"], dependencies=auth_deps)
    # The review routes' old paths under the world, deprecated until job_review.ALIASES_REMOVED_IN.
    app.include_router(job_review.deprecated_router, prefix="/api/v1", tags=["world"], dependencies=auth_deps)
    # Decisions (spec 2026-10-27): every choice waiting on a person, in one shape.
    app.include_router(decisions.router, prefix="/api/v1", tags=["decisions"], dependencies=auth_deps)
    app.include_router(inbox.router, prefix="/api/v1", tags=["inbox"], dependencies=auth_deps)
    # Knowledge maps (spec 2026-10-27): upload, read, mark and send a scanner's maps.
    app.include_router(knowledge_maps.router, prefix="/api/v1", tags=["knowledge-maps"], dependencies=auth_deps)
    # Hand-offs (spec 2026-10-27): a decision sent to a teammate; who signs in, and their GitHub login.
    app.include_router(handoffs.router, prefix="/api/v1", tags=["handoffs"], dependencies=auth_deps)
    app.include_router(people.router, prefix="/api/v1", tags=["people"], dependencies=auth_deps)
    # Asks (spec 2026-10-27): the feed a chat assistant sends decisions from, and its answers.
    app.include_router(asks.router, prefix="/api/v1", tags=["asks"], dependencies=auth_deps)
    # Run with (spec 2026-10-25): the keys a dashboard action may run a job with.
    app.include_router(run_with.router, prefix="/api/v1", tags=["run-with"], dependencies=auth_deps)
    # #319 phase 2: the chat merge-approval loop.
    app.include_router(merge_approvals.router, prefix="/api/v1", tags=["merge-approvals"], dependencies=auth_deps)
    # RAV-657: watcher audit trail + manual tick trigger.
    app.include_router(watcher.router, prefix="/api/v1", tags=["watcher"], dependencies=auth_deps)
    # #378: the watched stacks (reads operator-tier; writes admin-tier in-route).
    app.include_router(watcher_stacks.router, prefix="/api/v1", tags=["watcher"], dependencies=auth_deps)
    app.include_router(queue.router, prefix="/api/v1", tags=["queue"], dependencies=auth_deps)
    app.include_router(pipeline_templates.router, prefix="/api/v1", tags=["pipeline-templates"], dependencies=auth_deps)
    app.include_router(environment.router, prefix="/api/v1", tags=["environment"], dependencies=auth_deps)
    # Spec 2026-09-29 §3.8: the credential registry (reads operator-tier; writes admin-tier in-route).
    app.include_router(credentials.router, prefix="/api/v1", tags=["credentials"], dependencies=auth_deps)
    app.include_router(repo_preferences.router, prefix="/api/v1", tags=["repo-preferences"], dependencies=auth_deps)
    # RAV-1251: repo registry + unified per-repo detail.
    app.include_router(qa_config.router, prefix="/api/v1", tags=["qa-config"], dependencies=auth_deps)
    app.include_router(bootstrap.router, prefix="/api/v1", tags=["bootstrap"], dependencies=auth_deps)
    # ADR 0019: a repo's change history and undo (operator tier, like the writes it reverses).
    app.include_router(repo_history.router, prefix="/api/v1", tags=["repo-history"], dependencies=auth_deps)
    # ADR 0019: start, review, apply and turn down a setup proposal (writes operator tier).
    app.include_router(repo_setup.router, prefix="/api/v1", tags=["repo-setup"], dependencies=auth_deps)
    # Spec 2026-12-10: a repository's verification runs; their readiness, read tier.
    app.include_router(verification_runs.router, prefix="/api/v1", tags=["verification-runs"], dependencies=auth_deps)
    # #257: a repository's sub-resources at their old paths, without the /-/
    # separator, deprecated until repo_old_paths.OLD_PATHS_REMOVED_IN.
    # MUST come before repos: its `{full_repo:repo}` detail routes (#162,
    # for GitLab nested subgroups) would read an old path of three or more
    # segments as a repository. A path with the separator never reaches the
    # detail routes, whatever the order (embry0/api/repo_route.py). Pinned
    # by tests/unit/api/test_repos_route_order.py.
    app.include_router(repo_old_paths.deprecated_router, prefix="/api/v1", tags=["repos"], dependencies=auth_deps)
    app.include_router(repos.router, prefix="/api/v1", tags=["repos"], dependencies=auth_deps)
    app.include_router(organizations.router, prefix="/api/v1", tags=["organizations"], dependencies=auth_deps)
    app.include_router(org_needs.router, prefix="/api/v1", tags=["organizations"], dependencies=auth_deps)
    # ADR 0013: the hosts that run the code (reads and probes operator-tier; writes admin-tier in-route).
    app.include_router(hosts.router, prefix="/api/v1", tags=["hosts"], dependencies=auth_deps)
    # ADR 0017: the retention dry run; its one route adds require_admin.
    app.include_router(retention.router, prefix="/api/v1", tags=["retention"], dependencies=auth_deps)
    # ADR 0014: organization standards (reads and audits operator-tier; writes admin-tier in-route).
    app.include_router(standards.router, prefix="/api/v1", tags=["standards"], dependencies=auth_deps)
    app.include_router(org_actions.router, prefix="/api/v1", tags=["organizations"], dependencies=auth_deps)
    app.include_router(github.router, prefix="/api/v1", tags=["github"], dependencies=auth_deps)
    app.include_router(gitlab.router, prefix="/api/v1", tags=["gitlab"], dependencies=auth_deps)
    app.include_router(webhooks.router, prefix="/api/v1", tags=["webhooks"])
    app.include_router(telegram.router, prefix="/api/v1", tags=["telegram"])
    # Spec 2026-12-10, 7.2: authenticated by the Bot Framework's JWT, never an API key.
    app.include_router(teams.router, prefix="/api/v1", tags=["teams"])
    # Internal sandbox-only endpoints — auth is via per-sandbox bearer
    # token in the request body, not via session cookies, so these paths
    # are also exempted from CSRF middleware.
    app.include_router(internal_qa.router, prefix="/api/v1", tags=["internal-qa"])
    app.include_router(streaming.router)
