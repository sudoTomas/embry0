"""The production watcher is built with every repository it needs (#369).

`WatcherService.__init__` takes `signatures_repo` optionally, so omitting it is
not a TypeError — it is a watcher that clusters, logs a shadow comparison every
tick, and never writes a row. `log_signatures` was empty for the whole of
#289's shadow period because of exactly that.

This is asserted against the source rather than a live app because the wiring
lives in `lifespan`, which needs Docker and a database; `_init_app_state`, the
part the `api_client` fixture runs, does not build the watcher. The AST is
read rather than the text so reformatting cannot silently defeat the check.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

import embry0.api.app as app_module

#: Constructor arguments the deployed watcher cannot do its job without. Each
#: one is optional in the signature, so a missing one fails silently at
#: runtime rather than loudly at startup — which is the reason for this test.
REQUIRED_IN_PRODUCTION = (
    "config",
    "jobs_repo",
    "watcher_runs_repo",
    "integration_repo",
    "executor",
    "patterns_repo",
    "cases_repo",
    "case_recorder",
    "deploy_sync",
    # #369 — without this, clustering measures nothing.
    "signatures_repo",
    # #378 — without this the tick records an error instead of filing.
    "filer",
    # Spec 2026-10-25 — without this a stack's auto_accept setting does nothing.
    "auto_acceptor",
    # #172 — without this a mask stored after startup never reaches a tick.
    "signature_masks",
    # #169 — without this a stack's slop_policy never reaches its analyses or tickets.
    "slop_policy",
    # #738 — without this the settings document's watcher section never reaches a tick: auto-accept stays off.
    "watcher_settings",
    # #746 — without these a stack's row is read once, at startup: a PUT waits for a restart.
    "stack_reader",
    "filer_for",
)


def _watcher_service_call() -> ast.Call:
    source = pathlib.Path(app_module.__file__).read_text()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "WatcherService":
            return node
    pytest.fail("no WatcherService(...) construction found in embry0/api/app.py")


def test_production_wiring_passes_every_repository_the_watcher_needs() -> None:
    call = _watcher_service_call()
    passed = {kw.arg for kw in call.keywords if kw.arg}
    missing = [name for name in REQUIRED_IN_PRODUCTION if name not in passed]
    assert not missing, (
        f"embry0/api/app.py builds WatcherService without {missing}. "
        "Every one of these is an optional ctor argument, so the watcher will start "
        "and quietly do less than it reports."
    )


def test_signatures_repo_is_a_log_signatures_repository() -> None:
    """Pinned separately: passing the wrong repository here would satisfy the
    test above while still writing nothing to `log_signatures`."""
    call = _watcher_service_call()
    passed = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    node = passed.get("signatures_repo")
    assert node is not None, "signatures_repo is not passed at all"
    assert isinstance(node, ast.Attribute), f"expected app.state.<attr>, got {ast.dump(node)}"

    source = pathlib.Path(app_module.__file__).read_text()
    assigned = [
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Assign)
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Name)
        and n.value.func.id == "LogSignaturesRepository"
    ]
    assert assigned, "app.py never constructs a LogSignaturesRepository"
    targets = {ast.unparse(t) for a in assigned for t in a.targets}
    assert ast.unparse(node) in targets, (
        f"signatures_repo={ast.unparse(node)} is not the LogSignaturesRepository built in app.py "
        f"(that one is assigned to {sorted(targets)})"
    )


# ---- #312: the confirm-healed sweep ---------------------------------------


def _confirm_sweep_call() -> ast.Call:
    source = pathlib.Path(app_module.__file__).read_text()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ConfirmHealedSweep":
            return node
    pytest.fail("no ConfirmHealedSweep(...) construction found in embry0/api/app.py")


def test_confirm_healed_is_wired_with_the_signature_memory() -> None:
    """The sweep counts through `log_signatures`. Built without that repository
    it would read every signature as absent and call every case healed — the
    one wrong answer that closes a ticket."""
    passed = {kw.arg for kw in _confirm_sweep_call().keywords if kw.arg}
    for required in ("cases_repo", "cases_service", "signatures_repo", "config"):
        assert required in passed, f"ConfirmHealedSweep is built without {required!r}"


def test_confirm_healed_reads_each_stack_s_masks() -> None:
    """The sweep matches a watcher case's template against the lines the watcher recorded with its stack's own
    masks. Built without them, it matches with the built-in rules only: a line a mask folds never fits, its
    sightings since the deploy go unread, and a case whose line still fires reads as healed."""
    passed = {kw.arg: ast.unparse(kw.value) for kw in _confirm_sweep_call().keywords if kw.arg}
    assert passed.get("signature_masks") == "_stack_signature_masks(app)", (
        f"ConfirmHealedSweep must read each stack's masks as the watcher does, not {passed.get('signature_masks')!r}"
    )


def test_confirm_healed_reads_each_stack_s_learned_ids() -> None:
    """#832: a stack that applies what it learned makes its lines' templates with those decisions. Built without
    them, the sweep matches a case's template with the shape rule alone, and a line a decision folds reads as
    silent."""
    passed = {kw.arg: ast.unparse(kw.value) for kw in _confirm_sweep_call().keywords if kw.arg}
    assert passed.get("learned_ids") == "_stack_learned_ids(app)", (
        f"ConfirmHealedSweep must read each stack's learned ids, not {passed.get('learned_ids')!r}"
    )


def test_confirm_healed_reads_every_decision_a_stack_made() -> None:
    """#931: a case opened on a line its stack's decisions moved reads the line's rows under its other templates,
    which only every decision gives, whatever the stack applies now. Built without them, such a case reads its line's
    history since the move only, and a useless re-fix can read healed while the error goes on."""
    passed = {kw.arg: ast.unparse(kw.value) for kw in _confirm_sweep_call().keywords if kw.arg}
    assert passed.get("decided_ids") == "_stack_decided_ids(app)", (
        f"ConfirmHealedSweep must read every decision of each stack, not {passed.get('decided_ids')!r}"
    )


async def test_every_decision_is_read_whatever_the_stack_applies() -> None:
    """Turned off again, a stack's lines move back: the decisions that moved them still say where they were. The
    reader never asks what the stack applies (its ``learned_ids``), as ``_stack_learned_ids`` does."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    reader_for = getattr(app_module, "_stack_decided_ids", None)
    assert reader_for is not None, "the app reads no stack's every decision"
    decisions = {"frame": {0: "name"}}
    parts = SimpleNamespace(decisions=AsyncMock(return_value=(decisions, None)))
    stacks = SimpleNamespace(get=AsyncMock(side_effect=AssertionError("the stack's mode was read")))
    state = SimpleNamespace(signature_parts_repo=parts, watcher_stacks_repo=stacks)
    assert await reader_for(SimpleNamespace(state=state))("owner/repo") == decisions
    assert parts.decisions.await_args.kwargs == {"repo": "owner/repo"}, parts.decisions.await_args


def test_each_watcher_learns_its_ids() -> None:
    """#832: without the store, a watcher learns nothing, whatever its stack's learned_ids says."""
    source = pathlib.Path(app_module.__file__).read_text()
    calls = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "WatcherService"
    ]
    assert calls, "no WatcherService(...) construction in embry0/api/app.py"
    for call in calls:
        passed = {kw.arg: ast.unparse(kw.value) for kw in call.keywords if kw.arg}
        assert passed.get("parts_repo") == "app.state.signature_parts_repo", (
            f"a watcher is built without what its stack learned of its ids: {passed.get('parts_repo')!r}"
        )


def test_confirm_healed_counts_only_the_time_the_watcher_recorded() -> None:
    """#841: the sweep reads a case's silence from the signature memory, which runs behind the clock by up to a
    tick and has gaps. Built without the watcher's recorded time, it counts every minute since the deploy as
    observed, and a case whose line fires in time no tick has recorded yet reads as healed."""
    passed = {kw.arg: ast.unparse(kw.value) for kw in _confirm_sweep_call().keywords if kw.arg}
    assert passed.get("recorded_spans") == "app.state.watcher_runs_repo.recorded_spans", (
        f"ConfirmHealedSweep must read the time each stack's watcher recorded, not {passed.get('recorded_spans')!r}"
    )


@pytest.mark.asyncio
async def test_the_sweep_s_mask_reader_is_the_watcher_s_for_the_case_s_stack() -> None:
    from types import SimpleNamespace

    from embry0.services.watcher_stacks import WatcherStack

    reader = getattr(app_module, "_stack_signature_masks", None)
    assert reader is not None, "app.py has no mask reader for the confirm-healed sweep"
    mask = {"pattern": r"\brec_[a-z0-9]{7}\b", "replacement": "<record>"}
    rows = {"acme/widgets": WatcherStack(repo="acme/widgets", logql="{x=1}", settings={"signature_masks": [mask]})}

    class Stacks:
        async def get(self, repo: str) -> WatcherStack | None:
            return rows.get(repo)

    read = reader(SimpleNamespace(state=SimpleNamespace(watcher_stacks_repo=Stacks())))
    assert await read("acme/widgets") == [mask], "the sweep did not read the case's stack's masks"
    assert await read("acme/other") is None, "another stack's masks, or none, read as this one's"


def test_the_filer_is_built_per_stack() -> None:
    """A watcher whose filer is None files nowhere and records an error every
    tick. Since #378 the filer follows the stack's own tracker, not the
    deployment's Linear config — build_filer decides (tested in
    tests/unit/services/test_watcher_multi_stack.py)."""
    call = _watcher_service_call()
    passed = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    assert ast.unparse(passed["filer"]) == "filer_for(stack)", "the filer of the stack's own tracker"


def test_the_stack_table_is_wired_and_seeded_at_startup() -> None:
    """Without the seed an upgrading deployment starts with no stacks at all:
    the watcher would have nothing to watch until someone wrote a row."""
    source = pathlib.Path(app_module.__file__).read_text()
    tree = ast.parse(source)

    assigned = {
        ast.unparse(target)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if ast.unparse(node.value).startswith("WatcherStacksRepository(")
    }
    assert "app.state.watcher_stacks_repo" in assigned, "app.py never builds the stacks repository"

    seeded = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "seed_stacks"
    ]
    assert seeded, "app.py never seeds the env stack (services/watcher_stacks.seed_stacks)"


def _lifespan_calls(name: str) -> list[ast.Call]:
    source = pathlib.Path(app_module.__file__).read_text()
    return [
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Call) and name in {ast.unparse(n.func), *(ast.unparse(a) for a in n.args)}
    ]


def test_the_mask_tables_are_built_in_a_thread_before_any_stack_is_read() -> None:
    """The Unicode tables a mask is translated with take about a tenth of a second: built at startup, off the event
    loop, before the stacks' watchers are built (each reads its stack's masks) and their refused masks audited."""
    warmed = [c for c in _lifespan_calls("warm_mask_tables") if ast.unparse(c.func) == "asyncio.to_thread"]
    assert warmed, "app.py never builds the mask engine's tables in a thread at startup (linear_regex.warm)"
    audited = _lifespan_calls("_audit_refused_signature_masks")
    assert audited, "app.py never says at startup which stacks' stored masks their ticks leave out"
    built = [c for c in _lifespan_calls("StackConfig") if ast.unparse(c.func) == "StackConfig"]
    assert built, "no StackConfig(...) found in app.py: this test would measure nothing"
    first_read = min(c.lineno for c in [*built, *audited])
    assert warmed[0].lineno < first_read, (
        f"the tables are built at line {warmed[0].lineno}, after a stack's masks are first read at {first_read}"
    )


# ---- spec 2026-10-25: auto-accept ------------------------------------------


@pytest.mark.asyncio
async def test_the_auto_acceptor_accepts_through_the_case_route_as_its_own_actor(monkeypatch) -> None:
    """The draft is accepted by the path POST /cases/{id}/accept takes, under
    embry0:auto-accept given as itself (no request body), with an audit row of
    its own; the day's count is that actor's dispatches."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from embry0.api.v1 import cases as cases_api
    from embry0.orchestration.dispatch_actors import AUTO_ACCEPT
    from embry0.services.watcher_auto_accept import AutoAcceptBar
    from embry0.settings.sections.watcher import WATCHER

    now = datetime.now(UTC)
    draft = {
        "id": "hc-1",
        "origin": "watcher",
        "stage": "tracked",
        "severity": "high",
        "fixability": "code",
        "occurrence_count": 50,
        "issue_id": None,
        "tracked_at": now - timedelta(days=2),
    }
    accepted: list[tuple[str, str]] = []

    async def accept_case_as(case_id, request, cases, *, actor, run_with=None):
        accepted.append((case_id, actor))
        return {"job_id": "job-9"}

    audits: list[tuple[str, str]] = []

    async def emit_audit(db, action, *, actor, **kw):
        audits.append((action, actor))

    monkeypatch.setattr(cases_api, "accept_case_as", accept_case_as)
    monkeypatch.setattr("embry0.audit.helpers.emit_audit", emit_audit)
    db = SimpleNamespace(fetchval=AsyncMock(return_value=0))
    app = SimpleNamespace(
        state=SimpleNamespace(
            db=db,
            config=SimpleNamespace(audit_log_path=None),
            healing_cases_repo=SimpleNamespace(
                tracked_watcher_drafts=AsyncMock(return_value=[draft]), get=AsyncMock(return_value=draft)
            ),
            proposals_repo=SimpleNamespace(decisions=AsyncMock(return_value={})),
        )
    )

    done = await app_module._watcher_auto_acceptor(app)("owner/repo", AutoAcceptBar.from_settings(WATCHER.defaults()))
    assert done == [{"case_id": "hc-1", "job_id": "job-9"}]
    assert accepted == [("hc-1", AUTO_ACCEPT)]
    assert audits == [("case_auto_accepted", AUTO_ACCEPT)]
    assert db.fetchval.await_args.args[1] == AUTO_ACCEPT, "the day's cap counts the auto-accept actor's jobs"
    assert db.fetchval.await_args.args[4] == "owner/repo", "#172: and only this stack's repository's"


# ---- #172: a stack's signature masks, read every tick ----------------------


def test_each_watcher_reads_its_own_stacks_masks() -> None:
    """Pinned separately: another stack's reader, or one built once at startup, would
    satisfy the test above and still read the wrong masks or none after a PUT."""
    passed = {kw.arg: ast.unparse(kw.value) for kw in _watcher_service_call().keywords if kw.arg}
    assert passed.get("signature_masks") == "_watcher_signature_masks(app, stack.repo)", (
        f"each watcher must read its own stack's masks every tick, not {passed.get('signature_masks')!r}"
    )


@pytest.mark.asyncio
async def test_the_mask_reader_reads_the_stacks_row_now() -> None:
    from types import SimpleNamespace

    import structlog

    from embry0.services.watcher_stacks import WatcherStack

    reader_for = getattr(app_module, "_watcher_signature_masks", None)
    assert reader_for is not None, "app.py has no reader for a stack's signature masks"
    mask = {"pattern": r"\brec_[a-z0-9]{7}\b", "replacement": "<record>"}
    rows = {
        "acme/widgets": WatcherStack(repo="acme/widgets", logql="{x=1}", settings={"signature_masks": [mask]}),
        "acme/legacy": WatcherStack(
            repo="acme/legacy", logql="{x=1}", settings={"signature_masks": [{"pattern": "("}]}
        ),
    }

    class Stacks:
        async def get(self, repo: str) -> WatcherStack | None:
            return rows.get(repo)

    app = SimpleNamespace(state=SimpleNamespace(watcher_stacks_repo=Stacks()))
    assert await reader_for(app, "acme/widgets")() == [mask]
    assert await reader_for(app, "acme/gone")() is None, "no row is not the same as no masks"

    from embry0.services import watcher_stacks

    getattr(watcher_stacks, "_REPORTED", {}).pop("acme/legacy", None)
    with structlog.testing.capture_logs() as logs:
        assert await reader_for(app, "acme/legacy")() == [], "a stored value that no longer checks reads as none"
    assert any(e["event"] == "watcher_signature_masks_refused" and e["stack"] == "acme/legacy" for e in logs)

    rows["acme/widgets"] = WatcherStack(repo="acme/widgets", logql="{x=1}")
    assert await reader_for(app, "acme/widgets")() == [], "the reader read the row once, not every call"
