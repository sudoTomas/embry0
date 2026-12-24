"""What a verification run's command may not carry: :mod:`embry0.command_credentials`.

Three lists. A command that carries a credential written in is refused,
whatever form it takes: a token shape anywhere (glued to a word on either
side, with "-" or "_" inside, with no digit), a Telegram bot token or a Slack
webhook URL, a private key block, a URL password, a credential header, a
value assigned to a secret's name, and a password given to a flag, across a
line continuation, past a separator inside quotes, in combined short flags
and inside an ``sh -c`` script. A command that only names one, or looks like
one, is kept: a reference the shell expands (an inner shell's included), a
command word that is not the one a rule is about. And a few that carry none
are refused all the same, as the documentation says, so the list of them
cannot drift. Every pattern runs in linear time on adversarial input.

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
#: The shapes this module adds to the redactor's, and a value no shape names.
STRIPE, STRIPE_RESTRICTED = "sk" + "_live_" + "4eC39HqLyjWDarjtT1zdp7dc", "rk" + "_live_" + "51H8aBcDeFgHiJkLmNoPq"
GOOGLE = "AI" + "za" + "SyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY"
NPM = "npm" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
XAPP = "xapp" + "-1-A0123456789-1234567890123-" + "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
XAPP_TWO_DIGITS = "xapp" + "-12-A0123456789-1234567890123-" + "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
LEGACY_OPENAI = "sk" + "-" + "Ab12Cd34Ef56Gh78Ij90" + "T3BlbkFJ" + "Kl12Mn34Op56Qr78St90"
#: Forty characters in an AWS secret access key's alphabet: AWS's documentation example, in pieces.
AWS_FORTY = "wJalrXUtn" + "FEMI/K7MD" + "ENG/bPxRfiCY" + "EXAMPLEKEY"
AWS_KEY_DIGITLESS = AKIA + "ABCDEFGHIJKLMNOP"
VALUE = "Zq8" + "Vw2xK9mN4pR7sT1v"
#: A line continuation: a backslash at a line's end.
GO_ON = " \\\n  "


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
        # Line continuations, separators inside quotes, combined short flags.
        f"curl -fsS{GO_ON}-u {USER_PASSWORD}{GO_ON}https://registry.example.com/v2/",
        f"mysql -h db{GO_ON}-p{PASSWORD} -e 'select 1'",
        f"sshpass{GO_ON}-p {PASSWORD} ssh ci@host",
        f"docker login{GO_ON}-p {PASSWORD} registry.example.com",
        f"curl -fsS -u{GO_ON}{USER_PASSWORD} https://registry.example.com/v2/",  # the value on the next line
        f"sshpass -p{GO_ON}{PASSWORD} ssh ci@host",
        f"tool --token{GO_ON}{VALUE}",
        f"curl -H 'Accept: application/json; charset=utf-8' -u {USER_PASSWORD} https://example.com",
        f'curl -H "X-Trace: a|b" -u {USER_PASSWORD} https://example.com',
        f"curl -su {USER_PASSWORD} https://registry.example.com/v2/",
        f"curl -fsSLu {USER_PASSWORD} https://registry.example.com/v2/",
        f"curl -u{USER_PASSWORD} https://registry.example.com/v2/",
        # The shapes this module adds.
        f"STRIPE_KEY_ID={STRIPE} npm test",
        f"echo key{STRIPE}",
        f"echo {STRIPE_RESTRICTED}",
        f"curl 'https://maps.googleapis.com/maps/api/geocode/json?key={GOOGLE}'",
        f"npm config set //registry.npmjs.org/:_authToken {NPM}",
        f"./notify.sh {XAPP}",
        f"echo key{LEGACY_OPENAI}",
        f"echo key{AWS_KEY_DIGITLESS}",
        f"echo {AWS_KEY_DIGITLESS}xyz",
        f"aws configure set aws_secret_access_key {AWS_FORTY}",
        f"aws s3 ls --aws-secret-access-key {AWS_FORTY}",
        f'echo \'{{"aws_secret_access_key": "{AWS_FORTY}"}}\' > credentials.json',
        f"redis-cli -u redis://:{PASSWORD}@cache:6379 ping",
        # The redactor's AWS secret rule (#826) takes these names and flags, which this check's own shape did not.
        f"rclone copy --s3-secret-access-key {AWS_FORTY} src dst",
        f"aws configure set aws_secret_key {AWS_FORTY}",
        f"echo SecretAccessKey: {AWS_FORTY}",
        f"echo secret_access_key {AWS_FORTY}",
        f"echo '<SecretAccessKey>{AWS_FORTY}</SecretAccessKey>'",  # the STS answer
        f"./notify.sh {XAPP_TWO_DIGITS}",  # an app-level token whose first part has two digits
        # Flags, headers and names.
        f"codecov --token {VALUE}",
        f"tool --api-key {VALUE}",
        f"tool --client-secret {VALUE}",
        f"curl -H 'PRIVATE-TOKEN: {VALUE}' https://gitlab.example.com/api/v4/projects",
        f"curl -H 'X-API-Key: {VALUE}' https://api.example.com",
        f"curl -H 'Cookie: session={VALUE}' https://api.example.com",
        f"MYSQL_PWD={PASSWORD} mysql -uroot -e 'select 1'",
        f"SSHPASS={PASSWORD} sshpass -e ssh ci@host",
        f': "${{DB_PASSWORD:={PASSWORD}}}" && make test',
        f'curl -d \'{{"user":"admin","password":"{PASSWORD}"}}\' http://localhost:8080/login',
        # Inside an inner shell's script: a literal is still one.
        f"docker compose run --rm app sh -c 'PGPASSWORD={PASSWORD} psql -h db'",
        f'bash -c "mysql -p{PASSWORD} -e status"',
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
        # An AWS secret name or flag, and a URL password, given a reference.
        "aws configure set aws_secret_access_key $AWS_SECRET_ACCESS_KEY",
        'aws configure set aws_secret_access_key "${AWS_SECRET_ACCESS_KEY}"',
        "rclone copy --s3-secret-access-key $S3_SECRET src dst",
        "redis-cli -u redis://:$REDIS_PASSWORD@cache:6379 ping",
        'redis-cli -u "redis://:${REDIS_PASSWORD}@cache:6379" ping',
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
        # A command word that is not the rule's own: mysql as a path, a profile or a test directory.
        "go test ./internal/store/mysql/... -parallel 4",
        "./mvnw -Dspring.profiles.active=mysql -pl backend -am verify",
        "pytest tests/mysql -pno:randomly",
        # A reference an inner shell expands.
        "docker compose run --rm app sh -c 'PGPASSWORD=$DB_PASS psql -h db -c \"select 1\"'",
        f"bash -c 'curl -fsS -H \"{AUTH}: Bearer $TOKEN\" http://api/health'",
        # Flags and values that are no secret.
        "kubectl --token-file /var/run/secrets/token get pods",
        "docker login ghcr.io -u bot --password-stdin < /run/secrets/ghcr",
        "gh auth login --with-token < token.txt",
        'curl -fsS "http://localhost:8080?email=qa@example.com"',
        "curl -H 'Accept: application/json; charset=utf-8' -u \"$REG_USER:$REG_PASS\" https://example.com",
        "PGPASSWORD=`cat /run/secrets/pg` psql -h db",
        "PGPASSWORD=$(cat /run/secrets/pg) psql -h db",
        f"curl -fsS{GO_ON}https://example.com/health",
    ],
)
def test_a_command_that_only_names_a_credential_or_looks_like_one_is_kept(command: str) -> None:
    assert credential_in(command) is None, f"{command!r} carries no credential: {credential_in(command)}"


@pytest.mark.parametrize(
    "command",
    [
        "POSTGRES_PASSWORD=postgres make test",
        "DATABASE_URL=postgresql://" + "postgres:postgres" + "@localhost/test pytest",
        "AMQP_URL=amqp://" + "guest:guest" + "@localhost:5672/ pytest",
        "JWT_SECRET=test npm test",
        "LLM_MAX_TOKEN=4096 make",
        "COVERAGE_MIN_PASS=80 make coverage",
        f"grep '{AUTH}: Bearer' access.log",
        'pytest -k "bearer and not expired"',
        "docker compose run --rm sk-integration-py311",
        "make sk-snapshot-20261212",
        "pytest -k xai-provider-v2-routing",
        "psql --password appdb -c 'select 1'",
    ],
)
def test_the_documented_refusals_of_what_carries_none_hold(command: str) -> None:
    """The documentation names these as refused though they carry no credential, with the workaround: a script."""
    assert credential_in(command) is not None, f"the documentation says {command!r} is refused"


#: Inputs of 2,000 characters built to make a backtracking pattern take quadratic time, or worse.
ADVERSARIAL = {
    "dashes": "-" * 2000,
    "-a run": "-a" * 1000,
    "underscores": "_" * 2000,
    "letters": "a" * 2000,
    "TOKEN=$ run": "A_TOKEN=$ " * 200,
    "quotes, then TOKEN=$": "'" * 1000 + "A_TOKEN=$ " * 100,
    "curl repeated": "curl " * 400,
    "mysql repeated": "mysql " * 400,
    "sh -c repeated": "sh -c '" * 285,
    "authorization runs": "authorization: " * 133,
    "scheme://user: runs": "a://b:" * 333,
    "url password with no @": "a://b:" + "c" * 1994,
    "eyJ runs": "eyJ" * 666,
    "AKIA runs": "AKIA" * 500,
    "aws_secret_access_key runs": "aws_secret_access_key " * 90,
    "${ runs": "${A_TOKEN:" * 200,
    "backslashes": "\\" * 2000,
    "continuations": "\\\n" * 1000,
}


def _best(function: object, text: str) -> float:
    import time

    times = []
    for _ in range(3):
        start = time.perf_counter()
        function(text)  # type: ignore[operator]
        times.append(time.perf_counter() - start)
    return min(times)


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_every_pattern_runs_in_linear_time_on_adversarial_input(name: str) -> None:
    """A pattern with an unbounded repetition before an alternation takes time quadratic in its input: 2,000 dashes
    took 80 ms, and 8,000 more than a second. Each pattern, and the whole check, stays far below that."""
    from embry0.command_credentials import PATTERNS

    text = ADVERSARIAL[name][:2000]
    slowest = max((_best(lambda t, p=pattern: list(p.finditer(t)), text), pattern.pattern) for pattern in PATTERNS)
    assert slowest[0] < 0.02, f"a pattern takes {slowest[0] * 1000:.1f} ms on {name}: {slowest[1][:80]}"
    whole = _best(credential_in, text)
    assert whole < 0.15, f"the check takes {whole * 1000:.1f} ms on {name}"
