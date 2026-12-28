# API Reference

Two-level API: **low-level graph execution** + **high-level job management**. All endpoints live under `/api/v1/` behind the frontend's nginx on port 8200.

Authentication: send `Authorization: Bearer <API_KEY>` on every request (omitted from the examples below for brevity). An empty `API_KEY` is only tolerated when a dev-mode flag is set — see [configuration.md](configuration.md). Where an example does send it, curl reads the header from a pipe, `-H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY")`, so the key is never one of curl's arguments, which other local users can read while it runs; `printf` is a shell builtin, and `<(…)` needs bash or zsh. A key kept in a file reads the same way: `-H @<(jq -Rr '"Authorization: Bearer " + .' ~/.config/embry0/api-key)`.

See [architecture.md](architecture.md#api-structure) for the full route map.

## Issues

```bash
# Create an issue (with optional auto-triage and GitHub sync)
curl -X POST http://localhost:8200/api/v1/issues \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"title": "Fix the auth bug", "repo": "owner/repo", "auto_triage": true, "github_sync_enabled": true}'
# -> 201 with the issue plus "job_id", "dispatch_error_code" and "dispatch_error".
#    With auto_triage, a non-null "dispatch_error_code" ("ERR_DISPATCH_FAILED")
#    means the issue was created but NO job started (it is back in "open").
#    Check it — the status code is 201 either way, so a retry never creates the
#    issue twice. "dispatch_error" is a safe sentence; the cause is in the
#    orchestrator log. POST /issues/{issue_id}/triage retries and reports the
#    same three fields (status 200).

# List issues: the top-level ones by default; ?parent_issue_id=<id> lists that issue's children
# instead (none for an issue the key does not read), ?parent_issue_id=any every issue at any
# level, and ?labels=<label> keeps the issues carrying that one label. Every filter combines with
# status, priority, repo and search.
curl http://localhost:8200/api/v1/issues -H "X-Requested-With: XMLHttpRequest"

# Get issue with children and jobs
curl http://localhost:8200/api/v1/issues/{issue_id} -H "X-Requested-With: XMLHttpRequest"

# Delete an issue: 204. Its active jobs, and those of every issue under it (children,
# grandchildren and so on), are cancelled, and so are the issue and every issue under it, except
# any already closed or cancelled, which keep their status. Every one of them is checked first,
# and 409 changes nothing: a status no transition can cancel (one written outside embry0), or a
# subtree more than 10 levels deep or of more than 200 issues (delete its deepest issues first).
curl -X DELETE http://localhost:8200/api/v1/issues/{issue_id} -H "X-Requested-With: XMLHttpRequest"

# Answer a triage question
curl -X POST http://localhost:8200/api/v1/issues/{issue_id}/inputs/{input_id}/answer \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"answer": "The bug is in the JWT validation logic"}'
```

## Jobs (high-level)

A job names its repository as `repo` or as a git `context`
(`{"context": {"type": "git", "repo": "owner/repo", "ref": "..."}}`). Either
way the job is stored under that repository, so `GET /jobs?repo=`, the world
view and the stats find it there. A job over a URL (an `http` context) or
with no context names none.

No job starts on a repository whose organization was removed, whatever asks
for it (#721): a route answers 409 with `error_code`
`ERR_ORGANIZATION_REMOVED` and a sentence saying so, an issue's dispatch
answers that code in `dispatch_error_code` with the issue back in `open`, a
Linear ticket is told why once, and a background start (the scout, a
label trigger) logs it and goes on. A route that would write something of
its own first (accepting a proposal or a lead, sending work back, answering
an issue's question) refuses before writing it. A watched stack whose
repository's organization was removed records an `error` tick with that
sentence at every tick, before it fetches any logs: unwatching the stack
(`DELETE /watcher/stacks/{owner}/{name}`) stops the ticks. A paused
organization's repositories still start jobs, and making the organization
active again lets its repositories start them as before.

A request's `pipeline_config` is stored on the job as given, but for the keys
embry0 writes itself for the work it starts, which a request cannot set
(`embry0.api.schemas.INTERNAL_PIPELINE_KEYS`: `run_with`,
`agent_models_override`, `local_first_model`, `budget_overrun_mode`,
`open_pr`, `context_fingerprint`, `head_sha`, `actor`, `forced`, `proposal_id`,
`areas_proposal_id`, and what a QA, onboarding or pull request review job
runs on: `pipeline`, `branch`, `skip_smoke`, `qa`, `repo`, `number` and the
other keys of a review's frozen config). Each is a 422,
`pipeline_config cannot set <key>: embry0 sets it for the work it starts`,
and nothing is stored; set the request's own field instead (`run_with`,
`agent_models`, `pipeline`, `branch`, `qa`, `skip_smoke`, `number`). A
`max_budget_usd` there is held to the field's bound (above 0, at most 1000),
and the field wins when both are sent. A `max_budget_usd` there must be a
JSON number: a string or a boolean is refused.

Running a job again (`POST /jobs/{id}/run-again`) copies its stored
`pipeline_config` key by key (`embry0/api/carried_config.py`): its `run_with`
is checked again for the caller and dropped when the caller may not use it;
its agents' models are checked again; its `max_budget_usd` is held to the
bound; the keys its runner reads (a QA, onboarding or pull request review
job's) and those of a job one of embry0's own flows started (a context
audit's, the scout's, a watcher analysis', an area map's hard budget) are
carried, and running an area map again starts a new map with the model and
key it ran with, checked again for the caller; any other of embry0's own keys is dropped, since it
could only have come from a request. The new job's first event says what was
not carried.

```bash
# Create a job
curl -X POST http://localhost:8200/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"repo": "owner/repo", "task": "Fix the auth bug in login.py"}'

# List jobs
curl http://localhost:8200/api/v1/jobs

# Cancel a job
curl -X POST http://localhost:8200/api/v1/jobs/{job_id}/cancel \
  -H "X-Requested-With: XMLHttpRequest"

# Submit a QA job (skips triage; needs branch + pipeline=qa). See docs/running-qa.md.
curl -X POST http://localhost:8200/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"repo": "owner/repo", "branch": "main", "pipeline": "qa",
       "qa": {"acceptance_criteria": ["home page loads with no console errors"]}}'

# Run a specialist agent: name its template (docs/specialist-agents.md).
curl -X POST http://localhost:8200/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"repo": "owner/repo", "pipeline_template": "kintsugi-trace",
       "task": "Trace the cracks in this repository."}'

# QA artifact endpoints (presigned-GET redirects + SSE log stream).
curl http://localhost:8200/api/v1/jobs/{job_id}/qa/attempts
curl http://localhost:8200/api/v1/jobs/{job_id}/qa/attempts/1/result
curl http://localhost:8200/api/v1/jobs/{job_id}/artifacts/screenshots/latest
curl "http://localhost:8200/api/v1/jobs/{job_id}/artifacts/logs/gateway?follow=true"

# The job's verification result (docs/verification.md): 404 when the verify node never ran.
# Read tier, like the rest of the job's routes.
curl http://localhost:8200/api/v1/jobs/{job_id}/verification

# One agent's stored conversation for the job (one row per job and agent type,
# merged across the agent's runs), secrets redacted: 204 when only a CLI session
# blob is stored, 404 when the agent kept no session. Needs an operator or admin
# key, or an operator session; a read key gets 403.
curl http://localhost:8200/api/v1/jobs/{job_id}/agents/developer/session
```

A job's `area` (on the list and on `GET /jobs/{job_id}`) is the part of a monorepo the pull request embry0 opened for it changes, from the areas embry0 keeps for the repository ([areas](areas.md)); `null` when the repository names none or the change falls in none. `GET` and `PUT /repos/{repo}/-/areas` read and replace those areas, and `POST /repos/{repo}/-/areas/map` starts the agent that maps them, its document waiting for a person to apply it (`GET .../areas/proposal`, `POST .../areas/proposal/{id}/apply` or `.../reject`; [map areas](areas.md#map-areas)).

`GET /repos/{repo}/-/slop-meter?area=` is the repository's [Slop-O-Meter](glossary.md#slop-o-meter) (after [Slop-O-Meter](https://github.com/slop-o-meter/slop-o-meter)'s published slop score algorithm): `meter` (the repository's `{score, level, name, provisional, computed_at}`, `null` before its first score), `areas` (each scored area's `{area, meter}`), `area` (the series' area, `null` for the repository), `weeks` (`{week, cost, capacity, slop, lines, score}` oldest first, in weighted lines; `score` cumulative) and `reading` (`{commits_read, commits_total, computed_at, error, config_version}`, how far the history is read, and the version of the `slop_meter` settings the repository's score was computed with, followed by `+` and a digest of its areas when it names some, `null` for a score from before #169: [how a change rescores](slop-meter.md#how-a-change-rescores)). 404 for an unregistered repository or an area with no reading. A repository the meter does not read (`background.slop_meter`, [which repositories](configuration.md#which-repositories-background-features-read)) gets no new reading: what the meter kept of one that left is removed `background.prune_after_days` later, and `meter` is then `null`. An inactive one keeps its reading.

### Who may answer

One rule for every caller of an answer, the dashboard, a key, the chat relay, a forge comment and (from step 3c) a question card alike (question cards step 3b, [spec D6](superpowers/specs/2026-12-10-question-cards-design.md)), judged on the person behind the caller:

- **An agent's question, its skip, a pause, or stopping the job** (`POST /jobs/{job_id}/inputs/{input_id}/answer` and `/skip`, `POST /issues/{issue_id}/inputs/{input_id}/answer`, `POST /jobs/{job_id}/resume`, `POST /jobs/{job_id}/cancel`, the relay's `/asks/jobs/…`): the person who started the job (`dispatched_by`: an address, naming the person with it, the person standing for the user signed in with it, or a user with no person; or a forge login, naming the person holding it), an owner of its repository (a person holding one of the owners its area names, else its `owners` preference; not `CODEOWNERS`), or an admin. A job whose starter embry0 cannot name (the watcher's, the scout's, a key's, or one a forge login or an address no person or user has started) is also any person's of the job's organization while it sends such cards to a group (`question_cards.group`, set for the deployment or the organization). A person of an organization is one who owns a repository of it, named by the repository's `owners` preference or by one of its areas' owners; a signed-in user with no person is not one.
- **A merge approval** ([merge approvals](merge-approvals.md)): the repository's named approvers (`question_cards.merge_approvers`) when it names any, else an owner; an admin; and the person its decision was handed to.

A signed-in user is their person, and an admin by their tier: their users row is the one their session's subject names (its email only for a session that carries no subject), and a session with no email is judged the same way. A key bound to a user acts as that user's person, the user its key names. The master key and an admin-scope key are an admin. A key with no user is nobody: it answers nothing. A disabled user or person answers nothing. Addresses are compared without case only while they are ASCII: an address that is not ASCII matches no one. A user's address names the person with it only when the identity provider verified it at the user's last sign-in (`email_verified`); otherwise only the person an admin linked to the user (`user_id`) is theirs, and their address reaches nothing addressed to a person who holds it.

**Naming a person.** The relay's routes take the `person` who answers (`/asks/answer`, `/asks/jobs/…`). Only the relay's own credential names someone else: the master key, or a propose-scope or admin-scope key with no user (and, for the merge route's relay form, `decided_by`, the master key or a merge-scope or admin-scope key with no user). A signed-in user, an admin included, and every key bound to a user, of any scope, names only their own verified address, and anyone else is a 403 (`only the relay's own credential may name another person`; on the merge relay form, `the relay's form is for the merge key; decide from the dashboard with {"decision"} instead`); a key with no user of another scope names no one. The routes whose body names who acted take the same rule: `by` on an offer's answer (`/proposals/{id}/accept|decline|snooze`) and on a knowledge map's marks and sends, and `accepted_by` and `closed_by` on a finding (`/cases/{id}/accept|close`). The name is taken from the master key, or a propose-, merge- or admin-scope key with no user (`by` is then required: a 422 otherwise); anyone else is recorded as themselves, whatever the body says, so the dashboard need not send it. A name may not start with `embry0:` or `user:`, the forms embry0 records its own actors and a user without a verified address under (422). `GET /api/v1/auth/me` says what a session is recorded as (`actor`) and the addresses the rule counts as its own (`addresses`: its verified address and its people's).

**Stopping a job.** Every path that stops a job is judged by the same rule, for each job it stops: `POST /jobs/{job_id}/cancel` (the dashboard's Cancel, the MCP `job_cancel` tool), `POST /jobs/{job_id}/resume` with `abandon`, the relay's `/asks/jobs/{job_id}/stop`, `DELETE /issues/{issue_id}` (every active job under it, checked before anything is written) and `PUT /issues/{issue_id}` closing or cancelling the issue (every active job of it, as a delete; checked before anything is written; the waiting and paused ones end there). An issue a forge closes ends a waiting or paused job only when the account that closed it is that job's starter, an owner or an admin by the rule; any other job keeps waiting, logged as `issue_close_wait_kept` and sent as the `job.close_kept` event ([outbound notifications](webhooks.md#outbound-notifications)), for its own people to stop it. While a job's issue is closed or cancelled, the job takes no answer or skip, from any path, while it may still go on (409, saying to stop it or start again): taken, the answer would end the job instead of letting it go on.

**Handing a merge on.** A finished job's decision (`done:<job_id>`) carries its merge, which the person it is handed to decides. So `POST /decisions/{id}/send-to`, and a chat's Send to, of such a decision is open only to whoever may decide that merge by the merge rule (403 with the reason otherwise). It may go to anyone: the repository's named approvers bound who decides the merge, not whom it is handed to. A refusal is 403 with the reason. A forge comment's `/answer` or `/skip` from someone the rule refuses is logged (`inbound_directive_refused`) and not applied, and a Telegram reply answers nothing, as nothing ties a Telegram sender to a person. Each answer writes an audit row with how it came (`via`: `dashboard`, `api`, `chat`) and the card it came from (`card_id`): `job.question.answered`, `job.question.skipped`, `job.pause.answered`.

`POST /jobs/{job_id}/inputs/{input_id}/skip` skips an agent's question while it is still pending, as an answer would let the job go on once no blocking question is left; 409 for one answered, skipped or auto-answered first.

`POST /jobs/{job_id}/resume` takes `{"choice": "continue_retrying"|"merge_as_is"|"abandon", "guidance", "extra_budget_usd"}`. The choice must be one the pause offers, which its `interrupt.summary.options` and `status_words.actions` list: any other answers 409, and the job stays paused with its sandbox. The 409's `detail` is `{"message", "choice", "offered"}`: `message` names the choices in a person's words (`This pause does not offer "merge it as it is"; it offers "continue" or "stop".`), and `choice` and `offered` are the ids. A pause recorded without options takes any choice, and the pause itself still reads one it did not offer as `abandon`. A paused job of a closed or cancelled issue cannot go on (#521): any choice but `abandon` answers 409, saying the issue ended, that stopping the job releases its sandbox and how to start again (Run again, or the trigger label removed and added again on the reopened issue), and `abandon` cancels it and releases its sandbox; this holds for a job parked for its account too. The route takes the pause (`paused` to `running`, in one statement) before it schedules the resume, so one pause is resumed once: a second resume of it sent before the first has run (a double click, a retry) is answered 409 with what the job is now (`Job is running, not paused`), and a resume refused because embry0 is shutting down (503) leaves the job paused. A `merge_as_is` on a job with no change request opens one before the job completes; when none opens (the forge refuses it), the job goes back to the same pause, paused, its sandbox kept, offering what it offered before: `interrupt.summary.merge_as_is_failed` and the summary's `message` say what the forge said, redacted and bounded, and so does `status_words.headline`. A job with neither a branch nor a change request is not offered `merge_as_is`, since nothing could be delivered, and its pause says so. A pause is a new one for the 48-hour expiry (`paused_job_ttl_hours`), which counts from the job's last update: `GET /jobs/{job_id}` carries that instant as `pause_expires_at` (UTC ISO, `null` unless the job is paused), the one the expiry ends the pause at, and the paused banner counts down to it. On a job over its budget, `continue_retrying` lets it spend one more cap past what it has spent (`budget.continue_default_extra_usd` of the [settings document](configuration.md#settings-document) when set), or `extra_budget_usd` when given: at most `budget.continue_extra_max_usd`, 1,000 by default, read when the request comes in, and a 422 naming that key above it. A continue that names nothing is held to the same most. The pause's `interrupt.summary.budget` says `{spent, cap, continue_adds}` ([per-job cap](architecture.md#budget-controls)). A continue goes on top of the fleet ceiling, `budget.max_budget_per_job_usd`, unless `budget.continue_may_exceed_ceiling` is false, or the job has been continued past it `budget.continue_past_ceiling_max` times: then it adds at most what is left under the ceiling, and a job at it is not offered `continue_retrying` (answered anyway, it is a 409). A pause that bounds a continue so says the most it may add, `continue_max`, and why, `continue_max_because`, in its `budget` and its `message`. A resume whose `extra_budget_usd` the ceiling holds below what was named, on any pause, answers 200 with `extra_budget_usd` the amount the continue adds, `extra_budget_capped: true` and a `message` saying why. That answer is worked out when the resume comes in, as the pause's node will grant the continue: from the budget section as it reads then and the state the job saved at its pause, never from what the pause recorded. `extra_budget_usd` is a number; `true` is refused with 422. Each continue that raises a job's cap writes a `job.budget_raised` audit row naming who continued it, with `job_id`, `spent_usd`, `cap_before_usd`, `cap_after_usd` and the `extra_usd` asked for.

A job reads in plain words ([job briefs](superpowers/specs/2026-10-26-job-briefs-design.md)). `GET /jobs/{job_id}` carries `brief`, `{"title", "what", "why", "done", "size", "model", "written_at"}` (`size` is `small`, `medium` or `large`), written by a model in the background from the job's task and what embry0 knows about it, or `null` until it is written (or while it was written from an older task or prompt); and `status_words`, `{"state", "headline", "next", "actions", "until"}`: what is happening now and what a person can do, worked out from the job's status, stage, latest pause (with its options and, over budget, `summary.budget`), account wait and error, with no model (`until` is a wait's end in UTC ISO). `GET /jobs` carries each row's `brief_title`, left out until the brief is written. The world's parties, inbox, loot, quest log and quest scroll take the brief's title as their `title` when there is one.

A code job carries its finish line, `done_when`, on `GET /jobs/{job_id}` ([done when](superpowers/specs/2026-10-26-done-when-design.md)): `{"items": [{"id", "done", "shown_by"}], "out_of_scope", "source", "edited_by", "edited_at", "report"}`.
- **Who sets it.** `source` is `triage` (drafted for a code job), `ticket` (the bullets under the first heading of the settings document's `done_when.ticket_sections`, in its order, whose section in the ticket lists bullets, `## Acceptance criteria` by default) or `person`.
- **The report.** `report` is the latest coding run's report on it as embry0 checked it: `{"items": [{"id", "met", "evidence"}], "unmet", "reported", "checked_at"}`, or `null` until a run reported. A report whose unmet items the job's `done_when.on_unmet` handed to review as they stood also carries `"on_unmet": "review"`; the pull request the job is delivered in then lists them.
- **No list.** `null` for a job that has none.
- **Editing.** `PUT /jobs/{job_id}/done-when` (`{"items": [{"done", "shown_by", "checked_by"}], "out_of_scope"}`, 1–6 items; `checked_by` is `"verification_run"` or absent) replaces it while the job is pending, running, paused or awaiting input. The response is the new list (`source: "person"`, the report dropped), and the edit is audited as `job.done_when_edited`. It answers 409 for a finished job and 422 for an empty list. The next coding run works to the new list. An edit made while a coding run works is kept when that run ends: its report applies to the new list by each item's words, its condition and how it is shown exactly as stored, so an item the edit moved or kept keeps its verdict under the id it has now. Case and punctuation count, and whitespace does not, since the list is stored with its whitespace collapsed: an item whose words changed in any other way, or that the edit added, reads unmet (`"evidence": "not checked: the list changed while this run ran"`), so the next run works to it as to any unmet item. Two items with the same words take the run's verdicts in the order they stand, even when the run reported one met and the other not. While the job's verification runs are on, an item's `checked_by` is part of its words too: an item marked `checked_by: verification_run`, or added marked, while the run works waits for the verification run (`pending_verification`) instead of reading not checked. The run writes its report only over the list it read just before, never over a later one.

A paused job that waits for an LLM account carries `account_wait` on `GET /jobs/{job_id}` (lists say only `paused`): `{"provider", "reason", "until", "model", "agent", "chosen", "watch", "mode"}`, with `until` in UTC ISO; `null` for every other job ([spent account waits](providers.md#spent-account-waits)). `POST /jobs/{job_id}/resume` on such a job goes on now whatever the `choice` ("Try now", answering `{"status": "resuming", "choice": "account_ready"}`), except `abandon`, which cancels it. It answers 409 when the job no longer waits, and 503 while embry0 shuts down. A job whose account is still spent is parked again. `mode` says how a job goes on: `resume` from its last checkpoint, or `relaunch` from its beginning, which is how qa, onboard and pr-review jobs and any job held before it started go on.

### Reviewing a job

A person's verdict on a finished job's work, and what they do with it. Each write is stored as the job's evaluation, settles the job's [hand-off](#hand-offs) when it has one, and is audited as `job.review.evaluated`, `job.review.sent_back`, `job.review.rejected`, `job.review.restarted` or `job.review.dismissed`. Each write answers with the evaluation as it now stands, `{"job_id", "rating", "verdict", "note", "followup_job_id", "by", "at"}`; `by` is who reviewed it, a [collaboration field](#who-changed-something-outside-the-audit-log). An unknown job answers 404, and so does a job outside the calling key's [repository allowlist](#repository-allowlist), whose refusal is logged and audited.

- `GET /api/v1/jobs/{job_id}/evaluation` (read): the evaluation as it stands, in the same shape; every field `null`, with an empty `note`, while nobody has reviewed the job; a job dismissed before anyone rated it has only `by` and `at`, and one rated before keeps what it was given. It reads at any time, the game layer on or off. A job outside the calling key's repository allowlist answers 404 as a missing one does, and nothing is logged or audited: it is a read.
- `PUT /api/v1/jobs/{job_id}/evaluation` (`{"rating": "good"|"needs_work"|"bad", "verdict": "merged", "note"}`, any of them): 409 while the job has not finished, 422 with none of them.
- `POST /api/v1/jobs/{job_id}/send-back` (`{"notes", "run_with"}`, 202): a pr-followup job on the job's pull request branch with the notes; 409 without one, when the pull request is not in the job's own repository (its path, on the forge the repository is registered on), when it is not open, when it comes from a fork (its branch is another repository's), or when its branch is the repository's default branch, or which branch that is cannot be read. It works on github.com pull requests and on merge requests of the deployment's GitLab (`GITLAB_URL`), whose source branch the follow-up pushes to. On any other host it answers 422 `sending work back is not supported for this forge (<forge>)`, naming `github at <host>` for a GitHub Enterprise host or `gitlab at <host>` for another GitLab, which embry0 does not reach.
- `POST /api/v1/jobs/{job_id}/reject` (`{"note", "close_pr"}`): records the rejection; with `close_pr`, which takes the admin tier, closes the pull request with the note as a comment, using the credential of the organization its owner is registered as. The answer adds `closed_pr`, false for a job with no pull request or a merged one. Closing works on github.com pull requests and on merge requests of the deployment's GitLab (a note, then `state_event: close`; a line of the note that starts with a slash gets a zero-width space before it, so GitLab runs no quick action from it). On any other host it answers 422 `closing a pull request is not supported for this forge (<forge>)` and records nothing, so reject again without `close_pr` to record the rejection alone. 409 `the organization <owner> was removed: embry0 does not act with its credential` when its owner's organization was removed (a paused one still closes), and records nothing (#721). 409 when the pull request is not in the job's own repository (its path, compared ignoring case after `REPO_RENAMES`, on the forge the repository is registered on), when its owner is not a registered organization, or is registered on another forge.
- `POST /api/v1/jobs/{job_id}/run-again` (`{"run_with"}`, 202): starts the job again as a new job from its launch record (same repo, task, pipeline and settings; a Run with choice replaces the old one) and records the new job as its follow-up, so it leaves the review inbox, and answers `followup_issue_id` too: the issue the new job is linked to. The new job is linked to the old one's issue, except for a key with a [repository allowlist](#repository-allowlist) that does not read that issue: its new job has no issue and no issue number, and an issue's workflow runs from the job's own task, as an issue-less job's does, without the issue's answered questions that the old run carried. 409 while the job has not finished, or for a job with no launch record. A map of a repository's areas runs again as a new map, as Map in the repository's Areas section starts one ([map areas](areas.md#map-areas)): the map waiting for a person is retired, a new one waits for the new job, and a map already running is a 409.
- `POST /api/v1/jobs/{job_id}/dismiss`: seen, nothing to do; the job leaves the review inbox. It adds no rating or verdict: a job dismissed before anyone rated it has none, and one rated before keeps what it was given. 409 while it has not finished.

The MCP tools `job_evaluation` (read), `job_evaluate`, `job_send_back`, `job_run_again`, `job_dismiss` and `job_reject` call these routes with the caller's own key, so the same rules hold; each write takes `confirm=true`.

**Deprecated paths.** Until 0.2.0 the five review writes also answer at their old paths under the world: `PUT /api/v1/world/quests/{job_id}/evaluation`, and `POST /api/v1/world/quests/{job_id}/send-back`, `/reject`, `/run-again` and `/dismiss`. They run the same code and are marked `deprecated` in the OpenAPI schema. 0.2.0 removes them, so move a client to `/api/v1/jobs/{job_id}/…` now.

## The world

The guild screen's API ([the guild](world.md), [spec](superpowers/specs/2026-10-25-world-design.md)). Sending a party is `POST /proposals/{id}/accept` or `POST /jobs`, and judging the work is [reviewing the job](#reviewing-a-job); these routes add only the reading.

While the settings document turns the game layer off (`ui.game: false`, [turning the game off](world.md#turning-the-game-off)), the three routes below answer 404 with `{"detail": "The game layer is off: ui.game is false in the settings document."}`, so a client can tell it from a job that does not exist. The review routes' deprecated aliases under `/world/quests/{job_id}/…` are review, not the game, and answer either way.

- `GET /api/v1/world` (read): `characters` (with `state`: idle, travelling, working, waiting, returning, defeated, recalled or following; the `job_id` it is drawn at; `stats`; `idle_too_long`; `station`, `can_quest` and `quest_template`, from its agent row's `station` and `quest_template`, where `quest_template` is `null` for a task that names no template), `parties` (jobs out now and back in the last three minutes: `leader`, `party`, `working`, `lead_id`, `stuck`, `failure`; a defeated one also its `error_code` and `error_message`, the message as the job stored it, at most 2,000 characters; a waiting one held by a spent account its `account_wait`: `provider`, `reason`, `until`, `model`, `agent`, `chosen`), `quests` (the board: each proposal with `level` 1-126, `verb`, `creature`, `leader`; a proposal judged [slop](glossary.md#slop) is a `slop` lead: verb `Clean up`, creature `slop_ooze`, leader `slopmaster`), `dungeons` (one [Slop Dungeon](glossary.md#slop-dungeon) per repository and area with open slop or recent cleanups: `repo`, `area`, `score` 0-100, `open`, `cleaned` in the last 30 days, and `meter`, its [Slop-O-Meter](glossary.md#slop-o-meter) reading `{score, level, name, provisional, computed_at}` or `null`; an area at Spaghetti Bolognese or worse has one even with no open slop; worst first), `inbox` (finished quests a person sent, or that brought back a pull request, not yet judged, each with its `failure` and `error_code`), `loot`, `recent`, `regions`, `frontier`.
- `GET /api/v1/lead-kinds` (read, any signed-in caller, the game on or off): `{"kinds": [...]}`, every kind of work on offer from the one lead-kind catalogue in `embry0/services/lead_kinds.py`, in its order, each with its plain names: `id`, `label` (one, as a badge says it), `plural` (several, as a filter says them), `about` (what it is) and `found_by` (what brings it in), and `lead`, true for a kind a finder, the scout or a knowledge map stores as a lead (`GET /api/v1/leads`). The dashboard names each kind from it (the quest board, the lead dialog, the map and the Decisions page's kind filter), and falls back to the kind's id when it is not served. The game's words for a kind (its verb, creature, leader and level) are not served here: each quest of `GET /world` carries its own. It changes only with a release: `Cache-Control: private, max-age=300`.
- `GET /api/v1/world/characters/{agent_type}` (read): the character, its `stats` and its `quest_log` (each job it ran in: outcome, pull request, its share of cost and time, `rating`, `verdict`).
- `GET /api/v1/world/quests/{job_id}` (read): the scroll: `report`, `failure`, `error_code`, `error_message`, `pr` (files, additions, deletions, from the forge when it answers in time), `merge_approval`, `verification`, `party`, `fallbacks` (the runs that ran on a [provider fallback](providers.md#provider-fallback) model: `agent_type`, `model`, `instead_of`, `provider`, `reason`, `until`, `runs`), `account_wait` (what a paused quest waits for, as on its party; `null` otherwise), `work_nature` (the slopometer's verdict on the job: `nature` bug, slop or noise, `slop_score`, `kinds`, `evidence`, and a Slopmaster cleanup's `cleanup` `{added, removed}`; `null` when unclassified), `xp` per character and skill (a slop cleanup's pull request is the Slopmaster's, and its merge adds `cleaned` experience), `cost_usd`, `seconds`, `evaluation`. A `failure` anywhere is the reason in words; an account failure (a spent usage window, a rate limit, a refused token) quotes the provider's own words when the job kept them (`the LLM account it ran on refused it: weekly limit · resets ...`).
- The review routes that were here, `/api/v1/world/quests/{job_id}/evaluation`, `/send-back`, `/reject`, `/run-again` and `/dismiss`, are [a job's review routes](#reviewing-a-job) now; the old paths are deprecated aliases, removed in 0.2.0.

## Run with

Every route that starts agent work takes an optional `run_with`: `{"model": "<model id>", "credential_id": "<stored LLM key>"}`, either or both ([the design](superpowers/specs/2026-10-25-run-with-design.md)). Every agent of the job runs the model, except one the request names itself in `agent_models`; the key serves its provider for the job ([precedence](credentials.md)). Leaving it out is the usual run.

- Taken by `POST /jobs` (every pipeline), `POST /issues/{id}/triage`, `POST /cases/{id}/accept`, `POST /proposals/{id}/accept`, `POST /repos/{repo}/-/setup/propose`, `POST /standards/{owner}/{kind}/audit/{repo}`, `POST /orgs/{owner}/context-audit/run`, `POST /orgs/{owner}/actions` (onboard) and `POST /watcher/run`.
- Refused with 422, before anything starts, when the model is unpriced or disabled, the key is not a usable LLM key, it is not bound to the repository, its owner or the global pool, or it is not of the model's provider.
- The job's `pipeline_config.run_with` says what was chosen (`model`, `credential_id`, `provider`, `credential_label`); the job page shows it. embry0 writes it from the checked `run_with`: `POST /jobs` refuses a `pipeline_config` that sets it (422), as it refuses `proposal_id` and `areas_proposal_id`, the proposal an onboarding job or a map of areas delivers to.
- `GET /api/v1/run-with/keys?repo=` (read): the keys a job on `repo` may use, `{"keys": [{"id", "label", "provider", "scope", "status"}]}`, each once from its most specific binding (`repo`, `owner`, `global`). Without `repo`, the global ones; a key with a repository allowlist must name one of its repositories, and is refused (403) without one. Never a secret. To a key with a repository allowlist, a `run_with` key that is neither its own nor one of these, for a repository its list covers, answers as a key that does not exist ([Repository allowlist](#repository-allowlist)).

## Runtime configuration

```bash
# Budget controls: the settings document's `budget` section (admin, a key with no repository allowlist)
curl http://localhost:8200/api/v1/config/settings/effective
curl -X PATCH http://localhost:8200/api/v1/config/settings/budget \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"max_budget_per_job_usd": 25.0}'

# Context injection
curl http://localhost:8200/api/v1/config/context
curl -X PUT http://localhost:8200/api/v1/config/context \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"system_context": "Use TypeScript strict mode."}'

# Model providers (admin): the fallback order (docs/providers.md)
curl http://localhost:8200/api/v1/config/provider
curl -X PUT http://localhost:8200/api/v1/config/provider \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"fallback_models": ["grok-4.7", "custom/my-model"]}'

# How many calls each of the operator's model servers takes at once (admin):
# the settings document's local_models section (docs/providers.md#local-models)
curl -X PATCH http://localhost:8200/api/v1/config/settings/local_models \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"max_runs": 2}'

# The model background features run on (admin): the settings document's
# background_models section, one key changed (docs/providers.md#background-models)
curl -X PATCH http://localhost:8200/api/v1/config/settings/background_models \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"default": "custom/my-model", "scout": false}'

# Sandbox profiles
curl http://localhost:8200/api/v1/sandbox-profiles
curl -X POST http://localhost:8200/api/v1/sandbox-profiles \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"name": "java-17", "base_image": "embry0-sandbox-java:17", "memory": "12g"}'

# OpenRouter's live model list: read it now (admin); it is read daily by itself
curl -X POST http://localhost:8200/api/v1/config/providers/openrouter/catalog/refresh \
  -H "X-Requested-With: XMLHttpRequest"
# -> {"source": "live", "models": 380, "fetched_at": "...", "skipped": {"batch": 74, ...}, "last_error": null, ...}

# The provider catalogue (docs/providers.md#changing-the-catalogue): read it (any key),
# replace the deployment's overlay (admin, no repository allowlist), its changes and undo
curl http://localhost:8200/api/v1/config/providers/catalog
curl -X PUT "http://localhost:8200/api/v1/config/providers/catalog?dry_run=true" \
  -H "Content-Type: application/yaml" -H "X-Requested-With: XMLHttpRequest" -H 'If-Match: "3"' \
  --data-binary $'providers:\n  deepseek: {enabled: true}\n'
curl http://localhost:8200/api/v1/config/providers/catalog/revisions
curl -X POST http://localhost:8200/api/v1/config/providers/catalog/revisions/12/undo -H "X-Requested-With: XMLHttpRequest"
```

`GET /api/v1/config/providers/catalog` answers `{"yaml_text", "data", "generation", "updated_by", "updated_at", "catalogue", "in_force", "in_force_generation", "refused", "notes", "text_not_read_again"}` with `ETag: "<generation>"`: the overlay as written and its values in force, who changed it last (shown as [the audit log's rule](#who-changed-something-outside-the-audit-log) says), and the catalogue this process runs on (the shipped one with the overlay merged in). `in_force` is `whole`, `in_part` (at the process's start, every part of the stored overlay this release takes) or `earlier` (the overlay of `in_force_generation`, kept when a later one this release refuses part of was written while it ran); `refused` lists, in the 422 shape, each part left out, and each model or provider default a left-out price leaves unpriced (`withheld`); `notes` names each model a release dropped that the overlay keeps as the deployment's own, at its own prices ([providers.md](providers.md#changing-the-catalogue)). The values in force are those the text reads to with this release when a number in exponent form, stored as text by an earlier release, is all that differs from the stored ones, and the stored ones otherwise; `text_not_read_again` is then `{"reason", "problems"}`, the reason `unreadable`, `differs` or `refused` and the problems in the 422 shape, and null when the text is what is in force. Everything it answers is readable by every key, comments and reasons included: keep secrets out of the catalogue. `?format=yaml` answers the overlay's text alone; `GET .../catalog/shipped` the shipped catalogue as YAML. `PUT` takes the whole overlay as YAML, with `?reason=`, `?source=person|file`, `?dry_run=true` (stores nothing, answers `{"dry_run", "generation", "changed", "diff"}`) and `If-Match`; it answers `{"generation", "revision_id", "changed", "diff"}`, with `revision_id` null when the text is the one stored. It is refused by a 422 listing every problem as `{loc, type, msg}`, never a value (a model in use that the change takes out is `type` `in_use` at `references.<where>`), by a 413 past 256 KiB, and by a 409 when `If-Match` names another generation. `GET .../revisions` (`?limit=` 1 to 100) lists the changes newest first, each `{"id", "actor", "source", "reason", "created_at", "undoable", "why_not"}`; `GET .../revisions/{id}` adds `before_text` and `after_text`; `POST .../revisions/{id}/undo` puts back what the newest change replaced (409 for any other, 422 when that text no longer makes a catalogue) as a change with source `restore`. A write and an undo are audited as `provider_catalogue.updated` and `provider_catalogue.change_undone`; the one-time import of the environment as `provider_catalogue.bootstrapped`; a stored overlay this release refuses part of as `provider_catalogue.refused`, once a generation in each process.

`GET /api/v1/config/models` lists every model a provider offers with its `enabled`, `tool_calling` and `pricing_usd_per_mtok`. OpenRouter's entry lists its [live model list](providers.md#openrouters-live-model-list), each model with its `name`, `vendor` and `context_length` too, and carries `catalog`: where the list comes from (`source`: `live` or `static`), when it was read, what it left out by reason, and the last failed read.
`PUT /config/provider` takes any subset of its fields, and refuses one it does not know with a 422 naming it, as `PUT /config/integrations`, `PUT /config/context`, `PUT /config/context/repos/{repo}` and `PUT /config/budget` do (#750). `local_max_runs` moved to the settings document's `local_models` section as `max_runs` (#174): a request that sends it, with any value, `null` included, is refused with a 422 naming where it went, and `GET` no longer answers it. `watcher_local_model` moved to the settings document's `background_models` section (#164): a request that sends it, with any value, `null` included, is refused with a 422 naming where it went, and nothing of it is stored; `GET` no longer answers it. Every other field takes `null` as "leave it as stored".

**Deprecated: `GET` and `PUT /api/v1/config/budget`.** The fleet budget is the settings document's `budget` section ([configuration.md](configuration.md#settings-document)); its five keys keep the names this route used. Until 0.2.0 the route stays, marked `deprecated` in the OpenAPI schema: `GET` answers the section's values of `max_budget_per_job_usd`, `daily_cap_usd`, `monthly_cap_usd`, `rate_limit_per_author_per_hour` and `overrun_mode`, and `PUT` sets the keys it is given as `PATCH /api/v1/config/settings/budget` does, with every rule of that route: the admin tier (it took any write key before), a key with no repository allowlist, a revision with source `person` and reason `PUT /config/budget`, and a `settings.updated` audit row (it wrote `budget_config_updated`, a name that older rows keep and that a filter by `settings.updated` finds). Its own checks stay too: a cap above 0 and a rate limit of 1 or more, so this route still cannot lift one; the section takes `0` for no limit. 0.2.0 removes it, so move a client to `/api/v1/config/settings` now.

## Settings document

The deployment's operator policy, one section per feature, and a layer of it per organization and per repository that sets its own ([configuration.md](configuration.md#settings-document)). Reads take any key; writes take the admin tier, and a key without a repository allowlist except for a repository's layer, which takes a key whose allowlist covers that repository. Who changed it (`updated_by`, a revision's `actor`, a key's `set_by`) follows [the audit log's rule](#who-changed-something-outside-the-audit-log).

```bash
# The stored document: {scope, yaml_text, data, schema_version, generation, updated_by, updated_at, sections,
#                       settable, unknown_sections, unknown_keys, managed_by, allowlist_covers}
curl http://localhost:8200/api/v1/config/settings
curl http://localhost:8200/api/v1/config/settings?format=yaml      # the text alone; ETag: "<generation>"

# Replace it (YAML keeps its comments; a JSON object is stored as the YAML it dumps to)
curl -X PUT http://localhost:8200/api/v1/config/settings \
  -H "Content-Type: application/yaml" -H 'If-Match: "3"' \
  -H "X-Requested-With: XMLHttpRequest" \
  --data-binary @settings.yaml
# -> {"generation": 4, "revision_id": 12, "changes": [...], "unknown_sections": [], "unknown_keys": []}
#    revision_id is null when the text was unchanged: nothing was recorded

# What it would change, storing nothing
curl -X PUT "http://localhost:8200/api/v1/config/settings?dry_run=1" ... --data-binary @settings.yaml
# -> {"would_change": true, "text_diff": "--- stored\n+++ proposed\n...", "changes": [...],
#     "unknown_sections": [], "unknown_keys": []}

# Change some keys of one section and leave the rest as stored, comments included; null takes a key out
curl -X PATCH "http://localhost:8200/api/v1/config/settings/asks?reason=office%20hours" \
  -H "Content-Type: application/json" -H 'If-Match: "4"' \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"remind_hours": 12, "hours": null}'
# -> {"scope": {...}, "generation": 5, "revision_id": 13, "changes": [...], ..., "managed_by": null}

curl http://localhost:8200/api/v1/config/settings/effective   # every key: value, default, source, set_by, env, ...
curl http://localhost:8200/api/v1/config/ui                   # the ui section in effect: {"game": false, "home": "overview", "maps": false}
curl http://localhost:8200/api/v1/config/settings/schema      # JSON Schema of the document
curl http://localhost:8200/api/v1/config/settings/revisions   # newest first
curl http://localhost:8200/api/v1/config/settings/revisions/12
curl -X POST http://localhost:8200/api/v1/config/settings/revisions/12/undo -H "X-Requested-With: XMLHttpRequest"

# An organization's or a repository's layer: the same routes with ?owner= or ?repo=
curl "http://localhost:8200/api/v1/config/settings?owner=acme"
curl -X PUT "http://localhost:8200/api/v1/config/settings?repo=acme/widgets" \
  -H "Content-Type: application/yaml" -H 'If-Match: "0"' -H "X-Requested-With: XMLHttpRequest" \
  --data-binary @widgets.yaml
curl "http://localhost:8200/api/v1/config/settings/revisions?owner=acme"
curl "http://localhost:8200/api/v1/config/settings/effective?repo=acme/widgets"   # what acme/widgets reads
curl http://localhost:8200/api/v1/config/settings/layers      # every stored layer and the keys it sets
```

- **`text_diff`** is a unified diff as git writes it, one line per line. After the last line of a text with no final newline comes git's own line `\ No newline at end of file`, with no `' '`, `-` or `+` before it, and the hunk counts do not count it; a change of the final newline alone shows the last line removed and added.
- **A change** in `changes` is `{key: "<section>.<key>", before, after, set_before, set_after, effective_before, effective_after}`: `before` and `after` are the stored values (null when not written), `effective_*` what a loop reads, its default included (left out for `managed_by`, which no loop reads).
- **422** lists every problem in one response, each `{loc, type, msg}` with `loc` the path from the document's root, e.g. `{"loc": ["sample", "per_tick"], "type": "less_than_equal", "msg": "Input should be less than or equal to 20"}`. The rejected value is never echoed. Unknown sections and keys get a "Did you mean" when one is close; a YAML error is one entry with `loc: []` and its line and column.
- **The text** may not use aliases (`*name`) or merge keys (`<<`), write a key twice (in YAML or in a JSON body), nest too deeply, or hold the NUL character; each is a 422.
- **If-Match** takes the `ETag` a GET returned (`"<generation>"`), a list of them, or `*` for any. Comparison is strong: a weak tag (`W/"3"`) never matches. It is checked on a dry run too.
- **409** on PUT and PATCH when `If-Match` names no generation that is stored; on undo for any change but the newest, or once the stored text is no longer what that change wrote. **413** past 256 KiB: before the body is read when `Content-Length` says so, and as soon as a body sent without one (chunked) passes the limit.
- **Unknown parts.** `unknown_sections` and `unknown_keys` (`section.key`) list what a newer release wrote and this one does not know: kept while sent back exactly as stored, type included, as the stored text has it or as GET's `data` does; refused (422) when changed.
- **One section's keys.** `PATCH /config/settings/{section}` (with `?owner=` or `?repo=` for a layer) takes a JSON object of that section's keys, `{"remind_hours": 12}`, for a form field that changes one setting without sending the document. `null` takes a key out, so it reads its default, or for a layer what the layer inherits. The keys go into the stored text where they stand: a value on one line is replaced on that line, so a comment after it stays; one on several lines is replaced with its entry; a key taken out loses its own lines and the comments around them stay; a new key goes at the end of its section, and a new section at the end of the document. Where the text cannot be kept (a flow-style section such as `asks: {hours: 08-17}`, or a text that would not read back as the values meant), the whole document is written again from its values, as embry0's own environment import does: its first line says the comments were lost, and `settings_text_rewritten` is logged. Everything else is as for a `PUT`: admin only, with the same repository-allowlist rule per layer; the document the change makes is checked whole, so a value of another section that this release refuses refuses the change too (take it out first); a 422 lists every problem at its key, never its value, adding a section this release does not have (`unknown_section` at `[section]`), a key the section does not have (`extra_forbidden`, even when taken out, unless the document holds it: a key a newer release wrote is kept as stored, or taken out) and, for a layer, a key it may not set (`not_overridable`, even when taken out, unless the layer holds one); `If-Match` is checked the same way, on a dry run too, and without it the keys go into whatever is stored now, which loses no other change; the change is a revision with source `person` and `?reason=`, audited as `settings.updated`; `?dry_run=1` answers what it would change. A key already holding its value as the section reads it (`12` for a number stored as `12.0`, which keeps its text), a key taken out that is not written, and `{}` change nothing and record nothing. The answer is a `PUT`'s, with `managed_by` beside it, so the caller, which has not read the document, can say when it is kept in a file.
- **`managed_by`** is `"file"` when the document's top level says `managed_by: file` (it is kept in a file and stored with `embry0 settings apply`, `?source=file`), else null. The dashboard then shows the document read-only; the API refuses nothing for it, a change of keys included, which keeps `managed_by: file`. Any other value is a 422 at `["managed_by"]`, and a change to it is listed in `changes` with the key `managed_by`. The CLI and MCP tools over these routes are in [configuration.md](configuration.md#from-a-file-the-command-line-and-mcp).
- **The dashboard's read.** `GET /config/ui` answers the `ui` section's values in effect for the caller, `{"game", "home"}`, and nothing else. A key with a [repository allowlist](#repository-allowlist) reads the organizations its list covers, each one's layer over the deployment's document: `game` is true when it is for any of them, and `home` is the one those with the game on agree on, else the deployment's. Every other caller, every SSO session among them, reads the deployment's values ([ADR 0029](adr/0029-the-dashboards-organizations.md)). The game's routes, the Decisions page's words and the finished-job cards of `GET /asks/due` and `GET /asks/of` read it the same way. It has no history and no provenance, so it costs one check of the documents' write counters. The dashboard reads it before it draws its navigation and home page: a browser that read it before draws at once from the answer it kept and reads it again behind it, and a first visit waits for it at most 3 seconds (one try, no retry), then draws with the defaults. While `game` is false it opens on the Overview, whatever `home` says. Any signed-in caller may read it.
- **Effective.** `{generation, sections: [{name, summary, keys: [{key, value, default, source, not_imported, set_by, set_at, overridable, refused, description}]}], unknown_sections, unknown_keys}`. `source` is `default`, `document`, `bootstrap` (written by an import at a release's first start and not changed since) or `not_imported`: an organization's setting that moved from its own settings into a section and that its layer has not imported yet (while a failed copy is retried). `value` is then what its readers enforce meanwhile, and `not_imported` says from where, `{read_from, label}`: `organization` (its own settings); null for any other source. `refused` holds why a stored value is read as its default.
- **Revisions.** `{revisions: [{id, scope, what, actor, source, reason, created_at, undoable, why_not}]}`; `source` is `person`, `file`, `bootstrap`, `restore` or `upgrade`. One revision adds `before_text`, `after_text` and its `changes`. Undo answers like a PUT (`{generation, revision_id, changes, unknown_sections, unknown_keys}`) and is recorded with source `restore`; an old text today's sections refuse is a 422 whose first entry says "That earlier version is no longer valid."
- **Layers** (spec 2026-10-29). `?owner=<owner>` names an organization's layer and `?repo=<owner>/<name>` a repository's, on `GET` and `PUT /config/settings`, on `PATCH /config/settings/{section}` and on `GET /config/settings/revisions`; both at once is a 422. A layer is a document of the same shape, holding only what that organization or repository sets; a key takes the value of the most specific layer that sets it, and a layer replaces an inherited value whole. A layer may set only the keys its section lets that level set, listed per section in `settable` (and in the schema's `x-embry0-sections`); any other is a 422 `not_overridable` at its key. A value that is refused only together with what the layer inherits is a 422 at its key, or `conflicts_with_inherited` at the section when the refusal names a key the layer did not set. A layer of an organization or repository that is not registered is 404 to write, and to read while nothing is stored. A layer nobody wrote is generation 0, so `If-Match: "0"` creates it unless someone else did first. An empty text clears a layer; nothing deletes one. Revision ids are global: a revision answers its `scope`, and undo is authorized as a write to that document is; undo answers like a `PUT`, `scope`, `layers_refused` and `layers_refused_total` included. A write, its dry run and an undo answer `layers_refused`, `[{scope: {layer, owner, repo}, key, reason}]`: the values of the layers under the document that the change makes read as inherited, at most 100 of them, with `layers_refused_total` counting them all; each such value is also logged as `settings_layer_value_refused`, once per snapshot that reads it. A layer's write queues behind any write in progress to the documents it inherits from, and is checked against what they hold once it commits. A repository renamed with `REPO_RENAMES` since its layer was written still reads that layer: `?repo=` with the new slug opens it and lists its history, and its first change through the new slug moves it there, its write counter and its history with it, recorded as a revision with source `upgrade` (`what`: "No setting changed: moved from repository:<old slug>..."), so it no longer depends on the rename entry. A dry run or an unchanged write moves nothing. `GET /config/settings/layers` lists every stored layer: `{layer, owner, repo, stored_as, generation, updated_by, updated_at, keys}`, where `stored_as` is the old scope string a renamed repository's layer is still kept under (until its next change moves it), else null.
- **`allowlist_covers`** says whether the calling key's repository allowlist lets it write the document read, by the check a `PUT` of it, or a `PATCH` of one of its sections, makes: always true for a session, the master key and a key without an allowlist; for a key with one, true only on the layer of a repository its list covers. The admin tier is checked apart. The dashboard reads it to offer no write the key can only have refused.
- **Effective, for a layer.** `GET /config/settings/effective?owner=<owner>` answers as that organization reads every key, and `?repo=<owner>/<name>` as that repository does, its organization's layer included (an `owner` beside `repo` must be its owner, else 422). `source` is then also `organization` or `repository` when a layer supplies the value, each key adds `inherited`, the value it would have without the layer the view is of, and `layers`: `[{layer, owner, repo, set, value, set_by, set_at, settable, refused}]`, one per document in the view, most general first, where `refused` says why a stored value is not read. The answer adds `scope`.

## Skills

The skills agents load, and where they come from ([architecture](architecture.md#skills-store-and-mounts)). Reads need any authenticated principal; every mutation needs the `admin` tier and writes an audit row (`skill_source.created`, `skill_source.updated`, `skill_source.synced`, `skill_source.deleted`, `inline_skill.written`, `inline_skill.deleted`).

A skill is named `<plugin_name>:<skill>`, for example `superpowers:writing-plans`: the plugin name from its source's `.claude-plugin/plugin.json` (the source id when there is none), then the skill's directory or frontmatter name. A source is `git` (a public repository pinned to a tag, branch or commit), `path` (a directory inside the orchestrator container) or `inline` (the SKILL.md documents written through `/skills/inline`, published as the builtin `local` source). Two sources are builtin: `superpowers` (git, pinned in code) and `local` (inline).

| Endpoint | Tier | Body and answer |
|---|---|---|
| `GET /api/v1/skills` | read | The catalog, sorted by name: `[{name, source_id, description, available, status}]`. `available` is true when the source is `ready` and enabled; `status` is the source's, or `disabled` |
| `GET /api/v1/skills/sources` | read | Every source row (`id`, `kind`, `url`, `ref`, `resolved_sha`, `plugin_name`, `skills`, `status`, `error`, `enabled`, `is_builtin`, `synced_at`, ...) plus `syncing` |
| `GET /api/v1/skills/sources/{id}` | read | One source; 404 when there is none |
| `POST /api/v1/skills/sources` | admin | `{id, kind, url, ref, enabled}` with `kind` `git` or `path`; 201 with the row in `pending`, and a sync starts in the background. 422 for a refused source (`kind: inline`, which only the builtin `local` source is, `id` not `^[a-z][a-z0-9-]{0,39}$`, a git url that is not `https://`, carries credentials, or names an IP literal or a local name, a relative path, any `credential_id`); 409 when the id exists |
| `PATCH /api/v1/skills/sources/{id}` | admin | `{ref?, enabled?}`; a `ref` change starts a sync. 403 for a `ref` on a builtin (its pin is in code); 422 for a `ref` on a non-git source |
| `POST /api/v1/skills/sources/{id}/sync` | admin | 202 `{"id", "status": "syncing"}`; 409 while a sync of that source runs |
| `DELETE /api/v1/skills/sources/{id}` | admin | Removes the row and its store directory. 403 for a builtin; 409 with `agents` and `templates` naming what still references its skills |
| `GET /api/v1/skills/inline` | read | The inline skill rows: `name`, `description`, `body`, `created_at`, `updated_at` |
| `PUT /api/v1/skills/inline/{name}` | admin | `{description, body}`, upsert; `body` is the SKILL.md content below the frontmatter, at most 64 KiB. Re-syncs `local`. 422 for a name not `^[a-z][a-z0-9-]{0,63}$` |
| `DELETE /api/v1/skills/inline/{name}` | admin | Re-syncs `local`. 409 with `agents` and `templates` while anything references `local:<name>` |

```bash
# Add a pinned public skill repository; it answers "pending" and syncs in the background
curl -X POST http://localhost:8200/api/v1/skills/sources \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"id": "team", "kind": "git", "url": "https://example.com/acme/skills.git", "ref": "v1.2.0"}'

# Write a skill in place; agents name it local:release-notes
curl -X PUT http://localhost:8200/api/v1/skills/inline/release-notes \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"description": "Write release notes from merged PRs", "body": "# Release notes\n\nList each merged PR ..."}'
```

A sync failure never fails the request that started it: the source shows `status: error` and the redacted message in `error`, and the tree it had stays in the store. A sync clones or copies into a staging directory and renames it into place, so a sandbox created mid-sync sees the old tree or the new one.

**Validation and effective skills.** `POST /agents`, `PUT /agents/{type}`, `POST /agents/{type}/skills/{name}` and template saves check only the names the write adds: every name on a create, and on an update only the names the stored agent or template does not have yet, so names already saved keep saving even while the catalog is empty. An added name no source knows is a 422 that names the closest known names. A known name whose source is pending, disabled or in error, or a name prefixed by such a source before its first sync lists it, is accepted, and the response lists it in `warnings`; these write responses always carry `warnings`, empty when there is nothing to say.

**Repository skills.** A name without a colon, for example `commit-standard`, is a skill the target repository ships under `.claude/skills`. The catalog cannot list those, so such a name is never checked, never warned about and never an orphan: every write accepts it, and it passes through to the agent's allowlist as written. List it whenever the agent's effective skills are non-empty and it should keep loading.

An agent runs with its *effective* skills: the definition's list, then the template node's delta (`config.skills`), then triage's (`pipeline_config.agent_skills[<type>]`), which only narrows: it removes, and adds nothing the list does not already allow (`triage_skills_not_granted`). The one exception is a skill the agent's `triage_may_add_skills` names, and only from a source the list already loads, so no new source's plugin loads from triage. A triage request that leaves no skill (`[]`, `{"remove": "*"}`, or removing every skill) hides every skill, the repository's own included. A delta is `{"add": [...], "remove": [...]}` with `remove` applied first, or `"remove": "*"` to drop everything before the adds; a bare list is the older replace form, read as `{"add": list, "remove": "*"}`. When the effective list is non-empty it is an allowlist, so a skill the target repository ships under `.claude/skills` loads only when it is listed too; when it is empty, the repository's own skills load unfiltered.

## Tools

`GET /api/v1/tools` (read) lists the tool names an agent definition can name, as `[{name, source, description}]`: the Claude Code builtins under `source: "builtin"` (`Read`, `Write`, `Edit`, `Bash`, `Glob`, `Grep`, `WebFetch`, `WebSearch`, `NotebookEdit`, `Agent`), each registered browser backend's MCP tools under `source: "mcp:<backend>"` (`embry0/workflows/qa/browser_backends.py`), and the log tool under `source: "mcp:context"`. `Task`, the subagent tool's older name, is still accepted and runs as `Agent`. An agent definition may list only these and the `mcp__<server>__<tool>` tools of its own `mcp_servers`. `POST /api/v1/agents` answers any other name with a 422 that names it, and so does `PUT /api/v1/agents/{type}`, which checks the whole list, names already stored included, whenever it changes `tools` or `mcp_servers`. A tool a pipeline template node names outside the catalog is dropped when the agent runs, before triage narrows the list, and logged (`agent_tools_dropped`); triage (`agent_tools`) only narrows, so it adds no tool at all. Claude Code's other tools are not offered to agents; `Monitor`, `Workflow` and `EnterWorktree` are withheld from the CLI outright.

## Agents

Agent definitions: the model, tools, skills and prompt each agent type runs with, and how it looks on the dashboard. Reads need any authenticated principal; every mutation needs the `admin` tier.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/agents` | read |
| `GET /api/v1/agents/{type}` | read |
| `POST /api/v1/agents` | admin |
| `PUT /api/v1/agents/{type}` | admin |
| `DELETE /api/v1/agents/{type}` | admin; 403 for a builtin |
| `POST /api/v1/agents/{type}/reset` | admin |
| `POST /api/v1/agents/{type}/skills/{name}` | admin |
| `DELETE /api/v1/agents/{type}/skills/{name}` | admin |

**Identity.** Every definition carries four identity fields, which `POST` accepts, `PUT` changes and both reads return:

| Field | Default | Rule |
|---|---|---|
| `display_name` | `""` | At most 60 characters; empty shows the slug |
| `avatar` | `golem` | One of the roster ids |
| `color` | `slate` | One of the palette ids |
| `tagline` | `""` | At most 140 characters |

The roster, the palette and the builtins' own values are in [`docs/contracts/identity.json`](contracts/identity.json), written from `embry0/agents/identity.py`; an id outside them is a 422 that lists the allowed ones. These columns are not nullable, so a `PUT` that sends one as `null` is a 422. `POST /agents/{type}/reset` restores a builtin's identity with the rest of the row.

**Null on `PUT`.** A field left out of a `PUT` keeps its value. `null` clears only `execution_mode` and `auth_mode` (the agent inherits its mode again, as the agent form's *inherit* and the MCP `agent_update` tool's `clear_execution_mode` and `clear_auth_mode` do) and `quest_template` (below). For any other field it is a 422 naming the fields, `"<field>, ... cannot be null"`, and nothing is written: `[]` empties `tools`, `skills` and `triage_may_add_skills`, `""` empties `system_prompt`, and `{}` empties `mcp_servers`.

**In the guild.** Two columns say how the [guild](world.md) treats the agent (#167), which `POST` accepts, `PUT` changes, both reads return, and the MCP tools `agent_create` and `agent_update` take; the agent form edits them under *Guild*:

| Field | Default | Rule |
|---|---|---|
| `station` | `desk` | Where the guild hall draws it when it is home: one of the `stations` in [`docs/contracts/identity.json`](contracts/identity.json) (`desk`, `anvil`, `lectern`, `alchemy_table`, `map_table`); not nullable |
| `quest_template` | `null` | The task the guild can give it: `null` gives none (it works only inside another job), `""` a task that names no template (triage picks the route; only a coding agent's, `developer` or `slopmaster`, since that route's coding step is theirs), a name a task that runs that template; at most 100 characters |

A value outside these is a 422 naming the field, and so is a `quest_template` that names no pipeline template (`quest_template: no pipeline template named '...'`), or `""` for an agent without the `coder` role. Only a value the write changes is checked: the form sends every field, and a stored task whose template was deleted since does not stop the agent's other fields from saving. A task whose template is deleted is no task: the guild stops offering it; renaming the template moves every task that names it, in the same transaction. The reads return `coding_agent`, read-only: whether the developer node runs the agent (its row holds the `coder` role, #395), so it can take a task that names no template. `PUT` with `station: null` is a 422; `quest_template: null` takes the task away, which MCP `agent_update` sends as `clear_quest_template=true`. Each builtin's values are its seed's, the same the guild drew by name before (`POST /agents/{type}/reset` puts them back): the developer at the anvil with a task naming no template, the reviewers and the interrogator at lecterns, QA and kintsugi at the alchemy table, research, analysis, ops, the area mapper and blast-radius at the map table, and every specialist, research, analysis, ops and the Slopmaster with a task that runs its own template.

**Definitions no job runs.** Each definition carries `runs_in_jobs`, read-only: false only for the brief writer's voices, `proposal-brief` and `job-brief` ([briefs](configuration.md#proposal-and-job-briefs)). Such a definition is no template step, no per-agent model of a job, and no character of the guild; its model is not read. `PUT` refuses its `system_prompt` with 422 when it defines one of the answer's keys (a quoted key and a colon, such as `"title": ...`): the format is embry0's. A voice may name JSON or quote a word.

**Tools at run time.** A definition whose `tools` is empty has no tools: the CLI offers it none and the hook allows none. Only a definition that names no tools at all (null, which the API never writes) runs with its agent type's default tools. A template step's `tools`, which an operator wrote, replaces the definition's. Triage's `pipeline_config.agent_tools` only narrows that list: a tool it lacks is not added and is logged as `triage_tools_not_granted`, and a list triage empties, or a value that is not a list, keeps only the read-only tools (`Read`, `Glob`, `Grep`) the list had, which may be none (`agent_tools_emptied`, `triage_tools_malformed`). `POST` and `PUT` answer an agent that jobs run with an empty `tools` with a warning in `warnings`: it runs with no tools and finishes with text only. Triage's `pipeline_config.system_prompts` is ignored and logged as `triage_system_prompt_ignored`, with the agent's name only.

**Skills triage may add.** `triage_may_add_skills` lists the skills triage may add to the agent for a job, as `source:skill` names (each part lowercase letters, digits, `-` and `_`, the skill also `.`, up to 64 characters), each once, at most 20. Triage adds one only from a source the agent's own skills already load, so the list can never make triage load a new source or its plugin. The built-in developer's names `superpowers:brainstorming` and `superpowers:writing-plans` (`POST /agents/developer/reset` puts them back); every other agent's is `[]`, which lets triage add none. A malformed list is a 422 naming the field, `null` on `PUT` is a 422, and a name whose source the agent's skills do not load is accepted with a warning that triage can never add it. The triage prompt's "Skill selection for the developer" offers the developer's names that triage would be granted, and is left out when there are none. The MCP tools `agent_create` and `agent_update` take the field; the agent form edits it under *Skill packs*.

**MCP servers.** A definition's `mcp_servers`, and the servers embry0 adds for one run (the QA browser backend, the log tool), are the only MCP servers its agent runs with. Triage cannot add or replace them: a `pipeline_config.mcp_servers` in its decision is ignored and logged as `mcp_servers_ignored`. A server the CLI starts as a command (`"type": "stdio"`, an entry with no type, or any entry with a `command`) is kept only when the agent's tools as the operator gave them (the definition's, or the template step's) include `Bash` or `Monitor`, whatever triage narrows them to; otherwise it is dropped and logged as `mcp_servers_dropped`, unless it is exactly the log tool's server. The QA browser servers are dropped too: an agent with browser tools and no shell tool runs without its browser. `POST` and `PUT /agents` answer such an agent with a warning, and a template save answers one for a step whose tools leave its agent so ([Pipeline templates](#pipeline-templates)). An `http` or `sse` server without a `command` is kept either way. The CLI starts no server of the workspace's `.mcp.json` or of a skill source.

**MCP server values are masked to most readers.** `GET /agents` and `GET /agents/{type}` give an agent's `mcp_servers` as stored only to an admin without a repository allowlist (an admin session, the master key, an admin-scope key without a list): the callers that change agents. Every other caller reads as `****` every value under `env` and `headers` (in any case, numbers and booleans included) and under any key named like a credential (a name holding `auth`, `bearer`, `cookie`, `session`, `pass`, `pwd`, `private`, `secret`, `token`, `key`, `credential` or `dsn`, in any case: `Authorization`, `cookie`, `client_secret`); in every other string a URL's userinfo and each query parameter named like a credential (`?auth=`, `&session_id=`), and in a string holding a JSON object or array (`--config '{"token": "…"}'`, `--settings={…}`) the values these rules mask in it, the string written out again; and in `args` the value of a header flag (`--header VALUE`, `--header=VALUE`, `-H VALUE`) and of a flag named like a credential or `-p` (`--api-key VALUE`, `--bearer=VALUE`, `--pwd VALUE`). The keys and list items stay, so the shape is the same (`embry0/api/agent_server_values.py`). What cannot be told from its place is not masked: a token passed as a bare positional argument, or one in a URL's path; keep such a credential in `env` or `headers`. A job's agent is given the servers as stored. A write may send the masked view back: a value that is exactly what the reader was shown for the stored one, at the same key, keeps the stored value (a list's items only while its other items stand where they stood, so a masked value never moves to a place where it reads in clear); a value that is exactly `****` with no stored value behind it is a 422 naming where (`mcp_servers.<server>.env.<KEY> holds a masked value with no stored value behind it: send the value itself`); a value edited from one shown masked that still holds `****` (a masked URL with its path changed) is a 422 naming where (`… was edited from a masked value and still holds the mask: send the value itself`), since what the mask stood for cannot be known; any other value that holds `****` among other characters is stored as sent.

**An agent's roles.** `POST /agents` and `PUT /agents/{type}` take `roles` (#395): `[]`, `coder`, `docs` or both (`PUT` with `roles: null` is a 422), with the guards of every agent write: an admin key or session, refused to a key with a repository allowlist. `coder` runs the agent's template step on the developer node: the job's branch, its pull request, salvage of unfinished work and the job's credit. `docs` lets a step that is no coder put files on the job's branch. Either makes the job's branch pushable from the first step that holds one to the job's end. A 422 naming `roles` refuses `coder` on one of the graph's own steps (`review`, `reviewer`, `qa`, `triage`, `output`), either role on a definition no job runs (a brief writer's voice), taking `coder` from `developer`, which codes every route that names no coder, and giving `coder` to an agent a saved template names next to another coder. Taking `coder` from an agent whose guild task names no template is refused too (`quest_template: ''`). An agent holding either role none of whose tools can change a file (`Write`, `Edit`, `Bash`, `Monitor`) is saved with a warning. Every change of an agent's roles, by a create, an update or `POST /agents/{type}/reset`, writes `agent.roles_changed` with the roles before and after, the roles before being the ones the write itself replaced. A reset that gives `coder` back to an agent a saved template names next to another coder is done, with a warning naming the template. `PUT /agents/{type}` for an agent that does not exist is a 404. The reads return `roles`.

**Agents in pipeline templates.** A template node's `agent_type` is one of the fixed node types (`triage`, `developer`, `slopmaster`, `reviewer`, `review`, `qa`, `output`) or the `type` of any agent definition, builtin or custom, that runs in jobs. An agent's `roles` (#395, on its row) say what a job lets it do beyond its tools: `coder` runs its step on the developer node, and `docs` lets a step that is no coder put files on the job's branch (triage, the reviewer and the context auditor hold it as seeded). A step whose agent has the `coder` role runs on the developer node: the developer, and `slopmaster`, as the builtin `slop-cleanup` template uses it; plan_route picks that template for a code job triage judged [slop](glossary.md#slop), unless the job named a template. Any other custom type runs on the generic agent node with its row's model, tools, skills and prompt; template and triage skill deltas apply to it like any other step. Saving a template that names a type with no row answers 422 (`unknown agent_type`), and so does one with more than one step whose agent has the `coder` role: a route has one coder, to which the review loop sends work back, and any number of `docs` steps. plan_route records each step's roles when it plans a job, so a later change of an agent's roles changes no job already planned; a template that has come to hold two coder steps since it was saved is skipped at plan time, as an invalid one is, and a copy of one (`POST /pipelines/templates/{id}/duplicate`) is made with a warning saying so. A coder's step asks its agent's row again when it starts: an agent deleted since, or one that no longer holds the role, fails the step with `ERR_AGENT_ROLE_REVOKED`, and the code's developer definition stands in only for a built-in agent. Deleting an agent that a saved template names does not fail the delete: at plan time the template is skipped with the `plan_route_template_invalid` log and the job runs the kind's default template.

**One skill at a time.** `POST /agents/{type}/skills/{name}` adds one skill and `DELETE` removes one, each returning the agent; adding a skill it already has, or removing one it does not, changes nothing and writes no audit row. Otherwise each writes `agent.skill_added` or `agent.skill_removed`. An unknown name is a 422 naming the closest known ones; a name from a source that is not ready is added and listed in `warnings`. `GET /agents/{type}` also returns `orphan_skills`: the agent's catalog-shaped skills that no source lists (repository skills are never orphans). They keep running, and a write that keeps them is accepted; only adding a name no source knows is refused. Builtin agents keep operator-added skills across restarts: the startup seeders write a builtin's skills only when they create its row, and `POST /agents/{type}/reset` returns them to the seed.

```bash
# Give the developer one more skill
curl -X POST http://localhost:8200/api/v1/agents/developer/skills/superpowers:writing-plans \
  -H "X-Requested-With: XMLHttpRequest"
```

## Progression

While the settings document turns the game layer off (`ui.game: false`), `GET /api/v1/progression` and `POST /api/v1/progression/rebuild` answer 404 with the same `detail` as [the world's routes](#the-world); the [content pack's](#progression-content-pack) routes answer either way, so the content can be prepared while the game is off.

`GET /api/v1/progression` (read tier) answers the account, its characters' skills and its achievements under the active content pack ([the design](superpowers/specs/2026-10-24-progression-and-achievements-design.md); the pack: [progression.md](progression.md#the-content-pack)): `{"account": {"xp", "total_level", "characters", "quest_points", "cloak_trim"}, "skills": [{"id", "name", "group", "cloak": {"base", "trim"}}], "characters": [{"agent_type", "level", "xp", "total_level", "best_skill", "tier", "gear", "capes", "rares": [{"id", "at"}], "quest_cloak", "skills": [{"stat", "xp", "level", "level_xp", "xp_to_next"}]}], "achievements": [...], "achievement_categories": [...], "quests": [...], "diaries": [...], "recent": [...], "computed_at", "rollup": {"through_day", "boundary", "built_at", "rebuilt_at"} | null, "pack": {"hash", "version", "timezone", "timezone_applied", "revision", "follows_default"}, "groups": [{"id", "name"}], "tiers": [{"id", "name", "from_level", "color", "gear"}], "rares": [{"id", "name", "art"}], "cloaks": {"quest": {"base", "trim"}}, "diary_tiers": [{"id", "name"}], "messages": {...}, "labels": {...}, "curve": {"max_level", "character_max_level"}}`. The fields after `rollup` are the pack's own names, colours, words and art, so the dashboard keeps no copy of them (`pack.version` is its schema version, `pack.revision` the stored version in effect, 0 while nothing is stored, and `pack.follows_default` whether it is the shipped default; see [Progression content pack](#progression-content-pack). `pack.timezone_applied` is the calendar the achievements were counted on: the pack's `timezone`, or `UTC` when Postgres does not know that zone, which only a pack stored before the write-time check, or a database whose tz data changed, can reach; any other failure of that query fails the read); `messages` and `labels` are templates the client fills, in the pack's one grammar: `{name}` is a value, `{name:,}` a number with thousands separators (`1,000`), and `{{` and `}}` literal braces; the texts the server fills (an achievement's `what_counts`, a quest's steps, reward and requirement, a diary task) use the same grammar. Every agent type, built-in or custom, is a character with the pack's skills (23 in the shipped pack; `skills` lists them in sheet order, each in its group). A run that ended without an error earns each of its tool calls in the skill its action category trains (`traces.skill_actions`, read from `tools_called` for runs before it; keys written before the categories are translated when read), and an outcome earns more: a merge, an opened pull request, a QA job, a finished review or triage, a context audit and its outdated claims, a question asked, a merge after a failure. Experience is recomputed from the jobs, traces and audit log at most once a minute, and at once when the pack changes; the days that ended more than 48 hours ago on the pack's calendar come from the rollup, where they were folded once, and the rest from the raw rows, which answers the same as reading every row ([progression.md](progression.md#how-experience-is-read)). `rollup` names the rollup the answer came from: `through_day`, the newest day it holds; `boundary`, the instant that day ended, from which every event counts at once; `built_at`, its last write; `rebuilt_at`, its last full rebuild. Work recorded more than 48 hours late for a day before `boundary` counts from the next rebuild, nightly at 03:00 on the pack's calendar, so at most a day later. `rollup` is `null` when the answer read every raw row: no rollup is built for the active pack yet (or the one stored was folded by another release), or a quest's reward moved into the folded days, and one is being written; a level follows the pack's curve (1 to 99 in the shipped pack), `level_xp` is where the current level starts, and `xp_to_next` is `null` at the top. A character's `level` is its one number from its five best skills, `floor(0.25 * (s3 + s4 + floor(s5 / 2)) + 0.325 * (s1 + s2))` over its skill levels best first (1 to 126 in the shipped pack). Its `total_level` is its levels added up, `best_skill` its highest level, `tier` the pack tier that level wears and `gear` the art step that tier draws (in the shipped pack `bronze` from 1, `silver` 15, `gold` 30, `platinum` 45, `diamond` 60, `obsidian` 75, `divine` 90). `capes` lists its skills at the top level, the most experience first (the first is the cloak it wears), and `rares` the rares its work earned, first earned first (in the shipped pack `paper-crown` for a merge on 25 December, `harvest-mask` for one on 31 October, `golden-paper-crown` for the first run of a new year, on the pack's calendar). `account.cloak_trim` is a completed quest that trims every cloak. The account's `xp` and `total_level` add up its characters'.

`achievements` holds the fifty entries of the achievement diary ([the design](superpowers/specs/2026-10-25-achievement-diary-design.md)), each `{"id", "name", "category", "kind", "icon", "what_counts", "flavour", "secret", "state", "tier", "tiers_reached", "value", "next_threshold", "thresholds", "unlocked_at", "latest_at", "evidence"}`, and `achievement_categories` their eight categories in page order, each `{"id", "name", "blurb"}`. Every metric is an outcome the whole account achieved (merged pull requests and how they merged, production errors found healed, issues finished, owner answers, outdated claims found and corrected, reviews and QA runs, changes the verification gate stopped, comebacks, character levels); nothing counts spend, runs or jobs started. A `tiered` entry has seven thresholds, Bronze to Divine, and `tier` names the highest reached; an `objective` has one, and `tier` reads `complete` once it is met. `state` is `unlocked` from the first tier, `discovered` before it, and `secret` for a secret entry before its first signal, which then carries `"name": "???"`, its `category` and nothing else. `unlocked_at` is when the first tier was crossed and `latest_at` the highest; `evidence` is `{"label", "url", "at"}` for the step that last moved the metric (a pull request, a repository, an error's title), or null. `recent` lists the latest 20 events, newest first: `{"kind": "level", "at", "agent_type", "stat", "level"}` for a level a character's skill reached, `{"kind": "agent_level", "at", "agent_type", "level"}` for its own level rising, `{"kind": "rare", "at", "agent_type", "id"}` for a rare it earned, `{"kind": "achievement", "at", "id", "name", "tier"}` for a tier unlocked, `{"kind": "quest", "at", "id", "name"}` for a quest completed and `{"kind": "diary", "at", "repo", "tier"}` for a diary tier completed.

`quests` holds the four quests, each `{"id", "name", "points", "reward", "state", "requirement", "requirement_met", "where", "steps": [{"text", "done_at"}], "completed_at"}`: `state` is `not_started`, `in_progress` or `complete`, `where` the repository or issue whose steps got furthest (of those equally far, the first by name), and a completed quest's XP reward is already in its characters' levels. The account's `quest_points` adds up the completed quests' points; every quest done gives the highest total level `quest_cloak: true`, and Divine Warden sets `cloak_trim`. `diaries` holds a diary per repository with at least one task done, furthest along first, each `{"repo", "tiers": [{"tier", "tasks": [{"text", "done_at"}], "completed_at"}]}` for `easy`, `medium`, `hard` and `elite`. An orchestrator that did not start the service answers 503.

`POST /api/v1/progression/rebuild` (admin tier) folds every closed day into the rollup again and answers once it is written: `{"action", "rollup": {"through_day", "boundary", "built_at", "rebuilt_at"}}`. Use it after a backfill of old merges or runs, which the nightly rebuild would otherwise add within a day. Reads go on meanwhile, from the rollup as it stands. The call first waits for a write of the same orchestrator already running. A full rebuild that started after the call arrived, in this or another orchestrator, counts as this one, and `action` is then `null` (or `advanced`, when a day closed since); one already running when the call arrived does not count, so the call rebuilds after it. Otherwise `action` is what the call wrote, `built` or `rebuilt`.

## Progression content pack

The pack every progression page reads ([progression.md](progression.md#changing-the-content), [the spec](superpowers/specs/2026-10-28-progression-pack-design.md)). One per deployment: a stored customised version, or the shipped default when nothing is stored or after a reset. Reads need any authenticated principal. Writes and the preview need the `admin` tier and a key without a repository allowlist, and write a `progression.*` audit row (never the text).

| Endpoint | Tier |
|---|---|
| `GET /api/v1/progression/pack` | read |
| `PUT /api/v1/progression/pack` (`?dry_run=1`) | admin |
| `GET /api/v1/progression/pack/default` | read |
| `GET /api/v1/progression/pack/default/diff` | read |
| `GET /api/v1/progression/pack/vocabulary` | read |
| `GET /api/v1/progression/pack/draft` | read |
| `PUT /api/v1/progression/pack/draft` | admin |
| `DELETE /api/v1/progression/pack/draft` | admin |
| `GET /api/v1/progression/preview` | admin |
| `POST /api/v1/progression/pack/draft/activate` | admin |
| `GET /api/v1/progression/pack/versions` | read |
| `GET /api/v1/progression/pack/versions/{version}` | read |
| `POST /api/v1/progression/pack/versions/{version}/restore` | admin |
| `POST /api/v1/progression/pack/reset` | admin |

- **`GET /progression/pack`** answers the pack in effect, `{"version", "follows_default", "schema_version", "hash", "text", "document", "based_on", "default_hash", "default_moved", "source", "reason", "created_by", "activated_at", "fallback", "draft_version"}`, with `ETag: "<version>"`. `created_by`, here and on the draft and the versions, follows [the audit log's rule](#who-changed-something-outside-the-audit-log). `version` is `0` while nothing is stored; `text` and `document` are the shipped default's while the deployment follows it. `fallback` lists, in the 422 shape, why a stored version is not in effect (the running release refuses it), in which case the shipped default is; null otherwise. `default_moved` is true when a customised pack was taken from a shipped default other than this release's. `?format=yaml` answers the text in effect alone: when a stored version is refused, that is the shipped default's text, and the header `X-Embry0-Pack-Refused` names the refused version (its own text is at `GET .../versions/{version}`). `GET /progression/pack/default` answers the shipped default, `{"text", "hash", "schema_version"}` or the text with `?format=yaml`; `GET .../default/diff` answers `{"based_on", "default_hash", "moved", "text_diff"}`, the unified diff from the default the active pack was based on to this release's (null when nothing moved or that default's text was not recorded). `GET .../vocabulary` answers the JSON Schema and every metric, quest kind, diary task kind, action kind and category, outcome source and art id with its parameters' schema, for editors.
- **Writes** take the pack as YAML (`application/yaml`, `text/yaml` or `text/plain`, stored as written, comments included) or a JSON object (`application/json`, stored as the YAML it dumps to), up to 256 KiB (413 beyond: before the body is read when `Content-Length` says so, and as soon as a body sent without one passes the limit). A pack that is not valid is a 422 in FastAPI's shape, one entry per problem, each `{"loc", "type", "msg"}` with `loc` the path from the document's root and the value never echoed: `{"detail": [{"loc": ["achievements", 3, "thresholds"], "type": "thresholds", "msg": "3 values; an objective has one, a tiered achievement one per tier (7)"}]}`. Besides the schema's own checks it refuses a key written twice (in YAML or in a JSON body), YAML aliases and merge keys, and a `timezone` the database does not know. Optional `?reason=` (500 characters) is kept with the version. `If-Match` names the version a write expects to replace, the `ETag` of the matching read (`"0"` for nothing stored; `*` matches any; a weak tag never matches); another is a 409.
- **`PUT /progression/pack`** checks and activates in one call (the CLI and MCP), with `?source=person|file`. A text equal to the one in effect records nothing. It answers `{"changed", "version", "previous_version", "source", "hash", "follows_default", "warnings"}`. With `?dry_run=1` it stores nothing and answers `{"would_change", "version", "hash", "sections", "text_diff", "warnings"}`: the top-level sections whose values change and the unified diff from the text in effect. `warnings` never block: an action category no skill is trained by, an agent a rate names that is not defined.
- **The draft.** `PUT /progression/pack/draft` stores the one draft, replacing any other under a new version number, and changes nothing anyone sees; `If-Match` names the draft it replaces. It answers `{"version", "replaced_version", "hash", "based_on", "sections", "warnings"}`. A draft records the active version it was saved over (`parent_version`). `GET` answers it with its `text`, the `sections` it changes, `problems` (non-null when the running release refuses it) and `stale` (the pack in effect changed since it was saved); `DELETE` discards it. `GET /progression/preview` answers `GET /progression`'s shape computed now from the whole history under the draft (both sides of `changes` from the raw rows, never from the rollup), plus `draft` (`{"version", "hash", "parent_version", "stale"}`), `active` (`{"version", "hash"}`) and `changes`: `{"characters": [{"agent_type", "before": {"level", "total_level", "xp"}, "after": {...}}], "account": {"before": {"total_level", "xp"}, "after": {...}}, "achievements_unlocked": {"before", "after"}}`, a side null where the agent is not a character. One preview runs at a time; another is a 429. `POST .../draft/activate` puts the draft live as a new active version, the newest, and uses the draft up (`If-Match`: the draft's version); it answers like `PUT`. A draft saved over an earlier version than the one in effect is a 409, so activating it cannot undo a newer activation unseen: preview it again, save it again over the pack in effect, then activate it.
- **Versions.** Every activation is a version; the newest 100 superseded ones are kept. `GET .../versions` lists them newest first without their text, each `{"version", "status", "follows_default", "schema_version", "based_on", "source", "reason", "created_by", "created_at", "activated_at"}` with `source` one of `person`, `file`, `restore`, `reset`, `upgrade`; `GET .../versions/{version}` adds its `text` (null for one that followed the shipped default). `POST .../versions/{version}/restore` is undo: that version becomes the active one again as a new version with source `restore` (422 when the running release refuses its pack). `POST /progression/pack/reset` makes the deployment follow the shipped default, as a new version with source `reset`; nothing is recorded when it already does. `?rebase=1` on either `PUT` records that the pack now takes in this release's shipped default, which clears `default_moved`.

```bash
# Check a pack file, then activate it
curl -X PUT "http://localhost:8200/api/v1/progression/pack?dry_run=1" \
  -H "Content-Type: application/yaml" -H "X-Requested-With: XMLHttpRequest" \
  --data-binary @my-pack.yaml
curl -X PUT "http://localhost:8200/api/v1/progression/pack?source=file&reason=translated" \
  -H "Content-Type: application/yaml" -H "X-Requested-With: XMLHttpRequest" -H 'If-Match: "0"' \
  --data-binary @my-pack.yaml
```

## Owner proposals

Work embry0 asks a repository's owners to start ([the design](superpowers/specs/2026-10-24-owner-proposals-design.md)). A chat assistant reads the feed through the MCP server, messages an owner, and answers with the owner's reply.

- `GET /api/v1/proposals?owner=&kind=&since=&include_held=` (read): `{"proposals": [{"id", "kind", "repo", "area", "owners", "title", "summary", "details", "action", "url", "created_at", ...}], "count"}`, newest first. `kind` is `case` (a watcher finding at stage `tracked` on an enabled stack), `issue` (an issue open with no job) or `finding` (one row of the findings table of a repository's newest context audit that finished its work, which adds `path`, `line`, `claim`, `fix` and `audit_job_id`; its id is a hash of the repository, file and claim, so the next audit finding the same thing asks nothing new. Once that audit's pull request merged, or another audit's merged after it started, the repository offers none until an audit that started after the merge finishes, and never an older audit's in their place: the pull request may have fixed any of them. One closed unmerged fixed nothing, and its findings are still offered; a newer audit that failed or is still running is passed over; a finding's fix job is no audit, so the audit before it is still offered once the fix job completes or its pull request merges, less the finding it fixes; see [context-audit.md](context-audit.md#findings-offered-to-owners)), or a lead embry0 found by itself, of a kind whose `lead` is true in `GET /api/v1/lead-kinds` ([leads](leads.md)), which adds `severity`, `effort`, `paths`, `labels`, `last_seen` and `source`. `area` is the part of a monorepo it is about, from the areas embry0 keeps for the repository ([areas](areas.md)), or `null`. A `case` the watcher judged with the slopometer adds `nature`, `slop_score` and `slop_kinds`; a slop one reads as a cleanup (its `summary` says slop, its `action` is the Slopmaster's cleanup). `owners` is that area's owners when it names some, else the repository's `owners` preference, else the users its `CODEOWNERS` names for `*` (teams skipped), read with its organization's credential and kept an hour. `owner` filters by GitHub login, without regard to case or a leading `@`.
- Each proposal also carries `brief` and `held` ([proposal briefs](superpowers/specs/2026-10-25-proposal-briefs-design.md)). `brief` is the proposal in plain words, `{"title", "problem", "fix", "size", "model", "written_at"}` (`size` is `small`, `medium` or `large`), written by a model in the background from what embry0 holds about it, or `null` until it is written or while it was written from an older version of the proposal. `held` is true for a `ticket` lead below its repository's `leads.ask_min` in the [settings document](configuration.md#settings-reference) (60 by default, an organization's layer may set its own), and for a proposal of a kind its repository's `leads.ask_severities` names whose severity that does not list (by default a weed, and a crack below `high`; [what reaches chat](leads.md#what-reaches-chat)): `GET /proposals` leaves held ones out unless `include_held=true`, so an assistant reading the feed does not ask them; they are still read, accepted, declined and snoozed by id.
- `GET /api/v1/proposals/{id}`: one proposal still asked; 404 once it is answered or has moved on (a case accepted on the dashboard, an issue triaged).
- `POST /api/v1/proposals/{id}/accept` (`{"by": "<login>"}`, 202): starts it through its kind's own path, `POST /cases/{id}/accept` or `POST /issues/{id}/triage`, or for a finding a context-audit job narrowed to its file that opens a pull request for that claim (whatever the organization's `context_audit_open_prs`: the owner asked for this one; refused 429 while the budget gate refuses). The answer is recorded only once the start worked, except a lead's: its yes is recorded before its job starts, taken back if the start fails, and names the job once it has one, so a lead never runs while still on offer (a knowledge map's removal records it the same way). A yes that names no job holds its lead for 15 minutes only (`HELD_YES_FOR`): when its start neither names a job nor takes the yes back (the take-back fails, the job cannot be named, the process dies), the lead is on offer again after that, even if a job it started still runs, and each such failure is logged at error level (`lead_yes_not_withdrawn`, `lead_job_not_named`, `lead_answer_not_finished`) with the lead's id and the job's when it has one. The response carries the `job_id`.
- `POST /api/v1/proposals/{id}/decline` (`{"by", "reason"}`) and `/snooze` (`{"by", "until"}`, a future time): it is not asked again, or not until `until`. Every answer is a `proposal.answered` audit row.


## Decisions

Every choice waiting on a person, a quest on offer or a quest to review, in one shape that the dashboard's cards and a chat's cards both render ([the design](superpowers/specs/2026-10-27-decisions-design.md)). Read only: the actions a decision lists stay on their own routes (owner proposals above, [a job's review routes](#reviewing-a-job), merge approvals).

- `GET /api/v1/decisions?stage=offered|done|all&owner=&repo=&include_held=true&limit=100` (read): `{"decisions": [...], "count"}`, the worst first (`bad`, `warn`, `good`, `info`), then the newest. Each is `{"id", "stage", "kind", "kind_label", "verdict": {"label", "tone"}, "title", "repo", "area", "at", "facts": [{"label", "value", "tone"}], "why", "yes_starts", "actions", "owners", "held", "assigned_to", "links", "details"}`.
  - `id` is `offer:<proposal id>` for a quest on offer (the owner proposals feed, with its brief) or `done:<job id>` for a quest to review (the world's inbox: finished in the last 14 days and not yet rated). Every quest to review is listed, however many wait, not only the newest 30 the world's inbox shows; the newest 30 read their pull request's changes (additions, deletions, files) from the forge, and an older one's `Pull request` fact gives only its number.
  - `kind_label`: a quest on offer reads its kind's name; a quest to review reads `Quest done`, or `Job done` while the settings document turns the game layer off (`ui.game: false`).
  - `verdict`: a quest on offer reads its severity, else its kind's name. A quest to review reads `Ready to merge` (checks passing, the merge recommendation is merge, every done-when item met), `Checks failing`, `Needs a look`, `Failed`, `Recalled`, `Merged`, `Closed` or `Report ready`.
  - `facts`: at most six, in a fixed order, with no empty ones.
  - A quest to review's `Checks` fact reads its merge approval's checks (`passing`, `failing`, `running`), else the job's [verification](verification.md) gate verdict: `verified` (`passed`, good), `verification failed` (`new_failures`, bad), `no new failures, some unstable` (`unstable`, warn) or `could not verify` (`error`, warn). A verification that ran no test (`not_configured`, `no_matching_targets`) adds no fact.
  - `actions`: on offer `start`, `decline`, `later`, `send_to`; to review, what the quest allows (`merge`, `send_back`, `reject`, `run_again`, `good`, `bad`, `dismiss`), then `send_to`.
  - `links`: `proposal` and `url` on offer; to review, `job`, `pr` and `merge_approval` when there is one, and `areas_map`, the map a map of the repository's areas left waiting for a person ([areas](areas.md#map-areas)), which the card links to while it still waits: gone once it is applied, rejected or retired.
  - `owner` keeps the quests on offer an owner owns: `github:<login>`, `gitlab:<username>`, or a bare GitHub login; each quest's bare owners are read on its repository's organization's forge; `include_held=false` leaves out what a chat does not ask.
- `GET /api/v1/decisions/{id}`: one decision by its id; 404 for an answered proposal or an unknown job.

## People

Who embry0 asks and names as an owner, whether or not they sign in (#179, [the design](superpowers/specs/2026-11-23-people-and-agent-questions-design.md)). A person is `{"id", "name", "email", "user_id", "timezone", "hours", "weekdays", "disabled", "identities", "updated_at"}`; an identity is `{"kind", "value"}`, a login on a forge (`github`, `gitlab`) or a handle in a chat (`telegram`, `slack`, `teams`, `discord`), one person's per kind whatever its case. `hours`, `weekdays` and `timezone` take the [`asks` section](configuration.md#settings-document)'s grammar. Operators and admins read; admins write. People are the deployment's: a key with a [repository allowlist](#repository-allowlist) reads nobody and writes nothing.

- `GET /api/v1/people` (`?include_disabled=true` for the disabled too): every person by name, as `{"people", "count"}`.
- `GET /api/v1/people/suggestions`: who could be added, since embry0 adds nobody by itself: `users`, each user who signs in with no person (`{"user_id", "email", "name"}`), and `owners`, each owner embry0 keeps (a repository's `owners` preference, an area's owners) that nobody holds on its forge, as [the asks read it](#asks): `{"forge", "login", "repos"}`, with the repositories that name it. A named owner (`github:<login>`, `gitlab:<username>`) is on its own forge, a bare one on its repository's organization's (#181). Nobody means no person. An owner read from `CODEOWNERS` is not listed. `teams` (question cards, [docs/teams.md](teams.md#people-and-their-teams-accounts)) holds `unlinked`, each checked Teams account the app is installed for that no person holds (`{"conversation_ref", "entra_object_id", "email", "name", "role", "personal_chat", "installed_at"}`, the email, name and directory role, `user` or `guest`, as Teams gave them; `personal_chat` is false when the account installed the app in a chat that is not its personal chat with the bot by its id, an account nothing links); `unreachable`, each person not reachable in Teams (`{"person_id", "name", "email", "asked_at", "problem"}`: the install was refused, with `problem` saying why, or was asked for an hour ago or more and never arrived, `problem` null; or an admin took an account from them and they have no `teams` identity and no active chat with the bot (nor one they removed the app from), `problem` `account_declined` and `asked_at` when it was last taken, whether or not an install was asked for them before; each person once); and `install_link`, the app's deep link in the Teams catalog, null until `teams_catalog_app_id` is set. Giving a person an unlinked account's `teams` identity, or its email when they have no `teams` identity and the account is a member's, on `POST /people`, `PATCH /people/{id}` or `POST /people/{id}/identities`, links the account to them, audited as that caller's (`"via": "teams-link"`), unless it is another person's identity or they already have an active chat with the bot. Taking a `teams` identity from a person (`DELETE /people/{id}/identities/teams/{object id}`, or a `PATCH` whose `identities` leave it out) unlinks that account's chat from them, and no email path links that account to them again (both written with the removal, the decision audited as `chat_account.declined`); giving the identity back does. The dashboard's People page (`/people`) lists the people and these suggestions, each with an Add that starts the form from them.
- `GET /api/v1/people/{id}`: one person; the `ETag` is their `updated_at`.
- `POST /api/v1/people` (201): add a person, `name` and any other field, and `identities`.
- `PATCH /api/v1/people/{id}`: change the fields given (`null` clears an optional one); with `identities`, make them exactly the person's. `If-Match` with the `ETag` a read answered is required (428 without it, 412 for one that names no version), and a change someone made in between is refused (409), so an identity added or a user linked since is never undone unseen.
- `DELETE /api/v1/people/{id}`: remove the person and their identities.
- `POST /api/v1/people/{id}/identities` (`{"kind", "value"}`) and `DELETE /api/v1/people/{id}/identities/{kind}/{value}`: give or take one identity. Giving a person an identity they already hold, in any case, answers 200 and changes no identity (none is written or audited); a `teams` one still links that account's chat to them if it is not linked yet, audited as `chat_conversation.linked`. One another person holds answers 409.

A write with problems is one 422 naming each by where it is (`["body", "identities", 0, "value"]`), never its value. A value another person holds is a 409 naming it: an email, a user or an identity. Only an admin adds people and their identities, and an identity needs no proof: the admin vouches for it (spec 2026-11-23, section 9). Every write is audited (`person.created`, `person.updated`, `person.deleted`, `person.identity.added`, `person.identity.removed`). The CLI's `embry0 people` and the MCP tools `people_get` and `people_set` are thin clients of these routes ([configuration.md](configuration.md#the-deployments-people-embry0-people)).

## Hand-offs

Send a decision to the teammate better placed to make it; it is then theirs to decide ([the design](superpowers/specs/2026-10-27-decisions-design.md)).

- `GET /api/v1/handoffs/people`: who a decision can go to, everyone who signs in (`operator` or `admin`) and every [person](#people) with an email (a chat assistant can ask them), as `{"people": [{"id", "email", "name", "tier"}]}`: a person who signs in by their sign-in's `id` and `tier`, one who does not by their person's `id` and an empty `tier`. A key with a [repository allowlist](#repository-allowlist) reads an empty list. It answered at `GET /api/v1/people` until the [people API](#people) took that path.
- The logins a person is named by are their [identities](#people), which an admin writes. `PUT /api/v1/me/github-login` and `PUT /api/v1/users/{id}/github-login`, which named a user's own GitHub login, were retired with `users.github_login` (migration 162, #179).
- `POST /api/v1/decisions/{id}/send-to` (`{"to": "<email>", "note": "..."}`, 201): opens a hand-off to someone else on that list. A finished job's decision, which carries its merge, is sent on only by someone who may decide that merge ([who may answer](#who-may-answer)); 403 with the reason for anyone else. A hand-off already open for that decision closes as `passed`. It writes a `handoff.created` audit row and emits the `handoff.created` event. Anyone else, someone nobody knows, a disabled one or a user with no role who is no person, is the same 422, `send it to someone who signs in to embry0 or is a person in it`, and nothing is written.
- **What the recipient may do.** The recipient may take every action the decision lists, including merge (merge approvals admit them for that quest's approval only).
- **How it closes.** Whoever answers the decision closes its open hand-off as `decided`, with the outcome: `start`, `decline`, `later`, `merge`, `send_back`, `reject`, `run_again`, `good`, `bad` or `dismiss`. This emits `handoff.closed`.
- `GET /api/v1/handoffs?for=me|all`: the open hand-offs sent to you, or the latest of all. Sent to you means to any address the answer rule counts as yours: your verified address and your people's (a person an admin linked to your user included), compared as every address is.
- `POST /api/v1/handoffs/{id}/return` (`{"note"}`, by the recipient, by any of those addresses) and `/cancel` (by the sender), or either by an admin: the hand-off closes as `returned` or `cancelled`.
- Each decision carries `assigned_to`, its open hand-off: `{"handoff_id", "email", "name", "from", "note", "at"}`, else `null`. `GET /api/v1/decisions?for=me` keeps what was handed to you, plus the quests on offer that one of your [identities](#people) owns, on the quest's forge, and nobody was handed.
- Who answered a proposal is the signed-in person the server knows, or the key itself. Only the relay's own credential (a chat assistant's propose-scope key with no user) names the person in `by` ([naming a person](#who-may-answer)).

## Asks

One message to one person about one decision, tracked from `queued` to `answered`, `expired` or `withdrawn`, for a chat assistant to send ([the design](superpowers/specs/2026-10-27-decisions-design.md)). embry0 decides who is asked about what and when; the assistant only renders, sends, and passes a button press back. No model turns a reply into an answer. Off until `asks.enabled` is true in the [settings document](configuration.md#settings-document), whose `asks` section holds the policy below; the ask loop reads it every tick and the feed on every request, so a change needs no restart. A `propose` key may call all of these.

- **Who is asked.** While a hand-off is open, only its person. Otherwise each owner of a decision that is not `held` (a `held` one too when `asks.include_held` is true, behind the rest of their queue): as the [people](#people) name them (#179). An owner named with its forge (`gitlab:<username>`) is a login on that forge; a bare one is a login on the forge of the decision's repository's organization (else the repository's own, else GitHub) ([owners](#repository-preferences)). Each is looked up among the people's identities: a person is asked by their email, else as `<forge>:<login>`, and a login no person holds is asked as `<forge>:<login>` too, for someone to add as a person. A disabled person is not asked and is no owner. A user who signs in and is no person owns nothing until an admin adds them. A decision nobody owns, or only disabled people do, goes to `group:<name>` when `asks.unowned_group` names a group, and to nobody otherwise; the assistant knows how to reach the group, and anyone embry0 knows may answer those.
- **When.** Within `asks.hours` on `asks.weekdays` in `asks.timezone`, or within a person's own `hours`, on their `weekdays`, in their `timezone`, each set on the person winning over the organization's field by field; a group follows the organization. A person holds at most `asks.max_open_per_person` (3) unanswered asks about one organization's decisions at once; the next, worst first, is released as one is answered or expires, within working hours too: a slot freed outside them leaves the next ask queued until the next working time. A hand-off goes first and past that limit, within working hours: someone chose this person, and behind the rest of their list it might never be seen. Once sent it counts toward the limit like any other. One reminder after `asks.remind_hours` unanswered. After `asks.expire_days` the ask expires, which answers nothing: that person is not asked about that decision again.
- **Whose policy.** Each ask follows the organization its decision's repository belongs to (the first segment of the slug): that organization's [layer](configuration.md#settings-document) may set any of the six keys above (`PUT /api/v1/config/settings?owner=acme`), and the deployment's document supplies the rest. So two organizations' asks go out in their own working hours in the same tick, and someone asked about both organizations' decisions may hold each one's number. An ask about a decision with no repository, such as a non-git job's, follows the deployment's document, and its limit counts apart from every organization's. `asks.enabled`, `asks.lease_minutes` and `asks.tick_seconds` are the deployment's alone. `GET /api/v1/config/settings/effective?owner=acme` shows what an organization's asks read.
- **Hand-out.** A plain call to `GET /asks/due` is the assistant's hand-out: each ask on its page, a reminder included, is leased to that call for `asks.lease_minutes` (15). While the lease runs the ask counts toward its person's limit and no other call is handed it; `POST /asks/{id}/sent` ends it. If it lapses unreported, a later call hands the same ask out again, before any other ask of its person, so an assistant that polls again before it reports gets nothing new rather than more of one person's asks. Calls decide and lease one at a time, so two at once, through one key or two, never get the same ask, nor together more of one person's asks than the limit. `GET /asks/due?peek=1` returns the page a call would hand out and leases and stamps nothing. Only the assistant's `propose` key, an operator or admin key or session, and the master key hand asks out; any other caller, a read or merge key, reads the page as `peek=1` does, so it cannot hold asks away from the assistant. A page puts the asks never handed out before those handed out again, so a person's fresh ask reaches it within a few polls however many asks of people the assistant skips are waiting.
- **Expiry.** `asks.expire_days` counts from when an ask was sent. An ask still queued, waiting behind its person's limit or for working hours, does not expire; it is withdrawn when its decision closes. An ask handed out and never reported sent, such as one to a person the assistant cannot reach, expires `asks.expire_days` after it was first handed out, however often it is handed out again, so it does not hold its person's place for ever. An ask that reached its person and expired keeps them from being asked about that decision again; one handed out and never reported sent keeps them from it for another `asks.expire_days`, then they may be asked again, a second message if the first did reach them.
- **Codes.** Each decision gets one code: four letters from its id, lengthened on a collision, never given to another decision. A late press cannot land on the wrong quest.
- `GET /api/v1/asks/due?limit=&peek=` lists what to send now and hands it out (see **Hand-out**): queued and due, or a first reminder due within its organization's working hours. It answers `{"asks", "count", "enabled"}`; while `asks.enabled` is false `asks` is empty, whatever is stored, and the stored asks wait. Each item is `{"id", "code", "recipient": {"key", "email", "name", "group", "unknown", "chat", "timezone"}, "waiting" (everything waiting on them), "at_once" (their limit), "first" (they were never sent one), "reminder", "decision", "actions", "dashboard_url"}`. `decision` is the decision as `GET /decisions/{id}` shows it, except that a quest to review older than the newest 30 shows only its pull request's number, as `GET /decisions` lists it. `unknown` is true for a login no person holds. `chat` (`[{"channel", "id"}]`, the person's chat identities: `telegram`, `slack`, `teams`, `discord`) and `timezone` (the one the ask is timed by: the person's, else their organization's) are given only to a caller who may read the [people](#people) (an operator or admin key or session) and to the assistant's `propose` key, never through a repository allowlist: a person's handles and hours are the deployment's. `actions` are what a chat may answer by itself: `start`, `decline`, `later` and `send_to` on offer; `merge` (through a pending merge approval) and `send_to` on a quest to review. Everything else opens `dashboard_url`. Through a key with a [repository allowlist](#repository-allowlist) it hands out only asks about decisions, on offer or to review, in the repositories the key covers; an ask whose decision was answered meanwhile is left out here and withdrawn by the ask loop, which reads every decision. Both read every quest on offer, however many: `GET /decisions` shows at most 500 decisions, but an ask about a quest on offer ranked past them still counts and goes out, and is never withdrawn for its rank. They read the quests to review the same way: every finished job waiting for review, not only the newest 30, so an older one's ask is never withdrawn while newer ones wait (#296). A person's unanswered asks count toward their limit whether or not the key covers their decisions, so a key limited to some repositories never releases an ask past it.
- An ask's `dashboard_url` is empty for a person with no role on the dashboard, who would only be refused there.
- `POST /api/v1/asks/{id}/sent` (`{"message_ref"}`): the assistant sent it. A second report counts as the reminder, except one within `asks.lease_minutes` of the first with no reminder handed out since: that is a second call's copy of the same message, and the reminder still goes out later.
- `POST /api/v1/asks/answer` (`{"code", "action", "person", "reason", "to", "note"}`): a button press by `person` (an email the assistant verified). It is answered through the paths the dashboard uses, as that person, and only when they may decide: the hand-off's person while one is open, else a person, the one with that email or the one their sign-in is, signed in or not, who holds one of the decision's owner logins on its forge (a login held by a person is theirs alone), or a signed-in admin. A disabled user, or a disabled person, decides nothing, by any of those; a person whose sign-in is disabled is disabled with it. A decision whose owners could not be read is answered by an admin, or its hand-off's person, alone. A decision nobody owns that goes to a group is anyone's embry0 knows: a person or a user. Only the relay's own credential names someone else ([naming a person](#who-may-answer)): a dashboard session, or a key bound to a user, answers as itself, and a key with no user of another scope answers nothing. The answer's `waiting` says how many each asked person has left. Every live ask of the decision closes as `answered`, and the `ask.answered` event lists each message to update. A second press returns `{"already": true, "answer", "by"}` and runs nothing.
- `GET /api/v1/asks/due` also answers `day`, today in `asks.timezone`, and `working`, whether it is working hours now.
- `GET /api/v1/asks/recap?since=`: each person's and group's numbers for a morning recap, `{"recaps": [{"recipient", "waiting", "worked", "new"}]}`: how many wait, the decisions they answered since `since`, and the asks that reached them since. Someone with nothing to say is left out. Through a key with a [repository allowlist](#repository-allowlist), only decisions in the repositories the key covers.
- `GET /api/v1/asks/of?person=&limit=`: everything waiting on one person or group (`person` is a recipient's `key`), what they were sent first, then worst first: `{"person", "waiting", "repos": [{"repo", "count"}], "asks": [{"code", "sent", "held", "repo", "area", "kind", "verdict", "title", "why", "yes_starts", "actions"}]}`, for a chat to say how many there are and talk them through. `limit` (20, at most 100) cuts `asks`, not the counts. Through a key with a repository allowlist, only those in the repositories it covers.
- Each person's `GET /asks/of` also has `questions` (`{"job_id", "repo", "title", "input_id", "question"}`) and `paused` (`{"job_id", "repo", "title"}`): the jobs they started that wait on them. A job's `repo` is its repository as the dashboard reads it, from its git context when the job names none, and the routes below cover a job by that repository too.
- `POST /api/v1/asks/jobs/{job_id}/answer` (`{"person", "input_id", "answer"}`): a job's question answered for `person`, through the paths the dashboard uses, by [the answer rule](#who-may-answer): whoever started the job, an owner of its repository or an admin, and for a job whose starter embry0 cannot name, any person of the job's organization (an owner of one of its repositories) while it sends such cards to a group (`question_cards.group`); 403 for anyone else, 404 for a job the caller's key does not cover.
- `POST /api/v1/asks/jobs/{job_id}/resume` (`{"person", "choice", "guidance"}`): a paused job kept going (`continue_retrying`) or stopped (`abandon`), with the same rule. Taking the work as it is stays on the dashboard. A choice the pause does not offer answers the same 409 as `POST /jobs/{job_id}/resume`: a chat shows `detail.message` as it is (`This pause does not offer "continue"; it offers "merge it as it is" or "stop".`).
- `POST /api/v1/asks/jobs/{job_id}/stop` (`{"person"}`): a job stopped for `person`, with the same rule: a paused one is abandoned with its work kept on the branch, and one still going or waiting on an answer is cancelled.
- `GET /api/v1/asks/decision/{code}`: one decision by its code, `{"code", "decision", "actions"}`. 404 for a code no decision has, or one in a repository the caller's key does not cover; 409 once it was answered or moved on.
- `GET /api/v1/asks?limit=`: the latest asks. Through a key with a [repository allowlist](#repository-allowlist), only those about decisions in the repositories the key covers, closed ones included.

## Teams messaging endpoint

`POST /api/v1/teams/messages` is where the Bot Connector service posts every activity Teams sends embry0's bot ([teams.md](teams.md)). It takes no API key or session: each request is authenticated by the Bot Framework's JWT, and one that breaks a rule is answered `{"error": "<reason>"}` with 401, 403 or 503 ([the reasons](teams.md#when-a-request-is-refused)). Until `teams_app_id` and `teams_tenant_id` are set it refuses everything (403 `not_configured`). A verified install or membership event stores its conversation and answers 200; a press on a card answers, for now, with a message that cards cannot be answered from Teams yet; anything else answers 200 with no body. It is published only on the bot hostname ([deploy.md](ops/deploy.md#what-each-ingress-reaches)).

## Leads

Work embry0 finds by itself and offers as owner proposals ([leads.md](leads.md), [the design](superpowers/specs/2026-10-25-leads-design.md)).

- `GET /api/v1/leads?repo=&kind=&state=open|gone|expired|all&limit=` (read): `{"leads": [{"id", "kind", "repo", "area", "title", "summary", "details", "url", "severity", "effort", "action", "state", "first_seen", "last_seen", "gone_at", "paths", "labels", "source"}], "count"}`, most recently seen first. `kind` is one whose `lead` is true in `GET /api/v1/lead-kinds`; `severity` `low` to `critical`; `effort` `small`, `medium` or `large`; `state` `open`, `gone` (a finder no longer sees it) or `expired` (a scout lead nobody answered within `scout.lead_expiry_days`).
- `POST /api/v1/leads/run` (`{"repo": "owner/name", "backlog": true}`, both optional): one pass of the finders now, on that repository or on every repository the loop reads. `backlog` forces the backlog intake on (`true`) or off (`false`) whatever its interval says. Answers `{"repos": {"<repo>": {"<kind>": {"found", "new", "capped", "gone", "skipped", "unread"}}}}`, each only when it says something.
- `GET /api/v1/leads/status` (read): `{"last_pass_at", "repos": {"<repo>": {"forge", "at", "kinds": {"<kind>": {"found", "new", "capped", "gone", "skipped", "unread"}}}}}`: what the last pass that read each repository did there, by kind. `skipped` says why a finder read nothing: one enabled on a forge it does not read, or a read that failed (`the read failed (ReadTimeout)`). `unread`, for `ticket`, names each tracker that did not read the repository's backlog whole, and why (`github: the read failed (ReadTimeout)`). Only the repositories the caller's key covers, and only those the loop still reads; 503 before the loop starts.
- A lead is answered through the owner proposals routes above; accepting one starts its kind's work: a ticket through its tracker's own path (a GitHub or GitLab issue read again first, and refused once closed), a `ci`, `alert` or `flaky` lead as an issue in embry0 whose task says what was seen, a `review` lead as a follow-up job on the pull request's branch. All take `run_with`.

## Knowledge maps

A scanner's map of a codebase or an organization, marked and sent to agents ([maps.md](maps.md), [the design](superpowers/specs/2026-10-27-knowledge-maps-design.md)). Knowledge maps are off by default (`maps.enabled: false` in the deployment settings document): while off, every route below answers 404 with `{"detail": "Knowledge maps are off: maps.enabled is false in the settings document."}`. Set `maps.enabled: true` to enable them.

**Owners and addresses.** Each map belongs to a forge owner, lowercased: the document's `owner`, else its `repo`'s owner; a map with neither belongs to no one (`owner: null`). A slug names a map within its owner. Every route below takes an optional `?owner=<owner>` that names the map (`?owner=` empty names the map of no owner). Without it, the address names the one map of the slug the caller sees, so the addresses from before owners still work while they are unambiguous; when the caller sees several, the route answers 409 naming their owners, and when it sees none, 404. A caller sees and changes the maps of the owners its key's [repository allowlist](#repository-allowlist) covers, every owner without one; a key with an allowlist reads a map of a repository only when its list covers the repository, and a map of no repository (an organization map) only when it covers the owner as a whole. A map it may not see answers 404 and is not listed; a change it may not make answers 403 `repo_not_allowed` naming `<owner>/*`, audited as a refused repository is. A map of no owner is an admin's alone (an admin without an allowlist): anyone else does not see it and is refused with 403 `map_has_no_owner`. See [maps.md](maps.md#who-owns-a-map).

- `GET /api/v1/maps` (read): the maps the caller sees, `{"maps": [{"slug", "owner", "title", "repo", "commit", "source", "generated_at", "uploaded_at", "uploaded_by", "nodes", "edges"}]}`.
- `PUT /api/v1/maps/{slug}`: stores an `embry0.map/1` document (`Content-Encoding: gzip` or plain JSON; at most 64 MB decompressed, and 32 MB on the wire through the LAN vhost), replacing the last upload of the same owner and slug. The owner is the document's `owner`, else its `repo`'s owner, else `?owner=`; an `?owner=` that names another owner than the document is refused with 422, and so is a part whose `repo` is not one of the owner's repositories, or a document holding `NaN`, `Infinity`, a NUL character or a lone surrogate. Answers `{"slug", "owner", "nodes", "edges", "leads", "leads_closed"}`: the weed leads of parts still marked bloat, refreshed, and those of parts that left the map, closed (only this map's, never another owner's map of the slug, and only in repositories the key may act on). 422 names what is wrong with a document that is not a map; a key limited to a repository allowlist may upload only a map of a repository on it whose parts name only repositories on it, and replace only a stored map of a repository on it; a map of no owner is uploaded by an admin only.
- `GET /api/v1/maps/{slug}` (read): the parts and links as stored, `{"slug", "title", "owner", "repo", "commit", "source", "generated_at", "kinds", "groups", "nodes", "edges"}` (a map stored before #180's next release may also hold `areas` and each part an `area`, the old names, which nothing reads), with an `ETag` per upload and owner (`If-None-Match` answers 304).
- `GET /api/v1/maps/{slug}/parts/{id}` (read): one part, `{"map": {"slug", "owner", "title", "repo"}, "node", "repo", "removable", "detail", "marks": [{"by", "verdict", "note", "at"}], "work", "lead": {"id", "state"} | null}`. `repo` is the repository the part lives in, or `null`; `removable` is whether an agent can remove it: a file or folder in it (a `path`), or a part with a `removal` note.
- `GET /api/v1/maps/{slug}/marks?by=` (read): `{"marks": {"<part id>": {"bloat", "keep", "unsure", "mine"}}}`, `mine` being the verdict of `by`.
- `POST /api/v1/maps/{slug}/marks` (`{"node_id", "verdict": "bloat" | "keep" | "unsure" | "clear", "note", "by"}`): sets or takes back `by`'s mark. A removable part that someone marks bloat keeps a `weed` lead open; answers `{"node_id", "marks", "lead_id"}`.
- `POST /api/v1/maps/{slug}/send` (`{"node_ids": [...], "kind": "remove" | "fix" | "analysis", "run_with", "note", "by", "together"}`, 202, at most 200 parts): one job per part, or with `together: true` one job per repository and kind (one pull request; each part's lead is accepted with that job, and `jobs` lists them as `{"repo", "kind", "parts", "job_id", "error"}`; a batch whose parts do not fit one job's task is refused with 413, never cut). `remove` (a removable part only; a whole system or repository answers with an error) records `by`'s bloat mark and accepts the part's lead (the yes is recorded as `by`'s); `fix` files an issue labelled `maps.labels` (`embry0-map` by default) and `map:<slug>` and dispatches it; `analysis` starts a read-only job of `maps.analysis_template` (`analysis-default` by default), both as the part's repository reads them ([maps](maps.md#sending-parts-to-agents)). Without `kind`, a removable part `by` marked bloat is removed and any other analysed. A removal of a part whose open lead another map of the slug holds is refused for that part, with or without `together`; the error names that map only to a caller who may see it. Answers `{"sent", "failed", "results": [{"node_id", "kind", "lead_id", "job_id", "error"}]}`; a part that cannot go says why and the others still go.
- `GET /api/v1/maps/{slug}/work` (read): `{"work": {"<part id>": {"kind", "repo", "lead_id", "job_id", "job_url", "status", "pr_url", "cost_usd", "error", "by", "note", "sent_at", "finished_at"}}}`, each part's newest send with its job.
- `DELETE /api/v1/maps/{slug}` (admin): removes the map; its marks and sends stay and come back with a new upload of the same owner and slug. A key limited to an allowlist deletes only a map of a repository on it.
- `PUT /api/v1/maps/{slug}/owner` (admin; `{"owner": "<owner>" | null}`): gives the map to another owner, or to none, with its marks, its sends and its weed leads (whose links follow). `?owner=` names the map as on every route. Answers `{"slug", "owner", "changed"}`; 409 when the new owner already has a map of the slug; 422 when the map has a `repo` and the new owner is not that repository's owner, or when its parts name repositories that are not the new owner's. A change writes a `map.owner_changed` audit row with `before` and `after`. An admin key limited to an allowlist may move only a map of a repository on it, and only to an owner it covers.

## Pipeline templates

The saved pipeline graphs the editor and the Pipelines page work on, under `/api/v1/pipelines/templates`: list, read, create, update, delete and duplicate. Every authenticated principal may read and write them; the writes with answers worth knowing:

| Endpoint | Answer |
|---|---|
| `PUT /api/v1/pipelines/templates/{id}` | Updates the fields sent. `default_for_kind` set to a kind makes the template that kind's default route; an explicit `null` clears it. 409 when another template already holds the kind (clear it first), or when the new name is taken. 409 too for a rename, or a change that makes it stop taking a code job, of a template a settings document's `slop_policy.route_template` routes slop jobs to ([slop routing](slop-routing.md#the-route-template)); the answer names those documents |
| `DELETE /api/v1/pipelines/templates/{id}` | Deletes the template. 409, naming the documents, while a settings document's `slop_policy.route_template` routes slop jobs to it, `slop-cleanup` by default ([slop routing](slop-routing.md#the-route-template)) |
| `POST /api/v1/pipelines/templates/{id}/duplicate` | `{"name": "..."}` copies the graph, the sandbox profile and what the row says of its jobs (below) under the new name and answers 201; the copy is no kind's default. 409 when a template of that name already exists |

**What a template's row says of its jobs.** Five columns (#167) decide how embry0 treats a job of the template, where it once went by the built-in templates' names. `POST` accepts them, `PUT` changes the ones sent, and every read, the list included, returns them; on the Pipelines page a template's menu edits them under *Behaviour…*:

| Field | Default | What it does |
|---|---|---|
| `fixed_route` | `false` | A job that names the template skips triage: its route is fixed, and triage's classifier is not asked. Triage still runs when the job comes back to it with something to decide (a QA failure, a person's answers) |
| `offered_to_triage` | `true` | Triage's list of templates names it, and plan_route keeps triage's pick of it. `false` runs it only when a job names it: triage's pick of it is dropped and the kind's default routes |
| `job_kind` | `null` | An override of the kind (`code`, `research`, `analysis`, `ops`) a job of it is recorded as when it is no kind's default; `default_for_kind` wins. `null` reads the route as it is: a route whose every step but the output is a specialist is `analysis`, any other leaves triage's kind |
| `delivers` | `""` | What a job of it hands back, in the person's words, one line of at most 300 characters: the job's [brief](configuration.md#proposal-and-job-briefs) says it. `""` says what the kind hands back |
| `leader_agent` | `null` | The agent a job of it is drawn as in the guild before one starts. Must name an agent that runs in jobs. A job led by the context auditor is an audit |

A malformed value is a 422 naming the field; a `leader_agent` that names no agent a job runs is `leader_agent: no agent named '...' runs in jobs`, checked only when the write changes it. A template may not take the name of a pipeline the code defines (`qa`, `onboard`, `pr-review`), on create, rename or duplicate: a 422 naming `name`.

**Credit is recorded on the job.** A job that names a template takes its row's leader when it is created (`jobs.leader_agent`), and when plan_route plans the job it records that leader again with the agent its route's coding step runs as (`jobs.coding_agent`). Progression and the world credit the job from those: its pull request to the coder (the developer when it recorded none), a cleanup to the Slopmaster when it coded the job, so an edit or a deletion of a template row later changes no credit a job already earned. Migration 143 gave every older job what the template names gave it.

**Which jobs are context audits** is one rule (`embry0/storage/repositories/audit_jobs.py`): a job the context auditor led, and not a finding's fix job. Progression credits it as an audit and the findings feed offers its findings, so a copy of the context-audit template is an audit to both, and a context-audit job planned after an operator gave the template another leader is neither. The context audit's scheduler counts every such audit for its cadence, and also every job of its own template and every job it dispatched, whatever led them, so it never starts an audit again on every tick; the job it starts is always its own template's.

**When the templates cannot be read** (the database fails, not when there is none), nothing a row would allow is assumed: no route is fixed, so triage runs; triage is offered no template, and its pick of one is dropped for the kind's default; the guild offers no task. Only with no database at all do the built-in rows as seeded answer. On `PUT`, an explicit `null` clears `job_kind` and `leader_agent` and is a 422 for the other three. A template with `fixed_route` and a `qa` step is saved with a warning: only triage asks for QA, so that step never runs. The built-in templates' values reproduce what their names did: the ten specialist templates are fixed, not offered and analysis, each led by its specialist; `research-default`, `analysis-default` and `ops-default` are led by their agents, and `slop-cleanup` by the Slopmaster; `analysis-default`, `context-audit` and `map-areas` say what they deliver. The boot seed writes them on a template's first insert only, like `default_for_kind`, so what an operator changes stays across restarts. A job of a pipeline the code defines (`qa`, `onboard`, `pr-review`) has no row; what it delivers and who leads it is the code's (`embry0/workflows/row_behaviour.py`).

**A step that leaves its agent without a server.** A step's `tools` replace its agent's, and an MCP server that runs a command reaches only an agent whose tools name `Bash` or `Monitor` ([Agents](#agents), "MCP servers"). So `POST` and `PUT /api/v1/pipelines/templates`, when they save a graph, answer in `warnings` each step whose `tools` name neither while its agent has such a server: a job runs that step without it. A QA step's warning names the default browser backend's server, since a repository picks its own; with any backend the step runs without its browser. The template editor shows the warnings when it saves.

## Environment variables

```bash
# List global environment variables (secrets masked)
curl http://localhost:8200/api/v1/environment/global \
  -H "X-Requested-With: XMLHttpRequest"

# Set global environment variables
curl -X PUT http://localhost:8200/api/v1/environment/global \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"variables": [{"key": "DATABASE_URL", "value": "postgres://...", "var_type": "secret"}]}'

# Reveal a masked secret (audit-logged; refused to a key with a repository allowlist,
# which lists the global variables' names only)
curl http://localhost:8200/api/v1/environment/global/DATABASE_URL/reveal \
  -H "X-Requested-With: XMLHttpRequest"

# Per-repo environment (same pattern, scoped)
curl http://localhost:8200/api/v1/repos/owner/repo/-/environment \
  -H "X-Requested-With: XMLHttpRequest"

# Auto-detect env vars from repo's .env.example
curl http://localhost:8200/api/v1/repos/owner/repo/-/environment/detect \
  -H "X-Requested-With: XMLHttpRequest"
```

A list response carries each secret as `****` plus a `masked_preview`:
eight `•` and the secret's last 2 characters when it has 12 or more, eight
`•` alone otherwise.

A PUT replaces the whole set. A secret sent back as `****`, the value the
list responses carry, keeps its stored value, so a client can write one
variable without revealing the others: the MCP `env_set` tool, and
`env_delete` on the global set, work that way and need only operator tier. A
secret sent as `****` for a key with no stored secret is refused with a 400.

A key is a plain variable name: letters, digits and underscores, not starting with a digit. A sandbox profile's `env_defaults` keys take the same rule, on `POST` and `PUT /sandbox-profiles` and in the builtin seeds; a 422 names the key. A stored key that is not a name (a row written before the rule, or around the API) is left out at sandbox start, with a log line naming it (`profile_env_default_invalid_name_dropped`, `user_env_invalid_name_dropped`). A key with `=` in it is named only up to its first `=`, in a 422 and in a log line, and said to be cut there: what follows is what a container would take as the value.

Some keys are refused with a 422, matched case-insensitively. The same check drops them again at sandbox start, from stored rows and from profile `env_defaults`. These keys are the infrastructure credentials and proxy URLs, plus every variable that would redirect a sandbox's traffic or load code into its processes: proxy routing, TLS verification, the dynamic loader, `PATH`/`HOME`/`SHELL`, shell and interpreter startup hooks, and the `GIT_`, `CLAUDE_`, `BUN_` and `GROK_` namespaces, and `npm_config_allow_git` and `npm_config_allow_remote`, which embry0 sets from the settings document's `npm` section ([configuration.md](configuration.md#npm-dependencies-from-git-repositories-and-urls)). `NODE_OPTIONS` and the JVM option variables (`JAVA_TOOL_OPTIONS`, `_JAVA_OPTIONS`, `JDK_JAVA_OPTIONS`, `JAVA_OPTS`, `MAVEN_OPTS`, `GRADLE_OPTS`) are accepted, but only with memory flags. The authoritative list is `embry0/execution/auth_provider.py`.

A 422 from the environment routes (`/environment`), `/credentials`, `/sandbox-profiles` and `/agents` (whose MCP servers can carry an `env`) never echoes a submitted value: each error keeps its `loc`, `type` and `msg` and leaves out `input` and `ctx`, and a key named in `loc` is cut at its first `=`. On every route, a field the body may not hold (`extra_forbidden`) is named in `loc` and its value is never echoed: a secret sent under a misspelled key does not come back.

## Container logs

`GET /api/v1/logs/query` reads container logs from Loki, newest first:
`container` matches a container name by substring, `containers` is a
comma-separated list of exact names, `search` is a regex line filter,
`since_minutes` goes up to 1440 and `limit` up to 1000, and `logql` replaces
all of them with a raw LogQL query. `GET /api/v1/logs/containers` lists the
container names Loki holds. The dashboard's Logs page and the MCP
`logs_query` tool use them.

Production logs carry personal data, so both routes need operator tier: an
operate or admin key, an SSO session or the master key. A read or merge key
gets a 403. The one read-scope key they admit is the context-proxy's own
service key (`svc-context-proxy`, rotated at every boot), which forwards
allowlisted queries for the sandboxes enrolled with it.

The logs are the deployment's: a line cannot be told to belong to one
repository. So both routes, and the MCP `logs_query` tool that reaches them
with its key, refuse a key with a
[repository allowlist](#repository-allowlist), whatever its tier: a 403
`repo_not_allowed` naming `(the deployment)` before Loki is asked, logged
and audited as a refused deployment-wide write is. These routes are the
ones a key calls; a job's own log tool reads through the context proxy
instead, scoped as the job is (see the context proxy in
[architecture.md](architecture.md)).

Every line returned goes through the log-text redactor
(`embry0/safety/redaction.py`), whoever asks: secrets, e-mail addresses, long
opaque runs and the values of the `LOG_REDACTION_FIELDS` fields
([configuration.md](configuration.md)) are replaced. A line longer than 2000
characters is cut and ends with `… [line truncated]`. The redactor is
regex-based, so it is not a guarantee.

```bash
curl "http://localhost:8200/api/v1/logs/query?container=api&search=error&since_minutes=30&limit=50"
```

## Credentials

Forge accounts and their bindings ([`docs/credentials.md`](credentials.md)). Reads need any authenticated principal; every mutation needs the `admin` tier and writes a `credential.*` audit row. Secrets are write-only: no endpoint returns one, and there is no reveal endpoint.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/credentials` | read |
| `POST /api/v1/credentials` | admin |
| `PUT /api/v1/credentials/{id}` | admin |
| `POST /api/v1/credentials/{id}/rotate` | admin |
| `POST /api/v1/credentials/{id}/verify` | admin |
| `DELETE /api/v1/credentials/{id}` | admin |
| `GET /api/v1/credentials/resolve?repo=&role=forge` (or `role=verify`, or `role=llm&provider=`) | read |
| `GET /api/v1/credentials/bindings?scope_kind=&scope_value=` | read |
| `PUT /api/v1/credentials/bindings` | admin |
| `POST /api/v1/credentials/import-env` | admin |
| `GET /api/v1/repos/{repo}/-/credentials` | read |
| `PUT /api/v1/repos/{repo}/-/credentials` | admin |

```bash
# Create a GitHub account (the response carries masked_preview, never the secret)
curl -X POST http://localhost:8200/api/v1/credentials \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"kind": "forge_token", "provider": "github", "label": "alice", "secret": "github_pat_..."}'

# Bind every acme repo to it
curl -X PUT http://localhost:8200/api/v1/credentials/bindings \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"scope_kind": "owner", "scope_value": "github:acme", "bindings": [{"credential_id": "cred-0123456789ab", "role": "forge"}]}'

# Dry run: which account would a job on acme/widgets use, and why
curl "http://localhost:8200/api/v1/credentials/resolve?repo=acme/widgets&role=forge" \
  -H "X-Requested-With: XMLHttpRequest"

# Move GITHUB_TOKEN* / GITLAB_TOKEN* from the orchestrator env into the registry
curl -X POST http://localhost:8200/api/v1/credentials/import-env \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"replace": false}'
```

### Discovery

`GET /api/v1/github/discoverable-repos` and `GET /api/v1/gitlab/discoverable-projects` fan out across registry credentials for that forge and the env tokens, then drop repos already registered. Behavior is in [credentials.md](credentials.md). `refresh=true` bypasses the cache. A key with a [repository allowlist](#repository-allowlist) lists with its own credentials alone and sees only the repositories its list covers (below).

| Field | GitHub | GitLab |
|---|---|---|
| `credential_id` | registry id, or null for an env token | same |
| `credential_label` | registry label; an env row repeats the env key | registry label, or the env key when the row came from the environment |
| `token_env_key` | the env key for an env row; empty for a registry row | not a field on this response |
| `failed` | labels whose listing raised. Never a token | same |

GitHub also returns `cached`, `truncated_env_keys` (an env key, or `credential:<label>` when a registry listing was cut short), and an advisory `push` (GitHub's `permissions.push` for the token's user, not what a fine-grained PAT grants). GitLab returns `cached` and `configured` (`false`, with an empty project list, when the deployment has no GitLab credential — not an error).

## Hosts

The machines that run the code ([`docs/hosts.md`](hosts.md)). Reads need any authenticated principal and a probe needs an operator; every other mutation needs the `admin` tier and writes a `host.*` audit row.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/hosts?source=&include_removed=` | read |
| `POST /api/v1/hosts` | admin |
| `GET /api/v1/hosts/{id}` | read |
| `PATCH /api/v1/hosts/{id}` | admin |
| `DELETE /api/v1/hosts/{id}` | admin |
| `POST /api/v1/hosts/{id}/probe` | operator |
| `POST /api/v1/hosts/import/tailnet` | admin, body `{"confirm": true}` |

```bash
# An ssh host serving acme/widgets, with its logs in journald
curl -X POST http://localhost:8200/api/v1/hosts \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"name": "web-1", "transport": "ssh", "address": "web-1.example.com:22", "roles": ["app"],
       "log_source": {"kind": "journald", "selector": "widgets.service"},
       "repos": [{"repo": "acme/widgets", "role": "app"}]}'

# One host per device of the tailnet bound at global scope
curl -X POST http://localhost:8200/api/v1/hosts/import/tailnet \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"confirm": true}'
```

`GET /api/v1/repos/{repo}` lists the repository's hosts under `hosts`, each with its `role`.

## Standards

An owner's versioned standards and each repository's mode under them ([`docs/standards.md`](standards.md), [ADR 0014](adr/0014-organization-standards.md)). Reads need any authenticated principal and an audit needs an operator; writing a standard and setting a mode need the `admin` tier and write a `standard.*` audit row.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/standards/{owner}` | read |
| `GET /api/v1/standards/{owner}/{kind}` | read |
| `PUT /api/v1/standards/{owner}/{kind}` | admin |
| `GET /api/v1/standards/{owner}/{kind}/versions` | read |
| `GET /api/v1/standards/{owner}/{kind}/repos/{repo}` | read |
| `PUT /api/v1/standards/{owner}/{kind}/repos/{repo}` | admin |
| `POST /api/v1/standards/{owner}/{kind}/audit/{repo}` | operator |

`PUT /standards/{owner}/{kind}` stores a whole new version, `{"schema", "values", "prose", "references"}`, and supersedes the active one; every key of `values` must be a role `schema.roles` declares, or the answer is a 422 listing the problems. `PUT .../repos/{repo}` sets `{"mode": "off" | "advise" | "enforce", "exceptions": [...]}` for a registered repository under the owner; every repository starts in `off`. The audit starts a read-only job on the `design-audit` pipeline template and answers 202 with its `job_id`, or 409 in mode `off`, without an active standard or the template, or while the previous audit runs (of requests sent together, one starts and the others are 409 naming its job); its completed report's `Score: N` line and findings table become the repository's `score` and `findings_open`. `GET /api/v1/repos/{repo}` lists the state under `standards`, one entry per kind.

```bash
# Put acme/widgets in advise mode, then audit it against acme's design standard
curl -X PUT http://localhost:8200/api/v1/standards/acme/design/repos/acme/widgets \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"mode": "advise"}'

curl -X POST http://localhost:8200/api/v1/standards/acme/design/audit/acme/widgets \
  -H "X-Requested-With: XMLHttpRequest"
```

## Organizations

The forge owners embry0 maintains as a whole ([ADR 0010](adr/0010-organizations.md)). Reads need any authenticated principal; every mutation needs the `admin` tier and writes an `organization.*` audit row. Registering an owner changes nothing for any repository until a person acts. A removed organization's credential is not used (#721): its webhook routes, a probe again, the context-audit survey and a discovery answer 409, as closing a job's pull request and fixing a finding do.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/orgs` | read |
| `GET /api/v1/orgs/{owner}` | read |
| `POST /api/v1/orgs` | admin |
| `POST /api/v1/orgs/{owner}/probe` | admin |
| `PUT /api/v1/orgs/{owner}/status` | admin |
| `POST /api/v1/orgs/{owner}/discover` | admin |
| `GET /api/v1/orgs/{owner}/repos` | read |
| `GET /api/v1/orgs/{owner}/runs` | read |
| `GET /api/v1/orgs/{owner}/needs` | read |
| `POST /api/v1/orgs/{owner}/needs/{id}/dismiss` | admin |
| `POST /api/v1/orgs/{owner}/needs/{id}/reopen` | admin |
| `PATCH /api/v1/orgs/{owner}` | admin |
| `GET /api/v1/orgs/{owner}/webhook` | read |
| `POST /api/v1/orgs/{owner}/webhook` | admin |
| `GET /api/v1/orgs/{owner}/context-audit` | read |
| `POST /api/v1/orgs/{owner}/context-audit/run` | operator, with the key's repository allowlist, like `POST /api/v1/jobs` |
| `POST /api/v1/orgs/{owner}/actions` | admin |
| `POST /api/v1/orgs/probe` | admin, stores nothing |

A probe the forge never answers (a refused connection, a timeout), by `POST /api/v1/orgs/probe`, `POST /api/v1/orgs/{owner}/probe` or `POST /api/v1/orgs` with `probe` on, answers 502 `GitHub could not be reached` (`GitLab could not be reached`) and logs `organization_probe_unreachable` with the owner, the forge, the error's class and the class of what failed under it (`ConnectionRefusedError`, `gaierror`, `SSLError`). A probe the forge answers with an outage, a 5xx, a 429, or a 403 carrying a rate-limit signal (GitHub's primary and secondary rate limits: `X-RateLimit-Remaining: 0` or a `Retry-After`), is not an answer about access either: it answers 502 `GitHub could not answer (503)` for a server error and `GitHub rate limited the probe (403)` for a rate limit, the status the forge gave, followed by `: it asks to wait 120 s` when it named a wait, and logs the same line with that `status`, `rate_limited` and `wait` (#571). Either comes after the forge client's own retries (three attempts, backing off, a 429's `Retry-After` honoured). A probe has 25 seconds in all, under the dashboard's own request timeout: one the forge asks to wait longer than what is left of them answers at once, as above, rather than waiting less than it asked, and one the forge has not answered by then answers 502 `GitHub did not answer within 25 seconds`. Nothing is registered, and a re-probe keeps the access stored before it. A 401, a 404, or a 403 with no rate-limit signal is an answer and is read as one: the token cannot see the owner, or cannot list its repositories.

`POST /api/v1/orgs/{owner}/discover` answers 202 and starts one discovery run for the owner; a request while a run is in progress, or for a paused or removed owner, answers 409, and an unknown owner 404. Poll `GET /api/v1/orgs/{owner}/runs` until the newest run is `done` or `error`. `GET /api/v1/orgs/{owner}/repos` returns one fact row per repository, replaced on each run, each with `maintain_hint`, one sentence on what it takes embry0 to maintain the repository, and `maintain_steps`, the needs actions that sentence names in the order they are taken (`register`, `credential`, `hook`, `onboard`, `watch`, `setting`); both are read from the facts and the organization's probe by rules, with no model call, and a repository the latest finished run did not list asks for nothing ([ADR 0015](adr/0015-maintain-hints.md)). `runs` keeps the history of every run with its progress and summary. A row whose `run_id` is not the newest run's is a repository that run did not list; the summary's `vanished` counts them. The listing alone cannot say such a repository is gone: it pages over newest push first, so a push during the listing can move a repository onto a page already read. Each one embry0 still holds as an active registration is therefore confirmed one by one with a direct read, `GET /repos/{owner}/{repo}` with the run's own credential: a 404, a 301 (the forge redirects a renamed or transferred repository's old name) or the record under another full name confirms it gone and stamps the row's `facts.vanished_run` with the run; the same repository, the case aside, means the listing missed it; any other answer (a rate limit, a 5xx) is unknown, which is not gone. The summary's `vanished_confirmed` counts the confirmed ones. A run confirms none, and logs `org_vanished_unchecked` with the reason, when the page cap (20 pages of 100) stopped its listing with a next page unread (the summary's `listing_complete` is then false), or when more than 50 candidates are held. A listing page the forge refuses fails the run rather than ending the listing early, and a run still marked `running` when the orchestrator starts is closed as `error` (it was cut off by the restart).

An owner with the `rediscover_hours` setting on is also rediscovered on a schedule ([ADR 0016](adr/0016-rediscovery-schedule.md)): every few minutes the orchestrator starts a run, the one this endpoint starts, for each active owner whose newest run is that many hours old, and never while one is running. A failed run waits a full interval too, and so does a start refused before any run exists (the owner's credential cannot be resolved), which the orchestrator remembers until it restarts. The audit row's actor is `embry0:org-rediscovery`.

A repository whose `context_audit.days` is set (the [settings document](configuration.md#settings-document)'s, its organization's layer or its own, #170) has its instruction files audited on a schedule ([ADR 0020](adr/0020-context-audit-schedule.md), [context-audit.md](context-audit.md)): every `context_audit.check_minutes` (15 by default) the orchestrator reads the default branch of each such active registered repository of an active owner, with the organization's credential, and starts a `context-audit` job for each one that is due, at most `budget.context_audit_max_jobs_per_tick` per tick, each with a hard cap of `budget.context_audit_job_usd`: the [settings document](configuration.md#settings-document)'s values as the owner's layer resolves them, read every tick ([ADR 0021](adr/0021-context-audit-caps-per-organization.md)). The jobs and their `job_created` audit rows name the actor `embry0:context-audit`. GitHub only in this release.

`GET /api/v1/orgs/{owner}/context-audit` answers what that schedule reads, whatever the setting says, and starts nothing: `{"owner", "context_audit_days", "read_at", "template": "context-audit", "repos": [...], "unread": [{"repo", "detail"}], "deferred": ["<repo>"]}`. `context_audit_days` is `context_audit.days` as the organization reads it, its layer over the deployment's, `null` when off; until its layer imported it, its row's `context_audit_days`. It serves each repository's last reading of its default branch, the schedule's or an earlier read's, with the jobs as they are now; `read_at` is when the oldest reading was taken. `?refresh=true` reads every default branch again, eight repositories at a time, and so does the first read of a repository nothing read yet. `repos` holds one entry per active registered repository with at least one instruction file: `{"repo", "files", "fingerprint", "head_sha", "newest_job": {"job_id", "status", "created_at", "finished_at", "total_cost_usd", "error_code", "pr_url", "stale", "files_read"} | null, "refused_at", "due", "reason", "days", "held_until", "settles_at"}`; `days` is the repository's own `context_audit.days` (its layer included), `null` when its schedule is off, which its `reason` reads. `stale` and `files_read` are the counts the report of a job that finished its work starts with (`completed`, and `pr_merged` or `pr_closed` once merge sync recorded what became of its pull request), its outdated claims and the instruction files it read; they are `null` for any other job and for a report that lost them. `files` counts the instruction files on the default branch, `fingerprint` is the sha256 over their sorted `path<TAB>blob sha` lines, and `refused_at` is when the schedule's last start for the repository was refused before a job existed (`null` when none was). `reason` is one of `first` (no context-audit job yet), `changed` (the fingerprint differs from the one the newest job recorded), `aged` (the newest job is `days` old, from when it finished, whatever became of its pull request since, or, when it did not complete, from when it started, and the branch head moved since), `live` (one is pending, running, awaiting input or paused), `current`, `held` (the fingerprint differs, but the newest job failed and its wait is not over: `days` when its run hit its own limits, `ERR_AGENT_MAX_TURNS` or `ERR_BUDGET_OVERRUN`, else `context_audit.failure_retry_hours` doubled for each earlier failure in a row, at most `days` (a year for a run by hand while the setting is off), counted from when it started), `settling` (the fingerprint differs, but the files changed less than `context_audit.settle_minutes` ago, timed by the commit date the schedule first read them at or the read before, whichever is later, and the change has been pending less than `days` since the schedule first saw it; [context-audit.md](context-audit.md#when-a-repository-is-due)) or `off`; `due` is true for the first three. `held_until` is when a `held` repository's wait ends and `settles_at` when a `settling` one is due, the earlier of its files having settled and its change having been pending `days`, each `null` for any other reason (the read never shows a hold that only a forced run ends: with the setting off it reads `off`). A finding's fix job, dispatched by `embry0:proposals` when an owner accepts a `finding` proposal, is no audit: it is never `newest_job` and never anchors these reasons, but while it runs its repository reads `live`, as with any context-audit job. `unread` lists the repositories whose newest commit or tree the forge did not return, with why. `deferred` lists those not read because the organization's credential is down to `context_audit.rate_reserve_percent` of its rate limit; each one's last reading, when it has one taken with the files it reads now, is still in `repos`. An unknown owner answers 404, a GitLab owner 422, a credential that cannot be resolved the 404 or 422 the other organization routes answer, and an orchestrator that did not start the schedule 503.

`POST /api/v1/orgs/{owner}/context-audit/run` starts the owner's due audits now, whether or not `context_audit.days` is on. Body, every field optional: `{"repo": "acme/widgets", "force": false, "limit": 3}`. Without `repo` it starts every due repository, at most `limit` (1 to 50; absent, `budget.context_audit_max_jobs_per_tick` as the owner reads it). With `repo`, one of the owner's active registered repositories, it starts that one when it is due, or with `force: true` whatever the due rule says; `force` without `repo` answers 422. Due is the schedule's rule without its off switch: with the setting off no interval applies, so a repository is due with no context-audit job yet or with changed files. Nothing starts while a context-audit job of the repository is live, `force` or not: right before each start the jobs are read again, under one lock that the schedule's own starts also hold. Each job starts the way the schedule starts one, under the actor `embry0:context-audit`, with `budget.context_audit_job_usd` as the owner reads it as its hard cap and the fingerprint and head it was read at, so the schedule anchors on it and does not repeat it. One `organization.context_audit_run` audit row names the caller, with the ids of the jobs started. The response: `{"owner", "context_audit_days", "repo", "force", "limit", "budget_usd", "started": [{"repo", "job_id", "reason"}], "skipped": [{"repo", "reason", "detail"}]}`, where `limit` is `null` with `repo`. A started job's `reason` is `first`, `changed`, `aged` or `forced` (started with `force` while the due rule said `current`, `held` or `settling`); a skipped repository's is `live`, `current`, `held` (its files changed after a failed audit whose wait is not over; with the setting off, one whose own run fell short is held until named with `force`), `settling` (its files changed less than `context_audit.settle_minutes` ago), `limit` (past the limit), `refused` (the start was refused before a job existed, `detail` says why, such as no `context-audit` template; the schedule then waits an interval on that repository, as on its own refusals), `gated` (the budget gate refused the start, `detail` says which limit; every repository the run would have started after it is `gated` too, no job is written and none counts as an attempt, so each is due again once the gate lets jobs through), `unread` (the forge did not answer, `detail` says how), `deferred` (the organization's credential is down to `context_audit.rate_reserve_percent` of its rate limit: not read, or read for free with a 304 and not started), or `no_instruction_files` (only for the named `repo`). Each job opens a pull request when its repository's `context_audit.open_prs` says so. The tier is that of `POST /api/v1/jobs`, an operate-scope key or above, and a key limited to a repository allowlist must name one of its repositories with `repo`, under an owner it covers; both are checked before the owner is read. An unknown owner, or a `repo` that is not one of its active registered repositories, answers 404, a paused or removed owner 409, a GitLab owner 422, a credential that cannot be resolved the 404 or 422 the other organization routes answer, and an orchestrator that did not start the schedule 503.

`GET /api/v1/orgs/{owner}/needs` is the needs list ([ADR 0011](adr/0011-organization-needs.md)): what embry0 still needs from a person to maintain the owner, derived from the newest finished discovery run, one need per kind and repository set. `dismiss` and `reopen` keep a person's answer across rediscovery. A repository's hooks or root contents the forge answered with an outage (a 5xx, a 429, or a rate-limited 403) are recorded as unknown, not hidden, so `access_limited` asks only for access the forge refused (#580, #583). `repo_vanished` lists the repositories an earlier run listed, the newest did not and confirmed gone with a direct read, that embry0 still holds as active registrations; its action is `deactivate`, which a person runs: nothing is deactivated on its own. `org_hook_inert` lists the repositories with no webhook of their own while the organization's webhook points here and does not deliver (`org_hook: inert`, [Webhooks](webhooks.md)), in place of `no_webhook` for them; it names what is wrong with each such hook (`action.params.hooks`), and its action is `none`: the hook is fixed on GitHub. Each open need is also a healing case with origin `org`, listed by `GET /api/v1/cases?awaiting_decision=true` ([Healing cases](#healing-cases)); closing that case dismisses the need.

`PATCH /api/v1/orgs/{owner}` sets `display_name` and merges `settings` from a closed list; an unknown key, a wrong type or a value out of range answers 422. `POST /api/v1/orgs` takes the same `settings`, checked the same way and refused with the same 422 before anything is stored or the forge is asked; registering an owner that is registered already merges them into its stored settings, as a `PATCH` does, so a setting the body does not name keeps its value.

| Setting | Type | Default | Meaning |
|---|---|---|---|
| `auto_register` | boolean | off | A webhook delivery for an unregistered repository under the owner registers it first ([webhooks.md](webhooks.md#organization-webhooks-github)) |
| `rediscover_hours` | integer from 1 to 168, or `null` | `null` (off) | Rediscover the owner on a schedule, this many hours after its newest run |
| `context_audit_days` | integer from 1 to 365, or `null` | `null` (off) | Deprecated: the organization's layer of the settings document's `context_audit.days` now. Taken until 0.2.0, see below |
| `context_audit_budget_usd` | number more than 0 and at most 50, or `null` | `null` | Deprecated: the organization's layer of the settings document's `budget.context_audit_job_usd` now. Taken until 0.2.0, see below |
| `context_audit_max_jobs_per_tick` | integer from 0 to 50, or `null` | `null` | Deprecated: the organization's layer of `budget.context_audit_max_jobs_per_tick` now. Taken until 0.2.0, see below |
| `context_audit_open_prs` | boolean | off | Deprecated: the organization's layer of `context_audit.open_prs` now. Taken until 0.2.0, see below |
| `slop_meter_bots` | list of up to 100 strings, each at most 200 characters | empty | Deprecated: the organization's layer of the settings document's `slop_meter.bots` now. Taken until 0.2.0, see below |

**Moved settings.** `context_audit_budget_usd` and `context_audit_max_jobs_per_tick` are the organization's layer of the settings document's `budget` section now, as `context_audit_job_usd` and `context_audit_max_jobs_per_tick` (`PATCH /api/v1/config/settings/budget?owner=acme`), where an organization may also set `area_map_job_usd` and `fix_job_usd`. `context_audit_days` and `context_audit_open_prs` are its layer of the `context_audit` section, as `days` and `open_prs` (`PATCH /api/v1/config/settings/context_audit?owner=acme`), where a repository's own layer may set them too and `days: false` turns the schedule off whatever the layer below says (#170). `slop_meter_bots` is its layer of the `slop_meter` section, as `bots` (`PATCH /api/v1/config/settings/slop_meter?owner=acme`): the owner's own bots, which the Slop-O-Meter counts as a bot's work, not a person's attention, beside embry0's own commit identities, applied to every reading, history read before they were listed included, and added to the bots the deployment lists (#169). An organization whose copy into its layer failed is read from its own row until a retry copies it; a reading takes them as of the one snapshot of the settings it scores with, so a retry it sets off during its run never leaves that score without the owner's bots (#575). Each organization's list was copied, and a list `PATCH` or `POST` takes is written, with its blanks left out, each name once without regard to case, and an entry the section cannot hold (a line break, a tab, a control or format character) left out and logged (`slop_meter_bots_entries_dropped`) rather than refusing the rest. The first start of each release that moved them copied each organization's value into its layer once, when the old reader would have used it (a value it read as the deployment's is nothing to copy); the value left on the organization is read by nothing, and `GET /api/v1/orgs` no longer shows it. Until 0.2.0, `PATCH` and `POST /api/v1/orgs` still take them, checked as above, and write them into the organization's layer instead, with every rule of that route (a revision with source `person`, a `settings.updated` audit row, a key with no repository allowlist); `null` takes the key out of the layer, so the organization reads the deployment's value. The answer then carries `deprecated`: one `{"setting", "moved_to", "removed_in", "detail"}` per moved setting it took. 0.2.0 refuses them.

`GET` and `POST /api/v1/orgs/{owner}/webhook` inspect and install the organization's one GitHub webhook, and the receiver's gate handles deliveries for repositories nobody registered ([webhooks.md](webhooks.md#organization-webhooks-github), [ADR 0012](adr/0012-organization-webhook.md)).

`POST /api/v1/orgs/{owner}/actions` runs one action over repositories discovery saw under the owner. Body: `{"action": "register" | "hook" | "onboard" | "watch" | "deactivate", "repos": ["acme/widgets"], "dry_run": false, "force": false}`. The response carries one result per repository: `{"repo", "outcome", "detail"}` with `outcome` one of `done`, `already` (the state exists), `skipped` (a reason the caller can fix) or `failed` (one repository's error, or a refusal from the path the action reuses; the rest still run). `repo` is the spelling the forge reported, whatever case was asked; a repository discovery has not seen, an archived one (for every action but `deactivate`), or one under another owner is `skipped`. A repository the calling key's [repository allowlist](#repository-allowlist) does not cover is `failed` with the refusal, under the name the body gives, whether or not discovery saw it. Every action reuses an existing path and is idempotent: a second identical call reports `already` for every repository the first one changed, and changes nothing. `dry_run` reports what would happen without side effects and writes no audit row; a real run writes one `organization.action` row with every repository's outcome, plus the rows the reused paths write. A real run with any `done` result starts a discovery run for the owner, the one `POST /orgs/{owner}/discover` starts, so the needs list catches up; the response's `rediscovery` is that run's id, or `null` when nothing changed, a dry run, or a run already in progress.

- `register` adds the repository to the repo registry under the organization's forge, the call `POST /repos` makes. A row under any case counts as `already`.
- `hook` creates a GitHub webhook on the repository posting to `WEBHOOK_PUBLIC_URL` + `/api/v1/webhook` with `GITHUB_WEBHOOK_SECRET`, for issues, issue comments and pull requests ([webhooks.md](webhooks.md#github)). It runs only when the owner's probe found the credential can manage webhooks, and it is skipped while `WEBHOOK_PUBLIC_URL` is unset or a loopback address, or the secret is empty. A hook in the forge's live listing whose URL starts with `WEBHOOK_PUBLIC_URL` is `already`; a hook on the dashboard's origin is not, since that vhost answers 404 on the webhook paths. GitHub only in this release.
- `onboard` starts the onboard job ([onboarding.md](onboarding.md)) on the repository's default branch through the function `POST /jobs {"pipeline": "onboard"}` uses, so it runs the same checks (the calling key's repository allowlist among them: a repository the key may not start work on is `failed` with `repo_not_allowed`) and starts it under the caller's actor, which its `onboard.job_created` audit row names. A repository that is not registered is skipped (the job would fail `ERR_REPO_UNREGISTERED`); a stored QA config or an onboard job in flight is `already`; a repository whose facts carry no boot hint is skipped. When the newest onboard job completed without storing a QA config, the repository is skipped with that job's id unless the body carries `"force": true`.
- `watch` adds a watcher stack for the repository, disabled, filing to the organization's forge, with a placeholder LogQL selector naming the whole repository (`{repo="acme/widgets"}`) to edit before enabling. A key with a [repository allowlist](#repository-allowlist) is refused it, as the deployment's. It stores through the function `PUT /watcher/stacks/{owner}/{name}` uses and writes its `watcher_stack_updated` audit row. A stack under any case counts as `already`.
- `deactivate` sets the repository's registry row inactive, the call `PUT /repos/{repo}/-/active` with `{"active": false}` makes: the row stays, hidden from listings, and the same route turns it back on. It answers the `repo_vanished` need, and it reaches an archived repository too: one archived when it was last listed and deleted since is what that need proposes. An inactive row, or no row at all, is `already`.

On a [verify repository](verification-runs.md) (one a settings layer names as a verification run's `workflow_repository`), `register`, `onboard` and `watch` are `failed`, dry run or not: it is never a job's repository. `hook` and `deactivate` run on it. The needs list (above) draws no need for a verify repository but `verify_repository_registered`, which proposes deactivating an active registration of one: neither a refused action nor what only serves a job's repository (a webhook, logs, a deploy marker, environment values, discovery's access to it).

The MCP tool `org_act(owner, action, repos, dry_run, force, confirm)` calls this endpoint; like every gated tool it needs `confirm=true` on every call, dry runs included.

```bash
# What would registering two repositories do
curl -X POST http://localhost:8200/api/v1/orgs/acme/actions \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"action": "register", "repos": ["acme/widgets", "acme/gadgets"], "dry_run": true}'
```

## Repositories

`GET /api/v1/repos` lists the registered repositories and `POST /api/v1/repos`
registers one (`{"repo", "forge", "notes"}`). A repository's own address is
`/api/v1/repos/<path>/-/`, however many segments the path has: `acme/widgets`
on GitHub, `acme/products/shop` for a GitLab subgroup's project. `GET` reads
it, with what is stored for it, and `DELETE` removes it from the registry.
`/-` without the final slash answers the same, without a redirect.
`/api/v1/repos/<path>`, without the separator, answers the same, except while
the old paths below last: there it can also name another repository's
sub-resource.

What a repository holds follows the `/-/` separator, as on GitLab:
`/api/v1/repos/acme/widgets/-/qa-config`, and the same for `preferences`,
`environment`, `credentials`, `history`, `setup/...`, `readiness`, `areas`,
`slop-meter`, `active` and `docker-access`. No segment of a repository is `-`,
so `/api/v1/repos/acme/products/qa-config/-/history` is the history of the
repository `acme/products/qa-config`, and `/api/v1/repos/acme/products/qa-config/-/`
is that repository itself.

```bash
# The GitLab project acme/products/qa-config, and its QA config
curl http://localhost:8200/api/v1/repos/acme/products/qa-config/-/ \
  -H "X-Requested-With: XMLHttpRequest"
curl http://localhost:8200/api/v1/repos/acme/products/qa-config/-/qa-config \
  -H "X-Requested-With: XMLHttpRequest"
```

**Deprecated paths.** Until 0.2.0 each of those sub-resource routes also
answers at its old path, without the separator
(`/api/v1/repos/acme/widgets/qa-config`). It runs the same code and is marked
`deprecated` in the OpenAPI schema. Every answer the route sends, a 404 or a
422 included, carries `Deprecation: @1793318400` (RFC 9745) and, except the
409 below, `Link: <the path with /-/>; rel="successor-version"`. A 405, for a
method no route at that path takes, is the router's own and carries neither.

An old path is refused with 409, before anything runs, when it also names a
registered repository another way that takes the request's method. With
`acme/products/qa-config` registered, `DELETE /api/v1/repos/acme/products/qa-config`
is that repository as well as the QA config of `acme/products`; a `PUT` to the
same path is not refused, since a repository is read and deleted at its own
address but never written there, so it can only be the QA config. The 409's `detail` holds a `message` and
`readings`, one `{"repo", "sub_resource", "path"}` for each meaning, with its
path after the separator (`sub_resource` is `null` and the path ends in `/-/`
for the repository itself); send the request again to the `path` you mean. An
old path that names one thing keeps its old meaning. 0.2.0 removes the old
paths, so move a client to `/-/` now; the dashboard, the CLI and the MCP
server already use it, for a repository's own address too.

## Repository preferences

```bash
# Get per-repo sandbox profile override
curl http://localhost:8200/api/v1/repos/owner/repo/-/preferences \
  -H "X-Requested-With: XMLHttpRequest"

# Set sandbox profile + language hint for a repo
curl -X PUT http://localhost:8200/api/v1/repos/owner/repo/-/preferences \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"sandbox_profile": "java-17", "language_hint": "Java", "notes": "Uses Maven"}'
```

The PUT replaces every field it does not mention — except `verification`
(the orchestrator-run test gate and tier path rules, `docs/verification.md`):
omitted or `null` keeps the stored value, `{}` clears it.

`owners` is a list of the owners that answer for the repository's owner
proposals (below); `null` or `[]` falls back to the users its `CODEOWNERS`
names for every file. An owner is named with its forge, `github:<login>` or
`gitlab:<username>` (each checked by its forge's own pattern), or bare, a
GitHub login (letters, digits and single hyphens, up to 39), which is read on
the forge of the repository's organization: every owner written before forges
were named reads that way. A GitLab username GitHub would not take (an
underscore, a dot) is written `gitlab:<username>`. Each is validated and kept
once as written, without its `@`, its forge lower-cased, and shown as written.

`CODEOWNERS` is read on the repository's own forge (its registration's; for
one nobody registered, its organization's) with its organization's
credential, where
that forge looks for it and in its order (GitHub: `.github/`, the root,
`docs/`; GitLab: the root, `docs/`, `.gitlab/`), the first one there: on
GitHub the last rule for every file (`*`, `**`, `**/*`) names the owners; on
GitLab, each section's (`[Name]`, `^[Name]`, `[Name][2]`, a `#` in a name
included, and the rules before the first heading) last such rule, or the
section's default owners when it names none, and every section's owners are
the file's. A section that excludes every file (GitLab's `!*`, within its
section) has no owners for every file; an exclusion of some paths leaves them.
A file that is not at any place means no owners, kept for an hour, and so does
an empty GitLab project (no default branch). One that could not be read (a
refused or failed read, a rate limit, a 5xx, a project or repository the forge
does not show), or a repository whose forge could not be looked up, leaves the
repository's owners unread, which is not nobody's: its proposals and decisions
say `owners_unread`, only an admin or the person a decision was handed to
answers it from a chat, and the next read asks the forge again. A repository
whose file is not read at all has its owners unread too, kept for the hour: one
registered on another forge than its organization's
(`codeowners_not_read_other_forge`), one of an organization embry0 does not
hold (`codeowners_not_read_unknown_organization`) or holds as removed
(`codeowners_not_read_removed_organization`; a paused one is still read), one
on a forge whose
`CODEOWNERS` embry0 does not read, its own or its organization's
(`codeowners_not_read_unsupported_forge`), and one whose forge nothing names,
no registration, organization or default forge
(`codeowners_not_read_unknown_forge`). A registration written in the
orchestrator, the repository's or its organization's, drops the repository's
kept answer at once; one written by another process (the CLI) takes effect
when the answer expires. A user
(`@login`) is an owner, bare (`gitlab:<username>` for a GitLab username a
bare owner may not be); a team or group (`@org/team`), a role (`@@developer`)
and an email address are left out, each logged with why
(`codeowners_entries_skipped`).

## Repository history and undo

Every change to a repository's stored test setup (`PUT` and `DELETE
/repos/{repo}/-/qa-config`, bootstrap, onboarding) and to its preferences
(`PUT` and `DELETE /repos/{repo}/-/preferences`) is recorded with who made it
and how. The newest 100 changes of each are kept per repository. The API
writes also add an audit row: `repo.qa_config_set`,
`repo.qa_config_deleted`, `repo.preferences_set`,
`repo.preferences_cleared`, and `repo.change_undone` for an undo.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/repos/{repo}/-/history?limit=50` | any authenticated principal |
| `POST /api/v1/repos/{repo}/-/history/{revision_id}/undo` | operator |

`GET` answers `{"entries": [{"id", "surface", "what", "actor", "source",
"created_at", "undoable", "why_not"}], "before_history": bool}`, newest
first. `what` describes the change in plain words. `surface` is
`qa_config` or `preferences`; `source` is `person`, `bootstrap`, `onboard`,
`proposal` or `restore`. `before_history` is true when a test setup is
stored but none of its changes are recorded: it was saved before the
history existed.

Undo puts back what one change replaced. Only the newest change of its
surface can be undone, and only while the stored value is still what that
change wrote; otherwise the answer is 409 with the `why_not` text. An
earlier value that would no longer be accepted is a 422 and nothing is
written. The undo is itself recorded, with source `restore`, so it can be
undone in turn. The `PUT /qa-config` response carries the new change's
`revision_id`, `null` when the text was unchanged. An undo puts a past
state back exactly: a test setup or a verification config holding a
glob that starts with `!`, which a save refuses now, goes back as it
was, and the answer carries `warnings`, a sentence naming those globs
(it is logged too).

```bash
# Put back the test setup the newest change replaced
curl -X POST http://localhost:8200/api/v1/repos/acme/widgets/-/history/42/undo \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY") \
  -H "X-Requested-With: XMLHttpRequest"
# -> {"revision_id": 43}
```

## Setting up testing with embry0

The onboarding agent can write a repository's test setup for a person to
review ([ADR 0019](adr/0019-setup-proposals.md)). In propose mode it reads
the code, writes a setup, starts each app with it and waits for its ready
checks, then stores the setup as a proposal. Nothing reaches the test
setup until a person applies the proposal.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/repos/{repo}/-/setup/cost` | any authenticated principal |
| `POST /api/v1/repos/{repo}/-/setup/propose` | operator |
| `GET /api/v1/repos/{repo}/-/setup/proposal` | any authenticated principal |
| `POST /api/v1/repos/{repo}/-/setup/proposal/{proposal_id}/apply` | operator |
| `POST /api/v1/repos/{repo}/-/setup/proposal/{proposal_id}/reject` | operator |
| `POST /api/v1/repos/{repo}/-/setup/skip-testing` | operator |
| `GET /api/v1/setup/proposals?status=pending` | any authenticated principal |
| `GET /api/v1/repos/{repo}/-/readiness` | any authenticated principal |

`GET .../setup/cost` answers `{"recorded_runs", "typical_cost_usd",
"per_job_budget_usd", "model", "paid_from"}`: how many setup runs completed
on this embry0, the median recorded cost of the newest 20 (`null` when
there are none), the per-job budget, the model the run uses (the medium
tier) and the label of the AI account that would pay (`null` when none
resolves). These are recorded facts, not an estimate. With `budget.overrun_mode`
at its default, `soft`, the per-job budget is not a hard stop
([configuration](configuration.md)).

`POST .../setup/propose` takes `{"confirm_spend": true}`; without it the
answer is 422, as it is for any value but a JSON `true`, such as `"yes"` or
`1`. It retires a proposal that is waiting (it becomes `stale`),
keeps the time the test setup was last saved, and starts an onboard job on
the repository's base branch setting, else its default branch as discovery
saw it, else the branch the forge reports as its default (else `main`). It answers `{"proposal_id", "job_id"}`, or 409 while a
run is going for the repository. The calling key's repository allowlist
applies, as for `POST /jobs`, and to apply, reject and skip-testing too.

`GET .../setup/proposal` answers the latest proposal, or 404 when there is
none: `{"id", "repo", "status", "job_id", "job_status", "created_by",
"created_at", "decided_by", "decided_at", "notes_md", "failure", "smoke",
"proposed_yaml", "current_yaml", "check"}`. `status` is `running`,
`pending` (waiting for a person), `applied`, `rejected`, `stale` or
`failed`. `check` is the answer `POST /repos/{repo}/-/qa-config/check` gives
for `proposed_yaml`, `null` when there is none. A `running` proposal whose
job has ended is stored as `failed` when it is read, with the job's error.

Apply takes `{"acknowledged": [<warning codes>]}`. It answers 409 when the
proposal is not waiting, or when the test setup was saved after the run
started: the proposal becomes `stale` and nothing is written. The decision
and the write are one transaction, so a turn-down or a save that lands while
apply runs wins: apply then answers 409 and writes nothing. It answers
422 with `{"message", "problems"}` when the check finds a problem every run
would stop on, and 422 with `{"message", "missing"}` when a warning that
needs confirming is not in `acknowledged`. Otherwise it writes the proposal
as the test setup, recorded with source `proposal` so History can undo it,
and answers `{"revision_id"}`. Apply and reject add the audit rows
`repo.setup_applied` and `repo.setup_rejected`.

`POST .../setup/skip-testing` stores the starter with `qa_required: never`
when the repository has no test setup, and answers 409 when it has one.

`GET .../readiness` is the checklist the repository page opens on. It is
built from facts embry0 already stores, with no model call and no forge
call: the account that resolves for the repository, what discovery read of
it, the settings stored for it and globally, the test setup and its check,
the latest proposal, and the newest pull request a job opened. It answers
`{"repo", "status", "steps_left", "summary", "next_step", "rows",
"needs_docker", "facts_seen_at"}`, or 404 for a repository that is not
registered. `rows` are, in order, `code_access`, `app_values`,
`testing`, `first_task` and the optional `work_trigger`, each
`{"key", "required", "state", "title", "says", "action"}` where `action`
is `{"kind", "label"}` or `null`. A fact embry0 does not have reads
`unknown` and is not counted in `steps_left`; `facts_seen_at` says when
discovery last saw the repository. `next_step` is the first required row a
person can act on, `null` while a setup run is going. `needs_docker` is
true when the stored test setup will not start without the Docker access an
admin grants.

```bash
# Start a setup run, then apply the proposal it leaves
curl -X POST http://localhost:8200/api/v1/repos/acme/widgets/-/setup/propose \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY") \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"confirm_spend": true}'
# -> {"proposal_id": "prop-0123456789ab", "job_id": "job-0123456789ab"}
curl -X POST http://localhost:8200/api/v1/repos/acme/widgets/-/setup/proposal/prop-0123456789ab/apply \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY") \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"acknowledged": ["live_address"]}'
# -> {"revision_id": 44}
```

## Verification runs

A check a job's sandbox cannot run, such as a gate that needs Docker, run by embry0 on the head the job pushed: a workflow of a separate verify repository, or a container on a dedicated rootless daemon. A repository turns them on with the settings document's `verification_runs` section ([configuration.md](configuration.md#settings-reference)); its `command` is empty by default, so none runs. Spec: [`docs/superpowers/specs/2026-12-10-verification-runs-design.md`](superpowers/specs/2026-12-10-verification-runs-design.md).

| Endpoint | Tier |
|---|---|
| `GET /api/v1/repos/{repo}/-/verification-runs/readiness` | any authenticated principal |
| `DELETE /api/v1/repos/{repo}/-/verification-runs/cache` | admin |

`GET .../verification-runs/readiness` says whether the repository's runs could run now, and why not, from the section as the repository reads it, without starting anything. It answers `{"repo", "enabled", "backend", "ready", "checks", "credential"}`: `enabled` is whether the section has a command, `ready` is `enabled` with every check holding, and each check is `{"name", "ok", "detail", "reason"}`, in order, each made only once the ones before it hold:

- `configuration`: what the section must say for the repository. `github_workflow` needs a `workflow_repository` of the repository's own owner that is not the repository itself, and a GitHub repository; `local_runner` needs a `runner_image`. `reason` is `not_configured`, `verify_repository_refused` or `forge_unsupported`.
- `credential` (`github_workflow`): a forge token bound with role `verify` to the repository or its owner ([credentials.md](credentials.md#the-verify-role)), else `no_verify_credential`. `credential` is it, shown as every resolution is.
- the backend: `backend` with `backend_down` when this process runs no such backend, else the backend's own checks. `local_runner`'s are `daemon`, `image`, `probe_image` (only while the deployment's own image is missing), `sweep` (only while its last sweep left something) and `egress`.
- `status`, when the section names a `status_context`, whatever the other checks say (a run posts whether a backend runs or not): whether the repository's forge credential may post the commit status, as embry0's latest post the forge took or refused said (a post is the only way to know, so none yet holds). Only a refused post fails it, with what the credential needs; a post that failed otherwise (a 5xx, a rate limit) says nothing about the credential. Its `reason` is null, since the runs go on without the status.

The answer is the same with the runs off, so a repository can be made ready before its command turns them on. A repository nobody registered, or one the caller's key does not cover, answers 404.

`DELETE .../verification-runs/cache` removes the repository's cache volume on the `local_runner` daemon (dependencies and build caches), so its next run starts without anything an earlier one left there. It answers 204 whether or not there was one, 403 for a key whose allowlist does not cover the repository, 404 for a repository nobody registered, 409 while a run of the repository uses the cache, and 503 when this deployment has no verify daemon, when it does not answer, or when it is being checked or swept for longer than twenty seconds. It writes the audit row `verification_runs.cache_removed`.

## Docker access (admin)

A sandbox profile with `dind_enabled` only *asks* for the shared Docker daemon
(DinD). A sandbox gets the daemon's client certificates and `DOCKER_HOST` when
its repo also holds this grant. **Code from a granted repo can control the
shared Docker daemon, including the proxies holding your tokens**: the daemon
runs every credential proxy and every other job's sandbox, so its certificates
are root on the Docker host. A profile, a stored qa.yaml or a job cannot set it.

| Endpoint | Tier |
|---|---|
| `PUT /api/v1/repos/{repo}/-/docker-access` | admin |

```bash
# Grant (or {"enabled": false} to revoke). 404 for an unregistered repo.
curl -X PUT http://localhost:8200/api/v1/repos/owner/repo/-/docker-access \
  -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"enabled": true}'
```

`GET /api/v1/repos` and `GET /api/v1/repos/{repo}` return the flag as
`docker_access`. Each change writes a `repo_docker_access_granted` or
`repo_docker_access_revoked` audit row. A sandbox whose profile asks for
Docker on a repo without the grant is refused before it starts, with
`ERR_INCOHERENT_CONFIG` and a message naming this endpoint.

## Retention preview (admin)

What the three retention sweeps (`JOB_LOG_RETENTION_DAYS` /
`JOB_LOG_DELETE_AFTER_DAYS`, `AGENT_SESSION_RETENTION_DAYS`,
`QA_IMAGE_RETENTION_DAYS`; see SECURITY.md, "Data retention") would remove if
they ran now. It is a dry run of the same code, so it removes nothing.
Each sweep runs at its configured number of days, or at the value in the
query, to see the effect of a setting before turning it on. A sweep with
neither reports zeros and `"retention_days": null`. A key with a
[repository allowlist](#repository-allowlist) reads zeros from every sweep:
what they would remove is every repository's.

| Endpoint | Tier |
|---|---|
| `GET /api/v1/admin/retention/preview` | admin |

```bash
curl "http://localhost:8200/api/v1/admin/retention/preview?job_log_days=30&job_log_delete_days=90&agent_session_days=30&qa_image_days=30" \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY")
# -> {"job_logs": {"configured_days": null, "configured_delete_after_days": null,
#      "retention_days": 30, "jobs": 412, "events": 9031, "bytes": 21400000,
#      "verification_runs": 12, "delete_after_days": 90, "deleted_jobs": 80,
#      "deleted_rows": 14200},
#     "agent_sessions": {"configured_days": null, "retention_days": 30,
#      "sessions": 380, "bytes": 61000000},
#     "qa_images": {"configured_days": null, "retention_days": 30, "images": 3,
#      "image_bytes": 1200000000, "volumes": 0, "volume_bytes": 0,
#      "kept": {"pinned": 1, "recent": 1}, "failed": 0, "errors": [],
#      "removed_images": [{"id": "sha256:…", "refs": ["…"], "last_used": "…", "bytes": 400700000}],
#      "removed_volumes": []}}
```

`verification_runs` counts the ended jobs' verification runs whose output
(`output_tail`, `failing_tests`, `report`) the sweep blanks with the events.
`job_log_delete_days` previews `JOB_LOG_DELETE_AFTER_DAYS` (reported as
`configured_delete_after_days`, `delete_after_days`, `deleted_jobs`, and
`deleted_rows` — the ended jobs and `job_logs` rows across all streams that
would be deleted in bounded batches).
`bytes` is what the redacted fields held in `job_logs`, and what the
sessions hold in `agent_sessions`; `image_bytes` and `volume_bytes` are the
sizes the daemon reports (`docker system df`, rounded), each image's own
layers only, and `null` when the daemon could not report them. `kept`
counts what stays, by reason: `pinned` (an active `qa_image_tags` row names
it), `recent`, `in_use` (a container uses it), `live_job` (its repo has a job
that has not ended), `not_ours`, `unchecked` (a lookup failed). The job log
dry run reads every old event, so on a large database it takes a while.

## API keys

Database API keys authenticate MCP, CLI and other machine clients with
`Authorization: Bearer <key>`. An operator mints keys for themselves, scoped at
or below their own tier; an admin also mints unowned service keys and sees and
revokes every key. The plaintext appears once, in the mint response. Settings
→ API keys in the dashboard does the same.

| Endpoint | Who |
|---|---|
| `GET /api/v1/apikeys` | operator (own keys), admin (all) |
| `POST /api/v1/apikeys` | operator, admin |
| `PUT /api/v1/apikeys/{key_id}/allowed-repos` | the key's owner, admin |
| `DELETE /api/v1/apikeys/{key_id}` | the key's owner, admin |

Two scopes sit off the read < operate < admin ladder, and only an admin mints
them: `merge`, the chat relay's (read, decide merge approvals, accept watcher
findings, and, bound to a user, answer agent questions as that user's person: a
merge key with no user answers none, see [who may answer](#who-may-answer)), and
`propose`, a chat assistant's for owner
proposals (read, and answer proposals: `POST /proposals/{id}/accept`,
`/decline`, `/snooze`). Any other mutation answers 403.

### Repository allowlist

A key may be limited to a list of repositories with `allowed_repos`. A
restricted key is refused, with a 403 whose detail starts with
`repo_not_allowed:`, whenever it would start, continue or stop work on any
other repository, or change its registration, its configuration or its
organization:

- `POST /jobs` (every pipeline; a job with no repository, such as an `http`
  or `none` context, is refused too);
- `POST /issues` (an issue without a repository is refused) and
  `PUT /issues/{id}` moving an issue to another repository (the new one).
  Acting on another repository's issue answers as acting on an issue that
  does not exist (below). `DELETE /issues/{id}` on an issue the key
  covers is refused when the issue has a descendant issue (a child, a
  grandchild and so on), or an active job, of a repository the key does
  not cover, whatever that issue's status; the refusal names the issue's
  own repository and says why, never the other one, which the log line
  and the audit row name;
- a write on the key's own item that would start work in a repository the
  key does not cover, refused the same way, naming only the item's own
  repository: `POST /cases/{id}/accept` on a finding whose retry runs on an
  issue that moved to such a repository,
  `POST /issues/{id}/inputs/{input_id}/answer` when the answer is the last
  blocking one and would resume the issue's waiting job of such a
  repository. Each tells the key one thing it does not otherwise read:
  that such work exists. (`POST /jobs/{id}/send-back` and closing on
  `POST /jobs/{id}/reject` act only on the job's own repository, for
  every key: a pull request address naming another is a 409.) No route starts a job for a key
  with an allowlist in a repository it does not cover, which a test walks
  over every route and MCP tool that can start one
  (`tests/unit/api/test_job_starts_inventory.py`);
- `POST /orgs/{owner}/context-audit/run` (the `repo` it names; a run that
  names none is refused, since it would start work on any repository under
  the owner);
- `POST /qa/images/build`, `POST /repos/bootstrap` and
  `POST /repos/{repo}/-/areas/map` (checked before the registration is
  read, so the answer is the same whether the repository is registered or
  not);
- the steps of setting up testing: `POST /repos/{repo}/-/setup/propose`,
  `POST /repos/{repo}/-/setup/proposal/{id}/apply` and `.../reject`,
  `POST /repos/{repo}/-/setup/skip-testing` and
  `POST /repos/{repo}/-/history/{id}/undo`;
- a repository's areas: `PUT /repos/{repo}/-/areas` (a dry run included)
  and `POST /repos/{repo}/-/areas/proposal/{id}/apply` and `.../reject`,
  each checked before the registration is read;
- changing a repository's registration or configuration: `POST /repos`
  (the repository it registers), `DELETE /repos/{repo}`,
  `PUT /repos/{repo}/-/active`, `/-/credentials` (a credential
  something beyond the key's list uses is refused too, below) and
  `/-/environment`,
  `DELETE /repos/{repo}/-/environment/{key}`, `PUT` and
  `DELETE /repos/{repo}/-/preferences` and `/-/qa-config`, `PUT` and
  `DELETE /config/context/repos/{repo}`,
  `PUT /standards/{owner}/{kind}/repos/{repo}` and `PUT` and
  `DELETE /watcher/stacks/{owner}/{name}` (the stack's repository). The
  repository is the one the path names, checked before anything is read, so
  the answer is the same whether it is registered or not;
- changing an organization: `POST /orgs` (registering an owner, again
  or not), `PATCH /orgs/{owner}`, `PUT /orgs/{owner}/status`,
  `POST /orgs/{owner}/probe`, `/discover`,
  `/webhook` and `/actions` (and each repository its `repos` names, a
  `failed` result under the name the body gives, before discovery's facts
  are read, so the same whether or not discovery saw it),
  `POST /orgs/{owner}/needs/{id}/dismiss` and `/reopen`, and
  `PUT /standards/{owner}/{kind}`. A key covers an owner when one of its
  repositories is under it and it covers every repository registered under
  it, a repository registered under an old slug `REPO_RENAMES` maps into
  the owner included, since these change all of them; any other owner is
  refused naming `<owner>/*`, saying the key must cover every repository
  registered under the owner. A credential for a whole owner, an `owner`
  binding (`PUT /credentials/bindings`) or an organization's credential
  (`POST /orgs` setting one, or replacing the stored one), takes a key
  without an allowlist whatever its list covers: it reaches repositories
  registered later. Such a key binds a credential to each repository
  (`PUT /repos/{repo}/-/credentials`) instead.
  `POST /orgs/{owner}/context-audit/run` is a repository's
  work: it takes the repository its `repo` names, under an owner one of the
  key's repositories is under;
- the [knowledge maps](#knowledge-maps), which belong to a forge owner,
  changed only by a key that covers the owner as above. `PUT /maps/{slug}`,
  `POST /maps/{slug}/marks`, `POST /maps/{slug}/send`,
  `DELETE /maps/{slug}` and `PUT /maps/{slug}/owner` on a map of another
  owner are refused naming `<owner>/*`, and a map that belongs to no owner
  is refused as work with no repository is. Uploading, marking and sending
  also check the repository of the map or the part, as before; an upload
  checks each part's `repo`, and replacing, deleting or giving away a
  stored map checks that map's `repo`.

The MCP tools reach embry0 through these routes with the caller's key, so
they are covered too. Matching ignores case and follows `REPO_RENAMES`
([configuration.md](configuration.md)): an entry naming a repository's old
slug also matches its current one, and the reverse. Each refusal logs
`api_key_repo_refused` with the key's name and id (never the key), the
repository and the action, and writes an `apikey.repo_refused` audit row.
The row's actor is `embry0:repo-allowlist`, with the key and its caller in
`details`, and `GET /audit` never shows such a row to a key with an
allowlist: an admin reads it, the refused key does not.

The list is also a read boundary: a key reads only its repositories' work
and data. These routes narrow to the key's repositories today, by one rule
(`key_covers` in `embry0/api/repo_allowlist.py`, applied to what is stored
about repositories and owners by `embry0/api/repository_reads.py`, to jobs
by `embry0/api/job_allowlist.py`, to issues by
`embry0/api/issue_allowlist.py` and to healing cases by
`embry0/api/case_allowlist.py`, and to the audit log by
`embry0/api/audit_allowlist.py`). No read is left for the whole
deployment: the container logs, whose lines cannot be told to belong to one
repository, are refused to such a key (below).

Everything below narrows to the repositories the key covers:

- `GET /decisions`, `GET /proposals`, `GET /asks/due`, `GET /asks`,
  `GET /leads`, `GET /handoffs`, `GET /world` (its parties, quests, inbox,
  loot, regions, frontier, dungeons and recent diary tiers),
  `GET /world/characters/{agent}` (its quest log), and `GET /progression`
  and `GET /progression/preview` (their diaries, recent diary tiers,
  achievements' evidence and quests' places) list only what is in
  repositories the key covers. A list that pages in its query, the
  parties, inbox, loot, quest log, quests to review, leads, hand-offs and
  asks among them, is narrowed before its page is cut, so the key's own
  work is on it however much newer work another repository has. An
  achievement or a quest still shows; its evidence or place is null unless
  it names a repository the key covers, or, for evidence, characters
  rather than work. The account's and the characters' experience, levels,
  skills and achievements, the recent entries and the preview's `changes`
  count only the key's repositories' work (below).
- Totals. These count, for a key with an allowlist, the work of the
  repositories it covers alone, in the query, exactly as a deployment
  holding only those repositories counts it: a job by the
  repository it works on (its `repo`, else its git `context`'s), an agent's
  run by its job's, an issue and a background feature's model call by their
  own `repo`; work of no repository is counted by no such key.
  `GET /stats`: the jobs, their outcomes, costs and failure categories, the
  pull requests, the background features' spend, the issues, the recent and
  the costliest issues (each with only its jobs in those repositories: a
  job of another repository on an issue that moved after it ran is left
  out),
  the cost by repository, the tokens by agent, and the pre-built QA images;
  its `credentials` count the credentials the key reads, as
  `GET /credentials` lists them, with no environment key in
  `env_fallback_keys`. `GET /traces` (with every filter, its pages and its
  `total`) lists only the runs of the jobs the key reads, narrowed before the
  page, so `?job_id=` another repository's job answers as a job with no
  runs; a page holds 1 to 200 runs. The characters' quest totals (`stats`
  in `GET /world` and `GET /world/characters/{agent}`: quests, outcomes,
  average cost and time, the last quest, the ratings) count only the quests
  in those repositories. `GET /progression`, `GET /progression/preview`,
  `GET /world` and `GET /world/characters/{agent}` read the progression of
  those repositories' work alone, as a deployment holding only them would
  compute it: the account's and the characters' experience, levels, skills,
  rares and achievements, the quests, the quest points and the cloak trim
  and quest cloak they earn, the repo diaries, the recent entries, and the
  preview's `changes`. A key's set of repositories is folded as one, with a
  rollup of its own ([progression.md](progression.md#how-experience-is-read)). The setup cost
  (`GET /repos/{repo}/-/setup/cost`) counts the recorded setup runs, and
  their typical cost, of those repositories. The MCP `stats` tool reads
  `GET /stats`, so it is narrowed too. A test compares every GET route's
  answer to such a key before and after another repository is given work of
  every kind a total counts (`tests/unit/api/test_aggregate_reads_inventory.py`).
- Jobs. A job belongs to the repository it works on: its `repo`, else the
  repository its git `context` names. `GET /jobs` (with every filter, its
  pages and its `total`), `GET /queue`, `GET /sandboxes/active`,
  `GET /qa/repos` and, for a repository, `GET /qa/repos/{repo}/runs`,
  `/apps/{app}/history`, `/cache/analytics` and `/flake` count and list only
  the jobs and QA runs of repositories the key covers, narrowed in the query
  before the page is cut. Another repository's job, a job with no
  repository among them, reads exactly as a job that does not exist, status,
  headers and body: `GET /jobs/{id}` and every route under it (its inputs,
  events, verification, agents' sessions, deliverables and their downloads,
  QA workspace, attempts, results, screenshots and artifacts), and a QA run,
  `GET /qa/runs/{id}` and every route under it. The MCP job tools read
  through these routes, so they are narrowed too.
- Issues. An issue belongs to its `repo`. `GET /issues` (with every
  filter, its pages and its `total`) lists only the issues of repositories
  the key covers, narrowed in the query before the page is cut. Another
  repository's issue, an issue with no repository among them, reads exactly
  as an issue that does not exist, status, headers and body:
  `GET /issues/{id}`, `/activity` and `/inputs`. An issue the key reads
  lists only the children and the jobs of repositories the key covers, and
  every issue's `children_count`, `children_closed_count`, `jobs_count` and
  `active_agent` count only those. An agent's question is asked by a job
  about an issue, so it belongs to both: an issue's questions
  (`GET /issues/{id}/inputs`) and a job's (`GET /jobs/{id}/inputs`) list
  only those whose job, and whose issue, are of repositories the key covers,
  and so do the questions `GET /asks/of` lists of the jobs a person started
  (each such job titled from its task, not from an issue the key does not
  read); answering any other one, on these routes or in a chat
  (`POST /asks/jobs/{id}/answer`), answers as a question that does not
  exist. A job names no issue the key does not read: its `issue_id` is null in
  `GET /jobs` and `GET /jobs/{id}`; nor does an issue name such a parent:
  its `parent_issue_id` is null in `GET /issues`, `GET /issues/{id}` and
  what `PUT /issues/{id}` and `POST /issues/{id}/triage` answer. Such an
  issue reads in every way as one whose parent was deleted (the reference is
  then set null): `GET /issues` lists it among the top-level issues, its
  default, and the progression does not count it as a side quest. Work can
  cross repositories this way when an issue moves after its job ran. A
  key's own write never changes a parent the key does not read: changing a
  child's status does not recalculate that parent's, and the change is not
  refused, since a refusal would tell the parent exists. The pipeline's own
  recalculation when a job finishes is different: it follows the children,
  whoever started the job, so a parent's status still moves when its
  children's jobs finish. A key's
  action never links new work to an issue it does not read:
  `POST /jobs/{id}/run-again` starts the new job with no issue
  ([Reviewing a job](#reviewing-a-job)). An action on an existing job
  (`POST /jobs/{id}/resume`, `/cancel`) keeps the link the job was made
  with, and its answer names no issue. Deleting an issue the key reads
  tells it one thing it does not otherwise read: the delete is refused,
  naming only the issue's own repository, when the issue has a
  descendant issue or an active job of a repository the key does not
  cover, before the delete looks at that issue's status or at how large
  the subtree is. The MCP `issue_list`, `issue_get`, `job_get`,
  `job_list`, `job_inputs` and `job_answer` tools read through these
  routes, so they are narrowed too.
  A key with an allowlist cannot create an issue with no repository, so it
  never reads one.
- Healing cases. A case belongs to the repository it is filed on, its
  `repo`: a watcher finding's stack, the repository a signal names or is
  mapped to, the repository of the ticket it was opened from, an
  organization need's one repository. `GET /cases` (with every filter, its
  pages, its `total` and its `next_cursor`) lists only the cases of
  repositories the key covers, narrowed in the query before the page is cut.
  Another repository's case reads exactly as a case that does not exist,
  status, headers and body, on `GET /cases/{id}`, and accepting or closing
  it answers as for a missing case (below). So does a case filed on no
  repository: the case an organization need covering several repositories,
  or none, files on its owner, and a case filed on nothing. The title and
  note of a case filed on an owner are the need's words as stored, counted
  over every repository the need names, so a key with an allowlist reads the
  need itself, narrowed, on `GET /orgs/{owner}/needs` (below), where
  dismissing it closes the case. A need, and a merge approval, names no case
  the key does not read (its `case_id` is null). A case the key reads lists
  only the jobs that work on a repository the key covers and the pull
  requests in one (a pull request is in the repository its GitHub or GitLab
  address names; an address that names it otherwise, an API URL, a GitLab
  served under a sub-path or a project `GITLAB_REPO_MAP` maps to another
  slug, is not read as the key's and is hidden: more is hidden than must be,
  never less), and its row in `GET /cases` counts (`jobs_count`,
  `prs_count`) and picks (`pr`) only those; a pull request whose job the key
  does not read names no job (`job_id` null). Its `issue_id`,
  `parent_case_id` and `caused_regression_case_id` are null when they name
  an issue or a case the key does not read, its `merge_sha` is null when it
  is the merge of a pull request the key does not read (its `stage`, its
  stage times and `fix_deployed` stay; `stage` and `resolution_path`
  describe the case's own lifecycle, even when its fix merged in a
  repository the key does not read), and its history (`events`) leaves out
  every event that names, in its detail or its key, a job, a pull request,
  an issue or a case the key does not read. Work crosses repositories this
  way when an issue moves after its job ran, or a pull request in another
  repository names the case's ticket. The MCP `case_list`, `case_get`,
  `case_accept` and `case_close` tools reach these routes, so they are
  narrowed too.
- What names a job of another repository. The lists of things that are
  each a job's, `GET /merge-approvals`, `GET /watcher/runs` (with
  `?stack=` another repository, as a stack with no ticks) and a knowledge
  map's work (`GET /maps/{slug}/work` and a part's in
  `GET /maps/{slug}/parts/{node}`), hold only those of the repositories the
  key covers, narrowed in the query before the limit; another repository's
  merge approval, `GET /merge-approvals/{id}`, reads as one that does not
  exist (404). A view of a repository names no job id of a repository the
  key does not cover: `last_audit_job_id` in `GET /repos/{repo}`,
  `GET /standards/{owner}` and `GET /standards/{owner}/{kind}/repos/{repo}`,
  and `job_id` and `job_status` in `GET /repos/{repo}/-/setup/proposal`,
  are null, and the checklist (`GET /repos/{repo}/-/readiness`) names
  neither the setup job nor a pull request a job opened.
  Since the repository reads (below), such a view of a repository the key
  does not cover reads as a repository nobody registered, and an owner's
  context audits survey only the repositories the key covers.
- Repositories. Another repository, registered or not, reads exactly as a
  repository nobody registered, with nothing stored for it, status, headers
  and body: `GET /repos/{repo}` and every read under it (its preferences,
  variables and the merged ones, a variable's value, test setup, credential
  bindings, history, checklist, test setup proposal, setup cost, slop-o-meter,
  areas and the newest map of them, and their old paths without `/-/`), its agent context
  (`GET /config/context/repos/{repo}`), its standard's state
  (`GET /standards/{owner}/{kind}/repos/{repo}`), its watched stack
  (`GET /watcher/stacks/{owner}/{name}`; ticking it,
  `POST /watcher/run?stack=`, answers 404 `<stack> is not a watched stack`
  whether or not it is watched, and the refusal is logged and audited) and
  its settings layer
  (`GET /config/settings?repo=`, the effective values, the revisions and a
  revision; and undoing one of its changes,
  `POST /config/settings/revisions/{id}/undo`, answers as a change that
  does not exist, naming no repository). So none of its setup state shows: a proposal's status, timing,
  failure, notes, smoke results and proposed setup, a standard's audit score,
  findings and exceptions. Nothing is read past what is stored for it:
  `GET /repos/{repo}/-/credentials` resolves nothing (a key without a list
  sees what an unregistered repository would fall back to, its owner's and
  the deployment's credentials), `/-/setup/cost` names no account to pay,
  and `/-/environment/detect` does not ask the forge.
  `POST /repos/{repo}/-/qa-config/check`, which stores nothing, checks the
  setup as for an unregistered repository: no variables of its own and no
  Docker access. An old path that also names a registered repository the key
  does not cover keeps its old meaning, as when nobody registered it, instead
  of answering 409. `GET /credentials/resolve?repo=` another repository is
  refused (403), whatever is stored, as `GET /run-with/keys?repo=` is. The
  lists, `GET /repos`, `GET /setup/proposals`, `GET /areas/proposals`, `GET /config/context/repos`,
  `GET /watcher/stacks` and `GET /config/settings/layers`, hold only the
  repositories the key covers, narrowed in their query; `POST /watcher/run`
  with no stack named ticks only the stacks the key covers, and answers a
  key that covers none as a deployment watching none (503
  `watcher not initialized`); `GET /hosts` and
  `GET /hosts/{id}` link each host only to them; `GET /credentials/bindings`
  has no bindings for another repository. The readiness check
  (`GET /health/ready`) lists in `checks.watcher_stacks` only the stacks of
  the repositories the key covers; its overall `status` and
  `checks.watcher` are the deployment's, which any caller reads, a caller
  without a key included (it reads no `watcher_stacks`).
- Owners. What belongs to an owner as a whole is read only by a key that
  covers the owner as a whole, the rule that lets it change them: one of its
  repositories is under the owner and it covers every repository registered
  there. To any other key the owner reads as one nobody registered:
  `GET /orgs/{owner}` and its repositories' facts, discovery runs, webhook,
  needs and context audits answer 404 `no organization <owner>`, `GET /orgs`
  leaves it out, its standard (`GET /standards/{owner}/{kind}`, its versions,
  and the `standards` of `GET /standards/{owner}`) is not there, its settings
  layer answers 404, `GET /credentials/bindings` has no `owner` bindings for
  it, and its map of no repository is not there. Within an owner it covers
  as a whole, a key reads only the repositories it covers, though discovery
  reads every repository under the owner: the facts of a repository nobody
  registered and its list leaves out are not listed; each need names only
  its repositories, its title and what its action names counted again for
  them (the webhook hosts it lists are only those their hooks deliver to,
  kept per repository in `hosts_by_repo`), and a need naming none of them, or comparing the owner's record
  with the whole listing (`count_gap`), is not there for it, and dismissing
  or reopening one answers as a missing need (404); a need names no case
  the key does not read, such as one filed on the owner (its `case_id` is
  null, there and in what dismissing and reopening answer); a discovery run's
  counts (`repos_total`, `repos_seen` and its summary's) count only its
  repositories, without the `count_gap`; the organization's `repo_count`
  is its newest finished run's count of them, the forge probe's
  `repo_count` is null, and its `sample_repo` is null unless it names one
  the key covers.
  `GET /standards/{owner}` lists the states of the repositories it covers
  under any owner. A repository's own effective settings
  (`GET /config/settings/effective?repo=`) still show what its
  organization's layer sets for it.
- The deployment's credentials. What the forge's host and the global pool
  bind is every repository's: `GET /credentials/bindings` with
  `scope_kind=host` or `global` has no bindings for a key with an
  allowlist, whatever its list covers, as an owner it does not cover as a
  whole has none. A forge resolution of a repository the key covers is
  held to the same rule wherever it is read: `GET /repos/{repo}/-/credentials`
  (`effective.forge`) and `GET /credentials/resolve` keep the trace's steps
  at the repository, and at its owner when the key covers the owner as a
  whole, and put one line, `(the deployment's credentials)`, for the steps
  at the host, the global pool, the environment or an owner the key does
  not cover as a whole. A credential resolved there is the deployment's,
  unnamed: `"id": null`, `"label": "(the deployment's)"`, `"host": ""` and
  `"source": "deployment"`, and the checklist (`GET /repos/{repo}/-/readiness`)
  says the repository uses the deployment's forge account. A missing
  credential's message ends with that trace. An unavailable credential
  pinned at a scope the key does not read answers it as nothing resolving
  does, 404 with the missing credential's message (and
  `/-/environment/detect` as a template nothing it may use can read), so
  the answer does not tell that the scope pins one. The key still reads
  whether its repository resolves.
- Model accounts. A model account bound to the repository, its owner or
  the global pool is one a job on the repository may run with, which the
  key chooses by label (`GET /run-with/keys`, [Run with](#run-with)), so
  it reads to the key wherever it appears, as to any key: in
  `GET /credentials/resolve?role=llm`, in `effective.llm`, with its steps,
  and as the account `GET /repos/{repo}/-/setup/cost` says a setup run is
  `paid_from`. An unavailable one pinned at the owner's scope answers 409
  naming it. A model account the environment serves is not one to choose,
  and reads as the deployment's, as above. `GET /run-with/keys` answers
  such a key only for a repository its list covers: without `repo` it is
  refused, as work with no repository is.
- A job's error, its events and what is posted about it name no
  credential and carry no trace, whoever reads them: a resolution that
  found nothing says so and names the provider, and a pinned credential of
  the owner or the deployment that cannot be used is not named; each ends
  with `; GET /credentials/resolve?repo=<repo> shows why` (with
  `&role=llm&provider=<provider>` for a model account), the dry run that
  shows each reader the steps it may read. `GET /credentials` lists only the
  key's own credentials.
- Repository discovery. `GET /github/discoverable-repos`,
  `GET /gitlab/discoverable-projects` and `GET /github/repos` list, to a key
  with an allowlist, with the credentials that are its own only (as
  `GET /credentials` lists them: one only its repositories use, or one it
  created that nothing uses yet), never another repository's, an owner's or
  the environment's token, and only the repositories its list covers. Its
  listing is read for it alone, never from or into the cache every other
  caller shares. With no credential of its own it is answered as a
  deployment with none: `400 No GitHub token configured`, or GitLab's
  `configured: false`.
- The deployment's own records. What belongs to the deployment as a whole,
  rather than to a repository or an owner, reads to a key with an allowlist
  in two ways (`embry0/api/deployment_reads.py`). What every repository's
  jobs run on reads as to any key: the agents and whether a provider can run
  each one's model, the skills, the pipeline templates, the sandbox profiles,
  the global agent context, the models in force, the settings document's
  values and revisions, the content pack, the hosts (linked only to its
  repositories, above) and the names of the global variables. The
  deployment's own records read as a deployment that has none would answer
  them: `GET /users`, `GET /handoffs/people`, `GET /people` and `GET /people/suggestions` list nobody, and `GET /people/{id}` is a 404;
  `GET /config/providers/{name}/usage` answers `not_configured`, asking the
  provider nothing; `GET /config/models` has no provider's
  `credential_source`, no `base_url` the environment sets and no
  `last_probe`, and `GET /config/provider` reads `api_key_set` and
  `oauth_token_set` false; `GET /config/integrations` reads its
  `trigger_labels`, and every other field as unset; `GET /admin/retention/preview`
  reads nothing to remove, each sweep at the days it would run at, and reads
  nothing to say so; `GET /environment/global`, and the global variables in
  `GET /repos/{repo}/-/environment/resolve`, give each variable's `key`,
  `var_type`, `scope` and `required`, its `value` as `****`, no
  `masked_preview` and an empty `description`. Who changed the
  deployment's settings document (`updated_by`, a revision's `actor`, an
  effective value's `set_by` from the deployment's document) and the content
  pack (`created_by`) reads as to a caller that is not an admin: `null` for a
  person, whatever the key's tier; who changed a layer of its repository or of
  an owner it covers as a whole reads as before. Revealing a global variable
  (`GET /environment/global/{key}/reveal`) is refused with the 403 of a
  deployment-wide write, logged and audited, before the variable is looked
  up, so a name that does not exist answers the same.
- The audit log. A row is about the repositories its action names it by
  (`embry0/audit/subjects.py`): the repository in its details, its issue's,
  its job's (and its follow-up job's), its merge approval's, its
  hand-off's, a repository's settings layer or credential binding.
  `GET /audit` (with every filter, its pages and its `total`) lists to a key
  with an allowlist only the rows about repositories its list covers, every
  one the row names, whoever wrote them, narrowed in the query before the
  page is cut. A row about no repository it does not read, whoever wrote
  it: an owner's (an organization's change, its settings layer, an owner's
  credential binding, a map moved between owners) and the deployment's (a
  key, a person, a credential, a host, a model, an agent, a skill, the
  deployment's or the global settings). Its own actor opens nothing more:
  an actor is not one key's, since a key a person mints from a session is
  recorded under the person's email, as the person's own changes are, and
  keys of one name share `key:<name>`. A refusal's row it never reads
  (below).
  `GET /audit/actions`, the Audit filter's list, offers it only the actions
  of the rows it reads (a current action whose rows, under its name or one
  it replaced, it reads, and a retired name such a row carries); the actor
  filter is matched within those rows.
  Whatever its tier, it reads who wrote each of those rows as a caller
  that is not an admin does: its own actors and embry0's (`embry0:…`), and
  `null` for anyone else's; the same for each person a row's details name
  (`decided_by`, `accepted_by`, `closed_by`, `by`, `to`, `actor`,
  `created_by`, `updated_by`, `answered_by`, `requested_by`, at any depth).
  An actor filter naming anyone else finds nothing (`total` 0), as below
  admin. A detail naming the deployment's own configuration (where
  notifications go and the chat, `slack_webhook_url`, `telegram_chat_id`,
  `webhook_notify_url`; which tracker team files which repository's work,
  `linear_repo_map`; a tracker target, `tracker_target`, `team_id`,
  `project_id`; embry0's own Teams bot, `teams_app_id`, `teams_tenant_id`,
  `teams_catalog_app_id`, `bot_public_base_url`, `teams_bot_name`,
  `teams_bot_short_description`) reads `null` to it. An issue's activity
  (`GET /issues/{id}/activity`) is its rows read the same way, but for
  these: it is a collaboration view, and reads its actors and details to
  every reader of the issue.
- The container log routes. `GET /logs/query` and `GET /logs/containers`
  are refused to a key with an allowlist, whatever its tier
  ([Container logs](#container-logs)): a line cannot be told to belong to
  one repository.
- A job's streams. `POST /jobs/{id}/events-token`,
  `POST /jobs/{id}/qa/log-stream-token` and `POST /qa/runs/{id}/events-token`
  mint, for another repository's job, a token like any other, as they do for
  a job that does not exist. The stream it opens, the job's WebSocket, its
  live QA log or its QA run's events, sends nothing, as the stream of a job
  that does not exist sends nothing. A stream opened with the key in an
  `Authorization` header holds it to the same rule. A token is checked when
  it is minted and not again: for its 15 minutes it outlives its key being
  revoked, and in the same way it keeps what the key covered when it was
  minted, whatever the key's list becomes meanwhile.
- Reading one item of another repository, `GET /proposals/{id}`,
  `GET /decisions/{id}` and `GET /world/quests/{id}`, answers exactly as an
  item that does not exist (404).
- Acting on one item of another repository answers exactly as acting on an
  item that does not exist: `POST /proposals/{id}/accept`, `/decline` and
  `/snooze` and `POST /decisions/{id}/send-to` with 404,
  `POST /handoffs/{id}/return` and `/cancel` with 404,
  `POST /asks/{id}/sent` with 409, `POST /asks/answer` with 404,
  `POST /cases/{id}/accept` and `/close` with 404 (a case filed on an
  owner or on no repository is no key's with an allowlist, below; its
  refusal names `<owner>/*` or `(no repository)`),
  `POST /merge-approvals/{id}/decide` with 404 (after the
  checks a decision of a missing approval answers first, its form, its
  word and its chat), `POST /merge-approvals/{id}/verification-run` with
  404, and every action on one job with the job's 404:
  `POST /jobs/{id}/resume`, `/cancel` and `/inputs/{input_id}/answer`,
  `PUT /jobs/{id}/done-when`, and the [review](#reviewing-a-job)
  `PUT /jobs/{id}/evaluation`, `POST /jobs/{id}/send-back`, `/run-again`,
  `/dismiss` and `/reject` (and their old paths under `/world/quests/`),
  every action on one issue with the issue's 404 (`PUT /issues/{id}`,
  `DELETE /issues/{id}`, `POST /issues/{id}/triage`, `/sync` and
  `/inputs/{input_id}/answer`), and answering a question whose job or issue
  is another repository's, through `POST /issues/{id}/inputs/{input_id}/answer`
  or `POST /jobs/{id}/inputs/{input_id}/answer`, with the 404 of a question
  that does not exist (`Input not found`). So no answer tells whether the
  item exists.

A list or a read is narrowed, not refused, so it logs and audits nothing.
An action is refused: it logs `api_key_repo_refused` and writes an
`apikey.repo_refused` audit row as the refusals above do, though its answer
is the missing item's, and the key reads nothing back that acting on a
missing item would not have left. An ask names only its decision: its repository is
read back from the row the decision comes from (a finished job, an issue, a
watcher case, a lead, an answered proposal), else from the open decisions.
An ask about an audit finding that was never answered and is no longer
offered has no repository to read back, so a key with an allowlist neither
lists it nor acts on it.

Omitting the list, or sending an empty one, leaves the key unrestricted;
every key minted before the allowlist existed is unrestricted. The
knowledge maps list and answer only the maps a key reads (above).

A restricted key changes nothing that belongs to the deployment rather than
to a repository or an owner, as it writes no settings document's
deployment layer: these steer every repository's jobs. Its writes to the
global variables (`PUT /environment/global`), the agent context
(`PUT /config/context`), the agents, the skills, the sandbox profiles, the
pipeline templates, the hosts (their links to repositories included), the
people (`/users/{id}/…`), the integrations, the models and their providers,
the credential import and model-account sign-in, the progression rebuild,
a repository's Docker access (`PUT /repos/{repo}/-/docker-access`, its own
repository's included: the daemon runs the proxies and every other
sandbox), credential bindings for a host or for every repository, creating
a credential (`POST /credentials`) and rotating one
(`POST /credentials/{id}/rotate`), whoever uses it, are refused with
a 403 `repo_not_allowed` naming `(the deployment)`, logged and audited as
the refusals above are. A new or rotated secret joins the one set every
repository's job output, traces and log lines are redacted with, and a new
account joins every other caller's repository discovery, whatever the
credential is later bound to; finishing a model account's sign-in
(`GET /credentials/xai/device-login/{id}`, which stores the account and
binds it for every repository) is refused the same way, before the login is
looked up. Parts of a write to its own repository are the deployment's too.
A watched stack's LogQL selectors (`logql`, `settings.deploy_logql`), the
containers its analysis may read (`settings.context_proxy_container_allowlist`),
its tracker and tracker target, and the settings that bound what it spends
from the shared budget (`interval_seconds`, `job_budget_usd`,
`job_timeout_seconds`, `max_full_cap_analyses_per_day`, `max_log_lines`,
`max_lookback_seconds`, `skip_known_hours`, `skip_unchanged_mode`) or start
fix jobs without a person (`auto_accept` and the other `auto_accept_*`)
choose lines from every
container the
deployment ships, write into a team's tracker and draw on the shared caps:
such a key keeps them as stored, changing only `enabled` and the
repository's settings, what counts as a finding (`min_log_lines`,
`max_open_proposals`, `max_deferred_findings`, `proposal_window_days`,
`spike_factor`, `spike_min_count`, `regression_silence_seconds`,
`log_clustering_mode`, `signature_masks`), and
creates no stack (`PUT /watcher/stacks/{owner}/{name}`,
compared with the stored stack while its row is held), nor runs the
organization's `watch` action (`POST /orgs/{owner}/actions`, a dry run
included), which makes stacks. A test setup's `cache.turbo_remote` hands
the repository's QA sandboxes the Turbo remote-cache token every such
repository shares: such a key keeps it on where an admin turned it on and
may turn it off, but never turns it on, by `PUT /repos/{repo}/-/qa-config`,
applying a setup proposal or undoing a change (checked against the stored
setup while its row is held). Onboarding never turns it on, whoever
started the job: its draft comes from the repository (a committed
`.onboard/qa.yaml` included), so a draft that turns it on over a setup that
has it off, or over none, is not stored and the job fails saying so; an
operator turns it on explicitly. An onboarding job such a key starts
(`POST /jobs {"pipeline": "onboard"}`, the organization's `onboard` action,
or running one again) also replaces no setup that has it on. A settings
layer's `verification_runs.workflow_repository` names a
[verify repository](verification-runs.md), which nobody may then register
nor give a QA config: such a key sets it only to a repository its list
covers, by `PUT /config/settings`, `PATCH /config/settings/{section}` (a dry
run included) or undoing a change, and keeps one the layer already holds.
It binds, changes, verifies,
deletes or probes an owner with (`POST /orgs/probe`) only its own
credential: one only its repositories
use, or one it created that nothing uses yet, which since it creates none
is one it created before it had a list. A credential records the id of the
key that created it, so another key of the same name never counts as its
creator, and one created before that id was recorded is no restricted
key's. One something else uses
(another repository, an owner, a host, every repository, an organization, a
skill source) is refused as the deployment's, and a probe with it answers
as with a credential that does not exist; one someone else created that
nothing uses yet answers as a credential that does not exist, a bind of it
whatever else is wrong with the binding. A probe that names no credential
acts with the deployment's own token for the owner, and is refused, as a
change to an owner is, at an owner the key does not cover as a whole. A
`run_with` naming a key that is neither its own nor one a job on the
repository resolves (bound to it, its owner or the global pool, for a
repository its list covers) answers as a key that does not exist. That check
and the write are one transaction holding the credential's row, so a
binding made meanwhile waits for it; every bind takes the credentials in
id order, so two binds never wait on each other. `GET /credentials` lists
to it only its own, and `GET /apikeys` only the keys within its list.
`POST /pipelines/validate` stores nothing and stays open to it. A restricted key may not mint
keys or change any key's allowlist, its own included, since a key it minted
would carry no restriction. It revokes only keys whose allowlist is within
its own, itself included, never a key without one; `DELETE /apikeys/{id}`
on any other key answers as on a key that does not exist. For an agent
that should only dispatch, mint an `operate` key with the list.

```bash
# Mint a key that may only start work on acme/widgets
curl -X POST http://localhost:8200/api/v1/apikeys \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY") \
  -H "Content-Type: application/json" \
  -d '{"name": "dispatch-bot", "scope": "operate", "allowed_repos": ["acme/widgets"]}'

# Replace the list (or send {"allowed_repos": []} to lift it). Effective at once.
curl -X PUT http://localhost:8200/api/v1/apikeys/key-0123456789ab/allowed-repos \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY") \
  -H "Content-Type: application/json" \
  -d '{"allowed_repos": ["acme/widgets", "acme/widgets-docs"]}'
```

Each change writes an `apikey.allowed_repos_changed` audit row with the list
before and after.

## Audit log

```bash
# Newest-first rows; admins see every row, other callers the rows they wrote, and a key with a repository
# allowlist only the rows about its repositories
curl "http://localhost:8200/api/v1/audit?action=qa.job_created&limit=50" \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY")

# Every action a row can carry, with its label (the dashboard's filter list); to a key with a repository
# allowlist, the actions of the rows it reads
curl http://localhost:8200/api/v1/audit/actions \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY")
# -> {"actions": [{"action": "user.login", "label": "Signed in", "replaced_by": null}, ...]}
```

An issue's activity is that issue's rows, read as `GET /audit` reads
rows: newest first, a key with a repository allowlist reads only those
about its repositories and no refusal's, and every row's `details` are
redacted. It stays a collaboration view: every reader who can see the
issue sees who acted, embry0's own actors as before.

```bash
curl "http://localhost:8200/api/v1/issues/$ISSUE_ID/activity?limit=50" \
  -H @<(printf 'Authorization: Bearer %s' "$EMBRY0_API_KEY")
# -> [{"id": 41, "action": "issue.triaged", "actor": "sam@example.com", "details": {...}, "issue_id": "...", "created_at": "..."}, ...]
```

The action names live in one registry, `embry0/audit/actions.py`. Each
event has one name: a QA, onboard or pull request review job writes one
`qa.job_created`, `onboard.job_created` or `pr_review.job_created` row,
whose actor is the job's actor. Rows written before that also carry a
second, underscore-spelled copy (`qa_job_created`, `onboard_job_created`,
`pr_review_job_created`); the registry does not list those.

A row's action never changes, so a renamed action's older rows keep its old
name. `GET /audit/actions` lists each old name last, with the label of the
action that replaced it and that action's name in `replaced_by`. A filter
by the new name finds the old rows too, and a filter by the old name finds
only those. The review of a job is one such rename: rows written before it
moved out of the world say `quest.evaluated`, `quest.sent_back`,
`quest.rejected`, `quest.restarted` and `quest.dismissed`, which are now
`job.review.evaluated`, `job.review.sent_back`, `job.review.rejected`,
`job.review.restarted` and `job.review.dismissed`.

### Who changed something, outside the audit log

Change-history routes show who changed something the way `GET /audit`
shows rows (`embry0/api/actor_visibility.py`): an admin (an admin session,
the master key, an admin-scope key) sees every name, and anyone else sees
their own name and `null` for anyone else's. Your own name is the one your
changes are recorded under: your session's email, your key owner's email,
or `key:<name>` (`key:<id>` for a key with no name). The fields:

- the settings document's `updated_by`, a revision's `actor` and a key's `set_by`;
- the progression pack's `created_by`, on the pack in effect, the draft and the versions;
- a repository's history (`actor`), and `qa_config_updated_by` on `GET /repos/{repo}`;
- merge approvals' `decided_by`, including the answer to a `decide` on an ask someone else already decided;
- a setup proposal's `created_by` and `decided_by`;
- `created_by` on a standard's versions, on credential bindings and on an organization's registration.

An actor in embry0's own namespace (`embry0:`, such as `embry0:master-key`
for a change made with the master key, or `embry0:bootstrap` for the
settings imported at boot) is shown to everyone on these routes: it names
no person.

Collaboration fields name people working together and stay visible to
every signed-in key: who started a job (`dispatched_by`) and set its
done-when list, who answered or skipped a question, who acted on an issue
(its activity), who handed a decision over or closed a hand-off, who
answered an ask, a map part's marks, sends and upload, and who reviewed a
job (an evaluation's `by`).

## Sandbox visibility

```bash
# List running sandbox containers (ops)
curl http://localhost:8200/api/v1/sandboxes/active \
  -H "X-Requested-With: XMLHttpRequest"
```

## WebSocket streaming

The handshake takes a short-lived token scoped to one job, never an API key.
Mint it with an operator or admin key; a read or merge key gets 403, and can
page the same events from `GET /api/v1/jobs/{job_id}/logs/events?since_seq=`
instead. A browser signed in with SSO needs no token: the session cookie
authenticates the handshake. A key limited to a
[repository allowlist](#repository-allowlist) that mints a token for a job
outside it gets a token like any other, and the stream it opens sends
nothing, as the stream of a job that does not exist does. A token is valid
for its 15 minutes whatever happens to the key that minted it: it outlives
the key being revoked, and it keeps what the key's allowlist covered when it
was minted, whatever the list becomes meanwhile.

```javascript
// 1. Mint a token for this job (expires_in: 900 seconds).
const { token } = await fetch(`http://localhost:8200/api/v1/jobs/${jobId}/events-token`, {
  method: 'POST',
  headers: { Authorization: `Bearer ${apiKey}`, 'X-Requested-With': 'XMLHttpRequest' },
}).then((r) => r.json());

// 2. Present it as the subprotocol; the server echoes it back on accept.
const ws = new WebSocket(`ws://localhost:8200/ws/jobs/${jobId}/events`, [`embry0.token.${token}`]);
ws.onmessage = (event) => {
  const data = JSON.parse(event.data);
  // every event: { type, timestamp, event_seq, ...fields }
};
```

Every event carries `type` and `timestamp`; the orchestrator stamps `job_id` and `event_seq` (the replay cursor, also accepted as `?since_seq=`). Sandbox and node events carry `run_id` (one agent run), `node` (graph node id), `agent` (agent type) and, on subagent events, `parent_tool_use_id`. The table is generated from `embry0/execution/events.py` (`python -m embry0.execution.events --render-markdown`); `docs/contracts/events.json` is the same contract as data, and says who writes each type (`written_by`): `agent_run` for the events an agent run writes, `orchestrator` for the rest. From an agent run's output the orchestrator takes only the `agent_run` types; a line of any other type is dropped and counted in the log by its type alone, and the fields only the orchestrator stamps are taken off.

The route closes with code 1000 after forwarding `job_finished`, or straight after the replay when the job is already finished (a terminal row, or one whose PR was since merged or closed): the stream is over and a client must not reconnect. A client keeps the highest `event_seq` it processed as its `?since_seq=` cursor for the next connect, and treats a live event whose `prev_seq` is greater than that cursor as a gap (this job had a persisted event the client never received) to fill from `GET /jobs/{id}/logs/events?since_seq=<cursor>` before applying it. A larger `event_seq` alone is not a gap: ids are `job_logs.id`, shared by every job.

A run's `turn_start` is one model response: an Agent SDK response whose content blocks the CLI sends as several messages is one turn. Its `turn_usage` events add up to its responses' usage so far, each response's input once: each event carries what its message adds. The stream gives no response's final output count, so a running output total is a lower bound; the run's `cost_update` is its total and wins (#676).

<!-- events:begin -->
| Type | Required fields | Optional fields |
|---|---|---|
| `agent_started` | `max_turns`, `model`, `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id`, `skill_sources` |
| `turn_start` | `model`, `timestamp`, `turn_number`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `turn_usage` | `cache_creation_tokens`, `cache_read_tokens`, `cost_usd`, `input_tokens`, `model`, `output_tokens`, `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `text` | `text`, `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `original_length`, `parent_tool_use_id`, `prev_seq`, `run_id`, `truncated` |
| `thinking` | `text`, `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `original_length`, `parent_tool_use_id`, `prev_seq`, `run_id`, `truncated` |
| `tool_call` | `summary`, `timestamp`, `tool_id`, `tool_input`, `tool_name`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `redacted`, `run_id` |
| `tool_result` | `content`, `is_error`, `timestamp`, `tool_id`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `original_length`, `parent_tool_use_id`, `prev_seq`, `redacted`, `run_id`, `truncated` |
| `subagent_start` | `name`, `timestamp`, `tool_id`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `subagent_end` | `is_error`, `timestamp`, `tool_id`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `context_compacted` | `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `pre_tokens`, `prev_seq`, `run_id` |
| `agent_ask_user` | `category`, `importance`, `options`, `question`, `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id`, `suggested_answer` |
| `cost_update` | `cache_creation_tokens`, `cache_read_tokens`, `cost_usd`, `duration_api_ms`, `duration_ms`, `num_turns`, `timestamp`, `tokens_in`, `tokens_out`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `agent_completed` | `cache_creation_tokens`, `cache_read_tokens`, `cost_usd`, `duration_ms`, `error_code`, `error_message`, `input_tokens`, `is_error`, `output`, `output_tokens`, `policy_denials`, `timestamp`, `tools_called`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `original_length`, `parent_tool_use_id`, `prev_seq`, `run_id`, `truncated` |
| `error` | `message`, `timestamp`, `type` | `agent`, `app`, `code`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id`, `tool_name` |
| `node_started` | `attempt`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `round`, `run_id` |
| `node_completed` | `attempt`, `timestamp`, `type` | `action`, `agent`, `deliverables`, `error`, `event_seq`, `job_id`, `job_kind`, `node`, `ok`, `parent_tool_use_id`, `prev_seq`, `round`, `run_id`, `template` |
| `pipeline_graph` | `graph`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `progress` | `message`, `timestamp`, `type` | `agent`, `app`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `interrupt` | `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `questions`, `reason`, `run_id`, `summary` |
| `agent_paused_for_input` | `count`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `review_decision` | `decision`, `summary`, `timestamp`, `type` | `agent`, `duplicates_open_pr`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `validation_result` | `timestamp`, `type`, `validation` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `verification_result` | `blocking`, `gate_verdict`, `tier`, `timestamp`, `type` | `agent`, `browser_qa`, `event_seq`, `human_merge_only`, `job_id`, `mode`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `pr_created` | `branch`, `pr_url`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `qa_apps_resolved` | `apps`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `qa_subtask_started` | `app`, `target`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `qa_subtask_finished` | `app`, `duration_ms`, `status`, `timestamp`, `type` | `agent`, `event_seq`, `failure_summary`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `qa_subtask_status` | `app`, `status`, `timestamp`, `type` | `agent`, `boot_phase`, `duration_ms`, `event_seq`, `failure_summary`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `qa_agent_transient_retry` | `app`, `reason`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `system` | `message`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `job_failed` | `kind`, `message`, `timestamp`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
| `job_finished` | `error_code`, `error_message`, `pr_url`, `status`, `timestamp`, `total_cost_usd`, `type` | `agent`, `event_seq`, `job_id`, `node`, `parent_tool_use_id`, `prev_seq`, `run_id` |
<!-- events:end -->

## Healing cases

- `GET /api/v1/cases` and `GET /api/v1/cases/{case_id}` — the ledger's read API (#278): one case per finding, from detection to a healed verdict. See `docs/glossary.md`, "Healing case". A watcher case carries the slopometer's `work_nature` when the watcher gave one (`null` otherwise; [slop](glossary.md#slop)). `fixability` says what would fix it (`code`, `configuration`, `access`, `external`, or `null` when its analysis did not clearly say), `action_needed` the step a person takes when code would not or the analysis did not clearly say, and `auto_accept_blocked` why a waiting draft is never accepted without a person (`null` when the stack's bar decides; [self-watching](self-watching.md#only-what-a-code-change-can-fix)).
  - `?awaiting_decision=true` is "what is waiting for a person": watcher drafts with a ticket that nobody has accepted or rejected — the list the dashboard shows as **Proposals** above the issue list. It is the proposal cap's own rule without the age window, so a draft that aged out of the cap is still listed, and a draft whose ticket was finished or deleted in its tracker is not. It also lists a finding a `not_healed` verdict sent back for a retry nobody has accepted yet (#658), which holds no slot of the cap, and an organization need waiting for a person (origin `org`, [ADR 0011](adr/0011-organization-needs.md)), which holds none either and is answered on the needs list, never accepted. `?open_only=true` is a different question (every case not yet `closed`, which includes alerts, findings with no ticket, and merged, deployed and verified cases); `?stage=tracked` is not it either (a person's ticket passes through `tracked`, and a draft whose ticket is gone stays there).
  - A key with a [repository allowlist](#repository-allowlist) reads only the cases of the repositories it covers, the list narrowed before its page, `total` and `next_cursor` are taken; any other case, one filed on an owner or on no repository among them, reads as a case that does not exist, and a case it reads names nothing it does not read of the jobs, pull requests, issues, cases, merge and history it links to.
- `POST /api/v1/cases/{case_id}/accept` — accept a watcher finding and dispatch the pipeline on its draft, exactly as adding the trigger label would; refuses anything that is not a `tracked` watcher finding of an enabled watcher stack of this orchestrator (#378). A GitHub draft is dispatched directly. A Linear draft gets the trigger label put on the ticket and is dispatched through the Linear trigger path (#460); a refusal says what happened to the ticket, and a ticket whose Linear project resolves to another repo than the case's is refused untouched. A GitLab draft is still accepted in GitLab (`409`). A finding a `not_healed` verdict sent back is accepted here whatever its tracker: the retry is a new job on the issue of the failed attempt, which is reopened if its merge closed it, and the ticket is not touched (#658). Body: `{"accepted_by": "<name>"}`. `202` always carries a `job_id`. On the merge-scope allowlist. See `docs/self-watching.md`, "Accepting a finding without the label". A case the calling key's [repository allowlist](#repository-allowlist) does not read answers `404 case not found`, as a missing one, and the refusal is logged and audited.
- `POST /api/v1/cases/{case_id}/close` — settle a case a person has decided: `{"resolution_path": "out_of_band", "note": "…", "closed_by": "<name>"}`, with `resolution_path` required unless the case already carries one; `409` on a closed case. A case whose origin is `org` is an organization need, and closing it dismisses the need, so it needs the admin tier, as `POST /api/v1/orgs/{owner}/needs/{need_id}/dismiss` does; any other case is operator tier. A case the calling key's [repository allowlist](#repository-allowlist) does not read answers `404 case not found`, as a missing one, and the refusal is logged and audited.
