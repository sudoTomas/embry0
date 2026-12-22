"""The example verify workflow, ``docs/examples/verify-workflow.yml`` (spec 2026-12-10, 7.8 and 13).

CI runs actionlint on it (``tests/unit/test_ci_workflow.py`` pins that step). These pin what actionlint cannot know:
the ``run`` job, which runs the target's code, holds no token permission and reads no secret; the workflow passes
the backend's own readiness check; and its ``run the command`` step, run here with bash as the runner runs it,
writes a result the backend's reader takes, the command's digest included.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from embry0.settings.sections.verification_runs import VERIFICATION_RUNS
from embry0.workflows.verification_runs.backend import RunRequest, command_digest, new_run_id
from embry0.workflows.verification_runs.github_workflow import (
    INPUTS,
    RESULT_ARTIFACT,
    RUN_JOB,
    _read_result,
    workflow_problem,
)

EXAMPLE = Path(__file__).resolve().parents[4] / "docs" / "examples" / "verify-workflow.yml"
HEAD = "0123456789abcdef0123456789abcdef01234567"


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load(EXAMPLE.read_text())
    assert isinstance(loaded, dict), loaded
    return loaded


def test_the_run_job_holds_no_token_permission_and_reads_no_secret() -> None:
    """Section 13 and 7.8: the job that runs the target's code has ``permissions: {}`` and no ``secrets.`` expression,
    so nothing it runs can reach a credential."""
    run = _workflow()["jobs"][RUN_JOB]
    assert run.get("permissions") == {}, f"the run job's permissions: {run.get('permissions')!r}"
    assert "environment" not in run, "the run job takes an environment, and with it the environment's secrets"
    text = yaml.safe_dump(run)
    assert not re.search(r"secrets\s*\.|secrets\s*\[", text), "the run job reads a secret"
    assert "GITHUB_TOKEN" not in text and "github.token" not in text, "the run job reads the workflow's token"


def test_the_workflow_takes_the_inputs_the_backend_sends_and_names_its_runs_by_the_run_id() -> None:
    """7.2 and 7.3: the readiness check of the backend passes the example as shipped."""
    assert workflow_problem(EXAMPLE.read_text()) == "", workflow_problem(EXAMPLE.read_text())
    inputs = _workflow()[True]["workflow_dispatch"]["inputs"]  # YAML 1.1 reads the bare key ``on`` as true
    assert set(INPUTS) <= set(inputs), set(INPUTS) - set(inputs)
    assert all(inputs[name].get("required") is not True for name in set(inputs) - set(INPUTS)), (
        "an input the backend never sends is required: every dispatch would be refused"
    )


def _steps(job: str) -> list[dict[str, Any]]:
    return list(_workflow()["jobs"][job]["steps"])


def test_no_expression_is_interpolated_into_a_script() -> None:
    """7.5: inputs are untrusted inside the workflow; every value reaches a script through ``env:``, never as ``${{ }}``
    inside ``run:`` (script injection). actionlint takes dispatch inputs for trusted, so this is checked here."""
    for name, job in _workflow()["jobs"].items():
        for step in job["steps"]:
            assert "${{" not in str(step.get("run", "")), f"{name}: an expression inside run: {step.get('run')!r}"


def test_the_workflow_token_has_no_permission_anywhere() -> None:
    workflow = _workflow()
    assert workflow.get("permissions") == {}, "the workflow-level GITHUB_TOKEN permissions are not {}"
    for name, job in workflow["jobs"].items():
        assert job.get("permissions", {}) == {}, f"{name} gives the GITHUB_TOKEN {job.get('permissions')}"


def test_the_fetch_job_checks_its_inputs_before_it_mints_a_token() -> None:
    """7.5: the sha is 40 hex, the repository is this owner's and listed in VERIFY_TARGETS, all before the App's
    token exists."""
    steps = _steps("fetch")
    token = next(i for i, s in enumerate(steps) if "create-github-app-token" in str(s.get("uses", "")))
    checked = "\n".join(str(s.get("run", "")) for s in steps[:token])
    for needle, what in (
        ("$SHA =~ ^[0-9a-f]{40}$", "sha"),
        ('${REPOSITORY%%/*} == "$OWNER"', "owner"),
        ('grep -qxF "$REPOSITORY"', "targets"),
    ):
        assert needle in checked, f"the {what} check is not made before the App token is minted"


def test_the_fetch_job_s_token_reads_the_one_target_and_is_not_kept() -> None:
    """7.5 and section 6: Contents: read, for the one repository checked, never written into the checkout; the
    checkout is the commit asked for."""
    steps = _steps("fetch")
    (token,) = [s for s in steps if "create-github-app-token" in str(s.get("uses", ""))]
    asks = {k: v for k, v in token["with"].items() if k.startswith("permission-")}
    assert asks == {"permission-contents": "read"}, f"the fetch job's App token asks {asks}"
    assert token["with"].get("repositories") == "${{ steps.check.outputs.name }}", "the token is not for one target"
    (checkout,) = [s for s in steps if "actions/checkout" in str(s.get("uses", ""))]
    assert checkout["with"].get("persist-credentials") is False, "the checkout keeps the App token in .git/config"
    scripts = "\n".join(str(s.get("run", "")) for s in steps)
    assert re.search(r'\[\[ \$\(git rev-parse HEAD\) == "\$SHA" \]\]', scripts), "the checkout's HEAD is not checked"


def test_only_the_jobs_that_need_the_app_key_reach_it_and_only_from_the_protected_branch() -> None:
    """7.1 and section 6: the App's key is a secret of the ``verify`` environment, whose deployment branches are the
    protected default branch: every job that names a secret takes that environment, and no other job names one."""
    for name, job in _workflow()["jobs"].items():
        text = yaml.safe_dump(job)
        if re.search(r"secrets\s*\.", text):
            assert job.get("environment") == "verify", f"{name} reads a secret outside the verify environment"
            assert name in {"fetch", "report"}, f"{name} reads a secret"


def test_the_report_job_runs_only_after_its_inputs_were_checked() -> None:
    """R4: the optional report job mints a token for the repository fetch checked; when fetch failed (its checks
    refused the inputs), there is no checked repository, so the job does not run."""
    condition = str(_workflow()["jobs"]["report"].get("if", ""))
    assert "needs.fetch.result == 'success'" in condition, f"the report job runs when fetch failed: {condition!r}"
    assert _workflow()["jobs"]["report"]["steps"][0]["with"]["repositories"] == "${{ needs.fetch.outputs.name }}"


def test_runs_of_one_branch_cancel_each_other() -> None:
    """7.6: the workflow's own concurrency group, by repository and branch, is the supersede's backstop."""
    concurrency = _workflow().get("concurrency") or {}
    assert concurrency.get("cancel-in-progress") is True, concurrency
    group = str(concurrency.get("group", ""))
    assert "inputs.repository" in group and "inputs.branch" in group, group


def test_every_action_is_pinned_to_a_commit() -> None:
    uses = re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", EXAMPLE.read_text(), flags=re.M)
    assert uses, "the example uses no action"
    for use in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", use), f"{use} is not pinned to a full commit sha"


def _tools() -> None:
    missing = [tool for tool in ("bash", "jq", "iconv", "sha256sum") if shutil.which(tool) is None]
    if missing:
        if os.environ.get("CI"):
            pytest.fail(f"the runner has {missing}; this host must too")
        pytest.skip(f"needs {missing}, as a GitHub runner has them")


def _run_step(tmp_path: Path, command: str, run_id: str) -> bytes:
    """Run the example's ``run the command`` step with bash, as a runner would, and zip its result directory as
    upload-artifact uploads it: the directory's contents at the archive's root."""
    (step,) = [s for s in _workflow()["jobs"][RUN_JOB]["steps"] if s.get("id") == "command"]
    temp, work = tmp_path / "runner-temp", tmp_path / "work"
    temp.mkdir()
    work.mkdir()
    output = tmp_path / "github-output"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "RUNNER_TEMP": str(temp),
        "GITHUB_OUTPUT": str(output),
        "SHA": HEAD,
        "VERIFY_COMMAND": command,
        "EMBRY0_VERIFY_RUN_ID": run_id,
    }
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=work, env=env, check=True, timeout=60)  # noqa: S603, S607
    assert output.read_text().strip().startswith("code="), output.read_text()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        for path in sorted((temp / "result").rglob("*")):
            if path.is_file():
                zipped.write(path, path.relative_to(temp / "result").as_posix())
    return archive.getvalue()


def _request(command: str, run_id: str) -> RunRequest:
    settings = VERIFICATION_RUNS.validate({"command": command, "workflow_repository": "acme/verify"})
    return RunRequest(
        run_id=run_id,
        job_id="job-1",
        repo="acme/backend",
        forge="github",
        branch="feature",
        base_branch="main",
        head_sha=HEAD,
        pr_number=None,
        settings=settings,
    )


@pytest.mark.parametrize(
    ("command", "code", "tail"),
    [
        ("echo 'all green'", 0, "all green\n"),
        ('echo "2 failed — ünïcode"; printf \'<testsuite/>\' >"$EMBRY0_VERIFY_OUT/junit.xml"; exit 3', 3, None),
        ("echo one\necho two\n\n", 0, "one\ntwo\n"),
        ("\n  echo spaced \t\n", 0, "spaced\n"),
    ],
    ids=["passes", "fails-with-out-files", "multi-line-ending-in-line-breaks", "leading-blank-line-trailing-space"],
)
def test_the_example_s_result_is_what_the_reader_takes(
    tmp_path: Path, command: str, code: int, tail: str | None
) -> None:
    """7.4 and section 17: the result the example writes reads back as the run's own, under its run id, commit and
    command's digest (computed by the workflow with sha256sum, by embry0 in Python), with the exit code and output.
    The workflow is given the command as dispatched: its surrounding whitespace dropped."""
    _tools()
    run_id = new_run_id()
    request = _request(command, run_id)
    archive = _run_step(tmp_path, request.command, run_id)
    names = sorted(zipfile.ZipFile(io.BytesIO(archive)).namelist())
    assert "result.json" in names, f"the {RESULT_ARTIFACT} artifact holds {names}"
    result, out_files = _read_result(archive, request)
    assert result["command_digest"] == command_digest(command.strip(" \t\n")), "the workflow's digest is not embry0's"
    assert result["exit_code"] == code, result
    if tail is not None:
        assert result["tail"] == tail, result["tail"]
    else:
        assert result["tail"] == "2 failed — ünïcode\n", result["tail"]
        assert [(f.path, f.text) for f in out_files] == [("junit.xml", "<testsuite/>")], out_files


def test_a_result_of_another_command_is_refused(tmp_path: Path) -> None:
    """Section 17: the digest is checked, not only carried: a result written for another command is a mismatch."""
    from embry0.workflows.verification_runs.github_workflow import _RunAnswered

    _tools()
    run_id = new_run_id()
    archive = _run_step(tmp_path, "true", run_id)
    with pytest.raises(_RunAnswered) as refused:
        _read_result(archive, _request("false", run_id))
    assert refused.value.verdict.reason == "result_mismatch", refused.value.verdict
