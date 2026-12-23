"""Database migrations 151–183."""

from __future__ import annotations

MIGRATIONS_151_183: list[tuple[int, str, str]] = [
    (
        151,
        "credential bindings: a pin only on a model account's binding at repo or owner scope, as the API writes one",
        # The API and CredentialsRepository.replace_bindings accept a pin only
        # on an LLM binding at repo or owner scope (pin_allowed); the table
        # held no such rule, and the resolver relies on it: a registry error
        # at a step that holds no pin goes on to the environment. A binding
        # stored pinned anywhere else loses its pin here and serves as such a
        # binding is written now, skipped when its credential cannot be used.
        # Each raises a WARNING naming it, then one gives the count (the
        # runner logs them as migration_message). The CHECK keeps the table to
        # pin_allowed's rule.
        """
        DO $$
        DECLARE r record; n integer := 0;
        BEGIN
            FOR r IN SELECT id, scope_kind, scope_value, role, provider FROM credential_bindings
                      WHERE pinned AND NOT (role = 'llm' AND scope_kind IN ('repo', 'owner')) ORDER BY id LOOP
                RAISE WARNING 'binding % (% %, % %) unpinned: only a model account''s binding at repo or owner '
                    'scope is pinned', r.id, r.scope_kind, r.scope_value, r.role, r.provider;
                n := n + 1;
            END LOOP;
            IF n > 0 THEN
                RAISE WARNING '% pinned binding(s) unpinned', n;
            ELSE
                RAISE NOTICE '0 pinned binding(s) unpinned';
            END IF;
        END $$;

        UPDATE credential_bindings SET pinned = FALSE
         WHERE pinned AND NOT (role = 'llm' AND scope_kind IN ('repo', 'owner'));

        ALTER TABLE credential_bindings DROP CONSTRAINT IF EXISTS credential_bindings_pinned_check;
        ALTER TABLE credential_bindings ADD CONSTRAINT credential_bindings_pinned_check
            CHECK (NOT pinned OR (role = 'llm' AND scope_kind IN ('repo', 'owner')));
        """,
    ),
    (
        152,
        "provider_catalogue: the deployment's overlay of the shipped provider catalogue, with its revisions (ADR 0031)",
        # One row, the deployment's. yaml_text is the overlay as written,
        # comments kept; data is its values; the shipped seed
        # (embry0/agents/providers.yaml) is merged with it field by field. An
        # empty overlay is the seed. generation counts writes, for If-Match
        # and for every process to see a write. imported is the one-time
        # environment import's ledger. shipped is, of each model the overlay
        # names, its shipped entry as the writes saw it, so a release that
        # drops the model still knows what it was. Its changes are config_revisions rows
        # with surface 'provider_catalogue'. The row is inserted here, so a
        # reader never meets a missing one; the application writes its
        # content, since SQL cannot validate it.
        """
        CREATE TABLE IF NOT EXISTS provider_catalogue (
            scope       TEXT PRIMARY KEY CHECK (scope = 'deployment'),
            yaml_text   TEXT NOT NULL DEFAULT '',
            data        JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(data) = 'object'),
            generation  BIGINT NOT NULL DEFAULT 1,
            imported    TEXT[] NOT NULL DEFAULT '{}',
            updated_by  TEXT NOT NULL DEFAULT '',
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            shipped     JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(shipped) = 'object')
        );
        INSERT INTO provider_catalogue (scope) VALUES ('deployment') ON CONFLICT (scope) DO NOTHING;
        COMMENT ON TABLE provider_catalogue IS
            'ADR 0031: the deployment overlay of the shipped provider catalogue; data = the validated values of yaml_text.';

        ALTER TABLE config_revisions DROP CONSTRAINT IF EXISTS config_revisions_surface_check;
        ALTER TABLE config_revisions ADD CONSTRAINT config_revisions_surface_check
            CHECK (surface IN ('settings', 'provider_catalogue'));
        """,
    ),
    (
        153,
        "knowledge maps: each stored graph serves its groups, and each part its group, under their new names (#180)",
        # embry0.map/1 calls the scanner's rings of parts groups now, and a
        # part names its ring as group; areas and area, their old names, are
        # read as the same. Every stored graph was written by parse_map as
        # compact JSON, its strings escaped, its keys in one order: before
        # "nodes" only keys of its own, its "areas" list last, between
        # "areas": and the first ,"nodes":; each part's dict opens right
        # after the list's [ or the }, closing the part before it, as
        # {"id":…,"kind":…,"area":…,"label":, its ring null or a string
        # (so in every release that stored maps). Only a part's age
        # and use hold keys a scanner chose, in a flat dict that opens after
        # a colon, and no string holds a quote unescaped: so neither can
        # pass for either. A copy goes in beside each under the new name,
        # by text alone: a stored graph may be text JSONB refuses (NaN, a
        # NUL, a lone surrogate), which the viewer's JSON reader reads. A
        # part that names its group already, a graph whose own keys hold
        # groups already or no areas, is left as it is, so running it again
        # changes nothing. Uploads after this one write both.
        r"""
        UPDATE knowledge_maps
           SET graph = regexp_replace(
                   graph,
                   '(\[|\},)\{"id":("(?:[^"\\]|\\.)*"),"kind":("(?:[^"\\]|\\.)*"),"area":(null|"(?:[^"\\]|\\.)*"),"label":',
                   '\1{"id":\2,"kind":\3,"group":\4,"area":\4,"label":', 'g')
         WHERE position(',"area":' IN graph) > 0;

        UPDATE knowledge_maps
           SET graph = substr(graph, 1, position(',"nodes":' IN graph) - 1)
                    || ',"groups":'
                    || substr(graph, position('"areas":' IN graph) + 8,
                              position(',"nodes":' IN graph) - position('"areas":' IN graph) - 8)
                    || substr(graph, position(',"nodes":' IN graph))
         WHERE position('"areas":' IN substr(graph, 1, position(',"nodes":' IN graph))) > 0
           AND position('"groups":' IN substr(graph, 1, position(',"nodes":' IN graph))) = 0;
        """,
    ),
    (
        154,
        "people and their identities, one person backfilled for each user (#179)",
        # spec 2026-11-23 (people and agent questions), section 3. A person is
        # who embry0 asks and names as an owner, whether or not they sign in;
        # an identity is a login on a forge or a handle in a chat, one
        # person's on its kind whatever its case. Each user who signed in
        # before this release becomes one person, linked to them, with their
        # name, email and disabled flag, and their github_login as a github
        # identity; each is audited as person.created. Nothing reads these
        # tables yet: users.github_login stays what owners are matched by,
        # kept in step with a linked person's github identity for a release.
        #
        # Only what the repository reads back is stored. A name is cleaned of
        # every character the name check refuses (control, format, private
        # use, a line or paragraph separator), trimmed of Unicode blanks and
        # cut at 200, else the email names the person. A login that is not a
        # GitHub login (forge_logins.GITHUB_LOGIN_RE, as alphanumeric runs
        # joined by single hyphens, at most 39) becomes no identity: it stays
        # on the user, matching what it matched before, which no owner can be,
        # is listed in the person's audit row (left_off) and counted in a
        # warning. An email or a login that only blanks or case set apart from
        # another user's, which the old indexes allowed, goes to the user
        # whose stored value is trimmed already, then the enabled one, then the
        # oldest; the others' are left off, never failing the migration.
        r"""
        CREATE TABLE IF NOT EXISTS people (
            id         TEXT PRIMARY KEY,
            name       TEXT NOT NULL CHECK (name <> ''),
            email      TEXT CHECK (email IS NULL OR email <> ''),
            user_id    TEXT REFERENCES users (id) ON DELETE SET NULL,
            timezone   TEXT,
            hours      TEXT,
            weekdays   TEXT,
            disabled   BOOLEAN NOT NULL DEFAULT FALSE,
            created_by TEXT NOT NULL DEFAULT 'system',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_people_email_lower ON people (LOWER(email)) WHERE email IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_people_user ON people (user_id) WHERE user_id IS NOT NULL;
        COMMENT ON TABLE people IS
            'spec 2026-11-23: a person embry0 asks or names as an owner; user_id links their sign-in, when they have one.';

        CREATE TABLE IF NOT EXISTS person_identities (
            person_id  TEXT NOT NULL REFERENCES people (id) ON DELETE CASCADE,
            kind       TEXT NOT NULL
                       CHECK (kind IN ('github', 'gitlab', 'telegram', 'slack', 'teams', 'discord')),
            value      TEXT NOT NULL CHECK (value <> ''),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_person_identities_kind_value ON person_identities (kind, LOWER(value));
        CREATE INDEX IF NOT EXISTS idx_person_identities_person ON person_identities (person_id, created_at);
        COMMENT ON TABLE person_identities IS
            'spec 2026-11-23: who a person is on a forge (github, gitlab) or in a chat; one person per kind and value, any case.';

        WITH users_now AS (
            SELECT u.id, u.disabled, u.created_at,
                   btrim(u.email) AS email, u.email = btrim(u.email) AS email_trimmed,
                   btrim(COALESCE(u.github_login, '')) AS login,
                   COALESCE(u.github_login, '') = btrim(COALESCE(u.github_login, '')) AS login_trimmed,
                   regexp_replace(
                       left(regexp_replace(regexp_replace(u.name, '[\u0001-\u001f\u007f-\u009f\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u180e\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd]+', ' ', 'g'), '^[ \u0085\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+|[ \u0085\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+$', '', 'g'), 200),
                       '[ \u0085\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+$', '', 'g'
                   ) AS name
              FROM users u
             WHERE NOT EXISTS (SELECT 1 FROM people p WHERE p.user_id = u.id)
        ), ranked AS (
            SELECT n.*,
                   row_number() OVER (
                       PARTITION BY LOWER(n.email) ORDER BY n.email_trimmed DESC, n.disabled, n.created_at, n.id
                   ) AS email_rank,
                   row_number() OVER (
                       PARTITION BY LOWER(n.login) ORDER BY n.login_trimmed DESC, n.disabled, n.created_at, n.id
                   ) AS login_rank,
                   n.login ~ '^[A-Za-z0-9]+(-[A-Za-z0-9]+)*$' AND char_length(n.login) <= 39 AS login_ok
              FROM users_now n
        ), made AS (
            INSERT INTO people (id, name, email, user_id, disabled, created_by)
            SELECT 'per-' || substr(replace(gen_random_uuid()::text, '-', ''), 1, 12),
                   COALESCE(NULLIF(r.name, ''), NULLIF(r.email, ''), r.id),
                   CASE WHEN r.email_rank = 1 THEN NULLIF(r.email, '') END,
                   r.id, r.disabled, 'embry0:migration'
              FROM ranked r
            RETURNING id, user_id
        ), linked AS (
            INSERT INTO person_identities (person_id, kind, value)
            SELECT made.id, 'github', r.login
              FROM made JOIN ranked r ON r.id = made.user_id
             WHERE r.login <> '' AND r.login_ok AND r.login_rank = 1
            ON CONFLICT DO NOTHING
            RETURNING person_id, value
        )
        INSERT INTO audit_log (action, actor, details)
        SELECT 'person.created', 'embry0:migration',
               jsonb_build_object(
                   'person_id', made.id, 'user_id', made.user_id, 'source', 'users',
                   'identities', COALESCE(
                       (SELECT jsonb_agg(jsonb_build_object('kind', 'github', 'value', l.value))
                          FROM linked l WHERE l.person_id = made.id),
                       '[]'::jsonb
                   ),
                   'left_off', CASE
                       WHEN r.login = '' OR (r.login_ok AND r.login_rank = 1) THEN '[]'::jsonb
                       WHEN NOT r.login_ok THEN jsonb_build_array(jsonb_build_object(
                           'kind', 'github', 'value', r.login, 'reason', 'not a GitHub login'))
                       ELSE jsonb_build_array(jsonb_build_object(
                           'kind', 'github', 'value', r.login,
                           'reason', 'another user''s, set apart only by case or blanks'))
                   END
               )
          FROM made JOIN ranked r ON r.id = made.user_id;

        DO $$
        DECLARE kept INTEGER;
        BEGIN
            SELECT count(*) INTO kept FROM audit_log
             WHERE action = 'person.created' AND actor = 'embry0:migration'
               AND jsonb_array_length(COALESCE(details -> 'left_off', '[]'::jsonb)) > 0;
            IF kept > 0 THEN
                RAISE WARNING '% user(s) kept a GitHub login their person was not given: see left_off in their person.created audit row', kept;
            END IF;
        END $$;
        """,
    ),
    (
        155,
        "traces.pricing: the provider record's pricing a run was resolved with (ADR 0031)",
        # #173 PR 3: each agent run carries its provider's record, resolved from
        # the deployment's catalogue at the run's start; the trace keeps what it
        # priced the run with: the rates in force then, the cache factors, when
        # they were resolved and what the run is charged from (Anthropic's CLI,
        # or the catalogue's rates). NULL for a run that predates it.
        """
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS pricing JSONB
            CHECK (pricing IS NULL OR jsonb_typeof(pricing) = 'object');
        COMMENT ON COLUMN traces.pricing IS
            '{"provider", "model", "rates": {"in", "out"} | null, "cache": {"read", "write"}, "resolved_at", "charged_from"}: what the run was priced with; NULL before #173 PR 3.';
        """,
    ),
    (
        156,
        "run_meter: each run's tally as the model proxies count it; traces.metering and traces.sandbox_cost_usd",
        # Metering at the proxies (PR 2). The orchestrator reads every metering
        # proxy's tallies every 5 s and keeps each run's latest, per proxy and
        # per proxy process (boot_id): a proxy recreated mid-run starts a new
        # tally, and the earlier one's last read stays here with the calls it
        # had in flight. A run's end writes the proxy's final tally (final).
        # A tally of calls under no declared run is kept too, under its
        # sandbox. The trace records how its cost was reached (metering) and
        # what the sandbox reported (sandbox_cost_usd); cost_usd is the charge.
        """
        CREATE TABLE IF NOT EXISTS run_meter (
            proxy      TEXT NOT NULL CHECK (proxy <> ''),
            boot_id    TEXT NOT NULL CHECK (boot_id <> ''),
            tally_key  TEXT NOT NULL CHECK (tally_key <> ''),
            run_id     TEXT,
            sandbox_id TEXT NOT NULL,
            snapshot   JSONB NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
            final      BOOLEAN NOT NULL DEFAULT FALSE,
            read_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (proxy, boot_id, tally_key)
        );
        CREATE INDEX IF NOT EXISTS idx_run_meter_run ON run_meter (run_id) WHERE run_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_run_meter_read_at ON run_meter (read_at);
        COMMENT ON TABLE run_meter IS
            'A run''s tally of model calls as one metering proxy process counted it (cumulative; the latest read, or the final one at the run''s end). tally_key is the run id, or unattributed:<sandbox>:<started> for calls under no run.';

        ALTER TABLE traces ADD COLUMN IF NOT EXISTS metering JSONB
            CHECK (metering IS NULL OR jsonb_typeof(metering) = 'object');
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS sandbox_cost_usd DOUBLE PRECISION;
        COMMENT ON COLUMN traces.metering IS
            '{"source", "expected", "gap", "proxy_cost_usd", "sandbox_cost_usd", "disagreement", "proxies": {...}}: how the run''s charge was reached from the metering proxies'' tallies; NULL before metering.';
        COMMENT ON COLUMN traces.sandbox_cost_usd IS
            'The cost the sandbox reported for the run, kept beside the charge (cost_usd); NULL before metering.';
        """,
    ),
    (
        157,
        "local_model_leases.server: the local model server each lease holds a slot of (#174)",
        # #174: the cap is per server, a custom credential (services/local_slots.py),
        # and each server's leases are counted under a lock of its own. A lease
        # taken before had no server: it is '' (a server that could not be told)
        # and frees itself by its expiry. The default goes once they are filled,
        # so a lease written without its server is refused.
        """
        ALTER TABLE local_model_leases ADD COLUMN IF NOT EXISTS server TEXT NOT NULL DEFAULT '';
        ALTER TABLE local_model_leases ALTER COLUMN server DROP DEFAULT;
        CREATE INDEX IF NOT EXISTS idx_local_model_leases_server ON local_model_leases (server, expires_at);
        COMMENT ON COLUMN local_model_leases.server IS
            'the server the lease holds a slot of: a custom credential id, env (the environment''s credential), env:LOCAL_LLM_UPSTREAM (every agent run through the local-llm-proxy), or '''' (not told)';
        """,
    ),
    (
        158,
        "credentials.provider: the LLM providers are the provider catalogue's, not a list (#173)",
        # The provider catalogue names the LLM providers (ADR 0031): a provider a
        # release or a deployment adds needs no migration, and the API checks a
        # new credential's provider against the catalogue in force. The table
        # keeps the rest: the other kinds' four providers, and an LLM provider's
        # name by the catalogue's rule for one (catalogue.Name), never one of
        # those four. Every row the old CHECK allowed and the API wrote keeps.
        """
        ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_provider_check;
        ALTER TABLE credentials ADD CONSTRAINT credentials_provider_check CHECK (
            CASE WHEN kind IN ('llm_oauth', 'llm_api_key')
                THEN provider ~ '^[a-z][a-z0-9_-]{0,39}$' AND provider NOT IN ('github', 'gitlab', 'ssh', 'tailscale')
                ELSE provider IN ('github', 'gitlab', 'ssh', 'tailscale')
            END
        );
        """,
    ),
    (
        159,
        "local_model_leases.server: a lease's server is its custom credential's, never one upstream's (ADR 0032)",
        # ADR 0032: every sandbox reaches its own credential's server through the
        # local-llm-proxy, so LOCAL_LLM_UPSTREAM no longer puts every custom run
        # on one server. Migration 157's comment still named that server; a
        # lease taken under it before the deploy frees itself by its expiry.
        """
        COMMENT ON COLUMN local_model_leases.server IS
            'the server the lease holds a slot of: a custom credential id, env (the environment''s credential), or '''' (not told); env:LOCAL_LLM_UPSTREAM only on a lease taken before ADR 0032, which frees itself by its expiry';
        """,
    ),
    (
        160,
        "jobs.account_waited_seconds: what a job has spent parked for accounts, all its waits together (#173)",
        # The settings document's account_wait.max_total_wait_seconds bounds a
        # job's waits for spent accounts together. A wait that ends in a relaunch
        # leaves no checkpoint (a job parked before it started, qa, onboard and
        # pr-review), so the sum is on the row: the account-wait loop adds each
        # wait's time when it takes the job back. A constant default adds the
        # column without rewriting the table; every job so far has waited 0.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS account_waited_seconds INTEGER NOT NULL DEFAULT 0;
        COMMENT ON COLUMN jobs.account_waited_seconds IS
            'seconds the job has spent parked for LLM accounts (account_wait), over every wait, resume and relaunch; added when each wait ends; account_wait.max_total_wait_seconds bounds it';
        """,
    ),
    (
        161,
        "settings_carried: provider_config.local_max_runs leaves for the settings document's local_models.max_runs",
        # #174: how many calls each of the operator's model servers takes at once
        # is the settings document's local_models.max_runs. SQL cannot write the
        # document (its text is the operator's YAML, which only the store patches
        # and checks), so a stored value other than the default (1) waits in
        # settings_carried, and the first start writes it into the document and
        # deletes the row (embry0.settings.carried). The column goes.
        """
        CREATE TABLE IF NOT EXISTS settings_carried (
            key        TEXT PRIMARY KEY CHECK (key ~ '^[a-z_]+[.][a-z_]+$'),
            value      JSONB NOT NULL,
            from_where TEXT NOT NULL,
            carried_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        COMMENT ON TABLE settings_carried IS
            'a setting a migration took out of a retired column, as section.key, which the next start writes into the deployment''s settings document and deletes';
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                 WHERE table_schema = current_schema() AND table_name = 'provider_config'
                   AND column_name = 'local_max_runs'
            ) THEN
                INSERT INTO settings_carried (key, value, from_where)
                SELECT 'local_models.max_runs', to_jsonb(local_max_runs), 'provider_config.local_max_runs'
                  FROM provider_config
                 WHERE id = 'default' AND local_max_runs <> 1
                ON CONFLICT (key) DO NOTHING;
            END IF;
        END
        $$;
        ALTER TABLE provider_config DROP COLUMN IF EXISTS local_max_runs;
        """,
    ),
    (
        162,
        "users.github_login retired: owners, asks and deciders read the people's identities alone (#179)",
        # Owners resolve to people through their identities since #704; the user's
        # GitHub login stood in for a user with no person, and was kept in step
        # with a linked person's GitHub identities, for one release (spec
        # 2026-11-23, section 3). A login no person holds as an identity would be
        # lost with the column, so each is written to a user.github_login_retired
        # audit row first (who, and the login), for an admin to add on the People
        # page, and counted in a warning. The column's unique index goes with it.
        """
        DO $$
        DECLARE kept integer;
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                 WHERE table_schema = current_schema() AND table_name = 'users' AND column_name = 'github_login'
            ) THEN
                INSERT INTO audit_log (action, actor, details)
                SELECT 'user.github_login_retired', 'embry0:migration',
                       jsonb_build_object('user_id', u.id, 'email', u.email, 'login', u.github_login)
                  FROM users u
                 WHERE NULLIF(BTRIM(u.github_login), '') IS NOT NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM person_identities i
                        WHERE i.kind = 'github' AND LOWER(i.value) = LOWER(BTRIM(u.github_login))
                   );
                GET DIAGNOSTICS kept = ROW_COUNT;
                IF kept > 0 THEN
                    RAISE WARNING '% user(s) had a GitHub login no person holds: see their user.github_login_retired audit rows, and add them on the People page', kept;
                END IF;
                ALTER TABLE users DROP COLUMN github_login;
            END IF;
        END $$;
        """,
    ),
    (
        163,
        "agent_definitions.roles: coder and docs, in place of a list of names in the code (#395)",
        # #395: the agents the developer node runs were a list of two names in
        # the code (row_behaviour.CODING_AGENT_TYPES), so an operator's own
        # coding agent ran as a generic step. The role is a column of the row
        # now, as #167 made every other such behaviour. The two built-in coding
        # agents hold coder, written by name as the list named them. docs lets
        # a step that is no coder put files on the job's branch: triage, the
        # reviewer and the context auditor hold it, as the seed gives it them.
        # Every other row holds none. The check names the roles there are.
        """
        ALTER TABLE agent_definitions ADD COLUMN IF NOT EXISTS roles TEXT[] NOT NULL DEFAULT '{}';
        ALTER TABLE agent_definitions DROP CONSTRAINT IF EXISTS agent_definitions_roles_known;
        ALTER TABLE agent_definitions
            ADD CONSTRAINT agent_definitions_roles_known CHECK (roles <@ ARRAY['coder', 'docs']::text[]);
        UPDATE agent_definitions SET roles = ARRAY['coder'] WHERE type IN ('developer', 'slopmaster');
        UPDATE agent_definitions SET roles = ARRAY['docs'] WHERE type IN ('triage', 'review', 'context-auditor');
        COMMENT ON COLUMN agent_definitions.roles IS
            '#395: what a job lets this agent do beyond its tools: coder runs it on the developer node, with the job''s branch, its pull request and its credit; docs lets it put files on the job''s branch. Either makes the branch pushable from its step to the job''s end.';
        """,
    ),
    (
        164,
        "leads.state expired, leads.offered_at: a scout lead nobody answered within scout.lead_expiry_days (#798)",
        # #798: a finder closes what it no longer sees (gone); the scout cannot,
        # so its cracks and weeds stayed open for ever. One nobody answered
        # within scout.lead_expiry_days is expired: no longer offered, and not
        # reopened when the scout finds it again. A state of its own rather than
        # gone, which a finder's next sighting reopens, and rather than a row of
        # proposal_decisions, which holds what people decided. offered_at: when
        # an expired lead found again graded worse was put back on offer, from
        # which its days count again; null for a lead never reopened, whose days
        # count from first_seen.
        """
        ALTER TABLE leads DROP CONSTRAINT IF EXISTS leads_state_check;
        ALTER TABLE leads ADD CONSTRAINT leads_state_check CHECK (state IN ('open', 'gone', 'expired'));
        ALTER TABLE leads ADD COLUMN IF NOT EXISTS offered_at TIMESTAMPTZ;
        """,
    ),
    (
        165,
        "verification runs (spec 2026-12-10): the verify credential role, and verification_runs, one row per run",
        # Spec 2026-12-10, section 6: a forge token bound with role verify, at a
        # repository or its owner only, is what embry0 acts with on the verify
        # repository. Which kind and which scopes a role takes is checked by
        # CredentialsRepository.replace_bindings; the table names the roles.
        #
        # Section 10: one row per run. A run is active while queued, dispatched or
        # running; at most one is active per repository and branch (D11), which
        # the partial unique index holds even against two writers. A finished run
        # has its finished_at; error, and only error, says why in reason; passed
        # is exit 0 and failed any other exit. The repository is stored
        # lowercased, so one repository is one branch key whatever its case.
        # One external run (a workflow run, a container) is adopted by one row at
        # most, so two rows never read, cancel or judge the same run.
        # Rows go with their job. Nothing writes a row yet: the engine does.
        """
        ALTER TABLE credential_bindings DROP CONSTRAINT IF EXISTS credential_bindings_role_check;
        ALTER TABLE credential_bindings ADD CONSTRAINT credential_bindings_role_check
            CHECK (role IN ('forge', 'llm', 'deploy', 'tailnet', 'verify'));
        CREATE TABLE IF NOT EXISTS verification_runs (
            id             TEXT PRIMARY KEY CHECK (id ~ '^vr_[0-9a-hjkmnp-tv-z]{26}$'),
            job_id         TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            repo           TEXT NOT NULL CHECK (repo <> '' AND repo = lower(repo)),
            branch         TEXT NOT NULL CHECK (branch <> ''),
            head_sha       TEXT NOT NULL CHECK (head_sha ~ '^[0-9a-f]{40}$'),
            base_branch    TEXT NOT NULL CHECK (base_branch <> ''),
            pr_number      INTEGER CHECK (pr_number > 0),
            backend        TEXT NOT NULL CHECK (backend IN ('github_workflow', 'local_runner')),
            command_digest TEXT NOT NULL CHECK (command_digest ~ '^[0-9a-f]{64}$'),
            round          INTEGER NOT NULL DEFAULT 0 CHECK (round >= 0),
            attempt        INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
            status         TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                'queued', 'dispatched', 'running',
                'passed', 'failed', 'error', 'timed_out', 'superseded', 'cancelled')),
            reason         TEXT CHECK (reason ~ '^[a-z][a-z_]{0,63}$'),
            exit_code      INTEGER CHECK (exit_code BETWEEN 0 AND 255),
            external_id    TEXT,
            external_url   TEXT,
            queued_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            started_at     TIMESTAMPTZ,
            finished_at    TIMESTAMPTZ,
            deadline_at    TIMESTAMPTZ NOT NULL,
            output_tail    TEXT NOT NULL DEFAULT '' CHECK (octet_length(output_tail) <= 524288),
            failing_tests  JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(failing_tests) = 'array'),
            report         JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(report) = 'object'),
            status_posted  TEXT CHECK (status_posted IN ('pending', 'success', 'failure', 'error')),
            CONSTRAINT verification_runs_reason_is_error CHECK ((status = 'error') = (reason IS NOT NULL)),
            CONSTRAINT verification_runs_finished CHECK (
                (status IN ('queued', 'dispatched', 'running')) = (finished_at IS NULL)),
            CONSTRAINT verification_runs_passed_exit CHECK (status <> 'passed' OR exit_code = 0),
            CONSTRAINT verification_runs_failed_exit CHECK (
                status <> 'failed' OR (exit_code IS NOT NULL AND exit_code <> 0))
        );
        CREATE INDEX IF NOT EXISTS verification_runs_head ON verification_runs (repo, head_sha);
        CREATE INDEX IF NOT EXISTS verification_runs_job ON verification_runs (job_id);
        CREATE INDEX IF NOT EXISTS verification_runs_active ON verification_runs (backend, deadline_at)
            WHERE status IN ('queued', 'dispatched', 'running');
        CREATE UNIQUE INDEX IF NOT EXISTS verification_runs_one_active_per_branch ON verification_runs (repo, branch)
            WHERE status IN ('queued', 'dispatched', 'running');
        CREATE UNIQUE INDEX IF NOT EXISTS verification_runs_one_row_per_external_run
            ON verification_runs (backend, external_id) WHERE external_id IS NOT NULL;
        COMMENT ON TABLE verification_runs IS
            'spec 2026-12-10: embry0 running a repository''s configured command (the verification_runs section) on the head a job pushed, outside its sandbox, on a GitHub workflow of a verify repository or a container on the verify daemon; at most one active run per repository and branch (D11)';
        COMMENT ON COLUMN verification_runs.reason IS
            'why an error run gave no verdict (head_moved, queue_timeout, not_configured, no_verify_credential, ...); set exactly when status is error';
        COMMENT ON COLUMN verification_runs.status_posted IS
            'the commit status state embry0 last posted on head_sha under the section''s status_context; null when it posted none';
        COMMENT ON COLUMN verification_runs.output_tail IS
            'the end of the command''s output, scrubbed, at most output_tail_kib (512 KiB)';
        """,
    ),
    (
        166,
        "Teams integration configuration, and the bot_app and signing_key credential kinds (question cards)",
        # Question cards (spec 2026-12-10): embry0 is its own Teams bot. The
        # operator registers one single-tenant Entra app and an Azure Bot in
        # their own tenant; the ids are integration configuration beside
        # webhook_notify_url, and the bot's own hostname is the HTTPS origin
        # its messaging endpoint and card images are published on. The name
        # and short description override the manifest's defaults ('' keeps
        # them); their limits are the Teams manifest's (30 and 80). An id is
        # a GUID, stored lowercase. The registry gains two kinds: bot_app
        # (provider teams), the app's client secret or certificate, and
        # signing_key (provider card_images), the key card image URLs are
        # signed with. Neither is an LLM provider's name. The CHECKs are
        # migration 158's with the two kinds and providers added.
        """
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS teams_app_id TEXT NOT NULL DEFAULT ''
            CHECK (teams_app_id ~ '^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$');
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS teams_tenant_id TEXT NOT NULL DEFAULT ''
            CHECK (teams_tenant_id ~ '^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$');
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS teams_catalog_app_id TEXT NOT NULL DEFAULT ''
            CHECK (teams_catalog_app_id ~ '^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$');
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS bot_public_base_url TEXT NOT NULL DEFAULT ''
            CHECK (bot_public_base_url ~ '^(https://[^/?#@[:space:]]+)?$');
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS teams_bot_name TEXT NOT NULL DEFAULT ''
            CHECK (char_length(teams_bot_name) <= 30);
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS teams_bot_short_description TEXT NOT NULL DEFAULT ''
            CHECK (char_length(teams_bot_short_description) <= 80);
        COMMENT ON COLUMN integration_config.teams_app_id IS
            'question cards: the Entra application (client) id, which is also the bot id; '''' when Teams is not set up';
        COMMENT ON COLUMN integration_config.teams_tenant_id IS
            'question cards: the one Microsoft tenant this deployment serves; activities from any other are refused';
        COMMENT ON COLUMN integration_config.teams_catalog_app_id IS
            'question cards: the id the organization''s Teams app catalog gave the uploaded app, which installs name';
        COMMENT ON COLUMN integration_config.bot_public_base_url IS
            'question cards: the HTTPS origin of the bot''s own hostname (messaging endpoint, card images, validDomains)';
        COMMENT ON COLUMN integration_config.teams_bot_name IS
            'question cards: the bot''s name in Teams; '''' is the default, embry0';
        COMMENT ON COLUMN integration_config.teams_bot_short_description IS
            'question cards: the bot''s short description in Teams; '''' is the default, the project''s tagline';

        ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_kind_check;
        ALTER TABLE credentials ADD CONSTRAINT credentials_kind_check CHECK (
            kind IN ('forge_token', 'llm_oauth', 'llm_api_key', 'ssh_key', 'tailnet_api_key', 'bot_app', 'signing_key')
        );
        ALTER TABLE credentials DROP CONSTRAINT IF EXISTS credentials_provider_check;
        ALTER TABLE credentials ADD CONSTRAINT credentials_provider_check CHECK (
            CASE WHEN kind IN ('llm_oauth', 'llm_api_key')
                THEN provider ~ '^[a-z][a-z0-9_-]{0,39}$'
                     AND provider NOT IN ('github', 'gitlab', 'ssh', 'tailscale', 'teams', 'card_images')
                ELSE provider IN ('github', 'gitlab', 'ssh', 'tailscale', 'teams', 'card_images')
            END
        );
        """,
    ),
    (
        167,
        "chat_conversations: every chat a question card may go to (question cards)",
        # A bot can message a person only once its app is installed for them,
        # and post in a group chat only once it was added there, so embry0
        # keeps each conversation it may use (spec 2026-12-10, 7.4). A
        # personal conversation is one person's (person_id), or an account no
        # person holds yet (person_id NULL, listed for an admin to link); a
        # deleted person's goes back to that. A group is named by an admin,
        # and the settings' group and approval_group name it, never a
        # platform id: a named group is unique by its name without regard to
        # case. A personal row is installing (no conversation yet) until the
        # install event names its conversation.
        """
        CREATE TABLE IF NOT EXISTS chat_conversations (
            id                   TEXT PRIMARY KEY CHECK (id ~ '^chat-[0-9a-f]{12}$'),
            channel              TEXT NOT NULL CHECK (channel IN ('teams')),
            kind                 TEXT NOT NULL CHECK (kind IN ('personal', 'group')),
            person_id            TEXT REFERENCES people (id) ON DELETE SET NULL,
            name                 TEXT CHECK (name IS NULL OR name ~ '^[A-Za-z0-9_.-]{1,64}$'),
            conversation_id      TEXT CHECK (conversation_id IS NULL OR conversation_id <> ''),
            service_url          TEXT NOT NULL DEFAULT '',
            tenant_id            TEXT NOT NULL DEFAULT '',
            platform_user_id     TEXT,
            entra_object_id      TEXT,
            state                TEXT NOT NULL
                                 CHECK (state IN ('installing', 'active', 'removed', 'uninstalled_by_user', 'pending_name')),
            install_attempted_at TIMESTAMPTZ,
            installed_at         TIMESTAMPTZ,
            removed_at           TIMESTAMPTZ,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT chat_conversations_known CHECK (conversation_id IS NOT NULL OR state = 'installing'),
            CONSTRAINT chat_conversations_named_group CHECK (name IS NULL OR kind = 'group'),
            CONSTRAINT chat_conversations_active_group_named CHECK (kind <> 'group' OR state <> 'active' OR name IS NOT NULL),
            CONSTRAINT chat_conversations_state_of_kind CHECK (
                CASE kind
                    WHEN 'personal' THEN state IN ('installing', 'active', 'removed', 'uninstalled_by_user')
                    ELSE state IN ('pending_name', 'active', 'removed')
                END
            )
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_conversations_conversation
            ON chat_conversations (channel, conversation_id) WHERE conversation_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_conversations_person
            ON chat_conversations (channel, person_id) WHERE kind = 'personal' AND person_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_conversations_name
            ON chat_conversations (LOWER(name)) WHERE name IS NOT NULL;
        COMMENT ON TABLE chat_conversations IS
            'question cards (spec 2026-12-10, 7.4): a chat embry0 may send cards to: one person''s, once its app is installed for them, or a group the bot was added to, named by an admin';
        """,
    ),
    (
        168,
        "question_cards: the outbox and record of every question card (question cards)",
        # One row per card sent to one person or one chat (spec 2026-12-10,
        # section 10). It is written queued in the transaction that changes
        # its subject, and a worker sends it, so a crash leaves a queued row,
        # never a question without a card. card is what the card shows;
        # options are its buttons and what each one does (never sent to the
        # chat, whose card data carries ids only); items are a digest's rows,
        # each with its own subject and state. failing_since is when the
        # current run of failed sends began: an hour of them fails the card.
        # attempt_id names the send in flight, written before the channel is
        # called, so a sender that stopped mid-send is told from one that
        # stopped before it.
        #
        # One live card per subject and recipient. The recipient is
        # recipient_key, written once at enqueue (person:<id> or chat:<ref>):
        # recipient_person_id and conversation_ref change after it (a send
        # records its conversation; a deleted person or chat sets them NULL),
        # so a key built on them would let a sent card's subject be queued
        # again, and make a person's delete collide two cards into one key.
        # A dry run's card is live as a sent one is, so a dry run counts what
        # would be sent. An information card's subject names its episode
        # (an account wait's job and when it was parked), so one is sent per
        # episode. Each column that references another row is indexed, so a
        # delete of a person, a chat or a card reads only its own cards.
        """
        CREATE TABLE IF NOT EXISTS question_cards (
            id                    TEXT PRIMARY KEY CHECK (id ~ '^qcard-[0-9a-f]{12}$'),
            subject_kind          TEXT NOT NULL CHECK (subject_kind IN ('input', 'pause', 'merge', 'ask', 'digest', 'info')),
            subject_id            TEXT NOT NULL CHECK (subject_id <> ''),
            job_id                TEXT,
            decision_id           TEXT,
            repo                  TEXT,
            recipient_key         TEXT NOT NULL CHECK (recipient_key ~ '^(person|chat):[^:[:space:]]+$'),
            recipient_person_id   TEXT REFERENCES people (id) ON DELETE SET NULL,
            conversation_ref      TEXT REFERENCES chat_conversations (id) ON DELETE SET NULL,
            approvers             TEXT[] NOT NULL DEFAULT '{}' CHECK (cardinality(approvers) <= 60),
            card                  JSONB NOT NULL CHECK (jsonb_typeof(card) = 'object'),
            options               JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(options) = 'array'),
            items                 JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(items) = 'array'),
            state                 TEXT NOT NULL DEFAULT 'queued' CHECK (state IN (
                                      'queued', 'sending', 'sent', 'answered', 'applied', 'apply_failed', 'timed_out',
                                      'expired', 'superseded', 'withdrawn', 'refused', 'undeliverable', 'failed',
                                      'dry_run')),
            channel               TEXT NOT NULL CHECK (channel IN ('teams')),
            activity_id           TEXT,
            attempts              INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            failing_since         TIMESTAMPTZ,
            attempt_id            TEXT,
            last_error            TEXT,
            sent_at               TIMESTAMPTZ,
            expires_at            TIMESTAMPTZ,
            answered_at           TIMESTAMPTZ,
            applied_at            TIMESTAMPTZ,
            choice_id             TEXT,
            note                  TEXT,
            answered_by_person_id TEXT REFERENCES people (id) ON DELETE SET NULL,
            via                   TEXT,
            reminder_of           TEXT REFERENCES question_cards (id) ON DELETE SET NULL,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_question_cards_live
            ON question_cards (subject_kind, subject_id, recipient_key)
            WHERE state IN ('queued', 'sending', 'sent', 'answered', 'dry_run');
        CREATE INDEX IF NOT EXISTS idx_question_cards_recipient_person ON question_cards (recipient_person_id)
            WHERE recipient_person_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_question_cards_conversation ON question_cards (conversation_ref)
            WHERE conversation_ref IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_question_cards_answered_by ON question_cards (answered_by_person_id)
            WHERE answered_by_person_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_question_cards_reminder_of ON question_cards (reminder_of)
            WHERE reminder_of IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_question_cards_due ON question_cards (next_attempt_at, created_at)
            WHERE state = 'queued';
        CREATE INDEX IF NOT EXISTS idx_question_cards_subject ON question_cards (subject_kind, subject_id);
        CREATE INDEX IF NOT EXISTS idx_question_cards_job ON question_cards (job_id) WHERE job_id IS NOT NULL;
        COMMENT ON TABLE question_cards IS
            'question cards (spec 2026-12-10, section 10): one card to one person or chat, its delivery (the outbox) and its answer';
        COMMENT ON COLUMN question_cards.options IS
            '[{id, label, action, value}]: the buttons sent and what each does; never sent to the chat';
        COMMENT ON COLUMN question_cards.failing_since IS
            'when the current run of failed sends began; NULL after a send that worked. An hour of failures fails the card';
        COMMENT ON COLUMN question_cards.recipient_key IS
            'person:<person id> or chat:<chat_conversations id>, written at enqueue and never changed: the key of one live card per subject and recipient';
        COMMENT ON COLUMN question_cards.attempt_id IS
            'the send in flight, written before the channel is called and cleared by its outcome; set on a card whose sender stopped, it means the send may have landed';
        """,
    ),
    (
        169,
        "leads (state, lower(repo), kind): the scout finds the leads a finding could repeat by its repository in any case (#797)",
        # #797: the scout reads the leads a new finding could repeat by
        # lower(repo), as a lead's id holds the repository lower-cased, so a run
        # that spells the repository otherwise still finds the lead its insert
        # would collide with. lower(repo) is no column the (state, repo, kind)
        # index serves; this one serves it, and the plain one stays for every
        # other lookup by the repository as stored.
        #
        # Plain CREATE INDEX, not CONCURRENTLY: the runner wraps each
        # migration in a transaction (see migration 16). The build holds a
        # SHARE lock on leads, which blocks writes to leads, not reads, until
        # it commits (about 0.2 s for 300k leads in a test database);
        # migrations run at startup, before this orchestrator writes a lead.
        """
        CREATE INDEX IF NOT EXISTS idx_leads_state_lower_repo_kind ON leads (state, lower(repo), kind);
        """,
    ),
    (
        170,
        "watcher_runs.recorded_from/recorded_to, watcher_live_spans, watcher_quiet_sightings: what a tick saw (#841)",
        # #841: confirm-healed measured a case's silence from the deploy to its
        # own clock, while the signature memory is only as fresh as the last
        # window a tick recorded: up to an hour behind, and with gaps where a
        # window was clamped to the look-back or cut at the line cap. A tick
        # that writes its window's lines now says which time that covers, and
        # confirm-healed counts only that time as observed. NULL on a tick that
        # recorded nothing (quiet, clustering off, a failed write) and on every
        # row older than this migration: no time before it counts as recorded.
        #
        # A window with no matching line holds nothing to write, and is only
        # silence where a service was seen logging in it: watcher_live_spans
        # keeps, per tick and service, the time Loki saw that service log
        # (whatever it said). Confirm-healed counts that time only for a case
        # whose own lines came from that service, so a service that died while
        # its neighbours went on logging claims nothing.
        #
        # A quiet window (fewer matching lines than the stack's minimum) writes
        # nothing to the memory and is read again, until its lines fall past the
        # look-back unwritten: watcher_quiet_sightings keeps, per tick, each of
        # its signatures and when it was last seen, so confirm-healed sees a
        # case's line that fired there. Kept apart from log_signatures on
        # purpose: a line counted there is never counted again
        # (last_seen_at), and the window's change read (new, regressed) is made
        # from it.
        #
        # Both tables carry the run's stack, so the sweep reads one stack's
        # recent rows by index, and both are pruned past the time a case can
        # use them (confirm.KEPT_FOR).
        #
        # watcher_runs.lines_unrecorded: the tick fetched matching lines it
        # could not keep (its sightings or its window's write failed). Set
        # with the row and cleared once they are written, so a failure, or a
        # crash between the two, leaves it set; a case deployed before such a
        # run counts no observed time.
        """
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS recorded_from TIMESTAMPTZ;
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS recorded_to TIMESTAMPTZ;
        -- A span is both bounds or neither, and runs forward. Half a span would read as an unbounded range (all
        -- time recorded), and an inverted one makes range_agg raise, which would leave the stack's cases waiting.
        ALTER TABLE watcher_runs DROP CONSTRAINT IF EXISTS watcher_runs_recorded_span;
        ALTER TABLE watcher_runs ADD CONSTRAINT watcher_runs_recorded_span CHECK (
            (recorded_from IS NULL) = (recorded_to IS NULL) AND (recorded_from IS NULL OR recorded_from < recorded_to)
        );
        CREATE INDEX IF NOT EXISTS idx_watcher_runs_repo_recorded
            ON watcher_runs (repo, recorded_to) WHERE recorded_to IS NOT NULL;
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS lines_unrecorded BOOLEAN NOT NULL DEFAULT false;
        CREATE INDEX IF NOT EXISTS idx_watcher_runs_repo_unrecorded
            ON watcher_runs (repo, window_end) WHERE lines_unrecorded;
        CREATE TABLE IF NOT EXISTS watcher_live_spans (
            run_id     TEXT NOT NULL REFERENCES watcher_runs (id) ON DELETE CASCADE,
            repo       TEXT NOT NULL,
            service    TEXT NOT NULL,
            live_from  TIMESTAMPTZ NOT NULL,
            live_to    TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (run_id, service),
            CONSTRAINT watcher_live_spans_forward CHECK (live_from < live_to)
        );
        CREATE INDEX IF NOT EXISTS idx_watcher_live_spans_repo_to ON watcher_live_spans (repo, live_to);
        CREATE TABLE IF NOT EXISTS watcher_quiet_sightings (
            run_id        TEXT NOT NULL REFERENCES watcher_runs (id) ON DELETE CASCADE,
            repo          TEXT NOT NULL,
            signature_id  TEXT NOT NULL,
            template      TEXT NOT NULL,
            seen_at       TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (run_id, signature_id)
        );
        CREATE INDEX IF NOT EXISTS idx_watcher_quiet_sightings_repo_seen ON watcher_quiet_sightings (repo, seen_at);
        """,
    ),
    (
        171,
        "verification_runs.status stopping: a run asked to stop that its backend has not shown ended (spec 2026-12-10, 17)",
        # Spec 2026-12-10, section 17: stopping a run repeats find-then-cancel
        # until find sees it ended or its deadline passes. A row asked to stop
        # (a queue timeout, a newer run of the branch, its job's cancel) is
        # stopping meanwhile: no longer the branch's one active run, so a newer
        # run starts at once, and still not ended, so the reconcile and the
        # overdue gauge see it. Its end waits in report.stopping and is
        # recorded when the stop ends.
        """
        ALTER TABLE verification_runs DROP CONSTRAINT IF EXISTS verification_runs_status_check;
        ALTER TABLE verification_runs ADD CONSTRAINT verification_runs_status_check CHECK (status IN (
            'queued', 'dispatched', 'running', 'stopping',
            'passed', 'failed', 'error', 'timed_out', 'superseded', 'cancelled'));
        ALTER TABLE verification_runs DROP CONSTRAINT IF EXISTS verification_runs_finished;
        ALTER TABLE verification_runs ADD CONSTRAINT verification_runs_finished CHECK (
            (status IN ('queued', 'dispatched', 'running', 'stopping')) = (finished_at IS NULL));
        DROP INDEX IF EXISTS verification_runs_active;
        CREATE INDEX IF NOT EXISTS verification_runs_active ON verification_runs (backend, deadline_at)
            WHERE status IN ('queued', 'dispatched', 'running', 'stopping');
        """,
    ),
    (
        172,
        "log_signatures.longest_silence, longest_silence_before: a line's longest recent silence (#838)",
        # #838: confirm-healed sizes a case's window from its line's rate
        # before the fix, counted in episodes. A line that fires in bursts with
        # long silences between them (business hours, a nightly loop, a burst
        # read by ticks shorter than an hour) counts many episodes and gets a
        # short window, which a silence it shows every day outlasts. The
        # longest silence between two recordings of the line caps its rate
        # at once per that silence, so its window is at least three times it.
        #
        # Only time the stack's ticks read counts, and a silence ages out: the
        # upsert keeps the longest per 15-day period of the line's sightings
        # (longest_silence, the current period; longest_silence_before, the one
        # before), and the reader takes the longer, so a silence counts for 15
        # to 30 days after it ended. NULL on a row older than this migration,
        # which falls back to the rule without it until its next recording.
        """
        ALTER TABLE log_signatures ADD COLUMN IF NOT EXISTS longest_silence INTERVAL;
        ALTER TABLE log_signatures ADD COLUMN IF NOT EXISTS longest_silence_before INTERVAL;
        """,
    ),
    (
        173,
        "chat_conversations.account_email, account_name, account_role, install_problem, chat_account_declines: who a "
        "Teams account is, why an install has not arrived, and accounts an admin took from a person (question cards)",
        # Question cards step 3 (spec 2026-12-10, sections 7.4 and 9): an
        # install event names an Entra object id; the Connector's member lookup
        # says whose it is. When no person has that email, the account is
        # listed for an admin to link, by the email and name kept here. Neither
        # is a credential, and neither decides anything: the link goes through
        # a person's own email or an admin. account_role is the directory's
        # role for the account: only a member's ('user') email links it to a
        # person by itself, never a guest's. chat_account_declines keeps an
        # admin's decision that an account is not a person's (its teams
        # identity taken from them), which no email path then undoes.
        # install_problem says why an install
        # embry0 asked for has not arrived, so the People page can say so at
        # once rather than after the hour it waits for the install event.
        """
        ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS account_email TEXT;
        ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS account_name TEXT;
        ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS account_role TEXT;
        ALTER TABLE chat_conversations DROP CONSTRAINT IF EXISTS chat_conversations_account_role_known;
        ALTER TABLE chat_conversations ADD CONSTRAINT chat_conversations_account_role_known CHECK (
            account_role IS NULL OR account_role IN ('user', 'guest')
        );
        ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS install_problem TEXT;
        ALTER TABLE chat_conversations DROP CONSTRAINT IF EXISTS chat_conversations_install_problem_known;
        ALTER TABLE chat_conversations ADD CONSTRAINT chat_conversations_install_problem_known CHECK (
            install_problem IS NULL OR install_problem IN (
                'unavailable', 'user_not_found', 'forbidden', 'bad_request', 'not_configured', 'no_address',
                'installed_without_event'
            )
        );
        COMMENT ON COLUMN chat_conversations.account_email IS
            'question cards: the email (else the sign-in name) Teams gave for the account at install, for linking it to a person';
        COMMENT ON COLUMN chat_conversations.account_name IS
            'question cards: the display name Teams gave for the account at install';
        COMMENT ON COLUMN chat_conversations.account_role IS
            'question cards: the account''s role in the directory, user (a member) or guest; only a member''s email links it to a person by itself';
        COMMENT ON COLUMN chat_conversations.install_problem IS
            'question cards: why the install embry0 last asked for has not arrived; NULL when none is known';
        CREATE TABLE IF NOT EXISTS chat_account_declines (
            channel         TEXT NOT NULL,
            entra_object_id TEXT NOT NULL CHECK (entra_object_id = LOWER(entra_object_id)),
            person_id       TEXT NOT NULL REFERENCES people (id) ON DELETE CASCADE,
            declined_by     TEXT NOT NULL,
            declined_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (channel, entra_object_id, person_id)
        );
        COMMENT ON TABLE chat_account_declines IS
            'question cards: a chat account an admin took from a person (its teams identity removed): never linked to them again by email';
        """,
    ),
    (
        174,
        "log_signatures.outline: a template with every id-like token written <*>, for confirm-healed's similar lines (#833)",
        # #833: a line whose id-like token no rule masks (a DaemonSet pod's
        # name, an id the rules let through) gets another signature when that
        # token changes, and a case on the old one read its silence as healed
        # while the error went on. Confirm-healed now reads the lines that
        # differ from a case's only in such tokens: a template's outline writes
        # every token that holds a digit or a placeholder, and every hyphenated
        # token ending in five characters of Kubernetes' alphabet, as <*>. One
        # function computes it, for the stored column and for a case's
        # templates at read time, so the two cannot disagree. A token is a run
        # of letters, digits, '_', '.', '-' and placeholders' angle brackets.
        # The function backs a stored generated column: never replace it in
        # place (a later CREATE OR REPLACE would leave every stored outline
        # computed by the old body while read-time outlines use the new one).
        # Change it only by dropping the column and adding it again.
        """
        CREATE OR REPLACE FUNCTION embry0_signature_outline(template TEXT) RETURNS TEXT
        LANGUAGE sql IMMUTABLE PARALLEL SAFE RETURNS NULL ON NULL INPUT AS $fn$
            SELECT regexp_replace(
                       regexp_replace(template, '[A-Za-z0-9_.<>-]*[0-9<][A-Za-z0-9_.<>-]*', '<*>', 'g'),
                       '[A-Za-z0-9_.-]*-[bcdfghjklmnpqrstvwxz2456789]{5}(?![A-Za-z0-9_.<>*-])', '<*>', 'g')
        $fn$;
        ALTER TABLE log_signatures ADD COLUMN IF NOT EXISTS outline TEXT
            GENERATED ALWAYS AS (embry0_signature_outline(template)) STORED;
        CREATE INDEX IF NOT EXISTS idx_log_signatures_repo_outline ON log_signatures (repo, outline, last_seen_at);
        """,
    ),
    (
        175,
        "verification_verify_repositories: the GitHub id each verify repository's slug was first checked with "
        "(spec 2026-12-10, section 17)",
        # Verification runs, 14.3 (github_workflow): the repository a slug names can change (a rename or a transfer
        # frees it). The first check of a verify repository that passes before a dispatch keeps the GitHub id it read
        # under the slug, for every verify credential; every later read and dispatch goes to that id. Lowercase, as
        # GitHub compares slugs. Never pruned: one row per verify repository a deployment uses.
        """
        CREATE TABLE IF NOT EXISTS verification_verify_repositories (
            repo TEXT PRIMARY KEY CHECK (repo = lower(repo) AND repo ~ '^[^/]+/[^/]+$'),
            github_id BIGINT NOT NULL CHECK (github_id > 0),
            kept_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE verification_verify_repositories IS
            'verification runs (github_workflow): the GitHub id a verify repository''s slug was first checked with; reads and dispatches go to it';
        """,
    ),
    (
        176,
        "merge_approvals.acknowledged_by, acknowledged_at: a merge approval a person said they saw (question cards)",
        # Question cards step 3b (plan decision 4): Hold on a merge card means
        # "acknowledged". It records who saw the pending ask, and when, and
        # spares the next reminder about it; it decides nothing. A later
        # acknowledgement overwrites both. NULL on a row nobody acknowledged.
        """
        ALTER TABLE merge_approvals ADD COLUMN IF NOT EXISTS acknowledged_by TEXT;
        ALTER TABLE merge_approvals ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ;
        """,
    ),
    (
        177,
        "users: an email is unique without case while ASCII, exactly otherwise, and only when there is one",
        # Question cards step 3b. UsersRepository matches an address without
        # case only while it is ASCII and exactly otherwise, never an empty
        # one, so each sign-in with no email keeps a row of its own, and an
        # address that case folding past ASCII makes equal to another (U+212A
        # KELVIN SIGN lowers to "k") is a row of its own too. The one unique
        # index on LOWER(email) refused both, so it gives way to two that
        # follow the same split. The rows it kept unique satisfy both.
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_ascii ON users (LOWER(email))
            WHERE email <> '' AND octet_length(email) = char_length(email);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_other ON users (email)
            WHERE octet_length(email) <> char_length(email);
        DROP INDEX IF EXISTS uq_users_email_lower;
        """,
    ),
    (
        178,
        "users.email_verified: whether the identity provider verified the address, which alone names a person",
        # Question cards step 3b. A user's address names the person with it
        # only when the identity provider verified it at the user's last
        # sign-in (UsersRepository.upsert_login writes it each time). embry0
        # recorded no word on how a row from before this migration got its
        # address, so: a row whose address a person holds who is not linked to
        # it could be anyone's, and is not taken as verified; its sessions end
        # (session_epoch), so the address its old cookies carry names no one,
        # and its next sign-in records what that sign-in's token says. Every
        # other row is taken as verified, keeping the matching it had. A new
        # row is not verified until a sign-in says so. An admin lists the rows
        # left unverified with GET /api/v1/users?email_verified=false.
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified BOOLEAN;
        WITH someone_elses AS (
            SELECT u.id
              FROM users u
             WHERE u.email_verified IS NULL
               AND u.email <> ''
               AND EXISTS (
                   SELECT 1
                     FROM people p
                    WHERE p.email IS NOT NULL
                      AND p.email <> ''
                      AND (p.user_id IS NULL OR p.user_id <> u.id)
                      AND CASE WHEN octet_length(u.email) = char_length(u.email)
                               THEN octet_length(p.email) = char_length(p.email) AND LOWER(p.email) = LOWER(u.email)
                               ELSE p.email = u.email END
               )
        )
        UPDATE users
           SET email_verified = id NOT IN (SELECT id FROM someone_elses),
               session_epoch = session_epoch + CASE WHEN id IN (SELECT id FROM someone_elses) THEN 1 ELSE 0 END
         WHERE email_verified IS NULL;
        ALTER TABLE users ALTER COLUMN email_verified SET DEFAULT FALSE;
        ALTER TABLE users ALTER COLUMN email_verified SET NOT NULL;
        """,
    ),
    (
        179,
        "signature_parts: what each stack learned of whether a correlation-id token is an id or a name (#832)",
        # #832: the correlation-id rule told an id from a name by its
        # characters alone, which escaped some generated ids and folded some
        # twin names. A stack now learns from its own lines: for each frame (a
        # line with its correlation-id tokens left out) and each token's place
        # in it, how many lines and ticks showed it and up to K hashes of its
        # values, never a value itself. K distinct values, brought by more
        # than one tick, make it an id; enough ticks with fewer, a name. A
        # decision only moves forward (none, name, id). Empty at first, so no
        # template changes when this lands. Beside each signature row,
        # signature_shapes keeps every template the shape rule alone made of
        # its lines where the decisions gave them another, each at its latest
        # line (a quiet sighting keeps its own in shape_ids), so confirm-healed
        # can read the lines main would have filed under a case's: a name
        # decision keeps a token whole, and another value of it is another
        # template the outline may not see (no digit). Uncapped, and going
        # with its row. Its index leaves last_seen_at out and its pages keep
        # room, so the update every tick makes is a HOT one. signature_frames
        # keeps the frames of those same lines, for a case whose rows held
        # more templates than one sweep pass asks for one by one.
        """
        CREATE TABLE IF NOT EXISTS signature_parts (
            repo          TEXT NOT NULL DEFAULT '',
            frame_id      TEXT NOT NULL,
            part          INTEGER NOT NULL,
            lines         BIGINT NOT NULL DEFAULT 0,
            ticks         INTEGER NOT NULL DEFAULT 0,
            value_ids     TEXT[] NOT NULL DEFAULT '{}',
            value_ticks   INTEGER NOT NULL DEFAULT 0,
            decision      TEXT CHECK (decision IN ('variable', 'name')),
            first_seen_at TIMESTAMPTZ NOT NULL,
            last_seen_at  TIMESTAMPTZ NOT NULL,
            decided_at    TIMESTAMPTZ,
            PRIMARY KEY (repo, frame_id, part)
        );
        CREATE INDEX IF NOT EXISTS idx_signature_parts_repo_decided
            ON signature_parts (repo, decided_at) WHERE decision IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_signature_parts_repo_last_seen ON signature_parts (repo, last_seen_at);
        CREATE TABLE IF NOT EXISTS signature_shapes (
            repo          TEXT NOT NULL DEFAULT '',
            signature_id  TEXT NOT NULL,
            shape_id      TEXT NOT NULL,
            last_seen_at  TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (repo, signature_id, shape_id),
            FOREIGN KEY (signature_id, repo) REFERENCES log_signatures (signature_id, repo) ON DELETE CASCADE
        ) WITH (fillfactor = 80);
        CREATE INDEX IF NOT EXISTS idx_signature_shapes_repo_shape ON signature_shapes (repo, shape_id);
        CREATE TABLE IF NOT EXISTS signature_frames (
            repo          TEXT NOT NULL DEFAULT '',
            signature_id  TEXT NOT NULL,
            frame_id      TEXT NOT NULL,
            last_seen_at  TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (repo, signature_id, frame_id),
            FOREIGN KEY (signature_id, repo) REFERENCES log_signatures (signature_id, repo) ON DELETE CASCADE
        ) WITH (fillfactor = 80);
        CREATE INDEX IF NOT EXISTS idx_signature_frames_repo_frame ON signature_frames (repo, frame_id);
        ALTER TABLE watcher_quiet_sightings ADD COLUMN IF NOT EXISTS shape_ids TEXT[] NOT NULL DEFAULT '{}';
        """,
    ),
    (
        180,
        "pipeline_templates: set fixed_route=true on analysis-default (#885)",
        # #885: analysis-default is pinned directly by watcher and map jobs;
        # marking it fixed_route skips a wasted triage LLM call that cannot
        # legitimately reroute it. Seeded rows on fresh DBs already carry
        # fixed_route=true (pipeline_templates_builtin.py); this updates
        # existing deployments in place without touching offered_to_triage.
        """
        UPDATE pipeline_templates
           SET fixed_route = true
         WHERE name = 'analysis-default'
           AND fixed_route IS DISTINCT FROM true;
        """,
    ),
    (
        181,
        "job_logs empty event_type backfill and redundant prefix index cleanup (#894)",
        # #894: normalize legacy empty-string event_type rows to NULL so
        # retention and query filters never treat '' as a populated type, and
        # drop two strictly redundant single-column prefix indexes whose
        # composite covering indexes already serve every (job_id) lookup:
        #   - idx_job_logs_job_id     -> covered by idx_job_logs_job_id_id (job_id, id)
        #   - ix_qa_app_results_job   -> covered by uq_qa_app_results_job_app (job_id, app_name)
        """
        DROP INDEX IF EXISTS idx_job_logs_job_id;
        DROP INDEX IF EXISTS ix_qa_app_results_job;

        UPDATE job_logs
           SET event_type = NULL
         WHERE event_type = '';
        """,
    ),
    (
        182,
        "repo_decision_memories: durable repo-scoped engineering rules distilled from human feedback (#897)",
        # #897: stores concise, human-editable repository rules distilled from
        # proposal decline reasons, PR send-back critiques, job rating notes,
        # durable ask_user answers, or explicit operator entries. Injected into
        # triage, developer, review, and scout prompts (bounded to <=12 rules /
        # <=1,500 chars).
        """
        CREATE TABLE IF NOT EXISTS repo_decision_memories (
            id              TEXT PRIMARY KEY,
            repo            TEXT NOT NULL,
            area            TEXT,
            scope           TEXT NOT NULL CHECK (scope IN ('triage', 'developer', 'review', 'scout', 'all')),
            rule            TEXT NOT NULL CHECK (char_length(rule) BETWEEN 1 AND 240),
            source_kind     TEXT NOT NULL CHECK (source_kind IN ('decline_reason', 'send_back', 'ask_answer', 'job_rating', 'operator')),
            source_id       TEXT NOT NULL DEFAULT '',
            created_by      TEXT,
            confirmed_count INTEGER NOT NULL DEFAULT 1 CHECK (confirmed_count >= 1),
            status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'dismissed')),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_applied_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_repo_decision_memories_repo_active
            ON repo_decision_memories (lower(repo), status, scope);
        """,
    ),
    (
        183,
        "alert_events and deploy_events: decoupled alert ledger and first-class deploy events (#898)",
        # #898: separates raw Alertmanager alert ingestion from healing_cases
        # promotion (alert_events) and introduces first-class deploy tracking
        # for immediate healing-case anchoring and automated post-deploy
        # regression verification (deploy_events).
        """
        CREATE TABLE IF NOT EXISTS alert_events (
            id              TEXT PRIMARY KEY,
            fingerprint     TEXT NOT NULL,
            alertname       TEXT NOT NULL,
            status          TEXT NOT NULL CHECK (status IN ('firing', 'resolved')),
            severity        TEXT,
            repo            TEXT,
            labels          JSONB NOT NULL DEFAULT '{}'::jsonb,
            annotations     JSONB NOT NULL DEFAULT '{}'::jsonb,
            starts_at       TIMESTAMPTZ,
            ends_at         TIMESTAMPTZ,
            healing_case_id TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_alert_events_fingerprint_time
            ON alert_events (fingerprint, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_alert_events_repo_status
            ON alert_events (lower(repo), status, created_at DESC)
            WHERE repo IS NOT NULL;

        CREATE TABLE IF NOT EXISTS deploy_events (
            id                   TEXT PRIMARY KEY,
            repo                 TEXT NOT NULL,
            environment          TEXT NOT NULL DEFAULT 'production',
            sha                  TEXT NOT NULL CHECK (sha ~ '^[0-9a-f]{7,40}$'),
            services             TEXT[] NOT NULL DEFAULT '{}',
            source               TEXT NOT NULL CHECK (source IN ('github_deployment', 'gitlab_deployment', 'api_marker', 'loki_marker')),
            external_id          TEXT,
            deployed_at          TIMESTAMPTZ NOT NULL,
            deployed_by          TEXT,
            verification_status  TEXT NOT NULL DEFAULT 'pending' CHECK (verification_status IN ('pending', 'passed', 'regressed', 'skipped')),
            verification_summary JSONB,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (repo, environment, sha, source)
        );
        CREATE INDEX IF NOT EXISTS idx_deploy_events_repo_time
            ON deploy_events (lower(repo), deployed_at DESC);
        CREATE INDEX IF NOT EXISTS idx_deploy_events_pending_verify
            ON deploy_events (deployed_at ASC)
            WHERE verification_status = 'pending';
        """,
    ),
]
