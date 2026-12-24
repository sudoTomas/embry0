"""Secrets must not ride a test command's output into the database (#341 review).

The sandbox environment holds XAI_API_KEY, the Claude OAuth token and the
proxy bearer. A target command that echoes its environment — `env`, `set -x`,
a framework that dumps config on failure — would otherwise put them in
job_verifications.report and in a deliverable the API serves.
"""

from __future__ import annotations

import json

import pytest

from embry0.workflows.verification.scrub import REDACTED, scrub_output
from tests.fixtures.cpu_cost import cost, same


@pytest.mark.parametrize(
    "line",
    [
        "XAI_API_KEY=xai-abcdef0123456789abcdef0123456789",
        "ANTHROPIC_API_KEY=sk-ant-api03-AAAABBBBCCCCDDDD",
        "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-ZZZZYYYYXXXX",
        "GITHUB_TOKEN=ghp_0123456789abcdefghijklmnopqrstuvwxyz",
        "PROXY_ADMIN_TOKEN=Hs8_v-QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ",
        '  declare -x GITLAB_TOKEN="glpat-AAAAAAAAAAAAAAAAAAAA"',
        "POSTGRES_PASSWORD: hunter2hunter2hunter2",
        "Authorization: Bearer sk-ant-oat01-ZZZZYYYYXXXX",
        "embry0_secret_key=abcdef0123456789",
    ],
)
def test_a_secret_never_survives(line: str) -> None:
    scrubbed = scrub_output(line)
    assert REDACTED in scrubbed
    for secret in ("xai-abcdef", "sk-ant", "ghp_0123", "glpat-", "hunter2", "Hs8_v-", "abcdef0123456789"):
        assert secret not in scrubbed


def test_a_bare_token_shaped_string_is_caught_even_without_a_key_name() -> None:
    assert "xai-abcdef0123456789abcdef0123456789" not in scrub_output(
        "connecting with xai-abcdef0123456789abcdef0123456789"
    )


@pytest.mark.parametrize(
    "line",
    [
        "FAILED tests/test_a.py::test_key - AssertionError: expected 3",
        "[ERROR]   LeadIdleTimerServiceImplTest.returnsToPool:42 expected: <1> but was: <2>",
        "==== 1 failed, 40 passed in 3.21s ====",
        "PATH=/usr/local/bin:/usr/bin",
        "NODE_ENV=test",
        "api_key_missing: the fixture did not set one",
        "Tests run: 212, Failures: 1, Errors: 1, Skipped: 0",
    ],
)
def test_ordinary_output_is_untouched(line: str) -> None:
    assert scrub_output(line) == line


def test_the_shape_of_the_output_is_preserved() -> None:
    text = "line one\nSECRET_TOKEN=abcdefghijklmnop\nline three"
    scrubbed = scrub_output(text)
    assert scrubbed.splitlines()[0] == "line one"
    assert scrubbed.splitlines()[2] == "line three"
    assert "abcdefghijklmnop" not in scrubbed


def test_empty_input_is_handled() -> None:
    assert scrub_output("") == ""


def test_known_values_are_redacted_verbatim_longest_first() -> None:
    """Spec 2026-09-29 §5: a registry secret has no known shape, so it is removed by value."""
    text = "echo s3cr3t-nonstandard-value-long and s3cr3t-nonstandard-value"
    scrubbed = scrub_output(text, known_values=["s3cr3t-nonstandard-value", "s3cr3t-nonstandard-value-long"])
    assert "s3cr3t" not in scrubbed, scrubbed
    assert scrubbed == f"echo {REDACTED} and {REDACTED}"


# ---- #57: one set of token rules ----------------------------------------------------------------------------

_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # fake


@pytest.mark.parametrize(
    "line",
    [
        f"AssertionError: expected token{_GH}",  # glued to the word before it
        f"assert 'x' == '令牌{_GH}'",  # glued to a word of another script
        f"lin_api_{'k' * 40} rejected",  # a token shape this scrubber did not know
        f"{'1234567890'}:{'A' * 35} sent",  # a Telegram bot token
    ],
)
def test_a_token_shape_the_redactor_knows_is_caught(line: str) -> None:
    scrubbed = scrub_output(line)
    assert (
        REDACTED in scrubbed
        and "A1b2C3d4" not in scrubbed
        and "kkkkkkkk" not in scrubbed
        and "AAAAAAAA" not in scrubbed
    )


def test_a_private_key_block_is_redacted_line_by_line() -> None:
    begin, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
    text = "before\n" + begin + "\nMIIEowIBAAKCAQEA\nqKmtNdVq7xYz\n" + end + "\nafter"
    scrubbed = scrub_output(text)
    assert scrubbed.splitlines() == ["before", REDACTED, REDACTED, REDACTED, REDACTED, "after"], scrubbed


def test_an_opaque_bearer_token_is_redacted() -> None:
    """The scrubber's own bearer rule: a token of no known shape after "Bearer"."""
    scrubbed = scrub_output("sent Bearer Zq8opaqueValueWithNoShape0123 to the API")
    assert "Zq8opaque" not in scrubbed and REDACTED in scrubbed


def test_a_private_key_block_with_lone_cr_line_ends_keeps_its_lines() -> None:
    begin, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
    text = "before\r" + begin + "\rMIIEowIBAAKCAQEA\r" + end + "\rafter"
    scrubbed = scrub_output(text)
    assert scrubbed.splitlines() == ["before", REDACTED, REDACTED, REDACTED, "after"], scrubbed


@pytest.mark.parametrize(
    "text",
    ["a" * 200_000, "a1" * 100_000, "9" * 100_000 + "a" * 100_000, ("x" * 50 + " ") * 4_000],
    ids=["one-word", "letters-and-digits", "digits-then-letters", "many-words"],
)
def test_a_long_word_is_scrubbed_in_linear_time(text: str) -> None:
    """A name was tried from every character of a word, and ran to the word's end from each: a 40,000-character
    word took about 10 s. It is tried where a word starts now."""
    assert scrub_output(text) == text
    measured = cost(same(lambda: scrub_output(text)), [text])
    assert measured < SCRUB_COST, f"scrubbing cost {measured:.0f} passes of re over the text, at most {SCRUB_COST:.0f}"


#: How many passes of re over a text scrubbing it may cost, on this thread's CPU clock (tests/fixtures/cpu_cost.py),
#: not the wall clock, which times the host: the texts above measure at most about 6; a name tried from every
#: character of a word, running to the word's end from each, about 1,400 on 16,000 characters, growing with the word
#: (:func:`test_the_scrub_bound_tells_a_name_tried_from_every_character`).
SCRUB_COST = 100.0


def test_the_scrub_bound_tells_a_name_tried_from_every_character() -> None:
    import re

    name = re.compile(r"[A-Za-z0-9_]*(?:SECRET|TOKEN)\b")
    text = "a" * 16_000
    measured = cost(same(lambda: name.sub("[REDACTED]", text)), [text], runs=1)
    assert measured > SCRUB_COST, (
        f"a name tried from every character cost {measured:.0f} passes of re, within the bound"
    )


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ("9API_KEY=hunter2 next", f"9API_KEY={REDACTED} next"),  # a word that starts with digits: kept
        ("export2 GITHUB_TOKEN='abc def'", f"export2 GITHUB_TOKEN='{REDACTED}'"),
        ("xAPI_KEY=hunter2", f"xAPI_KEY={REDACTED}"),
        ("path=/usr/bin api_key: s3cr3t", f"path=/usr/bin api_key: {REDACTED}"),
    ],
)
def test_an_assignment_is_found_where_its_word_starts(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed


#: A value written in, assembled so a secret scanner reading this file sees no assignment of one.
_VALUE = "hun" + "ter2" + "Zq8Vw2xK"


@pytest.mark.parametrize(
    "line",
    [
        f"password => {_VALUE}",
        f":password => '{_VALUE}'",
        f'"password" => "{_VALUE}"',
        f"  db_password  =>  {_VALUE}",
    ],
)
def test_a_value_after_an_arrow_is_redacted(line: str) -> None:
    """Ruby's and PHP's "=>": read as "=", the scrubber redacted the ">" and kept the value after it (#826)."""
    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed and REDACTED in scrubbed, scrubbed


@pytest.mark.parametrize(
    "line",
    [
        f'{{"password": "{_VALUE}"}}',
        f'{{"api_key": "{_VALUE}", "model": "m"}}',
        f'{{"db_password":"{_VALUE}"}}',
        f"{{'password': '{_VALUE}'}}",
    ],
)
def test_a_value_after_a_quoted_secret_name_is_redacted(line: str) -> None:
    """The closing quote between a name and its ":" stopped the assignment rule, so JSON kept every value (#826)."""
    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed and REDACTED in scrubbed, scrubbed


def test_redacted_json_still_reads_as_json() -> None:
    import json

    scrubbed = scrub_output(f'{{"password": "{_VALUE}", "user": "bob"}}')
    assert json.loads(scrubbed) == {"password": REDACTED, "user": "bob"}, scrubbed


@pytest.mark.parametrize(
    "line",
    [
        '{"user": "bob", "tokens_used": 12, "keyboard": "us"}',
        "'model' => 'sonnet'",
        'assert result == {"status": "ok"}',
        "x => x + 1",
    ],
)
def test_a_quoted_or_arrowed_name_that_is_no_secret_is_kept(line: str) -> None:
    assert scrub_output(line) == line


# ---- a name that is no secret takes no text (#826, review round three) ------------------------------------------

#: Lines whose value holds a secret assignment behind a name that is no secret: a JSON message, a dict's stdout, a hash's
#: command. The name before it ("msg", "stdout", "cmd") must take nothing, or the assignment inside is never read.
_INSIDE = [
    '{"level": "info", "msg": "login user=bob password=' + _VALUE + '"}',
    '{"level":"info","msg":"login password=' + _VALUE + ' ok"}',
    '{"cmd": "DB_PASSWORD=' + _VALUE + ' ./run.sh"}',
    '{"args": "--api-key=' + _VALUE + ' --verbose"}',
    '{"msg": "token: ' + _VALUE + '"}',
    '{"error": "auth failed for secret=' + _VALUE + '"}',
    '  "command": "export API_TOKEN=' + _VALUE + '",',
    "{'stdout': 'GITHUB_TOKEN=" + _VALUE + "\\n', 'rc': 0}",
    "{'cmd' => 'export PASSWORD=" + _VALUE + "'}",
    ":cmd => DB_PASSWORD=" + _VALUE,
    "E   AssertionError: assert {'env': 'API_KEY=" + _VALUE + "'} == {}",
    'Received: {"stdout": "SECRET=' + _VALUE + '"}',
    '{"note": "password=' + _VALUE + '"}',
    '{"url": "/login?password=' + _VALUE + '&u=bob"}',
]


@pytest.mark.parametrize("line", _INSIDE, ids=[f"{i}" for i in range(len(_INSIDE))])
def test_a_secret_inside_the_value_of_a_name_that_is_no_secret_is_redacted(line: str) -> None:
    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed and REDACTED in scrubbed, scrubbed


#: Compact JSON, as JSON.stringify and pino write it: a name that is no secret, with an unquoted value, before the secret.
_COMPACT = [
    '{"level":30,"time":1702742400000,"msg":"login","password":"' + _VALUE + '"}',
    '{"count":5,"password":"' + _VALUE + '"}',
    '{"ok":true,"api_key":"' + _VALUE + '"}',
    '{"x":null,"db_password":"' + _VALUE + '"}',
    '{"user":{"name":"bob","password":"' + _VALUE + '"}}',
    '{"ids":[1,2],"token":"' + _VALUE + '"}',
]


@pytest.mark.parametrize("line", _COMPACT, ids=[f"{i}" for i in range(len(_COMPACT))])
def test_compact_json_is_redacted_and_still_parses(line: str) -> None:
    import json

    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed and REDACTED in scrubbed, scrubbed
    parsed, original = json.loads(scrubbed), json.loads(line)
    assert set(parsed) == set(original), scrubbed


#: (line, what must not stay, the object the scrubbed line must parse to)
_STILL_JSON = [
    # A quote escaped inside the value: the value runs to the quote that ends it.
    ('{"password": "ab\\"' + _VALUE + '", "user": "bob"}', _VALUE, {"password": REDACTED, "user": "bob"}),
    ('{"password": "' + _VALUE + '\\\\", "user": "bob"}', _VALUE, {"password": REDACTED, "user": "bob"}),
    # A number, a boolean and null after a secret name become the marker as a string, and a list its contents; an
    # object is left whole, and a secret name inside it is read on its own.
    ('{"password": 123456, "user": "bob"}', "123456", {"password": REDACTED, "user": "bob"}),
    ('{"auth": true, "user": "bob"}', None, {"auth": REDACTED, "user": "bob"}),
    ('{"next_token": null, "items": []}', None, {"next_token": REDACTED, "items": []}),
    (
        '{"auth": {"user": "bob", "password": "' + _VALUE + '"}}',
        _VALUE,
        {"auth": {"user": "bob", "password": REDACTED}},
    ),
    ('{"key": ["a", "b"], "n": 1}', None, {"key": [REDACTED], "n": 1}),
    ('{"api_key":[true,5],"n":1}', None, {"api_key": [REDACTED], "n": 1}),  # no string to take a quote from
    ('{"api_key": "' + _VALUE + '", "n": [1, {"m": 2}]}', _VALUE, {"api_key": REDACTED, "n": [1, {"m": 2}]}),
]


@pytest.mark.parametrize(("line", "secret", "parsed"), _STILL_JSON, ids=[f"{i}" for i in range(len(_STILL_JSON))])
def test_redacted_json_parses_whatever_the_value(line: str, secret: str | None, parsed: object) -> None:
    import json

    scrubbed = scrub_output(line)
    assert secret is None or secret not in scrubbed, scrubbed
    assert json.loads(scrubbed) == parsed, scrubbed


def test_json_escaped_inside_a_string_is_redacted_inside_it() -> None:
    """A JSON log of a JSON body: the body's quotes are escaped, and its secret name is read through them."""
    import json

    line = json.dumps({"body": json.dumps({"password": _VALUE, "user": "bob"})})
    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed, scrubbed
    assert json.loads(json.loads(scrubbed)["body"]) == {"password": REDACTED, "user": "bob"}, scrubbed


@pytest.mark.parametrize(
    "line",
    [
        '{"passwordless": true, "n": 1}',
        '{"token_count": 5, "n": 1}',
        '{"secret_santa": "bob"}',
        '{"tokenizer": "bpe"}',
        '{"max_tokens": 1024}',
        '{"keyboard": "us"}',
        '{"authority": "x"}',
        '{"keys": ["a"]}',
        '{"api_key_missing": true}',
        '{"password_hint": "pet"}',
        '{"tokens_used": 12}',
        "{'passwordless': True}",
        "assert cfg['password'] == 'x'",
        '<input type="password" name="pw">',
    ],
)
def test_a_name_that_only_holds_a_secret_word_is_kept(line: str) -> None:
    assert scrub_output(line) == line


#: Lines built to make the assignment rule backtrack, about 40,000 characters each.
_ASSIGNMENT_HOSTILE = {
    "name, quote, spaces": 'a"' + " " * 40_000,
    "repeat name-quote": 'a"' * 20_000,
    "repeat quote-colon": '":' * 20_000,
    "unclosed value": 'password": "' + "x" * 40_000,
    "unclosed escaped value": 'password": "' + "\\a" * 20_000,
    "repeat password quote colon": 'password":"x' * 3_300,
    "repeat unclosed single quote": "password': 'x " * 2_800,
    "underscores before a word": "a_" * 20_000 + "=x",
    "secret words without a separator": "password_" * 4_400,
    "owner suffix runs": "TOKEN" + "__a" * 13_000 + "=x",
    # A secret word, then an owner suffix that runs to the word's end, at every place the name could end.
    "key__ repeated": "key__" * 16_000,
    "a_key__ repeated": "a_key__" * 11_500,
    "token__ then a separator": "token__" * 11_500 + ": ",
    # A backslash-quote outside a string, after a secret name and "[": read as a string's start, it never closed.
    "list of backslash-quotes": 'password=[\\" ' * 6_000,
    # A Docker json-file line of a JSON app log whose rows hold "key" lists.
    "docker log of key lists": json.dumps(
        {"log": json.dumps({"rows": [{"id": 1, "key": ["user", "42"], "ok": True}] * 1_200}) + "\n", "stream": "x"}
    ),
    "compact json": '{"level":30,"time":1702742400000,"msg":"x"}' * 900,
    "escaped quotes": '\\"password\\": \\"' * 2_500,
}


@pytest.mark.memory_capped
@pytest.mark.parametrize("name", sorted(_ASSIGNMENT_HOSTILE))
def test_the_assignment_rule_stays_linear(name: str) -> None:
    text = _ASSIGNMENT_HOSTILE[name]
    measured = cost(same(lambda: scrub_output(text)), [text])
    assert measured < SCRUB_COST, f"scrubbing cost {measured:.0f} passes of re over {name!r}, at most {SCRUB_COST:.0f}"


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        (f"GITHUB_TOKEN__ACME={_VALUE}", f"GITHUB_TOKEN__ACME={REDACTED}"),  # an owner suffix after the secret word
        (f"export API_KEY__TEAM_B='{_VALUE}'", f"export API_KEY__TEAM_B='{REDACTED}'"),
        (f"GITHUB_TOKEN_OWNER={_VALUE}", f"GITHUB_TOKEN_OWNER={_VALUE}"),  # one underscore: the last word is "owner"
    ],
)
def test_a_secret_name_may_carry_an_owner_suffix(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed


# ---- a list, a tuple or bytes under a secret name (#826, review round four) --------------------------------------

#: A secret name whose value is a sequence or a bytes literal: its contents go, never only its first character.
_SEQUENCES = [
    "<QueryDict: {'username': ['bob'], 'password': ['" + _VALUE + "']}>",  # Django
    "{'user': ['bob'], 'password': ['" + _VALUE + "']}",  # urllib.parse.parse_qs
    "{'url': 'https://example.com', 'auth': ('bob', '" + _VALUE + "')}",  # requests' auth tuple
    "call('https://example.com', auth=('bob', '" + _VALUE + "'))",  # a mock's call
    "{'password': b'" + _VALUE + "'}",  # bytes
    '{"token": ["' + _VALUE + '", "x"]}',
]


@pytest.mark.parametrize("line", _SEQUENCES, ids=[f"{i}" for i in range(len(_SEQUENCES))])
def test_a_sequence_or_bytes_under_a_secret_name_is_redacted_whole(line: str) -> None:
    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed and REDACTED in scrubbed, scrubbed


def test_a_json_list_under_a_secret_name_still_parses() -> None:
    import json

    scrubbed = scrub_output('{"token": ["' + _VALUE + '", "x"], "n": 1}')
    assert json.loads(scrubbed) == {"token": [REDACTED], "n": 1}, scrubbed


#: JSON escaped inside a string whose secret holds a character JSON escapes: a Docker json-file log of a JSON app log.
_NESTED_ESCAPES = {
    "non-ascii": _VALUE + "é",
    "backslash": _VALUE + "\\x",
    "quote": _VALUE[:5] + '"' + _VALUE[5:],
    "newline": _VALUE + "\n",
}


@pytest.mark.parametrize("name", sorted(_NESTED_ESCAPES))
def test_json_escaped_inside_a_string_is_redacted_whatever_its_value_holds(name: str) -> None:
    import json

    inner = json.dumps({"level": "info", "password": _NESTED_ESCAPES[name]})
    line = json.dumps({"log": inner + "\n", "stream": "stdout"})
    scrubbed = scrub_output(line)
    assert _VALUE[5:] not in scrubbed, scrubbed
    assert json.loads(json.loads(scrubbed)["log"]) == {"level": "info", "password": REDACTED}, scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ('{"password": "x1", "user": "bob"}', f'{{"password": "{REDACTED}", "user": "bob"}}'),
        ("password = x1", f"password = {REDACTED}"),
        ("'password' => 'x1'", f"'password' => '{REDACTED}'"),
        ("api_key: x1", f"api_key: {REDACTED}"),
    ],
)
def test_the_spacing_around_a_separator_is_kept(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    "line",
    ['password="" next', "token='' next", "{'password': []}", json.dumps({"log": json.dumps({"password": ""})})],
)
def test_a_value_of_quotes_alone_is_kept(line: str) -> None:
    """Nothing to hide, and a marker there would read as if a secret had been removed. After a quoted name an empty
    string whose quotes are escaped, as in JSON inside a string, is empty too."""
    assert scrub_output(line) == line


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ("password=\\ next", f"password={REDACTED} next"),
        ('KEY=\\\\" next', f"KEY={REDACTED} next"),
        ('password=\\"\\" next', f"password={REDACTED} next"),  # after a bare name, escaped quotes too
        (json.dumps({"cmd": "token= '\\\\ cd"}), json.dumps({"cmd": f"token= '{REDACTED}' cd"})),
    ],
)
def test_a_value_of_backslashes_and_quotes_is_a_value(line: str, scrubbed: str) -> None:
    """A backslash is a character of a value, which main took: a value of backslashes and quotes is redacted."""
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    "line",
    [
        "{'password': ab'" + _VALUE + "'}",  # a word that runs into a quote
        "{'password': x\"" + _VALUE + '"}',
        "{'auth': [{'u': 'bob', 'p': '" + _VALUE + "'}]}",  # a list holding an object
        "{'token': (('a', '" + _VALUE + "'),)}",  # a tuple holding a tuple
        "{'token': ((1, " + _VALUE + "),)}",
        "connect(password=b'x " + _VALUE + "')",  # bytes after a bare name, with a space in it
    ],
)
def test_a_value_matched_in_part_is_never_shown_as_redacted(line: str) -> None:
    """A marker with the secret still after it would read as if the secret had gone. Such a value is taken whole or
    left as it is."""
    scrubbed = scrub_output(line)
    assert not (REDACTED in scrubbed and _VALUE in scrubbed), scrubbed


# ---- round six: bracket-led values, "=>" with no space, the pins the review asked for ----------------------------

#: Passwords that start with a bracket or a quote prefix, as an env line holds them: the whole word goes, as on main.
_BRACKET_LED = [
    "[Ab3]" + _VALUE,
    "(Ab)c9dE" + _VALUE,
    "b'x'" + _VALUE,
    "[abcdef" + _VALUE,
    "(];#$oB" + _VALUE,
    "[3l:;aU]}gjD2" + _VALUE,
]


@pytest.mark.parametrize("password", _BRACKET_LED, ids=[f"{i}" for i in range(len(_BRACKET_LED))])
@pytest.mark.parametrize("form", ["PASSWORD={}", "DB_PASSWORD={}", "password: {}"])
def test_a_password_that_starts_with_a_bracket_goes_whole(password: str, form: str) -> None:
    scrubbed = scrub_output(form.format(password))
    assert _VALUE[3:] not in scrubbed and REDACTED in scrubbed, scrubbed


@pytest.mark.parametrize("value", [">$5zm7mB>-J;j@mIxN}#NSzg[8" + _VALUE, ">abc,defghij" + _VALUE])
def test_an_arrow_with_no_space_after_a_bare_name_is_an_equals_sign(value: str) -> None:
    """KEY=>x in an env line is KEY = ">x": read as an arrow, the value stopped at its first bracket or comma."""
    scrubbed = scrub_output(f"DB_PASSWORD={value}")
    assert scrubbed == f"DB_PASSWORD={REDACTED}", scrubbed


def test_a_scalar_after_an_escaped_name_keeps_the_escaped_quotes() -> None:
    """A number, true or null after a name inside JSON escaped in a string takes the name's escaped quotes."""
    scrubbed = scrub_output(json.dumps({"body": json.dumps({"auth": True, "n": 1})}))
    assert json.loads(json.loads(scrubbed)["body"]) == {"auth": REDACTED, "n": 1}, scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ("{'password': b'" + _VALUE + "'}", f"{{'password': b'{REDACTED}'}}"),  # the prefix stays
        ("password=['a', '" + _VALUE + "']", f"password=['{REDACTED}']"),  # a bare name's list: its strings' quote
        ("password=[1, 2]", f"password=[{REDACTED}]"),  # a list with no string: no quote
        ("password=[\\\\ ]", f"password=[{REDACTED}]"),  # a list of a backslash pair holds a value
        ("<Config password=['a', '" + _VALUE + "']>", f"<Config password={REDACTED}"),  # closers go with the list
        ("PASSWORD=[ab]]]]]]", f"PASSWORD={REDACTED}"),  # however many
        ("PASSWORD=[abc],,,,,,", f"PASSWORD={REDACTED}"),
        (f"PASSWORD=[ab {_VALUE}],,, next", f"PASSWORD={REDACTED} next"),  # separators after a list with a space
        ("PASSWORD=(abc)>>>>>> next", f"PASSWORD={REDACTED} next"),
        ("PASSWORD=[abcdef" + _VALUE, f"PASSWORD={REDACTED}"),  # a word that only starts with a bracket: no list
        ("{'password': ab'" + _VALUE + "'}", f"{{'password': '{REDACTED}'}}"),  # a word that runs into a quote
    ],
)
def test_the_scrubber_s_list_and_literal_forms(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed


# ---- round seven: a quoted value the word goes on past, known values over the whole text -------------------------

ESC = "\x1b"
#: A password that starts with a quote and goes on past the quote that closes it.
_QUOTE_LED = '"|ON:tb":X.g4' + "hkpeHe-[S%ccwn"


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        (f"DB_PASSWORD={_QUOTE_LED} next", f'DB_PASSWORD="{REDACTED}" next'),
        (f'PASSWORD="ab cd";{_VALUE} next', f'PASSWORD="{REDACTED}" next'),  # a space inside the quotes
        (f'connect(password="{_VALUE}", user="bob")', f'connect(password="{REDACTED}", user="bob")'),  # the word ends
        # an assignment glued after the quoted value stays, for its own value after a space
        (f'export PASSWORD="ab";TOKEN= {_VALUE}', f'export PASSWORD="{REDACTED}";TOKEN= {REDACTED}'),
        (f'f(password="ab",token= "{_VALUE}")', f'f(password="{REDACTED}",token= "{REDACTED}")'),
        (f'DB_PASSWORD="ab","token": {_VALUE}', f'DB_PASSWORD="{REDACTED}","token": "{REDACTED}"'),  # a quoted name
        # however many closing brackets follow the quoted value, they stay
        (f'PASSWORD="{_VALUE}"' + ")" * 20 + " next", f'PASSWORD="{REDACTED}"' + ")" * 20 + " next"),
    ],
)
def test_a_quoted_value_the_word_goes_on_past_goes_with_its_word(line: str, scrubbed: str) -> None:
    """After a bare name, a quoted value counts where its word ends; where the word goes on past its quote, the rest of
    the word goes too, up to an assignment in it: a password may start with a quote."""
    assert scrub_output(line) == scrubbed


#: A quoted secret name glued after a quoted value by a byte that ends no JSON string: the quoted value stops at the
#: name, so the name's own value goes too.
_GLUED_QUOTED_NAMES = [
    f'DB_PASSWORD="ab";"token": {_VALUE}',
    f'PASSWORD="ab"|"token": {_VALUE}',
    f"DB_PASSWORD='ab';'token' => {_VALUE}",
    f'f(password="ab";"api_key": "{_VALUE}")',
]


@pytest.mark.parametrize("line", _GLUED_QUOTED_NAMES, ids=[f"{i}" for i in range(len(_GLUED_QUOTED_NAMES))])
def test_a_quoted_name_glued_after_a_quoted_value_keeps_its_own_value_redacted(line: str) -> None:
    scrubbed = scrub_output(line)
    assert _VALUE not in scrubbed, scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ('"password": auth=(x9}' + _VALUE, f'"password": auth={REDACTED}'),
        ('{"token": api_key=[a}' + _VALUE + "}", f'{{"token": api_key={REDACTED}'),
        ('{"password": 0_password=[x,' + _VALUE + "]}", f'{{"password": 0_password={REDACTED}'),
        ('"password": x(api_key=[a}' + _VALUE, f'"password": "{REDACTED}"api_key={REDACTED}'),  # inside it
        ('{"token": true, "n": 1}', f'{{"token": "{REDACTED}", "n": 1}}'),  # a scalar holding none
    ],
)
def test_a_scalar_ends_where_an_assignment_in_it_starts(line: str, scrubbed: str) -> None:
    """After a quoted name, a scalar stops where an assignment starts in it and never starts at one, so the assignment
    is read with all of its own value: taken into the scalar, which stopped at a closing bracket, its value's rest
    stayed."""
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ('"token": "password": ' + _VALUE, f'"token": "password": "{REDACTED}"'),  # the next name, not a value
        ('"password": "auth=(b"' + _VALUE + ",yy", f'"password": "{REDACTED}"'),
        ('"password": "ab"' + _VALUE + " next", f'"password": "{REDACTED}" next'),
        ('{"password": "x", "n": 1}', f'{{"password": "{REDACTED}", "n": 1}}'),
    ],
)
def test_a_quoted_value_after_a_quoted_name_goes_with_the_rest_of_its_word(line: str, scrubbed: str) -> None:
    """A quoted value after a quoted name counts where its word ends. Where the word goes on past the closing quote,
    the rest goes with it, as after a bare name; and a quoted secret name with its separator after it is the next
    name, never a value."""
    assert scrub_output(line) == scrubbed


#: A value whose word runs on, where the check for an assignment in it is made at every character: tried inside a word
#: too, or with the name free to give back its owner suffixes, it read each word to its end from every place in it.
_VALUE_HOSTILE = {
    "quoted value, then a long word": 'PASSWORD="a"' + "x" * 40_000,
    "scalar, then a long word": '"password": a' + "x" * 40_000,
    "quoted value, then a word of owner suffixes": 'PASSWORD="a"(' + "key__" * 8_000,
    "scalar, then a word of owner suffixes": '"password": a(' + "key__" * 8_000,
    # Runs of each kind of character that can end the string a value stands in, then one that cannot: read to the run's
    # end from each place in it, they were quadratic.
    "quoted value, then quotes": 'PASSWORD="a"' + '"' * 40_000 + "x",
    "quoted value, then escaped quotes": 'PASSWORD="a"' + '\\"' * 20_000 + "x",
    "quoted value, then backslashes": 'PASSWORD="a"' + "\\" * 40_000 + '"x',
    "quoted value, then closing brackets": 'PASSWORD="a"' + ")]}>,;" * 7_000 + "x",
    "quoted value, then escaped line breaks": 'PASSWORD="a"' + "\\n" * 20_000 + "x",
    "quoted value, then keys": 'PASSWORD="a"' + (',"' + "k" * 70) * 550 + "x",
}


@pytest.mark.memory_capped
@pytest.mark.parametrize("name", sorted(_VALUE_HOSTILE))
def test_the_check_for_an_assignment_in_a_value_stays_linear(name: str) -> None:
    text = _VALUE_HOSTILE[name]
    measured = cost(same(lambda: scrub_output(text)), [text])
    assert measured < SCRUB_COST, f"scrubbing cost {measured:.0f} passes of re over {name!r}, at most {SCRUB_COST:.0f}"


#: A shell assignment with a quoted value inside a JSON string: the rest of the value's word stops where the string
#: ends, so the line still parses.
_QUOTED_IN_JSON = [
    json.dumps({"cmd": f"export TOKEN='{_VALUE}'"}),
    json.dumps({"cmd": f"DB_PASSWORD='{_VALUE}' ./run.sh"}),
    json.dumps({"level": "info", "msg": f"set API_KEY='{_VALUE}'"}, separators=(",", ":")),
    json.dumps({"log": json.dumps({"cmd": f"export TOKEN='{_VALUE}'"}) + "\n", "stream": "stdout"}),
]


@pytest.mark.parametrize("line", _QUOTED_IN_JSON, ids=[f"{i}" for i in range(len(_QUOTED_IN_JSON))])
def test_a_quoted_value_inside_a_json_string_keeps_the_json_valid(line: str) -> None:
    scrubbed = scrub_output(line)
    json.loads(scrubbed)
    assert _VALUE not in scrubbed and REDACTED in scrubbed, scrubbed


def test_a_quoted_value_in_compact_json_inside_a_json_string_keeps_both_valid() -> None:
    """The next key of compact JSON escaped in a string ends the value too, so the inner JSON still parses."""
    inner = json.dumps({"cmd": f"export TOKEN='{_VALUE}'", "n": 1}, separators=(",", ":"))
    scrubbed = scrub_output(json.dumps({"log": inner + "\n", "stream": "stdout"}))
    assert json.loads(json.loads(scrubbed)["log"]) == {"cmd": f"export TOKEN='{REDACTED}'", "n": 1}, scrubbed


def test_a_quoted_value_three_json_strings_deep_keeps_each_valid() -> None:
    """The quote that ends the innermost string stands after three backslashes there: the value stops before them."""
    inner = json.dumps({"msg": json.dumps({"cmd": f"export TOKEN='{_VALUE}'"})})
    scrubbed = scrub_output(json.dumps({"log": inner + "\n", "stream": "stdout"}))
    message = json.loads(json.loads(scrubbed)["log"])["msg"]
    assert json.loads(message) == {"cmd": f"export TOKEN='{REDACTED}'"}, scrubbed


def test_a_quoted_value_keeps_the_line_break_its_json_string_ends_with() -> None:
    line = json.dumps({"log": f"export TOKEN='{_VALUE}'\n", "stream": "stdout"}, separators=(",", ":"))
    assert json.loads(scrub_output(line)) == {"log": f"export TOKEN='{REDACTED}'\n", "stream": "stdout"}


#: Passwords that start with a quote and hold a closing bracket or a quote, then a word, a quote and a colon: a key of
#: compact JSON stands only after a "," "{" or "[", so each goes whole.
_KEY_SHAPED = ['"ab")k":' + _VALUE, '"ab""k":' + _VALUE, "'ab'')k':" + _VALUE]


@pytest.mark.parametrize("password", _KEY_SHAPED, ids=[f"{i}" for i in range(len(_KEY_SHAPED))])
def test_a_quote_led_password_holding_a_key_shape_goes_whole(password: str) -> None:
    quote = password[0]
    assert scrub_output(f"DB_PASSWORD={password} next") == f"DB_PASSWORD={quote}{REDACTED}{quote} next"


#: A known value across two lines, and one holding a control sequence across two lines.
_ACROSS = "Hq7" + "zT2vK9m\nW4xQ" + _VALUE
_ACROSS_WITH_A_CODE = "pass" + ESC + "[0mword=Hq7" + "zT2vK9m\nW4xQ"


@pytest.mark.parametrize(
    ("text", "known", "scrubbed"),
    [
        (f"x {_ACROSS} y", _ACROSS, f"x {REDACTED}\n{REDACTED} y"),
        (f"x {_ACROSS_WITH_A_CODE} y", _ACROSS_WITH_A_CODE, f"x {REDACTED}\n{REDACTED} y"),
        (f"x {_ACROSS.replace(chr(10), chr(11))} y", _ACROSS.replace(chr(10), chr(11)), f"x {REDACTED}\n{REDACTED} y"),
        (
            f"x {_ACROSS.replace(chr(10), chr(0x2028))} y",
            _ACROSS.replace(chr(10), chr(0x2028)),
            f"x {REDACTED}\n{REDACTED} y",
        ),
        ("a\nb", "\n", "a\nb"),  # a value of line breaks alone leaves the lines as they were
    ],
)
def test_a_known_value_across_lines_goes_and_the_lines_stay(text: str, known: str, scrubbed: str) -> None:
    out = scrub_output(text, [known])
    assert out == scrubbed
    assert scrub_output(out, [known]) == out


# ---- round nine: never less of a value than main took ------------------------------------------------------------

#: Single-quoted values, each one value to its closing quote.
_SINGLE_QUOTED = [
    (f"password: 'correct horse {_VALUE}\\'", f"password: '{REDACTED}'"),
    (f"export DB_PASSWORD='p@ss {_VALUE}\\'", f"export DB_PASSWORD='{REDACTED}'"),
    (f"DB_PASSWORD=' {_VALUE}\\'", f"DB_PASSWORD='{REDACTED}'"),
    (f"run --password='a b {_VALUE}\\' --verbose", f"run --password='{REDACTED}' --verbose"),
    (
        f"DB_PASSWORD: '{ESC}]8;;https://ci.example/x{ESC}\\open {_VALUE}{ESC}]8;;{ESC}\\'",
        f"DB_PASSWORD: '{REDACTED}'",
    ),
    (f"GITHUB_TOKEN: '{ESC}]0;build{ESC}\\{_VALUE}{ESC}]0;done{ESC}\\',", f"GITHUB_TOKEN: '{REDACTED}',"),
]


@pytest.mark.parametrize(("line", "scrubbed"), _SINGLE_QUOTED, ids=[f"{i}" for i in range(len(_SINGLE_QUOTED))])
def test_a_single_quoted_value_goes_to_its_closing_quote(line: str, scrubbed: str) -> None:
    """A quoted value after a bare name goes at least as far as main's reading took it, to its closing quote."""
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        (f"PASSWORD=RR'{_VALUE}", f"PASSWORD={REDACTED}"),  # a word that starts like a literal
        (f"PASSWORD=b'{_VALUE}')))))", f"PASSWORD={REDACTED}"),  # a literal and closers: no whole literal
        (f"PASSWORD=b'{_VALUE}' next", f"PASSWORD=b'{REDACTED}' next"),  # a whole literal keeps its prefix
    ],
)
def test_a_string_prefix_stays_only_on_a_whole_literal(line: str, scrubbed: str) -> None:
    """A word that merely starts like a prefixed literal is a word: its first characters are the secret's."""
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        (json.dumps({"cmd": 'DB_PASSWORD=" ab ./run.sh'}), json.dumps({"cmd": f"DB_PASSWORD={REDACTED} ab ./run.sh"})),
        (json.dumps({"cmd": 'DB_PASSWORD="ab" x ./run.sh'}), json.dumps({"cmd": f"DB_PASSWORD={REDACTED} x ./run.sh"})),
        ('PASSWORD="ab" next', f'PASSWORD="{REDACTED}" next'),  # a plain quote, as main
    ],
)
def test_a_marker_after_a_bare_name_takes_no_escaped_quotes(line: str, scrubbed: str) -> None:
    """Main wrote no quote for a value that starts with an escaped one: written around the marker, an escaped quote
    stood beside the rest of the line as if it were the value's."""
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ("x_auth=(ab$;Gp(S^) 3yL", f"x_auth={REDACTED} 3yL"),  # a "(" inside: no tuple
        ("key=[p1p5>13NfF|c#X_H[tHO@) */X", f"key={REDACTED} */X"),
        ("token=[Y5Cs5Sz) k9G", f"token={REDACTED} k9G"),  # opened by "[", closed by ")"
        ("x_auth = (Ns`2x49]'{U0br*Awy] > x", f"x_auth = {REDACTED} > x"),
        ("password=['a', 'b'] next", f"password=['{REDACTED}'] next"),  # a whole list keeps its brackets
    ],
)
def test_a_word_that_starts_and_ends_with_a_bracket_keeps_none(line: str, scrubbed: str) -> None:
    """Only a whole list or tuple keeps its brackets: a word that merely starts and ends with one is a word, and its
    brackets are the secret's characters, which main hid."""
    assert scrub_output(line) == scrubbed


@pytest.mark.parametrize(
    ("line", "scrubbed"),
    [
        ("Authorization: Bearer F=password=KG9zBgpQp7IS", f"Authorization: {REDACTED}"),
        ("Authorization: Bearer 7tE2i=password=kIumOK~#e_t", f"Authorization: {REDACTED}"),
        ("Authorization: Bearer password=gfnSEpQ+vIwZ~\x83VxiAI&d*QT", f"Authorization: {REDACTED}"),
        ("Authorization: Bearer abcdefghijklmnop rest", f"Authorization: {REDACTED} rest"),  # 16 characters
        ("Authorization: Bearer abcdefghijklmno rest", "Authorization: Bearer abcdefghijklmno rest"),  # 15: no token
    ],
)
def test_a_bearer_token_holding_an_assignment_goes_whole(line: str, scrubbed: str) -> None:
    """An assignment inside a bearer token takes the token's tail, and what is left is too short to count as a token on
    its own: the bearer rule reads the marker as part of the token, so its head goes too."""
    assert scrub_output(line) == scrubbed


# ---- round ten: the quoted-value reading stops at the next assignment --------------------------------------------

#: Lines that hold two or three quoted values, each under its own name: each value goes whole.
_SEVERAL_VALUES = [
    (
        f"export DB_PASSWORD='p@ss\\' API_TOKEN='correct horse {_VALUE}'",
        f"export DB_PASSWORD='{REDACTED}' API_TOKEN='{REDACTED}'",
    ),
    (
        f"docker run -e DB_PASSWORD='ab\\' -e GITHUB_TOKEN='x {_VALUE}' img",
        f"docker run -e DB_PASSWORD='{REDACTED}' -e GITHUB_TOKEN='{REDACTED}' img",
    ),
    (f"{{password: 'abc\\', token: 'x {_VALUE}'}}", f"{{password: '{REDACTED}', token: '{REDACTED}'}}"),
    (f"password: 'abc\\'  # token: 'x {_VALUE}'", f"password: '{REDACTED}'  # token: '{REDACTED}'"),
    (f"DB_PASSWORD='ab\\' API_TOKEN=') {_VALUE}'", f"DB_PASSWORD='{REDACTED}' API_TOKEN='{REDACTED}'"),
    (f'DB_PASSWORD="ab\\" API_TOKEN="x {_VALUE}"', f'DB_PASSWORD="{REDACTED}" API_TOKEN="{REDACTED}"'),
]


@pytest.mark.parametrize(("line", "scrubbed"), _SEVERAL_VALUES, ids=[f"{i}" for i in range(len(_SEVERAL_VALUES))])
def test_each_of_several_quoted_values_on_a_line_goes_whole(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed


def test_a_value_after_a_name_that_is_no_secret_still_goes() -> None:
    """Between two secrets on a line, a name that is no secret may go with the first value: the second still goes."""
    scrubbed = scrub_output(f"DB_PASSWORD='ab\\' USER='bob' TOKEN='x {_VALUE}'")
    assert _VALUE not in scrubbed and scrubbed.endswith(f"TOKEN='{REDACTED}'"), scrubbed


@pytest.mark.parametrize("value", ['"ab\\"c d"', '"ab\\"c d"x'])
def test_a_double_quoted_value_holding_an_escaped_quote_goes_whole(value: str) -> None:
    """A double-quoted value goes whole past an escaped quote, alone and with its word going on past the closing
    quote."""
    assert scrub_output(f"PASSWORD={value} next") == f'PASSWORD="{REDACTED}" next'


@pytest.mark.parametrize("value", ["[,,,,,]", "['', '', '']", "( , , )", "[ ]", "[]"])
def test_a_list_of_punctuation_alone_after_a_bare_name_goes(value: str) -> None:
    """After a bare name brackets, quotes and commas alone may be the secret's own: the whole value goes, as main's
    word did. After a quoted name such a list is empty and stays."""
    assert scrub_output(f"PASSWORD={value} next") == f"PASSWORD={REDACTED} next"


# ---- round eleven: names read where main reads them, and quoted parts of a bare list --------------------------------

#: A secret name wherever main's rule reads one, alone and as the second of two quoted values.
_NAMES_AS_MAIN_READS_THEM = [
    (f"x ıPASSWORD={_VALUE}", f"x ıPASSWORD={REDACTED}"),
    (f"KTOKEN={_VALUE}", f"KTOKEN={REDACTED}"),
    (
        f"export DB_PASSWORD='p@ss\\' ıTOKEN='a {_VALUE}'",
        f"export DB_PASSWORD='{REDACTED}' ıTOKEN='{REDACTED}'",
    ),
]


@pytest.mark.parametrize(
    ("line", "scrubbed"), _NAMES_AS_MAIN_READS_THEM, ids=[f"{i}" for i in range(len(_NAMES_AS_MAIN_READS_THEM))]
)
def test_a_secret_name_is_read_wherever_main_reads_one(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed


#: Lists, a bash array and a prefixed literal after a bare name, each before a second value: each value goes whole.
_LISTS_BEFORE_A_VALUE = [
    (f"DB_PASSWORD=['ab\\', TOKEN='x] {_VALUE}'", f"DB_PASSWORD={REDACTED} TOKEN='{REDACTED}'"),
    (f"PASSWORD=b'ab\\' TOKEN=') {_VALUE}'", f"PASSWORD={REDACTED} TOKEN='{REDACTED}'"),
    (f"export DB_PASSWORD=('p@ss\\') API_TOKEN='a) {_VALUE}'", f"export DB_PASSWORD={REDACTED} API_TOKEN='{REDACTED}'"),
]


@pytest.mark.parametrize(
    ("line", "scrubbed"), _LISTS_BEFORE_A_VALUE, ids=[f"{i}" for i in range(len(_LISTS_BEFORE_A_VALUE))]
)
def test_a_bare_list_s_quoted_parts_stop_at_the_next_assignment(line: str, scrubbed: str) -> None:
    assert scrub_output(line) == scrubbed
