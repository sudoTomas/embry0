"""Whether a shell command carries a credential written into it: the verification_runs section's command check.

The ``verification_runs`` command is a workflow input that anyone who reads
the verify repository's runs reads, and it is shown on the job page
(``docs/superpowers/specs/2026-12-10-verification-runs-design.md``, section 5).
:func:`credential_in` says what kind of credential a command carries, in
words that never repeat it, or None.

**Best effort.** It reads text, not a shell's parse of it: it finds the
credentials people paste, not every way a script can hold one. A secret
belongs in the credential registry or the job's environment, never in a
command. It refuses:

- a known token shape (:mod:`embry0.safety.redaction`'s, the one set of
  token rules) anywhere in the text, glued to a word or not, unless what it
  matched is a name: parts joined by ``-`` or ``_``, each lowercase letters
  or a number of at most four digits (``sk-worker-integration-tests``,
  ``rk-backend-network-01``). A Telegram bot token and a Slack webhook URL
  are never names;
- a private key block;
- a URL whose user information holds a password;
- an ``Authorization:`` header, or a bearer token, with a value written in;
- a value assigned to a name ending ``PASSWORD``, ``PASSWD``, ``_PASS``,
  ``SECRET``, ``TOKEN``, ``API_KEY``, ``SECRET_KEY``, ``SECRET_ACCESS_KEY``
  or ``PRIVATE_KEY``, as a variable or a flag (``--password=``);
- a password given to a flag: ``--password <value>``, ``curl -u
  user:password`` or ``--user user:password``, ``mysql -p<value>``,
  ``sshpass -p <value>``, ``docker login -p <value>``.

A reference is never refused: ``$NAME`` or ``${NAME}``, unquoted or in
double quotes. In single quotes a ``$`` is a literal character, so
``'$x'`` is a value written in. An empty value is none.

Known refusals of what is no credential, accepted: ``POSTGRES_PASSWORD=
postgres`` for a test database, ``LLM_MAX_TOKEN=4096``, ``grep
'Authorization: Bearer'``. Such a command goes in a script in the
repository, which the command then runs.

Imports nothing of embry0 but :mod:`embry0.safety.redaction`, a leaf, so the
settings section may import it.
"""

from __future__ import annotations

import re
from typing import Final

# The token rules of the one set (#57). Read here rather than through a new public name, which would change a file
# the sandbox and proxy images bake in.
from embry0.safety.redaction import _TOKEN_SHAPES, PRIVATE_KEY_BLOCK

#: A match that is a name, not a token: parts joined by "-" or "_", each lowercase letters or at most four digits.
_NAME_PART: Final = re.compile(r"[a-z]+|[0-9]{1,4}")
#: A URL's scheme and user, up to the colon its password follows.
_URL_USER: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^/\s:@'\"]{1,256}:")
#: An Authorization header, up to where its value starts (past its scheme word, when it names one).
_AUTH_HEADER: Final = re.compile(r"(?i)\b(?:proxy-)?authorization\s*:\s*(?:(?:bearer|basic|token)\s+)?+")
#: A bearer token, up to where its value starts.
_BEARER: Final = re.compile(r"(?i)\bbearer\s+")
#: A name a secret is kept under, as a variable or a flag, and its "=", up to where the value starts.
_SECRET_NAME: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Za-z_\-]*?"
    r"(?:PASSWORD|PASSWD|_PASS|SECRET|TOKEN|API_KEY|SECRET_KEY|SECRET_ACCESS_KEY|PRIVATE_KEY)"
    r"\s*=\s*"
)
#: ``--password <value>`` or ``--passwd <value>``, up to the value.
_PASSWORD_FLAG: Final = re.compile(r"(?<![\w-])--passw(?:or)?d\s+")
#: The rest of a command on its line, before a separator: where a flag of that command may follow.
_SAME_COMMAND: Final = r"[^\n;|&]*?(?<!\S)"
#: curl's user and password, up to the user.
_CURL_USER: Final = re.compile(rf"\bcurl\b{_SAME_COMMAND}(?:-u|--user)(?:\s+|=)?")
#: A password glued to mysql's -p, sshpass's -p, docker login's -p: up to the value.
_GLUED_P: Final = re.compile(rf"\bmysql(?:dump|admin|sh)?\b{_SAME_COMMAND}-p(?=\S)")
_SPACED_P: Final = re.compile(rf"\b(?:sshpass|docker\s+login)\b{_SAME_COMMAND}-p(?:\s+|=)?")


def _quote_at(text: str, index: int) -> str:
    """The shell quote open just before ``index``: ``'``, ``"`` or ``""`` for none."""
    quote = ""
    escaped = False
    for char in text[:index]:
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote and char == quote:
            quote = ""
        elif not quote and char in "'\"":
            quote = char
    return quote


def _written_in(text: str, start: int) -> bool:
    """Whether a value starting at ``start`` is written in: not empty, and no reference the shell expands."""
    if start < len(text) and text[start] in "'\"" and _quote_at(text, start) == "":
        start += 1
        if start < len(text) and text[start] == text[start - 1]:
            return False
    if start >= len(text) or text[start].isspace() or text[start] in "'\"":
        return False
    return not (text[start] == "$" and _quote_at(text, start) != "'")


def _a_token(text: str) -> bool:
    for pattern, _replacement in _TOKEN_SHAPES:
        for match in pattern.finditer(text):
            parts = [part for part in re.split(r"[-_]", match.group(0)) if part]
            if not all(_NAME_PART.fullmatch(part) for part in parts):
                return True
    return False


def _a_url_password(text: str) -> bool:
    for match in _URL_USER.finditer(text):
        password = re.match(r"[^\s/@]+@", text[match.end() :])
        if password is not None and _written_in(text, match.end()):
            return True
    return False


def _a_flag_password(text: str) -> bool:
    for pattern in (_PASSWORD_FLAG, _GLUED_P, _SPACED_P):
        for match in pattern.finditer(text):
            if _written_in(text, match.end()) and text[match.end()] != "-":
                return True
    for match in _CURL_USER.finditer(text):
        value = re.match(r"['\"]?[^\s:'\"]*:", text[match.end() :])
        if value is not None and _written_in(text, match.end() + value.end()):
            return True
    return False


def credential_in(text: str) -> str | None:
    """What credential ``text`` carries, in words that never repeat it; None when it carries none it can tell."""
    if PRIVATE_KEY_BLOCK.search(text):
        return "a private key block"
    if _a_url_password(text):
        return "a URL with a password"
    if any(_written_in(text, match.end()) for pattern in (_AUTH_HEADER, _BEARER) for match in pattern.finditer(text)):
        return "an Authorization header or a bearer token"
    if any(_written_in(text, match.end()) for match in _SECRET_NAME.finditer(text)):
        return "a value assigned to a password, secret, token or key name"
    if _a_flag_password(text):
        return "a password given to a command's flag"
    if _a_token(text):
        return "a token"
    return None
