"""The verification runs' metrics and alert rules (spec 2026-12-10, section 12).

Every series an alert reads exists from the first scrape (seeded at 0), every
label is from a closed set, and the one join's two sides carry the backend
label alone (#371). The rules' behaviour is promtool's to test
(infra/prometheus/verification-runs.rules.test.yml); this pins what promtool
cannot see: what the process writes.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from embry0.metrics.loop import LoopMetrics, sample
from embry0.workflows.verification_runs.backend import BACKENDS, ENDED_STATUSES

RULES = Path(__file__).resolve().parents[3] / "infra" / "prometheus" / "verification-runs.rules.yml"


def test_every_series_an_alert_reads_exists_from_the_start() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    for backend in BACKENDS:
        for outcome in ENDED_STATUSES:
            assert sample(r, "embry0_verification_runs_total", {"backend": backend, "outcome": outcome}) == 0, (
                f"runs_total{{{backend},{outcome}}} must be seeded: an increase() over a series created at the first "
                "error misses that error"
            )
        for name in (
            "embry0_verification_runs_overdue",
            "embry0_verification_backend_in_use",
            "embry0_verification_backend_up",
            "embry0_verification_backend_paused",
        ):
            assert sample(r, name, {"backend": backend}) == 0, f"{name}{{{backend}}} must be seeded"
        assert sample(r, "embry0_verification_backend_errors_total", {"backend": backend, "reason": "head_moved"}) == 0
    assert sample(r, "embry0_verification_egress_selftest_ok") == -1, "no self-test made yet is neither pass nor fail"


def test_the_engine_s_events_are_counted_under_closed_labels() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    metrics.verification_run_ended(backend="github_workflow", outcome="failed", seconds=120.0)
    metrics.verification_run_ended(backend="someone_elses", outcome="weird", seconds=None)
    metrics.verification_backend_error(backend="local_runner", reason="queue_timeout")
    assert sample(r, "embry0_verification_runs_total", {"backend": "github_workflow", "outcome": "failed"}) == 1
    assert sample(r, "embry0_verification_runs_total", {"backend": "github_workflow", "outcome": "error"}) == 1, (
        "a label outside the closed sets is folded into one that is, never a new series"
    )
    assert (
        sample(r, "embry0_verification_backend_errors_total", {"backend": "local_runner", "reason": "queue_timeout"})
        == 1
    )


def test_the_state_gauges_write_every_backend() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    metrics.verification_state(
        active={("github_workflow", "running"): 2}, overdue={"local_runner": 1}, in_use=["github_workflow"], up=[]
    )
    assert sample(r, "embry0_verification_runs_active", {"backend": "github_workflow", "state": "running"}) == 2
    assert sample(r, "embry0_verification_runs_active", {"backend": "local_runner", "state": "queued"}) == 0
    assert sample(r, "embry0_verification_runs_overdue", {"backend": "local_runner"}) == 1
    assert sample(r, "embry0_verification_backend_in_use", {"backend": "github_workflow"}) == 1
    assert sample(r, "embry0_verification_backend_up", {"backend": "github_workflow"}) == 0


def test_the_backend_down_join_reads_the_backend_label_on_both_sides() -> None:
    """#371: an `and on(...)` against a side that lacks the label can never match, so the rule can never fire."""
    rules = {r["alert"]: r for g in yaml.safe_load(RULES.read_text())["groups"] for r in g["rules"]}
    expr = " ".join(rules["Embry0VerificationBackendDown"]["expr"].split())
    assert re.search(r"max by \(backend\) \(embry0_verification_backend_up\)", expr), expr
    assert re.search(r"and on\(backend\) \(max by \(backend\) \(embry0_verification_backend_in_use\)", expr), expr
    assert set(rules) >= {
        "Embry0VerificationRunOverdue",
        "Embry0VerificationBackendDown",
        "Embry0VerificationRunsErroring",
        "Embry0VerificationRunsTimingOut",
        "Embry0VerificationEgressOpen",
        "Embry0VerificationSweepFailed",
    }


def test_ci_runs_the_rules_tests() -> None:
    ci = (Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml").read_text()
    assert "verification-runs.rules.test.yml" in ci, "the promtool step must run the verification runs' rule tests"


def test_a_command_with_no_place_to_run_puts_no_backend_in_use() -> None:
    """Section 17: such a command is verification off. Counted in use, the backend this process does not run would
    read as down, and Embry0VerificationBackendDown would fire for a repository that runs nothing."""
    import asyncio
    from typing import Any

    from embry0.metrics.wiring import verification_runs_state
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    sections = {
        "o/off": VERIFICATION_RUNS.validate({"command": "make gate"}),
        "o/on": VERIFICATION_RUNS.validate(
            {"command": "make gate", "backend": "local_runner", "runner_image": "sha256:" + "0" * 64}
        ),
    }

    class Snapshot:
        def get(self, _section: Any, *, repo: str) -> Any:
            return sections[repo]

    class Store:
        async def snapshot(self) -> Snapshot:
            return Snapshot()

    class Repos:
        async def list_all(self) -> list[dict[str, str]]:
            return [{"repo": "o/off", "forge": "github"}, {"repo": "o/on", "forge": "gitlab"}]

    class Runs:
        async def active_counts(self) -> dict[Any, int]:
            return {}

        async def overdue_counts(self, *, grace_seconds: int) -> dict[str, int]:
            return {}

    state = asyncio.run(verification_runs_state(Runs(), {}, Store(), Repos())())
    assert state["in_use"] == ["local_runner"], state


def test_status_posts_are_counted_from_the_start_under_closed_labels() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    for forge in ("github", "gitlab"):
        for result in ("posted", "refused", "failed"):
            assert sample(r, "embry0_verification_status_posts_total", {"forge": forge, "result": result}) == 0
    metrics.verification_status_posted(forge="github", result="refused")
    metrics.verification_status_posted(forge="bitbucket", result="odd")
    assert sample(r, "embry0_verification_status_posts_total", {"forge": "github", "result": "refused"}) == 1
    assert sample(r, "embry0_verification_status_posts_total", {"forge": "github", "result": "failed"}) == 1


def test_a_backend_in_use_is_up_only_while_its_probe_passes() -> None:
    """Spec 2026-12-10, section 12: ``embry0_verification_backend_up`` is 1 when this process runs the backend and, for
    one with a probe that a repository uses (github_workflow: GitHub's API answers), its last answer was up (none yet
    is up); an answer that cannot be read is down. A backend with no probe, or that nobody uses, is up while it runs,
    and is not probed."""
    import asyncio
    from typing import Any

    from embry0.metrics.wiring import verification_runs_state
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS

    section = VERIFICATION_RUNS.validate({"command": "make gate", "workflow_repository": "o/verify"})

    class Snapshot:
        def get(self, _section: Any, *, repo: str) -> Any:
            return section

    class Store:
        async def snapshot(self) -> Snapshot:
            return Snapshot()

    class Repos:
        def __init__(self, rows: list[dict[str, str]]) -> None:
            self.rows = rows

        async def list_all(self) -> list[dict[str, str]]:
            return self.rows

    class Runs:
        async def active_counts(self) -> dict[Any, int]:
            return {}

        async def overdue_counts(self, *, grace_seconds: int) -> dict[str, int]:
            return {}

    class Probed:
        def __init__(self, answer: Any) -> None:
            self.answer, self.asked = answer, 0

        def probe_answer(self) -> bool | None:
            self.asked += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer  # type: ignore[no-any-return]

    used = Repos([{"repo": "o/app", "forge": "github"}])

    def up(backends: dict[str, Any], repos: Repos = used) -> list[str]:
        return list(asyncio.run(verification_runs_state(Runs(), backends, Store(), repos)())["up"])

    assert up({"github_workflow": Probed(True), "local_runner": object()}) == ["github_workflow", "local_runner"]
    assert up({"github_workflow": Probed(None)}) == ["github_workflow"], "a backend not yet probed reads down"
    assert up({"github_workflow": Probed(False)}) == [], "a backend in use whose probe failed reads up"
    assert up({"github_workflow": Probed(RuntimeError("no answer"))}) == [], "a probe that raised reads up"
    unused = Probed(False)
    assert up({"github_workflow": unused}, Repos([])) == ["github_workflow"] and unused.asked == 0, (
        "a backend nobody uses was probed"
    )


def test_a_github_that_answers_slowly_or_hangs_never_holds_the_snapshot() -> None:
    """N1: the snapshot's sources share one short deadline, so the probe is never awaited there. A GitHub slower than
    that deadline leaves every verification gauge written (the overdue dead-man's among them); one that hangs reads
    down once the probe's own timeout has passed, refresh after refresh."""
    import asyncio
    from typing import Any

    import httpx

    from embry0.metrics.loop import sample
    from embry0.metrics.snapshot import LoopSnapshot, SnapshotSource
    from embry0.metrics.wiring import verification_runs_state
    from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
    from embry0.workflows.verification_runs.github_workflow import GitHubWorkflowBackend

    section = VERIFICATION_RUNS.validate({"command": "make gate", "workflow_repository": "o/verify"})

    class Snapshot:
        def get(self, _section: Any, *, repo: str) -> Any:
            return section

    class Store:
        async def snapshot(self) -> Snapshot:
            return Snapshot()

    class Repos:
        async def list_all(self) -> list[dict[str, str]]:
            return [{"repo": "o/app", "forge": "github"}]

    class Runs:
        async def active_counts(self) -> dict[Any, int]:
            return {("github_workflow", "running"): 3}

        async def overdue_counts(self, *, grace_seconds: int) -> dict[str, int]:
            return {"github_workflow": 1}

    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        return httpx.Response(200, json={})

    async def refreshes() -> tuple[float, float, float]:
        backend = GitHubWorkflowBackend(http=httpx.AsyncClient(transport=httpx.MockTransport(hang)), probe_timeout=0.3)
        metrics = LoopMetrics()
        fetch = verification_runs_state(Runs(), {"github_workflow": backend}, Store(), Repos())
        snapshot = LoopSnapshot(
            metrics,
            {"verification_runs": SnapshotSource(fetch, lambda data: metrics.verification_state(**data))},
            ttl_seconds=0,
        )
        await snapshot.refresh()  # starts the probe, which hangs: the gauges are written all the same
        r = metrics.registry
        first = sample(r, "embry0_verification_runs_overdue", {"backend": "github_workflow"})
        await asyncio.sleep(0.5)  # past the probe's own timeout
        await snapshot.refresh()
        up = sample(r, "embry0_verification_backend_up", {"backend": "github_workflow"})
        errors = sample(r, "embry0_loop_snapshot_errors_total", {"source": "verification_runs"}) or 0.0
        return first, up, errors

    overdue, up, errors = asyncio.run(refreshes())
    assert overdue == 1, f"a run overdue reads {overdue}: the source waited on GitHub"
    assert (up, errors) == (0, 0), f"a GitHub that hangs reads up {up}, with {errors} source errors"


def test_the_local_runner_s_gauges_say_a_failed_self_test_and_a_paused_backend() -> None:
    metrics = LoopMetrics()
    r = metrics.registry
    for answer, value in ((True, 1), (False, 0), (None, -1)):
        metrics.verification_state(active={}, overdue={}, in_use=[], up=[], paused=["local_runner"], egress=answer)
        assert sample(r, "embry0_verification_egress_selftest_ok") == value, answer
        assert sample(r, "embry0_verification_backend_paused", {"backend": "local_runner"}) == 1
        assert sample(r, "embry0_verification_backend_paused", {"backend": "github_workflow"}) == 0
    metrics.verification_state(active={}, overdue={}, in_use=[], up=[])
    assert sample(r, "embry0_verification_backend_paused", {"backend": "local_runner"}) == 0, "it stays paused"


def test_the_snapshot_reads_the_self_test_and_the_pause_off_the_backends() -> None:
    """Without this the two alerts read gauges nothing ever moves."""
    import asyncio
    from typing import Any

    from embry0.metrics.wiring import verification_runs_state

    class Nothing:
        async def snapshot(self) -> Any:
            return self

        async def list_all(self) -> list[Any]:
            return []

        async def active_counts(self) -> dict[Any, int]:
            return {}

        async def overdue_counts(self, *, grace_seconds: int) -> dict[str, int]:
            return {}

    class Local:
        paused = True

        def egress_answer(self) -> bool:
            return False

    nothing: Any = Nothing()
    state = asyncio.run(verification_runs_state(nothing, {"local_runner": Local()}, nothing, nothing)())
    assert (state["paused"], state["egress"]) == (["local_runner"], False), state
    LoopMetrics().verification_state(**state)
    bare = asyncio.run(verification_runs_state(nothing, {"github_workflow": object()}, nothing, nothing)())
    assert (bare["paused"], bare["egress"]) == ([], None), bare
