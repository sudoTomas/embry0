"""Database migrations 051–100."""

from __future__ import annotations

from embry0.storage.migrations._helpers import _m71_rules_sql

MIGRATIONS_051_100: list[tuple[int, str, str]] = [
    (
        51,
        "audit_log read-path indexes — actor/action filters (RAV-1056 Phase C)",
        # Composite (col, created_at DESC) serves both the global audit read
        # API's filters and its ORDER BY created_at DESC. No FKs, per house
        # audit philosophy (audit rows outlive every referenced entity).
        """
        CREATE INDEX IF NOT EXISTS idx_audit_log_actor  ON audit_log (actor, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log (action, created_at DESC);
        """,
    ),
    (
        52,
        "repos registry + repo_qa_configs — repo config lives in embry0 (RAV-1251)",
        # Owner directive 2026-08-06: no config files in target repos. repos is
        # the first-class registry (a repo exists in embry0 when it has a row);
        # repo_qa_configs holds the qa.yaml v2 document in Postgres, replacing
        # both the in-repo .embry0/qa.yaml and the Phase-1 file store as the
        # source of truth. The backfill registers every repo that was already
        # configured on a pre-registry surface, so existing deployments see
        # their fleet in the registry immediately. QA config rows themselves
        # are imported at startup (file store) / first run (in-repo file) by
        # the application layer, which can validate the yaml — SQL cannot.
        """
        CREATE TABLE IF NOT EXISTS repos (
            repo        TEXT PRIMARY KEY,
            active      BOOLEAN NOT NULL DEFAULT TRUE,
            notes       TEXT NOT NULL DEFAULT '',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS repo_qa_configs (
            repo        TEXT PRIMARY KEY REFERENCES repos(repo) ON DELETE CASCADE,
            yaml_text   TEXT NOT NULL,
            updated_by  TEXT NOT NULL DEFAULT '',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        INSERT INTO repos (repo)
        SELECT DISTINCT repo FROM repo_preferences
        UNION SELECT DISTINCT repo FROM repo_environment
        UNION SELECT DISTINCT repo FROM qa_workspace_provider_overrides
        ON CONFLICT (repo) DO NOTHING;
        """,
    ),
    (
        53,
        "repo_preferences.dev_checks — DB-native dev-check contract (RAV-1254)",
        # Owner directive extension: the per-repo pre-PR self-check commands
        # (formerly the target repo's .e0/dev.yaml, referenced only by prompt
        # text on the Linear-dispatch path) live in embry0. Shape: a JSONB
        # list of {"name": str, "paths": [prefix, ...], "command": str} —
        # the developer prompt renders "if you changed files under <paths>,
        # run <command>" for every code job regardless of dispatch path.
        """
        ALTER TABLE repo_preferences
            ADD COLUMN IF NOT EXISTS dev_checks JSONB NOT NULL DEFAULT '[]'::jsonb;
        COMMENT ON COLUMN repo_preferences.dev_checks IS
            'RAV-1254: [{"name", "paths": [prefix…], "command"}] pre-PR self-checks injected into the developer prompt. [] = none.';
        """,
    ),
    (
        54,
        "provider_config.disabled_models — per-model enablement (RAV-1297)",
        # Owner decision 2026-08-07: enablement extends the existing single
        # provider_config row, no new table. Stored as the DISABLED set so
        # the default is everything-enabled and models added to the catalog
        # later need no backfill. Tier-assigned models can never be disabled
        # (API-layer interlock).
        """
        ALTER TABLE provider_config
            ADD COLUMN IF NOT EXISTS disabled_models JSONB NOT NULL DEFAULT '[]'::jsonb;
        COMMENT ON COLUMN provider_config.disabled_models IS
            'RAV-1297: catalog model ids operators disabled for agent selection. [] = all enabled.';
        """,
    ),
    (
        55,
        "remove zombie agent rows resurrected by the ledger rename (RAV-1288)",
        # The athanor→embry0 ledger split re-ran migrations 1–5 against the
        # live DB on 2026-07-11; migration 2's ON CONFLICT DO NOTHING seed
        # re-inserted validator/output/reviewer — rows migration 6 had
        # removed (6+ were copied into the new ledger as already-applied and
        # never re-ran). Audit of the rest of 1–5: pure IF NOT EXISTS DDL
        # plus two single-row DO NOTHING config seeds that no-oped — these
        # three rows are the complete damage. reviewer is DELETED here, not
        # renamed as migration 6 did, because `review` already exists (the
        # rename would violate the PK). is_builtin guards a user-created
        # custom agent that happens to share a name. Runs idempotently.
        """
        DELETE FROM agent_definitions
        WHERE type IN ('validator', 'output', 'reviewer') AND is_builtin = true;
        """,
    ),
    (
        56,
        "drop qa_workspace_provider_overrides — override channel retired (RAV-1300)",
        # The per-repo workspace_provider override let operators tweak
        # affected_filter/apps_glob without committing to the target repo —
        # which mattered when qa.yaml lived in-repo. qa.yaml is DB-native
        # and dashboard-editable since RAV-1251/1253, so the config editor
        # IS that channel now; the table had zero rows in prod. Migration 31
        # (CREATE) and migration 52 (repos backfill SELECTing from this
        # table) stay untouched per the ledger-membership rule — on a fresh
        # DB they replay before this DROP, harmlessly create-then-drop.
        """
        DROP TABLE IF EXISTS qa_workspace_provider_overrides;
        """,
    ),
    (
        57,
        "bump builtin agent models to the Claude 5 family",
        # Migration 2 seeded triage/reviewer at claude-sonnet-4-6 and developer
        # at claude-opus-4-6; migration 6 renamed reviewer -> review without
        # touching its model; migration 14 bumped developer to claude-opus-4-7.
        # BUILTIN_SEED has since moved to the Claude 5 family, but nothing
        # carried that to the rows: seed_missing_builtin_agents is
        # insert-if-missing by design (builtin rows are operator-editable, and
        # POST /agents/{type}/reset is the restore path), so it never rewrites
        # an existing row. The result is that every install — including a fresh
        # one, since migrations run before the startup seeder — dispatches
        # triage, review, and developer on superseded models.
        #
        # Same guarded shape as migration 14: update IFF the model is still at
        # a value this repo seeded, so an operator who picked their own model
        # is never clobbered. Developer matches both 4-6 and 4-7 because an
        # install that predates migration 14 may still sit on 4-6.
        """
        UPDATE agent_definitions
        SET model = 'claude-sonnet-5', updated_at = NOW()
        WHERE type IN ('triage', 'review')
          AND model = 'claude-sonnet-4-6'
          AND is_builtin = true;

        UPDATE agent_definitions
        SET model = 'claude-opus-5', updated_at = NOW()
        WHERE type = 'developer'
          AND model IN ('claude-opus-4-6', 'claude-opus-4-7')
          AND is_builtin = true;
        """,
    ),
    (
        58,
        "integration_config — Linear credentials so the integration is Settings-manageable",
        # Linear was env-only: LINEAR_API_KEY / LINEAR_WEBHOOK_SECRET /
        # LINEAR_REPO_MAP had no DB counterpart and no Settings surface, so
        # the whole integration was unreachable from the dashboard while
        # GitHub, Slack, and Telegram were all editable there.
        #
        # No DEFAULT on these: the repository falls back to the LINEAR_* env
        # vars when a column is empty, and a column default would make an
        # unset field indistinguishable from a deliberately blank one.
        """
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS linear_api_key TEXT DEFAULT '';
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS linear_webhook_secret TEXT DEFAULT '';
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS linear_repo_map TEXT DEFAULT '';

        COMMENT ON COLUMN integration_config.linear_api_key IS
            '#157: Linear personal API key. Empty falls back to LINEAR_API_KEY.';
        COMMENT ON COLUMN integration_config.linear_webhook_secret IS
            '#157: Linear webhook signing secret. Empty falls back to LINEAR_WEBHOOK_SECRET.';
        COMMENT ON COLUMN integration_config.linear_repo_map IS
            '#157: JSON project/team -> owner/repo map. Empty falls back to LINEAR_REPO_MAP.';
        """,
    ),
    (
        59,
        "repos.forge — which SCM host a repo lives on (#162)",
        # embry0 assumed one forge everywhere: `repos.repo` is a bare
        # "owner/name" string and every consumer parses it as GitHub. A second
        # forge needs the row to say where it lives, so clone URLs, API calls,
        # and credential proxies can route.
        #
        # `repo` stays the PRIMARY KEY rather than becoming a composite with
        # `forge`. A composite would mean changing repo_qa_configs' FK and
        # every repo-keyed table and call site — enormous blast radius to
        # solve a collision (the same path existing on two forges) that cannot
        # currently be created, since the string is already unique system-wide.
        # If that collision ever becomes real, the fix is a namespaced
        # identifier, not a wider key.
        #
        # DEFAULT 'github' backfills every existing row correctly: before this
        # migration, GitHub was the only possibility.
        """
        ALTER TABLE repos ADD COLUMN IF NOT EXISTS forge TEXT NOT NULL DEFAULT 'github';

        COMMENT ON COLUMN repos.forge IS
            '#162: SCM host for this repo — github | gitlab. Drives clone URL, API base, and credential proxy selection.';

        CREATE INDEX IF NOT EXISTS idx_repos_forge ON repos (forge);
        """,
    ),
    (
        60,
        "issues — generic tracker reference columns (#165)",
        # GitHub got first-class columns (github_number/github_url); Linear was
        # bolted on later as a parallel pair (linear_identifier/linear_issue_id).
        # A third bespoke pair for GitLab is exactly the trajectory #161 exists
        # to stop, so GitLab uses generic columns from the start instead.
        #
        # github_* and linear_* are deliberately left untouched. #161 migrates
        # them onto these same columns and drops the parallel pairs; doing that
        # now would mean rewriting the Linear service, which is being edited
        # concurrently on another machine.
        #
        # tracker_key is TEXT, not INTEGER: GitHub numbers and GitLab iids are
        # integers but Linear identifiers are "ENG-123", and #161 has to fold
        # all three into this one column.
        """
        ALTER TABLE issues ADD COLUMN IF NOT EXISTS tracker      TEXT;
        ALTER TABLE issues ADD COLUMN IF NOT EXISTS tracker_key  TEXT;
        ALTER TABLE issues ADD COLUMN IF NOT EXISTS tracker_url  TEXT;

        COMMENT ON COLUMN issues.tracker IS
            '#165: forge/tracker owning this issue — gitlab today; github and linear fold in via #161.';
        COMMENT ON COLUMN issues.tracker_key IS
            '#165: tracker-native id, scoped to repo. GitLab issue iid; later GitHub number / Linear identifier.';
        COMMENT ON COLUMN issues.tracker_url IS
            '#165: canonical web URL of the tracker issue.';

        -- Partial unique index: only rows carrying a tracker ref participate,
        -- so existing github_*/linear_* rows are unaffected.
        CREATE UNIQUE INDEX IF NOT EXISTS idx_issues_tracker_ref
            ON issues (tracker, repo, tracker_key)
            WHERE tracker IS NOT NULL AND tracker_key IS NOT NULL;
        """,
    ),
    (
        61,
        "issues — fold github_*/linear_* refs onto the generic tracker columns (#161)",
        # The issues table was column-per-platform: GitHub refs first-class
        # since migration 13, Linear bolted on as a parallel pair in 40,
        # GitLab already generic since 60. This is the collapse migration 60
        # promised: backfill the per-platform refs onto tracker/tracker_key/
        # tracker_url (+ the new tracker_native_id for Linear's UUID), then
        # drop the parallel pairs and their indexes so a fourth tracker can
        # never grow a fourth column family.
        #
        # github_sync_enabled / github_synced_at are NOT refs — they gate the
        # GitHub-only outbound push feature (push_create/push_update) — and
        # deliberately stay first-class columns.
        #
        # Ordering note: the github backfill writes tracker_key as
        # github_number::text; the WHERE tracker IS NULL guard makes both
        # backfills idempotent and keeps them off rows that already carry a
        # generic ref (GitLab rows, or rows from a partially-applied run).
        """
        ALTER TABLE issues ADD COLUMN IF NOT EXISTS tracker_native_id TEXT;

        COMMENT ON COLUMN issues.tracker_native_id IS
            '#161: tracker-internal id when it differs from tracker_key — Linear''s UUID (commentCreate wants it). NULL for GitHub/GitLab.';

        UPDATE issues
           SET tracker = 'github',
               tracker_key = github_number::text,
               tracker_url = github_url
         WHERE github_number IS NOT NULL AND tracker IS NULL;

        UPDATE issues
           SET tracker = 'linear',
               tracker_key = linear_identifier,
               tracker_native_id = linear_issue_id
         WHERE linear_identifier IS NOT NULL AND tracker IS NULL;

        DROP INDEX IF EXISTS idx_issues_github;
        DROP INDEX IF EXISTS idx_issues_linear_identifier;

        ALTER TABLE issues DROP COLUMN IF EXISTS github_number;
        ALTER TABLE issues DROP COLUMN IF EXISTS github_url;
        ALTER TABLE issues DROP COLUMN IF EXISTS linear_identifier;
        ALTER TABLE issues DROP COLUMN IF EXISTS linear_issue_id;

        COMMENT ON COLUMN issues.tracker IS
            '#161: tracker owning this issue — github | gitlab | linear. NULL for dashboard/API-created issues with no tracker ref.';
        COMMENT ON COLUMN issues.tracker_key IS
            '#161: tracker-native human key, scoped to repo. GitHub number / GitLab iid (digits), Linear identifier (RAV-1234).';
        """,
    ),
    (
        62,
        "issue_inputs — record which GitHub comment rendered each question (#253)",
        # "/answer 2:" used to mean "the 2nd row of the CURRENT pending list",
        # so an answer arriving from the dashboard/Telegram/MCP between the
        # comment being written and the webhook landing silently shifted the
        # target. Persisting the render-time ordering makes N mean what the
        # author read; rows with no mapping (pre-#253 comments) resolve to
        # nothing rather than to the wrong question.
        """
        ALTER TABLE issue_inputs
            ADD COLUMN IF NOT EXISTS github_comment_id BIGINT;
        ALTER TABLE issue_inputs
            ADD COLUMN IF NOT EXISTS github_comment_seq INTEGER;

        CREATE INDEX IF NOT EXISTS idx_issue_inputs_github_comment
            ON issue_inputs (issue_id, github_comment_id, github_comment_seq)
            WHERE github_comment_id IS NOT NULL;

        COMMENT ON COLUMN issue_inputs.github_comment_id IS
            '#253: id of the GitHub issue comment that rendered this question. NULL for questions never rendered on GitHub.';
        COMMENT ON COLUMN issue_inputs.github_comment_seq IS
            '#253: 1-based position of this question within that comment. /answer N: resolves against this, never the live pending list.';
        """,
    ),
    (
        63,
        "jobs — dispatched_by: the actor that triggered the job (#246)",
        # The dispatch rate limit (layer 3) used to bucket on
        # issues.created_by, which is a provenance constant ("webhook-label",
        # "linear-webhook", "triage"), never a person — so the fleet shared
        # one hourly budget and triage's own sub-issues throttled each other.
        # This column carries the real actor where one exists: the webhook
        # sender, or the API principal. NULL when nobody identifiable asked
        # (triage sub-issues, the log watcher), and the gate skips the limit
        # for NULL rather than lumping those rows together.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS dispatched_by TEXT;

        CREATE INDEX IF NOT EXISTS idx_jobs_dispatched_by_created_at
            ON jobs (dispatched_by, created_at)
            WHERE dispatched_by IS NOT NULL;

        COMMENT ON COLUMN jobs.dispatched_by IS
            '#246: the actor that triggered this job (webhook sender login / API principal). NULL when no identifiable actor asked.';
        """,
    ),
    (
        64,
        "repo_preferences.base_branch — the repo's integration branch (Spec 1A §3.7)",
        # One value, three consumers that each used to guess separately: the
        # init clone fetched `main:main`, the MR/PR fallback targeted the
        # forge default, and the review/QA diff walked origin/HEAD. A repo
        # whose work lands on `dev` needed all three to agree and none of
        # them could be told. NULL keeps the existing behaviour (ask the
        # forge for its default branch, then fall back to main), so this is
        # inert until an operator sets it.
        """
        ALTER TABLE repo_preferences
            ADD COLUMN IF NOT EXISTS base_branch TEXT;

        COMMENT ON COLUMN repo_preferences.base_branch IS
            'Spec 1A 3.7: branch jobs clone, diff against and target with the MR/PR. NULL = ask the forge for its default branch, then fall back to main.';
        """,
    ),
    (
        65,
        "no-op: retired one deployment's repo URL rewrite (#277, #527)",
        # Version 65 used to rewrite stored PR/issue URLs after one
        # deployment's repo rename (#277). A rename is that operator's
        # configuration, not product history, so the rewrite is gone (#527)
        # and the entry stays only to keep the numbers contiguous: the runner
        # keys on the integer. A database that applied the old 65 has its
        # ledger row and never runs this again; a new one records 65 and
        # moves on. Nothing replaces it: merge sync and the healing ledger
        # look stored rows up under every spelling of a repo in REPO_RENAMES
        # (storage/repo_renames.py), so no stored URL needs rewriting.
        "SELECT 1;",
    ),
    (
        66,
        "watcher_runs — tick diagnostics: briefing, retry, window gap, line cap (SH-P2.4)",
        # briefing_failures: which briefing sections fell back to
        # "(unavailable)" on this tick — the analysis stays fail-open, but a
        # verdict reached on a degraded briefing must be tellable from one
        # reached on a full one. retried_job_id + analysis_cost_usd: an
        # unparseable deliverable is re-analysed once; job_id keeps pointing
        # at the attempt whose output was used, retried_job_id at the discarded
        # first attempt, and the cost column sums every attempt so the retry's
        # spend is visible without joining jobs. NULL cost = no analysis ran.
        # No column is needed for the contiguous query window itself: it is
        # derived from window_end of the last analysed row. unanalysed_seconds
        # is the time between that end and this tick's window_start that the
        # max look-back left out (0 = contiguous) — on an analysed row those
        # logs are lost for good. log_lines_truncated: the excerpt hit
        # WATCHER_MAX_LOG_LINES, so Loki (direction=backward) dropped the
        # OLDEST matches; windows are contiguous in time, not in lines.
        """
        ALTER TABLE watcher_runs
            ADD COLUMN IF NOT EXISTS briefing_failures TEXT[] NOT NULL DEFAULT '{}';
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS retried_job_id TEXT;
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS analysis_cost_usd DOUBLE PRECISION;
        ALTER TABLE watcher_runs
            ADD COLUMN IF NOT EXISTS unanalysed_seconds INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE watcher_runs
            ADD COLUMN IF NOT EXISTS log_lines_truncated BOOLEAN NOT NULL DEFAULT FALSE;
        """,
    ),
    (
        67,
        "tracker dispatch ledgers — once-per-reason notices + dispatch failure backoff (#284)",
        # Both are keyed on the tracker's own key rather than issues.id: an
        # unmapped ticket never gets an embry0 row to hang state on.
        #
        # notices: a ticket that carries the trigger label but is not
        # dispatched gets a comment saying why. The webhook fires on every
        # ticket edit and the reconciler sweeps on an interval, so without a
        # ledger the same sentence would be posted over and over.
        #
        # failures: a dispatch that raises leaves no job row to count, so the
        # reconciler would retry it on every sweep forever. The count and the
        # timestamp drive its backoff and attempt cap across restarts.
        """
        CREATE TABLE IF NOT EXISTS tracker_dispatch_notices (
            tracker     TEXT NOT NULL,
            tracker_key TEXT NOT NULL,
            reason      TEXT NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (tracker, tracker_key, reason)
        );

        COMMENT ON TABLE tracker_dispatch_notices IS
            '#284: ledger of "embry0 did not dispatch this ticket because <reason>" comments - at most one per (ticket, reason) until the next successful dispatch.';

        CREATE TABLE IF NOT EXISTS tracker_dispatch_failures (
            tracker        TEXT NOT NULL,
            tracker_key    TEXT NOT NULL,
            failures       INTEGER NOT NULL DEFAULT 0,
            last_failed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (tracker, tracker_key)
        );

        COMMENT ON TABLE tracker_dispatch_failures IS
            '#284: dispatches that raised before a job row existed - drives the reconciler''s backoff and attempt cap; cleared by a successful dispatch.';
        """,
    ),
    (
        68,
        "watcher_runs.released_at — release a cap slot without erasing the ticket id (#278)",
        # Reconcile used to free a dead draft's cap slot by NULLing
        # linear_issue_identifier, which destroyed the proposal → ticket link
        # (9 of the first 30 proposals). The slot is now released by stamping
        # released_at; the open-proposal predicate excludes stamped rows.
        # Rows NULLed before this migration stay excluded by the predicate's
        # existing IS NOT NULL clause — their ids are unrecoverable here.
        """
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS released_at TIMESTAMPTZ;

        COMMENT ON COLUMN watcher_runs.released_at IS
            '#278: when reconcile released this draft''s cap slot (ticket cancelled/done/missing). The ticket id is kept.';
        """,
    ),
    (
        69,
        "healing_cases — one lifecycle ledger per finding (#278)",
        # The record that answers "what happened to this finding" with a join
        # instead of a title LIKE:
        #   signature → watcher_run → tracker → issue → jobs[] → PRs[]
        #             → merge_sha → deploy marker → healed verdict
        # Vocabulary is owned by embry0/services/healing/lifecycle.py; a unit
        # test holds the CHECK lists here equal to those enums.
        #   * stage / resolution_path / healed_verdict / PR state are closed
        #     vocabularies the state machine depends on → CHECK.
        #   * origin is deliberately NOT a CHECK: it is an open list of
        #     detection sources (watcher, human, webhook, then alert and ci
        #     with P3.8, more after), validated by the Origin enum in the one
        #     write path. A CHECK would cost a migration per new source and
        #     protect nothing the service does not already enforce.
        #
        # Foreign keys are real where the referenced table exists. Links are
        # ON DELETE SET NULL (a ledger row outlives what it points at); the
        # child tables CASCADE with their case.
        #   * signature_id has no FK yet: log_signatures arrives with #289,
        #     which adds the constraint. `signature` carries the free-text /
        #     LogQL form until then.
        #   * repo is plain TEXT, like issues.repo and jobs.repo: a watched
        #     repo need not be in the repos registry.
        #   * jobs and PRs are many per case (retries, superseded PRs) →
        #     child tables. A case has no "current PR" column to drift.
        #   * deploy_* is the ANCHOR for confirm-healed: the first deploy that
        #     carried the merge. Later deploys are events only.
        #   * "a fix is deployed" == merge_sha set AND deployed_at >= merged_at,
        #     NEVER a stage comparison: a case can be verified or closed with
        #     no fix (self_resolved, non_code). See lifecycle.fix_deployed.
        #   * verdict_evidence holds counts and queries, never raw log lines:
        #     the API serves it. The service caps it and the free-text columns.
        # <stage>_at columns hold when the case last entered that stage;
        # healing_case_events keeps the full history — each row's
        # detail.updates is the exact column change, so the case row can be
        # rebuilt from its events.
        """
        CREATE TABLE IF NOT EXISTS healing_cases (
            id                  TEXT PRIMARY KEY,
            repo                TEXT NOT NULL,
            title               TEXT NOT NULL DEFAULT '',
            origin              TEXT NOT NULL,
            stage               TEXT NOT NULL DEFAULT 'detected'
                CHECK (stage IN ('detected', 'tracked', 'accepted', 'pr_open',
                                 'merged', 'deployed', 'verified', 'closed')),
            resolution_path     TEXT
                CHECK (resolution_path IN ('embry0', 'out_of_band', 'cancelled',
                                           'non_code', 'self_resolved')),
            severity            TEXT,
            fixability          TEXT,
            signature           TEXT,
            signature_id        TEXT,
            fingerprint         TEXT,
            occurrence_count    INTEGER NOT NULL DEFAULT 1,
            last_seen_at        TIMESTAMPTZ,
            watcher_run_id      TEXT REFERENCES watcher_runs(id) ON DELETE SET NULL,
            tracker             TEXT,
            tracker_key         TEXT,
            tracker_url         TEXT,
            issue_id            TEXT REFERENCES issues(id) ON DELETE SET NULL,
            merge_sha           TEXT,
            deploy_sha          TEXT,
            deploy_marker_at    TIMESTAMPTZ,
            deploy_services     TEXT[],
            healed_verdict      TEXT NOT NULL DEFAULT 'pending'
                CHECK (healed_verdict IN ('pending', 'healed', 'not_healed',
                                          'inconclusive', 'regressed')),
            verdict_evidence    JSONB,
            verdict_checked_at  TIMESTAMPTZ,
            parent_case_id      TEXT REFERENCES healing_cases(id) ON DELETE SET NULL,
            caused_regression_case_id TEXT REFERENCES healing_cases(id) ON DELETE SET NULL,
            note                TEXT,
            detected_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            tracked_at          TIMESTAMPTZ,
            accepted_at         TIMESTAMPTZ,
            pr_open_at          TIMESTAMPTZ,
            merged_at           TIMESTAMPTZ,
            deployed_at         TIMESTAMPTZ,
            verified_at         TIMESTAMPTZ,
            closed_at           TIMESTAMPTZ,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT healing_cases_tracker_pair
                CHECK ((tracker IS NULL) = (tracker_key IS NULL))
        );

        -- One case per watcher proposal, and one OPEN case per tracker ticket:
        -- these make open_case and the backfill idempotent. The tracker index
        -- is partial on purpose — a closed case must not swallow the
        -- regression, reopened ticket or reused ticket that follows it.
        CREATE UNIQUE INDEX IF NOT EXISTS idx_healing_cases_watcher_run
            ON healing_cases (watcher_run_id) WHERE watcher_run_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_healing_cases_open_tracker
            ON healing_cases (tracker, tracker_key)
            WHERE tracker IS NOT NULL AND stage <> 'closed';
        CREATE INDEX IF NOT EXISTS idx_healing_cases_tracker
            ON healing_cases (tracker, tracker_key, created_at DESC) WHERE tracker IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_healing_cases_list
            ON healing_cases (created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_healing_cases_repo_stage
            ON healing_cases (repo, stage);
        CREATE INDEX IF NOT EXISTS idx_healing_cases_issue
            ON healing_cases (issue_id) WHERE issue_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_healing_cases_signature_id
            ON healing_cases (signature_id) WHERE signature_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS healing_case_jobs (
            case_id      TEXT NOT NULL REFERENCES healing_cases(id) ON DELETE CASCADE,
            job_id       TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            attached_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (case_id, job_id)
        );
        CREATE INDEX IF NOT EXISTS idx_healing_case_jobs_job ON healing_case_jobs (job_id);

        -- Every PR a case ever had, each with its own outcome. url is unique:
        -- a PR belongs to one case, and any of them finds its case.
        -- head_sha_at is the ordering guard: an older redelivered push never
        -- rewinds head_sha.
        CREATE TABLE IF NOT EXISTS healing_case_prs (
            id           BIGSERIAL PRIMARY KEY,
            case_id      TEXT NOT NULL REFERENCES healing_cases(id) ON DELETE CASCADE,
            url          TEXT NOT NULL UNIQUE,
            number       INTEGER,
            head_sha     TEXT,
            head_sha_at  TIMESTAMPTZ,
            state        TEXT NOT NULL DEFAULT 'open'
                CHECK (state IN ('open', 'merged', 'closed')),
            merge_sha    TEXT,
            job_id       TEXT REFERENCES jobs(job_id) ON DELETE SET NULL,
            opened_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            merged_at    TIMESTAMPTZ,
            closed_at    TIMESTAMPTZ,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_healing_case_prs_case ON healing_case_prs (case_id, id);

        -- event_key is the caller's idempotency key (a forge delivery id):
        -- a redelivery carrying a key the case has seen is dropped whole.
        CREATE TABLE IF NOT EXISTS healing_case_events (
            id           BIGSERIAL PRIMARY KEY,
            case_id      TEXT NOT NULL REFERENCES healing_cases(id) ON DELETE CASCADE,
            event        TEXT NOT NULL,
            event_key    TEXT,
            from_stage   TEXT,
            to_stage     TEXT NOT NULL,
            detail       JSONB NOT NULL DEFAULT '{}'::jsonb,
            occurred_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_healing_case_events_case
            ON healing_case_events (case_id, id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_healing_case_events_key
            ON healing_case_events (case_id, event_key) WHERE event_key IS NOT NULL;
        """,
    ),
    (
        70,
        "watcher_tick_attempts — a tick leaves a trace when it STARTS (#335)",
        # The watcher loop schedules its first tick after a restart from what
        # is recorded, not from process start. watcher_runs rows are written
        # when a tick ENDS, so a tick killed mid-analysis (a deploy, a crash
        # loop) left nothing — and an "overdue" rule on runs alone would start
        # a fresh analysis job on every restart. One row, upserted before each
        # scheduled tick; GREATEST keeps a late writer from rewinding it. Kept
        # out of watcher_runs on purpose: that table is the audit trail of
        # finished ticks and every reader of it assumes one row per tick.
        """
        CREATE TABLE IF NOT EXISTS watcher_tick_attempts (
            id           SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            attempted_at TIMESTAMPTZ NOT NULL
        );

        COMMENT ON TABLE watcher_tick_attempts IS
            '#335: single row — when the watcher loop last STARTED a tick. Read with MAX(watcher_runs.created_at) to schedule the next one across restarts.';
        """,
    ),
    (
        71,
        "traces.error_code / stderr_tail; backfill unambiguous job error codes (#281)",
        # Two halves, one transaction.
        #
        # 1. traces gains the per-RUN failure record: the runner's diagnosis
        #    and the redacted, 8 KiB-capped end of the agent's stderr. Per run
        #    rather than per job because a recovered attempt's cause is
        #    otherwise lost, and 27 developer exit-1 runs had no recorded
        #    cause at all. NULL for successful runs and for every row written
        #    before this migration.
        #
        # 2. jobs.error_code is backfilled for historical failed rows that
        #    carry ERR_UNKNOWN or no code, ONLY where error_message matches
        #    exactly one rule below. The rules are _M71_BACKFILL_RULES, pinned
        #    here (a migration is history; the live classifier may move on). A
        #    row whose message matches rules for two different codes is left
        #    alone, as is anything matching none: a wrong code is worse than
        #    an honest ERR_UNKNOWN. Idempotent — a coded row no longer matches
        #    the WHERE clause.
        #
        # jobs.updated_at is preserved: relabelling a failure is not an event
        # in the life of a job that ended weeks ago, and merge-sync / the
        # reaper read that column. trg_jobs_updated_at (migration 7)
        # overwrites NEW.updated_at unconditionally, so "SET updated_at =
        # updated_at" cannot hold it; the trigger is disabled around the
        # backfill instead. That is safe because DISABLE TRIGGER is
        # transactional DDL and the runner gives every migration its own
        # transaction: a failure rolls the disable back, and the SHARE ROW
        # EXCLUSIVE lock it takes keeps any other writer from updating jobs
        # trigger-less in the meantime (they wait while it runs).
        """
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS error_code TEXT;
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS stderr_tail TEXT;
        COMMENT ON COLUMN traces.error_code IS
            '#281: ErrorCode value for an errored agent run; NULL on success.';
        COMMENT ON COLUMN traces.stderr_tail IS
            '#281: redacted tail (<= 8 KiB) of the agent runner stderr for an errored run. Dashboard/API only - never posted to a tracker.';

        ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at;
        WITH rules(pattern, code) AS (
            VALUES
        """
        + _m71_rules_sql()
        + """
        ),
        matched AS (
            SELECT j.job_id, MIN(r.code) AS code
            FROM jobs j
            JOIN rules r ON j.error_message ~ r.pattern
            WHERE j.status = 'failed'
              AND (j.error_code IS NULL OR j.error_code = 'ERR_UNKNOWN')
            GROUP BY j.job_id
            HAVING COUNT(DISTINCT r.code) = 1
        )
        UPDATE jobs SET error_code = m.code
        FROM matched m
        WHERE jobs.job_id = m.job_id;
        ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at;
        """,
    ),
    (
        72,
        "verification: per-repo config + one durable result per job (#298, #299)",
        # repo_preferences.verification — the gate's test commands and the
        # tier path rules (shape: embry0/workflows/verification/config.py).
        # NULL = not configured: the gate reports not_configured and never
        # blocks. Repo config lives in embry0, never in the target repo.
        #
        # job_verifications — what the orchestrator-run gate and the tier
        # classifier decided for a job. A table, not a jobs column: auto-merge
        # (#310) has to look a verdict up by the PR's CURRENT head sha (a
        # verdict for an older head is stale), the report carries output tails
        # that do not belong in every jobs list query, and the jobs row is
        # rewritten by many writers while this row has exactly one. The
        # vocabularies (tier, gate_verdict, browser_qa) are validated in code,
        # not by CHECKs, so a later tier or verdict needs no migration.
        """
        ALTER TABLE repo_preferences ADD COLUMN IF NOT EXISTS verification JSONB;
        COMMENT ON COLUMN repo_preferences.verification IS
            '#298/#299: {"test_targets": [{"name","paths","command","timeout_seconds"}], "base_run", "head_reruns", "total_timeout_seconds", "tiers": {"frontend_paths","backend_paths","neutral_paths"}}. NULL = not configured.';

        CREATE TABLE IF NOT EXISTS job_verifications (
            job_id           TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
            repo             TEXT NOT NULL DEFAULT '',
            mode             TEXT NOT NULL DEFAULT 'on',
            tier             TEXT NOT NULL,
            gate_verdict     TEXT NOT NULL,
            blocking         BOOLEAN NOT NULL DEFAULT FALSE,
            browser_qa       TEXT NOT NULL,
            human_merge_only BOOLEAN NOT NULL DEFAULT FALSE,
            base_sha         TEXT NOT NULL DEFAULT '',
            head_sha         TEXT NOT NULL DEFAULT '',
            report           JSONB NOT NULL,
            published_at     TIMESTAMPTZ,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_job_verifications_repo_head
            ON job_verifications (repo, head_sha) WHERE head_sha <> '';
        """,
    ),
    (
        73,
        "jobs.delivery_state — what became of the job's pull request, apart from status (#279, #280)",
        # status says how the JOB ended; delivery_state says what happened to
        # the PULL REQUEST it produced (none / pr_open / merged / closed). A
        # job can end `failed` and its PR still merge — 18 such rows on
        # 2026-09-20 — so the two are separate columns maintained by one
        # writer (services/merge_sync). delivery_state_at is the FORGE's time
        # of that state (merged_at / closed_at / updated_at), which is what
        # orders redelivered and out-of-order webhooks; NULL means "derived
        # from status by this migration, forge time unknown" and yields to
        # any dated fact.
        #
        # The seed below is what the DB can already prove: pr_merged /
        # pr_closed were only ever written by the PR webhook, and a stored
        # pr_url means a PR was opened. Merge sync's first sweep corrects the
        # rest against GitHub. Idempotent (only rows still `none` are
        # touched); jobs.updated_at is preserved the same way migration 71
        # does it, for the same reason — see the comment there.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS delivery_state TEXT NOT NULL DEFAULT 'none';
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS delivery_state_at TIMESTAMPTZ;
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'jobs_delivery_state_check') THEN
                ALTER TABLE jobs ADD CONSTRAINT jobs_delivery_state_check
                    CHECK (delivery_state IN ('none', 'pr_open', 'merged', 'closed'));
            END IF;
        END $$;

        ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at;
        UPDATE jobs
           SET delivery_state = CASE
                   WHEN status = 'pr_merged' THEN 'merged'
                   WHEN status = 'pr_closed' THEN 'closed'
                   ELSE 'pr_open'
               END
         WHERE delivery_state = 'none'
           AND (status IN ('pr_merged', 'pr_closed') OR COALESCE(pr_url, '') <> '');
        ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at;

        CREATE INDEX IF NOT EXISTS idx_jobs_delivery_unsettled
            ON jobs (created_at) WHERE delivery_state = 'pr_open';
        """,
    ),
    (
        74,
        "watcher_runs.analysed_under_full_cap — bound the analyses a full cap no longer bounds (#283)",
        # Before #283 a full draft cap ended the tick before Loki was even
        # queried, so a full-cap stretch cost nothing: the draft cap WAS the
        # de-facto daily spend cap. Now such a tick analyses (that is the
        # point — 682 of 1,339 ticks were blind), so the analyses it pays for
        # need their own durable daily cap. Only a row flagged here counts
        # against it, so an ordinary tick's spend is untouched by the limit.
        # Additive with a default: existing rows read FALSE, which is true of
        # every tick that ran before this column existed.
        """
        ALTER TABLE watcher_runs
            ADD COLUMN IF NOT EXISTS analysed_under_full_cap BOOLEAN NOT NULL DEFAULT FALSE;

        COMMENT ON COLUMN watcher_runs.analysed_under_full_cap IS
            '#283: this tick paid for an analysis while the draft cap was full. Counted by '
            'WatcherRunsRepository.full_cap_analyses_since against WATCHER_MAX_FULL_CAP_ANALYSES_PER_DAY.';

        CREATE INDEX IF NOT EXISTS idx_watcher_runs_full_cap_analyses
            ON watcher_runs (created_at DESC) WHERE analysed_under_full_cap;
        """,
    ),
    (
        75,
        "qa_image_tags — base image digest, one active row per repo (#334)",
        # A pre-built QA image is a `docker commit` of a QA sandbox, so it
        # carries the sandbox runner of the day it was built. Recording which
        # base image it was committed from lets selection refuse one whose
        # base has since been rebuilt.
        #   * Columns, not metadata keys: `record` replaces metadata wholesale
        #     on upsert, the staleness summary filters on the value, and NULL
        #     is an honest "unknown" for every row built before this.
        #   * base_image is the name the builder container was started from
        #     (registry-qualified); base_image_digest is that image's ID in
        #     the daemon that runs sandboxes. Both or neither.
        #   * No backfill: the digest of a past build cannot be recovered
        #     from the row.
        #
        # One active row per repo becomes a database invariant. `record`
        # never deactivated the previous row, so production holds two active
        # rows for one repo; keep the newest per repo (id breaks an exact
        # built_at tie) and deactivate the rest before the index is built.
        # Nothing is deleted and no other column is touched. The table has no
        # updated_at and no trigger, so historical rows keep their timestamps.
        """
        ALTER TABLE qa_image_tags ADD COLUMN IF NOT EXISTS base_image TEXT;
        ALTER TABLE qa_image_tags ADD COLUMN IF NOT EXISTS base_image_digest TEXT;

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                 WHERE conname = 'ck_qa_image_tags_base_pair'
                   AND conrelid = 'qa_image_tags'::regclass
            ) THEN
                ALTER TABLE qa_image_tags ADD CONSTRAINT ck_qa_image_tags_base_pair
                    CHECK ((base_image IS NULL) = (base_image_digest IS NULL));
            END IF;
        END $$;

        UPDATE qa_image_tags AS old
           SET is_active = false
         WHERE old.is_active
           AND EXISTS (
               SELECT 1 FROM qa_image_tags AS newer
                WHERE newer.repo = old.repo
                  AND newer.is_active
                  AND (newer.built_at, newer.id) > (old.built_at, old.id)
           );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_image_tags_one_active_per_repo
            ON qa_image_tags (repo) WHERE is_active;
        """,
    ),
    (
        76,
        "log_signatures — deterministic log clustering memory (#289, SH-P3.1)",
        # One row per (signature, repo): the durable memory behind "is this new?"
        # and "is this getting worse?", which no tick could answer while the
        # watcher just re-read the newest N raw lines each hour.
        #
        # `repo` is in the primary key, not merely a column. The watcher reads one
        # repo today, but a signature's rate is meaningless pooled across repos —
        # two services emitting the same Spring exception are two faults. Making
        # that a key from the start avoids a painful re-key later. '' means
        # unscoped, since a NULL cannot sit in a primary key.
        #
        # No `rate` column on purpose. A stored rate is wrong the moment the next
        # line lands, and #312 needs the rate *before* a fix shipped — which is
        # derivable from occurrence_count over the first/last span. The raw facts
        # are stored; the rate is computed on read.
        """
        CREATE TABLE IF NOT EXISTS log_signatures (
            signature_id      TEXT NOT NULL,
            repo              TEXT NOT NULL DEFAULT '',
            template          TEXT NOT NULL,
            first_seen_at     TIMESTAMPTZ NOT NULL,
            last_seen_at      TIMESTAMPTZ NOT NULL,
            occurrence_count  BIGINT NOT NULL DEFAULT 0,
            ticks_seen        INTEGER NOT NULL DEFAULT 0,
            last_window_count INTEGER NOT NULL DEFAULT 0,
            services          TEXT[] NOT NULL DEFAULT '{}',
            sample_lines      JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (signature_id, repo)
        );

        -- "what is loudest / most recent for this repo" — the two reads the
        -- ranked table and the #312 verdict both make.
        CREATE INDEX IF NOT EXISTS idx_log_signatures_repo_last_seen
            ON log_signatures (repo, last_seen_at DESC);
        CREATE INDEX IF NOT EXISTS idx_log_signatures_repo_count
            ON log_signatures (repo, occurrence_count DESC);
        """,
    ),
    (
        77,
        "digest_deliveries — the daily embry0 summary is sent once per day",
        # One row per UTC day. The digest loop claims the day with
        # INSERT … ON CONFLICT DO NOTHING RETURNING before it sends, so exactly
        # one sender wins however many restarts, replicas or retries happen in
        # that day — the same claim-once idiom as tracker_dispatch_notices.
        # `payload` keeps what was sent, so a digest that reads wrong can be
        # checked against the numbers it was built from.
        """
        CREATE TABLE IF NOT EXISTS digest_deliveries (
            day        DATE PRIMARY KEY,
            claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            sent_at    TIMESTAMPTZ,
            payload    JSONB
        );
        """,
    ),
    (
        78,
        "merge_approvals + the `merge` key scope — 'merge this PR?' from the Teams chat",
        # One row per ask. The ask pins the PR's head sha; a decision is only
        # acted on for that exact commit, so a push after the ask turns the row
        # `stale` and a fresh ask replaces it rather than merging code nobody
        # looked at.
        #
        # `pending` is the only answerable state that can also be refused: a
        # decision refused for red or running CI leaves the row pending (with
        # the reason in `detail`) so it can be answered again after a re-run.
        # `failed` is a merge call GitHub rejected and may be approved again.
        # `approved` + dry_run is the recorded "would merge".
        #
        # The partial unique index is the one-ask-per-PR rule: a second ask for
        # a PR that already has a pending one is a no-op, not a duplicate.
        """
        CREATE TABLE IF NOT EXISTS merge_approvals (
            id          TEXT PRIMARY KEY,
            repo        TEXT NOT NULL,
            pr_number   INTEGER NOT NULL,
            pr_url      TEXT NOT NULL,
            head_sha    TEXT NOT NULL,
            job_id      TEXT,
            case_id     TEXT,
            status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected', 'merged', 'failed', 'stale')),
            dry_run     BOOLEAN NOT NULL DEFAULT TRUE,
            decided_by  TEXT,
            decided_at  TIMESTAMPTZ,
            chat_id     TEXT,
            detail      TEXT,
            merge_sha   TEXT,
            ask         JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_merge_approvals_one_pending_per_pr
            ON merge_approvals (repo, pr_number) WHERE status = 'pending';
        CREATE INDEX IF NOT EXISTS idx_merge_approvals_job ON merge_approvals (job_id);

        -- The `merge` key scope: what Hermes holds to relay a decision. It may
        -- read, decide merge approvals and answer agent questions, nothing else
        -- (enforced in embry0/api/deps.py). Drop-and-add keeps this re-runnable.
        ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_scope_check;
        ALTER TABLE api_keys ADD CONSTRAINT api_keys_scope_check
            CHECK (scope IN ('read', 'operate', 'admin', 'merge'));
        """,
    ),
    (
        79,
        "merge_approvals — post the ask once CI settles; asks retire themselves",
        # An ask is now recorded when the job finishes but posted to the chat
        # only once the PR's CI has settled (or a cap passed), so its
        # recommendation reads real CI instead of "pending". `posted_at` is
        # that moment; NULL = recorded, not yet shown to anyone.
        #
        # Nobody has to answer "don't merge": an ask whose PR was merged or
        # closed on GitHub becomes `closed`, and one left untouched past the
        # expiry becomes `expired`. Both carry the reason in `detail`.
        #
        # Every row before this migration was posted when it was created.
        """
        ALTER TABLE merge_approvals ADD COLUMN IF NOT EXISTS posted_at TIMESTAMPTZ;
        UPDATE merge_approvals SET posted_at = created_at WHERE posted_at IS NULL;

        ALTER TABLE merge_approvals DROP CONSTRAINT IF EXISTS merge_approvals_status_check;
        ALTER TABLE merge_approvals ADD CONSTRAINT merge_approvals_status_check
            CHECK (status IN ('pending', 'approved', 'rejected', 'merged', 'failed', 'stale', 'closed', 'expired'));

        -- The sweep's two reads: asks waiting to be posted, and posted asks to retire.
        CREATE INDEX IF NOT EXISTS idx_merge_approvals_pending_posted
            ON merge_approvals (posted_at) WHERE status = 'pending';
        """,
    ),
    (
        80,
        "merge_approvals.ask — unwrap the double-encoded JSON strings",
        # 78 and 79 passed json.dumps(ask) to a pool whose JSONB codec encodes
        # again, so every `ask` is a JSON *string* holding the object and
        # `ask->>'title'` is NULL. Unwrap in place; idempotent (objects are
        # left alone).
        """
        UPDATE merge_approvals SET ask = (ask #>> '{}')::jsonb
         WHERE jsonb_typeof(ask) = 'string';
        """,
    ),
    (
        81,
        "unwrap double-encoded JSONB in digest_deliveries and log_signatures (#382)",
        # Same bug as 80: json.dumps(...) handed to a pool whose JSONB codec
        # encodes again stored JSON *strings*. Unwrap in place; idempotent
        # (arrays/objects and NULLs are left alone).
        """
        UPDATE digest_deliveries SET payload = (payload #>> '{}')::jsonb
         WHERE jsonb_typeof(payload) = 'string';
        UPDATE log_signatures SET sample_lines = (sample_lines #>> '{}')::jsonb
         WHERE jsonb_typeof(sample_lines) = 'string';
        """,
    ),
    (
        82,
        "watcher_runs and known patterns are scoped to a stack, and the ticket is tracker-neutral",
        # A second watched stack (#378, #317) shares these tables. Three things
        # made that unsafe:
        #
        #  * `watcher_runs` had no repo at all, so the tick watermark, the
        #    unparseable back-off, the daily analysis budget, dedupe and the
        #    briefing were process-global — stack A would throttle and pollute
        #    stack B.
        #  * the filed ticket was `linear_issue_identifier`, a column only one
        #    tracker can fill. It becomes the same (tracker, key, url) triple
        #    the healing ledger already uses.
        #  * `watcher_known_patterns` keyed benign memory on the fingerprint
        #    alone though it carried a repo, so two stacks would overwrite each
        #    other's notes and read each other's.
        #
        # Existing rows keep repo '' — "the stack that ran before stacks
        # existed". The orchestrator adopts them for its configured watcher
        # repo at startup (WatcherRunsRepository.adopt_unscoped_rows), which
        # needs a value no migration can see.
        """
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS repo        TEXT NOT NULL DEFAULT '';
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS tracker     TEXT;
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS tracker_key TEXT;
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS tracker_url TEXT;

        UPDATE watcher_runs
           SET tracker = 'linear', tracker_key = linear_issue_identifier
         WHERE linear_issue_identifier IS NOT NULL AND tracker_key IS NULL;

        ALTER TABLE watcher_runs DROP COLUMN IF EXISTS linear_issue_identifier;

        CREATE INDEX IF NOT EXISTS idx_watcher_runs_repo_created
            ON watcher_runs (repo, created_at DESC);

        -- Benign-pattern memory is per (fingerprint, repo), like log_signatures.
        UPDATE watcher_known_patterns SET repo = '' WHERE repo IS NULL;
        ALTER TABLE watcher_known_patterns ALTER COLUMN repo SET DEFAULT '';
        ALTER TABLE watcher_known_patterns ALTER COLUMN repo SET NOT NULL;
        ALTER TABLE watcher_known_patterns DROP CONSTRAINT IF EXISTS watcher_known_patterns_pkey;
        ALTER TABLE watcher_known_patterns ADD PRIMARY KEY (fingerprint, repo);

        -- The tick mark was a single row by construction (CHECK (id = 1)):
        -- two stacks would have fought over one anchor, so each restart could
        -- read the other stack's tick as its own and skip a scheduled one.
        ALTER TABLE watcher_tick_attempts DROP CONSTRAINT IF EXISTS watcher_tick_attempts_id_check;
        ALTER TABLE watcher_tick_attempts ADD COLUMN IF NOT EXISTS repo TEXT NOT NULL DEFAULT '';
        ALTER TABLE watcher_tick_attempts DROP CONSTRAINT IF EXISTS watcher_tick_attempts_pkey;
        ALTER TABLE watcher_tick_attempts DROP COLUMN IF EXISTS id;
        ALTER TABLE watcher_tick_attempts ADD PRIMARY KEY (repo);

        COMMENT ON TABLE watcher_tick_attempts IS
            '#335/#378: one row per watched stack — when that stack''s watcher loop last STARTED a tick.';

        -- One open case per ticket, per repo: GitHub/GitLab issue numbers are
        -- unique only within their repo, which is why github was kept out of
        -- case-opening (healing/recorder.py) while this index was global.
        DROP INDEX IF EXISTS idx_healing_cases_open_tracker;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_healing_cases_open_tracker
            ON healing_cases (repo, tracker, tracker_key)
            WHERE tracker IS NOT NULL AND stage <> 'closed';
        """,
    ),
    (
        83,
        "watcher_stacks — what embry0 watches, one row per stack (#378, #297)",
        # The watcher read 24 flat WATCHER_* env vars, so "what do we watch"
        # was one value per process and changing it meant a redeploy (which
        # kills running jobs). A stack is now a row: its LogQL, where its
        # findings are filed, and the settings that differ from the global
        # defaults.
        #
        # `repo` is the primary key AND the scope key every shared table
        # already uses (watcher_runs.repo, log_signatures.repo,
        # healing_cases.repo), so a stack cannot exist twice under two names.
        #
        # `settings` holds only OVERRIDES. An absent key inherits the env
        # default, so a deployment that never writes a row behaves exactly as
        # it did — and a stack configured through the WATCHER_* env vars is
        # seeded from them at startup, once, only when the table is empty.
        """
        CREATE TABLE IF NOT EXISTS watcher_stacks (
            repo           TEXT PRIMARY KEY,
            enabled        BOOLEAN NOT NULL DEFAULT TRUE,
            logql          TEXT NOT NULL,
            tracker        TEXT NOT NULL DEFAULT 'linear'
                CHECK (tracker IN ('linear', 'github', 'gitlab')),
            tracker_target JSONB NOT NULL DEFAULT '{}'::jsonb,
            settings       JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        COMMENT ON COLUMN watcher_stacks.tracker_target IS
            'Where findings are filed: {"team_id", "project_id"} for linear; {} for github/gitlab, which file into the stack repo itself.';
        COMMENT ON COLUMN watcher_stacks.settings IS
            'Overrides only; an absent key inherits the global WATCHER_* default (services/watcher_stacks.py).';
        """,
    ),
    (
        84,
        "healing_cases.resolution_path — allow 'abandoned' (#410)",
        # A case accepted, attempted and given up had no honest resolution:
        # the five existing paths all claim something that did not happen
        # (cancelled = never accepted, self_resolved = it stopped by itself).
        # Without this value the ledger could not close such a case at all,
        # so it sat at `accepted` forever and the dead-man alert for an
        # undispatched acceptance paged on it — masking real ones behind it.
        #
        # The whole predicate is replaced rather than extended: it is a CHECK
        # over TEXT, not an enum. DROP IF EXISTS keeps a re-run idempotent.
        """
        ALTER TABLE healing_cases
            DROP CONSTRAINT IF EXISTS healing_cases_resolution_path_check;
        ALTER TABLE healing_cases
            ADD CONSTRAINT healing_cases_resolution_path_check
            CHECK (resolution_path IN ('embry0', 'out_of_band', 'cancelled',
                                       'non_code', 'self_resolved', 'abandoned'));
        """,
    ),
    (
        85,
        "backfill watcher_runs.released_at for drafts a human already accepted (#415)",
        # Acceptance moved the case off `tracked`, which frees the ledger cap,
        # but nothing stamped released_at. The legacy predicate still counted
        # the row, and a reader of released_at could not tell an answered
        # draft from one awaiting a human. Stamp the slot from accepted_at.
        # A draft still at `tracked` has no accepted_at and keeps its slot.
        # Already-released rows are left alone, so a re-run changes nothing.
        """
        UPDATE watcher_runs w
           SET released_at = src.accepted_at
          FROM (
              SELECT watcher_run_id, MIN(accepted_at) AS accepted_at
                FROM healing_cases
               WHERE accepted_at IS NOT NULL AND watcher_run_id IS NOT NULL
               GROUP BY watcher_run_id
          ) src
         WHERE w.id = src.watcher_run_id
           AND w.released_at IS NULL;

        COMMENT ON COLUMN watcher_runs.released_at IS
            '#278/#415: when this draft stopped holding a cap slot — reconcile (cancelled/done/missing) or acceptance. The ticket id is kept.';
        """,
    ),
    (
        86,
        "credential registry — credentials, credential_bindings, credential_uses (spec 2026-09-29)",
        # One row per account embry0 acts as (a forge token, an LLM OAuth
        # token or API key, an SSH key), encrypted with the same Fernet
        # provider as repo_environment. Bindings say which account a repo,
        # owner, host or the whole deployment uses for a role. Uses is the
        # per-job ledger: which account did job X run as.
        """
        CREATE TABLE IF NOT EXISTS credentials (
            id                TEXT PRIMARY KEY,
            kind              TEXT NOT NULL CHECK (kind IN ('forge_token','llm_oauth','llm_api_key','ssh_key')),
            provider          TEXT NOT NULL CHECK (provider IN ('github','gitlab','anthropic','xai','ssh')),
            host              TEXT NOT NULL,
            label             TEXT NOT NULL,
            git_author_name   TEXT,
            git_author_email  TEXT,
            secret_ciphertext TEXT NOT NULL,
            public_material   TEXT,
            masked_preview    TEXT NOT NULL,
            verified_login    TEXT,
            status            TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok','disabled','quarantined')),
            status_reason     TEXT,
            quarantined_until TIMESTAMPTZ,
            created_by        TEXT NOT NULL,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            rotated_at        TIMESTAMPTZ,
            last_used_at      TIMESTAMPTZ,
            UNIQUE (provider, label)
        );

        CREATE TABLE IF NOT EXISTS credential_bindings (
            id            BIGSERIAL PRIMARY KEY,
            scope_kind    TEXT NOT NULL CHECK (scope_kind IN ('repo','owner','host','global')),
            scope_value   TEXT NOT NULL,
            role          TEXT NOT NULL CHECK (role IN ('forge','llm','deploy')),
            provider      TEXT NOT NULL,
            credential_id TEXT NOT NULL REFERENCES credentials(id) ON DELETE RESTRICT,
            pinned        BOOLEAN NOT NULL DEFAULT FALSE,
            priority      INTEGER NOT NULL DEFAULT 0,
            created_by    TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (scope_kind, scope_value, role, credential_id)
        );
        -- One credential per scope, role and provider everywhere except the
        -- global LLM pool, which is many by design.
        CREATE UNIQUE INDEX IF NOT EXISTS credential_bindings_single
            ON credential_bindings (scope_kind, scope_value, role, provider)
            WHERE scope_kind <> 'global' OR role <> 'llm';

        CREATE TABLE IF NOT EXISTS credential_uses (
            id               BIGSERIAL PRIMARY KEY,
            credential_id    TEXT REFERENCES credentials(id) ON DELETE SET NULL,
            credential_label TEXT NOT NULL,
            job_id           TEXT NOT NULL,
            role             TEXT NOT NULL,
            provider         TEXT NOT NULL,
            resolved_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            outcome          TEXT
        );
        CREATE INDEX IF NOT EXISTS credential_uses_job ON credential_uses (job_id);
        CREATE INDEX IF NOT EXISTS credential_uses_cred ON credential_uses (credential_id, resolved_at DESC);
        """,
    ),
    (
        87,
        "repos.docker_access — the shared Docker daemon is an admin grant per repo (#522)",
        # A profile with dind_enabled used to hand every sandbox on it the
        # client certs of the privileged daemon that also runs the credential
        # proxies and every other sandbox — the builtin qa-jvm included. From
        # here on the profile only asks; the repo row has to say yes.
        #
        # Backfill: a repo that already selects a dind_enabled profile keeps
        # the daemon, so the upgrade changes nothing for it. "Selects" means
        # any place a profile name is stored for the repo: its preference,
        # its stored qa.yaml (every `sandbox_profile:` value, quoted or not,
        # in any layer), or a non-QA job that ran on such a profile. QA job
        # rows are left out on purpose: standalone QA stamps `qa-jvm` on every
        # row as a label, whatever profile the run resolved. A yaml comment
        # of the form `# sandbox_profile: x` also counts — the backfill errs
        # towards keeping access a repo may rely on, never towards granting
        # it to a repo that did not have it.
        """
        ALTER TABLE repos ADD COLUMN IF NOT EXISTS docker_access BOOLEAN NOT NULL DEFAULT FALSE;

        COMMENT ON COLUMN repos.docker_access IS
            '#522: admin grant. When true, a sandbox for this repo whose profile sets dind_enabled gets the shared Docker daemon (client certs + DOCKER_HOST): code from the repo can then control that daemon, including the credential proxies holding forge tokens. No profile, qa.yaml or job can set it.';

        UPDATE repos r
           SET docker_access = TRUE
         WHERE NOT r.docker_access
           AND r.repo IN (
               SELECT p.repo
                 FROM repo_preferences p
                 JOIN sandbox_profiles s ON s.name = p.sandbox_profile AND s.dind_enabled
               UNION
               SELECT c.repo
                 FROM repo_qa_configs c
                 CROSS JOIN LATERAL regexp_matches(
                     c.yaml_text,
                     'sandbox_profile["'']?[[:blank:]]*:[[:blank:]]*["'']?([^"''[:space:],}#]+)',
                     'g'
                 ) AS m(v)
                 JOIN sandbox_profiles s ON s.name = m.v[1] AND s.dind_enabled
               UNION
               SELECT j.repo
                 FROM jobs j
                 JOIN sandbox_profiles s ON s.name = j.sandbox_profile AND s.dind_enabled
                WHERE j.pipeline_template IS DISTINCT FROM 'qa'
           );
        """,
    ),
    (
        88,
        "api_keys.allowed_repos — a per-key repository allowlist",
        # NULL means the key may start work on any repository, which is what
        # every key minted before this column could do, so nothing changes on
        # upgrade. An empty array would read as "no repository" to one reader
        # and "unrestricted" to another, so it is refused: the API stores NULL
        # when an operator clears the list.
        """
        ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS allowed_repos TEXT[];

        ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_allowed_repos_not_empty;
        ALTER TABLE api_keys ADD CONSTRAINT api_keys_allowed_repos_not_empty
            CHECK (allowed_repos IS NULL OR cardinality(allowed_repos) > 0);

        COMMENT ON COLUMN api_keys.allowed_repos IS
            'Repositories (owner/name) this key may start or continue work on. NULL: unrestricted. Matched case-insensitively and through REPO_RENAMES.';
        """,
    ),
    (
        89,
        "jobs.finished_at backfill for terminal rows written without one (#345)",
        # Until #345, fail_orphaned (boot-time reconciliation) and the
        # paused-job expiry fallback set a terminal status in raw SQL without
        # finished_at, bypassing the invariant update() keeps (RAV-1271). Those
        # rows have no duration, so the job-duration histogram and every "how
        # long did it take" query silently left them out.
        #
        # The backfilled value is updated_at: the trigger stamped it when the
        # terminal write happened, and it is the latest time the row is known
        # to have been touched — never earlier than the real end. Idempotent:
        # a stamped row no longer matches. jobs.updated_at is preserved the
        # way migration 71 does it, for the same reason (see the comment
        # there).
        """
        ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at;
        UPDATE jobs
           SET finished_at = COALESCE(updated_at, created_at)
         WHERE finished_at IS NULL
           AND status IN ('completed', 'partial', 'failed', 'cancelled', 'expired', 'pr_merged', 'pr_closed');
        ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at;
        """,
    ),
    (
        90,
        "qa_volume_state — drop the rows of per-job volumes whose job has ended (#328)",
        # Nothing deleted these rows until #328, so every per-job volume ever
        # created left one behind. A per-job volume is removed once its job is
        # terminal (destroy_for_job, or the VolumeReaper backstop), so a row
        # whose job is terminal — or has no jobs row at all — describes a
        # volume that is gone or about to be. Losing a row only costs a
        # re-warm; per-repo rows are shared and left alone.
        """
        DELETE FROM qa_volume_state s
         WHERE s.scope = 'per-job'
           AND NOT EXISTS (
               SELECT 1 FROM jobs j
                WHERE j.job_id = s.scope_key
                  AND j.status NOT IN (
                      'completed', 'partial', 'failed', 'cancelled', 'expired', 'skipped', 'pr_merged', 'pr_closed'
                  )
           );
        """,
    ),
    (
        91,
        "pipeline_templates.agent_models — drop the map nothing read (#468)",
        # Stored by the template API since the table existed and read by no
        # execution path: a template names a model on each step's
        # config.model, which the resolver does read. The API now refuses the
        # field, so the column goes with it.
        """
        ALTER TABLE pipeline_templates DROP COLUMN IF EXISTS agent_models;
        """,
    ),
    (
        92,
        "jobs.interrupted_at / resume_attempts / launch — a restart recovers jobs instead of failing them (#307)",
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS interrupted_at TIMESTAMPTZ;
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS resume_attempts INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS launch JSONB;

        COMMENT ON COLUMN jobs.interrupted_at IS
            '#307: when an orchestrator shutdown (drain) last stopped or deferred this job. Cleared when boot recovers the job; left set on a job boot could not recover.';
        COMMENT ON COLUMN jobs.resume_attempts IS
            '#307: boot recoveries after an unclean stop (a crash or kill, no drain). Bounded by MAX_RESUME_ATTEMPTS so a job that takes the orchestrator down cannot loop.';
        COMMENT ON COLUMN jobs.launch IS
            '#307: what the executor needs to start this job again from the beginning (runner kind and its arguments). NULL on rows written before it.';
        """,
    ),
    (
        93,
        "qa_app_results.trace_url — drop the column nothing ever set (#644)",
        # No QA node wrote a trace URL, so every row is NULL; the API and the
        # dashboard dropped the field in #642 and the code in this change.
        # QA traces are served by the authenticated per-app artifact route.
        """
        ALTER TABLE qa_app_results DROP COLUMN IF EXISTS trace_url;
        """,
    ),
    (
        94,
        "healing_cases.signature_source — how the watcher chose a case's signature (#657)",
        # #290 anchored every watcher case to the window's loudest cluster,
        # whatever the proposal was about; #657 anchors it to a cluster the
        # proposal's own evidence quotes and falls back to the loudest only
        # when nothing does. Confirm-healed must tell the two apart, because a
        # fallback signature says nothing about whether this case's fix
        # worked. NULL: not a watcher anchor, or opened before this column.
        # The vocabulary is SignatureSource in services/healing/lifecycle.py.
        """
        ALTER TABLE healing_cases ADD COLUMN IF NOT EXISTS signature_source TEXT
            CHECK (signature_source IN ('evidence', 'fallback'));

        COMMENT ON COLUMN healing_cases.signature_source IS
            '#657: how the watcher chose signature_id. evidence = a window cluster the proposal quotes; fallback = nothing it quotes is in the window, so the window''s loudest line (confirm-healed answers inconclusive). NULL = not a watcher anchor, or opened before #657.';
        """,
    ),
    (
        95,
        "job_logs correlation columns — run_id, node, event_type; traces.result admits running (#36)",
        # Every event already lands in job_logs as JSON text. These columns
        # are the same fields lifted out so a run, a node or a type can be
        # indexed without scanning the JSON; agent_id was never written. A
        # trace row is now written at run start as 'running' and finalized
        # at the end, so the column's vocabulary gains that value (no CHECK
        # existed; this documents it).
        """
        ALTER TABLE job_logs ADD COLUMN IF NOT EXISTS run_id TEXT;
        ALTER TABLE job_logs ADD COLUMN IF NOT EXISTS node TEXT;
        ALTER TABLE job_logs ADD COLUMN IF NOT EXISTS event_type TEXT;
        ALTER TABLE job_logs DROP COLUMN IF EXISTS agent_id;
        CREATE INDEX IF NOT EXISTS idx_job_logs_job_event_type ON job_logs (job_id, event_type);
        CREATE INDEX IF NOT EXISTS idx_job_logs_run_id ON job_logs (run_id) WHERE run_id IS NOT NULL;

        COMMENT ON COLUMN traces.result IS
            '#36: success | error | running (written at run start, replaced at run end)';
        """,
    ),
    (
        96,
        "pr_reviews + repo_preferences.pr_review — review a pull request when it is ready (#30)",
        # One row per review a trigger asked for. trigger_key is the dedupe
        # key — ready:<repo>#<number>@<sha> for a ready event,
        # command:<forge>:<comment id> for a /embry0 review comment — and the
        # unique index makes a redelivered webhook a no-op across restarts.
        # job_id is SET NULL when a job row is purged, so the earlier review's
        # verdict outlives it and the next review can still read it.
        """
        ALTER TABLE repo_preferences ADD COLUMN IF NOT EXISTS pr_review JSONB;
        COMMENT ON COLUMN repo_preferences.pr_review IS
            '#30: pull request review settings {"enabled": bool, "depth": "full"|"targeted"|"read_only", "model": str|null, "ready_authors": "team"|"anyone"}. NULL = never configured, which means off; a missing ready_authors means team.';

        CREATE TABLE IF NOT EXISTS pr_reviews (
            id          TEXT PRIMARY KEY,
            repo        TEXT NOT NULL,
            number      INTEGER NOT NULL,
            head_sha    TEXT NOT NULL,
            trigger     TEXT NOT NULL CHECK (trigger IN ('ready', 'command')),
            trigger_key TEXT NOT NULL,
            job_id      TEXT REFERENCES jobs(job_id) ON DELETE SET NULL,
            verdict     JSONB,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            posted_at   TIMESTAMPTZ
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pr_reviews_trigger_key ON pr_reviews (trigger_key);
        CREATE INDEX IF NOT EXISTS idx_pr_reviews_repo_number ON pr_reviews (repo, number, created_at DESC);
        COMMENT ON COLUMN pr_reviews.verdict IS
            '#30: the reviewer''s parsed verdict, kept whether or not it was posted. The next review of the same pull request reads it.';
        COMMENT ON COLUMN pr_reviews.posted_at IS
            '#30: when the review landed on the forge. NULL = not (yet) posted.';
        """,
    ),
    (
        97,
        "organizations — the forge owners embry0 maintains as a whole (ADR 0010)",
        # Every sense embry0 has (webhook or tracker intake, log watching, QA)
        # is switched on per repository, so an owner with dozens of
        # repositories is dozens of decisions nobody takes. The organization
        # is the row that makes the owner the unit: its forge, the credential
        # embry0 acts with, and what that credential can do there (`access`,
        # written by the probe). Discovery, the needs list and the wizard
        # hang from it.
        #
        # `owner` is stored lowercase, the way the forges compare it. The
        # credential is a soft reference: deleting the credential leaves the
        # organization, with no way to act, which the needs list reports.
        """
        CREATE TABLE IF NOT EXISTS organizations (
            owner          TEXT PRIMARY KEY,
            forge          TEXT NOT NULL CHECK (forge IN ('github', 'gitlab')),
            credential_id  TEXT REFERENCES credentials(id) ON DELETE SET NULL,
            display_name   TEXT,
            settings       JSONB NOT NULL DEFAULT '{}'::jsonb,
            access         JSONB NOT NULL DEFAULT '{}'::jsonb,
            repo_count     INTEGER,
            discovered_at  TIMESTAMPTZ,
            status         TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'paused', 'removed')),
            created_by     TEXT,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        COMMENT ON TABLE organizations IS
            'ADR 0010: a forge owner embry0 maintains as a whole. access = what the credential can do there, from the probe; settings = defaults for repositories under it.';
        """,
    ),
    (
        98,
        "org_repo_facts and org_discovery_runs — what discovery found under an owner (ADR 0010, slice 2)",
        # One fact row per repository, replaced on every run (the forge is the
        # source of truth, so history lives in the runs ledger, not in old
        # facts). `repo` is the key every other table scopes by, so a
        # repository that moves owners keeps one row. `facts` holds what a
        # person needs to decide: boot hint, frontend, tests, CI, env keys,
        # webhook visibility and presence, and embry0's own state (registered,
        # QA config, watcher stack, tracker mapping).
        """
        CREATE TABLE IF NOT EXISTS org_repo_facts (
            owner           TEXT NOT NULL,
            repo            TEXT PRIMARY KEY,
            run_id          TEXT,
            archived        BOOLEAN NOT NULL DEFAULT FALSE,
            private         BOOLEAN NOT NULL DEFAULT FALSE,
            fork            BOOLEAN NOT NULL DEFAULT FALSE,
            default_branch  TEXT,
            language        TEXT,
            pushed_at       TIMESTAMPTZ,
            open_issues     INTEGER,
            facts           JSONB NOT NULL DEFAULT '{}'::jsonb,
            seen_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_org_repo_facts_owner ON org_repo_facts (owner, pushed_at DESC);

        CREATE TABLE IF NOT EXISTS org_discovery_runs (
            id           TEXT PRIMARY KEY,
            owner        TEXT NOT NULL,
            status       TEXT NOT NULL CHECK (status IN ('running', 'done', 'error')),
            repos_total  INTEGER,
            repos_seen   INTEGER NOT NULL DEFAULT 0,
            summary      JSONB NOT NULL DEFAULT '{}'::jsonb,
            error        TEXT,
            started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at  TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_org_discovery_runs_owner ON org_discovery_runs (owner, started_at DESC);
        """,
    ),
    (
        99,
        "org_needs — what embry0 still needs to maintain an owner (ADR 0011)",
        # A need is derived from the newest run's fact rows every time; the
        # row exists so a person's answer survives rediscovery. The key is
        # (owner, kind, signature), the signature being the set of
        # repositories the need covers: the same question again finds its row
        # and keeps its status and case; a different set is a new question.
        # case_id is the healing case (origin 'org') that puts the need on
        # the awaiting-decision list; deleting a case clears it and keeps
        # the need. org_needs_synced names the run each owner's needs were
        # last synced from: a run syncs them when it finishes, and a read
        # catches up only when the newest finished run is not that one.
        """
        CREATE TABLE IF NOT EXISTS org_needs (
            id          TEXT PRIMARY KEY,
            owner       TEXT NOT NULL,
            run_id      TEXT,
            kind        TEXT NOT NULL,
            signature   TEXT NOT NULL,
            title       TEXT NOT NULL,
            detail      TEXT NOT NULL DEFAULT '',
            repos       JSONB NOT NULL DEFAULT '[]'::jsonb,
            action      JSONB NOT NULL DEFAULT '{}'::jsonb,
            status      TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'done', 'dismissed')),
            case_id     TEXT REFERENCES healing_cases(id) ON DELETE SET NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (owner, kind, signature)
        );
        CREATE INDEX IF NOT EXISTS idx_org_needs_owner ON org_needs (owner, status);

        CREATE TABLE IF NOT EXISTS org_needs_synced (
            owner       TEXT PRIMARY KEY,
            run_id      TEXT NOT NULL,
            synced_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        COMMENT ON TABLE org_needs IS
            'ADR 0011: one need per owner, kind and repository set, derived from the newest discovery run; status and case_id are the person''s answer and survive rediscovery.';
        """,
    ),
    (
        100,
        "hosts, repo_hosts and the tailnet_api_key credential kind — the machines that run the code (ADR 0013)",
        # A host is where a repository's code runs: the facts a maintainer
        # needs after a merge (the logs, whether the deploy landed) live on
        # machines, not in repositories. `name` is unique ignoring case, so
        # a tailnet import can find the host it made before; a removed host
        # keeps its row, so an import does not bring it back. `log_source`
        # is {kind: journald|docker|loki, selector} or NULL.
        #
        # repo_hosts says which repositories a host serves and as what
        # (`role`); `repo` is the lowercase path, the form credential
        # bindings use.
        #
        # The credential registry gains the `tailnet_api_key` kind (provider
        # `tailscale`), bound at global scope with the `tailnet` role, and a
        # `metadata` column for non-secret settings that go with a secret:
        # the tailnet a key reads. The CHECKs on kind, provider and role are
        # the auto-named column constraints of migration 86.
        """
        CREATE TABLE IF NOT EXISTS hosts (
            id            TEXT PRIMARY KEY,
            name          TEXT NOT NULL,
            address       TEXT NOT NULL DEFAULT '',
            transport     TEXT NOT NULL CHECK (transport IN ('tailnet', 'ssh', 'http')),
            roles         JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(roles) = 'array'),
            log_source    JSONB CHECK (
                log_source IS NULL
                OR (jsonb_typeof(log_source) = 'object' AND log_source->>'kind' IN ('journald', 'docker', 'loki'))
            ),
            tags          JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(tags) = 'array'),
            source        TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'tailnet')),
            last_seen_at  TIMESTAMPTZ,
            status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'unreachable', 'removed')),
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS hosts_name_unique ON hosts (lower(name));

        CREATE TABLE IF NOT EXISTS repo_hosts (
            repo        TEXT NOT NULL,
            host_id     TEXT NOT NULL REFERENCES hosts(id) ON DELETE CASCADE,
            role        TEXT NOT NULL DEFAULT 'app',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (repo, host_id)
        );
        CREATE INDEX IF NOT EXISTS idx_repo_hosts_host ON repo_hosts (host_id);

        COMMENT ON TABLE hosts IS
            'ADR 0013: a machine that runs code embry0 maintains. transport = how embry0 reaches it; log_source = where its logs come from; source = manual or a tailnet import.';

        ALTER TABLE credentials ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_kind_check;
        ALTER TABLE credentials ADD CONSTRAINT credentials_kind_check
            CHECK (kind IN ('forge_token', 'llm_oauth', 'llm_api_key', 'ssh_key', 'tailnet_api_key'));
        ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_provider_check;
        ALTER TABLE credentials ADD CONSTRAINT credentials_provider_check
            CHECK (provider IN ('github', 'gitlab', 'anthropic', 'xai', 'ssh', 'tailscale'));
        ALTER TABLE credential_bindings DROP CONSTRAINT IF EXISTS credential_bindings_role_check;
        ALTER TABLE credential_bindings ADD CONSTRAINT credential_bindings_role_check
            CHECK (role IN ('forge', 'llm', 'deploy', 'tailnet'));
        """,
    ),
]
