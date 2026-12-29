# Verification runs: checks a sandbox cannot run, run by embry0 on the pushed head

**Why.** Some repositories have checks that an agent's sandbox cannot run. The common case is a test gate that needs a Docker daemon: its integration tests start a database through Testcontainers, and a few start other containers.

- embry0 can give a sandbox Docker today only through `dind_enabled` plus an admin's per-repository grant. That hands the repository's code the shared daemon that also runs the credential proxies ([provisioning.md](../../ops/provisioning.md), [SECURITY.md](../../../SECURITY.md)).
- So a job on such a repository cannot meet a done-when item such as "the gate passes". The developer reports the item unmet, and the retries are spent on something no run can fix.
- The job then pauses at `done_when_unmet`. With `done_when.on_unmet: review` it goes to review with the item listed unmet instead. That is a backstop, not verification.
- Some of these repositories have no hosted CI, and their maintainers may not want any added.

A **verification run** is embry0 running such a check itself, on the head the job pushed, in a place built for it, and feeding the result back into the job:

- a failure becomes a fix round for the developer;
- a pass meets the done-when items the check shows;
- merge approvals wait for it.

Two backends do the running, both behind one setting per repository:

- **`github_workflow`**: a `workflow_dispatch` run of a workflow that lives in a **separate private repository of the same owner** (the *verify repository*), on GitHub's hosted runners, which have Docker. Nothing is added to the repository being verified.
- **`local_runner`**: a container on a **dedicated rootless Docker daemon** on the embry0 host. The daemon is owned by an unprivileged account of its own. The container gets no credentials and has no route to the LAN, to the stack or to the proxies.

## 1. What exists, and how this differs

| | Verification gate (#298, #299) | Done when (spec 2026-10-26) | Verification runs (this spec) |
|---|---|---|---|
| When | after an approved review (`verify` node) | after every coding run that pushed | after a coding run that pushed and met its other done-when items, before review |
| Where | the job's dev sandbox | the developer's own report | a workflow run in the verify repository, or a container on the verify daemon |
| What | the repository's test targets on base and on head, compared | the developer's claim, read strictly | one command on head; its exit status is the verdict |
| On failure | a new failure fails the job (`ERR_VERIFY_NEW_TEST_FAILURES`), no fix round | the coding step goes again (`done_when.retries`), then `done_when.on_unmet` | fix rounds with the failing output (`fix_rounds`), then `done_when.on_unmet` |
| Configured in | `repo_preferences.verification` | the `done_when` section | the `verification_runs` section |

The three are independent and can all be on for one repository. The gate cannot run a target that needs Docker either: a repository that uses verification runs leaves such targets out of `test_targets`. Running a gate target on these backends, with base and head compared, is out of scope (section 16).

## 2. Goals and non-goals

Goals:

1. **Run the checks without touching the repository.** A repository whose checks need Docker gets them run on every head its jobs push. The repository is not changed, and its code never gets a daemon that can reach embry0's proxies or credentials.
2. **Fix before asking.** A failing run becomes a bounded fix round, with the failing output as guidance, before any person is asked.
3. **Count the items honestly.** A passing run meets the done-when items it shows. A run that cannot pass leaves them unmet, and `done_when.on_unmet` decides, as it does today.
4. **Show it and wait for it.** Merge approvals wait for the run, and the job page, the pull request and a commit status show it.
5. **One setting, both backends.** Operator policy lives in the settings document, with organization and repository layers. Secrets live in the credential registry.
6. **Nothing ends silently.** Every way a run can end, including never answering, shows in metrics and alerts.

Non-goals:

- Comparing base with head (the gate does that).
- A verdict that a hostile change cannot game (D12).
- A GitHub App credential kind in the registry: embry0's own side uses a fine-grained token (section 6).
- Self-hosted Actions runners, and other forges' pipelines. The backend interface leaves room for them; none is built here.

## 3. Decisions

- **D1. One section, two backends.**
  - The `verification_runs` section names `backend` (`github_workflow` or `local_runner`) and `command`.
  - An empty `command` turns the feature off, and the default is empty.
- **D2. Order: after the push, before review.**
  - The run happens after the developer pushes and the done-when check of the items it reports passes.
  - A failure is then a fix round before anyone, reviewer or person, is asked.
  - Waiting until the pull request opens would put the check outside the job's loop: embry0 opens its pull request when the job ends.
- **D3. Finding and waiting for a GitHub run.**
  - The dispatch response's run id is primary. A run name that carries embry0's run id is the fallback.
  - Polling with backoff decides.
  - The `workflow_run` webhook only wakes the waiter early; the waiter still reads the run through the API.
- **D4. embry0 posts the commit status, for both backends.**
  - One code path, and the status covers embry0's own outcomes: timeouts, cancellations, unreadable results.
  - The verify repository needs no `statuses` permission.
  - The example workflow's report job exists for runs a person dispatches by hand.
- **D5. A dedicated daemon for the local runner.**
  - It is a rootless daemon under an account of its own.
  - Never the DinD service, the rootless sandbox daemon (`AGENT_RUNTIME=rootless`) or the host's daemon: code that holds a daemon's socket controls everything on it.
- **D6. The orchestrator does the local checkout.**
  - It fetches from the forge into its own mirror, with the job's forge credential, then copies a git bundle into the run's work directory.
  - No token enters the runner.
  - The git-proxy is not used: it serves enrolled sandboxes on the sandbox network, which the runner must not reach.
- **D7. Egress rules on the host, keyed on the account.**
  - The runner's egress is limited by rules on the host's `OUTPUT` chain, matched by the account's uid.
  - They reject private, loopback, link-local and CGNAT addresses and the host's own addresses; the public internet is open.
  - Rules inside the daemon's namespace would not hold: code with the socket can rewrite them (8.3).
- **D8. Rootless, not sysbox** (8.7).
- **D9. How items are matched to the run.**
  - A done-when item is shown by the run when it carries `checked_by: verification_run`, which triage or a person sets.
  - Failing that, it says one of the section's `covers` phrases: its condition or its "shown by", whole or one of its clauses (9.3).
- **D10. When fix rounds run out, `done_when.on_unmet` decides.**
  - A run that gives no verdict is retried `error_retries` times.
  - After that, `on_unmet` applies directly, with no fix rounds: there is no verdict, so nothing says what a developer should fix. The command may have run all the same, its result not to be trusted (8.2, step 8).
- **D11. One active run per branch.** Per repository and branch, a newer run supersedes the older one, which is cancelled.
- **D12. A verdict is evidence, not proof.**
  - A passed run says the change passes its own checks. A change can make its own checks pass in any CI, for example by editing a test.
  - The backends protect secrets, the host and other repositories, not the honesty of the verdict.
  - Review still reads the diff.
- **D13. Each job keeps the settings it started with.** A job reads the section once, at start (`embry0.services.job_settings`), and keeps that copy for its life.

The maintainer's answers to the questions this design left open (2026-12-10):

- **D14. Both backends, in this order.** `github_workflow` first, then `local_runner` (section 14).
- **D15. Credentials.** The verify repository's workflow reads the repositories it verifies through a GitHub App of its own (section 6). embry0 dispatches and reads runs with a fine-grained token bound with role `verify`. No GitHub App credential kind enters the registry.
- **D16. Local-runner egress.** The host rules reject private ranges, CGNAT (Tailscale and the like), loopback, link-local and the host's own addresses; the public internet stays open. No allowlist proxy is built (8.3).
- **D17. The status context is a setting.** embry0 posts under the context the repository's `status_context` names, which may be a context the repository already uses, such as its own gate's. Nothing hard-codes one.
- **D18. The standard hosted runner.** The example workflow runs on GitHub's standard Linux runner (`ubuntu-24.04`, 2 vCPU for a private repository), never a larger one (7.7).
- **D19. Two fix rounds by default** (`fix_rounds: 2`).

## 4. Where it runs in a job

```
developer ──push──▶ done-when check ──other items met──▶ verification_run ──passed──▶ next route step (review, QA, …)
   ▲                    │ unmet: retry (done_when.retries)        │ failed, rounds left
   │                    ▼                                         │
   └──────────────── developer ◀──────── fix round ───────────────┘
                                                                  │ failed with no rounds left, or no verdict after error retries
                                                                  ▼
                                                      done_when.on_unmet: pause | review | fail
```

**How the job gets there.**

- The developer node finishes its done-when check. When that check lets the route go on, and the job's copy of the section has a command, the node routes to a new `verification_run` node instead of the next step. It carries the target it would have gone to, in `verification_run_next`.
- This applies to any coder step that pushed, the Slopmaster's included, and to the review loop's retries. Every head that reaches review therefore has a verdict.
- A route with no coder step never runs one.

**What the `verification_run` node is.**

- It is agent-free and spends nothing on a model.
- Its graph destinations are `developer`, `max_retries`, `review`, `init_orchestrator`, `finalize_output`, `generic_agent` and `END`.

**Which commit it verifies.**

- It reads the job's branch tip on the forge, with the gate's tip read: `git ls-remote` to the URL embry0 cloned from, three tries.
- The tip must be the commit the coding run pushed. Otherwise the run is `error` (`head_moved`). A tip that cannot be read in three tries is `error` (`head_unreadable`), not a moved head.
- Such a run asked no backend: its row is written ended, and it supersedes nothing (D11 is about runs that dispatch).
- A run with no verdict is run again after a wait that doubles from 30 seconds and never passes 5 minutes, only after an attempt that ran in that call: one replayed from its row (after a continue or a restart) ran nothing, and the next follows it at once. embry0's own failure to record or read a run (its database) is no verdict too (`engine_error`), logged and counted, never a crash of the job.

**Resumes and long waits.**

- The node is idempotent:
  - a run for the same job, head and command digest that is still active is re-attached;
  - a finished one is reused.
  - A resumed job therefore does not re-run a verdict it already has, unlike the gate.
- A run can take an hour. Meanwhile:
  - the job stays `running` at stage `verification_running` and keeps its sandbox;
  - the run's deadline is stored on its row, so a deploy or a restart re-attaches to it.

## 5. Settings: the `verification_runs` section

```yaml
verification_runs:                  # PUT /config/settings?repo=acme/backend
  backend: github_workflow
  command: |
    bash scripts/gate.sh
  status_context: ci/gate
  covers: [the gate passes]
  timeout_minutes: 90
  fix_rounds: 2
  error_exit_codes: [2]
  workflow_repository: acme/verify
```

Layers: **D** the deployment's document only, **O** an organization's layer may set it, **R** a repository's layer may set it (spec 2026-10-29). Every key is flat, so a layer that sets one restates nothing else (L2).

**What runs, and how the job reacts.**

| Key | Default | Layers | Meaning |
|---|---|---|---|
| `command` | `""` | D, R | The command, run with `bash -c` from the root of the work tree. Empty means off. At most 2000 characters; a longer one is refused, never cut. No control character but newline and tab, no format character and no space but the plain one (so no NUL, no `\r`, no bidirectional override, no no-break space). Not only whitespace, which would pass every head. No credential written in, since it is a workflow input that readers of the verify repository read: a best effort that reads the text with a small model of the shell (quotes, backslash line continuations, separators outside quotes, the script of `sh -c`), not a shell's parse (`embry0/command_credentials.py`), so a secret belongs in the credential registry or the job's environment. It refuses a known token shape anywhere (the redactor's and Stripe, Google, npm, Slack `xapp-`, AWS key ids and legacy OpenAI keys glued to a word, an AWS secret after its name), a private key block, a URL with a password, a credential header or a bearer token, a value assigned to a secret's name (also as a reference's default or a JSON key), and a password given to a flag (a `--…password`/`token`/`api-key`/`secret` flag, and named commands' own: curl's user option, `mysql -p`, `sshpass -p`, `docker login -p`, …), read where the command word is the command's own. `docs/configuration.md` lists each, the known misses, and the commands refused though they carry none, which go in a repository script the command runs. A reference (`$NAME`, `${NAME}`, `$(…)`) unquoted or in double quotes is never refused; in single quotes `$` is literal, but in an `sh -c` script it is the inner shell's. A refusal never repeats the command. |
| `backend` | `github_workflow` | D, O, R | `github_workflow` or `local_runner`. |
| `status_context` | `""` | D, O, R | The commit status context embry0 posts on the head; empty posts none. Pattern `[A-Za-z0-9][A-Za-z0-9._/:-]{0,99}`. |
| `covers` | `[]` | D, O, R | Up to 5 phrases of 2–60 characters once trimmed, one line each, each named once in any case. In a list where no item is marked, an item whose condition or whose "shown by", whole or one of its clauses, is one of them is shown by the run (9.3). Applied once, as `plan_route` stores the list triage drafted or the ticket gave; never to a person's list. |
| `timeout_minutes` | `60` | D, O, R | 5–360, at most `timeout_minutes_max`. The command's wall clock, from start. GitHub's hosted job limit is 6 hours. |
| `queue_timeout_minutes` | `30` | D, O, R | 1–240. Longest wait for the run to start: a GitHub queue, or the local runner's queue. |
| `fix_rounds` | `2` | D, O, R | 0–5, at most `fix_rounds_max`. Developer runs a failed verdict may start before `done_when.on_unmet` applies. |
| `error_retries` | `1` | D, O, R | 0–3, at most `error_retries_max`. Re-runs of a run that ended with no verdict. |
| `error_exit_codes` | `[]` | D, O, R | Up to 10 exit codes, 1–255, each once, that mean "could not judge" (a gate's INCONCLUSIVE, say). They count as `error`, not `failed`. |

**Backend details.**

| Key | Default | Layers | Meaning |
|---|---|---|---|
| `workflow_repository` | `""` | D, O, R | `owner/name` of the verify repository on GitHub (7.1). |
| `workflow_file` | `verify.yml` | D, O, R | The workflow's file name under `.github/workflows/`, ending `.yml` or `.yaml`; never a path. |
| `workflow_ref` | `main` | D, O, R | The branch the workflow runs from. A branch name (`embry0.git_refs`), never a full commit id or a `refs/` path such as `refs/tags/…`, so the verify repository can protect it. |
| `runner_image` | `""` | D, O, R | `sha256:<64 hex>`: an image id on the verify daemon (8.2). |
| `runner_cpus` | `4` | D, O, R | 1 or more. CPU limit of the runner container. Must not exceed `runner_cpus_max`. |
| `runner_memory_gib` | `8` | D, O, R | 1 or more. Memory limit of the runner container. Must not exceed `runner_memory_gib_max`. |
| `runner_pids` | `4096` | D, O, R | 64–32768, at most `runner_pids_max`. Process limit of the runner container. |

**The deployment's own keys.**

| Key | Default | Layers | Meaning |
|---|---|---|---|
| `runner_cpus_max`, `runner_memory_gib_max` | `8`, `16` | D | 1–256 and 1–1024. The ceiling a layer may ask for. |
| `timeout_minutes_max`, `fix_rounds_max`, `error_retries_max`, `runner_pids_max` | `120`, `3`, `2`, `8192` | D | Within the bounds of the key each caps. The most a layer may set: every repository's runs spend the deployment's runner minutes, coding runs and processes. |
| `local_max_concurrent` | `1` | D | 0–8. Local runs at once. 0 starts none: queued runs wait, then time out. |
| `output_tail_kib` | `64` | D | 4–512. How much of the end of the output is kept. |
| `poll_seconds_min`, `poll_seconds_max` | `15`, `60` | D | 5–600 each, min at most max. GitHub polling backoff (7.3). |
| `cache_max_age_days` | `7` | D | 1–90. Age at which a repository's local cache volume is replaced (8.4). |
| `local_probe_image` | `""` | D | The image id embry0 checks and cleans the daemon with (8.1). Empty: the deployment's `runner_image`. |
| `local_egress_blocked_probes` | `[]` | D | Up to 20 `host:port` targets, each once, the egress self-test must find unreachable (8.3). An IPv6 address goes in brackets. |
| `local_egress_open_probe` | `registry-1.docker.io:443` | D | A `host:port` target the self-test must reach; never empty. |

**Checks across keys.**

- **Cross-field, on the combined values.** `timeout_minutes`, `fix_rounds`, `error_retries`, `runner_pids`, `runner_cpus` and `runner_memory_gib` may not exceed their `_max` ceilings, and `poll_seconds_min` may not exceed `poll_seconds_max`. A combination that breaks this has the offending layer's value dropped and logged as `settings_layer_value_refused`, as section 2 of the layers spec describes. The bounded key is the one refused, and it is checked at its default too: a deployment that lowers `runner_cpus_max` below 4 sets `runner_cpus` with it.
- **Per repository, at read time** (`embry0/workflows/verification_runs/config.py`).
  - `workflow_repository` must have the same owner as the repository and must not be the repository itself; both are compared after `REPO_RENAMES` is applied, in any case. A violation makes the run `error` (`verify_repository_refused`), and the readiness check says why.
  - `github_workflow` verifies GitHub repositories only; any other is `error` (`forge_unsupported`).
  - Without `workflow_repository` (github_workflow) or `runner_image` (local_runner), runs are `error` (`not_configured`).
- **Module rules.** The section module imports only the registry, pydantic, the standard library and leaf modules, like every section: here `embry0.git_refs` (the branch rule) and `embry0.command_credentials` (the command's credential rules, built on `embry0.safety.redaction`'s token shapes). The registry's refusal of a secret-shaped key name applies to it; no key is named like one.

## 6. Credentials

**embry0 to the verify repository** (`github_workflow`):

- A `forge_token` bound with a new role, **`verify`**, at repository or owner scope only.
- There is no host, global or environment step: a verify credential is never guessed. When none resolves, the run is `error` (`no_verify_credential`).
- Least privilege is a fine-grained personal access token:
  - resource owner: the organization;
  - repository access: the verify repository only;
  - permissions: **Actions: read and write** (dispatch, cancel, read runs, jobs and artifacts), **Contents: read** (the readiness check reads the workflow file) and **Metadata: read**;
  - nothing on any target repository.
- The organization's token policy decides its lifetime; GitHub's default org policy caps fine-grained tokens at 366 days.
- `CredentialHealth` quarantines it on 401, as for forge tokens.

**embry0 to the target repository** (the commit status, and the local runner's fetch):

- The job's own forge credential (role `forge`), unchanged.
- A status needs **Commit statuses: write** on a fine-grained token, or `repo` on a classic one.
- A refused post (403) is logged, counted and shown on the readiness check; the run itself goes on.

**The verify repository to the target repository**:

- A GitHub App installed on the target repositories only, with **Contents: read**. Add **Commit statuses: write** only if the optional report job is used.
- Its client id is an Actions variable. Its private key is a secret of a GitHub environment whose deployment branches are the protected default branch alone.
- Each job mints its own token for one repository, with only the permission it needs. The token lives at most an hour and is revoked when the job ends.
- A machine account's fine-grained token (Contents: read on the targets) also works, but it lives up to a year and belongs to an account: second choice.

**The local runner** gets no credential. Nothing that resolves a credential runs inside it.

**Everywhere:** no token goes in a workflow input, a run name, a log, an artifact or the runner. A test pins that the dispatch body and the runner's create payload hold no value from the credential registry.

**Registry change:**

- The table's role check names `verify` (migration 165). `PUT /credentials/bindings`, `PUT /repos/{owner}/{repo}/-/credentials`, the bindings drawer and the MCP binding tools accept role `verify` for a `forge_token` at repo or owner scope, on the scope's forge. One token may be a scope's `forge` and `verify` credential at once. The drawer picks the role beside the scope.
- `CredentialResolver.resolve_verify(repo, forge)` walks the repository's binding, then its owner's. A registry it cannot read resolves nothing (`CredentialUnavailableError`): there is no step to fall back to. Its message names no credential and points at the dry run.
- `GET /credentials/resolve?repo=&role=verify` (and the MCP `credential_resolve`) is that dry run.
- A release before the role refuses to save a scope that holds a `verify` binding, so a rollback past it deletes them first (`docs/ops/deploy.md`).
- `GET /repos/{owner}/{repo}/-/credentials` shows the effective verify credential beside the forge one, as `effective.verify`, when one resolves: most repositories run no verification runs.

## 7. Backend `github_workflow`

### 7.1 The verify repository

- **What it is.** A private repository of the same owner as its targets, holding the workflow.
  - One workflow can serve several targets: an Actions variable, `VERIFY_TARGETS`, allowlists them.
  - Or keep one workflow per toolchain.
- **Protect it like a deploy key.** Anyone who can change a workflow on its protected branch can mint the App's tokens. So:
  - changes go in by reviewed pull request only;
  - write access is for administrators.
- **Actions settings:**
  - `GITHUB_TOKEN` read-only by default;
  - artifact retention of at least 3 days;
  - workflows may not create or approve pull requests.
- **What the workflow must do.** The readiness check verifies the first two:
  1. `on: workflow_dispatch` with the inputs of 7.2;
  2. a `run-name` that contains `inputs.run_id`;
  3. upload the result artifact of 7.4;
  4. in the job that runs the command, reference no secret and set `permissions: {}`;
  5. pin every third-party action by commit sha.

### 7.2 Dispatch

`POST /repos/{verify}/actions/workflows/{workflow_file}/dispatches`, with header `X-GitHub-Api-Version: 2022-11-28`, body `ref: <workflow_ref>`, `return_run_details: true`, and these inputs:

| Input | Value |
|---|---|
| `repository` | `owner/name` of the target |
| `sha` | the head, 40 hex |
| `branch` | the job's branch |
| `base` | its base branch |
| `pr` | the pull request number, or `""` |
| `run_id` | embry0's run id (`vr_` and 26 characters) |
| `command` | the section's `command` |
| `timeout_minutes` | the section's `timeout_minutes` (a `number` input) |

That is eight of the 25 inputs GitHub allows. The whole input payload may hold 65,535 characters, and the 2,000-character command leaves room to spare. Input values are visible to anyone who can read the verify repository's runs, so none is ever a secret. The command is sent without its surrounding spaces, tabs and line breaks, and its digest is taken of the same (`RunRequest.command`): a `command: |` block ends in a line break, none of these means anything to `bash -c`, and a server that trims inputs must not make every result's digest another command's. The section refuses a command whose last line ends in a backslash, the one case where dropping the line break would change what runs.

### 7.3 Finding the run, and waiting for it

**Finding it.**

- **Primary: the dispatch response.** Since 2026, the dispatch endpoint returns `workflow_run_id`, `run_url` and `html_url`:
  - under API version 2022-11-28, with `return_run_details: true`;
  - always, under 2026-03-10.
- **Fallback: the run name.** For a server that answers 204 (an older GitHub Enterprise Server):
  - embry0 lists the workflow's runs (`event=workflow_dispatch`, `created>=` the dispatch time less one minute: the run id's own time stands for the dispatch time, which it precedes, since a find after a restart knows no other);
  - it adopts the one whose `display_title` contains the run id, trying for `queue_timeout_minutes`;
  - a run with another id is never adopted, and two with the same id make the run `error` (`run_ambiguous`).
  - This is the backend's `find`, on at least embry0's run id (14.1). It also re-attaches a run dispatched before a crash that came before its id was stored: the row is `dispatched` with no `external_id`.

**Waiting for it.**

- **Polling decides.**
  - `GET /repos/{verify}/actions/runs/{id}` every `poll_seconds_min` while the run is queued, then doubling up to `poll_seconds_max`.
  - Each poll is a conditional request with the last ETag; a `304` sent with authorization does not count against the rate limit.
  - `Retry-After` and the secondary limits are honoured.
  - A 30-minute run costs about 40 requests, against 5,000 an hour for a personal token.
- **The webhook only wakes.** The organization webhook embry0 installs already subscribes `workflow_run`.
  - A delivery for a run id an active run is waiting on wakes that waiter at once. The waiter then reads the run through the API, as on any poll; the payload decides nothing.
  - The receiver today opens a `ci` healing case for a workflow that fails on a default branch. It must skip runs of any repository that a layer names as `workflow_repository` or whose GitHub id is kept for a name a layer gives now (a renamed verify repository), and any run of the verify repository a run was dispatched to whose `display_title` carries that run's id. Only there: a target's own CI run whose title quotes a run id (a fix commit's message) opens its case. A test pins each.
- **Why not the webhook alone.** A missed delivery would leave the job waiting until its deadline, and a deployment with no public ingress gets no deliveries at all.

### 7.4 Reading the result

When the run is `completed`:

1. **The conclusion.**
   - `cancelled` is `superseded` when embry0 cancelled the run for a newer one (D11), else `error`.
   - `timed_out` is `timed_out`.
   - `startup_failure`, `action_required`, `stale` and `skipped` are `error`.
2. **The artifact.** embry0 lists the run's artifacts and downloads `verification-result`:
   - the download is a 302 to a URL valid for one minute, followed without the `Authorization` header;
   - it is refused above 8 MiB compressed, 32 MiB inflated or 2,000 entries, or with an entry whose path leaves the archive's root: `error` (`result_unreadable`);
   - no artifact, or one expired, means `error` (`result_missing`).
3. **`result.json`.** It must read `{"schema": 1, "run_id", "sha", "exit_code", "tail", "command_digest"}`; otherwise `error` (`result_unreadable`).
   - `run_id`, `sha` and `command_digest` must be the dispatched run's (section 17); otherwise `error` (`result_mismatch`).
   - Files under `out/` are read as in 8.2, step 6.
4. **Cross-check.** The `run` job's conclusion, from the jobs endpoint, must agree with `exit_code`: `success` exactly when it is 0. Otherwise `error` (`result_disagrees`).
5. **The verdict** comes from `exit_code` (9.1).

Every text kept is scrubbed (`embry0/workflows/verification/scrub.py`) before it is stored, logged or shown.

### 7.5 Tokens, jobs and least privilege in the workflow

**Three jobs:**

- **`fetch`** runs none of the target's code.
  - It checks the inputs: `sha` is 40 hex, and `repository` has this owner and is listed in `VERIFY_TARGETS`.
  - It mints a Contents-read token for that one repository and checks the target out with `persist-credentials: false`.
  - It checks that `HEAD` is `sha`, bundles the head and the base branch, and uploads the bundle.
  - The token is revoked when the job ends.
- **`run`** runs the target's code.
  - It references no secret and has `permissions: {}`.
  - It rebuilds the repository from the bundle, with `origin` a local bare repository holding the base branch and the head, so a command that fetches `origin <base>` works offline.
  - It runs the command and uploads the result.
- **`report`** (optional) runs none of the target's code. It posts a status, for runs dispatched by hand.

**Why the target's code never shares a job with a token.**

- A job's runner process receives every secret the job references.
- A step on a hosted runner has passwordless sudo, so code in any step of the job can read the runner's memory.
- So dropping a token from the environment or from `.git/config` before the target's code runs does not put it out of reach.
- A separate job runs on a separate machine.

**Inputs are untrusted inside the workflow.** `command` reaches the shell through `env:`, never as `${{ inputs.command }}` inside `run:` (script injection). The other inputs are checked before any token is minted.

**What the target's code in `run` can still do:**

- anything on its throwaway machine, until the job's timeout;
- reach the internet;
- read its own source;
- upload artifacts and cache entries for its own run, with the runtime token every job has. If a run restores caches, a run can plant an entry that a later run restores. A planted dependency can change a later run's verdict, but it never reveals a secret. Restore-only caches, saved by a scheduled workflow on the base branch, narrow this. The example uses no cache.

**What it cannot do:** read a secret (the job has none), write to the verify repository (`GITHUB_TOKEN` has no permission), or reach the embry0 host.

### 7.6 Concurrency, cancel and timeouts

- **One active run per branch (D11).**
  - A newer run for the same repository and branch supersedes the older one.
  - embry0 cancels the older one (`POST …/runs/{id}/cancel`, then `…/force-cancel` if it is still running two minutes later) and marks it `superseded`.
  - It posts `error` "superseded by <sha>" on the older head when `status_context` is set.
  - The workflow's own `concurrency` group (repository and branch, `cancel-in-progress: true`) is a backstop.
- **Timeouts and deadlines.**
  - The `run` job's `timeout-minutes` is the input.
  - embry0's deadline is the dispatch time plus `queue_timeout_minutes`, plus `timeout_minutes`, plus 10 minutes. Past it, embry0 cancels the run, force-cancels it if it is still running two minutes later, and records `timed_out`: a stop made at the deadline goes on for two minutes and two tries (`STOP_GRACE`; a stop tries every `poll_seconds_min`, at most every 30 seconds), at most three minutes whatever the poll setting, so the force-cancel is reached.
  - A run still queued after `queue_timeout_minutes` is cancelled and recorded `error` (`queue_timeout`).
- **A job cancelled while its run is active** cancels the run.

### 7.7 Cost model

- **Billing rules.**
  - On a private repository, hosted runner minutes count against the plan's included Actions usage first, then are billed per minute.
  - Each job is rounded up to a whole minute.
  - Larger runners are billed from the first minute.
  - Prices: GitHub's "Actions runner pricing" page.
- **Per run.** One run is `fetch` (about a minute) plus `run` (toolchain setup plus the command), plus `report` when it is used: about **command minutes + 3**.
- **Per month.** Jobs × runs per job × (command minutes + 3). Runs per job are 1, plus the fix rounds used, plus review retries.
- **Runner size.** The example runs on the standard Linux runner (D18), which for a private repository has 2 vCPU, 8 GB of RAM and a 14 GB SSD. A gate that takes N minutes on a large host can take 1.5–3 N there. Size `timeout_minutes` for that, and read the first runs' `embry0_verification_run_seconds`.
- **Artifacts** are kilobytes to a few megabytes, kept 1–3 days.

### 7.8 Example workflow

Shipped as `docs/examples/verify-workflow.yml`, which `docs/verification-runs.md` links to rather than copies. That file is the one to copy: it pins each action by its full commit sha and writes `command_digest` into `result.json` (section 17), which the copy below, the design's record, predates. The version comments are what was current when this was written.

```yaml
name: verify
run-name: verify ${{ inputs.repository }}@${{ inputs.sha }} (${{ inputs.run_id }})

on:
  workflow_dispatch:
    inputs:
      repository: {type: string, required: true, description: "owner/name of the repository to verify"}
      sha: {type: string, required: true, description: "the commit, 40 hex"}
      branch: {type: string, required: true}
      base: {type: string, required: true}
      pr: {type: string, required: false, default: ""}
      run_id: {type: string, required: true, description: "embry0's id for this run"}
      command: {type: string, required: true}
      timeout_minutes: {type: number, required: true}
      status_context: {type: string, required: false, default: "", description: "only for a run dispatched by hand"}

permissions: {}

concurrency:
  group: verify-${{ inputs.repository }}-${{ inputs.branch }}
  cancel-in-progress: true

jobs:
  fetch:                       # runs no code of the target
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    environment: verify        # holds the App key; deployment branches: the default branch only
    outputs:
      name: ${{ steps.check.outputs.name }}
    steps:
      - id: check
        env:
          REPOSITORY: ${{ inputs.repository }}
          SHA: ${{ inputs.sha }}
          OWNER: ${{ github.repository_owner }}
          TARGETS: ${{ vars.VERIFY_TARGETS }}
        run: |
          [[ $SHA =~ ^[0-9a-f]{40}$ ]] || { echo "::error::sha is not 40 hex"; exit 1; }
          [[ ${REPOSITORY%%/*} == "$OWNER" ]] || { echo "::error::not this owner's repository"; exit 1; }
          tr ', ' '\n\n' <<<"$TARGETS" | grep -qxF "$REPOSITORY" || { echo "::error::not in VERIFY_TARGETS"; exit 1; }
          echo "name=${REPOSITORY#*/}" >>"$GITHUB_OUTPUT"
      - id: token
        uses: actions/create-github-app-token@<commit-sha>   # v3
        with:
          client-id: ${{ vars.VERIFY_APP_CLIENT_ID }}
          private-key: ${{ secrets.VERIFY_APP_PRIVATE_KEY }}
          owner: ${{ github.repository_owner }}
          repositories: ${{ steps.check.outputs.name }}
          permission-contents: read
      - uses: actions/checkout@<commit-sha>                 # v7
        with:
          repository: ${{ inputs.repository }}
          ref: ${{ inputs.sha }}
          token: ${{ steps.token.outputs.token }}
          fetch-depth: 0
          persist-credentials: false
          path: src
      - env:
          SHA: ${{ inputs.sha }}
          BASE: ${{ inputs.base }}
        run: |
          cd src
          [[ $(git rev-parse HEAD) == "$SHA" ]] || { echo "::error::HEAD is not $SHA"; exit 1; }
          git rev-parse -q --verify "refs/remotes/origin/$BASE" >/dev/null || { echo "::error::no branch $BASE"; exit 1; }
          git update-ref refs/verify/head "$SHA"
          git bundle create "$RUNNER_TEMP/target.bundle" refs/verify/head "refs/remotes/origin/$BASE"
      - uses: actions/upload-artifact@<commit-sha>          # v4 or later
        with: {name: target, path: "${{ runner.temp }}/target.bundle", retention-days: 1}

  run:                         # runs the target's code: no secret, no token permission
    needs: fetch
    runs-on: ubuntu-24.04
    timeout-minutes: ${{ inputs.timeout_minutes }}
    permissions: {}
    env:
      SHA: ${{ inputs.sha }}
      BRANCH: ${{ inputs.branch }}
      BASE: ${{ inputs.base }}
    steps:
      - uses: actions/download-artifact@<commit-sha>
        with: {name: target, path: "${{ runner.temp }}"}
      - name: rebuild the repository with a local origin
        run: |
          origin="$RUNNER_TEMP/origin.git"
          git init -q --bare "$origin"
          git -C "$origin" fetch -q "$RUNNER_TEMP/target.bundle" \
            "refs/verify/head:refs/heads/$BRANCH" "refs/remotes/origin/$BASE:refs/heads/$BASE"
          git clone -q --no-checkout "$origin" work
          git -C work checkout -q --detach "$SHA"
          [[ $(git -C work rev-parse HEAD) == "$SHA" ]]
      # Install what the command needs, each action pinned by commit sha, for example:
      # - uses: actions/setup-java@<commit-sha>
      #   with: {distribution: temurin, java-version: '21'}
      # - uses: actions/setup-node@<commit-sha>
      #   with: {node-version: '22'}
      - name: run the command
        id: command
        working-directory: work
        env:
          VERIFY_COMMAND: ${{ inputs.command }}
          EMBRY0_VERIFY_RUN_ID: ${{ inputs.run_id }}
          EMBRY0_VERIFY_HEAD: ${{ inputs.sha }}
          EMBRY0_VERIFY_BRANCH: ${{ inputs.branch }}
          EMBRY0_VERIFY_BASE: ${{ inputs.base }}
          EMBRY0_VERIFY_PR: ${{ inputs.pr }}
          CI: "true"
        run: |
          export EMBRY0_VERIFY_OUT="$RUNNER_TEMP/result/out"
          mkdir -p "$EMBRY0_VERIFY_OUT"
          set +e
          bash -c "$VERIFY_COMMAND" >"$RUNNER_TEMP/output.log" 2>&1
          code=$?
          set -e
          tail -c 65536 "$RUNNER_TEMP/output.log" | iconv -f utf-8 -t utf-8 -c >"$RUNNER_TEMP/tail.txt"
          jq -n --arg run_id "$EMBRY0_VERIFY_RUN_ID" --arg sha "$SHA" --argjson exit_code "$code" \
            --rawfile tail "$RUNNER_TEMP/tail.txt" \
            '{schema: 1, run_id: $run_id, sha: $sha, exit_code: $exit_code, tail: $tail}' \
            >"$RUNNER_TEMP/result/result.json"
          echo "code=$code" >>"$GITHUB_OUTPUT"
      - uses: actions/upload-artifact@<commit-sha>
        if: always()
        with:
          name: verification-result
          path: ${{ runner.temp }}/result
          retention-days: 3
          if-no-files-found: error
      - name: end with the command's status
        if: always()
        env:
          CODE: ${{ steps.command.outputs.code }}
        run: exit "${CODE:-1}"

  report:                      # optional; embry0 posts its own status and never sets status_context
    needs: [fetch, run]
    if: always() && inputs.status_context != ''
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    environment: verify
    steps:
      - id: token
        uses: actions/create-github-app-token@<commit-sha>
        with:
          client-id: ${{ vars.VERIFY_APP_CLIENT_ID }}
          private-key: ${{ secrets.VERIFY_APP_PRIVATE_KEY }}
          owner: ${{ github.repository_owner }}
          repositories: ${{ needs.fetch.outputs.name }}
          permission-statuses: write
      - uses: actions/download-artifact@<commit-sha>
        with: {name: verification-result, path: "${{ runner.temp }}/result"}
      - env:
          GH_TOKEN: ${{ steps.token.outputs.token }}
          REPOSITORY: ${{ inputs.repository }}
          SHA: ${{ inputs.sha }}
          CONTEXT: ${{ inputs.status_context }}
          URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
        run: |
          # result.json was written next to the target's code: read one integer from it, nothing else.
          code=$(jq -er '.exit_code | numbers' "$RUNNER_TEMP/result/result.json" 2>/dev/null) || code=""
          case $code in 0) state=success ;; "") state=error ;; *) state=failure ;; esac
          gh api -X POST "repos/$REPOSITORY/statuses/$SHA" -f state="$state" -f context="$CONTEXT" \
            -f description="verify run: $state" -f target_url="$URL" >/dev/null
```

## 8. Backend `local_runner`

### 8.1 The verify daemon

- **What it is.** A rootless dockerd under rootlesskit, owned by its own account (`embry0-verify` by default). It has:
  - its own unix socket, `/run/embry0-verify/docker.sock`, and no TCP listener;
  - its own user slice, container slice and address pool;
  - a data root on a filesystem of fixed size.
- **What it is not.** It is never the DinD service, the rootless sandbox daemon or the host's daemon (D5).
- **How the orchestrator reaches it.**
  - A compose overlay, `infra/docker-compose.verify.yml`, mounts the socket's directory and adds the socket's group.
  - That directory and the socket in it are root's, made by the host's service manager, which hands each connection on to the daemon as the verify account. The account's own socket is elsewhere.
  - At **every connection** embry0 opens the directory and the socket itself, following no link; requires both to be root's, and the directory writable by root alone; connects to the very socket it opened; and requires the listening process to be root's (`SO_PEERCRED`). The kernel names the process that called `listen`, which for a socket the service manager made is the manager (uid 0), not the daemon: so the check is for root, and a socket the account listens on itself is refused. The uid is read as the orchestrator's own user namespace shows it, so an orchestrator whose container's ids are remapped sees no root there and refuses every connection.
  - The sweep recognises the daemon and removes what it finds over **one connection**: once that ends, the sweep has failed.
  - `VERIFY_RUNNER_DOCKER_HOST` names the socket. It is an infrastructure address, like `DOCKER_HOST`, not policy.
  - With it unset, `local_runner` runs are `error` (`no_runner_daemon`).
- **Health probe**, at startup and every 10 minutes:
  - `docker info` must report rootless, cgroup v2 and memory, CPU and process limits, and the label `embry0.daemon=verify`, which the provisioning script puts in the daemon's own configuration. Nothing is created or removed on a daemon that fails this: the sweep removes every container it finds, so an address that names the wrong daemon must do nothing;
  - it must keep images in Docker's own store, not containerd's (`features.containerd-snapshotter: false`): there an image built locally has a `RepoDigests` entry like a pulled one's, and the sweep (8.5) tells the two apart by that entry;
  - the daemon must not be one embry0 runs sandboxes or proxies on: no `embry0.role=proxy` or `embry0.role=sandbox` containers, and not the `AGENT_RUNTIME` daemon's socket. The containers are looked at only until a daemon has passed once: its id is kept, in this process and beside the mirrors, and a container of those roles that turns up later is a run's, for the sweep to remove;
  - the egress self-test (8.3) must pass.

  All of it is made again before each run, and the self-test once more right before the command's container is created: a checkout can take minutes. The self-test is made a last time once the command has ended and the daemon is swept (8.2, step 8).

  The sweep and the self-test run in the deployment's own image, `local_probe_image` or else the deployment's `runner_image`, never a repository's: one repository's image without `bash` or `timeout` must not stop every other's runs. With neither on the daemon no run starts, and no sweep is clean (8.5).

  The self-test answers one of three things: it passed; a container reached a blocked target, which also ends the runs going on (`backend_down`); or nothing, when it did not run to its end, had nothing to test or found no way out. The third starts no run either, but is no breach: the ten-minute check runs beside a live run, which can remove the test's container.

  **After a breach no run on the daemon has a verdict**, one whose output was being read or whose cleanup went on included, nor one an earlier embry0 process left there: its command started before this process found the breach. That the rules hold again by then changes nothing.

  **Nothing the daemon answers is trusted to be small or to end.** Each call has a deadline for the whole of it, and each answer a limit (8 MiB for JSON, 128 MiB for a log), counted on the bytes as they came: embry0 asks for no encoding and refuses an encoded answer. A listing over its limit stops new runs and is not asked for again for an hour, or until the daemon is reset (8.8).

  **A reset.** While root resets the daemon (8.8) the file `resetting` stands beside the socket: new runs wait their turn, and one that had its turn but whose command has not started ends `backend_down` instead of starting it. The reset first waits for the runs going on, and closes the socket before it stops anything, so one that ends and is swept within that wait keeps its verdict; one whose container, output or cleanup the reset took is `backend_down`, never a verdict and never `sweep_failed`: the reset cleans the daemon, so it pauses nothing. The file `reset`, new at each reset's end, tells of one that began and ended between two calls. No answer from during a reset is kept, and what was held against the daemon before one, a failed check or an unclean sweep, is void after it: the next run makes its own checks. Until a reset, a run may have taken the daemon over (8.6), and then a later run of any repository can be recorded as passed when it did not pass, which unlocks the merge button.

  A failure turns the readiness check red, sets `embry0_verification_backend_up{backend="local_runner"}` to 0 and stops new local runs: each is recorded `error` (`backend_down`).

### 8.2 A run, step by step

1. **Queue**, once the head's bundle is ready (step 3), so that a slow forge never holds the queue's head. At most `local_max_concurrent` runs at once; the rest wait first-in, first-out within `queue_timeout_minutes`.
2. **Sweep** (8.5).
3. **Checkout.**
   - The orchestrator fetches the target's head and base branch into its bare mirror, before the run queues, so a slow forge holds up no other run:
     - the Slop-O-Meter's `GitMirror`, moved to `embry0/services/git_mirror.py` and shared;
     - with the job's forge credential, passed through git's environment config so no token is written to disk, and sent to the address the repository has now, never to the mirror's own `origin`;
     - the fetched branch tip must equal the run's sha (`head_moved` otherwise).
   - It writes a `git bundle` holding the head (as `refs/heads/<branch>`) and the base branch.
   - The orchestrator writes the bundle into a new work directory, `/var/lib/embry0-verify/work/<run_id>`, through the Docker archive API. The daemon makes the directory (`CreateMountpoint` on the helper's bind), so the orchestrator needs no access to the host's path; in it, `w/` has mode 1777, for whatever user the image runs as, and holds `origin.git`, `tree` and `out`.
   - A helper container then runs the runner image as that user, with `--network none` and `--cap-drop ALL`, and builds in the work directory:
     - `origin.git`, a bare repository holding the base branch and the head;
     - a work tree checked out detached at the sha, whose `HEAD` must equal it. A checkout that ends any other way is `error` (`checkout_failed`).
   - No credential, network or proxy is involved.
4. **The runner container.**
   - **Image and mounts:**
     - the pinned image, by id;
     - the work directory bind-mounted at the **same path** as on the host, because Testcontainers resolves file binds on the daemon's side;
     - the working directory set to the work tree.
   - **Docker access:**
     - the daemon's socket mounted at its own path, with `DOCKER_HOST` and `TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE` naming that path;
     - `GroupAdd ["0"]`, since the socket belongs to the account's group, which the user namespace maps to 0, and an image's ordinary user could not open it otherwise;
     - `--network host`, which on this daemon is rootlesskit's own namespace, since the daemon is pinned to `DETACH_NETNS=false`;
     - `TESTCONTAINERS_HOST_OVERRIDE=localhost`, so containers the tests publish are reached on that namespace's loopback;
     - `TESTCONTAINERS_CONNECTION_MODE=docker_host`, for Testcontainers for Python (seen with 4.16): in a container it otherwise replaces a local host override with the bridge's gateway, where nothing published on `127.0.0.1` answers. The Java and Node libraries do not read it.
   - **Limits:** `--cap-drop ALL`, `no-new-privileges`, and `--cpus`, `--memory` and `--pids-limit` from the section.
   - **Labels:** `embry0.managed=true`, `embry0.role=verification_run`, and the run and job ids.
   - **Environment:** `EMBRY0_VERIFY_RUN_ID`, `_HEAD`, `_BRANCH`, `_BASE`, `_PR` and `_OUT`, `CI=true`, and the cache variables (8.4). Nothing else: a test pins that the create payload holds no variable from the job's environment, from the reserved list or from the registry.
   - **Entry:** an embry0-owned entry script runs `bash -c "$command"` and exits with its status. The script stays process 1: a stop of the container is a signal it never forwards, then a kill, so it cannot reach a command that would answer it with exit 0. An image that cannot start it is that run's failure (`runner_lost`).
5. **Wait.**
   - On exit, go on.
   - At `timeout_minutes`, kill the container and sweep: `timed_out`.
   - On supersede or job cancel, kill and sweep: `superseded` or `cancelled`.
6. **Collect.**
   - The exit code comes from the container's state, never from its output, and only of the container embry0 created: another image, command or label is `error` (`result_mismatch`), since a run can replace its own container. A container that never started is `runner_lost`.
   - **Exit 0 is a pass only when the daemon has nothing to add.** With `OOMKilled` set (a process of the container was killed at its memory limit; in a pipeline the shell can still answer 0) or an `Error` noted, it is `error` (`result_disagrees`). Any other code keeps its meaning, and the output's end names the memory limit.
   - **The daemon must be the one the container was started on.** Its default network is made anew at each start of the daemon, and its id is a label of the runner container; another id at the end is `runner_lost`. Docker gives a container it finds dead at its start exit code 255, and one it kills as it shuts down 137: a run that ends in either is asked about again twenty seconds later, once such a daemon is gone.
   - The last `output_tail_kib` of its log is kept.
   - The regular files under `$EMBRY0_VERIFY_OUT` are read through the archive API: at most 1 MiB in all, no links. Everything is scrubbed.
7. **Clean up.** Sweep, then remove the work directory. The container that empties it is tried again as a removal is (8.5): right after a run that used up the daemon's processes or its disk it may not start at once. All tries together have five minutes, and after a second try the daemon must list no container.
8. **The egress self-test, once more**, on the daemon the sweep left clean, and before the run's end is a verdict, `timed_out` included. Rules lost while the command ran would otherwise be found by the next run's test, with this one already `passed`.
   - If a container reaches a blocked target, or the test cannot be made, the run is `backend_down`. A breach is the reason given even while the daemon is being reset. It holds for a run a restart left too.
   - **The sweep comes first** because what a run left can keep the test's container from starting, and that is no word on the rules: a command that exited 1 has `failed`, and the next run is not refused for it.
   - **A last test that says nothing is held against this run alone**: it is not kept as the daemon's health, since each run makes its own test before it starts. A breach is kept.
   - **Several at once:** with another run on the daemon there is no sweep, and the test is made beside it. A live run, or what the ended one left, can then keep the test from ending, and the run that ended has no verdict; that is the safe side.
   - **Not covered:** rules that were out and are back before this test: within the run, or while the sweep went on. The rules' timer puts them back within a minute, so it is bounded by that and by the ten-minute check, not excluded.

**After an orchestrator restart**, the waiter re-attaches by label. A container that is gone with no recorded exit is `error` (`runner_lost`), and so is a run that had none yet, unless its row says it still waited to start: then it takes its turn again. With `local_max_concurrent` above 1, no run is admitted beside one a restart left: another may have ended before it, with nothing swept since.

- The timeout is counted from the container's own `StartedAt`, so a restart does not extend it.
- Until the engine asks for them, containers of runs still live in the database hold up new runs, and no sweep touches them.
- A container that cannot be read or killed is followed five minutes past its timeout, then `backend_down`.

**When it started, and when it is read.** Every answer of the backend carries the container's own `StartedAt`, an end too: a run that ends between two of the engine's reads has its `started_at` all the same, held between when it was queued and now. The backend wakes the engine when the command starts and when the run has ended, so a short run does not wait for `poll_seconds_*`, which are `github_workflow`'s. What woke the engine decides nothing: it reads the run as on any poll.

**One mechanism to prove.** Step 4's route from the runner to the containers its tests start leans on rootless networking. The provisioning check proves it: a container that a runner on the daemon's network publishes is reached at `localhost`. If it fails there, the fallback is Testcontainers' default, the bridge gateway, proved the same way.

### 8.3 Network policy

**What a run needs:** package registries (Maven Central, npm, PyPI, the Go proxy), the container registries its tests pull from, and DNS.

**What it must not reach:**

- the LAN;
- overlay networks in the CGNAT range `100.64.0.0/10` (Tailscale and the like);
- the host's loopback and its compose networks, and with them the stack's services and the proxies;
- link-local addresses (cloud metadata);
- the host's own public address.

**How: rules on the host, keyed on the account.**

- Every packet a rootless container sends leaves through slirp4netns, a process of the account. So the host's `OUTPUT` chain sees it as the account's.
- A root-owned unit installs the chain and jumps to it from `OUTPUT` with `-m owner --uid-owner`, for the account and for each of its subordinate uid ranges: the account may run a process of the host as any of those.
- The jumps stay first in `OUTPUT`; a timer runs the unit's script every minute, since another tool can rewrite the host's rules. The chain is replaced in one transaction. The jumps carry one of two tags, and a new set takes the one that is nowhere in `OUTPUT`, so a set goes only once the one that takes its place is in, whatever stands above it.
- The unit is ordered before the account's user manager and required by it (`Before=` and `RequiredBy=user@<uid>.service`): without the rules, the daemon does not start. It comes after the network is up, since the rules name the host's own addresses and networks, and after the host's own Docker (an order alone: a host need not have it), whose bridges appear as it starts and would otherwise be in the rules only at the timer's first run.
- As a second layer the account's slice refuses the host's own addresses and the operator's (`IPAddressDeny=`). That filter also sees the packets between a run's own containers, so it names no network one of them could use.
- The chain:
  - rejects first of all whatever of the account's answers a connection somebody else opened (conntrack's reply direction), wherever it goes, so that a process of the account's that listens on the host serves no TCP connection;
  - accepts DNS (udp and tcp 53) to the host's resolver;
  - rejects `127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `0.0.0.0/8`, `192.0.0.0/24`, `198.18.0.0/15`, `224.0.0.0/4`, `240.0.0.0/4`, the host's own addresses, every network the host is directly connected to, and those the operator adds;
  - rejects all IPv6, unless the host has global IPv6, in which case it rejects loopback, ULA, link-local, multicast, the ranges that carry an IPv4 address (`::ffff:0:0/96`, `64:ff9b::/96`), the host's own addresses and the networks it is on;
  - lets everything else through.

**Why on the host.** Code that holds the socket can start a privileged container on the daemon's host network, with every capability inside the account's user namespace, and rewrite any rule in rootlesskit's namespace. It cannot touch the host's tables.

**Sockets.** Packet rules do not see unix sockets. The account's processes have a `/run` of their own (8.8), so the control sockets there do not exist for them. Abstract sockets belong to the host's network namespace and cannot be hidden: the provisioning check lists every socket the account can connect to and fails on one the operator has not named, saying which process listens and what to do. Three of a stock host pass by what they allow, not by their name, which any process may take: only while the service or program they are for listens there.

- multipathd's: it asks the kernel who connects and lets a user who is not root only list the host's disks, which `/sys` shows too.
- the iSCSI service's: it asks too, and refuses whoever is not root.
- the docker client's, `@docker_cli_<32 hex digits>`: it listens while a plugin of it runs, to tell the plugin to end, and reads nothing.

**The daemon's own settings.**

- Host loopback is off (`DOCKERD_ROOTLESS_ROOTLESSKIT_DISABLE_HOST_LOOPBACK=true`).
- `dns` is set to public resolvers for containers.
- `ip: 127.0.0.1` makes a published port bind loopback unless a run asks otherwise.

**Inbound ports.**

- **A published port does not listen on the host.** rootlesskit runs with no port driver (`DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER=none`), so a port a container publishes, on `127.0.0.1` or `0.0.0.0`, is in the daemon's own network namespace alone. The runner is in that namespace (8.2, step 4), and so are the containers it starts with the host network: Testcontainers and compose reach a published port at `localhost` as before, and at the bridge's gateway too. Docker knows this mode and publishes with its own proxy there. The first design, with the builtin driver, bound every published port on the host as the account.
- **What can still listen on the host** is a process of the account outside that namespace, which a run can start through the account's user manager (8.6). It serves no TCP connection: the egress chain refuses its replies. A UDP datagram from outside can still arrive at it. A reply from the address that was asked is refused; one sent from another local address is a new flow to conntrack, so the first rule does not see it, and the rest of the chain lets it go where the account may send anyway: no private range, none of the host's addresses or networks.
- The provisioning check publishes a port on each address, reaches it at `localhost`, and finds nothing of the account's listening on the host.
- **Not prevented: holding a port another service of the host wants.** Such a process can bind any free port of 1024 or above until the next reset, so a service that starts, or restarts, meanwhile and wants that port does not get it. Where systemd is built with BPF (`+BPF_FRAMEWORK`), the operator can reserve the ports the host's services need (`VERIFY_RESERVED_PORTS`), which become `SocketBindDeny=` on the account's slice. No more than those: the filter goes by control group, not by network namespace, and every container a run starts is in the account's group, so a reserved port is refused to a test's own server in its own container too. It sees the port a program names, not one the kernel picks for it. A systemd without BPF, Ubuntu 24.04's among them, takes `SocketBindDeny=` and does nothing: there the provisioning script refuses the setting before it changes anything. Every other port can still be held. What would prevent it for all is a network namespace for the whole account with a routed link of its own (17).

**Self-test.** On every health probe and before every run, a throwaway container on the daemon's default network, then one on the host network a runner gets:

- tries each `local_egress_blocked_probes` target, each of which must refuse or time out;
- tries `local_egress_open_probe`, which must connect; it is someone else's service, so one refusal is tried once more, five seconds later.

Each target must have been answered for, and the container must have said it was done: a container that did not run fails the test.

The blocked targets are addresses the provisioning check showed reachable without the rules, such as the host's LAN address and SSH port, so a pass is not a target that never answered anyone. An empty blocked list fails the self-test: a check that tests nothing must not read green. So does a target that is a name rather than an address, since a name that does not resolve is as unreachable as a blocked one.

**Allowlist alternative, not built.** An egress proxy that allows only the registries' domains is stricter, but needs upkeep. The maintainer chose the rules above with the public internet open (D16).

### 8.4 Caches

- **One cache volume per repository** on the daemon: `embry0-verify-cache-<sha256 of the slug, 16 hex>`, mounted at `/cache`.
- The runner gets:
  - `MAVEN_ARGS=-Dmaven.repo.local=/cache/m2`;
  - `npm_config_cache=/cache/npm`;
  - `PIP_CACHE_DIR=/cache/pip` and `POETRY_CACHE_DIR=/cache/poetry`;
  - `GOMODCACHE=/cache/go/mod` and `GOCACHE=/cache/go/build`;
  - `GRADLE_USER_HOME=/cache/gradle`;
  - `XDG_CACHE_HOME=/cache/xdg`.
- **Poisoning.** The volume is writable, so a run can plant something that a later run of the same repository uses. That can change a verdict but never reveals a secret. Two things bound it:
  - the volume is replaced after `cache_max_age_days`, and at once when its date is ahead of the clock;
  - `DELETE /api/v1/repos/{owner}/{repo}/-/verification-runs/cache` (admin) removes it at once, or answers 409 while a run of the repository uses it, and 503 when the daemon is being swept for longer than twenty seconds.
- **Mirrors.** The orchestrator's bare mirrors hold the repositories' code: one no run fetched for `cache_max_age_days` is removed, whether the repository is still registered or not.
- **Images.** Images pulled from registries are the daemon's image cache (8.5 keeps them).
- **One daemon is one trust domain.** A run can reach every volume and image on its daemon, another repository's cache included. Repositories that must not be able to affect each other's verdicts need daemons of their own. In this release every `local_runner` repository uses the deployment's one daemon.

### 8.5 Resource caps, concurrency and cleanup

**Caps at three levels.** Root sets each where the account cannot raise it:

- **The account's user slice:** `MemoryMax`, `TasksMax`, `CPUQuota`, and a low `CPUWeight` and `IOWeight`, so the host's other work wins when both want the same core.
- **The daemon's container slice** (`cgroup-parent`). It caps the runner together with every container its tests start, which carry no limits of their own.
- **The runner container's own limits.**
- **Disk:** the data root and the work directories sit on a filesystem of fixed size.

**Concurrency:** `local_max_concurrent`, default 1.

**The sweep** runs before and after every run, and at startup. It:

- removes every container, and every network the daemon did not create;
- removes every volume except the cache volumes;
- removes every image tag whose image was not pulled from that tag's repository (no matching `RepoDigests` entry), and every image built during a run, so a run cannot plant an image under a name a later run pulls. A digest of a registry on loopback, which a run can serve itself, is no pull. The runner images stay: those a settings layer or a live run names by id, and those tagged `embry0-verify-runner` before the run began. An image pulled and tagged again within its own repository stays too: an accepted residual;
- removes every plugin (finding one also raises an alarm) and prunes the build cache;
- checks that swarm mode is inactive.

It then empties the work root and lists everything again, and must find nothing left. A daemon can still be at a removal it has answered: the sweep removes and lists again after 1, 2, 4, 8 and 15 seconds before it says something is left.

- **A verdict waits for a clean sweep.** With `local_max_concurrent` over 1 the daemon cannot be swept while another run is on it: such a run's verdict does not wait, and no new run starts until the others have ended and a sweep is clean.

**The image it cleans with** (8.1) can go like any other: `docker system prune -af` in a run takes every image no running container uses, a stopped container's included, since the prune removes that container first. No container of embry0's can hold it, then. So:

- embry0 copies the image from the daemon once and keeps the copy beside the mirrors, 2 GiB at most, and as much again while it is made. A copy that is found damaged when it is needed is deleted, so that it is made again once the daemon has the image. It keeps only what the image's id vouches for: the id is the digest of the image's configuration, which names each layer's, and all of them must match, so the daemon need not be trusted. The copy is an archive embry0 writes itself, of the checked configuration and layers alone and with no name, never the daemon's: another reader of tar could find more in that. An archive that is wrong or too large is asked for again an hour later, after any other failure at the next check;
- wherever it needs the image and the daemon has none, it loads the copy, once the daemon is recognised, and looks for the image by its id;
- when it cannot, the sweep is not clean and says so: the work root was not emptied.

The runner images of single repositories are root's to put back (8.8).

- If something is left, the run is `error` (`sweep_failed`) and the backend is paused: new runs are recorded `error` until a sweep comes back clean.
- That raises `Embry0VerificationSweepFailed`.

Pulled images stay.

**Timeouts:** the runner is killed at `timeout_minutes`, then swept.

### 8.6 Threat model

Assume the change under test is hostile: an agent can be steered by what it reads.

**What it gets.** It runs as the account, and it holds the daemon's socket. Through the socket it can:

- run containers with every capability inside the account's user namespace;
- bind-mount any host directory the account can read;
- reach the account's user manager, and so start host processes as the account, or as one of its subordinate ids;
- change anything in the daemon's data, the layers of the images it keeps included, and replace the daemon's process with one of its own.

The account is therefore **not** a boundary, and neither is anything it can write. Its user units, `daemon.json` and the daemon's binaries are root's, in directories of root's, so a change to the account's daemon lasts until the next reset (8.8) and no longer.

**What holds.** Root sets every control below, and the account cannot change any of them.

| Control | What it stops |
|---|---|
| The account itself: an unprivileged uid, a user namespace, in no group that owns another socket | root on the host; other users' private files; the other daemons' sockets |
| What its user manager sees: `ProtectSystem=strict`, a `/run`, `/tmp`, `/var/tmp` and `/dev/shm` of its own, and masks (`InaccessiblePaths=`) on `user@<uid>.service`; a user namespace inherits them locked, so they cannot be unmounted | reading world-readable trees the daemon does not need (other homes, data disks, backups), the control sockets of the host's services, leaving files outside its own filesystem |
| A device policy on `user@<uid>.service` (`DevicePolicy=closed`, with `/dev/net/tun`, `/dev/fuse` and ptys allowed) | world-accessible devices, such as a GPU node of mode 0666 |
| `cron` and `at` refuse the account | host processes outside the user manager, where the masks and the device policy do not hold |
| The host egress chain, by uid and subordinate uid range | the LAN, overlay networks, the host's loopback and compose networks, the networks it is on, cloud metadata |
| The orchestrator's socket is root's, in a directory of root's (8.8) | pointing embry0 at another daemon |
| The reset, by root, from a root-owned image archive (8.8) | keeping control of the daemon, or of an image, past it |
| The slices and the fixed-size filesystem | starving the host of CPU, memory, processes or disk |
| No credential and no route to the proxies | forge tokens, LLM accounts, other repositories' code |

**What it can still do:**

- reach the internet, and send there anything it can read: its own source, the caches and images on the daemon, and whatever world-readable files on the host the masks do not cover;
- spend its CPU, memory and time up to the caps;
- affect the runs after it, **until the next reset**: through the caches and the image store (8.4, 8.5), and, by taking over the account's daemon, whatever those runs do and answer. Said plainly: until the next reset a later run, of any repository on that daemon, can be recorded as passed when it did not pass, and that unlocks the merge button. Between resets the daemon's runs trust each other; a repository that must not trust another's changes needs a daemon of its own;
- hold a port of the host's that the operator did not reserve, serving no TCP connection on it (8.3);
- go unnoticed where the egress rules were out and back before the last self-test (8.2, step 8);
- try a kernel exploit. User namespaces widen the kernel's attack surface, and a kernel exploit is outside this design: keep the kernel patched;
- make its own checks pass (D12).

### 8.7 Why rootless and not sysbox

Sysbox would give the runner a real dockerd inside a system container, and it hides the host's filesystem by default.

The case against it:

- **It is an OCI runtime of a rootful dockerd, with root daemons of its own** (sysbox-mgr, sysbox-fs). The rootful daemon is either:
  - the host's, where adding a runtime needs a daemon restart under production containers; or
  - a second one, which is root on the host.
- **An escape from a sysbox container is root's problem; an escape from rootless is an unprivileged account's.**
- **Its kernel support trails new kernels.**

Rootless reaches the same filesystem isolation with root-set mount masks on one account, and adds nothing to the host's daemon. embry0 already runs and documents a rootless daemon (provisioning.md, §10), so this one reuses its recipe.

A microVM runner (Kata, Firecracker) would isolate better than either, with a kernel of its own. The `github_workflow` backend is that option in practice: GitHub's runners are throwaway VMs.

### 8.8 Provisioning

`infra/rootless/provision-verify-daemon.sh` shares its checks with `provision-sandbox-daemon.sh` (`lib.sh`), its settings and files with the check, the reset and the egress rules (`verify-lib.sh`), and is idempotent.

**Settings** are environment variables, listed in provisioning.md. Every value that belongs to one site is a setting; none is in the script. They are kept in a root-owned file that only root reads, `/etc/embry0/verify.conf` (a run can mount `/etc`; the slice's drop-in, which names the same addresses, is root's to read too): one that is not given stays as it was, a value given for a list (masks, blocked addresses, blocked probes, allowed sockets) is added to it, and only `--drop NAME=value` takes one off. `--check`, `--reset`, `--refresh-addresses` and `--remove` go by that file alone. `--remove` deletes it last, so a removal that stopped half way can be run again. Sizes reach the units in bytes: systemd goes on without a limit it cannot read.

**What the daemon and an archive say.** A run may have taken the daemon over, and an image archive comes from elsewhere, so root's scripts take neither at its word. Every docker command has a time, 512 MiB of memory and 1 MiB of answer; past any of them it has failed. An id, a port or a process number the daemon gives is used only if it is one. Of an archive's names the configuration's alone is used, and only in the two forms Docker writes, each of which holds the digest its content must have.

**The files.** One list names every file the script writes, with what writes it. Setting up installs them, the check compares them and `--remove` deletes them, so none can be forgotten in one of the three.

It:

1. checks the prerequisites: cgroup v2, `newuidmap`, `slirp4netns`, `dockerd-rootless.sh`, iptables, and an AppArmor profile allowing rootlesskit user namespaces where AppArmor restricts them;
2. creates the account, with no login shell and a home outside `/home`, refuses one with no subordinate uid and gid range or in another group, and refuses it `cron` and `at`;
3. stops everything of the account: its user manager, then every process of its uid and its subordinate ids. Nothing of it runs while the files change, and the script starts no process as the account in the host's own view;
4. installs, all root's and unwritable by the account:
   - the egress script, its unit (required by `user@<uid>.service`) and its timer;
   - a `user@<uid>.service` drop-in: the controller delegation; `ProtectSystem=strict` with only the daemon's filesystem writable; a `/run` of its own that holds the account's runtime directory, the daemon's socket directory, the resolver's file and the sockets of the service manager's notifications and journal; `PrivateTmp=`, `PrivateIPC=`, a `/dev/shm` of its own; `InaccessiblePaths=` for `/home`, `/root`, `/srv`, `/mnt`, `/media`, `/opt`, `/boot`, `/var/backups`, `/var/log`, the host's own Docker data, and every mount the operator names; `DevicePolicy=closed`, with `/dev/net/tun`, `/dev/fuse` and ptys allowed;
   - the user slice's ceilings;
   - the daemon's unit and slice in `/etc/systemd/user` (`ConditionUser=`), and its `daemon.json` in `/etc/embry0`: slirp4netns, no port driver (8.3), host loopback off, `DETACH_NETNS=false`; a socket-only listener, `ip: 127.0.0.1`, `dns`, `cgroup-parent`, `data-root`, the label and the image store of 8.1;
   - the orchestrator's socket: a socket unit of the system's, `/run/embry0-verify/docker.sock`, `root:<account's group>` mode 0660, in a directory of root's. `systemd-socket-proxyd` passes its connections to the daemon's own socket. It runs as neither root nor the account, with no network, and sees that one socket: if the account puts something else there, it can only be something the account could reach itself;
   - the scripts, units and timers of the reset and of the runner images;
5. resets the daemon.

**The runner images between resets** (`verify-images.sh`, a root timer, every minute). A run can remove any image, and a repository whose image is gone has no runs until it is back. The script loads those of root's archives whose id the daemon does not have, through the orchestrator's socket: the daemon's own is in a directory the account can write to, and root uses it only during a reset, once that directory is new and no process of the account's is left. It stands back while the lock of the reset and the provisioning is held, and has 15 minutes at most, since a reset waits for that lock. The image embry0 cleans with it puts back itself, at once (8.5).

**The reset** (`verify-reset.sh`; `--reset`, and a root timer, `VERIFY_RESET_CALENDAR`, daily by default) starts the daemon again from nothing:

1. it writes `resetting` beside the orchestrator's socket, so that embry0's runs wait (8.1), and waits until there is no container, stopped ones included, at two looks five seconds apart, up to `VERIFY_RESET_DRAIN_MINUTES`: a run whose command has ended is still read and swept. Such a run keeps its verdict. A daemon that gives no answer, or one past the limits above, is not waited for;
2. it stops the orchestrator's socket with its proxy, and goes no further unless both are down; then the account's user manager, and kills every process of the account's uid and subordinate ids until none is left. If one stays, it stops there and the socket stays closed;
3. once no loop device holds its fixed-size image (it stops there if one does, or if it cannot tell), it makes the data filesystem again on it (`nodev,nosuid`; its top is root's, with a data root and a `work/` directory of the account's below it), and clears the daemon's socket directory;
4. it starts the user manager and the daemon, and loads the runner images from the archives root keeps. An archive's image id is the digest of its configuration, computed when the operator adds it (`--add-image`), and the daemon must have an image of that id after the load;
5. it opens the socket, writes `reset` anew, and removes `resetting`. A reset that fails leaves the socket closed: runs are `backend_down`. Where the socket or its proxy would not stop (step 2) the daemon is still up: then `resetting` stays until a reset ends well, so no new run starts, and the message says what is up and what to do. A file of root's, written to disk before anything is stopped and deleted only here, keeps it so across a reboot: the socket does not start while it is there, and the user manager starts only during a reset.

Everything a run left is gone then, the caches and pulled images with it. Runner images are therefore **not** built on the daemon: the operator builds one elsewhere and adds its archive.

**A reset per run** would close what 8.6 leaves open. It is possible, and not built: it costs each run the restart of the user manager and the daemon, the load of the runner image and every image and dependency it would find in a cache (minutes for a suite that pulls several, not measured), the per-repository caches of 8.4 lose their purpose, and the orchestrator would need a way to ask root for it, which it has none of today. The interval is the operator's: `hourly` bounds a takeover to an hour.

**The check** (`--check`) refuses to say ready unless each of these holds. Whatever cannot be read is a failure:

| Checked | How | Control, which shows it can fail |
|---|---|---|
| the installed files | each is what the script writes with the kept settings, root's, and not writable by others; so are the daemon's binaries | — |
| units and ceilings | the egress unit and its timer, the runner images' timer, the reset's timer and the socket are enabled and active, no unit waits for a reload; memory, swap, process and CPU ceilings as the kernel has them, of the account's slice and, while a container runs, of the containers' own; no failed reset is pending | — |
| the filesystem | its mount is that image, of that size, `nosuid,nodev`, its top root's | — |
| masks | from the mounts in the user manager's own `mountinfo`, never from a directory that could not be listed; `/run`, `/tmp`, `/var/tmp` and `/dev/shm` are not the host's; every filesystem of the host is masked | a container that mounts `/` reads `/usr/bin` |
| processes | none of the account's in the host's own mount namespace, but systemd's own `(sd-pam)`: the manager's child, whose files in `/proc` are root's, and one alone. The account can make no such process: what its manager starts or takes over has the manager's view | — |
| the probes themselves | a process as the account and one as a subordinate id: its ids, no capability, the account's slice, its view. `setpriv` sets the ids inside the unit, since systemd's `User=` knows no id without a name | each says that it ran to its end |
| sockets | every path socket the account may write to and every abstract one, each allowed by name, by the start of one for an abstract name that changes with its process, or as one of the three of 8.3 | the daemon's own socket is among them |
| the egress rules | both chains and their jumps, for IPv4 and IPv6 | — |
| egress | each blocked target, an address and a port, from a container on the default and on the host network, and from a host process of the account and of one of its subordinate ids, run in a unit with the account's masks; only a probe that says it tried and ended found anything | the host reaches the target; each of the four reaches the open probe |
| devices | a privileged container opens no world-accessible device | another user of the host opens it |
| what a run needs | the work directory, the socket as an ordinary user in group 0, a test container published on `127.0.0.1` and on `0.0.0.0` at `localhost`, with nothing of the account's listening on the host | — |
| Docker's version | the daemon's own answer and the installed program's, 29.10.0 or later | — |
| a copy into a container | a file copied into a container that was made with a read-only bind mount from the data filesystem, read by the container once it starts, which also sees that mount as read-only | the same copy into one without the mount |
| reserved ports | a container listens on none of them | it listens on another |

**Docker 29.10.0 or later.** For a copy into a container Docker mounts the container's bind mounts anew. Before 29.10.0 a rootless daemon did so without the flags of the filesystem they are on, and the kernel lets no user namespace clear `nosuid` or `nodev`, so the copy failed on this data filesystem. Either flag alone has that effect. Dropping both was looked at and not done: a second hold on set-uid files and device nodes would go for a fault that Docker has mended. Provisioning refuses a new daemon on an older Docker, and only warns where one is set up: a changed setting may be there to close something. No other mode asks for the version, so a daemon on an old Docker can still be reset and removed.

**Over the orchestrator's socket** the check starts each container detached, waits for it, reads its log and always removes it. `systemd-socket-proxyd` ends both directions of a connection as soon as one side has closed its own, which an attached `docker run` does at once: its output is lost and its exit code reads 0. The backend is not affected: it neither attaches nor runs `exec`, and each of its calls is one request on a connection it keeps open until the answer is whole. Nor are the image timer and the reset's wait, whose commands are plain requests.

**The host's addresses** are in the slice's file, and change. `--refresh-addresses` writes that file again and has systemd read it, without a reset; the check names it when they differ. The egress rules, the first layer, follow within a minute by themselves.

No registry login of the caller's reaches the daemon: the script gives the client an empty configuration.

`docs/ops/provisioning.md` gains §11, "A verification runner daemon": requirements, setup, the overlay, the runner images, the reset, and the check.

## 9. How the result feeds the job

### 9.1 Outcomes

| Outcome | When | What the job does |
|---|---|---|
| `passed` | exit 0 | Covered items are met; the route goes on to `verification_run_next`. |
| `failed` | any other exit code not in `error_exit_codes` | A fix round while rounds remain, else `done_when.on_unmet`. |
| `timed_out` | past `timeout_minutes` | Same as `failed`: a hung test is the change's until shown otherwise. The guidance says it timed out. |
| `error` | exit code in `error_exit_codes`; the command could not start; the result was missing, mismatched or disagreeing; the backend refused or was down; queue timeout; head moved | Re-run up to `error_retries`, then `done_when.on_unmet` with no fix round (D10). Except `not_configured`, which is verification off for that repository: no retry, no `on_unmet`, and the route goes on (17). |
| `superseded` | a newer run for the branch | Nothing: the newer run decides. A job still waiting on its own run reads it as no verdict (the `error` row above, D10): its next attempt reads the branch's tip again, which another head now holds (`head_moved`). |
| `cancelled` | the job was cancelled | Nothing: the job's task is gone. A run a waiting job sees cancelled by someone else is read as no verdict, as `superseded` is. |

### 9.2 Fix rounds

- **A counter of its own.** `verification_fix_rounds` on the job state, separate from `done_when_retries` and from review's `retry_count`.
- **The developer is told in advance.** When the section is on, the developer's contract says so, on every run:
  - after it pushes, embry0 runs `<command>` on a runner with Docker, and that command cannot run in the sandbox;
  - it should run what it can before pushing (unit tests, type checks);
  - the items marked as checked by the run need no report from it.

  This alone ends the pattern of a developer spending its turns failing to start a daemon.
- **What a fix round gets** (`verification_followup`):
  - the command, the outcome and the sha;
  - the failing test names, read from the output and the `out/` files with the gate's parsers (pytest, Surefire, `go test`, vitest);
  - the last 200 lines of the output and of each `out/` file that names a failure;
  - all scrubbed, at most 12 KiB in all, and framed as output of the repository's code, not as instructions: everything the repository wrote (the names, the output, each out file and its path) is in a fenced block, after the line that says so, in a fence longer than any it holds. An out file's path is the first line of its block and is kept whole: only the excerpt after it is trimmed to the block's share.
- **Inside the job.** Each fix round is a coding run within the job's budget. After it pushes, the done-when check runs again, then a new verification run.

### 9.3 Done-when items the run shows

- **The marker.** A done-when item may carry `checked_by: "verification_run"`.
- **Who sets it:**
  - **triage**: its done-when guide, when the repository's section has a command, names the check and asks it to mark the items the check shows;
  - **a person**: `PUT /jobs/{id}/done-when` accepts the field;
  - **the `covers` phrases**: for a list without the marker (from the ticket, or a triage that set none), an item is marked when its `done` or its `shown_by`, whole or one of its clauses (split at commas, semicolons, colons, brackets, "and", "or" or a dash), is one of them, compared without case, a leading article or closing punctuation (`done_when.covered_by`). A phrase that is only a word inside an item does not mark it: `covers: [tests]` leaves "Add tests for the parser" alone, which a run of the check does not show. It is applied once, when `plan_route` stores the list triage drafted or the ticket gave, with the job's own copy of the section (D13), and that marking is stored with the list. After that the stored list decides: a person's list keeps exactly the marks the person gave it, and nothing marks a list again as a coding run reads it, so a person who removes the mark takes the item back for good. A list with any item marked is left as it is.
- **The developer does not report these items.** `check_report` leaves them out of `unmet` and records them `pending_verification`.
  - **A person's edit while the coding run works** (#830). The run's report applies to the stored list only for items the run worked to, and whether an item is marked is part of that while the job's runs are on. So an item a person marks, or adds marked, mid-run is pending for the verification run: neither met on the developer's word nor sent back as not checked. One unmarked mid-run reads not checked, for the next coding run. The run's own pending items stay pending under their new ids. With the runs off, the marker changes nothing.
- **What the run decides:**
  - on `passed`, they become met, with evidence "verification run <id> passed on <sha>";
  - on any other outcome, they stay unmet, with the outcome as evidence. Once the rounds are spent they stay pending too, so the run a pause's continue starts decides them again (9.4).
  - It decides them on the list as it is stored when the run ends, by item id: a person may replace the list on the job page while the run runs, and the job's own older copy is never written back over it. The verdict is written over the list it read only (`done_when.rewrite_stored`, #830): an edit that lands between that read and the write is read again and decided on.
- **A run with no covered items still gates the job.**

### 9.4 When the rounds run out

A `failed` or `timed_out` outcome after `fix_rounds` rounds, or an `error` after `error_retries`, applies the job's `done_when.on_unmet` (D13). The stage is `verification_run_failed` or `verification_run_errored`, and `unmet_action` applies its rule that `review` with no review step ahead becomes `pause`.

| `on_unmet` | What happens |
|---|---|
| `pause` | The `max_retries` pause, naming the outcome. `continue_retrying` runs one more fix round (`failed`) or one more run (`errored`); `merge_as_is` and `abandon` behave as today. |
| `review` | The route goes on as it stands. Review judges with the outcome in front of it, the pull request lists it, and merge approvals refuse while it is not green (9.5). |
| `fail` | `ERR_VERIFICATION_RUN_FAILED`. The pushed branch gets the pull request of a job that did not finish, labelled human-merge-only, as `on_unmet: fail` does today. |

### 9.5 Merge approvals

- **One more check.** For an ask on a repository whose section has a command, the CI picture (`classify_checks`) gains one entry, named `status_context` (or "verification run"). It comes from the latest run row for the ask's head sha:
  - an active run is pending;
  - `passed` passes;
  - anything else fails.

  A commit status with the same context is skipped: the row is the source.
- **A head with no run** (a person pushed after the job ended): the sweep starts a run for it, attributed to the job, with no fix rounds. A run of it that ended with no verdict is started again by the sweep up to `error_retries`; a failed run is a verdict and is not. The section is the job's own copy (D13), the one its newest run kept on its row, else the repository's as it reads now; an ask with no job has no run to start, and its entry stays pending. A decide only reads the run: it never starts one.
- **The ask's run is the ask's.** An ask is for a completed job, so its run is a run of an ended job, which the engine's reconcile stops. The reconcile leaves it alone while an open ask of that job names its head, and stops it once the ask is gone. After a restart nothing waits on it, so the sweep waits on the ask's head's active run of the ask's job when nothing in the process does, on a posted ask too, and before it reads the pull request: a run whose pull request GitHub cannot read still ends by its deadline. A run whose kept request cannot be read (a restart between its insert and its request's write, or a row an earlier release wrote whose section this release refuses) cannot be waited on: once its deadline has passed the sweep ends it `error` (`engine_error`), and its retry or a run again takes over. A release that changes the section's fields carries the kept requests forward, as the settings document's schema version is carried; otherwise a run still live at its backend when that release starts is ended `error` past its deadline, never stopped at its backend, and run again. A run being stopped at that moment is ended past its deadline with the end its stop kept (14.2a), and then run again by a person, or by the sweep for an `error` end on an unposted ask.
- **The CI wait** for an ask whose run is active extends to the run's deadline, instead of `MERGE_APPROVAL_CI_WAIT_MINUTES` alone. A run the sweep starts is active from the pass that starts it: its entry carries the deadline the engine gives it, so the ask waits for it. A start that fails leaves the entry as read (an active run keeps its deadline, a failed one stays failed); a run that cannot be read is a pending entry, never dropped from the picture.
- **A run being stopped** (`stopping`) is pending, to its deadline and the stop's grace past it (at most three minutes, `STOP_GRACE` and two tries; an ask's CI wait ends at the deadline itself): it has no verdict yet, and a refused newer start may give it back. A stopping row whose kept request this release cannot read (a row an earlier release wrote) cannot have its stop go on, since the stop needs the request: past its deadline the reconcile ends it with the end its stop kept (`report.stopping`), and the entry reads that end.
- **Approving.** `decide` refuses an approve while the entry has not passed, as for a red check. The ask stays `pending`.
- **The recommendation** names the run.
- **Its name** is the section's `status_context`, or "verification run" without one; the entry carries the run's id and its page, kept on the ask (`ask.verification_run`).
- **Running it again.** `POST /merge-approvals/{id}/verification-run`, for whoever may decide from the dashboard (an admin, or the person the ask's quest is handed to), runs the ask's head again: whatever its last run ended in, under the repository's section as it reads now. It is refused while the head's run is active, for a decided ask, while GitHub cannot say the pull request's head (a run of a stale head would supersede the live head's run on the branch), for a pull request that is not open, and once its head moved. The run goes back through the gate: the sweep waits for it, and an approve needs it passed.
  - **One start per head at a time, in this process.** A head's start, by the sweep or by a person, reads the head and starts under a lock of the head's, and a run this process started is active until its waiter ends, its row written or not: two at once start one run, and the sweep waits for a run again's run instead of starting a retry beside it. The lock and the run in flight live in memory, which is enough while the orchestrator runs as one process (one uvicorn worker; architecture, the #622 paragraph). With `WEB_CONCURRENCY` above 1, two workers could each start a run of the head; one supersedes the other, and the head may read red: fail-closed, and a run again clears it.
  - **The record.** Each writes a `merge.verification_run_again` audit row with the run, whether the section it reads differs from the job's own copy (`section_changed`) and how the head's run before it ended (`previous_run_id`, `previous_status`).
  - **Who may adopt a changed section** (operator decision, review of 2b round 2): the person the ask is handed to may run the head again under the repository's section as it reads now, even when it differs from the job's copy. Changing the section needs an admin's settings write, audited as `settings.updated`; the run again's row says that it used a different one.
- **How an ask a run blocks gets out**, each way the gate fails closed:
  - the head's run gave no verdict and its retries are spent: run it again;
  - the job's own copy of the section is refused (`verify_repository_refused`): fix the repository's section, then run it again, which reads the repository's;
  - the head's run failed: a new push (a new ask), or run it again for a fail worth trying twice;
  - an ask with no job (only rows from before asks named one): turn the repository's section off, or merge outside embry0;
  - the run is still active, or being stopped: its verdict comes by its deadline. A run nothing can wait on (its request unreadable) is ended `error` past it; then the sweep's retry takes over for an unposted ask within `error_retries`, and otherwise a person runs it again. A stopping row whose kept request this release cannot read is ended past its deadline with the end its stop kept; then a person runs it again, or the sweep's retry does for an `error` end on an unposted ask within `error_retries`.

  Nothing in embry0 approves without a passed run, and that is deliberate (operator decision, review of 2b round 2): no admin override, no setting that leaves the run out of the gate. The ways out are running it again and, for whoever may, merging on the forge outside embry0, where the forge keeps its own record.

### 9.6 Question cards

- A failed run while fix rounds remain starts a fix round: no pause, no question, no card.
- Only the exhausted case with `on_unmet: pause` pauses the job. The question-cards spec's pause tier (its 5.2) cards that pause, with the pause's own options. No new card kind is needed.

## 10. Data model

**Table `verification_runs`** (migration 165, with the role of section 6; the number is rechecked against `main` and open pull requests at merge):

| Column | |
|---|---|
| `id` | text, `vr_` + a ULID: 26 characters of lowercase Crockford base32 (no `i`, `l`, `o`, `u`), 48 bits of milliseconds then 80 random bits, so ids sort by creation (`new_run_id`) |
| `job_id`, `repo`, `branch`, `head_sha`, `base_branch`, `pr_number` | what is verified. `job_id` references the job, and a row goes with it. `repo` is stored lowercased, so one repository is one branch key. `head_sha` is 40 lowercase hex. `pr_number` is null or 1 or more |
| `backend`, `command_digest` (sha256, hex), `round` (0 for a first run), `attempt` (1 for a first try) | |
| `status` | `queued`, `dispatched`, `running` (active: at most one per branch); `stopping` (asked to stop, not seen ended yet: migration 171); `passed`, `failed`, `error`, `timed_out`, `superseded`, `cancelled` (ended) |
| `reason` | set exactly when `status` is `error`, a lowercase word: `not_configured`, `forge_unsupported`, `verify_repository_refused`, `no_verify_credential`, `no_runner_daemon`, `backend_down`, `head_moved`, `queue_timeout`, `error_exit_code`, `result_missing`, `result_unreadable`, `result_mismatch`, `result_disagrees`, `sweep_failed`, `checkout_failed`, `runner_lost`, `run_ambiguous`, `head_unreadable`, `engine_error` (`ErrorReason` in `backend.py`, a closed set since metrics label by it; a backend pull request adds what it needs) |
| `exit_code` | 0–255; 0 for `passed`, set and not 0 for `failed` |
| `external_id`, `external_url` | GitHub run id and URL, or container id; null on a `dispatched` row until the backend's `find` names it |
| `queued_at`, `started_at`, `finished_at`, `deadline_at` | `finished_at` is set exactly when the run has ended; `deadline_at` is set when the row is written |
| `output_tail` | scrubbed, at most 512 KiB |
| `failing_tests` | jsonb array |
| `report` | jsonb object: the out-file excerpts and the status posts |
| `status_posted` | the commit status state embry0 last posted on `head_sha` (`pending`, `success`, `failure`, `error`), null when none, so a waiter that re-attaches knows what it still owes |

Indexes:

- `(repo, head_sha)`;
- `(job_id)`;
- a partial index on `(backend, deadline_at)` for the active statuses, which the overdue gauge and the waiter's re-attach read;
- a partial unique index on `(repo, branch)` for the active statuses, which enforces D11;
- a partial unique index on `(backend, external_id)` where `external_id` is set, so one external run is adopted by one row at most.

**Job state:** `verification_run` (the latest run's summary), `verification_fix_rounds`, `verification_followup` and `verification_run_next`.

**Done-when list:** items gain `checked_by`, and the report gains `pending_verification`.

**The request on the row.** `report.request` keeps what the run was started with: the repository, its forge and the section as the job read it (no credential: the section holds none). A run can then be stopped from its row alone, by a job's cancel or by the reconcile (14.2), with no job state to read.

**Retention:** rows follow their job: they are deleted with it (`ON DELETE CASCADE`), and the job log retention sweep (`JOB_LOG_RETENTION_DAYS`, `embry0/services/job_log_retention.py`) blanks the code-bearing columns (`output_tail`, `failing_tests`, `report`) of an ended job's runs when it redacts the job's events. The sweep's part comes with the engine, the first writer of a row (14.2).

## 11. Surfaces

**Job page.** The Verification tab gains "Verification runs". For each run it shows:

- the sha, backend, round, outcome and duration;
- a link to the GitHub run or to the run's log;
- the failing tests and the output tail.

An operate-tier session also gets "Run again on the current head".

**Pull request body.** A "Verification run" block, for example:

```
Verification run (ci/gate): passed on abc1234 after 1 fix round, 31 min. <link>
```

For a red run, the block also gives the failing test names.

**Commit status.** When `status_context` is set:

- `pending` at dispatch or start;
- `success`, `failure` or `error` at the end, with `target_url` set to the GitHub run or the job page. `failed` and `timed_out` post `failure`; `error`, `superseded` and `cancelled` post `error`. On GitLab, whose commit statuses have no `error` or `failure`, both post `failed`.
- Every end embry0 records posts, a run's that ran nothing included: a start its backend refused, one that never reached its backend (embry0's own failure, a cancel), and a run recorded with no verdict. A run given back to its branch keeps its `pending`. The exception is an end recorded for a run whose kept request this release cannot read: 9.5's run nothing can wait on, and a stopping run ended past its deadline (14.2a). Nothing is posted for it. Its status context is still readable on the row, but a post needs the validated request (its forge, repository and section), and there is no post path without one. The head keeps the run's last state under its context until a newer run of the head posts there: on a required check that `pending` blocks a merge as the end's `error` would, embry0's own gate reads the end, and a run again posts over it. The owed pass notes such a run once and then skips it.
- Only a head's newest run under a context posts: an older run's end (a stop that gave up late, a retry's first try) is kept on its row and never shown over a newer run's state under the same context. A run whose section names another context (the section changed, or a run again read a new one) leaves the old context to the older run, whose owed end is still posted there, within the owed-post bound (six tries, a day). A run queued with its request not written yet (just inserted) counts as the newest under every context; once it ends without one (its request's write failed) it counts under none, and one whose start never wrote it is ended past its deadline (the reconcile for a job that ended, the merge sweep for an open ask's run). A post reads its run's row under a lock of the head's (repository, head and context) and posts the state the row records then, so the posts of all the head's runs made at once land in order, and the last one the forge holds under a context is its newest run's latest.
- Each state is posted once: `status_posted` holds the last one the forge took, so a waiter that re-attaches posts only what it still owes, an end a restart came before included. The latest attempt, taken or refused, is `report.status_post`. A post that cannot be recorded never fails the run.
- An end whose post failed (a 5xx, a timeout, a rate limit) is posted again by the reconcile, for a head's newest run under its context that ended within a day: ten minutes after its last try, doubled per try, at most six tries. The waits are 10, 20, 40, 80 and 160 minutes, so the last try is made about 5 hours 10 minutes after the first. A post the forge refused is not made again.
- Each try is counted on the row before it is made, from the row read again under the head's lock when its turn in the pass comes, and stamped with its own time; a run whose end was posted meanwhile owes none, and a try that cannot be counted is not made, so the six-try bound holds when the database cannot record a post. The posts go on in a pass of their own in the background, one pass at a time, so a forge that answers slowly (its client's retries take minutes on a 5xx) never holds the reconcile's stops.
- A refused post is a 401, 403 or 404 without a rate-limit signal; GitHub's rate-limited 403 is a failed post, made again. GitLab's answer to a state posted again has not been checked against a live GitLab.
- Only the pull request embry0 opens carries the "Verification run" block. A pull request the job had before (a follow-up's) keeps its body, and shows the run through the commit status on its head.

**API:**

- `GET /api/v1/jobs/{id}/verification-runs` and `GET /api/v1/verification-runs/{id}` (read);
- `POST /api/v1/jobs/{id}/verification-runs` and `POST /api/v1/verification-runs/{id}/cancel` (operate);
- `GET /api/v1/repos/{owner}/{repo}/-/verification-runs/readiness` (read);
- `DELETE …/-/verification-runs/cache` (admin).

A key with a repository allowlist reads only its repositories' runs, as for every job read.

**MCP:** `verification_runs_list` and `verification_run_rerun` (the latter with `confirm=true`).

**Readiness**, shown on the repository's setup checklist:

| Backend | What it checks |
|---|---|
| `github_workflow` | The credential resolves. The verify repository is private (its `visibility` private, not internal), has the same owner and is not the target (by GitHub id), is not a repository embry0 runs jobs on, and, once a GitHub id is kept for its slug, is read by that id; `start` makes the same check before every dispatch, keeps the id of the first repository under the slug that passes (for every verify credential, migration 175), and dispatches by it. Readiness records nothing. The workflow exists and is active on `workflow_ref`, with `workflow_dispatch` and the inputs of 7.2. Its `run-name` holds `inputs.run_id`. |
| `local_runner` | The daemon passes the health probe. The image id exists on it. The egress self-test passes. |
| both | The forge credential can post a status, when `status_context` is set: the outcome of the latest post, since a post is the only way to know (6). |

How it answers (`embry0/workflows/verification_runs/readiness.py`): `{"repo", "enabled", "backend", "ready", "checks", "credential"}`, each check `{"name", "ok", "detail", "reason"}`, where `reason` is the error a run would end in while the check fails.

- The checks go in order, each only once the ones before it hold: `configuration` (section 5's rules at read time), then `credential` for `github_workflow`, then the backend's own. A process that runs no such backend answers one `backend` check with `backend_down`.
- They are made whether or not the section has a command, so a repository can be made ready before its command turns its runs on. `enabled` says whether it has one; `ready` is `enabled` with every check holding.
- The verify credential is shown as every credential resolution is (`embry0.services.credentials.shown`). A repository nobody registered, or one the caller's key does not cover, answers 404.

**Job events:** a progress line at dispatch, at start, on the outcome, and for each fix round.

## 12. Metrics and alerts

**Metrics.** Every label is an enum.

| Metric | Type | Labels |
|---|---|---|
| `embry0_verification_runs_total` | counter | `backend`, `outcome`. Seeded 0 for every pair when the process starts (the counter first-increment trap) |
| `embry0_verification_run_seconds` | histogram | `backend`, `outcome`. Buckets from 1 minute to 6 hours |
| `embry0_verification_queue_seconds` | histogram | `backend` |
| `embry0_verification_backend_errors_total` | counter | `backend`, `reason`. Seeded |
| `embry0_verification_status_posts_total` | counter | `forge`, `result` (`posted`, `refused`, `failed`): the commit statuses posted (6, 11). Seeded |
| `embry0_verification_runs_active` | state gauge | `backend`, `state` (`queued`, `running`) |
| `embry0_verification_runs_overdue` | state gauge | `backend`. Active runs past `deadline_at` plus 15 minutes |
| `embry0_verification_backend_in_use` | state gauge | `backend`. 1 when any repository's effective section uses it |
| `embry0_verification_backend_up` | gauge | `backend`. 1 when this process runs the backend (14.2), and, once a backend's pull request adds one, its last health probe passed (8.1), or a GitHub API reachability probe (14.3: `GET /rate_limit` with no token, which no rate limit counts, any answer but a 5xx within 10 seconds, in the background at most once a minute, and only while a repository uses the backend: the gauge reads the last answer, never waits on it within the snapshot's deadline) |
| `embry0_verification_egress_selftest_ok` | gauge | none. The local runner's (14.4): 1 passed, 0 a container reached a blocked target, -1 neither (no verify daemon, no answer from it, no image to test with, nothing to test, or a test that did not end) |
| `embry0_verification_backend_paused` | gauge | `backend`. 1 after a failed sweep. The local runner's (14.4) |

State gauges come from Postgres, through the loop snapshot. The snapshot's existing staleness alert covers a gauge that stops being refreshed.

**Alerts,** in `infra/prometheus/verification-runs.rules.yml`, each with a promtool test in `verification-runs.rules.test.yml`:

| Alert | Expression, in words | Why |
|---|---|---|
| `Embry0VerificationRunOverdue` | `runs_overdue > 0` for 10 minutes | The dead-man: a run past its own deadline means the waiter or the backend never answered. |
| `Embry0VerificationBackendDown` | `backend_up == 0 and on(backend) backend_in_use == 1`, for 15 minutes | Both sides carry the `backend` label, which a test pins (the `and on()` trap of #371). |
| `Embry0VerificationEgressOpen` (critical) | `egress_selftest_ok == 0` | A blocked target answered. A self-test that says nothing is `Embry0VerificationBackendDown`'s. With the local runner (14.4). |
| `Embry0VerificationRunsErroring` | `increase(runs_total{outcome="error"}[6h]) >= 3`, per backend | |
| `Embry0VerificationRunsTimingOut` | `increase(runs_total{outcome="timed_out"}[6h]) >= 2`, per backend | |
| `Embry0VerificationSweepFailed` | `backend_paused == 1` | With the local runner (14.4). |

Each rule's test shows it firing, including from a series created at 0 when the process started. Each rule is also shown capable of firing with only its threshold relaxed to always-true (the guardrails' two ways to be dead).

## 13. Testing

Every new test is shown failing on the tree before its change, with its own assertion message, run from a clean archive of that tree.

- **Settings.**
  - The section refuses: a command over 2000 characters, a bad `status_context`, a non-branch `workflow_ref`, a `runner_image` that is not an id, and `runner_cpus` above `runner_cpus_max` in the combined values.
  - At read time, a `workflow_repository` equal to the repository, or of another owner, is refused.
- **Credentials.** A `verify` binding resolves at repo and owner scope only. Nothing falls back to host, global or env.
- **Dispatch.**
  - The body holds the eight inputs and no registry value.
  - A response with `workflow_run_id` is adopted directly.
  - A 204 falls back to `display_title`: a decoy run without the id is never adopted, and two runs with the id are `error`.
- **The waiter.**
  - Backoff and ETags are used, and a 304 costs nothing.
  - A webhook wakes the waiter, but its payload's conclusion is ignored.
  - Deadline: past it, the run is cancelled, then force-cancelled, and recorded `timed_out`.
  - A newer run supersedes an older one, and the unique index refuses a second active run for a branch.
- **Results.** Each of these is `error`: a mismatched `run_id` or `sha`; a disagreeing conclusion; an oversized or traversing archive; a missing artifact.
- **The CI receiver.** A failing `workflow_run` of a verify repository opens no `ci` case.
- **The graph.**
  - A failed run sends the developer a fix round, with guidance that is scrubbed and capped.
  - The cap leads to each of the three `on_unmet` actions, including `review` with no review step ahead, which pauses.
  - An `error` takes no fix round.
  - A covered item is not sent back to the developer. On the tree before the change, the done-when check sends it back: that is the bug this fixes.
  - Resume re-attaches to an active run and reuses a finished one.
- **Production passes the service in.** The app's wiring hands the verification-run service to the graph and to merge approvals. The #369 class: it constructs fine without it.
- **Merge approvals.**
  - An active run is pending, a failed run is red, and a passed run is green.
  - A status with the same context is not counted twice.
  - The CI wait extends to the run's deadline.
  - `decide` refuses while the run is not green.
- **The local runner,** against a fake daemon:
  - the create payload: no extra environment, no proxy network, the same-path mount, the image by id, the labels;
  - the sweep removes each kind of leftover and refuses to pass when one survives;
  - the exit code is taken from container state, never from output.

  Against a real rootless daemon, `provision-verify-daemon.sh --check` (8.8), not the test suite: masks, devices and egress need root on the host for their controls.
- **Egress self-test.** With an empty blocked list it fails. A blocked target that answers fails it. The provisioning `--check` shows each probe's positive control succeeding.
- **Alerts.** promtool tests for every rule, each shown firing.
- **The example workflow.** `actionlint` passes on `docs/examples/verify-workflow.yml`, and a test pins that its `run` job has `permissions: {}` and references no `secrets.` expression.

## 14. Delivery

The spec ships on this branch with its implementation; it gets no pull request of its own. Five pull requests, in order. Each is reviewed and merged before the next starts.

1. **Foundation.** Every repository is off, and nothing runs.
   - The section (`embry0/settings/sections/verification_runs.py`), with `docs/configuration.md`'s generated reference and the example document.
   - The credential role: the binding rules, `resolve_verify`, the dry run, `effective.verify`, the bindings drawer and the MCP tools' descriptions (section 6).
   - One migration, 165: the role in the bindings' check, and the `verification_runs` table.
   - The backend interface and a fake backend (`embry0/workflows/verification_runs/backend.py`, `fake.py`): what a backend is asked (start, find, poll, cancel, readiness), the closed vocabulary it answers in, the run id, and the contract every backend keeps. `app.state.verification_backends` holds the backends a process runs: none in this release.
     - A request names the repository's `forge`, which the local runner fetches from.
     - A handle's external id is None until the run is found: `start` may answer one without it (a 204), and `find` finds a run on at least embry0's run id, answering `run_ambiguous` for two. `poll` takes a found handle.
     - `cancel` answers whether it stopped any run. Given an unfound handle it finds the run first, and stops every run carrying the id when more than one does: run ids are embry0's own. False promises nothing, since a dispatched run may not be found yet, so the engine repeats find-then-cancel until the run's deadline, and records the row only then.
     - An output tail is answered as its end, at most the request's `output_tail_kib`, cut by bytes on a character boundary (`trim_tail`); an observation refuses one over 512 KiB, the column's cap. A backend decodes a run's output with `errors="replace"`: `trim_tail` raises on a lone surrogate, which `surrogateescape` would leave.
   - The read-time rules of section 5 (`config.py`) and the readiness endpoint (`readiness.py`, `GET …/-/verification-runs/readiness`), with the checks that need no backend.
   - The glossary entry, the role in `docs/credentials.md`, the route in `docs/api.md`, and a line in `CHANGELOG.md`; each later pull request extends that line.
2. **The engine**, in two pull requests so each can be reviewed whole. All exercised with the fake backend.
   - **2a, the engine.** The node and its routing, the developer contract, fix rounds, `checked_by` with triage's guide and `covers`, `on_unmet`, job events, the metrics and alerts the engine feeds (section 12 but the local runner's), the section in `job_settings.JOB_SECTIONS` (D13), the table's storage repository, the retention sweep's part (10), the paragraph in `docs/architecture.md`, and section 17's engine items.
   - **2b, what the run shows outside the job.** Merge approvals (9.5, the sweep's run for a head with no run included), the pull request body block and commit statuses (11), and the readiness check of the latest status post (11).
3. **`github_workflow`.** Dispatch, correlation, the waiter, the result reader, the webhook wake-up and the CI-receiver exclusion, the backend's readiness checks (11), `CredentialHealth` quarantining a verify credential on 401, section 17's `github_workflow` items, `docs/verification-runs.md` and the example workflow.
4. **`local_runner`.** The shared `git_mirror`, the runner, the sweep, the health probe and egress self-test with the backend's readiness checks, `provision-verify-daemon.sh`, the compose overlay, and provisioning §11. Proved against a fake daemon and recorded API shapes only: before the first repository turns it on, `provision-verify-daemon.sh --check` passes on the real one, and one real run, one that fails, one that times out and one that leaves containers behind are read end to end.
5. **The dashboard.** The Verification tab's runs, re-run, readiness on the setup checklist, the verify credential on the repository's Accounts section, and the MCP tools.

`docs/configuration.md` gets the section through the generated settings reference (14.1). `docs/architecture.md` gets one paragraph (14.2).

## 15. Glossary entry

**Verification run.** embry0 running one configured command on the head a job pushed, outside the job's sandbox:

- in a workflow of a separate private verify repository (`github_workflow`), or in a container on a dedicated rootless daemon (`local_runner`);
- configured by the `verification_runs` section.

Its outcome:

- is exit 0 or not; codes listed as "could not judge", a timeout and an unreadable result are told apart;
- meets the done-when items marked `checked_by: verification_run`;
- sends a failure back as a fix round, up to `fix_rounds`, before `done_when.on_unmet` decides;
- is something merge approvals wait for.

It is not the verification gate: the gate compares base with head inside the sandbox after review. (2026-12)

## 16. Out of scope

- Gate test targets on these backends (base and head compared outside the sandbox).
- A GitHub App credential kind in embry0's registry, for embry0's own side.
- More than one local daemon per deployment (per-organization trust domains), and an egress allowlist proxy.
- GitLab pipelines and other forges' CI as backends.
- Sharding a long command across several runners.

## 17. Recorded for later pull requests

Found in review of 14.1, and left to the pull request that owns each.

**The engine (14.2).** Each item below is done in 14.2a, as its line says.

- **A deployment-wide command is not an error fleet-wide.** Done: `configuration_refusal` checks the backend's own key before the forge, so a GitHub-workflow section with no `workflow_repository` is `not_configured` on any forge; the developer routes to the node only while it is not, and the node writes no row for it and says so once. A command in the deployment's document reaches every repository, and one without `workflow_repository` (or `runner_image`) is `not_configured`. The engine treats that as verification off for the repository: no run row's retries, no `on_unmet`, the route goes on as if the section had no command, and the job events say once why. Every other `error` keeps D10.
- **Cancel before the cascade.** A job's runs go with it (`ON DELETE CASCADE`), so the job delete cancels each active run at its backend first, else a workflow run or a container outlives the row that would have found it. Done as it applies: no code path deletes a job's row (an issue's delete is soft, and cancels its jobs through `IssueExecutor.cancel_job`), and a test pins that none does. A job's cancel stops its active runs in the background and records them `cancelled`, and a reconcile every 10 minutes does the same for an active run whose job ended with nobody waiting on it (a restart between the two).
- **A rename and the one-active-run index.** The unique index keys on the slug stored, so during a rename (`REPO_RENAMES`) a run under the old slug and one under the new are both active. The engine writes the current slug (`normalize_repo_slug`) and supersedes an active run under any of `repo_slug_variants`. Done.

- **Scrub, then trim.** Redaction can lengthen a text (a short token becomes `***REDACTED***`), so the engine scrubs a backend's tail and only then trims it to `output_tail_kib`; trimmed first, a scrubbed tail can pass the column's cap. Done.
- **Stopping a run.** Done in 14.2a with migration 171. A run asked to stop (a queue timeout, its deadline, a newer run of its branch, its job's cancel) is `stopping`, with the end it will record in `report.stopping`; a stop repeats find-then-cancel until find sees it ended or its deadline passes, then records that end. A stopping run is no longer the branch's active run, so a newer run starts at once and the old one's stop goes on in the background, never holding the new run's job; it has not ended, so the reconcile resumes its stop after a restart (at most 4 at once, never a run this process is stopping already) and the overdue gauge counts it. A stopping row whose kept request this release cannot read cannot have its stop go on: the reconcile ends it past its deadline with the end in `report.stopping`, by a write that only a row still stopping takes, and posts nothing. The run's own waiter waits for its stop (a queue timeout, the deadline), so its job's next attempt never starts a second run over a live one; after a restart the attempt that finds its own run stopping waits for that stop the same way. A backend that answered no poll at all is `backend_down`, not `queue_timeout`, and is never waited on: it answers no stop either, and waiting would hold the job to the run's deadline. A start the backend refuses, or that raises, ran nothing: the runs it asked to stop are active again, and a waiter whose run is stopping for a newer run still being started goes on waiting until that run is dispatched or given back. A start is in flight while this process asks for it, from its supersede until the backend answers; one a restart interrupted is not, so the reconcile stops the runs it superseded. While it is in flight, a waiter whose own end or own stop loses to that supersede waits on, so a refusal never gives back a run nobody waits on: it records its run's own end, which the next poll answers again, or stops it after all; the reconcile leaves such a run alone; and a refusal gives back each run whose branch no other run took meanwhile and whose deadline has not passed, and stops the others: past its deadline the waiter has returned, so a run given back would be live with nobody waiting on it. A start that fails inside embry0 before its backend is asked (its database refuses to record it) ran nothing either: it gives back the runs it superseded the same way, its own row, if written, ending `error` (`engine_error`) even when it superseded none, and stops them at once if that cannot be written. A failed start also looks up every run still stopping because it superseded it, so a failure inside the supersede loses none. It finds them by who asked them to stop, recorded in the stopping write itself (`report.stopping.by`), never by the `superseded_by` the supersede notes first: that note outlives a stopping write that lost to another writer (a job's cancel, the run's own queue timeout), and a start that ran nothing gives back only the runs it stopped. The same key says whether a run waits on a start in flight. A waiter that gives up on a start in flight at its deadline marks its run first (abandoned), and a refusal never gives back a marked run: it stops it. If the give-back lands first, the waiter finds its run active again and stops it, past its deadline. A start cancelled while it asks for its run (its job's cancel, a shutdown) gives back the runs it superseded if its backend was never asked, as after a failure, its own row ending `cancelled` even when it superseded none, and stops them if its backend may have taken the start; that runs in the background, the start counting as in flight until it is done, and the cancel goes on. A refused start's own row ends whether it is active or stopping for a still newer start, so a refusal of that newer one never gives it back. Two give-backs at once lock the rows they write in one order, by id, before they write any. A known cost, accepted: when a newer run B superseded a run A and a newer run C superseded B while B's start was in flight, and both starts are refused with B's refusal landing first, C still holds the branch, so A cannot be given back and is stopped; its job reads `superseded` and spends a retry, though neither B nor C ran. A give-back does not follow that chain of supersedes: the retry is rare and bounded, and following the chain would add locking to the give-back. A job's cancel marks its stopping runs abandoned, as a waiter that gives up does, before it asks for its active runs' stops and again after, so a later refusal stops them instead of giving them back, a supersede that landed between the two included; the mark locks them in id order too. And a give-back never makes a run of a job this process was asked to cancel live again: the job is noted when its cancel is asked for, before any of the cancel's reads or writes, and such a run is stopped instead, whatever the marks and the cancel's own stopping writes have reached when the refusal lands. The note holds every job whose cancel was asked for, whether or not the cancel's status write lands (a lost compare-and-set, a write error that is only logged, or the issue-closed path putting the job back to waiting when the cancel raises). Such a job that goes on later may have a run stopped where it would have been given back: the run reads `superseded` and the job spends a retry, but no run is left live with nobody waiting. The note is never cleared: job ids are never reused, it costs about 100 bytes per cancel, and a restart empties it. If pruning is ever wanted, it belongs where such a job resumes, not where its cancel task ends. After a restart, an attempt replayed (through a run or a recorded no-verdict) that finds its own run stopping waits for that stop alone, never behind the reconcile's slots, so at most to its own run's deadline.
- **Cancel until the deadline, whatever `cancel` answers.** `find` is strict (on `github_workflow`, the workflow, ref, event and actor), but `cancel` given an unfound handle stops every run carrying the id, a copy someone else dispatched included. So neither answer ends the engine's find-then-cancel loop for a superseded or cancelled run: False is no proof that nothing runs, and True may have stopped only a copy. The loop ends when `find` sees the run itself ended, or at the run's deadline, and the row is recorded then (14.1). Done: `VerificationRunEngine.stop`.

**`github_workflow` (14.3).** Each item below is done in 14.3.

- **`find` checks more than the run id**: the run's workflow path and `head_branch` (the `workflow_ref`), its event (`workflow_dispatch`) and its actor (the verify credential's login), so a run someone else dispatched with a copied run name is never adopted. `result.json` carries the command's digest too, and a result whose digest is not the run's is `result_mismatch`.

- **Readiness refuses a verify repository that embry0 itself maintains**: one registered in `repos`, whose jobs would run and push there.
- **Repositories are compared by GitHub id, not slug**, for the same owner and not-the-target rules: a slug can be renamed or transferred to the same name; the id cannot.
- **Discovery leaves verify-only credentials out.** Repository discovery fans out across every forge token, so a token bound only with role `verify` offers its verify repository to be registered as a job target.
- **Binding a verify token on the verify repository itself** (`PUT /repos/{verify}/-/credentials`) registers that repository, as any repository binding does. The binding path refuses it for a repository some layer names as `workflow_repository`.
- **A delivery never registers a verify repository** (found building 14.3). The verify workflow's own `workflow_run` deliveries come from the verify repository, so under an organization with `auto_register` the receiver's organization gate would register it as a job's repository, and readiness would then refuse every run. The gate skips a repository some layer names as `workflow_repository`, as the binding path does.

Found in review of 14.3, and done in it:

- **Check the verify repository before every dispatch.** `start` makes readiness's check of the verify repository each time, uncached, and dispatches nothing when it fails or cannot be made.
- **The `ci` exclusion by run id** is the run's own verify repository's only (7.3).
- **A registry that cannot be read** (`CredentialUnavailableError`) ends a run only before its dispatch. On a live run, `find`, `poll` and `cancel` raise, so the engine reads again at its next poll and a stop tries again, rather than taking the run for ended.
- **An end is kept without its output, but the newest.** The backend keeps each run's end for the process's life, so it keeps the exit code or reason only, but for the newest eight ends (`FULL_ENDS_KEPT`), kept whole: the engine reads an end again when its first record did not land (a database error, then the same attempt; a refused newer start giving the run back), and records the output from that read.
- **The stop at the deadline reaches the force-cancel** (7.6, `STOP_GRACE`), at most three minutes past the deadline whatever the poll setting (round 2's review: the grace first grew with `poll_seconds_min`).
- **The command's surrounding whitespace** is dropped before the dispatch and the digest, and a last line ending in a backslash is refused (7.2).
- **The waiter never sleeps past the run's deadline** (or its queue's), so a long `poll_seconds_max` does not notice the deadline late.
- **The reachability probe** for `embry0_verification_backend_up` (section 12), run in the background: the metrics snapshot reads its last answer within its own deadline.
- **The verify repository is private, not internal** (section 11).
- **The verify repository is kept by its GitHub id** (round 3's review): the first check before a dispatch that passes keeps the id for the slug, for every verify credential (`verification_verify_repositories`, migration 175); from then on every read and dispatch goes to GitHub's `/repositories/{id}` routes, so the repository checked is the one dispatched to, and a repository that later takes the name is never either. Readiness reads by the kept id and records nothing. A verify repository replaced on purpose takes another name.
- **A renamed verify repository runs nothing until the setting names it** (round 4's review): the check refuses when the kept repository's current name is not `workflow_repository`, so the name every other part of embry0 knows it by follows; the receiver's `ci` exclusion and organization gate also know a verify repository by its kept id, for the names the settings give now, under any of their `REPO_RENAMES` spellings, only (an id kept for a name no layer gives is an ordinary repository's again). Registering a verify repository is refused, as binding on it is: the registry and the QA-config store refuse it themselves (`POST /repos` and every QA-config write, which registers its repository), an organization's `register`, `onboard` and `watch` actions are refused on it (`hook` and `deactivate` run), and the needs list proposes none of them (nor what only serves a job's repository), only deactivating an active registration of one. A layer's `workflow_repository` names a verify repository only when it is of the layer's own owner (the deployment's document names any), and a key with a repository allowlist sets it only to a repository its allowlist covers (the 403 of a deployment-wide write otherwise), so no key names a repository it does not cover. embry0 never removes a kept id (a database delete and a restart of every process does).
- **A verify repository's old bindings** are cleared with `PUT /repos/{verify}/-/credentials` and an empty list, which registers nothing; any other list is refused.

**The dashboard (14.5).**

- **The done-when editor keeps the marker.** Done in 14.2a. The job page edits a list as lines (`done — shown by`), and an edit used to drop every `checked_by`, so a person who saved the list silently took every item back from the verification run. The page now shows the marker on each item it marks ("checked by the verification run"), and the editor writes it as a line ending in `[verification run]`, in any case. A person keeps that mark, removes it to take the item back (covers never mark it again, 9.3), or types it to hand an item over, and a save sends it (`PUT /jobs/{id}/done-when` takes it). An ending of the item's own that a save could misread (the mark's words, or a dash after a space at the end of the condition or of the way shown) and a condition that starts like a list bullet are written with a backslash before them and read back as themselves, so an untouched item saves as it was and a second save changes nothing. Only a dash typed right before a typed mark goes with it. How a line splits into a condition and its way shown is unchanged (#864).

**Smaller.**

- `credential.bound` audit rows name the credential ids, not the role each was bound with. Recording the role says when a token became a `verify` one.
- **A network namespace for the verify account** (8.3): a routed link of its own instead of the host's namespace. It would end the account's hold on the host's ports and hide the host's abstract sockets, and the egress rules would go by interface instead of by owner.
