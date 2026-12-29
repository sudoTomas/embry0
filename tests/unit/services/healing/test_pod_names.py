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
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from embry0.services import log_signatures
from embry0.services.healing.confirm_sweep import ConfirmHealedSweep
from embry0.services.healing.lifecycle import ResolutionPath
from embry0.services.healing.service import HealingCaseService, TrackerRef
from embry0.services.log_signatures import EarlierTemplate, LogCluster, compile_masks, normalize_line, signature_id
from embry0.storage.database import DatabasePool
from embry0.storage.repositories.healing_cases import HealingCasesRepository
from embry0.storage.repositories.log_signatures import LogSignaturesRepository
from tests.unit.services.healing.watcher_harness import _as_entries

ALPHABET = "bcdfghjklmnpqrstvwxz2456789"
#: The characters of a pod-template hash, ``SafeEncodeString``'s ten.
HASH_CHARACTERS = "456789bcdf"
JSON = '{{"level":50,"pid":1,"hostname":"{pod}","msg":"payment provider rejected the settlement request"}}'


def _hash(rng: random.Random) -> str:
    """A pod-template hash as Kubernetes makes it: its alphabet's encoding of a decimal 32-bit number, each digit's
    byte taken modulo 27, so only ten of the alphabet's characters appear (``SafeEncodeString``)."""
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
        ("pod checkout-5d8f7b49c6-x2k4p failed", "pod checkout-<pod> failed"),
        ("pod payment-api-v2-7d9f8c6b5-x2k4p failed", "pod payment-api-v2-<pod> failed"),
        ("pod web-8d4-x2k4p failed", "pod web-<pod> failed"),  # a short hash, as a small decimal number makes
        ("deployer api-3-x2k4p finished", "deployer api-<pod> finished"),  # OpenShift: a version for a hash
        ("job backup-29012345-q8w7b done", "job backup-<pod> done"),  # CronJob: minutes for a hash
        ("pod checkout-4093721955-x2k4p failed", "pod checkout-<pod> failed"),  # an older controller's decimal hash
        ("web-0 restarted", "web-<n> restarted"),  # StatefulSet: already its ordinal
    ],
)
def test_the_forms_of_a_pod_name_the_rule_reads(line: str, template: str) -> None:
    assert normalize_line(line) == template, f"{line!r} read as {normalize_line(line)!r}, not {template!r}"


@pytest.mark.parametrize(
    ("stored", "again"),
    [
        ("pod checkout-<hex>-x2k4p failed", "pod checkout-<pod> failed"),
        ("deployer api-<n>-x2k4p finished", "deployer api-<pod> finished"),  # OpenShift
    ],
)
def test_a_template_stored_before_the_rule_reads_as_its_workload_s_when_read_again(stored: str, again: str) -> None:
    """A template stored before the rule, its hash or number folded already, is its workload's line when read again
    (#793's path for an open case)."""
    read = EarlierTemplate.of(stored).again
    assert read == again, f"the stored {stored!r} read again as {read!r}, not {again!r}"


def test_a_cut_template_stored_before_the_rule_reads_as_its_workload_s_when_read_again() -> None:
    """A long line's template is cut. Stored before the rule, with a pod's hash folded in its head, it is read again
    by its head: today's rules change that head, and it holds the workload's line."""
    line = JSON.format(pod="checkout-5d8f7b49c6-x2k4p").replace("request", "request " + "and retried " * 60)
    stored = _template_before_the_pod_rule(line)
    assert stored.endswith(log_signatures.CUT_MARK) and "checkout-<hex>-x2k4p" in stored, f"the fixture: {stored}"
    earlier = EarlierTemplate.read(stored)
    assert earlier is not None, "a cut template stored before the rule reads as unchanged by it"
    assert earlier.head is not None and "checkout-<pod>" in earlier.head, f"its head read again: {earlier.head}"
    assert earlier.holds(
        normalize_line(
            JSON.format(pod="checkout-7c6b5d4f96-q8w7b").replace("request", "request " + "and retried " * 60)
        )
    ), "the cut template does not hold its workload's line from another pod"


@pytest.mark.parametrize(
    ("mask", "line", "template"),
    [
        (
            {"pattern": "0x[0-9a-f]+", "replacement": "<hex>"},
            "peer tls-0x9f86d081884c7d65-sshfs",
            "peer tls-<hex>-sshfs",
        ),
        ({"pattern": "v[0-9]+", "replacement": "<n>"}, "release api-v12-sshfs ready", "release api-<n>-sshfs ready"),
    ],
    ids=["hex", "number"],
)
def test_a_stack_mask_s_placeholder_on_a_line_is_no_pod_s_hash(mask: dict[str, str], line: str, template: str) -> None:
    """The second review's F4: a stack's mask runs before the built-in rules, and its ``<hex>`` or ``<n>`` says
    nothing about a pod. Read as a hash, two hosts that differ in the word after it were one line."""
    read = normalize_line(line, compile_masks([mask]))
    assert read == template, f"{line!r} under the mask read as {read!r}, not {template!r}"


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
        "pod checkout-5d8f7b49c6-q8w7e failed",  # a hash of the right characters, a suffix with a vowel
        # The first review's false folds: no hash of Kubernetes' ten characters before the suffix.
        "host orders-prd-mssql down",  # 'prd': three of the suffix alphabet's characters, none of the hash's
        "host orders-prd-pgsql down",
        "tls-9f86d081884c7d65-https up",  # a hex run of another alphabet and length, before the hex rule reads it
        "release api-2bc7d9f-pgsql",  # a short git sha with a character of the alphabet that is no hash's
        # The rule's edges.
        "node gke-pool-5d8f7b49c6-x2k4 ready",  # a suffix of four
        "pod checkout-5d8f7b49c6b-x2k4p failed",  # a hash of eleven
        "path x_checkout-5d8f7b49c6-x2k4p",  # a word character before the name
        "path Q-checkout-5d8f7b49c6-x2k4p",  # a hyphen before the name
        "pod checkout-5d8f7b49c6-x2k4p-pod",  # a hyphen after the suffix
        "job sync-1734567890123-q8w7b done",  # a number of 13 digits, an epoch in milliseconds
    ],
)
def test_names_that_are_not_a_deployment_s_pod_keep_their_template(line: str) -> None:
    """On a tree without the rule these hold too: they are its edges, and the lines it must not fold."""
    assert "<pod>" not in normalize_line(line), f"{line!r} was read as a pod: {normalize_line(line)!r}"


@pytest.mark.parametrize("character", sorted(set("abcdefghijklmnopqrstuvwxyz0123456789") - set(HASH_CHARACTERS)))
def test_a_hash_with_a_character_kubernetes_never_writes_there_is_no_pod_s(character: str) -> None:
    """Each character outside the hash's ten, in a hash of seven (below the hex rule's eight)."""
    line = f"pod checkout-5d8f7b{character}-x2k4p failed"
    assert "<pod>" not in normalize_line(line), f"{line!r} was read as a pod: {normalize_line(line)!r}"


#: Five-character words of the suffix's alphabet that name a protocol, a format or a file system (the second review's).
NO_POD_WORDS = "btrfs dhcp6 html5 http2 httpd https mssql pgsql pkcs7 pkcs8 rtmps smtps tcp46 tmpfs xhtml xmlns".split()


@pytest.mark.parametrize("word", NO_POD_WORDS)
def test_a_name_that_ends_in_a_protocol_s_or_a_format_s_word_is_no_pod(word: str) -> None:
    """A port then its protocol (``listener-443-https``), a hash's shape before it, or a template stored with a
    <hex> or <n> before it: the second review measured the decimal folds at 80 % of port and protocol names."""
    for line in (f"peer listener-443-{word}", f"peer checkout-5d8f7b49c6-{word}"):
        assert "<pod>" not in normalize_line(line), f"{line!r} was read as a pod: {normalize_line(line)!r}"
    for stored in (f"peer tls-<hex>-{word}", f"peer listener-<n>-{word}"):
        again = EarlierTemplate.of(stored).again
        assert again == stored, f"the stored {stored!r} read again as {again!r}"


def test_the_words_a_pod_s_suffix_is_refused_as_are_whole_words_only() -> None:
    """A suffix that only opens like one of them is a pod's."""
    read = normalize_line("pod checkout-5d8f7b49c6-httpz failed")
    assert read == "pod checkout-<pod> failed", f"a suffix that opens like 'https' read as {read!r}"


@pytest.mark.parametrize(
    ("line", "once", "again"),
    [
        ("peer tls-9f86d081884c7d65-sshfs up", "peer tls-<hex>-sshfs up", "peer tls-<pod> up"),  # no hash's hex
        ("peer api-1.25-sshfs up", "peer api-<n>-sshfs up", "peer api-<pod> up"),  # a decimal
        ("peer sync-1734567890123-sshfs up", "peer sync-<hex>-sshfs up", "peer sync-<pod> up"),  # 13 digits
    ],
    ids=["hex-run", "decimal", "long-number"],
)
def test_a_template_with_a_hex_or_a_number_before_a_vowel_less_word_reads_as_a_pod_s_when_read_again(
    line: str, once: str, again: str
) -> None:
    """A known limit: a hex run of another shape, a decimal or a long number before a five-character vowel-less word
    (none of :data:`NOT_A_POD_SUFFIX`) is folded to <hex> or <n> and kept, so its template reads as a pod's when read
    again: that is how a template stored before the rule moves. A case on it is settled by its own raw samples."""
    read = normalize_line(line)
    assert read == once, f"the fixture: {read!r}"
    read_again = EarlierTemplate.of(read).again
    assert read_again == again, f"the limit changed: say so where it is listed ({read_again!r})"


# ---- end to end ----------------------------------------------------------------

REPO = "owner/repo"
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def _service(db: DatabasePool) -> HealingCaseService:
    return HealingCaseService(HealingCasesRepository(db))


async def _record(db: DatabasePool, line: str, *, at: datetime, lines: int = 1, samples: bool = True) -> None:
    template = normalize_line(line)
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=lines,
                samples=[line] if samples else [],
                first_seen=at,
                last_seen=at + timedelta(minutes=10),
            )
        ],
        repo=REPO,
        observed_at=at,
    )


async def _case_on(db: DatabasePool, line: str, now: datetime, *, samples: bool = True) -> str:
    """#833's steps 1-2: a case on the line, seen in each hourly tick of the two days up to an hour before the fix,
    which deployed six hours ago (``samples``: its rows keep the raw line)."""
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
        await _record(db, line, at=now - 54 * HOUR + hour * HOUR, lines=24, samples=samples)
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    return case_id


async def _judged(
    db: DatabasePool, case_id: str, masks: list[dict[str, str]] | None = None
) -> tuple[list[str], dict[str, Any]]:
    await ConfirmHealedSweep(
        cases_repo=HealingCasesRepository(db),
        cases_service=_service(db),
        signatures_repo=LogSignaturesRepository(db),
        config=SimpleNamespace(watcher_repo=REPO),
        commenter=AsyncMock(),
        signature_masks=AsyncMock(return_value=masks) if masks is not None else None,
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
    ("before", "kept", "after", "verdict"),
    [
        pytest.param(
            "checkout-5d8f7b4-x2k4p",
            "checkout-5d8f7b4-x2k4p",
            ["checkout-7c6b5d4f96-q8w7b", "checkout-7c6b5d4f96-m4n9v"],
            "not_healed",
            id="kubernetes-names",
        ),
        pytest.param(
            "checkout-5d8f7b49c6-x2k4p",
            "checkout-<hex>-x2k4p",
            ["checkout-7c6b5d4f96-q8w7b", "checkout-7c6b5d4f96-m4n9v"],
            "not_healed",
            id="a-hash-the-hex-rule-folded",
        ),
        pytest.param(
            "checkout-5d8f7b4-x2k4p",
            "checkout-5d8f7b4-x2k4p",
            ["checkout-7c6b5d4f9z-q8w7e", "checkout-7c6b5d4f9z-m3n9v"],
            "inconclusive",
            id="issue-names",
        ),
    ],
)
async def test_a_case_opened_before_the_rule_on_a_pod_s_line_is_not_healed_when_new_pods_fire(
    db_with_migrations: DatabasePool, before: str, kept: str, after: list[str], verdict: str
) -> None:
    """#833 for a case already open when the rule lands: its stored template keeps the old pod's suffix. The rule
    changes that template, so the watcher moves the case to its workload's line when new pods log it, and the sweep
    reads it firing; new pods whose names are not Kubernetes' leave the case not settled. On main: healed."""
    from tests.unit.services.healing.watcher_harness import build_watcher

    db = db_with_migrations
    now = datetime.now(UTC)
    stored = _template_before_the_pod_rule(JSON.format(pod=before))
    assert kept in stored, f"the fixture: the old template keeps the pod as {kept!r}: {stored}"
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


# ---- the first review: false folds, the similar read's bounds -----------------------------------------------------

#: A peer's line, as a JSON logger writes it: a host name the pod rule must not read as a pod.
PEER = '{{"level":50,"msg":"connection terminated unexpectedly","peer":"{host}"}}'


@dataclass
class _Played:
    """What a played history gave: the case's first verdict and when, past the deploy, and each move of the case."""

    case_id: str
    verdict: str | None = None
    after: timedelta | None = None
    moves: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)


#: The hour a played case opens: the hour after its own line first fired, as a finding is anchored on a recorded line.
OPEN_HOUR = 6


async def _played(
    db: DatabasePool,
    rare: str,
    dense: str | None = None,
    *,
    masks: list[dict[str, str]] | None = None,
    fixed: bool = False,
    hours: int | None = None,
    dense_goes_on: bool = False,
    dense_quiet: bool = False,
) -> _Played:
    """The reviews' fold histories, in time order: hourly ticks with real clustering and the watcher's own re-key of
    its open cases, and a sweep every half hour after the deploy on recorded time. The case is ``rare``'s error, every
    ten hours from hour 5, which its fix does not stop (``fixed``: does). ``dense`` fires every hour and stops at the
    deploy, as a deploy's restart clears it (``dense_goes_on``: it goes on, its own error; ``dense_quiet``: after the
    deploy its windows are quiet, so only quiet sightings keep it). With ``hours``, only that many hours are played
    and nothing is swept."""
    from embry0.services.log_signatures import LogEntry, cluster_entries
    from embry0.storage.repositories.watcher_runs import QuietSighting, WatcherRunsRepository
    from tests.unit.services.healing.watcher_harness import build_watcher

    stack_masks = masks or []
    compiled = compile_masks(stack_masks)
    t0 = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
    deploy = t0 + 78 * HOUR
    rare_line, dense_line = PEER.format(host=rare), PEER.format(host=dense) if dense else None
    service, runs = _service(db), WatcherRunsRepository(db)
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[], watcher_signature_masks=stack_masks)
    stored = normalize_line(rare_line, compiled)
    played = _Played(case_id="")
    hour = 1
    while played.verdict is None and t0 + hour * HOUR <= deploy + 2 * 24 * HOUR and (hours is None or hour <= hours):
        at = t0 + hour * HOUR
        start = at - HOUR
        raw = [rare_line] * 2 if hour % 10 == 5 and not (fixed and at > deploy) else []
        quiet = dense_quiet and dense_line is not None and at > deploy and not raw
        raw += [dense_line] * 2 if dense_line and (at <= deploy or dense_goes_on) and not quiet else []
        entries = [
            LogEntry(line=line, timestamp=start + timedelta(minutes=5 + 7 * n), service="svc")
            for n, line in enumerate(raw)
        ]
        clusters = cluster_entries(entries, masks=compiled)
        if clusters:
            read_time = await svc._read_time(start, at, start)
            await LogSignaturesRepository(db).record_window(clusters, repo=REPO, observed_at=start, read_time=read_time)
        dense_template = normalize_line(dense_line, compiled) if quiet and dense_line else ""
        await runs.create(
            window_start=start,
            window_end=at,
            action="skipped_quiet" if quiet else "no_change",
            log_lines=max(len(raw), 8),
            repo=REPO,
            recorded_from=start,
            recorded_to=at - 2 * MINUTE,
            quiet_sightings=[QuietSighting(signature_id(dense_template), dense_template, start + 5 * MINUTE, 2)]
            if quiet
            else None,
        )
        if played.case_id and clusters:
            svc._now = lambda when=at: when  # type: ignore[method-assign]
            await svc._rekey_held_cases(clusters, compiled)
            case = await service.get(played.case_id)
            assert case is not None
            if case["signature"] != (played.moves[-1] if played.moves else stored):
                played.moves.append(case["signature"])
        if hour == OPEN_HOUR:
            case = await service.open_case(
                repo=REPO,
                origin="watcher",
                title="Connection terminated",
                signature=stored,
                signature_id=signature_id(stored),
                signature_source="evidence",
                tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
                at=at,
            )
            played.case_id = str(case["id"])
        if at == deploy:
            await service.record_merge(
                played.case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=at - HOUR
            )
            await service.record_deploy(played.case_id, sha="d-1", marker_at=at)
        for half in (at, at + 30 * MINUTE):
            if half > deploy and played.verdict is None and hours is None:
                await ConfirmHealedSweep(
                    cases_repo=HealingCasesRepository(db),
                    cases_service=service,
                    signatures_repo=LogSignaturesRepository(db),
                    config=SimpleNamespace(watcher_repo=REPO),
                    clock=lambda when=half: when,
                    signature_masks=AsyncMock(return_value=stack_masks),
                    recorded_spans=runs.recorded_spans,
                ).run_once()
                found = await service.get(played.case_id)
                assert found is not None
                events = [e for e in found["events"] if e["event"] == "verdict_recorded"]
                if events:
                    updates = events[0]["detail"]["updates"]
                    played.verdict, played.after = updates["healed_verdict"], half - deploy
                    played.evidence = updates.get("verdict_evidence") or {}
        hour += 1
    return played


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("rare", "dense"),
    [
        ("orders-prd-mssql", "orders-prd-pgsql"),
        ("tls-9f86d081884c7d65-https", "tls-9f86d081884c7d65-pgsql"),
        ("orders-primary-mssql", "orders-primary-pgsql"),
    ],
    ids=["hosts", "a-hex-run-then-a-word", "control"],
)
async def test_two_hosts_the_pod_rule_must_not_fold_are_judged_apart(
    db_with_migrations: DatabasePool, rare: str, dense: str
) -> None:
    """The first review's F1 and F2. Folded into one line, the case's window is the dense line's, and it read healed
    four hours after the fix; apart, the case's own error is back at +7 h."""
    played = await _played(db_with_migrations, rare, dense)
    assert played.verdict == "not_healed", (
        f"the rare host's error, back at +7 h, was judged {played.verdict} at +{played.after} beside {dense!r}"
    )


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("mask", "rare", "dense"),
    [
        (
            {"pattern": "0x[0-9a-f]+", "replacement": "<hex>"},
            "tls-0x9f86d081884c7d65-sshfs",
            "tls-0x9f86d081884c7d65-nfsd4",
        ),
        ({"pattern": "v[0-9]+", "replacement": "<n>"}, "web-v12-sshfs", "web-v12-nfsd4"),
    ],
    ids=["hex", "number"],
)
async def test_two_hosts_a_stack_mask_s_placeholder_leaves_apart_are_judged_apart(
    db_with_migrations: DatabasePool, mask: dict[str, str], rare: str, dense: str
) -> None:
    """The second review's F4: a stack's mask writes <hex> or <n> where the hosts differ only after it. Read as a pod's
    hash, the two were one line and the case read healed four hours after the fix; main reads not_healed at +7 h."""
    played = await _played(db_with_migrations, rare, dense, masks=[mask])
    assert played.verdict == "not_healed", (
        f"the rare host's error, back at +7 h, was judged {played.verdict} at +{played.after} beside {dense!r}"
    )


#: The second review's F3, F3n and F3d: a case on a template that reads as a pod's when read again, beside another
#: host's line that today's rules make that pod's line.
MIS_MOVES = [
    pytest.param("tls-9f86d081884c7d65-sshfs", "tls-5d8f7b49c6-nfsd4", id="a-hex-run-beside-a-hash"),
    pytest.param("tls-9f86d081884c7d65-sshfs", "tls-20261215-nfsd4", id="a-hex-run-beside-a-date"),
    pytest.param("web-1.25-sshfs", "web-125-nfsd4", id="a-decimal-beside-a-number"),
]


@pytest.mark.requires_postgres
@pytest.mark.parametrize(("rare", "dense"), MIS_MOVES)
async def test_a_case_whose_own_samples_still_give_its_template_stays_on_its_line(
    db_with_migrations: DatabasePool, rare: str, dense: str
) -> None:
    """Its stored template reads as a pod's when read again, and the other host's line is that pod's today: the one
    line it fits. Its own raw samples still give its stored template, so nothing was taken from its line."""
    played = await _played(db_with_migrations, rare, dense)
    assert not played.moves, f"the case on {rare!r} was moved onto {played.moves} beside {dense!r}"
    assert played.verdict == "not_healed", f"its own error, back at +7 h, was judged {played.verdict}"


@pytest.mark.requires_postgres
@pytest.mark.parametrize(("rare", "dense"), MIS_MOVES)
async def test_a_finding_on_the_case_s_own_line_still_finds_it_beside_a_pod_s_line(
    db_with_migrations: DatabasePool, rare: str, dense: str
) -> None:
    """The second review's F3x: the dedupe finds an open case by its id. Moved onto the other host's line, a finding
    on the case's own error found no open case and would be filed again, and the other host's findings landed on it."""
    db = db_with_migrations
    played = await _played(db, rare, dense, hours=OPEN_HOUR + 4)
    cases = HealingCasesRepository(db)
    own = await cases.find_by_signature(signature_id(normalize_line(PEER.format(host=rare))), repo=REPO)
    assert own is not None and str(own["id"]) == played.case_id, f"a finding on its own line finds {own and own['id']}"
    other = await cases.find_by_signature(signature_id(normalize_line(PEER.format(host=dense))), repo=REPO)
    assert other is None, f"the other host's finding lands on case {other['id']}"


@pytest.mark.requires_postgres
async def test_a_case_whose_own_samples_still_give_its_template_is_settled(db_with_migrations: DatabasePool) -> None:
    """The second review's N1: a case on a template that reads otherwise again, whose fix works. Its own raw samples
    give its stored template, so its silence since the deploy counts, as on main (healed at +1 d 7 h)."""
    played = await _played(db_with_migrations, "tls-9f86d081884c7d65-sshfs", fixed=True)
    assert played.verdict == "healed", f"a working fix read {played.verdict} at +{played.after}"


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("rare", "dense", "masks"),
    [
        pytest.param("tls-9f86d081884c7d65-sshfs", "tls-5d8f7b49c6-nfsd4", None, id="a-hex-run"),
        pytest.param("web-1.25-sshfs", "web-125-nfsd4", None, id="a-decimal"),
        pytest.param("sync-1734567890123-sshfs", "sync-5d8f7b49c6-nfsd4", None, id="a-long-number"),
        pytest.param(
            "tls-0x9f86d081884c7d65-sshfs",
            "tls-5d8f7b49c6-nfsd4",
            [{"pattern": "0x[0-9a-f]+", "replacement": "<hex>"}],
            id="a-mask-s-hex",
        ),
    ],
)
async def test_another_host_s_pod_line_is_no_sighting_of_a_case_its_samples_keep(
    db_with_migrations: DatabasePool, rare: str, dense: str, masks: list[dict[str, str]] | None
) -> None:
    """The third review's F6: a case its own raw samples keep, whose fix works, beside another host of its message
    whose token is a pod's today and whose error goes on. Its stored template is read as main reads it, so that line
    is no sighting of its own (it read not_healed an hour after the fix, and the case went back for a retry); it is a
    similar line, so the case is inconclusive. Main, with no similar lines, reads healed at +1 d 7 h."""
    played = await _played(db_with_migrations, rare, dense, masks=masks, fixed=True, dense_goes_on=True)
    assert played.verdict == "inconclusive", (
        f"a working fix beside another host's pod line read {played.verdict} at +{played.after}: {played.evidence}"
    )
    assert played.evidence.get("similar_lines"), f"not for the similar line: {played.evidence}"


@pytest.mark.requires_postgres
async def test_another_host_s_pod_line_seen_only_in_a_quiet_window_is_no_sighting_of_a_kept_case(
    db_with_migrations: DatabasePool,
) -> None:
    """F6 through quiet windows: since the fix, the other host's pod line goes on, but each window after the deploy is
    quiet, so only its quiet sightings keep it. For a case its samples keep, that is a similar line, as in the
    memory, not a sighting of its own."""
    played = await _played(
        db_with_migrations,
        "tls-9f86d081884c7d65-sshfs",
        "tls-5d8f7b49c6-nfsd4",
        fixed=True,
        dense_goes_on=True,
        dense_quiet=True,
    )
    assert played.verdict == "inconclusive", (
        f"another host's pod line, kept in quiet windows, made it {played.verdict} at +{played.after}: {played.evidence}"
    )


#: A peer's line long enough to be cut, the peer near its start: the cut head holds it.
LONG_PEER = '{{"level":50,"peer":"{host}","msg":"connection terminated unexpectedly ' + "and was retried " * 40 + '"}}'


@pytest.mark.requires_postgres
@pytest.mark.parametrize("beside", [True, False], ids=["beside", "alone"])
async def test_a_kept_case_on_a_cut_template_reads_its_head_as_main_does(
    db_with_migrations: DatabasePool, beside: bool
) -> None:
    """F6 for a long line: the case's cut template holds a hex run that is no hash in its head, and its samples keep
    it. Its head is read as main reads it, so another host's pod line, also cut, is not a sighting of its own; nor is
    it a similar line, as its cut falls elsewhere (cut templates compare whole). Its silence counts: healed, as on
    main, with or without that line."""
    verdict = "healed"
    db = db_with_migrations
    now = datetime.now(UTC)
    line = LONG_PEER.format(host="tls-9f86d081884c7d65-sshfs")
    stored = normalize_line(line)
    assert stored.endswith(log_signatures.CUT_MARK) and "tls-<hex>-sshfs" in stored, f"the fixture: {stored[:80]}"
    case_id = await _case_on(db, line, now)
    if beside:
        await _record(db, LONG_PEER.format(host="tls-5d8f7b49c6-nfsd4"), at=now - 2 * HOUR)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == [verdict], (
        f"a kept case on a cut template ({'beside a pod line' if beside else 'alone'}) read {verdicts}: {evidence}"
    )


@pytest.mark.requires_postgres
async def test_a_case_opened_before_the_rule_holds_its_new_pods_before_the_watcher_moves_it(
    db_with_migrations: DatabasePool,
) -> None:
    """The sweep alone: a case opened before the rule on a pod's line, not moved yet, whose error goes on in a new pod
    since the fix. Its samples read otherwise than its stored template, so it is read through the stored pod step:
    the new pod's line is its own, and it is not healed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    raw = JSON.format(pod="checkout-5d8f7b49c6-x2k4p")
    stored = _template_before_the_pod_rule(raw)
    assert "checkout-<hex>-x2k4p" in stored, f"the fixture: {stored}"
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
    for hour in range(48):
        at = now - 54 * HOUR + hour * HOUR
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(stored),
                    template=stored,
                    count=24,
                    samples=[raw],
                    first_seen=at,
                    last_seen=at + timedelta(minutes=10),
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    await _record(db, JSON.format(pod="checkout-7c6b5d4f96-q8w7b"), at=now - 2 * HOUR)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["not_healed"], f"its error going on in a new pod read {verdicts}: {evidence}"


def _cut_inside_an_id(job: str) -> str:
    """A line whose template today is cut inside ``job``, an id of three parts the rules leave as it is."""
    filler = "settlement request retried by the scheduler " * 12
    for length in range(400):
        line = f'{{"level":50,"msg":"{filler[:length]}","job":"{job}","more":"payload follows"}}'
        if EarlierTemplate.read(normalize_line(line)) is not None:
            return line
    raise AssertionError(f"no filler cuts the template inside {job!r}")


@pytest.mark.requires_postgres
async def test_a_template_of_today_s_cut_inside_an_id_is_not_settled_by_its_samples(
    db_with_migrations: DatabasePool,
) -> None:
    """The third review's C1: today's rules leave the line's id as it is, but its template is cut inside it, so the
    template reads as changed. The guard is for the stored pod step alone; for any other change a case is as on main:
    not settled, its silence says nothing."""
    db = db_with_migrations
    case_id = await _case_on(db, _cut_inside_an_id("checkout-lq3k9z2a-x81fp0ce-aa"), datetime.now(UTC))
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["inconclusive"], f"a silent case on a template cut inside an id read {verdicts}: {evidence}"
    assert "rules" in evidence.get("unsettled_by", []), f"not unsettled by its template: {evidence}"


@pytest.mark.requires_postgres
async def test_a_stack_mask_that_moves_a_second_spelling_leaves_the_case_unsettled(
    db_with_migrations: DatabasePool,
) -> None:
    """The third review's M1, as main reads it. The error's line has two spellings the whitespace rule makes one, and
    the case's samples hold the first. A mask added since matches the second spelling's text and a placeholder of the
    stored template, so it moves the second spelling to a template the stored one, read again, does not hold. The
    samples still give the stored template, but the change is not the stored pod step: the case is not settled, so
    the second spelling going on cannot read as the fix's silence."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first = '{"level":50,"msg":"connection  terminated after 5 tries","peer":"db"}'
    second = '{"level":50,"msg":"connection terminated after 5 tries","peer":"db"}'
    masks = [{"pattern": "after <n>|connection terminated", "replacement": "<m>"}]
    assert normalize_line(first) == normalize_line(second), "the fixture: the two spellings are one line"
    case_id = await _case_on(db, first, now)
    moved = normalize_line(second, compile_masks(masks))
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(moved),
                template=moved,
                count=3,
                samples=[second],
                first_seen=now - 2 * HOUR,
                last_seen=now - 2 * HOUR + 10 * MINUTE,
            )
        ],
        repo=REPO,
        observed_at=now - 2 * HOUR,
    )
    verdicts, evidence = await _judged(db, case_id, masks)
    assert verdicts == ["inconclusive"], f"the second spelling going on under the mask read {verdicts}: {evidence}"
    assert "rules" in evidence.get("unsettled_by", []), f"not unsettled by its template: {evidence}"


@pytest.mark.requires_postgres
@pytest.mark.parametrize(("samples", "verdict"), [(True, "healed"), (False, "inconclusive")], ids=["samples", "none"])
async def test_a_template_that_reads_otherwise_again_is_settled_by_the_case_s_own_samples(
    db_with_migrations: DatabasePool, samples: bool, verdict: str
) -> None:
    """Silent since its fix: with its raw line kept, the case's id is its line's, and the silence counts. With no
    sample to read, the stored template is all there is, and it reads otherwise again: the silence says nothing."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, PEER.format(host="tls-9f86d081884c7d65-sshfs"), now, samples=samples)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == [verdict], f"a silent case on such a template read {verdicts}: {evidence}"
    if not samples:
        assert "rules" in evidence.get("unsettled_by", []), f"not unsettled by its template: {evidence}"


@pytest.mark.requires_postgres
async def test_a_case_only_some_of_whose_samples_give_its_template_is_not_settled_by_them(
    db_with_migrations: DatabasePool,
) -> None:
    """Its rows were written before the rule from two hosts its template then held, and one of them is a pod's today.
    Its samples do not all give its stored template, so they do not settle it: its silence says nothing."""
    db = db_with_migrations
    now = datetime.now(UTC)
    raw = [PEER.format(host=host) for host in ("api-9f86d081884c7d65-sshfs", "api-5d8f7b49c6-sshfs")]
    stored = _template_before_the_pod_rule(raw[0])
    assert stored == _template_before_the_pod_rule(raw[1]) and normalize_line(raw[1]) != stored, (
        f"the fixture: {stored}"
    )
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Connections dropped",
        signature=stored,
        signature_id=signature_id(stored),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 3 * 24 * HOUR,
    )
    for hour in range(48):
        at = now - 54 * HOUR + hour * HOUR
        await LogSignaturesRepository(db).record_window(
            [
                LogCluster(
                    signature_id=signature_id(stored),
                    template=stored,
                    count=24,
                    samples=raw,
                    first_seen=at,
                    last_seen=at + timedelta(minutes=10),
                )
            ],
            repo=REPO,
            observed_at=at,
        )
    case_id = str(case["id"])
    await service.record_merge(case_id, merge_sha="m-1", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR)
    await service.record_deploy(case_id, sha="d-1", marker_at=now - 6 * HOUR)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["inconclusive"], (
        f"a case one of whose samples is a pod's line today read {verdicts}: {evidence}"
    )


def _proposal(title: str, quote: str) -> str:
    return (
        f"TITLE: {title}\nSEVERITY: medium\nFINGERPRINT: {title.lower()}\nRATIONALE: recurring error\n"
        f"LOG_LINE: {quote}\nBODY:\n## Evidence\n```\n{quote}\n```\n## Impact\nConnections drop."
    )


@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    ("closed_on", "kept", "new_line", "linked", "masks"),
    [
        pytest.param(
            "tls-9f86d081884c7d65-sshfs", None, "tls-5d8f7b49c6-nfsd4", False, None, id="another-host-s-pod-line"
        ),
        pytest.param(
            "tls-0x9f86d081884c7d65-sshfs",
            None,
            "tls-5d8f7b49c6-nfsd4",
            False,
            [{"pattern": "0x[0-9a-f]+", "replacement": "<hex>"}],
            id="under-a-stack-mask",
        ),
        pytest.param(
            "checkout-5d8f7b49c6-x2k4p",
            "checkout-<hex>-x2k4p",
            "checkout-7c6b5d4f96-q8w7b",
            True,
            None,
            id="its-own-pod-renamed",
        ),
    ],
)
async def test_a_regression_links_back_only_to_a_closed_case_whose_line_it_is(
    db_with_migrations: DatabasePool,
    closed_on: str,
    kept: str | None,
    new_line: str,
    linked: bool,
    masks: list[dict[str, str]] | None,
) -> None:
    """A regression is linked back to the closed case whose template holds its line when read again (#290, #793).
    A case closed on a template that reads as a pod's again, whose own raw line still gives that template, is not
    another host's pod line's: that finding is filed with no link, under the stack's masks too (the third review's
    R6: a template a mask made is kept only when its samples are read under that mask). A case closed before the
    rule, on a pod's line, is still found by its template."""
    from tests.unit.services.healing.watcher_harness import build_watcher

    db = db_with_migrations
    now = datetime.now(UTC)
    raw = PEER.format(host=closed_on)
    stored = _template_before_the_pod_rule(raw) if kept else normalize_line(raw, compile_masks(masks or []))
    assert (kept or "tls-<hex>-sshfs") in stored, f"the fixture: {stored}"
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Connections dropped",
        signature=stored,
        signature_id=signature_id(stored),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 20 * 24 * HOUR,
    )
    closed_id = str(case["id"])
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(stored),
                template=stored,
                count=3,
                samples=[raw],
                first_seen=now - 20 * 24 * HOUR,
                last_seen=now - 19 * 24 * HOUR,
            )
        ],
        repo=REPO,
        observed_at=now - 20 * 24 * HOUR,
    )
    await db.execute(
        "UPDATE healing_cases SET stage = 'closed', closed_at = NOW() - interval '5 days' WHERE id = $1", closed_id
    )
    line = PEER.format(host=new_line)
    svc, _, _ = build_watcher(
        db,
        repo=REPO,
        first_ticket=50,
        deliverables=[_proposal("Connections drop", line)],
        watcher_signature_masks=masks or [],
    )
    svc._fetch_log_entries = AsyncMock(return_value=_as_entries([line] * 3, base=now - HOUR))  # type: ignore[method-assign]
    assert (await svc.run_once())["action"] == "proposed", "the fixture: the new line's finding was not filed"
    row = await db.fetchrow("SELECT parent_case_id FROM healing_cases WHERE id <> $1", closed_id)
    assert row is not None, "the fixture: no new case"
    if linked:
        assert row["parent_case_id"] == closed_id, f"the regression of a pod's line was not linked back: {row}"
    else:
        assert row["parent_case_id"] is None, (
            f"another host's line was linked back as {row['parent_case_id']}'s regression"
        )


@pytest.mark.requires_postgres
async def test_a_closed_case_whose_samples_cannot_be_read_is_found_by_its_template(
    db_with_migrations: DatabasePool,
) -> None:
    """A store that cannot read the closed case's samples keeps nothing of them: the regression is linked by the
    template, as it was before the samples were read."""
    from tests.unit.services.healing.watcher_harness import build_watcher

    db = db_with_migrations
    now = datetime.now(UTC)
    stored = normalize_line(PEER.format(host="tls-9f86d081884c7d65-sshfs"))
    case = await _service(db).open_case(
        repo=REPO,
        origin="watcher",
        title="Connections dropped",
        signature=stored,
        signature_id=signature_id(stored),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-41", "https://linear.test/ENG-41"),
        at=now - 20 * 24 * HOUR,
    )
    await db.execute(
        "UPDATE healing_cases SET stage = 'closed', closed_at = NOW() - interval '5 days' WHERE id = $1", case["id"]
    )
    svc, _, _ = build_watcher(db, repo=REPO, deliverables=[])
    assert svc._signatures is not None
    svc._signatures.samples_of = AsyncMock(side_effect=RuntimeError("the store is down"))  # type: ignore[method-assign]
    found = await svc._closed_case_holding(normalize_line(PEER.format(host="tls-5d8f7b49c6-nfsd4")), ())
    assert found is not None and found["id"] == case["id"], f"an unreadable store found {found and found['id']}"


async def _sql_row(db: DatabasePool, template: str, at: datetime) -> str:
    sid = signature_id(template)
    await LogSignaturesRepository(db).record_window(
        [LogCluster(signature_id=sid, template=template, count=1, samples=[template], first_seen=at, last_seen=at)],
        repo=REPO,
        observed_at=at,
    )
    return sid


async def _sql_quiet(db: DatabasePool, template: str, at: datetime) -> str:
    from embry0.storage.repositories.watcher_runs import QuietSighting, WatcherRunsRepository

    sid = signature_id(template)
    await WatcherRunsRepository(db).create(
        window_start=at - HOUR,
        window_end=at,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[QuietSighting(sid, template, at)],
    )
    return sid


#: A line whose batch id is the one token that differs: lines of one outline (the second review's S probes).
BATCH = "ERROR export failed for batch {bid} after retries"


@pytest.mark.requires_postgres
async def test_a_similar_line_kept_and_seen_in_a_quiet_window_counts_once(db_with_migrations: DatabasePool) -> None:
    """The second review's S1: a line in the memory and in a quiet window is one line; a quiet-only line counts."""
    from embry0.storage.repositories.log_signatures import SimilarAsk

    db = db_with_migrations
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    first = await _sql_row(db, normalize_line(BATCH.format(bid="bt1a")), now - 2 * HOUR)
    both = await _sql_row(db, normalize_line(BATCH.format(bid="bt2b")), now - 2 * HOUR)
    await _sql_quiet(db, normalize_line(BATCH.format(bid="bt2b")), now - HOUR)
    quiet = await _sql_quiet(db, normalize_line(BATCH.format(bid="bt3c")), now - HOUR)
    own = normalize_line(BATCH.format(bid="bt0z"))
    found = await LogSignaturesRepository(db).similar_lines(
        [SimilarAsk("k", [own], now - 6 * HOUR, [signature_id(own)])], repo=REPO
    )
    assert found["k"].lines == 3, f"three lines, one of them also quiet, counted {found['k'].lines}"
    assert list(found["k"].signature_ids) == sorted([first, both, quiet]), f"the ids: {found['k'].signature_ids}"


@pytest.mark.requires_postgres
async def test_each_case_s_similar_lines_are_those_strictly_after_its_own_deploy(
    db_with_migrations: DatabasePool,
) -> None:
    """The second review's S3: a kept line five hours ago and a quiet one three hours ago, asked from five points."""
    from embry0.storage.repositories.log_signatures import SimilarAsk

    db = db_with_migrations
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    own = normalize_line(BATCH.format(bid="bt0z"))
    await _sql_row(db, normalize_line(BATCH.format(bid="bt1a")), now - 5 * HOUR)
    await _sql_quiet(db, normalize_line(BATCH.format(bid="bt2b")), now - 3 * HOUR)
    found = await LogSignaturesRepository(db).similar_lines(
        [
            SimilarAsk("early", [own], now - 6 * HOUR),
            SimilarAsk("between", [own], now - 4 * HOUR),
            SimilarAsk("late", [own], now - 2 * HOUR),
            SimilarAsk("at_the_kept_line", [own], now - 5 * HOUR),
            SimilarAsk("at_the_quiet_line", [own], now - 3 * HOUR),
        ],
        repo=REPO,
    )
    counted = {key: each.lines for key, each in found.items()}
    assert counted == {"early": 2, "between": 1, "at_the_kept_line": 1}, f"lines by each ask's deploy: {counted}"


@pytest.mark.requires_postgres
async def test_the_ids_a_case_reads_never_crowd_out_a_similar_line(db_with_migrations: DatabasePool) -> None:
    """The second review's S5: 80 lines the case reads and one other, with 50 ids kept."""
    from embry0.storage.repositories.log_signatures import SimilarAsk

    db = db_with_migrations
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    known = [await _sql_row(db, normalize_line(BATCH.format(bid=f"bt{n}k")), now - 2 * HOUR) for n in range(80)]
    other = await _sql_row(db, normalize_line(BATCH.format(bid="bt999z")), now - 2 * HOUR)
    found = await LogSignaturesRepository(db).similar_lines(
        [SimilarAsk("k", [normalize_line(BATCH.format(bid="bt0z"))], now - 6 * HOUR, known)], repo=REPO, ids_kept=50
    )
    answer = (found["k"].lines, found["k"].signature_ids) if "k" in found else None
    assert answer == (1, (other,)), f"the one similar line beside 80 the case reads: {answer}"


@pytest.mark.requires_postgres
async def test_a_similar_line_between_two_cases_deploys_counts_for_the_earlier(
    db_with_migrations: DatabasePool,
) -> None:
    """The first review's K1: two cases of one stack, deployed three days and six hours ago. A renamed pod's line two
    days ago is like the earlier case's and after its deploy: read from the later deploy, it would be missed."""
    db = db_with_migrations
    now = datetime.now(UTC)
    earlier_line = JSON.format(pod="agent-x2k4p")
    template = normalize_line(earlier_line)
    service = _service(db)
    case = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Settlements rejected",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-40", "https://linear.test/ENG-40"),
        at=now - 6 * 24 * HOUR,
    )
    for hour in range(48):
        await _record(db, earlier_line, at=now - 5 * 24 * HOUR + hour * HOUR, lines=24)
    await service.record_merge(
        str(case["id"]), merge_sha="m-0", resolution_path=ResolutionPath.EMBRY0, at=now - 3 * 24 * HOUR - HOUR
    )
    await service.record_deploy(str(case["id"]), sha="d-0", marker_at=now - 3 * 24 * HOUR)
    await _record(db, JSON.format(pod="agent-q8w7b"), at=now - 2 * 24 * HOUR)
    await _case_on(db, "ERROR c.e.export.ExportJob : export failed for batch worker-x2k4p", now)
    verdicts, _ = await _judged(db, str(case["id"]))
    assert verdicts == ["inconclusive"], f"a line like the earlier case's, seen after its deploy, made it {verdicts}"


@pytest.mark.requires_postgres
async def test_a_flooded_outline_reads_a_bounded_answer(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first review's K2 and its cost: 300 lines like the case's since its deploy, as a stack that logs an id the
    rules let through gains one per id. The read returns one row for the case, the first 50 ids and the count of
    300; the case reads inconclusive."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    letters = "bcdfghjklmnpqrstvwxz"
    for n in range(300):
        pod = f"agent-{letters[n % 20]}{letters[(n // 20) % 20]}{'bcd'[n // 400]}4p"
        await _record(db, JSON.format(pod=pod), at=now - 2 * HOUR)
    returned: list[int] = []
    fetch = asyncpg.connection.Connection.fetch

    async def counting(conn: Any, query: str, *args: Any, **kwargs: Any) -> Any:
        rows = await fetch(conn, query, *args, **kwargs)
        if "embry0_signature_outline" in query:
            returned.append(len(rows))
        return rows

    # On the connection, as the read runs in a transaction of its own (#832: with JIT off).
    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", counting)
    verdicts, evidence = await _judged(db, case_id)
    assert verdicts == ["inconclusive"], f"a case with 300 lines like its own since its deploy read {verdicts}"
    assert returned == [1], f"the similar read returned {returned} rows for one case"
    assert (len(evidence["similar_signature_ids"]), evidence["similar_lines"]) == (50, 300), evidence


@pytest.mark.requires_postgres
async def test_a_similar_read_that_fails_holds_the_stack_s_cases(
    db_with_migrations: DatabasePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first review's K3: a read that fails is not "nothing similar"; the stack's cases wait for the next sweep."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    await _record(db, JSON.format(pod="agent-q8w7b"), at=now - HOUR)
    monkeypatch.setattr(
        LogSignaturesRepository, "similar_lines", AsyncMock(side_effect=ConnectionError("down")), raising=False
    )
    verdicts, _ = await _judged(db, case_id)
    assert verdicts == [], f"a failed similar read judged the case {verdicts}"


@pytest.mark.requires_postgres
async def test_another_stack_s_similar_line_does_not_count(db_with_migrations: DatabasePool) -> None:
    """The first review's K4: the same line like the case's, logged by another stack."""
    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    line = JSON.format(pod="agent-q8w7b")
    template = normalize_line(line)
    await LogSignaturesRepository(db).record_window(
        [
            LogCluster(
                signature_id=signature_id(template),
                template=template,
                count=1,
                samples=[line],
                first_seen=now - HOUR,
                last_seen=now - HOUR + timedelta(minutes=10),
            )
        ],
        repo="other/repo",
        observed_at=now - HOUR,
    )
    verdicts, _ = await _judged(db, case_id)
    assert verdicts == ["healed"], f"another stack's line like the case's made it {verdicts}"


@pytest.mark.requires_postgres
async def test_a_quiet_sighting_like_the_case_s_before_its_deploy_does_not_count(
    db_with_migrations: DatabasePool,
) -> None:
    """A quiet window kept a line like the case's seven hours ago, before the fix's deploy: not since the deploy."""
    from embry0.storage.repositories.watcher_runs import QuietSighting, WatcherRunsRepository

    db = db_with_migrations
    now = datetime.now(UTC)
    case_id = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    template = normalize_line(JSON.format(pod="agent-q8w7b"))
    await WatcherRunsRepository(db).create(
        window_start=now - 8 * HOUR,
        window_end=now - 7 * HOUR,
        action="skipped_quiet",
        repo=REPO,
        quiet_sightings=[QuietSighting(signature_id(template), template, now - 7 * HOUR - 30 * MINUTE)],
    )
    verdicts, _ = await _judged(db, case_id)
    assert verdicts == ["healed"], f"a quiet sighting like the case's from before its deploy made it {verdicts}"


@pytest.mark.requires_postgres
async def test_one_case_s_own_line_is_another_s_similar_line(db_with_migrations: DatabasePool) -> None:
    """Two cases of one stack on lines that differ only in a pod's suffix, both deployed six hours ago. The first's
    line fires since the deploy: a sighting for it, and for the second a line like its own. The ids a case reads are
    left out of its own similar lines, never another case's."""
    db = db_with_migrations
    now = datetime.now(UTC)
    first = await _case_on(db, JSON.format(pod="agent-x2k4p"), now)
    second_line = JSON.format(pod="agent-q8w7b")
    template = normalize_line(second_line)
    service = _service(db)
    second = await service.open_case(
        repo=REPO,
        origin="watcher",
        title="Settlements rejected on another node",
        signature=template,
        signature_id=signature_id(template),
        signature_source="evidence",
        tracker=TrackerRef("linear", "ENG-42", "https://linear.test/ENG-42"),
        at=now - 3 * 24 * HOUR,
    )
    for hour in range(48):
        await _record(db, second_line, at=now - 54 * HOUR + hour * HOUR, lines=24)
    await service.record_merge(
        str(second["id"]), merge_sha="m-2", resolution_path=ResolutionPath.EMBRY0, at=now - 7 * HOUR
    )
    await service.record_deploy(str(second["id"]), sha="d-2", marker_at=now - 6 * HOUR)
    await _record(db, JSON.format(pod="agent-x2k4p"), at=now - 2 * HOUR)
    verdicts, _ = await _judged(db, str(second["id"]))
    assert verdicts == ["inconclusive"], f"another case's own line, like this one's, made it {verdicts}"
    first_verdicts, _ = await _judged(db, first)
    assert first_verdicts == ["not_healed"], f"the fixture: the first case's own line fired, it read {first_verdicts}"
