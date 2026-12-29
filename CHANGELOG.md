# Changelog

All notable changes to embry0 are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the version
numbers follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html) as
[docs/releasing.md](docs/releasing.md) applies it to embry0.

## [Unreleased]

Until `v0.1.0` is tagged, everything on `main` is part of 0.1.0.

### Changed

- **A watcher case is keyed on its finding's own log line, or says that it is
  not known** (#975). The analysis names the line on a `LOG_LINE:` contract
  line, and embry0 looks it up in the window and in the job's own log queries.
  A line the ticket rules out no longer becomes the case's signature, and
  neither does the window's loudest line when nothing else fits: such a case
  has no signature, and its count is what analyses report. `signature_source`
  gains `named`, a line that was found in neither (migration 185). A watcher
  case opened before the source was recorded reads as `fallback`. Cases already
  open are not rewritten;
  [self-watching](docs/self-watching.md#which-log-line-a-case-is-about) says
  how to mark one keyed on the wrong line.
- **The watcher accepts by itself only what a code change can fix** (#957).
  Each analysis labels its finding `code`, `configuration`, `access` or
  `external` (`fixability` on the case), and auto-accept takes `code` alone.
  The others reach a person with the action needed, on the draft ticket, the
  notification, the proposal and the dashboard. A draft with no label, which
  is every draft filed before this release, is not auto-accepted either;
  accepting it by hand is unchanged. A later analysis of the same finding
  can take the `code` label away, never give it.
- **One rule for who may answer, for every caller** (question cards step 3b).
  The dashboard, an API key, the chat relay, a forge comment and Telegram are
  all judged on the person behind them:
  - an agent's question, a pause, or stopping the job: the person who started
    the job, an owner of its repository, or an admin. A job whose starter
    embry0 cannot name (the watcher's, the scout's, a key's, or one a forge
    login or an address nobody has started) is also any person's of the job's
    organization, one who owns a repository of it (by its `owners` preference
    or an area's owners), while the organization sends such cards to a group
    (`question_cards.group`, for the deployment or the organization);
  - a merge approval: the repository's named approvers
    (`question_cards.merge_approvers`, new) when it names any, else an owner;
    an admin, and the person its decision was handed to, either way.

  Each answer writes an audit row with how it came (`via`): `job.question.answered`,
  `job.question.skipped`, `job.pause.answered`, `merge.acknowledged`.

### Added

- **Verification runs on a daemon of your own** (`local_runner`): a
  repository's command runs in a container on a dedicated rootless Docker
  daemon of the embry0 host, with that daemon's socket and no credential. Off
  until an operator sets such a daemon up, names its socket and an image to
  check it with (`local_probe_image`), and a repository's section names a
  `runner_image`. New: `DELETE /api/v1/repos/{repo}/-/verification-runs/cache`,
  the alerts `Embry0VerificationEgressOpen` and
  `Embry0VerificationSweepFailed`, and the variables
  `VERIFY_RUNNER_DOCKER_HOST`, `VERIFY_RUNNER_WORK_PATH` and
  `VERIFICATION_DATA_PATH`, where embry0 also keeps a copy of that image (2 GiB
  at most) to put back when a run removes it. The egress self-test is made
  before the command and again after it: a verdict needs both.
- **A Docker daemon for verification runs** (optional):
  `infra/rootless/provision-verify-daemon.sh` sets up a rootless daemon of an
  account of its own, with egress rules, masks, ceilings and a fixed-size
  filesystem set by root, starts it again from nothing every day, and loads a
  runner image again within a minute when a run removed it. `--check`
  tests each control, `--add-image` keeps a runner image, `--reset`,
  `--refresh-addresses` and `--remove` do what they say, and
  `VERIFY_RESERVED_PORTS` keeps ports for the host's services where its
  systemd can (`+BPF_FRAMEWORK`; refused elsewhere). A port a run publishes
  is reached from the run alone and does not listen on the host. It needs
  Docker 29.10.0 or later. `infra/docker-compose.verify.yml` gives the
  orchestrator its socket
  ([provisioning §11](docs/ops/provisioning.md#11-a-verification-runner-daemon)).
- `POST /api/v1/jobs/{job_id}/inputs/{input_id}/skip`: skip an agent's question
  that is still pending, under the same rule as an answer.
- `POST /api/v1/merge-approvals/{approval_id}/acknowledge`: say that you saw a
  pending merge approval. It decides nothing, and spares the next reminder of
  every live ask about it.
- `question_cards.merge_approvers`, a repository setting naming the people who
  decide its merge approvals, by person id or email.

### Upgrade notes

The rule takes answers away from some callers who have them today:

- **Signed-in users who are not the job's starter, an owner of its repository
  or an admin** can no longer answer its agent questions or pauses on the
  dashboard (403, saying why). Before, any operator could.
- **Merge approvals** on the dashboard were an admin's or the hand-off's
  person's. Now an owner of the repository decides them too, and where the
  repository names approvers, only those approvers (and an admin, and the
  hand-off's person) do: an admin who is not one of them keeps deciding.
- **Telegram replies answer nothing.** Nothing ties a Telegram sender to a
  person, so a reply to a question message is refused and logged
  (`telegram_reply_refused`); answer on the dashboard, in a chat or a forge
  comment instead.
- **A forge comment's `/answer` or `/skip`** is applied only for the person
  holding the commenter's login, by the same rule. Others are refused and
  logged (`inbound_directive_refused`), as an untrusted author is; no reply is
  posted.
- **A key with no user can no longer answer** a question, a pause or a merge,
  by any route: it is no person. That holds for an operate-scope key, and for
  a merge-scope key, which loses `POST /jobs/{id}/inputs/{id}/answer` and
  `POST /issues/{id}/inputs/{id}/answer` (the relay's merge key keeps deciding
  merges through its own form). Bind the key to a user (it then acts as that
  user's person), or use an admin-scope key. The master key and admin-scope
  keys count as an admin.
- **Only the relay's own credential names another person** on the routes that
  take a `person` (`/asks/answer`, `/asks/jobs/…`): the master key, or a
  propose-scope or admin-scope key with no user; and on the merge route's relay
  form (`decided_by`), the master key or a merge-scope or admin-scope key with
  no user. A signed-in user, an admin included, and every key bound to a user,
  of any scope, answer and decide only as themselves; a key with no user of
  another scope answers nothing there.
- **The same holds for every route whose body names who acted**: an offer's
  answer (`by` on `/proposals/{id}/accept|decline|snooze`, which also starts a
  lead's job as that person), a finding's accept and close (`accepted_by`,
  `closed_by` on `/cases/{id}/…`), and a knowledge map's marks and sends (`by`,
  also the sends' jobs' dispatcher and the per-author dispatch limit's actor).
  Only the master key, or a propose-, merge- or admin-scope key with no user, is
  taken at its word, and it must name someone where `by` was required. **A key
  that names people there loses that**: a key bound to a user, of any scope, an
  admin-scope one included, is recorded as that user, and an operate-scope key
  with no user as itself (`key:<name>`), whatever it names. A script or chat
  that names the person it acts for uses a key with no user of one of those
  scopes. `by` is optional for everyone else, and a name may no longer take the
  form `user:<id>`, which embry0 records a user without a verified address
  under.
- **A user without a verified address** is matched by the people an admin
  linked to them: hand-offs to that person are listed for them
  (`GET /handoffs?for=me`, `GET /decisions?for=me`) and theirs to return, and
  the jobs they start, recorded as `user:<id>`, tell that person
  (`started_by` of `agent.question`, `job.paused` and `job.<status>`), read
  when each event is sent, so linking a person reaches jobs already started.
  Their sessions are rate-limited each on its own.
- **The chat relay** still names the person it verified; that person is judged
  by the rule, so its job routes now also let a repository's owners answer.
  They no longer need the person to have a sign-in: a person with no sign-in
  who started a job, or owns its repository, can answer it through the relay.
- **Sending a finished job's decision to someone** (Send to, on the dashboard
  or in a chat) is open only to whoever may decide its merge, since the person
  it is handed to then decides that merge.
- **Running a merge ask's verification again**
  (`POST /merge-approvals/{id}/verification-run`) moves from an admin or the
  hand-off's person to the merge rule, so owners and named approvers gain it.
- **A Hold** (`POST /merge-approvals/{id}/acknowledge`) spares the next
  reminder of every live ask about that merge, each recipient's, not only the
  acknowledger's: an ask is reminded at most once, so none of them is
  reminded.
- A forge `/skip` now skips only a question still pending; one answered first
  is left as it is.
- **Cancel follows the job rule.** Operators lose Cancel on others' jobs:
  `POST /jobs/{id}/cancel` (the dashboard's Cancel, MCP `job_cancel`),
  deleting an issue with active jobs, and closing or cancelling an issue with
  active jobs are each allowed only when every job they stop is the caller's
  to stop (its starter, an owner of its repository or an admin).
- **A job whose issue is closed takes no answer** while it may still go on:
  an answer or skip from any path is refused (409, saying to stop the job or
  start again), where it used to be taken and then end the job.
- **A forge close follows the rule.** When GitHub or GitLab closes an issue, a
  waiting or paused job of it ends only if the account that closed the issue
  may stop that job by the rule (its starter, an owner or an admin). A close by
  any other account leaves the job waiting, logs `issue_close_wait_kept` and
  sends the `job.close_kept` event; the job's own people stop it. Closing an
  issue through embry0 ends its waits itself, by the same rule.
- **The group for jobs with no named starter is `question_cards.group`**, for
  the deployment or the job's organization, no longer `asks.unowned_group`
  (which still routes asks about decisions nobody owns). Only a person of the
  job's organization counts as one of the group: one who owns a repository of
  it, by its `owners` preference or an area's owners. A person who owns
  nothing there, and a signed-in user with no person, do not.
  A job started by a forge login or an address no person or user has counts
  as one with no named starter.
- **Hand-offs** are matched to people by address the same way as everything
  else (ASCII only).
- **A sign-in is matched to an existing user by its address only when the
  address is verified.** A sign-in whose subject embry0 has not seen takes over
  the user with its address only when the identity provider marks the address
  verified and the user's own address was verified too; otherwise it becomes a
  user of its own, with no address while another user holds it, or a person
  who is not theirs. A verified sign-in takes its address from a user that
  holds it unverified, which keeps its keys and subject with no address. A
  provider that never sends `email_verified` therefore no longer re-links a
  user whose subject changed.
  An admin re-links one by pointing their person at the new user
  (`PATCH /api/v1/people/{id}` with `{"user_id": "<the new user's id>"}`; the
  new user is listed in `GET /api/v1/people/suggestions`) and disabling the old
  user (`PUT /api/v1/users/{id}/disabled` with `{"disabled": true}`).
- **A person is matched by a verified address only.** A user's address names
  the person with it, or counts as theirs anywhere, only when the identity
  provider verified the address at the user's last sign-in
  (`users.email_verified`, migration 178). A user whose address is not verified
  is a user of its own with no person, unless an admin links one to it
  (`PATCH /api/v1/people/{id}` with `{"user_id": ...}`), and what they do is
  recorded as `user:<id>`, not as that address. `email_verified` counts when
  the ID token's claim is `true` or the string `"true"` in any case.
- **Upgrading (migration 178).** embry0 kept no word on how an existing user's
  address was obtained. A user whose address a person holds who is not linked
  to them is left not verified and signed out: an admin reviews these users
  (`GET /api/v1/users?email_verified=false`) and links each one's person to them
  if it is theirs. Every other existing user is taken as verified until their
  next sign-in, which records what that sign-in's token says. **With a provider
  that never sends `email_verified`, every user loses address matching at
  their next sign-in**, which for anyone using the dashboard comes within
  `SSO_SESSION_MAX_AGE_SECONDS` of the upgrade (12 hours by default): link
  each person to their user (`PATCH /api/v1/people/{id}`) before upgrading or
  right after. `GET /api/v1/people/suggestions` and
  `GET /api/v1/users` show each user's `email_verified`, so the right user can
  be picked where two share an address's history. To have a user's flag read
  again now, an admin signs them out (`POST /api/v1/users/{id}/force-logout`).
- **Sign-ins and addresses.** Each sign-in whose ID token carries no email now
  has a users row of its own (migration 177). A session is matched to its users
  row by its subject, and carries the address embry0 recorded for it only while
  that address is verified. Addresses are compared without case only while
  they are ASCII: one that is not ASCII matches no other.
- **Watcher drafts can now reach the auto-accept bar.** An open watcher case
  counts every recorded log line of its signature, in windows no analysis read
  too (#956). Where `watcher.auto_accept` is on, waiting drafts labelled `code`
  that stood at a count of 1 may be accepted on the first tick after the
  upgrade, up to `auto_accept_max_per_day` a stack. Before upgrading, review
  those drafts and `auto_accept_min_occurrences`, a number of log lines.

## [0.1.0] - not yet tagged

The first public release. Nothing was released before it, so this entry
describes what embry0 does rather than listing changes.

### Added

- **Issue-to-PR pipeline.** A triage agent plans each job, a developer agent
  writes the code and opens the pull request, and a reviewer agent gates it.
  Orchestration runs on LangGraph and the agents on the Claude Agent SDK, with
  grok models available through xAI ([docs/providers.md](docs/providers.md)).
- **QA gate.** Optionally boots the target application's compose stack inside
  Docker-in-Docker and checks its acceptance criteria in a headless browser,
  with Playwright or vibium. Screenshots, console, network and container logs
  are kept as evidence. Each repository's QA config (`qa.yaml` v2) is stored in
  embry0's database ([docs/qa-yaml-reference.md](docs/qa-yaml-reference.md)).
- **Sandboxes and credential proxies.** Every job runs in its own Docker
  container. Forge tokens stay in proxies that each sandbox enrolls with
  separately, and git reaches only the job's repository.
  [SECURITY.md](SECURITY.md) is the threat model, including what it does not
  protect.
- **Triggers.** GitHub and GitLab webhooks, a Linear label, the REST API and
  the dashboard ([docs/webhooks.md](docs/webhooks.md)).
- **Questions to a human.** An agent can pause a job to ask; the answer can come
  from the dashboard, Telegram or a GitHub comment.
- **Dashboard.** A React app with an issue tracker that syncs both ways with
  GitHub, and live agent activity, costs and QA evidence over WebSocket. SSO is
  optional ([docs/sso.md](docs/sso.md)).
- **Budget caps** per job, per day and per month.
- **Credential registry** for forge tokens and LLM accounts
  ([docs/credentials.md](docs/credentials.md)).
- **Log watcher and merge approvals.** The watcher turns faults in a
  deployment's logs into draft issues ([docs/self-watching.md](docs/self-watching.md));
  merge approvals ask a human in a chat before embry0 merges a pull request it
  opened ([docs/merge-approvals.md](docs/merge-approvals.md)).
- **Specialist agents.** Nine read-only built-in agents, each run only when
  a job names its pipeline template, that return one report on a repository:
  kintsugi, gardener, interrogator, why, how, blast-radius, comment-sicko,
  design-auditor and context-auditor
  ([docs/specialist-agents.md](docs/specialist-agents.md)).
- **OpenAI-compatible providers.** Agents can run on OpenAI, OpenRouter,
  Gemini, Groq, DeepSeek or a model server of the operator's own (Ollama,
  vLLM, LM Studio) through embry0's own tool loop over chat completions. Each
  is off until the provider catalogue turns it on
  ([docs/providers.md](docs/providers.md#openai-compatible-providers)).
- **Provider catalogue.** The providers, their models and dated prices are a
  document embry0 ships, and a deployment's overlay of it, changed at runtime
  with a dry run, history and undo; a change may not take out a model that
  something names ([docs/providers.md](docs/providers.md#changing-the-catalogue),
  [ADR 0031](docs/adr/0031-provider-catalogue.md)).
- **Spent account waits.** A job whose LLM account is spent or rate limited
  moves to a ready model of the fallback order, or waits for the reset. The
  settings document's `account_wait` section says whether a job waits or
  fails at once, how long one wait may last, and how long all of a job's
  waits may take together (thirty days by default, then it fails with the
  account's code), per organization and repository
  ([docs/providers.md](docs/providers.md#whether-a-job-waits)).
- **MCP server** (`embry0-mcp`, and `embry0-mcp-http` for the hosted endpoint).
- **Claude Code plugin** ([plugins/embry0](plugins/embry0/README.md)), with this
  repository as its marketplace: it stands up a deployment, connects to its MCP
  server with the URL and key asked in the plugin dialog, and sets it up from the
  chat window ([docs/claude-code.md](docs/claude-code.md)).
- **Code retention.** `JOB_LOG_RETENTION_DAYS` removes the code from ended
  jobs' events after that many days; `AGENT_SESSION_RETENTION_DAYS` deletes
  ended jobs' saved agent sessions (and with them the resume of a pull request
  comment follow-up); `QA_IMAGE_RETENTION_DAYS` removes pre-built QA images and
  per-repo volumes nothing has used for that long. All three are off by
  default, and an admin can preview each first ([SECURITY.md](SECURITY.md#data-retention),
  [ADR 0017](docs/adr/0017-code-retention.md)).
- **Verification runs, the groundwork.** For a check a job's sandbox cannot
  run, such as a gate that needs Docker: the settings document's
  `verification_runs` section, off until a repository has a `command`; the
  `verify` credential role, a forge token bound to a repository or its owner
  and never guessed ([docs/credentials.md](docs/credentials.md#the-verify-role));
  and `GET /repos/{repo}/-/verification-runs/readiness`. The engine: a coding
  run that pushed goes to a `verification_run` step that runs the check on the
  pushed head; a failure is a fix round for the developer, and once the
  section's `fix_rounds` are spent the job's `done_when.on_unmet` decides; the
  done-when items the run shows (`checked_by`, triage's guide, `covers`) need
  no report from the developer; metrics and alerts, a run that never answers
  included. Outside the job: the run's commit status under the section's
  `status_context`, merge approvals that wait for the run and refuse an
  approve until it passed (with a way for a person to run it again), a
  "Verification run" block in the pull request embry0 opens, and the
  readiness check of the latest status post. The `github_workflow` backend
  runs the command in a GitHub Actions workflow of a private verify
  repository of the target's owner, from the example
  `docs/examples/verify-workflow.yml` (actionlint-checked in CI): embry0
  dispatches it with the `verify` credential, finds the run by its id (a run
  someone else dispatched with a copied name is never adopted), polls with
  ETags and wakes early on a `workflow_run` delivery, reads the result
  artifact within size limits and checks it names the run, the commit and the
  command; the verify repository is checked before every dispatch, and
  readiness checks it and the workflow; a probe of GitHub's API feeds
  `embry0_verification_backend_up`. The
  verify repository's runs open no `ci` case; a delivery or a binding never
  registers it, and discovery never lists repositories through a token bound
  only as `verify`
  ([docs/verification-runs.md](docs/verification-runs.md),
  [the design](docs/superpowers/specs/2026-12-10-verification-runs-design.md)).

### Upgrade notes

- **Rolling back past verification runs.** A release before them refuses to
  save a credential scope that holds a `verify` binding, so delete those
  bindings before rolling back
  ([docs/ops/deploy.md](docs/ops/deploy.md#deploy-a-change)).

- **The sandbox runner keeps a finished agent's result when its event loop
  cannot close.** A run whose loop failed to close (`can't start new thread`
  under the sandbox's pids limit) was recorded as `ERR_AGENT_NO_RESULT`
  although its agent had finished. The runner is baked into the sandbox
  images, so the fix reaches agents only once they are rebuilt with the
  [sandbox recipe](docs/ops/deploy.md#images-registry-pins-and-rebuilds)
  (the base, `dev-python`, `dev-jvm-python` and QA images); profile images
  built from an older base and pre-built QA images keep the old runner until
  they are rebuilt too.
- **No chat-completions provider's key is in a sandbox.** OpenAI, OpenRouter,
  Google, Groq and DeepSeek are reached through the llm-proxy, which holds the
  key, as the custom provider is
  ([ADR 0033](docs/adr/0033-chat-providers-through-the-llm-proxy.md)); their
  runs are charged what the proxy counted. Rebuild the proxy image and every
  sandbox image (the QA image, profile images and pre-built QA images too)
  before the orchestrator runs this release: a sandbox image whose runner
  predates the route refuses such a run with `ERR_SANDBOX_IMAGE_STALE`, and a
  proxy image that predates it does not hold a run to its provider, so its
  tallies are not taken as whole. A job on one of these providers does not
  start while the llm-proxy is not running. A paused job whose sandbox was
  created with a provider's key in its env is not resumed
  (`ERR_SANDBOX_ROUTE_RETIRED`): dispatch it again.
- **The local-llm-proxy is the llm-proxy.** Its container, its log events
  (`llm_proxy_*`, were `local_llm_proxy_*`) and the `proxy` label of its
  `embry0_meter_*` series (`llm-proxy`) take the new name: a dashboard, log
  query or silence written for the old name must use the new one. The shipped
  alert rules match any proxy and need no change. Rebuild the proxy image
  before the orchestrator starts: the orchestrator launches the proxy as
  `PROXY_TYPE=llm`, which an older image refuses, while a rebuilt image still
  accepts the old type. The llm-proxy also answers to `local-llm-proxy`, so a
  paused sandbox created before the upgrade still reaches it, and tallies kept
  under the old name are charged as before. A container still named
  `local-llm-proxy` is removed before the llm-proxy starts. While one cannot
  be removed, the llm-proxy is not started (both would answer to the name):
  startup logs `llm_proxy_held`, a custom job is refused saying so, and the
  llm-proxy starts within a minute of its removal
  (`docker exec embry0-dind docker rm -f local-llm-proxy`). An orchestrator
  rolled back past the rename leaves `llm-proxy` running beside the
  `local-llm-proxy` it starts, both answering to that name: remove it first
  (`docker exec embry0-dind docker rm -f llm-proxy`).
- **Reserved names.** The specialist agents reserve nine agent names
  (`kintsugi`, `gardener`, `interrogator`, `why`, `how`, `blast-radius`,
  `comment-sicko`, `design-auditor`, `context-auditor`) and nine pipeline
  template names (`kintsugi-trace`, `garden`, `interrogate`, `why`, `how`,
  `blast-radius`, `comment-pass`, `design-audit`, `context-audit`). The
  template seeder upserts by name, so a deployment's own template with one of
  those names is overwritten at the first start: duplicate it under another
  name before you upgrade. A custom
  agent with one of those names is kept, and its specialist template runs it
  in place of the built-in
  ([reserved names](docs/specialist-agents.md#reserved-names)).
- **Reserved environment namespace.** A repository environment variable that
  starts with `EMBRY0_LLM_` is refused, and a stored one is no longer
  injected: the OpenAI-compatible providers' keys and base URL use that
  namespace in the sandbox. Rename such a variable before you upgrade.
- **The custom provider has one route.** Every sandbox on the `custom`
  provider reaches its own credential's server through the `llm-proxy`,
  and no model server's host is an egress exception any more
  ([ADR 0032](docs/adr/0032-custom-provider-through-the-local-llm-proxy.md)).
  `LOCAL_LLM_UPSTREAM` and `LOCAL_LLM_API_KEY` route nothing: run
  `embry0 credentials import-env` after the upgrade, which copies them into
  the environment's custom credential (`custom/api-key`; pass `replace=true`
  when that credential already names another server), then remove them. Every
  other stored custom credential keeps its own address and key, so one that
  carried a placeholder address while `LOCAL_LLM_UPSTREAM` stood in for it
  must be pointed at its server. Startup logs `custom_credential_check_failed`
  for each stored custom credential whose server cannot be reached or refuses
  its key, and `settings_env_retired` while either variable is set
  ([docs/providers.md](docs/providers.md#local-models)). The proxy image must
  be rebuilt. A paused custom job whose sandbox was created with the key or
  the server's address in its env is not resumed
  (`ERR_SANDBOX_ROUTE_RETIRED`): dispatch it again. A custom credential may
  not name this machine or a link-local address, in any spelling or by a name
  that resolves there; one stored that way is refused when a job or a call uses
  it.
- **A custom model runs priced or free.** The `custom` provider (any
  OpenAI-compatible server) no longer prices every model at $0 or doubles its
  turn and time budgets, and its background calls send a JSON schema and the
  server's thinking switch only to a model whose catalogue entry says so
  (`structured_output: json_schema`, `background_request_extras`, which an
  agent's run never sends). A `custom/` model runs only once the provider
  catalogue lists it with its prices or `free: true`.
  The first start keeps what a deployment relied on, once: each custom model
  its stored configuration names or a run was traced on is written into its
  overlay at the old defaults, with the old factors
  ([docs/providers.md](docs/providers.md#the-custom-providers-models)). A
  custom model named nowhere then (a job request's, a new tier's) needs its
  entry first.
- **Old names kept beside their replacements are removed before 0.1.0.**
  Builds of `main` before pull request #741 kept them so a deployment could
  move off them; nothing was ever released with them.
  `SCOUT_TICK_SECONDS`, `PROPOSAL_BRIEF_INTERVAL_SECONDS`,
  `PROPOSAL_BRIEFS_PER_TICK`, `JOB_BRIEF_INTERVAL_SECONDS` and
  `JOB_BRIEFS_PER_TICK` have not been read since #168 and #665: while one is
  still set, startup logs `settings_env_retired` and `embry0 config` names it
  as no longer read, removed before 0.1.0, so remove it from `.env`. A
  knowledge map is served with `groups` and each part's `group` alone, not
  `areas` and `area` beside them (#180; an upload may still use the old
  names), and `GET /api/v1/progression` answers `account.cloak_trim` alone,
  not `divine_trim` (#176).
- **Local model limits move to the settings document (breaking).** The
  limits of the operator's model servers are the `local_models` section:
  `max_runs`, `slot_wait_seconds`, `request_timeout_seconds` and
  `max_request_bytes`. `local_max_runs` leaves the provider settings:
  `PUT /api/v1/config/provider` refuses it with a 422 naming
  `local_models.max_runs`, and `GET` no longer answers it; the Providers page
  sets the section instead. The upgrade carries a stored value other than 1
  into the section (migration 161, written at the first start).
  `LOCAL_LLM_SLOT_WAIT_SECONDS` and `LOCAL_LLM_MAX_REQUEST_BYTES` are no longer
  read: set the section's keys. `LOCAL_LLM_CONTEXT_TOKENS` is no longer read:
  give each custom model its `context_window` in the provider catalogue. While
  one is still set, startup logs `settings_env_retired`. The proxy image and
  the sandbox images must be rebuilt
  ([docs/providers.md](docs/providers.md#local-models)).
- **A user's GitHub login is retired** (#179). Owners, asks and who may
  decide read the people's identities alone. `users.github_login` is
  dropped (migration 162), and with it `PUT /api/v1/me/github-login`,
  `PUT /api/v1/users/{id}/github-login` and the `github_login` field of
  `GET /api/v1/asks/due` recipients, `GET /api/v1/handoffs/people`, a
  decision's `assigned_to`, `GET /api/v1/users` and the people suggestions.
  A user who signs in and is no person owns nothing until an admin adds them
  on the People page; each login no person held is kept in a
  `user.github_login_retired` audit row for that. A hand-off may go to
  anyone who signs in or is a person with an email.
- **Config writes refuse a field they do not know.** `PUT /api/v1/config/provider`,
  `/config/integrations`, `/config/context`, `/config/context/repos/{repo}` and
  `/config/budget` answered 200 to a misspelled, removed or made-up field and
  changed nothing; each now answers 422 naming it (#750). A client that sends
  back what a read answered (a read carries fields no write takes) must send
  the fields it changes.
- **Policy variables are no longer read.** The policy a feature read from
  environment variables before it moved into a document stored in the database
  (the settings document's sections, the provider catalogue) is set there only:
  `OPENAI_COMPATIBLE_PROVIDERS`, `OPENROUTER_CATALOG_REFRESH_HOURS`, the budget
  caps, `LEADS_*`, the scout's, the asks' and the briefs' policy and models,
  the Slop-O-Meter's pace and repository lists, and the others listed in
  [docs/configuration.md](docs/configuration.md#variables-no-longer-read). No
  start imports them any more. While one is still set, startup logs
  `settings_env_retired` naming it and `embry0 config` says where its setting
  lives now: set it there, then remove the variable from `.env`.
- **The watcher's policy is the settings document's `watcher` section.**
  `WATCHER_AUTO_ACCEPT`, `WATCHER_AUTO_ACCEPT_AFTER_HOURS`,
  `WATCHER_AUTO_ACCEPT_MIN_SEVERITY`, `WATCHER_AUTO_ACCEPT_MIN_OCCURRENCES`,
  `WATCHER_AUTO_ACCEPT_MAX_PER_DAY`, `WATCHER_SKIP_KNOWN_HOURS` and
  `WATCHER_SKIP_UNCHANGED_MODE` are no longer read, and no start imports them
  (#738). A deployment that set one reads the section's default (auto-accept
  off, a clean signature held 24 hours, unchanged windows skipped in `shadow`
  only) until it writes its value in the section; startup logs
  `settings_env_retired` while one is still set. A stack's own value of one
  of these keys still wins, and is checked with the section's bounds now: one
  stored beyond them reads as the section's, with a
  `watcher_stack_setting_invalid` warning. An API key with a repository
  allowlist no longer changes a stack's `skip_known_hours` or
  `skip_unchanged_mode`: like every `auto_accept*`, they are the deployment's,
  since skipping bounds what the watcher pays for from the shared budget.
- **Upgrading from before the settings document.** The imports also carried
  state no variable names: a saved `budget_config` row's caps, the repositories
  the scout and the Slop-O-Meter read before their enrollment was explicit, and
  leads running by default on a deployment that existed before. A deployment
  that has not started the last release carrying the imports (`main` just
  before #168 retired them) must start it once before this one; otherwise
  its caps read as the section's defaults, nothing is enrolled and leads are
  off. Startup logs `settings_upgrade_skipped` and writes
  `settings.upgrade.flagged` when it finds such state never imported and not
  set by hand since in the deployment's document or an organization's layer,
  and the meter removes nothing until `background.slop_meter` is set there
  ([docs/configuration.md](docs/configuration.md#variables-no-longer-read)).
- **A repository's old areas file is no longer read.** The builds that moved
  a repository's areas into embry0 (migration 145), every build of main from
  commit `45d07a6f` (#458) to the commit before pull request #706, imported
  each registered repository's `.embry0/areas.yml` once; that import is gone,
  and embry0 reads no configuration of its own from a repository. A
  deployment that has not started one of those builds must start one once
  before this one, or write or map those repositories' areas; a repository
  whose read failed 24 times needs its areas written or mapped. Until then,
  startup logs `areas_import_skipped` at error level, counting the
  repositories still due a read and those given up on, and writes
  `repo.areas_import_skipped`. The file may be deleted
  ([docs/areas.md](docs/areas.md#the-old-file)).
