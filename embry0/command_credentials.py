"""Whether a shell command carries a credential written into it: the verification_runs section's command check.

The ``verification_runs`` command is a workflow input that anyone who reads
the verify repository's runs reads, and it is shown on the job page
(``docs/superpowers/specs/2026-12-10-verification-runs-design.md``, section 5).
:func:`credential_in` says what kind of credential a command carries, in
words that never repeat it, or None.

**Best effort.** It reads text with a small model of the shell (quotes, line
continuations, command separators, ``sh -c``), not a shell's parse of it:
it finds the credentials people paste, not every way a script can hold one.
A secret belongs in the credential registry or the job's environment, never
in a command. Before reading, it joins backslash-newline continuations. It
refuses:

- **a token**: a known token shape anywhere in the text, glued to a word or
  not. The shapes are :mod:`embry0.safety.redaction`'s (GitHub, GitLab,
  Slack with its webhook URLs and ``xapp-`` app-level tokens, Linear, AWS key
  ids, JWTs, Telegram bot tokens, ``sk-``, ``rk-`` and ``xai-`` keys, Stripe
  and Google API keys holding a digit, npm tokens, and a 40-character AWS
  secret after an AWS secret name or flag, such as
  ``--s3-secret-access-key``, ``aws_secret_key`` or ``SecretAccessKey:``)
  and these, looser: Stripe ``sk_live_``, ``rk_live_`` and their ``_test_``
  kin from 16 characters, Google ``AIza`` and npm ``npm_`` with no digit,
  Slack ``xapp-``, a legacy OpenAI ``sk-`` key glued to a word, an AWS key id
  glued to a word on either side, and a 40-character AWS secret after
  ``aws_secret_access_key``. A match is no token when it is a name: parts
  joined by ``-`` or ``_``, each lowercase letters or a number of at most
  four digits (``sk-worker-integration-tests``);
- **a private key block**;
- **a URL with a password**, its user empty or not (``redis://:pw@host``);
- **a header with a value written in**: ``Authorization`` (and
  ``Proxy-Authorization``), ``PRIVATE-TOKEN``, ``X-API-Key``,
  ``X-Auth-Token``, ``Cookie``; and a bearer token;
- **a value assigned to a secret's name**: a variable or a ``--flag=`` whose
  name ends ``PASSWORD``, ``PASSWD``, ``_PASS``, ``SECRET``, ``TOKEN``,
  ``API_KEY`` (or ``API-KEY``), ``SECRET_KEY``, ``SECRET_ACCESS_KEY`` or
  ``PRIVATE_KEY``, and ``MYSQL_PWD``, ``SSHPASS`` and ``SECRET_KEY_BASE``;
- **a password given to a flag**: a long flag whose name ends ``password``,
  ``passwd``, ``token``, ``api-key``, ``apikey`` or ``secret`` followed by a
  value (``--token <value>``, ``--client-secret <value>``), and, where the
  command word is the command's own at a command start (the line's start, or
  after ``;``, ``&&``, ``||``, ``|`` or ``&``): ``curl``'s user option with a
  password, combined short flags included (``-su user:pw``); ``mysql -p<value>``
  and its kin; ``sshpass -p``; ``docker``/``podman`` ``login -p`` or
  ``--password``; ``mongo``/``mongosh -p``; ``redis-cli -a``; ``keytool
  -storepass``/``-keypass``; ``openssl -passin``/``-passout pass:<value>``.
- **a value in a secret's place elsewhere**: a reference's default
  (``${DB_PASSWORD:=value}``) and a JSON key (``"password": "value"``).

A reference is never refused: ``$NAME``, ``${NAME}``, ``$(...)`` or a
backquote, unquoted or in double quotes. In single quotes a ``$`` is a
literal character, so ``'$x'`` is a value written in, except in the script
of ``sh -c '…'`` or ``bash -c '…'``, which is read as the inner shell reads
it. ``$'…'`` and a default (``${NAME:-value}``) are values written in. An
empty value is none.

Known refusals of commands that carry no credential, accepted: a test
service's own password (``POSTGRES_PASSWORD=postgres``,
``postgresql://postgres:postgres@localhost/test``,
``amqp://guest:guest@localhost``, ``JWT_SECRET=test``),
``LLM_MAX_TOKEN=4096``, ``COVERAGE_MIN_PASS=80``, ``grep 'Authorization:
Bearer'``, ``pytest -k "bearer and not expired"``, names whose parts mix
letters and digits or hold a number of more than four digits after a token's
prefix (``sk-integration-py311``, ``xai-provider-v2-routing``,
``sk-snapshot-20261212``), and ``psql --password appdb``, whose flag is a
switch. Such a command goes in a script in the repository, which the command
then runs.

Known misses: a password a command builds (``printf 'user:pw' | base64``),
and the flags of commands not named above.

Imports nothing of embry0 but :mod:`embry0.safety.redaction`, a leaf, so the
settings section may import it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Final

# The token rules of the one set (#57). Read here rather than through a new public name, which would change a file
# the sandbox and proxy images bake in.
from embry0.safety.redaction import _TOKEN_SHAPES, PRIVATE_KEY_BLOCK

#: How deep an ``sh -c`` script inside an ``sh -c`` script is read.
_INNER_DEPTH: Final = 3

#: This check's own token shapes, each matched anywhere, glued to a word or not. They overlap the redactor's
#: (:data:`embry0.safety.redaction._TOKEN_SHAPES`, which :func:`_a_token` matches too) and are looser than its versions
#: of the same tokens: a Stripe key from 16 characters, a Google key or an npm token with no digit, a Stripe key glued
#: to any word. A word the redactor must leave readable may be refused here, as the module says.
_MORE_SHAPES: Final = (
    re.compile(r"(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}"),  # Stripe
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),  # Google
    re.compile(r"npm_[A-Za-z0-9]{36}"),  # npm
    re.compile(r"xapp-[0-9]-[A-Za-z0-9]{6,}-[0-9]{6,}-[A-Za-z0-9]{16,}"),  # Slack app-level
    re.compile(r"sk-[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}"),  # a legacy OpenAI key, glued or not
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])"),  # an AWS key id, glued on either side
    re.compile(r"(?i)aws[_-]?secret[_-]?access[_-]?key\W{0,4}[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])"),  # its secret
)
#: A match that is a name, not a token: parts joined by "-" or "_", each lowercase letters or at most four digits.
_NAME_PART: Final = re.compile(r"[a-z]+|[0-9]{1,4}")
#: A backslash at a line's end: the line goes on.
_CONTINUATION: Final = re.compile(r"\\\n")
#: ``sh -c`` and its kin, up to the quote its script opens with.
_INNER_SHELL: Final = re.compile(
    r"(?<![\w./-])(?:[\w./-]{0,64}/)?(?:ba|z|da|k)?sh\s{1,16}-[A-Za-z]{0,8}c[A-Za-z]{0,8}\s{1,16}(?=['\"])"
)
#: A URL's scheme and user, which may be empty, up to the colon its password follows.
_URL_USER: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^/\s:@'\"]{0,256}:")
#: A header that carries a credential, up to where its value starts (past its scheme word, when it names one).
_HEADER: Final = re.compile(
    r"(?i)\b(?:(?:proxy-)?authorization|private-token|x-api-key|x-auth-token|cookie)\s{0,8}:\s{0,8}"
    r"(?:(?:bearer|basic|token)\s{1,8})?+"
)
#: A bearer token, up to where its value starts.
_BEARER: Final = re.compile(r"(?i)\bbearer\s{1,8}")
#: A name a secret is kept under, as a variable or a flag, and its "=", up to where the value starts. Bounded, as the
#: redactor's names are (#294): unbounded, a run of 2,000 dashes took 80 ms, and 8,000 more than a second.
_SECRET_NAME: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9_\-])(?:[A-Za-z_\-]{0,64}?"
    r"(?:PASSWORD|PASSWD|_PASS|SECRET|TOKEN|API[_-]?KEY|SECRET_KEY|SECRET_ACCESS_KEY|PRIVATE_KEY)"
    r"|MYSQL_PWD|SSHPASS|SECRET_KEY_BASE)\s{0,8}=\s{0,8}"
)
#: The same names in a reference's default (``${DB_PASSWORD:=value}``) and as a JSON key (``"password": "value"``).
_SECRET_WORDS: Final = (
    r"(?:PASSWORD|PASSWD|_PASS|SECRET|TOKEN|API[_-]?KEY|SECRET_KEY|SECRET_ACCESS_KEY|PRIVATE_KEY|MYSQL_PWD|SSHPASS)"
)
_SECRET_DEFAULT: Final = re.compile(rf"(?i)\$\{{[A-Za-z0-9_]{{0,64}}?{_SECRET_WORDS}:?[-=](?![$}}])")
_JSON_SECRET: Final = re.compile(rf"(?i)\"[A-Za-z0-9_\-]{{0,64}}?{_SECRET_WORDS}\"\s{{0,8}}:\s{{0,8}}\"(?![\"$])")
#: A long flag whose value is a secret, written with a space before the value.
_SECRET_FLAG: Final = re.compile(r"--(?!no-)(?:[a-z][a-z0-9-]{0,48}-)?(?:password|passwd|token|api-?key|secret)")
#: A default written into a reference: ``${NAME:-value}`` or ``${NAME:=value}``, the value no reference itself.
_DEFAULT_LITERAL: Final = re.compile(r"\$\{\w{1,64}:?[-=](?![$}])")

#: Every pattern the check runs, for the timing test.
PATTERNS: Final = (
    *(pattern for pattern, _replacement in _TOKEN_SHAPES),
    *_MORE_SHAPES,
    PRIVATE_KEY_BLOCK,
    _CONTINUATION,
    _INNER_SHELL,
    _URL_USER,
    _HEADER,
    _BEARER,
    _SECRET_NAME,
    _SECRET_FLAG,
    _SECRET_DEFAULT,
    _JSON_SECRET,
    _DEFAULT_LITERAL,
)

#: Words that run the command after them: the command word is the one they run.
_WRAPPERS: Final = frozenset({"sudo", "env", "exec", "command", "time", "nohup", "nice"})
#: curl's short options that take a value: in a run of combined short flags, what follows one is its value.
_CURL_VALUED: Final = frozenset("AbcCdDeEFHKmoPQrTtuUwxXyYz")
#: mysql and its kin: a password glued to -p (with a space, -p asks and the word after is a database).
_MYSQL: Final = frozenset({"mysql", "mysqldump", "mysqladmin", "mysqlsh", "mysqlimport", "mariadb", "mariadb-dump"})
#: Commands whose short flag takes a password, glued or after a space.
_PASSWORD_SHORT: Final = {"sshpass": "-p", "mongo": "-p", "mongosh": "-p", "redis-cli": "-a"}
#: Their password flags whose value is the next word.
_PASSWORD_WORDS: Final = {
    "keytool": frozenset({"-storepass", "-keypass", "-srcstorepass", "-deststorepass"}),
    "mongo": frozenset({"--password"}),
    "mongosh": frozenset({"--password"}),
}
#: Container tools whose ``login`` takes a password.
_LOGINS: Final = frozenset({"docker", "podman", "nerdctl", "buildah"})


@dataclass(frozen=True)
class _Word:
    start: int
    raw: str


class _Text:
    """A command's text, with the shell quote open before each character, read once."""

    def __init__(self, text: str) -> None:
        self.text = text
        states = [""]
        quote, escaped = "", False
        for char in text:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif quote and char == quote:
                quote = ""
            elif not quote and char in "'\"":
                quote = char
            states.append(quote)
        self.states = states

    def written_in(self, start: int) -> bool:
        """Whether a value starting at ``start`` is written in: not empty, and no reference the shell expands."""
        text, size = self.text, len(self.text)
        if start < size and text[start] in "'\"" and self.states[start] == "":
            start += 1
            if start < size and text[start] == text[start - 1]:
                return False
        if start >= size or text[start].isspace() or text[start] in "'\"":
            return False
        if text[start] in "$`" and self.states[start] != "'":
            if text[start : start + 2] == "$'" or _DEFAULT_LITERAL.match(text, start):
                return True
            return False
        return True

    def commands(self) -> list[list[_Word]]:
        """The text's simple commands, each its words: split at a separator, a newline or a redirection outside
        quotes, never inside them."""
        commands: list[list[_Word]] = [[]]
        start = -1
        for index, char in enumerate(self.text):
            outside = self.states[index] == "" and (index == 0 or self.text[index - 1] != "\\")
            if outside and (char.isspace() or char in ";|&()<>"):
                if start >= 0:
                    commands[-1].append(_Word(start, self.text[start:index]))
                    start = -1
                if char in ";|&()\n":
                    commands.append([])
                elif char in "<>":
                    commands[-1].append(_Word(index, char))
            elif start < 0:
                start = index
        if start >= 0:
            commands[-1].append(_Word(start, self.text[start:]))
        return [words for words in commands if words]


def _unquoted(raw: str) -> str:
    return raw.replace("'", "").replace('"', "")


def _command_word(words: list[_Word]) -> int:
    """The index of the command's own word: past assignments and the wrappers that run another command."""
    index = 0
    while index < len(words):
        word = _unquoted(words[index].raw)
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", word):
            index += 1
        elif os.path.basename(word) in _WRAPPERS:
            index += 1
            while index < len(words) and words[index].raw.startswith("-"):
                index += 2 if words[index].raw in ("-u", "-g", "-n") else 1
        else:
            return index
    return index


def _a_value(text: _Text, words: list[_Word], index: int) -> bool:
    """Whether the word at ``index`` is a value written in: no flag, no redirection."""
    if index >= len(words) or words[index].raw[:1] in ("-", "<", ">"):
        return False
    return text.written_in(words[index].start)


def _curl_password(text: _Text, words: list[_Word], index: int) -> bool:
    """Whether the user given to curl at ``words[index]`` (its value word) holds a password written in."""
    if index >= len(words):
        return False
    word = words[index]
    colon = word.raw.find(":")
    return colon >= 0 and text.written_in(word.start + colon + 1)


def _a_flag_password(text: _Text, words: list[_Word]) -> bool:
    for index, word in enumerate(words):
        if _SECRET_FLAG.fullmatch(word.raw) and _a_value(text, words, index + 1):
            return True
    at = _command_word(words)
    if at >= len(words):
        return False
    name = os.path.basename(_unquoted(words[at].raw))
    rest = range(at + 1, len(words))
    if name == "curl":
        for index in rest:
            raw = words[index].raw
            if raw in ("-u", "--user") and _curl_password(text, words, index + 1):
                return True
            if raw.startswith("--user=") and _curl_password(text, [_Word(words[index].start + 7, raw[7:])], 0):
                return True
            if raw.startswith("-") and not raw.startswith("--"):
                # Combined short flags: -su user:pw, -fsSLu user:pw, -uuser:pw. A flag that takes a value ends the run.
                for offset, flag in enumerate(raw[1:], start=1):
                    if flag == "u":
                        glued = raw[offset + 1 :]
                        found = (
                            _curl_password(text, [_Word(words[index].start + offset + 1, glued)], 0)
                            if glued
                            else _curl_password(text, words, index + 1)
                        )
                        if found:
                            return True
                        break
                    if flag in _CURL_VALUED or not flag.isalnum():
                        break
    if name in _MYSQL:
        for index in rest:
            raw = words[index].raw
            if raw.startswith("-p") and len(raw) > 2 and not raw.startswith("--"):
                if text.written_in(words[index].start + 2):
                    return True
    short = _PASSWORD_SHORT.get(name)
    if short is not None:
        for index in rest:
            raw = words[index].raw
            if raw == short and _a_value(text, words, index + 1):
                return True
            if raw.startswith(short) and len(raw) > len(short) and text.written_in(words[index].start + len(short)):
                return True
    for index in rest:
        if words[index].raw in _PASSWORD_WORDS.get(name, ()) and _a_value(text, words, index + 1):
            return True
    if name == "openssl":
        for index in rest:
            if words[index].raw in ("-passin", "-passout") and index + 1 < len(words):
                value = words[index + 1]
                if _unquoted(value.raw).startswith("pass:") and text.written_in(
                    value.start + value.raw.find("pass:") + 5
                ):
                    return True
    if name in _LOGINS and at + 1 < len(words) and words[at + 1].raw == "login":
        for index in range(at + 2, len(words)):
            raw = words[index].raw
            if raw in ("-p", "--password") and _a_value(text, words, index + 1):
                return True
            if raw.startswith("-p") and not raw.startswith("--") and len(raw) > 2:
                if text.written_in(words[index].start + 2):
                    return True
    return False


def _a_token(text: str) -> bool:
    shapes = (*(pattern for pattern, _replacement in _TOKEN_SHAPES), *_MORE_SHAPES)
    for pattern in shapes:
        for match in pattern.finditer(text):
            parts = [part for part in re.split(r"[-_]", match.group(0)) if part]
            if not all(_NAME_PART.fullmatch(part) for part in parts):
                return True
    return False


def _inner_scripts(text: _Text) -> tuple[str, list[str]]:
    """``text`` with the script of each ``sh -c '…'`` outside quotes blanked, and those scripts, as the inner shell
    reads them."""
    blanked = list(text.text)
    scripts: list[str] = []
    for match in _INNER_SHELL.finditer(text.text):
        if text.states[match.start()] != "":
            continue
        opening = match.end()
        quote = text.text[opening]
        close = opening + 1
        while close < len(text.text):
            if text.text[close] == quote and (quote == "'" or text.text[close - 1] != "\\"):
                break
            close += 1
        script = text.text[opening + 1 : close]
        if quote == '"':
            script = re.sub(r'\\(["\\$`])', r"\1", script)
        scripts.append(script)
        blanked[opening : close + 1] = " " * (min(close + 1, len(text.text)) - opening)
    return "".join(blanked), scripts


def _structural(script: str, depth: int) -> str | None:
    text = _Text(script)
    outer, inner = _inner_scripts(text)
    text = _Text(outer)
    for match in _URL_USER.finditer(outer):
        # A password ends at "@"; a "?" or "#" before it starts the query or the fragment, so the colon was a port's.
        if re.match(r"[^\s/@?#]{1,256}@", outer[match.end() :]) and text.written_in(match.end()):
            return "a URL with a password"
    if any(text.written_in(match.end()) for pattern in (_HEADER, _BEARER) for match in pattern.finditer(outer)):
        return "an Authorization or API key header, or a bearer token"
    if any(text.written_in(match.end()) for match in _SECRET_NAME.finditer(outer)) or any(
        pattern.search(outer) for pattern in (_SECRET_DEFAULT, _JSON_SECRET)
    ):
        return "a value assigned to a password, secret, token or key name"
    if any(_a_flag_password(text, words) for words in text.commands()):
        return "a password given to a command's flag"
    if depth < _INNER_DEPTH:
        for found in (_structural(script, depth + 1) for script in inner):
            if found is not None:
                return found
    return None


def credential_in(text: str) -> str | None:
    """What credential ``text`` carries, in words that never repeat it; None when it carries none it can tell."""
    joined = _CONTINUATION.sub(" ", text)
    if PRIVATE_KEY_BLOCK.search(joined):
        return "a private key block"
    if _a_token(joined):
        return "a token"
    return _structural(joined, 0)
