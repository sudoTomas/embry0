# Deploying embry0

How to ship a change to a running embry0 stack, rebuild the images that jobs
run in, and what each ingress exposes. Standing up a host from nothing is
[provisioning.md](provisioning.md); the gates to run before a commit are
[verification.md](verification.md); Postgres backups, restores and password
rotation are [backup-restore.md](backup-restore.md).

## Deploy a change

- **Two `.env` files — know which one you're editing.** Container runtime env comes from the **repo-root `.env`** (`env_file: ../.env` on the orchestrator service): all secrets and tokens (`GITHUB_TOKEN`, `GITHUB_TOKEN__<OWNER>`, `CLAUDE_CODE_OAUTH_TOKEN`, `PROXY_ADMIN_TOKEN`, `API_KEY`, tunnel tokens) must be edited there. `infra/.env` feeds only docker-compose `${…}` interpolation (`POSTGRES_*`, `PROD_PORT`, `COMPOSE_PROFILES`, resource caps) and is not loaded into any container. The values both files carry (`POSTGRES_*`, `MINIO_ROOT_*`, `CLOUDFLARED_TUNNEL_TOKEN`) must be equal (`infra/.env.example`); any other secret still in `infra/.env` is dead weight. When another doc says "`.env`" for a secret, it means the root file.
- embry0 runs in Docker via `infra/docker-compose.yml`. After any code changes, you **must** rebuild and restart the affected containers — with the deploy script, which also leaves the deploy marker the self stack needs (below):
  - Both: `infra/deploy.sh` (from the `main` checkout; refuses on any other branch and on a checkout with uncommitted or untracked changes, which the build would ship under the committed sha; refuses while a job is `running`, and when the running-jobs check gets anything but a 200, such as a 401 from a wrong `API_KEY`, unless `EMBRY0_DEPLOY_FORCE=1`: the recreate interrupts a running job, and although it resumes, the step it was in runs again — see [Deploying while jobs run](#deploying-while-jobs-run))
  - Backend only: `infra/deploy.sh orchestrator` — Frontend only: `infra/deploy.sh frontend`
  - Before it builds, the script checks the dashboard network's range with the host's `python3`, which must be **3.9 or newer** (`embry0/cli/frontend_network.py`, #366). It refuses when `FRONTEND_NETWORK_PREFIX` or `FORWARDED_ALLOW_IPS` differ between the root `.env` and `infra/.env`, or when the shell's environment sets either otherwise than those files (compose takes the environment over both; an `Environment=` line in the systemd unit does the same, which the check cannot see, so keep these two out of the unit). It also refuses when another network overlaps the range, and when the stack's network is on another range. `embry0 start` runs the same check.
  - **nginx and a recreated orchestrator.** nginx looks the orchestrator's address up once, when it loads its config, and a recreated orchestrator can come back on another one: nginx then answers `/api`, `/ws`, `/webhook` and `/health` with 502. `infra/deploy.sh orchestrator` reloads nginx after the recreate. Any recipe that recreates the orchestrator without the frontend needs the same step after it: `docker compose exec frontend nginx -s reload`, from `infra/`.
  - What it runs, if you need it by hand: `cd infra && docker compose build orchestrator frontend && docker compose up -d --force-recreate --no-deps orchestrator mcp frontend`, then `infra/deploy.sh marker <sha> orchestrator frontend` for the marker.
  - `mcp` runs the **orchestrator image** (`image: embry0-orchestrator`, no build of its own), so every orchestrator rebuild leaves it on the old image until it is recreated too; the script recreates it with the orchestrator. Left out of the manual recipe until 2026-09-23, when a deploy shipped a four-day-old MCP server next to a fresh orchestrator.
  - **Deploy marker.** On success the script pushes one line, `deployed <sha>: <services>`, to Loki under `{job="embry0-deploy"}` (URL: `EMBRY0_DEPLOY_LOKI_URL`, else `WATCHER_LOKI_URL` from the root `.env`; unset = no marker, said on stderr). The self stack's `deploy_logql` override selects that job label, and that is how a self case gets past `merged` — a deploy done without the marker leaves its cases there. See `docs/self-watching.md`.
- `infra/deploy.sh` builds the orchestrator and frontend, or the services you name. It does not rebuild the sandbox, QA or proxy images: a change to the code baked into them needs a [rebuild recipe](#images-registry-pins-and-rebuilds) too.
- **The release that adds skill sources** (migration 101) brings a compose change and a sandbox change:
  - The `skills-store` volume, mounted at `/skills` in `orchestrator` and at `/skills:ro` in `dind`, changes `dind`'s configuration, and `infra/deploy.sh` recreates only the services it names (`--no-deps`), so `dind` must be recreated by name. Do it between the pull and the deploy: `git pull`; then, with no job active at all, `cd infra && docker compose up -d --force-recreate --no-deps dind`; then `infra/deploy.sh`. Recreating `dind` restarts the sandbox daemon and kills every sandbox, the sandboxes of paused and awaiting-input jobs included, which is why none `running` is not enough. In this order the orchestrator restarts once, onto a daemon that already carries the mount, so there is no window in which the new orchestrator code mounts a `/skills` path that `dind` lacks, and that one start rebuilds the proxies and the isolation rules up front. (A proxy found missing is also recreated lazily at the next enrol, #626, so recreating `dind` after the deploy would cost the first job that rebuild rather than break it; a second orchestrator restart would only be moving the work forward.) The orchestrator image rebuild creates `/skills` owned by the `orchestrator` user, and the still-empty named volume takes that ownership when the orchestrator first mounts it.
  - `embry0/agents/config_builder.py`, `embry0/agents/invocation.py` and `embry0/sandbox/runner.py` are baked into the sandbox images, so run the sandbox [rebuild recipe](#images-registry-pins-and-rebuilds) too. Until then the skill trees are mounted into sandboxes and the agents ignore them.
  - At first boot the orchestrator syncs the builtin `superpowers` and `local` sources in the background, which needs outbound https to the `superpowers` repository's host; `GET /api/v1/skills/sources` shows `pending` until each is `ready`. To check a deployment: both sources `ready`, `GET /api/v1/skills` lists `superpowers:*`, and a job's `agent_started` event carries `skill_sources`. A startup sync that fails is retried after 60 s, 300 s and 900 s, then left: a source still showing `error` in `GET /api/v1/skills/sources` names the cause in its `error` field; fix that (outbound https, the ref, the tree) and run `POST /api/v1/skills/sources/<id>/sync`.
  - Node overrides written at a template node's top level (`model`, `tools`, `skills` and the rest, #78) start taking effect with this release for every node that has no `config` object. To list the templates that carry them before upgrading, so their owners can review what will change:

    ```bash
    docker exec -i embry0-postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    SELECT id, name FROM pipeline_templates t
    WHERE EXISTS (
      SELECT 1 FROM jsonb_array_elements(t.graph_definition->'nodes') AS n
      WHERE jsonb_typeof(n->'config') IS DISTINCT FROM 'object'
        AND jsonb_strip_nulls(n) ?| ARRAY['model', 'max_budget_usd', 'max_turns', 'effort', 'tools', 'skills',
                                         'prompt_prepend', 'prompt_append', 'custom_prompt', 'custom_tools', 'sandbox']
    )
    ORDER BY name;
    SQL
    ```
- **Rolling back past the release that adds verification runs** (migration 165): delete every `verify` credential binding first. The older release refuses to save a scope that holds one (`unknown role 'verify'`), so no binding of that scope could change, whatever its role. The table and the widened check the migration added stay, and the older release reads neither. List them, then delete them, before the older images start:

  ```bash
  docker exec -i embry0-postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
  SELECT scope_kind, scope_value, credential_id FROM credential_bindings WHERE role = 'verify';
  DELETE FROM credential_bindings WHERE role = 'verify';
  SQL
  ```

  Bind them again after moving forward to this release or a later one.
- The frontend is served via nginx on port 8200 and proxies `/api` to the orchestrator container.
- Always verify health after restart: `curl -s http://localhost:8200/health`

### Deploying while jobs run

Sandboxes run on the agent runtime (the `dind` service, or the rootless
daemon), not in the orchestrator container, and LangGraph saves each job's
graph in Postgres after every node. Recreating the orchestrator therefore
stops a job without losing it (#307):

1. **Drain.** On SIGTERM uvicorn closes its connections (up to 30 s), then the
   orchestrator starts no more jobs: anything dispatched now, and every job
   waiting for a run slot, stays `pending` with its launch record. Running
   jobs get `SHUTDOWN_DRAIN_SECONDS` (default 90) to finish the node they are
   in; each stops at that boundary. One still inside a node at the deadline
   (an agent turn can take far longer) is stopped where it is. Every job
   stopped or held back gets `jobs.interrupted_at` and an "Interrupted" line
   on its timeline, and the agent it left running in its sandbox is killed.
   The orchestrator's `stop_grace_period: 180s` in `infra/docker-compose.yml`
   covers all of this; compose's default 10 s would kill it mid-drain, and
   systemd's `docker compose down` gets `TimeoutStopSec=300` for the same
   reason. Raising `SHUTDOWN_DRAIN_SECONDS` means raising both
   (`tests/unit/infra/test_shutdown_grace.py` holds the arithmetic).
2. **Recovery.** At boot a `running` issue-to-PR job with a checkpoint
   resumes from it: the stale agent in its sandbox is killed, the sandbox is
   re-enrolled with the proxies, and the node that was cut off runs again
   from its start — its agent turn's spend is spent twice. A job that never
   started, or stopped before its graph began, starts again from its launch
   record. Each says so on its timeline.
3. **What still fails.** A QA, onboard or pr-review job that had begun its graph
   (their sub-sandboxes are not re-enrolled), a job with nothing to resume
   from, and a job whose sandbox is gone (the daemon restarted with it:
   `ERR_SANDBOX_GONE`) fail as before. One the drain stopped reads
   `ERR_INTERRUPTED_BY_SHUTDOWN`; one a crash left behind reads
   `ERR_ORPHANED`. Both are stamped `finished_at`, and their issues reopen.
4. **Crash loops are bounded.** A recovery after an unclean stop (a crash,
   an OOM kill, no drain stamp) spends one of `MAX_RESUME_ATTEMPTS` (3); the
   next boot after the last fails the job with `ERR_RESUME_LIMIT`. Clean
   drains never count, so a long job may cross any number of deploys.

Restarting `dind` (or the rootless daemon) still kills every sandbox, and
with them the jobs; `infra/deploy.sh` never touches it: it recreates only the
services it names, with `--no-deps`, so a changed `dind` config (the
skill-sources release above is one) waits until you recreate `dind` by name.
An orchestrator recreate is safe;
the deploy script still asks before one while a job runs because of the
re-run node in 2.

## Ingress

- The Cloudflare tunnel runs as a containerized service (`embry0-cloudflared` in compose), only with the `webhook-tunnel` compose profile. Configuration (hostname, target service, allowed paths) lives in the Cloudflare-side tunnel config, not in this repo. Create a tunnel in the Cloudflare dashboard, then put its token in `infra/.env` as `CLOUDFLARED_TUNNEL_TOKEN`, next to `COMPOSE_PROFILES=webhook-tunnel`, and in the root `.env` as both `CLOUDFLARED_TUNNEL_TOKEN` and `TUNNEL_TOKEN` (`docs/webhooks.md`, step 2). Webhooks-only by design, and its path restriction is configured on the Cloudflare side, not here. The dashboard has its own tunnel (`cloudflared-dashboard`, profile `dashboard-tunnel`), behind SSO, through the hardened public vhost rendered from `DASHBOARD_PUBLIC_HOSTNAME` (`docs/sso.md`). Without that tunnel, the dashboard and the full API stay LAN-only at `:8200` — provided the webhooks tunnel is restricted to its paths (below).
- **Or with OpenTofu.** [`infra/tofu/modules/cloudflare-tunnel`](../../infra/tofu/modules/cloudflare-tunnel/README.md) creates either tunnel with its DNS record, in place of the dashboard clicks and `infra/cloudflared-dashboard/provision.sh`, which keep working. With `exposure = "webhooks"` it writes the webhooks tunnel's ingress itself: only the webhook routes in the table below, anchored, then a 404, and its plan fails if the ingress would route anything more. Its `tunnel_token` output is the `CLOUDFLARED_TUNNEL_TOKEN` above. Keep your root module and state outside this repository ([`infra/tofu/README.md`](../../infra/tofu/README.md)).
- For local development without a public URL, use the smee.io relay: set `WEBHOOK_DEV_MODE=true`, leave `GITHUB_WEBHOOK_SECRET` empty and set an `API_KEY` (or use `AUTH_DEV_MODE=true` for an instance with no API auth at all), then run `npx smee-client --url https://smee.io/<channel> --target http://localhost:8200/api/v1/webhook`. `WEBHOOK_DEV_MODE=true` is required because smee re-serializes the payload, invalidating GitHub's HMAC signature. See `docs/webhooks.md` for full steps. Never use this configuration in production.

### What each ingress reaches

Check a new or changed route against this table. The orchestrator publishes
no host port; everything below reaches it through the frontend's nginx.

| Path | Dashboard tunnel | Webhooks tunnel | LAN, `:8200` |
|---|---|---|---|
| The dashboard (`/`, `/assets/`) | yes | no | yes |
| `/api/v1/webhook`, `/api/v1/webhook/linear`, `/api/v1/webhook/gitlab` | 404 | yes | yes |
| `/api/v1/telegram/callback` | 404 | yes, when Telegram is configured | yes |
| `/api/v1/teams/messages` | 404 | on the bot hostname only, with `expose_bot` | yes |
| `/api/v1/webhook/alertmanager` | 404 | no | yes |
| `/api/v1/internal/` | 404 | no | yes |
| Every other `/api/` route, and `/ws/` | yes | no | yes |
| `/mcp` | yes | no | yes |
| `/health` | yes | no | yes |
| `/metrics` | no | no | no |

- **Dashboard tunnel** (`cloudflared-dashboard`): its ingress, rendered from
  `infra/cloudflared-dashboard/config.yml.template`, sends only
  `DASHBOARD_PUBLIC_HOSTNAME` to nginx and answers 404 for every other
  hostname. nginx serves that hostname from the hardened public vhost
  (`frontend/nginx/dashboard-public.conf.template`), which refuses the webhook,
  Telegram and internal paths and adds a Content-Security-Policy and HSTS.
- **Webhooks tunnel** (`cloudflared`, profile `webhook-tunnel`):
  remote-managed, so its hostname and path rules live in Cloudflare, not in
  this repo. It points at `http://frontend:80`, whose LAN vhost serves
  everything. The "yes" and "no" in its column hold only once the tunnel is
  restricted to the webhook routes (plus the Telegram callback, when
  `TELEGRAM_WEBHOOK_URL` points at it); unrestricted, its hostname reaches the
  dashboard and the whole API, without the public vhost's hardening. The
  `cloudflare-tunnel` module with `exposure = "webhooks"` applies that
  restriction and refuses a plan that would widen it.
- **Bot hostname** (question cards, [teams.md](../teams.md)): a second
  hostname on the webhooks tunnel, the one the Teams app's messaging
  endpoint names. The `cloudflare-tunnel` module's `expose_bot` routes
  exactly `^/api/v1/teams/messages$` on `bot_hostname` and nothing else
  there, and no webhook path; its plan fails for any rule that would widen
  it. The card-image route joins it when card images arrive. nginx's LAN
  vhost serves the path; the public dashboard vhost refuses `/api/v1/teams/`.
- **Authentication applies on every path,** whichever ingress reaches it.
  "API authentication" in [SECURITY.md](../../SECURITY.md#what-holds) lists
  the routes that take something other than an API key or an SSO session.
- **`/api/v1/webhook/alertmanager`** is meant for an Alertmanager on the same
  network, which posts to the orchestrator directly; do not expose it.
- **`/metrics`** is served only on the orchestrator's port 8000, which
  Prometheus scrapes over the compose network. nginx proxies no `/metrics`
  location, so a request to `:8200/metrics` gets the dashboard
  ([metrics.md](metrics.md)).

## Images: registry, pins and rebuilds

- **Under `AGENT_RUNTIME=rootless`** ([provisioning.md](provisioning.md#10-a-rootless-sandbox-daemon)) there is no registry, no pins and no `init-push-images`: the sandbox and proxy images are built on the rootless sandbox daemon itself and run by local tag. Every recipe below then becomes the same `docker compose --profile images build …` prefixed with `DOCKER_HOST=unix:///run/embry0-sandbox/docker.sock`, followed by `docker compose up -d --force-recreate orchestrator` (no `init-push-images`). Commands below that run `docker exec embry0-dind docker …` run as `DOCKER_HOST=unix:///run/embry0-sandbox/docker.sock docker …` on the host, with a bare image name instead of `registry:5000/…`.
- The `embry0-sandbox`, `embry0-sandbox-dev-python`, `embry0-sandbox-dev-jvm-python`, `embry0-sandbox-qa`, and `embry0-proxy` images are pushed to the in-stack `registry:5000` sidecar at bootstrap by the `init-push-images` compose service; DinD pulls them on first reference. The `IMAGE_REGISTRY` env var controls the prefix at orchestrator-launch time and **must be set in the root `.env`** — `IMAGE_REGISTRY=registry:5000` for compose, your registry URL on K8s. The code default is EMPTY (`config.py:image_registry`), not `registry:5000`: without it the orchestrator asks DinD for bare image names, gets `pull access denied`, and crash-loops at startup.
- The registry refuses anonymous clients and embry0 images run by digest (#523): `registry-auth-init` generates the login into the `registry-auth` volume, `init-push-images` records each pushed digest in the `image-pins` volume, and the orchestrator refuses to start without either. The pins are read at startup, so a rebuild must recreate `init-push-images` and the orchestrator together (every recipe below does). The docker CLI inside `embry0-dind` has no login: it can run images DinD already holds but cannot pull. Details: `docs/ops/provisioning.md`, "The registry login and the image pins".
- **MinIO runs Silo** (`docker.io/pgsty/silo`, pinned by tag and digest in `infra/docker-compose.yml`), the community fork of MinIO, since #573: MinIO's own images can no longer be pulled. Silo uses MinIO's on-disk format, variables, S3 API and `/data` path, so a deployment that ran `quay.io/minio/minio` switches on the same `minio-data` volume, with no migration. `infra/deploy.sh` does not recreate `minio`, and the orchestrator no longer depends on it, so a deployment keeps running its cached image until you switch. Do not prune that image before then: MinIO could not start again. To switch, copy the volume and save the old image first ([backup-restore.md](backup-restore.md#minios-data-volume)), then:
  ```bash
  cd infra
  docker compose pull minio
  docker compose up -d minio
  docker inspect embry0-minio --format '{{.State.Health.Status}}'   # healthy within a minute
  ```
  The orchestrator needs no restart. It prepares the `qa-artifacts` bucket in the background and retries until MinIO answers (`qa_minio_unavailable` warnings, then `qa_minio_ready`). Until then the QA routes answer 503 and QA jobs fail at sandbox setup. A plain `docker compose up -d` or `embry0 start` also switches, because the `minio` service changed.
- **First-time bootstrap (fresh deploy).** From `infra/` (a new host also needs the rest of [provisioning.md](provisioning.md)):
  ```bash
  cd infra
  docker compose --profile images build   # builds frontend, orchestrator, sandbox, dev-python, dev-jvm-python, qa, proxy
  docker compose up -d                    # registry-auth-init → registry → init-push-images → dind → orchestrator → frontend
  ```
- **After code changes to `embry0/sandbox/`, `embry0/safety/`, `embry0/agents/`, or the sandbox-baked `embry0/execution/` modules** (rebuild + repush + restart orchestrator):
  ```bash
  cd infra
  docker compose --profile images build sandbox-image-builder dev-python-image-builder dev-jvm-python-image-builder qa-image-builder
  docker compose up -d --force-recreate init-push-images orchestrator
  ```
  The BASE sandbox image (not just QA) bakes in `embry0/sandbox/`, `embry0/safety/`, `embry0/agents/`, and `embry0/execution/{events,agent_runner,auth_provider,docker_client}.py` (see `infra/Dockerfile.sandbox`) — a change to any of those is invisible to agents until the images are rebuilt. `dev-python-image-builder`, `dev-jvm-python-image-builder` and `qa-image-builder` must build alongside the base sandbox: `init-push-images` pushes `embry0-sandbox-dev-python:latest`, `embry0-sandbox-dev-jvm-python:latest` and `embry0-sandbox-qa:latest` too, and fails startup if any of those tags is missing from the host daemon (`tests/unit/infra/test_image_wiring.py` keeps the push list and the profile seeds in agreement) (the QA image additionally bakes `embry0/execution/sandbox_manager.py`).
  **Pre-built per-repo QA images are NOT rebuilt by that recipe.** `embry0 build-qa-image` makes them by `docker commit` of a QA sandbox, so each one carries the sandbox code of the day it was built. Every build records the base image it was committed from (`qa_image_tags.base_image` / `.base_image_digest`); once `embry0-sandbox-qa` is rebuilt, QA selection skips the now-stale image (one `qa_prebuilt_image_stale` warning per repo; the run falls back to the base image + warm volume — slower, correct) and `GET /api/v1/stats` lists it under `qa_prebuilt_images.stale`. Nothing rebuilds it automatically.
  A sandbox image built before the runner's execute-only interpreter (`/usr/local/bin/embry0-runner-python`), its result mark (`--result-nonce`) or its config on stdin (`--config-stdin`) runs no agent, and one built before the chat-completions providers' route through the llm-proxy (`--llm-proxy`, ADR 0033) runs no agent on those providers: the run fails with `ERR_SANDBOX_IMAGE_STALE`, naming the image and what it lacks, before anything ran, with a `sandbox_runner_stale_image` error and `embry0_sandbox_runner_stale_image_total{outcome="interpreter_missing"}`, `{outcome="result_unmarked"}`, `{outcome="llm_proxy_missing"}` or `{outcome="config_stdin_missing"}` (profile images built `FROM` an older base are such images too). Rebuild it (below). Such an image is known by the daemon's answer to `docker exec`: exit 126 (Docker 27, the stack's DinD) or 127 (Docker 29) with its `OCI runtime exec failed: … stat /usr/local/bin/embry0-runner-python: no such file or directory` line as the exec's only output, which arrives on stdout, not stderr. An exec the daemon could not start any program for fails as `ERR_SANDBOX_AGENT_START_FAILED`, saying that line. The runner starts closed to the sandbox's other processes only because sandboxes run without capabilities (`--cap-drop=ALL`): a change that gives `docker exec` `CAP_DAC_OVERRIDE` or `CAP_DAC_READ_SEARCH` starts it open, which each run reports as a `sandbox_runner_open_at_start` warning.
  After the recipe above:
  ```bash
  # which repos need a rebuild (stale = base rebuilt since; unknown = built before digests were recorded)
  # (the key goes to curl on stdin, so it never appears in a process list)
  docker exec embry0-orchestrator sh -c 'printf "Authorization: Bearer %s\n" "$API_KEY" | curl -s -H @- localhost:8000/api/v1/stats' | jq .qa_prebuilt_images
  # rebuild one (minutes; clones the repo and runs its install) — an unchanged lockfile no longer skips a stale image
  docker exec embry0-orchestrator embry0 build-qa-image --repo <owner>/<repo> --branch <branch>
  # verify a given image carries today's runner and its interpreter — prints a count >= 1 (0 = stale image)
  docker exec embry0-dind docker run --rm --network none --entrypoint sh registry:5000/<image_tag> -c 'test -x /usr/local/bin/embry0-runner-python && grep -c -e --result-nonce /app/embry0/sandbox/runner.py || echo 0'
  ```
  **Before deploying a release that refuses an image** (#673 and later), find the images it would refuse and rebuild them first: from that deploy on, each fails its runs with `ERR_SANDBOX_IMAGE_STALE`.
  ```bash
  # what the running orchestrator met since it started, which a deploy restarts: each outcome is 0 when none
  # (an orchestrator restarted since the last deploy: Prometheus's increase(embry0_sandbox_runner_stale_image_total[<since the deploy>]))
  docker exec embry0-orchestrator curl -s localhost:8000/metrics | grep '^embry0_sandbox_runner_stale_image_total'
  # the sandbox profiles' base images, each checked as a sandbox runs it (embry0's qualify_image): under registry:5000/
  # unless the name's first path segment names another registry host (a '.', a ':' or localhost), and by the digest
  # the image pins hold for it when they hold one, since a pinned profile runs @digest, not its tag
  pins=$(docker exec embry0-orchestrator cat /run/embry0/image-pins/pins)
  docker exec embry0-orchestrator sh -c 'printf "Authorization: Bearer %s\n" "$API_KEY" | curl -s -H @- localhost:8000/api/v1/sandbox-profiles' \
    | jq -r '.[].base_image' | sort -u | while read -r image; do
        image=${image#registry:5000/}
        first=${image%%/*}
        if [ "$first" != "$image" ] && case "$first" in *.*|*:*|localhost) true ;; *) false ;; esac; then
          ref=$image
        else
          case "${image##*/}" in *:*|*@*) named=$image ;; *) named=$image:latest ;; esac
          digest=$(printf '%s\n' "$pins" | awk -v n="$named" '$1 == n {print $2}')
          ref=registry:5000/$image${digest:+@$digest}
        fi
        printf '%s: ' "$ref"
        docker exec embry0-dind docker run --rm --network none --entrypoint sh "$ref" -c 'test -x /usr/local/bin/embry0-runner-python && grep -c -e --result-nonce /app/embry0/sandbox/runner.py || echo 0'
      done
  ```
  Under `AGENT_RUNTIME=rootless` there is no registry and no pins: run the same check on the host as `DOCKER_HOST=unix:///run/embry0-sandbox/docker.sock docker run --rm --network none --entrypoint sh "$image" -c '…'`, by each profile's bare `base_image`.
  Then the prebaked QA images above (`qa_prebuilt_images`: `stale`, `unknown`).
  The `embry0` console script works inside the orchestrator container and defaults to the in-container API (`EMBRY0_API_URL=http://localhost:8000`, set in the image); the image build fails if it ever stops working.
- **Refreshing OS packages.** Every image upgrades its distribution's packages in one early layer, and every build after the first reuses that layer from its cache: CI's GitHub Actions cache and the host's own. So a security fix Debian or Alpine publishes later never reaches an image by itself, and CI's Trivy step starts failing on a CRITICAL that is already fixed. To pick fixes up, raise `OS_PACKAGES_REFRESHED` (a date) in all five Dockerfiles (`infra/Dockerfile.orchestrator`, `infra/Dockerfile.sandbox`, `infra/Dockerfile.sandbox.qa`, `infra/Dockerfile.proxy`, `frontend/Dockerfile`) in one pull request. `tests/unit/infra/test_os_packages_refresh.py` keeps them on one date. After it merges, `infra/deploy.sh` rebuilds the orchestrator and frontend; the sandbox, QA and proxy images need the two recipes below.
- **Python packages come from `uv.lock`** (#286), at the versions CI tests. The orchestrator image installs the whole lock: the build exports it with uv (`uv export --locked`), pip installs that with every hash checked, and embry0 itself goes in editable (`pip install --no-deps -e .`, #334). The proxy image installs the lock's `proxy` dependency group (`uv export --only-group proxy`: aiohttp, httpx, structlog and what they need) the same hash-checked way. The sandbox images (`embry0-sandbox`, its `dev-python` and `dev-jvm-python` stages, and `embry0-sandbox-qa`) install the `sandbox` group (#288): claude-agent-sdk, anthropic, httpx, langchain-core, structlog and what they need, so the Claude CLI agents run is the one bundled in the locked claude-agent-sdk. Every one of these builds ends its install with `infra/scripts/check-image-lock.py`, which fails the build when an installed package is not at the version its export pins, is not in it at all (pip and embry0 excepted), is installed twice, or when a package the export pins is missing. The dev stages then add Poetry, a tool for the target repository, from the lock's `poetry` group (#645) the same hash-checked way, and check the stage against both groups: the group is locked with the rest, so Poetry shares the `sandbox` group's versions and cannot move one of them, and a Poetry bump is a lock change like any other. It is Poetry 2 since #331: a repository's dev check that runs `poetry install --no-dev` or `poetry lock --no-update` now fails (use `--without dev` or `--only main`, and plain `poetry lock`, which keeps the locked versions), and `poetry shell` and `poetry export` are not installed. A lock file Poetry 1.x wrote still installs.
  - **A dependency bump** changes `pyproject.toml` and `uv.lock` together (`uv lock`, or `uv lock --upgrade-package <name>`), and CI tests it with `uv sync --locked`. A rebuild with an unchanged lock installs the same versions, and a `pyproject.toml` edit without its lock change fails the image build (`--locked`).
  - **After a lock change merges**, `infra/deploy.sh` rebuilds the orchestrator, and `mcp` with it. The dependency layer is keyed on `pyproject.toml` and `uv.lock`, so a source-only change still reuses it. If the change moves aiohttp, httpx, structlog or a package they need, run the proxy recipe below too; a new package the proxy imports goes into the `proxy` group in `pyproject.toml`. If it moves a package of the `sandbox` group or one they need (`uv export --only-group sandbox` lists them), and a claude-agent-sdk bump is always one (Dependabot opens it as a pull request of its own), run the [sandbox recipe above](#images-registry-pins-and-rebuilds): `infra/deploy.sh` does not rebuild the sandbox images, so until then agents keep running the old versions. A new package that code baked into the sandboxes imports goes into the `sandbox` group, with its range in the dependencies (or the dev extra, for a package only the sandbox imports, as anthropic is); `tests/unit/infra/test_sandbox_image_lockfile.py` fails until it is there.
  - **The uv that exports the lock** is the `uv` stage of `infra/Dockerfile.orchestrator`, `infra/Dockerfile.proxy`, `infra/Dockerfile.sandbox` and `infra/Dockerfile.sandbox.qa`: CI's `UV_VERSION`, pinned by tag and digest. Move the five together; `tests/unit/infra/test_image_lockfile.py` fails while they differ. Dependabot proposes a new uv image in a pull request of its own, which passes once `UV_VERSION` is raised in it. The builds pull it from `ghcr.io` and mount it into the steps that run it, so uv is never copied into an image. `RUN --mount` needs BuildKit, which `docker build` and `docker compose build` use by default.
- **npm in the sandbox images is pinned by its sha512.** `infra/Dockerfile.sandbox` and `infra/Dockerfile.sandbox.qa` install npm with `infra/npm/install-npm` (#317, #823), which pins one release (`NPM_VERSION`, 12.2.3) and the sha512 of its tarball (`NPM_SHA512`, the registry's `dist.integrity` in hex), checks the download against it, and has npm install that file offline, so a tarball the registry serves under the same version but with other content fails the build. A bump of npm changes both values together; the script says how to take the new sha512, and `tests/unit/infra/test_sandbox_npm_pin.py` fails while either is missing or malformed, or while a Dockerfile installs npm from the registry by name.
- **npm in the sandbox images runs on tar 8.** In the same step as `install-npm`, `infra/npm/use-tar8` replaces the tar 7 that npm vendors, whose HIGH advisories only tar 8 fixes, with one tar 8 release checked by its sha512, and applies `infra/npm/tar8.patch`, which moves npm's tar calls (its own, pacote's, libnpmdiff's and node-gyp's) to tar 8's API. tar 8 stops reading at the end of the archive, before the end of the gzip data, so the patch has pacote and node-gyp read each download to its end, and pacote check its gzip CRC and length as tar 7 did: with no integrity to check a download against (a URL or hosted git dependency, a registry without `dist.integrity`), they are what refuses one that is cut short or changed. The check also keeps tar 7's limit on the decompression ratio (1000, `TAR_ABORT`) over the whole download, since tar 8 applies it only to what it reads. The build then runs `infra/npm/check-tar8.js`, offline, which packs, installs and diffs with that npm and checks that a download whose end arrives late is recorded with its integrity, and that a changed, cut or decompression-bomb download is refused. The patch is made for one npm release: a bump of npm fails the build, and `tests/unit/infra/test_sandbox_npm_tar.py`, until the patch is made for the new npm, or an npm that vendors tar 8.0.5 or later is pinned and `use-tar8`, `tar8.patch` and `check-tar8.js` are removed. A change to `infra/npm` reaches agents only through the [sandbox recipe above](#images-registry-pins-and-rebuilds).
- **After code changes to `embry0/execution/proxy/`, or to another module the proxy image copies** (`infra/Dockerfile.proxy` lists them: `embry0/safety/redaction.py`, which the context proxy redacts with, `embry0/safety/patterns.py`, `embry0/safety/xai_denials.py`, `embry0/execution/tls.py` and `embry0/git_refs.py`):
  ```bash
  cd infra
  docker compose --profile images build proxy-image-builder
  docker compose up -d --force-recreate init-push-images orchestrator
  ```
  `infra/deploy.sh` does not rebuild the proxy image, so deploying a release that changed this directory or one of those modules needs this recipe too (the credential registry's first release did: the proxies now accept an empty baked token). Then run `embry0 credentials import-env` inside the orchestrator (`docker exec embry0-orchestrator embry0 credentials import-env`), so the credential registry holds the accounts the proxies are given ([credentials.md](../credentials.md)).
