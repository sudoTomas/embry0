"""``JobsRepository.replace_done_when``: a job's done-when list is written only over the value its writer read (#830)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from embry0.storage.database import DatabasePool

LISTED = {
    "items": [{"id": "d1", "done": "CSV has a header", "shown_by": "a test"}],
    "out_of_scope": [],
    "source": "triage",
    "edited_by": None,
    "edited_at": None,
    "report": None,
}
CHECKED = {**LISTED, "report": {"items": [{"id": "d1", "met": True, "evidence": "it passes"}], "unmet": []}}
PERSON = {**LISTED, "items": [{"id": "d1", "done": "CSV has two header rows", "shown_by": ""}], "source": "person"}


async def _stored(jobs: Any, job_id: str) -> Any:
    value = (await jobs.get(job_id))["done_when"]
    return json.loads(value) if isinstance(value, str) else value


@pytest.mark.requires_postgres
@pytest.mark.asyncio
async def test_the_list_is_written_over_the_value_read_and_never_over_another(db_with_migrations: DatabasePool) -> None:
    from embry0.storage.repositories.jobs import JobsRepository

    jobs = JobsRepository(db_with_migrations)
    if not hasattr(jobs, "replace_done_when"):
        pytest.fail("JobsRepository has no replace_done_when: a list is written whatever the row holds by then")
    job_id = await jobs.create(repo="acme/app", task="Fix the export")
    assert await jobs.replace_done_when(job_id, LISTED, expected=None) is True, "a row with no list takes one"
    assert await _stored(jobs, job_id) == LISTED

    # The same value read back, its keys in another order: JSONB compares what it holds, not its text.
    read = dict(reversed(list((await _stored(jobs, job_id)).items())))
    assert await jobs.replace_done_when(job_id, CHECKED, expected=read) is True
    assert await _stored(jobs, job_id) == CHECKED

    await jobs.update(job_id, done_when=PERSON)  # a person's edit, after the writer read CHECKED
    assert await jobs.replace_done_when(job_id, {**CHECKED, "report": None}, expected=CHECKED) is False, (
        "a swap decided on an older read wrote over the list the row holds now"
    )
    assert await _stored(jobs, job_id) == PERSON, "a write decided on an older read replaced a person's list"
    assert await jobs.replace_done_when(job_id, LISTED, expected=None) is False, "a row with a list is not empty"
    assert await jobs.replace_done_when("job-none", LISTED, expected=None) is False, "no such job"
