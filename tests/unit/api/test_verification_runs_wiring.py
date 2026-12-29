"""Production puts the verification-run backends on the app, so readiness reads the backends it runs (spec 2026-12-10).

The readiness route reads ``app.state.verification_backends``: a repository
whose section names a backend that is not there reads as not ready
(``backend_down``). So this builds the app state the way production does and
checks the mapping is there and holds only backends, each under its own
name.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from unittest.mock import MagicMock

import pytest

from embry0.workflows.verification_runs.backend import BACKENDS, VerificationBackend


def test_production_puts_the_backends_it_runs_on_the_app() -> None:
    from embry0.api.app import _init_app_state, create_app

    app = create_app()
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),  # the repositories only keep the pool at construction
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    backends = getattr(app.state, "verification_backends", None)
    assert isinstance(backends, Mapping), "app.state.verification_backends must be the backends this process runs"
    for name, backend in backends.items():
        assert name in BACKENDS and isinstance(backend, VerificationBackend) and backend.name == name, (name, backend)


def test_production_hands_the_engine_to_the_graph_and_to_a_job_s_cancel() -> None:
    """The #369 class: the executor and the graph construct fine without the engine, and then every verification
    run ends without a verdict. Production passes it, over the app's own backends, and the graph reads it."""
    from embry0.api.app import _init_app_state, create_app
    from embry0.workflows.verification_runs.engine import VerificationRunEngine

    app = create_app()
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    engine = getattr(app.state, "verification_runs", None)
    assert isinstance(engine, VerificationRunEngine), "app.state.verification_runs must be the engine"
    assert engine.backends is app.state.verification_backends, "the engine runs the app's own backends"
    executor = app.state.issue_executor
    assert executor._verification_runs is engine, "the executor must be handed the engine"  # noqa: SLF001
    config = executor._build_graph_config("job-1")  # noqa: SLF001
    assert config["configurable"]["verification_runs"] is engine, "the graph's nodes must reach the engine"


def test_production_s_log_retention_blanks_the_runs_output_too() -> None:
    """The sweep is built in the lifespan, which a unit test does not run: its construction is read instead."""
    import inspect

    from embry0.api import app as app_module

    source = inspect.getsource(app_module.lifespan)
    sweep = source[source.index("JobLogRetentionSweep(") :][:400]
    assert "verification_runs=VerificationRunsRepository(db)" in sweep, (
        "production's job log retention must be handed the verification runs' repository (spec section 10)"
    )


def test_a_job_s_cancel_cancels_its_verification_runs() -> None:
    from embry0.services.issue_executor import IssueExecutor

    executor = IssueExecutor.__new__(IssueExecutor)
    engine = MagicMock()
    executor._verification_runs = engine  # noqa: SLF001
    executor._tasks_by_job = {}  # noqa: SLF001
    executor._sandbox = None  # noqa: SLF001

    async def go() -> None:
        from unittest.mock import AsyncMock

        executor._cleanup_job_volumes = AsyncMock()  # type: ignore[method-assign]  # noqa: SLF001
        executor._jobs = MagicMock(get=AsyncMock(return_value=None), update=AsyncMock())  # noqa: SLF001
        try:
            await executor.cancel_job("job-1")
        except Exception:  # noqa: BLE001 - the steps after the runs' cancel are not this test's
            pass

    asyncio.run(go())
    engine.cancel_job.assert_called_once_with("job-1")


def test_production_hands_the_engine_its_metrics() -> None:
    """The #369 class again: the engine counts nothing without its metrics, and then the alerts on errors and
    timeouts read counters that never move."""
    from embry0.api.app import _init_app_state, create_app
    from embry0.metrics.loop import LoopMetrics

    app = create_app()
    if getattr(app.state, "loop_metrics", None) is None:
        app.state.loop_metrics = LoopMetrics()
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    assert app.state.verification_runs.metrics is app.state.loop_metrics, "the engine must count on the app's metrics"


@pytest.mark.parametrize(
    ("dashboard", "page"),
    [
        ("https://embry0.example/", "https://embry0.example/jobs/job-1"),
        ("http://localhost:8200", ""),
        ("http://127.0.0.1:8200", ""),
        ("", ""),
    ],
)
def test_production_posts_the_runs_commit_statuses_with_the_forge_credential(dashboard: str, page: str) -> None:
    """Spec D4 and section 11: the engine posts a run's commit status; built without a poster it posts none. A run
    with no page of its own links its job's page on the dashboard, only at an address a reader on the forge could
    open: a loopback one (the default), or none, gives no link."""
    from embry0.api.app import _init_app_state, create_app
    from embry0.workflows.verification_runs.statuses import ForgeStatusPoster

    app = create_app()
    app.state.config.dashboard_public_url = dashboard
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    engine = app.state.verification_runs
    assert isinstance(engine.statuses, ForgeStatusPoster), "the engine must be handed the status poster"
    assert engine.statuses.access.credential_resolver is app.state.credential_resolver, "the forge credential"
    assert engine.job_page("job-1") == page, f"a dashboard at {dashboard!r} links {engine.job_page('job-1')!r}"


def test_production_runs_the_github_workflow_backend_with_what_it_cannot_work_without() -> None:
    """The #369 class: the backend constructs without the credential resolver, the credential health and the repos
    registry, and then every run is ``no_verify_credential``, a 401 quarantines nothing (section 6), readiness
    never refuses a verify repository embry0 runs jobs on, and no verify repository's GitHub id is kept (section
    17). The engine runs the same backend."""
    from embry0.api.app import _init_app_state, create_app
    from embry0.workflows.verification_runs.github_workflow import GitHubWorkflowBackend

    app = create_app()
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    backend = app.state.verification_backends.get("github_workflow")
    assert isinstance(backend, GitHubWorkflowBackend), app.state.verification_backends
    assert backend.credentials is app.state.credential_resolver, "the backend must resolve verify credentials"
    assert backend.health is app.state.credential_health, "a 401 must reach the credential health"
    assert backend.repos is app.state.repos_repo, "readiness must read the repos registry"
    assert backend.pins is app.state.verification_runs.repo, "the verify repository's GitHub id must be kept"
    assert backend.github_token == "test-token-32-characters-or-longer-x", "the target is read with the forge token"
    assert app.state.verification_runs.backends["github_workflow"] is backend, "the engine runs another backend"


def test_production_refuses_a_verify_repository_wherever_it_registers_or_stores_a_qa_config() -> None:
    """The #369 class: the registry and the QA-config store construct without their guard, and then every path that
    registers a repository, or stores a QA config (which registers it), registers a verify repository. Production
    hands both the guard, and the onboard pipeline's QA-config store too; each reads the app's settings at each write
    (the lifespan replaces the store)."""
    from embry0.api.app import _init_app_state, create_app
    from embry0.storage.repositories.repos import RegistrationRefused
    from tests.unit.api.v1.test_webhooks_verification_runs import FakeSettings

    app = create_app()
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    app.state.settings = FakeSettings("acme/verify")
    executor = app.state.issue_executor
    executor._settings = FakeSettings("acme/verify")  # noqa: SLF001
    onboard_store = executor._build_graph_config("job-1")["configurable"]["qa_configs_repo"]  # noqa: SLF001

    async def go() -> None:
        with pytest.raises(RegistrationRefused, match="verify repository"):
            await app.state.repos_repo.register("Acme/Verify", forge="github")
        for store in (app.state.qa_configs_repo, onboard_store):
            with pytest.raises(RegistrationRefused, match="verify repository"):
                await store.upsert_recorded("acme/verify", "version: 2\n")
            with pytest.raises(RegistrationRefused, match="verify repository"):
                await store.check_refused("acme/verify")  # what a write on the caller's transaction asks first

    asyncio.run(go())


def test_production_hands_the_local_runner_what_it_cannot_work_without() -> None:
    """The #369 class: without the settings store it knows no blocked target and keeps no runner image; without the
    runs' repository it cannot tell a live run's container from a leftover; without the credential it reads no private
    repository. It constructs all the same."""
    from unittest.mock import AsyncMock

    from embry0.api.app import _init_app_state, create_app
    from embry0.storage.repositories.verification_runs import VerificationRunsRepository
    from embry0.workflows.verification_runs.local_runner import LocalRunnerBackend

    app = create_app()
    app.state.config.verify_runner_docker_host = "unix:///run/some-verify/docker.sock"
    app.state.config.verify_runner_work_path = "/srv/verify/work"
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    backend = app.state.verification_backends["local_runner"]
    assert isinstance(backend, LocalRunnerBackend) and backend.api is not None and backend.problem == ""
    assert (backend.paths.socket, backend.paths.work_root) == ("/run/some-verify/docker.sock", "/srv/verify/work")
    assert backend.settings is app.state.settings and isinstance(backend.runs, VerificationRunsRepository)
    assert backend.wake == app.state.verification_runs.wake, "a run that ended waits for the engine's next poll"
    app.state.credential_resolver = MagicMock(resolve_forge=AsyncMock(return_value=MagicMock(secret="forge-secret")))
    assert backend.fetcher is not None
    assert asyncio.run(backend.fetcher.token_for("acme/app", "gitlab")) == "forge-secret"
    app.state.credential_resolver.resolve_forge.assert_awaited_once_with("acme/app", "gitlab")


def test_without_a_verify_daemon_the_local_runner_says_so_and_reaches_none() -> None:
    from embry0.api.app import _init_app_state, create_app

    app = create_app()
    app.state.config.verify_runner_docker_host = ""
    asyncio.run(
        _init_app_state(
            app=app,
            db=MagicMock(),
            database_url="postgresql://test/test",
            github_token="test-token-32-characters-or-longer-x",
        )
    )
    backend = app.state.verification_backends["local_runner"]
    assert backend.api is None and "VERIFY_RUNNER_DOCKER_HOST is not set" in backend.problem


def test_production_checks_the_verify_daemon_at_startup_and_every_ten_minutes() -> None:
    """Built in the lifespan, which a unit test does not run: its source is read instead. Without the loop a paused
    backend comes back only when a run asks, and the egress alert reads a self-test nobody makes."""
    import inspect

    from embry0.api import app as app_module

    source = inspect.getsource(app_module.lifespan)
    assert "async def _check_verify_daemon" in source, "production must check the verify daemon on its own"
    loop = source[source.index("async def _check_verify_daemon") :][:700]
    assert 'verification_backends["local_runner"].check()' in loop and "asyncio.sleep(600)" in loop
    assert "asyncio.create_task(_check_verify_daemon())" in loop
