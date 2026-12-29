"""Database migrations 184–200."""

from __future__ import annotations

MIGRATIONS_184_200: list[tuple[int, str, str]] = [
    (
        184,
        "healing_cases: the step a person takes on a finding no code change fixes (#957)",
        # healing_cases.fixability exists since migration 69 and nothing wrote
        # it: the watcher now does. No backfill: a case filed before has no
        # label, which is never eligible for auto-accept.
        """
        ALTER TABLE healing_cases ADD COLUMN IF NOT EXISTS action_needed TEXT;
        COMMENT ON COLUMN healing_cases.action_needed IS
            'the step a person takes on a finding no code change fixes, as its analysis named it; NULL when it named none.';
        COMMENT ON COLUMN healing_cases.fixability IS
            'what would fix a watcher finding: code, configuration, access or external; NULL when its analysis did not clearly say.';
        """,
    ),
    (
        185,
        "healing_cases.signature_source: a line the analysis named and embry0 could not find (#975)",
        # No backfill: a 'fallback' row keeps the signature it was opened with,
        # its window's loudest line, and every reader leaves that out.
        """
        ALTER TABLE healing_cases DROP CONSTRAINT IF EXISTS healing_cases_signature_source_check;
        ALTER TABLE healing_cases ADD CONSTRAINT healing_cases_signature_source_check
            CHECK (signature_source IN ('evidence', 'named', 'fallback'));
        COMMENT ON COLUMN healing_cases.signature_source IS
            'how the watcher chose signature_id (#657, #975). evidence = the finding''s own line, found among the lines embry0 has; named = the line the analysis named, found nowhere: dedup only; fallback = the finding''s line is not known (no signature; before #975 the window''s loudest line). NULL = not a watcher anchor, or opened before #657.';
        """,
    ),
]
