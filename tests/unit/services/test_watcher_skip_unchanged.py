"""Skip the paid analysis when nothing in the window changed (#291, SH-P3.3).

Every tick ran an LLM job even when the logs held nothing new: ~24 jobs/day at
~$0.44-0.55, about $13/day, and 258 of those ticks came back `no_issue`.

The decision has to fail toward *spending*: a window wrongly skipped is a fault
nobody looks at, which costs far more than one analysis. Several tests below
exist only to pin that direction.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from embry0.services.watcher_stacks import StackConfig, WatcherStack
from embry0.settings.sections import CATALOG
from embry0.storage.repositories.log_signatures import SignatureRow
from embry0.storage.repositories.watcher_runs import ANALYSED_ACTIONS, WATCHER_ACTIONS
from tests.unit.services.test_watcher import _config, _service

# 30 lines that all normalise to one template — one signature, count 30.
_LINES = [f"ERROR DNS resolve failed for host-{i}" for i in range(30)]
WINDOW_START = datetime(2026, 9, 21, 11, 0, tzinfo=UTC)


def _row(sig: str, *, last_window_count: int, last_seen_at: datetime | None = None) -> SignatureRow:
    # Anchored on the real clock, because run_once derives its window_start
    # from `now`. A fixed date here would sit in the future relative to the
    # window, silence would clamp to zero, and "steady" would be an accident of
    # the calendar rather than of the counts.
    seen = last_seen_at or (datetime.now(UTC) - timedelta(minutes=30))
    return SignatureRow(
        signature_id=sig,
        repo="owner/repo",
        template="t",
        first_seen_at=seen - timedelta(days=2),
        last_seen_at=seen,
        occurrence_count=500,
        ticks_seen=20,
        last_window_count=last_window_count,
        services=["svc"],
        sample_lines=["l"],
    )


def _svc(mode: str, *, prior: dict[str, SignatureRow] | None = None, open_ids: set[str] | None = None, **cfg):
    """A watcher whose settings document's watcher section skips unchanged windows in ``mode`` (#738)."""
    svc = _service(
        config=_config(log_clustering_mode="on", watcher_repo="owner/repo", **cfg),
        lines=_LINES,
        job_result={"job_id": "job-s1", "status": "completed", "result_summary": "NO_ISSUE"},
    )
    svc._signatures = MagicMock(
        rows_for=AsyncMock(return_value=prior if prior is not None else {}),
        record_window=AsyncMock(return_value=0),
    )
    svc._cases = MagicMock(
        open_signature_ids=AsyncMock(return_value=open_ids or set()),
        open_cases_of=AsyncMock(return_value=[]),
    )
    svc._recorder = MagicMock()
    svc._watcher_settings = AsyncMock(return_value=_section(skip_unchanged_mode=mode))
    return svc


async def _prior_matching(svc, *, count: int) -> dict[str, SignatureRow]:
    """The stored row for whatever signature this window actually produces.

    Computed from the module's own normaliser rather than a hard-coded hash, so
    a change to the clustering rules cannot leave this test pinning a signature
    that no longer occurs — the test would still pass while measuring nothing.
    """
    from embry0.services.log_signatures import cluster_entries

    entries = await svc._fetch_log_entries(WINDOW_START, WINDOW_START + timedelta(hours=1))
    clusters = cluster_entries(entries)
    assert clusters, "the fixture produced no clusters; this test would measure nothing"
    return {clusters[0].signature_id: _row(clusters[0].signature_id, last_window_count=count)}


# ---- the vocabulary --------------------------------------------------------


def test_no_change_is_a_recordable_action() -> None:
    assert "no_change" in WATCHER_ACTIONS


def test_no_change_consumes_its_window() -> None:
    """It must advance the query window and refresh the dead-man gauge.

    If it did not advance the window, every quiet tick would widen it, the
    counts would grow mechanically, and the spike test would then read that as
    a spike — paying for exactly the analysis this issue avoids.
    """
    assert "no_change" in ANALYSED_ACTIONS


# ---- the gate --------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unchanged_window_is_recorded_as_no_change_and_runs_no_job() -> None:
    svc = _svc("on")
    prior = await _prior_matching(svc, count=28)  # 30 now vs 28 before: steady
    svc._signatures.rows_for = AsyncMock(return_value=prior)

    out = await svc.run_once()

    assert out["action"] == "no_change", out
    svc._jobs.create.assert_not_awaited()
    assert out.get("detail") is None or "no new" in str(out.get("detail", ""))


@pytest.mark.asyncio
async def test_a_new_signature_is_always_analysed() -> None:
    svc = _svc("on", prior={})  # nothing on record: the signature is new
    out = await svc.run_once()
    assert out["action"] == "no_issue", out
    svc._jobs.create.assert_awaited()


@pytest.mark.asyncio
async def test_a_spiking_signature_is_analysed() -> None:
    svc = _svc("on")
    prior = await _prior_matching(svc, count=2)  # 30 now vs 2 before
    svc._signatures.rows_for = AsyncMock(return_value=prior)

    out = await svc.run_once()
    assert out["action"] == "no_issue", "a 15x spike was skipped"
    svc._jobs.create.assert_awaited()


@pytest.mark.asyncio
async def test_a_signature_returning_after_a_long_silence_is_analysed() -> None:
    svc = _svc("on")
    from embry0.services.log_signatures import cluster_entries

    entries = await svc._fetch_log_entries(WINDOW_START, WINDOW_START + timedelta(hours=1))
    sig = cluster_entries(entries)[0].signature_id
    # Silent for well over the six-hour regression threshold. window_start is
    # `now` minus an interval inside run_once, so anchor on the real clock.
    quiet_since = datetime.now(UTC) - timedelta(days=3)
    svc._signatures.rows_for = AsyncMock(return_value={sig: _row(sig, last_window_count=30, last_seen_at=quiet_since)})

    out = await svc.run_once()
    assert out["action"] == "no_issue", "a regressed signature was skipped"
    svc._jobs.create.assert_awaited()


# ---- the ladder ------------------------------------------------------------


@pytest.mark.asyncio
async def test_shadow_computes_the_decision_but_still_analyses() -> None:
    svc = _svc("shadow")
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=28))

    out = await svc.run_once()
    assert out["action"] == "no_issue", "shadow mode must not skip anything yet"
    svc._jobs.create.assert_awaited()


@pytest.mark.asyncio
async def test_off_never_skips() -> None:
    from structlog.testing import capture_logs

    svc = _svc("off")
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=28))

    with capture_logs() as logs:
        out = await svc.run_once()
    assert out["action"] == "no_issue"
    svc._jobs.create.assert_awaited()
    decided = [e for e in logs if e["event"] in {"watcher_skip_shadow", "watcher_skip_unchanged"}]
    assert decided == [], f"off computes no skip at all: {decided}"


@pytest.mark.asyncio
async def test_shadow_logs_the_skip_it_would_make_as_shadow() -> None:
    from structlog.testing import capture_logs

    svc = _svc("shadow")
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=28))
    with capture_logs() as logs:
        out = await svc.run_once()
    assert out["action"] == "no_issue"
    decided = [(e["event"], e.get("mode")) for e in logs if e["event"].startswith("watcher_skip_")]
    assert decided == [("watcher_skip_shadow", "shadow")], f"the section's shadow, logged as shadow: {decided}"


@pytest.mark.asyncio
async def test_an_unknown_mode_stored_on_a_stack_reads_as_the_section_s() -> None:
    """A mode is checked where it is written (the section, a stack's row), so a typo never reaches a tick; one a row
    holds from before reads as the section's, with a warning, as every section key of a stack does (#738)."""
    from structlog.testing import capture_logs

    svc = _svc("shadow", prior={})
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=28))
    with capture_logs() as logs:
        svc._config = StackConfig(
            svc._config, WatcherStack(repo="owner/repo", logql="{x=1}", settings={"skip_unchanged_mode": "ON!!"})
        )
    assert any(e["event"] == "watcher_stack_setting_invalid" for e in logs), logs
    out = await svc.run_once()
    assert out["action"] == "no_issue", f"the section's shadow analyses the window: {out}"
    svc._jobs.create.assert_awaited()


# ---- notable signatures that are already held ------------------------------


@pytest.mark.asyncio
async def test_a_notable_signature_already_open_as_a_case_is_not_re_analysed() -> None:
    """The tick right after a fault is filed: the signature is new to
    log_signatures but the finding is already in the ledger, so paying a model
    to re-describe it buys nothing — #290's dedupe would discard the proposal
    afterwards, having paid for it."""
    svc = _svc("on", prior={})
    from embry0.services.log_signatures import cluster_entries

    entries = await svc._fetch_log_entries(WINDOW_START, WINDOW_START + timedelta(hours=1))
    sig = cluster_entries(entries)[0].signature_id
    svc._cases.open_signature_ids = AsyncMock(return_value={sig})

    out = await svc.run_once()
    assert out["action"] == "no_change", out
    svc._jobs.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_notable_signature_held_under_an_id_the_rules_have_since_changed_is_not_re_analysed() -> None:
    """A case keeps the signature id its line had when it was opened. A rule
    added since gives the line a new id, which no case is keyed on; the
    case's stored template, normalized again, is still the line's, so the
    window is held and not paid for again."""
    svc = _svc("on", prior={})
    from embry0.services.log_signatures import cluster_entries, signature_id

    entries = await svc._fetch_log_entries(WINDOW_START, WINDOW_START + timedelta(hours=1))
    template = cluster_entries(entries)[0].template
    stored = template.replace("<n>", "17")  # what the line read as before the number rule existed
    assert signature_id(stored) != signature_id(template), "the fixture is meant to model a changed id"
    svc._cases.open_cases_of = AsyncMock(
        return_value=[{"id": "hc-1", "signature_id": signature_id(stored), "signature": stored}]
    )

    out = await svc.run_once()
    assert out["action"] == "no_change", f"a signature its open case holds under an earlier id was re-analysed: {out}"
    svc._jobs.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_unheld_notable_signature_is_enough_to_pay_for_the_window() -> None:
    """The over-skipping guard: a window holding a known fault AND a new one
    must still be analysed."""
    svc = _svc("on", prior={}, open_ids={"some-other-signature"})

    out = await svc.run_once()
    assert out["action"] == "no_issue", "a new signature was skipped because an unrelated case was open"
    svc._jobs.create.assert_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_ledger_analyses_rather_than_skips() -> None:
    """A ledger that cannot be read is not evidence that nothing changed.
    Fail toward spending: the expensive direction is the safe one."""
    svc = _svc("on", prior={})
    svc._cases.open_signature_ids = AsyncMock(side_effect=RuntimeError("db gone"))

    out = await svc.run_once()
    assert out["action"] == "no_issue"
    svc._jobs.create.assert_awaited()


@pytest.mark.asyncio
async def test_no_signature_memory_at_all_analyses() -> None:
    """A deployment with clustering off, or before anything was recorded, must
    behave exactly as it did before #291."""
    svc = _svc("on")
    svc._signatures = None

    out = await svc.run_once()
    assert out["action"] == "no_issue"
    svc._jobs.create.assert_awaited()


# ---- the saving ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_skipped_tick_does_not_assemble_the_briefing() -> None:
    """The briefing costs a Linear round trip, a GitHub round trip and a second
    Loki query. A tick that is about to skip should pay for none of them."""
    svc = _svc("on")
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=28))
    svc._assemble_briefing_sections = AsyncMock(  # type: ignore[method-assign]
        side_effect=AssertionError("the briefing was assembled for a tick that skipped")
    )

    out = await svc.run_once()
    assert out["action"] == "no_change"


@pytest.mark.asyncio
async def test_thresholds_come_from_configuration() -> None:
    """`watcher_spike_factor` etc. are read, not hard-coded — #297 moves them
    into the per-repo DB config and this is what proves they are wired."""
    svc = _svc("on", watcher_spike_factor=1.05, watcher_spike_min_count=1)
    # 30 now vs 28 before is steady at the 3x default, a spike at 1.05x.
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=28))

    out = await svc.run_once()
    assert out["action"] == "no_issue", "a lowered spike factor did not reach classify_window"


def test_config_exposes_the_thresholds() -> None:
    from embry0.config import Embry0Config

    config = Embry0Config(_env_file=None, database_url="postgresql://unused")
    assert not hasattr(config, "watcher_skip_unchanged_mode"), "the mode is the watcher section's, not a variable"
    assert _section().skip_unchanged_mode == "shadow", "#291 must ship in shadow, like every other new decider"
    assert config.watcher_spike_factor == 3.0
    assert config.watcher_spike_min_count == 10
    assert config.watcher_regression_silence_seconds == 21600


@pytest.mark.asyncio
async def test_the_mode_is_the_section_s_now_read_every_tick() -> None:
    """#738: whether an unchanged window is analysed is the settings document's watcher.skip_unchanged_mode, read
    every tick, so turning skipping on or off needs no restart; WATCHER_SKIP_UNCHANGED_MODE is no longer read."""
    svc = _svc("on", prior={})
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=30))
    svc._watcher_settings = AsyncMock(
        side_effect=[_section(skip_unchanged_mode="on"), _section(skip_unchanged_mode="shadow")]
    )
    first = await svc.run_once()
    assert first["action"] == "no_change", f"the section's on skips an unchanged window: {first}"
    second = await svc.run_once()
    assert second["action"] == "no_issue", f"the section turned to shadow between two ticks: analysed again: {second}"


@pytest.mark.asyncio
async def test_a_stack_s_own_mode_wins_over_the_section() -> None:
    """A stack's own skip_unchanged_mode (the deployment's to set on it) is read over the section's."""
    svc = _svc("on", prior={})
    svc._signatures.rows_for = AsyncMock(return_value=await _prior_matching(svc, count=30))
    svc._config = StackConfig(
        svc._config, WatcherStack(repo="owner/repo", logql="{x=1}", settings={"skip_unchanged_mode": "off"})
    )
    out = await svc.run_once()
    assert out["action"] == "no_issue", f"the stack's own off, over the section's on, analyses: {out}"


# ---- signatures an analysis found clean a moment ago (spec 2026-10-25) -----


def _regressed(svc_sig: str) -> dict[str, SignatureRow]:
    """A known signature back after more than the regression silence: notable on its own."""
    return {svc_sig: _row(svc_sig, last_window_count=30, last_seen_at=datetime.now(UTC) - timedelta(hours=8))}


async def _window_signature(svc) -> str:
    from embry0.services.log_signatures import cluster_entries

    entries = await svc._fetch_log_entries(WINDOW_START, WINDOW_START + timedelta(hours=1))
    return cluster_entries(entries)[0].signature_id


def test_skipped_known_is_recordable_and_consumes_its_window() -> None:
    assert "skipped_known" in WATCHER_ACTIONS and "skipped_known" in ANALYSED_ACTIONS


@pytest.mark.asyncio
async def test_a_returning_signature_found_clean_lately_is_not_paid_for_again() -> None:
    """A known warning that comes and goes reads as regressed on each return; an
    analysis that found nothing in it within the hours holds it."""
    svc = _svc("on")
    sig = await _window_signature(svc)
    svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    svc._signatures.clean_since = AsyncMock(return_value={sig: 30})

    out = await svc.run_once()
    assert out["action"] == "skipped_known", out
    svc._jobs.create.assert_not_awaited()
    since = svc._signatures.clean_since.await_args.kwargs["since"]
    assert timedelta(hours=23) < datetime.now(UTC) - since < timedelta(hours=25), "24 h is the default"


@pytest.mark.asyncio
async def test_a_clean_signature_that_grew_past_the_spike_factor_is_analysed() -> None:
    """The analysis read it at 5 lines; 30 now is more than 3x that: look again."""
    svc = _svc("on")
    sig = await _window_signature(svc)
    svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    svc._signatures.clean_since = AsyncMock(return_value={sig: 5})
    svc._signatures.mark_analysed = AsyncMock()

    out = await svc.run_once()
    assert out["action"] == "no_issue"
    svc._jobs.create.assert_awaited()


def _section(**values):
    """The settings document's watcher section holding ``values``, as a tick reads it (#738)."""
    section = CATALOG.get("watcher")
    if section is None:
        pytest.fail("the settings document has no watcher section: skip_known_hours is read from the environment")
    if "skip_unchanged_mode" not in section.fields:
        pytest.fail("the watcher section has no skip_unchanged_mode: whether a window is skipped is read from the env")
    return section.validate(values)


@pytest.mark.asyncio
async def test_an_unreadable_analysis_memory_analyses_and_zero_hours_turns_it_off() -> None:
    for section, clean in (
        (_section(skip_unchanged_mode="on"), AsyncMock(side_effect=RuntimeError("db gone"))),
        (_section(skip_unchanged_mode="on", skip_known_hours=0), None),
    ):
        svc = _svc("on")
        svc._watcher_settings = AsyncMock(return_value=section)
        sig = await _window_signature(svc)
        svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
        svc._signatures.clean_since = clean or AsyncMock(return_value={sig: 30})
        svc._signatures.mark_analysed = AsyncMock()

        out = await svc.run_once()
        assert out["action"] == "no_issue", section
        if clean is None:
            svc._signatures.clean_since.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_tick_reads_the_section_once_for_its_auto_accept_and_its_skip_check() -> None:
    """#742 review: the two readers of one tick read the same section, never one value each."""
    svc = _svc("on")
    svc._watcher_settings = AsyncMock(
        side_effect=[
            _section(skip_unchanged_mode="on", auto_accept=True, skip_known_hours=6),
            _section(skip_unchanged_mode="on", skip_known_hours=0),
        ]
    )
    svc._auto_acceptor = AsyncMock(return_value=[])
    sig = await _window_signature(svc)
    svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    svc._signatures.clean_since = AsyncMock(return_value={sig: 30})

    out = await svc.run_once()
    assert svc._watcher_settings.await_count == 1, f"read {svc._watcher_settings.await_count} times in one tick"
    assert svc._auto_acceptor.await_count == 1, "the tick's section turns auto-accept on"
    assert out["action"] == "skipped_known", f"the skip check reads the same section, 6 hours: {out}"


@pytest.mark.asyncio
async def test_how_long_a_clean_signature_is_held_is_the_section_s_now_under_the_stack_s_own() -> None:
    """#738: the deployment's watcher section, read every tick; a stack that sets skip_known_hours keeps its own."""
    reads = [
        _section(skip_unchanged_mode="on", skip_known_hours=6),
        _section(skip_unchanged_mode="on", skip_known_hours=0),
    ]
    svc = _svc("on")
    svc._watcher_settings = AsyncMock(side_effect=reads)
    sig = await _window_signature(svc)
    svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    svc._signatures.clean_since = AsyncMock(return_value={sig: 30})
    svc._signatures.mark_analysed = AsyncMock()

    first = await svc.run_once()
    assert first["action"] == "skipped_known", first
    since = svc._signatures.clean_since.await_args.kwargs["since"]
    assert timedelta(hours=5) < datetime.now(UTC) - since < timedelta(hours=7), (
        "the section's skip_known_hours as the tick read it"
    )
    detail = svc._runs.create.await_args.kwargs["detail"]
    assert "in the last 6 h" in detail, f"the run row says the hours the tick read: {detail}"
    svc._signatures.clean_since.reset_mock()
    second = await svc.run_once()
    assert second["action"] == "no_issue", "the section changed to 0 between two ticks: nothing is held, no restart"
    svc._signatures.clean_since.assert_not_awaited()

    own = _svc("on")
    own._config = StackConfig(
        own._config, WatcherStack(repo="owner/repo", logql="{x=1}", settings={"skip_known_hours": 12})
    )
    own._watcher_settings = AsyncMock(return_value=_section(skip_unchanged_mode="on", skip_known_hours=0))
    sig = await _window_signature(own)
    own._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    own._signatures.clean_since = AsyncMock(return_value={sig: 30})
    assert (await own.run_once())["action"] == "skipped_known", "the stack's own 12 hours, over the section's 0"
    since = own._signatures.clean_since.await_args.kwargs["since"]
    assert timedelta(hours=11) < datetime.now(UTC) - since < timedelta(hours=13)


@pytest.mark.asyncio
async def test_an_analysis_remembers_what_it_found_in_each_signature() -> None:
    svc = _svc("on")
    sig = await _window_signature(svc)
    svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    svc._signatures.clean_since = AsyncMock(return_value={})
    svc._signatures.mark_analysed = AsyncMock()

    out = await svc.run_once()
    assert out["action"] == "no_issue"
    call = svc._signatures.mark_analysed.await_args
    assert call.args[0] == {sig: len(_LINES)}
    assert call.kwargs["verdict"] == "no_issue" and call.kwargs["repo"] == "owner/repo"


@pytest.mark.asyncio
async def test_in_shadow_a_known_window_is_logged_and_still_analysed() -> None:
    svc = _svc("shadow")
    sig = await _window_signature(svc)
    svc._signatures.rows_for = AsyncMock(return_value=_regressed(sig))
    svc._signatures.clean_since = AsyncMock(return_value={sig: 30})
    svc._signatures.mark_analysed = AsyncMock()

    out = await svc.run_once()
    assert out["action"] == "no_issue"
    svc._jobs.create.assert_awaited()
