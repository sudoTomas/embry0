"""CI checks, in the QA sandbox image, that npm installs git and URL dependencies exactly when a repository's npm
settings allow them (#785).

npm 12, the npm the sandbox images run, refuses a ``github:`` dependency (EALLOWGIT) and a tarball-URL one
(EALLOWREMOTE) unless allow-git / allow-remote allow them. embry0 sets them in a sandbox from the settings
document's ``npm`` section. ``infra/scripts/check-npm-dependency-sources.sh`` installs a project with one of each in
the image, and CI runs it three times: with no variable, where both must be refused; with the variables the section
sets for ``all``, where both must install; and with the one it sets for ``allow_git: root``, which shows what root
admits (a git devDependency a root git dependency's build installs) and refuses (a git dependency a tarball
dependency names). These tests keep that step checking what embry0 really sets, so a change to the section's
variables or to the step fails here, not in a job.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "infra" / "scripts" / "check-npm-dependency-sources.sh"
QA_JOB = "build-qa-sandbox-image"
QA_IMAGE = "embry0-sandbox-qa:latest"


def _qa_job_steps() -> list[dict[str, Any]]:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"].get(QA_JOB)
    assert job is not None, f"CI has no {QA_JOB} job: nothing builds the QA image to check npm in"
    return list(job.get("steps", []))


def _script_runs() -> dict[str, list[str]]:
    """Each run of the check in the QA image job: its mode, to the arguments of its ``docker run``."""
    runs: dict[str, list[str]] = {}
    for step in _qa_job_steps():
        script = str(step.get("run", "")).replace("\\\n", " ")
        for line in script.splitlines():
            if "check-npm-dependency-sources.sh" not in line:
                continue  # other steps' lines hold quoted scripts that span lines
            words = shlex.split(line)
            if words[:2] == ["docker", "run"] and any(w.endswith("/check-npm-dependency-sources.sh") for w in words):
                runs[words[-1]] = words
    return runs


def _env_flags(words: list[str]) -> dict[str, str]:
    """The ``-e NAME=VALUE`` variables a ``docker run`` sets."""
    flags = [words[i + 1] for i, w in enumerate(words) if w in ("-e", "--env") and i + 1 < len(words)]
    flags += [w.split("=", 1)[1] for w in words if w.startswith("--env=")]
    return dict(flag.split("=", 1) for flag in flags)


def test_ci_checks_npm_in_the_qa_image_with_and_without_the_npm_settings() -> None:
    runs = _script_runs()
    assert set(runs) == {"refused", "installed", "root"}, (
        f"CI must run check-npm-dependency-sources.sh in the QA image refused, installed and root; "
        f"it runs {sorted(runs)}"
    )
    for mode, words in runs.items():
        assert QA_IMAGE in words, f"the {mode} check does not run in the image the job built: {words}"
    from embry0.settings.sections.npm import NpmSettings

    allowing = NpmSettings(allow_git="all", allow_remote="all").environment()
    assert allowing, "the npm section sets no variable for allow_git and allow_remote: all"
    assert _env_flags(runs["installed"]) == allowing, (
        f"the installed check must run with what embry0 sets for all of both, {allowing}; "
        f"it runs with {_env_flags(runs['installed'])}"
    )
    rooted = NpmSettings(allow_git="root").environment()
    assert _env_flags(runs["root"]) == rooted, (
        f"the root check must run with what embry0 sets for allow_git: root, {rooted}; "
        f"it runs with {_env_flags(runs['root'])}"
    )
    assert _env_flags(runs["refused"]) == {}, (
        f"the refused check must run with nothing set, as a sandbox of a repository with the defaults: "
        f"{_env_flags(runs['refused'])}"
    )


def test_the_check_comes_after_the_qa_image_is_built_and_loaded() -> None:
    steps = _qa_job_steps()
    built = next((i for i, s in enumerate(steps) if (s.get("with") or {}).get("tags") == QA_IMAGE), None)
    checked = next((i for i, s in enumerate(steps) if "check-npm-dependency-sources.sh" in str(s.get("run", ""))), None)
    assert built is not None and (steps[built].get("with") or {}).get("load") is True, (
        "the QA image job no longer loads the image it builds"
    )
    assert checked is not None and checked > built, f"the npm check (step {checked}) must follow the build ({built})"


def test_the_check_installs_a_pinned_github_dependency_and_a_url_off_the_registry() -> None:
    assert SCRIPT.is_file(), f"{SCRIPT.relative_to(ROOT)} is missing: nothing installs git and URL dependencies in CI"
    text = SCRIPT.read_text(encoding="utf-8")
    git = re.findall(r'^GIT_DEPENDENCY="(github:[^"#]+#([^"]+))"$', text, re.MULTILINE)
    assert len(git) == 1 and re.fullmatch(r"[0-9a-f]{40}", git[0][1]), (
        f"the git dependency must be a github: one pinned to a full commit, so the check cannot move: {git}"
    )
    assert re.search(r'URL_DEPENDENCY="http://127\.0\.0\.1:', text), (
        "the URL dependency must be served in the container, on a host that is not the registry's"
    )
    for needle in ("EALLOWGIT", "EALLOWREMOTE", "npm_run ci", "npm_run install", "c-postinstall", "file:$work/www/d-"):
        assert needle in text, f"the check no longer looks for {needle}"
