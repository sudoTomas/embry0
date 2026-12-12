"""A verification-run backend that runs nothing: each run answers what a test scripted for it.

The engine's tests drive every outcome of spec section 9 through it, with no
GitHub and no daemon. It keeps the contract of :mod:`.backend` like any
backend: a run that has ended answers the same end on every poll, a cancel
of an active run ends it as :class:`~.backend.Cancelled`, and a cancel of an
ended one changes nothing, and a cancel answers whether it stopped any; a run
is found again by its run id alone; and an
output tail is answered trimmed to the request's ``output_tail_kib``. It is
never wired into a running deployment.

A run answers, poll by poll, the observations scripted for its run id, else
the default script (:data:`DEFAULT_SCRIPT`: running, then exit 0); the last
one repeats. With ``hide_ids`` a start answers a handle with no external id,
as a server that answers a dispatch with 204 does, and only
:meth:`FakeBackend.find` names it; :meth:`FakeBackend.plant` starts a second
run under a run id, as a person dispatching one by hand could. Everything
asked is recorded, so a test reads what the engine did:
:attr:`FakeBackend.started`, :attr:`FakeBackend.cancelled`,
:attr:`FakeBackend.polls`, :attr:`FakeBackend.finds`.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from dataclasses import dataclass, field
from typing import Final

from embry0.settings.sections.verification_runs import Backend, VerificationRunsSettings
from embry0.workflows.verification_runs.backend import (
    ENDED,
    Cancelled,
    Check,
    Exited,
    NoVerdict,
    Observation,
    RunHandle,
    Running,
    RunRequest,
    TimedOut,
    trim_tail,
)

#: What a run nobody scripted answers: it runs, then passes.
DEFAULT_SCRIPT: Final[tuple[Observation, ...]] = (Running(), Exited(0))


@dataclass
class _Run:
    request: RunRequest
    handle: RunHandle
    script: list[Observation]
    ended: Observation | None = None


@dataclass
class FakeBackend:
    """A backend named ``name`` whose runs answer their scripts. ``checks`` is what its readiness answers; ``refuse``,
    when set, is what every start answers instead of a handle; with ``hide_ids`` a start's handle names no external
    id, so only :meth:`find` does."""

    name: Backend = "github_workflow"
    checks: tuple[Check, ...] = ()
    refuse: NoVerdict | None = None
    hide_ids: bool = False
    #: Run ids that ``find`` cannot see yet, as GitHub lists a dispatched run only a while after a 204: a cancel cannot
    #: stop such a run either, since a backend stops only a run it can name. A test removes an id to reveal it.
    undiscoverable: set[str] = field(default_factory=set)
    #: Every request a start was asked for, in order, refused ones included.
    started: list[RunRequest] = field(default_factory=list)
    #: The run id of every cancel asked for, in order, of ended runs too.
    cancelled: list[str] = field(default_factory=list)
    #: How many times each run id was polled.
    polls: Counter[str] = field(default_factory=Counter)
    #: How many times each run id was looked for.
    finds: Counter[str] = field(default_factory=Counter)
    _scripts: dict[str, tuple[Observation, ...]] = field(default_factory=dict)
    _default: tuple[Observation, ...] = DEFAULT_SCRIPT
    _runs: dict[str, _Run] = field(default_factory=dict)

    def script(self, *observations: Observation, run_id: str | None = None) -> None:
        """What the run ``run_id`` answers, poll by poll, the last repeating; without ``run_id``, every run not
        scripted on its own. A script ends in an end, so a run scripted to wait never waits forever unseen."""
        if not observations or not isinstance(observations[-1], ENDED):
            raise ValueError("a script ends in an end: Exited, TimedOut, NoVerdict or Cancelled")
        if run_id is None:
            self._default = tuple(observations)
        else:
            self._scripts[run_id] = tuple(observations)

    def _add(self, request: RunRequest) -> RunHandle:
        external_id = f"fake-{len(self._runs) + 1}"
        handle = RunHandle(request.run_id, external_id, f"https://fake.invalid/runs/{external_id}")
        self._runs[external_id] = _Run(request, handle, list(self._scripts.get(request.run_id, self._default)))
        return handle

    def plant(self, request: RunRequest) -> None:
        """Start one more run under ``request``'s run id, outside the engine: a second run carrying the id."""
        self._add(request)

    async def start(self, request: RunRequest) -> RunHandle | NoVerdict:
        self.started.append(request)
        if self.refuse is not None:
            return self.refuse
        handle = self._add(request)
        return RunHandle(request.run_id) if self.hide_ids else handle

    async def find(self, request: RunRequest) -> RunHandle | NoVerdict | None:
        self.finds[request.run_id] += 1
        if request.run_id in self.undiscoverable:
            return None
        found = [run.handle for run in self._runs.values() if run.handle.run_id == request.run_id]
        if len(found) > 1:
            return NoVerdict("run_ambiguous", f"{len(found)} runs carry this run's id; none is adopted")
        return found[0] if found else None

    async def poll(self, request: RunRequest, handle: RunHandle) -> Observation:
        if handle.external_id is None:
            raise ValueError("poll a run once it is found: find names its external id")
        self.polls[handle.run_id] += 1
        run = self._runs.get(handle.external_id)
        if run is None or run.handle.run_id != handle.run_id:
            return NoVerdict("runner_lost", "the fake backend holds no such run")
        if run.ended is not None:
            return run.ended
        answer = _trimmed(run.script.pop(0) if len(run.script) > 1 else run.script[0], request.settings)
        if isinstance(answer, ENDED):
            run.ended = answer
        return answer

    async def cancel(self, request: RunRequest, handle: RunHandle) -> bool:
        self.cancelled.append(handle.run_id)
        if handle.external_id is not None:
            targets = [self._runs.get(handle.external_id)]
        elif handle.run_id in self.undiscoverable:
            # A run the backend cannot find yet is one it cannot name, so it cannot stop it (section 17).
            targets = []
        else:
            # Every run carrying the id: run ids are embry0's own, so two carrying one are both this run's.
            targets = [run for run in self._runs.values() if run.handle.run_id == handle.run_id]
        stopped = False
        for run in targets:
            if run is not None and run.ended is None:
                run.ended = Cancelled()
                stopped = True
        return stopped

    def handles(self, run_id: str) -> tuple[RunHandle, ...]:
        """Every run carrying ``run_id``, found, as a test reads them past an ambiguous find."""
        return tuple(run.handle for run in self._runs.values() if run.handle.run_id == run_id)

    async def readiness(self, repo: str, forge: str, settings: VerificationRunsSettings) -> tuple[Check, ...]:
        return self.checks


def _trimmed(answer: Observation, settings: VerificationRunsSettings) -> Observation:
    """``answer`` with its output tail cut to the request's ``output_tail_kib``, as every backend answers it."""
    limit = settings.output_tail_kib * 1024
    if isinstance(answer, Exited | TimedOut | NoVerdict) and answer.output_tail:
        return dataclasses.replace(answer, output_tail=trim_tail(answer.output_tail, limit))
    return answer


def fake_backends(*backends: FakeBackend) -> dict[Backend, FakeBackend]:
    """``backends`` by name, as the app holds them; one of each name at most."""
    out: dict[Backend, FakeBackend] = {}
    for backend in backends:
        if backend.name in out:
            raise ValueError(f"two fake backends are named {backend.name}")
        out[backend.name] = backend
    return out
