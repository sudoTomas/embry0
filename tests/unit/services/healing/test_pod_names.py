"""A deploy that renames pods does not make a pod-named line read as healed (#833).

JSON loggers write the host name into every line (pino's ``hostname``), and
on Kubernetes that is the pod's name: ``<workload>-<pod-template hash>-<5
characters>``. The suffix is below the correlation-id rule's six characters,
so each pod's lines had a signature of their own. The fix's own deploy
replaces every pod, so the case's id went quiet while the error went on in the
new pods, and the new pods' lines were filed again as new.

A built-in rule now reads a Deployment's pod name as ``<workload>-<pod>``. A
line that differs from a case's only in id-like tokens a rule does not mask (a
DaemonSet's pod, an id the rules let through) is a similar line: seen since
the deploy, it makes the case ``inconclusive``, never ``healed``.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from embry0.services import log_signatures
from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import LogCluster, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from tests.unit.services.healing.watcher_harness import _as_entries

ALPHABET = "bcdfghjklmnpqrstvwxz2456789"
JSON = '{{"level":50,"pid":1,"hostname":"{pod}","msg":"payment provider rejected the settlement request"}}'


def _hash(rng: random.Random) -> str:
    """A pod-template hash as Kubernetes makes it: its alphabet's encoding of a decimal 32-bit number."""
    return "".join(ALPHABET[ord(c) % 27] for c in str(rng.getrandbits(32)))


def _suffix(rng: random.Random) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(5))


# ---- the rule ------------------------------------------------------------------


def test_every_generated_deployment_pod_name_reads_as_its_workload() -> None:
    rng = random.Random(833)
    missed = [
        pod
        for pod in (
            f"{rng.choice(['checkout', 'payment-api-v2', 'web'])}-{_hash(rng)}-{_suffix(rng)}" for _ in range(20_000)
        )
        if f"{pod.rsplit('-', 2)[0]}-<pod>" not in normalize_line(JSON.format(pod=pod))
    ]
    assert not missed, f"{len(missed)} of 20,000 Deployment pod names kept their pod: {missed[:3]}"


@pytest.mark.parametrize(
    ("line", "template"),
    [
        ("pod checkout-5d8f7bq9mx-x2k4p failed", "pod checkout-<pod> failed"),
        ("pod payment-api-v2-7d9f8c6b5-x2k4p failed", "pod payment-api-v2-<pod> failed"),
        ("deployer api-3-x2k4p finished", "deployer api-<pod> finished"),  # OpenShift: a version for a hash
        ("job backup-29012345-q8w7b done", "job backup-<pod> done"),  # CronJob: minutes for a hash
        ("web-0 restarted", "web-<n> restarted"),  # StatefulSet: already its ordinal
    ],
)
def test_the_forms_of_a_pod_name_the_rule_reads(line: str, template: str) -> None:
    assert normalize_line(line) == template, normalize_line(line)


@pytest.mark.parametrize(
    "line",
    [
        "proxy-https down",
        "db-pgsql slow",
        "render-html5 ok",
        "agent-x2k4p down",  # a DaemonSet's pod: left to the similar-lines check, by decision
        "spring-security-oauth2-client loaded",
        "redis-cache01-primary timeout",
        "node-c5xlarge-useast1a full",
        "pool-pg15primary-pg15replica timeout",
        "pod checkout-7c6b5d4f9z-q8w7e failed",  # 'e' is no character of a pod's suffix
    ],
)
def test_names_that_are_not_a_deployment_s_pod_keep_their_template(line: str) -> None:
    rule = getattr(log_signatures, "_mask_pod_names", None)
    assert rule is not None, "there is no pod name rule"
    assert "<pod>" not in normalize_line(line), normalize_line(line)


# ---- end to end ----------------------------------------------------------------

REPO = "owner/repo"
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def _service(db: DatabasePool) -> HealingCaseService:
    return HealingCaseService(HealingCasesRepository(db))


async def _record(db: DatabasePool, line: str, *, at: datetime, lines: int = 1) -> None:
    template = normalize_line(line)
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=lines,
                samples=[line],
                first_seen=at,
                last_seen=at + timedelta(minutes=10),
            )
        ],
        repo=REPO,
        observed_at=at,
    )


async def _case_on(db: DatabasePool, line: str, now: datetime) -> str:
    """#833's steps 1-2: a case on the line, seen in each hourly tick of the two days up to an hour before the fix,
    which deployed six hours ago."""
    template = normalize_line(line)
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Payment provider rejects settlements",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 3 * 24 * HOUR,
    )
    for hour in range(48):
        await _record(db, line, at=now - 54 * HOUR + hour * HOUR, lines=24)
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    return case_id


async def _judged(db: DatabasePool, case_id: str) -> tuple[list[str], dict[str, Any]]:
    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
    ).run_once()
    case = await _service(db).get(case_id)
    assert case is not None
    events = [e for e in case["events"] if e["event"] == "verdict_recorded"]
    return [e["detail"]["updates"]["healed_verdict"] for e in events], (
        events[0]["detail"]["updates"]["verdict_evidence"] if events else {}
    )


@pytest.mark.requires_postgres
async def test_a_deployment_s_new_pods_firing_after_the_fix_are_not_healed(db_with_migrations: DatabasePool) -> None:
    """#833 with Kubernetes' own names: the old pod's line before the fix, two new pods' after it."""
    db = db_with_migrations
    now = datetime.now(UTC)
    rng = random.Random(1)
    case_id = await _case_on(db, JSON.format(pod=f"checkout-{_hash(rng)}-{_suffix(rng)}"), now)
    new_hash = _hash(rng)
    await _record(db, JSON.format(pod=f"checkout-{new_hash}-{_suffix(rng)}"), at=now - 5 * HOUR)
    await _record(db, JSON.format(pod=f"checkout-{new_hash}-{_suffix(rng)}"), at=now - HOUR)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["not_healed"], f"the error going on in the new pods was judged {verdicts}"
    assert "similar_lines" not in evidence, f"the case's own line was counted as a line like it: {evidence}"


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param("agent-x2k4p", ["agent-q8w7b", "agent-m4n9v"], id="daemonset-pods"),
        pytest.param(
            "checkout-5d8f7bq9mx-x2k4p", ["checkout-7c6b5d4f9z-q8w7e", "checkout-7c6b5d4f9z-m3n9v"], id="issue"
        ),
    ],
)
async def test_a_renamed_host_the_rules_do_not_mask_makes_the_case_inconclusive(
    db_with_migrations: DatabasePool, before: str, after: list[str]
) -> None:
    """A DaemonSet's pods, and #833's own names (whose suffixes no Kubernetes pod has): the new hosts' lines are
    other signatures, but they differ from the case's only in an id-like token. On main the case is healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod=before), now)
    await _record(db, JSON.format(pod=after[0]), at=now - 5 * HOUR)
    await _record(db, JSON.format(pod=after[1]), at=now - HOUR)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["inconclusive"], f"a line like the case's fired since the fix and it was judged {verdicts}"
    assert evidence.get("similar_lines") == 2, f"the similar lines are not in the evidence: {evidence}"


@pytest.mark.requires_postgres
async def test_a_renamed_host_seen_only_in_a_quiet_window_makes_the_case_inconclusive(
    db_with_migrations: DatabasePool,
) -> None:
    """#841 and #833: the new pod's line fired since the fix in a window too quiet to be written, and only a quiet
    sighting kept it. It differs from the case's only in an id-like token: the case is inconclusive."""
    from embry0.storage.repositories.watcher_runs import QuietSighting, WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    template = normalize_line(JSON.format(pod="agent-q8w7b"))
    await WatcherRunsRepository(db).create(
        window_start=now - 2 * HOUR,
        window_end=now - HOUR,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[QuietSighting(signature_id(template), template, now - 90 * MINUTE)],
    )
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["inconclusive"], f"a line like the case's, seen only in a quiet window, made it {verdicts}"
    assert evidence.get("similar_lines") == 1, f"the quiet sighting is not in the evidence: {evidence}"


@pytest.mark.requires_postgres
async def test_another_stack_s_quiet_sighting_is_not_a_line_like_the_case_s(db_with_migrations: DatabasePool) -> None:
    from embry0.storage.repositories.watcher_runs import QuietSighting, WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    template = normalize_line(JSON.format(pod="agent-q8w7b"))
    await WatcherRunsRepository(db).create(
        window_start=now - 2 * HOUR,
        window_end=now - HOUR,
        action="skipped_quiet",
        repo="other/repo",
        quiet_sightings=[QuietSighting(signature_id(template), template, now - 90 * MINUTE)],
    )
    verdicts, _ = await _judged(db, case_id)
    assert verdicts == ["healed"], f"another stack's quiet sighting made the case {verdicts}"


@pytest.mark.requires_postgres
async def test_a_similar_line_before_the_fix_does_not_count(db_with_migrations: DatabasePool) -> None:
    """The guard: another pod's line before the fix, silence since. Healed as before."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    await _record(db, JSON.format(pod="agent-q8w7b"), at=now - 8 * HOUR)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["healed"], f"a similar line before the fix made the case {verdicts}: {evidence}"


@pytest.mark.requires_postgres
async def test_a_different_message_from_another_pod_is_not_similar(db_with_migrations: DatabasePool) -> None:
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    await _record(db, JSON.format(pod="agent-q8w7b").replace("rejected the settlement", "accepted the"), at=now - HOUR)
    verdicts, _ = await _judged(db, case_id)
    assert verdicts == ["healed"], f"another message from another pod made the case {verdicts}"


@pytest.mark.requires_postgres
async def test_the_database_outline_reads_as_designed(db_with_migrations: DatabasePool) -> None:
    rows = await db_with_migrations.fetch(
        "SELECT t, embry0_signature_outline(t) AS o FROM unnest($1::text[]) AS t",
        [
            '{"level":<n>,"hostname":"checkout-<hex>-x2k4p","msg":"payment provider rejected"}',
            "agent-xkqzp down",
            "settlement refused for record rec_k3v8q2m7x4n9p1z6w5t2r8y3: merchant suspended",
            "settlement refused for record <record>: merchant suspended",
            'violates unique constraint "idx_email_message_external_id"',
            "kept x-xkqzp-y and c.e.payments.SettlementClient",
            "cut inside abc12…",
        ],
    )
    outline = {r["t"]: r["o"] for r in rows}
    assert list(outline.values()) == [
        '{"level":<*>,"hostname":"<*>","msg":"payment provider rejected"}',
        "<*> down",
        "settlement refused for record <*>: merchant suspended",
        "settlement refused for record <*>: merchant suspended",
        'violates unique constraint "idx_email_message_external_id"',
        "kept x-xkqzp-y and c.e.payments.SettlementClient",
        "cut inside <*>…",
    ], outline


def test_attribution_reads_the_pod_placeholder_as_no_word() -> None:
    """A proposal's quoted line is matched to a cluster by its words: ``<pod>`` is a placeholder like ``<id>``, so
    every line from a pod would otherwise share the word "pod"."""
    from embry0.services.signature_attribution import words

    assert "pod" not in words(JSON.format(pod="checkout-7d9f8c6b5-x2k4p")), words(
        JSON.format(pod="checkout-7d9f8c6b5-x2k4p")
    )


@pytest.mark.requires_postgres
async def test_a_similar_line_before_a_case_s_own_deploy_does_not_count(db_with_migrations: DatabasePool) -> None:
    """Two cases of one stack, deployed three days and six hours ago: the sweep reads the stack's similar lines
    from the earlier deploy, and a line like the later case's, seen a day ago, is before that case's fix."""
    db = db_with_migrations
    now = datetime.now(UTC)
    later = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    earlier_line = "ERROR c.e.export.ExportJob : export failed for batch {pod}".format(pod="worker-x2k4p")
    service = _service(db)
    earlier = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Exports fail",
        signature=normalize_line(earlier_line),
        signature_id=signature_id(normalize_line(earlier_line)),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-42", "https://linear.test/ENG-42"),
        at=now - 5 * 24 * HOUR,
    )
    await _record(db, earlier_line, at=now - 4 * 24 * HOUR)
    await service.record_merge(
        str(earlier["id"]), merge_sha="m-2", resolution_path=ResolutionPath.EMBRY0, at=now - 4 * 24 * HOUR
    )
    await service.record_deploy(str(earlier["id"]), sha="d-2", marker_at=now - 3 * 24 * HOUR)
    await _record(db, JSON.format(pod="agent-q8w7b"), at=now - 24 * HOUR)
    verdicts, evidence = await _judged(db, later)
    assert verdicts == ["healed"], f"a line like the case's, seen before its own fix, made it {verdicts}: {evidence}"


def _template_before_the_pod_rule(line: str) -> str:
    """The template ``line`` had before pod names were masked: what a case opened then stores."""
    rule = getattr(log_signatures, "_mask_pod_names", None)
    original = log_signatures._RULES
    log_signatures._RULES = tuple(each for each in original if each is not rule)
    try:
        return normalize_line(line)
    finally:
        log_signatures._RULES = original


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("before", "after", "verdict"),
    [
        pytest.param(
            "checkout-5d8f7bq9mx-x2k4p",
            ["checkout-7c6b5d4f9z-q8w7b", "checkout-7c6b5d4f9z-m4n9v"],
            "not_healed",
            id="kubernetes-names",
        ),
        pytest.param(
            "checkout-5d8f7bq9mx-x2k4p",
            ["checkout-7c6b5d4f9z-q8w7e", "checkout-7c6b5d4f9z-m3n9v"],
            "inconclusive",
            id="issue-names",
        ),
    ],
)
async def test_a_case_opened_before_the_rule_on_a_pod_s_line_is_not_healed_when_new_pods_fire(
    db_with_migrations: DatabasePool, before: str, after: list[str], verdict: str
) -> None:
    """#833 for a case already open when the rule lands: its stored template keeps the old pod's suffix. The rule
    changes that template, so the watcher moves the case to its workload's line when new pods log it, and the sweep
    reads it firing; new pods whose names are not Kubernetes' leave the case not settled. On main: healed."""
    from tests.unit.services.healing.watcher_harness import build_watcher

    db = db_with_migrations
    now = datetime.now(UTC)
    stored = _template_before_the_pod_rule(JSON.format(pod=before))
    assert before in stored, f"the fixture: the old template keeps the pod: {stored}"
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Payment provider rejects settlements",
        signature=stored,
        signature_id=signature_id(stored),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 3 * 24 * HOUR,
    )
    case_id = str(case["id"])
    for hour in range(48):
        at = now - 54 * HOUR + hour * HOUR
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(stored),
                    template=stored,
                    count=24,
                    samples=[JSON.format(pod=before)] if hour == 0 else [],
                    first_seen=at,
                    last_seen=at + timedelta(minutes=10),
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    svc, linear, _ = build_watcher(db, repo=REPO, deliverables=["NO_ISSUE\nRATIONALE: known"] * 2)
    linear.states["ENG-41"] = "backlog"
    for hours, pod in zip((5, 1), after, strict=True):
        svc._fetch_log_entries = AsyncMock(  # type: ignore[method-assign]
            return_value=_as_entries([JSON.format(pod=pod)] * 3, base=now - hours * HOUR)
        )
        await svc.run_once()
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == [verdict], f"the error going on in new pods was judged {verdicts}: {evidence}"
