"""The verification-run backend contract (spec 2026-12-10, section 14.1), held by the fake backend.

What the engine asks a backend and what it may answer is the contract in
``embry0/workflows/verification_runs/backend.py``: a run that has ended
answers the same end on every poll, a cancel ends an active run and leaves an
ended one alone, a handle rebuilt from what the row keeps reads the same run,
and a start that cannot run answers why instead of raising. The fake keeps it
like any backend, so the engine's tests can drive every outcome through it.
"""

from __future__ import annotations

import hashlib
import re

import pytest

from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.workflows.verification_runs.backend import (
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
)
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends

HEAD = "0123456789abcdef0123456789abcdef01234567"


def _request(run_id: str | None = None, **over: object) -> RunRequest:
    fields: dict[str, object] = {
        "run_id": run_id or new_run_id(),
        "job_id": "job-1",
        "repo": "acme/backend",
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
    await backend.cancel(active, first)
    await backend.cancel(ended, second)
    assert await backend.poll(active, first) == Cancelled(), "a cancelled run never answers the rest of its script"
    assert await backend.poll(ended, second) == TimedOut("slow"), "a cancel does not rewrite a run that has ended"
    assert backend.cancelled == [active.run_id, ended.run_id]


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
