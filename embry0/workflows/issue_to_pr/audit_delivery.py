"""A context audit's checked patch, committed on the job's own branch (ADR 0022).

The context-auditor ends its report with the patch it checked with
``git apply --check`` against a copy of the workspace, in a ``diff`` fenced
block under a ``## Pull`` heading. When the job's repository reads
``context_audit.open_prs`` on (its organization's or its own layer of the
settings document, #170), the output step applies that patch to the
workspace, commits it on the one branch the sandbox may push, and pushes it
through the git proxy. The step then hands the executor the branch, a title
and a body, and the executor opens the pull request at completion the way it
opens one for any branch a job pushed and did not deliver.

The patch is read from the report rather than from a file the prompt names:
a builtin agent's prompt reaches a deployment's stored row only when the row
is first created, so a prompt change would not reach the agents already
running, and the report is what a person reviews anyway.

Nothing here fails the job: a report with no patch, an audit that found
nothing, an earlier audit's pull request still open, a patch whose hunks
have no file headers, or a patch that no longer applies each leaves the
findings in the report and opens nothing.
"""

from __future__ import annotations

import re
from typing import Any

import structlog
from langchain_core.runnables import RunnableConfig

from embry0.execution import sandbox_files, sandbox_git
from embry0.orchestration.branch_names import job_push_branch, shared_branch_name
from embry0.services.context_audit import report_counts

logger = structlog.get_logger(__name__)

#: The staged patch's bare name; it lands in a root-only drop directory the
#: agent cannot plant into, and the git step applies it from there.
PATCH_NAME = "context-audit.diff"

#: The workspace the job's repository is cloned into.
WORKSPACE = "/workspace"

# The first ``diff`` fenced block: a fence of three backticks or more, closed
# by a line holding the same fence. A line inside a diff always starts with a
# space, a sign, ``@``, ``\`` or a header word, so no line of it closes the
# fence early.
_DIFF_BLOCK = re.compile(r"^(?P<fence>`{3,})diff[^\n]*\n(?P<body>.*?)\n(?P=fence)[ \t]*$", re.MULTILINE | re.DOTALL)
_PULL_HEADING = re.compile(r"^#{2,3}[ \t]+Pull\b.*$", re.MULTILINE)
_STALE_LINE = re.compile(r"^Stale:[ \t]*\d+[ \t]*$", re.MULTILINE)
# A hunk's header line, with its old and new line counts (1 when left out), as git reads it.
_HUNK = re.compile(r"^@@ -\d+(?:,(?P<old>\d+))? \+\d+(?:,(?P<new>\d+))? @@")
#: The lines git reads after a ``diff --git`` line as that file's header; one of them makes it a header.
_GIT_HEADER_LINES = (
    *("--- ", "+++ ", "index ", "old mode ", "new mode ", "deleted file mode ", "new file mode "),
    *("similarity index ", "dissimilarity index ", "rename from ", "rename to ", "rename old ", "rename new "),
    *("copy from ", "copy to "),
)

_NOTE = (
    "Opened by the embry0 orchestrator from the patch the context audit checked with `git apply --check`. "
    "It changes only the files that steer coding agents. Review it before merging; close it unmerged to "
    "discard it, and the next audit starts over."
)


def report_patch(report: str | None) -> str | None:
    """The patch the report carries: the first ``diff`` block under its ``## Pull`` heading, else anywhere.

    None when the report carries no such block, such as one whose audit
    found nothing certain enough to fix, or one cut before its patch.
    """
    if not report:
        return None
    heading = _PULL_HEADING.search(report)
    match = _DIFF_BLOCK.search(report, heading.end() if heading else 0) or _DIFF_BLOCK.search(report)
    if match is None:
        return None
    body = match.group("body").strip("\n")
    return body + "\n" if body.strip() else None


def headerless_hunk(patch: str) -> str | None:
    """The first hunk of ``patch`` without a file header of its own, as ``line N: @@ ...``; None when every hunk has one.

    git reads a hunk only right under its file's header or right after an
    earlier hunk of that file. The header is a ``---`` line followed by a
    ``+++`` line, or a ``diff --git`` line followed by at least one line git
    reads as part of it (``---``, ``+++``, ``index``, a mode, a rename or a
    copy); a ``diff --git`` line alone is not one. Any other line between a
    file's last hunk and the next hunk ends that file. A hunk anywhere in the
    patch without one makes git refuse the whole patch ("patch fragment
    without header"), with or without ``--unidiff-zero``; a report cut to fit
    can lose a file's header lines and keep its hunks.

    Each hunk's body is read by its line counts, so a removed line that reads
    ``--- ...`` is not taken for a header. A patch whose counts do not add up
    is left for git to refuse. Lines end at ``\\n`` alone, as git's do:
    :meth:`str.splitlines` also breaks at ``\\r``, ``\\v``, ``\\f``, ``\\x1c`` to
    ``\\x1e``, ``\\x85`` and U+2028/U+2029, which would split one line of a hunk
    in two and throw its count off.
    """
    lines = patch.split("\n")
    if lines[-1] == "":
        lines.pop()  # the newline that ends the last line starts no line of its own
    headed = False  # a header or a hunk ends right above this line, so a hunk may start here
    in_git_header = False  # since the last ``diff --git`` line, only lines git reads as its header
    index = 0
    while index < len(lines):
        line = lines[index]
        hunk = _HUNK.match(line)
        if hunk is None:
            if line.startswith("diff --git "):
                headed, in_git_header = False, True
            elif in_git_header and line.startswith(_GIT_HEADER_LINES):
                headed = True
            elif line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ "):
                headed, in_git_header = True, False
                index += 1
            else:
                headed = in_git_header = False
            index += 1
            continue
        if not headed:
            return f"line {index + 1}: {line[:120]}"
        old = int(hunk["old"] if hunk["old"] is not None else 1)
        new = int(hunk["new"] if hunk["new"] is not None else 1)
        index += 1
        while old > 0 or new > 0:
            if index >= len(lines):
                return None
            body = lines[index]
            if body[:1] in ("", " "):  # git reads an empty line as an empty context line
                old, new = old - 1, new - 1
            elif body[0] == "-":
                old -= 1
            elif body[0] == "+":
                new -= 1
            elif body[0] != "\\":
                return None
            if old < 0 or new < 0:
                return None
            index += 1
        while index < len(lines) and lines[index].startswith("\\"):
            index += 1
        headed, in_git_header = True, False
    return None


def report_findings(report: str) -> str:
    """The report without the agent's opening lines and without its patch: what a pull request's body shows.

    From the ``Stale:`` line the report starts with, when it has one, to the
    ``## Pull`` heading, when it has one.
    """
    start = _STALE_LINE.search(report)
    text = report[start.start() :] if start else report
    heading = _PULL_HEADING.search(text)
    return (text[: heading.start()] if heading else text).strip()


def open_audit_pr(open_prs: list[dict[str, Any]] | None, task: str | None) -> dict[str, Any] | None:
    """An open pull request an earlier context audit of the repository opened, when the open-PR list names one.

    Every context audit's task starts the same way, so every audit derives
    the same shared branch name and pushes that name plus its own job id.
    """
    stem = shared_branch_name(issue_id=None, task=task) + "-"
    return next((pr for pr in open_prs or [] if str(pr.get("head_ref") or "").startswith(stem)), None)


def _title(stale: int) -> str:
    return f"docs: correct {stale} outdated {'claim' if stale == 1 else 'claims'} in agent instruction files"


def _body(stale: int, findings: str) -> str:
    claims = "claim" if stale == 1 else "claims"
    return (
        f"The context audit checked the files that steer coding agents in this repository against the code "
        f"and its history, and found {stale} outdated {claims}. This pull request applies the fixes it was "
        f"certain of; the table lists every finding, those left for a person included.\n\n{findings}"
    )


async def deliver_audit_patch(state: dict[str, Any], config: RunnableConfig, report: str) -> dict[str, Any]:
    """Commit and push the report's patch on the job's branch; the state the executor opens the PR from.

    Returns ``branch_name``, ``developer_summary`` (the body), ``pr_title``
    and ``pr_note``, or ``{}`` when nothing was pushed. Never raises.
    """
    job_id = state.get("job_id")
    stale, _files = report_counts(report)
    patch = report_patch(report)
    if not stale or patch is None:
        logger.info("context_audit_pr_skipped", job_id=job_id, reason="no patch" if stale else "nothing stale")
        return {}
    headerless = headerless_hunk(patch)
    if headerless is not None:
        logger.warning(
            "context_audit_pr_skipped",
            job_id=job_id,
            reason="hunk without file headers",
            hunk=headerless,
            first_lines="\n".join(patch.splitlines()[:3])[:300],
        )
        return {}
    earlier = open_audit_pr(state.get("open_prs"), state.get("task"))
    if earlier is not None:
        logger.info(
            "context_audit_pr_skipped", job_id=job_id, reason="earlier audit's PR open", pr=earlier.get("number")
        )
        return {}
    configurable = (config or {}).get("configurable", {}) if isinstance(config, dict) else {}
    docker = configurable.get("docker")
    container = state.get("sandbox_container_id")
    if docker is None or not container:
        logger.warning("context_audit_pr_skipped", job_id=job_id, reason="no sandbox")
        return {}
    branch = job_push_branch(
        issue_id=state.get("issue_id"), task=state.get("task"), job_id=job_id, context=state.get("context")
    )
    message = _title(stale)
    # The workspace is the job's own clone at the commit the audit read. Tracked
    # files go back to that commit before the patch (the audit works on a copy,
    # so this only undoes what an agent should not have left); the untracked
    # deliverables directory stays. A zero-context hunk, which the auditor
    # emits for a one-line change, needs --unidiff-zero. When neither attempt
    # applies the patch, the retry's error, the one that decided, is written
    # first and the first attempt's after it, each labelled: a zero-context
    # patch fails the first attempt in every file, and the log keeps 300
    # characters.
    try:
        patch_path = await sandbox_files.put_bytes_for_reader(docker, container, patch.encode(), name=PATCH_NAME)
    except Exception as exc:  # noqa: BLE001 - the findings stay in the report
        logger.warning("context_audit_pr_not_pushed", job_id=job_id, branch=branch, error=str(exc)[:300])
        return {}
    g = sandbox_git.git
    apply = (
        f"(first=$({g('apply', '--index', patch_path)} 2>&1)"
        f" || retry=$({g('apply', '--index', '--unidiff-zero', patch_path)} 2>&1)"
        """ || { printf 'git apply --unidiff-zero: %s\\ngit apply: %s\\n' "$retry" "$first" >&2; exit 1; })"""
    )
    script = " && ".join(
        [
            "set -e",
            g("reset", "-q", "--hard", "HEAD"),
            g("checkout", "-q", "-B", branch),
            apply,
            g("commit", "-q", "-m", message),
            g("push", "-q", "origin", "HEAD:refs/heads/" + branch),
        ]
    )
    try:
        await sandbox_git.run(
            docker,
            container,
            sandbox_git.script(script, repo=WORKSPACE),
            step=sandbox_git.GitStep.AUDIT_DELIVERY,
            timeout=180,
            job_id=job_id,
        )
    except Exception as exc:  # noqa: BLE001 - the findings stay in the report
        # A refusal's message names the keys and how to clear them; it is cut at 1000, not 300.
        refused = sandbox_git.refusal_of(exc)
        logger.warning(
            "context_audit_pr_not_pushed",
            job_id=job_id,
            branch=branch,
            error=str(exc)[: 1000 if refused else 300],
            refused=refused is not None,
        )
        return {}
    finally:
        await sandbox_files.discard_drop(docker, container, patch_path)
    logger.info("context_audit_pr_pushed", job_id=job_id, branch=branch, stale=stale)
    return {
        "branch_name": branch,
        "developer_summary": _body(stale, report_findings(report)),
        "pr_title": message,
        "pr_note": _NOTE,
    }
