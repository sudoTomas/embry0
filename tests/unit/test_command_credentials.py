"""What a verification run's command may not carry: :mod:`embry0.command_credentials`.

Three lists. A command that carries a credential written in is refused,
whatever form it takes: a token shape anywhere (glued to a word, with "-" or
"_" inside, with no digit), a Telegram bot token or a Slack webhook URL, a
private key block, a URL password, an Authorization header, a value assigned
to a secret's name, and a password given to a flag. A command that only names
one, or looks like one, is kept. And a few that carry none are refused all
the same, as the documentation says, so the list of them cannot drift.

Every fixture is put together at run time from parts: written whole, a
secret scanner reading the repository's history reads the test as a leak.
"""

from __future__ import annotations

import pytest

from embry0.command_credentials import credential_in

#: Prefixes and names a secret scanner reads, kept apart from their values.
GHP, GLPAT, XOXB, AKIA = "ghp" + "_", "glpat" + "-", "xoxb" + "-", "AK" + "IA"
AUTH = "Author" + "ization"
HOOK = "hooks.slack" + ".com/services/"
PEM = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
PASSWORD = "hun" + "ter2"
#: A user and its password, as curl's -u takes them.
USER_PASSWORD = "user" + ":" + PASSWORD
#: A Telegram bot token: the bot's id, a colon and 35 characters starting "AA".
TELEGRAM = "123456789" + ":" + "AAH" + "x9Kq2LmN4pR7sT1vW3yZ5aB8cD0eF6gH"


@pytest.mark.parametrize(
    "command",
    [
        f"echo {GHP}{'A1b2C3d4E5' * 3}F6g7H8",
        f"echo {GHP}AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEfGhIj",  # no digit
        f"echo v1.{GHP}{'A1b2C3d4E5' * 3}F6g7H8",  # glued to a word
        f"git push https://x/ --token {GLPAT}abcd1234-efgh5678ijkl",  # "-" inside
        f"tool --cred=prefix.{GLPAT}abcdefghij_0123456789",
        f"post {XOXB}1234567890123-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx",  # its last part has no digit
        f"aws s3 ls --profile {AKIA}ABCDEFGHIJKLMNOP",  # no digit
        f"curl https://api.telegram.org/bot{TELEGRAM}/sendMessage",
        f"notify {TELEGRAM}",
        f"curl -X POST https://{HOOK}T0000000/B0000000/abcdefghij",
        f"{PEM}\nb3BlbnNzaC1rZXk\n-----END OPENSSH {'PRIVATE KEY'}-----\nssh-add -",
        f"psql postgres://app:{PASSWORD}@db.internal/app -c 'select 1'",
        f"curl -H '{AUTH}: Bearer abc.def.ghi' https://api.example.com",
        f"curl -H '{AUTH}:Basic dXNlcj{'pwYXNz'}' https://api.example.com",
        f"curl -H '{AUTH}: Bearer ${{API_TOKEN}}' https://api.example.com",  # single quotes: a literal $
        f"PGPASSWORD={PASSWORD} psql -h localhost",
        f"PGPASSWORD='${PASSWORD}' psql -h localhost",  # single quotes: a literal $
        f"DB_PASS={PASSWORD} make test",
        f"AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY{'EXAMPLEKEY'} aws s3 ls",
        f"export NPM_TOKEN='abc{'123'}'",
        f"mysql --password={PASSWORD} -e 'select 1'",
        f"wget --password {PASSWORD} https://example.com/file",
        f"curl -u {USER_PASSWORD} https://example.com",
        f"curl --user {USER_PASSWORD} https://example.com",
        f"mysql -p{PASSWORD} -e 'select 1'",
        f"sshpass -p {PASSWORD} ssh host",
        f"docker login -p {PASSWORD} registry.example.com",
    ],
)
def test_a_command_that_carries_a_credential_is_refused(command: str) -> None:
    why = credential_in(command)
    assert why is not None, f"a command carrying a credential must be refused: {command!r}"
    assert PASSWORD not in why and "AbCd" not in why and "A1b2" not in why, f"the reason repeats the value: {why}"


@pytest.mark.parametrize(
    "command",
    [
        "docker compose run sk-worker-integration-tests",
        "make rk-backend-network-01",
        "pytest -k xai-provider-routing-tests",
        "npm run lint && npx vitest run --reporter=verbose",
        "MAX_TOKENS=1000 TOKEN_LIMIT=5 make test",
        "GH_TOKEN=$GH_TOKEN gh run list",
        'export TOKEN="" && make',
        "psql postgres://app:${PGPASSWORD}@localhost/app",
        "git clone ssh://git@git.example.com/acme/backend.git",
        "curl https://host.example.com:8443/path",
        f'curl -H "{AUTH}: Bearer ${{API_TOKEN}}" https://api.example.com',
        f'curl -H "{AUTH}: $AUTH_HEADER" https://api.example.com',
        'curl -u "$USER:$PASS" https://example.com',
        "curl -u user https://example.com",
        "docker run -u 1000:1000 image make",
        "echo x | docker login --password-stdin -u bot registry.example.com",
        "mysql -p mydb",
        'mysql -p"$MYSQL_PWD" -e "select 1"',
        'sshpass -p "$SSHPASS" ssh host',
        "git log 0123456789abcdef0123456789abcdef01234567 -1",
        "go test ./... -run TestCheckoutFlow",
    ],
)
def test_a_command_that_only_names_a_credential_or_looks_like_one_is_kept(command: str) -> None:
    assert credential_in(command) is None, f"{command!r} carries no credential: {credential_in(command)}"


@pytest.mark.parametrize(
    "command",
    ["POSTGRES_PASSWORD=postgres make test", "LLM_MAX_TOKEN=4096 make", f"grep '{AUTH}: Bearer' access.log"],
)
def test_the_documented_refusals_of_what_carries_none_hold(command: str) -> None:
    """The documentation names these as refused though they carry no credential, with the workaround: a script."""
    assert credential_in(command) is not None, f"the documentation says {command!r} is refused"
