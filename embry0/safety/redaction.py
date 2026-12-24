"""Free-text redaction: the one redactor for secrets and personal data (#294).

Two entry points over one rule set, because the two sinks carry different risks:

- :func:`redact_secrets` — DIAGNOSTICS (agent stderr tails, runner error
  fields) stored in embry0's own database. Secrets only: a path, a digest or a
  request id is what makes a diagnostic useful, and those stay readable.
- :func:`redact_log_text` — LOG LINES and anything else sent to a third-party
  model provider or filed in a tracker: the watcher's briefing, context-proxy
  results, the evidence and review prompts, the watcher's draft tickets. The
  secret rules plus e-mail addresses, any long opaque run, and the operator's
  configured payload fields (:func:`register_redacted_fields`). Deliberately
  over-eager — a redacted commit SHA costs a reader little, a leaked key costs
  a rotation.

``docker_client._scrub_cmd_for_log`` covers ARGV (``-e KEY=VAL`` values and
the ``--config`` payload). Agent stderr is free text — a traceback, a CLI
error, a curl dump — so it needs a text scrubber: nothing covered tokens or
auth headers before #281.

Default-deny where the shape allows it: any ``KEY=value`` / ``"key": "value"``
whose key NAME looks secret is redacted whatever the value looks like, the way
the argv scrubber treats every ``-e`` value. Known token formats and the
process's own secret env values are redacted wherever they appear.

Regex-based and therefore NOT a guarantee: callers still bound what they pass
on. Every repetition that can meet attacker-sized input is bounded or anchored
so matching stays linear — callers run this in the event loop on log text they
do not control.

Pure and dependency-free: this module is baked into the sandbox images and
copied into the proxy image (``infra/Dockerfile.proxy``).
"""

from __future__ import annotations

import bisect
import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

REDACTED = "***REDACTED***"
#: What an e-mail address becomes. The same placeholder the log-signature
#: normaliser uses, so a redacted line and its template read alike.
EMAIL_PLACEHOLDER = "<email>"

# Storing a diagnostic tail must never become a way to store a log.
STDERR_TAIL_MAX_BYTES = 8 * 1024

# A key NAME: the secret word anywhere in one identifier. The match may start
# only where an identifier starts (the lookbehind) and the runs around the word
# are bounded. Unanchored and unbounded, as it was, the engine retried every
# position of a long dotted run against every split of it: 10 KB of "a.a.a…"
# took 6.5 s and 20 KB took 38 s (#294, measured on the previous pattern).
_SECRET_KEY_NAME = (
    r"(?<![A-Za-z0-9_.\-])[A-Za-z0-9_.\-]{0,64}?"
    r"(?:token|secret|passw(?:or)?d|pwd|api[_\-]?key|apikey|access[_\-]?key|credential|"
    r"private[_\-]?key|authorization|cookie|session[_\-]?(?:key|id)|signature)[A-Za-z0-9_.\-]{0,64}"
)


#: A string literal's prefix and quote: b'...', r"...".
_STRING_PREFIX = re.compile(r"""([bBrRuUfF]{1,2})(["'])""")
#: A list, a tuple or a string literal with a prefix (Django's QueryDict, parse_qs, b'...'). The repeats in a list and
#: a tuple are possessive: one that could give back its turns kept the state to do so for each, about 200 bytes for
#: each character of a long list.
#: A quoted part of a list, a tuple or a literal: it stops at the next secret name and its separator, and its repeats
#: are possessive, as the list's are.
_LISTED_PART = rf""""(?:(?!{_SECRET_KEY_NAME}["']?\s*(?:=>|[:=]))[^"\n])*+"|'(?:(?!{_SECRET_KEY_NAME}["']?\s*(?:=>|[:=]))[^'\n])*+'"""
_LISTED = (
    rf"""(?:\[(?:{_LISTED_PART}|[^\[\]"'\n])*+\]|\((?:{_LISTED_PART}|[^()"'\n])*+\)"""
    rf"""|[bBrRuUfF]{{1,2}}(?:{_LISTED_PART}))"""
)
#: A word value. It stops at an escaped line break or tab (\n, \r, \t) where a secret name and its separator start,
#: as the name rule reads them, and a quote, or a space and then a value, follows the separator: in a JSON-escaped log
#: line ("token => abc\npassword: x9...") the name after the escape starts the next assignment, read with its own
#: value. A secret name and its separator after the space start an assignment, not a value, so there the word goes on,
#: as it does where more of the word follows the separator. Its repeats are possessive, as the list's are.
_WORD = (
    rf"""(?:(?!\\(?=[nrt]){_SECRET_KEY_NAME}["']?\s*(?:=>|[:=])"""
    rf"""(?=["']|\s++(?!["']?{_SECRET_KEY_NAME}["']?\s*(?:=>|[:=]))[^\s,;&]))[^\s,;&"'])++"""
)
#: A quoted value. A quoted secret name with its own separator after it (token=>"password": x9...) is taken with the
#: value after it, as one value, so both go.
_QUOTED_VALUE = (
    rf""""(?!{_SECRET_KEY_NAME}"\s*(?:=>|[:=]))[^"\n]*"|'(?!{_SECRET_KEY_NAME}'\s*(?:=>|[:=]))[^'\n]*'"""
    rf"""|(?:["']{_SECRET_KEY_NAME}["']\s*(?:=>|[:=])\s*)++(?:{_LISTED}[)\]}}>]*(?=[\s,;&]|$)|"[^"\n]*"|'[^'\n]*'|{_WORD})?"""
)
#: The end of a quoted name's prefix: the name's closing quote, then the separator. A quote before the name alone is
#: no quoted name's: it may open the string the assignment stands in ({"cmd": "DB_PASSWORD=[x] ./run.sh"}).
_QUOTED_NAME_END = re.compile(r"""["']\s*(?:=>|[:=])\s*$""")


def _keep_quotes(match: re.Match[str]) -> str:
    """``key=<value>`` -> ``key=REDACTED``, keeping a quoted value's quotes so
    a JSON line still reads as JSON. After a quoted name (JSON, a repr), a
    list's or a tuple's brackets and a string literal's prefix (b'...') are
    kept too, where the rule read one (its group 3): a word such as "(]]" is a
    word, and keeping its brackets made the next pass read it differently.
    After a bare name (an env line) the whole value goes, brackets and all,
    since there they may be the secret's own characters."""
    prefix, value = match.group(1), match.group(2)
    listed = match.group(3) if match.re.groups >= 3 else None
    if listed is not None:
        # The value is the list or the literal and the closing brackets after it, up to a separator.
        if not _QUOTED_NAME_END.search(prefix):
            return f"{prefix}{REDACTED}"
        closers = value[len(listed) :]
        literal = _STRING_PREFIX.match(listed)
        if literal:
            return f"{prefix}{literal.group(1)}{literal.group(2)}{REDACTED}{literal.group(2)}{closers}"
        inner = listed[1:-1]
        if not inner.strip(" \t\"',"):
            return match.group(0)  # an empty list holds nothing
        # The marker takes a string's quote, or the name's when the list holds none ([true] after "token":).
        mark = next((c for c in inner if c in "'\""), "") or next((c for c in prefix if c in "'\""), "")
        return f"{prefix}{listed[0]}{mark}{REDACTED}{mark}{listed[-1]}{closers}"
    if value[:1] in "\"'":
        return f"{prefix}{value[0]}{REDACTED}{value[0]}"
    return f"{prefix}{REDACTED}"


_Replacement = str | Callable[[re.Match[str]], str]

#: A private key block, across its lines: a PEM one (its BEGIN line names an RSA, EC, OPENSSH or other PRIVATE KEY)
#: or an OpenPGP one (a PGP PRIVATE KEY BLOCK, or a PGP SECRET KEY BLOCK, as older tools name it). One with no END
#: line runs to the end of the text.
_PRIVATE_KEY_LABEL = r"(?:[A-Z ]*PRIVATE KEY(?: BLOCK)?|PGP SECRET KEY BLOCK)"
PRIVATE_KEY_BLOCK = re.compile(
    rf"-----BEGIN {_PRIVATE_KEY_LABEL}-----.*?(?:-----END {_PRIVATE_KEY_LABEL}-----|\Z)", re.DOTALL
)

# A JWT, in two rules. One may start only where a run of base64url characters starts (after a space, a quote,
# a dot or the text's start), so it reads each run once and needs no bound: a header carrying a certificate
# chain (x5c) or a long key id, or a payload of many claims, is redacted whole. The other (``_JWT``) takes a
# start inside a run, glued to a word or after a hyphen, and bounds its header to 1,024 base64url characters.
# Unbounded there, the first segment's class (which takes "-") ran to the end of a run like "-eyJ-eyJ-eyJ..."
# from every start in it: quadratic, about 5 s for 200 KB. The header's bound alone keeps it linear: a later
# part is read only from the starts at most 1,024 characters before it, so its payload needs none.
# Both take a JWE in compact form too, five parts, header.key.iv.ciphertext.tag, whose key part is empty when
# the content key is the shared one ("alg": "dir", as an Auth.js session cookie is): the second part may be
# empty, and up to two more parts follow the third. No part holds a ".", so each ends where the next begins and
# the optional parts add no backtracking.
_JWE_TAIL = r"(?:\.[A-Za-z0-9_\-]{8,}){0,2}"
_JWT_AT_RUN_START = rf"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{{8,}}\.[A-Za-z0-9_\-]*\.[A-Za-z0-9_\-]{{8,}}{_JWE_TAIL}"
_JWT = rf"eyJ[A-Za-z0-9_\-]{{8,1024}}\.[A-Za-z0-9_\-]*\.[A-Za-z0-9_\-]{{8,}}{_JWE_TAIL}"

#: Known token formats, wherever they turn up: the rules :func:`redact_token_shapes` applies alone, for a redactor
#: that keeps its own rules for names (the verification scrubber, #299).
_TOKEN_SHAPES: tuple[tuple[re.Pattern[str], _Replacement], ...] = (
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), REDACTED),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"), REDACTED),
    (re.compile(r"\b(?:sk|xai|rk)-[A-Za-z0-9_\-]{12,}"), REDACTED),
    (re.compile(r"\blin_(?:api|oauth)_[A-Za-z0-9]{16,}"), REDACTED),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), REDACTED),
    # A Stripe secret or restricted key, live or test (#826): "sk_live_", "rk_test_" and their kin, then 20 or more
    # letters and digits (24 in older keys, 99 in newer ones), holding a digit. A name made of words holds none
    # ("sk_test_" and then "parsesConfigFromTheEnvironment"), and the verification scrubber reads test names. A key
    # of 99 random letters and digits always holds one in practice; one of 24 holds none about once in 70
    # ((52/62)**24), and only such a key is left to the name rules. A publishable key ("pk_live_") is public.
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_(?=[A-Za-z0-9]{0,255}[0-9])[A-Za-z0-9]{20,}"), REDACTED),
    # A Google API key: "AIza" and exactly 35 more characters, holding a digit, so a name made of words is left
    # alone ("AIza" and then "ConfigurationHandlerForTheQueueXYZW"). Keys begin "AIzaSy", so 33 of the 35 are random,
    # and they hold no digit about once in 270 ((54/64)**33).
    # Matched glued to a word too: the digit and the exact length are its shape.
    (re.compile(r"AIza(?=[A-Za-z0-9_\-]{0,34}[0-9])[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])"), REDACTED),
    # An npm token: "npm_" and exactly 36 letters and digits. npm's own variables ("npm_config_registry",
    # "npm_package_version") hold an underscore within those 36.
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"), REDACTED),
    # A Slack app-level token, in its four parts: "xapp-1-A0123456789-1234567890123-<secret>". The shape is its own,
    # so it is matched glued to a word too; "xapp-production-server-01" is not it.
    (re.compile(r"xapp-[0-9]{1,4}-[A-Za-z0-9]{6,64}-[0-9]{6,64}-[A-Za-z0-9]{16,}"), REDACTED),
    # An AWS secret access key: 40 characters of base64 after an AWS secret name or flag ("aws_secret_access_key",
    # "--aws-secret-access-key", "SecretAccessKey", "AWS_SECRET_KEY"), whatever separates them: "=", ":", "=>", ",",
    # "|", spaces, quotes, the escaped quotes of JSON inside a string, a line break before an indented value, after
    # one of those or not, or the ">" that ends an XML tag, straight after the name (STS answers
    # "<SecretAccessKey>...", which botocore's debug log prints; a ">" after a space is a shell's redirect). No
    # format puts a value at column 0 under its name. A commit hash is 40 characters too, so the name is what tells
    # them apart. The name and what separates it stay, so the line still reads. Each run of spaces is bounded, so a
    # name is read at most about 800 characters on.
    (
        re.compile(
            r"(?i)((?<![A-Za-z0-9])(?:aws[_\-]?secret[_\-]?(?:access[_\-]?)?key|secret[_\-]?access[_\-]?key)"
            r"(?:\\{0,2}[\"'])?"
            r"(?:[ \t]{0,256}(?:=>|[:=,|])[ \t]{0,256}(?:\r?\n[ \t]{1,256})?"
            r"|>|[ \t]{1,256}|[ \t]{0,256}\r?\n[ \t]{1,256})"
            r"(?:\\{0,2}[\"'])?)"
            r"[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"
        ),
        rf"\1{REDACTED}",
    ),
    # An AWS key id: its 20 characters. Glued to a lowercase word or a "_" on its right ("...MNOP2key",
    # "...MNOP2_x"), it is matched when its 16 hold a digit, as nearly every key id's do (they are base32): an
    # uppercase word of 20 letters glued to a lowercase one ("ASIAN" and "DEVELOPMENTBANKreports" as one word) is
    # left alone.
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)(?=[A-Z]{0,15}[0-9])[0-9A-Z]{16}(?=[a-z_])"), REDACTED),
    # Telegram bot tokens, bare or inside a Bot API URL (".../bot<id>:<secret>/").
    (re.compile(r"(?<![0-9])[0-9]{6,12}:[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])"), REDACTED),
    # One glued to a short word after it ("...:AAH...xyz"): its secret's 35 characters, when they begin "AA" and
    # hold a lowercase letter, as a bot token's secret does, and what follows them runs at most 16 more
    # characters, none of them "+", "/" or "=". Base64 or hex after "<digits>:" (an SSH key blob, a payload with
    # leading zero bytes, "<epoch>:<data>" in a log) runs on past that, or is uppercase only, and is left alone.
    (
        re.compile(
            r"(?<![0-9])[0-9]{6,12}:AA(?=[A-Za-z0-9_\-]{0,32}[a-z])[A-Za-z0-9_\-]{33}"
            r"(?=[A-Za-z0-9_\-]{1,16}(?![A-Za-z0-9_\-+/=]))"
        ),
        REDACTED,
    ),
    # A Slack incoming-webhook URL is its own credential: the path is the secret.
    (re.compile(r"(hooks\.slack\.com/(?:services|workflows|triggers)/)[A-Za-z0-9/_\-]{1,256}"), rf"\1{REDACTED}"),
    (re.compile(_JWT_AT_RUN_START), REDACTED),
    (re.compile(rf"\b{_JWT}"), REDACTED),
    # A token glued to the word character before it (#57): "nghp_...", "keyglpat-...", "令牌ghp_...". No word
    # boundary precedes its prefix there, so the rules above never match it. The lookbehind is \w, as \b's is: a
    # letter of any script. Each glued rule takes only its token's own shape, so an identifier that merely holds a
    # prefix is left alone ("berlin_api_...", "task-...", "thighs_...", "helpdesk-admin-panel-settings",
    # "test_github_pat_with_no_owner_is_refused"):
    # - a GitHub token: its exact 36 characters, then no letter or digit; or, glued on both sides too, 36
    #   characters holding a digit;
    # - github_pat_, sk-ant-/-proj-/-svcacct-/-admin-/-or-v1-: 40 or more characters, holding a digit;
    # - glpat-: 20 or more; xai-, lin_api_/lin_oauth_: 40 or more; xox?-: 10 or more; a JWT: its own shape;
    # - a Stripe key: after a "_", a digit or a letter of another script, not an ASCII letter ("framework_test_...",
    #   "network_test_...", "task_live_..." end in "rk" or "sk"), or after an escape that ends in one (a backslash and
    #   a letter, as JSON's "\n" and "\b"; "\x", "\u" or "\U" and their hex digits; a URL's "%3D"), then 24 or
    #   more, holding a digit; an npm token: its exact 36, holding a digit. A Google API key's rule above takes it
    #   glued already.
    # Not matched glued: a bare "sk-" or "rk-" ("disk-...", "network-..."), a Stripe key after an ASCII letter, and an
    # AWS key id ("ASIA..." inside an uppercase word).
    (
        re.compile(
            r"(?<=\w)(?:gh[pousr]_(?:[A-Za-z0-9]{36}(?![A-Za-z0-9])|(?=[A-Za-z0-9]{0,35}[0-9])[A-Za-z0-9]{36})"
            r"|github_pat_(?=[A-Za-z0-9_]{0,255}[0-9])[A-Za-z0-9_]{40,})"
        ),
        REDACTED,
    ),
    (re.compile(r"(?<=\w)glpat-[A-Za-z0-9_\-]{20,}"), REDACTED),
    (
        re.compile(
            r"(?<=\w)(?:sk-(?:ant|proj|svcacct|admin|or-v1)-(?=[A-Za-z0-9_\-]{0,255}[0-9])[A-Za-z0-9_\-]{40,}"
            r"|xai-[A-Za-z0-9]{40,})"
        ),
        REDACTED,
    ),
    (re.compile(r"(?<=\w)lin_(?:api|oauth)_[A-Za-z0-9]{40,}"), REDACTED),
    (re.compile(r"(?<=\w)xox[abprs]-[A-Za-z0-9\-]{10,}"), REDACTED),
    (re.compile(rf"(?<=\w){_JWT}"), REDACTED),
    (
        re.compile(
            r"(?:(?<=[^\WA-Za-z])|(?<=\\[A-Za-z])|(?<=%[0-9A-Fa-f]{2})|(?<=\\x[0-9A-Fa-f]{2})"
            r"|(?<=\\u[0-9A-Fa-f]{4})|(?<=\\U[0-9A-Fa-f]{8}))"
            r"(?:sk|rk)_(?:live|test)_(?=[A-Za-z0-9]{0,255}[0-9])[A-Za-z0-9]{24,}"
        ),
        REDACTED,
    ),
    (re.compile(r"(?<=\w)npm_(?=[A-Za-z0-9]{0,35}[0-9])[A-Za-z0-9]{36}(?![A-Za-z0-9])"), REDACTED),
)

_PATTERNS: tuple[tuple[re.Pattern[str], _Replacement], ...] = (
    # PEM blocks first — they span lines.
    (PRIVATE_KEY_BLOCK, REDACTED),
    # The runner's --config payload carries prompts and per-sandbox bearers.
    (re.compile(r"(--config(?:-json)?[= ]+)[^\n]+"), rf"\1{REDACTED}"),
    # HTTP auth headers, any scheme: "Authorization: Bearer x", "x-api-key: y".
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization|x-api-key|x-auth-token|private-token|cookie|set-cookie)(\s*[:=]\s*)[^\r\n]+"
        ),
        rf"\1\2{REDACTED}",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}"), rf"\1 {REDACTED}"),
    # Credentials in a URL: scheme://user:pass@host, the user possibly empty
    # (redis://:pass@host, #826). Every repetition is
    # BOUNDED: with an open-ended scheme class the engine rescans the whole
    # remaining text from each starting position looking for "://", which is
    # quadratic — a 200 KiB unbroken word (a base64 blob in a traceback is
    # exactly that) took 16s. A scheme is a handful of characters and neither
    # a userinfo nor a password runs to 256.
    (re.compile(r"([A-Za-z][A-Za-z0-9+.\-]{0,31}://)[^/\s:@]{0,256}:[^/\s@]{1,256}@"), rf"\1{REDACTED}@"),
    # KEY=value / KEY: value / "key": "value" / key => value with a secret-looking key name. "=>" is one
    # separator: read as "=", its ">" was taken for the value and the value after it stayed (#826). A list, a tuple
    # or a string literal with a prefix (Django's QueryDict, parse_qs, b'...') is taken whole when the word ends with
    # it, with only closing brackets (a repr's ">" too) and then a separator or the line's end after it: read as a
    # word, only its "[" or "b" went, and the marker stood before the secret (#826). A word that only starts with
    # one ("[Ab3]x9...", "[ab]}cd", a password that begins with a bracket) is a word, taken as main takes it. The
    # closing brackets go with the value after a bare name (an env line), where they may be the secret's own.
    (
        re.compile(
            rf"(?i)([\"']?{_SECRET_KEY_NAME}[\"']?\s*(?:=>|[:=])\s*)"
            rf"""(({_LISTED})[)\]}}>]*(?=[\s,;&]|$)|{_QUOTED_VALUE}|{_WORD})"""
        ),
        _keep_quotes,
    ),
    *_TOKEN_SHAPES,
)


def redact_token_shapes(text: str) -> str:
    """``text`` with every known token format replaced, glued to the word before it or not (#57). The token rules
    alone, without the ones for names, headers and URLs, for a redactor with its own (the verification scrubber,
    #299), so there is one set of token rules."""
    for pattern, replacement in _TOKEN_SHAPES:
        text = pattern.sub(replacement, text)
    return text


_SECRET_ENV_NAME = re.compile(r"(?i)token|secret|passw|api_?key|credential|private_?key|database_url|dsn")
# A short value ("true", "1", "dev") would redact ordinary words all over the text.
_MIN_KNOWN_VALUE_LEN = 8

# Spec 2026-09-29 §5: secrets that never entered the environment (the
# credential registry) still have to be scrubbed. app.py registers them at
# startup; the credentials API re-registers after create/rotate.
_KNOWN_SECRETS: set[str] = set()
# The registry sorted for scrubbing, rebuilt only when it changes: it holds a
# value per live sandbox bearer, and secret_env_values() runs once per event.
_KNOWN_SORTED: list[str] | None = None


def _scrub_order(value: str) -> tuple[int, str]:
    """Longest first (a value containing another must go before it), then by
    value so the order is deterministic."""
    return (-len(value), value)


def register_known_secrets(values: Iterable[str], *, reset: bool = False) -> None:
    global _KNOWN_SORTED
    if reset:
        _KNOWN_SECRETS.clear()
    _KNOWN_SECRETS.update(v for v in values if isinstance(v, str) and len(v) >= _MIN_KNOWN_VALUE_LEN)
    _KNOWN_SORTED = None


def unregister_known_secrets(values: Iterable[str]) -> None:
    """Forget values that no longer need protecting, such as a sandbox
    bearer the proxies have revoked. Values never registered are ignored."""
    global _KNOWN_SORTED
    _KNOWN_SECRETS.difference_update(values)
    _KNOWN_SORTED = None


def known_secret_values() -> list[str]:
    return sorted(_KNOWN_SECRETS)


def secret_env_values(environ: dict[str, str] | None = None, *, extra: Iterable[str] = ()) -> list[str]:
    """Values of this process's secret-looking env vars plus the registered
    known secrets, longest first, so a secret that appears verbatim is caught
    even in a shape no pattern knows. Only the env part is sorted per call;
    the registry's order is cached. ``extra`` adds values a caller knows and
    this environment never held (a job's secret env vars, which only the
    sandbox's environment carried), under the same length floor."""
    global _KNOWN_SORTED
    if _KNOWN_SORTED is None:
        _KNOWN_SORTED = sorted(_KNOWN_SECRETS, key=_scrub_order)
    env = os.environ if environ is None else environ
    merged = list(_KNOWN_SORTED)
    values = {v for k, v in env.items() if _SECRET_ENV_NAME.search(k) and len(v) >= _MIN_KNOWN_VALUE_LEN}
    values.update(v for v in extra if isinstance(v, str) and len(v) >= _MIN_KNOWN_VALUE_LEN)
    for value in values:
        if value not in _KNOWN_SECRETS:
            bisect.insort(merged, value, key=_scrub_order)
    return merged


def job_secret_values(env_vars: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None) -> list[str]:
    """The values a job's own output is scrubbed with: ``secret_env_values()`` over this process's
    environment with the job's env vars added, as its sandbox had them, plus every secret-typed one
    outright. ``env_vars`` is the job's merged rows (``key``, ``value``, ``var_type``), or the legacy
    plain ``{key: value}`` dict, or None."""
    if isinstance(env_vars, Mapping):
        rows: list[Mapping[str, Any]] = [{"key": k, "value": v} for k, v in env_vars.items()]
    else:
        rows = [row for row in env_vars or [] if isinstance(row, Mapping)]
    environ = dict(os.environ)
    secret_typed: list[str] = []
    for row in rows:
        environ[str(row.get("key"))] = str(row.get("value"))
        if row.get("var_type") == "secret":
            secret_typed.append(str(row.get("value")))
    return secret_env_values(environ, extra=secret_typed)


def redact_secrets(text: str, known_values: Iterable[str] = ()) -> str:
    """``text`` with secrets replaced by ``***REDACTED***``. Exact known
    values go first (a pattern could otherwise leave half of one behind),
    the longest first, so a value never survives as the tail of a shorter
    one's redaction, and two of one length in their own order, so the result
    never depends on a set's."""
    if not text:
        return text
    values = sorted({v for v in known_values if v and len(v) >= _MIN_KNOWN_VALUE_LEN}, key=_scrub_order)
    for value in values:
        text = text.replace(value, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def tail_bytes(text: str, max_bytes: int = STDERR_TAIL_MAX_BYTES) -> str:
    """The last ``max_bytes`` of ``text`` (UTF-8), cut on a character
    boundary and, when it fits, on a line boundary. Diagnostics are prose:
    truncating them is fine, and the newest lines are the ones that explain
    an exit."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    cut = raw[-max_bytes:].decode("utf-8", errors="ignore")
    newline = cut.find("\n")
    if 0 <= newline < len(cut) - 1:
        cut = cut[newline + 1 :]
    return cut


LOG_FIELD_MAX_CHARS = 2000


def redacted_log_field(
    text: str | None,
    known_values: Iterable[str] | None = None,
    *,
    limit: int = LOG_FIELD_MAX_CHARS,
) -> str:
    """A free-text log field: secrets removed, then length-capped.

    Redact before capping. A cap that sliced a token in half would leave a
    fragment no pattern recognises, and that fragment is what would ship.
    """
    if not text:
        return ""
    values = secret_env_values() if known_values is None else list(known_values)
    return redact_secrets(text, values)[:limit]


def redacted_stderr_tail(stderr: str, known_values: Iterable[str] | None = None) -> str:
    """What may be STORED of an agent's stderr: redact the generous tail
    first, then cap — capping first could slice a token in half and leave a
    fragment no pattern recognises."""
    if not stderr or not stderr.strip():
        return ""
    values = secret_env_values() if known_values is None else list(known_values)
    generous = tail_bytes(stderr, STDERR_TAIL_MAX_BYTES * 4)
    dropped = stderr[: len(stderr) - len(generous)]
    if dropped and not dropped.endswith("\n"):
        # The window opened mid-line, possibly mid-token: a token's back half
        # matches no pattern, so the partial first word goes.
        generous = re.sub(r"^\S+", "", generous)
    return tail_bytes(redact_secrets(generous, values), STDERR_TAIL_MAX_BYTES).strip()


# ---- log text: what reaches a model provider or a tracker (#294) -----------

_PII_PATTERNS: tuple[tuple[re.Pattern[str], _Replacement], ...] = (
    # E-mail addresses. The lookbehind lets a match start only where a local
    # part starts, and every part is bounded, so a long dotted run costs one
    # bounded scan instead of a rescan from each position.
    (
        re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,256}@[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63}){1,8}"),
        EMAIL_PLACEHOLDER,
    ),
    # Any remaining long opaque run carrying a digit: a hex digest, a base64
    # key, a session id, a key of a provider no rule above knows. Anchored to
    # the start of a run, so the lookahead scans each run once.
    (re.compile(r"(?<![A-Za-z0-9+/_\-])(?=[A-Za-z0-9+/_\-]*[0-9])[A-Za-z0-9+/_\-]{32,}={0,2}"), REDACTED),
)

# Operator-configured payload fields (LOG_REDACTION_FIELDS): key names whose
# VALUE is personal data in that operator's logs — "phone", "customer_name".
_FIELD_NAME_OK = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_fields_pattern: re.Pattern[str] | None = None


def register_redacted_fields(names: Iterable[str] | str) -> list[str]:
    """Set the payload field names whose values :func:`redact_log_text`
    removes, replacing any earlier set. Accepts a comma-separated string (the
    env var's shape). Names that are not plain identifiers are ignored rather
    than compiled into a pattern. Returns the names in effect."""
    global _fields_pattern
    raw = names.split(",") if isinstance(names, str) else names
    clean = sorted({n.strip() for n in raw if isinstance(n, str) and _FIELD_NAME_OK.fullmatch(n.strip())})
    _fields_pattern = (
        re.compile(
            rf"(?i)([\"']?(?<![A-Za-z0-9_.\-])(?:{'|'.join(re.escape(n) for n in clean)})[\"']?\s*[:=]\s*)"
            r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&\"'})\]]+)"
        )
        if clean
        else None
    )
    return clean


def redact_log_text(text: str, known_values: Iterable[str] | None = None) -> str:
    """``text`` with secrets AND personal data replaced — for anything sent to
    a model provider or filed in a tracker. Idempotent.

    ``known_values`` defaults to this process's secret env values plus the
    registered known secrets; a caller redacting many lines computes
    :func:`secret_env_values` once and passes it.
    """
    if not text:
        return text
    text = redact_secrets(text, secret_env_values() if known_values is None else known_values)
    fields = _fields_pattern
    if fields is not None:
        text = fields.sub(_keep_quotes, text)
    for pattern, replacement in _PII_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# How much text beyond a caller's limit the redactor still sees, so a credential
# straddling the cut is matched whole rather than as an unrecognizable fragment.
REDACT_OVERLAP_CHARS = 256


def redact_bounded(
    text: str,
    limit: int,
    *,
    redact: Callable[[str], str] = redact_log_text,
) -> str:
    """Redact and cut to ``limit``, with the redactor seeing bounded input.

    Redacting the whole text first makes the cost depend on input the caller
    does not control; cutting first can hand the redactor half a credential.
    So the window is ``limit`` plus an overlap wide enough for a straddling
    token, and the result is cut again afterwards — a cut landing inside a
    marker leaves a harmless fragment of the marker, not of the secret.
    """
    if limit <= 0:
        return ""
    return redact(text[: limit + REDACT_OVERLAP_CHARS])[:limit]


# ---- one event, every string -------------------------------------------------

#: Top-level event keys that carry identifiers, never text. Left as they are
#: so a scrub can never break the pairing of a result with its call or of an
#: event with its run.
EVENT_KEYS_NOT_REDACTED = frozenset(
    {
        "type",
        "timestamp",
        "job_id",
        "event_seq",
        "run_id",
        "node",
        "agent",
        "parent_tool_use_id",
        "tool_id",
        "tool_name",
    }
)


def redact_event(event: dict[str, Any], known_values: Iterable[str]) -> dict[str, Any]:
    """A copy of ``event`` with every string value passed through
    :func:`redact_secrets`, recursively through dicts and lists, so a secret
    inside ``tool_input`` or a content block is caught too. The input is not
    mutated. Top-level correlation keys are left as they are."""
    values = list(known_values)

    def _walk(value: Any) -> Any:
        if isinstance(value, str):
            return redact_secrets(value, values)
        if isinstance(value, dict):
            return {k: _walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_walk(v) for v in value]
        return value

    return {k: (v if k in EVENT_KEYS_NOT_REDACTED else _walk(v)) for k, v in event.items()}
