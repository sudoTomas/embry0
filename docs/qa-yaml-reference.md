# QA config Reference (qa.yaml v2)

How a target repo opts into embry0's QA pipeline. The qa.yaml v2 document is
**stored in the embry0 DB** (`repo_qa_configs`, RAV-1251/RAV-1253) — target
repos carry **no** config file. The document is the entire integration
contract: it tells the QA orchestrator which apps to boot, how to boot them,
how to know they're up, and what "passing" means. Its optional `app_local:`
section carries per-app heavy overrides (the DB-native replacement for the
retired `apps/<name>/.embry0/app.yaml` tree files).

- **Authoritative schema:** `embry0/workflows/qa/qa_yaml_v2.py` (Pydantic).
- **Merge logic:** `embry0/workflows/qa/qa_yaml_resolve.py`.
- **Worked examples:** `tests/fixtures/qa-yaml-corpus/v2/` and
  `tests/fixtures/toy-monorepo/.embry0/qa.yaml`.

> **Storing the document.** Four write surfaces, all schema-validated:
> `PUT /api/v1/repos/{owner}/{repo}/-/qa-config` (raw yaml body), the dashboard
> config editor (`/qa/repos/<repo>/config`), the `qa_config_set` MCP tool,
> and onboarding/bootstrap (below). A repo with no stored config fails QA
> runs with a clear "no QA config stored in embry0" error.
>
> **Checking it first.** `POST /api/v1/repos/{owner}/{repo}/-/qa-config/check`
> takes the same raw body and stores nothing. Beyond the schema, it reports
> what every run would stop on: a `sandbox_profile` that does not exist or
> has no browser, a `workspace_provider.type` that is not installed, and an
> app with no ready check. It answers `{ok, problems, warnings, summary}`.
> The warnings name what a person should confirm first, such as an address
> outside the test computer or a missing Docker access grant. A refused
> `PUT` answers 422 with one plain sentence per error, saying where (the
> setup's own words, with an app, a package or an `app_local` entry said by
> its position, such as `app 2`) and what kind of problem it is. It repeats
> no key, name or value the text holds: a key embry0 does not know is said
> by the nearest one it does, and a value a check quotes as `'…'`.
>
> **Onboarding an existing repo (EMB-50):** `embry0 onboard <owner/repo>`
> runs the onboarding agent — it analyzes the repo, drafts this document,
> validates it (schema + a boot/ready-check smoke run), and stores it in
> the DB.

> **v1 is dead.** The old single-app schema (`version: 1`, top-level `mode` /
> `startup:` / `frontend_url`) is read **only** by the migrator. Convert with
> `embry0 migrate-qa-config` (`--write` backs the old file up to
> `qa.v1.yaml.bak`).

---

## How the file is used at runtime

1. You create a QA job: `POST /api/v1/jobs` with `{repo, pipeline:"qa", branch}`
   (or QA runs automatically as the verify stage of an issue→PR job when triage
   sets `needs_qa=true`).
2. The orchestrator boots a bootstrap sandbox and clones the repo at `branch`
   (for the diff + workspace staging). The config is loaded from the embry0
   DB — a missing row fails the run with a clear "no QA config stored in
   embry0" error; a schema error fails it with `qa.yaml v2 parse failed: …`.
3. The **workspace provider** diffs the branch against its `affected_filter`
   base and computes the **affected set** — which declared apps changed, directly
   or via a changed shared package.
4. With `qa_required: auto`, only the affected apps are QA'd; the orchestrator
   validates the affected set against your `apps:` keys (an affected app **not**
   declared under `apps:` is skipped; when that leaves nothing selected, the QA
   comment and a `qa_no_apps_to_qa` log line name the undeclared apps; a run
   that selects nothing fails with `ERR_QA_NO_APPS` when its diff is empty or
   could not be computed, because the fetch or the merge base failed; a branch
   job whose selection was only deployed targets passes instead when the config
   declares no managed app), then fans out up to
   `parallelism.max_concurrent_apps` at a time. Each app is booted with its
   `boot_command`, waited on via `ready_checks`, optionally seeded and e2e-tested,
   then the QA agent drives `frontend_url` against the acceptance criteria.

---

## Top-level schema

```yaml
version: 2                       # required, must be the integer 2

workspace_provider:              # required — how the affected set is computed
  type: npm-workspaces-turbo     # or static-apps (the two shipped providers)
  config: { ... }                # provider-specific (see below)

defaults: { ... }                # baseline applied to every app
cache: { ... }                   # build-cache layers (sane defaults; usually omit)
qa_required: auto                # auto | always | never   (default: auto)
parallelism:
  max_concurrent_apps: 8         # 1..64 (default: 8)

apps: { ... }                    # the apps embry0 may boot (the core section)
packages: { ... }                # shared packages + cascade behaviour
conditional_acceptance_criteria: [ ... ]   # relevance-gated criteria groups (EMB-39)
```

Every block uses Pydantic `extra="forbid"` — **an unknown/misspelled key is a
hard validation error**, not a silent ignore.

### `workspace_provider`

| Field | Type | Notes |
|---|---|---|
| `type` | str, required | `npm-workspaces-turbo` or `static-apps` (EMB-32). |
| `config` | dict | Provider-specific. `config.root` (any provider) runs it on a repo **subdirectory** — e.g. a turbo workspace under `frontend/`; changed-file paths are rebased automatically. |

`static-apps` (EMB-32) — declared apps, no discovery, for repos where
workspace discovery doesn't map (mixed-language monorepos, non-npm stacks):

```yaml
workspace_provider:
  type: static-apps
  config:
    apps:
      hub: { prefixes: ["apps/hub/", "shared/"] }   # affected when a changed file matches
      leads: {}                                     # no prefixes -> always affected
# or the short form (every app always affected):
#   config: { apps: [hub, leads] }
```

The `apps:` keys must be the names declared here (`hub`, `leads` above). A key
the provider does not declare fails the run with `ERR_QA_CONFIG_INVALID`.

`npm-workspaces-turbo` `config` keys (see the toy-monorepo fixture):

| Key | Example | Meaning |
|---|---|---|
| `affected_filter` | `"[origin/main]"` | Diff base for "what changed". |
| `turbo_config_path` | `turbo.json` | Where the Turbo task graph lives. |
| `apps_glob` | `apps/*` | Mirror your npm `workspaces`. |
| `packages_glob` | `packages/*` | Mirror your npm `workspaces`. |

### `defaults` (applied to every app unless overridden)

| Field | Type | Default | Notes |
|---|---|---|---|
| `mode` | `process` \| `dind` | `process` | **Repo-wide** — there is no per-app `mode`. `process` for plain dev servers; `dind` when boot needs Docker — that also needs a DinD profile and an admin's Docker access grant for the repo, see [Docker access](#docker-access-mode-dind). |
| `sandbox_profile` | str | `slim` | e.g. `slim`, `qa-jvm`, `qa-external` (browser + LAN egress, no DinD. Tests an app it starts as a process, or one deployed elsewhere. Clone it to set `extra_hosts` vhost aliases). A profile with DinD (`qa-jvm`) is refused for a repo without the [Docker access](#docker-access-mode-dind) grant. |
| `ready_checks` | list of check | `[]` | See below. An app whose merged ready_checks end up empty **by omission** fails validation (`infra_error` — boot would "pass" with zero verification). To deliberately skip verification, set `ready_checks: []` explicitly on the app or its app-local config (acknowledged opt-out). `deployed` apps always require non-empty checks. |
| `boot_timeout_seconds` | int 1..3600 | `600` | |
| `seed_command` | str \| null | none | Optional data seed after boot. |
| `seed_timeout_seconds` | int 1..1800 | `120` | |
| `e2e` | e2e block \| null | none | See below. |
| `auth` | auth block \| null | none | Pre-authenticate the QA browser via a Playwright storageState — see the `auth:` section below. |
| `acceptance_criteria_template` | list of str | `[]` | Default criteria the QA agent drives per app. |
| `browser_backend` | str \| null | none | Browser backend the QA agent drives (`playwright` or `vibium`, both baked into the QA image — validated against the backend registry, unknown names are parse errors). Unset inherits the deployment default (`qa_browser_backend_default`, itself `playwright`). Full precedence: job override > `app_local` > `apps.<name>` > `defaults` > deployment default. `vibium` is vibium 26.11.16: the agent locates elements with exact locators (`browser_find`'s `css`, `role`, `text`, `label`, `placeholder`, `testid`, `alt`, `title`, `xpath`) or a plain description matched against the page's names and roles, sets checkboxes with `browser_set`/`browser_unset`, and has no model-backed tools (`vibium_run`, `vibium_check`) and no recording upload: the server starts with no model and no station configured, and the safety policy refuses the tool-call arguments that would name one. Those checks bind the MCP server only: the `vibium` command line, which the agent can run through Bash, is governed by the Bash checks and the sandbox's network boundary. |
| `guardrails` | list of str | `[]` | EMB-31: absolute DO-NOT rules for the QA agent (e.g. "never click Send"). Injected into `job.json` and enforced by the agent's system prompt; violations are reported as `anomalies[]` with `category: guardrail_violation` and surfaced prominently on the dashboard. **Merged as a UNION** with per-app/app-local guardrails — a narrower layer can add rules but never remove inherited ones (unlike acceptance criteria, which replace). |

### Docker access (`mode: dind`)

`mode: dind` boots the app with `docker compose` against the stack's shared
Docker daemon (DinD). That daemon also runs the credential proxies and every
other job's sandbox, so **code from the repo can control the shared Docker
daemon, including the proxies holding your tokens** — its tests, compose
files and Dockerfiles all run with that reach.

Nothing in this document grants it. A sandbox profile with `dind_enabled`
(the builtin `qa-jvm`, or your own) only asks for the daemon; the sandbox gets
it when an admin has also granted the repo Docker access — on the repo page in
the dashboard, or `PUT /api/v1/repos/{repo}/-/docker-access {"enabled": true}`
(admin tier, audited). Without the grant, a sandbox on such a profile is
refused before it starts, and the app reports an infra failure that names the
endpoint. Grant it only to repos whose code you trust as much as the host.

Prefer `mode: process` with a profile that has no DinD wherever the app can
run without Docker, and `target: deployed` for an app that already runs
elsewhere.

### `apps:` — `{ <app_name>: AppEntry }`

`app_name` must match what the workspace provider reports. Lightweight overrides
only — heavy overrides go in the document's `app_local.<name>:` section (below).

| Field | Type | Required | Notes |
|---|---|---|---|
| `target` | `managed` \| `deployed` | | Default `managed`. `deployed` = the app is **already running outside the sandbox** — see below. |
| `boot_command` | str | ✅ for `managed` | Command that starts the app. **Forbidden for `deployed`** — the app is already running. |
| `frontend_url` | str (http/https) | ✅ | URL the QA agent's headless browser hits. Must be reachable **from inside the sandbox** (in `dind`, a container hostname — not `localhost:<host_port>`). |
| `sandbox_profile` | str | | Overrides `defaults`. |
| `ready_checks` | list | | Replaces `defaults` (not merged). `[]` here is an explicit opt-out of boot verification. |
| `boot_timeout_seconds` | int 1..3600 | | |
| `seed_command` | str | | **Forbidden for `deployed`** — never seed an externally running instance. |
| `e2e` | e2e block | | |
| `guardrails` | list of str | | EXTENDS `defaults.guardrails` (union) — never replaces. |
| `auth` | auth block | | Overrides `defaults`. **Allowed for `deployed`** — pre-authenticating against an external instance is the primary use case. |
| `browser_backend` | str | | Overrides `defaults.browser_backend` for this app. |
| `when` | `{ changed_paths: [glob, …] }` | | **`deployed` only** (schema error on `managed` — those are gated by the provider's affected-set). Relevance gate: on a run with a non-empty diff, the app runs only when a changed file matches one of the globs (same grammar as `conditional_acceptance_criteria.when.changed_paths`; bad globs are parse errors). Empty-diff runs (standalone / main) still run everything. Absent = always run. |

### `target: deployed` — QA against an already-running deployment

For a `deployed` app the pipeline skips boot and seed entirely; `ready_checks`
become a **liveness gate on the external URL** (probed from inside the sandbox,
same as always) before any agent time is spent. Rules and behavior:

- `boot_command` and `seed_command` are schema errors; `mode` is forced to
  `process` (no DinD, no per-subtask network).
- `frontend_url` and every declared ready_check must NOT point at
  `localhost`/`127.0.0.1` — inside the sandbox that's the sandbox's own
  loopback, where nothing listens. Use the host's LAN IP, or a vhost name
  mapped via a cloned `qa-external` sandbox profile's `extra_hosts`.
- At least one ready_check must survive the merge (schema/resolution error
  otherwise) — an unreachable external instance should fail fast, not burn an
  agent run.
- Deployed apps **run by default** whenever QA runs: a git diff cannot be
  mapped onto an externally running instance, so the affected-set never
  filters them. Note the semantics: in a PR-gate run the live deployment does
  *not* include the PR's changes — deployed-target QA verifies the running
  instance (liveness + regression), which is most valuable in a
  post-merge/post-deploy pipeline.
- To narrow that, declare `when.changed_paths` on the app: against a
  **non-empty** diff, the app runs only when a changed file matches one of
  the globs. Empty-diff runs (standalone / main runs, where the value is
  liveness) ignore the gate and run everything, as does `force_all_apps`.
  ⚠️ **Globs are matched against whole file paths, not prefixes**: a bare
  directory path like `frontend/apps/leads` matches only a *file* of exactly
  that name and therefore never fires — write `frontend/apps/leads/**`. A
  trailing slash (`frontend/apps/leads/`) is a parse error.
- `workspace_provider` may be omitted entirely when **all** declared apps are
  `deployed` (there is no workspace topology to map). One `managed` app makes
  it required again.
- Use the `qa-external` sandbox profile (browser + LAN egress) or a clone of
  it with `extra_hosts` set for Host-header-routed vhosts.

Minimal all-deployed example:

```yaml
version: 2
qa_required: always
defaults:
  sandbox_profile: qa-external   # a public https vhost needs no extra_hosts clone
apps:
  storefront:
    target: deployed
    frontend_url: "https://shop.example.com/"
    ready_checks:
      - http: "https://shop.example.com/"
        expect_status: [200, 302]
```

### Guardrails & the assert-but-don't-click pattern

QA against a shared live instance with real customer data needs enforceable
"don't touch" rules: buttons that email customers, spend paid API credits, or
mutate records. Declare them in `guardrails:`; the agent treats each entry as
an absolute prohibition that outranks every acceptance criterion.

The first-class way to still *cover* a forbidden control is
**assert-but-don't-click**: a criterion verifies the control exists, is
enabled, and is labelled correctly — without activating it. Example criterion:
"The Re-price button is present and enabled on a deal card (do NOT click it)."
If a criterion appears to require a forbidden action, the agent marks it
`inconclusive` and explains the conflict rather than acting. Violations the
agent commits are self-reported as `anomalies[]` entries with
`category: guardrail_violation` — never hidden.

### `ready_checks` entry

| Field | Type | Default | Notes |
|---|---|---|---|
| `http` | str | required | Must be an `http(s)` URL. |
| `expect_status` | int **or** list[int] | `200` | Each code in 100..599. **Use the list form for auth-gated apps** whose `/` returns a redirect/401/403 before login but whose server is up, e.g. `expect_status: [200, 302, 401, 403]`. |
| `expect_body_regex` | str \| null | none | Optional body match: a Python regular expression searched for in the first 8 KiB of the body, in time linear in it (`embry0/services/linear_regex.py`), with Python's meaning but for `\b` and `\B`, which count ASCII letters, digits and `_` as word characters. Refused at write, a 422 naming the check: look-ahead and look-behind, back-references, conditional and atomic groups, possessive quantifiers, `(?a:...)` around part of a pattern, `$` outside multi-line mode with a multi-line `^` or `$`, counted repetitions making more than 100 copies and a pattern over 10,000 RE2 instructions. One stored before this check that the engine refuses fails the boot at once, `startup_failed`, its `failed_checks` naming the check and why. A pattern that can match an empty string matches every body, and may not hold `\B`. |

### `e2e` block

| Field | Type | Default |
|---|---|---|
| `command` | str (non-empty) | required |
| `timeout_seconds` | int 1..3600 | `600` |

### `auth:` — pre-authenticated QA via Playwright storageState

For apps behind a real login (Auth0, OIDC, session cookies), driving the login
form with the QA agent is slow and fragile. Declare an `auth:` block instead
and the orchestrator materializes a Playwright **storageState** (cookies +
localStorage JSON) at `/workspace/.qa/storage-state.json` before the agent
starts; the sandbox's `playwright-mcp` server loads it at browser-context
creation (via `PLAYWRIGHT_MCP_STORAGE_STATE`), so the agent begins **already
logged in** and `job.json` carries `pre_authenticated: true` telling it never
to drive a login form.

```yaml
auth:
  storage_state_from:
    # exactly ONE of:
    secret: QA_STORAGE_STATE               # name of a qa-scoped env var holding the storageState JSON
    command: "node scripts/qa-login.mjs"   # in-sandbox login script that writes $QA_STORAGE_STATE_PATH
    timeout_seconds: 300                   # 1..1800 (default 300) — budget for the command/secret step
```

| Field | Type | Default | Notes |
|---|---|---|---|
| `storage_state_from.secret` | str | — | Name (not value!) of a **qa-scoped** env var set via `/environments` with `scope=qa`. Must match `QA_[A-Z0-9_]*` and not be a reserved infra key. Its value is the storageState JSON — capture it once with a scripted login (e.g. `npx playwright open --save-storage`) and refresh it when the session expires. |
| `storage_state_from.command` | str | — | Repo-provided script run **inside the sandbox** (after boot/seed, before e2e/exploratory) that performs the login itself and writes the JSON to `$QA_STORAGE_STATE_PATH`. Any deps it needs must already be in the sandbox profile or vendored in the repo. |
| `storage_state_from.timeout_seconds` | int 1..1800 | `300` | |

Rules and behavior:

- Declared on `defaults:` (applies to every app), per-app, or in the
  document's `app_local.<name>:` section — standard last-wins resolution.
- Exactly one of `secret` / `command` (schema error otherwise).
- **Survives `target: deployed`** (unlike `seed_command`) — pre-authenticating
  against an external deployment is the primary use case. The login command
  runs in-sandbox against the external URL.
- The produced file is validated as JSON with `cookies`/`origins`; a missing
  secret, failing login script, or malformed file marks the app
  **`inconclusive`** ("couldn't authenticate, so couldn't verify") with an
  `auth setup failed: …` summary — never `failed` and never an infra error.
- `QA_STORAGE_STATE_PATH` and `PLAYWRIGHT_MCP_STORAGE_STATE` are reserved,
  orchestrator-owned env vars — user rows with those keys are dropped.

See `tests/fixtures/qa-yaml-corpus/v2/deployed-with-auth.yaml` for a worked
example.

### `packages:` — `{ <package_name>: { no_cascade: bool } }`

By default a change to a shared package **cascades** — every app that depends on
it gets QA'd. Set `no_cascade: true` for low-risk packages (config, manifests)
so their churn doesn't re-QA the whole repo.

### `conditional_acceptance_criteria` — relevance-gated criteria (EMB-39)

Costly or side-effectful criteria (a flow that spends real API credits or GPU
inference) should not run on every QA. Declare them in named groups guarded by
a `when:` predicate over the run's change context; the orchestrator evaluates
the predicates at pipeline build and **appends** matching groups' criteria to
the resolved per-app set.

```yaml
conditional_acceptance_criteria:
  - name: pricing                       # unique; the force-knob handle
    when:
      changed_paths:                    # globs vs the run's changed files
        - "platform/api/**/pricing/**"
        - "apps/storefront/**/pricing*/**"
    criteria:
      - "Exercise Place Order on a new cart (the sanctioned mutation)"
  - name: hub-deep
    when:
      affected_apps: ["hub"]            # diff-derived MANAGED affected set
      labels: ["qa:deep"]               # issue labels (issue→PR runs)
    apps: ["hub"]                       # append only to these apps ([] = all)
    criteria:
      - "Walk every hub list view"
```

| Field | Type | Notes |
|---|---|---|
| `name` | str, required | Unique per file, `[A-Za-z0-9][A-Za-z0-9._- ]{0,99}`. Used by the per-job force knob and shown in the affected-set view. `*` is reserved. |
| `when.changed_paths` | list of glob | Matched against repo-relative changed files. `*`/`?` stay within one path segment; `**` is zero-or-more whole segments (`a/**/b` matches `a/b`); a trailing `/**` requires at least one segment under the prefix; `[abc]` (or `[!abc]`) is one character of one segment, `[[]` a literal `[`, and a backslash in a class is written `\\` (a class may not end in a single one). A setup stored before this release whose class ends in a backslash still reads, as the release before read it, and is logged; a write is refused. There is no negation: a glob that starts with `!` is refused when a setup is saved (it only ever matched a path starting with `!`), and one stored before keeps reading, with a warning logged once per repository and text. Matching takes time bounded by the glob's length and the path's. Bad globs are parse errors. |
| `when.affected_apps` | list of app names | Matches the **diff-derived managed** affected set. Deployed apps are never diff-affected — naming one here is a parse error. |
| `when.labels` | list of str | Case-insensitive exact match against the originating issue's labels. Empty on standalone runs. |
| `apps` | list of app names | Which apps get the appended criteria when the group fires. `[]` = every app in the run. |
| `criteria` | list of str, ≥1 | Appended (deduped) to each target app's resolved criteria. |

Semantics: within one list **OR**; between non-empty `when` fields **AND**;
groups are independent (union of appends). At least one predicate list must be
non-empty.

**Deployed/standalone runs default OFF.** A standalone `pipeline:"qa"` run on
the default branch (and any deployed-target run) has an empty diff, so
`changed_paths`/`affected_apps` can never match. Only two things fire a group
there: a `labels:` match (issue→PR path) or the per-job force knob —
`POST /jobs {"qa": {"force_conditional_groups": ["pricing"]}}` (`["*"]` forces
every group). An unknown forced name fails the run (`infra_error`) before
fan-out rather than silently ignoring a typo.

Which groups fired (and whether by match or force) is persisted per run and
shown in the dashboard's affected-set view
(`GET /qa/runs/{run_id}/affected_set` → `conditional_groups`).

### `qa_required`

- `auto` (default) — QA only the affected apps.
- `always` — QA every declared app on every run.
- `never` — skip QA (a standalone `pipeline:"qa"` job, or a per-job
  `force_all_apps`, can still force it).

### `cache` (optional — defaults are sane; usually omit)

```yaml
cache:
  prebaked_image: { enabled: true }
  shared_volume:  { enabled: true, scope: per-job }   # per-job | per-repo; optional keep: [patterns]
  turbo_remote:   { enabled: false }                  # off by default
  install_command: npm ci --prefer-offline --legacy-peer-deps   # optional
```

These keep monorepo QA from paying full cold-install/build costs every run.
Prebaked-image rebuilds key on the lockfile sha automatically (there is no
`rebuild_on` knob). `scope: per-org` is not supported — a shared volume
holds one repo's tree, so cross-repo sharing is rejected at parse time.

**`shared_volume.scope: per-repo` is honoured only for a trusted run**: a QA
run of the repository's **default branch at its current head**, both as the
forge reports them (`git ls-remote --symref` through the git-proxy, in the
run's bootstrap sandbox). A job's `base_branch` override and the repository's
`base_branch` preference choose the diff base only; they never make a run
trusted. Every other run (an issue-to-PR job's working branch, QA of any
other branch, a run of the default branch at another commit, or a run whose
forge lookup failed) gets a **per-job** volume instead, removed with the job,
even when the config asks for `per-repo`.

Only those default-branch runs at the current head use a per-repo volume,
but the QA agent, which has a shell, runs during them: anything it is led to
write into `.git` or the kept directories below, such as `node_modules` or
`.git/hooks`, can persist into later trusted runs until the lockfile
changes. The per-repo scope therefore suits applications whose QA-visible
content (the pages the agent reads, the data seeded for it) is trusted.

Every QA round brings the shared volume to the commit the round tests (the
head its bootstrap clone read) before any sub-task mounts it: the warmer
fetches the branch into the volume's checkout, checks it out to that commit
and removes every untracked and ignored file except the dependency
directories. It runs the install only when the lockfile changed. What
carries from one round to the next, while the lockfile matches:

- the `.git` directory, with everything an earlier round wrote into it
  (objects, refs, settings, hooks);
- the dependency directories, as installed and as any round changed them:
  every `node_modules` directory, at any depth (a workspace install writes
  one into each package; a build that copies dependencies into its own output,
  such as `.next/standalone/node_modules`, keeps that copy from an earlier
  round, though the rest of the output goes), and, at the top of the tree
  only, `.pnpm-store/`,
  `.yarn/`, `.pnp.cjs`, `.pnp.js`, `.pnp.loader.mjs`, `.pnp.data.json`,
  `.venv/`, `__pypackages__/` and `vendor/`;
- whatever `cache.shared_volume.keep` adds (below).

Nothing else does: tracked files are reset to the round's commit, and build
output (`dist/`, `.next/`, `.turbo/`, a built `public/vendor/`), caches and
every other untracked or ignored file are removed. When the lockfile changed, a per-repo volume is
also removed and created empty before the warm. A sub-task checks that the
volume is at the round's commit and fails the round when it is not; a
sub-task without a shared volume checks its own clone (or a pre-built
image's checkout) out to that commit, with the same check.

`keep` lists extra patterns (gitignore syntax, up to 32) the clean leaves
in place, for files the install writes outside the directories above, such
as a postinstall step's generated code. A round that skips the install does
not regenerate them, so without a `keep` entry they would be missing:

```yaml
cache:
  shared_volume: { enabled: true, keep: [src/generated, .husky/_] }
```

Each pattern must start with a plain name: its first path segment, after an
optional leading `/`, may not contain `*`, `?`, `[` or a backslash. A plain
name matches only itself, so every path a pattern keeps has a component of
exactly that name, and no pattern can keep every file (`*`, `?*`, `[!.]*`,
`**/x` and `/*` are all refused). A pattern with no slash, or only a
trailing one, matches its name at any depth (`generated` keeps every
`generated` directory); one with a slash before its end is anchored at the
top of the tree (`src/generated` keeps only that one, and `src/**`
everything under `src/`). A negated pattern (`!…`), a comment (`#…`) and a `.` or `..`
segment are refused too. A build-output directory stays only if a pattern
names it.

Volumes are named from a hash of the deployment's instance id and the
repository (per-repo) or job id (per-job), and labelled with both. Before a
volume is reused, removed (a re-warm, the job's cleanup) or mounted (the
warmer, each sub-task), its labels are checked: one that is missing, or not
this deployment's for that repository or job, is never used, removed or
mounted; the run uses a per-job volume, or its sub-tasks clone their own
workspace. Without a resolved instance id (`volume_instance_id_resolved` in
the orchestrator's startup log) no per-repo volume is used at all.

**`turbo_remote` is off by default.** The Turbo remote-cache token
(`TURBO_TOKEN`, from the optional `infra/docker-compose.cache.yml` overlay) is
a single deployment-wide credential injected into every QA sandbox that
enables this, and every such repository's code can read it and read or write
the shared cache. Turn it on (`turbo_remote: { enabled: true }`) only on a
deployment running the self-hosted cache, and only for repositories you are
comfortable sharing that one token across. A stored config that already sets
`enabled: true` keeps it; only configs that omit `turbo_remote` take the
default. Turning it on is the deployment's decision, so an API key with a
[repository allowlist](api.md#repository-allowlist) never turns it on, by a
PUT, a setup proposal or an undo; it keeps it on where an admin turned it
on, and may turn it off. Onboarding never turns it on, whoever started the
job: its draft comes from the repository, so an onboarding job stores a draft
with `enabled: true` only over a setup that already has it on (a job such a
key started also replaces no setup that has it on). Turn it on yourself, with
a PUT of the setup.

**Baking from a branch other than the default is admin tier.** A prebaked
image becomes the repository's QA base, so `POST /qa/images/build` for any
branch other than the default branch the forge reports (its API, at the time
of the request) needs an admin-tier key, and so does any bake when the forge
does not answer; a default-branch bake stays at operator tier. A QA run
selects an image only when it was baked from the default branch the forge
reported for that run; when the lookup failed, the run uses the profile's own
image.

`install_command` (RAV-1400) is the per-repo dependency install used by BOTH
the shared-volume warmer and the prebaked-image builder (`POST
/qa/images/build`); unset keeps the historical `npm ci --prefer-offline`.
Set it when the repo's install needs flags it doesn't pin itself (e.g.
`--legacy-peer-deps` for a repo with React 18/19 peer conflicts and no
`.npmrc`). A repo whose dependencies name a git repository or a tarball
URL needs the settings document's `npm` section instead, which both installs
read ([configuration.md](configuration.md#npm-dependencies-from-git-repositories-and-urls)).
The warmer also runs on the repo's prebaked image when one
exists, so its baked `~/.npm` cache turns each run's install into mostly
link-time — bake once via `POST /qa/images/build {"repo", "branch"}`,
rebuilds are lockfile-sha idempotent.

---

## Per-app overrides — `app_local.<name>:`

Heavy per-app overrides live in the stored document's `app_local:` map
(RAV-1253: the old `apps/<name>/.embry0/app.yaml` tree files are retired —
keys must name declared `apps:`):

```yaml
app_local:
  orders:
    sandbox_profile: qa-jvm        # DinD: needs the repo's Docker access grant
    ready_checks:
      - http: "http://localhost:8080/health"
        expect_status: 200
    boot_timeout_seconds: 900
    seed_command: "npm run seed:e2e"
    e2e:
      command: "npm run e2e"
      timeout_seconds: 1800
    auth:
      storage_state_from:
        secret: QA_STORAGE_STATE
    acceptance_criteria:           # REPLACES defaults.acceptance_criteria_template
      - "orders table paginates"
```

### Resolution order (last wins)

1. Built-in model defaults
2. Root `defaults:`
3. Root `apps.<name>:`
4. The document's `app_local.<name>:` entry
5. Per-job `acceptance_criteria` override (whole-list **replace**, see below)
6. Fired `conditional_acceptance_criteria` groups **append** last — after
   everything, including the per-job replace. On issue→PR runs triage supplies
   its criteria through that same replace path, so appending any earlier would
   mean conditional groups never fire on the primary use case.

`acceptance_criteria` in an `app_local` entry **replaces** (does not extend)
`acceptance_criteria_template`. `ready_checks` likewise replace rather than
merge. `mode` is taken from `defaults` only.

### Per-job API overrides

`POST /jobs` accepts a `qa` override object (`QAJobOverrides`) that layers over
the file at run time. The file is the durable contract; these are one-off:

- `acceptance_criteria` — non-empty ⇒ **replaces** every app's resolved
  criteria for this run (fired conditional groups still append on top).
- `force_conditional_groups` — force named conditional groups ON regardless of
  diff relevance; `["*"]` forces all. Unknown names fail the run.
- `force_all_apps` — ≈ `qa_required: always` for one job.
- `browser_backend` — outranks every yaml layer and the deployment default
  for this one run (validated against the backend registry at request time).
- `sandbox_profile` — outranks every yaml layer for every app in this run.
  The repo's [Docker access](#docker-access-mode-dind) grant still applies.
  The job row records the profile the run resolved (nothing when apps ran on
  different profiles).
- `base_branch`, `qa_timeout_seconds`.

---

## Worked example — `acme/monorepo-demo` (npm-workspaces + Turborepo, 24 apps)

`monorepo-demo` (a fictional `acme/monorepo-demo` monorepo: root `package.json`
workspaces `apps/*` + `packages/*`, `turbo ^2`, `turbo.json` present) is the
canonical multi-app target. Apps are Next.js packages named `@acme/<app>`; the
workspace name — not the directory — is what `npm --workspace=` takes (e.g. the
`apps/hub` directory is the package `@acme/hub-console`). The dashboards are
Auth0/Supabase-gated, so `/` does not return 200 pre-login — hence the
`expect_status` list.

```yaml
version: 2

workspace_provider:
  type: npm-workspaces-turbo
  config:
    affected_filter: "[origin/main]"
    turbo_config_path: turbo.json
    apps_glob: apps/*
    packages_glob: packages/*

defaults:
  mode: process                       # Next.js dev servers — no Docker
  sandbox_profile: qa-external        # slim has no browser
  ready_checks:
    - http: "http://localhost:${port}"
      expect_status: [200, 302, 401, 403]   # auth-gated: server is up even when / redirects
  boot_timeout_seconds: 300
  acceptance_criteria_template:
    - "page loads with no console errors"
    - "primary nav renders"

qa_required: auto
parallelism:
  max_concurrent_apps: 4

apps:
  dashboard:
    boot_command: "npm --workspace=@acme/dashboard run dev"    # dev script pins --port 3004
    frontend_url: "http://localhost:3004"
  admin:
    boot_command: "npm --workspace=@acme/admin run dev"        # --port 3001
    frontend_url: "http://localhost:3001"
  reports:
    boot_command: "npm --workspace=@acme/reports run dev"      # --port 3005
    frontend_url: "http://localhost:3005"
  billing:
    boot_command: "npm --workspace=@acme/billing run dev"      # --port 3007
    frontend_url: "http://localhost:3007"
  hub:
    boot_command: "PORT=3000 npm --workspace=@acme/hub-console run dev"  # hub's dev has no fixed port
    frontend_url: "http://localhost:3000"
  # … one entry per remaining app (read each app's dev script for its port)

packages:
  "@acme/ui": {}             # change cascades QA to every consuming app
  "@acme/auth": {}           # security-critical — want the cascade
  "@acme/db": {}
  "@acme/config":
    no_cascade: true         # config churn shouldn't re-QA all apps
  "@acme/app-manifest":
    no_cascade: true

conditional_acceptance_criteria:
  - name: billing-mutation
    when:
      changed_paths: ["apps/billing/**", "packages/db/**/invoices/**"]
    apps: ["billing"]
    criteria:
      - "Create a draft invoice for the QA-owned test account and assert totals render (do NOT send it)"
```

**Why each choice:** `npm-workspaces-turbo` because the repo *is* npm workspaces
+ Turbo; `mode: process` because apps boot as `next dev`; the `expect_status`
list because the dashboards are auth-gated; `qa_required: auto` + bounded
`max_concurrent_apps` because you never want to boot all 24 apps per PR; and the
`packages` cascade/`no_cascade` split so shared-UI/auth changes ripple but
config noise doesn't.

---

## Gotchas

- **Unknown keys fail.** `extra="forbid"` everywhere — a typo is a parse error.
- **`app_name` must match the provider.** A declared app the provider never
  reports is inert; an affected app you didn't declare is skipped. When that
  leaves nothing selected, the comment and a `qa_no_apps_to_qa` log line name
  the undeclared apps, and on a run whose diff is empty or could not be
  computed the run fails with `ERR_QA_NO_APPS`.
- **`frontend_url` resolves inside the sandbox.** In `dind`, use a container
  hostname, not `localhost:<host_port>`.
- **`ready_checks`/`acceptance_criteria` replace, they don't merge.** Re-state
  the full list when overriding.
- **Empty `ready_checks` ⇒ no boot verification** — boot "passes" right after the
  command. Fine for fire-and-forget; risky if the server can crash on startup.
- **Conditional groups never fire on deployed/standalone runs by default.** An
  empty diff means `changed_paths`/`affected_apps` can't match — that's the
  point (cost-gated criteria stay off). Fire them explicitly via an issue label
  or `qa.force_conditional_groups` on the job request.
- **Conditional appends survive the per-job criteria replace.** A job-level
  `acceptance_criteria` override (including triage's, on issue→PR runs)
  replaces the base list first; fired conditional groups append after.
