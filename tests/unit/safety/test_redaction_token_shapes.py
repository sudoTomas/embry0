"""#826: token shapes the redactor did not know, and a URL password with an empty user.

Stripe secret and restricted keys, Google API keys, npm tokens, Slack app-level tokens, and a 40-character AWS
secret access key after an AWS secret name or flag were kept as written by every redactor, unless they followed a
secret-sounding name with ``=`` or ``:``; and ``redis://:pw@host``, a password with an empty user, by every one.
Each shape has its positive cases here, through each redactor that applies it, and its near misses, which every
redactor leaves as written.

Every token value is built from pieces at import, so a secret scanner reading this file sees no token. None is a
real credential.

Every test here runs with the process's memory capped (tests/fixtures/memory_cap.py): a rule that grew without
bound on the long inputs below fails at once with MemoryError instead of taking the host's memory first.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest

from embry0.safety.redaction import (
    REDACTED,
    redact_bounded,
    redact_event,
    redact_log_text,
    redact_secrets,
    redact_token_shapes,
)
from embry0.workflows.verification.scrub import scrub_output
from tests.fixtures.cpu_cost import cost, same
from tests.unit.safety.test_redaction import REDACTION_COST

pytestmark = pytest.mark.memory_capped

#: Prefixes a secret scanner reads, kept apart from their values.
SK_LIVE, RK_LIVE, SK_TEST, RK_TEST, PK_LIVE = (
    "sk" + "_live_",
    "rk" + "_live_",
    "sk" + "_test_",
    "rk" + "_test_",
    "pk" + "_live_",
)
AIZA, NPM, XAPP = "AI" + "za", "npm" + "_", "xapp" + "-"
#: The escape character that starts a terminal colour code.
ESC = "\x1b"

STRIPE_SECRET = SK_LIVE + "Zq8Vw2xK9mN4pR7sT1vA3bC5"  # 24 characters, as older keys run
STRIPE_RESTRICTED = RK_LIVE + "51H8aBcDeF" + "gHiJkLmNoPqRsTuV"
STRIPE_LONG = SK_LIVE + "51Hq" + "aB3cD4eF5g" * 9 + "x2y3z"  # 99 characters, as newer keys run
STRIPE_TEST = SK_TEST + "4eQ39HqLyjWDarjtT1zdp7dc"
STRIPE_TEST_RESTRICTED = RK_TEST + "9mN4pR7sT1vA3bC5dE7fG9hJ"
GOOGLE = AIZA + "SyBx9kL2mN7p" + "Bx9kL2-N7pBx" + "9kL2mN7pR4_"  # AIza and 35 characters
NPM_TOKEN = NPM + "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6q7R8"  # npm_ and 36 characters
SLACK_APP = XAPP + "1-A0123456789-1234567890123-" + "0f1e2d3c4b5a6978" * 4
#: Forty characters of an AWS secret access key's alphabet.
AWS_FORTY = "Zq8Vw2xK9m/N4pR7sT1v" + "+A3bC5dE7fG9hJ2kL4mN"
PASSWORD = "Zq8Vw2xK" + "p%40ss"


def test_the_fixtures_have_the_shapes_they_stand_for() -> None:
    assert len(GOOGLE) == 39 and len(NPM_TOKEN) == 40 and len(AWS_FORTY) == 40
    assert len(STRIPE_SECRET) == 32 and len(STRIPE_LONG) == 107


#: (text, the token in it): each found by its shape alone, wherever it turns up.
TOKENS = [
    (f"stripe rejected {STRIPE_SECRET} with 401", STRIPE_SECRET),
    (f"restricted key {STRIPE_RESTRICTED} expired", STRIPE_RESTRICTED),
    (f"Authorization header carried {STRIPE_LONG}", STRIPE_LONG),
    (f'{{"key": "x", "raw": "{STRIPE_TEST}"}}', STRIPE_TEST),
    (f"retry with {STRIPE_TEST_RESTRICTED}.", STRIPE_TEST_RESTRICTED),
    (f"GET https://maps.googleapis.com/maps/api/geocode/json?key={GOOGLE}&address=x 403", GOOGLE),
    (f"firebase init with {GOOGLE}", GOOGLE),
    (f"//registry.npmjs.org/:_authToken {NPM_TOKEN}", NPM_TOKEN),
    (f"npm ERR! 403 token {NPM_TOKEN} has no publish rights", NPM_TOKEN),
    (f"socket mode connect with {SLACK_APP} failed", SLACK_APP),
    # A 40-character AWS secret after an AWS secret name or flag, however it is separated from it.
    (f"aws configure set aws_secret_access_key {AWS_FORTY}", AWS_FORTY),
    (f"aws s3 ls --aws-secret-access-key {AWS_FORTY}", AWS_FORTY),
    (f"rclone copy --s3-secret-access-key {AWS_FORTY} src dst", AWS_FORTY),
    (f"export MY_AWS_SECRET_ACCESS_KEY={AWS_FORTY}", AWS_FORTY),
    (f'{{"AccessKeyId": "x", "SecretAccessKey": "{AWS_FORTY}", "Expiration": "y"}}', AWS_FORTY),
    (f'"{{\\"SecretAccessKey\\": \\"{AWS_FORTY}\\"}}"', AWS_FORTY),  # a JSON document inside a JSON string
    (f"secret_access_key: {AWS_FORTY}", AWS_FORTY),
    (f"awsSecretAccessKey='{AWS_FORTY}'", AWS_FORTY),
    (f"AWS_SECRET_KEY {AWS_FORTY}", AWS_FORTY),
    # The STS answer botocore's debug log prints, Ruby's "=>", a CSV row, a table, and a column far to the right.
    (f"<Credentials><SecretAccessKey>{AWS_FORTY}</SecretAccessKey></Credentials>", AWS_FORTY),
    (f":SecretAccessKey => {AWS_FORTY},", AWS_FORTY),
    # Ruby with snake_case names, which the scrubber's own assignment rule reads as secret names too.
    (f":aws_secret_access_key => '{AWS_FORTY}'", AWS_FORTY),
    (f":secret_access_key => '{AWS_FORTY}',", AWS_FORTY),
    (f"aws_secret_access_key => {AWS_FORTY}", AWS_FORTY),
    (f"aws_access_key_id,aws_secret_access_key,{AWS_FORTY}", AWS_FORTY),
    (f"| aws_secret_access_key | {AWS_FORTY} |", AWS_FORTY),
    ("aws_secret_access_key" + " " * 200 + AWS_FORTY, AWS_FORTY),
]
#: An AWS secret on the line after its name: after a colon (YAML), or indented. The verification scrubber reads one
#: line at a time, so these are the whole-text redactors' alone.
NEXT_LINE = [
    (f"default:\n  aws_secret_access_key:\n    {AWS_FORTY}\n", AWS_FORTY),
    (f"aws_secret_access_key\n    {AWS_FORTY}", AWS_FORTY),
    (f"SecretAccessKey =\r\n  {AWS_FORTY}", AWS_FORTY),
]
#: The same tokens glued to the word before them (#57), where no word boundary precedes their prefix.
GLUED = [
    (f"STRIPE_KEY_{STRIPE_SECRET}", STRIPE_SECRET),  # after an underscore
    (f"v2{STRIPE_SECRET}", STRIPE_SECRET),  # after a digit
    (f"令牌{STRIPE_RESTRICTED}", STRIPE_RESTRICTED),
    (f"key{GOOGLE}", GOOGLE),
    (f"token{NPM_TOKEN}", NPM_TOKEN),
    (f"app{SLACK_APP}", SLACK_APP),
]
#: A Stripe key right after an escape that ends in an ASCII letter: no word boundary before its prefix, and an ASCII
#: letter before it, yet no word of a name. JSON's "\\n" and "\\t" and "\\u003e", and a URL's "%3D", "%3A", "%0A".
ESCAPED = [
    (f"line one\\n{STRIPE_SECRET}", STRIPE_SECRET),
    (f"name\\t{STRIPE_LONG}", STRIPE_LONG),
    (f"carriage\\r{STRIPE_RESTRICTED}", STRIPE_RESTRICTED),
    (f"key%3D{STRIPE_SECRET}", STRIPE_SECRET),
    (f"key%3A{STRIPE_TEST}", STRIPE_TEST),
    (f"a%0A{STRIPE_LONG}", STRIPE_LONG),
    (f"prompt\\u003e{STRIPE_SECRET}", STRIPE_SECRET),
    (f"prompt>{STRIPE_SECRET}", STRIPE_SECRET),
    # JSON's other escapes, a lowercase percent escape and other \u escapes.
    (f"bell\\b{STRIPE_SECRET}", STRIPE_SECRET),
    (f"page\\f{STRIPE_LONG}", STRIPE_LONG),
    (f"key%3d{STRIPE_SECRET}", STRIPE_SECRET),
    (f"quote\\u0022{STRIPE_TEST}", STRIPE_TEST),
    (f"name\\u00e9{STRIPE_RESTRICTED}", STRIPE_RESTRICTED),
    (f"b'\\x1b{STRIPE_SECRET}", STRIPE_SECRET),  # a Python bytes repr
    (f"'\\x0c{STRIPE_LONG}", STRIPE_LONG),
    (f"\\U0000003e{STRIPE_SECRET}", STRIPE_SECRET),
    (f"bell\\a{STRIPE_SECRET}", STRIPE_SECRET),  # any letter after a backslash, not only JSON's
    (f"tab\\v{STRIPE_LONG}", STRIPE_LONG),
    (f"odd\\q{STRIPE_SECRET}", STRIPE_SECRET),
]
#: (text, the password in it): a URL password with an empty user.
URLS = [
    (f"redis-cli -u redis://:{PASSWORD}@cache:6379/0 ping", PASSWORD),
    (f"connecting to rediss://:{PASSWORD}@cache.example.com:6380 failed", PASSWORD),
    (f"amqp://:{PASSWORD}@mq/vhost refused", PASSWORD),
    (f"DATABASE_URL is postgres://:{PASSWORD}@db:5432/app", PASSWORD),
]

Redactor = Callable[[str], str]
#: Each redactor that applies the token rules, and the name a failure reads with.
TOKEN_REDACTORS: list[tuple[str, Redactor]] = [
    ("redact_secrets", lambda t: redact_secrets(t)),
    ("redact_log_text", lambda t: redact_log_text(t, [])),
    ("redact_bounded", lambda t: redact_bounded(t, 4000, redact=lambda s: redact_log_text(s, []))),
    ("redact_token_shapes", redact_token_shapes),
    ("scrub_output", lambda t: scrub_output(t)),
    ("redact_event", lambda t: str(redact_event({"type": "tool_result", "content": t}, [])["content"])),
]
#: The redactors that apply the URL rule: the token rules alone (the verification scrubber's) do not.
URL_REDACTORS = [entry for entry in TOKEN_REDACTORS if entry[0] not in ("redact_token_shapes", "scrub_output")]
GLUED_REDACTORS = [entry for entry in TOKEN_REDACTORS if entry[0] in ("redact_secrets", "redact_token_shapes")]
#: The redactors without redact_log_text's PII rules, which redact any long opaque run by design.
WHOLE_TEXT_REDACTORS = [entry for entry in TOKEN_REDACTORS if entry[0] != "scrub_output"]
EXACT_REDACTORS = [entry for entry in TOKEN_REDACTORS if entry[0] not in ("redact_log_text", "redact_bounded")]


def _ids(cases: list[tuple[str, str]]) -> list[str]:
    return [f"{index}-{secret[:6]}" for index, (_, secret) in enumerate(cases)]


def _assert_gone(redact: tuple[str, Redactor], text: str, secret: str) -> None:
    name, function = redact
    out = function(text)
    left = [part for part in (secret, secret[-12:], secret[:12]) if part in out]
    assert not left, f"{name} left {left} readable in {out!r}"
    assert REDACTED in out, f"{name}: {out!r}"


@pytest.mark.parametrize("redact", TOKEN_REDACTORS, ids=[name for name, _ in TOKEN_REDACTORS])
@pytest.mark.parametrize(("text", "secret"), TOKENS, ids=_ids(TOKENS))
def test_each_new_token_shape_is_redacted(text: str, secret: str, redact: tuple[str, Redactor]) -> None:
    _assert_gone(redact, text, secret)


@pytest.mark.parametrize("redact", WHOLE_TEXT_REDACTORS, ids=[name for name, _ in WHOLE_TEXT_REDACTORS])
@pytest.mark.parametrize(("text", "secret"), NEXT_LINE, ids=_ids(NEXT_LINE))
def test_an_aws_secret_on_the_line_after_its_name_is_redacted(
    text: str, secret: str, redact: tuple[str, Redactor]
) -> None:
    _assert_gone(redact, text, secret)


@pytest.mark.parametrize("redact", GLUED_REDACTORS, ids=[name for name, _ in GLUED_REDACTORS])
@pytest.mark.parametrize(("text", "secret"), GLUED, ids=_ids(GLUED))
def test_each_new_token_shape_is_redacted_glued_to_the_word_before_it(
    text: str, secret: str, redact: tuple[str, Redactor]
) -> None:
    _assert_gone(redact, f"rejected {text} today", secret)


@pytest.mark.parametrize("redact", EXACT_REDACTORS, ids=[name for name, _ in EXACT_REDACTORS])
@pytest.mark.parametrize(("text", "secret"), ESCAPED, ids=_ids(ESCAPED))
def test_a_stripe_key_right_after_an_escape_is_redacted(text: str, secret: str, redact: tuple[str, Redactor]) -> None:
    _assert_gone(redact, f'{{"prompt": "{text} rejected"}}', secret)


@pytest.mark.parametrize("redact", URL_REDACTORS, ids=[name for name, _ in URL_REDACTORS])
@pytest.mark.parametrize(("text", "secret"), URLS, ids=_ids(URLS))
def test_a_url_password_with_an_empty_user_is_redacted(text: str, secret: str, redact: tuple[str, Redactor]) -> None:
    _assert_gone(redact, text, secret)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("password => " + PASSWORD, f"password => {REDACTED}"),
        (
            "{'password' => '" + PASSWORD + "', :token => '" + PASSWORD + "'}",
            f"{{'password' => '{REDACTED}', :token => '{REDACTED}'}}",
        ),
        ("db_password=" + PASSWORD, f"db_password={REDACTED}"),
    ],
)
def test_a_secret_name_s_arrow_takes_the_value_after_it(text: str, redacted: str) -> None:
    """Ruby's and PHP's "=>": read as "=", the name rule redacted the ">" and left the value after it readable."""
    assert redact_secrets(text) == redacted


def test_the_url_rule_keeps_the_scheme_and_the_host() -> None:
    assert redact_secrets(f"redis://:{PASSWORD}@cache:6379/0") == f"redis://{REDACTED}@cache:6379/0"


def test_an_aws_secret_keeps_its_name_so_the_line_still_reads() -> None:
    assert redact_token_shapes(f"aws configure set aws_secret_access_key {AWS_FORTY}") == (
        f"aws configure set aws_secret_access_key {REDACTED}"
    )
    assert redact_token_shapes(f'"SecretAccessKey": "{AWS_FORTY}"') == f'"SecretAccessKey": "{REDACTED}"'


#: Near misses of each shape: ordinary words, identifiers, hashes and public keys, which every redactor without
#: redact_log_text's PII rules leaves as written.
NEAR_MISSES = [
    # Stripe: a publishable key is public; too short; an identifier that holds the prefix.
    PK_LIVE + "Zq8Vw2xK9mN4pR7sT1vA3bC5",
    SK_LIVE + "Zq8Vw2xK9mN4pR7sT1v",  # 19 characters
    SK_LIVE + "mode_enabled_for_this_account",
    SK_TEST + "suite_runner_configuration",
    "task" + "_live_" + "ConfigurationHandlerForTheQueue",  # glued, but no digit
    "risk" + "_test_" + "a1b2",
    # Names that end in "sk" or "rk" and go on in camelCase with a digit: glued to an ASCII letter, not a key.
    "framework" + "_test_" + "handlesLargeUploadsOver10MB",
    "network" + "_test_" + "shouldReconnectAfter30Seconds",
    "bark" + "_live_" + "streamEventsForVersion2Plus",
    "FAILED tests/test_upload.py::framework" + "_test_" + "handlesLargeUploadsOver10MB - AssertionError",
    # A name after the prefix itself, with no digit.
    SK_TEST + "parsesConfigFromTheEnvironment",
    "def " + SK_TEST + "parsesConfigFromTheEnvironment():",
    # Google: one short of 39, one past it, a word that starts with the prefix, glued with no digit.
    AIZA + "SyBx9kL2mN7pBx9kL2mN7pBx9kL2mN7pR4",
    AIZA + "SyBx9kL2mN7pBx9kL2mN7pBx9kL2mN7pR4_x",
    AIZA + "tionWorkflowStep",
    AIZA + "ConfigurationHandlerForTheQueueXYZW",  # 39 characters, with no digit
    "key" + AIZA + "SyBxqkLamNbpBxqkLamNbpBxqkLamNbpRc_",
    # npm: its own variables, one short of 36, one past it, glued with no digit.
    NPM + "config_registry=https://registry.npmjs.org/",
    NPM + "package_version=1.2.3",
    NPM + "lifecycle_event=test",
    NPM + "package_devDependencies_typescript_x=5.4.0",  # 36 after the prefix, underscores among them
    NPM + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R",
    NPM + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8x",
    "p" + NPM + "ConfigurationHandlerForTheQueueNowXy",  # 36, no digit
    # Slack app-level: a host name and a word that start with the prefix, a last part too short.
    XAPP + "production-server-01",
    XAPP + "1-config",
    XAPP + "1-A0123456789-1234567890123-0f1e2d3c",
    # AWS: a commit hash is 40 characters, so it is only the name before one that makes a secret of it. A hash after
    # any other word, with each separator the rule takes, and one alone.
    "commit 0123456789abcdef0123456789abcdef01234567 merged",
    '{"sha": "0123456789abcdef0123456789abcdef01234567", "ref": "main"}',
    "sha: 0123456789abcdef0123456789abcdef01234567",
    "sha=0123456789abcdef0123456789abcdef01234567",
    "sha => 0123456789abcdef0123456789abcdef01234567",
    "sha,0123456789abcdef0123456789abcdef01234567,main",
    "| sha | 0123456789abcdef0123456789abcdef01234567 |",
    "<sha>0123456789abcdef0123456789abcdef01234567</sha>",
    "sha:\n  0123456789abcdef0123456789abcdef01234567",
    "  0123456789abcdef0123456789abcdef01234567 fix: thing",
    "- 0123456789abcdef0123456789abcdef01234567",
    "0123456789abcdef0123456789abcdef01234567",
    # A hash at the start of the line after a name, with or without a separator: no format puts a value at column
    # 0, under its name.
    "missing aws_secret_access_key\n0123456789abcdef0123456789abcdef01234567 is the commit",
    "checked aws_secret_access_key,\n0123456789abcdef0123456789abcdef01234567 merged",
    "</SecretAccessKey>\n0123456789abcdef0123456789abcdef01234567",
    # A ">" after a space is a shell's redirect, not a tag's end: this path is 40 characters.
    "printenv AWS_SECRET_ACCESS_KEY > /github/workspace/infrastructure/secrets",
    # The name with no value; values one short and one past 40.
    "aws_secret_access_key is not set",
    "aws configure set aws_secret_access_key " + AWS_FORTY[:39],
    "aws configure set aws_secret_access_key " + AWS_FORTY + "Q",
    "AWS secret access key " + AWS_FORTY[:8] + " rotated",
    # URLs: a port with no user, an empty password, no password at all, an IPv6 host.
    "listening on http://:8080/health",
    "scheme://:@host/path",
    "ftp://@host/pub",
    "http://[::1]:8080/x",
]


@pytest.mark.parametrize("redact", EXACT_REDACTORS, ids=[name for name, _ in EXACT_REDACTORS])
@pytest.mark.parametrize("text", NEAR_MISSES, ids=[f"{index}-{text[:10]}" for index, text in enumerate(NEAR_MISSES)])
def test_near_misses_of_the_new_shapes_are_left_alone(text: str, redact: tuple[str, Redactor]) -> None:
    name, function = redact
    assert function(text) == text, f"{name} changed {text!r}"


#: Text built to make a rule backtrack: runs of each new rule's prefix, and one prefix before a long run. About 40,000
#: characters each: a rule with an unbounded lazy run before the AWS names costs about 3,500 passes of re on 36,000
#: characters, past REDACTION_COST, so a rule that backtracks fails here in seconds rather than running for minutes.
HOSTILE = {
    "sk_live runs": SK_LIVE * 5_000,
    "sk_live then a run": "x " + SK_LIVE + "a" * 40_000,
    "glued sk_live then a run": "x" * 1_000 + SK_LIVE + "a" * 40_000,
    "sk_live after underscores": ("_" + SK_LIVE) * 4_500,
    "sk_live after an underscore then a run": "_" + SK_LIVE + "a" * 40_000,
    "AIza runs": AIZA * 10_000,
    "AIza then a run": AIZA + "a" * 40_000,
    "glued AIza runs": ("k" + AIZA) * 8_000,
    "npm runs": NPM * 10_000,
    "npm then a run": NPM + "a" * 40_000,
    "xapp runs": (XAPP + "1-") * 5_700,
    "xapp parts": (XAPP + "1-AAAAAAAA-11111111-") * 1_600,
    "xapp then a run": XAPP + "1-" + "A" * 20_000 + "-" + "1" * 20_000,
    "aws names": "aws_secret_access_key " * 1_800,
    "aws name then spaces": "aws_secret_access_key" + " " * 40_000,
    "aws name then a run": "aws_secret_access_key " + "a" * 40_000,
    "secret access key runs": "secret-access-key-" * 2_200,
    "aws names, far columns and breaks": ("aws_secret_access_key" + " " * 256 + "\n" + " " * 255 + "x") * 70,
    "aws names, colons, breaks": ("aws_secret_access_key:" + " " * 256 + "\n" + " " * 256) * 70,
    "aws names and separators": "aws_secret_access_key=>,|>:= " * 1_300,
    "xml names": "<SecretAccessKey>" * 2_300,
    "empty users": "a://:" * 8_000,
    "empty user then a run": "a://:" + "b" * 40_000,
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_the_new_rules_stay_linear(name: str) -> None:
    text = HOSTILE[name]
    measured = cost(same(lambda: (redact_secrets(text), redact_token_shapes(text), scrub_output(text))), [text])
    assert measured < REDACTION_COST, f"redacting and scrubbing cost {measured:.0f} passes of re over {name!r}"


#: Every redactor.
ALL_FOUR: list[tuple[str, Redactor]] = [
    ("redact_secrets", lambda t: redact_secrets(t)),
    ("redact_log_text", lambda t: redact_log_text(t, [])),
    ("redact_token_shapes", redact_token_shapes),
    ("scrub_output", lambda t: scrub_output(t)),
]


#: Pieces the same-result-twice fuzz builds its lines from: names, separators, quotes, escapes, control sequences
#: as bytes and as text.
_PIECES = [
    "password",
    "token",
    "key",
    "api_key",
    "auth",
    "GITHUB_TOKEN__A",
    "msg",
    "x",
    "bob",
    "hunter2",
    "=",
    ": ",
    ":",
    "=>",
    '"',
    "'",
    "\\",
    '\\"',
    ",",
    "}",
    "{",
    "]",
    "[",
    "(",
    ")",
    " ",
    "_",
    "__",
    "0",
    "7",
    "m",
    SK_LIVE,
    "Ab3dEf9hIj2kLm4nOp6qRs8tUv",
    "null",
    "true",
    "123",
    "\t",
    "%3D",
    "\\n",
    "b'",
    REDACTED,
    ESC,
    ESC + "[",
    ESC + "[0m",
    ESC + "[1;31m",
    ESC + "(B",
    ESC + "]8;;",
    "\a",
    ESC + "\\",
    "\\x1b[",
    "\\e[",
    "\\033[",
    "\\u001b[",
    "0m",
    "31m",
    "K",
]


#: An assignment's parts: names, separators, quotes, and what a value may hold, other assignments included. Lines of
#: loose pieces rarely put a name, a separator and a value together, so the assignment lines carry the search.
_NAMES = ["password", "token", "key", "api_key", "auth", "GITHUB_TOKEN__A", "msg", "x", "user"]
_SEPARATORS = ["=", "=>", " => ", ": ", ":", " = ", "':", '":', "' =>", '\\":']
_QUOTES = ["", "", "'", '"', '\\"']
_VALUE_PARTS = ["x", "abc", "hunter2", "'", '"', "\\", '\\"', "[", "]", "(", ")", "{", "}", ",", ";", " ", "b'", ">",
                "=", REDACTED, "Ab3dEf9hIj2kLm4nOp6qRs8tUv", SK_LIVE, "true", "null", "123", ESC, ESC + "[",
                ESC + "[0m", ESC + "(B", ESC + "]0;", "\a", "\\x1b[", "\\e["]  # fmt: skip


def _assignment(rng: random.Random, depth: int = 0) -> str:
    quote = rng.choice(_QUOTES)
    value = "".join(
        rng.choice(_VALUE_PARTS) if depth > 1 or rng.random() < 0.8 else _assignment(rng, depth + 1)
        for _ in range(rng.randint(0, 4))
    )
    closing = quote if quote and rng.random() < 0.8 else ""
    return f"{quote}{rng.choice(_NAMES)}{closing}{rng.choice(_SEPARATORS)}{value}"


def test_every_redactor_gives_the_same_result_run_twice() -> None:
    rng = random.Random(826)
    lines = ["".join(rng.choice(_PIECES) for _ in range(rng.randint(1, 14))) for _ in range(3_000)]
    lines += [
        rng.choice(["", "{", "7", " "])
        + rng.choice([" ", ", ", ""]).join(_assignment(rng) for _ in range(rng.randint(1, 3)))
        for _ in range(12_000)
    ]
    for line in lines:
        for name, function in ALL_FOUR:
            once = function(line)
            assert function(once) == once, f"{name} changes its own output: {line!r} -> {once!r} -> {function(once)!r}"


@pytest.mark.parametrize(
    "line",
    ["key=>auth=x'", "'token': password=abc'", 'token":password=[', "password=> auth=[", "token':(]]", "token:()]"],
)
def test_the_review_s_lines_give_the_same_result_run_twice(line: str) -> None:
    for name, function in ALL_FOUR:
        once = function(line)
        assert function(once) == once, f"{name}: {line!r} -> {once!r} -> {function(once)!r}"


#: A list, a tuple or a bytes literal under a secret name, as Django, parse_qs, requests and a bytes repr print them.
_NAMED_SEQUENCES = [
    "<QueryDict: {'username': ['bob'], 'password': ['" + PASSWORD + "']}>",
    "{'user': ['bob'], 'password': ['" + PASSWORD + "']}",
    "{'password': b'" + PASSWORD + "'}",
    '{"token": ["' + PASSWORD + '", "x"]}',
    "connect(password=('bob', '" + PASSWORD + "'))",
]


@pytest.mark.parametrize("text", _NAMED_SEQUENCES, ids=[f"{i}" for i in range(len(_NAMED_SEQUENCES))])
@pytest.mark.parametrize(
    "redact", ALL_FOUR[:2] + ALL_FOUR[3:], ids=["redact_secrets", "redact_log_text", "scrub_output"]
)
def test_a_sequence_or_bytes_under_a_secret_name_never_reads_as_redacted(
    text: str, redact: tuple[str, Redactor]
) -> None:
    """The value goes whole: a marker before the rest of the secret would read as if it had gone."""
    name, function = redact
    out = function(text)
    assert "Zq8Vw2xK" not in out and REDACTED in out, f"{name}: {out!r}"


def test_a_list_with_no_string_under_a_secret_name_still_parses() -> None:
    import json

    for name, function in ALL_FOUR[:2]:
        out = function('{"token": [true, 5], "n": 1}')
        assert json.loads(out) == {"token": [REDACTED], "n": 1}, f"{name}: {out!r}"


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("{'password': b'" + PASSWORD + "'}", f"{{'password': b'{REDACTED}'}}"),  # the prefix stays after a quoted name
        ('{"token": []}', '{"token": []}'),  # an empty list after a quoted name holds nothing
        ("password: []", f"password: {REDACTED}"),  # after a bare name the word goes, as on main
        ("DB_PASSWORD=(Ab)c9dE" + PASSWORD, f"DB_PASSWORD={REDACTED}"),  # a word that only starts with a bracket
        ("connect(password=('bob', '" + PASSWORD + "'))", f"connect(password={REDACTED}"),
    ],
)
def test_redact_secrets_list_and_literal_forms(text: str, redacted: str) -> None:
    assert redact_secrets(text) == redacted


@pytest.mark.parametrize(
    ("line", "redacted"),
    [
        ('{"cmd": "DB_PASSWORD=[x] ./run.sh"}', f'{{"cmd": "DB_PASSWORD={REDACTED} ./run.sh"}}'),
        ('{"env": "API_KEY=[a, b] rest", "rc": 0}', f'{{"env": "API_KEY={REDACTED} rest", "rc": 0}}'),
        ('{"cmd": "DB_PASSWORD=();s$+k ./run.sh"}', f'{{"cmd": "DB_PASSWORD={REDACTED};s$+k ./run.sh"}}'),
    ],
)
def test_an_assignment_inside_a_json_string_keeps_the_json_valid(line: str, redacted: str) -> None:
    """The quote that opens the string an assignment stands in is no quoted name's: the value goes as after a bare
    name, and the line still parses as JSON."""
    import json

    for name, function in ALL_FOUR[:2]:
        out = function(line)
        assert out == redacted, f"{name}: {out!r}"
        json.loads(out)


@pytest.mark.parametrize(
    ("line", "redacted"),
    [
        ('token=>"password": ' + PASSWORD, f'token=>"{REDACTED}"'),
        ('GITHUB_TOKEN="password": ' + PASSWORD, f'GITHUB_TOKEN="{REDACTED}"'),
        ('api_key => "token": ' + PASSWORD, f'api_key => "{REDACTED}"'),
        ("secret='token': " + PASSWORD, f"secret='{REDACTED}'"),  # in single quotes
        ('password="token":' + PASSWORD, f'password="{REDACTED}"'),  # no space after the separator
        ('token=>"password": [a, ' + PASSWORD + "]", f'token=>"{REDACTED}"'),  # a list after it
        ('token=>"password": [a, ' + PASSWORD + "]]] x", f'token=>"{REDACTED}" x'),  # closers after the list
        ('password="token":"abc ' + PASSWORD + ' x"', f'password="{REDACTED}"'),  # a quoted string after it
        ('"api_key" => "DB_PASSWORD":(`)' + PASSWORD + ", x", f'"api_key" => "{REDACTED}", x'),  # a word, no tuple
        ('token=>"a_token": "password": ' + PASSWORD, f'token=>"{REDACTED}"'),  # one name after another
        ('{"password": "token"}', f'{{"password": "{REDACTED}"}}'),  # a value that only reads as a name
    ],
)
def test_a_quoted_secret_name_goes_with_its_own_value_as_the_value_before_it(line: str, redacted: str) -> None:
    """A quoted secret name with its own separator after it is taken with its own value, as the value of the name
    before it, so both go."""
    for name, function in ALL_FOUR[:2]:
        assert function(line) == redacted, f"{name}: {function(line)!r}"


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("{'password': ['bob', '" + PASSWORD + "']}", f"{{'password': ['{REDACTED}']}}"),
        ('{"password": ["bob", "' + PASSWORD + '"]}', f'{{"password": ["{REDACTED}"]}}'),
        ("{'password': ('bob', '" + PASSWORD + "')}", f"{{'password': ('{REDACTED}')}}"),
    ],
)
def test_a_list_after_a_quoted_name_keeps_the_brackets_that_close_around_it(text: str, redacted: str) -> None:
    assert redact_secrets(text) == redacted


def test_redact_secrets_takes_known_values_longest_first_in_any_order_given() -> None:
    assert redact_secrets("x abcdefgh12345678 y", ["abcdefgh", "abcdefgh12345678"]) == f"x {REDACTED} y"


def test_overlapping_known_values_of_one_length_go_in_one_order_under_any_hash_seed() -> None:
    """Two known values of one length that overlap: which goes first decides what stays, so the order is the values'
    own, not a set's, which changes with PYTHONHASHSEED."""
    import os
    import subprocess
    import sys

    script = (
        "from embry0.safety.redaction import redact_secrets\n"
        "from embry0.workflows.verification.scrub import scrub_output\n"
        "known = ['abcdefgh12', 'cdefgh12XY']\n"
        "print(redact_secrets('x abcdefgh12XY y', known), scrub_output('x abcdefgh12XY y', known), sep='|')\n"
    )
    outputs = {
        subprocess.run(
            [sys.executable, "-c", script],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for seed in range(8)
    }
    assert outputs == {f"x {REDACTED}XY y|x {REDACTED}XY y"}


#: A value that starts like a list or a string literal, before a second assignment on the line: each value goes.
_STARTS_LIKE_A_LITERAL = [
    (f"credentials=R'x9 \\ -e DB_PASSWORD=' {PASSWORD}'", f"credentials={REDACTED}'x9 \\ -e DB_PASSWORD='{REDACTED}'"),
    (f"token=b'ab DB_PASSWORD=' {PASSWORD}'", f"token={REDACTED}'ab DB_PASSWORD='{REDACTED}'"),
    (f"token=rb'ab PASSWORD=' {PASSWORD}'", f"token={REDACTED}'ab PASSWORD='{REDACTED}'"),
    (f'api_key=u"ab PASSWORD=" {PASSWORD}"', f'api_key={REDACTED}"ab PASSWORD="{REDACTED}"'),
    (f"credentials=[a'b DB_PASSWORD=' x] {PASSWORD}'", f"credentials={REDACTED}'b DB_PASSWORD='{REDACTED}'"),
]


@pytest.mark.parametrize(("name", "function"), ALL_FOUR[:2], ids=[name for name, _ in ALL_FOUR[:2]])
@pytest.mark.parametrize(
    ("line", "redacted"), _STARTS_LIKE_A_LITERAL, ids=[f"{i}" for i in range(len(_STARTS_LIKE_A_LITERAL))]
)
def test_a_listed_or_literal_value_s_quoted_part_stops_at_the_next_secret_name(
    line: str, redacted: str, name: str, function: Redactor
) -> None:
    assert function(line) == redacted, f"{name}: {function(line)!r}"


#: A word value before an escaped line break or tab where a secret name and its separator start: each value goes.
_ESCAPED_BREAKS = [
    (f'{{"msg": "token => abc\\npassword: {PASSWORD}"}}', f'{{"msg": "token => {REDACTED}\\npassword: {REDACTED}"}}'),
    (f"token: abc\\npassword: {PASSWORD}", f"token: {REDACTED}\\npassword: {REDACTED}"),
    (f"token => abc\\r\\nDB_PASSWORD = {PASSWORD}", f"token => {REDACTED}\\nDB_PASSWORD = {REDACTED}"),
    (f"token => abc\\tapi_key: {PASSWORD}", f"token => {REDACTED}\\tapi_key: {REDACTED}"),
    (f"token: abc\\rsecret: {PASSWORD}", f"token: {REDACTED}\\rsecret: {REDACTED}"),
    (f'token => abc\\npassword": {PASSWORD}', f'token => {REDACTED}\\npassword": {REDACTED}'),
    (f'token=>"password": abc\\napi_key: {PASSWORD}', f'token=>"{REDACTED}"\\napi_key: {REDACTED}'),
    (f'token: abc\\npassword="{PASSWORD}"', f'token: {REDACTED}\\npassword="{REDACTED}"'),
    (f"token: abc\\npassword => {PASSWORD}", f"token: {REDACTED}\\npassword => {REDACTED}"),
]


@pytest.mark.parametrize(("name", "function"), ALL_FOUR[:2], ids=[name for name, _ in ALL_FOUR[:2]])
@pytest.mark.parametrize(("line", "redacted"), _ESCAPED_BREAKS, ids=[f"{i}" for i in range(len(_ESCAPED_BREAKS))])
def test_a_word_value_stops_at_an_escaped_line_break_before_a_secret_name(
    line: str, redacted: str, name: str, function: Redactor
) -> None:
    assert function(line) == redacted, f"{name}: {function(line)!r}"


#: A word value holding a backslash where no escaped line break starts an assignment with a value after its separator:
#: it goes whole, up to the space, the quote or the separator that ends it.
_WHOLE_WORDS = [
    ('password=x9\\pwd:""', f'password={REDACTED}""'),
    ("password=ab\\ntoken9 x", f"password={REDACTED} x"),
    ("password=ab\\ntoken=x9", f"password={REDACTED}"),
    ("token: abc\\npassword:", f"token: {REDACTED}"),
    ("token: abc\\npassword: ;", f"token: {REDACTED} ;"),
]


@pytest.mark.parametrize(("name", "function"), ALL_FOUR[:2], ids=[name for name, _ in ALL_FOUR[:2]])
@pytest.mark.parametrize(("line", "redacted"), _WHOLE_WORDS, ids=[f"{i}" for i in range(len(_WHOLE_WORDS))])
def test_a_word_value_goes_whole_past_a_backslash_that_starts_no_assignment_with_a_value(
    line: str, redacted: str, name: str, function: Redactor
) -> None:
    assert function(line) == redacted, f"{name}: {function(line)!r}"


#: A word value holding an escape, a secret name and its separator, then a space and the next assignment: the next
#: assignment's value goes.
_NEXT_ASSIGNMENTS = [
    (f"secret => C:\\network\\token.txt:  token: {PASSWORD}", f"secret => {REDACTED}  token: {REDACTED}"),
    (f"password=C:\\keys\\token.json: api_key: {PASSWORD}", f"password={REDACTED} api_key: {REDACTED}"),
    (f"token: abc\\npassword: api_key: {PASSWORD}", f"token: {REDACTED} api_key: {REDACTED}"),
    (f'token: abc\\npassword: "api_key": {PASSWORD}', f'token: {REDACTED} "api_key": {REDACTED}'),
]


@pytest.mark.parametrize(("name", "function"), ALL_FOUR[:2], ids=[name for name, _ in ALL_FOUR[:2]])
@pytest.mark.parametrize(("line", "redacted"), _NEXT_ASSIGNMENTS, ids=[f"{i}" for i in range(len(_NEXT_ASSIGNMENTS))])
def test_the_next_assignment_s_value_goes_after_a_word_holding_a_name_and_its_separator(
    line: str, redacted: str, name: str, function: Redactor
) -> None:
    assert function(line) == redacted, f"{name}: {function(line)!r}"
