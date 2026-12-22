# Verification runs

A [verification run](glossary.md#verification-run) runs one configured command on the head a job pushed, outside the job's sandbox, for a check the sandbox cannot run (a gate whose tests start containers, say). The job waits for its verdict: a failure is a fix round for the developer, and the run's commit status and the merge approvals show it. The engine, its settings and what a run shows are described in [docs/configuration.md](configuration.md#verification_runs) and [the design](superpowers/specs/2026-12-10-verification-runs-design.md); this page is the operator's guide to the backends that run the command.

| Backend | Where the command runs | Status |
|---|---|---|
| `github_workflow` | a GitHub Actions workflow in a private verify repository of the target's owner | this page |
| `local_runner` | a container on a dedicated Docker daemon | not yet shipped |

## `github_workflow`

embry0 dispatches a workflow in a **verify repository**: a private repository of the same owner as the repositories it verifies, holding one workflow. The workflow checks the target out at the pushed head with a GitHub App's token, runs the command in a job that holds no token and no secret, and uploads the result as an artifact. embry0 reads that artifact; it never sees a log it did not ask for, and the verify repository's workflow never sees an embry0 credential.

```
embry0 --(verify token: Actions read/write on the verify repository)--> dispatch verify.yml
verify.yml  fetch --(App token: Contents read on the one target)--> bundle of the head
            run   --(no token, no secret)--> bash -c "$command" --> verification-result artifact
embry0 <--(verify token)-- the run's status, its run job's conclusion, the artifact
```

### Setting it up

Each step names what checks it, so a step done wrong shows on the repository's readiness (`GET /api/v1/repos/{owner}/{repo}/-/verification-runs/readiness`) rather than as runs ending in error.

1. **Create the verify repository**: private (not internal), under the same owner as the repositories it verifies, and never one embry0 runs jobs on. Grant read access to it only to people who may read every repository it verifies: its runs keep each target's history at the verified head for a day and the command's output for three days, and their logs for as long as the repository's log retention says. Do not register it in embry0 and do not bind credentials on it: once a settings layer names it, registering it and binding on it are refused. The registry and the QA-config store refuse it themselves, whatever the path: `POST /repos`, and every write of a QA config, which registers its repository (the QA config write, bootstrap, an onboard job, skipping testing, undoing a change to it and applying a setup proposal). Each refusal answers 422 with `error_code` `ERR_REGISTRATION_REFUSED`. An organization's `register`, `onboard` and `watch` actions are refused on it; `hook` and `deactivate` run. A repository registered before then is refused at every run: deactivate it, as the needs list proposes (`verify_repository_registered`), the one need it draws for a verify repository. Readiness checks that it is private (its visibility private, not internal), has the target's owner (by GitHub's owner id) and is not the target (by repository id, so a rename or transfer cannot pass as another repository). embry0 keeps the GitHub id of the repository the name first named when it passed the check before a dispatch, for every verify credential, and from then on reads it, and dispatches to it, by that id: a repository that later takes the name is never used. A rename of the verify repository stops its runs: readiness and every run name the new name, and once `workflow_repository` says it, the same repository runs again. To replace the verify repository on purpose, give the new one another name: the old name stays with the old repository. embry0 never removes a kept id; doing it by hand takes a database delete (`DELETE FROM verification_verify_repositories WHERE repo = 'owner/name'`) and a restart of every embry0 process, since each remembers the ids it has read.
2. **Protect it like a deploy key.** Anyone who can change its workflow on the protected branch can mint the App's tokens: protect the default branch, require a reviewed pull request for every change, and keep write access for administrators. In its Actions settings: the `GITHUB_TOKEN` read-only by default, artifact retention of at least 3 days, and workflows not allowed to create or approve pull requests.
3. **Create a GitHub App** for the workflow to read the targets with, installed on the **target repositories only**, with **Contents: read** (add **Commit statuses: write** only if you use the workflow's optional `report` job). In the verify repository:
   - create an environment named `verify` whose deployment branches are the protected default branch only, and put the App's private key in it as the secret `VERIFY_APP_PRIVATE_KEY`;
   - add the Actions variables `VERIFY_APP_CLIENT_ID` (the App's client id) and `VERIFY_TARGETS` (the repositories it may verify, `owner/name`, separated by commas or spaces).

   A machine account's fine-grained token with Contents: read on the targets also works, but it lives up to a year and belongs to an account: second choice.
4. **Add the workflow.** Copy [`docs/examples/verify-workflow.yml`](examples/verify-workflow.yml) into the verify repository as `.github/workflows/verify.yml`, through a reviewed pull request. Add the toolchain your command needs in the `run` job, where the example shows how, each action pinned by its full commit sha. Keep the rest: readiness checks that the workflow is active on `workflow_ref`, is dispatchable with the eight inputs embry0 sends, and names its runs with `inputs.run_id`; embry0 reads the `verification-result` artifact and refuses a result that does not carry the run's id, commit and command digest.
5. **Make embry0's verify token**: a fine-grained personal access token whose resource owner is the organization, with access to the **verify repository only** and **Actions: read and write**, **Contents: read** and **Metadata: read**; nothing on any target. Add it to the credential registry as a GitHub `forge_token` and bind it with role `verify` **on the repository it verifies, or that repository's owner** ([docs/credentials.md](credentials.md#the-verify-role)), never on the verify repository itself: a repository binding there is refused (422) once a layer names it, and a binding made on it before then is cleared with `PUT /api/v1/repos/{verify}/-/credentials` and an empty list, which registers nothing. `GET /api/v1/credentials/resolve?repo=<target>&role=verify` shows what resolves. GitHub's default organization policy caps such a token at 366 days: a token GitHub refuses (401) is quarantined, and every run ends `no_verify_credential` until it is replaced.
6. **Write the section** for the target repository (or its organization, all but the command):

   ```yaml
   verification_runs:                  # PUT /api/v1/config/settings?repo=acme/backend
     backend: github_workflow
     command: |
       bash scripts/gate.sh
     workflow_repository: acme/verify
     workflow_file: verify.yml         # the default
     workflow_ref: main                # the default: the verify repository's protected branch
     status_context: ci/gate           # the commit status embry0 posts; empty posts none
     timeout_minutes: 60
   ```

   The repository's own forge credential reads the target for readiness and posts the commit status (Commit statuses: write on a fine-grained token).

   A layer's `workflow_repository` counts only when it is a repository of that layer's own owner (the organization, or the repository's owner), as a run requires; the deployment's document may name any. An API key with a repository allowlist sets `workflow_repository` only to a repository its allowlist covers, by any write of the layer (a `PUT`, a `PATCH` of the section, undoing a change): its allowlist must cover the verify repository too. Another value is refused with the 403 of a deployment-wide write; one an admin set stays when the key rewrites the rest of the layer.
7. **Check readiness**, then let a job run. The first runs' `embry0_verification_run_seconds` tell you whether `timeout_minutes` fits: the standard Linux runner has 2 vCPUs and 8 GB, and a gate that takes N minutes on a large host can take 1.5 to 3 N there.

The organization webhook embry0 installs ([docs/webhooks.md](webhooks.md)) already subscribes `workflow_run`; with it, a run's end is read the moment GitHub reports it instead of at the next poll. Without public ingress the backend polls alone, and so it does for a verify repository a user owns: a user has no organization webhook, and the repository webhook the `hook` action adds subscribes intake events only. `embry0_verification_backend_up{backend="github_workflow"}` is 1 while GitHub's API answers a probe (`GET /rate_limit`, with no token and no rate limit spent, in the background at most once a minute, and only while a repository uses the backend; the metrics read its last answer, never wait on it, and a GitHub that does not answer within 10 seconds is down), and `Embry0VerificationBackendDown` fires when it has not for 15 minutes while a repository uses the backend.

### How a run goes

- **Dispatch.** Before each dispatch, embry0 checks the verify repository as readiness does (private, the target's owner and not the target, by GitHub id, and not a repository embry0 runs jobs on), and a check that fails, or cannot be made, dispatches nothing and ends the run in the reason readiness shows. A repository whose kept id no longer answers (it was deleted, or the verify token lost it) is `backend_down`. Then `POST /repositories/{id}/actions/workflows/{workflow_file}/dispatches`, by the id the check read, on `workflow_ref`, with the inputs `repository`, `sha`, `branch`, `base`, `pr`, `run_id`, `command` and `timeout_minutes`. The command is sent, and its digest taken, without its surrounding spaces, tabs and line breaks (a `command: |` block ends in one, and none means anything to `bash -c`), so a server that trims its inputs runs the same command embry0 checks the result against; a command whose last line ends in a backslash (a line continuation into nothing) is refused when it is written. Inputs are visible to anyone who can read the verify repository's runs, so the command never holds a secret. A dispatch GitHub may have taken (a 5xx, or no answer) is never sent again: a second would be a second run.
- **Finding the run.** GitHub answers the dispatch with the run's id. A server that answers 204 instead has the run found by its name: the workflow's dispatched runs on `workflow_ref` made since the dispatch, whose name carries the run id, of the workflow file, dispatched by the verify token's account. A run that differs in any of these (a copy someone dispatched with the same name) is never adopted, and two that match make the run `run_ambiguous`.
- **Waiting.** embry0 reads the run every `poll_seconds_min` while it is queued, doubling up to `poll_seconds_max` once it runs, each read conditional on the last ETag (a 304 costs no rate limit). A webhook delivery wakes the waiter at once; the waiter still reads the run itself, so a delivery decides nothing.
- **The result.** When the run completes, embry0 lists its `verification-result` artifact and downloads it, following GitHub's redirect without the token; it refuses an archive over 8 MiB compressed, 32 MiB inflated or 2,000 entries, or with a path leaving its root. `result.json` must be schema 1 and name the run's id, commit and command digest; files under `out/` (regular files, at most 1 MiB in all) are kept as the run's report. The `run` job's conclusion must agree with the exit code. The verdict is the exit code: 0 passes, a code in `error_exit_codes` is an error, any other fails.
- **Stopping.** A newer run of the branch, the job's cancel or the run's deadline cancels the run, and force-cancels it if it is still running two minutes later; a stop made at the deadline goes on for those two minutes and two tries more (a stop tries at most every 30 seconds), so the force-cancel is sent and seen: at most three minutes, whatever the poll setting. The waiter never sleeps past the run's deadline. The workflow's own `concurrency` group is a backstop.
- **When the credential registry cannot be read** (a database error) while a run is live, the poll is made again at the next one, within the run's deadline: the run is not ended for it. Before the dispatch, it ends the run (`no_verify_credential`), with nothing sent.

The verify repository's runs never open a `ci` healing case, and a delivery from it never registers it under an organization that registers repositories from deliveries. Both know it by the slug a settings layer names now (any of its `REPO_RENAMES` spellings), and by the GitHub id kept for that name, so a renamed verify repository's deliveries are still its own; an id kept under any `REPO_RENAMES` spelling of a name a layer gives is that name's, and an id kept for a name no layer gives any more (a mistyped name corrected, a verify repository replaced) is an ordinary repository's again. A repository renamed twice without `REPO_RENAMES` and with no dispatch between (the setting moved to the second name, the repository renamed again) is known by its name only until the next dispatch keeps its id again. A run of another repository whose title quotes a run id (a fix commit's message, say) is that repository's own CI, and opens its case as ever.

### When a run ends without a verdict

| `reason` | What happened | What to do |
|---|---|---|
| `no_verify_credential` | No verify credential resolves for the repository, or GitHub refused it (401: it is quarantined) | Bind one (step 5), or replace the quarantined token |
| `verify_repository_refused` | The verify repository is not private (public or internal), of another owner, the target itself, registered in embry0, or renamed | Fix the verify repository (step 1); for a rename, set `workflow_repository` to the new name; to replace it, give the new one another name |
| `backend_down` | GitHub could not be reached or refused the dispatch; the run never started (`startup_failure`, `action_required`); the repository kept for the name cannot be read | The detail names GitHub's answer; readiness names a workflow that is missing, inactive or lacks an input. A kept repository that was deleted is replaced under another name |
| `run_ambiguous` | Two runs carry the run's id and pass every check | Someone dispatched a copy with embry0's account: find out who |
| `runner_lost` | The run is gone, was `stale` or `skipped`, or was cancelled by someone other than embry0 | Run it again |
| `result_missing` | The run left no `verification-result` artifact, or it expired before it was read | The run's log on GitHub says why the upload did not happen |
| `result_unreadable` | The artifact is over a limit, holds a path leaving its root, or `result.json` is not schema 1 | The workflow's `run` job is not the example's |
| `result_mismatch` | `result.json` names another run, commit or command, or no command digest | A result from elsewhere, or a workflow older than the example: update it |
| `result_disagrees` | The `run` job's conclusion and the exit code disagree | The `run` job's last step must end with the command's status |

### What the target's code can and cannot do

The `run` job runs the target's code with `permissions: {}` and no secret, on a machine of its own: it can do anything on that machine until its timeout, reach the internet, read its own source and upload artifacts for its own run. It cannot read a secret, write to the verify repository or reach embry0. It writes `result.json` itself, so embry0 treats that file as untrusted: the limits above, the run's id, commit and command digest, and the cross-check with the job's conclusion. These catch a result from another run, and a workflow that drifted from the example; they do not make the verdict independent of the target's code, since the command is the target's own check.
