"""The app builds and runs the card sender (question cards, spec 2026-12-10, section 12), on a real database.

The sender is built with a reader of the settings document, not a value read
once at startup, and with the question cards tables' repositories; its loop
runs from startup. A card queued through it while the document says dry run
is stored as dry_run by the running loop, with no restart and nothing sent
(an optional collaborator nothing passes looks exactly like "nothing yet",
#369).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from embry0.api.app import create_app, lifespan
from embry0.config import Embry0Config
from embry0.settings.document import load_yaml
from embry0.storage.database import DatabasePool
from tests.unit.metrics.test_lifespan_wiring import stub_container_runtime  # noqa: F401 - a fixture

pytestmark = pytest.mark.requires_postgres


def _config(db: DatabasePool) -> Embry0Config:
    return Embry0Config(
        _env_file=None,
        database_url=db._url,  # noqa: SLF001
        auth_dev_mode=True,
        webhook_dev_mode=True,
        api_key="",
        watcher_enabled=False,
        volume_reaper_enabled=False,
        linear_reconcile_mode="off",
        telegram_bot_token="",
        xai_proxy_enabled=False,
        auth_proxy_enabled=False,
        context_proxy_enabled=False,
    )


@pytest.mark.usefixtures("stub_container_runtime")
async def test_the_running_app_dry_runs_a_queued_card_once_the_document_says_so(
    db_with_migrations: DatabasePool,
) -> None:
    app = create_app(_config(db_with_migrations))
    async with lifespan(app):
        sender: Any = getattr(app.state, "card_sender", None)
        assert sender is not None, "the app builds the card sender"
        assert sender.cards is app.state.question_cards_repo, "it sends from the question_cards table"
        assert sender.conversations is app.state.chat_conversations_repo, "it reads chat_conversations"
        installer = getattr(sender, "installers", {}).get("teams")
        assert installer is not None and installer is app.state.teams.installer, (
            "the sender asks the Teams installer for a card's person with no conversation (step 3a)"
        )
        assert installer._conversations is app.state.chat_conversations_repo  # noqa: SLF001 - the wiring is the test
        assert installer._people is app.state.people_repo  # noqa: SLF001
        assert app.state.teams.identity._people is app.state.people_repo, (  # noqa: SLF001
            "identity mapping reads and links the app's people"
        )
        assert (await sender.settings()).deployment().enabled is False, "nothing stored: the switch is off"

        from embry0.interactive.builders import build
        from embry0.interactive.builders.info import AnswerNotAppliedNotice

        await app.state.db.execute("INSERT INTO people (id, name) VALUES ('per-ada', 'Ada')")
        card_id = await sender.enqueue(
            build(AnswerNotAppliedNotice(card_id="qcard-000000000000", title="Fix", why="The job ended.")),
            person_id="per-ada",
        )
        text = "question_cards:\n  enabled: true\n  dry_run: true\n"
        await app.state.settings.save(text, load_yaml(text), actor="alex@example.com")
        assert (await sender.settings()).deployment().dry_run is True, "a write reaches the running sender's reader"
        sender.wake()
        state = None
        for _ in range(100):
            state = await app.state.db.fetchval("SELECT state FROM question_cards WHERE id = $1", card_id)
            if state == "dry_run":
                break
            await asyncio.sleep(0.1)
        assert state == "dry_run", "the sender's loop runs from startup and dry-runs the card with no restart"
