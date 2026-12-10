"""The ``verification_runs`` section of the settings document (spec 2026-12-10, section 5).

Nothing written turns nothing on: the command is empty, so no repository runs
one. Each bound is refused naming its key, never repeating a command or a
phrase. The ceilings are checked on the combined values: a repository's
value over the deployment's ceiling is dropped when it is read, and logged.
The section is read through the catalog, so each test fails with its own
message on a tree that has no such section.
"""

from __future__ import annotations

from typing import Any

import pytest
import structlog

from embry0.settings.document import DocumentInvalid, check, load_yaml, read_sections
from embry0.settings.registry import Section
from embry0.settings.sections import CATALOG
from embry0.settings.store import build_snapshot


def _section() -> Section[Any]:
    found = CATALOG.get("verification_runs")
    assert found is not None, "the settings document has no verification_runs section"
    return found


def _stored(document: dict[str, Any], layer: str = "deployment") -> Any:
    """What a write of ``document`` stores, or each of its problems as ``(loc, msg)``."""
    _section()
    try:
        return check(CATALOG, document, stored={}, layer=layer).data
    except DocumentInvalid as exc:
        return [(problem.loc, problem.msg) for problem in exc.problems]


def _problems(values: dict[str, Any], layer: str = "deployment") -> list[tuple[tuple[str | int, ...], str]]:
    found = _stored({"verification_runs": values}, layer)
    return found if isinstance(found, list) else []


def _read(data: dict[str, Any]) -> dict[str, Any]:
    _section()
    model = read_sections(CATALOG, data).models.get("verification_runs")
    assert model is not None, "the section reads as its model"
    return model.model_dump(mode="json")


def test_nothing_written_runs_nothing() -> None:
    values = _read({})
    assert values["command"] == "", "the default command is empty: no repository runs a verification run unasked"
    assert (values["backend"], values["fix_rounds"], values["status_context"]) == ("github_workflow", 2, ""), values
    assert (values["timeout_minutes"], values["queue_timeout_minutes"], values["error_retries"]) == (60, 30, 1), values
    assert (values["workflow_file"], values["workflow_ref"], values["local_max_concurrent"]) == (
        "verify.yml",
        "main",
        1,
    )


def test_the_section_reads_as_an_operator_writes_it() -> None:
    text = (
        "verification_runs:\n  backend: github_workflow\n  command: |\n    bash scripts/gate.sh\n"
        "  status_context: ci/gate\n  covers: [' gate ']\n  timeout_minutes: 90\n  fix_rounds: 2\n"
        "  error_exit_codes: [2]\n  workflow_repository: acme/verify\n"
    )
    data = _stored(load_yaml(text))
    assert data == {
        "verification_runs": {
            "backend": "github_workflow",
            "command": "bash scripts/gate.sh\n",
            "status_context": "ci/gate",
            "covers": ["gate"],
            "timeout_minutes": 90,
            "fix_rounds": 2,
            "error_exit_codes": [2],
            "workflow_repository": "acme/verify",
        }
    }, f"stored as written, each phrase trimmed: {data}"
    assert {key: _read(data)[key] for key in data["verification_runs"]} == data["verification_runs"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("command", "x" * 2001),
        ("command", "   \n\t"),
        ("command", "make gate\r\n"),
        ("command", "make\x00gate"),
        ("command", "make ‮gate"),
        ("command", 7),
        ("backend", "sysbox"),
        ("status_context", "-gate"),
        ("status_context", "ci gate"),
        ("status_context", "c" * 101),
        ("covers", ["g"]),
        ("covers", ["x" * 61]),
        ("covers", ["gate", "GATE"]),
        ("covers", ["one\ntwo"]),
        ("covers", [f"phrase {n}" for n in range(6)]),
        ("timeout_minutes", 4),
        ("timeout_minutes", 361),
        ("queue_timeout_minutes", 0),
        ("fix_rounds", 6),
        ("fix_rounds", "2"),
        ("error_retries", 4),
        ("error_exit_codes", [0]),
        ("error_exit_codes", [256]),
        ("error_exit_codes", [2, 2]),
        ("workflow_repository", "verify"),
        ("workflow_repository", "acme/verify/extra"),
        ("workflow_repository", "acme/.."),
        ("workflow_file", ".github/workflows/verify.yml"),
        ("workflow_file", "verify.sh"),
        ("workflow_ref", "refs/heads/main"),
        ("workflow_ref", "refs/tags/v1"),
        ("workflow_ref", "0123456789abcdef0123456789abcdef01234567"),
        ("workflow_ref", "-main"),
        ("runner_image", "embry0/runner:latest"),
        ("runner_image", "sha256:" + "A" * 64),
        ("runner_image", "sha256:" + "a" * 63),
        ("runner_cpus", 0),
        ("runner_cpus", 9),
        ("runner_memory_gib", 17),
        ("runner_pids", 63),
        ("runner_pids", 32769),
        ("local_max_concurrent", 9),
        ("output_tail_kib", 3),
        ("poll_seconds_min", 61),
        ("cache_max_age_days", 91),
        ("local_egress_blocked_probes", ["192.0.2.10"]),
        ("local_egress_blocked_probes", ["192.0.2.10:0"]),
        ("local_egress_blocked_probes", ["192.0.2.10:65536"]),
        ("local_egress_blocked_probes", ["192.0.2.10:22", "192.0.2.10:22"]),
        ("local_egress_open_probe", ""),
    ],
)
def test_a_value_out_of_bounds_is_refused_naming_the_key(key: str, value: Any) -> None:
    found = _problems({key: value})
    assert found and {loc[:2] for loc, _ in found} == {("verification_runs", key)}, (
        f"{key} {value!r} must be refused as verification_runs.{key}: {found}"
    )


@pytest.mark.parametrize(
    "values",
    [
        {"command": "bash scripts/gate.sh"},
        {"command": "cd platform && ./mvnw -pl app -am verify\nnpm ci\tquietly"},
        {"command": "x" * 2000},
        {"covers": ["gate", "integration tests"], "status_context": "ci/gate:it"},
        {"workflow_ref": "release/1.x", "workflow_file": "verify.yaml", "workflow_repository": "acme-co/verify.ci"},
        {"runner_image": "sha256:" + "0" * 64, "runner_cpus": 8, "runner_memory_gib": 16},
        {"local_egress_blocked_probes": ["192.0.2.10:22", "[2001:db8::1]:443", "host.lan:5432"]},
    ],
)
def test_values_within_bounds_are_kept(values: dict[str, Any]) -> None:
    document = {"verification_runs": values}
    assert _stored(document) == document, f"{values} must be stored as written"


def test_a_refusal_never_repeats_the_command_or_a_phrase() -> None:
    found = _problems({"command": "SECRET_COMMAND_TEXT\r\n", "covers": ["SECRET_PHRASE\tTEXT"]})
    assert sorted(loc[:2] for loc, _ in found) == [("verification_runs", "command"), ("verification_runs", "covers")]
    assert all("SECRET_" not in msg for _, msg in found), found


def test_a_command_that_holds_a_credential_is_refused_without_repeating_it() -> None:
    token = "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8"
    found = _problems({"command": f"GH_TOKEN={token} bash scripts/gate.sh"})
    assert [loc[:2] for loc, _ in found] == [("verification_runs", "command")], (
        f"a command holding a token shape must be refused: it is a workflow input others read: {found}"
    )
    assert all(token not in msg for _, msg in found), found


def test_a_ceiling_below_the_default_refuses_the_default_too() -> None:
    found = _problems({"runner_cpus_max": 2})
    assert [loc[:2] for loc, _ in found] == [("verification_runs", "runner_cpus")], (
        f"runner_cpus left at 4 is above a runner_cpus_max of 2: {found}"
    )
    document = {"verification_runs": {"runner_cpus_max": 2, "runner_cpus": 2}}
    assert _stored(document) == document
    assert _problems({"poll_seconds_max": 10}) and _problems({"runner_memory_gib_max": 4})


def test_an_organization_may_set_all_but_the_command_and_the_deployment_s_own() -> None:
    section = _section()
    deployment_only = {
        "runner_cpus_max",
        "runner_memory_gib_max",
        "local_max_concurrent",
        "output_tail_kib",
        "poll_seconds_min",
        "poll_seconds_max",
        "cache_max_age_days",
        "local_egress_blocked_probes",
        "local_egress_open_probe",
    }
    assert section.org_keys == set(section.fields) - deployment_only - {"command"}, section.org_keys
    assert section.repo_keys == section.org_keys | {"command"}, section.repo_keys
    refused = _problems({"command": "bash gate.sh"}, "organization")
    assert [loc[:2] for loc, _ in refused] == [("verification_runs", "command")], (
        f"an organization's layer may not set the command of every repository at once: {refused}"
    )
    document = {"verification_runs": {"command": "bash gate.sh", "workflow_repository": "acme/verify"}}
    assert _stored(document, "repository") == document


def test_a_repository_s_value_over_the_deployment_s_ceiling_is_dropped_and_logged() -> None:
    rows = [
        {"scope": "deployment", "data": {"verification_runs": {"runner_cpus_max": 6}}},
        {"scope": "repository:acme/backend", "data": {"verification_runs": {"runner_cpus": 8}}},
    ]
    with structlog.testing.capture_logs() as logs:
        snapshot = build_snapshot(CATALOG, [{**row, "generation": 1, "updated_at": None} for row in rows], token=())
        values = snapshot.get(_section(), repo="acme/backend")
    assert values.runner_cpus == 4, f"the repository's 8 is over the ceiling of 6, so the default reads: {values}"
    refused = [entry for entry in logs if entry.get("event") == "settings_layer_value_refused"]
    assert [(entry["section"], entry["key"]) for entry in refused] == [("verification_runs", "runner_cpus")], logs
