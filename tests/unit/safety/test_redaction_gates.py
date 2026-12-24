"""Three gates on every redactor (#826): it leaks no more than main's did, no input makes it superlinear in time, and
none makes its memory grow faster than its input.

Each round of #846 found a regression the rule-by-rule tests did not: rules that left more of a password readable than
main had, rules that made the scrubber quadratic again, and repeats whose backtracking state cost hundreds of bytes of
memory per character of one value. These tests look for each over generated input instead of over the cases someone
thought of, and each gate's own test runs the gate's loop on a redactor that must fail it.

- The leak gate writes a seeded corpus of random passwords into the forms secrets turn up in (env lines, YAML, JSON,
  reprs, lists, arrows, JSON escaped in a string, shell, dotenv and YAML single quotes, secrets known by value) and
  token-shaped secrets into plain text, runs each redactor and a frozen copy of main's (tests/fixtures/main_redactors)
  over them, and fails on any line of which more characters stay readable here than there. A second corpus of
  passwords holding a space goes into the same name forms, and a third writes two or three secrets on one line, in
  mixed quotes, as a shell command, Docker's -e flags, a YAML flow mapping and a line with a trailing comment; both are
  judged against main alone. Where main is no floor, nothing may stay readable:
  the scrubber's output on every form but a URL's password and a bare arrow's value (main's scrubber left every
  password in JSON whole), a secret known by value, and a token of a known shape. The token rules alone have no rules
  for names, so only the token forms judge them.
- The time gate repeats short units to two lengths: identifiers glued into one long name, a secret name with a
  separator and an opened value, and anything built from the characters and words the rules turn on. A unit whose cost
  grows clearly faster than its length is measured again at a third length, eight times longer, and fails the gate
  when it grows as fast there.
- The memory gate puts each unit's repeats under a secret name as one long value and fails on a redactor whose peak
  memory is more than a few bytes per character of its input.

Every test here runs with the process's memory capped (tests/fixtures/memory_cap.py).
"""

from __future__ import annotations

import gc
import json
import random
import re
import string
import time
import tracemalloc
from collections.abc import Callable, Mapping, Sequence

import pytest

from embry0.safety import redaction
from embry0.safety.redaction import REDACTED, redact_log_text, redact_secrets, redact_token_shapes
from embry0.workflows.verification import scrub
from embry0.workflows.verification.scrub import scrub_output
from tests.fixtures.main_redactors import redaction as main_redaction
from tests.fixtures.main_redactors import scrub as main_scrub

pytestmark = pytest.mark.memory_capped

#: A redactor: the text, and the secrets it knows by value.
Redactor = Callable[[str, Sequence[str]], str]
HERE: dict[str, Redactor] = {
    "redact_secrets": lambda t, known: redact_secrets(t, known),
    "redact_log_text": lambda t, known: redact_log_text(t, known),
    "redact_token_shapes": lambda t, known: redact_token_shapes(t),
    "scrub_output": lambda t, known: scrub_output(t, known),
}
MAIN: dict[str, Redactor] = {
    "redact_secrets": lambda t, known: main_redaction.redact_secrets(t, known),
    "redact_log_text": lambda t, known: main_redaction.redact_log_text(t, known),
    "redact_token_shapes": lambda t, known: main_redaction.redact_token_shapes(t),
    "scrub_output": lambda t, known: main_scrub.scrub_output(t, known),
}
#: The redactors with rules for names and for secrets known by value: all but the token rules alone.
NAMING = ("redact_secrets", "redact_log_text", "scrub_output")


# ---- the leak gate ---------------------------------------------------------------------------------------------

#: A password's characters: letters, digits and every ASCII punctuation mark, which a secret may hold anywhere.
PASSWORD_CHARACTERS = string.ascii_letters + string.digits + string.punctuation
#: The same with a space, for a second corpus judged against main alone: on an unquoted value every redactor stops at a
#: space, main's too, so no bar of nothing can hold there. A quoted value holding one must still go as far as main's.
SPACED_CHARACTERS = PASSWORD_CHARACTERS + " "
#: The passwords in the corpus, and the shortest run of a secret's characters that counts as readable.
PASSWORDS, RUN = 3_000, 5
ESC = "\x1b"


def _in_json(text: str) -> str:
    return json.dumps(text)[1:-1]


def _in_repr(text: str) -> str:
    return repr(text)[1:-1]


def _in_shell_quotes(text: str) -> str:
    """``text`` as shell single quotes hold it: a quote inside ends them, so it is written as '\\''."""
    return text.replace("'", "'\\''")


def _in_yaml_quotes(text: str) -> str:
    """``text`` as YAML single quotes hold it: a quote inside is written twice."""
    return text.replace("'", "''")


def _no_quotes(text: str) -> str:
    """``text`` without single quotes, which dotenv single quotes cannot hold."""
    return text.replace("'", "")


#: Where a password stands under a secret name: the line, and the password as the line writes it.
NAMED: dict[str, Callable[[str], tuple[str, str]]] = {
    "env": lambda pw: (f"DB_PASSWORD={pw}", pw),
    "yaml": lambda pw: (f"password: {pw}", pw),
    "tab yaml": lambda pw: (f"password:\t{pw}", pw),
    "flag": lambda pw: (f"run --password={pw} --verbose", pw),
    "two on a line": lambda pw: (f"user=bob password={pw} mode=fast", pw),
    "after a quoted value": lambda pw: (f'export PASSWORD="bob";TOKEN= {pw}', pw),
    "call after a quoted value": lambda pw: (f'connect(password="bob",token= {json.dumps(pw)})', _in_json(pw)),
    "export quoted": lambda pw: (f"export DB_PASSWORD={json.dumps(pw)}", _in_json(pw)),
    "export single": lambda pw: (f"export DB_PASSWORD='{_in_shell_quotes(pw)}'", _in_shell_quotes(pw)),
    "dotenv single": lambda pw: (f"DB_PASSWORD='{_no_quotes(pw)}'", _no_quotes(pw)),
    "yaml single": lambda pw: (f"password: '{_in_yaml_quotes(pw)}'", _in_yaml_quotes(pw)),
    "flag single": lambda pw: (f"run --password='{_in_shell_quotes(pw)}' --verbose", _in_shell_quotes(pw)),
    "two single on a line": lambda pw: (
        f"export DB_PASSWORD='{_in_shell_quotes(pw)}' API_TOKEN='{_in_shell_quotes(pw)}'",
        _in_shell_quotes(pw),
    ),
    "yaml flow single": lambda pw: (
        f"{{password: '{_in_yaml_quotes(pw)}', token: '{_in_yaml_quotes(pw)}'}}",
        _in_yaml_quotes(pw),
    ),
    "json": lambda pw: (json.dumps({"user": "bob", "password": pw}), _in_json(pw)),
    "json compact": lambda pw: (json.dumps({"n": 5, "password": pw}, separators=(",", ":")), _in_json(pw)),
    "json msg holds assignment": lambda pw: (json.dumps({"msg": f"login user=bob password={pw}"}), _in_json(pw)),
    "json cmd holds env": lambda pw: (json.dumps({"cmd": f"DB_PASSWORD={pw} ./run.sh"}), _in_json(pw)),
    "json cmd holds a quoted export": lambda pw: (json.dumps({"cmd": f"export TOKEN='{pw}'"}), _in_json(pw)),
    "compact json msg holds a quoted assignment": lambda pw: (
        json.dumps({"level": "info", "msg": f"set API_KEY='{pw}'"}, separators=(",", ":")),
        _in_json(pw),
    ),
    "docker log of a quoted export": lambda pw: (
        json.dumps({"log": json.dumps({"cmd": f"export TOKEN='{pw}'"}) + "\n", "stream": "stdout"}),
        _in_json(_in_json(pw)),
    ),
    "dict repr": lambda pw: (repr({"user": "bob", "password": pw}), _in_repr(pw)),
    "dict repr holds env": lambda pw: (repr({"stdout": f"GITHUB_TOKEN={pw}\n", "rc": 0}), _in_repr(pw)),
    "assert repr": lambda pw: ("E   AssertionError: assert " + repr({"env": f"API_KEY={pw}"}) + " == {}", _in_repr(pw)),
    "list": lambda pw: (f"password={['bob', pw]!r}", _in_repr(pw)),
    "list in json": lambda pw: (json.dumps({"password": ["bob", pw]}), _in_json(pw)),
    "tuple repr": lambda pw: (repr({"auth": ("bob", pw)}), _in_repr(pw)),
    "arrow": lambda pw: (f"password => {pw}", pw),
    "ruby arrow": lambda pw: (f":password => {json.dumps(pw)}", _in_json(pw)),
    "url": lambda pw: (f"DATABASE_URL=postgres://app:{pw}@db:5432/x", pw),
    "json in a docker log": lambda pw: (
        json.dumps({"log": json.dumps({"level": "info", "password": pw}) + "\n", "stream": "stdout"}),
        _in_json(_in_json(pw)),
    ),
}
#: The name forms the scrubber leaves nothing of: all but a URL's password (#845), the value after a bare "=>", which
#: ends at a separator, as in Ruby and PHP, and those whose quotes the password's own can end early: a quoted shell
#: value in JSON escaped in a string, and shell single quotes, alone or two on a line, whose escaped quote ('\'') ends a
#: run of quotes at the line's end as main's quotes did. Main's scrubber left every password in JSON, a repr or a list
#: whole, so main is no floor for it there.
SHELL_SINGLE = {"export single", "flag single", "two single on a line"}
SCRUBBED_WHOLE = frozenset(NAMED) - {"url", "arrow", "docker log of a quoted export"} - SHELL_SINGLE
#: Where a password stands that the redactor knows by value: the line, and the value it is given. Nothing of it may
#: stay readable.
KNOWN: dict[str, Callable[[str], tuple[str, str]]] = {
    "known, in prose": lambda pw: (f"login {pw} ok", pw),
    "known, glued to words": lambda pw: (f"x{pw}y", pw),
    "known, across two lines": lambda pw: (f"pw {pw[:6]}\n{pw[6:]} end", f"{pw[:6]}\n{pw[6:]}"),
}


def _token(rng: random.Random, prefix: str, length: int, characters: str = string.ascii_letters + string.digits) -> str:
    """``prefix`` and ``length`` random ``characters``, one of them a digit, as the rules that need one require."""
    body = [rng.choice(characters) for _ in range(length)]
    body[rng.randrange(length)] = rng.choice(string.digits)
    return prefix + "".join(body)


#: Token formats the rules know by their shape, built at run time.
TOKEN_FORMATS: dict[str, Callable[[random.Random], str]] = {
    "github": lambda rng: _token(rng, "gh" + "p_", 36),
    "gitlab": lambda rng: _token(rng, "gl" + "pat-", 20),
    "stripe": lambda rng: _token(rng, "sk" + "_live_", 24),
    "google": lambda rng: _token(rng, "AI" + "za", 35),
    "npm": lambda rng: _token(rng, "np" + "m_", 36),
    "linear": lambda rng: _token(rng, "lin" + "_api_", 40),
    "aws key id": lambda rng: _token(rng, "AK" + "IA", 16, string.ascii_uppercase + string.digits),
}
#: Where a token stands under no secret name. Nothing of it may stay readable.
TOKENS: dict[str, Callable[[str], str]] = {
    "token in prose": lambda token: f"retrying with {token} now",
    "token under a plain name": lambda token: f"VALUE={token}",
    "token in json": lambda token: json.dumps({"msg": f"sent {token}"}),
    "token in a query": lambda token: f"GET /v1/items?k={token}&page=2",
}


#: Lines that hold two or three secrets, each under a name of its own and written in single quotes, double quotes or
#: none, as a shell command, Docker's -e flags, a YAML flow mapping and a line with a trailing comment write them.
SEVERAL_NAMES = ["DB_PASSWORD", "API_TOKEN", "GITHUB_TOKEN", "password", "token", "secret_key", "auth"]
QUOTE_STYLES = ("single", "double", "none")


def _in_shell_double_quotes(text: str) -> str:
    """``text`` as shell double quotes hold it: a backslash, a quote, a dollar sign and a backtick are escaped."""
    return "".join("\\" + c if c in '\\"$`' else c for c in text)


def _in_yaml_double_quotes(text: str) -> str:
    return json.dumps(text)[1:-1]


def _quote(style: str, password: str, yaml: bool) -> tuple[str, str]:
    """``password`` written in ``style`` for a shell line or a YAML one: the value, and the password as it writes it."""
    if style == "single":
        written = _in_yaml_quotes(password) if yaml else _in_shell_quotes(password)
        return f"'{written}'", written
    if style == "double":
        written = _in_yaml_double_quotes(password) if yaml else _in_shell_double_quotes(password)
        return f'"{written}"', written
    return password, password


def _several(rng: random.Random, layout: str) -> tuple[str, list[str]]:
    """A line of ``layout`` holding two or three secrets, and each secret as the line writes it."""
    names = rng.sample(SEVERAL_NAMES, rng.choice((2, 3)))
    values, written = [], []
    for _ in names:
        password = "".join(rng.choice(SPACED_CHARACTERS) for _ in range(rng.randint(12, 32)))
        if rng.random() < 0.25:
            password += "\\"  # a hostile last character
        value, as_written = _quote(rng.choice(QUOTE_STYLES), password, yaml=layout in ("flow", "comment"))
        values.append(value)
        written.append(as_written)
    pairs = list(zip(names, values, strict=True))
    if layout == "shell":
        line = "export " + " ".join(f"{name}={value}" for name, value in pairs)
    elif layout == "docker":
        line = "docker run " + " ".join(f"-e {name}={value}" for name, value in pairs) + " image"
    elif layout == "flow":
        line = "{" + ", ".join(f"{name}: {value}" for name, value in pairs) + "}"
    else:
        line = f"{pairs[0][0]}: {pairs[0][1]}  # " + " ".join(f"{name}: {value}" for name, value in pairs[1:])
    return line, written


SEVERAL_LAYOUTS = ("shell", "docker", "flow", "comment")
#: The corpora the leak gate runs: passwords of printable characters, the same with a space among them, and lines of
#: several secrets.
CORPORA = ("plain", "spaced", "several")


def readable(out: str, secret: str) -> int:
    """How many of ``secret``'s characters stand in ``out`` within a run of RUN or more of its characters."""
    out = out.replace(REDACTED, "\0")
    seen = [False] * len(secret)
    for start in range(len(secret) - RUN + 1):
        if secret[start : start + RUN] in out:
            seen[start : start + RUN] = [True] * RUN
    return sum(seen)


def _leaks(here: Mapping[str, Redactor], stop_after: int | None = None, corpora: Sequence[str] = CORPORA) -> list[str]:
    """Every line of the ``corpora`` that a redactor in ``here`` leaves more of readable than its bar allows: main's
    redactor of that name, or nothing at all."""
    worse: list[str] = []

    def judge(name: str, form: str, line: str, secret: str, known: Sequence[str], floor: int | None) -> None:
        got = readable(here[name](line, known), secret)
        bar = readable(MAIN[name](line, known), secret) if floor is None else floor
        if got > bar:
            allowed = f"main {bar}" if floor is None else "none allowed"
            worse.append(f"{name}, {form}, {line!r}: {got} characters readable, {allowed}")

    rng = random.Random(826)
    for _ in range(PASSWORDS if "plain" in corpora else 0):
        password = "".join(rng.choice(PASSWORD_CHARACTERS) for _ in range(rng.randint(12, 32)))
        token = TOKEN_FORMATS[rng.choice(sorted(TOKEN_FORMATS))](rng)
        for name in here:
            if name in NAMING:
                for form, make in NAMED.items():
                    line, written = make(password)
                    whole = name == "scrub_output" and form in SCRUBBED_WHOLE
                    judge(name, form, line, written, (), 0 if whole else None)
                for form, make_known in KNOWN.items():
                    line, value = make_known(password)
                    judge(name, form, line, password, (value,), 0)
            for form, make_line in TOKENS.items():
                judge(name, form, make_line(token), token, (), 0)
        if stop_after is not None and len(worse) >= stop_after:
            return worse
    # The passwords with a space, under a name, each against main's redactor.
    rng = random.Random(827)
    for _ in range(PASSWORDS if "spaced" in corpora else 0):
        password = "".join(rng.choice(SPACED_CHARACTERS) for _ in range(rng.randint(12, 32)))
        for name in here:
            if name in NAMING:
                for form, make in NAMED.items():
                    line, written = make(password)
                    judge(name, f"{form}, spaced", line, written, (), None)
        if stop_after is not None and len(worse) >= stop_after:
            return worse
    # Lines of several secrets, each secret against main's redactor.
    rng = random.Random(828)
    for _ in range(PASSWORDS if "several" in corpora else 0):
        for layout in SEVERAL_LAYOUTS:
            line, secrets = _several(rng, layout)
            for name in here:
                if name in NAMING:
                    for index, secret in enumerate(secrets):
                        judge(name, f"{layout}, secret {index + 1} of {len(secrets)}", line, secret, (), None)
        if stop_after is not None and len(worse) >= stop_after:
            return worse
    return worse


@pytest.mark.parametrize("name", sorted(HERE))
def test_no_redactor_leaks_more_of_a_secret_than_main(name: str) -> None:
    worse = _leaks({name: HERE[name]})
    assert not worse, (
        f"{len(worse)} redactions leave more of a secret readable than main's redactors or the bar do, for "
        "example:\n  " + "\n  ".join(worse[:8])
    )


def test_the_frozen_copy_is_mains_redactors_not_these() -> None:
    """The leak gate's floor is main's code: were the frozen copy these redactors, the gate would compare them with
    themselves and pass whatever they leaked."""
    # A shape these read differently from the frozen copy: a word value that stops at an escaped line break before a
    # secret name and its separator. redact_secrets reads it, and redact_log_text through it; the token rules and the
    # scrubber are the frozen copy's own.
    text = "token => abc\\npassword: " + "Zq8Vw2xKp9"
    same = [name for name in ("redact_secrets", "redact_log_text") if HERE[name](text, ()) == MAIN[name](text, ())]
    assert not same, f"the frozen copy redacts {text!r} as these do, in {same}: it is not main's"
    frozen = (main_redaction.redact_secrets, main_redaction.redact_log_text, main_redaction.redact_token_shapes)
    imported = [f.__qualname__ for f in (*frozen, main_scrub.scrub_output) if not f.__module__.startswith("tests.")]
    assert not imported, f"the frozen copy imports {imported} from somewhere else"


def test_the_leak_gate_tells_round_six_s_quote_led_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round six's scrubber took a quoted value after a bare name where the word went on past its quote
    (DB_PASSWORD="ab"c:d...), which left the rest readable. The gate's own loop must fail on it."""
    taken = (
        f"(?:{scrub._BARE_SEQUENCE}|{scrub._BARE_PREFIXED}){scrub._BARE_CLOSERS}|{scrub._QUOTED_TO_NAME}{scrub._BARE_WORD_ENDS}"
        f"|(?:{scrub._QUOTED_TO_NAME}|{scrub._MAINS_QUOTED})(?:(?![,;&]?{scrub._ASSIGNED})(?!{scrub._STRING_END})\\S)*+|\\S+"
    )
    round_six = f"(?:{scrub._SEQUENCE}|{scrub._PREFIXED}){scrub._BARE_WORD_ENDS}|{scrub._QUOTED}|\\S+"
    assert taken in scrub._ASSIGNMENT_RE.pattern
    monkeypatch.setattr(scrub, "_ASSIGNMENT_RE", re.compile(scrub._ASSIGNMENT_RE.pattern.replace(taken, round_six)))
    worse = _leaks({"scrub_output": HERE["scrub_output"]}, stop_after=1)
    assert worse, "the leak gate passes a scrubber that leaves a quote-led password's tail readable"


#: The four single-quoted forms of one password, whose passwords with a space hold round eight's regression.
SINGLE_FORMS = {"export single", "dotenv single", "yaml single", "flag single"}


def test_the_leak_gate_tells_round_eight_s_quoted_value_from_its_spaced_single_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round eight's scrubber had no fallback to main's quoted reading after a bare name. The gate's own loop must find
    that in its passwords with a space, in one of the single-quoted forms."""
    taken = f"|(?:{scrub._QUOTED_TO_NAME}|{scrub._MAINS_QUOTED})"
    assert taken in scrub._ASSIGNMENT_RE.pattern
    pattern = scrub._ASSIGNMENT_RE.pattern.replace(taken, f"|(?:{scrub._QUOTED})")
    monkeypatch.setattr(scrub, "_ASSIGNMENT_RE", re.compile(pattern))
    worse = _leaks({"scrub_output": HERE["scrub_output"]}, stop_after=1, corpora=("spaced",))
    assert worse and worse[0].split(", ")[1] in SINGLE_FORMS, (
        f"the leak gate's spaced single-quoted forms pass round eight's quoted reading: {worse[:1]}"
    )


def test_the_leak_gate_tells_round_nine_s_quoted_value_from_its_lines_of_several(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round nine's scrubber read a quoted value after a bare name without stopping at the next assignment. The gate's
    own loop must find that in its lines of several secrets, many times over, so another seed finds it too."""
    pattern = scrub._ASSIGNMENT_RE.pattern
    assert scrub._QUOTED_TO_NAME in pattern
    monkeypatch.setattr(scrub, "_ASSIGNMENT_RE", re.compile(pattern.replace(scrub._QUOTED_TO_NAME, scrub._QUOTED)))
    worse = _leaks({"scrub_output": HERE["scrub_output"]}, stop_after=20, corpora=("several",))
    assert len(worse) >= 20, (
        f"the leak gate's lines of several secrets find round nine's quoted reading {len(worse)} times"
    )


def test_the_leak_gate_holds_the_scrubber_to_nothing_where_main_left_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scrubber with no rule for quoted names leaves every password in JSON readable, as main's did: main is no
    floor there, so the gate's own bar must fail it."""
    structured = """|(\\s*(?:=>|\\\\?["']\\s*(?:=>|:))\\s*)"""
    assert structured in scrub._ASSIGNMENT_RE.pattern
    pattern = scrub._ASSIGNMENT_RE.pattern.replace(structured, "|((?!))")
    monkeypatch.setattr(scrub, "_ASSIGNMENT_RE", re.compile(pattern))
    worse = _leaks({"scrub_output": HERE["scrub_output"]}, stop_after=1)
    assert worse, "the leak gate passes a scrubber that leaves every password in JSON readable"


def test_the_leak_gate_tells_a_known_value_left_readable_by_one_run() -> None:
    """A redactor that leaves the last RUN characters of a secret it knows by value, the least the gate counts."""

    def leaky(text: str, known: Sequence[str]) -> str:
        out = scrub_output(text, known)
        return out.replace(REDACTED, REDACTED + known[0][-RUN:], 1) if known else out

    worse = _leaks({"scrub_output": leaky}, stop_after=1)
    assert worse and ", known" in worse[0], "the leak gate passes a known value left readable by one run"


def test_the_leak_gate_tells_a_token_left_readable() -> None:
    """The token rules alone have no rules for names, so only the token forms can judge them."""
    worse = _leaks({"redact_token_shapes": lambda text, known: text}, stop_after=1)
    assert worse and ", token" in worse[0], "the leak gate passes a redactor that leaves every token readable"


# ---- the time gate ---------------------------------------------------------------------------------------------

#: What a unit of anything is built from: quotes and escapes, secret names, an owner suffix's "__", the separators,
#: brackets and line breaks the rules turn on, token prefixes, and terminal control bytes.
ALPHABET = ["\\", '"', "'", '\\"', "password", "token", "key", "auth", "secret", "api_key", "_", "__", "KEY__", '\\":',
            '":', "': ", ": ", ":", "=", "=>", "[", "(", "]", ")", " ", "x", "9", ",", ";", "&", "b'", "\\\\", "{", "}",
            ESC, f"{ESC}[", f"{ESC}]", "\x07", "\n", "\t", "%3D", "-", "--", ".", "/", "//", "@", "://", "sk_live_",
            "ghp_", "AKIA", "eyJ", "Bearer ", "Basic ", "<", ">", "\\u001b[", "\\n", "aws_secret_access_key",
            "-----BEGIN RSA PRIVATE KEY-----"]  # fmt: skip
#: What a word unit is built from: an identifier's parts, so that its repeats are one long name.
WORD = ["password", "token", "key", "auth", "secret", "api_key", "_", "__", "KEY__", "x", "9"]
#: An assignment unit: a secret name, a separator, what opens a value, and then anything. Its repeats are one value
#: after another, each one opened, as a list, a string or an escaped string is, and maybe never closed.
NAMES = [
    "password",
    "token",
    "key",
    "auth",
    "secret",
    "api_key",
    "DB_PASSWORD",
    "GITHUB_TOKEN__A",
    "aws_secret_access_key",
]
SEPARATORS = ["=", ": ", ":", "=>", " => ", "= ", '":', '": ', "':", "': ", '\\":', '\\": ', "\\':", ""]
OPENERS = ["[", "(", '"', "'", '\\"', "b'", "{", "\\", "<", ""]
#: A closers unit: what can end the string a value stands in, so that its repeats are one long run of it.
CLOSERS = ['"', "'", '\\"', "\\'", "\\", ")", "]", "}", ">", ",", ";", "\\n", ',"k', ":"]
#: How a unit's repeats stand as one value under a secret name: bare, quoted, in JSON, in a list or a tuple, in JSON
#: escaped in a string, in YAML, as the rest of a word after a quoted value or a scalar (each ended by a byte that ends
#: no string), and after an arrow. Each unit takes the next; there are eleven, so each kind of unit meets every frame.
FRAMES = [("password=", ""), ('password="', '"'), ('{"token": "', '"}'), ("password=['", "']"), ('{"token": [', "]}"),
          ("password=(", ")"), ('{"log": "{\\"token\\": \\"', '\\"}"}'), ("password: ", ""), ('PASSWORD="a"', "x"),
          ('"password": a', "x"), ("token => ", "")]  # fmt: skip
#: The units tried: a fifth each of words, assignments and closers, and two fifths anything.
UNITS = 800
#: The lengths a unit is repeated to: SHORT and LONG find a candidate, CHECK (eight times LONG) confirms it.
SHORT, LONG, CHECK = 1_000, 8_000, 64_000
#: A unit is a candidate when its cost at LONG is at least FLOOR seconds and CANDIDATE times its cost at SHORT, and
#: superlinear when its cost at CHECK is LIMIT times its cost at LONG: a linear rule grows about 8 times from one
#: length to the next, a quadratic one about 64.
CANDIDATE, LIMIT, FLOOR = 16.0, 24.0, 0.002
#: A candidate that costs SLOW seconds or more at LONG is confirmed at twice LONG instead, where a quadratic rule costs 4
#: times as much and a linear one 2, against SLOW_LIMIT: at CHECK, one run of a badly quadratic rule took minutes.
SLOW, SLOW_LIMIT = 0.05, 3.0


def _units(count: int = UNITS) -> list[str]:
    rng = random.Random(826)
    units = []
    for index in range(count):
        if index % 5 == 0:
            unit = "".join(rng.choice(WORD) for _ in range(rng.randint(1, 4)))
        elif index % 5 == 1:
            anything = "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, 3)))
            unit = rng.choice(NAMES) + rng.choice(SEPARATORS) + rng.choice(OPENERS) + anything
        elif index % 5 == 2:
            unit = "".join(rng.choice(CLOSERS) for _ in range(rng.randint(1, 4)))
        else:
            unit = "".join(rng.choice(ALPHABET) for _ in range(rng.randint(2, 7)))
        units.append(unit)
    return units


def _seconds(redact: Callable[[str], object], text: str) -> float:
    """This thread's CPU time for one call, the garbage collector held: what the redactor ran, not what it waited."""
    collecting = gc.isenabled()
    gc.disable()
    try:
        start = time.thread_time()
        redact(text)
        return time.thread_time() - start
    finally:
        if collecting:
            gc.enable()


def _repeated(unit: str, length: int) -> str:
    return (unit * (length // len(unit) + 1))[:length]


def _superlinear(redactors: Mapping[str, Redactor], units: Sequence[str], stop_after: int | None = None) -> list[str]:
    """Every unit whose repeats, alone or as one value in its frame, make a redactor in ``redactors`` superlinear. A
    candidate is confirmed at CHECK, against the least of three runs at LONG, with one run there when the growth is
    twice the limit or more and the least of two near it, so load cannot fake it; a slow one is confirmed by one run at
    twice LONG, since at CHECK a badly quadratic rule took minutes."""
    slow: list[str] = []
    for index, unit in enumerate(units):
        opening, closing = FRAMES[index % len(FRAMES)]
        texts: list[tuple[str, Callable[[int], str]]] = [
            (repr(unit), lambda length: _repeated(unit, length)),
            (f"{opening!r} + {unit!r}", lambda length: opening + _repeated(unit, length) + closing),
        ]
        for shown, text in texts:
            for name, redactor in redactors.items():

                def redact(value: str, redactor: Redactor = redactor) -> str:
                    return redactor(value, ())

                short, long = _seconds(redact, text(SHORT)), _seconds(redact, text(LONG))
                if long < FLOOR or long < CANDIDATE * short:
                    continue
                if long >= SLOW:  # slow enough that one run at twice the length tells
                    length, limit = 2 * LONG, SLOW_LIMIT
                    check = _seconds(redact, text(length))
                else:
                    length, limit = CHECK, LIMIT
                    long = min(long, *(_seconds(redact, text(LONG)) for _ in range(2)))
                    check = _seconds(redact, text(length))
                    if limit * long <= check < 2 * limit * long:  # near the limit: the least of two runs decides
                        check = min(check, _seconds(redact, text(length)))
                if check >= limit * long:
                    times = length // LONG
                    slow.append(
                        f"{name} on {shown} repeated: {check / long:.0f}x the cost for {times}x the length ({check:.1f}s)"
                    )
                    if stop_after is not None and len(slow) >= stop_after:
                        return slow
    return slow


@pytest.mark.parametrize("name", sorted(HERE))
def test_no_redactor_is_superlinear_on_a_repeated_unit(name: str) -> None:
    slow = _superlinear({name: HERE[name]}, _units(), stop_after=1)  # each costs seconds to confirm: one tells enough
    assert not slow, "a repeated unit (and maybe more) makes a redactor superlinear:\n  " + "\n  ".join(slow)


def test_the_time_gate_s_limits_sit_between_linear_and_quadratic_growth() -> None:
    """From one length to the next, eight times as long, a linear rule's cost grows about 8 times and a quadratic
    one's about 64, and to twice the length 2 and 4 times: each limit must sit between, with room for noise."""
    assert 8 < CANDIDATE <= 32 and 8 < LIMIT <= 32 and 2 < SLOW_LIMIT < 4, (CANDIDATE, LIMIT, SLOW_LIMIT)


#: What a quadratic rule costs at LONG in the time gate's own test: a few milliseconds, as round five's did on a Docker
#: log line (18 ms at 8,000 characters, 260 s at 1.1 MiB).
QUADRATIC_AT_LONG = 0.005


def test_the_time_gate_tells_a_quadratic_rule_that_is_cheap_at_its_long_length() -> None:
    """A redactor whose cost grows with the square of its input and is QUADRATIC_AT_LONG at LONG on this machine: the
    gate's own loop over its own units must find it."""
    quadratic = re.compile(r"[^\0]*\0")  # searched in text with no NUL, each start reads to the end
    per_square = min(_seconds(quadratic.search, "x" * 2_000) for _ in range(3)) / 2_000**2
    share = min(1.0, (QUADRATIC_AT_LONG / per_square) ** 0.5 / LONG)

    def redactor(text: str, known: Sequence[str]) -> str:
        quadratic.search(text[: int(len(text) * share)])
        return text

    assert _superlinear({"quadratic": redactor}, _units(), stop_after=1), (
        f"the time gate passes a rule that takes {QUADRATIC_AT_LONG * 1e3:.0f} ms at {LONG} characters and four times "
        "as long for each doubling"
    )


#: What a quadratic rule costs at LONG in the slow path's own test: more than SLOW, so the gate confirms it at twice LONG.
QUADRATIC_SLOW_AT_LONG = 0.1


def test_the_time_gate_tells_a_quadratic_rule_too_slow_to_confirm_at_check() -> None:
    """A redactor whose cost grows with the square of its input and is QUADRATIC_SLOW_AT_LONG at LONG is confirmed at
    twice LONG, where it costs four times as much: the gate's own loop must find it there."""
    quadratic = re.compile(r"[^\0]*\0")  # searched in text with no NUL, each start reads to the end
    per_square = min(_seconds(quadratic.search, "x" * 2_000) for _ in range(3)) / 2_000**2
    scale = (QUADRATIC_SLOW_AT_LONG / per_square) ** 0.5 / LONG

    def redactor(text: str, known: Sequence[str]) -> str:
        quadratic.search("x" * int(len(text) * scale))
        return text

    assert _superlinear({"quadratic": redactor}, _units(), stop_after=1), (
        f"the time gate passes a rule that takes {QUADRATIC_SLOW_AT_LONG * 1e3:.0f} ms at {LONG} characters and four "
        "times as long for each doubling"
    )


def test_the_time_gate_s_closer_units_tell_a_string_end_read_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round seven's first stop at the end of a JSON string read a run of closers to its end from each place in it:
    quadratic where the run ends with a byte that ends no string, as the frame after a quoted value has it. The units
    made of closers must find it on their own, every other unit a plain letter."""
    bounded = r"""(?:\\{0,4}["']|[)\]}>,;]|\\[nrt]){1,16}"""
    unbounded = r"""(?:\\*["']|[)\]}>,;]|\\[nrt])+"""
    assert bounded in scrub._ASSIGNMENT_RE.pattern
    monkeypatch.setattr(scrub, "_ASSIGNMENT_RE", re.compile(scrub._ASSIGNMENT_RE.pattern.replace(bounded, unbounded)))
    closers = {index: unit for index, unit in enumerate(_units()) if index % 5 == 2}
    held = set("".join(CLOSERS))
    assert all(set(unit) <= held for unit in closers.values()), "a unit the gate makes of closers holds others"
    units = [closers.get(index, "x") for index in range(UNITS)]
    assert _superlinear({"scrub_output": HERE["scrub_output"]}, units, stop_after=1), (
        "the time gate's closer units pass a stop that reads a run of closers to its end"
    )


# ---- the memory gate -------------------------------------------------------------------------------------------

#: The most memory a redactor may take at its peak, per character of its input: its copies of the text and the
#: pieces of its output, about 20 at most. A repeat that keeps backtracking state for each turn takes 200 to 350.
BYTES_PER_CHARACTER = 64


def _peak_bytes(redact: Callable[[str], object], text: str) -> int:
    """The most memory Python's allocators held at once during one call, above what they held before it."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        redact(text)
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()


def _memory_hungry(redactors: Mapping[str, Redactor], units: Sequence[str], stop_after: int | None = None) -> list[str]:
    hungry: list[str] = []
    for index, unit in enumerate(units):
        opening, closing = FRAMES[index % len(FRAMES)]
        text = opening + _repeated(unit, LONG) + closing
        for name, redactor in redactors.items():
            peak = _peak_bytes(lambda t: redactor(t, ()), text)
            if peak > BYTES_PER_CHARACTER * len(text):
                hungry.append(f"{name} on {opening!r} + {unit!r} repeated: {peak / len(text):.0f} bytes per character")
                if stop_after is not None and len(hungry) >= stop_after:
                    return hungry
    return hungry


@pytest.mark.parametrize("name", sorted(HERE))
def test_no_redactor_needs_memory_for_each_character_of_a_value(name: str) -> None:
    hungry = _memory_hungry({name: HERE[name]}, _units(), stop_after=10)
    listed = "\n  ".join(hungry)
    assert not hungry, (
        f"{len(hungry)} values (or more) make a redactor's memory grow faster than its input:\n  {listed}"
    )


def _backtracking(pattern: re.Pattern[str]) -> re.Pattern[str]:
    """``pattern`` with its possessive repeats made greedy again, as round six had them."""
    assert "*+" in pattern.pattern
    return re.compile(pattern.pattern.replace("*+", "*"), pattern.flags)


def test_the_memory_gate_tells_round_six_s_backtracking_repeats(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round six's repeats kept backtracking state for each character of a quoted value or a list. The gate's own
    loop must find that in the scrubber and in the name rule the other redactors share."""
    monkeypatch.setattr(scrub, "_ASSIGNMENT_RE", _backtracking(scrub._ASSIGNMENT_RE))
    names = [index for index, (_, replace) in enumerate(redaction._PATTERNS) if replace is redaction._keep_quotes]
    assert len(names) == 1
    patterns = list(redaction._PATTERNS)
    patterns[names[0]] = (_backtracking(patterns[names[0]][0]), redaction._keep_quotes)
    monkeypatch.setattr(redaction, "_PATTERNS", tuple(patterns))
    for name in ("scrub_output", "redact_secrets"):
        assert _memory_hungry({name: HERE[name]}, _units(), stop_after=1), (
            f"the memory gate passes {name} with round six's backtracking repeats"
        )


MIB = 1 << 20


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("scrub_output", '{"token": "' + "a" * MIB + '"}'),
        ("scrub_output", "password=[" + "'a', " * (MIB // 5) + "]"),
        ("redact_secrets", '{"input_tokens": [' + "123, " * (MIB // 5) + "]}"),
    ],
    ids=["scrub, a quoted value", "scrub, a list", "secrets, a list of numbers"],
)
def test_one_long_value_under_a_secret_name_fits_in_memory(name: str, text: str) -> None:
    """One MiB of a value under a secret name, which the runner scrubs and an event may carry, within the cap."""
    try:
        peak = _peak_bytes(lambda t: HERE[name](t, ()), text)
    except MemoryError:
        pytest.fail(f"{name} ran out of the test's memory cap on one MiB of a value")
    assert peak <= BYTES_PER_CHARACTER * len(text), f"{name} took {peak / len(text):.0f} bytes per character"
