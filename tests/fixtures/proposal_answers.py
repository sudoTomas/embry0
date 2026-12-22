"""The proposals table's answers in memory, as a lead's yes writes and reads them.

``ProposalsRepository.record`` returns the row's id, ``attach_job`` names the job on that row alone, ``withdraw``
removes that row alone while it names no job, and ``decisions`` reads each proposal's newest row still standing. A
yes held before its start (``proposals.LeadYes``) is therefore read as held by everyone else until it names its job,
and a withdrawn one leaves the answer before it, as the table does.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from embry0.services.proposals import Decision


class ProposalAnswers:
    """Answers by row id. ``answers`` is each proposal's answer as ``decisions`` reads it; a test may set one there
    first, which stands for the rows recorded before the test, and is the answer again once every row recorded here
    for that proposal is withdrawn."""

    def __init__(self, now: Callable[[], datetime]) -> None:
        self._now = now
        self._rows: list[dict[str, Any] | None] = []
        self._created: list[datetime] = []
        self._before: dict[str, Decision | None] = {}
        self.answers: dict[str, Decision] = {}

    @property
    def recorded(self) -> list[dict[str, Any]]:
        """The rows recorded here and still standing, oldest first."""
        return [row for row in self._rows if row is not None]

    async def decisions(self) -> dict[str, Decision]:
        return self.answers

    async def record(self, **row: Any) -> int:
        proposal_id = row["proposal_id"]
        self._before.setdefault(proposal_id, self.answers.get(proposal_id))
        self._rows.append(dict(row))
        self._created.append(self._now())
        self._read(proposal_id)
        return len(self._rows) - 1

    async def attach_job(self, decision_id: int, job_id: str) -> None:
        row = self._rows[decision_id]
        if row is not None:
            row["job_id"] = job_id
            self._read(row["proposal_id"])

    async def withdraw(self, decision_id: int) -> None:
        row = self._rows[decision_id]
        if row is not None and row.get("job_id") is None:
            self._rows[decision_id] = None
            self._read(row["proposal_id"])

    def _read(self, proposal_id: str) -> None:
        """The proposal's answer: its newest row still standing, else the one it had before."""
        standing = [i for i, row in enumerate(self._rows) if row is not None and row["proposal_id"] == proposal_id]
        if standing:
            newest = self._rows[standing[-1]] or {}
            self.answers[proposal_id] = Decision(
                proposal_id,
                newest["decision"],
                newest["decided_by"],
                self._created[standing[-1]],
                until=newest.get("until"),
                reason=newest.get("reason") or "",
                job_id=newest.get("job_id"),
            )
        elif (before := self._before.get(proposal_id)) is not None:
            self.answers[proposal_id] = before
        else:
            self.answers.pop(proposal_id, None)
