"""The verification-run backend contract (spec 2026-12-10, section 14.1), held by the fake backend.

What the engine asks a backend and what it may answer is the contract in
``embry0/workflows/verification_runs/backend.py``: a run that has ended
answers the same end on every poll, a cancel ends an active run and leaves an
ended one alone, a handle rebuilt from what the row keeps reads the same run,
a run is found again by its run id alone (a dispatch answered with no run id,
or a crash before the id was stored), an output tail is answered by bytes
within what the row keeps, and a start that cannot run answers why instead
of raising. The fake keeps it
like any backend, so the engine's tests can drive every outcome through it.
"""

from __future__ import annotations

import hashlib
import re

import pytest

from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.workflows.verification_runs.backend import (
    OUTPUT_TAIL_MAX_BYTES,
    Cancelled,
    Check,
    Exited,
    NoVerdict,
    Queued,
    RunHandle,
    Running,
    RunRequest,
    TimedOut,
    VerificationBackend,
    command_digest,
    new_run_id,
    run_id_time,
    trim_tail,
)
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends

HEAD = "0123456789abcdef0123456789abcdef01234567"


def _request(run_id: str | None = None, **over: object) -> RunRequest:
    fields: dict[str, object] = {
        "run_id": run_id or new_run_id(),
        "job_id": "job-1",
        "repo": "acme/backend",
        "forge": "github",
        "branch": "embry0/issue-1",
        "base_branch": "main",
        "head_sha": HEAD,
        "pr_number": None,
        "settings": VerificationRunsSettings(command="bash scripts/gate.sh"),
    }
    fields.update(over)
    return RunRequest(**fields)  # type: ignore[arg-type]


def test_a_run_id_is_vr_and_26_characters_of_base32_ordered_by_time() -> None:
    ids = [new_run_id(now_ms=1_000), new_run_id(now_ms=1_000), new_run_id(now_ms=2_000)]
    for run_id in ids:
        assert re.fullmatch(r"vr_[0-9a-hjkmnp-tv-z]{26}", run_id), f"{run_id} is not vr_ and 26 base32 characters"
    assert ids[0] != ids[1], "two ids made in one millisecond still differ"
    assert max(ids[:2]) < ids[2], f"an id made later sorts after: {ids}"


def test_the_command_digest_is_the_sha256_of_the_command() -> None:
    assert command_digest("bash gate.sh") == hashlib.sha256(b"bash gate.sh").hexdigest()
    assert _request().command_digest == command_digest("bash scripts/gate.sh")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "run-1"),
        ("head_sha", HEAD.upper()),
        ("head_sha", HEAD[:7]),
        ("branch", ""),
        ("pr_number", 0),
        ("forge", "bitbucket"),
        ("settings", VerificationRunsSettings()),
    ],
)
def test_a_request_the_engine_could_not_mean_is_refused(field: str, value: object) -> None:
    with pytest.raises(ValueError):
        _request(**{field: value})


def test_an_exit_status_is_0_to_255() -> None:
    assert Exited(255).exit_code == 255
    with pytest.raises(ValueError):
        Exited(256)
    with pytest.raises(ValueError):
        Exited(-1)


def test_the_fake_is_a_backend() -> None:
    assert isinstance(FakeBackend(), VerificationBackend), "the fake must keep the backend protocol"
    backends = fake_backends(FakeBackend(), FakeBackend(name="local_runner"))
    assert set(backends) == {"github_workflow", "local_runner"}
    with pytest.raises(ValueError):
        fake_backends(FakeBackend(), FakeBackend())


async def test_a_run_answers_its_script_then_keeps_its_end() -> None:
    backend = FakeBackend()
    request = _request()
    backend.script(Queued(), Running(), Exited(1, "1 failed"), run_id=request.run_id)
    handle = await backend.start(request)
    assert isinstance(handle, RunHandle) and handle.run_id == request.run_id and handle.external_id
    answers = [await backend.poll(request, handle) for _ in range(5)]
    assert answers == [Queued(), Running(), Exited(1, "1 failed"), Exited(1, "1 failed"), Exited(1, "1 failed")], (
        f"a run answers its script in order, then the same end on every later poll: {answers}"
    )
    assert backend.started == [request] and backend.polls[request.run_id] == 5


async def test_an_unscripted_run_runs_then_passes() -> None:
    backend = FakeBackend()
    request = _request()
    handle = await backend.start(request)
    assert isinstance(handle, RunHandle)
    assert [await backend.poll(request, handle) for _ in range(3)] == [Running(), Exited(0), Exited(0)]


async def test_a_cancel_ends_an_active_run_and_leaves_an_ended_one_alone() -> None:
    backend = FakeBackend()
    active, ended = _request(), _request()
    backend.script(Running(), Exited(0), run_id=active.run_id)
    backend.script(TimedOut("slow"), run_id=ended.run_id)
    first, second = await backend.start(active), await backend.start(ended)
    assert isinstance(first, RunHandle) and isinstance(second, RunHandle)
    assert await backend.poll(active, first) == Running()
    assert await backend.poll(ended, second) == TimedOut("slow")
    assert await backend.cancel(active, first) is True, "a cancel of an active run says it stopped one"
    assert await backend.cancel(ended, second) is False, "a cancel of an ended run says it stopped none"
    assert await backend.cancel(active, first) is False, "a second cancel stops nothing more"
    assert await backend.poll(active, first) == Cancelled(), "a cancelled run never answers the rest of its script"
    assert await backend.poll(ended, second) == TimedOut("slow"), "a cancel does not rewrite a run that has ended"
    assert backend.cancelled == [active.run_id, ended.run_id, active.run_id]


async def test_a_handle_rebuilt_from_the_row_reads_the_same_run() -> None:
    backend = FakeBackend()
    request = _request()
    backend.script(Running(), Exited(0), run_id=request.run_id)
    handle = await backend.start(request)
    assert isinstance(handle, RunHandle)
    assert await backend.poll(request, handle) == Running()
    rebuilt = RunHandle(handle.run_id, handle.external_id, handle.external_url)
    assert await backend.poll(request, rebuilt) == Exited(0), "after a restart the engine re-attaches by the row"
    stranger = RunHandle(handle.run_id, "fake-999")
    lost = await backend.poll(request, stranger)
    assert isinstance(lost, NoVerdict) and lost.reason == "runner_lost", lost


async def test_a_start_that_cannot_run_answers_why() -> None:
    refusal = NoVerdict("no_verify_credential", "nothing resolves")
    backend = FakeBackend(refuse=refusal)
    request = _request()
    assert await backend.start(request) == refusal
    assert backend.started == [request], "a refused start is still recorded"


def test_a_script_must_end_in_an_end() -> None:
    with pytest.raises(ValueError):
        FakeBackend().script(Queued(), Running())
    with pytest.raises(ValueError):
        FakeBackend().script()


async def test_readiness_answers_the_checks_it_was_given() -> None:
    checks = (Check("daemon", False, "the daemon is down", "backend_down"),)
    backend = FakeBackend(name="local_runner", checks=checks)
    assert await backend.readiness("acme/backend", "github", VerificationRunsSettings()) == checks


def test_a_handle_names_its_external_id_or_none_never_an_empty_one() -> None:
    run_id = new_run_id()
    assert RunHandle(run_id).external_id is None, "a run dispatched and not found yet has no external id"
    with pytest.raises(ValueError):
        RunHandle(run_id, "")
    with pytest.raises(ValueError):
        RunHandle("run-1", "42")


async def test_a_run_whose_start_was_not_seen_is_found_by_its_run_id() -> None:
    """A crash between the dispatch and storing its id leaves a row with the run id alone: find re-attaches."""
    backend = FakeBackend()
    request = _request()
    backend.script(Running(), Exited(0), run_id=request.run_id)
    started = await backend.start(request)
    assert isinstance(started, RunHandle) and started.external_id
    found = await backend.find(request)
    assert isinstance(found, RunHandle) and found.external_id == started.external_id, found
    assert await backend.poll(request, found) == Running()
    assert await backend.find(_request()) is None, "a run id nobody started finds nothing"


async def test_a_dispatch_answered_with_no_run_id_is_found_before_it_is_polled() -> None:
    backend = FakeBackend(hide_ids=True)
    request = _request()
    dispatched = await backend.start(request)
    assert isinstance(dispatched, RunHandle) and dispatched.external_id is None, dispatched
    with pytest.raises(ValueError):
        await backend.poll(request, dispatched)
    found = await backend.find(request)
    assert isinstance(found, RunHandle) and found.external_id, found
    assert await backend.poll(request, found) == Running()


async def test_two_runs_carrying_one_run_id_adopt_neither() -> None:
    backend = FakeBackend(hide_ids=True)
    request = _request()
    await backend.start(request)
    backend.plant(request)
    found = await backend.find(request)
    assert isinstance(found, NoVerdict) and found.reason == "run_ambiguous", (
        f"two runs carry one run id, so neither may be adopted: {found}"
    )


async def test_a_cancel_before_the_run_was_found_finds_it_and_stops_it() -> None:
    backend = FakeBackend(hide_ids=True)
    request = _request()
    dispatched = await backend.start(request)
    assert isinstance(dispatched, RunHandle)
    assert await backend.cancel(request, dispatched) is True, "a cancel finds a run not found yet, and stops it"
    found = await backend.find(request)
    assert isinstance(found, RunHandle)
    assert await backend.poll(request, found) == Cancelled(), "a superseded run found later is not left running"


def test_a_tail_is_cut_by_bytes_on_a_character_boundary() -> None:
    assert trim_tail("abcdef", 4) == "cdef"
    assert trim_tail("short", 64) == "short"
    cut = trim_tail("x" + "é" * 10, 5)
    assert cut == "éé" and len(cut.encode()) == 4, f"a split character is left out whole: {cut!r}"
    assert trim_tail("€" * 3, 0) == ""


def test_an_observation_refuses_a_tail_the_row_cannot_hold() -> None:
    within = "x" * OUTPUT_TAIL_MAX_BYTES
    assert Exited(1, within).output_tail == within
    for make in (lambda t: Exited(1, t), lambda t: TimedOut(t), lambda t: NoVerdict("runner_lost", "", t)):
        with pytest.raises(ValueError):
            make(within + "x")
    with pytest.raises(ValueError):
        TimedOut("é" * (OUTPUT_TAIL_MAX_BYTES // 2 + 1))


async def test_a_backend_answers_the_tail_its_request_keeps() -> None:
    backend = FakeBackend()
    request = _request(settings=VerificationRunsSettings(command="make gate", output_tail_kib=4))
    long_tail = "line " + "é" * 5000 + " the end"
    backend.script(Exited(1, long_tail), run_id=request.run_id)
    handle = await backend.start(request)
    assert isinstance(handle, RunHandle)
    answer = await backend.poll(request, handle)
    assert isinstance(answer, Exited), answer
    assert len(answer.output_tail.encode()) <= 4 * 1024, (
        f"the tail is {len(answer.output_tail.encode())} bytes, over the request's 4 KiB"
    )
    assert answer.output_tail.endswith("é the end") and long_tail.endswith(answer.output_tail), "the end is kept"


async def test_a_cancel_of_a_run_not_found_says_it_stopped_none() -> None:
    """False is the engine's signal to find-then-cancel again until the run's deadline: the run may appear later."""
    backend = FakeBackend(hide_ids=True)
    request = _request()
    assert await backend.cancel(request, RunHandle(request.run_id)) is False, "nothing carries the id yet"
    await backend.start(request)
    assert await backend.cancel(request, RunHandle(request.run_id)) is True, "once it appears, the retry stops it"


async def test_a_cancel_stops_every_run_carrying_an_ambiguous_id() -> None:
    backend = FakeBackend(hide_ids=True)
    request = _request()
    await backend.start(request)
    backend.plant(request)
    assert isinstance(await backend.find(request), NoVerdict), "two runs carry the id"
    assert await backend.cancel(request, RunHandle(request.run_id)) is True
    runs = backend.handles(request.run_id)
    assert len(runs) == 2, runs
    answers = [await backend.poll(request, run) for run in runs]
    assert answers == [Cancelled(), Cancelled()], f"a run carrying the id was left running: {answers}"


def test_a_tail_with_a_lone_surrogate_is_refused_by_trim_tail() -> None:
    """Output decoded with surrogateescape can hold one; the contract says decode with errors="replace"."""
    raw = b"ok \xff end"
    with pytest.raises(UnicodeEncodeError):
        trim_tail(raw.decode("utf-8", errors="surrogateescape"), 4)
    assert trim_tail(raw.decode("utf-8", errors="replace"), 4) == " end"


async def test_the_fake_cannot_stop_a_run_it_cannot_find_yet() -> None:
    """A backend stops only a run it can name: one its listing does not show yet is neither found nor cancelled."""
    backend = FakeBackend(hide_ids=True)
    request = _request()
    await backend.start(request)
    backend.undiscoverable.add(request.run_id)
    assert await backend.find(request) is None
    assert await backend.cancel(request, RunHandle(request.run_id)) is False, "an unfound run is not stopped"
    backend.undiscoverable.discard(request.run_id)
    found = await backend.find(request)
    assert isinstance(found, RunHandle) and found.external_id
    assert await backend.cancel(request, RunHandle(request.run_id)) is True
    assert await backend.poll(request, found) == Cancelled()


def test_a_run_id_tells_when_it_was_made() -> None:
    """github_workflow lists the runs made since the dispatch less a minute (7.3): a run id's time bounds that."""
    from datetime import UTC, datetime

    made = datetime(2026, 12, 19, 11, 30, 15, 250000, tzinfo=UTC)
    assert run_id_time(new_run_id(now_ms=int(made.timestamp() * 1000))) == made
    with pytest.raises(ValueError, match="not a run id"):
        run_id_time("vr_not-a-ulid")
