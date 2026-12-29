"""The ``verification_runs`` section: a check a job's sandbox cannot run, run by embry0 on the head the job pushed.

An operator writes it the way they would say it::

    verification_runs:                  # PUT /config/settings?repo=acme/backend
      backend: github_workflow          # or local_runner
      command: |
        bash scripts/gate.sh
      status_context: ci/gate           # the commit status embry0 posts on the head; empty posts none
      covers: [the gate passes]         # done-when items that say this are shown by the run
      timeout_minutes: 90
      fix_rounds: 2
      error_exit_codes: [2]             # "could not judge", such as a gate's INCONCLUSIVE
      workflow_repository: acme/verify  # github_workflow: the private verify repository of the same owner

An empty ``command``, the default, turns the feature off, so nothing runs
until the deployment or a repository writes one; an organization's layer
cannot, since the command is what a repository's own checks are. The other
keys of the first two kinds are each repository's to say, its organization's
too; the ceilings of what a run may ask for (each ``*_max``), how many local
runs go at once, how much output is kept, how GitHub is polled, the cache's
age and the egress self-test's targets are the deployment's alone, since one
deployment's runners, its runner minutes and its GitHub budget serve every
repository.

``timeout_minutes``, ``fix_rounds``, ``error_retries``, ``runner_pids``,
``runner_cpus`` and ``runner_memory_gib`` may not exceed the deployment's
ceiling of the same name with ``_max``, nor ``poll_seconds_min`` its
``poll_seconds_max``. Each is checked on the combined values, its default
included, so a layer's value over the ceiling it inherits is dropped and
logged (``settings_layer_value_refused``), and the key the check fails is the
one named. Each ceiling is declared before the key it bounds: a field
validator reads only the fields declared before it.

Two rules need the repository a run is for, and live with the runs, not
here (:mod:`embry0.workflows.verification_runs.config`): a
``workflow_repository`` must be of the repository's own owner and not the
repository itself, and a backend without what it needs refuses to run.

The command is dispatched as a workflow input, which anyone who can read the
verify repository's runs reads, and shown on the job page and the pull
request: one that carries a credential written into it is refused, and the
refusal never repeats it. What counts, and what is known to be refused
though it carries none, is :mod:`embry0.command_credentials`'s, and
``command``'s description lists it: a best effort, since a secret belongs in
the credential registry, never in a command. A job reads this section once, when it starts, and
keeps what it read (decision D13 of the spec,
``docs/superpowers/specs/2026-12-10-verification-runs-design.md``).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Annotated, Final, Literal

from pydantic import Field, StringConstraints, ValidationInfo, field_validator

from embry0.command_credentials import credential_in
from embry0.git_refs import REF_RULE, valid_ref
from embry0.settings.registry import Section, SectionModel, refuse_unprintable

#: The backends that run a verification run.
Backend = Literal["github_workflow", "local_runner"]
#: Each backend's name, in the order the settings reference lists them.
BACKENDS: Final[tuple[Backend, ...]] = ("github_workflow", "local_runner")

#: The longest command, in characters. A longer one is refused, never cut.
COMMAND_MAX: Final = 2000
#: The most ``covers`` phrases, and the bounds of each, in characters.
COVERS_MAX: Final = 5
COVER_MIN: Final = 2
COVER_MAX: Final = 60
#: The most ``error_exit_codes``.
ERROR_EXIT_CODES_MAX: Final = 10
#: The most ``local_egress_blocked_probes``.
PROBES_MAX: Final = 20

#: The commit status context embry0 posts: GitHub's context is free text; this keeps it to a name.
_STATUS_CONTEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,99}")
#: ``owner/name`` on GitHub: an owner of 1-39 letters, digits and '-', a name of 1-100 from [A-Za-z0-9._-].
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
#: A workflow file under ``.github/workflows/``: a file name, never a path.
_WORKFLOW_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.ya?ml")
#: An image id on the verify daemon: the content digest, never a name a later pull could move.
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
#: A full commit id, SHA-1 or SHA-256, which a branch is not.
_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
#: ``host:port`` of an egress probe: a host name or an IPv4 address, or an IPv6 address in brackets.
_PROBE = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]{2,45}\]):([0-9]{1,5})")
#: The characters a command may hold beyond printable text: it is a script, so its lines, indents and spaces.
_COMMAND_WHITESPACE: Final = frozenset("\n\t ")
#: The Unicode categories a command may not hold but for those: controls, format characters (bidirectional overrides,
#: zero-width marks) and separators, a no-break space among them, which a shell does not read as a space.
_COMMAND_REFUSED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Zs", "Zl", "Zp"})

#: A ``covers`` phrase as the section takes it; :func:`_check_cover` trims and checks the rest.
Cover = Annotated[str, StringConstraints(max_length=COVER_MAX)]
#: An egress probe target as the section takes it, bounded before :func:`_check_probe` checks it.
Probe = Annotated[str, StringConstraints(max_length=260)]


def _check_command(text: str) -> str:
    """``text`` as a command: empty (off), or at most :data:`COMMAND_MAX` characters of script.

    Never repeats the text in a refusal: it may hold whatever someone pasted.
    """
    if len(text) > COMMAND_MAX:
        raise ValueError(f"the command is longer than {COMMAND_MAX} characters; it is refused, never cut")
    if text and not text.strip():
        raise ValueError(
            "the command is only spaces: it would pass on every head; write a command, or leave it empty to turn "
            "verification runs off"
        )
    if any(
        char not in _COMMAND_WHITESPACE and unicodedata.category(char) in _COMMAND_REFUSED_CATEGORIES for char in text
    ):
        raise ValueError(
            "the command holds a control, format or separator character; it may hold line breaks (\\n, not "
            "\\r\\n), tabs and plain spaces, and no other space, such as a no-break space"
        )
    ending = text.rstrip(" \t\n")
    if (len(ending) - len(ending.rstrip("\\"))) % 2:
        # A run's command is sent without its surrounding whitespace (RunRequest.command), and a last line's
        # backslash then escapes nothing rather than continue the line: what bash -c runs would change.
        raise ValueError(
            "the command's last line ends in a backslash, a line continuation with nothing after it: remove it"
        )
    why = credential_in(text)
    if why is not None:
        raise ValueError(
            f"the command holds {why}; it is sent as a workflow input and shown on the job page, so it never carries "
            "a credential: read one from the environment ($NAME), or move what was read as one into a script in the "
            "repository that the command runs"
        )
    return text


def _check_cover(text: str) -> str:
    phrase = text.strip()
    if not COVER_MIN <= len(phrase) <= COVER_MAX:
        raise ValueError(f"a covers phrase is {COVER_MIN} to {COVER_MAX} characters once trimmed")
    refuse_unprintable(phrase, what="a covers phrase")
    return phrase


def _check_probe(text: str) -> str:
    found = _PROBE.fullmatch(text)
    if found is None or not 1 <= int(found.group(1)) <= 65535:
        raise ValueError("an egress probe is host:port, such as 192.0.2.10:22 or [2001:db8::1]:443")
    return text


class VerificationRunsSettings(SectionModel):
    # --- What runs, and how the job reacts ---------------------------------------------------------------------
    command: str = Field(
        default="",
        description=(
            "The command a verification run runs on the head a job pushed, with bash -c from the root of the "
            "work tree; its exit status is the verdict. Empty, the default, turns verification runs off. It is a "
            "workflow input that anyone who reads the verify repository's runs reads, and it is shown on the job "
            "page: a secret belongs in the credential registry or the job's environment, never here. Refused, never "
            f"cut: more than {COMMAND_MAX} characters; only whitespace; a last line ending in a backslash (a line "
            "continuation into nothing, since a run's command is sent without its surrounding spaces, tabs and line "
            "breaks); a control character but line break and tab, a format character, or a space but the plain one. Refused, as a best effort that reads text with a "
            "small model of the shell (quotes, line continuations, command separators, sh -c), not a shell's parse: "
            "a credential written in, which is a known token shape anywhere, a private key block, a URL with a "
            "password, a credential header (Authorization, PRIVATE-TOKEN, X-API-Key, X-Auth-Token, Cookie) or a "
            "bearer token, a value assigned to a secret's name, or a password given to a flag. "
            "docs/configuration.md (Verification runs) lists each, and the commands refused though they carry "
            "none, which go in a script in the repository that the command runs. A reference ($NAME, ${NAME}, "
            "$(...)) unquoted or in double quotes is never refused; in single quotes $ is literal, but in an "
            "sh -c script it is the inner shell's. The deployment's document or a repository's layer may set it, "
            "not an organization's."
        ),
    )
    backend: Backend = Field(
        default="github_workflow",
        description=(
            "Where a run runs. github_workflow: a workflow_dispatch run of a workflow in a separate private "
            "repository of the same owner (workflow_repository), on GitHub's hosted runners. local_runner: a "
            "container on the deployment's dedicated rootless verify daemon (runner_image)."
        ),
    )
    status_context: str = Field(
        default="",
        description=(
            "The commit status context embry0 posts a run's state under on the head; empty posts none. Merge "
            "approvals read the run itself for this context and leave out any commit status of the same name on the "
            "head, so name a context nothing else posts: reuse one that branch protection requires only when the run "
            "replaces that check, and stop the system that posted it first. A letter or digit, then up to 99 of "
            "letters, digits and . _ / : -."
        ),
    )
    covers: tuple[Cover, ...] = Field(
        default=(),
        max_length=COVERS_MAX,
        description=(
            f"Up to {COVERS_MAX} phrases of {COVER_MIN} to {COVER_MAX} characters, each named once. In a list "
            "where no item carries checked_by, an item whose condition or whose 'shown by', whole or one of its "
            "clauses (split at commas, semicolons, colons, brackets, 'and', 'or' or a dash), is one of these "
            "phrases, compared without case, a leading article or closing punctuation, is shown by the run: its "
            "passing meets the item. A phrase that is only a word inside an item does not mark it: covers: [tests] "
            "leaves 'Add tests for the parser' alone. The phrases mark the list triage drafted or the ticket gave, "
            "once, as it is stored; a person's list keeps the marks the person gave it, so an item a person took "
            "back stays theirs."
        ),
    )
    timeout_minutes_max: int = Field(
        default=120,
        ge=5,
        le=360,
        description=(
            "The longest timeout_minutes a layer may set, in minutes: 5 to 360. The deployment's alone: every "
            "repository's runs spend its runner minutes."
        ),
    )
    timeout_minutes: int = Field(
        default=60,
        ge=5,
        le=360,
        # Checked when left at its default too: a ceiling written below the default refuses it.
        validate_default=True,
        description=(
            "The command's wall clock, from its start, in minutes: 5 to 360, and at most timeout_minutes_max. Past "
            "it the run is timed_out. GitHub's hosted job limit is 6 hours, and its standard runner can take 1.5 to "
            "3 times as long as a large host."
        ),
    )
    queue_timeout_minutes: int = Field(
        default=30,
        ge=1,
        le=240,
        description=(
            "The longest a run waits to start, in a GitHub queue or the local runner's, in minutes: 1 to 240. "
            "A run still waiting then is cancelled and ends in error (queue_timeout)."
        ),
    )
    fix_rounds_max: int = Field(
        default=3,
        ge=0,
        le=5,
        description=(
            "The most fix_rounds a layer may set: 0 to 5. The deployment's alone: each round is another coding run."
        ),
    )
    fix_rounds: int = Field(
        default=2,
        ge=0,
        le=5,
        validate_default=True,
        description=(
            "How many coding runs a failed or timed-out verdict may start, each with the failing output, before "
            "done_when.on_unmet applies: 0 to 5, and at most fix_rounds_max."
        ),
    )
    error_retries_max: int = Field(
        default=2,
        ge=0,
        le=3,
        description="The most error_retries a layer may set: 0 to 3. The deployment's alone: each retry is a run.",
    )
    error_retries: int = Field(
        default=1,
        ge=0,
        le=3,
        validate_default=True,
        description=(
            "How many times a run that ended with no verdict (error) runs again before done_when.on_unmet "
            "applies, with no fix round: there is no verdict to fix, whether the command never ran or its result could "
            "not be trusted. 0 to 3, and at most error_retries_max."
        ),
    )
    error_exit_codes: tuple[int, ...] = Field(
        default=(),
        max_length=ERROR_EXIT_CODES_MAX,
        description=(
            f"Up to {ERROR_EXIT_CODES_MAX} exit codes, 1 to 255, each named once, that mean the command could not "
            "judge the change, such as a gate's INCONCLUSIVE. They count as error, not failed."
        ),
    )
    # --- Backend details ----------------------------------------------------------------------------------------
    workflow_repository: str = Field(
        default="",
        description=(
            "github_workflow: owner/name of the verify repository, a private repository of the same owner that "
            "holds the workflow. It may not be the repository being verified. Empty: runs end in error "
            "(not_configured)."
        ),
    )
    workflow_file: str = Field(
        default="verify.yml",
        description="github_workflow: the workflow's file name under .github/workflows/ of the verify repository.",
    )
    workflow_ref: str = Field(
        default="main",
        description=(
            "github_workflow: the branch of the verify repository the workflow runs from. A branch name, never a "
            "commit id or a refs/ path, so the verify repository can protect it."
        ),
    )
    runner_image: str = Field(
        default="",
        description=(
            "local_runner: the runner image's id on the verify daemon, sha256: and 64 hex digits, never a name "
            "a later pull could move. Empty: runs end in error (not_configured)."
        ),
    )
    runner_cpus_max: int = Field(
        default=8,
        ge=1,
        le=256,
        description="local_runner: the most CPUs a layer may give a runner (runner_cpus). The deployment's alone.",
    )
    runner_cpus: int = Field(
        default=4,
        ge=1,
        le=256,
        # Checked when left at its default too: a ceiling written below the default refuses it.
        validate_default=True,
        description="local_runner: the runner container's CPU limit. At most runner_cpus_max.",
    )
    runner_memory_gib_max: int = Field(
        default=16,
        ge=1,
        le=1024,
        description=(
            "local_runner: the most memory, in GiB, a layer may give a runner (runner_memory_gib). The "
            "deployment's alone."
        ),
    )
    runner_memory_gib: int = Field(
        default=8,
        ge=1,
        le=1024,
        # Checked when left at its default too: a ceiling written below the default refuses it.
        validate_default=True,
        description="local_runner: the runner container's memory limit, in GiB. At most runner_memory_gib_max.",
    )
    runner_pids_max: int = Field(
        default=8192,
        ge=64,
        le=32768,
        description="local_runner: the most runner_pids a layer may set: 64 to 32768. The deployment's alone.",
    )
    runner_pids: int = Field(
        default=4096,
        ge=64,
        le=32768,
        validate_default=True,
        description="local_runner: the runner container's process limit: 64 to 32768, and at most runner_pids_max.",
    )
    # --- The deployment's own -----------------------------------------------------------------------------------
    local_max_concurrent: int = Field(
        default=1,
        ge=0,
        le=8,
        description=(
            "local_runner: how many runs run at once, 0 to 8; the rest wait first in, first out. 0 starts none: "
            "queued runs wait, then end in error (queue_timeout)."
        ),
    )
    output_tail_kib: int = Field(
        default=64,
        ge=4,
        le=512,
        description="How much of the end of a run's output is kept, in KiB: 4 to 512.",
    )
    poll_seconds_max: int = Field(
        default=60,
        ge=5,
        le=600,
        description="github_workflow: the longest wait between two reads of a run, in seconds: 5 to 600.",
    )
    poll_seconds_min: int = Field(
        default=15,
        ge=5,
        le=600,
        # Checked when left at its default too: a ceiling written below the default refuses it.
        validate_default=True,
        description=(
            "github_workflow: the wait between two reads of a run while it is queued, in seconds, doubling up to "
            "poll_seconds_max once it runs. At most poll_seconds_max."
        ),
    )
    cache_max_age_days: int = Field(
        default=7,
        ge=1,
        le=90,
        description=(
            "local_runner: the age, in days, at which a repository's cache volume on the verify daemon is "
            "replaced: 1 to 90."
        ),
    )
    local_probe_image: str = Field(
        default="",
        description=(
            "local_runner: the id of the image, on the verify daemon, that embry0 checks and cleans the daemon with: "
            "bash and timeout (coreutils) are all it needs. The deployment's own, so no repository's runner_image "
            "can fail a check every repository depends on. Empty: the deployment's runner_image. With neither, no "
            "local run starts."
        ),
    )
    local_egress_blocked_probes: tuple[Probe, ...] = Field(
        default=(),
        max_length=PROBES_MAX,
        description=(
            f"local_runner: up to {PROBES_MAX} host:port targets the egress self-test must find unreachable from "
            "a container on the verify daemon, such as the host's LAN address and SSH port: targets the "
            "provisioning check showed reachable without the egress rules. Each names an IP address, never a host "
            "name: one that does not resolve would read as blocked. A list that is empty, or holds a name, fails "
            "the self-test, so a test of nothing never reads as passing."
        ),
    )
    local_egress_open_probe: Probe = Field(
        default="registry-1.docker.io:443",
        description="local_runner: a host:port target the egress self-test must reach.",
    )

    @field_validator("command")
    @classmethod
    def _command(cls, value: str) -> str:
        return _check_command(value)

    @field_validator("status_context")
    @classmethod
    def _status_context(cls, value: str) -> str:
        if value and _STATUS_CONTEXT.fullmatch(value) is None:
            raise ValueError(
                "a status context is a letter or digit, then up to 99 of letters, digits and . _ / : -, or empty"
            )
        return value

    @field_validator("covers")
    @classmethod
    def _covers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        phrases = tuple(_check_cover(text) for text in value)
        if len({phrase.casefold() for phrase in phrases}) != len(phrases):
            raise ValueError("name each covers phrase once")
        return phrases

    @field_validator("error_exit_codes")
    @classmethod
    def _error_exit_codes(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(not 1 <= code <= 255 for code in value):
            raise ValueError("an error exit code is 1 to 255: 0 is a pass")
        if len(set(value)) != len(value):
            raise ValueError("name each error exit code once")
        return value

    @field_validator("workflow_repository")
    @classmethod
    def _workflow_repository(cls, value: str) -> str:
        if value and (_REPOSITORY.fullmatch(value) is None or value.rsplit("/", 1)[1] in {".", ".."}):
            raise ValueError("the verify repository is owner/name on GitHub, such as acme/verify, or empty")
        return value

    @field_validator("workflow_file")
    @classmethod
    def _workflow_file(cls, value: str) -> str:
        if _WORKFLOW_FILE.fullmatch(value) is None:
            raise ValueError("the workflow file is a file name ending .yml or .yaml, such as verify.yml, never a path")
        return value

    @field_validator("workflow_ref")
    @classmethod
    def _workflow_ref(cls, value: str) -> str:
        if not valid_ref(value) or value.startswith("refs/") or _SHA.fullmatch(value) is not None:
            raise ValueError(f"the workflow ref is a branch name ({REF_RULE}), never a commit id or a refs/ path")
        return value

    @field_validator("runner_image", "local_probe_image")
    @classmethod
    def _image(cls, value: str) -> str:
        if value and _IMAGE_ID.fullmatch(value) is None:
            raise ValueError("a local image is named by an image id, sha256: and 64 lowercase hex digits, or empty")
        return value

    @field_validator("timeout_minutes", "fix_rounds", "error_retries", "runner_pids")
    @classmethod
    def _within_ceiling(cls, value: int, info: ValidationInfo) -> int:
        key = str(info.field_name)
        ceiling = info.data.get(f"{key}_max")
        if ceiling is not None and value > ceiling:
            raise ValueError(f"{key} is more than {key}_max allows")
        return value

    @field_validator("runner_cpus")
    @classmethod
    def _runner_cpus(cls, value: int, info: ValidationInfo) -> int:
        ceiling = info.data.get("runner_cpus_max")
        if ceiling is not None and value > ceiling:
            raise ValueError("runner_cpus is more than runner_cpus_max allows")
        return value

    @field_validator("runner_memory_gib")
    @classmethod
    def _runner_memory_gib(cls, value: int, info: ValidationInfo) -> int:
        ceiling = info.data.get("runner_memory_gib_max")
        if ceiling is not None and value > ceiling:
            raise ValueError("runner_memory_gib is more than runner_memory_gib_max allows")
        return value

    @field_validator("poll_seconds_min")
    @classmethod
    def _poll_seconds_min(cls, value: int, info: ValidationInfo) -> int:
        longest = info.data.get("poll_seconds_max")
        if longest is not None and value > longest:
            raise ValueError("poll_seconds_min is more than poll_seconds_max")
        return value

    @field_validator("local_egress_blocked_probes")
    @classmethod
    def _blocked_probes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        probes = tuple(_check_probe(text) for text in value)
        if len({probe.lower() for probe in probes}) != len(probes):
            raise ValueError("name each blocked probe once")
        return probes

    @field_validator("local_egress_open_probe")
    @classmethod
    def _open_probe(cls, value: str) -> str:
        return _check_probe(value)


#: The keys an organization's layer may set: what runs and how a job reacts, and the backend details, but the command.
_ORG_KEYS: Final = frozenset(
    {
        "backend",
        "status_context",
        "covers",
        "timeout_minutes",
        "queue_timeout_minutes",
        "fix_rounds",
        "error_retries",
        "error_exit_codes",
        "workflow_repository",
        "workflow_file",
        "workflow_ref",
        "runner_image",
        "runner_cpus",
        "runner_memory_gib",
        "runner_pids",
    }
)

VERIFICATION_RUNS = Section(
    name="verification_runs",
    model=VerificationRunsSettings,
    summary=(
        "A check a job's sandbox cannot run, such as a gate that needs Docker, run by embry0 on the head the job "
        "pushed: on a workflow of a separate verify repository or a dedicated rootless daemon, with fix rounds on "
        "a failure."
    ),
    # Spec 2026-12-10, section 5: the command is what a repository's own checks
    # are, so the deployment or the repository sets it, never an organization
    # for every repository at once. The rest of what runs and how a job reacts
    # is each repository's convention, its organization's too. The ceilings,
    # the local runner's concurrency, the output kept, the polling and the
    # egress self-test are one deployment's runner and GitHub budget, shared by
    # every repository.
    org_keys=_ORG_KEYS,
    repo_keys=_ORG_KEYS | {"command"},
)
