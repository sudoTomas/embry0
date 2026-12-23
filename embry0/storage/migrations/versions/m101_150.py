"""Database migrations 101–150."""

from __future__ import annotations

from embry0.storage.migrations._helpers import _credential_text_rewrite_sql

MIGRATIONS_101_150: list[tuple[int, str, str]] = [
    (
        101,
        "agent identity columns, skill_sources and inline_skills (agent identity and skills spec 3.1, 3.2)",
        # Identity: display_name ('' = show the slug), avatar and color from the
        # fixed vocabularies in embry0/agents/identity.py, tagline. The UPDATE
        # writes the builtin identities for rows still at the defaults so an
        # upgraded deployment shows the roster without a reseed; the seeders
        # carry the same values for a fresh database.
        #
        # skill_sources: where skills come from (spec 3.2). credential_id is
        # reserved and always NULL in this release. inline_skills: SKILL.md
        # documents written in the dashboard, rendered into the `local` source.
        """
        ALTER TABLE agent_definitions ADD COLUMN IF NOT EXISTS display_name TEXT NOT NULL DEFAULT '';
        ALTER TABLE agent_definitions ADD COLUMN IF NOT EXISTS avatar TEXT NOT NULL DEFAULT 'golem';
        ALTER TABLE agent_definitions ADD COLUMN IF NOT EXISTS color TEXT NOT NULL DEFAULT 'slate';
        ALTER TABLE agent_definitions ADD COLUMN IF NOT EXISTS tagline TEXT NOT NULL DEFAULT '';

        UPDATE agent_definitions SET display_name = v.display_name, avatar = v.avatar, color = v.color, tagline = v.tagline
        FROM (VALUES
            ('triage',      'Triage',      'seer',      'violet',  'Reads the issue, sets the course.'),
            ('developer',   'Developer',   'smith',     'amber',   'Forges the change.'),
            ('review',      'Reviewer',    'warden',    'rose',    'Guards the gate.'),
            ('qa',          'QA',          'alchemist', 'emerald', 'Proves it in the vessel.'),
            ('onboarding',  'Onboarding',  'herald',    'sky',     'Announces a new repository.'),
            ('pr-reviewer', 'PR Reviewer', 'arbiter',   'cyan',    'Weighs a pull request.'),
            ('research',    'Research',    'scholar',   'gold',    'Reads everything first.'),
            ('analysis',    'Analysis',    'oracle',    'violet',  'Finds the pattern.'),
            ('ops',         'Ops',         'engineer',  'amber',   'Keeps it running.')
        ) AS v(type, display_name, avatar, color, tagline)
        WHERE agent_definitions.type = v.type AND agent_definitions.display_name = '';

        CREATE TABLE IF NOT EXISTS skill_sources (
            id             TEXT PRIMARY KEY,
            kind           TEXT NOT NULL CHECK (kind IN ('git', 'path', 'inline')),
            url            TEXT NOT NULL DEFAULT '',
            ref            TEXT NOT NULL DEFAULT '',
            resolved_sha   TEXT NOT NULL DEFAULT '',
            plugin_name    TEXT NOT NULL DEFAULT '',
            skills         JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(skills) = 'array'),
            status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'error')),
            error          TEXT NOT NULL DEFAULT '',
            enabled        BOOLEAN NOT NULL DEFAULT TRUE,
            is_builtin     BOOLEAN NOT NULL DEFAULT FALSE,
            credential_id  TEXT,
            synced_at      TIMESTAMPTZ,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE skill_sources IS
            'Where agent skills come from: a pinned public git repository, a directory in the orchestrator container, or the inline SKILL.md rows. Synced into the skills store and mounted read-only into sandboxes.';

        CREATE TABLE IF NOT EXISTS inline_skills (
            name         TEXT PRIMARY KEY,
            description  TEXT NOT NULL,
            body         TEXT NOT NULL,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE inline_skills IS
            'SKILL.md documents written in the dashboard; rendered into the `local` skill source.';
        """,
    ),
    (
        102,
        "standards and repo_standard_state — an owner's versioned standards and each repository's place under them (ADR 0014)",
        # A standard is one version of an owner's standard of one kind: the
        # schema (the roles, type scale and rules every standard of the kind
        # names) and the values (this owner's fill of the roles), with prose
        # and the references it was measured from. A write makes a new
        # version and supersedes the active one; the partial unique index
        # keeps one active version per owner and kind, and the superseded
        # versions are the history. `owner` is the forge owner, lowercase as
        # organizations store it, with no foreign key: a standard may be
        # written before its organization is registered.
        #
        # repo_standard_state is a repository's place under its owner's
        # standard of a kind: a mode (off until an admin says otherwise, so
        # nothing changes for any repository), the newest audit started, and
        # the score and finding count of the newest audit that completed.
        # last_audit_job_id is SET NULL when its job row is purged, so the
        # score outlives the job.
        """
        CREATE TABLE IF NOT EXISTS standards (
            id            TEXT PRIMARY KEY,
            owner         TEXT NOT NULL,
            kind          TEXT NOT NULL CHECK (kind IN ('design')),
            version       INTEGER NOT NULL CHECK (version >= 1),
            status        TEXT NOT NULL CHECK (status IN ('draft', 'active', 'superseded')),
            schema        JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(schema) = 'object'),
            values        JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(values) = 'object'),
            prose         TEXT NOT NULL DEFAULT '',
            "references"  JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof("references") = 'array'),
            created_by    TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (owner, kind, version)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS standards_one_active ON standards (owner, kind) WHERE status = 'active';

        CREATE TABLE IF NOT EXISTS repo_standard_state (
            repo               TEXT NOT NULL,
            owner              TEXT NOT NULL,
            kind               TEXT NOT NULL CHECK (kind IN ('design')),
            mode               TEXT NOT NULL DEFAULT 'off' CHECK (mode IN ('off', 'advise', 'enforce')),
            last_audit_at      TIMESTAMPTZ,
            last_audit_job_id  TEXT REFERENCES jobs(job_id) ON DELETE SET NULL,
            score              INTEGER CHECK (score IS NULL OR score BETWEEN 0 AND 100),
            findings_open      INTEGER NOT NULL DEFAULT 0 CHECK (findings_open >= 0),
            exceptions         JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(exceptions) = 'array'),
            created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (repo, kind)
        );
        CREATE INDEX IF NOT EXISTS idx_repo_standard_state_owner ON repo_standard_state (owner, kind);
        CREATE INDEX IF NOT EXISTS idx_repo_standard_state_audit_job
            ON repo_standard_state (last_audit_job_id) WHERE last_audit_job_id IS NOT NULL;

        COMMENT ON TABLE standards IS
            'ADR 0014: one version of an owner''s standard of one kind. schema = the shape every standard of the kind shares (roles, type scale, rules); values = this owner''s fill of the roles. One active version per owner and kind.';
        COMMENT ON TABLE repo_standard_state IS
            'ADR 0014: a repository''s place under its owner''s standard of one kind. mode off = never audited; score and findings_open = the newest completed audit, at last_audit_at; last_audit_job_id = the newest audit started.';
        """,
    ),
    (
        103,
        "credentials.provider takes the OpenAI-compatible LLM providers (docs/providers.md)",
        # An API key for openai, openrouter, google, groq, deepseek or a custom
        # OpenAI-compatible endpoint is a credentials row like an xAI key. Only
        # the provider CHECK widens: kind, bindings and uses already allow any
        # LLM provider name.
        """
        ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_provider_check;
        ALTER TABLE credentials ADD CONSTRAINT credentials_provider_check
            CHECK (provider IN ('github', 'gitlab', 'anthropic', 'xai', 'ssh', 'tailscale',
                                'openai', 'openrouter', 'google', 'groq', 'deepseek', 'custom'));
        """,
    ),
    (
        104,
        "repo_config_revisions: every change to a repo's test setup and preferences (ADR 0019)",
        # One row per write that changed a repository's stored test setup
        # (surface qa_config: the yaml text) or its preferences row (surface
        # preferences: the row without updated_at). before is NULL when the
        # write created the row and after is NULL when it removed it. The
        # storage classes append in the write's own transaction and keep the
        # newest 100 rows per repo and surface. No foreign key to repos, so
        # the history outlives a repository's removal.
        """
        CREATE TABLE IF NOT EXISTS repo_config_revisions (
            id          BIGSERIAL PRIMARY KEY,
            repo        TEXT NOT NULL,
            surface     TEXT NOT NULL CHECK (surface IN ('qa_config', 'preferences')),
            before      JSONB,
            after       JSONB,
            actor       TEXT NOT NULL DEFAULT '',
            source      TEXT NOT NULL DEFAULT 'person'
                        CHECK (source IN ('person', 'bootstrap', 'onboard', 'proposal', 'restore')),
            reason      TEXT NOT NULL DEFAULT '',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_repo_config_revisions_repo ON repo_config_revisions (repo, surface, id DESC);
        """,
    ),
    (
        105,
        "repo_setup_proposals: agent-proposed test setups a person applies (ADR 0019)",
        # The onboarding agent in propose mode stores its validated and
        # smoke-tested draft here instead of in repo_qa_configs. A row is
        # running while its job runs, then pending or failed; a person moves
        # a pending row to applied or rejected, and a pending row whose base
        # changed becomes stale. base_updated_at is repo_qa_configs.updated_at
        # when the run started (NULL: no setup yet), for a compare-and-set
        # apply. The partial unique index allows one running or pending row
        # per repo, so it is also the lock against two setup runs at once.
        """
        CREATE TABLE IF NOT EXISTS repo_setup_proposals (
            id               TEXT PRIMARY KEY,
            repo             TEXT NOT NULL,
            job_id           TEXT,
            status           TEXT NOT NULL
                             CHECK (status IN ('running', 'pending', 'applied', 'rejected', 'stale', 'failed')),
            base_updated_at  TIMESTAMPTZ,
            proposed_yaml    TEXT,
            notes_md         TEXT NOT NULL DEFAULT '',
            smoke            JSONB,
            failure          TEXT NOT NULL DEFAULT '',
            created_by       TEXT NOT NULL DEFAULT '',
            decided_by       TEXT,
            decided_at       TIMESTAMPTZ,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_repo_setup_proposals_repo ON repo_setup_proposals (repo, created_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_repo_setup_proposals_live
            ON repo_setup_proposals (repo) WHERE status IN ('running', 'pending');
        """,
    ),
    (
        106,
        "specialist agent identities for rows still at the defaults (docs/specialist-agents.md)",
        # Migration 101 wrote the nine core agents' identity. The eight
        # read-only specialists are seeded rows too, and a deployment that
        # seeded them before identity existed shows them as slug / golem /
        # slate until each is reset. Same shape as 101: only rows still at
        # the defaults (display_name = '') are written, so an operator's edit
        # survives; the values are BUILTIN_IDENTITY in embry0/agents/identity.py
        # (tests/unit/storage/test_migration_106.py pins the two in sync).
        """
        UPDATE agent_definitions SET display_name = v.display_name, avatar = v.avatar, color = v.color, tagline = v.tagline
        FROM (VALUES
            ('kintsugi',       'Kintsugi',       'monk',     'gold',    'Finds every crack, proves it, writes the seal.'),
            ('gardener',       'Gardener',       'skiller',  'emerald', 'Pulls one weed per run, provably.'),
            ('interrogator',   'Interrogator',   'rogue',    'rose',    'Four angles on a diff, then a verdict.'),
            ('why',            'Why',            'mystic',   'violet',  'Finds the forces that shaped the code.'),
            ('how',            'How',            'bard',     'sky',     'Explains a subsystem before you change it.'),
            ('blast-radius',   'Blast Radius',   'scout',    'amber',   'Finds what a change breaks beyond the diff.'),
            ('comment-sicko',  'Comment Sicko',  'pirate',   'cyan',    'Deletes the comments that do the code''s job badly.'),
            ('design-auditor', 'Design Auditor', 'archmage', 'gold',    'Measures a frontend against its standard.')
        ) AS v(type, display_name, avatar, color, tagline)
        WHERE agent_definitions.type = v.type AND agent_definitions.display_name = '';
        """,
    ),
    (
        107,
        "traces.skill_actions: each run's tool calls by the skill they train (progression spec 2026-10-24)",
        # Keys are ``kind:skill`` from embry0/execution/skill_actions.py,
        # values call counts. Older rows keep '{}' and progression reads
        # their tools_called instead.
        """
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS skill_actions JSONB NOT NULL DEFAULT '{}';
        """,
    ),
    (
        108,
        "owner proposals: repo owners, the answers owners give, the propose key scope (docs/superpowers/specs/2026-10-24-owner-proposals-design.md)",
        # owners: the GitHub logins that answer for a repository; NULL falls
        # back to its CODEOWNERS. proposal_decisions: one row per answer, the
        # newest per proposal deciding whether it is still asked. The
        # `propose` scope: read, plus answering proposals (embry0/api/deps.py).
        """
        ALTER TABLE repo_preferences ADD COLUMN IF NOT EXISTS owners JSONB;
        CREATE TABLE IF NOT EXISTS proposal_decisions (
            id           BIGSERIAL PRIMARY KEY,
            proposal_id  TEXT NOT NULL,
            repo         TEXT NOT NULL,
            kind         TEXT NOT NULL CHECK (kind IN ('case', 'issue', 'finding')),
            decision     TEXT NOT NULL CHECK (decision IN ('accept', 'decline', 'snooze')),
            decided_by   TEXT NOT NULL,
            reason       TEXT NOT NULL DEFAULT '',
            until        TIMESTAMPTZ,
            job_id       TEXT,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_proposal_decisions_proposal ON proposal_decisions (proposal_id, created_at DESC);
        ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_scope_check;
        ALTER TABLE api_keys ADD CONSTRAINT api_keys_scope_check
            CHECK (scope IN ('read', 'operate', 'admin', 'merge', 'propose'));
        """,
    ),
    (
        109,
        "jobs.area: the part of a monorepo a job's pull request changes (docs/superpowers/specs/2026-10-25-monorepo-areas-design.md)",
        # The name of the area in the repository's .embry0/areas.yml that most
        # of the PR's files fall in; NULL when the repository names no areas,
        # the files fall in none, or embry0 did not open the PR.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS area TEXT;
        """,
    ),
    (
        110,
        "leads: work embry0 finds by itself (backlog tickets, failing CI, alerts, flaky checks, unanswered reviews) (docs/superpowers/specs/2026-10-25-leads-design.md)",
        # One row per thing a finder saw, keyed by a hash of the repository and
        # what the finder knows it by. A finder that reads its whole source and
        # no longer sees a lead marks it gone; it is never deleted. Owners
        # answer leads through proposal_decisions, whose kinds widen to match.
        """
        CREATE TABLE IF NOT EXISTS leads (
            id          TEXT PRIMARY KEY,
            kind        TEXT NOT NULL CHECK (kind IN ('ticket', 'ci', 'alert', 'flaky', 'review')),
            repo        TEXT NOT NULL,
            source_key  TEXT NOT NULL,
            title       TEXT NOT NULL,
            summary     TEXT NOT NULL DEFAULT '',
            details     TEXT NOT NULL DEFAULT '',
            url         TEXT,
            severity    TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN ('low', 'medium', 'high', 'critical')),
            effort      TEXT NOT NULL DEFAULT 'medium' CHECK (effort IN ('small', 'medium', 'large')),
            action      TEXT NOT NULL DEFAULT '',
            area        TEXT,
            data        JSONB NOT NULL DEFAULT '{}',
            state       TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'gone')),
            first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            gone_at     TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_leads_state_repo_kind ON leads (state, repo, kind);
        ALTER TABLE proposal_decisions DROP CONSTRAINT IF EXISTS proposal_decisions_kind_check;
        ALTER TABLE proposal_decisions ADD CONSTRAINT proposal_decisions_kind_check
            CHECK (kind IN ('case', 'issue', 'finding', 'ticket', 'ci', 'alert', 'flaky', 'review'));
        """,
    ),
    (
        111,
        "log_signatures.analysed_at/analysed_verdict/analysed_count: what the last analysis found in a signature (docs/superpowers/specs/2026-10-25-watcher-efficiency-design.md)",
        # The watcher's novelty gate: a signature an analysis read and found
        # nothing in is not paid for again until the per-stack hours pass, or
        # its volume outgrows what that analysis read.
        """
        ALTER TABLE log_signatures ADD COLUMN IF NOT EXISTS analysed_at TIMESTAMPTZ;
        ALTER TABLE log_signatures ADD COLUMN IF NOT EXISTS analysed_verdict TEXT;
        ALTER TABLE log_signatures ADD COLUMN IF NOT EXISTS analysed_count INTEGER;
        """,
    ),
    (
        112,
        "job_ratings: the player's evaluation of a finished quest (docs/superpowers/specs/2026-10-25-world-design.md)",
        # One row per job: how the person judged the work (good, needs work,
        # bad), what they did with it (merged, sent back, rejected) and the
        # follow-up job a send-back started. Shown in the character's quest
        # log; it feeds no experience.
        """
        CREATE TABLE IF NOT EXISTS job_ratings (
            job_id          TEXT PRIMARY KEY,
            rating          TEXT CHECK (rating IN ('good', 'needs_work', 'bad')),
            verdict         TEXT CHECK (verdict IN ('merged', 'sent_back', 'rejected')),
            note            TEXT NOT NULL DEFAULT '',
            followup_job_id TEXT,
            rated_by        TEXT NOT NULL,
            rated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
    ),
    (
        113,
        "provider fallback: the deployment's fallback order and the substitution on each run (docs/superpowers/specs/2026-10-25-provider-fallback-design.md)",
        # The order rides the single provider_config row like disabled_models;
        # [] is off. A run that ran on a fallback model records what it stood
        # in for on its trace; NULL for every other run.
        """
        ALTER TABLE provider_config
            ADD COLUMN IF NOT EXISTS fallback_models JSONB NOT NULL DEFAULT '[]'::jsonb;
        COMMENT ON COLUMN provider_config.fallback_models IS
            'catalogue model ids, in order, an agent runs on when its own model''s provider has no usable account. [] = off.';
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS fallback JSONB;
        COMMENT ON COLUMN traces.fallback IS
            '{"instead_of", "provider", "reason", "until"} when the run ran on a fallback model; NULL otherwise.';
        """,
    ),
    (
        114,
        "provider_catalogs: OpenRouter's live model list, every model with tool calling at its own price (docs/providers.md)",
        # One row per provider whose model list is read live (only openrouter
        # today). models holds the last good list; a failed refresh writes only
        # last_error/last_error_at, so the list in force survives it.
        """
        CREATE TABLE IF NOT EXISTS provider_catalogs (
            provider       TEXT PRIMARY KEY,
            models         JSONB NOT NULL DEFAULT '[]'::jsonb,
            skipped        JSONB NOT NULL DEFAULT '{}'::jsonb,
            fetched_at     TIMESTAMPTZ,
            last_error     TEXT,
            last_error_at  TIMESTAMPTZ
        );
        COMMENT ON TABLE provider_catalogs IS
            'A provider''s live model list (OpenRouter): models = the last good list, skipped = what it left out by reason.';
        """,
    ),
    (
        115,
        "local models: the local server's run cap, the watcher's local-first model, and the leases on its slots (docs/providers.md, local models)",
        # The cap and the watcher's model ride the single provider_config row.
        # A lease is one run on the operator's local model server: taken
        # before the run, deleted after it, and expired by itself if the
        # process that took it died first.
        """
        ALTER TABLE provider_config ADD COLUMN IF NOT EXISTS local_max_runs INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE provider_config DROP CONSTRAINT IF EXISTS provider_config_local_max_runs_check;
        ALTER TABLE provider_config ADD CONSTRAINT provider_config_local_max_runs_check
            CHECK (local_max_runs BETWEEN 1 AND 64);
        COMMENT ON COLUMN provider_config.local_max_runs IS
            'how many agent runs the local model server takes at once (the custom provider); the rest wait or go elsewhere.';
        ALTER TABLE provider_config ADD COLUMN IF NOT EXISTS watcher_local_model TEXT NOT NULL DEFAULT '';
        COMMENT ON COLUMN provider_config.watcher_local_model IS
            'custom/<model> the watcher analyses run on first while a local slot is free; empty = off.';
        CREATE TABLE IF NOT EXISTS local_model_leases (
            lease_id    TEXT PRIMARY KEY,
            job_id      TEXT NOT NULL DEFAULT '',
            agent_type  TEXT NOT NULL DEFAULT '',
            model       TEXT NOT NULL DEFAULT '',
            acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at  TIMESTAMPTZ NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_local_model_leases_expires ON local_model_leases (expires_at);
        """,
    ),
    (
        116,
        "spent account waits: what a parked job waits for, and until when (spec 2026-10-25, spent account waits)",
        # A spent account with nothing ready to move to parks the job
        # (status paused) instead of failing it; the account-wait loop goes
        # on with it when the account is ready again. NULL: not waiting.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS account_wait JSONB;
        COMMENT ON COLUMN jobs.account_wait IS
            'a parked job''s wait for an LLM account: {provider, reason, until (UTC ISO), model, agent, chosen, watch, mode resume|relaunch}; NULL when not waiting.';
        CREATE INDEX IF NOT EXISTS idx_jobs_account_wait ON jobs (job_id) WHERE account_wait IS NOT NULL;
        """,
    ),
    (
        117,
        "proposal briefs: what is wrong and how embry0 would fix it, in plain words (spec 2026-10-25, proposal briefs)",
        # One brief per owner proposal still asked, written by a model from
        # what embry0 holds about it; input_hash says what it was written
        # from, so a changed proposal gets a new one.
        """
        CREATE TABLE IF NOT EXISTS proposal_briefs (
            proposal_id TEXT PRIMARY KEY,
            input_hash  TEXT NOT NULL,
            title       TEXT NOT NULL,
            problem     TEXT NOT NULL,
            fix         TEXT NOT NULL,
            size        TEXT NOT NULL CHECK (size IN ('small', 'medium', 'large')),
            model       TEXT NOT NULL DEFAULT '',
            written_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE proposal_briefs IS
            'an owner proposal in plain words (title, problem, fix, size), written by a model from the proposal as input_hash says.';
        """,
    ),
    (
        118,
        "slop is not a bug: the slopometer's verdict on a code job and on a watcher finding (spec 2026-10-25, slop dungeon)",
        # Triage and the watcher classify a job or a finding as a bug, slop or
        # noise. A slop job runs the Slopmaster's cleanup, whose diff counts
        # land in jobs.work_nature.cleanup. NULL: not classified.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS work_nature JSONB;
        COMMENT ON COLUMN jobs.work_nature IS
            'the slopometer''s verdict on a code job: {nature bug|slop|noise, slop_score 0-100, kinds, evidence [{path, why}], cleanup {added, removed}}; NULL when not classified.';
        ALTER TABLE healing_cases ADD COLUMN IF NOT EXISTS work_nature JSONB;
        COMMENT ON COLUMN healing_cases.work_nature IS
            'the watcher''s slopometer verdict on its finding, in the shape of jobs.work_nature; NULL when not classified.';
        """,
    ),
    (
        119,
        "job briefs: what a job is about, why it matters and what done looks like, in plain words (spec 2026-10-26, job briefs)",
        # One brief per job, written by a model from its task and what embry0
        # knows about it; input_hash says what it was written from (and the
        # prompt's version), so a changed task or a new prompt gets a new one.
        """
        CREATE TABLE IF NOT EXISTS job_briefs (
            job_id     TEXT PRIMARY KEY,
            input_hash TEXT NOT NULL,
            title      TEXT NOT NULL,
            what       TEXT NOT NULL,
            why        TEXT NOT NULL,
            done       TEXT NOT NULL,
            size       TEXT NOT NULL CHECK (size IN ('small', 'medium', 'large')),
            model      TEXT NOT NULL DEFAULT '',
            written_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE job_briefs IS
            'a job in plain words (title, what, why, done, size), written by a model from the job as input_hash says.';
        """,
    ),
    (
        120,
        "done when: the finish line a code job works to (spec 2026-10-26, done when)",
        # Triage drafts it, a person may replace it, and the coding run's
        # report on it is kept with it. NULL: the job has no list.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS done_when JSONB;
        COMMENT ON COLUMN jobs.done_when IS
            'the finish line a code job works to: {items [{id, done, shown_by}], out_of_scope, source triage|ticket|person, edited_by, edited_at, report {items [{id, met, evidence}], unmet, reported, checked_at}}; NULL when the job has none.';
        """,
    ),
    (
        121,
        "the slop-o-meter: each repository's history, forge events and weekly slop score (spec 2026-10-26, slop-o-meter)",
        # A repository's commits and forge events are read into these tables a
        # bounded batch at a time; the weekly series and the score per
        # repository and area are recomputed from them. area '' is the whole
        # repository.
        """
        CREATE TABLE IF NOT EXISTS slop_meter_repos (
            repo            TEXT PRIMARY KEY,
            head_sha        TEXT,
            commits_read    INTEGER NOT NULL DEFAULT 0,
            commits_total   INTEGER NOT NULL DEFAULT 0,
            comments_since          TIMESTAMPTZ,
            review_comments_since   TIMESTAMPTZ,
            reviews_since           TIMESTAMPTZ,
            mirrored_at     TIMESTAMPTZ,
            computed_at     TIMESTAMPTZ,
            error           TEXT,
            error_at        TIMESTAMPTZ
        );
        COMMENT ON TABLE slop_meter_repos IS
            'where the slop-o-meter is in each repository: the mirror''s head, how many commits of its history are read, a cursor per forge event listing, the last error.';
        CREATE TABLE IF NOT EXISTS slop_meter_commits (
            repo         TEXT NOT NULL,
            sha          TEXT NOT NULL,
            seq          INTEGER NOT NULL,
            authored_at  TIMESTAMPTZ NOT NULL,
            author_name  TEXT NOT NULL DEFAULT '',
            author_email TEXT NOT NULL DEFAULT '',
            message      TEXT NOT NULL DEFAULT '',
            files        JSONB NOT NULL DEFAULT '[]'::jsonb,
            coauthors    JSONB NOT NULL DEFAULT '[]'::jsonb,
            ai_coauthor  BOOLEAN NOT NULL DEFAULT FALSE,
            bot          BOOLEAN NOT NULL DEFAULT FALSE,
            subcommits   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (repo, sha)
        );
        CREATE INDEX IF NOT EXISTS idx_slop_meter_commits_seq ON slop_meter_commits (repo, seq);
        CREATE TABLE IF NOT EXISTS slop_meter_events (
            repo   TEXT NOT NULL,
            id     TEXT NOT NULL,
            kind   TEXT NOT NULL,
            login  TEXT NOT NULL,
            at     TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (repo, id)
        );
        CREATE TABLE IF NOT EXISTS slop_meter_logins (
            login      TEXT PRIMARY KEY,
            email      TEXT NOT NULL DEFAULT '',
            checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE slop_meter_logins IS
            'a forge login''s commit email (empty when none was found), so its comments count toward its sessions.';
        CREATE TABLE IF NOT EXISTS slop_meter_judgments (
            repo       TEXT NOT NULL,
            sha        TEXT NOT NULL,
            slop       BOOLEAN NOT NULL,
            reason     TEXT NOT NULL DEFAULT '',
            model      TEXT NOT NULL DEFAULT '',
            judged_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (repo, sha)
        );
        CREATE TABLE IF NOT EXISTS slop_meter_weeks (
            repo     TEXT NOT NULL,
            area     TEXT NOT NULL DEFAULT '',
            week     DATE NOT NULL,
            cost     DOUBLE PRECISION NOT NULL,
            capacity DOUBLE PRECISION NOT NULL,
            slop     DOUBLE PRECISION NOT NULL,
            lines    DOUBLE PRECISION NOT NULL,
            score    DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (repo, area, week)
        );
        CREATE TABLE IF NOT EXISTS slop_meter_scores (
            repo         TEXT NOT NULL,
            area         TEXT NOT NULL DEFAULT '',
            score        DOUBLE PRECISION NOT NULL,
            level        INTEGER NOT NULL,
            name         TEXT NOT NULL,
            provisional  BOOLEAN NOT NULL DEFAULT FALSE,
            commits      INTEGER NOT NULL DEFAULT 0,
            computed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (repo, area)
        );
        COMMENT ON TABLE slop_meter_scores IS
            'the slop-o-meter''s current score per repository (an empty area) and per area: cumulative slop over cumulative attention cost, its level and name, provisional while an outlier commit is not judged.';
        """,
    ),
    (
        122,
        "slop-o-meter: the way each repository's history was read, so a better one reads it again (renames found)",
        # history_version 1 read moves as deletions plus additions; a
        # repository whose version is older than the code's is read again.
        """
        ALTER TABLE slop_meter_repos ADD COLUMN IF NOT EXISTS history_version INTEGER NOT NULL DEFAULT 1;
        COMMENT ON COLUMN slop_meter_repos.history_version IS
            'how the stored history was read (embry0.services.slop_meter.history.HISTORY_VERSION); older is read again.';
        """,
    ),
    (
        123,
        "scout: the loop's runs, and its two lead kinds (crack, weed)",
        # spec 2026-10-27. A crack is a kintsugi ledger row and a weed a garden
        # weed card, read from a scouting job pinned to the local model.
        """
        ALTER TABLE leads DROP CONSTRAINT IF EXISTS leads_kind_check;
        ALTER TABLE leads ADD CONSTRAINT leads_kind_check
            CHECK (kind IN ('ticket', 'ci', 'alert', 'flaky', 'review', 'crack', 'weed'));
        ALTER TABLE proposal_decisions DROP CONSTRAINT IF EXISTS proposal_decisions_kind_check;
        ALTER TABLE proposal_decisions ADD CONSTRAINT proposal_decisions_kind_check
            CHECK (kind IN ('case', 'issue', 'finding', 'ticket', 'ci', 'alert', 'flaky', 'review', 'crack', 'weed'));
        CREATE TABLE IF NOT EXISTS scout_runs (
            job_id        TEXT PRIMARY KEY,
            repo          TEXT NOT NULL,
            area          TEXT NOT NULL DEFAULT '',
            template      TEXT NOT NULL,
            dispatched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            harvested_at  TIMESTAMPTZ,
            leads         INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_scout_runs_unit ON scout_runs (lower(repo), area, template, dispatched_at DESC);
        CREATE INDEX IF NOT EXISTS idx_scout_runs_open ON scout_runs (dispatched_at) WHERE harvested_at IS NULL;
        COMMENT ON TABLE scout_runs IS
            'scout loop (embry0.services.scout): one row per scouting job; harvested_at once its leads were stored.';
        """,
    ),
    (
        124,
        "knowledge maps: the uploaded maps, people's marks on their parts, and what was sent",
        # spec 2026-10-27. A scanner uploads a map of a codebase or an
        # organization (embry0.map/1); a person marks its parts, a bloat mark
        # becomes a weed lead, and sending a part starts a job.
        """
        CREATE TABLE IF NOT EXISTS knowledge_maps (
            slug          TEXT PRIMARY KEY,
            title         TEXT NOT NULL,
            repo          TEXT,
            commit_sha    TEXT,
            source        TEXT NOT NULL DEFAULT '',
            generated_at  TIMESTAMPTZ,
            uploaded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            uploaded_by   TEXT NOT NULL DEFAULT '',
            node_count    INTEGER NOT NULL DEFAULT 0,
            edge_count    INTEGER NOT NULL DEFAULT 0,
            graph         TEXT NOT NULL,
            details       JSONB NOT NULL DEFAULT '{}'::jsonb
        );
        COMMENT ON TABLE knowledge_maps IS
            'knowledge maps (embry0.services.knowledge_maps): the last upload per slug; graph is the parts and links as JSON text, details one record per part.';
        CREATE TABLE IF NOT EXISTS knowledge_map_marks (
            map_slug  TEXT NOT NULL,
            node_id   TEXT NOT NULL,
            marked_by TEXT NOT NULL,
            verdict   TEXT NOT NULL CHECK (verdict IN ('bloat', 'keep', 'unsure')),
            note      TEXT NOT NULL DEFAULT '',
            marked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (map_slug, node_id, marked_by)
        );
        COMMENT ON TABLE knowledge_map_marks IS
            'knowledge maps: each person''s current mark on a part; clearing a mark deletes its row.';
        CREATE TABLE IF NOT EXISTS knowledge_map_sends (
            id        BIGSERIAL PRIMARY KEY,
            map_slug  TEXT NOT NULL,
            node_id   TEXT NOT NULL,
            kind      TEXT NOT NULL CHECK (kind IN ('remove', 'fix', 'analysis')),
            repo      TEXT NOT NULL,
            lead_id   TEXT,
            job_id    TEXT,
            error     TEXT,
            sent_by   TEXT NOT NULL,
            note      TEXT NOT NULL DEFAULT '',
            sent_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS idx_knowledge_map_sends_part ON knowledge_map_sends (map_slug, node_id, sent_at DESC);
        COMMENT ON TABLE knowledge_map_sends IS
            'knowledge maps: every part sent to an agent, with the lead and the job it started or the error it met.';
        """,
    ),
    (
        125,
        "decisions: a person's GitHub login, and hand-offs (a decision sent to a teammate)",
        # spec 2026-10-27. Owners are GitHub logins and people sign in with an
        # email: github_login links the two, so a viewer's owned quests are known.
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS github_login TEXT;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_users_github_login_lower
            ON users (LOWER(github_login)) WHERE github_login IS NOT NULL AND github_login <> '';
        CREATE TABLE IF NOT EXISTS handoffs (
            id          TEXT PRIMARY KEY,
            decision_id TEXT NOT NULL,
            repo        TEXT NOT NULL DEFAULT '',
            title       TEXT NOT NULL DEFAULT '',
            from_actor  TEXT NOT NULL,
            to_email    TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT '',
            state       TEXT NOT NULL DEFAULT 'open'
                        CHECK (state IN ('open', 'decided', 'returned', 'passed', 'cancelled')),
            outcome     TEXT,
            closed_by   TEXT,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            closed_at   TIMESTAMPTZ
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_handoffs_one_open ON handoffs (decision_id) WHERE state = 'open';
        CREATE INDEX IF NOT EXISTS idx_handoffs_open_to ON handoffs (LOWER(to_email)) WHERE state = 'open';
        COMMENT ON TABLE handoffs IS
            'decisions (spec 2026-10-27): a decision one person sent another; at most one open per decision.';
        """,
    ),
    (
        126,
        "decisions: asks, one message to one person about one decision, and each decision's code",
        # spec 2026-10-27. A code is never given to another decision; at most one
        # live ask per decision and person.
        """
        CREATE TABLE IF NOT EXISTS decision_codes (
            decision_id TEXT PRIMARY KEY,
            code        TEXT NOT NULL UNIQUE,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE TABLE IF NOT EXISTS asks (
            id          TEXT PRIMARY KEY,
            decision_id TEXT NOT NULL,
            recipient   TEXT NOT NULL,
            state       TEXT NOT NULL DEFAULT 'queued'
                        CHECK (state IN ('queued', 'sent', 'reminded', 'answered', 'expired', 'withdrawn')),
            due_at      TIMESTAMPTZ NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            sent_at     TIMESTAMPTZ,
            reminders   INTEGER NOT NULL DEFAULT 0,
            message_ref TEXT,
            answered_at TIMESTAMPTZ,
            answer      TEXT,
            answered_by TEXT,
            closed_at   TIMESTAMPTZ
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_asks_live ON asks (decision_id, LOWER(recipient))
            WHERE state IN ('queued', 'sent', 'reminded');
        CREATE INDEX IF NOT EXISTS idx_asks_live_due ON asks (due_at) WHERE state IN ('queued', 'sent', 'reminded');
        COMMENT ON TABLE asks IS
            'decisions (spec 2026-10-27): one message to one person about one decision, queued to answered or expired.';
        """,
    ),
    (
        127,
        "agent avatars: the adventurer presets renamed with the original progression theme",
        # The warrior presets now follow the medal tiers (silver to obsidian,
        # crimson), the mage preset is the sorcerer and the tool-carrier the
        # artisan. A stored avatar keeps its look under its new name.
        """
        UPDATE agent_definitions SET avatar = CASE avatar
            WHEN 'iron-warrior' THEN 'silver-warrior'
            WHEN 'steel-warrior' THEN 'gold-warrior'
            WHEN 'mithril-warrior' THEN 'platinum-warrior'
            WHEN 'adamant-warrior' THEN 'diamond-warrior'
            WHEN 'rune-warrior' THEN 'obsidian-warrior'
            WHEN 'dragon-warrior' THEN 'crimson-warrior'
            WHEN 'mystic' THEN 'sorcerer'
            WHEN 'skiller' THEN 'artisan'
            ELSE avatar END
        WHERE avatar IN ('iron-warrior', 'steel-warrior', 'mithril-warrior', 'adamant-warrior',
                         'rune-warrior', 'dragon-warrior', 'mystic', 'skiller');
        """,
    ),
    (
        128,
        "config_revisions: every change to a settings document (spec 2026-10-28)",
        # One row per write that changed a settings document's text: the
        # stored document before and after ({"yaml_text", "data",
        # "schema_version"}), who made it and which path it came through.
        # scope is 'deployment' today; the organization layer adds its own.
        # The store appends in the write's own transaction and keeps the
        # newest 100 rows per scope and surface, as repo_config_revisions
        # does for a repository's test setup (ADR 0019), which stays as it is.
        """
        CREATE TABLE IF NOT EXISTS config_revisions (
            id          BIGSERIAL PRIMARY KEY,
            scope       TEXT NOT NULL,
            surface     TEXT NOT NULL CHECK (surface IN ('settings')),
            before      JSONB,
            after       JSONB,
            actor       TEXT NOT NULL DEFAULT '',
            source      TEXT NOT NULL DEFAULT 'person'
                        CHECK (source IN ('person', 'file', 'bootstrap', 'restore', 'upgrade')),
            reason      TEXT NOT NULL DEFAULT '',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_config_revisions_scope ON config_revisions (scope, surface, id DESC);
        COMMENT ON TABLE config_revisions IS
            'spec 2026-10-28: every change to a settings document, before and after, with actor, source and reason; newest 100 per scope and surface.';
        """,
    ),
    (
        129,
        "settings_documents: the deployment's operator policy as one document (spec 2026-10-28)",
        # yaml_text is the document as written, comments included; data is
        # its sparse, validated values, which every reader reads. generation
        # goes up in the transaction of every write, so a reader that sees a
        # new generation also sees its values. bootstrapped_keys lists the
        # section keys (section.key) whose environment value was imported, or
        # found unset, so each key's import runs once, and a key a later
        # release adds to a section is still imported. The deployment's row
        # is inserted here, so a reader never meets a missing row; the
        # application writes its content, since SQL cannot validate it.
        """
        CREATE TABLE IF NOT EXISTS settings_documents (
            scope                  TEXT PRIMARY KEY CHECK (scope = 'deployment'),
            yaml_text              TEXT NOT NULL DEFAULT '',
            data                   JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(data) = 'object'),
            schema_version         INTEGER NOT NULL DEFAULT 1 CHECK (schema_version >= 1),
            generation             BIGINT NOT NULL DEFAULT 1,
            bootstrapped_keys      TEXT[] NOT NULL DEFAULT '{}',
            updated_by             TEXT NOT NULL DEFAULT '',
            created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        INSERT INTO settings_documents (scope) VALUES ('deployment') ON CONFLICT (scope) DO NOTHING;
        COMMENT ON TABLE settings_documents IS
            'spec 2026-10-28: operator policy, one YAML document per deployment with one section per feature. data = the validated values of yaml_text.';
        """,
    ),
    (
        130,
        "progression: the content pack an operator edits, its draft and its versions",
        # spec 2026-10-28 (#176). One pack per deployment. No row means the
        # shipped default, so a release that changes it reaches a deployment
        # nobody customised. Every activation is a new version; the newest
        # 100 superseded ones are kept. The application writes the content,
        # since SQL cannot validate a pack. A version number is never reused,
        # so an If-Match on a replaced draft cannot match the next one.
        # parent_version is the active version a row was written over: a
        # draft saved over version 3 is not activated over version 4.
        """
        CREATE TABLE IF NOT EXISTS progression_packs (
            version         INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY CHECK (version >= 1),
            status          TEXT NOT NULL CHECK (status IN ('draft', 'active', 'superseded')),
            schema_version  INTEGER NOT NULL,
            follows_default BOOLEAN NOT NULL DEFAULT FALSE,
            text            TEXT,
            document        JSONB CHECK (document IS NULL OR jsonb_typeof(document) = 'object'),
            based_on        TEXT,
            source          TEXT NOT NULL CHECK (source IN ('person', 'file', 'restore', 'reset', 'upgrade')),
            reason          TEXT NOT NULL DEFAULT '',
            created_by      TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            activated_at    TIMESTAMPTZ,
            parent_version  INTEGER NOT NULL DEFAULT 0 CHECK (parent_version >= 0),
            CHECK (follows_default OR (text IS NOT NULL AND document IS NOT NULL)),
            CHECK (NOT follows_default OR (text IS NULL AND document IS NULL))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS progression_packs_one_active
            ON progression_packs ((true)) WHERE status = 'active';
        CREATE UNIQUE INDEX IF NOT EXISTS progression_packs_one_draft
            ON progression_packs ((true)) WHERE status = 'draft';
        COMMENT ON TABLE progression_packs IS
            'progression (#176): the content pack, one active version and one draft at most; no row is the shipped default.';
        CREATE TABLE IF NOT EXISTS progression_pack_defaults (
            hash        TEXT PRIMARY KEY,
            text        TEXT NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE progression_pack_defaults IS
            'progression (#176): each shipped default a stored pack was based on, so a later release can show what moved.';
        """,
    ),
    (
        131,
        "progression: a daily rollup of experience per pack, and the two trace indexes its reads use",
        # #176, spec 2026-10-28 section 7. The closed days are folded once per
        # pack hash (embry0/services/progression_rollup.py), so a read of
        # GET /progression folds only the raw events of the last few days.
        # One rollup row per pack, its rows deleted with it, stamped with the
        # version of the code that folded it. A milestone keeps its exact time
        # and its place in the fold (seq).
        #
        # The indexes: the recent runs by start time, and one agent's
        # successful runs (the quests' journal and the reviews fact). Plain
        # CREATE INDEX, not CONCURRENTLY: the runner wraps each migration in a
        # transaction (see migration 16). It holds a SHARE lock on traces while
        # it builds, which blocks trace writes, not reads; migrations run at
        # startup, before this orchestrator writes a trace.
        """
        CREATE TABLE IF NOT EXISTS progression_rollups (
            pack_hash    TEXT PRIMARY KEY,
            fold_version TEXT NOT NULL,
            timezone     TEXT NOT NULL,
            through_day  DATE NOT NULL,
            boundary     TIMESTAMPTZ NOT NULL,
            state        JSONB NOT NULL CHECK (jsonb_typeof(state) = 'object'),
            rewards      JSONB NOT NULL CHECK (jsonb_typeof(rewards) = 'array'),
            built_at     TIMESTAMPTZ NOT NULL,
            rebuilt_at   TIMESTAMPTZ NOT NULL
        );
        CREATE TABLE IF NOT EXISTS progression_daily (
            pack_hash  TEXT NOT NULL REFERENCES progression_rollups (pack_hash) ON DELETE CASCADE,
            day        DATE NOT NULL,
            agent_type TEXT NOT NULL,
            skill      TEXT NOT NULL,
            xp         BIGINT NOT NULL,
            PRIMARY KEY (pack_hash, day, agent_type, skill)
        );
        CREATE TABLE IF NOT EXISTS progression_milestones (
            pack_hash  TEXT NOT NULL REFERENCES progression_rollups (pack_hash) ON DELETE CASCADE,
            seq        INTEGER NOT NULL,
            at         TIMESTAMPTZ NOT NULL,
            kind       TEXT NOT NULL CHECK (kind IN ('level', 'agent_level', 'rare')),
            agent_type TEXT NOT NULL,
            skill      TEXT,
            level      INTEGER,
            rare       TEXT,
            PRIMARY KEY (pack_hash, seq)
        );
        CREATE INDEX IF NOT EXISTS idx_traces_created_at ON traces (created_at);
        CREATE INDEX IF NOT EXISTS idx_traces_success_agent
            ON traces (agent_type, created_at) WHERE result = 'success' AND error_code IS NULL;
        COMMENT ON TABLE progression_rollups IS
            'progression (#176): the closed days of the pack calendar folded once, per pack hash; see progression_rollup.py.';
        """,
    ),
    (
        132,
        "jobs: an index on pr_url, so the first_try fact finds an earlier job on the same pull request (#208)",
        # The first_try fact looks for an earlier job on the same issue OR the
        # same pull request, once per merged job. With issue_id indexed and
        # pr_url not, Postgres cannot serve the OR from indexes and scans jobs
        # for every merged job. With both, it answers each with a BitmapOr.
        # Partial: most jobs never open a pull request.
        #
        # Plain CREATE INDEX, not CONCURRENTLY: the runner wraps each
        # migration in a transaction (see migration 16). The build holds a
        # SHARE lock on jobs, which blocks writes to jobs, not reads, until
        # it commits; migrations run at startup, before this orchestrator
        # writes a job.
        """
        CREATE INDEX IF NOT EXISTS idx_jobs_pr_url ON jobs (pr_url) WHERE pr_url IS NOT NULL;
        """,
    ),
    (
        133,
        "knowledge maps: each map's owner, keyed by owner and slug, with its marks, sends and leads (#180)",
        # A map belongs to the forge owner it describes, and a caller sees
        # and changes the maps of the owners its key covers. The owner is the
        # owner part of the map's repo, lowercased (forge owners ignore
        # case); a map with no repo gets NULL, which only an admin sees or
        # changes until an admin gives it an owner. The owner column is the
        # only record of it: the stored graph text is not parsed or rewritten
        # (text an older release stored may not be valid JSONB), and a read
        # adds the owner to what it serves.
        #
        # A primary key cannot hold NULL, so the key is a unique index with
        # NULLS NOT DISTINCT (PostgreSQL 15+; embry0 runs 16): two unowned
        # maps of one slug conflict as two owned ones do, and the upload's
        # ON CONFLICT (slug, owner) upserts both kinds. slug leads, so an
        # address that names only a slug is still read through the index.
        #
        # Marks and sends have no foreign key to their map (they outlive it
        # and come back with the next upload of the same map), so each
        # carries its map's owner, backfilled from the map of its slug; one
        # whose map was deleted keeps NULL. A map's weed leads record the
        # owner too, so an upload closes only its own map's leads. Each
        # backfill takes a slug only while one map has it, so running this
        # again after owners share slugs moves nothing.
        """
        ALTER TABLE knowledge_maps ADD COLUMN IF NOT EXISTS owner TEXT;
        UPDATE knowledge_maps m SET owner = lower(split_part(m.repo, '/', 1))
            WHERE m.owner IS NULL AND position('/' IN coalesce(m.repo, '')) > 1
              AND NOT EXISTS (SELECT 1 FROM knowledge_maps o WHERE o.slug = m.slug AND o.owner IS NOT NULL);
        ALTER TABLE knowledge_maps DROP CONSTRAINT IF EXISTS knowledge_maps_pkey;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_maps_slug_owner
            ON knowledge_maps (slug, owner) NULLS NOT DISTINCT;
        COMMENT ON COLUMN knowledge_maps.owner IS
            'the forge owner the map belongs to, lowercased; NULL: no one''s, seen and changed only by an admin.';

        ALTER TABLE knowledge_map_marks ADD COLUMN IF NOT EXISTS map_owner TEXT;
        UPDATE knowledge_map_marks k SET map_owner = m.owner FROM knowledge_maps m
            WHERE m.slug = k.map_slug AND k.map_owner IS NULL AND m.owner IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM knowledge_maps o WHERE o.slug = m.slug AND o.owner IS DISTINCT FROM m.owner);
        ALTER TABLE knowledge_map_marks DROP CONSTRAINT IF EXISTS knowledge_map_marks_pkey;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_map_marks_part
            ON knowledge_map_marks (map_slug, node_id, marked_by, map_owner) NULLS NOT DISTINCT;
        COMMENT ON COLUMN knowledge_map_marks.map_owner IS 'the owner of the marked map (knowledge_maps.owner).';

        ALTER TABLE knowledge_map_sends ADD COLUMN IF NOT EXISTS map_owner TEXT;
        UPDATE knowledge_map_sends s SET map_owner = m.owner FROM knowledge_maps m
            WHERE m.slug = s.map_slug AND s.map_owner IS NULL AND m.owner IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM knowledge_maps o WHERE o.slug = m.slug AND o.owner IS DISTINCT FROM m.owner);
        COMMENT ON COLUMN knowledge_map_sends.map_owner IS 'the owner of the map the part was sent from.';

        UPDATE leads l SET data = l.data || jsonb_build_object('map_owner', m.owner) FROM knowledge_maps m
            WHERE l.kind = 'weed' AND l.source_key LIKE 'map:' || m.slug || ':%' AND NOT (l.data ? 'map_owner')
              AND NOT EXISTS (SELECT 1 FROM knowledge_maps o WHERE o.slug = m.slug AND o.owner IS DISTINCT FROM m.owner);
        """,
    ),
    (
        134,
        "settings_documents: a layer per organization and per repository beside the deployment's (spec 2026-10-29)",
        # Widens the scope check of migration 129 and nothing else. A layer is
        # a row under its own scope, organization:<owner> or
        # repository:<owner>/<name>, created by its first write; the
        # deployment's row keeps its scope, its values and its generation, so
        # an ETag a client holds stays valid. The owner and name patterns are
        # embry0/settings/scope.py's. config_revisions needs no change: its
        # scope is free text, indexed with the surface.
        """
        ALTER TABLE settings_documents DROP CONSTRAINT IF EXISTS settings_documents_scope_check;
        ALTER TABLE settings_documents ADD CONSTRAINT settings_documents_scope_check CHECK (
            scope = 'deployment'
            OR scope ~ '^organization:[a-z0-9_][a-z0-9._-]*$'
            OR scope ~ '^repository:[a-z0-9_][a-z0-9._-]*(/[a-z0-9._-]+)+$'
        );
        COMMENT ON TABLE settings_documents IS
            'spec 2026-10-28 and 2026-10-29: operator policy as YAML documents, one for the deployment and one layer per organization and repository that sets its own; data = the validated values of yaml_text.';
        """,
    ),
    (
        135,
        "background_spend: what each background model call outside a job spent, by feature (#164)",
        # The briefs and the Slop-O-Meter's judgments ask a model directly,
        # outside any job, so neither jobs nor traces see what they spend. One
        # row per call: the feature that made it, the model and the
        # repository it was about, the tokens the provider reported and their
        # price (price_run in embry0/agents/_tool_loop.py, as a turn of a
        # chat-completions job is priced). The budget gate's daily and monthly
        # rollup and /stats add it to what jobs spent, reading this month's
        # rows as a range of idx_background_spend_at; /stats' lifetime total
        # sums cost_usd from the same index alone (it INCLUDEs the column), an
        # index-only scan that never reads the table's wider rows. A call on
        # the operator's own server costs 0 and is recorded all the same, for
        # its tokens. No retention, like the jobs' and traces' spend. call_id
        # is the caller's id for the call, so a row stored again after a
        # driver error that hid its commit is not counted twice; at is when
        # the call was made, not when its row was stored.
        """
        CREATE TABLE IF NOT EXISTS background_spend (
            call_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            at                 TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            feature            TEXT NOT NULL,
            model              TEXT NOT NULL,
            repo               TEXT,
            input_tokens       INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
            output_tokens      INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
            cache_read_tokens  INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
            cost_usd           DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (cost_usd >= 0)
        );
        CREATE INDEX IF NOT EXISTS idx_background_spend_at ON background_spend (at) INCLUDE (cost_usd);
        COMMENT ON TABLE background_spend IS
            '#164: one row per model call a background feature (proposal_brief, job_brief, slop_judge) made outside a job, priced as a job run is; counted by the budget caps and /stats.';
        """,
    ),
    (
        136,
        "background_scope_exits: when a repository left a background feature's scope (#165)",
        # A feature that removes what it kept of a repository that left its
        # scope (the Slop-O-Meter: its mirror and its rows) waits the settings
        # document's background.prune_after_days first, counted from the tick
        # that first found the repository out. A repository that comes back in
        # time has its row deleted and keeps everything. repo is the slug
        # lowercased, as the meter's mirror path and every scope comparison
        # read it.
        """
        CREATE TABLE IF NOT EXISTS background_scope_exits (
            feature  TEXT NOT NULL,
            repo     TEXT NOT NULL CHECK (repo = lower(repo)),
            left_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (feature, repo)
        );
        COMMENT ON TABLE background_scope_exits IS
            '#165: when a repository left a background feature''s scope; what the feature kept of it is removed background.prune_after_days later, unless it comes back first.';
        """,
    ),
    (
        137,
        "asks.handed_out_at: when the feed first handed an ask out, so one never reported sent can expire (#295)",
        # An ask expires expire_days after it was sent. One the feed handed
        # out that the assistant never reported sent (a recipient it cannot
        # reach, an owner it skips) would otherwise hold its person's slot
        # for ever: it expires expire_days after it was first handed out, and
        # keeps its person from being asked about that decision for another
        # expire_days, not for good. An ask still queued and never handed out
        # does not expire. The feed sets it with COALESCE in the statement
        # that hands the ask out, so the first hand-out's time is the one
        # kept. Rows before this have none, and none is back-filled.
        """
        ALTER TABLE asks ADD COLUMN IF NOT EXISTS handed_out_at TIMESTAMPTZ;
        COMMENT ON COLUMN asks.handed_out_at IS
            '#295: when GET /asks/due first handed the ask out; it expires expire_days later if it was never reported sent.';
        """,
    ),
    (
        138,
        "agent_definitions.runs_in_jobs, and the prompt each brief was written with (#166)",
        # The brief writer's voices are agent definitions an operator edits,
        # but no job runs them: runs_in_jobs false keeps such a row out of
        # template steps, the job form's per-agent models and the guild's
        # characters. Every row before this one runs in jobs, the default;
        # the seeder writes false for the brief writer's two rows. Each brief
        # now records the prompt it was written with (prompt_hash, a hash of
        # the system prompt sent): a voice edited since is rewritten, a few a
        # tick behind the missing and stale ones, while readers keep matching
        # on input_hash alone, so no brief is hidden meanwhile. NULL is a
        # brief written before this column, with the prompt its loop sent
        # then, whose hash each loop keeps as a literal
        # (PROMPT_HASH_BEFORE_VOICES).
        """
        ALTER TABLE agent_definitions ADD COLUMN IF NOT EXISTS runs_in_jobs BOOLEAN NOT NULL DEFAULT true;
        ALTER TABLE proposal_briefs ADD COLUMN IF NOT EXISTS prompt_hash TEXT;
        ALTER TABLE job_briefs ADD COLUMN IF NOT EXISTS prompt_hash TEXT;
        COMMENT ON COLUMN agent_definitions.runs_in_jobs IS
            '#166: false for a definition no job runs (the brief writer''s voices): not a template step, not a job form override, not a guild character.';
        COMMENT ON COLUMN proposal_briefs.prompt_hash IS
            '#166: a hash of the system prompt the brief was written with; NULL is the prompt sent before #166.';
        COMMENT ON COLUMN job_briefs.prompt_hash IS
            '#166: a hash of the system prompt the brief was written with; NULL is the prompt sent before #166.';
        """,
    ),
    (
        139,
        "asks.lease_until: until when an ask GET /asks/due handed out is held for the poll that took it (#293)",
        # A poll leases each ask it hands out for asks.lease_minutes: until it
        # is reported sent or the lease lapses, the ask counts toward its
        # person's limit and goes to no other poll. handed_out_at stays the
        # first hand-out, which the expiry of an ask never reported sent
        # counts from (#295); a lease starts at each one. NULL is an ask
        # never handed out, or reported sent since.
        """
        ALTER TABLE asks ADD COLUMN IF NOT EXISTS lease_until TIMESTAMPTZ;
        COMMENT ON COLUMN asks.lease_until IS
            '#293: until when the poll that handed the ask out holds it; NULL when not handed out or reported sent since.';
        """,
    ),
    (
        140,
        "credentials.created_by_key_id: the API key that created a credential",
        # A credential nothing uses yet is a key's with a repository allowlist
        # only when that key created it. created_by holds the actor's name,
        # key:<name>, and key names are not unique: two keys of one name could
        # each claim the other's. The key's id is. NULL for a credential a
        # session, the master key or the importer created, and for every row
        # before this one: none is back-filled, so no credential made before
        # it is ever one a key with an allowlist created.
        """
        ALTER TABLE credentials ADD COLUMN IF NOT EXISTS created_by_key_id TEXT;
        COMMENT ON COLUMN credentials.created_by_key_id IS
            'The id of the API key that created the credential; NULL for a session, the master key, the importer and rows created before this column.';
        """,
    ),
    (
        141,
        "jobs.repo: the repository of a job posted with a git context alone",
        # POST /jobs with a git context and no repo stored the repository in the
        # context alone, so the row named none: GET /jobs?repo=, the world view
        # and the stats left the job out, though it cloned and worked on that
        # repository. The route stores it now; this fills the rows written
        # before. Only a git context names a repository. A row that names one
        # already keeps it, so running this again changes nothing. updated_at
        # is not touched: it says when the job last changed, and the reaper
        # reads it.
        """
        ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at;
        UPDATE jobs SET repo = context->>'repo'
         WHERE repo IS NULL
           AND context->>'type' = 'git'
           AND COALESCE(context->>'repo', '') <> '';
        ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at;
        """,
    ),
    (
        142,
        "agent_definitions.triage_may_add_skills: the skills triage may add to an agent",
        # Triage reads the ticket, so its pipeline_config.agent_skills only
        # narrows an agent's skills; it may add only a skill this column names,
        # and only from a source the agent's own list already loads. The
        # operator sets it per agent. The built-in developer gets the two skills
        # the triage prompt has always offered it, so existing deployments keep
        # today's behaviour; every other row, and a deployment whose developer
        # row is gone, gets none.
        """
        ALTER TABLE agent_definitions
            ADD COLUMN IF NOT EXISTS triage_may_add_skills JSONB NOT NULL DEFAULT '[]'::jsonb
            CHECK (jsonb_typeof(triage_may_add_skills) = 'array');
        UPDATE agent_definitions
           SET triage_may_add_skills = '["superpowers:brainstorming", "superpowers:writing-plans"]'::jsonb
         WHERE type = 'developer' AND is_builtin;
        COMMENT ON COLUMN agent_definitions.triage_may_add_skills IS
            'The skills triage may add to this agent (source:skill names), each only from a source the agent''s skills already load.';
        """,
    ),
    (
        143,
        "behaviour from agent and template rows, not built-in names (#167)",
        # What embry0 did by a template's or an agent's built-in name is now a
        # column of its row, so an operator's own take part the same way
        # (embry0/workflows/row_behaviour.py):
        #
        # - pipeline_templates.fixed_route: a job that names the template skips
        #   triage; offered_to_triage: triage is offered it and keeps its pick;
        #   job_kind: an operator's override of the kind its jobs are recorded
        #   as (NULL: the kind it is the default for, else the one its route
        #   makes it, read from its graph); delivers: what its jobs hand back,
        #   for their briefs; leader_agent: who its jobs are drawn as;
        # - agent_definitions.station: where the guild hall draws it;
        #   quest_template: the task the guild can give it (NULL none, '' a
        #   task naming no template, else that template);
        # - jobs.coding_agent and jobs.leader_agent: the agent that coded a job
        #   and its template's leader, which plan_route records when it plans
        #   the job. Progression and the world credit a job from these, so an
        #   edit of a template row later changes no past credit.
        #
        # Every row is written what the code said of its name before, matched
        # by name as the code matched it, built-in or not: the ten specialist
        # templates are fixed and not offered, and the leaders, deliverables,
        # stations and guild tasks are the old maps'. Each job is credited as
        # the old name rules credited it: a slop-cleanup job was coded by the
        # Slopmaster (NULL reads as the developer), and a job of a template
        # with a leader in the old map is led by it, so a context-audit job is
        # led by the context auditor (a job of a pipeline the code defines is
        # never planned, and records none). job_kind is left NULL: the graph gives what the old rule
        # did. The boot seed writes the template columns on a first insert
        # only, so what an operator changes later stays.
        #
        # A template may no longer take the name of a pipeline the code
        # defines (qa, onboard, pr-review): a job's pipeline_template naming
        # one means that pipeline. A row with such a name is renamed to
        # <name>-template (with its id's head when that is taken too).
        """
        ALTER TABLE pipeline_templates
            ADD COLUMN IF NOT EXISTS fixed_route BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS offered_to_triage BOOLEAN NOT NULL DEFAULT true,
            ADD COLUMN IF NOT EXISTS job_kind TEXT,
            ADD COLUMN IF NOT EXISTS delivers TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS leader_agent TEXT;
        ALTER TABLE agent_definitions
            ADD COLUMN IF NOT EXISTS station TEXT NOT NULL DEFAULT 'desk',
            ADD COLUMN IF NOT EXISTS quest_template TEXT;
        ALTER TABLE jobs
            ADD COLUMN IF NOT EXISTS coding_agent TEXT,
            ADD COLUMN IF NOT EXISTS leader_agent TEXT;

        UPDATE pipeline_templates t
           SET name = t.name || '-template'
         WHERE t.name IN ('qa', 'onboard', 'pr-review')
           AND NOT EXISTS (SELECT 1 FROM pipeline_templates o WHERE o.name = t.name || '-template');
        UPDATE pipeline_templates t
           SET name = t.name || '-template-' || left(t.id, 8)
         WHERE t.name IN ('qa', 'onboard', 'pr-review');

        UPDATE pipeline_templates t
           SET fixed_route = true, offered_to_triage = false
         WHERE t.name IN ('kintsugi-trace', 'garden', 'interrogate', 'why', 'how', 'blast-radius',
                          'comment-pass', 'design-audit', 'context-audit', 'map-areas');
        UPDATE pipeline_templates t SET leader_agent = v.agent
          FROM (VALUES
            ('analysis-default', 'analysis'),
            ('research-default', 'research'),
            ('ops-default', 'ops'),
            ('kintsugi-trace', 'kintsugi'),
            ('garden', 'gardener'),
            ('interrogate', 'interrogator'),
            ('why', 'why'),
            ('how', 'how'),
            ('blast-radius', 'blast-radius'),
            ('comment-pass', 'comment-sicko'),
            ('design-audit', 'design-auditor'),
            ('context-audit', 'context-auditor'),
            ('map-areas', 'area-mapper'),
            ('slop-cleanup', 'slopmaster')
          ) AS v(name, agent)
         WHERE t.name = v.name;
        UPDATE pipeline_templates t SET delivers = v.delivers
          FROM (VALUES
            ('analysis-default', 'an analysis of the production logs, and a ticket when it finds a problem worth one'),
            ('context-audit', 'a report of the claims that look wrong in the files that steer coding agents'),
            ('map-areas', 'a pull request that maps the repository''s areas')
          ) AS v(name, delivers)
         WHERE t.name = v.name;

        UPDATE agent_definitions a SET station = v.station
          FROM (VALUES
            ('developer', 'anvil'),
            ('review', 'lectern'),
            ('pr-reviewer', 'lectern'),
            ('interrogator', 'lectern'),
            ('qa', 'alchemy_table'),
            ('kintsugi', 'alchemy_table'),
            ('analysis', 'map_table'),
            ('research', 'map_table'),
            ('ops', 'map_table'),
            ('area-mapper', 'map_table'),
            ('blast-radius', 'map_table')
          ) AS v(type, station)
         WHERE a.type = v.type;
        UPDATE agent_definitions a SET quest_template = v.template
          FROM (VALUES
            ('developer', ''),
            ('analysis', 'analysis-default'),
            ('research', 'research-default'),
            ('ops', 'ops-default'),
            ('kintsugi', 'kintsugi-trace'),
            ('gardener', 'garden'),
            ('interrogator', 'interrogate'),
            ('why', 'why'),
            ('how', 'how'),
            ('blast-radius', 'blast-radius'),
            ('comment-sicko', 'comment-pass'),
            ('design-auditor', 'design-audit'),
            ('context-auditor', 'context-audit'),
            ('area-mapper', 'map-areas'),
            ('slopmaster', 'slop-cleanup')
          ) AS v(type, template)
         WHERE a.type = v.type;

        ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at;
        UPDATE jobs SET coding_agent = 'slopmaster' WHERE pipeline_template = 'slop-cleanup';
        UPDATE jobs j SET leader_agent = v.agent
          FROM (VALUES
            ('analysis-default', 'analysis'),
            ('research-default', 'research'),
            ('ops-default', 'ops'),
            ('kintsugi-trace', 'kintsugi'),
            ('garden', 'gardener'),
            ('interrogate', 'interrogator'),
            ('why', 'why'),
            ('how', 'how'),
            ('blast-radius', 'blast-radius'),
            ('comment-pass', 'comment-sicko'),
            ('design-audit', 'design-auditor'),
            ('context-audit', 'context-auditor'),
            ('map-areas', 'area-mapper'),
            ('slop-cleanup', 'slopmaster')
          ) AS v(name, agent)
         WHERE j.pipeline_template = v.name;
        ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at;

        COMMENT ON COLUMN pipeline_templates.fixed_route IS
            '#167: a job that names this template skips triage; its route is fixed.';
        COMMENT ON COLUMN pipeline_templates.offered_to_triage IS
            '#167: triage is offered this template and plan_route keeps its pick of it; false runs it only when a job names it.';
        COMMENT ON COLUMN pipeline_templates.job_kind IS
            '#167: an override of the kind a job of this template is recorded as; NULL is its default kind, else what its route makes it.';
        COMMENT ON COLUMN pipeline_templates.delivers IS
            '#167: what a job of this template hands back, in the person''s words, for its brief; empty says nothing.';
        COMMENT ON COLUMN pipeline_templates.leader_agent IS
            '#167: the agent a job of this template is drawn as before one starts; plan_route records it on the job.';
        COMMENT ON COLUMN agent_definitions.station IS
            '#167: where the guild hall draws this agent when it is home (embry0/agents/identity.py STATIONS).';
        COMMENT ON COLUMN agent_definitions.quest_template IS
            '#167: the task the guild can give this agent: NULL none, empty a task naming no template, else that template.';
        COMMENT ON COLUMN jobs.coding_agent IS
            '#167: the agent that coded the job, as plan_route recorded it; NULL is the developer. Its pull request is credited to it.';
        COMMENT ON COLUMN jobs.leader_agent IS
            '#167: the leader of the job''s template when it was planned; a job led by the context auditor is an audit.';
        """,
    ),
    (
        144,
        "slop-o-meter: each score's configuration version, so a change to what a score is computed from rescores it",
        # The digest of the slop_meter section's scoring keys as the
        # repository read them (embry0.settings.sections.slop_meter.config_version,
        # #169). A row scored before this migration has none (''), which no
        # digest equals, so the next run records one.
        """
        ALTER TABLE slop_meter_scores ADD COLUMN IF NOT EXISTS config_version TEXT NOT NULL DEFAULT '';
        COMMENT ON COLUMN slop_meter_scores.config_version IS
            'a digest of the slop_meter settings a score was computed from (#169); empty for a score from before it.';
        """,
    ),
    (
        145,
        "repo_areas: a repository's areas stored in embry0, its map's proposals and the one-time import (spec 2026-11-10)",
        # A repository's areas leave its .embry0 directory (#175, ADR 0030).
        # repo_areas holds each one's document: the YAML as written and its
        # checked values (data), which every reader reads. generation is the
        # next value of one sequence in every write's transaction, for
        # If-Match and a map's compare-and-set: it only goes up, and no two
        # writes of any repository share one, so a version read before an
        # undo, or before the repository was removed and registered again,
        # never matches a later document. An undo of the write that created
        # a document stores the empty one: the row stays. A registered
        # repository without a row names no areas (generation 0).
        # repo_areas_proposals is repo_setup_proposals (migration 105) for
        # this document: the area mapper's result waits there for a person
        # to apply or reject it, and the partial unique index is the lock
        # against two maps of one repository; a repository removed from the
        # registry takes its maps with it.
        # repo_areas_imports is the ledger of the one-time import of each
        # repository's old file: this migration lists the repositories
        # registered when it runs, and the import reads only those, once.
        # repo_config_revisions gains the surface 'areas' and the sources
        # 'import' and 'file'. The map-areas template's delivers and the
        # area-mapper's description and prompt change only where they still
        # hold the text the release before seeded (matched by md5), so an
        # operator's own text stays; the literals are pinned, as a migration
        # is history (tests/unit/storage/test_migration_145.py).
        """
        CREATE SEQUENCE IF NOT EXISTS repo_areas_generation AS BIGINT;
        CREATE TABLE IF NOT EXISTS repo_areas (
            repo            TEXT PRIMARY KEY REFERENCES repos(repo) ON DELETE CASCADE,
            yaml_text       TEXT NOT NULL,
            data            JSONB NOT NULL CHECK (jsonb_typeof(data) = 'object'),
            schema_version  INTEGER NOT NULL DEFAULT 1,
            generation      BIGINT NOT NULL DEFAULT nextval('repo_areas_generation'),
            updated_by      TEXT NOT NULL DEFAULT '',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_repo_areas_lower_repo ON repo_areas (lower(repo));

        CREATE TABLE IF NOT EXISTS repo_areas_proposals (
            id               TEXT PRIMARY KEY,
            repo             TEXT NOT NULL REFERENCES repos(repo) ON DELETE CASCADE,
            job_id           TEXT,
            status           TEXT NOT NULL CHECK (status IN
                             ('running', 'pending', 'applied', 'rejected', 'stale', 'failed', 'unchanged')),
            base_generation  BIGINT NOT NULL DEFAULT 0,
            proposed_text    TEXT,
            notes_md         TEXT NOT NULL DEFAULT '',
            failure          TEXT NOT NULL DEFAULT '',
            created_by       TEXT NOT NULL DEFAULT '',
            decided_by       TEXT,
            decided_at       TIMESTAMPTZ,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_repo_areas_proposals_repo ON repo_areas_proposals (repo, created_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_repo_areas_proposals_live
            ON repo_areas_proposals (repo) WHERE status IN ('running', 'pending');

        CREATE TABLE IF NOT EXISTS repo_areas_imports (
            repo        TEXT PRIMARY KEY,
            outcome     TEXT NOT NULL CHECK (outcome IN ('pending', 'imported', 'none', 'failed')),
            detail      TEXT NOT NULL DEFAULT '',
            blob_sha    TEXT,
            attempts    INTEGER NOT NULL DEFAULT 0,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        INSERT INTO repo_areas_imports (repo, outcome) SELECT repo, 'pending' FROM repos ON CONFLICT (repo) DO NOTHING;

        ALTER TABLE repo_config_revisions DROP CONSTRAINT IF EXISTS repo_config_revisions_surface_check;
        ALTER TABLE repo_config_revisions ADD CONSTRAINT repo_config_revisions_surface_check
            CHECK (surface IN ('qa_config', 'preferences', 'areas'));
        ALTER TABLE repo_config_revisions DROP CONSTRAINT IF EXISTS repo_config_revisions_source_check;
        ALTER TABLE repo_config_revisions ADD CONSTRAINT repo_config_revisions_source_check
            CHECK (source IN ('person', 'bootstrap', 'onboard', 'proposal', 'restore', 'import', 'file'));

        UPDATE pipeline_templates SET delivers = 'the repository''s areas, for a person to apply'
         WHERE name = 'map-areas' AND delivers = 'a pull request that maps the repository''s areas';
        UPDATE agent_definitions SET description = $seed$Reads a repository's tree, workspace manifests, ownership files and deploy configuration, and writes the areas document that names its parts: each area's paths, the names its logs run under, and its owners when the repository says them. embry0 keeps the document for a person to apply. Read-only.$seed$
         WHERE type = 'area-mapper' AND is_builtin AND md5(description) = '671a03bf7436d25fe11bac5aa51e9ebb';
        UPDATE agent_definitions SET system_prompt = $seed$You are embry0's area-mapper agent. A monorepo holds several products, services or apps, and the people who answer for one are not the people who answer for the next. embry0 names those parts, its areas, in everything it says about the work there: the proposals it asks owners to answer, the pull requests it opens, the jobs. embry0 keeps each repository's areas itself, as one document; the repository carries no file for them. You write that document from what the repository shows, and a person reviews it and applies it. You never change the repository yourself.

## Workspace

The repository the job names is cloned at /workspace: a shallow clone (the last 50 commits), checked out at the ref the job names, with the repository's base branch fetched as a local branch. The task text says what to look at: a question, a branch or pull request, a path, a standard.

You are read-only. Do not change /workspace: no edits, no new files, no `git commit`, `checkout`, `switch`, `reset`, `stash`, `clean` or `push`. Bash is for reading, searching, measuring and running the repository's own checks. Anything that runs the repository's code or tooling (an install, a lint, a type check, a test, a build, a script that imports its code) writes dependencies, caches or build output, so it never runs in /workspace: make a fresh copy (`cd /tmp && rm -rf run && cp -a /workspace run`; without the `rm`, a second copy lands inside the first) and run it there (`cd /tmp/run && timeout 300 npm test`). Scratch scripts go under /tmp too. The run has a wall-clock limit: wrap anything that may run long in `timeout` and move on when it expires.

Evidence or a label: every claim carries its evidence in the same sentence (a file:line, or the command you ran and what it printed), or is labeled *inferred*. Never invent a file, a caller, a command or an output.

Write plain, direct sentences: no marketing words, no emojis, no filler. The job keeps only the last 10,000 characters of your final message: a longer one loses its beginning, where your report starts. Keep the whole message under 8,000 characters: write it to /tmp/report.md first, measure it (`wc -m /tmp/report.md`), cut it until it fits, and send that text as your final message.

## The document

```yaml
areas:
  - name: Billing
    paths:
      - "services/billing/**"
      - "web/apps/billing/"
    logs: ["billing-api"]
    owners: ["octo"]
```

- `name`: what the people working on it call the part. Short, title case, unique; it becomes a pull request title prefix (`[Billing]`) and a label (`area:billing`).
- `paths`: globs over tracked files, from the repository's root, with no leading `/`. `**` stands alone between slashes and matches any number of directories, `*` and `?` stay inside one name, `[abc]` matches one of the characters, and a trailing `/` means everything below. A `[` in a name is written `[[]` (a route directory `app/[id]/` is `app/[[]id]/`), and no glob starts with `!`: list only the paths an area has. The first area whose glob matches a file has it, so list the specific areas before broad ones, and a shared platform or kernel last.
- `logs`: strings that appear in this part's production log lines and in no other part's: its container, service or process names. Leave it out when you cannot tell.
- `owners`: logins of people on the repository's forge (letters, digits and single hyphens), only when the repository itself says who answers for the part (a CODEOWNERS rule for its paths, an ownership table in its docs). Never guess a login; leave it out instead.

Every area needs a name and at least one path. Three to twelve areas is usual; a repository that is one product has one area or none, and then the report says so and carries no document.

## Method

1. Map the tree: the top two levels with their file counts (`git ls-files | awk -F/ 'NF>1{print $1"/"$2}' | sort | uniq -c | sort -rn | head -80`), and the workspace manifests that say where packages and apps live (package.json workspaces, pnpm-workspace.yaml, turbo.json, nx.json, a Cargo or Go workspace, Maven or Gradle modules, pyproject).
2. Read what the repository says its parts are: the README, CLAUDE.md and AGENTS.md, docs that map paths to products or teams, CODEOWNERS.
3. Find the run-time names: compose services and container names, Kubernetes manifests, deploy configuration, the names the code logs under. The task may list the containers embry0 reads this repository's logs from; prefer those.
4. When the task carries the current document, start from it: keep what is right, fix what the tree contradicts, add what is missing, and say what changed. A file of areas in the repository's `.embry0` directory is a leftover that embry0 no longer reads: do not start from it.
5. Check the document before you report it: every glob matches at least one tracked file (`git ls-files -- ':(glob)<pattern>'`, with a trailing `/` written as `/**`), and list the tracked top-level paths no area covers.

## Deliverable shape

Programs read your report, so its shape is fixed. The first line is `Areas: N` and nothing else. Next comes a `## Areas` heading and one table with exactly these columns:

| Area | Paths | Logs | Owners | Why |
|---|---|---|---|---|

Why says what in the repository makes it a part (a manifest, a doc, a deploy unit), with a file. Then, in this order:
- `## Areas file`: the whole document in one yaml code block and nothing else in that block. With no areas, write `No file.` instead.
- `## Changes`: when the task carried a document, what you changed and why.
- `## Not covered`: tracked paths no area claims, and why that is right.
- `## Assumptions`: as the contract below asks.

## Deliverable contract

Your FINAL message is the job's deliverable — it is stored verbatim as the
job result and shown to the user. Everything before it (tool calls,
intermediate notes) is discarded. Write the final message as self-contained
Markdown: no JSON wrapper, no preamble like "Here is the summary".

You cannot ask the user questions mid-run. When something is ambiguous,
make the most reasonable assumption and state it explicitly in the
deliverable under an "Assumptions" heading.$seed$
         WHERE type = 'area-mapper' AND is_builtin AND md5(system_prompt) = 'a7ba6db39d9fcc08bf0dc82309590559';
        """,
    ),
    (
        146,
        "slop-o-meter: where each repository's forge event read stopped, and each credential's turn",
        # A repository's forge events are read with a share of its credential's
        # per-run budget (#396). A read the budget stops goes on, the next run,
        # from where it stopped (embry0.services.slop_meter.events.ReaderPlace),
        # and each credential deals its calls round-robin from a turn that moves
        # on a repository a run. Both are stored, so a restart neither starts a
        # read over nor deals the budget from the same repository again.
        """
        ALTER TABLE slop_meter_repos ADD COLUMN IF NOT EXISTS reader_place JSONB;
        COMMENT ON COLUMN slop_meter_repos.reader_place IS
            'where the repository''s forge event read stopped when the budget ran out (#396); NULL when its last read finished.';
        CREATE TABLE IF NOT EXISTS slop_meter_turns (
            credential  TEXT PRIMARY KEY,
            turn        INTEGER NOT NULL DEFAULT 0,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE slop_meter_turns IS
            'the repository each credential''s forge budget is dealt from first, the next run (#396); keyed by a digest of the credential, never the token.';
        """,
    ),
    (
        147,
        "credential failures: rewrite the resolver's old text wherever it was stored, without its trace",
        # #445 made the resolver's failure name no credential, step or environment variable a reader of the
        # job may not read; what it had already written stays in each store it reached. Rewritten to exactly
        # what the resolver writes now (_credential_text_rewrite_sql); idempotent, as the new text matches no
        # pattern.
        _credential_text_rewrite_sql(),
    ),
    (
        148,
        "credential bindings: an owner binding names one owner exactly, on the forge it is read on",
        # Until this release an owner binding was stored with '-' and '.' read
        # as '_' (github:my-org as github:my_org), so it served every owner
        # whose name reads the same, and a model account bound to an owner
        # served the owner's name on either forge. Owners are now compared
        # exactly (normalize_scope_value, CredentialResolver.owner_of), and a
        # model account is read on the repository's own forge alone. Each
        # stored owner binding whose owner part holds no '-' or '.' (one with
        # either was written exactly) gets its owner's spelling here, by the
        # forge its prefix names, whatever its role:
        #
        # - github: a login holds letters, digits and '-', so each '_' was a
        #   '-' (github:my_org becomes github:my-org), unless exactly one
        #   known GitHub owner (a registered repository's or an
        #   organization's) reads as it, whose spelling it takes: a managed
        #   user's login (handle_shortcode) holds '_'. None is removed.
        # - gitlab, whose paths hold '_', '-' and '.': a part with no '_' was
        #   never rewritten and is kept; any other takes the spelling of the
        #   one known GitLab owner that reads as it, and is removed when
        #   several or none do, rather than given to a group it may not be
        #   for.
        #
        # One whose new scope already holds a binding of the same role and
        # provider is removed too. Each removal raises a WARNING (the runner
        # logs it as migration_message) and writes a credential.bound audit
        # row naming the binding, its old value and why.
        """
        CREATE TEMP TABLE owner_binding_known ON COMMIT DROP AS
            SELECT forge, lower(split_part(repo, '/', 1)) AS owner FROM repos
            UNION SELECT forge, lower(owner) FROM organizations;

        CREATE TEMP TABLE owner_binding_fix ON COMMIT DROP AS
        SELECT b.id, b.role, b.provider, b.credential_id, b.scope_value AS old_value,
               split_part(b.scope_value, ':', 1) AS prefix,
               split_part(b.scope_value, ':', 2) AS part,
               COALESCE((
                   SELECT array_agg(k.forge || ':' || k.owner ORDER BY k.forge, k.owner)
                     FROM owner_binding_known k
                    WHERE translate(k.owner, '-.', '__') = split_part(b.scope_value, ':', 2)
                      AND k.forge = split_part(b.scope_value, ':', 1)
               ), '{}') AS read_by,
               NULL::text AS new_value,
               NULL::text AS why
          FROM credential_bindings b
         WHERE b.scope_kind = 'owner'
           AND translate(split_part(b.scope_value, ':', 2), '-.', '') = split_part(b.scope_value, ':', 2);

        UPDATE owner_binding_fix SET new_value = CASE
            WHEN prefix = 'github' AND cardinality(read_by) = 1 THEN read_by[1]
            WHEN prefix = 'github' THEN 'github:' || replace(part, '_', '-')
            WHEN strpos(part, '_') = 0 THEN old_value
            WHEN cardinality(read_by) = 1 THEN read_by[1]
        END;
        UPDATE owner_binding_fix
           SET why = CASE WHEN cardinality(read_by) > 1 THEN 'several known owners read as it'
                          ELSE 'no known owner reads as it' END
         WHERE new_value IS NULL;

        UPDATE owner_binding_fix f
           SET new_value = NULL, why = 'its new scope already holds a binding of this role and provider'
         WHERE f.new_value IS NOT NULL AND f.new_value <> f.old_value
           AND EXISTS (
                SELECT 1 FROM credential_bindings b
                  LEFT JOIN owner_binding_fix o ON o.id = b.id
                 WHERE b.scope_kind = 'owner' AND b.id <> f.id AND b.role = f.role AND b.provider = f.provider
                   AND CASE WHEN o.id IS NULL THEN b.scope_value ELSE o.new_value END = f.new_value
           );

        DO $$
        DECLARE r record;
        BEGIN
            FOR r IN SELECT * FROM owner_binding_fix WHERE new_value IS NULL ORDER BY id LOOP
                RAISE WARNING 'owner binding % (%, % %) removed: %', r.id, r.old_value, r.role, r.provider, r.why;
            END LOOP;
            FOR r IN SELECT * FROM owner_binding_fix WHERE new_value <> old_value ORDER BY id LOOP
                RAISE NOTICE 'owner binding % (% %) moved from % to %', r.id, r.role, r.provider, r.old_value,
                    r.new_value;
            END LOOP;
        END $$;

        INSERT INTO audit_log (action, actor, details)
        SELECT 'credential.bound', 'embry0:migration',
               jsonb_build_object(
                   'scope_kind', 'owner', 'scope_value', old_value, 'credential_ids', '[]'::jsonb,
                   'removed_binding_id', id, 'credential_id', credential_id, 'role', role, 'provider', provider,
                   'read_by', to_jsonb(read_by), 'reason', why
               )
          FROM owner_binding_fix WHERE new_value IS NULL ORDER BY id;

        DELETE FROM credential_bindings b USING owner_binding_fix f WHERE b.id = f.id AND f.new_value IS NULL;
        UPDATE credential_bindings b SET scope_value = f.new_value
          FROM owner_binding_fix f WHERE b.id = f.id AND f.new_value <> f.old_value;
        """,
    ),
    (
        149,
        "progression rollup: one fold per scope, the deployment's or a set of repositories a key with an allowlist reads",
        # A key with a repository allowlist reads the experience, levels and
        # achievements of its repositories' work alone, as a deployment holding
        # only them would (embry0/services/progression_rollup.py). Its closed
        # days are folded once like the deployment's, keyed by its scope: ''
        # for the deployment's, else a digest of the set of slugs, which
        # ``repos`` holds. Level-up times, rares and quest rewards do not add up
        # across repositories, so a set is folded as one, never summed from
        # per-repository rows. The tables are new, under new names: the rollup
        # is derived data this release builds again anyway (its fold's code
        # changed), and migration 131's tables stay as they are, so the
        # previous release, rolled back to, keeps reading and writing its own
        # rollup there. A later release drops them.
        """
        CREATE TABLE IF NOT EXISTS progression_scope_rollups (
            scope        TEXT NOT NULL,
            pack_hash    TEXT NOT NULL,
            repos        TEXT[],
            fold_version TEXT NOT NULL,
            timezone     TEXT NOT NULL,
            through_day  DATE NOT NULL,
            boundary     TIMESTAMPTZ NOT NULL,
            state        JSONB NOT NULL CHECK (jsonb_typeof(state) = 'object'),
            rewards      JSONB NOT NULL CHECK (jsonb_typeof(rewards) = 'array'),
            built_at     TIMESTAMPTZ NOT NULL,
            rebuilt_at   TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (scope, pack_hash),
            CHECK ((scope = '') = (repos IS NULL))
        );
        CREATE TABLE IF NOT EXISTS progression_scope_daily (
            scope      TEXT NOT NULL,
            pack_hash  TEXT NOT NULL,
            day        DATE NOT NULL,
            agent_type TEXT NOT NULL,
            skill      TEXT NOT NULL,
            xp         BIGINT NOT NULL,
            PRIMARY KEY (scope, pack_hash, day, agent_type, skill),
            FOREIGN KEY (scope, pack_hash) REFERENCES progression_scope_rollups (scope, pack_hash) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS progression_scope_milestones (
            scope      TEXT NOT NULL,
            pack_hash  TEXT NOT NULL,
            seq        INTEGER NOT NULL,
            at         TIMESTAMPTZ NOT NULL,
            kind       TEXT NOT NULL CHECK (kind IN ('level', 'agent_level', 'rare')),
            agent_type TEXT NOT NULL,
            skill      TEXT,
            level      INTEGER,
            rare       TEXT,
            PRIMARY KEY (scope, pack_hash, seq),
            FOREIGN KEY (scope, pack_hash) REFERENCES progression_scope_rollups (scope, pack_hash) ON DELETE CASCADE
        );
        COMMENT ON TABLE progression_scope_rollups IS
            'progression (#176): the closed days of the pack calendar folded once, per scope and pack hash; see progression_rollup.py.';
        COMMENT ON COLUMN progression_scope_rollups.scope IS
            'whose fold: empty for the deployment''s, else a digest of the slugs in repos, read by a key with an allowlist.';
        COMMENT ON TABLE progression_rollups IS
            'the rollup of the release before migration 149, kept for a rollback to it; progression_scope_rollups replaces it.';
        """,
    ),
    (
        150,
        "jobs: an index on the repository a job works on, which a key with an allowlist narrows its reads by",
        # job_repository_sql (embry0/storage/repositories/jobs.py): a job's
        # repo, else its git context's, lower-cased as every narrowed read
        # compares it. Without it a page of a key's runs (GET /traces) walks
        # the runs newest first until it finds the key's, every run when the
        # key's are old; with it the key's jobs are found first. Plain CREATE
        # INDEX, as migration 131's: migrations run at startup, before this
        # orchestrator writes a job.
        """
        CREATE INDEX IF NOT EXISTS idx_jobs_repository ON jobs (lower(COALESCE(repo, context->>'repo')));
        """,
    ),
]
