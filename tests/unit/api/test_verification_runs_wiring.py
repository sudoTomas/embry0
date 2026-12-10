"""Production puts the verification-run backends on the app, so readiness reads the backends it runs (spec 2026-12-10).

The readiness route reads ``app.state.verification_backends``: a repository
whose section names a backend that is not there reads as not ready
(``backend_down``). So this builds the app state the way production does and
checks the mapping is there and holds only backends, each under its own
name; the backends of this release are none.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from unittest.mock import MagicMock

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
