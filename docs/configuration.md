# Configuration

embry0 uses environment variables for infrastructure config and API endpoints for runtime config.

## Environment variables (`.env`)

| Variable | Default | Description |
|----------|---------|-------------|
| `DEFAULT_AUTH_MODE` | `oauth` | How agents authenticate to Anthropic: `oauth` (a Claude subscription token) or `api_key`. A repo, job or agent can override it; see [Agent execution & auth modes](#agent-execution--auth-modes) |
| `ANTHROPIC_API_KEY` | — | API key, for `DEFAULT_AUTH_MODE=api_key`. Served to jobs when no [credential registry](credentials.md) account is usable |
| `CLAUDE_CODE_OAUTH_TOKEN` | — | OAuth token, for the default `DEFAULT_AUTH_MODE=oauth`; generate with `claude setup-token` |
| `AGENT_MODEL_PROVIDER_CHECK` | `false` | Refuse to save an agent definition (`POST /agents`, `PUT /agents/{type}`, the MCP `agent_update` tool) whose model routes to a provider with no credential configured, or to no catalogue provider at all, with a 422 that names the provider. Off, the save succeeds and the job fails when it runs. `GET /agents` reports `provider` and `provider_ready` per agent either way; see [provider readiness](providers.md#provider-readiness) |
| `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY`, `CUSTOM_LLM_API_KEY` | — | An OpenAI-compatible provider's API key, while the catalogue turns it on, served to jobs when no [credential registry](credentials.md) account is usable. `CUSTOM_LLM_API_KEY` counts only with `CUSTOM_LLM_BASE_URL` |
| `CUSTOM_LLM_BASE_URL` | — | The custom provider's OpenAI-compatible API root for that env key, e.g. `http://10.0.0.5:11434/v1` |
| `LOCAL_LLM_UPSTREAM` | (empty) | **Routes nothing** ([ADR 0032](adr/0032-custom-provider-through-the-local-llm-proxy.md)): every sandbox on the custom provider reaches its own credential's server through the `llm-proxy`. `embry0 credentials import-env` copies it once into the environment's custom credential, `custom/api-key`, as its address ([Local models](providers.md#local-models)); while it is set, startup logs `settings_env_retired`. Remove it once imported |
| `LOCAL_LLM_API_KEY` | (empty) | **Routes nothing**, as `LOCAL_LLM_UPSTREAM`: the import makes it `custom/api-key`'s key (else `CUSTOM_LLM_API_KEY`, else the placeholder `no-key`). Remove it once imported |
| `MODEL_PROXY_MAX_REQUEST_BYTES` | `33554432` | The largest model request the xai-proxy and auth-proxy forward. Every agent turn resends the whole conversation; over the cap the proxy answers 413 and the run ends as `ERR_CONTEXT_WINDOW_EXCEEDED` |
| `GITHUB_TOKEN` | — | GitHub personal access token |
| `GITHUB_WEBHOOK_SECRET` | — | HMAC secret for webhook verification |
| `WEBHOOK_NOTIFY_URL` / `WEBHOOK_NOTIFY_SECRET` | empty | Where embry0 POSTs its own events (`job.<status>`, `watcher.proposed`, `agent.question`) and the secret it signs them with ([outbound notifications](webhooks.md#outbound-notifications)). A fallback for the dashboard's integration settings: a value saved there wins |
| `WEBHOOK_PUBLIC_URL` | empty | The public base URL forges deliver webhooks to, with no path, e.g. `https://webhooks.example.com` (a webhooks tunnel hostname, not the dashboard's). It is the install target of an organization webhook and of the organization `hook` action (`<WEBHOOK_PUBLIC_URL>/api/v1/webhook`), and the only origin organization discovery counts as pointing here: a repository's hook points here when it posts to `<WEBHOOK_PUBLIC_URL>/api/v1/webhook` itself, and the organization's own hook when it does and is active, sending `issues`, `issue_comment` and `pull_request` as JSON. Both are matched as URLs: a host's case, a trailing dot, the default port and a query aside; not another scheme, a longer host, another port, another path or a trailing slash. `DASHBOARD_PUBLIC_URL` and `SSO_PUBLIC_ORIGIN` are not webhook origins (the public dashboard answers 404 on webhook paths). Unset or a loopback address, organization webhooks cannot be installed, the `hook` action is skipped, and a repository's hooks are unknown rather than absent, and the needs list asks for this setting. See [webhooks](webhooks.md#organization-webhooks-github) |
| `AUTH_DEV_MODE` | `false` | Turn API authentication off (HTTP, admin gate, WebSocket, SSE). The only setting that allows an empty `API_KEY`. For a local-only instance; startup refuses it when SSO is configured or the root `.env` carries a tunnel token. NEVER use in production. |
| `WEBHOOK_DEV_MODE` | `false` | Skip webhook signature checks on routes with no secret, and nothing else: API auth stays on and `API_KEY` is still required. Required for the smee.io relay. Startup refuses it when SSO is configured or the root `.env` carries a tunnel token. NEVER use in production. |
| `DATABASE_URL` | `postgresql://embry0:embry0@postgres:5432/embry0` | PostgreSQL connection |
| `API_RATE_LIMIT_PER_MINUTE` | `300` | API request rate limit |
| `MAX_WEBHOOK_BODY_BYTES` | `5242880` | Webhook request-body ceiling (bytes) |
| `MAX_RUNNING_JOBS` | `0` | Most jobs running at once across the deployment; `0` is no cap. A job past it waits in `pending` (the board's "queued" lane), its timeline says so, and it starts on its own when a running job ends — it is never failed for waiting. Every kind of job counts once: issue-to-PR, QA (whose own sub-tasks run up to the repo's `parallelism.max_concurrent_apps` sandboxes inside that one slot), onboard, pull request review, watcher and PR-comment jobs. A job paused for an answer (`awaiting_input`, `paused`) holds no slot, since its agent has stopped; its resume takes the next free slot ahead of jobs that have not started. Cancelling a queued job removes it before it runs. The queue lives in the orchestrator's memory, but each job records how to start it (`jobs.launch`), so after a restart the jobs still waiting are started again; only a waiting row written before that record existed (#307) is failed with `ERR_ORPHANED` and a message that it never started. Size it against DinD: [provisioning](ops/provisioning.md#sizing-dind-and-the-job-cap) |
| `SHUTDOWN_DRAIN_SECONDS` | `90` | On SIGTERM (a deploy, a restart) the orchestrator starts no more jobs and gives the running ones this long to reach their next node boundary, where LangGraph has saved them; a job still inside a node after it is stopped where it is. Every job stopped is resumed from its checkpoint when the orchestrator is back. Keep it under the orchestrator's `stop_grace_period` in `infra/docker-compose.yml` (180 s) minus uvicorn's 30 s and the rest of shutdown; see [deploy](ops/deploy.md#deploying-while-jobs-run) |
| `MAX_RESUME_ATTEMPTS` | `3` | How many times boot recovers one job after an unclean stop (a crash or kill, no drain) before failing it with `ERR_RESUME_LIMIT`, so a job that takes the orchestrator down cannot loop. Recoveries after a clean drain do not count. `0` turns recovery off: every in-flight job fails at boot, as before #307 |
| `PROD_PORT` | `8200` | Frontend port (nginx) |
| `FRONTEND_NETWORK_PREFIX` | `172.29` | Compose only: the first two octets of the dashboard network's /16, which moves the range, nginx's (`.0.10`) and the dashboard tunnel's (`.0.11`) addresses and the `FORWARDED_ALLOW_IPS` default together. `embry0 start` refuses, before it builds, a range another Docker network overlaps or one outside 10.0.0.0/8, 172.16.0.0/12 and 192.168.0.0/16. Set it alike here and in `infra/.env`, which `infra/deploy.sh` and the systemd unit read: both refuse, before they build, when the two files differ or the stack's network is on another range |
| `AGENT_RUNTIME` | `dind` | Which daemon runs sandboxes: `dind`, the privileged Docker-in-Docker service, or `rootless`, a dedicated rootless Docker daemon on the host. `rootless` needs `DOCKER_HOST=unix://…` and no `DOCKER_TLS_VERIFY`/`DOCKER_CERT_PATH`, refuses to start unless the daemon reports rootless with enforceable limits, and refuses `dind_enabled` profiles and QA `mode: dind`. Compose sets it through `infra/docker-compose.rootless.yml`; see [provisioning.md §10](ops/provisioning.md#10-a-rootless-sandbox-daemon) |
| `TELEGRAM_BOT_TOKEN` | — | Telegram bot token for notifications |
| `TELEGRAM_CHAT_ID` | — | Telegram chat ID for notifications. Also **the gate on inbound replies**: an update from any other chat is dropped with a silent `204`, and an empty value rejects every inbound update (the bot's secret token proves the update came from Telegram, not that it came from you). |
| `TELEGRAM_ALLOWED_SENDER_IDS` | — | Optional comma-separated Telegram user ids allowed to answer questions. Empty means anyone in `TELEGRAM_CHAT_ID`, which is already closed for a private chat; set it to narrow a shared group chat. Only numeric ids count: an entry such as a `@username` is not an id and never widens the gate, so a list with no numeric id admits nobody, and every answer then gets a silent `204` (the `telegram_update_rejected` warning lists such entries as `invalid_allowlist_entries`). A reply is never matched to an embry0 user, so disabling someone in embry0 does not stop their replies: remove their id here as well (with the list empty, set it to everyone else's ids, or remove them from the chat). |
| `TELEGRAM_WEBHOOK_URL` | — | Public URL for Telegram callback (e.g. Cloudflare tunnel) |
| `TRIGGER_LABELS` | `embry0` | Comma-separated labels that dispatch a job, on **every** trigger surface (GitHub, GitLab, and Linear alike). Matching is case-insensitive. Fires when an issue is opened carrying one, and when one is applied to an existing issue. An untracked issue is adopted on first trigger label. Only issues in `open` dispatch — a running or closed issue is synced but not re-dispatched. **Precedence:** this env var is the default; once Settings → Integrations has been saved, the `integration_config.trigger_labels` DB row wins. An empty DB value falls back here rather than disabling the trigger. Startup logs `trigger_labels_effective` with the effective label and its source (`db` / `env` / `default`), warns `trigger_labels_env_shadowed` when `.env` disagrees with the DB row, and warns `trigger_labels_env_empty` when the value holds no label (e.g. `,`) — such a value is ignored rather than disabling every trigger. |
| `LINEAR_API_KEY` | — | Linear personal API key. Drives the inbound label trigger and outbound write-back, not just the CLI helper. Also settable in Settings → Integrations, which wins when set. |
| `LINEAR_WEBHOOK_SECRET` | — | Signing secret for `POST /api/v1/webhook/linear`. Linear sends a **bare hex** HMAC-SHA256 in `Linear-Signature` — no `sha256=` prefix, unlike GitHub. Also settable in Settings → Integrations, which wins when set. |
| `LINEAR_REPO_MAP` | — | JSON object keyed by Linear project name **or** team key, mapping to `owner/repo`, e.g. `{"Acme Platform": "acme/backend"}`. An issue whose project is unmapped is ignored. Also settable in Settings → Integrations, which wins when set. |
| `LINEAR_RECONCILE_MODE` | `shadow` | Dispatch reconciler mode: `off` (never runs), `shadow` (takes every decision and changes nothing — no job, no ticket comment, no reopened issue; logs `linear_reconcile_would_dispatch` / `linear_reconcile_would_skip` / `linear_reconcile_would_reopen` once per ticket and again only when the decision changes), `on` (acts). Ships in `shadow`; a human promotes it to `on`. See `docs/webhooks.md`. |
| `VERIFICATION_MODE` | `shadow` | Deterministic verification after an approved review (`docs/verification.md`): `shadow` (decide and store; change no routing, write nothing to a forge), `on` (additionally fail a job on a NEW test failure, prune browser QA by tier, post the verdict and the `human-merge-only` label), `off` (skip the node). Ships in `shadow`; a human promotes it. An unrecognised value — and an absent config — are logged and read as `shadow`. The deployed-target QA fix is structural and applies in every mode. |
| `LINEAR_RECONCILE_INTERVAL_SECONDS` | `300` | Seconds between reconciler sweeps. `0` disables the loop; a sweep is a no-op while no Linear API key is configured. |
| `LINEAR_RECONCILE_STARTUP_DELAY_SECONDS` | `90` | The first sweep after a start waits this long (capped at the interval) instead of a whole interval. The last sweep is not persisted: a sweep is cheap and idempotent, and what it may start is bounded from the jobs table. |
| `LINEAR_RECONCILE_MAX_DISPATCHES` | `3` | Most jobs one sweep may start; the rest wait for the next sweep. |
| `LINEAR_RECONCILE_MAX_DISPATCHES_PER_DAY` | `5` | Most jobs the reconciler may start in a rolling 24 h, counted from `jobs.dispatched_by = 'linear-reconciler'` (survives restarts). Webhook dispatches do not count. |
| `LINEAR_RECONCILE_MAX_ATTEMPTS_PER_TICKET` | `2` | Most jobs the reconciler may ever start for one Linear ticket, counted the same way. Reaching it is commented on the ticket once; re-applying the label (the webhook path) is not bound by it. |
| `LINEAR_RECONCILE_FAILURE_MAX_ATTEMPTS` | `5` | A dispatch that raises before a job exists is retried by later sweeps with exponential backoff (one interval, doubling, capped at 6 h) and abandoned after this many consecutive failures (commented once). Counted in `tracker_dispatch_failures`; a successful dispatch resets it. |
| `MERGE_SYNC_MODE` | `shadow` | Merge sync sweep (#279): `shadow` (the default) logs `merge_sync_would_record` and writes nothing, `on` records, `off` never starts the loop. Its GitHub calls are read-only and it never dispatches, comments or pushes — but it does WRITE here (`jobs.delivery_state`, `jobs.status` `completed → pr_merged`/`pr_closed`, `jobs.pr_url`, the embry0 issue closed on merge, healing-case rows), unattended, so it ships in shadow like every other unattended writer. Promote it to `on` after reading one sweep's `merge_sync_would_record` lines. **The mode gates only the sweep:** the `pull_request` webhook records through the same code in every mode, `off` included — a delivery is a fact that arrived, not an action embry0 chose to take. A value outside the three is logged `CRITICAL` (`merge_sync_mode_invalid`) and treated as `off`; it cannot stop startup. See `docs/webhooks.md`. |
| `REPO_RENAMES` | — | GitHub repos this deployment renamed, as a JSON object of old `owner/repo` to current `owner/repo`, e.g. `{"acme/old-name": "acme/new-name"}`. GitHub redirects an old URL, so it still opens, but it no longer equals the URL GitHub reports for the same PR, and merge sync matches on equality. With a rename configured, merge sync, the `pull_request` webhook and the healing ledger match a stored PR or issue URL under either slug, and an API key's [repository allowlist](api.md#repository-allowlist) matches either slug too; nothing rewrites stored rows. Renames are single-hop: map every old name straight to the current one (an entry pointing at a slug that is itself renamed is refused). Read at startup, by the orchestrator and by `embry0 merge-sync`; a value or entry that does not parse is logged as `repo_renames_invalid` and skipped, it cannot stop startup. Empty renames nothing. |
| `MERGE_SYNC_INTERVAL_SECONDS` | `900` | Seconds between sweeps (the first runs one minute after startup). `0` disables the loop. |
| `MERGE_SYNC_MAX_REQUESTS` | `60` | Most GitHub API requests one sweep may make. A sweep that runs out resumes from its keyset cursor on the next interval (in memory: a restart starts the pass from the oldest unsettled PR again). |
| `MERGE_SYNC_MAX_WRITES` | `200` | Most job rows one sweep may change before it stops and leaves the rest to the next one — the bound a request budget cannot give, since one listing request can yield many facts. An operator's `merge-sync backfill` is deliberate and is not write-budgeted. |
| `MERGE_SYNC_RATE_LIMIT_FLOOR` | `500` | The sweep stops as soon as GitHub reports fewer than this many requests left on the token (`X-RateLimit-Remaining`), or answers 403 / 429, leaving the quota to the pipeline. |
| `MERGE_SYNC_LIST_PAGES` | `1` | Pages (100 PRs, most recently updated first) listed per repo when looking for a PR that someone else opened from a job's branch. |
| `MERGE_SYNC_UNLINKED_LOOKBACK_DAYS` | `30` | Only repos with a code job younger than this and no PR URL are listed. Older history is the backfill's job (`python -m embry0.cli merge-sync backfill`). |
| `LINEAR_RECONCILE_STALE_TRIAGING_MINUTES` | `15` | The reconciler reopens Linear-tracked issues that have sat in `triaging` this long with no live job (the orchestrator died between claiming the issue and inserting the job). `0` disables. |
| `GITLAB_URL` | `https://gitlab.com` | GitLab origin. Set to your host for self-managed; `/api/v4` is appended automatically. Must be an `https://` URL with a hostname — the orchestrator refuses to start otherwise, because plaintext would send the `PRIVATE-TOKEN` in the clear and a scheme-less value builds a nonsense API base that silently falls back to github.com. A trailing slash is stripped; empty means the default. |
| `GITLAB_TOKEN` | — | GitLab access token. A `glpat-` PAT is sent as `PRIVATE-TOKEN`; an OAuth2 token (`gloas-`) as `Authorization: Bearer`. Empty disables the integration. |
| `GITLAB_TOKEN__<NAMESPACE>` | — | Per-namespace override, keyed on the **top-level group** (`acme/products/widgets` → `GITLAB_TOKEN__ACME`). Punctuation becomes `_`, so `my-group`, `my.group` and `my_group` all read `GITLAB_TOKEN__MY_GROUP`; an owner binding in the [credential registry](credentials.md#precedence) names one group exactly. |
| `GITLAB_WEBHOOK_SECRET` | — | Value GitLab sends in `X-Gitlab-Token`. Compared **verbatim** — it is a shared secret, not an HMAC like GitHub's or Linear's. |
| `GITLAB_REPO_MAP` | — | Optional JSON map of GitLab project path → target repo. Usually unnecessary: a GitLab project *is* the repo, so resolution defaults to identity. |
| `GITLAB_CA_BUNDLE` | — | Path **inside the orchestrator container** to a PEM bundle for a self-managed instance behind a private CA. Read once at startup and fanned out to all three clients that break without it — orchestrator `httpx`, the gitlab-proxy, and git inside every sandbox (which gets the system store *plus* this CA written to `/home/agent/.embry0/ca-bundle.pem`, so public hosts keep working). An unreadable path, or one whose contents are not a certificate, **refuses the boot** and names the path. Empty is correct for gitlab.com. |
| `GITLAB_CA_BUNDLE_HOST` | `/dev/null` | Compose-only companion: the PEM's path **on the host**, bind-mounted read-only at `/etc/embry0/gitlab-ca.pem`. Set both this and `GITLAB_CA_BUNDLE` (to that in-container path), or neither — this one in `infra/.env` (compose interpolation), `GITLAB_CA_BUNDLE` in the repo-root `.env` (the container's env, ADR 0005). The two failure modes differ: `GITLAB_CA_BUNDLE` alone refuses the boot (it reads the inert `/dev/null` mount), while this one alone is a silent no-op — the PEM is mounted, never read, and clones fail their handshake later. |
| `DEFAULT_FORGE` | `github` | Forge assumed for repos that were never registered in the repo registry. Empty (`DEFAULT_FORGE=`) refuses them: the job fails with `ERR_REPO_UNREGISTERED` before any sandbox is created, naming the repo and telling the operator to register it. Whatever its value, a **dispatch** to an unregistered repo is refused (#360): a tracker trigger (Linear, GitHub, GitLab), an issue dispatch through the API, an accepted watcher finding and a watcher tick all check the registry first — under every spelling `REPO_RENAMES` gives the repo, case-insensitively — and Linear says so on the ticket once. So the default forge only matters for a job submitted straight to `POST /jobs`. **Registration is manual, with two exceptions:** a GitHub delivery for an unregistered repo under an active organization whose `settings.auto_register` is true registers it under the organization's forge ([webhooks.md](webhooks.md#organization-webhooks-github)), and storing a QA config (`PUT /api/v1/repos/{repo}/-/qa-config`) registers its repo under `DEFAULT_FORGE`. Any other repo must be registered before its first job, via `POST /api/v1/repos` (`{"repo": "<path>", "forge": "gitlab"}`) or the MCP `repo_register` tool. With `DEFAULT_FORGE` empty, a registration that omits `forge` is refused with 422 rather than guessed, and storing a QA config no longer auto-registers (it would have to invent a forge) — register the repo first. |
| `ENVIRONMENT_SECRET_KEY` | — | Fernet key for encrypting env var secrets at rest |
| `API_KEY` | — | **Required** unless `AUTH_DEV_MODE=true` — bearer key for the orchestrator API. Startup refuses an empty value otherwise, `WEBHOOK_DEV_MODE` included. Generate with `python -c 'import secrets; print(secrets.token_hex(32))'`. |
| `PROXY_ADMIN_TOKEN` | — | Required, gates the credential proxies' admin endpoints. Generate with `python -c 'import secrets; print(secrets.token_urlsafe(32))'`. |
| `REGISTRY_AUTH_DIR` | — | **Set by compose, not `.env`.** Directory holding the `username` and `password` the `registry-auth-init` service generated for the in-stack registry, which refuses anonymous clients (#523). At startup the orchestrator writes that login into its docker CLI config (`$DOCKER_CONFIG`, else `~/.docker`) for the host of `IMAGE_REGISTRY`. DinD needs no credential: the CLI sends it with each pull and push. Set but unreadable, or set with `IMAGE_REGISTRY` empty, **refuses the boot**. Empty: no login is written. |
| `IMAGE_PINS_FILE` | — | **Set by compose, not `.env`.** The digests `init-push-images` recorded as it pushed the embry0 images, one `<name>:<tag> <digest>` per line (#523). Installed at startup; from then on each pinned image launches as `<registry>/<name>:<tag>@<digest>`, so an image pushed later under the same tag is never what runs. A missing or malformed file, or one without a pin for `embry0-proxy:latest` and every builtin sandbox image, **refuses the boot**. Empty: images run by tag, and startup warns `image_pins_not_configured` when `IMAGE_REGISTRY` is set. |
| `SKILLS_STORE_PATH` | `/skills` | Where the orchestrator syncs [skill sources](api.md#skills) to: `/skills/<source_id>/<resolved_sha>/` plus a `/skills/<source_id>/current` pointer. Compose mounts the `skills-store` volume here in the orchestrator (read-write) and at the same path in `dind` (read-only). Leave it at the default under compose |
| `SKILLS_STORE_DAEMON_PATH` | same as `SKILLS_STORE_PATH` | The same store as the sandbox daemon sees it: the source path of each sandbox's read-only bind mount at `/opt/embry0/skills/<id>`. Under compose `dind` mounts the volume at `/skills`, so the default holds. Under `AGENT_RUNTIME=rootless` set it to the host directory the rootless daemon sees ([provisioning.md](ops/provisioning.md#10-a-rootless-sandbox-daemon)) |
| `SKILLS_PATH_ROOT` | — | The directory, inside the orchestrator container, that a `path` [skill source](api.md#skills) must resolve under (symlinks resolved first); a source outside it fails its sync. Unset refuses every `path` source. Compose mounts no such directory: bind-mount the host directory that holds the skills into the orchestrator with a compose override, and set this to its in-container path |
| `OFFHOST_BACKUP_S3_PATH` | — | `<bucket>/<prefix>` the `offhost-backup` compose service (profile `offhost-backup`) copies the Postgres dumps and every MinIO bucket to, off the host. Compose interpolation (`infra/.env`, or the root `.env` with `embry0 start`), passed to that service and to the orchestrator; set, the orchestrator reports `embry0_offhost_backup_enabled 1`, which arms the staleness alert. Set it together with the profile. See [backup-restore.md](ops/backup-restore.md#off-host-copy) |
| `OFFHOST_BACKUP_S3_ENDPOINT` | — | The bucket's S3 endpoint URL; empty for AWS. Compose interpolation only, like the rest of `OFFHOST_BACKUP_*` below |
| `OFFHOST_BACKUP_S3_PROVIDER` | `Other` | rclone's S3 provider name (`AWS`, `Cloudflare`, `Wasabi`, `Minio`, ...); `Other` works for most S3-compatible servers |
| `OFFHOST_BACKUP_S3_REGION` | — | Region, for providers that need one |
| `OFFHOST_BACKUP_S3_ACCESS_KEY_ID` | — | Access key for the bucket: list, read and write on the path, no delete |
| `OFFHOST_BACKUP_S3_SECRET_ACCESS_KEY` | — | Its secret |
| `OFFHOST_BACKUP_INTERVAL_SECONDS` | `3600` | Seconds between passes. The staleness alert (28 h) assumes daily dumps and this default |
| `OFFHOST_BACKUP_STATUS_DIR` | `/run/embry0/offhost-backup` | **Leave unset.** Where the orchestrator reads the service's status volume; compose mounts it at this default |
| `PAUSED_JOB_TTL_HOURS` | `48` | Hours before a paused job's sandbox is expired |
| `VOLUME_REAPER_ENABLED` | `true` | DinD volume reaper (#274): a sweep at startup and every `VOLUME_REAPER_INTERVAL_SECONDS` that removes per-job QA volumes whose owning job is terminal or has no `jobs` row. Ownership is read from the `embry0.managed` / `embry0.volume_scope` / `embry0.job_id` labels stamped at volume creation; volumes of live jobs, per-repo volumes and anything embry0 did not create are never touched, and removal never uses `--force`. **Instance scoping (not a setting):** every volume is also stamped `embry0.instance=<id>`, where the id is derived at startup from PostgreSQL's cluster `system_identifier` plus the database name (`embry0/storage/instance_id.py`; logged as `volume_instance_id_resolved`). The reaper ignores any labelled volume whose id differs, so an orchestrator booted against an empty, rebuilt or wrong database — or a second stack on the same daemon — removes nothing. The id survives restarts, redeploys and an in-place `psql` restore; a cluster re-created by `initdb` (including `pg_upgrade`) gets a new id, after which volumes stamped with the old one are left alone and must be pruned by hand |
| `VOLUME_REAPER_DRY_RUN` | `false` | Log `volume_reaper_would_remove` (volume, job_id, reason) for each candidate and remove nothing |
| `VOLUME_REAPER_INTERVAL_SECONDS` | `3600` | Seconds between sweeps (minimum 60) |
| `VOLUME_REAPER_ADOPT_LEGACY_NAMES` | `false` | Also claim unlabelled volumes named exactly `embry0-qa-vol-job-<12 hex>` — those created before ownership labels existed. Enable once (ideally with dry-run first) to drain that backlog, then unset |
| `VOLUME_REAPER_UNKNOWN_OWNER_GRACE_MINUTES` | `60` | A volume whose owning job has no `jobs` row is kept until it is this old |
| `JOB_LOG_RETENTION_DAYS` | unset (keep forever) | Code retention for job events ([ADR 0017](adr/0017-code-retention.md), [SECURITY.md](../SECURITY.md#data-retention)). Set, a sweep at startup and then daily rewrites the events of ended jobs that are older than this many days: in a `tool_call`, the `Write` `content`, `Edit` `old_string` and `new_string`, `MultiEdit` `edits`, `NotebookEdit` `new_source` and `Bash` `command` (and a `summary` that repeats them); in a `tool_result`, its `content`, whatever the tool. Each becomes `[removed by job log retention]`, and the event gains `redacted`: the tool name, the file path, and the bytes and SHA-256 of each removed field. Read, Grep and Glob inputs, agent text and thinking, costs and the job's summary and status stay. Saved agent sessions are left to `AGENT_SESSION_RETENTION_DAYS`. Idempotent; logs `job_log_retention_swept` with the counts. Preview a value first: `GET /api/v1/admin/retention/preview?job_log_days=N` ([api.md](api.md#retention-preview-admin)). 1 to 3650 |
| `AGENT_SESSION_RETENTION_DAYS` | unset (keep forever) | Code retention for saved agent sessions (`agent_sessions`, [ADR 0017](adr/0017-code-retention.md)). A session is an agent's whole conversation, for a Claude subscription the CLI's session file with every tool input and result uncapped. Set, a sweep at startup and then daily deletes the sessions of ended jobs last used more than this many days ago; sessions of jobs still live (running, paused, awaiting input) stay. What it costs: a pull request comment follow-up on such a job starts a fresh developer session instead of resuming the one that wrote the pull request, which is why this is a setting of its own. Logs `agent_session_retention_swept` with the counts. Preview a value first: `GET /api/v1/admin/retention/preview?agent_session_days=N`. 1 to 3650 |
| `QA_IMAGE_RETENTION_DAYS` | unset (keep forever) | Code retention for pre-built QA images and per-repo warm volumes ([ADR 0017](adr/0017-code-retention.md)), each a full checkout of a repository, `.git` included. Set, a sweep at startup and then daily removes from the sandbox daemon every image named `embry0-qa-*` by a tag or a digest (a bake whose tags a later bake took keeps its digest) and every per-repo volume this deployment labelled (`embry0.instance`) that has not been used for this many days. An image counts as used until a newer image of its repository was recorded, or from its own build when nothing newer exists (a bake that failed after its commit, and has no `qa_image_tags` row, was never used); a volume counts as used whenever a QA job asks for it (`qa_volume_state.last_warmed_at` of the row written for that volume), or from its creation when no row names it. A per-repo volume whose name is not the one this release gives its repository (`embry0-qa-vol-per-repo-<hash>`) is never mounted again, so it goes once older than this many days from its creation even while its repository has a live job. It removes every per-repository Maven cache (`embry0-maven-vol-*`, `embry0.volume_scope=maven`) this deployment labelled once it is older than this many days, counted from its creation, unless a job of its repository is live or a container mounts it. Never removed: the image an active `qa_image_tags` row names, an image any container (running or stopped) was started from, a volume a container mounts, the volume of a repo with a job that has not ended. Not recognised, so kept: an image left with no tag and no digest (an unpushed bake whose tag a later bake of its repository took in the same minute). Removal never uses `--force`. Copies in the in-stack registry are not touched. Logs `qa_image_retention_swept` with the counts. Preview a value first: `GET /api/v1/admin/retention/preview?qa_image_days=N`. 1 to 3650 |

### Context audit

The context audit's caps are keys of the settings document's `budget` section now ([its keys](#settings-reference)), an organization's layer over the deployment's: `context_audit_job_usd`, each job's hard cap, and `context_audit_max_jobs_per_tick`. Whether and how often a repository is audited, which files it reads and how the schedule paces the forge are its own `context_audit` section, which no variable ever set: `days`, `open_prs`, `files` and `exclude_dirs`, which an organization's layer and a repository's may set, and the deployment's `check_minutes`, `read_concurrency` and `rate_reserve_percent` ([turning it on](context-audit.md#turning-it-on), [choosing the files](context-audit.md#choosing-the-files)). The schedule reads both sections at every tick. The schedule is off until `context_audit.days` is set for a repository, by its organization, itself or the deployment.

### Leads

The leads policy is the `leads` section of the [settings document](#settings-document) now ([its keys](#settings-reference)): whether the finders run, which ones and how often, how many new leads each adds a day, and which backlog tickets are offered and asked. Leads are **off by default**: a new deployment turns them on with `leads.enabled: true`. A deployment that existed before keeps them on, since leads ran on every deployment that left `LEADS_ENABLED` unset: the first start of the release that added the section writes `enabled: true` when `LEADS_ENABLED` is not set and the deployment held a registered repository, a job or a lead a finder stored before that release first started ([leads.md](leads.md#turning-leads-on)). A new deployment held none: its tables did not exist yet.

### Scout

The scout's policy is the `scout` section of the [settings document](#settings-document) now ([its keys](#settings-reference)): which templates run, how many jobs are out at once and start in a day, each job's hard cap, how often a repository is scouted again and how many leads a job adds. The model its jobs are pinned to is `background_models.scout`, off until a model is named for it ([background models](providers.md#background-models)). The repositories it reads are `background.scout`, off until a repository, an organization or the deployment is enrolled ([which repositories](#which-repositories-background-features-read)).

| Variable | Default | Description |
|----------|---------|-------------|

### Proposal and job briefs

Both loops are one brief writer (`embry0/services/brief_writer.py`), each writing at most 3 briefs every 60 s, constants. Each tick reads its model from one snapshot of the settings document ([background models](providers.md#background-models)) and its voice from an agent definition, so a change to either needs no restart.

**A brief's voice is an agent definition; its format is embry0's.** A brief's request is a voice, then a format. The voice says who the brief speaks to and how: its language, tone and style. It is the system prompt of the built-in agent `proposal-brief` or `job-brief`. Change it like any agent's: on the Agents page (under *Background writers*), with `PUT /api/v1/agents/{type}` (`{"system_prompt": "..."}`), or with the MCP tools `agent_get`, `agent_update` and `agent_reset`.

- **The format stays embry0's.** The answer's JSON keys, their lengths and the rules the parser holds it to are added after every voice, so a voice in German still gets answers embry0 reads. A voice that defines one of those keys, a quoted key and a colon such as `"title": ...`, is refused with 422. Anything else is accepted: a voice may name JSON, quote a word or carry a glossary, and the format that follows it overrides whatever else it says about the answer.
- **An edit rewrites the briefs already written**, a few a tick after any missing or stale one, within the per-tick count and the budget caps. Each brief records the prompt it was written with. A brief written before the voices records none, which stands for the prompt sent then, so a release that rewords the shipped voice rewrites none of them while the row still holds the voice. Every brief stays shown until its rewrite replaces it.
- **No voice falls back to the shipped one.** A definition with an empty voice, or none, writes with the voice the release ships, and `agent_reset` puts that voice back.
- **A name the deployment already used stays its own.** An agent the deployment made itself as `proposal-brief` or `job-brief` before this release keeps its prompt and still runs in jobs. The seeder leaves it, `agent_reset` refuses it, and the brief writer writes with the shipped voice and logs `brief_voice_name_taken` once. To edit the voice, make that agent again under another name and delete it: the next start seeds the voice.
- **The voices are the deployment's.** An organization cannot have its own.
- **They run in no job** (`runs_in_jobs` false on their rows). They are not pipeline steps, not per-agent models on the job form, and not guild characters, and their own model is not read: a brief runs on `background_models.proposal_brief` or `job_brief`.

| Variable | Default | Description |
|----------|---------|-------------|

### Slop-O-Meter

How the [Slop-O-Meter](slop-meter.md) scores, how often it reads and how hard it reads the forge are the settings document's `slop_meter` section ([the reference below](#slop_meter)); the variables left are the process's own limits.

| Variable | Default | Description |
|----------|---------|-------------|
| `SLOP_METER_CATCHUP_SECONDS` | `300` | How soon the meter comes back while a repository's history is still being read |
| `SLOP_METER_DATA_PATH` | `/data/embry0/slop-meter` | Where the meter keeps a bare mirror of each repository, inside the orchestrator's data volume |
| `SLOP_METER_GIT_TIMEOUT_SECONDS` | `900` | The longest one git clone or fetch of a mirror may take |
| `SLOP_METER_COMMITS_PER_TICK` / `SLOP_METER_EVENT_PAGES` / `SLOP_METER_REVIEWS_PER_TICK` / `SLOP_METER_LOGINS_PER_TICK` | `5000` / `10` / `50` / `20` | What one tick reads at most per repository: commits of its history, pages of forge events, pull requests' reviews, and logins mapped to commit emails. A larger history, or more events, is read over several ticks, and the repository is scored once all of it is read |
| `SLOP_METER_JUDGMENTS_PER_TICK` | `5` | Outlier commits per repository one tick asks the model to judge (`background_models.slop_judge`, else its default); `0`, or no model, leaves them unjudged and the score provisional |

### Watched stacks (#378)

What embry0 watches is a **row per stack** in `watcher_stacks`, not a set of
env vars: `repo` (the scope key every watcher table already uses), its LogQL,
which tracker its findings are filed into, and `settings` — **overrides
only**, so an absent key inherits the deployment's default: the settings
document's [`watcher` section](#watcher) for `auto_accept*` and
`skip_known_hours` (#738), the `WATCHER_*` variable below for the rest.

```
GET    /api/v1/watcher/stacks                 # every stack + the overridable keys
PUT    /api/v1/watcher/stacks/{owner}/{name}  # create or replace (admin; see below for a key with an allowlist)
DELETE /api/v1/watcher/stacks/{owner}/{name}  # stop watching (admin); its runs, signatures and cases stay
```

What a stack reads, where it files and what it spends are the deployment's: an
API key with a [repository allowlist](api.md#repository-allowlist) creates no
stack (nor runs the organization's `watch` action), and on one an admin made
for its repository keeps `logql`, `tracker`, `tracker_target` and these
settings as stored: `deploy_logql`, `context_proxy_container_allowlist`,
`interval_seconds`, `job_budget_usd`, `job_timeout_seconds`,
`max_full_cap_analyses_per_day`, `max_log_lines`, `max_lookback_seconds`,
`skip_known_hours`, `skip_unchanged_mode` and every `auto_accept*` (403
naming the deployment otherwise). It changes `enabled` and the repository's
settings: `min_log_lines`, `max_open_proposals`, `max_deferred_findings`,
`proposal_window_days`, `spike_factor`, `spike_min_count`,
`regression_silence_seconds`, `log_clustering_mode` and `signature_masks`.

A deployment upgrading from the env-var watcher seeds its stack from
`WATCHER_REPO` / `WATCHER_LOGQL` / `WATCHER_LINEAR_*` at startup, **once, and
only while the table is empty** — after that the table is the source of truth
and re-seeding would resurrect a stack someone deleted. The `WATCHER_*`
settings below and the `watcher` section remain the defaults every stack
inherits.

Whether a stack's drafts are accepted without a person, the bar they must
clear, and how long a log signature an analysis found clean is held are the
settings document's `watcher` section, the deployment's alone. Each watcher
reads it on every tick, so a change needs no restart; a stack that sets one
of its keys keeps its own value, checked with the section's bounds. See
[self-watching.md](self-watching.md#accepting-a-finding-without-a-person).

A change to a stack needs no restart (#746). Each watcher reads its
stack's row before every tick, so a changed setting, `logql`, tracker or
target applies to its next tick, and a changed `interval_seconds` sets the
wait after that tick. Every minute the orchestrator also looks at the table:
a stack added or enabled since starts ticking, and the watcher of one
disabled or deleted stops, after the tick it is running, if any. The
stopped stack's metrics go with it, and a tick started by hand that checked
the stack before it stopped runs nothing. A row that cannot be read keeps
what was last read, so a database blip neither stops nor starts a stack; a
stack not running whose row cannot be read is logged critical
(`watcher_stack_unreadable`), once while it stays so.

An unknown key in `settings` is dropped on write and echoed back as
`ignored_settings`, so a typo cannot become configuration nothing reads.

One key has no `WATCHER_*` default: `signature_masks`, a list of
`{"pattern", "replacement"}` that masks a record-id format only that
stack's logs carry, so its lines stop becoming one log signature per id.
The built-in masks it adds to live in code
(`embry0/services/log_signatures.py`). A stack's masks apply first, at most
50 of them, each pattern a Python regular expression of at most 500
characters, matched in time linear in the line (no look-around or
back-references); every tick reads them, so a change needs no restart. See
[self-watching.md](self-watching.md#signature-masks).

| Variable | Default | Description |
|----------|---------|-------------|
| `WATCHER_ENABLED` | `false` | Start the scheduled log-watcher/proposer loop (Loki scan → analysis job → draft ticket). The ticket is filed through the stack's **draft filer** (`embry0/services/draft_filers.py`): a Linear team today, or a GitHub repo for a stack whose tracker is GitHub Issues. Filing never applies the trigger label — that is the human's acceptance step. |
| `WATCHER_LOGQL` | — | LogQL selecting the watched stack's error lines, e.g. `{compose_project="my-stack"} \|~ "(?i)(error\|exception\|traceback)" \| regexp "^\\S+\\s+(?P<lvl>TRACE\|DEBUG\|INFO\|TRC\|DBG\|INF)\\s" \| lvl = ""`. The `\|~` match is on the message **body**, so without the trailing stage expression it also selects DEBUG/INFO lines that merely contain the word "error" — 17.6% of the stream as measured on a production stack (#368). The `regexp` stage drops those by **level**; unlevelled lines (nginx, Java stack frames, Postgres continuation SQL — 54% of what survives, and mostly genuine) are kept, because a `regexp` stage that does not match sets no labels and no `__error__`, so `lvl = ""` passes them through. `embry0/services/log_levels.py` applies the same rule in-process, so a DEBUG/INFO/TRACE line never reaches the analysis prompt even if this value omits the stage. **Needed when `WATCHER_ENABLED=true`** — there is no code default. Write plain double quotes in `.env`: a backslash-escaped quote reaches Loki verbatim and draws `400`. Probed against Loki when the watcher starts, together with `WATCHER_DEPLOY_LOGQL`, and again every interval while unhealthy. A fault never stops the orchestrator (the watcher is optional): it logs CRITICAL, turns `GET /api/v1/health/ready` `degraded`, and **stops the ticks** until a probe passes — no restart needed once fixed. `checks.watcher` says which fault: `missing_logql` (unset/blank, `watcher_logql_missing`), `invalid_logql` (Loki answered 400/422, `watcher_logql_invalid`), `loki_misconfigured` (any other 4xx — wrong `WATCHER_LOKI_URL`, not a Loki, or auth; `watcher_loki_misconfigured`), `tick_unrecordable` (the tick-attempt mark could not be written three times in a row, so no tick runs — check the database and the `watcher_tick_attempts` table; `watcher_tick_attempt_unrecorded`). A fault in `WATCHER_DEPLOY_LOGQL` alone alarms and degrades but does not stop ticks, since deploy markers are a fail-open briefing section. An unreachable Loki (connection error, timeout, 429, 5xx) only warns (`unverified`, readiness unaffected) and ticking continues. |
| `WATCHER_STARTUP_DELAY_SECONDS` | `90` | The first tick after a start is scheduled from the last **recorded** tick (`watcher_runs.created_at`, any action, manual ticks included) and the last tick **attempt** (`watcher_tick_attempts`, written when a scheduled tick starts), not from process start. If a tick is overdue it runs this long after start — so a deploy does not compete with an analysis job and the startup LogQL probe has a verdict; otherwise it runs when `WATCHER_INTERVAL_SECONDS` (default `3600`) since the newer of the two has elapsed. A restart therefore never moves two ticks further apart than interval + this delay (for a process that lives longer than the delay), and a crash loop starts at most one analysis job per interval, because a tick killed mid-analysis still left its attempt mark. If the marks cannot be read, or the attempt cannot be written, the loop waits a full interval without ticking; three unwritable marks in a row turn `checks.watcher` `tick_unrecordable` and degrade readiness. |
| `WATCHER_JOB_BUDGET_USD` | `2.0` | Per-job cap for one watcher analysis job. Always enforced as a hard stop (`ERR_BUDGET_OVERRUN`) regardless of `budget.overrun_mode`, and still bounded by the fleet per-job cap. Checked between agent turns, so worst case is the cap plus one full turn (#330). `0`, non-finite or invalid values fall back to the default — never "unlimited". |
| `WATCHER_MAX_LOOKBACK_SECONDS` | `21600` | A tick's Loki window starts where the last **analysed** window ended (`no_issue` / `proposed` / `skipped_duplicate`), so analysis duration and skipped or errored ticks leave no hole; this bounds how far back that can reach (never below one `WATCHER_INTERVAL_SECONDS`). Time left out is recorded on the run row as `unanalysed_seconds`. Windows are contiguous in **time** only: the excerpt is still the newest `WATCHER_MAX_LOG_LINES` matches, so a widened window over the cap drops its oldest lines (`log_lines_truncated` on the row). Quiet ticks do not advance the window, so it grows each quiet tick until it holds `WATCHER_MIN_LOG_LINES`, then one analysis covers the stretch; past the look-back it is a sliding window of this length. A quiet tick still counts as a **verdict** for the dead-man gauge (`embry0_watcher_last_verdict_tick_timestamp_seconds`, so `Embry0WatcherNoVerdict3h`) without touching the analysed one: a stack that logs nothing is the loop finding nothing. A LogQL that matches nothing forever is `Embry0WatcherOnlyQuiet2d`'s to catch. |
| `LOG_CLUSTERING_MODE` | `shadow` | Deterministic log-signature clustering (#289). `off` / `shadow` / `on`. `shadow` clusters, persists and logs but leaves the raw tail in the prompt so the agent's own grouping stays in effect and the two can be compared; `on` replaces the tail with the ranked cluster table. An unrecognised value reads as `off` — a typo must not silently change what the model is shown. The persisted history also feeds the signature dedupe (#290) and the watcher section's `skip_unchanged_mode`, so `off` disables both. |
| `LOG_REDACTION_FIELDS` | — | Comma-separated payload field names whose **values** are personal data in the watched stack's logs, e.g. `phone,customer_name` (#294). Matched as whole key names, case-insensitively, in `key=value`, `key: value` and `"key": "value"` shapes. Everything sent to a model provider or filed in a tracker is already redacted by `embry0/safety/redaction.py` — the watcher's analysis task (briefing and excerpts), its draft tickets, context-proxy results (watcher and developer alike), the evidence and review prompts, and every line `GET /api/v1/logs/query` returns (the Logs page and the MCP `logs_query` tool): known token formats, auth headers, URL credentials, secret-named fields, e-mail addresses, any long opaque run, and the process's own secrets. This adds the operator's own fields; the orchestrator reads it at startup and the context proxy receives it at launch. Agent stderr diagnostics keep the secrets-only rules. Regex-based, so not a guarantee. |
| `WATCHER_SPIKE_FACTOR` / `WATCHER_SPIKE_MIN_COUNT` | `3.0` / `10` | How much louder than its previous window a signature must be to count as spiking, and the absolute floor it must also clear. Both are needed: log volume is bursty, and without the floor a signature going from 1 line to 3 reads as a 3x emergency. Per-deployment today; #297 moves the watcher's config into the DB per repo and these go with it. |
| `WATCHER_REGRESSION_SILENCE_SECONDS` | `21600` | How long a signature must be absent before its return counts as a regression rather than a gap. Six hours is six missed hourly ticks. |
| `CONFIRM_HEALED_ENABLED` | `true` | After a case's deploy marker, count its signature and record a `healed` / `not_healed` / `inconclusive` verdict with the counts behind it (#312). **On** rather than shadow, unlike every other autonomy stage, because it only reads the ledger and comments on the ticket — its one ledger write besides the verdict is sending a `not_healed` case back to `tracked`, at most once per case (#451), where a person accepts the retry or closes the case (#658); it dispatches nothing. The observation window is scaled to the rate the signature ran at *before* the fix — a signature at 500/h settles in 15 minutes, one at 3/day needs days — so silence is only read as a fix when silence would be surprising. Below a rate at which even 7 days would not expect 3 occurrences the verdict is `inconclusive`, never `healed`. Runs for out-of-band fixes too, since it keys on `deployed_at` rather than on who merged. |
| `CONFIRM_HEALED_INTERVAL_SECONDS` / `CONFIRM_HEALED_STARTUP_DELAY_SECONDS` | `1800` / `120` | Sweep cadence. Every write carries an `event_key` derived from the case, its deploy anchor and the verdict, so a sweep that runs twice over unchanged state writes once — the interval is safe to shorten. |
| `MERGE_APPROVAL_MODE` | `dry_run` | Merge approvals (#319 phase 2). A completed job's PR on an enabled repo is asked about in the chat the operator chooses; a reply relayed through the `merge_decide` MCP tool is re-checked here (approval chat, PR head sha unchanged since the ask, every CI check green, verification gate not blocking, GitHub mergeable) and then squash-merged pinned to that sha. `dry_run` runs every check and records "would merge" with no GitHub write; `on` merges; anything else is `dry_run`. Refusals for CI, the gate or mergeability leave the ask `pending`, answerable again; a moved head makes it `stale` and posts a fresh ask. Denylisted paths (migrations, auth, infra, CI, dependencies, secrets) are flagged in the ask but do not block — the denylist stops machine merges, and this is a human's. See `docs/merge-approvals.md`. |
| `MERGE_APPROVAL_REPOS` | — | Comma-separated `owner/repo` whose PRs are asked about, e.g. `acme/backend,acme/frontend`. Empty asks about no PR at all; startup logs `merge_approvals_no_repos` so a deployment cannot lose its asks silently. |
| `MERGE_APPROVAL_CHAT_ID` | — | The only chat whose answers count. Empty refuses every decision. |
| `MERGE_APPROVAL_CI_WAIT_MINUTES` | `45` | An ask is posted once its commit's CI settles, so its recommendation reads real CI; after this long it is posted anyway, saying CI is still running. |
| `MERGE_APPROVAL_EXPIRY_DAYS` | `7` | An unanswered ask retires as `expired` after this long; one whose PR is merged or closed on GitHub retires as `closed` at once. |
| `MERGE_APPROVAL_SWEEP_SECONDS` | `60` | How often the sweep posts settled asks and retires stale ones. Posted asks are rechecked at most every 10 minutes. |
| `WATCHER_DEPLOY_LOGQL` | — | LogQL whose every matching line is one deploy marker in the analysis briefing, e.g. `{job="my-stack-deploy"}`; a `deployed <sha>: <services>` line also anchors healing cases to the deploy that shipped their fix. No code default (#527): which lines mark a deploy is deployment-specific. Empty skips the briefing section and the deploy sync, and is not probed. A watched stack can override it with its `deploy_logql` setting. |

A stack that includes embry0's own logs needs a different selector and is covered by the recursion guard: [`docs/self-watching.md`](self-watching.md).

### Single sign-on (SSO)

| Variable | Default | Description |
|----------|---------|-------------|
| `AUTH0_ISSUER` | — | Auth0 SSO (RAV-1069): tenant issuer URL. All six SSO vars are all-or-nothing — a partial set refuses startup |
| `AUTH0_CLIENT_ID` / `AUTH0_CLIENT_SECRET` | — | Confidential-client credentials on your Auth0 tenant |
| `SESSION_SECRET` | — | Signs the SSO session cookie (>=32 chars); rotation logs everyone out |
| `SSO_PUBLIC_ORIGIN` | — | Public dashboard origin, e.g. `https://embry0.example.com` |
| `DASHBOARD_PUBLIC_HOSTNAME` | — | Compose-only, set in **`infra/.env`** (compose interpolation, never the root `.env`): the public dashboard's hostname, e.g. `embry0.example.com` — the host part of `SSO_PUBLIC_ORIGIN`, with no scheme, port or path. The frontend renders a dedicated nginx vhost for exactly that Host: `/api/v1/webhook*`, `/api/v1/telegram/*` and `/api/v1/internal/*` return 404, `X-Forwarded-Proto` is `https`, and it sends CSP and HSTS. Unset means no public vhost, so every Host gets the LAN vhost without that hardening. The same value renders the dashboard tunnel's ingress (`cloudflared-dashboard`, profile `dashboard-tunnel`), which **refuses to start** while it is unset or invalid, and is the CNAME `provision.sh` creates. A value that is not one plain hostname stops the frontend container at start. Applied by `infra/deploy.sh frontend` and `docker compose --profile dashboard-tunnel up -d cloudflared-dashboard`. See [sso.md](sso.md#ingress) |
| `SSO_ROLES_CLAIM` | — | ID-token claim carrying the Auth0 roles, e.g. `https://example.com/roles`. Deployment-specific, so it has no default and is one of the all-or-nothing fields (#393): a claim that does not match what the tenant stamps yields no roles for every user, and default-deny then refuses them all silently. Must be on the ID token, not the access token |
| `SSO_SESSION_MAX_AGE_SECONDS` | `43200` | Absolute session lifetime (12h) |

See `.env.example` for the complete list.

Unknown variables are ignored rather than rejected (the env is shared with Docker and the shell), so at startup — and in `embry0 config` — a variable that near-misses a setting is flagged as `unknown_env_var name=AUTH_DEV_MOD did_you_mean=AUTH_DEV_MODE`; it is a warning only and never blocks boot.

`embry0 config` masks every credential setting, and so does a config object written to a log. A secret shorter than 24 characters is shown as `****`; a longer one keeps its first and last four characters, enough to tell two tokens apart. An unset secret is shown empty. Any URL keeps its scheme, host, port and path but not its user or password, since a token is often written as the bare user (`DATABASE_URL=postgresql://****@postgres:5432/embry0`), and query parameters such as `password=`, `token=` or `sig=` are masked too. A configuration that does not load names each variable and why, never its value.

### Variables no longer read

Each of these set a feature's policy before the feature moved into a document stored in the database, and was imported into it once, at the first start of the release that moved it. That import is gone: none of them is read any more. While one is still set, startup logs `settings_env_retired` naming it (never its value) and `embry0 config` says where its setting lives now; remove it from `.env`. The list is `embry0/config_retired.py`.

**Upgrading from before the settings document.** The imports also carried state no variable names, which nothing reads now: a `budget_config` row a person saved (its caps), the repositories the scout and the Slop-O-Meter read before their enrollment became explicit, and leads running by default on a deployment that existed before (`leads.enabled`, which defaults to `false` now). A deployment that has not started the last release carrying the imports (the build of `main` just before #168 retired them) must start it once before this one: its first start imports whatever the deployment's earlier releases had not. Otherwise the caps read as the `budget` section's defaults, nothing is enrolled, and leads are off. This release says so at startup: when the deployment document's import ledger has no mark of the budget's import while a `budget_config` row exists, or none of the meter's (the scout's) enrollment while the meter (the scout) keeps rows, it logs `settings_upgrade_skipped` at error level and writes the audit row `settings.upgrade.flagged`, at every start until the keys are set by hand in a document only a key with no repository allowlist writes: one of the five budget keys in the deployment's document, `background.slop_meter` (`background.scout`) in the deployment's document or an organization's layer. A repository's layer does not count: a key limited to that repository writes it. Meanwhile the meter removes nothing it kept until `background.slop_meter` is set there; `false` at the deployment counts, and lets it remove what it kept a week later. A start that finds nothing to import (a new deployment, or keys set by hand) writes the import's marks into the ledger, so removing those keys later reports nothing and holds nothing.

| Variable | What it set lives in |
|----------|----------------------|
| `ASK_USER_ROUNDS_CAP` | the settings document's agent_questions.rounds_cap |
| `USER_RETRY_ROUNDS_CAP` | the settings document's agent_questions.retry_rounds_cap |
| `ASKS_ENABLED` | the settings document's asks.enabled |
| `ASK_HOURS` | the settings document's asks.hours |
| `ASK_WEEKDAYS` | the settings document's asks.weekdays |
| `ASK_TIMEZONE` | the settings document's asks.timezone |
| `ASK_REMIND_HOURS` | the settings document's asks.remind_hours |
| `ASK_EXPIRE_DAYS` | the settings document's asks.expire_days |
| `ASK_MAX_OPEN_PER_PERSON` | the settings document's asks.max_open_per_person |
| `ASK_TICK_SECONDS` | the settings document's asks.tick_seconds |
| `CONTEXT_AUDIT_LOCAL_MODEL` | the settings document's background_models.context_audit |
| `SCOUT_MODEL` | the settings document's background_models.scout |
| `PROPOSAL_BRIEF_MODEL` | the settings document's background_models.proposal_brief |
| `JOB_BRIEF_MODEL` | the settings document's background_models.job_brief |
| `MAX_BUDGET_USD` | the settings document's budget.max_budget_per_job_usd |
| `DAILY_BUDGET_CAP_USD` | the settings document's budget.daily_cap_usd |
| `MONTHLY_BUDGET_CAP_USD` | the settings document's budget.monthly_cap_usd |
| `RATE_LIMIT_PER_AUTHOR_PER_HOUR` | the settings document's budget.rate_limit_per_author_per_hour |
| `BUDGET_OVERRUN_MODE` | the settings document's budget.overrun_mode |
| `CONTEXT_AUDIT_JOB_BUDGET_USD` | the settings document's budget.context_audit_job_usd, area_map_job_usd and fix_job_usd |
| `CONTEXT_AUDIT_MAX_JOBS_PER_TICK` | the settings document's budget.context_audit_max_jobs_per_tick |
| `LEADS_ENABLED` | the settings document's leads.enabled |
| `LEADS_FINDERS` | the settings document's leads.finders |
| `LEADS_INTERVAL_HOURS` | the settings document's leads.interval_hours |
| `LEADS_BACKLOG_INTERVAL_HOURS` | the settings document's leads.backlog_interval_hours |
| `LEADS_MAX_NEW_PER_REPO_PER_DAY` | the settings document's leads.max_new_per_repo_per_day |
| `LEADS_REVIEW_STALE_DAYS` | the settings document's leads.review_stale_days |
| `LEADS_FLAKY_COMMITS` | the settings document's leads.flaky_commits |
| `LEADS_TICKET_MIN_SCORE` | the settings document's leads.offer_min |
| `PROPOSALS_TICKET_MIN_READINESS` | the settings document's leads.ask_min |
| `SCOUT_TEMPLATES` | the settings document's scout.templates |
| `SCOUT_MAX_IN_FLIGHT` | the settings document's scout.max_in_flight |
| `SCOUT_REVISIT_HOURS` | the settings document's scout.revisit_hours |
| `SCOUT_MAX_LEADS_PER_JOB` | the settings document's scout.max_leads_per_job |
| `SCOUT_REPOS` | background.scout in the settings document (each repository, organization or the deployment) |
| `SCOUT_EXCLUDE` | background.scout in the settings document (each repository, organization or the deployment) |
| `SLOP_METER_INTERVAL_SECONDS` | the settings document's slop_meter.enabled and interval_hours |
| `SLOP_METER_API_CALLS_PER_TICK` | the settings document's slop_meter.api_calls_per_tick |
| `SLOP_METER_RATE_RESERVE` | the settings document's slop_meter.rate_reserve |
| `SLOP_METER_REPOS` | background.slop_meter in the settings document (each repository, organization or the deployment) |
| `SLOP_METER_EXCLUDE` | background.slop_meter in the settings document (each repository, organization or the deployment) |
| `WATCHER_AUTO_ACCEPT` | the settings document's watcher.auto_accept |
| `WATCHER_AUTO_ACCEPT_AFTER_HOURS` | the settings document's watcher.auto_accept_after_hours |
| `WATCHER_AUTO_ACCEPT_MIN_SEVERITY` | the settings document's watcher.auto_accept_min_severity |
| `WATCHER_AUTO_ACCEPT_MIN_OCCURRENCES` | the settings document's watcher.auto_accept_min_occurrences |
| `WATCHER_AUTO_ACCEPT_MAX_PER_DAY` | the settings document's watcher.auto_accept_max_per_day |
| `WATCHER_SKIP_KNOWN_HOURS` | the settings document's watcher.skip_known_hours |
| `WATCHER_SKIP_UNCHANGED_MODE` | the settings document's watcher.skip_unchanged_mode |
| `OPENAI_COMPATIBLE_PROVIDERS` | the provider catalogue's providers.<name>.enabled |
| `OPENROUTER_CATALOG_REFRESH_HOURS` | the provider catalogue's openrouter.refresh_hours |
| `LOCAL_LLM_SLOT_WAIT_SECONDS` | the settings document's local_models.slot_wait_seconds |
| `LOCAL_LLM_MAX_REQUEST_BYTES` | the settings document's local_models.max_request_bytes |
| `METER_REQUIRE_RUN` | the settings document's budget.refuse_calls_outside_runs |
| `LOCAL_LLM_CONTEXT_TOKENS` | the provider catalogue's providers.custom.models.<model>.context_window |

`SCOUT_TICK_SECONDS`, `PROPOSAL_BRIEFS_PER_TICK`,
`PROPOSAL_BRIEF_INTERVAL_SECONDS`, `JOB_BRIEFS_PER_TICK` and
`JOB_BRIEF_INTERVAL_SECONDS` set cadences that are constants now (#168,
#665), and were removed before 0.1.0: nothing reads them. While one is still
set, startup logs `settings_env_retired` and `embry0 config` names it as no
longer read, removed before 0.1.0.

## Secrets at rest

embry0 encrypts per-repo secret environment variables at rest using Fernet, keyed by `ENVIRONMENT_SECRET_KEY`:

```bash
# Generate a strong key (or use your favorite secret manager)
openssl rand -hex 32
```

The same key also protects the [credential registry](credentials.md) (`credentials`): forge tokens, and LLM and SSH credentials in later releases. Tailnet API keys, which a [hosts](hosts.md) import and probe read devices with, are registry credentials too.

In production the orchestrator refuses to start without a real key; in dev mode a default is tolerated with a loud warning. The key is rotatable without orphaning anything: move the current key into `ENVIRONMENT_SECRET_KEYS_OLD` (comma-separated, newest first), set a fresh `ENVIRONMENT_SECRET_KEY`, and restart — decryption tries every listed key while encryption always uses the current one. Replacing the key *without* carrying the old one in `ENVIRONMENT_SECRET_KEYS_OLD` makes previously encrypted values undecryptable: an env-var secret logs `secret_decryption_failed` on the next job that needs it, and a registry credential is marked `disabled` with `status_reason=decryption_failed` on its next resolution and skipped until `POST /api/v1/credentials/{id}/rotate` re-enters its secret.

Per-repo and global env vars are managed through the `/environments` page in the dashboard.

## Runtime configuration (API)

Budget controls, context injection, and sandbox profiles are configurable via the API without restarting:

- **Budget** — the settings document's `budget` section (below), on the General tab, the Policy tab, `PATCH /api/v1/config/settings/budget`, `embry0 settings set budget ...` and the MCP tool `settings_set_keys`. Admin only. `GET/PUT /api/v1/config/budget` is deprecated and removed in 0.2.0 ([api.md](api.md#runtime-configuration)). See [architecture.md](architecture.md#budget-controls) for where each limit is enforced.
- **Context** — `GET/PUT /api/v1/config/context` (global), `/config/context/repos/{repo}` (per-repo)
- **Providers** — `GET/PUT /api/v1/config/provider`: the tier models, the default model, disabled models, the fallback order and `local_max_runs`. A saved row wins over `MODEL_*` and `DEFAULT_MODEL`. The model background features run on is the settings document's `background_models` section (below); `PUT` refuses the old `watcher_local_model` with a 422 naming it. See [providers.md](providers.md)
- **Sandbox Profiles** — `CRUD /api/v1/sandbox-profiles`. A profile's `dind_enabled` only asks for the shared Docker daemon; a sandbox gets it when an admin has also granted its repo Docker access (`PUT /api/v1/repos/{repo}/-/docker-access`, or the repo page). Code from a granted repo can control the shared Docker daemon, including the proxies holding your tokens. Without the grant, a sandbox on such a profile (the builtin `qa-jvm` included) is refused at creation. A profile cannot weaken a sandbox's isolation: `cap_drop` must include `ALL`, `cap_add` must be empty, `security_opt` may hold only `no-new-privileges`, `base_image` must name an image in embry0's own registry without a registry host, and `extra_networks` may hold only `sandbox-internet`. The API refuses other values with a 422, and a sandbox on a stored profile that holds one is refused at creation. A sandbox's memory and CPU limits are its profile's `memory` and `cpus`; there is no global setting. The builtin profiles are re-seeded at every startup, overwriting edits, so set different limits on a profile of your own.

- **Hosts**: `GET/POST /api/v1/hosts`, `GET/PATCH/DELETE /api/v1/hosts/{id}`, `POST /api/v1/hosts/{id}/probe` and `POST /api/v1/hosts/import/tailnet`. The machines that run the code, how embry0 reaches each one, where its logs come from, and which repositories it serves. A tailnet import and a tailnet probe read devices with a `tailnet_api_key` credential bound at global scope with role `tailnet`; no environment variable configures it. See [hosts.md](hosts.md).

- **Progression content pack**: `GET/PUT /api/v1/progression/pack`, the draft (`GET/PUT/DELETE /api/v1/progression/pack/draft`, `GET /api/v1/progression/preview`, `POST /api/v1/progression/pack/draft/activate`), the versions with restore, and `POST /api/v1/progression/pack/reset`. The skills, rates, tiers, rares, achievements, quests, diaries, words and timezone of the progression layer; one pack per deployment, the shipped default until an admin activates another. No environment variable configures it. See [progression.md](progression.md#changing-the-content).

- **Standards**: `GET /api/v1/standards/{owner}`, `GET/PUT /api/v1/standards/{owner}/{kind}`, `GET /api/v1/standards/{owner}/{kind}/versions`, `GET/PUT /api/v1/standards/{owner}/{kind}/repos/{repo}` and `POST /api/v1/standards/{owner}/{kind}/audit/{repo}`. An owner's versioned standards (schema and values), each repository's mode under them, and audits against them. An organization's values are configuration stored here; no environment variable configures them. See [standards.md](standards.md).

- **Context audit**: `PATCH /api/v1/config/settings/context_audit?owner={owner}` with `{"days": N}` (1 to 365, `false` for off) audits the files that steer a coding agent in each of the owner's registered repositories on a schedule, and `GET /api/v1/orgs/{owner}/context-audit` reads what it sees. The interval, whether an audit opens a pull request and the files it reads are the `context_audit` section's, in the organization's or a repository's layer for their own; its two caps are the `budget` section's `context_audit_job_usd` and `context_audit_max_jobs_per_tick`, in the organization's layer for its own. See [context-audit.md](context-audit.md).

- **Agent and template behaviour** (#167): what embry0 does with an agent or a pipeline template is a column of its row, not a list of the built-in ones' names, so an operator's own take part the same way. A template's `fixed_route` (a job that names it skips triage), `offered_to_triage`, `job_kind`, `delivers` (what its jobs' briefs say they hand back) and `leader_agent` (who the guild draws its jobs as and credits their work to): `POST`/`PUT /api/v1/pipelines/templates` and *Behaviour…* in a template's menu on the Pipelines page. An agent's `station` and `quest_template` (the task the guild can give it): `POST`/`PUT /api/v1/agents`, the MCP tools `agent_create` and `agent_update`, and *Guild* on the agent form. Each value a write changes is checked, a 422 naming the field; the boot seed writes a built-in's on its first insert only, so a change survives a restart. A job records who coded it and who led its template when it is planned, and is credited from that, so editing a template later changes no past credit. The rules: [api.md](api.md#pipeline-templates) and [api.md](api.md#agents).

See [api.md](api.md) for request examples.

## Settings document

Operator policy moves out of environment variables into one settings document per deployment, stored in the database ([ADR 0026](adr/0026-settings-document.md), [spec](superpowers/specs/2026-10-28-settings-documents-design.md)). Each feature owns one section of it. A change applies on the next tick of the loop that reads it, or to the next job that starts for a section a job reads, with no restart.

```yaml
# Every key is optional; an absent key takes its default (the reference below).
version: 1
asks:
  enabled: true
  hours: "08-17"
  weekdays: mon-fri
  timezone: Europe/Berlin
```

- **Read** it with `GET /api/v1/config/settings` (`?format=yaml` for the text alone), every setting's effective value and where it came from with `GET /api/v1/config/settings/effective`, and the JSON Schema with `GET /api/v1/config/settings/schema`. Any key can read: the document holds no secrets.
- **Write** it with `PUT /api/v1/config/settings`, the whole document as YAML (comments are kept) or as a JSON object. Admin only, with a key that has no repository allowlist. A 422 lists every bad key at once, a key written twice, a whole number longer than 4,300 digits (`number_too_long`) and a number, a true or false or a date YAML cannot read (`invalid_number`, `invalid_value`, such as `0x_` or `!!int abc`) included; `?dry_run=1` answers what would change and stores nothing; `If-Match: "<generation>"` (the `ETag` of a GET) refuses a write over a newer one with 409, on a dry run too.
- **Change a key or two** with `PATCH /api/v1/config/settings/{section}` and a JSON object of that section's keys, `{"remind_hours": 12}`; `null` takes a key out, back to its default. The keys go into the stored text where they stand, so its comments and layout stay, and the rest of the document is left as it is: for a page that edits one setting as a form field, outside the Policy tab, and for `embry0 settings set` and the MCP tool `settings_set_keys` below. It follows every rule of a `PUT`, the whole document it makes checked, `If-Match`, `?dry_run=1`, the revision (source `person`, with `?reason=`) and the audit row included ([api.md](api.md#settings-document)).
- **History.** Every write that changes the text is a revision with its actor and source: `GET /api/v1/config/settings/revisions`, and `POST /api/v1/config/settings/revisions/{id}/undo` for the newest one. The newest 100 are kept.
- **In the dashboard**, Settings → Policy holds the same three things, for one document at a time. The **Layer** picker above them chooses the deployment's document, an organization's layer or a repository's: it offers every organization and repository the lists show and every stored layer, each marked with how many keys its layer sets, and keeps the choice in the URL (`/settings?tab=policy&owner=acme`, `&repo=acme/widgets`), so a layer can be linked to; an organization's Settings tab and a repository's page link to their own. Picking one with no layer opens an empty one that its first save creates, and picking another while an edit is unsaved asks first. The document is a YAML text box: **Preview** runs the dry run and lists each key the text would change, before and after, with the text diff; **Save** then stores exactly the previewed text, with an optional reason. Both name the generation the edit started from (0 for a layer nobody wrote), so if someone else saved in between they are refused, the new version is read in and your text stays in the box to preview again. A layer lists above its text the keys it may set, per section. A refused document lists every problem next to the text, each with its key, and marks a key the layer may not set. When a save, its preview or an undo makes values of the layers under the document read as inherited (`layers_refused`), the tab lists them, each linked to its layer. Below it, **Values in effect** shows every key of every section with its value, its default and where it came from, and warns when a stored value is refused, an imported variable is still set, or the document holds a section or key this release does not know; for a layer, as that organization or repository reads it: the layer each value comes from, what the layer's own value overrides ("Overrides "09-18" from the deployment"), what it inherits and from whom, and, dimmed, the keys it may not set. **History** lists the document's revisions, opens each one to show what it changed, and offers Undo on the newest. Anyone signed in can read the tab, with the people behind changes shown as the audit log shows them (someone else's name only to an admin); only an admin can preview, save or undo, and an API key with a repository allowlist only on a repository's layer the list covers. A document [kept in a file](#from-a-file-the-command-line-and-mcp) is shown read-only, to an admin too.
- **Variables no longer read.** A release that moved a feature's policy into a section used to import that feature's variables, once, at its first start. That import is gone: none of those variables is read any more ([the list](#variables-no-longer-read)). While one is still set, startup logs `settings_env_retired` naming it, never its value, and `embry0 config` says where its setting lives now.
- **After a rollback.** A section or a key that a newer release wrote and this one does not know is kept as long as it is sent back exactly as stored (as the stored text has it, or as GET's `data` does), and is listed in `unknown_sections` or `unknown_keys`.
- **Layers by organization and repository** ([ADR 0028](adr/0028-settings-layers.md)). An organization and a repository can each have a layer: a document of the same shape that holds only what it sets, read and written with `?owner=acme` or `?repo=acme/widgets` on the same routes, recorded and undone the same way. A key takes the value of the most specific layer that sets it (the deployment's document, then the organization's layer, then the repository's), and a layer replaces an inherited value whole. The exceptions are `leads.ask_severities`, merged kind by kind, `leads.readiness_labels` and `leads.readiness_weights`, merged role by role and signal by signal, and `slop_meter.weights`, merged glob by glob: the deployment's document over the default, and each layer over what it inherits. The entries a document names replace the entries below it; every other entry keeps them (the reference marks such a key *entry by entry*, and the effective view gives each entry's source in `entries`). And `slop_meter.bots` and `slop_meter.ai_agents` are lists each document adds to: a layer's items join those it inherits, each once without regard to case, and no layer takes one out (the reference marks them *added to*; `entries` names the document each item comes from). A write of a key merged or added to is counted with what it inherits: one that would hold more entries than the key may is a 422 naming the count. A layer read when a document below has grown past that keeps the most specific entries: its own, then its organization's, then the deployment's, then the default's (`settings_layer_entries_left_out`). Such a layer can still be written; only a write that makes the total larger than it was is refused. A repository belongs to the organization named by the first segment of its slug, so a GitLab project in a subgroup belongs to its top group; work with no repository reads the deployment's values. Each section says which of its keys an organization or a repository may set (the "Overridable by" column below); setting any other is a 422 naming the key. A value refused together with what it inherits is a 422 when written; if a later change below it makes it so, it is read as the inherited value, a `settings_layer_value_refused` warning is logged once per snapshot that reads it, and the write that caused it lists it in `layers_refused`. A repository renamed with `REPO_RENAMES` still reads the layer written under its old slug, and the first change made through `?repo=` with the new slug moves the layer to it, with its history, so the rename entry can later be removed. `GET /api/v1/config/settings/effective?repo=acme/widgets` shows what that repository reads, each key with the layer it came from and the value it overrides. Writing a layer takes an admin, with a key without a repository allowlist for an organization's layer, or one whose allowlist covers the repository for a repository's. The organization or repository must be registered. A key with a repository allowlist reads a repository's layer only when its list covers the repository, and an organization's only when it covers every repository registered under the owner; any other answers as a layer of an organization or repository nobody registered (404), is left out of `layers`, and has no revisions ([API keys](api.md#repository-allowlist)).
- **Moved so far**, one section per bullet, in name order:
  - The spent-account wait (`account_wait`, until now fixed in the code: a job always waited, a wait's end was cut at eight days, and a forced local run with no free slot tried again after five minutes; no variable set them, so nothing is imported, and a deployment that writes nothing waits exactly as before): whether a job whose LLM account is spent, or whose forced local run finds every slot taken, waits when no model of the fallback order is ready (`enabled`), the furthest one wait's end may be (`max_wait_seconds`), how long all of a job's waits may take together (`max_total_wait_seconds`, new: thirty days; the job's row keeps the sum, migration 160) and how long a forced local run waits before it tries again (`local_busy_retry_seconds`). `enabled: false`, or a total spent, still moves a job to a ready model of the fallback order; with none, the job fails at once with the account's own code. An organization's or a repository's layer may set every key. A job reads the section for its repository when it starts and keeps it through every pause and resume ([whether a job waits](providers.md#whether-a-job-waits)).
  - The asks policy (`asks`, from `ASKS_ENABLED` and the `ASK_*` variables): the ask loop reads it every tick and `GET /api/v1/asks/due` on every request, so turning asks on or changing their hours needs no restart. It is read per organization: an ask follows the layer of the organization its decision's repository belongs to for `hours`, `weekdays`, `timezone`, `remind_hours`, `expire_days` and `max_open_per_person`, and the deployment's document for the rest, so a change to an organization's layer applies to its asks on the next tick. An ask about a decision with no repository follows the deployment's document. `max_open_per_person` counts per person within an organization: someone asked about two organizations' decisions may hold each one's number, and the asks about decisions with no repository count apart. `enabled`, `lease_minutes` and `tick_seconds` are the deployment's alone.
  - Which repositories the background features read (`background`, from `SCOUT_REPOS`, `SCOUT_EXCLUDE`, `SLOP_METER_REPOS` and `SLOP_METER_EXCLUDE`, and what the scout and the Slop-O-Meter read before, into the repositories' layers): one switch per feature, `leads`, `scout` and `slop_meter`, which an organization's layer and a repository's layer may each set. A repository is read when it is registered, active and its switch resolves to true; nothing else enrolls it, not a job run on it. The scout and the meter are off until enrolled, and leads read every repository someone answers for unless a layer takes it out. Each loop reads it every tick, so opting a repository out stops it on the next one, and the meter removes what it kept of it `background.prune_after_days` (a week) later unless it comes back first ([which repositories](#which-repositories-background-features-read)).
  - The models background features run on (`background_models`, from `CONTEXT_AUDIT_LOCAL_MODEL`, `SCOUT_MODEL`, `PROPOSAL_BRIEF_MODEL` and `JOB_BRIEF_MODEL`, and the provider settings' `watcher_local_model` as its `default`): one key per feature and a default, and no feature falls back on another's model any more. Every feature reads it every tick. The default, the watcher and the context audit take only a model of your own server, and the scout runs only on a model named for it; a hosted model may be named for the briefs, the judge and the scout, and its calls outside a job are counted against the budget caps. A model is checked against the provider catalogue when it is written ([background models](providers.md#background-models)).
  - The budget (`budget`): every spending cap in one place. The fleet limits the `budget_config` row held (the per-job ceiling, the daily and monthly caps, the per-person rate limit, the overrun mode; edited on the General tab), the unattended jobs' caps (`CONTEXT_AUDIT_JOB_BUDGET_USD`, which capped the context audit, the area mapper and a finding's fix alike, now one key each, and `CONTEXT_AUDIT_MAX_JOBS_PER_TICK`), and how far a person may continue a job past its cap (the literal 1,000 a continue could name, whether a continue may pass the ceiling, and what one adds by default). The dispatch gate reads it at every dispatch and a job at every check of its cap, so a change holds from the next one with no restart. Each organization's `context_audit_budget_usd` and `context_audit_max_jobs_per_tick` were copied into its layer once ([api.md](api.md#organizations)). **No cap:** for the four fleet limits `0` is no limit, as their variables always read it, and a key left out reads its default; `null` is refused, so an empty value never lifts a cap. An unattended job's cap is never unlimited. Every per-job cap, an organization's too, is bounded by `max_budget_per_job_usd` where the job runs; the dollar caps have no bound of their own, so with no ceiling (`0`) nothing bounds them. `context_audit_max_jobs_per_tick` keeps the organization setting's bound of 50. A saved ceiling that was not finite, which the release before read as no ceiling, is imported as `MAX_BUDGET_USD`'s. **Until a key is imported** (a first start whose import failed), every reader reads it as the release before did: the saved row, else the variable; an organization's own settings for its audit caps. The import is tried again while the orchestrator runs, at most every 30 seconds, and `settings_budget_not_imported` is logged at error level until it succeeds. Meanwhile the General tab, the Policy tab and `GET /api/v1/config/settings/effective` show each such key with the value enforced, marked *Not imported yet* and naming where it is read from, so a change lowers the cap that holds, not a default. **Keep the variables** in `.env` while you may roll back to the release before: it reads them, and the saved row.
  - The context audit's schedule, files and cadence (`context_audit`; the files and the cadence were fixed in the code: the glob list `INSTRUCTION_FILE_GLOBS` and the skipped directories, a wake every 15 minutes, 8 repositories read at once; no variable set them, so nothing is imported from the environment, and a deployment that writes nothing reads what it read before): whether and how often a repository is audited and whether an audit opens a pull request, `days` and `open_prs`, from each organization's `context_audit_days` and `context_audit_open_prs`, which were copied into its layer once (#170); which instruction files a repository's audit reads, `files` and `exclude_dirs`, each `null` for the built-in list; all four an organization's or a repository's layer may set, a layer replacing a list whole, and `days: false` turning the schedule off whatever the layer below says. `check_minutes`, `read_concurrency` and `rate_reserve_percent`, the share of a credential's rate limit below which the schedule defers, are the deployment's alone. Until an organization's copy succeeds, its audits read its row, and `PATCH /api/v1/orgs/{owner}` still takes the two old names until 0.2.0, writing them into its layer ([api.md](api.md#organizations)). The schedule reads it at every wake, from the snapshot it reads the `budget` section from, and each audit's task lists the files its repository resolves then, so a changed list reaches the next audit without resetting the context-auditor agent. A job created with `POST /api/v1/jobs` on the `context-audit` template reads the files for its repository when it starts, as it reads `done_when`, and a finding's fix when it is accepted. A change that selects other files makes each repository it changes due once ([choosing the files](context-audit.md#choosing-the-files)).
  - The done-when policy (`done_when`, until now fixed in the code: one retry, then a pause, and the ticket heading "Acceptance criteria"): how many times a coding run that leaves done-when items unmet goes again, what the job does once those retries are spent (`on_unmet`), and the ticket headings a code job's finish line is read from. `on_unmet` is `pause` (the default, what every job did before the key: a person continues it, merges it as it is or stops it), `review` (the change goes to review as it stands, and review judges it against the list and the developer's report; the pull request it is delivered in lists the items not met; a route with no review step left pauses instead) or `fail` (the job fails with `ERR_DONE_WHEN_UNMET`, as `budget.overrun_mode: hard` fails a job over its cap, and its pushed branch gets the pull request of a job that did not finish, labelled `human-merge-only` and naming the items not met; a job that already has a pull request, a follow-up or one continuing an earlier job's, gets that label and a comment naming them on it instead, which a later job that finishes the work there edits to say so (a person's "merge as is" does not); a run that ended in an error, such as its turn cap, keeps that error as the job's failure). Any failed job's pull request names the items its last done-when report left unmet. An organization's or a repository's layer may set every key. A coding job reads the section for its repository once, when it starts, and keeps those values to its end, through a pause or a restart: a change reaches the next job that starts, never one already running.
  - The leads policy (`leads`, from `LEADS_ENABLED`, the other `LEADS_*` variables and `PROPOSALS_TICKET_MIN_READINESS`, which is `ask_min`, and `ask_severities`, until now fixed in the code: only a crack or a weed graded high or critical is asked in chat, which stays its default): the leads loop reads it every 5 minutes, and the proposals feed, decision cards, asks and the brief writer on every read, so turning leads on or changing what they read or ask needs no restart. `enabled` defaults to `false`. An organization's layer may set the finders, the daily cap, `review_stale_days`, `flaky_commits`, both readiness thresholds, `ask_severities` and the words its tickets' readiness is read in (`readiness_labels`, `readiness_weights`, `done_phrases`, `epic_title_words` and the two estimate cut-offs, which default to what the code held: [leads.md](leads.md#backlog-tickets)) for its repositories; a change to those words is read at the next backlog intake. What each kind of lead is called stays in the code: it is content, the lead-kind catalogue, not policy ([leads.md](leads.md#what-reaches-chat)).
  - The salvage policy (`salvage`, until now fixed in the code: always on, with the subject `wip: unfinished — <agent> stopped (<reason>)`): the subject of the commit that keeps a stopped coding run's work, as a template naming `{agent}` and `{reason}`, so a repository whose commit rules refuse `wip:` can write what they accept. A subject past 100 characters has only its reason shortened. `enabled: false` is for a repository that takes no commit embry0 wrote at all: embry0 then commits nothing for a stopped run, commits the agent made are still pushed as for any run, and a run that left changes uncommitted pauses with them in the job's sandbox (stage `dev_run_uncommitted`), which is kept while the job is paused and discarded when it is stopped, fails or its pause expires, so "merge as is" is not offered there (`POST /jobs/{job_id}/resume` answers 409 for a choice a pause does not offer). That is where a salvage commit would have paused the job, and also where salvage on could not make its commit (it failed, or another branch is checked out while the job's branch exists) and lets the job go on: with salvage off the changes are still in the sandbox, and a cut-off run is never a delivery. With salvage on, "merge as is" at a pause after a salvage commit opens the job's pull request labelled `human-merge-only`, saying the branch ends in that unfinished commit. An organization's or a repository's layer may set both keys, and a coding job reads them when it starts, as it reads `done_when`.
  - The scout's policy (`scout`, from `SCOUT_TEMPLATES`, `SCOUT_MAX_IN_FLIGHT`, `SCOUT_REVISIT_HOURS` and `SCOUT_MAX_LEADS_PER_JOB`, plus each job's hard cap, until now fixed at 1 USD, and a daily cap, off by default): the scout reads it every tick, so a change applies within 5 minutes with no restart. Which repositories it reads is `background.scout` (above).
  - The Slop-O-Meter's scoring policy and pace (`slop_meter`, from `SLOP_METER_INTERVAL_SECONDS`, which is `interval_hours`, or `enabled: false` for `0`, `SLOP_METER_API_CALLS_PER_TICK` and `SLOP_METER_RATE_RESERVE`; everything else was fixed in the meter's code, and its defaults are those values, so a deployment that writes nothing scores exactly as before): what a changed line of each kind of file weighs (`weights`, merged glob by glob), which directories are vendored and what is a test, the hours a commit, a co-author or a comment implies, the lines an hour covers and the weekly cap, who counts as the core team and the small-repository rule, the outlier thresholds and what the judge is told, the five levels' bounds and names, and the owner's own bots and AI agents. An organization's layer may set every key but `enabled` and `interval_hours`, and a repository's what counts as code in its layout. Each organization's `slop_meter_bots` was copied into its layer as `bots` once, each bot once and an entry the section cannot hold left out; `PATCH /api/v1/orgs/{owner}` still takes it until 0.2.0. `bots` and `ai_agents` add to what a layer inherits. A credential's forge budget is the deployment's; an organization's `api_calls_per_tick` and `rate_reserve` only narrow its own share. Every score records the version of the settings it was computed with; every 5 minutes the meter compares it with the version each repository reads now and rescores only those that differ, from what it read, with no fetch and no forge call ([how a change rescores](slop-meter.md#how-a-change-rescores)). Until the first start's import has imported the three variables, the meter reads them as before. The variables left (`SLOP_METER_CATCHUP_SECONDS`, `_DATA_PATH`, `_GIT_TIMEOUT_SECONDS`, `_COMMITS_PER_TICK`, `_EVENT_PAGES`, `_REVIEWS_PER_TICK`, `_LOGINS_PER_TICK`, `_JUDGMENTS_PER_TICK`) are the process's own limits.
  - The slop policy (`slop_policy`, until now fixed in the code: every code job judged slop ran `slop-cleanup`, the seven kinds, the classifiers' and the reviewer's words, the ticket heading "Slop, not a bug", and the meter's dungeon level 2 and lean level 4; no variable set them, so nothing is imported, and a deployment that writes nothing routes and prompts exactly as before): whether and where a code job judged slop is routed and from which score, which an organization's or a repository's layer may set, and the kinds, the guides, the heading and the two levels, which only an organization's may. A job reads it for its repository when it starts, the watcher for its stack's repository on every analysis. `route_template` must name a template that takes a code job, and such a template cannot be deleted or renamed while a document routes to it ([slop routing](slop-routing.md)).
  - The dashboard's game layer and home page (`ui`, new: no variable configured them). The game is on and the guild is the home until a document says otherwise. The dashboard reads the section before it draws its navigation and home page, every minute after that and at once after a save on the Policy tab, and `GET /api/v1/config/ui` and the game's routes read it on every request, so turning the game off or on needs no restart and no reload. An organization's layer may set both keys, read by API keys whose repository allowlist covers its repositories (the game on when it is on for any organization a key covers); every other caller, every SSO session among them, reads the deployment's values, and a repository's layer may set neither ([ADR 0029](adr/0029-the-dashboards-organizations.md)). See [turning the game off](world.md#turning-the-game-off) and [per organization](world.md#per-organization).

### Which repositories background features read

The leads finders, the scout and the Slop-O-Meter each read a repository when it is registered, active and enrolled in that feature: its key of the `background` section resolves to true, through its organization's layer and its own (*Layers by organization and repository* above). Each loop reads the section from the snapshot it takes at the top of a tick, so a change applies on the next tick, with no restart. Making a repository inactive stops every feature reading it and removes nothing.

An organization's layer enrolls every repository of it (`PUT /api/v1/config/settings?owner=acme`):

```yaml
background:
  slop_meter: true
  scout: true
```

and a repository's layer takes one of them out again (`PUT /api/v1/config/settings?repo=acme/vendored`, or `embry0 settings set background slop_meter=false --repo acme/vendored`):

```yaml
background:
  slop_meter: false
```

The deployment's document sets the default of every repository no layer decides for.

**Which layer wins.** A repository's own layer outranks its organization's, which outranks the deployment's, so `slop_meter: false` in an organization's layer or the deployment's document does not reach a repository whose own layer sets `true`: its own `true` wins. To take such repositories out, take the key out of each one's layer, or set it to false there: `embry0 settings set background slop_meter=null --repo acme/widgets` (`null` takes the key out, so the repository inherits its organization's value again), or `PATCH /api/v1/config/settings/background?repo=acme/widgets` with `{"slop_meter": null}`. Each is one revision of that repository's layer, undoable. There is no one call for many repositories; `GET /api/v1/config/settings/layers` lists every layer with the keys it sets, so for every repository of `acme`:

```bash
curl -s -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY") "$EMBRY0_API_URL/api/v1/config/settings/layers" \
  | jq -r '.layers[] | select(.layer == "repository" and .owner == "acme" and (.keys | index("background.slop_meter"))) | .repo' \
  | while read -r repo; do embry0 settings set background slop_meter=null --repo "$repo" --yes; done
```

then set `slop_meter: false` in `acme`'s layer.

| Key | Default | What a repository enrolled in it gets |
|---|---|---|
| `leads` | `true` | The leads finders read it when the leads loop runs and someone answers for it (owners set, or a watched stack): enrollment narrows that rule, it never widens it. `false` takes a repository, or an organization, out; the leads already stored stay until answered. `POST /api/v1/leads/run` with a `repo` runs a pass on that repository whatever its switch says |
| `scout` | `false` | The scout starts read-only scouting jobs on it and its areas, on `background_models.scout`. A scouting job of a repository taken out adds no leads when it finishes |
| `slop_meter` | `false` | The meter keeps a bare mirror of it and reads its history and forge events. An inactive one is not read and keeps what was read. One that leaves, by `false` or by being unregistered, loses its mirror and every row the meter kept of it, its contributors' names, emails and logins included, `prune_after_days` later, unless it comes back first; no tick removes anything while the registry read lists no repository at all ([what each feature keeps](ops/background-data.md)) |
| `prune_after_days` | `7` | The deployment's alone, 1 to 365: how long the meter waits after a repository leaves its scope before it removes what it kept of it. The wait starts at the first tick that finds it out of scope, and nothing shortens it |

**Upgrading.** Before this section, the scout and the meter read every registered, active repository the world map showed (a job in the last 90 days, owners, or an enabled watched stack), plus `SCOUT_REPOS` or `SLOP_METER_REPOS` and minus `SCOUT_EXCLUDE` or `SLOP_METER_EXCLUDE`. The release that added the section wrote that set, once, into each repository's own layer (`true`, or `false` for an excluded one), so a deployment kept reading what it read. That import is gone: a deployment that has not started such a release must start one before this one ([Variables no longer read](#variables-no-longer-read)), or the scout and the meter read nothing until repositories are enrolled again. Until `background.slop_meter` is set in the deployment's document or an organization's layer (`false` included; a repository's layer does not count), the meter removes nothing it kept, so enrolling them in time loses nothing.

**Other opt-ins.** The context audit (`context_audit.days`, per organization or repository) and the log watcher (its stacks) keep their own.

### npm dependencies from git repositories and URLs

The sandbox images run npm 12, which refuses a dependency that names a git repository (`github:owner/repo`, `git+https://…`) with `EALLOWGIT`, and one that names a tarball by URL on a host other than the registry's with `EALLOWREMOTE`. A repository with such a dependency fails its install in every sandbox: the agent's and its checks', a QA app's or onboarding's `boot_command`, the QA image bake (`POST /api/v1/qa/images/build`) and the shared-volume warmer. An admin allows them for the repository with the `npm` section of its layer (`PUT /api/v1/config/settings?repo=acme/widgets`, or `embry0 settings set npm allow_git=root --repo acme/widgets`), or of its organization's:

```yaml
npm:
  allow_git: root      # the ones its package.json names; all: its dependencies' too
  allow_remote: root
```

embry0 then sets `npm_config_allow_git` and `npm_config_allow_remote` in each of those sandboxes, which win over the repository's `.npmrc`. The bake and the warmer get them on their install command alone, so a baked image does not keep them. A job reads the section when it starts and keeps it; a bake reads it when it runs. Both variables are reserved: a repository's environment variables cannot set them. With the default, `false`, embry0 sets nothing, and the repository's own `.npmrc` may still allow them, as before the section.

What the repository needs as well:

- **Public sources.** A sandbox holds no forge credential, and the git-proxy serves only the job's own repository, so a git dependency on a private repository fails to authenticate. A host on a private network (RFC 1918, carrier-grade NAT, link-local) is dropped by the egress rules unless it is a QA run's declared target. Public hosts are reached from every builtin profile but `qa-jvm`, which has no egress for these, as for registry installs.
- **A lockfile.** `npm ci` installs a git dependency at the commit `package-lock.json` records, and checks a URL dependency against the `integrity` it records.
- **Trust in its git dependencies' install scripts.** npm runs a git dependency's own `prepare`, `preinstall`, `install` and `postinstall` when it fetches it, whether or not the repository's `allowScripts` approves them; every other dependency's install scripts npm 12 runs only once `allowScripts` approves them. With `all`, that includes the git dependencies its dependencies name. In a bake or a warm, what they write stays in the repository's QA image or volume.

npm does not remove what it already installed when the setting changes: a baked image or a warmed volume keeps its dependencies until its next install, a bake of a new lockfile (or `force`) or a warm after the lockfile changed.

### From a file, the command line and MCP

You can keep the deployment's settings in a file in your own repository, review a change to it like any other, and store it with `embry0 settings apply`. [`docs/examples/settings.yaml`](examples/settings.yaml) holds every section with every key at its default, each key a comment with its description above it: applying it as it is sets nothing. Copy it, uncomment the keys you change and leave the rest out, so a default a later release changes still reaches them. `embry0 settings export --default` prints the same file; it is generated from the sections (`python -m embry0.settings.example --write docs/examples/settings.yaml`) and a test fails when it is out of date.

| Command | What it does |
|---|---|
| `embry0 settings check FILE` | Validates the file offline, with the checks a write meets, against the sections of the embry0 it runs from, and prints every problem as `key: message`, the words the API's 422 uses, never the value. Needs no orchestrator and no key, so it runs in CI. It cannot see what is stored, so what only a newer release knows, a section or a key of a known section, is reported here and kept by the orchestrator (see *After a rollback*) |
| `embry0 settings diff FILE` | A dry run through the API: whether the file would change the stored document, each key it changes (stored before and after, and the default a key falls back to), and the text diff. Stores nothing |
| `embry0 settings apply FILE [--reason TEXT] [--yes] [--allow-unset]` | Reads the stored generation, shows the diff against it, asks, then stores the file with source `file` and `If-Match` naming that generation, so a document someone changed in between is refused rather than overwritten. A file that is the stored text already sends nothing more and records no revision. Without a terminal it needs `--yes`. Each key that is set now and that the file leaves out is listed under *unsets*, since it goes back to its default; the prompt says how many, and `--yes` unsets them only with `--allow-unset` too. A reason is at most 500 characters |
| `embry0 settings set SECTION KEY=VALUE... [--reason TEXT] [--yes]` | Changes those keys of one section and leaves the rest of the stored document as it is, comments included. A value is JSON when it is JSON: `12` and `2.5` are numbers, `true` and `false` switches, `'["mon", "wed"]'` a list (quoted for your shell), and `KEY=null` takes the key out, back to its default. Anything else is text as written, such as `08-17` or `Europe/Berlin`, so `yes`, `~` or `0x10` is never another value: a section refuses text where it wants a number or a switch. A number written with a leading zero or a colon (`010`, `1:30`) is refused, since it could be meant as text: write `10`, or JSON text such as `'"09:30"'`. A list or mapping must be JSON. Like `apply` it reads the generation, shows what the change does against it, asks, then writes it with `If-Match` naming that generation (source `person`). Without a terminal it needs `--yes` |
| `embry0 settings export [-o FILE]` | Writes the stored document as written, comments included |
| `embry0 settings export --default [-o FILE]` | Writes the example: every key at its default, as comments. Offline |
| `embry0 settings revisions [ID] [--limit N]` | Lists the changes, newest first (20 by default, up to 100), and names the one that can be undone; with an ID, that change with each key it changed and its text diff |
| `embry0 settings undo ID [--yes]` | Shows what undoing the newest change puts back, its keys and its text, asks, then undoes it (source `restore`) |

A file named `*.json` is read and sent as JSON, any other as YAML. `diff`, `apply`, `set`, `export`, `revisions` and `undo` read `EMBRY0_API_URL` and the API key (`EMBRY0_API_KEY`, `API_KEY`, then `./.env`), or `--api-url` and `--api-key`, like `embry0 onboard`. Writing needs an admin key without a repository allowlist, or for a repository's layer one whose allowlist covers it.

**A layer.** `--org OWNER` or `--repo PATH` (`group/name`, or `group/subgroup/name`) on `check`, `diff`, `apply`, `set`, `export` and `revisions` works on that organization's or repository's layer instead of the deployment's document (*Layers by organization and repository* above): `embry0 settings apply --org acme acme.yaml`. `check` then also refuses a key the layer may not set; whether its values combine with what the layer inherits needs the stored documents, which `diff` checks. `undo` takes the change's number, which names its layer. `export --default` is the deployment's only, and refuses `--org` and `--repo`.

The exit codes are the same for every verb, so a script can tell them apart:

| Exit | Meaning |
|---|---|
| `0` | Done: valid, applied, nothing to change, written, undone |
| `1` | Refused: the document has problems (a 422, or `check`), or you answered no |
| `2` | Usage: a bad argument (a `KEY=VALUE` of `set` with no `=` or no value, a number with a leading zero or a colon, or a list or mapping that is not JSON), a file that cannot be read or written, `apply`, `set` or `undo` without a terminal and without `--yes`, or `apply --yes` that would unset a key without `--allow-unset` |
| `3` | Conflict: the document changed since it was read (409), or the change to undo is not the newest one, or no longer what is stored |
| `4` | Unavailable: the orchestrator cannot be reached, refused the key (401, 403), has no such revision (404), or failed |

**Kept in a file.** Write `managed_by: file` at the top of the document and the Policy tab shows it read-only, with how to change it: in the file, then `embry0 settings apply`; its history offers `embry0 settings undo` instead of an Undo button. Nothing else is refused: the API and MCP still write, so a change made there lasts until the file is applied again. A change of keys (`PATCH`, `embry0 settings set`, `settings_set_keys`) keeps `managed_by: file` and answers it, so the page or command that made it says so. To edit the document on the dashboard again, apply the file without `managed_by`. When a release moves a feature into the document, its first start imports your variables into the stored document, not into your file (*From the environment* above): startup then logs `settings_env_imported_into_file_document` naming each key it wrote, so copy those keys into the file, as the revision shows them. A key you do not copy is listed under *unsets* by the next `diff` or `apply` of the file, which puts it back to its default only once you confirm, or with `--allow-unset`. `managed_by` takes only `file`; turning it on or off is a change like any other, named `managed_by` in the history.

From an MCP client:

| MCP tool | Effect |
|---|---|
| `settings_get(owner="", repo="")` | The stored document: its text, its values, its `generation`, `settable` and `managed_by`; with `owner` or `repo`, that layer |
| `settings_effective(owner="", repo="")` | Every key's value in effect, its default and where it came from; with `owner` or `repo`, as that organization or repository reads it |
| `settings_schema()` | The JSON Schema of the document |
| `settings_set(text, expected_generation=None, dry_run=False, reason="", owner="", repo="", confirm=False)` | Replaces the whole document, or with `owner` or `repo` that layer. Pass the `generation` `settings_get` returned as `expected_generation`, so a change made in between is refused (409) rather than overwritten. A dry run needs no `confirm` and stores nothing; a write without `confirm=true` returns `confirmation_required` and changes nothing. A 422 names every bad key. Needs an admin key |
| `settings_set_keys(section, values, expected_generation=None, dry_run=False, reason="", owner="", repo="", confirm=False)` | Changes the keys of one section that `values` names, `{"remind_hours": 12}`, and leaves the rest of the document, or with `owner` or `repo` of that layer, as stored, comments included; null takes a key out. Checked, recorded and refused as `settings_set` is: `expected_generation` refuses a change made in between (409), a dry run needs no `confirm`, a write without it returns `confirmation_required`. Its answer's `managed_by` says when the document is kept in a file. Needs an admin key |
| `settings_revisions(revision_id=None, limit=20, owner="", repo="")` | The changes, newest first, of the document or with `owner` or `repo` of that layer; with `revision_id`, that change, of whichever document, with its text before and after |
| `settings_undo(revision_id, confirm=False)` | Undoes the newest change; without `confirm=true` it returns `confirmation_required` |

### Settings reference

Generated from the sections by `python -m embry0.settings.reference --write docs/configuration.md`; a test fails when it is out of date.

<!-- settings-reference:start -->

#### `account_wait`

Whether a job waits for a spent LLM account or a busy local model, or fails at once, and how long a wait may last.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `enabled` | true or false | `true` |  | organization, repository | Whether a job whose LLM account is spent or rate limited, or whose run must use the local model while every slot is taken, waits for it when no model of the fallback order is ready. false: it still moves to a ready model of the fallback order; with none, it fails at once with the account's own error code (ERR_PROVIDER_QUOTA_EXHAUSTED, ERR_PROVIDER_RATE_LIMITED, ERR_LOCAL_MODEL_BUSY). |
| `max_wait_seconds` | whole number | `691200` | ≥ 60, ≤ 2592000 | organization, repository | The furthest a wait's end may be, in seconds from when the job is parked. A reset further out is cut to it; the job then asks again, and waits again while the account is still spent. |
| `max_total_wait_seconds` | whole number | `2592000` | ≥ 3600, ≤ 7776000 | organization, repository | The longest a job may spend waiting for accounts, all its waits together, in seconds, over every wait, resume and relaunch. A wait is cut to what is left of it; once it is spent, the job fails with the account's own error code instead of waiting again. |
| `local_busy_retry_seconds` | whole number | `300` | ≥ 60, ≤ 86400 | organization, repository | How long a job whose run found every slot of the local model taken waits before it tries again, in seconds. |

#### `agent_questions`

How many rounds of questions a job's agents may ask a person, and how many times a person may send a job back to try again.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `rounds_cap` | whole number | `10` | ≥ 0 | organization, repository | Rounds of asking a person one job may take, counted across triage, the developer and the reviewer: each run that stops with a question a person must answer is one. The job fails with ERR_MAX_AGENT_QUESTIONS at the first question past it. Triage's own pauses for more information are counted apart, against the same cap. 0: the first question fails the job. |
| `brainstorming_floor` | whole number | `15` | ≥ 0 | organization, repository | The cap of a developer run that loads the brainstorming skill, when it is higher than rounds_cap: a design conversation needs more rounds. |
| `retry_rounds_cap` | whole number | `5` | ≥ 0 | organization, repository | How many times a person may answer a job that ran out of retries with continue retrying; past it, the job stops. |

#### `asks`

When and how often embry0 asks a person about a decision that waits on them.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `enabled` | true or false | `false` |  |  | Keep one ask per person a decision waits on, for a chat assistant to send from GET /asks/due. While false the ask loop does nothing and the feed is empty; asks already stored wait. |
| `hours` | text | `"09-18"` | at most 16 characters | organization | Working hours in `timezone`, HH-HH from 00 to 24, start first. An ask is due, and a reminder goes, only within them. |
| `weekdays` | text | `"mon-fri"` | at most 64 characters | organization | The days asks go out: a day name (mon to sun), a range such as mon-fri or sun-thu, or a list such as mon,wed,fri. |
| `timezone` | text | `"UTC"` | at most 64 characters | organization | The IANA time zone `hours` and `weekdays` are read in, such as Europe/Berlin. |
| `remind_hours` | number | `24.0` | > 0, ≤ 8760 | organization | Hours an ask waits unanswered before its one reminder. |
| `expire_days` | number | `7.0` | > 0, ≤ 365 | organization | Days after it was sent that an unanswered ask expires. That answers nothing, and the person is not asked about that decision again. One handed out but never reported sent expires this many days after it was handed out, and its person may be asked again this many days later. An ask still queued does not expire. |
| `max_open_per_person` | whole number | `3` | ≥ 1 | organization | Unanswered asks one person holds at once about one organization's decisions; the next, worst first, is released as one is answered or expires. A decision handed to someone goes to them at once, past this limit. |
| `include_held` | true or false | `false` |  |  | Also ask about what a chat is otherwise spared: a low-readiness ticket, a weed, a crack below break. They wait behind everything else their person is asked. |
| `unowned_group` | text | `""` | at most 64 characters, matches `^[A-Za-z0-9_.-]*$` |  | The name of a group to ask about a decision nobody owns; the chat assistant knows how to reach it. Anyone embry0 knows may answer those. Empty: they are asked of nobody and stay on the decisions page. |
| `lease_minutes` | number | `15.0` | > 0, ≤ 1440 |  | Minutes an ask handed out by `GET /asks/due` stays with the poll that took it: it counts toward its person's limit and goes to no other poll until it is reported sent or this lapses. Then it is handed out again, before any other ask of its person. A second report of a send within this many minutes of the first, with no reminder handed out between, is a second poll's copy, not the reminder. |
| `tick_seconds` | number | `120.0` | ≥ 30, ≤ 86400 |  | How often the ask loop runs: it expires asks past `expire_days`, withdraws those whose decision was answered or moved on, and queues one for each person a decision now waits on. |

#### `background`

Which repositories the leads finders, the scout and the Slop-O-Meter read.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `leads` | true or false | `true` |  | organization, repository | The leads finders read this repository, when the leads loop runs and someone answers for the repository (owners set, or a watched stack). False takes a repository, or every repository of an organization, out; the leads already stored stay until answered. |
| `scout` | true or false | `false` |  | organization, repository | The scout starts read-only scouting jobs on this repository and its areas, on the model background_models.scout names. Off until an operator enrolls a repository, an organization or the deployment. |
| `slop_meter` | true or false | `false` |  | organization, repository | The Slop-O-Meter keeps a bare mirror of this repository and reads its history and forge events to score it. Off until enrolled. An inactive repository is not read but keeps what was read. One that leaves (false, or unregistered) has its mirror, its rows and its contributors' names and emails removed prune_after_days later, unless it comes back first. |
| `prune_after_days` | whole number | `7` | ≥ 1, ≤ 365 |  | Days the Slop-O-Meter waits after a repository leaves its scope before it removes the mirror and the rows it kept of it; one that comes back within them keeps everything. The deployment's alone. |

#### `background_models`

The models embry0's background features run on: a default, and each feature's own.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `default` | text or null | `null` | at most 200 characters, matches `^custom/\S+$` | organization | The model of your own server, custom/<model>, the features below run on unless they name their own; null for none. It must call tools and answer over chat completions, since any of them may run on it. The scout never does unless it is named for it. |
| `watcher` | text or false or null | `null` | at most 200 characters, matches `^custom/\S+$`, `false` | organization | The model of your own server the watcher's log analyses prefer: they run on it while a local slot is free, else on their agents' own models. null: the default; false: no preference. |
| `context_audit` | text or false or null | `null` | at most 200 characters, matches `^custom/\S+$`, `false` | organization | The model of your own server scheduled context audits prefer, as the watcher's analyses do. A model chosen with Run with wins. null: the default; false: no preference. |
| `scout` | text or false or null | `false` | at most 200 characters, matches `^\S+$`, `false` | organization | The model every scouting job is pinned to, a run waiting for it; a hosted one's jobs are metered and capped like any job. false, the default: no model, and the scout starts nothing; null: the default model. |
| `proposal_brief` | text or false or null | `null` | at most 200 characters, matches `^\S+$`, `false` | organization | The model that writes each owner proposal's plain-words brief, asked over chat completions; a hosted one's calls count against the budget caps. null: the default; false: none is written, and the feed shows each proposal's summary. |
| `job_brief` | text or false or null | `null` | at most 200 characters, matches `^\S+$`, `false` | organization | The model that writes each job's brief, asked over chat completions; a hosted one's calls count against the budget caps. null: the default; false: none is written. |
| `slop_judge` | text or false or null | `null` | at most 200 characters, matches `^\S+$`, `false` | organization | The model the Slop-O-Meter asks whether an outlier commit is slop, over chat completions; a hosted one's calls count against the budget caps. null: the default; false: outliers stay unjudged and the score provisional. |

#### `budget`

What embry0 may spend: each job's ceiling, the daily and monthly caps, the unattended jobs' caps, and how far a person may continue a job past its cap.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `max_budget_per_job_usd` | number | `10.0` | ≥ 0 |  | The most one job may spend, in US dollars: the ceiling of the cap triage or a job's own max_budget_usd picks, and of every unattended job's cap below, checked after every agent turn. 0 sets no ceiling. A person's continue past the cap goes on top of it unless continue_may_exceed_ceiling is false. |
| `daily_cap_usd` | number | `100.0` | ≥ 0 |  | No job is dispatched once today's spend reaches this, in US dollars. 0 sets no daily cap. |
| `monthly_cap_usd` | number | `500.0` | ≥ 0 |  | No job is dispatched once this month's spend reaches this, in US dollars. 0 sets no monthly cap. |
| `rate_limit_per_author_per_hour` | whole number | `5` | ≥ 0 |  | Jobs one person may dispatch in any hour. 0 sets no limit. embry0's own watcher and the continuations of a job a person already started are exempt; the spend caps still apply to them. |
| `overrun_mode` | text | `"soft"` | one of `"soft"`, `"hard"` |  | What a job does on crossing its cap: soft lets the step finish, then pauses for a person to continue, merge or stop it; hard fails it with ERR_BUDGET_OVERRUN. A job may pin itself to hard, and the unattended jobs always do. |
| `context_audit_job_usd` | number | `2.0` | > 0 | organization | The hard cap of one job the context audit schedule starts, or a person starts with POST /orgs/{owner}/context-audit/run, in US dollars. |
| `context_audit_max_jobs_per_tick` | whole number | `3` | ≥ 0, ≤ 50 | organization | Most context-audit jobs one round of the schedule (every context_audit.check_minutes) starts for an organization; the due repositories past it wait for the next round. 0 starts none. |
| `area_map_job_usd` | number | `2.0` | > 0 | organization | The hard cap of one job that maps a repository's areas (POST /repos/{repo}/-/areas/map), in US dollars. |
| `fix_job_usd` | number | `2.0` | > 0 | organization | The hard cap of the job that fixes one context-audit finding an owner accepted from the proposals, in US dollars. |
| `refuse_calls_outside_runs` | true or false | `true` |  |  | Whether a metering proxy refuses a sandbox's model call made outside a declared agent run (403 run_not_declared), on the custom provider's /v1 at the llm-proxy and at the xai-proxy (a hosted provider's path refuses one always). Every model call embry0 makes in a sandbox is an agent run's, declared before it starts and ended after; a call outside one is no run's, and its charge is nobody's. Read when a sandbox is enrolled: a change reaches the next one. false forwards such a call and counts it as the sandbox's calls under no run (Embry0MeterCallsOutsideRuns). |
| `continue_extra_max_usd` | number | `1000.0` | > 0 |  | The most a person may name as extra_budget_usd when they continue a job past its cap (POST /jobs/{id}/resume), in US dollars. |
| `continue_may_exceed_ceiling` | true or false | `true` |  |  | Whether a person's continue may take a job past max_budget_per_job_usd. false makes the ceiling a hard limit: a continue adds only what is left under it, and a job already at it cannot be continued. |
| `continue_past_ceiling_max` | whole number | `5` | ≥ 0 |  | How many times a person's continue may take one job past max_budget_per_job_usd, while continue_may_exceed_ceiling is true. Once that many have, the ceiling bounds the job's next continues as continue_may_exceed_ceiling false bounds every one: a continue adds at most what is left under it, and a job at the ceiling is not offered one. Continues that keep a job under the ceiling count against agent_questions.retry_rounds_cap alone. A job reads it when it starts and keeps it. 0: no continue may take a job past the ceiling. |
| `continue_default_extra_usd` | number or null | `null` | > 0 |  | How much more a continue lets a job spend when the person names no amount, in US dollars; null is one more cap. At most continue_extra_max_usd. |

#### `context_audit`

Which files the context audit reads in a repository, how often its schedule looks, and how many repositories it reads at once.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `days` | whole number or false or null | `null` | ≥ 1, ≤ 365, `false` | organization, repository | Days between a repository's scheduled audits: the schedule audits it when its instruction files change, and again this many days after its newest audit once its default branch moved. 1 to 365; false or null is off, the default, so nothing is audited until the deployment, an organization or a repository sets it. Written with PATCH, null takes the key out of a layer, which then reads the layer below, and false turns the schedule off in it. Was the organization's context_audit_days. |
| `open_prs` | true or false | `false` |  | organization, repository | An audit that finds outdated claims commits the fixes it checked on a branch of its own and opens a pull request for a person to review and merge (ADR 0022), one open at a time per repository; false leaves the findings in the job's report. Was the organization's context_audit_open_prs. |
| `files` | list of text or null | `null` | at most 64 entries, each at most 200 characters | organization, repository | The instruction files the context audit reads in a repository, as globs over its tracked files: `**/` matches any number of directories, none included, and `*` any characters within one path segment. A glob holds only letters, digits, `.`, `_`, `-`, `+`, `@`, `*` and `/`, starts at the repository's root and never ends with `**`. A glob with no wildcard that names a directory, such as `.kiro/steering`, selects every tracked file under it, whatever its kind, as git does: write `.kiro/steering/*.md` for its Markdown alone. null reads the built-in list (docs/context-audit.md); a list replaces it whole, so name every file to read. A change that selects other files makes each repository it touches due once. |
| `exclude_dirs` | list of text or null | `null` | at most 32 entries, each at most 100 characters | organization, repository | Directories never searched for instruction files, each one name matched at any depth: vendored and generated trees, whose instruction files belong to another project. null reads the built-in list (`.git`, `.venv`, `build`, `dist`, `node_modules`, `vendor`, `venv`); a list replaces it whole, and [] searches every directory. |
| `check_minutes` | whole number | `15` | ≥ 15, ≤ 1440 |  | Minutes between two looks of the schedule at the repositories of every organization it audits: one commit read per repository, and its tree when the head moved. A change applies within 15 minutes. The deployment's alone: it paces the forge calls of every organization's audits together. |
| `read_concurrency` | whole number | `8` | ≥ 1, ≤ 32 |  | Repositories of one organization read from the forge at once, by the schedule, by GET /orgs/{owner}/context-audit and by a run by hand. The deployment's alone. |
| `rate_reserve_percent` | whole number | `20` | ≥ 0, ≤ 90 |  | The share of a credential's forge rate limit (X-RateLimit-Limit), in percent, below which the schedule defers for the organizations reading with it: no paid read and no audit started until the window ends, so the last calls stay with the jobs that use the same credential. The window is the reset the forge names, at most an hour; with none it can use, 15 minutes, then one call asks again. A head read with an ETag still goes out, since a branch that did not move answers 304 for free. A run by hand and GET /orgs/{owner}/context-audit read no further either, and a run by hand starts nothing. A forge that sends no limit is never deferred, and 0 never defers. The deployment's alone. |

#### `done_when`

Where a ticket states a code job's finish line, how often a coding run goes back to unmet items, and what the job does when they stay unmet.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `retries` | whole number | `1` | ≥ 0, ≤ 5 | organization, repository | How many times a coding run that reports a done-when item unmet, or none, goes again on the unmet items before on_unmet applies (by default the job pauses at stage done_when_unmet). 0 applies it at the first such report. Each retry is another coding run, inside the job's budget. |
| `on_unmet` | text | `"pause"` | one of `"pause"`, `"review"`, `"fail"` | organization, repository | What a job does when its coding runs still leave done-when items unmet, or report none, once its retries are spent. pause: it pauses at stage done_when_unmet for a person to continue it, merge it as it is or stop it. review: the change goes on along its route as it stands, and review judges it against the list, with the developer's report naming the items it did not meet; the pull request it is delivered in lists them, and a route with no review step left pauses instead. fail: the job fails with ERR_DONE_WHEN_UNMET (a run that ended in an error, such as its turn cap, keeps that error), and its pushed branch gets the pull request of a job that did not finish, labelled human-merge-only and naming the items not met; a job that already has a pull request (a follow-up, or one continuing an earlier job's) gets that label and a comment naming them on it instead, which a later job that finishes the work there edits to say so. |
| `ticket_sections` | list of text | `["Acceptance criteria"]` | at most 5 entries, each at most 80 characters | organization, repository | The ticket headings under which a ticket states its finish line, at least one and each named once. Triage keeps the bullets there as a code job's done-when items, they are the list when triage drafts none, and review reads them when a job has no list. The first section, in this order, that lists bullets is read; when none does, review reads the first with any text. A heading matches a ticket heading that starts with its words, at a word boundary and in any case, with trailing # marks ignored: Acceptance criteria matches Acceptance criteria (must), and A does not match Approach. Write them without the leading # marks. A heading that an earlier one already matches can never be read, so list the longer one first. |

#### `leads`

Whether the finders run, which ones and how often, and which leads are offered and asked in chat.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `enabled` | true or false | `false` |  |  | Run the finders on their schedule, on the repositories someone answers for (owners set, or a watched stack), and offer what they find as owner proposals. While false the loop does nothing; POST /leads/run still runs a pass by hand, and the leads already stored stay until answered. |
| `finders` | list of text | `["ticket", "ci", "alert", "flaky", "review"]` | each one of `"ticket"`, `"ci"`, `"alert"`, `"flaky"`, `"review"` | organization | The finders that run, each named once: ticket (backlog tickets nobody labelled for embry0), ci (checks failing on the default branch), alert (dependency and code-scanning alerts), flaky (a check that failed and then passed on one commit), review (review threads nobody answered). An empty list runs none. |
| `interval_hours` | number | `6.0` | ≥ 0.25, ≤ 8760 |  | Hours between passes of the finders; the backlog intake keeps its own interval. |
| `backlog_interval_hours` | number | `24.0` | ≥ 1.0, ≤ 8760 |  | Hours between backlog intakes (ticket), which read Linear once for every repository. |
| `labels` | list of text | `["embry0-lead"]` |  | organization | The labels on the issue a lead opens when a person accepts it (every kind but ticket and review, which run on their own ticket or pull request), beside the one naming its kind, such as lead:ci. At most 10, each at most 50 characters; none may be one of the deployment's trigger labels, so an issue embry0 runs itself never starts a job again. |
| `max_new_per_repo_per_day` | whole number | `5` | ≥ 0, ≤ 1000 | organization | Most new leads each finder adds per repository in a day, the most severe first; a lead already stored is always kept up to date. 0 adds none. |
| `review_stale_days` | whole number | `3` | ≥ 0, ≤ 365 | organization | Days a review thread waits for an answer before it is a lead. |
| `flaky_commits` | whole number | `10` | ≥ 1, ≤ 50 | organization | Newest commits of the default branch the flaky-check finder reads. |
| `offer_min` | whole number | `40` | ≥ 0, ≤ 100 | organization | The lowest readiness (0 to 100) a backlog ticket must score to be stored as a lead at all; one below it is never offered. |
| `ask_min` | whole number | `60` | ≥ 0, ≤ 100 | organization | The lowest readiness (0 to 100) at which an offered backlog ticket is asked in chat. One below it is held: left out of the chat feed and never sent as an ask, shown on the page only, folded, its brief written after the others, and its readiness marked on its decision card. |
| `ask_severities` | mapping | `{"crack": ["high", "critical"], "weed": ["high", "critical"]}` |  | organization, entry by entry | Which leads are asked in chat, by kind: a kind named here is asked only at the severities it lists, and one of another severity is held like a ticket below `ask_min`. An empty list asks none of that kind; a kind not named is asked at every severity. Only a kind whose proposals carry a severity may be named: case (low, medium, high, critical, warning, unrated); ticket, ci, alert, flaky, review, crack, weed (low, medium, high, critical). Written entry by entry, not whole: the deployment's document overrides only the kinds it names and keeps the default for every other kind, and an organization's layer overrides only the kinds it names over the deployment's. To ask every severity of a kind, list them all. |
| `readiness_labels` | mapping | `{"ready": ["bug", "chore", "dependencies", "docs", "documentation", "maintenance", "refactor", "tech debt", "tech-debt", "test", "tests"], "small": ["easy", "good first issue", "good-first-issue", "s", "size/s", "size/xs", "size:s", "size:xs", "small", "xs"], "large": ["l", "large", "size/l", "size/xl", "size:l", "size:xl", "xl"], "not_ready": ["blocked", "design", "discussion", "epic", "idea", "needs design", "needs discussion", "needs-design", "question", "research", "rfc", "spike", "wontfix"], "urgent": ["critical", "p0", "security", "sev1", "urgent"], "high": ["high", "p1", "regression", "sev2"]}` |  | organization, entry by entry | The labels that play each role in a backlog ticket's readiness, by role: ready (it reads as ready to start), small and large (its size), not_ready (an epic, a question, blocked), urgent and high (they make its lead critical or high when the tracker gives no priority). A label matches without regard to case, surrounding spaces or how an accent is written; at most 64 a role, each at most 64 characters. Written entry by entry, not whole: a role a document names replaces that role's labels, and every role it does not name keeps those below it. An empty list gives that role no label. |
| `readiness_weights` | mapping | `{"description_short": 5, "description": 20, "description_full": 25, "paths": 20, "error": 10, "done": 15, "ready_label": 10, "small": 10, "large": -10, "not_ready": -30, "short_title": -10}` |  | organization, entry by entry | The points each signal adds to a backlog ticket's readiness, or takes away (negative), from -100 to 100: description_short (a description under 80 characters), description (from 80) and description_full (from 400), paths (it names files), error (it quotes an error), done (a done phrase), ready_label, small, large, not_ready (a not-ready label, or an epic by its title) and short_title (three words or fewer). The score is kept within 0 to 100. Written entry by entry, not whole, like readiness_labels. |
| `done_phrases` | list of text | `["acceptance criteria", "done when", "definition of done", "expected behavior", "expected behaviors", "expected behaviour", "expected behaviours", "expected result", "expected results", "steps to reproduce", "should", "- [ ]"]` |  | organization | Phrases that say what done looks like in a ticket's description. Each is matched as written, in any case and with accents written either way, as whole words: where a phrase starts or ends with a letter or digit, the text beside it must not be one (an underscore is punctuation; an accent belongs to its letter, and a zero-width joiner or non-joiner, as Persian writes, to its word). In a script written without spaces, such as Chinese, Japanese or Thai, a phrase reads only where a space or punctuation sets it off. At most 100, each at most 80 characters. An empty list reads no ticket as saying it. |
| `epic_title_words` | list of text | `["epic"]` |  | organization | Words that make a ticket an epic by its title, unlabelled: a title starting with one in brackets ([Epic] ...) or followed by a colon or a dash, with an optional scope in parentheses (Epic: ..., epic(billing): ...), in any case. It takes the not_ready weight. At most 32, each at most 40 characters. |
| `small_estimate_max` | number | `2.0` | ≥ 0, ≤ 1000 | organization | A ticket whose tracker estimate is at most this reads as small, whatever its labels. |
| `large_estimate_min` | number | `5.0` | ≥ 0, ≤ 1000 | organization | A ticket whose tracker estimate is at least this reads as large, whatever its labels; a ticket that reads as both small and large has the effort of a large one. |

#### `local_models`

The limits of the operator's own model servers: runs at once, the wait for a slot, the proxy's timeout and request cap.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `max_runs` | whole number | `1` | ≥ 1, ≤ 64 |  | How many calls each of the operator's model servers takes at once: agent runs and background calls alike. A server is the custom credential a call is made with. A run that only prefers a local model runs on its own model when no slot is free; one that has to use it waits slot_wait_seconds. |
| `slot_wait_seconds` | whole number | `900` | ≥ 0, ≤ 86400 |  | How long a run that has to use a local model (the fallback, or the model a person named) waits for a free slot of its server before the job is parked for five minutes. 0: it does not wait. |
| `request_timeout_seconds` | whole number | `900` | ≥ 10, ≤ 3600 |  | How long the llm-proxy waits for a server to answer a sandbox's call; a long completion from a model on one card can take minutes. Read when a sandbox is enrolled: a change reaches the next one. |
| `max_request_bytes` | whole number | `8388608` | ≥ 1024, ≤ 67108864 |  | The largest request body the llm-proxy forwards to a server, in bytes; over it the call is refused with 413 and the run ends as ERR_CONTEXT_WINDOW_EXCEEDED. Every turn resends the whole conversation. Read when a sandbox is enrolled: a change reaches the next one. |

#### `maps`

The template a map's part is analysed with, and the labels on the issues a map opens.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `analysis_template` | text | `"analysis-default"` | at least 1 characters, at most 100 characters | organization, repository | The pipeline template a part of a map sent for analysis runs. A write that changes it must name a template this deployment has that records its jobs as analysis jobs. A template a document names cannot be deleted, renamed or changed to stop recording analysis jobs. |
| `labels` | list of text | `["embry0-map"]` |  | organization, repository | The labels on the issue a map's part opens when it is sent for a fix or a removal, beside the one naming the map: map: and its slug. At most 10, each at most 50 characters; none may be one of the deployment's trigger labels, so an issue embry0 runs itself never starts a job again. |

#### `npm`

Whether npm in a repository's sandboxes may install dependencies from git repositories and tarball URLs.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `allow_git` | false or text | `false` | `false`, one of `"root"`, `"all"` | organization, repository | Dependencies that name a git repository (github:owner/repo, git+https://...), which npm 12 refuses with EALLOWGIT. false: embry0 sets nothing, so npm refuses them unless the repository's own .npmrc allows them. root: the ones the repository's package.json names, its own or a workspace's. all: also the ones its dependencies name. A git dependency's own install scripts run when npm fetches it, without the repository's allowScripts approval. A private repository cannot be fetched: the sandbox holds no forge credential. |
| `allow_remote` | false or text | `false` | `false`, one of `"root"`, `"all"` | organization, repository | Dependencies that name a tarball by URL on a host other than the registry's, which npm 12 refuses with EALLOWREMOTE. false: embry0 sets nothing, so npm refuses them unless the repository's own .npmrc allows them. root: the ones the repository's package.json names, its own or a workspace's. all: also the ones its dependencies name. A host on a private network is not reached from a sandbox. |

#### `salvage`

Whether the work of a coding run that stopped before it committed is committed and pushed, and that commit's subject.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `enabled` | true or false | `true` |  | organization, repository | Commit what a coding run that stopped before it committed (its turn cap, an error, the job's budget, question rounds used up) left in its working tree, and push it, marked unfinished, so the work survives. false: embry0 commits nothing of its own; commits the agent made are still pushed, as for any run, and a run that left changes uncommitted pauses with them in the job's sandbox, which is kept while the job is paused and discarded when it is stopped, fails or its pause expires (merge as is is not offered there). It pauses even where salvage on, unable to make its commit (the commit failed, or another branch is checked out), would let the job go on. |
| `commit_subject` | text | `"wip: unfinished — {agent} stopped ({reason})"` | at most 80 characters | organization, repository | The subject of the commit that keeps a stopped coding run's work. {agent} is the coding agent that stopped (developer or slopmaster) and {reason} why (turn cap, an error with its code, budget reached, question rounds used up); write {{ and }} for a literal brace. One line, not starting with #. A subject longer than 100 characters has only its {reason} shortened to fit, ending in …. Set it to what the repository's commit rules accept, such as `chore(wip): unfinished — {agent} stopped ({reason})`. |

#### `scout`

What the scout runs, how often it comes back to a repository, and how much it may start and spend.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `templates` | list of text | `["garden", "kintsugi-trace"]` | each one of `"garden"`, `"kintsugi-trace"` | organization | The templates the scout runs on each repository and area, at least one and each named once: garden (one provable weed) and kintsugi-trace (a ledger of graded cracks). |
| `max_in_flight` | whole number | `2` | ≥ 0, ≤ 64 |  | Most scouting jobs out at once; 0 starts none, and the jobs already out are still read into leads. Keep it below the local model server's slots so the watcher and briefs still get one. |
| `revisit_hours` | number | `24.0` | > 0, ≤ 8760 | organization | Hours before a repository or area is scouted again with the same template. |
| `max_leads_per_job` | whole number | `5` | ≥ 1, ≤ 100 | organization | Most leads one scouting job adds, the worst first. |
| `job_budget_usd` | number | `1.0` | > 0, ≤ 1000 |  | The hard cap of one scouting job, in US dollars. A job pinned to the local model bills nothing; this stops one whose pin is ever lost. |
| `max_jobs_per_day` | whole number or null | `null` | ≥ 0, ≤ 10000 |  | Most scouting jobs started in any 24 hours; null sets no cap, and 0 starts none. |

#### `slop_meter`

How the Slop-O-Meter weighs a changed line and a person's attention, where its levels fall, which identities are bots, and how often and how hard it reads the forge.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `enabled` | true or false | `true` |  |  | The meter reads the repositories enrolled in background.slop_meter and scores them. false stops the reading and the scoring everywhere; what was kept of a repository that left the scope is still removed after background.prune_after_days. The deployment's alone. |
| `interval_hours` | number | `24.0` | ≥ 0.25, ≤ 8760 |  | Hours between two runs over every enrolled repository: fetch, read the next part of its history and events, and rescore it once caught up. While a history is still being read the meter comes back sooner (SLOP_METER_CATCHUP_SECONDS). A change applies within five minutes. At least a quarter hour. The deployment's alone. |
| `api_calls_per_tick` | whole number | `200` | ≥ 0, ≤ 10000 | organization | Forge API calls one run may make with one credential, shared round-robin by the repositories read with it, to read comments, reviews and logins: the deployment's value is the credential's budget. An organization's value only narrows its own repositories' share of it, never widens it, and never lowers another organization's on the same credential. A repository the budget stops before its events are all read keeps its previous score, or stays unscored, until they are: the next run goes on from where it stopped, and the meter does not come back sooner for it. Git fetches are not API calls. |
| `rate_reserve` | whole number | `2000` | ≥ 0, ≤ 100000 | organization | The rate limit a credential keeps for the jobs that use it: once its remaining calls (X-RateLimit-Remaining) drop below this, the run makes no further call with it, and a repository it stops goes on from where it stopped at the next run, at the interval. An organization's larger value stops only its own repositories' reads sooner; a smaller one changes nothing. |
| `weights` | mapping | `{"*.py": 1.0, "*.pyi": 1.0, "*.ts": 1.0, "*.mts": 1.0, "*.cts": 1.0, "*.js": 1.0, "*.mjs": 1.0, "*.cjs": 1.0, "*.go": 1.0, "*.rs": 1.0, "*.java": 1.0, "*.kt": 1.0, "*.kts": 1.0, "*.scala": 1.0, "*.c": 1.0, "*.h": 1.0, "*.cc": 1.0, "*.cpp": 1.0, "*.cxx": 1.0, "*.hpp": 1.0, "*.hh": 1.0, "*.cs": 1.0, "*.rb": 1.0, "*.php": 1.0, "*.swift": 1.0, "*.m": 1.0, "*.mm": 1.0, "*.ex": 1.0, "*.exs": 1.0, "*.erl": 1.0, "*.clj": 1.0, "*.cljs": 1.0, "*.hs": 1.0, "*.ml": 1.0, "*.fs": 1.0, "*.lua": 1.0, "*.pl": 1.0, "*.pm": 1.0, "*.r": 1.0, "*.jl": 1.0, "*.dart": 1.0, "*.zig": 1.0, "*.nim": 1.0, "*.groovy": 1.0, "*.sh": 1.0, "*.bash": 1.0, "*.zsh": 1.0, "*.ps1": 1.0, "*.tf": 1.0, "*.sol": 1.0, "*.proto": 1.0, "*.graphql": 1.0, "*.gql": 1.0, "*.sql": 0.8, "*.tsx": 0.5, "*.jsx": 0.5, "*.vue": 0.5, "*.svelte": 0.5, "*.astro": 0.5, "*.html": 0.5, "*.htm": 0.5, "*.erb": 0.5, "*.hbs": 0.5, "*.ejs": 0.5, "*.jinja": 0.5, "*.j2": 0.5, "*.twig": 0.5, "*.liquid": 0.5, "*.css": 0.3, "*.scss": 0.3, "*.sass": 0.3, "*.less": 0.3, "*.styl": 0.3, "*.pcss": 0.3, "*.min.js": 0.0, "*.min.css": 0.0, "*.bundle.js": 0.0, "*.map": 0.0, "*.d.ts": 0.0}` |  | organization, entry by entry, repository, entry by entry | What one changed line of a file weighs, by glob, from 0 to 10; a file no glob matches weighs 0, so data, documents and binaries never count. A glob with no '/' matches a file's name in any directory (*.py), one with a '/' its path from the repository's root (db/migrations/*.sql, generated/**); '*' matches within one name, '?' one character, '**' any directories. Where several match, the most specific wins: a glob with a '/' over any without one; between two with one, more segments free of wildcards, then fewer ** segments, then fewer other segments with a wildcard, then more segments, then more literal characters; between two without, more literal characters (*.min.js over *.js); then the first in alphabetical order. So generated/** weighs every file under generated/, whatever its kind, and src/main.py wins over src/**/main.py. At most 16 globs that name no literal directory, no extension and no three literal characters in a row (*/*, *x*). Write globs in lowercase, quoted: matching ignores case, and YAML reads a bare * as an alias. Merged entry by entry: a document adds or changes the globs it names and keeps every other, so a glob set to 0 stops counting; at most 1000 globs in all, counted with the defaults and what a write inherits. |
| `excluded_dirs` | list of text | `["vendor", "node_modules", "third_party", "third-party", "external", "deps", "bower_components"]` | at most 100 entries, each at most 100 characters | organization, repository | Directories whose files weigh nothing, each one name matched at any depth: vendored and third-party code. A list replaces the one it inherits whole; [] excludes none. |
| `test_dirs` | list of text | `["__tests__", "tests", "test", "spec", "specs", "examples", "example", "demos", "demo", "samples", "sample", "fixtures", "testdata"]` | at most 100 entries, each at most 100 characters | organization, repository | Directories whose files are tests or examples, each one name matched at any depth: their lines weigh test_weight of what weights says. A list replaces the one it inherits whole. |
| `test_files` | list of text | `["*_test.go", "*_test.py", "*_test.rb", "*_test.ex", "*_test.exs", "*_spec.rb", "test_?*.py"]` | at most 200 entries, each at most 200 characters | organization, repository | Globs of test and example files, in the grammar of weights (*_test.go, test_?*.py): their lines weigh test_weight of what weights says. A list replaces the one it inherits whole. |
| `test_marks` | list of text | `["test", "spec", "stories", "story"]` | at most 50 entries, each at most 50 characters | organization, repository | Words that mark a test or example file when they come just before its extension: test marks a.test.ts and b.test.py, but not a.test.helper.ts. Their lines weigh test_weight of what weights says. A list replaces the one it inherits whole. |
| `test_weight` | number | `0.5` | ≥ 0, ≤ 1 | organization | A test or example file's lines weigh this share of what their file's glob in weights says. |
| `bootstrap_lines` | whole number | `5000` | ≥ 1, ≤ 10000000 | organization | Size dampening: while a codebase holds fewer weighted lines than this, a week's lines cost in proportion to its size, so a young project's first lines cost little; from this size on, in full. |
| `complexity_weight` | number | `0.05` | ≥ 0, ≤ 1 | organization | Size dampening: how much more a line costs as the codebase grows, per doubling past 100,000 weighted lines (the cost is min(1, size / bootstrap_lines) + complexity_weight × log2(1 + size / 100,000)). |
| `commit_hours` | number | `1.0` | > 0, ≤ 24 | organization | Hours of a person's attention each commit they author implies, before its time. |
| `subcommit_hours` | number | `1.0` | ≥ 0, ≤ 24 | organization | Hours more for each commit a squash merge folded in (a body that lists two or more bullet lines). |
| `coauthor_shares` | list of number | `[0.5, 0.25, 0.125]` | at least 1 entries, at most 10 entries | organization | Each human Co-authored-by trailer implies this share of commit_hours, in trailer order; the last share applies to every co-author after it. Each from 0 to 1. |
| `ai_coauthor_share` | number | `0.8` | ≥ 0, ≤ 1 | organization | A commit with an AI co-author implies this share of the hours its author's commit would. |
| `event_hours` | number | `1.0` | ≥ 0, ≤ 24 | organization | Hours of attention each comment, review comment and review on the forge implies (GitHub only). |
| `lines_per_hour` | number | `40.0` | > 0, ≤ 10000 | organization | Weighted lines one hour of a person's attention covers. |
| `weekly_hours_cap` | number | `80.0` | > 0, ≤ 168 | organization | The most hours one person's week counts, on a concave curve (h − h³/(3·cap²)), so overtime counts for less and nothing past the cap. |
| `core_min_commits` | whole number | `10` | ≥ 0, ≤ 100000 | organization | Authors with fewer human commits than this are drive-bys: their time counts for nothing. Their share rises to full at core_full_commits, and up to a quarter more for a large share of the history. |
| `core_full_commits` | whole number | `60` | ≥ 1, ≤ 100000 | organization | The human commits at which an author's time counts in full. More than core_min_commits. |
| `small_repository_in_full` | true or false | `true` |  | organization | When no author has reached core_min_commits, everyone's time counts in full: a small repository has no core team to call anyone a drive-by, and read literally every author of it counts for nothing and all its code reads as slop. embry0's departure from the published algorithm; false scores such a repository as the algorithm is written. |
| `outlier_min_lines` | whole number | `2000` | ≥ 1, ≤ 10000000 | organization | Net weighted lines a commit must add to be an outlier, judged by a model on background_models.slop_judge: slop, or a code drop, an import or a move that is not. |
| `outliers_per_year` | whole number | `4` | ≥ 0, ≤ 365 | organization | Outlier commits judged per year of the project's age, the largest first; at least one however young. |
| `judge_prompt` | text | `"You judge one large commit of a software repository: did it add bulk code no\nperson wrote or reviewed line by line (slop, such as a large AI-generated\nchange), or is its size explained by something else (not slop: the project's\ninitial import, a code drop moved in from elsewhere, a restructuring that moved\nfiles, a vendored or generated library, a data or fixture dump)?\nJudge from what the message and the files say. When it is unclear, answer\nslop: false only if the files themselves look moved, vendored or generated."` | at least 1 characters, at most 4000 characters | organization | What the model judging an outlier commit is told slop is and is not. The answer's form (JSON with slop and a reason) is added after it. Applies to commits judged after it changes: a judgment is kept and never asked again, so a change rescores nothing. |
| `level_bounds` | list of number | `[0.2, 0.4, 0.6, 0.8]` | at least 4 entries, at most 4 entries | organization | Where the five levels part: a score below the first bound is level 1, below the second level 2, and so on; at or above the last, level 5. Four bounds, each above the one before, from 0 to 1. |
| `level_names` | list of text | `["Buttered Noodles", "Spaghetti Bolognese", "Lasagna", "Sloppy Joe", "Just The Slop"]` | at least 5 entries, at most 5 entries, each at most 60 characters | organization | The five levels' names, level 1 (the least slop) first. Each one line, each named once. |
| `bots` | list of text | `[]` | at most 200 entries, each at most 200 characters | organization, added to | Bots, as commit names, addresses or forge logins matched whole without regard to case: their commits add lines but no attention, and as a co-author they count as an AI agent does. Beyond the ones every deployment knows ([bot] accounts, noreply@ addresses, known coding agents) and embry0's own commit identities. Each document adds to the list it inherits, so a bot the deployment lists counts for every organization; no layer takes one out, and a bot spelled otherwise is the same one. At most 200 in all, counted with what a write inherits. Was the organization's slop_meter_bots. |
| `ai_agents` | list of text | `[]` | at most 200 entries, each at most 200 characters | organization, added to | AI coding agents beyond the known ones, each its commit address up to and including the @ (aider@, any domain) or a whole address (agent@tools.example), matched without regard to case: a commit one authors adds lines but no attention, and one it co-authors counts ai_coauthor_share of its author's hours. Each document adds to the list it inherits, as bots. At most 200 in all, counted with what a write inherits. |

#### `slop_policy`

What embry0 does with a code job or a finding judged slop: whether and where it is routed, what the classifiers and the reviewer are told, its kinds, its ticket heading and the meter levels it acts on.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `enabled` | true or false | `true` |  | organization, repository | A code job judged slop runs route_template instead of the route triage picked. False: it takes its normal route, the verdict is still recorded on the job, and triage is told so. |
| `route_template` | text | `"slop-cleanup"` | at least 1 characters, at most 100 characters | organization, repository | The pipeline template a code job judged slop runs. A write that changes it, by naming another or by taking the key out, must leave a template that takes a code job: one whose jobs are recorded as code jobs and whose route has a coding step. A template a document routes to cannot be deleted, renamed or changed to stop taking one. A job pinned to the full pipeline takes it only when its route also has review and QA. A template a person named for the job still wins. |
| `min_score_to_route` | whole number | `0` | ≥ 0, ≤ 100 | organization, repository | The least slop_score (0 to 100, how much of the trouble is shape) a slop verdict needs to be routed. 0 routes every slop verdict; one below it takes its normal route. |
| `kinds` | list of text | `["duplication", "dead_code", "half_wired", "contradicting_layers", "symptom_patch", "misleading_docs", "off_pattern"]` | at most 20 entries, each at most 40 characters | organization | The kinds of slop a verdict may name, as lowercase words joined by _. A kind a classifier names that is not here is dropped from its verdict. Describe each in classifier_guide, which is what the classifiers are told. |
| `classifier_guide` | text | `"Tell slop apart from bugs:\n- bug: the behavior differs from what the code, its docs or the ticket intend.\n Fixing it changes behavior.\n- slop: the behavior is what the code says, and the trouble is the code's\n shape. Cleaning it keeps behavior. Kinds: duplication (the same logic in\n more than one place), dead_code (paths, flags or files nothing reaches),\n half_wired (a feature or abstraction started and not finished),\n contradicting_layers (two layers that disagree about one thing),\n symptom_patch (guards, retries, fallbacks or catch-alls stacked on a symptom\n instead of its cause), misleading_docs (comments or docs that say what the\n code does not do), off_pattern (code that ignores the repository's own way).\n- noise: nothing to do.\nA guard, retry or catch-all stacked on a symptom is slop when removing it and\nfixing the shape keeps the outcome. When the code does the wrong thing (keeps\nretrying what can never succeed, drops or duplicates data, answers wrongly),\nit is a bug, even when sloppy code caused it: say bug, and name the slop in\nthe evidence. Do not call a real defect slop to make it look smaller.\nslop_score (0-100) is how much of the trouble is shape rather than behavior:\n0 for a pure bug, 100 for pure slop."` | at most 4000 characters | organization | What triage and the watcher are told slop, a bug and noise are, and what slop_score means, in their system prompts. Name each of kinds in it. |
| `review_guide` | text | `"## This change is a slop cleanup\n\nIt was judged slop, not a bug: it must keep behavior and improve shape.\nApprove only when all of these hold, and request changes otherwise, saying which:\n- behavior is unchanged: the tests pass, and no public behavior, API or output\n moved (removing what nothing reaches is fine);\n- the change removes or merges more than it adds, or is plainly simpler;\n- it adds no new guard, retry, fallback, catch-all or flag to hide a symptom."` | at most 2000 characters | organization | What the reviewer of a change the Slopmaster made is told to check, before its usual instructions. The lines the branch adds and removes are said after it. |
| `ticket_heading` | text | `"Slop, not a bug"` | at most 80 characters | organization | The heading, without its # marks, that the watcher's draft ticket for a finding judged slop opens with, in the tracker it files to. Triage is told to weigh a section under it. |
| `triage_lean_min_level` | whole number or null | `4` | ≥ 1, ≤ 5 | organization | The Slop-O-Meter level (1 to 5) from which triage leans toward slop on a borderline verdict, told with the levels' names (slop_meter.level_names). Null: it is given the reading and never told to lean. |
| `dungeon_min_level` | whole number or null | `2` | ≥ 1, ≤ 5 | organization | The Slop-O-Meter level (1 to 5) from which a repository or an area has a Slop Dungeon on the world map even with no open slop finding. Null: only open slop and recent cleanups make one. |

#### `ui`

What the dashboard shows: the game layer, and the page it opens on.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `game` | true or false | `true` |  | organization | Show the game layer: the guild, the agents' levels, skills and outfits, the Achievements page, the chat box and the Game content tab. While false the dashboard opens on the Overview, and GET /world, its characters and quests, GET /progression and POST /progression/rebuild answer 404. Reviewing a job and the content pack's routes work either way. An organization's value is read by API keys whose repository allowlist covers its repositories: such a key sees the game when any organization it covers has it on. Every other caller, every SSO session among them, reads the deployment's. |
| `home` | text | `"guild"` | one of `"guild"`, `"overview"` | organization | The page the dashboard opens on: guild or overview. While `game` is false it opens on the Overview, whatever this says. A key whose allowlist covers several organizations opens on the page those with the game on agree on, else on the deployment's. |

#### `watcher`

Whether the watcher accepts its drafts without a person and the bar they must clear, whether it skips a window with nothing new, and how long a log signature found clean is not analysed again. A stack's own value of a key wins over the section.

| Key | Type | Default | Allowed | Overridable by | Description |
|---|---|---|---|---|---|
| `auto_accept` | true or false | `false` |  |  | Whether each tick accepts the stack's tracked drafts that clear the bar below without a person: through the path POST /cases/{id}/accept takes, as embry0:auto-accept, each with a case_auto_accepted audit row. A retry after a fix that did not heal, and a draft an owner declined or snoozed, always wait for a person. The actor is rate-limited and the spend caps apply to its jobs. |
| `auto_accept_after_hours` | number | `24.0` | ≥ 0, ≤ 8760 |  | How long a draft waits after it is filed before it may be accepted, so a person can cancel it. |
| `auto_accept_min_severity` | text | `"high"` | one of `"low"`, `"medium"`, `"high"`, `"critical"` |  | The least severity a draft must have to be accepted: low, medium, high or critical. |
| `auto_accept_min_occurrences` | whole number | `10` | ≥ 0, ≤ 1000000 |  | How many times a draft's log signature must have been seen for it to be accepted. |
| `auto_accept_max_per_day` | whole number | `2` | ≥ 0, ≤ 1000 |  | The most drafts a stack accepts in any 24 hours; 0 accepts none. |
| `skip_unchanged_mode` | text | `"shadow"` | one of `"off"`, `"shadow"`, `"on"` |  | Whether a window with nothing new, spiking or regressed is analysed (#291). off: every window with enough lines is. shadow: every window is, and one that would have been skipped is logged (watcher_skip_shadow), so the skips can be checked against what the analyses found. on: such a window is recorded as no_change or skipped_known, with no analysis to pay for. Write on and off in quotes: YAML reads them bare as true and false. |
| `skip_known_hours` | whole number | `24` | ≥ 0, ≤ 8760 |  | Read while a stack skips unchanged windows (its skip_unchanged_mode): how long a log signature that an analysis found no issue in is held. A window whose notable signatures are all held so, or have an open case, is not analysed (skipped_known), unless one is louder than that analysis read by the stack's spike factor. 0 holds none. |

<!-- settings-reference:end -->

## Agent execution & auth modes

embry0 invokes Claude through a pluggable executor layer with two orthogonal config dimensions:

| Dimension | Values | Meaning |
|---|---|---|
| `execution_mode` | `sdk` (default), `cli` (Phase 2) | Agent SDK Python wrapper vs direct `claude -p` CLI subprocess |
| `auth_mode` | `oauth` (default), `api_key` | Claude Max OAuth token vs Anthropic API key |

All 4 combinations are valid in Phase 2+. **Phase 1 supports `sdk` only**; requesting `cli` at any level raises `ERR_INVALID_CONFIG` at resolve time.

### Five-level precedence

Later levels win:

1. **Global** — `Embry0Config.default_execution_mode`, `.default_auth_mode` (env vars `DEFAULT_EXECUTION_MODE`, `DEFAULT_AUTH_MODE`).
2. **Per-repo** — `repo_preferences.execution_mode`, `.auth_mode` columns.
3. **Per-job** — `JobCreateRequest.execution_mode_override`, `.auth_mode_override`.
4. **Per-agent-type** — `agent_definitions.execution_mode`, `.auth_mode` columns.
5. **Pipeline config (triage output)** — `pipeline_config.execution_modes[agent_type]`, `.auth_modes[agent_type]`.

NULL at any level falls through to the previous level. An agent's own modes are cleared back to NULL with `null` on `PUT /api/v1/agents/{type}` (*inherit* on the agent form), or with `clear_execution_mode=true` and `clear_auth_mode=true` on the MCP `agent_update` tool, which leaves out every field it is not given.

### What triage may change about an agent

Triage reads the ticket, so its `pipeline_config` can only narrow an agent: its tools and skills, never adding one, and never its system prompt or MCP servers. The one thing it may add is a skill the agent's row lists in `triage_may_add_skills`, and only from a source the agent's skills already load. Set it on the Agents page (*Skill packs*, "Skills triage may add"), with `PUT /api/v1/agents/{type}` or the MCP `agent_update` tool; [api.md](api.md#agents) has the rules.

### Credentials

- `auth_mode=oauth` requires `CLAUDE_CODE_OAUTH_TOKEN` in `.env` (generate one with `claude setup-token`). Missing token → `ERR_MISSING_OAUTH_TOKEN`.
- `auth_mode=api_key` requires an Anthropic `llm_api_key` account: one in the [credential registry](credentials.md) (dashboard: Infra → Credentials, bound at global scope or to the repo), or, when `DEFAULT_AUTH_MODE=api_key`, `ANTHROPIC_API_KEY` in `.env`. A repo, job or agent that switches to `api_key` while the deployment default is `oauth` needs the registry account. No account → `ERR_CREDENTIAL_MISSING`; an OAuth account resolved for an api-key run → `ERR_MISSING_API_KEY`.

The registry is consulted before the env vars; an OAuth token in `.env` is its last step.

### Safety policy (three rings)

1. **Container isolation** — ephemeral Docker sandbox, non-root, tmpfs workspace.
2. **Path rules** — Claude Code permission rules that deny host paths (`/etc`, `/proc`, `/root`, the home directory's credential folders) and writes to system directories and `.claude/settings*.json`. The SDK executor passes them to the CLI as `--disallowedTools`, which holds them for the whole run, and writes them into `/workspace/.claude/settings.json` (`permissions.deny`), replacing any settings file the repository carries. A pull request review that runs nothing reads no settings from the workspace at all; it gets the same rules as flag settings (`--settings`) instead (#58). The hook below applies them too.
3. **Programmable hook** — `gate_tool_call()` runs as a `PreToolUse` callable in the runner's process. It applies the tool-name allowlist and the dangerous-shell-pattern checks (`evaluate_policy()`), then the path rules, to the file tools and to the paths a shell command names (`embry0/safety/bash_paths.py`). A `Skill` call is checked by the commands the skill runs, as the session loaded it before it started and as its file is now (`embry0/safety/skill_commands.py`); a `ConfigChange` hook keeps the CLI from loading a skill or a settings file again during the session. Fail-closed. What each ring catches, and what it does not, is in [SECURITY.md](../SECURITY.md#what-does-not-hold).

Both execution modes consume the same `SafetyPolicy` data structure via different delivery mechanisms.

## CLI reference

### Production stack (`embry0`)

```bash
embry0 start              # Start the full stack
embry0 start --port 8201  # Start on a custom port
embry0 stop               # Stop the stack
embry0 build              # Build images (clean, no cache)
embry0 build --cached     # Build with Docker cache
embry0 build-sandbox      # Rebuild the sandbox and proxy images (prints the push step)
embry0 health             # Check stack health (with API_KEY set, or --api-key, it lists each watched stack)
embry0 config             # Validate and display config (secrets masked)
embry0 purge              # Remove all Docker artifacts
embry0 purge --volumes    # Remove only volumes
```

### Progression content pack (`embry0 progression-pack`)

```bash
embry0 progression-pack check my-pack.yaml     # Validate offline, every problem by key; exit 1 on one
embry0 progression-pack diff my-pack.yaml      # What applying it would change (a dry run)
embry0 progression-pack apply my-pack.yaml     # Show the diff, then activate it (--yes without a terminal)
embry0 progression-pack export --default       # The shipped default as YAML (-o FILE to write it)
```

Exit codes: 0 done, 1 refused, 2 usage, 3 conflict, 4 orchestrator unavailable, as for `embry0 settings`. See [progression.md](progression.md#from-the-command-line-and-mcp).

### Settings document (`embry0 settings`)

```bash
embry0 settings check settings.yaml     # Validate offline, every problem by key; exit 1 on one
embry0 settings diff settings.yaml      # What applying it would change (a dry run)
embry0 settings apply settings.yaml     # Show the diff, then store it (--yes without a terminal; --allow-unset to unset keys)
embry0 settings set asks remind_hours=12 # Change keys of one section, the rest as stored (KEY=null unsets)
embry0 settings export -o settings.yaml # The stored document, comments included
embry0 settings export --default        # Every key at its default, as comments (offline)
embry0 settings revisions [ID]          # The changes, newest first; or one, with its diff
embry0 settings undo ID                 # Undo the newest change
```

Exit codes: 0 done, 1 refused, 2 usage, 3 conflict, 4 orchestrator unavailable. See [From a file, the command line and MCP](#from-a-file-the-command-line-and-mcp).

### A repository's areas (`embry0 areas`)

```bash
embry0 areas check areas.yaml                 # Validate offline, every problem by key; exit 1 on one
embry0 areas diff acme/widgets areas.yaml     # What applying it would change (a dry run)
embry0 areas apply acme/widgets areas.yaml    # Show the diff, then store it (--yes without a terminal)
embry0 areas export acme/widgets -o areas.yaml # The stored document, comments included
```

Exit codes as for `embry0 settings`. A repository is `group/name` or `group/subgroup/name`; anything else is a usage error (2) before anything is sent. The repository carries no file for its areas; this keeps them in a file of your own. See [areas.md](areas.md).

### The deployment's people (`embry0 people`)

```bash
embry0 people check people.yaml               # Validate offline, every problem by where; exit 1 on one
embry0 people diff people.yaml                # What applying it would add and change (writes nothing)
embry0 people apply people.yaml               # Show the diff, then add and change (--yes without a terminal)
embry0 people export -o people.yaml           # Every person, ready to edit and apply
```

The file is a list under `people`, each entry a person as `export` writes it (`id`, `updated_at`, the fields and `identities`). `apply` adds each entry without an `id` and changes each with one: the fields it gives, and with `identities` the person's identities made exactly those. It deletes nobody: a person left out of the file stays, and removing one is `DELETE /api/v1/people/{id}`. An entry with an `id` must carry the `updated_at` it was exported with (`check` names each one without), which each change sends as `If-Match`, so a person someone changed since is refused (exit 3): export again and redo it. `apply` stops at the first refusal and says which changes it made before it and which it did not. Writing needs an admin key without a repository allowlist. The MCP tools are `people_get` and `people_set` (confirm=true to write; a change needs `expected_updated_at`, the `updated_at` `people_get` answered). See [the API](api.md#people).
