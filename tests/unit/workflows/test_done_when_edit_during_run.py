"""A person's done-when edit made while a coding run works survives the run's end (#830).

``PUT /jobs/{id}/done-when`` accepts a running job, the developer reads the
list when its run starts, and the done-when check used to write the run's own
copy back, with its report, when the run ended: a person's list replaced
during a run of up to 30 minutes was lost without a word. The run's report is
now applied to the list as the row holds it when the run ends, by each
item's words (its condition and how it is shown, exactly as stored), re-keyed
to the id the item has now, and written over that same value only.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from embry0.services import done_when as done_when_service
from embry0.services.done_when import check_report, edited, parse_done_when
from embry0.workflows.issue_to_pr.nodes._done_when import RETRY_STAGE, check_done_when

#: The list a coding run reads when it starts: triage's.
LIST = parse_done_when(
    {
        "items": [
            {"done": "The export writes a header row", "shown_by": "test_export_header"},
            {"done": "The importer skips the header row", "shown_by": "test_import_skips_header"},
        ]
    }
)
#: A person's edit while that run works: the first item kept word for word, the second reworded, one added. An
#: edit numbers its items again, so ``d2`` names another condition now.
EDIT = edited(
    {
        "items": [
            {"done": "The export writes a header row", "shown_by": "test_export_header"},
            {"done": "The importer rejects a file without a header row", "shown_by": "test_import_rejects"},
            {"done": "The changelog names the new header", "shown_by": "CHANGELOG.md"},
        ]
    },
    by="person@example.com",
    now=datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
)
MET = [
    {"id": "d1", "met": True, "evidence": "test_export_header passes"},
    {"id": "d2", "met": True, "evidence": "test_import_skips_header passes"},
]
NOT_CHECKED = getattr(done_when_service, "NOT_CHECKED_EVIDENCE", "not checked")


def _result(report: Any) -> dict[str, Any]:
    final = {"pr_url": None, "branch": "b", "summary": "s", "done_when": report}
    return {"agent_outputs": [{"agent_type": "developer", "is_error": False, "output": "done\n" + json.dumps(final)}]}


class Row:
    """One job row's ``done_when`` as the jobs repository reads, swaps and updates it."""

    def __init__(self, value: Any) -> None:
        self.value = copy.deepcopy(value)
        self.written: list[Any] = []
        #: Runs once, inside the next swap, before it compares: a person's edit landing between read and write.
        self.before_swap: Callable[[], None] | None = None
        self.refuse_swaps = False

    async def get(self, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "done_when": copy.deepcopy(self.value)}

    async def replace_done_when(self, job_id: str, done_when: Any, *, expected: Any) -> bool:
        if self.before_swap is not None:
            hook, self.before_swap = self.before_swap, None
            hook()
        if self.refuse_swaps or expected != self.value:
            return False
        self.value = copy.deepcopy(done_when)
        self.written.append(self.value)
        return True

    async def update(self, job_id: str, **fields: Any) -> None:
        if "done_when" in fields:
            self.value = copy.deepcopy(fields["done_when"])
            self.written.append(self.value)


def _items(listed: Any) -> list[tuple[str, str]]:
    return [(i["id"], i["done"]) for i in (listed or {}).get("items") or []]


def _entries(listed: Any) -> dict[str, tuple[bool, str]]:
    return {e["id"]: (e["met"], e["evidence"]) for e in ((listed or {}).get("report") or {}).get("items") or []}


# ---- the check ----


@pytest.mark.asyncio
async def test_a_person_s_edit_during_the_run_is_kept_and_the_items_the_run_did_not_work_to_go_to_the_next_run() -> (
    None
):
    row = Row(EDIT)  # the person's edit landed while the run worked to LIST
    updates, goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _result(MET), LIST, writer=lambda _e: None
    )
    assert _items(row.value) == _items(EDIT), f"the run's own copy replaced the person's list: {_items(row.value)}"
    assert (row.value["source"], row.value["edited_by"]) == ("person", "person@example.com")
    assert _entries(row.value) == {
        "d1": (True, "test_export_header passes"),
        "d2": (False, NOT_CHECKED),
        "d3": (False, NOT_CHECKED),
    }, "only the item the run worked to, word for word, takes its report; a reworded d2 is another condition"
    assert row.value["report"]["unmet"] == ["d2", "d3"]
    assert updates["done_when"] == row.value, "the job goes on with the list the row holds"
    assert goto == "developer" and updates["current_stage"] == RETRY_STAGE, "the next run works to the person's list"
    followup = updates["done_when_followup"]
    assert "[d2] The importer rejects a file without a header row" in followup and "[d3]" in followup
    assert "[d1]" not in followup


@pytest.mark.asyncio
async def test_with_no_edit_the_row_gets_the_run_s_report_as_before() -> None:
    row = Row(LIST)
    updates, goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _result(MET), LIST, writer=lambda _e: None
    )
    assert goto is None and row.value == updates["done_when"]
    assert {k: v for k, v in row.value.items() if k != "report"} == {k: v for k, v in LIST.items() if k != "report"}
    assert _entries(row.value) == {"d1": (True, MET[0]["evidence"]), "d2": (True, MET[1]["evidence"])}
    assert (row.value["report"]["unmet"], len(row.written)) == ([], 1)


@pytest.mark.asyncio
async def test_an_edit_that_lands_between_the_read_and_the_write_is_read_again_not_overwritten() -> None:
    row = Row(LIST)
    row.before_swap = lambda: setattr(row, "value", copy.deepcopy(EDIT))
    updates, _goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _result(MET), LIST, writer=lambda _e: None
    )
    assert _items(row.value) == _items(EDIT), "a write decided on the list read before the edit overwrote it"
    assert _entries(row.value)["d3"] == (False, NOT_CHECKED) and updates["done_when"] == row.value


@pytest.mark.asyncio
async def test_a_list_that_keeps_changing_under_the_write_is_left_as_the_row_holds_it() -> None:
    row = Row(EDIT)
    row.refuse_swaps = True
    with capture_logs() as logs:
        updates, _goto = await check_done_when(
            {"job_id": "J"}, {"jobs_repo": row}, _result(MET), LIST, writer=lambda _e: None
        )
    assert row.written == [] and row.value == EDIT, "a swap that never held must write nothing"
    assert [e["attempts"] for e in logs if e["event"] == "done_when_list_write_conflict"] == [3]
    assert _items(updates["done_when"]) == _items(EDIT), "the job goes on with the last list it read"


@pytest.mark.asyncio
async def test_a_row_that_cannot_be_read_is_not_written_and_the_run_s_copy_drives_the_job() -> None:
    jobs = MagicMock(get=AsyncMock(side_effect=RuntimeError("pool closed")), replace_done_when=AsyncMock())
    jobs.update = AsyncMock()
    updates, goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": jobs}, _result(MET), LIST, writer=lambda _e: None
    )
    jobs.replace_done_when.assert_not_awaited()
    jobs.update.assert_not_awaited()
    assert goto is None and _items(updates["done_when"]) == _items(LIST)


@pytest.mark.asyncio
async def test_a_row_too_deep_to_read_stops_the_check() -> None:
    from embry0.storage.database import StoredValueTooDeep

    jobs = MagicMock(get=AsyncMock(side_effect=StoredValueTooDeep("done_when")), replace_done_when=AsyncMock())
    with pytest.raises(StoredValueTooDeep):
        await check_done_when({"job_id": "J"}, {"jobs_repo": jobs}, _result(MET), LIST, writer=lambda _e: None)
    jobs.replace_done_when.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_developer_s_run_ends_on_the_list_the_person_set_while_it_worked() -> None:
    """The issue's steps: a code job with a list, the person replaces it while the developer runs, the run pushes."""
    from embry0.workflows.issue_to_pr.nodes import developer_node
    from tests.unit.workflows.test_done_when_check import _dev_state

    row = Row(LIST)
    docker = MagicMock()
    docker.run_cmd = AsyncMock(side_effect=["", "abc\n", "abc\trefs/heads/embry0/iss-abc12345-test-task"])
    docker.build_exec_cmd = MagicMock(side_effect=lambda cid, cmd: ["docker", "exec", cid, *cmd])

    async def run(**kwargs: Any) -> dict[str, Any]:
        row.value = copy.deepcopy(EDIT)  # the person's edit, made on the job page while the run works
        return {**_result(MET), "events": [], "total_cost_usd": 0.05}

    with (
        patch("embry0.workflows.issue_to_pr.nodes.run_agent_node", new=AsyncMock(side_effect=run)),
        patch("embry0.workflows.issue_to_pr.nodes.get_stream_writer", return_value=lambda _: None),
    ):
        cmd = await developer_node(
            _dev_state(done_when=LIST),
            {"configurable": {"agent_runner": object(), "credentials": {}, "docker": docker, "jobs_repo": row}},
        )
    assert _items(row.value) == _items(EDIT), f"the run's end put back the list from before the edit: {row.value}"
    assert _items(cmd.update["done_when"]) == _items(EDIT)
    assert cmd.goto == "developer" and cmd.update["done_when"]["report"]["unmet"] == ["d2", "d3"]


@pytest.mark.asyncio
async def test_a_decision_that_changes_nothing_writes_nothing() -> None:
    """A verification run's verdict on a person's new list leaves it as it is (#827): no write, no swap."""
    rewrite_stored = getattr(done_when_service, "rewrite_stored", None)
    if rewrite_stored is None:
        pytest.fail("embry0.services.done_when has no rewrite_stored: each node writes its own copy back")
    row = Row(EDIT)
    kept = await rewrite_stored(row, "J", LIST, lambda stored: stored)
    assert (kept, row.written) == (EDIT, []), "a list the decision kept as it is was written again"


@pytest.mark.asyncio
async def test_a_row_holding_no_item_is_swapped_over_what_it_holds() -> None:
    """The swap compares the value the row held, not the list read from it: a row whose value holds no item (one an
    older release or a hand wrote) is decided from the job's copy and written over that value."""
    row = Row({"items": [], "source": "triage"})
    updates, _goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _result(MET), LIST, writer=lambda _e: None
    )
    assert _items(row.value) == _items(LIST) and row.value == updates["done_when"], f"never written: {row.value}"


A, B, C = (
    {"done": "The export writes a header row", "shown_by": "test_export_header"},
    {"done": "The importer skips the header row", "shown_by": "test_import_skips_header"},
    {"done": "The changelog names the header", "shown_by": "CHANGELOG.md"},
)
X = {"done": "The importer rejects a file without a header", "shown_by": "test_import_rejects"}
ABC = parse_done_when({"items": [A, B, C]})
ALL_MET = [{"id": i["id"], "met": True, "evidence": f"{i['shown_by']} passes"} for i in (ABC or {}).get("items") or []]


def _by_words(listed: Any) -> dict[str, tuple[bool, str]]:
    """Each stored item's verdict keyed by its condition, so a renumbering cannot hide a mismatch."""
    entries = _entries(listed)
    return {i["done"]: entries.get(i["id"], (None, "<no entry>")) for i in (listed or {}).get("items") or []}


@pytest.mark.parametrize(
    "edit",
    [[B, C], [B, A], [C, A, B], [A, C]],
    ids=["the first item deleted", "reordered", "rotated", "the middle item deleted"],
)
@pytest.mark.asyncio
async def test_an_item_that_moved_keeps_its_verdict_under_its_new_id(edit: list[dict[str, str]]) -> None:
    """An edit numbers its items again by position: [A, B, C] saved as [B, C] puts B at d1. Matching by id and words
    together dropped every verdict that moved, and sent work the run had met back to the developer."""
    row = Row(edited({"items": edit}, by="person@example.com"))
    updates, goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _result(ALL_MET), ABC, writer=lambda _e: None
    )
    assert _by_words(row.value) == {i["done"]: (True, f"{i['shown_by']} passes") for i in edit}, (
        f"verdicts lost or misplaced after {[i['done'][:20] for i in edit]}: {_by_words(row.value)}"
    )
    assert (row.value["report"]["unmet"], goto) == ([], None), "everything that remains was met: the route goes on"
    assert [e["id"] for e in row.value["report"]["items"]] == [i["id"] for i in row.value["items"]]


@pytest.mark.asyncio
async def test_deleting_a_met_item_on_the_last_retry_does_not_fail_the_job() -> None:
    from tests.unit.workflows.test_done_when_on_unmet import _settings

    row = Row(edited({"items": [B, C]}, by="person@example.com"))
    state = {"job_id": "J", "done_when_retries": 1, "errors": [], **_settings("fail", retries=1)}
    updates, goto = await check_done_when(state, {"jobs_repo": row}, _result(ALL_MET), ABC, writer=lambda _e: None)
    assert goto is None and "errors" not in updates, (
        f"the run met both items that remain, yet the job ends at {goto}: {updates.get('errors')}"
    )


def test_two_items_with_the_same_words_are_paired_in_order() -> None:
    twice = parse_done_when({"items": [A, A, B]})
    report = check_report(
        twice,
        "x\n"
        + json.dumps(
            {
                "done_when": [
                    {"id": "d1", "met": True, "evidence": "first"},
                    {"id": "d2", "met": False, "evidence": "no"},
                ]
            }
        ),
    )
    merged = _apply(edited({"items": [A, A]}, by="p"), twice, report)
    assert _entries(merged) == {"d1": (True, "first"), "d2": (False, "no")}
    assert merged["report"]["unmet"] == ["d2"]


@pytest.mark.parametrize(
    ("edit", "pending"),
    [([A, B], ["d2"]), ([B, A], ["d1"]), ([A, X], []), ([A], [])],
    ids=["unchanged", "reordered: re-keyed", "a new condition took the id", "the item deleted"],
)
def test_the_items_a_verification_run_decides_are_re_keyed_and_never_handed_to_a_new_condition(
    edit: list[dict[str, str]], pending: list[str]
) -> None:
    """#827's verification run decides the ids in pending_verification. Copied unchanged, d2 would mark X met with a
    verdict the run asked for B."""
    ab = parse_done_when({"items": [A, B]})
    report = {**check_report(ab, "x\n" + json.dumps({"done_when": ALL_MET[:1]})), "pending_verification": ["d2"]}
    merged = _apply(edited({"items": edit}, by="p"), ab, report)
    assert merged["report"].get("pending_verification") == pending, merged["report"]


def _report(listed: Any, met: dict[str, bool]) -> list[dict[str, Any]]:
    """The run's final report on ``listed``: each item met or not, as ``met`` says by id."""
    return [
        {"id": i["id"], "met": met[i["id"]], "evidence": f"{i['id']} {'passes' if met[i['id']] else 'fails'}"}
        for i in (listed or {}).get("items") or []
    ]


@pytest.mark.parametrize(
    ("worked_to", "met", "edit", "unmet_words"),
    [
        ([A, B, C], {"d1": True, "d2": False, "d3": True}, [B, C], [B]),
        ([A, B], {"d1": True, "d2": False}, [B, A], [B]),
        ([A, B], {"d1": True, "d2": False}, [B], [B]),
        ([A, B], {"d1": False, "d2": True}, [B, A], [A]),
    ],
    ids=["the first deleted", "reordered", "only the unmet one kept", "reordered, the other unmet"],
)
@pytest.mark.asyncio
async def test_an_item_the_run_left_unmet_stays_unmet_under_its_new_id(
    worked_to: list[dict[str, str]], met: dict[str, bool], edit: list[dict[str, str]], unmet_words: list[dict[str, str]]
) -> None:
    """Whether an item stays unmet is the run's entry for it, read under the id the run used: read under the stored
    id, [A met, B unmet] saved as [B] would read nothing unmet, and the job would go on past B."""
    listed = parse_done_when({"items": worked_to})
    row = Row(edited({"items": edit}, by="person@example.com"))
    updates, goto = await check_done_when(
        {"job_id": "J"}, {"jobs_repo": row}, _result(_report(listed, met)), listed, writer=lambda _e: None
    )
    stored_ids = {i["done"]: i["id"] for i in row.value["items"]}
    assert row.value["report"]["unmet"] == [stored_ids[w["done"]] for w in unmet_words], row.value["report"]
    assert goto == "developer", "an item still unmet sends the work back"


@pytest.mark.parametrize(
    ("changed", "keeps"),
    [
        ({**B, "shown_by": "test_import_rejects_headless"}, False),
        ({**B, "shown_by": B["shown_by"].upper()}, False),
        ({**B, "done": B["done"].lower()}, False),
        ({**B, "done": B["done"] + "."}, False),
        ({**B, "done": "  The importer  skips the\theader row ", "shown_by": " " + B["shown_by"] + " "}, True),
    ],
    ids=["shown by changed", "shown by recased", "condition recased", "a full stop added", "whitespace only"],
)
def test_the_words_are_the_condition_and_how_it_is_shown_exactly_as_stored(
    changed: dict[str, str], keeps: bool
) -> None:
    """Case and punctuation count, so a recased or repunctuated item reads not checked, the safe direction; a change
    of whitespace alone keeps the verdict, since a saved list has its whitespace collapsed."""
    ab = parse_done_when({"items": [A, B]})
    merged = _apply(
        edited({"items": [A, changed]}, by="p"), ab, check_report(ab, "x\n" + json.dumps({"done_when": ALL_MET[:2]}))
    )
    expected = (True, ALL_MET[1]["evidence"]) if keeps else (False, NOT_CHECKED)
    assert _entries(merged)["d2"] == expected, f"{changed} read as {_entries(merged)['d2']}"


@pytest.mark.parametrize(
    ("deleted", "reads"),
    [(0, (True, "d1 passes")), (1, (True, "d1 passes"))],
    ids=["the met one deleted", "the unmet one deleted"],
)
def test_twins_with_contradictory_verdicts_settle_by_position(deleted: int, reads: tuple[bool, str]) -> None:
    """Deliberate: the run reported one copy of A met and the other not. Delete either, and the A that stands takes
    the first entry, as twins are paired in order. Only a report contradicting itself gets here."""
    twins = parse_done_when({"items": [A, A, B]})
    report = check_report(
        twins, "x\n" + json.dumps({"done_when": _report(twins, {"d1": True, "d2": False, "d3": True})})
    )
    kept = [item for n, item in enumerate([A, A]) if n != deleted] + [B]
    merged = _apply(edited({"items": kept}, by="p"), twins, report)
    assert _entries(merged)["d1"] == reads, _entries(merged)


# ---- applying a report to the stored list ----


def _apply(stored: Any, worked_to: Any, report: dict[str, Any]) -> Any:
    apply_report = getattr(done_when_service, "apply_report", None)
    if apply_report is None:
        pytest.fail("embry0.services.done_when has no apply_report: a run's report replaces the stored list whole")
    return apply_report(stored, worked_to, report)


def test_a_report_keeps_the_entries_and_keys_of_the_run_and_the_list_of_the_row() -> None:
    report = {**check_report(LIST, "x\n" + json.dumps({"done_when": MET[:1]})), "on_unmet": "review"}
    merged = _apply(EDIT, LIST, report)
    assert {k: merged[k] for k in ("source", "edited_by", "edited_at")} == {
        k: EDIT[k] for k in ("source", "edited_by", "edited_at")
    }
    assert (merged["report"]["reported"], merged["report"]["on_unmet"]) == (True, "review")
    assert merged["report"]["checked_at"] == report["checked_at"]
    assert _entries(merged)["d1"] == (True, MET[0]["evidence"])


def test_an_item_the_edit_removed_is_dropped_with_its_entry() -> None:
    only_first = edited({"items": [LIST["items"][0]]}, by="p")
    report = check_report(LIST, "x\n" + json.dumps({"done_when": MET}))
    merged = _apply(only_first, LIST, report)
    assert _entries(merged) == {"d1": (True, MET[0]["evidence"])} and merged["report"]["unmet"] == []


def test_an_item_the_run_reported_unmet_stays_unmet() -> None:
    report = check_report(
        LIST, "x\n" + json.dumps({"done_when": [MET[0], {"id": "d2", "met": False, "evidence": "no"}]})
    )
    assert _apply(LIST, LIST, report)["report"]["unmet"] == ["d2"]


def test_with_no_stored_list_the_run_s_own_is_kept() -> None:
    report = check_report(LIST, "x\n" + json.dumps({"done_when": MET}))
    assert _items(_apply(None, LIST, report)) == _items(LIST)
