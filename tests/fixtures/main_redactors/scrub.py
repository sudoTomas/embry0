# A frozen copy of main's embry0/workflows/verification/scrub.py, as of 0314ef43b, for the differential leak test
# (tests/unit/safety/test_redaction_gates.py), reading the frozen redactor beside it. Never edit it to make that
# test pass. Replace it whole, from main, when main's redactors are to be the new floor.
"""Redact secrets from a test command's output before it is stored (#299).

``output_tail`` is unreviewed text produced inside the sandbox, whose
environment holds ``XAI_API_KEY``, the Claude OAuth token, the proxy bearer
and per-owner forge tokens. A target that runs ``env``, ``set -x``, or a
framework that dumps its config on failure would otherwise write them to
``job_verifications.report`` and to a deliverable the API serves.

Same default-deny spirit as ``DockerClient._scrub_cmd_for_log``, one level
down: that one knows the argv it built, this one only sees text, so it
redacts on two signals — an assignment whose NAME looks secret, and a value
whose SHAPE is a known credential. Line structure is preserved so the text
still reads as a test log.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from tests.fixtures.main_redactors.redaction import PRIVATE_KEY_BLOCK, _scrub_order, redact_token_shapes
from tests.fixtures.main_redactors.redaction import REDACTED as REDACTED

# A name means "this value is a credential" when its LAST underscore-delimited
# word is one of these — so API_KEY, GITHUB_TOKEN and embry0_secret_key match
# while PATH, NODE_ENV and a log line reading "api_key_missing: ..." do not.
# A `__OWNER` suffix (GITHUB_TOKEN__ACME) may follow that word.
_SECRET_WORDS = ("token", "secret", "password", "passwd", "credential", "credentials", "auth", "key", "apikey")
_SECRET_WORD = "|".join(sorted((re.escape(word) for word in _SECRET_WORDS), key=len, reverse=True))
_SECRET_NAME = rf"(?=[A-Za-z_])(?:[A-Za-z0-9_]*_)?(?:{_SECRET_WORD})(?:__[A-Za-z0-9_]+)?(?![A-Za-z0-9_])"

# `KEY=value`, `KEY: value`, `KEY => value`, `"key": "value"`, optionally quoted, optionally behind `declare -x`, with a
# secret name only. A name that is no secret is never matched, so it takes no text: matched and handed back, the
# value of "msg" or "stdout" was passed over, and a `password=` inside it was never read (#826). Tried only where a
# word starts, past any digits it starts with (group 1, kept): tried from every character of a long word, the name
# ran to the word's end from each and the line took time quadratic in its length (a 40,000-character word, about
# 10 s). The name is an atomic group: it always ends at its word's end, and without the group a word of owner
# suffixes ("key__key__...") was retried from each "__" when no separator followed, quadratic again.
#
# Two kinds of separator, each kept with the space around it, and each with its own value (groups 3 and 4, or 5
# and 6):
# - "=" and ": " after a bare name, as a shell, an env file or YAML writes them, and "=>" with no space after it,
#   which is "=" and a value that starts with ">" (DB_PASSWORD=>x9...): a list or a tuple, a quoted value with a
#   prefix or without (b'...'), or a word. A quoted value the word goes on past ("ab"c:d...) is taken with the rest
#   of its word, as a word is, up to an assignment in it: a value that starts with a quote is a password's as often as
#   a quoted one. Tried first, so the arrow below is the one with a space after it;
# - "=>", or a quote then ":" or "=>" after a quoted name, as JSON, a Python repr, Ruby and PHP write them (the quote
#   may be escaped, as in JSON inside a string): a quoted value with a prefix or without, a quoted value whose quotes
#   are escaped, or a list or a tuple of strings and scalars, each where its word ends; a quoted value the word goes
#   on past, with the rest of its word up to an assignment, unless it is the next quoted name; or a scalar that stops
#   at "," "}" "]" ")" or an assignment and never starts an object, which is left whole and its own names read in
#   turn.
# A quoted value runs to the quote that ends it, past escaped ones. A value is matched whole or not at all, so the
# output never shows the marker with the secret still after it.
#
# The repeats inside a value are possessive ("*+"): each turn's alternatives start with different characters, so a
# repeat never gives a turn back, and one that might kept the state to do so for every turn, about 300 bytes for each
# character of one long value (a 1 MiB quoted value took 296 MB).
_QUOTED = r"""(?:"(?:[^"\\]|\\.)*+"|'(?:[^'\\]|\\.)*+')"""
_PREFIXED = rf"""[bBrRuUfF]{{1,2}}{_QUOTED}"""
# A quoted value read as main read it, to the next quote of its kind: after a bare name, the fallback for the
# reading above, so a quoted value there is never shorter than main's.
_MAINS_QUOTED = r"""(?:"[^"]*"|'[^']*')"""
# A quoted value of JSON inside a string. Each character is a plain one, an escape of the outer string (a backslash
# and one character that is no quote, as the outer "é"), or an escape of the inner string (two backslashes and
# one character of the outer string, as an inner "\n" or "\""), so the value ends only at a backslash-quote that
# is no inner escape.
_ESCAPED = r"""\\"(?:\\\\(?:\\.|[^"\\])|\\[^"\\]|[^"\\])*+\\\""""
# A list or a tuple. Outside a string a backslash takes the next character with it, and a backslash-quote ends the
# scan: read as a quote opening a string, it opened one no later quote could close, and each name before a "[" then
# scanned to the line's end, quadratic in the line (a Docker json-file line of JSON lists, 260 s at 1.1 MiB).
_SEQUENCE = rf"""[\[(](?:{_QUOTED}|\\[^"']|[^\[\](){{}}"'\\])*+[\])]"""
# A list, a tuple, a prefixed literal or a quoted value counts only where its word ends: "[Ab3]x9..." is a password
# that starts with a bracket, and taking "[Ab3]" left the rest after the marker. After a quoted name (JSON, a repr) a
# separator or a closing bracket follows it; after a bare name (an env line), where a word runs to the next space,
# only closing brackets and separators then a space or the line's end do, so "(];#x9..." and "[ab]}cd" stay one word.
# After a bare name those closing brackets and separators go with a list, a tuple or a prefixed literal, as main's word
# took them: they may be the secret's own ([ab]]]]]).
_WORD_ENDS = r"""(?![^\s,;)\]}])"""
_BARE_WORD_ENDS = r"""(?=[),;\]}>]*(?:\s|$))"""
_BARE_CLOSERS = r"""[),;\]}>]*(?=\s|$)"""
# Where an assignment starts: a secret name where a word starts, then its separator. The rest of a word after a quoted
# value stops there, or at the one "," ";" or "&" before it, so the name stays for the rule to read with its value,
# which may stand after a space (PASSWORD="ab";TOKEN= x9...): taken with the word, that value was left behind. Only a
# word's start is tried, so each word is read once. A word starts after anything but an ASCII letter, digit or
# underscore, matched with case (?-i:...), as main's rule has it.
_ASSIGNED = rf"""(?<!(?-i:[A-Za-z0-9_]))[0-9]*(?>{_SECRET_NAME})(?:\s*(?:=|:\s)|\\?["']\s*(?:=>|:))"""
# Where the string a line of JSON or a repr holds ends: up to 16 quotes, each after up to 4 backslashes, closing
# brackets, separators and escaped line breaks, then a space, the line's end, or the next key of compact JSON
# (,"key":). The rest of a word after a quoted value stops there, so it never takes the closing '"}' of the string
# around it ({"cmd": "export TOKEN='abc'"}). Each part is bounded, so a long run of them is read a few characters at a
# time, never to its end from each place in it.
_STRING_END = (
    r"""(?:\\{0,4}["']|[)\]}>,;]|\\[nrt]){1,16}"""
    r"""(?:\s|$|(?:(?<=[,{\[]["'])|(?<=[,{\[]\\["']))[\w$.\-]{1,64}\\?["']\s*:)"""
)
# A quoted value read past escaped quotes, as _QUOTED reads it, that stops at the next assignment: after a bare name,
# main's reading takes over there.
_QUOTED_TO_NAME = rf"""(?:"(?:(?!{_ASSIGNED})(?:[^"\\]|\\.))*+"|'(?:(?!{_ASSIGNED})(?:[^'\\]|\\.))*+')"""
# A list, a tuple or a prefixed literal after a bare name, whose quoted parts stop at the next assignment too.
_BARE_SEQUENCE = rf"""[\[(](?:{_QUOTED_TO_NAME}|\\[^"']|[^\[\](){{}}"'\\])*+[\])]"""
_BARE_PREFIXED = rf"""[bBrRuUfF]{{1,2}}{_QUOTED_TO_NAME}"""
# A quoted secret name with its separator after it: the next name, never a value ("token": "password": x9...).
_NAMED_QUOTE = rf"""\\?["'](?>{_SECRET_NAME})\\?["']\s*(?:=>|:)"""
# A scalar after a quoted name: a number, true, null or a word, up to the next space, separator or closing bracket.
# It never starts with a quote or an opening bracket, but may hold either past its first character: a word that runs
# into one goes whole. It stops where an assignment starts in it and never starts at one, so the assignment is read
# with all of its own value, which may run on past the scalar's end ("password": auth=(x9}...: the scalar stopped at
# the "}" and the rest stayed).
_SCALAR = rf"""(?>(?!{_ASSIGNED})[^\s,{{}}\[\]()"'](?:(?![,;&]?{_ASSIGNED})[^\s,}}\])])*+)"""
_ASSIGNMENT_RE = re.compile(
    rf"""(?i)(?<!(?-i:[A-Za-z0-9_]))([0-9]*)((?>{_SECRET_NAME}))"""
    rf"""(?:(\s*(?:=(?!>\s)|:\s)\s*)((?:{_BARE_SEQUENCE}|{_BARE_PREFIXED}){_BARE_CLOSERS}|{_QUOTED_TO_NAME}{_BARE_WORD_ENDS}"""
    rf"""|(?:{_QUOTED_TO_NAME}|{_MAINS_QUOTED})(?:(?![,;&]?{_ASSIGNED})(?!{_STRING_END})\S)*+|\S+)"""
    rf"""|(\s*(?:=>|\\?["']\s*(?:=>|:))\s*)"""
    rf"""((?:{_PREFIXED}|{_SEQUENCE}|{_QUOTED}|{_ESCAPED}){_WORD_ENDS}"""
    rf"""|(?!{_NAMED_QUOTE})(?:{_QUOTED}|{_ESCAPED})(?:(?![,;&]?{_ASSIGNED})\S)*+|{_SCALAR}))"""
)
_PREFIX_RE = re.compile(r"""([bBrRuUfF]{1,2})(["'])""")
_PREFIXED_RE = re.compile(_PREFIXED)
_SEQUENCE_RE = re.compile(_SEQUENCE)
#: An empty string whose quotes are escaped, as in JSON inside a string: {\"password\": \"\"}.
_ESCAPED_EMPTY = re.compile(r"""(\\+)(["'])\1\2""")
#: The line breaks str.splitlines() splits at (group 1), or a run of anything else: a known value's lines.
_LINE_BREAK = re.compile(r"(\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029])|[^\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+")
#: The most passes of the assignment rule over one line (see _redact_assignments).
_ASSIGNMENT_PASSES = 8
# Credential shapes that are secret wherever they appear, named or not, come from the one set of token rules
# (``embry0.safety.redaction.redact_token_shapes``, #57): a token glued to the word before it included. Only the
# bearer rule is this scrubber's own, kept narrower than the redactor's ("Basic" in a test log is a word). It runs after
# the assignments, as main's did, and reads a marker inside a token as part of it: an assignment inside one (Bearer
# x9=password=...) took the token's tail, and what was left was too short to count as a token on its own.
_BEARER_RE = re.compile(r"\bBearer\s+((?:[A-Za-z0-9._~+/=-]|" + re.escape(REDACTED) + r")++)")


def _redact_bearer(match: re.Match[str]) -> str:
    """A bearer token of 16 characters or more, a marker inside it counted as its own characters."""
    return REDACTED if len(match.group(1)) >= 16 else match.group(0)


def _redact_private_keys(text: str) -> str:
    """Every line of a PEM private key block as ``REDACTED``, so the output keeps its lines (#57): the BEGIN line
    alone was redacted, and the key's body lines stayed readable."""
    return PRIVATE_KEY_BLOCK.sub(lambda m: "\n".join(REDACTED for _ in m.group(0).splitlines()), text)


def _redact_assignments(line: str) -> str:
    def replace(match: re.Match[str]) -> str:
        digits, name = match.group(1), match.group(2)
        structured = match.group(5) is not None  # "=>", or a quoted name: JSON, a Python repr, Ruby, PHP
        sep, value = (match.group(5), match.group(6)) if structured else (match.group(3), match.group(4))
        # The quote a marker that stands alone takes after a quoted name, escaped as the name's is, so JSON stays JSON.
        mark = next((c for c in sep if c in "'\""), "") if structured else ""
        named = f"\\{mark}" if mark and sep.lstrip().startswith("\\") else mark
        # A list or a tuple keeps its brackets only when the value is one whole, opened and closed by a pair: a word
        # that merely starts and ends with a bracket ("(x9(...)", "[x9...)") is a word, and its brackets are the
        # secret's characters.
        if value[:1] + value[-1:] in ("[]", "()") and _SEQUENCE_RE.fullmatch(value):
            inner = value[1:-1]
            if not inner.strip(" \t\"',"):
                # After a quoted name an empty list holds nothing. After a bare name brackets, quotes and commas alone
                # may be the secret's own, and the whole value goes, as main's word did.
                return match.group(0) if structured else f"{digits}{name}{sep}{REDACTED}"
            quote = next((c for c in inner if c in "'\""), "") or named
            return f"{digits}{name}{sep}{value[0]}{quote}{REDACTED}{quote}{value[-1]}"
        # Empty: quotes alone, as main read it, or after a quoted name an empty string whose quotes are escaped, as in
        # JSON inside a string. A backslash is otherwise a character of the value, which main took (KEY=\\\" x9...).
        if not value.strip("\"'") or (structured and _ESCAPED_EMPTY.fullmatch(value)):
            return match.group(0)
        # A string literal's prefix stays only on a whole literal (b'...'): a word that merely starts like one (RR'x9...)
        # is a word, and its first characters are the secret's.
        prefix = _PREFIX_RE.match(value) if _PREFIXED_RE.fullmatch(value) else None
        if prefix:
            return f"{digits}{name}{sep}{prefix.group(1)}{prefix.group(2)}{REDACTED}{prefix.group(2)}"
        # Quotes escaped, as in JSON inside a string, after a quoted name. After a bare name the marker takes a plain
        # quote only, as main's did: an escaped one stood beside the rest of the line as if it were the value's.
        if structured and value.startswith('\\"'):
            quote = '\\"'
        elif value[:1] in ("'", '"'):
            quote = value[0]
        else:
            quote = named  # a number, true or null after a quoted name; nothing after a bare name
        return f"{digits}{name}{sep}{quote}{REDACTED}{quote}"

    # A value can hold an assignment that is read first, and the value around it reads differently once that one is
    # redacted ("token": [auth=( ...). So the rule runs again until nothing changes: the scrubber's output is the
    # same however often it runs. A line takes at most two changing passes in practice.
    for _ in range(_ASSIGNMENT_PASSES):
        scrubbed = _ASSIGNMENT_RE.sub(replace, line)
        if scrubbed == line:
            break
        line = scrubbed
    return line


def scrub_output(text: str, known_values: Iterable[str] = ()) -> str:
    """Return ``text`` with credential-looking values replaced.

    Conservative on both sides: it never drops or reorders lines (the result
    is still a readable log, and the parser runs on the raw text before
    this), and it redacts the whole value rather than part of it.

    ``known_values`` are secrets known by value — the credential registry's
    plaintexts (spec 2026-09-29 §5), which have no recognisable shape. They
    are replaced verbatim, longest first so a value never survives as the
    tail of a shorter one's redaction, over the whole text, so a value that
    spans lines goes too, with a marker for each of its lines.
    """
    if not text:
        return text
    values = sorted({v for v in known_values if v}, key=_scrub_order)
    # The known values go over the whole text, since one may span lines. Each line of a value becomes a marker, so the
    # output keeps its lines.
    for value in values:
        text = text.replace(value, _LINE_BREAK.sub(lambda m: m.group(1) or REDACTED, value))
    lines = []
    for line in _redact_private_keys(text).splitlines():
        scrubbed = _redact_assignments(line)
        scrubbed = redact_token_shapes(_BEARER_RE.sub(_redact_bearer, scrubbed))
        lines.append(scrubbed)
    return "\n".join(lines)
