"""Which earlier fixes that held a tick passes with each line it writes (#838): ``WatcherService._held_fixes``.

A fix is linked to a line as a regression is: keyed on its id, now or before a move, or a closed case whose
template is the line's under today's rules. The query is ``tests/unit/storage/test_healing_cases_held_fixes.py``'s;
a real tick passing it is ``tests/unit/services/healing/test_confirm_episodes_db.py``'s.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services import watcher
from embry0.services.healing import confirm
from embry0.services.healing.service import TrackerRef
from embry0.services.log_signatures import LogCluster
from embry0.storage.repositories import healing_cases

T0 = datetime(2026, 11, 2, tzinfo=UTC)
LINE = LogCluster(signature_id="line", template="ERROR the line", count=1, first_seen=T0, last_seen=T0)
OTHER = LogCluster(signature_id="other", template="ERROR another line", count=1, first_seen=T0, last_seen=T0)


def _fix(case_id: str, *ids: str) -> Any:
    held_fix = getattr(healing_cases, "HeldFix", None)
    assert held_fix is not None, "the cases know no earlier fix that held"
    return held_fix(case_id=case_id, deployed_at=T0, held_from=T0 + timedelta(hours=6), signature_ids=frozenset(ids))


async def _held_fixes(cases: Any, clusters: list[LogCluster]) -> Any:
    method = getattr(watcher.WatcherService, "_held_fixes", None)
    assert method is not None, "the watcher passes no earlier fix that held with its lines"
    own = SimpleNamespace(_cases=cases, _repo="owner/repo", _closed_kept_by_its_samples=AsyncMock(return_value=False))
    # A tree before the fifth review's Q2 reads no clock: it asks for every fix, however long ago.
    now = (T0 + 30 * timedelta(days=1),) if "now" in inspect.signature(method).parameters else ()
    return await method(own, clusters, (), *now)


class _Holds:
    """An earlier template that holds exactly one line's template."""

    def __init__(self, template: str) -> None:
        self.template = template

    def holds(self, template: str) -> bool:
        return template == self.template


async def test_a_fix_keyed_on_a_line_is_passed_with_that_line_only() -> None:
    cases = SimpleNamespace(
        closed_watcher_cases_with_signatures=AsyncMock(return_value=[]),
        held_fixes=AsyncMock(return_value=[_fix("case-1", "line", "old")]),
    )
    held = await _held_fixes(cases, [LINE, OTHER])
    assert held == {"line": [(T0, T0 + timedelta(hours=6))]}, f"the line's held fix was passed as {held}"
    kwargs = cases.held_fixes.await_args.kwargs
    assert (sorted(kwargs["signature_ids"]), kwargs["held_windows"], kwargs.get("kept_since")) == (
        ["line", "other"],
        confirm.HELD_WINDOWS,
        T0 + 30 * timedelta(days=1) - confirm.KEPT_FOR,
    ), f"the fixes asked for: {kwargs} (only those deployed while their quiet sightings are kept count)"


async def test_a_closed_case_whose_template_holds_a_line_is_passed_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The regression path's link: a closed case frozen on another id, whose template is this line's today."""
    closed = [{"id": "case-closed", "origin": "watcher", "signature": "ERROR the line, before a rule"}]
    monkeypatch.setattr(watcher, "_earlier_templates", lambda cases, masks: [(cases[0], _Holds("ERROR the line"))])
    cases = SimpleNamespace(
        closed_watcher_cases_with_signatures=AsyncMock(return_value=closed),
        held_fixes=AsyncMock(return_value=[_fix("case-closed", "frozen-id")]),
    )
    held = await _held_fixes(cases, [LINE, OTHER])
    assert held == {"line": [(T0, T0 + timedelta(hours=6))]}, f"a fix linked by its template was passed as {held}"
    assert cases.held_fixes.await_args.kwargs["case_ids"] == {"case-closed"}, cases.held_fixes.await_args.kwargs


@pytest.mark.parametrize(
    "answer",
    [RuntimeError("database gone"), "not a list", [object()]],
    ids=["the-read-fails", "a-non-list", "a-non-fix"],
)
async def test_a_read_that_fails_or_answers_no_fixes_passes_none(answer: Any) -> None:
    """Nothing passed keeps every silence whole: the safe side."""
    held_fixes = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
    cases = SimpleNamespace(closed_watcher_cases_with_signatures=AsyncMock(return_value=[]), held_fixes=held_fixes)
    assert await _held_fixes(cases, [LINE]) == {}, f"{answer!r} passed held fixes"


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("closed_on", "before_the_pod_rule", "new_line", "linked"),
    [
        pytest.param("tls-9f86d081884c7d65-sshfs", False, "tls-5d8f7b49c6-nfsd4", False, id="another-host-s-pod-line"),
        pytest.param("checkout-5d8f7b49c6-x2k4p", True, "checkout-7c6b5d4f96-q8w7b", True, id="its-own-pod-renamed"),
    ],
)
async def test_a_closed_case_is_linked_as_a_regression_is_by_its_samples_too(
    db_with_migrations: Any, closed_on: str, before_the_pod_rule: bool, new_line: str, linked: bool
) -> None:
    """The link is the regression path's own (#833): a closed case whose template holds the line when read again,
    but whose own raw line still gives that template, is another host's pod line's fix, not this line's. Its quiet
    after its deploy says nothing of this line's silence. A case closed before the pod rule, on its own pod's line,
    is still linked."""
    from embry0.services.log_signatures import normalize_line, signature_id
    from embry0.storage.repositories.log_signatures import LogSignaturesRepository
    from tests.unit.services.healing.test_pod_names import PEER, REPO, _service, _template_before_the_pod_rule
    from tests.unit.services.healing.watcher_harness import build_watcher

    db = db_with_migrations
    now = datetime.now(UTC)
    raw = PEER.format(host=closed_on)
    stored = _template_before_the_pod_rule(raw) if before_the_pod_rule else normalize_line(raw)
    case = await _service(db).open_case(
        repo=REPO,
        origin="watcher",
        title="Connections dropped",
        signature=stored,
        signature_id=signature_id(stored),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 20 * timedelta(days=1),
    )
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(stored),
                template=stored,
                count=3,
                samples=[raw],
                first_seen=now - 20 * timedelta(days=1),
                last_seen=now - 19 * timedelta(days=1),
            )
        ],
        repo=REPO,
        observed_at=now - 20 * timedelta(days=1),
    )
    await db.execute(
        "UPDATE healing_cases SET stage = 'closed', closed_at = NOW() - interval '5 days' WHERE id = $1", case["id"]
    )
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[])
    asked: list[set[str]] = []

    async def held_fixes(**kwargs: Any) -> list[Any]:
        asked.append(set(kwargs["case_ids"]))
        return [_fix(case_id) for case_id in kwargs["case_ids"]]

    svc._cases.held_fixes = held_fixes  # type: ignore[method-assign]
    template = normalize_line(PEER.format(host=new_line))
    line = LogCluster(signature_id=signature_id(template), template=template, count=1, first_seen=now, last_seen=now)
    clock = (now,) if "now" in inspect.signature(watcher.WatcherService._held_fixes).parameters else ()
    held = await svc._held_fixes([line], (), *clock)
    if linked:
        assert held == {line.signature_id: [(T0, T0 + timedelta(hours=6))]}, f"its own pod's fix was passed as {held}"
    else:
        assert held == {}, f"another host's pod line's fix was passed with this line: {held} (linked {asked})"
