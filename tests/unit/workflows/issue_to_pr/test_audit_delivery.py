"""A context audit's checked patch becomes a pull request when its organization asks for one (ADR 0022)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from embry0.execution import sandbox_git
from embry0.orchestration.branch_names import job_push_branch
from embry0.services.context_audit import audit_task
from embry0.workflows.issue_to_pr import audit_delivery
from embry0.workflows.issue_to_pr.audit_delivery import (
    deliver_audit_patch,
    open_audit_pr,
    report_findings,
    report_patch,
)
from tests.fixtures.sandbox_git_local import local_config, localize, readable

#: What the staging fake returns as the staged (drop) path.
DROP_PATH = "/run/embry0/drop/deadbeef/context-audit.diff"

PATCH = (
    "--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -12,3 +12,3 @@\n ```bash\n-old line\n+new line\n ```\n"
    "@@ -40 +40 @@\n-two backends\n+every backend\n"
)
REPORT = (
    "I'll audit the steering files at the named commit first.\n\n"
    "Stale: 2\nFiles: 1\n\n## Findings\n\n| Severity | Location | Claim | Evidence | Fix |\n|---|---|---|---|---|\n"
    "| misleads | CLAUDE.md:12 | old line | src/x.py:3 | new line |\n\n"
    "Coverage: checked 40.\n\n## Pull\n\n`git apply --check` exited 0.\n\n"
    f"````diff\n{PATCH}````\n\n### Unverifiable\n\nNone.\n"
)


class FakeDocker:
    def __init__(self, fail: str | None = None) -> None:
        self.staged: list[tuple[bytes, bool]] = []  # (bytes, as_root)
        self.commands: list[list[str]] = []
        self.fail = fail

    def build_exec_cmd(self, container: str, command: list[str], **kw: Any) -> list[str]:
        user = ["-u", kw["user"]] if kw.get("user") else []
        return ["docker", "exec", *user, container, *command]

    async def copy_bytes_into(
        self, *a, **k
    ):  # the removed API — present only so a pre-change tree reaches an assertion
        return None

    async def run_cmd(self, cmd: list[str], timeout: int = 0, stdin_data: bytes | None = None) -> str:
        self.commands.append(cmd)
        if "python3" in cmd:  # a sandbox_files staging write
            self.staged.append((stdin_data or b"", cmd[:4] == ["docker", "exec", "-u", "root"]))
            return DROP_PATH
        if self.fail:
            raise RuntimeError(self.fail)
        return ""


def _state(**extra: Any) -> dict[str, Any]:
    return {
        "job_id": "job-3f2a9c1e5b7d",
        "issue_id": None,
        "task": "Audit the files that steer a coding agent in acme/web for statements that are stale or wrong.",
        "context": {"type": "git", "repo": "acme/web"},
        "sandbox_container_id": "C1",
        "open_pr": True,
        **extra,
    }


def _config(docker: Any) -> dict[str, Any]:
    return {"configurable": {"docker": docker}}


# ---- reading the report ----


def test_the_patch_is_the_diff_block_under_the_pull_heading_whatever_its_fence() -> None:
    assert report_patch(REPORT) == PATCH, "a ``` line inside the diff does not close a four-backtick fence"
    assert report_patch(REPORT.replace("````", "```")) == PATCH, "every diff line has a prefix, so none closes it"
    early = "```diff\n-a\n+b\n```\n\n" + REPORT
    assert report_patch(early) == PATCH, "the block under ## Pull wins over an earlier one"
    assert report_patch("Stale: 0\nFiles: 1\n\n## Findings\n") is None
    assert report_patch(None) is None and report_patch("") is None


def test_the_body_is_the_findings_without_the_agents_opening_or_the_patch() -> None:
    findings = report_findings(REPORT)
    assert findings.startswith("Stale: 2\nFiles: 1")
    assert "| misleads | CLAUDE.md:12 |" in findings and "Coverage: checked 40." in findings
    assert "I'll audit" not in findings and "+new line" not in findings and "Unverifiable" not in findings


def test_an_earlier_audits_open_pr_is_found_by_its_branch() -> None:
    task = _state()["task"]
    earlier_branch = job_push_branch(issue_id=None, task=task, job_id="job-aaaaaaaaaaaa")
    prs = [
        {"number": 4, "head_ref": "embry0/iss-1234-fix-the-thing"},
        {"number": 7, "head_ref": earlier_branch},
    ]
    assert open_audit_pr(prs, task) == prs[1]
    assert open_audit_pr(prs[:1], task) is None and open_audit_pr(None, task) is None


def test_every_audit_of_any_repository_shares_the_branch_stem() -> None:
    """The open-PR check reads the stem every audit's task derives; a change to
    the task's first words that broke that would let a second PR stack up."""
    from embry0.services.context_audit import RepoContext
    from embry0.services.instruction_files import DEFAULT_RULES

    tasks = [
        audit_task(RepoContext(repo=r, head_sha="1" * 40, files=("CLAUDE.md",), fingerprint="f", rules=DEFAULT_RULES))
        for r in ("a/b", "c/d")
    ]
    stems = {job_push_branch(issue_id=None, task=t, job_id="job-0").rsplit("-", 1)[0] for t in tasks}
    assert len(stems) == 1, stems


# ---- delivering ----


@pytest.mark.asyncio
async def test_the_patch_is_committed_on_the_jobs_own_branch_and_pushed() -> None:
    docker = FakeDocker()
    state = _state()
    out = await deliver_audit_patch(state, _config(docker), REPORT)
    branch = job_push_branch(issue_id=None, task=state["task"], job_id=state["job_id"], context=state["context"])
    assert out["branch_name"] == branch, "the one branch the sandbox's git-proxy enrolment lets it push"
    assert docker.staged == [(PATCH.encode(), True)], "the patch is staged as root, not copied to an agent path"
    git_cmd = next(c for c in docker.commands if "bash" in c and "embry0_git_repo" in c[-1])
    script = readable(git_cmd)
    assert "embry0_git_repo /workspace" in git_cmd[-1], "the workspace is checked before embry0 runs git in it"
    assert f"git checkout -q -B {branch}" in script
    assert f"git apply --index {DROP_PATH}" in script and "--unidiff-zero" in script
    assert "2>/dev/null" not in script, "the first apply's error is thrown away, so the log shows only the second's"
    assert f"git push --no-recurse-submodules -q origin HEAD:refs/heads/{branch}" in script
    assert out["pr_title"] == "docs: correct 2 outdated claims in agent instruction files"
    assert "found 2 outdated claims" in out["developer_summary"]
    assert "| misleads | CLAUDE.md:12 |" in out["developer_summary"]
    assert "+new line" not in out["developer_summary"], "the PR's diff shows the patch; the body does not repeat it"
    assert "git apply --check" in out["pr_note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report", "extra", "reason"),
    [
        ("Stale: 0\nFiles: 3\n\n## Findings\n", {}, "nothing stale"),
        (REPORT.split("## Pull")[0], {}, "no patch"),
        (
            REPORT,
            {"open_prs": [{"number": 7, "head_ref": "embry0/unknown-audit-the-files-that-steer-a-c-aaaaaaaa"}]},
            "earlier audit's PR open",
        ),
        (REPORT, {"sandbox_container_id": None}, "no sandbox"),
    ],
)
async def test_nothing_is_pushed_without_a_patch_or_while_an_earlier_pr_is_open(
    report: str, extra: dict[str, Any], reason: str
) -> None:
    docker = FakeDocker()
    with patch.object(audit_delivery, "logger") as log:
        assert await deliver_audit_patch(_state(**extra), _config(docker), report) == {}
    assert docker.commands == [] and docker.staged == []
    logged = [c.kwargs.get("reason") for c in log.info.call_args_list + log.warning.call_args_list]
    assert reason in logged, logged


#: The report's first hunk with its file's ``---``/``+++`` lines cut, as a report cut to fit can leave it.
HEADERLESS = "@@ -12,3 +12,3 @@\n ```bash\n-old line\n+new line\n ```\n"
#: A second file's hunk under its ``diff --git`` line alone: its ``---``/``+++`` lines were cut.
SECOND_FILE_CUT = PATCH + "diff --git a/AGENTS.md b/AGENTS.md\n@@ -5 +5 @@\n-old rule\n+new rule\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("patch_text", "hunk"),
    [(HEADERLESS, "line 1: @@ -12,3 +12,3 @@"), (SECOND_FILE_CUT, "line 12: @@ -5 +5 @@")],
    ids=["first file", "second file"],
)
async def test_a_patch_whose_hunk_has_no_file_header_is_not_staged(patch_text: str, hunk: str) -> None:
    """git refuses a hunk with no file header of its own, with or without --unidiff-zero, so
    delivering one only fails at the apply step. It is skipped, and the log names the hunk."""
    report = REPORT.replace(PATCH, patch_text)
    assert report_patch(report) == patch_text, "the report must carry the headerless hunk as its patch"
    docker = FakeDocker()
    with patch.object(audit_delivery, "logger") as log:
        out = await deliver_audit_patch(_state(), _config(docker), report)
    assert docker.staged == [], "a patch git refuses whole is staged"
    assert docker.commands == [], "a patch git refuses whole is handed to git apply"
    assert out == {}, f"a patch git refuses whole is reported as pushed: {out}"
    skipped = [
        c.kwargs
        for c in log.info.call_args_list + log.warning.call_args_list
        if c.args == ("context_audit_pr_skipped",)
    ]
    assert [s.get("reason") for s in skipped] == ["hunk without file headers"], f"the skip is not logged: {skipped}"
    assert skipped[0].get("hunk") == hunk, f"the log does not name the hunk: {skipped[0]}"
    assert skipped[0]["first_lines"] == "\n".join(patch_text.splitlines()[:3]), (
        "the log does not show the patch's start"
    )


@pytest.mark.parametrize(
    "patch_text",
    [
        PATCH,
        HEADERLESS,
        "diff --git a/CLAUDE.md b/CLAUDE.md\nindex 1111111..2222222 100644\n" + PATCH,
        HEADERLESS + PATCH,
        "--- a/CLAUDE.md\n@@ -40 +40 @@\n-two backends\n+every backend\n",
        "diff --git a/CLAUDE.md b/CLAUDE.md\n" + HEADERLESS,
        "diff --git a/CLAUDE.md b/CLAUDE.md\nindex 1111111..2222222 100644\n" + HEADERLESS,
        SECOND_FILE_CUT,
        PATCH + "\n@@ -5 +5 @@\n-old rule\n+new rule\n",
        PATCH
        + "diff --git a/AGENTS.md b/AGENTS.md\n--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ -5 +5 @@\n-old rule\n+new rule\n",
        "--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -3,2 +3,2 @@\n--- old note\n+++ new note\n x\n\n@@ -9 +9 @@\n-a\n+b\n",
    ],
    ids=[
        "headers",
        "no headers",
        "git headers",
        "hunk before headers",
        "no +++ line",
        "git line alone",
        "git and index lines",
        "second file: git line alone",
        "second file: after a blank line",
        "second file: headers",
        "removed lines that read as headers",
    ],
)
def test_a_headerless_hunk_is_what_git_refuses_as_one(tmp_path: Any, patch_text: str) -> None:
    """The check is git's own rule, read off git: each patch is one git calls headerless exactly
    when the check does, in both apply modes the delivery tries."""
    import subprocess

    check = getattr(audit_delivery, "headerless_hunk", None)
    assert check is not None, "the delivery has no check for a hunk without a file header"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "p.diff").write_text(patch_text)
    for mode in ([], ["--unidiff-zero"]):
        checked = subprocess.run(
            ["git", "-C", str(tmp_path), "apply", "--check", *mode, "p.diff"], capture_output=True, text=True
        )
        refused = "without header" in checked.stderr
        assert bool(check(patch_text)) == refused, (
            f"git {'refuses' if refused else 'accepts'} the headers of {patch_text!r} {mode}: {checked.stderr}"
        )


#: The characters :meth:`str.splitlines` ends a line at and git does not.
NOT_LINE_BREAKS = ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"]


@pytest.mark.parametrize("char", NOT_LINE_BREAKS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_line_break_only_python_reads_keeps_the_hunk_whole(tmp_path: Path, char: str) -> None:
    """git ends a line at \\n alone. A context line holding a character splitlines() also breaks at
    is one line of the hunk, or its count runs out early, the file's next hunk reads as headerless
    and a patch git applies is skipped."""
    patch_text = (
        f"--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -1,3 +1,3 @@\n x1\n-x2\n+X2\n x3{char}  tail\n@@ -9 +9 @@\n-a\n+b\n"
    )
    found = audit_delivery.headerless_hunk(patch_text)
    assert found is None, f"a context line holding {char!r} was split in two, and {found} reads as headerless"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "p.diff").write_bytes(patch_text.encode())
    checked = subprocess.run(["git", "-C", str(tmp_path), "apply", "--check", "p.diff"], capture_output=True, text=True)
    assert "without header" not in checked.stderr, f"git ends a line at {char!r} too: {checked.stderr}"


# ---- applying for real: embry0's git script, run here behind its prelude ----

needs_git = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None, reason="needs git and bash")

#: Three files' one-line fixes as zero-context hunks, as the auditor writes them; the last one's removed line is stale.
THREE_FILES = (
    "--- a/CLAUDE.md\n+++ b/CLAUDE.md\n@@ -4 +4 @@\n-line 4\n+LINE 4\n"
    "--- a/.claude/skills/release-notes/SKILL.md\n+++ b/.claude/skills/release-notes/SKILL.md\n"
    "@@ -9 +9 @@\n-step 9\n+STEP 9\n"
    "--- a/services/api/AGENTS.md\n+++ b/services/api/AGENTS.md\n@@ -12 +12 @@\n-rule twelve\n+RULE 12\n"
)


class LocalDocker:
    """The delivery's commands, run on this machine: the staged patch is a file, and the git script runs
    behind embry0's prelude pointed at a test config. A failed script raises as ``run_cmd`` does."""

    def __init__(self, workspace: Path, config: Path) -> None:
        self.workspace = workspace
        self.config = config

    def build_exec_cmd(self, container: str, command: list[str], **kw: Any) -> list[str]:
        return ["docker", "exec", container, *command]

    async def run_cmd(self, cmd: list[str], timeout: int = 0, stdin_data: bytes | None = None, **kw: Any) -> str:
        argv = cmd[3:]
        if argv[:1] == ["python3"]:  # the staging write
            staged = self.workspace.parent / "context-audit.diff"
            staged.write_bytes(stdin_data or b"")
            return str(staged)
        if argv[:2] == ["bash", "-c"] and sandbox_git.REFUSED_MARK in argv[2]:
            done = subprocess.run(localize(argv, self.config), capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if done.returncode != 0:
                raise RuntimeError(f"Docker command failed: {done.stderr.strip() or f'exit code {done.returncode}'}")
            return done.stdout
        return ""  # discarding the drop


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The job's clone: the three files at twenty lines each, committed."""
    ws = tmp_path / "ws"
    for path, word in (("CLAUDE.md", "line"), (".claude/skills/release-notes/SKILL.md", "step")):
        (ws / path).parent.mkdir(parents=True, exist_ok=True)
        (ws / path).write_text("".join(f"{word} {n}\n" for n in range(1, 21)))
    (ws / "services/api").mkdir(parents=True)
    (ws / "services/api/AGENTS.md").write_text("".join(f"rule {n}\n" for n in range(1, 21)))
    _git(ws, "init", "-q")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "base")
    monkeypatch.setattr(audit_delivery, "WORKSPACE", str(ws))
    return ws


@needs_git
@pytest.mark.asyncio
async def test_a_patch_that_applies_neither_way_logs_the_deciding_error_first(workspace: Path, tmp_path: Path) -> None:
    """Without --unidiff-zero a zero-context patch fails in every file, which says nothing; the retry names
    the one stale file. The log keeps 300 characters, so the retry's error comes first."""
    docker = LocalDocker(workspace, local_config(tmp_path / "cfg"))
    with capture_logs() as logs:
        assert await deliver_audit_patch(_state(), _config(docker), REPORT.replace(PATCH, THREE_FILES)) == {}
    (failed,) = [e for e in logs if e["event"] == "context_audit_pr_not_pushed"]
    error = failed["error"]
    assert error.find("patch failed") == error.find("patch failed: services/api/AGENTS.md:12"), (
        f"the logged error does not open with the --unidiff-zero attempt's, which names the stale file: {error!r}"
    )
    assert "--unidiff-zero" in error[: error.find("patch failed")], f"the deciding error is not labelled: {error!r}"
    assert _git(workspace, "status", "--porcelain") == "", "a patch that does not apply left changes behind"


@needs_git
@pytest.mark.asyncio
async def test_a_zero_context_patch_is_applied_by_the_retry_and_committed(workspace: Path, tmp_path: Path) -> None:
    docker = LocalDocker(workspace, local_config(tmp_path / "cfg"))
    report = REPORT.replace(PATCH, THREE_FILES.replace("-rule twelve", "-rule 12"))
    with capture_logs() as logs:
        await deliver_audit_patch(_state(), _config(docker), report)
    committed = [line for line in _git(workspace, "show", "--name-only", "--format=%s", "HEAD").split("\n") if line]
    assert committed == [
        "docs: correct 2 outdated claims in agent instruction files",
        ".claude/skills/release-notes/SKILL.md",
        "CLAUDE.md",
        "services/api/AGENTS.md",
    ], f"the retry did not apply and commit the patch: {committed} {logs}"


@pytest.mark.asyncio
async def test_a_patch_that_no_longer_applies_opens_nothing_and_fails_nothing() -> None:
    docker = FakeDocker(fail="error: patch failed: CLAUDE.md:12")
    assert await deliver_audit_patch(_state(), _config(docker), REPORT) == {}
    # the patch is staged (python3 write) and the git apply fails; nothing more
    assert [c for c in docker.commands if "bash" in c], "the git step ran and failed"
    assert docker.staged == [(PATCH.encode(), True)]


# ---- the output step asks for it only when the job does ----


@pytest.mark.asyncio
@pytest.mark.parametrize("open_pr", [True, None])
async def test_the_output_step_delivers_only_for_a_job_that_asks(open_pr: bool | None) -> None:
    from embry0.workflows.issue_to_pr.plan_route import finalize_output_node

    deliver = AsyncMock(
        return_value={"branch_name": "embry0/x", "pr_title": "t", "pr_note": "n", "developer_summary": "b"}
    )
    state = _state(
        open_pr=open_pr, agent_outputs=[{"agent_type": "context-auditor", "is_error": False, "output": REPORT}]
    )
    with (
        patch("embry0.workflows.issue_to_pr.plan_route.get_stream_writer", return_value=lambda _e: None),
        patch("embry0.workflows.issue_to_pr.audit_delivery.deliver_audit_patch", new=deliver),
    ):
        out = await finalize_output_node(state, {"configurable": {}})
    if open_pr:
        deliver.assert_awaited_once()
        assert deliver.await_args.args[2] == REPORT.strip(), "the whole report, not the truncated summary"
        assert out["branch_name"] == "embry0/x" and out["pr_title"] == "t"
    else:
        deliver.assert_not_awaited()
        assert "branch_name" not in out


# ---- the executor opens the PR with the audit's title and note ----


def _executor() -> Any:
    from embry0.services.issue_executor import IssueExecutor

    ex = IssueExecutor.__new__(IssueExecutor)
    ex._jobs = MagicMock()
    ex._jobs.update = AsyncMock()
    ex._jobs.get = AsyncMock(return_value={"repo": "acme/web", "task": _state()["task"], "issue_number": None})
    ex._issues = MagicMock()
    ex._issues.update = AsyncMock()
    ex._issues.update_parent_status = AsyncMock()
    ex._db = None
    ex._audit_log_path = None
    ex._database_url = "postgresql://unused"
    ex._webhook_notifier = None
    ex._github_token = "t"
    ex._repo_prefs = None
    return ex


@pytest.mark.asyncio
async def test_the_executor_opens_the_pr_with_the_audits_title_body_and_note() -> None:
    ex = _executor()
    opened = AsyncMock(return_value="https://github.com/acme/web/pull/12")
    result = {
        "triage_decision": {"action": "proceed"},
        "current_stage": "output_finalized",
        "branch_name": "embry0/unknown-audit-the-files-that-steer-a-c-3f2a9c1e",
        "developer_summary": "The context audit found 2 outdated claims.",
        "pr_title": "docs: correct 2 outdated claims in agent instruction files",
        "pr_note": "Opened by the embry0 orchestrator from the patch the context audit checked.",
        "result_summary": REPORT,
        "agent_outputs": [{"agent_type": "context-auditor", "is_error": False, "output": REPORT}],
    }
    with (
        patch("embry0.services.issue_executor.emit_audit", new=AsyncMock()),
        patch("embry0.orchestration.checkpoint.purge_thread", new=AsyncMock()),
        patch("embry0.services._executor_outcomes._open_change_request", new=opened),
        patch("embry0.services._executor_outcomes._base_branch_for_change_request", new=AsyncMock(return_value="main")),
    ):
        await ex._handle_workflow_result(None, "job-3f2a9c1e5b7d", result)
    opened.assert_awaited_once()
    kwargs = opened.await_args.kwargs
    assert kwargs["title"] == result["pr_title"], "not the task's first line"
    assert kwargs["branch"] == result["branch_name"] and kwargs["labels"] == ["embry0"]
    assert result["developer_summary"] in kwargs["body"] and result["pr_note"] in kwargs["body"]
    assert "the developer pushed" not in kwargs["body"]
    assert ex._jobs.update.await_args.kwargs["pr_url"] == "https://github.com/acme/web/pull/12"
