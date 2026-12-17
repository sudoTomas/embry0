"""No code deletes a job's row (spec 2026-12-10, section 17, "Cancel before the cascade").

A job's verification runs go with its row (``ON DELETE CASCADE``), and a run
still active at its backend would then outlive the row that could find it.
Jobs are cancelled, never deleted: an issue's delete is soft and cancels its
jobs through ``IssueExecutor.cancel_job``, which stops their runs. A change
that adds a delete of job rows must stop each job's active runs first, and
add itself here with that reason.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "embry0"
_DELETE_JOBS = re.compile(r"\bDELETE\s+FROM\s+jobs\b", re.IGNORECASE)
#: Files allowed to delete job rows, each with why its runs are stopped first. None today.
ALLOWED: dict[str, str] = {}


def test_no_code_deletes_a_job_s_row_without_stopping_its_runs() -> None:
    found = sorted(
        str(path.relative_to(ROOT.parent))
        for path in ROOT.rglob("*.py")
        if _DELETE_JOBS.search(path.read_text(encoding="utf-8"))
    )
    unexplained = [path for path in found if path not in ALLOWED]
    assert not unexplained, (
        f"{unexplained} delete job rows: a job's verification runs go with its row, so stop each active run at its "
        "backend first (VerificationRunEngine.cancel_job) and name the file in ALLOWED with why"
    )
    assert _DELETE_JOBS.search("await db.execute('delete  from jobs where job_id = $1')"), "the pattern finds one"
