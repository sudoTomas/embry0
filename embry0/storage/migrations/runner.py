"""Simple forward-only migration runner for PostgreSQL.

Concurrency
-----------
``run_migrations`` runs on every orchestrator startup, so a rolling restart, a
second compose stack pointed at a shared Postgres, or a multi-replica K8s
deployment can have two processes migrating one database at the same moment.
Without serialisation both read the same applied set and replay the same
entries: idempotent DDL survives it, but ``INSERT``-style data migrations, an
``ALTER TABLE ... ADD COLUMN`` without ``IF NOT EXISTS``, and even the ledger's
own ``CREATE TABLE IF NOT EXISTS`` (which races at the pg_type level) fail one
replica at startup (#249).

The pass is therefore wrapped in a **session-level** ``pg_advisory_lock``
acquired on the migrating connection before anything else touches the
database, and released in a ``finally``. A session lock rather than
``pg_advisory_xact_lock`` because the latter would force the whole pass into
one outer transaction, and each migration owning its own transaction is
load-bearing: a failing migration rolls back only itself, leaving every
earlier one committed and recorded in the ledger, so the next startup resumes
where it stopped rather than replaying from scratch. The applied set is read
*after* the lock is held, so the replica that waited sees the winner's work
and finds nothing to do. If a connection dies mid-pass, Postgres frees the
session lock when the backend exits.
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any

import structlog

from embry0.storage.database import DatabasePool

logger = structlog.get_logger(__name__)

# Key for the Postgres advisory lock that serialises run_migrations() across
# processes. The value is ASCII "embry0" (0x65 6D 62 72 79 30) — arbitrary,
# but FIXED: changing it breaks mutual exclusion against replicas still
# running the old value mid-rollout. Advisory-lock keys share one global,
# database-wide namespace, so any future advisory lock in embry0 MUST pick a
# different key and be registered here (grep `pg_advisory` for the roster;
# tests/unit/storage/test_advisory_lock_roster.py checks it is complete).
# The progression packs' writes take a fixed key too, 0x65307061636B, ASCII
# "e0pack" (progression_packs.WRITE_LOCK_KEY). The others hash a text key
# with hashtextextended: `qa_image_tags:<repo>`, `org_needs:<owner>`,
# `standards:<owner>:<kind>`, `org_discovery:<owner>`,
# `credential_bindings:<scope_kind>:<scope_value>`,
# `settings_documents:<scope>`, `asks:hand_out`, `local_model_slots:<server>`
# and `progression_rollup`.
MIGRATIONS_ADVISORY_LOCK_KEY = 0x656D62727930

# Acquisition is usually instantaneous; anything slower means another replica
# is mid-migration and this one is queued behind it. Once the wait crosses
# this threshold a log line is emitted *while still blocked*, so the queued
# replica does not look like a stalled startup from the outside.
LOCK_WAIT_LOG_THRESHOLD_SECONDS = 1.0

# Migration 71's backfill rules: (POSIX regex over jobs.error_message, code).
# Pinned literals, not imported from the live classifier: a migration is
# history, and a rule the classifier gains later must not change what
# version 71 did.
# Every pattern is a cluster read off production on 2026-09-20 (#281). The
# three QA patterns are mutually exclusive by construction and mirror
# classify_qa_outcome's precedence (infra > failed > inconclusive).
_M71_BACKFILL_RULES: list[tuple[str, str]] = [
    (
        r"^Separator is (found, but chunk is longer than limit|not found, and chunk exceed the limit)",
        "ERR_AGENT_OUTPUT_OVERFLOW",
    ),
    (r"Reached maximum number of turns", "ERR_AGENT_MAX_TURNS"),
    (r"Command failed with exit code", "ERR_AGENT_PROCESS_FAILED"),
    (r"^Abandoned after [0-9]+ retries$", "ERR_ABANDONED"),
    (r"^triage_malformed:", "ERR_TRIAGE_MALFORMED"),
    (r"Can receive only one value per step", "ERR_STATE_CONCURRENT_UPDATE"),
    (r"^Developer agent did not push branch", "ERR_DEV_BRANCH_NOT_PUSHED"),
    (r"Argument list too long", "ERR_SANDBOX_ARGV_TOO_LONG"),
    (r"^qa_failure_unresolved: triage_qa_failure_action_invalid", "ERR_TRIAGE_QA_ACTION_INVALID"),
    (r"^null value in column .* violates not-null constraint", "ERR_STORAGE"),
    (r"^QA: [0-9]+/[0-9]+ apps passed .*infra: ", "ERR_QA_INFRA"),
    (r"^QA: [0-9]+/[0-9]+ apps passed . failed: [^;]*(; inconclusive: [^;]*)?$", "ERR_QA_FAILED"),
    (r"^QA: [0-9]+/[0-9]+ apps passed . inconclusive: [^;]*$", "ERR_QA_INCONCLUSIVE"),
    (r"^QA final_status=", "ERR_QA_NO_VERDICT"),
    (r"^sandbox profile capability check failed", "ERR_QA_CONFIG_INVALID"),
    (r"^unknown conditional-criteria group", "ERR_QA_CONFIG_INVALID"),
]


def _m71_rules_sql() -> str:
    """The rules as a VALUES body. Literals are embedded (the runner executes
    plain SQL text); both halves are constants above, quotes doubled anyway."""

    def lit(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    return ",\n".join(f"            ({lit(pattern)}, {lit(code)})" for pattern, code in _M71_BACKFILL_RULES)


# The credential resolver's failure text as it was before #445 wrote it otherwise (embry0/services/credentials/
# resolver.py). Pinned literals, not imported from the resolver: a migration is history.
#
# A resolution that found nothing ended its message with every step it took, ``(trace: <step>; ...; env:<name> ->
# none)``: credentials' labels, why each was skipped, the environment's variable names. The steps always closed on the
# environment's, ``env:<name> -> none)``, so a trace is read up to the first such step and never past it (a tempered
# repetition: no greediness rule decides how far it runs). A writer that cut its value (``str(exc)[:500]``) can have
# cut a trace before that step: in such a store, a value of exactly that length loses what is left of a trace at its
# end. A credential pinned at an owner, a host or the deployment named itself (``credential '<label>' is pinned for
# <repo> but <why>``, ``<why>`` one of the resolver's few reasons): the message now says whose it is instead, and
# one pinned to the repository itself is written as before. Every such message in a value is rewritten, each by its
# own scope, wherever it stands: writers join errors with ``; `` and append a provider's words after one.
#
# Each message now ends instead with the dry run that shows why: ``; GET /credentials/resolve?repo=<repo> shows why``,
# with ``&role=llm&provider=<provider>`` for a model account. A forge account's message named its environment variable
# (``or set GITHUB_TOKEN``); a model account's did not, and named its provider. A pinned credential is a model account
# by its kind in the registry; one the registry no longer holds is read as a forge account's, as the deployment's pins
# are. In a store that cuts its values, a value the rewrite makes longer is cut at that length again, as its writer
# cuts the resolver's message now.
#
# Each pattern has a plain-text form and a JSON form: a job's event rows hold the event as JSON text, where a string
# ends at an unescaped quote and an escape is one unit, so a match never runs from one field into the next.
_CREDENTIAL_TEXT_FORMS: dict[str, dict[str, str]] = {
    "text": {
        "step": r"(?:[^e\n]|e(?!nv:[A-Za-z0-9_.-]+ -> none\)))",
        "label": r"[^'\n]*",
    },
    "json": {
        "step": r'(?:[^e"\\\n]|\\.|e(?!nv:[A-Za-z0-9_.-]+ -> none\)))',
        "label": r"""(?:[^'"\\\n]|\\.)*""",
    },
}
#: The words a resolution that found nothing began with, and still does: (1) all of them, (2) the forge or the
#: provider, (3) the repository.
_CREDENTIAL_FORGE_WORDS = (
    r"(no ([a-z0-9_.-]+) credential for '([^'\n]*)': bind one in the registry or set GIT(?:HUB|LAB)_TOKEN)"
)
_CREDENTIAL_MODEL_WORDS = r"(no ([a-z0-9_.-]+) credential for '([^'\n]*)': bind one in the registry)"
_CREDENTIAL_TRACE = r" \(trace: {step}*env:[A-Za-z0-9_.-]+ -> none\)"
#: What is left of a trace a writer cut, to the end of the value (plain text: the two stores that cut hold no JSON).
_CREDENTIAL_TRACE_CUT = r" \(trace: [^\n]*$"
#: What the words end with now, in place of the trace.
_CREDENTIAL_FORGE_SHOWS_WHY = r"\1; GET /credentials/resolve?repo=\3 shows why"
_CREDENTIAL_MODEL_SHOWS_WHY = r"\1; GET /credentials/resolve?repo=\3&role=llm&provider=\2 shows why"
#: The resolver's reasons: ``disabled`` or ``disabled:<reason>`` (``decryption_failed``), ``quarantined:until-<time>``
#: (an ISO time, which ends with a digit) or ``-cleared``, ``decryption_failed``. Each is read whole: never followed by
#: more of itself, so no shorter reading of one can end where a longer one does not; and never followed by the dry run
#: a message names now, so a rewritten message is not read again. (1) the label, (2) the repository.
_CREDENTIAL_PINNED = (
    r"credential '({label})' is pinned for ([^ \t\n'\"\\]+) but "
    r"(?:disabled(?::[a-z_]+)?(?![A-Za-z0-9_:])"
    r"|quarantined:until-(?:cleared(?![A-Za-z0-9_])|[0-9](?:[0-9T:.+-]*[0-9])?(?![0-9T:+-]|\.[0-9]))"
    r"|decryption_failed(?![A-Za-z0-9_]))"
    r"(?!; GET /credentials/resolve\?)"
)
#: At most this many pins are rewritten in one value: a bound on what one row can cost.
_CREDENTIAL_PINS_PER_VALUE = 100
#: Every stored text that held the resolver's failure, as (table, column, the form its text is in: a SQL boolean,
#: true for JSON, the length its writer cuts it at or None). A job's error and its events, the setup proposal that
#: copies its job's error, a healing case's note (an abandoned job's error), and what a watcher tick and a
#: Slop-O-Meter reading store of an exception a forge call raised (``str(exc)[:500]``).
_CREDENTIAL_TEXT_STORES: list[tuple[str, str, str, int | None]] = [
    ("jobs", "error_message", "false", None),
    ("job_logs", '"text"', "stream = 'pipeline'", None),
    ("repo_setup_proposals", "failure", "false", None),
    ("healing_cases", "note", "false", None),
    ("watcher_runs", "detail", "false", 500),
    ("slop_meter_repos", "error", "false", 500),
]


def _credential_text_rewrite_sql() -> str:
    """The SQL that rewrites the resolver's old failure text wherever it was stored (see the patterns above)."""

    def lit(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    def pattern(template: str, form: str) -> str:
        out = template
        for name, value in _CREDENTIAL_TEXT_FORMS[form].items():
            out = out.replace("{" + name + "}", value)
        return lit(out)

    forge_text = pattern(_CREDENTIAL_FORGE_WORDS + _CREDENTIAL_TRACE, "text")
    forge_json = pattern(_CREDENTIAL_FORGE_WORDS + _CREDENTIAL_TRACE, "json")
    model_text = pattern(_CREDENTIAL_MODEL_WORDS + _CREDENTIAL_TRACE, "text")
    model_json = pattern(_CREDENTIAL_MODEL_WORDS + _CREDENTIAL_TRACE, "json")
    forge_cut = lit(_CREDENTIAL_FORGE_WORDS + _CREDENTIAL_TRACE_CUT)
    model_cut = lit(_CREDENTIAL_MODEL_WORDS + _CREDENTIAL_TRACE_CUT)
    forge_why, model_why = lit(_CREDENTIAL_FORGE_SHOWS_WHY), lit(_CREDENTIAL_MODEL_SHOWS_WHY)
    pinned_text, pinned_json = pattern(_CREDENTIAL_PINNED, "text"), pattern(_CREDENTIAL_PINNED, "json")

    def candidate(c: str, cut_at: int | None) -> str:
        """Only rows that can hold one: a seq scan reads them once, and only these reach the function."""
        cut = (
            f" OR (char_length({c}) = {cut_at} AND {c} LIKE '%: bind one in the registry%(trace: %')" if cut_at else ""
        )
        return (
            f"({c} LIKE '%: bind one in the registry%(trace: %env:% -> none)%' "
            f"OR {c} LIKE '%credential ''%'' is pinned for % but %'{cut})"
        )

    updates = []
    for table, column, in_json, cut_at in _CREDENTIAL_TEXT_STORES:
        changed = f"embry0_rewrite_credential_text({column}, {in_json}, {cut_at or 'NULL'})"
        updates.append(
            f"UPDATE {table} SET {column} = {changed}\n"
            f"        WHERE {candidate(column, cut_at)} AND {changed} IS DISTINCT FROM {column};"
        )
    events = "detail::text"
    updates.append(
        f"UPDATE healing_case_events SET detail = embry0_rewrite_credential_text({events}, true, NULL)::jsonb\n"
        f"        WHERE {candidate(events, None)}\n"
        f"        AND embry0_rewrite_credential_text({events}, true, NULL) IS DISTINCT FROM {events};"
    )
    # A rewrite is not an update of the job: its updated_at stays (a paused job's age decides its sandbox's cleanup).
    jobs_update, *other_updates = updates
    return f"""
        CREATE OR REPLACE FUNCTION embry0_rewrite_credential_text(t text, in_json boolean, cut_at integer)
        RETURNS text LANGUAGE plpgsql AS $rewrite$
        DECLARE
            v_out text;
            v_pinned text := CASE WHEN in_json THEN {pinned_json} ELSE {pinned_text} END;
            v_pins text[];
            v_new text[];
            v_found text[];
            v_label text;
            v_repo text;
            v_scope text;
            v_kind text;
            v_provider text;
        BEGIN
            IF t IS NULL THEN
                RETURN NULL;
            END IF;
            v_out := regexp_replace(t, CASE WHEN in_json THEN {forge_json} ELSE {forge_text} END, {forge_why}, 'g');
            v_out := regexp_replace(v_out, CASE WHEN in_json THEN {model_json} ELSE {model_text} END, {model_why}, 'g');
            -- A value its writer cut at cut_at: what is left of a trace that lost its closing step goes with it.
            IF cut_at IS NOT NULL AND char_length(t) = cut_at AND NOT in_json THEN
                v_out := regexp_replace(v_out, {forge_cut}, {forge_why});
                v_out := regexp_replace(v_out, {model_cut}, {model_why});
            END IF;
            -- Each pin the value names, in order: the value is rebuilt from the pieces between them, so each is
            -- replaced exactly once. One pass finds the pins and one the pieces, whatever their number.
            v_pins := ARRAY(SELECT m[1] FROM regexp_matches(v_out, '(' || v_pinned || ')', 'g') AS m);
            IF cardinality(v_pins) > 0 THEN
                v_new := ARRAY[]::text[];
                FOR i IN 1..least(cardinality(v_pins), {_CREDENTIAL_PINS_PER_VALUE}) LOOP
                    v_found := regexp_match(v_pins[i], '^' || v_pinned);
                    v_label := v_found[1];
                    v_repo := v_found[2];
                    IF in_json THEN
                        BEGIN
                            v_label := ('"' || v_label || '"')::json #>> '{{}}';
                        EXCEPTION WHEN others THEN
                            NULL;
                        END;
                    END IF;
                    -- Whose the pinned credential is, as its bindings say now: the repository's own reads as before;
                    -- one its owner pins says so; any other, or one no longer bound, is the deployment's and names
                    -- nothing. Its kind says which dry run shows why.
                    SELECT found.scope, found.kind, found.provider INTO v_scope, v_kind, v_provider FROM (
                        SELECT 1 AS rank, 'repo' AS scope, c.kind, c.provider
                        FROM credential_bindings b JOIN credentials c ON c.id = b.credential_id
                        WHERE b.pinned AND c.label = v_label AND b.scope_kind = 'repo'
                          AND lower(b.scope_value) = lower(v_repo)
                        UNION ALL
                        SELECT 2, 'owner', c.kind, c.provider
                        FROM credential_bindings b JOIN credentials c ON c.id = b.credential_id
                        WHERE b.pinned AND c.label = v_label AND b.scope_kind = 'owner'
                          AND lower(split_part(b.scope_value, ':', 2))
                              = translate(lower(split_part(v_repo, '/', 1)), '-.', '__')
                        UNION ALL
                        SELECT 3, 'deployment', c.kind, c.provider FROM credentials c WHERE c.label = v_label
                        UNION ALL
                        SELECT 4, 'deployment', NULL, NULL
                    ) AS found
                    ORDER BY found.rank, found.kind, found.provider
                    LIMIT 1;
                    v_new := v_new || (
                        CASE v_scope
                            WHEN 'repo' THEN v_pins[i]
                            WHEN 'owner' THEN 'the owner''s credential pinned for ' || v_repo || ' cannot be used'
                            ELSE 'the deployment''s credential pinned for ' || v_repo || ' cannot be used'
                        END
                        || '; GET /credentials/resolve?repo=' || v_repo
                        || CASE WHEN v_kind LIKE 'llm\\_%' THEN '&role=llm&provider=' || v_provider ELSE '' END
                        || ' shows why'
                    );
                END LOOP;
                -- A pin past the bound stays as it is.
                SELECT string_agg(piece.part || coalesce(v_new[piece.n], v_pins[piece.n], ''), '' ORDER BY piece.n)
                INTO v_out
                FROM unnest(regexp_split_to_array(v_out, v_pinned)) WITH ORDINALITY AS piece(part, n);
            END IF;
            -- A store that cuts its values: one the rewrite made longer is cut as its writer cuts the message now.
            IF cut_at IS NOT NULL AND char_length(t) <= cut_at THEN
                v_out := left(v_out, cut_at);
            END IF;
            RETURN v_out;
        END
        $rewrite$;

        ALTER TABLE jobs DISABLE TRIGGER trg_jobs_updated_at;
        {jobs_update}
        ALTER TABLE jobs ENABLE TRIGGER trg_jobs_updated_at;
        {chr(10).join("        " + u for u in other_updates).lstrip()}

        DROP FUNCTION embry0_rewrite_credential_text(text, boolean, integer);
        """


# Each migration is (version, description, sql)
MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "initial schema",
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id          TEXT PRIMARY KEY,
            status          TEXT NOT NULL DEFAULT 'pending',
            repo            TEXT NOT NULL,
            task            TEXT NOT NULL,
            issue_number    INTEGER,
            pipeline_template TEXT,
            pipeline_config JSONB,
            sandbox_profile TEXT,
            total_cost_usd  DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            budget_overrun_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            pr_url          TEXT,
            error_message   TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at      TIMESTAMPTZ,
            finished_at     TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status);
        CREATE INDEX IF NOT EXISTS idx_jobs_repo ON jobs (repo);
        CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs (created_at);

        CREATE TABLE IF NOT EXISTS traces (
            trace_id        TEXT NOT NULL,
            job_id          TEXT NOT NULL REFERENCES jobs(job_id),
            agent_type      TEXT NOT NULL,
            model           TEXT NOT NULL,
            cost_usd        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            duration_ms     INTEGER NOT NULL DEFAULT 0,
            tools_called    JSONB DEFAULT '{}',
            result          TEXT NOT NULL,
            result_summary  TEXT DEFAULT '',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (trace_id)
        );
        CREATE INDEX IF NOT EXISTS idx_traces_job_id ON traces (job_id);

        CREATE TABLE IF NOT EXISTS pipeline_templates (
            id              TEXT PRIMARY KEY,
            name            TEXT NOT NULL UNIQUE,
            graph_definition JSONB NOT NULL,
            agent_models    JSONB DEFAULT '{}',
            sandbox_profile TEXT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS sandbox_profiles (
            name            TEXT PRIMARY KEY,
            base_image      TEXT NOT NULL DEFAULT 'embry0-sandbox:latest',
            additional_packages JSONB DEFAULT '[]',
            setup_commands  JSONB DEFAULT '[]',
            memory          TEXT NOT NULL DEFAULT '8g',
            cpus            TEXT NOT NULL DEFAULT '4',
            pids_limit      INTEGER NOT NULL DEFAULT 256,
            cap_drop        JSONB DEFAULT '["ALL"]',
            cap_add         JSONB DEFAULT '[]',
            security_opt    JSONB DEFAULT '["no-new-privileges"]',
            agent_timeout_seconds INTEGER NOT NULL DEFAULT 300,
            container_timeout_seconds INTEGER NOT NULL DEFAULT 3600,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS context_config (
            id              TEXT PRIMARY KEY,
            scope           TEXT NOT NULL,
            repo            TEXT,
            system_context  TEXT DEFAULT '',
            assistant_context TEXT DEFAULT '',
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_context_scope ON context_config (scope, repo);

        CREATE TABLE IF NOT EXISTS budget_config (
            id              TEXT PRIMARY KEY DEFAULT 'default',
            max_budget_per_job_usd DOUBLE PRECISION NOT NULL DEFAULT 10.0,
            daily_cap_usd   DOUBLE PRECISION NOT NULL DEFAULT 100.0,
            monthly_cap_usd DOUBLE PRECISION NOT NULL DEFAULT 500.0,
            rate_limit_per_author_per_hour INTEGER NOT NULL DEFAULT 5,
            overrun_mode    TEXT NOT NULL DEFAULT 'soft',
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id              BIGSERIAL PRIMARY KEY,
            action          TEXT NOT NULL,
            actor           TEXT NOT NULL DEFAULT 'system',
            details         JSONB DEFAULT '{}',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_audit_created_at ON audit_log (created_at);

        CREATE TABLE IF NOT EXISTS job_logs (
            id              BIGSERIAL PRIMARY KEY,
            job_id          TEXT NOT NULL REFERENCES jobs(job_id),
            agent_id        TEXT,
            stream          TEXT NOT NULL DEFAULT 'stdout',
            text            TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs (job_id);
        """,
    ),
    (
        2,
        "agent definitions, integration config, provider config",
        """
        CREATE TABLE IF NOT EXISTS agent_definitions (
            type            TEXT PRIMARY KEY,
            description     TEXT NOT NULL,
            model           TEXT NOT NULL,
            tools           JSONB DEFAULT '[]',
            skills          JSONB DEFAULT '[]',
            system_prompt   TEXT DEFAULT '',
            is_builtin      BOOLEAN DEFAULT false,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS integration_config (
            id                  TEXT PRIMARY KEY,
            trigger_labels      JSONB DEFAULT '["embry0"]',
            webhook_secret      TEXT DEFAULT '',
            slack_webhook_url   TEXT DEFAULT '',
            telegram_bot_token  TEXT DEFAULT '',
            telegram_chat_id    TEXT DEFAULT '',
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS provider_config (
            id              TEXT PRIMARY KEY,
            provider_mode   TEXT DEFAULT 'anthropic_api',
            model_heavy     TEXT DEFAULT 'claude-opus-4-6',
            model_medium    TEXT DEFAULT 'claude-sonnet-4-6',
            model_light     TEXT DEFAULT 'claude-haiku-4-5',
            default_model   TEXT DEFAULT '',
            api_key_set     BOOLEAN DEFAULT false,
            oauth_token_set BOOLEAN DEFAULT false,
            ollama_base_url TEXT DEFAULT '',
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        -- Seed built-in agents
        INSERT INTO agent_definitions (type, description, model, tools, skills, system_prompt, is_builtin)
        VALUES
            ('triage',
             'Analyzes the issue and configures the optimal pipeline. Assesses complexity, determines confidence, and can request more information or split oversized tasks.',
             'claude-sonnet-4-6', '[]', '[]', '', true),
            ('developer',
             'Implements code changes, manages git operations, and creates pull requests. Uses Claude Code skills for advanced workflows including sub-agent dispatch and worktree management.',
             'claude-opus-4-6', '["Read", "Write", "Edit", "Bash", "Glob", "Grep"]',
             '["superpowers:subagent-driven-development", "superpowers:verification-before-completion"]', '', true),
            ('validator',
             'Validates code changes by running tests, linting, and type checking. Reports pass/fail with detailed findings.',
             'claude-sonnet-4-6', '["Read", "Bash", "Glob", "Grep"]', '[]', '', true),
            ('reviewer',
             'Reviews code changes for correctness, quality, security, and scope. Approves or rejects with feedback.',
             'claude-sonnet-4-6', '["Read", "Glob", "Grep"]', '[]', '', true),
            ('output',
             'Assembles the final job result from all agent outputs. Reports success/failure status, cost, and PR URL.',
             '', '[]', '[]', '', true)
        ON CONFLICT (type) DO NOTHING;

        -- Seed default integration config
        INSERT INTO integration_config (id) VALUES ('default') ON CONFLICT (id) DO NOTHING;

        -- Seed default provider config
        INSERT INTO provider_config (id) VALUES ('default') ON CONFLICT (id) DO NOTHING;
        """,
    ),
    (
        3,
        "add description column to pipeline_templates",
        """
        ALTER TABLE pipeline_templates ADD COLUMN IF NOT EXISTS description TEXT DEFAULT '';
        """,
    ),
    (
        4,
        "Add issues table, issues FK on jobs, issue_id on audit_log",
        """
        CREATE TABLE IF NOT EXISTS issues (
            id              TEXT PRIMARY KEY,
            title           TEXT NOT NULL,
            body            TEXT DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'open',
            priority        TEXT NOT NULL DEFAULT 'medium',
            labels          JSONB NOT NULL DEFAULT '[]',
            repo            TEXT,
            parent_issue_id TEXT REFERENCES issues(id),
            github_number   INTEGER,
            github_url      TEXT,
            github_sync_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            github_synced_at TIMESTAMPTZ,
            created_by      TEXT NOT NULL DEFAULT 'user',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_issues_status ON issues (status);
        CREATE INDEX IF NOT EXISTS idx_issues_priority ON issues (priority);
        CREATE INDEX IF NOT EXISTS idx_issues_repo ON issues (repo);
        CREATE INDEX IF NOT EXISTS idx_issues_parent ON issues (parent_issue_id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_issues_github
            ON issues (repo, github_number) WHERE github_number IS NOT NULL;

        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS issue_id TEXT REFERENCES issues(id);
        CREATE INDEX IF NOT EXISTS idx_jobs_issue_id ON jobs (issue_id);

        ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS issue_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_audit_issue_id ON audit_log (issue_id);
        """,
    ),
    (
        5,
        "Add issue_inputs table for human-in-the-loop questions",
        """
        CREATE TABLE IF NOT EXISTS issue_inputs (
            id              TEXT PRIMARY KEY,
            issue_id        TEXT NOT NULL REFERENCES issues(id),
            job_id          TEXT NOT NULL REFERENCES jobs(job_id),
            asking_node     TEXT NOT NULL DEFAULT 'triage',
            question        TEXT NOT NULL,
            importance      TEXT NOT NULL DEFAULT 'blocking',
            auto_answer     TEXT,
            answer          TEXT,
            answered_by     TEXT,
            telegram_message_id INTEGER,
            status          TEXT NOT NULL DEFAULT 'pending',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            answered_at     TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_issue_inputs_issue_id ON issue_inputs (issue_id);
        CREATE INDEX IF NOT EXISTS idx_issue_inputs_job_id ON issue_inputs (job_id);
        CREATE INDEX IF NOT EXISTS idx_issue_inputs_status ON issue_inputs (status);
        CREATE INDEX IF NOT EXISTS idx_issue_inputs_telegram_msg ON issue_inputs (telegram_message_id)
            WHERE telegram_message_id IS NOT NULL;
        """,
    ),
    (
        6,
        "remove validator/output agents, rename reviewer to review",
        """
        DELETE FROM agent_definitions WHERE type IN ('validator', 'output');
        UPDATE agent_definitions SET type = 'review',
            description = 'Reviews code changes by running tests, linting, type checking, and code review. Returns structured JSON with decision, validation results, and documentation review.',
            tools = '["Read", "Bash", "Glob", "Grep"]'
        WHERE type = 'reviewer';
        """,
    ),
    (
        7,
        "add updated_at to jobs table with auto-update trigger",
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW();

        -- Backfill existing rows: use created_at as initial updated_at
        UPDATE jobs SET updated_at = COALESCE(started_at, created_at) WHERE updated_at IS NULL;

        -- Create trigger function for auto-updating updated_at
        CREATE OR REPLACE FUNCTION update_jobs_updated_at()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = NOW();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        -- Attach trigger to jobs table
        DROP TRIGGER IF EXISTS trg_jobs_updated_at ON jobs;
        CREATE TRIGGER trg_jobs_updated_at
            BEFORE UPDATE ON jobs
            FOR EACH ROW
            EXECUTE FUNCTION update_jobs_updated_at();

        CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs (updated_at);
        """,
    ),
    (
        8,
        "add error_code column to jobs",
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS error_code TEXT;
        CREATE INDEX IF NOT EXISTS idx_jobs_error_code ON jobs (error_code) WHERE error_code IS NOT NULL;
        """,
    ),
    (
        9,
        "add trace_id to jobs and audit_log for cross-span correlation",
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS trace_id TEXT;
        ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS trace_id TEXT;
        CREATE INDEX IF NOT EXISTS idx_jobs_trace_id ON jobs (trace_id) WHERE trace_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_audit_trace_id ON audit_log (trace_id) WHERE trace_id IS NOT NULL;
        """,
    ),
    (
        10,
        "environment tables — global + per-repo env vars with secret masking",
        """
        CREATE TABLE IF NOT EXISTS global_environment (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL,
            var_type    TEXT NOT NULL DEFAULT 'config' CHECK (var_type IN ('config', 'secret')),
            description TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS repo_environment (
            repo        TEXT NOT NULL,
            key         TEXT NOT NULL,
            value       TEXT NOT NULL,
            var_type    TEXT NOT NULL DEFAULT 'config' CHECK (var_type IN ('config', 'secret')),
            description TEXT DEFAULT '',
            required    BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (repo, key)
        );
        CREATE INDEX IF NOT EXISTS idx_repo_environment_repo ON repo_environment (repo);
        """,
    ),
    (
        11,
        "repo_preferences — per-repo sandbox profile + language hints",
        """
        CREATE TABLE IF NOT EXISTS repo_preferences (
            repo             TEXT PRIMARY KEY,
            sandbox_profile  TEXT,
            language_hint    TEXT,
            notes            TEXT DEFAULT '',
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
    ),
    (
        12,
        "pluggable agent execution modes — execution_mode + auth_mode columns",
        """
        ALTER TABLE repo_preferences
            ADD COLUMN IF NOT EXISTS execution_mode TEXT,
            ADD COLUMN IF NOT EXISTS auth_mode TEXT;

        ALTER TABLE agent_definitions
            ADD COLUMN IF NOT EXISTS execution_mode TEXT,
            ADD COLUMN IF NOT EXISTS auth_mode TEXT;
        """,
    ),
    (
        13,
        "drop untouched provider/integration config seed rows so env defaults flow through",
        # Migration #2 seeded provider_config and integration_config with id='default'
        # at the original hardcoded defaults. Those seed rows pin DB state to the
        # hardcoded values and prevent the .env values from being reflected in the
        # Settings UI. Delete the rows IFF every column matches the original seed —
        # that signals the user has not customized anything via the UI.
        # Repos fall back to env-derived defaults whenever the row is absent.
        """
        DELETE FROM provider_config
        WHERE id = 'default'
          AND provider_mode = 'anthropic_api'
          AND model_heavy = 'claude-opus-4-6'
          AND model_medium = 'claude-sonnet-4-6'
          AND model_light = 'claude-haiku-4-5'
          AND COALESCE(default_model, '') = ''
          AND COALESCE(ollama_base_url, '') = ''
          AND api_key_set = false
          AND oauth_token_set = false;

        DELETE FROM integration_config
        WHERE id = 'default'
          AND trigger_labels = '["embry0"]'::jsonb
          AND COALESCE(webhook_secret, '') = ''
          AND COALESCE(slack_webhook_url, '') = ''
          AND COALESCE(telegram_bot_token, '') = ''
          AND COALESCE(telegram_chat_id, '') = '';
        """,
    ),
    (
        14,
        "bump default developer agent model to claude-opus-4-7",
        # Migration #2 seeded the developer agent_definitions row with
        # claude-opus-4-6. Now that 4-7 is GA we want new installs (and any
        # existing install that hasn't customized this row) to use it.
        # Only update IFF the model is still at the original seed value, so
        # users who explicitly chose a different model are not clobbered.
        """
        UPDATE agent_definitions
        SET model = 'claude-opus-4-7'
        WHERE type = 'developer'
          AND model = 'claude-opus-4-6'
          AND is_builtin = true;
        """,
    ),
    (
        15,
        "FK ON DELETE policies — CASCADE for child rows, SET NULL for soft references",
        # Redefine every FK with an explicit ON DELETE clause.
        # Policy:
        #   CASCADE  — child rows are owned by their parent; delete together.
        #   SET NULL — child rows can survive parent deletion (soft reference).
        #
        # Not FKs (soft references, intentionally):
        #   audit_log.issue_id — audit must outlive any deleted entity; no FK by design.
        #   audit_log.trace_id — same audit-trail rationale.
        """
        -- traces.job_id: CASCADE (traces are owned by their job)
        ALTER TABLE traces DROP CONSTRAINT IF EXISTS traces_job_id_fkey;
        ALTER TABLE traces ADD CONSTRAINT traces_job_id_fkey
            FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE;

        -- job_logs.job_id: CASCADE (logs are owned by their job)
        ALTER TABLE job_logs DROP CONSTRAINT IF EXISTS job_logs_job_id_fkey;
        ALTER TABLE job_logs ADD CONSTRAINT job_logs_job_id_fkey
            FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE;

        -- issue_inputs.issue_id: CASCADE (inputs are owned by their issue)
        ALTER TABLE issue_inputs DROP CONSTRAINT IF EXISTS issue_inputs_issue_id_fkey;
        ALTER TABLE issue_inputs ADD CONSTRAINT issue_inputs_issue_id_fkey
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE;

        -- issue_inputs.job_id: CASCADE (inputs are owned by their job)
        ALTER TABLE issue_inputs DROP CONSTRAINT IF EXISTS issue_inputs_job_id_fkey;
        ALTER TABLE issue_inputs ADD CONSTRAINT issue_inputs_job_id_fkey
            FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE;

        -- jobs.issue_id: SET NULL (jobs survive issue deletion)
        ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_issue_id_fkey;
        ALTER TABLE jobs ADD CONSTRAINT jobs_issue_id_fkey
            FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE SET NULL;

        -- issues.parent_issue_id: SET NULL (children survive parent deletion)
        ALTER TABLE issues DROP CONSTRAINT IF EXISTS issues_parent_issue_id_fkey;
        ALTER TABLE issues ADD CONSTRAINT issues_parent_issue_id_fkey
            FOREIGN KEY (parent_issue_id) REFERENCES issues(id) ON DELETE SET NULL;

        -- audit_log.issue_id: soft reference — no FK by design (audit outlives entities)
        -- audit_log.trace_id: soft reference — no FK by design (audit outlives entities)
        """,
    ),
    (
        16,
        "performance indexes — GIN on labels/title/body, composite on job_logs+traces",
        # Note: CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
        # The migration runner wraps each migration in conn.transaction(), so
        # CONCURRENTLY is intentionally omitted. Plain CREATE INDEX takes a
        # ShareLock briefly but is correct on embry0's dataset sizes.
        """
        CREATE EXTENSION IF NOT EXISTS pg_trgm;

        -- GIN index for labels JSONB containment queries (issues.labels @> $1::jsonb)
        CREATE INDEX IF NOT EXISTS idx_issues_labels_gin
            ON issues USING GIN (labels);

        -- Trigram GIN indexes for ILIKE full-text search on title and body
        CREATE INDEX IF NOT EXISTS idx_issues_title_trgm
            ON issues USING GIN (title gin_trgm_ops);
        CREATE INDEX IF NOT EXISTS idx_issues_body_trgm
            ON issues USING GIN (body gin_trgm_ops);

        -- Composite index for log replay cursor query:
        --   WHERE job_id=$1 AND id > $2 ORDER BY id ASC LIMIT $3
        CREATE INDEX IF NOT EXISTS idx_job_logs_job_id_id
            ON job_logs (job_id, id);

        -- Composite indexes for trace filtering by agent_type and result
        CREATE INDEX IF NOT EXISTS idx_traces_job_agent
            ON traces (job_id, agent_type);
        CREATE INDEX IF NOT EXISTS idx_traces_job_result
            ON traces (job_id, result);
        """,
    ),
    (
        17,
        "unify trace_id prefix from trace- to trc- in traces table",
        # traces.trace_id rows created before this migration use the 'trace-' prefix.
        # jobs.trace_id and audit_log.trace_id have always used 'trc-'.
        # Standardise on 'trc-' so all IDs in the system follow the same convention.
        # Idempotent: rows already starting with 'trc-' do not match the LIKE clause.
        """
        UPDATE traces
           SET trace_id = REPLACE(trace_id, 'trace-', 'trc-')
         WHERE trace_id LIKE 'trace-%';
        """,
    ),
    (
        18,
        "sandbox_profiles — QA agent foundation columns",
        # description: human-readable text shown in /sandboxes UI
        # dind_enabled: when true, sandbox gets DOCKER_HOST + DinD certs mounted
        # idle_timeout_seconds: kill the sandbox if no agent activity for this long (default 600)
        # extra_networks: extra docker networks to join in addition to sandbox-restricted (jsonb array)
        # env_defaults: profile-level env-var defaults (non-secret, jsonb object)
        # is_builtin: marks profiles seeded by embry0; UI hides destructive ops on these
        """
        ALTER TABLE sandbox_profiles
            ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS dind_enabled BOOLEAN NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS idle_timeout_seconds INTEGER NOT NULL DEFAULT 600,
            ADD COLUMN IF NOT EXISTS extra_networks JSONB NOT NULL DEFAULT '[]'::jsonb,
            ADD COLUMN IF NOT EXISTS env_defaults JSONB NOT NULL DEFAULT '{}'::jsonb,
            ADD COLUMN IF NOT EXISTS is_builtin BOOLEAN NOT NULL DEFAULT false;
        """,
    ),
    (
        19,
        "env tables — scope column for app/qa segregation",
        # scope='app' is injected into every sandbox; scope='qa' only when pipeline=qa
        # or the issue→PR job's qa-state has needs_qa=true. Enforced at sandbox
        # injection time in workflows/issue_to_pr/nodes.py.
        """
        ALTER TABLE global_environment
            ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'app'
                CHECK (scope IN ('app', 'qa'));
        ALTER TABLE repo_environment
            ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'app'
                CHECK (scope IN ('app', 'qa'));
        CREATE INDEX IF NOT EXISTS idx_global_env_scope ON global_environment (scope);
        CREATE INDEX IF NOT EXISTS idx_repo_env_scope ON repo_environment (repo, scope);
        """,
    ),
    (
        20,
        "agent_definitions — mcp_servers JSONB column for MCP-aware agents",
        # The QA agent needs to launch the Playwright MCP server. BUILTIN_SEED
        # already declares mcp_servers; this migration makes the DB schema
        # accept it. Default '{}' so legacy rows are unaffected.
        """
        ALTER TABLE agent_definitions
            ADD COLUMN IF NOT EXISTS mcp_servers JSONB NOT NULL DEFAULT '{}'::jsonb;
        """,
    ),
    (
        21,
        "issues — notification_channels JSONB column (which channels get agent questions)",
        # Per-issue list of channels (dashboard / telegram / github) to dispatch
        # agent ask-user questions to. Default ["dashboard"] preserves existing
        # behavior — every legacy row keeps the dashboard form as its sole
        # channel. Subsequent code (Tasks 4/5) reads this as a list of strings.
        """
        ALTER TABLE issues
            ADD COLUMN IF NOT EXISTS notification_channels JSONB
                NOT NULL DEFAULT '["dashboard"]'::jsonb;
        """,
    ),
    (
        22,
        "issue_inputs — add skipped_by/skipped_at audit columns for /skip directive",
        # The inbound dispatcher (Plan B Task 2) introduces a `skip(input_id,
        # skipped_by)` repository method that mirrors `answer()`. The status
        # column is plain TEXT (no CHECK), so 'skipped' is already a legal
        # value — but we need audit columns to record who skipped and when.
        """
        ALTER TABLE issue_inputs
            ADD COLUMN IF NOT EXISTS skipped_by TEXT;
        ALTER TABLE issue_inputs
            ADD COLUMN IF NOT EXISTS skipped_at TIMESTAMPTZ;
        """,
    ),
    (
        23,
        "agent_sessions — per-(job, agent) conversation state for resume continuity",
        # Plan C Task 1. Stores SDK conversation state so a paused agent
        # (ask-user interrupt) can resume from exactly where it left off
        # instead of being re-launched fresh with prior turns stitched into
        # a prompt addendum. Two persistence formats live side-by-side:
        #   anthropic_api mode → messages JSONB (full message history)
        #   claude_max mode    → session_id + session_blob (CLI session file)
        # ON DELETE CASCADE so sessions die with their parent job.
        # UNIQUE (job_id, agent_type) — one session per (job, agent) pair.
        # Index on job_id supports the upcoming delete_for_job(job_id) path.
        """
        CREATE TABLE IF NOT EXISTS agent_sessions (
            id           text PRIMARY KEY,
            job_id       text NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            agent_type   text NOT NULL,
            mode         text NOT NULL,
            session_id   text NULL,
            messages     jsonb NULL,
            session_blob bytea NULL,
            last_turn_at timestamptz NOT NULL DEFAULT now(),
            created_at   timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT agent_sessions_job_id_agent_type_key UNIQUE (job_id, agent_type)
        );
        CREATE INDEX IF NOT EXISTS idx_agent_sessions_job ON agent_sessions(job_id);
        """,
    ),
    (
        24,
        "qa_app_results — per-app QA outcomes for multi-app monorepo runs",
        """
        CREATE EXTENSION IF NOT EXISTS pgcrypto;

        CREATE TABLE IF NOT EXISTS qa_app_results (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            job_id          TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            app_name        TEXT NOT NULL,
            status          TEXT NOT NULL CHECK (status IN (
                'passed','qa_failure','e2e_failure','boot_failure',
                'ready_check_failed','infra_failure','skipped'
            )),
            started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            duration_ms     INTEGER NOT NULL DEFAULT 0,
            cache_hits      JSONB NOT NULL DEFAULT '{}'::jsonb,
            trace_url       TEXT,
            failure_summary TEXT,
            raw_result      JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_app_results_job_app
            ON qa_app_results (job_id, app_name);

        CREATE INDEX IF NOT EXISTS ix_qa_app_results_job
            ON qa_app_results (job_id);

        CREATE INDEX IF NOT EXISTS ix_qa_app_results_status
            ON qa_app_results (status);
        """,
    ),
    (
        25,
        "qa_app_results — extend status CHECK to include 'inconclusive'",
        """
        ALTER TABLE qa_app_results
            DROP CONSTRAINT IF EXISTS qa_app_results_status_check;
        ALTER TABLE qa_app_results
            ADD CONSTRAINT qa_app_results_status_check CHECK (status IN (
                'passed','qa_failure','e2e_failure','boot_failure',
                'ready_check_failed','infra_failure','inconclusive','skipped'
            ));
        """,
    ),
    (
        26,
        "qa_image_tags — pre-baked sandbox image registry per repo",
        """
        CREATE TABLE IF NOT EXISTS qa_image_tags (
            id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            repo            TEXT NOT NULL,
            image_tag       TEXT NOT NULL,
            lockfile_sha    TEXT NOT NULL,
            built_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            built_by        TEXT NOT NULL DEFAULT 'manual',
            is_active       BOOLEAN NOT NULL DEFAULT true,
            metadata        JSONB NOT NULL DEFAULT '{}'::jsonb
        );

        CREATE INDEX IF NOT EXISTS ix_qa_image_tags_repo_active
            ON qa_image_tags (repo, is_active, built_at DESC);

        CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_image_tags_repo_lockfile
            ON qa_image_tags (repo, lockfile_sha);
        """,
    ),
    (
        27,
        "qa_volume_state — shared-volume warmth tracking per (repo, scope)",
        """
        CREATE TABLE IF NOT EXISTS qa_volume_state (
            id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            scope               TEXT NOT NULL CHECK (scope IN ('per-job','per-repo','per-org')),
            scope_key           TEXT NOT NULL,
            volume_name         TEXT NOT NULL,
            last_warmed_sha     TEXT,
            last_warmed_at      TIMESTAMPTZ,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_volume_state_scope
            ON qa_volume_state (scope, scope_key);
        """,
    ),
    (
        28,
        "qa_app_results — boot_phase JSONB for per-sub-task boot drilldown",
        # Phase 5A: surface ready_check failed_checks + dev-server stdout tail
        # in the dashboard. Populated by collect_artifacts_node when the boot
        # phase did not pass; NULL on legacy rows and on the passed path.
        """
        ALTER TABLE qa_app_results
            ADD COLUMN IF NOT EXISTS boot_phase JSONB NULL;
        COMMENT ON COLUMN qa_app_results.boot_phase IS
            '{outcome, attempts, duration_ms, failed_checks: [str], boot_stdout_tail: str} populated by collect_artifacts_node when boot_outcome != "passed". NULL otherwise.';
        """,
    ),
    (
        29,
        "qa_run_metadata — affected-set + diff snapshot per QA run",
        # Phase 5D: persist the run-level affected-set decision so the dashboard
        # can show which apps ran vs were skipped, what files drove the decision,
        # and (eventually) the dep graph that produced it. One row per QA run,
        # written by qa_orchestrator_node after fan-out resolves.
        """
        CREATE TABLE IF NOT EXISTS qa_run_metadata (
            job_id          TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
            apps_to_qa      TEXT[] NOT NULL,
            apps_skipped    TEXT[] NOT NULL,
            force_all_apps  BOOLEAN NOT NULL,
            changed_files   TEXT[] NOT NULL DEFAULT '{}',
            base_branch     TEXT NOT NULL DEFAULT '',
            dep_graph       JSONB NOT NULL DEFAULT '[]',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE qa_run_metadata IS
            'Run-level affected-set + diff metadata captured by qa_orchestrator_node. One row per QA run.';
        """,
    ),
    (
        30,
        "recast legacy JSON-string-scalar JSONB rows to real JSONB objects",
        # Pre-fix bug: the asyncpg JSONB codec calls json.dumps() once on every
        # parameter; several QA repos ALSO called json.dumps() before passing
        # the value to a $N::jsonb parameter. Postgres parsed the resulting
        # double-encoded string and stored it as a JSONB string scalar
        # (jsonb_typeof = 'string') — so server-side ->> / -> operators saw a
        # string, not the inner object, and silently returned NULL.
        #
        # The codec + repo upserts have been fixed (codec encodes once; repos
        # pass Python objects). This migration recasts any rows still in the
        # broken shape to the correct shape via ``(col #>> '{}')::jsonb``,
        # which extracts the JSON value as text and reparses as JSONB.
        #
        # Idempotent: ``WHERE jsonb_typeof(col) = 'string'`` makes re-runs a
        # no-op once the data has been migrated.
        """
        UPDATE qa_app_results
           SET cache_hits = (cache_hits #>> '{}')::jsonb
         WHERE jsonb_typeof(cache_hits) = 'string';

        UPDATE qa_app_results
           SET raw_result = (raw_result #>> '{}')::jsonb
         WHERE jsonb_typeof(raw_result) = 'string';

        UPDATE qa_app_results
           SET boot_phase = (boot_phase #>> '{}')::jsonb
         WHERE boot_phase IS NOT NULL
           AND jsonb_typeof(boot_phase) = 'string';

        UPDATE qa_image_tags
           SET metadata = (metadata #>> '{}')::jsonb
         WHERE jsonb_typeof(metadata) = 'string';

        UPDATE qa_run_metadata
           SET dep_graph = (dep_graph #>> '{}')::jsonb
         WHERE jsonb_typeof(dep_graph) = 'string';
        """,
    ),
    (
        31,
        "qa_workspace_provider_overrides — per-repo dashboard-set provider config",
        # Phase 5G: operators can override .embry0/qa.yaml's workspace_provider
        # section per-repo from the dashboard admin UI. When a row exists for a
        # repo, the orchestrator prefers it over the file-based config; when it
        # doesn't, the file-based config flows through unchanged.
        """
        CREATE TABLE IF NOT EXISTS qa_workspace_provider_overrides (
            repo            TEXT PRIMARY KEY,
            provider_type   TEXT NOT NULL,
            config          JSONB NOT NULL,
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        COMMENT ON TABLE qa_workspace_provider_overrides IS
            'Per-repo workspace_provider overrides set via the dashboard admin UI. When a row exists, the orchestrator prefers it over the .embry0/qa.yaml workspace_provider section.';
        """,
    ),
    (
        32,
        "qa_run_metadata — head_sha column for flake-heatmap aggregation",
        # Phase 5F: persist the orchestrator's resolved head_sha so the
        # flake-heatmap aggregator can detect status changes between
        # consecutive runs on the SAME workspace head. Empty string default
        # keeps legacy rows valid (they predate the column); the
        # flake_window query filters them out via head_sha != ''.
        """
        ALTER TABLE qa_run_metadata
            ADD COLUMN IF NOT EXISTS head_sha TEXT NOT NULL DEFAULT '';
        COMMENT ON COLUMN qa_run_metadata.head_sha IS
            'Git SHA of the workspace head when the QA run started. Empty string for legacy rows that predate this column. Used by flake-heatmap aggregation in Phase 5F.';
        """,
    ),
    (
        33,
        "pipeline_templates — is_builtin flag for canonical seed pipelines",
        # Mirrors the sandbox_profiles pattern: builtin templates are upserted
        # at orchestrator startup and identified by is_builtin=true so the UI
        # can badge them and the API can refuse non-seed deletes/edits to them.
        #
        # Numbered last (33) intentionally: this migration came from `main`
        # and collided with the branch's v24 (qa_app_results). Appending it
        # as the highest version keeps every branch migration at its
        # original number, so the version-pinned migration tests (e.g.
        # test_migration_30 = the legacy-JSONB recast) stay valid.
        """
        ALTER TABLE pipeline_templates
            ADD COLUMN IF NOT EXISTS is_builtin BOOLEAN NOT NULL DEFAULT FALSE;
        """,
    ),
    (
        34,
        "jobs — make repo nullable + add context JSONB for non-code jobs",
        # Repo becomes optional; a job's context is a typed object
        # (git|http|local|none). Existing rows are all git, so backfill their
        # context from repo. New non-git jobs write context directly and leave
        # repo NULL.
        """
        ALTER TABLE jobs ALTER COLUMN repo DROP NOT NULL;
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS context JSONB;
        UPDATE jobs
            SET context = jsonb_build_object('type', 'git', 'repo', repo)
            WHERE context IS NULL AND repo IS NOT NULL;
        COMMENT ON COLUMN jobs.context IS
            'Typed job context (git|http|local|none). NULL only for pre-migration rows with a NULL repo, which never existed before this migration.';
        """,
    ),
    (
        35,
        "jobs — current_stage column for live pipeline-stage surfacing",
        # Live Console board (2026-07-08 design): the executor persists the
        # workflow's current_stage on the jobs row at each node transition so
        # the board can render a stage badge from the poll alone — no WS or
        # log fetch per job, and the board stays correct when a WS drops.
        # Nullable by design: legacy rows (and jobs that never streamed a
        # stage) stay NULL and the API tolerates that.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS current_stage TEXT;
        COMMENT ON COLUMN jobs.current_stage IS
            'Latest workflow current_stage observed by the executor stream (e.g. triage_complete, review_passed). NULL for rows that predate this column.';
        """,
    ),
    (
        36,
        "sandbox_profiles — extra_hosts for deployed-target QA (EMB-28)",
        # extra_hosts: hostname -> IP map emitted as --add-host flags at sandbox
        # create. Lets a browser-capable sandbox on sandbox-internet reach an
        # externally deployed app by its real vhost name (DinD NAT is by-IP
        # only; Docker DNS cannot resolve host/LAN names from nested
        # sandboxes). The 'dind' alias stays orchestrator-owned and cannot be
        # overridden from a profile.
        """
        ALTER TABLE sandbox_profiles
            ADD COLUMN IF NOT EXISTS extra_hosts JSONB NOT NULL DEFAULT '{}'::jsonb;
        """,
    ),
    (
        37,
        "qa_run_metadata — conditional_groups for relevance-gated criteria (EMB-39)",
        # Which conditional acceptance-criteria groups fired on this run and
        # why, so the dashboard's affected-set view can show the relevance
        # decision alongside the diff that drove it. Default [] keeps legacy
        # rows valid.
        """
        ALTER TABLE qa_run_metadata
            ADD COLUMN IF NOT EXISTS conditional_groups JSONB NOT NULL DEFAULT '[]'::jsonb;
        COMMENT ON COLUMN qa_run_metadata.conditional_groups IS
            'EMB-39: [{"name": str, "source": "matched"|"forced", "apps": [str]}] conditional acceptance-criteria groups applied to the run. [] for legacy rows and runs with no fired groups.';
        """,
    ),
    (
        38,
        "traces — per-run token usage columns (EMB-35)",
        # Token-level observability: the CLI's ResultMessage.usage exposes
        # input/output plus cache read/creation token counts, which the
        # executor previously dropped after emitting a transient cost_update
        # stream event. Persisting them per trace makes per-phase token cost
        # and cache-hit rate measurable (the EMB-35 success metric). DEFAULT 0
        # keeps legacy rows valid; 0 on a legacy row means "not recorded",
        # not "free".
        """
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS input_tokens BIGINT NOT NULL DEFAULT 0;
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS output_tokens BIGINT NOT NULL DEFAULT 0;
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS cache_read_tokens BIGINT NOT NULL DEFAULT 0;
        ALTER TABLE traces ADD COLUMN IF NOT EXISTS cache_creation_tokens BIGINT NOT NULL DEFAULT 0;
        COMMENT ON COLUMN traces.input_tokens IS
            'EMB-35: non-cached input tokens from ResultMessage.usage.input_tokens. 0 for rows that predate this column.';
        COMMENT ON COLUMN traces.output_tokens IS
            'EMB-35: output tokens from ResultMessage.usage.output_tokens. 0 for rows that predate this column.';
        COMMENT ON COLUMN traces.cache_read_tokens IS
            'EMB-35: prompt-cache read tokens (usage.cache_read_input_tokens). 0 for rows that predate this column.';
        COMMENT ON COLUMN traces.cache_creation_tokens IS
            'EMB-35: prompt-cache creation tokens (usage.cache_creation_input_tokens). 0 for rows that predate this column.';
        """,
    ),
    (
        39,
        "issue_inputs — nullable issue_id for issue-less jobs (EMB-43)",
        # Direct POST /jobs runs dispatch with issue_id=None by design, but
        # any agent question crashed the whole workflow on this NOT NULL.
        # Rows keep job_id (already indexed); NULL issue_id = issue-less job.
        """
        ALTER TABLE issue_inputs ALTER COLUMN issue_id DROP NOT NULL;
        """,
    ),
    (
        40,
        "issues — linear_identifier + linear_issue_id for the Linear trigger (EMB-47)",
        # Linear-webhook-dispatched issues carry their source ticket so
        # redelivered/label-churn webhooks dedupe (partial unique index) and
        # the write-back channel knows which Linear issue to comment on.
        # linear_issue_id is Linear's UUID (needed by the commentCreate
        # mutation); linear_identifier is the human key (EMB-48).
        """
        ALTER TABLE issues ADD COLUMN IF NOT EXISTS linear_identifier TEXT;
        ALTER TABLE issues ADD COLUMN IF NOT EXISTS linear_issue_id TEXT;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_issues_linear_identifier
            ON issues (linear_identifier) WHERE linear_identifier IS NOT NULL;
        """,
    ),
    (
        41,
        "repo_preferences — per-repo git author identity override (EMB-51)",
        # NULL = fall back to the branding default (env-overridable). Set when
        # a target org's push rules reject the default identity's email.
        """
        ALTER TABLE repo_preferences
            ADD COLUMN IF NOT EXISTS git_author_name TEXT,
            ADD COLUMN IF NOT EXISTS git_author_email TEXT;
        """,
    ),
    (
        42,
        "jobs.job_kind + pipeline_templates.default_for_kind (RAV-601)",
        # job_kind: triage's classification (code/research/analysis/ops),
        # mirrored from state for dashboard filtering. default_for_kind: at
        # most one template per kind serves as that kind's default route
        # (partial unique index enforces the at-most-one).
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS job_kind TEXT;
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS result_summary TEXT;
        ALTER TABLE pipeline_templates ADD COLUMN IF NOT EXISTS default_for_kind TEXT;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_templates_default_kind
            ON pipeline_templates (default_for_kind) WHERE default_for_kind IS NOT NULL;
        """,
    ),
    (
        43,
        "deliverables — typed job outputs beyond the PR (RAV-603)",
        # One row per deliverable a job produced. type vocabulary:
        #   pr       → url points at the pull request (code kinds)
        #   report   → content holds the markdown deliverable (research/
        #              analysis/ops via finalize_output)
        #   artifact → storage_bucket/storage_key locate the file in MinIO
        #              (files the agent left in /workspace/deliverables/)
        #   message  → content holds a short free-text answer
        # jobs.result_summary stays as a denormalized convenience for list
        # views / completion comments; this table is the real model.
        # ON DELETE CASCADE so deliverables die with their parent job.
        """
        CREATE TABLE IF NOT EXISTS deliverables (
            id             TEXT PRIMARY KEY,
            job_id         TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            type           TEXT NOT NULL CHECK (type IN ('pr', 'report', 'artifact', 'message')),
            title          TEXT NOT NULL DEFAULT '',
            content        TEXT,
            url            TEXT,
            storage_bucket TEXT,
            storage_key    TEXT,
            media_type     TEXT,
            size_bytes     BIGINT,
            metadata       JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_deliverables_job ON deliverables (job_id);
        """,
    ),
    (
        44,
        "watcher_runs — audit trail for the log-watcher/proposer (RAV-657)",
        # One row per watcher tick. action vocabulary:
        #   skipped_quiet     → matching log volume below the minimum
        #   skipped_backlog   → open-proposal cap reached, tick not run
        #   skipped_duplicate → analysis produced a proposal we already filed
        #   no_issue          → analysis ran, agent found nothing ticket-worthy
        #   proposed          → draft Linear ticket filed + human pinged
        #   error             → the tick itself failed (detail column)
        # fingerprint dedups proposals across ticks (normalized title hash);
        # linear_issue_identifier records the filed draft (e.g. RAV-1099).
        """
        CREATE TABLE IF NOT EXISTS watcher_runs (
            id                       TEXT PRIMARY KEY,
            window_start             TIMESTAMPTZ NOT NULL,
            window_end               TIMESTAMPTZ NOT NULL,
            log_lines                INTEGER NOT NULL DEFAULT 0,
            action                   TEXT NOT NULL,
            detail                   TEXT,
            job_id                   TEXT,
            fingerprint              TEXT,
            linear_issue_identifier  TEXT,
            created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_watcher_runs_created ON watcher_runs (created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_watcher_runs_fingerprint ON watcher_runs (fingerprint)
            WHERE fingerprint IS NOT NULL;
        """,
    ),
    (
        45,
        "integration_config — outbound notification webhook url + secret (RAV-1052)",
        # Target for the WebhookNotifier's signed event POSTs (job.completed/
        # job.failed, watcher.proposed, agent.question). Dashboard-editable
        # via PUT /config/integrations; WEBHOOK_NOTIFY_* env vars act as the
        # fallback when the row fields are empty.
        """
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS webhook_notify_url TEXT DEFAULT '';
        ALTER TABLE integration_config ADD COLUMN IF NOT EXISTS webhook_notify_secret TEXT DEFAULT '';
        """,
    ),
    (
        46,
        "deploy_runs — audit trail for the post-merge auto-deployer (RAV-658)",
        # One row per finished deploy attempt. status vocabulary:
        #   deployed        → remote deploy + health checks all green
        #   deploy_failed   → the remote deploy script exited nonzero
        #   health_failed   → deploy succeeded but a post-deploy health URL failed
        #   checks_failed   → a required CI check concluded unsuccessfully
        #   checks_timeout  → required checks not green within the gate window
        #   error           → deployer-internal failure (check-run lookup, etc.)
        #   skipped         → repo not configured / deployer disabled
        # trigger: webhook (PR merged) | manual (POST /deploy/{repo}).
        """
        CREATE TABLE IF NOT EXISTS deploy_runs (
            id               TEXT PRIMARY KEY,
            repo             TEXT NOT NULL,
            status           TEXT NOT NULL,
            trigger          TEXT NOT NULL,
            detail           TEXT,
            pr_number        INTEGER,
            head_sha         TEXT,
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_deploy_runs_created ON deploy_runs (created_at DESC);
        """,
    ),
    (
        47,
        "drop deploy_runs — the RAV-658 auto-deployer is removed",
        # The post-merge auto-deployer is retired in favor of a registry-pull +
        # watchtower deploy on the target host. Migration 46 stays in the list
        # (ledger membership: existing DBs have it applied); this drop runs on
        # both old DBs (real drop) and fresh installs (46 creates, 47 drops —
        # harmless churn once, nothing thereafter).
        """
        DROP TABLE IF EXISTS deploy_runs;
        """,
    ),
    (
        48,
        "watcher briefing pack — verdict rationale + known-benign pattern registry (RAV-1138)",
        # rationale: the WHY behind every tick verdict (incl. no_issue), so
        # future ticks see reasoning, not just titles. watcher_known_patterns:
        # per-repo registry of patterns judged benign — deliberately NOT
        # age-windowed like watcher_runs, or recurring noise re-alerts after
        # the 7-day age-out. Rows are upserted by fingerprint; occurrences
        # tracks how often the agent re-confirmed the pattern.
        """
        ALTER TABLE watcher_runs ADD COLUMN IF NOT EXISTS rationale TEXT;
        CREATE TABLE IF NOT EXISTS watcher_known_patterns (
            fingerprint TEXT PRIMARY KEY,
            repo        TEXT,
            summary     TEXT NOT NULL,
            first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            occurrences INTEGER NOT NULL DEFAULT 1
        );
        """,
    ),
    (
        49,
        "users table — SSO identity mirror + session control (RAV-1056 Phase A)",
        # JIT-populated at /auth/callback. Roles stay Auth0-owned; `tier` is a
        # cache of the last login's fold. `disabled` is an embry0-side deny
        # independent of Auth0 roles; `session_epoch` makes stateless session
        # cookies revocable (cookie carries the epoch it was minted under —
        # bumping the column force-logs-out that user). No FKs by design,
        # matching the audit_log philosophy.
        """
        CREATE TABLE IF NOT EXISTS users (
            id             TEXT PRIMARY KEY,
            auth0_sub      TEXT NOT NULL UNIQUE,
            email          TEXT NOT NULL,
            name           TEXT NOT NULL DEFAULT '',
            tier           TEXT NOT NULL DEFAULT 'none'
                           CHECK (tier IN ('none', 'operator', 'admin')),
            disabled       BOOLEAN NOT NULL DEFAULT FALSE,
            session_epoch  INTEGER NOT NULL DEFAULT 1,
            login_count    INTEGER NOT NULL DEFAULT 0,
            first_login_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_login_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_lower ON users (LOWER(email));
        """,
    ),
    (
        50,
        "api_keys table — per-user + service API keys (RAV-1056 Phase B)",
        # user_id NULL = service key (context-proxy, a chat relay). key_hash is
        # sha256 hex of the full token; the plaintext is shown exactly once
        # at mint. No FK to users by design (house audit philosophy) — a
        # deleted/disabled owner is enforced at validation time instead.
        """
        CREATE TABLE IF NOT EXISTS api_keys (
            id           TEXT PRIMARY KEY,
            user_id      TEXT,
            name         TEXT NOT NULL,
            key_hash     TEXT NOT NULL UNIQUE,
            prefix       TEXT NOT NULL,
            scope        TEXT NOT NULL CHECK (scope IN ('read', 'operate', 'admin')),
            created_by   TEXT NOT NULL DEFAULT '',
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at   TIMESTAMPTZ,
            last_used_at TIMESTAMPTZ,
            revoked_at   TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys (user_id);
        """,
    ),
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


def _messages_of(version: int) -> Callable[[Any, Any], None]:
    """A log listener that logs each message a migration raises (``RAISE WARNING`` or ``NOTICE``) as
    ``migration_message``: a WARNING at warning level, anything else at info, naming the migration."""

    def log(_connection: Any, message: Any) -> None:
        severity = str(getattr(message, "severity", "") or "")
        emit = logger.warning if severity == "WARNING" else logger.info
        emit("migration_message", version=version, severity=severity, message=str(getattr(message, "message", "")))

    return log


async def run_migrations(db: DatabasePool) -> None:
    """Run all pending migrations, serialised across processes.

    Concurrent callers queue on a session-level advisory lock; see this
    module's docstring for why the lock is session-scoped rather than
    transaction-scoped.
    """
    if db.pool is None:
        raise RuntimeError("Call db.connect() first")

    async with db.pool.acquire() as conn:
        # Lock first — before the ledger table exists. Two concurrent
        # CREATE TABLE IF NOT EXISTS statements race inside pg_type and one
        # of them raises a duplicate-key error, so even that is not safe to
        # run unserialised.
        #
        # The acquisition runs as a task so the threshold can be logged while
        # it is still blocked: a post-hoc duration would only surface once the
        # stall was over, which is exactly when nobody needs it any more.
        started = time.monotonic()
        acquisition = asyncio.ensure_future(conn.execute("SELECT pg_advisory_lock($1)", MIGRATIONS_ADVISORY_LOCK_KEY))
        done, _ = await asyncio.wait({acquisition}, timeout=LOCK_WAIT_LOG_THRESHOLD_SECONDS)
        if not done:
            logger.info("migrations_lock_waiting", lock_key=MIGRATIONS_ADVISORY_LOCK_KEY)
        await acquisition
        waited_seconds = time.monotonic() - started
        logger.info(
            "migrations_lock_acquired",
            lock_key=MIGRATIONS_ADVISORY_LOCK_KEY,
            waited_seconds=round(waited_seconds, 3),
        )

        try:
            # Create migrations tracking table
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS embry0_migrations (
                    version INTEGER PRIMARY KEY,
                    description TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # Read the applied set under the lock, so a runner that queued
            # behind another one sees the winner's work and skips it.
            #
            # Track by set membership, not just the max applied version — a
            # branch-merge can land a migration numbered below the
            # already-applied max, and comparing against MAX() alone would
            # silently skip it forever with no error (see migration 33's
            # renumber-to-top fix).
            applied = {row["version"] for row in await conn.fetch("SELECT version FROM embry0_migrations")}

            for version, description, sql in MIGRATIONS:
                if version in applied:
                    continue
                logger.info("migration_applying", version=version, description=description)
                listener = _messages_of(version)
                conn.add_log_listener(listener)
                try:
                    async with conn.transaction():
                        await conn.execute(sql)
                        await conn.execute(
                            "INSERT INTO embry0_migrations (version, description) VALUES ($1, $2)",
                            version,
                            description,
                        )
                finally:
                    conn.remove_log_listener(listener)
                logger.info("migration_applied", version=version)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATIONS_ADVISORY_LOCK_KEY)
