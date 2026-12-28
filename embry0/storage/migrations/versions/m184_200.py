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
]
