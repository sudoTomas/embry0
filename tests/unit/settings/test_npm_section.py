"""The ``npm`` section of the settings document (#785): whether npm in a repository's sandboxes may install git and
URL dependencies.

npm 12, the npm the sandbox images run, refuses a dependency that names a git repository (EALLOWGIT) or a tarball
URL (EALLOWREMOTE) unless ``allow-git`` / ``allow-remote`` allow it. Nothing written keeps a sandbox as it was
before the section: embry0 sets no npm variable. The section is read through the catalog, so each test fails with
its own message on a tree that has no such section.
"""

from __future__ import annotations

from typing import Any

import pytest

from embry0.settings.document import DocumentInvalid, check, load_yaml, read_sections
from embry0.settings.registry import Section
from embry0.settings.sections import CATALOG


def _section() -> Section[Any]:
    found = CATALOG.get("npm")
    assert found is not None, (
        "the settings document has no npm section: a repository with a git or URL dependency cannot install in a "
        "sandbox, npm 12 refuses it"
    )
    return found


def _stored(document: dict[str, Any], layer: str = "deployment") -> Any:
    """What a write of ``document`` stores, or each of its problems as ``(loc, msg)``."""
    _section()
    try:
        return check(CATALOG, document, stored={}, layer=layer).data
    except DocumentInvalid as exc:
        return [(problem.loc, problem.msg) for problem in exc.problems]


def _environment(values: dict[str, Any]) -> dict[str, str]:
    """The variables a sandbox gets for the npm section written as ``values``."""
    _section()
    model = read_sections(CATALOG, {"npm": values}).models["npm"]
    return dict(model.environment())


def test_nothing_written_sets_no_npm_variable() -> None:
    _section()
    model = read_sections(CATALOG, {}).models.get("npm")
    assert model is not None and model.model_dump(mode="json") == {"allow_git": False, "allow_remote": False}, (
        f"both keys are off by default: {None if model is None else model.model_dump(mode='json')}"
    )
    assert model.environment() == {}, (
        "off sets nothing in a sandbox, so npm's own default and whatever else the sandbox sets decide, as before"
    )


def test_the_section_reads_as_an_operator_writes_it() -> None:
    data = _stored(load_yaml("npm:\n  allow_git: root\n  allow_remote: all\n"))
    assert data == {"npm": {"allow_git": "root", "allow_remote": "all"}}, f"stored as written: {data}"
    assert _environment(data["npm"]) == {"npm_config_allow_git": "root", "npm_config_allow_remote": "all"}, (
        "each key reaches npm as the npm_config_ variable npm reads over any .npmrc, with npm's own value"
    )


@pytest.mark.parametrize("word", ["off", "false", "no"])
def test_yaml_s_words_for_false_turn_a_key_off(word: str) -> None:
    """YAML reads off, false and no as false: an operator who writes off gets off, not a refusal."""
    data = _stored(load_yaml(f"npm:\n  allow_git: {word}\n  allow_remote: root\n"))
    assert data == {"npm": {"allow_git": False, "allow_remote": "root"}}, f"{word} must store as false: {data}"
    assert _environment(data["npm"]) == {"npm_config_allow_remote": "root"}, (
        "a key that is off sets no variable, the other one still does"
    )


@pytest.mark.parametrize("value", ["none", "ALL", "Root", "yes", True, "", "all ", 1, None, ["all"]])
def test_a_value_npm_does_not_take_here_is_refused_naming_the_key(value: Any) -> None:
    found = _stored({"npm": {"allow_git": value}})
    assert isinstance(found, list) and {loc[:2] for loc, _ in found} == {("npm", "allow_git")}, (
        f"allow_git {value!r} must be refused as npm.allow_git: {found}"
    )


@pytest.mark.parametrize("layer", ["organization", "repository"])
def test_an_organization_and_a_repository_may_set_both_keys(layer: str) -> None:
    document = {"npm": {"allow_git": "all", "allow_remote": "root"}}
    assert _stored(document, layer) == document, f"the {layer} layer must be able to set allow_git and allow_remote"


def test_every_variable_the_section_sets_is_reserved_in_any_case() -> None:
    """A repository's environment variable must not conflict with the value embry0 sets. npm reads npm_config_
    variables in any case, so every spelling is refused. (Not a policy gate: a repository can still allow git
    dependencies with its .npmrc or a config file an NPM_CONFIG_USERCONFIG variable names.)"""
    from embry0.execution.auth_provider import env_override_refusal

    names = sorted(_environment({"allow_git": "all", "allow_remote": "all"}))
    assert names == ["npm_config_allow_git", "npm_config_allow_remote"], f"the variables npm reads: {names}"
    open_ = [
        spelled
        for name in names
        for spelled in (name, name.upper(), name.replace("allow", "Allow"))
        if env_override_refusal(spelled, "all") is None
    ]
    assert not open_, f"a repository's environment variables may still set {open_}"
    assert env_override_refusal("npm_config_registry", "https://registry.invalid/") is None, (
        "only the two allow variables are reserved: an operator still points installs at a registry"
    )


def test_a_stored_variable_that_is_now_reserved_never_reaches_a_sandbox() -> None:
    """A row stored before the variables were reserved is dropped at sandbox start, as every reserved key is."""
    from embry0.workflows.issue_to_pr.nodes._common import _filter_user_env_for_sandbox

    rows = [
        {"key": "npm_config_allow_git", "value": "all", "scope": "app"},
        {"key": "NPM_CONFIG_ALLOW_REMOTE", "value": "all", "scope": "app"},
        {"key": "npm_config_registry", "value": "https://registry.invalid/", "scope": "app"},
    ]
    env = _filter_user_env_for_sandbox(rows, qa_active=False)
    assert env == {"npm_config_registry": "https://registry.invalid/"}, (
        f"the stored allow variables must be dropped, the registry kept: {env}"
    )


def test_every_job_and_runner_reads_the_section_when_it_starts() -> None:
    """A job keeps the settings it read when it started; an issue job and a qa, onboard or pr-review job all
    create sandboxes where npm installs."""
    from embry0.services.job_settings import JOB_SECTIONS, RUNNER_SECTIONS

    section = _section()
    assert section in JOB_SECTIONS, "an issue job does not read the npm section when it starts"
    assert section in RUNNER_SECTIONS, "a qa, onboard or pr-review job does not read the npm section when it starts"
