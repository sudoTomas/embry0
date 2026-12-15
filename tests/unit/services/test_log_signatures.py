"""Normalizer + clustering for SH-P3.1 (#289).

The fixtures below MIRROR the shapes of a real 24 h error corpus pulled from
this deployment's Loki (743 lines, 592 distinct, 55 clusters) but are
synthesized, not copied: the real lines carry mailbox addresses and MS Graph
notification ids, and committing them would put production PII in the repo —
the exact exposure #294 is about. Every shape here was observed; every value is
invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.services import log_signatures
from embry0.services.log_signatures import (
    LogCluster,
    LogEntry,
    cluster_entries,
    cluster_stats,
    compile_masks,
    format_cluster_table,
    normalize_line,
    signature_id,
)

# --- normalization ----------------------------------------------------------


def test_postgres_timestamp_and_pid_are_masked():
    a = '2026-09-20 20:47:09.876 UTC [1913152] ERROR:  duplicate key value violates unique constraint "idx_x"'
    b = '2026-09-19 03:11:00.001 UTC [77] ERROR:  duplicate key value violates unique constraint "idx_x"'
    assert normalize_line(a) == normalize_line(b)
    assert "1913152" not in normalize_line(a)


def test_quoted_constraint_name_is_preserved():
    """The constraint name is the entire diagnostic value — masking it would
    collapse every unique-violation in the database into one signature."""
    a = '2026-09-20 20:47:09.876 UTC [1] ERROR:  duplicate key violates unique constraint "idx_email_external_id"'
    b = '2026-09-20 20:47:09.876 UTC [1] ERROR:  duplicate key violates unique constraint "idx_deal_thread_id"'
    assert normalize_line(a) != normalize_line(b)
    assert "idx_email_external_id" in normalize_line(a)


def test_nginx_worker_connection_and_ip_are_masked():
    a = "2026/09/21 01:44:53 [error] 30#30: *1 backend could not be resolved, client: 10.0.0.5, server: q.example"
    b = "2026/09/21 02:01:02 [error] 31#31: *998 backend could not be resolved, client: 172.16.4.9, server: q.example"
    assert normalize_line(a) == normalize_line(b)


def test_uuid_is_masked():
    a = "thread 62b03f73-4f78-4cb4-ad7b-40abfca95977 failed"
    b = "thread 11111111-2222-3333-4444-555555555555 failed"
    assert normalize_line(a) == normalize_line(b) == "thread <uuid> failed"


def test_opaque_base64_id_is_masked():
    """An MS Graph notification id: mixed case + digits, not hex, so only the
    opaque-token rule can catch it. This was the single biggest clustering miss
    on the real corpus — it split one fault into 7 signatures."""
    a = "ingest DROPPED: notification AAMkADAwMDBhYWFhLTExMTEtEx4mPl3AAA= failed"
    b = "ingest DROPPED: notification AAMkADk5OTliYmJiLTg4ODgtNzc3Qz7Rw2YbAAA= failed"
    assert normalize_line(a) == normalize_line(b)
    assert "<id>" in normalize_line(a)


def test_dotted_class_names_are_not_masked():
    """Long, but meaningful — and the opaque rule must not eat them."""
    line = "Caused by: java.lang.ClassNotFoundException: org.springframework.boot.security.oauth2.server.Resource1"
    out = normalize_line(line)
    assert "org.springframework.boot.security.oauth2.server" in out
    assert "<id>" not in out


def test_screaming_snake_constants_are_not_masked():
    out = normalize_line("rejected: MAX_CONNECTIONS_EXCEEDED_HARD_LIMIT")
    assert "MAX_CONNECTIONS_EXCEEDED_HARD_LIMIT" in out


def test_upper_case_record_ids_are_masked_and_codes_kept():
    """A recurring warning that names a different order number each time must
    stay one signature, not one per order."""
    a = normalize_line("WARN lookup fallback: invalid order id format: ORD00000000001.2")
    b = normalize_line("WARN lookup fallback: invalid order id format: ORD7A000000042.1")
    assert a == b == "WARN lookup fallback: invalid order id format: <id>.<n>"
    for code in ("E11000 duplicate key", "SHA256 mismatch", "PGRST002 schema cache", "HTTP2 stream reset"):
        assert normalize_line(code) == code, code


def test_email_addresses_are_masked():
    """Clustering: one fault per mailbox is one fault. Exposure: the ranked
    table a model reads must carry no addresses (#294)."""
    a = "MS Graph fetch failed for someone@example.com (12ms after webhook): NotFound"
    b = "MS Graph fetch failed for other.person+tag@example.com (4ms after webhook): NotFound"
    assert normalize_line(a) == normalize_line(b)
    assert "@" not in normalize_line(a)


def test_logback_left_truncated_thread_names_collapse():
    """Logback's `%.15t` truncates from the LEFT, so the same logger emits both
    "[MessageBroker-5]" and "[essageBroker-11]" — two signatures for one
    logger until the thread field is masked."""
    a = "DEBUG 1 --- [acme-backend] [MessageBroker-5] c.r.c.s.Reconciler : reconcile done"
    b = "DEBUG 1 --- [acme-backend] [essageBroker-11] c.r.c.s.Reconciler : reconcile done"
    assert normalize_line(a) == normalize_line(b)
    assert "[<thread>]" in normalize_line(a)


def test_app_name_bracket_is_preserved():
    """`[acme-backend]` carries no number, so it is not a thread slot and
    must survive — it is how a multi-service window is told apart."""
    out = normalize_line("DEBUG 1 --- [acme-backend] [MessageBroker-5] c.r.Foo : x")
    assert "[acme-backend]" in out


def test_numbers_durations_and_hex_are_masked():
    a = "listAttachments failed after 1523ms, id deadbeefcafe1234, retries 3"
    b = "listAttachments failed after 7ms, id 0123456789abcdef, retries 11"
    assert normalize_line(a) == normalize_line(b)


def test_normalization_is_idempotent_and_deterministic():
    line = "2026-09-20 20:47:09.876 UTC [42] ERROR: thread 62b03f73-4f78-4cb4-ad7b-40abfca95977 after 5ms"
    once = normalize_line(line)
    assert normalize_line(line) == once
    # Re-normalizing a template must not chew through its own placeholders.
    assert normalize_line(once) == once


# A recurring warning that carries the request's correlation id in brackets: a
# name, a base-36 clock and a base-36 random part. Invented values.
_PER_REQUEST = (
    "2026-11-02T09:14:07.311Z  WARN 1 --- [cart-api] [io-8080-exec-{n}] [checkout-{id}] "
    "c.e.c.InventoryClient : stock lookup failed for sku=AB-{n}: upstream answered 404"
)
_CORRELATION_IDS = [
    "lq3k9z2a-x81fp0ce",
    "lr0b7c2d-q9m4n1zz",
    "lrzyxwvu-5t6y7u8i",  # the clock part with no digit in it
    "lq7w2x9c-abcdef12",  # a part that is all hex digits, which the hex rule folds first
    "ls9w2k4p-pqrstuvw",  # the random part with no digit in it
    "lrfgt72k-qwdn58zz",  # each part one run of digits between letters
    "lstkwqzm-4h8r2c6y",  # the clock part a word to look at, the random part interleaved
    "lrfgt72k-hokwenu4",  # one run of digits between letters no name holds, beside a word
]


def test_a_per_request_correlation_id_does_not_make_a_new_signature_per_request():
    """One warning logged for seven requests is one signature, not seven.

    Before, the id passed every rule: no upper case for the opaque-token rule,
    letters past ``f`` for the hex rule, digits glued to letters for the
    number rule. Each request's line was a new signature, so the same warning
    was a new finding every time it came back.
    """
    templates = {normalize_line(_PER_REQUEST.format(n=i, id=cid)) for i, cid in enumerate(_CORRELATION_IDS)}
    assert len(templates) == 1, f"one warning made {len(templates)} signatures, one per request: {sorted(templates)}"
    (template,) = templates
    assert "[checkout-<id>]" in template, f"the correlation id was not read as one, name kept: {template}"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("retry for checkout-lq3k9z2a-x81fp0ce gave up", "retry for checkout-<id> gave up"),
        ("request_id=checkout-lq3k9z2a-x81fp0ce, status=failed", "request_id=checkout-<id>, status=failed"),
        ("GET /v1/carts/checkout-lq3k9z2a-x81fp0ce/items failed", "GET /v1/carts/checkout-<id>/items failed"),
        ("(job_7-mx2k8q-a9b8c7d6) timed out", "(job_7-<id>) timed out"),
        # A value in quotes, as a JSON log writes it, is an id like any other.
        ('{"request_id":"checkout-lq3k9z2a-x81fp0ce"}', '{"request_id":"checkout-<id>"}'),
    ],
)
def test_a_correlation_id_is_masked_wherever_it_stands_alone(line: str, expected: str):
    assert normalize_line(line) == expected, f"{line!r} normalised to {normalize_line(line)!r}"


@pytest.mark.parametrize(
    "token",
    [
        "[backend]",  # an application name
        "[cart-api]",  # a service name, two parts
        "[order-sync-worker]",  # three parts, all words
        "database-connection-refused",  # three long words, no digit
        "[spring-security-oauth2-client]",  # a digit, but four parts: a longer hyphenated name
        "es2022-module-target",  # the digit is in the name, not in the parts after it
        "[cache-us-east-1]",  # parts too short to be an id
        "checkout-lq3k9z2a-x81fp0ce-retry",  # an id inside a longer name is that name's
        "x-lq3k9z2a-x81fp0ce-q1w2e3r4",  # three parts after the name: not this shape
        "checkout-lq3k9z2a-x81fp0ce_v2",  # an underscore joins it to the next word
        "jackson-datatype-jsr310",  # a word, then a word with a number
        "[kafka-consumer-listener1]",  # a worker's name: words with a number after them
        "resilience4j-spring-boot3",  # a library and its flavour
        "orders-service2-staging.internal",  # a host name
        "payments-gateway-v1beta1",  # a version
    ],
)
def test_words_and_longer_hyphenated_names_are_not_read_as_correlation_ids(token: str):
    """The guard against over-masking: a real distinction must survive."""
    out = normalize_line(f"WARN 1 --- {token} c.e.c.Sync : stalled")
    assert "<id>" not in out, f"{token!r} was read as a correlation id: {out!r}"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("redis-cache01-primary", "redis-session02-primary"),
        ("prod-checkout-worker1", "prod-payments-worker2"),
        ("prod-orders-queue1", "prod-refunds-queue1"),
        ("acme-invoices-2026q4", "acme-backups-2026q4"),
        ("feature-newcheckout2-rollout", "feature-newpricing3-rollout"),
        ('"orders-created-events1"', '"orders-refunded-events1"'),
        ("opentelemetry-instrumentation-psycopg2", "opentelemetry-instrumentation-urllib3"),
        ("[kafka-consumer-listener1]", "[kafka-producer-sender1]"),
        ("card-3dsecure-challenge", "card-3dsecure-fallback"),
        ("'react-i18next-provider'", "'react-i18next-backend'"),
        ("bcprov-jdk18on-1.78.jar", "bcprov-jdk15on-1.70.jar"),
        ("node-c5xlarge-useast1", "node-m5xlarge-useast1"),
        ("db-pg15primary-useast", "db-pg16primary-useast"),
        ("audio-pcm16le-stereo", "audio-pcm24le-stereo"),
        ("video-h264main-profile", "video-h265main-profile"),
        ("apache-log4j2-appender", "apache-commons2x-appender"),
        ("db-mssql19-sqlsrv1", "db-mssql17-sqlsrv2"),  # two words with numbers, neither one to say
    ],
)
def test_names_that_differ_in_a_numbered_word_stay_two_signatures(a: str, b: str):
    """A name whose last parts are words, with or without a number in or after them, is a name: two of them are
    two faults. Judged on the pair: both parts read as names, and one is a word to say or a folded number."""
    ta = normalize_line(f"WARN lookup failed for {a}: upstream refused")
    tb = normalize_line(f"WARN lookup failed for {b}: upstream refused")
    assert ta != tb, f"{a!r} and {b!r} were merged into one signature: {ta!r}"
    assert "<id>" not in ta + tb, f"a name was read as a correlation id: {ta!r} / {tb!r}"


@pytest.mark.parametrize(
    "line",
    [
        "WARN [checkout-mwxqdbkz-kzx4vbn] payment declined",  # each passes for a name, neither is a word to say
        "WARN [checkout-qwrtzpkl-lmnbvcxz] payment declined",  # letters only, nothing to say
        "WARN [checkout-lqoptrsk-abc4de] payment declined",  # four consonants in a row: not a word to say
    ],
)
def test_two_parts_that_pass_for_names_one_at_a_time_and_neither_a_word_are_an_id(line: str):
    out = normalize_line(line)
    assert "[checkout-<id>]" in out, f"a random pair that passes for names part by part was kept: {out!r}"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("image node-22-alpine pulled", "image node-<n>-alpine pulled"),
        ("artifact build-1a2b3c4d5e-ubuntu missing", "artifact build-<hex>-ubuntu missing"),
        # Beside an id, a part with digits in it is one too, however well it reads.
        ("span trace-0123456789abcdef-lokima27 dropped", "span trace-<id> dropped"),
        ("file upload-1767225600123-kemupa4 stored", "file upload-<id> stored"),
    ],
)
def test_beside_a_folded_number_or_hex_only_a_word_without_digits_is_kept(line: str, expected: str):
    assert normalize_line(line) == expected, f"{line!r} normalised to {normalize_line(line)!r}"


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out


@pytest.mark.parametrize(
    "shape",
    [
        "trace-{hex16}-{random}",  # a trace id, then a random part
        "upload-{clock_ms}-{random}",  # a millisecond clock, then a random part
        "checkout-{clock36}-{random}",  # a base-36 clock, then a random part
    ],
)
def test_generated_ids_beside_an_id_or_a_clock_are_masked_nineteen_times_in_twenty(shape: str):
    """Measured on 2,000 seeded ids each: a part beside a hex run or a leading number reads as a name only when it is
    a word to say with no digit in it, which a random base-36 part seldom is."""
    import random

    rng = random.Random(793)
    escaped = 0
    for _ in range(2000):
        clock = rng.randrange(1_767_225_600_000, 1_830_297_600_000)
        token = shape.format(
            hex16="".join(rng.choice("0123456789abcdef") for _ in range(16)),
            random=_base36(int(rng.random() * 36**10))[:8].rjust(8, "0"),
            clock_ms=clock,
            clock36=_base36(clock),
        )
        escaped += "<id>" not in normalize_line(f"WARN {token} failed")
    assert escaped < 100, f"{escaped} of 2,000 {shape} ids were kept as names (the bound is 1 in 20)"


def test_two_flows_with_ids_stay_two_signatures():
    """The name before the id says which flow the request belongs to, so it is kept."""
    a = normalize_line("WARN [checkout-lq3k9z2a-x81fp0ce] payment declined")
    b = normalize_line("WARN [refund-lq3k9z2a-x81fp0ce] payment declined")
    assert a != b, f"two flows collapsed into one signature: {a!r}"


#: Lines whose hyphenated token the earlier rules already fold the same way every time, and the template each has
#: had since: hex parts, number parts, a number with its unit, a thread field. A rule that gave these a new template
#: would give each a new signature id at the deploy, and the case open on the old one would hold nothing.
_FOLDED_BEFORE = [
    ("session sess-deadbeef01-cafebabe02 expired", "session sess-<hex>-<hex> expired"),
    ("retrying order-123456-789012 after timeout", "retrying order-<n>-<n> after timeout"),
    ("starting checkout version main-1a2b3c4d-20261209", "starting checkout version main-<hex>-<hex>"),
    ("pg_dump failed for backup-20261209-120000: disk full", "pg_dump failed for backup-<hex><n>: disk full"),
    ("cache sess-deadbeef01-1500ms slow", "cache sess-<hex>-<n>ms slow"),
    ("[order-123456-789012] stalled", "[<thread>] stalled"),
    ("[checkout-lq3k9z2a-123456] stalled", "[<thread>] stalled"),
]


@pytest.mark.parametrize(("line", "expected"), _FOLDED_BEFORE)
def test_a_token_the_earlier_rules_fold_keeps_its_template(line: str, expected: str):
    assert normalize_line(line) == expected, (
        f"{line!r} normalised to {normalize_line(line)!r}: a template the earlier rules made stably changed"
    )


def test_a_token_folded_by_a_stack_s_mask_and_the_number_rule_keeps_its_template():
    masks = compile_masks([{"pattern": r"(?a)\bsku-\d+", "replacement": "<sku>"}])
    line = "retrying order-123456-789012 for sku-42"
    assert normalize_line(line, masks) == "retrying order-<n>-<n> for <sku>", normalize_line(line, masks)


def test_an_opaque_token_is_one_id_not_a_name_and_an_id():
    """The opaque-token rule reads the whole run first; a random head is not kept as a flow's name."""
    out = normalize_line("token QmFzZTY0VXJs-k2j4h6g8-z9x8c7v6 rejected")
    assert out == "token <id> rejected", f"a random run was split into a name and an id: {out!r}"


# --- a template stored under earlier rules -----------------------------------


def same_signature(stored: str, template: str, masks: log_signatures.SignatureMasks = ()) -> bool:
    check = getattr(log_signatures, "same_signature", None)
    assert check is not None, (
        "log_signatures has no same_signature: a template stored under earlier rules cannot be matched to its line"
    )
    return bool(check(stored, template, masks))


def _without_correlation_rule(line: str) -> str:
    """The template a line had before correlation ids were masked: what a case opened then stores."""
    rule = getattr(log_signatures, "_mask_correlation_ids", None)
    assert rule is not None, "log_signatures has no correlation id rule, so there is no earlier template to model"
    rules = tuple(each for each in log_signatures._RULES if each is not rule)
    assert len(rules) == len(log_signatures._RULES) - 1, "the correlation id rule is not among the rules"
    original = log_signatures._RULES
    log_signatures._RULES = rules
    try:
        return normalize_line(line)
    finally:
        log_signatures._RULES = original


_CORPUS = [
    *(_PER_REQUEST.format(n=i, id=cid) for i, cid in enumerate(_CORRELATION_IDS)),
    *(line for line, _ in _FOLDED_BEFORE),
    "token QmFzZTY0VXJs-k2j4h6g8-z9x8c7v6 rejected",
    "token AAMkADAwMDBh-abc123def-ghi456jkl rejected",
    "Readiness probe failed for pod checkout-7d4b9c8f6d-x2k9p",
    "Readiness probe failed for pod checkout-7d4b9c8f6d-x2k9pq",
    "job 3f2c1a9e-1b2c-4d5e-8f90-123456789abc failed after 1532ms",
    "[http-nio-8080-exec-1] request failed",
    'Topic "orders-created-events1" not present in metadata after 60000 ms',
    "x-deadbeef-lq3k9z2a and job-123456-lq3k9z2a and job-lq3k9z2a-123456",
]


@pytest.mark.parametrize("line", _CORPUS)
def test_a_template_stored_before_the_rule_reads_again_as_today_s(line: str):
    """The rule runs after every rule that folds part of a line, and every rule leaves a placeholder as it is.
    So a template stored before the rule, normalized again, is what the line makes today: what lets an open case
    follow its line (re-keyed by the watcher) instead of holding an id nothing has any more."""
    stored = _without_correlation_rule(line)
    assert normalize_line(stored) == normalize_line(line), (
        f"{line!r}: stored as {stored!r}, read again as {normalize_line(stored)!r}, today {normalize_line(line)!r}"
    )


def test_a_template_stored_before_a_rule_existed_is_the_same_signature_now():
    """A case opened before a rule changes its line's template keeps the old id.
    Its stored template, normalized again, is the line's template today."""
    stored = _without_correlation_rule(_PER_REQUEST.format(n=3, id="lq3k9z2a-x81fp0ce"))
    now = normalize_line(_PER_REQUEST.format(n=4, id="mb7r2x0q-k4j8h2ss"))
    assert signature_id(stored) != signature_id(now), "the fixture is meant to model a changed id"
    assert same_signature(stored, now), f"the stored template {stored!r} did not match today's {now!r}"


def test_a_different_line_is_not_the_same_signature():
    stored = _without_correlation_rule(_PER_REQUEST.format(n=3, id="lq3k9z2a-x81fp0ce"))
    other = normalize_line(_PER_REQUEST.format(n=4, id="mb7r2x0q-k4j8h2ss").replace("answered 404", "timed out"))
    assert not same_signature(stored, other), "two different warnings were read as one signature"
    assert not same_signature("", other) and not same_signature(stored, "")


def test_a_mask_the_stack_added_since_is_applied_to_the_stored_template():
    masks = compile_masks([{"pattern": r"(?a)\brec_[a-z0-9]{7}\b", "replacement": "<record>"}])
    stored = normalize_line("WARN invoice sync failed for record rec_7hq2kx9: upstream timeout")
    now = normalize_line("WARN invoice sync failed for record rec_m4p8zt1: upstream timeout", masks)
    assert stored != now
    assert same_signature(stored, now, masks), "a stack's new mask stranded the template stored before it"
    assert not same_signature(stored, now), "without the stack's masks the two must differ"


#: Two long requests that open the same way for 189 characters and differ after ``request=``: two faults.
_SHARED_OPENING = (
    "ERROR c.e.gateway.UpstreamClient : request to upstream failed after all retries were exhausted; "
    "circuit breaker is now open and callers receive a fallback response until it closes, request="
)
_GET = (
    "GET:https://inventory.example/api/v2/warehouses/stock-levels/by-sku?include=reserved,inbound,outbound,"
    "damaged&region=us-east&format=json&page_size=500"
)
_POST = (
    "POST:https://payments.example/api/v1/charges/capture-and-settle?include=fees,refunds&currency=usd&"
    "idempotent=true&async=false&retries=3"
)


def test_a_template_today_s_rules_leave_as_it_is_holds_no_other_line():
    """A stored template the rules today do not change still has its line's id, so it matches nothing else:
    its cut head is not compared with every new line that opens the same way."""
    a, b = normalize_line(_SHARED_OPENING + _GET), normalize_line(_SHARED_OPENING + _POST)
    assert a.endswith("…") and b.endswith("…") and signature_id(a) != signature_id(b), (
        "the fixture must be two cut lines"
    )
    assert not same_signature(a, b), "a long line was held by another's case because the two open the same way"
    # The same opening, 300 characters of it, then a word the cut splits; and a shorter line that ends after that
    # opening with another word. The second opens with the first's head, and is still another line.
    opening = ("ERROR c.e.batch.Exporter : export stalled, " + " ".join(["queue drained"] * 30))[:300]
    long_line, short_line = normalize_line(opening + " " + "x" * 60), normalize_line(opening + " yes")
    assert long_line.endswith("…") and not short_line.endswith("…"), "the fixture must be one cut line, one whole"
    assert not same_signature(long_line, short_line), (
        "a cut template the rules leave as it is held a shorter line that opens with its head"
    )


def test_a_cut_head_backs_off_over_the_split_word_only():
    """For a template the rules did change, the cut head drops only the word the cut may have split, not
    everything back to the last space: a long URL is one space-free token, and the head must keep it."""
    stored = _without_correlation_rule("[checkout-lq3k9z2a-x81fp0ce] " + _SHARED_OPENING + _GET)
    same = normalize_line("[checkout-mb7r2x0q-k4j8h2ss] " + _SHARED_OPENING + _GET)
    other = normalize_line("[checkout-mb7r2x0q-k4j8h2ss] " + _SHARED_OPENING + _POST)
    assert stored.endswith("…") and normalize_line(stored) != same, "the fixture must be a cut template the rule moved"
    assert same_signature(stored, same), "the line's own template under today's rules was not matched"
    assert not same_signature(stored, other), "a request to another service was held by this one's case"


def _stored_with_head_of(chars: int) -> tuple[str, str]:
    """A cut template stored before the rule whose head, read again, is ``chars`` long; and today's template of a
    line that opens with that head."""
    filler = "x" * (chars - len("checkout-<id> "))
    stored = f"checkout-lq3k9z2a-x81fp0ce {filler} partialwo…"
    today = f"checkout-<id> {filler} partialword and the rest"
    return stored, today


def test_a_cut_head_decides_from_half_a_template_and_not_below():
    floor = log_signatures.TEMPLATE_MAX_CHARS // 2
    assert floor == 160
    stored, today = _stored_with_head_of(160)
    assert same_signature(stored, today), "a head of exactly half a template was refused"
    stored, today = _stored_with_head_of(159)
    assert not same_signature(stored, today), "a head one character short of half a template decided a match"


def test_a_cut_template_matches_by_its_head_when_the_rule_moved_the_cut():
    def _long(id_: str, tail: str) -> str:
        words = " ".join(f"rule{w} rejected" for w in "abcdefghijklmnopqrstuvwxyz")
        return f"ERROR [checkout-{id_}] c.e.c.Pricing : {words}{tail}"

    stored = _without_correlation_rule(_long("lq3k9z2a-x81fp0ce", " and more"))
    now = normalize_line(_long("mb7r2x0q-k4j8h2ss", " and more"))
    assert stored.endswith("…") and now.endswith("…"), "the fixture must be cut to model a long line"
    assert normalize_line(stored) != now, "the cut moved, so the templates differ as wholes"
    assert same_signature(stored, now), "a long line's stored template no longer matched once the cut moved"
    assert not same_signature(stored, normalize_line(_long("mb7r2x0q-k4j8h2ss", "").replace("rulea", "ruleq"))), (
        "a cut template matched a line whose head differs"
    )


_SETTLEMENT = (
    "payment provider rejected the settlement request because the merchant account configuration is incomplete "
    "for this region and the request cannot be completed until the onboarding steps are finished"
)


def test_a_whole_stored_template_holds_its_own_line_and_not_one_that_goes_on_past_it():
    """A stored template that was not cut is its whole line. A line that opens the same way and goes on past it is
    another line, however today's template of it is cut."""
    line = f"WARN [checkout-lq3k9z2a-x81fp0ce] c.e.p.SettlementClient : {_SETTLEMENT}"
    while len(normalize_line(line)) < 296:
        line += " again"
    stored = _without_correlation_rule(line)
    later = line.replace("lq3k9z2a-x81fp0ce", "mb7r2x0q-k4j8h2ss")
    same = normalize_line(later)
    longer = normalize_line(later + " SettlementGatewayTimeoutExceptionRaisedByWorker while retrying the capture")
    assert not stored.endswith("…") and longer.endswith("…") and longer != same, "the fixture: whole, then cut"
    assert same_signature(stored, same), "a whole stored template no longer held its own line"
    assert not same_signature(stored, longer), "a whole stored template held a longer line that only opens with it"


def _earlier(stored: str) -> object | None:
    earlier = getattr(log_signatures, "EarlierTemplate", None)
    assert earlier is not None, "log_signatures cannot read a template stored under earlier rules"
    return earlier.read(stored)


@pytest.mark.parametrize(
    "tail",
    [
        "took 12ab more words follow here",
        "id deadbeefcafez more words follow",
        "ref ORD0000001x more words follow",
        "at 1.2.3x more words follow",
        "rid checkout-lq3k9z2a-x81fp0ce0123 more words follow",
        "for sku-lq3k9z2a-hokwenuq more words follow",
    ],
)
def test_today_s_cut_templates_are_never_read_as_made_by_earlier_rules(tail: str):
    """The cut can split a token so that its head reads otherwise than it did whole (``deadbeefcafez`` is not hex,
    ``deadbeef`` is). Read whole, today's own cut template would then look changed by today's rules: a case on it
    would be re-keyed every tick, and pulled to any line that opens the same way."""
    base = "WARN payment provider responded slowly while settling batch " + "abcdefgh " * 28
    checked = 0
    for shift in range(40):
        today = normalize_line(base[: 320 - shift - 5] + " " + tail)
        if today.endswith("…"):
            checked += 1
            assert _earlier(today) is None, f"today's template ...{today[-40:]!r} reads as made by earlier rules"
    assert checked >= 20, f"only {checked} of the lines were cut: the fixture measures too little"


def test_a_long_line_stored_before_the_rule_is_held_by_today_s_template_wherever_the_cut_fell():
    """Before the id, after it, or inside its last part (the cut left a name and a whole first part). A cut inside
    the name or the first part leaves too little to tell an id from a name, and is not claimed."""
    words = "payment provider rejected the settlement request for the merchant account in this region "
    covered = {"before": 0, "after": 0, "inside the last part": 0}
    for length in range(220, 340):
        line = (words * 6)[:length] + " [checkout-lq3k9z2a-x81fp0ce] retry later " + words
        stored, today = _without_correlation_rule(line), normalize_line(line)
        body = stored[:-1]
        tail = body.rsplit(" ", 1)[-1]
        if "[checkout-lq3k9z2a-x81fp0ce]" in body:
            where = "after"
        elif not tail.startswith("[checkout"):
            where = "before"
        elif tail.startswith("[checkout-lq3k9z2a-"):
            where = "inside the last part"
        else:
            continue  # inside the name or the first part: not claimed
        assert stored == today or same_signature(stored, today), (
            f"cut {where} the id: stored ...{stored[-40:]!r} no longer holds today's ...{today[-40:]!r}"
        )
        covered[where] += 1
    assert all(covered.values()), f"the fixture missed a place the cut can fall: {covered}"


def test_a_store_narrowed_to_the_opening_misses_no_line_a_cut_template_holds():
    """The database is asked for ``again`` and the templates that open with ``opening``; :meth:`holds` decides among
    them. Every template it holds must be among them: a cut template whose head is shorter than the stored one's
    (down to half a template), one whose head goes on past it, and a whole line that opens with it."""
    template_class = getattr(log_signatures, "EarlierTemplate", None)
    assert template_class is not None, "log_signatures cannot read a template stored under earlier rules"
    head = ("payment provider rejected the settlement request for the merchant account in this region " * 4)[:262]
    floor = log_signatures.CUT_HEAD_MIN_CHARS
    assert " " not in head[floor - 1 : floor + 1], "the fixture: the shortest head must end inside a word"
    earlier = template_class(again="another template altogether", head=head)
    opening = getattr(earlier, "opening", None)
    assert opening is not None, "a cut template with a head of more than half a template gave the store no opening"
    candidates = [head[:k] + " qq…" for k in range(150, len(head) + 1)]
    candidates += [head + " and the request goes on past the stored head…", head + " and the rest of the line"]
    held = [each for each in candidates if earlier.holds(each)]
    missed = [each for each in held if each != earlier.again and not each.startswith(opening)]
    assert missed == [], f"lines it holds that a store narrowed to {opening[-20:]!r} would not return: {missed[:3]}"
    assert head[: log_signatures.CUT_HEAD_MIN_CHARS] + " qq…" in held, "the fixture: the shortest head never held"
    assert len(held) > 90, f"the fixture: only {len(held)} of the templates are held"


def test_a_template_held_whole_gives_the_store_no_opening():
    """A stored template that was not cut holds its whole line alone, and one whose head is under half a template
    decides nothing by it: neither may widen what the store returns."""
    template_class = getattr(log_signatures, "EarlierTemplate", None)
    assert template_class is not None, "log_signatures cannot read a template stored under earlier rules"
    whole = getattr(template_class(again="whole", head=None), "opening", "no opening at all")
    assert whole is None, f"a template held whole widened the store to {whole!r}"
    short = getattr(template_class(again="cut", head="x" * (log_signatures.CUT_HEAD_MIN_CHARS - 1)), "opening", "none")
    assert short is None, f"a head under half a template widened the store to {short!r}"


def test_blank_and_non_string_lines_are_safe():
    assert normalize_line("") == ""
    assert normalize_line("   \t ") == ""
    assert normalize_line(None) == ""  # type: ignore[arg-type]


# --- signature id -----------------------------------------------------------


def test_signature_id_is_stable_across_processes():
    """Pinned literal: a salted hash (Python's `hash`) would change per run and
    silently orphan every persisted signature after a restart."""
    assert signature_id("a b c") == signature_id("a b c")
    assert signature_id("a b c") != signature_id("a b d")
    assert len(signature_id("x")) == 16
    # Pinned literal. If this ever changes, every persisted signature id is
    # orphaned — so the change must be deliberate and migrated, not incidental.
    assert signature_id("ERROR: boom") == "3e2a17f63ca730bf"


def test_same_line_shapes_share_one_signature_id():
    a = normalize_line("2026-09-20 01:00:00 UTC [1] ERROR: boom 5")
    b = normalize_line("2026-09-21 02:00:00 UTC [999] ERROR: boom 12")
    assert signature_id(a) == signature_id(b)


# --- clustering -------------------------------------------------------------


def _entry(line: str, *, offset: int = 0, service: str | None = None) -> LogEntry:
    return LogEntry(
        line=line, timestamp=datetime(2026, 9, 20, 12, 0, tzinfo=UTC) + timedelta(seconds=offset), service=service
    )


def test_clusters_are_ranked_by_count_descending():
    entries = ["ERROR boom 1"] * 5 + ["WARN other 2"] * 3 + ["INFO rare 3"]
    clusters = cluster_entries(entries)
    assert [c.count for c in clusters] == [5, 3, 1]


def test_ranking_is_total_so_the_order_is_reproducible():
    """Equal counts must break on template, or a shadow comparison reads an
    unstable sort as disagreement."""
    first = cluster_entries(["a err 1", "b err 2"])
    second = cluster_entries(["b err 2", "a err 1"])
    assert [c.template for c in first] == [c.template for c in second]


def test_samples_are_capped_and_keep_the_raw_line():
    clusters = cluster_entries([f"ERROR boom {i}" for i in range(10)], samples_per_cluster=2)
    assert len(clusters) == 1
    assert len(clusters[0].samples) == 2
    # Samples are the untouched originals — the template is the masked form.
    assert clusters[0].samples[0] == "ERROR boom 0"
    assert "<n>" in clusters[0].template


def test_services_are_collected_without_duplicates():
    clusters = cluster_entries(
        [
            _entry("ERROR boom 1", service="api"),
            _entry("ERROR boom 2", service="api"),
            _entry("ERROR boom 3", service="ml"),
        ]
    )
    assert sorted(clusters[0].services) == ["api", "ml"]


def test_first_and_last_seen_span_the_cluster():
    clusters = cluster_entries([_entry("ERROR boom 1", offset=0), _entry("ERROR boom 2", offset=120)])
    assert clusters[0].span_seconds == 120
    assert clusters[0].rate_per_hour == 60.0  # 2 in 120s


def test_rate_is_none_for_an_instantaneous_or_single_line_cluster():
    """Dividing a 1-second burst by the window would understate a spike by
    orders of magnitude; no rate is more honest than a wrong one."""
    assert cluster_entries([_entry("ERROR once", offset=0)])[0].rate_per_hour is None
    same_instant = cluster_entries([_entry("ERROR x 1", offset=5), _entry("ERROR x 2", offset=5)])
    assert same_instant[0].rate_per_hour is None


def test_blank_entries_are_dropped_not_clustered():
    clusters = cluster_entries(["", "   ", "ERROR real 1"])
    assert len(clusters) == 1
    assert cluster_stats(clusters) == {"clusters": 1, "lines": 1, "singletons": 1}


def test_a_volume_spike_cannot_crowd_out_a_rare_signature():
    """The whole point of #289. 5,000 spike lines plus one rare fault: the rare
    one must still appear in a 25-row table, which it never did in a 120-line
    raw tail."""
    entries = [f"DNS resolve failed for host-{i}" for i in range(5000)]
    entries.append("ERROR LazyInitializationException on Company")
    table = format_cluster_table(cluster_entries(entries), max_clusters=25)
    assert "LazyInitializationException" in table


def test_real_corpus_shapes_compress_by_an_order_of_magnitude():
    """Mirrors the measured result: many near-identical lines differing only in
    mailbox, notification id, pid, thread and duration are one fault each."""
    lines: list[str] = []
    for i in range(40):
        lines.append(
            f"2026-09-20 20:{i % 60:02d}:09.876 UTC [{190000 + i}] ERROR:  duplicate key value "
            f'violates unique constraint "idx_email_external_id"'
        )
        lines.append(
            f"WARN {1000 + i} --- [acme-backend] [MessageBroker-{i}] c.e.m.i.MsGraphFetcher : "
            f"listAttachments failed for user{i}@example.com AAMkADAwMDBhYWFhLTEx{i}Ex4mPl3AAA= "
            f"after {i * 7}ms: NotFound"
        )
    clusters = cluster_entries(lines)
    assert len(lines) == 80
    assert len(clusters) == 2, [c.template for c in clusters]
    assert {c.count for c in clusters} == {40}


# --- prompt table -----------------------------------------------------------


def test_table_states_the_omitted_tail_rather_than_dropping_it():
    """ "There were 40 more signatures" is itself a finding."""
    entries = [f"ERROR distinct_fault_{i}_here" for i in range(30)]
    table = format_cluster_table(cluster_entries(entries), max_clusters=5)
    assert "and 25 more signature(s)" in table
    assert "25 line(s)" in table


def test_table_shows_counts_signature_ids_and_samples():
    table = format_cluster_table(cluster_entries(["ERROR boom 1", "ERROR boom 2"]))
    assert "[2×]" in table
    assert "sig=" in table
    assert "template:" in table
    assert "sample:" in table


def test_empty_table_says_so():
    assert format_cluster_table([]) == "(no matching log lines in this window)"


def test_long_samples_are_trimmed():
    long_line = "ERROR " + "x" * 500
    table = format_cluster_table(cluster_entries([long_line]), max_sample_chars=50)
    sample_lines = [ln for ln in table.splitlines() if ln.strip().startswith("sample:")]
    assert sample_lines, table
    assert all(ln.endswith("…") and len(ln) < 120 for ln in sample_lines), sample_lines
    # The template has its own, larger cap and is not governed by max_sample_chars.
    template_line = next(ln for ln in table.splitlines() if "template:" in ln)
    assert len(template_line) <= 360


def test_cluster_dataclass_span_is_zero_without_timestamps():
    c = LogCluster(signature_id="s", template="t", count=1)
    assert c.span_seconds == 0.0
    assert c.rate_per_hour is None
