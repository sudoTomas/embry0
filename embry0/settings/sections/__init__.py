"""Every section of the settings document, in one list.

Each section lives in a module of this package that imports only the
registry, pydantic, the standard library and the few modules of embry0 that
import nothing of embry0 themselves (a test names them), and is named in
``CATALOG`` below. A test fails when a module here is missing from ``CATALOG``, so the
set of sections never depends on which feature modules happen to be
imported: validation, the reference docs and the API all read this list.

``CATALOG`` holds one section per line, sorted by section name, and a test
keeps it so: two changes that each add a section then add different lines
instead of editing the same one.
"""

from __future__ import annotations

from embry0.settings.registry import Catalog
from embry0.settings.sections.account_wait import ACCOUNT_WAIT
from embry0.settings.sections.agent_questions import AGENT_QUESTIONS
from embry0.settings.sections.asks import ASKS
from embry0.settings.sections.autonomy import AUTONOMY
from embry0.settings.sections.background import BACKGROUND
from embry0.settings.sections.background_models import BACKGROUND_MODELS
from embry0.settings.sections.budget import BUDGET
from embry0.settings.sections.context_audit import CONTEXT_AUDIT
from embry0.settings.sections.done_when import DONE_WHEN
from embry0.settings.sections.leads import LEADS
from embry0.settings.sections.local_models import LOCAL_MODELS
from embry0.settings.sections.maps import MAPS
from embry0.settings.sections.npm import NPM
from embry0.settings.sections.question_cards import QUESTION_CARDS
from embry0.settings.sections.salvage import SALVAGE
from embry0.settings.sections.scout import SCOUT
from embry0.settings.sections.slop_meter import SLOP_METER
from embry0.settings.sections.slop_policy import SLOP_POLICY
from embry0.settings.sections.ui import UI
from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.settings.sections.watcher import WATCHER

CATALOG: Catalog = Catalog(
    [
        ACCOUNT_WAIT,
        AGENT_QUESTIONS,
        ASKS,
        AUTONOMY,
        BACKGROUND,
        BACKGROUND_MODELS,
        BUDGET,
        CONTEXT_AUDIT,
        DONE_WHEN,
        LEADS,
        LOCAL_MODELS,
        MAPS,
        NPM,
        QUESTION_CARDS,
        SALVAGE,
        SCOUT,
        SLOP_METER,
        SLOP_POLICY,
        UI,
        VERIFICATION_RUNS,
        WATCHER,
    ]
)
